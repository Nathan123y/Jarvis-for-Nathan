"""Game clips: gameplay clips (GTA 6 at launch) cut into vertical shorts and posted to the videos' TikTok and
Instagram accounts, in the gaps between the daily "what if" videos (worker/viral.py).

Clips come from one folder, ~/Movies/Jarvis Clips/inbox, used oldest first, one per time slot. The scout
(worker/clip_scout.py) fills it from Twitch and YouTube; anything you drop there yourself is used the same way.
Name a file "@streamer anything.mp4" (or put the name in a .txt beside it) to credit the streamer on screen.

Each clip:
  1. Gemini watches it and picks the best 15-30 seconds, a hook title, one spoken hook line and the caption.
     A clip with nothing worth posting is moved to inbox/skipped.
  2. ffmpeg builds the 1080x1920 video: the gameplay over a blurred copy of itself, the big hook title on from
     the first frame (yellow key words), the streamer's credit under the picture, the game's own sound. When the
     stream has a webcam (worker/facecam.py finds it), the streamer's face goes across the top, the game under it.
     A red "SUBSCRIBE" card pops up over the last seconds (11-30: thousands of views, 2 subscribers).
  3. Only with voice_hook on (off since 11-25): a narrator (the daily videos' Gemini voice) says the hook line first.
     What the streamer says is put on screen a few words at a time (Whisper, run on this Mac, times each word).
  4. It posts to TikTok and Instagram through the same logged-in Chrome profiles as the daily videos.

    python3 -m worker.clips make FILE [--no-post]   cut one clip now (and post it, unless --no-post)
    python3 -m worker.clips status                  the inbox and the last clips
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from worker import viral as wv

HOME = Path.home() / "Movies" / "Jarvis Clips"
INBOX = HOME / "inbox"                  # drop clips here
SKIPPED = INBOX / "skipped"             # clips Gemini found nothing in, or that couldn't be cut
OUT = HOME / "ready"                    # the finished vertical videos (deleted once posted to both apps)
STATE = ROOT / "memory" / "clips.json"
NS = "game_clips"
VIDEO = (".mp4", ".mov", ".mkv", ".webm", ".m4v")
W, H = 1080, 1920
# where a widescreen clip sits in the tall frame: zoomed in to a square over half the screen (its sides cropped), like the
# big clip channels; at a third of the screen with dark space around it the Shorts got no views (11-16)
PICTURE_Y, PICTURE_H = 470, 1080
# when the stream has a facecam (user, 11-28: "make sure ur including the streamers face"), the same space is split:
# the streamer's webcam across the top, the game under it at almost its full width
CAM_H = 500
GAME_Y, GAME_H = PICTURE_Y + CAM_H, PICTURE_H - CAM_H
DEFAULTS = {"enabled": True,
            # five a day (user, 11-14: "hundreds of short funny clips"); since 11-25 they also take the narrated
            # Shorts' old slots, as the GTA channel is clips only. Hourly posting killed views in early November.
            # 12-07: the times follow the views. 5 PM clips hit (100+ views) 8 times in 10, noon / 3 PM / 9 PM and
            # after-midnight clips about 1 in 20, so the noon and 9 PM clips moved to follow the 5 PM one
            # (`python3 -m worker.yt_stats hours` shows the count per hour).
            # 12-10: the 6 and 7 PM clips got 0-2 views all six times: the channel gets one hit a day and an evening
            # clip after the 5 PM one never is it. The two others moved far from 5 PM, to the hours with the next
            # best record (early morning, late night), as a test
            "times": "06:00,17:00,22:00",
            # the time that works best gets the best clip: until it has gone out today, any other post leaves the
            # top-ranked waiting clip alone ("" = no holding back)
            "best_time": "17:00",
            "instagram": False,             # off = GTA clips never go to Instagram, even while the daily videos do (11-19)
            "tiktok": True,                 # off = the clip skips TikTok (set off 11-15: the account's views were at zero)
            # a moment caught on a live stream doesn't wait for the next time above: it's cut and posted as soon as
            # it's in (user, 11-16: "right away clip it"), but spaced out and capped so the account isn't flooded
            "live_now": True,               # (not while schedule_ahead is on: the moments wait for the morning batch)
            "live_gap_min": 30,
            "live_max_day": 12,
            "stale_h": 48,                  # clips waiting longer than this are set aside, not posted
            # every planned post goes out (user, 11-28: "posting as much as we had plan so the algorithm pushes our
            # videos"): a set time missed (the Mac asleep, Gemini down) is made up later that day, one clip per time,
            # never two posts closer than min_gap_min; a failed upload is tried again before the clip is given up
            "catch_up_h": 12,
            # the day's clips are made in one batch at batch_time, while nobody is at the Mac, and uploaded as private
            # with YouTube's schedule set for their times (user, 12-10: "schedule videos... instead of posting one by
            # one and lagging my computer"; worker/yt_schedule.py). A time the batch couldn't fill is posted at its
            # time as before. False = every clip made and posted at its time
            "schedule_ahead": True,
            "batch_time": "05:00",
            "min_gap_min": 40,
            "upload_tries": 3,
            "retry_min": 10,
            "youtube": True,                # also a YouTube Short on the GTA channel (user, 11-14: "our three accounts")
            "post": True,
            "game": "GTA 6",
            "hashtags": "gta6,gta,gaming",          # few tags, like the big channels (a wall of tags reads as spam)
            "min_seconds": 15,
            "max_seconds": 30,              # 15-30 s clips hold viewers best on all three apps
            "captions": True,               # what the streamer says, word by word, in yellow over the picture
            "facecam": True,                # the streamer's webcam on top, the game under it (when the stream has one)
            "voice_hook": False,            # True = an AI narrator says one hook line over the first seconds; off
                                            # (user, 11-25: only the game and the streamer talking)
            "subscribe_card": 2.5,          # seconds at the end with the "SUBSCRIBE" card (0 = none); the clips only go to YouTube
            "ai_label": False}              # real gameplay footage, not AI-made video


class Skip(RuntimeError):
    """This clip isn't worth posting (or can't be cut): set it aside and take the next one."""


class Busy(RuntimeError):
    """Gemini couldn't be reached to watch the clip: try again later, never post a clip nobody watched."""


