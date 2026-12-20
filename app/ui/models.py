"""Модели данных интерфейса (совместимы с будущими ответами backend)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.ai.schemas import AnalysisEnvelope

Status = Literal[
    "new",
    "analyzing",
    "needs_review",
    "needs_clarification",
    "urgent_escalation",
    "ready_for_confirmation",
    "registered",
    "resolved",
    "rejected",
    "failed",
    "duplicate_candidate",
]
Decision = Literal["accept", "correct", "reject", "clarify", "escalate"]
LinkStatus = Literal["candidate", "confirmed", "rejected"]

STATUS_LABELS: dict[str, str] = {
    "new": "🆕 Новое",
    "analyzing": "⏳ Анализируется",
    "needs_review": "👀 На проверке",
    "needs_clarification": "❓ Нужно уточнение",
    "urgent_escalation": "🚨 Срочная эскалация",
    "ready_for_confirmation": "📝 Готово к подтверждению",
    "registered": "✅ Зарегистрировано",
    "resolved": "🏁 Выполнено",
    "rejected": "🚫 Отклонено",
    "failed": "⚠️ Ошибка анализа",
    "duplicate_candidate": "🔗 Кандидат в дубликаты",
}

DECISION_LABELS: dict[str, str] = {
    "accept": "Принять предложение",
    "correct": "Принять с исправлениями",
    "reject": "Отклонить",
    "clarify": "Запросить уточнение",
    "escalate": "Передать на ручную проверку",
}

URGENCY_LABELS: dict[str, str] = {
    "low": "низкая",
    "normal": "обычная",
    "high": "высокая",
    "critical": "критическая",
}

PRIORITY_LABELS: dict[str, str] = {
    "low": "низкий",
    "normal": "обычный",
    "high": "высокий",
    "critical": "критический",
}


class SimilarCase(BaseModel):
    request_id: str
    summary: str
    similarity: float = Field(ge=0.0, le=1.0)
    address: str | None = None
    status: str = "needs_review"
    link_status: LinkStatus = "candidate"
    link_note: str | None = None


class TraceStep(BaseModel):
    step_no: int
    tool_name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    result: str
    duration_ms: int = 0
    tokens: int | None = None
    at: datetime
    error: str | None = None
    model_decision: str | None = None


class ReviewRecord(BaseModel):
    reviewer: str
    decision: Decision
    corrected_fields: dict[str, str] = Field(default_factory=dict)
    comment: str | None = None
    created_at: datetime


class ActionDraft(BaseModel):
    action_type: Literal["registration", "clarification"]
    payload: dict[str, Any] = Field(default_factory=dict)
    status: Literal["prepared", "confirmed", "rejected"] = "prepared"
    prepared_at: datetime
    confirmed_by: str | None = None
    confirmed_at: datetime | None = None


class RequestRecord(BaseModel):
    id: str
    channel: str
    raw_text: str
    received_at: datetime
    created_at: datetime
    status: Status = "new"
    status_reason: str | None = None

    analysis: AnalysisEnvelope | None = None
    department_id: str | None = None
    department_name: str | None = None
    department_reason: str | None = None
    department_verified: bool = False
    deadline_at: datetime | None = None
    deadline_note: str | None = None

    similar: list[SimilarCase] = Field(default_factory=list)
    review: ReviewRecord | None = None
    draft: ActionDraft | None = None
    registration_no: str | None = None
    trace: list[TraceStep] = Field(default_factory=list)
    citizen_replies: list[str] = Field(default_factory=list)
    notifications: list[str] = Field(default_factory=list)
    resolved_at: datetime | None = None
    resolution_comment: str | None = None
