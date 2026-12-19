"""Тесты демо-хранилища: статусы, черновики, идемпотентность, аналитика."""

from __future__ import annotations

import pytest

from app.ui.store import ApiError, MockStore, StoreError


@pytest.fixture()
def store() -> MockStore:
    return MockStore()


def test_api_error_is_caught_as_store_error() -> None:
    # Интерфейс ловит StoreError; ошибки backend должны попадать в тот же обработчик.
    assert issubclass(ApiError, StoreError)


def test_seed_contains_required_scenarios(store: MockStore) -> None:
    records = store.list()
    statuses = {record.status for record in records}
    assert len(records) == 12
    assert {"registered", "rejected", "ready_for_confirmation", "duplicate_candidate"} <= statuses
    assert "urgent_escalation" in statuses

    registered = [record for record in records if record.status == "registered"]
    assert registered and registered[0].registration_no
    assert any(step.tool_name == "register_appeal" for step in registered[0].trace)


def test_new_request_is_analyzed(store: MockStore) -> None:
    record = store.create("В подвале дома 7 по ул. Мира протечка канализации.", "сайт")
    assert record.analysis is not None
    assert record.status == "needs_review"
    assert record.department_id == "zhkh"
    assert record.deadline_at is not None
    assert record.trace and record.trace[0].tool_name == "extract_information"


def test_accept_prepares_draft_and_confirmation_registers(store: MockStore) -> None:
    record = store.create("В подвале дома 7 по ул. Мира протечка канализации.", "сайт")
    store.submit_review(record.id, "accept", reviewer="tester")
    assert record.status == "ready_for_confirmation"
    assert record.draft is not None
    assert record.draft.status == "prepared"
    assert record.draft.payload["department"]

    store.confirm_draft(record.id, user="tester")
    assert record.status == "registered"
    assert record.registration_no
    registration_no = record.registration_no
    trace_length = len(record.trace)

    # Повторное подтверждение идемпотентно: ни новой регистрации, ни нового шага.
    store.confirm_draft(record.id, user="tester")
    assert record.registration_no == registration_no
    assert len(record.trace) == trace_length


def test_confirmation_without_draft_is_forbidden(store: MockStore) -> None:
    record = store.create("В подвале дома 7 по ул. Мира протечка канализации.", "сайт")
    with pytest.raises(StoreError):
        store.confirm_draft(record.id)


def test_registered_request_is_immutable(store: MockStore) -> None:
    registered = next(record for record in store.list() if record.status == "registered")
    with pytest.raises(StoreError):
        store.submit_review(registered.id, "accept")
    with pytest.raises(StoreError):
        store.analyze(registered.id)


def test_reject_sets_status(store: MockStore) -> None:
    record = store.create("ул. Мира, д. 7, протечка канализации в подвале.", "сайт")
    store.submit_review(record.id, "reject", comment="Не относится к компетенции.")
    assert record.status == "rejected"
    assert record.draft is None
    assert record.review is not None and record.review.comment


def test_clarify_prepares_question(store: MockStore) -> None:
    record = store.create("Лифт сломан, уже неделю не можем выйти из дома.", "сайт")
    assert record.status == "needs_clarification"
    store.submit_review(record.id, "clarify", comment="Уточните, пожалуйста, адрес дома.")
    assert record.status == "needs_clarification"
    assert record.draft is not None
    assert record.draft.action_type == "clarification"
    assert "адрес" in record.draft.payload["question"].casefold()

    store.confirm_draft(record.id, user="tester")
    assert record.draft.status == "confirmed"
    assert record.status == "needs_clarification"


def test_duplicate_link_flow(store: MockStore) -> None:
    first = store.create("На ул. Мира, д. 30 яма на дороге, пробил колесо.", "сайт")
    second = store.create("ул. Мира, д. 30 снова яма на проезжей части, нужен ремонт дороги.", "сайт")
    assert any(case.request_id == first.id for case in second.similar)

    store.set_link_decision(second.id, first.id, "confirmed", reviewer="tester")
    assert second.status == "duplicate_candidate"
    assert any(
        case.request_id == first.id and case.link_status == "confirmed" for case in second.similar
    )

    store.set_link_decision(second.id, first.id, "rejected", reviewer="tester")
    assert second.status == "needs_review"


def test_escalation_flow(store: MockStore) -> None:
    record = store.create("ул. Мира, д. 5, пахнет газом, боюсь взрыва.", "сайт")
    assert record.status == "urgent_escalation"
    store.submit_review(record.id, "escalate", comment="Передано дежурному.")
    assert record.status == "urgent_escalation"
    assert any(step.tool_name == "escalate_urgent_case" for step in record.trace)


def test_analytics_contract(store: MockStore) -> None:
    stats = store.analytics()
    for key in (
        "total",
        "by_status",
        "by_topic",
        "by_department",
        "urgent",
        "duplicates",
        "avg_confidence",
        "correction_rate",
        "technical_errors",
    ):
        assert key in stats
    assert stats["total"] == len(store.list())
    assert stats["urgent"]
    assert stats["duplicates"]


def test_unknown_id_raises(store: MockStore) -> None:
    with pytest.raises(StoreError):
        store.get("REQ-9999")
