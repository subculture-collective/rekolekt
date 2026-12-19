from __future__ import annotations

import json

from app.archive.free_providers import FreeUnavailable
from app.archive.openrouter_enrichment import EpisodeEnrichmentCandidate, OpenRouterEpisodeResult
from scripts.run_free_enrichment_benchmark import main


def _packet():
    return {
        "schema_version": "1",
        "pipeline_version": "free-test",
        "episodes": [
            {
                "video_id": "one",
                "duration_ms": 1_200_000,
                "blocks": [{"block_index": 0, "start_ms": 0, "end_ms": 1_200_000, "text": "A housing transcript."}],
            }
        ],
    }


def _result():
    return OpenRouterEpisodeResult(
        video_id="one",
        model="model/free",
        provider="free",
        prompt_version="v1",
        candidate=EpisodeEnrichmentCandidate(
            subjects=["Housing"],
            keywords=["tenant"],
            categories=[],
            chapters=[
                {
                    "start_ms": 0,
                    "title": "Housing policy",
                    "summary": "Housing discussion.",
                    "evidence_block_indexes": [0],
                }
            ],
        ),
        prompt_tokens=100,
        completion_tokens=20,
        cost_usd=0,
        elapsed_seconds=1,
    )


def test_defaults_to_a_plan_with_no_provider_requests(tmp_path, monkeypatch):
    input_path = tmp_path / "input.json"
    input_path.write_text(json.dumps(_packet()))
    output = tmp_path / "out"
    monkeypatch.setattr(
        "scripts.run_free_enrichment_benchmark._build_router",
        lambda route: (_ for _ in ()).throw(AssertionError(route)),
    )
    assert main([str(input_path), str(output), "--route", "glm-5.3"]) == 0
    plan = json.loads((output / "benchmark-plan.json").read_text())
    assert plan["guarantees"] == {
        "archive_content_writes": False,
        "publication": False,
        "paid_fallback": False,
        "provider_requests": False,
        "quota_reservations": False,
    }


def test_explicit_run_writes_local_report_only(tmp_path, monkeypatch):
    input_path = tmp_path / "input.json"
    input_path.write_text(json.dumps(_packet()))
    output = tmp_path / "out"

    class Router:
        def generate(self, episode):
            return _result()

    monkeypatch.setattr("scripts.run_free_enrichment_benchmark._build_router", lambda route: Router())
    assert main([str(input_path), str(output), "--route", "glm-5.3", "--run"]) == 0
    report = json.loads((output / "benchmark-report.json").read_text())
    assert report["completed_video_ids"] == ["one"]
    assert report["model_metrics"]["cost_usd"] == 0.0
    assert len(list((output / "results").glob("*.json"))) == 1


def test_all_failed_runs_produce_a_safe_nonzero_report(tmp_path, monkeypatch):
    input_path = tmp_path / "input.json"
    input_path.write_text(json.dumps(_packet()))
    output = tmp_path / "out"

    class Router:
        def generate(self, episode):
            raise FreeUnavailable("free_provider_capacity", retry_seconds=60, transient=True)

    monkeypatch.setattr("scripts.run_free_enrichment_benchmark._build_router", lambda route: Router())
    assert main([str(input_path), str(output), "--route", "glm-5.3", "--run"]) == 1
    report = json.loads((output / "benchmark-report.json").read_text())
    assert report["completed_video_ids"] == []
    assert report["errors"] == [
        {
            "error_type": "FreeUnavailable",
            "halt": True,
            "reason": "free_provider_capacity",
            "route": "glm-5.3",
            "video_id": "one",
        }
    ]
    assert report["model_metrics"]["episodes_completed"] == 0


