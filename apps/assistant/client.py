"""Transport for an Anthropic- or OpenAI-compatible chat endpoint.

The browser never talks to the model provider. This module resolves the
protocol from settings, builds the request, and normalizes the reply so the
conversation loop in ``services`` is protocol-agnostic.

``AI_PROTOCOL`` may be ``anthropic``, ``openai``, or ``auto`` (the default).
``auto`` reads the configured URL: ``chat/completions`` means OpenAI, anything
else falls back to the Anthropic Messages shape.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any

import httpx
from django.conf import settings

from apps.assistant.filters import redact_text

log = logging.getLogger(__name__)


class AIError(RuntimeError):
    """The endpoint is missing, unreachable, or returned something unusable."""


@dataclass
class ToolUse:
    id: str
    name: str
    args: dict


@dataclass
class ModelTurn:
    text: str
    tool_uses: list[ToolUse] = field(default_factory=list)
    tokens: int = 0
    assistant_message: dict = field(default_factory=dict)


def protocol_name() -> str:
    choice = (getattr(settings, "AI_PROTOCOL", "auto") or "auto").strip().lower()
    if choice in {"anthropic", "openai"}:
        return choice
    url = (getattr(settings, "AI_API_URL", "") or "").lower()
    if "chat/completions" in url or "openai" in url:
        return "openai"
    return "anthropic"


def endpoint(protocol: str | None = None) -> str:
    """Return the full request URL from a full endpoint or a gateway base URL."""
    protocol = protocol or protocol_name()
    raw = (getattr(settings, "AI_API_URL", "") or "").strip()
    if not raw:
        raise AIError("No assistant endpoint is configured.")
    url = raw.rstrip("/")
    if protocol == "openai":
        if url.endswith("/chat/completions"):
            return url
        if url.endswith("/v1"):
            return f"{url}/chat/completions"
        return f"{url}/v1/chat/completions"
    if url.endswith("/messages"):
        return url
    if url.endswith("/v1"):
        return f"{url}/messages"
    return f"{url}/v1/messages"


def embeddings_endpoint() -> str:
    """Resolve the OpenAI-style embeddings endpoint for the gateway."""
    raw = (getattr(settings, "AI_EMBEDDINGS_URL", "") or "").strip()
    if not raw:
        chat_url = (getattr(settings, "AI_API_URL", "") or "").strip().rstrip("/")
        if not chat_url:
            return ""
        if chat_url.endswith("/chat/completions"):
            raw = chat_url[: -len("/chat/completions")]
        elif chat_url.endswith("/messages"):
            raw = chat_url[: -len("/messages")]
        else:
            raw = chat_url
    url = raw.rstrip("/")
    if url.endswith("/embeddings"):
        return url
    if url.endswith("/v1"):
        return f"{url}/embeddings"
    return f"{url}/v1/embeddings"


def _extra_headers() -> dict:
    extra = (getattr(settings, "AI_EXTRA_HEADERS", "") or "").strip()
    headers: dict[str, str] = {}
    if not extra:
        return headers
    try:
        parsed = json.loads(extra)
    except (TypeError, ValueError):
        log.warning("AI_EXTRA_HEADERS is not valid JSON; ignoring it")
        return headers
    if not isinstance(parsed, dict):
        return headers
    for name, value in parsed.items():
        if name.lower() in {"authorization", "x-api-key", "content-type"}:
            continue
        if isinstance(value, str):
            headers[str(name)[:60]] = value[:300]
    return headers


def _api_key() -> str:
    return (getattr(settings, "AI_API_KEY", "") or "").strip()


def headers(protocol: str | None = None) -> dict:
    protocol = protocol or protocol_name()
    key = _api_key()
    result = {"content-type": "application/json"}
    if protocol == "openai":
        result["Authorization"] = f"Bearer {key}"
    else:
        header = (getattr(settings, "AI_AUTH_HEADER", "x-api-key") or "x-api-key").strip()
        scheme = (getattr(settings, "AI_AUTH_SCHEME", "") or "").strip()
        result[header] = f"{scheme} {key}".strip() if scheme else key
        result["anthropic-version"] = getattr(settings, "AI_API_VERSION", "2023-06-01")
    result.update(_extra_headers())
    return result


def embeddings_headers() -> dict:
    """Embeddings are OpenAI-shaped even on an Anthropic chat endpoint."""
    result = {
        "content-type": "application/json",
        "Authorization": f"Bearer {_api_key()}",
    }
    result.update(_extra_headers())
    return result


def _openai_tools() -> list[dict]:
    from apps.assistant.tools import TOOL_SCHEMAS

    return [
        {
            "type": "function",
            "function": {
                "name": tool["name"],
                "description": tool["description"],
                "parameters": tool["input_schema"],
            },
        }
        for tool in TOOL_SCHEMAS
    ]


def payload(
    system: str,
    messages: list[dict],
    protocol: str | None = None,
    *,
    include_tools: bool = True,
) -> dict:
    protocol = protocol or protocol_name()
    model = getattr(settings, "AI_MODEL", "claude-sonnet-4-5")
    max_tokens = int(getattr(settings, "AI_MAX_OUTPUT_TOKENS", 700))
    if protocol == "openai":
        body = {
            "model": model,
            "max_tokens": max_tokens,
            "messages": [{"role": "system", "content": system}, *messages],
        }
        if include_tools:
            body["tools"] = _openai_tools()
            body["tool_choice"] = "auto"
        return body
    from apps.assistant.tools import TOOL_SCHEMAS

    body = {
        "model": model,
        "max_tokens": max_tokens,
        "system": system,
        "messages": messages,
    }
    if include_tools:
        body["tools"] = TOOL_SCHEMAS
    return body


def _tokens(data: dict, protocol: str) -> int:
    usage = data.get("usage") or {}
    left = "input_tokens" if protocol == "anthropic" else "prompt_tokens"
    right = "output_tokens" if protocol == "anthropic" else "completion_tokens"
    try:
        total = int(usage.get(left) or 0) + int(usage.get(right) or 0)
    except (TypeError, ValueError):
        total = 0
    if total:
        return total
    try:
        return int(usage.get("total_tokens") or 0)
    except (TypeError, ValueError):
        return 0


def _text_value(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = [
            str(item.get("text") or "")
            for item in value
            if isinstance(item, dict) and item.get("type") in {"text", "output_text"}
        ]
        return "\n\n".join(part.strip() for part in parts if part.strip())
    return ""


def _parse_anthropic(data: dict) -> ModelTurn:
    content = data.get("content")
    if not isinstance(content, list):
        raise AIError("The assistant endpoint returned an unexpected response.")
    blocks = [
        block
        for block in content
        if isinstance(block, dict) and block.get("type") in {"text", "tool_use"}
    ]
    text = "\n\n".join(
        str(block.get("text") or "").strip()
        for block in blocks
        if block.get("type") == "text" and str(block.get("text") or "").strip()
    )
    tools: list[ToolUse] = []
    for block in blocks:
        if block.get("type") != "tool_use":
            continue
        tools.append(
            ToolUse(
                id=str(block.get("id") or ""),
                name=str(block.get("name") or ""),
                args=block.get("input") if isinstance(block.get("input"), dict) else {},
            )
        )
    return ModelTurn(
        text=text,
        tool_uses=tools,
        tokens=_tokens(data, "anthropic"),
        assistant_message={"role": "assistant", "content": blocks},
    )


def _parse_openai(data: dict) -> ModelTurn:
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        raise AIError("The assistant endpoint returned an unexpected response.")
    message = choices[0].get("message") if isinstance(choices[0], dict) else None
    if not isinstance(message, dict):
        raise AIError("The assistant endpoint returned an unexpected response.")
    text = _text_value(message.get("content")) or str(message.get("refusal") or "").strip()
    tools: list[ToolUse] = []
    for call in message.get("tool_calls") or []:
        if not isinstance(call, dict):
            continue
        function = call.get("function") or {}
        if not isinstance(function, dict):
            continue
        raw_args = function.get("arguments") or {}
        if isinstance(raw_args, str):
            try:
                raw_args = json.loads(raw_args) if raw_args.strip() else {}
            except (TypeError, ValueError):
                raw_args = {}
        if not isinstance(raw_args, dict):
            raw_args = {}
        tools.append(
            ToolUse(
                id=str(call.get("id") or ""),
                name=str(function.get("name") or ""),
                args=raw_args,
            )
        )
    assistant_message = {"role": "assistant", "content": text}
    if message.get("tool_calls"):
        assistant_message["tool_calls"] = message["tool_calls"]
    return ModelTurn(
        text=text,
        tool_uses=tools,
        tokens=_tokens(data, "openai"),
        assistant_message=assistant_message,
    )


def call_model(
    system: str,
    messages: list[dict],
    protocol: str | None = None,
    *,
    include_tools: bool = True,
) -> ModelTurn:
    """One request to the configured endpoint, normalized for the chat loop."""
    protocol = protocol or protocol_name()
    url = endpoint(protocol)
    try:
        response = httpx.post(
            url,
            headers=headers(protocol),
            json=payload(system, messages, protocol, include_tools=include_tools),
            timeout=float(getattr(settings, "AI_REQUEST_TIMEOUT", 30)),
        )
    except httpx.HTTPError as exc:
        log.warning("AI endpoint unreachable: %s", type(exc).__name__)
        raise AIError("The assistant endpoint could not be reached.") from exc
    if response.status_code >= 400:
        # Never log the request or the key. A short body excerpt is useful only
        # for the platform log, and it is redacted.
        log.warning(
            "AI endpoint returned %s: %s",
            response.status_code,
            redact_text(response.text[:300]),
        )
        raise AIError("The assistant endpoint returned an error.")
    try:
        data = response.json()
    except ValueError as exc:
        raise AIError("The assistant endpoint returned an unreadable response.") from exc
    if not isinstance(data, dict):
        raise AIError("The assistant endpoint returned an unexpected response.")
    if protocol == "openai":
        return _parse_openai(data)
    return _parse_anthropic(data)


def tool_messages(turn: ModelTurn, results: list[tuple[ToolUse, str]], protocol: str | None = None) -> list[dict]:
    """Messages that carry tool output back to the model."""
    protocol = protocol or protocol_name()
    if protocol == "openai":
        return [
            {"role": "tool", "tool_call_id": tool.id, "content": body}
            for tool, body in results
        ]
    return [
        {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": tool.id,
                    "content": body,
                }
                for tool, body in results
            ],
        }
    ]


def embed(texts: list[str]) -> list[list[float]]:
    """Request embeddings from the gateway. Raises ``AIError`` on failure."""
    url = embeddings_endpoint()
    if not url:
        raise AIError("No embeddings endpoint is configured.")
    model = (getattr(settings, "AI_EMBEDDINGS_MODEL", "auto") or "auto").strip()
    try:
        response = httpx.post(
            url,
            headers=embeddings_headers(),
            json={"model": model, "input": texts},
            timeout=float(getattr(settings, "AI_EMBEDDINGS_TIMEOUT", 10)),
        )
    except httpx.HTTPError as exc:
        raise AIError("The embeddings endpoint could not be reached.") from exc
    if response.status_code >= 400:
        log.warning("Embeddings endpoint returned %s", response.status_code)
        raise AIError("The embeddings endpoint returned an error.")
    try:
        data = response.json()
        rows = sorted(data.get("data") or [], key=lambda row: row.get("index", 0))
        vectors = [row.get("embedding") for row in rows]
    except (ValueError, TypeError, AttributeError) as exc:
        raise AIError("The embeddings endpoint returned an unreadable response.") from exc
    if len(vectors) != len(texts) or not all(isinstance(row, list) and row for row in vectors):
        raise AIError("The embeddings endpoint returned an unexpected response.")
    return vectors
