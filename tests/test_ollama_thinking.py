import asyncio
import json

import httpx
import pytest

from llm_provider import LLMMessage, LLMRequest, OllamaProvider
from llm_provider import ollama_provider


@pytest.mark.parametrize("think", [None, False, True])
def test_ollama_only_sends_explicit_thinking_override(monkeypatch, think):
    bodies = []

    def handler(request):
        body = json.loads(request.content)
        bodies.append(body)
        data = {"message": {"content": "synthetic reply"}}
        if body["stream"]:
            return httpx.Response(200, text=json.dumps(data) + "\n")
        return httpx.Response(200, json=data)

    original = httpx.AsyncClient
    monkeypatch.setattr(ollama_provider.httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(handler), **kw))
    provider = OllamaProvider(think=think)
    request = LLMRequest(messages=[LLMMessage(role="user", content="synthetic question")])

    async def run():
        assert (await provider.chat(request)).content == "synthetic reply"
        assert [part async for part in provider.stream_chat(request)] == ["synthetic reply"]

    asyncio.run(run())
    assert [body["stream"] for body in bodies] == [False, True]
    if think is None:
        assert all("think" not in body for body in bodies)
    else:
        assert all(body["think"] is think for body in bodies)
