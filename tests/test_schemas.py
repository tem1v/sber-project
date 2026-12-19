"""Тесты контракта анализа: строгость, нормализация и правила срочности."""

from __future__ import annotations

import copy

import pytest
from pydantic import ValidationError

from app.ai.schemas import (
    AnalysisResult,
    example_result,
    analysis_json_schema,
    EXAMPLE_RESULT,
)


def _payload() -> dict:
    return copy.deepcopy(EXAMPLE_RESULT)


def test_example_is_valid() -> None:
    result = example_result()
    assert result.summary
    assert 0.0 <= result.overall_confidence <= 1.0
    assert result.address.raw == "ул. Ленина, д. 12"


def test_json_schema_contains_contract_fields() -> None:
    schema = analysis_json_schema()
    for field in (
        "summary",
        "address",
        "topics",
        "priority",
        "urgency",
        "missing_information",
        "clarifying_questions",
        "facts",
        "assumptions",
        "evidence",
        "overall_confidence",
    ):
        assert field in schema["properties"], field
    assert set(schema["required"]) >= {"summary", "address", "topics", "urgency", "overall_confidence"}


def test_confidence_out_of_range_rejected() -> None:
    payload = _payload()
    payload["overall_confidence"] = 95
    with pytest.raises(ValidationError):
        AnalysisResult.model_validate(payload)


def test_extra_field_rejected() -> None:
    payload = _payload()
    payload["department"] = "Департамент ЖКХ"
    with pytest.raises(ValidationError):
        AnalysisResult.model_validate(payload)


def test_blank_lists_and_address_are_cleaned() -> None:
    payload = _payload()
    payload["missing_information"] = ["", "  адрес  ", "адрес", "суть"]
    payload["address"] = {"raw": "   ", "normalized": "", "confidence": 0.0}
    result = AnalysisResult.model_validate(payload)
    assert result.missing_information == ["адрес", "суть"]
    assert result.address.raw is None
    assert result.address.normalized is None


def test_topics_are_deduped() -> None:
    payload = _payload()
    payload["topics"] = [
        {"name": "дорожное хозяйство", "confidence": 0.8},
        {"name": "Дорожное хозяйство", "confidence": 0.7},
        {"name": "благоустройство", "confidence": 0.6},
    ]
    result = AnalysisResult.model_validate(payload)
    assert [topic.name for topic in result.topics] == ["дорожное хозяйство", "благоустройство"]


def test_urgent_level_forces_human_review() -> None:
    payload = _payload()
    payload["urgency"] = {
        "level": "critical",
        "risk_signals": ["запах газа"],
        "requires_human_review": False,
        "reason": None,
    }
    result = AnalysisResult.model_validate(payload)
    assert result.urgency.requires_human_review is True
    assert result.priority in {"high", "critical"}


def test_risk_signals_with_normal_level_escalate() -> None:
    payload = _payload()
    payload["urgency"] = {
        "level": "normal",
        "risk_signals": ["открытый люк"],
        "requires_human_review": False,
        "reason": None,
    }
    result = AnalysisResult.model_validate(payload)
    assert result.urgency.level == "high"
    assert result.urgency.requires_human_review is True


def test_risk_signals_with_low_level_escalate_too() -> None:
    payload = _payload()
    payload["urgency"] = {
        "level": "low",
        "risk_signals": ["ребёнок рядом с открытым люком"],
        "requires_human_review": False,
        "reason": None,
    }
    result = AnalysisResult.model_validate(payload)
    assert result.urgency.level == "high"
    assert result.urgency.requires_human_review is True


def test_priority_cannot_be_lower_than_urgency() -> None:
    payload = _payload()
    payload["priority"] = "low"
    payload["urgency"] = {
        "level": "critical",
        "risk_signals": ["запах газа"],
        "requires_human_review": True,
        "reason": None,
    }
    result = AnalysisResult.model_validate(payload)
    assert result.priority == "critical"


def test_short_question_does_not_fail() -> None:
    payload = _payload()
    payload["summary"] = "Яма."
    payload["topics"] = []
    payload["overall_confidence"] = 0.0
    result = AnalysisResult.model_validate(payload)
    assert result.topics == []
    assert result.overall_confidence == 0.0
