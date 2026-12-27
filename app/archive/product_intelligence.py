"""Citation-backed product intelligence assembled from canonical PostgreSQL search."""

from __future__ import annotations

from collections import defaultdict
from datetime import date
from typing import Literal

from sqlalchemy import text

from .. import crud
from ..schemas import (
    ArchiveEvidenceMoment,
    QuotedMoment,
    QuotedMomentsResponse,
    RelatedEpisode,
    RelatedEpisodesResponse,
    TopicTimelineBucket,
    TopicTimelineResponse,
)
from .entity_sql import ASSIGNMENT_LABEL_ROOT, LABEL_FAMILY
from .intelligence_queries.periods import bucket_period_and_label
from .public_labels import PUBLIC_ASSIGNMENT, PUBLIC_LABEL

TOPIC_TIMELINE_PAGE_SIZE = 500
TOPIC_TIMELINE_MAX_PAGES = 20


def _bucket_key(value: date, granularity: Literal["week", "month"]) -> tuple[str, str]:
    return bucket_period_and_label(value, granularity)


def build_topic_timeline(
    db,
    *,
    slug: str,
    granularity: Literal["week", "month"],
    date_from: date | None,
    date_to: date | None,
) -> TopicTimelineResponse:
    """Bucket a topic's mentions by broadcast date across every matching video.

    Pages through grouped search so counts are not limited to the first page
    of results, bounded at TOPIC_TIMELINE_MAX_PAGES pages.
    """

    query = slug.replace("-", " ").strip()
    filters = {
        **({"date_from": date_from.isoformat()} if date_from else {}),
        **({"date_to": date_to.isoformat()} if date_to else {}),
    }
    buckets: dict[str, dict] = defaultdict(lambda: {"label": "", "moments": [], "videos": set()})
    for page_number in range(TOPIC_TIMELINE_MAX_PAGES):
        grouped = crud.get_grouped_search(
            db,
            q=query,
            source="best",
            limit=TOPIC_TIMELINE_PAGE_SIZE,
            offset=page_number * TOPIC_TIMELINE_PAGE_SIZE,
            filters=filters,
        )
        for group in grouped.groups:
            broadcast_date = group.video.broadcast_date
            if broadcast_date is None:
                continue
            moments = [
                moment for moment in group.moments if not moment.title_match and 0 <= moment.start_ms < moment.end_ms
            ]
            if not moments:
                continue
            key, label = _bucket_key(broadcast_date, granularity)
            bucket = buckets[key]
            bucket["label"] = label
            bucket["videos"].add(str(group.video.id))
            for moment in moments:
                bucket["moments"].append(
                    ArchiveEvidenceMoment(
                        video=group.video,
                        start_ms=moment.start_ms,
                        end_ms=moment.end_ms,
                        snippet=moment.snippet,
                        topic=query,
                    )
                )
        if grouped.total_moments < TOPIC_TIMELINE_PAGE_SIZE:
            break
    return TopicTimelineResponse(
        topic=query,
        granularity=granularity,
        date_from=date_from,
        date_to=date_to,
        buckets=[
            TopicTimelineBucket(
                period=key,
                label=value["label"],
                mention_count=len(value["moments"]),
                episode_count=len(value["videos"]),
                evidence=value["moments"][:5],
            )
            for key, value in sorted(buckets.items())
        ],
    )


