"""Talk to the user's Samsung smart TV (Tizen) on the home network.

The TV speaks Samsung's local remote-control protocol:
  REST       http://TV:8001/api/v2/                  device info and PowerState (on / standby)
  WebSocket  wss://TV:8002/api/v2/channels/samsung.remote.control?name=<b64>&token=<t>
             frames are {"method": ..., "params": ...}:
               ms.remote.control  SendRemoteKey  {"Cmd": "Click", "DataOfCmd": "KEY_VOLUP", ...}
               ms.channel.emit    ed.apps.launch {"appId", "action_type": DEEP_LINK|NATIVE_LAUNCH, "metaTag"}
               ms.channel.emit    ed.installedApp.get
  The first connection puts an "Allow Jarvis?" prompt on the TV. Once allowed, the
  TV hands back a token (in ms.channel.connect) that is kept in plugin_config["tv"]
  so later connections go through silently.
  Power on from off is a Wake-on-LAN packet to the TV's MAC; from standby it is KEY_POWER.

Run `python3 -m core.samsung_tv status|pair|apps|key KEY_HOME|open URL` to try it by hand.
"""
from __future__ import annotations

import base64
import json
import re
import socket
import ssl
import subprocess
import time
import urllib.request
from typing import Optional

from memory.config_manager import get_plugin_config, save_plugin_config

NS = "tv"
CLIENT_NAME = "Jarvis"
# Found on the home network on 2026-12-04 (hostname "tizen", Samsung MAC prefix).
DEFAULT_HOST = "192.168.10.61"
DEFAULT_MAC = "d4:9d:c0:ce:62:4d"

BROWSER_ID = "org.tizen.browser"
YOUTUBE_ID = "111299001912"
# Store ids that are the same on every Tizen TV. Anything else is looked up in
# the TV's own installed-app list by name.
KNOWN_APPS = {
    "youtube": YOUTUBE_ID,
    "netflix": "3201907018807",
    "disney": "3201901017640",
    "disney+": "3201901017640",
    "prime video": "3201910019365",
    "amazon prime": "3201910019365",
    "spotify": "3201606009684",
    "apple tv": "3201807016597",
    "internet": BROWSER_ID,
    "browser": BROWSER_ID,
}


class TVError(Exception):
    """Something went wrong talking to the TV; the message is fit to say aloud."""


class TVOff(TVError):
    pass


class NotAllowed(TVError):
    pass


# ── where the TV is ───────────────────────────────────────────────────────────

def _cfg() -> dict:
    return get_plugin_config(NS)


def mac() -> str:
    return str(_cfg().get("mac") or DEFAULT_MAC).strip().lower()


def _norm_mac(m: str) -> str:
    try:
        return ":".join(f"{int(p, 16):02x}" for p in m.split(":"))
    except ValueError:
        return m.lower()


