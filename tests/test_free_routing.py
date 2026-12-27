"""Real PostgreSQL accounting and routing with no external inference."""

import hashlib
import json
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from app.archive import free_routing as routing
from app.archive.enrichment_health import load_queue_guardrail_snapshot
from app.archive.enrichment_queue import discover_jobs, finish_job, next_job, queue_status
from app.archive.enrichment_runner import EpisodeInput
from app.archive.enrichment_service import _generate_configured_episode, enrich_video_candidates
from app.archive.free_providers import ROUTES, FreeUnavailable
from app.archive.openrouter_enrichment import PROMPT_VERSION, OpenRouterEpisodeResult
from app.settings import settings
from scripts.run_archive_enrichment_queue import QueueDependencies, run_queue_cycle


@pytest.fixture
def setup(db_session, monkeypatch):
    monkeypatch.setattr(
        routing,
        "session_scope",
        sessionmaker(bind=db_session.get_bind(), join_transaction_mode="create_savepoint").begin,
    )
    config = settings.model_copy(
        update=dict(
            ARCHIVE_ENRICHMENT_PROVIDER="free",
            ARCHIVE_ENRICHMENT_MODEL="free-v1",
            ARCHIVE_ENRICHMENT_ENABLED=True,
            ARCHIVE_ENRICHMENT_AUTO_APPROVE=False,
            ARCHIVE_ENRICHMENT_PUBLISH=False,
            ARCHIVE_FREE_ROUTES="glm-5.3,qwen3.8-27b,gpt-oss-120b",
            ARCHIVE_FREE_OPENROUTER_REQUESTS=1,
            ARCHIVE_FREE_CLOUDFLARE_NEURONS=10000,
            ARCHIVE_FREE_CLOUDFLARE_ACCOUNT_ID="a" * 32,
            ARCHIVE_FREE_CLOUDFLARE_API_TOKEN="test",
            ARCHIVE_FREE_CLOUDFLARE_FREE_PLAN=True,
            OPENROUTER_API_KEY="test",
        )
    )
    job, video = str(uuid4()), str(uuid4())
    db_session.execute(
        text("INSERT INTO jobs(id,kind,input_url,state) VALUES (:id,'single','https://example.test','completed')"),
        dict(id=job),
    )
    db_session.execute(
        text("""INSERT INTO videos(id,job_id,youtube_id,idx,title,duration_seconds,state)
            VALUES (:id,:job,:yt,0,'Union vote',6000,'completed')"""),
        dict(id=video, job=job, yt=uuid4().hex[:11]),
    )
    db_session.execute(
        text("""INSERT INTO transcript_blocks(video_id,block_index,start_ms,end_ms,text,kind)
        SELECT :id,i,i*750000,(i+1)*750000,'A union vote.','paragraph' FROM generate_series(0,7) i"""),
        dict(id=video),
    )
    episode = EpisodeInput(
        video_id=video,
        duration_ms=6000000,
        blocks=[
            dict(block_index=i, start_ms=i * 750000, end_ms=(i + 1) * 750000, text="A union vote.") for i in range(8)
        ],
    )
    return config, episode


def _success(episode, *, route, config, reserve, **kwargs):
    reserve(route, 1 if route == "glm-5.3" else 5000)
    return OpenRouterEpisodeResult(
        video_id=episode.video_id,
        provider="test",
        model=ROUTES[route],
        prompt_version=PROMPT_VERSION,
        prompt_tokens=100,
        completion_tokens=10,
        cost_usd=0,
        elapsed_seconds=1,
        candidate=dict(
            subjects=["Union vote"],
            keywords=["union vote"],
            categories=[],
            chapters=[
                dict(
                    start_ms=0,
                    title="Union vote",
                    summary="Members prepare for a union vote.",
                    evidence_block_indexes=[episode.blocks[0].block_index],
                )
            ],
        ),
    )


def test_restart_reuses_only_matching_validated_windows(setup, db_session, monkeypatch):
    config, episode = setup
    monkeypatch.setattr(routing, "generate_free_window", _success)
    with pytest.raises(RuntimeError) as exc:
        _generate_configured_episode(episode, config)
    assert isinstance(exc.value.__cause__, FreeUnavailable)
    assert exc.value.__cause__.reason == "daily_limit"
    assert db_session.scalar(text("select count(*) from archive_free_requests where result is not null")) == 1
    db_session.execute(text("UPDATE archive_free_requests SET started_at=now()-interval '1 day'"))
    config.ARCHIVE_FREE_OPENROUTER_REQUESTS = 3
    result = _generate_configured_episode(episode, config)
    assert result.model == ROUTES["glm-5.3"] and result.window_count == 4
    assert db_session.scalar(text("select count(*) from archive_free_requests")) == 4
    routing.clear_windows(db_session, episode.video_id)
    assert db_session.scalar(text("select count(result) from archive_free_requests")) == 0


