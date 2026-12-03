from datetime import date, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.models import DailyInventory, RoomType
from app.seed_inventory import seed_inventory


@pytest.fixture
def room_type(db_session):
    room = RoomType(name=f"inventory-{uuid4().hex}")
    db_session.add(room)
    db_session.flush()
    return room


@pytest.mark.parametrize(
    ("capacity", "reserved", "constraint"),
    [
        (-1, 0, "ck_daily_inventory_capacity_nonnegative"),
        (5, -1, "ck_daily_inventory_reserved_range"),
        (5, 6, "ck_daily_inventory_reserved_range"),
    ],
)
def test_rejects_invalid_inventory_counts(db_session, room_type, capacity, reserved, constraint):
    inventory = DailyInventory(
        room_type_id=room_type.id,
        stay_date=date(2030, 1, 1),
        capacity=capacity,
        reserved=reserved,
    )
    with pytest.raises(IntegrityError) as error:
        with db_session.begin_nested():
            db_session.add(inventory)
            db_session.flush()

    assert error.value.orig.diag.constraint_name == constraint


def test_rejects_duplicate_room_type_and_night(db_session, room_type):
    inventory = {"room_type_id": room_type.id, "stay_date": date(2030, 1, 1), "capacity": 5}
    db_session.add(DailyInventory(**inventory))
    db_session.flush()

    with pytest.raises(IntegrityError) as error:
        with db_session.begin_nested():
            db_session.add(DailyInventory(**inventory))
            db_session.flush()

    assert error.value.orig.diag.constraint_name == "pk_daily_inventory"


def test_rejects_nonexistent_room_type(db_session, room_type):
    room_type_id = room_type.id
    db_session.delete(room_type)
    db_session.flush()

    with pytest.raises(IntegrityError) as error:
        with db_session.begin_nested():
            db_session.add(DailyInventory(room_type_id=room_type_id, stay_date=date(2030, 1, 1), capacity=5))
            db_session.flush()

    assert error.value.orig.sqlstate == "23503"


def test_seed_fills_missing_nights_without_overwriting_inventory(db_session, room_type):
    start = date(2030, 1, 1)
    end = start + timedelta(days=2)
    seed_inventory(db_session, start, start, capacity=5)
    inventory = db_session.get(DailyInventory, (room_type.id, start))
    assert (inventory.capacity, inventory.reserved) == (5, 0)

    inventory.reserved = 2
    db_session.flush()
    seed_inventory(db_session, start, end, capacity=8)

    rows = db_session.scalars(
        select(DailyInventory)
        .where(DailyInventory.room_type_id == room_type.id)
        .order_by(DailyInventory.stay_date)
        .execution_options(populate_existing=True)
    ).all()
    assert [(row.stay_date, row.capacity, row.reserved) for row in rows] == [
        (start, 5, 2),
        (start + timedelta(days=1), 8, 0),
        (end, 8, 0),
    ]
