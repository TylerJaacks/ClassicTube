"""Server settings, from the command line and environment variables."""

from __future__ import annotations

import argparse
import os
from dataclasses import dataclass
from pathlib import Path

from . import __version__


@dataclass
class Config:
    host: str = "0.0.0.0"
    port: int = 8080
    public_url: str | None = None
    data_dir: Path = Path("data")
    region: str = "US"
    language: str = "en"
    api_key: str | None = None
    oauth_client_id: str | None = None
    oauth_client_secret: str | None = None
    open_registration: bool = True
    hd: bool = False
    ffmpeg: str | None = None
    node: str | None = None
    cookies: str | None = None
    ryd: bool = False
    log_level: str = "INFO"


def load_env_file(path: Path) -> None:
    """Read KEY=VALUE lines (for secrets such as the OAuth client) into the
    environment. Variables already set in the environment win."""
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().removeprefix("export ").strip()
        os.environ.setdefault(key, value.strip().strip("'\""))


def parse_args(argv: list[str] | None = None) -> Config:
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--env-file", default=None)
    known, _ = pre.parse_known_args(argv)
    env_file = Path(known.env_file or "classictube.env")
    if known.env_file or env_file.exists():
        load_env_file(env_file)

    env = os.environ.get
    p = argparse.ArgumentParser(prog="classictube",
                                description="GData v2 server for the iOS 2-6 YouTube app.")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument("--env-file", help="KEY=VALUE file of settings, read before the options "
                                      "(default: classictube.env, if it exists)")
    p.add_argument("--host", default=env("CLASSICTUBE_HOST", "0.0.0.0"), help="address to listen on")
    p.add_argument("--port", type=int, default=int(env("CLASSICTUBE_PORT", "8080")))
    p.add_argument("--public-url", default=env("CLASSICTUBE_PUBLIC_URL"),
                   help="http://host:port the devices use, if not the Host header they send")
    p.add_argument("--data-dir", default=env("CLASSICTUBE_DATA", "data"), help="where accounts.json is kept")
    p.add_argument("--region", default=env("CLASSICTUBE_REGION", "US"), help="default country for feeds")
    p.add_argument("--language", default=env("CLASSICTUBE_LANGUAGE", "en"))
    p.add_argument("--api-key", default=env("YOUTUBE_API_KEY"),
                   help="YouTube Data API v3 key (optional: Featured chart and faster metadata)")
    p.add_argument("--oauth-client-id", default=env("GOOGLE_OAUTH_CLIENT_ID"),
                   help="OAuth client ID of type 'TVs and Limited Input devices' (optional: link Google accounts)")
    p.add_argument("--oauth-client-secret", default=env("GOOGLE_OAUTH_CLIENT_SECRET"))
    p.add_argument("--closed-registration", action="store_true",
                   help="do not create local accounts on first sign-in")
    p.add_argument("--hd", action="store_true", default=env("CLASSICTUBE_HD") == "1",
                   help="offer 720p (needs ffmpeg) and remux videos without a 360p MP4")
    p.add_argument("--ffmpeg", default=env("FFMPEG"), help="path to ffmpeg")
    p.add_argument("--node", default=env("NODE"), help="path to node, used by yt-dlp for YouTube's player JS")
    p.add_argument("--cookies", default=env("CLASSICTUBE_COOKIES"),
                   help="Netscape cookies.txt for yt-dlp (age-restricted videos)")
    p.add_argument("--ryd", action="store_true", default=env("CLASSICTUBE_RYD") == "1",
                   help="show dislike estimates from returnyoutubedislikeapi.com")
    p.add_argument("--log-level", default=env("CLASSICTUBE_LOG", "INFO"))
    a = p.parse_args(argv)
    return Config(host=a.host, port=a.port, public_url=a.public_url, data_dir=Path(a.data_dir),
                  region=a.region.upper(), language=a.language, api_key=a.api_key or None,
                  oauth_client_id=a.oauth_client_id or None, oauth_client_secret=a.oauth_client_secret or None,
                  open_registration=not a.closed_registration, hd=a.hd, ffmpeg=a.ffmpeg, node=a.node,
                  cookies=a.cookies, ryd=a.ryd, log_level=a.log_level.upper())
