"""Smoke-тесты Streamlit-панели через AppTest (без браузера)."""

from __future__ import annotations

from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

TIMEOUT = 120
APP_PATH = Path(__file__).resolve().parent.parent / "streamlit_app.py"


@pytest.fixture()
def app() -> AppTest:
    instance = AppTest.from_file(APP_PATH, default_timeout=TIMEOUT)
    instance.run()
    return instance


def test_queue_renders_without_exceptions(app: AppTest) -> None:
    assert not app.exception
    assert any(title.value == "🏛️ CivicFlow" for title in app.title)
    open_buttons = [button for button in app.button if button.label == "Открыть"]
    assert len(open_buttons) == 12
    assert any(metric.label == "Всего" for metric in app.metric)


def test_open_card_from_queue(app: AppTest) -> None:
    app.button(key="open-REQ-0001").click().run()
    assert not app.exception
    assert app.session_state["page"] == "Карточка обращения"
    assert any("REQ-0001" in subheader.value for subheader in app.subheader)
    assert app.text_area(key="raw-REQ-0001").value


def test_analytics_page_renders(app: AppTest) -> None:
    app.button(key="nav-Аналитика").click().run()
    assert not app.exception
    assert app.session_state["page"] == "Аналитика"
    labels = {metric.label for metric in app.metric}
    assert {"Обращений", "Средняя уверенность", "Срочные"} <= labels


def test_metrics_page_renders(app: AppTest) -> None:
    app.button(key="nav-Метрики").click().run()
    assert not app.exception
    assert app.session_state["page"] == "Метрики"
