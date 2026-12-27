"""Advisory, evidence-bounded editorial checks for free enrichment output."""

from __future__ import annotations

import json
import time
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .enrichment_runner import EpisodeInput
from .free_providers import ROUTES, FreeUnavailable, generate_free_json
from .free_routing import REVIEW_MODELS, ReviewUsage, _finish, _reserve
from .openrouter_enrichment import OpenRouterEpisodeResult, OpenRouterResponseValidationError

_ENTITY_KINDS = ("person", "organization", "event", "place", "game", "media", "issue")


class _Entity(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    label_index: int = Field(ge=0)
    kind: Literal["person", "organization", "event", "place", "game", "media", "issue"]


class _Alias(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    label_index: int = Field(ge=0)
    canonical_index: int = Field(ge=0)


class _Review(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    entities: list[_Entity] = Field(max_length=24)
    aliases: list[_Alias] = Field(max_length=24)
    flagged_chapters: list[int] = Field(max_length=40)


def _routes(config: Any) -> list[str]:
    allowed = {
        item.strip() for item in str(getattr(config, "ARCHIVE_FREE_ROUTES", "") or "").split(",") if item.strip()
    }
    selected = [
        item.strip() for item in str(getattr(config, "ARCHIVE_FREE_REVIEW_ROUTES", "") or "").split(",") if item.strip()
    ]
    if len(selected) != len(set(selected)) or set(selected) - allowed or set(selected) - ROUTES.keys():
        return []
    return [route for route in selected if route in REVIEW_MODELS]


def _inputs(episode: EpisodeInput, result: OpenRouterEpisodeResult) -> tuple[list[str], list[dict[str, Any]]]:
    labels = list(dict.fromkeys([*result.candidate.subjects, *result.candidate.keywords]))[:36]
    block_by_index = {block.block_index: block for block in episode.blocks}
    chapters = []
    for index, chapter in enumerate(result.candidate.chapters):
        snippets = [
            block_by_index[item].text[:360] for item in chapter.evidence_block_indexes if item in block_by_index
        ]
        chapters.append({"index": index, "title": chapter.title, "evidence": snippets[:3]})
    return labels, chapters


def _body(route: str, labels: list[str], chapters: list[dict[str, Any]]) -> dict[str, Any]:
    schema = {
        "type": "object",
        "properties": {
            "entities": {
                "type": "array",
                "maxItems": 24,
                "items": {
                    "type": "object",
                    "properties": {
                        "label_index": {"type": "integer", "minimum": 0, "maximum": max(0, len(labels) - 1)},
                        "kind": {"type": "string", "enum": list(_ENTITY_KINDS)},
                    },
                    "required": ["label_index", "kind"],
                    "additionalProperties": False,
                },
            },
            "aliases": {
                "type": "array",
                "maxItems": 24,
                "items": {
                    "type": "object",
                    "properties": {
                        "label_index": {"type": "integer", "minimum": 0, "maximum": max(0, len(labels) - 1)},
                        "canonical_index": {"type": "integer", "minimum": 0, "maximum": max(0, len(labels) - 1)},
                    },
                    "required": ["label_index", "canonical_index"],
                    "additionalProperties": False,
                },
            },
            "flagged_chapters": {
                "type": "array",
                "maxItems": 40,
                "items": {"type": "integer", "minimum": 0, "maximum": max(0, len(chapters) - 1)},
            },
        },
        "required": ["entities", "aliases", "flagged_chapters"],
        "additionalProperties": False,
    }
    return {
        "model": ROUTES[route],
        "messages": [
            {
                "role": "system",
                "content": "You are an archive editor performing an advisory evidence check. Use only the indexed labels and chapter evidence provided. Do not create terms, alter titles, or infer an entity from absent evidence. Classify only clear entities. Suggest an alias only when two provided labels are clearly variants of the same entity. Flag a chapter only when its title or labels lack direct support in its indexed evidence. Return only strict JSON.",
            },
            {
                "role": "user",
                "content": json.dumps(
                    {"labels": labels, "chapters": chapters}, ensure_ascii=False, separators=(",", ":")
                ),
            },
        ],
        "temperature": 0,
        "max_tokens": 1_200,
        "stream": False,
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "archive_editorial_review", "strict": True, "schema": schema},
        },
    }


def _content(payload: dict[str, Any]) -> str:
    try:
        content = payload["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ValueError("missing review content") from exc
    if not isinstance(content, str) or not content.strip():
        raise ValueError("empty review content")
    return content


def review_episode(episode: EpisodeInput, result: OpenRouterEpisodeResult, config: Any) -> dict[str, Any]:
    """Return advisory, JSON-safe review metrics and never persist editorial data."""
    routes = _routes(config)
    labels, chapters = _inputs(episode, result)
    if not routes or not labels or not chapters:
        return {}
    for route in routes:
        request_id = None
        started = time.monotonic()

        def reserve(selected_route: str, units: int) -> None:
            nonlocal request_id
            request_id = _reserve(config, selected_route, units, episode.video_id)

        try:
            payload, _ = generate_free_json(
                episode, route=route, config=config, reserve=reserve, body=_body(route, labels, chapters)
            )
            review = _Review.model_validate_json(_content(payload))
            if (
                any(item.label_index >= len(labels) for item in review.entities)
                or any(
                    item.label_index >= len(labels) or item.canonical_index >= len(labels) for item in review.aliases
                )
                or any(not 0 <= index < len(chapters) for index in review.flagged_chapters)
            ):
                raise ValueError("review index outside input")
            accounting = ReviewUsage(
                prompt_tokens=int(payload.get("usage", {}).get("prompt_tokens") or 0),
                completion_tokens=int(payload.get("usage", {}).get("completion_tokens") or 0),
            )
            if request_id is not None:
                _finish(request_id, started, route=route, result=accounting)
            return {
                "route": route,
                "entities": [{"label": labels[item.label_index], "kind": item.kind} for item in review.entities],
                "aliases": [
                    {"label": labels[item.label_index], "canonical": labels[item.canonical_index]}
                    for item in review.aliases
                    if item.label_index != item.canonical_index
                ],
                "flagged_chapters": sorted(set(review.flagged_chapters)),
            }
        except OpenRouterResponseValidationError as exc:
            if request_id is not None:
                _finish(request_id, started, route=route, error=exc)
            raise
        except (FreeUnavailable, ValidationError, ValueError) as exc:
            if request_id is not None:
                _finish(request_id, started, route=route, error=exc)
            continue
    return {}


__all__ = ["review_episode"]
