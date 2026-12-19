from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from typing import Any, Callable

from sqlalchemy import text

from app.settings import settings

from .enrichment_exporter import export_enrichment_input
from .enrichment_preflight import enrichment_window_ms, validate_enrichment_input
from .enrichment_queue import OWNER_LOCK
from .enrichment_runner import EpisodeInput
from .free_providers import ROUTES, FreeUnavailable
from .free_routing import FREE_MODEL, FreeRouter, chapter_routes, clear_windows, validate_free_config
from .labeling.normalization import folded_term_spans, folded_terms, slugify_label
from .labeling.quality import assess_label_quality
from .labeling.repository import (
    create_extraction_run,
    finish_extraction_run,
    insert_assignment,
    resolve_existing_label,
    upsert_label_candidate,
)
from .openrouter_enrichment import (
    CATEGORY_LABELS,
    PROMPT_VERSION,
    OpenRouterEpisodeResult,
    OpenRouterResponseValidationError,
    generate_hierarchical_openrouter_enrichment,
    generate_openrouter_episode_enrichment,
)


@dataclass(frozen=True)
class EnrichmentPersistenceDependencies:
    upsert_label: Callable[..., str] = upsert_label_candidate
    insert_assignment: Callable[..., str] = insert_assignment
    resolve_label: Callable[..., dict[str, Any] | None] = resolve_existing_label


@dataclass(frozen=True)
class EnrichmentRuntimeDependencies:
    export_input: Callable[..., Any] = export_enrichment_input
    create_run: Callable[..., str] = create_extraction_run
    finish_run: Callable[..., None] = finish_extraction_run
    generate_episode: Callable[[EpisodeInput, Any], OpenRouterEpisodeResult] | None = None
    persist_candidates: Callable[..., dict[str, Any]] | None = None


def validate_generated_candidates(episode: EpisodeInput, result: OpenRouterEpisodeResult, config: Any) -> None:
    """Acceptance is a transaction gate, not an optional wrapper audit."""
    if result.evidence_overlap_violations:
        raise RuntimeError("archive enrichment chapter evidence does not overlap its chapter")
    # Zero categories is valid: the prompt asks for an empty list when no
    # controlled category fits, and the taxonomy has no catch-all.
    chapters = result.candidate.chapters
    starts = [chapter.start_ms for chapter in chapters]
    windows = max(1, math.ceil(episode.duration_ms / enrichment_window_ms(config)))
    # Every window must have been generated, and the chapters must tile the
    # episode from zero. Window seams need not be chapter starts: a topic that
    # continues across a seam is merged into one chapter.
    if result.window_count != windows or not starts or starts[0] != 0 or starts != sorted(set(starts)):
        raise RuntimeError("archive enrichment quality gate: incomplete chapter coverage")
    blocks = {block.block_index: block for block in episode.blocks}
    for index, chapter in enumerate(chapters):
        end = starts[index + 1] if index + 1 < len(starts) else episode.duration_ms
        citations = chapter.evidence_block_indexes
        if not 0 <= chapter.start_ms < end <= episode.duration_ms or not citations:
            raise RuntimeError("archive enrichment quality gate: invalid chapter interval or evidence")
        if any(citation not in blocks for citation in citations) or not any(
            blocks[citation].end_ms > chapter.start_ms and blocks[citation].start_ms < end for citation in citations
        ):
            raise RuntimeError("archive enrichment quality gate: unsupported chapter evidence")
    if not math.isfinite(result.cost_usd) or result.cost_usd < 0:
        raise RuntimeError("archive enrichment quality gate: invalid measured cost")


def require_pristine_video(db: Any, video_id: str) -> None:
    # The chapter-review API also locks this video row. Recheck under that lock
    # after HTTP generation, so a review action during a paid request wins.
    db.execute(text("SELECT id FROM videos WHERE id=:video_id FOR UPDATE"), {"video_id": video_id})
    conflict = db.execute(
        text("""
        SELECT EXISTS (SELECT 1 FROM archive_video_chapters WHERE video_id=:video_id)
            OR EXISTS (SELECT 1 FROM archive_label_assignments WHERE video_id=:video_id AND source='llm')
            OR EXISTS (SELECT 1 FROM archive_chapter_feedback f WHERE video_id=:video_id
                AND NOT EXISTS (SELECT 1 FROM archive_enrichment_maintenance_rows m
                    WHERE m.table_name='archive_chapter_feedback' AND m.row_id=f.id::text))
    """),
        {"video_id": video_id},
    ).scalar_one()
    if conflict:
        raise ValueError("video is no longer pristine; existing review work is protected")


