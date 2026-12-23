import os

import pytest

from downsort import bot, quality
from downsort.quality import Quality, compare

GB = 1024 ** 3


def test_higher_resolution_wins():
    assert compare(Quality(size=2 * GB, height=1080), Quality(size=4 * GB, height=720))[0] == "better"
    assert compare(Quality(size=4 * GB, height=720), Quality(size=2 * GB, height=1080))[0] == "worse"


def test_camera_recording_always_loses():
    cam = quality.from_text("Venom 2024 1080p HDCAM", Quality(size=3 * GB))
    web = quality.from_text("Venom.2024.720p.WEB-DL", Quality(size=1 * GB))
    assert compare(cam, web)[0] == "worse"
    assert compare(web, cam)[0] == "better"


def test_same_resolution_uses_bitrate_then_source():
    old = Quality(size=2 * GB, height=1080, duration=7200)
    assert compare(Quality(size=6 * GB, height=1080), old)[0] == "better"      # duration taken from the old copy
    assert compare(Quality(size=1 * GB, height=1080), old)[0] == "worse"
    assert compare(Quality(size=int(2.2 * GB), height=1080), old)[0] == "same"
    a = quality.from_text("x 1080p BluRay", Quality(size=2 * GB))
    b = quality.from_text("x 1080p WEBRip", Quality(size=2 * GB))
    assert compare(a, b)[0] == "better"


def test_text_and_frame_sizes():
    assert quality.from_text("Movie.2019.2160p.UHD.Remux").height == 2160
    assert quality.from_text("Movie.2019.2160p.UHD.Remux").source == 6
    assert quality.from_width_height(1920, 800) == 1080          # cropped scope frame is still 1080p
    assert quality.from_width_height(1280, 536) == 720
    assert quality.from_width_height(3840, 1600) == 2160


def _cfg(tmp_path):
    from downsort.config import Config
    return Config(api_id=1, api_hash="x" * 32, bot_token="t", allowed_users={1},
                  movies_dir=str(tmp_path / "Movies"), series_dir=str(tmp_path / "Series"),
                  other_dir=str(tmp_path / "Other"), temp_dir=str(tmp_path / "tmp"))


def test_find_existing_movie_and_episode(tmp_path):
    from downsort import naming
    from downsort.metadata import Match
    b = bot.Bot.__new__(bot.Bot)
    b.cfg = _cfg(tmp_path)
    movie = tmp_path / "Movies" / "Venom (2018)"
    movie.mkdir(parents=True)
    (movie / "Venom (2018).mkv").write_bytes(b"x" * 10)
    (movie / "Venom (2018) - Hebrew Dub.mkv").write_bytes(b"x" * 99)
    job = bot.Job(id="1", chat_id=1, user_id=1, message=None, filename="v.mkv", ext=".mp4", size=5,
                  caption="", is_video=True, parsed=naming.parse("Venom 2018", ""),
                  match=Match(kind="movie", title="Venom", year=2018, tmdb_id=1))
    assert b.find_existing(job).endswith("Venom (2018).mkv")           # the dub is a separate version
    ep = tmp_path / "Series" / "Fallout" / "Season 01"
    ep.mkdir(parents=True)
    (ep / "Fallout S01E05.mkv").write_bytes(b"x")
    s = bot.Job(id="2", chat_id=1, user_id=1, message=None, filename="f.mkv", ext=".mkv", size=5,
                caption="", is_video=True, kind="series", parsed=naming.parse("Fallout S01E05", ""))
    assert b.find_existing(s).endswith("Fallout S01E05.mkv")
    s.parsed = naming.parse("Fallout S01E06", "")
    assert b.find_existing(s) == ""


def test_replace_swaps_and_removes_old_subtitles(tmp_path):
    folder = tmp_path / "Movie (2020)"
    folder.mkdir()
    old = folder / "Movie (2020).mp4"
    old.write_bytes(b"old")
    (folder / "Movie (2020).heb.srt").write_text("1")
    new = tmp_path / "dl.part"
    new.write_bytes(b"new!")
    dst = folder / "Movie (2020).mkv"
    bot._replace(str(new), str(dst), str(old), 4)
    assert sorted(os.listdir(folder)) == ["Movie (2020).mkv"]
    assert dst.read_bytes() == b"new!"


def test_replace_puts_old_copy_back_on_failure(tmp_path, monkeypatch):
    folder = tmp_path / "M"
    folder.mkdir()
    old = folder / "M.mkv"
    old.write_bytes(b"old")

    def boom(*a, **k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(bot, "_move", boom)
    with pytest.raises(OSError):
        bot._replace(str(tmp_path / "x.part"), str(folder / "M.mkv"), str(old), 4)
    assert old.read_bytes() == b"old" and os.listdir(folder) == ["M.mkv"]
