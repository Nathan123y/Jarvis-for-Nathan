"""Scheduled YouTube uploads for the GTA channel (user, 12-10: "we should schedule videos... u can schedule for out
[instead of] keep posting one by one and lagging my computer").

The clip bot (worker/clips.py) and the tip Shorts (worker/guides.py) make the whole day's videos in one batch early
in the morning (`batch_time`, while the screen has been off every day this week) and upload each one as PRIVATE. This
module then:
  1. sets each one to go public at its time in YouTube Studio (YouTube publishes it then, the Mac on or not);
  2. one that couldn't be scheduled in time is made public by hand at its time instead;
  3. after its time, checks it really is public (a logged link is not proof) and makes it public if it isn't;
  4. texts one note in the morning with the day's videos and their times, instead of a text per upload.

memory/yt_held.json: {"videos": [{"id", "title", "kind", "at", "state", "tries", "next"}], "texted": "YYYY-MM-DD"}
  state: private (uploaded, not scheduled yet) -> scheduled -> live (checked public after its time)
         or public (made public by hand at or after its time), gave_up (still private hours after its time)

    python3 -m worker.yt_schedule          the list
"""
from __future__ import annotations

import json
import re
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

HELD_NAME = "yt_held.json"
HELD = ROOT / "memory" / HELD_NAME
LEAD_MIN = 45               # the batch makes a video only for a time at least this far ahead (a nearer one is posted
                            # at its time the old way)
SCHEDULE_MARGIN_MIN = 15    # closer to its time than this, a private video isn't scheduled any more: it's made public at it
RETRY_MIN = 10              # a Studio step that failed is tried again after this
VERIFY_AFTER_MIN = 20       # how long after its time a scheduled video is checked for being public
GIVE_UP_H = 6               # still private this long after its time: given up (and texted)
KEEP_DAYS = 3
DIGEST_TIME = "08:00"       # the day's one note goes out after this (quiet hours end at 7)
_LOCK = threading.RLock()   # the clip bot and the guides both run publish_held; one Studio step at a time


def video_id(link: str) -> str:
    m = re.search(r"(?:shorts/|youtu\.be/|v=)([\w-]{11})", link or "")
    return m.group(1) if m else ""


def _at(now: datetime, hhmm: str) -> Optional[datetime]:
    try:
        h, m = (int(x) for x in str(hhmm).strip().split(":"))
        return now.replace(hour=h, minute=m, second=0, microsecond=0)
    except (ValueError, AttributeError):
        return None


def slot_time(now: datetime, slot: str) -> datetime:
    """Today's datetime of an "HH:MM" time."""
    at = _at(now, slot)
    if at is None:
        raise ValueError(f"not a time: {slot!r}")
    return at


def plan_slot(times: str, done: list, now: datetime, batch_time: str, lead_min: float = LEAD_MIN,
              first: str = "") -> Optional[str]:
    """The next of today's times to make a video for ahead of time, or None: only once the day's batch time has
    come, only a time not filled yet and at least lead_min away. `first` (the time that works best) is filled before
    the others, so it gets the best video."""
    start = _at(now, batch_time) if str(batch_time or "").strip() else None
    if start is None or now < start:
        return None
    ahead = []
    for s in (x.strip() for x in str(times).split(",") if x.strip()):
        at = _at(now, s)
        if at is not None and s not in done and (at - now).total_seconds() >= lead_min * 60:
            ahead.append(s)
    first = str(first or "").strip()
    return first if first in ahead else (ahead[0] if ahead else None)


# ── the list ──────────────────────────────────────────────────────────────────
def load(path: Optional[Path] = None) -> dict:
    try:
        st = json.loads((path or HELD).read_text())
    except Exception:
        st = {}
    st.setdefault("videos", [])
    return st


def save(st: dict, path: Optional[Path] = None) -> None:
    path = path or HELD
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=1))
    tmp.replace(path)


