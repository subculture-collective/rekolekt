from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

from sqlalchemy import text

from app.archive.free_health import configured_routes, load_free_inference_health


def _config(**overrides):
    values = {
        "ARCHIVE_FREE_ROUTES": "glm-5.3,qwen3.8-27b,gpt-oss-120b",
        "ARCHIVE_ENRICHMENT_ENABLED": True,
        "ARCHIVE_ENRICHMENT_PROVIDER": "free",
        "ARCHIVE_FREE_OPENROUTER_REQUESTS": 1000,
        "ARCHIVE_FREE_CLOUDFLARE_NEURONS": 10000,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _video(db):
    job_id, video_id = uuid4(), uuid4()
    db.execute(
        text("INSERT INTO jobs(id,kind,input_url) VALUES (:id,'single','https://youtube.com/test')"), {"id": job_id}
    )
    db.execute(
        text("""INSERT INTO videos(id,job_id,idx,youtube_id,title,duration_seconds)
               VALUES (:id,:job,1,:youtube_id,'Free health',3600)"""),
        {"id": video_id, "job": job_id, "youtube_id": f"free{str(video_id).replace('-', '')[:12]}"},
    )
    return video_id


def _request(
    db,
    *,
    route,
    video_id=None,
    benchmark=False,
    units=1,
    status="completed",
    elapsed=None,
    reason=None,
    available_at=None,
):
    db.execute(
        text(
            """INSERT INTO archive_free_requests(provider,route,video_id,benchmark,units,status,elapsed_seconds,reason,available_at)
               VALUES (:provider,:route,:video_id,:benchmark,:units,:status,:elapsed,:reason,:available_at)"""
        ),
        {
            "provider": "openrouter" if route == "glm-5.3" else "cloudflare",
            "route": route,
            "video_id": video_id,
            "benchmark": benchmark,
            "units": units,
            "status": status,
            "elapsed": elapsed,
            "reason": reason,
            "available_at": available_at,
        },
    )


def test_free_health_is_absent_without_configured_routes(db_session):
    assert configured_routes(_config(ARCHIVE_FREE_ROUTES="")) == []
    assert load_free_inference_health(db_session, _config(ARCHIVE_FREE_ROUTES="")) is None


def test_free_health_uses_shared_provider_quota_and_excludes_benchmarks_from_outcomes(db_session):
    first, second = _video(db_session), _video(db_session)
    future = datetime.now(timezone.utc) + timedelta(hours=2)
    _request(db_session, route="glm-5.3", video_id=first, units=3, elapsed=12)
    _request(db_session, route="glm-5.3", video_id=first, benchmark=True, units=4, elapsed=1)
    _request(
        db_session,
        route="qwen3.8-27b",
        video_id=second,
        units=6_000,
        status="failed",
        reason="free_provider_capacity",
        available_at=future,
    )
    _request(db_session, route="gpt-oss-120b", video_id=first, units=1_000, elapsed=8)
    db_session.execute(
        text(
            """INSERT INTO archive_extraction_runs(scope,extraction_tier,video_id,model_name,prompt_version,status,metrics,finished_at)
               VALUES ('video','balanced',:video,'deepseek/deepseek-v4-pro','v1','completed',CAST(:metrics AS jsonb),now())"""
        ),
        {"video": first, "metrics": '{"cost_usd": 0.1}'},
    )
    db_session.execute(
        text(
            """INSERT INTO archive_extraction_runs(scope,extraction_tier,video_id,model_name,prompt_version,status,metrics,finished_at)
               VALUES ('video','balanced',:video,'free-v1','v1','completed','{}'::jsonb,now())"""
        ),
        {"video": first},
    )

    report = load_free_inference_health(db_session, _config(ARCHIVE_FREE_ROUTES="glm-5.3,qwen3.8-27b"))

    assert report["enabled"] is True
    assert report["active_route"] == "glm-5.3"
    glm, qwen = report["providers"]
    assert glm["provider"] == "openrouter" and glm["used"] == 7
    assert glm["completed"] == 1 and glm["failed"] == 0 and glm["avg_seconds"] == 12
    assert qwen["provider"] == "cloudflare" and qwen["used"] == 7_000
    assert qwen["status"] == "cooldown" and qwen["available_at"] == future
    assert qwen["completed"] == 0 and qwen["failed"] == 1
    assert report["estimated_savings_usd"] == 0.1
    assert report["failures"] == [{"video_id": str(second), "route": "qwen3.8-27b", "reason": "free_provider_capacity"}]


def test_free_health_reports_disabled_routes_without_changing_quota(db_session):
    video_id = _video(db_session)
    _request(db_session, route="glm-5.3", video_id=video_id, units=10)

    report = load_free_inference_health(db_session, _config(ARCHIVE_ENRICHMENT_ENABLED=False))

    assert report["enabled"] is False
    assert report["providers"][0]["status"] == "disabled"
    assert report["providers"][0]["used"] == 10
