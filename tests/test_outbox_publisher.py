import json
from datetime import date, datetime, timezone
from unittest.mock import Mock
from uuid import uuid4

import boto3
import pytest
from botocore.stub import Stubber
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.booking_recovery import replay_booking
from app.booking_worker import process_message
from app.models import BookingRequest, DailyInventory, OutboxEvent, Partner, Reservation, RoomType
from app.outbox_publisher import MAX_PUBLISH_ATTEMPTS, RECONCILE_DELAY, RETRY_DELAY, publish_next_event

QUEUE_URL = "https://sqs.us-east-1.amazonaws.com/123456789012/booking-requests"


@pytest.fixture
def outbox_event(db_session):
    partner = Partner(id=f"publisher-{uuid4().hex}")
    room = RoomType(name=f"publisher-{uuid4().hex}")
    db_session.add_all([partner, room])
    db_session.flush()
    booking = BookingRequest(
        client_id=partner.id,
        idempotency_key=uuid4().hex,
        request_fingerprint="test-fingerprint",
        room_type_id=room.id,
        check_in=date(2030, 1, 1),
        check_out=date(2030, 1, 2),
        quantity=1,
    )
    db_session.add(booking)
    db_session.flush()
    event = OutboxEvent(
        event_type="booking.requested",
        booking_request_id=booking.id,
        payload={"booking_request_id": booking.id},
    )
    db_session.add(event)
    db_session.flush()
    return event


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


def send_params(outbox_event):
    return {
        "QueueUrl": QUEUE_URL,
        "MessageBody": json.dumps({
            "event_id": outbox_event.id,
            "event_type": "booking.requested",
            "payload": {"booking_request_id": outbox_event.booking_request_id},
        }),
    }


def test_skips_fresh_publications_and_unrelated_events(db_session, outbox_event, stubbed_sqs):
    sqs, stub = stubbed_sqs
    unrelated_event = OutboxEvent(
        event_type="booking.reviewed",
        booking_request_id=outbox_event.booking_request_id,
        payload={},
    )
    db_session.add(unrelated_event)
    stub.add_response("send_message", {"MessageId": "first-message"}, send_params(outbox_event))

    assert publish_next_event(db_session, sqs, QUEUE_URL) is True
    db_session.flush()
    db_session.refresh(outbox_event)

    assert outbox_event.attempt_count == 1
    assert outbox_event.published_at >= outbox_event.last_attempt_at
    assert outbox_event.last_error is None
    assert db_session.get(BookingRequest, outbox_event.booking_request_id).status == "PENDING"
    assert publish_next_event(db_session, sqs, QUEUE_URL) is False
    assert unrelated_event.attempt_count == 0
    assert unrelated_event.published_at is None


def test_retries_temporary_failure_with_same_event_id(db_session, outbox_event, stubbed_sqs):
    sqs, stub = stubbed_sqs
    expected_params = send_params(outbox_event)
    stub.add_client_error(
        "send_message",
        service_error_code="ServiceUnavailable",
        http_status_code=503,
        expected_params=expected_params,
    )
    stub.add_response("send_message", {"MessageId": "retry-message"}, expected_params)

    assert publish_next_event(db_session, sqs, QUEUE_URL) is True
    db_session.flush()
    db_session.refresh(outbox_event)

    assert outbox_event.attempt_count == 1
    assert outbox_event.last_attempt_at is not None
    assert outbox_event.last_error == "ServiceUnavailable"
    assert outbox_event.published_at is None
    assert publish_next_event(db_session, sqs, QUEUE_URL) is False

    outbox_event.last_attempt_at = datetime.now(timezone.utc) - RETRY_DELAY
    db_session.flush()
    assert publish_next_event(db_session, sqs, QUEUE_URL) is True
    db_session.flush()
    db_session.refresh(outbox_event)

    assert outbox_event.attempt_count == 2
    assert outbox_event.published_at >= outbox_event.last_attempt_at
    assert outbox_event.last_error is None


