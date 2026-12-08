import json
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from secrets import token_urlsafe
from threading import Barrier, Event
from time import monotonic, sleep
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, event, insert, select, text
from sqlalchemy.orm import Session, sessionmaker

from app import booking as booking_api
from app import booking_service
from app.auth import hash_credential
from app.booking_service import process_booking_request
from app.booking_worker import process_message
from app.database import get_db
from app.main import app
from app.models import BookingRequest, DailyInventory, OutboxEvent, Partner, Reservation, RoomType
from app.provision_partner import provision_partner

CHECK_IN = date(2030, 1, 1)
SECOND_NIGHT = date(2030, 1, 2)
CHECK_OUT = date(2030, 1, 3)


def provision_test_partner(db):
    partner_id = f"test-partner-{uuid4().hex}"
    credential = provision_partner(db, partner_id, rotate=False)
    assert credential is not None
    return partner_id, {"Authorization": f"Bearer {credential}"}


@pytest.fixture
def partner(db_session):
    return provision_test_partner(db_session)


@pytest.fixture
def other_partner(db_session):
    return provision_test_partner(db_session)


@pytest.fixture
def client(db_session, partner):
    def get_test_db():
        with Session(bind=db_session.get_bind(), join_transaction_mode="create_savepoint") as session:
            yield session

    app.dependency_overrides[get_db] = get_test_db
    try:
        with TestClient(app, headers=partner[1]) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.pop(get_db, None)


@pytest.fixture
def room_type(db_session):
    room = RoomType(name=f"booking-operation-{uuid4().hex}")
    db_session.add(room)
    db_session.flush()
    return room


def add_inventory(db_session, room_id, *nights):
    db_session.add_all(
        DailyInventory(room_type_id=room_id, stay_date=day, capacity=capacity, reserved=reserved)
        for day, capacity, reserved in nights
    )
    db_session.flush()


def post_booking(client, room_id, *, key=None, **overrides):
    return client.post(
        "/booking-requests",
        headers={"Idempotency-Key": key if key is not None else uuid4().hex},
        json={
            "room_type_id": room_id,
            "check_in": CHECK_IN.isoformat(),
            "check_out": CHECK_OUT.isoformat(),
            "quantity": 2,
            **overrides,
        },
    )


def submit_booking(client, room_id, **kwargs):
    response = post_booking(client, room_id, **kwargs)
    assert response.status_code == 202, response.text
    return response.json()


def reserved_counts(db_session, room_id):
    return db_session.scalars(
        select(DailyInventory.reserved)
        .where(DailyInventory.room_type_id == room_id)
        .order_by(DailyInventory.stay_date)
    ).all()


def test_intake_records_pending_request_and_outbox_for_processing(client, partner, db_session, room_type, caplog):
    caplog.set_level(logging.INFO, logger="hotel_booking.api")
    add_inventory(
        db_session, room_type.id, (CHECK_IN, 3, 1), (SECOND_NIGHT, 4, 0), (CHECK_OUT, 1, 1)
    )
    key = uuid4().hex

    response = post_booking(client, room_type.id, key=key)
    assert response.status_code == 202
    http_request_id = response.headers["X-Request-ID"]
    accepted = response.json()
    request_id = accepted["id"]
    assert accepted == {
        "id": request_id,
        "status": "PENDING",
        "reservation_id": None,
        "rejection_reason": None,
        "status_url": f"/booking-requests/{request_id}",
    }
    lookup = client.get(accepted["status_url"])
    assert lookup.status_code == 200
    assert lookup.json() == {key: value for key, value in accepted.items() if key != "status_url"}
    booking = db_session.get(BookingRequest, request_id)
    assert booking.status == "PENDING"
    requested_event = db_session.scalars(
        select(OutboxEvent).where(OutboxEvent.booking_request_id == request_id)
    ).one()
    assert requested_event.event_type == "booking.requested"
    assert requested_event.payload == {"booking_request_id": request_id, "request_id": http_request_id}
    intake, = [
        json.loads(record.getMessage())
        for record in caplog.records
        if record.name == "hotel_booking.api" and http_request_id in record.getMessage()
    ]
    assert intake["event"] == "api.request.completed"
    assert intake["request_id"] == http_request_id
    assert intake["booking_request_id"] == request_id
    assert intake["event_id"] == requested_event.id
    assert intake["booking_status"] == "PENDING"
    assert intake["route"] == "/booking-requests"
    assert intake["status_code"] == 202
    assert partner[1]["Authorization"] not in caplog.text
    assert partner[1]["Authorization"].split()[-1] not in caplog.text
    assert key not in caplog.text
    assert requested_event.published_at is None
    assert requested_event.attempt_count == 0
    assert reserved_counts(db_session, room_type.id) == [1, 0, 1]
    assert db_session.scalar(select(Reservation.id).where(Reservation.booking_request_id == request_id)) is None

    result = process_booking_request(db_session, request_id).model_dump()
    assert result["status"] == "CONFIRMED"
    assert result["rejection_reason"] is None
    assert reserved_counts(db_session, room_type.id) == [3, 2, 1]
    booking = db_session.get(BookingRequest, result["id"])
    assert booking.status == "CONFIRMED"
    assert booking.client_id == partner[0]
    assert booking.idempotency_key == key
    assert len(booking.request_fingerprint) == 64
    reservation = db_session.scalars(
        select(Reservation).where(Reservation.booking_request_id == booking.id)
    ).one()
    assert reservation.id == result["reservation_id"]
    assert reservation.status == "CONFIRMED"
    assert (reservation.room_type_id, reservation.check_in, reservation.check_out, reservation.quantity) == (
        room_type.id, CHECK_IN, CHECK_OUT, 2
    )


