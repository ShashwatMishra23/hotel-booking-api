from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.schema import CreateSchema, DropSchema

from app.booking_worker import process_message
from app.models import BookingRequest, OutboxEvent, Partner, Reservation, RoomType
from app.outbox_publisher import publish_next_event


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
def request_details(db_session, booking_details):
    partner = Partner(id=f"test-partner-{uuid4().hex}")
    db_session.add(partner)
    db_session.flush()
    return {
        "client_id": partner.id,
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


def test_booking_defaults_and_reservation_lifecycle(db_session, booking_request, reservation_details, request_details):
    assert booking_request.client_id == request_details['client_id']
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
        ({"client_id": "unknown-partner"}, "fk_booking_requests_partner"),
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

    other_partner = Partner(id=f"test-partner-{uuid4().hex}")
    db_session.add(other_partner)
    db_session.flush()
    other_client = BookingRequest(**(request_details | {"client_id": other_partner.id}))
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


def test_outbox_event_defaults_and_publication(db_session, booking_request, reservation_details):
    reservation = Reservation(**reservation_details)
    db_session.add(reservation)
    db_session.flush()

    booking_event = OutboxEvent(
        event_type="booking.requested",
        booking_request_id=booking_request.id,
        payload={"quantity": 1, "stay": {"nights": 2}},
    )
    reservation_event = OutboxEvent(
        event_type="reservation.confirmed",
        reservation_id=reservation.id,
        payload={"reservation_id": reservation.id},
    )
    db_session.add_all([booking_event, reservation_event])
    db_session.flush()
    db_session.refresh(booking_event)
    db_session.refresh(reservation_event)

    assert booking_event.id != reservation_event.id
    assert booking_event.event_type == "booking.requested"
    assert booking_event.booking_request_id == booking_request.id
    assert booking_event.reservation_id is None
    assert booking_event.payload == {"quantity": 1, "stay": {"nights": 2}}
    assert booking_event.created_at.utcoffset() is not None
    assert booking_event.published_at is None
    assert booking_event.attempt_count == 0
    assert booking_event.last_attempt_at is None
    assert booking_event.last_error is None
    assert reservation_event.reservation_id == reservation.id
    assert reservation_event.booking_request_id is None

    booking_event.attempt_count = 1
    booking_event.last_attempt_at = datetime.now(timezone.utc)
    booking_event.last_error = "Queue unavailable"
    db_session.flush()
    db_session.refresh(booking_event)
    assert booking_event.published_at is None
    assert booking_event.last_error == "Queue unavailable"

    published_at = datetime.now(timezone.utc)
    booking_event.attempt_count = 2
    booking_event.last_attempt_at = published_at
    booking_event.last_error = None
    booking_event.published_at = published_at
    db_session.flush()
    db_session.refresh(booking_event)
    assert booking_event.attempt_count == 2
    assert booking_event.last_attempt_at == published_at
    assert booking_event.published_at == published_at
    assert booking_event.last_error is None


@pytest.mark.parametrize(
    ("override", "constraint"),
    [
        ({"booking_request_id": None}, "ck_outbox_events_one_related_record"),
        ({"reservation_id": -1}, "ck_outbox_events_one_related_record"),
        ({"booking_request_id": -1}, "fk_outbox_events_booking_request"),
        ({"booking_request_id": None, "reservation_id": -1}, "fk_outbox_events_reservation"),
        ({"attempt_count": -1}, "ck_outbox_events_attempt_count"),
    ],
)
def test_rejects_invalid_outbox_event(db_session, booking_request, override, constraint):
    details = {
        "event_type": "booking.requested",
        "booking_request_id": booking_request.id,
        "payload": {},
    }
    assert_constraint(db_session, OutboxEvent(**(details | override)), constraint)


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
        with engine.begin() as connection:
            room_type_id = connection.scalar(text(
                f"INSERT INTO {schema}.room_types (name) VALUES ('Legacy room') RETURNING id"
            ))
            request_id = connection.scalar(text(
                f"INSERT INTO {schema}.booking_requests "
                "(idempotency_key, request_fingerprint, room_type_id, check_in, check_out, quantity) "
                "VALUES ('legacy-claim', 'fingerprint', :room, '2030-01-02', '2030-01-04', 1) RETURNING id"
            ), {"room": room_type_id})

        command.upgrade(config, "0005_partner_auth")
        partner_tables = baseline_tables | {
            "booking_requests", "reservations", "partners"
        }
        assert set(inspect(engine).get_table_names(schema=schema)) == partner_tables
        with engine.connect() as connection:
            owner = connection.execute(text(
                f"SELECT partners.id, partners.credential_hash FROM {schema}.partners AS partners "
                f"JOIN {schema}.booking_requests AS booking ON booking.client_id = partners.id "
                "WHERE booking.id = :id"
            ), {"id": request_id}).one()
            assert owner == ("development-client", None)

        command.upgrade(config, "head")
        inspector = inspect(engine)
        assert set(inspector.get_table_names(schema=schema)) == partner_tables | {"outbox_events"}
        indexes = inspector.get_indexes("outbox_events", schema=schema)
        unpublished_index = next(index for index in indexes if index["name"] == "ix_outbox_events_unpublished")
        assert unpublished_index["column_names"] == ["created_at", "id"]
        assert unpublished_index["dialect_options"]["postgresql_where"].strip("()") == "published_at IS NULL"
        command.check(config)

        legacy_engine = create_engine(url)
        sessions = sessionmaker(legacy_engine)
        try:
            with sessions.begin() as db:
                intake = db.scalars(select(OutboxEvent)).one()
                assert intake.event_type == "booking.requested"
                assert intake.payload == {"booking_request_id": request_id}
                assert intake.published_at is None
                event_id = intake.id

            # Reapplying the backfill preserves the ID and does not add another event.
            command.downgrade(config, "0007_booking_outcomes")
            command.upgrade(config, "head")
            with sessions.begin() as db:
                assert db.scalars(select(OutboxEvent.id)).one() == event_id
                db.execute(text(
                    "INSERT INTO daily_inventory (room_type_id, stay_date, capacity) VALUES "
                    "(:room, '2030-01-02', 1), (:room, '2030-01-03', 1)"
                ), {"room": room_type_id})
                sqs = Mock()
                assert publish_next_event(db, sqs, "test-queue")

            process_message(sessions, sqs, "test-queue", {
                "ReceiptHandle": "backfilled",
                "Body": sqs.send_message.call_args.kwargs["MessageBody"],
            })
            sqs.delete_message.assert_called_once()
            with sessions() as db:
                assert db.get(BookingRequest, request_id).status == "CONFIRMED"
                assert db.scalars(
                    select(Reservation).where(Reservation.booking_request_id == request_id)
                ).one().status == "CONFIRMED"
        finally:
            legacy_engine.dispose()

        command.downgrade(config, "0005_partner_auth")
        assert set(inspect(engine).get_table_names(schema=schema)) == partner_tables
        with engine.connect() as connection:
            assert connection.scalar(text(
                f"SELECT client_id FROM {schema}.booking_requests WHERE id = :id"
            ), {"id": request_id}) == "development-client"

        command.downgrade(config, "0004_booking_tables")
        assert "partners" not in inspect(engine).get_table_names(schema=schema)
        with engine.connect() as connection:
            assert connection.scalar(text(
                f"SELECT client_id FROM {schema}.booking_requests WHERE id = :id"
            ), {"id": request_id}) == "development-client"

        command.downgrade(config, "0003_daily_inventory")
        assert set(inspect(engine).get_table_names(schema=schema)) == baseline_tables
        with engine.connect() as connection:
            assert connection.scalar(text(f"SELECT version_num FROM {schema}.alembic_version")) == (
                "0003_daily_inventory"
            )
    finally:
        with engine.begin() as connection:
            connection.execute(DropSchema(schema, cascade=True))
