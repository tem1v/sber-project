"""Обратная связь с гражданином: статус resolved, outbox уведомлений, ответы на уточнения."""

from tests.conftest import NO_ADDRESS, NORMAL

CHAT = "100500"


def _tg(create, text=NORMAL, chat=CHAT):
    return create(text, source_channel="telegram", citizen_chat_id=chat)


def _analyze(client, rid):
    r = client.post(f"/api/v1/requests/{rid}/analyze")
    assert r.status_code == 200, r.text
    return r.json()


def _pending(client):
    return client.get("/api/v1/notifications/pending").json()


def _register(client, rid):
    assert client.post(f"/api/v1/requests/{rid}/review", json={"decision": "accept"}).status_code == 200
    r = client.post(f"/api/v1/requests/{rid}/confirm-registration")
    assert r.status_code == 200, r.text
    return r.json()


def test_create_from_telegram_and_filter_by_chat(client, create):
    mine = _tg(create)
    _tg(create, chat="777")
    create(NORMAL)
    assert mine["source_channel"] == "telegram" and mine["citizen_chat_id"] == CHAT
    items = client.get("/api/v1/requests", params={"citizen_chat_id": CHAT}).json()["items"]
    assert [i["id"] for i in items] == [mine["id"]]


def test_bad_chat_id_rejected(client):
    r = client.post("/api/v1/requests", json={"raw_text": NORMAL, "citizen_chat_id": "abc"})
    assert r.status_code == 422


def test_analysis_sends_nothing(client, create):
    rid = _tg(create)["id"]
    _analyze(client, rid)
    assert _pending(client) == []  # агент ничего гражданину не отправляет


