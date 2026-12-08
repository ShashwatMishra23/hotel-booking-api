"""Consume SQS booking events and acknowledge them after the database commit."""

import logging
import signal
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from os import getenv
from threading import Event
from typing import Annotated, Literal, Protocol

from botocore.exceptions import BotoCoreError, ClientError
from pydantic import BaseModel, ConfigDict, Field, PositiveInt, ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.booking_service import BookingRequestNotFound, InvalidHotelTimezone, process_booking_request
from app.database import get_session_factory
from app.log_events import configure_logging, log_event
from app.sqs import create_sqs_client, get_queue_url

logger = logging.getLogger("hotel_booking.worker")
LONG_POLL_SECONDS = 5
POLL_ERROR_DELAY_SECONDS = 1


class BookingRequestedPayload(BaseModel):
    model_config = ConfigDict(strict=True)

    booking_request_id: PositiveInt
    request_id: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")] | None = None


class BookingRequestedEvent(BaseModel):
    model_config = ConfigDict(strict=True)

    event_id: PositiveInt
    event_type: Literal["booking.requested"]
    payload: BookingRequestedPayload


class SqsClient(Protocol):
    def receive_message(
        self, *,
        QueueUrl: str,
        MaxNumberOfMessages: int,
        MessageSystemAttributeNames: list[str],
        WaitTimeSeconds: int,
        VisibilityTimeout: int,
    ) -> dict: ...

    def delete_message(self, *, QueueUrl: str, ReceiptHandle: str) -> dict: ...


def process_message(
    sessions: sessionmaker[Session], sqs: SqsClient, queue_url: str, message: dict
) -> None:
    count = message.get("Attributes", {}).get("ApproximateReceiveCount", "")
    receive_count = None
    if isinstance(count, str) and len(count) <= 10 and count.isascii() and count.isdecimal():
        receive_count = int(count)
    context = {"sqs_message_id": message.get("MessageId"), "receive_count": receive_count}
    try:
        receipt_handle = message["ReceiptHandle"]
        event = BookingRequestedEvent.model_validate_json(message["Body"])
    except (KeyError, ValidationError):
        log_event(logger, logging.WARNING, "booking.message.invalid", **context)
        return

    booking_request_id = event.payload.booking_request_id
    context.update(
        request_id=event.payload.request_id, booking_request_id=booking_request_id, event_id=event.event_id
    )
    if receive_count is not None and receive_count > 1:
        log_event(logger, logging.INFO, "booking.processing.retry", **context)

    try:
        with sessions.begin() as db:
            result = process_booking_request(db, booking_request_id)
    except (BookingRequestNotFound, InvalidHotelTimezone, SQLAlchemyError) as error:
        log_event(logger, logging.WARNING, "booking.processing.failed", **context, error_type=type(error).__name__)
        return

    log_event(
        logger,
        logging.INFO,
        "booking.processing.completed",
        **context,
        booking_status=result.status,
        reservation_id=result.reservation_id,
        rejection_reason=result.rejection_reason,
    )
    try:
        sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=receipt_handle)
    except (BotoCoreError, ClientError) as error:
        log_event(logger, logging.WARNING, "booking.acknowledgement.failed", **context, error_type=type(error).__name__)


def poll_messages(
    sessions: sessionmaker[Session],
    sqs: SqsClient,
    queue_url: str,
    visibility_timeout: int,
    stop: Event,
) -> None:
    while not stop.is_set():
        try:
            response = sqs.receive_message(
                QueueUrl=queue_url,
                MaxNumberOfMessages=1,
                MessageSystemAttributeNames=["ApproximateReceiveCount"],
                WaitTimeSeconds=LONG_POLL_SECONDS,
                VisibilityTimeout=visibility_timeout,
            )
        except (BotoCoreError, ClientError) as error:
            log_event(
                logger, logging.WARNING, "worker.poll.failed",
                error_type=type(error).__name__, retry_delay_seconds=POLL_ERROR_DELAY_SECONDS,
            )
            stop.wait(POLL_ERROR_DELAY_SECONDS)
            continue

        for message in response.get("Messages", []):
            if stop.is_set():
                return
            process_message(sessions, sqs, queue_url, message)


def positive_setting(name: str, default: int) -> int:
    try:
        value = int(getenv(name, str(default)))
    except ValueError:
        raise SystemExit(f"{name} must be a positive integer.") from None
    if value < 1:
        raise SystemExit(f"{name} must be a positive integer.")
    return value


def main() -> None:
    configure_logging()
    queue_url = get_queue_url()
    concurrency = positive_setting("BOOKING_WORKER_CONCURRENCY", 2)
    visibility_timeout = positive_setting("BOOKING_WORKER_VISIBILITY_TIMEOUT", 60)
    if visibility_timeout > 43_200:
        raise SystemExit("BOOKING_WORKER_VISIBILITY_TIMEOUT cannot exceed 43200 seconds.")

    sqs = create_sqs_client(read_timeout=LONG_POLL_SECONDS + 5)
    sessions = get_session_factory()
    stop = Event()

    def request_shutdown(_signum, _frame):
        stop.set()

    signal.signal(signal.SIGINT, request_shutdown)
    signal.signal(signal.SIGTERM, request_shutdown)
    log_event(
        logger, logging.INFO, "worker.started",
        concurrency=concurrency, visibility_timeout_seconds=visibility_timeout,
    )
    with ThreadPoolExecutor(max_workers=concurrency) as executor:
        futures = [
            executor.submit(poll_messages, sessions, sqs, queue_url, visibility_timeout, stop)
            for _ in range(concurrency)
        ]
        while not stop.is_set():
            if wait(futures, timeout=1, return_when=FIRST_COMPLETED).done:
                break
        stop.set()
        for future in futures:
            future.result()
    log_event(logger, logging.INFO, "worker.stopped")


if __name__ == "__main__":
    main()
