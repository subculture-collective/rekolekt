"""Canonical subjects, their evidence, and read-only editorial operations."""

from datetime import date, datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel

from ..archive.enrichment_health import load_queue_guardrail_snapshot
from ..archive.enrichment_queue import queue_status
from ..archive.entity_sql import ASSIGNMENT_LABEL_ROOT, LABEL_FAMILY
from ..archive.free_health import load_free_inference_health
from ..archive.labeling.normalization import normalized_alias
from ..archive.public_labels import PUBLIC_ASSIGNMENT, PUBLIC_LABEL
from ..archive.query_support import execute, query_mappings
from ..archive.transcript_selection import CAPTION_SEGMENT_SQL
from ..db import get_db
from ..exceptions import NotFoundError
from ..security import ROLE_ADMIN, require_role
from ..settings import settings

router = APIRouter(tags=["Archive"])
Role = Literal["appearance", "subject", "mention"]


class Subject(BaseModel):
    slug: str
    label: str
    kind: str


class Connection(Subject):
    recordings: int


class Recording(BaseModel):
    video_id: UUID
    title: str
    broadcast_date: date | None
    start_ms: int | None
    role: Role
    chapter: str | None
    snippet: str | None


class Coverage(BaseModel):
    month: str
    recordings: int
    matched: int


class SubjectPage(Subject):
    description: str | None
    parent: Subject | None
    children: list[Subject]
    related: list[Connection]
    roles: dict[Role, int]
    total: int
    items: list[Recording]
    months: list[Coverage]


# Resolve the old slug before walking the family. An ambiguous name or alias
# must never silently send a reader to one of several different people.
def _resolve(db, key: str):
    rows = query_mappings(
        db,
        f"""
        WITH matches AS (
            SELECT id AS label_id, 1 AS priority FROM archive_labels WHERE slug=:key
            UNION ALL SELECT id, 2 FROM archive_labels WHERE lower(label)=lower(:key)
            UNION ALL SELECT label_id, 3 FROM archive_label_aliases
            WHERE normalized_alias=:alias AND :alias<>'' AND status='active' AND NOT is_ambiguous
        )
        SELECT l.id, l.slug, l.label, l.kind, l.description, l.parent_id, min(a.priority) AS priority
        FROM matches a JOIN archive_labels l ON l.id=({ASSIGNMENT_LABEL_ROOT})
        WHERE {PUBLIC_LABEL}
        GROUP BY l.id ORDER BY priority LIMIT 2
    """,
        {"key": key, "alias": normalized_alias(key)},
    )
    if not rows or (len(rows) == 2 and rows[0]["priority"] == rows[1]["priority"]):
        raise NotFoundError("No single published subject matches this name")
    return rows[0]


# One vote per recording. Keep role counts independent because a person can
# both appear in and be discussed during a single broadcast.
_EVIDENCE = f"""
    WITH family AS MATERIALIZED (
        SELECT s.id,s.slug,s.kind FROM archive_labels l
        CROSS JOIN LATERAL ({LABEL_FAMILY}) f
        JOIN archive_labels s ON s.id=f.label_id WHERE l.id=:id
    ), evidence AS (
        SELECT a.video_id, a.start_ms, a.end_ms,
            CASE WHEN :kind='person' AND a.evidence->0->>'person_role' IN ('guest','host','caller')
                 THEN 'appearance'
                 WHEN a.evidence->0->>'person_role'='mentioned' THEN 'mention'
                 WHEN a.unit_type='chapter' OR a.evidence->0->>'person_role'='subject'
                      OR a.unit_type='vod' THEN 'subject'
                 ELSE 'mention' END AS role,
            left(coalesce(a.evidence->0->>'snippet',a.evidence->0->>'text'),300) AS snippet
        FROM family f JOIN archive_label_assignments a ON a.label_id=f.id
        WHERE {PUBLIC_ASSIGNMENT}
          AND (a.unit_type <> 'chapter' OR EXISTS (
            SELECT FROM archive_video_chapters c WHERE c.id=a.chapter_id AND c.video_id=a.video_id
              AND c.status='published' AND c.start_ms<=a.start_ms AND c.end_ms>a.start_ms))
        UNION ALL
        SELECT vp.video_id, NULL, NULL,
            CASE WHEN vp.role IN ('host','guest','caller') THEN 'appearance'
                 WHEN vp.role='mentioned' THEN 'mention' ELSE 'subject' END, NULL
        FROM family f JOIN archive_people p ON p.slug=f.slug AND p.status='published'
        JOIN archive_video_people vp ON vp.person_id=p.id WHERE f.kind='person'
        UNION ALL
        SELECT vt.video_id, NULL, NULL, 'subject', NULL
        FROM family f JOIN archive_video_tags t ON t.slug=f.slug AND t.status='published'
        JOIN archive_video_taggings vt ON vt.tag_id=t.id WHERE f.kind<>'person'
    ), eligible AS MATERIALIZED (
        SELECT v.id, coalesce(v.title,v.youtube_id) AS title, v.broadcast_date, v.duration_seconds
        FROM videos v WHERE v.broadcast_kind<>'no_stream' AND v.youtube_id<>'' AND v.duration_seconds>0
          AND (EXISTS (SELECT FROM segments s WHERE s.video_id=v.id)
            OR EXISTS ({CAPTION_SEGMENT_SQL}))
    ), hits AS MATERIALIZED (
        SELECT e.*,v.broadcast_date,v.title,v.duration_seconds FROM evidence e JOIN eligible v ON e.video_id=v.id
        WHERE (e.start_ms IS NULL AND e.end_ms IS NULL) OR (e.start_ms>=0 AND e.start_ms<v.duration_seconds*1000 AND e.end_ms>e.start_ms)
    ), picks AS MATERIALIZED (
        SELECT DISTINCT ON (video_id) * FROM hits WHERE :role='all' OR role=:role
        ORDER BY video_id, role='appearance' DESC, role='subject' DESC, start_ms, snippet
    )
"""

