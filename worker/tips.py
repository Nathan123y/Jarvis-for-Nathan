"""Tip Shorts: narrated "how to" Shorts about GTA 6, cut from other players' no-commentary gameplay.

The user's reference (12-03): D_Los1's "You're Escaping Heists WRONG in GTA 6!" (youtube.com/shorts/flSWZ8N3DGk,
1.3M views on an 8k-subscriber channel; his other GTA 6 tips get ~2k-330k, typically ~20k). What it does, and
what these copy:
  - ONE thing a player can repeat in their own game, told as a little story: the hook names the viewer's problem
    ("If you keep getting caught during heists..."), the steps, a turn ("But let's say everything goes wrong"), a
    payoff shown on screen, and a last line that runs straight back into the hook so the Short loops;
  - the footage shows EXACTLY what the narrator is saying at that second (the menu, the prompt, the money);
  - a tall crop of the gameplay over a blurred copy of itself, a fixed '"HOW TO" ...' title at the top in white
    with a pink glow, and 2-4 word captions in the upper middle with one word in pink;
  - a title like '"You're Escaping Heists WRONG in GTA 6!" #gta6'.

Footage first, the script second, so the two always match (the old narrated Shorts wrote a script and then looked
for footage; it never matched, and they got 0-62 views):
  1. scout: Gemini watches a 20-minute window of a no-commentary GTA 6 video (by its link, low resolution) and
     lists moments a viewer could learn from, scored 1-10; they wait in memory/tips.json.
  2. detail: Gemini watches the best moment again at high resolution, two frames a second: its shots, timed, with
     the exact words on screen.
  3. script: Claude writes the narration beat by beat onto those shots.
  4. Gemini TTS reads it, Whisper times the words, ffmpeg cuts each beat's footage to its spoken length.
GuideService posts them at game_guides.tip_times (YouTube Shorts).

    python3 -m worker.tips scout                 look for new moments now
    python3 -m worker.tips moments               the moments waiting
    python3 -m worker.tips make [--no-post]      one tip Short now
"""
from __future__ import annotations

import json
import random
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from worker import clip_scout as cs
from worker import clips
from worker import guides
from worker import viral as wv

STATE = ROOT / "memory" / "tips.json"
NS = "game_tips"
DEFAULTS = {"searches": "{game} gameplay no commentary,{game} walkthrough no commentary,{game} heist no commentary,"
                        "{game} robbery no commentary,{game} free roam no commentary,{game} side mission no commentary",
            "window_min": 20,               # minutes of a source Gemini watches per look (~85k tokens at low res)
            "min_score": 7,                 # moments Gemini scores lower are not kept
            "max_looks": 3,                 # windows watched per scout pass
            "keep": 12}                     # moments kept waiting
W, H, FPS = 1080, 1920, 30
FW, FH, FY = 1080, 1420, 250                # the gameplay crop and where it sits (the reference: y 240-1660)
LEAD = 0.25                                 # the narrator starts almost at once, like the reference
BUSY_WAIT_S = 20                            # the pause before asking Gemini again after a 503
TRY_MOMENTS = 3                             # waiting moments tried in one go before the tip is given up
PINK = "&H00FF3CF0&"                        # #F03CFF in ASS's BGR
WPS = 2.7                                   # the narrator's words per second


def settings() -> dict:
    try:
        from memory.config_manager import get_plugin_config
        stored = get_plugin_config(NS)
    except Exception:
        stored = {}
    out = dict(DEFAULTS)
    out.update({k: v for k, v in stored.items() if k in DEFAULTS and v is not None})
    return out


def load() -> dict:
    try:
        st = json.loads(STATE.read_text())
    except (OSError, ValueError):
        st = {}
    for k, v in (("moments", []), ("scouted", {}), ("bad", []), ("used", []), ("sources", [])):
        st.setdefault(k, v)
    return st


def save(st: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=1))
    tmp.replace(STATE)


# ── 1. finding moments ───────────────────────────────────────────────────────
NO_TALK = re.compile(r"no[\s-]*commentary|no[\s-]*talking|nocommentary", re.I)


def find_sources(game: dict, log: Callable = print) -> list[dict]:
    """No-commentary videos of the game on YouTube (6+ minutes), most watched first. Only "no commentary" ones:
    re-narrating someone's own tip video would be copying their work, and a second voice would fight ours."""
    from urllib.parse import quote_plus
    names = cs._list(game["game_names"])
    found = {}
    for q in cs._list(settings()["searches"]):
        q = q.format(game=game["game"])
        for url in (f"https://www.youtube.com/results?search_query={quote_plus(q)}&sp=CAMSBAgEEAE%253D",   # this month
                    f"https://www.youtube.com/results?search_query={quote_plus(q)}"):
            try:
                entries = cs.listing(url, 25)
            except Exception as exc:
                log(f"tips: couldn't search \"{q}\" ({str(exc)[:70]})")
                continue
            for e in entries:
                title = e.get("title") or ""
                if (e.get("id") and cs.is_game(title, names) and NO_TALK.search(title) and (e.get("duration") or 0) >= 360
                        and e.get("live_status") not in ("is_live", "is_upcoming")):
                    found.setdefault(e["id"], {"id": e["id"], "title": title[:120], "channel": e.get("channel") or e.get("uploader") or "",
                                               "duration": int(e.get("duration") or 0), "views": int(e.get("view_count") or 0)})
    return sorted(found.values(), key=lambda e: -e["views"])


# Gemini refuses (400 INVALID_ARGUMENT) any stretch of a YouTube video that ends at or past 60,000 s (16 h 40 min):
# found 12-10 on a 34-hour walkthrough, where every pick from its second half failed and ended that tip attempt.
# The last second it takes as an end is 59,999 (12-11: a window ending at exactly 60,000 was still refused)
GEMINI_REACH_S = 59999


