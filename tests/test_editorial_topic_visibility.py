"""Exercise editorial topic publication against real PostgreSQL queries."""

import json
import uuid

import pytest
from sqlalchemy import text

from app.archive.discovery import discover_archive
from app.archive.intelligence_repository import merge_label_topic_cards, published_label_cards_for_period
from app.archive.product_intelligence import related_episodes
from app.archive.public_labels import PUBLIC_LEGACY_MENTION
from app.feed_cursor import CursorError
from app.schemas import VideoInfo


@pytest.fixture
def topic_db(db_session, monkeypatch):
    tables = {
        "archive_labels": "id uuid, slug text, label text, kind text, status text, source text, canonical_id uuid",
        "archive_label_aliases": "label_id uuid, alias text, normalized_alias text, status text, is_ambiguous bool",
        "archive_video_chapters": "id uuid, video_id uuid, status text",
        "archive_label_feedback": "label_id uuid, action text, user_id uuid, new_value jsonb",
        "archive_label_assignments": """id uuid, label_id uuid, video_id uuid, start_ms int, end_ms int,
            status text, publish_tier text, confidence_score numeric, evidence_count int, evidence jsonb, source text, unit_type text, chapter_id uuid""",
        "videos": """id uuid, youtube_id text, title text, duration_seconds int, content_start_ms int, state text,
            caption_ingest_state text, diarization_state text, uploaded_at timestamptz, broadcast_date date,
            broadcast_date_source text, broadcast_kind text, created_at timestamptz, updated_at timestamptz,
            channel_name text, language text, category text""",
        "segments": "video_id uuid",
        "youtube_transcripts": "video_id uuid",
    }
    for name, columns in tables.items():
        db_session.execute(text(f"CREATE TEMP TABLE {name} ({columns}) ON COMMIT DROP"))
    monkeypatch.setattr("app.archive.intelligence_repository._safe_video_metadata_map", lambda *_args: {})
    return db_session


def _seed_topic(db, source, feedback):
    label_id, video_id = uuid.uuid4(), uuid.uuid4()
    db.execute(
        text(
            "INSERT INTO archive_labels VALUES (:id,'academic-freedom','Academic Freedom','topic','published',:source)"
        ),
        {"id": label_id, "source": source},
    )
    db.execute(
        text("""INSERT INTO videos(id,youtube_id,title,duration_seconds,state,broadcast_date,broadcast_kind)
            VALUES (:id,'fixture-video','Academic freedom discussion',600,'completed','2026-11-08','vod')"""),
        {"id": video_id},
    )
    db.execute(
        text("""INSERT INTO archive_label_assignments VALUES
            (:id,:label,:video,1000,4000,'auto_published','gold',0.98,1,
             '[{"snippet":"We are discussing academic freedom."}]'::jsonb,'alias','window',NULL)"""),
        {"id": uuid.uuid4(), "label": label_id, "video": video_id},
    )
    if feedback:
        db.execute(
            text("INSERT INTO archive_label_feedback VALUES (:label,:action,:actor,CAST(:value AS jsonb))"),
            {
                "label": label_id,
                "action": feedback["action"],
                "actor": uuid.uuid4() if feedback.get("actor") else None,
                "value": json.dumps({"status": "published", "review_origin": feedback.get("origin")}),
            },
        )

    return label_id


@pytest.mark.parametrize(
    ("source", "feedback", "visible"),
    [
        ("admin", None, True),
        ("seed", None, True),
        ("hybrid", None, True),
        ("automatic", {"action": "approve", "actor": True}, True),
        ("automatic", {"action": "publish", "actor": True}, True),
        ("automatic", {"action": "approve", "origin": "editorial"}, True),
        ("automatic", {"action": "publish", "origin": "editorial"}, True),
        ("automatic", None, False),
        ("automatic", {"action": "approve"}, False),
        ("automatic", {"action": "approve", "origin": "automatic"}, False),
        ("automatic", {"action": "merge_alias", "origin": "editorial"}, False),
        ("automatic", {"action": "reject", "actor": True}, False),
    ],
)
def test_public_topics_require_curated_source_or_editorial_approval(topic_db, source, feedback, visible):
    label_id = _seed_topic(topic_db, source, feedback)

    cards = published_label_cards_for_period(topic_db)
    public_cards = merge_label_topic_cards([], cards, 12)

    assert [c.slug for c in public_cards] == (["academic-freedom"] if visible else [])
    if visible:
        assert public_cards[0].evidence[0].snippet == "We are discussing academic freedom."
    assert topic_db.execute(text("SELECT source FROM archive_labels WHERE id=:id"), {"id": label_id}).scalar() == source


