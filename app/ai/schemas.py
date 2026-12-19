"""Единый контракт результата анализа обращения (CivicFlow, v1.0).

Владелец контракта — Участник 1 (LLM/NLP). Версия объединяет расширенную схему
анализа (priority/facts/assumptions, RunMeta) и поля, которые использует backend
Участника 2 (`model_version`, `prompt_version`, `UrgencyLevel` из `app.core.enums`).
Изменения — только по согласованию с командой и с обновлением
`docs/analysis_contract.md`.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.enums import URGENT_LEVELS, UrgencyLevel

Confidence = Annotated[float, Field(ge=0.0, le=1.0)]
PriorityLevel = Literal["low", "normal", "high", "critical"]
SCHEMA_VERSION = "1.0"


def clean_strings(values: list[str], *, limit: int = 10) -> list[str]:
    """Убрать пустые/дублирующиеся строки, нормализовать пробелы, ограничить длину."""
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        text = " ".join(str(value).split())
        if not text or text.casefold() in seen:
            continue
        seen.add(text.casefold())
        result.append(text)
    return result[:limit]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class AddressInfo(StrictModel):
    """Адрес: `raw` — дословный фрагмент, `normalized` заполняет сервис проверки адресов."""

    raw: str | None = Field(default=None, description="Адрес или ориентир дословно из текста")
    normalized: str | None = Field(default=None, description="Нормализованный адрес (не LLM)")
    confidence: Confidence = 0.0

    @field_validator("raw", "normalized")
    @classmethod
    def _blank_to_none(cls, value: str | None) -> str | None:
        if value is None:
            return None
        text = value.strip()
        return text or None


class Topic(StrictModel):
    name: str = Field(min_length=2, max_length=80, description="Тема в именительном падеже")
    subtopic: str | None = Field(default=None, max_length=120)
    confidence: Confidence = 0.0
    evidence: str | None = Field(default=None, max_length=400)

    @field_validator("subtopic", "evidence")
    @classmethod
    def _blank_to_none(cls, value: str | None) -> str | None:
        if value is None:
            return None
        text = value.strip()
        return text or None


class Urgency(StrictModel):
    level: UrgencyLevel = UrgencyLevel.NORMAL
    risk_signals: list[str] = Field(default_factory=list)
    requires_human_review: bool = False
    reason: str | None = Field(default=None, max_length=300)

    @field_validator("risk_signals")
    @classmethod
    def _clean_signals(cls, values: list[str]) -> list[str]:
        return clean_strings(values, limit=10)


class Fact(StrictModel):
    """Утверждение из текста и его дословное подтверждение."""

    statement: str = Field(min_length=1, max_length=400)
    evidence: str = Field(min_length=1, max_length=400)


class AnalysisResult(StrictModel):
    """Структурированный результат анализа.

    Обязательные поля (`summary`, `address`, `topics`, `urgency`,
    `missing_information`, `clarifying_questions`, `evidence`,
    `overall_confidence`) должны присутствовать в ответе модели. Поля
    `priority`, `facts`, `assumptions`, `model_version`, `prompt_version`
    имеют значения по умолчанию — это обратная совместимость с rule_based
    экстрактором backend и старыми версиями контракта.
    """

    summary: str | None = Field(..., description="Суть в 1–2 предложениях")
    address: AddressInfo
    topics: list[Topic]
    priority: PriorityLevel = "normal"
    urgency: Urgency
    missing_information: list[str]
    clarifying_questions: list[str]
    facts: list[Fact] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    evidence: list[str]
    overall_confidence: Confidence
    model_version: str = "unknown"
    prompt_version: str | None = None

    @field_validator("missing_information", "clarifying_questions", "assumptions", "evidence")
    @classmethod
    def _clean_lists(cls, values: list[str]) -> list[str]:
        return clean_strings(values, limit=6)

    @field_validator("clarifying_questions")
    @classmethod
    def _limit_questions(cls, values: list[str]) -> list[str]:
        return values[:4]

    @field_validator("topics")
    @classmethod
    def _dedupe_topics(cls, topics: list[Topic]) -> list[Topic]:
        seen: set[str] = set()
        unique: list[Topic] = []
        for topic in topics:
            key = topic.name.casefold()
            if key in seen:
                continue
            seen.add(key)
            unique.append(topic)
        return unique[:6]

    @model_validator(mode="after")
    def _enforce_urgent_review(self) -> "AnalysisResult":
        """Срочность — детерминированное правило, а не пожелание модели."""
        if self.urgency.level in URGENT_LEVELS:
            self.urgency.requires_human_review = True
        if self.urgency.risk_signals and self.urgency.level not in URGENT_LEVELS:
            self.urgency.level = UrgencyLevel.HIGH
            self.urgency.requires_human_review = True
        if self.urgency.level in URGENT_LEVELS and self.priority in {"low", "normal"}:
            self.priority = self.urgency.level.value
        return self


class RunMeta(StrictModel):
    """Метаданные прогона: воспроизводимость (модель, промпт) и стоимость."""

    provider: str = "mock"
    model: str = "heuristic-demo-analyzer"
    prompt_version: str = "civicflow.extraction.v1"
    schema_version: str = SCHEMA_VERSION
    created_at: datetime
    latency_ms: int = Field(default=0, ge=0)
    prompt_tokens: int | None = Field(default=None, ge=0)
    completion_tokens: int | None = Field(default=None, ge=0)
    degraded: bool = False
    warnings: list[str] = Field(default_factory=list)


class AnalysisEnvelope(StrictModel):
    """Результат анализа + метаданные прогона (то, что отдаётся в API и UI)."""

    result: AnalysisResult
    meta: RunMeta


# Обратная совместимость с backend-кодом Участника 2/3.
Address = AddressInfo

# Канонический пример: используется в промпте, тестах и демо. Не «боевые» данные.
EXAMPLE_RESULT: dict = {
    "summary": "Житель сообщает о яме на проезжей части рядом с домом 12.",
    "address": {"raw": "ул. Ленина, д. 12", "normalized": None, "confidence": 0.82},
    "topics": [
        {
            "name": "дорожное хозяйство",
            "subtopic": "ямы и повреждения покрытия",
            "confidence": 0.86,
            "evidence": "на дороге яма",
        }
    ],
    "priority": "high",
    "urgency": {
        "level": "normal",
        "risk_signals": [],
        "requires_human_review": False,
        "reason": "Прямой угрозы жизни и здоровью в тексте не указано.",
    },
    "missing_information": [],
    "clarifying_questions": [],
    "facts": [
        {"statement": "На проезжей части есть яма.", "evidence": "на дороге яма"},
    ],
    "assumptions": ["Повреждение относится к дороге общего пользования — требует проверки."],
    "evidence": ["на дороге яма"],
    "overall_confidence": 0.78,
}


def example_result() -> AnalysisResult:
    return AnalysisResult.model_validate(EXAMPLE_RESULT)


def analysis_json_schema() -> dict:
    return AnalysisResult.model_json_schema()
