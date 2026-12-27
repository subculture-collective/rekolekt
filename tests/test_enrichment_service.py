from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from app.archive.enrichment_runner import EnrichmentInput, EpisodeInput
from app.archive.enrichment_service import (
    EnrichmentPersistenceDependencies,
    EnrichmentRuntimeDependencies,
    enrich_video_candidates,
    persist_enrichment_candidates,
)
from app.archive.openrouter_enrichment import (
    EpisodeCategoryCandidate,
    EpisodeEnrichmentCandidate,
    OpenRouterEpisodeResult,
)


@pytest.mark.parametrize("provider", [None, "", "alibaba", "deepinfra/fp8"])
def test_configured_routing_preserves_request_and_budget_contract(monkeypatch, provider):
    from app.archive import enrichment_service as service
    from app.archive.openrouter_enrichment import build_openrouter_episode_request

    episode = EpisodeInput(
        video_id="video-1",
        duration_ms=1200000,
        blocks=[{"block_index": 0, "start_ms": 0, "end_ms": 1200000, "text": "News and politics."}],
    )
    config = SimpleNamespace(
        OPENROUTER_API_KEY="test",
        ARCHIVE_ENRICHMENT_MODEL="deepseek/deepseek-v4-pro",
        ARCHIVE_ENRICHMENT_TIMEOUT_SECONDS=300,
        ARCHIVE_ENRICHMENT_MAX_WINDOW_MINUTES=90,
        ARCHIVE_ENRICHMENT_MAX_COST_USD_PER_VIDEO=1,
    )
    if provider is not None:
        config.ARCHIVE_ENRICHMENT_OPENROUTER_PROVIDER_ONLY = provider
    requests = []
    sentinel = object()

    def generate(window, **kwargs):
        assert kwargs["defer_category_sustained_validation"] is True
        body = build_openrouter_episode_request(
            window,
            model=kwargs["model"],
            provider_only=kwargs["provider_only"],
            allow_provider_fallbacks=kwargs["allow_provider_fallbacks"],
        )
        requests.append(body)
        return sentinel

    def hierarchical(value, *, generate_window, max_window_ms, max_cost_usd):
        assert value is episode
        assert max_window_ms == 5400000 and max_cost_usd == 1
        assert generate_window(value) is sentinel
        return generate_window(value)

    monkeypatch.setattr(service, "generate_openrouter_episode_enrichment", generate)
    monkeypatch.setattr(service, "generate_hierarchical_openrouter_enrichment", hierarchical)
    assert service._generate_configured_episode(episode, config) is sentinel
    assert len(requests) == 2
    for body in requests:
        assert body["model"] == "deepseek/deepseek-v4-pro"
        assert body["provider"] == {
            **({"only": [provider]} if provider else {}),
            "allow_fallbacks": not bool(provider),
            "require_parameters": True,
            "data_collection": "deny",
        }
        assert body["response_format"]["json_schema"]["strict"] is True
        assert body["reasoning"] == {"enabled": False, "exclude": True}
        assert body["temperature"] == 0 and body["max_tokens"] == 8000


class _Result:
    def __init__(self, *, scalar=0, first=None):
        self._scalar = scalar
        self._first = first

    def scalar_one(self):
        return self._scalar

    def first(self):
        return self._first

    def all(self):
        return []


class _Db:
    def __init__(self):
        self.calls = []
        self.chapter_id = 0

    def execute(self, statement, params=None):
        sql = str(statement)
        self.calls.append((sql, params))
        if "SELECT COUNT(*)" in sql:
            return _Result(scalar=0)
        if "INSERT INTO archive_video_chapters" in sql:
            self.chapter_id += 1
            return _Result(first=(f"chapter-{self.chapter_id}",))
        return _Result()

    def commit(self):
        self.calls.append(("COMMIT", None))

    def rollback(self):
        self.calls.append(("ROLLBACK", None))


