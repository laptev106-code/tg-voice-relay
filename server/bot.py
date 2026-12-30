"""Minimal async Telegram Bot API client using pure aiohttp."""

from __future__ import annotations

import logging
from typing import Any

import aiohttp

log = logging.getLogger("tg_voice_relay.bot")


class TelegramBotClient:
    def __init__(self, token: str, session: aiohttp.ClientSession | None = None) -> None:
        self.token = token.strip()
        self._base = f"https://api.telegram.org/bot{self.token}"
        self._file_base = f"https://api.telegram.org/file/bot{self.token}"
        self._session = session
        self._owns_session = False

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=40))
            self._owns_session = True
        return self._session

    async def close(self) -> None:
        if self._owns_session and self._session and not self._session.closed:
            await self._session.close()

    async def call(self, method: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        sess = await self._get_session()
        url = f"{self._base}/{method}"
        async with sess.post(url, json=payload or {}) as resp:
            data = await resp.json()
            if not data.get("ok"):
                raise RuntimeError(f"Telegram API {method} failed: {data}")
            return data

    async def get_me(self) -> dict[str, Any]:
        return (await self.call("getMe"))["result"]

    async def set_webhook(self, url: str, secret_token: str) -> None:
        await self.call(
            "setWebhook",
            {
                "url": url,
                "secret_token": secret_token,
                "allowed_updates": ["message"],
                "drop_pending_updates": False,
            },
        )

    async def delete_webhook(self) -> None:
        await self.call("deleteWebhook", {"drop_pending_updates": False})

    async def set_menu_button(self, miniapp_url: str, text: str = "Голос → ИИ") -> None:
        await self.call(
            "setChatMenuButton",
            {
                "menu_button": {
                    "type": "web_app",
                    "text": text,
                    "web_app": {"url": miniapp_url},
                }
            },
        )

    async def send_message(
        self,
        chat_id: int,
        text: str,
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"chat_id": int(chat_id), "text": text[:4096]}
        if reply_markup:
            payload["reply_markup"] = reply_markup
        return (await self.call("sendMessage", payload))["result"]

    async def send_voice(
        self,
        chat_id: int,
        audio_bytes: bytes,
        filename: str = "reply.ogg",
        mime: str = "audio/ogg",
        caption: str = "",
    ) -> dict[str, Any]:
        sess = await self._get_session()
        form = aiohttp.FormData()
        form.add_field("chat_id", str(int(chat_id)))
        if caption:
            form.add_field("caption", caption[:1024])
        form.add_field("voice", audio_bytes, filename=filename, content_type=mime or "audio/ogg")
        url = f"{self._base}/sendVoice"
        async with sess.post(url, data=form) as resp:
            data = await resp.json()
            if not data.get("ok"):
                raise RuntimeError(f"Telegram API sendVoice failed: {data}")
            return data["result"]

    async def get_updates(self, offset: int = 0, timeout: int = 25) -> list[dict[str, Any]]:
        payload = {"offset": int(offset), "timeout": int(timeout), "allowed_updates": ["message"]}
        return (await self.call("getUpdates", payload)).get("result", [])

    async def download_file_by_id(self, file_id: str, max_bytes: int = 12 * 1024 * 1024) -> tuple[bytes, str]:
        res = (await self.call("getFile", {"file_id": file_id}))["result"]
        file_path = str(res["file_path"])
        sess = await self._get_session()
        url = f"{self._file_base}/{file_path}"
        async with sess.get(url) as resp:
            resp.raise_for_status()
            buf = bytearray()
            async for chunk in resp.content.iter_chunked(65536):
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    raise ValueError("telegram_file_too_large")
            return bytes(buf), file_path
