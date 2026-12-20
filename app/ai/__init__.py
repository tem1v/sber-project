"""AI/NLP-слой. Выбор экстрактора — через настройку EXTRACTOR."""

from collections.abc import Callable
from contextvars import ContextVar

from app.ai.schemas import AnalysisEnvelope, AnalysisResult, RunMeta

Extractor = Callable[[str], AnalysisResult]

# Расход последнего вызова LLM-экстрактора (токены, латентность) — для трассировки агента.
_last_usage: ContextVar[dict | None] = ContextVar("civicflow_last_llm_usage", default=None)


def pop_last_usage() -> dict | None:
    usage = _last_usage.get()
    _last_usage.set(None)
    return usage


def to_routing_taxonomy(result: AnalysisResult) -> AnalysisResult:
    """Привести темы модели к справочнику маршрутизации backend (ЖКХ, Дороги, ...).

    Модель пишет темы «жилищно-коммунальное хозяйство», «дорожное хозяйство» и т.п.,
    а правила маршрутизации в БД заведены по коротким названиям.

    Критичные обращения (угроза жизни) дополнительно получают тему «Аварийная ситуация»
    первой — по ней правило маршрутизации ведёт в ЕДДС, как и у rule_based-экстрактора.
    """
    from app.ai.schemas import Topic
    from app.core.enums import UrgencyLevel
    from app.core.taxonomy import EMERGENCY_TOPIC, canonical_topic

    topics = [t.model_copy(update={"name": canonical_topic(t.name)}) for t in result.topics]
    if result.urgency.level == UrgencyLevel.CRITICAL and all(t.name != EMERGENCY_TOPIC for t in topics):
        signals = ", ".join(result.urgency.risk_signals) or "критичная срочность"
        topics.insert(
            0,
            Topic(
                name=EMERGENCY_TOPIC,
                confidence=max(result.overall_confidence, 0.7),
                evidence=f"Признаки угрозы: {signals}"[:400],
            ),
        )
    return result.model_copy(update={"topics": topics})


def get_extractor(name: str) -> Extractor:
    if name == "rule_based":
        from app.ai.rule_based import extract

        return extract
    if name == "llm":
        # Модуль Участника 1: функция extract(text: str) -> AnalysisResult.
        from app.ai.extraction import analyze_request

        def extract(text: str) -> AnalysisResult:
            envelope = analyze_request(text)
            meta = envelope.meta
            _last_usage.set(
                {
                    "prompt_tokens": meta.prompt_tokens,
                    "completion_tokens": meta.completion_tokens,
                    "latency_ms": meta.latency_ms,
                    "model": meta.model,
                    "provider": meta.provider,
                }
            )
            result = envelope.result.model_copy(
                update={"model_version": meta.model, "prompt_version": meta.prompt_version}
            )
            return to_routing_taxonomy(result)

        return extract
    raise ValueError(f"Неизвестный экстрактор: {name}")


__all__ = ["AnalysisEnvelope", "AnalysisResult", "Extractor", "RunMeta", "get_extractor", "pop_last_usage", "to_routing_taxonomy"]
