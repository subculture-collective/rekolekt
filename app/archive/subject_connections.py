"""Rank public subjects that share a ten-minute recording window."""

from sqlalchemy import text

from .entity_sql import LABEL_FAMILY
from .public_labels import PUBLIC_ASSIGNMENT, PUBLIC_LABEL
from .transcript_selection import CAPTION_SEGMENT_SQL

# Resolve published families once. Collapse repeated mentions before pairing
# labels, then count each recording once even if a pair shares many windows.
_BUILD = f"""
    WITH RECURSIVE roots(id,slug) AS MATERIALIZED (
        SELECT l.id,l.slug FROM archive_labels l WHERE {PUBLIC_LABEL}
    ), family(id,root) AS (
        SELECT id,id FROM roots
        UNION
        SELECT child.id,f.root FROM family f JOIN archive_labels child ON child.canonical_id=f.id
        WHERE child.status='merged'
    ), feedback AS (
        SELECT f.root,count(e.id) AS entries FROM family f
        LEFT JOIN archive_label_feedback e ON e.label_id=f.id GROUP BY f.root
    ), eligible AS MATERIALIZED (
        SELECT v.id,v.duration_seconds FROM videos v
        WHERE v.broadcast_kind<>'no_stream' AND v.youtube_id<>'' AND v.duration_seconds>0
          AND (EXISTS (SELECT FROM segments s WHERE s.video_id=v.id) OR EXISTS ({CAPTION_SEGMENT_SQL}))
    ), buckets AS (
        SELECT a.video_id,a.start_ms / 600000 AS bucket,array_agg(DISTINCT f.root) AS subjects
        FROM archive_label_assignments a
        JOIN family f ON f.id=a.label_id JOIN eligible v ON v.id=a.video_id
        WHERE a.start_ms>=0 AND a.start_ms<v.duration_seconds*1000 AND a.end_ms>a.start_ms
          AND {PUBLIC_ASSIGNMENT}
          AND (a.unit_type <> 'chapter' OR EXISTS (
              SELECT FROM archive_video_chapters c WHERE c.id=a.chapter_id AND c.video_id=a.video_id
                AND c.status='published' AND c.start_ms<=a.start_ms AND c.end_ms>a.start_ms))
        GROUP BY a.video_id,a.start_ms / 600000
    ), pairs AS (
        SELECT x.id AS a,y.id AS b,count(DISTINCT video_id) AS recordings
        FROM buckets CROSS JOIN LATERAL unnest(subjects) x(id)
                     CROSS JOIN LATERAL unnest(subjects) y(id)
        WHERE x.id<y.id GROUP BY x.id,y.id
    ), directed AS (
        SELECT a AS subject_id,b AS related_id,recordings FROM pairs
        UNION ALL SELECT b,a,recordings FROM pairs
    ), ranked AS (
        SELECT d.*,row_number() OVER (PARTITION BY subject_id ORDER BY recordings DESC,r.slug) AS rank
        FROM directed d JOIN roots r ON r.id=d.related_id
    )
    INSERT INTO archive_subject_connections(
        subject_id,related_id,recordings,subject_feedback,related_feedback,refreshed_at
    )
    SELECT r.subject_id,r.related_id,r.recordings,s.entries,t.entries,statement_timestamp()
    FROM ranked r JOIN feedback s ON s.root=r.subject_id JOIN feedback t ON t.root=r.related_id
    WHERE r.rank<=6
"""


def refresh_subject_connections(db) -> int:
    # One transaction. Readers retain the previous snapshot until commit, even
    # if a replacement fails. Serialize refreshes without blocking SELECTs.
    db.execute(text("LOCK TABLE archive_subject_connections IN SHARE ROW EXCLUSIVE MODE"))
    db.execute(text("DELETE FROM archive_subject_connections"))
    return int(db.execute(text(_BUILD)).rowcount)


def related_subjects(db, subject_id):
    # Resolve the requested label separately. Never return a hidden or merged
    # neighbor. Withhold relationships touched by an editorial decision since
    # the snapshot, including moderation against a merged alias. Compare the
    # append-only feedback counts so a transaction started before the refresh
    # but committed afterwards also invalidates recommendations.
    return (
        db.execute(
            text(f"""
            SELECT l.slug,l.label,l.kind,c.recordings
            FROM archive_subject_connections c JOIN archive_labels l ON l.id=c.related_id
            WHERE c.subject_id=:id AND {PUBLIC_LABEL}
              AND NOT EXISTS (
                  SELECT 1 FROM archive_labels l
                  CROSS JOIN LATERAL ({LABEL_FAMILY}) f
                  LEFT JOIN archive_label_feedback e ON e.label_id=f.label_id
                  WHERE l.id IN (c.subject_id,c.related_id)
                  GROUP BY l.id
                  HAVING count(e.id)<>CASE WHEN l.id=c.subject_id THEN c.subject_feedback ELSE c.related_feedback END
              )
            ORDER BY c.recordings DESC,l.slug LIMIT 6
        """),
            {"id": subject_id},
        )
        .mappings()
        .all()
    )
