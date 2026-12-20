"""Сообщения гражданину (outbox) и ответы гражданина на уточнения.

Сообщение ставится в очередь только действием сотрудника: подтверждение уточнения,
подтверждение регистрации, отметка «выполнено», отклонение. Агент и анализ ничего
гражданину не отправляют. Доставляет сообщения бот (`app.bot`), забирая их через API.
"""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.enums import Channel, NotificationKind, NotificationStatus, RequestStatus
from app.core.errors import ConflictError, NotFoundError
from app.core.taxonomy import ensure_aware, utcnow
from app.db.models import CitizenReply, Notification, Request

MAX_ATTEMPTS = 5
# Каналы, по которым есть обратная связь с гражданином.
NOTIFIABLE_CHANNELS = frozenset({Channel.TELEGRAM})


def _number(req: Request) -> str:
    return req.registration_number or f"№{req.id}"


def _fmt_date(dt: datetime | None) -> str | None:
    return f"{ensure_aware(dt):%d.%m.%Y}" if dt else None


def enqueue(db: Session, req: Request, kind: NotificationKind, text: str, payload: dict | None = None) -> None:
    """Поставить сообщение в очередь, если у обращения есть канал обратной связи."""
    if not req.citizen_chat_id or req.source_channel not in NOTIFIABLE_CHANNELS:
        return
    db.add(
        Notification(
            request_id=req.id,
            channel=req.source_channel,
            recipient=req.citizen_chat_id,
            kind=kind.value,
            text=text,
            payload_json={"request_id": req.id} | (payload or {}),
            status=NotificationStatus.PENDING.value,
        )
    )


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
    reply = CitizenReply(request_id=req.id, text=text)
    db.add(reply)
    db.commit()
    db.refresh(reply)
    return reply


def analysis_text(req: Request) -> str:
    """Текст для агента: исходное обращение + ответы гражданина на уточнения."""
    if not req.citizen_replies:
        return req.raw_text
    extra = "\n".join(f"Уточнение гражданина: {r.text}" for r in req.citizen_replies)
    return f"{req.raw_text}\n\n{extra}"
