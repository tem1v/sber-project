"""Демонстрационная таксономия тем. Справочник ведомств и правила — в БД (seed)."""

from datetime import UTC, datetime

# Для этих тем без адреса/ориентира маршрутизация не может быть уверенной.
ADDRESS_REQUIRED_TOPICS = frozenset({"ЖКХ", "Дороги", "Благоустройство", "Транспорт", "Аварийная ситуация"})

EMERGENCY_TOPIC = "Аварийная ситуация"

# Темы LLM-модуля (app/ai/heuristics.py, промпт) -> темы справочника маршрутизации (routing_rules).
TOPIC_ALIASES: dict[str, str] = {
    "жкх": "ЖКХ",
    "жилищно-коммунальное хозяйство": "ЖКХ",
    "дороги": "Дороги",
    "дорожное хозяйство": "Дороги",
    "благоустройство": "Благоустройство",
    "транспорт": "Транспорт",
    "социальная защита": "Социальная защита",
    "социальная поддержка": "Социальная защита",
    "образование": "Образование",
    "здравоохранение": "Здравоохранение",
    "экология": "Экология",
    "строительство": "Строительство",
    "торговля и реклама": "Торговля и реклама",
    "безопасность": "Безопасность",
    "аварийная ситуация": "Аварийная ситуация",
}


def canonical_topic(name: str | None) -> str | None:
    """Привести название темы к справочнику; неизвестные темы возвращаются как есть."""
    if name is None:
        return None
    key = " ".join(name.split()).casefold()
    return TOPIC_ALIASES.get(key, name.strip())


DEFAULT_DEADLINE_DAYS = 30
URGENT_DEADLINE_DAYS = 1


def utcnow() -> datetime:
    return datetime.now(UTC)


def ensure_aware(dt: datetime) -> datetime:
    """SQLite возвращает naive datetime — считаем его UTC."""
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
