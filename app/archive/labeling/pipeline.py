from __future__ import annotations

from typing import Any

from sqlalchemy import text

from app.archive.entity_sql import LABEL_FAMILY
from app.archive.public_labels import PUBLIC_LABEL
from app.archive.transcript_selection import CAPTION_SEGMENT_SQL, select_preferred_transcript

from .extractors import extract_alias_candidates, extract_keyphrase_candidates, extract_title_alias_candidates
from .normalization import slugify_label
from .policy import classify_candidate
from .repository import (
    ASSIGNMENT_SOURCES,
    create_extraction_run,
    finish_extraction_run,
    insert_assignment,
    upsert_label_candidate,
)
from .windows import build_windows_from_segments, load_source_segments, persist_windows

_DEFAULT_POLICY: dict[str, Any] = {
    "min_publish_score": 0.90,
    "min_review_score": 0.65,
    "min_evidence_count": 2,
    "min_distinct_videos": 1,
    "require_existing_canonical": False,
    "auto_publish_enabled": True,
}


def _fetch_all_dicts(result: Any) -> list[dict]:
    if hasattr(result, "mappings"):
        return [dict(row) for row in result.mappings().all()]
    if hasattr(result, "all"):
        return [dict(row) for row in result.all()]
    first = result.first() if hasattr(result, "first") else None
    return [] if first is None else [dict(first)]


def _fetch_first_dict(result: Any) -> dict | None:
    if hasattr(result, "mappings"):
        row = result.mappings().first()
    elif hasattr(result, "first"):
        row = result.first()
    else:
        row = None
    return None if row is None else dict(row)


def _load_existing_aliases(db: Any) -> list[dict]:
    # Use the name itself unless an editor has explicitly configured that
    # spelling. Keep merged spellings tied to their original rows for undo.
    # The extractor independently rejects collisions across public subjects.
    statement = text(f"""
        WITH family AS MATERIALIZED (
            SELECT l.id AS label_id,l.label,l.kind,l.status AS label_status,s.id AS original_id,s.label AS name,
                   btrim(regexp_replace(lower(s.label), '[^a-z0-9]+', ' ', 'g')) AS normalized_name
            FROM archive_labels AS l
            JOIN LATERAL ({LABEL_FAMILY}) f ON TRUE
            JOIN archive_labels s ON s.id=f.label_id
            WHERE {PUBLIC_LABEL}
        ), spellings AS (
            SELECT f.label_id, f.label, f.kind, f.label_status, a.alias, a.normalized_alias, a.status, a.is_ambiguous
            FROM family f JOIN archive_label_aliases a ON a.label_id=f.original_id WHERE a.status='active'
            UNION ALL
            SELECT f.label_id, f.label, f.kind, f.label_status, f.name, f.normalized_name, 'active', false
            FROM family f WHERE NOT EXISTS (
                SELECT 1 FROM archive_label_aliases a
                WHERE a.label_id=f.original_id AND a.normalized_alias=f.normalized_name
            )
        )
        SELECT * FROM spellings a WHERE NOT EXISTS (
            SELECT 1 FROM archive_label_aliases competing
            WHERE competing.normalized_alias=a.normalized_alias AND competing.status='active'
              AND NOT EXISTS (
                  SELECT FROM family f WHERE f.original_id=competing.label_id AND f.label_id=a.label_id
              )
        )
        ORDER BY label, alias
    """)
    return _fetch_all_dicts(db.execute(statement))


def _load_policy(db: Any, label_kind: str, unit_type: str, extraction_tier: str) -> dict:
    statement = text("""
        SELECT *
        FROM archive_label_policies
        WHERE label_kind = :label_kind
          AND unit_type = :unit_type
          AND extraction_tier = :extraction_tier
        LIMIT 1
        """)
    result = db.execute(
        statement,
        {"label_kind": label_kind, "unit_type": unit_type, "extraction_tier": extraction_tier},
    )
    row = _fetch_first_dict(result)
    if row is None:
        return dict(_DEFAULT_POLICY)
    policy = dict(_DEFAULT_POLICY)
    policy.update(row)
    return policy


def _candidate_existing_canonical(candidate: Any) -> bool:
    evidence = getattr(candidate, "evidence", ()) or ()
    for item in evidence:
        if str(item.get("extractor") or "").lower() in {"alias", "title"}:
            return True
    return False


def _coerce_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    return int(value)


def _load_video_title(db: Any, video_id: str) -> str:
    row = _fetch_first_dict(db.execute(text("SELECT title FROM videos WHERE id = :video_id"), {"video_id": video_id}))
    return str(row.get("title") or "") if row else ""


