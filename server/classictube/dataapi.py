"""YouTube Data API v3: optional. With an API key it supplies the Featured
chart and fast metadata; with OAuth it runs the signed-in account features
for accounts linked to Google."""

from __future__ import annotations

import logging
import time
from typing import Any

import aiohttp

from .models import CATEGORY_IDS, Video
from .textparse import parse_iso8601_duration, parse_iso_datetime

log = logging.getLogger(__name__)

API = "https://www.googleapis.com/youtube/v3/"
OAUTH_DEVICE = "https://oauth2.googleapis.com/device/code"
OAUTH_TOKEN = "https://oauth2.googleapis.com/token"
# Google's sign-in for TVs and limited-input devices allows only the youtube and
# youtube.readonly scopes. youtube covers playlists, subscriptions and ratings but
# not posting comments (that needs youtube.force-ssl).
SCOPE = "https://www.googleapis.com/auth/youtube"


class DataAPIError(Exception):
    def __init__(self, status: int, reason: str, message: str = ""):
        super().__init__(f"HTTP {status} {reason}: {message}")
        self.status = status
        self.reason = reason


class DataAPI:
    def __init__(self, session: aiohttp.ClientSession, api_key: str | None = None):
        self.session = session
        self.api_key = api_key

    async def request(self, method: str, path: str, params: dict | None = None, *,
                      token: str | None = None, json_body: Any = None) -> dict:
        params = {k: v for k, v in (params or {}).items() if v is not None}
        headers = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        elif self.api_key:
            params["key"] = self.api_key
        else:
            raise DataAPIError(0, "noCredentials", "no API key or OAuth token configured")
        async with self.session.request(method, API + path, params=params, json=json_body, headers=headers,
                                        timeout=aiohttp.ClientTimeout(total=20)) as r:
            if r.status == 204:
                return {}
            data = await r.json(content_type=None)
            if r.status >= 400:
                err = (data or {}).get("error", {})
                reason = ((err.get("errors") or [{}])[0]).get("reason", "") or err.get("status", "")
                raise DataAPIError(r.status, reason, err.get("message", ""))
            return data

    # ----- public data --------------------------------------------------------

    async def videos(self, ids: list[str], token: str | None = None) -> list[Video]:
        out: list[Video] = []
        for i in range(0, len(ids), 50):
            chunk = ids[i:i + 50]
            data = await self.request("GET", "videos", {"part": "snippet,contentDetails,statistics,status",
                                                        "id": ",".join(chunk), "maxResults": 50}, token=token)
            out.extend(video_from_resource(item) for item in data.get("items", []))
        handles = await self.channel_handles(sorted({v.channel_id for v in out if v.channel_id}), token)
        for v in out:
            v.handle = handles.get(v.channel_id, "")
        return out

    async def channel_handles(self, channel_ids: list[str], token: str | None = None) -> dict[str, str]:
        handles = {}
        for i in range(0, len(channel_ids), 50):
            data = await self.request("GET", "channels", {"part": "snippet", "id": ",".join(channel_ids[i:i + 50]),
                                                          "maxResults": 50}, token=token)
            for item in data.get("items", []):
                custom = item.get("snippet", {}).get("customUrl", "")
                if custom.startswith("@"):
                    handles[item["id"]] = custom[1:]
        return handles

    async def most_popular(self, region: str, page_token: str | None = None) -> tuple[list[Video], str | None, int]:
        data = await self.request("GET", "videos", {"part": "snippet,contentDetails,statistics,status",
                                                    "chart": "mostPopular", "regionCode": region,
                                                    "maxResults": 50, "pageToken": page_token})
        videos = [video_from_resource(item) for item in data.get("items", [])]
        handles = await self.channel_handles(sorted({v.channel_id for v in videos if v.channel_id}))
        for v in videos:
            v.handle = handles.get(v.channel_id, "")
        return videos, data.get("nextPageToken"), (data.get("pageInfo") or {}).get("totalResults", len(videos))

    # ----- account features (OAuth) -------------------------------------------

    async def my_channel(self, token: str) -> dict | None:
        data = await self.request("GET", "channels", {"part": "snippet,contentDetails", "mine": "true"}, token=token)
        items = data.get("items") or []
        return items[0] if items else None

    async def my_playlists(self, token: str) -> list[dict]:
        return await self._all_pages("playlists", {"part": "snippet,contentDetails", "mine": "true"}, token)

    async def playlist_items(self, token: str | None, playlist_id: str) -> list[dict]:
        return await self._all_pages("playlistItems", {"part": "snippet,contentDetails", "playlistId": playlist_id},
                                     token, limit=500)

    async def create_playlist(self, token: str, title: str, description: str = "",
                              privacy: str = "public") -> dict:
        return await self.request("POST", "playlists", {"part": "snippet,status"}, token=token, json_body={
            "snippet": {"title": title, "description": description}, "status": {"privacyStatus": privacy}})

    async def delete_playlist(self, token: str, playlist_id: str) -> None:
        await self.request("DELETE", "playlists", {"id": playlist_id}, token=token)

    async def add_playlist_item(self, token: str, playlist_id: str, video_id: str) -> dict:
        return await self.request("POST", "playlistItems", {"part": "snippet"}, token=token, json_body={
            "snippet": {"playlistId": playlist_id, "resourceId": {"kind": "youtube#video", "videoId": video_id}}})

    async def delete_playlist_item(self, token: str, item_id: str) -> None:
        await self.request("DELETE", "playlistItems", {"id": item_id}, token=token)

    async def my_subscriptions(self, token: str) -> list[dict]:
        return await self._all_pages("subscriptions", {"part": "snippet", "mine": "true", "order": "alphabetical"},
                                     token)

    async def subscribe(self, token: str, channel_id: str) -> dict:
        return await self.request("POST", "subscriptions", {"part": "snippet"}, token=token, json_body={
            "snippet": {"resourceId": {"kind": "youtube#channel", "channelId": channel_id}}})

    async def unsubscribe(self, token: str, subscription_id: str) -> None:
        await self.request("DELETE", "subscriptions", {"id": subscription_id}, token=token)

    async def get_rating(self, token: str, video_id: str) -> str:
        """like, dislike or none."""
        data = await self.request("GET", "videos/getRating", {"id": video_id}, token=token)
        items = data.get("items") or [{}]
        return items[0].get("rating", "none")

    async def rate(self, token: str, video_id: str, rating: str) -> None:
        await self.request("POST", "videos/rate", {"id": video_id, "rating": rating}, token=token)

    async def _all_pages(self, path: str, params: dict, token: str | None, limit: int = 1000) -> list[dict]:
        items: list[dict] = []
        page = None
        while len(items) < limit:
            data = await self.request("GET", path, {**params, "maxResults": 50, "pageToken": page}, token=token)
            items.extend(data.get("items", []))
            page = data.get("nextPageToken")
            if not page:
                break
        return items


