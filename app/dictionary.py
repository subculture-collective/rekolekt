"""Admin dictionary: correct spellings and the wrong versions speech recognition hears.

Corrections are written into segment rows, so search, topic pages, exports and
the episode page all read the corrected text. ``dictionary_edits`` keeps each
changed segment's machine text. ``sync_dictionary`` always recomputes from that
machine text, so editing, pausing or deleting an entry undoes its changes.

A correction a moderator accepted for one segment wins over the dictionary.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from sqlalchemy import text

from app.transcript_corrections import SOURCES, refresh_derived_text

_GAP = re.compile(r"[\s,-]+")
_TOKEN = re.compile(r"\w+|[^\w\s]")

_SEGMENTS = {
    "whisper": "SELECT s.id, s.video_id, s.start_ms, s.end_ms, s.text, s.text_tsv FROM segments s",
    # Captions shadowed by a native transcript are not searched or shown by default.
    "youtube": """SELECT s.id, t.video_id, s.start_ms, s.end_ms, s.text, s.text_tsv FROM youtube_segments s
        JOIN youtube_transcripts t ON t.id = s.youtube_transcript_id""",
}
_TABLES = {"whisper": "segments", "youtube": "youtube_segments"}
_VIDEO = {"whisper": "s.video_id = :video", "youtube": "t.video_id = :video"}


def _pattern(heard: str) -> str:
    """Whole-word regex for a heard phrase, whatever spacing or commas separate its words."""
    words = [re.escape(word).replace("'", "['\u2019]") for word in _GAP.split(heard.replace("\u2019", "'")) if word]
    return r"[\s,-]+".join(words)


class Replacer:
    """Apply every entry in one pass, longest phrase first, so corrections never chain."""

    def __init__(self, entries: Sequence[dict]):
        pairs = [
            (heard, entry["term"], bool(entry.get("case_sensitive")))
            for entry in entries
            for heard in entry["heard"]
            if _pattern(heard)
        ]
        pairs.sort(key=lambda pair: len(pair[0]), reverse=True)
        self.heard = [pair[0] for pair in pairs]
        # Looking phrases up by their first word keeps hundreds of entries about as fast as one.
        self._by_first: dict[str, list[tuple[re.Pattern[str], str]]] = {}
        for heard, term, exact in pairs:
            regex = re.compile(rf"(?<!\w){_pattern(heard)}(?!\w)", 0 if exact else re.IGNORECASE)
            first = _TOKEN.search(_GAP.sub(" ", heard.replace("\u2019", "'")))
            if first:
                self._by_first.setdefault(first.group().lower(), []).append((regex, term))

    def __call__(self, value: str) -> str:
        if not self._by_first or not value:
            return value
        parts, end = [], 0
        for token in _TOKEN.finditer(value):
            if token.start() < end:
                continue
            for regex, term in self._by_first.get(token.group().replace("\u2019", "'").lower(), ()):
                if match := regex.match(value, token.start()):
                    parts += [value[end : match.start()], term]
                    end = match.end()
                    break
        return "".join(parts) + value[end:]


def is_searchable(db, heard: str) -> bool:
    """A phrase of only stop words cannot be looked up and would match everywhere."""
    return bool(db.execute(text("SELECT numnode(phraseto_tsquery('english', :heard))"), {"heard": heard}).scalar())


def active_entries(db) -> list[dict]:
    rows = db.execute(
        text("SELECT term, heard, case_sensitive FROM dictionary_entries WHERE active AND cardinality(heard) > 0")
    ).mappings()
    return [dict(row) for row in rows]


def _matches(db, source: str, replace: Replacer, video_id=None) -> list[dict]:
    """Segments the dictionary changes or has changed, with their machine text as ``original_text``."""
    queries = " || ".join(f"phraseto_tsquery('english', :heard_{i})" for i in range(len(replace.heard)))
    params = {f"heard_{i}": value for i, value in enumerate(replace.heard)} | {"source": source}
    video = ""
    if video_id is not None:
        params["video"] = str(video_id)
        video = f" AND {_VIDEO[source]}"
    visible = " AND NOT s.overshadowed" if source == "youtube" and video_id is None else ""
    found = f"{_SEGMENTS[source]} WHERE s.text_tsv @@ ({queries}){visible}{video} UNION " if queries else ""
    rows = db.execute(
        text(f"""
            WITH hits AS (
                {found}{_SEGMENTS[source]}
                WHERE s.id IN (SELECT segment_id FROM dictionary_edits WHERE source = :source){video}
            )
            SELECT h.id, h.video_id, h.start_ms, h.end_ms, h.text, e.corrected_text,
                   CASE WHEN h.text = e.corrected_text THEN e.original_text ELSE h.text END AS original_text
            FROM hits h LEFT JOIN dictionary_edits e ON e.source = :source AND e.segment_id = h.id
            WHERE NOT EXISTS (
                SELECT 1 FROM segment_corrections c
                WHERE c.video_id = h.video_id AND c.source = :source AND c.status = 'accepted'
                  AND c.start_ms = h.start_ms AND c.end_ms = h.end_ms
            )
            ORDER BY h.video_id, h.start_ms, h.id
        """),
        params,
    ).mappings()
    return [{**row, "source": source, "new_text": replace(row["original_text"])} for row in rows]


def preview(db, entry: dict, samples: int = 8) -> dict:
    """Count what one entry would change in the current text, with examples."""
    replace = Replacer([entry])
    changed = [
        row for source in SOURCES for row in _matches(db, source, replace) if replace(row["text"]) != row["text"]
    ]
    step = max(1, len(changed) // samples)
    return {
        "segments": len(changed),
        "recordings": len({row["video_id"] for row in changed}),
        "samples": [
            {
                "video_id": row["video_id"],
                "start_ms": row["start_ms"],
                "before": row["text"],
                "after": replace(row["text"]),
            }
            for row in changed[::step][:samples]
        ],
    }


def sync_dictionary(db, *, video_id=None, source: str | None = None, max_videos: int | None = None) -> dict:
    """Make segment text match the active entries, in the caller's transaction.

    Returns the changed videos and how many segments still differ when
    ``max_videos`` stopped the pass early.
    """
    replace = Replacer(active_entries(db))
    if video_id is not None:
        # Re-transcription replaced these rows; their old ids may not exist any more.
        db.execute(
            text(f"""
                DELETE FROM dictionary_edits e WHERE e.video_id = :video AND e.source = :source
                  AND NOT EXISTS (SELECT 1 FROM {_TABLES[source or 'whisper']} s WHERE s.id = e.segment_id)
            """),
            {"video": str(video_id), "source": source},
        )
    pending = [
        row
        for name in ([source] if source else SOURCES)
        for row in _matches(db, name, replace, video_id)
        if row["new_text"] != row["text"]
    ]
    videos = list(dict.fromkeys((str(row["video_id"]), row["source"]) for row in pending))
    batch = set(videos[:max_videos])
    changed = [row for row in pending if (str(row["video_id"]), row["source"]) in batch]
    for row in changed:
        params = {
            "source": row["source"],
            "id": row["id"],
            "video": str(row["video_id"]),
            "original": row["original_text"],
            "value": row["new_text"],
        }
        db.execute(text(f"UPDATE {_TABLES[row['source']]} SET text = :value WHERE id = :id"), params)
        if row["new_text"] == row["original_text"]:
            db.execute(text("DELETE FROM dictionary_edits WHERE source = :source AND segment_id = :id"), params)
        else:
            db.execute(
                text("""
                    INSERT INTO dictionary_edits (source, segment_id, video_id, original_text, corrected_text)
                    VALUES (:source, :id, :video, :original, :value)
                    ON CONFLICT (source, segment_id) DO UPDATE SET original_text = EXCLUDED.original_text,
                        corrected_text = EXCLUDED.corrected_text, updated_at = now()
                """),
                params,
            )
    for video, name in sorted(batch):
        refresh_derived_text(db, video, name, force=True)
    return {
        "changed": len(changed),
        "video_ids": sorted({video for video, _ in batch}),
        "remaining": len(pending) - len(changed),
    }
