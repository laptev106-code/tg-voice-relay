"""Telegram WebApp initData HMAC-SHA256 verification and channel credential helpers."""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
import urllib.parse

CODE_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"  # No 0/O/1/I ambiguity


def generate_channel_id() -> str:
    part1 = "".join(secrets.choice(CODE_ALPHABET) for _ in range(4))
    part2 = "".join(secrets.choice(CODE_ALPHABET) for _ in range(4))
    return f"VB-{part1}-{part2}"


def generate_secret_key() -> str:
    return secrets.token_urlsafe(24)


def verify_telegram_init_data(
    init_data: str,
    bot_token: str,
    max_age_sec: int = 86400,
    now_ts: int | None = None,
) -> dict:
    """Validate Telegram WebApp initData using official HMAC-SHA256 algorithm.

    Returns parsed user dictionary (must contain integer 'id') or raises ValueError.
    """
    if not init_data or not bot_token:
        raise ValueError("missing_init_data_or_token")

    pairs = urllib.parse.parse_qsl(init_data, keep_blank_values=True, strict_parsing=False)
    data: dict[str, str] = {}
    for key, value in pairs:
        data[key] = value

    received_hash = data.pop("hash", "")
    if not received_hash:
        raise ValueError("missing_hash")

    data_check_string = "\n".join(f"{k}={data[k]}" for k in sorted(data.keys()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    expected_hash = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()

    if not hmac.compare_digest(expected_hash, received_hash.lower()):
        raise ValueError("invalid_signature")

    auth_date_raw = data.get("auth_date", "")
    try:
        auth_date = int(auth_date_raw)
    except ValueError as exc:
        raise ValueError("invalid_auth_date") from exc

    now = int(time.time()) if now_ts is None else int(now_ts)
    if max_age_sec > 0 and (now - auth_date > max_age_sec or auth_date - now > 300):
        raise ValueError("expired_init_data")

    user_raw = data.get("user", "")
    if not user_raw:
        raise ValueError("missing_user")
    try:
        user = json.loads(user_raw)
    except json.JSONDecodeError as exc:
        raise ValueError("invalid_user_json") from exc

    if not isinstance(user, dict) or not isinstance(user.get("id"), int):
        raise ValueError("invalid_user_id")

    return {
        "id": user["id"],
        "first_name": str(user.get("first_name", "")),
        "username": str(user.get("username", "")),
        "language_code": str(user.get("language_code", "ru")),
    }
