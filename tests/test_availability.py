from datetime import date, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.database import get_db
from app.main import app
from app.models import DailyInventory, RoomType


@pytest.fixture
def client(db_session):
    app.dependency_overrides[get_db] = lambda: db_session
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.pop(get_db, None)


@pytest.fixture
def room_type(db_session):
    room = RoomType(name=f"availability-{uuid4().hex}")
    db_session.add(room)
    db_session.flush()
    return room


def add_inventory(db_session, room_type, nights):
    db_session.add_all(
        DailyInventory(room_type_id=room_type.id, stay_date=night, capacity=capacity, reserved=reserved)
        for night, capacity, reserved in nights
    )
    db_session.flush()


def request_availability(client, room_type_id, check_in, check_out):
    return client.get(
        "/availability",
        params={"room_type_id": room_type_id, "check_in": check_in, "check_out": check_out},
    )


@pytest.mark.parametrize(("reserved", "expected"), [(2, 3), (5, 0)])
def test_one_night_excludes_checkout_date(client, db_session, room_type, reserved, expected):
    check_in = date(2030, 1, 1)
    check_out = date(2030, 1, 2)
    add_inventory(db_session, room_type, [(check_in, 5, reserved), (check_out, 1, 1)])

    response = request_availability(client, room_type.id, check_in, check_out)

    assert response.status_code == 200
    assert response.json() == {"available": expected}


def test_multi_night_stay_returns_lowest_available_count(client, db_session, room_type):
    add_inventory(
        db_session,
        room_type,
        [(date(2030, 1, 1), 5, 2), (date(2030, 1, 2), 6, 5), (date(2030, 1, 3), 8, 4)],
    )

    response = request_availability(client, room_type.id, date(2030, 1, 1), date(2030, 1, 4))

    assert response.status_code == 200
    assert response.json() == {"available": 1}


def test_missing_night_returns_error_even_with_inventory_on_checkout(client, db_session, room_type):
    add_inventory(
        db_session,
        room_type,
        [(date(2030, 1, 1), 5, 2), (date(2030, 1, 3), 8, 4), (date(2030, 1, 4), 8, 4)],
    )

    response = request_availability(client, room_type.id, date(2030, 1, 1), date(2030, 1, 4))

    assert response.status_code == 404
    assert response.json() == {"detail": "Inventory missing for one or more requested nights"}


@pytest.mark.parametrize("check_out", ["2030-01-02", "2030-01-01"])
def test_checkout_must_follow_checkin(client, room_type, check_out):
    response = request_availability(client, room_type.id, "2030-01-02", check_out)

    assert response.status_code == 422
    assert response.json() == {"detail": "check_out must be after check_in"}


def test_rejects_invalid_calendar_date(client, room_type):
    response = request_availability(client, room_type.id, "2030-02-30", "2030-03-02")

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["query", "check_in"]


def test_allows_stay_of_exactly_thirty_nights(client, db_session, room_type):
    check_in = date(2030, 1, 1)
    nights = [(check_in + timedelta(days=day), 5, 2) for day in range(30)]
    add_inventory(db_session, room_type, nights)

    response = request_availability(client, room_type.id, check_in, date(2030, 1, 31))

    assert response.status_code == 200
    assert response.json() == {"available": 3}


def test_rejects_stay_longer_than_thirty_nights(client, room_type):
    response = request_availability(client, room_type.id, "2030-01-01", "2030-02-01")

    assert response.status_code == 422
    assert response.json() == {"detail": "Stay cannot exceed 30 nights"}


def test_unknown_room_type_returns_error(client, db_session, room_type):
    room_type_id = room_type.id
    db_session.delete(room_type)
    db_session.flush()

    response = request_availability(client, room_type_id, "2030-01-01", "2030-01-02")

    assert response.status_code == 404
    assert response.json() == {"detail": "Room type not found"}
