"""Хранилище демо-интерфейса: имитирует backend из ТЗ, включая статусы и трассировку.

Задача модуля — дать интерфейсу живой сквозной сценарий без готового API:
создание → анализ → решение сотрудника → черновик → подтверждение → регистрация.
Когда backend будет готов, `ApiDataSource` (см. ниже) заменит этот класс.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

from app.ai.extraction import AnalysisError, Analyzer
from app.ai.llm_service import MockLLMClient
from app.ai.schemas import URGENT_LEVELS, AnalysisEnvelope
from app.ui.mock_data import (
    DEMO_REQUESTS,
    calculate_deadline,
    department_name,
    find_similar,
    suggest_department,
)
from app.ui.models import (
    ActionDraft,
    Decision,
    LinkStatus,
    RequestRecord,
    ReviewRecord,
    SimilarCase,
    TraceStep,
)


class StoreError(RuntimeError):
    """Нарушение бизнес-правила (например, подтверждение без черновика)."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


class MockStore:
    def __init__(self, *, seed: bool = True, analyzer: Analyzer | None = None) -> None:
        self._default_analyzer = analyzer or Analyzer(client=MockLLMClient())
        self.records: dict[str, RequestRecord] = {}
        self._seq = 0
        self._registration_seq = 100
        self.seeded_ids: list[str] = []
        if seed:
            self._seed()

    # ── чтение ──────────────────────────────────────────────
    def get(self, request_id: str) -> RequestRecord:
        try:
            return self.records[request_id]
        except KeyError:
            raise StoreError(f"Обращение {request_id} не найдено") from None

    def list(
        self,
        *,
        statuses: list[str] | None = None,
        urgencies: list[str] | None = None,
        department_id: str | None = None,
        query: str | None = None,
    ) -> list[RequestRecord]:
        items = sorted(self.records.values(), key=lambda item: item.received_at, reverse=True)
        if statuses:
            selected = set(statuses)
            items = [item for item in items if item.status in selected]
        if urgencies:
            selected = set(urgencies)
            items = [
                item
                for item in items
                if item.analysis and item.analysis.result.urgency.level in selected
            ]
        if department_id:
            items = [item for item in items if item.department_id == department_id]
        if query:
            needle = query.casefold().strip()
            items = [
                item
                for item in items
                if needle in self._search_blob(item)
            ]
        return items

    def _search_blob(self, record: RequestRecord) -> str:
        parts = [record.id, record.raw_text, record.channel, record.department_name or ""]
        if record.analysis:
            parts.append(record.analysis.result.summary)
            parts.append(record.analysis.result.address.raw or "")
            parts.extend(topic.name for topic in record.analysis.result.topics)
        return " ".join(parts).casefold()

    # ── создание и анализ ───────────────────────────────────
    def create(
        self,
        text: str,
        channel: str = "сайт",
        received_at: datetime | None = None,
        *,
        analyzer: Analyzer | None = None,
    ) -> RequestRecord:
        if not text or not text.strip():
            raise StoreError("Текст обращения не может быть пустым.")
        self._seq += 1
        record = RequestRecord(
            id=f"REQ-{self._seq:04d}",
            channel=channel,
            raw_text=text.strip(),
            received_at=received_at or _now(),
            created_at=_now(),
        )
        self.records[record.id] = record
        return self.analyze(record.id, analyzer=analyzer)

    def analyze(self, request_id: str, *, analyzer: Analyzer | None = None) -> RequestRecord:
        record = self.get(request_id)
        if record.status == "registered":
            raise StoreError("Обращение уже зарегистрировано: повторный анализ не меняет реестр.")
        if record.status == "analyzing":
            raise StoreError("Анализ уже выполняется.")

        record.status = "analyzing"
        record.status_reason = None
        record.draft = None
        started = time.perf_counter()
        active = analyzer or self._default_analyzer

        try:
            envelope = active.analyze(
                record.raw_text,
                channel=record.channel,
                received_at=record.received_at,
            )
        except AnalysisError as exc:
            elapsed = int((time.perf_counter() - started) * 1000)
            record.status = "failed"
            record.status_reason = str(exc)
            self._add_trace(
                record,
                "extract_information",
                {"channel": record.channel, "text_length": len(record.raw_text)},
                result=f"Ошибка анализа: {exc.code}",
                duration_ms=elapsed,
                error=exc.code,
                model_decision="вызвать извлечение полей",
            )
            return record

        record.analysis = envelope
        department, reason, _alternatives, verified = suggest_department(envelope.result.topics)
        record.department_id = department["id"] if department else None
        record.department_name = department_name(record.department_id)
        record.department_reason = reason
        record.department_verified = verified
        record.deadline_at, record.deadline_note = calculate_deadline(
            record.received_at, envelope.result.urgency.level
        )
        record.similar = self._similar_cases(record)
        record.status, record.status_reason = self._status_after_analysis(envelope)

        self._record_analysis_trace(record, envelope)
        return record

    def _status_after_analysis(self, envelope: AnalysisEnvelope) -> tuple[str, str]:
        from app.config import get_settings

        result = envelope.result
        if result.urgency.level in URGENT_LEVELS:
            return (
                "urgent_escalation",
                "Срочное обращение: автоматический сценарий остановлен, нужен дежурный.",
            )
        if result.missing_information:
            return (
                "needs_clarification",
                "Не хватает сведений для маршрутизации: " + ", ".join(result.missing_information) + ".",
            )
        if result.overall_confidence < get_settings().low_confidence_threshold:
            return "needs_review", "Низкая уверенность анализа — требуется проверка сотрудника."
        return "needs_review", "Ожидает проверки сотрудником."

    def _similar_cases(self, record: RequestRecord) -> list[SimilarCase]:
        analysis = record.analysis.result if record.analysis else None
        address = analysis.address.raw if analysis else None
        others: list[tuple[str, str, str | None]] = []
        for other in self.records.values():
            if other.id == record.id or other.status == "failed":
                continue
            other_address = other.analysis.result.address.raw if other.analysis else None
            others.append((other.id, other.raw_text, other_address))

        found = find_similar(record.raw_text, address, others, threshold=0.22, limit=3)
        cases: list[SimilarCase] = []
        for other_id, score in found:
            other = self.records[other_id]
            summary = other.analysis.result.summary if other.analysis else other.raw_text[:120]
            cases.append(
                SimilarCase(
                    request_id=other_id,
                    summary=summary,
                    similarity=score,
                    address=other.analysis.result.address.raw if other.analysis else None,
                    status=other.status,
                )
            )
        return cases

    # ── решения сотрудника ──────────────────────────────────
    def submit_review(
        self,
        request_id: str,
        decision: Decision,
        *,
        corrected_fields: dict[str, str] | None = None,
        comment: str | None = None,
        reviewer: str | None = None,
    ) -> RequestRecord:
        record = self.get(request_id)
        if record.status == "registered":
            raise StoreError("Обращение уже зарегистрировано — решение изменить нельзя.")
        if record.analysis is None and decision != "reject":
            raise StoreError("Нет результата анализа: сначала запустите анализ.")

        reviewer = reviewer or "demo.operator"
        corrections = {
            key: str(value).strip()
            for key, value in (corrected_fields or {}).items()
            if str(value).strip()
        }
        record.review = ReviewRecord(
            reviewer=reviewer,
            decision=decision,
            corrected_fields=corrections,
            comment=(comment or "").strip() or None,
            created_at=_now(),
        )

        if "department_id" in corrections:
            record.department_id = corrections["department_id"]
            record.department_name = department_name(record.department_id)
            record.department_reason = "Ведомство выбрано сотрудником вручную."
            record.department_verified = True

        if decision in {"accept", "correct"}:
            record.draft = ActionDraft(
                action_type="registration",
                payload=self._draft_payload(record),
                prepared_at=_now(),
            )
            record.status = "ready_for_confirmation"
            record.status_reason = "Черновик регистрации подготовлен и ждёт подтверждения."
            self._add_trace(
                record,
                "prepare_registration",
                {"decision": decision, "corrected_fields": corrections},
                result="Черновик карточки регистрации подготовлен.",
                duration_ms=4,
                model_decision="подготовить черновик регистрации после проверки сотрудника",
            )
        elif decision == "reject":
            record.draft = None
            record.status = "rejected"
            record.status_reason = "Сотрудник отклонил предложение."
            self._add_trace(
                record,
                "human_review",
                {"decision": "reject", "comment": record.review.comment},
                result="Обращение отклонено сотрудником.",
                duration_ms=0,
                model_decision="зафиксировать отказ сотрудника",
            )
        elif decision == "clarify":
            questions = record.analysis.result.clarifying_questions if record.analysis else []
            question = record.review.comment or (questions[0] if questions else "Уточните, пожалуйста, детали обращения.")
            record.draft = ActionDraft(
                action_type="clarification",
                payload={"question": question, "request_id": record.id},
                prepared_at=_now(),
            )
            record.status = "needs_clarification"
            record.status_reason = "Подготовлен уточняющий вопрос — отправка только после подтверждения."
            self._add_trace(
                record,
                "request_clarification",
                {"question": question},
                result="Черновик уточняющего вопроса подготовлен.",
                duration_ms=2,
                model_decision="запросить недостающие сведения у заявителя",
            )
        elif decision == "escalate":
            record.draft = None
            record.status = "urgent_escalation"
            record.status_reason = "Передано дежурному сотруднику вручную."
            self._add_trace(
                record,
                "escalate_urgent_case",
                {"reason": record.review.comment or "решение сотрудника"},
                result="Кейс передан на ручную проверку.",
                duration_ms=1,
                model_decision="остановить автоматический сценарий и эскалировать",
            )
        else:  # pragma: no cover - защита от неверного значения типа
            raise StoreError(f"Неизвестное решение: {decision}")

        return record

    def resolve(self, request_id: str, *, user: str | None = None, comment: str | None = None) -> RequestRecord:
        """Отметить зарегистрированное обращение выполненным (идемпотентно)."""
        record = self.get(request_id)
        if record.status == "resolved":
            return record
        if record.status != "registered":
            raise StoreError("Выполненным можно отметить только зарегистрированное обращение.")
        record.status = "resolved"
        record.resolved_at = _now()
        record.resolution_comment = comment
        record.status_reason = "Работы выполнены, отмечено сотрудником."
        return record

    def confirm_draft(self, request_id: str, *, user: str | None = None) -> RequestRecord:
        """Подтвердить черновик. Идемпотентно: повтор не создаёт вторую регистрацию."""
        record = self.get(request_id)
        draft = record.draft
        if draft is None:
            raise StoreError("Черновик действия не подготовлен: подтверждение невозможно.")
        if draft.status == "confirmed":
            return record
        if draft.status != "prepared":
            raise StoreError("Черновик отклонён и не может быть подтверждён.")

        draft.status = "confirmed"
        draft.confirmed_by = user or "demo.operator"
        draft.confirmed_at = _now()

        if draft.action_type == "registration":
            if record.registration_no:
                return record
            self._registration_seq += 1
            record.registration_no = f"CF-2026-{self._registration_seq:06d}"
            record.status = "registered"
            record.status_reason = "Зарегистрировано после подтверждения сотрудником."
            self._add_trace(
                record,
                "register_appeal",
                {"registration_no": record.registration_no, "confirmed_by": draft.confirmed_by},
                result=f"Обращение зарегистрировано: {record.registration_no}.",
                duration_ms=3,
                model_decision="выполнить регистрацию после подтверждения",
            )
        else:
            record.status = "needs_clarification"
            record.status_reason = "Уточняющий вопрос подтверждён и отправлен (демо)."
            self._add_trace(
                record,
                "request_clarification",
                {"question": draft.payload.get("question"), "confirmed_by": draft.confirmed_by},
                result="Уточняющий вопрос отправлен заявителю (демо).",
                duration_ms=2,
                model_decision="отправить уточнение после подтверждения",
            )
        return record

    def reject_draft(self, request_id: str, *, user: str | None = None) -> RequestRecord:
        record = self.get(request_id)
        draft = record.draft
        if draft is None or draft.status != "prepared":
            raise StoreError("Нет подготовленного черновика для отклонения.")
        draft.status = "rejected"
        draft.confirmed_by = user or "demo.operator"
        draft.confirmed_at = _now()
        record.status = "needs_review"
        record.status_reason = "Черновик отклонён сотрудником."
        self._add_trace(
            record,
            "human_review",
            {"decision": "reject_draft", "action_type": draft.action_type},
            result="Черновик действия отклонён.",
            duration_ms=0,
            model_decision="вернуть обращение на проверку",
        )
        return record

    def set_link_decision(
        self,
        request_id: str,
        related_id: str,
        decision: LinkStatus,
        *,
        reviewer: str | None = None,
    ) -> RequestRecord:
        record = self.get(request_id)
        case = next((item for item in record.similar if item.request_id == related_id), None)
        if case is None:
            raise StoreError("Связь с этим обращением не найдена.")
        case.link_status = decision
        case.link_note = reviewer or "demo.operator"
        if decision == "confirmed" and record.status not in {"registered", "rejected"}:
            record.status = "duplicate_candidate"
            record.status_reason = f"Связь с {related_id} подтверждена; объединение не выполняется автоматически."
        elif decision == "rejected" and record.status == "duplicate_candidate":
            record.status = "needs_review"
            record.status_reason = "Связь отклонена сотрудником."
        self._add_trace(
            record,
            "search_similar_cases",
            {"related_request_id": related_id, "decision": decision},
            result=("Связь подтверждена" if decision == "confirmed" else "Связь отклонена")
            + f" сотрудником ({reviewer or 'demo.operator'}).",
            duration_ms=0,
            model_decision="проверить кандидатов на дубликаты",
        )
        return record

    # ── аналитика ───────────────────────────────────────────
    def analytics(self) -> dict:
        items = list(self.records.values())
        by_status: dict[str, int] = {}
        by_topic: dict[str, int] = {}
        by_department: dict[str, int] = {}
        urgent: list[RequestRecord] = []
        duplicates: list[RequestRecord] = []
        confidences: list[float] = []
        corrections = 0
        errors = 0

        for item in items:
            by_status[item.status] = by_status.get(item.status, 0) + 1
            if item.department_name:
                by_department[item.department_name] = by_department.get(item.department_name, 0) + 1
            if item.status == "failed":
                errors += 1
            if item.analysis:
                result = item.analysis.result
                confidences.append(result.overall_confidence)
                for topic in result.topics:
                    by_topic[topic.name] = by_topic.get(topic.name, 0) + 1
                if result.urgency.level in URGENT_LEVELS:
                    urgent.append(item)
                if any(case.link_status == "confirmed" for case in item.similar):
                    duplicates.append(item)
            if item.review and item.review.corrected_fields:
                corrections += 1

        total = len(items)
        return {
            "total": total,
            "by_status": by_status,
            "by_topic": dict(sorted(by_topic.items(), key=lambda kv: kv[1], reverse=True)),
            "by_department": dict(sorted(by_department.items(), key=lambda kv: kv[1], reverse=True)),
            "urgent": urgent,
            "duplicates": duplicates,
            "avg_confidence": (sum(confidences) / len(confidences)) if confidences else 0.0,
            "correction_rate": (corrections / total) if total else 0.0,
            "technical_errors": errors,
        }

    # ── трассировка ─────────────────────────────────────────
    def _add_trace(
        self,
        record: RequestRecord,
        tool_name: str,
        arguments: dict,
        result: str,
        *,
        duration_ms: int = 0,
        tokens: int | None = None,
        model_decision: str | None = None,
        error: str | None = None,
    ) -> None:
        record.trace.append(
            TraceStep(
                step_no=len(record.trace) + 1,
                tool_name=tool_name,
                arguments=arguments,
                result=result,
                duration_ms=duration_ms,
                tokens=tokens,
                at=_now(),
                error=error,
                model_decision=model_decision,
            )
        )

    def _record_analysis_trace(self, record: RequestRecord, envelope: AnalysisEnvelope) -> None:
        result = envelope.result
        tokens = envelope.meta.completion_tokens
        self._add_trace(
            record,
            "extract_information",
            {"channel": record.channel, "text_length": len(record.raw_text)},
            result=(
                f"summary: {result.summary[:160]!r}; "
                f"topics: {', '.join(topic.name for topic in result.topics) or '—'}; "
                f"confidence: {result.overall_confidence:.2f}"
            ),
            duration_ms=envelope.meta.latency_ms,
            tokens=tokens,
            model_decision="извлечь поля и оценить срочность",
        )
        address = result.address.raw
        self._add_trace(
            record,
            "validate_address",
            {"address": address},
            result=(
                f"адрес найден в демо-справочнике: {address}"
                if address
                else "адрес не указан — территория не определена"
            ),
            duration_ms=5,
            model_decision="проверить адрес по справочнику" if address else "запросить уточнение адреса",
        )
        confirmed_links = [case for case in record.similar if case.link_status == "confirmed"]
        self._add_trace(
            record,
            "search_similar_cases",
            {"address": address, "top_k": 3},
            result=f"найдено кандидатов: {len(record.similar)}"
            + (f"; подтверждённых связей: {len(confirmed_links)}" if confirmed_links else ""),
            duration_ms=7,
            model_decision="найти похожие обращения",
        )
        self._add_trace(
            record,
            "get_responsible_department",
            {"topics": [topic.name for topic in result.topics]},
            result=f"предложено: {record.department_name or '—'}",
            duration_ms=4,
            model_decision="подобрать ведомство по справочнику",
        )
        self._add_trace(
            record,
            "validate_routing",
            {"department_id": record.department_id},
            result=(
                "маршрут согласован со справочником зон ответственности"
                if record.department_verified
                else "маршрут не подтверждён справочником — требуется ручной выбор"
            ),
            duration_ms=3,
            model_decision="проверить маршрут независимой проверкой",
        )
        self._add_trace(
            record,
            "calculate_deadline",
            {"urgency": result.urgency.level, "received_at": record.received_at.isoformat()},
            result=f"срок: {record.deadline_at:%d.%m.%Y}" if record.deadline_at else "срок не рассчитан",
            duration_ms=2,
            model_decision="рассчитать срок по демо-регламенту",
        )
        if result.urgency.level in URGENT_LEVELS:
            self._add_trace(
                record,
                "escalate_urgent_case",
                {"signals": result.urgency.risk_signals},
                result="обращение помечено как срочное и передано на ручную проверку",
                duration_ms=2,
                model_decision="остановить автоматический сценарий из-за срочности",
            )

    # ── черновик ────────────────────────────────────────────
    def _draft_payload(self, record: RequestRecord) -> dict:
        analysis = record.analysis.result if record.analysis else None
        if analysis is None:
            return {}
        corrections = record.review.corrected_fields if record.review else {}
        return {
            "request_id": record.id,
            "summary": analysis.summary,
            "address": corrections.get("address") or analysis.address.raw,
            "topic": corrections.get("topic")
            or (analysis.topics[0].name if analysis.topics else None),
            "department": record.department_name,
            "priority": corrections.get("priority") or analysis.priority,
            "urgency_level": analysis.urgency.level,
            "deadline": record.deadline_at.strftime("%d.%m.%Y") if record.deadline_at else None,
            "missing_information": analysis.missing_information,
            "corrected_fields": corrections,
            "raw_text_excerpt": record.raw_text[:300],
        }

    # ── демо-данные ─────────────────────────────────────────
    def _seed(self) -> None:
        base = _now()
        for spec in DEMO_REQUESTS:
            record = self.create(
                spec["text"],
                spec["channel"],
                received_at=base - timedelta(days=spec["days_ago"], hours=3),
            )
            self.seeded_ids.append(record.id)

        # Зарегистрированное обращение: принято и подтверждено.
        registered = self.seeded_ids[4]
        self.submit_review(registered, "accept", comment="Кровля относится к ЖКХ, направляю в департамент.")
        self.confirm_draft(registered, user="demo.operator")

        # Готово к подтверждению: сотрудник принял предложение.
        ready = self.seeded_ids[6]
        self.submit_review(ready, "correct", corrected_fields={"department_id": "blago"})

        # Отклонено: эмоциональное обращение без предмета.
        rejected = self.seeded_ids[5]
        self.submit_review(
            rejected,
            "reject",
            comment="Нет предмета обращения и адреса; разъяснение направлено заявителю.",
        )

        # Кандидат в дубликаты: связь с обращением про яму на ул. Ленина.
        duplicate = self.seeded_ids[8]
        original = self.seeded_ids[1]
        self._ensure_link(duplicate, original)
        self.set_link_decision(duplicate, original, "confirmed", reviewer="demo.operator")

    def _ensure_link(self, record_id: str, other_id: str) -> None:
        record = self.get(record_id)
        if any(case.request_id == other_id for case in record.similar):
            return
        other = self.get(other_id)
        summary = other.analysis.result.summary if other.analysis else other.raw_text[:120]
        record.similar.insert(
            0,
            SimilarCase(
                request_id=other_id,
                summary=summary,
                similarity=0.62,
                address=other.analysis.result.address.raw if other.analysis else None,
                status=other.status,
            ),
        )


