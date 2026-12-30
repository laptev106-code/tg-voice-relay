"""Optional cloud speech-to-text helper (Groq Whisper / OpenAI Whisper)."""

from __future__ import annotations

import logging
import os

import aiohttp

log = logging.getLogger("tg_voice_relay.stt")


async def transcribe_if_configured(audio_bytes: bytes, filename: str, mime: str, language: str = "ru") -> str:
    """Transcribe audio via GROQ_API_KEY or OPENAI_API_KEY if set on relay host.

    Returns empty string if no API key is configured (raw audio stays downloadable
    for the user's own AI / local faster-whisper client).
    """
    groq_key = os.environ.get("GROQ_API_KEY", "").strip()
    openai_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if groq_key:
        endpoint = "https://api.groq.com/openai/v1/audio/transcriptions"
        model = os.environ.get("GROQ_WHISPER_MODEL", "whisper-large-v3-turbo")
        key = groq_key
    elif openai_key:
        endpoint = "https://api.openai.com/v1/audio/transcriptions"
        model = os.environ.get("OPENAI_WHISPER_MODEL", "whisper-1")
        key = openai_key
    else:
        return ""

    form = aiohttp.FormData()
    form.add_field("model", model)
    if language and language != "auto":
        form.add_field("language", language)
    form.add_field("file", audio_bytes, filename=filename, content_type=mime or "audio/ogg")

    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=45)) as sess:
            async with sess.post(endpoint, data=form, headers={"Authorization": f"Bearer {key}"}) as resp:
                if resp.status != 200:
                    log.warning("STT HTTP %s: %s", resp.status, (await resp.text())[:200])
                    return ""
                data = await resp.json()
                return str(data.get("text", "")).strip()
    except Exception as exc:
        log.warning("STT error: %s", exc)
        return ""
