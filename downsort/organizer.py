"""Tidy an existing movie / series library into Jellyfin-Plex naming.

The identification is independent of the media server: each file name (and its folder
name) is cleaned and looked up on TMDB, and only matches whose title and year agree are
applied automatically. Everything else is offered to the user for review.

Moves are renames inside the library (instant on the same disk). Every applied move is
written to an undo log in CONFIG_DIR so the last run can be reversed.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field

from . import naming
from .metadata import Lookup, Match

log = logging.getLogger("downsort.organizer")
SKIP_DIRS = {"#recycle", "@eaDir", "#snapshot", "lost+found"}
MOVIE_OK = re.compile(r"^(?P<name>.+) \((?P<year>\d{4})\)$")
RANDOM_NAME = re.compile(r"^(?:AgAD\w+|_?\w{5,6}~\w|\w{1,3}|IMG_\d+|VID_\d+|telegram_\d+|\d+)$", re.I)


@dataclass
class Item:
    kind: str                       # movie | episode | show
    src: str                        # absolute path (file, or folder for kind=show)
    dst: str = ""
    status: str = "review"          # sure | review | unknown
    reason: str = ""
    query: str = ""
    year: int | None = None
    season: int | None = None
    episode: int | None = None
    episode_end: int | None = None
    dubbed: bool = False
    match: Match | None = None
    candidates: list[Match] = field(default_factory=list)
    extras: list[tuple[str, str]] = field(default_factory=list)

    def label(self, root: str) -> str:
        return os.path.relpath(self.src, root).replace(os.sep, "/")


@dataclass
class Plan:
    movies_dir: str
    series_dir: str
    items: list[Item] = field(default_factory=list)
    already_ok: int = 0
    created: float = field(default_factory=time.time)

    @property
    def sure(self) -> list[Item]:
        return [i for i in self.items if i.status == "sure"]

    @property
    def review(self) -> list[Item]:
        return [i for i in self.items if i.status == "review"]

    @property
    def unknown(self) -> list[Item]:
        return [i for i in self.items if i.status == "unknown"]

    def rel(self, path: str) -> str:
        path = path.replace(os.sep, "/")
        for label, root in (("Movies", self.movies_dir), ("Series", self.series_dir)):
            root = root.replace(os.sep, "/").rstrip("/")
            if path.startswith(root + "/"):
                return f"{label}/{path[len(root) + 1:]}"
        return path

    def as_text(self) -> str:
        out = [f"Downsort library plan, {time.strftime('%Y-%m-%d %H:%M', time.localtime(self.created))}",
               f"{len(self.sure)} sure, {len(self.review)} to review, {len(self.unknown)} not identified, "
               f"{self.already_ok} already fine", ""]
        for title, group in (("SURE (applied with Apply)", self.sure), ("TO REVIEW", self.review),
                             ("NOT IDENTIFIED (left as they are)", self.unknown)):
            out.append(f"== {title}: {len(group)}")
            for i in group:
                out.append(f"  {self.rel(i.src)}")
                if i.dst:
                    out.append(f"    -> {self.rel(i.dst)}")
                if i.reason:
                    out.append(f"    ({i.reason})")
            out.append("")
        return "\n".join(out)


# ---------------------------------------------------------------------- helpers
def _ext(p: str) -> str:
    return os.path.splitext(p)[1].lower()


def _walk(root: str):
    for dp, dns, fns in os.walk(root):
        dns[:] = sorted(d for d in dns if d not in SKIP_DIRS and not d.startswith("."))
        yield dp, sorted(fns)


def _sidecars(folder: str, video: str) -> list[str]:
    stem = os.path.splitext(video)[0]
    try:
        names = os.listdir(folder)
    except OSError:
        return []
    return [f for f in names if f != video and (
        f.startswith(stem + ".") or f.startswith(stem + "-") or f.startswith("." + video + "."))]


def _rename_sidecar(f: str, old_video: str, new_video: str) -> str:
    if f.startswith("." + old_video + "."):
        return "." + new_video + f[len(old_video) + 1:]
    return os.path.splitext(new_video)[0] + f[len(os.path.splitext(old_video)[0]):]


def _best_parse(filename: str, folder: str | None) -> naming.Parsed:
    """Parse the file name; fall back to (or borrow the year from) the folder name."""
    p = naming.parse(filename, filename)
    weak = (RANDOM_NAME.match(os.path.splitext(filename)[0]) is not None
            or not re.search(r"[^\W\d_]{2}", p.title))
    if folder:
        f = naming.parse(folder, "")
        if weak and re.search(r"[^\W\d_]{2}", f.title):
            f.dubbed = f.dubbed or p.dubbed
            return f
        if not p.year and f.year and naming.parse(folder, "").title.lower() == p.title.lower():
            p.year = f.year
    return p


def _movie_is_fine(path: str, root: str) -> bool:
    folder = os.path.dirname(path)
    if os.path.normpath(folder) == os.path.normpath(root):
        return False
    fname = os.path.basename(folder)
    stem = os.path.splitext(os.path.basename(path))[0]
    return bool(MOVIE_OK.match(fname)) and (stem == fname or stem.startswith(fname + " - "))


def _episode_is_fine(rel_parts: list[str], season: int | None, episode: int | None) -> bool:
    if len(rel_parts) != 3 or season is None or episode is None:
        return False
    m = re.fullmatch(r"Season (\d+)", rel_parts[1])
    if not m or int(m.group(1)) != season:
        return False
    return re.search(rf"S0*{season}E0*{episode}(?!\d)", rel_parts[2], re.I) is not None


# ---------------------------------------------------------------------- scanning
async def scan(movies_dir: str, series_dir: str, lookup: Lookup, progress=None) -> Plan:
    plan = Plan(movies_dir, series_dir)
    sem = asyncio.Semaphore(4)
    jobs = []

    # movies
    for dp, fns in _walk(movies_dir):
        for f in fns:
            if _ext(f) not in naming.VIDEO_EXT:
                continue
            path = os.path.join(dp, f)
            if _movie_is_fine(path, movies_dir):
                plan.already_ok += 1
                continue
            folder = None if os.path.normpath(dp) == os.path.normpath(movies_dir) else os.path.basename(dp)
            p = _best_parse(f, folder)
            it = Item(kind="movie", src=path, query=p.title, year=p.year, dubbed=p.dubbed)
            plan.items.append(it)
            jobs.append(it)

    # series: one lookup per show folder
    shows: dict[str, Item] = {}
    try:
        tops = sorted(d for d in os.listdir(series_dir)
                      if os.path.isdir(os.path.join(series_dir, d)) and d not in SKIP_DIRS and not d.startswith("."))
    except OSError:
        tops = []
    for top in tops:
        p = naming.parse(top, "")
        shows[top] = Item(kind="show", src=os.path.join(series_dir, top), query=p.title, year=p.year)
        jobs.append(shows[top])

    async def identify(it: Item):
        async with sem:
            kind = "movie" if it.kind == "movie" else "series"
            it.candidates = await lookup.candidates(kind, it.query, it.year, limit=3)
        if it.candidates and it.candidates[0].sure:
            it.match, it.status = it.candidates[0], "sure"
        elif it.candidates:
            it.status = "review"
            c = it.candidates[0]
            it.reason = f"not sure: best guess {c.title} ({c.year or '?'}), {int(c.score * 100)}%"
        else:
            it.status, it.reason = "unknown", f"nothing found on TMDB for \"{it.query}\""
        if progress:
            await progress()

    await asyncio.gather(*(identify(j) for j in jobs))

    # movie destinations (+ versions for duplicates)
    taken: set[str] = set()
    for it in [i for i in plan.items if i.kind == "movie" and i.match]:
        set_movie_dst(plan, it, taken)

    # episodes inside each show folder
    show_eps: list[tuple[Item, str]] = []
    for top, show in shows.items():
        show_name = re.sub(r"\s*\(\d{4}\)$", "", top)
        new_top = top
        if show.match:
            m = show.match
            new_top = naming.safe_name(f"{m.title} ({m.year})" if m.year else m.title)
            show_name = naming.safe_name(m.title)
        for dp, fns in _walk(show.src):
            for f in fns:
                if _ext(f) not in naming.VIDEO_EXT:
                    continue
                path = os.path.join(dp, f)
                parts = os.path.relpath(path, series_dir).replace(os.sep, "/").split("/")
                p = naming.parse(f, f)
                season, episode, end = p.season, p.episode, p.episode_end
                sf = re.search(r"(?:Season|עונה)\s*(\d+)", parts[1]) if len(parts) == 3 else None
                if episode is not None and sf and not re.search(r"S\d|עונה|ע\d|season|\dx\d", f, re.I):
                    season = int(sf.group(1))
                if episode is None:
                    plan.items.append(Item(kind="episode", src=path, status="unknown",
                                           reason="no episode number in the file name"))
                    continue
                season = season or 1
                if _episode_is_fine(parts, season, episode) and new_top == top:
                    plan.already_ok += 1
                    continue
                rel = naming.episode_relpath(show_name, season, episode, _ext(f),
                                             end if end and end != episode else None, top)
                it = Item(kind="episode", src=path, dst=os.path.join(series_dir, rel), status="sure",
                          season=season, episode=episode, query=show_name)
                plan.items.append(it)
                show_eps.append((it, p.title))
        _flag_mixed_folder(show_eps, [top, show_name] +
                           ([show.match.title, show.match.local_title] if show.match else []))
        show_eps.clear()
        if new_top != top:
            show.dst = os.path.join(series_dir, new_top)
            if os.path.exists(show.dst):
                show.status, show.reason = "review", f"a folder named {new_top} already exists"
                show.dst = ""
        elif show.status == "sure":
            show.status = "ok"  # name already right, nothing to rename
    plan.items = [i for i in plan.items if i.status != "ok"]

    # duplicate targets (same name, any video extension): keep the first, the rest go to review
    seen: dict[str, Item] = {}
    for it in plan.items:
        if it.status != "sure" or not it.dst:
            continue
        key = os.path.splitext(it.dst)[0].lower() if it.kind != "show" else it.dst.lower()
        if key in seen or (it.kind != "show" and _video_exists(it.dst, it.src)) or \
                (it.kind == "show" and os.path.exists(it.dst)):
            it.status, it.reason = "review", f"{os.path.basename(it.dst)} already exists"
            continue
        seen[key] = it
    for it in plan.items:
        if it.kind != "show":
            it.extras = _extras_for(it, plan)
    return plan


def _video_exists(dst: str, src: str) -> bool:
    """True when a video with dst's name (any video extension) exists and is not src itself."""
    stem = os.path.splitext(dst)[0]
    for ext in naming.VIDEO_EXT:
        p = stem + ext
        if os.path.exists(p) and os.path.normcase(p) != os.path.normcase(src):
            return True
    return False


