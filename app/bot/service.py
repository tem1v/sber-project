"""Логика бота для граждан.

* Новое текстовое сообщение → обращение в backend (канал telegram) + запуск анализа агентом.
* /status → список обращений этого чата.
* Уточнения: сотрудник подтверждает вопрос в интерфейсе → backend кладёт сообщение в outbox →
  бот отправляет его с кнопкой «Ответить» → ответ гражданина уходит в backend → повторный анализ.
* Регистрация / «выполнено» / отклонение — тоже через outbox, только по действию сотрудника.

В логи не пишем тексты обращений и идентификаторы чатов (персональные данные).
"""

import asyncio
import logging
import re
import time
from collections import deque
from collections.abc import Callable
from typing import Protocol

from app.bot import texts
from app.bot.backend import BackendClient, BackendError

log = logging.getLogger("civicflow.bot")

MIN_TEXT_CHARS = 12
_REPLY_CB = re.compile(r"^reply:(\d+)$")


class Messenger(Protocol):
    async def send_message(self, chat_id: int | str, text: str, reply_markup: dict | None = None) -> dict: ...

    async def answer_callback(self, callback_id: str, text: str | None = None) -> None: ...


def reply_keyboard(request_id: int) -> dict:
    return {"inline_keyboard": [[{"text": texts.REPLY_BUTTON, "callback_data": f"reply:{request_id}"}]]}


class FloodGuard:
    """Скользящее окно: не больше `limit` сообщений с чата за `window_s` секунд."""

    def __init__(self, limit: int, window_s: float = 60.0, clock: Callable[[], float] = time.monotonic) -> None:
        self.limit = limit
        self.window_s = window_s
        self.clock = clock
        self._hits: dict[str, deque[float]] = {}
        self._warned: set[str] = set()

    def check(self, chat_id: str) -> str:
        """'ok' — обработать; 'warn' — первый перебор (предупредить); 'drop' — молча игнорировать."""
        now = self.clock()
        hits = self._hits.setdefault(chat_id, deque())
        while hits and now - hits[0] > self.window_s:
            hits.popleft()
        if len(hits) >= self.limit:
            if chat_id in self._warned:
                return "drop"
            self._warned.add(chat_id)
            return "warn"
        hits.append(now)
        self._warned.discard(chat_id)
        return "ok"


