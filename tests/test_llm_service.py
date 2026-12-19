"""Тесты выбора LLM-провайдера и деградации без ключей."""

from __future__ import annotations

import pytest

from app.ai.llm_service import (
    GigaChatClient,
    LLMAuthError,
    MockLLMClient,
    OpenAICompatClient,
    _extract_appeal_text,
    build_client,
)
from app.ai.prompts import build_messages
from app.config import Settings


def _settings(**overrides) -> Settings:
    return Settings(_env_file=None, **overrides)


def test_mock_provider_returns_mock_client() -> None:
    client = build_client(_settings(llm_provider="mock"))
    assert isinstance(client, MockLLMClient)


def test_missing_gigachat_key_degrades_to_mock() -> None:
    settings = _settings(llm_provider="gigachat", gigachat_auth_key=None)
    assert settings.resolved_provider() == "mock"
    assert settings.degradation_reason()
    assert isinstance(build_client(settings), MockLLMClient)


def test_missing_openai_key_degrades_to_mock() -> None:
    settings = _settings(llm_provider="openai", openai_api_key=None)
    assert settings.resolved_provider() == "mock"
    assert isinstance(build_client(settings), MockLLMClient)


def test_clients_require_keys() -> None:
    with pytest.raises(LLMAuthError):
        GigaChatClient(_settings(llm_provider="gigachat", gigachat_auth_key=None))
    with pytest.raises(LLMAuthError):
        OpenAICompatClient(_settings(llm_provider="openai", openai_api_key=None))


def test_empty_key_is_treated_as_none() -> None:
    settings = _settings(llm_provider="gigachat", gigachat_auth_key="")
    assert settings.gigachat_auth_key is None
    assert settings.resolved_provider() == "mock"


def test_effective_model_names() -> None:
    assert _settings(llm_provider="mock").effective_model() == "heuristic-demo-analyzer"
    assert _settings(llm_provider="gigachat", gigachat_auth_key="abc").effective_model() == "GigaChat"


def test_mock_client_reads_appeal_from_markers() -> None:
    messages = build_messages("На ул. Ленина, д. 12 яма на дороге.")
    text = _extract_appeal_text(messages)
    assert "Ленина" in text
    assert "КАЛЕНДАРЬ" not in text  # маркеры не должны попасть в mock-анализ
