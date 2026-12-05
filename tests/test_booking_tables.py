from datetime import date
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.schema import CreateSchema, DropSchema

from app.models import DEVELOPMENT_CLIENT_ID, BookingRequest, Reservation, RoomType


CHECK_IN = date(2030, 1, 2)
CHECK_OUT = date(2030, 1, 4)


@pytest.fixture
def booking_details(db_session):
    room = RoomType(name=f"booking-{uuid4().hex}")
    db_session.add(room)
    db_session.flush()
    return {
        "room_type_id": room.id,
        "check_in": CHECK_IN,
        "check_out": CHECK_OUT,
        "quantity": 1,
    }


@pytest.fixture
def request_details(booking_details):
    return {
        **booking_details,
        "idempotency_key": uuid4().hex,
        "request_fingerprint": "test-fingerprint",
    }


@pytest.fixture
def booking_request(db_session, request_details):
    request = BookingRequest(**request_details)
    db_session.add(request)
    db_session.flush()
    return request


@pytest.fixture
def reservation_details(booking_details, booking_request):
    return {**booking_details, "booking_request_id": booking_request.id}


def assert_constraint(db_session, row, constraint):
    with pytest.raises(IntegrityError) as error:
        with db_session.begin_nested():
            db_session.add(row)
            db_session.flush()

    assert error.value.orig.diag.constraint_name == constraint


def test_booking_defaults_and_reservation_lifecycle(db_session, booking_request, reservation_details):
    assert booking_request.client_id == DEVELOPMENT_CLIENT_ID
    assert booking_request.status == "PENDING"
    assert booking_request.rejection_reason is None
    assert booking_request.created_at.utcoffset() is not None
    assert booking_request.updated_at == booking_request.created_at

    booking_request.status = "CONFIRMED"
    reservation = Reservation(**reservation_details)
    db_session.add(reservation)
    db_session.flush()
    assert reservation.status == "CONFIRMED"
    assert reservation.created_at.utcoffset() is not None

    reservation.status = "CANCELLED"
    db_session.flush()
    db_session.refresh(reservation)
    assert reservation.status == "CANCELLED"
    assert booking_request.status == "CONFIRMED"


@pytest.mark.parametrize(
    ("override", "constraint"),
    [
        ({"quantity": 0}, "ck_booking_requests_positive_quantity"),
        ({"check_out": CHECK_IN}, "ck_booking_requests_date_order"),
        ({"check_out": date(2030, 1, 1)}, "ck_booking_requests_date_order"),
        ({"status": "CANCELLED"}, "ck_booking_requests_status"),
        ({"room_type_id": -1}, "fk_booking_requests_room_type"),
    ],
)
def test_rejects_invalid_booking_request(db_session, request_details, override, constraint):
    assert_constraint(db_session, BookingRequest(**(request_details | override)), constraint)


def test_idempotency_key_is_unique_per_client(db_session, request_details, booking_request):
    assert_constraint(
        db_session,
        BookingRequest(**(request_details | {"request_fingerprint": "different-fingerprint"})),
        "uq_booking_requests_client_key",
    )

    other_client = BookingRequest(**request_details, client_id="other-test-client")
    db_session.add(other_client)
    db_session.flush()
    assert other_client.id != booking_request.id


@pytest.mark.parametrize(
    ("override", "constraint"),
    [
        ({"quantity": -1}, "ck_reservations_positive_quantity"),
        ({"check_out": CHECK_IN}, "ck_reservations_date_order"),
        ({"check_out": date(2030, 1, 1)}, "ck_reservations_date_order"),
        ({"status": "PENDING"}, "ck_reservations_status"),
        ({"room_type_id": -1}, "fk_reservations_room_type"),
        ({"booking_request_id": -1}, "fk_reservations_booking_request"),
    ],
)
def test_rejects_invalid_reservation(db_session, reservation_details, override, constraint):
    assert_constraint(db_session, Reservation(**(reservation_details | override)), constraint)


def test_booking_request_can_have_only_one_reservation(db_session, reservation_details):
    db_session.add(Reservation(**reservation_details))
    db_session.flush()

    assert_constraint(
        db_session, Reservation(**reservation_details), "uq_reservations_booking_request"
    )


def test_booking_migration_upgrade_and_downgrade(db_session, monkeypatch):
    engine = db_session.get_bind().engine
    schema = f"booking_migration_{uuid4().hex}"
    options = engine.url.query.get("options", "")
    url = engine.url.update_query_dict({"options": f"{options} -csearch_path={schema}".strip()})
    monkeypatch.setenv("DATABASE_URL", url.render_as_string(hide_password=False))
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))

    with engine.begin() as connection:
        connection.execute(CreateSchema(schema))

    try:
        command.upgrade(config, "0003_daily_inventory")
        baseline_tables = {"alembic_version", "room_types", "daily_inventory"}
        assert set(inspect(engine).get_table_names(schema=schema)) == baseline_tables

        command.upgrade(config, "0004_booking_tables")
        assert set(inspect(engine).get_table_names(schema=schema)) == baseline_tables | {
            "booking_requests", "reservations"
        }
        command.check(config)

        command.downgrade(config, "0003_daily_inventory")
        assert set(inspect(engine).get_table_names(schema=schema)) == baseline_tables
        with engine.connect() as connection:
            assert connection.scalar(text(f"SELECT version_num FROM {schema}.alembic_version")) == (
                "0003_daily_inventory"
            )
    finally:
        with engine.begin() as connection:
            connection.execute(DropSchema(schema, cascade=True))
