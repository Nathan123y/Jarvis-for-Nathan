"""Clip scout: finds the best moments of the game (GTA 6 at launch) on Twitch and YouTube and drops them into the
clip bot's inbox (worker/clips.py), which cuts and posts them.

  Twitch   For each streamer on the list, the clips their own viewers made in the last day, most-watched first.
           A clip is taken only when Twitch files it under the game, so nothing is fetched before launch day.
  YouTube  New videos from the channels on the list, plus this week's most-watched videos about the game. The best
           moments are the peaks of YouTube's own "most replayed" graph; a minute around each peak is downloaded.
           A video too new to have that graph is watched by Gemini through its link (up to 40 minutes long),
           which names the best moments; longer ones are looked at again on later passes.

  Live     From launch day, every few minutes: a listed streamer who is live in the game is listened to and the loud
           moments (screams, laughing) are cut while the stream is still running. Twitch through the stream's own
           running recording; Kick and YouTube by recording the stream as it goes (the newest minutes only).
           These "live-" clips are posted first, and straight away (worker/clips.py, live_now).

Each download gets a "<clip>.json" beside it with who to credit and where it came from. Nothing is fetched twice,
and the scout stops once enough clips are waiting.

    python3 -m worker.clip_scout run [--game "Grand Theft Auto V"]    one pass now (the --game is for testing)
"""
from __future__ import annotations

import atexit
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Callable, Optional

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from worker import clips
from worker import viral as wv

NS = "clip_scout"
DEFAULTS = {"enabled": True,
            "start_date": "2026-11-19",      # launch day: before it, "GTA 6 gameplay" online is fakes and mods
            # ...so until then only the listed streamers' own videos about the game are clipped (their reactions
            # to the trailers and the Extended Look, like the user's reference, Fanum's "REACTING TO GTA 6..")
            "prelaunch": True,
            "prelaunch_skip": "leak,rumor,news,compilation,meme,gta 5,gta v ,better than",
            # ...and the title must say it's about the official footage ("GTA 6" alone also matched a Warzone video)
            "prelaunch_need": "react,trailer,extended look,gameplay,release date,first look",
            "every_min": 30,
            "stock": 12,                     # stop fetching once this many clips wait in the inbox
            # LIVE: every few minutes each listed Twitch streamer who is live in the game is listened to through the
            # stream's own running recording; the loudest moments (screams, laughing) are cut out while still live
            "live": True,
            "live_every_min": 3,
            "live_listen_min": 12,           # how much of the newest stream is listened to per look
            "live_per_look": 2,              # moments taken from one streamer per look
            # Kick and YouTube keep no recording to rewind while live, so a streamer live in the game there is recorded
            # as they go (only the newest minutes are kept on disk) and that recording is listened to the same way
            "live_taps": 4,                  # how many such streams are recorded at once
            "kick": "xqc,adinross,n3on,sweatergxd,konvy,jackdoherty,lospollostv,amouranth,trainwreckstv,iceposeidon",
            "kick_min_views": 100,
            # Twitch files clips under the game's exact name; YouTube titles are matched on any of these
            "game_names": "Grand Theft Auto VI,Grand Theft Auto 6,GTA VI,GTA 6,GTA6",
            # the user's own picks first (11-14: xQc, Kai Cenat, IShowSpeed, MoistCr1TiKaL, Jynxzi): the lists are
            # worked in order, so they are watched and clipped before anyone else
            "twitch": ("xqc,kaicenat,moistcr1tikal,jynxzi,caseoh_,summit1g,lirik,shroud,zackrawrr,nmplol,sodapoppin,hasanabi,"
                       "plaqueboymax,agent00,fanum,stableronaldo,lacy,sketch,tarik,forsen,"
                       "timthetatman,nickmercs,cloakzy,ludwig,pokimane"),
            # streamers' YouTube channels (their stream uploads); each handle checked to exist on 11-14
            "youtube": ("@xQcOW,@KaiCenatLive,@IShowSpeed,@penguinz0,@jynxzi,@FanumLive,@Agent00,@CaseOh_,@TypicalGamer,@SilkyLive,"
                        "@TimTheTatman,@jacksepticeye,@Markiplier"),
            "youtube_search": "gta 6 gameplay",   # also this week's most-watched videos for this search ("" = off)
            "twitch_min_views": 300,              # a day-old clip with a few hundred views is already a hit
            "youtube_min_views": 50000,
            "per_video": 2,                  # moments taken from one YouTube video
            "watch_max_min": 40,             # Gemini watches a video itself up to this long (free-tier token limits)
            "watches_per_pass": 3,
            "skip_titles": "meme,compilation,trailer,reaction,leak,rumor,news,review,before gta"}
SEEN_KEEP = 4000
BOT_REST_H = 6      # YouTube's "confirm you're not a bot" is a no: it isn't asked again (12-16: six videos in a row in 73 s)


def settings() -> dict:
    try:
        from memory.config_manager import get_plugin_config
        stored = get_plugin_config(NS)
    except Exception:
        stored = {}
    out = dict(DEFAULTS)
    out.update({k: v for k, v in stored.items() if k in DEFAULTS and v is not None})
    return out


def _list(text) -> list[str]:
    return [x.strip() for x in str(text or "").split(",") if x.strip()]