def test_transient_failure_routes_only_before_first_success_and_charges_shared_quota(setup, db_session, monkeypatch):
    config, episode = setup
    calls = []

    def attempt(episode, *, route, config, reserve, **kwargs):
        calls.append(route)
        if route == "glm-5.3":
            reserve(route, 1)
            raise FreeUnavailable("capacity", retry_seconds=60, transient=True)
        return _success(episode, route=route, config=config, reserve=reserve)

    monkeypatch.setattr(routing, "generate_free_window", attempt)
    result = _generate_configured_episode(episode, config)
    assert result.model == ROUTES["qwen3.8-27b"]
    assert calls == ["glm-5.3"] + ["qwen3.8-27b"] * 4
    assert db_session.scalar(text("SELECT sum(units) FROM archive_free_requests WHERE provider='cloudflare'")) == 28
    with pytest.raises(FreeUnavailable, match="cooldown"):
        routing._reserve(config, "glm-5.3", 1, None)
    with pytest.raises(FreeUnavailable, match="daily_limit"):
        routing._reserve(config, "gpt-oss-120b", 9990, None)
    routing._reserve(config, "gpt-oss-120b", 9972, None)
    with pytest.raises(FreeUnavailable, match="daily_limit"):
        routing._reserve(config, "qwen3.8-27b", 1, episode.video_id)


def test_no_paid_route_or_auto_approval(setup):
    config, _ = setup
    routing.validate_free_config(config)
    with pytest.raises(ValueError, match="allowed routes"):
        routing.FreeRouter(config, ["deepseek/deepseek-v4-pro"])
    config.ARCHIVE_ENRICHMENT_AUTO_APPROVE = True
    with pytest.raises(ValueError, match="automatic approval"):
        routing.validate_free_config(config)


def test_quota_wait_survives_job_claim_and_does_not_trip_breaker(setup, db_session, monkeypatch):
    config, episode = setup
    config.ARCHIVE_FREE_ROUTES = "glm-5.3"
    monkeypatch.setattr(routing, "generate_free_window", _success)
    db = db_session
    discover_jobs(db, "free-v1")
    selected = next_job(db, "free-v1")
    assert selected["video_id"] == episode.video_id
    result = run_queue_cycle(
        db,
        model="free-v1",
        prompt_version=PROMPT_VERSION,
        failure_cooldown_seconds=0,
        dependencies=QueueDependencies(
            select_video=lambda *_: episode.video_id,
            enrich_video=lambda db, video_id: enrich_video_candidates(db, video_id, config=config),
        ),
    )
    assert result["status"] == "deferred", result
    finish_job(db, "free-v1", episode.video_id, result)
    assert db.execute(
        text("select status,attempts,available_at>now() from archive_enrichment_jobs where video_id=:id"),
        dict(id=episode.video_id),
    ).one() == ("retry", 0, True)
    assert load_queue_guardrail_snapshot(db, "free-v1", 20, continuous=True).attempts_24h == 0
    assert (
        db.scalar(text("select count(*) from archive_video_chapters where video_id=:id"), dict(id=episode.video_id))
        == 0
    )


def test_queue_completion_is_private_and_clears_window_cache(setup, db_session, monkeypatch):
    config, episode = setup
    config.ARCHIVE_FREE_OPENROUTER_REQUESTS = 20
    monkeypatch.setattr(routing, "generate_free_window", _success)
    metrics = enrich_video_candidates(db_session, episode.video_id, config=config)
    assert metrics["cost_usd"] == 0
    assert metrics["model"] == ROUTES["glm-5.3"]
    assert "publication" not in metrics
    rows = db_session.execute(
        text("""
        SELECT DISTINCT c.status, c.model_name, r.model_name FROM archive_video_chapters c
        JOIN archive_extraction_runs r ON r.id=c.run_id WHERE r.id=:run
    """),
        {"run": metrics["run_id"]},
    ).all()
    assert rows == [("candidate", ROUTES["glm-5.3"], "free-v1")]
    assert db_session.scalar(text("SELECT count(result) FROM archive_free_requests")) == 0


