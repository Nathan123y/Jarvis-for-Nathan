"""The trading bots' journal in the Obsidian brain: every paper trade with why it won or lost, and what the
winning and losing days have in common.

worker/brain_feed.py calls catch_up() once a minute. It does work only after each close (16:15 New York time,
when every bot is flat), and its first run fills in every day since the Nov 16 setup. It reads
~/optionsbots/data/native/paper.db read-only and writes:

    Jarvis Brain/Trading Journal/Trades YYYY-MM-DD.md   one page per trading day: the market, each trade and why
    Jarvis Brain/Trading Journal/Trading Lessons.md     patterns across every day since SINCE, with counts
    Jarvis Brain/Trading Journal/Winning Playbook.md    the habits the winning trades share, and whether they repeat
    ~/optionsbots/data/learn/playbook.json             each bot's "How I win" notes, shown in its dashboard office

plus one line in the day's log. A habit is learned only from the days before the one it is checked on, so the habit
check on each day page is a fair test of whether it keeps working. It never changes a bot. The setup is frozen until the January review, and a
pattern becomes a rule only after it holds on two years of bars (the bar learn.py uses each night). These pages
are the evidence for that review.
"""
from __future__ import annotations

import bisect
import json
import sqlite3
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from statistics import mean
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
SINCE = date(2026, 11, 16)          # the setup the bots are frozen on
READY = time(16, 15)                # every bot is flat by 15:45
FOLDER = "Trading Journal"
LESSONS = "Trading Lessons"
MARKET = ("SPY", "QQQ", "IWM")      # "the market" = where most of these three were going
FLAT = 0.002                        # under 0.2% from the open = a flat morning
NO_GAP = 0.001
MIN_N = 10                          # a group needs this many trades before it is called a pattern
EDGE = 0.10                         # ...and must differ from the rest by 10 points a trade
END = {"drive": time(12, 50), "orb-day": time(15, 45), "orb-scalp": time(15, 45)}
_TS = "%Y-%m-%dT%H:%M:%S"

KIND_NAME = {"drive": "Open drive (in at 9:45, out by 12:50)", "orb-day": "Opening range, day",
             "orb-scalp": "Opening range, scalp", "other": "Other"}
EXIT_NAME = {"TIME_EXIT": "time exit", "UNDERLYING_TARGET": "price target", "PROTECT_GAIN": "gain lock",
             "STOP_LOSS": "30% premium stop", "UNDERLYING_STOP": "price stop", None: "closed by hand"}
WHY = {  # one trade, several trades
    "rode": ("rode the move to the time exit", "rode the move to the time exit"),
    "target": ("hit its price target", "hit their price targets"),
    "locked": ("locked in a gain when the move slowed", "locked in gains when the move slowed"),
    "won": ("closed for a gain", "closed for gains"),
    "shaken": ("was stopped out, then the price came back its way (holding would have won)",
               "were stopped out, then the price came back their way (holding would have won)"),
    "wrong_way": ("went the wrong way and the price kept going against it",
                  "went the wrong way and the price kept going against them"),
    "stalled": ("stalled, so the time exit sold it for less", "stalled, so the time exit sold them for less"),
    "by_hand": ("was closed outside its rules (by hand or a liquidation)",
                "were closed outside their rules (by hand or a liquidation)"),
    "lost": ("closed for a loss", "closed for losses"),
}


def why(key: str, n: int = 1) -> str:
    return WHY[key][0 if n == 1 else 1]
DAY_NAME = {"trend": "a trend day (the market kept going the way it opened)",
            "reversal": "a reversal day (the market turned against its opening move)",
            "faded": "a fading day (the opening move shrank but held)",
            "flat": "a flat, choppy morning", None: "unknown (the engine missed the morning)"}


# ── reading the bots' database ───────────────────────────────────────────────

def _utc(ts) -> datetime:
    return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).astimezone(timezone.utc)


def _bounds(day: date) -> tuple[str, str]:
    a = datetime.combine(day, time(0), ET).astimezone(timezone.utc)
    b = datetime.combine(day + timedelta(days=1), time(0), ET).astimezone(timezone.utc)
    return a.strftime(_TS), b.strftime(_TS)


def kind_of(bot: str) -> str:
    bot = bot or ""
    if bot.endswith("-drive"):
        return "drive"
    if "orb" in bot:
        return "orb-scalp" if "scalp" in bot else "orb-day"
    return "other"


class Tape:
    """One symbol's price through a day, from the drive bots' minute-by-minute evaluations."""

    def __init__(self, points, session_open=None, prev_close=None):
        pts = sorted(points)
        self.times = [t for t, _ in pts]
        self.prices = [p for _, p in pts]
        self.open = session_open or (self.prices[0] if self.prices else None)
        self.prev = prev_close

    def at(self, when: datetime):
        i = bisect.bisect_right(self.times, when)
        return self.prices[i - 1] if i else None

    def move(self, when: datetime):
        px = self.at(when)
        return px / self.open - 1 if px and self.open else None

    @property
    def gap(self):
        return self.open / self.prev - 1 if self.open and self.prev else None


def _at(day: date, t: time) -> datetime:
    return datetime.combine(day, t, ET)


