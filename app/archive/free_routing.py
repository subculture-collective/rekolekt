"""Route bounded archive windows without crossing into paid inference."""

from __future__ import annotations

import hashlib
import time
from typing import Any, NamedTuple

from sqlalchemy import text

from ..db import session_scope
from .enrichment_runner import EpisodeInput
from .free_providers import ROUTES, FreeUnavailable, generate_free_window, units_for_tokens
from .openrouter_enrichment import PROMPT_VERSION, OpenRouterEpisodeResult, OpenRouterResponseValidationError

FREE_MODEL = "free-v1"
REVIEW_MODELS = {"gpt-oss-120b", "glm-4.7-flash"}


class ReviewUsage(NamedTuple):
    prompt_tokens: int
    completion_tokens: int


def enabled_routes(config: Any) -> list[str]:
    routes = [key.strip() for key in config.ARCHIVE_FREE_ROUTES.split(",") if key.strip()]
    if not routes or len(set(routes)) != len(routes) or set(routes) - ROUTES.keys():
        raise ValueError("ARCHIVE_FREE_ROUTES must list distinct supported free models")
    return routes


def chapter_routes(config: Any) -> list[str]:
    routes = enabled_routes(config)
    review = [r.strip() for r in getattr(config, "ARCHIVE_FREE_REVIEW_ROUTES", "").split(",") if r.strip()]
    if set(review) - REVIEW_MODELS:
        raise ValueError("Review routes must be gpt-oss-120b or glm-4.7-flash")
    if len(set(review)) != len(review) or not set(review) < set(routes):
        raise ValueError("ARCHIVE_FREE_REVIEW_ROUTES must leave at least one approved chapter model")
    return [r for r in routes if r not in review]


def validate_free_config(config: Any) -> None:
    chapter_routes(config)
    if config.ARCHIVE_ENRICHMENT_MODEL != FREE_MODEL or config.ARCHIVE_ENRICHMENT_AUTO_APPROVE:
        raise ValueError("Free enrichment requires model free-v1 and automatic approval disabled")
    routes = enabled_routes(config)
    if "glm-5.3" in routes and not config.OPENROUTER_API_KEY.strip():
        raise ValueError("Free GLM-5.3 requires OPENROUTER_API_KEY")
    if any(route != "glm-5.3" for route in routes) and not (
        config.ARCHIVE_FREE_CLOUDFLARE_ACCOUNT_ID.strip()
        and config.ARCHIVE_FREE_CLOUDFLARE_API_TOKEN.strip()
        and config.ARCHIVE_FREE_CLOUDFLARE_FREE_PLAN
    ):
        raise ValueError("Workers AI requires a confirmed free plan, account ID and API token")


def _reserve(config: Any, route: str, units: int, video_id: str | None) -> int:
    provider = "openrouter" if route == "glm-5.3" else "cloudflare"
    limit = (
        config.ARCHIVE_FREE_OPENROUTER_REQUESTS if provider == "openrouter" else config.ARCHIVE_FREE_CLOUDFLARE_NEURONS
    )
    with session_scope() as db:
        # Benchmarks and queued work share the same budget across all models.
        db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": f"archive-free:{provider}"})
        row = (
            db.execute(
                text("""
            WITH clock AS (SELECT statement_timestamp() AS ts),
            budget AS (SELECT ts, date_trunc('day', ts, 'UTC') AS midnight FROM clock)
            SELECT extract(epoch FROM (midnight + interval '24 hours' - ts)) AS reset,
              (SELECT coalesce(sum(units),0) FROM archive_free_requests
                WHERE provider=:provider AND started_at >= midnight) AS used,
              (SELECT count(*) FROM archive_free_requests
                WHERE provider=:provider AND started_at > ts - interval '1 minute') AS rpm,
              (SELECT extract(epoch FROM max(available_at)-ts) FROM archive_free_requests
                WHERE route=:route AND available_at > ts) AS cooldown
            FROM budget
        """),
                dict(route=route, provider=provider),
            )
            .mappings()
            .one()
        )
        if row["cooldown"]:
            raise FreeUnavailable("free_provider_cooldown", retry_seconds=int(row["cooldown"]) + 1, transient=True)
        if units > limit:
            raise FreeUnavailable("window_exceeds_daily_limit", retry_seconds=86400, transient=False)
        if units + row["used"] > limit:
            raise FreeUnavailable("daily_limit", retry_seconds=int(row["reset"]) + 1, transient=True)
        if provider == "openrouter" and row["rpm"] >= 20:
            raise FreeUnavailable("minute_limit", retry_seconds=60, transient=True)
        return int(
            db.execute(
                text("""
            INSERT INTO archive_free_requests(provider,route,units,status,video_id,benchmark)
            VALUES (:provider,:route,:units,'reserved',:video_id,:benchmark) RETURNING id
        """),
                dict(provider=provider, route=route, units=units, video_id=video_id, benchmark=video_id is None),
            ).scalar_one()
        )


