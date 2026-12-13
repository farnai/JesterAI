import json
import time
from typing import Any, AsyncIterator, Dict
import httpx

from .base import LLMProvider, LLMRequest, LLMResponse, LLMTokenUsage, ProviderMetadata
from .exceptions import (
    LLMAuthenticationError,
    LLMConnectionError,
    LLMProviderError,
    LLMRateLimitError,
    LLMResponseMalformedError,
    LLMTimeoutError,
)


class OpenAIProvider(LLMProvider):
    """Cloud/Compatible LLM provider adapter supporting OpenAI, OpenRouter, or vLLM HTTP endpoints."""

    def __init__(
        self,
        api_key: str,
        model: str = "gpt-4o-mini",
        temperature: float = 0.8,
        top_p: float = 0.9,
        timeout_seconds: float = 60.0,
        base_url: str = "https://api.openai.com/v1",
    ):
        self.api_key = api_key
        cleaned_model = model.strip() if model else ""
        if not cleaned_model or any(tok in cleaned_model.lower() for tok in ("qwen3.6", "llama", "gemini", "claude")):
            cleaned_model = "gpt-4o-mini"
        self.model = cleaned_model
        self.temperature = temperature
        self.top_p = top_p
        self.timeout = timeout_seconds
        self.base_url = (base_url or "https://api.openai.com/v1").rstrip("/")

    @property
    def provider_name(self) -> str:
        return "openai"

    @property
    def model_name(self) -> str:
        return self.model

    def _headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

    def _payload(self, request: LLMRequest, stream: bool = False) -> Dict[str, Any]:
        return {
            "model": self.model,
            "messages": [{"role": m.role, "content": m.content} for m in request.messages],
            "temperature": request.temperature if request.temperature is not None else self.temperature,
            "top_p": request.top_p if request.top_p is not None else self.top_p,
            "max_tokens": request.max_tokens or 1536,
            "stream": stream,
        }

    def _map_http_error(self, e: httpx.HTTPStatusError) -> LLMProviderError:
        code = e.response.status_code
        if code in (401, 403):
            return LLMAuthenticationError(f"OpenAI auth failed (HTTP {code})", provider=self.provider_name, original_error=e)
        if code == 429:
            return LLMRateLimitError("OpenAI rate limit exceeded (HTTP 429)", provider=self.provider_name, original_error=e)
        return LLMProviderError(f"OpenAI API returned HTTP {code}", provider=self.provider_name, original_error=e)

    async def chat(self, request: LLMRequest) -> LLMResponse:
        if not self.api_key:
            raise LLMAuthenticationError("OPENAI_API_KEY is not configured or is empty.", provider=self.provider_name)

        url = f"{self.base_url}/chat/completions"
        start_time = time.perf_counter()
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            try:
                response = await client.post(url, json=self._payload(request, stream=False), headers=self._headers())
                response.raise_for_status()
                data = response.json()
            except (httpx.ConnectError, httpx.ConnectTimeout) as e:
                raise LLMConnectionError("Failed to connect to OpenAI API", provider=self.provider_name, original_error=e)
            except httpx.TimeoutException as e:
                raise LLMTimeoutError(f"OpenAI API timed out after {self.timeout}s", provider=self.provider_name, original_error=e)
            except httpx.HTTPStatusError as e:
                raise self._map_http_error(e)
            except Exception as e:
                if isinstance(e, LLMProviderError):
                    raise
                raise LLMResponseMalformedError(f"Unexpected OpenAI error: {type(e).__name__}", provider=self.provider_name, original_error=e)

        latency_ms = (time.perf_counter() - start_time) * 1000
        choices = data.get("choices", [])
        if not choices:
            raise LLMResponseMalformedError("OpenAI response did not contain choices", provider=self.provider_name)
        content = choices[0].get("message", {}).get("content", "") or ""
        u = data.get("usage", {})
        usage = LLMTokenUsage(
            prompt_tokens=u.get("prompt_tokens"),
            completion_tokens=u.get("completion_tokens"),
            total_tokens=u.get("total_tokens"),
        )
        return LLMResponse(
            content=content,
            model=str(data.get("model") or self.model),
            provider=self.provider_name,
            latency_ms=round(latency_ms, 2),
            usage=usage,
            raw_response=data,
        )

    async def stream_chat(self, request: LLMRequest) -> AsyncIterator[str]:
        if not self.api_key:
            raise LLMAuthenticationError("OPENAI_API_KEY is not configured or is empty.", provider=self.provider_name)

        url = f"{self.base_url}/chat/completions"
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            try:
                async with client.stream("POST", url, json=self._payload(request, stream=True), headers=self._headers()) as response:
                    response.raise_for_status()
                    async for line in response.aiter_lines():
                        clean = line.strip()
                        if not clean or not clean.startswith("data:"):
                            continue
                        raw_json = clean[5:].strip()
                        if not raw_json or raw_json == "[DONE]":
                            continue
                        try:
                            chunk = json.loads(raw_json)
                        except json.JSONDecodeError:
                            continue
                        for ch in chunk.get("choices", []):
                            delta = ch.get("delta", {}).get("content")
                            if delta:
                                yield str(delta)
            except (httpx.ConnectError, httpx.ConnectTimeout) as e:
                raise LLMConnectionError("Failed to connect to OpenAI API", provider=self.provider_name, original_error=e)
            except httpx.TimeoutException as e:
                raise LLMTimeoutError(f"OpenAI stream timed out after {self.timeout}s", provider=self.provider_name, original_error=e)
            except httpx.HTTPStatusError as e:
                raise self._map_http_error(e)

    async def health_check(self) -> ProviderMetadata:
        if not self.api_key:
            return ProviderMetadata(
                name=self.provider_name,
                current_model=self.model,
                is_cloud=True,
                healthy=False,
                details={"status": "missing_api_key", "error": "OPENAI_API_KEY is not set"},
            )
        return ProviderMetadata(
            name=self.provider_name,
            current_model=self.model,
            is_cloud=True,
            healthy=True,
            details={"status": "configured", "base_url": self.base_url},
        )
