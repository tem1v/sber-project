"""Сервис анализа обращения: LLM → JSON → Pydantic → конверт с метаданными.

Ключевые свойства (ТЗ п. 5.4, 5.5):
    * невалидный JSON не роняет приложение: одна попытка починки, затем
      контролируемая ошибка `AnalysisError` с кодом;
    * пустой текст обрабатывается без вызова модели;
    * ошибки сети/авторизации превращаются в типизированные ошибки;
    * в результат попадают модель, версия промпта, латентность и токены.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from functools import lru_cache

from pydantic import ValidationError

from app.ai.llm_service import LLMClient, LLMError, LLMResponse, build_client
from app.ai.prompts import PROMPT_VERSION, build_messages, build_repair_messages
from app.ai.schemas import AddressInfo, AnalysisEnvelope, AnalysisResult, RunMeta
from app.config import Settings, get_settings

MAX_REPAIRS = 1
_TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")


class AnalysisError(RuntimeError):
    """Контролируемая ошибка анализа: UI показывает её, приложение не падает."""

    def __init__(self, message: str, *, code: str = "analysis_failed", detail: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.detail = detail


def _strip_fences(raw: str) -> str:
    text = raw.strip().lstrip("\ufeff")
    if not text.startswith("```"):
        return text
    lines = text.splitlines()
    if lines and lines[0].startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].strip().startswith("```"):
        lines = lines[:-1]
    return "\n".join(lines).strip()


def parse_json_object(raw: str) -> dict:
    """Достать JSON-объект из ответа модели, устойчиво к markdown и мусору вокруг."""
    if not raw or not raw.strip():
        raise ValueError("Пустой ответ модели")
    text = _strip_fences(raw)

    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        if start < 0:
            raise ValueError("В ответе модели нет JSON-объекта") from None
        body = text[start:]
        try:
            data, _ = json.JSONDecoder().raw_decode(body)
        except json.JSONDecodeError:
            # Частая ошибка генерации — висячая запятая перед закрывающей скобкой.
            try:
                data, _ = json.JSONDecoder().raw_decode(_TRAILING_COMMA_RE.sub(r"\1", body))
            except json.JSONDecodeError as exc:
                raise ValueError(f"Некорректный JSON: {exc.msg} (позиция {exc.pos})") from exc

    if not isinstance(data, dict):
        raise ValueError("Ожидался JSON-объект, получен другой тип")
    return data


def _format_validation_error(exc: ValidationError) -> str:
    parts: list[str] = []
    for error in exc.errors(include_url=False)[:5]:
        location = ".".join(str(item) for item in error.get("loc", ())) or "<root>"
        parts.append(f"{location}: {error.get('msg')}")
    return "; ".join(parts) or "схема не прошла валидацию"


def _empty_result() -> AnalysisResult:
    return AnalysisResult(
        summary="Текст обращения пуст: анализировать нечего.",
        address=AddressInfo(raw=None, normalized=None, confidence=0.0),
        topics=[],
        priority="normal",
        urgency={
            "level": "normal",
            "risk_signals": [],
            "requires_human_review": True,
            "reason": "Текст отсутствует, автоматический сценарий невозможен.",
        },
        missing_information=["текст обращения"],
        clarifying_questions=["Пришлите, пожалуйста, текст обращения или опишите проблему."],
        facts=[],
        assumptions=[],
        evidence=[],
        overall_confidence=0.0,
    )


class Analyzer:
    """Обёртка над LLM-клиентом, возвращающая валидированный контракт."""

    def __init__(
        self,
        client: LLMClient | None = None,
        settings: Settings | None = None,
        *,
        max_repairs: int = MAX_REPAIRS,
    ) -> None:
        self.settings = settings or get_settings()
        self.client = client or build_client(self.settings)
        self.max_repairs = max_repairs

    # ── публичный API ───────────────────────────────────────
    def analyze(
        self,
        text: str,
        *,
        channel: str | None = None,
        received_at: datetime | None = None,
    ) -> AnalysisEnvelope:
        settings = self.settings
        warnings: list[str] = []
        cleaned = (text or "").strip()

        if len(cleaned) < 2:
            return self._make_envelope(
                _empty_result(),
                provider="none",
                model="none",
                latency_ms=0,
                prompt_tokens=None,
                completion_tokens=None,
                warnings=["Текст обращения пуст — анализ не выполнялся."],
                degraded=True,
            )

        if len(cleaned) > settings.max_text_chars:
            cleaned = cleaned[: settings.max_text_chars]
            warnings.append(
                f"Текст обрезан до {settings.max_text_chars} символов перед отправкой модели."
            )

        messages = build_messages(cleaned, channel=channel, received_at=received_at)
        response = self._call(messages)
        latency_ms = response.latency_ms
        prompt_tokens = response.prompt_tokens
        completion_tokens = response.completion_tokens

        result, error, parsed = self._parse_and_validate(response.content)

        repairs = 0
        while result is None and repairs < self.max_repairs:
            repairs += 1
            repair_messages = build_repair_messages(messages, response.content, error or "неизвестная ошибка")
            repair_response = self._call(repair_messages)
            latency_ms += repair_response.latency_ms
            prompt_tokens = _sum_optional(prompt_tokens, repair_response.prompt_tokens)
            completion_tokens = _sum_optional(completion_tokens, repair_response.completion_tokens)
            response = repair_response
            result, error, parsed = self._parse_and_validate(response.content)

        if result is None:
            raise AnalysisError(
                "Модель вернула ответ, не соответствующий схеме. Обращение требует ручной проверки.",
                code="invalid_output",
                detail=f"{error}. Фрагмент ответа: {response.content[:300]!r}",
            )

        # Правило срочности могло поднять флаг детерминированно — фиксируем это в метаданных.
        raw_flag = None
        if parsed is not None:
            raw_flag = (parsed.get("urgency") or {}).get("requires_human_review")
        if raw_flag is False and result.urgency.requires_human_review:
            warnings.append("Флаг ручной проверки выставлен правилом срочности, а не моделью.")

        if response.provider == "mock":
            warnings.append("Эвристический режим: результат получен без LLM и требует проверки.")

        if result.overall_confidence < settings.low_confidence_threshold:
            warnings.append(
                f"Низкая уверенность анализа ({result.overall_confidence:.0%}) — нужна ручная проверка."
            )
        if result.urgency.level in {"high", "critical"}:
            warnings.append("Обнаружены признаки срочности — автоматический сценарий остановлен.")
        if result.missing_information:
            warnings.append("Не хватает сведений для уверенной маршрутизации.")
        if len(result.topics) > 1:
            warnings.append("В обращении несколько тем — возможно разделение.")

        return self._make_envelope(
            result,
            provider=response.provider,
            model=response.model,
            latency_ms=latency_ms,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            warnings=warnings,
            degraded=response.provider == "mock",
        )

    def close(self) -> None:
        self.client.close()

    # ── внутреннее ──────────────────────────────────────────
    def _call(self, messages: list[dict[str, str]]) -> LLMResponse:
        try:
            return self.client.complete(messages)
        except LLMError as exc:
            raise AnalysisError(
                "Сервис языковой модели недоступен. Попробуйте позже или проверьте настройки.",
                code=exc.code,
                detail=exc.detail or str(exc),
            ) from exc

    def _parse_and_validate(
        self, content: str
    ) -> tuple[AnalysisResult | None, str | None, dict | None]:
        try:
            parsed = parse_json_object(content)
        except ValueError as exc:
            return None, str(exc), None
        try:
            return AnalysisResult.model_validate(parsed), None, parsed
        except ValidationError as exc:
            return None, _format_validation_error(exc), parsed

    def _make_envelope(
        self,
        result: AnalysisResult,
        *,
        provider: str,
        model: str,
        latency_ms: int,
        prompt_tokens: int | None,
        completion_tokens: int | None,
        warnings: list[str],
        degraded: bool,
    ) -> AnalysisEnvelope:
        return AnalysisEnvelope(
            result=result,
            meta=RunMeta(
                provider=provider,
                model=model,
                prompt_version=PROMPT_VERSION,
                created_at=datetime.now(timezone.utc),
                latency_ms=latency_ms,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                degraded=degraded,
                warnings=warnings,
            ),
        )


def _sum_optional(left: int | None, right: int | None) -> int | None:
    if left is None and right is None:
        return None
    return (left or 0) + (right or 0)


@lru_cache(maxsize=1)
def get_analyzer() -> Analyzer:
    return Analyzer()


def analyze_request(
    text: str,
    *,
    channel: str | None = None,
    received_at: datetime | None = None,
    analyzer: Analyzer | None = None,
) -> AnalysisEnvelope:
    """Основная точка входа для агента и backend."""
    return (analyzer or get_analyzer()).analyze(text, channel=channel, received_at=received_at)


# Совместимый алиас: в ТЗ модуль называется и «анализ текста», и «extract_information».
analyze_text = analyze_request


def extract(text: str) -> AnalysisResult:
    """Адаптер для ``app.ai.get_extractor('llm')`` (вызов из backend Участника 2).

    Возвращает только ``AnalysisResult`` (контракт backend), но прокидывает
    модель/версию промпта из метаданных прогона для трассировки в БД.
    """
    envelope = analyze_request(text)
    return envelope.result.model_copy(
        update={
            "model_version": envelope.meta.model,
            "prompt_version": envelope.meta.prompt_version,
        }
    )