def _norm(text) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


def is_game(text, names: list[str]) -> bool:
    """True when the text (a Twitch category or a video title) names the game, as whole words: "GTA 6" must not
    match "GTA 67" and "GTA V" must not match "GTA VI"."""
    hay = f" {_norm(text)} "
    return any(f" {_norm(n)} " in hay for n in names if _norm(n))


def ffmpeg_dir() -> str:
    """A folder holding the bundled ffmpeg under the plain name "ffmpeg" (yt-dlp only looks for that name)."""
    import tempfile
    d = Path(tempfile.gettempdir()) / "jarvis-ffmpeg"
    link, real = d / "ffmpeg", Path(wv.ffmpeg())
    if not link.exists() or link.resolve() != real.resolve():
        d.mkdir(parents=True, exist_ok=True)
        link.unlink(missing_ok=True)
        link.symlink_to(real)
    return str(d)


def _ydl(**opts):
    import yt_dlp
    from yt_dlp.postprocessor.ffmpeg import FFmpegPostProcessor
    FFmpegPostProcessor._ffmpeg_location.set(ffmpeg_dir())    # the partial-download check reads this, not the option
    return yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "noprogress": True, "socket_timeout": 30,
                             "ffmpeg_location": ffmpeg_dir(), **opts})


def listing(url: str, n: int) -> list[dict]:
    """The entries of a channel / search page, without opening each video."""
    with _ydl(extract_flat=True, playlistend=n) as y:
        return [e for e in ((y.extract_info(url, download=False) or {}).get("entries") or []) if e]


def details(url: str) -> dict:
    with _ydl() as y:
        return y.extract_info(url, download=False) or {}


def download(url: str, dest: Path, span: Optional[tuple] = None, fmt: str = "") -> Path:
    """The video (or just `span` = (start, end) seconds of it) as an mp4 at up to 1080p."""
    import yt_dlp
    opts = {"outtmpl": str(dest.with_suffix(".%(ext)s")), "merge_output_format": "mp4",
            "format": fmt or "bv*[height<=1080][ext=mp4]+ba[ext=m4a]/b[height<=1080][ext=mp4]/b[height<=1080]/b"}
    if span:
        opts["download_ranges"] = yt_dlp.utils.download_range_func(None, [span])
    with _ydl(**opts) as y:
        y.download([url])
    if not dest.exists():
        raise RuntimeError(f"the download left no file at {dest.name}")
    return dest


# ── picking ──────────────────────────────────────────────────────────────────
def twitch_picks(entries: list[dict], seen: set, min_views: int) -> list[dict]:
    """Viewer-made clips worth a look, most-watched first."""
    good = [e for e in entries if e.get("url") and e.get("id") and f"tw:{e['id']}" not in seen
            and (e.get("view_count") or 0) >= min_views and 8 <= (e.get("duration") or 0) <= 90]
    return sorted(good, key=lambda e: -(e.get("view_count") or 0))


def moments(heatmap: list[dict], duration: float, count: int = 2, pad: float = 24, skip_start: float = 75,
            apart: float = 150) -> list[tuple]:
    """The most replayed stretches of a video as (start, end) spans about a minute long, best first. The opening
    is left out (everyone replays an intro) and two moments are never close together."""
    peaks = sorted((h for h in heatmap or [] if h.get("start_time", 0) >= skip_start and h.get("value", 0) >= .25),
                   key=lambda h: -h["value"])
    out = []
    for h in peaks:
        mid = (h["start_time"] + h["end_time"]) / 2
        if any(abs(mid - (a + b) / 2) < apart for a, b in out):
            continue
        start = max(0.0, h["start_time"] - pad)
        end = min(float(duration or h["end_time"] + pad), max(h["end_time"] + pad, start + 45))
        if end - start < 45:                                    # a peak at the very end: reach back instead
            start = max(0.0, end - 45)
        out.append((round(start), round(end)))
        if len(out) >= count:
            break
    return out


WATCH_PROMPT = """Watch this whole video. It should be gameplay of {game}.
Find the {count} moments most likely to go viral as a short vertical clip: a crash, a glitch, a stunt, a chase, a
funny failure, a big reaction. Each moment is 30-60 seconds and starts a few seconds BEFORE it builds.
Answer with JSON only:
{{"is_game": true or false,     // false when the video is not mostly real gameplay of {game} (a trailer, news,
                               // a talk video, a different game, a compilation of other people's clips)
 "moments": [{{"start": seconds, "end": seconds, "what": "one line"}}]}}"""


def clean_moments(raw, duration: float, count: int) -> list[tuple]:
    """Gemini's moments as (start, end) spans inside the video, 20-75 s long, not overlapping."""
    out = []
    if not isinstance(raw, dict) or not raw.get("is_game"):
        return out
    for m in raw.get("moments") or []:
        if not isinstance(m, dict):
            continue
        a, b = wv._num(m.get("start"), -1), wv._num(m.get("end"), -1)
        if a < 0 or b <= a or (duration and a >= duration):
            continue
        b = min(b, a + 75, duration or b)
        if b - a < 20:
            b = min(a + 45, duration or a + 45)
        if b - a >= 15 and not any(a < y and x < b for x, y in out):
            out.append((round(a), round(b)))
    return out[:count]


