import json
import time
from typing import Any, AsyncIterator, Dict, List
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


class AnthropicProvider(LLMProvider):
    """Cloud LLM provider adapter for Anthropic Claude Messages API via async HTTP."""

    def __init__(
        self,
        api_key: str,
        model: str = "claude-sonnet-4-5",
        temperature: float = 0.8,
        top_p: float = 0.9,
        timeout_seconds: float = 60.0,
        base_url: str = "https://api.anthropic.com/v1",
    ):
        self.api_key = api_key
        cleaned_model = model.strip() if model else ""
        if not cleaned_model or any(tok in cleaned_model.lower() for tok in ("qwen", "llama", "gemini", "gpt")):
            cleaned_model = "claude-sonnet-4-5"
        self.model = cleaned_model
        self.temperature = temperature
        self.top_p = top_p
        self.timeout = timeout_seconds
        self.base_url = base_url.rstrip("/")

    @property
    def provider_name(self) -> str:
        return "anthropic"

    @property
    def model_name(self) -> str:
        return self.model

    def _build_payload(self, request: LLMRequest, stream: bool = False) -> Dict[str, Any]:
        system_parts: List[str] = []
        messages: List[Dict[str, str]] = []
        for m in request.messages:
            if m.role == "system":
                system_parts.append(m.content)
            else:
                messages.append(
                    {"role": "assistant" if m.role == "assistant" else "user", "content": m.content}
                )
        payload: Dict[str, Any] = {
            "model": self.model,
            "max_tokens": request.max_tokens or 1536,
            "messages": messages,
            "temperature": request.temperature if request.temperature is not None else self.temperature,
            "stream": stream,
        }
        if system_parts:
            payload["system"] = "\n\n".join(system_parts)
        return payload

    def _headers(self) -> Dict[str, str]:
        return {
            "x-api-key": self.api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }

    def _map_http_error(self, e: httpx.HTTPStatusError) -> LLMProviderError:
        code = e.response.status_code
        if code in (401, 403):
            return LLMAuthenticationError(f"Anthropic auth failed (HTTP {code})", provider=self.provider_name, original_error=e)
        if code == 429:
            return LLMRateLimitError("Anthropic rate limit exceeded (HTTP 429)", provider=self.provider_name, original_error=e)
        return LLMProviderError(f"Anthropic API returned HTTP {code}", provider=self.provider_name, original_error=e)

    async def chat(self, request: LLMRequest) -> LLMResponse:
        if not self.api_key:
            raise LLMAuthenticationError(
                "ANTHROPIC_API_KEY is not configured or is empty.",
                provider=self.provider_name,
            )

        url = f"{self.base_url}/messages"
        payload = self._build_payload(request, stream=False)
        start_time = time.perf_counter()

        async with httpx.AsyncClient(timeout=self.timeout) as client:
            try:
                response = await client.post(url, json=payload, headers=self._headers())
                response.raise_for_status()
                data = response.json()
            except (httpx.ConnectError, httpx.ConnectTimeout) as e:
                raise LLMConnectionError("Failed to connect to Anthropic API", provider=self.provider_name, original_error=e)
            except httpx.TimeoutException as e:
                raise LLMTimeoutError(f"Anthropic API timed out after {self.timeout}s", provider=self.provider_name, original_error=e)
            except httpx.HTTPStatusError as e:
                raise self._map_http_error(e)
            except Exception as e:
                if isinstance(e, LLMProviderError):
                    raise
                raise LLMResponseMalformedError(f"Unexpected Anthropic error: {type(e).__name__}", provider=self.provider_name, original_error=e)

        latency_ms = (time.perf_counter() - start_time) * 1000
        blocks = data.get("content", [])
        content = "".join(b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text")
        usage_raw = data.get("usage", {})
        pt = usage_raw.get("input_tokens")
        ct = usage_raw.get("output_tokens")
        usage = LLMTokenUsage(
            prompt_tokens=pt,
            completion_tokens=ct,
            total_tokens=(pt or 0) + (ct or 0) if (pt is not None or ct is not None) else None,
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
            raise LLMAuthenticationError("ANTHROPIC_API_KEY is not configured or is empty.", provider=self.provider_name)

        url = f"{self.base_url}/messages"
        payload = self._build_payload(request, stream=True)
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            try:
                async with client.stream("POST", url, json=payload, headers=self._headers()) as response:
                    response.raise_for_status()
                    async for line in response.aiter_lines():
                        clean = line.strip()
                        if not clean or not clean.startswith("data:"):
                            continue
                        raw_json = clean[5:].strip()
                        if not raw_json:
                            continue
                        try:
                            event = json.loads(raw_json)
                        except json.JSONDecodeError:
                            continue
                        if event.get("type") == "content_block_delta":
                            delta = event.get("delta", {})
                            if delta.get("type") == "text_delta" and delta.get("text"):
                                yield str(delta["text"])
            except (httpx.ConnectError, httpx.ConnectTimeout) as e:
                raise LLMConnectionError("Failed to connect to Anthropic API", provider=self.provider_name, original_error=e)
            except httpx.TimeoutException as e:
                raise LLMTimeoutError(f"Anthropic stream timed out after {self.timeout}s", provider=self.provider_name, original_error=e)
            except httpx.HTTPStatusError as e:
                raise self._map_http_error(e)

    async def health_check(self) -> ProviderMetadata:
        if not self.api_key:
            return ProviderMetadata(
                name=self.provider_name,
                current_model=self.model,
                is_cloud=True,
                healthy=False,
                details={"status": "missing_api_key", "error": "ANTHROPIC_API_KEY is not set"},
            )
        return ProviderMetadata(
            name=self.provider_name,
            current_model=self.model,
            is_cloud=True,
            healthy=True,
            details={"status": "configured", "base_url": self.base_url},
        )
