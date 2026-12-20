# CivicFlow

Прототип интеллектуальной системы маршрутизации обращений граждан (командный магистерский pet-проект).
ТЗ: [`docs/CivicFlow_TZ_po_uchastnikam_i_modulyam.docx`](docs/CivicFlow_TZ_po_uchastnikam_i_modulyam.docx).

Реализованы backend, БД, тесты и деплой, модуль анализа на LLM (GigaChat / OpenAI, без ключа —
эвристический анализатор) и интерфейс сотрудника на Streamlit, подключённый к API.
Сквозной сценарий работает без API-ключей.

## Быстрый старт

### Docker (PostgreSQL + API)

```bash
docker compose up -d --build
```

* интерфейс сотрудника: http://localhost:8501
* Telegram-бот: сервис `bot`, включается токеном в `.env` (см. ниже)
* Swagger: http://localhost:8000/docs
* анализ — модулем LLM (`EXTRACTOR=llm`); с `GIGACHAT_AUTH_KEY` в `.env` — через GigaChat, без ключа —
  эвристиками. Встроенная заглушка backend: `EXTRACTOR=rule_based docker compose up -d`
* если порт 5432 занят: `DB_PORT=5433 docker compose up -d`
* при старте применяются миграции и заливаются демо-данные (12 вымышленных обращений, прогнанных агентом);
  отключить: `SEED_DEMO=0 docker compose up -d`
* полный сброс: `docker compose down -v`

### Локально (SQLite)

```bash
make install        # .venv + зависимости
cp .env.example .env
make reset-db       # схема + справочники + демо-обращения
make run            # http://127.0.0.1:8000/docs
make test
```

## Сквозной сценарий через API

```bash
# 1. создать обращение
curl -X POST localhost:8000/api/v1/requests -H 'Content-Type: application/json' \
  -d '{"raw_text": "Не работает лифт по адресу ул. Гагарина, д. 7", "source_channel": "web"}'
# 2. запустить агента: статус станет needs_review / needs_clarification / urgent_escalation / duplicate_candidate
curl -X POST localhost:8000/api/v1/requests/1/analyze
# 3. решение сотрудника: готовится черновик регистрации (ready_for_confirmation)
curl -X POST localhost:8000/api/v1/requests/1/review -H 'Content-Type: application/json' \
  -d '{"decision": "accept", "reviewer": "operator-1"}'
# 4. явное подтверждение (повторный вызов идемпотентен)
curl -X POST localhost:8000/api/v1/requests/1/confirm-registration -H 'Content-Type: application/json' \
  -d '{"confirmed_by": "operator-1"}'
# трассировка агента
curl localhost:8000/api/v1/requests/1/trace
```

## API (`/api/v1`)

| Метод | Endpoint | Назначение |
|---|---|---|
| POST | `/requests` | Создать обращение |
| GET | `/requests` | Список; фильтры `status` (можно несколько), `topic`, `department_id`, `priority`, `date_from`, `date_to`, `q`, `limit`, `offset` |
| GET | `/requests/{id}` | Карточка: анализ, проверка маршрута, кандидаты-дубли, срок, черновики, решения, `allowed_actions` |
| POST | `/requests/{id}/analyze` | Запустить или повторить анализ агентом (никогда не регистрирует) |
| POST | `/requests/{id}/review` | Решение: `accept` / `correct` / `reject` / `request_clarification` / `escalate` |
| POST | `/requests/{id}/confirm-registration` | Подтвердить регистрацию (только после черновика, идемпотентно) |
| POST | `/requests/{id}/clarification` | Подтвердить отправку уточнения (идемпотентно) |
| PATCH | `/requests/{id}/links/{link_id}` | Подтвердить или отклонить связь-дубликат (обращения не объединяются) |
| POST | `/requests/{id}/resolve` | Отметить зарегистрированное обращение выполненным (идемпотентно) |
| POST | `/requests/{id}/citizen-reply` | Ответ гражданина на уточнение (из бота); затем повторный `analyze` |
| GET | `/notifications/pending` | Сообщения гражданам, ожидающие доставки (outbox для бота) |
| POST | `/notifications/{id}/sent`, `/failed` | Результат доставки (после 5 неудачных попыток — `failed`) |
| GET | `/requests/{id}/trace` | Запуски агента и шаги: инструмент, аргументы, результат, время, ошибки |
| GET | `/departments` | Справочник ведомств |
| GET | `/analytics/summary` | Сводка по статусам, темам, ведомствам, срочным, дублям, доля исправлений и техошибок |
| GET | `/health`, `/health/ready` | Liveness и проверка БД |