def gemini_moments(url: str, duration: float, game: str, count: int, log: Callable = print) -> Optional[list]:
    """Gemini watches the YouTube video by its link (nothing is downloaded) and names the best moments.
    [] = not the game / nothing good; None = Gemini couldn't be reached."""
    from core import gemini
    from google.genai import types
    c = gemini.client(timeout_ms=600000)
    for model in ("gemini-3.5-flash", "gemini-3.5-flash-lite"):
        try:
            r = c.models.generate_content(
                model=model, contents=[types.Part(file_data=types.FileData(file_uri=url, mime_type="video/*")),
                                       WATCH_PROMPT.format(game=game, count=count)],
                config=types.GenerateContentConfig(response_mime_type="application/json",
                                                   media_resolution=types.MediaResolution.MEDIA_RESOLUTION_LOW))
            return clean_moments(wv._json_from(r.text), duration, count)
        except Exception as exc:
            log(f"scout: {model} couldn't watch {url[-11:]} ({str(exc)[:80]})")
    return None


def cut_playlist(text: str, base: str, start: float, end: float) -> tuple[str, float]:
    """From a stream recording's segment list (HLS), a finished list of just the segments covering start-end
    seconds, with full addresses. Returns (the list, the second its first segment starts at)."""
    head, body, t, first = [], [], 0.0, None
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.startswith("#EXT-X-MAP"):
            head.append(re.sub(r'URI="([^"]+)"', lambda m: f'URI="{m.group(1) if "://" in m.group(1) else base + m.group(1)}"', line))
        elif line.startswith(("#EXTM3U", "#EXT-X-VERSION", "#EXT-X-TARGETDURATION")):
            head.append(line)
        elif line.startswith("#EXTINF") and i + 1 < len(lines):
            d = float(re.match(r"#EXTINF:([\d.]+)", line).group(1))
            if t + d > start and t < end:
                first = t if first is None else first
                seg = next(x for x in lines[i + 1:] if x and not x.startswith("#"))
                body += [line, seg if "://" in seg else base + seg]
            t += d
    if first is None:
        raise RuntimeError("that stretch isn't in the recording yet")
    return "\n".join(head + body + ["#EXT-X-ENDLIST"]) + "\n", first


def live_span(info: dict, fmt: str, dest: Path, start: float, end: float) -> tuple[Path, float]:
    """start-end seconds of a recording that is still being written (a live stream's), which the normal download
    can't seek in. `fmt` is "audio" or a height like 720. Returns (the file, the second it really starts at)."""
    import subprocess
    import tempfile
    import urllib.request
    formats = [f for f in info.get("formats") or [] if "m3u8" in str(f.get("protocol"))]
    if fmt == "audio":
        pick = [f for f in formats if f.get("vcodec") == "none"] or sorted(formats, key=lambda f: f.get("height") or 0)
    else:
        pick = sorted([f for f in formats if f.get("height") and f["height"] <= int(fmt)], key=lambda f: -f["height"]) \
            or sorted([f for f in formats if f.get("height")], key=lambda f: f["height"])
    if not pick:
        raise RuntimeError("the recording has no stream to read")
    url = pick[0]["url"]
    text = urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=30).read().decode()
    listing_, first = cut_playlist(text, url.rsplit("/", 1)[0] + "/", start, end)
    with tempfile.TemporaryDirectory(prefix="jarvis-hls-") as tmp:
        m3u8 = Path(tmp) / "part.m3u8"
        m3u8.write_text(listing_)
        done = subprocess.run([wv.ffmpeg(), "-loglevel", "error", "-y", "-protocol_whitelist", "file,https,tls,tcp,crypto",
                               "-allowed_extensions", "ALL", "-i", str(m3u8), "-ss", f"{max(0.0, start - first):.2f}", "-t", f"{end - start:.2f}",
                               "-c", "copy", "-movflags", "+faststart", str(dest)], capture_output=True, text=True, timeout=600)
    if done.returncode or not dest.exists():
        raise RuntimeError(f"couldn't read the live recording ({done.stderr.strip()[-120:]})")
    return dest, max(start, first)


def loud_moments(level: list[float], count: int = 2, before: float = 22, after: float = 10, apart: float = 45,
                 jump: float = 2.2) -> list[tuple]:
    """Where a stream got loud. `level` is its loudness second by second; a moment is a second far above the
    stream's usual level (by `jump` spreads), and the clip runs from `before` seconds ahead of it (what caused
    the scream) to `after` seconds past it. Loudest first, at least `apart` seconds apart. [(start, end)]."""
    import numpy as np
    x = np.asarray(level, dtype=float)
    if len(x) < before + after + 5:
        return []
    x = np.convolve(x, np.ones(3) / 3, mode="same")          # a 3-second burst, not one click
    mid = float(np.median(x))
    spread = float(np.median(np.abs(x - mid))) * 1.4826 or 1e-6
    out = []
    for i in np.argsort(-x):
        i = int(i)
        if (x[i] - mid) / spread < jump or len(out) >= count:
            break
        if i < before or i > len(x) - after or any(abs(i - (a + before)) < apart for a, _ in out):
            continue
        out.append((int(i - before), int(i + after)))
    return out


