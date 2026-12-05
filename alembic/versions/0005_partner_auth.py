"""Add partners and associate existing booking owners.

Revision ID: 0005_partner_auth
Revises: 0004_booking_tables
"""

from alembic import op
import sqlalchemy as sa

revision = "0005_partner_auth"
down_revision = "0004_booking_tables"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "partners",
        sa.Column("id", sa.String(100), primary_key=True),
        sa.Column("credential_hash", sa.String(64), nullable=True),
        sa.UniqueConstraint("credential_hash", name="uq_partners_credential_hash"),
    )
    op.execute("INSERT INTO partners (id) SELECT DISTINCT client_id FROM booking_requests")
    op.alter_column("booking_requests", "client_id", existing_type=sa.String(100), server_default=None)
    op.create_foreign_key(
        "fk_booking_requests_partner", "booking_requests", "partners", ["client_id"], ["id"]
    )


def downgrade() -> None:
    op.drop_constraint("fk_booking_requests_partner", "booking_requests", type_="foreignkey")
    op.alter_column(
        "booking_requests", "client_id", existing_type=sa.String(100), server_default="development-client"
    )
    op.drop_table("partners")
