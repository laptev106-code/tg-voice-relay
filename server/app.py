"""Multi-user Telegram Voice Relay server (Bot Webhook/Polling + Mini App API + AI Channel API)."""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
import urllib.parse
from pathlib import Path
from typing import Any

from aiohttp import web

from .auth import verify_telegram_init_data
from .bot import TelegramBotClient
from .store import RelayStore
from .stt import transcribe_if_configured

log = logging.getLogger("tg_voice_relay.app")

BASE_DIR = Path(__file__).resolve().parent.parent
MINIAPP_HTML_PATH = BASE_DIR / "miniapp" / "index.html"
MAX_AUDIO_BYTES = 10 * 1024 * 1024  # 10 MB per voice clip
MAX_TEXT_LEN = 4000
ALLOWED_EXTS = {".ogg", ".webm", ".m4a", ".mp4", ".wav", ".mp3", ".aac"}


def _ext_from_meta(filename: str, content_type: str) -> str:
    ext = Path(filename or "").suffix.lower()
    if ext == ".oga":
        return ".ogg"
    if ext in ALLOWED_EXTS:
        return ext
    ct = (content_type or "").lower()
    if "mp4" in ct or "m4a" in ct:
        return ".m4a"
    if "aac" in ct:
        return ".aac"
    if "webm" in ct:
        return ".webm"
    if "wav" in ct:
        return ".wav"
    if "mpeg" in ct or "mp3" in ct:
        return ".mp3"
    return ".ogg"


def _cors_headers() -> dict[str, str]:
    return {
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "GET, POST, DELETE, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type, Authorization, X-Telegram-Init-Data, X-Channel-Key",
        "Access-Control-Max-Age": "86400",
    }


@web.middleware
async def cors_middleware(request: web.Request, handler) -> web.StreamResponse:
    if request.method == "OPTIONS":
        return web.Response(status=204, headers=_cors_headers())
    try:
        resp = await handler(request)
    except web.HTTPException as exc:
        for k, v in _cors_headers().items():
            exc.headers[k] = v
        raise
    for k, v in _cors_headers().items():
        resp.headers.setdefault(k, v)
    return resp


