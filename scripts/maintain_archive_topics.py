#!/usr/bin/env python3
"""Plan enrichment and repair a reviewed alias without deleting evidence."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from uuid import UUID

from sqlalchemy import text

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.archive.enrichment_preflight import IneligibleEnrichmentInputError, preflight_video
from app.archive.enrichment_publication import invalidate_enrichment_views
from app.archive.enrichment_queue import MAX_ATTEMPTS, PRISTINE_SQL, params
from app.archive.labeling.normalization import is_safe_entity_alias, normalized_alias
from app.archive.labeling.pipeline import pending_canonical_label_videos, recognize_canonical_labels
from app.db import session_scope
from app.settings import settings


def plan_enrichment(db, *, limit: int, allow_caption_only: bool, video_id: str | None = None) -> dict:
    model = settings.ARCHIVE_ENRICHMENT_MODEL
    values = {**params(model, allow_caption_only), "limit": limit, "video_id": video_id}
    rows = (
        db.execute(
            text(f"""
            SELECT v.id, v.broadcast_date, v.state <> 'completed' AS caption_only,
                   COALESCE(j.attempts, failures.count) AS prior_attempts
            FROM videos v
            LEFT JOIN archive_enrichment_jobs j ON j.video_id = v.id AND j.model = :model AND j.prompt = :prompt
            CROSS JOIN LATERAL (
                SELECT count(*) FROM archive_extraction_runs r
                WHERE r.video_id = v.id AND r.model_name = :model AND r.prompt_version = :prompt
                  AND r.status = 'failed'
            ) failures
            WHERE {PRISTINE_SQL}
              AND (CAST(:video_id AS uuid) IS NULL OR v.id = CAST(:video_id AS uuid))
              AND (j.status IN ('pending', 'retry') OR j.status IS NULL)
              AND COALESCE(j.attempts, failures.count) < :max_attempts
            ORDER BY v.broadcast_date DESC NULLS LAST, v.created_at DESC, v.id
            LIMIT :limit
        """),
            values,
        )
        .mappings()
        .all()
    )
    costs = (
        db.execute(
            text("""
            SELECT count(*) AS sample_count,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY measured.cost_usd) AS median_cost
            FROM (
                SELECT (metrics->>'cost_usd')::double precision AS cost_usd
                FROM archive_extraction_runs
                WHERE model_name = :model AND prompt_version = :prompt AND status = 'completed'
                  AND jsonb_typeof(metrics->'cost_usd') = 'number'
                ORDER BY finished_at DESC NULLS LAST LIMIT 100
            ) measured
        """),
            values,
        )
        .mappings()
        .one()
    )
    ready, skipped = [], []
    for row in rows:
        video = dict(row)
        try:
            preflight_video(db, str(video["id"]), settings.ARCHIVE_ENRICHMENT_MAX_WINDOW_MINUTES * 60_000)
        except IneligibleEnrichmentInputError as exc:
            skipped.append({**video, "reason": str(exc)})
        else:
            ready.append(video)
    remaining_attempts = sum(MAX_ATTEMPTS - video["prior_attempts"] for video in ready)
    median = costs["median_cost"]
    cap = settings.ARCHIVE_ENRICHMENT_MAX_COST_USD_PER_VIDEO
    return {
        "model": model,
        "prompt": values["prompt"],
        "ready": ready,
        "blocked_by_input_checks": skipped,
        "median_cost_sample_count": costs["sample_count"],
        "estimated_one_attempt_per_ready_video_usd": round(median * len(ready), 6) if median is not None else None,
        "budget_at_per_video_cap_usd": round(cap * len(ready), 6),
        "budget_at_cap_for_remaining_attempts_usd": round(cap * remaining_attempts, 6),
        "queue_max_cost_per_24h_usd": settings.ARCHIVE_ENRICHMENT_QUEUE_MAX_COST_USD_PER_24H,
    }


def quarantine_alias(db, *, label_slug: str, alias: str, reason: str | None) -> dict:
    normalized = normalized_alias(alias)
    lock_clause = "FOR UPDATE OF a" if reason is not None else ""
    target = (
        db.execute(
            text(f"""
            SELECT a.id, a.label_id, a.status, a.is_ambiguous, l.label, l.kind,
                   EXISTS (SELECT 1 FROM archive_label_aliases other
                           WHERE other.normalized_alias = a.normalized_alias
                             AND other.label_id <> a.label_id AND other.status = 'active') AS collision
            FROM archive_label_aliases a JOIN archive_labels l ON l.id = a.label_id
            WHERE l.slug = :slug AND a.normalized_alias = :alias
            {lock_clause}
        """),
            {"slug": label_slug, "alias": normalized},
        )
        .mappings()
        .one_or_none()
    )
    if target is None or target["status"] != "active":
        raise ValueError("the selected label and alias do not identify one active alias")
    if not (
        target["is_ambiguous"]
        or target["collision"]
        or not is_safe_entity_alias(normalized, target["label"], target["kind"])
    ):
        raise ValueError("the selected alias is neither flagged, colliding, nor unsafe for automatic use")

    values = {"label_id": target["label_id"], "alias": normalized, "alias_id": target["id"], "reason": reason}
    # Keep assignments that cite any other evidence or have an editorial review.
    suspect = """
        SELECT a.* FROM archive_label_assignments a
        CROSS JOIN LATERAL (SELECT CASE WHEN jsonb_typeof(a.evidence) = 'array'
                         THEN a.evidence ELSE '[]'::jsonb END AS evidence) payload
        WHERE a.label_id = :label_id AND a.source = 'alias' AND a.unit_type = 'window'
          AND a.status = 'auto_published'
          AND jsonb_array_length(payload.evidence) > 0
          AND NOT EXISTS (
              SELECT 1 FROM jsonb_array_elements(payload.evidence) e
              WHERE (e->>'extractor', e->>'matched_alias') IS DISTINCT FROM ('alias', CAST(:alias AS text))
          )
          AND NOT EXISTS (SELECT 1 FROM archive_label_feedback f WHERE f.assignment_id = a.id)
    """
    if reason is None:
        affected = (
            db.execute(
                text(f"SELECT count(*) AS assignments, count(DISTINCT video_id) AS videos FROM ({suspect}) AS suspect"),
                values,
            )
            .mappings()
            .one()
        )
        return {"mode": "dry_run", "label": target["label"], "alias": normalized, **dict(affected)}

    values["batch_id"] = db.execute(
        text("""
            INSERT INTO archive_enrichment_maintenance(operation, reason)
            VALUES ('topic_alias_quarantine', :reason) RETURNING id
        """),
        values,
    ).scalar_one()
    db.execute(
        text("""
            INSERT INTO archive_enrichment_maintenance_rows(batch_id, table_name, row_id, row_data)
            SELECT :batch_id, 'archive_label_aliases', a.id::text, to_jsonb(a)
            FROM archive_label_aliases a WHERE a.id = :alias_id
        """),
        values,
    )
    affected = (
        db.execute(
            text(f"""
            WITH suspect AS ({suspect} FOR UPDATE OF a),
            snapshot AS (
                INSERT INTO archive_enrichment_maintenance_rows(batch_id, table_name, row_id, row_data)
                SELECT :batch_id, 'archive_label_assignments', id::text, to_jsonb(suspect) FROM suspect
                RETURNING row_id
            )
            UPDATE archive_label_assignments a SET status = 'shadow', updated_at = b.created_at
            FROM snapshot s, archive_enrichment_maintenance b
            WHERE s.row_id = a.id::text AND b.id = :batch_id
            RETURNING a.video_id
        """),
            values,
        )
        .scalars()
        .all()
    )
    db.execute(text("UPDATE archive_label_aliases SET status = 'inactive' WHERE id = :alias_id"), values)
    return {
        "mode": "applied",
        "batch_id": values["batch_id"],
        "label": target["label"],
        "alias": normalized,
        "assignments": len(affected),
        "videos": len(set(affected)),
    }


def restore_alias(db, *, batch_id: str, reason: str) -> dict:
    values = {"batch_id": batch_id, "reason": reason}
    batch = db.execute(
        text("""
            SELECT created_at FROM archive_enrichment_maintenance
            WHERE id = :batch_id AND operation = 'topic_alias_quarantine' FOR UPDATE
        """),
        values,
    ).scalar_one_or_none()
    if batch is None:
        raise ValueError("no alias quarantine batch with that ID")
    values["quarantined_at"] = batch
    alias_count = db.execute(
        text("""
            UPDATE archive_label_aliases a SET status = s.row_data->>'status'
            FROM archive_enrichment_maintenance_rows s
            WHERE s.batch_id = :batch_id AND s.table_name = 'archive_label_aliases'
              AND a.id::text = s.row_id
              AND to_jsonb(a) = s.row_data || '{"status":"inactive"}'::jsonb
        """),
        values,
    ).rowcount
    expected = db.execute(
        text("""
            SELECT count(*) FROM archive_enrichment_maintenance_rows
            WHERE batch_id = :batch_id AND table_name = 'archive_label_assignments'
        """),
        values,
    ).scalar_one()
    restored = db.execute(
        text("""
            UPDATE archive_label_assignments a SET status = s.row_data->>'status',
                updated_at = CAST(s.row_data->>'updated_at' AS timestamptz)
            FROM archive_enrichment_maintenance_rows s
            WHERE s.batch_id = :batch_id AND s.table_name = 'archive_label_assignments'
              AND a.id::text = s.row_id AND a.updated_at = :quarantined_at
              AND (to_jsonb(a) - 'updated_at') = (s.row_data - 'updated_at') || '{"status":"shadow"}'::jsonb
              AND NOT EXISTS (SELECT 1 FROM archive_label_feedback f WHERE f.assignment_id = a.id)
        """),
        values,
    ).rowcount
    if alias_count != 1 or restored != expected:
        raise ValueError("quarantined rows changed after the batch; restore rolled back")
    restore_id = db.execute(
        text("""
            INSERT INTO archive_enrichment_maintenance(operation, reason)
            VALUES ('topic_alias_restore', :reason) RETURNING id
        """),
        values,
    ).scalar_one()
    db.execute(
        text("""
            INSERT INTO archive_enrichment_maintenance_rows(batch_id, table_name, row_id, row_data)
            VALUES (:restore_id, 'archive_enrichment_maintenance', :source_id, jsonb_build_object('restored', :restored))
        """),
        {"restore_id": restore_id, "source_id": batch_id, "restored": restored},
    )
    return {"mode": "restored", "batch_id": batch_id, "restore_id": restore_id, "assignments": restored}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True)
    plan = subcommands.add_parser("plan", help="Estimate paid historical enrichment from the configured run history.")
    plan.add_argument("--include-caption-only", action="store_true")
    recognize = subcommands.add_parser("recognize", help="Preview or run local canonical alias matching.")
    recognize.add_argument("--apply", action="store_true")
    for command in (plan, recognize):
        command.add_argument("--limit", type=int, default=20, choices=range(1, 101), metavar="1..100")
        command.add_argument("--video-id", type=UUID)
    quarantine = subcommands.add_parser("quarantine-alias")
    quarantine.add_argument("--label-slug", required=True)
    quarantine.add_argument("--alias", required=True)
    quarantine.add_argument("--apply", action="store_true")
    quarantine.add_argument("--reason")
    restore = subcommands.add_parser("restore-alias")
    restore.add_argument("--batch-id", required=True, type=UUID)
    restore.add_argument("--reason", required=True)
    args = parser.parse_args()

    requested = str(args.video_id) if getattr(args, "video_id", None) else None
    if args.command == "plan":
        with session_scope() as db:
            result = plan_enrichment(
                db, limit=args.limit, allow_caption_only=args.include_caption_only, video_id=requested
            )
    elif args.command == "recognize":
        with session_scope() as db:
            selected = pending_canonical_label_videos(db, limit=args.limit, video_id=requested)
        result = {"mode": "applied" if args.apply else "dry_run", "videos": selected}
        if args.apply:
            result["runs"] = []
            for video_id in selected:
                with session_scope() as db:
                    result["runs"].append(recognize_canonical_labels(db, video_id, repeat=requested is not None))
                invalidate_enrichment_views(video_id)
    elif args.command == "quarantine-alias":
        if args.apply and not (args.reason or "").strip():
            parser.error("--apply requires a nonempty --reason")
        with session_scope() as db:
            result = quarantine_alias(
                db, label_slug=args.label_slug, alias=args.alias, reason=args.reason if args.apply else None
            )
        if args.apply:
            invalidate_enrichment_views()
    else:
        if not args.reason.strip():
            parser.error("--reason must be nonempty")
        with session_scope() as db:
            result = restore_alias(db, batch_id=str(args.batch_id), reason=args.reason)
        invalidate_enrichment_views()
    print(json.dumps(result, default=str, sort_keys=True))


if __name__ == "__main__":
    main()
