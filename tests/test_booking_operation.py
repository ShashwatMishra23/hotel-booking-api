from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from threading import Event
from time import monotonic, sleep
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, event, insert, select, text
from sqlalchemy.orm import Session

from app import booking as booking_api
from app.booking import get_booking_client_id
from app.database import get_db
from app.main import app
from app.models import DEVELOPMENT_CLIENT_ID, BookingRequest, DailyInventory, Reservation, RoomType

CHECK_IN = date(2030, 1, 1)
SECOND_NIGHT = date(2030, 1, 2)
CHECK_OUT = date(2030, 1, 3)


@pytest.fixture
def client(db_session):
    def get_test_db():
        with Session(bind=db_session.get_bind(), join_transaction_mode="create_savepoint") as session:
            yield session

    app.dependency_overrides[get_db] = get_test_db
    try:
        with TestClient(app) as test_client:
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


def reserved_counts(db_session, room_id):
    return db_session.scalars(
        select(DailyInventory.reserved)
        .where(DailyInventory.room_type_id == room_id)
        .order_by(DailyInventory.stay_date)
    ).all()


def test_confirmed_booking_updates_every_night_and_creates_one_reservation(client, db_session, room_type):
    add_inventory(
        db_session, room_type.id, (CHECK_IN, 3, 1), (SECOND_NIGHT, 4, 0), (CHECK_OUT, 1, 1)
    )
    key = uuid4().hex

    response = post_booking(client, room_type.id, key=key)

    assert response.status_code == 201
    result = response.json()
    assert result["status"] == "CONFIRMED"
    assert result["rejection_reason"] is None
    assert reserved_counts(db_session, room_type.id) == [3, 2, 1]
    booking = db_session.get(BookingRequest, result["id"])
    assert booking.status == "CONFIRMED"
    assert booking.client_id == DEVELOPMENT_CLIENT_ID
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
    created = post_booking(client, room_type.id)
    assert created.status_code == 201
    request_id = created.json()["id"]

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


def test_rejected_request_lookup_includes_reason(client, room_type):
    created = post_booking(client, room_type.id)
    assert created.status_code == 201
    request_id = created.json()["id"]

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


def test_lookups_are_scoped_to_the_booking_client(client, db_session, room_type, monkeypatch):
    add_inventory(db_session, room_type.id, (CHECK_IN, 3, 0), (SECOND_NIGHT, 3, 0))
    created = post_booking(client, room_type.id)
    assert created.status_code == 201
    booking = created.json()
    assert booking["status"] == "CONFIRMED"
    monkeypatch.setitem(app.dependency_overrides, get_booking_client_id, lambda: "other-test-client")

    request = client.get(f"/booking-requests/{booking['id']}")
    reservation = client.get(f"/reservations/{booking['reservation_id']}")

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

    response = post_booking(client, room_type.id, check_out=check_out.isoformat())

    assert response.status_code == 201
    result = response.json()
    assert result == {
        "id": result["id"], "status": "REJECTED", "reservation_id": None, "rejection_reason": reason
    }
    booking = db_session.get(BookingRequest, result["id"])
    assert (booking.status, booking.rejection_reason) == ("REJECTED", reason)
    assert db_session.scalar(select(Reservation.id).where(Reservation.booking_request_id == booking.id)) is None
    assert reserved_counts(db_session, room_type.id) == expected_counts


def test_retry_returns_original_reservation_for_reordered_payload(client, db_session, room_type):
    add_inventory(db_session, room_type.id, (CHECK_IN, 2, 0), (SECOND_NIGHT, 2, 0))
    key = uuid4().hex

    original = post_booking(client, room_type.id, key=key)
    assert original.status_code == 201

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
    assert retry.json() == original.json()
    assert reserved_counts(db_session, room_type.id) == [2, 2]
    assert db_session.scalars(
        select(Reservation.id).where(Reservation.room_type_id == room_type.id)
    ).all() == [original.json()["reservation_id"]]


def test_retry_returns_rejection_even_after_inventory_is_added(client, db_session, room_type):
    key = uuid4().hex
    original = post_booking(client, room_type.id, key=key)
    assert original.status_code == 201
    assert original.json()["rejection_reason"] == "MISSING_INVENTORY"

    add_inventory(db_session, room_type.id, (CHECK_IN, 2, 0), (SECOND_NIGHT, 2, 0))
    retry = post_booking(client, room_type.id, key=key)

    assert retry.status_code == 200
    assert retry.json() == original.json()
    assert reserved_counts(db_session, room_type.id) == [0, 0]