def validate_stored_candidates(db: Any, video_id: str, run_id: str, metrics: dict[str, Any]) -> None:
    stored = (
        db.execute(
            text("""
        SELECT
          (SELECT count(*) FROM archive_video_chapters WHERE video_id=:video AND run_id=:run) chapters,
          (SELECT count(*) FROM archive_label_assignments WHERE video_id=:video AND run_id=:run) assignments,
          (SELECT count(DISTINCT label_id) FROM archive_label_assignments WHERE video_id=:video AND run_id=:run) labels,
          (SELECT count(*) FROM archive_label_assignments WHERE video_id=:video AND run_id=:run
            AND evidence->0->>'extractor'='llm_category'
            AND (component_scores->>'controlled_taxonomy')::numeric=1) categories,
          (SELECT count(*) FROM archive_label_assignments a
            JOIN archive_video_chapters c ON c.id=a.chapter_id AND c.video_id=a.video_id AND c.run_id=a.run_id
            WHERE a.video_id=:video AND a.run_id=:run AND a.unit_type='chapter'
              AND c.start_ms<=a.start_ms AND a.start_ms<a.end_ms AND a.end_ms<=c.end_ms) chapter_assignments,
          NOT EXISTS (SELECT 1 FROM archive_video_chapters WHERE video_id=:video AND run_id=:run
                       AND (status<>'candidate' OR source<>'automatic'))
          AND NOT EXISTS (SELECT 1 FROM archive_label_assignments WHERE video_id=:video AND run_id=:run
                       AND (status<>'candidate' OR source<>'llm' OR publish_tier<>'bronze')) review_only
    """),
            {"video": video_id, "run": run_id},
        )
        .mappings()
        .one()
    )
    counts = ("chapters", "assignments", "labels", "categories", "chapter_assignments")
    if not stored["review_only"] or any(stored[key] != metrics.get(key, 0) for key in counts):
        raise RuntimeError("archive enrichment quality gate: stored candidates do not match generation metrics")


_LABEL_STOPWORDS = {"a", "an", "and", "for", "from", "in", "of", "on", "the", "to", "with"}


# Free models copy passing remarks as search phrases. One or two mentions do not
# make a new topic; attaching a recording to a published topic needs no minimum.
FREE_NEW_TOPIC_MENTIONS = 3
_EXPLICIT_TERM = re.compile(r"asshole|bitch|cocksuck|cunt|dicksuck|fuck|pussy|shit|slut|whore", re.IGNORECASE)


def _unestablished_topic(label: str, existing: dict[str, Any] | None, mentions: int) -> bool:
    """Return whether free-model output should not introduce or grow this topic."""
    if existing is not None and existing["status"] != "candidate":
        return False  # Published topics are established; refused ones are dropped later.
    return mentions < FREE_NEW_TOPIC_MENTIONS or bool(_EXPLICIT_TERM.search(label))


def _phrase_excerpt(value: str, phrase: list[str]) -> str | None:
    if not phrase:
        return None
    spans = folded_term_spans(value)
    terms = [term for term, _, _ in spans]
    for index, term in enumerate(terms):
        if term == phrase[0] and terms[index : index + len(phrase)] == phrase:
            match_start = spans[index][1]
            match_end = spans[index + len(phrase) - 1][2]
            if match_end - match_start > 140:
                continue
            start = max(0, match_start - 180)
            end = min(len(value), match_end + 180)
            return value[start:end].strip()
    return None


