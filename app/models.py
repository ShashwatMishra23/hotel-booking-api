from datetime import date, datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    PrimaryKeyConstraint,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
    true,
)
from sqlalchemy.dialects.postgresql import JSONB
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


class Partner(Base):
    __tablename__ = "partners"
    __table_args__ = (UniqueConstraint("credential_hash", name="uq_partners_credential_hash"),)

    id: Mapped[str] = mapped_column(String(100), primary_key=True)
    credential_hash: Mapped[str | None] = mapped_column(String(64))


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
    client_id: Mapped[str] = mapped_column(
        ForeignKey("partners.id", name="fk_booking_requests_partner")
    )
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


class OutboxEvent(Base):
    __tablename__ = "outbox_events"
    __table_args__ = (
        CheckConstraint(
            "(booking_request_id IS NOT NULL) <> (reservation_id IS NOT NULL)",
            name="ck_outbox_events_one_related_record",
        ),
        CheckConstraint("attempt_count >= 0", name="ck_outbox_events_attempt_count"),
        Index(
            "ix_outbox_events_unpublished",
            "created_at",
            "id",
            postgresql_where=text("published_at IS NULL"),
        ),
        Index(
            "uq_outbox_events_booking_requested",
            "booking_request_id",
            unique=True,
            postgresql_where=text("event_type = 'booking.requested'"),
        ),
        Index(
            "uq_outbox_events_booking_outcome",
            "booking_request_id",
            "event_type",
            unique=True,
            postgresql_where=text(
                "event_type IN ('booking.confirmed', 'booking.rejected', 'booking.cancelled')"
            ),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    event_type: Mapped[str] = mapped_column(String(100))
    booking_request_id: Mapped[int | None] = mapped_column(
        ForeignKey("booking_requests.id", name="fk_outbox_events_booking_request")
    )
    reservation_id: Mapped[int | None] = mapped_column(
        ForeignKey("reservations.id", name="fk_outbox_events_reservation")
    )
    payload: Mapped[dict] = mapped_column(JSONB(none_as_null=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempt_count: Mapped[int] = mapped_column(server_default=text("0"))
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
