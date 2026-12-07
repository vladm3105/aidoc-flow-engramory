"""LiteLLMAdapter — LLMPort dev/stage adapter via the LiteLLM proxy (ADR-04).

Satisfies the LLMPort protocol using lazy per-event-loop ``httpx.AsyncClient``
connection pooling (keep-alive connections + bounded pool limits) against
LiteLLM's OpenAI-compatible endpoints (/v1/embeddings, /v1/chat/completions, and
/v1/audio/transcriptions).
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import uuid
import weakref
from collections.abc import Mapping, Sequence
from typing import Any

import httpx

from engramory.core.circuit_breaker import CircuitBreaker, CircuitOpenError

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "http://localhost:4000/v1"
DEFAULT_EMBED_MODEL = "embed"
DEFAULT_EMBED_DIMS = 1536
DEFAULT_CHAT_MODEL = "chat"
DEFAULT_VISION_MODEL = "vision"
DEFAULT_AUDIO_MODEL = "audio-transcribe"
MAX_VISION_IMAGE_BYTES = 20 * 1024 * 1024  # 20 MiB per-frame vision payload guard
MAX_AUDIO_BYTES = 25 * 1024 * 1024  # 25 MiB per-window audio payload guard
MAX_RESPONSE_BYTES = 16 * 1024 * 1024  # 16 MiB HTTP response body guard


def _strip_crlf(value: str) -> str:
    return value.replace("\r", "").replace("\n", "").replace('"', "")


class LiteLLMAdapter:
    """Pooled async LLMPort implementation talking to the local/staging LiteLLM proxy."""

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        default_embed_model: str | None = None,
        default_embed_dims: int | None = None,
        default_chat_model: str | None = None,
        default_vision_model: str | None = None,
        default_audio_model: str | None = None,
        timeout_sec: float | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        circuit_breaker: CircuitBreaker | None = None,
        cb_failure_threshold: int | None = None,
        cb_recovery_timeout_sec: float | None = None,
    ) -> None:
        raw_url = base_url or os.getenv("LITELLM_BASE_URL") or DEFAULT_BASE_URL
        clean_url = raw_url.rstrip("/")
        if not clean_url.endswith("/v1"):
            clean_url = f"{clean_url}/v1"
        self._base_url = clean_url
        self._api_key = api_key or os.getenv("LITELLM_API_KEY", "sk-platform-token")
        self._default_embed_model = default_embed_model or os.getenv(
            "ENGRAMORY_EMBED_MODEL", DEFAULT_EMBED_MODEL
        )
        self._embed_model = self._default_embed_model
        env_dims = os.getenv("ENGRAMORY_EMBED_DIMS")
        self._default_embed_dims = (
            default_embed_dims
            if default_embed_dims is not None
            else (int(env_dims) if env_dims else DEFAULT_EMBED_DIMS)
        )
        self._default_chat_model = default_chat_model or os.getenv(
            "ENGRAMORY_CHAT_MODEL", DEFAULT_CHAT_MODEL
        )
        self._default_vision_model = default_vision_model or os.getenv(
            "ENGRAMORY_VISION_MODEL", DEFAULT_VISION_MODEL
        )
        self._default_audio_model = default_audio_model or os.getenv(
            "ENGRAMORY_AUDIO_MODEL", DEFAULT_AUDIO_MODEL
        )
        env_timeout = os.getenv("ENGRAMORY_TIMEOUT_SEC")
        self._timeout_sec = (
            timeout_sec
            if timeout_sec is not None
            else (float(env_timeout) if env_timeout else 30.0)
        )
        self._transport = transport
        self._clients: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient] = (
            weakref.WeakKeyDictionary()
        )
        thresh = (
            int(cb_failure_threshold)
            if cb_failure_threshold is not None
            else int(os.getenv("ENGRAMORY_LLM_CB_THRESHOLD", "5"))
        )
        reset_sec = (
            float(cb_recovery_timeout_sec)
            if cb_recovery_timeout_sec is not None
            else float(os.getenv("ENGRAMORY_LLM_CB_RESET_SEC", "30.0"))
        )
        self._breaker = circuit_breaker or CircuitBreaker(
            "litellm",
            failure_threshold=thresh,
            recovery_timeout_sec=reset_sec,
        )

    @property
    def embed_model(self) -> str:
        """Configured default embedding model name."""
        return str(self._default_embed_model)

    def _validated_url(self, endpoint: str) -> str:
        url = f"{self._base_url}/{endpoint.lstrip('/')}"
        if not url.startswith(("http://", "https://")):
            raise ValueError(f"LiteLLM base_url must use http:// or https://: {url!r}")
        return url

    def _client(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        client = self._clients.get(loop)
        if client is None or client.is_closed or loop.is_closed():
            limits = httpx.Limits(
                max_connections=64,
                max_keepalive_connections=32,
                keepalive_expiry=30.0,
            )
            timeout = httpx.Timeout(self._timeout_sec, connect=min(10.0, self._timeout_sec))
            kwargs: dict[str, Any] = {"limits": limits, "timeout": timeout}
            if self._transport is not None:
                kwargs["transport"] = self._transport
            client = httpx.AsyncClient(**kwargs)
            self._clients[loop] = client
        return client

    async def _stream_post(
        self, url: str, *, content: bytes, headers: Mapping[str, str]
    ) -> dict[str, Any]:
        if not self._breaker.allow_request():
            raise CircuitOpenError("LiteLLMAdapter circuit breaker is open")
        client = self._client()
        try:
            async with client.stream("POST", url, content=content, headers=headers) as resp:
                resp.raise_for_status()
                buf = bytearray()
                async for chunk in resp.aiter_bytes():
                    buf.extend(chunk)
                    if len(buf) > MAX_RESPONSE_BYTES:
                        raise RuntimeError(
                            f"LiteLLM response exceeds MAX_RESPONSE_BYTES ({MAX_RESPONSE_BYTES})"
                        )
                parsed = json.loads(buf.decode("utf-8"))
        except asyncio.CancelledError:
            self._breaker.record_cancelled()
            raise
        except Exception:
            self._breaker.record_failure()
            raise
        self._breaker.record_success()
        return parsed  # type: ignore[no-any-return]  # reason: json.loads returns Any and caller validates keys

    async def _post_json(self, endpoint: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        url = self._validated_url(endpoint)
        data = json.dumps(payload).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self._api_key}",
        }
        return await self._stream_post(url, content=data, headers=headers)

    async def _post_multipart(
        self,
        endpoint: str,
        *,
        fields: Mapping[str, str],
        file_field: str,
        filename: str,
        mime_type: str,
        file_bytes: bytes,
    ) -> dict[str, Any]:
        url = self._validated_url(endpoint)
        boundary = f"----EngramoryBoundary{uuid.uuid4().hex}"
        body = bytearray()
        for k, v in fields.items():
            safe_k = _strip_crlf(str(k))
            safe_v = str(v).replace("\r", "").replace("\n", "")
            body.extend(f"--{boundary}\r\n".encode())
            body.extend(f'Content-Disposition: form-data; name="{safe_k}"\r\n\r\n'.encode())
            body.extend(f"{safe_v}\r\n".encode())

        safe_field = _strip_crlf(file_field)
        safe_name = _strip_crlf(filename)
        safe_mime = str(mime_type).replace("\r", "").replace("\n", "")
        body.extend(f"--{boundary}\r\n".encode())
        body.extend(
            (
                f'Content-Disposition: form-data; name="{safe_field}"; filename="{safe_name}"\r\n'
            ).encode()
        )
        body.extend(f"Content-Type: {safe_mime}\r\n\r\n".encode())
        body.extend(file_bytes)
        body.extend(f"\r\n--{boundary}--\r\n".encode())

        headers = {
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Authorization": f"Bearer {self._api_key}",
        }
        return await self._stream_post(url, content=bytes(body), headers=headers)

    async def aclose(self) -> None:
        """Close loop-local pooled httpx.AsyncClient instances bound to active loops."""
        items = list(self._clients.items())
        self._clients.clear()
        for owner_loop, client in items:
            try:
                if not owner_loop.is_closed() and not client.is_closed:
                    await client.aclose()
            except Exception as exc:  # noqa: BLE001  # reason: close() must not raise during adapter teardown
                logger.debug("LiteLLMAdapter client close ignored: %s", exc)

    async def close(self) -> None:
        await self.aclose()

    async def chat(
        self,
        *,
        messages: Sequence[Mapping[str, Any]],
        model: str = "chat",
        temperature: float = 0.0,
    ) -> str:
        """Return the assistant completion for a list of role/content messages."""
        model_clean = (model or "").strip()
        chosen_model = (
            self._default_chat_model if model_clean in {"chat", "default", ""} else model_clean
        )
        payload = {
            "model": chosen_model,
            "messages": list(messages),
            "temperature": temperature,
        }
        res = await self._post_json("chat/completions", payload)
        choices = res.get("choices", [])
        if not choices:
            raise RuntimeError(f"LiteLLM chat response contained no choices: {res}")
        msg = choices[0].get("message", {})
        return str(msg.get("content", ""))

    async def embed(
        self,
        *,
        texts: Sequence[str],
        model: str = "embed",
    ) -> Sequence[Sequence[float]]:
        """Return one embedding vector per input text."""
        if not texts:
            return []
        chosen_model = (
            self._default_embed_model if (model == "embed" or model == "default") else model
        )
        payload: dict[str, Any] = {
            "model": chosen_model,
            "input": list(texts),
        }
        if self._default_embed_dims:
            payload["dimensions"] = self._default_embed_dims
        res = await self._post_json("embeddings", payload)
        data = res.get("data", [])
        if len(data) != len(texts):
            raise RuntimeError(
                f"LiteLLM embed returned {len(data)} embeddings for {len(texts)} inputs"
            )
        sorted_data = sorted(data, key=lambda item: int(item.get("index", 0)))
        return [item["embedding"] for item in sorted_data]

    async def describe_image(
        self,
        *,
        image_bytes: bytes,
        mime_type: str = "image/png",
        prompt: str = (
            "Describe this image in structured Markdown, including any visible text (OCR), "
            "architectural components, data flows, or tables."
        ),
        model: str = "vision",
    ) -> str:
        """Send an OpenAI-compatible vision chat completion request via LiteLLM."""
        if not image_bytes:
            raise ValueError("describe_image requires non-empty image_bytes")
        if len(image_bytes) > MAX_VISION_IMAGE_BYTES:
            raise ValueError(
                f"image_bytes size {len(image_bytes)} exceeds MAX_VISION_IMAGE_BYTES "
                f"({MAX_VISION_IMAGE_BYTES})"
            )
        chosen_model = str(self._default_vision_model or "vision") if model == "vision" else model
        b64 = base64.b64encode(image_bytes).decode("ascii")
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime_type};base64,{b64}"},
                    },
                ],
            }
        ]
        return await self.chat(messages=messages, model=chosen_model, temperature=0.0)

    async def transcribe_audio(
        self,
        *,
        audio_bytes: bytes,
        filename: str = "audio.wav",
        mime_type: str = "audio/wav",
        model: str = "audio-transcribe",
    ) -> dict[str, Any]:
        """Send multipart audio transcription request to /v1/audio/transcriptions."""
        if not audio_bytes:
            raise ValueError("transcribe_audio requires non-empty audio_bytes")
        if len(audio_bytes) > MAX_AUDIO_BYTES:
            raise ValueError(
                f"audio_bytes size {len(audio_bytes)} exceeds MAX_AUDIO_BYTES ({MAX_AUDIO_BYTES})"
            )
        chosen_model = (
            str(self._default_audio_model or "audio-transcribe")
            if model == "audio-transcribe"
            else model
        )
        res = await self._post_multipart(
            "audio/transcriptions",
            fields={"model": chosen_model, "response_format": "verbose_json"},
            file_field="file",
            filename=filename,
            mime_type=mime_type,
            file_bytes=audio_bytes,
        )
        return {
            "text": str(res.get("text", "")),
            "segments": list(res.get("segments", [])),
        }
