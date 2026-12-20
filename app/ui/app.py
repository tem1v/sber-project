"""Streamlit-панель сотрудника CivicFlow (демо MVP).

Экраны по ТЗ п. 10.1: очередь, карточка, проверка маршрута, срочность,
подтверждение, история/трассировка, аналитика. Плюс отдельный экран
«Демо NLP» — быстрый прогон модуля анализа без backend.

Принципы интерфейса (ТЗ п. 10.3):
    * исходный текст, вывод модели и правки сотрудника визуально разделены;
    * уверенность и предупреждения стоят рядом с полями;
    * срочность обозначена текстом и иконкой, а не только цветом;
    * необратимое действие показывается как черновик до подтверждения.
"""

from __future__ import annotations

import json
from datetime import datetime

import pandas as pd
import streamlit as st

from app.ai.extraction import AnalysisError, Analyzer
from app.ai.llm_service import MockLLMClient
from app.ai.policy import Severity, collect_warnings
from app.ai.prompts import PROMPT_VERSION
from app.ai.schemas import AnalysisEnvelope, Topic
from app.config import get_settings
from app.ui.mock_data import (
    DEPARTMENTS,
    DEPARTMENT_BY_ID,
    DEMO_REQUESTS,
    calculate_deadline,
    department_options,
    suggest_department,
)
from app.ui.models import (
    DECISION_LABELS,
    PRIORITY_LABELS,
    STATUS_LABELS,
    URGENCY_LABELS,
    RequestRecord,
)
from app.ui.store import ApiDataSource, MockStore, StoreError

PAGES = [
    "Очередь обращений",
    "Карточка обращения",
    "История и трассировка",
    "Аналитика",
    "Метрики",
    "Демо NLP",
    "О системе",
]
CHANNELS = ["сайт", "электронная почта", "соцсети", "телефон", "демо-форма"]

_SEVERITY_ICON = {Severity.info: "ℹ️", Severity.warning: "⚠️", Severity.critical: "🚨"}


# ── служебное ───────────────────────────────────────────────
def fmt_dt(value: datetime | None) -> str:
    if value is None:
        return "—"
    return value.astimezone().strftime("%d.%m.%Y %H:%M")


def fmt_date(value: datetime | None) -> str:
    if value is None:
        return "—"
    return value.astimezone().strftime("%d.%m.%Y")


def pct(value: float) -> str:
    return f"{value:.0%}"


def get_store():
    """Хранилище в session_state: mock или HTTP-клиент backend."""
    settings = get_settings()
    if "store" not in st.session_state:
        if settings.ui_data_source == "api":
            api_store = None
            try:
                api_store = ApiDataSource(settings.api_base_url, reviewer=settings.demo_user)
                api_store.ping()
            except Exception as exc:  # noqa: BLE001 - интерфейс не должен падать на старте
                if api_store is not None:
                    api_store.close()
                st.session_state.store = MockStore()
                st.session_state.store_warning = (
                    f"{exc}. Включены демо-данные. Проверьте UI_DATA_SOURCE и API_BASE_URL."
                )
            else:
                st.session_state.store = api_store
        else:
            st.session_state.store = MockStore()
    return st.session_state.store


def get_ui_analyzer() -> Analyzer:
    settings = get_settings()
    use_mock = st.session_state.get("use_mock", settings.resolved_provider() == "mock")
    key = "mock" if use_mock else settings.resolved_provider()
    if st.session_state.get("analyzer_key") != key:
        st.session_state.analyzer = Analyzer(client=MockLLMClient()) if use_mock else Analyzer()
        st.session_state.analyzer_key = key
    return st.session_state.analyzer


def render_warnings(record: RequestRecord) -> None:
    if not record.analysis:
        return
    for warning in collect_warnings(record.analysis):
        text = f"{_SEVERITY_ICON[warning.severity]} {warning.message}"
        if warning.severity is Severity.critical:
            st.error(text)
        elif warning.severity is Severity.warning:
            st.warning(text)
        else:
            st.info(text)


def topic_names(topics: list[Topic]) -> str:
    return ", ".join(topic.name for topic in topics) or "—"


def analyze_with_spinner(store, request_id: str | None = None, *, text: str | None = None, channel: str = "сайт"):
    analyzer = get_ui_analyzer()
    with st.spinner("Агент анализирует обращение…"):
        if request_id is not None:
            return store.analyze(request_id, analyzer=analyzer)
        return store.create(text or "", channel, analyzer=analyzer)


