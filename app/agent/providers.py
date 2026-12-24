"""LLM plumbing: one OpenAI-compatible chat-completions client.

Only an admin-configured endpoint is called, and only with the configured model. The provider
key is read from settings at call time and never written to logs or returned to a client.
"""

from dataclasses import dataclass, field
from typing import Any

import aiohttp

from app.agent.text import truncate
from app.models.settings import AgentProvider, AgentSettings
from app.utils.logger import get_logger

logger = get_logger("agent-provider")


class LLMError(RuntimeError):
    """The configured provider failed; the runtime falls back to the offline planner."""


@dataclass
class LLMResult:
    content: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    finish_reason: str | None = None
    usage: dict[str, Any] = field(default_factory=dict)


def is_llm_enabled(settings: AgentSettings) -> bool:
    return settings.provider == AgentProvider.OPENAI and bool(settings.api_key)


async def chat_completion(
    settings: AgentSettings,
    messages: list[dict[str, Any]],
    *,
    tools: list[dict[str, Any]] | None = None,
    max_tokens: int | None = None,
) -> LLMResult:
    if settings.provider != AgentProvider.OPENAI:
        raise LLMError("No LLM provider is configured")
    if not settings.api_key:
        raise LLMError("The provider API key is missing")

    payload: dict[str, Any] = {
        "model": settings.model,
        "messages": messages,
        "temperature": settings.temperature,
        "max_tokens": max_tokens or settings.max_tokens,
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"

    url = settings.base_url.rstrip("/") + "/chat/completions"
    headers = {
        "Authorization": f"Bearer {settings.api_key}",
        "Content-Type": "application/json",
    }
    timeout = aiohttp.ClientTimeout(total=settings.timeout_seconds)
    try:
        async with (
            aiohttp.ClientSession(timeout=timeout) as session,
            session.post(url, json=payload, headers=headers) as response,
        ):
            body = await response.text()
            if response.status >= 400:
                raise LLMError(f"Provider answered with HTTP {response.status}: {truncate(body, 200)}")
            try:
                data = await response.json(content_type=None)
            except (ValueError, aiohttp.ContentTypeError) as exc:
                raise LLMError("Provider returned a non-JSON body") from exc
    except TimeoutError as exc:
        raise LLMError("Provider timed out") from exc
    except aiohttp.ClientError as exc:
        raise LLMError(f"Provider request failed: {exc.__class__.__name__}") from exc

    choices = data.get("choices") or []
    if not choices:
        raise LLMError("Provider returned no choices")
    message = choices[0].get("message") or {}
    tool_calls = []
    for call in message.get("tool_calls") or []:
        function = call.get("function") or {}
        tool_calls.append(
            {
                "id": call.get("id") or f"call_{len(tool_calls)}",
                "name": function.get("name") or "",
                "arguments": function.get("arguments") or "{}",
            }
        )
    return LLMResult(
        content=(message.get("content") or "").strip(),
        tool_calls=tool_calls,
        finish_reason=choices[0].get("finish_reason"),
        usage=data.get("usage") or {},
    )
