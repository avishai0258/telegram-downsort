import asyncio

from downsort.metadata import Lookup


class FakeLookup(Lookup):
    def __init__(self):
        super().__init__(None, "key", "en-US")

    async def _tmdb(self, path, **params):
        if path == "/search/movie":
            if params["query"] in ("ונום", "Venom"):
                return {"results": [{"id": 1, "title": "ונום" if params["query"] == "ונום" else "Venom",
                                     "original_title": "Venom", "release_date": "2018-10-03"}]}
            return {"results": []}
        if path == "/movie/1":
            return {"title": "Venom", "release_date": "2018-10-03", "belongs_to_collection": {"id": 9}}
        if path.startswith("/movie/"):
            return {"title": "Venom: The Last Dance", "release_date": "2024-10-22"}
        if path == "/collection/9":
            return {"parts": [{"id": 3, "title": "Venom: The Last Dance", "release_date": "2024-10-22"},
                              {"id": 1, "title": "Venom", "release_date": "2018-10-03"},
                              {"id": 2, "title": "Venom: Let There Be Carnage", "release_date": "2021-09-30"},
                              {"id": 4, "title": "Venom 4", "release_date": ""}]}
        return {}


def test_number_means_part_of_the_collection():
    lk = FakeLookup()
    for title in ("ונום 3", "Venom 3", "ונום 3 מדיה"):
        best = asyncio.run(lk.candidates("movie", title, 2024))
        assert best and best[0].tmdb_id == 3 and best[0].sure, title
    assert asyncio.run(lk.candidates("movie", "Venom 5", None)) == []


def test_similar_names():
    from downsort.metadata import _similar
    assert _similar("החופשה של מיסטר בין", "החופשה של בין") >= 0.6
    assert _similar("הבית של הדרקון", "בית הדרקון") >= 0.6
    assert _similar("הבית של הדרקון", "דרקונים") < 0.45