def _load_preferred_source_segments(db: Any, video_id: str) -> tuple[str, list[dict]]:
    """Load one transcript source so corroborating transcripts do not double-count evidence."""
    whisper_segments = load_source_segments(db, video_id, "whisper")
    youtube_segments = load_source_segments(db, video_id, "youtube")
    if not whisper_segments and not youtube_segments:
        return "whisper", []
    duration_row = None
    if hasattr(db, "execute"):
        duration_row = _fetch_first_dict(
            db.execute(
                text("SELECT duration_seconds, content_start_ms FROM videos WHERE id = :video_id"),
                {"video_id": video_id},
            )
        )
    duration_ms = int((duration_row or {}).get("duration_seconds") or 0) * 1000
    if duration_ms <= 0:
        duration_ms = max([int(row.get("end_ms") or 0) for row in [*whisper_segments, *youtube_segments]] or [1])
    selected = select_preferred_transcript(
        whisper_segments,
        youtube_segments,
        duration_ms=max(1, duration_ms),
    )
    content_start_ms = int((duration_row or {}).get("content_start_ms") or 0)
    return selected.source, [row for row in selected.segments if int(row["end_ms"]) > content_start_ms]


DETERMINISTIC_LABEL_VERSION = "canonical-alias-v1"


def pending_canonical_label_videos(
    db: Any, *, limit: int, recent_only: bool = False, video_id: str | None = None
) -> list[str]:
    rows = db.execute(
        text(f"""
            SELECT CAST(v.id AS text)
            FROM videos v
            WHERE (CAST(:video_id AS uuid) IS NULL OR v.id = CAST(:video_id AS uuid))
              AND (NOT :recent_only OR v.updated_at >= now() - interval '7 days')
              AND COALESCE(v.duration_seconds, 0) > 0
              AND COALESCE(v.title, '') NOT ILIKE '%NO STREAM TODAY%'
              AND (
                  (v.state = 'completed' AND EXISTS (SELECT 1 FROM segments s WHERE s.video_id = v.id))
                  OR (v.caption_ingest_state = 'completed' AND EXISTS ({CAPTION_SEGMENT_SQL}))
              )
              AND (CAST(:video_id AS uuid) IS NOT NULL OR NOT EXISTS (
                  SELECT 1 FROM archive_extraction_runs r WHERE r.video_id = v.id
                  AND r.model_name = 'deterministic' AND r.prompt_version = :version AND r.status = 'completed'
              ))
            ORDER BY v.updated_at DESC NULLS LAST, v.id
            LIMIT :limit
        """),
        {"video_id": video_id, "recent_only": recent_only, "version": DETERMINISTIC_LABEL_VERSION, "limit": limit},
    ).scalars()
    return list(rows)


def recognize_canonical_labels(db: Any, video_id: str, *, repeat: bool = False) -> dict:
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": f"canonical-labels:{video_id}"})
    prev = db.execute(
        text("""
            SELECT EXISTS (SELECT 1 FROM archive_extraction_runs WHERE video_id = :video_id
                           AND model_name = 'deterministic' AND prompt_version = :version AND status = 'completed')
        """),
        {"video_id": video_id, "version": DETERMINISTIC_LABEL_VERSION},
    ).scalar_one()
    if prev and not repeat:
        return {"video_id": video_id, "status": "already_completed"}
    return extract_labels_for_video(db, video_id, prompt_version=DETERMINISTIC_LABEL_VERSION)


