"""SQLite storage for the chat archive.

This is the ONLY module in the plugin allowed to import sqlite3 — see
tests/test_isolation.py. Two classes live here:

  Storage   — owns the connection, migrations, and cross-chat admin queries.
  ChatStore — a view locked to a single chat. The reply path receives one of
              these and nothing else, so it has no way to express a read of
              another chat's rows.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

_SCHEMA_VERSION = 5

MODES = ("observe", "mention", "support")

_DDL = """
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS groups (
    jid TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL DEFAULT 'observe',
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id TEXT NOT NULL UNIQUE,
    group_jid TEXT NOT NULL,
    sender_jid TEXT NOT NULL DEFAULT '',
    sender_name TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL DEFAULT '',
    ts TEXT NOT NULL,
    msg_type TEXT NOT NULL DEFAULT 'text',
    has_media INTEGER NOT NULL DEFAULT 0,
    media_path TEXT,
    mime_type TEXT,
    media_size INTEGER
);

CREATE INDEX IF NOT EXISTS idx_messages_group_ts ON messages (group_jid, ts);
"""

# ponytail: table/column names still say "group" from v1. Renaming needs a data
# migration and buys nothing — chats of both kinds live here now.


class Storage:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._migrate()

    def _migrate(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.executescript(_DDL)
            columns = {r["name"] for r in cur.execute("PRAGMA table_info(groups)")}
            for name, ddl in (
                ("chat_type", "chat_type TEXT NOT NULL DEFAULT 'group'"),
                ("customer_name", "customer_name TEXT NOT NULL DEFAULT ''"),
                ("phone", "phone TEXT NOT NULL DEFAULT ''"),
                ("notes", "notes TEXT NOT NULL DEFAULT ''"),
                ("summary", "summary TEXT NOT NULL DEFAULT ''"),
                ("summary_through_id", "summary_through_id INTEGER NOT NULL DEFAULT 0"),
                ("facts", "facts TEXT NOT NULL DEFAULT '{}'"),
            ):
                if name not in columns:
                    cur.execute(f"ALTER TABLE groups ADD COLUMN {ddl}")

            msg_columns = {r["name"] for r in cur.execute("PRAGMA table_info(messages)")}
            for name, ddl in (
                ("tokens_in", "tokens_in INTEGER"),
                ("tokens_out", "tokens_out INTEGER"),
                ("send_status", "send_status TEXT NOT NULL DEFAULT ''"),
            ):
                if name not in msg_columns:
                    cur.execute(f"ALTER TABLE messages ADD COLUMN {ddl}")
            row = cur.execute("SELECT version FROM schema_version LIMIT 1").fetchone()
            if row is None:
                cur.execute(
                    "INSERT INTO schema_version (version) VALUES (?)",
                    (_SCHEMA_VERSION,),
                )
            elif int(row[0]) < _SCHEMA_VERSION:
                cur.execute("UPDATE schema_version SET version = ?", (_SCHEMA_VERSION,))
            self._conn.commit()

    def message_exists(self, message_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM messages WHERE message_id = ? LIMIT 1",
                (message_id,),
            ).fetchone()
            return row is not None

    def upsert_chat(
        self,
        jid: str,
        name: str,
        chat_type: str,
        default_mode: str,
        now: str,
        customer_name: str = "",
        phone: str = "",
    ) -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT mode FROM groups WHERE jid = ?",
                (jid,),
            ).fetchone()
            if row is None:
                mode = default_mode if default_mode in MODES else "observe"
                self._conn.execute(
                    """
                    INSERT INTO groups (
                        jid, name, mode, chat_type, first_seen, last_seen,
                        customer_name, phone
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (jid, name, mode, chat_type, now, now, customer_name, phone),
                )
            else:
                mode = str(row["mode"])
                # COALESCE-style: only fill profile fields we do not have yet.
                self._conn.execute(
                    """
                    UPDATE groups SET
                        name = ?,
                        chat_type = ?,
                        last_seen = ?,
                        customer_name = CASE WHEN customer_name = '' THEN ? ELSE customer_name END,
                        phone = CASE WHEN phone = '' THEN ? ELSE phone END
                    WHERE jid = ?
                    """,
                    (name, chat_type, now, customer_name, phone, jid),
                )
            self._conn.commit()
            return mode

    def set_notes(self, jid: str, notes: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE groups SET notes = ? WHERE jid = ?",
                (notes, jid),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def get_profile(self, jid: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT jid, name, chat_type, mode, customer_name, phone, notes,
                       summary, summary_through_id, facts, first_seen, last_seen
                FROM groups WHERE jid = ?
                """,
                (jid,),
            ).fetchone()
        return dict(row) if row else None

    def set_memory(
        self, jid: str, summary: str, through_id: int, facts: str
    ) -> bool:
        """Summary and facts are written together — they must not drift apart."""
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE groups SET summary = ?, summary_through_id = ?, facts = ?
                WHERE jid = ?
                """,
                (summary, int(through_id), facts, jid),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def messages_after(
        self, jid: str, after_id: int, limit: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        """Oldest-first messages with rowid > after_id."""
        sql = """
            SELECT id, sender_name, sender_jid, body, ts, msg_type
            FROM messages
            WHERE group_jid = ? AND id > ?
            ORDER BY id ASC
        """
        params: tuple = (jid, int(after_id))
        if limit is not None:
            sql += " LIMIT ?"
            params = (jid, int(after_id), max(1, int(limit)))
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def count_messages_after(self, jid: str, after_id: int) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM messages WHERE group_jid = ? AND id > ?",
                (jid, int(after_id)),
            ).fetchone()
        return int(row[0])

    def insert_message(self, fields: Dict[str, Any]) -> None:
        # Telemetry columns are optional — only our own replies carry them.
        fields = {
            "tokens_in": None,
            "tokens_out": None,
            "send_status": "",
            **fields,
        }
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO messages (
                    message_id, group_jid, sender_jid, sender_name, body, ts,
                    msg_type, has_media, media_path, mime_type, media_size,
                    tokens_in, tokens_out, send_status
                ) VALUES (
                    :message_id, :group_jid, :sender_jid, :sender_name, :body, :ts,
                    :msg_type, :has_media, :media_path, :mime_type, :media_size,
                    :tokens_in, :tokens_out, :send_status
                )
                """,
                fields,
            )
            self._conn.commit()

    def touch_chat(self, jid: str, now: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE groups SET last_seen = ? WHERE jid = ?",
                (now, jid),
            )
            self._conn.commit()

    def get_chat_mode(self, jid: str) -> Optional[str]:
        with self._lock:
            row = self._conn.execute(
                "SELECT mode FROM groups WHERE jid = ?",
                (jid,),
            ).fetchone()
            return str(row["mode"]) if row else None

    def set_chat_mode(self, jid: str, mode: str, now: str) -> bool:
        if mode not in MODES:
            return False
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM groups WHERE jid = ?",
                (jid,),
            ).fetchone()
            if row is None:
                return False
            self._conn.execute(
                "UPDATE groups SET mode = ?, last_seen = ? WHERE jid = ?",
                (mode, now, jid),
            )
            self._conn.commit()
            return True

    def list_chats(self) -> List[Dict[str, Any]]:
        """Admin surface: chat metadata only.

        Deliberately returns no message bodies — the admin console must never
        become a way to read one customer's words inside another chat.
        """
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT g.jid, g.name, g.chat_type, g.mode, g.last_seen,
                       (SELECT COUNT(*) FROM messages m WHERE m.group_jid = g.jid)
                           AS message_count
                FROM groups g
                ORDER BY g.last_seen DESC
                """
            ).fetchall()
        return [dict(r) for r in rows]

    def recent_messages(self, jid: str, limit: int) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT sender_name, sender_jid, body, ts, msg_type
                FROM messages
                WHERE group_jid = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (jid, max(1, int(limit))),
            ).fetchall()
        return [dict(r) for r in reversed(rows)]


