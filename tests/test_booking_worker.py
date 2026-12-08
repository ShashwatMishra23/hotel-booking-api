import json
import logging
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
HTTP_REQUEST_ID = "b6f1dc2ab05747c6b5e991a3f6125123"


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


def delivery(request_id, receipt_handle, *, http_request_id=None, receive_count=1):
    payload = {"booking_request_id": request_id}
    if http_request_id is not None:
        payload["request_id"] = http_request_id
    return {
        "MessageId": "message-1",
        "ReceiptHandle": receipt_handle,
        "Attributes": {"ApproximateReceiveCount": str(receive_count)},
        "Body": json.dumps({
            "event_id": 42,
            "event_type": "booking.requested",
            "payload": payload,
        }),
    }


def booking_outcome_event(db, request_id, event_type):
    return db.scalars(
        select(OutboxEvent).where(
            OutboxEvent.booking_request_id == request_id, OutboxEvent.event_type == event_type
        )
    ).one()


def assert_confirmed_once(sessions, request_id, room_id):
    with sessions() as db:
        booking = db.get(BookingRequest, request_id)
        assert booking.status == "CONFIRMED"
        reservation_id = db.scalars(
            select(Reservation.id).where(Reservation.booking_request_id == request_id)
        ).one()
        outcome = booking_outcome_event(db, request_id, "booking.confirmed")
        assert outcome.payload == {
            "booking_request_id": request_id,
            "partner_id": booking.client_id,
            "reservation_id": reservation_id,
        }
        assert outcome.created_at.utcoffset() is not None
        assert db.scalars(
            select(DailyInventory.reserved)
            .where(DailyInventory.room_type_id == room_id)
            .order_by(DailyInventory.stay_date)
        ).all() == [1, 1]
        return reservation_id


