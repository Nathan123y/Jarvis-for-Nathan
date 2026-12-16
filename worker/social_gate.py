"""Keeping the social accounts safe (11-23, after Instagram got a security lock and TikTok was buried at 0 views).

Every post to TikTok, Instagram or YouTube goes through here, whichever bot makes it:
- real_chrome(): the upload runs in a normally launched Google Chrome (its own profile per account), driven over
  Chrome's debugging port, instead of Playwright's automation Chrome with its ~30 test-only switches
  (--enable-automation, mock keychain, no extensions, swiftshader...). To the site it's an ordinary browser.
- check() before a post: the account's topic (no GTA on the stories' pages), a daily cap, a minimum gap between
  posts, no re-upload of the same file, and no posts while the account is frozen.
- a security check, suspension or "confirm you're human" page freezes that account at once (no retries into it) and
  texts the user once with what the page says; it's looked at again only every few hours.
- browse_a_bit(): a short scroll of the feed before an upload, so a session isn't just "open, upload, leave".
- jittered(): the day's post times move by up to 20 minutes, so posts don't land at the same minute every day.
- paused: accounts the user switched off (12-01: TikTok and Instagram, until their appeals are approved). Nothing
  opens a paused account's Chrome at all: no posts, no stats reads, no warm-up, no keeper reopening the window.
  `python3 -m worker.social_gate pause|resume <platform>`.
- on_demand: accounts whose Chrome is open only while it has work (12-15, the user: "for the youtube content schedule
  everything on the channel then close the tab u have open so my computer doesnt lag"). YouTube: it's started for an
  upload or a schedule and quit once the day's videos are all scheduled; the keeper doesn't reopen it.
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

STATE = ROOT / "memory" / "social_gate.json"
NS = "social_gate"
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
DEFAULTS = {"real_chrome": True,
            # each account's one topic, posts a day and minutes between posts
            "accounts": {"tiktok": {"niche": "stories", "per_day": 2, "gap_min": 180},
                         "instagram": {"niche": "stories", "per_day": 2, "gap_min": 180},
                         "youtube": {"niche": "gta", "per_day": 16, "gap_min": 20}},
            "recheck_h": 6,                 # a frozen account is looked at again after this long
            "browse": True,
            "paused": [],                   # platforms the user switched off: their Chrome is never opened
            "on_demand": ["youtube"]}       # their Chrome is open only while there's something to upload or schedule
NAMES = {"tiktok": "TikTok", "instagram": "Instagram", "youtube": "YouTube"}


class Blocked(RuntimeError):
    """The gate said no to this post (cap, gap, topic, duplicate or frozen account). Nothing was sent."""


class AccountLocked(RuntimeError):
    """The site showed a security check / suspension. The account is now frozen."""


def settings() -> dict:
    try:
        from memory.config_manager import get_plugin_config
        stored = get_plugin_config(NS)
    except Exception:
        stored = {}
    out = json.loads(json.dumps(DEFAULTS))
    for k, v in stored.items():
        if k == "accounts" and isinstance(v, dict):
            for plat, rules in v.items():
                out["accounts"].setdefault(plat, {}).update(rules or {})
        elif k in DEFAULTS and v is not None:
            out[k] = v
    return out


def _load(path: Optional[Path] = None) -> dict:
    try:
        st = json.loads((path or STATE).read_text())
    except Exception:
        st = {}
    for k in ("posts", "frozen", "uploads"):
        st.setdefault(k, {})
    return st


def _save(st: dict, path: Optional[Path] = None) -> None:
    path = path or STATE
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=1))
    tmp.replace(path)


def paused(platform: str, cfg: Optional[dict] = None) -> bool:
    """The user switched this account off: nothing may open its Chrome."""
    return bool(platform) and platform in ((cfg or settings()).get("paused") or [])


def set_paused(platform: str, on: bool) -> None:
    from memory.config_manager import save_plugin_config
    now = [x for x in (settings().get("paused") or []) if x != platform] + ([platform] if on else [])
    save_plugin_config(NS, {"paused": now})


def fingerprint(video) -> str:
    """Size + the first 4 MB: the same file uploaded twice is caught without reading whole videos."""
    p = Path(video)
    try:
        with p.open("rb") as f:
            head = f.read(4 << 20)
        return hashlib.sha1(head + str(p.stat().st_size).encode()).hexdigest()[:20]
    except OSError:
        return ""


# ── the gate ─────────────────────────────────────────────────────────────────
def check(platform: str, niche: Optional[str] = None, video=None, now: Optional[float] = None,
          cfg: Optional[dict] = None, path: Optional[Path] = None, at: Optional[float] = None) -> None:
    """Raises Blocked when this post mustn't go out now. niche=None skips the topic rule. at = the time it goes
    public when that's later than now (a scheduled upload): the day's cap and the gap are counted at that time."""
    now = now or time.time()
    cfg = cfg or settings()
    rules = cfg["accounts"].get(platform) or {}
    if paused(platform, cfg):
        raise Blocked(f"{NAMES.get(platform, platform)} is paused (python3 -m worker.social_gate resume {platform})")
    st = _load(path)
    fz = st["frozen"].get(platform)
    if fz and now - fz.get("at", 0) < float(cfg.get("recheck_h") or 6) * 3600:
        raise Blocked(f"{NAMES.get(platform, platform)} is frozen: {fz.get('why', '')[:120]}")
    if niche and rules.get("niche") and niche != rules["niche"]:
        raise Blocked(f"{NAMES.get(platform, platform)} is for {rules['niche']} only, not {niche}")
    when = max(now, at or now)
    day = datetime.fromtimestamp(when).date()
    times = [t for t in st["posts"].get(platform, []) if datetime.fromtimestamp(t).date() == day]
    if rules.get("per_day") and len(times) >= int(rules["per_day"]):
        raise Blocked(f"{NAMES.get(platform, platform)} already had {len(times)} posts "
                      f"{'today' if day == datetime.fromtimestamp(now).date() else 'that day'} (cap {rules['per_day']})")
    # the nearest post either side: a scheduled one may be counted at a time still to come
    near = min(st["posts"].get(platform, []) or [0], key=lambda t: abs(when - t))
    gap = float(rules.get("gap_min") or 0) * 60
    if gap and abs(when - near) < gap:
        apart = int(abs(when - near) / 60)
        raise Blocked(f"{NAMES.get(platform, platform)} " + (f"posted {apart} min ago" if near <= when else
                      f"has a post scheduled {apart} min after this one") + f" (gap {int(gap / 60)} min)")
    fp = fingerprint(video) if video else ""
    if fp and fp in st["uploads"].get(platform, []):
        raise Blocked(f"this exact video is already on {NAMES.get(platform, platform)}")


def record(platform: str, video=None, now: Optional[float] = None, path: Optional[Path] = None) -> None:
    """A post went up: count it, remember the file, and lift any freeze (the account is clearly fine)."""
    now = now or time.time()
    st = _load(path)
    st["posts"][platform] = [t for t in st["posts"].get(platform, []) if now - t < 14 * 86400] + [now]
    fp = fingerprint(video) if video else ""
    if fp:
        st["uploads"][platform] = (st["uploads"].get(platform, []) + [fp])[-500:]
    st["frozen"].pop(platform, None)
    _save(st, path)


def freeze(platform: str, why: str, log: Callable = print, path: Optional[Path] = None, text: Callable = None) -> None:
    """Stop posting to this account and tell the user once a day at most."""
    st = _load(path)
    old = st["frozen"].get(platform) or {}
    told = old.get("told", 0)
    st["frozen"][platform] = {"why": why[:300], "at": time.time(), "told": told}
    msg = ""
    if time.time() - told > 86400:
        st["frozen"][platform]["told"] = time.time()
        msg = (f"🔒 {NAMES.get(platform, platform)} needs you: \"{why[:200]}\". I stopped posting there so it doesn't "
               f"get worse. Its Chrome window is on your screen: clear it there or in the app (usually a texted code). I'll check again "
               f"in a few hours and pick back up on my own.")
    _save(st, path)
    log(f"gate: froze {platform}: {why[:160]}")
    if msg:
        try:
            if text is None:
                from core import phone_alerts
                text = phone_alerts.send_text
            text(msg)
        except Exception as exc:
            log(f"gate: couldn't text about the freeze: {exc}")


def unfreeze(platform: str, path: Optional[Path] = None) -> None:
    st = _load(path)
    st["frozen"].pop(platform, None)
    _save(st, path)


LOCK_URLS = ("/accounts/suspended", "/challenge", "/checkpoint", "/accounts/disabled", "accounts.google.com/v3/signin/challenge",
             "/signin/rejected")
LOCK_TEXT = ("confirm you're human", "enter confirmation code", "we suspended your account", "your account has been disabled",
             "your account was banned", "account suspended", "unusual activity", "verify to continue", "verify it's you",
             "help us confirm", "automated behavior", "suspicious activity")


def lock_reason(url: str, text: str) -> str:
    """What a security check / suspension page says, or "" for a normal page."""
    low = " ".join(str(text or "").lower().split())
    for u in LOCK_URLS:
        if u in str(url or ""):
            hit = next((t for t in LOCK_TEXT if t in low), "")
            return (hit or u.strip("/")).capitalize() + " page"
    for t in LOCK_TEXT:
        if t in low:
            return t.capitalize()
    return ""


def checkpoint_reason(pg) -> str:
    try:
        text = pg.evaluate("() => document.body ? document.body.innerText.slice(0, 4000) : ''") or ""
        if pg.locator("#captcha-verify-container, [id*='captcha'], iframe[src*='captcha']").count():
            return "Captcha (\"verify to continue\")"
        return lock_reason(pg.url, text)
    except Exception:
        return ""


def on_failure(pg, platform: str, log: Callable = print) -> None:
    """Called from an upload's error path: a lock page freezes the account and becomes AccountLocked. The window
    comes onto the screen so the user can type the code straight in."""
    why = checkpoint_reason(pg)
    if why:
        freeze(platform, why, log)
        place_window(pg, on_screen=True)
        raise AccountLocked(f"{NAMES.get(platform, platform)} showed a security page: {why}")


# ── a normal Chrome ──────────────────────────────────────────────────────────
class _RealContext:
    """Playwright's BrowserContext for one of the always-open account Chromes, limited to the bot's OWN tab: .pages is
    just that tab, and close() only closes it (or blanks it if it's the last one) and lets go. Other tabs in the
    window (a form the user is filling in, a console page) are never touched. On 11-24 an upload reused the first tab
    and closed the rest, which threw away a half-filled YouTube audit form."""

    def __init__(self, browser, profile: Path, park_on_close: bool):
        self._browser, self._profile, self._park = browser, profile, park_on_close
        self._ctx = browser.contexts[0]
        self._page = self._ctx.new_page()
        mark_use(profile, True)

    def __getattr__(self, name):
        return getattr(self._ctx, name)

    @property
    def pages(self):
        return [self._page]

    def close(self) -> None:
        try:
            if self._park:
                place_window(self._page, on_screen=False)
            others = [x for x in self._ctx.pages if x != self._page]
            if others:
                self._page.close()
            else:                                   # the window's last tab: keep the window, blank the tab
                self._page.goto("about:blank")
        except Exception:
            pass
        try:
            self._browser.close()               # connected over CDP: this only disconnects
        except Exception:
            pass
        if not frozen(platform_of(self._profile)):  # out of sight again (a frozen one stays up for the code)
            try:
                hide(self._profile)
            except Exception:
                pass
        mark_use(self._profile, False)


PROFILES = {"tiktok": ROOT / "memory" / "tiktok_profile", "instagram": ROOT / "memory" / "instagram_profile",
            "youtube": ROOT / "memory" / "youtube_profile"}
PORTS = {"tiktok_profile": 9301, "instagram_profile": 9302, "youtube_profile": 9303}
HOMES = {"tiktok": "https://www.tiktok.com/foryou", "instagram": "https://www.instagram.com/",
         "youtube": "https://studio.youtube.com/"}


def port_for(profile: Path) -> int:
    name = Path(profile).name
    return PORTS.get(name) or 9310 + int(hashlib.md5(name.encode()).hexdigest(), 16) % 80


def platform_of(profile: Path) -> str:
    return next((k for k, v in PROFILES.items() if Path(v).name == Path(profile).name), "")


def on_demand(profile: Path, cfg: Optional[dict] = None) -> bool:
    return platform_of(profile) in ((cfg or settings()).get("on_demand") or [])


def home_for(profile: Path) -> str:
    """The page the account's Chrome starts on: the site for an always-open one, nothing for one that's only open to
    work (the bot opens its own tab, and Studio's home page is heavy)."""
    return "about:blank" if on_demand(profile) else HOMES.get(platform_of(profile), "about:blank")


USE_FILE = ".jarvis_use.json"       # inside each profile folder: who is driving its Chrome, and when it was last used
USE_MAX_H = 3                       # a "busy" mark older than this is a crash's leftover (an upload waits 1 h at most)


def mark_use(profile: Path, busy: bool) -> None:
    """A file, not a variable: uploads are also run by hand from another process, and the worker mustn't quit the
    Chrome under them."""
    try:
        (Path(profile) / USE_FILE).write_text(json.dumps({"pid": os.getpid() if busy else 0, "at": time.time()}))
    except OSError:
        pass


def last_use(profile: Path, now: Optional[float] = None) -> tuple[bool, float]:
    """(someone is driving it right now, when it was last used; 0 = never)."""
    try:
        st = json.loads((Path(profile) / USE_FILE).read_text())
        pid, at = int(st.get("pid") or 0), float(st.get("at") or 0)
    except (OSError, ValueError, AttributeError, TypeError):
        return False, 0.0
    if pid and (now or time.time()) - at < USE_MAX_H * 3600:
        try:
            os.kill(pid, 0)
            return True, at
        except ProcessLookupError:
            pass
        except OSError:
            return True, at
    return False, at


def _commands() -> list[str]:
    try:
        return subprocess.run(["ps", "-ax", "-o", "command="], capture_output=True, text=True, timeout=10).stdout.splitlines()
    except Exception:
        return []


def _alive(port: int) -> bool:
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=2)
        return True
    except Exception:
        return False


def running(profile: Path) -> str:
    """"ours" = our Chrome is up on its port, "other" = something else holds the profile, "" = nothing."""
    flag, port = f"--user-data-dir={profile} ", port_for(profile)       # the space: not tiktok_profile_old_...
    mine = [c for c in _commands() if flag in c + " " and "--type=" not in c]
    if any(f"--remote-debugging-port={port}" in c and "--disable-backgrounding-occluded-windows" in c for c in mine) \
            and _alive(port):                   # an older launch without the keep-working flags gets replaced
        return "ours"
    return "other" if mine else ""


def _quit_leftover(profile: Path) -> None:
    """A Chrome on this profile that we can't drive (an old-style window, or one that hung) would swallow the launch."""
    subprocess.run(["pkill", "-f", f"--user-data-dir={profile}( |$)"], capture_output=True)
    time.sleep(2)
    for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        try:
            (profile / name).unlink()
        except OSError:
            pass


def launch(profile: Path, size=(1280, 900), home: str = "about:blank") -> None:
    """Start the account's Chrome, parked off screen, in its own session so a worker restart doesn't take it down."""
    profile = Path(profile)
    profile.mkdir(parents=True, exist_ok=True)
    port = port_for(profile)
    subprocess.Popen([CHROME, f"--user-data-dir={profile}", f"--remote-debugging-port={port}", "--no-first-run",
                      "--no-default-browser-check", f"--window-size={size[0]},{size[1] + 120}",
                      "--window-position=-2400,0",
                      # keep working while hidden (Cmd+H) or covered: macOS otherwise pauses a hidden Chrome's pages
                      "--disable-backgrounding-occluded-windows", "--disable-renderer-backgrounding",
                      "--disable-background-timer-throttling", home],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    end = time.time() + 120                     # a busy Mac took over a minute (12-15 14:33)
    while time.time() < end:
        if _alive(port):
            return
        time.sleep(0.5)
    raise RuntimeError("Chrome didn't open its debugging port")


def ensure(profile: Path, size=(1280, 900), take_over: bool = True) -> bool:
    """The account's Chrome is up. take_over=False leaves a profile alone while something else is using it."""
    state = running(profile)
    if state == "ours":
        return True
    if state == "other":
        if not take_over:
            return False
        _quit_leftover(profile)
    launch(profile, size, home_for(profile))
    return True


def _ensure_window(port: int, home: str) -> None:
    """On a Mac, closing a Chrome's last window leaves it running with no window at all, and Playwright can't attach
    to that ("Browser context management is not supported"). Open a fresh window when none is left."""
    try:
        tabs = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5).read())
        if not any(t.get("type") == "page" for t in tabs):
            req = urllib.request.Request(f"http://127.0.0.1:{port}/json/new?{home}", method="PUT")
            urllib.request.urlopen(req, timeout=10).read()
            time.sleep(2)
    except Exception:
        pass


