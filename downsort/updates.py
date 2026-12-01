"""Startup notice and new-version check (GitHub releases of the project)."""
from __future__ import annotations

import json
import logging
import os
import re

import aiohttp

from . import __version__

log = logging.getLogger("downsort.updates")
REPO = os.environ.get("UPDATE_REPO", "avishai0258/telegram-downsort")


def _parse(v: str) -> tuple[int, ...]:
    nums = re.findall(r"\d+", v or "")
    return tuple(int(n) for n in nums[:3]) or (0,)


def is_newer(latest: str, current: str = __version__) -> bool:
    return _parse(latest) > _parse(current)


async def latest_release(http: aiohttp.ClientSession) -> dict | None:
    """Newest published release: {"version", "url", "notes"} or None."""
    url = f"https://api.github.com/repos/{REPO}/releases/latest"
    try:
        async with http.get(url, headers={"Accept": "application/vnd.github+json",
                                          "User-Agent": "downsort-update-check"},
                            timeout=aiohttp.ClientTimeout(total=20)) as r:
            if r.status != 200:
                return None
            data = await r.json()
    except Exception as e:  # noqa: BLE001
        log.debug("update check failed: %s", e)
        return None
    tag = data.get("tag_name") or ""
    if not tag:
        return None
    notes = (data.get("body") or "").strip()
    return {"version": tag.lstrip("vV"), "url": data.get("html_url") or "",
            "notes": notes[:600]}


class State:
    """Small JSON file in /config that survives restarts."""

    def __init__(self, config_dir: str):
        self.path = os.path.join(config_dir, "state.json")
        try:
            with open(self.path, encoding="utf-8") as f:
                self.data = json.load(f)
        except (OSError, ValueError):
            self.data = {}

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, value) -> None:
        self.data[key] = value
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)
        except OSError as e:
            log.warning("cannot save %s: %s", self.path, e)
