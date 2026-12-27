import json
from types import SimpleNamespace
from urllib import error

import pytest

from app.archive.enrichment_runner import EpisodeInput, TranscriptBlockInput
from app.archive.free_providers import ROUTES, FreeUnavailable, generate_free_window, units_for_tokens
from app.archive.openrouter_enrichment import OpenRouterResponseValidationError


def _episode():
    return EpisodeInput(
        video_id="video-1",
        duration_ms=120_000,
        blocks=[TranscriptBlockInput(block_index=0, start_ms=0, end_ms=120_000, text="A union vote is discussed.")],
    )


def _payload(cost=0.0):
    return {
        "provider": "Decart",
        "choices": [
            {
                "message": {
                    "content": json.dumps(
                        {
                            "subjects": ["Union vote"],
                            "keywords": ["union vote"],
                            "categories": [],
                            "chapters": [
                                {
                                    "start_ms": 0,
                                    "title": "Discussion of the Union Vote",
                                    "summary": "The speakers discuss an upcoming union vote.",
                                    "evidence_block_indexes": [0],
                                }
                            ],
                        }
                    )
                }
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "cost": cost},
    }


class _Response:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def read(self):
        return json.dumps(self.payload).encode()


def _config(**overrides):
    values = {
        "OPENROUTER_API_KEY": "key",
        "ARCHIVE_ENRICHMENT_TIMEOUT_SECONDS": 10,
        "ARCHIVE_FREE_CLOUDFLARE_FREE_PLAN": True,
        "ARCHIVE_FREE_CLOUDFLARE_ACCOUNT_ID": "a" * 32,
        "ARCHIVE_FREE_CLOUDFLARE_API_TOKEN": "token",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_routes_are_pinned_to_reviewed_zero_price_models():
    assert ROUTES == {
        "glm-5.3": "z-ai/glm-5.3:free",
        "qwen3.8-27b": "@cf/qwen/qwen3.8-27b",
        "gpt-oss-120b": "@cf/openai/gpt-oss-120b",
        "glm-4.7-flash": "@cf/zai-org/glm-4.7-flash",
    }
    assert units_for_tokens("glm-5.3", 999_999, 999_999) == 1
    assert units_for_tokens("gpt-oss-120b", 1_000_000, 1_000_000) == 100_000


def test_glm_uses_only_decart_strict_free_request(monkeypatch):
    seen, reservations = {}, []

    def send(req, timeout):
        seen["url"], seen["body"], seen["headers"] = req.full_url, json.loads(req.data), req.headers
        return _Response(_payload())

    monkeypatch.setattr("app.archive.free_providers._open_without_redirect", lambda req, timeout: send(req, timeout))
    result = generate_free_window(
        _episode(), route="glm-5.3", config=_config(), reserve=lambda route, units: reservations.append((route, units))
    )
    assert result.cost_usd == 0
    assert reservations == [("glm-5.3", 1)]
    assert seen["url"] == "https://openrouter.ai/api/v1/chat/completions"
    assert seen["body"]["provider"] == {
        "allow_fallbacks": False,
        "data_collection": "deny",
        "require_parameters": True,
        "only": ["Decart"],
        "max_price": {"prompt": 0, "completion": 0},
    }
    assert seen["body"]["plugins"] == []
    assert "chat_template_kwargs" not in seen["body"]


def test_cloudflare_uses_compatible_endpoint_and_zero_cost(monkeypatch):
    seen, reservations = {}, []

    def send(req, timeout):
        seen["url"], seen["body"] = req.full_url, json.loads(req.data)
        return _Response(_payload())

    monkeypatch.setattr("app.archive.free_providers._open_without_redirect", lambda req, timeout: send(req, timeout))
    result = generate_free_window(
        _episode(),
        route="qwen3.8-27b",
        config=_config(),
        reserve=lambda route, units: reservations.append((route, units)),
    )
    assert result.provider == "Cloudflare Workers AI"
    assert result.cost_usd == 0
    assert reservations[0][0] == "qwen3.8-27b" and reservations[0][1] > 0
    assert seen["url"].endswith("/accounts/" + "a" * 32 + "/ai/v1/chat/completions")
    assert "provider" not in seen["body"] and "usage" not in seen["body"]
    assert "reasoning" not in seen["body"]
    assert seen["body"]["reasoning_effort"] == "low"
    assert "chat_template_kwargs" not in seen["body"]


def test_nonzero_reported_free_cost_is_preserved_as_a_billing_failure(monkeypatch):
    monkeypatch.setattr(
        "app.archive.free_providers._open_without_redirect", lambda *_args, **_kwargs: _Response(_payload(cost=99))
    )
    with pytest.raises(OpenRouterResponseValidationError, match="non-zero spend") as raised:
        generate_free_window(_episode(), route="qwen3.8-27b", config=_config(), reserve=lambda *_args: None)
    assert raised.value.cost_usd == 99


def test_never_calls_network_without_explicit_cloudflare_free_plan(monkeypatch):
    monkeypatch.setattr("app.archive.free_providers._open_without_redirect", lambda *_args: pytest.fail("network"))
    with pytest.raises(FreeUnavailable, match="cloudflare_free_plan_not_enabled") as raised:
        generate_free_window(
            _episode(),
            route="qwen3.8-27b",
            config=_config(ARCHIVE_FREE_CLOUDFLARE_FREE_PLAN=False),
            reserve=lambda *_args: pytest.fail("reserve"),
        )
    assert raised.value.retry_seconds == 86_400
    assert raised.value.transient is False


def test_capacity_error_is_sanitized_and_retryable(monkeypatch):
    def send(*_args, **_kwargs):
        raise error.HTTPError("https://provider.invalid", 429, "private error", {"Retry-After": "90"}, None)

    monkeypatch.setattr("app.archive.free_providers._open_without_redirect", lambda req, timeout: send(req, timeout))
    with pytest.raises(FreeUnavailable, match="free_provider_capacity") as raised:
        generate_free_window(_episode(), route="glm-5.3", config=_config(), reserve=lambda *_args: None)
    assert raised.value.retry_seconds == 90
    assert raised.value.transient is True


@pytest.mark.parametrize(
    "route,usage",
    [
        ("glm-5.3", {"prompt_tokens": 10, "completion_tokens": 5}),
        ("qwen3.8-27b", None),
        ("glm-4.7-flash", {"prompt_tokens": -1, "completion_tokens": 5}),
        ("gpt-oss-120b", {"prompt_tokens": 10, "completion_tokens": True}),
    ],
)
def test_missing_or_unverifiable_usage_stops_processing(route, usage, monkeypatch):
    payload = _payload()
    payload["usage"] = usage
    monkeypatch.setattr("app.archive.free_providers._open_without_redirect", lambda *args, **kwargs: _Response(payload))
    with pytest.raises(OpenRouterResponseValidationError, match="could not be verified") as failure:
        generate_free_window(_episode(), route=route, config=_config(), reserve=lambda *args: None)
    assert failure.value.failure_details["billing_guard"] is True


@pytest.mark.parametrize("reported,expected", [(None, None), (True, None), (-2, None), (7, None), (0, 0), (3, 3)])
def test_free_diagnostics_only_report_verified_counts(reported, expected):
    from app.archive.free_providers import _diagnostics

    payload = _payload()
    payload["usage"]["completion_tokens_details"] = {"reasoning_tokens": reported}
    choice = payload["choices"][0]
    choice["finish_reason"] = "untrusted text"
    choice["message"]["reasoning"] = "untrusted text"
    metrics = _diagnostics(payload)
    assert metrics["reasoning_tokens"] == expected
    assert metrics["finish_reason"] is None and metrics["has_reasoning_field"]
    assert "untrusted" not in str(metrics)
