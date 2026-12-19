"""Тесты правил поверх анализа: предупреждения и остановка автоматики."""

from __future__ import annotations

from datetime import datetime, timezone

from app.ai.policy import Severity, collect_warnings, requires_human_review, review_reasons
from app.ai.schemas import AnalysisEnvelope, RunMeta, example_result
from app.config import Settings

SETTINGS = Settings(low_confidence_threshold=0.55)


def _envelope(*, degraded: bool = False, confidence: float | None = None) -> AnalysisEnvelope:
    result = example_result()
    if confidence is not None:
        result.overall_confidence = confidence
    return AnalysisEnvelope(
        result=result,
        meta=RunMeta(
            provider="mock" if degraded else "gigachat",
            model="test",
            created_at=datetime.now(timezone.utc),
            degraded=degraded,
        ),
    )


def test_low_confidence_is_critical_warning() -> None:
    envelope = _envelope(confidence=0.2)
    warnings = collect_warnings(envelope, SETTINGS)
    codes = {warning.code for warning in warnings}
    assert "low_confidence" in codes
    assert any(warning.severity is Severity.critical for warning in warnings if warning.code == "low_confidence")
    assert requires_human_review(envelope, SETTINGS) is True
    assert "низкая уверенность" in review_reasons(envelope, SETTINGS)


def test_urgent_warning_and_review() -> None:
    envelope = _envelope()
    envelope.result.urgency.level = "critical"
    envelope.result.urgency.risk_signals = ["запах газа"]
    envelope.result.urgency.requires_human_review = True
    warnings = collect_warnings(envelope, SETTINGS)
    assert any(warning.code == "urgent" for warning in warnings)
    assert requires_human_review(envelope, SETTINGS) is True
    assert "срочность" in review_reasons(envelope, SETTINGS)


def test_missing_information_warns() -> None:
    envelope = _envelope()
    envelope.result.missing_information = ["точный адрес"]
    warnings = collect_warnings(envelope, SETTINGS)
    assert any(warning.code == "missing_information" for warning in warnings)
    assert "нехватка данных" in review_reasons(envelope, SETTINGS)


def test_multi_topic_is_reported() -> None:
    envelope = _envelope()
    envelope.result.topics.append(type(envelope.result.topics[0])(name="благоустройство", confidence=0.7))
    warnings = collect_warnings(envelope, SETTINGS)
    assert any(warning.code == "multi_topic" for warning in warnings)
    assert "несколько тем" in review_reasons(envelope, SETTINGS)


def test_degraded_mode_notice() -> None:
    envelope = _envelope(degraded=True)
    warnings = collect_warnings(envelope, SETTINGS)
    degraded = [warning for warning in warnings if warning.code == "degraded"]
    assert degraded and degraded[0].severity is Severity.info


def test_confident_non_urgent_case_does_not_require_review() -> None:
    envelope = _envelope(confidence=0.82)
    assert requires_human_review(envelope, SETTINGS) is False
    assert review_reasons(envelope, SETTINGS) == []
