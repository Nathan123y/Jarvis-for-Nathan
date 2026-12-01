"""The bots' heavy work runs at macOS "utility" priority, so it only uses CPU the user isn't using.

12-01: the user's Mac lagged while the YouTube upload Chrome (80-180% CPU during an upload) and the clip renders
(ffmpeg, ~100%) ran at full priority. Under a utility QoS clamp they still finish at full speed on an idle Mac, but
anything the user is doing comes first. Children inherit the clamp (Chrome's tab and GPU processes, ffmpeg's threads).
"""
from __future__ import annotations

import shlex
import tempfile
from pathlib import Path

TASKPOLICY = "/usr/sbin/taskpolicy"


def prefix() -> list[str]:
    """Put in front of a command to run it at utility priority (nothing when taskpolicy isn't there)."""
    return [TASKPOLICY, "-c", "utility"] if Path(TASKPOLICY).exists() else []


def wrap(real: str, name: str = "ffmpeg") -> str:
    """A tiny script that runs `real` at utility priority with the same arguments, for code that only takes a path
    to an executable (every ffmpeg call site, and yt-dlp's ffmpeg). Falls back to `real` if it can't be written."""
    pre = prefix()
    if not pre:
        return real
    script = Path(tempfile.gettempdir()) / "jarvis-low-priority" / name
    body = f"#!/bin/sh\nexec {shlex.join(pre)} {shlex.quote(real)} \"$@\"\n"
    try:
        if not script.exists() or script.read_text() != body:
            script.parent.mkdir(parents=True, exist_ok=True)
            tmp = script.with_suffix(".tmp")
            tmp.write_text(body)
            tmp.chmod(0o755)
            tmp.replace(script)
        return str(script)
    except OSError:
        return real