def settings() -> dict:
    try:
        from memory.config_manager import get_plugin_config
        stored = get_plugin_config(NS)
    except Exception:
        stored = {}
    out = dict(DEFAULTS)
    out.update({k: v for k, v in stored.items() if k in DEFAULTS and v is not None})
    return out


def post_settings(cfg: dict) -> dict:
    """The clip settings plus the accounts, which are always the daily videos' own accounts."""
    v = wv.settings()
    return dict(cfg, instagram=bool(v["instagram"] and cfg.get("instagram", True)), handle=v["handle"], ig_handle=v["ig_handle"])


# ── the inbox ────────────────────────────────────────────────────────────────
def inbox(folder: Path = INBOX, now: Optional[float] = None, settle_s: float = 60) -> list[Path]:
    """Clips waiting, oldest first. A file still being copied in (changed in the last minute) waits."""
    now = now or time.time()
    try:
        files = [f for f in folder.iterdir() if f.is_file() and f.suffix.lower() in VIDEO and not f.name.startswith(".")]
    except OSError:
        return []
    return sorted((f for f in files if now - f.stat().st_mtime >= settle_s), key=lambda f: f.stat().st_mtime)


def credit_for(src: Path) -> str:
    """The streamer to credit: the first line of "<clip>.txt", else a leading "@name" in the file name."""
    note = src.with_suffix(".txt")
    text = ""
    try:
        text = note.read_text().strip().splitlines()[0] if note.exists() else ""
    except (OSError, IndexError):
        text = ""
    m = re.match(r"@?([A-Za-z0-9_.]{2,30})\s*$", text.strip()) or re.match(r"@([A-Za-z0-9_.]{2,30})", src.name)
    return m.group(1).strip(".") if m else ""


SITES = {"twitch": ("twitch.tv/{}", "Twitch"), "youtube": ("youtube.com/@{}", "YouTube"), "kick": ("kick.com/{}", "Kick")}
NOTES = (".txt", ".json")               # files that may sit beside a clip: your credit note, the scout's note


def source_for(src: Path) -> tuple[str, str]:
    """(who to credit, which site) - from the scout's "<clip>.json" when there is one, else credit_for + Twitch."""
    try:
        note = json.loads(src.with_suffix(".json").read_text())
        name = re.sub(r"[^A-Za-z0-9_.]", "", str(note.get("credit") or ""))[:30]
        if name:
            return name, note.get("site") if note.get("site") in SITES else "twitch"
    except (OSError, ValueError, AttributeError):
        pass
    return credit_for(src), "twitch"


def fingerprint(src: Path) -> str:
    """Size plus a hash of the first megabyte: the same clip dropped in twice is posted once."""
    with open(src, "rb") as f:
        return f"{src.stat().st_size}-{hashlib.md5(f.read(1 << 20)).hexdigest()[:16]}"


def probe(src: Path) -> dict:
    out = subprocess.run([wv.ffmpeg(), "-hide_banner", "-i", str(src)], capture_output=True, text=True, timeout=120).stderr
    return parse_probe(out)


def parse_probe(out: str) -> dict:
    dur = re.search(r"Duration: (\d+):(\d+):([\d.]+)", out)
    size = re.search(r"Stream #.*Video:.*?\b(\d{3,5})x(\d{3,5})\b", out)
    if not dur or not size:
        raise Skip("not a video ffmpeg can read")
    return {"duration": int(dur.group(1)) * 3600 + int(dur.group(2)) * 60 + float(dur.group(3)),
            "w": int(size.group(1)), "h": int(size.group(2)), "audio": bool(re.search(r"Stream #.*Audio:", out))}


# ── 1. Gemini watches the clip ───────────────────────────────────────────────
PLAN_PROMPT = """You edit gameplay clips of {game} into viral vertical shorts for TikTok and Instagram Reels.
Watch and listen to the attached clip ({duration:.0f} seconds long) and answer with ONE JSON object:

{{"ok": true or false,            // false when nothing in it would make a stranger stop scrolling, when it is not
                                 // gameplay, or when it has slurs, real-world violence, nudity or someone's private details
 "why": "one short sentence",
 "start": seconds, "end": seconds,   // the best {min_s}-{max_s} second stretch. Start 1-3 seconds BEFORE the moment
                                 // builds (never mid-sentence), end right after the payoff or the reaction to it
 "title": "the hook shown on screen from the first frame: 4-9 words, says exactly what is about to happen, makes
           people need to see it. No emojis, no hashtags, no clickbait that the clip does not deliver",
 "highlight": ["1-3 words from the title to colour yellow"],
 "hook": "ONE spoken sentence (8-16 words) a narrator says over the first seconds to set the moment up, deadpan,
          adding something the title does not say. No 'watch till the end', no 'wait for it'",
 "caption": "the post's caption: one short line, lower-key than the title, a question or a take people will answer",
 "hashtags": ["2-4 specific tags without #, e.g. the mission, the vehicle, the glitch"]}}

Only describe what is really in the clip. Never call footage "leaked" and never invent a claim about the game:
if a streamer is watching one of the publisher's official trailers or gameplay showcases, the title is about the
streamer's reaction or about what the official footage shows. Say ok=false when the clip is about a different game.
{winners}
JSON only."""


