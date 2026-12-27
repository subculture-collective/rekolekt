"""Find where a broadcast really starts, after the pre-show music.

Streams open with 10 to 15 minutes of instrumental music and a song, then a
spoken greeting built from a few stock phrases. The detector scores each 45
seconds of the first 45 minutes on those phrases and takes the best match.

``videos.content_start_ms`` is set only from a confident match or by an admin.
Readers hide transcript text, chapters and topic matches before it; nothing is
deleted. Doubtful matches are stored as ``content_start_suggested_ms`` with
status ``review``.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import text

from app.settings import settings

# Greeting phrases and weights, keyed by ARCHIVE_EDITORIAL_PRESET. Other
# deployments have no known greeting, so nothing is detected for them.
_GREETINGS: dict[str, list[tuple[int, str]]] = {
    "hasanara": [
        (3, r"what'?s (going on|up|happening),? (everybody|everyone)"),
        (
            3,
            r"(hope|hoping) (every(one|body)|all the boys|you all|y'?all|you)('s| is| are)? ?(is |are )?(all )?"
            r"(having|doing)",
        ),
        (3, r"boys,? (and )?girls"),
        (2, r"ladies and gentlem[ae]n"),
        (2, r"fantastic (one|evening|day|morning|afternoon)"),
        (3, r"(today'?s|today is|it'?s|it is) (a|such a)? ?(beautiful|wonderful|gorgeous) day"),
        (3, r"coming to you live|live from (sunny|stolen|occupied|los)"),
        (3, r"sunny.{0,20}california|los angeles,? california|california,? los angeles"),
        (2, r"broadcast"),
        (2, r"(no matter|regardless of) where"),
        (2, r"(i'?m|i am|my name is) ?(your host )?(hasan|hassan|assan|husan|hosan)"),
        (2, r"we'?re live( and alive)?"),
        (2, r"live and alive"),
        (2, r"evening,? afternoon|pre-? ?noon"),
        (2, r"today is (mon|tues|wednes|thurs|fri|satur|sun)day"),
    ]
}
_PHRASES = {preset: [(weight, re.compile(p)) for weight, p in rows] for preset, rows in _GREETINGS.items()}
# The greeting's own first words, so the start is not placed mid-greeting.
_OPENERS = re.compile(
    r"what'?s (going on|up|happening),? (everybody|everyone)"
    r"|(hope|hoping) (every(one|body)|all the boys|you all|y'?all)|coming to you live|ladies and gentlem"
)
_OPENER_BONUS = 2
_NOISE = re.compile(r"\[[^\]]*\]|>>")
_LATER_PART = re.compile(r"\b(part|pt\.?) ?[2-9]\b|\b[2-9]/[2-9]\b", re.IGNORECASE)

SEARCH_MS = 45 * 60_000
GREETING_MS = 45_000
MIN_DURATION_SECONDS = 90 * 60
CONFIDENT_SCORE = 9
SUGGEST_SCORE = 6
# Confident matches outside these bounds go to review instead of hiding text.
LATEST_AUTO_MS = 25 * 60_000
SOURCE_AGREEMENT_MS = 30_000
MAX_PRESHOW_WORDS_PER_MINUTE = 30
# The song before the greeting has lyrics; judge speech on what precedes it.
SONG_MS = 4 * 60_000

Line = tuple[int, str]


@dataclass(frozen=True)
class StreamStart:
    status: str
    start_ms: int | None = None
    suggested_ms: int | None = None
    score: int = 0


def _clean(value: str) -> str:
    return " ".join(_NOISE.sub(" ", value or "").split()).lower().replace("\u2019", "'")


def find_greeting(lines: Sequence[Line], preset: str) -> tuple[int, int]:
    """Return ``(score, start_ms)`` of the best greeting in time-ordered lines."""
    phrases = _PHRASES.get(preset, [])
    cleaned = [(start, _clean(value)) for start, value in lines]
    best = (0, 0)
    for index, (start, value) in enumerate(cleaned):
        opening = f"{value} {cleaned[index + 1][1]}" if index + 1 < len(cleaned) else value
        if not any(pattern.search(opening) for _, pattern in phrases):
            continue
        spoken = " ".join(t for at, t in cleaned[index : index + 60] if at < start + GREETING_MS)
        score = sum(weight for weight, pattern in phrases if pattern.search(spoken))
        if _OPENERS.search(opening):
            score += _OPENER_BONUS
        # Overlapping windows often tie; the later one starts nearer the greeting.
        if score > best[0] or (score == best[0] and start - best[1] < GREETING_MS):
            best = (score, start)
    return best


def _talks_before(lines: Sequence[Line], start_ms: int) -> bool:
    """True when there is already steady speech where only music is expected."""
    until = start_ms - SONG_MS
    if until < 60_000:
        return False
    words = sum(len(_clean(value).split()) for start, value in lines if start < until)
    return words / (until / 60_000) > MAX_PRESHOW_WORDS_PER_MINUTE


def decide_start(native: Sequence[Line], captions: Sequence[Line], preset: str) -> StreamStart:
    """Combine both transcripts; only an undisputed match may hide text."""
    found = [(*find_greeting(lines, preset), lines) for lines in (native, captions) if lines]
    confident = [item for item in found if item[0] >= CONFIDENT_SCORE]
    if not confident:
        score, start_ms, _ = max(found, key=lambda item: item[0], default=(0, 0, []))
        if score < SUGGEST_SCORE:
            return StreamStart("none", score=score)
        return StreamStart("review", suggested_ms=start_ms, score=score)
    score, start_ms, lines = confident[0]
    earliest = min(item[1] for item in confident)
    disputed = any(abs(item[1] - start_ms) > SOURCE_AGREEMENT_MS for item in confident)
    if disputed or start_ms > LATEST_AUTO_MS or _talks_before(lines, start_ms):
        return StreamStart("review", suggested_ms=earliest, score=score)
    return StreamStart("auto", start_ms=start_ms, suggested_ms=start_ms, score=score)


_LINES = {
    "whisper": "SELECT start_ms, text FROM segments WHERE video_id = :v AND start_ms < :until ORDER BY start_ms, id",
    "youtube": """
        SELECT s.start_ms, s.text FROM youtube_segments s
        JOIN youtube_transcripts t ON t.id = s.youtube_transcript_id
        WHERE t.video_id = :v AND s.start_ms < :until ORDER BY s.start_ms, s.id
    """,
}


def opening_lines(db, video_id, source: str, until_ms: int = SEARCH_MS) -> list[Line]:
    rows = db.execute(text(_LINES[source]), {"v": str(video_id), "until": until_ms}).all()
    return [(int(row[0]), str(row[1] or "")) for row in rows]


def refresh_stream_start(db, video_id, *, force: bool = False) -> StreamStart | None:
    """Detect and store one recording's start in the caller's transaction.

    A value set by an admin is kept unless ``force``. Returns None when nothing
    was checked.
    """
    preset = settings.ARCHIVE_EDITORIAL_PRESET
    video = (
        db.execute(
            text("SELECT title, duration_seconds, broadcast_kind, content_start_status FROM videos WHERE id = :v"),
            {"v": str(video_id)},
        )
        .mappings()
        .first()
    )
    if preset not in _PHRASES or not video or (video["content_start_status"] == "manual" and not force):
        return None
    if (
        video["broadcast_kind"] != "vod"
        or int(video["duration_seconds"] or 0) < MIN_DURATION_SECONDS
        or _LATER_PART.search(video["title"] or "")
    ):
        result = StreamStart("none")
    else:
        result = decide_start(opening_lines(db, video_id, "whisper"), opening_lines(db, video_id, "youtube"), preset)
    store_stream_start(db, video_id, result)
    return result


def store_stream_start(db, video_id, result: StreamStart) -> None:
    db.execute(
        text("""
            UPDATE videos SET content_start_ms = :start, content_start_status = :status,
                content_start_suggested_ms = :suggested, content_start_score = :score
            WHERE id = :v
        """),
        {
            "v": str(video_id),
            "start": result.start_ms,
            "status": result.status,
            "suggested": result.suggested_ms,
            "score": result.score,
        },
    )


def set_manual_start(db, video_id, start_ms: int) -> None:
    """Store an admin's choice; 0 means the recording has no pre-show."""
    db.execute(
        text("UPDATE videos SET content_start_ms = :start, content_start_status = 'manual' WHERE id = :v"),
        {"v": str(video_id), "start": start_ms},
    )


def content_start_ms(db, video_id) -> int:
    value = db.execute(text("SELECT content_start_ms FROM videos WHERE id = :v"), {"v": str(video_id)}).scalar()
    return int(value or 0)


def trim_chapters(chapters: Sequence[dict], start_ms: int) -> list[dict]:
    """Drop chapters that end before the start and trim the one that spans it."""
    if not start_ms:
        return list(chapters)
    return [
        {**chapter, "start_ms": max(int(chapter["start_ms"]), start_ms)}
        for chapter in chapters
        if int(chapter["end_ms"]) > start_ms
    ]