def test_retry_reads_the_current_request_status(client, db_session, room_type):
    key = uuid4().hex
    original = post_booking(client, room_type.id, key=key)
    assert original.status_code == 201
    request = db_session.get(BookingRequest, original.json()["id"])
    request.status = "NEEDS_REVIEW"
    request.rejection_reason = None
    db_session.flush()

    retry = post_booking(client, room_type.id, key=key)

    assert retry.status_code == 200
    assert retry.json() == {
        "id": request.id, "status": "NEEDS_REVIEW", "reservation_id": None, "rejection_reason": None
    }


def test_clients_can_use_the_same_key_independently(client, db_session, room_type, monkeypatch):
    add_inventory(db_session, room_type.id, (CHECK_IN, 3, 0), (SECOND_NIGHT, 3, 0))
    key = uuid4().hex
    first = post_booking(client, room_type.id, key=key)
    monkeypatch.setitem(app.dependency_overrides, get_booking_client_id, lambda: "second-test-client")

    second = post_booking(client, room_type.id, key=key, quantity=1)
    retry = post_booking(client, room_type.id, key=key, quantity=1)

    assert first.status_code == second.status_code == 201
    assert retry.status_code == 200
    assert retry.json() == second.json()
    assert first.json()["id"] != second.json()["id"]
    assert first.json()["reservation_id"] != second.json()["reservation_id"]
    assert reserved_counts(db_session, room_type.id) == [3, 3]
    assert db_session.get(BookingRequest, first.json()["id"]).client_id == DEVELOPMENT_CLIENT_ID
    assert db_session.get(BookingRequest, second.json()["id"]).client_id == "second-test-client"


def test_duplicate_key_returns_conflict_without_allocating_again(client, db_session, room_type):
    add_inventory(db_session, room_type.id, (CHECK_IN, 5, 0), (SECOND_NIGHT, 5, 0))
    key = uuid4().hex

    assert post_booking(client, room_type.id, key=key).status_code == 201
    assert post_booking(client, room_type.id, key=key, quantity=1).status_code == 409
    assert post_booking(client, 2_147_483_647, key=key).status_code == 409
    assert reserved_counts(db_session, room_type.id) == [2, 2]
    assert db_session.scalars(
        select(BookingRequest.id).where(BookingRequest.room_type_id == room_type.id)
    ).one() is not None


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