def video_from_resource(item: dict) -> Video:
    sn = item.get("snippet", {})
    stats = item.get("statistics", {})
    details = item.get("contentDetails", {})
    v = Video(video_id=item["id"] if isinstance(item.get("id"), str) else item["id"].get("videoId"),
              title=sn.get("title", ""), author=sn.get("channelTitle", ""), channel_id=sn.get("channelId", ""),
              description=sn.get("description", ""), keywords=list(sn.get("tags") or []),
              category=CATEGORY_IDS.get(str(sn.get("categoryId", "")), ""),
              published=parse_iso_datetime(sn.get("publishedAt")), enriched=True)
    v.duration = parse_iso8601_duration(details.get("duration"))
    v.views = int(stats["viewCount"]) if stats.get("viewCount") else None
    v.likes = int(stats["likeCount"]) if stats.get("likeCount") else None
    v.is_live = sn.get("liveBroadcastContent") in ("live", "upcoming")
    if item.get("status", {}).get("privacyStatus") == "private":
        v.unavailable_reason = "private"
    return v


class OAuthClient:
    """Google's OAuth 2.0 flow for TV and limited-input devices."""

    def __init__(self, session: aiohttp.ClientSession, client_id: str, client_secret: str):
        self.session = session
        self.client_id = client_id
        self.client_secret = client_secret

    async def start(self) -> dict:
        async with self.session.post(OAUTH_DEVICE, data={"client_id": self.client_id, "scope": SCOPE}) as r:
            data = await r.json(content_type=None)
            if r.status != 200:
                raise DataAPIError(r.status, data.get("error", ""), data.get("error_description", ""))
            return data

    async def poll(self, device_code: str) -> dict | None:
        """Token dict when the user has approved, None while pending."""
        async with self.session.post(OAUTH_TOKEN, data={
                "client_id": self.client_id, "client_secret": self.client_secret, "device_code": device_code,
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code"}) as r:
            data = await r.json(content_type=None)
            if r.status == 200:
                data["expires_at"] = time.time() + int(data.get("expires_in", 3600)) - 60
                return data
            if data.get("error") in ("authorization_pending", "slow_down"):
                return None
            raise DataAPIError(r.status, data.get("error", ""), data.get("error_description", ""))

    async def refresh(self, tokens: dict) -> dict:
        async with self.session.post(OAUTH_TOKEN, data={
                "client_id": self.client_id, "client_secret": self.client_secret,
                "refresh_token": tokens["refresh_token"], "grant_type": "refresh_token"}) as r:
            data = await r.json(content_type=None)
            if r.status != 200:
                raise DataAPIError(r.status, data.get("error", ""), data.get("error_description", ""))
            tokens = dict(tokens)
            tokens["access_token"] = data["access_token"]
            tokens["expires_at"] = time.time() + int(data.get("expires_in", 3600)) - 60
            return tokens
