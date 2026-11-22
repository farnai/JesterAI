from abc import ABC, abstractmethod
from typing import Any, Dict, Optional
from pydantic import BaseModel, Field


class QuotaDecision(BaseModel):
    """Decision returned by the EntitlementService before LLM inference."""
    allowed: bool = Field(..., description="Whether the user is permitted to invoke the LLM")
    remaining_free_questions: int = Field(..., description="Number of remaining free/gift questions")
    is_subscribed: bool = Field(default=False, description="Whether the user has an active paid subscription")
    gift_available: bool = Field(
        default=False,
        description="True when the initial 3 questions are exhausted and the one-time 5 gift can be claimed",
    )
    gift_claimed: bool = Field(
        default=False,
        description="True once the one-time 5 gift questions have been granted to this user",
    )
    gift_questions_amount: int = Field(
        default=5,
        description="Number of one-time gift questions (default 5)",
    )
    rejection_code: Optional[str] = Field(default=None, description="Code if rejected (e.g. 'QUOTA_EXCEEDED')")
    rejection_message: Optional[str] = Field(default=None, description="Human-readable rejection explanation in Georgian")


class EntitlementService(ABC):
    """Abstract gatekeeper protecting LLM inference resources.
    
    Enforces the 3 + 5 launch quota lifecycle:
    - 3 initial free text questions.
    - Once the initial 3 are exhausted, a one-time gift of 5 questions can be claimed.
    - Supports idempotency keys and automatic refund/release on inference failures.
    """

    @abstractmethod
    async def check_access(self, user_id: str, entitlement_token: Optional[str] = None) -> QuotaDecision:
        """Evaluates whether the user is permitted to proceed with LLM generation (read-only)."""
        pass

    @abstractmethod
    async def reserve_quota(self, user_id: str, entitlement_token: Optional[str] = None) -> QuotaDecision:
        """Atomically reserves one turn before LLM inference if quota is available."""
        pass

    @abstractmethod
    async def commit_quota(self, user_id: str) -> None:
        """Finalizes the quota consumption after successful LLM inference."""
        pass

    @abstractmethod
    async def release_quota(self, user_id: str) -> None:
        """Releases a previously held reservation if LLM inference failed."""
        pass

    @abstractmethod
    async def consume_quota(self, user_id: str) -> None:
        """Records one consumed question turn (direct/legacy consumption)."""
        pass

    async def claim_gift(self, user_id: str) -> QuotaDecision:
        """Grants the one-time 5 gift questions after the initial 3 questions are exhausted."""
        return await self.check_access(user_id)

    async def refund_quota(self, user_id: str) -> QuotaDecision:
        """Refunds one committed question back to the user's quota."""
        return await self.check_access(user_id)

    def get_idempotent_response(self, user_id: str, idempotency_key: str) -> Optional[Dict[str, Any]]:
        """Returns a cached response for a previously completed (user_id, idempotency_key) request."""
        return None

    def save_idempotent_response(self, user_id: str, idempotency_key: str, response_data: Dict[str, Any]) -> None:
        """Stores a completed response for (user_id, idempotency_key) to prevent double-charging on retry."""
        pass
