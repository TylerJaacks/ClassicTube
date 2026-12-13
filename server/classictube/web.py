"""HTTP routes: the GData v2 API the old app calls, plus the media proxies."""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import secrets
from urllib.parse import quote

import aiohttp
from aiohttp import web

from . import gdata
from .accounts import Accounts, AlreadyExists, AuthError, NotFound, User
from .cache import TTLCache
from .catalog import Catalog
from .config import Config
from .dataapi import DataAPIError
from .innertube import InnerTubeError
from .models import VIDEO_ID_RE, Video
from .streams import StreamError, StreamResolver, wait_until_available

log = logging.getLogger(__name__)

ATOM = "application/atom+xml"
VID = r"{vid:[0-9A-Za-z_-]{11}}"
UPSTREAM_CHUNK = 4 * 1024 * 1024
SUPPORTED_REGIONS = {"AU", "BR", "CA", "CZ", "FR", "DE", "GB", "NL", "HK", "IN", "IE", "IL", "IT", "JP", "MX",
                     "NZ", "PL", "RU", "KR", "ES", "SE", "TW", "US"}
FEED_TITLES = {"recently_featured": "Recently Featured", "most_viewed": "Most Viewed", "top_rated": "Top Rated",
               "most_popular": "Most Popular", "most_recent": "Most Recent"}


def atom(body: str, status: int = 200) -> web.Response:
    return web.Response(text=body, status=status, content_type=ATOM, charset="utf-8")


def gdata_error(status: int, code: str, reason: str) -> web.Response:
    return web.Response(text=gdata.error_document(code, reason), status=status,
                        content_type="application/vnd.google.gdata.error+xml", charset="utf-8")


def paging(request: web.Request, default: int = 25) -> tuple[int, int]:
    def num(name: str, fallback: int) -> int:
        try:
            return int(request.query.get(name, fallback))
        except ValueError:
            return fallback
    start = max(1, num("start-index", 1))
    count = min(50, max(1, num("max-results", default)))
    return start, count


def _ids_from_xml(body: str) -> list[str]:
    """Video IDs from <id> elements: bare IDs or .../videos/ID URLs."""
    ids = []
    for raw in re.findall(r"<(?:\w+:)?id>\s*([^<]+?)\s*</(?:\w+:)?id>", body):
        candidate = raw.rstrip("/").split("/")[-1].split(":")[-1]
        if VIDEO_ID_RE.match(candidate):
            ids.append(candidate)
    return ids


def _tag_text(body: str, tag: str) -> str:
    m = re.search(rf"<{tag}(?:\s[^>]*)?>(.*?)</{tag}>", body, re.S)
    return html.unescape(m.group(1).strip()) if m else ""


