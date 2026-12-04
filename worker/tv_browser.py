"""TV Browser: today's Google Chrome, shown on the Samsung TV and driven with its remote.

The TV's own Internet app is a 2017 engine (Chrome 63), so Google sends it an old,
stripped-down page, and nothing installed on the TV can change that: every TV app
uses that same engine. So the browsing happens here instead: an up-to-date Chrome
runs hidden on this Mac, and its screen is streamed to the TV.

  http://<this Mac>:8476/        the page the TV opens (old-browser friendly, plain ES5)
  ws  /ws                        JPEG frames down; clicks, scrolls, typing, back/forward up

The TV remote's pointer clicks straight into the page, the on-screen arrows scroll,
and clicking a text box opens the TV keyboard. Chrome starts when the TV connects
and closes after 10 idle minutes (the Mac has 8 GB). No sound comes through, so
videos belong in the TV's YouTube app. Only the TV and this Mac may connect.

Runs as its own process (launchd com.jarvis.tvbrowser): python3 -m worker.tv_browser
"""
from __future__ import annotations

import asyncio
import base64
import json
import re
import subprocess
import time
import urllib.parse
from pathlib import Path
from typing import Optional

from aiohttp import WSMsgType, web

PORT = 8476
BASE = Path(__file__).resolve().parent.parent
PROFILE = BASE / "config" / "tv_browser"
HOME_URL = "https://www.google.com/"
ZOOMS = (1.0, 1.25, 1.5, 1.75, 2.0)
DEFAULT_ZOOM = 1.5
# Chrome draws at this scale (a launch flag; the override alone leaves frames at CSS size), so the
# TV gets full-resolution frames. Zoom only changes the CSS width the page lays out to.
RENDER_SCALE = 1.5
IDLE_CLOSE = 600
KEYS = {"Enter", "Backspace", "Tab", "Escape", "ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight",
        "PageUp", "PageDown", "Space", "Home", "End"}
EDITING_JS = """() => {
  let e = document.activeElement;
  while (e && e.shadowRoot && e.shadowRoot.activeElement) e = e.shadowRoot.activeElement;
  if (!e) return null;
  const tag = e.tagName, t = (e.type || '').toLowerCase();
  const ok = e.isContentEditable || tag === 'TEXTAREA' || (tag === 'INPUT' &&
    !['button','submit','checkbox','radio','range','color','file','image','reset','hidden'].includes(t));
  if (!ok) return null;
  return {value: (e.value !== undefined ? e.value : e.innerText) || '', password: t === 'password'};
}"""


def log(msg: str) -> None:
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def chrome_ua() -> str:
    """A normal desktop Chrome user agent for the installed Chrome (headless says 'HeadlessChrome')."""
    major = "158"
    try:
        out = subprocess.run(["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", "--version"],
                             capture_output=True, text=True, timeout=10).stdout
        m = re.search(r"(\d+)\.\d+", out)
        if m:
            major = m.group(1)
    except (OSError, subprocess.SubprocessError):
        pass
    return (f"Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
            f"Chrome/{major}.0.0.0 Safari/537.36")


def to_url(text: str) -> str:
    """What was typed in the address bar: a site, or a Google search."""
    t = text.strip()
    if re.match(r"^https?://", t, re.I):
        return t
    if " " not in t and re.match(r"^[\w-]+(\.[\w-]+)+(:\d+)?(/.*)?$", t):
        return "https://" + t
    return "https://www.google.com/search?q=" + urllib.parse.quote_plus(t)


# ── who may connect ───────────────────────────────────────────────────────────

_tv = {"ip": None, "at": 0.0}


def allowed(ip: Optional[str]) -> bool:
    if ip in ("127.0.0.1", "::1"):
        return True
    if not ip:
        return False
    if time.time() - _tv["at"] > 60 or ip != _tv["ip"]:
        try:
            from core import samsung_tv
            _tv["ip"] = samsung_tv.host()
        except Exception:
            pass
        _tv["at"] = time.time()
    return ip == _tv["ip"]


# ── the hidden Chrome ─────────────────────────────────────────────────────────

