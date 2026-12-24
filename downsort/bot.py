"""The Telegram side: receives files, shows live progress, files them into the library."""
from __future__ import annotations

import asyncio
import errno
import itertools
import logging
import os
import shutil
import time
from dataclasses import dataclass, field

import aiohttp
from telethon import Button, TelegramClient, errors, events, functions, types

from . import __version__, naming, quality, subs, ui, updates
from .config import Config
from .jellyfin import Jellyfin, JellyfinError
from .metadata import Lookup, Match
from .organize_ui import OrganizeMixin
from .config import MODES
from .scheduler import Scheduler, Settings, Slot
from .transfer import Control, Progress, download

log = logging.getLogger("downsort")
LANG_NAMES = {"heb": "Hebrew", "eng": "English", "ara": "Arabic", "rus": "Russian", "fre": "French",
              "spa": "Spanish", "ger": "German"}
EDIT_EVERY = 3.0
_ids = itertools.count(1)


@dataclass
class Job:
    id: str
    chat_id: int
    user_id: int
    message: object
    filename: str
    ext: str
    size: int
    caption: str
    is_video: bool
    status_msg: object = None
    parsed: naming.Parsed | None = None
    match: Match | None = None
    kind: str = "movie"              # movie | series | other
    kind_forced: bool = False
    rename_text: str = ""
    state: str = "queued"            # queued downloading moving done failed cancelled
    progress: Progress | None = None
    task: asyncio.Task | None = None
    post_task: asyncio.Task | None = None
    temp: str = ""
    dest: str = ""
    error: str = ""
    took: float = 0.0
    jelly_line: str = ""
    subs_line: str = ""
    warnings: list[str] = field(default_factory=list)
    last_edit: float = 0.0
    last_text: str = ""
    ctl: Control | None = None
    boost: bool = False
    user_paused: bool = False
    keep_filename: bool = False      # "keep the name it downloaded with"
    name_future: asyncio.Future | None = None
    name_deadline: float = 0.0
    move_done: int = 0               # bytes copied to the library disk so far
    replace: str = ""                # library file this download replaces (it is better)
    replaced: str = ""               # label of the copy that was replaced, for the summary
    dup_old: str = ""                # the copy already in the library (duplicate check)
    dup_text: str = ""               # why the download was skipped

    # --- naming -----------------------------------------------------------------
    @property
    def title(self) -> str:
        if self.match:
            return self.match.title
        return self.parsed.title if self.parsed else self.filename

    @property
    def year(self) -> int | None:
        if self.match and self.match.year:
            return self.match.year
        return self.parsed.year if self.parsed else None

    def display_name(self) -> str:
        if self.kind == "other" or self.keep_filename:
            return self.filename
        p = self.parsed
        if self.kind == "series" and p and p.episode is not None:
            code = f"S{p.season or 1:02d}E{p.episode:02d}" + (f"-E{p.episode_end:02d}" if p.episode_end else "")
            return f"{self.title} {code}"
        return f"{self.title} ({self.year})" if self.year else self.title