def _grounded_label_evidence(
    label: str,
    episode: EpisodeInput,
    result: OpenRouterEpisodeResult,
) -> list[dict[str, Any]]:
    """Find transcript blocks that contain the normalized phrase in order.

    Search the whole transcript, not only chapter citations. A single-word
    label must appear in at least two blocks, so one passing mention of a
    generic word does not ground it.
    """
    phrase = folded_terms(label)
    significant = [term for term in phrase if term not in _LABEL_STOPWORDS]
    if not significant:
        return []
    supporting = [(block, excerpt) for block in episode.blocks if (excerpt := _phrase_excerpt(block.text, phrase))]
    if len(supporting) < (2 if len(significant) == 1 else 1):
        return []
    return [
        {
            "extractor": "llm",
            "video_id": episode.video_id,
            "block_index": block.block_index,
            "start_ms": block.start_ms,
            "end_ms": block.end_ms,
            "text": excerpt,
            "model": result.model,
            "prompt_version": result.prompt_version,
        }
        for block, excerpt in supporting
    ]


def _assignable_label_id(
    db: Any,
    deps: EnrichmentPersistenceDependencies,
    *,
    label: str,
    kind: str,
    run_id: str,
) -> str | None:
    """Return the label an automatic assignment may use, or None to drop it.

    Approval refuses rejected, merged and unpublished editorial labels. Resolve
    aliases and merges first, so a refused label is skipped instead of rolling
    back the whole paid run. Hidden labels are dropped as well.
    """
    existing = deps.resolve_label(db, label)
    if existing is not None:
        refused = existing["status"] not in {"candidate", "published"} or (
            existing["status"] == "candidate" and existing["source"] != "automatic"
        )
        if refused:
            return None
        if existing["slug"] != slugify_label(label):
            return str(existing["id"])
    return deps.upsert_label(
        db,
        label=label,
        kind=kind,
        aliases=[],
        confidence_score=0.75,
        source="automatic",
        publish_tier="bronze",
        status="candidate",
        run_id=run_id,
    )


def _extract_id(row: Any) -> str:
    if row is None:
        raise RuntimeError("chapter insert did not return an id")
    if hasattr(row, "_mapping") and "id" in row._mapping:
        return str(row._mapping["id"])
    if isinstance(row, dict) and "id" in row:
        return str(row["id"])
    return str(row[0])


