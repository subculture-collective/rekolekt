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