def loudness(audio: Path) -> list[float]:
    """A recording's loudness for each second (dB-like)."""
    import subprocess
    import numpy as np
    raw = subprocess.run([wv.ffmpeg(), "-loglevel", "error", "-i", str(audio), "-vn", "-ac", "1", "-ar", "8000", "-f", "f32le", "-"],
                         capture_output=True, timeout=300).stdout
    x = np.frombuffer(raw, dtype="<f4")
    n = len(x) // 8000
    if not n:
        return []
    rms = np.sqrt((x[:n * 8000].reshape(n, 8000) ** 2).mean(axis=1))
    return [float(v) for v in 20 * np.log10(rms + 1e-5)]


# ── live streams with nothing to rewind (Kick, YouTube): record them as they go ──
SEG = 20                                 # seconds per recorded piece
LIVE_DIR = clips.INBOX.parent / "live"


def tap_inputs(info: dict, height: int = 720) -> list[str]:
    """The addresses to record a live stream from: the picture nearest `height`, plus the sound when the site
    sends it separately (YouTube does)."""
    formats = [f for f in info.get("formats") or [] if "m3u8" in str(f.get("protocol"))]
    video = sorted([f for f in formats if f.get("height") and f.get("vcodec") != "none"],
                   key=lambda f: (f["height"] > height, abs(f["height"] - height)))
    if not video:
        raise RuntimeError("the stream has no picture to record")
    urls = [video[0]["url"]]
    if video[0].get("acodec") == "none":
        sound = sorted([f for f in formats if f.get("vcodec") == "none" and f.get("acodec") != "none"],
                       key=lambda f: -(f.get("abr") or f.get("tbr") or 0))
        if not sound:
            raise RuntimeError("the stream has no sound to record")
        urls.append(sound[0]["url"])
    return urls


class Tap:
    """One live stream being recorded into 20-second pieces."""

    def __init__(self, folder: Path, urls: list[str]):
        import subprocess
        self.folder = folder
        shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir(parents=True, exist_ok=True)
        cmd = [wv.ffmpeg(), "-loglevel", "error", "-y"]
        for u in urls:
            cmd += ["-i", u]
        if len(urls) > 1:
            cmd += ["-map", "0:v:0", "-map", "1:a:0"]
        cmd += ["-c", "copy", "-f", "segment", "-segment_time", str(SEG), "-segment_format", "mpegts", str(folder / "%06d.ts")]
        self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.heard = -1e9                # the stream second of the last moment taken
        self.levels: dict[str, list[float]] = {}

    def alive(self) -> bool:
        return self.proc.poll() is None

    def pieces(self, keep: int) -> list[Path]:
        """The finished pieces, oldest first, after deleting all but the newest `keep`."""
        files = sorted(self.folder.glob("*.ts"))
        if self.alive():
            files = files[:-1]           # the last one is still being written
        for f in files[:-keep] if keep else []:
            f.unlink(missing_ok=True)
            self.levels.pop(f.name, None)
        return files[-keep:] if keep else files

    def stop(self) -> None:
        try:
            self.proc.terminate()
            self.proc.wait(timeout=10)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass
        shutil.rmtree(self.folder, ignore_errors=True)


def place(lengths: list[int], i: int) -> tuple[int, int]:
    """Which piece second `i` of the joined-up loudness falls in, and how far into it. (piece, seconds)."""
    for k, n in enumerate(lengths):
        if i < n:
            return k, i
        i -= n
    return len(lengths) - 1, lengths[-1] if lengths else 0


def tap_moments(names: list[str], levels: dict, heard: float, count: int) -> list[tuple]:
    """The loud moments in a run of recorded pieces that weren't taken before.
    [(first piece, last piece, seconds into the first, length, the stream second it starts at)]."""
    lengths = [len(levels.get(n) or []) for n in names]
    spans = loud_moments([v for n in names for v in levels.get(n) or []], count)
    out = []
    for a, b in sorted(spans):
        ka, oa = place(lengths, a)
        kb, _ = place(lengths, b)
        at = int(Path(names[ka]).stem) * SEG + oa
        if at > heard + 30:
            out.append((ka, kb, oa, b - a, at))
    return out


def tap_cut(files: list[Path], offset: float, length: float, dest: Path) -> Path:
    import subprocess
    import tempfile
    with tempfile.TemporaryDirectory(prefix="jarvis-tap-") as tmp:
        joined = Path(tmp) / "joined.ts"
        with joined.open("wb") as out:
            for f in files:
                out.write(f.read_bytes())
        done = subprocess.run([wv.ffmpeg(), "-loglevel", "error", "-y", "-ss", f"{offset:.2f}", "-i", str(joined), "-t", f"{length:.2f}",
                               "-c", "copy", "-movflags", "+faststart", str(dest)], capture_output=True, text=True, timeout=300)
    if done.returncode or not dest.exists():
        raise RuntimeError(f"couldn't cut the recording ({done.stderr.strip()[-120:]})")
    return dest


def _running(pid: str) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError):
        return False


def video_ok(e: dict, names: list[str], skip: list[str], min_views: int) -> bool:
    title = e.get("title") or ""
    return (is_game(title, names) and not any(s in title.lower() for s in skip)
            and 180 <= (e.get("duration") or 0) <= 4 * 3600 and (e.get("view_count") or 0) >= min_views
            and e.get("live_status") not in ("is_live", "is_upcoming"))