def windows(duration: float, minutes: float) -> list[tuple[int, int]]:
    """A video cut into windows Gemini watches one at a time (a short last piece joins the one before), only as far
    into it as Gemini can reach."""
    duration = min(float(duration), GEMINI_REACH_S)
    step = int(minutes * 60)
    out = [(a, min(int(duration), a + step)) for a in range(0, int(duration), step)]
    if len(out) > 1 and out[-1][1] - out[-1][0] < 180:
        out[-2] = (out[-2][0], out[-1][1])
        out.pop()
    return out


def answer(text: str, key: str):
    """Gemini's JSON answer as the object that was asked for. It sometimes sends the bare list of shots or moments
    with no object around it ("Extra data" to a plain parse: the 19:30 tip of 12-06 was lost to that), or the
    object inside a list."""
    t = (text or "").strip()
    m = re.search(r"```(?:json)?\s*(.*?)```", t, re.S)
    if m:
        t = m.group(1).strip()
    try:
        raw = json.loads(t)
    except ValueError:
        return wv._json_from(t)
    if isinstance(raw, list) and raw and all(isinstance(x, dict) for x in raw):
        if all("start" in x for x in raw):
            return {key: raw}
        if len(raw) == 1:
            return raw[0]
    return raw


class Unwatchable(RuntimeError):
    """Gemini may never watch this video (age-restricted, private or removed): skip it, don't wait for it."""


def _video_refused(exc: Exception) -> bool:
    """A refusal about the video itself, not Gemini being busy: Gemini can't open age-restricted, private or deleted
    YouTube videos (403 PERMISSION_DENIED / 404 NOT_FOUND). Ve2M5i_DSKI, age-restricted, came first in the source
    list from 12-09 and every scout stopped on it, so no new tip moments were found."""
    s = str(exc)
    return ("403" in s and "PERMISSION_DENIED" in s) or ("404" in s and "NOT_FOUND" in s)


def _gemini_answers(c) -> bool:
    """A one-word text question, to tell a refused video from a refused key: True if Gemini answers it."""
    try:
        return bool((c.models.generate_content(model="gemini-3.5-flash-lite", contents="Reply with: ok").text or "").strip())
    except Exception:
        return False


def watch(url: str, a: float, b: float, prompt: str, detail: bool = False, log: Callable = print):
    """Gemini watches seconds a-b of a YouTube video by its link. The parsed JSON, or None if it couldn't.
    Raises Unwatchable when Gemini refuses the video itself (other videos still work)."""
    from core import gemini
    from google.genai import types
    c = gemini.client(timeout_ms=900000)
    meta = types.VideoMetadata(start_offset=f"{int(a)}s", end_offset=f"{int(b)}s", fps=2 if detail else None)
    res = types.MediaResolution.MEDIA_RESOLUTION_HIGH if detail else types.MediaResolution.MEDIA_RESOLUTION_LOW
    # the better model twice: its per-minute limit clears. The close second-by-second watch doesn't fall back to
    # flash-lite while flash is only overloaded (503) or at its per-minute limit: then the tip waits and the moment is
    # kept (12-10 04:01). Once flash's free DAILY quota is spent (20 a day; 12-10 it ran out before 05:00 and every
    # retry until midnight failed), flash-lite watches closely too, and detail() reads its clock-style times
    for model in ("gemini-3.5-flash", "gemini-3.5-flash", "gemini-3.5-flash-lite"):
        if _OUT_TODAY.get(model, 0) > time.time():
            continue
        if detail and model.endswith("-lite") and _OUT_TODAY.get("gemini-3.5-flash", 0) <= time.time():
            continue
        try:
            r = c.models.generate_content(
                model=model, contents=[types.Part(file_data=types.FileData(file_uri=url, mime_type="video/*"), video_metadata=meta), prompt],
                config=types.GenerateContentConfig(response_mime_type="application/json", media_resolution=res))
            raw = answer(r.text, "shots" if detail else "moments")
            if isinstance(raw, dict):
                return raw
            log(f"tips: {model} gave no JSON for {url[-11:]}")
        except Exception as exc:
            log(f"tips: {model} couldn't watch {url[-11:]} ({str(exc)[:90]})")
            if _video_refused(exc):
                if _gemini_answers(c):                      # the key works, so it's this video: no other model will open it
                    raise Unwatchable(f"Gemini can't open {url[-11:]} (age-restricted, private or removed)") from exc
                return None                                 # the key itself is refused: nothing to blame the video for
            until = _daily_limit(exc)
            if until:                                       # waiting a minute won't help: not again before it resets
                _OUT_TODAY[model] = until
                log(f"tips: {model}'s free daily limit is used up until {datetime.fromtimestamp(until):%H:%M}")
            elif "429" in str(exc):
                time.sleep(guides.INDEX_WAIT_S)
            elif "503" in str(exc) or "UNAVAILABLE" in str(exc):    # overloaded: usually back within the minute
                time.sleep(BUSY_WAIT_S)
    return None


_OUT_TODAY: dict = {}                       # model -> when its free daily quota comes back


def _daily_limit(exc: Exception) -> float:
    """When a 429 is the free tier's requests-per-DAY limit: the time it resets (Gemini's retryDelay), else 0."""
    s = str(exc)
    if "429" not in s or "PerDay" not in s:
        return 0.0
    m = re.search(r"retryDelay'?\"?:\s*'?\"?(\d+(?:\.\d+)?)s", s)
    return time.time() + (float(m.group(1)) if m else 3600.0)


SCOUT_PROMPT = """Watch this stretch of {game} gameplay footage. You are looking for moments to turn into a viral
"how to" {game} Short, like "You're Escaping Heists WRONG in GTA 6!" or "How to Rob Jewelry Stores the RIGHT Way in
GTA 6!": a narrator explains a smarter way to do something while the footage shows the player doing exactly that.

A good moment: 35-90 seconds of continuous play in which the player does something a viewer could LEARN and REPEAT
in their own game, and the result is visible: a way to make or find money, a better way through a robbery, heist,
chase or fight, a mechanic the game doesn't explain (character switching, crew commands, a phone app, a shop,
wanted/heat rules), a hidden spot or item, a trick with a car, weapon or the police. The steps must be visible
(menus, prompts, button hints and money counters count). NOT good: story cutscenes, plain driving, anything that
is only funny with nothing to learn, story spoilers.

JSON only:
{{"is_game": true/false,          // false if this isn't real {game} gameplay
 "commentary": true/false,       // true if a person talks over it, or a facecam or streamer overlay is on screen
 "moments": [{{"start": seconds from the start of this stretch, "end": seconds,
              "lesson": "what a viewer learns, one sentence",
              "steps": "what the player visibly does, in order, with the on-screen text, prompts and amounts you can read",
              "payoff": "the visible result at the end",
              "title": "a Short title in that style",
              "score": 1-10, how much a {game} player would want to know this}}]}}
Up to 3 moments, best first. An empty list is fine when nothing fits."""

