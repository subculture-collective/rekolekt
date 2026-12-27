"""Where each broadcast really starts, and an admin dictionary for misheard words.

``videos.content_start_ms`` is the only value readers use: text before it is
pre-show music. ``content_start_status`` is NULL until a recording is checked.

``dictionary_edits`` keeps the machine text of every segment the dictionary has
changed, so removing an entry puts the original back. Segment ids are not
foreign keys because they live in two tables and change on re-transcription.
"""

from alembic import op

revision = "20261219_stream_starts"
down_revision = "20261219_free_diagnostics"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
ALTER TABLE videos
    ADD COLUMN content_start_ms INTEGER CHECK (content_start_ms >= 0),
    ADD COLUMN content_start_status TEXT CHECK (content_start_status IN ('auto','review','none','manual')),
    ADD COLUMN content_start_suggested_ms INTEGER CHECK (content_start_suggested_ms >= 0),
    ADD COLUMN content_start_score SMALLINT;
CREATE TABLE dictionary_entries (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    term TEXT NOT NULL CHECK (length(btrim(term)) BETWEEN 1 AND 200),
    heard TEXT[] NOT NULL DEFAULT '{}',
    case_sensitive BOOLEAN NOT NULL DEFAULT false,
    note TEXT CHECK (length(note) <= 1000),
    active BOOLEAN NOT NULL DEFAULT true,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX dictionary_entries_term ON dictionary_entries (lower(term));
CREATE TABLE dictionary_edits (
    source TEXT NOT NULL CHECK (source IN ('whisper','youtube')),
    segment_id BIGINT NOT NULL,
    video_id UUID NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
    original_text TEXT NOT NULL,
    corrected_text TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (source, segment_id)
);
CREATE INDEX dictionary_edits_by_video ON dictionary_edits (video_id, source);
CREATE INDEX dictionary_edits_updated ON dictionary_edits (updated_at);
    """)


def downgrade() -> None:
    op.execute("""
UPDATE segments s SET text = e.original_text FROM dictionary_edits e
WHERE e.source = 'whisper' AND s.id = e.segment_id AND s.text = e.corrected_text;
UPDATE youtube_segments s SET text = e.original_text FROM dictionary_edits e
WHERE e.source = 'youtube' AND s.id = e.segment_id AND s.text = e.corrected_text;
DROP TABLE dictionary_edits;
DROP TABLE dictionary_entries;
ALTER TABLE videos
    DROP COLUMN content_start_score,
    DROP COLUMN content_start_suggested_ms,
    DROP COLUMN content_start_status,
    DROP COLUMN content_start_ms;
    """)
