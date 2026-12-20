"""Интеграция модулей: LLM-экстрактор (Участник 1) ↔ backend ↔ интерфейс в режиме API."""

import pytest

from app.ai import get_extractor, to_routing_taxonomy
from app.ai.heuristics import _find_address, _find_urgency
from app.ai.schemas import example_result
from app.core.config import get_settings
from app.core.taxonomy import canonical_topic

GAS = "Сильно пахнет газом в подъезде дома 12 на улице Мира, срочно!"
LIFT = "Не работает лифт по адресу ул. Гагарина, д. 7, пожилые жители не могут спуститься."
GARBAGE = "На улице Ленина, д. 40 не вывозят мусор вторую неделю, контейнеры переполнены."


@pytest.fixture
def llm_mode(monkeypatch):
    """Backend анализирует через модуль Участника 1 (провайдер mock — без сети и ключей)."""
    settings = get_settings()
    monkeypatch.setattr(settings, "extractor", "llm")
    monkeypatch.setattr(settings, "llm_provider", "mock")


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("жилищно-коммунальное хозяйство", "ЖКХ"),
        ("Дорожное  хозяйство", "Дороги"),
        ("социальная поддержка", "Социальная защита"),
        ("ЖКХ", "ЖКХ"),
        ("неизвестная тема", "неизвестная тема"),
        ("торговля", "Торговля и реклама"),
        ("школьная инфраструктура", "Образование"),
        ("незаконное строительство", "Строительство"),
        ("Благоустройство", "Благоустройство"),
    ],
)
def test_canonical_topic(name, expected):
    assert canonical_topic(name) == expected


def test_taxonomy_adapter_keeps_other_fields():
    raw = example_result()
    mapped = to_routing_taxonomy(raw)
    assert [t.name for t in mapped.topics] == ["Дороги"]
    assert mapped.address == raw.address and mapped.summary == raw.summary


@pytest.mark.parametrize(
    ("text", "address"),
    [
        (GAS, "улице Мира, дома 12"),
        ("Яма на дороге на улице Ленина, д. 5", "улице Ленина, д. 5"),
        ("Проспект Мира, дом 31 — нет света", "Проспект Мира, дом 31"),
    ],
)
def test_heuristic_address_in_oblique_cases(text, address):
    assert _find_address(text)[0] == address


def test_heuristic_gas_smell_is_critical():
    assert _find_urgency(GAS)["level"] == "critical"
    assert _find_urgency("Не пахнет газом, всё в порядке")["level"] != "critical"


def test_llm_gas_goes_to_emergency_service(llm_mode):
    res = get_extractor("llm")(GAS)
    assert res.topics[0].name == "Аварийная ситуация"
    assert res.urgency.level == "critical" and res.urgency.requires_human_review


def test_backend_routes_llm_topics(client, analyzed, llm_mode):
    gas = analyzed(GAS)
    assert gas["status"] == "urgent_escalation"
    detail = client.get(f"/api/v1/requests/{gas['request_id']}").json()
    assert detail["request"]["department_name"] == "Единая дежурно-диспетчерская служба"

    garbage = analyzed(GARBAGE)
    detail = client.get(f"/api/v1/requests/{garbage['request_id']}").json()
    assert detail["request"]["topic"] == "Благоустройство"
    assert detail["request"]["department_name"] == "Отдел благоустройства"
    assert detail["deadline"] is not None
    # исходный вывод модели сохранён (с темами справочника) и проходит контракт
    assert detail["analysis"]["extracted"]["topics"][0]["name"] == "Благоустройство"


# ── интерфейс сотрудника поверх настоящего API ──────────────────


@pytest.fixture
def api_store(client):
    from app.ui import mock_data
    from app.ui.store import ApiDataSource

    saved = (list(mock_data.DEPARTMENTS), dict(mock_data.DEPARTMENT_BY_ID))
    store = ApiDataSource("http://testserver")
    store._client = client  # TestClient — это httpx.Client, ходим в приложение без сети
    store.ping()
    yield store
    mock_data.DEPARTMENTS[:] = saved[0]
    mock_data.DEPARTMENT_BY_ID.clear()
    mock_data.DEPARTMENT_BY_ID.update(saved[1])


def test_ui_loads_backend_departments(api_store):
    from app.ui import mock_data

    names = {d["name"] for d in mock_data.DEPARTMENTS}
    assert "Управление ЖКХ района" in names
    assert all(d["id"].isdigit() for d in mock_data.DEPARTMENTS)


