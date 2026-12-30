"""Multi-tenant SQLite store for Telegram Voice Relay channels and messages."""

from __future__ import annotations

import asyncio
import secrets
import sqlite3
import time
from pathlib import Path

from .auth import generate_channel_id, generate_secret_key


class RelayStore:
    """Isolated per-Telegram-user channel store with TTL pruning and long-poll wakeups."""

    def __init__(
        self,
        db_path: Path,
        audio_dir: Path,
        ttl_sec: int = 86400,
        max_messages_per_channel: int = 100,
    ) -> None:
        self.db_path = Path(db_path)
        self.audio_dir = Path(audio_dir)
        self.ttl_sec = int(ttl_sec)
        self.max_messages_per_channel = int(max_messages_per_channel)

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.audio_dir.mkdir(parents=True, exist_ok=True)

        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._init_schema()

        self._waiters: dict[str, set[asyncio.Event]] = {}

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS channels (
                tg_user_id INTEGER PRIMARY KEY,
                chat_id INTEGER NOT NULL,
                channel_id TEXT UNIQUE NOT NULL,
                secret_key TEXT NOT NULL,
                display_name TEXT NOT NULL DEFAULT '',
                username TEXT NOT NULL DEFAULT '',
                next_seq INTEGER NOT NULL DEFAULT 1,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_id TEXT NOT NULL,
                seq INTEGER NOT NULL,
                role TEXT NOT NULL DEFAULT 'user',
                kind TEXT NOT NULL,
                source TEXT NOT NULL,
                text TEXT NOT NULL DEFAULT '',
                audio_relpath TEXT,
                audio_mime TEXT,
                duration_sec REAL,
                created_at REAL NOT NULL,
                FOREIGN KEY (channel_id) REFERENCES channels(channel_id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_messages_channel_seq ON messages(channel_id, seq);
            CREATE INDEX IF NOT EXISTS idx_messages_created_at ON messages(created_at);
            """
        )
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def get_or_create_channel(
        self,
        tg_user_id: int,
        chat_id: int | None = None,
        display_name: str = "",
        username: str = "",
    ) -> dict:
        now = time.time()
        row = self._conn.execute(
            "SELECT * FROM channels WHERE tg_user_id = ?",
            (int(tg_user_id),),
        ).fetchone()
        if row is not None:
            new_chat_id = int(chat_id) if chat_id is not None else int(row["chat_id"])
            if new_chat_id != row["chat_id"] or (display_name and display_name != row["display_name"]) or (username and username != row["username"]):
                self._conn.execute(
                    "UPDATE channels SET chat_id = ?, display_name = ?, username = ?, updated_at = ? WHERE tg_user_id = ?",
                    (
                        new_chat_id,
                        display_name or row["display_name"],
                        username or row["username"],
                        now,
                        int(tg_user_id),
                    ),
                )
                self._conn.commit()
                row = self._conn.execute("SELECT * FROM channels WHERE tg_user_id = ?", (int(tg_user_id),)).fetchone()
            return dict(row)

        channel_id = generate_channel_id()
        while self._conn.execute("SELECT 1 FROM channels WHERE channel_id = ?", (channel_id,)).fetchone():
            channel_id = generate_channel_id()
        secret_key = generate_secret_key()
        cid = int(chat_id) if chat_id is not None else int(tg_user_id)
        self._conn.execute(
            """
            INSERT INTO channels (tg_user_id, chat_id, channel_id, secret_key, display_name, username, next_seq, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
            """,
            (int(tg_user_id), cid, channel_id, secret_key, display_name, username, now, now),
        )
        self._conn.commit()
        row = self._conn.execute("SELECT * FROM channels WHERE tg_user_id = ?", (int(tg_user_id),)).fetchone()
        return dict(row)

    def get_channel_by_key(self, channel_id: str, secret_key: str) -> dict | None:
        if not channel_id or not secret_key:
            return None
        row = self._conn.execute(
            "SELECT * FROM channels WHERE channel_id = ?",
            (channel_id.strip().upper(),),
        ).fetchone()
        if row is None:
            return None
        if not secrets.compare_digest(str(row["secret_key"]), str(secret_key)):
            return None
        return dict(row)

    def rotate_channel_key(self, tg_user_id: int) -> dict:
        ch = self.get_or_create_channel(tg_user_id)
        new_key = generate_secret_key()
        now = time.time()
        self._conn.execute(
            "UPDATE channels SET secret_key = ?, updated_at = ? WHERE tg_user_id = ?",
            (new_key, now, int(tg_user_id)),
        )
        self._conn.commit()
        row = self._conn.execute("SELECT * FROM channels WHERE tg_user_id = ?", (int(tg_user_id),)).fetchone()
        # Wake any waiting long-pollers so revoked sessions fail fast on next call.
        self._notify(ch["channel_id"])
        return dict(row)

    def _safe_unlink_audio(self, relpath: str | None) -> None:
        if not relpath:
            return
        full = (self.audio_dir / relpath).resolve()
        if self.audio_dir.resolve() in full.parents and full.exists():
            try:
                full.unlink()
            except OSError:
                pass

    def prune_expired(self) -> int:
        cutoff = time.time() - self.ttl_sec
        rows = self._conn.execute(
            "SELECT id, audio_relpath FROM messages WHERE created_at < ?",
            (cutoff,),
        ).fetchall()
        for row in rows:
            self._safe_unlink_audio(row["audio_relpath"])
        if rows:
            self._conn.execute("DELETE FROM messages WHERE created_at < ?", (cutoff,))
            self._conn.commit()
        return len(rows)

    def add_message(
        self,
        channel_id: str,
        kind: str,
        source: str,
        text: str = "",
        role: str = "user",
        audio_bytes: bytes | None = None,
        audio_ext: str = ".ogg",
        audio_mime: str | None = None,
        duration_sec: float | None = None,
    ) -> dict:
        now = time.time()
        ch_row = self._conn.execute(
            "SELECT next_seq FROM channels WHERE channel_id = ?",
            (channel_id,),
        ).fetchone()
        if ch_row is None:
            raise KeyError(f"channel_not_found:{channel_id}")
        seq = int(ch_row["next_seq"])

        relpath = None
        if audio_bytes:
            safe_ext = audio_ext if audio_ext in (".ogg", ".webm", ".m4a", ".mp4", ".wav", ".mp3", ".aac") else ".ogg"
            ch_dir = self.audio_dir / channel_id
            ch_dir.mkdir(parents=True, exist_ok=True)
            fname = f"{seq}_{secrets.token_hex(4)}{safe_ext}"
            full_path = (ch_dir / fname).resolve()
            if ch_dir.resolve() not in full_path.parents:
                raise ValueError("invalid_audio_path")
            full_path.write_bytes(audio_bytes)
            relpath = f"{channel_id}/{fname}"

        cur = self._conn.execute(
            """
            INSERT INTO messages (channel_id, seq, role, kind, source, text, audio_relpath, audio_mime, duration_sec, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (channel_id, seq, role, kind, source, text, relpath, audio_mime, duration_sec, now),
        )
        msg_id = int(cur.lastrowid)
        self._conn.execute(
            "UPDATE channels SET next_seq = ?, updated_at = ? WHERE channel_id = ?",
            (seq + 1, now, channel_id),
        )

        # Enforce per-channel message cap.
        old_rows = self._conn.execute(
            """
            SELECT id, audio_relpath FROM messages
            WHERE channel_id = ?
            ORDER BY seq DESC
            LIMIT -1 OFFSET ?
            """,
            (channel_id, self.max_messages_per_channel),
        ).fetchall()
        for old in old_rows:
            self._safe_unlink_audio(old["audio_relpath"])
            self._conn.execute("DELETE FROM messages WHERE id = ?", (old["id"],))
        self._conn.commit()

        self._notify(channel_id)
        return self._row_to_public(
            self._conn.execute("SELECT * FROM messages WHERE id = ?", (msg_id,)).fetchone()
        )

    def _row_to_public(self, row: sqlite3.Row) -> dict:
        return {
            "id": int(row["id"]),
            "channel_id": str(row["channel_id"]),
            "seq": int(row["seq"]),
            "role": str(row["role"]),
            "kind": str(row["kind"]),
            "source": str(row["source"]),
            "text": str(row["text"]),
            "has_audio": bool(row["audio_relpath"]),
            "audio_mime": row["audio_mime"],
            "duration_sec": row["duration_sec"],
            "created_at": float(row["created_at"]),
        }

    def list_messages(self, channel_id: str, after_seq: int = 0, limit: int = 50, include_replies: bool = True) -> list[dict]:
        self.prune_expired()
        if include_replies:
            rows = self._conn.execute(
                """
                SELECT * FROM messages
                WHERE channel_id = ? AND seq > ?
                ORDER BY seq ASC
                LIMIT ?
                """,
                (channel_id, int(after_seq), max(1, min(200, int(limit)))),
            ).fetchall()
        else:
            rows = self._conn.execute(
                """
                SELECT * FROM messages
                WHERE channel_id = ? AND seq > ? AND role = 'user'
                ORDER BY seq ASC
                LIMIT ?
                """,
                (channel_id, int(after_seq), max(1, min(200, int(limit)))),
            ).fetchall()
        return [self._row_to_public(r) for r in rows]

    def get_audio_file(self, channel_id: str, msg_id: int) -> tuple[Path, str] | None:
        row = self._conn.execute(
            "SELECT audio_relpath, audio_mime FROM messages WHERE id = ? AND channel_id = ?",
            (int(msg_id), channel_id),
        ).fetchone()
        if row is None or not row["audio_relpath"]:
            return None
        full = (self.audio_dir / str(row["audio_relpath"])).resolve()
        if self.audio_dir.resolve() not in full.parents or not full.exists():
            return None
        mime = str(row["audio_mime"] or "audio/ogg")
        return full, mime

    def delete_message(self, channel_id: str, msg_id: int) -> bool:
        row = self._conn.execute(
            "SELECT audio_relpath FROM messages WHERE id = ? AND channel_id = ?",
            (int(msg_id), channel_id),
        ).fetchone()
        if row is None:
            return False
        self._safe_unlink_audio(row["audio_relpath"])
        self._conn.execute("DELETE FROM messages WHERE id = ? AND channel_id = ?", (int(msg_id), channel_id))
        self._conn.commit()
        return True

    def clear_channel(self, channel_id: str) -> int:
        rows = self._conn.execute(
            "SELECT audio_relpath FROM messages WHERE channel_id = ?",
            (channel_id,),
        ).fetchall()
        for row in rows:
            self._safe_unlink_audio(row["audio_relpath"])
        self._conn.execute("DELETE FROM messages WHERE channel_id = ?", (channel_id,))
        self._conn.commit()
        return len(rows)

    def _notify(self, channel_id: str) -> None:
        waiters = self._waiters.get(channel_id)
        if not waiters:
            return
        for evt in list(waiters):
            evt.set()

    async def wait_for_messages(
        self,
        channel_id: str,
        after_seq: int = 0,
        timeout_sec: float = 0.0,
        include_replies: bool = False,
    ) -> list[dict]:
        items = self.list_messages(channel_id, after_seq=after_seq, include_replies=include_replies)
        if items or timeout_sec <= 0:
            return items

        evt = asyncio.Event()
        bucket = self._waiters.setdefault(channel_id, set())
        bucket.add(evt)
        try:
            try:
                await asyncio.wait_for(evt.wait(), timeout=min(30.0, float(timeout_sec)))
            except asyncio.TimeoutError:
                pass
        finally:
            bucket.discard(evt)
            if not bucket:
                self._waiters.pop(channel_id, None)

        return self.list_messages(channel_id, after_seq=after_seq, include_replies=include_replies)
