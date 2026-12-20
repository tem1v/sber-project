"""Детерминированный эвристический анализатор.

Зачем нужен:
    * демонстрация интерфейса и сквозного сценария без API-ключа и сети;
    * эталон для тестов парсинга/валидации (LLM-путь проверяется отдельно);
    * аварийный режим, когда LLM недоступна (помечается `meta.degraded`).

Важно: это НЕ замена LLM. Здесь нет семантики — только регулярные выражения
и ключевые слова, поэтому результат заведомо грубее и всегда требует проверки.
"""

from __future__ import annotations

import math
import re

from app.ai.schemas import AnalysisResult

MIN_TEXT_LENGTH = 25

_ADDRESS_PATTERNS: tuple[str, ...] = (
    r"(?:г\.|город)\s*[А-ЯЁ][а-яё\-]+",
    r"(?i:ул\.|улиц[аеуы]|пр-т|проспект[аеу]?|пер\.|переул(?:ок|ке|ка)|б-р|бульвар[аеу]?|ш\.|шоссе|наб\.|набережн(?:ая|ой)|пл\.|площад[ьи]|мкр\.|микрорайон[аеу]?|проезд[аеу]?)"
    r"\s*[А-ЯЁ0-9][А-ЯЁа-яё0-9\-]*(?:\s+[А-ЯЁ0-9][А-ЯЁа-яё0-9\-]*){0,2}",
    r"(?i:д\.|дом[аеу]?)\s*№?\s*\d+[А-Яа-я0-9/\-]*",
    r"(?:кв\.|квартира)\s*№?\s*\d+",
    r"(?:район|р-н)\s+[А-ЯЁ][а-яё\-]+",
    r"(?:СНТ|ТСЖ|ЖК)\s*[«\"]?[А-ЯЁ][^,.;\n]{1,30}",
)

_STREET_RE = re.compile(
    r"(ул\.|улиц[аеуы]|пр-т|проспект|пер\.|переул|б-р|бульвар|ш\.|шоссе|наб\.|набережн|"
    r"пл\.|площад|мкр\.?|микрорайон|проезд)",
    re.IGNORECASE,
)
_HOUSE_RE = re.compile(r"(д\.|дом[аеу]?)\s*№?\s*\d", re.IGNORECASE)

# (название темы, подтема, ключевые основы)
TOPIC_RULES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "дорожное хозяйство",
        "состояние дорог и тротуаров",
        ("дорог", "яма", "асфальт", "тротуар", "разметк", "светофор", "обочин", "дорожн", "бордюр"),
    ),
    (
        "жилищно-коммунальное хозяйство",
        "коммунальные сети и содержание дома",
        (
            "жкх",
            "отоплен",
            "горячей воды",
            "горячую воду",
            "холодной воды",
            "холодную воду",
            "канализац",
            "протечк",
            "крыш",
            "подвал",
            "лифт",
            "электричеств",
            "электропровод",
            "провод",
            "газ",
            "трубы",
            "стояк",
            "управляющ",
        ),
    ),
    (
        "благоустройство",
        "содержание территории",
        (
            "благоустройств",
            "газон",
            "площадк",
            "скамейк",
            "мусор",
            "свалк",
            "уборк",
            "снег",
            "налед",
            "сосульк",
            "освещ",
            "фонар",
            "светильник",
        ),
    ),
    (
        "транспорт",
        "работа общественного транспорта",
        ("автобус", "маршрут", "остановк", "троллейбус", "трамва", "перевозчик", "расписани"),
    ),
    (
        "здравоохранение",
        "доступность медицинской помощи",
        ("поликлиник", "больниц", "врач", "скорой", "скорая", "лекарств", "медпомощ", "талон"),
    ),
    (
        "образование",
        "работа школ и детских садов",
        (
            "школ",
            "детский сад",
            "детском саду",
            "детского сада",
            "детсаду",
            "детсад",
            "учител",
            "класс",
            "пед",
        ),
    ),
    (
        "социальная поддержка",
        "выплаты и льготы",
        ("пособи", "льгот", "выплат", "соцзащит", "инвалид", "малоимущ", "субсиди"),
    ),
    (
        "экология",
        "качество окружающей среды",
        ("воздух", "выброс", "шум", "дерев", "сруб", "полигон", "загрязн", "родник"),
    ),
    (
        "строительство",
        "застройка и землепользование",
        ("стройк", "застройк", "разрешен", "реконструкц", "котлован", "забор", "земельн"),
    ),
    (
        "торговля и реклама",
        "незаконная торговля и вывески",
        ("магазин", "ларёк", "ларек", "реклам", "вывеск", "алкогол", "табак"),
    ),
    (
        "безопасность",
        "угрозы безопасности и правопорядок",
        ("собак", "наркотик", "драка", "хулиган", "нападени", "шум ночью", "поджог", "пожар", "возгоран", "горит"),
    ),
)