def _same_title(a: str, names: list[str]) -> bool:
    from difflib import SequenceMatcher
    from .metadata import _norm
    a = _norm(a)
    if not a:
        return True
    for n in names:
        n = _norm(re.sub(r"\s*\(?\d{4}\)?$", "", n or ""))
        if n and (a in n or n in a or SequenceMatcher(None, a, n).ratio() >= 0.6):
            return True
    return False


def _flag_mixed_folder(eps: list[tuple[Item, str]], names: list[str]) -> None:
    """A show folder that holds several different shows (titles that match neither the folder
    nor each other) is left alone: numbering them as one show would be wrong."""
    strangers = [(it, t) for it, t in eps if not _same_title(t, names)]
    groups: list[str] = []
    for _, t in strangers:
        if not any(_same_title(t, [g]) for g in groups):
            groups.append(t)
    if len(groups) < 2:
        return
    for it, t in strangers:
        it.status, it.dst = "unknown", ""
        it.reason = f"\"{t}\" does not look like this show (the folder mixes several shows)"


def set_movie_dst(plan: Plan, it: Item, taken: set[str] | None = None) -> None:
    taken = taken if taken is not None else set()
    m = it.match
    ext = _ext(it.src)
    rel = naming.movie_relpath(m.title, m.year, ext)
    dst = os.path.join(plan.movies_dir, rel)
    stem = lambda p: os.path.splitext(p)[0].lower()  # noqa: E731 - same movie in .mkv and .mp4 is a clash
    if _video_exists(dst, it.src) or stem(dst) in taken:
        version = "Hebrew Dub" if it.dubbed else "2"
        n = 2
        while True:
            dst = os.path.join(plan.movies_dir, naming.movie_relpath(m.title, m.year, ext, version))
            if not _video_exists(dst, it.src) and stem(dst) not in taken:
                break
            n += 1
            version = f"{'Hebrew Dub ' if it.dubbed else ''}{n}"
    taken.add(stem(dst))
    it.dst = dst


