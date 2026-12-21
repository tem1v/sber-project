"""Telegram-бот: диалог с гражданином поверх настоящего API (Telegram подменён фейком)."""

import httpx
import pytest

from app.bot import texts
from app.bot.backend import BackendClient
from app.bot.service import CitizenBot
from tests.conftest import NO_ADDRESS, NORMAL, URGENT

CHAT = 555


@pytest.fixture
def anyio_backend():
    return "asyncio"


class FakeTelegram:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.answered: list[str] = []
        self.fail_for: set[str] = set()
        self._next_id = 1000

    async def send_message(self, chat_id, text, reply_markup=None):
        if str(chat_id) in self.fail_for:
            raise RuntimeError("Forbidden: bot was blocked by the user")
        self._next_id += 1
        self.sent.append({"chat_id": str(chat_id), "text": text, "markup": reply_markup, "message_id": self._next_id})
        return {"message_id": self._next_id}

    async def answer_callback(self, callback_id, text=None):
        self.answered.append(callback_id)

    def last(self) -> dict:
        return self.sent[-1]


def msg(text, chat=CHAT, reply_to=None, chat_type="private"):
    m = {"message_id": 1, "chat": {"id": chat, "type": chat_type}, "text": text}
    if reply_to:
        m["reply_to_message"] = {"message_id": reply_to}
    return {"update_id": 1, "message": m}


def callback(data, chat=CHAT):
    return {"update_id": 2, "callback_query": {"id": "cb1", "data": data, "from": {"id": chat},
                                               "message": {"message_id": 5, "chat": {"id": chat}}}}


@pytest.fixture
async def bot(app):
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")
    tg = FakeTelegram()
    b = CitizenBot(tg, BackendClient("http://testserver", http=http))
    b.fake = tg
    yield b
    await http.aclose()


@pytest.mark.anyio
async def test_start_and_short_messages(bot):
    await bot.handle_update(msg("/start"))
    assert "Опишите проблему" in bot.fake.last()["text"]
    await bot.handle_update(msg("привет"))
    assert bot.fake.last()["text"] == texts.TOO_SHORT
    await bot.handle_update({"update_id": 3, "message": {"chat": {"id": CHAT, "type": "private"}, "photo": []}})
    assert bot.fake.last()["text"] == texts.ONLY_TEXT
    await bot.handle_update(msg("Не работает лифт в доме 5", chat_type="group"))
    assert bot.fake.last()["text"] == texts.ONLY_PRIVATE


@pytest.mark.anyio
async def test_new_request_and_status(bot, client):
    await bot.handle_update(msg(NORMAL))
    reply = bot.fake.last()["text"]
    assert "принято" in reply and "№1" in reply
    detail = client.get("/api/v1/requests/1").json()
    assert detail["request"]["source_channel"] == "telegram"
    assert detail["request"]["citizen_chat_id"] == str(CHAT)
    assert detail["analysis"] is not None  # бот сразу запускает агента

    await bot.handle_update(msg("/status"))
    assert "Ваши обращения" in bot.fake.last()["text"]
    await bot.handle_update(msg("/status", chat=999))
    assert bot.fake.last()["text"] == texts.NO_REQUESTS  # чужие обращения не видны


@pytest.mark.anyio
async def test_urgent_request_hint(bot):
    await bot.handle_update(msg(URGENT))
    assert "112" in bot.fake.last()["text"]


@pytest.mark.anyio
async def test_clarification_dialog(bot, client):
    await bot.handle_update(msg(NO_ADDRESS))
    rid = 1
    assert client.get(f"/api/v1/requests/{rid}").json()["request"]["status"] == "needs_clarification"

    # до подтверждения сотрудником бот ничего не отправляет
    assert await bot.deliver_notifications() == 0
    client.post(f"/api/v1/requests/{rid}/review", json={"decision": "request_clarification"})
    client.post(f"/api/v1/requests/{rid}/clarification", json={"confirmed_by": "op"})

    assert await bot.deliver_notifications() == 1
    question = bot.fake.last()
    assert question["chat_id"] == str(CHAT) and "уточнение" in question["text"]
    assert question["markup"]["inline_keyboard"][0][0]["callback_data"] == f"reply:{rid}"
    assert await bot.deliver_notifications() == 0  # доставлено один раз

    await bot.handle_update(callback(f"reply:{rid}"))
    assert bot.fake.answered == ["cb1"] and "одним сообщением" in bot.fake.last()["text"]
    await bot.handle_update(msg("Адрес: ул. Гагарина, д. 7"))
    assert "Ответ добавлен" in bot.fake.last()["text"]

    detail = client.get(f"/api/v1/requests/{rid}").json()
    assert detail["citizen_replies"][0]["text"] == "Адрес: ул. Гагарина, д. 7"
    assert detail["request"]["status"] != "needs_clarification"
    assert detail["analysis_versions"] == 2
    # следующее сообщение — уже новое обращение, а не ответ
    await bot.handle_update(msg("Во дворе дома 3 по улице Мира сломана скамейка"))
    assert "№2" in bot.fake.last()["text"]


