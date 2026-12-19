"""Zero-price enrichment transports with explicit, per-route safeguards.

This module deliberately does not select a route or fall back to a paid model.
The queue owns that policy and reserves capacity immediately before every
request through the callback supplied to :func:`generate_free_window`.
"""

from __future__ import annotations

import json
import math
import re
import time
from collections.abc import Callable
from typing import Any
from urllib import error, request

from .enrichment_runner import EpisodeInput
from .openrouter_enrichment import (
    OPENROUTER_CHAT_URL,
    OpenRouterEpisodeResult,
    OpenRouterResponseValidationError,
    _parse_response,
    build_openrouter_episode_request,
)

# These are intentionally route names rather than general model configuration.
# Adding a model requires an explicit review of its price, data policy, and API
# compatibility before it can be dispatched by the enrichment queue.
ROUTES: dict[str, str] = {
    "glm-5.3": "z-ai/glm-5.3:free",
    "qwen3.8-27b": "@cf/qwen/qwen3.8-27b",
    "gpt-oss-120b": "@cf/openai/gpt-oss-120b",
    "glm-4.7-flash": "@cf/zai-org/glm-4.7-flash",
}

CLOUDFLARE_CHAT_URL = "https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1/chat/completions"

# Published Workers AI neuron rates. We reserve a conservative upper bound from
# raw UTF-8 bytes, so a multi-byte or unusual tokenizer cannot exceed the
# application-side capacity gate. Output is capped by the request at 8,000.
_CLOUDFLARE_NEURONS_PER_MILLION: dict[str, tuple[int, int]] = {
    "qwen3.8-27b": (40_909, 290_909),
    "gpt-oss-120b": (31_818, 68_182),
    "glm-4.7-flash": (5_500, 36_400),
}
_CLOUDFLARE_ACCOUNT_ID = re.compile(r"^[0-9a-f]{32}$", re.IGNORECASE)


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        return None


class FreeUnavailable(RuntimeError):  # noqa: N818 - public queue contract
    """A provider state that is safe to retry only after the stated cooldown."""

    def __init__(self, reason: str, *, retry_seconds: int, transient: bool) -> None:
        super().__init__(reason)
        self.reason = reason
        self.retry_seconds = retry_seconds
        self.transient = transient


def _value(config: Any, name: str) -> str:
    return str(getattr(config, name, "") or "").strip()


def _retry_after(headers: Any, default: int) -> int:
    value = headers.get("Retry-After") if headers is not None else None
    try:
        return max(1, min(86_400, int(str(value))))
    except (TypeError, ValueError):
        return default


def units_for_tokens(route: str, prompt_tokens: int, completion_tokens: int) -> int:
    """Return the route capacity consumed by reported token usage.

    The caller may reserve a deliberately larger amount before I/O and settle
    the difference after a successful response. OpenRouter's free route is
    counted by request, while Workers AI reports neuron consumption.
    """
    if route == "glm-5.3":
        return 1
    if route not in _CLOUDFLARE_NEURONS_PER_MILLION:
        raise ValueError(f"unknown free provider route: {route}")
    input_rate, output_rate = _CLOUDFLARE_NEURONS_PER_MILLION[route]
    return max(1, math.ceil((max(0, prompt_tokens) * input_rate + max(0, completion_tokens) * output_rate) / 1_000_000))


