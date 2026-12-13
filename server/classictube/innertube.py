"""A small client for YouTube's internal web API (youtubei/v1), used without
an API key. Only public, logged-out data is read."""

from __future__ import annotations

import base64
import logging
import re
from typing import Any, Iterator

import aiohttp

from .models import Comment, Video
from .textparse import (parse_count, parse_duration, parse_iso_datetime,
                        parse_relative_time, text_of)

log = logging.getLogger(__name__)

API = "https://www.youtube.com/youtubei/v1/"
CLIENT_NAME = "WEB"
CLIENT_VERSION = "2.20251201.01.00"
USER_AGENT = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

# Topic channels whose home pages work logged-out; used for the Featured feed.
MUSIC_CHANNEL = "UC-9-kyTW8ZkZNDHQJ6FgpwQ"
NEWS_CHANNEL = "UCYfdidRxbB8Qhf0Nx7ioOYw"
SPORTS_CHANNEL = "UCEgdi0XIXXZ-qJOFPf4JSKw"

_VIDEO_RENDERERS = ("videoRenderer", "gridVideoRenderer", "compactVideoRenderer",
                    "playlistVideoRenderer", "lockupViewModel")
_CONTINUATIONS = ("continuationItemRenderer", "continuationItemViewModel")
_SKIP_RENDERERS = ("shortsLockupViewModel", "reelItemRenderer", "reelShelfRenderer",
                   "commentThreadRenderer", "adSlotRenderer", "promotedSparklesWebRenderer")


def search_params(sort: int | None = None, upload_date: int | None = None,
                  videos_only: bool = True) -> str | None:
    """Build the `params` value of a search request (the "sp" URL parameter).

    sort: 1 rating, 2 upload date, 3 view count.
    upload_date: 1 last hour, 2 today, 3 this week, 4 this month, 5 this year.
    """
    filters = b""
    if upload_date:
        filters += bytes([0x08, upload_date])
    if videos_only:
        filters += bytes([0x10, 0x01])
    out = b""
    if sort:
        out += bytes([0x08, sort])
    if filters:
        out += bytes([0x12, len(filters)]) + filters
    return base64.b64encode(out).decode() if out else None


class InnerTubeError(Exception):
    pass


class InnerTube:
    def __init__(self, session: aiohttp.ClientSession, hl: str = "en"):
        self.session = session
        self.hl = hl

    async def call(self, endpoint: str, body: dict, gl: str = "US") -> dict:
        payload = dict(body)
        payload["context"] = {"client": {"clientName": CLIENT_NAME, "clientVersion": CLIENT_VERSION,
                                         "hl": self.hl, "gl": gl or "US"}}
        headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT,
                   "X-YouTube-Client-Name": "1", "X-YouTube-Client-Version": CLIENT_VERSION,
                   "Origin": "https://www.youtube.com"}
        async with self.session.post(f"{API}{endpoint}?prettyPrint=false", json=payload,
                                     headers=headers, timeout=aiohttp.ClientTimeout(total=20)) as r:
            if r.status != 200:
                text = await r.text()
                raise InnerTubeError(f"{endpoint}: HTTP {r.status}: {text[:200]}")
            return await r.json(content_type=None)

    # ----- requests -------------------------------------------------------

    async def search(self, query: str, params: str | None = None, continuation: str | None = None,
                     gl: str = "US") -> tuple[list[Video], str | None, int | None]:
        body: dict[str, Any] = {"continuation": continuation} if continuation else {"query": query}
        if params and not continuation:
            body["params"] = params
        data = await self.call("search", body, gl)
        videos, token = collect_videos(data)
        estimated = data.get("estimatedResults")
        return videos, token, int(estimated) if estimated else None

    async def browse(self, browse_id: str | None = None, params: str | None = None,
                     continuation: str | None = None, gl: str = "US") -> dict:
        body: dict[str, Any] = {"continuation": continuation} if continuation else {"browseId": browse_id}
        if params and not continuation:
            body["params"] = params
        return await self.call("browse", body, gl)

    async def browse_videos(self, browse_id: str | None = None, params: str | None = None,
                            continuation: str | None = None, gl: str = "US") -> tuple[list[Video], str | None]:
        return collect_videos(await self.browse(browse_id, params, continuation, gl))

    async def next(self, video_id: str | None = None, continuation: str | None = None,
                   gl: str = "US") -> dict:
        body = {"continuation": continuation} if continuation else {"videoId": video_id}
        return await self.call("next", body, gl)

    async def player(self, video_id: str, gl: str = "US") -> dict:
        return await self.call("player", {"videoId": video_id, "contentCheckOk": True,
                                          "racyCheckOk": True}, gl)

    async def resolve_channel(self, name: str) -> str | None:
        """Turn a handle, legacy username or custom URL name into a channel ID."""
        candidates = [f"https://www.youtube.com/@{name.lstrip('@')}",
                      f"https://www.youtube.com/user/{name}",
                      f"https://www.youtube.com/c/{name}"]
        for url in candidates:
            try:
                data = await self.call("navigation/resolve_url", {"url": url})
            except InnerTubeError:
                continue
            browse_id = data.get("endpoint", {}).get("browseEndpoint", {}).get("browseId")
            if browse_id and browse_id.startswith("UC"):
                return browse_id
        return None

    # ----- higher level ------------------------------------------------------

    async def related(self, video_id: str, continuation: str | None = None,
                      gl: str = "US") -> tuple[list[Video], str | None]:
        data = await self.next(video_id, continuation, gl)
        if continuation:
            return collect_videos(data)
        secondary = (data.get("contents", {}).get("twoColumnWatchNextResults", {})
                     .get("secondaryResults", {}))
        return collect_videos(secondary)

    async def video_from_player(self, video_id: str, gl: str = "US") -> Video | None:
        data = await self.player(video_id, gl)
        return video_from_player_response(video_id, data)

    async def video_from_next(self, video_id: str, gl: str = "US") -> Video | None:
        return video_from_next_response(video_id, await self.next(video_id, None, gl))

    async def comments(self, video_id: str | None = None, continuation: str | None = None,
                       gl: str = "US") -> tuple[list[Comment], str | None, int | None]:
        """Top-level comments. The first call (by video ID) also returns the
        approximate total."""
        total = None
        if continuation is None:
            watch = await self.next(video_id, None, gl)
            total = _comment_count(watch)
            continuation = _comment_section_token(watch)
            if continuation is None:
                return [], None, 0
        data = await self.next(None, continuation, gl)
        comments, token = collect_comments(data)
        return comments, token, total