@pytest.mark.anyio
async def test_reply_by_quoting_question(bot, client):
    await bot.handle_update(msg(NO_ADDRESS))
    client.post("/api/v1/requests/1/review", json={"decision": "request_clarification"})
    client.post("/api/v1/requests/1/clarification")
    await bot.deliver_notifications()
    question_id = bot.fake.last()["message_id"]
    await bot.handle_update(msg("ул. Гагарина, д. 7", reply_to=question_id))
    assert "Ответ добавлен" in bot.fake.last()["text"]


@pytest.mark.anyio
async def test_cancel_and_stale_reply(bot, client):
    await bot.handle_update(msg("/cancel"))
    assert bot.fake.last()["text"] == texts.NOTHING_TO_CANCEL
    await bot.handle_update(msg(NORMAL))  # обращение №1, уточнение не запрошено
    await bot.handle_update(callback("reply:1"))
    await bot.handle_update(msg("какой-то ответ на вопрос"))
    assert bot.fake.last()["text"] == texts.REPLY_NOT_EXPECTED.format(id=1)
    await bot.handle_update(callback("reply:1"))
    await bot.handle_update(msg("/cancel"))
    assert bot.fake.last()["text"] == texts.REPLY_CANCELLED


@pytest.mark.anyio
async def test_status_notifications(bot, client):
    await bot.handle_update(msg(NORMAL))
    client.post("/api/v1/requests/1/review", json={"decision": "accept"})
    num = client.post("/api/v1/requests/1/confirm-registration").json()["registration_number"]
    client.post("/api/v1/requests/1/resolve", json={"comment": "Лифт отремонтирован"})

    assert await bot.deliver_notifications() == 2
    registered, resolved = bot.fake.sent[-2:]
    assert num in registered["text"] and registered["markup"] is None
    assert "выполнены" in resolved["text"] and "Лифт отремонтирован" in resolved["text"]

    await bot.handle_update(msg("/status"))
    assert "выполнено" in bot.fake.last()["text"] and num in bot.fake.last()["text"]


@pytest.mark.anyio
async def test_blocked_user_does_not_break_delivery(bot, client):
    await bot.handle_update(msg(NORMAL))
    await bot.handle_update(msg(NORMAL, chat=777))
    for rid in (1, 2):
        client.post(f"/api/v1/requests/{rid}/review", json={"decision": "accept"})
        client.post(f"/api/v1/requests/{rid}/confirm-registration")
    bot.fake.fail_for = {str(CHAT)}
    assert await bot.deliver_notifications() == 1  # второму гражданину доставлено
    pending = client.get("/api/v1/notifications/pending").json()
    assert len(pending) == 1 and pending[0]["attempts"] == 1 and "blocked" in pending[0]["last_error"]


@pytest.mark.anyio
async def test_backend_down(app):
    def boom(request):
        raise httpx.ConnectError("down")

    http = httpx.AsyncClient(transport=httpx.MockTransport(boom), base_url="http://x")
    tg = FakeTelegram()
    b = CitizenBot(tg, BackendClient("http://x", http=http))
    await b.handle_update(msg(NORMAL))
    assert tg.last()["text"] == texts.SERVICE_DOWN
    assert await b.deliver_notifications() == 0
    await http.aclose()


@pytest.mark.anyio
async def test_bot_rate_limited_by_backend(bot, client):
    for i in range(3):
        await bot.handle_update(msg(f"Не работает фонарь у дома {i + 1} на улице Ленина"))
    await bot.handle_update(msg("Не работает фонарь у дома 9 на улице Ленина"))
    assert bot.fake.last()["text"] == texts.RATE_LIMITED
    assert client.get("/api/v1/requests").json()["total"] == 3


def test_flood_guard_window():
    from app.bot.service import FloodGuard

    now = [0.0]
    guard = FloodGuard(limit=3, window_s=60, clock=lambda: now[0])
    assert [guard.check("a") for _ in range(5)] == ["ok", "ok", "ok", "warn", "drop"]
    assert guard.check("b") == "ok"  # другие чаты не затронуты
    now[0] = 61
    assert guard.check("a") == "ok"  # окно прошло