def hold(link: str, title: str, kind: str, at: float, path: Optional[Path] = None) -> None:
    """A video uploaded as private that should go public at `at` (a timestamp)."""
    vid = video_id(link)
    if not vid:
        raise ValueError(f"no video id in {link!r}")
    with _LOCK:
        st = load(path)
        st["videos"] = [v for v in st["videos"] if v.get("id") != vid] + [
            {"id": vid, "title": title, "kind": kind, "at": float(at), "state": "private", "tries": 0, "next": 0}]
        save(st, path)


def held_for(slot_at: float, path: Optional[Path] = None) -> list[dict]:
    return [v for v in load(path)["videos"] if abs(float(v.get("at") or 0) - slot_at) < 60]


# ── the Studio steps (worker/guides.py), injectable for tests ─────────────────
def _schedule(vid: str, at: datetime, log: Callable) -> str:
    from worker import guides
    return guides.youtube_schedule(vid, at, log=log)


def _make_public(vid: str, log: Callable) -> str:
    from worker import guides
    return guides.youtube_edit(vid, public=True, log=log)


def _is_public(vid: str) -> Optional[bool]:
    """True public, False private / missing, None can't tell (offline, YouTube answering oddly)."""
    from worker import checker
    try:
        return checker.youtube_public(vid)[0]
    except Exception:
        return None


def _text(msg: str) -> None:
    from core import phone_alerts
    phone_alerts.send_text(msg)


def _planned() -> int:
    """How many videos the day's settings plan (clips + tips)."""
    from worker import clips, guides
    n = lambda s: len([x for x in str(s or "").split(",") if x.strip()])
    c, g = clips.settings(), guides.settings()
    return ((n(c["times"]) if c.get("enabled") and c.get("schedule_ahead") else 0)
            + (n(g["tip_times"]) if g.get("enabled") and g.get("schedule_ahead") else 0))


def work_left(now: Optional[datetime] = None, path: Optional[Path] = None) -> bool:
    """Is there still a video to upload or schedule for today? The YouTube Chrome is closed once there isn't
    (worker/social_gate.py)."""
    from worker import clips, guides, viral
    now = now or datetime.now()
    if any(v.get("state") == "private" and float(v.get("at") or 0) > now.timestamp() for v in load(path)["videos"]):
        return True
    today = now.date().isoformat()
    for mod, times_key, slots_key in ((clips, "times", "slots"), (guides, "tip_times", "tip_slots")):
        cfg = mod.settings()
        done = (viral.load_state(mod.STATE).get(slots_key) or {}).get(today, [])
        if cfg.get("enabled") and cfg.get("schedule_ahead") and plan_slot(cfg[times_key], done, now, cfg.get("batch_time")):
            return True
    return False


def publish_held(log: Callable = print, path: Optional[Path] = None, now: Optional[float] = None,
                 schedule: Callable = _schedule, make_public: Callable = _make_public,
                 is_public: Callable = _is_public, text: Callable = _text, planned: Callable = _planned) -> str:
    """One step for the held videos (at most one Studio page per call), then the day's note when it's time.
    Returns what it did ("" for nothing)."""
    now = now or time.time()
    if not _LOCK.acquire(blocking=False):
        return ""
    try:
        st = load(path)
        keep = [v for v in st["videos"] if now - float(v.get("at") or 0) < KEEP_DAYS * 86400]
        if len(keep) != len(st["videos"]):
            st["videos"] = keep
            save(st, path)
        for v in sorted(st["videos"], key=lambda v: float(v.get("at") or 0)):
            if float(v.get("next") or 0) > now:
                continue
            did = _step(v, now, log, schedule, make_public, is_public, text)
            if did:
                save(st, path)
                return did
        return _digest(st, now, path, text, planned)
    finally:
        _LOCK.release()


def _when(at: float) -> str:
    return datetime.fromtimestamp(at).strftime("%I:%M %p").lstrip("0")


