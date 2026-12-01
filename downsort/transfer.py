"""Download a Telegram file over several connections, with pause, resume and live speed changes.

The file is split into 8 MB blocks that a small pool of workers pulls from a shared queue.
Everything goes into ONE pre-sized file per download, so a pause, a timeout or a Telegram
rate limit never leaves extra files behind: an unfinished block simply goes back to the
queue and continues from where it stopped.

`Control` is how the bot steers a running download:
  * ctl.running (asyncio.Event): cleared = paused. Workers stop at the next 512 KB chunk.
  * ctl.connections: how many workers may run. Changing it takes effect within a second
    (the 🚀 Boost button), without restarting the download.
"""
from __future__ import annotations

import asyncio
import collections
import logging
import os
import time

from telethon import TelegramClient, errors

log = logging.getLogger("downsort.transfer")

REQUEST = 512 * 1024          # bytes per getFile request (Telegram maximum)
BLOCK = 8 * 1024 * 1024       # unit of work; a multiple of 1 MB so every offset stays aligned


class Progress:
    def __init__(self, total: int):
        self.total = total
        self.done = 0
        self.started = time.monotonic()
        self.paused_for = 0.0
        self._paused_at: float | None = None
        self._samples: list[tuple[float, int]] = []
        self.retries = 0
        self.note = ""  # e.g. "Telegram asked to wait 12s"

    def add(self, n: int) -> None:
        self.done += n

    def pause(self, paused: bool) -> None:
        now = time.monotonic()
        if paused and self._paused_at is None:
            self._paused_at = now
        elif not paused and self._paused_at is not None:
            self.paused_for += now - self._paused_at
            self._paused_at = None
            self._samples.clear()

    def speed(self) -> float:
        if self._paused_at is not None:
            return 0.0
        now = time.monotonic()
        self._samples.append((now, self.done))
        self._samples = [s for s in self._samples if now - s[0] <= 10]
        t0, d0 = self._samples[0]
        if now - t0 < 1:
            active = max(0.001, self.elapsed())
            return self.done / active
        return (self.done - d0) / (now - t0)

    def elapsed(self) -> float:
        """Time spent actually downloading (pauses not counted)."""
        now = time.monotonic()
        paused = self.paused_for + (now - self._paused_at if self._paused_at is not None else 0)
        return now - self.started - paused


class Control:
    def __init__(self, connections: int = 2):
        self.connections = connections
        self.running = asyncio.Event()


class _Paused(Exception):
    pass


async def download(client: TelegramClient, message, path: str, size: int, progress: Progress,
                   ctl: Control, *, max_retries: int = 5, refetch=None, on_flood=None) -> None:
    """Write the message's file to `path` (created once, reused on resume).

    `refetch()` returns a fresh copy of the message (Telegram expires file references during
    long downloads). `on_flood(seconds)` is awaited when Telegram asks to slow down; the bot
    uses it to pause every download at once instead of letting each one hammer Telegram."""
    if size <= 0:
        await ctl.running.wait()
        await client.download_media(message, file=path)
        return

    if not os.path.exists(path) or os.path.getsize(path) != size:
        with open(path, "wb") as f:
            f.truncate(size)

    todo = collections.deque((s, min(size, s + BLOCK)) for s in range(0, size, BLOCK))
    state = {"message": message, "failures": 0}
    lock = asyncio.Lock()   # one refetch at a time

    async def fetch_block(f, start: int, end: int) -> None:
        got = 0
        try:
            n_requests = -(-(end - start) // REQUEST)
            async for chunk in client.iter_download(state["message"].media, offset=start,
                                                    request_size=REQUEST, limit=n_requests,
                                                    file_size=size):
                if not ctl.running.is_set():
                    raise _Paused
                chunk = chunk[: end - start - got]
                f.seek(start + got)
                f.write(chunk)
                got += len(chunk)
                progress.add(len(chunk))
                if got >= end - start:
                    break
            if got < end - start:
                raise ConnectionError(f"Telegram ended the block early at {start + got}")
        except BaseException:
            if got < end - start:
                todo.appendleft((start + got, end))   # resume the rest of this block later
            raise

    async def worker(idx: int) -> None:
        with open(path, "r+b") as f:
            while todo:
                if idx >= ctl.connections:
                    return                       # connections were lowered: this worker retires
                if not ctl.running.is_set():
                    progress.pause(True)
                    await ctl.running.wait()
                    progress.pause(False)
                    continue
                start, end = todo.popleft()
                try:
                    await fetch_block(f, start, end)
                    state["failures"] = 0
                    progress.note = ""
                except _Paused:
                    continue
                except errors.FloodWaitError as e:
                    progress.retries += 1
                    progress.note = f"Telegram asked to slow down: waiting {e.seconds}s"
                    log.warning("FloodWait %ss", e.seconds)
                    if on_flood:
                        await on_flood(e.seconds)    # pauses everything; we wait on ctl.running
                    else:
                        await asyncio.sleep(e.seconds + 1)
                except (errors.FileReferenceExpiredError, errors.FilerefUpgradeNeededError):
                    if refetch is None:
                        raise
                    async with lock:
                        state["message"] = await refetch()
                except (asyncio.TimeoutError, TimeoutError, ConnectionError, OSError,
                        errors.ServerError, errors.TimedOutError) as e:
                    if isinstance(e, OSError) and e.errno == 28:   # disk full: retrying cannot help
                        raise
                    state["failures"] += 1
                    progress.retries += 1
                    if state["failures"] > max_retries:
                        raise
                    wait = min(60, 2 ** state["failures"])
                    progress.note = f"connection problem, retry {state['failures']}/{max_retries} in {wait}s"
                    log.warning("block %s: %s, retry in %ss", start, e, wait)
                    await asyncio.sleep(wait)

    workers: dict[int, asyncio.Task] = {}
    try:
        while True:
            for idx, t in list(workers.items()):
                if t.done():
                    del workers[idx]
                    t.result()          # re-raises a worker's fatal error
            if not todo and not workers:
                break
            for idx in range(ctl.connections):
                if idx not in workers and todo:
                    workers[idx] = asyncio.create_task(worker(idx))
            done, _ = await asyncio.wait(list(workers.values()) or [asyncio.create_task(asyncio.sleep(0.5))],
                                         timeout=0.5, return_when=asyncio.FIRST_COMPLETED)
    except BaseException:
        for t in workers.values():
            t.cancel()
        await asyncio.gather(*workers.values(), return_exceptions=True)
        raise

    got = os.path.getsize(path)
    if progress.done < size:
        raise IOError(f"download stopped at {progress.done} of {size} bytes")
    if got != size:
        raise IOError(f"file on disk is {got} bytes, expected {size}")