def gemini_plan(src: Path, info: dict, cfg: dict, log: Callable = print) -> Optional[dict]:
    """Gemini watches a small copy of the clip. None when it can't be reached."""
    from core import gemini
    from google.genai import types
    small = OUT / f".watch-{int(time.time())}.mp4"
    OUT.mkdir(parents=True, exist_ok=True)
    subprocess.run([wv.ffmpeg(), "-loglevel", "quiet", "-y", "-i", str(src), "-t", "600", "-vf", "scale=-2:360", "-r", "12",
                    "-c:v", "libx264", "-crf", "32", "-preset", "veryfast", "-c:a", "aac", "-b:a", "64k", str(small)],
                   check=True, timeout=900)
    try:
        from worker import yt_stats                         # the channel's best and worst clips, so picks lean to what works
        prompt = PLAN_PROMPT.format(game=cfg["game"], duration=info["duration"], min_s=cfg["min_seconds"], max_s=cfg["max_seconds"],
                                    winners=yt_stats.prompt_line(("clip",), "clips"))
        c = gemini.client(timeout_ms=300000)
        for model in ("gemini-3.5-flash", "gemini-3.5-flash-lite"):
            try:
                r = c.models.generate_content(model=model, contents=[types.Part.from_bytes(data=small.read_bytes(),
                                              mime_type="video/mp4"), prompt],
                                              config=types.GenerateContentConfig(response_mime_type="application/json"))
                got = wv._json_from(r.text)
                if isinstance(got, dict):
                    return got
            except Exception as exc:
                log(f"clips: {model} couldn't watch the clip ({str(exc)[:80]})")
        return None
    finally:
        small.unlink(missing_ok=True)


def clean_plan(raw: dict, duration: float, cfg: dict) -> dict:
    """Gemini's answer made safe to cut with: a window inside the clip and of the right length, tidy text."""
    if not raw.get("ok"):
        raise Skip(str(raw.get("why") or "nothing worth posting in it")[:160])
    lo, hi = float(cfg["min_seconds"]), float(cfg["max_seconds"])
    start = max(0.0, min(wv._num(raw.get("start")), max(0.0, duration - 3)))
    end = wv._num(raw.get("end"), duration)
    end = duration if end <= start else min(end, duration)
    if end - start > hi:
        end = start + hi
    if end - start < lo:                                    # too short: grow it, later first, then earlier
        end = min(duration, start + lo)
        start = max(0.0, end - lo)
    if end - start < 6:
        raise Skip("the clip is too short to post")
    title = re.sub(r"\s+", " ", re.sub(r"#\w+|[#\U0001F000-\U0001FFFF☀-➿]", "", str(raw.get("title") or ""))).strip()
    if not title:
        raise Skip("no title for it")
    words = {w.lower() for h in raw.get("highlight") or [] for w in re.findall(r"[\w']+", str(h))}
    tags, seen = [], set()
    for t in list(raw.get("hashtags") or []) + str(cfg["hashtags"]).split(","):
        t = re.sub(r"[^a-z0-9]", "", str(t).lower())
        if t and t not in seen:
            seen.add(t)
            tags.append(t)
    return {"start": round(start, 2), "end": round(end, 2), "title": title[:80], "highlight": sorted(words)[:6],
            "hook": re.sub(r"\s+", " ", str(raw.get("hook") or "")).strip()[:200],
            "caption": re.sub(r"\s+", " ", str(raw.get("caption") or title)).strip()[:300], "hashtags": tags[:4]}


def caption_for(plan: dict, credit: str, site: str = "twitch") -> str:
    by = f" (clip: {credit} on {SITES[site][1]})" if credit else ""
    return f"{plan['caption']}{by} " + " ".join("#" + t for t in plan["hashtags"])


def youtube_description(caption: str, cfg: dict) -> str:
    """The Short's description: the caption, then the ask to subscribe (links in Shorts descriptions don't click)."""
    return f"{caption}\n\nSubscribe for new {cfg.get('game') or 'GTA 6'} clips every day."


# ── 2. the vertical video ────────────────────────────────────────────────────
TITLE_FONT = ("/System/Library/Fonts/Supplemental/Impact.ttf", 0)
SMALL_FONT = ("/System/Library/Fonts/Avenir Next Condensed.ttc", 8)
YELLOW, WHITE = (255, 222, 33, 255), (255, 255, 255, 255)


def _font(spec, size: int):
    from PIL import ImageFont
    try:
        return ImageFont.truetype(spec[0], size, index=spec[1])
    except OSError:
        return ImageFont.truetype("/System/Library/Fonts/Supplemental/Arial Black.ttf", size)


def wrap_title(words: list[str], width_of: Callable[[str], float], max_w: float) -> list[list[str]]:
    lines, cur = [], []
    for w in words:
        if cur and width_of(" ".join(cur + [w])) > max_w:
            lines.append(cur)
            cur = []
        cur.append(w)
    return lines + ([cur] if cur else [])