def _reservation_units(route: str, body: dict[str, Any]) -> int:
    if route == "glm-5.3":
        return 1
    # A serialized request is an upper bound on prompt tokens: a token cannot
    # consume less than one UTF-8 byte. This includes prompts and transcript.
    input_upper_bound = len(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    return units_for_tokens(route, input_upper_bound, int(body["max_tokens"]))


def _request_body(episode: EpisodeInput, route: str) -> dict[str, Any]:
    body = build_openrouter_episode_request(episode, model=ROUTES[route], allow_provider_fallbacks=False)
    if route == "glm-5.3":
        body["provider"]["only"] = ["Decart"]
        body["provider"]["max_price"] = {"prompt": 0, "completion": 0}
        body["plugins"] = []
        return body
    # Workers AI has an OpenAI-compatible chat endpoint. Provider routing and
    # OpenRouter accounting fields are not part of that API.
    body.pop("provider", None)
    body.pop("usage", None)
    body.pop("reasoning", None)
    body["reasoning_effort"] = "low"
    return body


def _open_without_redirect(req: request.Request, *, timeout: float):
    return request.build_opener(_NoRedirect()).open(req, timeout=timeout)


def _read_json(req: request.Request, *, timeout: float) -> dict[str, Any]:
    try:
        with _open_without_redirect(req, timeout=timeout) as response:
            raw = response.read()
    except error.HTTPError as exc:
        status = int(exc.code)
        if status in {408, 409, 425, 429, 500, 502, 503, 504}:
            raise FreeUnavailable(
                "free_provider_capacity" if status == 429 else "free_provider_unavailable",
                retry_seconds=_retry_after(exc.headers, 3600 if status == 429 else 300),
                transient=True,
            ) from exc
        raise FreeUnavailable("free_provider_rejected_request", retry_seconds=86_400, transient=False) from exc
    except (error.URLError, TimeoutError) as exc:
        raise FreeUnavailable("free_provider_unavailable", retry_seconds=300, transient=True) from exc
    try:
        payload = json.loads(raw)
    except (TypeError, json.JSONDecodeError) as exc:
        raise FreeUnavailable("free_provider_invalid_response", retry_seconds=300, transient=True) from exc
    if not isinstance(payload, dict):
        raise FreeUnavailable("free_provider_invalid_response", retry_seconds=300, transient=True)
    return payload


def _endpoint(route: str, config: Any) -> tuple[str, dict[str, str]]:
    if route == "glm-5.3":
        api_key = _value(config, "OPENROUTER_API_KEY")
        if not api_key:
            raise FreeUnavailable("free_provider_not_configured", retry_seconds=86_400, transient=False)
        return OPENROUTER_CHAT_URL, {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    if not bool(getattr(config, "ARCHIVE_FREE_CLOUDFLARE_FREE_PLAN", False)):
        raise FreeUnavailable("cloudflare_free_plan_not_enabled", retry_seconds=86_400, transient=False)
    account_id = _value(config, "ARCHIVE_FREE_CLOUDFLARE_ACCOUNT_ID")
    api_token = _value(config, "ARCHIVE_FREE_CLOUDFLARE_API_TOKEN")
    if not account_id or not api_token:
        raise FreeUnavailable("free_provider_not_configured", retry_seconds=86_400, transient=False)
    if not _CLOUDFLARE_ACCOUNT_ID.fullmatch(account_id):
        raise FreeUnavailable("free_provider_invalid_configuration", retry_seconds=86_400, transient=False)
    return CLOUDFLARE_CHAT_URL.format(account_id=account_id), {
        "Authorization": f"Bearer {api_token}",
        "Content-Type": "application/json",
    }


def generate_free_json(
    episode: EpisodeInput,
    *,
    route: str,
    config: Any,
    reserve: Callable[[str, int], None],
    body: dict[str, Any],
) -> tuple[dict[str, Any], float]:
    """Send a strictly bounded free request and return its safe JSON envelope.

    Callers provide the schema-bound body. This shared transport owns credential
    validation, no-redirect delivery, capacity reservation and zero-cost checks.
    """
    if route not in ROUTES or body.get("model") != ROUTES[route]:
        raise FreeUnavailable("free_provider_unknown_route", retry_seconds=86_400, transient=False)
    if route == "glm-5.3" and body.get("provider", {}).get("max_price") != {"prompt": 0, "completion": 0}:
        raise ValueError("OpenRouter free requests must set zero price limits")
    timeout = float(getattr(config, "ARCHIVE_ENRICHMENT_TIMEOUT_SECONDS", 300.0))
    url, headers = _endpoint(route, config)
    serialized_body = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    reserve(route, _reservation_units(route, body))
    started = time.monotonic()
    req = request.Request(url, data=serialized_body, headers=headers, method="POST")
    payload = _read_json(req, timeout=timeout)
    # Workers AI reports tokens, not dollar cost. Only the explicitly
    # confirmed Free plan can use this adapter. OpenRouter must report zero.
    provider = "Decart" if route == "glm-5.3" else "Cloudflare Workers AI"
    metrics = payload.get("usage")
    usage = metrics if isinstance(metrics, dict) else {}
    raw_cost = usage.get("cost", None if route == "glm-5.3" else 0)
    valid_cost = type(raw_cost) in (int, float) and math.isfinite(raw_cost) and raw_cost >= 0
    cost = float(raw_cost) if valid_cost else 0.0
    tokens = [usage.get(name) for name in ("prompt_tokens", "completion_tokens")]
    valid_counts = all(type(value) is int and value > 0 for value in tokens)
    if cost != 0 or not valid_cost or not valid_counts:
        raise OpenRouterResponseValidationError(
            "free provider reported non-zero spend" if cost else "free provider usage could not be verified",
            provider=provider,
            prompt_tokens=int(usage["prompt_tokens"]) if valid_counts else 0,
            completion_tokens=int(usage["completion_tokens"]) if valid_counts else 0,
            cost_usd=cost,
            elapsed_seconds=time.monotonic() - started,
            failure_details={"usage_reported": bool(cost), "transient": False, "billing_guard": True},
        )
    payload["provider"] = provider
    return payload, time.monotonic() - started


def generate_free_window(
    episode: EpisodeInput,
    *,
    route: str,
    config: Any,
    reserve: Callable[[str, int], None],
) -> OpenRouterEpisodeResult:
    """Generate one validated enrichment window using an explicitly free route.

    ``reserve`` must atomically consume the requested capacity or raise before
    network I/O. This keeps queue limits authoritative across concurrent workers.
    """
    body = _request_body(episode, route)
    payload, elapsed = generate_free_json(episode, route=route, config=config, reserve=reserve, body=body)
    try:
        return _parse_response(
            payload,
            episode,
            model=ROUTES[route],
            elapsed=elapsed,
            defer_category_sustained_validation=True,
        )
    except OpenRouterResponseValidationError as exc:
        # Only a verified zero-cost answer can be a recording-local failure.
        # Leave provider errors and malformed response envelopes untouched.
        if exc.failure_details or payload.get("error") is not None or exc.cost_usd:
            raise
        choices = payload.get("choices")
        choice = choices[0] if isinstance(choices, list) and choices else None
        if (
            not isinstance(choice, dict)
            or choice.get("finish_reason") not in (None, "stop", "length")
            or choice.get("error") is not None
        ):
            raise
        message = choice.get("message")
        if isinstance(message, dict) and "content" in message and not message.get("refusal"):
            exhausted = exc.completion_tokens >= body["max_tokens"] or choice.get("finish_reason") == "length"
            exc.failure_details = {"free_output": "output_exhausted" if exhausted else "invalid_output"}
        raise


__all__ = [
    "CLOUDFLARE_CHAT_URL",
    "FreeUnavailable",
    "ROUTES",
    "generate_free_json",
    "generate_free_window",
    "units_for_tokens",
]