def test_resends_same_event_after_send_succeeds_and_transaction_rolls_back(db_session, outbox_event, stubbed_sqs):
    sqs, stub = stubbed_sqs
    expected_params = send_params(outbox_event)
    stub.add_response("send_message", {"MessageId": "first-message"}, expected_params)
    stub.add_response("send_message", {"MessageId": "second-message"}, expected_params)

    with pytest.raises(RuntimeError, match="publisher crashed"):
        with db_session.begin_nested():
            assert publish_next_event(db_session, sqs, QUEUE_URL) is True
            db_session.flush()
            raise RuntimeError("publisher crashed")

    db_session.refresh(outbox_event)
    assert outbox_event.published_at is None
    assert outbox_event.attempt_count == 0

    assert publish_next_event(db_session, sqs, QUEUE_URL) is True
    db_session.flush()
    db_session.refresh(outbox_event)
    assert outbox_event.published_at is not None
    assert outbox_event.attempt_count == 1


def test_republishes_lost_delivery_and_deduplicates_late_original(db_session, outbox_event, stubbed_sqs):
    sqs, stub = stubbed_sqs
    booking = db_session.get(BookingRequest, outbox_event.booking_request_id)
    request_id = booking.id
    inventory = DailyInventory(room_type_id=booking.room_type_id, stay_date=booking.check_in, capacity=1)
    db_session.add(inventory)
    params = send_params(outbox_event)
    stub.add_response("send_message", {"MessageId": "original"}, params)
    stub.add_response("send_message", {"MessageId": "replacement"}, params)

    # The first send succeeds, then its delivery disappears while the worker is down.
    assert publish_next_event(db_session, sqs, QUEUE_URL)
    assert not publish_next_event(db_session, sqs, QUEUE_URL)
    outbox_event.last_attempt_at = outbox_event.published_at = datetime.now(timezone.utc) - RECONCILE_DELAY
    assert publish_next_event(db_session, sqs, QUEUE_URL)
    assert outbox_event.attempt_count == 2
    db_session.flush()

    sessions = sessionmaker(bind=db_session.get_bind(), join_transaction_mode="create_savepoint")
    for receipt_handle in ("replacement", "original"):
        stub.add_response("delete_message", {}, {"QueueUrl": QUEUE_URL, "ReceiptHandle": receipt_handle})
        process_message(sessions, sqs, QUEUE_URL, {
            "ReceiptHandle": receipt_handle,
            "Body": params["MessageBody"],
        })

    db_session.refresh(booking)
    db_session.refresh(inventory)
    assert booking.status == "CONFIRMED"
    assert inventory.reserved == 1
    db_session.scalars(select(Reservation).where(Reservation.booking_request_id == request_id)).one()
    assert db_session.scalars(
        select(OutboxEvent.event_type).where(OutboxEvent.booking_request_id == request_id).order_by(OutboxEvent.id)
    ).all() == ["booking.requested", "booking.confirmed"]
    outbox_event.last_attempt_at = outbox_event.published_at = datetime.now(timezone.utc) - RECONCILE_DELAY
    assert not publish_next_event(db_session, sqs, QUEUE_URL)


@pytest.mark.parametrize("send_succeeds", [True, False])
def test_exhausted_publications_are_recoverable_without_dlq(db_session, outbox_event, caplog, send_succeeds):
    sqs = Mock()
    if not send_succeeds:
        from botocore.exceptions import EndpointConnectionError

        sqs.send_message.side_effect = EndpointConnectionError(endpoint_url="https://example.test")
    booking = db_session.get(BookingRequest, outbox_event.booking_request_id)
    db_session.add(DailyInventory(room_type_id=booking.room_type_id, stay_date=booking.check_in, capacity=1))

    for _ in range(MAX_PUBLISH_ATTEMPTS):
        assert publish_next_event(db_session, sqs, QUEUE_URL)
        assert booking.status == "PENDING"
        delay = RECONCILE_DELAY if send_succeeds else RETRY_DELAY
        outbox_event.last_attempt_at = datetime.now(timezone.utc) - delay
        if send_succeeds:
            outbox_event.published_at = outbox_event.last_attempt_at

    assert publish_next_event(db_session, sqs, QUEUE_URL)
    assert booking.status == "NEEDS_REVIEW"
    assert not publish_next_event(db_session, sqs, QUEUE_URL)
    assert sqs.send_message.call_count == outbox_event.attempt_count == MAX_PUBLISH_ATTEMPTS
    assert f"event {outbox_event.id}" in caplog.text
    assert replay_booking(db_session, booking.id, outbox_event.id).status == "CONFIRMED"
