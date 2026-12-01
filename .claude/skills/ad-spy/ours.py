#!/usr/bin/env python3
"""Ad spy helper: our side of a competitor teardown, and the hand-off of what we learned to the shop crew.

  ours.py <words...>                 our designs and jerseys matching the words: titles, prices per marketplace, sales,
                                     links and a mockup to look at (with no words: price and title summary of everything)
  ours.py --tell "<pattern>" [--days 21]   give the Designer a market note until that date (worker/shop_agents.py)
  ours.py --notes                    the market notes the crew reads now
  ours.py --drop <n>                 remove note n (from --notes)
"""
import json
import os
import re
import sys
from datetime import date, timedelta
from pathlib import Path
from statistics import median

ROOT = Path(os.environ.get("JARVIS_ROOT") or Path(__file__).resolve().parents[3])
sys.path.insert(0, str(ROOT))
MAX_NOTES = 8


def _designs() -> list:
    out = []
    for name, kind in (("etsy_shop.json", "shirt"), ("jersey.json", "jersey")):
        try:
            for d in json.loads((ROOT / "memory" / name).read_text())["designs"]:
                out.append(dict(d, _line=kind))
        except (OSError, ValueError, KeyError):
            pass
    return out


def _words(d: dict) -> str:
    keys = ("slogan", "title", "niche", "tags", "audience", "concept", "season", "style", "kind", "channel_title")
    return " ".join(json.dumps(d.get(k, ""), default=str) for k in keys).lower()


def _sold() -> dict:
    from worker import shop_agents as sa
    return {w["design"]: w for w in sa.load(sa.NOTEBOOK)["winners"]}


def _products(d: dict):
    for ch, kinds in (d.get("channels") or {}).items():
        for kind, p in (kinds or {}).items():
            yield ch, kind, p


def show(words: list) -> None:
    designs, sold = _designs(), _sold()
    pick = [d for d in designs if all(w.lower() in _words(d) for w in words)] if words else designs
    if not pick:
        sys.exit(f"none of our {len(designs)} designs match {' '.join(words)!r}")
    prices, titles = {}, []
    for d in pick:
        for ch, kind, p in _products(d):
            if p.get("published") and p.get("price"):
                prices.setdefault((ch, kind), []).append(p["price"] / 100)
        titles.append(len(d.get("title") or ""))
    if words:
        for d in pick[-12:]:
            w = sold.get(d["id"])
            print(f"\n== {d['id']}  ({d['_line']})  \"{d.get('slogan') or d.get('concept')}\""
                  f"  {'SOLD ' + str(w['sales']) if w else 'no sales'}")
            print(f"   title: {d.get('title')}")
            for ch, t in (d.get("channel_title") or {}).items():
                print(f"   {ch} title: {t}")
            for ch, kind, p in _products(d):
                state = "live" if p.get("published") else "not live"
                print(f"   {ch:7} {kind:10} ${(p.get('price') or 0) / 100:6.2f}  {state}  {p.get('url') or ''}")
            look = next((x for _, _, p in _products(d) for x in p.get("extra_photos") or [] if Path(x).exists()), None)
            look = look or d.get("preview") or d.get("art") or d.get("file")
            print(f"   look at: {look}")
    print(f"\n{len(pick)} of our designs ({sum(1 for d in pick if d['id'] in sold)} with a sale). "
          f"Title length median {median(titles) if titles else 0:.0f} chars.")
    for (ch, kind), ps in sorted(prices.items()):
        print(f"   {ch:7} {kind:10} {len(ps):3} live  ${min(ps):.2f}-${max(ps):.2f} (median ${median(ps):.2f})")


def notes() -> list:
    from worker import shop_agents as sa
    nb = sa.load(sa.NOTEBOOK)
    for i, m in enumerate(nb["market"], 1):
        print(f"{i}. until {m.get('until')}: {m.get('text')}")
    if not nb["market"]:
        print("no market notes")
    return nb["market"]


def tell(text: str, days: int) -> None:
    from worker import shop_agents as sa
    text = re.sub(r"\s+", " ", text).strip()[:300]
    if not text:
        sys.exit("empty note")
    nb = sa.load(sa.NOTEBOOK)
    until = (date.today() + timedelta(days=days)).isoformat()
    nb["market"] = (nb["market"] + [{"text": text, "until": until, "from": "ad-spy"}])[-MAX_NOTES:]
    sa.log(nb, "ad-spy", "designer", f"market note until {until}: {text}")
    sa.save(nb, sa.NOTEBOOK)
    print(f"the Designer reads this every morning until {until}")


def drop(n: int) -> None:
    from worker import shop_agents as sa
    nb = sa.load(sa.NOTEBOOK)
    if not 1 <= n <= len(nb["market"]):
        sys.exit(f"no note {n}")
    gone = nb["market"].pop(n - 1)
    sa.save(nb, sa.NOTEBOOK)
    print(f"removed: {gone.get('text')}")


if __name__ == "__main__":
    args = sys.argv[1:]
    if args[:1] == ["--tell"] and len(args) >= 2:
        days = int(args[args.index("--days") + 1]) if "--days" in args else 21
        tell(args[1], days)
    elif args[:1] == ["--notes"]:
        notes()
    elif args[:1] == ["--drop"] and len(args) == 2:
        drop(int(args[1]))
    else:
        show(args)