Все ошибки приходят в одном формате: `{"code", "message", "details", "request_id"}`.
`request_id` дублируется в заголовке `X-Request-ID`.

## Статусы

```
new → analyzing → needs_review | needs_clarification | urgent_escalation | duplicate_candidate
                ↘ failed (LLM/агент упал; можно повторить analyze)
needs_review | … → (review: accept/correct) → ready_for_confirmation → (confirm) → registered → (resolve) → resolved
любое рабочее → (review: reject) → rejected
```

Переход `analyzing → registered` запрещён, а `registered` достижим **только** из `ready_for_confirmation`.
Таблица переходов: `app/services/statuses.py`.

## Telegram-бот для граждан

Гражданин пишет обращение боту → backend создаёт обращение (канал `telegram`) и запускает агента →
бот отвечает номером. `/status` — статусы своих обращений.

Сообщения гражданину бот отправляет **только по действию сотрудника** в интерфейсе:

| Действие сотрудника | Что получит гражданин |
|---|---|
| Запросить уточнение → подтвердить отправку | Вопросы с кнопкой «Ответить»; ответ уходит в backend и запускает повторный анализ |
| Подтвердить регистрацию | Регистрационный номер, ведомство и контрольный срок |
| «🏁 Отметить выполненным» | Уведомление о выполнении (+ комментарий) |
| Отклонить | Нейтральное сообщение (внутренний комментарий не уходит) |

Сообщения лежат в таблице `notifications` (outbox), бот забирает их через API — при перезапуске
бота ничего не теряется. Хранится только `chat_id`, без имени и телефона. Ответ гражданина
хранится отдельно (`citizen_replies`), исходный текст обращения не меняется.

Запуск: токен от @BotFather — в `.env` целиком, вместе с двоеточием:

```
TELEGRAM_BOT_TOKEN=123456789:AAH...
```

затем `docker compose up -d` (сервис `bot`). Без токена сервис спит и ничего не делает.
Локально: `python -m app.bot` (backend — `BOT_BACKEND_URL`). Если `api.telegram.org`
недоступен, можно указать свой Bot API сервер/прокси в `TELEGRAM_API_URL`.

## Гарантии безопасности

* Анализ ничего не регистрирует и не отправляет: агент только заполняет карточку.
* После агента backend **повторно** прогоняет guardrails (`validate_route`) и не доверяет выводу LLM.
* Срочность, низкая уверенность, противоречия или адрес, которого нет в тексте, останавливают авто-сценарий.
* Исходный ответ модели (`request_analysis`) не перезаписывается: исправления сотрудника лежат в `reviews`.
* Дубликаты хранятся только как связи-кандидаты.
* Подтверждение регистрации защищено от дублей и в коде, и уникальным частичным индексом в БД.
* Лимит шагов и таймаут агента (`AGENT_MAX_STEPS`, `AGENT_TIMEOUT_S`). Ошибка инструмента возвращается агенту и не роняет запуск.
* В логах только метод, путь, статус и время, без тел запросов и персональных данных.

## Структура

