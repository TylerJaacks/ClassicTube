"""Sign-in and per-account data.

The app signs in with the long-gone ClientLogin API (e-mail + password). Two
kinds of account stand behind that:

* local: kept on this server. The first sign-in with a new name creates it;
  favorites, playlists, subscriptions, ratings and comments live in
  accounts.json.
* google: a local account linked to a real YouTube account through Google's
  OAuth device flow. Account features then go to the YouTube Data API.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

from .dataapi import DataAPI, DataAPIError, OAuthClient
from .models import CHANNEL_ID_RE, Comment, uploader_name
from .textparse import utcnow

log = logging.getLogger(__name__)

TOKEN_LIFETIME = 30 * 86400
LINK_LIFETIME = 30 * 60
PBKDF2_ROUNDS = 200_000


class AlreadyExists(Exception):
    pass


class NotFound(Exception):
    pass


# A playlist with one of these titles (any case) is the account's Favorites.
FAVORITES_TITLES = {"favorites", "favourites", "favorite videos", "favourite videos"}
LIKED_PLAYLIST = "LL"         # every channel's own Liked videos
LIKED_ENTRY = "like-"         # favorite entry IDs that stand for a like, then the video ID
# How long a linked account's lists from YouTube are kept before asking again.
LIST_CACHE_SECONDS = {"favorites": 120, "subscriptions": 300}


class AuthError(Exception):
    def __init__(self, code: str, url: str = ""):
        super().__init__(code)
        self.code = code
        self.url = url


def _hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PBKDF2_ROUNDS)
    return f"pbkdf2${PBKDF2_ROUNDS}${salt.hex()}${digest.hex()}"


def _check_password(password: str, stored: str) -> bool:
    try:
        _, rounds, salt, digest = stored.split("$")
        test = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(rounds))
        return hmac.compare_digest(test.hex(), digest)
    except (ValueError, TypeError):
        return False


def _new_id(prefix: str) -> str:
    return prefix + secrets.token_urlsafe(12).replace("-", "a").replace("_", "b")


@dataclass
class User:
    key: str
    record: dict

    @property
    def name(self) -> str:
        return self.record["name"]

    @property
    def google(self) -> dict | None:
        return self.record.get("google")


class Store:
    """accounts.json, rewritten atomically after every change."""

    def __init__(self, path: Path):
        self.path = path
        if path.exists():
            self.data = json.loads(path.read_text())
        else:
            self.data = {}
        for key in ("users", "tokens", "comments", "links"):
            self.data.setdefault(key, {})

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1, sort_keys=True))
        os.chmod(tmp, 0o600)
        tmp.replace(self.path)

    def user(self, name: str) -> User | None:
        key = name.strip().lower()
        record = self.data["users"].get(key)
        return User(key, record) if record else None

    def create_user(self, name: str, password: str, google: dict | None = None) -> User:
        key = name.strip().lower()
        record = {"name": name.strip(), "password": _hash_password(password), "created": time.time(),
                  "favorites": [], "playlists": [], "subscriptions": [], "ratings": {}}
        if google:
            record["google"] = google
        self.data["users"][key] = record
        self.save()
        return User(key, record)

    def issue_token(self, user: User) -> str:
        now = time.time()
        self.data["tokens"] = {t: v for t, v in self.data["tokens"].items() if v["expires"] > now}
        token = secrets.token_urlsafe(32)
        self.data["tokens"][token] = {"user": user.key, "expires": now + TOKEN_LIFETIME}
        self.save()
        return token

    def user_for_token(self, token: str) -> User | None:
        entry = self.data["tokens"].get(token)
        if not entry or entry["expires"] < time.time():
            return None
        record = self.data["users"].get(entry["user"])
        return User(entry["user"], record) if record else None


class Accounts:
    def __init__(self, store: Store, data_api: DataAPI, oauth: OAuthClient | None,
                 resolve_channel: Callable[[str], Awaitable[str | None]], open_registration: bool = True):
        self.store = store
        self.api = data_api
        self.oauth = oauth
        self.resolve_channel = resolve_channel
        self.open_registration = open_registration
        self._locks: dict[str, asyncio.Lock] = {}
        self._lists: dict[tuple[str, str], tuple[float, Any]] = {}     # (user, kind) -> (expires, list)
        self._list_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._list_versions: dict[tuple[str, str], int] = {}

    # ----- sign in -------------------------------------------------------------

    async def client_login(self, email: str, password: str, base: str) -> tuple[str, str]:
        """Returns (auth token, YouTube user name) or raises AuthError."""
        email = (email or "").strip()
        if not email or not password:
            raise AuthError("BadAuthentication")
        user = self.store.user(email)
        if user:
            if not _check_password(password, user.record["password"]):
                raise AuthError("BadAuthentication")
            if user.google and not user.google.get("channel_id") and self.oauth:
                # Linked to a Google account with no YouTube channel (the channel is
                # often a separate brand account): send them to link the channel.
                raise AuthError("CaptchaRequired", self._new_link(email, password, base, relink=True))
            return self.store.issue_token(user), self.display_name(user)
        if self.oauth:
            # Unknown name: send the person to the link page, where they pick
            # a Google or a local account. The app opens it in Safari.
            raise AuthError("CaptchaRequired", self._new_link(email, password, base))
        if not self.open_registration:
            raise AuthError("BadAuthentication")
        user = self.store.create_user(email, password)
        log.info("created local account %s", user.name)
        return self.store.issue_token(user), self.display_name(user)

    def _new_link(self, name: str, password: str, base: str, **extra) -> str:
        nonce = secrets.token_urlsafe(16)
        now = time.time()
        self.store.data["links"] = {k: v for k, v in self.store.data["links"].items()
                                    if v["created"] > now - LINK_LIFETIME}
        self.store.data["links"][nonce] = {"name": name, "password": _hash_password(password),
                                           "created": now, **extra}
        self.store.save()
        return f"{base}/link/{nonce}"

    def display_name(self, user: User) -> str:
        google = user.google or {}
        return google.get("handle") or _safe_local_name(user.name)

    def user_for_header(self, header: str | None) -> User | None:
        if not header:
            return None
        value = header.strip()
        for prefix in ("GoogleLogin auth=", "Bearer "):
            if value.startswith(prefix):
                value = value[len(prefix):]
        return self.store.user_for_token(value.strip())

    # ----- link page -------------------------------------------------------------

    def link(self, nonce: str) -> dict | None:
        link = self.store.data["links"].get(nonce)
        if not link or link["created"] < time.time() - LINK_LIFETIME:
            return None
        return link

    def finish_local(self, nonce: str) -> User:
        link = self.link(nonce)
        if not link:
            raise NotFound(nonce)
        user = self.store.user(link["name"])
        if not user:
            user = self.store.create_user(link["name"], "!")
            user.record["password"] = link["password"]
        link["done"] = "local"
        self.store.save()
        return user

    async def start_google(self, nonce: str) -> dict:
        link = self.link(nonce)
        if not link or not self.oauth:
            raise NotFound(nonce)
        link.pop("error", None)
        if not link.get("device") or link["device"]["expires_at"] < time.time():
            device = await self.oauth.start()
            device["expires_at"] = time.time() + int(device.get("expires_in", 1800))
            device["next_poll"] = 0
            link["device"] = device
            self.store.save()
        return link["device"]

    async def poll_google(self, nonce: str) -> bool:
        link = self.link(nonce)
        if not link or not self.oauth or not link.get("device"):
            return False
        if link.get("done"):
            return True
        device = link["device"]
        if time.time() < device.get("next_poll", 0):
            return False
        device["next_poll"] = time.time() + int(device.get("interval", 5))
        tokens = await self.oauth.poll(device["device_code"])
        if not tokens:
            self.store.save()
            return False
        channel = await self.api.my_channel(tokens["access_token"])
        if not channel:
            # The chosen Google account has no channel of its own; favorites,
            # playlists and My Videos need one. Ask them to pick the channel.
            link.pop("device", None)
            link["error"] = "no_channel"
            self.store.save()
            log.info("Google account chosen for %s has no YouTube channel", link["name"])
            return False
        custom = channel.get("snippet", {}).get("customUrl", "")
        google = {"tokens": tokens, "channel_id": channel["id"],
                  "title": channel.get("snippet", {}).get("title", ""),
                  "handle": uploader_name(custom, channel["id"]),
                  "uploads": channel.get("contentDetails", {}).get("relatedPlaylists", {}).get("uploads")}
        user = self.store.user(link["name"])
        if user:
            user.record["google"] = google
        else:
            user = self.store.create_user(link["name"], "!", google)
            user.record["password"] = link["password"]
        link["done"] = "google"
        link.pop("device", None)
        self.store.save()
        log.info("linked %s to YouTube channel %s", user.name, google.get("channel_id"))
        return True

    async def _token(self, user: User) -> str:
        google = user.google
        tokens = google["tokens"]
        if tokens.get("expires_at", 0) < time.time():
            lock = self._locks.setdefault(user.key, asyncio.Lock())
            async with lock:
                tokens = google["tokens"]
                if tokens.get("expires_at", 0) < time.time():
                    google["tokens"] = tokens = await self.oauth.refresh(tokens)
                    self.store.save()
        return tokens["access_token"]

    # ----- favorites -------------------------------------------------------------

    # A linked Google account's Favorites are its YouTube "Liked videos" (Google
    # retired the old Favorites list), unless the channel has a playlist called
    # Favorites, as accounts from the Favorites era often do: then that one.

    async def _google_favorites_playlist(self, user: User) -> str | None:
        google = user.google
        if google.get("favorites_playlist"):
            return google["favorites_playlist"]
        for p in await self.api.my_playlists(await self._token(user)):
            if p.get("snippet", {}).get("title", "").strip().casefold() in FAVORITES_TITLES:
                google["favorites_playlist"] = p["id"]
                self.store.save()
                return p["id"]
        return None

    async def _remembered(self, user: User, kind: str, load: Callable[[], Awaitable[Any]]) -> Any:
        """A linked account's list from YouTube, kept for a little while: the app
        reloads lists often, and each load costs seconds and API quota. Loads that
        arrive together share one fetch."""
        key = (user.key, kind)
        cached = self._lists.get(key)
        if cached and cached[0] > time.time():
            return cached[1]
        async with self._list_locks.setdefault(key, asyncio.Lock()):
            cached = self._lists.get(key)
            if cached and cached[0] > time.time():
                return cached[1]
            version = self._list_versions.get(key, 0)
            value = await load()
            if self._list_versions.get(key, 0) == version:  # not changed meanwhile
                self._lists[key] = (time.time() + LIST_CACHE_SECONDS[kind], value)
            return value

    def _forget(self, user: User, kind: str) -> None:
        key = (user.key, kind)
        self._lists.pop(key, None)
        self._list_versions[key] = self._list_versions.get(key, 0) + 1

    async def favorites(self, user: User) -> list[tuple[str, str]]:
        if not user.google:
            return [(f["id"], f["video"]) for f in user.record["favorites"]]
        return await self._remembered(user, "favorites", lambda: self._load_favorites(user))

    async def _load_favorites(self, user: User) -> list[tuple[str, str]]:
        token = await self._token(user)
        pid = await self._google_favorites_playlist(user)
        favs = None
        if pid:
            try:
                favs = [(i["id"], i["contentDetails"]["videoId"]) for i in await self.api.playlist_items(token, pid)]
            except DataAPIError as exc:
                if exc.status != 404:
                    raise
                # The playlist was deleted on YouTube: fall back to Liked videos.
                user.google.pop("favorites_playlist", None)
                self.store.save()
        if favs is None:
            favs = [(LIKED_ENTRY + i["contentDetails"]["videoId"], i["contentDetails"]["videoId"])
                    for i in await self.api.playlist_items(token, LIKED_PLAYLIST)]
        return favs

    async def add_favorite(self, user: User, video_id: str) -> str:
        if user.google:
            token = await self._token(user)
            pid = await self._google_favorites_playlist(user)
            self._forget(user, "favorites")
            if pid:
                for i in await self.api.playlist_items(token, pid):
                    if i["contentDetails"]["videoId"] == video_id:
                        raise AlreadyExists("Favorite already exists.")
                return (await self.api.add_playlist_item(token, pid, video_id))["id"]
            if await self.api.get_rating(token, video_id) == "like":
                raise AlreadyExists("Favorite already exists.")
            await self.api.rate(token, video_id, "like")
            return LIKED_ENTRY + video_id
        if any(f["video"] == video_id for f in user.record["favorites"]):
            raise AlreadyExists("Favorite already exists.")
        entry_id = _new_id("F")
        user.record["favorites"].insert(0, {"id": entry_id, "video": video_id, "added": time.time()})
        self.store.save()
        return entry_id

    async def remove_favorite(self, user: User, entry_id: str) -> None:
        if user.google:
            self._forget(user, "favorites")
            token = await self._token(user)
            if entry_id.startswith(LIKED_ENTRY):
                await self.api.rate(token, entry_id[len(LIKED_ENTRY):], "none")
            else:
                await self.api.delete_playlist_item(token, entry_id)
            return
        before = len(user.record["favorites"])
        user.record["favorites"] = [f for f in user.record["favorites"] if f["id"] != entry_id]
        if len(user.record["favorites"]) == before:
            raise NotFound(entry_id)
        self.store.save()

    # ----- playlists ---------------------------------------------------------------

    async def playlists(self, user: User) -> list[dict]:
        if user.google:
            fav = user.google.get("favorites_playlist")
            return [{"id": p["id"], "title": p["snippet"]["title"], "summary": p["snippet"].get("description", ""),
                     "count": p.get("contentDetails", {}).get("itemCount", 0)}
                    for p in await self.api.my_playlists(await self._token(user)) if p["id"] != fav]
        return [{"id": p["id"], "title": p["title"], "summary": p.get("summary", ""), "count": len(p["items"])}
                for p in user.record["playlists"]]

    async def create_playlist(self, user: User, title: str, summary: str) -> dict:
        if user.google:
            p = await self.api.create_playlist(await self._token(user), title, summary)
            return {"id": p["id"], "title": title, "summary": summary, "count": 0}
        p = {"id": _new_id("CT"), "title": title, "summary": summary, "items": [], "created": time.time()}
        user.record["playlists"].insert(0, p)
        self.store.save()
        return {"id": p["id"], "title": title, "summary": summary, "count": 0}

    async def delete_playlist(self, user: User, playlist_id: str) -> None:
        if user.google:
            await self.api.delete_playlist(await self._token(user), playlist_id)
            return
        before = len(user.record["playlists"])
        user.record["playlists"] = [p for p in user.record["playlists"] if p["id"] != playlist_id]
        if len(user.record["playlists"]) == before:
            raise NotFound(playlist_id)
        self.store.save()

    def local_playlist(self, playlist_id: str) -> tuple[User, dict] | None:
        """Find a local playlist by ID, whoever owns it (playlist feeds are
        fetched by URL, like public YouTube playlists were)."""
        for key, record in self.store.data["users"].items():
            for p in record["playlists"]:
                if p["id"] == playlist_id:
                    return User(key, record), p
        return None

    async def playlist_items(self, user: User | None, playlist_id: str) -> tuple[str, list[tuple[str, str]]] | None:
        """(title, [(item id, video id)]) for a playlist this server knows, or
        None to let the caller read a public YouTube playlist instead."""
        found = self.local_playlist(playlist_id)
        if found:
            return found[1]["title"], [(i["id"], i["video"]) for i in found[1]["items"]]
        if user and user.google:
            token = await self._token(user)
            try:
                items = await self.api.playlist_items(token, playlist_id)
            except DataAPIError as exc:
                if exc.status in (403, 404):
                    return None
                raise
            return "", [(i["id"], i["contentDetails"]["videoId"]) for i in items
                        if i.get("contentDetails", {}).get("videoId")]
        return None

    async def add_playlist_item(self, user: User, playlist_id: str, video_id: str) -> str:
        if user.google:
            return (await self.api.add_playlist_item(await self._token(user), playlist_id, video_id))["id"]
        found = self.local_playlist(playlist_id)
        if not found or found[0].key != user.key:
            raise NotFound(playlist_id)
        item_id = _new_id("I")
        found[1]["items"].append({"id": item_id, "video": video_id, "added": time.time()})
        self.store.save()
        return item_id

    async def remove_playlist_item(self, user: User, playlist_id: str, item_id: str) -> None:
        if user.google:
            await self.api.delete_playlist_item(await self._token(user), item_id)
            return
        found = self.local_playlist(playlist_id)
        if not found or found[0].key != user.key:
            raise NotFound(playlist_id)
        before = len(found[1]["items"])
        found[1]["items"] = [i for i in found[1]["items"] if i["id"] != item_id]
        if len(found[1]["items"]) == before:
            raise NotFound(item_id)
        self.store.save()

    # ----- subscriptions --------------------------------------------------------------

    async def subscriptions(self, user: User) -> list[dict]:
        if user.google:
            return await self._remembered(user, "subscriptions", lambda: self._load_subscriptions(user))
        return list(user.record["subscriptions"])

    async def _load_subscriptions(self, user: User) -> list[dict]:
        token = await self._token(user)
        subs = await self.api.my_subscriptions(token)
        ids = [s["snippet"]["resourceId"]["channelId"] for s in subs]
        handles = await self.api.channel_handles(ids, token)
        return [{"id": s["id"], "kind": "channel",
                 "name": uploader_name(handles.get(cid), cid), "display": s["snippet"].get("title", cid),
                 "channel_id": cid} for s, cid in zip(subs, ids)]

    async def subscribe(self, user: User, name: str) -> dict:
        name = name.strip()
        channel_id = name if CHANNEL_ID_RE.match(name) else await self.resolve_channel(name)
        if not channel_id:
            raise NotFound(name)
        if user.google:
            self._forget(user, "subscriptions")
            try:
                s = await self.api.subscribe(await self._token(user), channel_id)
            except DataAPIError as exc:
                if exc.reason == "subscriptionDuplicate":
                    raise AlreadyExists("Subscription already exists.") from exc
                raise
            return {"id": s["id"], "kind": "channel", "name": name,
                    "display": s.get("snippet", {}).get("title", name), "channel_id": channel_id}
        if any(s.get("channel_id") == channel_id for s in user.record["subscriptions"]):
            raise AlreadyExists("Subscription already exists.")
        sub = {"id": _new_id("S"), "kind": "channel", "name": name, "display": name, "channel_id": channel_id}
        user.record["subscriptions"].append(sub)
        user.record["subscriptions"].sort(key=lambda s: s["name"].lower())
        self.store.save()
        return sub

    async def unsubscribe(self, user: User, sub_id: str) -> None:
        if user.google:
            self._forget(user, "subscriptions")
            await self.api.unsubscribe(await self._token(user), sub_id)
            return
        before = len(user.record["subscriptions"])
        user.record["subscriptions"] = [s for s in user.record["subscriptions"] if s["id"] != sub_id]
        if len(user.record["subscriptions"]) == before:
            raise NotFound(sub_id)
        self.store.save()

    # ----- ratings, comments, uploads ----------------------------------------------------

    async def rate(self, user: User, video_id: str, value: str) -> None:
        value = "like" if value not in ("like", "dislike") else value
        if user.google:
            self._forget(user, "favorites")  # liking changes Liked videos
            await self.api.rate(await self._token(user), video_id, value)
            return
        user.record["ratings"][video_id] = value
        self.store.save()

    async def comment(self, user: User, video_id: str, text: str) -> Comment:
        # Kept on this server and shown to its users, for Google accounts too: the
        # device sign-in Google allows here can't be granted the comment-posting scope.
        c = {"id": _new_id("C"), "author": self.display_name(user), "text": text, "published": time.time()}
        self.store.data["comments"].setdefault(video_id, []).insert(0, c)
        self.store.save()
        return Comment(comment_id=c["id"], author=c["author"], text=text, published=utcnow())

    def local_comments(self, video_id: str) -> list[Comment]:
        import datetime as dt
        return [Comment(comment_id=c["id"], author=c["author"], text=c["text"],
                        published=dt.datetime.fromtimestamp(c["published"], dt.timezone.utc))
                for c in self.store.data["comments"].get(video_id, [])]

    def uploads_channel(self, user: User) -> str | None:
        return (user.google or {}).get("channel_id")


def _safe_local_name(name: str) -> str:
    """Account names are e-mail addresses or nicknames; the app uses this
    one in URLs, so keep it URL-safe."""
    local = name.split("@")[0]
    cleaned = "".join(ch for ch in local if ch.isascii() and (ch.isalnum() or ch in "._-"))
    return cleaned or "user"