# ── страницы ────────────────────────────────────────────────
def page_queue(store) -> None:
    st.subheader("Очередь обращений")
    st.caption(
        "Очередь отсортирована по дате поступления. Срочные обращения и низкая уверенность "
        "останавливают автоматический сценарий — их видно по статусу."
    )
    try:
        records = store.list()
    except StoreError as exc:
        st.error(str(exc))
        return
    metrics = st.columns(5)
    metrics[0].metric("Всего", len(records))
    metrics[1].metric("На проверке", sum(item.status == "needs_review" for item in records))
    metrics[2].metric("Срочные", sum(item.status == "urgent_escalation" for item in records))
    metrics[3].metric("Нужно уточнение", sum(item.status == "needs_clarification" for item in records))
    metrics[4].metric("Зарегистрировано", sum(item.status in {"registered", "resolved"} for item in records))

    with st.expander("➕ Добавить обращение", expanded=False):
        with st.form("new_request_form"):
            text = st.text_area(
                "Текст обращения",
                height=140,
                placeholder="Вставьте текст обращения гражданина…",
                key="new_request_text",
            )
            channel = st.selectbox("Канал поступления", CHANNELS, index=0, key="new_request_channel")
            submitted = st.form_submit_button("Создать и запустить анализ", type="primary")
        if submitted:
            if not text.strip():
                st.error("Введите текст обращения.")
            else:
                try:
                    record = analyze_with_spinner(store, text=text, channel=channel)
                except (StoreError, AnalysisError) as exc:
                    st.error(str(exc))
                else:
                    st.session_state.selected_id = record.id
                    st.session_state.page = "Карточка обращения"
                    st.rerun()

    st.divider()
    filter_cols = st.columns([2.2, 1.7, 1.5, 1.7])
    query = filter_cols[0].text_input("Поиск", placeholder="ID, текст, адрес, тема, ведомство", key="queue_query")
    statuses = filter_cols[1].multiselect(
        "Статус",
        options=list(STATUS_LABELS),
        format_func=lambda value: STATUS_LABELS.get(value, value),
        key="queue_statuses",
    )
    urgencies = filter_cols[2].multiselect(
        "Срочность",
        options=list(URGENCY_LABELS),
        format_func=lambda value: URGENCY_LABELS[value],
        key="queue_urgencies",
    )
    department_labels = {"": "Все ведомства"} | {item["id"]: item["name"] for item in DEPARTMENTS}
    department_id = filter_cols[3].selectbox(
        "Ведомство",
        options=list(department_labels),
        format_func=lambda value: department_labels[value],
        key="queue_department",
    )

    try:
        filtered = store.list(
            statuses=statuses or None,
            urgencies=urgencies or None,
            department_id=department_id or None,
            query=query or None,
        )
    except StoreError as exc:
        st.error(str(exc))
        return
    if not filtered:
        st.info("По выбранным фильтрам обращений нет. Измените фильтры или добавьте обращение.")
        return

    header = st.columns([1.0, 4.4, 2.4, 2.2, 2.7, 1.6, 1.1])
    for column, label in zip(
        header,
        ["Дата", "Суть", "Адрес", "Тема", "Ведомство", "Статус", ""],
        strict=True,
    ):
        column.caption(label)

    for item in filtered:
        result = item.analysis.result if item.analysis else None
        row = st.columns([1.0, 4.4, 2.4, 2.2, 2.7, 1.6, 1.1], vertical_alignment="center")
        row[0].write(fmt_date(item.received_at))
        summary = result.summary if result else ("—" if item.status != "failed" else "Ошибка анализа")
        row[1].markdown(f"**{item.id}** · {summary}")
        row[2].write((result.address.raw if result and result.address.raw else "не указан"))
        row[3].write(topic_names(result.topics) if result else "—")
        row[4].write(item.department_name or "—")
        row[5].write(STATUS_LABELS.get(item.status, item.status))
        if row[6].button("Открыть", key=f"open-{item.id}", use_container_width=True):
            st.session_state.selected_id = item.id
            st.session_state.page = "Карточка обращения"
            st.rerun()
        st.divider()


