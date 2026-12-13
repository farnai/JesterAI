from abc import ABC, abstractmethod
from typing import Any, Dict, Optional
from pydantic import BaseModel, Field


class QuotaDecision(BaseModel):
    """Decision returned by the EntitlementService before LLM inference."""
    allowed: bool = Field(..., description="Whether the user is permitted to invoke the LLM")
    remaining_free_questions: int = Field(..., description="Number of remaining questions across free, gift, and paid packs")
    is_subscribed: bool = Field(default=False, description="Whether the user has an active paid subscription")
    gift_available: bool = Field(
        default=False,
        description="True when promo gift is enabled, initial 3 questions are exhausted, and +5 gift can be claimed",
    )
    gift_claimed: bool = Field(
        default=False,
        description="True once the one-time promo gift questions have been granted to this user",
    )
    gift_questions_amount: int = Field(
        default=5,
        description="Number of one-time promo gift questions (default 5)",
    )
    paid_credits: int = Field(
        default=0,
        description="Total cumulative paid questions granted via Jester Stars Wallet packs",
    )
    promo_gift_enabled: bool = Field(
        default=True,
        description="Whether promotional +5 gift campaign is currently active",
    )
    rejection_code: Optional[str] = Field(default=None, description="Code if rejected (e.g. 'QUOTA_EXCEEDED')")
    rejection_message: Optional[str] = Field(default=None, description="Human-readable rejection explanation in Georgian")


class EntitlementService(ABC):
    """Abstract gatekeeper protecting LLM inference resources.

    Enforces:
    - 3 initial free questions.
    - Optional promotional +5 gift campaign (`promo_gift_enabled`).
    - Cumulative `paid_credits` unlocked via Jester Stars Wallet.
    - Atomic reserve/commit/release + idempotent response caching.
    """

    @abstractmethod
    async def check_access(self, user_id: str, entitlement_token: Optional[str] = None) -> QuotaDecision:
        pass

    @abstractmethod
    async def reserve_quota(self, user_id: str, entitlement_token: Optional[str] = None) -> QuotaDecision:
        pass

    @abstractmethod
    async def commit_quota(self, user_id: str) -> None:
        pass

    @abstractmethod
    async def release_quota(self, user_id: str) -> None:
        pass

    @abstractmethod
    async def consume_quota(self, user_id: str) -> None:
        pass

    async def claim_gift(self, user_id: str) -> QuotaDecision:
        return await self.check_access(user_id)

    async def grant_paid_questions(
        self,
        user_id: str,
        questions: int,
        idempotency_key: Optional[str] = None,
    ) -> QuotaDecision:
        return await self.check_access(user_id)

    async def refund_quota(self, user_id: str) -> QuotaDecision:
        return await self.check_access(user_id)

    def get_idempotent_response(self, user_id: str, idempotency_key: str) -> Optional[Dict[str, Any]]:
        return None

    def save_idempotent_response(self, user_id: str, idempotency_key: str, response_data: Dict[str, Any]) -> None:
        pass
