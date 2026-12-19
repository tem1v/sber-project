"""Демо-справочники, синтетические обращения и вспомогательные правила.

Все данные вымышлены (ТЗ: не использовать реальные персональные данные).
Справочник ведомств и регламент сроков — заглушки для интерфейса; в MVP их
заменяет backend Участника 2.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Iterable

from app.ai.schemas import Topic

# ── Справочник ведомств (демо) ──────────────────────────────
DEPARTMENTS: list[dict] = [
    {
        "id": "dhoz",
        "name": "Управление дорожного хозяйства и транспорта",
        "responsibility": "Дороги, тротуары, разметка, светофоры, остановки, общественный транспорт",
        "territory": "г. Северск",
        "contact": "dhoz@demo.local · доб. 101",
        "topics": ("дорожное хозяйство", "транспорт"),
    },
    {
        "id": "zhkh",
        "name": "Департамент жилищно-коммунального хозяйства",
        "responsibility": "Отопление, вода, канализация, лифты, крыши, содержание многоквартирных домов",
        "territory": "г. Северск",
        "contact": "zhkh@demo.local · доб. 102",
        "topics": ("жилищно-коммунальное хозяйство",),
    },
    {
        "id": "blago",
        "name": "Управление благоустройства",
        "responsibility": "Уборка территории, снег и наледь, озеленение, детские площадки, уличное освещение",
        "territory": "г. Северск",
        "contact": "blago@demo.local · доб. 103",
        "topics": ("благоустройство",),
    },
    {
        "id": "zdrav",
        "name": "Управление здравоохранения",
        "responsibility": "Поликлиники, больницы, скорая помощь, лекарственное обеспечение",
        "territory": "г. Северск",
        "contact": "zdrav@demo.local · доб. 104",
        "topics": ("здравоохранение",),
    },
    {
        "id": "obraz",
        "name": "Управление образования",
        "responsibility": "Школы, детские сады, педагогические вопросы",
        "territory": "г. Северск",
        "contact": "obraz@demo.local · доб. 105",
        "topics": ("образование",),
    },
    {
        "id": "soz",
        "name": "Управление социальной защиты населения",
        "responsibility": "Пособия, льготы, выплаты, поддержка отдельных категорий граждан",
        "territory": "г. Северск",
        "contact": "soz@demo.local · доб. 106",
        "topics": ("социальная поддержка",),
    },
    {
        "id": "stroi",
        "name": "Управление строительства и архитектуры",
        "responsibility": "Строительство, реконструкция, землепользование, разрешения",
        "territory": "г. Северск",
        "contact": "stroi@demo.local · доб. 107",
        "topics": ("строительство",),
    },
    {
        "id": "ekolog",
        "name": "Управление экологии и природопользования",
        "responsibility": "Качество воздуха, выбросы, зелёные насаждения, полигоны",
        "territory": "г. Северск",
        "contact": "ekolog@demo.local · доб. 108",
        "topics": ("экология",),
    },
    {
        "id": "torg",
        "name": "Управление потребительского рынка",
        "responsibility": "Незаконная торговля, реклама, вывески, алкоголь и табак",
        "territory": "г. Северск",
        "contact": "torg@demo.local · доб. 109",
        "topics": ("торговля и реклама",),
    },
    {
        "id": "obr",
        "name": "Отдел по работе с обращениями граждан",
        "responsibility": "Приём, перенаправление и общий контроль обращений",
        "territory": "г. Северск",
        "contact": "obr@demo.local · доб. 100",
        "topics": (),
    },
]

DEPARTMENT_BY_ID: dict[str, dict] = {item["id"]: item for item in DEPARTMENTS}
FALLBACK_DEPARTMENT = DEPARTMENT_BY_ID["obr"]


def department_options() -> list[tuple[str, str]]:
    """(id, подпись) для selectbox, без ведомства-заглушки."""
    return [(item["id"], item["name"]) for item in DEPARTMENTS if item["id"] != FALLBACK_DEPARTMENT["id"]]


def department_name(department_id: str | None) -> str | None:
    if not department_id:
        return None
    item = DEPARTMENT_BY_ID.get(department_id)
    return item["name"] if item else None


def suggest_department(
    topics: Iterable[Topic],
) -> tuple[dict | None, str, list[dict], bool]:
    """Подобрать ведомство по темам. Возвращает (ведомство, объяснение, альтернативы, проверено)."""
    topics = list(topics)
    alternatives: list[dict] = []
    best: dict | None = None
    best_topic: Topic | None = None

    for topic in topics:
        for department in DEPARTMENTS:
            if topic.name.casefold() in {name.casefold() for name in department["topics"]}:
                if best is None:
                    best, best_topic = department, topic
                elif department["id"] not in {item["id"] for item in alternatives}:
                    alternatives.append(department)

    if best and best_topic:
        reason = (
            f"Тема «{best_topic.name}» входит в зону ответственности: "
            f"{best['responsibility'].lower()}."
        )
        if len(topics) > 1:
            reason += " Учтена главная тема обращения; остальные проверьте вручную."
        return best, reason, alternatives[:2], True

    return (
        FALLBACK_DEPARTMENT,
        "Тема не сопоставлена со справочником зон ответственности — выберите ведомство вручную.",
        [],
        False,
    )


# ── Демо-регламент сроков ──────────────────────────────────
def add_business_days(moment: datetime, days: int) -> datetime:
    current = moment
    added = 0
    while added < days:
        current += timedelta(days=1)
        if current.weekday() < 5:
            added += 1
    return current


def calculate_deadline(received_at: datetime, urgency_level: str) -> tuple[datetime, str]:
    if urgency_level in {"high", "critical"}:
        return (
            add_business_days(received_at, 1),
            "Демо-регламент: срочное обращение — 1 рабочий день.",
        )
    return (
        received_at + timedelta(days=30),
        "Демо-регламент: стандартный срок — 30 календарных дней (по мотивам 59-ФЗ).",
    )


# ── Похожие обращения ──────────────────────────────────────
_STOPWORDS = frozenset(
    {
        "что", "это", "как", "для", "прошу", "меня", "нам", "наш", "вас", "уже", "если",
        "или", "при", "без", "так", "все", "всё", "очень", "нужно", "можно", "пожалуйста",
        "который", "которая", "есть", "был", "была", "были", "будет", "мне", "моей",
        "моем", "дома", "доме", "также", "чтобы", "этот", "эта", "они", "она", "оно",
        "сделайте", "просьба", "проблема", "обращение", "житель",
    }
)
_WORD_RE = re.compile(r"[а-яёa-z0-9]{3,}")


def tokenize(text: str) -> set[str]:
    return {word for word in _WORD_RE.findall(text.casefold()) if word not in _STOPWORDS}


def text_similarity(text_a: str, text_b: str, address_a: str | None = None, address_b: str | None = None) -> float:
    tokens_a, tokens_b = tokenize(text_a), tokenize(text_b)
    if not tokens_a or not tokens_b:
        score = 0.0
    else:
        score = len(tokens_a & tokens_b) / len(tokens_a | tokens_b)
    if address_a and address_b and address_a.casefold() == address_b.casefold():
        score = min(1.0, score + 0.3)
    return round(score, 3)


def find_similar(
    text: str,
    address: str | None,
    others: Iterable[tuple[str, str, str | None]],
    *,
    threshold: float = 0.25,
    limit: int = 3,
) -> list[tuple[str, float]]:
    scored = []
    for other_id, other_text, other_address in others:
        score = text_similarity(text, other_text, address, other_address)
        if score >= threshold:
            scored.append((other_id, score))
    scored.sort(key=lambda item: item[1], reverse=True)
    return scored[:limit]


# ── Синтетические обращения ────────────────────────────────
DEMO_REQUESTS: list[dict] = [
    {
        "channel": "сайт",
        "days_ago": 0,
        "text": (
            "В подъезде дома 5 по ул. Мира сильно пахнет газом, слышно шипение из подвала. "
            "Прошу срочно проверить, боюсь взрыва. Жильцы на улице."
        ),
    },
    {
        "channel": "электронная почта",
        "days_ago": 1,
        "text": (
            "На проезжей части ул. Ленина, д. 12 образовалась глубокая яма. "
            "Машины пробивают колёса, объезжают по встречной полосе. Прошу отремонтировать."
        ),
    },
    {
        "channel": "соцсети",
        "days_ago": 1,
        "text": "Не работает лифт. Сделайте что-нибудь, уже неделю не можем выйти из дома.",
    },
    {
        "channel": "сайт",
        "days_ago": 2,
        "text": (
            "На ул. Садовой, д. 8 во дворе не убирают снег и не горит фонарь. "
            "Образуется наледь, ходить опасно, особенно детям и пожилым."
        ),
    },
    {
        "channel": "электронная почта",
        "days_ago": 3,
        "text": (
            "В детском саду № 7 по ул. Мира, д. 3 протекает крыша в спальне младшей группы. "
            "Прошу обследовать кровлю и провести ремонт."
        ),
    },
    {
        "channel": "соцсети",
        "days_ago": 3,
        "text": "Вы все воруете! Верните деньги и наведите порядок!",
    },
    {
        "channel": "сайт",
        "days_ago": 4,
        "text": (
            "У остановки «Центральная» на пр-те Победы не работает освещение. "
            "Вечером не видно ни пешеходов, ни транспорта."
        ),
    },
    {
        "channel": "электронная почта",
        "days_ago": 4,
        "text": (
            "Прошу отремонтировать тротуар на ул. Заречной, д. 21. "
            "Плитка провалилась, несколько человек уже споткнулись."
        ),
    },
    {
        "channel": "сайт",
        "days_ago": 5,
        "text": (
            "ул. Ленина, д. 12. Снова яма на дороге, прямо у дома. "
            "Вчера пробил колесо, ремонт обошёлся в круглую сумму."
        ),
    },
    {
        "channel": "электронная почта",
        "days_ago": 5,
        "text": (
            "Не приходит пособие на ребёнка за последние два месяца. "
            "Обращалась в соцзащиту, ответа нет. Прошу разобраться."
        ),
    },
    {
        "channel": "соцсети",
        "days_ago": 6,
        "text": (
            "С крыши дома 14 по ул. Садовой свисают огромные сосульки. "
            "Одна чуть не упала на ребёнка. Срочно нужна уборка."
        ),
    },
    {
        "channel": "сайт",
        "days_ago": 6,
        "text": (
            "Спасибо за ремонт детской площадки в мкр. Северный. "
            "Дети гуляют, всё сделано аккуратно."
        ),
    },
]
