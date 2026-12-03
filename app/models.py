from datetime import date

from sqlalchemy import Boolean, CheckConstraint, ForeignKey, PrimaryKeyConstraint, String, Text, text, true
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class RoomType(Base):
    __tablename__ = "room_types"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=true())


class DailyInventory(Base):
    __tablename__ = "daily_inventory"
    __table_args__ = (
        PrimaryKeyConstraint("room_type_id", "stay_date", name="pk_daily_inventory"),
        CheckConstraint("capacity >= 0", name="ck_daily_inventory_capacity_nonnegative"),
        CheckConstraint("reserved >= 0 AND reserved <= capacity", name="ck_daily_inventory_reserved_range"),
    )

    room_type_id: Mapped[int] = mapped_column(ForeignKey("room_types.id"))
    stay_date: Mapped[date]
    capacity: Mapped[int]
    reserved: Mapped[int] = mapped_column(server_default=text("0"))