def load_day(con: sqlite3.Connection, day: date) -> dict:
    a, b = _bounds(day)

    def events(kind):
        return [(_utc(r[0]), r[1], json.loads(r[2] or "{}")) for r in con.execute(
            "SELECT recorded_at, bot_id, payload_json FROM events WHERE type = ? AND recorded_at >= ? "
            "AND recorded_at < ? ORDER BY seq", (kind, a, b))]

    fills = [dict(zip(("bot", "side", "contract_id", "contract", "qty", "price", "fee", "ts"), r)) for r in con.execute(
        "SELECT bot_id, side, contract_id, contract_json, quantity, price, fee, ts FROM fills "
        "WHERE ts >= ? AND ts < ? ORDER BY seq", (a, b))]
    points, opens = defaultdict(list), {}
    for ts, sym, close, so in con.execute(
            "SELECT recorded_at, json_extract(payload_json, '$.symbol'), json_extract(payload_json, '$.close'), "
            "json_extract(payload_json, '$.session_open') FROM events WHERE type = 'STRATEGY_EVALUATION' "
            "AND bot_id LIKE '%-drive' AND recorded_at >= ? AND recorded_at < ?", (a, b)):
        if sym and close is not None:
            points[sym].append((_utc(ts).astimezone(ET), float(close)))
        if sym and so is not None:
            opens[sym] = float(so)
    tapes = {}
    for sym, pts in points.items():
        prev = con.execute(
            "SELECT recorded_at, json_extract(payload_json, '$.close') FROM events WHERE type = 'STRATEGY_EVALUATION' "
            "AND bot_id = ? AND recorded_at < ? AND recorded_at >= ? ORDER BY seq DESC LIMIT 1",
            (f"{sym.lower()}-drive", a, _bounds(day - timedelta(days=4))[0])).fetchone()
        tapes[sym] = Tape(pts, opens.get(sym), float(prev[1]) if prev and prev[1] is not None else None)
    snap = con.execute("SELECT payload_json FROM events WHERE type = 'ACCOUNT_SNAPSHOT' AND recorded_at >= ? "
                       "AND recorded_at < ? ORDER BY seq DESC LIMIT 1", (a, b)).fetchone()
    equity = None
    if snap:
        try:
            equity = float(json.loads(snap[0]).get("equity"))
        except (TypeError, ValueError):
            pass
    halted = bool(events("RISK_HALT_SET"))
    trades, still_open = pair(fills)
    signals, exits = events("SIGNAL"), events("EXIT_SIGNAL")
    for t in trades:
        explain(t, day, tapes, signals, exits)
    return {"day": day, "trades": trades, "open": still_open, "tapes": tapes, "equity": equity, "halted": halted,
            "kind": day_kind(tapes.get("SPY"), day)}


def pair(fills: list[dict]) -> tuple[list[dict], list[dict]]:
    """Buys and sells → whole round trips (a position opened and taken back to zero), oldest first."""
    held: dict[tuple, dict] = {}
    done = []
    for f in fills:
        key = (f["bot"], f["contract_id"])
        q, p, fee = int(f["qty"]), float(f["price"]), float(f.get("fee") or 0)
        if str(f["side"]).startswith("BUY"):
            try:
                c = json.loads(f.get("contract") or "{}")
            except ValueError:
                c = {}
            t = held.setdefault(key, {"bot": f["bot"], "kind": kind_of(f["bot"]), "contract": key[1],
                                      "sym": c.get("underlying") or key[1][:3], "right": c.get("right") or "",
                                      "strike": c.get("strike"), "qty": 0, "cost": 0.0, "sold": 0, "got": 0.0,
                                      "fees": 0.0, "t_in": _utc(f["ts"]), "t_out": None})
            t["qty"] += q
            t["cost"] += q * p
            t["fees"] += fee
            continue
        t = held.get(key)
        if t is None:
            continue
        t["sold"] += q
        t["got"] += q * p
        t["fees"] += fee
        t["t_out"] = _utc(f["ts"])
        if t["sold"] >= t["qty"]:
            done.append(held.pop(key))
    for t in done:
        t["entry"] = t["cost"] / t["qty"]
        t["exit"] = t["got"] / t["sold"]
        t["pnl"] = round((t["got"] - t["cost"]) * 100 - t["fees"], 2)
        t["pct"] = (t["exit"] / t["entry"] - 1) if t["entry"] else 0.0
        t["dir"] = 1 if t["right"] == "C" else -1
    return done, list(held.values())


def _market(tapes: dict, when: datetime):
    """+1 / -1 when at least two of SPY, QQQ and IWM were on that side of their open, else 0."""
    signs = [1 if m > 0 else -1 for m in (tapes[s].move(when) if s in tapes else None for s in MARKET) if m]
    up, down = signs.count(1), signs.count(-1)
    return 1 if up >= 2 else -1 if down >= 2 else 0


def explain(t: dict, day: date, tapes: dict, signals: list, exits: list) -> None:
    sig = [s for s in signals if s[1] == t["bot"] and s[0] <= t["t_in"]]
    t["signal"] = sig[-1][2].get("reason") if sig else None
    ex = [e for e in exits if e[1] == t["bot"] and e[2].get("contract_id") == t["contract"]
          and e[0] <= t["t_out"] + timedelta(seconds=90)]
    t["exit_reason"] = ex[-1][2].get("reason") if ex else None
    tape = tapes.get(t["sym"])
    t_in, t_out = t["t_in"].astimezone(ET), t["t_out"].astimezone(ET)
    t["open_move"] = tape.move(t_in) if tape else None
    t["gap"] = tape.gap if tape else None
    mk = _market(tapes, t_in)
    t["with_market"] = None if not mk else mk == t["dir"]
    px_in, px_out = (tape.at(t_in), tape.at(t_out)) if tape else (None, None)
    px_end = tape.at(_at(day, END.get(t["kind"], time(15, 45)))) if tape else None
    t["held_move"] = t["dir"] * (px_out / px_in - 1) if px_in and px_out else None
    t["after_move"] = t["dir"] * (px_end / px_in - 1) if px_in and px_end and px_end is not px_out else None
    t["why"] = judge(t)


def judge(t: dict) -> str:
    r = t.get("exit_reason")
    if t["pnl"] > 0:
        return {"TIME_EXIT": "rode", "UNDERLYING_TARGET": "target", "PROTECT_GAIN": "locked"}.get(r, "won")
    if r in ("STOP_LOSS", "UNDERLYING_STOP"):
        return "shaken" if (t.get("after_move") or 0) > 0 else "wrong_way"
    if r == "TIME_EXIT":
        return "stalled"
    return "by_hand" if r is None else "lost"


def day_kind(spy: Tape | None, day: date):
    if spy is None:
        return None
    early, late = spy.move(_at(day, time(9, 45))), spy.move(_at(day, time(12, 50)))
    if early is None or late is None:
        return None
    if abs(late) < FLAT:
        return "flat"
    if early * late < 0:
        return "reversal"
    return "trend" if abs(late) >= abs(early) else "faded"