class ChatStore:
    """A read/write view of exactly one chat.

    Bound to a chat_id at construction. No method takes a chat id, so code
    holding a ChatStore cannot reach another chat's rows.
    """

    def __init__(self, storage: Storage, chat_id: str) -> None:
        chat_id = str(chat_id or "").strip()
        if not chat_id:
            raise ValueError("ChatStore requires a non-empty chat_id")
        self._storage = storage
        self._chat_id = chat_id

    @property
    def chat_id(self) -> str:
        return self._chat_id

    def recent_messages(self, limit: int = 30) -> List[Dict[str, Any]]:
        return self._storage.recent_messages(self._chat_id, limit)

    def mode(self) -> Optional[str]:
        return self._storage.get_chat_mode(self._chat_id)

    def profile(self) -> Dict[str, Any]:
        return self._storage.get_profile(self._chat_id) or {}

    def summary(self) -> tuple[str, int]:
        """(summary text, id of the last message it covers)."""
        profile = self.profile()
        return str(profile.get("summary") or ""), int(profile.get("summary_through_id") or 0)

    def last_bot_reply(self) -> str:
        for row in reversed(self._storage.recent_messages(self._chat_id, 5)):
            if row.get("sender_jid") == "__bot__":
                return str(row.get("body") or "")
        return ""

    def facts(self) -> Dict[str, Any]:
        raw = str(self.profile().get("facts") or "").strip()
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def save_memory(self, summary: str, through_id: int, facts: Dict[str, Any]) -> bool:
        return self._storage.set_memory(
            self._chat_id, summary, through_id, json.dumps(facts, ensure_ascii=False)
        )

    def messages_since_summary(self, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        _, through_id = self.summary()
        return self._storage.messages_after(self._chat_id, through_id, limit)

    def unsummarized_count(self) -> int:
        _, through_id = self.summary()
        return self._storage.count_messages_after(self._chat_id, through_id)

    def message_count(self) -> int:
        """Total messages ever in this chat. Used to detect a first-ever contact."""
        return self._storage.count_messages_after(self._chat_id, 0)

    def save_summary(self, summary: str, through_id: int) -> bool:
        """Summary only, leaving facts untouched."""
        return self._storage.set_memory(
            self._chat_id,
            summary,
            through_id,
            json.dumps(self.facts(), ensure_ascii=False),
        )