@pytest.mark.parametrize("reported", [False, True])
@pytest.mark.parametrize("transport", [False, True])
def test_provider_failure_persists_usage_provenance_and_separate_reservation(reported, transport, monkeypatch):
    from app.archive.openrouter_enrichment import OpenRouterResponseValidationError

    episode = EpisodeInput(
        video_id="video-1",
        duration_ms=1200000,
        blocks=[
            {"block_index": 0, "start_ms": 0, "end_ms": 600000, "text": "News and politics discussion."},
            {"block_index": 1, "start_ms": 600000, "end_ms": 1200000, "text": "More news and politics."},
        ],
    )
    config = SimpleNamespace(
        ARCHIVE_ENRICHMENT_ENABLED=True,
        ARCHIVE_ENRICHMENT_PROVIDER="openrouter",
        ARCHIVE_ENRICHMENT_MODEL="deepseek/deepseek-v4-pro",
        ARCHIVE_ENRICHMENT_PUBLISH=False,
        ARCHIVE_ENRICHMENT_MAX_COST_USD_PER_VIDEO=1.0,
        OPENROUTER_API_KEY="test",
    )
    failure = OpenRouterResponseValidationError(
        "OpenRouter request failed: response error code 502",
        provider="Alibaba",
        prompt_tokens=10,
        completion_tokens=0,
        cost_usd=0.01,
        elapsed_seconds=10,
        failure_details={"error_code": "502", "transient": True, "usage_reported": reported},
    )
    finished = []
    persisted = []

    def generate(*args):
        if transport:
            from app.archive.openrouter_enrichment import generate_openrouter_episode_enrichment

            def unavailable(*args, **kwargs):
                raise TimeoutError("private transport details")

            monkeypatch.setattr("app.archive.openrouter_enrichment.request.urlopen", unavailable)
            return generate_openrouter_episode_enrichment(episode, api_key="test", model="model")
        raise failure

    deps = EnrichmentRuntimeDependencies(
        export_input=lambda db, **kwargs: EnrichmentInput(
            schema_version="1", pipeline_version="test", episodes=[episode]
        ),
        create_run=lambda *args, **kwargs: "run-1",
        finish_run=lambda db, run_id, status, metrics, error=None: finished.append((status, metrics)),
        generate_episode=generate,
        persist_candidates=lambda *args, **kwargs: persisted.append(True),
    )
    with pytest.raises(RuntimeError if transport else OpenRouterResponseValidationError):
        enrich_video_candidates(_Db(), "video-1", config=config, dependencies=deps)
    assert not persisted
    status, metrics = finished[0]
    assert status == "failed"
    if not transport:
        assert metrics["cost_usd"] == 0.01
    assert metrics["provider_failure"]["usage_reported"] is (reported and not transport)
    assert metrics.get("cost_reservation_usd", 0) == (0 if reported and not transport else 1.0)
    if transport:
        assert metrics["provider_failure"]["transient"] is False