DETAIL_PROMPT = """Watch this stretch of {game} gameplay closely, second by second. An editor will cut a "how to" Short
from it and a narrator will describe exactly what is on screen, so the timing and the on-screen text must be right.

The moment we want: {lesson}

JSON only:
{{"shots": [{{"start": seconds from the start of this stretch, "end": seconds,
            "what": "what is on screen and what the player does, 10-25 words",
            "text": "every on-screen word that matters here, read exactly (prompts, menu items, notices, money), or empty",
            "focus": "left, center or right: where across the frame the thing that matters is. If an important notice or
                      prompt is on screen (like a 'heat cleared' or 'cash' notice), where THAT is, even at the very edge",
            "keep": true or false}}],   // false for dead time: walking with nothing happening, loading, a menu left open idly
 "facts": ["what the footage proves, one sentence each, with exact names and amounts as shown"],
 "doubts": ["anything a narrator might get wrong, or that the footage does not show"]}}
Shots 2-8 seconds each, in order, covering the whole stretch. Start a new shot whenever an important notice, prompt or
menu appears or goes away (the editor reframes on it)."""


def _words(text: str) -> set:
    stop = {"the", "a", "an", "to", "in", "of", "and", "your", "you", "by", "for", "with", "on", "how", "gta", "6", "is", "it"}
    return {w for w in re.findall(r"[a-z0-9$]+", str(text).lower()) if w not in stop}


def similar(a: str, b: str) -> bool:
    x, y = _words(a), _words(b)
    return bool(x and y) and len(x & y) / min(len(x), len(y)) >= .6


def clean_moments(raw: dict, src: dict, w: tuple, min_score: float, taken: list[str]) -> list[dict]:
    out = []
    for m in raw.get("moments") or []:
        if not isinstance(m, dict):
            continue
        a, b = wv._num(m.get("start"), -1), wv._num(m.get("end"), -1)
        lesson = re.sub(r"\s+", " ", str(m.get("lesson") or "")).strip()
        score = wv._num(m.get("score"), 0)
        if a < 0 or not 20 <= b - a <= 150 or not lesson or score < min_score or w[0] + b > w[1] + 5:
            continue
        if any(similar(lesson, t) for t in taken + [x["lesson"] for x in out]):
            continue
        out.append({"source": src["id"], "url": f"https://www.youtube.com/watch?v={src['id']}", "channel": src.get("channel", ""),
                    "video": src.get("title", ""), "start": round(w[0] + a, 1), "end": round(w[0] + b, 1), "lesson": lesson[:300],
                    "steps": str(m.get("steps") or "")[:600], "payoff": str(m.get("payoff") or "")[:300],
                    "title": str(m.get("title") or "")[:90], "score": score, "found": time.time()})
    return out


def scout(log: Callable = print, want: int = 1) -> int:
    """Watches up to max_looks new windows of no-commentary videos until `want` good moments were found."""
    cfg, game = settings(), guides.settings()
    st = load()
    today = datetime.now().date().isoformat()
    if st.get("sources_day") != today or not st["sources"]:
        found = find_sources(game, log)
        if found:
            st["sources"], st["sources_day"] = found[:60], today
            save(st)
    taken = [m["lesson"] for m in st["moments"]] + [u.get("lesson", "") for u in st["used"]]
    added = looks = 0
    for src in st["sources"]:
        if looks >= int(cfg["max_looks"]) or added >= want:
            break
        if src["id"] in st["bad"]:
            continue
        done = [tuple(x) for x in st["scouted"].get(src["id"], [])]
        free = [w for w in windows(src["duration"], float(cfg["window_min"])) if w not in done]
        if not free:
            continue
        w = random.choice(free)
        looks += 1
        try:
            raw = watch(f"https://www.youtube.com/watch?v={src['id']}", w[0], w[1],
                        SCOUT_PROMPT.format(game=game["game"]), log=log)
        except Unwatchable as exc:
            st = load()
            st["bad"].append(src["id"])
            save(st)
            log(f"tips: \"{src['title'][:50]}\" can't be watched ({exc}); skipped from now on")
            continue
        if raw is None:
            break                                               # Gemini is out for now: try again later
        st = load()
        st["scouted"].setdefault(src["id"], []).append(list(w))
        if raw.get("is_game") is False or raw.get("commentary") is True:
            # one stretch judged unclean (a cutscene, a menu, or flash-lite standing in while flash is busy) is no
            # verdict on a video we've already made tips from: only that stretch is passed over. The two best sources
            # (15 tips between them) were banned for good on one such look (12-09, 12-13)
            if any(x.get("source") == src["id"] for x in st["used"] + st["moments"]):
                log(f"tips: {w[0] // 60}-{w[1] // 60} min of \"{src['title'][:50]}\" isn't clean gameplay; "
                    "that stretch is skipped (the video has given tips before)")
            else:
                st["bad"].append(src["id"])
                log(f"tips: \"{src['title'][:50]}\" isn't clean gameplay; skipped from now on")
            save(st)
            continue
        new = clean_moments(raw, src, w, float(cfg["min_score"]), taken)
        st["moments"] = sorted(st["moments"] + new, key=lambda m: -m["score"])[:int(cfg["keep"])]
        save(st)
        taken += [m["lesson"] for m in new]
        added += len(new)
        log(f"tips: watched {w[0] // 60}-{w[1] // 60} min of \"{src['title'][:50]}\": {len(new)} moment(s)"
            + "".join(f"\n  {m['score']:.0f}/10 {m['title']}" for m in new))
    return added


