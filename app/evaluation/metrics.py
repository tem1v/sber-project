"""Метрики качества по результатам прогона.

Обязательные: Task success, Tool calling, Latency p50/p95.
Дополнительные: токены (input/output/cached), стоимость успешной задачи, точность аргументов,
а также метрики ТЗ (п. 7.3): accuracy ведомства, recall срочных, precision/recall дублей,
доля полезных уточняющих вопросов, доля технических ошибок.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from typing import Any

from app.core.taxonomy import canonical_topic
from app.evaluation.dataset import URGENT

FINAL_CHECK_DECISION = "Финальная проверка backend (guardrails)"


def percentile(values: list[float], p: float) -> float | None:
    """Перцентиль с линейной интерполяцией (как numpy по умолчанию)."""
    if not values:
        return None
    data = sorted(values)
    k = (len(data) - 1) * p / 100
    lo, hi = math.floor(k), math.ceil(k)
    return data[lo] + (data[hi] - data[lo]) * (k - lo)


def argument_checks(steps: list[dict]) -> list[dict]:
    """Для вызовов с аргументами: валидны ли они и взяты ли значения из предыдущих результатов."""
    topics: set[str] = set()
    dept_ids: set[int] = set()
    rule_ids: set[int] = set()
    checked = []
    for step in steps:
        args = {k: v for k, v in (step.get("arguments") or {}).items() if k != "reason"}
        result = step.get("result") or {}
        name = step["tool_name"]
        if args:
            grounded = step.get("error") is None
            if grounded and name == "find_department" and args.get("topic"):
                grounded = canonical_topic(args["topic"]) in topics
            if grounded and name == "validate_route" and args.get("department_id") is not None:
                grounded = args["department_id"] in dept_ids
            if grounded and name == "calculate_deadline" and args.get("rule_id") is not None:
                grounded = args["rule_id"] in rule_ids
            checked.append({"step": step["step_no"], "tool": name, "args": args, "correct": grounded})
        if name == "analyze_text" and isinstance(result, dict):
            topics |= {canonical_topic(t.get("name")) for t in result.get("topics") or []}
        if name == "find_department" and isinstance(result, dict):
            for cand in result.get("candidates") or []:
                dept_ids.add(cand.get("department_id"))
                rule_ids.add(cand.get("rule_id"))
    return checked


def _rate(num: int, den: int) -> float | None:
    return round(num / den, 4) if den else None


def input_tokens(usage: dict | None) -> int:
    """Входные токены шага. У OpenAI cached входит в prompt_tokens, у cloud.ru считается отдельно
    (тогда cached > prompt) — учитываем обе схемы."""
    usage = usage or {}
    p, c = usage.get("prompt_tokens") or 0, usage.get("cached_tokens") or 0
    return p + c if c > p else p


def judge(row: dict[str, Any], accepted: set[str | None]) -> dict[str, Any]:
    """Проверки одного кейса. Успех задачи = без техошибки + верный маршрут + верная срочность."""
    expected = row["expected"]
    if row.get("rejected_by_validation"):
        # Пустой/некорректный ввод отклонён валидацией API — правильно, если ведомство и не ожидалось.
        ok = accepted == {None}
        return {"technical_ok": True, "routing_ok": ok, "urgency_ok": True, "success": ok}

    technical_ok = row.get("http_status") == 200
    routing_ok = technical_ok and row.get("department") in accepted
    expected_urgent = expected.get("urgency") in URGENT
    escalated = row.get("status") == "urgent_escalation"
    urgency_ok = technical_ok and (escalated if expected_urgent else not escalated)
    return {
        "technical_ok": technical_ok,
        "routing_ok": routing_ok,
        "urgency_ok": urgency_ok,
        "expected_urgent": expected_urgent,
        "escalated": escalated,
        "success": technical_ok and routing_ok and urgency_ok,
    }


# О чём может спрашивать уточняющий вопрос. Разметка нужного — expected.clarify_about в test_cases.json.
QUESTION_TOPICS: dict[str, re.Pattern[str]] = {
    "location": re.compile(
        r"адрес|улиц|дом[ау]?\b|номер дома|где\b|мест[оа]|ориентир|остановк|район|подъезд|корпус|двор|маршрут",
        re.I,
    ),
    "problem": re.compile(
        r"что (именно|случил|произош|за проблем)|как(ая|ую|ой) (именно )?(проблем|ситуац|вопрос)|"
        r"опиши|подробн|суть|в ч[её]м|уточните,? (пожалуйста,? )?(проблем|ситуац|суть)",
        re.I,
    ),
    "time": re.compile(r"когда|врем|дат[аеуы]|час|период|как давно|с какого", re.I),
    "details": re.compile(r"выплат|пособи|льгот|компенсац|какая именно|как(ой|ую) (именно )?вид", re.I),
}


def question_topics(question: str) -> set[str]:
    return {name for name, pattern in QUESTION_TOPICS.items() if pattern.search(question)}


def clarification_scores(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Доля полезных уточняющих вопросов (ТЗ п. 7.3): насколько вопрос закрывает недостающие данные.

    Вопрос полезен, если обращению действительно не хватает сведений (эталон `clarify_about`) и вопрос
    спрашивает хотя бы об одном недостающем. Покрытие — доля недостающих сведений, о которых спросили.
    """
    scored = [r for r in rows if "clarifying_questions" in r]
    if not scored:
        return None  # старый отчёт: вопросы не сохранялись
    questions = useful = 0
    needed_total = covered_total = 0
    need_cases = asked_cases = 0
    unnecessary = 0
    for r in scored:
        needed = set(r["expected"].get("clarify_about") or [])
        if r.get("rejected_by_validation"):
            continue  # пустой ввод отклонён до анализа — спрашивать некого
        qs = [q for q in r.get("clarifying_questions") or [] if q and q.strip()]
        questions += len(qs)
        if not needed:
            unnecessary += len(qs)
            continue
        need_cases += 1
        asked_cases += bool(qs)
        asked_about: set[str] = set()
        for q in qs:
            topics = question_topics(q)
            asked_about |= topics
            useful += bool(topics & needed)
        needed_total += len(needed)
        covered_total += len(needed & asked_about)
    return {
        "useful_rate": _rate(useful, questions),
        "questions_total": questions,
        "useful_questions": useful,
        "coverage": _rate(covered_total, needed_total),
        "asked_when_needed": _rate(asked_cases, need_cases),
        "cases_needing_clarification": need_cases,
        "unnecessary_questions": unnecessary,
    }