def _step(v: dict, now: float, log: Callable, schedule, make_public, is_public, text) -> str:
    at, title = float(v["at"]), str(v.get("title") or "")[:60]
    state = v.get("state")
    if state == "private" and at - now > SCHEDULE_MARGIN_MIN * 60:
        try:
            shown = schedule(v["id"], datetime.fromtimestamp(at), log)
            v.update(state="scheduled", next=0, shown=str(shown)[:80])
            log(f"youtube: \"{title}\" is scheduled for {_when(at)} ({shown})")
            return "scheduled"
        except Exception as exc:
            v["tries"] = int(v.get("tries") or 0) + 1
            v["next"] = now + RETRY_MIN * 60
            log(f"youtube: couldn't schedule \"{title}\" for {_when(at)} (try {v['tries']}): {str(exc)[:160]}")
            return "retry"
    if state == "private" and now >= at:                    # never got its schedule: out now, at its time
        try:
            make_public(v["id"], log)
            v.update(state="public", next=0, public_at=now)
            log(f"youtube: \"{title}\" wasn't scheduled, so it was made public at its time ({_when(at)})")
            return "public"
        except Exception as exc:
            return _missed(v, now, log, text, f"couldn't make it public: {str(exc)[:120]}")
    if state == "scheduled" and now >= at + VERIFY_AFTER_MIN * 60:
        ok = is_public(v["id"])
        if ok:
            v.update(state="live", next=0, checked=now)
            log(f"youtube: \"{title}\" went public at {_when(at)} as scheduled")
            return "live"
        if ok is None:
            v["next"] = now + RETRY_MIN * 60
            if now - at > GIVE_UP_H * 3600:
                v["state"] = "unchecked"
            return "unknown"
        try:                                                # the schedule didn't take: make it public now
            make_public(v["id"], log)
            v.update(state="public", next=0, public_at=now)
            log(f"youtube: \"{title}\" was still private {int((now - at) / 60)} min after {_when(at)}; made it public")
            return "public"
        except Exception as exc:
            return _missed(v, now, log, text, f"still private after its time and couldn't be made public: {str(exc)[:120]}")
    return ""


def _missed(v: dict, now: float, log: Callable, text: Callable, why: str) -> str:
    v["tries"] = int(v.get("tries") or 0) + 1
    v["next"] = now + RETRY_MIN * 60
    log(f"youtube: \"{str(v.get('title') or '')[:60]}\" {why}")
    if now - float(v["at"]) > GIVE_UP_H * 3600:
        v["state"] = "gave_up"
        try:
            text(f"🎮 GTA: \"{v.get('title')}\" is still private on YouTube ({why}). "
                 f"Studio: https://studio.youtube.com/video/{v['id']}/edit")
        except Exception as exc:
            log(f"youtube: couldn't text about it: {exc}")
    return "retry"


def _digest(st: dict, now: float, path: Optional[Path], text: Callable, planned: Callable) -> str:
    """Once a day after DIGEST_TIME: the day's videos and their times, in one text."""
    today = datetime.fromtimestamp(now)
    start = _at(today, DIGEST_TIME)
    day = today.date().isoformat()
    if st.get("texted") == day or start is None or today < start:
        return ""
    mine = sorted((v for v in st["videos"] if datetime.fromtimestamp(float(v["at"])).date() == today.date()),
                  key=lambda v: float(v["at"]))
    if not mine:
        return ""
    mark = {"private": "⏳", "scheduled": "🗓", "live": "✅", "public": "✅", "gave_up": "❌", "unchecked": "❔"}
    lines = [f"{_when(float(v['at']))} {mark.get(v.get('state'), '·')} {v.get('kind') or 'video'}: \"{str(v.get('title'))[:60]}\""
             for v in mine]
    try:
        want = int(planned())
    except Exception:
        want = 0
    head = f"🎮 GTA today: {len(mine)} video{'s' if len(mine) != 1 else ''} scheduled on YouTube"
    if want > len(mine):
        head += f" ({want - len(mine)} more not made yet: they go out at their times)"
    try:
        text(head + "\n" + "\n".join(lines))
    except Exception:
        return ""
    st["texted"] = day
    save(st, path)
    return "texted"


def main(argv: list[str]) -> int:
    for v in sorted(load()["videos"], key=lambda v: float(v.get("at") or 0)):
        print(datetime.fromtimestamp(float(v["at"])).strftime("%m-%d %I:%M %p"), f"{v.get('state', ''):10}",
              f"{v.get('kind', ''):5}", v.get("id"), str(v.get("title"))[:60])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
