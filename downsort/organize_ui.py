"""Telegram side of the library organizer: /organize, review buttons, undo, nightly runs."""
from __future__ import annotations

import asyncio
import datetime as dt
import io
import logging
import os
import re

from telethon import Button

from . import naming, organizer, ui
from .jellyfin import JellyfinError

log = logging.getLogger("downsort.organize")
TMDB_LINK = re.compile(r"themoviedb\.org/(movie|tv)/(\d+)|^tmdb[:\s]*(\d+)$", re.I)


class OrganizeMixin:
    """Mixed into Bot. Uses self.cfg, self.client, self.lookup, self.jf, self._broadcast."""

    plan: organizer.Plan | None = None
    org_busy: bool = False
    review_idx: int = 0
    review_msg = None
    awaiting_review_name: set

    # ------------------------------------------------------------------ entry points
    async def cmd_organize(self, event) -> None:
        if self.org_busy:
            await event.reply("⏳ The library is already being checked. Please wait.")
            return
        if not self.cfg.tmdb_api_key:
            await event.reply("🗂 Organizing the library needs a free TMDB key, so titles (Hebrew too) are "
                              "identified reliably.\nGet one at https://www.themoviedb.org/settings/api and set "
                              "<code>TMDB_API_KEY</code>, then restart the bot.", parse_mode="html")
            return
        msg = await event.reply("🔎 Checking the library…")
        await self.run_scan(msg)

    async def run_scan(self, msg) -> organizer.Plan | None:
        self.org_busy = True
        counter = {"n": 0, "last": 0.0}

        async def progress():
            counter["n"] += 1
            now = asyncio.get_running_loop().time()
            if now - counter["last"] > 4:
                counter["last"] = now
                try:
                    await msg.edit(f"🔎 Checking the library… {counter['n']} titles looked up")
                except Exception:  # noqa: BLE001
                    pass
        try:
            self.plan = await organizer.scan(self.cfg.movies_dir, self.cfg.series_dir, self.lookup, progress)
            self.review_idx = 0
            await msg.edit(self.plan_summary(), parse_mode="html", buttons=self.plan_buttons())
            return self.plan
        except Exception as e:  # noqa: BLE001
            log.exception("scan failed")
            await msg.edit(f"❌ Could not check the library: {ui.esc(str(e))}", parse_mode="html")
            return None
        finally:
            self.org_busy = False

    def plan_summary(self, title: str = "🗂 <b>Library check</b>") -> str:
        p = self.plan
        movies = sum(1 for i in p.sure if i.kind == "movie")
        eps = sum(1 for i in p.sure if i.kind == "episode")
        shows = sum(1 for i in p.sure if i.kind == "show")
        lines = [title, ""]
        lines.append(f"✅ <b>{len(p.sure)}</b> ready to tidy ({movies} movies, {eps} episodes"
                     f"{f', {shows} show folders' if shows else ''})")
        lines.append(f"🤔 <b>{len(p.review)}</b> need your choice")
        lines.append(f"❓ <b>{len(p.unknown)}</b> not identified (left as they are)")
        lines.append(f"👌 {p.already_ok} already named correctly")
        lines.append("\nNothing has been moved yet. Tap <b>📄 List</b> to see every change.")
        return "\n".join(lines)

    def plan_buttons(self):
        p = self.plan
        row1 = []
        if p.sure:
            row1.append(Button.inline(f"✅ Apply {len(p.sure)}", b"og:apply"))
        row1.append(Button.inline("📄 List", b"og:list"))
        row2 = []
        if p.review:
            row2.append(Button.inline(f"🤔 Review {len(p.review)}", b"og:review"))
        row2.append(Button.inline("✖ Close", b"og:close"))
        return [row1, row2]

    # ------------------------------------------------------------------ buttons
    async def on_organize_button(self, event, data: str) -> None:
        action = data.split(":")[1]
        if action == "undo":
            await event.answer()
            await self.do_undo(event.chat_id)
            return
        if not self.plan:
            await event.answer("This check is out of date. Send /organize again.", alert=True)
            return
        if action == "apply":
            await event.answer("Moving files…")
            await event.edit(self.plan_summary() + "\n\n⏳ Moving files…", parse_mode="html")
            done, errors = await asyncio.to_thread(
                organizer.apply, self.plan.sure, self.plan, os.path.join(self.cfg.config_dir, "undo"))
            for it in self.plan.sure:
                it.status = "done"
            await self.refresh_jellyfin()
            files = sum(1 for s, _ in done if os.path.splitext(s)[1].lower() in naming.VIDEO_EXT)
            text = [f"✅ <b>Library tidied</b>: {files} videos moved ({len(done)} files with subtitles and "
                    f"posters).", f"🍿 Jellyfin is rescanning the library." if self.jf else ""]
            if errors:
                text.append(f"⚠️ {len(errors)} could not be moved:\n" +
                            "\n".join(f"• {ui.esc(e)}" for e in errors[:10]))
            if self.plan.review:
                text.append(f"\n🤔 {len(self.plan.review)} still need your choice.")
            buttons = [[Button.inline("↩️ Undo", b"og:undo")]]
            if self.plan.review:
                buttons[0].insert(0, Button.inline(f"🤔 Review {len(self.plan.review)}", b"og:review"))
            await event.edit("\n".join(t for t in text if t), parse_mode="html", buttons=buttons)
        elif action == "list":
            await event.answer()
            f = io.BytesIO(self.plan.as_text().encode("utf-8"))
            f.name = "library-plan.txt"
            await self.client.send_file(event.chat_id, f, caption="📄 Every planned change")
        elif action == "review":
            await event.answer()
            self.review_idx = 0
            self.review_msg = await self.client.send_message(event.chat_id, "🤔 Loading…")
            await self.show_review()
        elif action == "close":
            await event.answer()
            await event.edit(self.plan_summary("🗂 <b>Library check</b> (closed)"), parse_mode="html", buttons=None)
        elif action == "pick":
            await event.answer()
            _, _, idx, c = data.split(":")
            await self.resolve_review(int(idx), int(c))
        elif action == "skip":
            await event.answer("Skipped")
            self.review_idx += 1
            await self.show_review()
        elif action == "name":
            await event.answer()
            self.awaiting_review_name.add(event.sender_id)
            await self.client.send_message(
                event.chat_id, "✏️ Send the correct name, e.g. <code>Fast and Furious 2001</code>, or paste a "
                               "TMDB link.", parse_mode="html", buttons=Button.force_reply())
        elif action == "stop":
            await event.answer()
            await event.edit("⏹ Review stopped. Send /organize to continue later.")

    # ------------------------------------------------------------------ review
    def _review_items(self):
        return self.plan.review if self.plan else []

    async def show_review(self) -> None:
        items = self._review_items()
        if self.review_idx >= len(items):
            await self.review_msg.edit("✅ Review finished. Send /organize to check again.", buttons=None)
            return
        it = items[self.review_idx]
        icon = {"movie": "🎬", "episode": "📺", "show": "📁"}[it.kind]
        lines = [f"🤔 <b>{self.review_idx + 1} / {len(items)}</b>",
                 f"{icon} <code>{ui.esc(self.plan.rel(it.src))}</code>",
                 f"Searched for: <b>{ui.esc(it.query or '?')}</b>{f' ({it.year})' if it.year else ''}"]
        if it.reason:
            lines.append(f"<i>{ui.esc(it.reason)}</i>")
        lines.append("\nWhich one is it?" if it.candidates else "\nNothing matched. Type the name or skip.")
        buttons = [[Button.inline(f"{'🎬' if c.kind == 'movie' else '📺'} {c.title} ({c.year or '?'})"[:60],
                                  f"og:pick:{self.review_idx}:{n}".encode())]
                   for n, c in enumerate(it.candidates[:3])]
        buttons.append([Button.inline("✏️ Type name", b"og:name"), Button.inline("⏭ Skip", b"og:skip"),
                        Button.inline("⏹ Stop", b"og:stop")])
        await self.review_msg.edit("\n".join(lines), parse_mode="html", buttons=buttons, link_preview=False)

    async def resolve_review(self, idx: int, c: int) -> None:
        items = self._review_items()
        if idx >= len(items) or c >= len(items[idx].candidates):
            return
        it = items[idx]
        it.match = it.candidates[c]
        if it.kind == "movie":
            organizer.set_movie_dst(self.plan, it)
        elif it.kind == "show":
            m = it.match
            it.dst = os.path.join(self.plan.series_dir, naming.safe_name(f"{m.title} ({m.year})" if m.year else m.title))
        if not it.dst or os.path.exists(it.dst):
            await self.client.send_message(self.review_msg.chat_id, f"⚠️ {ui.esc(os.path.basename(it.dst))} "
                                           "already exists, skipped.", parse_mode="html")
        else:
            it.extras = organizer._extras_for(it, self.plan)
            done, errors = await asyncio.to_thread(organizer.apply, [it], self.plan,
                                                   os.path.join(self.cfg.config_dir, "undo"))
            note = f"✅ {ui.esc(self.plan.rel(it.dst))}" if done else f"❌ {ui.esc('; '.join(errors))}"
            await self.client.send_message(self.review_msg.chat_id, note, parse_mode="html")
            await self.refresh_jellyfin()
        it.status = "done"
        # the item left the review list, so the same index now points at the next one
        self.review_idx = idx
        await self.show_review()

    async def on_review_name(self, event, text: str) -> None:
        items = self._review_items()
        if self.review_idx >= len(items):
            return
        it = items[self.review_idx]
        kind = "movie" if it.kind == "movie" else "series"
        m = TMDB_LINK.search(text.strip())
        if m:
            k = m.group(1)
            k = kind if not k else ("movie" if k.lower() == "movie" else "series")
            hit = await self.lookup.by_id(k, int(m.group(2) or m.group(3)))
            it.candidates = [hit] if hit else []
        else:
            p = naming.parse(text, "")
            it.query, it.year = p.title, p.year
            it.candidates = await self.lookup.candidates(kind, p.title, p.year, limit=3)
        it.reason = "" if it.candidates else f"nothing found for \"{text}\""
        await self.show_review()

    # ------------------------------------------------------------------ undo / jellyfin / nightly
    async def do_undo(self, chat_id: int) -> None:
        path = organizer.last_undo(os.path.join(self.cfg.config_dir, "undo"))
        if not path:
            await self.client.send_message(chat_id, "Nothing to undo.")
            return
        n, errors = await asyncio.to_thread(organizer.undo, path, (self.cfg.movies_dir, self.cfg.series_dir))
        await self.refresh_jellyfin()
        text = f"↩️ Restored {n} files to their old names."
        if errors:
            text += f"\n⚠️ {len(errors)} could not be restored."
        self.plan = None
        await self.client.send_message(chat_id, text)

    async def refresh_jellyfin(self) -> None:
        if self.jf:
            try:
                await self.jf.refresh_library()
            except JellyfinError as e:
                log.warning("library refresh: %s", e)

    async def organize_loop(self) -> None:
        """Nightly: apply the sure changes and send a summary with a review button."""
        while True:
            hh, mm = (int(x) for x in self.cfg.organize_time.split(":"))
            now = dt.datetime.now()
            nxt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if nxt <= now:
                nxt += dt.timedelta(days=1)
            await asyncio.sleep((nxt - now).total_seconds())
            if self.org_busy or any(j.state in ("downloading", "moving") for j in self.jobs.values()):
                continue
            try:
                self.org_busy = True
                plan = await organizer.scan(self.cfg.movies_dir, self.cfg.series_dir, self.lookup)
                self.plan = plan
                done, errors = await asyncio.to_thread(organizer.apply, plan.sure, plan,
                                                       os.path.join(self.cfg.config_dir, "undo"))
                for it in plan.sure:
                    it.status = "done"
            except Exception as e:  # noqa: BLE001
                log.exception("nightly organize failed: %s", e)
                continue
            finally:
                self.org_busy = False
            videos = sum(1 for s, _ in done if os.path.splitext(s)[1].lower() in naming.VIDEO_EXT)
            if not videos and not plan.review:
                continue
            await self.refresh_jellyfin()
            text = [f"🌙 <b>Nightly library tidy</b>", f"✅ {videos} videos renamed"]
            if errors:
                text.append(f"⚠️ {len(errors)} could not be moved")
            if plan.review:
                text.append(f"🤔 {len(plan.review)} need your choice")
            buttons = [[Button.inline("↩️ Undo", b"og:undo")]]
            if plan.review:
                buttons[0].insert(0, Button.inline(f"🤔 Review {len(plan.review)}", b"og:review"))
            for uid in self.cfg.allowed_users:
                try:
                    await self.client.send_message(uid, "\n".join(text), parse_mode="html", buttons=buttons)
                except Exception as e:  # noqa: BLE001
                    log.warning("cannot notify %s: %s", uid, e)
