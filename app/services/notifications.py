"""Сообщения гражданину (outbox) и ответы гражданина на уточнения.

Сообщение ставится в очередь только действием сотрудника: подтверждение уточнения,
подтверждение регистрации, отметка «выполнено», отклонение. Агент и анализ ничего
гражданину не отправляют. Доставляет сообщения бот (`app.bot`), забирая их через API.
"""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.enums import Channel, MessageDirection, NotificationKind, NotificationStatus, RequestStatus
from app.core.errors import ConflictError, NotFoundError
from app.core.taxonomy import ensure_aware, utcnow
from app.db.models import CitizenReply, Notification, Request, RequestMessage

MAX_ATTEMPTS = 5
# Каналы, по которым есть обратная связь с гражданином.
NOTIFIABLE_CHANNELS = frozenset({Channel.TELEGRAM})


def _number(req: Request) -> str:
    return req.registration_number or f"№{req.id}"


def _fmt_date(dt: datetime | None) -> str | None:
    return f"{ensure_aware(dt):%d.%m.%Y}" if dt else None


def has_citizen_channel(req: Request) -> bool:
    return bool(req.citizen_chat_id) and req.source_channel in NOTIFIABLE_CHANNELS


def enqueue(
    db: Session, req: Request, kind: NotificationKind, text: str, payload: dict | None = None
) -> Notification | None:
    """Поставить сообщение в очередь, если у обращения есть канал обратной связи."""
    if not has_citizen_channel(req):
        return None
    item = Notification(
        request_id=req.id,
        channel=req.source_channel,
        recipient=req.citizen_chat_id,
        kind=kind.value,
        text=text,
        payload_json={"request_id": req.id} | (payload or {}),
        status=NotificationStatus.PENDING.value,
        created_at=utcnow(),  # явно, с микросекундами — для порядка в чате (SQLite хранит секунды)
    )
    db.add(item)
    return item


def on_clarification(db: Session, req: Request, questions: list[str]) -> None:
    lines = "\n".join(f"• {q}" for q in questions)
    enqueue(
        db, req, NotificationKind.CLARIFICATION,
        f"По вашему обращению №{req.id} нужно уточнение:\n{lines}\n\n"
        "Нажмите «Ответить» и напишите ответ одним сообщением.",
        {"questions": questions},
    )


def on_registered(db: Session, req: Request) -> None:
    due = _fmt_date(req.deadlines[-1].due_at) if req.deadlines else None
    dept = req.department.name if req.department else None
    parts = [f"Ваше обращение №{req.id} зарегистрировано под номером {req.registration_number}."]
    if dept:
        parts.append(f"Ответственное ведомство: {dept}.")
    if due:
        parts.append(f"Контрольный срок: {due}.")
    enqueue(db, req, NotificationKind.REGISTERED, " ".join(parts))


def on_resolved(db: Session, req: Request) -> None:
    text = f"Работы по обращению {_number(req)} выполнены. Спасибо, что сообщили о проблеме!"
    if req.resolution_comment:
        text += f"\nКомментарий: {req.resolution_comment}"
    enqueue(db, req, NotificationKind.RESOLVED, text)


def on_rejected(db: Session, req: Request) -> None:
    enqueue(
        db, req, NotificationKind.REJECTED,
        f"Обращение №{req.id} рассмотрено, но не может быть принято в работу. "
        "Если проблема актуальна, опишите её подробнее в новом сообщении: что случилось и где (адрес или ориентир).",
    )


# --- outbox для бота ---------------------------------------------------------


def list_pending(db: Session, channel: Channel, limit: int) -> list[Notification]:
    return list(
        db.scalars(
            select(Notification)
            .where(Notification.status == NotificationStatus.PENDING.value, Notification.channel == channel.value)
            .order_by(Notification.id)
            .limit(limit)
        )
    )


def _get(db: Session, notification_id: int) -> Notification:
    item = db.get(Notification, notification_id)
    if item is None:
        raise NotFoundError(f"Уведомление #{notification_id} не найдено")
    return item


def mark_sent(db: Session, notification_id: int) -> Notification:
    item = _get(db, notification_id)
    if item.status != NotificationStatus.SENT:  # повтор идемпотентен
        item.status = NotificationStatus.SENT.value
        item.attempts += 1
        item.sent_at = utcnow()
        item.last_error = None
        db.commit()
    return item


def mark_failed(db: Session, notification_id: int, error: str) -> Notification:
    item = _get(db, notification_id)
    if item.status == NotificationStatus.SENT:
        raise ConflictError("Уведомление уже доставлено", details={"status": item.status})
    item.attempts += 1
    item.last_error = error[:1000]
    if item.attempts >= MAX_ATTEMPTS:
        item.status = NotificationStatus.FAILED.value
    db.commit()
    return item


# --- ответ гражданина ---------------------------------------------------------


