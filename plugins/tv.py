"""Control the user's Samsung smart TV over the home network: power, volume,
apps, remote buttons, web pages and YouTube videos in its YouTube app.

Searches and websites go to the TV Browser (worker/tv_browser.py): today's Chrome,
hidden on this Mac and streamed to the TV, because the TV's own Internet app is a
2017 engine that Google only sends its old page. If the TV Browser isn't running,
they fall back to the TV's own Internet app.

Talks to the TV through core/samsung_tv.py. The first time, the TV shows an
"Allow Jarvis?" box that the user accepts with the remote; after that it's silent.
"""
from __future__ import annotations

import re
import urllib.parse

PLUGIN = {
    "name": "tv",
    "description": (
        "Control the user's Samsung TV: turn it on or off, volume up/down/mute, open an app "
        "(YouTube, Netflix, Disney+, Prime Video, Spotify...), press remote buttons, search the web "
        "on the TV, open a website on the TV, or play a YouTube video on the TV. Use for 'turn on the "
        "TV', 'TV off', 'put Netflix on the TV', 'turn the TV up', 'search for X on the TV', "
        "'play X on the TV', 'connect to my TV', 'open the browser on the TV'. Searches and websites "
        "show in the TV Browser (up-to-date Chrome from this Mac, worked with the TV remote). Not for the Mac's sound output (that is the "
        "speakers tool) and not for music on the Mac (youtube_music)."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {"type": "STRING",
                       "enum": ["status", "connect", "on", "off", "volume_up", "volume_down", "mute",
                                "app", "search", "open", "play", "key", "browser"],
                       "description": "connect: pair with the TV (first time); app: open an app; "
                                      "search: a Google search shown on the TV; open: a website on the TV; "
                                      "play: find and play a YouTube video on the TV; key: press a remote "
                                      "button; browser: open the TV Browser on Google"},
            "query": {"type": "STRING", "description": "For search/play: what to look for. For open: the "
                                                       "website or URL. For app: the app's name."},
            "steps": {"type": "INTEGER", "description": "For volume_up/volume_down: how many notches (default 3)"},
            "key": {"type": "STRING", "description": "For key: home, back, ok, up, down, left, right, play, "
                                                     "pause, stop, source, channel up, channel down, menu, exit"},
        },
        "required": ["action"],
    },
}

PLUGIN_SETTINGS = {
    "namespace": "tv",
    "title": "Samsung TV",
    "fields": [
        {"key": "host_pinned", "type": "text", "label": "TV IP address (optional)",
         "placeholder": "Leave blank to find it by its MAC address"},
        {"key": "mac", "type": "text", "label": "TV MAC address (for turning it on)",
         "placeholder": "d4:9d:c0:ce:62:4d"},
    ],
}

_KEYS = {
    "home": "KEY_HOME", "back": "KEY_RETURN", "return": "KEY_RETURN", "ok": "KEY_ENTER",
    "enter": "KEY_ENTER", "select": "KEY_ENTER", "up": "KEY_UP", "down": "KEY_DOWN",
    "left": "KEY_LEFT", "right": "KEY_RIGHT", "play": "KEY_PLAY", "pause": "KEY_PAUSE",
    "stop": "KEY_STOP", "source": "KEY_SOURCE", "input": "KEY_SOURCE", "channel up": "KEY_CHUP",
    "channel down": "KEY_CHDOWN", "menu": "KEY_MENU", "settings": "KEY_MENU", "exit": "KEY_EXIT",
    "rewind": "KEY_REWIND", "fast forward": "KEY_FF", "guide": "KEY_GUIDE", "info": "KEY_INFO",
    "mute": "KEY_MUTE",
}


def _ensure_on(tv) -> str | None:
    """Turn the TV on if needed. None when it's on, else what to say."""
    state = tv.power_state()
    if state == "on":
        return None
    if tv.wake() == "on":
        return None
    return ("The TV isn't answering. Turn it on with the remote; to let me turn it on myself, enable "
            "Settings > General > Network > Expert Settings > Power On with Mobile on the TV.")


def _site_url(q: str) -> str:
    q = q.strip()
    if re.match(r"^https?://", q, re.I):
        return q
    if re.match(r"^[\w-]+(\.[\w-]+)+(/.*)?$", q):
        return "https://" + q
    return ""


