"""Outbox сообщений гражданам: бот забирает ожидающие сообщения и отмечает результат доставки."""

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query
from sqlalchemy.orm import Session

from app.api.schemas import ErrorOut, NotificationFailIn, NotificationOut
from app.core.enums import Channel
from app.db.session import get_db
from app.services import notifications as svc

router = APIRouter(prefix="/notifications", tags=["notifications"])

DB = Annotated[Session, Depends(get_db)]
NotificationId = Annotated[int, Path(gt=0)]
ERRORS = {404: {"model": ErrorOut}, 409: {"model": ErrorOut}}


@router.get("/pending", response_model=list[NotificationOut])
def pending(
    db: DB,
    channel: Channel = Channel.TELEGRAM,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> list[NotificationOut]:
    """Сообщения, ожидающие доставки, в порядке создания."""
    return [NotificationOut.model_validate(n) for n in svc.list_pending(db, channel, limit)]


@router.post("/{notification_id}/sent", response_model=NotificationOut, responses=ERRORS)
def sent(notification_id: NotificationId, db: DB) -> NotificationOut:
    """Отметить доставленным (повтор идемпотентен)."""
    return NotificationOut.model_validate(svc.mark_sent(db, notification_id))


@router.post("/{notification_id}/failed", response_model=NotificationOut, responses=ERRORS)
def failed(notification_id: NotificationId, body: NotificationFailIn, db: DB) -> NotificationOut:
    """Неудачная попытка доставки; после 5 попыток сообщение помечается failed."""
    return NotificationOut.model_validate(svc.mark_failed(db, notification_id, body.error))