# A shared ten-minute stretch is stronger evidence of a connection than two
# unrelated mentions eight hours apart. Count each broadcast only once.
_RELATED = f"""
    , windows AS (
        SELECT DISTINCT video_id, duration_seconds, start_ms / 600000 AS bucket
        FROM hits WHERE start_ms IS NOT NULL
    ), neighbors AS (
        SELECT DISTINCT a.label_id, a.video_id FROM windows w
        JOIN archive_label_assignments a ON a.video_id=w.video_id
          AND a.start_ms>=w.bucket*600000 AND a.start_ms<(w.bucket+1)*600000
        WHERE a.start_ms<w.duration_seconds*1000 AND a.end_ms>a.start_ms AND {PUBLIC_ASSIGNMENT}
    ), roots AS (
        SELECT DISTINCT a.label_id, ({ASSIGNMENT_LABEL_ROOT}) AS root FROM (SELECT DISTINCT label_id FROM neighbors) a
    ), related AS (
    SELECT l.slug,l.label,l.kind,count(DISTINCT n.video_id) AS recordings
    FROM neighbors n JOIN roots r USING(label_id) JOIN archive_labels l ON l.id=r.root
    WHERE l.id<>:id AND {PUBLIC_LABEL} GROUP BY l.id ORDER BY recordings DESC,l.slug LIMIT 6
    )
"""


_PAGE = _EVIDENCE + _RELATED + """
    , months AS (
        SELECT to_char(v.broadcast_date,'YYYY-MM') AS month, count(*) AS recordings, count(p.video_id) AS matched
        FROM eligible v LEFT JOIN picks p ON p.video_id=v.id
        WHERE v.broadcast_date < date_trunc('month', now() AT TIME ZONE 'UTC')::date GROUP BY 1
    ), results AS (
        SELECT p.video_id,p.title,p.role,p.broadcast_date,p.start_ms,p.snippet,
          (SELECT title FROM archive_video_chapters c WHERE c.video_id=p.video_id AND c.status='published'
            AND c.start_ms<=p.start_ms AND c.end_ms>p.start_ms ORDER BY c.start_ms DESC,c.id LIMIT 1) AS chapter
        FROM picks p WHERE :month='all' OR to_char(p.broadcast_date,'YYYY-MM')=:month
    )
    SELECT (SELECT count(*) FROM results) AS total,
        CASE WHEN :include_related THEN (SELECT json_agg(r ORDER BY r.recordings DESC, r.slug) FROM related r) END AS related,
        (SELECT json_object_agg(role,n) FROM (SELECT role,count(DISTINCT video_id) n FROM hits GROUP BY role) r) AS roles,
        (SELECT json_agg(m ORDER BY m.month) FROM months m) AS months,
        (SELECT json_agg(r ORDER BY r.broadcast_date DESC NULLS LAST,r.video_id)
         FROM (SELECT * FROM results ORDER BY broadcast_date DESC NULLS LAST,video_id LIMIT :limit OFFSET :offset) r) AS items
"""