class ApiError(StoreError):
    """Ошибка backend API (интерфейс показывает её пользователю)."""


# Каналы интерфейса -> enum backend (app.core.enums.Channel).
_CHANNEL_TO_API = {
    "сайт": "web",
    "электронная почта": "email",
    "соцсети": "social",
    "телефон": "phone",
    "личный приём": "visit",
    "демо-форма": "other",
}
_CHANNEL_FROM_API = {
    "web": "сайт",
    "email": "электронная почта",
    "social": "соцсети",
    "phone": "телефон",
    "visit": "личный приём",
    "telegram": "Telegram",
    "other": "другое",
}
_NOTIFICATION_LABELS = {
    "clarification": "Уточняющий вопрос",
    "registered": "Уведомление о регистрации",
    "resolved": "Уведомление о выполнении",
    "rejected": "Уведомление об отклонении",
}
_NOTIFICATION_STATUS = {"pending": "ожидает отправки", "sent": "доставлено", "failed": "не доставлено"}
_DECISION_FROM_API = {"request_clarification": "clarify"}
_DRAFT_STATUS_FROM_API = {"pending": "prepared", "confirmed": "confirmed", "cancelled": "rejected"}


def _api_error_message(response) -> str:
    try:
        body = response.json()
    except ValueError:
        return f"Backend вернул HTTP {response.status_code}: {response.text[:300]}"
    if isinstance(body, dict) and body.get("message"):
        details = body.get("details")
        extra = f" ({details})" if details and not isinstance(details, (dict, list)) else ""
        return f"{body['message']}{extra} [{body.get('code', response.status_code)}]"
    return f"Backend вернул HTTP {response.status_code}: {str(body)[:300]}"


