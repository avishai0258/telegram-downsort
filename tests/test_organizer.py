import asyncio
import os

from downsort import organizer
from downsort.metadata import Match, score


class FakeLookup:
    """TMDB stand-in: exact titles are sure, the rest is a weak guess."""
    DB = {
        ("movie", "חזרזיר"): Match("movie", "Piglet's Big Movie", 2003, 13691, local_title="חזרזיר"),
        ("movie", "The Dark Knight"): Match("movie", "The Dark Knight", 2008, 155, local_title="The Dark Knight"),
        ("series", "Ha-Chaim Ze Lo Hacol"): Match("series", "Ha-Chaim Ze Lo Hacol", 2001, 1, local_title="x"),
    }

    async def candidates(self, kind, title, year, limit=3):
        m = self.DB.get((kind, title))
        if not m:
            return [Match(kind, "Something Else", 1999, 9, score=0.3)] if title == "מהיר ועצבני 10" else []
        m.score = score(title, year, [m.local_title, m.title], m.year)
        return [m]


def touch(path, data=b"x"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


def test_scan_apply_undo(tmp_path):
    movies, series = str(tmp_path / "movies"), str(tmp_path / "series")
    touch(f"{movies}/1080p BluRay 2003 נתי מדיה חזרזיר מדובב.mkv")
    touch(f"{movies}/1080p BluRay 2003 נתי מדיה חזרזיר מדובב.heb.srt")
    touch(f"{movies}/The.Dark.Knight.2008.1080p.BluRay.x264-YTS/The.Dark.Knight.2008.1080p.BluRay.x264-YTS.mkv")
    touch(f"{movies}/The.Dark.Knight.2008.1080p.BluRay.x264-YTS/poster.jpg")
    touch(f"{movies}/1080p WEB-DL 2023 ז.מ מהיר ועצבני 10.mkv")
    touch(f"{movies}/Fine Movie (2010)/Fine Movie (2010).mkv")
    touch(f"{series}/Ha-Chaim Ze Lo Hacol (2001)/עונה 1/החיים זה לא הכל ע1פ3 .mp4")
    touch(f"{series}/Ha-Chaim Ze Lo Hacol (2001)/Season 01/Ha-Chaim Ze Lo Hacol S01E01.mp4")

    plan = asyncio.run(organizer.scan(movies, series, FakeLookup()))
    rel = {plan.rel(i.src): (i.status, plan.rel(i.dst) if i.dst else "") for i in plan.items}
    assert rel["Movies/1080p BluRay 2003 נתי מדיה חזרזיר מדובב.mkv"] == \
        ("sure", "Movies/Piglet's Big Movie (2003)/Piglet's Big Movie (2003).mkv")
    assert rel["Movies/1080p WEB-DL 2023 ז.מ מהיר ועצבני 10.mkv"][0] == "review"
    assert rel["Series/Ha-Chaim Ze Lo Hacol (2001)/עונה 1/החיים זה לא הכל ע1פ3 .mp4"] == \
        ("sure", "Series/Ha-Chaim Ze Lo Hacol (2001)/Season 01/Ha-Chaim Ze Lo Hacol S01E03.mp4")
    assert plan.already_ok == 2   # Fine Movie + the S01E01 episode

    done, errors = organizer.apply(plan.sure, plan, str(tmp_path / "undo"))
    assert not errors
    assert os.path.exists(f"{movies}/Piglet's Big Movie (2003)/Piglet's Big Movie (2003).heb.srt")
    assert os.path.exists(f"{movies}/The Dark Knight (2008)/poster.jpg")
    assert not os.path.exists(f"{movies}/The.Dark.Knight.2008.1080p.BluRay.x264-YTS")   # empty folder removed
    assert not os.path.exists(f"{series}/Ha-Chaim Ze Lo Hacol (2001)/עונה 1")

    n, errors = organizer.undo(organizer.last_undo(str(tmp_path / "undo")), (movies, series))
    assert n == len(done) and not errors
    assert os.path.exists(f"{movies}/1080p BluRay 2003 נתי מדיה חזרזיר מדובב.heb.srt")
    assert os.path.exists(f"{movies}/The.Dark.Knight.2008.1080p.BluRay.x264-YTS/poster.jpg")


def test_mixed_folder_and_ext_duplicates(tmp_path):
    movies, series = str(tmp_path / "movies"), str(tmp_path / "series")
    os.makedirs(movies)
    nat = f"{series}/National Geographic 100 Years (1982)"
    touch(f"{nat}/1080p WEB-DL זירה מדיה מכוניות העל ע1 פ1.mp4")
    touch(f"{nat}/1080p WEB-DL זירה מדיה מכוניות העל ע1 פ2.mp4")
    touch(f"{nat}/1080p האוצרות האבודים של מצרים ע1 פ1.mp4")
    sh = f"{series}/Ha-Chaim Ze Lo Hacol (2001)/עונה 1"
    touch(f"{sh}/החיים זה לא הכל ע1פ5 המעלה.mkv")
    touch(f"{sh}/החיים זה לא הכל עונה 1 פרק 5.mp4")
    plan = asyncio.run(organizer.scan(movies, series, FakeLookup()))
    st = {os.path.basename(i.src): i.status for i in plan.items}
    assert st["1080p WEB-DL זירה מדיה מכוניות העל ע1 פ1.mp4"] == "unknown"
    assert st["1080p האוצרות האבודים של מצרים ע1 פ1.mp4"] == "unknown"
    assert sorted([st["החיים זה לא הכל ע1פ5 המעלה.mkv"], st["החיים זה לא הכל עונה 1 פרק 5.mp4"]]) == \
        ["review", "sure"]


def test_trimmed_variants():
    from downsort.metadata import _trimmed
    v = _trimmed("שבי גוזלן בית הבובות של גבי")
    assert "בית הבובות של גבי" in v
    assert "קופצים בראש" in _trimmed("שבי גוזלן קופצים בראש")
    assert all("8" in s for s in _trimmed("זירה משימה בלתי אפשרית 8"))   # never drops the sequel number
    assert "אמריקה" not in _trimmed("גיבורי אמריקה")                   # one word alone matches too much


def test_score():
    assert score("מהיר ועצבני 10", 2023, ["מהיר ועצבני 10", "Fast X"], 2023) >= 0.85
    assert score("מהיר ועצבני 10", 2023, ["Fast Forever"], 2028) < 0.5
    assert score("הפרופסור המטורף", 1963, ["The Nutty Professor"], 2008) < 0.5
    assert score("מהיר ועצבני 7", None, ["מהיר ועצבני 9"], 2021) < 0.6