# ── writing it down ──────────────────────────────────────────────────────────

def money(x: float) -> str:
    return f"{'+' if x >= 0 else '−'}${abs(x):,.0f}"


def pct(x, digits: int = 0) -> str:
    if x is None:
        return "?"
    return f"{'+' if x >= 0 else '−'}{abs(x) * 100:.{digits}f}%"


def _clock(dt: datetime) -> str:
    return dt.astimezone(ET).strftime("%-I:%M")


def page_name(day: date) -> str:
    return f"Trades {day.isoformat()}"


def _direction(x) -> str:
    return "up" if x and x > 0 else "down" if x and x < 0 else "flat"


def market_text(d: dict) -> str:
    day, tapes = d["day"], d["tapes"]
    parts = []
    for sym in dict.fromkeys(list(MARKET) + [t["sym"] for t in d["trades"]]):
        tape = tapes.get(sym)
        if not tape:
            continue
        e, l, c = (tape.move(_at(day, x)) for x in (time(9, 45), time(12, 50), time(16, 0)))
        turned = " (turned)" if e and l and e * l < 0 else ""
        parts.append(f"{sym} {pct(e, 2)} at 9:45 → {pct(l, 2)} by 12:50 → {pct(c, 2)} at the close{turned}")
    spy = tapes.get("SPY")
    gap = (f" SPY opened {abs(spy.gap) * 100:.2f}% {'above' if spy.gap >= 0 else 'below'} the day before's close."
           if spy and spy.gap is not None else "")
    return f"{DAY_NAME[d['kind']].capitalize()}.{gap}\n" + "".join(f"- {p}\n" for p in parts)


def _way(x: float) -> str:
    return f"{abs(x) * 100:.2f}% its way" if x >= 0 else f"{abs(x) * 100:.2f}% against it"


def _because(signal) -> str:
    s = str(signal or "")
    if not s:
        return ""
    if s.startswith("ORB"):
        return " on a break out of the opening range"
    return f" because it was {s}"


def trade_line(t: dict) -> str:
    side = "call" if t["right"] == "C" else "put"
    mk = {True: "with the market", False: "against the market", None: "market mixed"}[t["with_market"]]
    held = f" While held, {t['sym']} moved {_way(t['held_move'])}." if t["held_move"] is not None else ""
    after = ""
    if t["why"] in ("shaken", "wrong_way", "stalled") and t["after_move"] is not None:
        after = f" By {END[t['kind']].strftime('%-I:%M') if t['kind'] in END else 'the end'} it was {_way(t['after_move'])}."
    return (f"**{t['bot']}** {money(t['pnl'])} ({pct(t['pct'])}): bought {t['qty']} {t['sym']} {t['strike']} {side}"
            f"{'s' if t['qty'] != 1 else ''} at ${t['entry']:.2f} at {_clock(t['t_in'])}"
            f"{_because(t['signal'])} ({mk}). "
            f"Sold at ${t['exit']:.2f} at {_clock(t['t_out'])} ({EXIT_NAME.get(t['exit_reason'], t['exit_reason'])})."
            f"{held}{after} It {why(t['why'])}.")


def summary(d: dict) -> str:
    """One sentence: what won, what lost, and the kind of day."""
    def group(ts):
        by = defaultdict(list)
        for t in ts:
            by[t["why"]].append(t)
        out = []
        for key, g in by.items():
            names = [f"{t['sym']} {t['kind'].replace('orb-', 'ORB ')} {'call' if t['right'] == 'C' else 'put'}"
                     + (" (against the market)" if t["with_market"] is False else "") for t in g]
            names = ", ".join(names[:-1]) + " and " + names[-1] if len(names) > 1 else names[0]
            out.append(f"{names} {why(key, len(g)).split(' (h')[0]} ({money(sum(t['pnl'] for t in g))})")
        return "; ".join(out)
    won = [t for t in d["trades"] if t["pnl"] > 0]
    lost = [t for t in d["trades"] if t["pnl"] <= 0]
    kind = (d["kind"] or "unknown").replace("trend", "trend day").replace("reversal", "reversal day") \
        .replace("faded", "fading day").replace("flat", "flat morning")
    spy = d["tapes"].get("SPY")
    if spy and d["kind"] in ("trend", "faded"):
        kind += f" {_direction(spy.move(_at(d['day'], time(12, 50))))}"
    bits = [f"{kind}"]
    if won:
        bits.append("won: " + group(won))
    if lost:
        bits.append("lost: " + group(lost))
    return ". ".join(b[0].upper() + b[1:] for b in bits) + "."


def day_page(d: dict, prev: str | None = None, nxt: str | None = None) -> str:
    day, trades = d["day"], d["trades"]
    total = sum(t["pnl"] for t in trades)
    w = sum(t["pnl"] > 0 for t in trades)
    nav = " · ".join(x for x in (f"before: [[{prev}]]" if prev else "", f"after: [[{nxt}]]" if nxt else "") if x)
    lines = [
        "---", "tags: [trading-journal]", f"day: {day.isoformat()}", f"pnl: {round(total)}",
        f"day_type: {d['kind'] or 'unknown'}", "---",
        f"# {day.strftime('%a %b')} {day.day}: {money(total)} ({w} won, {len(trades) - w} lost)",
        f"[[Trading]] · [[{LESSONS}]] · the day's log: [[{day.isoformat()}]]" + (f" · {nav}" if nav else ""),
        "",
        f"Account after the close: ${d['equity']:,.0f}." if d.get("equity") else None,
        "The $600 daily loss stop tripped, so no new trades were opened after it." if d.get("halted") else None,
        "Times are New York time. Paper money.",
        "", "## In one line", summary(d),
        "", "## The market", market_text(d),
        "## Each trade",
    ]
    lines += [f"- {trade_line(t)}" for t in sorted(trades, key=lambda t: t["t_in"])]
    if d["open"]:
        lines.append(f"- Still open at the end of the day: {', '.join(t['bot'] for t in d['open'])}.")
    for title, pick in (("What went right", lambda t: t["pnl"] > 0), ("Mistakes", lambda t: t["pnl"] <= 0)):
        g = [t for t in trades if pick(t)]
        if g:
            lines += ["", f"## {title}"]
            lines += [f"- {t['bot']}: {why(t['why'])}"
                      + (", against the market" if t["with_market"] is False else "") + f" ({money(t['pnl'])})."
                      for t in g]
    lines += habit_section(d)
    return "\n".join(x for x in lines if x is not None) + "\n"


