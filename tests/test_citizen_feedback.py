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


# ── чат сотрудника с гражданином ──────────────────────────────


def test_chat_round_trip(client, create):
    rid = _tg(create)["id"]
    r = client.post(f"/api/v1/requests/{rid}/messages", json={"text": "Какой подъезд?", "author": "op-1"})
    assert r.status_code == 201, r.text
    assert r.json()["direction"] == "to_citizen" and r.json()["delivery"] == "pending"
    pending = _pending(client)
    assert [n["kind"] for n in pending] == ["message"] and "Какой подъезд?" in pending[0]["text"]

    # чужой чат — как будто обращения нет
    r = client.post(f"/api/v1/requests/{rid}/messages/citizen", json={"citizen_chat_id": "1", "text": "x"})
    assert r.status_code == 404
    r = client.post(f"/api/v1/requests/{rid}/messages/citizen", json={"citizen_chat_id": CHAT, "text": "Второй подъезд"})
    assert r.status_code == 201
    client.post(f"/api/v1/notifications/{pending[0]['id']}/sent")

    chat = client.get(f"/api/v1/requests/{rid}/messages").json()
    assert chat["can_send"] is True
    assert [(i["direction"], i["text"], i["delivery"]) for i in chat["items"]] == [
        ("to_citizen", "Какой подъезд?", "sent"),
        ("from_citizen", "Второй подъезд", None),
    ]
    # сообщение гражданина учитывается при повторном анализе, исходный текст не меняется
    _analyze(client, rid)
    run = client.get(f"/api/v1/requests/{rid}/trace").json()["runs"][-1]
    detail = client.get(f"/api/v1/requests/{rid}").json()
    assert detail["request"]["raw_text"] == NORMAL
    from app.db.models import AgentRun  # noqa: F401  (state хранит текст анализа)
    assert run["status"] == "succeeded"


def test_chat_timeline_includes_clarification_and_status(client, create):
    rid = _tg(create, NO_ADDRESS)["id"]
    _analyze(client, rid)
    client.post(f"/api/v1/requests/{rid}/review", json={"decision": "request_clarification"})
    client.post(f"/api/v1/requests/{rid}/clarification")
    client.post(f"/api/v1/requests/{rid}/citizen-reply", json={"citizen_chat_id": CHAT, "text": "ул. Гагарина, д. 7"})
    client.post(f"/api/v1/requests/{rid}/messages", json={"text": "Спасибо, приняли"})
    kinds = [i["kind"] for i in client.get(f"/api/v1/requests/{rid}/messages").json()["items"]]
    assert kinds == ["clarification", "clarification_answer", "chat"]


def test_chat_unavailable_without_telegram(client, create):
    rid = create(NORMAL)["id"]
    r = client.post(f"/api/v1/requests/{rid}/messages", json={"text": "привет"})
    assert r.status_code == 409 and r.json()["code"] == "NO_CITIZEN_CHANNEL"
    assert client.get(f"/api/v1/requests/{rid}/messages").json() == {
        "request_id": rid, "can_send": False, "closed": False, "items": [],
    }
    assert client.post(f"/api/v1/requests/{rid}/messages", json={"text": "  "}).status_code == 422


def test_chat_closed_after_reject(client, create):
    rid = _tg(create)["id"]
    _analyze(client, rid)
    assert client.post(f"/api/v1/requests/{rid}/messages", json={"text": "Уточните адрес"}).status_code == 201
    client.post(f"/api/v1/requests/{rid}/review", json={"decision": "reject", "comment": "троллинг"})

    chat = client.get(f"/api/v1/requests/{rid}/messages").json()
    assert chat["closed"] is True and chat["can_send"] is False
    assert len(chat["items"]) == 2  # история остаётся: сообщение сотрудника + уведомление об отказе

    r = client.post(f"/api/v1/requests/{rid}/messages/citizen", json={"citizen_chat_id": CHAT, "text": "ez"})
    assert r.status_code == 409 and r.json()["code"] == "REQUEST_CLOSED"
    r = client.post(f"/api/v1/requests/{rid}/messages", json={"text": "ещё вопрос"})
    assert r.status_code == 409 and r.json()["code"] == "REQUEST_CLOSED"
    # чужой chat_id по-прежнему не узнаёт о существовании обращения
    r = client.post(f"/api/v1/requests/{rid}/messages/citizen", json={"citizen_chat_id": "1", "text": "x"})
    assert r.status_code == 404
    assert len(client.get(f"/api/v1/requests/{rid}/messages").json()["items"]) == 2


def test_chat_closed_after_resolve(client, create):
    rid = _tg(create)["id"]
    _analyze(client, rid)
    _register(client, rid)
    assert client.get(f"/api/v1/requests/{rid}/messages").json()["closed"] is False
    client.post(f"/api/v1/requests/{rid}/resolve", json={"comment": "Сделано"})
    assert client.get(f"/api/v1/requests/{rid}/messages").json()["closed"] is True
    r = client.post(f"/api/v1/requests/{rid}/messages/citizen", json={"citizen_chat_id": CHAT, "text": "спасибо!"})
    assert r.status_code == 409 and r.json()["code"] == "REQUEST_CLOSED"


def test_analysis_text_includes_chat(db):
    from app.db.models import Request, RequestMessage
    from app.services.notifications import analysis_text

    req = Request(source_channel="telegram", raw_text="Яма", received_at=__import__("datetime").datetime.now(),
                  status="new", citizen_chat_id=CHAT, metadata_json={})
    db.add(req)
    db.flush()
    db.add(RequestMessage(request_id=req.id, direction="from_citizen", author="citizen", text="у дома 5"))
    db.add(RequestMessage(request_id=req.id, direction="to_citizen", author="op", text="где?"))
    db.flush()
    db.refresh(req)
    assert analysis_text(req) == "Яма\n\nСообщение гражданина в чате: у дома 5"
