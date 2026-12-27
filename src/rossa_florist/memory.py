from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import time
from typing import Any

from rossa_florist.domain import ChatMessage, DealState, ListingContext


class SessionStore:
    """Deep SQLite persistence module for multi-day chat memory, vision cache, and human-takeover locks."""

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS chat_sessions (
                    chat_id TEXT PRIMARY KEY,
                    customer_name TEXT NOT NULL DEFAULT '',
                    deal_json TEXT NOT NULL DEFAULT '{}',
                    listing_json TEXT NOT NULL DEFAULT '{}',
                    last_bot_reply_ts INTEGER NOT NULL DEFAULT 0,
                    human_paused_until_ts INTEGER NOT NULL DEFAULT 0,
                    updated_ts INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS chat_messages (
                    msg_id TEXT PRIMARY KEY,
                    chat_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    text TEXT NOT NULL DEFAULT '',
                    image_urls_json TEXT NOT NULL DEFAULT '[]',
                    image_vision_note TEXT NOT NULL DEFAULT '',
                    is_bot_sent INTEGER NOT NULL DEFAULT 0,
                    created_ts INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_messages_chat_ts ON chat_messages(chat_id, created_ts);

                CREATE TABLE IF NOT EXISTS vision_cache (
                    image_url TEXT PRIMARY KEY,
                    vision_note TEXT NOT NULL,
                    created_ts INTEGER NOT NULL DEFAULT 0
                );
                """
            )

    def ensure_session(
        self,
        chat_id: str,
        customer_name: str = "",
        listing: ListingContext | None = None,
    ) -> None:
        now_ts = int(time.time())
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM chat_sessions WHERE chat_id = ?", (chat_id,)).fetchone()
            if row is None:
                conn.execute(
                    """
                    INSERT INTO chat_sessions(chat_id, customer_name, deal_json, listing_json, updated_ts)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        chat_id,
                        customer_name,
                        DealState().model_dump_json(),
                        (listing or ListingContext()).model_dump_json(),
                        now_ts,
                    ),
                )
            else:
                new_name = customer_name or row["customer_name"]
                old_listing_raw = row["listing_json"] or "{}"
                new_listing_raw = listing.model_dump_json() if listing and listing.title else old_listing_raw
                new_deal_raw = row["deal_json"] or "{}"
                # Reset old bouquet/price when buyer switches to a different Avito listing item_id (keep repeat flag)
                if listing and listing.item_id is not None:
                    try:
                        old_id = json.loads(old_listing_raw).get("item_id")
                        if old_id is not None and str(old_id) != str(listing.item_id):
                            old_deal = DealState.model_validate_json(new_deal_raw)
                            new_deal_raw = DealState(is_repeat_customer=old_deal.is_repeat_customer).model_dump_json()
                    except Exception:
                        pass
                conn.execute(
                    """
                    UPDATE chat_sessions
                    SET customer_name = ?, listing_json = ?, deal_json = ?, updated_ts = ?
                    WHERE chat_id = ?
                    """,
                    (new_name, new_listing_raw, new_deal_raw, now_ts, chat_id),
                )

    def ingest_avito_messages(
        self,
        chat_id: str,
        raw_messages: list[dict[str, Any]],
        shop_user_id: int,
        human_pause_seconds: int = 12 * 3600,
        now_ts: int | None = None,
    ) -> bool:
        """Store chronological messages, strip Avito 'system' banners, and detect human florist takeover.

        Returns True if an unrecorded outgoing human message was detected within human_pause_seconds.
        """
        now = now_ts if now_ts is not None else int(time.time())
        human_detected = False

        with self._connect() as conn:
            existing_bot_ids = {
                r["msg_id"]
                for r in conn.execute(
                    "SELECT msg_id FROM chat_messages WHERE chat_id = ? AND is_bot_sent = 1",
                    (chat_id,),
                ).fetchall()
            }

            for raw in raw_messages:
                m_type = str(raw.get("type") or "text")
                # Filter out Avito system security banners so they never pollute LLM history
                if m_type == "system":
                    continue

                msg_id = str(raw.get("id") or "")
                if not msg_id:
                    continue

                author_id = int(raw.get("author_id") or 0)
                role = "florist" if author_id == shop_user_id else "customer"
                created_ts = int(raw.get("created") or now)
                content = raw.get("content") or {}
                text = str(content.get("text") or "").strip()
                if text.startswith("[Системное сообщение]"):
                    continue

                img_urls: list[str] = []
                if m_type == "image" and isinstance(content.get("image"), dict):
                    sizes = content["image"].get("sizes") or {}
                    if isinstance(sizes, dict) and sizes:
                        def _area(kv: tuple[str, Any]) -> int:
                            parts = str(kv[0]).lower().split("x")
                            return int(parts[0]) * int(parts[1]) if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit() else 0
                        best_url = max(sizes.items(), key=_area)[1]
                        img_urls.append(str(best_url))
                elif not text and m_type == "location":
                    text = "[Геолокация клиента]"
                elif not text and m_type == "voice":
                    text = "[Голосовое сообщение клиента]"
                elif not text and m_type not in ("text", "image"):
                    text = f"[Вложение клиента: {m_type}]"

                is_bot = 1 if msg_id in existing_bot_ids else 0
                if role == "florist" and not is_bot and (now - created_ts) <= human_pause_seconds:
                    human_detected = True
                    pause_until = max(now + human_pause_seconds, created_ts + human_pause_seconds)
                    conn.execute(
                        "UPDATE chat_sessions SET human_paused_until_ts = MAX(human_paused_until_ts, ?) WHERE chat_id = ?",
                        (pause_until, chat_id),
                    )

                conn.execute(
                    """
                    INSERT INTO chat_messages(msg_id, chat_id, role, text, image_urls_json, is_bot_sent, created_ts)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(msg_id) DO UPDATE SET
                        text = CASE WHEN excluded.text != '' THEN excluded.text ELSE chat_messages.text END
                    """,
                    (msg_id, chat_id, role, text, json.dumps(img_urls), is_bot, created_ts),
                )

        return human_detected

    def is_paused_for_human(self, chat_id: str, now_ts: int | None = None) -> bool:
        now = now_ts if now_ts is not None else int(time.time())
        with self._connect() as conn:
            row = conn.execute(
                "SELECT human_paused_until_ts FROM chat_sessions WHERE chat_id = ?",
                (chat_id,),
            ).fetchone()
            return bool(row and int(row["human_paused_until_ts"]) > now)

    def pause_for_human(self, chat_id: str, duration_sec: int = 12 * 3600, now_ts: int | None = None) -> None:
        now = now_ts if now_ts is not None else int(time.time())
        with self._connect() as conn:
            conn.execute(
                "UPDATE chat_sessions SET human_paused_until_ts = ? WHERE chat_id = ?",
                (now + duration_sec, chat_id),
            )

    def already_greeted_recently(self, chat_id: str, window_sec: int = 24 * 3600, now_ts: int | None = None) -> bool:
        now = now_ts if now_ts is not None else int(time.time())
        cutoff = now - window_sec
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM chat_messages
                WHERE chat_id = ? AND role = 'florist' AND created_ts >= ?
                LIMIT 1
                """,
                (chat_id, cutoff),
            ).fetchone()
            return row is not None

    def get_deal_state(self, chat_id: str) -> DealState:
        with self._connect() as conn:
            row = conn.execute("SELECT deal_json FROM chat_sessions WHERE chat_id = ?", (chat_id,)).fetchone()
            if not row or not row["deal_json"]:
                return DealState()
            return DealState.model_validate_json(row["deal_json"])

    def save_deal_state(self, chat_id: str, deal: DealState) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE chat_sessions SET deal_json = ?, updated_ts = ? WHERE chat_id = ?",
                (deal.model_dump_json(), int(time.time()), chat_id),
            )

    def get_listing_context(self, chat_id: str) -> ListingContext:
        with self._connect() as conn:
            row = conn.execute("SELECT listing_json FROM chat_sessions WHERE chat_id = ?", (chat_id,)).fetchone()
            if not row or not row["listing_json"]:
                return ListingContext()
            return ListingContext.model_validate_json(row["listing_json"])

    def get_recent_messages(self, chat_id: str, limit: int = 30) -> list[ChatMessage]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM (
                    SELECT rowid AS _rid, * FROM chat_messages WHERE chat_id = ? ORDER BY created_ts DESC, rowid DESC LIMIT ?
                ) ORDER BY created_ts ASC, _rid ASC
                """,
                (chat_id, limit),
            ).fetchall()
            return [
                ChatMessage(
                    msg_id=r["msg_id"],
                    role=r["role"],
                    text=r["text"],
                    image_urls=json.loads(r["image_urls_json"] or "[]"),
                    image_vision_note=r["image_vision_note"] or "",
                    created_ts=int(r["created_ts"]),
                )
                for r in rows
            ]

    def record_bot_reply(self, chat_id: str, msg_id: str, text: str, created_ts: int | None = None) -> None:
        ts = created_ts if created_ts is not None else int(time.time())
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO chat_messages(msg_id, chat_id, role, text, is_bot_sent, created_ts)
                VALUES (?, ?, 'florist', ?, 1, ?)
                ON CONFLICT(msg_id) DO UPDATE SET is_bot_sent = 1, text = excluded.text
                """,
                (msg_id, chat_id, text, ts),
            )
            conn.execute(
                "UPDATE chat_sessions SET last_bot_reply_ts = ?, updated_ts = ? WHERE chat_id = ?",
                (ts, ts, chat_id),
            )

    def get_cached_vision(self, image_url: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute("SELECT vision_note FROM vision_cache WHERE image_url = ?", (image_url,)).fetchone()
            return str(row["vision_note"]) if row else None

    def save_cached_vision(self, image_url: str, vision_note: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO vision_cache(image_url, vision_note, created_ts) VALUES (?, ?, ?)",
                (image_url, vision_note, int(time.time())),
            )
            conn.execute(
                "UPDATE chat_messages SET image_vision_note = ? WHERE image_urls_json LIKE ? AND image_vision_note = ''",
                (vision_note, f"%{image_url}%"),
            )