@pytest.mark.parametrize("reservation_status", ["CONFIRMED", "CANCELLED"])
def test_confirmed_request_links_to_existing_reservation(client, db_session, room_type, reservation_status):
    add_inventory(db_session, room_type.id, (CHECK_IN, 3, 0), (SECOND_NIGHT, 3, 0))
    accepted = submit_booking(client, room_type.id)
    request_id = accepted["id"]
    process_booking_request(db_session, request_id)

    request = client.get(f"/booking-requests/{request_id}")

    assert request.status_code == 200
    reservation_id = request.json()["reservation_id"]
    assert reservation_id is not None
    assert request.json() == {
        "id": request_id,
        "status": "CONFIRMED",
        "reservation_id": reservation_id,
        "rejection_reason": None,
    }
    if reservation_status == "CANCELLED":
        db_session.get(Reservation, reservation_id).status = reservation_status
        db_session.flush()

    response = client.get(f"/reservations/{reservation_id}")

    assert response.status_code == 200
    reservation = response.json()
    assert datetime.fromisoformat(reservation["created_at"]).utcoffset() is not None
    assert reservation == {
        "id": reservation_id,
        "booking_request_id": request_id,
        "room_type_id": room_type.id,
        "check_in": CHECK_IN.isoformat(),
        "check_out": CHECK_OUT.isoformat(),
        "quantity": 2,
        "status": reservation_status,
        "created_at": reservation["created_at"],
    }


def test_rejected_request_lookup_includes_reason(client, db_session, room_type):
    accepted = submit_booking(client, room_type.id)
    request_id = accepted["id"]
    process_booking_request(db_session, request_id)

    response = client.get(f"/booking-requests/{request_id}")

    assert response.status_code == 200
    assert response.json() == {
        "id": request_id,
        "status": "REJECTED",
        "reservation_id": None,
        "rejection_reason": "MISSING_INVENTORY",
    }


@pytest.mark.parametrize(
    ("resource", "detail"),
    [("booking-requests", "Booking request not found"), ("reservations", "Reservation not found")],
)
def test_lookup_unknown_id_returns_404(client, db_session, resource, detail):
    response = client.get(f"/{resource}/2147483647")

    assert response.status_code == 404
    assert response.json() == {"detail": detail}


def test_other_partner_cannot_read_booking_or_reservation(client, other_partner, db_session, room_type):
    add_inventory(db_session, room_type.id, (CHECK_IN, 3, 0), (SECOND_NIGHT, 3, 0))
    accepted = submit_booking(client, room_type.id)
    booking = process_booking_request(db_session, accepted["id"]).model_dump()
    assert booking["status"] == "CONFIRMED"
    with TestClient(app, headers=other_partner[1]) as other_client:
        request = other_client.get(f"/booking-requests/{booking['id']}")
        reservation = other_client.get(f"/reservations/{booking['reservation_id']}")

    assert request.status_code == 404
    assert request.json() == {"detail": "Booking request not found"}
    assert reservation.status_code == 404
    assert reservation.json() == {"detail": "Reservation not found"}


@pytest.mark.parametrize(
    ("nights", "reason", "expected_counts"),
    [
        ([(CHECK_IN, 3, 2)], "INSUFFICIENT_INVENTORY", [2]),
        ([(CHECK_IN, 3, 0), (SECOND_NIGHT, 3, 2)], "INSUFFICIENT_INVENTORY", [0, 2]),
        ([(CHECK_IN, 3, 0), (CHECK_OUT, 3, 0)], "MISSING_INVENTORY", [0, 0]),
    ],
)
def test_rejected_booking_preserves_all_inventory(
    client, db_session, room_type, nights, reason, expected_counts
):
    add_inventory(db_session, room_type.id, *nights)
    check_out = SECOND_NIGHT if len(nights) == 1 else CHECK_OUT

    accepted = submit_booking(client, room_type.id, check_out=check_out.isoformat())
    result = process_booking_request(db_session, accepted["id"]).model_dump()
    assert result == {
        "id": result["id"], "status": "REJECTED", "reservation_id": None, "rejection_reason": reason
    }
    booking = db_session.get(BookingRequest, result["id"])
    assert (booking.status, booking.rejection_reason) == ("REJECTED", reason)
    assert db_session.scalar(select(Reservation.id).where(Reservation.booking_request_id == booking.id)) is None
    assert reserved_counts(db_session, room_type.id) == expected_counts