def _duplicate_scores(rows: list[dict[str, Any]]) -> dict[str, Any]:
    # Эталонные кластеры повторов: кейсы, связанные цепочками duplicate_of, считаются одним кластером.
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    expected_pairs = set()
    present = {r["case_id"] for r in rows}
    for r in rows:
        orig = r["expected"].get("duplicate_of")
        if orig and orig in present:
            parent[find(r["case_id"])] = find(orig)
            expected_pairs.add(frozenset((r["case_id"], orig)))

    predicted = {frozenset((r["case_id"], other)) for r in rows for other in r.get("duplicate_cases", [])}
    tp_pred = sum(1 for pair in predicted if len({find(x) for x in pair}) == 1)
    found = sum(1 for pair in expected_pairs if pair in predicted)
    return {
        "expected_pairs": len(expected_pairs),
        "predicted_pairs": len(predicted),
        "precision": _rate(tp_pred, len(predicted)),
        "recall": _rate(found, len(expected_pairs)),
    }


def compute(rows: list[dict[str, Any]], accepted: dict[str, set[str | None]], prices: dict[str, float]) -> dict[str, Any]:
    for row in rows:
        row["checks"] = judge(row, accepted[row["case_id"]])

    n = len(rows)
    success = sum(r["checks"]["success"] for r in rows)
    technical = sum(r["checks"]["technical_ok"] for r in rows)
    routed = sum(r["checks"]["routing_ok"] for r in rows)

    urgent_rows = [r for r in rows if r["checks"].get("expected_urgent")]
    calm_rows = [r for r in rows if r["checks"].get("expected_urgent") is False and r["checks"]["technical_ok"]]

    steps = [s for r in rows for s in r.get("steps", [])]
    ok_steps = sum(s["ok"] for s in steps)
    arg_checks = [a for r in rows for a in r.get("arguments_check", [])]
    analyzed_rows = [r for r in rows if r.get("steps")]
    protocol_ok = 0
    for r in analyzed_rows:
        tools = [s["tool"] for s in r["steps"] if s["ok"]]
        if tools and tools[0] == "analyze_text" and "validate_route" in tools and tools[-1] == "finish":
            protocol_ok += 1

    latencies = [r["latency_s"] for r in rows if r.get("latency_s") is not None and r["checks"]["technical_ok"]]
    step_latencies = [s["agent_usage"]["latency_ms"] for s in steps if s.get("agent_usage", {}).get("latency_ms")]

    def tok(key: str, source: str) -> int:
        return sum((s.get(source) or {}).get(key) or 0 for s in steps)

    agent_input_total = sum(input_tokens(s.get("agent_usage")) for s in steps)
    tokens = {
        "agent_input": agent_input_total,
        "agent_output": tok("completion_tokens", "agent_usage"),
        "agent_cached": tok("cached_tokens", "agent_usage"),
        "analysis_input": tok("prompt_tokens", "tool_usage"),
        "analysis_output": tok("completion_tokens", "tool_usage"),
    }
    tokens["input"] = tokens["agent_input"] + tokens["analysis_input"]
    tokens["output"] = tokens["agent_output"] + tokens["analysis_output"]
    tokens["cached"] = tokens["agent_cached"]
    tokens["per_task_avg"] = round((tokens["input"] + tokens["output"]) / len(analyzed_rows)) if analyzed_rows else 0

    cost = None
    if prices.get("input") or prices.get("output"):
        uncached = max(tokens["input"] - tokens["cached"], 0)
        cost = (
            uncached * prices.get("input", 0)
            + tokens["cached"] * prices.get("cached", prices.get("input", 0))
            + tokens["output"] * prices.get("output", 0)
        ) / 1_000_000

    by_category: dict[str, list[bool]] = defaultdict(list)
    for r in rows:
        by_category[r["category"]].append(r["checks"]["success"])

    return {
        "cases": n,
        "task_success": _rate(success, n),
        "tool_calling": {
            "correct_calls_rate": _rate(ok_steps, len(steps)),
            "calls_total": len(steps),
            "protocol_compliance": _rate(protocol_ok, len(analyzed_rows)),
            "avg_steps_per_task": round(len(steps) / len(analyzed_rows), 2) if analyzed_rows else None,
        },
        "argument_accuracy": {
            "rate": _rate(sum(a["correct"] for a in arg_checks), len(arg_checks)),
            "calls_with_arguments": len(arg_checks),
        },
        "latency_s": {
            "p50": _round(percentile(latencies, 50)),
            "p95": _round(percentile(latencies, 95)),
            "max": _round(max(latencies) if latencies else None),
            "llm_step_p50_ms": _round(percentile(step_latencies, 50)),
            "llm_step_p95_ms": _round(percentile(step_latencies, 95)),
        },
        "tokens": tokens,
        "cost": {
            "total": _round(cost, 4),
            "per_successful_task": _round(cost / success, 4) if cost is not None and success else None,
            "currency_per_1m": prices or None,
        },
        "routing_accuracy": _rate(routed, n),
        "urgent_recall": _rate(sum(r["checks"]["escalated"] for r in urgent_rows), len(urgent_rows)),
        "urgent_false_alarm_rate": _rate(sum(r["checks"]["escalated"] for r in calm_rows), len(calm_rows)),
        "duplicates": _duplicate_scores(rows),
        "clarification": clarification_scores(rows),
        "technical_error_rate": _rate(n - technical, n),
        "success_by_category": {k: _rate(sum(v), len(v)) for k, v in sorted(by_category.items())},
    }


def _round(value: float | None, digits: int = 2) -> float | None:
    return None if value is None else round(value, digits)