def persist_enrichment_candidates(
    db: Any,
    episode: EpisodeInput,
    result: OpenRouterEpisodeResult,
    *,
    run_id: str,
    dependencies: EnrichmentPersistenceDependencies | None = None,
) -> dict[str, Any]:
    """Replace automatic review candidates without touching curated chapters."""
    deps = dependencies or EnrichmentPersistenceDependencies()
    db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:video_id))"),
        {"video_id": episode.video_id},
    )
    db.execute(text("SELECT id FROM videos WHERE id=:video_id FOR UPDATE"), {"video_id": episode.video_id})
    conflicts = db.execute(
        text("""
            SELECT COUNT(*)
            FROM archive_video_chapters
            WHERE video_id = :video_id
              AND (source <> 'automatic' OR status IN ('published', 'hidden', 'rejected'))
            """),
        {"video_id": episode.video_id},
    ).scalar_one()
    if int(conflicts or 0) > 0:
        raise ValueError("video already has curated or moderated chapters")

    db.execute(
        text("""
            DELETE FROM archive_video_chapters
            WHERE video_id = :video_id
              AND source = 'automatic'
              AND status = 'candidate'
            """),
        {"video_id": episode.video_id},
    )
    chapter_ids: list[str] = []
    block_by_index = {block.block_index: block for block in episode.blocks}
    for index, chapter in enumerate(result.candidate.chapters):
        end_ms = (
            result.candidate.chapters[index + 1].start_ms
            if index + 1 < len(result.candidate.chapters)
            else episode.duration_ms
        )
        chapter_evidence = [
            {
                "block_index": block.block_index,
                "start_ms": block.start_ms,
                "end_ms": block.end_ms,
                "text": block.text[:500],
            }
            for block_index in chapter.evidence_block_indexes
            if (block := block_by_index.get(block_index)) is not None
        ]
        chapter_id = _extract_id(
            db.execute(
                text("""
                    INSERT INTO archive_video_chapters (
                        video_id, chapter_index, start_ms, end_ms, title, summary,
                        confidence_score, status, source, run_id, evidence,
                        pipeline_version, model_name, prompt_version, transcript_source,
                        created_at, updated_at
                    ) VALUES (
                        :video_id, :chapter_index, :start_ms, :end_ms, :title, :summary,
                        :confidence_score, :status, :source, :run_id, CAST(:evidence AS jsonb),
                        :pipeline_version, :model_name, :prompt_version, :transcript_source,
                        now(), now()
                    )
                    RETURNING id
                    """),
                {
                    "video_id": episode.video_id,
                    "chapter_index": index,
                    "start_ms": chapter.start_ms,
                    "end_ms": end_ms,
                    "title": chapter.title,
                    "summary": chapter.summary,
                    "confidence_score": 0.75,
                    "status": "candidate",
                    "source": "automatic",
                    "run_id": run_id,
                    "evidence": json.dumps(chapter_evidence),
                    "pipeline_version": f"grounded-episode-enrichment:{result.prompt_version}",
                    "model_name": result.model,
                    "prompt_version": result.prompt_version,
                    "transcript_source": episode.transcript_source,
                },
            ).first()
        )
        chapter_ids.append(chapter_id)

    metrics: dict[str, Any] = {
        "chapters": len(result.candidate.chapters),
        "categories": 0,
        "labels": 0,
        "assignments": 0,
        "skipped_ungrounded_labels": 0,
        "skipped_duplicate_labels": 0,
        "skipped_refused_labels": 0,
        "skipped_low_quality_labels": 0,
        "held_for_review_labels": 0,
        "chapter_assignments": 0,
    }
    assigned_slugs: set[str] = set()
    assigned_ids: set[str] = set()
    for category in result.candidate.categories:
        category_evidence = [
            {
                "extractor": "llm_category",
                "video_id": episode.video_id,
                "block_index": block.block_index,
                "start_ms": block.start_ms,
                "end_ms": block.end_ms,
                "text": block.text[:500],
                "model": result.model,
                "prompt_version": result.prompt_version,
            }
            for block_index in category.evidence_block_indexes
            if (block := block_by_index.get(block_index)) is not None
        ]
        label_id = _assignable_label_id(db, deps, label=CATEGORY_LABELS[category.slug], kind="category", run_id=run_id)
        if label_id is None or label_id in assigned_ids:
            metrics["skipped_refused_labels" if label_id is None else "skipped_duplicate_labels"] += 1
            continue
        deps.insert_assignment(
            db,
            label_id=label_id,
            video_id=episode.video_id,
            unit_type="vod",
            status="candidate",
            publish_tier="bronze",
            confidence_score=0.75,
            evidence=category_evidence,
            source="llm",
            run_id=run_id,
            component_scores={"controlled_taxonomy": 1.0, "llm_grounded": 1.0},
        )
        metrics["categories"] += 1
        metrics["labels"] += 1
        metrics["assignments"] += 1
        assigned_ids.add(label_id)
        assigned_slugs.add(slugify_label(CATEGORY_LABELS[category.slug]))
    subject_count = len(result.candidate.subjects)
    labels = [*result.candidate.subjects, *result.candidate.keywords]
    assigned_phrases: set[tuple[str, ...]] = set()
    free_output = result.model in ROUTES.values()
    filtered_topics: list[str] = []
    for index, label in enumerate(labels):
        slug = slugify_label(label)
        phrase = tuple(folded_terms(label))
        if slug in assigned_slugs or phrase in assigned_phrases:
            # Categories own their assignment identity. Do not even upsert the
            # label: that could demote an automatic category to kind='topic'.
            # Use the repository's slug normalization, not display-string equality.
            metrics["skipped_duplicate_labels"] += 1
            continue
        # Drop noise. Hold a "review" value for an editor only when the policy
        # found a junk or low-information signal; a review caused by the base
        # score or a canonical-name hint alone is kept, since grounding is the
        # accuracy gate for model labels.
        quality = assess_label_quality(label, source="llm")
        if quality.action == "mark_noise":
            metrics["skipped_low_quality_labels"] += 1
            continue
        held = quality.action == "review" and bool(set(quality.reasons) - {"canonical_hint_available"})
        evidence = _grounded_label_evidence(label, episode, result)
        if not evidence:
            metrics["skipped_ungrounded_labels"] += 1
            continue
        if free_output and _unestablished_topic(label, deps.resolve_label(db, label), len(evidence)):
            filtered_topics.append(label)
            continue
        label_id = _assignable_label_id(db, deps, label=label, kind="topic", run_id=run_id)
        if label_id is None or label_id in assigned_ids:
            # Two values can resolve to one label through an alias or merge.
            metrics["skipped_refused_labels" if label_id is None else "skipped_duplicate_labels"] += 1
            continue
        deps.insert_assignment(
            db,
            label_id=label_id,
            video_id=episode.video_id,
            unit_type="vod",
            status="candidate",
            publish_tier="bronze",
            confidence_score=0.75,
            evidence=evidence[:3],
            source="llm",
            run_id=run_id,
            component_scores={"llm_grounded": 1.0, **({"quality_review": 1.0} if held else {})},
        )
        metrics["labels"] += 1
        metrics["assignments"] += 1
        metrics["held_for_review_labels"] += held
        assigned_ids.add(label_id)
        assigned_slugs.add(slug)
        assigned_phrases.add(phrase)
        if index >= subject_count or held:
            continue
        for chapter_index, chapter in enumerate(result.candidate.chapters):
            end_ms = (
                result.candidate.chapters[chapter_index + 1].start_ms
                if chapter_index + 1 < len(chapter_ids)
                else episode.duration_ms
            )
            # A crossing transcript block gives no reliable position on either side.
            chapter_evidence = [
                item for item in evidence if chapter.start_ms <= item["start_ms"] and item["end_ms"] <= end_ms
            ]
            cited = [item for item in chapter_evidence if item["block_index"] in chapter.evidence_block_indexes]
            if not cited or (len(chapter_evidence) < 2 and not _phrase_excerpt(chapter.title, list(phrase))):
                continue
            deps.insert_assignment(
                db,
                label_id=label_id,
                video_id=episode.video_id,
                unit_type="chapter",
                chapter_id=chapter_ids[chapter_index],
                start_ms=cited[0]["start_ms"],
                end_ms=cited[0]["end_ms"],
                status="candidate",
                publish_tier="bronze",
                confidence_score=0.75,
                evidence=(cited + [item for item in chapter_evidence if item not in cited])[:3],
                source="llm",
                run_id=run_id,
                component_scores={"llm_grounded": 1.0, "chapter_topic": 1.0},
            )
            metrics["chapter_assignments"] += 1
            metrics["assignments"] += 1
    if free_output:
        # Keep the names so an editor can audit what the filter removed.
        metrics["filtered_topics"] = filtered_topics
    return metrics


