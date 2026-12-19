"""Store bounded, non-content diagnostics for free generation requests."""

from alembic import op

revision = "20261219_free_diagnostics"
down_revision = "20261218_subject_connections"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE archive_free_requests ADD COLUMN diagnostics jsonb")


def downgrade() -> None:
    op.execute("ALTER TABLE archive_free_requests DROP COLUMN diagnostics")