# ── lessons across days ──────────────────────────────────────────────────────

def _stats(ts: list[dict]) -> tuple[int, int, float, float]:
    return len(ts), sum(t["pnl"] > 0 for t in ts), mean(t["pct"] for t in ts) if ts else 0.0, sum(t["pnl"] for t in ts)


def _move_bucket(t):
    m = abs(t["open_move"]) if t.get("open_move") is not None else None
    if m is None or t["kind"] != "drive":
        return None
    return "opening move under 0.2%" if m < 0.002 else "opening move 0.2–0.4%" if m < 0.004 else "opening move over 0.4%"


def _gap_bucket(t):
    g = t.get("gap")
    if g is None:
        return None
    if abs(g) < NO_GAP:
        return "no gap"
    return "with the gap" if (g > 0) == (t["dir"] > 0) else "against the gap"


GROUPS = (  # title, bucket of a trade, known at entry (so it could become a rule)
    ("Bot type", lambda t: KIND_NAME[t["kind"]], True),
    ("Symbol", lambda t: t["sym"], True),
    ("With or against the market at entry (SPY, QQQ, IWM)",
     lambda t: {True: "with the market", False: "against the market", None: "market mixed"}[t["with_market"]], True),
    ("Size of the opening move (drive bots)", _move_bucket, True),
    ("Overnight gap", _gap_bucket, True),
    ("Call or put", lambda t: "calls" if t["dir"] > 0 else "puts", True),
    ("How it closed", lambda t: EXIT_NAME.get(t["exit_reason"], t["exit_reason"]), False),
)
PHRASE = {  # a group, as the trades a rule would skip or favour
    "against the market": "trades that go against where SPY, QQQ and IWM are heading",
    "with the market": "trades that go the same way as SPY, QQQ and IWM",
    "market mixed": "trades when SPY, QQQ and IWM disagree",
    "opening move under 0.2%": "drive trades when the opening move is under 0.2%",
    "opening move 0.2–0.4%": "drive trades when the opening move is 0.2–0.4%",
    "opening move over 0.4%": "drive trades when the opening move is over 0.4%",
    "against the gap": "trades that go against the overnight gap",
    "with the gap": "trades that go with the overnight gap",
    "no gap": "trades on days with no overnight gap",
}


def _table(groups: dict) -> list[str]:
    out = ["| | trades | won | avg a trade | total |", "|---|---|---|---|---|"]
    for name, ts in sorted(groups.items(), key=lambda kv: -sum(t["pnl"] for t in kv[1])):
        n, w, a, tot = _stats(ts)
        out.append(f"| {name} | {n} | {w} ({w / n:.0%}) | {pct(a)} | {money(tot)} |")
    return out