def test_registration_and_resolve_notify_once(client, create):
    rid = _tg(create)["id"]
    _analyze(client, rid)
    reg = _register(client, rid)
    client.post(f"/api/v1/requests/{rid}/confirm-registration")  # повтор — без второго уведомления
    pending = _pending(client)
    assert [n["kind"] for n in pending] == ["registered"]
    assert reg["registration_number"] in pending[0]["text"] and pending[0]["recipient"] == CHAT

    r = client.post(f"/api/v1/requests/{rid}/resolve", json={"resolved_by": "op", "comment": "Лифт починили"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "resolved" and not r.json()["already_resolved"]
    again = client.post(f"/api/v1/requests/{rid}/resolve").json()
    assert again["already_resolved"] is True

    kinds = [n["kind"] for n in _pending(client)]
    assert kinds == ["registered", "resolved"]
    assert "Лифт починили" in _pending(client)[1]["text"]

    detail = client.get(f"/api/v1/requests/{rid}").json()
    assert detail["request"]["resolved_by"] == "op" and detail["request"]["resolved_at"]
    assert len(detail["notifications"]) == 2
    summary = client.get("/api/v1/analytics/summary").json()
    assert summary["resolved"] == 1 and summary["registered"] == 1


def test_resolve_only_after_registration(client, create):
    rid = _tg(create)["id"]
    r = client.post(f"/api/v1/requests/{rid}/resolve")
    assert r.status_code == 409 and r.json()["code"] == "NOT_REGISTERED"
    _analyze(client, rid)
    assert client.post(f"/api/v1/requests/{rid}/resolve").status_code == 409
    assert client.post("/api/v1/requests/99999/resolve").status_code == 404


def test_web_request_has_no_notifications(client, create):
    rid = create(NORMAL)["id"]
    _analyze(client, rid)
    _register(client, rid)
    client.post(f"/api/v1/requests/{rid}/resolve")
    assert _pending(client) == []
    assert "resolve" not in client.get(f"/api/v1/requests/{rid}").json()["allowed_actions"]


def test_clarification_round_trip(client, create):
    rid = _tg(create, NO_ADDRESS)["id"]
    assert _analyze(client, rid)["status"] == "needs_clarification"
    # до подтверждения сотрудником вопрос не уходит
    client.post(f"/api/v1/requests/{rid}/review", json={"decision": "request_clarification"})
    assert _pending(client) == []
    client.post(f"/api/v1/requests/{rid}/clarification")
    client.post(f"/api/v1/requests/{rid}/clarification")  # идемпотентно
    pending = _pending(client)
    assert len(pending) == 1 and pending[0]["kind"] == "clarification"
    assert pending[0]["payload"]["questions"]

    # чужой чат — как будто обращения нет
    r = client.post(f"/api/v1/requests/{rid}/citizen-reply", json={"citizen_chat_id": "1", "text": "ул. Мира, д. 3"})
    assert r.status_code == 404
    r = client.post(
        f"/api/v1/requests/{rid}/citizen-reply",
        json={"citizen_chat_id": CHAT, "text": "Адрес: ул. Гагарина, д. 7"},
    )
    assert r.status_code == 201, r.text

    res = _analyze(client, rid)
    assert res["status"] != "needs_clarification"
    detail = client.get(f"/api/v1/requests/{rid}").json()
    assert detail["request"]["raw_text"] == NO_ADDRESS  # исходный текст не изменён
    assert detail["citizen_replies"][0]["text"] == "Адрес: ул. Гагарина, д. 7"
    assert "Гагарина" in (detail["request"]["address"] or "")
    assert detail["analysis_versions"] == 2

    # после повторного анализа уточнение уже не ждём
    r = client.post(f"/api/v1/requests/{rid}/citizen-reply", json={"citizen_chat_id": CHAT, "text": "ещё"})
    assert r.status_code == 409 and r.json()["code"] == "CLARIFICATION_NOT_REQUESTED"


def test_reject_notifies(client, create):
    rid = _tg(create)["id"]
    _analyze(client, rid)
    client.post(f"/api/v1/requests/{rid}/review", json={"decision": "reject", "comment": "внутренний комментарий"})
    pending = _pending(client)
    assert [n["kind"] for n in pending] == ["rejected"]
    assert "внутренний" not in pending[0]["text"]  # внутренние комментарии гражданину не уходят


def test_outbox_delivery_marks(client, create):
    rid = _tg(create)["id"]
    _analyze(client, rid)
    _register(client, rid)
    nid = _pending(client)[0]["id"]

    for _ in range(4):
        r = client.post(f"/api/v1/notifications/{nid}/failed", json={"error": "Forbidden: bot was blocked"})
        assert r.json()["status"] == "pending"
    assert client.post(f"/api/v1/notifications/{nid}/failed", json={"error": "x"}).json()["status"] == "failed"
    assert _pending(client) == []

    rid2 = _tg(create, chat="42")["id"]
    _analyze(client, rid2)
    _register(client, rid2)
    nid2 = _pending(client)[0]["id"]
    assert client.post(f"/api/v1/notifications/{nid2}/sent").json()["status"] == "sent"
    assert client.post(f"/api/v1/notifications/{nid2}/sent").status_code == 200  # идемпотентно
    assert client.post(f"/api/v1/notifications/{nid2}/failed", json={"error": "x"}).status_code == 409
    assert _pending(client) == []
    assert client.post("/api/v1/notifications/999/sent").status_code == 404


def test_citizen_rate_limit(client, create, monkeypatch):
    from app.core.config import get_settings

    for _ in range(3):
        _tg(create)
    r = client.post("/api/v1/requests", json={"raw_text": NORMAL, "source_channel": "telegram", "citizen_chat_id": CHAT})
    assert r.status_code == 429 and r.json()["code"] == "RATE_LIMITED"
    assert r.json()["details"] == {"limit": 3, "window_minutes": 10}
    # другие чаты и обращения без чата (сайт, телефон) не ограничиваются
    _tg(create, chat="9")
    for _ in range(4):
        create(NORMAL)
    # окно прошло — снова можно
    monkeypatch.setattr(get_settings(), "citizen_window_minutes", 0)
    _tg(create)