# ----- response parsing -------------------------------------------------------

def _walk(node: Any, skip: tuple[str, ...] = ()) -> Iterator[tuple[str, Any]]:
    """Yield (key, value) for every dict entry, depth first, in document order,
    not descending into renderers we have handled or want to skip."""
    if isinstance(node, dict):
        for key, value in node.items():
            yield key, value
            if key in _VIDEO_RENDERERS or key in skip or key in _CONTINUATIONS:
                continue
            yield from _walk(value, skip)
    elif isinstance(node, list):
        for value in node:
            yield from _walk(value, skip)


def _find(node: Any, name: str) -> Any:
    """First value stored under `name` anywhere in `node`."""
    if isinstance(node, dict):
        if name in node:
            return node[name]
        for value in node.values():
            found = _find(value, name)
            if found is not None:
                return found
    elif isinstance(node, list):
        for value in node:
            found = _find(value, name)
            if found is not None:
                return found
    return None


def _find_all(node: Any, name: str, out: list | None = None) -> list:
    out = [] if out is None else out
    if isinstance(node, dict):
        for key, value in node.items():
            if key == name:
                out.append(value)
            _find_all(value, name, out)
    elif isinstance(node, list):
        for value in node:
            _find_all(value, name, out)
    return out


def _continuation_token(node: Any) -> str | None:
    """The token of the first continuationCommand that carries one (newer
    responses wrap it: continuationCommand.innertubeCommand.continuationCommand)."""
    if isinstance(node, dict):
        command = node.get("continuationCommand")
        if isinstance(command, dict) and command.get("token"):
            return command["token"]
        for value in node.values():
            token = _continuation_token(value)
            if token:
                return token
    elif isinstance(node, list):
        for value in node:
            token = _continuation_token(value)
            if token:
                return token
    return None


def collect_videos(data: Any) -> tuple[list[Video], str | None]:
    videos: list[Video] = []
    seen: set[str] = set()
    token = None
    for key, value in _walk(data, _SKIP_RENDERERS):
        if key in _CONTINUATIONS:
            token = _continuation_token(value) or token
            continue
        if key not in _VIDEO_RENDERERS:
            continue
        video = parse_lockup(value) if key == "lockupViewModel" else parse_video_renderer(value)
        if video and video.video_id not in seen:
            seen.add(video.video_id)
            videos.append(video)
    return videos, token


