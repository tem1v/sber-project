"""Скрипт оценки: датасет, расчёт метрик, сквозной прогон (rule_based — без сети)."""

import pytest

from app.evaluation.dataset import load_dataset
from app.evaluation.metrics import compute, judge, percentile


def test_dataset_and_department_mapping():
    ds = load_dataset()
    assert len(ds.cases) >= 30
    by_id = {c.id: c for c in ds.cases}
    assert by_id["case-01"].accepted_departments == {"ROADS", "TRANSPORT"}
    assert "EDDS" in by_id["case-18"].accepted_departments  # критичное: ЕДДС допустима
    assert by_id["case-34"].accepted_departments == {None}
    picked = ds.select(per_category=1)
    assert {c.category for c in picked} == {c.category for c in ds.cases}
    # для повторного добавлен исходный кейс
    for c in picked:
        if c.expected.get("duplicate_of"):
            assert c.expected["duplicate_of"] in {p.id for p in picked}


def test_percentile():
    assert percentile([], 50) is None
    assert percentile([1, 2, 3, 4], 50) == 2.5
    assert percentile(list(range(1, 101)), 95) == pytest.approx(95.05)


def _row(case_id, *, department, status, urgency="normal", expected_dep="zhkh", dup_of=None, dups=(), steps=()):
    return {
        "case_id": case_id, "category": "обычное", "run": 1, "text": "t", "http_status": 200,
        "expected": {"department": expected_dep, "urgency": urgency, "duplicate_of": dup_of},
        "department": department, "status": status, "latency_s": 1.0, "duplicate_cases": list(dups),
        "steps": list(steps), "arguments_check": [],
    }


def test_judge():
    ok = judge(_row("a", department="GKH", status="needs_review"), {"GKH"})
    assert ok["success"]
    missed = judge(_row("a", department="GKH", status="needs_review", urgency="critical"), {"GKH", "EDDS"})
    assert not missed["success"] and not missed["urgency_ok"]
    false_alarm = judge(_row("a", department="GKH", status="urgent_escalation"), {"GKH"})
    assert not false_alarm["success"]
    rejected = judge({"rejected_by_validation": True, "expected": {}}, {None})
    assert rejected["success"]


def test_metrics_tool_calling_tokens_and_duplicates():
    step = lambda tool, ok=True, usage=None: {  # noqa: E731
        "tool": tool, "ok": ok, "agent_usage": usage or {}, "tool_usage": {}}
    usage = {"prompt_tokens": 100, "completion_tokens": 10, "cached_tokens": 50, "latency_ms": 200}
    rows = [
        _row("c1", department="GKH", status="needs_review",
             steps=[step("analyze_text", usage=usage), step("validate_route"), step("finish")]),
        _row("c2", department="GKH", status="needs_review", dup_of="c1", dups=["c1", "c3"],
             steps=[step("analyze_text", usage=usage), step("bad", ok=False), step("validate_route"), step("finish")]),
        _row("c3", department="GKH", status="needs_review", dup_of="c1", dups=["c2"]),
    ]
    m = compute(rows, {r["case_id"]: {"GKH"} for r in rows}, {"input": 100.0, "output": 200.0})
    assert m["task_success"] == 1.0
    assert m["tool_calling"]["correct_calls_rate"] == round(6 / 7, 4)
    assert m["tool_calling"]["protocol_compliance"] == 1.0
    assert m["tokens"]["input"] == 200 and m["tokens"]["cached"] == 100
    # стоимость: 100 некэш × 100 + 100 кэш × 100 (цена кэша = входная) + 20 × 200, за 1M
    assert m["cost"]["total"] == pytest.approx((200 * 100 + 20 * 200) / 1e6, abs=1e-4)
    # c2–c3 не связаны напрямую в эталоне, но в одном кластере повторов → не ложное срабатывание
    assert m["duplicates"]["precision"] == 1.0
    assert m["duplicates"]["recall"] == 0.5  # c3→c1 не найден


def test_end_to_end_rule_based():
    from app.evaluation.runner import run_cases

    ds = load_dataset()
    cases = ds.select(ids=["case-01", "case-11", "case-18", "case-33"])
    rows = run_cases(cases)
    m = compute(rows, {c.id: c.accepted_departments for c in cases}, {})
    by_id = {r["case_id"]: r for r in rows}
    assert by_id["case-33"]["rejected_by_validation"] is True  # пустой текст → 422
    assert by_id["case-18"]["status"] == "urgent_escalation"
    assert "case-01" in by_id["case-11"]["duplicate_cases"]
    assert m["technical_error_rate"] == 0.0 and m["latency_s"]["p50"] is not None
    assert by_id["case-01"]["steps"][0]["tool"] == "analyze_text"


def test_clarification_useful_questions():
    from app.evaluation.metrics import clarification_scores, question_topics

    assert question_topics("Уточните, пожалуйста, адрес: улица и номер дома") == {"location"}
    assert "problem" in question_topics("Опишите подробнее, в чём проблема?")
    assert "details" in question_topics("Какая именно выплата не приходит?")

    def row(clarify, questions, rejected=False):
        return {"expected": {"clarify_about": clarify}, "clarifying_questions": questions,
                "rejected_by_validation": rejected}

    rows = [
        row(["location"], ["Укажите адрес дома", "Как вас зовут?"]),  # 1 полезный из 2
        row(["problem", "location"], ["Что именно случилось?"]),       # покрыта 1 из 2 потребностей
        row(["details"], []),                                           # не спросили
        row(None, ["Где это?"]),                                        # лишний вопрос: данных хватает
        row(["problem"], [], rejected=True),                            # пустой ввод — не учитывается
    ]
    m = clarification_scores(rows)
    assert m["questions_total"] == 4 and m["useful_questions"] == 2
    assert m["useful_rate"] == 0.5
    assert m["coverage"] == 0.5          # 2 из 4 недостающих сведений
    assert m["asked_when_needed"] == round(2 / 3, 4)
    assert m["unnecessary_questions"] == 1
    # старые отчёты без сохранённых вопросов — метрики нет, а не ноль
    assert clarification_scores([{"expected": {}}]) is None
