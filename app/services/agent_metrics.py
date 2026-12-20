"""Живые метрики агента по реальным обращениям (из agent_runs / agent_trace / reviews).

* Task success — доля задач, где рекомендацию агента сотрудник принял без исправлений:
  первое решение после анализа — не `correct` и без исправленных полей. Технический сбой
  анализа (запуск failed) — неуспех.
* Tool calling — доля вызовов инструментов агентом без ошибки (имя, аргументы, выполнение);
  соблюдение протокола — analyze_text первым, validate_route, finish последним.
* Latency p50/p95 — длительность успешного запуска агента и одного ответа модели.
* Токены input/output/cached, стоимость (по ценам из запроса), argument accuracy.
Финальная проверка backend (системный вызов) в метрики агента не входит.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.core.enums import ReviewDecision, RunStatus
from app.core.taxonomy import ensure_aware, utcnow
from app.db.models import AgentRun, Review
from app.evaluation.metrics import FINAL_CHECK_DECISION, argument_checks, input_tokens, percentile


def _r(value: float | None, digits: int = 4) -> float | None:
    return None if value is None else round(value, digits)


def _rate(num: int, den: int) -> float | None:
    return _r(num / den) if den else None


def compute_agent_metrics(
    db: Session,
    *,
    days: int = 30,
    agent_mode: str | None = None,
    prices: dict[str, float] | None = None,
) -> dict[str, Any]:
    since = utcnow() - timedelta(days=days)
    stmt = select(AgentRun).options(selectinload(AgentRun.steps)).order_by(AgentRun.id)
    if agent_mode:
        stmt = stmt.where(AgentRun.agent_mode == agent_mode)
    runs = [r for r in db.scalars(stmt) if ensure_aware(r.started_at) >= since]

    # Последний запуск по каждому обращению — им оценивается задача.
    last_run: dict[int, AgentRun] = {}
    for run in runs:
        last_run[run.request_id] = run

    first_review: dict[int, Review] = {}
    if last_run:
        for review in db.scalars(
            select(Review).where(Review.request_id.in_(last_run)).order_by(Review.id)
        ):
            run = last_run[review.request_id]
            if review.request_id not in first_review and ensure_aware(review.created_at) >= ensure_aware(run.started_at):
                first_review[review.request_id] = review

    tasks_judged = success = 0
    for request_id, run in last_run.items():
        if run.status == RunStatus.FAILED:
            tasks_judged += 1
            continue
        review = first_review.get(request_id)
        if review is None:
            continue  # сотрудник ещё не смотрел — задача не оценена
        tasks_judged += 1
        if review.decision != ReviewDecision.CORRECT and not review.corrected_fields_json:
            success += 1

    calls: list[dict[str, Any]] = []
    protocol_ok = protocol_total = 0
    durations: list[float] = []
    step_latency: list[float] = []
    tokens = defaultdict(int)
    arg_checks: list[dict] = []
    by_mode: dict[str, int] = defaultdict(int)

    for run in runs:
        by_mode[run.agent_mode] += 1
        steps = [
            {
                "step_no": t.step_no, "tool_name": t.tool_name, "arguments": t.arguments_json or {},
                "result": t.result_json, "error": t.error,
            }
            for t in run.steps
            if t.decision != FINAL_CHECK_DECISION
        ]
        calls += steps
        if run.status == RunStatus.SUCCEEDED:
            protocol_total += 1
            ok_tools = [s["tool_name"] for s in steps if s["error"] is None]
            if ok_tools and ok_tools[0] == "analyze_text" and "validate_route" in ok_tools and ok_tools[-1] == "finish":
                protocol_ok += 1
            if run.finished_at:
                durations.append((ensure_aware(run.finished_at) - ensure_aware(run.started_at)).total_seconds())
        arg_checks += argument_checks(steps)
        for t in run.steps:
            usage = t.token_usage or {}
            agent, tool = usage.get("agent") or {}, usage.get("tool") or {}
            if agent.get("latency_ms"):
                step_latency.append(agent["latency_ms"])
            tokens["agent_input"] += input_tokens(agent)
            tokens["agent_output"] += agent.get("completion_tokens") or 0
            tokens["cached"] += agent.get("cached_tokens") or 0
            tokens["analysis_input"] += tool.get("prompt_tokens") or 0
            tokens["analysis_output"] += tool.get("completion_tokens") or 0

    tokens["input"] = tokens["agent_input"] + tokens["analysis_input"]
    tokens["output"] = tokens["agent_output"] + tokens["analysis_output"]
    tokens["per_run_avg"] = round((tokens["input"] + tokens["output"]) / len(runs)) if runs else 0

    prices = {k: v for k, v in (prices or {}).items() if v}
    cost = None
    if prices.get("input") or prices.get("output"):
        uncached = max(tokens["input"] - tokens["cached"], 0)
        cost = (
            uncached * prices.get("input", 0)
            + tokens["cached"] * prices.get("cached", prices.get("input", 0))
            + tokens["output"] * prices.get("output", 0)
        ) / 1_000_000

    ok_calls = sum(1 for c in calls if c["error"] is None)
    return {
        "period_days": days,
        "agent_mode": agent_mode,
        "runs": {
            "total": len(runs),
            "succeeded": sum(r.status == RunStatus.SUCCEEDED for r in runs),
            "failed": sum(r.status == RunStatus.FAILED for r in runs),
            "by_mode": dict(by_mode),
        },
        "task_success": {
            "rate": _rate(success, tasks_judged),
            "successful": success,
            "judged": tasks_judged,
            "awaiting_review": len(last_run) - tasks_judged,
        },
        "tool_calling": {
            "correct_calls_rate": _rate(ok_calls, len(calls)),
            "calls_total": len(calls),
            "protocol_compliance": _rate(protocol_ok, protocol_total),
            "avg_steps_per_run": _r(len(calls) / len(runs), 2) if runs else None,
        },
        "argument_accuracy": {
            "rate": _rate(sum(a["correct"] for a in arg_checks), len(arg_checks)),
            "calls_with_arguments": len(arg_checks),
        },
        "latency": {
            "run_p50_s": _r(percentile(durations, 50), 2),
            "run_p95_s": _r(percentile(durations, 95), 2),
            "llm_step_p50_ms": _r(percentile(step_latency, 50), 0),
            "llm_step_p95_ms": _r(percentile(step_latency, 95), 0),
        },
        "tokens": dict(tokens),
        "cost": {
            "total": _r(cost),
            "per_successful_task": _r(cost / success) if cost is not None and success else None,
            "prices_per_1m": prices or None,
        },
    }
