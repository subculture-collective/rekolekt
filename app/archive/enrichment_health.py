"""Rolling usage shared by the queue guardrails and the read-only admin dashboard."""

from dataclasses import dataclass
from typing import Any

from sqlalchemy import text

from .enrichment_queue import HANDLED_QUALITY_ERRORS
from .openrouter_enrichment import PROMPT_VERSION


@dataclass(frozen=True)
class QueueGuardrailSnapshot:
    attempts_24h: int
    recorded_cost_usd_24h: float
    recent_finished: int
    recent_failures: int
    reserved_cost_usd_24h: float = 0.0

    def as_dict(self) -> dict[str, int | float]:
        return {
            "attempts_24h": self.attempts_24h,
            "recorded_cost_usd_24h": round(self.recorded_cost_usd_24h, 6),
            "recent_finished": self.recent_finished,
            "recent_failures": self.recent_failures,
            "reserved_cost_usd_24h": round(self.reserved_cost_usd_24h, 6),
        }


def load_queue_guardrail_snapshot(
    db: Any, model: str, failure_window: int, *, continuous: bool = False
) -> QueueGuardrailSnapshot:
    row = (
        db.execute(
            text("""
            WITH attempts_24h AS (
                SELECT status, metrics, started_at, error, video_id, prompt_version
                FROM archive_extraction_runs
                WHERE model_name = :model
                  AND NOT (model_name='free-v1' AND coalesce(metrics ? 'deferred_seconds', false))
                  AND started_at >= now() - interval '24 hours'
            ),
            recent_finished AS (
                SELECT status
                FROM attempts_24h
                WHERE status IN ('completed', 'failed')
                  AND NOT ((:continuous AND status='failed' AND error=ANY(:quality_errors)
                    AND EXISTS (SELECT 1 FROM archive_enrichment_jobs j
                        WHERE j.video_id=attempts_24h.video_id AND j.model=:model
                          AND j.prompt=attempts_24h.prompt_version AND j.attempts>0
                          AND j.status IN ('retry','parked','running','completed'))) IS TRUE)
                  AND started_at >= COALESCE((SELECT max(created_at) FROM archive_enrichment_recoveries
                    WHERE model=:model AND prompt=:prompt),'-infinity'::timestamptz)
                  AND NOT ((status='failed' AND error='enrichment window contains no transcript blocks'
                    AND metrics->'input_preflight_reconciliation'->>'reason'='empty_balanced_window'
                    AND metrics->'input_preflight_reconciliation'->>'version'='1'
                    AND NOT (metrics ?| ARRAY['provider','cost_usd','prompt_tokens','completion_tokens'])) IS TRUE)
                ORDER BY started_at DESC
                LIMIT :failure_window
            )
            SELECT
                (SELECT COUNT(*) FROM attempts_24h) AS attempts_24h,
                (SELECT COALESCE(SUM(
                    CASE
                        WHEN jsonb_typeof(metrics -> 'cost_usd') = 'number'
                        THEN (metrics ->> 'cost_usd')::numeric
                        ELSE 0
                    END
                ), 0) FROM attempts_24h) AS recorded_cost_usd_24h,
                (SELECT COALESCE(SUM(CASE
                        WHEN jsonb_typeof(metrics -> 'cost_reservation_usd') = 'number'
                        THEN (metrics ->> 'cost_reservation_usd')::numeric
                        ELSE 0
                    END
                ), 0) FROM attempts_24h) AS reserved_cost_usd_24h,
                (SELECT COUNT(*) FROM recent_finished) AS recent_finished,
                (SELECT COUNT(*) FROM recent_finished WHERE status = 'failed') AS recent_failures
        """),
            {
                "model": model,
                "prompt": PROMPT_VERSION,
                "failure_window": failure_window,
                "continuous": continuous,
                "quality_errors": list(HANDLED_QUALITY_ERRORS),
            },
        )
        .mappings()
        .one()
    )
    return QueueGuardrailSnapshot(
        attempts_24h=int(row["attempts_24h"]),
        recorded_cost_usd_24h=float(row["recorded_cost_usd_24h"]),
        recent_finished=int(row["recent_finished"]),
        recent_failures=int(row["recent_failures"]),
        reserved_cost_usd_24h=float(row["reserved_cost_usd_24h"]),
    )
