"""Чат сотрудника с гражданином в карточке обращения (через Telegram-бота).

Окно обновляется само каждые несколько секунд (st.fragment), отправка — форма ниже.
"""

from __future__ import annotations

from datetime import datetime

import streamlit as st

from app.core.config import get_settings

REFRESH_S = 5
_KIND_LABEL = {
    "clarification": "❓ Уточняющий вопрос",
    "clarification_answer": "✍️ Ответ на уточнение",
    "status": "📨 Уведомление",
}
_DELIVERY = {"pending": "⏳ ожидает доставки", "sent": "✓ доставлено", "failed": "⚠️ не доставлено"}


def _time(value: str | datetime) -> str:
    dt = datetime.fromisoformat(value) if isinstance(value, str) else value
    return dt.astimezone().strftime("%d.%m %H:%M")


def _render_items(items: list[dict]) -> None:
    if not items:
        st.caption("Переписки пока нет. Напишите гражданину — сообщение уйдёт ему в Telegram.")
        return
    for item in items:
        citizen = item["direction"] == "from_citizen"
        with st.chat_message("user" if citizen else "assistant", avatar="🧑" if citizen else "🏛️"):
            label = _KIND_LABEL.get(item["kind"])
            who = "Гражданин" if citizen else ("Система" if item["author"] == "system" else item["author"])
            meta = [who, _time(item["created_at"])]
            if label:
                meta.insert(0, label)
            if not citizen and item.get("delivery"):
                meta.append(_DELIVERY.get(item["delivery"], item["delivery"]))
            st.caption(" · ".join(meta))
            st.markdown(item["text"])


def render_chat(store, record) -> None:
    if not hasattr(store, "chat"):
        return  # демо-режим без backend: чата нет
    st.markdown("#### 💬 Чат с гражданином")

    @st.fragment(run_every=REFRESH_S)
    def _history() -> None:
        try:
            data = store.chat(record.id)
        except Exception as exc:  # noqa: BLE001 — окно чата не должно ронять карточку
            st.warning(f"Чат недоступен: {exc}")
            return
        st.session_state[f"chat-can-send-{record.id}"] = data["can_send"]
        st.session_state[f"chat-closed-{record.id}"] = data.get("closed", False)
        with st.container(height=360):
            _render_items(data["items"])

    _history()
    if st.session_state.get(f"chat-closed-{record.id}", False):
        st.info("🔒 Обращение закрыто (выполнено или отклонено) — чат завершён. "
                "Новые сообщения гражданина по нему не принимаются.")
        return
    if not st.session_state.get(f"chat-can-send-{record.id}", False):
        st.caption("Чат доступен для обращений из Telegram: у этого обращения нет канала связи с гражданином.")
        return
    with st.form(f"chat-form-{record.id}", clear_on_submit=False):
        text = st.text_area("Сообщение гражданину", height=80, key=f"chat-text-{record.id}",
                            placeholder="Например: уточните, пожалуйста, номер подъезда")
        sent = st.form_submit_button("Отправить в Telegram", type="primary")
    if sent:
        if not text.strip():
            st.warning("Сообщение пустое.")
            return
        try:
            store.send_chat(record.id, text.strip(), author=get_settings().demo_user)
        except Exception as exc:  # noqa: BLE001 — при ошибке введённый текст остаётся в поле
            st.error(str(exc))
            return
        del st.session_state[f"chat-text-{record.id}"]
        st.rerun()
