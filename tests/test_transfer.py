import asyncio
import os

from telethon import errors

from downsort import transfer
from downsort.transfer import Control, Progress, download


class FakeMessage:
    media = object()


class FakeClient:
    """Serves `data` like Telegram's getFile, with one FloodWait and one dropped connection."""

    def __init__(self, data: bytes, flood_at: int, drop_at: int):
        self.data, self.flood_at, self.drop_at = data, flood_at, drop_at
        self.requests = 0
        self.max_parallel = 0
        self.open = 0

    async def iter_download(self, media, offset, request_size, limit, file_size):
        self.open += 1
        self.max_parallel = max(self.max_parallel, self.open)
        try:
            for i in range(limit):
                pos = offset + i * request_size
                if pos >= len(self.data):
                    return
                self.requests += 1
                if self.requests == self.flood_at:
                    raise errors.FloodWaitError(request=None, capture=0)
                if self.requests == self.drop_at:
                    raise ConnectionError("dropped")
                await asyncio.sleep(0.001)
                yield self.data[pos:pos + request_size]
        finally:
            self.open -= 1


def test_download_pause_flood_drop_and_boost(tmp_path, monkeypatch):
    monkeypatch.setattr(transfer, "BLOCK", 1024 * 1024)       # small blocks so the test is quick
    monkeypatch.setattr(transfer, "REQUEST", 64 * 1024)
    data = os.urandom(5 * 1024 * 1024 + 12345)
    client = FakeClient(data, flood_at=7, drop_at=20)
    path = str(tmp_path / "f.part")
    floods = []

    async def run():
        ctl = Control(connections=2)
        ctl.running.set()
        prog = Progress(len(data))

        async def on_flood(sec):
            floods.append(sec)
            ctl.running.clear()                                # the scheduler pauses everything
            asyncio.get_running_loop().call_later(0.05, ctl.running.set)

        async def steer():
            while prog.done < len(data) // 3:
                await asyncio.sleep(0.001)
            ctl.running.clear()                                # ⏸ pause
            await asyncio.sleep(0.05)
            ctl.connections = 5                                # 🚀 boost while paused
            ctl.running.set()                                  # ▶️ resume

        orig_sleep = asyncio.sleep

        async def fast_sleep(s, *a):                            # retry back-off without waiting
            await orig_sleep(min(s, 0.01))
        monkeypatch.setattr(transfer.asyncio, "sleep", fast_sleep)
        t = asyncio.create_task(steer())
        await download(client, FakeMessage(), path, len(data), prog, ctl, max_retries=3, on_flood=on_flood)
        await t
        return prog

    prog = asyncio.run(run())
    with open(path, "rb") as f:
        assert f.read() == data                                 # every byte right, one file only
    assert prog.done == len(data)
    assert floods == [0]
    assert client.max_parallel >= 3                             # the boost really added connections
    assert os.listdir(tmp_path) == ["f.part"]
