"""Phone alerts from the background worker: find what's important, hand it to core/phone_alerts.

Runs on its own thread inside the worker (not as a queued job), so a long website
build never delays a reminder. Each scanner keeps a cursor in the events store and
starts from "now" the first time, so turning this on never texts a backlog.

  reminders  every pass   a Jarvis reminder whose time has come
  events     every pass   website customers (call request, interest, question, payment),
                          broken background jobs, a paper trade that lost more than loss_alert
  email      every 3 min  unread inbox mail Gmail marks important or that says it's urgent (school: also
                          Canvas notices, sjsu.edu people, enrollment and emergency mail), any
                          mail from a VIP sender, and packages out for delivery / delivered /
                          with a problem (personal and school accounts; the outreach "spam"
                          account is skipped)
  calendar   every 2 min  an event starting within calendar_minutes; an Apple Reminder with a time
  canvas     every 15 min Canvas work due within canvas_hours
  grades     every 30 min a Canvas grade that was just posted (needs the Canvas API token)
  memecoin   every pass   a memecoin bot buy or sell; an open coin up or down meme_move percent; a coin turning hot online
  bots       every pass   the options bots' nightly review, once it's written (weekdays ~1:35 PM)
  sales      every 10 min a new Gumroad sale
  battery    every 2 min  the Mac on battery at 30% and again at 15% (sent even in quiet hours: when it dies at night
                          the posts, videos and bots stop until someone plugs it in, as on 11-27)
  fantasy    every 20 min an injury / status change on your teams, a starter who must be swapped out
  morning    once a day   at morning_time (can differ by weekday): weather, calendar, Canvas, fantasy, packages, overnight news
  trading    weekdays     at trading_time: the day's paper results
  tonight    once a day   at tonight_time: Canvas work due later today
  ceo        once a day   at ceo_time: one text across the shop, videos, internships and paper money
  weekly     Sundays      at weekly_time: trading, memecoins, sales, spending, workouts, grades, the week ahead
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr
from typing import Callable, Optional

from core.events import Store
from core.phone_alerts import Alerts, settings
from worker import sources

PASS_SECONDS = 30
EMAIL_EVERY = 180
CANVAS_EVERY = 900
REMINDER_LATE = 15 * 60       # a reminder found more than this late (the Mac slept) is not texted
_INBOX = "in:inbox is:unread newer_than:1d -category:promotions -category:social -category:forums "
_IMPORTANT = 'is:important OR subject:(urgent OR asap OR deadline OR emergency OR "action required")'
EMAIL_QUERY = f"{_INBOX}({_IMPORTANT})"
# Gmail's "important" guess misses school mail that matters (an enrollment appointment, a cancelled class, a campus
# emergency alert) while flagging recruiting blasts, so the school account also gets: Canvas course notices (not the
# daily digest), Rave emergency alerts, enrollment / registration / aid mail, and anyone at sjsu.edu except the
# campus-wide newsletter senders.
SCHOOL_EXTRA = ('(from:instructure.com -subject:"Recent Canvas Notifications") OR from:getrave.com '
                'OR from:enrollmentmanagement@sjsu.edu OR subject:(enrollment OR registration OR "financial aid" '
                'OR tuition OR waitlist OR canceled OR cancelled) OR (from:sjsu.edu -from:me -from:universitycomm@sjsu.edu '
                '-from:engineering-comm@sjsu.edu -from:newspartans@sjsu.edu -from:spartanconnect@sjsu.edu '
                '-from:electrical.engineering@sjsu.edu)')
EMAIL_QUERIES = {"school": f"{_INBOX}({_IMPORTANT} OR {SCHOOL_EXTRA})"}
EMAIL_ACCOUNTS = ("personal", "school")
CALENDAR_EVERY = 120
FANTASY_EVERY = 1200
GRADES_EVERY = 1800
SALES_EVERY = 600
BATTERY_EVERY = 120
BATTERY_WARN = (30, 15)             # percent on battery that gets a text, once each per discharge
PACKAGE_TEXT = {"out_for_delivery": "is out for delivery", "delivered": "was delivered",
                "problem": "has a delivery problem"}
APPLE_REMINDERS = "Scheduled Reminders"
NEEDS_YOU = {"call_request": "wants a call", "interested": "is interested", "question": "asked a question",
             "complaint": "complained"}

_CURSOR = "phone_alerts_cursor"


def _short(value, limit=90) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _ts(iso) -> float:
    """An ISO time (the bots write UTC with an offset) as a timestamp; 0 when unreadable."""
    try:
        d = datetime.fromisoformat(str(iso))
    except ValueError:
        return 0.0
    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()


def vip_query(vips: list[str]) -> str:
    terms = " OR ".join(v if (" " not in v and ("@" in v or "." in v)) else f'"{v}"' for v in vips)
    return f"in:inbox is:unread newer_than:1d from:({terms})"


def _hhmm(value: str, default: tuple[int, int]) -> tuple[int, int]:
    try:
        h, m = (int(x) for x in str(value).split(":"))
        return (h, m) if 0 <= h < 24 and 0 <= m < 60 else default
    except ValueError:
        return default


DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def _day_time(value: str, weekday: int, default: tuple[int, int]) -> tuple[int, int]:
    """A time that can differ by weekday: "tue 09:00, mon 10:00, wed 10:00, 12:00" (a bare time covers the
    other days). A plain "07:00" still works."""
    other = default
    for part in str(value).split(","):
        bits = part.split()
        if len(bits) == 2 and bits[0].lower()[:3] in DAYS:
            if DAYS.index(bits[0].lower()[:3]) == weekday:
                return _hhmm(bits[1], default)
        elif len(bits) == 1:
            other = _hhmm(bits[0], default)
    return other


class Scanner:
    def __init__(self, store: Store, alerts: Alerts, *, clock: Callable[[], float] = time.time,
                 cfg: Callable[[], dict] = settings, log: Callable[[str], None] = lambda m: None):
        self.store, self.alerts, self.clock, self.cfg, self.log = store, alerts, clock, cfg, log

    # cursors live in one meta row
    def _cur(self) -> dict:
        return dict(self.store.get(_CURSOR) or {})

    def _put(self, **kv) -> None:
        cur = self._cur()
        cur.update(kv)
        self.store.set(_CURSOR, cur)

    def _time_for(self, name: str, at: str, default: tuple[int, int], hours: float = 4) -> bool:
        """True once a day, in the `hours` after the time `at`; remembers the day under `name`."""
        now = datetime.fromtimestamp(self.clock())
        h, m = _hhmm(at, default)
        start = now.replace(hour=h, minute=m, second=0, microsecond=0)
        if self._cur().get(name) == now.date().isoformat() or not (start <= now < start + timedelta(hours=hours)):
            return False
        self._put(**{name: now.date().isoformat()})
        return True

    def _wants(self, kind: str) -> bool:
        cfg = self.cfg()
        return cfg["enabled"] and kind not in cfg["off"]

    # ── reminders ────────────────────────────────────────────────────────────
    def reminders(self, pending: Optional[Callable[[], list]] = None) -> int:
        """Remember upcoming reminders; text each one when its time comes. (Its own launchd job
        deletes its script as it fires, so it has to be seen beforehand.)"""
        if pending is None:
            from actions.reminder import pending_reminders as pending
        now = self.clock()
        seen = dict(self._cur().get("reminders") or {})
        for when, message in pending(now=datetime.fromtimestamp(now)):
            seen.setdefault(f"{when.timestamp():.0f}|{message}", {"at": when.timestamp(), "msg": message})
        sent = 0
        for key, r in list(seen.items()):
            if r["at"] > now:
                continue
            del seen[key]
            if now - r["at"] <= REMINDER_LATE:
                self.alerts.notify("reminders", f"⏰ Reminder: {_short(r['msg'], 200)}")
                sent += 1
        self._put(reminders=seen)
        return sent

    # ── website business, broken jobs, trading ───────────────────────────────
    def events(self) -> int:
        cur = self._cur()
        if "event_id" not in cur:
            self._put(event_id=self.store.max_id())
            return 0
        evs = self.store.events(after_id=int(cur["event_id"]), limit=500)
        cfg, n = self.cfg(), 0
        for e in evs:
            msg = self._event_text(e, cfg)
            if msg:
                kind, text = msg
                self.alerts.notify(kind, text)
                n += 1
        if evs:
            self._put(event_id=evs[-1]["id"])
        return n

    @staticmethod
    def _event_text(e: dict, cfg: dict) -> Optional[tuple[str, str]]:
        kind, title, d = e["kind"], _short(e.get("title"), 60), e.get("detail") or {}
        if kind == "reply_received" and e.get("status") in NEEDS_YOU:
            return "business", f"💼 {title} {NEEDS_YOU[e['status']]} about the website offer."
        if kind == "call_received":
            return "business", f"📞 Business line call: {title}."
        if kind == "sale_paid":
            return "business", f"💰 Payment received: {title}."
        if kind == "decision_needed":
            return "business", f"💼 Needs your decision: {title}."
        if kind == "campaign_stopped":
            return "business", f"⚠️ Website campaign stopped: {title}."
        if kind in ("job_failed", "connection_missing"):
            return "system", f"⚠️ {title}."
        if kind == "trade_result":
            try:
                pnl = float(d.get("pnl"))
            except (TypeError, ValueError):
                return None
            if pnl <= -abs(cfg["loss_alert"]):
                return "trading", (f"📉 Paper trade lost ${-pnl:,.0f}: {_short(d.get('bot'), 30)} "
                                   f"{_short(d.get('symbol'), 40)} (simulated).")
        return None

    # ── email: important, VIP senders, packages ──────────────────────────────
    def email(self, accounts: Optional[list] = None, service_for=None) -> int:
        from plugins import gmail
        from plugins import packages
        cfg = self.cfg()
        accounts = accounts if accounts is not None else [a for a in gmail._connected_accounts() if a in EMAIL_ACCOUNTS]
        service_for = service_for or gmail._service
        cur = self._cur()
        seen, pkgs = dict(cur.get("email") or {}), dict(cur.get("packages") or {})
        recent = [p for p in cur.get("pkg_recent") or [] if self.clock() - p[0] < 86400]
        vip_sig = "|".join(sorted(v.lower() for v in cfg["vip"]))
        vip_changed = cur.get("vip_sig", "") != vip_sig        # a newly added VIP's old mail is not texted
        n = 0
        for account in accounts:
            queries = ([("vip", vip_query(cfg["vip"]))] if cfg["vip"] else []) + [("email", EMAIL_QUERIES.get(account, EMAIL_QUERY))]
            try:
                service = service_for(account)
                api = service.users().messages()
                listed = [(kind, [m["id"] for m in api.list(userId="me", q=q, maxResults=10).execute()
                                  .get("messages", [])]) for kind, q in queries]
                pkg_ids = [m["id"] for m in api.list(userId="me", q=packages._QUERY, maxResults=20).execute()
                           .get("messages", [])]
            except Exception as exc:
                self.log(f"phone alerts: {account} Gmail check failed ({type(exc).__name__})")
                continue
            first, known = account not in seen, list(seen.get(account) or [])
            for kind, ids in listed:
                new = [i for i in ids if i not in known]
                if not first and not (kind == "vip" and vip_changed):
                    for found in gmail._fetch(service, new):
                        headers = gmail._headers(found[2])
                        name, address = parseaddr(headers.get("from", ""))
                        icon = "⭐" if kind == "vip" else "📧"
                        self.alerts.notify(kind, f"{icon} {account.title()} email from {_short(name or address, 40)}: "
                                                 f"{_short(headers.get('subject') or '(no subject)', 100)}")
                        n += 1
                known += new
            seen[account] = known[-300:]
            pk_first, pk_known = account not in pkgs, list(pkgs.get(account) or [])
            for mid in [i for i in pkg_ids if i not in pk_known]:
                pk_known.append(mid)
                if pk_first:
                    continue
                msg = api.get(userId="me", id=mid, format="metadata", metadataHeaders=["From", "Subject"]).execute()
                if "CATEGORY_PROMOTIONS" in (msg.get("labelIds") or []):
                    continue
                h = gmail._headers(msg)
                status = packages.classify(h.get("subject", ""), msg.get("snippet", ""))
                if status in PACKAGE_TEXT:
                    name, address = parseaddr(h.get("from", ""))
                    line = f"{_short(name or address or 'A store', 30)}: your package {PACKAGE_TEXT[status]}"
                    self.alerts.notify("packages", f"📦 {line}.")
                    recent.append([self.clock(), status, line])
                    n += 1
            pkgs[account] = pk_known[-300:]
        self._put(email=seen, packages=pkgs, pkg_recent=recent[-20:], vip_sig=vip_sig)
        return n

    # ── calendar and Apple Reminders ─────────────────────────────────────────
    def calendar(self, events_fn=None) -> int:
        events_fn = events_fn or sources.calendar_events
        lead = timedelta(minutes=self.cfg()["calendar_minutes"])
        now = datetime.fromtimestamp(self.clock())
        warned = dict(self._cur().get("calendar") or {})
        first = "calendar" not in self._cur()
        n = 0
        for e in events_fn(now - timedelta(minutes=10), now + lead + timedelta(minutes=5)):
            if e["all_day"]:
                continue
            key = f"{e['at'].isoformat()}|{e['title']}"
            if key in warned:
                continue
            if e["calendar"] == APPLE_REMINDERS:
                if e["at"] <= now + timedelta(minutes=1):          # a reminder: at its time, not before
                    warned[key] = e["at"].timestamp()
                    if not first:
                        self.alerts.notify("reminders", f"⏰ Reminder: {e['title']}")
                        n += 1
            elif now < e["at"] <= now + lead:
                warned[key] = e["at"].timestamp()
                mins = max(1, round((e["at"] - now).total_seconds() / 60))
                self.alerts.notify("calendar", f"📅 {e['title']} at {sources.clock(e['at'])} (in {mins} min).")
                n += 1
        cutoff = self.clock() - 86400
        self._put(calendar={k: v for k, v in warned.items() if v > cutoff})
        return n

    # ── fantasy football ─────────────────────────────────────────────────────
    def fantasy(self, alerts_fn=None) -> int:
        if alerts_fn is None:
            from memory.config_manager import get_plugin_config, get_plugin_enabled
            from plugins import espn_fantasy
            if not get_plugin_enabled("espn_fantasy") or not espn_fantasy._league_ids(get_plugin_config("espn_fantasy")):
                return 0
            alerts_fn = espn_fantasy.roster_alerts
        found = alerts_fn()
        cur = self._cur()
        first = "fantasy" not in cur
        sent = dict(cur.get("fantasy") or {})
        n = 0
        lines = [("c:" + c, f"🏈 {c}.") for c in found.get("changes", [])] + \
                [("s:" + s, f"🏈 Swap out of your lineup: {s}.") for s in found.get("swap", [])]
        for key, text in lines:
            if key in sent:
                continue
            sent[key] = self.clock()
            if not first:
                self.alerts.notify("fantasy", text)
                n += 1
        cutoff = self.clock() - 7 * 86400
        self._put(fantasy={k: v for k, v in sent.items() if v > cutoff}, fantasy_swaps=found.get("swap", []))
        return n

    # ── the morning text ─────────────────────────────────────────────────────
    def morning(self, gather=None, force: bool = False) -> str:
        cfg = self.cfg()
        now = datetime.fromtimestamp(self.clock())
        h, m = _day_time(cfg["morning_time"], now.weekday(), (7, 0))
        start = now.replace(hour=h, minute=m, second=0, microsecond=0)
        cur = self._cur()
        today = now.date().isoformat()
        if not force:
            if cur.get("morning_day") == today or not (start <= now < start + timedelta(hours=4)):
                return ""
            self._put(morning_day=today)
        if not force and (not cfg["enabled"] or "morning" in cfg["off"]):
            return "off"
        parts = (gather or self._gather_morning)(cfg, now)
        text = sources.morning_text(today=now.date(), overnight=[] if force else self.alerts.take_held(), **parts)
        return self.alerts.scheduled("morning", text, force=force)

    def _gather_morning(self, cfg: dict, now: datetime) -> dict:
        def safe(fn, default):
            try:
                return fn()
            except Exception as exc:
                self.log(f"phone alerts: morning text skipped a part: {exc!r}")
                return default

        def canvas():
            from plugins.canvas_school import fetch_assignments
            items, notice = fetch_assignments("upcoming")
            return [] if notice else items

        day = now.replace(hour=0, minute=0, second=0, microsecond=0)
        cur = self._cur()
        return {
            "weather_line": safe(lambda: sources.weather(cfg["city"]), None),
            "events": safe(lambda: sources.calendar_events(day, day + timedelta(days=1)), None),
            "canvas": safe(canvas, []),
            "fantasy_swaps": list(cur.get("fantasy_swaps") or []),
            "packages": [p[2] for p in cur.get("pkg_recent") or [] if p[1] == "out_for_delivery"],
            "trading": [x for x in (safe(lambda: self._options_since(now - timedelta(days=1), "since yesterday"), None),
                                    safe(lambda: self._meme_since(now - timedelta(days=1), "overnight"), None)) if x],
            "shop": safe(lambda: __import__("worker.shop", fromlist=["overnight"]).overnight(
                (now - timedelta(days=1)).timestamp()), None),
        }

    # ── the trading day ──────────────────────────────────────────────────────
    def trading_daily(self, summary_fn=None, force: bool = False) -> str:
        cfg = self.cfg()
        now = datetime.fromtimestamp(self.clock())
        h, m = _hhmm(cfg["trading_time"], (13, 30))
        start = now.replace(hour=h, minute=m, second=0, microsecond=0)
        today = now.date().isoformat()
        if not force:
            if now.weekday() >= 5 or self._cur().get("trading_day") == today or not (start <= now < start + timedelta(hours=5)):
                return ""
            self._put(trading_day=today)
            if not cfg["enabled"] or "trading_daily" in cfg["off"]:
                return "off"
        text = (summary_fn or sources.trading_summary)()
        meme = None
        try:
            if "memecoin" not in cfg["off"]:            # memecoin texts off = no memecoin line in the summary either
                meme = self._meme_since(now - timedelta(days=1), "today")
        except Exception as exc:
            self.log(f"phone alerts: daily summary skipped the memecoin line: {exc!r}")
        if meme:
            text = f"{text}\n🪙 {meme}" if text else f"🪙 {meme}"
        return self.alerts.scheduled("trading_daily", f"📈 Paper trading today: {text}", force=force) if text else ""

    def on_request(self) -> str:
        """'Text me my morning summary now' / 'text me the trading summary now', from the plugin."""
        from core.phone_alerts import NOW_FLAG
        req = self.store.get(NOW_FLAG)
        if not req:
            return ""
        what, at = (req.get("kind"), float(req.get("at") or 0)) if isinstance(req, dict) else (req, 0.0)
        if self.clock() < at:                                   # "…in 3 minutes"
            return ""
        self.store.set(NOW_FLAG, "")
        if what == "morning":
            return self.morning(force=True)
        if what == "weekly":
            return self.weekly(force=True)
        if what == "ceo":
            return self.ceo(force=True)
        if what == "fantasy":
            text = sources.fantasy_summary()
            return self.alerts.scheduled("fantasy", "🏈 Fantasy this week:\n" + (text or "No league is connected."),
                                         force=True)
        return self.trading_daily(force=True)

    # ── Canvas ───────────────────────────────────────────────────────────────
    def canvas(self, fetch=None) -> int:
        if fetch is None:
            from plugins.canvas_school import fetch_assignments as fetch
        items, notice = fetch("upcoming")
        if notice:
            return 0
        now = datetime.fromtimestamp(self.clock())
        horizon = now + timedelta(hours=self.cfg()["canvas_hours"])
        warned = dict(self._cur().get("canvas") or {})
        n = 0
        for it in items:
            if it.get("overdue"):
                continue
            # The Canvas calendar feed gives only a date for work due at 11:59 PM.
            due_at = it.get("due_at") or (f"{it['due']}T23:59" if it.get("due") else "")
            try:
                when = datetime.fromisoformat(due_at)
            except ValueError:
                continue
            key = f"{it.get('course')}|{it.get('name')}|{due_at}"
            if now < when <= horizon and key not in warned:
                self.alerts.notify("canvas", f"📚 Due at {when.strftime('%-I:%M %p')}: "
                                             f"{_short(it.get('name'), 80)} ({_short(it.get('course'), 30)}).")
                warned[key] = when.timestamp()
                n += 1
        cutoff = self.clock() - 86400
        self._put(canvas={k: v for k, v in warned.items() if v > cutoff})
        return n


    # ── Canvas: due tonight, grades ──────────────────────────────────────────
    def canvas_tonight(self, fetch=None, force: bool = False) -> str:
        """At tonight_time, what's still due later today. With only the calendar feed Jarvis can't see
        submissions, so the text says so."""
        if not force:
            if not self._time_for("tonight_day", self.cfg()["tonight_time"], (20, 0), hours=3):
                return ""
            if not self._wants("canvas_tonight"):
                return "off"
        if fetch is None:
            from plugins.canvas_school import fetch_assignments as fetch
        items, notice = fetch("upcoming")
        if notice:
            return ""
        now = datetime.fromtimestamp(self.clock())
        today = now.date().isoformat()
        left, warned = [], dict(self._cur().get("canvas") or {})
        for it in items:
            if it.get("overdue") or it.get("due") != today:
                continue
            due_at = it.get("due_at") or f"{today}T23:59"
            try:
                when = datetime.fromisoformat(due_at)
            except ValueError:
                continue
            if when > now:
                left.append((when, it))
                warned[f"{it.get('course')}|{it.get('name')}|{due_at}"] = when.timestamp()   # no second text at 3 hours out
        if not left:
            return ""
        self._put(canvas=warned)
        from memory.config_manager import get_plugin_config
        feed_only = not str(get_plugin_config("canvas").get("token") or "").strip()
        head = "📚 Still due tonight" + (" (I can't see what you've turned in)" if feed_only else ", not turned in yet")
        text = head + ":\n" + "\n".join(f"• {sources.clock(w)}: {_short(it.get('name'), 70)} ({_short(it.get('course'), 30)})"
                                         for w, it in sorted(left, key=lambda x: x[0])[:6])
        return self.alerts.scheduled("canvas_tonight", text, force=force)

    def grades(self, fetch=None) -> int:
        if fetch is None:
            from plugins.canvas_school import fetch_grades as fetch
        cur = self._cur()
        now = datetime.fromtimestamp(self.clock()).astimezone()
        if "grades_since" not in cur:                       # first look: start from now, text no backlog
            self._put(grades_since=now.isoformat(), grades_seen=[])
            return 0
        # an hour of overlap (seen ids dedupe), but never more than two days back: a token added
        # weeks after the first look doesn't text a month of grades
        since = max(datetime.fromisoformat(cur["grades_since"]) - timedelta(hours=1), now - timedelta(days=2))
        items, notice = fetch(since)
        if notice:
            return 0
        seen = list(cur.get("grades_seen") or [])
        week = [g for g in cur.get("grades_week") or [] if self.clock() - g[0] < 7 * 86400]
        n = 0
        for g in items:
            if g["id"] in seen:
                continue
            seen.append(g["id"])
            try:
                pct = f" ({float(g['score']) / float(g['possible']) * 100:.0f}%)" if g.get("possible") else ""
                mark = f"{float(g['score']):g}/{float(g['possible']):g}{pct}" if g.get("possible") else f"{float(g['score']):g}"
            except (TypeError, ValueError):
                mark = g.get("grade") or "graded"
            self.alerts.notify("grades", f"🎓 Grade posted in {_short(g['course'], 30)}: {_short(g['name'], 60)}, {mark}.")
            week.append([self.clock(), f"{_short(g['name'], 35)} {mark}"])
            n += 1
        self._put(grades_since=now.isoformat(), grades_seen=seen[-300:], grades_week=week[-20:])
        return n

    # ── the bots: nightly review, memecoin trades ────────────────────────────
    def battery(self, power=None) -> str:
        """Plug the Mac in before it dies: a text at each BATTERY_WARN level while it runs on battery."""
        if power is None:
            from worker.runtime import read_power
            power = read_power()
        warned = list(self._cur().get("battery_warned") or [])
        if power.get("ac") is not False:                    # charging (or unknown): start over next time
            if warned:
                self._put(battery_warned=[])
            return ""
        pct = power.get("percent")
        hit = [lvl for lvl in BATTERY_WARN if isinstance(pct, int) and pct <= lvl and lvl not in warned]
        if not hit:
            return ""
        self._put(battery_warned=warned + hit)
        if not self._wants("battery"):
            return ""
        return self.alerts.scheduled("battery", f"🔋 Plug the Mac in: it's on battery at {pct}%. If it dies, the GTA "
                                                f"posts, videos and bots all stop until it's charged.")

    def bots_review(self, read=None) -> str:
        review = (read or sources.bots_review)()
        if not review or not review.get("generated"):
            return ""
        cur = self._cur()
        if cur.get("bots_review") == review["generated"]:
            return ""
        self._put(bots_review=review["generated"])
        if "bots_review" not in cur or review.get("dry_run") or not self._wants("bots_review"):
            return ""                                        # the first look is a baseline
        return self.alerts.scheduled("bots_review", f"🧠 The bots' nightly review: {review.get('speech') or 'done.'}")

    def memecoin(self, trades_fn=None, status_fn=None, hype_fn=None) -> int:
        trades = (trades_fn or sources.meme_trades)()
        cur = self._cur()
        done = int(cur.get("meme_lines", -1))
        n = 0
        if 0 <= done <= len(trades):
            for t in trades[done:]:
                text = self._meme_trade_text(t)
                if text:
                    self.alerts.notify("memecoin", text)
                    n += 1
        status = (status_fn or sources.meme_status)()
        moves = dict(cur.get("meme_moves") or {})
        live = set()
        try:
            fresh = bool(status) and self.clock() - _ts(status["heartbeat"]) < 600
        except (KeyError, TypeError, ValueError):
            fresh = False
        for p in (status or {}).get("positions") or [] if fresh else []:
            key = f"{p.get('symbol')}|{p.get('opened')}"
            live.add(key)
            try:
                change = float(p["change_pct"])
            except (KeyError, TypeError, ValueError):
                continue
            step = int(abs(change) // self.cfg()["meme_move"]) * (1 if change > 0 else -1)
            prev = int(moves.get(key, 0))
            if step and (abs(step) > abs(prev) or step * prev < 0):
                moves[key] = step
                self.alerts.notify("memecoin", f"🪙 {_short(p.get('symbol'), 15)} is {change:+.0f}% since the memecoin "
                                               f"bot bought it (simulated).")
                n += 1
        self._put(meme_lines=len(trades), meme_moves={k: v for k, v in moves.items() if k in live} if fresh else moves)
        return n + self._meme_profit(status if fresh else None) + self._meme_hype(hype_fn or sources.hype)

    def _meme_profit(self, status: Optional[dict]) -> int:
        """A text each time the account's total profit or loss since it started crosses another meme_profit_step dollars."""
        try:
            pnl = float(status["equity"]) - float(status["first_equity"])
        except (KeyError, TypeError, ValueError):
            return 0
        step_usd = float(self.cfg().get("meme_profit_step") or 25)
        step = int(abs(pnl) // step_usd) * (1 if pnl > 0 else -1)
        cur = self._cur()
        if "meme_profit" not in cur:                       # first look: a baseline, not a text
            self._put(meme_profit=step)
            return 0
        prev = int(cur["meme_profit"])
        if step == prev or (abs(step) < abs(prev) and step * prev >= 0):
            if abs(step) < abs(prev):
                self._put(meme_profit=step)                # gave some back: the next step up texts again
            return 0
        self._put(meme_profit=step)
        if step == 0:
            return 0
        word = "up" if pnl > 0 else "down"
        self.alerts.notify("memecoin", f"{'💰' if pnl > 0 else '📉'} The memecoin account is {word} ${abs(pnl):,.2f} since it started "
                                       f"(now ${float(status['equity']):,.2f}, simulated).")
        return 1

    def _meme_hype(self, hype_fn) -> int:
        """Text once when a coin turns hot; again only after it has cooled off."""
        reading = hype_fn()
        if not reading or self.clock() - _ts(reading.get("ts")) > 3 * 3600:
            return 0
        cur = self._cur()
        coins = reading.get("coins") or {}
        hot = sorted(s for s, c in coins.items() if c.get("level") == "hot")
        n = 0
        if "meme_hot" in cur:
            for s in hot:
                if s in cur["meme_hot"]:
                    continue
                c = coins[s]
                why = c.get("why") or (f"#{c['trending']} trending on CoinGecko" if c.get("trending")
                                       else f"{c.get('score')}x its usual buzz on Reddit, 4chan and volume")
                who = "confirmed hot by the Verifier" if reading.get("verified") else "getting hyped"
                self.alerts.notify("memecoin", f"🔥 {s.split('/')[0]} is {who}: {why}. The memecoin bot will buy it "
                                               "on a 1-day breakout instead of waiting for a 5-day one (simulated).")
                n += 1
        self._put(meme_hot=hot)
        return n

    @staticmethod
    def _meme_trade_text(t: dict) -> Optional[str]:
        sym = _short(t.get("symbol"), 15)
        try:
            if t.get("kind") == "buy":
                return (f"🪙 Memecoin bot bought {sym}: ${float(t['usd']):,.0f} at {sources.meme_price(t['price'])}, "
                        f"stop {sources.meme_price(t['stop'])} (simulated).")
            if t.get("kind") == "sell":
                why = f" ({_short(t.get('why'), 30)})" if t.get("why") else ""
                return f"🪙 Memecoin bot sold {sym}{why}: {float(t['pnl']):+,.2f} dollars (simulated)."
        except (KeyError, TypeError, ValueError):
            return None
        return None

    # ── Gumroad sales ────────────────────────────────────────────────────────
    def sales(self, fetch=None) -> int:
        fetch = fetch or sources.gumroad_sales
        today = datetime.fromtimestamp(self.clock()).date()
        found = fetch(today - timedelta(days=3))
        cur = self._cur()
        seen = list(cur.get("sales_seen") or [])
        week = [s for s in cur.get("sales_week") or [] if self.clock() - s < 7 * 86400]
        n = 0
        for sale in found:
            if sale["id"] in seen:
                continue
            seen.append(sale["id"])
            if "sales_seen" in cur and not sale["refunded"]:
                self.alerts.notify("sales", f"💰 Gumroad sale: {sale['product']}" +
                                   (f", {sale['price']}." if sale["price"] else "."))
                week.append(self.clock())
                n += 1
        self._put(sales_seen=seen[-300:], sales_week=week)
        return n

    # ── the CEO page: every business in one text ─────────────────────────────
    def ceo(self, force: bool = False) -> str:
        if not force:
            if not self._time_for("ceo_day", self.cfg()["ceo_time"], (7, 30)):
                return ""
            if not self._wants("ceo"):
                return "off"
        from worker import ceo
        return self.alerts.scheduled("ceo", ceo.page(self.clock()), force=force)

    # ── the Sunday recap ─────────────────────────────────────────────────────
    def weekly(self, gather=None, force: bool = False) -> str:
        now = datetime.fromtimestamp(self.clock())
        if not force:
            if now.weekday() != 6 or not self._time_for("weekly_day", self.cfg()["weekly_time"], (18, 0)):
                return ""
            if not self._wants("weekly"):
                return "off"
        text = sources.weekly_text(today=now.date(), **(gather or self._gather_weekly)(now))
        return self.alerts.scheduled("weekly", text, force=force)

    def _options_since(self, since: datetime, when: str) -> str:
        trades = self.store.events(since=since.timestamp(), kinds=["trade_result"])
        pnls = [(t["detail"].get("bot"), float(t["detail"]["pnl"])) for t in trades
                if (t.get("detail") or {}).get("pnl") is not None]
        if not pnls:
            return f"Options bots: no closed trades {when}."
        by_bot: dict = {}
        for bot, pnl in pnls:
            by_bot[bot] = by_bot.get(bot, 0.0) + pnl
        line = (f"Options bots: {sum(p for _, p in pnls):+,.0f} dollars on {len(pnls)} closed trades {when}, "
                f"{sum(1 for _, p in pnls if p > 0)} won")
        if len(by_bot) >= 2:
            best = max(by_bot, key=by_bot.get)
            line += f". Best bot: {best} ({by_bot[best]:+,.0f})"
        return line + " (simulated)."

    def _meme_since(self, since: datetime, when: str) -> Optional[str]:
        status = sources.meme_status()
        if not status:
            return None
        sells = [t for t in sources.meme_trades() if t.get("kind") == "sell" and t.get("pnl") is not None
                 and _ts(t.get("ts")) >= since.timestamp()]
        line = f"Memecoin account ${float(status['equity']):,.2f}"
        if status.get("first_equity"):
            line += f" ({float(status['equity']) - float(status['first_equity']):+,.2f} since it started)"
        if sells:
            line += f"; {len(sells)} closed {when}, {sum(float(t['pnl']) for t in sells):+,.2f}"
        elif status.get("positions"):
            line += f"; holding {len(status['positions'])}"
        return line + " (simulated)."

    def _gather_weekly(self, now: datetime) -> dict:
        def safe(fn, default):
            try:
                return fn()
            except Exception as exc:
                self.log(f"phone alerts: Sunday recap skipped a part: {exc!r}")
                return default

        week_ago = now - timedelta(days=7)

        trading = lambda: self._options_since(week_ago, "this week")
        memecoin = lambda: self._meme_since(week_ago, "this week")

        def canvas():
            from plugins.canvas_school import fetch_assignments
            items, notice = fetch_assignments("upcoming")
            return [] if notice else items

        cur = self._cur()
        monday = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        return {
            "trading": safe(trading, None),
            "memecoin": None if "memecoin" in self.cfg()["off"] else safe(memecoin, None),
            "grades": [g[1] for g in cur.get("grades_week") or [] if self.clock() - g[0] < 7 * 86400],
            "canvas": safe(canvas, []),
            "money": safe(lambda: sources.money_week(now.date()), None),
            "workouts": safe(lambda: sources.workouts_since(week_ago), None),
            "sales": len([s for s in cur.get("sales_week") or [] if self.clock() - s < 7 * 86400]),
            "events": safe(lambda: sources.calendar_events(monday, monday + timedelta(days=7)), None),
        }


class AlertService:
    """The worker's alert thread."""

    def __init__(self, store: Store, log: Callable[[str], None] = print):
        self.log = log
        self.alerts = Alerts(store, log=log)
        self.scanner = Scanner(store, self.alerts, log=log)
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last = {"email": 0.0, "canvas": 0.0, "calendar": 0.0, "fantasy": 0.0, "grades": 0.0, "sales": 0.0,
                      "battery": 0.0}

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True, name="phone-alerts")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _step(self, name: str, fn) -> None:
        try:
            fn()
        except Exception as exc:
            self.log(f"phone alerts: {name} check failed: {exc!r}")

    def run_once(self) -> None:
        self._step("test", self.alerts.test_if_asked)
        if not settings()["enabled"]:
            return
        now = time.time()
        self._step("reminders", self.scanner.reminders)
        self._step("events", self.scanner.events)
        if now - self._last["email"] >= EMAIL_EVERY:
            self._last["email"] = now
            self._step("email", self.scanner.email)
        self._step("memecoin", self.scanner.memecoin)
        self._step("bots review", self.scanner.bots_review)
        for name, every in (("calendar", CALENDAR_EVERY), ("canvas", CANVAS_EVERY), ("fantasy", FANTASY_EVERY),
                            ("grades", GRADES_EVERY), ("sales", SALES_EVERY), ("battery", BATTERY_EVERY)):
            if now - self._last[name] >= every:
                self._last[name] = now
                self._step(name, getattr(self.scanner, name))
        self._step("on request", self.scanner.on_request)
        self._step("morning", self.scanner.morning)          # before flush: it carries the overnight news
        self._step("trading", self.scanner.trading_daily)
        self._step("ceo", self.scanner.ceo)
        self._step("tonight", self.scanner.canvas_tonight)
        self._step("weekly", self.scanner.weekly)
        self._step("flush", self.alerts.flush)

    def _run(self) -> None:
        while not self._stop.is_set():
            self.run_once()
            self._stop.wait(PASS_SECONDS)