def _secs(v) -> float:
    """A time as Gemini wrote it: seconds, or "m:ss" / "h:mm:ss" text. -1 when it isn't a time."""
    if isinstance(v, str) and ":" in v:
        try:
            out = 0.0
            for x in v.strip().split(":"):
                out = out * 60 + float(x)
            return out
        except ValueError:
            return -1.0
    return wv._num(v, -1)


def from_clock(times: list, a: float, span: float) -> list:
    """(start, end) pairs Gemini gave as minutes.seconds of the WHOLE video (flash-lite: 11.24 ... 12.25 for 11:24 to
    12:25, and 269.24 ... for 4:29:24 deep into a long walkthrough), as seconds into the stretch [a, a + span]. Read
    as seconds they'd be one second of footage, or none at all. Only when every time reads as a clock inside the
    stretch and the numbers as written sit within a sliver of each other (a minute is 1.0); else unchanged."""
    ts = [t for p in times for t in p if t >= 0]
    if a < 60 or not ts or max(ts) - min(ts) >= span / 4:
        return times

    def clock(t: float):
        whole, frac = int(t), round((t - int(t)) * 100)
        return whole * 60 + frac if frac < 60 else None
    if any(clock(t) is None or not a - 3 <= clock(t) <= a + span + 3 for t in ts):
        return times
    return [tuple(clock(t) - a if t >= 0 else t for t in p) for p in times]


def detail(m: dict, log: Callable = print) -> dict:
    """The moment shot by shot. Times are seconds into the stretch [m["a"], m["b"]] it was watched over."""
    a, b = max(0.0, m["start"] - 6), min(m["end"] + 6, GEMINI_REACH_S)
    raw = watch(m["url"], a, b, DETAIL_PROMPT.format(game=guides.settings()["game"], lesson=m["lesson"]), detail=True, log=log)
    if raw is None:
        raise guides.Busy("Gemini couldn't watch the moment closely")
    listed = [s for s in raw.get("shots") or [] if isinstance(s, dict)]
    times = from_clock([(_secs(s.get("start")), _secs(s.get("end"))) for s in listed], a, b - a)
    fits = lambda p, off: 0 <= p[0] - off < p[1] - off <= b - a + 2
    # the times should count from the stretch's start; when none do but they fit counted from the video's start,
    # they're read that way
    off = a if a > 0 and not any(fits(p, 0) for p in times) and any(fits(p, a) for p in times) else 0
    shots = []
    for s, (x, y) in zip(listed, times):
        x, y = x - off, y - off
        if 0 <= x < y <= b - a + 2:
            shots.append({"start": round(x, 1), "end": round(min(y, b - a), 1),
                          "what": re.sub(r"\s+", " ", str(s.get("what") or "")).strip()[:200],
                          "text": re.sub(r"\s+", " ", str(s.get("text") or "")).strip()[:160],
                          "focus": str(s.get("focus") or "center").lower() if str(s.get("focus") or "").lower() in ("left", "right") else "center",
                          "keep": s.get("keep") is not False})
    if len(shots) < 4:
        given = ", ".join(f"{s.get('start')}-{s.get('end')}" for s in listed[:4])
        raise RuntimeError(f"Gemini's shot list of the moment is too thin ({len(shots)} shots of {len(listed)} listed"
                           f"{': ' + given if given else ''}; the stretch is {b - a:.0f} s)")
    tidy = lambda xs: [re.sub(r"\s+", " ", str(x)).strip()[:240] for x in xs or [] if str(x).strip()][:10]
    return {"a": a, "b": b, "shots": shots, "facts": tidy(raw.get("facts")), "doubts": tidy(raw.get("doubts"))}


# ── 2. the script ────────────────────────────────────────────────────────────
SCRIPT_PROMPT = """You write viral YouTube Shorts about {game} for a fan channel, in the "how to" tip format that is
blowing up right now. The model is D_Los1's "You're Escaping Heists WRONG in GTA 6!" (1.3 million views). Its whole
narration, for the feel of it:

"If you keep getting caught during heists in GTA 6, you're probably not using Jason and Lucia the right way. Because
even if the alarm goes off and the cops have you surrounded, there's still a way to escape. First, when you're
robbing a bank, take out the security guards in the back and make your way toward the vault. And one thing you need
to know, you can't disable the alarms in these bigger banks, so don't waste your time looking for that option. Once
you've grabbed the cash, you normally wanna get out before things get out of control. But let's say everything goes
wrong. The alarm goes off, the cops show up, and suddenly you're trapped inside the bank. Here's where things get
interesting. Instead of trying to fight your way out with both characters, tell Jason to drive. He'll start making
his way toward the getaway vehicle. Now switch to Jason and tell Lucia to distract the cops. While Lucia keeps the
police occupied, you can drive away and focus on losing your wanted level. And once you've escaped, just wait until
you see what happens when Lucia comes back. Because not only did she manage to lose the cops, she showed up with
every single loot bag. So not only did we escape a heist that went completely wrong, we didn't lose any of the money
either. And that's why you should be using both characters during your heists."

Your Short is cut from real gameplay: a stretch of another player's no-commentary video, {length:.0f} seconds long.
What it teaches: {lesson}
The steps as first seen: {steps}
The payoff: {payoff}

THE SHOTS (seconds from the start of the stretch | what's on screen | words readable on screen; [dead] = nothing
happens, skip it):
{shots}

What the footage proves: {facts}
Careful: {doubts}
{winners}
Tip Shorts already made (don't repeat one): {history}

You may search the web to check how a mechanic works, but the Short is about what THIS footage shows.

Write ONE JSON object and nothing else:
{{"title": "under 55 characters: the viewer is doing it wrong or missing out, one or two words in CAPS, ending 'in {game}!' (like 'You're Escaping Heists WRONG in GTA 6!', 'How to Rob Jewelry Stores the RIGHT Way in GTA 6!', 'This SECRET Farm Has $40,000+ in GTA 6!', 'Don't Make This $5,000 Mistake in GTA 6!')",
 "overlay": "the words fixed at the top of the screen the whole time, 4-9 words starting with \\"HOW TO\\" in quotes, Title Case, like '\\"HOW TO\\" Properly Complete Heists With Jason & Lucia'",
 "beats": [{{"from": seconds, "to": seconds, "say": "what the narrator says over that footage"}}],
 "caption": "one plain sentence about the Short",
 "hashtags": ["2-3 tags without #"]}}

The beats (7-12 of them) are the narration in order. Each beat is one sentence or half of one, said over ONE
stretch of the shots: "from"/"to" are seconds from the shot list, 3-9 seconds apart, and the words describe what is
on screen during it, so the viewer sees each thing as they hear it. About {wps} words per second of its stretch (a
5-second stretch is about 13 words).
- Beat 1 is the hook, over the most eye-catching seconds of all: MOTION (a chase, the robbery, a fight, fast
  driving), never a menu or a still screen; the payoff or the action may be shown first. Say the
  viewer's problem said to them, like "If you keep [problem] in {game}, you're probably not [doing the thing] the
  right way." or "You've been [doing X] wrong this whole time."
- Beat 2 is the promise ("Because even if ..., there's still a way to ...").
- Then the steps in the order the footage shows them ("First, ...", "Now ...", "Once you've ..."), using the exact
  names and amounts on screen.
- A turn about halfway: "But here's the part most players miss." / "Here's where things get interesting."
- The payoff, over the shot that shows it ("just wait until you see what happens when ...").
- The last beat sums up and ends so it runs straight back into the hook when the Short loops ("And that's why you
  should be ... during your heists.").
After the hook, stretches go forward in time and don't overlap; skip [dead] shots. All the stretches together are
35-60 seconds. Spoken English, "you", contractions, no filler, no "in this video", no asking for likes or follows.
Never claim anything the footage and the facts don't show: when unsure why something happens, say what happens."""