def extract_labels_for_video(
    db: Any,
    video_id: str,
    extraction_tier: str = "cheap",
    *,
    title_only: bool = False,
    include_keyphrases: bool = False,
    run_id: str | None = None,
    prompt_version: str | None = None,
) -> dict:
    run_scope = "video_title" if title_only else "video"
    if run_id is None:
        run_id = create_extraction_run(
            db,
            scope=run_scope,
            extraction_tier=extraction_tier,
            video_id=video_id,
            model_name="deterministic",
            prompt_version=prompt_version,
        )
    metrics = {"windows": 0, "candidates": 0, "assignments": 0}

    try:
        window_dicts: list[dict] = []
        if not title_only:
            source, segments = _load_preferred_source_segments(db, video_id)
            windows = build_windows_from_segments(segments, source=source)
            persist_windows(db, video_id, windows)
            metrics["windows"] += len(windows)
            window_dicts.extend(
                {
                    "id": window.text_hash,
                    "video_id": video_id,
                    "source": source,
                    "text": window.text,
                    "start_ms": window.start_ms,
                    "end_ms": window.end_ms,
                }
                for window in windows
            )

        aliases = _load_existing_aliases(db)
        candidates = [] if title_only else extract_alias_candidates(window_dicts, aliases)
        title = _load_video_title(db, video_id)
        candidates.extend(extract_title_alias_candidates({"id": video_id, "title": title}, aliases))
        if include_keyphrases and not title_only:
            candidates.extend(extract_keyphrase_candidates(window_dicts, min_distinct_videos=1, min_occurrences=3))
        metrics["candidates"] = len(candidates)

        # Parallel workers upsert many of the same automatic labels. Sort by
        # slug so every transaction takes per-label advisory locks in the same
        # order, avoiding lock-order deadlocks across workers.
        candidates.sort(key=lambda candidate: (slugify_label(candidate.label), candidate.kind, candidate.label))

        for candidate in candidates:
            evidence = list(candidate.evidence)
            distinct_videos = len({str(item.get("video_id") or "") for item in evidence if item.get("video_id")})
            title_evidence = bool(evidence) and all(
                str(item.get("extractor") or "").lower() == "title" for item in evidence
            )
            unit_type = "vod" if title_evidence else "window"
            policy = _load_policy(db, candidate.kind, unit_type, extraction_tier)
            existing_canonical = _candidate_existing_canonical(candidate)
            if title_evidence and candidate.kind == "person":
                person_present = any(bool(item.get("person_presence")) for item in evidence)
                publish_tier, assignment_status = (
                    ("gold", "auto_published") if person_present else ("bronze", "candidate")
                )
            elif title_evidence and candidate.kind in {"category", "series", "game", "meme", "event"}:
                publish_tier, assignment_status = "gold", "auto_published"
            elif not title_evidence and candidate.kind == "person":
                # Transcript mentions are useful evidence, but never proof that
                # someone was physically or remotely present on stream.
                publish_tier, assignment_status = "bronze", "candidate"
            else:
                publish_tier, assignment_status = classify_candidate(
                    {
                        "label": candidate.label,
                        "kind": candidate.kind,
                        "unit_type": unit_type,
                        "confidence_score": candidate.confidence_score,
                        "evidence_count": len(evidence),
                        "distinct_videos": distinct_videos,
                        "source": str(evidence[0].get("extractor") or "hybrid") if evidence else "hybrid",
                    },
                    policy,
                    existing_canonical=existing_canonical,
                )

            label_status = "published" if assignment_status == "auto_published" else "candidate"
            # Never re-slug a recognized name or copy inherited aliases back
            # onto the surviving label. Both would create drift after an undo.
            label_id = candidate.label_id or upsert_label_candidate(
                db,
                label=candidate.label,
                kind=candidate.kind,
                aliases=list(candidate.aliases),
                confidence_score=candidate.confidence_score,
                source="automatic",
                publish_tier=publish_tier,
                status=label_status,
                run_id=run_id,
            )

            label_row = _fetch_first_dict(
                db.execute(
                    text("SELECT status, canonical_id FROM archive_labels WHERE id = :label_id"),
                    {"label_id": label_id},
                )
            )
            if label_row and str(label_row.get("status") or "").lower() in {"rejected", "merged", "hidden"}:
                continue

            for item in evidence:
                source = str(item.get("extractor") or "hybrid")
                if source not in ASSIGNMENT_SOURCES:
                    source = "hybrid"
                insert_assignment(
                    db,
                    label_id=label_id,
                    video_id=str(item.get("video_id") or video_id),
                    unit_type=unit_type,
                    status=assignment_status,
                    publish_tier=publish_tier,
                    confidence_score=candidate.confidence_score,
                    evidence=[item],
                    source=source,
                    run_id=run_id,
                    start_ms=None if unit_type == "vod" else _coerce_int(item.get("start_ms")),
                    end_ms=None if unit_type == "vod" else _coerce_int(item.get("end_ms")),
                    window_id=None,
                    chapter_id=None,
                    component_scores={
                        **dict(candidate.component_scores),
                        "source": source,
                    },
                )
                metrics["assignments"] += 1

        finish_extraction_run(db, run_id, "completed", metrics)
        return {"video_id": video_id, "extraction_tier": extraction_tier, "run_id": run_id, **metrics}
    except Exception as exc:
        # SQL errors such as deadlocks leave the current transaction aborted.
        # Roll back before attempting to persist failed-run status. For
        # externally pre-created runs, the run row was already committed by the
        # caller and can be safely updated after rollback. For internally-created
        # runs, rollback may remove the run row; the best-effort update is still
        # harmless and preserves the old API behavior for non-SQL failures.
        try:
            db.rollback()
        except Exception:
            pass
        finish_extraction_run(db, run_id, "failed", metrics, error=str(exc))
        raise


__all__ = [
    "extract_labels_for_video",
]
