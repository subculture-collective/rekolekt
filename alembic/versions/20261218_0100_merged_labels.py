"""Index editorial merges for canonical subject reads."""

from alembic import op

revision = "20261218_merged_labels"
down_revision = "20261107_speaker_people"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "CREATE INDEX IF NOT EXISTS archive_label_feedback_editorial_idx ON archive_label_feedback(label_id, action) WHERE action IN ('approve', 'publish', 'editorial_undo')"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS archive_labels_merged_idx ON archive_labels(canonical_id) WHERE status = 'merged'"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS archive_label_feedback_editorial_idx")
    op.execute("DROP INDEX IF EXISTS archive_labels_merged_idx")