# Порядок важен: critical проверяется первым.
CRITICAL_SIGNALS: tuple[str, ...] = (
    "пожар",
    "горит",
    "задымлен",
    "взрыв",
    "обрушен",
    "замыкани",
    "утечка газа",
    "утечку газа",
    "запах газа",
    "пахнет газ",
    "газом пахнет",
    "запах газ",
    "угроза жизни",
    "оголенн",
    "поражение током",
    "ребенок один",
    "ребёнок один",
    "нападени",
    "поджог",
)
HIGH_SIGNALS: tuple[str, ...] = (
    "авари",
    "прорыв",
    "затопил",
    "затоплен",
    "нет отоплен",
    "нет горячей воды",
    "нет холодной воды",
    "отключ",
    "налед",
    "сосульк",
    "травм",
    "опасн",
    "провал",
    "открыт люк",
    "не работает лифт",
    "свалк",
)
LOW_SIGNALS: tuple[str, ...] = ("благодар", "предлага", "инициатив", "прошу рассмотреть возможность")

_SENTENCE_RE = re.compile(r"(?<=[.!?…])\s+|\n+")
_ABBREVIATIONS: tuple[str, ...] = (
    "ул.",
    "д.",
    "кв.",
    "г.",
    "мкр.",
    "пер.",
    "наб.",
    "пл.",
    "стр.",
    "им.",
    "т.е.",
    "т.к.",
)
_ABBR_SENTINEL = "\u00a7"


def split_sentences(text: str) -> list[str]:
    protected = text
    for abbreviation in _ABBREVIATIONS:
        protected = protected.replace(abbreviation, abbreviation.replace(".", _ABBR_SENTINEL))
    parts = [
        part.replace(_ABBR_SENTINEL, ".").strip(" \t\r\n-—•")
        for part in _SENTENCE_RE.split(protected)
    ]
    return [part for part in parts if part]


def _find_address(text: str) -> tuple[str | None, float]:
    lowered = text.casefold()
    matches: list[str] = []
    for pattern in _ADDRESS_PATTERNS:
        for match in re.finditer(pattern, text):
            fragment = " ".join(match.group(0).split()).strip(" ,.;")
            if fragment and fragment.casefold() not in {m.casefold() for m in matches}:
                matches.append(fragment)
    if not matches:
        return None, 0.0

    raw = ", ".join(matches[:4])
    has_street = bool(_STREET_RE.search(lowered))
    has_house = bool(_HOUSE_RE.search(lowered))
    if has_street and has_house:
        confidence = 0.85
    elif has_street:
        confidence = 0.65
    elif "район" in lowered or "р-н" in lowered:
        confidence = 0.4
    else:
        confidence = 0.35
    return raw, confidence


def _find_topics(text: str) -> list[dict]:
    lowered = text.casefold()
    found: list[tuple[int, int, dict]] = []
    for order, (name, subtopic, stems) in enumerate(TOPIC_RULES):
        hits = sum(lowered.count(stem) for stem in stems)
        if not hits:
            continue
        confidence = min(0.9, 0.55 + 0.1 * min(hits, 4))
        evidence = None
        for sentence in split_sentences(text):
            if any(stem in sentence.casefold() for stem in stems):
                evidence = _truncate(sentence, 300)
                break
        found.append(
            (
                -hits,
                order,
                {
                    "name": name,
                    "subtopic": subtopic,
                    "confidence": round(confidence, 3),
                    "evidence": evidence,
                },
            )
        )
    found.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in found[:3]]


def _find_urgency(text: str) -> dict:
    lowered = text.casefold()

    def matched(signals: tuple[str, ...]) -> list[str]:
        """Найти признаки, игнорируя отрицания вида «не горит», «не пахнет»."""
        found: list[str] = []
        for signal in signals:
            for match in re.finditer(re.escape(signal), lowered):
                prefix = lowered[max(0, match.start() - 3) : match.start()].rstrip()
                if prefix.endswith("не"):
                    continue
                found.append(signal)
                break
        return found

    critical = matched(CRITICAL_SIGNALS)
    high = matched(HIGH_SIGNALS)
    low = matched(LOW_SIGNALS)

    if critical:
        level, signals = "critical", critical
        reason = "Обнаружены признаки прямой угрозы: " + ", ".join(critical[:3]) + "."
    elif high:
        level, signals = "high", high
        reason = "Обнаружены признаки аварии или серьёзного нарушения: " + ", ".join(high[:3]) + "."
    elif low:
        level, signals = "low", low
        reason = "Обращение носит характер предложения или благодарности."
    else:
        level, signals = "normal", []
        reason = None

    return {
        "level": level,
        "risk_signals": signals[:5],
        "requires_human_review": level in {"high", "critical"},
        "reason": reason,
    }