def page_card(store) -> None:
    request_id = st.session_state.get("selected_id")
    if not request_id:
        st.info("Выберите обращение в очереди или создайте новое.")
        if st.button("Перейти к очереди"):
            st.session_state.page = "Очередь обращений"
            st.rerun()
        return
    try:
        record = store.get(request_id)
    except StoreError as exc:
        st.error(str(exc))
        st.session_state.selected_id = None
        return

    top = st.columns([4, 1, 1])
    top[0].subheader(f"Обращение {record.id}")
    if top[1].button("← К очереди", use_container_width=True):
        st.session_state.page = "Очередь обращений"
        st.rerun()
    can_reanalyze = record.status not in {"registered", "resolved", "rejected", "analyzing"}
    if top[2].button("↻ Анализ", use_container_width=True, disabled=not can_reanalyze):
        try:
            analyze_with_spinner(store, record.id)
        except (StoreError, AnalysisError) as exc:
            st.error(str(exc))
        st.rerun()

    st.write(
        f"**Статус:** {STATUS_LABELS.get(record.status, record.status)} · "
        f"**Канал:** {record.channel} · **Поступило:** {fmt_dt(record.received_at)} · "
        f"**Создано:** {fmt_dt(record.created_at)}"
    )
    if record.status_reason:
        st.caption(record.status_reason)
    if record.registration_no:
        st.success(f"Обращение зарегистрировано. Регистрационный номер: {record.registration_no}")
    _render_resolution(store, record)
    if record.notifications:
        st.caption("📨 Сообщения гражданину: " + "; ".join(record.notifications))

    if record.status == "failed":
        st.error("Анализ не выполнен. Обращение не потеряно: текст сохранён, можно повторить анализ.")
        if record.status_reason:
            st.code(record.status_reason)
        with st.expander("Исходный текст"):
            st.text(record.raw_text)
        return

    render_warnings(record)
    left, right = st.columns([1.55, 1], gap="large")

    with left:
        st.markdown("#### Исходный текст")
        st.text_area(
            "Текст обращения (не изменяется)",
            value=record.raw_text,
            height=190,
            disabled=True,
            key=f"raw-{record.id}",
            label_visibility="collapsed",
        )
        for reply in record.citizen_replies:
            st.info(f"💬 **Ответ гражданина на уточнение:** {reply}")
        if record.analysis:
            st.markdown("#### Что извлечено")
            st.dataframe(
                _extracted_fields_table(record),
                hide_index=True,
                use_container_width=True,
            )
            st.caption(
                "«Из текста» — дословные фрагменты, «Предложение модели» — вывод анализа, "
                "«Правка сотрудника» — сохранённое решение. Исходный вывод модели не перезаписывается."
            )
            _render_facts_and_evidence(record.analysis)
            _render_missing_information(record.analysis)

    with right:
        if record.analysis:
            result = record.analysis.result
            st.markdown("#### Сводка и уверенность")
            st.write(result.summary)
            st.progress(float(result.overall_confidence), text=f"Уверенность анализа: {pct(result.overall_confidence)}")
            st.caption(
                f"Провайдер: `{record.analysis.meta.provider}` · модель: `{record.analysis.meta.model}` · "
                f"промпт: `{record.analysis.meta.prompt_version}` · "
                f"{record.analysis.meta.latency_ms} мс"
                + (
                    f" · токены: {record.analysis.meta.prompt_tokens}+{record.analysis.meta.completion_tokens}"
                    if record.analysis.meta.completion_tokens is not None
                    else ""
                )
            )
            _render_urgency(result.urgency)
            _render_department(record)
            _render_deadline(record)
            _render_similar(store, record)
        else:
            st.info("Результат анализа появится здесь после запуска.")

    st.divider()
    if record.analysis and record.status not in {"registered", "resolved", "rejected"}:
        _render_review_form(store, record)
    if record.draft:
        _render_draft(store, record)
    from app.ui.chat import render_chat

    render_chat(store, record)
    st.divider()
    _render_trace(record)


def _extracted_fields_table(record: RequestRecord) -> pd.DataFrame:
    analysis = record.analysis.result
    corrections = record.review.corrected_fields if record.review else {}
    department_correction = corrections.get("department_id")
    rows = [
        (
            "Суть",
            analysis.evidence[0] if analysis.evidence else "—",
            analysis.summary,
            corrections.get("summary", ""),
        ),
        (
            "Адрес",
            analysis.address.raw or "не найден",
            f"{analysis.address.raw or '—'} (уверенность {pct(analysis.address.confidence)})",
            corrections.get("address", ""),
        ),
        (
            "Тема",
            analysis.topics[0].evidence if analysis.topics and analysis.topics[0].evidence else topic_names(analysis.topics),
            " · ".join(f"{topic.name} ({pct(topic.confidence)})" for topic in analysis.topics) or "—",
            corrections.get("topic", ""),
        ),
        (
            "Приоритет",
            "—",
            PRIORITY_LABELS.get(analysis.priority, analysis.priority),
            corrections.get("priority", ""),
        ),
        (
            "Срочность",
            " · ".join(analysis.urgency.risk_signals) or "признаков не найдено",
            URGENCY_LABELS.get(analysis.urgency.level, analysis.urgency.level),
            "",
        ),
        (
            "Ведомство",
            "—",
            record.department_name or "—",
            DEPARTMENT_BY_ID.get(department_correction, {}).get("name", "") if department_correction else "",
        ),
    ]
    return pd.DataFrame(rows, columns=["Поле", "Из текста", "Предложение модели", "Правка сотрудника"])


def _render_facts_and_evidence(envelope: AnalysisEnvelope) -> None:
    result = envelope.result
    facts_col, assumptions_col = st.columns(2)
    with facts_col:
        st.markdown("**Факты из текста**")
        if result.facts:
            for fact in result.facts:
                st.markdown(f"- {fact.statement}")
                st.caption(f"«{fact.evidence}»")
        else:
            st.caption("Факты не выделены.")
    with assumptions_col:
        st.markdown("**Предположения модели**")
        if result.assumptions:
            for assumption in result.assumptions:
                st.markdown(f"- ⚠️ {assumption}")
        else:
            st.caption("Предположений нет.")
    if result.evidence:
        with st.expander("Фрагменты-основания"):
            for quote in result.evidence:
                st.markdown(f"> {quote}")


