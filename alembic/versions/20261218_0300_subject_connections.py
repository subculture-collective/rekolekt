"""Store the six strongest connections for each canonical subject."""

from alembic import op

revision = "20261218_subject_connections"
down_revision = "20261218_free_inference"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE archive_subject_connections (
            subject_id uuid NOT NULL REFERENCES archive_labels(id) ON DELETE CASCADE,
            related_id uuid NOT NULL REFERENCES archive_labels(id) ON DELETE CASCADE,
            recordings integer NOT NULL CHECK (recordings > 0),
            subject_feedback bigint NOT NULL,
            related_feedback bigint NOT NULL,
            refreshed_at timestamptz NOT NULL,
            PRIMARY KEY (subject_id, related_id),
            CHECK (subject_id <> related_id)
        );
        CREATE INDEX archive_subject_connections_related ON archive_subject_connections (related_id);
        CREATE INDEX archive_label_feedback_by_label ON archive_label_feedback (label_id);
    """)


def downgrade() -> None:
    op.drop_index("archive_label_feedback_by_label", table_name="archive_label_feedback")
    op.drop_table("archive_subject_connections")