def test_persist_enrichment_writes_review_candidates_with_grounded_labels():
    episode = EpisodeInput(
        video_id="video-1",
        duration_ms=1_200_000,
        blocks=[
            {
                "block_index": 0,
                "start_ms": 0,
                "end_ms": 600_000,
                "text": "Workers discuss labor organizing and a union vote.",
            },
            {
                "block_index": 1,
                "start_ms": 600_000,
                "end_ms": 1_200_000,
                "text": "Tenants discuss housing costs and tenant protections.",
            },
        ],
    )
    result = OpenRouterEpisodeResult(
        video_id="video-1",
        model="deepseek/deepseek-v4-pro",
        provider="provider",
        prompt_version="prompt-v1",
        candidate=EpisodeEnrichmentCandidate(
            subjects=["labor organizing", "housing costs", "unsupported invention"],
            keywords=["union vote", "tenant protections"],
            categories=[{"slug": "politics", "evidence_block_indexes": [0]}],
            chapters=[
                {
                    "start_ms": 0,
                    "title": "Labor Organizing and a Union Vote",
                    "summary": "Workers discuss labor organizing and an upcoming union vote.",
                    "evidence_block_indexes": [0],
                },
                {
                    "start_ms": 600_000,
                    "title": "Housing Costs and Tenant Protections",
                    "summary": "Tenants discuss housing costs and tenant protections.",
                    "evidence_block_indexes": [1],
                },
            ],
        ),
        prompt_tokens=100,
        completion_tokens=50,
        cost_usd=0.01,
        elapsed_seconds=1.0,
    )
    labels = []
    assignments = []

    def upsert_label(_db, **kwargs):
        labels.append(kwargs)
        return f"label-{len(labels)}"

    def insert_assignment(_db, **kwargs):
        assignments.append(kwargs)
        return "assignment"

    db = _Db()
    metrics = persist_enrichment_candidates(
        db,
        episode,
        result,
        run_id="run-1",
        dependencies=EnrichmentPersistenceDependencies(
            upsert_label=upsert_label,
            insert_assignment=insert_assignment,
        ),
    )

    chapter_inserts = [call for call in db.calls if "INSERT INTO archive_video_chapters" in call[0]]
    conflict_query = next(sql for sql, _params in db.calls if "SELECT COUNT(*)" in sql)
    candidate_delete = next(sql for sql, _params in db.calls if "DELETE FROM archive_video_chapters" in sql)
    assert len(chapter_inserts) == 2
    assert "source <> 'automatic'" in conflict_query
    assert "status IN ('published', 'hidden', 'rejected')" in conflict_query
    assert "status = 'candidate'" in candidate_delete
    assert all(call[1]["status"] == "candidate" for call in chapter_inserts)
    assert all(call[1]["source"] == "automatic" for call in chapter_inserts)
    assert all(call[1]["model_name"] == "deepseek/deepseek-v4-pro" for call in chapter_inserts)
    assert all(call[1]["prompt_version"] == "prompt-v1" for call in chapter_inserts)
    assert json.loads(chapter_inserts[0][1]["evidence"])[0]["block_index"] == 0
    assert {label["label"] for label in labels} == {
        "Politics",
        "labor organizing",
        "housing costs",
        "union vote",
        "tenant protections",
    }
    assert all(label["status"] == "candidate" and label["publish_tier"] == "bronze" for label in labels)
    assert all(item["status"] == "candidate" and item["source"] == "llm" for item in assignments)
    assert all(item["evidence"] for item in assignments)
    chapter_assignments = [item for item in assignments if item["unit_type"] == "chapter"]
    assert len(chapter_assignments) == 2
    assert {item["label_id"] for item in chapter_assignments} == {"label-2", "label-3"}
    assert all(item["chapter_id"] for item in chapter_assignments)
    assert [(item["start_ms"], item["end_ms"]) for item in chapter_assignments] == [
        (0, 600_000),
        (600_000, 1_200_000),
    ]
    category = next(label for label in labels if label["kind"] == "category")
    assert category["status"] == "candidate" and category["publish_tier"] == "bronze"
    assert metrics == {
        "chapters": 2,
        "categories": 1,
        "labels": 5,
        "assignments": 7,
        "chapter_assignments": 2,
        "skipped_ungrounded_labels": 1,
        "skipped_duplicate_labels": 0,
        "skipped_refused_labels": 0,
        "skipped_low_quality_labels": 0,
        "held_for_review_labels": 0,
    }


