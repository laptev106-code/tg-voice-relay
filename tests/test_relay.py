"""Comprehensive multi-user security & integration tests for tg-voice-relay."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path

from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from server.app import RelayApp
from server.auth import verify_telegram_init_data
from server.store import RelayStore

BOT_TOKEN = "999999:TEST_BOT_TOKEN_FOR_UNIT_TESTS"


def make_init_data(user_id: int, first_name: str, username: str, bot_token: str = BOT_TOKEN, auth_date: int | None = None) -> str:
    ad = str(int(time.time()) if auth_date is None else auth_date)
    user_json = json.dumps({"id": user_id, "first_name": first_name, "username": username, "language_code": "ru"}, separators=(",", ":"))
    fields = {"auth_date": ad, "query_id": "AAEtest123", "user": user_json}
    data_check_string = "\n".join(f"{k}={fields[k]}" for k in sorted(fields.keys()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    sig = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    fields["hash"] = sig
    return urllib.parse.urlencode(fields)


class MockBot:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str, dict | None]] = []
        self.voices: list[tuple[int, int, str]] = []

    async def send_message(self, chat_id: int, text: str, reply_markup=None):
        self.sent.append((chat_id, text, reply_markup))
        return {"message_id": len(self.sent)}

    async def send_voice(self, chat_id: int, audio_bytes: bytes, filename: str = "reply.ogg", mime: str = "audio/ogg", caption: str = ""):  # noqa: ARG002
        self.voices.append((chat_id, len(audio_bytes), caption))
        return {"message_id": len(self.voices)}

    async def download_file_by_id(self, file_id: str, max_bytes: int = 10_000_000):  # noqa: ARG002
        return b"OggS" + b"\x00" * 512 + file_id.encode("utf-8"), f"voice/{file_id}.oga"

    async def close(self):
        return None


async def run_all_tests() -> None:
    # 1. HMAC verification tests
    good = make_init_data(101, "Ivan", "ivan")
    u = verify_telegram_init_data(good, BOT_TOKEN)
    assert u["id"] == 101 and u["username"] == "ivan"

    for label, bad_data, tok in [
        ("tampered", good + "x", BOT_TOKEN),
        ("wrong_bot", good, "111111:OTHER_BOT"),
        ("expired", make_init_data(101, "Ivan", "ivan", auth_date=int(time.time()) - 99999), BOT_TOKEN),
    ]:
        try:
            verify_telegram_init_data(bad_data, tok)
            raise AssertionError(f"Expected failure for {label}")
        except ValueError:
            pass
    print("[PASS] initData HMAC-SHA256 verification")

    with tempfile.TemporaryDirectory() as tmp:
        td = Path(tmp)
        store = RelayStore(td / "relay.db", td / "audio", ttl_sec=3600)
        mock_bot = MockBot()
        relay = RelayApp(
            bot_token=BOT_TOKEN,
            store=store,
            bot_client=mock_bot,
            public_url="https://relay.example.test",
            miniapp_url="https://pages.example.test/tg-voice-relay/",
            webhook_secret="wh_secret_123",
            bot_mode="none",
        )
        init_a = make_init_data(111, "Alice", "alice")
        init_b = make_init_data(222, "Bob", "bob")

        async with TestClient(TestServer(relay.app)) as client:
            # 2. Static Mini App + healthz
            r = await client.get("/healthz")
            assert r.status == 200
            r = await client.get("/")
            assert r.status == 200 and "Голос → ИИ" in (await r.text())

            # 3. Unauthenticated Mini App call rejected
            r = await client.get("/api/v1/me")
            assert r.status == 401

            # 4. Multi-user distinct channels
            ra = await (await client.get("/api/v1/me", headers={"X-Telegram-Init-Data": init_a})).json()
            rb = await (await client.get("/api/v1/me", headers={"X-Telegram-Init-Data": init_b})).json()
            ch_a, key_a = ra["channel"]["channel_id"], ra["channel"]["secret_key"]
            ch_b, key_b = rb["channel"]["channel_id"], rb["channel"]["secret_key"]
            assert ch_a != ch_b and key_a != key_b
            print(f"[PASS] Multi-user isolated channels: {ch_a} vs {ch_b}")

            # 5. Cross-user access blocked!
            r = await client.get(f"/api/v1/channel/{ch_b}/messages", headers={"Authorization": f"Bearer {key_a}"})
            assert r.status == 403
            r = await client.post(f"/api/v1/channel/{ch_b}/reply", headers={"Authorization": f"Bearer {key_a}"}, json={"text": "hack"})
            assert r.status == 403
            r = await client.delete(f"/api/v1/channel/{ch_b}/messages", headers={"Authorization": f"Bearer {key_a}"})
            assert r.status == 403
            print("[PASS] Cross-user channel isolation enforced (403)")

            # 6. Voice upload in Mini App + binary download by AI
            fd = FormData()
            fd.add_field("audio", b"OggS" + b"\x11" * 400, filename="note.ogg", content_type="audio/ogg")
            rv = await client.post("/api/v1/me/voice", headers={"X-Telegram-Init-Data": init_a}, data=fd)
            assert rv.status == 200
            vjson = await rv.json()
            msg_id = vjson["item"]["id"]
            assert vjson["item"]["has_audio"] is True

            # Bob cannot download Alice's audio
            rb_audio = await client.get(f"/api/v1/channel/{ch_a}/audio/{msg_id}", headers={"Authorization": f"Bearer {key_b}"})
            assert rb_audio.status == 403
            # Alice's AI downloads exact bytes
            ra_audio = await client.get(f"/api/v1/channel/{ch_a}/audio/{msg_id}", headers={"Authorization": f"Bearer {key_a}"})
            assert ra_audio.status == 200
            assert len(await ra_audio.read()) == 404
            print("[PASS] Voice upload + isolated binary download")

            # 7. Webhook secret protection
            rw_bad = await client.post("/telegram/webhook", json={"message": {}})
            assert rw_bad.status == 403
            rw_ok = await client.post(
                "/telegram/webhook",
                headers={"X-Telegram-Bot-Api-Secret-Token": "wh_secret_123"},
                json={"message": {"from": {"id": 111, "first_name": "Alice", "username": "alice"}, "chat": {"id": 111}, "text": "/start"}},
            )
            assert rw_ok.status == 200
            await asyncio.sleep(0.05)
            assert any(chat_id == 111 and ch_a in txt for chat_id, txt, _ in mock_bot.sent)
            print("[PASS] Webhook secret + /start bot handler")

            # 8. Long-poll instant wakeup from Telegram voice message
            async def send_delayed_tg_voice():
                await asyncio.sleep(0.15)
                await relay.process_telegram_update({
                    "message": {
                        "from": {"id": 111, "first_name": "Alice", "username": "alice"},
                        "chat": {"id": 111},
                        "voice": {"file_id": "FILE123", "duration": 4, "mime_type": "audio/ogg"},
                    }
                })

            t0 = time.monotonic()
            sender = asyncio.create_task(send_delayed_tg_voice())
            lp = await client.get(f"/api/v1/channel/{ch_a}/messages?after=1&wait=5", headers={"Authorization": f"Bearer {key_a}"})
            elapsed = time.monotonic() - t0
            await sender
            lp_json = await lp.json()
            assert lp.status == 200 and len(lp_json["messages"]) == 1
            assert elapsed < 2.0, f"Long-poll did not wake up quickly: {elapsed}s"
            print(f"[PASS] Instant long-poll wakeup ({elapsed:.2f}s)")

            # 9. AI reply routes strictly to Alice's Telegram chat
            rr = await client.post(
                f"/api/v1/channel/{ch_a}/reply",
                headers={"Authorization": f"Bearer {key_a}"},
                json={"text": "Принято, выполняю"},
            )
            rr_json = await rr.json()
            assert rr.status == 200 and rr_json["telegram_sent"] is True
            assert mock_bot.sent[-1][0] == 111 and mock_bot.sent[-1][1] == "Принято, выполняю"
            print("[PASS] AI reply routed back to user Telegram chat")

            # 9b. AI voice reply (PC -> Phone) routes to Alice and is blocked for Bob
            vfd_bad = FormData()
            vfd_bad.add_field("audio", b"OggS" + b"\x22" * 400, filename="reply.ogg", content_type="audio/ogg")
            rv_bad = await client.post(f"/api/v1/channel/{ch_a}/reply-voice", headers={"Authorization": f"Bearer {key_b}"}, data=vfd_bad)
            assert rv_bad.status == 403

            vfd = FormData()
            vfd.add_field("caption", "Голосовой ответ")
            vfd.add_field("audio", b"OggS" + b"\x22" * 400, filename="reply.ogg", content_type="audio/ogg")
            rv_ok = await client.post(f"/api/v1/channel/{ch_a}/reply-voice", headers={"Authorization": f"Bearer {key_a}"}, data=vfd)
            rv_json = await rv_ok.json()
            assert rv_ok.status == 200 and rv_json["telegram_sent"] is True
            assert mock_bot.voices[-1] == (111, 404, "Голосовой ответ")
            # Mini App owner can fetch assistant voice clip
            ma_audio = await client.get(f"/api/v1/me/audio/{rv_json['item']['id']}", headers={"X-Telegram-Init-Data": init_a})
            assert ma_audio.status == 200 and len(await ma_audio.read()) == 404
            print("[PASS] AI voice reply (PC -> Phone TG + Mini App) isolated & verified")

            # 10. Key rotation immediately invalidates old key
            rot = await (await client.post("/api/v1/me/rotate-key", headers={"X-Telegram-Init-Data": init_a})).json()
            new_key_a = rot["channel"]["secret_key"]
            assert new_key_a != key_a
            old_try = await client.get(f"/api/v1/channel/{ch_a}/messages", headers={"Authorization": f"Bearer {key_a}"})
            assert old_try.status == 403
            new_try = await client.get(f"/api/v1/channel/{ch_a}/messages", headers={"Authorization": f"Bearer {new_key_a}"})
            assert new_try.status == 200
            print("[PASS] Secret key rotation revokes old key immediately")

            # 11. Clear removes rows and audio files
            clr = await (await client.post("/api/v1/me/clear", headers={"X-Telegram-Init-Data": init_a})).json()
            assert clr["deleted"] >= 2
            remaining = store.list_messages(ch_a, after_seq=0, include_replies=True)
            assert remaining == []
            assert not list((td / "audio" / ch_a).glob("*"))
            print("[PASS] Channel clear removes DB records and audio files")

        store.close()
    print("\nALL 12 TG VOICE RELAY TESTS PASSED")


if __name__ == "__main__":
    asyncio.run(run_all_tests())
