"""Is the file being sent better than the copy already in the library?

Quality comes from what is known about each side: the resolution (Telegram's video
attributes, ffprobe for files on disk, or "1080p" in the name), the bitrate (size per
second of video) and the release source (Remux > BluRay > WEB-DL > WEBRip > HDTV > CAM).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass

VIDEO_EXT = (".mkv", ".mp4", ".avi", ".m4v", ".mov", ".ts", ".webm", ".wmv", ".mpg", ".mpeg")
SIDECAR_EXT = (".srt", ".ass", ".ssa", ".sub", ".idx", ".vtt", ".nfo", ".sup")

_HEIGHT = [(r"2160p|4k|uhd", 2160), (r"1440p", 1440), (r"1080[pi]|fhd", 1080), (r"720p|\bhd\b", 720),
           (r"576p", 576), (r"480p|\bsd\b", 480), (r"360p", 360)]
_SOURCE = [(r"remux", 6), (r"blu-?ray|bdrip|brrip|bd25|bd50", 5), (r"web-?dl|webdl|amzn|nf\b|dsnp|hmax|atvp", 4),
           (r"webrip|web\b", 3), (r"hdtv|dvdrip|dvd", 2), (r"hdcam|hd-?ts|telesync|\bcam\b|\bts\b|hdtc", 0)]
_TIERS = (360, 480, 576, 720, 1080, 1440, 2160)


@dataclass
class Quality:
    size: int = 0
    height: int | None = None
    duration: float | None = None    # seconds
    source: int | None = None        # rank from _SOURCE, None = unknown

    @property
    def bitrate(self) -> float | None:
        return self.size / self.duration if self.size and self.duration else None

    def label(self) -> str:
        parts = []
        if self.height:
            parts.append("4K" if self.height >= 2000 else f"{self.height}p")
        if self.source is not None:
            parts.append({6: "Remux", 5: "BluRay", 4: "WEB-DL", 3: "WEBRip", 2: "HDTV/DVD", 0: "CAM"}[self.source])
        parts.append(_human(self.size))
        return " · ".join(parts)


def _human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit in ("GB", "TB") else f"{n:.0f} {unit}"
        n /= 1024
    return str(n)


def _tier(h: int) -> int:
    """Round a real frame height to its tier: 1920x800 (cropped scope) is still 1080p."""
    return min(_TIERS, key=lambda t: abs(t - h)) if h < 1000 else (2160 if h > 1500 else 1080 if h > 900 else 720)


def from_text(text: str, q: Quality | None = None) -> Quality:
    q = q or Quality()
    low = (text or "").lower()
    if q.height is None:
        q.height = next((h for pat, h in _HEIGHT if re.search(pat, low)), None)
    if q.source is None:
        q.source = next((r for pat, r in _SOURCE if re.search(pat, low)), None)
    return q


def from_width_height(w: int | None, h: int | None) -> int | None:
    if not h:
        return None
    if w and w >= 3200:
        return 2160
    if w and w >= 1800:       # 1920x800 and similar crops
        return 1080
    if w and w >= 1200:
        return 720
    return _tier(h)


def from_telegram(msg, size: int, name: str, caption: str) -> Quality:
    q = Quality(size=size)
    doc = getattr(getattr(msg, "media", None), "document", None)
    for a in getattr(doc, "attributes", None) or []:
        if type(a).__name__ == "DocumentAttributeVideo":
            q.height = from_width_height(getattr(a, "w", 0), getattr(a, "h", 0))
            q.duration = float(getattr(a, "duration", 0) or 0) or None
    return from_text(f"{name} {caption}", q)


def probe(path: str) -> Quality:
    """What ffprobe says about a file in the library (falls back to its name)."""
    q = Quality(size=_size(path))
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                              "-show_entries", "stream=width,height:format=duration", "-of", "json", path],
                             capture_output=True, text=True, timeout=30).stdout
        data = json.loads(out or "{}")
        st = (data.get("streams") or [{}])[0]
        q.height = from_width_height(st.get("width"), st.get("height"))
        dur = float((data.get("format") or {}).get("duration") or 0)
        q.duration = dur or None
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return from_text(os.path.basename(path), q)


def _size(path: str) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def compare(new: Quality, old: Quality) -> tuple[str, str]:
    """('better' | 'worse' | 'same', reason). The same movie, so sizes and durations are comparable."""
    # a camera recording loses to anything that is not one, whatever its resolution
    if new.source == 0 and old.source not in (0, None):
        return "worse", "it is a camera recording (CAM)"
    if old.source == 0 and new.source not in (0, None):
        return "better", "the copy you have is a camera recording (CAM)"
    if new.height and old.height and new.height != old.height:
        hi = new.height > old.height
        return ("better" if hi else "worse"), f"{'higher' if hi else 'lower'} resolution"
    # same resolution (or unknown): compare how much picture per second each one carries
    nb = new.bitrate or (new.size / old.duration if new.size and old.duration else None)
    ob = old.bitrate or (old.size / new.duration if old.size and new.duration else None)
    ratio = (nb / ob) if nb and ob else (new.size / old.size if new.size and old.size else None)
    if ratio is not None and ratio >= 1.3:
        return "better", f"{ratio:.1f}× the bitrate at the same resolution"
    if ratio is not None and ratio <= 0.77:
        return "worse", "a lower bitrate"
    if new.source is not None and old.source is not None and new.source != old.source:
        hi = new.source > old.source
        return ("better" if hi else "worse"), f"a {'better' if hi else 'weaker'} source"
    return "same", "about the same quality"


def sidecars(video: str) -> list[str]:
    """Subtitles and info files that belong to a video (same name stem)."""
    folder, base = os.path.split(video)
    stem = os.path.splitext(base)[0]
    try:
        names = os.listdir(folder)
    except OSError:
        return []
    return [os.path.join(folder, n) for n in names
            if n != base and n.startswith(stem) and os.path.splitext(n)[1].lower() in SIDECAR_EXT]
