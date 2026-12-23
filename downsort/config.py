"""Settings, with first-run validation.

Values come from environment variables (docker-compose / .env) and from
/config/downsort.env, the file the setup page writes. Environment variables win.
Only four settings are required: TG_API_ID, TG_API_HASH, TG_BOT_TOKEN and
ALLOWED_USERS. Everything else has a default that works with the example
docker-compose.yml.
"""
from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass, field


# download speed profiles: parallel Telegram connections per file. Fewer connections are
# gentler on Telegram's limits; "boost" is what the 🚀 button uses for one download.
MODES = {"gentle": 2, "normal": 4, "fast": 6}
BOOST_CONNECTIONS = 8


SETTINGS_FILE = "downsort.env"
REQUIRED = ("TG_API_ID", "TG_API_HASH", "TG_BOT_TOKEN", "ALLOWED_USERS")


class ConfigError(Exception):
    """One or more settings are missing or invalid."""


_file: dict[str, str] = {}


def settings_path() -> str:
    return os.path.join(os.environ.get("CONFIG_DIR", "/config"), SETTINGS_FILE)


def read_file(path: str) -> dict[str, str]:
    """KEY=VALUE lines; # comments and blank lines are skipped."""
    out: dict[str, str] = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    out[k.strip()] = v.strip()
    except FileNotFoundError:
        pass
    return out


def write_file(path: str, values: dict[str, str]) -> None:
    tmp = path + ".tmp"
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("# Written by the downsort setup page. Environment variables override these.\n")
        for k, v in values.items():
            if v != "":
                f.write(f"{k}={str(v).replace(chr(10), ' ')}\n")
    os.chmod(tmp, 0o600)        # holds the bot token
    os.replace(tmp, path)


def _env(name: str, default: str = "") -> str:
    value = os.environ.get(name)
    if value is not None and value.strip() != "":
        return value.strip()
    value = _file.get(name, "")
    return value.strip() if value.strip() else default


def env(name: str, default: str = "") -> str:
    """A setting from the environment or the settings file (for the setup page)."""
    return _env(name, default)


def missing_required() -> list[str]:
    _file.clear()
    _file.update(read_file(settings_path()))
    return [k for k in REQUIRED if not _env(k)]


def _bool(name: str, default: bool) -> bool:
    raw = _env(name, "true" if default else "false").lower()
    return raw in ("1", "true", "yes", "on")


@dataclass
class Config:
    api_id: int
    api_hash: str
    bot_token: str
    allowed_users: set[int]
    movies_dir: str = "/media/movies"
    series_dir: str = "/media/series"
    other_dir: str = "/downloads/other"
    temp_dir: str = "/downloads/incomplete"
    config_dir: str = "/config"
    tmdb_api_key: str = ""
    tmdb_language: str = "en-US"
    jellyfin_url: str = ""
    jellyfin_api_key: str = ""
    jellyfin_movies_dir: str = ""
    jellyfin_series_dir: str = ""
    subtitle_languages: list[str] = field(default_factory=lambda: ["eng"])
    subtitle_sync: bool = True
    max_parallel: int = 2
    download_mode: str = "gentle"      # gentle | normal | fast  (connections per download)
    name_prompt: str = "always"        # always | unsure | never: ask which name to use when done
    name_timeout: int = 10             # minutes to wait for that answer, then pick the best name
    fallback_temp_dir: str = ""        # used when TEMP_DIR (e.g. an SSD) is too full for a file
    min_free_gb: int = 2               # always leave this much free on the download disks
    max_retries: int = 5
    watchtower_url: str = ""          # e.g. http://watchtower:8080: enables ⬆️ Update now
    watchtower_token: str = ""
    duplicate_check: bool = True       # skip a movie/episode the library already has at least as good
    series_folder_year: bool = False
    notify_startup: bool = True
    update_check: bool = True
    organize_auto: bool = False
    organize_time: str = "04:00"
    puid: int | None = None
    pgid: int | None = None
    tz: str = ""

    @property
    def can_self_update(self) -> bool:
        return bool(self.watchtower_url and self.watchtower_token)

    @property
    def jellyfin_enabled(self) -> bool:
        return bool(self.jellyfin_url and self.jellyfin_api_key)

    def to_jellyfin_path(self, path: str) -> str:
        """Map a path inside this container to the same file inside Jellyfin."""
        for local, remote in ((self.movies_dir, self.jellyfin_movies_dir),
                              (self.series_dir, self.jellyfin_series_dir)):
            if remote and (path == local or path.startswith(local.rstrip("/") + "/")):
                return remote.rstrip("/") + path[len(local.rstrip("/")):]
        return path


