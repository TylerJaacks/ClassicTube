"""Finds playable stream URLs with yt-dlp and turns captions into SRT."""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import time
from concurrent.futures import ThreadPoolExecutor

import aiohttp

from .cache import TTLCache

log = logging.getLogger(__name__)

# Progressive MP4s with H.264 video and AAC audio, which the devices that shipped
# the old app can play. itag 18 is 360p, Baseline 3.0 or (on some videos) Main 3.0.
PROGRESSIVE_ITAGS = ("18",)
# Adaptive streams that ffmpeg can remux into HLS for the HD (format 8) option.
HD_VIDEO_ITAGS = ("136", "135")       # 720p / 480p, avc1 Main
SD_VIDEO_ITAGS = ("134", "133")       # 360p / 240p, avc1 Main (fallback when itag 18 is gone)
AUDIO_ITAGS = ("140", "139")          # AAC-LC 128k / 48k


class StreamError(Exception):
    pass


async def wait_until_available(*formats: dict) -> None:
    """YouTube refuses a new stream URL (HTTP 403) until a few seconds after it
    was issued; yt-dlp gives that moment as available_at. Wait for it."""
    delay = max((f.get("available_at") or 0) for f in formats) - time.time()
    if delay > 0:
        log.debug("waiting %.1fs for the stream to become available", delay)
        await asyncio.sleep(min(delay, 20))


class StreamResolver:
    def __init__(self, node_path: str | None = None, cookies_file: str | None = None, workers: int = 4):
        self.node_path = node_path or shutil.which("node")
        self.cookies_file = cookies_file
        self.cache = TTLCache(maxsize=400, ttl=4 * 3600)  # googlevideo URLs live ~6 h
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="yt-dlp")

    def _options(self) -> dict:
        opts = {"quiet": True, "no_warnings": True, "skip_download": True, "noplaylist": True,
                "socket_timeout": 20}
        if self.node_path:
            opts["js_runtimes"] = {"node": {"path": self.node_path}}
        if self.cookies_file:
            opts["cookiefile"] = self.cookies_file
        return opts

    def _extract(self, video_id: str) -> dict:
        import yt_dlp  # imported lazily: it is slow to import
        with yt_dlp.YoutubeDL(self._options()) as ydl:
            info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False)
            return ydl.sanitize_info(info)

    async def info(self, video_id: str) -> dict:
        async def load():
            loop = asyncio.get_running_loop()
            try:
                return await loop.run_in_executor(self.pool, self._extract, video_id)
            except Exception as exc:  # yt-dlp raises DownloadError and friends
                raise StreamError(str(exc).splitlines()[0][:300]) from exc
        return await self.cache.get_or_create(video_id, load)

    def forget(self, video_id: str) -> None:
        self.cache.pop(video_id)

    @staticmethod
    def _formats(info: dict) -> dict[str, dict]:
        return {f.get("format_id"): f for f in info.get("formats") or [] if f.get("url")}

    async def progressive(self, video_id: str) -> dict | None:
        """The best format the old devices can play directly, or None."""
        formats = self._formats(await self.info(video_id))
        for itag in PROGRESSIVE_ITAGS:
            f = formats.get(itag)
            if f and f.get("protocol", "https").startswith("http"):
                return f
        return None

    async def adaptive_pair(self, video_id: str, hd: bool) -> tuple[dict, dict] | None:
        formats = self._formats(await self.info(video_id))
        video = next((formats[i] for i in (HD_VIDEO_ITAGS if hd else SD_VIDEO_ITAGS) if i in formats), None)
        audio = next((formats[i] for i in AUDIO_ITAGS if i in formats), None)
        if video and audio:
            return video, audio
        return None

    # ----- captions -----------------------------------------------------------

    async def caption_tracks(self, video_id: str) -> list[dict]:
        info = await self.info(video_id)
        tracks = []
        for lang, items in sorted((info.get("subtitles") or {}).items()):
            if lang == "live_chat":
                continue
            url = _pick_caption_url(items)
            if url:
                name = next((i.get("name") for i in items if i.get("name")), lang)
                tracks.append({"key": f"m.{lang}", "lang": lang.split("-")[0], "name": name, "url": url, "asr": False})
        for lang, items in sorted((info.get("automatic_captions") or {}).items()):
            # Only the original-language speech track, not machine translations.
            if not lang.endswith("-orig"):
                continue
            url = _pick_caption_url(items)
            if url:
                base = lang[:-5]
                name = next((i.get("name") for i in items if i.get("name")), base)
                tracks.append({"key": f"a.{base}", "lang": base.split("-")[0], "name": name, "url": url, "asr": True})
        return tracks

    async def caption_srt(self, session: aiohttp.ClientSession, video_id: str, key: str) -> str | None:
        for track in await self.caption_tracks(video_id):
            if track["key"] == key:
                async with session.get(track["url"], timeout=aiohttp.ClientTimeout(total=20)) as r:
                    if r.status != 200:
                        raise StreamError(f"caption fetch failed: HTTP {r.status}")
                    return json3_to_srt(json.loads(await r.text()))
        return None


def _pick_caption_url(items: list[dict]) -> str | None:
    for item in items:
        if item.get("ext") == "json3" and item.get("url"):
            return item["url"]
    return None


def _srt_time(ms: int) -> str:
    ms = max(0, int(ms))
    h, rem = divmod(ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def json3_to_srt(data: dict) -> str:
    """Convert YouTube's json3 timed text to SRT (what the app asks for with
    ?fmt=srt). Speech-recognition tracks come as many overlapping word events;
    each cue is cut off where the next one starts."""
    cues = []
    for event in data.get("events") or []:
        segs = event.get("segs")
        if not segs:
            continue
        text = "".join(s.get("utf8", "") for s in segs).strip()
        if not text:
            continue
        start = event.get("tStartMs", 0)
        end = start + event.get("dDurationMs", 2000)
        cues.append([start, end, text])
    for current, following in zip(cues, cues[1:]):
        if following[0] < current[1]:
            current[1] = max(current[0] + 1, following[0])
    out = []
    for n, (start, end, text) in enumerate(cues, 1):
        out.append(f"{n}\n{_srt_time(start)} --> {_srt_time(end)}\n{text}\n")
    return "\n".join(out)
