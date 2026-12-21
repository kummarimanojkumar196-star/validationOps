"""drop the duplicate index on webhook_deliveries.delivery_id

Migration 0001 gave delivery_id two indexes: the unique constraint
uq_webhook_delivery_id (Postgres backs every unique constraint with its own
index) and a separate, non-unique ix_webhook_deliveries_delivery_id. The
second one adds nothing for lookups and costs a write on every insert.
`alembic check` in CI found the mismatch with the model; this removes it.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-21
"""

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_index("ix_webhook_deliveries_delivery_id", table_name="webhook_deliveries")


def downgrade() -> None:
    op.create_index("ix_webhook_deliveries_delivery_id", "webhook_deliveries", ["delivery_id"])