@pytest.mark.parametrize("label_status", ["candidate", "hidden", "rejected", "merged"])
def test_editorial_approval_does_not_override_current_label_status(topic_db, label_status):
    _seed_topic(topic_db, "automatic", {"action": "approve", "origin": "editorial"})
    topic_db.execute(text("UPDATE archive_labels SET status=:status"), {"status": label_status})
    assert published_label_cards_for_period(topic_db) == []


@pytest.mark.parametrize(
    ("assignment_status", "tier"),
    [("candidate", "gold"), ("rejected", "gold"), ("shadow", "shadow"), ("admin_approved", "bronze")],
)
def test_editorial_approval_does_not_publish_unqualified_assignments(topic_db, assignment_status, tier):
    _seed_topic(topic_db, "automatic", {"action": "approve", "origin": "editorial"})
    topic_db.execute(
        text("UPDATE archive_label_assignments SET status=:status,publish_tier=:tier"),
        {"status": assignment_status, "tier": tier},
    )
    assert published_label_cards_for_period(topic_db) == []


def test_canonical_counts_exclude_stale_ambiguous_windows_and_keep_valid_merged_evidence(topic_db):
    canonical_id = _seed_topic(topic_db, "admin", None)
    merged_id = uuid.uuid4()
    topic_db.execute(
        text("""INSERT INTO archive_labels VALUES
            (:merged,'legacy-name','Legacy Name','topic','merged','automatic',:canonical)"""),
        {"merged": merged_id, "canonical": canonical_id},
    )
    topic_db.execute(
        text("""INSERT INTO archive_label_aliases VALUES
            (:merged,'Campus Rights','campus rights','active',false),
            (:merged,'will','will','hidden',true)"""),
        {"merged": merged_id},
    )
    topic_db.execute(
        text("""INSERT INTO videos(id,youtube_id,title,duration_seconds,state,broadcast_date,broadcast_kind)
            SELECT md5('video-' || i)::uuid, 'fixture-' || i, 'Recording ' || i,
                   300, 'completed', '2026-11-08', 'vod' FROM generate_series(1, 6) i""")
    )
    topic_db.execute(
        text("""INSERT INTO archive_label_assignments
            SELECT gen_random_uuid(), :merged, id,
                   CASE WHEN youtube_id = 'fixture-5' THEN NULL ELSE 1000 END,
                   CASE WHEN youtube_id = 'fixture-5' THEN NULL
                        WHEN youtube_id = 'fixture-6' THEN 900000 ELSE 4000 END,
                   'auto_published', 'gold', 0.99, 1,
                   CASE WHEN youtube_id = 'fixture-4'
                        THEN '[{"snippet":"We will discuss it.","matched_alias":"Will"}]'::jsonb
                        ELSE '[{"snippet":"Evidence of the campus rights discussion."}]'::jsonb END,
                   'alias', CASE WHEN youtube_id = 'fixture-5' THEN 'vod' ELSE 'window' END, NULL
            FROM videos WHERE youtube_id LIKE 'fixture-%' AND youtube_id <> 'fixture-video'"""),
        {"merged": merged_id},
    )

    page = discover_archive(topic_db, kind="topics", limit=10, cursor=None, query=" Campus RIGHTS ")
    assert page.page_info.total_count == 1
    card = page.items[0].topic
    assert card.slug == "academic-freedom"
    assert card.total_videos == 5
    assert card.total_moments == 4
    assert len(card.evidence) == 2
    assert all(moment.snippet == "Evidence of the campus rights discussion." for moment in card.evidence)
    assert "will" not in card.aliases


def test_discovery_search_paginates_past_old_cutoff_and_scopes_cursor(topic_db):
    canonical_id = _seed_topic(topic_db, "admin", None)
    topic_db.execute(text("""INSERT INTO archive_labels
            SELECT md5('topic-' || i)::uuid, 'subject-' || lpad(i::text, 3, '0'),
                   'Specific subject ' || i, 'topic', 'published', 'admin', NULL
            FROM generate_series(1, 130) i"""))
    topic_db.execute(
        text("""INSERT INTO archive_label_assignments
            SELECT gen_random_uuid(), l.id, a.video_id, a.start_ms, a.end_ms, a.status, a.publish_tier,
                   a.confidence_score, a.evidence_count, a.evidence, a.source, a.unit_type, a.chapter_id
            FROM archive_labels l CROSS JOIN archive_label_assignments a
            WHERE l.slug LIKE 'subject-%' AND a.label_id = :canonical"""),
        {"canonical": canonical_id},
    )

    slugs = []
    cursor = None
    while True:
        page = discover_archive(topic_db, kind="topics", limit=50, cursor=cursor, query="Specific subject")
        assert page.page_info.total_count == 130
        slugs.extend(item.topic.slug for item in page.items)
        cursor = page.page_info.next_cursor
        if cursor is None:
            break
        with pytest.raises(CursorError):
            discover_archive(topic_db, kind="topics", limit=50, cursor=cursor, query="Different subject")

    assert slugs == [f"subject-{i:03}" for i in range(1, 131)]