def shot_lines(d: dict) -> str:
    return "\n".join(f"{s['start']:.0f}-{s['end']:.0f} | {s['what']}" + (f" | \"{s['text']}\"" if s["text"] else "")
                     + ("" if s["keep"] else " [dead]") for s in d["shots"])


def clean_script(raw, length: float) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("no script")
    tidy = lambda v: re.sub(r"\s+", " ", str(v or "")).strip()
    beats = []
    for b in raw.get("beats") or []:
        if not isinstance(b, dict) or not tidy(b.get("say")):
            continue
        x, y = wv._num(b.get("from"), -1), wv._num(b.get("to"), -1)
        if 0 <= x < length and y - x >= 1.5:
            beats.append({"from": round(x, 1), "to": round(min(y, length), 1), "say": tidy(b["say"])})
    title, overlay = tidy(raw.get("title")).strip('"“”'), tidy(raw.get("overlay"))
    words = sum(len(b["say"].split()) for b in beats)
    if len(beats) < 5 or not title or not 70 <= words <= 210:
        raise ValueError(f"the tip script is unusable ({len(beats)} beats, {words} words, title {title!r})")
    tags = []
    for t in list(raw.get("hashtags") or []) + ["gta6", "gta6tips"]:
        t = re.sub(r"[^a-z0-9]", "", str(t).lower())
        if t and t not in tags and t != "shorts":               # "#shorts" is added to the description once
            tags.append(t)
    return {"title": title[:80], "overlay": (overlay or title)[:80], "beats": beats,
            "caption": tidy(raw.get("caption")) or title, "hashtags": tags[:3]}


def _winners() -> str:
    try:
        from worker import yt_stats
        return yt_stats.prompt_line(("tip",), "tip Shorts")
    except Exception:
        return ""


def write_script(m: dict, d: dict, history: list) -> dict:
    game = guides.settings()
    prompt = SCRIPT_PROMPT.format(game=game["game"], length=d["b"] - d["a"], lesson=m["lesson"], steps=m["steps"], payoff=m["payoff"],
                                  shots=shot_lines(d), facts="; ".join(d["facts"]) or "(none listed)",
                                  doubts="; ".join(d["doubts"]) or "(none)", winners=_winners(),
                                  history="; ".join(history[-30:]) or "none yet", wps=WPS)
    text = guides._write(prompt, effort=game["claude_effort"])
    if not text:
        raise guides.Busy("neither Claude nor Gemini could write the tip script")
    return clean_script(wv._json_from(text), d["b"] - d["a"])


# ── 3. the edit ──────────────────────────────────────────────────────────────
STOP = {"the", "a", "an", "to", "in", "of", "and", "or", "you", "your", "it", "is", "on", "at", "for", "with", "that",
        "this", "be", "are", "was", "so", "if", "but", "just", "can", "get", "it's", "you're", "i", "we", "he", "she"}


def respell(words: list[tuple], script: list[str]) -> list[tuple]:
    """Whisper's timings with the script's spelling: the narrator reads the script word for word, and Whisper
    mishears names ("Globe Oil" came out as "boil", 12-03)."""
    import difflib
    norm = lambda t: re.sub(r"[^a-z0-9]", "", str(t).lower())
    heard, said = [norm(w[2]) for w in words], [norm(t) for t in script]
    out = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, heard, said, autojunk=False).get_opcodes():
        if tag == "equal" or (tag == "replace" and i2 - i1 == j2 - j1):
            out += [(w[0], w[1], script[j1 + k], w[3]) for k, w in enumerate(words[i1:i2])]
        elif tag == "replace" and (i2 - i1 == 1 or j2 - j1 == 1):  # "SFB1000" for "SFB 1000", "$1" ",392" for "$1,392"
            ws = words[i1:i2]
            out.append((ws[0][0], ws[-1][1], " ".join(script[j1:j2]), min(w[3] for w in ws)))
        else:
            out += words[i1:i2]
    return out