def test_ui_full_flow_through_api(api_store, llm_mode):
    record = api_store.create(LIFT, "телефон")
    assert record.channel == "телефон"
    assert record.analysis is not None and record.trace
    assert record.department_name == "Управление ЖКХ района"

    record = api_store.create(GARBAGE, "сайт")
    assert record.status == "needs_review"
    record = api_store.submit_review(record.id, "accept", comment="ок")
    assert record.status == "ready_for_confirmation"
    assert record.draft and record.draft.status == "prepared"
    record = api_store.confirm_draft(record.id)
    assert record.status == "registered" and record.registration_no.startswith("CF-")

    ids = [r.id for r in api_store.list()]
    assert record.id in ids
    assert api_store.list(statuses=["registered"])[0].id == record.id


def test_ui_correction_and_clarification(api_store, llm_mode):
    from app.ui import mock_data

    record = api_store.create(GARBAGE, "сайт")
    other = next(d["id"] for d in mock_data.DEPARTMENTS if d["name"] == "Отдел дорожного хозяйства")
    # «принять» с правками превращается в correct
    record = api_store.submit_review(record.id, "accept", corrected_fields={"department_id": other})
    assert record.department_name == "Отдел дорожного хозяйства"
    assert record.review.decision == "correct"

    record = api_store.create("Помогите, пожалуйста, разобраться с проблемой во дворе", "сайт")
    record = api_store.submit_review(record.id, "clarify", comment="Укажите адрес")
    assert record.draft.action_type == "clarification"
    assert record.draft.payload["questions"] == ["Укажите адрес"]
    record = api_store.confirm_draft(record.id)
    assert record.draft.status == "confirmed"


def test_ui_reports_backend_errors(api_store):
    from app.ui.store import ApiError, StoreError

    with pytest.raises(ApiError, match="NOT_FOUND|не найден"):
        api_store.get("99999")
    record = api_store.create(GARBAGE, "сайт")
    with pytest.raises(StoreError):
        api_store.submit_review(record.id, "accept", corrected_fields={"department_id": "obr"})


def test_ui_analytics_shape(api_store, llm_mode):
    api_store.create(GAS, "телефон")
    stats = api_store.analytics()
    assert stats["total"] == 1
    assert len(stats["urgent"]) == 1
    assert isinstance(stats["correction_rate"], float)
    assert 0 <= stats["avg_confidence"] <= 1


def test_ui_resolve_and_citizen_feedback(api_store, client):
    from app.ui.store import StoreError

    created = client.post(
        "/api/v1/requests",
        json={"raw_text": GARBAGE, "source_channel": "telegram", "citizen_chat_id": "321"},
    ).json()
    rid = str(created["id"])
    record = api_store.analyze(rid)
    assert record.channel == "Telegram"
    with pytest.raises(StoreError):
        api_store.resolve(rid)  # ещё не зарегистрировано
    api_store.submit_review(rid, "accept")
    api_store.confirm_draft(rid)
    record = api_store.resolve(rid, comment="Мусор вывезен")
    assert record.status == "resolved" and record.resolution_comment == "Мусор вывезен"
    assert any("выполнении" in n for n in record.notifications)


def test_mock_store_resolve():
    from app.ui.store import MockStore, StoreError

    store = MockStore()
    record = next(r for r in store.list() if r.status != "registered")
    with pytest.raises(StoreError):
        store.resolve(record.id)
    registered = [r for r in store.list() if r.status == "registered"]
    if registered:
        assert store.resolve(registered[0].id).status == "resolved"


def test_secondary_topic_does_not_override_main_department(client, analyzed, override_agent):
    """Регрессия из оценки (case-23/27): проверка второй темы перезаписывала ведомство главной."""
    from tests.test_llm_agent import PolicyLLM
    from app.agent.agent import LLMAgent

    script = [
        ("analyze_text", {}, "анализ"),
        ("find_department", {}, "главная тема"),
        ("find_department", {"topic": "Транспорт"}, "вторая тема"),
        ("validate_route", {}, "проверка"),
        ("finish", {"reason": "готово"}, "конец"),
    ]
    override_agent(LLMAgent(llm=PolicyLLM(lambda results, messages: script[len(results)])))
    text = "На улице Ленина, д. 5 не вывозят мусор, а автобус 12 ходит раз в час"
    rid = analyzed(text)["request_id"]
    detail = client.get(f"/api/v1/requests/{rid}").json()
    assert detail["request"]["department_name"] == "Отдел благоустройства"
    assert {c["department_code"] for c in detail["department_candidates"]} >= {"BLAG", "TRANSPORT"}
