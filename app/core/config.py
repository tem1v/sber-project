"""Единая конфигурация приложения.

Все значения читаются из переменных окружения / `.env` (pydantic-settings).
Файл общий для backend (Участник 2), LLM/UI (Участник 1) и агента.
Секреты хранятся в ``SecretStr`` и не попадают в логи и трассировку.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

LLMProvider = Literal["gigachat", "openai", "mock"]
DataSourceKind = Literal["mock", "api"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_name: str = "CivicFlow"
    log_level: str = "INFO"

    # БД: PostgreSQL в docker-compose, SQLite — для локального прототипа и тестов.
    database_url: str = "sqlite:///./civicflow.db"

    # Агент и извлечение. rule_based — встроенная заглушка без LLM,
    # llm — реализации участников 1 и 2 (app.ai.extraction / app.agent.agent).
    agent_mode: str = "rule_based"
    extractor: str = "rule_based"
    agent_max_steps: int = 12
    agent_timeout_s: float = 180.0  # анализ большой моделью + несколько шагов агента

    # Пороги guardrails / поиска дублей.
    confidence_threshold: float = 0.6
    duplicate_threshold: float = 0.5
    duplicate_window_days: int = 30

    # ── LLM (Участник 1) ─────────────────────────────────────
    llm_provider: LLMProvider = "mock"
    llm_model: str = "GigaChat"
    llm_temperature: float = 0.0
    llm_max_tokens: int = 2000
    llm_timeout_seconds: float = 45.0
    llm_max_retries: int = 3  # повторы при 429/5xx и сбоях сети

    # GigaChat. Ключ только из окружения, в репозиторий не коммитится.
    gigachat_auth_key: SecretStr | None = None
    gigachat_scope: str = "GIGACHAT_API_PERS"
    gigachat_oauth_url: str = "https://ngw.devices.sberbank.ru:9443/api/v2/oauth"
    gigachat_base_url: str = "https://gigachat.devices.sberbank.ru/api/v1"
    gigachat_verify_ssl: bool = True
    gigachat_ca_bundle: str | None = None

    # OpenAI-совместимый провайдер (в т.ч. локальные эндпоинты).
    openai_api_key: SecretStr | None = None
    openai_base_url: str = "https://api.openai.com/v1"
    openai_model: str = "gpt-4o-mini"
    openai_json_mode: bool = True

    # Ограничения анализа и порог предупреждения в UI.
    low_confidence_threshold: float = 0.55
    max_text_chars: int = 12_000

    # ── Интерфейс сотрудника / интеграция ────────────────────
    ui_data_source: DataSourceKind = "mock"
    api_base_url: str = "http://localhost:8000"
    demo_user: str = "demo-user"

    # ── Telegram-бот для граждан ────────────────────────────
    telegram_bot_token: SecretStr | None = None
    # Можно указать свой Bot API сервер/прокси, если api.telegram.org недоступен.
    telegram_api_url: str = "https://api.telegram.org"
    bot_backend_url: str = "http://localhost:8000"
    bot_notify_interval_s: float = 3.0
    # Антифлуд: не больше N новых обращений с одного чата за окно (проверяет backend).
    citizen_max_requests: int = 3
    citizen_window_minutes: int = 10
    # Антиспам в самом боте: не больше N любых сообщений с одного чата в минуту.
    bot_max_messages_per_minute: int = 12

    @field_validator(
        "gigachat_auth_key",
        "openai_api_key",
        "telegram_bot_token",
        "gigachat_ca_bundle",
        mode="before",
    )
    @classmethod
    def _empty_string_to_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    # ── Производные значения ─────────────────────────────────
    def resolved_provider(self) -> LLMProvider:
        """Фактический провайдер: без ключа выбранный провайдер деградирует в mock."""
        if self.llm_provider == "gigachat" and not self.gigachat_auth_key:
            return "mock"
        if self.llm_provider == "openai" and not self.openai_api_key:
            return "mock"
        return self.llm_provider

    def degradation_reason(self) -> str | None:
        """Почему выбранный провайдер заменён на mock (для предупреждения в UI)."""
        if self.llm_provider == "gigachat" and not self.gigachat_auth_key:
            return "GIGACHAT_AUTH_KEY не задан — используется эвристический анализатор."
        if self.llm_provider == "openai" and not self.openai_api_key:
            return "OPENAI_API_KEY не задан — используется эвристический анализатор."
        return None

    def effective_model(self) -> str:
        """Имя модели для трассировки (зависит от фактического провайдера)."""
        provider = self.resolved_provider()
        if provider == "gigachat":
            return self.llm_model
        if provider == "openai":
            return self.openai_model
        return "heuristic-demo-analyzer"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