def caption_chunks(words: list[tuple], total: float) -> list[tuple]:
    """Whisper's words as (from, to, TEXT, pink word index) captions of up to four words, like the reference."""
    said = [w for w in words if w[2] and re.search(r"\w", w[2])]
    chunks, cur = [], []
    for w in said:
        if cur and (len(cur) >= 4 or len(" ".join(c[2] for c in cur + [w])) > 22 or w[0] - cur[-1][1] > .45
                    or re.search(r"[.!?,]$", cur[-1][2])):
            chunks.append(cur)
            cur = []
        cur.append(w)
    if cur:
        chunks.append(cur)
    out = []
    for i, c in enumerate(chunks):
        a = c[0][0]
        nxt = chunks[i + 1][0][0] if i + 1 < len(chunks) else total
        b = min(nxt, max(c[-1][1] + .3, a + .3), total)
        toks = [re.sub(r"^[\"'(]+|[.,;:\")]+$", "", x[2]).upper() for x in c]
        plain = [re.sub(r"[^a-z']", "", t.lower()) for t in toks]
        pick = max(range(len(toks)), key=lambda k: (plain[k] not in STOP, len(plain[k]), k))
        if b - a >= .12:
            out.append((round(a, 2), round(b, 2), toks, pick))
    return out


def font() -> str:
    """The reference's heavy geometric sans (Poppins-like): Avenir Next Heavy is the Mac's closest (checked side by
    side, 12-03); libass finds it through CoreText."""
    return "Avenir Next Heavy" if Path("/System/Library/Fonts/Avenir Next.ttc").exists() else "Arial Black"


EDGE_MAX = 3.5                      # seconds an edge framing (on a notice) holds before going back to the middle
CAP_Y, CAP_Y_LOW = 780, 1100        # the captions' height; lower while an edge shot is up (its notice sits around 800)


def write_ass(overlay: str, chunks: list[tuple], total: float, out: Path, low: Callable = lambda t: False) -> Path:
    """The fixed title at the top (white, pink glow) and the captions in the upper middle (white, one word pink).
    low(t) = the picture at second t is framed on a notice at the screen's edge: the caption moves down off it."""
    f = font()
    styles = (f"Style: TopGlow,{f},78,&H00FFFFFF,&H00FFFFFF,{PINK},&H00000000,0,0,0,0,100,100,0,0,1,10,0,8,130,130,185,1\n"
              f"Style: Top,{f},78,&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,0,0,0,0,100,100,0,0,1,3,0,8,130,130,185,1\n"
              f"Style: Cap,{f},76,&H00FFFFFF,&H00FFFFFF,&H00000000,&H78000000,0,0,0,0,100,100,0,0,1,5,2,5,270,270,0,1")
    end = clips._ass_time(total)
    top = guides._safe(overlay)
    lines = [f"Dialogue: 0,0:00:00.00,{end},TopGlow,,0,0,0,,{{\\blur7}}{top}",
             f"Dialogue: 1,0:00:00.00,{end},Top,,0,0,0,,{{\\blur0.6}}{top}"]
    for a, b, toks, pick in chunks:
        text = " ".join((f"{{\\c{PINK}\\3c&H00400040&}}{guides._safe(t)}{{\\c&H00FFFFFF&\\3c&H00000000&}}" if k == pick else guides._safe(t))
                        for k, t in enumerate(toks))
        lines.append(f"Dialogue: 2,{clips._ass_time(a)},{clips._ass_time(b)},Cap,,0,0,0,,"
                     f"{{\\pos(540,{CAP_Y_LOW if low((a + b) / 2) else CAP_Y})\\blur1.2\\fscx88\\fscy88\\t(0,70,\\fscx100\\fscy100)}}{text}")
    out.write_text(guides.ASS_HEAD.format(w=W, h=H, styles=styles) + "\n".join(lines) + "\n")
    return out


def shot_command(src: Path, at: float, dur: float, focus: str, bars: str, out: Path, zoom_in: bool) -> list[str]:
    """One beat's footage, 1080x1920: a tall crop of the gameplay over a blurred, darker copy of the same frames."""
    kx = {"left": 0.0, "right": 1.0}.get(focus, .5)          # all the way to the edge: notices sit in the corners
    zz = .035 if focus == "center" else 0                    # no zoom on an edge shot: it would trim the notice
    z = f"(1+{zz}*t/{dur:.2f})" if zoom_in else f"(1+{zz}-{zz}*t/{dur:.2f})"
    pre = f"crop={bars}," if bars else ""
    fc = (f"[0:v]fps={FPS},{pre}split=2[a][b];"
          f"[a]scale=360:640:force_original_aspect_ratio=increase,crop=360:640,boxblur=14:2,scale={W}:{H},"
          f"eq=brightness=-0.06:saturation=1.15[bg];"
          f"[b]crop='min(iw,ih*{FW}/{FH})':ih:'(iw-ow)*{kx}':0,scale={FW}:{FH},"
          f"scale=w='2*trunc({FW // 2}*{z})':h='2*trunc({FH // 2}*{z})':eval=frame,crop={FW}:{FH}[fg];"
          f"[bg][fg]overlay=0:{FY},setsar=1,format=yuv420p[v];"
          # the game sound, padded with silence: a download whose sound stops early (12-13: 44 s of sound in 105 s of
          # video) gave the later pieces no sound track at all, and the final mix's [0:a] then failed the whole tip
          f"[0:a:0]aresample=48000,apad=whole_dur={dur:.2f}[a]")
    return [wv.ffmpeg(), "-loglevel", "error", "-y", "-ss", f"{at:.2f}", "-t", f"{dur:.2f}", "-i", str(src),
            "-filter_complex", fc, "-map", "[v]", "-map", "[a]", "-t", f"{dur:.2f}",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "17", "-c:a", "aac", "-ar", "48000", "-ac", "2",
            "-video_track_timescale", "15360", str(out)]


FETCH_TRIES, FETCH_WAIT_S = 3, 20


