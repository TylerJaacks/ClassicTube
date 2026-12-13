"""Turns modern YouTube data into the paged feeds the old app asks for."""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import time
from typing import Any, Awaitable, Callable

import aiohttp

from .cache import TTLCache
from .dataapi import DataAPI, DataAPIError
from .innertube import (MUSIC_CHANNEL, NEWS_CHANNEL, SPORTS_CHANNEL, InnerTube, InnerTubeError,
                        search_params)
from .models import CHANNEL_ID_RE, Video

log = logging.getLogger(__name__)

MAX_TOTAL = 1000            # GData never paged past start-index 1000
SUBSCRIPTION_VIDEOS = 100   # length of the new-subscription-videos feed
SUBSCRIPTION_PER_CHANNEL = 25
SUBSCRIPTION_CONCURRENCY = 16
SUBSCRIPTION_REFRESH = 10 * 60  # rebuild in the background once the feed is this old
TIME_FILTERS = {"today": 2, "this_week": 3, "this_month": 4, "all_time": None}
ORDER_SORTS = {"relevance": None, "published": 2, "updated": 2, "viewCount": 3, "rating": 1}

Fetch = Callable[[Any], Awaitable[tuple[list, Any, int | None]]]
Channels = Callable[[], Awaitable[list[str]]]  # channel IDs someone subscribes to


class Source:
    """A list fetched page by page with continuation tokens. Items are kept
    so that GData start-index paging can be answered from any offset."""

    def __init__(self, fetch: Fetch, keep: Callable[[Any], bool] | None = None,
                 key: Callable[[Any], str] = lambda item: item.video_id):
        self.fetch = fetch
        self.keep = keep or (lambda item: True)
        self.key = key
        self.items: list = []
        self.seen: set[str] = set()
        self.token: Any = None
        self.started = False
        self.exhausted = False
        self.estimated: int | None = None
        self.lock = asyncio.Lock()

    async def ensure(self, count: int, max_fetches: int = 12) -> None:
        async with self.lock:
            fetches = 0
            while len(self.items) < count and not self.exhausted and fetches < max_fetches:
                items, token, estimated = await self.fetch(self.token if self.started else None)
                self.started = True
                fetches += 1
                added = 0
                for item in items:
                    k = self.key(item)
                    if k in self.seen or not self.keep(item):
                        continue
                    self.seen.add(k)
                    self.items.append(item)
                    added += 1
                if estimated:
                    self.estimated = estimated
                self.token = token
                if not token or not items:
                    self.exhausted = True

    def total(self, count: int) -> int:
        if self.exhausted:
            return len(self.items)
        return min(MAX_TOTAL, max(self.estimated or 0, len(self.items) + count))

    async def page(self, start: int, count: int) -> tuple[list, int]:
        await self.ensure(start - 1 + count)
        return self.items[start - 1:start - 1 + count], self.total(count)


def static_source(items: list, key=lambda item: item.video_id) -> Source:
    async def fetch(_token):
        return items, None, len(items)
    return Source(fetch, key=key)


def playable(video: Video) -> bool:
    return video.playable


