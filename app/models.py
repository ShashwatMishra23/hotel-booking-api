from datetime import date, datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    PrimaryKeyConstraint,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
    true,
)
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

DEVELOPMENT_CLIENT_ID = "development-client"


class BookingRequest(Base):
    __tablename__ = "booking_requests"
    __table_args__ = (
        UniqueConstraint("client_id", "idempotency_key", name="uq_booking_requests_client_key"),
        CheckConstraint("quantity > 0", name="ck_booking_requests_positive_quantity"),
        CheckConstraint("check_out > check_in", name="ck_booking_requests_date_order"),
        CheckConstraint(
            "status IN ('PENDING', 'CONFIRMED', 'REJECTED', 'NEEDS_REVIEW')",
            name="ck_booking_requests_status",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[str] = mapped_column(String(100), server_default=DEVELOPMENT_CLIENT_ID)
    idempotency_key: Mapped[str] = mapped_column(String(255))
    request_fingerprint: Mapped[str] = mapped_column(Text)
    room_type_id: Mapped[int] = mapped_column(
        ForeignKey("room_types.id", name="fk_booking_requests_room_type")
    )
    check_in: Mapped[date]
    check_out: Mapped[date]
    quantity: Mapped[int]
    status: Mapped[str] = mapped_column(String(20), server_default="PENDING")
    rejection_reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class Reservation(Base):
    __tablename__ = "reservations"
    __table_args__ = (
        UniqueConstraint("booking_request_id", name="uq_reservations_booking_request"),
        CheckConstraint("quantity > 0", name="ck_reservations_positive_quantity"),
        CheckConstraint("check_out > check_in", name="ck_reservations_date_order"),
        CheckConstraint("status IN ('CONFIRMED', 'CANCELLED')", name="ck_reservations_status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    booking_request_id: Mapped[int] = mapped_column(
        ForeignKey("booking_requests.id", name="fk_reservations_booking_request")
    )
    room_type_id: Mapped[int] = mapped_column(
        ForeignKey("room_types.id", name="fk_reservations_room_type")
    )
    check_in: Mapped[date]
    check_out: Mapped[date]
    quantity: Mapped[int]
    status: Mapped[str] = mapped_column(String(20), server_default="CONFIRMED")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
