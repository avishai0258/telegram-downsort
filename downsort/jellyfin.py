"""Small async client for the parts of the Jellyfin API the bot uses."""
from __future__ import annotations

import asyncio
import logging
import time

import aiohttp

log = logging.getLogger("downsort.jellyfin")


class JellyfinError(Exception):
    pass


class Jellyfin:
    def __init__(self, session: aiohttp.ClientSession, url: str, api_key: str):
        self.http = session
        self.url = url.rstrip("/")
        self.headers = {
            "X-Emby-Token": api_key,
            "Authorization": f'MediaBrowser Client="Downsort", Device="Downsort", DeviceId="downsort", '
                             f'Version="1.0", Token="{api_key}"',
        }

    async def _req(self, method: str, path: str, *, json=None, params=None, timeout: int = 30):
        try:
            async with self.http.request(method, self.url + path, json=json, params=params,
                                         headers=self.headers,
                                         timeout=aiohttp.ClientTimeout(total=timeout)) as r:
                if r.status == 401:
                    raise JellyfinError("Jellyfin rejected the API key (check JELLYFIN_API_KEY)")
                if r.status >= 400:
                    body = (await r.text())[:200]
                    raise JellyfinError(f"Jellyfin {method} {path} -> HTTP {r.status} {body}")
                if r.content_type == "application/json":
                    return await r.json()
                return await r.text()
        except aiohttp.ClientError as e:
            raise JellyfinError(f"cannot reach Jellyfin at {self.url}: {e}") from e
        except asyncio.TimeoutError as e:
            raise JellyfinError(f"Jellyfin at {self.url} did not answer in {timeout}s") from e

    async def check(self) -> str:
        info = await self._req("GET", "/System/Info")
        return f"OK ({info.get('ServerName', '?')}, version {info.get('Version', '?')})"

    # --- metadata search (used when there is no TMDB key) -----------------------
    async def remote_search(self, kind: str, title: str, year: int | None,
                            language: str = "en") -> dict | None:
        """Jellyfin's own metadata search. Note: it does not match non-Latin titles well,
        so a TMDB key is recommended for captions in Hebrew, Arabic, Russian etc."""
        endpoint = "/Items/RemoteSearch/Movie" if kind == "movie" else "/Items/RemoteSearch/Series"
        body = {"SearchInfo": {"Name": title, "MetadataLanguage": language,
                               **({"Year": year} if year else {})},
                "IncludeDisabledProviders": True}
        results = await self._req("POST", endpoint, json=body, timeout=40) or []
        if not results:
            return None
        best = results[0]
        if year:
            best = next((r for r in results[:5] if r.get("ProductionYear") == year), best)
        tmdb = (best.get("ProviderIds") or {}).get("Tmdb")
        return {"title": best.get("Name") or title, "year": best.get("ProductionYear"),
                "tmdb_id": int(tmdb) if tmdb and str(tmdb).isdigit() else None}

    # --- library ----------------------------------------------------------------
    async def notify_new(self, path: str) -> None:
        await self._req("POST", "/Library/Media/Updated",
                        json={"Updates": [{"Path": path, "UpdateType": "Created"}]})

    async def refresh_library(self) -> None:
        await self._req("POST", "/Library/Refresh")

    async def find_item(self, path: str, timeout: float = 240, full_scan_after: float = 75):
        """Wait until Jellyfin has imported the file at `path`; returns the item or None."""
        start = time.monotonic()
        scanned = False
        while time.monotonic() - start < timeout:
            items = await self._req("GET", "/Items", params={
                "Recursive": "true", "IncludeItemTypes": "Movie,Episode",
                "Fields": "Path,ProviderIds", "SortBy": "DateCreated", "SortOrder": "Descending",
                "Limit": "200"})
            for it in (items or {}).get("Items", []):
                if it.get("Path") == path:
                    return it
            if not scanned and time.monotonic() - start > full_scan_after:
                log.info("item not imported yet, starting a library scan")
                await self.refresh_library()
                scanned = True
            await asyncio.sleep(8)
        return None

    async def item(self, item_id: str) -> dict:
        items = await self._req("GET", "/Items", params={
            "Ids": item_id, "Fields": "Path,ProviderIds,MediaStreams,Overview"})
        found = (items or {}).get("Items") or []
        if not found:
            raise JellyfinError(f"item {item_id} not found")
        return found[0]

    async def refresh_item(self, item_id: str) -> None:
        await self._req("POST", f"/Items/{item_id}/Refresh", params={
            "MetadataRefreshMode": "FullRefresh", "ImageRefreshMode": "FullRefresh",
            "ReplaceAllMetadata": "false", "ReplaceAllImages": "false"})

    async def wait_for_metadata(self, item_id: str, timeout: float = 120) -> dict:
        start = time.monotonic()
        it = await self.item(item_id)
        while time.monotonic() - start < timeout:
            ids = it.get("ProviderIds") or {}
            if ids.get("Tmdb") or ids.get("Imdb") or ids.get("Tvdb"):
                return it
            await asyncio.sleep(6)
            it = await self.item(item_id)
        return it

    # --- subtitles ----------------------------------------------------------------
    @staticmethod
    def has_subtitle(item: dict, lang: str) -> bool:
        for s in item.get("MediaStreams") or []:
            if s.get("Type") == "Subtitle" and (s.get("Language") or "").lower() in (lang, lang[:2]):
                return True
        return False

    async def search_subtitles(self, item_id: str, lang: str) -> list[dict]:
        res = await self._req("GET", f"/Items/{item_id}/RemoteSearch/Subtitles/{lang}",
                              params={"isPerfectMatch": "false"}, timeout=60)
        res = res if isinstance(res, list) else []
        res.sort(key=lambda s: (bool(s.get("IsHashMatch")), s.get("DownloadCount") or 0,
                                s.get("CommunityRating") or 0), reverse=True)
        return res

    async def download_subtitle(self, item_id: str, subtitle_id: str) -> None:
        await self._req("POST", f"/Items/{item_id}/RemoteSearch/Subtitles/{subtitle_id}", timeout=90)
