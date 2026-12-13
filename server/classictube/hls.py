"""Optional HD playback (--hd): ffmpeg joins YouTube's separate 720p H.264 and
AAC streams into an HTTP Live Streaming playlist, which iOS 3+ plays
natively. Also used for videos that have no 360p progressive MP4."""

from __future__ import annotations

import asyncio
import logging
import shutil
import time
from pathlib import Path

import aiohttp
from aiohttp import web

from .streams import StreamError, StreamResolver, wait_until_available

log = logging.getLogger(__name__)

MAX_AGE = 6 * 3600
READY_SEGMENTS = 2


class _Job:
    def __init__(self, directory: Path, process: asyncio.subprocess.Process):
        self.directory = directory
        self.process = process
        self.started = time.time()

    @property
    def done(self) -> bool:
        return self.process.returncode is not None


class HLSRemuxer:
    def __init__(self, ffmpeg: str, root: Path, streams: StreamResolver, session: aiohttp.ClientSession):
        self.ffmpeg = ffmpeg
        self.root = root
        self.streams = streams
        self.session = session
        self.jobs: dict[tuple[str, str], _Job] = {}
        self.lock = asyncio.Lock()
        self._sweep()

    def _sweep(self) -> None:
        """Delete remuxes older than MAX_AGE (stream URLs expire anyway)."""
        if not self.root.exists():
            return
        cutoff = time.time() - MAX_AGE
        for video_dir in self.root.iterdir():
            for variant in video_dir.iterdir() if video_dir.is_dir() else []:
                if variant.stat().st_mtime < cutoff and (video_dir.name, variant.name) not in self.jobs:
                    shutil.rmtree(variant, ignore_errors=True)

    async def _job(self, vid: str, variant: str) -> _Job:
        async with self.lock:
            job = self.jobs.get((vid, variant))
            if job and (not job.done or job.process.returncode == 0) and time.time() - job.started < MAX_AGE:
                return job
            pair = await self.streams.adaptive_pair(vid, hd=variant == "hd")
            if not pair:
                raise StreamError("no H.264/AAC adaptive streams")
            video, audio = pair
            await wait_until_available(video, audio)
            directory = self.root / vid / variant
            shutil.rmtree(directory, ignore_errors=True)
            directory.mkdir(parents=True)
            ua = (video.get("http_headers") or {}).get("User-Agent", "Mozilla/5.0")
            net = ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5", "-user_agent", ua]
            cmd = [self.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error",
                   *net, "-i", video["url"], *net, "-i", audio["url"],
                   "-map", "0:v:0", "-map", "1:a:0", "-c", "copy",
                   "-f", "hls", "-hls_time", "6", "-hls_list_size", "0", "-hls_playlist_type", "event",
                   "-hls_segment_filename", str(directory / "seg%05d.ts"), str(directory / "index.m3u8")]
            process = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL,
                                                           stderr=asyncio.subprocess.PIPE)
            job = _Job(directory, process)
            self.jobs[(vid, variant)] = job
            asyncio.create_task(self._watch(vid, variant, job))
            log.info("remuxing %s (%s) with ffmpeg", vid, variant)
            return job

    async def _watch(self, vid: str, variant: str, job: _Job) -> None:
        _, err = await job.process.communicate()
        if job.process.returncode:
            log.warning("ffmpeg failed for %s (%s): %s", vid, variant, err.decode(errors="replace")[-400:])

    async def playlist(self, request: web.Request, vid: str, hd: bool, base: str) -> web.Response:
        variant = "hd" if hd else "sd"
        try:
            job = await self._job(vid, variant)
        except StreamError as exc:
            log.warning("cannot remux %s: %s", vid, exc)
            return web.Response(status=404, text="No compatible stream")
        index = job.directory / "index.m3u8"
        text = ""
        for _ in range(200):  # up to ~40 s for the first segments
            if index.exists():
                text = index.read_text()
                if text.count("#EXTINF") >= READY_SEGMENTS or job.done:
                    break
            elif job.done:
                break
            await asyncio.sleep(0.2)
        if "#EXTINF" not in text:
            return web.Response(status=502, text="Remux failed")
        lines = [f"{base}/hls/{vid}/{variant}/{line}" if line and not line.startswith("#") else line
                 for line in text.splitlines()]
        return web.Response(text="\n".join(lines) + "\n", content_type="application/vnd.apple.mpegurl",
                            headers={"Cache-Control": "no-cache"})

    async def segment(self, request: web.Request) -> web.StreamResponse:
        vid, variant, seg = (request.match_info[k] for k in ("vid", "variant", "seg"))
        path = self.root / vid / variant / f"{seg}.ts"
        if not path.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(path, headers={"Content-Type": "video/mp2t"})

    async def close(self) -> None:
        for job in self.jobs.values():
            if not job.done:
                job.process.terminate()
