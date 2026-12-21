"""Markdown-отчёт по прогону оценки."""

from __future__ import annotations

from typing import Any


def _pct(value: float | None) -> str:
    return "—" if value is None else f"{value:.0%}"


def _num(value: Any, unit: str = "") -> str:
    return "—" if value is None else f"{value}{unit}"


def _clarification_line(c: dict | None) -> str:
    if not c:
        return "| Доля полезных уточняющих вопросов | — (вопросы не сохранялись) |"
    return (
        f"| Доля полезных уточняющих вопросов | {_pct(c['useful_rate'])} "
        f"({c['useful_questions']} из {c['questions_total']}; покрытие недостающих сведений "
        f"{_pct(c['coverage'])}, спросили в {_pct(c['asked_when_needed'])} нужных случаев, "
        f"лишних вопросов {c['unnecessary_questions']}) |"
    )


def render_markdown(payload: dict[str, Any]) -> str:
    cfg, m, rows = payload["config"], payload["metrics"], payload["results"]
    tc, lat, tok, cost = m["tool_calling"], m["latency_s"], m["tokens"], m["cost"]
    lines = [
        f"# Оценка CivicFlow — {payload['generated_at']}",
        "",
        f"Агент: **{cfg['agent_effective']}** · анализ текста: **{cfg['extractor']}** · модель: "
        f"`{cfg['llm_model']}` · кейсов: {m['cases']} ({len(cfg['cases'])} × {cfg['repeat']}) · "
        f"коммит `{cfg['git_commit']}` · {payload['duration_s']} с",
        "",
        "## Ключевые метрики",
        "",
        "| Метрика | Значение | Как считается |",
        "|---|---|---|",
        f"| **Task success** | **{_pct(m['task_success'])}** | без техошибки + верное ведомство + верная срочность |",
        f"| **Tool calling** | **{_pct(tc['correct_calls_rate'])}** | вызовы агента без ошибки (имя, аргументы, выполнение), всего {tc['calls_total']} |",
        f"| Соблюдение протокола | {_pct(tc['protocol_compliance'])} | analyze_text первым → validate_route → finish |",
        f"| Шагов на задачу | {_num(tc['avg_steps_per_task'])} | |",
        f"| **Latency p50 / p95** | **{_num(lat['p50'], ' с')} / {_num(lat['p95'], ' с')}** | время POST /analyze (весь агентный цикл); max {_num(lat['max'], ' с')} |",
        f"| Шаг LLM p50 / p95 | {_num(lat['llm_step_p50_ms'], ' мс')} / {_num(lat['llm_step_p95_ms'], ' мс')} | один ответ модели агента |",
        f"| Токены input / output / cached | {tok['input']} / {tok['output']} / {tok['cached']} | агент + анализ текста; в среднем {tok['per_task_avg']} на задачу |",
        f"| Стоимость успешной задачи | {_num(cost['per_successful_task'])} | всего {_num(cost['total'])}; цены за 1M: {cost['currency_per_1m'] or 'не заданы'} |",
        f"| Argument accuracy | {_pct(m['argument_accuracy']['rate'])} | валидные и взятые из результатов инструментов, вызовов с аргументами: {m['argument_accuracy']['calls_with_arguments']} |",
        "",
        "## Метрики ТЗ (п. 7.3)",
        "",
        "| Метрика | Значение |",
        "|---|---|",
        f"| Accuracy ведомства | {_pct(m['routing_accuracy'])} |",
        f"| Recall срочных | {_pct(m['urgent_recall'])} |",
        f"| Ложные эскалации | {_pct(m['urgent_false_alarm_rate'])} |",
        f"| Дубли precision / recall | {_pct(m['duplicates']['precision'])} / {_pct(m['duplicates']['recall'])} "
        f"(эталонных пар {m['duplicates']['expected_pairs']}, найдено {m['duplicates']['predicted_pairs']}) |",
        _clarification_line(m.get("clarification")),
        f"| Доля технических ошибок | {_pct(m['technical_error_rate'])} |",
        "",
        "## Успех по категориям",
        "",
        "| Категория | Task success |",
        "|---|---|",
        *[f"| {k} | {_pct(v)} |" for k, v in m["success_by_category"].items()],
        "",
        "## Неудачные кейсы",
        "",
    ]
    failed = [r for r in rows if not r["checks"]["success"]]
    if not failed:
        lines.append("Нет.")
    for r in failed:
        ch = r["checks"]
        why = []
        if not ch["technical_ok"]:
            why.append(f"техошибка {r.get('error_code') or r.get('http_status')}")
        if ch["technical_ok"] and not ch["routing_ok"]:
            why.append(f"ведомство {r.get('department') or 'не назначено'}, ожидалось {r['expected'].get('department')}")
        if ch["technical_ok"] and not ch["urgency_ok"]:
            why.append("пропущена срочность" if ch.get("expected_urgent") else "ложная эскалация")
        tools = " → ".join(s["tool"] + ("✗" if not s["ok"] else "") for s in r.get("steps", []))
        lines += [
            f"### {r['case_id']} ({r['category']}, прогон {r['run']}): {'; '.join(why)}",
            f"- Текст: «{r['text'][:200]}»",
            f"- Ожидание: темы {r['expected'].get('topics')}, срочность {r['expected'].get('urgency')}, "
            f"ведомство {r['expected'].get('department')}",
            f"- Факт: статус {r.get('status')}, темы {r.get('topics')}, срочность {r.get('urgency')}, "
            f"ведомство {r.get('department_name')}, уверенность {r.get('confidence')}",
            f"- Причины guardrails: {r.get('route_reasons') or '—'}",
            f"- Шаги агента: {tools or '—'}",
            "",
        ]
    lines += ["## Конфигурация", "", "```", *[f"{k}: {v}" for k, v in cfg.items() if k != "cases"], "```", ""]
    return "\n".join(lines)
