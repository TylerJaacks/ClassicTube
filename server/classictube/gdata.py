"""Builders for GData v2 Atom XML, shaped the way the iOS 2-5 YouTube app's
libxml SAX parsers expect it (exact qualified names, attribute names and the
order-independent fields they read)."""

from __future__ import annotations

import re
from typing import Iterable
from urllib.parse import urlencode

from .models import CATEGORY_TERMS, Comment, Video
from .textparse import gdata_time, utcnow

NS = ("xmlns='http://www.w3.org/2005/Atom' "
      "xmlns:app='http://www.w3.org/2007/app' "
      "xmlns:media='http://search.yahoo.com/mrss/' "
      "xmlns:openSearch='http://a9.com/-/spec/opensearch/1.1/' "
      "xmlns:gd='http://schemas.google.com/g/2005' "
      "xmlns:yt='http://gdata.youtube.com/schemas/2007' "
      "xmlns:batch='http://schemas.google.com/gdata/batch'")
XML_DECL = "<?xml version='1.0' encoding='UTF-8'?>"
KIND_VIDEO = "<category scheme='http://schemas.google.com/g/2005#kind' term='http://gdata.youtube.com/schemas/2007#video'/>"
CATEGORIES_CAT = "http://gdata.youtube.com/schemas/2007/categories.cat"
SUBSCRIPTION_CAT = "http://gdata.youtube.com/schemas/2007/subscriptiontypes.cat"

_INVALID_XML = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f￾￿]")


def esc(value) -> str:
    text = _INVALID_XML.sub("", "" if value is None else str(value))
    return (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace("'", "&apos;").replace('"', "&quot;"))


def _keywords(video: Video) -> str:
    # The app splits on commas; commas inside a tag would split it.
    return ", ".join(k.replace(",", " ").strip() for k in video.keywords[:30] if k.strip())


