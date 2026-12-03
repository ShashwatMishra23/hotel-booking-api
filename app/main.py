from datetime import date

from fastapi import Depends, FastAPI, HTTPException
from sqlalchemy import and_, func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import DailyInventory, RoomType

app = FastAPI(title="Hotel Booking API")
MAX_STAY_NIGHTS = 30


@app.get("/health")
def health_check():
    return {"status": "ok"}


@app.get("/health/database")
def database_health_check(db: Session = Depends(get_db)):
    try:
        db.execute(text("SELECT 1"))
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail="Database unavailable") from None
    return {"status": "ok"}


@app.get("/room-types")
def list_room_types(db: Session = Depends(get_db)):
    room_types = db.scalars(select(RoomType).where(RoomType.active.is_(True)).order_by(RoomType.id)).all()
    return [
        {"id": room_type.id, "name": room_type.name, "description": room_type.description, "active": room_type.active}
        for room_type in room_types
    ]



@app.get("/availability", description="Availability is a snapshot and does not reserve rooms.")
def get_availability(
    room_type_id: int,
    check_in: date,
    check_out: date,
    db: Session = Depends(get_db),
) -> dict[str, int]:
    nights = (check_out - check_in).days
    if nights <= 0:
        raise HTTPException(status_code=422, detail="check_out must be after check_in")
    if nights > MAX_STAY_NIGHTS:
        raise HTTPException(status_code=422, detail=f"Stay cannot exceed {MAX_STAY_NIGHTS} nights")

    statement = (
        select(
            func.count(DailyInventory.stay_date),
            func.min(DailyInventory.capacity - DailyInventory.reserved),
        )
        .select_from(RoomType)
        .outerjoin(
            DailyInventory,
            and_(
                DailyInventory.room_type_id == RoomType.id,
                DailyInventory.stay_date >= check_in,
                DailyInventory.stay_date < check_out,
            ),
        )
        .where(RoomType.id == room_type_id)
        .group_by(RoomType.id)
    )
    result = db.execute(statement).one_or_none()
    if result is None:
        raise HTTPException(status_code=404, detail="Room type not found")

    inventory_nights, available = result
    if inventory_nights != nights:
        raise HTTPException(status_code=404, detail="Inventory missing for one or more requested nights")

    return {"available": available}