class Catalog:
    def __init__(self, session: aiohttp.ClientSession, innertube: InnerTube, data_api: DataAPI,
                 region: str = "US", enrich_concurrency: int = 8, use_ryd: bool = False):
        self.session = session
        self.it = innertube
        self.api = data_api
        self.region = region
        self.use_ryd = use_ryd
        self.sources = TTLCache(maxsize=400, ttl=20 * 60)
        self.details = TTLCache(maxsize=20000, ttl=6 * 3600)
        self.channels = TTLCache(maxsize=5000, ttl=24 * 3600)
        self.newsubs: dict[str, tuple[float, list[Video]]] = {}   # user key -> (built at, videos)
        self.newsubs_tasks: dict[str, asyncio.Task] = {}
        self.enrich_sem = asyncio.Semaphore(enrich_concurrency)

    def _source(self, key: str, factory: Callable[[], Source], ttl: float | None = None) -> Source:
        source = self.sources.get(key)
        if source is None:
            source = factory()
            self.sources.set(key, source, ttl)
        return source

    # ----- enrichment ------------------------------------------------------------

    async def enrich(self, videos: list[Video]) -> list[Video]:
        """Fill in full descriptions, publish dates, likes and categories."""
        missing = [v.video_id for v in videos if not v.enriched and self.details.get(v.video_id) is None]
        missing = list(dict.fromkeys(missing))
        if missing:
            if self.api.api_key:
                try:
                    for detail in await self.api.videos(missing):
                        self.details.set(detail.video_id, detail)
                except DataAPIError as exc:
                    log.warning("Data API enrichment failed, using InnerTube: %s", exc)
            still = [vid for vid in missing if self.details.get(vid) is None]
            await asyncio.gather(*(self._enrich_one(vid) for vid in still))
            if self.use_ryd:
                await asyncio.gather(*(self._ryd(vid) for vid in missing))
        for v in videos:
            detail = self.details.get(v.video_id)
            if detail is not None and detail is not v:
                v.merge(detail)
        return videos

    async def _enrich_one(self, video_id: str) -> None:
        async with self.enrich_sem:
            detail = None
            try:
                detail = await self.it.video_from_player(video_id, self.region)
            except (InnerTubeError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
                log.debug("player failed for %s: %s", video_id, exc)
            if detail is None or (not detail.title and not detail.unavailable_reason):
                try:
                    detail = await self.it.video_from_next(video_id, self.region) or detail
                except (InnerTubeError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
                    log.debug("next failed for %s: %s", video_id, exc)
            if detail is not None:
                self.details.set(video_id, detail)

    async def _ryd(self, video_id: str) -> None:
        """Dislike estimates from the Return YouTube Dislike project (opt-in)."""
        detail = self.details.get(video_id)
        if detail is None or detail.dislikes is not None:
            return
        try:
            async with self.session.get("https://returnyoutubedislikeapi.com/votes",
                                        params={"videoId": video_id},
                                        timeout=aiohttp.ClientTimeout(total=5)) as r:
                if r.status == 200:
                    data = await r.json(content_type=None)
                    detail.dislikes = int(data.get("dislikes") or 0)
                    if detail.likes is None and data.get("likes") is not None:
                        detail.likes = int(data["likes"])
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            pass

    async def video(self, video_id: str) -> Video | None:
        v = Video(video_id=video_id)
        await self.enrich([v])
        return v if v.title else None

    async def videos(self, ids: list[str]) -> list[Video]:
        vs = [Video(video_id=i) for i in ids]
        await self.enrich(vs)
        return vs

    async def page(self, source: Source, start: int, count: int) -> tuple[list[Video], int]:
        items, total = await source.page(start, count)
        await self.enrich(items)
        return items, total

    # ----- sources ------------------------------------------------------------------

    def search(self, query: str, orderby: str = "relevance", time: str | None = None,
               region: str | None = None) -> Source:
        sort = ORDER_SORTS.get(orderby)
        upload = TIME_FILTERS.get(time or "all_time")
        params = search_params(sort, upload)
        gl = region or self.region

        async def fetch(token):
            videos, nxt, estimated = await self.it.search(query, params, token, gl)
            return videos, nxt, estimated

        return self._source(f"search|{query}|{params}|{gl}", lambda: Source(fetch, playable))

    def most_recent(self, region: str | None = None) -> Source:
        """Newest uploads. Search needs a query; "the" with an upload-date
        order and a last-hour filter gives a stream of fresh videos."""
        params = search_params(2, 1)
        gl = region or self.region

        async def fetch(token):
            return await self.it.search("the", params, token, gl)

        return self._source(f"recent|{gl}", lambda: Source(fetch, playable), ttl=5 * 60)

    def most_viewed(self, region: str, time: str | None) -> Source:
        return self.search("*", "viewCount", time or "all_time", region)

    def top_rated(self, region: str, time: str | None) -> Source:
        """Popular videos for the period, ordered by likes per view (modern
        YouTube has no public rating order)."""
        time = time or "all_time"

        async def fetch(_token):
            candidates = self.most_viewed(region, time)
            await candidates.ensure(60)
            pool = list(candidates.items[:60])
            await self.enrich(pool)
            pool = [v for v in pool if v.playable and (v.views or 0) >= 10_000]
            pool.sort(key=lambda v: (v.likes or 0) / max(v.views or 1, 1), reverse=True)
            return pool, None, len(pool)

        return self._source(f"top_rated|{region}|{time}", lambda: Source(fetch, playable))

    def featured(self, region: str) -> Source:
        """With an API key: YouTube's own most-popular chart. Without one: a
        mix of what is popular today and the Music, News and Sports topic
        channels."""
        if self.api.api_key:
            async def fetch_chart(token):
                try:
                    return await self.api.most_popular(region, token)
                except DataAPIError as exc:
                    log.warning("mostPopular failed (%s); falling back to keyless featured feed", exc)
                    return await self._featured_mix(region, token if isinstance(token, list) else None)
            return self._source(f"featured|{region}|api", lambda: Source(fetch_chart, playable))

        async def fetch_mix(token):
            return await self._featured_mix(region, token)
        return self._source(f"featured|{region}", lambda: Source(fetch_mix, playable))

    async def _featured_mix(self, region: str, token: list | None):
        popular = search_params(3, 2)

        async def part(i: int, sub):
            if sub == "":
                return [], ""
            try:
                if i == 0:
                    videos, nxt, _ = await self.it.search("*", popular, sub, region)
                    return videos, nxt or ""
                channel = (MUSIC_CHANNEL, NEWS_CHANNEL, SPORTS_CHANNEL)[i - 1]
                if sub is not None:
                    return [], ""
                videos, _ = await self.it.browse_videos(channel, gl=region)
                return videos, ""    # shelf continuations are not worth following
            except (InnerTubeError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
                log.warning("featured source %d failed: %s", i, exc)
                return [], ""

        subs = token or [None, None, None, None]
        results = await asyncio.gather(*(part(i, s) for i, s in enumerate(subs)))
        lists = [r[0] for r in results]
        merged = []
        for row in range(max((len(l) for l in lists), default=0)):
            for l in lists:
                if row < len(l):
                    merged.append(l[row])
        next_token = [r[1] for r in results]
        return merged, (next_token if any(next_token) else None), None

    def related(self, video_id: str) -> Source:
        async def fetch(token):
            videos, nxt = await self.it.related(video_id, token, self.region)
            return videos, nxt, None
        return self._source(f"related|{video_id}", lambda: Source(fetch, playable))

    async def channel_id_for(self, name: str) -> str | None:
        if CHANNEL_ID_RE.match(name):
            return name

        async def load():
            return await self.it.resolve_channel(name) or ""
        return await self.channels.get_or_create(name.lower(), load) or None

    def uploads(self, channel_id: str) -> Source:
        # UULF lists only long-form uploads. The plain UU list mixes in Shorts, which
        # the app can't play, and can start with a whole page of them.
        async def fetch(token):
            videos, nxt = await self._uploads_page(channel_id, token)
            return videos, nxt, None
        return self._source(f"uploads|{channel_id}", lambda: Source(fetch, playable), ttl=10 * 60)

    async def _uploads_page(self, channel_id: str, token: Any = None) -> tuple[list[Video], Any]:
        if token:
            videos, nxt = await self.it.browse_videos(None, continuation=token, gl=self.region)
        else:
            try:
                videos, nxt = await self.it.browse_videos("VLUULF" + channel_id[2:], gl=self.region)
            except InnerTubeError:
                videos, nxt = [], None
            if not videos and not nxt:
                videos, nxt = await self.it.browse_videos("VLUU" + channel_id[2:], gl=self.region)
        for v in videos:
            v.channel_id = v.channel_id or channel_id
        return videos, nxt

    # ----- new videos from subscriptions --------------------------------------------
    # The old newsubscriptionvideos feed: the newest uploads across everyone a user
    # subscribes to. Building it reads one upload list per channel, which takes a
    # while for hundreds of subscriptions, so the result is kept per user, served
    # straight away and rebuilt in the background once it is old.

    async def subscription_videos(self, key: str, channels: Channels) -> Source:
        built = self.newsubs.get(key)
        if built is None:
            # shield: the build carries on if the app gives up waiting.
            videos = await asyncio.shield(self.refresh_subscription_videos(key, channels))
        else:
            if built[0] < time.time() - SUBSCRIPTION_REFRESH:
                self.refresh_subscription_videos(key, channels)
            videos = built[1]
        return static_source(videos)

    def warm_subscription_videos(self, key: str, channels: Channels) -> None:
        if key not in self.newsubs:
            self.refresh_subscription_videos(key, channels)

    def forget_subscription_videos(self, key: str) -> None:
        """Subscriptions changed: rebuild on the next request (serving the old list meanwhile)."""
        if key in self.newsubs:
            self.newsubs[key] = (0.0, self.newsubs[key][1])

    def refresh_subscription_videos(self, key: str, channels: Channels) -> asyncio.Task:
        task = self.newsubs_tasks.get(key)
        if task is None:
            task = asyncio.create_task(self._build_subscription_videos(key, channels))
            self.newsubs_tasks[key] = task

            def done(t: asyncio.Task) -> None:
                self.newsubs_tasks.pop(key, None)
                if not t.cancelled():
                    t.exception()  # logged in the build; don't warn about it again
            task.add_done_callback(done)
        return task

    async def _build_subscription_videos(self, key: str, channels: Channels) -> list[Video]:
        started = time.monotonic()
        try:
            ids = list(dict.fromkeys(c for c in await channels() if c))
            sem = asyncio.Semaphore(SUBSCRIPTION_CONCURRENCY)

            async def latest(channel_id: str) -> list[Video]:
                cached = self.sources.get(f"uploads|{channel_id}")
                if cached is not None and (cached.exhausted or len(cached.items) >= SUBSCRIPTION_PER_CHANNEL):
                    return cached.items[:SUBSCRIPTION_PER_CHANNEL]
                async with sem:
                    try:
                        videos, _ = await self._uploads_page(channel_id)
                    except Exception as exc:  # one broken channel shouldn't empty the feed
                        log.debug("no uploads for %s: %s", channel_id, exc)
                        return []
                return [v for v in videos if playable(v)][:SUBSCRIPTION_PER_CHANNEL]

            pools = await asyncio.gather(*(latest(c) for c in ids))
            oldest = dt.datetime.min.replace(tzinfo=dt.timezone.utc)
            newest_first = lambda v: v.published or oldest  # noqa: E731
            # The upload lists only say "3 days ago"; exact dates come from enrich().
            seen: set[str] = set()
            videos = [v for v in sorted((v for pool in pools for v in pool), key=newest_first, reverse=True)
                      if not (v.video_id in seen or seen.add(v.video_id))][:SUBSCRIPTION_VIDEOS]
            await self.enrich(videos)
            videos.sort(key=newest_first, reverse=True)
        except Exception:
            log.warning("could not build new subscription videos for %s", key, exc_info=True)
            if key in self.newsubs:
                return self.newsubs[key][1]
            raise
        self.newsubs[key] = (time.time(), videos)
        log.info("new subscription videos for %s: %d channels in %.1fs", key, len(ids), time.monotonic() - started)
        return videos

    async def close(self) -> None:
        for task in list(self.newsubs_tasks.values()):
            task.cancel()

    def playlist(self, playlist_id: str) -> Source:
        async def fetch(token):
            videos, nxt = await self.it.browse_videos(None if token else "VL" + playlist_id, continuation=token,
                                                     gl=self.region)
            return videos, nxt, None
        return self._source(f"playlist|{playlist_id}", lambda: Source(fetch, playable), ttl=10 * 60)

    def comments(self, video_id: str) -> Source:
        async def fetch(token):
            comments, nxt, total = await self.it.comments(video_id if token is None else None, token, self.region)
            return comments, nxt, total
        return self._source(f"comments|{video_id}", lambda: Source(fetch, key=lambda c: c.comment_id),
                            ttl=10 * 60)