def _channel_from_runs(node: dict | None) -> tuple[str, str, str]:
    """(display name, channel id, handle) from a byline text object."""
    if not node:
        return "", "", ""
    name = text_of(node)
    endpoint = _find(node, "browseEndpoint") or {}
    browse_id = endpoint.get("browseId", "")
    base = endpoint.get("canonicalBaseUrl", "") or ""
    handle = base[2:] if base.startswith("/@") else ""
    return name, browse_id if browse_id.startswith("UC") else "", handle


def parse_video_renderer(r: dict) -> Video | None:
    video_id = r.get("videoId")
    if not video_id:
        return None
    if r.get("isPlayable") is False:
        return None
    v = Video(video_id=video_id, title=text_of(r.get("title")))
    byline = r.get("ownerText") or r.get("shortBylineText") or r.get("longBylineText")
    v.author, v.channel_id, v.handle = _channel_from_runs(byline)
    length = text_of(r.get("lengthText"))
    if not length:
        for overlay in r.get("thumbnailOverlays", []):
            status = overlay.get("thumbnailOverlayTimeStatusRenderer")
            if status:
                length = text_of(status.get("text"))
                if status.get("style") == "LIVE":
                    v.is_live = True
    v.duration = parse_duration(length)
    if r.get("lengthSeconds"):
        v.duration = int(r["lengthSeconds"])
    views_text = text_of(r.get("viewCountText"))
    published_text = text_of(r.get("publishedTimeText"))
    if r.get("videoInfo"):  # playlistVideoRenderer: "1.2M views • 3 years ago"
        for part in text_of(r["videoInfo"]).split("•"):
            if "view" in part:
                views_text = part
            elif "ago" in part:
                published_text = part
    if "watching" in views_text or r.get("upcomingEventData"):
        v.is_live = True
    for badge in r.get("badges", []):
        label = (badge.get("metadataBadgeRenderer") or {}).get("style", "")
        if "LIVE" in label:
            v.is_live = True
    if re.match(r"S\d+ E\d+", views_text) or "Buy or rent" in views_text:
        v.unavailable_reason = "paid"  # YouTube Primetime episodes and rentals
    else:
        v.views = parse_count(views_text)
    v.published = parse_relative_time(published_text)
    snippets = r.get("detailedMetadataSnippets") or []
    if snippets:
        v.description = text_of(snippets[0].get("snippetText"))
    elif r.get("descriptionSnippet"):
        v.description = text_of(r["descriptionSnippet"])
    if v.duration is None and not v.is_live:
        # No length and not marked live: most likely a live stream or premiere.
        v.is_live = True
    return v


def parse_lockup(r: dict) -> Video | None:
    if r.get("contentType") not in (None, "LOCKUP_CONTENT_TYPE_VIDEO"):
        return None
    video_id = r.get("contentId")
    if not video_id or len(video_id) != 11:
        return None
    meta = (r.get("metadata") or {}).get("lockupMetadataViewModel") or {}
    v = Video(video_id=video_id, title=text_of(meta.get("title")))
    for badge in _find_all(r.get("contentImage"), "thumbnailBadgeViewModel"):
        text = badge.get("text", "")
        seconds = parse_duration(text)
        if seconds is not None:
            v.duration = seconds
        elif text.upper() in ("LIVE", "UPCOMING", "PREMIERE"):
            v.is_live = True
    endpoint = _find(meta.get("image"), "browseEndpoint") or _find(meta.get("metadata"), "browseEndpoint")
    if endpoint:
        bid = endpoint.get("browseId", "")
        if bid.startswith("UC"):
            v.channel_id = bid
        base = endpoint.get("canonicalBaseUrl") or ""
        if base.startswith("/@"):
            v.handle = base[2:]
    rows = ((meta.get("metadata") or {}).get("contentMetadataViewModel") or {}).get("metadataRows") or []
    for row_index, row in enumerate(rows):
        for part in row.get("metadataParts") or []:
            text = text_of(part.get("text"))
            low = text.lower()
            if not text:
                continue
            if "watching" in low:
                v.is_live = True
            elif "view" in low:
                v.views = parse_count(text)
            elif "ago" in low:
                v.published = parse_relative_time(text)
            elif row_index == 0 and not v.author:
                v.author = text
    if v.duration is None:
        v.is_live = True
    return v


