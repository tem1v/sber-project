"""Тесты сервиса анализа: парсинг, починка, ошибки, mock-путь."""

from __future__ import annotations

import copy
import json

import pytest

from app.ai.extraction import AnalysisError, Analyzer, parse_json_object
from app.ai.llm_service import LLMResponse, LLMUnavailableError, MockLLMClient
from app.ai.prompts import PROMPT_VERSION
from app.ai.schemas import EXAMPLE_RESULT
from app.config import Settings

GOOD_JSON = json.dumps(EXAMPLE_RESULT, ensure_ascii=False)


class ScriptedClient:
    name = "scripted"
    model = "scripted-model"

    def __init__(self, answers: list[str]) -> None:
        self._answers = list(answers)
        self.calls: list[list[dict[str, str]]] = []

    def complete(self, messages: list[dict[str, str]]) -> LLMResponse:
        self.calls.append(messages)
        if not self._answers:
            raise AssertionError("ScriptedClient: лишний вызов модели")
        return LLMResponse(
            content=self._answers.pop(0),
            model=self.model,
            provider="openai",
            latency_ms=1,
            prompt_tokens=100,
            completion_tokens=50,
        )

    def close(self) -> None:
        return None


class FailingClient:
    name = "failing"
    model = "failing-model"

    def complete(self, messages: list[dict[str, str]]) -> LLMResponse:
        raise LLMUnavailableError("сеть недоступна", detail="connection reset")

    def close(self) -> None:
        return None


def _settings(**overrides) -> Settings:
    defaults = {
        "llm_provider": "mock",
        "low_confidence_threshold": 0.55,
        "max_text_chars": 12_000,
    }
    defaults.update(overrides)
    return Settings(**defaults)


# ── парсинг ─────────────────────────────────────────────────
@pytest.mark.parametrize(
    "raw",
    [
        GOOD_JSON,
        f"```json\n{GOOD_JSON}\n```",
        f"Вот результат:\n{GOOD_JSON}\nГотово.",
        f"\ufeff{GOOD_JSON}",
    ],
)
def test_parse_json_variants(raw: str) -> None:
    assert parse_json_object(raw)["summary"] == EXAMPLE_RESULT["summary"]


def test_parse_trailing_comma() -> None:
    raw = '{"summary": "тест", "topics": [],}'
    assert parse_json_object(raw)["summary"] == "тест"


@pytest.mark.parametrize("raw", ["", "   ", "не json", "[1, 2, 3]", "{битый json}"])
def test_parse_invalid_raises(raw: str) -> None:
    with pytest.raises(ValueError):
        parse_json_object(raw)


# ── mock-путь ───────────────────────────────────────────────
def test_mock_analysis_contract() -> None:
    analyzer = Analyzer(client=MockLLMClient(), settings=_settings())
    envelope = analyzer.analyze(
        "На проезжей части ул. Ленина, д. 12 образовалась глубокая яма. Машины пробивают колёса.",
        channel="сайт",
    )
    result = envelope.result
    assert "яма" in result.summary.casefold()
    assert result.address.raw and "Ленина" in result.address.raw
    assert result.address.confidence > 0.5
    assert result.topics and result.topics[0].name == "дорожное хозяйство"
    assert result.urgency.level == "normal"
    assert result.evidence
    assert envelope.meta.provider == "mock"
    assert envelope.meta.prompt_version == PROMPT_VERSION
    assert envelope.meta.degraded is True
    assert any("Эвристический режим" in warning for warning in envelope.meta.warnings)


def test_mock_does_not_invent_address() -> None:
    analyzer = Analyzer(client=MockLLMClient(), settings=_settings())
    envelope = analyzer.analyze("Не работает лифт уже неделю, не можем выйти из дома.")
    result = envelope.result
    assert result.address.raw is None
    assert result.address.confidence == 0.0
    assert "точный адрес или ориентир" in result.missing_information
    assert result.clarifying_questions
    assert result.overall_confidence < 0.7