def lessons_page(days: list[dict]) -> str:
    days = [d for d in days if d["trades"]]
    trades = [t for d in days for t in d["trades"]]
    if not trades:
        return f"# {LESSONS}\nNo trades yet since {SINCE:%b %-d}.\n"
    n, w, avg, total = _stats(trades)
    by_day = sorted(days, key=lambda d: d["day"], reverse=True)
    good = [d for d in days if sum(t["pnl"] for t in d["trades"]) > 0]
    bad = [d for d in days if sum(t["pnl"] for t in d["trades"]) <= 0]

    def kinds(ds):
        c = defaultdict(int)
        for d in ds:
            c[d["kind"] or "unknown"] += 1
        return ", ".join(f"{v} {k}" for k, v in sorted(c.items(), key=lambda kv: -kv[1]))

    lines = [
        "---", "tags: [trading-journal, trading-lessons]", "---", f"# {LESSONS}",
        f"[[Trading]] · [[{PLAYBOOK}]] · every day: the **Trades** pages in this folder. Rebuilt after each close from every paper "
        f"trade since {SINCE:%b %-d} (the setup the bots are frozen on). Percent figures are per trade, so the "
        "bigger bet sizes of Nov 23–27 don't skew them.",
        "",
        f"**So far:** {len(days)} trading days, {n} trades, {w} won ({w / n:.0%}), average {pct(avg)} a trade, "
        f"{money(total)} in all. {len(good)} winning days, {len(bad)} losing days.",
        "",
        "## What winning days had in common",
        f"- Winning days were: {kinds(good) or 'none yet'}.",
        f"- Losing days were: {kinds(bad) or 'none yet'}.",
    ]
    for label, ds in (("winning", good), ("losing", bad)):
        ts = [t for d in ds for t in d["trades"]]
        if ts:
            share = sum(t["with_market"] is True for t in ts) / len(ts)
            lines.append(f"- On {label} days, {share:.0%} of trades went with the market at entry.")
    lines += ["- The kind of day is only known afterwards, so it explains results but can't be a rule by itself; "
              "the groups marked *known at entry* below can.", ""]

    lines += ["## Mistakes that keep coming back"]
    losers = [t for t in trades if t["pnl"] <= 0]
    by_why = defaultdict(list)
    for d in days:
        for t in d["trades"]:
            if t["pnl"] <= 0:
                by_why[t["why"]].append((d["day"], t))
    for key, g in sorted(by_why.items(), key=lambda kv: sum(t["pnl"] for _, t in kv[1])):
        recent = ", ".join(f"[[{page_name(dy)}|{dy:%b %-d}]]" for dy in sorted({dy for dy, _ in g})[-4:])
        lines.append(f"- {len(g)} trade{'s' if len(g) != 1 else ''} {why(key, len(g))}: "
                     f"{money(sum(t['pnl'] for _, t in g))} (latest: {recent}).")
    against = [t for t in losers if t["with_market"] is False]
    if losers:
        lines.append(f"- {len(against)} of {len(losers)} losing trades went against the market at entry.")
    lines.append("")

    lines += ["## Worth testing in January"]
    cands = []
    for title, bucket, at_entry in GROUPS:
        if not at_entry:
            continue
        g = defaultdict(list)
        for t in trades:
            b = bucket(t)
            if b:
                g[b].append(t)
        for name, ts in g.items():
            rest = [t for t in trades if t not in ts]
            if len(ts) < MIN_N or len(rest) < MIN_N:
                continue
            gap = mean(t["pct"] for t in ts) - mean(t["pct"] for t in rest)
            if abs(gap) >= EDGE:
                k, kw, ka, kt = _stats(ts)
                rule = f"{'favour' if gap > 0 else 'skip'} {PHRASE.get(name, name + ' trades')}"
                cands.append((abs(gap), f"- **{rule}**: {name}, {k} trades, won {kw / k:.0%}, {pct(ka)} a trade "
                                        f"vs {pct(mean(t['pct'] for t in rest))} for the rest ({money(kt)})."))
    shaken = by_why.get("shaken") or []
    if len(shaken) >= 5:
        cands.append((0, f"- **test a wider stop, or a stop on the stock price instead of the option price**: "
                         f"{len(shaken)} trades were stopped out and then the price came back their way "
                         f"({money(sum(t['pnl'] for _, t in shaken))}). A wider stop also makes the losers bigger, "
                         "so only two years of bars can settle it."))
    lines += [c for _, c in sorted(cands, reverse=True)] or [
        f"- Nothing yet: no group known at entry has {MIN_N}+ trades and differs from the rest by "
        f"{EDGE:.0%} a trade. Keep collecting."]
    lines += ["- The bots' rules don't change from this page. In January each idea here is tested on two years of "
              "bars, and only the ones that hold there become rules. Small counts swing a lot: about 30 trades a "
              "group is where a pattern starts to mean something.", ""]

    lines += ["## The numbers"]
    for title, bucket, at_entry in GROUPS:
        g = defaultdict(list)
        for t in trades:
            b = bucket(t)
            if b:
                g[b].append(t)
        if g:
            lines += ["", f"**{title}**" + (" *(known at entry)*" if at_entry else "")] + _table(g)
    g = defaultdict(list)
    for d in days:
        for t in d["trades"]:
            g[(d["kind"] or "unknown")].append(t)
    lines += ["", "**Kind of day (SPY by 12:50)** *(known only afterwards)*"] + _table(g)

    lines += ["", "## Every day"]
    for d in by_day:
        tot = sum(t["pnl"] for t in d["trades"])
        lines.append(f"- [[{page_name(d['day'])}|{d['day']:%a %b %-d}]] {money(tot)}: {summary(d)}")
    return "\n".join(lines) + "\n"


# ── the winning playbook: habits learned from the wins, checked on later days ────

PLAYBOOK = "Winning Playbook"
HABIT_MIN = 5          # winning and losing trades on record before a habit can be named
HABIT_SHARE = 0.75     # at least 3 in 4 winning trades had it...
HABIT_LIFT = 0.15      # ...and 15 points more often than the losing trades
KEEP_SHARE, KEEP_LIFT = 2 / 3, 0.05   # a habit already learned is kept until the wins stop sharing it this much
HABIT_GROUPS = {       # situations a bot could wait for or skip at entry (its symbol or bot type can't be a habit)
    "market": lambda t: {True: "with the market", False: "against the market"}.get(t["with_market"]),
    "move": _move_bucket,
    "gap": _gap_bucket,
}
HABIT_TEXT = {
    "with the market": "go the same way as the market (most of SPY, QQQ and IWM)",
    "against the market": "go against the market (most of SPY, QQQ and IWM)",
    "opening move under 0.2%": "take drive trades when the opening move is under 0.2%",
    "opening move 0.2–0.4%": "take drive trades when the opening move is 0.2–0.4%",
    "opening move over 0.4%": "take drive trades when the opening move is over 0.4%",
    "with the gap": "go the same way as the overnight gap",
    "against the gap": "go against the overnight gap",
    "no gap": "trade on days with no overnight gap",
}
WAS = {"with the market": "went with the market", "against the market": "went against the market",
       "with the gap": "went with the overnight gap", "against the gap": "went against the overnight gap",
       "no gap": "there was no overnight gap"}
KEEP_NOTES = 20        # newest notes per bot in playbook.json


def habits_from(trades: list[dict], known: tuple = ()) -> list[dict]:
    """The situations known at entry that the winning trades shared, much more often than the losing ones. A habit in
    `known` (learned before) is kept on a looser bar, so one bad day doesn't make the bots forget it."""
    wins = [t for t in trades if t["pnl"] > 0]
    losses = [t for t in trades if t["pnl"] <= 0]
    out = []
    for group, bucket in HABIT_GROUPS.items():
        w = [b for b in map(bucket, wins) if b]
        l = [b for b in map(bucket, losses) if b]
        if len(w) < HABIT_MIN or len(l) < HABIT_MIN:
            continue
        for value in sorted(set(w)):
            k, j = w.count(value), l.count(value)
            share, lift = (KEEP_SHARE, KEEP_LIFT) if value in known else (HABIT_SHARE, HABIT_LIFT)
            if k >= HABIT_MIN and k / len(w) >= share and k / len(w) - j / len(l) >= lift:
                out.append({"group": group, "value": value, "text": HABIT_TEXT.get(value, value),
                            "wins_with": k, "wins": len(w), "losses_with": j, "losses": len(l)})
    return out


