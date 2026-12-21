"""Route bounded archive windows without crossing into paid inference."""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any, NamedTuple

from sqlalchemy import text

from ..db import session_scope
from .enrichment_runner import EpisodeInput
from .free_providers import (
    FLASH,
    FLASH_PROMPT,
    ROUTES,
    ChapterPass,
    FreeUnavailable,
    generate_free_window,
    units_for_tokens,
)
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
            INSERT INTO archive_free_requests(provider,route,units,status,video_id,benchmark,diagnostics)
            VALUES (:provider,:route,:units,'reserved',:video_id,:benchmark,NULL) RETURNING id
        """),
                dict(provider=provider, route=route, units=units, video_id=video_id, benchmark=video_id is None),
            ).scalar_one()
        )


def _finish(
    request_id: int,
    started: float,
    *,
    result: OpenRouterEpisodeResult | ChapterPass | ReviewUsage | None = None,
    diagnostics: dict[str, Any] | None = None,
    route: str,
    fingerprint: str | None = None,
    error: Exception | None = None,
) -> None:
    units = None
    # Settle the reservation to what the provider reported using. A failed answer
    # still used its tokens, but not the whole reserved upper bound.
    usage = result or error
    prompt_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
    completion_tokens = int(getattr(usage, "completion_tokens", 0) or 0)
    if prompt_tokens > 0 and completion_tokens > 0:
        units = units_for_tokens(route, prompt_tokens, completion_tokens)
    elif isinstance(error, FreeUnavailable) and error.reason == "free_provider_capacity" and route != "glm-5.3":
        # Workers AI refused the request with 429 before running it. The column
        # requires a positive value, so keep the smallest one.
        units = 1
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
              fingerprint=:fingerprint,result=CAST(:result AS jsonb),diagnostics=CAST(:diagnostics AS jsonb)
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
                diagnostics=json.dumps(diagnostics) if diagnostics else None,
                result=(
                    result.model_dump_json()
                    if isinstance(result, (OpenRouterEpisodeResult, ChapterPass)) and fingerprint
                    else None
                ),
            ),
        )


def clear_windows(db: Any, video_id: str) -> None:
    db.execute(
        text("""UPDATE archive_free_requests SET result=NULL, fingerprint=NULL
                       WHERE video_id=:id AND fingerprint IS NOT NULL"""),
        {"id": video_id},
    )


def window_key(episode: EpisodeInput, route: str, *, partial: bool = False) -> str:
    # Unmodified routes can still use work saved before the staged prompt.
    version = PROMPT_VERSION
    if route == FLASH:
        # Prior chapters are identical. Label results and split decisions used the old thinking mode.
        stage = "chapters" if partial else "window/labels-no-thinking"
        version += f"/{FLASH_PROMPT}/{stage}"
    key = version + "\n" + episode.model_dump_json()
    return hashlib.sha256(key.encode()).hexdigest()


class FreeRouter:
    """One router per recording. Retry another provider only before selecting a model."""

    def __init__(self, config: Any, routes: list[str], *, benchmark: bool = False):
        if not routes or set(routes) - set(enabled_routes(config)):
            raise ValueError("Free inference requires explicitly allowed routes")
        self.config = config
        self.routes = routes
        self.benchmark = benchmark
        self.diagnostics: list[dict[str, Any]] = []
        self.route: str | None = None

    def generate(self, episode: EpisodeInput) -> OpenRouterEpisodeResult:
        video_id = None if self.benchmark else episode.video_id
        chapters = None
        routes = [self.route] if self.route else self.routes
        if video_id:
            keys = [window_key(episode, r) for r in routes]
            partial_key = window_key(episode, FLASH, partial=True)
            if FLASH in routes:
                keys.append(partial_key)
                routes = [*routes, FLASH]
            with session_scope() as db:
                cached = (
                    db.execute(
                        text("""
                    SELECT route,result,reason,fingerprint FROM archive_free_requests
                    WHERE video_id=:id AND (route,fingerprint) IN (
                          SELECT * FROM unnest(CAST(:routes AS text[]),CAST(:keys AS text[]))
                      )
                      AND ((status='completed' AND result IS NOT NULL)
                        OR (status='failed' AND reason='output_exhausted'))
                      AND NOT benchmark AND started_at>now()-interval '7 days'
                    ORDER BY started_at DESC,id DESC LIMIT 1
                """),
                        dict(id=video_id, keys=keys, routes=routes),
                    )
                    .mappings()
                    .first()
                )
            if cached:
                self.route = cached["route"]
                if cached["reason"] == "output_exhausted":
                    raise OpenRouterResponseValidationError(
                        "previous window exhausted its output limit",
                        provider=cached["route"],
                        prompt_tokens=0,
                        completion_tokens=0,
                        elapsed_seconds=0,
                        cost_usd=0,
                        failure_details={"free_output": "output_exhausted"},
                    )
                # Reused work consumed quota in the original run, not this one.
                zero = {"prompt_tokens": 0, "completion_tokens": 0, "elapsed_seconds": 0.0}
                if cached["fingerprint"] == partial_key:
                    chapters = ChapterPass.model_validate(cached["result"]).model_copy(update=zero)
                else:
                    prior = OpenRouterEpisodeResult.model_validate(cached["result"])
                    if (
                        prior.cost_usd != 0
                        or prior.video_id != video_id
                        or prior.model != ROUTES[cached["route"]]
                        or prior.prompt_version != PROMPT_VERSION
                    ):
                        raise ValueError("inconsistent free window cache")
                    return prior.model_copy(update=zero)

        unavailable = []
        for route in ([self.route] if self.route else self.routes):
            try:
                result = self._request(episode, route, chapters)
            except FreeUnavailable as exc:
                if self.route or not exc.transient:
                    raise
                unavailable.append(exc)
                continue
            if isinstance(result, ChapterPass):
                chapters = result
                try:
                    result = self._request(episode, route, chapters)
                except (OpenRouterResponseValidationError, FreeUnavailable) as exc:
                    exc.prompt_tokens += chapters.prompt_tokens
                    exc.completion_tokens += chapters.completion_tokens
                    exc.elapsed_seconds += chapters.elapsed_seconds
                    raise
            if not isinstance(result, OpenRouterEpisodeResult):
                raise RuntimeError("missing grounded label pass")
            if chapters:
                result = result.model_copy(
                    update={
                        "prompt_tokens": result.prompt_tokens + chapters.prompt_tokens,
                        "completion_tokens": result.completion_tokens + chapters.completion_tokens,
                        "elapsed_seconds": result.elapsed_seconds + chapters.elapsed_seconds,
                    }
                )
            return result
        raise min(unavailable, key=lambda exc: (not exc.transient, exc.retry_seconds))

    def _request(
        self, episode: EpisodeInput, route: str, chapters: ChapterPass | None
    ) -> OpenRouterEpisodeResult | ChapterPass:
        video_id = None if self.benchmark else episode.video_id
        request_id = None
        diagnostics: dict[str, Any] = {}

        def reserve(route: str, units: int) -> None:
            nonlocal request_id
            request_id = _reserve(self.config, route, units, video_id)
            if self.benchmark:
                self.diagnostics.append(diagnostics)

        started = time.monotonic()
        try:
            result = generate_free_window(
                episode, route=route, config=self.config, reserve=reserve, chapters=chapters, diagnostics=diagnostics
            )
        except Exception as exc:
            if request_id is not None:
                rejected = getattr(exc, "failure_details", {}).get("free_output")
                exhausted = rejected == "output_exhausted"
                if rejected:
                    # Retry a rejected window's halves on the same model.
                    self.route = route
                _finish(
                    request_id,
                    started,
                    route=route,
                    error=exc,
                    diagnostics=diagnostics,
                    fingerprint=window_key(episode, route) if exhausted and video_id else None,
                )
                if isinstance(exc, OpenRouterResponseValidationError):
                    exc.free_request_id = request_id
            raise
        if request_id is None:
            raise RuntimeError("Missing free inference reservation")
        fingerprint = window_key(episode, route, partial=isinstance(result, ChapterPass)) if video_id else None
        _finish(request_id, started, route=route, result=result, fingerprint=fingerprint, diagnostics=diagnostics)
        self.route = route
        return result