class Bot(OrganizeMixin):
    def __init__(self, cfg: Config):
        self.cfg = cfg
        os.makedirs(cfg.config_dir, exist_ok=True)
        self.client = TelegramClient(os.path.join(cfg.config_dir, "downsort"), cfg.api_id, cfg.api_hash,
                                     connection_retries=None, retry_delay=5, request_retries=8,
                                     flood_sleep_threshold=120)
        self.jobs: dict[str, Job] = {}
        self.awaiting_rename: dict[int, str] = {}   # user id -> job id
        self.http: aiohttp.ClientSession | None = None
        self.jf: Jellyfin | None = None
        self.lookup: Lookup | None = None
        self.state = updates.State(cfg.config_dir)
        self.awaiting_review_name: set[int] = set()
        # settings changed in /settings are kept in state.json and win over the .env defaults
        saved = self.state.get("settings") or {}
        self.prefs = {"parallel": int(saved.get("parallel", cfg.max_parallel)),
                      "mode": saved.get("mode", cfg.download_mode) if saved.get("mode") in MODES else cfg.download_mode,
                      "name": saved.get("name", cfg.name_prompt)}
        self.sched = Scheduler(Settings(self.prefs["parallel"], self.prefs["mode"]))
        self._flood_notice_until = 0.0

    # ------------------------------------------------------------------ startup
    async def run(self) -> None:
        self.http = aiohttp.ClientSession()
        if self.cfg.jellyfin_enabled:
            self.jf = Jellyfin(self.http, self.cfg.jellyfin_url, self.cfg.jellyfin_api_key)
        self.lookup = Lookup(self.http, self.cfg.tmdb_api_key, self.cfg.tmdb_language, self.jf)
        for d in (self.cfg.temp_dir, self.cfg.fallback_temp_dir, self.cfg.movies_dir, self.cfg.series_dir):
            if not d:
                continue
            try:
                os.makedirs(d, exist_ok=True)
            except OSError as e:
                log.error("cannot create %s: %s", d, e)
        self._clean_temp()
        try:
            await self.client.start(bot_token=self.cfg.bot_token)
        except (errors.AccessTokenInvalidError, errors.AccessTokenExpiredError):
            log.error("Telegram rejected TG_BOT_TOKEN. Copy the token again from @BotFather.")
            raise SystemExit(2)
        except errors.ApiIdInvalidError:
            log.error("Telegram rejected TG_API_ID / TG_API_HASH. Copy them again from https://my.telegram.org.")
            raise SystemExit(2)
        me = await self.client.get_me()
        log.info("logged in as @%s, %d allowed user(s)", me.username, len(self.cfg.allowed_users))
        for line in (await self.setup_report()).splitlines():
            log.info("setup: %s", line.replace("<b>", "").replace("</b>", "").replace("<code>", "")
                     .replace("</code>", ""))
        await self._set_commands()
        self._register()
        await self.notify_startup()
        if self.cfg.update_check:
            asyncio.create_task(self.update_loop())
        if self.cfg.organize_auto:
            asyncio.create_task(self.organize_loop())
        try:
            await self.client.run_until_disconnected()
        finally:
            await self.http.close()

    # ------------------------------------------------------------------ notices
    async def _broadcast(self, text: str, buttons=None) -> None:
        for uid in self.cfg.allowed_users:
            try:
                await self.client.send_message(uid, text, parse_mode="html", link_preview=False, buttons=buttons)
            except Exception as e:  # noqa: BLE001 - e.g. the user never pressed Start
                log.warning("cannot notify %s: %s", uid, e)

    def _save_active(self) -> None:
        active = [j.display_name() for j in self.jobs.values()
                  if j.state in ("queued", "downloading", "naming", "moving")]
        self.state.set("active", active)

    async def _check_update(self) -> str:
        """Returns a notice line when a newer version exists that was not announced yet."""
        rel = await updates.latest_release(self.http)
        if not rel or not updates.is_newer(rel["version"]):
            return ""
        if self.state.get("announced_version") == rel["version"]:
            return ""
        self.state.set("announced_version", rel["version"])
        link = f' · <a href="{rel["url"]}">release notes</a>' if rel["url"] else ""
        head = f"🆕 <b>Update available: v{ui.esc(rel['version'])}</b> (you run v{__version__}){link}\n"
        if self.cfg.can_self_update:
            return head + "Tap ⬆️ <b>Update now</b> (about a minute), or send /update later."
        return head + ("Update: <code>docker compose pull &amp;&amp; docker compose up -d</code>, "
                       "or Redeploy with \"pull the latest image\" on your NAS.")

    def _update_buttons(self):
        return [[Button.inline("⬆️ Update now", b"up:go")]] if self.cfg.can_self_update else None

    async def self_update(self, event, force: bool = False) -> None:
        """Ask Watchtower to pull the new image and recreate this container."""
        if not self.cfg.can_self_update:
            await event.respond("Automatic updates are not set up. See \"Automatic updates\" in the README, "
                                "or update with <code>docker compose pull &amp;&amp; docker compose up -d</code>.",
                                parse_mode="html")
            return
        busy = [j for j in self.jobs.values() if j.state in ("downloading", "moving")]
        if busy and not force:
            await event.respond(f"⚠️ {len(busy)} download(s) in progress would be cut off.",
                                buttons=[[Button.inline("⬆️ Update anyway", b"up:force")]])
            return
        self.state.set("updating_from", __version__)
        await event.respond("⬆️ Updating… I'll message you when I'm back (about a minute).")
        try:
            async with self.http.post(f"{self.cfg.watchtower_url}/v1/update",
                                      headers={"Authorization": f"Bearer {self.cfg.watchtower_token}"},
                                      timeout=aiohttp.ClientTimeout(total=600)) as r:
                status = r.status
        except Exception as e:  # noqa: BLE001 - normally we are stopped before the answer comes
            status = None
            log.info("update request ended: %s", e)
        if status is not None and status >= 400:
            self.state.set("updating_from", None)
            await event.respond(f"❌ Watchtower refused the update (HTTP {status}): check WATCHTOWER_TOKEN.")
        elif status is not None:
            self.state.set("updating_from", None)
            await event.respond("✅ No newer image was found: you already run the latest version.")

    async def notify_startup(self) -> None:
        interrupted = self.state.get("active") or []
        self.state.set("active", [])
        if not self.cfg.notify_startup:
            return
        report = await self.setup_report()
        problems = [l for l in report.splitlines() if l.startswith("❌")]
        lines = [f"🟢 <b>Downsort v{__version__} is online</b>", f"🕒 {time.strftime('%d/%m/%Y %H:%M')}"]
        before = self.state.get("updating_from")
        if before:
            self.state.set("updating_from", None)
            lines.append(f"⬆️ Updated from v{ui.esc(before)}" if before != __version__
                         else "⬆️ Restarted, the version did not change")
        lines.append("\n".join(problems) if problems else "✅ All checks passed (/setup for details)")
        if interrupted:
            lines.append("\n⚠️ <b>Interrupted by the restart</b>, please forward again:")
            lines += [f"• {ui.esc(n)}" for n in interrupted[:20]]
        if self.cfg.update_check:
            note = await self._check_update()
            if note:
                lines.append("\n" + note)
                await self._broadcast("\n".join(lines), self._update_buttons())
                return
        await self._broadcast("\n".join(lines))

    async def update_loop(self) -> None:
        while True:
            await asyncio.sleep(12 * 3600)
            try:
                note = await self._check_update()
                if note:
                    await self._broadcast(note, self._update_buttons())
            except Exception as e:  # noqa: BLE001
                log.debug("update loop: %s", e)

    def _clean_temp(self) -> None:
        """Leftovers of downloads interrupted by a restart (one .part file per download)."""
        for d in {self.cfg.temp_dir, self.cfg.fallback_temp_dir} - {""}:
            try:
                for n in os.listdir(d):
                    if n.endswith((".part", ".downsort-copy")):
                        os.remove(os.path.join(d, n))
            except OSError:
                pass

    async def _set_commands(self) -> None:
        cmds = [("status", "What is downloading now"), ("pause", "Pause all downloads"),
                ("resume", "Resume all downloads"), ("cancel", "Cancel all active downloads"),
                ("settings", "Downloads at once, speed, naming"),
                ("organize", "Tidy the movie and series folders"), ("undo_organize", "Undo the last tidy"),
                ("setup", "Check the configuration"), ("update", "Update to the latest version"),
                ("help", "How to use the bot")]
        commands = [types.BotCommand(c, d) for c, d in cmds]
        # Set every scope a previous bot on this token may have left behind (a narrower scope
        # wins over the default one in the Telegram menu), then each allowed user's chat.
        scopes = [types.BotCommandScopeDefault(), types.BotCommandScopeUsers()]
        for uid in self.cfg.allowed_users:
            try:
                scopes.append(types.BotCommandScopePeer(await self.client.get_input_entity(uid)))
            except Exception as e:  # noqa: BLE001 - the user never opened the chat yet
                log.debug("no peer scope for %s: %s", uid, e)
        ok = 0
        for scope in scopes:
            for lang in ("", "en", "he"):
                try:
                    if lang:   # a language-specific list would hide ours; clear it
                        await self.client(functions.bots.ResetBotCommandsRequest(scope=scope, lang_code=lang))
                    else:
                        await self.client(functions.bots.SetBotCommandsRequest(
                            scope=scope, lang_code="", commands=commands))
                        ok += 1
                except Exception as e:  # noqa: BLE001
                    log.warning("could not set the command menu (%s): %s", type(scope).__name__, e)
        log.info("command menu set for %d scope(s): %s", ok, " ".join("/" + c for c, _ in cmds))

    def _allowed(self, user_id: int | None) -> bool:
        return user_id in self.cfg.allowed_users

    def _register(self) -> None:
        c = self.client
        c.add_event_handler(self.on_command, events.NewMessage(incoming=True, pattern=r"^/\w+"))
        c.add_event_handler(self.on_message, events.NewMessage(incoming=True))
        c.add_event_handler(self.on_button, events.CallbackQuery())

    # ------------------------------------------------------------------ handlers
    async def on_command(self, event) -> None:
        if not self._allowed(event.sender_id):
            await event.reply(f"⛔ This bot is private.\nYour Telegram id is <code>{event.sender_id}</code>: "
                              "ask the owner to add it to ALLOWED_USERS.", parse_mode="html")
            raise events.StopPropagation
        cmd = event.raw_text.split()[0][1:].split("@")[0].lower()
        if cmd in ("start", "help"):
            await event.reply(ui.HELP, parse_mode="html")
        elif cmd == "status":
            await event.reply(self.status_report(), parse_mode="html")
        elif cmd == "setup":
            msg = await event.reply("🔧 Checking the configuration…")
            await msg.edit(await self.setup_report(), parse_mode="html",
                           buttons=[[Button.inline("⚙️ Change settings (web page)", b"web:open")]])
        elif cmd == "organize":
            await self.cmd_organize(event)
        elif cmd == "undo_organize":
            await self.do_undo(event.chat_id)
        elif cmd == "cancel":
            n = 0
            for job in list(self.jobs.values()):
                if job.state in ("queued", "downloading") and job.task:
                    job.task.cancel()
                    n += 1
            await event.reply(f"✖ Cancelled {n} download(s)." if n else "Nothing to cancel.")
        elif cmd == "pause":
            self.sched.paused_all = True
            self.reschedule()
            self.refresh_all()
            await event.reply("⏸ All downloads paused. Send /resume to continue "
                              "(nothing is lost, they continue where they stopped).")
        elif cmd == "resume":
            self.sched.paused_all = False
            for j in self.jobs.values():
                j.user_paused = False
            self.reschedule()
            self.refresh_all()
            await event.reply("▶️ Resuming all downloads.")
        elif cmd == "update":
            rel = await updates.latest_release(self.http)
            if rel and not updates.is_newer(rel["version"]) and "force" not in event.raw_text:
                await event.reply(f"✅ You run the latest version (v{__version__}).")
            else:
                await self.self_update(event)
        elif cmd == "settings":
            await event.reply(self.settings_text(), parse_mode="html", buttons=self.settings_buttons())
        else:
            await event.reply("Unknown command. Send /help to see what I can do.")
        raise events.StopPropagation

    async def open_setup_page(self, event) -> None:
        """Serve the setup page for 30 minutes behind a one-time link; saving restarts the bot."""
        from . import setup_web
        if getattr(self, "_web", None):
            await self._web.stop()
        token = setup_web.new_token()
        srv = setup_web.SetupServer(token=token, bot_running=True)
        try:
            await srv.start()
        except OSError as e:
            await event.answer(f"Could not open port {setup_web.port()}: {e}", alert=True)
            return
        self._web = srv
        try:
            with open(os.path.join(self.cfg.config_dir, setup_web.HOST_FILE)) as f:
                host = f.read().strip()
        except OSError:
            host = f"YOUR-SERVER-ADDRESS:{setup_web.port()}"
        await event.answer()
        await event.respond(
            f"⚙️ <b>Settings page</b> (works for 30 minutes):\n<code>http://{ui.esc(host)}/?t={token}</code>\n\n"
            "Open it in a browser on your home network. Saving restarts the bot.\n"
            f"Port {setup_web.port()} must be published in docker-compose.yml (<code>ports:</code>).",
            parse_mode="html", link_preview=False)

        async def close_later():
            done = asyncio.create_task(srv.saved.wait())
            try:
                await asyncio.wait_for(done, 1800)
            except asyncio.TimeoutError:
                await srv.stop()
                return
            await srv.stop()
            log.info("settings changed on the setup page: restarting")
            for uid in self.cfg.allowed_users:
                try:
                    await self.client.send_message(uid, "⚙️ Settings saved. Restarting…")
                except Exception:  # noqa: BLE001
                    pass
            await asyncio.sleep(1)
            os._exit(0)                 # docker's restart policy starts us again with the new settings
        asyncio.create_task(close_later())

    async def on_message(self, event) -> None:
        msg = event.message
        if not self._allowed(event.sender_id):
            if event.is_private:
                await event.reply(f"⛔ This bot is private.\nYour Telegram id is <code>{event.sender_id}</code>: "
                                  "ask the owner to add it to ALLOWED_USERS.", parse_mode="html")
            return
        if msg.file and not isinstance(msg.media, (types.MessageMediaWebPage,)) and not msg.sticker:
            await self.new_job(event)
            return
        text = (msg.raw_text or "").strip()
        if event.sender_id in self.awaiting_review_name and text:
            self.awaiting_review_name.discard(event.sender_id)
            await self.on_review_name(event, text)
            return
        job_id = self.awaiting_rename.pop(event.sender_id, None)
        if job_id and text:
            await self.apply_rename(event, job_id, text)
            return
        if text:
            await event.reply("Send or forward me a video file (movie or episode). /help for details.")

    async def on_button(self, event) -> None:
        if not self._allowed(event.sender_id):
            await event.answer("This bot is private.", alert=True)
            return
        data = event.data.decode()
        if data.startswith("og:"):
            await self.on_organize_button(event, data)
            return
        if data.startswith("st:"):
            await self.on_settings_button(event, data)
            return
        if data in ("up:go", "up:force"):
            await event.answer()
            await self.self_update(event, force=data == "up:force")
            return
        if data == "web:open":
            await self.open_setup_page(event)
            return
        action, _, job_id = data.partition(":")
        job = self.jobs.get(job_id)
        if not job:
            await event.answer("This download is no longer tracked (the bot restarted).", alert=True)
            return
        if action == "x":
            if job.task and job.state in ("queued", "downloading"):
                job.task.cancel()
                await event.answer("Cancelling…")
            else:
                await event.answer("Already finished.")
        elif action in ("p", "b", "o"):
            if job.state not in ("queued", "downloading"):
                await event.answer("Already downloaded.")
                return
            if action == "p":
                job.user_paused = not job.user_paused
                await event.answer("Paused." if job.user_paused else "Resuming…")
            elif action == "b":
                job.boost = not job.boost
                await event.answer("🚀 Boosted." if job.boost else "Back to the normal speed.")
            else:
                if self.sched.only == job.id:
                    self.sched.only = None
                    await event.answer("All downloads run again.")
                else:
                    self.sched.only, job.user_paused = job.id, False
                    await event.answer("⚡ Only this one runs now, at full speed.")
            self.reschedule()
            self.refresh_all()
        elif action in ("dr", "dk"):
            if job.state != "skipped":
                await event.answer("Already started.")
                return
            job.replace = job.dup_old if action == "dr" and os.path.exists(job.dup_old) else ""
            job.state = "queued"
            job.warnings = [("♻️ Replaces the copy you have when done." if job.replace
                             else "📚 Kept next to the copy you have as a second version.")]
            await event.answer("Downloading…")
            await self.update(job, force=True)
            job.task = asyncio.create_task(self.process(job))
        elif action in ("nt", "nc", "nf"):
            if job.name_future and not job.name_future.done():
                job.name_future.set_result(action[1])
                await event.answer("👍")
            else:
                await event.answer("Already named.")
        elif action in ("movie", "series"):
            job.kind, job.kind_forced = action, True
            await event.answer("Switched to " + ("movie" if action == "movie" else "series") + ".")
            await self.identify(job)
            if job.state in ("queued", "downloading", "naming"):
                await self.check_duplicate(job, started=True)
            if job.state == "done":
                await self.relocate(job)
            await self.update(job, force=True)
        elif action == "rn":
            self.awaiting_rename[event.sender_id] = job.id
            await event.answer()
            hint = "Fallout S01E05" if job.kind == "series" else "Inception 2010"
            await self.client.send_message(
                job.chat_id, f"✏️ Send the correct name for <b>{ui.esc(job.display_name())}</b>, "
                             f"for example <code>{hint}</code>.", parse_mode="html",
                reply_to=job.status_msg.id, buttons=Button.force_reply(placeholder=hint))

    # ------------------------------------------------------------------ jobs
    async def new_job(self, event) -> None:
        msg = event.message
        f = msg.file
        filename = f.name or f"telegram_{msg.id}{f.ext or ''}"
        ext = (os.path.splitext(filename)[1] or f.ext or "").lower()
        is_video = (f.mime_type or "").startswith("video/") or ext in naming.VIDEO_EXT
        if is_video and ext not in naming.VIDEO_EXT:
            ext = f.ext if (f.ext or "").lower() in naming.VIDEO_EXT else ".mp4"
        job = Job(id=str(next(_ids)), chat_id=event.chat_id, user_id=event.sender_id, message=msg,
                  filename=filename, ext=ext, size=f.size or 0, caption=msg.raw_text or "",
                  is_video=is_video)
        self.jobs[job.id] = job
        self._save_active()
        job.status_msg = await event.reply("🔎 Identifying…")
        await self.identify(job)
        if await self.check_duplicate(job):
            await self.update(job, force=True)       # already have it at least as good: not downloaded
            return
        await self.update(job, force=True)
        job.task = asyncio.create_task(self.process(job))

    # ------------------------------------------------------------------ duplicates
    def find_existing(self, job: Job) -> str:
        """The copy of this movie/episode already in the library ('' when there is none)."""
        if not self.cfg.duplicate_check or job.kind == "other" or not job.is_video or not job.parsed:
            return ""
        p = job.parsed
        if job.kind == "movie":
            folder = os.path.join(self.cfg.movies_dir, os.path.dirname(naming.movie_relpath(job.title, job.year, job.ext)))
            want = None
        else:
            if p.episode is None:
                return ""
            rel = naming.episode_relpath(job.title, p.season or 1, p.episode, job.ext, p.episode_end,
                                         self._series_folder(job.title, job.match.year if job.match else None))
            folder = os.path.dirname(os.path.join(self.cfg.series_dir, rel))
            want = f"s{(p.season or 1):02d}e{p.episode:02d}"
        try:
            names = os.listdir(folder)
        except OSError:
            return ""
        found = []
        for n in names:
            low = n.lower()
            if os.path.splitext(low)[1] not in quality.VIDEO_EXT or low.endswith((".part", ".downsort-old")):
                continue
            if want and want not in low:
                continue
            if job.kind == "movie" and ("dub" in low) != bool(p.dubbed):
                continue          # a dubbed copy next to the original is a second version, not a duplicate
            found.append(os.path.join(folder, n))
        return max(found, key=lambda f: quality._size(f), default="")

    async def check_duplicate(self, job: Job, started: bool = False) -> bool:
        """Compare with the library copy. True = do not download (what we have is as good or better)."""
        old = self.find_existing(job)
        if not old:
            return False
        newq = quality.from_telegram(job.message, job.size, job.filename, job.caption)
        oldq = await asyncio.to_thread(quality.probe, old)
        verdict, why = quality.compare(newq, oldq)
        job.dup_old = old
        if verdict == "better":
            job.replace = old
            job.warnings.append(f"♻️ You already have it ({oldq.label()}). This one is better ({why}), "
                                "so it replaces that copy when done.")
            return False
        if started:               # renamed while downloading: keep going, it becomes a second version
            job.warnings.append(f"📚 You already have it ({oldq.label()}), {why}: this one is kept as a "
                                "second version.")
            return False
        job.state = "skipped"
        job.dup_text = (f"📚 <b>Already in your library</b>\n"
                        f"<code>{ui.esc(self._location(old))}</code>\n"
                        f"You have: {oldq.label()}\nYou sent: {newq.label()}\n\n"
                        f"Not downloaded: {why}.")
        log.info("skipped %s: library copy %s is as good (%s)", job.filename, old, why)
        return True

    async def identify(self, job: Job) -> None:
        if not job.is_video:
            job.kind = "other"
            return
        job.replace = ""
        text = job.rename_text or job.caption
        job.parsed = naming.parse(text, "" if job.rename_text else job.filename)
        if not job.kind_forced:
            job.kind = "series" if job.parsed.is_series else "movie"
        job.match = await self.lookup.find(job.kind, job.parsed.title, job.parsed.year)
        job.warnings = []
        if job.rename_text and not job.match and (job.caption or job.filename):
            # a typed name TMDB does not know (a typo, "Venome 3"): try the original caption/file name
            orig = naming.parse(job.caption, job.filename)
            hit = await self.lookup.find(job.kind, orig.title, orig.year)
            if hit and hit.sure:
                job.match = hit
                job.warnings.append(f"TMDB did not know “{ui.esc(job.parsed.title)}”, so the original "
                                    f"name was used: {ui.esc(hit.title)} ({hit.year or '?'}). "
                                    "Tap ✏️ Rename again if that is wrong.")
                return
        if job.kind == "series" and job.parsed.episode is None:
            job.warnings.append("No episode number found: tap ✏️ Rename and send e.g. "
                                f"<code>{ui.esc(job.title)} S01E01</code>.")
        if not (job.caption or job.rename_text):
            job.warnings.append("No caption, so the name comes from the file name. "
                                "Tap ✏️ Rename if it is wrong.")
        elif not job.match:
            job.warnings.append("Not found on TMDB: the name " + ("you typed" if job.rename_text else "from the caption") + " is used.")

    async def process(self, job: Job) -> None:
        cfg = self.cfg
        job.ctl = Control()
        self.reschedule()
        try:
            await job.ctl.running.wait()            # queued until the scheduler lets it run
            job.state = "downloading"
            job.temp = self._pick_temp(job)
            job.progress = Progress(job.size)
            ticker = asyncio.create_task(self._ticker(job))
            try:
                await download(self.client, job.message, job.temp, job.size, job.progress, job.ctl,
                               max_retries=cfg.max_retries, refetch=lambda: self._refetch(job),
                               on_flood=self._on_flood)
            finally:
                ticker.cancel()
            job.took = job.progress.elapsed()
            job.state = "naming"
            self.reschedule()                      # free the slot for the next download
            await self.choose_name(job)
            job.state = "moving"
            await self.update(job, force=True)
            if job.replace and (not os.path.exists(job.replace) or os.path.dirname(
                    self.destination(job, avoid=job.replace)) != os.path.dirname(job.replace)):
                job.replace = ""                   # renamed to something else: nothing to replace
            job.dest = self.destination(job, avoid=job.replace)
            ticker = asyncio.create_task(self._ticker(job))
            try:
                if job.replace:
                    job.replaced = await asyncio.to_thread(_replace, job.temp, job.dest, job.replace, job.size,
                                                           cfg.min_free_gb, lambda n: setattr(job, "move_done", n))
                else:
                    await asyncio.to_thread(_move, job.temp, job.dest, job.size, cfg.min_free_gb,
                                            lambda n: setattr(job, "move_done", n))
            finally:
                ticker.cancel()
            job.state = "done"
            log.info("saved %s -> %s (%s in %s)", job.filename, job.dest, ui.human(job.size), ui.duration(job.took))
            await self.update(job, force=True)
            self.start_post(job)
        except asyncio.CancelledError:
            job.state = "cancelled"
            _rm(job.temp)
            await self.update(job, force=True)
        except LibraryFull as e:
            job.state = "failed"
            job.error = (f"{e}\nThe finished file is kept at <code>{ui.esc(job.temp)}</code>: "
                         "free some space and move it by hand, or forward the video again.")
            await self.update(job, force=True)
        except Exception as e:  # noqa: BLE001
            log.exception("job %s failed", job.id)
            job.state = "failed"
            job.error = ui.esc(_friendly(e))
            _rm(job.temp)
            await self.update(job, force=True)
        finally:
            self._save_active()
            self.reschedule()

    # ------------------------------------------------------------------ scheduling
    def reschedule(self) -> None:
        """Tell every waiting/running download whether it may run now and how fast."""
        active = [j for j in self.jobs.values() if j.ctl and j.state in ("queued", "downloading")]
        if self.sched.only and self.sched.only not in {j.id for j in active}:
            self.sched.only = None                  # the "only this one" download has finished
        plan =self.sched.plan([Slot(j.id, int(j.id), j.boost, j.user_paused) for j in active])
        for j in active:
            n = plan.get(j.id)
            if n:
                j.ctl.connections = n
                j.ctl.running.set()
            else:
                j.ctl.running.clear()

    def refresh_all(self) -> None:
        for j in self.jobs.values():
            if j.state in ("queued", "downloading", "naming"):
                asyncio.create_task(self.update(j, force=True))

    async def _on_flood(self, seconds: int) -> None:
        """Telegram said "slow down": pause everything once, resume by itself afterwards."""
        already = self.sched.flooded() > 0
        wait = self.sched.flood(seconds)
        self.reschedule()
        self.refresh_all()
        if not already:
            asyncio.get_running_loop().call_later(wait + 0.5, self._after_flood)
        now = time.monotonic()
        if wait >= 60 and now > self._flood_notice_until:
            self._flood_notice_until = now + wait
            asyncio.create_task(self._broadcast(
                f"⏸ <b>Telegram asked to slow down.</b> Every download is paused for {ui.duration(wait)} "
                "and continues by itself, then runs at the gentle speed for 30 minutes. "
                "Nothing needs to be done."))

    def _after_flood(self) -> None:
        if self.sched.flooded() > 0:                 # a newer, longer wait came in meanwhile
            asyncio.get_running_loop().call_later(self.sched.flooded() + 0.5, self._after_flood)
            return
        self.reschedule()
        self.refresh_all()

    def _pick_temp(self, job: Job) -> str:
        """The fast disk (TEMP_DIR) when the whole file fits there, otherwise the library disk.
        Space still needed by the other running downloads is counted, so two big files can't
        both start on a disk that only fits one."""
        cfg = self.cfg
        need = job.size + cfg.min_free_gb * 1024 ** 3
        tried = []
        for d in dict.fromkeys(x for x in (cfg.temp_dir, cfg.fallback_temp_dir) if x):
            try:
                os.makedirs(d, exist_ok=True)
                free = shutil.disk_usage(d).free
            except OSError as e:
                tried.append(f"{d}: {e}")
                continue
            reserved = sum(j.size - (j.progress.done if j.progress else 0) for j in self.jobs.values()
                           if j is not job and j.state == "downloading" and os.path.dirname(j.temp) == d)
            if free - reserved >= need:
                if d != cfg.temp_dir:
                    job.warnings.append("The download disk is too full for this file, so it goes "
                                        "straight to the library disk.")
                return os.path.join(d, f"downsort-{job.id}-{int(time.time())}.part")
            tried.append(f"{ui.human(max(0, free - reserved))} free in {d}")
        raise RuntimeError(f"not enough disk space: {ui.human(need)} needed "
                           f"({ui.human(job.size)} + {cfg.min_free_gb} GB spare), " + "; ".join(tried))

    # ------------------------------------------------------------------ /settings
    MODE_LABELS = {"gentle": "🐢 Gentle", "normal": "⚖️ Normal", "fast": "🏎 Fast"}
    NAME_LABELS = {"always": "Always ask", "unsure": "Ask if unsure", "never": "Never ask"}

    def settings_text(self) -> str:
        p = self.prefs
        return ("<b>⚙️ Settings</b>\n\n"
                f"<b>Downloads at once:</b> {p['parallel']}\n"
                f"<b>Speed:</b> {self.MODE_LABELS[p['mode']]} ({MODES[p['mode']]} connections per file)\n"
                "<i>Gentle is easiest on Telegram's limits. 🚀 Boost on a download "
                "speeds up just that one.</i>\n"
                f"<b>Name when done:</b> {self.NAME_LABELS[p['name']]}\n\n"
                "Tap to change. Saved right away and kept after restarts.")

    def settings_buttons(self):
        p = self.prefs

        def mark(on: bool, s: str) -> str:
            return f"• {s} •" if on else s
        return [
            [Button.inline(mark(p["parallel"] == n, str(n)), f"st:par:{n}") for n in range(1, 6)],
            [Button.inline(mark(p["mode"] == m, lbl), f"st:mode:{m}") for m, lbl in self.MODE_LABELS.items()],
            [Button.inline(mark(p["name"] == m, lbl), f"st:name:{m}") for m, lbl in self.NAME_LABELS.items()],
        ]

    async def on_settings_button(self, event, data: str) -> None:
        _, key, value = data.split(":", 2)
        if key == "par" and value.isdigit():
            self.prefs["parallel"] = self.sched.settings.parallel = int(value)
        elif key == "mode" and value in MODES:
            self.prefs["mode"] = self.sched.settings.mode = value
        elif key == "name" and value in self.NAME_LABELS:
            self.prefs["name"] = value
        else:
            await event.answer()
            return
        self.state.set("settings", dict(self.prefs))
        self.reschedule()
        self.refresh_all()
        await event.answer("Saved.")
        try:
            await event.edit(self.settings_text(), parse_mode="html", buttons=self.settings_buttons())
        except errors.MessageNotModifiedError:
            pass

    # ------------------------------------------------------------------ which name
    def name_options(self, job: Job) -> list[tuple[str, str]]:
        """(key, resulting name) for each naming choice, best first, without duplicates."""
        out: list[tuple[str, str]] = []
        if job.match:
            out.append(("t", job.display_name()))
        if job.caption.strip():
            p = naming.parse(job.caption, "")
            if p.title:
                if job.kind == "series" and p.episode is not None:
                    name = f"{p.title} S{p.season or 1:02d}E{p.episode:02d}"
                else:
                    name = f"{p.title} ({p.year})" if p.year else p.title
                out.append(("c", name))
        out.append(("f", job.filename))
        seen, uniq = set(), []
        for k, n in out:
            if n.lower() not in seen:
                seen.add(n.lower())
                uniq.append((k, n))
        return uniq

    async def choose_name(self, job: Job) -> None:
        """When the download is done, ask which name to use (NAME_PROMPT / /settings).
        No answer within NAME_TIMEOUT minutes -> the best automatic name."""
        mode = self.prefs["name"]
        if job.kind == "other" or job.rename_text or mode == "never":
            return
        if mode == "unsure" and job.match and job.match.sure and \
                (job.kind != "series" or (job.parsed and job.parsed.episode is not None)):
            return
        if len(self.name_options(job)) < 2:
            return
        job.name_future = asyncio.get_running_loop().create_future()
        timeout = self.cfg.name_timeout * 60 or None
        job.name_deadline = time.time() + timeout if timeout else 0
        await self.update(job, force=True)
        try:
            choice = await asyncio.wait_for(asyncio.shield(job.name_future), timeout)
        except asyncio.TimeoutError:
            choice = "auto"
        job.name_future = None
        if choice == "c":
            job.match = None
            job.parsed = naming.parse(job.caption, "")
            if not job.kind_forced:
                job.kind = "series" if job.parsed.is_series else "movie"
        elif choice == "f":
            job.keep_filename = True

    async def _refetch(self, job: Job):
        fresh = await self.client.get_messages(job.chat_id, ids=job.message.id)
        if not fresh or not fresh.media:
            raise RuntimeError("the message was deleted while downloading")
        job.message = fresh
        return fresh

    async def _ticker(self, job: Job) -> None:
        while True:
            await asyncio.sleep(EDIT_EVERY)
            await self.update(job)

    # ------------------------------------------------------------------ placing files
    def destination(self, job: Job, avoid: str = "") -> str:
        cfg = self.cfg
        if job.kind == "other":
            return _unique(os.path.join(cfg.other_dir, naming.safe_name(job.filename)), avoid)
        p = job.parsed
        if job.keep_filename:          # the name it downloaded with, in its own folder
            stem, ext = os.path.splitext(job.filename)
            fname = naming.safe_name(stem) + (ext or job.ext)
            if job.kind == "series":
                return _unique(os.path.join(cfg.series_dir, self._series_folder(job.title, None), fname), avoid)
            return _unique(os.path.join(cfg.movies_dir, naming.safe_name(stem), fname), avoid)
        if job.kind == "series":
            show = job.title
            folder = self._series_folder(show, job.match.year if job.match else None)
            if p.episode is None:
                name = naming.safe_name(p.source or job.filename)
                rel = f"{folder}/{name}{job.ext}"
            else:
                rel = naming.episode_relpath(show, p.season or 1, p.episode, job.ext, p.episode_end, folder)
            return _unique(os.path.join(cfg.series_dir, rel), avoid)
        path = os.path.join(cfg.movies_dir, naming.movie_relpath(job.title, job.year, job.ext))
        if os.path.exists(path) and path != avoid:
            # a second copy of the same movie becomes a Jellyfin "version" in the same folder
            version = "Hebrew Dub" if p.dubbed else "2"
            path = os.path.join(cfg.movies_dir, naming.movie_relpath(job.title, job.year, job.ext, version))
        return _unique(path, avoid)

    def _series_folder(self, show: str, year: int | None) -> str:
        wanted = naming.safe_name(show)
        try:
            existing = [d for d in os.listdir(self.cfg.series_dir)
                        if os.path.isdir(os.path.join(self.cfg.series_dir, d))]
        except OSError:
            existing = []
        low = wanted.lower()
        for d in existing:  # reuse "Show" or "Show (2019)" if it is already there
            dl = d.lower()
            if dl == low or (dl.startswith(low + " (") and dl.endswith(")")):
                return d
        if self.cfg.series_folder_year and year:
            return f"{wanted} ({year})"
        return wanted

    async def relocate(self, job: Job) -> None:
        """Move an already saved file after the user fixed its name or type."""
        old = job.dest
        new = self.destination(job, avoid=old)
        if new == old:
            return
        await asyncio.to_thread(_move, old, new)
        _prune_empty(os.path.dirname(old), (self.cfg.movies_dir, self.cfg.series_dir, self.cfg.other_dir))
        job.dest = new
        if self.jf:
            try:
                await self.jf._req("POST", "/Library/Media/Updated", json={"Updates": [
                    {"Path": self.cfg.to_jellyfin_path(old), "UpdateType": "Deleted"}]})
            except JellyfinError:
                pass
        if job.post_task:
            job.post_task.cancel()
        self.start_post(job)

    # ------------------------------------------------------------------ Jellyfin + subtitles
    def start_post(self, job: Job) -> None:
        if job.kind == "other" or not self.jf:
            return
        job.jelly_line = "⏳ refreshing the library…"
        job.subs_line = "⏳ waiting for Jellyfin…" if self.cfg.subtitle_languages else ""
        job.post_task = asyncio.create_task(self.post_process(job))

    async def post_process(self, job: Job) -> None:
        jf, cfg = self.jf, self.cfg
        jpath = cfg.to_jellyfin_path(job.dest)
        try:
            await jf.notify_new(jpath)
            await self.update(job, force=True)
            item = await jf.find_item(jpath)
            if not item:
                job.jelly_line = ("⚠️ not imported after 4 minutes. Is the folder part of a Jellyfin "
                                  "library, and are JELLYFIN_MOVIES_DIR / JELLYFIN_SERIES_DIR right?")
                job.subs_line = ""
                await self.update(job, force=True)
                return
            await jf.refresh_item(item["Id"])
            item = await jf.wait_for_metadata(item["Id"])
            name = item.get("SeriesName") or item.get("Name") or job.title
            year = item.get("ProductionYear")
            ids = item.get("ProviderIds") or {}
            matched = "✅" if (ids.get("Tmdb") or ids.get("Imdb") or ids.get("Tvdb")) else "⚠️ no metadata match for"
            job.jelly_line = f"{matched} {ui.esc(name)}{f' ({year})' if year and job.kind == 'movie' else ''}"
            await self.update(job, force=True)
            if cfg.subtitle_languages:
                job.subs_line = await self.fetch_subtitles(job, item)
                log.info("subtitles for %s: %s", os.path.basename(job.dest), job.subs_line)
                await self.update(job, force=True)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("jellyfin step failed for %s: %s", job.dest, e)
            job.jelly_line = f"⚠️ {ui.esc(_friendly(e))}"
            if job.subs_line.startswith("⏳"):
                job.subs_line = ""
            await self.update(job, force=True)

    async def fetch_subtitles(self, job: Job, item: dict) -> str:
        jf, cfg = self.jf, self.cfg
        for lang in cfg.subtitle_languages:
            name = LANG_NAMES.get(lang, lang)
            if jf.has_subtitle(item, lang):
                return f"✅ {name} (already in the file)"
        for lang in cfg.subtitle_languages:
            name = LANG_NAMES.get(lang, lang)
            job.subs_line = f"⏳ searching {name}…"
            await self.update(job, force=True)
            try:
                found = await jf.search_subtitles(item["Id"], lang)
            except JellyfinError as e:
                log.warning("subtitle search %s: %s", lang, e)
                continue
            for cand in found[:3]:
                before = subs.subtitle_files(job.dest)
                try:
                    await jf.download_subtitle(item["Id"], cand["Id"])
                except JellyfinError as e:
                    log.warning("subtitle download %s: %s", cand.get("Id"), e)
                    continue
                provider = cand.get("ProviderName") or "Jellyfin"
                new = set()
                for _ in range(15):
                    new = subs.subtitle_files(job.dest) - before
                    if new:
                        break
                    await asyncio.sleep(2)
                if not new:
                    return f"✅ {name} ({ui.esc(provider)}, stored by Jellyfin, not synced)"
                note = ""
                if cfg.subtitle_sync:
                    job.subs_line = f"⏳ {name} found, syncing to the audio…"
                    await self.update(job, force=True)
                    ok, note = await subs.sync(job.dest, sorted(new)[0])
                    note = f", {note}"
                    try:
                        await jf.refresh_item(item["Id"])
                    except JellyfinError:
                        pass
                return f"✅ {name} ({ui.esc(provider)}{ui.esc(note)})"
        return "❌ none found (" + ", ".join(LANG_NAMES.get(x, x) for x in cfg.subtitle_languages) + ")"

    # ------------------------------------------------------------------ rendering
    def _location(self, path: str) -> str:
        for label, root in (("Movies", self.cfg.movies_dir), ("Series", self.cfg.series_dir),
                            ("Other", self.cfg.other_dir)):
            if path.startswith(root.rstrip("/") + "/"):
                return f"{label}/{path[len(root.rstrip('/')) + 1:]}"
        return path

    def render(self, job: Job) -> str:
        icon = {"movie": "🎬", "series": "📺", "other": "📄"}[job.kind]
        kind = {"movie": "Movie", "series": "Series", "other": "File"}[job.kind]
        head = f"{icon} <b>{ui.esc(job.display_name())}</b>"
        info = f"{kind} · {ui.human(job.size)}"
        if job.match and job.match.url:
            info += f' · <a href="{job.match.url}">TMDB</a>'
        lines = [head, info]
        waiting = self._wait_reason(job)
        if job.state == "queued":
            lines.append(f"\n{waiting or '⏳ Starting…'}")
        elif job.state == "downloading" and job.progress:
            p = job.progress
            pct = p.done / p.total if p.total else 0
            speed = p.speed()
            eta = (p.total - p.done) / speed if speed > 0 else 0
            lines += ["", f"⬇️ {ui.bar(pct)} {pct * 100:.1f}%",
                      f"{ui.human(p.done)} of {ui.human(p.total)}"]
            if waiting:
                lines.append(waiting)
            else:
                lines.append(f"Speed: {ui.human(speed)}/s · ETA {ui.duration(eta) if eta else '—'}")
                lines.append(self._speed_label(job))
                if p.note:
                    lines.append(f"⚠️ {ui.esc(p.note)}")
            lines.append(f"🔄 Updated {ui.clock()}")
        elif job.state == "naming":
            lines += ["", f"✅ <b>Downloaded</b> in {ui.duration(job.took)}", "", "📝 <b>Which name should I use?</b>"]
            icons = {"t": "🎬 TMDB", "c": "💬 Message", "f": "📄 File"}
            for k, n in self.name_options(job):
                lines.append(f"{icons[k]}: <code>{ui.esc(n)}</code>")
            if job.name_deadline:
                at = time.strftime("%H:%M", time.localtime(job.name_deadline))
                lines.append(f"\n<i>No answer by {at} → the first one is used.</i>")
        elif job.state == "moving":
            if job.move_done and job.size:
                pct = job.move_done / job.size
                lines.append(f"\n📦 Copying to the library disk… {ui.bar(pct)} {pct * 100:.0f}%")
            else:
                lines.append("\n📦 Moving into the library…")
        elif job.state == "done":
            avg = job.size / job.took if job.took else 0
            lines += ["", "✅ <b>Download finished</b>",
                      f"📦 Size: {ui.human(job.size)}",
                      f"⏱ Took: {ui.duration(job.took)}",
                      f"⚡ Avg speed: {ui.human(avg)}/s",
                      f"📁 Saved to: <code>{ui.esc(self._location(job.dest))}</code>"]
            if job.replaced:
                lines.append(f"♻️ Replaced your earlier copy ({job.replaced})")
            if job.jelly_line:
                lines.append(f"🍿 Jellyfin: {job.jelly_line}")
            if job.subs_line:
                lines.append(f"💬 Subtitles: {job.subs_line}")
        elif job.state == "failed":
            lines += ["", f"❌ <b>Download failed</b>\n{job.error}",
                      "Forward the file again to retry."]
        elif job.state == "cancelled":
            lines.append("\n✖ Cancelled")
        elif job.state == "skipped":
            lines += ["", job.dup_text]
        if job.warnings and job.state in ("queued", "downloading", "done"):
            lines.append("")
            lines += [f"ℹ️ {w}" for w in job.warnings]
        return "\n".join(lines)

    def _wait_reason(self, job: Job) -> str:
        """Why a download is not moving right now ('' when it is running)."""
        if job.state not in ("queued", "downloading") or not job.ctl or job.ctl.running.is_set():
            return ""
        left = self.sched.flooded()
        if left:
            return f"⏸ Telegram asked to slow down: continuing in {ui.duration(left)}"
        if job.user_paused:
            return "⏸ Paused: tap ▶️ Resume"
        if self.sched.paused_all:
            return "⏸ All downloads paused: send /resume"
        if self.sched.only and self.sched.only != job.id:
            return "⏸ Waiting: another download runs alone (⚡)"
        running = sum(1 for j in self.jobs.values() if j.ctl and j.ctl.running.is_set())
        return f"⏳ Queued: {running} downloading, up to {self.prefs['parallel']} at once"

    def _speed_label(self, job: Job) -> str:
        n = job.ctl.connections if job.ctl else 0
        if job.boost or self.sched.only == job.id:
            return f"🚀 Boosted · {n} connections"
        label = {"gentle": "🐢 Gentle", "normal": "⚖️ Normal", "fast": "🏎 Fast"}[self.prefs["mode"]]
        cool = " (slowed after a Telegram limit)" if time.monotonic() < self.sched.cooldown_until else ""
        return f"{label} · {n} connections{cool}"

    def buttons(self, job: Job):
        if job.state in ("failed", "cancelled", "moving") or \
                (job.kind == "other" and job.state not in ("queued", "downloading")):
            return None
        if job.state == "skipped":
            return [[Button.inline("♻️ Download and replace", f"dr:{job.id}")],
                    [Button.inline("📚 Download, keep both", f"dk:{job.id}")]]
        if job.state == "naming":
            labels = {"t": "🎬", "c": "💬", "f": "📄"}
            rows = [[Button.inline(f"{labels[k]} {n}"[:60], f"n{k}:{job.id}")] for k, n in self.name_options(job)]
            rows.append([Button.inline("✏️ Type a name", f"rn:{job.id}")])
            return rows
        rows = []
        if job.state in ("queued", "downloading"):
            rows.append([
                Button.inline("▶️ Resume" if job.user_paused else "⏸ Pause", f"p:{job.id}"),
                Button.inline("🐢 Normal" if job.boost else "🚀 Boost", f"b:{job.id}"),
                Button.inline("⚡ Run all" if self.sched.only == job.id else "⚡ Only this", f"o:{job.id}"),
            ])
        if job.kind != "other":
            switch = (Button.inline("📺 It's a series", f"series:{job.id}") if job.kind == "movie"
                      else Button.inline("🎬 It's a movie", f"movie:{job.id}"))
            rows.append([switch, Button.inline("✏️ Rename", f"rn:{job.id}")])
        if job.state in ("queued", "downloading"):
            rows.append([Button.inline("✖ Cancel", f"x:{job.id}")])
        return rows or None

    async def update(self, job: Job, force: bool = False) -> None:
        if not job.status_msg:
            return
        now = time.monotonic()
        if not force and now - job.last_edit < EDIT_EVERY:
            return
        text = self.render(job)
        if text == job.last_text:
            return
        try:
            await job.status_msg.edit(text, parse_mode="html", buttons=self.buttons(job),
                                      link_preview=False)
            job.last_text, job.last_edit = text, now
        except errors.MessageNotModifiedError:
            job.last_text = text
        except errors.FloodWaitError as e:
            job.last_edit = now + e.seconds   # skip edits until Telegram allows them again
        except Exception as e:  # noqa: BLE001
            log.debug("edit failed: %s", e)

    async def apply_rename(self, event, job_id: str, text: str) -> None:
        job = self.jobs.get(job_id)
        if not job:
            await event.reply("That download is no longer tracked.")
            return
        job.rename_text = text
        job.kind_forced = False
        job.keep_filename = False
        await self.identify(job)
        if job.state in ("queued", "downloading", "naming"):
            await self.check_duplicate(job, started=True)
        if job.name_future and not job.name_future.done():
            job.name_future.set_result("typed")     # answers the "which name?" question
        if job.state == "done":
            try:
                await self.relocate(job)
            except OSError as e:
                await event.reply(f"❌ Could not move the file: {e}")
                return
        await self.update(job, force=True)
        if job.kind == "other":
            note = ""
        elif job.match and job.match.source in ("tmdb", "wikipedia"):
            note = f"\n🎯 Found on TMDB: <a href=\"{job.match.url}\">{ui.esc(job.match.title)} ({job.match.year or '?'})</a>"
        elif job.match:
            note = "\n🎯 Found by Jellyfin's search."
        else:
            note = ("\n⚠️ Not found on TMDB, so your name is used as typed. Check the spelling, or add the year "
                    "(<code>Venom 2024</code>).")
        await event.reply(f"✅ Renamed to <b>{ui.esc(job.display_name())}</b>{note}", parse_mode="html",
                          link_preview=False)

    # ------------------------------------------------------------------ reports
    def status_report(self) -> str:
        active = [j for j in self.jobs.values() if j.state in ("queued", "downloading", "naming", "moving")]
        if not active:
            return "💤 Nothing is downloading right now.\nSend or forward a video to start."
        head = f"<b>📥 {len(active)} active</b> · up to {self.prefs['parallel']} at once · " \
               f"{self.MODE_LABELS[self.prefs['mode']]}"
        if self.sched.paused_all:
            head += "\n⏸ <b>All paused</b>: send /resume"
        lines = [head, ""]
        for i, j in enumerate(active, 1):
            wait = self._wait_reason(j)
            if j.state == "downloading" and j.progress:
                p = j.progress
                pct = p.done / p.total if p.total else 0
                tail = wait or f"{ui.human(p.speed())}/s{' 🚀' if j.boost or self.sched.only == j.id else ''}"
                lines.append(f"{i}. ⬇️ {ui.esc(j.display_name())}\n    {ui.bar(pct, 10)} {pct * 100:.0f}% · {tail}")
            elif j.state == "naming":
                lines.append(f"{i}. 📝 {ui.esc(j.display_name())}: waiting for you to pick a name")
            else:
                lines.append(f"{i}. ⏳ {ui.esc(j.display_name())} ({wait or j.state})")
        lines.append(f"\n🔄 Updated {ui.clock()}")
        return "\n".join(lines)

    async def setup_report(self) -> str:
        cfg = self.cfg
        out = ["<b>🔧 Downsort setup check</b>", ""]
        out.append(f"✅ Telegram: connected, {len(cfg.allowed_users)} allowed user(s)")
        for label, path in (("Movies", cfg.movies_dir), ("Series", cfg.series_dir), ("Download", cfg.temp_dir),
                            ("Overflow", cfg.fallback_temp_dir)):
            ok = os.path.isdir(path) and os.access(path, os.W_OK)
            free = ""
            try:
                free = f", {ui.human(shutil.disk_usage(path).free)} free"
            except OSError:
                pass
            out.append(f"{'✅' if ok else '❌'} {label} folder: <code>{ui.esc(path)}</code>"
                       f"{free if ok else ' (missing or not writable: check the volume and PUID/PGID)'}")
        out.append(f"{'✅' if cfg.tmdb_api_key else '➖'} TMDB: {ui.esc(await self.lookup.check_tmdb())}")
        if self.jf:
            try:
                out.append(f"✅ Jellyfin: {ui.esc(await self.jf.check())}")
            except JellyfinError as e:
                out.append(f"❌ Jellyfin: {ui.esc(str(e))}")
            out.append(f"    paths: <code>{ui.esc(cfg.movies_dir)}</code> → <code>{ui.esc(cfg.jellyfin_movies_dir)}</code>, "
                       f"<code>{ui.esc(cfg.series_dir)}</code> → <code>{ui.esc(cfg.jellyfin_series_dir)}</code>")
        else:
            out.append("➖ Jellyfin: not set (no library refresh or subtitles)")
        langs = ", ".join(LANG_NAMES.get(x, x) for x in cfg.subtitle_languages) or "off"
        sync = "on" if cfg.subtitle_sync and subs.available() else ("ffsubsync missing" if cfg.subtitle_sync else "off")
        out.append(f"💬 Subtitles: {langs} · sync {sync}")
        out.append(f"⚙️ Downloads at once: {self.prefs['parallel']} · speed {self.MODE_LABELS[self.prefs['mode']]} · "
                   f"name: {self.NAME_LABELS[self.prefs['name']].lower()} (/settings)")
        out.append(f"💽 Keeps {cfg.min_free_gb} GB free on the download disks")
        return "\n".join(out)


