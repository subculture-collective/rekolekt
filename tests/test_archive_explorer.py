from uuid import uuid4

import pytest
from sqlalchemy import text

from app.exceptions import NotFoundError
from app.routes.archive_explorer import Health, SubjectPage, intelligence_health, subject_page


def test_canonical_subject_coverage_and_adjacent_connections(db_session):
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
