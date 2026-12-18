from uuid import uuid4

import pytest
from sqlalchemy import text

from app.archive.subject_connections import refresh_subject_connections
from app.exceptions import NotFoundError
from app.routes.archive_explorer import Health, SubjectPage, intelligence_health, subject_page


def test_canonical_subject_coverage_and_adjacent_connections(db_session, client):
    db = db_session
    ids = {name: uuid4() for name in ("root", "old", "near", "later", "other", "job", "first", "second")}

    def run(sql):
        db.execute(text(sql), ids)

    run("INSERT INTO jobs (id,kind,input_url) VALUES (:job,'single','https://youtube.com/test')")
    run("""INSERT INTO videos(id,job_id,idx,youtube_id,title,broadcast_date,duration_seconds) VALUES
         (:first,:job,1,'testone1234','First','2024-03-05',3600),
         (:second,:job,2,'testtwo1234','Second','2024-03-06',3600)""")
    run("""INSERT INTO segments(video_id,start_ms,end_ms,text) VALUES
        (:second,0,5000,'Guest')""")
    run("""INSERT INTO youtube_transcripts(video_id,language) VALUES (:first,'en')""")
    run("""INSERT INTO archive_labels(id,slug,label,kind,status,source,canonical_id) VALUES
        (:root,'example-guest','Example Guest','person','published','admin',null),
        (:old,'past-name','Past Name','person','merged','admin',:root),
        (:later,'later','Later','topic','published','admin',null),
        (:near,'near','Nearby','topic','published','admin',null),
        (:other,'hidden','Hidden','person','hidden','admin',null)""")
    run("""INSERT INTO archive_label_aliases(label_id,alias,normalized_alias,status)
        VALUES (:old,'G. Example','g example','active')""")
    run("""INSERT INTO archive_label_assignments(
        label_id,video_id,unit_type,start_ms,end_ms,assignment_key,source,evidence,status,publish_tier)
        SELECT label,video,'segment',ms,ms+500,key,'admin',jsonb_build_array(jsonb_build_object('person_role',role)),
               'admin_approved',tier FROM (VALUES
        (:old,:first,1000,'guest1','guest','gold'),(:root,:first,2000,'guest2','mentioned','gold'),
        (:root,:second,1000,'review-only','guest','bronze'),(:near,:first,599999,'nearby','subject','gold'),
        (:later,:first,600000,'later','subject','gold'),
        (:other,:first,1500,'hidden','subject','gold')) q(label,video,ms,key,role,tier)""")

    def read(key, role=None, month=None):
        return SubjectPage.model_validate(subject_page(key, role, month, 8, 0, db))

    # A transcript row alone is insufficient. Multiple captions still count once.
    assert read("example-guest").total == 0
    run("""INSERT INTO youtube_segments(youtube_transcript_id,start_ms,end_ms,text)
        SELECT t.id,ms,ms+500,'Guest' FROM youtube_transcripts t CROSS JOIN (VALUES (0),(1000)) s(ms)
        WHERE t.video_id=:first""")
    # The main response works even before the first successful snapshot.
    assert read("example-guest").related == []
    assert refresh_subject_connections(db, only_if_due=True) == 2
    assert db.scalar(text("SHOW statement_timeout")) == "2min"
    assert refresh_subject_connections(db, only_if_due=True) is None
    for key in ("past-name", "G. Example", "Example Guest"):
        result = read(key)
        assert result.slug == "example-guest"
        assert result.roles == {"appearance": 1, "mention": 1}
        assert result.total == 1
        assert result.items[0].start_ms == 1000
        assert [r.slug for r in result.related] == ["near"]
        month = next(m for m in result.months if m.month == "2024-03")
        assert month.matched == 1 and month.recordings >= 2
    assert read("example-guest", "mention", "2024-03").items[0].start_ms == 2000
    assert not read("example-guest", "appearance", "2024-04").items
    assert not read("example-guest", "appearance").related
    assert not subject_page("example-guest", None, None, 8, 8, db)["related"]
    url = "/archive/entities/past-name"
    assert client.get(url + "?include_related=false").json()["related"] == []
    assert client.get(url + "/related").json() == [
        {"slug": "near", "label": "Nearby", "kind": "topic", "recordings": 1}
    ]
    assert client.get("/archive/entities/hidden/related").status_code == 404
    run("UPDATE archive_labels SET status='hidden' WHERE id=:near")
    assert read("past-name").related == []
    run("UPDATE archive_labels SET status='published' WHERE id=:near")
    run("""INSERT INTO archive_label_feedback(label_id,action,created_at)
           VALUES (:old,'editorial_moderate',now())""")
    assert read("past-name").related == []
    assert refresh_subject_connections(db, only_if_due=True) is None
    run("UPDATE archive_subject_connections SET refreshed_at=now()-interval '25 hours'")
    assert refresh_subject_connections(db, only_if_due=True) == 2
    assert len(read("past-name").related) == 1
    with pytest.raises(NotFoundError):
        read("hidden")


