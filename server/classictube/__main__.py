"""python -m classictube [options]"""

from __future__ import annotations

import logging
import os
import re
import shutil
import socket
import subprocess
import sys

import aiohttp
from aiohttp import web

from . import __version__
from .accounts import Accounts, Store
from .catalog import Catalog
from .config import Config, parse_args
from .dataapi import DataAPI, OAuthClient
from .innertube import InnerTube
from .streams import StreamResolver
from .web import App, build_routes, log_errors

log = logging.getLogger("classictube")


def lan_addresses() -> list[str]:
    addresses = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.0.2.1", 9))  # no packets are sent for UDP connect
        addresses.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    return sorted(addresses)


MIN_NODE = (22,)  # the oldest Node.js yt-dlp accepts for YouTube's player challenges


def node_version(path: str) -> tuple[int, ...] | None:
    try:
        out = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.match(r"v?(\d+)\.(\d+)\.(\d+)", out.strip())
    return tuple(int(p) for p in m.groups()) if m else None


async def make_app(cfg: Config) -> web.Application:
    app = web.Application(middlewares=[log_errors], client_max_size=4 * 1024 * 1024)
    session = aiohttp.ClientSession(headers={"Accept-Language": f"{cfg.language},en;q=0.8"})
    innertube = InnerTube(session, hl=cfg.language)
    data_api = DataAPI(session, cfg.api_key)
    oauth = None
    if cfg.oauth_client_id and cfg.oauth_client_secret:
        oauth = OAuthClient(session, cfg.oauth_client_id, cfg.oauth_client_secret)
    catalog = Catalog(session, innertube, data_api, region=cfg.region, use_ryd=cfg.ryd)
    streams = StreamResolver(node_path=cfg.node, cookies_file=cfg.cookies)
    accounts = Accounts(Store(cfg.data_dir / "accounts.json"), data_api, oauth, catalog.channel_id_for,
                        open_registration=cfg.open_registration)
    handlers = App(cfg, session, catalog, streams, accounts)
    build_routes(app, handlers)
    app.on_startup.append(handlers.warm_all)
    if cfg.hd:
        from .hls import HLSRemuxer
        app["hls"] = HLSRemuxer(cfg.ffmpeg, cfg.data_dir / "hls", streams, session)
    if not streams.node_path:
        log.warning("node was not found: yt-dlp may fail to read YouTube's player. Pass --node.")
    else:
        version = node_version(streams.node_path)
        if version and version < MIN_NODE:
            log.warning("node %s is too old: yt-dlp needs %d or newer to read YouTube's player, "
                        "so videos won't play", ".".join(map(str, version)), MIN_NODE[0])

    async def cleanup(app: web.Application) -> None:
        await catalog.close()
        if "hls" in app:
            await app["hls"].close()
        await session.close()
        streams.pool.shutdown(wait=False, cancel_futures=True)

    app.on_cleanup.append(cleanup)
    return app


def main(argv: list[str] | None = None) -> None:
    cfg = parse_args(argv)
    logging.basicConfig(level=getattr(logging, cfg.log_level, logging.INFO),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("aiohttp.access").setLevel(logging.INFO)
    if cfg.hd:
        cfg.ffmpeg = cfg.ffmpeg or shutil.which("ffmpeg")
        if not cfg.ffmpeg:
            sys.exit("--hd needs ffmpeg: install it or pass --ffmpeg /path/to/ffmpeg")
    print(f"ClassicTube server {__version__}")
    if os.environ.get("CLASSICTUBE_CONTAINER"):
        # Inside a container our own addresses are internal ones devices can't reach.
        print("  running in a container: devices use this computer's address and the published port")
    else:
        for addr in lan_addresses():
            print(f"  devices on your network can use: {addr}:{cfg.port}")
    if cfg.api_key:
        print("  Data API key: on (Featured uses YouTube's chart)")
    if cfg.oauth_client_id:
        print("  Google account linking: on")
    sys.stdout.flush()  # show the banner now, also when output goes to a file or a service log
    web.run_app(make_app(cfg), host=cfg.host, port=cfg.port, access_log_format='%a "%r" %s %b %Tfs', print=None)


if __name__ == "__main__":
    main()