def test_golden_gate_failure_returns_nonzero(tmp_path, monkeypatch):
    input_path = tmp_path / "input.json"
    input_path.write_text(json.dumps(_packet()))
    golden_path = tmp_path / "golden.json"
    golden_path.write_text(
        json.dumps(
            {
                "schema_version": "1",
                "episodes": [
                    {
                        "video_id": "one",
                        "duration_ms": 1_200_000,
                        "subjects": ["Different subject"],
                        "chapters": [{"start_ms": 0, "title": "Different chapter", "evidence_start_ms": 0}],
                    }
                ],
            }
        )
    )

    class Router:
        def generate(self, episode):
            return _result()

    monkeypatch.setattr("scripts.run_free_enrichment_benchmark._build_router", lambda route: Router())
    assert (
        main([str(input_path), str(tmp_path / "out"), "--route", "glm-5.3", "--run", "--golden-set", str(golden_path)])
        == 1
    )


def test_resume_does_not_reissue_validated_windows_and_pairs_saved_deepseek(tmp_path, monkeypatch):
    from app.archive.free_providers import ROUTES
    from app.archive.openrouter_enrichment import PROMPT_VERSION

    packet = _packet()
    source = tmp_path / "input.json"
    source.write_text(json.dumps(packet))
    prior = tmp_path / "prior"
    prior.mkdir()
    result = _result().model_copy(update={"model": ROUTES["glm-5.3"], "prompt_version": PROMPT_VERSION})
    (prior / "one.json").write_text(json.dumps({**result.as_dict(), "model": "deepseek/deepseek-v4-pro"}))
    calls = []

    class Router:
        def generate(self, episode):
            calls.append(episode.video_id)
            return result

    monkeypatch.setattr("scripts.run_free_enrichment_benchmark._build_router", lambda route: Router())
    output = tmp_path / "results"
    cmd = [str(source), str(output), "--route", "glm-5.3", "--run", "--deepseek-dir", str(prior)]
    assert main(cmd) == main([*cmd, "--resume"]) == 0
    assert len(calls) == 1
    assert (output / "blind-review.md").exists()
    assert json.loads((output / "benchmark-report.json").read_text())["deepseek_metrics"]["episodes_completed"] == 1
    packet["episodes"][0]["title"] = "Changed"
    source.write_text(json.dumps(packet))
    assert main([*cmd, "--resume"]) == 0
    assert len(calls) == 2


def test_plan_can_isolate_the_failed_half_without_recursive_retries(tmp_path, monkeypatch):
    packet = _packet()
    recording = packet["episodes"][0]
    recording["duration_ms"] = 29012000
    recording["blocks"] = [
        dict(block_index=i, start_ms=i * 10000, end_ms=min(29012000, (i + 1) * 10000), text="Union vote.")
        for i in range(2902)
    ]
    source = tmp_path / "input.json"
    source.write_text(json.dumps(packet))
    out = tmp_path / "test"
    args = [str(source), str(out), "--video-id", "one", "--route", "glm-4.7-flash", "--window", "4", "--half", "first"]
    assert main(args) == 0
    plan = json.loads((out / "benchmark-plan.json").read_text())
    assert plan["interval"] == {"start_ms": 5119765, "end_ms": 5973059}
    assert plan["estimated_quota"]["requests"] == plan["estimated_quota"]["max_requests_with_splits"] == 2

    from app.archive.openrouter_enrichment import OpenRouterResponseValidationError

    calls = []

    class Router:
        diagnostics = [{"stage": "chapters", "finish_reason": "length", "reasoning_tokens": None}]

        def generate(self, part):
            calls.append(part.duration_ms)
            raise OpenRouterResponseValidationError(
                "empty",
                provider="test",
                prompt_tokens=10,
                completion_tokens=8000,
                cost_usd=0,
                elapsed_seconds=1,
                failure_details={"free_output": "output_exhausted"},
            )

    monkeypatch.setattr("scripts.run_free_enrichment_benchmark._build_router", lambda route: Router())
    args[1] = str(tmp_path / "run")
    assert main([*args, "--run"]) == 1
    assert calls == [853294]
    report = json.loads((tmp_path / "run" / "benchmark-report.json").read_text())
    assert report["request_diagnostics"]["one"] == Router.diagnostics
    assert report["completed_video_ids"] == []