def test_review_models_are_isolated_from_primary_models(setup):
    config, _ = setup
    config.ARCHIVE_FREE_REVIEW_ROUTES = "gpt-oss-120b"
    assert routing.chapter_routes(config) == ["glm-5.3", "qwen3.8-27b"]
    config.ARCHIVE_FREE_ROUTES = config.ARCHIVE_FREE_REVIEW_ROUTES
    with pytest.raises(ValueError, match="chapter model"):
        routing.validate_free_config(config)


def test_breaker_pauses_free_queue_on_reported_charge(setup, db_session, monkeypatch):
    from app.archive.openrouter_enrichment import OpenRouterResponseValidationError

    config, episode = setup

    def charged(*args, **kwargs):
        kwargs["reserve"](kwargs["route"], 1)
        raise OpenRouterResponseValidationError(
            "unexpected cost",
            provider="test",
            prompt_tokens=10,
            completion_tokens=1,
            elapsed_seconds=1,
            cost_usd=0.01,
            failure_details={"usage_reported": True},
        )

    monkeypatch.setattr(routing, "generate_free_window", charged)
    discover_jobs(db_session, "free-v1")
    next_job(db_session, "free-v1")
    result = run_queue_cycle(
        db_session,
        model="free-v1",
        prompt_version=PROMPT_VERSION,
        failure_cooldown_seconds=0,
        dependencies=QueueDependencies(
            select_video=lambda *_: episode.video_id,
            enrich_video=lambda db, video_id: enrich_video_candidates(db, video_id, config=config),
        ),
    )
    assert result["metrics"]["cost_usd"] == 0.01
    finish_job(db_session, "free-v1", episode.video_id, result)
    assert queue_status(db_session, "free-v1")["reason"] == "provider_failure"
    assert db_session.scalar(text("SELECT count(*) FROM archive_free_requests")) == 1


def test_free_windows_are_at_most_thirty_minutes(setup, monkeypatch):
    config, episode = setup
    config.ARCHIVE_FREE_OPENROUTER_REQUESTS = 20
    calls = []

    def record(window, **kwargs):
        calls.append(window.duration_ms)
        return _success(window, **kwargs)

    monkeypatch.setattr(routing, "generate_free_window", record)
    result = _generate_configured_episode(episode, config)
    assert calls == [1_500_000] * 4
    assert result.window_count == 4


def _simulate(monkeypatch, outputs, bodies=None):
    """Run through real reservation and response validation, without a network call."""
    calls = []

    def respond(request, *, timeout):
        body = json.loads(request.data)
        if bodies is not None:
            bodies.append(body)
        window = json.loads(body["messages"][-1]["content"])
        start = window["transcript_blocks"][0]["block_index"]
        calls.append((start, window["duration_ms"]))
        outcome = next(outputs, "valid")
        if outcome == "auth":
            raise FreeUnavailable("free_provider_rejected_request", retry_seconds=86400, transient=False)
        if outcome == "refusal":
            return {
                "choices": [{"message": {"content": "", "refusal": "declined"}, "finish_reason": "content_filter"}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 8000, "cost": 0},
            }
        if outcome == "unknown_usage":
            return {"choices": [{"message": {"content": ""}}]}
        content = json.dumps(
            dict(
                subjects=["Union vote"],
                keywords=["union vote"],
                categories=[],
                chapters=[
                    dict(
                        start_ms=0,
                        title="Discussion of the Union Vote",
                        summary="Members prepare for a union vote.",
                        evidence_block_indexes=[start],
                    )
                ],
            )
        )
        fields = body["response_format"]["json_schema"]["schema"]["required"]
        content = json.dumps({k: v for k, v in json.loads(content).items() if k in fields})
        if outcome == "exhausted":
            content = ""
        if outcome == "malformed":
            content = "{"
        return {
            "choices": [
                {
                    "message": {
                        "content": content,
                        "reasoning_content": "secret scratch",
                        "refusal": "declined" if outcome == "refused_content" else None,
                    },
                    "finish_reason": "length" if outcome == "exhausted" else "stop",
                }
            ],
            "usage": {
                "prompt_tokens": 100,
                "completion_tokens": 8000 if outcome == "exhausted" else 10,
                "cost": 0.01 if outcome == "charge" else 0,
                "completion_tokens_details": {"reasoning_tokens": 7900 if outcome == "exhausted" else 2},
            },
        }

    monkeypatch.setattr("app.archive.free_providers._read_json", respond)
    return calls