def load(extra: dict[str, str] | None = None) -> Config:
    """Read and check every setting. `extra` (from the setup page) is tried on top of the file."""
    errors: list[str] = []
    _file.clear()
    _file.update(read_file(settings_path()))
    if extra:
        _file.update(extra)

    api_id_raw = _env("TG_API_ID")
    api_hash = _env("TG_API_HASH")
    bot_token = _env("TG_BOT_TOKEN")
    users_raw = _env("ALLOWED_USERS")

    api_id = 0
    if not api_id_raw:
        errors.append("TG_API_ID is missing. Get it at https://my.telegram.org -> API development tools.")
    elif not api_id_raw.isdigit():
        errors.append(f"TG_API_ID must be a number (got {api_id_raw[:12]!r}).")
    else:
        api_id = int(api_id_raw)

    if not api_hash:
        errors.append("TG_API_HASH is missing. It is shown next to the api_id at https://my.telegram.org.")
    elif not re.fullmatch(r"[0-9a-fA-F]{32}", api_hash):
        errors.append("TG_API_HASH looks wrong: it should be 32 hex characters.")

    if not bot_token:
        errors.append("TG_BOT_TOKEN is missing. Create a bot with @BotFather and paste its token.")
    elif not re.fullmatch(r"\d+:[A-Za-z0-9_-]{30,}", bot_token):
        errors.append("TG_BOT_TOKEN looks wrong: it should look like 123456789:AAE...")

    allowed: set[int] = set()
    for part in re.split(r"[,\s]+", users_raw):
        if not part:
            continue
        if part.lstrip("-").isdigit():
            allowed.add(int(part))
        else:
            errors.append(f"ALLOWED_USERS: {part!r} is not a numeric Telegram user id. "
                          "Send /start to @userinfobot to find yours.")
    if not users_raw:
        errors.append("ALLOWED_USERS is missing: a comma-separated list of Telegram user ids "
                      "that may use the bot (send /start to @userinfobot to find yours).")

    def _int(name: str, default: int, lo: int = 0, hi: int = 1 << 31) -> int:
        raw = _env(name, str(default))
        try:
            value = int(raw)
            if not lo <= value <= hi:
                raise ValueError
            return value
        except ValueError:
            errors.append(f"{name} must be a whole number between {lo} and {hi} (got {raw!r}).")
            return default

    def _opt_int(name: str) -> int | None:
        raw = _env(name, "")
        if not raw:
            return None
        if raw.isdigit():
            return int(raw)
        errors.append(f"{name} must be a number (got {raw!r}).")
        return None

    jellyfin_url = _env("JELLYFIN_URL").rstrip("/")
    jellyfin_key = _env("JELLYFIN_API_KEY")
    if jellyfin_url and not re.match(r"https?://", jellyfin_url):
        errors.append("JELLYFIN_URL must start with http:// or https:// (e.g. http://192.168.1.10:8096).")
    if bool(jellyfin_url) != bool(jellyfin_key):
        errors.append("Set both JELLYFIN_URL and JELLYFIN_API_KEY, or neither "
                      "(Jellyfin dashboard -> API Keys -> +).")

    movies_dir = _env("MOVIES_DIR", "/media/movies")
    series_dir = _env("SERIES_DIR", "/media/series")

    cfg = Config(
        api_id=api_id,
        api_hash=api_hash,
        bot_token=bot_token,
        allowed_users=allowed,
        movies_dir=movies_dir,
        series_dir=series_dir,
        other_dir=_env("OTHER_DIR", "/downloads/other"),
        temp_dir=_env("TEMP_DIR", "/downloads/incomplete"),
        config_dir=_env("CONFIG_DIR", "/config"),
        tmdb_api_key=_env("TMDB_API_KEY"),
        tmdb_language=_env("TMDB_LANGUAGE", "en-US"),
        jellyfin_url=jellyfin_url,
        jellyfin_api_key=jellyfin_key,
        jellyfin_movies_dir=_env("JELLYFIN_MOVIES_DIR", movies_dir),
        jellyfin_series_dir=_env("JELLYFIN_SERIES_DIR", series_dir),
        subtitle_languages=[s.strip() for s in _env("SUBTITLE_LANGUAGES", "eng").split(",") if s.strip()],
        subtitle_sync=_bool("SUBTITLE_SYNC", True),
        max_parallel=_int("MAX_PARALLEL", 2, 1, 10),
        download_mode=_env("DOWNLOAD_MODE", "gentle").lower(),
        name_prompt=_env("NAME_PROMPT", "always").lower(),
        name_timeout=_int("NAME_TIMEOUT", 10, 0, 1440),
        fallback_temp_dir=_env("FALLBACK_TEMP_DIR",
                               os.path.join(os.path.dirname(movies_dir.rstrip("/")) or "/", ".downsort-incomplete")),
        min_free_gb=_int("MIN_FREE_GB", 2, 0, 1000),
        max_retries=_int("MAX_RETRIES", 5, 0, 50),
        duplicate_check=_bool("DUPLICATE_CHECK", True),
        watchtower_token=_env("WATCHTOWER_TOKEN"),
        watchtower_url=_env("WATCHTOWER_URL", "http://watchtower:8080" if _env("WATCHTOWER_TOKEN") else "").rstrip("/"),
        series_folder_year=_bool("SERIES_FOLDER_YEAR", False),
        notify_startup=_bool("NOTIFY_STARTUP", True),
        update_check=_bool("UPDATE_CHECK", True),
        organize_auto=_bool("ORGANIZE_AUTO", False),
        organize_time=_env("ORGANIZE_TIME", "04:00"),
        puid=_opt_int("PUID"),
        pgid=_opt_int("PGID"),
        tz=_env("TZ"),
    )
    if not re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", cfg.organize_time):
        errors.append(f"ORGANIZE_TIME must look like 04:00 (got {cfg.organize_time!r}).")
    if cfg.download_mode not in MODES:
        errors.append(f"DOWNLOAD_MODE must be one of {', '.join(MODES)} (got {cfg.download_mode!r}).")
    if cfg.name_prompt not in ("always", "unsure", "never"):
        errors.append(f"NAME_PROMPT must be always, unsure or never (got {cfg.name_prompt!r}).")
    if errors:
        raise ConfigError("\n".join(f"  - {e}" for e in errors))
    return cfg


def load_or_exit() -> Config:
    try:
        return load()
    except ConfigError as e:
        print("\n*** Downsort cannot start: please fix these settings ***\n", file=sys.stderr)
        print(str(e), file=sys.stderr)
        print("\nSee .env.example in https://github.com/avishai0258/telegram-downsort for every option.\n",
              file=sys.stderr, flush=True)
        sys.exit(2)