def learn(days: list[dict]) -> list[dict]:
    """Give each day the habits learned from the days before it (never from itself or later) and mark each of its
    trades: habit = followed / broke / None (no habit applied), broke = what it did instead."""
    seen: list[dict] = []
    known: tuple = ()
    for d in sorted(days, key=lambda d: d["day"]):
        d["habits"] = habits_from(seen, known)
        known = tuple(h["value"] for h in d["habits"])
        for t in d["trades"]:
            t["day"] = d["day"]
            kept, broke = [], []
            for h in d["habits"]:
                b = HABIT_GROUPS[h["group"]](t)
                if b:
                    (kept if b == h["value"] else broke).append(b)
            t["habit"] = "broke" if broke else "followed" if kept else None
            t["broke"] = broke
        seen += d["trades"]
    return days


def habits_now(days: list[dict]) -> list[dict]:
    """The habits after the last day: what the bots take into the next morning."""
    days = sorted(days, key=lambda d: d["day"])
    known = tuple(h["value"] for h in (days[-1].get("habits") or [])) if days else ()
    return habits_from([t for d in days for t in d["trades"]], known)


def _was(bucket: str) -> str:
    if bucket.startswith("opening move "):
        return "the opening move was " + bucket[len("opening move "):]
    return WAS.get(bucket, bucket)


def _tally(name: str, ts: list[dict]) -> str:
    n, w, _, tot = _stats(ts)
    return f"{name}: {n} trade{'s' if n != 1 else ''}, {w} won, {money(tot)}."


def _checked(ts: list[dict]) -> dict:
    return {k: [t for t in ts if t.get("habit") == k] for k in ("followed", "broke")}


def habit_section(d: dict) -> list[str]:
    habits = d.get("habits")
    if habits is None:
        return []
    lines = ["", "## Habit check"]
    if not habits:
        return lines + [f"No winning habit learned yet by that morning: the [[{PLAYBOOK}]] needs {HABIT_MIN}+ winning "
                        "and losing trades on record first."]
    lines.append(f"Habits learned from the days before ([[{PLAYBOOK}]]): " + "; ".join(h["text"] for h in habits) + ".")
    for t in sorted(d["trades"], key=lambda t: t["t_in"]):
        if t.get("habit") == "followed":
            lines.append(f"- ✓ {t['bot']} followed it ({money(t['pnl'])}).")
        elif t.get("habit") == "broke":
            lines.append(f"- ✗ {t['bot']} broke it: {', '.join(map(_was, t['broke']))} ({money(t['pnl'])}).")
        else:
            lines.append(f"- {t['bot']}: no habit applied to it ({money(t['pnl'])}).")
    c = _checked(d["trades"])
    tally = " ".join(_tally(name, c[k]) for k, name in (("followed", "Followed"), ("broke", "Broke")) if c[k])
    return lines + ([tally] if tally else [])


def worked(t: dict, own: bool = False) -> str:
    """One winning trade as a sentence: what it bought, why, and how it paid."""
    side = "calls" if t["right"] == "C" else "puts"
    mk = {True: " (with the market)", False: " (against the market)", None: ""}[t.get("with_market")]
    who = "" if own else f"{t['bot']} "
    return (f"{who}bought {t['sym']} {side} at {_clock(t['t_in'])}{_because(t['signal'])}{mk}, then {why(t['why'])}: "
            f"{money(t['pnl'])} ({pct(t['pct'])})")


def bot_summary(ts: list[dict], habits: list[dict]) -> str:
    n, w, _, tot = _stats(ts)
    wins = [t for t in ts if t["pnl"] > 0]
    out = [f"{w} of {n} trade{'s' if n != 1 else ''} won since {SINCE:%b %-d} ({money(tot)})."]
    if wins:
        for h in habits:
            k = sum(HABIT_GROUPS[h["group"]](t) == h["value"] for t in wins)
            out.append(f"My win {_was(h['value'])}." if len(wins) == 1 and k else
                       f"My win didn't: it {_was(HABIT_GROUPS[h['group']](wins[0]) or 'market mixed')}." if len(wins) == 1
                       else f"{k} of my {len(wins)} wins {_was(h['value'])}.")
        paid = defaultdict(int)
        for t in wins:
            paid[EXIT_NAME.get(t["exit_reason"], t["exit_reason"])] += 1
        out.append((f"It paid by its {next(iter(paid))}" if len(wins) == 1 else "Wins paid by " + ", ".join(
            f"{v} {k}{'s' if v != 1 else ''}" for k, v in sorted(paid.items(), key=lambda kv: -kv[1])))
                   + "; no stop ever touched a win.")
    c = _checked(ts)
    if c["followed"] or c["broke"]:
        bits = [f"{label} {len(c[k])} time{'s' if len(c[k]) != 1 else ''} ({sum(t['pnl'] > 0 for t in c[k])} won)"
                for k, label in (("followed", "followed it"), ("broke", "broke it")) if c[k]]
        out.append("Habit check: " + ", ".join(bits) + ".")
    return " ".join(out)


def what_if(c: dict) -> str:
    """Would knowing how they win have raised the win rate? The trades as taken, against the same days with every
    habit-breaking trade left out. Nothing was left out for real: the notes never change what the bots buy."""
    f, everything = c["followed"], c["followed"] + c["broke"]

    def rate(ts):
        won = sum(t["pnl"] > 0 for t in ts)
        return f"{won} of {len(ts)} won ({round(100 * won / len(ts))}%), {money(sum(t['pnl'] for t in ts))}"

    head = "**Would it raise the win rate?** The notes don't change what the bots buy, so this is a what-if. "
    if not c["broke"]:
        return head + (f"Every trade since then matched the habits ({rate(f)}), so skipping the ones that didn't "
                       "would have changed nothing yet.")
    if not f:
        return head + f"No trade since then matched the habits ({rate(everything)} as traded)."
    return head + (f"As traded: {rate(everything)}. Taking only the trades that matched the habits: {rate(f)}. "
                   f"That is {len(c['broke'])} trade{'s' if len(c['broke']) != 1 else ''} skipped so far, too few to "
                   "call it yet.")


