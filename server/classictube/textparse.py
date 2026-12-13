"""Helpers that turn YouTube's human-readable strings into numbers and dates."""

from __future__ import annotations

import datetime as dt
import re

_UNITS = {
    "second": 1,
    "minute": 60,
    "hour": 3600,
    "day": 86400,
    "week": 7 * 86400,
    "month": 30 * 86400,
    "year": 365 * 86400,
}
_REL_RE = re.compile(r"(\d+)\s+(second|minute|hour|day|week|month|year)s?\s+ago", re.I)
_SUFFIX = {"k": 1_000, "m": 1_000_000, "b": 1_000_000_000}


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def parse_relative_time(text: str | None, now: dt.datetime | None = None) -> dt.datetime | None:
    """'6 days ago' / 'Streamed 2 weeks ago' -> an approximate UTC datetime."""
    if not text:
        return None
    m = _REL_RE.search(text)
    if not m:
        return None
    now = now or utcnow()
    return now - dt.timedelta(seconds=int(m.group(1)) * _UNITS[m.group(2).lower()])


def parse_count(text: str | None) -> int | None:
    """'183,700 views' / '1.2M views' / '19M' / 'No views' -> int."""
    if text is None:
        return None
    text = str(text).strip()
    if not text:
        return None
    if text.lower().startswith("no "):
        return 0
    m = re.search(r"([\d.,]+)\s*([KMB])?", text, re.I)
    if not m:
        return None
    num, suffix = m.group(1), m.group(2)
    if suffix:
        try:
            return int(float(num.replace(",", "")) * _SUFFIX[suffix.lower()])
        except ValueError:
            return None
    digits = re.sub(r"[^\d]", "", num)
    return int(digits) if digits else None


def parse_duration(text: str | None) -> int | None:
    """'30:03' / '1:02:03' -> seconds."""
    if not text:
        return None
    parts = text.strip().split(":")
    if not all(p.isdigit() for p in parts) or not 1 <= len(parts) <= 3:
        return None
    total = 0
    for p in parts:
        total = total * 60 + int(p)
    return total


def parse_iso8601_duration(text: str | None) -> int | None:
    """'PT1H2M3S' -> 3723."""
    if not text:
        return None
    m = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", text)
    if not m:
        return None
    d, h, mi, s = (int(x) if x else 0 for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + s


def parse_iso_datetime(text: str | None) -> dt.datetime | None:
    if not text:
        return None
    try:
        value = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            value = dt.datetime.strptime(text[:10], "%Y-%m-%d")
        except ValueError:
            return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.timezone.utc)
    return value.astimezone(dt.timezone.utc)


def gdata_time(value: dt.datetime | None) -> str:
    """Format a datetime the way GData did: 2008-07-05T19:56:35.000Z."""
    value = (value or utcnow()).astimezone(dt.timezone.utc)
    return value.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def text_of(node) -> str:
    """Flatten an InnerTube text object ({simpleText} / {runs} / {content})."""
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    if "simpleText" in node:
        return node["simpleText"]
    if "runs" in node:
        return "".join(r.get("text", "") for r in node["runs"])
    if "content" in node:
        return node["content"]
    return ""
