"""Turn what Telegram shows (caption or title) into a clean title and episode info.

parse() never looks up anything online: it only cleans text. metadata.py then
confirms the title against TMDB, and library_path() builds the final path in
Jellyfin/Plex convention.
"""
from __future__ import annotations

import datetime as _dt
import re
import unicodedata
from dataclasses import dataclass

VIDEO_EXT = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts", ".m2ts", ".webm", ".wmv", ".mpg", ".mpeg", ".flv"}
SUB_EXT = {".srt", ".ass", ".ssa", ".sub", ".vtt"}

# Words that describe the release, not the title (matched as whole words, case-insensitive).
_TAGS_EN = r"""
360p 480p 576p 720p 1080p 1080i 2160p 4k uhd hd fhd sd hq mobile
bluray blu-ray bdrip brrip bdremux remux web-dl webdl web-rip webrip web dvdrip dvdscr dvd hdrip hdtv hdcam cam ts tc
x264 x265 h264 h265 h\.264 h\.265 hevc avc xvid divx 10bit 8bit hdr hdr10 dv dolby atmos
aac ac3 eac3 dts dd5\.1 ddp5\.1 ddp dd 5\.1 7\.1 2\.0 mp3 flac
proper repack extended unrated remastered imax internal limited
hebdub hebsub hebrew heb eng sub subs subbed dubbed dub multi dual
yts yify rarbg psa ettv eztv galaxyrg tgx mkv mp4 avi
gramovies gramovie
""".split()

_TAGS_HE = [
    "תרגום מובנה", "תרגום מכונה", "כתוביות מובנות", "כתוביות", "מתורגם לעברית", "מתורגם", "תרגום",
    "מדובב לעברית", "מדובב", "דיבוב", "גרסה מדובבת", "גרסה מתורגמת",
    "איכות גבוהה", "איכות", "באיכות", "צפייה ישירה", "צפיה ישירה", "לצפייה", "צפייה מהנה", "צפיה מהנה",
    "סרט מלא", "פרק מלא", "עונה מלאה", "מלא", "חדש", "בלעדי", "בכורה",
    "נתי מדיה", "זירה מדיה", "קולנוע מדיה", "ת.מ", 'ת"מ', "ת.מכ", "ז.מ", "נ.מ", 'ז"מ', 'נ"מ', "ז מ", "נ מ",
    "קינג סרט", "קינג סרטים", "לולו סרטים", "סרטימדיה", "סרטי מדיה", "שבי מדיה", "נתן סרטים", "לוי סדרות",
    "זירה", "my media", "ישראלי", "מדובבקסטה", "קסטה", "סרט ילדים", "עברית",
    "שבי גוזלן", "גוזלן", "חננאל ס.", "חננאל ס", "ק.ס", "ק ס", "כל סרט", "אייל סרטים חדשים וישנים",
    "אייל סרטים", "סרטים חדשים וישנים", "הכל כלול", "זירה מדיה",
]
# "ע"י <name>" credits at the end of a name, a lone "ת" (= translated) and bare resolutions
_CREDIT = re.compile(r"(?:^|\s)ע[\"'׳]?י\s+[^\d()]+$")
_LONE_T = re.compile(r"(?:^|\s)ת(?:\s+\d)?\s*$")
_RES = re.compile(r"(?<![\w])(?:360|480|576|720|1080|2160)p?(?![\w])", re.I)

# Line labels that start a line which is not the title ("Quality: 1080p", "גודל: 2GB" ...).
_LABEL_LINE = re.compile(
    r"^\s*(quality|size|genre|genres|imdb|rating|year|language|audio|subtitle|subtitles|"
    r"join|channel|source|format|duration|runtime|plot|"
    r"איכות|גודל|ז'אנר|זאנר|דירוג|שנה|שפה|תרגום|הצטרפו|ערוץ|תקציר|עלילה|משך|אורך|שחקנים|במאי)\s*[:\-–]",
    re.I,
)

_URL = re.compile(r"(https?://\S+|www\.\S+|t\.me/\S+)", re.I)
_MENTION = re.compile(r"@\w+")
_HASHTAG = re.compile(r"#(\w+)")
_SIZE = re.compile(r"\b\d+(?:[.,]\d+)?\s?(?:gb|mb|kb|ג'יגה|מגה)\b", re.I)