class Client:
    def __init__(self, ws: web.WebSocketResponse):
        self.ws = ws
        self.frame: Optional[bytes] = None
        self.wake = asyncio.Event()
        self.sent = 0

    def push(self, frame: bytes) -> None:
        self.frame = frame          # only the newest frame matters; a slow TV just skips some
        self.wake.set()

    async def pump(self) -> None:
        while not self.ws.closed:
            await self.wake.wait()
            self.wake.clear()
            frame, self.frame = self.frame, None
            if frame is not None and not self.ws.closed:
                try:
                    await self.ws.send_bytes(frame)
                    self.sent += 1
                except (ConnectionResetError, RuntimeError):
                    return

    async def say(self, msg: dict) -> None:
        if not self.ws.closed:
            try:
                await self.ws.send_str(json.dumps(msg))
            except (ConnectionResetError, RuntimeError):
                pass


class Browser:
    def __init__(self):
        self.pw = None
        self.ctx = None
        self.page = None
        self.cdp = None
        self.clients: set[Client] = set()
        self.last_frame: Optional[bytes] = None
        self.size = (1920, 996)          # the TV's screen area, in its CSS pixels
        self.zoom = DEFAULT_ZOOM
        self.last_use = time.time()
        self.lock = asyncio.Lock()

    @property
    def css(self) -> tuple[int, int]:
        return round(self.size[0] / self.zoom), round(self.size[1] / self.zoom)

    async def ensure(self) -> None:
        async with self.lock:
            if self.ctx is not None:
                return
            from playwright.async_api import async_playwright
            PROFILE.mkdir(parents=True, exist_ok=True)
            self.pw = await async_playwright().start()
            self.ctx = await self.pw.chromium.launch_persistent_context(
                str(PROFILE), channel="chrome", headless=True, no_viewport=True,
                user_agent=chrome_ua(), locale="en-US",
                args=["--mute-audio", "--window-size=1920,1080", f"--force-device-scale-factor={RENDER_SCALE}",
                      "--disable-blink-features=AutomationControlled"])
            self.ctx.on("page", lambda p: asyncio.ensure_future(self._adopt(p)))
            page = self.ctx.pages[0] if self.ctx.pages else await self.ctx.new_page()
            await self._attach(page)
            if page.url in ("", "about:blank"):
                await self.go(HOME_URL)
            log("chrome started")

    async def _adopt(self, page) -> None:
        """A link opened a new tab: show that tab instead."""
        if page is not self.page:
            await self._attach(page)

    async def _attach(self, page) -> None:
        if self.cdp is not None:
            try:
                await self.cdp.send("Page.stopScreencast")
                await self.cdp.detach()
            except Exception:
                pass
        self.page = page
        page.on("framenavigated", lambda f: asyncio.ensure_future(self._state()) if f == page.main_frame else None)
        page.on("load", lambda _p: asyncio.ensure_future(self._state()))
        page.on("close", lambda _p: asyncio.ensure_future(self._closed(page)))
        self.cdp = await self.ctx.new_cdp_session(page)
        self.cdp.on("Page.screencastFrame", self._frame)
        await self._apply_size()

    async def _closed(self, page) -> None:
        if page is self.page and self.ctx is not None:
            rest = [p for p in self.ctx.pages if p is not page]
            if rest:
                await self._attach(rest[-1])

    async def _apply_size(self) -> None:
        w, h = self.css
        try:
            await self.cdp.send("Emulation.setDeviceMetricsOverride",
                                {"width": w, "height": h, "deviceScaleFactor": RENDER_SCALE, "mobile": False})
            await self.cdp.send("Page.stopScreencast")
            await self.cdp.send("Page.startScreencast",
                                {"format": "jpeg", "quality": 72, "maxWidth": self.size[0],
                                 "maxHeight": self.size[1], "everyNthFrame": 2})
        except Exception as exc:
            log(f"resize failed: {exc}")

    def _frame(self, params: dict) -> None:
        asyncio.ensure_future(self._ack(params.get("sessionId")))
        try:
            data = base64.b64decode(params.get("data") or "")
        except ValueError:
            return
        self.last_frame = data
        for c in list(self.clients):
            c.push(data)

    async def _ack(self, sid) -> None:
        try:
            await self.cdp.send("Page.screencastFrameAck", {"sessionId": sid})
        except Exception:
            pass

    async def _state(self) -> None:
        if self.page is None:
            return
        try:
            title = await self.page.title()
        except Exception:
            title = ""
        msg = {"t": "state", "url": self.page.url, "title": title, "zoom": self.zoom}
        for c in list(self.clients):
            await c.say(msg)

    async def refresh_frame(self) -> None:
        """Screencast only sends when something repaints; a newly joined TV needs a picture now."""
        try:
            shot = await self.page.screenshot(type="jpeg", quality=72, timeout=8000)
        except Exception:
            return
        self.last_frame = shot
        for c in list(self.clients):
            c.push(shot)

    async def go(self, url: str) -> None:
        try:
            await self.page.goto(url, wait_until="commit", timeout=20000)
        except Exception as exc:
            log(f"goto {url[:80]} failed: {exc}")

    async def editing(self) -> Optional[dict]:
        try:
            return await self.page.evaluate(EDITING_JS)
        except Exception:
            return None

    async def handle(self, client: Client, msg: dict) -> None:
        self.last_use = time.time()
        t = msg.get("t")
        p = self.page
        w, h = self.css
        if t == "hello":
            sw, sh = int(msg.get("w") or 1920), int(msg.get("h") or 996)
            log(f"screen {sw}x{sh}")
            if (sw, sh) != self.size and 640 <= sw <= 4000 and 360 <= sh <= 3000:
                self.size = (sw, sh)
                await self._apply_size()
            if msg.get("q"):
                await self.go(to_url(str(msg["q"])))
            await self._state()
            await self.refresh_frame()
        elif t in ("click", "move"):
            x = min(max(float(msg.get("x", 0)), 0.0), 1.0) * w
            y = min(max(float(msg.get("y", 0)), 0.0), 1.0) * h
            if t == "move":
                await p.mouse.move(x, y)
                return
            await p.mouse.click(x, y)
            await asyncio.sleep(0.35)
            ed = await self.editing()
            await client.say({"t": "edit", **ed} if ed else {"t": "edit", "off": True})
        elif t == "scroll":
            dy = max(-3.0, min(3.0, float(msg.get("dy", 1))))
            await p.mouse.move(w / 2, h / 2)
            await p.mouse.wheel(0, dy * h * 0.7)
        elif t == "text":
            await p.keyboard.press("ControlOrMeta+A")
            v = str(msg.get("v") or "")[:2000]
            if v:
                await p.keyboard.insert_text(v)
            else:
                await p.keyboard.press("Backspace")
            if msg.get("enter"):
                await p.keyboard.press("Enter")
        elif t == "key" and msg.get("k") in KEYS:
            await p.keyboard.press(msg["k"])
        elif t == "nav" and str(msg.get("u") or "").strip():
            await self.go(to_url(str(msg["u"])))
        elif t == "back":
            r = await p.go_back(wait_until="commit", timeout=15000) if p else None
            if r is None and p is not None and len(self.ctx.pages) > 1:
                await p.close()          # nothing to go back to in a tab a link opened: close it
        elif t == "forward":
            await p.go_forward(wait_until="commit", timeout=15000)
        elif t == "reload":
            await p.reload(wait_until="commit", timeout=20000)
        elif t == "home":
            await self.go(HOME_URL)
        elif t == "zoom":
            i = ZOOMS.index(self.zoom) if self.zoom in ZOOMS else 2
            i = max(0, min(len(ZOOMS) - 1, i + (1 if float(msg.get("d", 1)) > 0 else -1)))
            if ZOOMS[i] != self.zoom:
                self.zoom = ZOOMS[i]
                await self._apply_size()
                await self._state()

    async def close(self) -> None:
        async with self.lock:
            try:
                if self.ctx is not None:
                    await self.ctx.close()
                if self.pw is not None:
                    await self.pw.stop()
            except Exception as exc:
                log(f"close: {exc}")
            self.ctx = self.pw = self.page = self.cdp = None
            self.last_frame = None
            log("chrome closed (idle)")

    async def reaper(self) -> None:
        while True:
            await asyncio.sleep(30)
            for c in list(self.clients):
                if c.sent:
                    log(f"streaming: {c.sent} frames sent so far")
            if self.ctx is not None and not self.clients and time.time() - self.last_use > IDLE_CLOSE:
                await self.close()


