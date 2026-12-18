"""Deterministic, citation-backed public discovery pages."""

from __future__ import annotations

import math
import uuid

from app.archive.broadcast_dates import video_broadcast_at
from app.archive.intelligence_repository import published_label_cards_for_period, published_label_cards_page

from ..feed_cursor import CursorError, FeedCursor, decode_cursor, encode_cursor, filter_fingerprint
from ..schemas import (
    ArchiveDiscoveryResponse,
    ArchiveMomentDiscoveryItem,
    ArchiveTopicCard,
    ArchiveTopicDiscoveryItem,
    PageInfo,
)

_DISCOVERY_NAMESPACE = uuid.UUID("71973fc6-6425-4cb7-a5b5-d16b2d1eb6b7")


def _stable_id(value: str) -> uuid.UUID:
    return uuid.uuid5(_DISCOVERY_NAMESPACE, value)


def discover_archive(
    db, *, kind: str, limit: int, cursor: str | None, query: str | None = None
) -> ArchiveDiscoveryResponse:
    if kind == "moments":
        cards = published_label_cards_for_period(db, limit=101)
        return build_discovery_page(cards, kind=kind, limit=limit, cursor=cursor)

    query = (query or "").strip().casefold()
    fingerprint = filter_fingerprint({"kind": kind, "q": query})
    after = None
    if cursor:
        decoded = decode_cursor(cursor, expected_sort=kind, expected_fingerprint=fingerprint)
        if (
            not isinstance(decoded.primary, (int, float))
            or isinstance(decoded.primary, bool)
            or not math.isfinite(decoded.primary)
            or not isinstance(decoded.secondary, str)
            or decoded.video_id != _stable_id(f"topic:{decoded.secondary}")
        ):
            raise CursorError("invalid topic cursor boundary")
        after = float(decoded.primary), decoded.secondary

    cards, total = published_label_cards_page(db, query=query, limit=limit + 1, after=after)
    page = cards[:limit]
    next_cursor = None
    if len(cards) > limit:
        last = page[-1]
        next_cursor = encode_cursor(
            FeedCursor(
                sort=kind,
                fingerprint=fingerprint,
                video_id=_stable_id(f"topic:{last.slug}"),
                primary=last.trend_score,
                secondary=last.slug,
            )
        )
    return ArchiveDiscoveryResponse(
        items=[ArchiveTopicDiscoveryItem(topic=card) for card in page],
        page_info=PageInfo(
            has_next_page=next_cursor is not None,
            has_previous_page=cursor is not None,
            next_cursor=next_cursor,
            previous_cursor=None,
            total_count=total,
        ),
    )


def build_discovery_page(
    cards: list[ArchiveTopicCard], *, kind: str, limit: int, cursor: str | None
) -> ArchiveDiscoveryResponse:
    fingerprint = filter_fingerprint({"kind": kind})
    entries: list[tuple[uuid.UUID, ArchiveTopicDiscoveryItem | ArchiveMomentDiscoveryItem]]
    if kind == "topics":
        ranked = sorted(cards, key=lambda card: (-card.trend_score, card.slug))
        entries = [(_stable_id(f"topic:{card.slug}"), ArchiveTopicDiscoveryItem(topic=card)) for card in ranked]
    else:
        moments: dict[str, ArchiveMomentDiscoveryItem] = {}
        for card in cards:
            for evidence in card.evidence:
                if evidence.start_ms < 0 or evidence.end_ms <= evidence.start_ms:
                    continue
                key = f"{evidence.video.id}:{evidence.start_ms}:{evidence.end_ms}"
                moments.setdefault(
                    key,
                    ArchiveMomentDiscoveryItem(
                        video=evidence.video,
                        start_ms=evidence.start_ms,
                        end_ms=evidence.end_ms,
                        snippet=evidence.snippet[:500],
                        topic=evidence.topic or card.label,
                    ),
                )
        ranked_moments = sorted(
            moments.items(),
            key=lambda item: (
                _effective_video_date(item[1]).isoformat() if _effective_video_date(item[1]) else "",
                str(item[1].video.id),
                -item[1].start_ms,
            ),
            reverse=True,
        )
        entries = [(_stable_id(f"moment:{key}"), item) for key, item in ranked_moments]

    start = 0
    if cursor:
        decoded = decode_cursor(cursor, expected_sort=kind, expected_fingerprint=fingerprint)
        try:
            start = next(index for index, (item_id, _) in enumerate(entries) if item_id == decoded.video_id) + 1
        except StopIteration as exc:
            raise CursorError("cursor boundary is no longer available") from exc
    page = entries[start : start + limit]
    has_next = start + len(page) < len(entries)
    next_cursor = None
    if has_next and page:
        next_cursor = encode_cursor(
            FeedCursor(sort=kind, fingerprint=fingerprint, video_id=page[-1][0], primary=start + len(page))
        )
    return ArchiveDiscoveryResponse(
        items=[item for _, item in page],
        page_info=PageInfo(
            has_next_page=has_next,
            has_previous_page=start > 0,
            next_cursor=next_cursor,
            previous_cursor=None,
            total_count=len(entries),
        ),
    )


def _effective_video_date(item: ArchiveMomentDiscoveryItem):
    return video_broadcast_at(item.video)