def _finish(
    request_id: int,
    started: float,
    *,
    result: OpenRouterEpisodeResult | ReviewUsage | None = None,
    route: str,
    fingerprint: str | None = None,
    error: Exception | None = None,
) -> None:
    units = None
    if result and result.prompt_tokens > 0 and result.completion_tokens > 0:
        units = units_for_tokens(route, result.prompt_tokens, result.completion_tokens)
    delay = error.retry_seconds if isinstance(error, FreeUnavailable) else None
    reason = error.reason if isinstance(error, FreeUnavailable) else "validation_failed" if error else None
    details = getattr(error, "failure_details", {})
    if details.get("free_output"):
        reason = details["free_output"]
    if details.get("billing_guard"):
        reason = "billing_guard"
    with session_scope() as db:
        db.execute(
            text("""
            UPDATE archive_free_requests SET status=:status, reason=:reason,
              units=coalesce(:units, units), elapsed_seconds=:elapsed,
              available_at=clock_timestamp()+make_interval(secs=>:delay),
              fingerprint=:fingerprint,result=CAST(:result AS jsonb)
            WHERE id=:id
        """),
            dict(
                status="completed" if result else "failed",
                reason=reason,
                units=units,
                elapsed=time.monotonic() - started,
                delay=delay,
                id=request_id,
                fingerprint=fingerprint,
                result=(
                    result.model_dump_json() if isinstance(result, OpenRouterEpisodeResult) and fingerprint else None
                ),
            ),
        )


def clear_windows(db: Any, video_id: str) -> None:
    db.execute(
        text("""UPDATE archive_free_requests SET result=NULL, fingerprint=NULL
                       WHERE video_id=:id AND fingerprint IS NOT NULL"""),
        {"id": video_id},
    )


class FreeRouter:
    """One router per recording. Retry another provider only before selecting a model."""

    def __init__(self, config: Any, routes: list[str], *, benchmark: bool = False):
        if not routes or set(routes) - set(enabled_routes(config)):
            raise ValueError("Free inference requires explicitly allowed routes")
        self.config = config
        self.routes = routes
        self.benchmark = benchmark
        self.route: str | None = None

    def generate(self, episode: EpisodeInput) -> OpenRouterEpisodeResult:
        video_id = None if self.benchmark else episode.video_id
        fingerprint = None
        if video_id:
            fingerprint = hashlib.sha256((PROMPT_VERSION + "\n" + episode.model_dump_json()).encode()).hexdigest()
            with session_scope() as db:
                cached = (
                    db.execute(
                        text("""
                    SELECT route,result,reason FROM archive_free_requests
                    WHERE video_id=:id AND fingerprint=:key
                      AND (result IS NOT NULL OR reason='output_exhausted')
                      AND route=ANY(:routes) AND started_at>now()-interval '7 days'
                    ORDER BY started_at DESC LIMIT 1
                """),
                        dict(id=video_id, key=fingerprint, routes=[self.route] if self.route else self.routes),
                    )
                    .mappings()
                    .first()
                )
            if cached:
                self.route = cached["route"]
                if cached["reason"] == "output_exhausted":
                    # Resume the halves after a quota wait without paying for the parent again.
                    raise OpenRouterResponseValidationError(
                        "previous window exhausted its output limit",
                        provider=cached["route"],
                        prompt_tokens=0,
                        completion_tokens=0,
                        elapsed_seconds=0,
                        cost_usd=0,
                        failure_details={"free_output": "output_exhausted"},
                    )
                return OpenRouterEpisodeResult.model_validate(cached["result"])

        request_id = None

        def reserve(route: str, units: int) -> None:
            nonlocal request_id
            request_id = _reserve(self.config, route, units, video_id)

        unavailable = []
        for route in ([self.route] if self.route else self.routes):
            request_id = None
            started = time.monotonic()
            try:
                result = generate_free_window(episode, route=route, config=self.config, reserve=reserve)
            except Exception as exc:
                if request_id is not None:
                    exhausted = getattr(exc, "failure_details", {}).get("free_output") == "output_exhausted"
                    if exhausted:
                        self.route = route
                    _finish(request_id, started, route=route, error=exc, fingerprint=fingerprint if exhausted else None)
                if not isinstance(exc, FreeUnavailable) or not exc.transient:
                    raise
                unavailable.append(exc)
                continue
            if request_id is None:
                raise RuntimeError("Missing free inference reservation")
            _finish(request_id, started, route=route, result=result, fingerprint=fingerprint)
            self.route = route
            return result
        raise min(unavailable, key=lambda exc: (not exc.transient, exc.retry_seconds))