def write_note(clip: Path, credit: str, site: str, url: str, title: str = "") -> None:
    clip.with_suffix(".json").write_text(json.dumps({"credit": credit, "site": site, "url": url, "title": title}))


# ── one pass ─────────────────────────────────────────────────────────────────
def by_record(names: list[str], scores: dict) -> list[str]:
    """The listed streamers, those whose clips do best on our channel first; the rest keep their listed order."""
    return sorted(names, key=lambda n: -float(scores.get(n.lstrip("@").lower(), 0.0)))


def live_room(ch: str, scores: dict, waiting: list[float], stock: int) -> int:
    """How many more live moments of this streamer may go into the inbox. Clips waiting from streamers who do worse
    on our channel don't count against one who does better (a full inbox of them used to keep a winner's new
    moments out), but the inbox never holds more than three times `stock`."""
    mine = float(scores.get(ch.lower(), 0.0))
    return min(stock * 2 - sum(1 for s in waiting if s >= mine), stock * 3 - len(waiting))


class Scout:
    bot_check = False                                           # YouTube said "confirm you're not a bot" this pass

    def __init__(self, log: Callable[[str], None] = print):
        self.log = log
        self.taps: dict[str, Tap] = {}
        for d in LIVE_DIR.iterdir() if LIVE_DIR.is_dir() else []:      # recordings left by a worker that has gone
            if not _running(d.name):
                shutil.rmtree(d, ignore_errors=True)
        atexit.register(self.stop_taps)

    def stop_taps(self) -> None:
        for key in list(self.taps):
            self.taps.pop(key).stop()

    def due(self, cfg: dict, st: dict, now: float) -> bool:
        if self.before_launch(cfg, now) and not cfg.get("prelaunch"):
            return False
        return bool(cfg["enabled"]) and now - st.get("scout_at", 0) >= float(cfg["every_min"]) * 60

    @staticmethod
    def before_launch(cfg: dict, now: Optional[float] = None) -> bool:
        return time.strftime("%Y-%m-%d", time.localtime(now or time.time())) < str(cfg.get("start_date") or "")

    def run(self, cfg: Optional[dict] = None, now: Optional[float] = None) -> int:
        """Tops the inbox up to `stock` clips. Returns how many it fetched."""
        cfg = cfg or settings()
        st = wv.load_state(clips.STATE)
        st["scout_at"] = now or time.time()
        wv.save_state(st, clips.STATE)
        room = int(cfg["stock"]) - len(clips.inbox(settle_s=0))
        if room <= 0:
            return 0
        clips.INBOX.mkdir(parents=True, exist_ok=True)
        seen = set(st.get("scout_seen") or [])
        names = _list(cfg["game_names"])
        got = 0
        early = self.before_launch(cfg, now)
        try:
            if not early:
                got += self.twitch(cfg, names, seen, (room + 2) // 3)   # a share each, so one site can't crowd out the others
                got += self.kick(cfg, names, seen, (room + 2) // 3)
            if (now or time.time()) >= float(st.get("yt_rest_until") or 0):
                got += self.youtube(cfg, names, seen, room - got, early)
            if got < room and not early:
                got += self.twitch(cfg, names, seen, room - got)
        finally:
            st = wv.load_state(clips.STATE)
            st["scout_seen"] = sorted(seen)[-SEEN_KEEP:] if len(seen) > SEEN_KEEP else sorted(seen)
            if self.bot_check:
                st["yt_rest_until"] = (now or time.time()) + BOT_REST_H * 3600
                self.bot_check = False
            wv.save_state(st, clips.STATE)
        if got:
            self.log(f"scout: fetched {got} clip(s) into the inbox")
        return got

    def twitch(self, cfg: dict, names: list[str], seen: set, room: int) -> int:
        if room <= 0:
            return 0
        picks = []
        for ch in _list(cfg["twitch"]):
            try:
                entries = listing(f"https://www.twitch.tv/{ch}/clips?filter=clips&range=24hr", 12)
            except Exception as exc:
                self.log(f"scout: couldn't list {ch}'s clips ({str(exc)[:70]})")
                continue
            picks += [dict(e, _channel=ch) for e in twitch_picks(entries, seen, int(cfg["twitch_min_views"]))]
        got = 0
        for e in sorted(picks, key=lambda e: -(e.get("view_count") or 0)):
            if got >= room:
                break
            key = f"tw:{e['id']}"
            if key in seen:
                continue
            seen.add(key)
            try:
                info = details(e["url"])
                if not any(is_game(c, names) for c in info.get("categories") or []):
                    continue                                    # some other game (or just chatting)
                ch = info.get("channel") or info.get("creator") or e["_channel"]
                dest = clips.INBOX / f"@{ch} tw-{e['id']}.mp4"
                download(e["url"], dest)
                write_note(dest, ch, "twitch", e["url"], info.get("title") or "")
                self.log(f"scout: Twitch clip from {ch}: \"{(info.get('title') or '')[:60]}\" ({e.get('view_count')} views)")
                got += 1
            except Exception as exc:
                self.log(f"scout: couldn't fetch the Twitch clip {e['id']} ({str(exc)[:80]})")
        return got

    def kick(self, cfg: dict, names: list[str], seen: set, room: int) -> int:
        """Kick: the listed streamers' viewer-made clips of the last day that Kick files under the game."""
        if room <= 0:
            return 0
        picks = []
        for ch in _list(cfg.get("kick")):
            try:
                picks += [dict(e, _channel=ch) for e in listing(f"https://kick.com/{ch}/clips", 15)
                          if e.get("url") and f"kick:{e.get('id')}" not in seen and (e.get("view_count") or 0) >= int(cfg["kick_min_views"])]
            except Exception as exc:
                self.log(f"scout: couldn't list {ch}'s Kick clips ({str(exc)[:70]})")
        got = 0
        for e in sorted(picks, key=lambda e: -(e.get("view_count") or 0)):
            if got >= room:
                break
            seen.add(f"kick:{e['id']}")
            try:
                info = details(e["url"])
                if time.time() - (info.get("timestamp") or 0) > 36 * 3600 or not any(is_game(c, names) for c in info.get("categories") or []):
                    continue
                ch = info.get("uploader_id") or e["_channel"]
                dest = clips.INBOX / f"@{ch} kick-{e['id'][-12:]}.mp4"
                download(e["url"], dest)
                write_note(dest, ch, "kick", e["url"], info.get("title") or "")
                self.log(f"scout: Kick clip from {ch}: \"{(info.get('title') or '')[:60]}\" ({e.get('view_count')} views)")
                got += 1
            except Exception as exc:
                self.log(f"scout: couldn't fetch the Kick clip {e['id']} ({str(exc)[:80]})")
        return got

    # ── live ─────────────────────────────────────────────────────────────────
    def live_due(self, cfg: dict, st: dict, now: float) -> bool:
        return (bool(cfg["enabled"]) and bool(cfg.get("live")) and not self.before_launch(cfg, now)
                and now - st.get("live_at", 0) >= float(cfg["live_every_min"]) * 60)

    def live(self, cfg: Optional[dict] = None, room: Optional[int] = None) -> int:
        """One look at every listed Twitch streamer: whoever is live in the game right now gets the newest
        stretch of their stream listened to, and its loudest moments cut into the inbox as "live-" clips."""
        import tempfile
        cfg = cfg or settings()
        st = wv.load_state(clips.STATE)
        st["live_at"] = time.time()
        heard = dict(st.get("live_heard") or {})
        closed = list(st.get("live_closed") or [])             # live recordings Twitch won't hand over
        wv.save_state(st, clips.STATE)
        scores = clips.streamer_scores()                    # winners are looked at first and always have room
        there = clips.inbox(settle_s=0)
        waiting = [float(scores.get(clips.source_for(f)[0].lower(), 0.0)) for f in there]
        fixed = room is not None
        room = int(cfg["stock"]) * 2 - len(there) if room is None else room   # live clips may overfill: they're the freshest
        names, got = _list(cfg["game_names"]), 0
        on_twitch = set()
        clips.INBOX.mkdir(parents=True, exist_ok=True)
        for ch in by_record(_list(cfg["twitch"]), scores):
            left = room - got if fixed else live_room(ch, scores, waiting, int(cfg["stock"])) - got
            if left <= 0:
                if fixed:
                    break
                continue
            try:
                details(f"https://www.twitch.tv/{ch}")              # raises when the channel isn't live
            except Exception:
                continue
            try:
                vods = listing(f"https://www.twitch.tv/{ch}/videos?filter=archives&sort=time", 1)
                if not vods:
                    continue                                        # this streamer keeps no recordings
                vod = str(vods[0].get("id") or vods[0].get("url"))
                if vod in closed:
                    continue
                try:
                    info = details(vods[0]["url"])
                except TypeError as exc:
                    # Twitch gave no playback token for this broadcast (closed to viewers, e.g. subscribers only):
                    # yt-dlp fails inside its Twitch code. It stays closed, so it isn't asked again every look
                    # (12-09 shroud, 12-14 plaqueboymax: the same failure every 4 minutes for as long as they were live)
                    if "not subscriptable" not in str(exc):
                        raise
                    closed.append(vod)
                    self.log(f"scout: {ch}'s live recording is closed to viewers; skipped until their next stream")
                    continue
                length = float(info.get("duration") or 0)
                chapter = (info.get("chapters") or [{}])[-1]        # what they're playing now
                if info.get("live_status") != "is_live" or not is_game(chapter.get("title"), names):
                    continue
                on_twitch.add(ch.lower())
                vid = str(info.get("id") or vods[0]["id"])
                start = max(float(heard.get(vid, 0)), length - float(cfg["live_listen_min"]) * 60, float(chapter.get("start_time") or 0))
                end = length - 20                                   # the last seconds aren't written yet
                if end - start < 90:
                    continue
                with tempfile.TemporaryDirectory(prefix="jarvis-live-") as tmp:
                    sound, start = live_span(info, "audio", Path(tmp) / "sound.mp4", start, end)
                    spans = loud_moments(loudness(sound), int(cfg["live_per_look"]))
                heard[vid] = end
                for a, b in spans[:max(0, left)]:
                    at = int(start + a)
                    dest = clips.INBOX / f"@{ch} live-{vid}-{at}.mp4"
                    live_span(info, "720", dest, at, int(start + b))
                    write_note(dest, ch, "twitch", f"https://www.twitch.tv/videos/{vid.lstrip('v')}?t={at}s", info.get("title") or "")
                    self.log(f"scout: LIVE moment from {ch} at {at // 3600}:{at % 3600 // 60:02d}:{at % 60:02d} of the stream")
                    got += 1
            except Exception as exc:
                self.log(f"scout: couldn't watch {ch}'s live stream ({str(exc)[:80]})")
        st = wv.load_state(clips.STATE)
        st["live_heard"] = dict(list(heard.items())[-60:])
        st["live_closed"] = closed[-30:]
        wv.save_state(st, clips.STATE)
        try:                                                # a Kick/YouTube streamer gets the same room as on Twitch: an
            got += self.taps_look(cfg, names, room - got if fixed else None, on_twitch,      # inbox full of a weaker
                                  waiting=waiting, used=got)    # streamer's clips kept TypicalGamer's out all of 12-10's night
        except Exception as exc:
            self.log(f"scout: the Kick/YouTube live look failed: {exc!r}")
        return got

    def taps_look(self, cfg: dict, names: list[str], room: Optional[int], skip: set = frozenset(),
                  waiting: Optional[list] = None, used: int = 0) -> int:
        """One look at the listed Kick and YouTube streamers: whoever is live in the game is recorded from now on
        (up to `live_taps` at once), and what has been recorded since the last look is listened to for moments.
        room None = each streamer's own room (live_room: one who does better on our channel isn't kept out by an
        inbox full of weaker clips); `used` = live moments this pass already took, `waiting` = the inbox's scores."""
        wanted = [("kick", ch, f"https://kick.com/{ch}") for ch in _list(cfg.get("kick"))] \
            + [("youtube", h.lstrip("@"), f"https://www.youtube.com/{h}/live") for h in _list(cfg.get("youtube"))]
        scores = clips.streamer_scores()                    # only `live_taps` streams are recorded at once: winners first
        wanted.sort(key=lambda w: -float(scores.get(w[1].lower(), 0.0)))
        keep, got = max(6, int(float(cfg["live_listen_min"]) * 60 / SEG)), 0
        for site, ch, url in wanted:
            key = f"{site}-{ch}"
            tap = self.taps.get(key)
            try:
                info = details(url)                                 # raises when the channel isn't live
                on = info.get("live_status") == "is_live" and ch.lower() not in skip and (
                    is_game(info.get("title"), names) or any(is_game(c, names) for c in info.get("categories") or []))
            except Exception:
                info, on = {}, False
            if tap and not (on and tap.alive()):
                self.taps.pop(key).stop()
                self.log(f"scout: stopped recording {ch} on {clips.SITES[site][1]}")
                tap = None
            if not on:
                continue
            if not tap:
                if len(self.taps) < int(cfg["live_taps"]):
                    try:
                        self.taps[key] = Tap(LIVE_DIR / str(os.getpid()) / key, tap_inputs(info))
                        self.log(f"scout: {ch} is live in the game on {clips.SITES[site][1]}: recording")
                    except Exception as exc:
                        self.log(f"scout: couldn't record {ch} on {clips.SITES[site][1]} ({str(exc)[:80]})")
                continue
            try:
                files = tap.pieces(keep)
                for f in files:
                    if f.name not in tap.levels:
                        tap.levels[f.name] = loudness(f)
                who = info.get("uploader_id") if site == "kick" else ch
                if room is None:
                    if waiting is None:
                        waiting = [float(scores.get(clips.source_for(f)[0].lower(), 0.0)) for f in clips.inbox(settle_s=0)]
                    left = live_room(ch, scores, waiting, int(cfg["stock"])) - used - got
                else:
                    left = room - got
                taken = 0
                for ka, kb, off, length, at in tap_moments([f.name for f in files], tap.levels, tap.heard, int(cfg["live_per_look"])):
                    tap.heard = max(tap.heard, at)
                    if taken >= left:
                        continue
                    taken += 1
                    dest = clips.INBOX / f"@{who or ch} live-{site}{info.get('id') or ''}-{at}.mp4"
                    tap_cut(files[ka:kb + 1], off, length, dest)
                    write_note(dest, str(who or ch).lstrip("@"), site, url.removesuffix("/live"), info.get("title") or "")
                    self.log(f"scout: LIVE moment from {ch} on {clips.SITES[site][1]}")
                    got += 1
            except Exception as exc:
                self.log(f"scout: couldn't listen to {ch} on {clips.SITES[site][1]} ({str(exc)[:80]})")
        return got

    def youtube(self, cfg: dict, names: list[str], seen: set, room: int, early: bool = False) -> int:
        """early = before launch: only the listed streamers' own videos about the game (found with each
        channel's search), reactions included; no site-wide search, where pre-launch "gameplay" is fake."""
        if room <= 0:
            return 0
        skip = [s.lower() for s in _list(cfg["prelaunch_skip" if early else "skip_titles"])]
        found = {}
        need = [w.lower() for w in _list(cfg.get("prelaunch_need"))] or [""]
        from urllib.parse import quote_plus
        if early:
            pages = [(f"https://www.youtube.com/{ch}/search?query={quote_plus(_list(cfg['game_names'])[-2])}", 12, int(cfg["youtube_min_views"]))
                     for ch in _list(cfg["youtube"])]
        else:
            pages = [(f"https://www.youtube.com/{ch}/videos", 6, 0) for ch in _list(cfg["youtube"])]
        if cfg["youtube_search"] and not early:                               # uploaded this week, most-watched first, any channel
            pages.append((f"https://www.youtube.com/results?search_query={quote_plus(str(cfg['youtube_search']))}&sp=CAMSBAgDEAE%253D",
                          25, int(cfg["youtube_min_views"])))
        for url, n, min_views in pages:
            try:
                rank = 0
                for e in sorted(listing(url, n), key=lambda e: -(e.get("view_count") or 0)):
                    if early and not any(w in str(e.get("title") or "").lower() for w in need):
                        continue
                    if e.get("id") and f"yt:{e['id']}" not in seen and video_ok(e, names, skip, min_views):
                        found.setdefault(e["id"], dict(e, _rank=rank if early else 0))
                        rank += 1
            except Exception as exc:
                self.log(f"scout: couldn't list {url[24:70]} ({str(exc)[:70]})")
        got, watches = 0, int(cfg["watches_per_pass"])
        game = clips.settings()["game"]
        limit = float(cfg["watch_max_min"]) * 60                # videos Gemini can watch go first: the long ones
        order = sorted(found.values(),                          # only work once YouTube has a replay graph for them
                       key=lambda e: ((e.get("duration") or 0) > limit, e.get("_rank", 0), -(e.get("view_count") or 0)))
        # (before launch _rank is the video's place on its own channel, so every streamer's best goes first
        # rather than one channel's whole back catalogue)
        for e in order[:12]:
            if got >= room:
                break
            url = f"https://www.youtube.com/watch?v={e['id']}"
            took = 0
            try:
                info = details(url)
                if (info.get("height") or 1080) < 720:           # too blurry to repost
                    seen.add(f"yt:{e['id']}")
                    continue
                length = info.get("duration") or 0
                spans = moments(info.get("heatmap") or [], length, int(cfg["per_video"]))
                if not spans:                                   # no "most replayed" graph (new videos have none)
                    if length > float(cfg["watch_max_min"]) * 60 or watches <= 0:
                        continue                                # too long to watch: look again next pass for a graph
                    watches -= 1
                    spans = gemini_moments(url, length, cfg.get("_game") or game, int(cfg["per_video"]), self.log)
                    if spans is None:
                        continue                                # Gemini was busy: try this video again next pass
                handle = str(info.get("uploader_id") or info.get("channel") or "").lstrip("@")
                for a, b in spans[:max(1, room - got)]:
                    dest = clips.INBOX / f"@{re.sub(r'[^A-Za-z0-9_.]', '', handle) or 'youtube'} yt-{e['id']}-{a}.mp4"
                    download(url, dest, (a, b))
                    write_note(dest, handle, "youtube", f"{url}&t={a}s", info.get("title") or "")
                    self.log(f"scout: YouTube moment from {handle} at {a // 60}:{a % 60:02d} of \"{(info.get('title') or '')[:50]}\"")
                    got += 1
                    took += 1
                seen.add(f"yt:{e['id']}")                       # only once it's fetched (or has nothing): a failed
            except Exception as exc:                            # download is tried again next pass
                if took or "confirm your age" in str(exc):      # ...unless one moment already came down, or the
                    seen.add(f"yt:{e['id']}")                   # video is age-restricted (it never will come down)
                if "not a bot" in str(exc):
                    self.bot_check = True
                    self.log(f"scout: YouTube asked for a person, so its videos are left alone for {BOT_REST_H} hours")
                    break
                self.log(f"scout: couldn't fetch from the YouTube video {e['id']} ({str(exc)[:80]})")
        return got


def main(argv: list[str]) -> int:
    cfg = settings()
    if "--game" in argv:
        cfg["game_names"] = cfg["_game"] = argv[argv.index("--game") + 1]
    if argv and argv[0] == "live":                              # one look at the live streams now
        if "--only" in argv:
            cfg["twitch"] = argv[argv.index("--only") + 1]
        print("live moments:", Scout().live(dict(cfg, start_date=""), room=2))
        return 0
    if argv and argv[0] == "tap":                               # record one Kick/YouTube stream and listen: tap kick <channel> [minutes]
        site, ch = argv[1], argv[2]
        cfg.update(kick=ch if site == "kick" else "", youtube=ch if site == "youtube" else "", live_per_look=1)
        sc, names = Scout(), _list(cfg["game_names"])
        until = time.time() + float(argv[3] if len(argv) > 3 and not argv[3].startswith("-") else 4) * 60
        got = 0
        while time.time() < until and not got:
            got += sc.taps_look(cfg, names, 1)
            time.sleep(30)
        sc.stop_taps()
        print("live moments:", got)
        return 0
    if "--stock" in argv:
        cfg["stock"] = int(argv[argv.index("--stock") + 1])
    print("fetched:", Scout().run(cfg))
    for f in clips.inbox(settle_s=0):
        print(" ", f.name)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
