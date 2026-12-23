"""The setup page: a small web form that writes /config/downsort.env.

It runs on its own when the required settings are missing (first start), and on
demand from /setup in Telegram, behind a one-time link, to change settings later.
"""
from __future__ import annotations

import asyncio
import logging
import os
import secrets
import shutil
import time

import aiohttp
from aiohttp import web

from . import __version__, config

log = logging.getLogger("downsort.setup")

PAGE = os.path.join(os.path.dirname(__file__), "web", "setup.html")
SECRETS = ("TG_API_HASH", "TG_BOT_TOKEN", "TMDB_API_KEY", "JELLYFIN_API_KEY", "WATCHTOWER_TOKEN")
FIELDS = (
    "TG_API_ID", "TG_API_HASH", "TG_BOT_TOKEN", "ALLOWED_USERS",
    "MOVIES_DIR", "SERIES_DIR", "TEMP_DIR", "OTHER_DIR", "FALLBACK_TEMP_DIR",
    "PUID", "PGID", "TZ",
    "TMDB_API_KEY", "TMDB_LANGUAGE", "JELLYFIN_URL", "JELLYFIN_API_KEY",
    "JELLYFIN_MOVIES_DIR", "JELLYFIN_SERIES_DIR", "SUBTITLE_LANGUAGES", "SUBTITLE_SYNC",
    "MAX_PARALLEL", "DOWNLOAD_MODE", "NAME_PROMPT", "DUPLICATE_CHECK", "NAME_TIMEOUT", "MIN_FREE_GB",
    "NOTIFY_STARTUP", "UPDATE_CHECK", "WATCHTOWER_URL", "WATCHTOWER_TOKEN", "ORGANIZE_AUTO", "ORGANIZE_TIME",
)
SYSTEM = ("/proc", "/sys", "/dev", "/etc", "/run", "/tmp", "/app", "/usr", "/var", "/bin", "/sbin", "/lib",
          "/opt", "/root", "/home", "/boot", "/srv")
HOST_FILE = "setup-address.txt"


def port() -> int:
    try:
        return int(config.env("SETUP_PORT", "8765"))
    except ValueError:
        return 8765


# ------------------------------------------------------------------ folders
def roots() -> list[str]:
    """The folders mounted into the container from the NAS (docker volumes)."""
    forced = os.environ.get("SETUP_ROOTS")
    if forced:
        return [r for r in forced.split(",") if r]
    found = []
    try:
        with open("/proc/self/mountinfo", encoding="utf-8") as f:
            for line in f:
                mp = line.split()[4].replace("\\040", " ")
                if mp == "/" or mp == config.env("CONFIG_DIR", "/config") or \
                        any(mp == s or mp.startswith(s + "/") for s in SYSTEM):
                    continue
                found.append(mp)
    except OSError:
        pass
    found = sorted(set(found))
    # a volume inside another volume is reachable by browsing; keep the top ones
    return [m for m in found if not any(m != o and m.startswith(o.rstrip("/") + "/") for o in found)] or ["/"]


def _join(a: str, b: str) -> str:
    return a.rstrip("/") + "/" + b


def _inside(path: str, allowed: list[str]) -> bool:
    real = os.path.normcase(os.path.realpath(path))
    for r in allowed:
        root = os.path.normcase(os.path.realpath(r))
        if real == root or real.startswith(root.rstrip(os.sep) + os.sep):
            return True
    return False


def _rotational(dev_dir: str, depth: int = 0) -> bool | None:
    """True for a spinning disk, False for SSD/NVMe, None when unknown. Follows RAID/LVM to the disks."""
    if depth > 4 or not os.path.isdir(dev_dir):
        return None
    slaves = os.path.join(dev_dir, "slaves")
    if os.path.isdir(slaves) and os.listdir(slaves):
        kinds = [_rotational(os.path.realpath(os.path.join(slaves, s)), depth + 1) for s in os.listdir(slaves)]
        if any(k is True for k in kinds):
            return True
        return False if kinds and all(k is False for k in kinds) else None
    for q in (os.path.join(dev_dir, "queue", "rotational"), os.path.join(dev_dir, "..", "queue", "rotational")):
        try:
            with open(q) as f:
                return f.read().strip() == "1"
        except OSError:
            continue
    return None


