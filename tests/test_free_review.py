import json
from types import SimpleNamespace

import pytest

from app.archive.enrichment_runner import EpisodeInput, TranscriptBlockInput
from app.archive.free_review import review_episode
from app.archive.openrouter_enrichment import (
    EpisodeChapterCandidate,
    EpisodeEnrichmentCandidate,
    OpenRouterEpisodeResult,
    OpenRouterResponseValidationError,
)


def _episode():
    return EpisodeInput(
        video_id="video-1",
        duration_ms=120_000,
        blocks=[
            TranscriptBlockInput(
                block_index=0, start_ms=0, end_ms=120_000, text="Alice discusses Acme Corporation and a union vote."
            )
        ],
    )


def _result():
    return OpenRouterEpisodeResult(
        video_id="video-1",
        model="free-v1",
        provider="test",
        prompt_version="test",
        candidate=EpisodeEnrichmentCandidate(
            subjects=["Alice", "Acme Corporation"],
            keywords=["union vote", "Acme"],
            categories=[],
            chapters=[
                EpisodeChapterCandidate(
                    start_ms=0,
                    title="Alice Discusses Acme and a Union Vote",
                    summary="Alice discusses Acme Corporation and an upcoming union vote.",
                    evidence_block_indexes=[0],
                )
            ],
        ),
        prompt_tokens=100,
        completion_tokens=10,
        cost_usd=0,
        elapsed_seconds=0.1,
    )


def _config(routes="gpt-oss-120b,glm-4.7-flash"):
    return SimpleNamespace(ARCHIVE_FREE_ROUTES="gpt-oss-120b,glm-4.7-flash", ARCHIVE_FREE_REVIEW_ROUTES=routes)


def _payload(value):
    return {
        "usage": {"prompt_tokens": 10, "completion_tokens": 2},
        "choices": [{"message": {"content": json.dumps(value)}}],
    }


def test_review_maps_only_existing_indexes_and_records_advisory_accounting(monkeypatch):
    seen, finished = [], []
    monkeypatch.setattr("app.archive.free_review._reserve", lambda *_args: 44)
    monkeypatch.setattr("app.archive.free_review._finish", lambda *args, **kwargs: finished.append((args, kwargs)))

    def generate(_episode, **kwargs):
        kwargs["reserve"](kwargs["route"], 1)
        seen.append(kwargs["body"])
        return (
            _payload(
                {
                    "entities": [{"label_index": 0, "kind": "person"}],
                    "aliases": [{"label_index": 3, "canonical_index": 1}],
                    "flagged_chapters": [0],
                }
            ),
            0.01,
        )

    monkeypatch.setattr(
        "app.archive.free_review.generate_free_json",
        generate,
    )
    review = review_episode(_episode(), _result(), _config())
    assert review == {
        "route": "gpt-oss-120b",
        "entities": [{"label": "Alice", "kind": "person"}],
        "aliases": [{"label": "Acme", "canonical": "Acme Corporation"}],
        "flagged_chapters": [0],
    }
    assert seen[0]["messages"][1]["content"]
    assert "Alice discusses" in seen[0]["messages"][1]["content"]
    assert finished[0][1]["result"].prompt_tokens == 10


def test_review_rejects_invalid_model_output_and_tries_next_free_route(monkeypatch):
    calls, finished = [], []
    monkeypatch.setattr("app.archive.free_review._reserve", lambda *_args: 10)
    monkeypatch.setattr("app.archive.free_review._finish", lambda *args, **kwargs: finished.append(kwargs))
    values = iter(
        [
            _payload({"entities": [{"label_index": 90, "kind": "person"}], "aliases": [], "flagged_chapters": []}),
            _payload({"entities": [], "aliases": [], "flagged_chapters": []}),
        ]
    )

    def generate(_episode, **kwargs):
        kwargs["reserve"](kwargs["route"], 1)
        calls.append(kwargs["route"])
        return next(values), 0.01

    monkeypatch.setattr(
        "app.archive.free_review.generate_free_json",
        generate,
    )
    assert review_episode(_episode(), _result(), _config()) == {
        "route": "glm-4.7-flash",
        "entities": [],
        "aliases": [],
        "flagged_chapters": [],
    }
    assert calls == ["gpt-oss-120b", "glm-4.7-flash"]
    assert len(finished) == 2 and "error" in finished[0]


def test_review_returns_empty_for_routes_outside_the_free_allowlist(monkeypatch):
    monkeypatch.setattr(
        "app.archive.free_review.generate_free_json",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("network")),
    )
    assert review_episode(_episode(), _result(), _config("glm-5.3")) == {}


def test_review_propagates_unexpected_billing_and_records_the_failure(monkeypatch):
    finished = []
    monkeypatch.setattr("app.archive.free_review._reserve", lambda *_args: 10)
    monkeypatch.setattr("app.archive.free_review._finish", lambda *args, **kwargs: finished.append(kwargs))
    billing = OpenRouterResponseValidationError(
        "free provider reported non-zero spend",
        provider="test",
        prompt_tokens=1,
        completion_tokens=1,
        cost_usd=0.1,
        elapsed_seconds=0,
        failure_details={},
    )

    def generate(_episode, **kwargs):
        kwargs["reserve"](kwargs["route"], 1)
        raise billing

    monkeypatch.setattr("app.archive.free_review.generate_free_json", generate)
    with pytest.raises(OpenRouterResponseValidationError):
        review_episode(_episode(), _result(), _config("gpt-oss-120b"))
    assert finished[0]["error"] is billing