def test_mock_urgent_case_escalates() -> None:
    analyzer = Analyzer(client=MockLLMClient(), settings=_settings())
    envelope = analyzer.analyze(
        "В подъезде дома 5 по ул. Мира пахнет газом, слышно шипение. Боюсь взрыва."
    )
    result = envelope.result
    assert result.urgency.level == "critical"
    assert result.urgency.requires_human_review is True
    assert result.urgency.risk_signals
    assert result.priority == "critical"


def test_negated_signal_is_not_urgent() -> None:
    analyzer = Analyzer(client=MockLLMClient(), settings=_settings())
    envelope = analyzer.analyze("На ул. Заречной, д. 21 не горит уличный фонарь две недели.")
    assert envelope.result.urgency.level == "normal"


def test_empty_text_is_handled_without_llm() -> None:
    client = MockLLMClient()
    analyzer = Analyzer(client=client, settings=_settings())
    envelope = analyzer.analyze("   ")
    assert client.calls == []
    assert envelope.meta.provider == "none"
    assert envelope.result.overall_confidence == 0.0
    assert envelope.result.urgency.requires_human_review is True
    assert envelope.result.missing_information == ["текст обращения"]


def test_long_text_is_truncated_with_warning() -> None:
    analyzer = Analyzer(client=MockLLMClient(), settings=_settings(max_text_chars=100))
    envelope = analyzer.analyze("дорога " * 100)
    assert any("обрезан" in warning for warning in envelope.meta.warnings)


# ── LLM-путь и ошибки ───────────────────────────────────────
def test_repair_after_invalid_json() -> None:
    client = ScriptedClient(["не json", GOOD_JSON])
    analyzer = Analyzer(client=client, settings=_settings(), max_repairs=1)
    envelope = analyzer.analyze("ул. Ленина, д. 12, яма на дороге.")
    assert envelope.result.summary
    assert len(client.calls) == 2
    assert envelope.meta.latency_ms == 2


def test_repair_after_schema_error() -> None:
    broken = copy.deepcopy(EXAMPLE_RESULT)
    broken["overall_confidence"] = 95
    client = ScriptedClient([json.dumps(broken, ensure_ascii=False), GOOD_JSON])
    analyzer = Analyzer(client=client, settings=_settings(), max_repairs=1)
    envelope = analyzer.analyze("ул. Ленина, д. 12, яма.")
    assert envelope.result.overall_confidence <= 1.0
    assert len(client.calls) == 2


def test_invalid_twice_raises_controlled_error() -> None:
    client = ScriptedClient(["не json", "снова не json"])
    analyzer = Analyzer(client=client, settings=_settings(), max_repairs=1)
    with pytest.raises(AnalysisError) as exc_info:
        analyzer.analyze("ул. Ленина, д. 12, яма.")
    assert exc_info.value.code == "invalid_output"
    assert len(client.calls) == 2


def test_llm_unavailable_becomes_analysis_error() -> None:
    analyzer = Analyzer(client=FailingClient(), settings=_settings())
    with pytest.raises(AnalysisError) as exc_info:
        analyzer.analyze("ул. Ленина, д. 12, яма.")
    assert exc_info.value.code == "llm_unavailable"


def test_model_flag_promotion_is_reported() -> None:
    payload = copy.deepcopy(EXAMPLE_RESULT)
    payload["urgency"] = {
        "level": "critical",
        "risk_signals": ["запах газа"],
        "requires_human_review": False,
        "reason": None,
    }
    payload["priority"] = "normal"
    client = ScriptedClient([json.dumps(payload, ensure_ascii=False)])
    analyzer = Analyzer(client=client, settings=_settings())
    envelope = analyzer.analyze("ул. Ленина, д. 12, пахнет газом.")
    assert envelope.result.urgency.requires_human_review is True
    assert any("правилом срочности" in warning for warning in envelope.meta.warnings)
    assert any("срочности" in warning for warning in envelope.meta.warnings)
