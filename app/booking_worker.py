"""Consume SQS booking events and acknowledge them after the database commit."""

import logging
import signal
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from os import getenv
from threading import Event
from typing import Literal, Protocol

from botocore.exceptions import BotoCoreError, ClientError
from pydantic import BaseModel, ConfigDict, PositiveInt, ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.booking_service import BookingRequestNotFound, process_booking_request
from app.database import get_session_factory
from app.sqs import create_sqs_client, get_queue_url

logger = logging.getLogger(__name__)
LONG_POLL_SECONDS = 5
POLL_ERROR_DELAY_SECONDS = 1


class BookingRequestedPayload(BaseModel):
    model_config = ConfigDict(strict=True)

    booking_request_id: PositiveInt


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
    try:
        receipt_handle = message["ReceiptHandle"]
        event = BookingRequestedEvent.model_validate_json(message["Body"])
    except (KeyError, ValidationError):
        logger.warning("Invalid booking message %s left for SQS redrive", message.get("MessageId"))
        return

    request_id = event.payload.booking_request_id
    try:
        with sessions.begin() as db:
            result = process_booking_request(db, request_id)
    except (BookingRequestNotFound, SQLAlchemyError) as error:
        logger.warning(
            "Technical booking failure for request %s, event %s, SQS message %s, receive count %s (%s)",
            request_id,
            event.event_id,
            message.get("MessageId"),
            message.get("Attributes", {}).get("ApproximateReceiveCount"),
            type(error).__name__,
        )
        return

    logger.info(
        "Booking request %s committed with status %s and rejection reason %s",
        request_id, result.status, result.rejection_reason,
    )
    try:
        sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=receipt_handle)
    except (BotoCoreError, ClientError) as error:
        logger.warning(
            "Acknowledgement failed for committed booking request %s and event %s (%s)",
            request_id, event.event_id, type(error).__name__,
        )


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
            logger.warning("SQS receive failed (%s)", type(error).__name__)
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
    logging.basicConfig(level=logging.INFO)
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
    logger.info("Booking worker started with %s polling threads and %ss visibility", concurrency, visibility_timeout)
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
    logger.info("Booking worker stopped")


if __name__ == "__main__":
    main()
