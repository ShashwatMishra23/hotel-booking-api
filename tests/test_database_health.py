import json

from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError

from app.database import get_db
from app.main import app


class FakeSession:
    def __init__(self, fail=False):
        self.fail = fail

    def execute(self, statement):
        assert str(statement) == "SELECT 1"
        if self.fail:
            raise SQLAlchemyError("sensitive connection details")


def test_database_health_success():
    app.dependency_overrides[get_db] = lambda: FakeSession()
    try:
        response = TestClient(app).get("/health/database")
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}
    finally:
        app.dependency_overrides.clear()


def test_database_health_failure_is_generic(caplog):
    app.dependency_overrides[get_db] = lambda: FakeSession(fail=True)
    try:
        response = TestClient(app).get("/health/database")
        assert response.status_code == 503
        assert response.json() == {"detail": "Database unavailable"}
        failure = json.loads(caplog.records[-1].getMessage())
        assert failure["event"] == "api.request.failed"
        assert failure["route"] == "/health/database"
        assert failure["status_code"] == 503
        assert failure["request_id"] == response.headers["X-Request-ID"]
        assert "sensitive connection details" not in caplog.text
    finally:
        app.dependency_overrides.clear()