BROWSER = Browser()


# ── web server ────────────────────────────────────────────────────────────────

async def page_handler(request: web.Request) -> web.StreamResponse:
    if not allowed(request.remote):
        return web.Response(status=403, text="The TV Browser is only for the TV on this network.")
    return web.Response(text=TV_PAGE, content_type="text/html", headers={"Cache-Control": "no-store"})


async def ws_handler(request: web.Request) -> web.StreamResponse:
    if not allowed(request.remote):
        return web.Response(status=403)
    ws = web.WebSocketResponse(heartbeat=20, max_msg_size=1 << 20)
    await ws.prepare(request)
    client = Client(ws)
    try:
        await BROWSER.ensure()
    except Exception as exc:
        log(f"chrome failed to start: {exc}")
        await client.say({"t": "error", "text": "The browser on the Mac didn't start. Try again in a moment."})
        await ws.close()
        return ws
    BROWSER.clients.add(client)
    BROWSER.last_use = time.time()
    pump = asyncio.ensure_future(client.pump())
    if BROWSER.last_frame:
        client.push(BROWSER.last_frame)
    log(f"TV connected ({request.remote})")
    try:
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            try:
                await BROWSER.handle(client, json.loads(msg.data))
            except Exception as exc:          # one bad command never drops the TV
                log(f"command failed: {exc}")
    finally:
        BROWSER.clients.discard(client)
        BROWSER.last_use = time.time()
        pump.cancel()
        log(f"TV disconnected ({client.sent} frames sent)")
    return ws


