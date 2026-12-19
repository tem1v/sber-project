"""Детерминированные правила поверх результата анализа.

Guardrails как отдельный слой — зона Участника 3, но интерфейс обязан показывать
предупреждения уже сейчас. Здесь только чтение результата: никаких изменений
полей и никаких решений за сотрудника.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from app.ai.schemas import URGENT_LEVELS, AnalysisEnvelope
from app.config import Settings, get_settings


class Severity(str, Enum):
    info = "info"
    warning = "warning"
    critical = "critical"


@dataclass(frozen=True)
class ReviewWarning:
    code: str
    message: str
    severity: Severity


def collect_warnings(
    envelope: AnalysisEnvelope,
    settings: Settings | None = None,
) -> list[ReviewWarning]:
    settings = settings or get_settings()
    result = envelope.result
    warnings: list[ReviewWarning] = []

    if envelope.meta.degraded:
        warnings.append(
            ReviewWarning(
                "degraded",
                "Анализ выполнен эвристикой без LLM — проверьте поля особенно внимательно.",
                Severity.info,
            )
        )
    if result.overall_confidence < settings.low_confidence_threshold:
        warnings.append(
            ReviewWarning(
                "low_confidence",
                f"Низкая уверенность анализа: {result.overall_confidence:.0%} "
                f"(порог {settings.low_confidence_threshold:.0%}). Маршрут нельзя принимать автоматически.",
                Severity.critical,
            )
        )
    if result.urgency.level in URGENT_LEVELS:
        signals = ", ".join(result.urgency.risk_signals) or "признаки не перечислены"
        warnings.append(
            ReviewWarning(
                "urgent",
                f"Срочность «{result.urgency.level}»: {signals}. Требуется эскалация дежурному.",
                Severity.critical,
            )
        )
    if result.missing_information:
        warnings.append(
            ReviewWarning(
                "missing_information",
                "Не хватает сведений: " + ", ".join(result.missing_information) + ".",
                Severity.warning,
            )
        )
    if len(result.topics) > 1:
        warnings.append(
            ReviewWarning(
                "multi_topic",
                f"В обращении {len(result.topics)} темы — проверьте, нужно ли разделить обращение.",
                Severity.warning,
            )
        )
    if result.assumptions:
        warnings.append(
            ReviewWarning(
                "assumptions",
                "Часть вывода — предположения модели, а не факты из текста.",
                Severity.info,
            )
        )
    if result.urgency.requires_human_review and result.urgency.level not in URGENT_LEVELS:
        warnings.append(
            ReviewWarning(
                "manual_review",
                "Модель запросила ручную проверку без явной срочности.",
                Severity.warning,
            )
        )
    return warnings


def requires_human_review(
    envelope: AnalysisEnvelope,
    settings: Settings | None = None,
) -> bool:
    settings = settings or get_settings()
    result = envelope.result
    return bool(
        result.urgency.requires_human_review
        or result.urgency.level in URGENT_LEVELS
        or result.overall_confidence < settings.low_confidence_threshold
        or result.missing_information
    )


def review_reasons(
    envelope: AnalysisEnvelope,
    settings: Settings | None = None,
) -> list[str]:
    """Короткие причины остановки автоматического сценария (для статуса и трассировки)."""
    settings = settings or get_settings()
    result = envelope.result
    reasons: list[str] = []
    if result.urgency.level in URGENT_LEVELS:
        reasons.append("срочность")
    if result.overall_confidence < settings.low_confidence_threshold:
        reasons.append("низкая уверенность")
    if result.missing_information:
        reasons.append("нехватка данных")
    if len(result.topics) > 1:
        reasons.append("несколько тем")
    return reasons