def test_retry_returns_original_reservation_for_reordered_payload(client, db_session, room_type, caplog):
    caplog.set_level(logging.INFO, logger="hotel_booking.api")
    add_inventory(db_session, room_type.id, (CHECK_IN, 2, 0), (SECOND_NIGHT, 2, 0))
    key = uuid4().hex

    accepted = submit_booking(client, room_type.id, key=key)
    original = process_booking_request(db_session, accepted["id"])

    room_type.active = False
    db_session.flush()
    retry = client.post(
        "/booking-requests",
        headers={"Idempotency-Key": key},
        json={
            "quantity": 2,
            "check_out": CHECK_OUT.isoformat(),
            "check_in": CHECK_IN.isoformat(),
            "room_type_id": room_type.id,
        },
    )

    assert retry.status_code == 200
    assert retry.json() == {**original.model_dump(), "status_url": accepted["status_url"]}
    retry_log = json.loads(caplog.records[-1].getMessage())
    assert retry_log["request_id"] == retry.headers["X-Request-ID"]
    assert retry_log["booking_request_id"] == original.id
    assert retry_log["booking_status"] == "CONFIRMED"
    assert retry_log["replayed"] is True
    assert reserved_counts(db_session, room_type.id) == [2, 2]
    assert db_session.scalars(
        select(Reservation.id).where(Reservation.room_type_id == room_type.id)
    ).all() == [original.reservation_id]


def test_retry_returns_rejection_even_after_inventory_is_added(client, db_session, room_type):
    key = uuid4().hex
    accepted = submit_booking(client, room_type.id, key=key)
    original = process_booking_request(db_session, accepted["id"])
    assert original.rejection_reason == "MISSING_INVENTORY"

    add_inventory(db_session, room_type.id, (CHECK_IN, 2, 0), (SECOND_NIGHT, 2, 0))
    retry = post_booking(client, room_type.id, key=key)

    assert retry.status_code == 200
    assert retry.json() == {**original.model_dump(), "status_url": accepted["status_url"]}
    assert reserved_counts(db_session, room_type.id) == [0, 0]


def test_retry_reads_the_current_request_status(client, db_session, room_type):
    key = uuid4().hex
    original = post_booking(client, room_type.id, key=key)
    assert original.status_code == 202
    request = db_session.get(BookingRequest, original.json()["id"])
    request.status = "NEEDS_REVIEW"
    request.rejection_reason = None
    db_session.flush()

    retry = post_booking(client, room_type.id, key=key)

    assert retry.status_code == 200
    assert retry.json() == {
        "id": request.id, "status": "NEEDS_REVIEW", "reservation_id": None, "rejection_reason": None,
        "status_url": original.json()["status_url"],
    }


def test_partners_can_use_the_same_key_independently(client, partner, other_partner, db_session, room_type):
    add_inventory(db_session, room_type.id, (CHECK_IN, 3, 0), (SECOND_NIGHT, 3, 0))
    key = uuid4().hex
    first = post_booking(client, room_type.id, key=key, client_id=other_partner[0])

    with TestClient(app, headers=other_partner[1]) as other_client:
        second = post_booking(other_client, room_type.id, key=key, quantity=1)
        retry = post_booking(other_client, room_type.id, key=key, quantity=1)

    assert first.status_code == second.status_code == 202
    assert retry.status_code == 200
    assert retry.json() == second.json()
    assert first.json()["id"] != second.json()["id"]
    assert first.json()["status"] == second.json()["status"] == "PENDING"
    request_ids = [first.json()["id"], second.json()["id"]]
    assert sorted(db_session.scalars(
        select(OutboxEvent.booking_request_id).where(OutboxEvent.booking_request_id.in_(request_ids))
    )) == sorted(request_ids)
    assert reserved_counts(db_session, room_type.id) == [0, 0]
    assert db_session.get(BookingRequest, first.json()["id"]).client_id == partner[0]
    assert db_session.get(BookingRequest, second.json()["id"]).client_id == other_partner[0]


@pytest.mark.parametrize(
    "authorization",
    [None, "Basic invalid", "Bearer malformed", f"Bearer {token_urlsafe(32)}"],
    ids=["missing", "wrong-scheme", "malformed", "unknown"],
)
def test_booking_routes_require_valid_partner_credentials(client, room_type, authorization):
    headers = {"Authorization": authorization} if authorization else {}
    with TestClient(app, headers=headers) as unauthenticated:
        responses = [
            post_booking(unauthenticated, room_type.id),
            unauthenticated.get("/booking-requests/1"),
            unauthenticated.get("/reservations/1"),
            unauthenticated.post("/reservations/1/cancel"),
        ]

    for response in responses:
        assert response.status_code == 401
        assert response.headers["WWW-Authenticate"] == "Bearer"
        assert response.json() == {"detail": "Missing or invalid partner credential"}