def drop_stuck_tabs(port: int) -> int:
    """Close tabs that never loaded anything (no URL at all, not even about:blank). Playwright's attach waits on such a
    tab forever: on 12-01 a freshly started YouTube Chrome had one and two uploads timed out connecting, then
    connected in 4 s once it was closed. A tab the user opened always has a URL, so theirs are never touched.
    Only called after a failed attach, when the Chrome is unusable anyway."""
    base = f"http://127.0.0.1:{port}"
    try:
        tabs = json.loads(urllib.request.urlopen(f"{base}/json/list", timeout=5).read())
    except Exception:
        return 0
    stuck = [t for t in tabs if t.get("type") == "page" and not t.get("url")]
    if not stuck:
        return 0
    try:
        if len(stuck) == sum(1 for t in tabs if t.get("type") == "page"):     # keep the window: a fresh tab first
            urllib.request.urlopen(urllib.request.Request(f"{base}/json/new?about:blank", method="PUT"), timeout=10).read()
        for t in stuck:
            urllib.request.urlopen(f"{base}/json/close/{t['id']}", timeout=10).read()
    except Exception:
        return 0
    time.sleep(2)
    return len(stuck)


def _pid(profile: Path) -> int:
    """The main process of the account's Chrome (its helpers carry --type=), 0 when it isn't running."""
    r = subprocess.run(["pgrep", "-f", "--", f"--user-data-dir={profile} .*--remote-debugging-port={port_for(profile)}"],
                       capture_output=True, text=True)
    return int((r.stdout.split() or ["0"])[0])