@router.get("/archive/entities/{key}", response_model=SubjectPage)
def subject_page(
    key: str,
    role: Role | None = None,
    month: str | None = Query(None, pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$"),
    limit: int = Query(8, ge=1, le=50),
    offset: int = Query(0, ge=0, le=1000000),
    db=Depends(get_db),
):
    # Avoid the same per-request JIT overhead as the directory query.
    execute(db, "SET LOCAL jit = off")
    subject = _resolve(db, key)
    params = {**subject, "role": role or "all", "month": month or "all", "limit": limit, "offset": offset}
    params["include_related"] = offset == 0 and not month and not role
    page = query_mappings(db, _PAGE, params)[0]
    links = query_mappings(
        db,
        f"""
        SELECT l.id,l.slug,l.label,l.kind FROM archive_labels l
        WHERE (l.id=:parent_id OR l.parent_id=:id) AND {PUBLIC_LABEL} ORDER BY l.label,l.slug
    """,
        params,
    )
    return {
        **subject,
        "parent": next((r for r in links if r["id"] == subject["parent_id"]), None),
        "children": [r for r in links if r["id"] != subject["parent_id"]],
        "related": page["related"] or [],
        "total": page["total"],
        "months": page["months"] or [],
        "roles": page["roles"] or {},
        "items": page["items"] or [],
    }


class FreeInferenceProvider(BaseModel):
    route: str
    provider: str
    model: str
    status: str
    reason: str | None
    available_at: datetime | None
    unit: str
    limit: int
    used: int
    recordings: int
    completed: int
    failed: int
    avg_seconds: float | None


class FreeInferenceFailure(BaseModel):
    video_id: UUID
    reason: str
    route: str


class EntitySuggestion(BaseModel):
    label: str
    kind: str


class AliasSuggestion(BaseModel):
    label: str
    canonical: str


class RecordingReview(BaseModel):
    video_id: UUID
    title: str
    route: str
    entities: list[EntitySuggestion]
    aliases: list[AliasSuggestion]
    flagged_chapters: list[int]


class FreeInferenceHealth(BaseModel):
    reviews: list[RecordingReview]
    enabled: bool
    active_route: str | None
    providers: list[FreeInferenceProvider]
    estimated_savings_usd: float | None
    failures: list[FreeInferenceFailure]


class Health(BaseModel):
    status: str
    reason: str | None
    jobs: dict[str, int]
    usage: dict[str, float]
    daily_limit: float
    attempt_limit: int
    latest_success: datetime | None
    recordings: int
    chaptered: int
    review: int
    free_inference: FreeInferenceHealth | None = None


@router.get("/admin/archive/intelligence", response_model=Health, response_model_exclude_unset=True)
def intelligence_health(db=Depends(get_db), user=Depends(require_role(ROLE_ADMIN))):
    model = settings.ARCHIVE_ENRICHMENT_MODEL
    state = queue_status(db, model)
    if state["reason"] not in (
        None,
        "credit_exhausted",
        "provider_cooldown",
        "provider_failure",
        "interrupted_or_external_run",
    ):
        state["reason"] = "operator_review"
    usage = load_queue_guardrail_snapshot(db, model, settings.ARCHIVE_ENRICHMENT_QUEUE_FAILURE_WINDOW, continuous=True)
    totals = query_mappings(
        db,
        """
        SELECT count(*) AS recordings,
          count(*) FILTER (WHERE EXISTS (SELECT FROM archive_video_chapters c WHERE c.video_id=v.id AND c.status='published')) AS chaptered,
          (SELECT max(finished_at) FROM archive_extraction_runs WHERE model_name=:model AND status='completed') AS latest_success,
          (SELECT count(*) FROM archive_labels WHERE status IN ('candidate','review')) AS review
        FROM videos v WHERE v.broadcast_kind<>'no_stream' AND v.duration_seconds>0 AND v.youtube_id<>''
    """,
        {"model": model},
    )[0]
    report = {
        **totals,
        **state,
        "usage": usage.as_dict(),
        "daily_limit": settings.ARCHIVE_ENRICHMENT_QUEUE_MAX_COST_USD_PER_24H,
        "attempt_limit": settings.ARCHIVE_ENRICHMENT_QUEUE_MAX_ATTEMPTS_PER_24H,
    }
    free_inference = load_free_inference_health(db, settings)
    if free_inference is not None:
        report["free_inference"] = free_inference
    return report