def test_credential_rotation_keeps_booking_owner(client, partner, db_session, room_type):
    partner_id, headers = partner
    original_credential = headers["Authorization"].split()[1]
    assert db_session.get(Partner, partner_id).credential_hash == hash_credential(original_credential)
    request_key = uuid4().hex
    initial = post_booking(client, room_type.id, key=request_key)
    assert initial.status_code == 202
    path = f"/booking-requests/{initial.json()['id']}"

    assert provision_partner(db_session, partner_id, rotate=False) is None
    assert client.get(path).status_code == 200
    replacement = provision_partner(db_session, partner_id, rotate=True)
    assert replacement is not None and replacement != original_credential
    assert client.get(path).status_code == 401
    with TestClient(app, headers={"Authorization": f"Bearer {replacement}"}) as rotated:
        assert rotated.get(path).json() == {
            key: value for key, value in initial.json().items() if key != "status_url"
        }
        retry = post_booking(rotated, room_type.id, key=request_key)
        assert retry.status_code == 200
        assert retry.json() == initial.json()


def test_duplicate_key_returns_conflict_without_creating_another_event(client, db_session, room_type):
    add_inventory(db_session, room_type.id, (CHECK_IN, 5, 0), (SECOND_NIGHT, 5, 0))
    key = uuid4().hex

    accepted = submit_booking(client, room_type.id, key=key)
    assert post_booking(client, room_type.id, key=key, quantity=1).status_code == 409
    assert post_booking(client, 2_147_483_647, key=key).status_code == 409
    assert reserved_counts(db_session, room_type.id) == [0, 0]
    request_id = db_session.scalars(
        select(BookingRequest.id).where(BookingRequest.room_type_id == room_type.id)
    ).one()
    assert request_id == accepted["id"]
    assert db_session.scalars(
        select(OutboxEvent.booking_request_id).where(OutboxEvent.booking_request_id == request_id)
    ).one() == request_id


@pytest.mark.parametrize(
    "overrides",
    [
        {"quantity": 0},
        {"quantity": 1.5},
        {"room_type_id": 0},
        {"check_in": "2030-02-30"},
        {"check_out": CHECK_IN.isoformat()},
        {"check_out": "2030-02-01"},
    ],
)
def test_invalid_booking_input_returns_422(client, room_type, overrides):
    room_id = overrides.get("room_type_id", room_type.id)
    details = {key: value for key, value in overrides.items() if key != "room_type_id"}
    assert post_booking(client, room_id, **details).status_code == 422


def test_elapsed_stay_is_rejected_at_intake(client, db_session, room_type, monkeypatch):
    monkeypatch.setattr(booking_api, "hotel_today", lambda: CHECK_OUT + timedelta(days=1))
    add_inventory(db_session, room_type.id, (CHECK_IN, 2, 0), (SECOND_NIGHT, 2, 0))

    response = post_booking(client, room_type.id)

    assert response.status_code == 422
    assert response.json() == {"detail": "check_in cannot be before the hotel's current date"}
    assert reserved_counts(db_session, room_type.id) == [0, 0]
    assert db_session.scalar(select(BookingRequest).where(BookingRequest.room_type_id == room_type.id)) is None
    assert db_session.scalar(
        select(OutboxEvent)
        .join(BookingRequest, OutboxEvent.booking_request_id == BookingRequest.id)
        .where(BookingRequest.room_type_id == room_type.id)
    ) is None


def test_worker_rejects_a_stay_that_expires_while_queued(client, db_session, room_type, monkeypatch):
    current_day = CHECK_IN
    monkeypatch.setattr(booking_api, "hotel_today", lambda: current_day)
    monkeypatch.setattr(booking_service, "hotel_today", lambda: current_day)
    add_inventory(db_session, room_type.id, (CHECK_IN, 2, 0), (SECOND_NIGHT, 2, 0))
    key = uuid4().hex
    accepted = submit_booking(client, room_type.id, key=key)
    intake = db_session.scalars(
        select(OutboxEvent).where(OutboxEvent.booking_request_id == accepted["id"])
    ).one()
    message = {
        "ReceiptHandle": "elapsed",
        "Body": json.dumps({"event_id": intake.id, "event_type": intake.event_type, "payload": intake.payload}),
    }

    current_day = CHECK_OUT + timedelta(days=1)
    sessions = sessionmaker(bind=db_session.get_bind(), join_transaction_mode="create_savepoint")
    sqs = Mock()
    process_message(sessions, sqs, "test-queue", message)

    sqs.delete_message.assert_called_once_with(QueueUrl="test-queue", ReceiptHandle="elapsed")
    assert client.get(accepted["status_url"]).json() == {
        "id": accepted["id"],
        "status": "REJECTED",
        "reservation_id": None,
        "rejection_reason": "CHECK_IN_PASSED",
    }
    assert reserved_counts(db_session, room_type.id) == [0, 0]
    assert db_session.scalar(select(Reservation.id).where(Reservation.booking_request_id == accepted["id"])) is None
    assert db_session.scalars(
        select(OutboxEvent.event_type)
        .where(OutboxEvent.booking_request_id == accepted["id"])
        .order_by(OutboxEvent.id)
    ).all() == ["booking.requested", "booking.rejected"]

    replay = post_booking(client, room_type.id, key=key)
    assert replay.status_code == 200
    assert replay.json()["id"] == accepted["id"]
    assert replay.json()["rejection_reason"] == "CHECK_IN_PASSED"


