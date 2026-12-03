from uuid import uuid4

from fastapi.testclient import TestClient

from app.database import get_db
from app.main import app
from app.models import RoomType


def test_list_room_types_returns_active_and_excludes_inactive(db_session):
    suffix = uuid4().hex
    active = RoomType(name=f"active-{suffix}", description="Available", active=True)
    inactive = RoomType(name=f"inactive-{suffix}", active=False)
    db_session.add_all([active, inactive])
    db_session.flush()

    app.dependency_overrides[get_db] = lambda: db_session
    try:
        response = TestClient(app).get("/room-types")
    finally:
        app.dependency_overrides.pop(get_db, None)

    assert response.status_code == 200
    rooms = response.json()
    assert {"id": active.id, "name": active.name, "description": "Available", "active": True} in rooms
    assert all(room["id"] != inactive.id for room in rooms)
    assert all(room["active"] is True for room in rooms)
