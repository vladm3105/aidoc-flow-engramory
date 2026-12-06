"""Unit tests for LiteLLMAdapter (LLMPort dev adapter)."""

from __future__ import annotations

import json

import httpx
import pytest

from engramory.adapters.dev.llm_litellm import LiteLLMAdapter


@pytest.mark.asyncio
async def test_embed_empty_texts() -> None:
    adapter = LiteLLMAdapter(base_url="http://mock-proxy:4000/v1")
    vectors = await adapter.embed(texts=[])
    assert vectors == []


@pytest.mark.asyncio
async def test_embed_success() -> None:
    captured_bodies: list[dict[str, object]] = []
    mock_response = {
        "data": [
            {"index": 0, "embedding": [0.1, 0.2, 0.3]},
            {"index": 1, "embedding": [0.4, 0.5, 0.6]},
        ]
    }

    def handler(request: httpx.Request) -> httpx.Response:
        captured_bodies.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json=mock_response)

    adapter = LiteLLMAdapter(
        base_url="http://mock-proxy:4000/v1",
        transport=httpx.MockTransport(handler),
    )
    vectors = await adapter.embed(texts=["hello", "world"])
    assert len(vectors) == 2
    assert vectors[0] == [0.1, 0.2, 0.3]
    assert vectors[1] == [0.4, 0.5, 0.6]
    assert len(captured_bodies) == 1
    assert captured_bodies[0]["model"] == "embed"
    assert captured_bodies[0]["dimensions"] == 1536
    await adapter.aclose()


@pytest.mark.asyncio
async def test_chat_success() -> None:
    mock_response = {
        "choices": [{"message": {"role": "assistant", "content": "Hello! I am Engramory."}}]
    }
    adapter = LiteLLMAdapter(
        base_url="http://mock-proxy:4000/v1",
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, json=mock_response)),
    )
    reply = await adapter.chat(
        messages=[{"role": "user", "content": "Hi"}],
        model="chat",
    )
    assert reply == "Hello! I am Engramory."
    await adapter.aclose()


def test_api_key_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LITELLM_API_KEY", raising=False)
    monkeypatch.setenv("LITELLM_MASTER_KEY", "secret-master-token")
    # Must NOT fall back to master key per platform policy
    adapter = LiteLLMAdapter(base_url="http://mock-proxy:4000/v1")
    assert adapter._api_key == "sk-platform-token"

    monkeypatch.setenv("LITELLM_API_KEY", "custom-virtual-token")
    adapter2 = LiteLLMAdapter(base_url="http://mock-proxy:4000/v1")
    assert adapter2._api_key == "custom-virtual-token"