_EP_PATTERNS = [
    # S01E02, S1E2, S01 E02, S01E01-E03, S01E01E02
    re.compile(r"\bS(?P<s>\d{1,2})\s*[ ._-]?\s*E(?P<e>\d{1,3})(?:\s*[-E]+\s*E?(?P<e2>\d{1,3}))?\b", re.I),
    # 1x02
    re.compile(r"\b(?P<s>\d{1,2})x(?P<e>\d{2,3})\b", re.I),
    # Season 1 Episode 2
    re.compile(r"\bseason\s*(?P<s>\d{1,2})\W*(?:episode|ep|e)\s*(?P<e>\d{1,3})\b", re.I),
    # עונה 1 פרק 2 / עונה 1, פרק 2 / ע1 פ2 / ע'1 פ'2
    re.compile(r"(?:עונה|ע['\"׳]?)\s*(?P<s>\d{1,2})\W{0,3}(?:פרק|פ['\"׳]?)\s*(?P<e>\d{1,3})"
               r"(?:\s*[-–]\s*(?P<e2>\d{1,3}))?"),
    # פרק 2 עונה 1
    re.compile(r"(?:פרק|פ['\"׳])\s*(?P<e>\d{1,3})\W{0,3}(?:עונה|ע['\"׳]?)\s*(?P<s>\d{1,2})"),
]
# Episode number with no season (season 1 is assumed): "Episode 5", "Ep05", "פרק 5", "E05"
_EP_ONLY = re.compile(r"(?:\bepisode\s*|\bep\.?\s*|\bE(?=\d)|פרק\s*)(?P<e>\d{1,3})\b", re.I)
_SEASON_ONLY = re.compile(r"(?:\bseason\s*|\bS(?=\d{1,2}\b)|עונה\s*)(?P<s>\d{1,2})\b", re.I)
_SERIES_WORDS = re.compile(r"\b(season|episode|series|tv show)\b|עונה|פרק|סדרה|סדרת", re.I)

_YEAR = re.compile(r"(?<![\d])(?:\((?P<py>(?:19|20)\d{2})\)|\[(?P<by>(?:19|20)\d{2})\]|(?P<y>(?:19|20)\d{2}))(?![\d])")


@dataclass
class Parsed:
    title: str
    year: int | None = None
    season: int | None = None
    episode: int | None = None
    episode_end: int | None = None
    dubbed: bool = False
    source: str = ""  # the text the title came from

    @property
    def is_series(self) -> bool:
        return self.episode is not None


def _strip_symbols(text: str) -> str:
    out = []
    for ch in text:
        cat = unicodedata.category(ch)
        if cat.startswith(("L", "N", "M")) or ch in " '\"-.,:&!?()[]׳״+":
            out.append(ch)
        elif cat.startswith("Z") or ch in "_|/\\~*•·–—=":
            out.append(" ")
        # everything else (emoji, arrows, decorations) is dropped
    return "".join(out)


def _remove_tags(text: str) -> str:
    for tag in sorted(_TAGS_HE, key=len, reverse=True):
        # Hebrew has no \b for letters with prefixes; match on surrounding spaces/punctuation.
        text = re.sub(r"(?:(?<=^)|(?<=[\s(\[\-.,]))" + re.escape(tag) + r"(?=$|[\s)\]\-.,:])", " ", text, flags=re.I)
    pattern = r"(?<![\w])(?:" + "|".join(_TAGS_EN) + r")(?![\w])"
    text = re.sub(pattern, " ", text, flags=re.I)
    text = _RES.sub(" ", text)
    text = _CREDIT.sub(" ", text.rstrip())
    text = _LONE_T.sub(" ", text.rstrip())
    return text


def _tidy(text: str) -> str:
    text = re.sub(r"\(\s*\)|\[\s*\]", " ", text)
    text = re.sub(r"\s+", " ", text)
    text = text.strip(" -–—:.,|[]()'\"")
    # a lone opening/closing bracket left behind
    if text.count("(") != text.count(")"):
        text = text.replace("(", " ").replace(")", " ")
    return re.sub(r"\s+", " ", text).strip(" -–—:.,")


def _prepare(text: str) -> str:
    text = _URL.sub(" ", text)
    text = _MENTION.sub(" ", text)
    text = _SIZE.sub(" ", text)
    text = _HASHTAG.sub(lambda m: " " + m.group(1).replace("_", " ") + " ", text)
    # file-name style "The.Movie.Name.2010.1080p" -> spaces
    if (text.count(" ") < 2 and (text.count(".") >= 2 or "_" in text)) or text.count(".") >= 3:
        text = re.sub(r"(?<!\d)\.(?!\d)|_", " ", text)
        text = re.sub(r"(?<=\d)\.(?=[^\d])|(?<=[^\d])\.(?=\d)", " ", text)
    return _strip_symbols(text)