_YT = re.compile(r"(?:youtube\.com/watch\?(?:.*&)?v=|youtu\.be/|youtube\.com/shorts/)([A-Za-z0-9_-]{11})")


def _yt_id(url: str) -> str | None:
    m = _YT.search(url or "")
    return m.group(1) if m else None


def _google(query: str) -> str:
    return "https://www.google.com/search?q=" + urllib.parse.quote_plus(query) if query else "https://www.google.com/"


def _tv_browser_up() -> bool:
    import urllib.request
    try:
        with urllib.request.urlopen("http://127.0.0.1:8476/", timeout=2) as r:
            return r.status == 200
    except OSError:
        return False


def _tv_browser_url(tv, query: str = "") -> str:
    base = f"http://{tv.local_ip()}:8476/"
    return base + ("?q=" + urllib.parse.quote_plus(query) if query else "")


def _find_youtube(query: str) -> tuple[str, str] | None:
    from actions.web_search import _get_ddgs
    with _get_ddgs()() as d:
        for r in d.videos(query, max_results=10):
            vid = _yt_id(r.get("content", ""))
            if vid:
                return vid, r.get("title", "")
    return None


def run(parameters: dict, player=None, session_memory=None) -> str:
    from core import samsung_tv as tv

    p = parameters or {}
    action = str(p.get("action") or "status").strip().lower()
    query = str(p.get("query") or "").strip()
    try:
        if action == "status":
            state = tv.power_state()
            dev = tv.info() or {}
            name = dev.get("name") or "The TV"
            paired = "connected to me" if tv._cfg().get("token") else "not connected to me yet"
            return f"{name} is {state} and {paired}."

        if action == "connect":
            if tv.power_state() == "off":
                return "Turn the TV on first, then ask me to connect again."
            tv.pair(wait=30)
            return "Connected to your TV. I can turn it on and off, change the volume, open apps and search on it."

        if action == "on":
            state = tv.wake()
            return "The TV is on." if state == "on" else (
                "The TV didn't wake up. Turn it on with the remote; to let me do it, enable Power On "
                "with Mobile in the TV's network settings.")

        if action == "off":
            state = tv.power_off()
            return "TV off." if state == "off" else "The TV is already off."

        if action in ("volume_up", "volume_down", "mute"):
            if tv.power_state() != "on":
                return "The TV is off."
            if action == "mute":
                tv.send_keys(["KEY_MUTE"])
                return "Muted the TV."
            n = max(1, min(int(p.get("steps") or 3), 25))
            key = "KEY_VOLUP" if action == "volume_up" else "KEY_VOLDOWN"
            tv.send_keys([key] * n)
            return f"TV volume {'up' if action == 'volume_up' else 'down'} {n}."

        if action == "key":
            k = _KEYS.get(str(p.get("key") or query).strip().lower())
            if not k:
                return "I don't know that button."
            if tv.power_state() != "on":
                return "The TV is off."
            tv.send_keys([k])
            return "Done."

        if action == "app":
            if not query:
                return "Which app?"
            msg = _ensure_on(tv)
            return msg or tv.launch_app(query)

        if action in ("search", "browser"):
            msg = _ensure_on(tv)
            if msg:
                return msg
            q = query if action == "search" else ""
            url = _tv_browser_url(tv, q) if _tv_browser_up() else _google(q)
            if not tv.open_url(url):
                return "The TV wouldn't open its Internet app."
            return f"Searching {q} on the TV." if q else "Google is open on the TV."

        if action == "open":
            url = _site_url(query) or _google(query)     # a name, not an address: Google it
            if _tv_browser_up():
                url = _tv_browser_url(tv, url)
            msg = _ensure_on(tv)
            if msg:
                return msg
            return "Opening it on the TV." if tv.open_url(url) else "The TV wouldn't open that page."

        if action == "play":
            if not query:
                return "What should I play?"
            hit = _find_youtube(query)
            if not hit:
                return f"I couldn't find a video for {query}."
            msg = _ensure_on(tv)
            if msg:
                return msg
            vid, title = hit
            if tv.play_youtube(vid):
                return f"Playing {title or query} on the TV."
            return "YouTube on the TV wouldn't open the video."

        return "I can't do that with the TV yet."
    except tv.TVError as e:
        return str(e)
    except Exception as e:
        return f"Sir, the TV control failed: {e}"
