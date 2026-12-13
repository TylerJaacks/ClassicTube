"""Data types shared by the server modules."""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field

# GData category terms, keyed by the labels modern YouTube uses.
CATEGORY_TERMS = {
    "Film & Animation": "Film",
    "Autos & Vehicles": "Autos",
    "Music": "Music",
    "Pets & Animals": "Animals",
    "Sports": "Sports",
    "Travel & Events": "Travel",
    "Gaming": "Games",
    "People & Blogs": "People",
    "Comedy": "Comedy",
    "Entertainment": "Entertainment",
    "News & Politics": "News",
    "Howto & Style": "Howto",
    "Education": "Education",
    "Science & Technology": "Tech",
    "Nonprofits & Activism": "Nonprofit",
    "Movies": "Movies",
    "Shows": "Shows",
    "Trailers": "Trailers",
}
# Data API v3 numeric category IDs.
CATEGORY_IDS = {
    "1": "Film & Animation", "2": "Autos & Vehicles", "10": "Music", "15": "Pets & Animals",
    "17": "Sports", "19": "Travel & Events", "20": "Gaming", "22": "People & Blogs",
    "23": "Comedy", "24": "Entertainment", "25": "News & Politics", "26": "Howto & Style",
    "27": "Education", "28": "Science & Technology", "29": "Nonprofits & Activism",
    "30": "Movies", "43": "Shows", "44": "Trailers",
}

_SAFE_NAME = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
CHANNEL_ID_RE = re.compile(r"^UC[0-9A-Za-z_-]{22}$")
VIDEO_ID_RE = re.compile(r"^[0-9A-Za-z_-]{11}$")


def uploader_name(handle: str | None, channel_id: str | None) -> str:
    """The name the old app shows as the author and puts, unescaped, into
    /feeds/api/users/<name>/uploads URLs. It has to be URL-safe ASCII, so use
    the channel handle when it is, otherwise the channel ID."""
    if handle:
        h = handle.lstrip("@")
        if _SAFE_NAME.match(h):
            return h
    return channel_id or "unknown"


@dataclass
class Video:
    video_id: str
    title: str = ""
    author: str = ""          # display name of the channel
    channel_id: str = ""
    handle: str = ""          # without the leading "@"
    duration: int | None = None
    views: int | None = None
    likes: int | None = None
    dislikes: int | None = None
    published: dt.datetime | None = None
    description: str = ""
    keywords: list[str] = field(default_factory=list)
    category: str = ""        # modern label, e.g. "Science & Technology"
    is_live: bool = False
    is_short: bool = False
    unavailable_reason: str | None = None
    enriched: bool = False

    @property
    def uploader(self) -> str:
        return uploader_name(self.handle, self.channel_id)

    @property
    def playable(self) -> bool:
        return not self.is_live and self.unavailable_reason is None

    def merge(self, other: "Video") -> None:
        """Fill fields from a more detailed copy of the same video."""
        for name in ("title", "author", "channel_id", "handle", "description", "category"):
            value = getattr(other, name)
            if value:
                setattr(self, name, value)
        for name in ("duration", "views", "likes", "dislikes", "published"):
            value = getattr(other, name)
            if value is not None:
                setattr(self, name, value)
        if other.keywords:
            self.keywords = list(other.keywords)
        self.is_live = self.is_live or other.is_live
        if other.unavailable_reason:
            self.unavailable_reason = other.unavailable_reason
        self.enriched = self.enriched or other.enriched


@dataclass
class Comment:
    comment_id: str
    author: str
    text: str
    published: dt.datetime | None = None