def video_entry(video: Video, base: str, *, formats: Iterable[int] = (3, 2, 9),
                entry_id: str | None = None, edit_url: str | None = None,
                batch_status: int | None = None, comment_count: int | None = None,
                extra: str = "") -> str:
    """One <entry> describing a video."""
    vid = video.video_id
    published = gdata_time(video.published)
    label = video.category or "Entertainment"
    term = CATEGORY_TERMS.get(label, "Entertainment")
    uploader = video.uploader
    duration = video.duration or 0
    likes = video.likes or 0
    dislikes = video.dislikes or 0
    raters = likes + dislikes
    average = (1 + 4 * likes / raters) if raters else 5.0
    parts = [
        "<entry>",
        f"<id>{esc(entry_id or f'tag:youtube.com,2008:video:{vid}')}</id>",
        f"<published>{published}</published>",
        f"<updated>{published}</updated>",
        KIND_VIDEO,
        f"<category scheme='{CATEGORIES_CAT}' term='{esc(term)}' label='{esc(label)}'/>",
        f"<title>{esc(video.title)}</title>",
        f"<content type='application/x-shockwave-flash' src='http://www.youtube.com/v/{vid}?version=3&amp;f=videos&amp;app=youtube_gdata'/>",
        f"<link rel='alternate' type='text/html' href='http://www.youtube.com/watch?v={vid}&amp;feature=youtube_gdata'/>",
        f"<link rel='http://gdata.youtube.com/schemas/2007#video.related' type='application/atom+xml' href='{base}/feeds/api/videos/{vid}/related?v=2'/>",
        f"<link rel='http://gdata.youtube.com/schemas/2007#video.ratings' type='application/atom+xml' href='{base}/feeds/api/videos/{vid}/ratings'/>",
        f"<link rel='http://gdata.youtube.com/schemas/2007#video.captionTracks' type='application/atom+xml' href='{base}/feeds/api/videos/{vid}/captions' yt:hasEntries='true'/>",
        f"<link rel='self' type='application/atom+xml' href='{base}/feeds/api/videos/{vid}?v=2'/>",
    ]
    if edit_url:
        parts.append(f"<link rel='edit' type='application/atom+xml' href='{esc(edit_url)}'/>")
    parts += [
        f"<author><name>{esc(uploader)}</name><uri>{base}/feeds/api/users/{esc(uploader)}</uri>"
        f"<yt:userId>{esc((video.channel_id or '')[2:])}</yt:userId></author>",
        "<yt:accessControl action='comment' permission='allowed'/>",
        "<yt:accessControl action='commentVote' permission='allowed'/>",
        "<yt:accessControl action='videoRespond' permission='moderated'/>",
        "<yt:accessControl action='rate' permission='allowed'/>",
        "<yt:accessControl action='embed' permission='allowed'/>",
        "<yt:accessControl action='list' permission='allowed'/>",
        "<yt:accessControl action='autoPlay' permission='allowed'/>",
        "<yt:accessControl action='syndicate' permission='allowed'/>",
        f"<gd:comments><gd:feedLink rel='http://gdata.youtube.com/schemas/2007#comments' "
        f"href='{base}/feeds/api/videos/{vid}/comments' countHint='{comment_count or 0}'/></gd:comments>",
    ]
    if video.unavailable_reason:
        parts.append(f"<app:control><yt:state name='restricted' reasonCode='{esc(video.unavailable_reason)}'>"
                     f"{esc(video.unavailable_reason)}</yt:state></app:control>")
    parts.append("<media:group>")
    parts.append(f"<media:category label='{esc(label)}' scheme='{CATEGORIES_CAT}'>{esc(term)}</media:category>")
    if video.playable:
        for i, fmt in enumerate(formats):
            ext = "m3u8" if fmt == 8 else "mp4"
            mime = "application/x-mpegURL" if fmt == 8 else "video/mp4"
            default = " isDefault='true'" if i == 0 else ""
            parts.append(f"<media:content url='{base}/videoplayback/{vid}/{fmt}.{ext}' type='{mime}' "
                         f"medium='video'{default} expression='full' duration='{duration}' yt:format='{fmt}'/>")
    parts += [
        f"<media:credit role='uploader' scheme='urn:youtube' yt:display='{esc(video.author or uploader)}'>{esc(uploader)}</media:credit>",
        f"<media:description type='plain'>{esc(video.description)}</media:description>",
        f"<media:keywords>{esc(_keywords(video))}</media:keywords>",
        f"<media:license type='text/html' href='http://www.youtube.com/t/terms'>youtube</media:license>",
        f"<media:player url='http://www.youtube.com/watch?v={vid}&amp;feature=youtube_gdata_player'/>",
        f"<media:thumbnail url='{base}/vi/{vid}/default.jpg' height='90' width='120' time='00:00:01' yt:name='default'/>",
        f"<media:thumbnail url='{base}/vi/{vid}/mqdefault.jpg' height='180' width='320' yt:name='mqdefault'/>",
        f"<media:thumbnail url='{base}/vi/{vid}/hqdefault.jpg' height='360' width='480' yt:name='hqdefault'/>",
        f"<media:title type='plain'>{esc(video.title)}</media:title>",
        f"<yt:duration seconds='{duration}'/>",
        f"<yt:uploaded>{published}</yt:uploaded>",
        f"<yt:uploaderId>{esc(video.channel_id)}</yt:uploaderId>",
        f"<yt:videoid>{vid}</yt:videoid>",
        "</media:group>",
        f"<gd:rating average='{average:.6f}' max='5' min='1' numRaters='{raters}' rel='http://schemas.google.com/g/2005#overall'/>",
        f"<yt:statistics favoriteCount='0' viewCount='{video.views or 0}'/>",
        f"<yt:rating numDislikes='{dislikes}' numLikes='{likes}'/>",
    ]
    if batch_status is not None:
        parts.append(f"<batch:status code='{batch_status}' reason='{'Success' if batch_status < 300 else 'Error'}'/>")
    parts.append(extra)
    parts.append("</entry>")
    return "".join(parts)


