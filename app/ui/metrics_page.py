"""Страница «Метрики»: живые метрики агента (backend) и результаты оценки на тестовом наборе."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pandas as pd
import streamlit as st

REPORTS_DIR = Path(__file__).resolve().parents[2] / "evaluation" / "reports"
# Справочно: GigaChat-4-708B на cloud.ru сейчас в Preview и бесплатна; для оценки стоимости —
# тариф младшей платной модели GigaChat 4 37B (₽ за 1M токенов, с НДС).
REFERENCE_PRICES = {"input": 45.01, "output": 185.06}

DEFINITIONS = """
* **Task success** — живые: доля обращений, где сотрудник принял рекомендацию агента без исправлений
  (сбой анализа — неуспех); на тестовом наборе — без техошибки, верное ведомство и верная срочность.
* **Tool calling** — доля вызовов инструментов агентом без ошибки (существующий инструмент, валидные
  аргументы, успешное выполнение); протокол — analyze_text первым, validate_route, finish последним.
* **Latency p50 / p95** — медиана и 95-й перцентиль длительности всего агентного цикла (и одного ответа модели).
* **Argument accuracy** — аргументы валидны и взяты из результатов предыдущих инструментов
  (тема — из анализа, id ведомства и правила — из find_department).
* **Токены** input / output / cached — агент + анализ текста. **Стоимость** — по ценам за 1M токенов.
"""


def _pct(v: float | None) -> str:
    return "—" if v is None else f"{v:.0%}"


def _val(v: Any, unit: str = "") -> str:
    return "—" if v is None else f"{v}{unit}"


def _prices(key: str) -> dict[str, float]:
    with st.expander("💰 Цены для расчёта стоимости (₽ за 1M токенов)", expanded=False):
        st.caption(
            "GigaChat-4-708B на cloud.ru сейчас в статусе Preview и бесплатна — реальная стоимость 0 ₽. "
            "Для оценки можно подставить тариф платной GigaChat 4 37B."
        )
        if st.button("Подставить цены GigaChat 4 37B (45,01 / 185,06 ₽)", key=f"{key}-ref"):
            st.session_state[f"{key}-in"] = REFERENCE_PRICES["input"]
            st.session_state[f"{key}-out"] = REFERENCE_PRICES["output"]
        c1, c2 = st.columns(2)
        price_in = c1.number_input("Входные", min_value=0.0, step=1.0, key=f"{key}-in")
        price_out = c2.number_input("Выходные", min_value=0.0, step=1.0, key=f"{key}-out")
    return {k: v for k, v in {"input": price_in, "output": price_out}.items() if v}


def _cost_line(cost: dict) -> str:
    if cost.get("total") is None:
        return "Цены не заданы (модель бесплатна) — 0 ₽"
    per = cost.get("per_successful_task")
    return f"Всего {cost['total']:.4f} ₽ · на успешную задачу {per:.4f} ₽" if per else f"Всего {cost['total']:.4f} ₽"


# ── живые метрики ──────────────────────────────────────────
def _live(store) -> None:
    if not hasattr(store, "agent_metrics"):
        st.info("Живые метрики считает backend по реальным запускам агента. Включите режим API (UI_DATA_SOURCE=api).")
        return
    c1, c2 = st.columns(2)
    days = c1.selectbox("Период", [1, 7, 30, 90, 365], index=2, format_func=lambda d: f"{d} дн.")
    mode = c2.selectbox("Агент", ["все", "llm", "rule_based"], format_func=lambda m: {
        "все": "Все запуски", "llm": "LLM-агент", "rule_based": "Заглушка (rule_based)"}[m])
    prices = _prices("live")
    try:
        m = store.agent_metrics(days=days, agent_mode=None if mode == "все" else mode, prices=prices)
    except Exception as exc:  # noqa: BLE001
        st.error(str(exc))
        return
    if not m["runs"]["total"]:
        st.info("За период запусков агента нет. Создайте обращение и запустите анализ — метрики посчитаются сразу.")
        return

    ts, tc, lat, tok = m["task_success"], m["tool_calling"], m["latency"], m["tokens"]
    row = st.columns(4)
    row[0].metric("Task success", _pct(ts["rate"]), help=f"Успешно {ts['successful']} из {ts['judged']} оценённых; "
                  f"ждут решения сотрудника: {ts['awaiting_review']}")
    row[1].metric("Tool calling", _pct(tc["correct_calls_rate"]), help=f"Вызовов: {tc['calls_total']}")
    row[2].metric("Latency p50", _val(lat["run_p50_s"], " с"))
    row[3].metric("Latency p95", _val(lat["run_p95_s"], " с"))
    row = st.columns(4)
    row[0].metric("Argument accuracy", _pct(m["argument_accuracy"]["rate"]),
                  help=f"Вызовов с аргументами: {m['argument_accuracy']['calls_with_arguments']}")
    row[1].metric("Протокол соблюдён", _pct(tc["protocol_compliance"]))
    row[2].metric("Шаг модели p50 / p95", f"{_val(lat['llm_step_p50_ms'])} / {_val(lat['llm_step_p95_ms'])} мс")
    row[3].metric("Шагов на запуск", _val(tc["avg_steps_per_run"]))
    st.markdown(
        f"**Токены:** вход {tok.get('input', 0):,} · выход {tok.get('output', 0):,} · кэш {tok.get('cached', 0):,} · "
        f"в среднем {tok.get('per_run_avg', 0):,} на запуск  \n**Стоимость:** {_cost_line(m['cost'])}  \n"
        f"**Запуски:** {m['runs']['total']} (успешных {m['runs']['succeeded']}, сбоев {m['runs']['failed']}) · "
        f"{', '.join(f'{k}: {v}' for k, v in m['runs']['by_mode'].items())}".replace(",", " ")
    )
    if ts["rate"] is None:
        st.caption("Task success появится, когда сотрудник примет решение хотя бы по одному проанализированному обращению.")


# ── оценка на тестовом наборе ──────────────────────────────
def _load_reports() -> dict[str, dict]:
    reports = {}
    # Включая archive/ — чтобы сравнивать «до» и «после» исправлений.
    for path in sorted(REPORTS_DIR.rglob("*.json"), key=lambda p: p.name, reverse=True):
        try:
            reports[path.stem] = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
    return reports


def _recompute(report: dict, prices: dict[str, float]) -> dict:
    from app.evaluation.dataset import load_dataset
    from app.evaluation.metrics import compute

    by_id = {c.id: c for c in load_dataset().cases}
    rows = report["results"]
    accepted = {r["case_id"]: by_id[r["case_id"]].accepted_departments for r in rows if r["case_id"] in by_id}
    return compute([r for r in rows if r["case_id"] in accepted], accepted, prices)


def _label(name: str, report: dict) -> str:
    cfg = report["config"]
    if cfg["agent_effective"] != "llm" and cfg["extractor"] != "llm":
        return f"{name[:15]} · без LLM (заглушка)"
    prompt = cfg.get("extraction_prompt_version", "").rsplit(".", 1)[-1]
    cases = len(report.get("results") or [])
    return f"{name[:15]} · агент {cfg['agent_effective']} · анализ {cfg['extractor']} · промпт {prompt} · {cases} кейсов"


def _clar(m: dict, key: str) -> str:
    c = m.get("clarification")
    return _pct(c[key]) if c else "— (вопросы не сохранялись)"


def _questions(report: dict) -> None:
    """Уточняющие вопросы прогона: о чём спросили и что требовалось по эталону."""
    from app.evaluation.metrics import question_topics

    rows = [r for r in report["results"] if "clarifying_questions" in r and not r.get("rejected_by_validation")]
    if not rows:
        st.caption("В этом прогоне вопросы не сохранялись (отчёт старше метрики).")
        return
    names = {"location": "место", "problem": "суть проблемы", "time": "время", "details": "детали"}
    table = []
    for r in rows:
        need = set(r["expected"].get("clarify_about") or [])
        for q in r["clarifying_questions"] or [""]:
            topics = question_topics(q) if q else set()
            if not q:
                verdict = "❌ не спросили" if need else "—"
            elif not need:
                verdict = "➖ лишний"
            else:
                verdict = "✅" if topics & need else "❌ не о том"
            table.append({
                "кейс": r["case_id"],
                "не хватает (эталон)": ", ".join(names[t] for t in sorted(need)) or "ничего",
                "вопрос системы": q or "(не задан)",
                "о чём вопрос": ", ".join(names[t] for t in sorted(topics)) or "—",
                "полезен": verdict,
            })
    st.dataframe(pd.DataFrame(table), hide_index=True, use_container_width=True)


def _evaluation() -> None:
    reports = _load_reports()
    if not reports:
        st.info("Отчётов пока нет. Запустите `python -m app.evaluation` — результаты появятся здесь.")
        return
    latest: dict[str, str] = {}
    for name in reports:  # уже отсортированы от новых к старым
        latest.setdefault(name.split("_", 1)[-1], name)
    chosen = st.multiselect(
        "Прогоны для сравнения", list(reports), default=list(latest.values())[:3],
        format_func=lambda n: _label(n, reports[n]),
    )
    if not chosen:
        return
    prices = _prices("eval")
    metrics = {n: _recompute(reports[n], prices) for n in chosen}

    rows = {
        "Task success": lambda m: _pct(m["task_success"]),
        "Tool calling": lambda m: _pct(m["tool_calling"]["correct_calls_rate"]),
        "Протокол соблюдён": lambda m: _pct(m["tool_calling"]["protocol_compliance"]),
        "Latency p50, с": lambda m: _val(m["latency_s"]["p50"]),
        "Latency p95, с": lambda m: _val(m["latency_s"]["p95"]),
        "Argument accuracy": lambda m: _pct(m["argument_accuracy"]["rate"]),
        "Токены input / output / cached": lambda m: f"{m['tokens']['input']} / {m['tokens']['output']} / {m['tokens']['cached']}",
        "Стоимость успешной задачи, ₽": lambda m: _val(m["cost"]["per_successful_task"]),
        "Accuracy ведомства": lambda m: _pct(m["routing_accuracy"]),
        "Recall срочных": lambda m: _pct(m["urgent_recall"]),
        "Ложные эскалации": lambda m: _pct(m["urgent_false_alarm_rate"]),
        "Дубли precision / recall": lambda m: f"{_pct(m['duplicates']['precision'])} / {_pct(m['duplicates']['recall'])}",
        "Полезные уточняющие вопросы": lambda m: _clar(m, "useful_rate"),
        "Покрытие недостающих сведений": lambda m: _clar(m, "coverage"),
        "Техошибки": lambda m: _pct(m["technical_error_rate"]),
        "Кейсов": lambda m: str(m["cases"]),
    }
    table = pd.DataFrame(
        {_label(n, reports[n]): [fn(metrics[n]) for fn in rows.values()] for n in chosen}, index=list(rows)
    )
    st.dataframe(table, use_container_width=True)

    st.markdown("#### Task success по категориям")
    cats = pd.DataFrame(
        {_label(n, reports[n]): {k: (v or 0) * 100 for k, v in metrics[n]["success_by_category"].items()} for n in chosen}
    )
    st.bar_chart(cats, stack=False, y_label="%")

    st.markdown("#### Уточняющие вопросы")
    st.caption(
        "Вопрос полезен, если обращению действительно не хватает сведений (разметка `clarify_about` "
        "в эталоне) и он спрашивает о недостающем. Покрытие — доля недостающих сведений, о которых спросили."
    )
    q_name = st.selectbox("Прогон", chosen, format_func=lambda n: _label(n, reports[n]), key="eval-questions")
    _questions(reports[q_name])

    st.markdown("#### Неудачные кейсы")
    name = st.selectbox("Прогон", chosen, format_func=lambda n: _label(n, reports[n]), key="eval-failures")
    failed = [r for r in reports[name]["results"] if not r.get("checks", {}).get("success")]
    st.caption(f"Неудачных: {len(failed)} из {len(reports[name]['results'])}")
    for r in failed:
        ch = r["checks"]
        why = []
        if not ch.get("technical_ok"):
            why.append("техошибка")
        if ch.get("technical_ok") and not ch.get("routing_ok"):
            why.append(f"ведомство {r.get('department') or '—'} ≠ {r['expected'].get('department')}")
        if ch.get("technical_ok") and not ch.get("urgency_ok"):
            why.append("пропущена срочность" if ch.get("expected_urgent") else "ложная эскалация")
        with st.expander(f"{r['case_id']} · {r['category']} · {'; '.join(why)}"):
            st.write(f"**Текст:** {r['text']}")
            st.write(f"**Ожидание:** {r['expected']}")
            st.write(f"**Факт:** статус `{r.get('status')}`, темы {r.get('topics')}, срочность `{r.get('urgency')}`, "
                     f"ведомство {r.get('department_name')}, уверенность {r.get('confidence')}")
            if r.get("route_reasons"):
                st.write("**Guardrails:** " + "; ".join(r["route_reasons"]))
            steps = r.get("steps") or []
            if steps:
                st.dataframe(pd.DataFrame([
                    {"шаг": s["step_no"], "инструмент": s["tool"], "ok": "✅" if s["ok"] else "❌",
                     "аргументы": json.dumps({k: v for k, v in s["arguments"].items() if k != "reason"}, ensure_ascii=False),
                     "решение модели": s.get("decision") or ""}
                    for s in steps
                ]), hide_index=True, use_container_width=True)
    md = next(REPORTS_DIR.rglob(f"{name}.md"), REPORTS_DIR / f"{name}.md")
    if md.exists():
        st.download_button("⬇️ Скачать отчёт (Markdown)", md.read_bytes(), file_name=md.name, mime="text/markdown")
    with st.expander("Конфигурация прогона"):
        st.json(reports[name]["config"])


def page_metrics(store) -> None:
    st.subheader("📏 Метрики агента")
    live, evaluation = st.tabs(["Живые метрики (реальные обращения)", "Оценка на тестовом наборе"])
    with live:
        _live(store)
    with evaluation:
        _evaluation()
    with st.expander("Как считаются метрики"):
        st.markdown(DEFINITIONS)
