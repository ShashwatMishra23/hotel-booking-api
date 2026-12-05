"""Create booking requests and reservations.

Revision ID: 0004_booking_tables
Revises: 0003_daily_inventory
"""

from alembic import op
import sqlalchemy as sa

revision = "0004_booking_tables"
down_revision = "0003_daily_inventory"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "booking_requests",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("client_id", sa.String(100), nullable=False, server_default="development-client"),
        sa.Column("idempotency_key", sa.String(255), nullable=False),
        sa.Column("request_fingerprint", sa.Text(), nullable=False),
        sa.Column("room_type_id", sa.Integer(), nullable=False),
        sa.Column("check_in", sa.Date(), nullable=False),
        sa.Column("check_out", sa.Date(), nullable=False),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="PENDING"),
        sa.Column("rejection_reason", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(
            ["room_type_id"], ["room_types.id"], name="fk_booking_requests_room_type"
        ),
        sa.UniqueConstraint("client_id", "idempotency_key", name="uq_booking_requests_client_key"),
        sa.CheckConstraint("quantity > 0", name="ck_booking_requests_positive_quantity"),
        sa.CheckConstraint("check_out > check_in", name="ck_booking_requests_date_order"),
        sa.CheckConstraint(
            "status IN ('PENDING', 'CONFIRMED', 'REJECTED', 'NEEDS_REVIEW')",
            name="ck_booking_requests_status",
        ),
    )
    op.create_table(
        "reservations",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("booking_request_id", sa.Integer(), nullable=False),
        sa.Column("room_type_id", sa.Integer(), nullable=False),
        sa.Column("check_in", sa.Date(), nullable=False),
        sa.Column("check_out", sa.Date(), nullable=False),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="CONFIRMED"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(
            ["booking_request_id"], ["booking_requests.id"], name="fk_reservations_booking_request"
        ),
        sa.ForeignKeyConstraint(
            ["room_type_id"], ["room_types.id"], name="fk_reservations_room_type"
        ),
        sa.UniqueConstraint("booking_request_id", name="uq_reservations_booking_request"),
        sa.CheckConstraint("quantity > 0", name="ck_reservations_positive_quantity"),
        sa.CheckConstraint("check_out > check_in", name="ck_reservations_date_order"),
        sa.CheckConstraint("status IN ('CONFIRMED', 'CANCELLED')", name="ck_reservations_status"),
    )


def downgrade() -> None:
    op.drop_table("reservations")
    op.drop_table("booking_requests")
