"""LLM-агент: модель сама выбирает инструменты (подменена скриптовой моделью — без сети)."""

import json

import httpx
import pytest

from app.agent.agent import LLMAgent
from app.agent.llm import AgentReply, OpenAIToolsLLM, ToolCall, reply_from_json_text
from app.ai.llm_service import LLMUnavailableError
from tests.conftest import NO_ADDRESS, NORMAL, URGENT


class PolicyLLM:
    """Модель-заглушка: следующий шаг выбирает функция policy(история, результаты инструментов)."""

    mode = "tools"

    def __init__(self, policy):
        self.policy = policy
        self.calls = 0
        self.seen_results: list[dict] = []

    def chat(self, messages, tools):
        self.calls += 1
        assert {t["name"] for t in tools} >= {"analyze_text", "validate_route", "finish"}
        results = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
        self.seen_results = results
        step = self.policy(results, messages)
        if step is None:
            return AgentReply(content="Думаю…", tool_calls=[], model="fake", latency_ms=1,
                              assistant_message={"role": "assistant", "content": "Думаю…"})
        name, args, reason = step
        call = ToolCall(id=f"c{self.calls}", name=name, arguments=args, raw_arguments=json.dumps(args))
        return AgentReply(
            content=reason, tool_calls=[call], model="fake-model", latency_ms=5,
            prompt_tokens=100, completion_tokens=10, cached_tokens=40,
            assistant_message={"role": "assistant", "content": reason},
        )

    def tool_result_message(self, call, content):
        return {"role": "tool", "tool_call_id": call.id, "content": content}


def smart_policy(results, messages):
    """Ведёт себя как разумная модель: решения зависят от результатов инструментов."""
    done = [m.get("tool_call_id") for m in messages if m["role"] == "tool"]
    n = len(done)
    if n == 0:
        return "analyze_text", {"reason": "Сначала разбираю текст"}, "Начинаю с анализа"
    last = results[-1]
    analysis = results[0]["result"]
    names = [m["content"] for m in messages if m["role"] == "assistant"]
    if n == 1:
        if not analysis["topics"]:
            return "validate_route", {}, "Темы нет — проверяю и останавливаюсь"
        return "search_similar", {"limit": 3}, "Ищу дубли"
    if "Ищу дубли" in names and "Подбираю ведомство" not in names:
        return "find_department", {}, "Подбираю ведомство"
    if "Подбираю ведомство" in names and "Проверяю маршрут" not in names:
        dep = last["result"]["chosen_department_id"]
        return "validate_route", {"department_id": dep}, "Проверяю маршрут"
    if "Проверяю маршрут" in names or "Темы нет — проверяю и останавливаюсь" in names:
        decision = last["result"]["decision"] if last.get("ok") and "decision" in last.get("result", {}) else None
        if decision in ("escalate", "ok", "needs_review") and "Считаю срок" not in names:
            return "calculate_deadline", {}, "Считаю срок"
        return "finish", {"reason": f"Готово, проверка: {decision}"}, "Завершаю"
    return "finish", {"reason": "Готово"}, "Завершаю"


@pytest.fixture
def use_llm_agent(override_agent):
    def _use(policy):
        llm = PolicyLLM(policy)
        override_agent(LLMAgent(llm=llm))
        return llm

    return _use


def _trace(client, rid):
    return client.get(f"/api/v1/requests/{rid}/trace").json()["runs"][-1]


def test_model_chooses_tools_and_sees_results(client, analyzed, use_llm_agent):
    llm = use_llm_agent(smart_policy)
    res = analyzed(NORMAL)
    assert res["run_status"] == "succeeded" and res["status"] == "needs_review"

    run = _trace(client, res["request_id"])
    assert run["agent_mode"] == "llm"
    tools = [s["tool_name"] for s in run["steps"]]
    assert tools[:6] == ["analyze_text", "search_similar", "find_department", "validate_route",
                         "calculate_deadline", "finish"]
    assert tools[-1] == "validate_route"  # финальная проверка backend
    first = run["steps"][0]
    assert first["decision"] == "Начинаю с анализа"
    assert first["token_usage"]["agent"]["prompt_tokens"] == 100
    assert first["token_usage"]["agent"]["cached_tokens"] == 40
    # модель получила результаты: ведомство из find_department передано в validate_route
    validate = next(s for s in run["steps"] if s["tool_name"] == "validate_route")
    assert validate["arguments"]["department_id"] == client.get(
        f"/api/v1/requests/{res['request_id']}").json()["request"]["department_id"]
    assert llm.seen_results[0]["result"]["topics"][0]["name"] == "ЖКХ"


