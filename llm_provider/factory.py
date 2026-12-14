from typing import Any, Dict
from .base import LLMProvider
from .ollama_provider import OllamaProvider
from .gemini_provider import GeminiProvider
from .anthropic_provider import AnthropicProvider
from .openai_provider import OpenAIProvider
from .mock_provider import MockProvider


def get_llm_provider(settings: Any) -> LLMProvider:
    """Factory function instantiating the configured LLMProvider implementation.

    Supports swapping between 'ollama', 'gemini', 'anthropic'/'claude', 'openai', and 'mock'
    solely via config.yaml / environment variables.
    """
    provider_type = getattr(settings.llm, "provider", "ollama").lower().strip()
    cloud_base = getattr(settings.llm, "cloud_base_url", "") or ""

    if provider_type == "ollama":
        return OllamaProvider(
            base_url=settings.llm.base_url,
            model=settings.llm.model,
            temperature=settings.llm.temperature,
            top_p=settings.llm.top_p,
            frequency_penalty=getattr(settings.llm, "frequency_penalty", 0.35),
            num_ctx=getattr(settings.llm, "num_ctx", 8192),
            think=getattr(settings.llm, "ollama_think", None),
            timeout_seconds=getattr(settings.llm, "timeout_seconds", 240.0),
        )
    if provider_type == "gemini":
        return GeminiProvider(
            api_key=getattr(settings.llm, "api_key", ""),
            model=settings.llm.model,
            temperature=settings.llm.temperature,
            top_p=settings.llm.top_p,
            timeout_seconds=getattr(settings.llm, "timeout_seconds", 60.0),
        )
    if provider_type in ("anthropic", "claude"):
        kwargs: Dict[str, Any] = {
            "api_key": getattr(settings.llm, "api_key", ""),
            "model": settings.llm.model,
            "temperature": settings.llm.temperature,
            "top_p": settings.llm.top_p,
            "timeout_seconds": getattr(settings.llm, "timeout_seconds", 60.0),
        }
        if cloud_base:
            kwargs["base_url"] = cloud_base
        return AnthropicProvider(**kwargs)
    if provider_type == "openai":
        kwargs = {
            "api_key": getattr(settings.llm, "api_key", ""),
            "model": settings.llm.model,
            "temperature": settings.llm.temperature,
            "top_p": settings.llm.top_p,
            "timeout_seconds": getattr(settings.llm, "timeout_seconds", 60.0),
        }
        if cloud_base:
            kwargs["base_url"] = cloud_base
        return OpenAIProvider(**kwargs)
    if provider_type == "mock":
        return MockProvider(
            model=settings.llm.model,
        )
    raise ValueError(f"Unsupported LLM provider: '{provider_type}'")
