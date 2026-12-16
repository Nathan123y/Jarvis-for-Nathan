"""The worker steps aside while someone is using the Mac, and works at full speed while nobody is.

It used to run as a launchd "Background" job all day. macOS keeps those on the four slow cores, behind its own
housekeeping: on 2026-12-16, with nobody at the Mac for two hours and the fast cores idle, Photos' nightly indexing
left a 10 MB clip's preview unfinished after 15 minutes, and YouTube Studio clicks timed out one after another.

Now launchd starts it as a normal job with a nice value (the trading engines and the user's apps always go first) and
this switches the worker and everything it started to the same background state whenever someone is there:
the keyboard or mouse was used in the last IDLE_S, an app keeps the screen on (a film, the TV browser), or the Mac is
on battery. If it can't tell, it stays in the background.
"""
from __future__ import annotations

import ctypes
import os
import re
import subprocess
import threading
from typing import Callable, Optional

IDLE_S = 600.0
POLL_S = 5.0            # how soon it steps aside when someone comes back
PRIO_DARWIN_PROCESS, PRIO_DARWIN_BG = 4, 0x1000


def idle_seconds() -> float:
    """Since the last key press, click or mouse move on this Mac."""
    app = ctypes.CDLL("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
    ask = app.CGEventSourceSecondsSinceLastEventType
    ask.restype, ask.argtypes = ctypes.c_double, [ctypes.c_int32, ctypes.c_uint32]
    return float(ask(1, 0xFFFFFFFF))                       # the hardware's own events, of any kind


def screen_in_use() -> bool:
    """Is an app keeping the screen on (a film, a call, the TV browser)?"""
    out = subprocess.run(["/usr/bin/pmset", "-g", "assertions"], capture_output=True, text=True, timeout=10).stdout
    return not re.search(r"PreventUserIdleDisplaySleep\s+0", out)


def family(pid: int) -> list[int]:
    """The process and everything under it."""
    out = subprocess.run(["/bin/ps", "-axo", "pid=,ppid="], capture_output=True, text=True, timeout=10).stdout
    kids: dict[int, list[int]] = {}
    for line in out.splitlines():
        child, parent = (int(x) for x in line.split())
        kids.setdefault(parent, []).append(child)
    found, todo = [], [pid]
    while todo:
        p = todo.pop()
        found.append(p)
        todo += kids.get(p, [])
    return found


def set_background(pid: int, on: bool) -> bool:
    return ctypes.CDLL(None, use_errno=True).setpriority(PRIO_DARWIN_PROCESS, pid, PRIO_DARWIN_BG if on else 0) == 0


class StepAside:
    def __init__(self, log: Callable[[str], None] = print, *, idle: Callable[[], float] = idle_seconds,
                 screen: Callable[[], bool] = screen_in_use, power: Optional[Callable[[], dict]] = None,
                 family: Callable[[int], list] = family, switch: Callable[[int, bool], bool] = set_background):
        from worker.runtime import read_power
        self.log, self.idle, self.screen, self.power = log, idle, screen, power or read_power
        self.family, self.switch = family, switch
        self.aside: Optional[bool] = None
        self._stop = threading.Event()

    def wanted(self) -> bool:
        """Should it be in the background right now?"""
        try:
            return self.idle() < IDLE_S or not self.power().get("ac") or self.screen()
        except Exception:
            return True

    def check(self) -> bool:
        want = self.wanted()
        if want is not self.aside:
            first, self.aside = self.aside is None, want
            try:
                pids = self.family(os.getpid())
            except Exception:
                pids = [os.getpid()]
            for pid in pids:
                self.switch(pid, want)                     # one that just ended: nothing to switch
            if not (first and want):
                self.log("someone is at the Mac: the worker steps aside" if want else
                         f"nobody at the Mac for {IDLE_S / 60:.0f} min: the worker runs at full speed")
        return want

    def start(self) -> None:
        self.check()                                       # before any crew starts something
        threading.Thread(target=self._run, daemon=True, name="step-aside").start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.wait(POLL_S):
            self.check()
