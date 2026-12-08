from datetime import date, datetime
from hashlib import sha256
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Select, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth import get_authenticated_partner_id
from app.booking_service import (
    ActiveRoomTypeNotFound,
    BookingResult,
    InvalidHotelTimezone,
    booking_result,
    hotel_today as local_hotel_date,
    lock_inventory,
    record_booking_outcome,
    require_active_room_type,
)
from app.database import get_db
from app.models import BookingRequest, OutboxEvent, Reservation

router = APIRouter()
MAX_STAY_NIGHTS = 30
MAX_POSTGRES_INTEGER = 2_147_483_647
IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=255, pattern=r"\S")]


class BookingInput(BaseModel):
    room_type_id: Annotated[int, Field(strict=True, gt=0, le=MAX_POSTGRES_INTEGER)]
    check_in: date
    check_out: date
    quantity: Annotated[int, Field(strict=True, gt=0, le=MAX_POSTGRES_INTEGER)]


class BookingSubmission(BookingResult):
    status_url: str = Field(description="Path to the booking request's current status")


class ReservationDetails(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    booking_request_id: int
    room_type_id: int
    check_in: date
    check_out: date
    quantity: int
    status: Literal["CONFIRMED", "CANCELLED"]
    created_at: datetime


def validate_stay(check_in: date, check_out: date) -> int:
    nights = (check_out - check_in).days
    if nights <= 0:
        raise HTTPException(status_code=422, detail="check_out must be after check_in")
    if nights > MAX_STAY_NIGHTS:
        raise HTTPException(status_code=422, detail=f"Stay cannot exceed {MAX_STAY_NIGHTS} nights")
    return nights


def reservation_for_client(reservation_id: int, client_id: str) -> Select[tuple[Reservation]]:
    return (
        select(Reservation)
        .join(BookingRequest, BookingRequest.id == Reservation.booking_request_id)
        .where(Reservation.id == reservation_id, BookingRequest.client_id == client_id)
    )


def hotel_today() -> date:
    try:
        return local_hotel_date()
    except InvalidHotelTimezone as error:
        raise HTTPException(status_code=500, detail=str(error)) from None


def existing_booking_result(
    db: Session, client_id: str, idempotency_key: str, fingerprint: str
) -> BookingResult:
    request, reservation_id = db.execute(
        select(BookingRequest, Reservation.id)
        .outerjoin(Reservation, Reservation.booking_request_id == BookingRequest.id)
        .where(
            BookingRequest.client_id == client_id,
            BookingRequest.idempotency_key == idempotency_key,
        )
        .execution_options(populate_existing=True)
    ).one()
    if request.request_fingerprint != fingerprint:
        raise HTTPException(status_code=409, detail="Idempotency key already used with different booking details")
    return booking_result(request, reservation_id)


@router.get(
    "/booking-requests/{request_id}",
    responses={404: {"description": "Booking request not found"}},
)
def get_booking_request(
    http_request: Request,
    request_id: Annotated[int, Path(gt=0, le=MAX_POSTGRES_INTEGER)],
    client_id: Annotated[str, Depends(get_authenticated_partner_id)],
    db: Session = Depends(get_db),
) -> BookingResult:
    http_request.state.log_fields["booking_request_id"] = request_id
    result = db.execute(
        select(BookingRequest, Reservation.id)
        .outerjoin(Reservation, Reservation.booking_request_id == BookingRequest.id)
        .where(BookingRequest.id == request_id, BookingRequest.client_id == client_id)
    ).one_or_none()
    if result is None:
        raise HTTPException(status_code=404, detail="Booking request not found")

    request, reservation_id = result
    return booking_result(request, reservation_id)


@router.get(
    "/reservations/{reservation_id}",
    responses={404: {"description": "Reservation not found"}},
)
def get_reservation(
    http_request: Request,
    reservation_id: Annotated[int, Path(gt=0, le=MAX_POSTGRES_INTEGER)],
    client_id: Annotated[str, Depends(get_authenticated_partner_id)],
    db: Session = Depends(get_db),
) -> ReservationDetails:
    reservation = db.scalar(reservation_for_client(reservation_id, client_id))
    if reservation is None:
        raise HTTPException(status_code=404, detail="Reservation not found")

    http_request.state.log_fields.update(
        booking_request_id=reservation.booking_request_id, reservation_id=reservation.id
    )
    return ReservationDetails.model_validate(reservation)


@router.post(
    "/reservations/{reservation_id}/cancel",
    responses={
        404: {"description": "Reservation not found"},
        409: {"description": "Cancellation is past the cutoff or inventory cannot be released"},
    },
)
def cancel_reservation(
    http_request: Request,
    reservation_id: Annotated[int, Path(gt=0, le=MAX_POSTGRES_INTEGER)],
    client_id: Annotated[str, Depends(get_authenticated_partner_id)],
    db: Session = Depends(get_db),
) -> ReservationDetails:
    with db.begin():
        reservation = db.scalar(
            reservation_for_client(reservation_id, client_id)
            .with_for_update(of=Reservation)
            .execution_options(populate_existing=True)
        )
        if reservation is None:
            raise HTTPException(status_code=404, detail="Reservation not found")
        fields = http_request.state.log_fields
        fields.update(booking_request_id=reservation.booking_request_id, reservation_id=reservation.id)
        if reservation.status == "CANCELLED":
            fields.update(booking_status="CANCELLED", replayed=True)
            return ReservationDetails.model_validate(reservation)

        inventory = lock_inventory(
            db, reservation.room_type_id, reservation.check_in, reservation.check_out
        )
        if hotel_today() >= reservation.check_in:
            raise HTTPException(status_code=409, detail="Cancellation is only allowed before check-in")

        nights = (reservation.check_out - reservation.check_in).days
        if len(inventory) != nights or any(row.reserved < reservation.quantity for row in inventory):
            raise HTTPException(status_code=409, detail="Reservation inventory could not be released")

        for row in inventory:
            row.reserved -= reservation.quantity
        reservation.status = "CANCELLED"
        outcome = record_booking_outcome(
            db, "booking.cancelled", reservation.booking_request_id, client_id, reservation.id
        )
        db.flush()
        event_id = outcome.id
        details = ReservationDetails.model_validate(reservation)

    fields.update(event_id=event_id, booking_status=details.status)
    return details


@router.post(
    "/booking-requests",
    status_code=status.HTTP_202_ACCEPTED,
    description=(
        "Records a pending booking request and its outbox event. "
        "Accepted requests remain pending until a booking worker processes them."
    ),
    responses={
        200: {"model": BookingSubmission, "description": "Existing booking request and current status"},
        404: {"description": "Active room type not found"},
        409: {"description": "Idempotency key already used with different booking details"},
    },
)
def create_booking_request(
    booking: BookingInput,
    idempotency_key: IdempotencyKey,
    http_request: Request,
    response: Response,
    client_id: Annotated[str, Depends(get_authenticated_partner_id)],
    db: Session = Depends(get_db),
) -> BookingSubmission:
    validate_stay(booking.check_in, booking.check_out)
    details = booking.model_dump()
    # Hash the validated fields in model order to match fingerprints already stored.
    fingerprint = sha256(booking.model_dump_json().encode("utf-8")).hexdigest()
    fields = http_request.state.log_fields
    event_id = None

    try:
        with db.begin():
            booking_request = db.scalar(
                insert(BookingRequest)
                .values(
                    **details,
                    client_id=client_id,
                    idempotency_key=idempotency_key,
                    request_fingerprint=fingerprint,
                )
                .on_conflict_do_nothing(constraint="uq_booking_requests_client_key")
                .returning(BookingRequest)
            )
            if booking_request is None:
                # Read Committed gives this new statement a snapshot of the winner's result.
                result = existing_booking_result(db, client_id, idempotency_key, fingerprint)
                response.status_code = status.HTTP_200_OK
                fields["replayed"] = True
            else:
                fields["booking_request_id"] = booking_request.id
                if booking_request.check_in < hotel_today():
                    raise HTTPException(status_code=422, detail="check_in cannot be before the hotel's current date")
                require_active_room_type(db, booking_request.room_type_id)
                event = OutboxEvent(
                    event_type="booking.requested",
                    booking_request_id=booking_request.id,
                    payload={
                        "booking_request_id": booking_request.id,
                        "request_id": http_request.state.request_id,
                    },
                )
                db.add(event)
                db.flush()
                event_id = event.id
                result = booking_result(booking_request, reservation_id=None)
    except ActiveRoomTypeNotFound:
        raise HTTPException(status_code=404, detail="Active room type not found") from None
    except IntegrityError as error:
        diagnostics = getattr(error.orig, "diag", None)
        if getattr(diagnostics, "constraint_name", None) == "fk_booking_requests_room_type":
            raise HTTPException(status_code=404, detail="Active room type not found") from None
        raise

    fields.update(booking_request_id=result.id, booking_status=result.status)
    if event_id is not None:
        fields["event_id"] = event_id
    return BookingSubmission(
        **result.model_dump(),
        status_url=http_request.url_for("get_booking_request", request_id=result.id).path,
    )
