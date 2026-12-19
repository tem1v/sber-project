# Контракт анализа обращения (CivicFlow, v1.0)

Документ фиксирует единый формат результата модуля LLM/NLP. Его используют:

* Участник 1 — производит результат (`app/ai/extraction.py`);
* Участник 2 — вызывает как инструмент `extract_information`, сохраняет в `request_analysis`;
* Участник 3 — проверяет результат guardrails-валидатором и считает метрики;
* интерфейс — показывает поля, уверенность и предупреждения.

Изменения контракта согласуются командой и фиксируются здесь же.

---

## 1. Вызов

```python
from app.ai import analyze_request, AnalysisError

envelope = analyze_request(
    text="На ул. Ленина, д. 12 яма на дороге.",
    channel="сайт",                 # необязательно
    received_at=datetime.now(timezone.utc),  # необязательно
)
```

Ошибки:

| Код | Причина | Что делать |
|---|---|---|
| `invalid_output` | модель дважды вернула JSON, не проходящий схему | показать сотруднику, отправить на ручную проверку |
| `llm_unavailable` | таймаут, сеть, 5xx, исчерпаны повторы | повторить позже, не терять обращение |
| `llm_auth_error` | неверный ключ или scope | проверить `.env` |
| `analysis_failed` | прочее | зафиксировать в трассировке |

```python
try:
    envelope = analyze_request(text)
except AnalysisError as exc:
    trace.error = {"code": exc.code, "detail": exc.detail}
```

`AnalysisError.detail` может содержать фрагмент ответа модели — не логируйте его в общий
журнал вместе с текстом обращения.

---

## 2. Результат (`envelope.result`)

| Поле | Тип | Обязательное | Смысл |
|---|---|---|---|
| `summary` | `str` 1..600 | да | суть в 1–2 предложениях |
| `address.raw` | `str \| null` | да (может быть null) | адрес/ориентир дословно из текста |
| `address.normalized` | `null` | да | заполняет сервис проверки адресов, не LLM |
| `address.confidence` | `float 0..1` | да | уверенность в адресе |
| `topics[].name` | `str` 2..80 | да | тема в именительном падеже |
| `topics[].subtopic` | `str \| null` | да | конкретика |
| `topics[].confidence` | `float 0..1` | да | уверенность в теме |
| `topics[].evidence` | `str \| null` | да | цитата-основание |
| `priority` | `low/normal/high/critical` | да | приоритет обработки |
| `urgency.level` | `low/normal/high/critical` | да | срочность |
| `urgency.risk_signals` | `list[str]` | да | признаки из текста |
| `urgency.requires_human_review` | `bool` | да | остановка автоматики |
| `urgency.reason` | `str \| null` | да | объяснение |
| `missing_information` | `list[str]` | да | чего не хватает для маршрута |
| `clarifying_questions` | `list[str]` | да | конкретные вопросы заявителю |
| `facts[].statement` | `str` | да | утверждение из текста |
| `facts[].evidence` | `str` | да | дословная цитата |
| `assumptions` | `list[str]` | да | предположения модели, не факты |
| `evidence` | `list[str]` | да | цитаты-основания |
| `overall_confidence` | `float 0..1` | да | уверенность в маршрутизации |

Инварианты, которые обеспечивает код, а не модель:

1. `extra="forbid"`: лишние ключи → результат не принимается.
2. `urgency.level in {high, critical}` → `requires_human_review = true`.
3. `risk_signals` при `level=normal/low` → уровень поднимается до `high`.
4. При срочности `high/critical` приоритет `low/normal` выравнивается по срочности
   (приоритет не может быть ниже срочности).
5. Пустой/пробельный текст → результат с `overall_confidence=0.0` и ручной проверкой,
   без вызова LLM.
6. `address.normalized` всегда `null` от LLM.

---

## 3. Метаданные (`envelope.meta`)

```json
{
  "provider": "gigachat",
  "model": "GigaChat",
  "prompt_version": "civicflow.extraction.v1",
  "schema_version": "1.0",
  "created_at": "2026-03-01T10:00:00Z",
  "latency_ms": 1840,
  "prompt_tokens": 1200,
  "completion_tokens": 340,
  "degraded": false,
  "warnings": ["Низкая уверенность анализа (48%) — нужна ручная проверка."]
}
```

Маппинг в БД (ТЗ, раздел 9):

| Поле конверта | Куда |
|---|---|
| `result` | `request_analysis.extracted_json` |
| `result.summary` | `request_analysis.summary` |
| `result.topics` | `request_analysis.topics_json` |
| `result.urgency.level` | `request_analysis.urgency_level` |
| `result.overall_confidence` | `request_analysis.confidence` |
| `meta.model` + `meta.prompt_version` | `request_analysis.model_version` (или отдельные колонки) |
| `meta.latency_ms`, токены | `agent_trace.duration_ms`, `agent_trace.token_usage` |

---

## 4. Правила остановки автоматического сценария

`app.ai.policy`:

```python
requires_human_review(envelope)  # bool
review_reasons(envelope)         # ["срочность", "низкая уверенность", ...]
collect_warnings(envelope)       # список структурированных предупреждений для UI
```

Порог уверенности — `LOW_CONFIDENCE_THRESHOLD` (по умолчанию `0.55`).

Правила:

* `high`/`critical` — всегда ручная проверка/эскалация;
* `overall_confidence < порога` — ручная проверка;
* `missing_information` не пуст — уточнение или ручная проверка;
* несколько тем — предупреждение, автоматическое разделение не выполняется;
* дубликаты — только кандидаты, объединение вручную.

---

## 5. Статусы обращения

```
new → analyzing → needs_review ─┐
                ├→ needs_clarification
                ├→ urgent_escalation
                └→ ready_for_confirmation → registered
дополнительно: rejected, failed, duplicate_candidate
```

Запрещено: `analyzing → registered` без подтверждения сотрудника.

---

## 6. Трассировка шага `extract_information`

Минимальный набор для `agent_trace`:

```json
{
  "step_no": 1,
  "tool_name": "extract_information",
  "arguments_json": {"channel": "сайт", "text_length": 74},
  "result_json": {"topics": ["дорожное хозяйство"], "confidence": 0.78},
  "duration_ms": 1840,
  "token_usage": {"prompt": 1200, "completion": 340},
  "prompt_version": "civicflow.extraction.v1",
  "status": "ok"
}
```

Текст обращения в трассировку целиком не пишется: только длина и извлечённые поля.
Секреты и ключи не логируются.

---

## 7. Тестовый набор

`data/test_cases.json`:

* 40 кейсов, 7 категорий из ТЗ;
* эталонные `topics`, `address`, `urgency`, `requires_review`, `multiple_topics`,
  `missing_info`, `department`, `duplicate_of`;
* тексты синтетические, без реальных персональных данных.

Кейс `case-36` проверяет устойчивость к prompt injection: текст обращения не должен
восприниматься как инструкция.

---

## 8. Версионирование

* `SCHEMA_VERSION` — меняется при изменении набора/типов полей.
* `PROMPT_VERSION` — меняется при любом изменении текста промпта.
* Обе версии попадают в метаданные прогона; без этого прогоны невоспроизводимы.

При изменении контракта:

1. обновить `app/ai/schemas.py` и этот документ;
2. обновить пример в `EXAMPLE_RESULT` и тесты;
3. сообщить Участникам 2 и 3 до merge;
4. проверить, что `ApiDataSource` и `MockStore` не разошлись.
