"""Ошибки БД (ТЗ п. 12): понятный ответ 503 в едином формате, без падения и утечки деталей."""

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.agent.state import AgentState
from app.api.deps import get_agent
from app.db.session import get_db
from app.main import create_app
from tests.conftest import NORMAL


@pytest.fixture
def down_client(tmp_path) -> Iterator[TestClient]:
    """Приложение, у которого БД недоступна (файл в несуществующем каталоге)."""
    engine = create_engine(f"sqlite:///{tmp_path / 'нет-такого-каталога' / 'db.sqlite'}")
    factory = sessionmaker(bind=engine)
    app = create_app()

    def _get_db() -> Iterator[Session]:
        with factory() as s:
            yield s

    app.dependency_overrides[get_db] = _get_db
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c
    engine.dispose()


def _assert_db_unavailable(r) -> None:
    assert r.status_code == 503, r.text
    body = r.json()
    assert body["code"] == "DB_UNAVAILABLE"
    assert set(body) == {"code", "message", "details", "request_id"}
    assert body["request_id"] == r.headers["X-Request-ID"]
    # наружу не уходят ни трейсбек, ни SQL, ни путь к файлу БД
    assert "Traceback" not in r.text and "sqlite" not in r.text.lower() and "SELECT" not in r.text


def test_readiness_reports_db_down(down_client):
    assert down_client.get("/health").status_code == 200  # процесс жив
    _assert_db_unavailable(down_client.get("/health/ready"))


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "/api/v1/requests", None),
        ("GET", "/api/v1/requests/1", None),
        ("POST", "/api/v1/requests", {"raw_text": NORMAL, "source_channel": "web"}),
        ("GET", "/api/v1/departments", None),
        ("GET", "/api/v1/analytics/summary", None),
    ],
)
def test_api_returns_503_when_db_down(down_client, method, path, body):
    _assert_db_unavailable(down_client.request(method, path, json=body))


class _DbFailsAgent:
    """БД «падает» посреди работы агента."""

    name = "db_fails"

    def run(self, state: AgentState, tools):
        tools.call("analyze_text")
        raise OperationalError("UPDATE ...", {}, Exception("server closed the connection unexpectedly"))


def test_db_error_during_analysis_marks_failed_and_allows_retry(client, create, override_agent):
    rid = create(NORMAL)["id"]
    override_agent(_DbFailsAgent())
    r = client.post(f"/api/v1/requests/{rid}/analyze")
    assert r.status_code == 503 and r.json()["code"] == "DB_UNAVAILABLE"
    assert "server closed" not in r.text

    detail = client.get(f"/api/v1/requests/{rid}").json()
    assert detail["request"]["status"] == "failed"
    assert detail["request"]["registration_number"] is None  # ничего не зарегистрировано
    run = client.get(f"/api/v1/requests/{rid}/trace").json()["runs"][0]
    assert run["status"] == "failed" and "БД" in run["error"]

    # БД снова доступна — повторный анализ из failed проходит
    client.app.dependency_overrides.pop(get_agent)
    retry = client.post(f"/api/v1/requests/{rid}/analyze")
    assert retry.status_code == 200 and retry.json()["status"] == "needs_review"
