from pathlib import Path
import sqlite3
import threading
import time
from typing import Dict, List, Optional, Union
from .memory import ConversationMemory


class SQLiteConversationStore(ConversationMemory):
    """Durable SQLite-backed conversation store with user ownership enforcement."""

    def __init__(
        self,
        db_path: Union[str, Path] = ":memory:",
        max_messages_per_conversation: int = 100,
    ):
        self.db_path = str(db_path)
        self.max_messages = max_messages_per_conversation
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS conversations (
                    conversation_id TEXT PRIMARY KEY,
                    owner_id TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    conversation_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    FOREIGN KEY (conversation_id) REFERENCES conversations(conversation_id)
                )
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_messages_conv ON messages(conversation_id, id)"
            )

    def bind_owner(self, conversation_id: str, user_id: str) -> bool:
        clean_user = (user_id or "").strip()
        if not clean_user:
            return False
        now = time.time()
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT owner_id FROM conversations WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT INTO conversations(conversation_id, owner_id, created_at, updated_at) VALUES (?, ?, ?, ?)",
                    (conversation_id, clean_user, now, now),
                )
                return True
            existing_owner = row["owner_id"]
            if existing_owner is None:
                self._conn.execute(
                    "UPDATE conversations SET owner_id = ?, updated_at = ? WHERE conversation_id = ?",
                    (clean_user, now, conversation_id),
                )
                return True
            return existing_owner == clean_user

    def get_owner(self, conversation_id: str) -> Optional[str]:
        with self._lock:
            row = self._conn.execute(
                "SELECT owner_id FROM conversations WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            return row["owner_id"] if row else None

    def add_message(
        self,
        conversation_id: str,
        role: str,
        content: str,
        user_id: Optional[str] = None,
    ) -> None:
        clean_user = user_id.strip() if user_id and user_id.strip() else None
        now = time.time()
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT owner_id FROM conversations WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT INTO conversations(conversation_id, owner_id, created_at, updated_at) VALUES (?, ?, ?, ?)",
                    (conversation_id, clean_user, now, now),
                )
            else:
                existing_owner = row["owner_id"]
                if clean_user and existing_owner and existing_owner != clean_user:
                    raise PermissionError(
                        f"Conversation '{conversation_id}' belongs to a different user."
                    )
                if clean_user and not existing_owner:
                    self._conn.execute(
                        "UPDATE conversations SET owner_id = ?, updated_at = ? WHERE conversation_id = ?",
                        (clean_user, now, conversation_id),
                    )
                else:
                    self._conn.execute(
                        "UPDATE conversations SET updated_at = ? WHERE conversation_id = ?",
                        (now, conversation_id),
                    )

            self._conn.execute(
                "INSERT INTO messages(conversation_id, role, content, created_at) VALUES (?, ?, ?, ?)",
                (conversation_id, role, content, now),
            )
            # Trim old messages beyond max_messages
            self._conn.execute(
                """
                DELETE FROM messages
                WHERE conversation_id = ?
                  AND id NOT IN (
                      SELECT id FROM messages
                      WHERE conversation_id = ?
                      ORDER BY id DESC
                      LIMIT ?
                  )
                """,
                (conversation_id, conversation_id, self.max_messages),
            )

    def get_history(self, conversation_id: str, limit: Optional[int] = None) -> List[Dict[str, str]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT role, content FROM messages WHERE conversation_id = ? ORDER BY id ASC",
                (conversation_id,),
            ).fetchall()
            history = [{"role": r["role"], "content": r["content"]} for r in rows]
            if limit is not None and limit > 0:
                return history[-limit:]
            return history

    def clear(self, conversation_id: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "DELETE FROM messages WHERE conversation_id = ?",
                (conversation_id,),
            )
            self._conn.execute(
                "DELETE FROM conversations WHERE conversation_id = ?",
                (conversation_id,),
            )

    def list_conversations(self) -> List[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT conversation_id FROM conversations ORDER BY updated_at DESC"
            ).fetchall()
            return [r["conversation_id"] for r in rows]

    def close(self) -> None:
        with self._lock:
            self._conn.close()