def _extras_for(it: Item, plan: Plan) -> list[tuple[str, str]]:
    if not it.dst:
        return []
    folder, video = os.path.dirname(it.src), os.path.basename(it.src)
    new_folder, new_video = os.path.dirname(it.dst), os.path.basename(it.dst)
    out = [(os.path.join(folder, s), os.path.join(new_folder, _rename_sidecar(s, video, new_video)))
           for s in _sidecars(folder, video)]
    # posters / nfo of a movie folder that holds only this one video move with it
    if it.kind == "movie" and os.path.normpath(folder) != os.path.normpath(plan.movies_dir):
        try:
            names = os.listdir(folder)
        except OSError:
            names = []
        if sum(1 for n in names if _ext(n) in naming.VIDEO_EXT) == 1:
            moved = {os.path.basename(s) for s, _ in out} | {video}
            out += [(os.path.join(folder, n), os.path.join(new_folder, n)) for n in names
                    if n not in moved and os.path.isfile(os.path.join(folder, n))]
    return [(s, d) for s, d in out if os.path.normcase(s) != os.path.normcase(d)]


# ---------------------------------------------------------------------- applying
def apply(items: list[Item], plan: Plan, undo_dir: str) -> tuple[list[tuple[str, str]], list[str]]:
    """Move the items (videos first, then extras, then show folders). Returns (done, errors)."""
    done, errors = [], []

    def mv(src, dst):
        if os.path.normcase(src) == os.path.normcase(dst):
            return
        if not os.path.exists(src):
            errors.append(f"missing: {plan.rel(src)}")
            return
        if os.path.exists(dst):
            errors.append(f"already exists: {plan.rel(dst)}")
            return
        try:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            os.rename(src, dst)
            done.append((src, dst))
        except OSError as e:
            errors.append(f"{plan.rel(src)}: {e.strerror or e}")

    files = [i for i in items if i.kind != "show" and i.dst]
    for it in files:
        before = len(done)
        mv(it.src, it.dst)
        if len(done) > before:
            for s, d in it.extras:
                mv(s, d)
    for it in [i for i in items if i.kind == "show" and i.dst]:
        mv(it.src, it.dst)
    for src, _ in done:
        _prune(os.path.dirname(src), (plan.movies_dir, plan.series_dir))
    if done:
        os.makedirs(undo_dir, exist_ok=True)
        path = os.path.join(undo_dir, f"organize-{time.strftime('%Y%m%d-%H%M%S')}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"time": time.time(), "moves": done}, f, ensure_ascii=False, indent=1)
    return done, errors


def _prune(folder: str, roots) -> None:
    roots = {os.path.normpath(r) for r in roots}
    folder = os.path.normpath(folder)
    while folder not in roots and os.path.dirname(folder) != folder:
        try:
            if os.listdir(folder):
                return
            os.rmdir(folder)
        except OSError:
            return
        folder = os.path.dirname(folder)


def last_undo(undo_dir: str) -> str | None:
    try:
        logs = sorted(f for f in os.listdir(undo_dir) if f.startswith("organize-") and f.endswith(".json"))
    except OSError:
        return None
    return os.path.join(undo_dir, logs[-1]) if logs else None


def undo(path: str, roots) -> tuple[int, list[str]]:
    with open(path, encoding="utf-8") as f:
        moves = json.load(f)["moves"]
    n, errors = 0, []
    for src, dst in reversed(moves):
        if not os.path.exists(dst):
            errors.append(f"missing: {dst}")
            continue
        if os.path.exists(src):
            errors.append(f"already exists: {src}")
            continue
        os.makedirs(os.path.dirname(src), exist_ok=True)
        os.rename(dst, src)
        n += 1
        _prune(os.path.dirname(dst), roots)
    os.replace(path, path + ".undone")
    return n, errors
