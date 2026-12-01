import errno
import os

import pytest

from downsort import bot


def _cross_disk(monkeypatch):
    def rename(src, dst):
        raise OSError(errno.EXDEV, "Invalid cross-device link")
    monkeypatch.setattr(bot.os, "rename", rename)


def test_move_across_disks_copies_then_deletes(tmp_path, monkeypatch):
    src = tmp_path / "ssd" / "x.part"
    src.parent.mkdir()
    src.write_bytes(os.urandom(20 * 1024 * 1024 + 7))
    data = src.read_bytes()
    dst = tmp_path / "hdd" / "Movie (2020)" / "Movie (2020).mkv"
    _cross_disk(monkeypatch)
    seen = []
    bot._move(str(src), str(dst), len(data), 0, seen.append)
    assert dst.read_bytes() == data
    assert not src.exists()
    assert seen[-1] == len(data)
    assert os.listdir(dst.parent) == ["Movie (2020).mkv"]      # no .downsort-copy left behind


def test_library_full_keeps_the_file(tmp_path, monkeypatch):
    src = tmp_path / "x.part"
    src.write_bytes(b"x" * 1000)
    _cross_disk(monkeypatch)

    class Usage:
        free = 10
    monkeypatch.setattr(bot.shutil, "disk_usage", lambda p: Usage)
    with pytest.raises(bot.LibraryFull):
        bot._move(str(src), str(tmp_path / "lib" / "m.mkv"), 1000, 0)
    assert src.exists()