def test_model_adapts_plan_for_text_without_topic(client, analyzed, use_llm_agent):
    use_llm_agent(smart_policy)
    res = analyzed("Помогите разобраться")
    tools = [s["tool_name"] for s in _trace(client, res["request_id"])["steps"]]
    assert "find_department" not in tools and "search_similar" not in tools  # другой план
    assert res["status"] == "needs_clarification"


def test_urgent_is_escalated(client, analyzed, use_llm_agent):
    use_llm_agent(smart_policy)
    res = analyzed(URGENT)
    assert res["status"] == "urgent_escalation"
    detail = client.get(f"/api/v1/requests/{res['request_id']}").json()
    assert detail["deadline"] is not None


def test_bad_arguments_returned_to_model(client, analyzed, use_llm_agent):
    def policy(results, messages):
        n = len(results)
        if n == 0:
            return "analyze_text", {"hacker": 1}, "аргументы с мусором"
        if n == 1:
            assert results[0]["ok"] is False and "Некорректные аргументы" in results[0]["error"]
            return "analyze_text", {}, "исправляюсь"
        if n == 2:
            return "no_such_tool", {}, "несуществующий"
        if n == 3:
            assert "Неизвестный инструмент" in results[3 - 1]["error"]
            return "finish", {"reason": "рано"}, "пробую завершить без проверки"
        if n == 4:
            assert "validate_route" in results[-1]["error"]
            return "validate_route", {}, "проверяю"
        return "finish", {"reason": "готово"}, "завершаю"

    use_llm_agent(policy)
    res = analyzed(NORMAL)
    steps = _trace(client, res["request_id"])["steps"]
    errors = [s["tool_name"] for s in steps if s["error"]]
    assert errors == ["analyze_text", "no_such_tool", "finish"]
    assert res["run_status"] == "succeeded"


def test_unparsed_arguments_are_an_error(client, analyzed, override_agent):
    class Broken(PolicyLLM):
        def chat(self, messages, tools):
            reply = super().chat(messages, tools)
            if self.calls == 1:
                reply.tool_calls[0].arguments = None
                reply.tool_calls[0].raw_arguments = "{oops"
            return reply

    script = [("analyze_text", {}, "сломанный JSON"), ("analyze_text", {}, "повтор"),
              ("validate_route", {}, "проверка"), ("finish", {"reason": "готово"}, "конец")]
    override_agent(LLMAgent(llm=Broken(lambda results, messages: script[len(results)])))
    res = analyzed(NORMAL)
    steps = _trace(client, res["request_id"])["steps"]
    assert steps[0]["error"] and "__unparsed__" in json.dumps(steps[0]["arguments"])
    assert steps[1]["error"] is None and res["run_status"] == "succeeded"


def test_loop_is_stopped_and_sent_to_review(client, analyzed, use_llm_agent):
    def looping(results, messages):
        return ("analyze_text", {}, "анализ") if not results else ("search_similar", {}, "ещё раз ищу")

    use_llm_agent(looping)
    res = analyzed(NORMAL)
    run = _trace(client, res["request_id"])
    assert res["run_status"] == "succeeded"
    assert res["status"] in {"needs_review", "needs_clarification"}  # не зарегистрировано, ручная проверка
    agent_steps = [s for s in run["steps"]][:-1]  # последний — финальная проверка backend
    assert len(agent_steps) == 12