def test_only_exhausted_window_is_split_and_accounted_for(setup, db_session, monkeypatch):
    config, episode = setup
    config.ARCHIVE_FREE_ROUTES = "glm-4.7-flash"
    calls = _simulate(monkeypatch, iter(["valid", "valid", "exhausted"]))
    result = _generate_configured_episode(episode, config)
    assert calls == [(0, 1500000)] * 2 + [(2, 1500000)] + [
        c for c in [(2, 750000), (3, 750000), (4, 1500000), (6, 1500000)] for _ in range(2)
    ]
    assert result.window_count == 4
    assert result.split_window_count == 1
    assert result.completion_tokens == 8100
    assert result.cost_usd == 0
    assert db_session.scalar(text("select count(*) from archive_free_requests where reason='output_exhausted'")) == 1


def _cycle(db, config):
    model = "free-v1"
    discover_jobs(db, model)
    selected = next_job(db, model, 30 * 60_000)
    assert selected["status"] == "selected", selected
    video_id = selected["video_id"]
    outcome = run_queue_cycle(
        db,
        model=model,
        prompt_version=PROMPT_VERSION,
        failure_cooldown_seconds=0,
        dependencies=QueueDependencies(
            select_video=lambda *_: video_id,
            enrich_video=lambda db, video_id: enrich_video_candidates(db, video_id, config=config),
        ),
    )
    finish_job(db, model, video_id, outcome)
    return outcome


@pytest.mark.parametrize("invalid", ["exhausted", "malformed"])
def test_invalid_output_parks_one_recording_but_repeated_failures_pause_queue(setup, db_session, monkeypatch, invalid):
    config, episode = setup
    db = db_session
    config.ARCHIVE_FREE_ROUTES = "glm-4.7-flash"
    db.execute(
        text("""
        WITH others AS (INSERT INTO videos(job_id,youtube_id,idx,title,duration_seconds,state)
        SELECT job_id,'otherfake0'||i,i,title,duration_seconds,state FROM videos CROSS JOIN generate_series(1,2) i
        WHERE id=:id RETURNING id)
        INSERT INTO transcript_blocks(video_id,block_index,start_ms,end_ms,text,kind)
        SELECT id,i,i*750000,(i+1)*750000,'A union vote.','paragraph' FROM others CROSS JOIN generate_series(0,7) i
    """),
        {"id": episode.video_id},
    )
    calls = _simulate(monkeypatch, iter([invalid] * 10))
    for n in range(1, 4):
        outcome = _cycle(db, config)
        assert outcome["status"] == "failed"
        assert db.execute(
            text("select status,attempts,reason from archive_enrichment_jobs where video_id=:id"),
            {"id": outcome["video_id"]},
        ).one() == ("parked", 1, "free_output_rejected")
        assert queue_status(db, "free-v1")["reason"] == ("consecutive_failures" if n == 3 else None)
        assert len(calls) == n * 2
    assert db.scalar(text("select count(*) from archive_video_chapters")) == 0


@pytest.mark.parametrize("initial_quota", [1, 2])
def test_quota_during_split_resumes_without_replaying_parent(setup, db_session, monkeypatch, initial_quota):
    config, episode = setup
    db = db_session
    config.ARCHIVE_FREE_ROUTES = "glm-5.3"
    config.ARCHIVE_FREE_OPENROUTER_REQUESTS = initial_quota
    calls = _simulate(monkeypatch, iter(["exhausted"]))
    assert _cycle(db, config)["status"] == "deferred"
    assert calls == [(0, 1500000), (0, 750000)][:initial_quota]
    assert db.scalar(text("select attempts from archive_enrichment_jobs")) == 0
    db.execute(text("update archive_free_requests set started_at=now()-interval '1 day'"))
    db.execute(text("update archive_enrichment_jobs set available_at=now()"))
    # A pending recording must not starve an interrupted split after reset.
    db.execute(
        text("""
        WITH other AS (INSERT INTO videos(job_id,youtube_id,idx,title,duration_seconds,state)
        SELECT job_id,'otherfake01',1,title,duration_seconds,state FROM videos WHERE id=:id RETURNING id)
        INSERT INTO transcript_blocks(video_id,block_index,start_ms,end_ms,text,kind)
        SELECT id,i,i*750000,(i+1)*750000,'A union vote.','paragraph' FROM other CROSS JOIN generate_series(0,7) i
    """),
        {"id": episode.video_id},
    )
    config.ARCHIVE_FREE_OPENROUTER_REQUESTS = 6 - initial_quota
    completed = _cycle(db, config)
    assert completed["video_id"] == episode.video_id and completed["status"] == "completed"
    assert calls[2:] == [(1, 750000), (2, 1500000), (4, 1500000), (6, 1500000)]
    assert db.scalar(text("select count(fingerprint) from archive_free_requests")) == 0
    assert db.scalar(text("select count(*) from archive_free_requests")) == 6
    assert db.scalar(text("select bool_and(status='candidate') from archive_video_chapters"))


