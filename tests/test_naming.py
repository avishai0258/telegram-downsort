from downsort import naming
import pytest

from downsort.naming import episode_relpath, movie_relpath, parse

CASES = [
    # caption, filename, title, year, season, episode
    ("1080p BluRay 2003 נתי מדיה חזרזיר מדובב", "abc123.mkv", "חזרזיר", 2003, None, None),
    ("🎬 האשליה 2 (2016)\nאיכות: 1080p\nגודל: 2.1GB\n@moviesil", "x.mp4", "האשליה 2", 2016, None, None),
    ("", "The.Dark.Knight.2008.1080p.BluRay.x264-YTS.mkv", "The Dark Knight", 2008, None, None),
    ("הבית של הדרקון עונה 2 פרק 3", "hod.mkv", "הבית של הדרקון", None, 2, 3),
    ("House of the Dragon S02E03 1080p WEB-DL", "file.mkv", "House of the Dragon", None, 2, 3),
    ("פאלאוט | ע1 פ5 | מתורגם", "f.mp4", "פאלאוט", None, 1, 5),
    ("The Office 3x07", "o.avi", "The Office", None, 3, 7),
    ("1917 (2019) 1080p", "a.mkv", "1917", 2019, None, None),
    ("2012", "a.mkv", "2012", None, None, None),
    ("ז.מ משימה בלתי אפשרית 8 1080p WEB", "q.mkv", "משימה בלתי אפשרית 8", None, None, None),
    ("Breaking Bad - Season 1 Episode 4", "b.mkv", "Breaking Bad", None, 1, 4),
    ("#הישרדות פרק 12", "s.mp4", "הישרדות", None, 1, 12),
    ("The Last of Us S01E01-E02", "a.mkv", "The Last of Us", None, 1, 1),
    ("Johnny English (2003) 1080p AAC", "j.mkv", "Johnny English", 2003, None, None),
]


@pytest.mark.parametrize("caption,filename,title,year,season,episode", CASES)
def test_parse(caption, filename, title, year, season, episode):
    p = parse(caption, filename)
    assert (p.title, p.year, p.season, p.episode) == (title, year, season, episode), p


def test_dubbed():
    assert parse("חזרזיר מדובב 2003", "a.mkv").dubbed
    assert not parse("Piglet 2003", "a.mkv").dubbed


def test_paths():
    assert movie_relpath("Piglet's Big Movie", 2003, ".mkv") == \
        "Piglet's Big Movie (2003)/Piglet's Big Movie (2003).mkv"
    assert episode_relpath("House of the Dragon", 2, 3, ".mkv") == \
        "House of the Dragon/Season 02/House of the Dragon S02E03.mkv"
    assert movie_relpath("Mission: Impossible", 1996, ".mp4") == \
        "Mission - Impossible (1996)/Mission - Impossible (1996).mp4"
    assert episode_relpath("X", 1, 1, ".mkv", episode_end=2) == "X/Season 01/X S01E01-E02.mkv"


def test_uploader_and_embedded_subs_tags():
    p = naming.parse("Gramovies  ג'ון וויק 1 ת.מ BluRay 720p.mp4", "")
    assert p.title == "ג'ון וויק 1"
