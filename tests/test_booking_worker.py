import json
from datetime import date, datetime, timezone
from threading import Event
from unittest.mock import Mock, patch
from uuid import uuid4

import boto3
import pytest
from botocore.stub import Stubber
from sqlalchemy import delete, event, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from app.booking_recovery import RecoveryError, inspect_booking, mark_for_review, replay_booking
from app.booking_service import process_booking_request
from app.booking_worker import LONG_POLL_SECONDS, poll_messages, process_message
from app.models import BookingRequest, DailyInventory, OutboxEvent, Partner, Reservation, RoomType

QUEUE_URL = "https://sqs.us-east-1.amazonaws.com/123456789012/booking-requests"
CHECK_IN = date(2030, 1, 1)
CHECK_OUT = date(2030, 1, 3)
STAY_DATES = (CHECK_IN, date(2030, 1, 2))


@pytest.fixture
def worker_booking(db_session):
    engine = db_session.get_bind().engine
    sessions = sessionmaker(engine)
    with sessions.begin() as db:
        partner = Partner(id=f"worker-{uuid4().hex}")
        room = RoomType(name=f"worker-{uuid4().hex}")
        db.add_all([partner, room])
        db.flush()
        booking = BookingRequest(
            client_id=partner.id,
            idempotency_key=uuid4().hex,
            request_fingerprint="test-fingerprint",
            room_type_id=room.id,
            check_in=CHECK_IN,
            check_out=CHECK_OUT,
            quantity=1,
        )
        db.add(booking)
        db.add_all(DailyInventory(room_type_id=room.id, stay_date=day, capacity=1) for day in STAY_DATES)
        db.flush()
        request_id, room_id, partner_id = booking.id, room.id, partner.id
    try:
        yield sessions, request_id, room_id
    finally:
        with sessions.begin() as db:
            db.execute(delete(Reservation).where(Reservation.booking_request_id == request_id))
            db.execute(delete(OutboxEvent).where(OutboxEvent.booking_request_id == request_id))
            db.execute(delete(BookingRequest).where(BookingRequest.id == request_id))
            db.execute(delete(DailyInventory).where(DailyInventory.room_type_id == room_id))
            db.execute(delete(RoomType).where(RoomType.id == room_id))
            db.execute(delete(Partner).where(Partner.id == partner_id))


@pytest.fixture
def stubbed_sqs():
    sqs = boto3.client(
        "sqs",
        region_name="us-east-1",
        aws_access_key_id="testing",
        aws_secret_access_key="testing",
    )
    with Stubber(sqs) as stub:
        yield sqs, stub
        stub.assert_no_pending_responses()


def delivery(request_id, receipt_handle):
    return {
        "MessageId": "message-1",
        "ReceiptHandle": receipt_handle,
        "Attributes": {"ApproximateReceiveCount": "1"},
        "Body": json.dumps({
            "event_id": 42,
            "event_type": "booking.requested",
            "payload": {"booking_request_id": request_id},
        }),
    }


def assert_confirmed_once(sessions, request_id, room_id):
    with sessions() as db:
        assert db.get(BookingRequest, request_id).status == "CONFIRMED"
        reservation_id = db.scalars(
            select(Reservation.id).where(Reservation.booking_request_id == request_id)
        ).one()
        assert db.scalars(
            select(DailyInventory.reserved)
            .where(DailyInventory.room_type_id == room_id)
            .order_by(DailyInventory.stay_date)
        ).all() == [1, 1]
        return reservation_id


def test_worker_commits_booking_before_deleting_message(worker_booking, stubbed_sqs):
    sessions, request_id, room_id = worker_booking
    sqs, stub = stubbed_sqs
    stop = Event()
    stub.add_response("receive_message", {"Messages": [delivery(request_id, "receipt-1")]}, {
        "QueueUrl": QUEUE_URL,
        "MaxNumberOfMessages": 1,
        "MessageSystemAttributeNames": ["ApproximateReceiveCount"],
        "WaitTimeSeconds": LONG_POLL_SECONDS,
        "VisibilityTimeout": 60,
    })
    stub.add_response("delete_message", {}, {"QueueUrl": QUEUE_URL, "ReceiptHandle": "receipt-1"})
    delete_message = sqs.delete_message

    def acknowledge(**kwargs):
        assert_confirmed_once(sessions, request_id, room_id)
        stop.set()
        return delete_message(**kwargs)

    with patch.object(sqs, "delete_message", side_effect=acknowledge):
        poll_messages(sessions, sqs, QUEUE_URL, 60, stop)


