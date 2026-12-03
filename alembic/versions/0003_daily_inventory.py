"""Create daily inventory.

Revision ID: 0003_daily_inventory
Revises: 0002_room_types
"""

from alembic import op
import sqlalchemy as sa

revision = "0003_daily_inventory"
down_revision = "0002_room_types"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "daily_inventory",
        sa.Column("room_type_id", sa.Integer(), sa.ForeignKey("room_types.id"), nullable=False),
        sa.Column("stay_date", sa.Date(), nullable=False),
        sa.Column("capacity", sa.Integer(), nullable=False),
        sa.Column("reserved", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.PrimaryKeyConstraint("room_type_id", "stay_date", name="pk_daily_inventory"),
        sa.CheckConstraint("capacity >= 0", name="ck_daily_inventory_capacity_nonnegative"),
        sa.CheckConstraint(
            "reserved >= 0 AND reserved <= capacity",
            name="ck_daily_inventory_reserved_range",
        ),
    )


def downgrade() -> None:
    op.drop_table("daily_inventory")