@pytest.mark.anyio
async def test_bot_flood_guard(app):
    from app.bot.service import FloodGuard

    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")
    tg = FakeTelegram()
    b = CitizenBot(tg, BackendClient("http://testserver", http=http), flood=FloodGuard(limit=2))
    for _ in range(5):
        await b.handle_update(msg("/start"))
    assert [m["text"] for m in tg.sent] == [texts.START, texts.START, texts.TOO_MANY_MESSAGES]
    await http.aclose()


@pytest.mark.anyio
async def test_chat_with_employee(bot, client):
    await bot.handle_update(msg(NORMAL))
    client.post("/api/v1/requests/1/messages", json={"text": "Какой подъезд?", "author": "op"})
    assert await bot.deliver_notifications() == 1
    sent = bot.fake.last()
    assert "Какой подъезд?" in sent["text"]
    assert sent["markup"]["inline_keyboard"][0][0]["callback_data"] == "chat:1"

    await bot.handle_update(callback("chat:1"))
    assert "Вы в чате" in bot.fake.last()["text"]
    await bot.handle_update(msg("Второй подъезд"))
    await bot.handle_update(msg("И лифт тоже не работает"))  # чат не закрывается после одного сообщения
    assert bot.fake.last()["text"] == texts.CHAT_SENT
    items = client.get("/api/v1/requests/1/messages").json()["items"]
    assert [i["text"] for i in items if i["direction"] == "from_citizen"] == ["Второй подъезд", "И лифт тоже не работает"]
    assert items[0]["delivery"] == "sent"

    await bot.handle_update(msg("/cancel"))
    assert bot.fake.last()["text"] == texts.CHAT_LEFT
    await bot.handle_update(msg("Во дворе дома 3 по улице Мира сломана скамейка"))
    assert "№2" in bot.fake.last()["text"]  # после выхода — новое обращение


@pytest.mark.anyio
async def test_chat_reply_by_quoting(bot, client):
    await bot.handle_update(msg(NORMAL))
    client.post("/api/v1/requests/1/messages", json={"text": "Уточните этаж"})
    await bot.deliver_notifications()
    await bot.handle_update(msg("Пятый этаж", reply_to=bot.fake.last()["message_id"]))
    assert bot.fake.last()["text"] == texts.CHAT_SENT
    assert client.get("/api/v1/requests/1/messages").json()["items"][-1]["text"] == "Пятый этаж"


@pytest.mark.anyio
async def test_chat_closed_when_request_rejected(bot, client):
    await bot.handle_update(msg(NORMAL))
    client.post("/api/v1/requests/1/messages", json={"text": "Уточните, что случилось"})
    await bot.deliver_notifications()
    employee_msg = bot.fake.last()["message_id"]
    await bot.handle_update(callback("chat:1"))
    await bot.handle_update(msg("глотай пыль"))
    assert bot.fake.last()["text"] == texts.CHAT_SENT

    client.post("/api/v1/requests/1/review", json={"decision": "reject", "comment": "троллинг"})
    await bot.deliver_notifications()
    # гражданин получил отказ и явное сообщение, что чат завершён
    assert "№1" in bot.fake.sent[-2]["text"]
    assert bot.fake.last()["text"] == texts.CHAT_CLOSED.format(id=1)
    assert 1 not in bot.chats.values()

    # ответ «реплаем» на старое сообщение сотрудника в закрытое обращение не попадает
    await bot.handle_update(msg("а я всё равно пишу сюда", reply_to=employee_msg))
    assert bot.fake.last()["text"] == texts.CHAT_CLOSED.format(id=1)
    citizen = [i for i in client.get("/api/v1/requests/1/messages").json()["items"] if i["direction"] == "from_citizen"]
    assert [i["text"] for i in citizen] == ["глотай пыль"]


@pytest.mark.anyio
async def test_old_chat_button_after_close(bot, client):
    await bot.handle_update(msg(NORMAL))
    client.post("/api/v1/requests/1/messages", json={"text": "Вопрос"})
    await bot.deliver_notifications()
    client.post("/api/v1/requests/1/review", json={"decision": "reject"})
    await bot.deliver_notifications()
    # гражданин не был в чате — лишнего сообщения о закрытии нет
    assert texts.CHAT_CLOSED.format(id=1) not in [m["text"] for m in bot.fake.sent]
    # нажал старую кнопку «Ответить в чат» уже после отказа
    await bot.handle_update(callback("chat:1"))
    await bot.handle_update(msg("ну и что дальше"))
    assert bot.fake.last()["text"] == texts.CHAT_CLOSED.format(id=1)
    assert 1 not in bot.chats.values()