def fetch(m: dict, d: dict, dest: Path, log: Callable = print) -> Path:
    """The stretch the shot list's seconds count from, cut exactly there (the beats are timed against it). A failed
    download is tried again: 12-10 10:53 one blip ("ffmpeg exited with code 8") cost that day's 19:30 tip, and the
    same stretch downloaded fine later."""
    import yt_dlp
    if dest.exists():
        return dest
    for n in range(1, FETCH_TRIES + 1):
        try:
            with cs._ydl(outtmpl=str(dest.with_suffix(".%(ext)s")), merge_output_format="mp4", force_keyframes_at_cuts=True,
                         format="bv*[height<=1080][ext=mp4]+ba[ext=m4a]/b[height<=1080][ext=mp4]/b[height<=1080]/b",
                         download_ranges=yt_dlp.utils.download_range_func(None, [(d["a"], d["b"])])) as y:
                y.download([m["url"]])
            if not dest.exists():
                raise RuntimeError("the gameplay download left no file")
            return dest
        except Exception as exc:
            dest.unlink(missing_ok=True)                        # never a half-written stretch on the next try
            if n == FETCH_TRIES:
                raise
            log(f"tips: the gameplay download failed ({str(exc)[:80]}); trying again (try {n + 1})")
            time.sleep(FETCH_WAIT_S)
    return dest


def plan(beats: list[dict], starts: list[float], total: float, length: float) -> list[dict]:
    """Each beat's footage for exactly as long as the narrator speaks it: from the beat's own "from", running on
    past its "to" if the voice is longer (the gameplay just continues), pulled earlier at the end of the stretch."""
    ends = starts[1:] + [total]
    out = []
    for i, (b, s, e) in enumerate(zip(beats, starts, ends)):
        dur = (e - s) + (LEAD if i == 0 else 0) + (.4 if i == len(beats) - 1 else 0)
        at = max(0.0, min(b["from"], length - dur - .05))
        out.append({"at": round(at, 2), "seconds": round(dur, 2)})
    return out


def pieces(p: dict, shots: list[dict]) -> list[tuple]:
    """One beat's footage as (at, seconds, focus) pieces: cut where Gemini's shots change framing (a notice popping up
    at the edge of the screen), never into slivers under a second."""
    a, b = p["at"], p["at"] + p["seconds"]
    focus = lambda t: next((s["focus"] for s in shots if s["start"] <= t < s["end"]), "center")
    edges = sorted({s["start"] for s in shots if a + 1.0 < s["start"] < b - 1.0})
    edges += [x + EDGE_MAX for x in edges if focus(x + .5) != "center" and a < x + EDGE_MAX < b - 1.0]
    if focus(a + .5) != "center" and a + EDGE_MAX < b - 1.0:
        edges.append(a + EDGE_MAX)
    edges = [a] + sorted(set(edges)) + [b]
    out = []
    for x, y in zip(edges, edges[1:]):
        f = focus(x + min(.5, (y - x) / 2))
        if f != "center" and any(e < x <= e + EDGE_MAX + .01 for e in edges if focus(e + .5) == f and e < x):
            f = "center"                                        # the notice has been read: back on the action
        if out and out[-1][2] == f:
            out[-1] = (out[-1][0], round(y - out[-1][0], 2), f)
        else:
            out.append((round(x, 2), round(y - x, 2), f))
    return out


def mix(lead: float) -> str:
    """The game's own sound under the narrator (ducked, not muted), no music: it should feel like real play."""
    ms = int(lead * 1000)
    return (f"[0:a]volume=0.55[g0];[1:a]aresample=48000,pan=stereo|c0=c0|c1=c0,adelay={ms}|{ms},asplit=2[n][nsc];"
            "[g0][nsc]sidechaincompress=threshold=0.03:ratio=8:attack=15:release=350:makeup=1[g];"
            "[g][n]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.85[a]")


def top_up(log: Callable = print, low: int = 3, every_h: float = 3) -> int:
    """Between slots: a few moments always waiting, so a slot never waits on Gemini watching footage."""
    st = load()
    if len(st["moments"]) >= low or time.time() - float(st.get("last_scout") or 0) < every_h * 3600:
        return 0
    st["last_scout"] = time.time()
    save(st)
    return scout(log, want=2)


def make(cfg: Optional[dict] = None, log: Callable = print, resume: Optional[Path] = None) -> dict:
    """One tip Short, from a waiting moment (looking for one first if none waits) to the finished mp4 and its record.
    A failure after the moment was taken carries the job folder (exc.job): its moment, script and voice are kept
    there, so the morning batch can finish that same tip on its next try instead of losing the moment."""
    cfg = cfg or guides.settings()
    job = resume or guides.WORK / (datetime.now().strftime("%Y%m%d-%H%M%S") + "-tip")
    job.mkdir(parents=True, exist_ok=True)
    job = job.resolve()
    try:
        return _make(cfg, log, job)
    except Exception as exc:
        if (job / "moment.json").exists():
            exc.job = job
        raise