def test_idempotency_key_is_required(client, room_type):
    response = client.post(
        "/booking-requests",
        json={
            "room_type_id": room_type.id,
            "check_in": CHECK_IN.isoformat(),
            "check_out": CHECK_OUT.isoformat(),
            "quantity": 1,
        },
    )
    assert response.status_code == 422
    assert post_booking(client, room_type.id, key="   ").status_code == 422


def test_unknown_and_inactive_room_types_return_404(client, db_session, room_type):
    assert post_booking(client, 2_147_483_647).status_code == 404

    room_type.active = False
    db_session.flush()
    assert post_booking(client, room_type.id).status_code == 404


def test_processing_failure_rolls_back_reservation_and_inventory(client, db_session, room_type):
    add_inventory(db_session, room_type.id, (CHECK_IN, 3, 0), (SECOND_NIGHT, 3, 1))
    request_id = submit_booking(client, room_type.id)["id"]
    connection = db_session.get_bind()

    def fail_after_reservation_insert(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO reservations"):
            raise RuntimeError("simulated failure after reservation insert")

    event.listen(connection, "after_cursor_execute", fail_after_reservation_insert)
    try:
        with pytest.raises(RuntimeError, match="simulated failure"):
            with db_session.begin_nested():
                process_booking_request(db_session, request_id)
    finally:
        event.remove(connection, "after_cursor_execute", fail_after_reservation_insert)

    assert reserved_counts(db_session, room_type.id) == [0, 1]
    assert db_session.get(BookingRequest, request_id).status == "PENDING"
    assert db_session.scalar(select(Reservation.id).where(Reservation.room_type_id == room_type.id)) is None


    assert process_booking_request(db_session, request_id).status == "CONFIRMED"
    assert reserved_counts(db_session, room_type.id) == [2, 3]


@pytest.fixture
def before_check_in(monkeypatch):
    monkeypatch.setattr(booking_api, "hotel_today", lambda: CHECK_IN - timedelta(days=1))


def cancel_booking(client, reservation_id):
    return client.post(f"/reservations/{reservation_id}/cancel")


def test_cancellation_releases_each_night_once(
    client, db_session, room_type, before_check_in, monkeypatch, caplog
):
    caplog.set_level(logging.INFO, logger="hotel_booking.api")
    add_inventory(db_session, room_type.id, (CHECK_IN, 4, 1), (SECOND_NIGHT, 4, 0), (CHECK_OUT, 4, 1))
    accepted = submit_booking(client, room_type.id)
    booking = process_booking_request(db_session, accepted["id"])
    assert booking.status == "CONFIRMED"
    reservation_id = booking.reservation_id
    assert reserved_counts(db_session, room_type.id) == [3, 2, 1]

    cancelled = cancel_booking(client, reservation_id)
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "CANCELLED"
    outcome = db_session.scalars(cancellation_event_query(booking.id)).one()
    cancellation_log = json.loads(caplog.records[-1].getMessage())
    assert cancellation_log["request_id"] == cancelled.headers["X-Request-ID"]
    assert cancellation_log["booking_request_id"] == booking.id
    assert cancellation_log["event_id"] == outcome.id
    assert cancellation_log["booking_status"] == "CANCELLED"
    assert reserved_counts(db_session, room_type.id) == [1, 0, 1]
    assert client.get(f"/reservations/{reservation_id}").json() == cancelled.json()
    assert client.get(accepted["status_url"]).json() == booking.model_dump()

    monkeypatch.setattr(booking_api, "hotel_today", lambda: CHECK_OUT)
    repeated = cancel_booking(client, reservation_id)

    assert repeated.status_code == 200
    assert repeated.json() == cancelled.json()
    assert reserved_counts(db_session, room_type.id) == [1, 0, 1]


@pytest.mark.parametrize(
    ("hotel_timezone", "expected_status"),
    [("America/Los_Angeles", 200), ("Asia/Tokyo", 409)],
)
def test_cancellation_cutoff_uses_hotel_date(
    client, db_session, room_type, monkeypatch, hotel_timezone, expected_status
):
    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2030, 1, 1, 1, tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setenv("HOTEL_TIMEZONE", hotel_timezone)
    monkeypatch.setattr(booking_service, "datetime", FrozenDateTime)
    add_inventory(db_session, room_type.id, (CHECK_IN, 2, 0), (SECOND_NIGHT, 2, 0))
    accepted = submit_booking(client, room_type.id)
    booking = process_booking_request(db_session, accepted["id"])
    reservation_id = booking.reservation_id

    response = cancel_booking(client, reservation_id)

    assert response.status_code == expected_status
    if expected_status == 200:
        assert response.json()["status"] == "CANCELLED"
        assert reserved_counts(db_session, room_type.id) == [0, 0]
    else:
        assert response.json() == {"detail": "Cancellation is only allowed before check-in"}
        assert reserved_counts(db_session, room_type.id) == [2, 2]
        assert client.get(f"/reservations/{reservation_id}").json()["status"] == "CONFIRMED"


def test_cancel_unknown_or_other_partners_reservation_returns_404(client, other_partner, db_session, room_type):
    add_inventory(db_session, room_type.id, (CHECK_IN, 2, 0), (SECOND_NIGHT, 2, 0))
    accepted = submit_booking(client, room_type.id)
    booking = process_booking_request(db_session, accepted["id"])
    assert booking.status == "CONFIRMED"
    with TestClient(app, headers=other_partner[1]) as other_client:
        for reservation_id in (2_147_483_647, booking.reservation_id):
            response = cancel_booking(other_client, reservation_id)
            assert response.status_code == 404
            assert response.json() == {"detail": "Reservation not found"}
    assert reserved_counts(db_session, room_type.id) == [2, 2]


@pytest.mark.parametrize("missing_night", [True, False], ids=["missing-night", "too-few-reserved"])
def test_invalid_inventory_prevents_partial_cancellation(
    client, db_session, room_type, before_check_in, missing_night
):
    add_inventory(db_session, room_type.id, (CHECK_IN, 2, 0), (SECOND_NIGHT, 2, 0))
    accepted = submit_booking(client, room_type.id)
    booking = process_booking_request(db_session, accepted["id"])
    assert booking.status == "CONFIRMED"
    reservation_id = booking.reservation_id
    inventory = db_session.get(DailyInventory, (room_type.id, SECOND_NIGHT))
    if missing_night:
        db_session.delete(inventory)
    else:
        inventory.reserved = 1
    db_session.flush()
    counts_before = reserved_counts(db_session, room_type.id)

    response = cancel_booking(client, reservation_id)

    assert response.status_code == 409
    assert response.json() == {"detail": "Reservation inventory could not be released"}
    assert reserved_counts(db_session, room_type.id) == counts_before
    assert client.get(f"/reservations/{reservation_id}").json()["status"] == "CONFIRMED"


def test_cancellation_event_failure_rolls_back_cancellation(concurrent_room, before_check_in):
    engine, room_id, headers = concurrent_room
    reservation_id = book_last_rooms(engine, room_id, headers)

    def fail_after_outcome_insert(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO outbox_events"):
            assert parameters["event_type"] == "booking.cancelled"
            raise RuntimeError("simulated cancellation failure")

    event.listen(engine, "after_cursor_execute", fail_after_outcome_insert)
    try:
        with TestClient(app, headers=headers) as client:
            with pytest.raises(RuntimeError, match="simulated cancellation failure"):
                cancel_booking(client, reservation_id)
    finally:
        event.remove(engine, "after_cursor_execute", fail_after_outcome_insert)

    with Session(engine) as session:
        assert reserved_counts(session, room_id) == [1, 1]
        reservation = session.get(Reservation, reservation_id)
        assert reservation.status == "CONFIRMED"
        assert session.scalar(cancellation_event_query(reservation.booking_request_id)) is None


@pytest.fixture
def concurrent_room(db_session, request):
    engine = db_session.get_bind().engine
    capacity = getattr(request, "param", 1)
    with Session(engine) as session, session.begin():
        partner_id, headers = provision_test_partner(session)
        connection = session.connection()
        room_id = connection.scalar(
            insert(RoomType).values(name=f"concurrent-room-{uuid4().hex}").returning(RoomType.id)
        )
        connection.execute(
            insert(DailyInventory),
            [
                {"room_type_id": room_id, "stay_date": day, "capacity": capacity}
                for day in (CHECK_IN, SECOND_NIGHT)
            ],
        )

    def get_concurrent_db():
        with Session(engine) as session:
            yield session

    app.dependency_overrides[get_db] = get_concurrent_db
    try:
        yield engine, room_id, headers
    finally:
        app.dependency_overrides.pop(get_db, None)
        with engine.begin() as connection:
            connection.execute(delete(OutboxEvent).where(
                OutboxEvent.booking_request_id.in_(
                    select(BookingRequest.id).where(BookingRequest.room_type_id == room_id)
                )
            ))
            for model in (Reservation, BookingRequest, DailyInventory):
                connection.execute(delete(model).where(model.room_type_id == room_id))
            connection.execute(delete(RoomType).where(RoomType.id == room_id))
            connection.execute(delete(Partner).where(Partner.id == partner_id))


def inventory_lock(statement):
    return "FROM daily_inventory" in statement and "FOR UPDATE" in statement


def reservation_lock(statement):
    return "FROM reservations" in statement and "FOR UPDATE OF reservations" in statement


def run_contending_requests(engine, headers, first_request, second_request, first_lock, second_wait):
    first_locked = Event()
    second_started = Event()
    let_first_finish = Event()
    pids = {}

    def track_waiter(conn, cursor, statement, parameters, context, executemany):
        if first_locked.is_set() and second_wait(statement):
            pids["second"] = conn.connection.driver_connection.info.backend_pid
            second_started.set()

    def hold_first_lock(conn, cursor, statement, parameters, context, executemany):
        if not first_locked.is_set() and first_lock(statement):
            pids["first"] = conn.connection.driver_connection.info.backend_pid
            first_locked.set()
            assert let_first_finish.wait(15), "First request was never released"

    def send(request):
        with TestClient(app, headers=headers) as test_client:
            return request(test_client)

    event.listen(engine, "before_cursor_execute", track_waiter)
    event.listen(engine, "after_cursor_execute", hold_first_lock)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(send, first_request)
            try:
                assert first_locked.wait(5), "First request never acquired its lock"
                second = pool.submit(send, second_request)
                assert second_started.wait(5), "Second request never reached the contended SQL statement"
                with engine.connect() as connection:
                    deadline = monotonic() + 5
                    while not connection.scalar(
                        text("SELECT :first = ANY(pg_blocking_pids(:second))"), pids
                    ):
                        assert monotonic() < deadline, "Second request did not wait for the first"
                        sleep(0.02)
            finally:
                let_first_finish.set()

            return first.result(timeout=5), second.result(timeout=5)
    finally:
        event.remove(engine, "before_cursor_execute", track_waiter)
        event.remove(engine, "after_cursor_execute", hold_first_lock)


@pytest.mark.parametrize(
    ("second_quantity", "expected_status"),
    [(1, 200), (2, 409)],
    ids=["same-key-and-details", "same-key-different-details"],
)
def test_concurrent_booking_submissions_create_one_event(concurrent_room, second_quantity, expected_status):
    engine, room_id, headers = concurrent_room
    key = uuid4().hex

    def first_booking(client):
        return post_booking(client, room_id, key=key, quantity=1)

    def second_booking(client):
        return post_booking(client, room_id, key=key, quantity=second_quantity)

    winner, loser = run_contending_requests(
        engine, headers, first_booking, second_booking,
        lambda statement: statement.startswith("INSERT INTO outbox_events"),
        lambda statement: statement.startswith("INSERT INTO booking_requests"),
    )

    assert winner.status_code == 202
    assert winner.json()["status"] == "PENDING"
    assert loser.status_code == expected_status
    if expected_status == 200:
        assert loser.json() == winner.json()
    else:
        assert loser.json()["detail"] == "Idempotency key already used with different booking details"

    with Session(engine) as session:
        assert reserved_counts(session, room_id) == [0, 0]
        request_id = session.scalars(
            select(BookingRequest.id).where(BookingRequest.room_type_id == room_id)
        ).one()
        assert request_id == winner.json()["id"]
        assert session.scalars(
            select(OutboxEvent.booking_request_id).where(OutboxEvent.booking_request_id == request_id)
        ).one() == request_id


def test_commit_failure_rolls_back_request_and_outbox(concurrent_room):
    engine, room_id, headers = concurrent_room
    key = uuid4().hex
    inserted_request_ids = []

    def force_commit_failure(conn, cursor, statement, parameters, context, executemany):
        if not statement.startswith("INSERT INTO outbox_events"):
            return
        inserted_request_ids.append(parameters["booking_request_id"])
        conn.exec_driver_sql(
            "CREATE TEMP TABLE booking_commit_test (id integer PRIMARY KEY, "
            "parent_id integer REFERENCES booking_commit_test DEFERRABLE INITIALLY DEFERRED) "
            "ON COMMIT DROP"
        )
        conn.exec_driver_sql("INSERT INTO booking_commit_test VALUES (1, 2)")

    event.listen(engine, "after_cursor_execute", force_commit_failure)
    try:
        with TestClient(app, headers=headers, raise_server_exceptions=False) as client:
            response = post_booking(client, room_id, key=key, quantity=1)
    finally:
        event.remove(engine, "after_cursor_execute", force_commit_failure)

    assert response.status_code == 500
    failed_request_id, = inserted_request_ids
    with Session(engine) as session:
        assert session.get(BookingRequest, failed_request_id) is None
        assert session.scalar(
            select(OutboxEvent.id).where(OutboxEvent.booking_request_id == failed_request_id)
        ) is None

    with TestClient(app, headers=headers) as client:
        accepted = submit_booking(client, room_id, key=key, quantity=1)
    with Session(engine) as session:
        request = session.get(BookingRequest, accepted["id"])
        assert request.status == "PENDING"
        assert session.scalars(
            select(OutboxEvent).where(OutboxEvent.booking_request_id == request.id)
        ).one().event_type == "booking.requested"


def test_concurrent_processing_of_same_pending_request(concurrent_room):
    engine, room_id, headers = concurrent_room
    with TestClient(app, headers=headers) as client:
        request_id = submit_booking(client, room_id, quantity=1)["id"]

    def process(_client):
        with Session(engine) as session, session.begin():
            request = session.get(BookingRequest, request_id)
            assert request.status == "PENDING"
            return process_booking_request(session, request_id)

    def request_lock(statement):
        return "FROM booking_requests" in statement and "FOR UPDATE" in statement

    first, second = run_contending_requests(engine, headers, process, process, inventory_lock, request_lock)

    assert first == second
    assert first.id == request_id
    assert first.status == "CONFIRMED"
    with Session(engine) as session:
        assert reserved_counts(session, room_id) == [1, 1]
        assert session.scalars(
            select(Reservation.id).where(Reservation.booking_request_id == request_id)
        ).all() == [first.reservation_id]


@pytest.mark.parametrize("concurrent_room", [5], indirect=True)
def test_concurrent_booking_prevents_overbooking(concurrent_room):
    engine, room_id, headers = concurrent_room
    request_count = 100
    start = Barrier(request_count)
    key_prefix = uuid4().hex
    keys = [f"{key_prefix}-{index}" for index in range(request_count)]

    def book(key):
        with TestClient(app, headers=headers) as client:
            start.wait(timeout=30)
            accepted = submit_booking(client, room_id, key=key, quantity=1)
        with Session(engine) as session, session.begin():
            return process_booking_request(session, accepted["id"]).model_dump()

    with ThreadPoolExecutor(max_workers=request_count) as pool:
        results = list(pool.map(book, keys))
    confirmed = [result for result in results if result["status"] == "CONFIRMED"]
    rejected = [result for result in results if result["status"] == "REJECTED"]
    assert len(confirmed) == 5
    assert len(rejected) == 95
    assert all(result["reservation_id"] is not None for result in confirmed)
    assert all(
        result["rejection_reason"] == "INSUFFICIENT_INVENTORY" and result["reservation_id"] is None
        for result in rejected
    )

    with Session(engine) as session:
        inventory = session.execute(
            select(DailyInventory.stay_date, DailyInventory.capacity, DailyInventory.reserved)
            .where(DailyInventory.room_type_id == room_id)
            .order_by(DailyInventory.stay_date)
        ).all()
        assert [row.stay_date for row in inventory] == [CHECK_IN, SECOND_NIGHT]
        for row in inventory:
            assert 0 <= row.reserved <= row.capacity
            assert row.reserved == row.capacity == 5

        reservations = session.execute(
            select(Reservation.id, Reservation.booking_request_id, Reservation.status)
            .where(Reservation.room_type_id == room_id)
        ).all()
        assert len(reservations) == len(confirmed)
        assert set(reservations) == {
            (result["reservation_id"], result["id"], "CONFIRMED") for result in confirmed
        }


def book_last_rooms(engine, room_id, headers):
    with TestClient(app, headers=headers) as client:
        accepted = submit_booking(client, room_id, quantity=1)
    with Session(engine) as session, session.begin():
        booking = process_booking_request(session, accepted["id"])
    assert booking.status == "CONFIRMED"
    return booking.reservation_id


def cancellation_event_query(request_id):
    return select(OutboxEvent).where(
        OutboxEvent.booking_request_id == request_id, OutboxEvent.event_type == "booking.cancelled"
    )


def test_simultaneous_cancellations_release_each_night_once(concurrent_room, before_check_in):
    engine, room_id, headers = concurrent_room
    reservation_id = book_last_rooms(engine, room_id, headers)

    def cancel(client):
        return cancel_booking(client, reservation_id)

    first, second = run_contending_requests(engine, headers, cancel, cancel, reservation_lock, reservation_lock)

    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert first.json()["status"] == "CANCELLED"
    with Session(engine) as session:
        assert reserved_counts(session, room_id) == [0, 0]
        reservation = session.get(Reservation, reservation_id)
        assert reservation.status == "CANCELLED"
        request_id = reservation.booking_request_id
        outcome = session.scalars(cancellation_event_query(request_id)).one()
        assert outcome.payload == {
            "booking_request_id": request_id,
            "reservation_id": reservation_id,
            "partner_id": session.get(BookingRequest, request_id).client_id,
        }
        assert outcome.created_at.utcoffset() is not None
        event_id = outcome.id

    with TestClient(app, headers=headers) as client:
        assert cancel_booking(client, reservation_id).json() == first.json()

    with Session(engine) as session:
        assert session.scalars(cancellation_event_query(request_id)).one().id == event_id


@pytest.mark.parametrize("cancel_locks_first", [True, False], ids=["cancellation-first", "booking-first"])
def test_booking_competing_with_cancellation(concurrent_room, before_check_in, cancel_locks_first):
    engine, room_id, headers = concurrent_room
    reservation_id = book_last_rooms(engine, room_id, headers)

    def cancel(client):
        return cancel_booking(client, reservation_id)

    with TestClient(app, headers=headers) as client:
        request_id = submit_booking(client, room_id, quantity=1)["id"]

    def rebook(_client):
        with Session(engine) as session, session.begin():
            return process_booking_request(session, request_id)

    if cancel_locks_first:
        cancellation, booking = run_contending_requests(engine, headers, cancel, rebook, inventory_lock, inventory_lock)
    else:
        booking, cancellation = run_contending_requests(engine, headers, rebook, cancel, inventory_lock, inventory_lock)

    assert cancellation.status_code == 200
    assert cancellation.json()["status"] == "CANCELLED"
    replacement = booking.model_dump()
    with Session(engine) as session:
        assert session.get(Reservation, reservation_id).status == "CANCELLED"
        if cancel_locks_first:
            assert replacement["status"] == "CONFIRMED"
            assert replacement["reservation_id"] != reservation_id
            assert reserved_counts(session, room_id) == [1, 1]
        else:
            assert replacement["status"] == "REJECTED"
            assert replacement["rejection_reason"] == "INSUFFICIENT_INVENTORY"
            assert reserved_counts(session, room_id) == [0, 0]