def _render_missing_information(envelope: AnalysisEnvelope) -> None:
    result = envelope.result
    if not result.missing_information and not result.clarifying_questions:
        return
    st.markdown("**Чего не хватает**")
    for item in result.missing_information:
        st.markdown(f"- {item}")
    if result.clarifying_questions:
        st.caption("Предлагаемые уточняющие вопросы:")
        for question in result.clarifying_questions:
            st.markdown(f"- {question}")


def _render_urgency(urgency) -> None:
    label = URGENCY_LABELS.get(urgency.level, urgency.level)
    signals = ", ".join(urgency.risk_signals) or "признаков не найдено"
    if urgency.level in {"high", "critical"}:
        st.error(f"🚨 **Срочность: {label}.** Признаки: {signals}.")
        if urgency.reason:
            st.caption(urgency.reason)
        st.caption("Автоматическая регистрация заблокирована: нужен дежурный сотрудник.")
    elif urgency.level == "low":
        st.success(f"🟢 **Срочность: {label}.** {urgency.reason or ''}")
    else:
        st.info(f"🟡 **Срочность: {label}.** Признаки срочности не обнаружены.")
    if urgency.requires_human_review and urgency.level == "normal":
        st.warning("Модель дополнительно запросила ручную проверку.")


def _render_department(record: RequestRecord) -> None:
    st.markdown("#### Проверка маршрута")
    st.markdown(f"**Предложенное ведомство:** {record.department_name or '—'}")
    if record.department_reason:
        st.caption(record.department_reason)
    if record.department_verified:
        st.caption("✅ Сверено с демо-справочником зон ответственности.")
    else:
        st.warning("Маршрут не подтверждён справочником — выберите ведомство вручную.")
    if record.analysis:
        _, _, alternatives, _ = suggest_department(record.analysis.result.topics)
        if alternatives:
            with st.expander("Альтернативные ведомства"):
                for item in alternatives:
                    st.markdown(f"- **{item['name']}** — {item['responsibility']}")
    if record.analysis and record.analysis.result.urgency.level in {"high", "critical"}:
        st.error("Действие по маршруту: передать дежурному, автоматический сценарий остановлен.")


def _render_deadline(record: RequestRecord) -> None:
    st.markdown("#### Срок ответа")
    if record.deadline_at:
        st.metric("Контрольная дата", fmt_date(record.deadline_at))
        if record.deadline_note:
            st.caption(record.deadline_note)
    else:
        st.caption("Срок не рассчитан: выберите ведомство и категорию.")


def _render_similar(store, record: RequestRecord) -> None:
    st.markdown("#### Похожие обращения")
    if not record.similar:
        st.caption("Кандидатов на дубликаты не найдено.")
        return
    for case in record.similar:
        with st.container(border=True):
            st.markdown(f"**{case.request_id}** · совпадение {pct(case.similarity)}")
            st.caption(case.summary)
            if case.address:
                st.caption(f"Адрес: {case.address}")
            if case.link_status == "candidate":
                c1, c2 = st.columns(2)
                if c1.button("Связать", key=f"link-{record.id}-{case.request_id}", use_container_width=True):
                    try:
                        store.set_link_decision(record.id, case.request_id, "confirmed")
                    except StoreError as exc:
                        st.error(str(exc))
                    st.rerun()
                if c2.button("Не дубликат", key=f"nolink-{record.id}-{case.request_id}", use_container_width=True):
                    try:
                        store.set_link_decision(record.id, case.request_id, "rejected")
                    except StoreError as exc:
                        st.error(str(exc))
                    st.rerun()
            elif case.link_status == "confirmed":
                st.success("🔗 Связь подтверждена. Автоматического объединения нет.")
            else:
                st.caption("🚫 Связь отклонена сотрудником.")


def _render_resolution(store, record: RequestRecord) -> None:
    """Отметка «выполнено» для зарегистрированного обращения (гражданин получит уведомление)."""
    if record.status == "resolved":
        when = fmt_dt(record.resolved_at) if record.resolved_at else ""
        st.success(f"🏁 Работы выполнены {when}".strip())
        if record.resolution_comment:
            st.caption(f"Комментарий: {record.resolution_comment}")
        return
    if record.status != "registered":
        return
    with st.form(f"resolve-form-{record.id}"):
        st.markdown("**Работы по обращению выполнены?**")
        comment = st.text_input("Комментарий для гражданина (необязательно)", key=f"resolve-comment-{record.id}")
        if st.form_submit_button("🏁 Отметить выполненным", type="primary"):
            try:
                store.resolve(record.id, user=get_settings().demo_user, comment=comment.strip() or None)
            except StoreError as exc:
                st.error(str(exc))
                return
            st.rerun()