def _arp_host(want_mac: str) -> Optional[str]:
    """The IP the Mac last saw for this MAC (macOS prints 'd4:9d:c0:...' without leading zeros)."""
    try:
        out = subprocess.run(["arp", "-an"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    for line in out.splitlines():
        m = re.search(r"\((\d+\.\d+\.\d+\.\d+)\) at ([0-9a-f:]+)", line, re.I)
        if m and _norm_mac(m.group(2)) == _norm_mac(want_mac):
            return m.group(1)
    return None


def _ssdp_host(timeout: float = 2.0) -> Optional[str]:
    """Ask the network for a Samsung remote-control receiver (works while the TV is on)."""
    msg = ("M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nMAN: \"ssdp:discover\"\r\n"
           "MX: 1\r\nST: urn:samsung.com:device:RemoteControlReceiver:1\r\n\r\n").encode()
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    s.settimeout(timeout)
    try:
        s.sendto(msg, ("239.255.255.250", 1900))
        end = time.time() + timeout
        while time.time() < end:
            try:
                _data, addr = s.recvfrom(4096)
            except socket.timeout:
                break
            return addr[0]
    except OSError:
        return None
    finally:
        s.close()
    return None


def host() -> str:
    """The TV's IP: the pinned one from settings, else wherever its MAC is, else the last known one."""
    cfg = _cfg()
    if cfg.get("host_pinned"):
        return str(cfg["host_pinned"]).strip()
    found = _arp_host(mac())
    if found:
        if found != cfg.get("host"):
            save_plugin_config(NS, {"host": found})
        return found
    return str(cfg.get("host") or DEFAULT_HOST)


def rediscover() -> Optional[str]:
    """Look for the TV again (after an IP change). Saves and returns the new IP."""
    found = _ssdp_host() or _arp_host(mac())
    if found:
        save_plugin_config(NS, {"host": found})
    return found


def local_ip(toward: Optional[str] = None) -> str:
    """This Mac's address on the TV's network (what the TV must use to reach a page served here)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((toward or host(), 9))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


# ── state ─────────────────────────────────────────────────────────────────────

def info(timeout: float = 2.0, h: Optional[str] = None) -> Optional[dict]:
    """The TV's /api/v2/ device block, or None when it can't be reached (off, or unplugged)."""
    try:
        with urllib.request.urlopen(f"http://{h or host()}:8001/api/v2/", timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
    except (OSError, ValueError):
        return None
    dev = data.get("device") if isinstance(data, dict) else None
    out = dict(dev) if isinstance(dev, dict) else {}
    out.setdefault("name", data.get("name") if isinstance(data, dict) else None)
    return out


def power_state(timeout: float = 2.0) -> str:
    """'on', 'standby' (screen off, network still up) or 'off' (not answering)."""
    dev = info(timeout)
    if dev is None:
        return "off"
    state = str(dev.get("PowerState") or "on").lower()
    return "standby" if state == "standby" else "on"


# ── the remote-control socket ─────────────────────────────────────────────────

def _no_verify_ctx() -> ssl.SSLContext:
    # The TV presents a self-signed certificate; it is on the home LAN.
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


class Session:
    """One open remote-control connection. Use as a context manager."""

    def __init__(self, wait_for_allow: float = 8.0):
        self.host = host()
        self.wait = wait_for_allow
        self.ws = None

    def __enter__(self) -> "Session":
        from websockets.sync.client import connect
        name = base64.b64encode(CLIENT_NAME.encode()).decode()
        token = str(_cfg().get("token") or "")
        tries = [f"wss://{self.host}:8002/api/v2/channels/samsung.remote.control?name={name}"
                 + (f"&token={token}" if token else ""),
                 # TVs from before 2018 only speak plain ws on 8001, without tokens.
                 f"ws://{self.host}:8001/api/v2/channels/samsung.remote.control?name={name}"]
        last: Exception | None = None
        for url in tries:
            try:
                self.ws = connect(url, ssl=_no_verify_ctx() if url.startswith("wss") else None,
                                  open_timeout=5, ping_interval=None, close_timeout=2,
                                  max_size=8 * 1024 * 1024, proxy=None)
            except Exception as exc:   # refused, timed out, TLS: try the next door
                last = exc
                continue
            self._handshake()
            return self
        if power_state(1.5) == "off":
            raise TVOff("The TV is off or not on the network.")
        raise TVError(f"I couldn't open the TV's remote connection ({last}).")

    def _handshake(self) -> None:
        end = time.time() + self.wait
        while time.time() < end:
            try:
                msg = json.loads(self.ws.recv(timeout=max(0.1, end - time.time())))
            except TimeoutError:
                break
            except Exception as exc:
                raise TVError(f"The TV closed the connection ({exc}).") from exc
            event = msg.get("event")
            if event == "ms.channel.connect":
                tok = (msg.get("data") or {}).get("token")
                if tok and str(tok) != str(_cfg().get("token") or ""):
                    save_plugin_config(NS, {"token": str(tok), "paired_at": time.strftime("%Y-%m-%d %H:%M")})
                return
            if event in ("ms.channel.unauthorized", "ms.channel.timeOut"):
                self.close()
                raise NotAllowed("The TV didn't allow me in. When the 'Allow Jarvis' box shows on the "
                                 "TV, choose Allow with the remote.")
        self.close()
        raise NotAllowed("The TV is asking whether to allow Jarvis. Choose Allow on the TV with the "
                         "remote, then ask me again.")

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        if self.ws is not None:
            try:
                self.ws.close()
            except Exception:
                pass
            self.ws = None

    def _send(self, method: str, params: dict) -> None:
        self.ws.send(json.dumps({"method": method, "params": params}))

    def key(self, key: str, cmd: str = "Click") -> None:
        self._send("ms.remote.control", {"Cmd": cmd, "DataOfCmd": key, "Option": "false",
                                         "TypeOfRemote": "SendRemoteKey"})

    def keys(self, keys: list[str], gap: float = 0.25) -> None:
        for k in keys:
            self.key(k)
            time.sleep(gap)

    def _wait_event(self, name: str, timeout: float) -> Optional[dict]:
        end = time.time() + timeout
        while time.time() < end:
            try:
                msg = json.loads(self.ws.recv(timeout=max(0.1, end - time.time())))
            except (TimeoutError, ValueError):
                return None
            except Exception:
                return None
            if msg.get("event") == name:
                return msg
        return None

    def launch(self, app_id: str, action_type: str = "DEEP_LINK", meta: str = "") -> bool:
        """Start an app. True when the TV confirmed it (code 200), False when it refused."""
        self._send("ms.channel.emit", {"event": "ed.apps.launch", "to": "host",
                                       "data": {"appId": app_id, "action_type": action_type,
                                                "metaTag": meta}})
        reply = self._wait_event("ed.apps.launch", 4.0)
        if reply is None:
            return True          # some models launch without answering
        return str(reply.get("data")) in ("200", "None", "")

    def installed_apps(self) -> list[dict]:
        self._send("ms.channel.emit", {"event": "ed.installedApp.get", "to": "host"})
        reply = self._wait_event("ed.installedApp.get", 6.0)
        data = (reply or {}).get("data") or {}
        apps = data.get("data") if isinstance(data, dict) else None
        return [a for a in (apps or []) if isinstance(a, dict) and a.get("appId")]


# ── what Jarvis asks for ──────────────────────────────────────────────────────

def pair(wait: float = 30.0) -> str:
    """Connect and wait for the user to press Allow on the TV."""
    with Session(wait_for_allow=wait):
        pass
    return "Connected to the TV."


def send_keys(keys: list[str]) -> None:
    with Session() as s:
        s.keys(keys)


def wake(wait: float = 20.0) -> str:
    """Turn the TV on. Returns 'on' once it answers, else the state it ended in."""
    state = power_state()
    if state == "on":
        return "on"
    if state == "standby":
        try:
            send_keys(["KEY_POWER"])
        except TVError:
            pass
    _wol(mac())
    end = time.time() + wait
    while time.time() < end:
        time.sleep(1.5)
        state = power_state(1.5)
        if state == "on":
            return "on"
    return state


def _wol(target_mac: str) -> None:
    raw = bytes.fromhex(_norm_mac(target_mac).replace(":", ""))
    packet = b"\xff" * 6 + raw * 16
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    try:
        h = host()
        subnet_bcast = ".".join(h.split(".")[:3] + ["255"])
        for addr in ("255.255.255.255", subnet_bcast):
            for port in (9, 7):
                try:
                    s.sendto(packet, (addr, port))
                except OSError:
                    pass
    finally:
        s.close()


def power_off() -> str:
    state = power_state()
    if state != "on":
        return state
    send_keys(["KEY_POWER"])
    return "off"


def apps(refresh: bool = False) -> list[dict]:
    """The TV's installed apps [{appId, name}], cached in settings for a day."""
    cfg = _cfg()
    cached = cfg.get("apps")
    if not refresh and isinstance(cached, list) and cached and time.time() - float(cfg.get("apps_at") or 0) < 86400:
        return cached
    with Session() as s:
        found = s.installed_apps()
    slim = [{"appId": a["appId"], "name": a.get("name", "")} for a in found]
    if slim:
        save_plugin_config(NS, {"apps": slim, "apps_at": time.time()})
    return slim or (cached if isinstance(cached, list) else [])


def find_app(name: str) -> Optional[tuple[str, str]]:
    """(appId, display name) for a spoken app name, from the TV's list first, then the known ids."""
    want = re.sub(r"[^a-z0-9+ ]", "", name.lower()).strip()
    if not want:
        return None
    try:
        listed = apps()
    except TVError:
        listed = []
    best = None
    for a in listed:
        n = re.sub(r"[^a-z0-9+ ]", "", str(a.get("name", "")).lower()).strip()
        if not n:
            continue
        if n == want:
            return a["appId"], a.get("name", name)
        if want in n or n in want:
            best = best or (a["appId"], a.get("name", name))
    if best:
        return best
    for k, app_id in KNOWN_APPS.items():
        if k == want or k in want:
            return app_id, k.title()
    return None


def launch_app(name: str) -> str:
    hit = find_app(name)
    if not hit:
        return f"I don't see an app called {name} on the TV."
    app_id, label = hit
    with Session() as s:
        ok = s.launch(app_id, "DEEP_LINK") or s.launch(app_id, "NATIVE_LAUNCH")
    return f"Opening {label} on the TV." if ok else f"The TV wouldn't open {label}."


def open_url(url: str) -> bool:
    """Show a web page in the TV's Internet app."""
    browser = None
    try:
        hit = find_app("internet")
        browser = hit[0] if hit else None
    except TVError:
        pass
    with Session() as s:
        if s.launch(BROWSER_ID, "NATIVE_LAUNCH", url):
            return True
        if browser and browser != BROWSER_ID:
            return s.launch(browser, "NATIVE_LAUNCH", url) or s.launch(browser, "DEEP_LINK", url)
    return False


def play_youtube(video_id: str) -> bool:
    """Play a video in the TV's YouTube app (not the browser)."""
    with Session() as s:
        return s.launch(YOUTUBE_ID, "DEEP_LINK", f"v={video_id}")


if __name__ == "__main__":
    import sys
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    arg = " ".join(sys.argv[2:])
    try:
        if cmd == "status":
            print("host", host(), "state", power_state(), json.dumps(info() or {}, indent=1)[:1500])
        elif cmd == "pair":
            print(pair())
        elif cmd == "apps":
            for a in apps(refresh=True):
                print(a["appId"], a.get("name"))
        elif cmd == "key":
            send_keys(arg.split())
        elif cmd == "open":
            print(open_url(arg))
        elif cmd == "app":
            print(launch_app(arg))
        elif cmd == "wake":
            print(wake())
        elif cmd == "off":
            print(power_off())
        elif cmd == "find":
            print(rediscover())
    except TVError as e:
        print("TV:", e)