def feed(*, base: str, self_url: str, feed_id: str, title: str, entries: list[str],
         start_index: int, items_per_page: int, total: int, extra_links: str = "",
         author: str = "YouTube", next_url: str | None = None, prev_url: str | None = None) -> str:
    links = [
        "<link rel='alternate' type='text/html' href='http://www.youtube.com'/>",
        f"<link rel='http://schemas.google.com/g/2005#feed' type='application/atom+xml' href='{esc(self_url)}'/>",
        f"<link rel='self' type='application/atom+xml' href='{esc(self_url)}'/>",
        extra_links,
    ]
    if prev_url:
        links.append(f"<link rel='previous' type='application/atom+xml' href='{esc(prev_url)}'/>")
    if next_url:
        links.append(f"<link rel='next' type='application/atom+xml' href='{esc(next_url)}'/>")
    return "".join([
        XML_DECL,
        f"<feed {NS}>",
        f"<id>{esc(feed_id)}</id>",
        f"<updated>{gdata_time(utcnow())}</updated>",
        KIND_VIDEO,
        f"<title>{esc(title)}</title>",
        "<logo>http://www.gstatic.com/youtube/img/logo.png</logo>",
        *links,
        f"<author><name>{esc(author)}</name><uri>http://www.youtube.com/</uri></author>",
        "<generator version='2.1' uri='http://gdata.youtube.com'>YouTube data API</generator>",
        f"<openSearch:totalResults>{total}</openSearch:totalResults>",
        f"<openSearch:startIndex>{start_index}</openSearch:startIndex>",
        f"<openSearch:itemsPerPage>{items_per_page}</openSearch:itemsPerPage>",
        *entries,
        "</feed>",
    ])


def page_links(url_base: str, params: dict, start: int, count: int, total: int) -> tuple[str | None, str | None]:
    """next/previous URLs for a paged feed."""
    def build(s: int) -> str:
        q = dict(params)
        q["start-index"] = str(s)
        q["max-results"] = str(count)
        return f"{url_base}?{urlencode(q)}"
    nxt = build(start + count) if start + count <= total else None
    prev = build(max(1, start - count)) if start > 1 else None
    return nxt, prev


def single_entry(entry: str) -> str:
    """A lone <entry> document (GET of one video, or the reply to a POST)."""
    return XML_DECL + entry.replace("<entry>", f"<entry {NS}>", 1)


def comment_entry(comment: Comment, video_id: str, base: str) -> str:
    return "".join([
        "<entry>",
        f"<id>tag:youtube.com,2008:video:{video_id}:comment:{esc(comment.comment_id)}</id>",
        f"<published>{gdata_time(comment.published)}</published>",
        f"<updated>{gdata_time(comment.published)}</updated>",
        "<category scheme='http://schemas.google.com/g/2005#kind' term='http://gdata.youtube.com/schemas/2007#comment'/>",
        f"<title>{esc(comment.text[:40])}</title>",
        f"<content>{esc(comment.text)}</content>",
        f"<link rel='related' type='application/atom+xml' href='{base}/feeds/api/videos/{video_id}?v=2'/>",
        f"<link rel='self' type='application/atom+xml' href='{base}/feeds/api/videos/{video_id}/comments/{esc(comment.comment_id)}'/>",
        f"<author><name>{esc(comment.author)}</name><uri>{base}/feeds/api/users/{esc(comment.author)}</uri></author>",
        f"<yt:channelId>{esc(comment.comment_id[:24])}</yt:channelId>",
        "</entry>",
    ])


def caption_feed(video_id: str, base: str, tracks: list[dict]) -> str:
    entries = []
    for t in tracks:
        derived = "<yt:derived>speechRecognition</yt:derived>" if t.get("asr") else ""
        entries.append("".join([
            "<entry>",
            f"<id>{base}/feeds/api/captions/{esc(t['key'])}</id>",
            f"<updated>{gdata_time(utcnow())}</updated>",
            "<category scheme='http://schemas.google.com/g/2005#kind' term='http://gdata.youtube.com/schemas/2007#captionTrack'/>",
            f"<title>{esc(t['name'])}</title>",
            f"<content type='application/vnd.youtube.timedtext' src='{base}/captions/{video_id}/{esc(t['key'])}' xml:lang='{esc(t['lang'])}'/>",
            derived,
            "</entry>",
        ]))
    return feed(base=base, self_url=f"{base}/feeds/api/videos/{video_id}/captions",
                feed_id=f"{base}/feeds/api/videos/{video_id}/captions", title="Caption Tracks",
                entries=entries, start_index=1, items_per_page=len(entries), total=len(entries))