def overlay(plan: dict, credit: str, out: Path, tall: bool = False, site: str = "twitch") -> Path:
    """The see-through layer over the whole frame: the hook title above the picture (key words yellow) and the
    streamer's credit under it. `tall` = the clip already fills the frame, so the title sits on the footage."""
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    words = plan["title"].upper().split()
    top, bottom = (215, PICTURE_Y - 20) if not tall else (230, 620)        # clear of TikTok's top bar; ends above the picture
    size = 132
    while True:                                                  # the biggest size that fits the space
        f = _font(TITLE_FONT, size)
        lines = wrap_title(words, lambda s: d.textlength(s, font=f), W - 120)
        line_h = int(size * 1.12)
        if (len(lines) * line_h <= bottom - top and all(d.textlength(" ".join(l), font=f) <= W - 120 for l in lines)) or size <= 56:
            break
        size -= 6
    y = bottom - len(lines) * line_h if not tall else top        # hug the picture; on a tall clip start at the top
    space = d.textlength(" ", font=f)
    for line in lines:
        x = (W - d.textlength(" ".join(line), font=f)) / 2
        for w in line:
            hot = re.sub(r"[^\w']", "", w).lower() in plan["highlight"]
            d.text((x, y), w, font=f, fill=YELLOW if hot else WHITE, stroke_width=max(6, size // 12), stroke_fill=(0, 0, 0, 255))
            x += d.textlength(w, font=f) + space
        y += line_h
    if credit:
        f2 = _font(SMALL_FONT, 44)
        text = "clip: " + SITES[site][0].format(credit)
        tw = d.textlength(text, font=f2)
        cy = PICTURE_Y + PICTURE_H + 26 if not tall else 1440
        d.rounded_rectangle(((W - tw) / 2 - 26, cy, (W + tw) / 2 + 26, cy + 70), radius=35, fill=(0, 0, 0, 170))
        d.text(((W - tw) / 2, cy + 8), text, font=f2, fill=WHITE)
    img.save(out)
    return out


CARD_Y = 1010                           # the card's middle: the seam between webcam and game, clear of title and captions
RED = (255, 0, 0, 255)


def subscribe_card(game: str, out: Path) -> Path:
    """The end card, a see-through full frame: "NEW <GAME> CLIPS EVERY DAY" over a red SUBSCRIBE button."""
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    f1, f2 = _font(TITLE_FONT, 66), _font(TITLE_FONT, 104)
    top = f"NEW {game.upper()} CLIPS EVERY DAY"
    d.text(((W - d.textlength(top, font=f1)) / 2, CARD_Y - 150), top, font=f1, fill=WHITE, stroke_width=7, stroke_fill=(0, 0, 0, 255))
    bw = d.textlength("SUBSCRIBE", font=f2) + 140
    box = ((W - bw) / 2, CARD_Y - 50, (W + bw) / 2, CARD_Y + 100)
    d.rounded_rectangle((box[0] - 6, box[1] - 6, box[2] + 6, box[3] + 6), radius=81, fill=(0, 0, 0, 200))   # a dark edge for bright game
    d.rounded_rectangle(box, radius=75, fill=RED)
    d.text(((W - d.textlength("SUBSCRIBE", font=f2)) / 2, CARD_Y - 40), "SUBSCRIBE", font=f2, fill=WHITE)
    img.save(out)
    return out


def find_facecam(src: Path, start: float, end: float, info: dict) -> Optional[tuple[int, int, int, int]]:
    """Where to cut the streamer's webcam from (x, y, w, h in the clip's pixels), or None when there's no webcam.
    Looked for in a child process (worker/facecam.py): OpenCV and the captions' PyAV both carry macOS's camera
    classes, and the long-running worker shouldn't load the two together."""
    done = subprocess.run([sys.executable, "-m", "worker.facecam", str(src), f"{start:.2f}", f"{end:.2f}", str(info["w"]),
                           str(info["h"]), wv.ffmpeg(), str(W / CAM_H)], capture_output=True, text=True, timeout=300,
                          cwd=str(Path(__file__).resolve().parents[1]))
    if done.returncode:
        raise RuntimeError(done.stderr.strip()[-200:] or "facecam finder failed")
    got = json.loads(done.stdout.strip().splitlines()[-1])
    return tuple(got) if got else None


def hook_voice(text: str, out: Path, log: Callable = print) -> Optional[Path]:
    """The narrator's one line, or None when the voice isn't free right now (the clip goes out without it)."""
    v = wv.settings()
    for model in [v["tts_model"]] + [m for m in wv.TTS_MODELS if m != v["tts_model"]]:
        if model == "none":
            continue
        try:
            out.write_bytes(wv.gemini_tts(text, model, v["voice"]))
            wv._tempo(out, float(v.get("voice_speed") or 1))
            return out
        except Exception as exc:
            log(f"clips: {model} voice failed ({str(exc)[:80]})")
    return None


# ── spoken-word captions ─────────────────────────────────────────────────────
WHISPER = "small.en"                    # ~460 MB, downloaded once; about 5 s of work for a 30 s clip
CAPTION_Y = {False: PICTURE_Y + PICTURE_H - 96, True: 1290}     # the caption's centre: low on the picture


def hear_words(src: Path, start: float, end: float) -> list[tuple]:
    """Every word spoken in that stretch as (from, to, word, sureness), timed from the stretch's start."""
    import numpy as np
    from faster_whisper import WhisperModel
    raw = subprocess.run([wv.ffmpeg(), "-loglevel", "error", "-ss", f"{start:.2f}", "-t", f"{end - start:.2f}", "-i", str(src),
                          "-vn", "-ac", "1", "-ar", "16000", "-f", "f32le", "-"], capture_output=True, timeout=300).stdout
    if len(raw) < 16000 * 4:
        return []
    model = WhisperModel(WHISPER, device="cpu", compute_type="int8")
    segs, _ = model.transcribe(np.frombuffer(raw, dtype=np.float32), word_timestamps=True, vad_filter=True,
                               condition_on_previous_text=False)
    return [(float(w.start), float(w.end), w.word.strip(), float(w.probability)) for s in segs for w in s.words or []]


def caption_chunks(words: list[tuple], length: float, skip_before: float = 0, sure: float = .35) -> list[tuple]:
    """Words grouped into (from, to, TEXT) captions of up to three words. [] when Whisper mostly guessed (another
    language, music, game noise): wrong captions are worse than none."""
    said = [w for w in words if w[2] and re.search(r"\w", w[2])]
    good = [w for w in said if w[3] >= sure]
    if len(good) < 4 or len(good) < .7 * len(said):
        return []
    chunks, cur = [], []
    for w in said:                                          # the clip passed: keep every word, short unsure ones too
        if w[0] < skip_before or w[0] >= length:            # the narrator is talking / past the end
            continue
        if cur and (len(cur) >= 3 or len(" ".join(c[2] for c in cur + [w])) > 16 or w[0] - cur[-1][1] > .5
                    or re.search(r"[.!?]$", cur[-1][2])):
            chunks.append(cur)
            cur = []
        cur.append(w)
    if cur:
        chunks.append(cur)
    out = []
    for i, c in enumerate(chunks):
        a = c[0][0]
        nxt = chunks[i + 1][0][0] if i + 1 < len(chunks) else length
        b = min(nxt, max(c[-1][1] + .35, a + .3), length)
        if b - a >= .12:
            out.append((round(a, 2), round(b, 2), re.sub(r"[.,;:]+$", "", " ".join(x[2] for x in c)).upper()))
    return out


def _ass_time(t: float) -> str:
    cs = max(0, round(t * 100))
    return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


def write_ass(chunks: list[tuple], out: Path, tall: bool = False) -> Path:
    """The captions as a subtitle file ffmpeg burns in: big yellow Impact with a black edge, each one popping in."""
    head = ("[Script Info]\nScriptType: v4.00+\nPlayResX: 1080\nPlayResY: 1920\nWrapStyle: 2\n\n[V4+ Styles]\n"
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, "
            "Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, "
            "MarginV, Encoding\n"
            "Style: Cap,Impact,84,&H0021DEFF,&H0021DEFF,&H00000000,&H96000000,0,0,0,0,100,100,1,0,1,7,3,5,40,40,40,1\n\n"
            "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n")
    y = CAPTION_Y[bool(tall)]
    lines = [f"Dialogue: 0,{_ass_time(a)},{_ass_time(b)},Cap,,0,0,0,,{{\\pos(540,{y})\\fscx82\\fscy82\\t(0,70,\\fscx100\\fscy100)}}"
             + re.sub(r"[{}\\\n]", "", text) for a, b, text in chunks]
    out.write_text(head + "\n".join(lines) + "\n")
    return out


def wav_seconds(path: Path) -> float:
    import wave
    with wave.open(str(path), "rb") as w:
        return w.getnframes() / float(w.getframerate())


def edit_command(src: Path, layer: Path, out: Path, plan: dict, info: dict, voice: Optional[Path] = None,
                 voice_s: float = 0, subs: Optional[Path] = None, cam: Optional[tuple] = None,
                 card: Optional[Path] = None, card_s: float = 0) -> list[str]:
    """The ffmpeg call: blurred backdrop + the picture (or the webcam over the game, with `cam`) + the title layer
    (+ the subscribe `card`, fading in `card_s` seconds before the end); the clip's sound, ducked under the hook."""
    length = plan["end"] - plan["start"]
    tall = info["h"] > info["w"]
    cmd = [wv.ffmpeg(), "-loglevel", "error", "-y", "-ss", f"{plan['start']:.2f}", "-t", f"{length:.2f}", "-i", str(src),
           "-loop", "1", "-i", str(layer)]
    if voice:
        cmd += ["-i", str(voice)]
    if not info["audio"]:
        cmd += ["-f", "lavfi", "-t", f"{length:.2f}", "-i", "anullsrc=r=48000:cl=stereo"]
    card_in = 2 + bool(voice) + (not info["audio"])
    if card:
        cmd += ["-loop", "1", "-i", str(card)]
    cover = f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H}"
    if tall:
        video = f"[0:v]fps=30,{cover},setsar=1[v0]"
    elif cam:
        cx, cy, cw, ch = cam
        video = (f"[0:v]fps=30,split=3[a][b][c];"
                 f"[a]scale=270:480:force_original_aspect_ratio=increase,crop=270:480,boxblur=6:2,scale={W}:{H},"
                 f"eq=brightness=-0.16:saturation=1.15[bg];"
                 f"[b]crop={cw}:{ch}:{cx}:{cy},scale={W}:{CAM_H},setsar=1[cam];"
                 f"[c]scale={W}:{GAME_H}:force_original_aspect_ratio=increase,crop={W}:{GAME_H},setsar=1[game];"
                 f"[bg][cam]overlay=0:{PICTURE_Y}[t];[t][game]overlay=0:{GAME_Y},setsar=1[v0]")
    else:
        video = (f"[0:v]fps=30,split[a][b];"
                 f"[a]scale=270:480:force_original_aspect_ratio=increase,crop=270:480,boxblur=6:2,scale={W}:{H},"
                 f"eq=brightness=-0.16:saturation=1.15[bg];"
                 f"[b]scale=-2:{PICTURE_H},crop='min(iw,{W})':{PICTURE_H}[fg];"
                 f"[bg][fg]overlay=(W-w)/2:{PICTURE_Y},setsar=1[v0]")
    burn = f",subtitles=f={subs}:fontsdir=/System/Library/Fonts/Supplemental" if subs else ""
    if card:
        at = max(0.0, length - card_s)
        video += (f";[v0][1:v]overlay=0:0:shortest=1{burn}[v1];[{card_in}:v]format=rgba,fade=t=in:st={at:.2f}:d=0.25:alpha=1[cd];"
                  f"[v1][cd]overlay=0:0:shortest=1:enable='gte(t,{at:.2f})',format=yuv420p[v]")
    else:
        video += f";[v0][1:v]overlay=0:0:shortest=1{burn},format=yuv420p[v]"
    game = "[0:a]" if info["audio"] else f"[{3 if voice else 2}:a]"
    if voice:
        audio = (f"{game}aresample=48000,loudnorm=I=-16:TP=-2,volume=0.22:enable='lt(t,{voice_s + .35:.2f})'[g];"
                 f"[2:a]aresample=48000,adelay=150:all=1,volume=1.6[n];[g][n]amix=inputs=2:duration=first:normalize=0,"
                 f"alimiter=limit=0.8[au]")
    else:
        audio = f"{game}aresample=48000,loudnorm=I=-16:TP=-2[au]"
    return cmd + ["-filter_complex", video + ";" + audio, "-map", "[v]", "-map", "[au]", "-t", f"{length:.2f}",
                  "-c:v", "libx264", "-preset", "medium", "-crf", "19", "-c:a", "aac", "-b:a", "192k",
                  "-movflags", "+faststart", str(out)]


def make(src: Path, cfg: Optional[dict] = None, log: Callable = print, plan_with: Callable = gemini_plan) -> dict:
    """One clip, from the file to the finished vertical video. Raises Skip or Busy."""
    cfg = cfg or settings()
    info = probe(src)
    raw = plan_with(src, info, cfg, log)
    if raw is None:
        raise Busy("Gemini couldn't watch the clip")
    plan = clean_plan(raw, info["duration"], cfg)
    credit, site = source_for(src)
    OUT.mkdir(parents=True, exist_ok=True)
    slug = re.sub(r"[^a-z0-9]+", "-", plan["title"].lower()).strip("-")[:50]
    out = OUT / f"{datetime.now():%Y%m%d-%H%M%S}-{slug}.mp4"
    layer, voice_file, card_file = out.with_suffix(".png"), out.with_suffix(".wav"), out.with_suffix(".card.png")
    import tempfile
    subs_file = Path(tempfile.gettempdir()) / f"jarvis-clip-{int(time.time() * 1000)}.ass"   # a path ffmpeg's filter needn't escape
    try:
        overlay(plan, credit, layer, tall=info["h"] > info["w"], site=site)
        voice = hook_voice(plan["hook"], voice_file, log) if cfg["voice_hook"] and plan["hook"] else None
        voice_s = wav_seconds(voice) if voice else 0
        if voice and voice_s > (plan["end"] - plan["start"]) * .6:   # a line that long would talk over the moment
            voice = None
        subs, length = None, plan["end"] - plan["start"]
        cam = None
        if cfg.get("facecam") and info["w"] > info["h"]:
            try:
                cam = find_facecam(src, plan["start"], plan["end"], info)
            except Exception as exc:
                log(f"clips: couldn't look for the webcam ({str(exc)[:90]})")
        if cfg.get("captions"):
            try:
                chunks = caption_chunks(hear_words(src, plan["start"], plan["end"]), length, skip_before=voice_s + .3 if voice else 0)
                subs = write_ass(chunks, subs_file, tall=info["h"] > info["w"]) if chunks else None
            except Exception as exc:
                log(f"clips: no captions this time ({str(exc)[:90]})")
        card_s = float(cfg.get("subscribe_card") or 0)
        card = subscribe_card(cfg.get("game") or "GTA 6", card_file) if card_s and length >= card_s + 8 else None
        done = subprocess.run(edit_command(src, layer, out, plan, info, voice, voice_s, subs, cam, card, card_s), capture_output=True,
                              text=True, timeout=1800)
        if done.returncode or not out.exists():
            raise Skip(f"ffmpeg couldn't cut it ({done.stderr.strip()[-200:]})")
    finally:
        layer.unlink(missing_ok=True)
        voice_file.unlink(missing_ok=True)
        card_file.unlink(missing_ok=True)
        subs_file.unlink(missing_ok=True)
    log(f"clips: cut \"{plan['title']}\" ({plan['end'] - plan['start']:.0f}s from {src.name}"
        f"{', streamer on top' if cam else ', no webcam found'})")
    return {"path": str(out), "title": plan["title"], "caption": caption_for(plan, credit, site), "credit": credit, "site": site,
            "src": str(src), "key": fingerprint(src), "voiced": bool(voice), "captioned": bool(subs), "facecam": bool(cam), "made": time.time()}


def streamer_scores() -> dict:
    """{streamer: how their clips do on our channel} (worker/yt_stats.py); {} when there's nothing to go on."""
    try:
        from worker import yt_stats
        return yt_stats.streamer_scores()
    except Exception:
        return {}


def ranked(files: list[Path], scores: Optional[dict] = None, hold_best: bool = False) -> list[Path]:
    """The waiting clips in the order to try them. Moments from live streams first (they date fastest), then the
    streamers whose clips have done best on our channel (user, 12-07: new videos follow what does well), then
    oldest first as before. hold_best = the day's best time is still to come: the top clip is kept for it and is
    only tried now if every other clip fails."""
    scores = scores or {}
    out = sorted(files, key=lambda f: (" live-" not in f.name, -float(scores.get(source_for(f)[0].lower(), 0.0))))
    return out[1:] + out[:1] if hold_best and len(out) > 1 else out


def holding_best(cfg: dict, done: list, due: list, now: datetime) -> bool:
    """Is the day's best time still ahead (not posted, not the one being posted now)?"""
    best = str(cfg.get("best_time") or "").strip()
    if not best or best in done or best in due or best not in [t.strip() for t in str(cfg["times"]).split(",")]:
        return False
    try:
        h, m = (int(x) for x in best.split(":"))
    except ValueError:
        return False
    return now < now.replace(hour=h, minute=m, second=0, microsecond=0)


def spaced_ok(cfg: dict, st: dict, now: datetime) -> bool:
    """Long enough since the last post (catching up after a gap mustn't put clips out back to back)."""
    return now.timestamp() - float(st.get("last_post") or 0) >= float(cfg.get("min_gap_min") or 0) * 60


def live_ok(cfg: dict, st: dict, now: datetime) -> bool:
    """May a live moment be posted right now, outside the set times? Not too soon after the last, not too many a day,
    and never while the day's clips are scheduled ahead (the moment goes in the next batch, first in line)."""
    sent = (st.get("live_posts") or {}).get(now.date().isoformat(), [])
    return (bool(cfg.get("live_now")) and not cfg.get("schedule_ahead") and len(sent) < int(cfg["live_max_day"])
            and (not sent or now.timestamp() - max(sent) >= float(cfg["live_gap_min"]) * 60))


# ── 3. the daily slots ───────────────────────────────────────────────────────
class ClipService:
    PASS_SECONDS = 60
    BUSY_WAIT_MIN = 10

    def __init__(self, log: Callable[[str], None] = print, notify: Optional[Callable[[str, str], None]] = None):
        self.log, self.notify = log, notify or (lambda kind, text: None)
        self._stop = threading.Event()
        self._busy = threading.Lock()
        self._poster = wv.ViralService(log, notify)        # the daily videos' own posting, texting and retries
        from worker.clip_scout import Scout
        self.scout = Scout(log)

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True, name="game-clips").start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.wait(self.PASS_SECONDS):
            try:
                self.run_once()
            except Exception as exc:
                self.log(f"clips: pass failed: {exc!r}")
            try:                                            # the scheduled uploads' next step (the tips' too)
                from worker import yt_schedule
                yt_schedule.publish_held(self.log, STATE.with_name(yt_schedule.HELD_NAME))
            except Exception as exc:
                self.log(f"clips: the scheduled uploads' pass failed: {exc!r}")

    def run_once(self, now: Optional[datetime] = None) -> str:
        cfg = settings()
        st = wv.load_state(STATE)
        if not cfg["enabled"] or time.time() < st.get("busy_until", 0) or not self._busy.acquire(blocking=False):
            return ""
        try:
            self._scout(st)
            st = wv.load_state(STATE)
            now = now or datetime.now()
            today = now.date().isoformat()
            pending = st.get("pending")
            if pending:                                     # a made clip whose upload failed: its next try comes first
                if not Path(pending["rec"]["path"]).exists():
                    st.pop("pending")
                    wv.save_state(st, STATE)
                elif now.timestamp() < float(pending.get("next") or 0):
                    return ""
                else:
                    return self._send(pending["rec"], cfg, now, pending.get("day"), pending.get("slot"),
                                      bool(pending.get("live")), int(pending.get("tries") or 0), pending.get("at"))
            done = st["slots"].get(today, [])
            due = wv.due_slots(cfg["times"], done, now, late_ok_h=float(cfg.get("catch_up_h") or 2))
            plan = None                                     # the morning batch: a later time, made now and scheduled
            if not due and cfg.get("schedule_ahead") and now.timestamp() >= float(st.get("plan_after") or 0):
                from worker import yt_schedule
                plan = yt_schedule.plan_slot(cfg["times"], done, now, cfg.get("batch_time"), first=cfg.get("best_time"))
            if not plan and not spaced_ok(cfg, st, now):
                return ""
            waiting = []
            for f in inbox():                               # a GTA moment is old news after two days: set it aside
                if time.time() - f.stat().st_mtime > float(cfg.get("stale_h") or 48) * 3600:
                    self._set_aside(f, "too old to post")
                else:
                    waiting.append(f)
            waiting = ranked(waiting, streamer_scores(), holding_best(cfg, done, due + ([plan] if plan else []), now))
            if not due and not plan:
                waiting = [f for f in waiting if " live-" in f.name] if live_ok(cfg, st, now) else []
                if not waiting:
                    return ""
            seen = {v.get("key") for v in st["videos"]}
            src = None
            for f in waiting:
                if fingerprint(f) in seen:                  # the same clip dropped in again
                    self._set_aside(f, "already posted")
                    continue
                src = f
                break
            if src is None:
                return "empty"                              # the slot stays open in case clips arrive in time
            try:
                rec = make(src, cfg, self.log)
            except Busy as exc:
                st = wv.load_state(STATE)
                st["busy_until"] = time.time() + self.BUSY_WAIT_MIN * 60
                wv.save_state(st, STATE)
                self.log(f"clips: {exc}; trying again in {self.BUSY_WAIT_MIN} minutes")
                return "waiting"
            except Skip as exc:
                self._set_aside(src, str(exc))
                return "skipped"                            # the slot stays open: the next pass takes the next clip
            st = wv.load_state(STATE)
            st["videos"] = (st["videos"] + [rec])[-300:]
            wv.save_state(st, STATE)
            # one clip fills one time (several due after a gap are made up one by one, min_gap_min apart); a live
            # moment posted between the times fills none
            if plan:
                from worker import yt_schedule
                return self._send(rec, cfg, now, today, plan, False, 0, yt_schedule.slot_time(now, plan).timestamp())
            return self._send(rec, cfg, now, today, due[0] if due else None, not due and " live-" in src.name, 0)
        finally:
            self._busy.release()

    def _send(self, rec: dict, cfg: dict, now: datetime, day: Optional[str], slot: Optional[str], live: bool,
              tries: int, at: Optional[float] = None) -> str:
        """Upload a made clip. A failed upload keeps the video and its time open and is tried again in retry_min
        minutes (upload_tries in all); only then is the clip given up and its time counted as used.
        at = the morning batch's clip: uploaded private and scheduled for that time; if it can't be uploaded at all
        its time stays open (another clip is tried an hour later, or it's posted at its time the old way)."""
        last = tries + 1 >= int(cfg.get("upload_tries") or 1)
        out = self.deliver(rec, cfg, last_try=last, publish_at=datetime.fromtimestamp(at) if at else None)
        st = wv.load_state(STATE)
        if out == "retry":
            st["pending"] = {"rec": rec, "tries": tries + 1, "day": day, "slot": slot, "live": live, "at": at,
                             "next": now.timestamp() + float(cfg.get("retry_min") or 10) * 60}
            self.log(f"clips: upload try {tries + 1} of {cfg.get('upload_tries')} failed; trying again in "
                     f"{cfg.get('retry_min')} minutes")
        elif at and out != "posted":
            st.pop("pending", None)
            st["plan_after"] = now.timestamp() + 3600         # the times themselves still post the old way meanwhile
            self.log(f"clips: the {slot} clip couldn't be scheduled ({out}); the time stays open, the batch goes on in an hour")
        elif at:
            st.pop("pending", None)
            days = dict(st.get("slots") or {})
            days[day] = (days.get(day) or []) + [slot]
            st["slots"] = {max(days): days[max(days)]}
        else:
            st.pop("pending", None)
            for key, item, on in (("slots", slot, bool(slot)), ("live_posts", now.timestamp(), live)):
                if on and day:                              # only the newest day is kept (a retry may end after midnight)
                    days = dict(st.get(key) or {})
                    days[day] = (days.get(day) or []) + [item]
                    st[key] = {max(days): days[max(days)]}
            st["last_post"] = now.timestamp()
        wv.save_state(st, STATE)
        return out

    def _scout(self, st: dict) -> None:
        """Top the inbox up from Twitch and YouTube when it's time (worker/clip_scout.py)."""
        from worker import clip_scout
        try:
            scfg = clip_scout.settings()
            if self.scout.live_due(scfg, st, time.time()):
                self.scout.live(scfg)
                st = wv.load_state(STATE)
            if self.scout.due(scfg, st, time.time()):
                self.scout.run(scfg)
        except Exception as exc:
            self.log(f"clips: the scout's pass failed: {exc!r}")

    def _set_aside(self, src: Path, why: str) -> None:
        SKIPPED.mkdir(parents=True, exist_ok=True)
        try:
            shutil.move(str(src), str(SKIPPED / src.name))
            for ext in NOTES:
                note = src.with_suffix(ext)
                if note.exists():
                    shutil.move(str(note), str(SKIPPED / note.name))
        except OSError as exc:
            self.log(f"clips: couldn't move {src.name} aside: {exc}")
        self.log(f"clips: skipped {src.name}: {why}")

    def deliver(self, rec: dict, cfg: dict, last_try: bool = True, publish_at: Optional[datetime] = None) -> str:
        """Post a made clip everywhere it goes. "retry" (nothing texted, nothing moved) when only YouTube is on, its
        upload failed and this wasn't the last try. publish_at = YouTube only, uploaded private and scheduled for
        that time (worker/yt_schedule.py); no text then, the morning note lists the day's videos."""
        pcfg = post_settings(cfg)
        tt = self._poster._deliver_tiktok(rec, pcfg) if cfg.get("tiktok", True) else "off"
        ig = self._poster.post_instagram(rec, pcfg) if pcfg["post"] and pcfg.get("instagram") else "off"
        yt = "off"
        if pcfg["post"] and cfg.get("youtube"):                 # a Short on the GTA channel; a miss there never blocks the rest
            try:
                from worker import guides
                tags = [t.lstrip("#") for t in re.findall(r"#\w+", rec["caption"])]
                link = guides.youtube_upload(dict(rec, title=rec["title"][:95], tags=tags,
                                                  description=youtube_description(rec["caption"], cfg)), guides.settings(), self.log,
                                             publish_at=publish_at)
                rec["youtube"] = link
                yt = "posted"
                if publish_at:
                    from worker import yt_schedule
                    rec["at"] = publish_at.timestamp()          # when it goes public: the checker and yt_stats go by it
                    yt_schedule.hold(link, rec["title"], "clip", rec["at"], STATE.with_name(yt_schedule.HELD_NAME))
                    self.log(f"clips: YouTube Short up as private, to go public at {publish_at:%I:%M %p}: {link}")
                else:
                    self.log(f"clips: YouTube Short: {link}")
            except Exception as exc:
                yt = "failed"
                rec.setdefault("_why", {})["youtube"] = str(exc)[:110]
                self.log(f"clips: the YouTube Short failed: {exc}")
                if exc.__class__.__name__ == "StillChecking":   # it IS on the channel (private): another try would double it
                    last_try = True
        if yt == "failed" and not last_try and tt == "off" and ig == "off":
            return "retry"
        self._mark(rec, posted=tt == "posted", ig_posted=ig == "posted", youtube=rec.get("youtube", ""),
                   **({"at": rec["at"]} if rec.get("at") else {}))
        if publish_at and yt == "posted":
            pass                                                # scheduled: the morning note covers it
        elif pcfg["post"] and not cfg.get("tiktok", True):      # YouTube (and Instagram if it's on): its own short text
            try:
                from core import phone_alerts
                why = rec.get("_why", {})
                lines = [f"YouTube: ✅ {rec.get('youtube')}" if yt == "posted" else f"YouTube: ❌ {why.get('youtube', yt)}"]
                if ig != "off":
                    lines.append("Instagram: ✅" if ig == "posted" else f"Instagram: ❌ {why.get('instagram', ig)}")
                phone_alerts.send_text(f"🎮 GTA clip: \"{rec['title']}\"\n" + "\n".join(lines))
            except Exception as exc:
                self.log(f"clips: couldn't text the post note: {exc}")
        else:
            self._poster._text_result(rec, pcfg, tt, ig)
        if tt in ("posted", "off") and ig in ("posted", "off") and yt in ("posted", "off") and "posted" in (tt, ig, yt):      # up everywhere: free the space, clip and source both
            Path(rec["path"]).unlink(missing_ok=True)
            src = Path(rec["src"])
            if src.parent == INBOX:
                src.unlink(missing_ok=True)
                for ext in NOTES:
                    src.with_suffix(ext).unlink(missing_ok=True)
        elif Path(rec["src"]).parent == INBOX:              # made (and texted) but not up: never cut it a second time
            self._set_aside(Path(rec["src"]), "made but not posted everywhere")
        return tt if tt != "off" else yt

    def _mark(self, rec: dict, **fields) -> None:
        st = wv.load_state(STATE)
        for v in st["videos"]:
            if v.get("path") == rec["path"]:
                v.update(fields)
        wv.save_state(st, STATE)


def main(argv: list[str]) -> int:
    cmd = argv[0] if argv else "status"
    if cmd == "make" and len(argv) >= 2:
        cfg = settings()
        rec = make(Path(argv[1]).expanduser(), cfg)
        print(json.dumps(rec, indent=1))
        if cfg["post"] and "--no-post" not in argv:
            st = wv.load_state(STATE)
            st["videos"].append(rec)
            wv.save_state(st, STATE)
            print(ClipService().deliver(rec, cfg))
        return 0
    INBOX.mkdir(parents=True, exist_ok=True)
    print(f"inbox ({INBOX}): {len(inbox(settle_s=0))} clip(s) waiting")
    for v in wv.load_state(STATE)["videos"][-10:]:
        print(datetime.fromtimestamp(v["made"]).strftime("%m-%d %H:%M"),
              "TikTok" if v.get("posted") else "-", "Instagram" if v.get("ig_posted") else "-", v["title"])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
