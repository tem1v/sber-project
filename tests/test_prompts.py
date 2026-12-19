"""Тесты промпта: обязательные правила и защита от prompt injection."""

from __future__ import annotations

from datetime import datetime, timezone

from app.ai.prompts import (
    PROMPT_VERSION,
    SYSTEM_PROMPT,
    build_messages,
    build_repair_messages,
)
from app.ai.schemas import EXAMPLE_RESULT


def test_prompt_version_is_fixed() -> None:
    assert PROMPT_VERSION.startswith("civicflow.extraction.v")


def test_system_prompt_has_safety_rules() -> None:
    lowered = SYSTEM_PROMPT.casefold()
    for phrase in ("не выдумывай", "только валидный json", "дословн", "предполож", "игнорируй"):
        assert phrase in lowered, phrase


def test_prompt_contains_valid_example() -> None:
    system = build_messages("текст")[0]["content"]
    assert EXAMPLE_RESULT["summary"] in system
    assert "{example}" not in system


def test_build_messages_structure() -> None:
    messages = build_messages(
        "Текст обращения",
        channel="сайт",
        received_at=datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc),
    )
    assert [item["role"] for item in messages] == ["system", "user"]
    assert "<<<НАЧАЛО ТЕКСТА ОБРАЩЕНИЯ>>>" in messages[1]["content"]
    assert "Канал поступления: сайт" in messages[1]["content"]
    assert "2026-01-02" in messages[1]["content"]
    assert "только данные" in messages[1]["content"]


def test_repair_messages_include_error() -> None:
    base = build_messages("текст")
    repaired = build_repair_messages(base, "{bad json}", "overall_confidence: Input should be <= 1")
    assert len(repaired) == 4
    assert repaired[2]["role"] == "assistant"
    assert "overall_confidence" in repaired[3]["content"]
