"""Run the PostgreSQL outbox publisher for a standard SQS queue."""

import json
import logging
from datetime import datetime, timedelta, timezone
from time import sleep
from typing import Protocol

from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.database import get_session_factory
from app.models import OutboxEvent
from app.sqs import create_sqs_client, get_queue_url

logger = logging.getLogger(__name__)
POLL_INTERVAL_SECONDS = 1
RETRY_DELAY = timedelta(seconds=10)


class SqsClient(Protocol):
    def send_message(self, *, QueueUrl: str, MessageBody: str) -> dict: ...


def publish_next_event(db: Session, sqs: SqsClient, queue_url: str) -> bool:
    """Attempt one eligible event in the caller's transaction."""
    retry_before = datetime.now(timezone.utc) - RETRY_DELAY
    outbox_event = db.scalar(
        select(OutboxEvent)
        .where(
            OutboxEvent.event_type == "booking.requested",
            OutboxEvent.published_at.is_(None),
            or_(OutboxEvent.last_attempt_at.is_(None), OutboxEvent.last_attempt_at <= retry_before),
        )
        .order_by(OutboxEvent.created_at, OutboxEvent.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if outbox_event is None:
        return False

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


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    queue_url = get_queue_url()
    sqs = create_sqs_client(read_timeout=5)
    sessions = get_session_factory()
    logger.info("Outbox publisher started")
    try:
        while True:
            try:
                with sessions.begin() as db:
                    attempted = publish_next_event(db, sqs, queue_url)
            except SQLAlchemyError as error:
                attempted = False
                logger.error("Outbox transaction failed (%s)", type(error).__name__)
            if not attempted:
                sleep(POLL_INTERVAL_SECONDS)
    except KeyboardInterrupt:
        logger.info("Outbox publisher stopped")


if __name__ == "__main__":
    main()