def test_worker_resolves_duplicate_delivery_to_same_reservation(worker_booking, stubbed_sqs):
    sessions, request_id, room_id = worker_booking
    sqs, stub = stubbed_sqs
    for receipt in ("receipt-1", "receipt-2"):
        stub.add_response("delete_message", {}, {"QueueUrl": QUEUE_URL, "ReceiptHandle": receipt})

    process_message(sessions, sqs, QUEUE_URL, delivery(request_id, "receipt-1"))
    reservation_id = assert_confirmed_once(sessions, request_id, room_id)
    process_message(sessions, sqs, QUEUE_URL, delivery(request_id, "receipt-2"))

    assert assert_confirmed_once(sessions, request_id, room_id) == reservation_id


def test_worker_redelivers_after_crash_between_commit_and_ack(worker_booking, stubbed_sqs):
    sessions, request_id, room_id = worker_booking
    sqs, stub = stubbed_sqs

    with patch.object(sqs, "delete_message", side_effect=RuntimeError("worker crashed")):
        with pytest.raises(RuntimeError, match="worker crashed"):
            process_message(sessions, sqs, QUEUE_URL, delivery(request_id, "receipt-1"))

    reservation_id = assert_confirmed_once(sessions, request_id, room_id)
    stub.add_response("delete_message", {}, {"QueueUrl": QUEUE_URL, "ReceiptHandle": "receipt-2"})
    process_message(sessions, sqs, QUEUE_URL, delivery(request_id, "receipt-2"))

    assert assert_confirmed_once(sessions, request_id, room_id) == reservation_id


@pytest.mark.parametrize("reason", ["INSUFFICIENT_INVENTORY", "INACTIVE_ROOM_TYPE"])
def test_worker_acknowledges_committed_business_rejection(worker_booking, stubbed_sqs, reason):
    sessions, request_id, room_id = worker_booking
    sqs, stub = stubbed_sqs
    with sessions.begin() as db:
        if reason == "INACTIVE_ROOM_TYPE":
            db.get(RoomType, room_id).active = False
        else:
            db.get(DailyInventory, (room_id, CHECK_IN)).capacity = 0
    stub.add_response("delete_message", {}, {"QueueUrl": QUEUE_URL, "ReceiptHandle": "receipt-1"})

    process_message(sessions, sqs, QUEUE_URL, delivery(request_id, "receipt-1"))

    with sessions() as db:
        booking = db.get(BookingRequest, request_id)
        assert (booking.status, booking.rejection_reason) == ("REJECTED", reason)
        assert db.scalar(select(Reservation.id).where(Reservation.booking_request_id == request_id)) is None


