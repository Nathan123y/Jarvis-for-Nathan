"""The crypto survival arena in the Obsidian brain: one page with the standings, the graveyard and the news, rewritten when the
arena changes, and a line in the day's log for each life gained or lost, each death and each birth.

The arena itself lives in ~/optionsbots (backend/memebot/arena.py, data/memebot/arena.json): seven agents with different daily rules
trade equal shares of the crypto paper account, start with 10 lives, earn a life for every 5 % of their stake they make, lose one for
every 5 % they lose, and pay a tenth of a life a week for being alive. This file only reads it.
"""
from __future__ import annotations

import json
import math
from pathlib import Path

FOLDER = "Trading Journal"
PAGE = "Crypto Arena"
LOGGED = ("gained", "lost a life", "lost ", "died", "was born", "the arena opened")


def page(st: dict) -> str:
    live = sorted((a for a in st.get("agents", []) if not a.get("dead")), key=lambda a: -a["lives"])
    lines = ["---", "tags: [trading-journal, crypto-arena]", "---", f"# {PAGE}",
             "[[Trading]] · [[Winning Playbook]] · the crypto bot's survival arena (~/optionsbots backend/memebot/arena.py). "
             "Rewritten whenever the arena changes.", "",
             "Seven agents, each a different daily rule, trade equal shares of the crypto paper account. Each starts with 10 "
             "lives, earns a life for every 5 % of its stake it makes, loses one for every 5 % it loses, and pays a tenth of a "
             "life a week just for being alive, so sitting still costs a life every 10 weeks. Lives are counted at Sunday's "
             "close (UTC), and only whole lives count: 9.9 and 10.3 both show as 10. At zero an agent dies and its child (the same rule with its numbers nudged) takes the money "
             "left. The real account holds what the living agents hold, in proportion to their wallets.", ""]
    if not live:
        return "\n".join(lines + ["The arena hasn't opened yet."]) + "\n"
    lines += [f"Season started {st.get('season_start', '?')}. Last daily check: {st.get('day', '?')}.", "",
              "## Standings", "| agent | lives | wallet | stake | holding | weeks | trades (won) |", "|---|---|---|---|---|---|---|"]
    for a in live:
        held = ", ".join(sorted(s.split("/")[0] for s in a["lots"])) or "cash"
        worth = a["cash"] + sum(l["spent"] for l in a["lots"].values())
        lines.append(f"| **{a['name']}** | {10 + math.trunc(a['lives'] - 10)} ({a['lives']:.1f}) | ${worth:,.2f}* | ${a['stake']:,.2f} | "
                     f"{held} | {a['weeks']} | {a['trades']} ({a['wins']}) |")
    lines += ["", "\\* wallet at cost for coins still held; the live value is on the crypto bot's status.", "", "## The rules they play"]
    lines += [f"- **{a['name']}** {a['rule']}." + (f" Child of {a['parent']}." if a.get("parent") else "") for a in live]
    dead = st.get("graveyard") or []
    lines += ["", "## Graveyard"] + ([f"- **{d['name']}** died {d['dead']}: it {d['why']}. It {d['rule']}." for d in reversed(dead)]
                                     or ["- Nobody has died yet."])
    lines += ["", "## News"] + [f"- {e['day']}: {e['text']}" for e in reversed((st.get("log") or [])[-30:])]
    return "\n".join(lines) + "\n"


def news_since(log: list, last) -> list:
    """The log entries after `last` ([day, text]) worth a line in the day's log (lives, deaths, births; trades are logged already)."""
    start = 0
    if last:
        for i in range(len(log) - 1, -1, -1):
            if [log[i]["day"], log[i]["text"]] == list(last):
                start = i + 1
                break
    return [e for e in log[start:] if any(k in e["text"] for k in LOGGED)]


def update(arena_json: Path, brain: Path, state: dict, log=None) -> bool:
    """Rewrite the page and log the news when arena.json changed. Returns True when it did."""
    try:
        mtime = arena_json.stat().st_mtime
    except OSError:
        return False
    if state.get("arena_mtime") == mtime:
        return False
    st = json.loads(arena_json.read_text(encoding="utf-8"))
    folder = brain / FOLDER
    folder.mkdir(parents=True, exist_ok=True)
    p = folder / f"{PAGE}.md"
    text = page(st)
    try:
        same = p.read_text(encoding="utf-8") == text
    except OSError:
        same = False
    if not same:
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(p)
    entries = st.get("log") or []
    if log and "arena_last" in state:
        for e in news_since(entries, state["arena_last"]):
            log("Trading", f"crypto arena: {e['text']}", links=(PAGE,))
    if entries:
        state["arena_last"] = [entries[-1]["day"], entries[-1]["text"]]
    state["arena_mtime"] = mtime
    return True