@pytest.mark.parametrize(
    ("label", "snippet", "visible"),
    [
        ("Will Neff", "We will be talking about this.", False),
        ("Will Neff", "This is Will Neff speaking.", True),
        ("Gaza", "Israel was discussed.", False),
        ("C++", "She writes C++ here.", True),
        ("C++", "She writes C here.", False),
    ],
)
def test_public_legacy_citations_require_canonical_phrase(db_session, label, snippet, visible):
    matched = db_session.execute(
        text(f"""SELECT ({PUBLIC_LEGACY_MENTION})
            FROM (SELECT :snippet AS snippet, 0 AS start_ms, 20 AS end_ms) m
            CROSS JOIN (SELECT :label AS label) t"""),
        {"label": label, "snippet": snippet},
    ).scalar_one()
    assert matched is visible


def test_related_episodes_rank_shared_canonical_subject_above_generic_physical_tag(topic_db, monkeypatch):
    label_id = _seed_topic(topic_db, "admin", None)
    source_id = topic_db.execute(text("SELECT id FROM videos WHERE youtube_id = 'fixture-video'")).scalar_one()
    topic_db.execute(text("""CREATE TEMP TABLE archive_video_tags
        (id uuid, slug text, label text, kind text, status text) ON COMMIT DROP"""))
    topic_db.execute(text("""CREATE TEMP TABLE archive_video_taggings
        (video_id uuid, tag_id uuid) ON COMMIT DROP"""))
    topic_db.execute(text("""CREATE TEMP TABLE archive_people
        (id uuid, slug text, display_name text, status text) ON COMMIT DROP"""))
    topic_db.execute(text("""CREATE TEMP TABLE archive_video_people
        (video_id uuid, person_id uuid, role text) ON COMMIT DROP"""))
    subject_match, generic_match, tag_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    topic_db.execute(
        text("""INSERT INTO videos(id, youtube_id, broadcast_kind, broadcast_date)
            VALUES (:specific, 'subject', 'vod', '2026-10-01'), (:generic, 'generic', 'vod', '2026-11-30')"""),
        {"specific": subject_match, "generic": generic_match},
    )
    topic_db.execute(
        text("""INSERT INTO archive_label_assignments
            SELECT gen_random_uuid(), label_id, :specific, start_ms, end_ms, status, publish_tier,
                   confidence_score, evidence_count, evidence, source, unit_type, chapter_id
            FROM archive_label_assignments WHERE label_id = :label AND video_id = :source"""),
        {"label": label_id, "source": source_id, "specific": subject_match},
    )
    topic_db.execute(
        text("INSERT INTO archive_video_tags VALUES (:tag,'politics','Politics','category','published')"),
        {"tag": tag_id},
    )
    topic_db.execute(
        text("INSERT INTO archive_video_taggings VALUES (:source,:tag), (:generic,:tag)"),
        {"source": source_id, "generic": generic_match, "tag": tag_id},
    )
    monkeypatch.setattr(
        "app.archive.product_intelligence.crud.get_videos_by_ids",
        lambda _db, ids: [VideoInfo(id=value, youtube_id=value[:11]) for value in ids],
    )

    items = related_episodes(topic_db, video_id=source_id).items
    assert [item.video.id for item in items] == [subject_match, generic_match]
    assert items[0].reasons == ["Shared subject: Academic Freedom"]
    assert items[1].reasons == ["Shared tag: Politics"]


@pytest.mark.parametrize(
    ("chapter_status", "same_video", "visible"),
    [("published", True, True), ("hidden", True, False), ("published", False, False)],
)
def test_chapter_assignment_requires_current_published_chapter(topic_db, chapter_status, same_video, visible):
    label_id = _seed_topic(topic_db, "admin", None)
    chapter_id = uuid.uuid4()
    source_id = topic_db.execute(text("SELECT video_id FROM archive_label_assignments")).scalar_one()
    topic_db.execute(
        text("INSERT INTO archive_video_chapters VALUES (:chapter, :video, :status)"),
        {"chapter": chapter_id, "video": source_id if same_video else uuid.uuid4(), "status": chapter_status},
    )
    topic_db.execute(
        text("UPDATE archive_label_assignments SET unit_type = 'chapter', chapter_id = :id WHERE label_id = :label"),
        {"id": chapter_id, "label": label_id},
    )

    assert bool(published_label_cards_for_period(topic_db)) is visible
