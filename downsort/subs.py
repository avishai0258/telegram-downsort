"""Find subtitle files next to a video and align them to the audio with ffsubsync."""
from __future__ import annotations

import asyncio
import logging
import os
import shutil

from .naming import SUB_EXT

log = logging.getLogger("downsort.subs")


def available() -> bool:
    return bool(shutil.which("ffsubsync") and shutil.which("ffmpeg"))


def subtitle_files(video_path: str) -> set[str]:
    folder = os.path.dirname(video_path)
    stem = os.path.splitext(os.path.basename(video_path))[0]
    try:
        names = os.listdir(folder)
    except OSError:
        return set()
    return {os.path.join(folder, n) for n in names
            if n.startswith(stem) and os.path.splitext(n)[1].lower() in SUB_EXT}


async def sync(video_path: str, sub_path: str, timeout: int = 900) -> tuple[bool, str]:
    """Align `sub_path` to `video_path` in place. Returns (ok, short message)."""
    if not available():
        return False, "ffsubsync not installed"
    tmp = sub_path + ".synced" + os.path.splitext(sub_path)[1]
    proc = await asyncio.create_subprocess_exec(
        "ffsubsync", video_path, "-i", sub_path, "-o", tmp, "--max-offset-seconds", "600",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return False, "ffsubsync timed out"
    text = out.decode("utf-8", "replace")
    if proc.returncode != 0 or not os.path.exists(tmp):
        log.warning("ffsubsync failed for %s: %s", sub_path, text[-500:])
        return False, "sync failed, kept the original timing"
    os.replace(tmp, sub_path)
    offset = ""
    for line in text.splitlines():
        if "offset seconds" in line:
            offset = line.rsplit(":", 1)[-1].strip()
    return True, f"synced (offset {offset}s)" if offset else "synced"