@pytest.mark.parametrize("issue", ["auth", "unknown_usage", "refusal"])
def test_free_provider_guard_stops_before_splitting_or_switching_routes(setup, db_session, monkeypatch, issue):
    config, _ = setup
    calls = _simulate(monkeypatch, iter([issue]))
    outcome = _cycle(db_session, config)
    assert outcome["status"] == "failed"
    assert queue_status(db_session, "free-v1")["reason"] == "provider_failure"
    assert len(calls) == 1


def test_charged_run_cannot_be_parked_by_claiming_a_free_output_error(setup, db_session, monkeypatch):
    config, episode = setup
    config.ARCHIVE_FREE_ROUTES = "glm-4.7-flash"
    _simulate(monkeypatch, iter(["malformed", "malformed"]))
    discover_jobs(db_session, "free-v1")
    next_job(db_session, "free-v1")
    with pytest.raises(RuntimeError) as failure:
        enrich_video_candidates(db_session, episode.video_id, config=config)
    metrics = failure.value.archive_enrichment_failure_metrics
    db_session.execute(
        text("UPDATE archive_extraction_runs SET metrics=jsonb_set(metrics,'{cost_usd}','0.01') WHERE id=:id"),
        {"id": metrics["run_id"]},
    )
    finish_job(
        db_session, "free-v1", episode.video_id, {"status": "failed", "reason": "provider_failure", "metrics": metrics}
    )
    assert queue_status(db_session, "free-v1")["reason"] == "provider_failure"