@pytest.mark.parametrize("auto_approve", [False, True])
def test_enrich_video_generates_v4_pro_candidates_and_records_run(monkeypatch, auto_approve):
    episode = EpisodeInput(
        video_id="video-1",
        duration_ms=600_000,
        blocks=[
            {
                "block_index": 0,
                "start_ms": 0,
                "end_ms": 600_000,
                "text": "Workers discuss labor organizing and a union vote.",
            },
            {"block_index": 1, "start_ms": 300_000, "end_ms": 600_000, "text": "Further organizing discussion."},
        ],
    )
    result = OpenRouterEpisodeResult(
        video_id="video-1",
        model="deepseek/deepseek-v4-pro",
        provider="provider",
        prompt_version="prompt-v1",
        candidate=EpisodeEnrichmentCandidate(
            subjects=["labor organizing"],
            keywords=["union vote"],
            categories=[{"slug": "politics", "evidence_block_indexes": [0]}],
            chapters=[
                {
                    "start_ms": 0,
                    "title": "Labor Organizing and Union Voting",
                    "summary": "Workers discuss labor organizing and a union vote.",
                    "evidence_block_indexes": [0],
                },
                {
                    "start_ms": 300_000,
                    "title": "Organizing Strategy and Next Steps",
                    "summary": "The discussion continues with organizing strategy.",
                    "evidence_block_indexes": [0],
                },
            ],
        ),
        prompt_tokens=100,
        completion_tokens=50,
        cost_usd=0.01,
        elapsed_seconds=1.0,
        window_count=1,
        category_rejections=[{"slug": "gaming", "reason": "insufficient_evidence_span"}],
    )
    finished = []
    persisted = []

    class Config:
        ARCHIVE_ENRICHMENT_ENABLED = True
        ARCHIVE_ENRICHMENT_PROVIDER = "openrouter"
        ARCHIVE_ENRICHMENT_MODEL = "deepseek/deepseek-v4-pro"
        ARCHIVE_ENRICHMENT_PUBLISH = False
        ARCHIVE_ENRICHMENT_MAX_COST_USD_PER_VIDEO = 1.0
        OPENROUTER_API_KEY = "test-key"

    dependencies = EnrichmentRuntimeDependencies(
        export_input=lambda db, **kwargs: EnrichmentInput(
            schema_version="1", pipeline_version=kwargs["pipeline_version"], episodes=[episode]
        ),
        create_run=lambda db, **kwargs: "run-1",
        finish_run=lambda db, run_id, status, metrics, error=None: finished.append(
            {"run_id": run_id, "status": status, "metrics": metrics, "error": error}
        ),
        generate_episode=lambda episode, config: result,
        persist_candidates=lambda db, episode, result, **kwargs: persisted.append(kwargs)
        or {
            "chapters": 2,
            "labels": 2,
            "assignments": 2,
            "skipped_ungrounded_labels": 0,
        },
    )
    db = _Db()

    approvals = []
    invalidations = []

    def invalidate(video_id):
        assert [call[0] for call in db.calls].count("COMMIT") == 2
        invalidations.append(video_id)
        return True

    def approve(db, run, *, model):
        assert model == "deepseek/deepseek-v4-pro"
        assert persisted and finished[-1]["status"] == "completed"
        approvals.append(run)
        return {"status": "approved", "run_id": run}

    monkeypatch.setattr("app.archive.enrichment_publication.approve_run", approve)
    monkeypatch.setattr("app.archive.enrichment_publication.invalidate_enrichment_views", invalidate)
    config = Config()
    config.ARCHIVE_ENRICHMENT_AUTO_APPROVE = auto_approve
    metrics = enrich_video_candidates(db, "video-1", config=config, dependencies=dependencies)
    assert approvals == (["run-1"] if auto_approve else [])
    assert invalidations == (["video-1"] if auto_approve else [])

    assert metrics["model"] == "deepseek/deepseek-v4-pro"
    assert metrics["cost_usd"] == 0.01
    assert metrics["run_id"] == "run-1"
    assert metrics["repairs"]["category_rejections"] == [{"slug": "gaming", "reason": "insufficient_evidence_span"}]
    assert persisted == [{"run_id": "run-1"}]
    assert finished[0]["status"] == "completed"
    assert [call[0] for call in db.calls].count("COMMIT") == 2


