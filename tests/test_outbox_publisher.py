import json
from datetime import date, datetime, timezone
from uuid import uuid4

import boto3
import pytest
from botocore.stub import Stubber

from app.models import BookingRequest, OutboxEvent, Partner, RoomType
from app.outbox_publisher import RETRY_DELAY, publish_next_event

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


def test_publishes_only_unpublished_booking_events(db_session, outbox_event, stubbed_sqs):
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
