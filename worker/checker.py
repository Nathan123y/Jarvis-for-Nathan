"""The checker: Jarvis's reviewer. What a crew says it did isn't counted as done until the checker has seen it.

The crews report their own results ("listed on eBay", "Short posted", "applied"), and a report is not proof. On
2026-12-01 a first look found 50 eBay products and 59 TikTok Shop products the shop had marked published that the
marketplace never took, and 21 more that Printify had deleted, all still counted as listed. Every 10 minutes this
goes through what the crews claim and checks each claim against the real thing:

  shop, jerseys   a product marked published on eBay, TikTok Shop or Etsy   Printify shows the marketplace took it
                                                                            (a listing link on file, or Printify's
                                                                            `external` listing id)
  clips, guides   a YouTube Short link                                      YouTube's public oEmbed answers for it
  internships     an application marked submitted                           the company's confirmation email came
                                                                            (the internship crew's inbox reader files it)

A claim is `waiting` until its grace time is up (TikTok reviews new products for up to a few days), then `verified`
or `failed` with the reason. Verified is settled. Failed is checked again every few hours for a week, in case it
goes through late. New failures are gathered and texted together, at most every 3 hours (phone alert kind "checks",
so only while you're away from the Mac), and the Home page shows them (Operations, "Checked work" and "Needs a
look"). Work from before the checker started is the backlog: one text sums it up once it has all been looked at.

Read-only: it never changes a crew's state or a listing. State: memory/checker.json.

    python3 -m worker.checker                    one pass now, then the summary
    python3 -m worker.checker status             the summary, no checking
    python3 -m worker.checker list [failed|waiting|verified]
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable, Optional

ROOT = Path(__file__).resolve().parents[1]
MEMORY = ROOT / "memory"
STATE = MEMORY / "checker.json"
PASS_SECONDS = 600
HOUR = 3600
DAY = 86400

# how far back claims are looked at, how long each kind gets before "not there" counts as a failure, and how long a
# failure keeps being checked again
LOOKBACK = {"printify": 30 * DAY, "youtube": 14 * DAY, "confirmation": 21 * DAY}
GRACE = {"ebay": 2 * HOUR, "etsy": 2 * HOUR, "tiktok": 72 * HOUR, "youtube": 2 * HOUR, "confirmation": 48 * HOUR}
RECHECK_WAITING = HOUR
RECHECK_FAILED = 6 * HOUR
GIVE_UP = 7 * DAY                       # after this past the grace time a failure stays failed without more checks
NEVER = 4102444800.0                    # "next check" of a claim that is no longer checked (year 2100)
TEXT_EVERY = 3 * HOUR                   # new failures are gathered and texted together at most this often
MAX_CHECKS = 250                        # network checks per pass (the first pass works through a backlog)
SPACING = 0.2                           # seconds between Printify calls
KEEP = 2000                             # claims kept in the state file
MARKET = {"ebay": "eBay", "tiktok": "TikTok Shop", "etsy": "Etsy"}


# ---- what the crews claim ----

def _load(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _name(d: dict) -> str:
    text = str(d.get("slogan") or d.get("concept") or d.get("title") or d.get("id") or "design")
    text = " ".join(text.split())
    return text if len(text) <= 48 else text[:47].rstrip() + "…"


def listing_claims(state: dict, crew: str) -> list[dict]:
    """Every product a shop state file marks published on eBay, TikTok Shop or Etsy (not the Pop-Up Store: that is
    Printify's own shop, nothing to take it)."""
    out = []
    for d in state.get("designs") or []:
        if not isinstance(d, dict):
            continue
        places = [(ch, prods) for ch, prods in (d.get("channels") or {}).items() if ch in MARKET]
        if d.get("products"):
            places.append(("etsy", d["products"]))          # the original Etsy listings live in `products`
        for ch, prods in places:
            for kind, p in (prods or {}).items():
                if not isinstance(p, dict) or not p.get("published") or not p.get("id"):
                    continue
                out.append({"id": f"{crew.lower()}:{ch}:{p['id']}", "crew": crew, "check": "printify",
                            "what": f"{_name(d)} {kind} on {MARKET[ch]}", "market": ch,
                            "at": float(p.get("listed_at") or d.get("made") or 0),
                            "ref": {"shop": p.get("shop"), "product": p["id"]}, "link": str(p.get("url") or "")})
    return out


def youtube_id(link: str) -> str:
    m = re.search(r"(?:shorts/|youtu\.be/|v=)([\w-]{11})", link or "")
    return m.group(1) if m else ""


def video_claims(state: dict, crew: str, field: str) -> list[dict]:
    out = []
    for v in state.get("videos") or []:
        if not isinstance(v, dict):
            continue
        vid = youtube_id(str(v.get(field) or ""))
        if not vid:
            continue
        title = " ".join(str(v.get("title") or "video").split())[:60]
        out.append({"id": f"{crew.lower()}:yt:{vid}", "crew": crew, "check": "youtube", "market": "youtube",
                    "what": f"YouTube Short \"{title}\"", "at": float(v.get("at") or v.get("made") or 0),
                    "ref": {"video": vid}, "link": f"https://youtube.com/shorts/{vid}"})
    return out


def application_claims(state: dict) -> list[dict]:
    jobs = state.get("jobs") or {}
    out = []
    for j in (jobs.values() if isinstance(jobs, dict) else jobs):
        if not isinstance(j, dict) or j.get("status") not in ("applied", "replied") or not j.get("applied_at"):
            continue
        out.append({"id": f"internships:{j.get('id')}", "crew": "Internships", "check": "confirmation",
                    "market": "confirmation", "what": f"application to {j.get('company', '?')} ({j.get('title', '')[:50]})",
                    "at": float(j["applied_at"]), "ref": {"job": j.get("id")}, "link": str(j.get("url") or ""),
                    "replied": bool(j.get("replies")) or j.get("status") == "replied"})
    return out


def gather(memory: Path = MEMORY) -> list[dict]:
    claims = []
    claims += listing_claims(_load(memory / "etsy_shop.json"), "Shop")
    claims += listing_claims(_load(memory / "jersey.json"), "Jerseys")
    claims += video_claims(_load(memory / "clips.json"), "Clips", "youtube")
    claims += video_claims(_load(memory / "guides.json"), "Guides", "link")
    claims += application_claims(_load(memory / "internships.json"))
    return claims


# ---- looking for ourselves ----

class Unknown(Exception):
    """The check itself couldn't run (no network, rate limit): try again later, change nothing."""


def printify_token() -> str:
    try:
        from memory.config_manager import get_plugin_config
        return str(get_plugin_config("printify").get("token") or "").strip()
    except Exception:
        return ""


def printify_product(shop, product: str, token: str) -> Optional[dict]:
    """The product as Printify has it, None when Printify says it doesn't exist (404)."""
    req = urllib.request.Request(f"https://api.printify.com/v1/shops/{shop}/products/{product}.json",
                                 headers={"Authorization": f"Bearer {token}", "User-Agent": "Jarvis"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise Unknown(f"Printify answered {exc.code}")
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise Unknown(f"Printify didn't answer: {exc}")


def youtube_public(video: str) -> tuple[bool, str]:
    """(is it public, why not). YouTube's oEmbed answers 200 for a public or unlisted video, 401/403 for a private
    one, 404 for one that doesn't exist (deleted, or the upload never finished)."""
    url = "https://www.youtube.com/oembed?format=json&url=" + urllib.parse.quote(f"https://www.youtube.com/shorts/{video}", safe="")
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=20):
            return True, ""
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return False, "it's private on YouTube, so nobody can see it"
        if exc.code == 404:
            return False, "YouTube has no such video (deleted, or the upload never finished)"
        raise Unknown(f"YouTube answered {exc.code}")
    except (urllib.error.URLError, OSError) as exc:
        raise Unknown(f"YouTube didn't answer: {exc}")


class Checker:
    def __init__(self, *, state_path: Path = STATE, memory: Path = MEMORY, clock: Callable[[], float] = time.time,
                 product: Callable = None, youtube: Callable = None, token: Callable[[], str] = printify_token,
                 notify: Optional[Callable[[str, str], str]] = None, announce: Optional[Callable[[str, str], str]] = None,
                 log: Callable[[str], None] = print, sleep: Callable[[float], None] = time.sleep):
        self.state_path, self.memory, self.clock, self.log, self.sleep = Path(state_path), Path(memory), clock, log, sleep
        self._product = product or printify_product
        self._youtube = youtube or youtube_public
        self._token = token
        self.notify = notify or (lambda kind, text: "off")       # an alert: texted while you're away
        self.announce = announce or self.notify                  # the one-off backlog summary: texted either way
        self._lock = threading.Lock()

    # state
    def load(self) -> dict:
        st = _load(self.state_path)
        st.setdefault("claims", {})
        return st

    def save(self, st: dict) -> None:
        claims = st["claims"]
        if len(claims) > KEEP:                              # forget the oldest settled ones first
            order = sorted(claims, key=lambda k: (claims[k].get("status") != "verified", claims[k].get("at", 0)))
            for k in order[:len(claims) - KEEP]:
                del claims[k]
        tmp = self.state_path.with_suffix(".tmp")
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(st, indent=1))
        os.replace(tmp, self.state_path)

    # one claim
    def _look(self, c: dict, rec: dict, token: str) -> tuple[Optional[bool], str]:
        """(True verified / False not there / None can't tell yet, detail)"""
        if c["check"] == "printify":
            if c.get("link"):
                return True, "listing link on file"
            if not token:
                raise Unknown("no Printify token")
            p = self._product(c["ref"]["shop"], c["ref"]["product"], token)
            self.sleep(SPACING)
            if p is None:
                return False, "Printify has deleted this product, but the crew still counts it as listed"
            ext = p.get("external") or {}
            if ext.get("id") or ext.get("handle"):
                return True, str(ext.get("handle") or "")
            if p.get("is_locked"):
                return None, "still publishing"
            return False, f"{MARKET.get(c['market'], c['market'])} never took it (Printify has no listing for it)"
        if c["check"] == "youtube":
            ok, why = self._youtube(c["ref"]["video"])
            return (True, "") if ok else (False, why)
        if c["check"] == "confirmation":
            return (True, "confirmation email received") if c.get("replied") else \
                (False, "no confirmation email from the company; the application may not have gone through")
        return None, "unknown check"

    def _due(self, rec: dict, now: float) -> bool:
        if rec.get("status") == "verified":
            return False
        return now >= float(rec.get("next", 0))

    # a pass
    def run_once(self) -> dict:
        with self._lock:
            return self._run_once()

    def _run_once(self) -> dict:
        now = self.clock()
        st = self.load()
        started = float(st.get("started") or now)
        announced = bool(st.get("announced"))     # the backlog's one summary has gone out
        claims = [c for c in gather(self.memory) if c["at"] and now - c["at"] <= LOOKBACK[c["check"]]]
        token, checks, unknown, skipped = None, 0, 0, 0
        for c in sorted(claims, key=lambda c: -c["at"]):              # newest first: they matter most
            rec = st["claims"].setdefault(c["id"], {"status": "waiting", "first_seen": now})
            rec.update(crew=c["crew"], what=c["what"], at=c["at"], market=c["market"], link=c.get("link") or rec.get("link", ""))
            if not self._due(rec, now):
                continue
            network = c["check"] in ("printify", "youtube") and not (c["check"] == "printify" and c.get("link"))
            if network and checks >= MAX_CHECKS:
                skipped += 1
                continue
            if c["check"] == "printify" and token is None:
                token = self._token() or ""
            try:
                verdict, detail = self._look(c, rec, token or "")
            except Unknown as exc:
                unknown += 1
                rec["next"] = now + RECHECK_WAITING
                rec["note"] = str(exc)[:120]
                continue
            finally:
                if network:
                    checks += 1
            rec["checked"] = now
            rec.pop("note", None)
            grace_end = c["at"] + GRACE[c["market"]]
            if verdict:
                if rec.get("status") == "failed":
                    self.log(f"checker: verified after all: {c['crew']}, {c['what']}")
                    st["outbox"] = [i for i in st.get("outbox") or [] if (i["crew"], i["what"]) != (c["crew"], c["what"])]
                rec.update(status="verified", detail=detail, verified_at=now)
                rec.pop("next", None)
            elif verdict is None or now < grace_end:
                rec.update(status="waiting", detail=detail or "not there yet")
                rec["next"] = min(now + RECHECK_WAITING, grace_end) if now < grace_end else now + RECHECK_WAITING
            else:
                if rec.get("status") != "failed":
                    rec["failed_at"] = now
                    # work from before the checker started is the backlog: one summary, not a text (or log line) each
                    if announced and c["at"] >= started - HOUR:
                        self.log(f"checker: NOT VERIFIED: {c['crew']}, {c['what']}: {detail}")
                        st.setdefault("outbox", []).append({"crew": c["crew"], "what": c["what"], "detail": detail,
                                                            "market": c["market"]})
                rec.update(status="failed", detail=detail)
                rec["next"] = now + RECHECK_FAILED if now - grace_end < GIVE_UP else NEVER
        st["last_pass"] = now
        st["last_checks"] = checks
        st["started"] = started
        announce = not announced and not skipped      # the whole backlog has been looked at
        if announce:
            st["announced"] = now
        self.save(st)
        summary = self.summary(st, now)
        if announce:
            self.log("checker: first full look: " + summary_text(summary, now))
            self._first_text(summary)
        outbox = st.get("outbox") or []
        if outbox and now - float(st.get("last_text") or 0) >= TEXT_EVERY:
            if self.notify("checks", failure_text(outbox)) in ("sent", "held", "off"):   # not "present": try later
                st["outbox"], st["last_text"] = [], now
                self.save(st)
        if checks:
            self.log(f"checker: pass done, {checks} checked, {summary['verified']} verified, "
                     f"{summary['failed']} not verified, {summary['waiting']} waiting" + (f", {unknown} couldn't be checked" if unknown else ""))
        return summary

    # telling the user
    def _first_text(self, s: dict) -> None:
        if not s["failed"]:
            return
        groups = ", ".join(f"{n} {what}" for what, n in s["failed_groups"][:4])
        self.announce("checks", f"🔎 The checker is on: from now on nothing a crew reports counts as done until I've seen "
                    f"it myself. First look: {s['verified']} verified, {s['failed']} didn't hold up ({groups}). "
                    f"Details on Home → Operations.")

    # reading
    def summary(self, st: Optional[dict] = None, now: Optional[float] = None) -> dict:
        st = st if st is not None else self.load()
        now = now if now is not None else self.clock()
        recs = list(st.get("claims", {}).values())
        failed = sorted((r for r in recs if r.get("status") == "failed"), key=lambda r: -r.get("at", 0))
        groups: dict[str, int] = {}
        for r in failed:
            key = GROUP.get(r.get("market"), "other")
            groups[key] = groups.get(key, 0) + 1
        day = now - DAY
        return {"last_pass": st.get("last_pass"), "started": st.get("started"),
                "verified": sum(r.get("status") == "verified" for r in recs),
                "verified_today": sum(r.get("status") == "verified" and r.get("verified_at", 0) >= day for r in recs),
                "failed": len(failed), "waiting": sum(r.get("status") == "waiting" for r in recs),
                "failed_groups": sorted(groups.items(), key=lambda kv: -kv[1]),
                "failures": [{k: r.get(k) for k in ("crew", "what", "detail", "at", "link", "failed_at")} for r in failed[:40]],
                "recent_verified": [{k: r.get(k) for k in ("crew", "what", "at", "link")}
                                    for r in sorted((r for r in recs if r.get("status") == "verified"),
                                                    key=lambda r: -r.get("verified_at", 0))[:8]]}


GROUP = {"ebay": "eBay listings", "tiktok": "TikTok Shop listings", "etsy": "Etsy listings",
         "youtube": "YouTube Shorts", "confirmation": "internship applications"}


def failure_text(items: list) -> str:
    """One text for the failures gathered since the last one: each named when there are a few, counted when many."""
    n = len(items)
    head = f"🔎 Checker: {n} thing{'s' if n > 1 else ''} a crew reported didn't hold up"
    if n <= 4:
        body = "\n".join(f"• {i['crew']}: {i['what']}: {i['detail']}" for i in items)
    else:
        groups: dict[str, list] = {}
        for i in items:
            groups.setdefault(GROUP.get(i.get("market"), "other"), []).append(i)
        body = "\n".join(f"• {len(g)} {name}: {g[0]['detail']}" for name, g in sorted(groups.items(), key=lambda kv: -len(kv[1])))
    return f"{head}:\n{body}\nDetails on Home → Operations."


def summary_text(s: dict, now: Optional[float] = None) -> str:
    now = now or time.time()
    if not s.get("last_pass"):
        return "The checker hasn't run yet."
    mins = round((now - s["last_pass"]) / 60)
    head = (f"Checker (last pass {mins} min ago): {s['verified']} verified ({s['verified_today']} in the last day), "
            f"{s['failed']} didn't hold up, {s['waiting']} waiting.")
    if s["failed_groups"]:
        head += " Not verified: " + ", ".join(f"{n} {what}" for what, n in s["failed_groups"]) + "."
    return head


class CheckerService:
    """The checker's thread inside the worker."""

    def __init__(self, log: Callable[[str], None] = print, notify: Optional[Callable[[str, str], str]] = None,
                 announce: Optional[Callable[[str, str], str]] = None):
        self.checker = Checker(log=log, notify=notify, announce=announce)
        self.log = log
        self._stop = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True, name="checker").start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        self._stop.wait(90)                                   # let the crews start first
        while not self._stop.is_set():
            try:
                self.checker.run_once()
            except Exception as exc:
                self.log(f"checker: pass failed: {exc!r}")
            self._stop.wait(PASS_SECONDS)


def main(argv: list[str]) -> int:
    cmd = argv[0] if argv else "run"
    c = Checker(notify=lambda kind, text: print(f"[would text] {text}") or "off")
    if cmd == "run":
        print(summary_text(c.run_once()))
    elif cmd == "status":
        print(summary_text(c.summary()))
    elif cmd == "list":
        want = argv[1] if len(argv) > 1 else "failed"
        recs = sorted((r for r in c.load()["claims"].values() if r.get("status") == want), key=lambda r: -r.get("at", 0))
        for r in recs[:60]:
            when = time.strftime("%m-%d %H:%M", time.localtime(r.get("at", 0)))
            print(f"{when}  {r.get('crew')}: {r.get('what')}  [{r.get('detail', '')}] {r.get('link', '')}")
        print(f"{len(recs)} {want}")
    else:
        print(__doc__)
        return 1
    return 0


if __name__ == "__main__":
    import sys
    raise SystemExit(main(sys.argv[1:]))
