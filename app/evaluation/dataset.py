"""Тестовый набор (data/test_cases.json) и сопоставление эталонов со справочником backend."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DATASET_PATH = Path(__file__).resolve().parents[2] / "data" / "test_cases.json"

# Эталонные ведомства записаны кодами демо-справочника интерфейса → коды backend (seed.py).
# None — ведомство не должно назначаться (некорректное обращение / нужна ручная обработка).
DEPARTMENT_MAP: dict[str | None, set[str | None]] = {
    "dhoz": {"ROADS", "TRANSPORT"},  # «дорожное хозяйство и транспорт» — одно управление в демо UI
    "zhkh": {"GKH"},
    "blago": {"BLAG"},
    "zdrav": {"HEALTH"},
    "obraz": {"EDU"},
    "soz": {"SOC"},
    "stroi": {"BUILD"},
    "ekolog": {"ECO"},
    "torg": {"TRADE"},
    "obr": {None, "EDDS"},  # общий отдел обращений: допустимо не назначать или передать дежурным
    None: {None},
}
EMERGENCY = "EDDS"
URGENT = {"high", "critical"}


@dataclass
class Case:
    id: str
    category: str
    text: str
    expected: dict[str, Any]

    @property
    def urgent(self) -> bool:
        return self.expected.get("urgency") in URGENT

    @property
    def accepted_departments(self) -> set[str | None]:
        accepted = set(DEPARTMENT_MAP.get(self.expected.get("department"), {None}))
        # Угроза жизни: передача в ЕДДС — правильный маршрут для любой темы.
        if self.expected.get("urgency") == "critical":
            accepted.add(EMERGENCY)
        return accepted


@dataclass
class Dataset:
    version: str
    cases: list[Case] = field(default_factory=list)

    def select(self, *, ids: list[str] | None = None, per_category: int | None = None) -> list[Case]:
        if ids:
            wanted = set(ids)
            return [c for c in self.cases if c.id in wanted]
        if per_category is None:
            return list(self.cases)
        picked: list[Case] = []
        counts: dict[str, int] = {}
        for case in self.cases:
            if counts.get(case.category, 0) < per_category:
                picked.append(case)
                counts[case.category] = counts.get(case.category, 0) + 1
        # Для повторных — добавить исходные обращения, иначе дубль не с чем найти.
        by_id = {c.id: c for c in self.cases}
        need = {c.expected.get("duplicate_of") for c in picked} - {None} - {c.id for c in picked}
        picked.extend(by_id[i] for i in need if i in by_id)
        order = {c.id: n for n, c in enumerate(self.cases)}
        return sorted(picked, key=lambda c: order[c.id])


def load_dataset(path: Path = DATASET_PATH) -> Dataset:
    raw = json.loads(path.read_text(encoding="utf-8"))
    items = raw["cases"] if isinstance(raw, dict) else raw
    return Dataset(
        version=str(raw.get("version", "?")) if isinstance(raw, dict) else "?",
        cases=[Case(id=c["id"], category=c["category"], text=c["text"], expected=c["expected"]) for c in items],
    )