def in_front(profile: Path) -> bool:
    """The user is looking at this Chrome right now."""
    try:
        r = subprocess.run(["osascript", "-e", 'tell application "System Events" to get frontmost of (first process whose '
                            f'unix id is {_pid(profile)})'], capture_output=True, text=True, timeout=10)
        return r.stdout.strip() == "true"
    except Exception:
        return False


OWN_PAGES = ("about:blank", "chrome://", "https://studio.youtube.com", "https://www.youtube.com")


def other_tabs(port: int) -> list[str]:
    """Tabs the bots didn't open (a form the user is filling in, a console page)."""
    try:
        tabs = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5).read())
    except Exception:
        return []
    return [t["url"] for t in tabs if t.get("type") == "page" and t.get("url") and not t["url"].startswith(OWN_PAGES)]


def quit_chrome(profile: Path, wait_s: float = 30) -> bool:
    """Quit the account's Chrome the normal way (it saves its sign-ins), never by force. True = it's gone."""
    pid = _pid(profile)
    if not pid:
        return True
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass
    end = time.time() + wait_s
    while time.time() < end:
        if not _pid(profile):
            return True
        time.sleep(0.5)
    return False


def hide(profile: Path) -> None:
    """Hide the account's Chrome (like Cmd+H) so it stays out of the way; it keeps working hidden."""
    pid = _pid(profile)
    if pid:
        subprocess.run(["osascript", "-e", f'tell application "System Events" to set visible of (first process whose '
                        f'unix id is {pid}) to false'], capture_output=True, timeout=10)