def _generate_configured_episode(episode: EpisodeInput, config: Any) -> OpenRouterEpisodeResult:
    provider = getattr(config, "ARCHIVE_ENRICHMENT_OPENROUTER_PROVIDER_ONLY", "")

    def generate_window(window: EpisodeInput) -> OpenRouterEpisodeResult:
        return generate_openrouter_episode_enrichment(
            window,
            api_key=config.OPENROUTER_API_KEY,
            model=config.ARCHIVE_ENRICHMENT_MODEL,
            timeout_seconds=config.ARCHIVE_ENRICHMENT_TIMEOUT_SECONDS,
            allow_provider_fallbacks=not bool(provider),
            provider_only=[provider] if provider else None,
            defer_category_sustained_validation=True,
        )

    free = getattr(config, "ARCHIVE_ENRICHMENT_PROVIDER", "openrouter") == "free"
    generate = FreeRouter(config, chapter_routes(config)).generate if free else generate_window
    return generate_hierarchical_openrouter_enrichment(
        episode,
        generate_window=generate,
        max_window_ms=enrichment_window_ms(config),
        max_cost_usd=float(config.ARCHIVE_ENRICHMENT_MAX_COST_USD_PER_VIDEO),
    )


def _validate_runtime_config(config: Any) -> None:
    if not config.ARCHIVE_ENRICHMENT_ENABLED:
        raise ValueError("archive enrichment is disabled")
    if config.ARCHIVE_ENRICHMENT_PROVIDER == "free":
        validate_free_config(config)
        if config.ARCHIVE_ENRICHMENT_PUBLISH:
            raise ValueError("model enrichment may only write review candidates")
        return
    if config.ARCHIVE_ENRICHMENT_MODEL == FREE_MODEL:
        raise ValueError("free-v1 requires the free provider")
    if config.ARCHIVE_ENRICHMENT_PROVIDER != "openrouter":
        raise ValueError("archive enrichment provider must be openrouter")
    if config.ARCHIVE_ENRICHMENT_PUBLISH:
        raise ValueError("model enrichment may only write review candidates")
    if not str(config.ARCHIVE_ENRICHMENT_MODEL).strip():
        raise ValueError("archive enrichment model is required")
    if not str(getattr(config, "OPENROUTER_API_KEY", "")).strip():
        raise ValueError("OpenRouter API key is required")


