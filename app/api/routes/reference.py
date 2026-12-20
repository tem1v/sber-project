from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.api.schemas import AnalyticsOut, DepartmentOut
from app.core.errors import ServiceUnavailableError
from app.db.models import Department
from app.db.session import get_db
from app.services import agent_metrics, analytics

DB = Annotated[Session, Depends(get_db)]

router = APIRouter()
health_router = APIRouter(tags=["health"])


@router.get("/departments", response_model=list[DepartmentOut], tags=["departments"])
def departments(db: DB, include_inactive: bool = False) -> list[DepartmentOut]:
    stmt = select(Department).order_by(Department.name)
    if not include_inactive:
        stmt = stmt.where(Department.active.is_(True))
    return [DepartmentOut.model_validate(d) for d in db.scalars(stmt)]


@router.get("/analytics/summary", response_model=AnalyticsOut, tags=["analytics"])
def analytics_summary(db: DB, date_from: datetime | None = None, date_to: datetime | None = None) -> AnalyticsOut:
    return analytics.summary(db, date_from, date_to)


@router.get("/analytics/agent", tags=["analytics"])
def agent_analytics(
    db: DB,
    days: Annotated[int, Query(ge=1, le=365)] = 30,
    agent_mode: Annotated[str | None, Query(description="llm / rule_based; по умолчанию — все")] = None,
    price_input: Annotated[float, Query(ge=0, description="Цена 1M входных токенов")] = 0,
    price_output: Annotated[float, Query(ge=0, description="Цена 1M выходных токенов")] = 0,
    price_cached: Annotated[float | None, Query(ge=0, description="Цена 1M кэшированных токенов")] = None,
) -> dict[str, Any]:
    """Живые метрики агента: Task success, Tool calling, Latency p50/p95, токены, стоимость, точность аргументов."""
    prices = {"input": price_input, "output": price_output, "cached": price_cached}
    return agent_metrics.compute_agent_metrics(
        db, days=days, agent_mode=agent_mode, prices={k: v for k, v in prices.items() if v}
    )


@health_router.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@health_router.get("/health/ready")
def ready(db: DB) -> dict[str, str]:
    try:
        db.execute(text("SELECT 1"))
    except Exception as exc:
        raise ServiceUnavailableError("База данных недоступна", code="DB_UNAVAILABLE") from exc
    return {"status": "ready"}