class App:
    def __init__(self, cfg: Config, session: aiohttp.ClientSession, catalog: Catalog,
                 streams: StreamResolver, accounts: Accounts):
        self.cfg = cfg
        self.session = session
        self.catalog = catalog
        self.streams = streams
        self.accounts = accounts
        self.thumbs = TTLCache(maxsize=3000, ttl=6 * 3600)

    # ----- helpers ------------------------------------------------------------

    def base(self, request: web.Request) -> str:
        if self.cfg.public_url:
            return self.cfg.public_url.rstrip("/")
        return f"http://{request.host}"

    def formats(self) -> tuple[int, ...]:
        return (3, 8, 2, 9) if self.cfg.hd else (3, 2, 9)

    def user(self, request: web.Request) -> User | None:
        return self.accounts.user_for_header(request.headers.get("Authorization"))

    def require_user(self, request: web.Request) -> User:
        user = self.user(request)
        if user is None:
            raise web.HTTPUnauthorized(text="<HTML><HEAD><TITLE>Token invalid</TITLE></HEAD>"
                                            "<BODY><H1>Token invalid</H1></BODY></HTML>",
                                       content_type="text/html")
        return user

    def video_feed(self, request: web.Request, *, videos: list[Video], total: int, start: int, count: int,
                   feed_id: str, title: str, entries: list[str] | None = None, extra_links: str = "",
                   author: str = "YouTube") -> web.Response:
        base = self.base(request)
        if entries is None:
            entries = [gdata.video_entry(v, base, formats=self.formats()) for v in videos]
        params = {k: v for k, v in request.query.items() if k not in ("start-index", "max-results")}
        url_base = base + request.path
        nxt, prev = gdata.page_links(url_base, params, start, count, total)
        return atom(gdata.feed(base=base, self_url=base + request.path_qs, feed_id=feed_id, title=title, entries=entries, start_index=start,
                               items_per_page=count, total=total, extra_links=extra_links, author=author,
                               next_url=nxt, prev_url=prev))

    async def paged(self, request: web.Request, source, feed_id: str, title: str, default: int = 25):
        start, count = paging(request, default)
        videos, total = await self.catalog.page(source, start, count)
        return self.video_feed(request, videos=videos, total=total, start=start, count=count,
                               feed_id=feed_id, title=title)

    # ----- standard feeds and search ---------------------------------------------------

    async def standard_feed(self, request: web.Request) -> web.Response:
        name = request.match_info["feed"].split("_", 2)
        feed = "_".join(name[:2]) if len(name) >= 2 else name[0]
        region = request.match_info.get("region", self.cfg.region).upper()
        region = region if region in SUPPORTED_REGIONS else self.cfg.region
        time = request.query.get("time")
        if feed in ("recently_featured", "most_popular", "top_favorites"):
            source = self.catalog.featured(region)
        elif feed == "most_viewed":
            source = self.catalog.most_viewed(region, time)
        elif feed == "top_rated":
            source = self.catalog.top_rated(region, time)
        elif feed == "most_recent":
            source = self.catalog.most_recent(region)
        else:
            return gdata_error(404, "ResourceNotFoundException", f"Unknown standard feed {feed}")
        return await self.paged(request, source, f"tag:youtube.com,2008:standardfeed:{region.lower()}:{feed}",
                                FEED_TITLES.get(feed, feed))

    async def videos_search(self, request: web.Request) -> web.Response:
        q = request.query.get("q", "").strip()
        orderby = request.query.get("orderby", "relevance")
        time = request.query.get("time")
        if not q:
            if orderby in ("updated", "published"):
                source = self.catalog.most_recent()
            else:
                source = self.catalog.most_viewed(self.cfg.region, time)
            title = "Most Recent"
        else:
            source = self.catalog.search(q, orderby, time)
            title = f"Videos matching: {q}"
        return await self.paged(request, source, "tag:youtube.com,2008:videos", title)

    async def video(self, request: web.Request) -> web.Response:
        vid = request.match_info["vid"]
        v = await self.catalog.video(vid)
        if v is None:
            return gdata_error(404, "ResourceNotFoundException", "Video not found")
        return atom(gdata.single_entry(gdata.video_entry(v, self.base(request), formats=self.formats())))

    async def related(self, request: web.Request) -> web.Response:
        vid = request.match_info["vid"]
        return await self.paged(request, self.catalog.related(vid),
                                f"tag:youtube.com,2008:video:{vid}:related", "Related videos")

    async def batch(self, request: web.Request) -> web.Response:
        body = await request.text()
        ids = list(dict.fromkeys(_ids_from_xml(body)))[:50]
        videos = await self.catalog.videos(ids)
        base = self.base(request)
        entries = []
        for v in videos:
            found = bool(v.title)
            if not found:
                v.title = "Video not available"
                v.unavailable_reason = "deleted"
            entries.append(gdata.video_entry(v, base, formats=self.formats(), batch_status=200 if found else 404,
                                             extra="<batch:operation type='query'/>"))
        return self.video_feed(request, videos=videos, total=len(entries), start=1, count=max(1, len(entries)),
                               feed_id="tag:youtube.com,2008:batchfeed", title="Batch video feed",
                               entries=entries)

    # ----- comments, ratings, complaints ------------------------------------------------

    async def comments(self, request: web.Request) -> web.Response:
        vid = request.match_info["vid"]
        start, count = paging(request, 10)
        base = self.base(request)
        local = self.accounts.local_comments(vid)
        source = self.catalog.comments(vid)
        items: list = []
        total = len(local)
        if start - 1 < len(local):
            items = local[start - 1:start - 1 + count]
        remaining = count - len(items)
        if remaining > 0 or start == 1:
            offset = max(1, start - len(local))
            try:
                more, remote_total = await source.page(offset, remaining if remaining > 0 else 1)
            except (InnerTubeError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
                log.warning("comments failed for %s: %s", vid, exc)
                more, remote_total = [], 0
            if remaining > 0:
                items += more
            total += remote_total
        entries = [gdata.comment_entry(c, vid, base) for c in items]
        params = {k: v for k, v in request.query.items() if k not in ("start-index", "max-results")}
        nxt, prev = gdata.page_links(f"{base}/feeds/api/videos/{vid}/comments", params, start, count, total)
        return atom(gdata.feed(base=base, self_url=f"{base}/feeds/api/videos/{vid}/comments",
                               feed_id=f"tag:youtube.com,2008:video:{vid}:comments", title="Comments",
                               entries=entries, start_index=start, items_per_page=count, total=total,
                               next_url=nxt, prev_url=prev))

    async def post_comment(self, request: web.Request) -> web.Response:
        user = self.require_user(request)
        vid = request.match_info["vid"]
        text = _tag_text(await request.text(), "content")
        if not text:
            return gdata_error(400, "InvalidEntryException", "Comment is empty")
        try:
            comment = await self.accounts.comment(user, vid, text)
        except DataAPIError as exc:
            return gdata_error(403 if exc.status == 403 else 400, "ServiceForbiddenException", str(exc))
        return atom(gdata.single_entry(gdata.comment_entry(comment, vid, self.base(request))), 201)

    async def post_rating(self, request: web.Request) -> web.Response:
        user = self.require_user(request)
        vid = request.match_info["vid"]
        m = re.search(r"value=[\"'](\w+)[\"']", await request.text())
        value = m.group(1) if m else "like"
        if value.isdigit():  # GData v1 star ratings
            value = "like" if int(value) >= 3 else "dislike"
        try:
            await self.accounts.rate(user, vid, value)
        except DataAPIError as exc:
            return gdata_error(400, "InvalidEntryException", str(exc))
        return atom(gdata.single_entry(f"<entry><id>tag:youtube.com,2008:video:{vid}:rating</id>"
                                       f"<yt:rating value='{value}'/></entry>"), 201)

    async def post_complaint(self, request: web.Request) -> web.Response:
        self.require_user(request)
        log.info("complaint filed for %s (not forwarded to YouTube)", request.match_info["vid"])
        return atom(gdata.single_entry("<entry><id>tag:youtube.com,2008:complaint</id></entry>"), 201)

    # ----- captions ------------------------------------------------------------------------

    async def caption_feed(self, request: web.Request) -> web.Response:
        vid = request.match_info["vid"]
        try:
            tracks = await self.streams.caption_tracks(vid)
        except StreamError as exc:
            log.info("no captions for %s: %s", vid, exc)
            tracks = []
        return atom(gdata.caption_feed(vid, self.base(request), tracks))

    async def caption_track(self, request: web.Request) -> web.Response:
        vid, key = request.match_info["vid"], request.match_info["key"]
        try:
            srt = await self.streams.caption_srt(self.session, vid, key)
        except (StreamError, aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            log.warning("caption %s/%s failed: %s", vid, key, exc)
            srt = None
        if srt is None:
            return web.Response(status=404, text="Not found")
        return web.Response(text=srt, content_type="text/plain", charset="utf-8")

    # ----- users ---------------------------------------------------------------------------

    async def user_uploads(self, request: web.Request) -> web.Response:
        name = request.match_info["user"]
        if name == "default":
            user = self.require_user(request)
            channel = self.accounts.uploads_channel(user)
            if not channel:
                start, count = paging(request)
                return self.video_feed(request, videos=[], total=0, start=start, count=count,
                                       feed_id="tag:youtube.com,2008:user:default:uploads", title="Uploads")
        else:
            channel = await self.catalog.channel_id_for(name)
            if not channel:
                return gdata_error(404, "ResourceNotFoundException", "User not found")
        return await self.paged(request, self.catalog.uploads(channel),
                                f"tag:youtube.com,2008:user:{name}:uploads", f"Uploads by {name}")

    async def favorites(self, request: web.Request) -> web.Response:
        start, count = paging(request)
        base = self.base(request)
        batch_link = (f"<link rel='http://schemas.google.com/g/2005#batch' type='application/atom+xml' "
                      f"href='{base}/feeds/api/users/default/favorites/batch'/>")
        if request.match_info["user"] != "default":
            return self.video_feed(request, videos=[], total=0, start=start, count=count, extra_links=batch_link,
                                   feed_id=f"tag:youtube.com,2008:user:{request.match_info['user']}:favorites",
                                   title="Favorites")
        user = self.require_user(request)
        favs = await self.accounts.favorites(user)
        page = favs[start - 1:start - 1 + count]
        videos = await self.catalog.videos([vid for _, vid in page])
        entries = [gdata.video_entry(v, base, formats=self.formats(),
                                     entry_id=f"tag:youtube.com,2008:user:{user.key}:favorite:{entry_id}",
                                     edit_url=f"{base}/feeds/api/users/default/favorites/{entry_id}")
                   for (entry_id, _), v in zip(page, videos)]
        return self.video_feed(request, videos=videos, total=len(favs), start=start, count=count, entries=entries,
                               extra_links=batch_link, feed_id=f"tag:youtube.com,2008:user:{user.key}:favorites",
                               title=f"Favorites of {self.accounts.display_name(user)}",
                               author=self.accounts.display_name(user))

    async def add_favorite(self, request: web.Request) -> web.Response:
        user = self.require_user(request)
        ids = _ids_from_xml(await request.text())
        if not ids:
            return gdata_error(400, "InvalidEntryException", "No video ID")
        try:
            entry_id = await self.accounts.add_favorite(user, ids[0])
        except AlreadyExists as exc:
            return gdata_error(400, "InvalidEntryException", str(exc))
        base = self.base(request)
        v = (await self.catalog.videos([ids[0]]))[0]
        return atom(gdata.single_entry(gdata.video_entry(
            v, base, formats=self.formats(), entry_id=f"tag:youtube.com,2008:user:{user.key}:favorite:{entry_id}",
            edit_url=f"{base}/feeds/api/users/default/favorites/{entry_id}")), 201)

    async def favorites_batch(self, request: web.Request) -> web.Response:
        user = self.require_user(request)
        body = await request.text()
        entries = []
        for vid in _ids_from_xml(body):
            try:
                entry_id = await self.accounts.add_favorite(user, vid)
                code = 201
            except AlreadyExists:
                entry_id, code = vid, 200
            entries.append(f"<entry><id>tag:youtube.com,2008:user:{user.key}:favorite:{entry_id}</id>"
                           f"<batch:operation type='insert'/><batch:status code='{code}' reason='Created'/></entry>")
        return atom(gdata.feed(base=self.base(request), self_url=self.base(request) + request.path,
                               feed_id="tag:youtube.com,2008:batchfeed", title="Batch", entries=entries,
                               start_index=1, items_per_page=len(entries), total=len(entries)))

    async def delete_favorite(self, request: web.Request) -> web.Response:
        user = self.require_user(request)
        try:
            await self.accounts.remove_favorite(user, request.match_info["entry"])
        except NotFound:
            return gdata_error(404, "ResourceNotFoundException", "Favorite not found")
        return web.Response(status=200)

    # ----- playlists -----------------------------------------------------------------------

    async def playlists(self, request: web.Request) -> web.Response:
        user = self.require_user(request)
        base = self.base(request)
        items = await self.accounts.playlists(user)
        entries = [gdata.playlist_entry(base=base, playlist_id=p["id"], title=p["title"], summary=p["summary"],
                                        count=p["count"], feed_href=f"{base}/feeds/api/playlists/{p['id']}",
                                        edit_href=f"{base}/feeds/api/users/default/playlists/{p['id']}")
                   for p in items]
        return atom(gdata.feed(base=base, self_url=base + request.path, entries=entries,
                               feed_id=f"tag:youtube.com,2008:user:{user.key}:playlists", title="Playlists",
                               start_index=1, items_per_page=max(1, len(entries)), total=len(entries),
                               author=self.accounts.display_name(user)))

    async def create_playlist(self, request: web.Request) -> web.Response:
        user = self.require_user(request)
        body = await request.text()
        title = _tag_text(body, "title") or "Untitled"
        summary = _tag_text(body, "summary")
        p = await self.accounts.create_playlist(user, title, summary)
        base = self.base(request)
        return atom(gdata.single_entry(gdata.playlist_entry(
            base=base, playlist_id=p["id"], title=title, summary=summary, count=0,
            feed_href=f"{base}/feeds/api/playlists/{p['id']}",
            edit_href=f"{base}/feeds/api/users/default/playlists/{p['id']}")), 201)

    async def delete_playlist(self, request: web.Request) -> web.Response:
        user = self.require_user(request)
        try:
            await self.accounts.delete_playlist(user, request.match_info["pid"])
        except NotFound:
            return gdata_error(404, "ResourceNotFoundException", "Playlist not found")
        return web.Response(status=200)

    async def playlist(self, request: web.Request) -> web.Response:
        pid = request.match_info["pid"]
        user = self.user(request)
        start, count = paging(request)
        base = self.base(request)
        known = await self.accounts.playlist_items(user, pid)
        if known is None:
            return await self.paged(request, self.catalog.playlist(pid), f"tag:youtube.com,2008:playlist:{pid}",
                                    "Playlist")
        title, items = known
        page = items[start - 1:start - 1 + count]
        videos = await self.catalog.videos([vid for _, vid in page])
        entries = [gdata.video_entry(v, base, formats=self.formats(),
                                     entry_id=f"tag:youtube.com,2008:playlist:{pid}:{item_id}",
                                     edit_url=f"{base}/feeds/api/playlists/{pid}/{item_id}")
                   for (item_id, _), v in zip(page, videos)]
        return self.video_feed(request, videos=videos, total=len(items), start=start, count=count, entries=entries,
                               feed_id=f"tag:youtube.com,2008:playlist:{pid}", title=title or "Playlist")

    async def add_playlist_item(self, request: web.Request) -> web.Response:
        user = self.require_user(request)
        pid = request.match_info["pid"]
        ids = _ids_from_xml(await request.text())
        if not ids:
            return gdata_error(400, "InvalidEntryException", "No video ID")
        try:
            item_id = await self.accounts.add_playlist_item(user, pid, ids[0])
        except NotFound:
            return gdata_error(404, "ResourceNotFoundException", "Playlist not found")
        base = self.base(request)
        v = (await self.catalog.videos([ids[0]]))[0]
        return atom(gdata.single_entry(gdata.video_entry(
            v, base, formats=self.formats(), entry_id=f"tag:youtube.com,2008:playlist:{pid}:{item_id}",
            edit_url=f"{base}/feeds/api/playlists/{pid}/{item_id}")), 201)

    async def delete_playlist_item(self, request: web.Request) -> web.Response:
        user = self.require_user(request)
        try:
            await self.accounts.remove_playlist_item(user, request.match_info["pid"], request.match_info["item"])
        except NotFound:
            return gdata_error(404, "ResourceNotFoundException", "Playlist entry not found")
        return web.Response(status=200)

    # ----- subscriptions ---------------------------------------------------------------------

    def _subscription_entry(self, base: str, s: dict) -> str:
        return gdata.subscription_entry(base=base, sub_id=s["id"], kind=s.get("kind", "channel"), name=s["name"],
                                        display=s.get("display") or s["name"],
                                        feed_href=f"{base}/feeds/api/users/{quote(s['name'], safe='')}/uploads",
                                        edit_href=f"{base}/feeds/api/users/default/subscriptions/{s['id']}")

    async def subscriptions(self, request: web.Request) -> web.Response:
        user = self.require_user(request)
        base = self.base(request)
        entries = [self._subscription_entry(base, s) for s in await self.accounts.subscriptions(user)]
        return atom(gdata.feed(base=base, self_url=base + request.path, entries=entries,
                               feed_id=f"tag:youtube.com,2008:user:{user.key}:subscriptions", title="Subscriptions",
                               start_index=1, items_per_page=max(1, len(entries)), total=len(entries),
                               author=self.accounts.display_name(user)))

    async def new_subscription_videos(self, request: web.Request) -> web.Response:
        name = request.match_info["user"]
        feed_id, title = f"tag:youtube.com,2008:user:{name}:newsubscriptionvideos", "New Subscription Videos"
        if name != "default":
            start, count = paging(request)
            return self.video_feed(request, videos=[], total=0, start=start, count=count,
                                   feed_id=feed_id, title=title)
        user = self.require_user(request)
        source = await self.catalog.subscription_videos(user.key, self._subscribed_channels(user))
        return await self.paged(request, source, feed_id, title)

    def _subscribed_channels(self, user: User):
        async def channels() -> list[str]:
            return [s.get("channel_id") for s in await self.accounts.subscriptions(user)
                    if s.get("kind", "channel") == "channel"]
        return channels

    def warm_subscription_videos(self, user: User) -> None:
        """Start building the new-subscription-videos feed before the app asks for it."""
        if user.google and not self.accounts.oauth:
            return  # can't use a linked account without the OAuth client
        if user.google or user.record.get("subscriptions"):
            self.catalog.warm_subscription_videos(user.key, self._subscribed_channels(user))

    async def warm_all(self, app: web.Application) -> None:
        for key in list(self.accounts.store.data["users"]):
            user = self.accounts.store.user(key)
            if user:
                self.warm_subscription_videos(user)

    async def subscribe(self, request: web.Request) -> web.Response:
        user = self.require_user(request)
        name = _tag_text(await request.text(), "yt:username")
        if not name:
            return gdata_error(400, "InvalidEntryException", "No user name")
        try:
            sub = await self.accounts.subscribe(user, name)
            self.catalog.forget_subscription_videos(user.key)
        except AlreadyExists as exc:
            return gdata_error(400, "InvalidEntryException", str(exc))
        except NotFound:
            return gdata_error(404, "ResourceNotFoundException", "User not found")
        return atom(gdata.single_entry(self._subscription_entry(self.base(request), sub)), 201)

    async def unsubscribe(self, request: web.Request) -> web.Response:
        user = self.require_user(request)
        try:
            await self.accounts.unsubscribe(user, request.match_info["sid"])
            self.catalog.forget_subscription_videos(user.key)
        except NotFound:
            return gdata_error(404, "ResourceNotFoundException", "Subscription not found")
        return web.Response(status=200)

    # ----- sign in -------------------------------------------------------------------------------

    async def client_login(self, request: web.Request) -> web.Response:
        form = await request.post()
        try:
            token, name = await self.accounts.client_login(form.get("Email", ""), form.get("Passwd", ""),
                                                           self.base(request))
        except AuthError as exc:
            lines = [f"Error={exc.code}"]
            if exc.url:
                lines += [f"Url={exc.url}", "CaptchaToken=none", f"CaptchaUrl={exc.url}"]
            return web.Response(status=403, text="\n".join(lines) + "\n", content_type="text/plain")
        user = self.accounts.store.user(form.get("Email", ""))
        if user:
            self.warm_subscription_videos(user)
        return web.Response(text=f"SID=none\nLSID=none\nAuth={token}\nYouTubeUser={name}\n",
                            content_type="text/plain")

    async def apple_login1(self, request: web.Request) -> web.Response:
        # Device registration, step 1. The tweak skips device auth, but answer
        # anyway so an unpatched app gets a usable reply.
        r2 = secrets.token_urlsafe(24)
        return web.Response(text=f"r2={r2}\nhmackr2={secrets.token_hex(16)}\n", content_type="text/plain")

    async def apple_login2(self, request: web.Request) -> web.Response:
        return web.Response(text=f"Auth=device-{secrets.token_urlsafe(24)}\nExpiry=43200\n",
                            content_type="text/plain")

    # ----- account link page (opened in Safari from the "Sign In" alert) -----------------

    def _page(self, title: str, body: str, refresh: int | None = None) -> web.Response:
        meta = f"<meta http-equiv='refresh' content='{refresh}'>" if refresh else ""
        return web.Response(content_type="text/html", charset="utf-8", text=(
            "<!DOCTYPE html><html><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width, initial-scale=1'>"
            f"<title>{html.escape(title)}</title>{meta}<style>"
            "body{font-family:Helvetica,Arial,sans-serif;margin:0;background:#eee;color:#222}"
            "h1{background:#c00;color:#fff;margin:0;padding:14px 16px;font-size:20px}"
            ".box{background:#fff;margin:16px;padding:16px;border-radius:8px;border:1px solid #ccc}"
            "button{font-size:17px;padding:10px 14px;margin:6px 0;width:100%}"
            ".code{font-size:32px;font-weight:bold;letter-spacing:4px;text-align:center;margin:12px 0}"
            "</style></head><body>"
            f"<h1>{html.escape(title)}</h1>{body}</body></html>"))

    async def link_page(self, request: web.Request) -> web.Response:
        nonce = request.match_info["nonce"]
        link = self.accounts.link(nonce)
        if not link:
            return self._page("Link expired", "<div class='box'>This sign-in link has expired. "
                                              "Sign in again in the YouTube app to get a new one.</div>")
        name = html.escape(link["name"])
        if link.get("done"):
            kind = "your YouTube account" if link["done"] == "google" else "a local account on this server"
            return self._page("All set", f"<div class='box'><b>{name}</b> is now set up with {kind}.<br><br>"
                                         "Go back to the YouTube app and sign in again with the same "
                                         "name and password.</div>")
        link_button = ("<form method='post' action='/link/" + nonce + "/google'>"
                       "<button type='submit'>Link my YouTube account</button></form>")
        if link.get("error") == "no_channel":
            return self._page("Choose your channel", (
                "<div class='box'>The Google account you chose has no YouTube channel of its own.<br><br>"
                "If your channel is a brand account, Google lists it separately when it asks which "
                "account to use, with <b>YouTube</b> after its name. Link again and choose the channel."
                f"{link_button}</div>"))
        if link.get("device"):
            try:
                if await self.accounts.poll_google(nonce):
                    raise web.HTTPFound(f"/link/{nonce}")
                if not link.get("device"):  # the chosen account had no channel
                    raise web.HTTPFound(f"/link/{nonce}")
            except DataAPIError as exc:
                link.pop("device", None)
                return self._page("Google sign-in failed", f"<div class='box'>{html.escape(str(exc))}<br><br>"
                                                           f"<a href='/link/{nonce}'>Try again</a></div>")
            device = link["device"]
            return self._page("Link your YouTube account", (
                "<div class='box'>On a phone or computer, open<br><b>"
                f"{html.escape(device.get('verification_url', 'https://www.google.com/device'))}</b><br>"
                f"and enter this code:<div class='code'>{html.escape(device['user_code'])}</div>"
                "This page refreshes by itself once you have approved access.</div>"), refresh=5)
        if link.get("relink"):
            return self._page("YouTube Sign In", (
                f"<div class='box'><b>{name}</b> is linked to a Google account that has no YouTube "
                "channel. Link it again and, when Google asks which account to use, choose your "
                f"channel.{link_button}</div>"))
        return self._page("YouTube Sign In", (
            f"<div class='box'>There is no account called <b>{name}</b> on this server yet.</div>"
            f"<div class='box'>{link_button}"
            "Your favorites, playlists and subscriptions come from YouTube.</div>"
            "<div class='box'><form method='post' action='/link/" + nonce + "/local'>"
            "<button type='submit'>Create a local account</button></form>"
            "Favorites, playlists and subscriptions are kept on this server only.</div>"))

    async def link_google(self, request: web.Request) -> web.Response:
        nonce = request.match_info["nonce"]
        try:
            await self.accounts.start_google(nonce)
        except NotFound:
            pass
        except DataAPIError as exc:
            return self._page("Google sign-in failed", f"<div class='box'>{html.escape(str(exc))}</div>")
        raise web.HTTPFound(f"/link/{nonce}")

    async def link_local(self, request: web.Request) -> web.Response:
        nonce = request.match_info["nonce"]
        try:
            self.accounts.finish_local(nonce)
        except NotFound:
            pass
        raise web.HTTPFound(f"/link/{nonce}")

    # ----- media ---------------------------------------------------------------------------------

    async def thumbnail(self, request: web.Request) -> web.Response:
        vid, name = request.match_info["vid"], request.match_info["name"]
        key = f"{vid}/{name}"
        cached = self.thumbs.get(key)
        if cached is None:
            cached = await self._fetch_thumb(vid, name)
            if cached is None and name != "default":
                cached = await self._fetch_thumb(vid, "hqdefault" if name != "hqdefault" else "default")
            if cached is None:
                return web.Response(status=404)
            self.thumbs.set(key, cached)
        return web.Response(body=cached, content_type="image/jpeg",
                            headers={"Cache-Control": "public, max-age=86400"})

    async def _fetch_thumb(self, vid: str, name: str) -> bytes | None:
        try:
            async with self.session.get(f"https://i.ytimg.com/vi/{vid}/{name}.jpg",
                                        timeout=aiohttp.ClientTimeout(total=15)) as r:
                if r.status == 200:
                    return await r.read()
        except (aiohttp.ClientError, asyncio.TimeoutError):
            pass
        return None

    async def suggestions(self, request: web.Request) -> web.Response:
        q = request.query.get("q", "")
        hl = request.query.get("hl", "en")
        result = [q, []]
        if q:
            try:
                async with self.session.get("https://suggestqueries.google.com/complete/search",
                                            params={"client": "firefox", "ds": "yt", "hl": hl, "q": q,
                                                    "ie": "utf-8", "oe": "utf-8"},
                                            timeout=aiohttp.ClientTimeout(total=8)) as r:
                    data = json.loads(await r.text(encoding="utf-8", errors="replace"))
                    if isinstance(data, list) and len(data) > 1 and isinstance(data[1], list):
                        result = [q, [s for s in data[1] if isinstance(s, str)][:10]]
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
                log.debug("suggestions failed: %s", exc)
        return web.Response(text=json.dumps(result), content_type="application/json", charset="utf-8")

    async def videoplayback(self, request: web.Request) -> web.StreamResponse:
        vid = request.match_info["vid"]
        fmt = int(request.match_info["fmt"])
        if fmt == 8 and self.cfg.hd:
            return await self.hd_playlist(request, vid)
        for attempt in range(2):
            try:
                f = await self.streams.progressive(vid)
            except StreamError as exc:
                log.warning("cannot resolve %s: %s", vid, exc)
                return web.Response(status=404, text="Video unavailable")
            if f is None:
                if self.cfg.hd:  # fall back to a remux of the adaptive streams
                    return await self.hd_playlist(request, vid, hd=False)
                log.warning("%s has no progressive MP4 stream", vid)
                return web.Response(status=404, text="No compatible stream")
            try:
                return await self._proxy(request, f)
            except _Expired:
                self.streams.forget(vid)
                if attempt:
                    log.warning("googlevideo refused the stream for %s twice", vid)
                    return web.Response(status=502, text="Upstream refused")
        return web.Response(status=502)

    async def _proxy(self, request: web.Request, f: dict) -> web.StreamResponse:
        """Forward a byte range of a googlevideo URL, fetching it from upstream in
        chunks (long unchunked requests get throttled or cut off)."""
        headers = {k: v for k, v in (f.get("http_headers") or {}).items()
                   if k.lower() in ("user-agent", "accept-language", "origin", "referer")}
        await wait_until_available(f)
        size = f.get("filesize")
        if not size:
            async with self.session.get(f["url"], headers={**headers, "Range": "bytes=0-0"},
                                        timeout=aiohttp.ClientTimeout(total=20)) as r:
                if r.status in (403, 410):
                    raise _Expired()
                m = re.search(r"/(\d+)$", r.headers.get("Content-Range", ""))
                size = int(m.group(1)) if m else None
            if not size:
                return web.Response(status=502, text="Unknown stream size")
        start, end = 0, size - 1
        partial = False
        rng = request.headers.get("Range", "")
        m = re.match(r"bytes=(\d*)-(\d*)", rng)
        if m and (m.group(1) or m.group(2)):
            partial = True
            if m.group(1):
                start = int(m.group(1))
                if m.group(2):
                    end = min(int(m.group(2)), size - 1)
            else:  # suffix range: last N bytes
                start = max(0, size - int(m.group(2)))
            if start >= size or start > end:
                return web.Response(status=416, headers={"Content-Range": f"bytes */{size}"})
        resp = web.StreamResponse(status=206 if partial else 200)
        resp.headers["Content-Type"] = "video/mp4"
        resp.headers["Accept-Ranges"] = "bytes"
        resp.content_length = end - start + 1
        if partial:
            resp.headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        if request.method == "HEAD":
            await resp.prepare(request)
            return resp
        pos = start
        prepared = False
        while pos <= end:
            chunk_end = min(pos + UPSTREAM_CHUNK - 1, end)
            async with self.session.get(f["url"], headers={**headers, "Range": f"bytes={pos}-{chunk_end}"},
                                        timeout=aiohttp.ClientTimeout(total=None, sock_connect=15,
                                                                      sock_read=30)) as r:
                if r.status in (403, 410) and not prepared:
                    raise _Expired()
                if r.status not in (200, 206):
                    log.warning("upstream HTTP %s for %s", r.status, request.path)
                    break
                if not prepared:
                    await resp.prepare(request)
                    prepared = True
                async for data in r.content.iter_chunked(64 * 1024):
                    try:
                        await resp.write(data)
                    except ConnectionError:
                        # The app hung up: it left the video, or seeks with a new request.
                        log.debug("%s: the app closed the connection after %d bytes", request.path, pos - start)
                        return resp
                    pos += len(data)
            if pos <= chunk_end:  # upstream ended short
                break
        if not prepared:
            return web.Response(status=502, text="Upstream error")
        return resp

    async def hd_playlist(self, request: web.Request, vid: str, hd: bool = True) -> web.StreamResponse:
        hls = request.app.get("hls")
        if hls is None:
            return web.Response(status=404, text="HD playback needs ffmpeg")
        return await hls.playlist(request, vid, hd, self.base(request))

    async def hls_segment(self, request: web.Request) -> web.StreamResponse:
        hls = request.app.get("hls")
        if hls is None:
            raise web.HTTPNotFound()
        return await hls.segment(request)

    # ----- misc ----------------------------------------------------------------------------

    async def categories(self, request: web.Request) -> web.Response:
        return web.Response(text=gdata.categories_document(), content_type="application/atomcat+xml",
                            charset="utf-8")

    async def index(self, request: web.Request) -> web.Response:
        base = self.base(request)
        host = base.split("://", 1)[1]
        return self._page("ClassicTube server", (
            "<div class='box'>This server answers the old YouTube API for the iOS 2-6 YouTube app.</div>"
            f"<div class='box'>In Settings &gt; ClassicTube on the device, set the server to:"
            f"<div class='code' style='font-size:20px'>{html.escape(host)}</div></div>"
            f"<div class='box'>Try: <a href='/feeds/api/standardfeeds/US/most_viewed?max-results=5'>most viewed</a>, "
            f"<a href='/feeds/api/videos?q=cats&amp;max-results=5'>search</a></div>"))


class _Expired(Exception):
    """The stream URL expired or was refused; resolve it again."""


@web.middleware
async def log_errors(request: web.Request, handler):
    try:
        return await handler(request)
    except web.HTTPException:
        raise
    except (InnerTubeError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
        log.warning("%s %s: upstream error: %s", request.method, request.path_qs, exc)
        return gdata_error(503, "ServiceUnavailableException", "YouTube could not be reached")
    except DataAPIError as exc:
        log.warning("%s %s: Data API error: %s", request.method, request.path_qs, exc)
        return gdata_error(503 if exc.status >= 500 else 400, "ServiceException", str(exc))
    except (ConnectionResetError, asyncio.CancelledError):
        raise
    except Exception:
        log.exception("%s %s failed", request.method, request.path_qs)
        return gdata_error(500, "InternalError", "Internal server error")


def build_routes(app: web.Application, h: App) -> None:
    r = app.router
    r.add_get("/", h.index)
    # standard feeds and video lookups
    r.add_get("/feeds/api/standardfeeds/{feed}", h.standard_feed)
    r.add_get("/feeds/api/standardfeeds/{region}/{feed}", h.standard_feed)
    r.add_get("/feeds/api/videos", h.videos_search)
    r.add_get("/feeds/api/videos/", h.videos_search)
    r.add_post("/feeds/api/videos/batch", h.batch)
    r.add_get(f"/feeds/api/videos/{VID}", h.video)
    r.add_get(f"/feeds/api/videos/{VID}/related", h.related)
    r.add_get(f"/feeds/api/videos/{VID}/comments", h.comments)
    r.add_post(f"/feeds/api/videos/{VID}/comments", h.post_comment)
    r.add_post(f"/feeds/api/videos/{VID}/ratings", h.post_rating)
    r.add_post(f"/feeds/api/videos/{VID}/complaints", h.post_complaint)
    r.add_get(f"/feeds/api/videos/{VID}/captions", h.caption_feed)
    r.add_get(f"/captions/{VID}/{{key:[am]\\.[\\w-]+}}", h.caption_track)
    # users
    r.add_post("/feeds/api/users/default/favorites/batch", h.favorites_batch)
    r.add_post("/feeds/api/users/default/favorites", h.add_favorite)
    r.add_delete("/feeds/api/users/default/favorites/{entry}", h.delete_favorite)
    r.add_get("/feeds/api/users/default/playlists", h.playlists)
    r.add_post("/feeds/api/users/default/playlists", h.create_playlist)
    r.add_delete("/feeds/api/users/default/playlists/{pid}", h.delete_playlist)
    r.add_get("/feeds/api/users/default/subscriptions", h.subscriptions)
    r.add_post("/feeds/api/users/default/subscriptions", h.subscribe)
    r.add_delete("/feeds/api/users/default/subscriptions/{sid}", h.unsubscribe)
    r.add_get("/feeds/api/users/{user}/uploads", h.user_uploads)
    r.add_get("/feeds/api/users/{user}/newsubscriptionvideos", h.new_subscription_videos)
    r.add_get("/feeds/api/users/{user}/favorites", h.favorites)
    # playlists
    r.add_get("/feeds/api/playlists/{pid}", h.playlist)
    r.add_post("/feeds/api/playlists/{pid}", h.add_playlist_item)
    r.add_delete("/feeds/api/playlists/{pid}/{item}", h.delete_playlist_item)
    # sign in
    for prefix in ("/youtube/accounts", "/accounts"):
        r.add_post(f"{prefix}/ClientLogin", h.client_login)
        r.add_post(f"{prefix}/applelogin1", h.apple_login1)
        r.add_post(f"{prefix}/applelogin2", h.apple_login2)
    r.add_get("/link/{nonce}", h.link_page)
    r.add_post("/link/{nonce}/google", h.link_google)
    r.add_post("/link/{nonce}/local", h.link_local)
    # media and misc
    r.add_get("/complete/search", h.suggestions)
    r.add_get(f"/vi/{VID}/{{name:\\w+}}.jpg", h.thumbnail)
    r.add_get(f"/videoplayback/{VID}/{{fmt:\\d}}.mp4", h.videoplayback)
    r.add_get(f"/videoplayback/{VID}/{{fmt:8}}.m3u8", h.videoplayback)
    r.add_get(f"/hls/{VID}/{{variant:hd|sd}}/{{seg:seg\\d+}}.ts", h.hls_segment)
    r.add_get("/schemas/2007/categories.cat", h.categories)