@pytest.mark.parametrize(
    "overlap_violations,error_message",
    [
        (0, "per-video limit"),
        (1, "does not overlap"),
        (0, "incomplete chapter coverage"),
        (0, "unsupported chapter evidence"),
    ],
)
def test_enrich_video_rejects_invalid_results_before_persistence(overlap_violations, error_message):
    episode = EpisodeInput(
        video_id="video-1",
        duration_ms=600_000,
        blocks=[
            {
                "block_index": 0,
                "start_ms": 0,
                "end_ms": 600_000,
                "text": "Workers discuss labor organizing and a union vote.",
            },
            {"block_index": 1, "start_ms": 300_000, "end_ms": 600_000, "text": "Further organizing discussion."},
        ],
    )
    result = OpenRouterEpisodeResult(
        video_id="video-1",
        model="deepseek/deepseek-v4-pro",
        provider="provider",
        prompt_version="prompt-v1",
        candidate=EpisodeEnrichmentCandidate(
            subjects=["labor organizing"],
            keywords=["union vote"],
            categories=[{"slug": "politics", "evidence_block_indexes": [0]}],
            chapters=[
                {
                    "start_ms": 0,
                    "title": "Labor Organizing and Union Voting",
                    "summary": "Workers discuss labor organizing and a union vote.",
                    "evidence_block_indexes": [0],
                },
                {
                    "start_ms": 300_000,
                    "title": "Organizing Strategy and Next Steps",
                    "summary": "The discussion continues with organizing strategy.",
                    "evidence_block_indexes": [0],
                },
            ],
        ),
        prompt_tokens=100,
        completion_tokens=50,
        cost_usd=0.01,
        elapsed_seconds=1.0,
    )
    finished = []
    persisted = []
    result = result.model_copy(update={"evidence_overlap_violations": overlap_violations})
    if error_message == "incomplete chapter coverage":
        result = result.model_copy(update={"window_count": 2})
    if error_message == "unsupported chapter evidence":
        chapters = [
            result.candidate.chapters[0].model_copy(update={"evidence_block_indexes": [999]}),
            result.candidate.chapters[1],
        ]
        result = result.model_copy(update={"candidate": result.candidate.model_copy(update={"chapters": chapters})})

    class Config:
        ARCHIVE_ENRICHMENT_ENABLED = True
        ARCHIVE_ENRICHMENT_PROVIDER = "openrouter"
        ARCHIVE_ENRICHMENT_MODEL = "deepseek/deepseek-v4-pro"
        ARCHIVE_ENRICHMENT_PUBLISH = False
        ARCHIVE_ENRICHMENT_MAX_COST_USD_PER_VIDEO = 0.005
        OPENROUTER_API_KEY = "test-key"

    dependencies = EnrichmentRuntimeDependencies(
        export_input=lambda db, **kwargs: EnrichmentInput(
            schema_version="1", pipeline_version=kwargs["pipeline_version"], episodes=[episode]
        ),
        create_run=lambda db, **kwargs: "run-1",
        finish_run=lambda db, run_id, status, metrics, error=None: finished.append(
            {"run_id": run_id, "status": status, "metrics": metrics, "error": error}
        ),
        generate_episode=lambda episode, config: result,
        persist_candidates=lambda *args, **kwargs: persisted.append(kwargs) or {},
    )
    db = _Db()

    with pytest.raises(RuntimeError, match=error_message) as raised:
        enrich_video_candidates(db, "video-1", config=Config(), dependencies=dependencies)

    assert persisted == []
    assert finished[0]["status"] == "failed"
    assert error_message in finished[0]["error"]
    assert finished[0]["metrics"]["evidence_overlap_violations"] == overlap_violations
    assert finished[0]["metrics"]["cost_usd"] == 0.01
    assert finished[0]["metrics"]["run_id"] == "run-1"
    assert raised.value.archive_enrichment_failure_metrics["run_id"] == "run-1"
    assert finished[0]["metrics"]["prompt_version"] == "archive-episode-enrichment-v7"
    assert [call[0] for call in db.calls].count("ROLLBACK") == 1
    assert [call[0] for call in db.calls].count("COMMIT") == 2