def related_episodes(db, *, video_id, limit: int = 8) -> RelatedEpisodesResponse:
    rows = (
        db.execute(
            text(f"""
            WITH source_labels AS (
                SELECT DISTINCT l.id, l.slug, l.label, l.kind
                FROM archive_label_assignments a
                JOIN LATERAL ({ASSIGNMENT_LABEL_ROOT}) root ON TRUE
                JOIN archive_labels l ON l.id = root.id
                WHERE a.video_id = :video_id AND ({PUBLIC_ASSIGNMENT}) AND ({PUBLIC_LABEL})
            ), source_features AS (
                SELECT 'tag' AS family, t.slug, 'Shared tag: ' || t.label AS reason,
                       CASE WHEN t.kind IN ('category', 'format') THEN 0.5 ELSE 2 END AS weight
                FROM archive_video_taggings vt JOIN archive_video_tags t ON t.id = vt.tag_id
                WHERE vt.video_id = :video_id AND t.status = 'published'
                UNION ALL
                SELECT 'person', p.slug, 'Shared person: ' || p.display_name,
                       CASE WHEN vp.role = 'host' THEN 0.5 ELSE 3 END
                FROM archive_video_people vp JOIN archive_people p ON p.id = vp.person_id
                WHERE vp.video_id = :video_id AND p.status = 'published'
                UNION ALL
                SELECT CASE WHEN kind = 'person' THEN 'person' ELSE 'tag' END, slug,
                       CASE WHEN kind = 'person' THEN 'Shared person: ' ELSE 'Shared subject: ' END || label,
                       CASE WHEN kind = 'category' THEN 0.5 WHEN kind = 'person' THEN 3 ELSE 4 END
                FROM source_labels
            ), features AS (
                SELECT DISTINCT ON (family, slug) family, slug, reason, weight
                FROM source_features ORDER BY family, slug, weight DESC, reason
            ), hits AS (
                SELECT vt.video_id, sf.family, sf.slug
                FROM features sf
                JOIN archive_video_tags t ON sf.family = 'tag' AND t.slug = sf.slug AND t.status = 'published'
                JOIN archive_video_taggings vt ON vt.tag_id = t.id AND vt.video_id <> :video_id
                UNION
                SELECT vp.video_id, sf.family, sf.slug
                FROM features sf
                JOIN archive_people p ON sf.family = 'person' AND p.slug = sf.slug AND p.status = 'published'
                JOIN archive_video_people vp ON vp.person_id = p.id AND vp.video_id <> :video_id
                UNION
                SELECT a.video_id, sf.family, sf.slug
                FROM features sf JOIN archive_labels l ON l.slug = sf.slug
                    AND sf.family = CASE WHEN l.kind = 'person' THEN 'person' ELSE 'tag' END
                JOIN LATERAL ({LABEL_FAMILY}) members ON TRUE
                JOIN archive_label_assignments a ON a.label_id = members.label_id AND a.video_id <> :video_id
                WHERE ({PUBLIC_ASSIGNMENT}) AND ({PUBLIC_LABEL})
            ), weighted_hits AS (
                SELECT hits.video_id, f.reason,
                       f.weight / ln(2.0 + COUNT(*) OVER (PARTITION BY hits.family, hits.slug)) AS weight
                FROM hits JOIN features f USING (family, slug)
                JOIN videos v ON v.id = hits.video_id
                WHERE v.broadcast_kind IS DISTINCT FROM 'no_stream'
            )
            SELECT h.video_id, SUM(h.weight)::float AS score,
                   array_agg(h.reason ORDER BY h.weight DESC, h.reason) AS reasons
            FROM weighted_hits h JOIN videos v ON v.id = h.video_id
            GROUP BY h.video_id, v.broadcast_date
            ORDER BY score DESC, v.broadcast_date DESC NULLS LAST, h.video_id LIMIT :limit
        """),
            {"video_id": video_id, "limit": limit},
        )
        .mappings()
        .all()
    )
    videos = {str(video.id): video for video in crud.get_videos_by_ids(db, [str(row["video_id"]) for row in rows])}
    return RelatedEpisodesResponse(
        items=[
            RelatedEpisode(video=videos[str(row["video_id"])], score=float(row["score"]), reasons=list(row["reasons"]))
            for row in rows
            if str(row["video_id"]) in videos
        ]
    )


def quoted_moments(db, *, video_id, limit: int = 10) -> QuotedMomentsResponse:
    rows = (
        db.execute(
            text("""
            SELECT start_ms,end_ms,COALESCE(NULLIF(text,''),'Saved transcript moment') AS snippet,
                   COUNT(*)::int AS quote_count
            FROM favorites WHERE video_id=:video_id
            GROUP BY start_ms,end_ms,COALESCE(NULLIF(text,''),'Saved transcript moment')
            ORDER BY quote_count DESC,start_ms ASC LIMIT :limit
        """),
            {"video_id": video_id, "limit": limit},
        )
        .mappings()
        .all()
    )
    return QuotedMomentsResponse(
        video_id=video_id,
        items=[QuotedMoment(**dict(row)) for row in rows],
    )