async def main(port: int = PORT) -> None:
    app = web.Application()
    app.add_routes([web.get("/", page_handler), web.get("/ws", ws_handler)])
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", port).start()
    log(f"TV Browser on port {port}")
    await BROWSER.reaper()


# ── the page the TV runs (Chrome 63: ES5 only, no flex gap, no optional chaining) ──

TV_PAGE = r"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=1920">
<title>Google</title>
<style>
html,body{margin:0;height:100%;background:#000;overflow:hidden;font-family:Arial,Helvetica,sans-serif}
#bar{position:absolute;left:0;right:0;top:0;height:84px;background:#202124;display:flex;align-items:center;padding:0 12px;box-sizing:border-box}
#bar button{height:60px;min-width:76px;margin-right:10px;padding:0 18px;font-size:30px;border:0;border-radius:30px;background:#3c4043;color:#e8eaed}
#bar button:focus,#addr:focus,#edit input:focus,#edit button:focus,.sc:focus{outline:4px solid #8ab4f8}
#addr{flex:1;height:60px;font-size:28px;border-radius:30px;border:0;padding:0 26px;background:#303134;color:#e8eaed;margin:0 10px;min-width:0}
#screen{position:absolute;left:0;right:0;top:84px;bottom:0;background:#fff}
#screen img{position:absolute;left:0;top:0;width:100%;height:100%}
.sc{position:absolute;right:22px;width:110px;height:110px;border-radius:55px;border:0;background:rgba(32,33,36,.72);color:#fff;font-size:54px;line-height:110px;padding:0}
#up{top:34%}#down{top:56%}
#msg{position:absolute;left:0;right:0;top:40%;text-align:center;color:#e8eaed;font-size:40px;display:none}
#edit{position:absolute;left:0;right:0;bottom:0;height:120px;background:#202124;display:none;align-items:center;padding:0 24px;box-sizing:border-box;border-top:3px solid #8ab4f8}
#edit input{flex:1;height:76px;font-size:36px;border-radius:12px;border:0;padding:0 22px;background:#303134;color:#fff;margin-right:14px}
#edit button{height:76px;padding:0 34px;font-size:32px;border:0;border-radius:38px;background:#8ab4f8;color:#202124;margin-left:10px}
</style></head><body>
<div id="bar">
 <button id="b-back" title="Back">&#9664;</button><button id="b-fwd" title="Forward">&#9654;</button>
 <button id="b-reload" title="Reload">&#8635;</button><button id="b-home">Google</button>
 <input id="addr" type="text" placeholder="Search Google or type a web address" autocomplete="off">
 <button id="b-zout">A&#8722;</button><button id="b-zin">A+</button>
</div>
<div id="screen"><img id="i0" alt=""><img id="i1" alt="" style="visibility:hidden">
 <button class="sc" id="up">&#9650;</button><button class="sc" id="down">&#9660;</button>
 <div id="msg">Starting the browser&#8230;</div>
 <div id="edit"><input id="etext" type="text" autocomplete="off"><button id="e-go">Done</button><button id="e-x">&#10005;</button></div>
</div>
<script>
(function(){
var ws=null, imgs=[document.getElementById('i0'),document.getElementById('i1')], front=0, lastUrl=null;
var screenEl=document.getElementById('screen'), msg=document.getElementById('msg');
var addr=document.getElementById('addr'), edit=document.getElementById('edit'), etext=document.getElementById('etext');
var q=(location.search.match(/[?&]q=([^&]*)/)||[])[1];
function $(id){return document.getElementById(id)}
function send(o){if(ws&&ws.readyState===1)ws.send(JSON.stringify(o))}
function show(t){msg.textContent=t;msg.style.display=t?'block':'none'}
function connect(){
  show('Starting the browser…');
  ws=new WebSocket('ws://'+location.host+'/ws'); ws.binaryType='blob';
  ws.onopen=function(){send({t:'hello',w:screenEl.clientWidth,h:screenEl.clientHeight,q:q?decodeURIComponent(q.replace(/\+/g,' ')):''});q=null};
  ws.onmessage=function(e){
    if(typeof e.data==='string'){var m=JSON.parse(e.data);
      if(m.t==='state'){if(document.activeElement!==addr)addr.value=m.url;document.title=m.title||'Google'}
      else if(m.t==='edit'){if(m.off){closeEdit()}else{openEdit(m.value,m.password)}}
      else if(m.t==='error'){show(m.text)}
      return}
    var back=imgs[1-front], url=URL.createObjectURL(e.data);
    back.onload=function(){back.style.visibility='visible';imgs[front].style.visibility='hidden';
      if(lastUrl)URL.revokeObjectURL(lastUrl);lastUrl=url;front=1-front;show('')};
    back.src=url};
  ws.onclose=function(){show('Reconnecting to the Mac…');setTimeout(connect,2000)};
}
function frac(e){var r=screenEl.getBoundingClientRect();return {x:(e.clientX-r.left)/r.width,y:(e.clientY-r.top)/r.height}}
function onImg(e){var f=frac(e);send({t:'click',x:f.x,y:f.y})}
imgs[0].onclick=onImg;imgs[1].onclick=onImg;
var lastMove=0;
screenEl.addEventListener('mousemove',function(e){var n=Date.now();if(n-lastMove<200||e.target.tagName!=='IMG')return;lastMove=n;var f=frac(e);send({t:'move',x:f.x,y:f.y})});
screenEl.addEventListener('wheel',function(e){e.preventDefault();send({t:'scroll',dy:e.deltaY>0?0.5:-0.5})});
$('up').onclick=function(){send({t:'scroll',dy:-1})};
$('down').onclick=function(){send({t:'scroll',dy:1})};
$('b-back').onclick=function(){send({t:'back'})};
$('b-fwd').onclick=function(){send({t:'forward'})};
$('b-reload').onclick=function(){send({t:'reload'})};
$('b-home').onclick=function(){send({t:'home'})};
$('b-zin').onclick=function(){send({t:'zoom',d:1})};
$('b-zout').onclick=function(){send({t:'zoom',d:-1})};
addr.onfocus=function(){addr.select()};
addr.onkeydown=function(e){if(e.keyCode===13){send({t:'nav',u:addr.value});addr.blur()}};
var timer=null;
function openEdit(v,pw){edit.style.display='flex';etext.type=pw?'password':'text';etext.value=v||'';etext.focus()}
function closeEdit(){edit.style.display='none';if(document.activeElement===etext)etext.blur()}
etext.oninput=function(){clearTimeout(timer);timer=setTimeout(function(){send({t:'text',v:etext.value})},300)};
etext.onkeydown=function(e){if(e.keyCode===13){clearTimeout(timer);send({t:'text',v:etext.value,enter:true});closeEdit()}};
$('e-go').onclick=function(){clearTimeout(timer);send({t:'text',v:etext.value,enter:true});closeEdit()};
$('e-x').onclick=closeEdit;
document.addEventListener('keydown',function(e){
  var a=document.activeElement;if(a===addr||a===etext)return;
  if(e.keyCode===33){send({t:'scroll',dy:-1});e.preventDefault()}
  else if(e.keyCode===34){send({t:'scroll',dy:1});e.preventDefault()}
});
connect();
})();
</script></body></html>
"""


if __name__ == "__main__":
    asyncio.run(main())