def _make(cfg: dict, log: Callable, job: Path) -> dict:
    st = load()
    mfile = job / "moment.json"
    if mfile.exists():
        m, d = (json.loads(mfile.read_text())[k] for k in ("moment", "detail"))
    else:
        if not st["moments"]:
            scout(log)
            st = load()
        if not st["moments"]:
            raise guides.Busy("no tip moment found yet (Gemini watched footage but nothing fit, or it's busy)")
        m = d = None
        gone = set()                                        # videos found unwatchable in this run (st["bad"] only stops
        for cand in list(st["moments"])[:TRY_MOMENTS]:      # scouting a source: its waiting moments are still good)
            if cand["source"] in gone:                      # a moment that can't be cut is dropped and the next is tried:
                continue
            try:                                            # one bad moment used to cost the whole tip (12-06 19:32)
                m, d = cand, detail(cand, log)
            except guides.Busy:
                raise
            except RuntimeError as exc:
                m = None
                log(f"tips: \"{str(cand.get('title') or cand['lesson'])[:50]}\" can't be cut ({exc}); trying the next moment")
                if isinstance(exc, Unwatchable):            # its video went age-restricted or private: none of its moments
                    gone.add(cand["source"])                # can be watched or downloaded any more
                    st = load()
                    st["bad"].append(cand["source"])
                    st["moments"] = [x for x in st["moments"] if x["source"] != cand["source"]]
                    save(st)
            st = load()
            st["moments"] = [x for x in st["moments"] if (x["source"], x["start"]) != (cand["source"], cand["start"])]
            st["used"] = (st["used"] + [{"lesson": cand["lesson"], "source": cand["source"], "start": cand["start"],
                                         "at": time.time()}])[-300:]
            save(st)
            if d is not None:
                break
        if d is None:
            raise guides.Busy("the waiting tip moments couldn't be cut; looking for new ones")
        mfile.write_text(json.dumps({"moment": m, "detail": d}, indent=1))
    length = d["b"] - d["a"]

    sfile = job / "script.json"
    if sfile.exists():
        script = json.loads(sfile.read_text())
    else:
        history = [v["title"] for v in wv.load_state(guides.STATE)["videos"] if v.get("kind") == "tip"]
        script = write_script(m, d, history)
        sfile.write_text(json.dumps(script, indent=1))
    beats = script["beats"]
    log(f"tips: \"{script['title']}\" ({sum(len(b['say'].split()) for b in beats)} words, {len(beats)} beats) "
        f"from {m['channel']}'s \"{m['video'][:50]}\"")

    sections = [{"say": b["say"]} for b in beats]
    voice = job / "voice.wav"
    if not voice.exists():
        guides.narrate(sections, job, log)
    total = clips.wav_seconds(voice)
    words = clips.hear_words(voice, 0, total)
    starts = guides.section_times(sections, words, total)
    said = respell(words, [t for b in beats for t in b["say"].split()])
    chunks = [(a + LEAD, b + LEAD, t, k) for a, b, t, k in caption_chunks(said, total)]

    src = fetch(m, d, job / "footage.mp4", log)
    length = min(length, float(clips.probe(src)["duration"]))
    try:
        bars = guides.detect_bars(src)
    except Exception:
        bars = ""
    shots_dir = job / "shots"
    shots_dir.mkdir(exist_ok=True)
    listing = []
    cut = [x for p in plan(beats, starts, total, length) for x in pieces(p, d["shots"])]
    for i, (at, secs, focus) in enumerate(cut):
        f = shots_dir / f"{i:03d}.mp4"
        done = subprocess.run(shot_command(src, at, secs, focus, bars, f, i % 2 == 0), capture_output=True, text=True, timeout=600)
        if done.returncode or not f.exists():
            raise RuntimeError(f"ffmpeg couldn't cut piece {i} ({done.stderr.strip()[-160:]})")
        listing.append(f"file '{f}'")
    (job / "shots.txt").write_text("\n".join(listing) + "\n")

    guides.OUT.mkdir(parents=True, exist_ok=True)
    slug = re.sub(r"[^a-z0-9]+", "-", script["title"].lower()).strip("-")[:60]
    out = guides.OUT / f"{datetime.now():%Y%m%d-%H%M%S}-tip-{slug}.mp4"
    length_out = total + LEAD + .4
    subs = Path(tempfile.gettempdir()) / f"jarvis-tip-{int(time.time() * 1000)}.ass"
    edge, t = [], 0.0
    for at, secs, focus in cut:
        if focus != "center":
            edge.append((t, t + secs))
        t += secs
    write_ass(script["overlay"], chunks, length_out, subs, low=lambda x: any(a <= x < b for a, b in edge))
    try:
        done = subprocess.run(
            [wv.ffmpeg(), "-loglevel", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(job / "shots.txt"), "-i", str(voice),
             "-filter_complex", f"[0:v]subtitles=f={subs}:fontsdir=/System/Library/Fonts/Supplemental,format=yuv420p[v];" + mix(LEAD),
             "-map", "[v]", "-map", "[a]", "-t", f"{length_out:.2f}", "-c:v", "libx264", "-preset", "medium", "-crf", "19",
             "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(out)], capture_output=True, text=True, timeout=3600)
    finally:
        subs.unlink(missing_ok=True)
    if done.returncode or not out.exists():
        raise RuntimeError(f"ffmpeg couldn't build the tip Short ({done.stderr.strip()[-200:]})")

    tags = script["hashtags"]
    title = f"\"{script['title']}\" #{tags[0] if tags else 'gta6'}"
    credit = f"Gameplay: {m['channel']} (no commentary)" if m.get("channel") else ""
    rec = {"kind": "tip", "path": str(out), "job": str(job), "title": title[:100], "topic": m["lesson"][:120],
           "tags": ["gta 6", "gta 6 tips", "gta 6 how to"] + tags, "seconds": round(length_out), "made": time.time(),
           "source": m["url"], "caption": f"{script['caption']} " + " ".join("#" + t for t in tags),
           "description": "\n\n".join(x for x in (script["caption"], credit, " ".join("#" + t for t in tags + ["shorts"])) if x)}
    out.with_suffix(".json").write_text(json.dumps(rec, indent=1))
    return rec


def main(argv: list[str]) -> int:
    cmd = argv[0] if argv else "moments"
    if cmd == "scout":
        print(f"{scout(want=3)} new moment(s)")
        return 0
    if cmd == "make":
        cfg = guides.settings()
        rec = make(cfg, resume=Path(argv[argv.index("--resume") + 1]) if "--resume" in argv else None)
        print(json.dumps(rec, indent=1))
        if cfg["post"] and "--no-post" not in argv:
            st = wv.load_state(guides.STATE)
            st["videos"].append(rec)
            wv.save_state(st, guides.STATE)
            print(guides.GuideService().deliver(rec, cfg))
        return 0
    st = load()
    for m in st["moments"]:
        print(f"{m['score']:.0f}/10  {m['title'][:60]:60}  {m['channel'][:20]}  {m['start']:.0f}-{m['end']:.0f}s")
    print(f"{len(st['moments'])} waiting, {len(st['used'])} used, {len(st['scouted'])} videos looked at")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
