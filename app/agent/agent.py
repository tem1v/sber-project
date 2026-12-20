"""Агент на LLM: модель на каждом шаге сама выбирает следующий инструмент (ТЗ п. 3, 6.2).

Цикл: состояние → модель выбирает инструмент (function calling) → ToolRegistry выполняет
его, пишет результат в state и трассировку → результат возвращается модели → следующее решение.

Защиты:
* лимит шагов и таймаут — в ToolRegistry (AGENT_MAX_STEPS, AGENT_TIMEOUT_S); при срабатывании
  агент останавливается, а backend отправляет карточку на ручную проверку;
* ошибки инструментов и некорректные аргументы возвращаются модели, она может исправиться;
* модель, отвечающая текстом без вызова инструмента, получает напоминание (не больше 2 раз);
* после агента backend всё равно повторно запускает validate_route (`_final_check`);
* ни один инструмент ничего не регистрирует и не отправляет.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from app.agent.base import AgentError, AgentUnavailableError
from app.agent.llm import AgentLLM, ToolCall, build_agent_llm
from app.agent.state import AgentState
from app.agent.tools_registry import AgentStepLimitError, AgentTimeoutError, ToolRegistry, ToolResult
from app.ai.llm_service import LLMError
from app.core.config import get_settings

log = logging.getLogger(__name__)

PROMPT_VERSION = "civicflow.agent.v1"
MAX_NUDGES = 2
RESULT_CHARS = 2500

SYSTEM_PROMPT = """Ты — агент маршрутизации обращений граждан в районной администрации.
Твоя задача — подготовить карточку обращения для сотрудника, вызывая инструменты по одному.
После каждого вызова ты получаешь результат и сам решаешь, какой инструмент нужен дальше.

Правила:
1. Первый шаг — analyze_text. Опирайся только на его результат, ничего не выдумывай.
2. Если тема определена — найди похожие обращения (search_similar) и ведомство (find_department).
   Если тем несколько и ведомство не нашлось по первой — можно вызвать find_department с topic
   другой темы из анализа.
3. Всегда вызывай validate_route перед завершением. Его decision — главный сигнал:
   escalate — срочно, сразу считай срок (calculate_deadline) и завершай;
   clarify — не хватает сведений, срок не нужен, завершай;
   needs_review / ok — если ведомство выбрано, посчитай срок, затем завершай.
4. Аргументы бери только из результатов инструментов (id ведомств, rule_id, темы). Не передавай
   лишних полей. Если инструмент вернул ошибку — исправь аргументы или выбери другой шаг.
5. Ты ничего не регистрируешь и не отправляешь гражданину: решение принимает сотрудник.
6. Заверши работу вызовом finish с кратким итогом (1–2 предложения). Не больше {max_steps} шагов.
В поле reason каждого вызова коротко пиши, зачем он нужен."""


def _compact(name: str, result: ToolResult) -> str:
    """Результат инструмента для модели — коротко и без лишних полей."""
    if not result.ok:
        return json.dumps({"ok": False, "error": result.error}, ensure_ascii=False)[:RESULT_CHARS]
    data: Any = result.data
    if name == "analyze_text" and isinstance(data, dict):
        data = {
            "summary": data.get("summary"),
            "address": (data.get("address") or {}).get("raw"),
            "topics": [{"name": t.get("name"), "subtopic": t.get("subtopic")} for t in data.get("topics") or []],
            "urgency": (data.get("urgency") or {}).get("level"),
            "risk_signals": (data.get("urgency") or {}).get("risk_signals"),
            "missing_information": data.get("missing_information"),
            "overall_confidence": data.get("overall_confidence"),
        }
    elif name == "search_similar" and isinstance(data, list):
        data = [{"request_id": s.get("request_id"), "similarity": s.get("similarity")} for s in data]
    elif name == "find_department" and isinstance(data, dict):
        data = {
            "candidates": [
                {k: c.get(k) for k in ("department_id", "department_name", "rule_id", "topic", "deadline_days")}
                for c in data.get("candidates") or []
            ],
            "chosen_department_id": (data.get("chosen") or {}).get("department_id"),
        }
    return json.dumps({"ok": True, "result": data}, ensure_ascii=False, default=str)[:RESULT_CHARS]


def _task_message(state: AgentState) -> str:
    return (
        f"Обращение #{state.request_id}. Канал: {state.channel}. Поступило: {state.received_at:%d.%m.%Y %H:%M}.\n"
        f"Текст обращения:\n«{state.text}»\n\nНачни с первого шага."
    )


class LLMAgent:
    name = "llm"

    def __init__(self, llm: AgentLLM | None = None) -> None:
        self._llm = llm

    @property
    def llm(self) -> AgentLLM:
        if self._llm is None:
            try:
                self._llm = build_agent_llm(get_settings())
            except LLMError as exc:
                raise AgentUnavailableError(f"LLM агента не настроена: {exc}") from exc
        return self._llm

    def run(self, state: AgentState, tools: ToolRegistry) -> AgentState:
        llm = self.llm
        specs = tools.specs()
        max_steps = tools.settings.agent_max_steps
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": SYSTEM_PROMPT.format(max_steps=max_steps)},
            {"role": "user", "content": _task_message(state)},
        ]
        nudges = 0
        try:
            while not state.finished:
                try:
                    reply = llm.chat(messages, specs)
                except LLMError as exc:
                    raise AgentUnavailableError(f"Модель агента недоступна: {exc}") from exc
                messages.append(reply.assistant_message)

                if not reply.tool_calls:
                    nudges += 1
                    state.history.append(f"model:text-without-tool#{nudges}")
                    if nudges > MAX_NUDGES:
                        break
                    messages.append(
                        {"role": "user", "content": "Вызови один из инструментов (или finish, если всё готово)."}
                    )
                    continue

                usage = reply.usage() | {"mode": llm.mode, "prompt_version": PROMPT_VERSION}
                for i, call in enumerate(reply.tool_calls):
                    result = self._execute(tools, call, reply.content, usage if i == 0 else None)
                    messages.append(llm.tool_result_message(call, _compact(call.name, result)))
                    if state.finished:
                        break
        except (AgentStepLimitError, AgentTimeoutError) as exc:
            # Зацикливание/долгий запуск: останавливаемся, backend отправит карточку на ручную проверку.
            log.warning("LLM-агент остановлен для обращения %s: %s", state.request_id, exc)
            state.history.append(f"stopped:{type(exc).__name__}")
            state.finish_reason = f"Агент остановлен: {exc}. Требуется ручная проверка."

        if state.analysis is None:
            raise AgentError("Модель не выполнила анализ текста (analyze_text)")
        return state

    @staticmethod
    def _execute(tools: ToolRegistry, call: ToolCall, content: str, usage: dict | None) -> ToolResult:
        decision = (content or "").strip()[:500] or None
        if call.arguments is None:
            # Сломанный JSON аргументов — фиксируем как некорректный вызов, модель получит ошибку.
            return tools.call(
                call.name, {"__unparsed__": call.raw_arguments[:500]}, decision=decision, token_usage=usage
            )
        return tools.call(call.name, call.arguments, decision=decision, token_usage=usage)
