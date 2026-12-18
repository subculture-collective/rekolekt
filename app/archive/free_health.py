"""Read-only operator health for the zero-price enrichment routes."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import text

from .free_providers import ROUTES

_PAID_MODEL = "deepseek/deepseek-v4-pro"


def configured_routes(config: Any) -> list[str]:
    """Return stable, de-duplicated route names from the deployment setting."""
    return list(
        dict.fromkeys(
            part.strip() for part in str(getattr(config, "ARCHIVE_FREE_ROUTES", "") or "").split(",") if part.strip()
        )
    )


def _provider(route: str) -> str:
    return "openrouter" if route == "glm-5.3" else "cloudflare"


def _limit(config: Any, provider: str) -> int:
    if provider == "openrouter":
        return int(getattr(config, "ARCHIVE_FREE_OPENROUTER_REQUESTS", 50))
    return int(getattr(config, "ARCHIVE_FREE_CLOUDFLARE_NEURONS", 10_000))


def _status(
    *, enabled: bool, used: int, limit: int, cooldown: datetime | None, now: datetime
) -> tuple[str, str | None]:
    if not enabled:
        return "disabled", "free_inference_disabled"
    if cooldown is not None and cooldown > now:
        return "cooldown", "provider_cooldown"
    if used >= limit:
        return "capacity_exhausted", "daily_quota"
    return "ready", None


def load_free_inference_health(db: Any, config: Any, *, now: datetime | None = None) -> dict[str, Any] | None:
    """Summarize durable route capacity without changing queue state.

    Benchmark requests reserve the same scarce provider capacity and can impose a
    cooldown. They deliberately do not count as production completions, failures,
    latency, or estimated savings.
    """
    routes = configured_routes(config)
    if not routes:
        return None
    selected_providers = sorted({_provider(route) for route in routes})
    rows = (
        db.execute(
            text("""
            SELECT route,
              COALESCE(sum(units) FILTER (WHERE started_at >= date_trunc('day', now(), 'UTC')), 0)::integer AS used,
              max(available_at) FILTER (WHERE status='failed' AND available_at > now()) AS available_at,
              count(*) FILTER (WHERE NOT benchmark AND status='completed' AND started_at >= now() - interval '24 hours')::integer AS completed,
              count(*) FILTER (WHERE NOT benchmark AND status='failed' AND started_at >= now() - interval '24 hours')::integer AS failed,
              avg(elapsed_seconds) FILTER (WHERE NOT benchmark AND status='completed' AND started_at >= now() - interval '24 hours') AS avg_seconds
            FROM archive_free_requests
            WHERE provider = ANY(CAST(:providers AS text[])) AND (started_at >= now()-interval '24 hours' OR available_at > now())
            GROUP BY route
            """),
            {"providers": selected_providers},
        )
        .mappings()
        .all()
    )
    by_route = {str(row["route"]): dict(row) for row in rows}
    now = now or datetime.now().astimezone()
    enabled = (
        bool(getattr(config, "ARCHIVE_ENRICHMENT_ENABLED", False))
        and getattr(config, "ARCHIVE_ENRICHMENT_PROVIDER", "") == "free"
    )
    used_by_provider: dict[str, int] = {}
    for route, record in by_route.items():
        provider = _provider(route)
        used_by_provider[provider] = used_by_provider.get(provider, 0) + int(record.get("used") or 0)
    completed = dict(db.execute(text("""
        SELECT metrics->>'model', count(DISTINCT video_id)
        FROM archive_extraction_runs
        WHERE model_name='free-v1' AND status='completed' AND finished_at>=now()-interval '24 hours'
        GROUP BY metrics->>'model'
    """)).all())
    providers = []
    for route in routes:
        provider = _provider(route)
        record = by_route.get(route, {})
        limit = _limit(config, provider)
        # Cloudflare's free allocation is shared by all its model routes.
        # OpenRouter's free-model request allowance is shared in the same way.
        used = used_by_provider.get(provider, 0)
        cooldown = record.get("available_at")
        status, reason = _status(enabled=enabled, used=used, limit=limit, cooldown=cooldown, now=now)
        if route not in ROUTES:
            status, reason = "unavailable", "unknown_route"
        providers.append(
            {
                "route": route,
                "provider": provider,
                "model": ROUTES.get(route, "unknown"),
                "status": status,
                "reason": reason,
                "available_at": cooldown,
                "unit": "requests" if provider == "openrouter" else "neurons",
                "limit": limit,
                "used": used,
                "recordings": completed.get(ROUTES.get(route), 0),
                "completed": int(record.get("completed") or 0),
                "failed": int(record.get("failed") or 0),
                "avg_seconds": float(record["avg_seconds"]) if record.get("avg_seconds") is not None else None,
            }
        )
    failures = [
        dict(row)
        for row in db.execute(
            text("""
                SELECT video_id::text, route, coalesce(reason, 'free_provider_failure') AS reason
                FROM archive_free_requests
                WHERE route = ANY(CAST(:routes AS text[]))
                  AND NOT benchmark AND status='failed' AND video_id IS NOT NULL
                  AND started_at >= now() - interval '24 hours'
                ORDER BY started_at DESC LIMIT 10
                """),
            {"routes": routes},
        ).mappings()
    ]
    active = db.execute(
        text("""
            SELECT route FROM archive_free_requests
            WHERE route = ANY(CAST(:routes AS text[])) AND NOT benchmark AND status='completed'
            ORDER BY started_at DESC, id DESC LIMIT 1
            """),
        {"routes": routes},
    ).scalar_one_or_none()
    savings = db.execute(
        text("""
            WITH paid AS (
              SELECT (metrics->>'cost_usd')::numeric AS cost
              FROM archive_extraction_runs
              WHERE model_name=:paid_model AND status='completed'
                AND jsonb_typeof(metrics->'cost_usd')='number'
              ORDER BY finished_at DESC NULLS LAST LIMIT 100
            ), completed_videos AS (
              SELECT count(DISTINCT video_id) AS count
              FROM archive_extraction_runs
              WHERE model_name='free-v1' AND status='completed' AND video_id IS NOT NULL
                AND finished_at >= now() - interval '24 hours'
            )
            SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY cost) * (SELECT count FROM completed_videos)
            FROM paid
            """),
        {"paid_model": _PAID_MODEL},
    ).scalar_one()
    reviews = [{**row["review"], "video_id": str(row["video_id"]), "title": row["title"]} for row in db.execute(text("""
            SELECT v.id AS video_id, coalesce(nullif(v.title,''),'Untitled recording') AS title,
                r.metrics->'editorial_review' AS review
            FROM archive_extraction_runs r JOIN videos v ON v.id=r.video_id
            WHERE r.model_name='free-v1' AND r.status='completed'
              AND r.metrics ? 'editorial_review'
              AND EXISTS (SELECT FROM archive_video_chapters c WHERE c.run_id=r.id AND c.status='candidate')
            ORDER BY r.finished_at DESC LIMIT 10
        """)).mappings()]
    return {
        "reviews": reviews,
        "enabled": enabled,
        "active_route": str(active) if active else None,
        "providers": providers,
        "estimated_savings_usd": round(float(savings), 6) if savings is not None else None,
        "failures": failures,
    }


__all__ = ["configured_routes", "load_free_inference_health"]