def test_persist_enrichment_publishes_grounded_topics_drops_noise_and_holds_junk_signals():
    text_value = "Chat, the stream: Donald Trump on the Gaza ceasefire, then labor organizing and the union vote."
    episode = EpisodeInput(
        video_id="video-1",
        duration_ms=1_200_000,
        blocks=[
            {"block_index": 0, "start_ms": 0, "end_ms": 600_000, "text": text_value},
            {"block_index": 1, "start_ms": 600_000, "end_ms": 1_200_000, "text": text_value},
        ],
    )
    result = OpenRouterEpisodeResult(
        video_id="video-1",
        model="deepseek/deepseek-v4-pro",
        provider="provider",
        prompt_version="prompt-v1",
        candidate=EpisodeEnrichmentCandidate(
            subjects=["Donald Trump", "Gaza ceasefire", "labor organizing", "stream", "chat"],
            keywords=["the union vote"],
            categories=[{"slug": "politics", "evidence_block_indexes": [0, 1]}],
            chapters=[
                {
                    "start_ms": 0,
                    "title": "Trump and the Gaza ceasefire",
                    "summary": "The Gaza ceasefire.",
                    "evidence_block_indexes": [0],
                },
                {
                    "start_ms": 600_000,
                    "title": "Labor organizing and a union vote",
                    "summary": "A union vote.",
                    "evidence_block_indexes": [1],
                },
            ],
        ),
        prompt_tokens=1,
        completion_tokens=1,
        cost_usd=0.01,
        elapsed_seconds=1.0,
    )
    assignments = []
    metrics = persist_enrichment_candidates(
        _Db(),
        episode,
        result,
        run_id="run-1",
        dependencies=EnrichmentPersistenceDependencies(
            upsert_label=lambda _db, **kwargs: kwargs["label"],
            insert_assignment=lambda _db, **kwargs: assignments.append(kwargs),
        ),
    )
    by_label = {item["label_id"]: item for item in assignments}
    assert set(by_label) == {"Politics", "Donald Trump", "Gaza ceasefire", "labor organizing", "the union vote"}
    for label in ("Donald Trump", "Gaza ceasefire", "labor organizing"):
        assert "quality_review" not in by_label[label]["component_scores"], label
    # "the union vote" carries a weak-opener signal, so approval leaves it for an editor.
    assert by_label["the union vote"]["component_scores"]["quality_review"] == 1.0
    assert all(item["status"] == "candidate" for item in assignments)
    assert metrics["skipped_low_quality_labels"] == 2
    assert metrics["held_for_review_labels"] == 1


@pytest.mark.parametrize("free", [True, False])
def test_free_output_only_creates_topics_with_repeated_mentions(free):
    from app.archive.free_providers import ROUTES

    # Block counts: three for the sustained and explicit phrases, two for "soda flop".
    texts = [
        "Cuban coast guard fired. Dicksuck Mountain. Mark Carney spoke. A soda flop. Secret files.",
        "The Cuban coast guard again. Dicksuck Mountain. The soda flop. Old candidate.",
        "Cuban coast guard statement. Dicksuck Mountain.",
    ]
    episode = EpisodeInput(
        video_id="video-1",
        duration_ms=1_800_000,
        blocks=[
            {"block_index": i, "start_ms": i * 600_000, "end_ms": (i + 1) * 600_000, "text": value}
            for i, value in enumerate(texts)
        ],
    )
    chapters = [
        {"start_ms": 0, "title": "Opening segment", "summary": "Opening discussion.", "evidence_block_indexes": [0]},
    ]
    subjects = ["Cuban coast guard", "Mark Carney", "Old candidate"]
    keywords = ["soda flop", "Dicksuck Mountain", "Secret files"]
    result = _grounding_result(episode, chapters)
    result = result.model_copy(
        update={
            "model": ROUTES["glm-4.7-flash"] if free else "deepseek/deepseek-v4-pro",
            "candidate": result.candidate.model_copy(update={"subjects": subjects, "keywords": keywords}),
        }
    )
    existing = {
        "Mark Carney": {"id": "Mark Carney", "slug": "mark-carney", "status": "published", "source": "automatic"},
        "Old candidate": {"id": "Old candidate", "slug": "old-candidate", "status": "candidate", "source": "automatic"},
        "Secret files": {"id": "Secret files", "slug": "secret-files", "status": "hidden", "source": "automatic"},
    }
    assignments = []
    upserted = []

    def upsert_label(_db, **kwargs):
        upserted.append(kwargs["label"])
        return kwargs["label"]

    metrics = persist_enrichment_candidates(
        _Db(),
        episode,
        result,
        run_id="run-1",
        dependencies=EnrichmentPersistenceDependencies(
            upsert_label=upsert_label,
            insert_assignment=lambda _db, **kwargs: assignments.append(kwargs),
            resolve_label=lambda _db, label: existing.get(label),
        ),
    )
    stored = {item["label_id"] for item in assignments}
    assert metrics["skipped_refused_labels"] == 1
    if free:
        # One mention is enough for a published topic; a filtered label is never created.
        assert stored == set(upserted) == {"Cuban coast guard", "Mark Carney"}
        assert metrics["filtered_topics"] == ["Old candidate", "soda flop", "Dicksuck Mountain"]
        assert metrics["labels"] == 2
    else:
        assert stored == {*subjects, "soda flop", "Dicksuck Mountain"}
        assert "filtered_topics" not in metrics