```
app/
  api/            # FastAPI: routes/, schemas.py (контракт с frontend), errors.py
  agent/          # state.py, tools_registry.py, tools.py, base.py (протокол Agent), rule_based_agent.py
  ai/             # schemas.py (общий контракт), extraction.py/llm_service.py/prompts.py/
                  # heuristics.py/policy.py — анализ Участника 1, rule_based.py — заглушка
  bot/            # Telegram-бот: telegram.py (Bot API), backend.py (клиент API), service.py (диалог, outbox)
  ui/             # Streamlit-интерфейс сотрудника: app.py, store.py, models.py, mock_data.py
  config.py       # совместимый алиас на app.core.config (один Settings на весь проект)
  guardrails/     # validators.py — проверка маршрута
  services/       # статусы, анализ, решения, маршрутизация, дубли, сроки, аналитика
  db/             # models.py, session.py, seed.py, migrations/ (Alembic)
tests/            # pytest: API, агентный цикл, решения, БД/миграции, юниты
```

## БД

PostgreSQL (в Docker) или SQLite (локально и в тестах). Таблицы из п. 9.1 ТЗ: `requests`, `request_analysis`,
`departments`, `routing_rules`, `request_links`, `deadlines`, `reviews`, `agent_runs`, `agent_trace`,
`action_drafts`, а также `citizen_replies` и `notifications` (бот). Внешние ключи, CHECK-ограничения на статусы и значения, индексы по `received_at`, `status`,
`department_id`, `topic`, `priority`.

* миграции: `alembic upgrade head` / `alembic downgrade base`
* новая миграция после изменения моделей: `alembic revision --autogenerate -m "..."`
* сброс демо-БД: `python -m app.db.seed --reset --analyze`

Ограничения SQLite: нет `SELECT … FOR UPDATE`, поэтому конкурентные подтверждения защищены только
уникальным индексом. Для многопользовательского режима нужен PostgreSQL.

## Тесты и CI

`pytest -q`: 177 тестов (backend, анализ Участника 1, интеграция LLM ↔ backend ↔ UI, Telegram-бот, UI-смоук), включая неизвестный ID,
некорректный ввод, недоступность LLM, падение агента, зацикливание, повторное подтверждение
и сохранность данных после перезапуска. Отдельный тест сверяет миграции с моделями (`alembic check`).

GitHub Actions (`.github/workflows/ci.yml`) запускает тесты на SQLite и на PostgreSQL, гоняет миграции
вверх и вниз и делает смоук-тест `docker compose`.

## Как подключить LLM и агента (участникам 1 и 2)

* **Участник 1 (реализовано):** `app/ai/extraction.py` — `analyze_request(text) -> AnalysisEnvelope`
  и адаптер `extract(text) -> AnalysisResult` для backend; схема в `app/ai/schemas.py`.
  Провайдеры GigaChat/OpenAI/mock и деградация без ключа — `app/ai/llm_service.py`.
  Включение в API/агента: `EXTRACTOR=llm` (в Docker включено по умолчанию). Темы модели
  («жилищно-коммунальное хозяйство», …) приводятся к справочнику маршрутизации (`ЖКХ`, …) в
  `app/ai/__init__.py::to_routing_taxonomy` (словарь — `app/core/taxonomy.py`); критичные обращения
  получают тему «Аварийная ситуация» и уходят в ЕДДС.
* **Интерфейс сотрудника (Участник 1):** `streamlit run streamlit_app.py`, затем
  http://localhost:8501. Локально по умолчанию демо-данные (`UI_DATA_SOURCE=mock`);
  `UI_DATA_SOURCE=api` (в Docker по умолчанию) подключает backend через `API_BASE_URL`:
  `ApiDataSource` в `app/ui/store.py` переводит карточку API в модели интерфейса и подгружает
  справочник ведомств из backend. При недоступности backend — предупреждение и демо-данные.
* **Участник 2:** `app/agent/agent.py` с классом `LLMAgent` по протоколу `app/agent/base.py`.
  Описание инструментов для function calling: `tools.specs()`, вызов: `tools.call(name, args, decision=..., token_usage=...)`.
  Трассировка, лимиты и запись в `state` уже сделаны. Недоступность модели сообщается через
  `raise AgentUnavailableError(...)`, тогда API вернёт 503 `LLM_UNAVAILABLE`. Затем `AGENT_MODE=llm`.
* **Участник 3:** guardrails расширяются в `app/guardrails/validators.py` с сохранением контракта `ValidationResult`.