def test_four_hour_cloudflare_draft_with_mid_recording_split(setup, db_session, monkeypatch):
    from scripts.run_free_enrichment_benchmark import _quota_estimate

    config, episode = setup
    db = db_session
    config.ARCHIVE_FREE_ROUTES = "glm-4.7-flash"
    duration = 4 * 60 * 60 * 1000
    db.execute(
        text("UPDATE videos SET duration_seconds=:duration WHERE id=:id"),
        {"id": episode.video_id, "duration": duration // 1000},
    )
    db.execute(text("DELETE FROM transcript_blocks WHERE video_id=:id"), {"id": episode.video_id})
    db.execute(
        text("""
        INSERT INTO transcript_blocks(video_id,block_index,start_ms,end_ms,text,kind)
        SELECT :id,i,i*60000,(i+1)*60000,'A union vote.','paragraph' FROM generate_series(0,239) i
    """),
        {"id": episode.video_id},
    )
    long_episode = EpisodeInput(
        video_id=episode.video_id,
        duration_ms=duration,
        blocks=[
            dict(block_index=i, start_ms=i * 60000, end_ms=(i + 1) * 60000, text="A union vote.") for i in range(240)
        ],
    )
    plan = _quota_estimate("glm-4.7-flash", [long_episode])
    assert plan["requests"] == 16 and plan["max_requests_with_splits"] == 16 * 7
    calls = _simulate(monkeypatch, iter(["valid"] * 6 + ["exhausted"]))
    outcome = _cycle(db, config)
    assert outcome["status"] == "completed"
    assert len(calls) == 19
    assert calls[6:7] + calls[7:12:2] == [(90, 1800000), (90, 900000), (105, 900000), (120, 1800000)]
    metrics = outcome["metrics"]
    assert metrics["cost_usd"] == 0 and metrics["split_window_count"] == 1
    assert (
        db.execute(
            text("""
        SELECT min(start_ms),max(end_ms),bool_and(status='candidate')
        FROM archive_video_chapters WHERE run_id=:run
    """),
            {"run": metrics["run_id"]},
        ).one()
        == (0, duration, True)
    )
    assert db.scalar(text("select sum(units) from archive_free_requests")) <= config.ARCHIVE_FREE_CLOUDFLARE_NEURONS


@pytest.mark.parametrize("rejected", ["exhausted", "malformed"])
def test_rejected_window_splits_twice_before_failing(setup, db_session, monkeypatch, rejected):
    config, episode = setup
    config.ARCHIVE_FREE_ROUTES = "glm-4.7-flash"
    db_session.execute(text("DELETE FROM transcript_blocks WHERE video_id=:id"), {"id": episode.video_id})
    db_session.execute(
        text("""
        INSERT INTO transcript_blocks(video_id,block_index,start_ms,end_ms,text,kind)
        SELECT :id,i,i*60000,(i+1)*60000,'A union vote.','paragraph' FROM generate_series(0,99) i
    """),
        {"id": episode.video_id},
    )
    calls = _simulate(monkeypatch, iter([rejected] * 2))
    outcome = _cycle(db_session, config)
    assert outcome["status"] == "completed"
    assert calls[:7] == [(0, 1500000), (0, 750000)] + [(0, 375000)] * 2 + [(6, 375000)] * 2 + [(12, 750000)]
    assert outcome["metrics"]["split_window_count"] == 2


def test_three_rejections_in_a_row_reject_the_recording(setup, db_session, monkeypatch):
    config, episode = setup
    config.ARCHIVE_FREE_ROUTES = "glm-4.7-flash"
    db_session.execute(text("DELETE FROM transcript_blocks WHERE video_id=:id"), {"id": episode.video_id})
    db_session.execute(
        text("""
        INSERT INTO transcript_blocks(video_id,block_index,start_ms,end_ms,text,kind)
        SELECT :id,i,i*60000,(i+1)*60000,'A union vote.','paragraph' FROM generate_series(0,99) i
    """),
        {"id": episode.video_id},
    )
    calls = _simulate(monkeypatch, iter(["malformed"] * 3))
    assert _cycle(db_session, config)["status"] == "failed"
    assert calls == [(0, 1500000), (0, 750000), (0, 375000)]


def test_first_chapter_covers_a_late_start_but_order_is_still_checked(setup):
    from app.archive.free_providers import OpenRouterResponseValidationError, _chapters

    _, episode = setup

    def answer(*chapters):
        content = json.dumps(
            {
                "chapters": [
                    {
                        "start_ms": start,
                        "title": "Union vote",
                        "summary": "Members discuss the vote.",
                        "evidence_block_indexes": [block],
                    }
                    for start, block in chapters
                ]
            }
        )
        return {
            "provider": "test",
            "usage": {"prompt_tokens": 10, "completion_tokens": 10},
            "choices": [{"message": {"content": content}}],
        }

    late = _chapters(answer((400000, 0), (750000, 1)), episode, 1.0)
    assert [chapter.start_ms for chapter in late.chapters] == [0, 750000]
    with pytest.raises(OpenRouterResponseValidationError):
        _chapters(answer((800000, 0), (750000, 1)), episode, 1.0)


def test_single_block_at_output_limit_is_not_resent(setup, db_session, monkeypatch):
    config, episode = setup
    config.ARCHIVE_FREE_ROUTES = "glm-4.7-flash"
    db_session.execute(
        text("DELETE FROM transcript_blocks WHERE video_id=:id AND block_index=1"), {"id": episode.video_id}
    )
    calls = _simulate(monkeypatch, iter(["exhausted"]))
    assert _cycle(db_session, config)["status"] == "failed"
    assert len(calls) == 1
    assert db_session.scalar(text("SELECT reason FROM archive_enrichment_jobs")) == "free_output_rejected"


def test_flash_separate_stages_and_safe_usage(setup, db_session, monkeypatch):
    config, episode = setup
    config.ARCHIVE_FREE_ROUTES = "glm-4.7-flash"
    bodies = []
    calls = _simulate(monkeypatch, iter([]), bodies)
    result = _cycle(db_session, config)
    assert result["status"] == "completed"
    assert len(calls) == 8
    assert result["metrics"]["completion_tokens"] == 80
    assert result["metrics"]["chapters"] and result["metrics"]["assignments"]
    for i, body in enumerate(bodies):
        assert body["chat_template_kwargs"]["enable_thinking"] is False
        assert body["max_tokens"] == 1500
        fields = {"chapters"} if i % 2 == 0 else {"subjects", "keywords", "categories"}
        schema = body["response_format"]["json_schema"]["schema"]
        assert set(schema["required"]) == set(schema["properties"]) == fields
        prompt = json.loads(body["messages"][-1]["content"])
        assert ("category_taxonomy" in prompt) == bool(i % 2)
        assert ("chapter_guidance" in prompt) == (not i % 2)
    diagnostics = db_session.scalars(text("SELECT diagnostics FROM archive_free_requests ORDER BY id")).all()
    assert [d["stage"] for d in diagnostics] == ["chapters", "labels"] * 4
    assert [d.get("thinking_requested") for d in diagnostics] == [False] * 8
    assert all(d["reasoning_tokens"] == 2 and d["finish_reason"] == "stop" for d in diagnostics)
    assert "secret scratch" not in str(diagnostics)


def test_flash_label_change_reuses_chapters_but_skips_old_window_results_and_split_markers(setup):
    _, episode = setup

    def previous_key(stage):
        version = f"{PROMPT_VERSION}/flash-stages-v1/{stage}"
        return hashlib.sha256((version + "\n" + episode.model_dump_json()).encode()).hexdigest()

    assert routing.window_key(episode, "glm-4.7-flash", partial=True) == previous_key("chapters")
    assert routing.window_key(episode, "glm-4.7-flash") != previous_key("window")


def test_flash_retry_retains_validated_work_and_drops_terminal_marker(setup, db_session, monkeypatch):
    config, episode = setup
    config.ARCHIVE_FREE_ROUTES = "glm-4.7-flash"
    calls = _simulate(monkeypatch, iter(["exhausted"] + ["valid"] * 8 + ["exhausted", "exhausted"]))
    assert _cycle(db_session, config)["status"] == "failed"
    assert len(calls) == 11
    assert db_session.scalar(text("SELECT count(*) FROM archive_video_chapters")) == 0
    assert db_session.scalar(text("SELECT count(result) FROM archive_free_requests")) >= 4
    assert (
        db_session.scalar(
            text(
                "SELECT diagnostics->>'reasoning_tokens' FROM archive_free_requests WHERE status='failed' ORDER BY id DESC LIMIT 1"
            )
        )
        == "7900"
    )
    assert db_session.scalar(text("SELECT reason FROM archive_enrichment_jobs")) == "free_output_rejected"
    result = enrich_video_candidates(db_session, episode.video_id, config=config)
    assert calls[11:] == [(6, 750000)] * 2 + [(7, 750000)] * 2
    assert result["split_window_count"] == 2 and result["completion_tokens"] == 40


def test_flash_retry_only_failed_labels(setup, db_session, monkeypatch):
    config, episode = setup
    config.ARCHIVE_FREE_ROUTES = "glm-4.7-flash"
    # One block cannot be split, so the label failure ends the run.
    monkeypatch.setattr("app.archive.openrouter_enrichment.retry_halves", lambda _: [])
    bodies = []
    calls = _simulate(monkeypatch, iter(["valid", "malformed"]), bodies)
    assert _cycle(db_session, config)["status"] == "failed"
    assert len(calls) == 2
    result = enrich_video_candidates(db_session, episode.video_id, config=config)
    assert result["completion_tokens"] == 70 and len(calls) == 9
    assert "chapters" not in bodies[2]["response_format"]["json_schema"]["schema"]["properties"]


def test_flash_wait_between_stages_reuses_the_chapters(setup, db_session, monkeypatch):
    from app.archive.free_providers import FLASH, _request_body, _reservation_units
    from app.archive.openrouter_enrichment import _balanced_episode_windows

    config, episode = setup
    config.ARCHIVE_FREE_ROUTES = FLASH
    part = _balanced_episode_windows(episode, 1800000)[0][1]
    config.ARCHIVE_FREE_CLOUDFLARE_NEURONS = max(
        _reservation_units(FLASH, _request_body(part, FLASH, stage)) for stage in ("chapters", "labels")
    )
    bodies = []
    calls = _simulate(monkeypatch, iter([]), bodies)
    with pytest.raises(RuntimeError) as deferred:
        _generate_configured_episode(episode, config)
    assert deferred.value.__cause__.reason == "daily_limit"
    assert deferred.value.completion_tokens == 10 and len(calls) == 1
    db_session.execute(text("UPDATE archive_free_requests SET started_at=now()-interval '1 day'"))
    config.ARCHIVE_FREE_CLOUDFLARE_NEURONS = 10000
    result = _generate_configured_episode(episode, config)
    assert result.completion_tokens == 70 and len(calls) == 8
    assert "chapters" not in bodies[1]["response_format"]["json_schema"]["schema"]["properties"]


@pytest.mark.parametrize("issue", ["unknown_usage", "auth", "refusal", "charge", "refused_content"])
def test_flash_safety_stop_on_label_pass_clears_drafts(setup, db_session, monkeypatch, issue):
    config, _ = setup
    config.ARCHIVE_FREE_ROUTES = "glm-4.7-flash,glm-5.3"
    calls = _simulate(monkeypatch, iter(["valid", issue]))
    assert _cycle(db_session, config)["status"] == "failed" and len(calls) == 2
    assert queue_status(db_session, "free-v1")["reason"] == "provider_failure"
    assert db_session.scalar(text("SELECT count(fingerprint) FROM archive_free_requests")) == 0


def test_flash_parked_drafts_expire_without_resetting_ledger(setup, db_session, monkeypatch):
    config, _ = setup
    config.ARCHIVE_FREE_ROUTES = "glm-4.7-flash"
    _simulate(monkeypatch, iter(["valid", "malformed", "malformed"]))
    assert _cycle(db_session, config)["status"] == "failed"
    assert db_session.scalar(text("SELECT count(result) FROM archive_free_requests")) == 1
    before = db_session.scalar(text("SELECT sum(units) FROM archive_free_requests"))
    db_session.execute(text("UPDATE archive_free_requests SET started_at=now()-interval '8 days'"))
    discover_jobs(db_session, "free-v1")
    assert db_session.execute(
        text("SELECT count(result),count(fingerprint),sum(units) FROM archive_free_requests")
    ).one() == (0, 0, before)
    assert db_session.scalar(text("SELECT status FROM archive_enrichment_jobs")) == "parked"


def test_changed_transcript_or_prompt_cannot_reuse_parked_chapters(setup, db_session, monkeypatch):
    config, episode = setup
    config.ARCHIVE_FREE_ROUTES = "glm-4.7-flash"
    calls = _simulate(monkeypatch, iter(["valid", "malformed", "malformed"]))
    assert _cycle(db_session, config)["status"] == "failed"
    db_session.execute(
        text("UPDATE transcript_blocks SET text='A changed union vote.' WHERE video_id=:id AND block_index=0"),
        {"id": episode.video_id},
    )
    result = enrich_video_candidates(db_session, episode.video_id, config=config)
    assert len(calls) == 11 and result["completion_tokens"] == 80
    assert db_session.scalar(text("select count(fingerprint) from archive_free_requests")) == 0


def test_flash_isolated_half_uses_two_measured_requests_and_no_archive_drafts(setup, db_session, monkeypatch):
    from scripts.run_free_enrichment_benchmark import _quota_estimate

    config, episode = setup
    config.ARCHIVE_FREE_ROUTES = "glm-4.7-flash"
    duration = 853294
    sample = EpisodeInput(
        video_id=episode.video_id,
        duration_ms=duration,
        blocks=[
            dict(
                block_index=i + 251,
                start_ms=i * duration // 66,
                end_ms=(i + 1) * duration // 66,
                text="A union vote. " + "Members discuss the vote. " * 6,
            )
            for i in range(66)
        ],
    )
    plan = _quota_estimate("glm-4.7-flash", [sample], allow_splits=False)
    router = routing.FreeRouter(config, ["glm-4.7-flash"], benchmark=True)
    calls = _simulate(monkeypatch, iter([]))
    result = router.generate(sample)
    assert calls == [(251, duration)] * 2
    assert result.candidate.chapters[0].evidence_block_indexes == [251]
    assert result.candidate.subjects == ["Union vote"]
    assert sum(d["completion_tokens"] for d in router.diagnostics) == result.completion_tokens
    assert plan["requests"] == 2 and plan["units"] <= config.ARCHIVE_FREE_CLOUDFLARE_NEURONS
    assert db_session.execute(
        text("SELECT count(*),count(result),count(video_id) FROM archive_free_requests WHERE benchmark")
    ).one() == (2, 0, 0)
    assert db_session.scalar(text("SELECT count(*) FROM archive_video_chapters")) == 0
    assert db_session.scalar(text("SELECT count(*) FROM archive_label_assignments")) == 0


def test_failed_cloudflare_requests_charge_reported_usage_not_the_reservation(setup, db_session, monkeypatch):
    config, episode = setup
    config.ARCHIVE_FREE_ROUTES = "glm-4.7-flash"
    _simulate(monkeypatch, iter(["valid", "valid", "exhausted"]))
    _generate_configured_episode(episode, config)
    exhausted = db_session.execute(
        text("select units, reason from archive_free_requests where reason='output_exhausted'")
    ).one()
    # 100 prompt and 8,000 completion tokens, not the larger reserved upper bound.
    assert exhausted.units == routing.units_for_tokens("glm-4.7-flash", 100, 8000)


def test_cloudflare_capacity_refusal_charges_almost_nothing(setup, db_session, monkeypatch):
    config, episode = setup
    config.ARCHIVE_FREE_ROUTES = "glm-4.7-flash"

    def busy(request, *, timeout):
        raise FreeUnavailable("free_provider_capacity", retry_seconds=3600, transient=True)

    monkeypatch.setattr("app.archive.free_providers._read_json", busy)
    with pytest.raises(RuntimeError):
        _generate_configured_episode(episode, config)
    row = db_session.execute(text("select units, reason from archive_free_requests")).one()
    assert (row.units, row.reason) == (1, "free_provider_capacity")
