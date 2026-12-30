"""Local live runner for tg-voice-relay: loads .env, starts polling bot + HTTPS tunnel, updates Menu Button."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import sys
import urllib.parse
from pathlib import Path

from aiohttp import web

MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

from server.app import RelayApp
from server.store import RelayStore

log = logging.getLogger("tg_voice_relay.live")
LHR_RE = re.compile(r"https://[a-z0-9.-]+\.lhr\.life", re.IGNORECASE)
DEFAULT_MINIAPP = "https://laptev106-code.github.io/tg-voice-relay/"


def load_dotenv_file(env_path: Path) -> None:
    if not env_path.exists():
        return
    for raw in env_path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


async def run_ssh_tunnel_and_bind(relay: RelayApp, port: int, base_miniapp: str, stop_event: asyncio.Event) -> None:
    ssh_exe = shutil.which("ssh")
    if not ssh_exe:
        log.warning("ssh not found; Mini App API tunnel disabled.")
        return

    while not stop_event.is_set():
        cmd = [
            ssh_exe,
            "-T",
            "-o",
            "StrictHostKeyChecking=accept-new",
            "-o",
            "ServerAliveInterval=20",
            "-o",
            "ServerAliveCountMax=3",
            "-o",
            "ExitOnForwardFailure=yes",
            "-o",
            "ConnectTimeout=12",
            "-R",
            f"80:127.0.0.1:{port}",
            "nokey@localhost.run",
        ]
        log.info("Opening localhost.run HTTPS tunnel for tg-voice-relay on port %d...", port)
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )

        async def _watch() -> None:
            assert proc.stdout is not None
            while True:
                line_b = await proc.stdout.readline()
                if not line_b:
                    break
                line = line_b.decode("utf-8", errors="replace").strip()
                m = LHR_RE.search(line)
                if m:
                    pub = m.group(0)
                    if pub != relay.public_url:
                        relay.public_url = pub
                        relay.miniapp_url = base_miniapp
                        sep = "&" if "?" in base_miniapp else "?"
                        full_miniapp = f"{base_miniapp}{sep}api={urllib.parse.quote(pub, safe='')}"
                        print(f"LIVE_RELAY_URL={pub}", flush=True)
                        print(f"LIVE_MINIAPP_URL={full_miniapp}", flush=True)
                        if relay.bot:
                            try:
                                await relay.bot.set_menu_button(full_miniapp, "Голос → ИИ")
                                log.info("Updated Telegram Menu Button -> %s", full_miniapp)
                            except Exception as exc:
                                log.warning("Failed to update menu button: %s", exc)

        watch_task = asyncio.create_task(_watch())
        stop_task = asyncio.create_task(stop_event.wait())
        proc_task = asyncio.create_task(proc.wait())
        done, _ = await asyncio.wait({stop_task, proc_task}, return_when=asyncio.FIRST_COMPLETED)
        if stop_task in done and proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
        for t in (watch_task, stop_task, proc_task):
            if not t.done():
                t.cancel()
        if not stop_event.is_set():
            await asyncio.sleep(2.0)


async def async_main() -> int:
    load_dotenv_file(MODULE_DIR / ".env")
    bot_token = os.environ.get("BOT_TOKEN", "").strip()
    if not bot_token:
        print("ERROR: BOT_TOKEN missing in modules/tg_voice_relay/.env", file=sys.stderr)
        return 1

    port = int(os.environ.get("PORT", "8090"))
    base_miniapp = os.environ.get("MINIAPP_URL", DEFAULT_MINIAPP).strip() or DEFAULT_MINIAPP
    data_dir = Path(os.environ.get("DATA_DIR", str(MODULE_DIR / "data")))
    ttl_sec = int(os.environ.get("MESSAGE_TTL_SEC", "86400"))

    store = RelayStore(db_path=data_dir / "relay.db", audio_dir=data_dir / "audio", ttl_sec=ttl_sec)
    relay = RelayApp(
        bot_token=bot_token,
        store=store,
        public_url="",
        miniapp_url=base_miniapp,
        bot_mode="polling",
    )

    runner = web.AppRunner(relay.app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    print(f"[tg-voice-relay] Local server ready at http://127.0.0.1:{port} (BOT_MODE=polling)", flush=True)

    stop_event = asyncio.Event()
    tunnel_task = asyncio.create_task(run_ssh_tunnel_and_bind(relay, port, base_miniapp, stop_event))
    try:
        while not stop_event.is_set():
            await asyncio.sleep(1.0)
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        stop_event.set()
        await asyncio.gather(tunnel_task, return_exceptions=True)
        await runner.cleanup()
        store.close()
    return 0


def main() -> int:
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    try:
        return asyncio.run(async_main())
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
