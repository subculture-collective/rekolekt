#!/usr/bin/env python3
"""Run a bounded, explicit free-provider enrichment benchmark."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.archive.enrichment_preflight import FREE_WINDOW_MS
from app.archive.enrichment_runner import EnrichmentInput, EpisodeInput
from app.archive.enrichment_service import validate_generated_candidates
from app.archive.free_providers import ROUTES, _request_body, _reservation_units, request_stages
from app.archive.free_routing import FreeRouter, window_key
from app.archive.labeling.benchmark import GoldenSet, PredictionSet, evaluate_benchmark
from app.archive.openrouter_enrichment import (
    MAX_WINDOW_SPLITS,
    PROMPT_VERSION,
    OpenRouterEpisodeResult,
    OpenRouterResponseValidationError,
    _balanced_episode_windows,
    generate_hierarchical_openrouter_enrichment,
    retry_halves,
)
from app.settings import settings
from scripts.run_topic_enrichment_bakeoff import _build_blind_review, _model_metrics, _result_from_dict

DEEPSEEK = "deepseek/deepseek-v4-pro"


def _write(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _build_router(route: str) -> FreeRouter:
    return FreeRouter(settings, routes=[route], benchmark=True)


def _fingerprint(episode: EpisodeInput) -> str:
    return hashlib.sha256((PROMPT_VERSION + "\n" + episode.model_dump_json()).encode()).hexdigest()


def _artifact_path(output: Path, episode: EpisodeInput) -> Path:
    # IDs originate outside this command. Never make them filesystem paths.
    return output / "results" / f"{hashlib.sha256(episode.video_id.encode()).hexdigest()}.json"


def _quota_estimate(route: str, episodes: list[EpisodeInput], *, allow_splits: bool = True) -> dict[str, int | str]:
    units = 0
    requests = 0
    extra_requests = extra_units = 0

    def descendants(window: EpisodeInput, splits: int) -> list[EpisodeInput]:
        halves = [half for _, half in retry_halves(window)] if splits else []
        return halves + [part for half in halves for part in descendants(half, splits - 1)]

    for episode in episodes:
        for _offset, window in _balanced_episode_windows(episode, FREE_WINDOW_MS):
            retries = descendants(window, MAX_WINDOW_SPLITS if allow_splits else 0)
            for stage in request_stages(route):
                units += _reservation_units(route, _request_body(window, route, stage))
                requests += 1
                for part in retries:
                    extra_units += _reservation_units(route, _request_body(part, route, stage))
                    extra_requests += 1
    return {
        "provider": "openrouter" if route == "glm-5.3" else "cloudflare",
        "model": ROUTES[route],
        "requests": requests,
        "units": units,
        "max_requests_with_splits": requests + extra_requests,
        "max_units_with_splits": units + extra_units,
    }


def _episodes(packet: EnrichmentInput, ids: list[str], limit: int) -> list[EpisodeInput]:
    by_id = {episode.video_id: episode for episode in packet.episodes}
    if ids:
        missing = sorted(set(ids) - set(by_id))
        if missing:
            raise ValueError(f"unknown requested video IDs: {missing}")
        return [by_id[video_id] for video_id in dict.fromkeys(ids)][:limit]
    return packet.episodes[:limit]


def _error(exc: Exception) -> dict[str, str | bool]:
    from app.archive.free_providers import FreeUnavailable

    current: BaseException | None = exc
    while current:
        if isinstance(current, FreeUnavailable):
            return {
                "error_type": type(current).__name__,
                "reason": current.reason[:80],
                "halt": True,
            }
        if isinstance(current, OpenRouterResponseValidationError) and (
            current.cost_usd > 0 or current.failure_details.get("billing_guard")
        ):
            return {"error_type": type(current).__name__, "reason": "billing_guard", "halt": True}
        if isinstance(current, OpenRouterResponseValidationError) and current.failure_details.get("provider_rejected"):
            return {"error_type": type(current).__name__, "reason": "provider_rejected", "halt": True}
        current = current.__cause__
    return {"error_type": type(exc).__name__, "reason": "generation_failed", "halt": False}


def _execute(route: str, episodes: list[EpisodeInput], output: Path, resume: bool, *, allow_splits: bool = True):
    diagnostics: dict[str, list[dict[str, Any]]] = {}
    results: list[OpenRouterEpisodeResult] = []
    errors: list[dict[str, Any]] = []
    for episode in episodes:
        path = _artifact_path(output, episode)
        fingerprint = _fingerprint(episode)
        try:
            router = _build_router(route)
            diagnostics[episode.video_id] = getattr(router, "diagnostics", [])
            cache = output / "windows" / route

            def generate(
                window: EpisodeInput, router: FreeRouter = router, cache: Path = cache
            ) -> OpenRouterEpisodeResult:
                key = cache / f"{window_key(window, route)}.json"
                if resume and key.exists():
                    prior = OpenRouterEpisodeResult.model_validate_json(key.read_bytes())
                    if (
                        prior.video_id == window.video_id
                        and prior.model == ROUTES[route]
                        and prior.prompt_version == PROMPT_VERSION
                        and prior.cost_usd == 0
                    ):
                        return prior
                candidate = router.generate(window)
                cache.mkdir(mode=0o700, parents=True, exist_ok=True)
                _write(key, candidate.model_dump(mode="json"))
                return candidate

            result = generate_hierarchical_openrouter_enrichment(
                episode,
                generate_window=generate,
                max_window_ms=FREE_WINDOW_MS,
                allow_splits=allow_splits,
            )
            validate_generated_candidates(
                episode, result, settings.model_copy(update={"ARCHIVE_ENRICHMENT_PROVIDER": "free"})
            )
        except Exception as exc:
            record = {"video_id": episode.video_id, "route": route, **_error(exc)}
            errors.append(record)
            if record["halt"]:
                break
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        _write(
            path,
            {
                "fingerprint": fingerprint,
                "route": route,
                "model": result.model,
                "prompt_version": PROMPT_VERSION,
                "result": result.as_dict(),
            },
        )
        results.append(result)
    return results, errors, diagnostics


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Benchmark one opt-in free enrichment route without archive writes.")
    parser.add_argument("input", type=Path)
    parser.add_argument("output_dir", type=Path)
    parser.add_argument("--route", choices=ROUTES, required=True)
    parser.add_argument("--golden-set", type=Path)
    parser.add_argument("--deepseek-dir", type=Path, help="Directory of previously saved DeepSeek bake-off results")
    parser.add_argument("--video-id", action="append", default=[])
    parser.add_argument("--window", type=int, help="Test one numbered window (starting at 1) without splitting again")
    parser.add_argument("--half", choices=("first", "second"), help="Select one retry half of --window")
    parser.add_argument("--max-episodes", type=int, default=3)
    parser.add_argument("--run", action="store_true", help="Allow free-provider requests and quota reservations")
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args(argv)
    if not 1 <= args.max_episodes <= 30:
        parser.error("--max-episodes must be between 1 and 30")
    if args.output_dir.exists() and not args.resume:
        parser.error("output directory already exists; use --resume or choose a new directory")
    packet = EnrichmentInput.model_validate(json.loads(args.input.read_text(encoding="utf-8")))
    episodes = _episodes(packet, args.video_id, args.max_episodes)
    if not episodes:
        parser.error("the selected input contains no episodes")
    interval = None
    if args.half and args.window is None:
        parser.error("--half requires --window")
    if args.window is not None:
        if len(args.video_id) != 1 or args.golden_set or args.deepseek_dir:
            parser.error("--window requires one --video-id and cannot compare against complete recordings")
        windows = _balanced_episode_windows(episodes[0], FREE_WINDOW_MS)
        if not 1 <= args.window <= len(windows):
            parser.error("window outside recording")
        offset, part = windows[args.window - 1]
        if args.half:
            halves = retry_halves(part)
            if not halves:
                parser.error("window does not have two smaller retry halves")
            start, part = halves[0 if args.half == "first" else 1]
            offset += start
        episodes = [part]
        interval = {"start_ms": offset, "end_ms": offset + part.duration_ms}
        if args.output_dir.exists():
            parser.error("use a fresh output directory for an isolated window")
    args.output_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    baseline = {}
    if args.deepseek_dir:
        selected = {e.video_id for e in episodes}
        for path in args.deepseek_dir.glob("*.json"):
            row = json.loads(path.read_text(encoding="utf-8"))
            if row.get("video_id") in selected and row.get("model") == DEEPSEEK:
                item = _result_from_dict(row)
                baseline[item.video_id] = item
        if set(baseline) != selected:
            parser.error("DeepSeek results must cover every selected video")

    manifest = {
        "schema_version": "1",
        "run": args.run,
        "route": args.route,
        "input": str(args.input),
        "selected_video_ids": [episode.video_id for episode in episodes],
        "guarantees": {
            "archive_content_writes": False,
            "publication": False,
            "paid_fallback": False,
            "provider_requests": args.run,
            "quota_reservations": args.run,
        },
        "interval": interval,
        "estimated_quota": _quota_estimate(args.route, episodes, allow_splits=interval is None),
    }
    if not args.run:
        _write(args.output_dir / "benchmark-plan.json", manifest)
        print(json.dumps(manifest, sort_keys=True))
        return 0
    results, errors, diagnostics = _execute(
        args.route, episodes, args.output_dir, args.resume, allow_splits=interval is None
    )
    report: dict[str, Any] = {
        **manifest,
        "errors": errors,
        "request_diagnostics": diagnostics,
        "completed_video_ids": [r.video_id for r in results],
        "model_metrics": _model_metrics(results, {e.video_id: e for e in episodes}),
    }
    if baseline and results:
        matched = [baseline[item.video_id] for item in results]
        report["deepseek_metrics"] = _model_metrics(matched, {e.video_id: e for e in episodes})
        blind = _build_blind_review([DEEPSEEK, args.route], {DEEPSEEK: matched, args.route: results})
        (args.output_dir / "blind-review.md").write_text(blind, encoding="utf-8")
    if args.golden_set:
        golden = GoldenSet.model_validate(json.loads(args.golden_set.read_text(encoding="utf-8")))
        completed = {result.video_id: result for result in results}
        if {item.video_id for item in golden.episodes} != set(completed):
            report["golden_set_error"] = "completed video IDs must exactly match the golden set"
        else:
            predictions = PredictionSet(
                schema_version=packet.schema_version,
                pipeline_version=f"free-{args.route}",
                episodes=[
                    completed[e.video_id].prediction(e.duration_ms) for e in packet.episodes if e.video_id in completed
                ],
            )
            _write(args.output_dir / "predictions.json", predictions.model_dump(mode="json"))
            report["quality"] = evaluate_benchmark(golden, predictions).as_dict()
    _write(args.output_dir / "benchmark-report.json", report)
    print(json.dumps(report, sort_keys=True))
    quality = report.get("quality")
    benchmark_failed = isinstance(quality, dict) and not bool(quality.get("passed"))
    return 1 if errors or report.get("golden_set_error") or benchmark_failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
