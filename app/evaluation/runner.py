"""Прогон тестового набора через настоящий API (агент + инструменты + guardrails + БД).

Каждый прогон — отдельная чистая SQLite-БД со справочниками; обращения создаются по порядку,
чтобы повторные находили исходные. Для каждого кейса сохраняются статус, маршрут, трассировка,
токены и время — из этого считаются метрики (metrics.py).
"""

from __future__ import annotations

import shutil
import tempfile
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.core.taxonomy import utcnow
from app.db.base import Base
from app.db.seed import seed_reference_data
from app.db.session import get_db, make_engine
from app.evaluation.dataset import Case
from app.evaluation.metrics import argument_checks
from app.main import create_app


def _usage(step: dict) -> tuple[dict, dict]:
    usage = step.get("token_usage") or {}
    return usage.get("agent") or {}, usage.get("tool") or {}


def run_cases(cases: list[Case], *, run_no: int = 1) -> list[dict[str, Any]]:
    tmp = Path(tempfile.mkdtemp(prefix="civicflow-eval-"))
    engine = make_engine(f"sqlite:///{tmp / 'eval.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as session:
        seed_reference_data(session)
        session.commit()

    app = create_app()

    def _db():
        with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _db
    results: list[dict[str, Any]] = []
    request_to_case: dict[int, str] = {}
    base_time = utcnow() - timedelta(minutes=len(cases) + 1)

    with TestClient(app, raise_server_exceptions=False) as client:
        departments = {d["id"]: d["code"] for d in client.get(
            "/api/v1/departments", params={"include_inactive": True}).json()}
        for n, case in enumerate(cases):
            row: dict[str, Any] = {
                "run": run_no, "case_id": case.id, "category": case.category, "text": case.text,
                "expected": case.expected,
            }
            created = client.post(
                "/api/v1/requests",
                json={"raw_text": case.text, "source_channel": "web",
                      "received_at": (base_time + timedelta(minutes=n)).isoformat()},
            )
            if created.status_code != 201:
                # Некорректный ввод (например, пустой текст) отклонён валидацией — это контролируемый исход.
                row.update(http_status=created.status_code, error_code=created.json().get("code"),
                           rejected_by_validation=created.status_code == 422, latency_s=None, steps=[],
                           clarifying_questions=[])
                results.append(row)
                continue
            rid = created.json()["id"]
            request_to_case[rid] = case.id

            started = time.perf_counter()
            analyzed = client.post(f"/api/v1/requests/{rid}/analyze")
            row["latency_s"] = round(time.perf_counter() - started, 3)
            row["http_status"] = analyzed.status_code
            row["error_code"] = None if analyzed.status_code == 200 else analyzed.json().get("code")
            row["rejected_by_validation"] = False

            detail = client.get(f"/api/v1/requests/{rid}").json()
            req = detail["request"]
            extracted = (detail.get("analysis") or {}).get("extracted") or {}
            row.update(
                request_id=rid,
                status=req["status"],
                department=departments.get(req["department_id"]),
                department_name=req.get("department_name"),
                topics=[t.get("name") for t in extracted.get("topics") or []],
                address=(extracted.get("address") or {}).get("raw"),
                urgency=(extracted.get("urgency") or {}).get("level"),
                confidence=extracted.get("overall_confidence"),
                model_version=(detail.get("analysis") or {}).get("model_version"),
                route_reasons=(detail.get("route_check") or {}).get("reasons") or [],
                duplicate_links=[link["related_request_id"] for link in detail.get("similar") or []],
                clarifying_questions=list(extracted.get("clarifying_questions") or []),
                missing_information=list(extracted.get("missing_information") or []),
            )
            runs = client.get(f"/api/v1/requests/{rid}/trace").json()["runs"]
            run = runs[-1] if runs else {}
            row["agent_mode"] = run.get("agent_mode")
            row["run_error"] = run.get("error")
            steps = run.get("steps") or []
            # Последний шаг validate_route без решения модели — финальная проверка backend (system).
            agent_steps = steps[:-1] if steps and steps[-1]["decision"] == "Финальная проверка backend (guardrails)" else steps
            row["steps"] = [
                {
                    "step_no": s["step_no"], "tool": s["tool_name"], "ok": s["error"] is None,
                    "error": s["error"], "arguments": s["arguments"], "decision": s["decision"],
                    "duration_ms": s["duration_ms"],
                    "agent_usage": _usage(s)[0], "tool_usage": _usage(s)[1],
                }
                for s in agent_steps
            ]
            row["arguments_check"] = argument_checks(agent_steps)
            results.append(row)

    # Связи-дубли: id обращений → id кейсов (после прогона, когда известны все id).
    for row in results:
        row["duplicate_cases"] = sorted({request_to_case[r] for r in row.get("duplicate_links", []) if r in request_to_case})
    engine.dispose()
    shutil.rmtree(tmp, ignore_errors=True)
    return results
