from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import text

from app.archive.enrichment_queue import discover_jobs, next_job
from app.archive.labeling.pipeline import pending_canonical_label_videos, recognize_canonical_labels
from app.archive.labeling.repository import resolve_existing_label
from scripts.maintain_archive_topics import plan_enrichment, quarantine_alias, restore_alias


@pytest.fixture
def video_with_captions(db_session):
    db = db_session
    job, video = str(uuid4()), str(uuid4())
    db.execute(
        text("INSERT INTO jobs(id,kind,input_url,state) VALUES (:job,'single','https://example.test','pending')"),
        {"job": job},
    )
    db.execute(
        text("""
            INSERT INTO videos(id,job_id,youtube_id,idx,title,duration_seconds,state,caption_ingest_state)
            VALUES (:video,:job,:youtube,0,'Will Neff joins the stream',600,'pending','completed')
        """),
        {"video": video, "job": job, "youtube": uuid4().hex[:11]},
    )
    transcript = db.execute(
        text("""
            INSERT INTO youtube_transcripts(video_id,language,kind,source_url,full_text)
            VALUES (:video,'en','auto','https://example.test','Will Neff joins the stream')
            RETURNING id
        """),
        {"video": video},
    ).scalar_one()
    db.execute(
        text("""
            INSERT INTO youtube_segments(youtube_transcript_id,start_ms,end_ms,text)
            VALUES (:transcript,0,60000,'Will Neff said he would join.'),(:transcript,500000,550000,'They will leave.')
        """),
        {"transcript": transcript},
    )
    return db, video


def test_caption_only_plan_and_queue_require_opt_in(video_with_captions):
    db, video = video_with_captions
    assert plan_enrichment(db, limit=5, allow_caption_only=False, video_id=video)["ready"] == []
    plan = plan_enrichment(db, limit=5, allow_caption_only=True, video_id=video)
    assert [str(item["id"]) for item in plan["ready"]] == [video]
    assert plan["budget_at_cap_for_remaining_attempts_usd"] == 3 * plan["budget_at_per_video_cap_usd"]

    model = f"caption-only-{uuid4().hex}"
    assert discover_jobs(db, model) == 0
    assert discover_jobs(db, model, allow_caption_only=True) == 1
    assert next_job(db, model)["status"] == "idle"
    assert next_job(db, model, allow_caption_only=True)["video_id"] == video


def test_deterministic_recognition_uses_full_name_on_captions_without_queue(video_with_captions):
    db, video = video_with_captions
    label = db.execute(
        text("""
            INSERT INTO archive_labels(slug,label,kind,source,status)
            VALUES (:slug,'Will Neff','person','seed','published') RETURNING id
        """),
        {"slug": f"will-neff-{uuid4().hex}"},
    ).scalar_one()
    db.execute(
        text("""
            INSERT INTO archive_label_aliases(label_id,alias,normalized_alias)
            VALUES (:label,'Will','will'),(:label,'Will Neff','will neff')
        """),
        {"label": label},
    )
    assert resolve_existing_label(db, "will") is None
    assert resolve_existing_label(db, "will neff")["id"] == str(label)
    assert video in pending_canonical_label_videos(db, limit=10)
    assert recognize_canonical_labels(db, video)["candidates"] == 2
    assert recognize_canonical_labels(db, video)["status"] == "already_completed"
    assert (
        db.execute(
            text("SELECT DISTINCT label_id FROM archive_label_assignments WHERE video_id=:v"), {"v": video}
        ).scalar_one()
        == label
    )
    rows = db.execute(
        text("""
            SELECT status, unit_type, evidence->0->>'matched_alias' AS matched
            FROM archive_label_assignments WHERE video_id=:video ORDER BY unit_type
        """),
        {"video": video},
    ).all()
    assert rows == [("auto_published", "vod", "will neff"), ("candidate", "window", "will neff")]


def test_alias_quarantine_and_restore_preserve_other_evidence(video_with_captions):
    db, video = video_with_captions
    slug = f"will-neff-{uuid4().hex}"
    label = db.execute(
        text("""
            INSERT INTO archive_labels(slug,label,kind,source,status)
            VALUES (:slug,'Will Neff','person','seed','published') RETURNING id
        """),
        {"slug": slug},
    ).scalar_one()
    db.execute(
        text("""
            INSERT INTO archive_label_aliases(label_id,alias,normalized_alias,is_ambiguous)
            VALUES (:label,'Will','will',true)
        """),
        {"label": label},
    )
    suspect, valid, reviewed = (
        db.execute(
            text("""
            INSERT INTO archive_label_assignments(video_id,label_id,source,status,publish_tier,unit_type,
                                                   assignment_key,start_ms,end_ms,evidence)
            SELECT :video,:label,'alias','auto_published','silver','window',gen_random_uuid()::text,0,60000,
                   jsonb_build_array(jsonb_build_object('extractor','alias','matched_alias',m.alias))
            FROM (VALUES ('will'),('will neff'),('will')) m(alias) RETURNING id
        """),
            {"video": video, "label": label},
        )
        .scalars()
        .all()
    )
    db.execute(
        text("INSERT INTO archive_label_feedback(label_id,assignment_id,action) VALUES (:label,:id,'approve')"),
        {"label": label, "id": reviewed},
    )
    values = {"label_slug": slug, "alias": "Will"}
    assert quarantine_alias(db, **values, reason=None)["assignments"] == 1
    applied = quarantine_alias(db, **values, reason="Ambiguous name audit")
    assert applied["assignments"] == 1
    rows = db.execute(
        text("SELECT id,status FROM archive_label_assignments WHERE video_id=:video"), {"video": video}
    ).all()
    assert dict(rows) == {suspect: "shadow", valid: "auto_published", reviewed: "auto_published"}
    assert restore_alias(db, batch_id=str(applied["batch_id"]), reason="Test rollback")["assignments"] == 1
    assert (
        db.execute(text("SELECT status FROM archive_label_assignments WHERE id=:id"), {"id": suspect}).scalar_one()
        == "auto_published"
    )
    assert (
        db.execute(
            text("SELECT status FROM archive_label_aliases WHERE label_id=:label"), {"label": label}
        ).scalar_one()
        == "active"
    )