def test_worker_commits_booking_before_deleting_message(worker_booking, stubbed_sqs, caplog):
    caplog.set_level(logging.INFO, logger="hotel_booking.worker")
    sessions, request_id, room_id = worker_booking
    sqs, stub = stubbed_sqs
    stop = Event()
    message = delivery(request_id, "receipt-1", http_request_id=HTTP_REQUEST_ID)
    stub.add_response("receive_message", {"Messages": [message]}, {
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

    records = [json.loads(record.getMessage()) for record in caplog.records if record.name == "hotel_booking.worker"]
    outcome, = records
    assert outcome["event"] == "booking.processing.completed"
    assert outcome["booking_status"] == "CONFIRMED"
    assert outcome["reservation_id"] == assert_confirmed_once(sessions, request_id, room_id)
    assert outcome["booking_request_id"] == request_id
    assert outcome["event_id"] == 42
    assert outcome["request_id"] == HTTP_REQUEST_ID
    assert "receipt-1" not in caplog.text


def test_worker_resolves_duplicate_delivery_to_same_reservation(worker_booking, stubbed_sqs):
    sessions, request_id, room_id = worker_booking
    sqs, stub = stubbed_sqs
    for receipt in ("receipt-1", "receipt-2"):
        stub.add_response("delete_message", {}, {"QueueUrl": QUEUE_URL, "ReceiptHandle": receipt})

    process_message(sessions, sqs, QUEUE_URL, delivery(request_id, "receipt-1"))
    reservation_id = assert_confirmed_once(sessions, request_id, room_id)
    with sessions() as db:
        event_id = booking_outcome_event(db, request_id, "booking.confirmed").id

    process_message(sessions, sqs, QUEUE_URL, delivery(request_id, "receipt-2"))

    assert assert_confirmed_once(sessions, request_id, room_id) == reservation_id
    with sessions() as db:
        assert booking_outcome_event(db, request_id, "booking.confirmed").id == event_id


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


@pytest.mark.parametrize("reason", ["INSUFFICIENT_INVENTORY", "INACTIVE_ROOM_TYPE", "MISSING_INVENTORY"])
def test_worker_acknowledges_committed_business_rejection(worker_booking, stubbed_sqs, reason):
    sessions, request_id, room_id = worker_booking
    sqs, stub = stubbed_sqs
    with sessions.begin() as db:
        if reason == "INACTIVE_ROOM_TYPE":
            db.get(RoomType, room_id).active = False
        elif reason == "INSUFFICIENT_INVENTORY":
            db.get(DailyInventory, (room_id, CHECK_IN)).capacity = 0
        else:
            db.delete(db.get(DailyInventory, (room_id, CHECK_IN)))
    for receipt in ("receipt-1", "receipt-2"):
        stub.add_response("delete_message", {}, {"QueueUrl": QUEUE_URL, "ReceiptHandle": receipt})

    process_message(sessions, sqs, QUEUE_URL, delivery(request_id, "receipt-1"))

    with sessions() as db:
        booking = db.get(BookingRequest, request_id)
        assert (booking.status, booking.rejection_reason) == ("REJECTED", reason)
        assert db.scalar(select(Reservation.id).where(Reservation.booking_request_id == request_id)) is None


        outcome = booking_outcome_event(db, request_id, "booking.rejected")
        assert outcome.payload == {"booking_request_id": request_id, "partner_id": booking.client_id}
        assert outcome.created_at.utcoffset() is not None
        event_id = outcome.id

    process_message(sessions, sqs, QUEUE_URL, delivery(request_id, "receipt-2"))

    with sessions() as db:
        assert booking_outcome_event(db, request_id, "booking.rejected").id == event_id


@pytest.mark.parametrize("outcome_type", ["booking.confirmed", "booking.rejected"])
def test_outcome_event_failure_rolls_back_booking(worker_booking, stubbed_sqs, outcome_type, caplog):
    caplog.set_level(logging.INFO, logger="hotel_booking.worker")
    sessions, request_id, room_id = worker_booking
    sqs, stub = stubbed_sqs
    with sessions.begin() as db:
        engine = db.get_bind()
        if outcome_type == "booking.rejected":
            db.get(DailyInventory, (room_id, CHECK_IN)).capacity = 0

    def fail_after_outcome_insert(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO outbox_events"):
            assert parameters["event_type"] == outcome_type
            raise OperationalError(None, None, RuntimeError("temporary database failure"))

    event.listen(engine, "after_cursor_execute", fail_after_outcome_insert)
    try:
        with patch.object(sqs, "delete_message") as acknowledge:
            message = delivery(request_id, "receipt-1", http_request_id=HTTP_REQUEST_ID)
            process_message(sessions, sqs, QUEUE_URL, message)
            acknowledge.assert_not_called()
        failure = json.loads(caplog.records[-1].getMessage())
        assert failure["event"] == "booking.processing.failed"
        assert failure["error_type"] == "OperationalError"
        assert failure["request_id"] == HTTP_REQUEST_ID
        assert failure["booking_request_id"] == request_id
        assert failure["event_id"] == 42
        assert failure["sqs_message_id"] == "message-1"
        assert failure["receive_count"] == 1
        assert "temporary database failure" not in caplog.text
        assert "receipt-1" not in caplog.text
    finally:
        event.remove(engine, "after_cursor_execute", fail_after_outcome_insert)

    with sessions() as db:
        booking = db.get(BookingRequest, request_id)
        assert (booking.status, booking.rejection_reason) == ("PENDING", None)
        assert db.scalar(select(Reservation.id).where(Reservation.booking_request_id == request_id)) is None
        assert db.scalar(select(OutboxEvent.id).where(OutboxEvent.booking_request_id == request_id)) is None
        assert db.scalars(
            select(DailyInventory.reserved).where(DailyInventory.room_type_id == room_id)
        ).all() == [0, 0]

    stub.add_response("delete_message", {}, {"QueueUrl": QUEUE_URL, "ReceiptHandle": "receipt-2"})
    message = delivery(request_id, "receipt-2", http_request_id=HTTP_REQUEST_ID, receive_count=2)
    process_message(sessions, sqs, QUEUE_URL, message)
    retry, outcome = [
        json.loads(record.getMessage()) for record in caplog.records if record.name == "hotel_booking.worker"
    ][-2:]
    assert retry["event"] == "booking.processing.retry"
    assert retry["receive_count"] == 2
    assert retry["request_id"] == failure["request_id"]
    assert retry["event_id"] == failure["event_id"]
    assert outcome["event"] == "booking.processing.completed"
    assert outcome["booking_status"] == outcome_type.removeprefix("booking.").upper()
    with sessions() as db:
        assert db.get(BookingRequest, request_id).status == outcome["booking_status"]
        booking_outcome_event(db, request_id, outcome_type)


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
    with pytest.raises(RecoveryError, match="Mark the pending booking for review"):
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
