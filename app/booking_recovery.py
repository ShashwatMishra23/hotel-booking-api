"""Inspect and recover a booking request identified in the dead-letter queue."""

import argparse
import json

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.booking_service import (
    BookingRequestNotFound,
    BookingResult,
    booking_result,
    lock_booking_request,
    process_booking_request,
    stored_booking_result,
)
from app.database import get_session_factory
from app.models import BookingRequest, OutboxEvent, Reservation


class RecoveryError(ValueError):
    pass


def inspect_booking(db: Session, request_id: int) -> dict:
    row = db.execute(
        select(BookingRequest, Reservation.id)
        .outerjoin(Reservation, Reservation.booking_request_id == BookingRequest.id)
        .where(BookingRequest.id == request_id)
    ).one_or_none()
    if row is None:
        raise BookingRequestNotFound(f"Booking request {request_id} not found")
    request, reservation_id = row

    events = db.scalars(
        select(OutboxEvent).where(OutboxEvent.booking_request_id == request_id).order_by(OutboxEvent.id)
    )
    return {
        **booking_result(request, reservation_id).model_dump(),
        "room_type_id": request.room_type_id,
        "check_in": request.check_in,
        "check_out": request.check_out,
        "quantity": request.quantity,
        "outbox_events": [
            {
                "event_id": event.id,
                "event_type": event.event_type,
                "created_at": event.created_at,
                "published_at": event.published_at,
                "attempt_count": event.attempt_count,
                "last_attempt_at": event.last_attempt_at,
                "last_error": event.last_error,
            }
            for event in events
        ],
    }


def verify_booking_event(db: Session, request_id: int, event_id: int) -> None:
    event = db.get(OutboxEvent, event_id)
    if event is None or event.event_type != "booking.requested" or event.booking_request_id != request_id:
        raise RecoveryError(f"Event {event_id} does not identify booking request {request_id}.")


def mark_for_review(db: Session, request_id: int, event_id: int) -> BookingResult:
    """Move a still-pending booking to review after an operator confirms DLQ delivery."""
    request = lock_booking_request(db, request_id)
    verify_booking_event(db, request_id, event_id)
    if request.status == "PENDING":
        request.status = "NEEDS_REVIEW"
    return stored_booking_result(db, request)


def replay_booking(db: Session, request_id: int, event_id: int) -> BookingResult:
    """Reprocess a booking under review in the caller's transaction."""
    request = lock_booking_request(db, request_id)
    verify_booking_event(db, request_id, event_id)
    if request.status == "PENDING":
        raise RecoveryError("Confirm the failed message in the dead-letter queue and mark the booking for review first.")
    if request.status != "NEEDS_REVIEW":
        return stored_booking_result(db, request)

    request.status = "PENDING"
    return process_booking_request(db, request_id)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("inspect", help="Show booking status and outbox history").add_argument("request_id", type=int)
    for command, help_text in (
        ("mark-review", "Mark a pending request from a verified dead-letter message"),
        ("replay", "Process a request under review after fixing the cause"),
    ):
        subparser = commands.add_parser(command, help=help_text)
        subparser.add_argument("request_id", type=int)
        subparser.add_argument("event_id", type=int)
    args = parser.parse_args()

    try:
        with get_session_factory().begin() as db:
            if args.command == "inspect":
                result = inspect_booking(db, args.request_id)
            elif args.command == "mark-review":
                result = mark_for_review(db, args.request_id, args.event_id).model_dump()
            else:
                result = replay_booking(db, args.request_id, args.event_id).model_dump()
    except (BookingRequestNotFound, RecoveryError) as error:
        parser.exit(1, f"{error}\n")
    except (SQLAlchemyError, ValueError) as error:
        parser.exit(1, f"Booking recovery could not complete ({type(error).__name__}).\n")
    print(json.dumps(result, indent=2, default=str))


if __name__ == "__main__":
    main()
