"""Ensure each booking has at most one outbox event per outcome type.

Revision ID: 0007_booking_outcomes
Revises: 0006_outbox_events
"""

import sqlalchemy as sa
from alembic import op

revision = "0007_booking_outcomes"
down_revision = "0006_outbox_events"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "uq_outbox_events_booking_outcome",
        "outbox_events",
        ["booking_request_id", "event_type"],
        unique=True,
        postgresql_where=sa.text(
            "event_type IN ('booking.confirmed', 'booking.rejected', 'booking.cancelled')"
        ),
    )


def downgrade() -> None:
    op.drop_index("uq_outbox_events_booking_outcome", table_name="outbox_events")