def place_window(pg, on_screen: bool) -> None:
    """Bring the Chrome window onto the screen (in front) or park it off to the side."""
    try:
        cdp = pg.context.new_cdp_session(pg)
        wid = cdp.send("Browser.getWindowForTarget")["windowId"]
        cdp.send("Browser.setWindowBounds", {"windowId": wid, "bounds": {"windowState": "normal"}})
        cdp.send("Browser.setWindowBounds", {"windowId": wid, "bounds": {"left": 120 if on_screen else -2400, "top": 80}})
        if on_screen:
            pg.bring_to_front()
    except Exception:
        pass


def frozen(platform: str) -> bool:
    return bool(platform and _load()["frozen"].get(platform))


def _refuse_paused(profile: Path) -> None:
    plat = platform_of(profile)
    if paused(plat):
        raise Blocked(f"{NAMES.get(plat, plat)} is paused, so its Chrome stays closed "
                      f"(python3 -m worker.social_gate resume {plat})")


def attach(p, port: int, timeout: float = 60000):
    """Playwright joined to the Chrome on this Mac's `port`. is_local tells it the Chrome shares our disk, so an upload
    hands Chrome the file's path. Without it Playwright reads the whole video and pushes it through the page as text:
    that took over a minute for the 30-45 MB tip Shorts on a full Mac ("set_input_files: Timeout 60000ms", 11-26..12-06)
    and refuses anything over 50 MB."""
    url = f"http://127.0.0.1:{port}"
    try:
        return p.chromium.connect_over_cdp(url, timeout=timeout, is_local=True)
    except TypeError:                                   # a Playwright older than 1.58 has no is_local
        return p.chromium.connect_over_cdp(url, timeout=timeout)


