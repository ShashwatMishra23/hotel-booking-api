from collections.abc import Sequence
from datetime import date, datetime
from os import getenv
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import BookingRequest, DailyInventory, OutboxEvent, Reservation, RoomType


class BookingRequestNotFound(LookupError):
    pass


class ActiveRoomTypeNotFound(LookupError):
    pass


class InvalidHotelTimezone(ValueError):
    pass


def hotel_today() -> date:
    try:
        timezone = ZoneInfo(getenv("HOTEL_TIMEZONE", "UTC"))
    except (ValueError, ZoneInfoNotFoundError):
        raise InvalidHotelTimezone("Hotel timezone is invalid") from None
    return datetime.now(timezone).date()


class BookingResult(BaseModel):
    id: int
    status: Literal["PENDING", "CONFIRMED", "REJECTED", "NEEDS_REVIEW"]
    reservation_id: int | None
    rejection_reason: str | None


def lock_inventory(
    db: Session, room_type_id: int, check_in: date, check_out: date
) -> Sequence[DailyInventory]:
    return db.scalars(
        select(DailyInventory)
        .where(
            DailyInventory.room_type_id == room_type_id,
            DailyInventory.stay_date >= check_in,
            DailyInventory.stay_date < check_out,
        )
        .order_by(DailyInventory.stay_date)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).all()


def booking_result(request: BookingRequest, reservation_id: int | None) -> BookingResult:
    return BookingResult(
        id=request.id,
        status=request.status,
        reservation_id=reservation_id,
        rejection_reason=request.rejection_reason,
    )


def require_active_room_type(db: Session, room_type_id: int) -> None:
    active_room_id = db.scalar(
        select(RoomType.id)
        .where(RoomType.id == room_type_id, RoomType.active.is_(True))
        .with_for_update(read=True)
    )
    if active_room_id is None:
        raise ActiveRoomTypeNotFound(f"Active room type {room_type_id} not found")


def lock_booking_request(db: Session, request_id: int) -> BookingRequest:
    request = db.scalar(
        select(BookingRequest)
        .where(BookingRequest.id == request_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if request is None:
        raise BookingRequestNotFound(f"Booking request {request_id} not found")

    return request


def stored_booking_result(db: Session, request: BookingRequest) -> BookingResult:
    reservation_id = db.scalar(
        select(Reservation.id).where(Reservation.booking_request_id == request.id)
    )
    return booking_result(request, reservation_id)


def record_booking_outcome(
    db: Session,
    event_type: Literal["booking.confirmed", "booking.rejected", "booking.cancelled"],
    request_id: int,
    partner_id: str,
    reservation_id: int | None,
) -> OutboxEvent:
    payload: dict[str, int | str] = {"booking_request_id": request_id, "partner_id": partner_id}
    if reservation_id is not None:
        payload["reservation_id"] = reservation_id
    event = OutboxEvent(event_type=event_type, booking_request_id=request_id, payload=payload)
    db.add(event)
    return event


def reject_booking(db: Session, request: BookingRequest, reason: str) -> BookingResult:
    request.status = "REJECTED"
    request.rejection_reason = reason
    record_booking_outcome(db, "booking.rejected", request.id, request.client_id, None)
    db.flush()
    return booking_result(request, reservation_id=None)


def process_booking_request(db: Session, request_id: int) -> BookingResult:
    """Process a stored request in the caller's transaction, or return its current result."""
    request = lock_booking_request(db, request_id)
    if request.status != "PENDING":
        return stored_booking_result(db, request)

    try:
        require_active_room_type(db, request.room_type_id)
    except ActiveRoomTypeNotFound:
        return reject_booking(db, request, "INACTIVE_ROOM_TYPE")

    inventory = lock_inventory(db, request.room_type_id, request.check_in, request.check_out)
    if request.check_in < hotel_today():
        return reject_booking(db, request, "CHECK_IN_PASSED")
    nights = (request.check_out - request.check_in).days
    if len(inventory) != nights:
        return reject_booking(db, request, "MISSING_INVENTORY")
    if any(row.capacity - row.reserved < request.quantity for row in inventory):
        return reject_booking(db, request, "INSUFFICIENT_INVENTORY")

    for row in inventory:
        row.reserved += request.quantity
    reservation = Reservation(
        booking_request_id=request.id,
        room_type_id=request.room_type_id,
        check_in=request.check_in,
        check_out=request.check_out,
        quantity=request.quantity,
    )
    db.add(reservation)
    request.status = "CONFIRMED"
    request.rejection_reason = None
    db.flush()
    record_booking_outcome(db, "booking.confirmed", request.id, request.client_id, reservation.id)
    return booking_result(request, reservation.id)
