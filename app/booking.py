from collections.abc import Sequence
from datetime import date, datetime
from hashlib import sha256
from os import getenv
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Select, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import DEVELOPMENT_CLIENT_ID, BookingRequest, DailyInventory, Reservation, RoomType

router = APIRouter()
MAX_STAY_NIGHTS = 30
MAX_POSTGRES_INTEGER = 2_147_483_647


class BookingInput(BaseModel):
    room_type_id: Annotated[int, Field(strict=True, gt=0, le=MAX_POSTGRES_INTEGER)]
    check_in: date
    check_out: date
    quantity: Annotated[int, Field(strict=True, gt=0, le=MAX_POSTGRES_INTEGER)]


class BookingResult(BaseModel):
    id: int
    status: Literal["PENDING", "CONFIRMED", "REJECTED", "NEEDS_REVIEW"]
    reservation_id: int | None
    rejection_reason: str | None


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


def get_booking_client_id() -> str:
    return DEVELOPMENT_CLIENT_ID


def reservation_for_client(reservation_id: int, client_id: str) -> Select[tuple[Reservation]]:
    return (
        select(Reservation)
        .join(BookingRequest, BookingRequest.id == Reservation.booking_request_id)
        .where(Reservation.id == reservation_id, BookingRequest.client_id == client_id)
    )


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


def hotel_today() -> date:
    try:
        timezone = ZoneInfo(getenv("HOTEL_TIMEZONE", "UTC"))
    except (ValueError, ZoneInfoNotFoundError):
        raise HTTPException(status_code=500, detail="Hotel timezone is invalid") from None
    return datetime.now(timezone).date()


def booking_result(request: BookingRequest, reservation_id: int | None) -> BookingResult:
    return BookingResult(
        id=request.id,
        status=request.status,
        reservation_id=reservation_id,
        rejection_reason=request.rejection_reason,
    )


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
    request_id: Annotated[int, Path(gt=0, le=MAX_POSTGRES_INTEGER)],
    client_id: Annotated[str, Depends(get_booking_client_id)],
    db: Session = Depends(get_db),
) -> BookingResult:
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
    reservation_id: Annotated[int, Path(gt=0, le=MAX_POSTGRES_INTEGER)],
    client_id: Annotated[str, Depends(get_booking_client_id)],
    db: Session = Depends(get_db),
) -> ReservationDetails:
    reservation = db.scalar(reservation_for_client(reservation_id, client_id))
    if reservation is None:
        raise HTTPException(status_code=404, detail="Reservation not found")

    return ReservationDetails.model_validate(reservation)


@router.post(
    "/reservations/{reservation_id}/cancel",
    responses={
        404: {"description": "Reservation not found"},
        409: {"description": "Cancellation is past the cutoff or inventory cannot be released"},
    },
)
def cancel_reservation(
    reservation_id: Annotated[int, Path(gt=0, le=MAX_POSTGRES_INTEGER)],
    client_id: Annotated[str, Depends(get_booking_client_id)],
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
        if reservation.status == "CANCELLED":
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
        db.flush()
        return ReservationDetails.model_validate(reservation)


@router.post(
    "/booking-requests",
    status_code=status.HTTP_201_CREATED,
    responses={200: {"model": BookingResult, "description": "Existing booking request"}},
)
def create_booking_request(
    booking: BookingInput,
    idempotency_key: Annotated[
        str, Header(alias="Idempotency-Key", min_length=1, max_length=255, pattern=r"\S")
    ],
    response: Response,
    client_id: Annotated[str, Depends(get_booking_client_id)],
    db: Session = Depends(get_db),
) -> BookingResult:
    nights = validate_stay(booking.check_in, booking.check_out)
    details = booking.model_dump()
    # Hash the validated fields in model order to match fingerprints already stored.
    fingerprint = sha256(booking.model_dump_json().encode("utf-8")).hexdigest()

    try:
        with db.begin():
            request = db.scalar(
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
            if request is None:
                # Read Committed gives this new statement a snapshot of the winner's result.
                result = existing_booking_result(db, client_id, idempotency_key, fingerprint)
                response.status_code = status.HTTP_200_OK
                return result

            active_room_id = db.scalar(
                select(RoomType.id)
                .where(RoomType.id == booking.room_type_id, RoomType.active.is_(True))
                .with_for_update(read=True)
            )
            if active_room_id is None:
                raise HTTPException(status_code=404, detail="Active room type not found")

            inventory = lock_inventory(db, booking.room_type_id, booking.check_in, booking.check_out)

            reservation = None
            if len(inventory) != nights:
                request.rejection_reason = "MISSING_INVENTORY"
            elif any(row.capacity - row.reserved < booking.quantity for row in inventory):
                request.rejection_reason = "INSUFFICIENT_INVENTORY"
            else:
                for row in inventory:
                    row.reserved += booking.quantity
                reservation = Reservation(booking_request_id=request.id, **details)
                db.add(reservation)

            request.status = "CONFIRMED" if reservation is not None else "REJECTED"
            db.flush()
            result = booking_result(request, reservation.id if reservation is not None else None)
    except IntegrityError as error:
        diagnostics = getattr(error.orig, "diag", None)
        if getattr(diagnostics, "constraint_name", None) == "fk_booking_requests_room_type":
            raise HTTPException(status_code=404, detail="Active room type not found") from None
        raise

    return result
