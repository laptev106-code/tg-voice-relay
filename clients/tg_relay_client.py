"""Universal client for any user or AI agent to connect to a Telegram Voice Relay channel."""

from __future__ import annotations

import argparse
import asyncio
import json
import mimetypes
import secrets
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

try:
    import numpy as np
    from faster_whisper import WhisperModel
except ImportError:
    np = None
    WhisperModel = None


def _http_json(url: str, method: str = "GET", key: str = "", body: dict | None = None, timeout: int = 35) -> dict:
    headers = {"User-Agent": "tg-voice-relay-client/1.0"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _download_file(url: str, key: str, dest: Path, timeout: int = 30) -> None:
    headers = {"User-Agent": "tg-voice-relay-client/1.0"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        dest.write_bytes(resp.read())


def _upload_voice_reply(url: str, key: str, audio_path: Path, caption: str = "", timeout: int = 40) -> dict:
    boundary = f"----tgvr{secrets.token_hex(8)}"
    mime = mimetypes.guess_type(audio_path.name)[0] or "audio/ogg"
    if audio_path.suffix.lower() == ".ogg":
        mime = "audio/ogg"
    parts = bytearray()
    if caption:
        parts.extend(f"--{boundary}\r\n".encode("utf-8"))
        parts.extend(b'Content-Disposition: form-data; name="caption"\r\n\r\n')
        parts.extend(caption.encode("utf-8") + b"\r\n")
    parts.extend(f"--{boundary}\r\n".encode("utf-8"))
    parts.extend(f'Content-Disposition: form-data; name="audio"; filename="{audio_path.name}"\r\n'.encode("utf-8"))
    parts.extend(f"Content-Type: {mime}\r\n\r\n".encode("utf-8"))
    parts.extend(audio_path.read_bytes() + b"\r\n")
    parts.extend(f"--{boundary}--\r\n".encode("utf-8"))
    req = urllib.request.Request(
        url,
        data=bytes(parts),
        headers={
            "User-Agent": "tg-voice-relay-client/1.0",
            "Authorization": f"Bearer {key}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _synthesize_ogg_opus(text: str, out_ogg: Path, voice: str = "ru-RU-DmitryNeural") -> bool:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return False
    try:
        import edge_tts
    except ImportError:
        return False
    with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tf:
        mp3_path = Path(tf.name)
    try:
        asyncio.run(edge_tts.Communicate(text, voice).save(str(mp3_path)))
        proc = subprocess.run(
            [ffmpeg, "-nostdin", "-loglevel", "error", "-y", "-i", str(mp3_path), "-ac", "1", "-ar", "48000", "-c:a", "libopus", "-b:a", "32k", str(out_ogg)],
            capture_output=True,
            timeout=60,
            check=False,
        )
        return proc.returncode == 0 and out_ogg.exists() and out_ogg.stat().st_size > 256
    finally:
        mp3_path.unlink(missing_ok=True)


def _transcribe_local(audio_path: Path, model_obj, language: str) -> str:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or model_obj is None or np is None:
        return ""
    proc = subprocess.run(
        [ffmpeg, "-nostdin", "-loglevel", "error", "-i", str(audio_path), "-ac", "1", "-ar", "16000", "-f", "f32le", "pipe:1"],
        capture_output=True,
        timeout=60,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout:
        return ""
    audio = np.frombuffer(proc.stdout, dtype="<f4").copy()
    lang = None if language == "auto" else language
    segments, _ = model_obj.transcribe(audio, language=lang, beam_size=1, vad_filter=True)
    return " ".join(s.text.strip() for s in segments if s.text.strip()).strip()


def main() -> int:
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="Connect to a personal Telegram Voice Relay channel")
    parser.add_argument("--url", required=True, help="Relay base URL, e.g. https://your-relay.onrender.com")
    parser.add_argument("--channel", required=True, help="Channel ID, e.g. VB-4K9M-X2")
    parser.add_argument("--key", required=True, help="Channel secret key from Mini App")
    parser.add_argument("--reply", help="Send a text reply message straight to the user's Telegram chat and exit")
    parser.add_argument("--speak-reply", help="Synthesize Russian voice reply (edge-tts -> OGG Opus) and send to Telegram chat")
    parser.add_argument("--reply-voice-file", help="Send an existing audio file (.ogg/.mp3/.wav) as voice reply to Telegram chat")
    parser.add_argument("--voice", default="ru-RU-DmitryNeural", help="TTS voice for --speak-reply")
    parser.add_argument("--once", action="store_true", help="Fetch pending messages once and exit")
    parser.add_argument("--after", type=int, default=0, help="Fetch messages with seq > after")
    parser.add_argument("--wait", type=int, default=20, help="Long-poll timeout seconds")
    parser.add_argument("--transcribe", action="store_true", help="Transcribe voice messages locally via faster-whisper")
    parser.add_argument("--whisper-model", default="base", help="Local faster-whisper model (tiny/base/small)")
    parser.add_argument("--language", default="ru", help="Language code for local Whisper (ru/en/auto)")
    parser.add_argument("--out", help="Append received JSONL messages to this file")
    parser.add_argument("--ack-delete", action="store_true", help="Delete messages from relay right after reading")
    args = parser.parse_args()

    base = args.url.rstrip("/")
    cid = args.channel.strip().upper()
    key = args.key.strip()

    if args.reply:
        out = _http_json(f"{base}/api/v1/channel/{cid}/reply", method="POST", key=key, body={"text": args.reply})
        print(json.dumps(out, ensure_ascii=False))
        return 0

    if args.reply_voice_file:
        out = _upload_voice_reply(f"{base}/api/v1/channel/{cid}/reply-voice", key, Path(args.reply_voice_file), caption=args.speak_reply or "")
        print(json.dumps(out, ensure_ascii=False))
        return 0

    if args.speak_reply:
        with tempfile.NamedTemporaryFile(suffix=".ogg", delete=False) as tf:
            ogg_path = Path(tf.name)
        try:
            if not _synthesize_ogg_opus(args.speak_reply, ogg_path, voice=args.voice):
                print("[!] Для голосовой отправки нужны edge-tts и ffmpeg.", file=sys.stderr)
                return 1
            out = _upload_voice_reply(f"{base}/api/v1/channel/{cid}/reply-voice", key, ogg_path, caption=args.speak_reply[:200])
            print(json.dumps(out, ensure_ascii=False))
            return 0
        finally:
            ogg_path.unlink(missing_ok=True)

    model_obj = None
    if args.transcribe:
        if WhisperModel is None or shutil.which("ffmpeg") is None:
            print("[!] Для локальной расшифровки нужны faster-whisper и ffmpeg.", file=sys.stderr)
        else:
            print(f"[client] Загружаю локальную модель Whisper ({args.whisper_model})...", file=sys.stderr)
            model_obj = WhisperModel(args.whisper_model, device="cpu", compute_type="int8")

    out_path = Path(args.out) if args.out else None
    after = args.after
    print(f"[client] Подключён к каналу {cid} ({base})", file=sys.stderr)

    while True:
        try:
            q = urllib.parse.urlencode({"after": after, "wait": 0 if args.once else args.wait})
            data = _http_json(f"{base}/api/v1/channel/{cid}/messages?{q}", key=key, timeout=max(35, args.wait + 15))
        except urllib.error.HTTPError as exc:
            print(f"[client] HTTP {exc.code}: {exc.read().decode('utf-8', errors='replace')}", file=sys.stderr)
            return 1
        except KeyboardInterrupt:
            return 0
        except Exception as exc:
            print(f"[client] Ошибка связи: {exc}", file=sys.stderr)
            if args.once:
                return 1
            continue

        messages = data.get("messages") or []
        for msg in messages:
            after = max(after, int(msg.get("seq", after)))
            if msg.get("has_audio") and not msg.get("text") and model_obj is not None:
                with tempfile.NamedTemporaryFile(suffix=".ogg", delete=False) as tf:
                    tmp = Path(tf.name)
                try:
                    _download_file(f"{base}/api/v1/channel/{cid}/audio/{msg['id']}", key, tmp)
                    transcript = _transcribe_local(tmp, model_obj, args.language)
                    if transcript:
                        msg["text"] = transcript
                        msg["transcribed_by"] = "local_whisper"
                finally:
                    tmp.unlink(missing_ok=True)

            line = json.dumps(
                {
                    "received_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
                    **msg,
                },
                ensure_ascii=False,
            )
            print(line, flush=True)
            if out_path is not None:
                out_path.parent.mkdir(parents=True, exist_ok=True)
                with out_path.open("a", encoding="utf-8") as fh:
                    fh.write(line + "\n")

            if args.ack_delete:
                try:
                    _http_json(f"{base}/api/v1/channel/{cid}/messages/{msg['id']}", method="DELETE", key=key)
                except Exception:
                    pass

        if args.once:
            return 0


if __name__ == "__main__":
    raise SystemExit(main())