class ApiDataSource:
    """HTTP-клиент backend (`/api/v1`, ТЗ п. 6.3) с тем же интерфейсом, что у MockStore.

    Backend отдаёт карточку в своём формате (`{request, analysis, similar, drafts, ...}`,
    числовые id, каналы `web/email/...`). Здесь она переводится в `RequestRecord`
    интерфейса, а решения сотрудника — обратно в формат API.
    """

    def __init__(self, base_url: str, *, reviewer: str = "demo.operator") -> None:
        import httpx  # локальный импорт: mock-режиму httpx не нужен

        self._client = httpx.Client(base_url=base_url.rstrip("/"), timeout=300.0)
        self._reviewer = reviewer
        self._departments: dict[str, dict] = {}

    # ── транспорт ────────────────────────────────────────────
    def ping(self, timeout: float = 5.0) -> None:
        """Проверка доступности backend и загрузка справочника ведомств."""
        self._request("GET", "/api/v1/requests", params={"limit": 1}, timeout=timeout)
        self._load_departments()

    def _get(self, path: str, **params) -> object:
        return self._request("GET", path, params=params)

    def _request(self, method: str, path: str, **kwargs) -> object:
        import httpx

        try:
            response = self._client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise ApiError(f"Backend недоступен: {exc}") from exc
        if response.status_code >= 400:
            raise ApiError(_api_error_message(response))
        return response.json()

    # ── справочник ведомств ──────────────────────────────────
    def _load_departments(self) -> None:
        """Подменить демо-справочник интерфейса справочником backend (id — строки)."""
        from app.core.taxonomy import TOPIC_ALIASES
        from app.db.seed import RULES
        from app.ui import mock_data

        payload = self._get("/api/v1/departments")
        topics_by_code: dict[str, set[str]] = {}
        for topic, _sub, code, _days, _prio in RULES:
            names = topics_by_code.setdefault(code, set())
            names.add(topic)
            names.update(alias for alias, canon in TOPIC_ALIASES.items() if canon == topic)

        departments = [
            {
                "id": str(item["id"]),
                "name": item["name"],
                "responsibility": item.get("description") or "",
                "territory": "—",
                "contact": item.get("contact") or "—",
                "topics": tuple(sorted(topics_by_code.get(item["code"], set()))),
            }
            for item in payload
        ]
        fallback = mock_data.FALLBACK_DEPARTMENT
        mock_data.DEPARTMENTS[:] = departments
        mock_data.DEPARTMENT_BY_ID.clear()
        mock_data.DEPARTMENT_BY_ID.update({item["id"]: item for item in departments})
        mock_data.DEPARTMENT_BY_ID[fallback["id"]] = fallback
        self._departments = {item["id"]: item for item in departments}

    # ── перевод карточки backend -> RequestRecord ────────────
    def _envelope(self, analysis: dict | None) -> AnalysisEnvelope | None:
        if not analysis:
            return None
        from app.ai.schemas import AnalysisResult, RunMeta

        result = AnalysisResult.model_validate(analysis["extracted"])
        model = analysis.get("model_version") or result.model_version
        meta = RunMeta(
            provider="backend",
            model=model,
            prompt_version=analysis.get("prompt_version") or "—",
            created_at=analysis["created_at"],
            degraded=model in {"heuristic-demo-analyzer", "rule-based-0.1"},
        )
        return AnalysisEnvelope(result=result, meta=meta)

    def _record(self, detail: dict) -> RequestRecord:
        from pydantic import ValidationError

        try:
            return self._to_record(detail)
        except (ValidationError, KeyError, TypeError) as exc:
            raise ApiError(f"Backend вернул карточку не по контракту: {exc}") from exc

    def _to_record(self, detail: dict) -> RequestRecord:
        req = detail["request"]
        route = detail.get("route_check") or {}
        candidates = detail.get("department_candidates") or []
        deadline = detail.get("deadline") or {}

        reasons = list(route.get("reasons") or []) + list(route.get("warnings") or [])
        status_reason = "; ".join(reasons) or None

        reviews = detail.get("reviews") or []
        review = None
        if reviews:
            last = reviews[-1]
            review = ReviewRecord(
                reviewer=last.get("reviewer") or "—",
                decision=_DECISION_FROM_API.get(last["decision"], last["decision"]),
                corrected_fields={k: str(v) for k, v in (last.get("corrected_fields") or {}).items() if v is not None},
                comment=last.get("comment"),
                created_at=last["created_at"],
            )

        drafts = [d for d in detail.get("drafts") or [] if d.get("status") != "cancelled"]
        draft = None
        if drafts:
            last = drafts[-1]
            draft = ActionDraft(
                action_type=last["action_type"],
                payload=last.get("payload") or {},
                status=_DRAFT_STATUS_FROM_API.get(last["status"], "prepared"),
                prepared_at=last["created_at"],
                confirmed_by=last.get("confirmed_by"),
                confirmed_at=last.get("confirmed_at"),
            )

        similar = [
            SimilarCase(
                request_id=str(link["related_request_id"]),
                summary=link.get("related_summary") or "—",
                similarity=min(1.0, max(0.0, float(link.get("similarity_score") or 0.0))),
                status=link.get("related_status") or "needs_review",
                link_status=link.get("status") or "candidate",
            )
            for link in detail.get("similar") or []
        ]

        department_id = req.get("department_id")
        return RequestRecord(
            id=str(req["id"]),
            channel=_CHANNEL_FROM_API.get(req["source_channel"], req["source_channel"]),
            raw_text=req["raw_text"],
            received_at=req["received_at"],
            created_at=req["created_at"],
            status=req["status"],
            status_reason=status_reason,
            analysis=self._envelope(detail.get("analysis")),
            department_id=str(department_id) if department_id is not None else None,
            department_name=req.get("department_name"),
            department_reason=candidates[0]["explanation"] if candidates else None,
            department_verified=bool(route.get("ok")) and department_id is not None,
            deadline_at=deadline.get("due_at"),
            deadline_note=deadline.get("calculation_note"),
            similar=similar,
            review=review,
            draft=draft,
            registration_no=req.get("registration_number"),
            trace=self._trace(req["id"]),
            citizen_replies=[r["text"] for r in detail.get("citizen_replies") or []],
            notifications=[
                f"{_NOTIFICATION_LABELS.get(n['kind'], n['kind'])}: "
                f"{_NOTIFICATION_STATUS.get(n['status'], n['status'])}"
                for n in detail.get("notifications") or []
            ],
            resolved_at=req.get("resolved_at"),
            resolution_comment=req.get("resolution_comment"),
        )

    def _trace(self, request_id: int | str) -> list[TraceStep]:
        import json

        try:
            payload = self._get(f"/api/v1/requests/{request_id}/trace")
        except ApiError:
            return []
        steps: list[TraceStep] = []
        runs = payload.get("runs") or []
        if not runs:
            return steps
        for step in runs[-1].get("steps") or []:  # последний запуск агента
            usage = step.get("token_usage") or {}
            tokens = sum(v for v in usage.values() if isinstance(v, int)) if isinstance(usage, dict) else None
            result = step.get("result")
            steps.append(
                TraceStep(
                    step_no=step["step_no"],
                    tool_name=step["tool_name"],
                    arguments=step.get("arguments") or {},
                    result=json.dumps(result, ensure_ascii=False)[:500] if result is not None else "—",
                    duration_ms=step.get("duration_ms") or 0,
                    tokens=tokens or None,
                    at=step["created_at"],
                    error=step.get("error"),
                    model_decision=step.get("decision"),
                )
            )
        return steps

    # ── операции (тот же интерфейс, что у MockStore) ─────────
    def list(
        self,
        *,
        statuses: list[str] | None = None,
        urgencies: list[str] | None = None,
        department_id: str | None = None,
        query: str | None = None,
    ) -> list[RequestRecord]:
        params: dict[str, object] = {"limit": 200}
        if statuses:
            params["status"] = list(statuses)
        if department_id and department_id.isdigit():
            params["department_id"] = int(department_id)
        if query:
            params["q"] = query
        payload = self._request("GET", "/api/v1/requests", params=params)
        items = payload.get("items", []) if isinstance(payload, dict) else payload
        records = [self.get(str(item["id"])) for item in items]
        if urgencies:
            selected = set(urgencies)
            records = [r for r in records if r.analysis and r.analysis.result.urgency.level in selected]
        return records

    def get(self, request_id: str) -> RequestRecord:
        return self._record(self._get(f"/api/v1/requests/{request_id}"))

    def create(self, text: str, channel: str = "сайт", received_at=None, *, analyzer=None) -> RequestRecord:
        if not text or not text.strip():
            raise StoreError("Текст обращения не может быть пустым.")
        body: dict[str, object] = {"raw_text": text.strip(), "source_channel": _CHANNEL_TO_API.get(channel, "other")}
        if received_at is not None:
            body["received_at"] = received_at.isoformat()
        created = self._request("POST", "/api/v1/requests", json=body)
        return self.analyze(str(created["id"]))

    def analyze(self, request_id: str, *, analyzer=None) -> RequestRecord:
        # Анализ выполняет агент backend; analyzer интерфейса здесь не используется.
        self._request("POST", f"/api/v1/requests/{request_id}/analyze")
        return self.get(request_id)

    def submit_review(self, request_id: str, decision: str, *, corrected_fields=None, comment=None, reviewer=None) -> RequestRecord:
        fields = {k: v for k, v in (corrected_fields or {}).items() if v not in (None, "")}
        if "department_id" in fields:
            dep = str(fields["department_id"])
            if not dep.isdigit():
                raise StoreError("Выбранного ведомства нет в справочнике backend. Выберите другое.")
            fields["department_id"] = int(dep)

        api_decision = {"clarify": "request_clarification"}.get(decision, decision)
        if api_decision == "accept" and fields:
            api_decision = "correct"
        elif api_decision == "correct" and not fields:
            api_decision = "accept"

        body: dict[str, object] = {
            "decision": api_decision,
            "comment": comment or None,
            "reviewer": reviewer or self._reviewer,
        }
        if api_decision == "correct":
            body["corrected_fields"] = fields
        if api_decision == "request_clarification" and comment and comment.strip():
            body["questions"] = [comment.strip()]
        self._request("POST", f"/api/v1/requests/{request_id}/review", json=body)
        return self.get(request_id)

    def _pending_draft_type(self, request_id: str) -> str | None:
        record = self.get(request_id)
        return record.draft.action_type if record.draft and record.draft.status == "prepared" else None

    def confirm_draft(self, request_id: str, *, user: str | None = None) -> RequestRecord:
        kind = self._pending_draft_type(request_id)
        path = "clarification" if kind == "clarification" else "confirm-registration"
        self._request(
            "POST",
            f"/api/v1/requests/{request_id}/{path}",
            json={"confirmed_by": user or self._reviewer},
        )
        return self.get(request_id)

    def resolve(self, request_id: str, *, user: str | None = None, comment: str | None = None) -> RequestRecord:
        self._request(
            "POST",
            f"/api/v1/requests/{request_id}/resolve",
            json={"resolved_by": user or self._reviewer, "comment": comment or None},
        )
        return self.get(request_id)

    def reject_draft(self, request_id: str, *, user: str | None = None) -> RequestRecord:
        # Отдельной отмены черновика в API нет: возвращаем обращение на ручную проверку.
        self._request(
            "POST",
            f"/api/v1/requests/{request_id}/review",
            json={"decision": "escalate", "reviewer": user or self._reviewer, "comment": "Черновик отклонён сотрудником"},
        )
        return self.get(request_id)

    def set_link_decision(self, request_id: str, related_id: str, decision: str, *, reviewer=None) -> RequestRecord:
        detail = self._get(f"/api/v1/requests/{request_id}")
        link = next(
            (l for l in detail.get("similar") or [] if str(l["related_request_id"]) == str(related_id)),
            None,
        )
        if link is None:
            raise StoreError(f"Связь с обращением {related_id} не найдена.")
        self._request(
            "PATCH",
            f"/api/v1/requests/{request_id}/links/{link['id']}",
            json={
                "decision": "confirm" if decision == "confirmed" else "reject",
                "reviewer": reviewer or self._reviewer,
            },
        )
        return self.get(request_id)

    def analytics(self) -> dict:
        summary = self._get("/api/v1/analytics/summary")
        summary = summary if isinstance(summary, dict) else {}
        records = self.list()
        confidences = [r.analysis.result.overall_confidence for r in records if r.analysis]
        return {
            "total": summary.get("total", len(records)),
            "by_status": summary.get("by_status", {}),
            "by_topic": {k: v for k, v in (summary.get("by_topic") or {}).items() if k != "—"},
            "by_department": {k: v for k, v in (summary.get("by_department") or {}).items() if k != "—"},
            "avg_confidence": sum(confidences) / len(confidences) if confidences else 0.0,
            "urgent": [r for r in records if r.analysis and r.analysis.result.urgency.level in URGENT_LEVELS],
            "duplicates": [r for r in records if any(c.link_status == "confirmed" for c in r.similar)],
            "technical_errors": summary.get("failed_runs", 0),
            "correction_rate": summary.get("correction_rate") or 0.0,
        }

    def chat(self, request_id: str) -> dict:
        return self._request("GET", f"/api/v1/requests/{request_id}/messages")

    def send_chat(self, request_id: str, text: str, *, author: str | None = None) -> dict:
        return self._request(
            "POST", f"/api/v1/requests/{request_id}/messages",
            json={"text": text, "author": author or self._reviewer},
        )

    def agent_metrics(self, *, days: int = 30, agent_mode: str | None = None, prices: dict | None = None) -> dict:
        params: dict[str, object] = {"days": days}
        if agent_mode:
            params["agent_mode"] = agent_mode
        for key, value in (prices or {}).items():
            params[f"price_{key}"] = value
        return self._request("GET", "/api/v1/analytics/agent", params=params)

    def close(self) -> None:
        self._client.close()
