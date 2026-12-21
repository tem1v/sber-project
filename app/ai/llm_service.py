"""Клиенты LLM: GigaChat, OpenAI-совместимый API и mock.

Требования ТЗ п. 5.4, реализованные здесь:
    * параметры модели — в конфигурации;
    * таймауты, обработка ошибок API и ограниченные повторы;
    * ключи только из окружения (SecretStr, не логируются);
    * фиксация модели/провайдера/латентности/токенов в ответе.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Protocol

import httpx

from app.ai.heuristics import estimate_tokens, heuristic_analysis_dict
from app.config import Settings, get_settings

logger = logging.getLogger(__name__)

_RETRYABLE_STATUS = frozenset({408, 409, 425, 429, 500, 502, 503, 504})
_TEXT_START = "<<<НАЧАЛО ТЕКСТА ОБРАЩЕНИЯ>>>"
_TEXT_END = "<<<КОНЕЦ ТЕКСТА ОБРАЩЕНИЯ>>>"


class LLMError(RuntimeError):
    """Базовая ошибка LLM-слоя (не приводит к падению приложения)."""

    code = "llm_error"

    def __init__(self, message: str, *, detail: str | None = None) -> None:
        super().__init__(message)
        self.detail = detail


class LLMUnavailableError(LLMError):
    """Провайдер недоступен: сеть, таймаут, 5xx, исчерпаны повторы."""

    code = "llm_unavailable"


class LLMAuthError(LLMError):
    """Ошибка авторизации: неверный/просроченный ключ."""

    code = "llm_auth_error"


@dataclass(frozen=True)
class LLMResponse:
    content: str
    model: str
    provider: str
    latency_ms: int
    prompt_tokens: int | None = None
    completion_tokens: int | None = None


class LLMClient(Protocol):
    name: str
    model: str

    def complete(self, messages: list[dict[str, str]]) -> LLMResponse: ...

    def close(self) -> None: ...


RATE_LIMIT_MAX_WAIT_S = 15.0


def _retry_delay(attempt: int, response: "httpx.Response | None" = None) -> float:
    """Пауза перед повтором. На 429 (лимит провайдера) ждём дольше и учитываем Retry-After."""
    if response is not None and response.status_code == 429:
        retry_after = response.headers.get("Retry-After", "")
        try:
            return min(RATE_LIMIT_MAX_WAIT_S, max(0.0, float(retry_after)))
        except ValueError:
            return min(RATE_LIMIT_MAX_WAIT_S, 2.0 * (2**attempt))
    return min(4.0, 0.6 * (2**attempt))


def retry_delay(attempt: int, response: "httpx.Response | None" = None) -> float:
    return _retry_delay(attempt, response)


def _backoff(attempt: int, response: "httpx.Response | None" = None) -> None:
    time.sleep(_retry_delay(attempt, response))


class GigaChatClient:
    """GigaChat API: OAuth-токен с кэшированием + chat/completions."""

    name = "gigachat"

    def __init__(self, settings: Settings) -> None:
        if not settings.gigachat_auth_key:
            raise LLMAuthError("GIGACHAT_AUTH_KEY не задан")
        self.model = settings.llm_model
        self._auth_key = settings.gigachat_auth_key.get_secret_value()
        self._scope = settings.gigachat_scope
        self._oauth_url = settings.gigachat_oauth_url
        self._base_url = settings.gigachat_base_url.rstrip("/")
        self._temperature = settings.llm_temperature
        self._max_tokens = settings.llm_max_tokens
        self._attempts = settings.llm_max_retries + 1
        self._verify = settings.gigachat_ca_bundle or settings.gigachat_verify_ssl
        self._http = httpx.Client(timeout=settings.llm_timeout_seconds, verify=self._verify)
        self._lock = threading.Lock()
        self._token: str | None = None
        self._expires_at: float = 0.0

    # ── токен ───────────────────────────────────────────────
    def _access_token(self) -> str:
        with self._lock:
            if self._token and time.time() < self._expires_at - 60:
                return self._token
            try:
                response = self._http.post(
                    self._oauth_url,
                    headers={
                        "Authorization": f"Basic {self._auth_key}",
                        "RqUID": str(uuid.uuid4()),
                        "Content-Type": "application/x-www-form-urlencoded",
                        "Accept": "application/json",
                    },
                    data={"scope": self._scope},
                )
            except httpx.HTTPError as exc:
                raise LLMUnavailableError("Не удалось получить токен GigaChat", detail=str(exc)) from exc
            if response.status_code in {401, 403}:
                raise LLMAuthError(
                    "GigaChat отклонил Authorization key",
                    detail="Проверьте GIGACHAT_AUTH_KEY и GIGACHAT_SCOPE.",
                )
            if response.status_code >= 400:
                raise LLMUnavailableError(
                    f"OAuth GigaChat вернул HTTP {response.status_code}",
                    detail=response.text[:300],
                )
            payload = response.json()
            self._token = payload["access_token"]
            expires_at = payload.get("expires_at")
            # expires_at приходит в миллисекундах epoch
            self._expires_at = float(expires_at) / 1000 if expires_at else time.time() + 1500
            return self._token

    def _invalidate_token(self) -> None:
        with self._lock:
            self._token = None
            self._expires_at = 0.0

    # ── запрос ──────────────────────────────────────────────
    def _post_chat(self, payload: dict, headers: dict[str, str]) -> httpx.Response:
        return self._http.post(
            f"{self._base_url}/chat/completions",
            headers=headers,
            json=payload,
        )

    def complete(self, messages: list[dict[str, str]]) -> LLMResponse:
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": self._temperature,
            "max_tokens": self._max_tokens,
        }
        started = time.perf_counter()
        last_error: Exception | None = None

        for attempt in range(self._attempts):
            try:
                headers = {
                    "Authorization": f"Bearer {self._access_token()}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                }
                response = self._post_chat(payload, headers)
                if response.status_code == 401 and attempt == 0:
                    # Токен мог истечь или быть отозван — обновляем один раз.
                    self._invalidate_token()
                    headers["Authorization"] = f"Bearer {self._access_token()}"
                    response = self._post_chat(payload, headers)
                if response.status_code in {401, 403}:
                    raise LLMAuthError(
                        "GigaChat отклонил запрос",
                        detail=response.text[:300],
                    )
                if response.status_code >= 400:
                    if response.status_code in _RETRYABLE_STATUS and attempt + 1 < self._attempts:
                        last_error = LLMUnavailableError(
                            f"GigaChat вернул HTTP {response.status_code}",
                            detail=response.text[:300],
                        )
                        logger.warning("GigaChat HTTP %s, повтор %s", response.status_code, attempt + 1)
                        _backoff(attempt, response)
                        continue
                    raise LLMUnavailableError(
                        f"GigaChat вернул HTTP {response.status_code}",
                        detail=response.text[:300],
                    )
                data = response.json()
                choice = (data.get("choices") or [{}])[0]
                content = (choice.get("message") or {}).get("content") or ""
                usage = data.get("usage") or {}
                return LLMResponse(
                    content=content,
                    model=data.get("model") or self.model,
                    provider=self.name,
                    latency_ms=int((time.perf_counter() - started) * 1000),
                    prompt_tokens=usage.get("prompt_tokens"),
                    completion_tokens=usage.get("completion_tokens"),
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = exc
                if attempt + 1 < self._attempts:
                    logger.warning("GigaChat сеть: %s, повтор %s", exc.__class__.__name__, attempt + 1)
                    _backoff(attempt)
                    continue
                raise LLMUnavailableError(
                    "GigaChat недоступен (таймаут или сеть)",
                    detail=str(exc),
                ) from exc

        raise LLMUnavailableError("GigaChat недоступен после повторов", detail=str(last_error))

    def close(self) -> None:
        self._http.close()


class OpenAICompatClient:
    """OpenAI-совместимый /chat/completions (OpenAI, OpenRouter, DeepSeek, vLLM)."""

    name = "openai"

    def __init__(self, settings: Settings) -> None:
        if not settings.openai_api_key:
            raise LLMAuthError("OPENAI_API_KEY не задан")
        self.model = settings.openai_model
        self._api_key = settings.openai_api_key.get_secret_value()
        self._base_url = settings.openai_base_url.rstrip("/")
        self._temperature = settings.llm_temperature
        self._max_tokens = settings.llm_max_tokens
        self._json_mode = settings.openai_json_mode
        self._attempts = settings.llm_max_retries + 1
        self._http = httpx.Client(timeout=settings.llm_timeout_seconds)
        self._json_mode_supported = self._json_mode

    def complete(self, messages: list[dict[str, str]]) -> LLMResponse:
        started = time.perf_counter()
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        payload: dict = {
            "model": self.model,
            "messages": messages,
            "temperature": self._temperature,
            "max_tokens": self._max_tokens,
        }
        if self._json_mode_supported:
            payload["response_format"] = {"type": "json_object"}

        last_error: Exception | None = None
        for attempt in range(self._attempts):
            try:
                response = self._http.post(
                    f"{self._base_url}/chat/completions", headers=headers, json=payload
                )
                if (
                    response.status_code == 400
                    and "response_format" in payload
                    and "response_format" in response.text.lower()
                ):
                    # Провайдер не поддерживает JSON mode — повторяем без него.
                    self._json_mode_supported = False
                    payload.pop("response_format", None)
                    continue
                if response.status_code in {401, 403}:
                    raise LLMAuthError("Провайдер отклонил API-ключ", detail=response.text[:300])
                if response.status_code >= 400:
                    if response.status_code in _RETRYABLE_STATUS and attempt + 1 < self._attempts:
                        last_error = LLMUnavailableError(
                            f"LLM вернула HTTP {response.status_code}", detail=response.text[:300]
                        )
                        _backoff(attempt, response)
                        continue
                    raise LLMUnavailableError(
                        f"LLM вернула HTTP {response.status_code}", detail=response.text[:300]
                    )
                data = response.json()
                choice = (data.get("choices") or [{}])[0]
                content = (choice.get("message") or {}).get("content") or ""
                usage = data.get("usage") or {}
                return LLMResponse(
                    content=content,
                    model=data.get("model") or self.model,
                    provider=self.name,
                    latency_ms=int((time.perf_counter() - started) * 1000),
                    prompt_tokens=usage.get("prompt_tokens"),
                    completion_tokens=usage.get("completion_tokens"),
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = exc
                if attempt + 1 < self._attempts:
                    _backoff(attempt)
                    continue
                raise LLMUnavailableError("LLM недоступна (таймаут или сеть)", detail=str(exc)) from exc

        raise LLMUnavailableError("LLM недоступна после повторов", detail=str(last_error))

    def close(self) -> None:
        self._http.close()


class MockLLMClient:
    """Детерминированный «LLM» для демо/тестов: те же сообщения, тот же JSON-контракт."""

    name = "mock"
    model = "heuristic-demo-analyzer"

    def __init__(self) -> None:
        self.calls: list[list[dict[str, str]]] = []

    def complete(self, messages: list[dict[str, str]]) -> LLMResponse:
        self.calls.append(messages)
        text = _extract_appeal_text(messages)
        content = json.dumps(heuristic_analysis_dict(text), ensure_ascii=False)
        return LLMResponse(
            content=content,
            model=self.model,
            provider=self.name,
            latency_ms=0,
            prompt_tokens=estimate_tokens(*[m.get("content", "") for m in messages]),
            completion_tokens=estimate_tokens(content),
        )

    def close(self) -> None:
        return None


def _extract_appeal_text(messages: list[dict[str, str]]) -> str:
    """Достать текст обращения из user-сообщения (для mock-клиента)."""
    for message in reversed(messages):
        content = message.get("content", "")
        if _TEXT_START in content and _TEXT_END in content:
            after = content.split(_TEXT_START, 1)[1]
            return after.split(_TEXT_END, 1)[0].strip()
    for message in reversed(messages):
        if message.get("role") == "user":
            return message.get("content", "")
    return ""


def build_client(settings: Settings | None = None) -> LLMClient:
    """Создать клиент по конфигурации; при отсутствии ключа — mock с предупреждением."""
    settings = settings or get_settings()
    provider = settings.resolved_provider()
    if provider == "gigachat":
        return GigaChatClient(settings)
    if provider == "openai":
        return OpenAICompatClient(settings)
    reason = settings.degradation_reason()
    if reason:
        logger.warning("LLM провайдер деградировал в mock: %s", reason)
    return MockLLMClient()
