"""Text formatting for the status messages (same look as the torrent bot dashboard)."""
from __future__ import annotations

import html
import time


def human(n: float | None) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def duration(sec: float) -> str:
    sec = int(max(0, sec))
    d, rem = divmod(sec, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    if d:
        return f"{d}d {h}h {m}m"
    if h:
        return f"{h}h {m}m"
    return f"{m}m {s}s" if m else f"{s}s"


def bar(p: float, width: int = 12) -> str:
    p = min(1.0, max(0.0, p))
    full = int(round(p * width))
    return "█" * full + "░" * (width - full)


def esc(text: str) -> str:
    return html.escape(str(text), quote=False)


def clock() -> str:
    return time.strftime("%H:%M:%S")


HELP = (
    "<b>📥 Downsort</b>: Telegram → your media library\n\n"
    "Forward or send me a movie or an episode. I will:\n"
    "1. name it from the caption, not from the random file name\n"
    "2. look it up on TMDB and sort it into <b>Movies</b> or <b>Series</b>\n"
    "   (<code>Movie (Year)/Movie (Year).mkv</code>, <code>Show/Season 01/Show S01E02.mkv</code>)\n"
    "3. tell Jellyfin about it and fetch subtitles\n\n"
    "While a file downloads you can tap <b>⏸ Pause</b>, <b>🚀 Boost</b> (faster, just this one), "
    "<b>⚡ Only this</b> (pauses the others), <b>🎬 Movie / 📺 Series</b> to fix the type, "
    "or <b>✏️ Rename</b> and send a name such as <code>Fallout S01E05</code> or "
    "<code>Inception 2010</code>. When it finishes I ask which name to use "
    "(TMDB, the message text, or the file name); change that in /settings.\n\n"
    "<b>Commands</b>\n"
    "/status: what is downloading now\n"
    "/pause · /resume: pause or continue every download\n"
    "/settings: downloads at once, speed, naming\n"
    "/update: update to the latest version\n"
    "/organize: tidy the existing movie and series folders (shows the plan first)\n"
    "/undo_organize: put the last tidy back\n"
    "/setup: check the configuration (folders, TMDB, Jellyfin)\n"
    "/cancel: cancel every active download\n"
    "/help: this message"
)