def _render_review_form(store, record: RequestRecord) -> None:
    st.markdown("#### Решение сотрудника")
    st.caption("Регистрация и отправка выполняются только после подготовки черновика и подтверждения.")
    analysis = record.analysis.result
    current_department = record.department_id or DEPARTMENTS[0]["id"]
    corrections = record.review.corrected_fields if record.review else {}
    all_departments = department_options() + [("obr", "Отдел по работе с обращениями граждан")]
    department_ids = [item[0] for item in all_departments]
    if current_department not in department_ids:
        department_ids.append(current_department)
        all_departments.append((current_department, DEPARTMENT_BY_ID[current_department]["name"]))

    with st.form(f"review-form-{record.id}"):
        decision = st.selectbox(
            "Решение",
            options=list(DECISION_LABELS),
            format_func=lambda value: DECISION_LABELS[value],
            index=list(DECISION_LABELS).index("accept"),
        )
        col1, col2 = st.columns(2)
        address = col1.text_input(
            "Адрес (можно исправить)",
            value=corrections.get("address") or analysis.address.raw or "",
        )
        topic = col2.text_input(
            "Тема (можно исправить)",
            value=corrections.get("topic") or (analysis.topics[0].name if analysis.topics else ""),
        )
        col3, col4 = st.columns(2)
        department_id = col3.selectbox(
            "Ведомство",
            options=department_ids,
            format_func=lambda value: dict(all_departments).get(value, value),
            index=department_ids.index(current_department),
        )
        priority = col4.selectbox(
            "Приоритет",
            options=list(PRIORITY_LABELS),
            format_func=lambda value: PRIORITY_LABELS[value],
            index=list(PRIORITY_LABELS).index(analysis.priority),
        )
        comment = st.text_area(
            "Комментарий / текст уточнения",
            value=(record.review.comment or "") if record.review else "",
            height=80,
        )
        submitted = st.form_submit_button("Сохранить решение", type="primary")

    if not submitted:
        return

    updates: dict[str, str] = {}
    if address.strip() != (analysis.address.raw or ""):
        updates["address"] = address.strip()
    current_topic = analysis.topics[0].name if analysis.topics else ""
    if topic.strip() != current_topic:
        updates["topic"] = topic.strip()
    if department_id != record.department_id:
        updates["department_id"] = department_id
    if priority != analysis.priority:
        updates["priority"] = priority

    try:
        store.submit_review(
            record.id,
            decision,
            corrected_fields=updates,
            comment=comment,
            reviewer=get_settings().demo_user,
        )
    except StoreError as exc:
        st.error(str(exc))
        return
    st.rerun()


def _render_draft(store, record: RequestRecord) -> None:
    draft = record.draft
    if draft is None:
        return
    title = "Черновик регистрации" if draft.action_type == "registration" else "Черновик уточняющего вопроса"
    st.markdown(f"#### {title}")
    st.caption(f"Подготовлен: {fmt_dt(draft.prepared_at)} · статус: {draft.status}")

    if draft.action_type == "registration":
        payload = draft.payload
        st.dataframe(
            pd.DataFrame(
                [
                    ("Суть", payload.get("summary") or "—"),
                    ("Адрес", payload.get("address") or "—"),
                    ("Тема", payload.get("topic") or "—"),
                    ("Ведомство", payload.get("department") or "—"),
                    ("Приоритет", PRIORITY_LABELS.get(payload.get("priority", ""), payload.get("priority") or "—")),
                    ("Срочность", URGENCY_LABELS.get(payload.get("urgency_level", ""), payload.get("urgency_level") or "—")),
                    ("Срок", payload.get("deadline") or "—"),
                ],
                columns=["Поле карточки", "Значение"],
            ),
            hide_index=True,
            use_container_width=True,
        )
        if payload.get("corrected_fields"):
            st.warning(
                "Изменения сотрудника перед регистрацией: "
                + ", ".join(sorted(payload["corrected_fields"]))
            )
    else:
        st.markdown(f"**Вопрос заявителю:** {draft.payload.get('question')}")

    if draft.status == "prepared":
        st.info("Это черновик. Действие ещё не выполнено и требует явного подтверждения.")
        c1, c2 = st.columns(2)
        confirm_label = "✅ Подтвердить регистрацию" if draft.action_type == "registration" else "✅ Подтвердить отправку"
        if c1.button(confirm_label, key=f"confirm-{record.id}", type="primary", use_container_width=True):
            try:
                store.confirm_draft(record.id, user=get_settings().demo_user)
            except StoreError as exc:
                st.error(str(exc))
            st.rerun()
        if c2.button("🚫 Отклонить черновик", key=f"reject-draft-{record.id}", use_container_width=True):
            try:
                store.reject_draft(record.id, user=get_settings().demo_user)
            except StoreError as exc:
                st.error(str(exc))
            st.rerun()
    elif draft.status == "confirmed":
        st.success(
            f"Подтверждено сотрудником {draft.confirmed_by or '—'} · {fmt_dt(draft.confirmed_at)}"
        )
    else:
        st.caption("Черновик отклонён сотрудником.")