def _grounding_result(episode, chapters):
    return OpenRouterEpisodeResult(
        video_id=episode.video_id,
        model="model",
        provider="provider",
        prompt_version="prompt-v1",
        candidate=EpisodeEnrichmentCandidate(
            subjects=["placeholder"], keywords=["placeholder"], categories=[], chapters=chapters
        ),
        prompt_tokens=1,
        completion_tokens=1,
        cost_usd=0.0,
        elapsed_seconds=1.0,
    )


@pytest.mark.parametrize(
    "label,grounded",
    [
        ("Trump's tariffs", True),
        ("Israel-Gaza war", True),
        ("tenant unions", True),
        ("Trump imports hit", False),
        ("money", False),
        ("ceasefire", True),
        ("unsupported invention", False),
    ],
)
def test_label_grounding_normalizes_text_and_searches_all_blocks(label, grounded):
    from app.archive.enrichment_service import _grounded_label_evidence

    episode = EpisodeInput(
        video_id="video-1",
        duration_ms=1_800_000,
        blocks=[
            {
                "block_index": 0,
                "start_ms": 0,
                "end_ms": 600_000,
                "text": "Opening chatter about money and a ceasefire.",
            },
            {
                "block_index": 1,
                "start_ms": 600_000,
                "end_ms": 1_200_000,
                "text": ("unrelated transcript filler " * 50)
                + "Trump tariffs hit imports; the tenant union met again.",
            },
            {
                "block_index": 2,
                "start_ms": 1_200_000,
                "end_ms": 1_800_000,
                "text": "The Israel Gaza war and the ceasefire talks.",
            },
        ],
    )
    chapters = [
        {"start_ms": 0, "title": "Opening segment", "summary": "Opening chatter.", "evidence_block_indexes": [0]},
        {"start_ms": 900_000, "title": "Closing segment", "summary": "Closing talk.", "evidence_block_indexes": [0]},
    ]
    evidence = _grounded_label_evidence(label, episode, _grounding_result(episode, chapters))
    assert bool(evidence) is grounded
    if label == "Trump's tariffs":
        assert "Trump tariffs" in evidence[0]["text"]
        assert len(evidence[0]["text"]) <= 500


def test_coverage_gate_accepts_contiguous_chapters_without_a_seam_start():
    from app.archive.enrichment_service import validate_generated_candidates

    episode = EpisodeInput(
        video_id="video-1",
        duration_ms=6_000_000,
        blocks=[
            {"block_index": 0, "start_ms": 0, "end_ms": 3_000_000, "text": "Opening topic."},
            {"block_index": 1, "start_ms": 3_000_000, "end_ms": 6_000_000, "text": "Long second topic."},
        ],
    )
    result = _grounding_result(
        episode,
        [
            {"start_ms": 0, "title": "Opening topic", "summary": "The opening topic.", "evidence_block_indexes": [0]},
            {
                "start_ms": 2_400_000,
                "title": "Long second topic",
                "summary": "The second topic.",
                "evidence_block_indexes": [1],
            },
        ],
    )
    candidate = result.candidate.model_copy(
        update={"categories": [EpisodeCategoryCandidate(slug="politics", evidence_block_indexes=[0, 1])]}
    )
    result = result.model_copy(update={"window_count": 2, "candidate": candidate})
    validate_generated_candidates(episode, result, SimpleNamespace(ARCHIVE_ENRICHMENT_MAX_WINDOW_MINUTES=90))


def test_generation_gate_accepts_a_run_without_categories():
    from app.archive.enrichment_service import validate_generated_candidates

    episode = EpisodeInput(
        video_id="video-1",
        duration_ms=1_200_000,
        blocks=[{"block_index": 0, "start_ms": 0, "end_ms": 1_200_000, "text": "A long chat about cooking."}],
    )
    chapters = [
        {
            "start_ms": 0,
            "title": "Cooking discussion",
            "summary": "A long chat about cooking.",
            "evidence_block_indexes": [0],
        }
    ]
    validate_generated_candidates(episode, _grounding_result(episode, chapters), SimpleNamespace())