def _find_episode(text: str):
    for pat in _EP_PATTERNS:
        m = pat.search(text)
        if m:
            e2 = m.groupdict().get("e2")
            return int(m.group("s")), int(m.group("e")), (int(e2) if e2 else None), m.span()
    m = _EP_ONLY.search(text)
    if m:
        s = _SEASON_ONLY.search(text)
        season = int(s.group("s")) if s else 1
        span = (min(m.start(), s.start()) if s else m.start(), max(m.end(), s.end()) if s else m.end())
        return season, int(m.group("e")), None, span
    return None


def _find_year(text: str):
    this_year = _dt.date.today().year + 1
    best = None
    for m in _YEAR.finditer(text):
        y = int(m.group("py") or m.group("by") or m.group("y"))
        if 1900 <= y <= this_year:
            in_brackets = bool(m.group("py") or m.group("by"))
            if best is None or (in_brackets and not best[2]):
                best = (y, m.span(), in_brackets)
    return best


def _title_line(caption: str) -> str:
    """The line of a multi-line caption that most likely holds the title."""
    lines = [raw for raw in caption.splitlines() if raw.strip() and not _LABEL_LINE.match(raw)]
    for raw in lines:
        line = _YEAR.sub(" ", _tidy(_remove_tags(_prepare(raw))))
        if re.search(r"[^\W\d_]", line):  # has at least one letter
            return raw
    for raw in lines:  # all-number titles such as "1917" or "2012"
        if _tidy(_remove_tags(_prepare(raw))):
            return raw
    return ""


def parse(caption: str | None, filename: str | None = None) -> Parsed:
    caption = (caption or "").strip()
    filename = (filename or "").strip()
    stem = re.sub(r"\.[A-Za-z0-9]{2,4}$", "", filename)

    source = _title_line(caption) if caption else ""
    if not source:
        source = stem
    all_text = _prepare(caption + "\n" + stem)
    dubbed = bool(re.search(r"מדובב|דיבוב|\bdub(bed)?\b|hebdub", caption + " " + stem, re.I))

    text = _prepare(source)
    ep = _find_episode(text)
    season = episode = episode_end = None
    if ep:
        season, episode, episode_end, span = ep
        before, after = text[:span[0]], text[span[1]:]
        text = before if re.search(r"[^\W\d_]", _tidy(_remove_tags(before))) else after
    else:
        ep = _find_episode(all_text)  # episode info may sit on another caption line
        if ep:
            season, episode, episode_end, _ = ep

    year = None
    y = _find_year(text) or _find_year(all_text)
    if y:
        year = y[0]
        no_year = text[:y[1][0]] + " " + text[y[1][1]:] if _find_year(text) else text
        if _find_year(text) and re.search(r"[^\W\d_]", _tidy(_remove_tags(text[:y[1][0]]))):
            # "Title.2025.1080p.WEB-GROUP" / "Title (2013) extra": what follows the year is not title
            no_year = text[:y[1][0]]
        if _tidy(_remove_tags(no_year)):
            text = no_year
        else:
            year = None  # the "year" is the title itself, e.g. "1917" or "2012"

    text = _remove_tags(text)
    # leftover series words: "הסדרה X", "סדרת X", "Season 2"
    text = re.sub(r"^(?:הסדרה|סדרת|סדרה|הסרט|סרט)\s+", "", _tidy(text))
    text = _SEASON_ONLY.sub(" ", text) if episode is not None else text
    title = _tidy(text)
    if not title:
        title = _tidy(_remove_tags(_prepare(stem))) or "Unknown"
    return Parsed(title=title, year=year, season=season, episode=episode,
                  episode_end=episode_end, dubbed=dubbed, source=source.strip())


def looks_like_series(caption: str | None) -> bool:
    return bool(_SERIES_WORDS.search(caption or ""))


_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def safe_name(name: str) -> str:
    name = name.replace(":", " -").replace("/", "-")
    name = _BAD_CHARS.sub("", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    return name[:180] or "Unknown"


def movie_relpath(title: str, year: int | None, ext: str, version: str = "") -> str:
    base = safe_name(f"{title} ({year})" if year else title)
    suffix = f" - {safe_name(version)}" if version else ""
    return f"{base}/{base}{suffix}{ext}"


def episode_relpath(show: str, season: int, episode: int, ext: str,
                    episode_end: int | None = None, show_folder: str | None = None) -> str:
    show_name = safe_name(show)
    code = f"S{season:02d}E{episode:02d}" + (f"-E{episode_end:02d}" if episode_end else "")
    folder = show_folder or show_name
    return f"{folder}/Season {season:02d}/{show_name} {code}{ext}"
