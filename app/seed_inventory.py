"""Insert missing daily inventory for a development database."""

import argparse
from datetime import date

from sqlalchemy import Date, func, literal, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.database import get_session_factory
from app.models import DailyInventory, RoomType


def seed_inventory(
    session: Session, start_date: date, end_date: date, capacity: int, *, room_type_id: int | None = None
) -> None:
    # Generate one row per room type and night, including the final night.
    day_offset = func.generate_series(0, (end_date - start_date).days).column_valued(
        "day_offset", joins_implicitly=True
    )
    rows = select(RoomType.id, literal(start_date, Date) + day_offset, literal(capacity))
    if room_type_id is not None:
        rows = rows.where(RoomType.id == room_type_id)
    statement = (
        insert(DailyInventory)
        .from_select(["room_type_id", "stay_date", "capacity"], rows)
        .on_conflict_do_nothing(constraint="pk_daily_inventory")
    )
    session.execute(statement)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", required=True, type=date.fromisoformat, help="First night (YYYY-MM-DD)")
    parser.add_argument("--end", required=True, type=date.fromisoformat, help="Last night (inclusive, YYYY-MM-DD)")
    parser.add_argument("--capacity", required=True, type=int, help="Capacity for each new row")
    args = parser.parse_args()
    if args.end < args.start:
        parser.error("--end must be on or after --start")
    if args.capacity < 0:
        parser.error("--capacity must be nonnegative")

    with get_session_factory().begin() as session:
        seed_inventory(session, args.start, args.end, args.capacity)
    print(f"Development inventory seeded for {args.start} through {args.end}.")


if __name__ == "__main__":
    main()
