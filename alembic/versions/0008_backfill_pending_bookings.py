"""Backfill intake events for pending bookings.

Revision ID: 0008_backfill_pending_bookings
Revises: 0007_booking_outcomes
"""

import sqlalchemy as sa
from alembic import op

revision = "0008_backfill_pending_bookings"
down_revision = "0007_booking_outcomes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "uq_outbox_events_booking_requested",
        "outbox_events",
        ["booking_request_id"],
        unique=True,
        postgresql_where=sa.text("event_type = 'booking.requested'"),
    )
    op.execute("""
        INSERT INTO outbox_events (event_type, booking_request_id, payload)
        SELECT 'booking.requested', booking.id, jsonb_build_object('booking_request_id', booking.id)
        FROM booking_requests AS booking
        WHERE booking.status = 'PENDING'
          AND NOT EXISTS (
              SELECT 1 FROM outbox_events AS event
              WHERE event.booking_request_id = booking.id
                AND event.event_type = 'booking.requested'
          )
        ON CONFLICT (booking_request_id) WHERE event_type = 'booking.requested' DO NOTHING
    """)


def downgrade() -> None:
    # Backfilled events can already have been published. Keep them as booking history.
    op.drop_index("uq_outbox_events_booking_requested", table_name="outbox_events")
