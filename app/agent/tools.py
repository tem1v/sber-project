"""Инструменты агента. Каждый инструмент пишет результат в state и возвращает его агенту."""

from pydantic import BaseModel, ConfigDict, Field

from app.agent.base import AgentUnavailableError
from app.agent.tools_registry import Tool, ToolContext
from app.ai import get_extractor
from app.ai.schemas import Topic
from app.core.enums import UrgencyLevel
from app.core.taxonomy import canonical_topic
from app.guardrails.validators import validate_route
from app.services.deadlines import calculate_deadline
from app.services.duplicates import find_similar
from app.services.routing import find_department_candidates


class AgentArgs(BaseModel):
    """Аргументы инструмента. Лишние поля — ошибка (модель получает её и исправляется)."""

    model_config = ConfigDict(extra="forbid")

    reason: str | None = Field(None, max_length=300, description="Коротко: зачем вызываешь инструмент")


class NoArgs(AgentArgs):
    pass


class SearchSimilarArgs(AgentArgs):
    limit: int = Field(5, ge=1, le=20)


class FindDepartmentArgs(AgentArgs):
    topic: str | None = Field(None, description="Тема; по умолчанию — темы из анализа")
    subtopic: str | None = None


class ValidateRouteArgs(AgentArgs):
    department_id: int | None = Field(None, description="По умолчанию — выбранное ведомство")


class DeadlineArgs(AgentArgs):
    rule_id: int | None = Field(None, description="По умолчанию — правило выбранного ведомства")


class FinishArgs(AgentArgs):
    reason: str = Field(min_length=1, max_length=500, description="Итог: почему карточка готова для сотрудника")


def _require_analysis(ctx: ToolContext):
    if ctx.state.analysis is None:
        raise RuntimeError("Сначала вызовите analyze_text")
    return ctx.state.analysis


def analyze_text(ctx: ToolContext, _: NoArgs):
    from app.ai import pop_last_usage
    from app.ai.extraction import AnalysisError

    pop_last_usage()
    try:
        ctx.state.analysis = get_extractor(ctx.settings.extractor)(ctx.state.text)
    except AnalysisError as exc:
        if exc.code in {"llm_unavailable", "llm_auth_error", "llm_error"}:
            raise AgentUnavailableError(str(exc)) from exc
        raise
    finally:
        ctx.token_usage = pop_last_usage()
    return ctx.state.analysis


def search_similar(ctx: ToolContext, args: SearchSimilarArgs):
    analysis = ctx.state.analysis
    ctx.state.similar = find_similar(
        ctx.db,
        request_id=ctx.state.request_id,
        text=ctx.state.text,
        address=analysis.address.raw if analysis else None,
        topic=analysis.topics[0].name if analysis and analysis.topics else None,
        window_days=ctx.settings.duplicate_window_days,
        threshold=ctx.settings.duplicate_threshold,
        limit=args.limit,
    )
    return ctx.state.similar


def find_department(ctx: ToolContext, args: FindDepartmentArgs):
    if args.topic:
        topics = [Topic(name=args.topic, subtopic=args.subtopic, confidence=1.0)]
    else:
        topics = _require_analysis(ctx).topics
    candidates = find_department_candidates(ctx.db, topics)
    previous = ctx.state.chosen_department
    main_topic = canonical_topic(ctx.state.analysis.topics[0].name) if ctx.state.analysis and ctx.state.analysis.topics else None
    if args.topic and previous is not None and canonical_topic(args.topic) != main_topic:
        # Проверка дополнительной темы не меняет ведомство, выбранное по главной теме.
        merged = {c.department_id: c for c in [*ctx.state.department_candidates, *candidates]}
        ctx.state.department_candidates = list(merged.values())
        return {
            "candidates": candidates,
            "chosen": previous,
            "note": "Ведомство по главной теме сохранено; кандидаты по дополнительной теме — альтернативы",
        }
    ctx.state.department_candidates = candidates
    ctx.state.chosen_department = candidates[0] if candidates else None
    return {"candidates": candidates, "chosen": ctx.state.chosen_department}


def validate_route_tool(ctx: ToolContext, args: ValidateRouteArgs):
    chosen = ctx.state.chosen_department
    department_id = args.department_id if args.department_id is not None else (chosen.department_id if chosen else None)
    ctx.state.validation = validate_route(
        ctx.db,
        text=ctx.state.text,
        analysis=ctx.state.analysis,
        department_id=department_id,
        topic=chosen.topic if chosen else None,
        confidence_threshold=ctx.settings.confidence_threshold,
        similar=ctx.state.similar,
    )
    return ctx.state.validation


def deadline_tool(ctx: ToolContext, args: DeadlineArgs):
    chosen = ctx.state.chosen_department
    analysis = ctx.state.analysis
    ctx.state.deadline = calculate_deadline(
        ctx.db,
        rule_id=args.rule_id if args.rule_id is not None else (chosen.rule_id if chosen else None),
        urgency_level=analysis.urgency.level if analysis else UrgencyLevel.NORMAL,
        received_at=ctx.state.received_at,
    )
    return ctx.state.deadline


def finish(ctx: ToolContext, args: FinishArgs):
    if ctx.state.analysis is None:
        raise RuntimeError("Нельзя завершить без анализа текста — сначала вызовите analyze_text")
    if ctx.state.validation is None:
        raise RuntimeError("Нельзя завершить без проверки маршрута — сначала вызовите validate_route")
    ctx.state.finished = True
    ctx.state.finish_reason = args.reason
    return {"finished": True, "reason": args.reason}


def build_default_tools() -> list[Tool]:
    return [
        Tool(
            "analyze_text",
            "Извлечь из текста обращения суть, адрес, темы, срочность, недостающие сведения и уточняющие "
            "вопросы. Вызывается первым: без него остальные инструменты не работают.",
            NoArgs, analyze_text,
        ),
        Tool(
            "search_similar",
            "Найти похожие обращения за последние дни (кандидаты в дубликаты). Обращения не объединяются.",
            SearchSimilarArgs, search_similar,
        ),
        Tool(
            "find_department",
            "Подобрать ведомство по справочнику зон ответственности. Без аргументов — по темам из analyze_text; "
            "topic — чтобы проверить другую тему из анализа.",
            FindDepartmentArgs, find_department,
        ),
        Tool(
            "validate_route",
            "Проверка маршрута (guardrails): ведомство по справочнику, порог уверенности, срочность, адрес, "
            "противоречия. Возвращает decision: ok / needs_review / clarify / escalate. Обязателен перед finish.",
            ValidateRouteArgs, validate_route_tool,
        ),
        Tool(
            "calculate_deadline",
            "Рассчитать контрольный срок по демо-регламенту (для срочных — сокращённый). "
            "Без аргументов — по правилу выбранного ведомства.",
            DeadlineArgs, deadline_tool,
        ),
        Tool(
            "finish",
            "Завершить анализ и передать карточку сотруднику. Ничего не регистрирует и не отправляет.",
            FinishArgs, finish,
        ),
    ]