def subscription_entry(*, base: str, sub_id: str, kind: str, name: str, display: str,
                       feed_href: str, edit_href: str) -> str:
    username = f"<yt:username display='{esc(display)}'>{esc(name)}</yt:username>" if kind == "channel" else ""
    query = f"<yt:queryString>{esc(name)}</yt:queryString>" if kind == "query" else ""
    return "".join([
        "<entry>",
        f"<id>tag:youtube.com,2008:user:default:subscription:{esc(sub_id)}</id>",
        f"<published>{gdata_time(utcnow())}</published><updated>{gdata_time(utcnow())}</updated>",
        "<category scheme='http://schemas.google.com/g/2005#kind' term='http://gdata.youtube.com/schemas/2007#subscription'/>",
        f"<category scheme='{SUBSCRIPTION_CAT}' term='{esc(kind)}'/>",
        f"<title>{esc('Videos published by: ' + display if kind == 'channel' else display)}</title>",
        f"<content type='application/atom+xml;type=feed' src='{esc(feed_href)}'/>",
        f"<link rel='alternate' type='text/html' href='http://www.youtube.com/'/>",
        f"<link rel='self' type='application/atom+xml' href='{esc(edit_href)}'/>",
        f"<link rel='edit' type='application/atom+xml' href='{esc(edit_href)}'/>",
        username, query,
        "</entry>",
    ])


def playlist_entry(*, base: str, playlist_id: str, title: str, summary: str, count: int,
                   feed_href: str, edit_href: str) -> str:
    return "".join([
        "<entry>",
        f"<id>tag:youtube.com,2008:user:default:playlist:{esc(playlist_id)}</id>",
        f"<published>{gdata_time(utcnow())}</published><updated>{gdata_time(utcnow())}</updated>",
        "<category scheme='http://schemas.google.com/g/2005#kind' term='http://gdata.youtube.com/schemas/2007#playlistLink'/>",
        f"<title>{esc(title)}</title>",
        f"<summary>{esc(summary)}</summary>",
        f"<content type='application/atom+xml;type=feed' src='{esc(feed_href)}'/>",
        f"<link rel='self' type='application/atom+xml' href='{esc(edit_href)}'/>",
        f"<link rel='edit' type='application/atom+xml' href='{esc(edit_href)}'/>",
        f"<yt:countHint>{count}</yt:countHint>",
        f"<yt:playlistId>{esc(playlist_id)}</yt:playlistId>",
        "</entry>",
    ])


CATEGORIES = [
    ("Film", "Film & Animation"), ("Autos", "Autos & Vehicles"), ("Music", "Music"),
    ("Animals", "Pets & Animals"), ("Sports", "Sports"), ("Travel", "Travel & Events"),
    ("Games", "Gaming"), ("People", "People & Blogs"), ("Comedy", "Comedy"),
    ("Entertainment", "Entertainment"), ("News", "News & Politics"), ("Howto", "Howto & Style"),
    ("Education", "Education"), ("Tech", "Science & Technology"), ("Nonprofit", "Nonprofits & Activism"),
]


def categories_document() -> str:
    cats = "".join(
        f"<atom:category term='{term}' label='{esc(label)}' xml:lang='en-US'><yt:assignable/>"
        f"<yt:browsable regions='AU BR CA CZ DE ES FR GB HK IE IL IN IT JP KR MX NL NZ PL RU SE TW US'/></atom:category>"
        for term, label in CATEGORIES)
    return (XML_DECL + "<app:categories xmlns:app='http://www.w3.org/2007/app' xmlns:atom='http://www.w3.org/2005/Atom' "
            f"xmlns:yt='http://gdata.youtube.com/schemas/2007' fixed='yes' scheme='{CATEGORIES_CAT}'>{cats}</app:categories>")


def error_document(code: str, internal: str, domain: str = "GData") -> str:
    return (XML_DECL + "<errors xmlns='http://schemas.google.com/g/2005'><error>"
            f"<domain>{esc(domain)}</domain><code>{esc(code)}</code>"
            f"<internalReason>{esc(internal)}</internalReason></error></errors>")