def test_model_never_calls_tools(client, create, use_llm_agent):
    use_llm_agent(lambda results, messages: None)
    rid = create(NORMAL)["id"]
    r = client.post(f"/api/v1/requests/{rid}/analyze")
    assert r.status_code == 500 and r.json()["code"] == "AGENT_FAILED"
    assert client.get(f"/api/v1/requests/{rid}").json()["request"]["status"] == "failed"


def test_llm_unavailable(client, create, override_agent):
    class Down:
        mode = "tools"

        def chat(self, messages, tools):
            raise LLMUnavailableError("timeout")

    override_agent(LLMAgent(llm=Down()))
    rid = create(NO_ADDRESS)["id"]
    r = client.post(f"/api/v1/requests/{rid}/analyze")
    assert r.status_code == 503 and r.json()["code"] == "LLM_UNAVAILABLE"
    assert client.get(f"/api/v1/requests/{rid}").json()["request"]["status"] == "failed"


def test_build_agent_falls_back_without_key(monkeypatch):
    from app.agent.base import build_agent
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "llm_provider", "openai")
    monkeypatch.setattr(get_settings(), "openai_api_key", None)
    assert build_agent("llm").name == "rule_based"


# ── клиент модели ────────────────────────────────────────────


def _openai_llm(handler):
    from pydantic import SecretStr

    from app.core.config import Settings

    llm = OpenAIToolsLLM(Settings(llm_provider="openai", openai_api_key=SecretStr("k"), llm_max_retries=0))
    llm._http = httpx.Client(transport=httpx.MockTransport(handler))
    return llm


def test_openai_tools_parsing():
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={
            "model": "GigaChat-x",
            "choices": [{"message": {"role": "assistant", "content": "", "tool_calls": [
                {"id": "t1", "type": "function", "function": {"name": "find_department", "arguments": "{\"topic\": \"ЖКХ\"}"}}
            ]}}],
            "usage": {"prompt_tokens": 50, "completion_tokens": 7, "prompt_tokens_details": {"cached_tokens": 20}},
        })

    llm = _openai_llm(handler)
    reply = llm.chat([{"role": "user", "content": "x"}], [{"name": "find_department", "parameters": {}}])
    assert seen["body"]["tools"][0]["function"]["name"] == "find_department"
    assert reply.tool_calls[0].arguments == {"topic": "ЖКХ"}
    assert (reply.prompt_tokens, reply.completion_tokens, reply.cached_tokens) == (50, 7, 20)
    assert reply.assistant_message["tool_calls"][0]["id"] == "t1"
    assert llm.tool_result_message(reply.tool_calls[0], "{}")["role"] == "tool"


def test_openai_falls_back_to_json_protocol():
    def handler(request):
        body = json.loads(request.content)
        if "tools" in body:
            return httpx.Response(400, json={"error": "tools are not supported"})
        assert "JSON" in body["messages"][0]["content"]
        return httpx.Response(200, json={"choices": [{"message": {
            "content": '```json\n{"tool": "analyze_text", "arguments": {}, "reason": "старт"}\n```'}}]})

    llm = _openai_llm(handler)
    reply = llm.chat([{"role": "user", "content": "x"}], [{"name": "analyze_text", "parameters": {}}])
    assert llm.mode == "json"
    assert reply.tool_calls[0].name == "analyze_text" and reply.tool_calls[0].arguments == {"reason": "старт"}
    assert llm.tool_result_message(reply.tool_calls[0], "{}")["role"] == "user"


def test_json_protocol_garbage():
    assert reply_from_json_text("не знаю") == []
    assert reply_from_json_text('{"tool": "x", "arguments": "{oops"}')[0].arguments is None


def test_rate_limit_backoff_respects_retry_after():
    import httpx

    from app.ai.llm_service import RATE_LIMIT_MAX_WAIT_S, retry_delay

    assert retry_delay(0, httpx.Response(429, headers={"Retry-After": "3"})) == 3.0
    assert retry_delay(0, httpx.Response(429, headers={"Retry-After": "600"})) == RATE_LIMIT_MAX_WAIT_S
    assert retry_delay(1, httpx.Response(429)) == 4.0  # без заголовка — экспоненциально, дольше обычного
    assert retry_delay(0, httpx.Response(503)) < 1.0
