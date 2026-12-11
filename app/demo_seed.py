"""Seed the booking console without changing existing reservations or nightly counts."""

from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from app.booking_service import hotel_today
from app.console import DEMO_DAYS_AHEAD, DEMO_PARTNER_ID
from app.database import get_session_factory
from app.models import DailyInventory, Partner, RoomType
from app.seed import main as seed_room_types
from app.seed_inventory import seed_inventory


def seed_console() -> None:
    seed_room_types()
    first_night = hotel_today()
    last_night = first_night + timedelta(days=DEMO_DAYS_AHEAD)
    latest_capacity = (
        select(DailyInventory.capacity)
        .where(DailyInventory.room_type_id == RoomType.id)
        .order_by(DailyInventory.stay_date.desc())
        .limit(1)
        .scalar_subquery()
    )
    with get_session_factory().begin() as db:
        db.execute(insert(Partner).values(id=DEMO_PARTNER_ID).on_conflict_do_nothing(index_elements=["id"]))
        for room_id, capacity in db.execute(
            select(RoomType.id, func.coalesce(latest_capacity, 5)).where(RoomType.active.is_(True))
        ):
            seed_inventory(db, first_night, last_night, capacity, room_type_id=room_id)
