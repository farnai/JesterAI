import copy
import threading
from typing import Any, Dict, Optional, Set, Tuple
from .service import EntitlementService, QuotaDecision


class InMemoryQuotaService(EntitlementService):
    """Thread-safe in-memory quota tracking implementation with 3+5 gift lifecycle, idempotency, and refund.
    
    Enforces the launch quota rule:
    - Every user gets 3 initial free text questions (`free_questions_limit`).
    - Once the 3 initial questions are exhausted, the user becomes eligible for a one-time gift of 5 questions (`gift_questions_limit`).
    - Claiming the gift grants +5 questions once per user.
    - Subsequent questions after exhausting all granted questions are blocked with HTTP 402.
    """

    def __init__(
        self,
        free_questions_limit: int = 3,
        gift_questions_limit: int = 5,
        enforce: bool = True,
    ):
        self.free_questions_limit = free_questions_limit
        self.gift_questions_limit = gift_questions_limit
        self.enforce = enforce
        self._usage: Dict[str, int] = {}
        self._active_reservations: Dict[str, int] = {}
        self._gift_claimed: Set[str] = set()
        self._idempotency_cache: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._lock = threading.Lock()

    def _effective_limit_unlocked(self, user_id: str) -> int:
        if user_id in self._gift_claimed:
            return self.free_questions_limit + self.gift_questions_limit
        return self.free_questions_limit

    def _build_decision_unlocked(self, user_id: str, remaining: int, allowed: bool) -> QuotaDecision:
        claimed = user_id in self._gift_claimed
        used = self._usage.get(user_id, 0)
        reserved = self._active_reservations.get(user_id, 0)
        initial_exhausted = (used + reserved) >= self.free_questions_limit
        gift_available = initial_exhausted and (not claimed) and (self.gift_questions_limit > 0)

        if allowed:
            return QuotaDecision(
                allowed=True,
                remaining_free_questions=remaining,
                is_subscribed=False,
                gift_available=gift_available,
                gift_claimed=claimed,
                gift_questions_amount=self.gift_questions_limit,
            )

        return QuotaDecision(
            allowed=False,
            remaining_free_questions=0,
            is_subscribed=False,
            gift_available=gift_available,
            gift_claimed=claimed,
            gift_questions_amount=self.gift_questions_limit,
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
            )

        with self._lock:
            used = self._usage.get(user_id, 0)
            reserved = self._active_reservations.get(user_id, 0)
            limit = self._effective_limit_unlocked(user_id)
            remaining = max(0, limit - (used + reserved))
            return self._build_decision_unlocked(user_id, remaining=remaining, allowed=(remaining > 0))

    async def reserve_quota(self, user_id: str, entitlement_token: Optional[str] = None) -> QuotaDecision:
        """Atomically reserves one question turn if quota is available."""
        if not self.enforce:
            return QuotaDecision(
                allowed=True,
                remaining_free_questions=self.free_questions_limit,
                is_subscribed=True,
                gift_available=False,
                gift_claimed=False,
                gift_questions_amount=self.gift_questions_limit,
            )

        with self._lock:
            used = self._usage.get(user_id, 0)
            reserved = self._active_reservations.get(user_id, 0)
            limit = self._effective_limit_unlocked(user_id)
            available = limit - (used + reserved)

            if available > 0:
                self._active_reservations[user_id] = reserved + 1
                remaining_after = max(0, available - 1)
                return self._build_decision_unlocked(user_id, remaining=remaining_after, allowed=True)
            else:
                return self._build_decision_unlocked(user_id, remaining=0, allowed=False)

    async def commit_quota(self, user_id: str) -> None:
        """Finalizes consumption: decrements active reservation and increments permanent usage."""
        if not self.enforce:
            return
        with self._lock:
            active = self._active_reservations.get(user_id, 0)
            if active > 0:
                self._active_reservations[user_id] = active - 1
            self._usage[user_id] = self._usage.get(user_id, 0) + 1

    async def release_quota(self, user_id: str) -> None:
        """Releases an active reservation on inference failure without consuming quota."""
        if not self.enforce:
            return
        with self._lock:
            active = self._active_reservations.get(user_id, 0)
            if active > 0:
                self._active_reservations[user_id] = active - 1

    async def consume_quota(self, user_id: str) -> None:
        """Directly records one consumed question turn (backward compatibility)."""
        if not self.enforce:
            return
        with self._lock:
            self._usage[user_id] = self._usage.get(user_id, 0) + 1

    async def claim_gift(self, user_id: str) -> QuotaDecision:
        """Grants the one-time 5 gift questions once the initial 3 free questions are exhausted.
        Idempotent: if already claimed, returns current quota decision without re-granting.
        Raises ValueError if initial 3 questions have not been exhausted yet.
        """
        with self._lock:
            used = self._usage.get(user_id, 0)
            reserved = self._active_reservations.get(user_id, 0)
            if user_id in self._gift_claimed:
                limit = self._effective_limit_unlocked(user_id)
                remaining = max(0, limit - (used + reserved))
                return self._build_decision_unlocked(user_id, remaining=remaining, allowed=(remaining > 0))

            if (used + reserved) < self.free_questions_limit:
                raise ValueError(
                    "საჩუქრის მისაღებად ჯერ უნდა ამოწუროთ საწყისი 3 უფასო შეკითხვა."
                )

            self._gift_claimed.add(user_id)
            limit = self._effective_limit_unlocked(user_id)
            remaining = max(0, limit - (used + reserved))
            return self._build_decision_unlocked(user_id, remaining=remaining, allowed=(remaining > 0))

    async def refund_quota(self, user_id: str) -> QuotaDecision:
        """Refunds one committed question turn back to the user."""
        with self._lock:
            used = self._usage.get(user_id, 0)
            if used > 0:
                self._usage[user_id] = used - 1
            used_now = self._usage.get(user_id, 0)
            reserved = self._active_reservations.get(user_id, 0)
            limit = self._effective_limit_unlocked(user_id)
            remaining = max(0, limit - (used_now + reserved))
            return self._build_decision_unlocked(user_id, remaining=remaining, allowed=(remaining > 0))

    def get_idempotent_response(self, user_id: str, idempotency_key: str) -> Optional[Dict[str, Any]]:
        clean_key = (idempotency_key or "").strip()
        if not clean_key:
            return None
        with self._lock:
            cached = self._idempotency_cache.get((user_id, clean_key))
            return copy.deepcopy(cached) if cached is not None else None

    def save_idempotent_response(self, user_id: str, idempotency_key: str, response_data: Dict[str, Any]) -> None:
        clean_key = (idempotency_key or "").strip()
        if not clean_key:
            return
        with self._lock:
            self._idempotency_cache[(user_id, clean_key)] = copy.deepcopy(response_data)

    def get_usage(self, user_id: str) -> int:
        with self._lock:
            return self._usage.get(user_id, 0)

    def get_active_reservations(self, user_id: str) -> int:
        with self._lock:
            return self._active_reservations.get(user_id, 0)

    def is_gift_claimed(self, user_id: str) -> bool:
        with self._lock:
            return user_id in self._gift_claimed

    def set_usage(self, user_id: str, count: int) -> None:
        """Utility for test setups."""
        with self._lock:
            self._usage[user_id] = count

    def reset(self, user_id: Optional[str] = None) -> None:
        """Resets quota, gift status, idempotency cache, and active reservations."""
        with self._lock:
            if user_id:
                self._usage.pop(user_id, None)
                self._active_reservations.pop(user_id, None)
                self._gift_claimed.discard(user_id)
                keys_to_remove = [k for k in self._idempotency_cache if k[0] == user_id]
                for k in keys_to_remove:
                    self._idempotency_cache.pop(k, None)
            else:
                self._usage.clear()
                self._active_reservations.clear()
                self._gift_claimed.clear()
                self._idempotency_cache.clear()
