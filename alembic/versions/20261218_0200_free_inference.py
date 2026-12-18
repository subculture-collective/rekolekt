"""Durable, shared daily capacity for free inference and resumable windows."""

from alembic import op

revision = "20261218_free_inference"
down_revision = "20261218_merged_labels"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE archive_free_requests (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            provider text NOT NULL,
            route text NOT NULL,
            video_id uuid REFERENCES videos(id) ON DELETE SET NULL,
            benchmark boolean NOT NULL,
            started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            units integer NOT NULL CHECK (units > 0),
            status text NOT NULL CHECK (status IN ('reserved','completed','failed')),
            elapsed_seconds double precision,
            reason text,
            available_at timestamptz,
            fingerprint text,
            result jsonb
        );
        CREATE INDEX archive_free_requests_recent ON archive_free_requests (started_at);
        CREATE INDEX archive_free_requests_resume ON archive_free_requests (video_id, fingerprint)
            WHERE result IS NOT NULL;
        CREATE INDEX archive_free_requests_cooldown ON archive_free_requests (available_at)
            WHERE available_at IS NOT NULL;
    """)


def downgrade() -> None:
    op.drop_table("archive_free_requests")
