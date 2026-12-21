"""Клиент LLM для агента: chat completions с вызовом инструментов (function calling).

Поддерживаются:
* OpenAI-совместимый API (`tools` / `tool_calls`) — в т.ч. GigaChat через cloud.ru;
* нативный GigaChat API (`functions` / `function_call`);
* запасной протокол «JSON в тексте», если провайдер не умеет function calling:
  модель отвечает объектом {"tool": ..., "arguments": {...}, "reason": ...}.

Ошибки сети/авторизации → `LLMError` (агент превращает их в 503 LLM_UNAVAILABLE).
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

from app.ai.extraction import parse_json_object
from app.ai.llm_service import LLMAuthError, LLMError, LLMUnavailableError, retry_delay
from app.core.config import Settings

_RETRYABLE = {408, 409, 425, 429, 500, 502, 503, 504}


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any] | None  # None — аргументы не разобрались как JSON
    raw_arguments: str = ""


@dataclass
class AgentReply:
    content: str
    tool_calls: list[ToolCall]
    model: str
    latency_ms: int
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    cached_tokens: int | None = None
    # сообщение ассистента в формате провайдера — добавляется в историю диалога как есть
    assistant_message: dict[str, Any] = field(default_factory=dict)

    def usage(self) -> dict[str, Any]:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "cached_tokens": self.cached_tokens,
            "latency_ms": self.latency_ms,
            "model": self.model,
        }


class AgentLLM(Protocol):
    mode: str  # "tools" | "functions" | "json"

    def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> AgentReply: ...

    def tool_result_message(self, call: ToolCall, content: str) -> dict[str, Any]: ...


def _parse_args(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, dict):
        return raw
    if raw in (None, ""):
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


JSON_PROTOCOL = (
    "Твой ответ — ровно один JSON-объект без пояснений вокруг: "
    '{"tool": "<имя инструмента>", "arguments": {...}, "reason": "<зачем, одно предложение>"}. '
    "Доступные инструменты (JSON Schema аргументов):\n"
)


def json_protocol_prompt(tools: list[dict[str, Any]]) -> str:
    return JSON_PROTOCOL + json.dumps(tools, ensure_ascii=False)


def reply_from_json_text(content: str) -> list[ToolCall]:
    try:
        data = parse_json_object(content)
    except ValueError:
        return []
    name = data.get("tool") or data.get("name")
    if not isinstance(name, str):
        return []
    args = data.get("arguments")
    parsed = _parse_args(args) if args is not None else {}
    if parsed is not None and isinstance(data.get("reason"), str) and "reason" not in parsed:
        parsed = {**parsed, "reason": data["reason"][:300]}
    return [ToolCall(id=f"json-{uuid.uuid4().hex[:8]}", name=name, arguments=parsed, raw_arguments=json.dumps(args))]


class _HttpChat:
    def __init__(self, settings: Settings) -> None:
        self._attempts = settings.llm_max_retries + 1
        self._temperature = settings.llm_temperature
        self._max_tokens = min(settings.llm_max_tokens, 1000)  # агенту хватает короткого ответа

    def _post(self, http: httpx.Client, url: str, headers: dict[str, str], payload: dict) -> httpx.Response:
        last: Exception | None = None
        for attempt in range(self._attempts):
            try:
                response = http.post(url, headers=headers, json=payload)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last = exc
                time.sleep(min(2.0, 0.5 * 2**attempt))
                continue
            if response.status_code in {401, 403}:
                raise LLMAuthError("Провайдер отклонил ключ", detail=response.text[:300])
            if response.status_code in _RETRYABLE and attempt + 1 < self._attempts:
                time.sleep(retry_delay(attempt, response))  # на 429 — дольше, с учётом Retry-After
                continue
            return response
        raise LLMUnavailableError("LLM недоступна (таймаут или сеть)", detail=str(last))


class OpenAIToolsLLM(_HttpChat):
    """OpenAI-совместимый chat/completions с tools. Если tools не поддержаны — переходит в json-режим."""

    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        if not settings.openai_api_key:
            raise LLMAuthError("OPENAI_API_KEY не задан")
        self.model = settings.openai_model
        self._url = settings.openai_base_url.rstrip("/") + "/chat/completions"
        self._headers = {
            "Authorization": f"Bearer {settings.openai_api_key.get_secret_value()}",
            "Content-Type": "application/json",
        }
        self._http = httpx.Client(timeout=settings.llm_timeout_seconds)
        self.mode = "tools"

    def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> AgentReply:
        started = time.perf_counter()
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": self._temperature,
            "max_tokens": self._max_tokens,
        }
        if self.mode == "tools":
            payload["tools"] = [{"type": "function", "function": t} for t in tools]
            payload["tool_choice"] = "auto"
        else:
            payload["messages"] = [{"role": "system", "content": json_protocol_prompt(tools)}, *messages]

        response = self._post(self._http, self._url, self._headers, payload)
        if response.status_code == 400 and self.mode == "tools" and "tool" in response.text.lower():
            self.mode = "json"  # провайдер не умеет function calling
            return self.chat(messages, tools)
        if response.status_code >= 400:
            raise LLMUnavailableError(f"LLM вернула HTTP {response.status_code}", detail=response.text[:300])

        data = response.json()
        message = ((data.get("choices") or [{}])[0]).get("message") or {}
        content = message.get("content") or ""
        if self.mode == "tools":
            calls = [
                ToolCall(
                    id=c.get("id") or f"call-{uuid.uuid4().hex[:8]}",
                    name=(c.get("function") or {}).get("name", ""),
                    arguments=_parse_args((c.get("function") or {}).get("arguments")),
                    raw_arguments=str((c.get("function") or {}).get("arguments") or ""),
                )
                for c in message.get("tool_calls") or []
            ]
            assistant = {"role": "assistant", "content": content or None}
            if message.get("tool_calls"):
                assistant["tool_calls"] = message["tool_calls"]
        else:
            calls = reply_from_json_text(content)
            assistant = {"role": "assistant", "content": content}

        usage = data.get("usage") or {}
        details = usage.get("prompt_tokens_details") or {}
        return AgentReply(
            content=content,
            tool_calls=calls,
            model=data.get("model") or self.model,
            latency_ms=int((time.perf_counter() - started) * 1000),
            prompt_tokens=usage.get("prompt_tokens"),
            completion_tokens=usage.get("completion_tokens"),
            cached_tokens=details.get("cached_tokens") if isinstance(details, dict) else None,
            assistant_message=assistant,
        )

    def tool_result_message(self, call: ToolCall, content: str) -> dict[str, Any]:
        if self.mode == "tools":
            return {"role": "tool", "tool_call_id": call.id, "content": content}
        return {"role": "user", "content": f"Результат инструмента {call.name}: {content}"}


class GigaChatFunctionsLLM(_HttpChat):
    """Нативный GigaChat API: functions / function_call (по одному вызову за ответ)."""

    mode = "functions"

    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        from app.ai.llm_service import GigaChatClient

        self._client = GigaChatClient(settings)  # OAuth-токен и TLS-настройки — оттуда
        self.model = settings.llm_model
        self._url = settings.gigachat_base_url.rstrip("/") + "/chat/completions"

    def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> AgentReply:
        started = time.perf_counter()
        payload = {
            "model": self.model,
            "messages": messages,
            "functions": tools,
            "function_call": "auto",
            "temperature": self._temperature,
            "max_tokens": self._max_tokens,
        }
        headers = {
            "Authorization": f"Bearer {self._client._access_token()}",
            "Content-Type": "application/json",
        }
        response = self._post(self._client._http, self._url, headers, payload)
        if response.status_code >= 400:
            raise LLMUnavailableError(f"GigaChat вернул HTTP {response.status_code}", detail=response.text[:300])
        data = response.json()
        message = ((data.get("choices") or [{}])[0]).get("message") or {}
        fc = message.get("function_call")
        calls = []
        if fc:
            calls.append(
                ToolCall(
                    id=message.get("functions_state_id") or f"fc-{uuid.uuid4().hex[:8]}",
                    name=fc.get("name", ""),
                    arguments=_parse_args(fc.get("arguments")),
                    raw_arguments=json.dumps(fc.get("arguments"), ensure_ascii=False),
                )
            )
        assistant = {k: v for k, v in message.items() if k in {"role", "content", "function_call", "functions_state_id"}}
        assistant.setdefault("role", "assistant")
        assistant.setdefault("content", "")
        usage = data.get("usage") or {}
        return AgentReply(
            content=message.get("content") or "",
            tool_calls=calls,
            model=data.get("model") or self.model,
            latency_ms=int((time.perf_counter() - started) * 1000),
            prompt_tokens=usage.get("prompt_tokens"),
            completion_tokens=usage.get("completion_tokens"),
            cached_tokens=usage.get("precached_prompt_tokens"),
            assistant_message=assistant,
        )

    def tool_result_message(self, call: ToolCall, content: str) -> dict[str, Any]:
        return {"role": "function", "name": call.name, "content": content}


def build_agent_llm(settings: Settings) -> AgentLLM:
    provider = settings.resolved_provider()
    if provider == "openai":
        return OpenAIToolsLLM(settings)
    if provider == "gigachat":
        return GigaChatFunctionsLLM(settings)
    raise LLMAuthError(settings.degradation_reason() or "LLM не настроена (LLM_PROVIDER=mock)")


__all__ = [
    "AgentLLM",
    "AgentReply",
    "GigaChatFunctionsLLM",
    "LLMError",
    "OpenAIToolsLLM",
    "ToolCall",
    "build_agent_llm",
    "json_protocol_prompt",
    "reply_from_json_text",
]
