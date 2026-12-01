"""Identify titles on TMDB (or Jellyfin's own metadata search when no TMDB key is set).

Every lookup returns candidates with a confidence score, so callers can act on sure matches
and ask the user about the rest. Hebrew (or any non-Latin) titles are searched in their own
language, then the official title is fetched in TMDB_LANGUAGE for the folder name.
"""
from __future__ import annotations

import difflib
import logging
import re
import unicodedata
from dataclasses import dataclass

import aiohttp

log = logging.getLogger("downsort.metadata")
TMDB = "https://api.themoviedb.org/3"
SURE = 0.85       # score at or above this is applied without asking


@dataclass
class Match:
    kind: str            # "movie" or "series"
    title: str           # official title in TMDB_LANGUAGE (used for folder names)
    year: int | None
    tmdb_id: int | None = None
    source: str = "tmdb"
    score: float = 1.0
    local_title: str = ""   # title in the language of the query (e.g. Hebrew)

    @property
    def url(self) -> str:
        if not self.tmdb_id:
            return ""
        return f"https://www.themoviedb.org/{'movie' if self.kind == 'movie' else 'tv'}/{self.tmdb_id}"

    @property
    def sure(self) -> bool:
        return self.score >= SURE


def _year(date: str | None) -> int | None:
    try:
        return int((date or "")[:4])
    except ValueError:
        return None


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").lower()
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.replace("&", " and ").replace("׳", "'").replace("״", '"')
    s = re.sub(r"[^\w\s]", " ", s)
    s = re.sub(r"\b(the|a|an)\b", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _digits(s: str) -> set[str]:
    return set(re.findall(r"\d+", s or ""))


def score(query: str, year: int | None, titles: list[str], cand_year: int | None) -> float:
    """0..1: how sure we are that a TMDB result is the title in the file name."""
    q = _norm(query)
    names = [_norm(t) for t in titles if t]
    if not q or not names:
        return 0.0
    sim = max(difflib.SequenceMatcher(None, q, n).ratio() for n in names)
    # sequel numbers must agree ("Fast & Furious 7" is not "Fast & Furious 9")
    qd = _digits(q) - ({str(year)} if year else set())
    if qd and not any(qd <= _digits(n) for n in names):
        sim *= 0.5
    if year and cand_year:
        diff = abs(year - cand_year)
        sim *= 1.0 if diff == 0 else 0.95 if diff == 1 else 0.4
    elif year and not cand_year:
        sim *= 0.8
    else:
        sim *= 0.92   # no year in the file name: never fully sure from the name alone
    return round(sim, 3)


def _trimmed(title: str) -> list[str]:
    """Shorter versions of a title for when the full one finds nothing sure. The rest must
    still be a real name (2+ words: one word alone matches too much, "גיבורי אמריקה" ->
    "America") and keep any sequel number."""
    w = title.split()
    out = []
    for a, b in ((1, 0), (2, 0), (0, 1), (1, 1), (2, 1)):
        rest = w[a:len(w) - b]
        dropped = w[:a] + w[len(w) - b:]
        s = " ".join(rest)
        if any(re.search(r"\d", d) for d in dropped):   # a sequel number is part of the title
            continue
        if len(rest) >= 2 and not s.isdigit() and s != title and s not in out:
            out.append(s)
    return out


def _is_latin(s: str) -> bool:
    letters = [c for c in s if c.isalpha()]
    return bool(letters) and all("LATIN" in unicodedata.name(c, "") for c in letters)


class Lookup:
    def __init__(self, session: aiohttp.ClientSession, tmdb_key: str, language: str, jellyfin=None):
        self.http = session
        self.key = tmdb_key
        self.language = language
        self.jellyfin = jellyfin

    # --- TMDB -------------------------------------------------------------
    async def _tmdb(self, path: str, **params) -> dict:
        headers = {}
        if self.key.startswith("eyJ"):          # v4 read access token
            headers["Authorization"] = f"Bearer {self.key}"
        else:
            params["api_key"] = self.key
        params = {k: v for k, v in params.items() if v not in (None, "")}
        async with self.http.get(TMDB + path, params=params, headers=headers,
                                 timeout=aiohttp.ClientTimeout(total=15)) as r:
            if r.status == 401:
                raise RuntimeError("TMDB rejected the API key (check TMDB_API_KEY)")
            r.raise_for_status()
            return await r.json()

    async def check_tmdb(self) -> str:
        if not self.key:
            return "not set (Jellyfin search is used instead; Hebrew titles will not be found)"
        try:
            await self._tmdb("/configuration")
            return "OK"
        except Exception as e:  # noqa: BLE001
            return f"error: {e}"

    async def _official(self, kind: str, tmdb_id: int) -> tuple[str, int | None]:
        data = await self._tmdb(f"/{'movie' if kind == 'movie' else 'tv'}/{tmdb_id}", language=self.language)
        name = data.get("title") or data.get("name") or ""
        return name.strip(), _year(data.get("release_date") or data.get("first_air_date"))

    async def _tmdb_candidates(self, kind: str, title: str, year: int | None, limit: int) -> list[Match]:
        path = "/search/movie" if kind == "movie" else "/search/tv"
        year_key = "primary_release_year" if kind == "movie" else "first_air_date_year"
        lang = self.language if _is_latin(title) else "he-IL" if re.search(r"[֐-׿]", title) else ""
        queries = [title]
        if re.search(r"\s1$", title):      # "Fast and Furious 1" -> "Fast and Furious"
            queries.append(title[:-2])
        seen: dict[int, Match] = {}
        for q in queries:
            for extra in ([{year_key: year}, {}] if year else [{}]):
                data = await self._tmdb(path, query=q, language=lang or self.language,
                                        include_adult="false", **extra)
                for res in (data.get("results") or [])[:8]:
                    rid = res.get("id")
                    if rid in seen:
                        continue
                    local = res.get("title") or res.get("name") or ""
                    original = res.get("original_title") or res.get("original_name") or ""
                    cy = _year(res.get("release_date") or res.get("first_air_date"))
                    s = score(q, year, [local, original], cy)
                    if q != title and (_digits(local) | _digits(original)) - {str(cy)} - {"1"}:
                        s *= 0.5   # asked for part 1, this one carries another number
                    seen[rid] = Match(kind=kind, title=local, year=cy, tmdb_id=rid, score=s, local_title=local)
                if any(m.sure for m in seen.values()):
                    break
        best = sorted(seen.values(), key=lambda m: m.score, reverse=True)[:limit]
        # two different titles that both look sure: not sure after all
        if len(best) > 1 and best[0].sure and best[1].score >= best[0].score - 0.03 \
                and _norm(best[0].local_title) != _norm(best[1].local_title):
            best[0].score = min(best[0].score, SURE - 0.01)
        # no year to tell them apart and another title scores close: e.g. two films both
        # called "Collision Course" -> ask instead of guessing
        if not year and len(best) > 1 and best[0].sure and best[1].score >= best[0].score - 0.1:
            best[0].score = min(best[0].score, SURE - 0.01)
        for m in best[:3]:   # official names for the top candidates (folder names)
            try:
                m.title, oy = await self._official(kind, m.tmdb_id)
                m.year = m.year or oy
            except Exception as e:  # noqa: BLE001
                log.debug("details %s: %s", m.tmdb_id, e)
        return best

    async def _sequel(self, title: str, year: int | None) -> Match | None:
        """"Venom 3" / "ונום 3": TMDB calls it "Venom: The Last Dance", so find "Venom",
        open its collection and take the 3rd film by release date."""
        for t in [title] + _trimmed(title):
            m = re.fullmatch(r"(.+?)\s+(\d{1,2})", t.strip())
            if not m or int(m.group(2)) < 2:
                continue
            base, n = m.group(1), int(m.group(2))
            lang = self.language if _is_latin(base) else "he-IL" if re.search(r"[֐-׿]", base) else self.language
            data = await self._tmdb("/search/movie", query=base, language=lang, include_adult="false")
            for res in (data.get("results") or [])[:5]:
                names = [res.get("title") or "", res.get("original_title") or ""]
                if score(base, None, names, None) < 0.75:
                    continue
                info = await self._tmdb(f"/movie/{res['id']}")
                coll = (info.get("belongs_to_collection") or {}).get("id")
                if not coll:
                    continue
                parts = (await self._tmdb(f"/collection/{coll}", language=self.language)).get("parts") or []
                parts = sorted((p for p in parts if p.get("release_date")), key=lambda p: p["release_date"])
                if len(parts) < n:
                    continue
                p = parts[n - 1]
                py = _year(p.get("release_date"))
                s = score(base, year, names, py) * (0.97 if t == title else 0.92)
                log.info("sequel %r -> part %d of collection %s: %s (%s)", t, n, coll, p.get("title"), py)
                return Match(kind="movie", title=(p.get("title") or "").strip(), year=py, tmdb_id=p.get("id"),
                             score=round(s, 3), local_title=p.get("title") or "")
        return None

    # --- public -------------------------------------------------------------
    async def candidates(self, kind: str, title: str, year: int | None, limit: int = 5) -> list[Match]:
        try:
            if self.key:
                best = await self._tmdb_candidates(kind, title, year, limit)
                if best and best[0].sure:
                    return best
                # Unknown uploader/group names around the title ("שבי גוזלן בית הבובות של גבי",
                # "המיניונים גוזלן"): try again without 1-2 words at the start or 1 at the end.
                for short in _trimmed(title):
                    more = await self._tmdb_candidates(kind, short, year, limit)
                    for m in more:
                        m.score = round(m.score * 0.95, 3)   # a shortened name is a bit less certain
                    merged = {m.tmdb_id: m for m in more}
                    merged.update({m.tmdb_id: m for m in best if m.tmdb_id not in merged
                                   or m.score > merged[m.tmdb_id].score})
                    best = sorted(merged.values(), key=lambda m: m.score, reverse=True)[:limit]
                    if best and best[0].sure:
                        break
                if kind == "movie" and not (best and best[0].sure):
                    part = await self._sequel(title, year)
                    if part and (not best or part.score > best[0].score):
                        best = [part] + [m for m in best if m.tmdb_id != part.tmdb_id][:limit - 1]
                return best
            if self.jellyfin:
                hit = await self.jellyfin.remote_search(kind, title, year, self.language.split("-")[0])
                if hit:
                    s = score(title, year, [hit["title"]], hit["year"])
                    return [Match(kind=kind, title=hit["title"], year=hit["year"], tmdb_id=hit.get("tmdb_id"),
                                  source="jellyfin", score=s, local_title=hit["title"])]
        except Exception as e:  # noqa: BLE001 - lookup failure must never stop a download
            log.warning("lookup failed for %r: %s", title, e)
        return []

    async def find(self, kind: str, title: str, year: int | None) -> Match | None:
        """Best candidate when it is reasonably close; None when nothing fits."""
        cands = await self.candidates(kind, title, year, limit=3)
        if cands and cands[0].score >= 0.6:
            return cands[0]
        return None

    async def by_id(self, kind: str, tmdb_id: int) -> Match | None:
        try:
            title, year = await self._official(kind, tmdb_id)
            return Match(kind=kind, title=title, year=year, tmdb_id=tmdb_id, score=1.0, local_title=title)
        except Exception as e:  # noqa: BLE001
            log.warning("TMDB id %s: %s", tmdb_id, e)
            return None
