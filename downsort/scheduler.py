"""Which downloads run right now, and how fast.

Rules, in order:
  * Telegram asked us to slow down (FloodWait) -> nothing runs until the wait is over, and
    for the next 30 minutes every download is limited to the gentle speed. One pause for
    everybody instead of each download retrying on its own.
  * "Pause all" -> nothing runs. A download paused with its own ⏸ button stays paused.
  * "Only this one" (⚡) -> just that download runs, boosted.
  * Otherwise the first MAX_PARALLEL downloads run, boosted ones first, then oldest first.
"""
from __future__ import annotations

import time
from dataclasses import dataclass

from .config import BOOST_CONNECTIONS, MODES

COOLDOWN = 30 * 60


@dataclass
class Slot:
    """What the scheduler needs to know about one download."""
    id: str
    seq: int
    boost: bool = False
    paused: bool = False


@dataclass
class Settings:
    parallel: int = 2
    mode: str = "gentle"


class Scheduler:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.paused_all = False
        self.only: str | None = None
        self.flood_until = 0.0
        self.cooldown_until = 0.0
        self.floods = 0

    # ---------------------------------------------------------------- Telegram limits
    def flood(self, seconds: int, now: float | None = None) -> float:
        """Register a FloodWait; returns how long everything pauses."""
        now = time.monotonic() if now is None else now
        wait = seconds + 2
        self.flood_until = max(self.flood_until, now + wait)
        self.cooldown_until = max(self.cooldown_until, self.flood_until + COOLDOWN)
        self.floods += 1
        return self.flood_until - now

    def flooded(self, now: float | None = None) -> float:
        """Seconds left in the current Telegram pause (0 = none)."""
        now = time.monotonic() if now is None else now
        return max(0.0, self.flood_until - now)

    # ---------------------------------------------------------------- planning
    def connections_for(self, slot: Slot, now: float | None = None) -> int:
        now = time.monotonic() if now is None else now
        base = MODES.get(self.settings.mode, MODES["gentle"])
        n = BOOST_CONNECTIONS if (slot.boost or slot.id == self.only) else base
        if now < self.cooldown_until:          # recently rate-limited: stay gentle for a while
            n = min(n, MODES["gentle"])
        return max(1, n)

    def plan(self, slots: list[Slot], now: float | None = None) -> dict[str, int]:
        """id -> connections for every download that may run now (missing = must wait)."""
        now = time.monotonic() if now is None else now
        if self.paused_all or now < self.flood_until:
            return {}
        cands = [s for s in slots if not s.paused]
        if self.only:
            cands = [s for s in cands if s.id == self.only]
            limit = 1
        else:
            limit = max(1, self.settings.parallel)
        cands.sort(key=lambda s: (not s.boost, s.seq))
        return {s.id: self.connections_for(s, now) for s in cands[:limit]}