class RelayApp:
    def __init__(
        self,
        bot_token: str,
        store: RelayStore,
        bot_client: TelegramBotClient | None = None,
        public_url: str = "",
        miniapp_url: str = "",
        webhook_secret: str = "",
        bot_mode: str = "polling",
    ) -> None:
        self.bot_token = bot_token.strip()
        self.store = store
        self.bot = bot_client or (TelegramBotClient(self.bot_token) if self.bot_token else None)
        self.public_url = public_url.rstrip("/")
        self.miniapp_url = (miniapp_url or self.public_url).rstrip("/")
        self.webhook_secret = webhook_secret or secrets.token_urlsafe(24)
        self.bot_mode = bot_mode.lower().strip()
        self._poll_task: asyncio.Task | None = None
        self._prune_task: asyncio.Task | None = None
        self._stop_event = asyncio.Event()

        self.app = web.Application(
            middlewares=[cors_middleware],
            client_max_size=MAX_AUDIO_BYTES + 2 * 1024 * 1024,
        )
        self._register_routes()
        self.app.on_startup.append(self.on_startup)
        self.app.on_cleanup.append(self.on_cleanup)

    def _api_base(self, request: web.Request) -> str:
        if self.public_url:
            return self.public_url
        proto = request.headers.get("X-Forwarded-Proto") or ("https" if request.secure else "http")
        return f"{proto}://{request.host}"

    def _build_ai_prompt(self, base_url: str, channel_id: str, secret_key: str) -> str:
        poll_url = f"{base_url}/api/v1/channel/{channel_id}/messages?key={secret_key}&after=0&wait=20"
        reply_url = f"{base_url}/api/v1/channel/{channel_id}/reply?key={secret_key}"
        return (
            f"Подключись к моему голосовому каналу Telegram Voice Relay.\n"
            f"Канал: {channel_id}\n"
            f"Получить сообщения (long-poll JSON): GET {poll_url}\n"
            f"Отправить мне ответ в Telegram: POST {reply_url} с телом {{\"text\":\"...\"}}\n"
            f"Если у сообщения has_audio=true, скачай аудио по "
            f"{base_url}/api/v1/channel/{channel_id}/audio/<id>?key={secret_key} "
            f"и расшифруй. Читай новые сообщения с after=<последний seq>."
        )

    def _channel_payload(self, ch: dict, base_url: str) -> dict:
        cid = str(ch["channel_id"])
        key = str(ch["secret_key"])
        return {
            "channel_id": cid,
            "secret_key": key,
            "display_name": ch.get("display_name", ""),
            "username": ch.get("username", ""),
            "api_base": base_url,
            "messages_url": f"{base_url}/api/v1/channel/{cid}/messages",
            "reply_url": f"{base_url}/api/v1/channel/{cid}/reply",
            "ai_prompt": self._build_ai_prompt(base_url, cid, key),
        }

    def _authenticate_miniapp(self, request: web.Request) -> dict:
        init_data = request.headers.get("X-Telegram-Init-Data", "").strip()
        if not init_data:
            raise web.HTTPUnauthorized(text='{"ok":false,"error":"missing_init_data"}', content_type="application/json")
        try:
            tg_user = verify_telegram_init_data(init_data, self.bot_token)
        except ValueError as exc:
            raise web.HTTPUnauthorized(
                text=f'{{"ok":false,"error":"{exc}"}}',
                content_type="application/json",
            ) from exc
        ch = self.store.get_or_create_channel(
            tg_user_id=tg_user["id"],
            chat_id=tg_user["id"],
            display_name=tg_user["first_name"],
            username=tg_user["username"],
        )
        return ch

    def _extract_channel_key(self, request: web.Request) -> str:
        auth = request.headers.get("Authorization", "").strip()
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        key = request.headers.get("X-Channel-Key", "").strip()
        if key:
            return key
        return request.query.get("key", "").strip()

    def _authenticate_channel(self, request: web.Request) -> dict:
        channel_id = request.match_info.get("channel_id", "").strip().upper()
        key = self._extract_channel_key(request)
        ch = self.store.get_channel_by_key(channel_id, key)
        if ch is None:
            raise web.HTTPForbidden(text='{"ok":false,"error":"invalid_channel_or_key"}', content_type="application/json")
        return ch

    def _miniapp_markup(self) -> dict[str, Any] | None:
        if not self.miniapp_url or not self.miniapp_url.startswith("https://"):
            return None
        target = self.miniapp_url
        if self.public_url and self.public_url not in target:
            sep = "&" if "?" in target else "?"
            target = f"{target}{sep}api={urllib.parse.quote(self.public_url, safe='')}"
        return {
            "inline_keyboard": [
                [{"text": "Открыть Голос → ИИ", "web_app": {"url": target}}],
            ]
        }

    def _register_routes(self) -> None:
        r = self.app.router
        r.add_get("/", self.handle_index)
        r.add_get("/healthz", self.handle_healthz)
        # Telegram webhook
        r.add_post("/telegram/webhook", self.handle_webhook)
        # Authenticated Mini App endpoints (HMAC-SHA256 Telegram initData)
        r.add_get("/api/v1/me", self.handle_me)
        r.add_post("/api/v1/me/rotate-key", self.handle_me_rotate_key)
        r.add_post("/api/v1/me/clear", self.handle_me_clear)
        r.add_post("/api/v1/me/text", self.handle_me_text)
        r.add_post("/api/v1/me/voice", self.handle_me_voice)
        r.add_get("/api/v1/me/audio/{msg_id}", self.handle_me_audio)
        # Universal AI Agent endpoints (channel_id + secret_key)
        r.add_get("/api/v1/channel/{channel_id}/messages", self.handle_channel_messages)
        r.add_get("/api/v1/channel/{channel_id}/audio/{msg_id}", self.handle_channel_audio)
        r.add_post("/api/v1/channel/{channel_id}/reply", self.handle_channel_reply)
        r.add_post("/api/v1/channel/{channel_id}/reply-voice", self.handle_channel_reply_voice)
        r.add_delete("/api/v1/channel/{channel_id}/messages/{msg_id}", self.handle_channel_delete_msg)
        r.add_delete("/api/v1/channel/{channel_id}/messages", self.handle_channel_clear)

    async def on_startup(self, app: web.Application) -> None:  # noqa: ARG002
        self._stop_event.clear()
        self._prune_task = asyncio.create_task(self._prune_loop())

        if self.bot and self.bot_mode == "webhook" and self.public_url.startswith("https://"):
            try:
                await self.bot.set_webhook(f"{self.public_url}/telegram/webhook", self.webhook_secret)
                if self.miniapp_url.startswith("https://"):
                    target = self.miniapp_url
                    if self.public_url not in target:
                        sep = "&" if "?" in target else "?"
                        target = f"{target}{sep}api={urllib.parse.quote(self.public_url, safe='')}"
                    await self.bot.set_menu_button(target)
                log.info("Telegram webhook registered at %s/telegram/webhook", self.public_url)
            except Exception:
                log.exception("Failed to register Telegram webhook")
        elif self.bot and self.bot_mode == "polling":
            self._poll_task = asyncio.create_task(self._polling_loop())

    async def on_cleanup(self, app: web.Application) -> None:  # noqa: ARG002
        self._stop_event.set()
        for task in (self._poll_task, self._prune_task):
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        if self.bot:
            await self.bot.close()

    async def _prune_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                removed = self.store.prune_expired()
                if removed:
                    log.info("Pruned %d expired messages", removed)
            except Exception:
                log.exception("Prune loop error")
            await asyncio.sleep(300)

    async def _polling_loop(self) -> None:
        assert self.bot is not None
        try:
            await self.bot.delete_webhook()
        except Exception as exc:
            log.warning("delete_webhook failed: %s", exc)
        offset = 0
        log.info("Telegram Bot polling started.")
        while not self._stop_event.is_set():
            try:
                updates = await self.bot.get_updates(offset=offset, timeout=20)
                for upd in updates:
                    offset = max(offset, int(upd["update_id"]) + 1)
                    await self.process_telegram_update(upd)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                log.warning("Bot polling error: %s", exc)
                await asyncio.sleep(3.0)

    async def process_telegram_update(self, update: dict[str, Any]) -> None:
        msg = update.get("message")
        if not isinstance(msg, dict):
            return
        sender = msg.get("from") or {}
        tg_user_id = sender.get("id")
        chat = msg.get("chat") or {}
        chat_id = chat.get("id")
        if not isinstance(tg_user_id, int) or not isinstance(chat_id, int):
            return

        first_name = str(sender.get("first_name", ""))
        username = str(sender.get("username", ""))
        ch = self.store.get_or_create_channel(tg_user_id, chat_id=chat_id, display_name=first_name, username=username)
        cid = str(ch["channel_id"])
        text = str(msg.get("text", "")).strip()

        if text.startswith("/start"):
            reply = (
                f"Личный голосовой канал готов.\n"
                f"ID канала: {cid}\n\n"
                f"1. Открой мини-приложение кнопкой ниже, чтобы скопировать секретный ключ и готовое задание для своей нейронки.\n"
                f"2. Говори в мини-приложении или отправляй обычные голосовые сообщения прямо в этот чат."
            )
            if self.bot:
                await self.bot.send_message(chat_id, reply, reply_markup=self._miniapp_markup())
            return

        if text.startswith("/code"):
            reply = f"Твой ID канала: {cid}\nСекретный ключ и готовая команда для ИИ доступны в мини-приложении (или по команде /key)."
            if self.bot:
                await self.bot.send_message(chat_id, reply, reply_markup=self._miniapp_markup())
            return

        if text.startswith("/key"):
            base = self.public_url or "https://YOUR_RELAY_URL"
            prompt = self._build_ai_prompt(base, cid, str(ch["secret_key"]))
            reply = f"Передай это своей нейронке (ключ держи в секрете; при утечке сбрось его в мини-приложении):\n\n{prompt}"
            if self.bot:
                await self.bot.send_message(chat_id, reply)
            return

        if text.startswith("/clear"):
            count = self.store.clear_channel(cid)
            if self.bot:
                await self.bot.send_message(chat_id, f"Канал {cid} очищен (удалено сообщений: {count}).")
            return

        voice = msg.get("voice") or msg.get("audio")
        if isinstance(voice, dict) and voice.get("file_id"):
            if not self.bot:
                return
            try:
                audio_bytes, file_path = await self.bot.download_file_by_id(str(voice["file_id"]), max_bytes=MAX_AUDIO_BYTES)
            except Exception as exc:
                await self.bot.send_message(chat_id, f"Не удалось скачать голосовое: {exc}")
                return
            mime = str(voice.get("mime_type") or "audio/ogg")
            ext = _ext_from_meta(file_path, mime)
            dur = float(voice.get("duration") or 0) or None
            transcript = await transcribe_if_configured(audio_bytes, f"voice{ext}", mime)
            item = self.store.add_message(
                channel_id=cid,
                kind="voice",
                source="telegram_chat",
                text=transcript or str(msg.get("caption", "")).strip(),
                audio_bytes=audio_bytes,
                audio_ext=ext,
                audio_mime=mime,
                duration_sec=dur,
            )
            status = f"Принято #{item['seq']} -> {cid}"
            if transcript:
                status += f"\n«{transcript[:160]}»"
            else:
                status += " (аудио передано подключённой ИИ)"
            await self.bot.send_message(chat_id, status)
            return

        if text:
            item = self.store.add_message(channel_id=cid, kind="text", source="telegram_chat", text=text[:MAX_TEXT_LEN])
            if self.bot:
                await self.bot.send_message(chat_id, f"Принято #{item['seq']} -> {cid}")

    async def handle_index(self, request: web.Request) -> web.Response:
        if not MINIAPP_HTML_PATH.exists():
            return web.Response(text="Telegram Voice Relay API is running.", content_type="text/plain")
        resp = web.Response(
            text=MINIAPP_HTML_PATH.read_text(encoding="utf-8"),
            content_type="text/html",
            charset="utf-8",
            headers={"Cache-Control": "no-store"},
        )
        if "gzip" in request.headers.get("Accept-Encoding", "").lower():
            resp.enable_compression(web.ContentCoding.gzip)
        return resp

    async def handle_healthz(self, request: web.Request) -> web.Response:  # noqa: ARG002
        return web.json_response({"ok": True, "service": "tg-voice-relay", "bot_mode": self.bot_mode})

    async def handle_webhook(self, request: web.Request) -> web.Response:
        secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not secret or not secrets.compare_digest(secret, self.webhook_secret):
            raise web.HTTPForbidden(text="invalid_webhook_secret")
        try:
            update = await request.json()
        except Exception:
            return web.json_response({"ok": False}, status=400)
        asyncio.create_task(self.process_telegram_update(update))
        return web.json_response({"ok": True})

    async def handle_me(self, request: web.Request) -> web.Response:
        ch = self._authenticate_miniapp(request)
        base = self._api_base(request)
        msgs = self.store.list_messages(str(ch["channel_id"]), after_seq=0, limit=30, include_replies=True)
        msgs.reverse()
        return web.json_response({"ok": True, "channel": self._channel_payload(ch, base), "messages": msgs})

    async def handle_me_rotate_key(self, request: web.Request) -> web.Response:
        ch = self._authenticate_miniapp(request)
        updated = self.store.rotate_channel_key(int(ch["tg_user_id"]))
        return web.json_response({"ok": True, "channel": self._channel_payload(updated, self._api_base(request))})

    async def handle_me_clear(self, request: web.Request) -> web.Response:
        ch = self._authenticate_miniapp(request)
        count = self.store.clear_channel(str(ch["channel_id"]))
        return web.json_response({"ok": True, "deleted": count})

    async def handle_me_text(self, request: web.Request) -> web.Response:
        ch = self._authenticate_miniapp(request)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "invalid_json"}, status=400)
        text = str(body.get("text", "")).strip()
        if not text:
            return web.json_response({"ok": False, "error": "empty_text"}, status=400)
        source = str(body.get("source", "miniapp_text")).strip()
        if source not in ("miniapp_speech", "miniapp_text"):
            source = "miniapp_text"
        item = self.store.add_message(
            channel_id=str(ch["channel_id"]),
            kind="text",
            source=source,
            text=text[:MAX_TEXT_LEN],
        )
        return web.json_response({"ok": True, "item": item})

    async def handle_me_voice(self, request: web.Request) -> web.Response:
        ch = self._authenticate_miniapp(request)
        reader = await request.multipart()
        audio_bytes = bytearray()
        filename = "voice.webm"
        content_type = "audio/webm"
        found = False
        while True:
            part = await reader.next()
            if part is None:
                break
            if part.name != "audio":
                continue
            found = True
            filename = part.filename or filename
            content_type = part.headers.get("Content-Type", content_type)
            while True:
                chunk = await part.read_chunk(65536)
                if not chunk:
                    break
                audio_bytes.extend(chunk)
                if len(audio_bytes) > MAX_AUDIO_BYTES:
                    return web.json_response({"ok": False, "error": "audio_too_large"}, status=413)
            break

        if not found or len(audio_bytes) < 256:
            return web.json_response({"ok": False, "error": "empty_audio"}, status=400)

        ext = _ext_from_meta(filename, content_type)
        raw = bytes(audio_bytes)
        transcript = await transcribe_if_configured(raw, f"voice{ext}", content_type)
        item = self.store.add_message(
            channel_id=str(ch["channel_id"]),
            kind="voice",
            source="miniapp_voice",
            text=transcript,
            audio_bytes=raw,
            audio_ext=ext,
            audio_mime=content_type,
        )
        return web.json_response({"ok": True, "item": item, "transcribed": bool(transcript)})

    async def handle_me_audio(self, request: web.Request) -> web.StreamResponse:
        ch = self._authenticate_miniapp(request)
        msg_id = int(request.match_info["msg_id"])
        found = self.store.get_audio_file(str(ch["channel_id"]), msg_id)
        if not found:
            raise web.HTTPNotFound()
        path, mime = found
        return web.FileResponse(path, headers={"Content-Type": mime})

    async def handle_channel_messages(self, request: web.Request) -> web.Response:
        ch = self._authenticate_channel(request)
        try:
            after_seq = int(request.query.get("after", "0"))
        except ValueError:
            after_seq = 0
        try:
            wait_sec = max(0.0, min(25.0, float(request.query.get("wait", "0"))))
        except ValueError:
            wait_sec = 0.0
        include_replies = request.query.get("include_replies", "0") in ("1", "true", "yes")
        cid = str(ch["channel_id"])
        items = await self.store.wait_for_messages(
            cid,
            after_seq=after_seq,
            timeout_sec=wait_sec,
            include_replies=include_replies,
        )
        # Re-verify key wasn't rotated while long-polling.
        if self.store.get_channel_by_key(cid, self._extract_channel_key(request)) is None:
            raise web.HTTPForbidden(text='{"ok":false,"error":"key_rotated"}', content_type="application/json")
        next_after = max([after_seq] + [int(m["seq"]) for m in items])
        return web.json_response({"ok": True, "channel_id": cid, "after": next_after, "messages": items})

    async def handle_channel_audio(self, request: web.Request) -> web.StreamResponse:
        ch = self._authenticate_channel(request)
        msg_id = int(request.match_info["msg_id"])
        found = self.store.get_audio_file(str(ch["channel_id"]), msg_id)
        if not found:
            raise web.HTTPNotFound()
        path, mime = found
        return web.FileResponse(path, headers={"Content-Type": mime})

    async def handle_channel_reply(self, request: web.Request) -> web.Response:
        ch = self._authenticate_channel(request)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "invalid_json"}, status=400)
        text = str(body.get("text", "")).strip()
        if not text:
            return web.json_response({"ok": False, "error": "empty_text"}, status=400)
        cid = str(ch["channel_id"])
        item = self.store.add_message(channel_id=cid, kind="text", source="ai_reply", text=text[:MAX_TEXT_LEN], role="assistant")
        tg_sent = False
        tg_error = ""
        if self.bot:
            try:
                await self.bot.send_message(int(ch["chat_id"]), text[:4096])
                tg_sent = True
            except Exception as exc:
                tg_error = str(exc)
        return web.json_response({"ok": True, "item": item, "telegram_sent": tg_sent, "telegram_error": tg_error})

    async def handle_channel_reply_voice(self, request: web.Request) -> web.Response:
        """Accept voice reply audio from AI/PC and deliver it to user's Telegram chat + Mini App."""
        ch = self._authenticate_channel(request)
        reader = await request.multipart()
        audio_bytes = bytearray()
        caption = ""
        filename = "reply.ogg"
        content_type = "audio/ogg"
        found = False
        while True:
            part = await reader.next()
            if part is None:
                break
            if part.name == "caption" or part.name == "text":
                caption = (await part.text()).strip()[:1024]
                continue
            if part.name != "audio":
                continue
            found = True
            filename = part.filename or filename
            content_type = part.headers.get("Content-Type", content_type)
            while True:
                chunk = await part.read_chunk(65536)
                if not chunk:
                    break
                audio_bytes.extend(chunk)
                if len(audio_bytes) > MAX_AUDIO_BYTES:
                    return web.json_response({"ok": False, "error": "audio_too_large"}, status=413)
            break

        if not found or len(audio_bytes) < 256:
            return web.json_response({"ok": False, "error": "empty_audio"}, status=400)

        ext = _ext_from_meta(filename, content_type)
        raw = bytes(audio_bytes)
        cid = str(ch["channel_id"])
        item = self.store.add_message(
            channel_id=cid,
            kind="voice",
            source="ai_voice_reply",
            text=caption,
            role="assistant",
            audio_bytes=raw,
            audio_ext=ext,
            audio_mime=content_type,
        )
        tg_sent = False
        tg_error = ""
        if self.bot:
            try:
                await self.bot.send_voice(
                    int(ch["chat_id"]),
                    raw,
                    filename=f"reply{ext}",
                    mime=content_type,
                    caption=caption,
                )
                tg_sent = True
            except Exception as exc:
                tg_error = str(exc)
        return web.json_response({"ok": True, "item": item, "telegram_sent": tg_sent, "telegram_error": tg_error})

    async def handle_channel_delete_msg(self, request: web.Request) -> web.Response:
        ch = self._authenticate_channel(request)
        msg_id = int(request.match_info["msg_id"])
        deleted = self.store.delete_message(str(ch["channel_id"]), msg_id)
        return web.json_response({"ok": True, "deleted": deleted})

    async def handle_channel_clear(self, request: web.Request) -> web.Response:
        ch = self._authenticate_channel(request)
        count = self.store.clear_channel(str(ch["channel_id"]))
        return web.json_response({"ok": True, "deleted": count})


def create_relay_from_env() -> RelayApp:
    bot_token = os.environ.get("BOT_TOKEN", "").strip()
    if not bot_token:
        raise RuntimeError("BOT_TOKEN environment variable is required.")
    data_dir = Path(os.environ.get("DATA_DIR", str(BASE_DIR / "data")))
    ttl_sec = int(os.environ.get("MESSAGE_TTL_SEC", "86400"))
    store = RelayStore(db_path=data_dir / "relay.db", audio_dir=data_dir / "audio", ttl_sec=ttl_sec)
    public_url = os.environ.get("PUBLIC_URL", "") or os.environ.get("RENDER_EXTERNAL_URL", "")
    miniapp_url = os.environ.get("MINIAPP_URL", "") or public_url
    webhook_secret = os.environ.get("WEBHOOK_SECRET", "")
    bot_mode = os.environ.get("BOT_MODE", "webhook" if public_url.startswith("https://") else "polling")
    return RelayApp(
        bot_token=bot_token,
        store=store,
        public_url=public_url,
        miniapp_url=miniapp_url,
        webhook_secret=webhook_secret,
        bot_mode=bot_mode,
    )