class CitizenBot:
    def __init__(self, messenger: Messenger, backend: BackendClient, *, flood: FloodGuard | None = None) -> None:
        self.tg = messenger
        self.backend = backend
        self.flood = flood or FloodGuard(limit=12)
        # chat_id -> request_id, по которому ждём ответ на уточнение (нажата кнопка «Ответить»)
        self.awaiting: dict[str, int] = {}
        # (chat_id, message_id) отправленного уточнения -> request_id: ответ «реплаем» на сообщение
        self.clarification_messages: dict[tuple[str, int], int] = {}

    # ── входящие обновления ─────────────────────────────────
    async def handle_update(self, update: dict) -> None:
        try:
            if "callback_query" in update:
                await self._on_callback(update["callback_query"])
            elif "message" in update:
                await self._on_message(update["message"])
        except Exception:  # noqa: BLE001 — одно сломанное обновление не должно останавливать бота
            log.exception("Ошибка обработки обновления %s", update.get("update_id"))

    async def _on_callback(self, cq: dict) -> None:
        chat_id = str(cq["message"]["chat"]["id"]) if cq.get("message") else str(cq["from"]["id"])
        match = _REPLY_CB.match(cq.get("data") or "")
        await self.tg.answer_callback(cq["id"])
        if self.flood.check(chat_id) != "ok":
            return
        if not match:
            return
        request_id = int(match.group(1))
        self.awaiting[chat_id] = request_id
        await self.tg.send_message(chat_id, texts.REPLY_PROMPT.format(id=request_id))

    async def _on_message(self, msg: dict) -> None:
        chat = msg.get("chat") or {}
        chat_id = str(chat.get("id"))
        verdict = self.flood.check(chat_id)
        if verdict == "warn":
            await self.tg.send_message(chat_id, texts.TOO_MANY_MESSAGES)
        if verdict != "ok":
            return
        if chat.get("type", "private") != "private":
            await self.tg.send_message(chat_id, texts.ONLY_PRIVATE)
            return
        text = (msg.get("text") or "").strip()
        if not text:
            await self.tg.send_message(chat_id, texts.ONLY_TEXT)
            return

        if text.startswith("/"):
            await self._on_command(chat_id, text.split()[0].split("@")[0].lower())
            return

        replied_to = (msg.get("reply_to_message") or {}).get("message_id")
        request_id = self.clarification_messages.get((chat_id, replied_to)) if replied_to else None
        request_id = request_id or self.awaiting.get(chat_id)
        if request_id is not None:
            await self._on_clarification_answer(chat_id, request_id, text)
            return

        await self._on_new_request(chat_id, text)

    async def _on_command(self, chat_id: str, command: str) -> None:
        if command in ("/start", "/help"):
            await self.tg.send_message(chat_id, texts.START)
        elif command == "/status":
            try:
                items = await self.backend.my_requests(chat_id)
            except BackendError:
                await self.tg.send_message(chat_id, texts.SERVICE_DOWN)
                return
            await self.tg.send_message(chat_id, texts.my_requests(items) if items else texts.NO_REQUESTS)
        elif command == "/cancel":
            had = self.awaiting.pop(chat_id, None) is not None
            await self.tg.send_message(chat_id, texts.REPLY_CANCELLED if had else texts.NOTHING_TO_CANCEL)
        else:
            await self.tg.send_message(chat_id, texts.HELP)

    async def _on_new_request(self, chat_id: str, text: str) -> None:
        if len(text) < MIN_TEXT_CHARS or len(text.split()) < 2:
            await self.tg.send_message(chat_id, texts.TOO_SHORT)
            return
        try:
            created = await self.backend.create_request(text, chat_id)
        except BackendError as exc:
            if exc.code == "RATE_LIMITED":
                await self.tg.send_message(chat_id, texts.RATE_LIMITED)
                return
            log.warning("Не удалось создать обращение из Telegram", exc_info=True)
            await self.tg.send_message(chat_id, texts.SERVICE_DOWN)
            return
        request_id = created["id"]
        status = created["status"]
        try:
            status = (await self.backend.analyze(request_id))["status"]
        except BackendError as exc:
            # Обращение сохранено; сотрудник повторит анализ из интерфейса.
            log.warning("Анализ обращения #%s не выполнен: %s", request_id, exc.code or exc)
            status = "failed"
        await self.tg.send_message(chat_id, texts.accepted(request_id, status))

    async def _on_clarification_answer(self, chat_id: str, request_id: int, text: str) -> None:
        try:
            await self.backend.citizen_reply(request_id, chat_id, text)
        except BackendError as exc:
            self.awaiting.pop(chat_id, None)
            if exc.code == "CLARIFICATION_NOT_REQUESTED" or exc.status == 404:
                await self.tg.send_message(chat_id, texts.REPLY_NOT_EXPECTED.format(id=request_id))
            else:
                await self.tg.send_message(chat_id, texts.SERVICE_DOWN)
            return
        self.awaiting.pop(chat_id, None)
        try:
            await self.backend.analyze(request_id)
        except BackendError as exc:
            log.warning("Повторный анализ #%s не выполнен: %s", request_id, exc.code or exc)
        await self.tg.send_message(chat_id, texts.reply_accepted(request_id))

    # ── исходящие уведомления (outbox) ──────────────────────
    async def deliver_notifications(self) -> int:
        """Отправить ожидающие сообщения. Возвращает число доставленных."""
        try:
            pending = await self.backend.pending_notifications()
        except BackendError as exc:
            log.warning("Outbox недоступен: %s", exc)
            return 0
        delivered = 0
        for item in pending:
            request_id = item["request_id"]
            markup = reply_keyboard(request_id) if item["kind"] == "clarification" else None
            try:
                sent = await self.tg.send_message(item["recipient"], item["text"], reply_markup=markup)
            except Exception as exc:  # noqa: BLE001
                log.warning("Не доставлено уведомление #%s: %s", item["id"], exc)
                try:
                    await self.backend.mark_failed(item["id"], str(exc) or type(exc).__name__)
                except BackendError:
                    pass
                continue
            if item["kind"] == "clarification" and sent and "message_id" in sent:
                self.clarification_messages[(str(item["recipient"]), sent["message_id"])] = request_id
            try:
                await self.backend.mark_sent(item["id"])
            except BackendError:
                log.warning("Не удалось отметить доставку #%s", item["id"])
            delivered += 1
        return delivered

    # ── циклы ────────────────────────────────────────────────
    async def poll_updates(self, client) -> None:
        offset: int | None = None
        while True:
            try:
                updates = await client.get_updates(offset)
            except Exception as exc:  # noqa: BLE001
                log.warning("getUpdates: %s", exc)
                await asyncio.sleep(5)
                continue
            for update in updates:
                offset = update["update_id"] + 1
                await self.handle_update(update)

    async def notify_forever(self, interval_s: float) -> None:
        while True:
            await self.deliver_notifications()
            await asyncio.sleep(interval_s)
