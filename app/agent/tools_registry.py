"""Реестр инструментов: валидация аргументов, лимиты шагов/времени и трассировка каждого вызова."""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ValidationError
from pydantic_core import to_jsonable_python
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.agent.base import AgentError, AgentUnavailableError
from app.agent.state import AgentState
from app.core.config import Settings
from app.db.models import AgentRun, AgentTrace

log = logging.getLogger(__name__)


class AgentStepLimitError(AgentError):
    pass


class AgentTimeoutError(AgentError):
    pass


@dataclass
class ToolContext:
    db: Session
    settings: Settings
    state: AgentState
    # Инструмент может сообщить расход токенов своих вызовов LLM (например, analyze_text).
    token_usage: dict[str, Any] | None = None


@dataclass
class Tool:
    name: str
    description: str
    args_model: type[BaseModel]
    func: Callable[[ToolContext, Any], Any]


class ToolResult(BaseModel):
    ok: bool
    data: Any = None
    error: str | None = None


class ToolRegistry:
    def __init__(
        self, db: Session, run: AgentRun, state: AgentState, settings: Settings, tools: list[Tool]
    ) -> None:
        self.db = db
        self.run = run
        self.state = state
        self.settings = settings
        self._tools = {t.name: t for t in tools}
        self._ctx = ToolContext(db=db, settings=settings, state=state)
        self._started = time.monotonic()
        self.steps = 0
        self.agent_steps = 0

    @property
    def names(self) -> list[str]:
        return list(self._tools)

    def specs(self) -> list[dict[str, Any]]:
        """Описание инструментов в формате function calling (для LLM)."""
        return [
            {"name": t.name, "description": t.description, "parameters": t.args_model.model_json_schema()}
            for t in self._tools.values()
        ]

    def _check_limits(self) -> None:
        if self.agent_steps >= self.settings.agent_max_steps:
            raise AgentStepLimitError(f"Превышен лимит шагов агента ({self.settings.agent_max_steps})")
        if time.monotonic() - self._started > self.settings.agent_timeout_s:
            raise AgentTimeoutError(f"Превышено время работы агента ({self.settings.agent_timeout_s} с)")

    def call(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        decision: str | None = None,
        token_usage: dict[str, Any] | None = None,
        system: bool = False,
    ) -> ToolResult:
        """Выполнить инструмент. system=True — служебный вызов backend (не считается в лимит агента)."""
        if not system:
            self._check_limits()
            self.agent_steps += 1
        self.steps += 1
        arguments = arguments or {}
        if decision is None and isinstance(arguments.get("reason"), str):
            decision = arguments["reason"]
        started = time.perf_counter()
        tool = self._tools.get(name)
        self._ctx.state = self.state
        self._ctx.token_usage = None
        fatal: AgentUnavailableError | None = None
        try:
            if tool is None:
                raise LookupError(f"Неизвестный инструмент: {name}. Доступны: {', '.join(self._tools)}")
            args = tool.args_model.model_validate(arguments)
            result = ToolResult(ok=True, data=to_jsonable_python(tool.func(self._ctx, args)))
        except SQLAlchemyError:
            raise
        except AgentUnavailableError as exc:  # модель недоступна — фиксируем шаг и прерываем запуск
            fatal = exc
            result = ToolResult(ok=False, error=str(exc))
        except ValidationError as exc:
            result = ToolResult(ok=False, error=f"Некорректные аргументы: {exc.errors(include_url=False)}")
        except Exception as exc:  # ошибка инструмента возвращается агенту, а не роняет запуск
            log.warning("tool %s failed: %s", name, exc)
            result = ToolResult(ok=False, error=str(exc))
        duration_ms = int((time.perf_counter() - started) * 1000)

        self.db.add(
            AgentTrace(
                agent_run_id=self.run.id,
                step_no=self.steps,
                tool_name=name,
                arguments_json=to_jsonable_python(arguments),
                result_json=result.data if result.ok else None,
                decision=decision,
                error=result.error,
                duration_ms=duration_ms,
                token_usage=_merge_usage(token_usage, self._ctx.token_usage),
            )
        )
        self.db.flush()
        self.state.history.append(f"{self.steps}:{name}:{'ok' if result.ok else 'error'}")
        if fatal is not None:
            raise fatal
        return result


def _merge_usage(*parts: dict[str, Any] | None) -> dict[str, Any] | None:
    """Склеить расход токенов агента и инструмента: {"agent": {...}, "tool": {...}}."""
    agent, tool = parts
    if not agent and not tool:
        return None
    merged: dict[str, Any] = {}
    if agent:
        merged["agent"] = agent
    if tool:
        merged["tool"] = tool
    return merged