def playbook_page(days: list[dict]) -> str:
    days = sorted((d for d in days if d["trades"]), key=lambda d: d["day"])
    trades = [t for d in days for t in d["trades"]]
    head = ["---", "tags: [trading-journal, winning-playbook]", "---", f"# {PLAYBOOK}",
            f"[[Trading]] · [[{LESSONS}]] · every day: the **Trades** pages. Rebuilt after each close from every paper "
            f"trade since {SINCE:%b %-d}.", "",
            "What the bots have learned about how they win, and whether they keep doing it. Each bot also keeps these "
            "notes in its office on the dashboard (localhost:8444), under *How I win*.", ""]
    if not trades:
        return "\n".join(head + ["No trades yet."]) + "\n"
    habits = habits_now(days)
    wins = [t for t in trades if t["pnl"] > 0]
    lines = head + ["## The habits that win"]
    for h in habits:
        lines.append(f"- **{h['text'][0].upper() + h['text'][1:]}**: {h['wins_with']} of {h['wins']} winning trades "
                     f"did ({h['wins_with'] / h['wins']:.0%}), against {h['losses_with']} of {h['losses']} losing "
                     f"trades ({h['losses_with'] / h['losses']:.0%}).")
    if not habits:
        lines.append("- None right now: no situation known at entry stands out among the wins.")
    for value in dict.fromkeys(h["value"] for d in days for h in d.get("habits") or []):
        on = [d["day"] for d in days if any(h["value"] == value for h in d.get("habits") or [])]
        lines.append(f"- *{HABIT_TEXT.get(value, value)}* was known on the mornings of "
                     + ", ".join(f"{x:%b %-d}" for x in on) + ". A habit is dropped when the wins stop sharing it "
                     "and learned again when they do.")
    lines.append(f"- How a habit is learned: something known at entry that at least 3 in 4 winning trades had, at "
                 f"least {round(HABIT_LIFT * 100)} points more often than the losing trades, with {HABIT_MIN}+ of "
                 "each on record.")

    lines += ["", "## Does it repeat?",
              "Each trade is checked against the habits the bots had learned by that morning, from earlier days only, "
              "so this is a fair test of whether a habit keeps working on days it hasn't seen."]
    c = _checked(trades)
    first = next((d["day"] for d in days if d.get("habits")), None)
    if first and (c["followed"] or c["broke"]):
        lines += [f"Every morning a habit was known, since the first one ({first:%b %-d}):", ""]
        lines += _table({k: v for k, v in (("followed the habits", c["followed"]), ("broke a habit", c["broke"])) if v})
        lines += ["", what_if(c), ""]
        for d in reversed(days):
            dc = _checked(d["trades"])
            if dc["followed"] or dc["broke"]:
                bits = [f"{label} {len(dc[k])} ({sum(t['pnl'] > 0 for t in dc[k])} won, "
                        f"{money(sum(t['pnl'] for t in dc[k]))})" for k, label in (("followed", "followed"), ("broke", "broke")) if dc[k]]
                lines.append(f"- [[{page_name(d['day'])}|{d['day']:%a %b %-d}]]: " + ", ".join(bits) + ".")
    else:
        lines.append("Nothing to check yet: no habit had been learned before the last trade.")

    if wins:
        paid = defaultdict(int)
        for t in wins:
            paid[EXIT_NAME.get(t["exit_reason"], t["exit_reason"])] += 1
        shaken = [t for t in trades if t["why"] == "shaken"]
        lines += ["", "## How the wins were paid",
                  f"- {len(wins)} winning trades: " + ", ".join(f"{v} by {k}" for k, v in sorted(paid.items(), key=lambda kv: -kv[1]))
                  + ". No stop ever touched a win: a winning trade was on the right side and the move kept going.",
                  f"- {len(shaken)} trade{'s' if len(shaken) != 1 else ''} were stopped out and then the price came "
                  f"back their way ({money(sum(t['pnl'] for t in shaken))}): see [[{LESSONS}]]."]
        good = [d for d in reversed(days) if sum(t["pnl"] for t in d["trades"]) > 0]
        if good:
            gt = [t for d in good for t in d["trades"]]
            kinds = defaultdict(int)
            for d in good:
                kinds[d["kind"] or "unknown"] += 1
            lines += ["", "## Winning days",
                      f"Every day the bots finished up, newest first: {len(good)} of {len(days)} trading days so far. On "
                      f"them, {sum(t['with_market'] is True for t in gt)} of {len(gt)} trades went with the market and "
                      f"{sum(t['pnl'] > 0 for t in gt)} won. The days were: "
                      + ", ".join(f"{v} {k}" for k, v in sorted(kinds.items(), key=lambda kv: -kv[1])) + "."]
            for d in good:
                lines += ["", f"### [[{page_name(d['day'])}|{d['day']:%a %b %-d}]] "
                              f"({money(sum(t['pnl'] for t in d['trades']))})", summary(d)]
                lines += [f"- What worked: {worked(t)}." for t in d["trades"] if t["pnl"] > 0]

    lines += ["", "## Each bot's notes"]
    by_bot = defaultdict(list)
    for t in trades:
        by_bot[t["bot"]].append(t)
    for bot, ts in sorted(by_bot.items(), key=lambda kv: -sum(t["pnl"] for t in kv[1])):
        lines += ["", f"### {bot}", bot_summary(ts, habits)]
        lines += [f"- [[{page_name(t['day'])}|{t['day']:%b %-d}]] what worked: {worked(t, own=True)}."
                  for t in ts if t["pnl"] > 0 and t.get("day")]

    lines += ["", "## From habit to rule",
              "- The bots are programs that follow fixed rules, so this page doesn't change what they buy. A habit "
              "becomes a rule only after it also holds on two years of bars (the test learn.py runs each night), at "
              "the January review or sooner if asked. Until then the bots keep notes on it and every trade is "
              "checked against it."]
    return "\n".join(lines) + "\n"