def add_citizen_reply(db: Session, req: Request, chat_id: str, text: str) -> CitizenReply:
    # Чужой chat_id не должен узнавать о существовании обращения — отвечаем как «не найдено».
    if not req.citizen_chat_id or req.citizen_chat_id != chat_id:
        raise NotFoundError(f"Обращение #{req.id} не найдено", details={"request_id": req.id})
    if req.status != RequestStatus.NEEDS_CLARIFICATION:
        raise ConflictError(
            "Ответ принимается только для обращения, по которому запрошено уточнение",
            code="CLARIFICATION_NOT_REQUESTED",
            details={"status": req.status},
        )
    reply = CitizenReply(request_id=req.id, text=text, created_at=utcnow())
    db.add(reply)
    db.commit()
    db.refresh(reply)
    return reply


def analysis_text(req: Request) -> str:
    """Текст для агента: исходное обращение + ответы на уточнения + сообщения гражданина в чате."""
    extra = [f"Уточнение гражданина: {r.text}" for r in req.citizen_replies]
    extra += [
        f"Сообщение гражданина в чате: {m.text}"
        for m in req.messages
        if m.direction == MessageDirection.FROM_CITIZEN
    ]
    if not extra:
        return req.raw_text
    return f"{req.raw_text}\n\n" + "\n".join(extra)


# --- чат сотрудника с гражданином -------------------------------------------------

# Конечные статусы: обращение закрыто, переписка по нему больше не ведётся.
CLOSED_STATUSES = frozenset({RequestStatus.RESOLVED, RequestStatus.REJECTED})


def is_closed(req: Request) -> bool:
    return req.status in CLOSED_STATUSES


def _ensure_open(req: Request) -> None:
    if is_closed(req):
        raise ConflictError(
            f"Обращение №{req.id} закрыто: чат по нему завершён",
            code="REQUEST_CLOSED",
            details={"status": req.status},
        )


def send_employee_message(db: Session, req: Request, author: str, text: str) -> RequestMessage:
    """Сообщение сотрудника: сохраняется в чате и ставится в outbox (бот доставит в Telegram)."""
    if not has_citizen_channel(req):
        raise ConflictError(
            "У обращения нет канала связи с гражданином (чат доступен для обращений из Telegram)",
            code="NO_CITIZEN_CHANNEL",
            details={"channel": req.source_channel},
        )
    _ensure_open(req)
    notification = enqueue(
        db, req, NotificationKind.MESSAGE,
        f"💬 Сотрудник администрации по обращению №{req.id}:\n{text}",
        {"author": author},
    )
    db.flush()
    message = RequestMessage(
        request_id=req.id,
        direction=MessageDirection.TO_CITIZEN.value,
        author=author,
        text=text,
        notification_id=notification.id if notification else None,
        created_at=utcnow(),
    )
    db.add(message)
    db.commit()
    db.refresh(message)
    return message


def add_citizen_message(db: Session, req: Request, chat_id: str, text: str) -> RequestMessage:
    if not req.citizen_chat_id or req.citizen_chat_id != chat_id:
        raise NotFoundError(f"Обращение #{req.id} не найдено", details={"request_id": req.id})
    _ensure_open(req)
    message = RequestMessage(
        request_id=req.id, direction=MessageDirection.FROM_CITIZEN.value, author="citizen", text=text,
        created_at=utcnow(),
    )
    db.add(message)
    db.commit()
    db.refresh(message)
    return message


_KIND_FOR_TIMELINE = {
    NotificationKind.CLARIFICATION: "clarification",
    NotificationKind.REGISTERED: "status",
    NotificationKind.RESOLVED: "status",
    NotificationKind.REJECTED: "status",
}


def timeline(req: Request) -> list[dict]:
    """Вся переписка с гражданином по обращению в хронологическом порядке."""
    items: list[dict] = []
    for m in req.messages:
        n = m.notification
        items.append({
            "id": f"m{m.id}",
            "direction": m.direction,
            "kind": "chat",
            "author": m.author,
            "text": m.text,
            "created_at": m.created_at,
            "delivery": n.status if n else None,
        })
    for n in req.notifications:
        if n.kind == NotificationKind.MESSAGE:
            continue  # уже показано как сообщение чата
        items.append({
            "id": f"n{n.id}",
            "direction": MessageDirection.TO_CITIZEN.value,
            "kind": _KIND_FOR_TIMELINE.get(NotificationKind(n.kind), "status"),
            "author": "system",
            "text": n.text,
            "created_at": n.created_at,
            "delivery": n.status,
        })
    for r in req.citizen_replies:
        items.append({
            "id": f"r{r.id}",
            "direction": MessageDirection.FROM_CITIZEN.value,
            "kind": "clarification_answer",
            "author": "citizen",
            "text": r.text,
            "created_at": r.created_at,
            "delivery": None,
        })
    items.sort(key=lambda i: (ensure_aware(i["created_at"]), i["id"]))
    return items