# ---------------------------------------------------------------------- helpers
class LibraryFull(Exception):
    """The library disk has no room: the finished file stays where it was downloaded."""


def _move(src: str, dst: str, size: int = 0, min_free_gb: int = 0, progress=None) -> None:
    """Rename when both paths are on one disk (instant), otherwise copy then delete, so a
    sleeping library disk only spins up for this final copy."""
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    try:
        os.rename(src, dst)
    except OSError as e:
        if e.errno != errno.EXDEV:
            raise
        free = shutil.disk_usage(os.path.dirname(dst)).free
        if free < size + min_free_gb * 1024 ** 3:
            raise LibraryFull(f"The library disk is full: {ui.human(size)} needed, {ui.human(free)} free.") from None
        tmp = dst + ".downsort-copy"
        done = 0
        try:
            with open(src, "rb") as fi, open(tmp, "wb") as fo:
                while True:
                    buf = fi.read(8 * 1024 * 1024)
                    if not buf:
                        break
                    fo.write(buf)
                    done += len(buf)
                    if progress:
                        progress(done)
                fo.flush()
                os.fsync(fo.fileno())
            if os.path.getsize(tmp) != os.path.getsize(src):
                raise IOError("copy to the library disk is incomplete")
            os.replace(tmp, dst)
        except BaseException:
            _rm(tmp)
            raise
        os.remove(src)
    try:
        os.chmod(dst, 0o664)
    except OSError:
        pass