def _render_trace(record: RequestRecord) -> None:
    with st.expander(f"🧭 Трассировка агента · шагов: {len(record.trace)}", expanded=False):
        if not record.trace:
            st.caption("Шагов пока нет.")
            return
        rows = [
            {
                "№": step.step_no,
                "Инструмент": step.tool_name,
                "Аргументы": json.dumps(step.arguments, ensure_ascii=False),
                "Результат": step.result,
                "мс": step.duration_ms,
                "Токены": step.tokens,
                "Решение модели": step.model_decision,
                "Время": fmt_dt(step.at),
                "Ошибка": step.error,
            }
            for step in record.trace
        ]
        st.dataframe(pd.DataFrame(rows), hide_index=True, use_container_width=True)


def page_history(store) -> None:
    st.subheader("История и трассировка")
    try:
        records = store.list()
    except StoreError as exc:
        st.error(str(exc))
        return
    if not records:
        st.info("Данных пока нет.")
        return
    labels = {
        item.id: f"{item.id} · {STATUS_LABELS.get(item.status, item.status)} · {fmt_date(item.received_at)}"
        for item in records
    }
    default_id = st.session_state.get("selected_id") or records[0].id
    options = list(labels)
    request_id = st.selectbox(
        "Обращение",
        options=options,
        index=options.index(default_id) if default_id in options else 0,
        format_func=lambda value: labels[value],
    )
    try:
        record = store.get(request_id)
    except StoreError as exc:
        st.error(str(exc))
        return
    st.markdown(f"**{record.id}** · {STATUS_LABELS.get(record.status, record.status)}")
    st.caption(record.status_reason or "")
    st.text(record.raw_text)

    col1, col2 = st.columns(2)
    with col1:
        st.markdown("#### Решение сотрудника")
        if record.review:
            st.write(
                f"**{DECISION_LABELS.get(record.review.decision, record.review.decision)}** · "
                f"{record.review.reviewer} · {fmt_dt(record.review.created_at)}"
            )
            if record.review.corrected_fields:
                st.markdown("Исправленные поля:")
                for key, value in record.review.corrected_fields.items():
                    st.markdown(f"- `{key}` → {DEPARTMENT_BY_ID.get(value, {}).get('name', value)}")
            if record.review.comment:
                st.caption(f"Комментарий: {record.review.comment}")
        else:
            st.caption("Решения ещё нет.")
        if record.registration_no:
            st.success(f"Регистрационный номер: {record.registration_no}")
    with col2:
        st.markdown("#### Черновик действия")
        if record.draft:
            st.write(f"Тип: `{record.draft.action_type}` · статус: `{record.draft.status}`")
            st.json(record.draft.payload)
        else:
            st.caption("Черновик не создавался.")
    st.divider()
    _render_trace(record)
    if record.analysis:
        with st.expander("Сырой результат анализа (JSON контракта)"):
            st.json(record.analysis.model_dump(mode="json"))


def page_analytics(store) -> None:
    st.subheader("Аналитика")
    try:
        stats = store.analytics()
    except StoreError as exc:
        st.error(str(exc))
        return
    metrics = st.columns(5)
    metrics[0].metric("Обращений", stats.get("total", 0))
    metrics[1].metric("Средняя уверенность", pct(float(stats.get("avg_confidence", 0.0))))
    metrics[2].metric("Срочные", len(stats.get("urgent", [])))
    metrics[3].metric("Подтверждённые дубликаты", len(stats.get("duplicates", [])))
    metrics[4].metric("Технические ошибки", stats.get("technical_errors", 0))

    col1, col2 = st.columns(2)
    with col1:
        st.markdown("#### По статусам")
        by_status = stats.get("by_status", {})
        if by_status:
            series = pd.Series(
                {STATUS_LABELS.get(key, key): value for key, value in by_status.items()},
                name="Обращения",
            )
            st.bar_chart(series)
        else:
            st.caption("Нет данных.")
        st.markdown("#### По темам")
        by_topic = stats.get("by_topic", {})
        if by_topic:
            st.bar_chart(pd.Series(by_topic, name="Обращения"))
        else:
            st.caption("Темы не определены.")
    with col2:
        st.markdown("#### По ведомствам")
        by_department = stats.get("by_department", {})
        if by_department:
            st.bar_chart(pd.Series(by_department, name="Обращения"))
        else:
            st.caption("Нет данных.")
        st.markdown("#### Контроль сотрудника")
        st.metric("Доля исправлений", pct(float(stats.get("correction_rate", 0.0))))
        st.caption("Метрика считается по сохранённым правкам полей в решениях сотрудника.")

    urgent = stats.get("urgent", [])
    st.markdown("#### Срочные обращения")
    if urgent:
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "ID": item.id,
                        "Срочность": URGENCY_LABELS.get(
                            item.analysis.result.urgency.level, item.analysis.result.urgency.level
                        ),
                        "Признаки": ", ".join(item.analysis.result.urgency.risk_signals) or "—",
                        "Статус": STATUS_LABELS.get(item.status, item.status),
                    }
                    for item in urgent
                    if item.analysis
                ]
            ),
            hide_index=True,
            use_container_width=True,
        )
    else:
        st.caption("Срочных обращений нет.")

    duplicates = stats.get("duplicates", [])
    st.markdown("#### Подтверждённые связи дубликатов")
    if duplicates:
        rows = []
        for item in duplicates:
            for case in item.similar:
                if case.link_status == "confirmed":
                    rows.append(
                        {
                            "Обращение": item.id,
                            "Связано с": case.request_id,
                            "Совпадение": pct(case.similarity),
                        }
                    )
        st.dataframe(pd.DataFrame(rows), hide_index=True, use_container_width=True)
    else:
        st.caption("Подтверждённых связей нет.")