def _find_evidence(text: str, sentences: list[str], address: str | None, urgency: dict) -> list[str]:
    keywords = [signal for signal in urgency["risk_signals"]]
    keywords += [stem for _, _, stems in TOPIC_RULES for stem in stems[:2]]
    chosen: list[str] = []
    for sentence in sentences:
        lowered = sentence.casefold()
        is_relevant = (address and address.split(",")[0].casefold() in lowered) or any(
            keyword in lowered for keyword in keywords
        )
        if is_relevant:
            chosen.append(_truncate(sentence, 400))
        if len(chosen) >= 4:
            break
    if not chosen and sentences:
        chosen.append(_truncate(sentences[0], 400))
    return list(dict.fromkeys(chosen))


def _truncate(value: str, limit: int) -> str:
    value = " ".join(value.split())
    if len(value) <= limit:
        return value
    return value[: limit - 1].rstrip() + "…"


def heuristic_analysis_dict(text: str) -> dict:
    """Вернуть результат анализа в виде dict, совместимом с AnalysisResult."""
    cleaned = " ".join((text or "").split())

    if not cleaned:
        return {
            "summary": "Текст обращения пуст: анализировать нечего.",
            "address": {"raw": None, "normalized": None, "confidence": 0.0},
            "topics": [],
            "priority": "normal",
            "urgency": {
                "level": "normal",
                "risk_signals": [],
                "requires_human_review": True,
                "reason": "Текст отсутствует, автоматический сценарий невозможен.",
            },
            "missing_information": ["текст обращения"],
            "clarifying_questions": ["Пришлите, пожалуйста, текст обращения или опишите проблему."],
            "facts": [],
            "assumptions": [],
            "evidence": [],
            "overall_confidence": 0.0,
        }

    sentences = split_sentences(cleaned)
    address_raw, address_confidence = _find_address(cleaned)
    topics = _find_topics(cleaned)
    urgency = _find_urgency(cleaned)

    primary_topic = topics[0]["name"] if topics else None
    if primary_topic:
        primary_confidence = topics[0]["confidence"]
    else:
        primary_confidence = 0.0

    priority = {"critical": "critical", "high": "high", "low": "low"}.get(urgency["level"], "normal")

    missing: list[str] = []
    questions: list[str] = []
    if not address_raw:
        missing.append("точный адрес или ориентир")
        questions.append("Уточните, пожалуйста, адрес: улицу, номер дома или ближайший ориентир.")
    if not topics:
        missing.append("суть проблемы")
        questions.append("Опишите, пожалуйста, что именно произошло и где вы это наблюдаете.")
    if len(cleaned) < MIN_TEXT_LENGTH:
        missing.append("достаточное описание проблемы")

    evidence = _find_evidence(cleaned, sentences, address_raw, urgency)

    facts: list[dict] = []
    for sentence in sentences:
        if len(facts) >= 3:
            break
        if sentence in evidence or any(signal in sentence.casefold() for signal in urgency["risk_signals"]):
            quote = _truncate(sentence, 300)
            facts.append({"statement": quote, "evidence": quote})

    assumptions: list[str] = []
    if primary_topic:
        assumptions.append(
            f"Тема «{primary_topic}» определена по ключевым словам; требуется подтверждение."
        )
    if not address_raw:
        assumptions.append("Территория не определена: в тексте нет полного адреса.")
    if not urgency["risk_signals"]:
        assumptions.append("Признаков срочности в тексте не найдено; оценка основана на формулировках.")

    confidence = 0.25 + 0.3 * address_confidence + 0.25 * primary_confidence + 0.1
    if not topics:
        confidence -= 0.1
    if len(cleaned) < MIN_TEXT_LENGTH:
        confidence = min(confidence, 0.35)
    confidence = max(0.0, min(0.92, confidence))

    summary = _build_summary(cleaned, sentences)

    return {
        "summary": summary,
        "address": {"raw": address_raw, "normalized": None, "confidence": round(address_confidence, 3)},
        "topics": topics,
        "priority": priority,
        "urgency": urgency,
        "missing_information": missing[:4],
        "clarifying_questions": questions[:3],
        "facts": facts,
        "assumptions": assumptions[:3],
        "evidence": evidence[:4],
        "overall_confidence": round(confidence, 3),
    }


def _build_summary(text: str, sentences: list[str]) -> str:
    if not sentences:
        return _truncate(text, 240) or "Суть не определена."
    summary = sentences[0]
    if len(summary) < 45 and len(sentences) > 1:
        summary = f"{summary} {sentences[1]}"
    if len(summary) < 10 and len(text) > len(summary):
        summary = text
    return _truncate(summary, 240)


def heuristic_analysis(text: str) -> AnalysisResult:
    return AnalysisResult.model_validate(heuristic_analysis_dict(text))


def estimate_tokens(*parts: str) -> int:
    """Грубая оценка токенов (для mock-режима и трассировки)."""
    chars = sum(len(part) for part in parts)
    return max(1, math.ceil(chars / 4))