def _rm(path: str) -> None:
    if path:
        try:
            os.remove(path)
        except OSError:
            pass


def _replace(src: str, dst: str, old: str, size: int = 0, min_free_gb: int = 0, progress=None) -> str:
    """Move the new download into the library in place of `old`, then delete `old` and its subtitles.
    If anything fails, the old copy is put back. Returns a label of what was replaced."""
    label = quality.probe(old).label()
    extras = quality.sidecars(old)
    parked = old + ".downsort-old"
    os.replace(old, parked)                 # same folder: instant, frees the name
    try:
        _move(src, dst, size, min_free_gb, progress)
    except BaseException:
        os.replace(parked, old)
        raise
    _rm(parked)
    for f in extras:
        if os.path.abspath(f) != os.path.abspath(dst):
            _rm(f)
    return label


def _unique(path: str, avoid: str = "") -> str:
    if not os.path.exists(path) or path == avoid:
        return path
    base, ext = os.path.splitext(path)
    for n in range(2, 100):
        cand = f"{base} ({n}){ext}"
        if not os.path.exists(cand) or cand == avoid:
            return cand
    return f"{base} ({int(time.time())}){ext}"


def _prune_empty(folder: str, roots) -> None:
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


def _friendly(e: Exception) -> str:
    if isinstance(e, errors.FloodWaitError):
        return f"Telegram rate limit: please wait {e.seconds}s and try again."
    if isinstance(e, (asyncio.TimeoutError, TimeoutError, ConnectionError)):
        return "Connection to Telegram kept timing out. Check the server's internet connection."
    if isinstance(e, PermissionError):
        return f"No permission to write {e.filename}. Check PUID/PGID and the folder permissions."
    if isinstance(e, OSError) and e.errno == 28:
        return "The disk is full."
    return str(e) or e.__class__.__name__