def real_chrome(p, profile: Path, visible: bool, size=(1280, 900)):
    """Connect to the account's Chrome (starting it if needed). visible = put it on screen for the
    user (a sign-in), and park it again afterwards. A frozen account's window stays on screen so the code can go in."""
    profile = Path(profile)
    _refuse_paused(profile)
    fresh = running(profile) != "ours"
    ensure(profile, size)
    _ensure_window(port_for(profile), home_for(profile))
    if fresh and not visible:
        hide(profile)                           # a starting Chrome comes to the front
    browser = attach(p, port_for(profile))
    ctx = _RealContext(browser, profile, park_on_close=visible)
    pg = ctx.pages[0]
    if visible:
        place_window(pg, on_screen=True)
    elif not frozen(platform_of(profile)):
        place_window(pg, on_screen=False)
    return ctx


def _work_left(platform: str) -> bool:
    if platform != "youtube":
        return False
    try:
        from worker import yt_schedule
        return yt_schedule.work_left()
    except Exception:
        return False


class KeeperService:
    """Keeps the always-open accounts' Chromes open (one may have crashed, or Chrome updated and quit) and closes the
    on-demand ones when their work is done. Never takes a profile away from something else using it."""
    PASS_SECONDS = 600
    CLOSE_SECONDS = 60          # how often an on-demand Chrome is looked at, and how long it's left after its last use
    BETWEEN_MIN = 15            # while the morning batch still has videos to make, it may wait this long for the next one

    def __init__(self, log: Callable[[str], None] = print):
        self.log = log
        self._stop = __import__("threading").Event()
        self._left: dict = {}

    def start(self) -> None:
        __import__("threading").Thread(target=self._run, daemon=True, name="account-chromes").start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        opened = 0.0
        while True:
            if time.time() - opened >= self.PASS_SECONDS:
                opened = time.time()
                self.run_once()
            try:
                self.close_idle()
            except Exception as exc:
                self.log(f"gate: the idle Chromes' pass failed: {exc!r}")
            if self._stop.wait(self.CLOSE_SECONDS):
                return

    def run_once(self) -> None:
        cfg = settings()
        if not cfg.get("real_chrome", True):
            return
        for plat, profile in PROFILES.items():
            if paused(plat, cfg) or on_demand(profile, cfg):
                continue
            try:
                if running(profile) != "ours" and ensure(profile, take_over=False):
                    self.log(f"gate: opened the {NAMES[plat]} Chrome")
                    time.sleep(3)
                    hide(profile)
            except Exception as exc:
                self.log(f"gate: couldn't open the {NAMES[plat]} Chrome: {exc}")

    def close_idle(self, now: Optional[float] = None) -> list[str]:
        """Quit every on-demand Chrome with nothing left to do. Left open: one in use, one whose batch has more videos
        coming within minutes, one showing a security page the user has to answer, one the user is looking at, and one
        with a tab the bots didn't open."""
        now, closed = now or time.time(), []
        for plat in settings().get("on_demand") or []:
            profile = PROFILES.get(plat)
            if not profile or not _alive(port_for(profile)) or frozen(plat):
                continue
            busy, last = last_use(profile, now)
            if busy or now - last < self.CLOSE_SECONDS:
                continue
            if now - last < self.BETWEEN_MIN * 60 and _work_left(plat):
                continue
            if in_front(profile):
                continue
            theirs = other_tabs(port_for(profile))
            if theirs:
                if self._left.get(plat) != theirs:
                    self.log(f"gate: left the {NAMES[plat]} Chrome open, it has a tab that isn't ours: {theirs[0][:80]}")
                self._left[plat] = theirs
                continue
            from worker.viral import BROWSER            # no upload may start while it's quitting
            if not BROWSER.acquire(blocking=False):
                continue
            try:
                if last_use(profile, now)[1] != last:   # used a moment ago after all
                    continue
                if quit_chrome(profile):
                    closed.append(plat)
                    self.log(f"gate: closed the {NAMES[plat]} Chrome, nothing left to upload or schedule")
                else:
                    self.log(f"gate: the {NAMES[plat]} Chrome didn't quit; trying again in a minute")
            finally:
                BROWSER.release()
        return closed


