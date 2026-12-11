"""Credential-free booking routes for the isolated loopback console."""

from datetime import timedelta
from threading import Lock
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response, status
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import and_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.booking import (
    MAX_POSTGRES_INTEGER,
    BookingInput,
    BookingSubmission,
    IdempotencyKey,
    create_booking_request,
    get_booking_request,
)
from app.booking_service import BookingResult, hotel_today, lock_inventory
from app.database import get_db
from app.models import DailyInventory, RoomType

router = APIRouter(prefix="/demo", include_in_schema=False)
DEMO_PARTNER_ID = "local-console-demo"
intake_lock = Lock()
DEMO_DAYS_AHEAD = 45


class RoomCapacity(BaseModel):
    capacity: Annotated[int, Field(strict=True, ge=0, le=MAX_POSTGRES_INTEGER)]


class NewRoomCategory(RoomCapacity):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


def require_local_console(request: Request) -> str:
    origin = getattr(request.app.state, "console_origin", None)
    if origin is None:
        raise HTTPException(status_code=503, detail="Start the local console with python -m app.local_demo.")
    docker_bridge = getattr(request.app.state, "console_through_docker", False)
    if (
        request.client is None
        or (request.client.host != "127.0.0.1" and not docker_bridge)
        or str(request.base_url).rstrip("/") != origin
    ):
        raise HTTPException(status_code=403, detail="The console requires its local address.")
    return origin


def require_console_write(request: Request, origin: Annotated[str, Depends(require_local_console)]) -> None:
    if request.headers.get("origin") != origin:
        raise HTTPException(status_code=403, detail="The request must come from the local console.")


@router.get("/room-types", dependencies=[Depends(require_local_console)])
def console_room_types(db: Session = Depends(get_db)):
    try:
        return db.execute(
            select(RoomType.id, RoomType.name, DailyInventory.capacity)
            .outerjoin(
                DailyInventory,
                and_(DailyInventory.room_type_id == RoomType.id, DailyInventory.stay_date == hotel_today()),
            )
            .where(RoomType.active.is_(True))
            .order_by(RoomType.id)
        ).mappings().all()
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail="The local console database is unavailable.") from None


def set_inventory_capacity(db: Session, room_id: int, capacity: int) -> None:
    today = hotel_today()
    end = today + timedelta(days=DEMO_DAYS_AHEAD + 1)
    inventory = lock_inventory(db, room_id, today, end)
    by_date = {row.stay_date: row for row in inventory}
    for offset in range(DEMO_DAYS_AHEAD + 1):
        night = today + timedelta(days=offset)
        row = by_date.get(night)
        if row is None:
            db.add(DailyInventory(room_type_id=room_id, stay_date=night, capacity=capacity))
        elif row.reserved > capacity:
            raise HTTPException(
                status_code=409,
                detail=f"{row.reserved} rooms are already reserved for {night}. Choose at least {row.reserved}.",
            )
        else:
            row.capacity = capacity


@router.post("/room-types", status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_console_write)])
def create_console_room(room: NewRoomCategory, db: Session = Depends(get_db)):
    with db.begin():
        room_id = db.scalar(
            insert(RoomType).values(name=room.name).on_conflict_do_nothing(index_elements=["name"]).returning(RoomType.id)
        )
        if room_id is None:
            raise HTTPException(status_code=409, detail="A room category with that name already exists.")
        set_inventory_capacity(db, room_id, room.capacity)
    return {"id": room_id, "name": room.name, "capacity": room.capacity}


@router.put("/room-types/{room_id}/capacity", dependencies=[Depends(require_console_write)])
def update_console_capacity(
    room_id: Annotated[int, Path(gt=0, le=MAX_POSTGRES_INTEGER)],
    update: RoomCapacity,
    db: Session = Depends(get_db),
):
    with db.begin():
        room = db.scalar(select(RoomType).where(RoomType.id == room_id, RoomType.active.is_(True)).with_for_update())
        if room is None:
            raise HTTPException(status_code=404, detail="Room category not found.")
        set_inventory_capacity(db, room_id, update.capacity)
        return {"id": room.id, "name": room.name, "capacity": update.capacity}


@router.post(
    "/booking-requests",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_console_write)],
)
def create_console_booking(
    booking: BookingInput,
    idempotency_key: IdempotencyKey,
    http_request: Request,
    response: Response,
    db: Session = Depends(get_db),
) -> BookingSubmission:
    # Give the single-worker demo a committed intake order, even for parallel HTTP submissions.
    with intake_lock:
        result = create_booking_request(booking, idempotency_key, http_request, response, DEMO_PARTNER_ID, db)
    result.status_url = http_request.url_for("get_console_booking", request_id=result.id).path
    return result


@router.get("/booking-requests/{request_id}", dependencies=[Depends(require_local_console)])
def get_console_booking(
    http_request: Request,
    request_id: Annotated[int, Path(gt=0, le=MAX_POSTGRES_INTEGER)],
    response: Response,
    db: Session = Depends(get_db),
) -> BookingResult:
    response.headers["Cache-Control"] = "no-store"
    return get_booking_request(http_request, request_id, DEMO_PARTNER_ID, db)
