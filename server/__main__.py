"""CLI entrypoint for running the Telegram Voice Relay server."""

from __future__ import annotations

import logging
import os
import sys

from aiohttp import web

from .app import create_relay_from_env


def main() -> int:
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")

    port = int(os.environ.get("PORT", "8080"))
    host = os.environ.get("HOST", "0.0.0.0")
    relay = create_relay_from_env()
    print(f"[tg-voice-relay] Listening on {host}:{port} (bot_mode={relay.bot_mode}, public_url={relay.public_url or 'unset'})")
    web.run_app(relay.app, host=host, port=port, access_log=None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