def open_profile(p, profile: Path, visible: bool, size=(1280, 900), legacy: Optional[Callable] = None):
    """real_chrome() when it's on (the default), else / if it fails, the old automation launch `legacy`.
    A failed attach gets one more try, and while our Chrome holds the profile its own error is raised: the legacy
    launch can't open a profile that's in use, and its "already in use" message hid the real cause (11-24 03:35).
    A paused account raises Blocked here, before either launch."""
    _refuse_paused(profile)
    if settings().get("real_chrome", True) or legacy is None:
        try:
            return real_chrome(p, profile, visible, size)
        except Blocked:
            raise
        except Exception:
            drop_stuck_tabs(port_for(profile))      # a tab that never loaded hangs the attach (12-01 17:12, 17:20)
            time.sleep(5)
        try:
            return real_chrome(p, profile, visible, size)
        except Exception:
            if legacy is None or running(profile) == "ours":
                raise
    return legacy()


# ── looking like a person ────────────────────────────────────────────────────
def browse_a_bit(pg, url: str = "", seconds: tuple = (15, 40), log: Callable = print) -> None:
    """Scroll a feed for a little while, at a reading pace. Never likes, follows or comments."""
    if not settings().get("browse", True):
        return
    try:
        if url:
            pg.goto(url, wait_until="domcontentloaded", timeout=60000)
        end = time.time() + random.uniform(*seconds)
        pg.wait_for_timeout(random.randint(2500, 5000))
        while time.time() < end:
            pg.mouse.wheel(0, random.randint(400, 1100))
            pg.wait_for_timeout(random.randint(2500, 7000))
    except Exception as exc:
        log(f"gate: browsing before the post didn't work ({str(exc)[:80]}); posting anyway")