def bot_notes(days: list[dict]) -> dict:
    """playbook.json for the dashboard: the habits, and each bot's summary and "How I win" notes (oldest first)."""
    days = sorted((d for d in days if d["trades"]), key=lambda d: d["day"])
    trades = [t for d in days for t in d["trades"]]
    habits = habits_now(days)
    c = _checked(trades)
    book = {"updated": days[-1]["day"].isoformat() if days else None, "habits": [h["text"] for h in habits],
            "habit_check": {k: {"trades": len(v), "won": sum(t["pnl"] > 0 for t in v),
                                "pnl": round(sum(t["pnl"] for t in v), 2)} for k, v in c.items()},
            "bots": {}}
    by_bot = defaultdict(list)
    for t in trades:
        by_bot[t["bot"]].append(t)
    for bot, ts in by_bot.items():
        notes = []
        for t in ts:
            day = t["day"].isoformat() if t.get("day") else ""
            if t["pnl"] > 0:
                notes.append(f"{day}: what worked: {worked(t, own=True)}.")
            if t.get("habit") == "broke":
                notes.append(f"{day}: broke my habit ({', '.join(map(_was, t['broke']))}): {money(t['pnl'])}.")
            elif t.get("habit") == "followed" and t["pnl"] <= 0:
                notes.append(f"{day}: followed my habit but lost {money(t['pnl'])}: it {why(t['why'])}.")
        book["bots"][bot] = {"summary": bot_summary(ts, habits), "notes": notes[-KEEP_NOTES:]}
    return book


def write_notes(learn_dir: Path, days: list[dict]) -> bool:
    """Save playbook.json beside the bots' nightly notebook; only if the bots' learn folder exists."""
    if not learn_dir.is_dir():
        return False
    p = learn_dir / "playbook.json"
    text = json.dumps(bot_notes(days), indent=2, ensure_ascii=False)
    try:
        if p.read_text(encoding="utf-8") == text:
            return False
    except OSError:
        pass
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(p)
    return True


def learn_dir_of(db: Path) -> Path:
    return Path(db).parent.parent / "learn"         # ~/optionsbots/data/native/paper.db → ~/optionsbots/data/learn


# ── the job ──────────────────────────────────────────────────────────────────

def _write(folder: Path, name: str, text: str) -> bool:
    folder.mkdir(parents=True, exist_ok=True)
    p = folder / f"{name}.md"
    try:
        if p.read_text(encoding="utf-8") == text:
            return False
    except OSError:
        pass
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(p)
    return True


def _connect(db: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)


def all_days(con, last: date) -> list[dict]:
    out, d = [], SINCE
    while d <= last:
        if d.weekday() < 5:
            out.append(load_day(con, d))
        d += timedelta(days=1)
    return [x for x in out if x["trades"] or x["open"]]


def catch_up(db: Path, brain: Path, state: dict, now: datetime | None = None, log=None) -> list[date]:
    """Write the pages for every finished trading day not written yet, then the lessons. Returns the days written."""
    now = (now or datetime.now(timezone.utc)).astimezone(ET)
    last = now.date() if now.time() >= READY else now.date() - timedelta(days=1)
    first_run = "journal_day" not in state
    done = date.fromisoformat(state["journal_day"]) if not first_run else SINCE - timedelta(days=1)
    if done >= last or not db.exists():
        return []
    con = _connect(db)
    try:
        days = all_days(con, last)
    finally:
        con.close()
    learn(days)
    folder = brain / FOLDER
    names = [page_name(d["day"]) for d in days]
    wrote = []
    for i, d in enumerate(days):
        if d["day"] <= done and i < len(days) - 1 and days[i + 1]["day"] <= done:
            continue                                  # finished, and its "after" link is already right
        _write(folder, names[i], day_page(d, names[i - 1] if i else None, names[i + 1] if i + 1 < len(days) else None))
        if d["day"] > done:
            wrote.append(d)
    _write(folder, LESSONS, lessons_page(days))
    _write(folder, PLAYBOOK, playbook_page(days))
    write_notes(learn_dir_of(db), days)
    state["journal_day"] = last.isoformat()
    if log:
        for d in wrote[-1:] if first_run else wrote:
            tot = sum(t["pnl"] for t in d["trades"])
            c = _checked(d["trades"])
            check = " ".join(_tally(f"Habit {k}", c[k]) for k in ("followed", "broke") if c[k])
            log("Trading", f"trade journal, {d['day']:%a %b %-d}: {money(tot)}. {summary(d)}"
                + (f" {check}" if check else ""),
                links=(page_name(d["day"]), LESSONS, PLAYBOOK),
                when=datetime.combine(d["day"], READY, ET).astimezone().replace(tzinfo=None))
    return [d["day"] for d in wrote]


def rebuild(db: Path, brain: Path, last: date) -> int:
    """Rewrite every page, the playbook and the bots' notes through `last` (no log line, state untouched)."""
    con = _connect(db)
    try:
        days = learn(all_days(con, last))
    finally:
        con.close()
    names = [page_name(d["day"]) for d in days]
    folder = brain / FOLDER
    for i, d in enumerate(days):
        _write(folder, names[i], day_page(d, names[i - 1] if i else None, names[i + 1] if i + 1 < len(days) else None))
    _write(folder, LESSONS, lessons_page(days))
    _write(folder, PLAYBOOK, playbook_page(days))
    write_notes(learn_dir_of(db), days)
    return len(days)


if __name__ == "__main__":
    # python3 -m worker.trade_journal [YYYY-MM-DD | lessons | playbook]   print, write nothing
    # python3 -m worker.trade_journal rebuild                            rewrite every page through the last close
    import sys
    from worker.brain_feed import _bots_dir
    db = _bots_dir() / "data" / "native" / "paper.db"
    arg = sys.argv[1] if len(sys.argv) > 1 else "lessons"
    now = datetime.now(ET)
    if arg == "rebuild":
        from core import vault_brain
        last = now.date() if now.time() >= READY else now.date() - timedelta(days=1)
        print(f"rewrote {rebuild(db, vault_brain.brain_dir(), last)} days")
        sys.exit(0)
    con = _connect(db)
    try:
        if arg in ("lessons", "playbook"):
            days = learn(all_days(con, now.date()))
            print(lessons_page(days) if arg == "lessons" else playbook_page(days))
        else:
            day = date.fromisoformat(arg)
            d = next((x for x in learn(all_days(con, day)) if x["day"] == day), None) or load_day(con, day)
            print(day_page(d))
    finally:
        con.close()
