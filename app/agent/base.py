"""Интерфейс агента: LLMAgent (модель выбирает инструменты) и RuleBasedAgent (заглушка)."""

import logging
from typing import TYPE_CHECKING, Protocol

from app.agent.state import AgentState

if TYPE_CHECKING:
    from app.agent.tools_registry import ToolRegistry


class AgentError(RuntimeError):
    """Агент не смог завершить работу."""


class AgentUnavailableError(AgentError):
    """Внешняя модель (LLM) недоступна: таймаут, 5xx, нет ключа и т.п."""


class Agent(Protocol):
    name: str

    def run(self, state: AgentState, tools: "ToolRegistry") -> AgentState:
        """Цикл: состояние → выбор инструмента → tools.call(...) → новое решение.

        Инструменты сами записывают результат в state и в трассировку.
        Описание инструментов для LLM (JSON Schema) — tools.specs().
        """
        ...


log = logging.getLogger(__name__)


def build_agent(mode: str) -> Agent:
    from app.agent.rule_based_agent import RuleBasedAgent

    if mode == "rule_based":
        return RuleBasedAgent()
    if mode == "llm":
        from app.agent.agent import LLMAgent
        from app.core.config import get_settings

        settings = get_settings()
        if settings.resolved_provider() == "mock":
            # Без ключа демо не должно падать: агент-заглушка, причина — в логе.
            log.warning("AGENT_MODE=llm, но LLM не настроена (%s) — используется rule_based", settings.degradation_reason())
            return RuleBasedAgent()
        return LLMAgent()
    raise ValueError(f"Неизвестный режим агента: {mode}")
