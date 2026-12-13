from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field


class UserContext(BaseModel):
    """Ephemeral sovereign profile attributes supplied by the Main Application."""
    name: Optional[str] = Field(default=None, max_length=100, description="The user's display name or royal title")
    birth_date: Optional[str] = Field(default=None, description="ISO format date YYYY-MM-DD (excluded from prompt by default)")
    zodiac: Optional[str] = Field(default=None, max_length=50, description="Astrological sign (e.g. ლომი, მშვილდოსანი)")
    daily_energy: Optional[int] = Field(default=None, ge=0, le=100, description="Daily vitality score 0-100")
    custom_attributes: Dict[str, Any] = Field(default_factory=dict, description="Safe forward-compatible metadata")


class UsageInfo(BaseModel):
    """Usage and performance metrics returned with the chat response."""
    remaining_free_questions: int = Field(..., description="Questions remaining across free, gift, and paid packs")
    is_paid_user: bool = Field(default=False, description="Whether user has an active subscription")
    gift_available: bool = Field(default=False, description="Whether the promo gift questions can be claimed")
    gift_claimed: bool = Field(default=False, description="Whether the promo gift questions have been claimed")
    gift_questions_amount: int = Field(default=5, description="Number of promo gift questions")
    paid_credits: int = Field(default=0, description="Cumulative paid questions unlocked via Stars Wallet")
    promo_gift_enabled: bool = Field(default=True, description="Whether promo gift campaign is enabled")
    prompt_tokens: Optional[int] = Field(default=None, description="Prompt tokens evaluated")
    completion_tokens: Optional[int] = Field(default=None, description="Tokens generated")
    latency_ms: Optional[float] = Field(default=None, description="Inference latency in milliseconds")


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, description="The message from the sovereign user.")
    user_id: str = Field(..., min_length=1, description="Unique user identifier from the Main App. Mandatory.")
    conversation_id: Optional[str] = Field(
        default=None,
        description="Unique conversation session identifier. Generated automatically if omitted.",
    )
    idempotency_key: Optional[str] = Field(
        default=None,
        description="Optional idempotency key to prevent duplicate quota consumption on client retry.",
    )
    user_context: Optional[UserContext] = Field(
        default=None,
        description="Optional sovereign context (name, zodiac, daily energy) supplied by Main App.",
    )


class ChatResponse(BaseModel):
    conversation_id: str
    response: str
    model: str
    provider: str = "ollama"
    usage: Optional[UsageInfo] = None


class QuotaExceededResponse(BaseModel):
    """Returned as HTTP 402 when user has exhausted free questions."""
    error: str = "QUOTA_EXCEEDED"
    message: str
    user_id: str
    remaining_free_questions: int = 0
    gift_available: bool = False
    gift_claimed: bool = False
    gift_questions_amount: int = 5
    paid_credits: int = 0
    promo_gift_enabled: bool = True
    upgrade_url: str = "/billing/plans"


class QuotaStatusResponse(BaseModel):
    """Response model for quota status checks."""
    user_id: str
    remaining_free_questions: int
    is_paid_user: bool
    allowed: bool
    gift_available: bool = False
    gift_claimed: bool = False
    gift_questions_amount: int = 5
    paid_credits: int = 0
    promo_gift_enabled: bool = True


class GrantPaidQuotaRequest(BaseModel):
    questions: int = Field(..., ge=1, le=100)
    idempotency_key: Optional[str] = Field(default=None, max_length=128)


class MessageItem(BaseModel):
    role: str
    content: str


class ConversationHistoryResponse(BaseModel):
    conversation_id: str
    messages: List[MessageItem]


class HealthResponse(BaseModel):
    """Provider-agnostic health response."""
    status: str
    model: str
    provider: str
    provider_details: Dict[str, Any] = Field(default_factory=dict)


class PersonaResponse(BaseModel):
    system_prompt: str
    rules_summary: Dict[str, Any]