def page_demo_nlp(store) -> None:
    st.subheader("Демо NLP")
    st.caption(
        "Прямой прогон модуля анализа (без backend). Можно вставить свой текст и посмотреть "
        "контракт результата, предупреждения и то, как его увидит сотрудник."
    )
    samples = {f"Пример {index + 1}: {spec['text'][:60]}…": spec["text"] for index, spec in enumerate(DEMO_REQUESTS[:5])}
    sample_label = st.selectbox("Готовый пример", ["—"] + list(samples))
    default_text = samples.get(sample_label, "")
    text = st.text_area(
        "Текст обращения",
        value=default_text,
        height=180,
        placeholder="Вставьте текст обращения…",
        key=f"demo-text-{sample_label}",
    )
    use_mock = st.checkbox(
        "Использовать эвристику (mock) вместо LLM",
        value=st.session_state.get("use_mock", True),
        help="Эвристика работает без ключей и сети. Для проверки LLM снимите галочку.",
    )
    col1, col2 = st.columns([1, 1])
    if col1.button("Запустить анализ", type="primary", use_container_width=True):
        if not text.strip():
            st.error("Введите текст обращения.")
        else:
            analyzer = Analyzer(client=MockLLMClient()) if use_mock else Analyzer()
            try:
                with st.spinner("Анализируем…"):
                    st.session_state["demo_envelope"] = analyzer.analyze(text, channel="демо-форма")
            except AnalysisError as exc:
                st.session_state.pop("demo_envelope", None)
                st.error(str(exc))
                if exc.detail:
                    st.code(exc.detail[:1500])
    if col2.button("Создать обращение из текста", use_container_width=True, disabled=not text.strip()):
        try:
            record = analyze_with_spinner(store, text=text, channel="демо-форма")
        except (StoreError, AnalysisError) as exc:
            st.error(str(exc))
        else:
            st.session_state.selected_id = record.id
            st.session_state.page = "Карточка обращения"
            st.rerun()

    envelope = st.session_state.get("demo_envelope")
    if not envelope:
        return
    st.divider()
    render_warnings_from_envelope(envelope)
    st.markdown("#### Результат контракта")
    left, right = st.columns(2)
    with left:
        st.markdown(f"**Суть:** {envelope.result.summary}")
        st.markdown(f"**Адрес:** {envelope.result.address.raw or '—'} ({pct(envelope.result.address.confidence)})")
        st.markdown(
            "**Темы:** "
            + (
                " · ".join(f"{topic.name} ({pct(topic.confidence)})" for topic in envelope.result.topics)
                or "—"
            )
        )
        st.markdown("**Факты:**")
        for fact in envelope.result.facts:
            st.markdown(f"- {fact.statement}")
            st.caption(f"«{fact.evidence}»")
        st.markdown("**Предположения:**")
        for assumption in envelope.result.assumptions:
            st.markdown(f"- {assumption}")
        st.markdown("**Не хватает:**")
        for item in envelope.result.missing_information:
            st.markdown(f"- {item}")
        st.markdown("**Вопросы:**")
        for question in envelope.result.clarifying_questions:
            st.markdown(f"- {question}")
    with right:
        st.progress(float(envelope.result.overall_confidence), text=f"Уверенность: {pct(envelope.result.overall_confidence)}")
        result = envelope.result
        st.markdown(
            f"**Приоритет:** {PRIORITY_LABELS.get(result.priority, result.priority)} · "
            f"**Срочность:** {URGENCY_LABELS.get(result.urgency.level, result.urgency.level)}"
        )
        st.caption(
            f"provider={envelope.meta.provider} · model={envelope.meta.model} · "
            f"prompt={envelope.meta.prompt_version} · {envelope.meta.latency_ms} мс"
        )
        st.markdown("**Evidence:**")
        for quote in result.evidence:
            st.markdown(f"> {quote}")
        with st.expander("JSON (как уходит в API)"):
            st.json(envelope.model_dump(mode="json"))


def render_warnings_from_envelope(envelope: AnalysisEnvelope) -> None:
    for warning in collect_warnings(envelope):
        text = f"{_SEVERITY_ICON[warning.severity]} {warning.message}"
        if warning.severity is Severity.critical:
            st.error(text)
        elif warning.severity is Severity.warning:
            st.warning(text)
        else:
            st.info(text)