def enrich_video_candidates(
    db: Any,
    video_id: str,
    *,
    config: Any = settings,
    dependencies: EnrichmentRuntimeDependencies | None = None,
) -> dict[str, Any]:
    """Generate and persist review-only enrichment candidates for one video."""
    _validate_runtime_config(config)
    deps = dependencies or EnrichmentRuntimeDependencies()
    generate_episode = deps.generate_episode or _generate_configured_episode
    persist_candidates = deps.persist_candidates or persist_enrichment_candidates
    if dependencies is None:
        owner = db.execute(
            text("SELECT pg_try_advisory_xact_lock(hashtext(:owner))"), {"owner": OWNER_LOCK}
        ).scalar_one()
        running = db.execute(
            text(
                "SELECT EXISTS (SELECT 1 FROM archive_extraction_runs WHERE status='running' AND model_name IS NOT NULL)"
            )
        ).scalar_one()
        if not owner or running:
            raise ValueError("another enrichment owner or extraction run is active")
        require_pristine_video(db, video_id)
    packet = deps.export_input(
        db,
        pipeline_version=f"{config.ARCHIVE_ENRICHMENT_PROVIDER}:{config.ARCHIVE_ENRICHMENT_MODEL}",
        sample_size=1,
        candidate_limit=1,
        video_ids=[video_id],
    )
    if len(packet.episodes) != 1:
        raise ValueError("expected exactly one enrichment episode")
    episode = packet.episodes[0]
    validate_enrichment_input(episode, enrichment_window_ms(config))
    run_id = deps.create_run(
        db,
        scope="video",
        extraction_tier="premium",
        video_id=video_id,
        model_name=config.ARCHIVE_ENRICHMENT_MODEL,
        prompt_version=PROMPT_VERSION,
    )
    db.commit()

    try:
        result = generate_episode(episode, config)
        if config.ARCHIVE_ENRICHMENT_PROVIDER == "free" and result.cost_usd != 0:
            raise RuntimeError("free inference reported a charge")
        validate_generated_candidates(episode, result, config)
        if result.cost_usd > config.ARCHIVE_ENRICHMENT_MAX_COST_USD_PER_VIDEO:
            raise RuntimeError(
                "archive enrichment cost exceeded the configured per-video limit "
                f"({result.cost_usd:.6f} > {config.ARCHIVE_ENRICHMENT_MAX_COST_USD_PER_VIDEO:.6f})"
            )
        review = {}
        if config.ARCHIVE_ENRICHMENT_PROVIDER == "free" and config.ARCHIVE_FREE_REVIEW_ROUTES.strip():
            from .free_review import review_episode

            review = review_episode(episode, result, config)
        if dependencies is None:
            require_pristine_video(db, video_id)
        metrics: dict[str, Any] = persist_candidates(db, episode, result, run_id=run_id)
        if dependencies is None:
            validate_stored_candidates(db, video_id, run_id, metrics)
        metrics.update(
            {
                "run_id": run_id,
                "model": result.model,
                "provider": result.provider,
                "prompt_version": result.prompt_version,
                "window_count": result.window_count,
                "split_window_count": result.split_window_count,
                "prompt_tokens": result.prompt_tokens,
                "completion_tokens": result.completion_tokens,
                "cost_usd": result.cost_usd,
                "elapsed_seconds": result.elapsed_seconds,
                "repairs": {
                    "first_boundary_normalized": result.first_boundary_normalized,
                    "summaries_truncated": result.summaries_truncated,
                    "label_values_trimmed": result.label_values_trimmed,
                    "evidence_citations_trimmed": result.evidence_citations_trimmed,
                    "chapter_boundaries_reordered": result.chapter_boundaries_reordered,
                    "chapter_boundaries_deduplicated": result.chapter_boundaries_deduplicated,
                    "chapter_boundaries_realigned": result.chapter_boundaries_realigned,
                    "short_chapters_merged": result.short_chapters_merged,
                    "seam_chapters_merged": result.seam_chapters_merged,
                    "categories_dropped": result.categories_dropped,
                    "category_rejections": result.category_rejections,
                    "evidence_overlap_violations": result.evidence_overlap_violations,
                },
            }
        )
        if review:
            metrics["editorial_review"] = review
        if config.ARCHIVE_ENRICHMENT_PROVIDER == "free":
            clear_windows(db, video_id)
        deps.finish_run(db, run_id, "completed", metrics)
        if getattr(config, "ARCHIVE_ENRICHMENT_AUTO_APPROVE", False):
            from .enrichment_publication import approve_run, invalidate_enrichment_views

            metrics["publication"] = approve_run(db, run_id, model=config.ARCHIVE_ENRICHMENT_MODEL)
            deps.finish_run(db, run_id, "completed", metrics)
        db.commit()
        if getattr(config, "ARCHIVE_ENRICHMENT_AUTO_APPROVE", False):
            invalidate_enrichment_views(video_id)
        return metrics
    except Exception as exc:
        db.rollback()
        failure_metrics: dict[str, Any] = {
            "run_id": run_id,
            "model": config.ARCHIVE_ENRICHMENT_MODEL,
            "prompt_version": PROMPT_VERSION,
        }
        usage_source: Any = result if "result" in locals() else exc
        if getattr(exc, "cost_usd", 0):
            usage_source = exc
        details = getattr(exc, "failure_details", {})
        if details:
            failure_metrics["provider_failure"] = details
            if details.get("usage_reported") is False:
                # Reserve headroom for unreported billing; measured cost remains separate.
                failure_metrics["cost_reservation_usd"] = config.ARCHIVE_ENRICHMENT_MAX_COST_USD_PER_VIDEO
        for field in (
            "provider",
            "prompt_tokens",
            "completion_tokens",
            "cost_usd",
            "elapsed_seconds",
            "window_count",
            "attempted_window_count",
            "evidence_overlap_violations",
            "chapter_boundaries_realigned",
        ):
            value = getattr(usage_source, field, None)
            if value is not None:
                failure_metrics[field] = value
        if config.ARCHIVE_ENRICHMENT_PROVIDER == "free":
            failure = exc.__cause__ if isinstance(exc.__cause__, FreeUnavailable) else exc
            if isinstance(failure, FreeUnavailable) and failure.transient:
                failure_metrics["deferred_seconds"] = failure.retry_seconds
                failure_metrics["deferred_reason"] = failure.reason
            elif (
                isinstance(exc.__cause__, OpenRouterResponseValidationError)
                and exc.__cause__.free_request_id is not None
                and details in ({"free_output": "invalid_output"}, {"free_output": "output_exhausted"})
                and failure_metrics.get("cost_usd") == 0
                and exc.__cause__.prompt_tokens > 0
                and exc.__cause__.completion_tokens > 0
            ):
                # Retain completed stages and parent split decisions. A terminal
                # child must be eligible for a real request on an explicit retry.
                db.execute(
                    text("""UPDATE archive_free_requests SET fingerprint=NULL
                     WHERE id=:id AND video_id=:video AND status='failed'"""),
                    {"id": exc.__cause__.free_request_id, "video": video_id},
                )
            else:
                clear_windows(db, video_id)
                if (
                    isinstance(failure, FreeUnavailable)
                    or details.get("provider_rejected")
                    or details.get("billing_guard")
                    or failure_metrics.get("cost_usd", 0) != 0
                ):
                    failure_metrics["stop_free_queue"] = True
        deps.finish_run(
            db,
            run_id,
            "failed",
            failure_metrics,
            error=str(exc)[:1_000],
        )
        db.commit()
        exc.__dict__["archive_enrichment_failure_metrics"] = failure_metrics
        raise


__all__ = [
    "EnrichmentPersistenceDependencies",
    "EnrichmentRuntimeDependencies",
    "enrich_video_candidates",
    "persist_enrichment_candidates",
]