def jittered(times: str, day: str, minutes: int = 20) -> str:
    """The day's "HH:MM" list, each moved by a steady per-day amount in [-minutes, +minutes]."""
    out = []
    for s in (x.strip() for x in str(times).split(",") if x.strip()):
        try:
            h, m = (int(x) for x in s.split(":"))
        except ValueError:
            continue
        off = int(hashlib.md5(f"{day} {s}".encode()).hexdigest(), 16) % (2 * minutes + 1) - minutes
        t = max(0, min(23 * 60 + 59, h * 60 + m + off))
        out.append(f"{t // 60:02d}:{t % 60:02d}")
    return ",".join(out)


def status() -> str:
    st, cfg = _load(), settings()
    lines = []
    for plat, rules in cfg["accounts"].items():
        today = [t for t in st["posts"].get(plat, []) if datetime.fromtimestamp(t).date() == datetime.now().date()]
        fz = st["frozen"].get(plat)
        lines.append(f"{NAMES.get(plat, plat)}: {rules.get('niche')} only, {len(today)}/{rules.get('per_day')} today"
                     + (", PAUSED by you (Chrome stays closed)" if paused(plat, cfg) else "")
                     + (f", FROZEN ({fz['why'][:80]})" if fz else ""))
    return "\n".join(lines)


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "unfreeze":          # python3 -m worker.social_gate unfreeze instagram
        unfreeze(sys.argv[2])
    if len(sys.argv) > 2 and sys.argv[1] in ("pause", "resume"):   # python3 -m worker.social_gate pause tiktok
        set_paused(sys.argv[2], sys.argv[1] == "pause")
    print(status())
