"""Run the PostgreSQL outbox publisher for a standard SQS queue."""

import json
import logging
from datetime import datetime, timedelta, timezone
from threading import Event
from typing import Protocol

from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import and_, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.database import get_session_factory
from app.models import BookingRequest, OutboxEvent
from app.sqs import create_sqs_client, get_queue_url

logger = logging.getLogger(__name__)
POLL_INTERVAL_SECONDS = 1
RETRY_DELAY = timedelta(seconds=10)
RECONCILE_DELAY = timedelta(minutes=5)
MAX_PUBLISH_ATTEMPTS = 5


class SqsClient(Protocol):
    def send_message(self, *, QueueUrl: str, MessageBody: str) -> dict: ...


def publish_next_event(db: Session, sqs: SqsClient, queue_url: str) -> bool:
    """Publish one due event or move an exhausted booking to review in the caller's transaction."""
    now = datetime.now(timezone.utc)
    retry_before = now - RETRY_DELAY
    reconcile_before = now - RECONCILE_DELAY
    pending = db.execute(
        select(OutboxEvent, BookingRequest)
        .join(BookingRequest, BookingRequest.id == OutboxEvent.booking_request_id)
        .where(
            BookingRequest.status == "PENDING",
            OutboxEvent.event_type == "booking.requested",
            or_(
                and_(
                    OutboxEvent.published_at.is_(None),
                    or_(OutboxEvent.last_attempt_at.is_(None), OutboxEvent.last_attempt_at <= retry_before),
                ),
                and_(
                    OutboxEvent.published_at <= reconcile_before,
                    or_(OutboxEvent.last_attempt_at.is_(None), OutboxEvent.last_attempt_at <= reconcile_before),
                ),
            ),
        )
        .order_by(OutboxEvent.created_at, OutboxEvent.id)
        .limit(1)
        .with_for_update(of=(BookingRequest, OutboxEvent), skip_locked=True)
        .execution_options(populate_existing=True)
    ).one_or_none()
    if pending is None:
        return False

    outbox_event, booking = pending
    if outbox_event.attempt_count >= MAX_PUBLISH_ATTEMPTS:
        booking.status = "NEEDS_REVIEW"
        logger.warning(
            "Booking request %s reached the publication limit for event %s after %s attempts",
            booking.id, outbox_event.id, outbox_event.attempt_count,
        )
        return True

    message = json.dumps({
        "event_id": outbox_event.id,
        "event_type": outbox_event.event_type,
        "payload": outbox_event.payload,
    })
    outbox_event.attempt_count += 1
    outbox_event.last_attempt_at = datetime.now(timezone.utc)
    try:
        sqs.send_message(QueueUrl=queue_url, MessageBody=message)
    except (BotoCoreError, ClientError) as error:
        error_code = error.response["Error"]["Code"] if isinstance(error, ClientError) else type(error).__name__
        outbox_event.last_error = error_code
        logger.warning("SQS publication failed for outbox event %s (%s)", outbox_event.id, error_code)
    else:
        outbox_event.published_at = datetime.now(timezone.utc)
        outbox_event.last_error = None

    return True


def publish_events(sessions: sessionmaker[Session], sqs: SqsClient, queue_url: str, stop: Event) -> None:
    logger.info("Outbox publisher started")
    try:
        while not stop.is_set():
            try:
                with sessions.begin() as db:
                    attempted = publish_next_event(db, sqs, queue_url)
            except SQLAlchemyError as error:
                attempted = False
                logger.error("Outbox transaction failed (%s)", type(error).__name__)
            if not attempted:
                stop.wait(POLL_INTERVAL_SECONDS)
    finally:
        logger.info("Outbox publisher stopped")


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    queue_url = get_queue_url()
    sqs = create_sqs_client(read_timeout=5)
    try:
        publish_events(get_session_factory(), sqs, queue_url, Event())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
