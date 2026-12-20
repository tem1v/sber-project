"""Живые метрики агента: GET /api/v1/analytics/agent."""

from app.agent.agent import LLMAgent
from tests.conftest import NORMAL, URGENT
from tests.test_llm_agent import PolicyLLM, smart_policy


def test_empty(client):
    m = client.get("/api/v1/analytics/agent").json()
    assert m["runs"]["total"] == 0 and m["task_success"]["rate"] is None
    assert m["latency"]["run_p50_s"] is None


def test_metrics_from_real_runs(client, analyzed, override_agent):
    override_agent(LLMAgent(llm=PolicyLLM(smart_policy)))
    a = analyzed(NORMAL)["request_id"]
    b = analyzed(URGENT)["request_id"]
    c = analyzed("Во дворе дома 5 по улице Ленина не горит фонарь")["request_id"]

    m = client.get("/api/v1/analytics/agent").json()
    assert m["runs"] == {"total": 3, "succeeded": 3, "failed": 0, "by_mode": {"llm": 3}}
    assert m["task_success"]["judged"] == 0 and m["task_success"]["awaiting_review"] == 3

    client.post(f"/api/v1/requests/{a}/review", json={"decision": "accept"})       # принято как есть
    client.post(f"/api/v1/requests/{b}/review", json={"decision": "escalate"})     # согласие с эскалацией
    client.post(f"/api/v1/requests/{c}/review",                                   # исправлено
                json={"decision": "correct", "corrected_fields": {"priority": "high"}})

    m = client.get("/api/v1/analytics/agent", params={"price_input": 100, "price_output": 200}).json()
    assert m["task_success"] == {"rate": round(2 / 3, 4), "successful": 2, "judged": 3, "awaiting_review": 0}
    assert m["tool_calling"]["correct_calls_rate"] == 1.0
    assert m["tool_calling"]["protocol_compliance"] == 1.0
    # финальная проверка backend не считается шагом агента
    assert m["tool_calling"]["calls_total"] == sum(
        len([s for s in r["steps"] if s["decision"] != "Финальная проверка backend (guardrails)"])
        for rid in (a, b, c) for r in client.get(f"/api/v1/requests/{rid}/trace").json()["runs"]
    )
    assert m["argument_accuracy"]["rate"] == 1.0 and m["argument_accuracy"]["calls_with_arguments"] > 0
    assert m["latency"]["run_p50_s"] is not None and m["latency"]["llm_step_p95_ms"] == 5
    assert m["tokens"]["agent_input"] > 0 and m["tokens"]["cached"] > 0
    assert m["cost"]["total"] > 0 and m["cost"]["per_successful_task"] > 0

    only_rule = client.get("/api/v1/analytics/agent", params={"agent_mode": "rule_based"}).json()
    assert only_rule["runs"]["total"] == 0


def test_failed_run_counts_as_failure(client, create, override_agent):
    class Down:
        mode = "tools"

        def chat(self, messages, tools):
            from app.ai.llm_service import LLMUnavailableError

            raise LLMUnavailableError("down")

    override_agent(LLMAgent(llm=Down()))
    rid = create(NORMAL)["id"]
    client.post(f"/api/v1/requests/{rid}/analyze")
    m = client.get("/api/v1/analytics/agent").json()
    assert m["runs"]["failed"] == 1
    assert m["task_success"] == {"rate": 0.0, "successful": 0, "judged": 1, "awaiting_review": 0}
