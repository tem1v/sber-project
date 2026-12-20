"""Оценка качества CivicFlow на тестовом наборе.

    python -m app.evaluation                              # весь набор, настройки из .env
    python -m app.evaluation --agent rule_based --extractor rule_based   # базовая линия без LLM
    python -m app.evaluation --agent llm --extractor llm --per-category 2  # дёшево: по 2 кейса на категорию
    python -m app.evaluation --cases case-01,case-18 --repeat 3           # латентность на повторах
    python -m app.evaluation --price-input 200 --price-output 200         # стоимость, ₽ за 1M токенов

Результат: evaluation/reports/<время>_<агент>-<экстрактор>.json и .md
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

REPORTS_DIR = Path(__file__).resolve().parents[2] / "evaluation" / "reports"


def _args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="python -m app.evaluation", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--agent", choices=["llm", "rule_based"], help="AGENT_MODE (по умолчанию из .env)")
    p.add_argument("--extractor", choices=["llm", "rule_based"], help="EXTRACTOR (по умолчанию из .env)")
    p.add_argument("--cases", help="Список id через запятую")
    p.add_argument("--per-category", type=int, help="Брать по N кейсов каждой категории (+ исходные для повторов)")
    p.add_argument("--repeat", type=int, default=1, help="Сколько раз прогнать набор (для латентности)")
    p.add_argument("--price-input", type=float, default=0.0, help="Цена 1M входных токенов")
    p.add_argument("--price-output", type=float, default=0.0, help="Цена 1M выходных токенов")
    p.add_argument("--price-cached", type=float, help="Цена 1M кэшированных входных токенов")
    p.add_argument("--label", help="Метка отчёта")
    p.add_argument("--out", type=Path, default=REPORTS_DIR)
    return p.parse_args(argv)


def _git_commit() -> str | None:
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True,
                              check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def main(argv: list[str] | None = None) -> int:
    args = _args(argv)
    if args.agent:
        os.environ["AGENT_MODE"] = args.agent
    if args.extractor:
        os.environ["EXTRACTOR"] = args.extractor
    # Антифлуд и лимиты не должны влиять на оценку.
    os.environ.setdefault("CITIZEN_MAX_REQUESTS", "1000")
    logging.basicConfig(level=logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("civicflow.api").setLevel(logging.WARNING)

    from app.core.config import get_settings

    get_settings.cache_clear()
    settings = get_settings()

    from app.agent.agent import PROMPT_VERSION as AGENT_PROMPT
    from app.agent.base import build_agent
    from app.ai.prompts import PROMPT_VERSION as EXTRACTION_PROMPT
    from app.evaluation.dataset import load_dataset
    from app.evaluation.metrics import compute
    from app.evaluation.report import render_markdown
    from app.evaluation.runner import run_cases

    dataset = load_dataset()
    cases = dataset.select(ids=args.cases.split(",") if args.cases else None, per_category=args.per_category)
    if not cases:
        print("Нет кейсов для прогона", file=sys.stderr)
        return 2
    agent_name = build_agent(settings.agent_mode).name
    llm_used = settings.resolved_provider() != "mock" and (agent_name == "llm" or settings.extractor == "llm")
    config = {
        "agent_mode_requested": settings.agent_mode,
        "agent_effective": agent_name,
        "extractor": settings.extractor,
        "llm_provider": settings.resolved_provider(),
        "llm_model": (settings.openai_model if settings.resolved_provider() == "openai" else settings.llm_model)
        if llm_used else "heuristic",
        "agent_prompt_version": AGENT_PROMPT,
        "extraction_prompt_version": EXTRACTION_PROMPT,
        "temperature": settings.llm_temperature,
        "agent_max_steps": settings.agent_max_steps,
        "agent_timeout_s": settings.agent_timeout_s,
        "confidence_threshold": settings.confidence_threshold,
        "dataset_version": dataset.version,
        "cases": [c.id for c in cases],
        "repeat": args.repeat,
        "git_commit": _git_commit(),
    }
    print(f"Прогон: {len(cases)} кейсов × {args.repeat}, агент={agent_name}, анализ={settings.extractor}, "
          f"модель={config['llm_model']}", flush=True)

    started = time.perf_counter()
    rows = []
    for run_no in range(1, args.repeat + 1):
        rows += run_cases(cases, run_no=run_no)
        print(f"  прогон {run_no}/{args.repeat} готов ({time.perf_counter() - started:.0f} с)", flush=True)
    accepted = {c.id: c.accepted_departments for c in cases}
    prices = {k: v for k, v in {"input": args.price_input, "output": args.price_output,
                                "cached": args.price_cached}.items() if v}
    metrics = compute(rows, accepted, prices)

    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    label = args.label or f"{agent_name}-{settings.extractor}"
    args.out.mkdir(parents=True, exist_ok=True)
    base = args.out / f"{stamp}_{label}"
    payload = {"generated_at": stamp, "config": config, "metrics": metrics, "results": rows,
               "duration_s": round(time.perf_counter() - started, 1)}
    base.with_suffix(".json").write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    base.with_suffix(".md").write_text(render_markdown(payload), encoding="utf-8")

    m = metrics
    print(f"\nTask success: {m['task_success']:.0%} | Tool calling: {m['tool_calling']['correct_calls_rate']} | "
          f"Latency p50/p95: {m['latency_s']['p50']}/{m['latency_s']['p95']} с")
    print(f"Отчёт: {base.with_suffix('.md')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