def test_health_uses_queue_guardrails_and_requires_admin(db_session, client):
    assert client.get("/admin/archive/intelligence").status_code in (401, 403)
    report = Health.model_validate(intelligence_health(db_session, object()))
    assert report.daily_limit > 0
    assert report.usage["attempts_24h"] >= 0
    assert report.recordings >= report.chaptered


def test_caption_probe_stops_after_first_segment(db_session):
    # A plain join can scan the full caption archive for every recording.
    from app.routes.archive_explorer import _PAGE

    plan = db_session.execute(
        text("EXPLAIN (FORMAT JSON) " + _PAGE),
        dict(id=uuid4(), kind="person", month="all", role="all", include_related=True, limit=8, offset=0),
    ).scalar_one()[0]["Plan"]

    def under_limit(node, limited=False):
        if node.get("Relation Name") == "youtube_segments":
            return limited
        return any(under_limit(child, limited or node["Node Type"] == "Limit") for child in node.get("Plans", []))

    assert under_limit(plan)


def test_connection_ranking_page_limit_and_snapshot_rollback(db_session):
    from app.routes.archive_explorer import _PAGE, subject_connections

    db = db_session
    db.execute(
        text("""
        WITH job AS (
            INSERT INTO jobs(kind,input_url) VALUES ('single','https://example.test') RETURNING id
        )
        INSERT INTO videos(job_id,idx,youtube_id,broadcast_date,duration_seconds)
        SELECT job.id,i,'rankingtest'||i,date '2024-01-01'+i,3600 FROM job,generate_series(1,10) i
    """)
    )
    db.execute(
        text("""
        INSERT INTO segments(video_id,start_ms,end_ms,text)
        SELECT id,0,5000,'Test' FROM videos WHERE youtube_id LIKE 'rankingtest%'
    """)
    )
    db.execute(
        text("""
        INSERT INTO archive_labels(slug,label,kind,status,source)
        SELECT 'ranking-'||i,'Ranking '||i,'topic','published','admin' FROM generate_series(0,8) i
    """)
    )
    db.execute(
        text("""
        INSERT INTO archive_label_assignments
            (label_id,video_id,unit_type,start_ms,end_ms,assignment_key,source,evidence,status,publish_tier)
        SELECT l.id,v.id,'segment',ms,ms+500,l.slug||v.youtube_id||ms,'admin','[]','admin_approved','gold'
        FROM videos v CROSS JOIN archive_labels l CROSS JOIN (VALUES(0),(600000)) t(ms)
        WHERE l.slug LIKE 'ranking-%' AND v.youtube_id LIKE 'rankingtest%'
          AND (v.idx<=2 OR l.slug IN ('ranking-0','ranking-8'))
    """)
    )
    refresh_subject_connections(db)

    def ranked():
        return [(row["slug"], row["recordings"]) for row in subject_connections("ranking-0", db)]

    expected = [("ranking-8", 10)] + [(f"ranking-{i}", 2) for i in range(1, 6)]
    assert ranked() == expected
    page = subject_page("ranking-0", None, None, 3, 3, db)
    assert page["total"] == 10
    assert len(page["items"]) == 3
    assert page["items"][0]["broadcast_date"] == "2024-01-08"
    assert page["related"] == []
    # Inspect actual executions rather than inferring pagination from SQL text.
    plan = db.execute(
        text("EXPLAIN (ANALYZE, FORMAT JSON) " + _PAGE),
        dict(id=page["id"], kind="topic", month="all", role="all", limit=3, offset=3),
    ).scalar_one()[0]["Plan"]

    def nodes(node):
        yield node
        for child in node.get("Plans", []):
            yield from nodes(child)

    assert max(n["Actual Loops"] for n in nodes(plan) if n.get("Relation Name") == "archive_video_chapters") == 3
    with pytest.raises(RuntimeError, match="abort refresh"), db.begin_nested():
        db.execute(text("UPDATE archive_labels SET status='hidden' WHERE slug='ranking-8'"))
        refresh_subject_connections(db)
        assert ("ranking-8", 10) not in ranked()
        raise RuntimeError("abort refresh")
    assert ranked() == expected