def disk_info(path: str) -> dict:
    info: dict = {"path": path, "exists": os.path.isdir(path)}
    probe = path
    while probe and not os.path.isdir(probe):
        probe = os.path.dirname(probe.rstrip("/")) or "/"
    try:
        st = os.stat(probe)
        du = shutil.disk_usage(probe)
        info.update(disk=f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}" if hasattr(os, "major") else str(st.st_dev),
                    free=du.free, total=du.total, uid=st.st_uid, gid=st.st_gid,
                    writable=os.access(probe, os.W_OK))
        if hasattr(os, "major"):
            rot = _rotational(os.path.realpath(f"/sys/dev/block/{os.major(st.st_dev)}:{os.minor(st.st_dev)}"))
            info["kind"] = {True: "HDD", False: "SSD", None: ""}[rot]
    except OSError as e:
        info["error"] = str(e)
    return info


# ------------------------------------------------------------------ server
class SetupServer:
    def __init__(self, token: str | None = None, bot_running: bool = False):
        self.token = token                 # None on first start: open to the local network
        self.bot_running = bot_running
        self.saved = asyncio.Event()
        self.runner: web.AppRunner | None = None
        self.expires = time.monotonic() + 1800 if token else None

    # --- lifecycle
    async def start(self) -> None:
        app = web.Application(middlewares=[self._guard])
        app.add_routes([
            web.get("/", self.page),
            web.get("/api/state", self.state),
            web.get("/api/dirs", self.dirs),
            web.post("/api/mkdir", self.mkdir),
            web.post("/api/test/telegram", self.test_telegram),
            web.post("/api/find-me", self.find_me),
            web.post("/api/test/tmdb", self.test_tmdb),
            web.post("/api/test/jellyfin", self.test_jellyfin),
            web.post("/api/save", self.save),
        ])
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        await web.TCPSite(self.runner, "0.0.0.0", port()).start()
        log.info("setup page listening on port %s", port())

    async def stop(self) -> None:
        if self.runner:
            await self.runner.cleanup()
            self.runner = None

    @web.middleware
    async def _guard(self, request: web.Request, handler):
        if self.token:
            if self.expires and time.monotonic() > self.expires:
                return web.Response(status=410, text="This link has expired. Send /setup to the bot for a new one.")
            given = request.query.get("t") or request.cookies.get("downsort_setup")
            if not given or not secrets.compare_digest(given, self.token):
                return web.Response(status=403, text="Open the link the bot sent you (/setup in Telegram).")
        resp = await handler(request)
        if self.token and request.query.get("t"):
            resp.set_cookie("downsort_setup", self.token, httponly=True, samesite="Strict", max_age=1800)
        resp.headers["Cache-Control"] = "no-store"
        return resp

    # --- pages
    async def page(self, request: web.Request) -> web.Response:
        try:
            with open(os.path.join(config.env("CONFIG_DIR", "/config"), HOST_FILE), "w") as f:
                f.write(request.host)      # remembered so /setup can send a working link later
        except OSError:
            pass
        with open(PAGE, encoding="utf-8") as f:
            return web.Response(text=f.read(), content_type="text/html")

    async def state(self, request: web.Request) -> web.Response:
        config.missing_required()           # refresh the file values
        values = {}
        for k in FIELDS:
            v = config.env(k)
            values[k] = {"set": bool(v)} if k in SECRETS else v
        rs = roots()
        suggest = {}
        media = next((r for r in rs if "media" in r.lower()), rs[0] if rs else "/")
        dl = next((r for r in rs if "download" in r.lower()), "")
        for name, opts in (("MOVIES_DIR", ("movies", "Movies", "סרטים", "films", "Films")),
                           ("SERIES_DIR", ("series", "Series", "tv", "TV", "TV Shows", "Shows", "סדרות"))):
            hit = next((_join(media, o) for o in opts if os.path.isdir(_join(media, o))), "")
            suggest[name] = hit or _join(media, opts[0])
        suggest["TEMP_DIR"] = _join(dl or media, ".downsort-incomplete" if not dl else "incomplete")
        suggest["OTHER_DIR"] = _join(dl or media, "other")
        return web.json_response({"version": __version__, "first_run": not self.bot_running,
                                  "values": values, "roots": [disk_info(r) for r in rs], "suggest": suggest,
                                  "tz": os.environ.get("TZ", "")})

    async def dirs(self, request: web.Request) -> web.Response:
        rs = roots()
        path = request.query.get("path") or rs[0]
        if not _inside(path, rs):
            return web.json_response({"error": "outside the mounted folders"}, status=400)
        if not os.path.isdir(path):         # not created yet (saving creates it): report its disk
            return web.json_response({"path": path, "missing": True, "info": disk_info(path), "dirs": [],
                                      "parent": os.path.dirname(path.rstrip("/")) or "/"})
        try:
            subs = sorted((e.name for e in os.scandir(path) if e.is_dir() and not e.name.startswith(("@", "#"))),
                          key=str.lower)
        except OSError as e:
            return web.json_response({"error": str(e)}, status=400)
        return web.json_response({"path": path, "info": disk_info(path), "dirs": subs,
                                  "parent": None if path in rs else os.path.dirname(path.rstrip("/")) or "/"})

    async def mkdir(self, request: web.Request) -> web.Response:
        body = await request.json()
        path = _join(body.get("parent", ""), body.get("name", "").strip().strip("/"))
        if not body.get("name") or not _inside(os.path.dirname(path), roots()):
            return web.json_response({"error": "not allowed here"}, status=400)
        try:
            os.makedirs(path, exist_ok=True)
        except OSError as e:
            return web.json_response({"error": str(e)}, status=400)
        return web.json_response({"path": path})

    # --- checks
    @staticmethod
    def _secret(body: dict, key: str) -> str:
        """A typed value, or the saved one when the field was left empty."""
        return (body.get(key) or "").strip() or config.env(key)

    async def test_telegram(self, request: web.Request) -> web.Response:
        body = await request.json()
        token = self._secret(body, "TG_BOT_TOKEN")
        if not token:
            return web.json_response({"ok": False, "error": "Paste the bot token first."})
        async with aiohttp.ClientSession() as s:
            try:
                async with s.get(f"https://api.telegram.org/bot{token}/getMe", timeout=15) as r:
                    data = await r.json()
            except Exception as e:  # noqa: BLE001
                return web.json_response({"ok": False, "error": f"Telegram is not reachable: {e}"})
        if not data.get("ok"):
            return web.json_response({"ok": False, "error": "Telegram rejected the bot token. Copy it again "
                                                             "from @BotFather (/mybots → your bot → API Token)."})
        bot = data["result"]
        api_id, api_hash = (body.get("TG_API_ID") or config.env("TG_API_ID")).strip(), \
            self._secret(body, "TG_API_HASH")
        api = "skipped"
        if api_id.isdigit() and api_hash:
            api = await self._check_api(int(api_id), api_hash, token)
        return web.json_response({"ok": api in ("ok", "skipped"), "bot": bot.get("username"),
                                  "name": bot.get("first_name"), "api": api})

    @staticmethod
    async def _check_api(api_id: int, api_hash: str, token: str) -> str:
        from telethon import TelegramClient, errors
        from telethon.sessions import StringSession
        client = TelegramClient(StringSession(), api_id, api_hash)
        try:
            await asyncio.wait_for(client.start(bot_token=token), 30)
            return "ok"
        except (errors.ApiIdInvalidError, errors.ApiIdPublishedFloodError):
            return "The api_id / api_hash pair is wrong. Copy both again from my.telegram.org → API development tools."
        except Exception as e:  # noqa: BLE001
            return f"Could not check api_id/api_hash: {e}"
        finally:
            try:
                await client.disconnect()
            except Exception:  # noqa: BLE001
                pass

    async def find_me(self, request: web.Request) -> web.Response:
        """Users who just messaged the bot, so nobody has to look up their numeric id."""
        body = await request.json()
        token = self._secret(body, "TG_BOT_TOKEN")
        async with aiohttp.ClientSession() as s:
            try:
                async with s.get(f"https://api.telegram.org/bot{token}/getUpdates",
                                 params={"timeout": 0, "allowed_updates": '["message"]'}, timeout=15) as r:
                    data = await r.json()
            except Exception as e:  # noqa: BLE001
                return web.json_response({"ok": False, "error": str(e)})
        if not data.get("ok"):
            return web.json_response({"ok": False, "error": data.get("description", "Telegram refused")})
        people = {}
        for u in data.get("result", []):
            frm = (u.get("message") or {}).get("from") or {}
            if frm.get("id") and not frm.get("is_bot"):
                name = " ".join(x for x in (frm.get("first_name"), frm.get("last_name")) if x)
                people[frm["id"]] = {"id": frm["id"], "name": name, "username": frm.get("username") or ""}
        return web.json_response({"ok": True, "users": list(people.values())})

    async def test_tmdb(self, request: web.Request) -> web.Response:
        key = self._secret(await request.json(), "TMDB_API_KEY")
        if not key:
            return web.json_response({"ok": False, "error": "Paste the key first."})
        headers, params = ({"Authorization": f"Bearer {key}"}, {}) if key.startswith("eyJ") else ({}, {"api_key": key})
        async with aiohttp.ClientSession() as s:
            try:
                async with s.get("https://api.themoviedb.org/3/configuration", headers=headers, params=params,
                                 timeout=15) as r:
                    ok = r.status == 200
            except Exception as e:  # noqa: BLE001
                return web.json_response({"ok": False, "error": f"TMDB is not reachable: {e}"})
        return web.json_response({"ok": ok, "error": "" if ok else "TMDB rejected this key."})

    async def test_jellyfin(self, request: web.Request) -> web.Response:
        body = await request.json()
        url = (body.get("JELLYFIN_URL") or "").strip().rstrip("/")
        key = self._secret(body, "JELLYFIN_API_KEY")
        if not url.startswith(("http://", "https://")) or not key:
            return web.json_response({"ok": False, "error": "Fill in the address (http://...) and the API key."})
        h = {"X-Emby-Token": key}
        async with aiohttp.ClientSession() as s:
            try:
                async with s.get(f"{url}/System/Info", headers=h, timeout=15) as r:
                    if r.status in (401, 403):
                        return web.json_response({"ok": False, "error": "Jellyfin rejected the API key."})
                    info = await r.json()
                async with s.get(f"{url}/Library/VirtualFolders", headers=h, timeout=15) as r:
                    libs = await r.json() if r.status == 200 else []
            except Exception as e:  # noqa: BLE001
                return web.json_response({"ok": False, "error": f"Jellyfin is not reachable at {url}: {e}"})
        return web.json_response({"ok": True, "version": info.get("Version"), "name": info.get("ServerName"),
                                  "libraries": [{"name": lib.get("Name"), "type": lib.get("CollectionType") or "",
                                                 "paths": lib.get("Locations") or []} for lib in libs]})

    # --- save
    async def save(self, request: web.Request) -> web.Response:
        body = await request.json()
        current = config.read_file(config.settings_path())
        values = {}
        for k in FIELDS:
            v = str(body.get(k, "")).strip()
            if k in SECRETS and not v:
                v = current.get(k, "")          # left empty: keep the saved secret
            values[k] = v
        try:
            config.load(values)
        except config.ConfigError as e:
            return web.json_response({"ok": False, "errors": [x.strip(" -") for x in str(e).splitlines()]})
        for k in ("MOVIES_DIR", "SERIES_DIR", "TEMP_DIR", "OTHER_DIR"):
            try:
                os.makedirs(values[k], exist_ok=True)
            except OSError as e:
                return web.json_response({"ok": False, "errors": [f"{k}: cannot create {values[k]}: {e}"]})
        config.write_file(config.settings_path(), values)
        log.info("settings saved by the setup page")
        asyncio.get_running_loop().call_later(1.0, self.saved.set)
        return web.json_response({"ok": True, "restart": self.bot_running})


async def wait_for_setup() -> None:
    """First start without settings: serve the page until it saves them."""
    srv = SetupServer()
    await srv.start()
    log.warning("Downsort is not set up yet. Open http://<this-server's-address>:%s in a browser.", port())
    await srv.saved.wait()
    await srv.stop()


def new_token() -> str:
    return secrets.token_urlsafe(18)
