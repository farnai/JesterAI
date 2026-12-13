import json
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, Dict, Optional, Tuple, Union
from .service import EntitlementService, QuotaDecision


class SQLiteQuotaService(EntitlementService):
    """Durable SQLite-backed 3 + promo 5 + paid wallet credits quota service."""

    def __init__(
        self,
        db_path: Union[str, Path] = ":memory:",
        free_questions_limit: int = 3,
        gift_questions_limit: int = 5,
        promo_gift_enabled: bool = True,
        enforce: bool = True,
    ):
        self.db_path = str(db_path)
        self.free_questions_limit = free_questions_limit
        self.gift_questions_limit = gift_questions_limit
        self.promo_gift_enabled = promo_gift_enabled
        self.enforce = enforce
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS user_quotas (
                    user_id TEXT PRIMARY KEY,
                    used_count INTEGER NOT NULL DEFAULT 0,
                    reserved_count INTEGER NOT NULL DEFAULT 0,
                    gift_claimed INTEGER NOT NULL DEFAULT 0,
                    paid_credits INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL
                )
                """
            )
            cols = {row["name"] for row in self._conn.execute("PRAGMA table_info(user_quotas)").fetchall()}
            if "paid_credits" not in cols:
                self._conn.execute("ALTER TABLE user_quotas ADD COLUMN paid_credits INTEGER NOT NULL DEFAULT 0")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS idempotency_records (
                    user_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    response_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    PRIMARY KEY (user_id, idempotency_key)
                )
                """
            )

    def _get_row_unlocked(self, user_id: str) -> Tuple[int, int, bool, int]:
        row = self._conn.execute(
            "SELECT used_count, reserved_count, gift_claimed, paid_credits FROM user_quotas WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        if not row:
            return 0, 0, False, 0
        return int(row["used_count"]), int(row["reserved_count"]), bool(row["gift_claimed"]), int(row["paid_credits"])

    def _effective_limit(self, claimed: bool, paid_credits: int) -> int:
        total = self.free_questions_limit + max(0, paid_credits)
        if claimed:
            total += self.gift_questions_limit
        return total

    def _build_decision(
        self, used: int, reserved: int, claimed: bool, paid_credits: int, remaining: int, allowed: bool
    ) -> QuotaDecision:
        initial_exhausted = (used + reserved) >= self.free_questions_limit
        gift_available = (
            self.promo_gift_enabled
            and initial_exhausted
            and (not claimed)
            and (self.gift_questions_limit > 0)
        )
        if allowed:
            return QuotaDecision(
                allowed=True,
                remaining_free_questions=remaining,
                is_subscribed=False,
                gift_available=gift_available,
                gift_claimed=claimed,
                gift_questions_amount=self.gift_questions_limit,
                paid_credits=paid_credits,
                promo_gift_enabled=self.promo_gift_enabled,
            )
        return QuotaDecision(
            allowed=False,
            remaining_free_questions=0,
            is_subscribed=False,
            gift_available=gift_available,
            gift_claimed=claimed,
            gift_questions_amount=self.gift_questions_limit,
            paid_credits=paid_credits,
            promo_gift_enabled=self.promo_gift_enabled,
            rejection_code="QUOTA_EXCEEDED",
            rejection_message="თქვენ ამოწურეთ 3 უფასო შეკითხვა. მასხარასთან საუბრის გასაგრძელებლად საჭიროა წვდომის განახლება.",
        )

    async def check_access(self, user_id: str, entitlement_token: Optional[str] = None) -> QuotaDecision:
        if not self.enforce:
            return QuotaDecision(
                allowed=True,
                remaining_free_questions=self.free_questions_limit,
                is_subscribed=True,
                gift_available=False,
                gift_claimed=False,
                gift_questions_amount=self.gift_questions_limit,
                paid_credits=0,
                promo_gift_enabled=self.promo_gift_enabled,
            )
        with self._lock:
            used, reserved, claimed, paid = self._get_row_unlocked(user_id)
            limit = self._effective_limit(claimed, paid)
            remaining = max(0, limit - (used + reserved))
            return self._build_decision(used, reserved, claimed, paid, remaining, allowed=(remaining > 0))

    async def reserve_quota(self, user_id: str, entitlement_token: Optional[str] = None) -> QuotaDecision:
        if not self.enforce:
            return QuotaDecision(
                allowed=True,
                remaining_free_questions=self.free_questions_limit,
                is_subscribed=True,
                gift_available=False,
                gift_claimed=False,
                gift_questions_amount=self.gift_questions_limit,
                paid_credits=0,
                promo_gift_enabled=self.promo_gift_enabled,
            )
        now = time.time()
        with self._lock, self._conn:
            used, reserved, claimed, paid = self._get_row_unlocked(user_id)
            limit = self._effective_limit(claimed, paid)
            available = limit - (used + reserved)
            if available > 0:
                new_reserved = reserved + 1
                self._conn.execute(
                    """
                    INSERT INTO user_quotas(user_id, used_count, reserved_count, gift_claimed, paid_credits, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET reserved_count = excluded.reserved_count, updated_at = excluded.updated_at
                    """,
                    (user_id, used, new_reserved, int(claimed), paid, now),
                )
                remaining_after = max(0, available - 1)
                return self._build_decision(used, new_reserved, claimed, paid, remaining_after, allowed=True)
            return self._build_decision(used, reserved, claimed, paid, 0, allowed=False)

    async def commit_quota(self, user_id: str) -> None:
        if not self.enforce:
            return
        now = time.time()
        with self._lock, self._conn:
            used, reserved, claimed, paid = self._get_row_unlocked(user_id)
            new_reserved = max(0, reserved - 1)
            new_used = used + 1
            self._conn.execute(
                """
                INSERT INTO user_quotas(user_id, used_count, reserved_count, gift_claimed, paid_credits, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    used_count = excluded.used_count,
                    reserved_count = excluded.reserved_count,
                    updated_at = excluded.updated_at
                """,
                (user_id, new_used, new_reserved, int(claimed), paid, now),
            )

    async def release_quota(self, user_id: str) -> None:
        if not self.enforce:
            return
        now = time.time()
        with self._lock, self._conn:
            used, reserved, claimed, paid = self._get_row_unlocked(user_id)
            if reserved > 0:
                self._conn.execute(
                    "UPDATE user_quotas SET reserved_count = ?, updated_at = ? WHERE user_id = ?",
                    (reserved - 1, now, user_id),
                )

    async def consume_quota(self, user_id: str) -> None:
        if not self.enforce:
            return
        now = time.time()
        with self._lock, self._conn:
            used, reserved, claimed, paid = self._get_row_unlocked(user_id)
            self._conn.execute(
                """
                INSERT INTO user_quotas(user_id, used_count, reserved_count, gift_claimed, paid_credits, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET used_count = excluded.used_count, updated_at = excluded.updated_at
                """,
                (user_id, used + 1, reserved, int(claimed), paid, now),
            )

    async def claim_gift(self, user_id: str) -> QuotaDecision:
        now = time.time()
        with self._lock, self._conn:
            if not self.promo_gift_enabled:
                raise ValueError("ამჟამად საჩუქარი კითხვების აქცია აქტიური არ არის.")
            used, reserved, claimed, paid = self._get_row_unlocked(user_id)
            if claimed:
                limit = self._effective_limit(True, paid)
                remaining = max(0, limit - (used + reserved))
                return self._build_decision(used, reserved, True, paid, remaining, allowed=(remaining > 0))
            if (used + reserved) < self.free_questions_limit:
                raise ValueError("საჩუქრის მისაღებად ჯერ უნდა ამოწუროთ საწყისი 3 უფასო შეკითხვა.")
            self._conn.execute(
                """
                INSERT INTO user_quotas(user_id, used_count, reserved_count, gift_claimed, paid_credits, updated_at)
                VALUES (?, ?, ?, 1, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET gift_claimed = 1, updated_at = excluded.updated_at
                """,
                (user_id, used, reserved, paid, now),
            )
            limit = self._effective_limit(True, paid)
            remaining = max(0, limit - (used + reserved))
            return self._build_decision(used, reserved, True, paid, remaining, allowed=(remaining > 0))

    async def grant_paid_questions(
        self,
        user_id: str,
        questions: int,
        idempotency_key: Optional[str] = None,
    ) -> QuotaDecision:
        if questions <= 0:
            raise ValueError("Questions grant must be positive.")
        clean_key = (idempotency_key or "").strip()
        now = time.time()
        with self._lock, self._conn:
            used, reserved, claimed, paid = self._get_row_unlocked(user_id)
            if clean_key:
                idem_key = f"paid_grant:{clean_key}"
                existing = self._conn.execute(
                    "SELECT 1 FROM idempotency_records WHERE user_id = ? AND idempotency_key = ?",
                    (user_id, idem_key),
                ).fetchone()
                if existing:
                    limit = self._effective_limit(claimed, paid)
                    remaining = max(0, limit - (used + reserved))
                    return self._build_decision(used, reserved, claimed, paid, remaining, allowed=(remaining > 0))
                self._conn.execute(
                    """
                    INSERT INTO idempotency_records(user_id, idempotency_key, response_json, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (user_id, idem_key, json.dumps({"questions": questions}), now),
                )

            new_paid = paid + questions
            self._conn.execute(
                """
                INSERT INTO user_quotas(user_id, used_count, reserved_count, gift_claimed, paid_credits, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET paid_credits = excluded.paid_credits, updated_at = excluded.updated_at
                """,
                (user_id, used, reserved, int(claimed), new_paid, now),
            )
            limit = self._effective_limit(claimed, new_paid)
            remaining = max(0, limit - (used + reserved))
            return self._build_decision(used, reserved, claimed, new_paid, remaining, allowed=(remaining > 0))

    async def refund_quota(self, user_id: str) -> QuotaDecision:
        now = time.time()
        with self._lock, self._conn:
            used, reserved, claimed, paid = self._get_row_unlocked(user_id)
            new_used = max(0, used - 1)
            self._conn.execute(
                """
                INSERT INTO user_quotas(user_id, used_count, reserved_count, gift_claimed, paid_credits, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET used_count = excluded.used_count, updated_at = excluded.updated_at
                """,
                (user_id, new_used, reserved, int(claimed), paid, now),
            )
            limit = self._effective_limit(claimed, paid)
            remaining = max(0, limit - (new_used + reserved))
            return self._build_decision(new_used, reserved, claimed, paid, remaining, allowed=(remaining > 0))

    def get_idempotent_response(self, user_id: str, idempotency_key: str) -> Optional[Dict[str, Any]]:
        clean_key = (idempotency_key or "").strip()
        if not clean_key:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT response_json FROM idempotency_records WHERE user_id = ? AND idempotency_key = ?",
                (user_id, clean_key),
            ).fetchone()
            return json.loads(row["response_json"]) if row else None

    def save_idempotent_response(self, user_id: str, idempotency_key: str, response_data: Dict[str, Any]) -> None:
        clean_key = (idempotency_key or "").strip()
        if not clean_key:
            return
        now = time.time()
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO idempotency_records(user_id, idempotency_key, response_json, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id, idempotency_key) DO UPDATE SET response_json = excluded.response_json
                """,
                (user_id, clean_key, json.dumps(response_data, ensure_ascii=False), now),
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()