def page_about() -> None:
    settings = get_settings()
    st.subheader("О системе")
    st.markdown(
        """
**CivicFlow** — прототип интеллектуальной маршрутизации обращений граждан.
Агент анализирует текст, находит похожие обращения, предлагает ведомство и срок,
но регистрация и отправка выполняются только после подтверждения сотрудника.

**Зона этого репозитория (Участник 1 + интерфейс)**
- Модуль LLM/NLP: промпт, схемы Pydantic, клиенты GigaChat/OpenAI-совместимый, mock-режим.
- Контракт результата анализа и правила уверенности/срочности.
- Streamlit-панель: очередь, карточка, проверка маршрута, подтверждение, трассировка, аналитика.
- 40 синтетических кейсов в `data/test_cases.json` для совместных прогонов.
"""
    )
    col1, col2 = st.columns(2)
    with col1:
        st.markdown("#### Что уже работает")
        st.markdown(
            "- Сквозной сценарий на демо-данных без backend и без ключей.\n"
            "- Строгая валидация ответа LLM, починка JSON, контролируемые ошибки.\n"
            "- Разделение исходного текста, вывода модели и правок сотрудника.\n"
            "- Эскалация срочных и низкоуверенных кейсов.\n"
            "- Черновик действия и идемпотентное подтверждение.\n"
            "- Трассировка шагов с аргументами, длительностью и токенами.\n"
            "- Тесты схемы, парсинга, анализа, политик и датасета."
        )
    with col2:
        st.markdown("#### Что ждёт команду")
        st.markdown(
            "- Backend Участника 2: заменить `MockStore` на `ApiDataSource` (`UI_DATA_SOURCE=api`).\n"
            "- Агент: вызывать `analyze_request()` как инструмент `extract_information`.\n"
            "- Guardrails Участника 3: заменить демо-проверки на независимый валидатор.\n"
            "- БД: перенести трассировку и решения в таблицы из ТЗ.\n"
            "- GigaChat: задать `LLM_PROVIDER=gigachat` и `GIGACHAT_AUTH_KEY`."
        )
    st.markdown("#### Текущая конфигурация")
    st.code(
        "\n".join(
            [
                f"LLM_PROVIDER={settings.llm_provider}",
                f"resolved_provider={settings.resolved_provider()}",
                f"model={settings.effective_model()}",
                f"prompt_version={PROMPT_VERSION}",
                f"low_confidence_threshold={settings.low_confidence_threshold}",
                f"ui_data_source={settings.ui_data_source}",
                f"api_base_url={settings.api_base_url}",
            ]
        ),
        language="ini",
    )
    if settings.degradation_reason():
        st.warning(settings.degradation_reason())


# ── точка сборки ────────────────────────────────────────────
def main() -> None:
    st.set_page_config(
        page_title="CivicFlow · панель сотрудника",
        page_icon="🏛️",
        layout="wide",
        initial_sidebar_state="expanded",
    )
    settings = get_settings()
    store = get_store()

    if "page" not in st.session_state:
        st.session_state.page = PAGES[0]
    if "use_mock" not in st.session_state:
        st.session_state.use_mock = settings.resolved_provider() == "mock"

    with st.sidebar:
        st.title("🏛️ CivicFlow")
        st.caption("Демо-панель сотрудника · MVP")
        st.divider()
        for page in PAGES:
            active = st.session_state.page == page
            if st.button(
                page,
                key=f"nav-{page}",
                use_container_width=True,
                type="primary" if active else "secondary",
            ):
                st.session_state.page = page
                st.rerun()
        st.divider()
        st.toggle(
            "Эвристический режим (mock)",
            key="use_mock",
            help="Без ключей и сети. Снимите, чтобы вызывать настроенную LLM.",
        )
        provider = settings.resolved_provider()
        st.caption(f"LLM: `{provider}` · `{settings.effective_model()}`")
        if settings.degradation_reason():
            st.caption(f"⚠️ {settings.degradation_reason()}")
        if settings.ui_data_source == "api":
            st.caption(f"Данные: API `{settings.api_base_url}`")
        else:
            st.caption("Данные: встроенные демо-данные")
        if st.session_state.get("store_warning"):
            st.warning(st.session_state.store_warning)
        st.divider()
        st.caption(f"Сотрудник: {settings.demo_user}")
        if st.button("Сбросить демо-данные", use_container_width=True):
            for key in ("store", "store_warning", "analyzer", "analyzer_key", "selected_id", "demo_envelope"):
                st.session_state.pop(key, None)
            st.rerun()

    page = st.session_state.page
    if page == "Очередь обращений":
        page_queue(store)
    elif page == "Карточка обращения":
        page_card(store)
    elif page == "История и трассировка":
        page_history(store)
    elif page == "Аналитика":
        page_analytics(store)
    elif page == "Метрики":
        from app.ui.metrics_page import page_metrics

        page_metrics(store)
    elif page == "Демо NLP":
        page_demo_nlp(store)
    else:
        page_about()


if __name__ == "__main__":
    main()