def video_from_player_response(video_id: str, data: dict) -> Video | None:
    details = data.get("videoDetails")
    status = (data.get("playabilityStatus") or {}).get("status")
    if not details:
        if status in ("ERROR", "UNPLAYABLE"):
            reason = (data.get("playabilityStatus") or {}).get("reason") or "unavailable"
            return Video(video_id=video_id, unavailable_reason=reason, enriched=True)
        return None
    micro = (data.get("microformat") or {}).get("playerMicroformatRenderer") or {}
    v = Video(video_id=video_id, title=details.get("title", ""), author=details.get("author", ""),
              channel_id=details.get("channelId", ""), enriched=True)
    v.duration = int(details["lengthSeconds"]) if details.get("lengthSeconds") else None
    v.views = int(details["viewCount"]) if details.get("viewCount") else None
    v.description = details.get("shortDescription", "")
    v.keywords = list(details.get("keywords") or [])
    v.is_live = bool(details.get("isLive") or details.get("isUpcoming"))
    profile = micro.get("ownerProfileUrl") or ""
    m = re.search(r"/@([^/?#]+)", profile)
    if m:
        v.handle = m.group(1)
    v.category = micro.get("category", "")
    v.published = parse_iso_datetime(micro.get("publishDate") or micro.get("uploadDate"))
    if micro.get("likeCount"):
        v.likes = int(micro["likeCount"])
    if details.get("isPrivate"):
        v.unavailable_reason = "private"
    return v


def video_from_next_response(video_id: str, data: dict) -> Video | None:
    primary = _find(data, "videoPrimaryInfoRenderer")
    if not primary:
        return None
    secondary = _find(data, "videoSecondaryInfoRenderer") or {}
    v = Video(video_id=video_id, title=text_of(primary.get("title")), enriched=True)
    view = _find(primary.get("viewCount"), "originalViewCount")
    v.views = int(view) if view else parse_count(text_of(_find(primary.get("viewCount"), "viewCount")))
    date_text = text_of(primary.get("dateText"))
    for fmt in ("%b %d, %Y", "%d %b %Y"):
        try:
            import datetime as dt
            v.published = dt.datetime.strptime(date_text.split("Premiered ")[-1].split("Streamed live on ")[-1],
                                               fmt).replace(tzinfo=dt.timezone.utc)
            break
        except ValueError:
            continue
    owner = (secondary.get("owner") or {}).get("videoOwnerRenderer") or {}
    v.author, v.channel_id, v.handle = _channel_from_runs(owner.get("title"))
    if not v.handle:
        base = (_find(owner, "browseEndpoint") or {}).get("canonicalBaseUrl", "")
        if base.startswith("/@"):
            v.handle = base[2:]
    v.description = text_of(secondary.get("attributedDescription"))
    like = _find(primary, "likeButtonViewModel")
    if like:
        title = _find(like, "title")
        v.likes = parse_count(title) if isinstance(title, str) else None
    return v


def _comment_section_token(watch: dict) -> str | None:
    for section in _find_all(watch, "itemSectionRenderer"):
        if section.get("sectionIdentifier") == "comment-item-section":
            command = _find(section, "continuationCommand")
            if command:
                return command.get("token")
    return None


def _comment_count(watch: dict) -> int | None:
    for panel in _find_all(watch, "engagementPanelSectionListRenderer"):
        if panel.get("panelIdentifier") == "engagement-panel-comments-section":
            header = (panel.get("header") or {}).get("engagementPanelTitleHeaderRenderer") or {}
            return parse_count(text_of(header.get("contextualInfo")))
    return None


def collect_comments(data: dict) -> tuple[list[Comment], str | None]:
    payloads = {}
    ordered = []
    for mutation in _find_all(data.get("frameworkUpdates"), "mutations"):
        for m in mutation:
            payload = (m.get("payload") or {}).get("commentEntityPayload")
            if payload:
                payloads[m.get("entityKey") or payload.get("key")] = payload
                ordered.append(payload)
    threads = []
    token = None
    endpoints = data.get("onResponseReceivedEndpoints") or []
    for endpoint in endpoints:
        action = endpoint.get("reloadContinuationItemsCommand") or endpoint.get("appendContinuationItemsAction") or {}
        for item in action.get("continuationItems") or []:
            if "commentThreadRenderer" in item:
                threads.append(item["commentThreadRenderer"])
            elif any(k in item for k in _CONTINUATIONS):
                token = _continuation_token(item)
    selected = []
    for thread in threads:
        key = _find(thread.get("commentViewModel"), "commentKey")
        if key and key in payloads:
            selected.append(payloads[key])
    if not selected:
        selected = [p for p in ordered if (p.get("properties") or {}).get("replyLevel", 0) == 0]
    comments = []
    for p in selected:
        props = p.get("properties") or {}
        author = p.get("author") or {}
        comments.append(Comment(
            comment_id=props.get("commentId", ""),
            author=(author.get("displayName") or "").lstrip("@") or "YouTube user",
            text=text_of(props.get("content")),
            published=parse_relative_time(props.get("publishedTime"))))
    return comments, token