def test_failure_after_writes_rolls_back_booking_and_inventory(client, db_session, room_type):
    add_inventory(db_session, room_type.id, (CHECK_IN, 3, 0), (SECOND_NIGHT, 3, 1))
    connection = db_session.get_bind()

    def fail_after_reservation_insert(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO reservations"):
            raise RuntimeError("simulated failure after reservation insert")

    key = uuid4().hex
    event.listen(connection, "after_cursor_execute", fail_after_reservation_insert)
    try:
        with pytest.raises(RuntimeError, match="simulated failure"):
            post_booking(client, room_type.id, key=key)
    finally:
        event.remove(connection, "after_cursor_execute", fail_after_reservation_insert)

    assert reserved_counts(db_session, room_type.id) == [0, 1]
    assert db_session.scalar(select(BookingRequest.id).where(BookingRequest.room_type_id == room_type.id)) is None
    assert db_session.scalar(select(Reservation.id).where(Reservation.room_type_id == room_type.id)) is None


    retry = post_booking(client, room_type.id, key=key)
    assert retry.status_code == 201
    assert retry.json()["status"] == "CONFIRMED"
    assert reserved_counts(db_session, room_type.id) == [2, 3]


@pytest.fixture
def before_check_in(monkeypatch):
    monkeypatch.setattr(booking_api, "hotel_today", lambda: CHECK_IN - timedelta(days=1))


def cancel_booking(client, reservation_id):
    return client.post(f"/reservations/{reservation_id}/cancel")


def test_cancellation_releases_each_night_once(client, db_session, room_type, before_check_in, monkeypatch):
    add_inventory(db_session, room_type.id, (CHECK_IN, 4, 1), (SECOND_NIGHT, 4, 0), (CHECK_OUT, 4, 1))
    booking = post_booking(client, room_type.id)
    assert booking.status_code == 201 and booking.json()["status"] == "CONFIRMED"
    reservation_id = booking.json()["reservation_id"]
    assert reserved_counts(db_session, room_type.id) == [3, 2, 1]

    cancelled = cancel_booking(client, reservation_id)
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "CANCELLED"
    assert reserved_counts(db_session, room_type.id) == [1, 0, 1]
    assert client.get(f"/reservations/{reservation_id}").json() == cancelled.json()
    assert client.get(f"/booking-requests/{booking.json()['id']}").json() == booking.json()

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
    monkeypatch.setattr(booking_api, "datetime", FrozenDateTime)
    add_inventory(db_session, room_type.id, (CHECK_IN, 2, 0), (SECOND_NIGHT, 2, 0))
    booking = post_booking(client, room_type.id)
    assert booking.status_code == 201
    reservation_id = booking.json()["reservation_id"]

    response = cancel_booking(client, reservation_id)

    assert response.status_code == expected_status
    if expected_status == 200:
        assert response.json()["status"] == "CANCELLED"
        assert reserved_counts(db_session, room_type.id) == [0, 0]
    else:
        assert response.json() == {"detail": "Cancellation is only allowed before check-in"}
        assert reserved_counts(db_session, room_type.id) == [2, 2]
        assert client.get(f"/reservations/{reservation_id}").json()["status"] == "CONFIRMED"


def test_cancel_unknown_or_other_clients_reservation_returns_404(client, db_session, room_type, monkeypatch):
    add_inventory(db_session, room_type.id, (CHECK_IN, 2, 0), (SECOND_NIGHT, 2, 0))
    booking = post_booking(client, room_type.id)
    assert booking.status_code == 201 and booking.json()["status"] == "CONFIRMED"
    monkeypatch.setitem(app.dependency_overrides, get_booking_client_id, lambda: "other-test-client")

    for reservation_id in (2_147_483_647, booking.json()["reservation_id"]):
        response = cancel_booking(client, reservation_id)
        assert response.status_code == 404
        assert response.json() == {"detail": "Reservation not found"}
    assert reserved_counts(db_session, room_type.id) == [2, 2]


@pytest.mark.parametrize("missing_night", [True, False], ids=["missing-night", "too-few-reserved"])
def test_invalid_inventory_prevents_partial_cancellation(
    client, db_session, room_type, before_check_in, missing_night
):
    add_inventory(db_session, room_type.id, (CHECK_IN, 2, 0), (SECOND_NIGHT, 2, 0))
    booking = post_booking(client, room_type.id)
    assert booking.status_code == 201 and booking.json()["status"] == "CONFIRMED"
    reservation_id = booking.json()["reservation_id"]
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


def test_cancellation_failure_rolls_back_inventory_and_status(client, db_session, room_type, before_check_in):
    add_inventory(db_session, room_type.id, (CHECK_IN, 2, 0), (SECOND_NIGHT, 2, 0))
    booking = post_booking(client, room_type.id)
    assert booking.status_code == 201 and booking.json()["status"] == "CONFIRMED"
    reservation_id = booking.json()["reservation_id"]
    connection = db_session.get_bind()

    def fail_after_reservation_update(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE reservations"):
            raise RuntimeError("simulated cancellation failure")

    event.listen(connection, "after_cursor_execute", fail_after_reservation_update)
    try:
        with pytest.raises(RuntimeError, match="simulated cancellation failure"):
            cancel_booking(client, reservation_id)
    finally:
        event.remove(connection, "after_cursor_execute", fail_after_reservation_update)

    assert reserved_counts(db_session, room_type.id) == [2, 2]
    assert client.get(f"/reservations/{reservation_id}").json()["status"] == "CONFIRMED"


@pytest.fixture
def concurrent_room(db_session):
    engine = db_session.get_bind().engine
    with engine.begin() as connection:
        room_id = connection.scalar(
            insert(RoomType).values(name=f"concurrent-room-{uuid4().hex}").returning(RoomType.id)
        )
        connection.execute(
            insert(DailyInventory),
            [
                {"room_type_id": room_id, "stay_date": day, "capacity": 1}
                for day in (CHECK_IN, SECOND_NIGHT)
            ],
        )

    def get_concurrent_db():
        with Session(engine) as session:
            yield session

    app.dependency_overrides[get_db] = get_concurrent_db
    try:
        yield engine, room_id
    finally:
        app.dependency_overrides.pop(get_db, None)
        with engine.begin() as connection:
            for model in (Reservation, BookingRequest, DailyInventory):
                connection.execute(delete(model).where(model.room_type_id == room_id))
            connection.execute(delete(RoomType).where(RoomType.id == room_id))


def inventory_lock(statement):
    return "FROM daily_inventory" in statement and "FOR UPDATE" in statement


def reservation_lock(statement):
    return "FROM reservations" in statement and "FOR UPDATE OF reservations" in statement


def run_contending_requests(engine, first_request, second_request, first_lock, second_wait):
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
        with TestClient(app) as test_client:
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
    ("same_key", "second_quantity", "expected_status"),
    [(False, 1, 201), (True, 1, 200), (True, 2, 409)],
    ids=["last-room", "same-key-and-details", "same-key-different-details"],
)
def test_concurrent_booking_requests(concurrent_room, same_key, second_quantity, expected_status):
    engine, room_id = concurrent_room
    first_key = uuid4().hex
    second_key = first_key if same_key else uuid4().hex

    def first_booking(client):
        return post_booking(client, room_id, key=first_key, check_out=SECOND_NIGHT.isoformat(), quantity=1)

    def second_booking(client):
        return post_booking(
            client, room_id, key=second_key, check_out=SECOND_NIGHT.isoformat(), quantity=second_quantity
        )

    def booking_insert(statement):
        return statement.startswith("INSERT INTO booking_requests")

    winner, loser = run_contending_requests(
        engine, first_booking, second_booking, inventory_lock, booking_insert if same_key else inventory_lock
    )

    assert winner.status_code == 201
    assert winner.json()["status"] == "CONFIRMED"
    assert loser.status_code == expected_status
    if expected_status == 200:
        assert loser.json() == winner.json()
    elif expected_status == 409:
        assert loser.json()["detail"] == "Idempotency key already used with different booking details"
    else:
        assert loser.json()["status"] == "REJECTED"
        assert loser.json()["rejection_reason"] == "INSUFFICIENT_INVENTORY"
    with Session(engine) as session:
        assert reserved_counts(session, room_id) == [1, 0]
        request_ids = session.scalars(
            select(BookingRequest.id).where(BookingRequest.room_type_id == room_id)
        ).all()
        assert len(request_ids) == (1 if same_key else 2)
        reservation_ids = session.scalars(
            select(Reservation.id).where(Reservation.room_type_id == room_id)
        ).all()
        assert reservation_ids == [winner.json()["reservation_id"]]


def book_last_rooms(room_id):
    with TestClient(app) as client:
        booking = post_booking(client, room_id, quantity=1)
    assert booking.status_code == 201 and booking.json()["status"] == "CONFIRMED"
    return booking.json()["reservation_id"]


def test_simultaneous_cancellations_release_each_night_once(concurrent_room, before_check_in):
    engine, room_id = concurrent_room
    reservation_id = book_last_rooms(room_id)

    def cancel(client):
        return cancel_booking(client, reservation_id)

    first, second = run_contending_requests(engine, cancel, cancel, reservation_lock, reservation_lock)

    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert first.json()["status"] == "CANCELLED"
    with Session(engine) as session:
        assert reserved_counts(session, room_id) == [0, 0]
        assert session.get(Reservation, reservation_id).status == "CANCELLED"


@pytest.mark.parametrize("cancel_locks_first", [True, False], ids=["cancellation-first", "booking-first"])
def test_booking_competing_with_cancellation(concurrent_room, before_check_in, cancel_locks_first):
    engine, room_id = concurrent_room
    reservation_id = book_last_rooms(room_id)

    def cancel(client):
        return cancel_booking(client, reservation_id)

    def rebook(client):
        return post_booking(client, room_id, quantity=1)

    if cancel_locks_first:
        cancellation, booking = run_contending_requests(engine, cancel, rebook, inventory_lock, inventory_lock)
    else:
        booking, cancellation = run_contending_requests(engine, rebook, cancel, inventory_lock, inventory_lock)

    assert cancellation.status_code == 200
    assert cancellation.json()["status"] == "CANCELLED"
    assert booking.status_code == 201
    replacement = booking.json()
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