def test_worker_leaves_message_unacknowledged_on_database_failure(worker_booking, stubbed_sqs):
    sessions, request_id, room_id = worker_booking
    sqs, stub = stubbed_sqs
    with sessions() as db:
        engine = db.get_bind()

    def fail_after_reservation_insert(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO reservations"):
            raise OperationalError(None, None, RuntimeError("temporary database failure"))

    event.listen(engine, "after_cursor_execute", fail_after_reservation_insert)
    try:
        with (
            patch.object(sqs, "delete_message") as acknowledge,
            patch("app.booking_worker.logger.warning") as warning,
        ):
            process_message(sessions, sqs, QUEUE_URL, delivery(request_id, "receipt-1"))
            acknowledge.assert_not_called()
            warning.assert_called_once_with(
                "Technical booking failure for request %s, event %s, SQS message %s, receive count %s (%s)",
                request_id, 42, "message-1", "1", "OperationalError",
            )
    finally:
        event.remove(engine, "after_cursor_execute", fail_after_reservation_insert)

    with sessions() as db:
        assert db.get(BookingRequest, request_id).status == "PENDING"
        assert db.scalar(select(Reservation.id).where(Reservation.booking_request_id == request_id)) is None

    stub.add_response("delete_message", {}, {"QueueUrl": QUEUE_URL, "ReceiptHandle": "receipt-2"})
    process_message(sessions, sqs, QUEUE_URL, delivery(request_id, "receipt-2"))
    assert_confirmed_once(sessions, request_id, room_id)


def test_worker_stops_without_processing_a_message_received_during_shutdown():
    stop = Event()
    sessions = Mock(spec=sessionmaker)
    sqs = Mock()

    def receive(**kwargs):
        stop.set()
        return {"Messages": [delivery(17, "receipt-1")]}

    sqs.receive_message.side_effect = receive
    poll_messages(sessions, sqs, QUEUE_URL, 60, stop)

    sqs.receive_message.assert_called_once()
    sessions.begin.assert_not_called()
    sqs.delete_message.assert_not_called()


@pytest.fixture
def dead_letter_booking(worker_booking):
    sessions, request_id, room_id = worker_booking
    with sessions.begin() as db:
        outbox = OutboxEvent(
            event_type="booking.requested",
            booking_request_id=request_id,
            payload={"booking_request_id": request_id},
            published_at=datetime.now(timezone.utc),
            attempt_count=1,
        )
        db.add(outbox)
        db.flush()
        event_id = outbox.id
    return sessions, request_id, room_id, event_id


def test_operator_marks_verified_booking_and_replays_once(dead_letter_booking):
    sessions, request_id, room_id, event_id = dead_letter_booking
    with sessions.begin() as db:
        assert mark_for_review(db, request_id, event_id).status == "NEEDS_REVIEW"

    with sessions.begin() as db:
        details = inspect_booking(db, request_id)
        assert details["status"] == "NEEDS_REVIEW"
        assert details["rejection_reason"] is None
        assert details["reservation_id"] is None
        outbox, = details["outbox_events"]
        assert outbox["event_id"] == event_id
        assert outbox["published_at"] is not None
        assert outbox["attempt_count"] == 1

        assert mark_for_review(db, request_id, event_id).status == "NEEDS_REVIEW"
        assert process_booking_request(db, request_id).status == "NEEDS_REVIEW"
        assert db.scalar(select(Reservation.id).where(Reservation.booking_request_id == request_id)) is None

    with sessions.begin() as db:
        replayed = replay_booking(db, request_id, event_id)
        assert replayed.status == "CONFIRMED"

    with sessions.begin() as db:
        assert replay_booking(db, request_id, event_id) == replayed
        assert mark_for_review(db, request_id, event_id) == replayed

    assert assert_confirmed_once(sessions, request_id, room_id) == replayed.reservation_id


def test_replay_technical_failure_keeps_booking_in_review(dead_letter_booking):
    sessions, request_id, room_id, event_id = dead_letter_booking
    with sessions.begin() as db:
        mark_for_review(db, request_id, event_id)

    def fail_after_reservation_insert(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO reservations"):
            raise OperationalError(None, None, RuntimeError("temporary database failure"))

    with sessions() as db:
        engine = db.get_bind()
    event.listen(engine, "after_cursor_execute", fail_after_reservation_insert)
    try:
        with pytest.raises(OperationalError):
            with sessions.begin() as db:
                replay_booking(db, request_id, event_id)
    finally:
        event.remove(engine, "after_cursor_execute", fail_after_reservation_insert)

    with sessions.begin() as db:
        booking = db.get(BookingRequest, request_id)
        assert (booking.status, booking.rejection_reason) == ("NEEDS_REVIEW", None)
        assert db.scalar(select(Reservation.id).where(Reservation.booking_request_id == request_id)) is None
        assert replay_booking(db, request_id, event_id).status == "CONFIRMED"

    assert_confirmed_once(sessions, request_id, room_id)


def test_recovery_requires_matching_event_and_review(dead_letter_booking):
    sessions, request_id, _, event_id = dead_letter_booking
    with pytest.raises(RecoveryError, match="does not identify"):
        with sessions.begin() as db:
            mark_for_review(db, request_id, -1)
    with pytest.raises(RecoveryError, match="mark the booking for review first"):
        with sessions.begin() as db:
            replay_booking(db, request_id, event_id)

    with sessions() as db:
        booking = db.get(BookingRequest, request_id)
        assert (booking.status, booking.rejection_reason) == ("PENDING", None)


def test_dead_letter_for_business_rejection_preserves_rejection(dead_letter_booking):
    sessions, request_id, room_id, event_id = dead_letter_booking
    with sessions.begin() as db:
        db.get(DailyInventory, (room_id, CHECK_IN)).capacity = 0
        rejected = process_booking_request(db, request_id)
        assert (rejected.status, rejected.rejection_reason) == ("REJECTED", "INSUFFICIENT_INVENTORY")

    with sessions.begin() as db:
        db.get(DailyInventory, (room_id, CHECK_IN)).capacity = 1
        assert mark_for_review(db, request_id, event_id) == rejected
        assert replay_booking(db, request_id, event_id) == rejected

    with sessions() as db:
        assert db.scalar(select(Reservation.id).where(Reservation.booking_request_id == request_id)) is None
