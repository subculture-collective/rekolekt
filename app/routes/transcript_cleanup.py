"""Admin tools for transcript clean-up: stream start times and the word dictionary."""

from datetime import date, datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import text

from ..archive.stream_start import refresh_stream_start, set_manual_start
from ..audit import write_audit_from_request
from ..cache import invalidate_video_data
from ..db import get_db
from ..dictionary import is_searchable, preview, sync_dictionary
from ..exceptions import NotFoundError, ValidationError, VideoNotFoundError
from ..security import ROLE_ADMIN, require_role

router = APIRouter(prefix="/admin/transcripts", tags=["Transcript clean-up"])
Admin = Depends(require_role(ROLE_ADMIN))
StartStatus = Literal["auto", "review", "none", "manual"]
# Videos rewritten per request; the admin page repeats the call until nothing remains.
APPLY_VIDEOS = 20


class StreamStartItem(BaseModel):
    video_id: UUID
    youtube_id: str
    title: str | None
    broadcast_date: date | None
    duration_seconds: int | None
    status: StartStatus
    content_start_ms: int | None
    suggested_ms: int | None
    opening: str = Field(description="What is said from the start, or from the suggested start")


class StreamStartPage(BaseModel):
    items: list[StreamStartItem]
    total: int
    counts: dict[StartStatus, int]


class StreamStartUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start_ms: int = Field(ge=0, le=2147483647, description="0 when the recording has no pre-show")


class DictionaryInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    term: str = Field(min_length=1, max_length=200, description="The correct spelling")
    heard: list[str] = Field(default_factory=list, max_length=50, description="Wrong versions found in transcripts")
    case_sensitive: bool = False
    note: str | None = Field(default=None, max_length=1000)
    active: bool = True

    @field_validator("heard")
    @classmethod
    def clean_heard(cls, values: list[str]) -> list[str]:
        cleaned = list(dict.fromkeys(" ".join(value.split()) for value in values if value.strip()))
        if any(not 2 <= len(value) <= 200 for value in cleaned):
            raise ValueError("each wrong version must have 2 to 200 characters")
        return cleaned


class DictionaryEntry(DictionaryInput):
    id: UUID
    updated_at: datetime


class DictionaryList(BaseModel):
    items: list[DictionaryEntry]
    corrected_segments: int


class DictionarySample(BaseModel):
    video_id: UUID
    start_ms: int
    before: str
    after: str


class DictionaryPreview(BaseModel):
    segments: int
    recordings: int
    samples: list[DictionarySample]


class DictionaryApplied(BaseModel):
    changed: int
    remaining: int


_START_ITEMS = """
    SELECT v.id AS video_id, v.youtube_id, v.title, v.broadcast_date, v.duration_seconds,
           v.content_start_status AS status, v.content_start_ms, v.content_start_suggested_ms AS suggested_ms,
           coalesce(
               (SELECT string_agg(x.text, ' ' ORDER BY x.start_ms) FROM (
                   SELECT s.text, s.start_ms FROM segments s
                   WHERE s.video_id = v.id AND s.start_ms >= at.ms ORDER BY s.start_ms LIMIT 8) x),
               (SELECT string_agg(x.text, ' ' ORDER BY x.start_ms) FROM (
                   SELECT s.text, s.start_ms FROM youtube_segments s
                   JOIN youtube_transcripts t ON t.id = s.youtube_transcript_id
                   WHERE t.video_id = v.id AND s.start_ms >= at.ms ORDER BY s.start_ms LIMIT 8) x),
               '') AS opening
    FROM videos v
    CROSS JOIN LATERAL (SELECT coalesce(v.content_start_ms, v.content_start_suggested_ms, 0) AS ms) at
"""


def _audit(db, request, user, action, resource_type, resource_id, details):
    write_audit_from_request(
        db,
        request,
        action,
        user_id=user["id"],
        resource_type=resource_type,
        resource_id=str(resource_id),
        details=details,
    )


def _start_item(db, video_id) -> dict:
    row = db.execute(text(f"{_START_ITEMS} WHERE v.id = :v"), {"v": str(video_id)}).mappings().one()
    return {**row, "status": row["status"] or "none"}


def _require_video(db, video_id) -> None:
    if not db.execute(text("SELECT 1 FROM videos WHERE id = :v FOR UPDATE"), {"v": str(video_id)}).first():
        raise VideoNotFoundError(str(video_id))


@router.get("/stream-starts", response_model=StreamStartPage, summary="List detected broadcast starts (Admin)")
def list_stream_starts(
    status: StartStatus = "review",
    q: str | None = Query(None, max_length=200),
    limit: int = Query(25, ge=1, le=100),
    offset: int = Query(0, ge=0, le=100_000),
    db=Depends(get_db),
    _user=Admin,
):
    params = {"status": status, "q": f"%{(q or '').strip()}%", "limit": limit, "offset": offset}
    where = "v.content_start_status = :status AND (coalesce(v.title, '') ILIKE :q OR v.youtube_id ILIKE :q)"
    counts = db.execute(
        text("SELECT content_start_status, count(*) FROM videos WHERE content_start_status IS NOT NULL GROUP BY 1")
    ).all()
    rows = db.execute(
        text(f"""{_START_ITEMS} WHERE {where}
            ORDER BY v.broadcast_date DESC NULLS LAST, v.id LIMIT :limit OFFSET :offset"""),
        params,
    ).mappings()
    return {
        "items": [dict(row) for row in rows],
        "total": db.execute(text(f"SELECT count(*) FROM videos v WHERE {where}"), params).scalar(),
        "counts": {row[0]: row[1] for row in counts},
    }


@router.put("/stream-starts/{video_id}", response_model=StreamStartItem, summary="Set a broadcast start (Admin)")
def set_stream_start(video_id: UUID, payload: StreamStartUpdate, request: Request, db=Depends(get_db), user=Admin):
    _require_video(db, video_id)
    before = _start_item(db, video_id)
    if before["duration_seconds"] and payload.start_ms >= before["duration_seconds"] * 1000:
        raise ValidationError("The start must be before the end of the recording", field="start_ms")
    set_manual_start(db, video_id, payload.start_ms)
    _audit(
        db,
        request,
        user,
        "stream_start.set",
        "video",
        video_id,
        {"from": before["content_start_ms"], "from_status": before["status"], "to": payload.start_ms},
    )
    db.commit()
    invalidate_video_data(video_id)
    return _start_item(db, video_id)


@router.delete(
    "/stream-starts/{video_id}", response_model=StreamStartItem, summary="Return to the detected start (Admin)"
)
def reset_stream_start(video_id: UUID, request: Request, db=Depends(get_db), user=Admin):
    _require_video(db, video_id)
    before = _start_item(db, video_id)
    refresh_stream_start(db, video_id, force=True)
    _audit(db, request, user, "stream_start.reset", "video", video_id, {"from": before["content_start_ms"]})
    db.commit()
    invalidate_video_data(video_id)
    return _start_item(db, video_id)


_ENTRY = "SELECT id, term, heard, case_sensitive, note, active, updated_at FROM dictionary_entries"


def _validate_entry(db, payload: DictionaryInput, entry_id: UUID | None = None) -> None:
    if payload.term in payload.heard:
        raise ValidationError("A wrong version cannot be the same as the correct word", field="heard")
    for value in payload.heard:
        if not is_searchable(db, value):
            raise ValidationError(f'"{value}" is too common to correct; add the words around it', field="heard")
    if db.execute(
        text("SELECT 1 FROM dictionary_entries WHERE lower(term) = lower(:term) AND id IS DISTINCT FROM :id"),
        {"term": payload.term, "id": str(entry_id) if entry_id else None},
    ).first():
        raise ValidationError(f'"{payload.term}" is already in the dictionary', field="term")


def _entry(db, entry_id, *, lock: bool = False) -> dict:
    row = (
        db.execute(text(f"{_ENTRY} WHERE id = :id {'FOR UPDATE' if lock else ''}"), {"id": str(entry_id)})
        .mappings()
        .first()
    )
    if not row:
        raise NotFoundError("Dictionary entry not found", resource_type="dictionary_entry")
    return dict(row)


@router.get("/dictionary", response_model=DictionaryList, summary="List dictionary entries (Admin)")
def list_dictionary(db=Depends(get_db), _user=Admin):
    return {
        "items": [dict(row) for row in db.execute(text(f"{_ENTRY} ORDER BY lower(term)")).mappings()],
        "corrected_segments": db.execute(text("SELECT count(*) FROM dictionary_edits")).scalar(),
    }


@router.post("/dictionary/preview", response_model=DictionaryPreview, summary="Show what an entry would change (Admin)")
def preview_dictionary_entry(payload: DictionaryInput, db=Depends(get_db), _user=Admin):
    for value in payload.heard:
        if not is_searchable(db, value):
            raise ValidationError(f'"{value}" is too common to correct; add the words around it', field="heard")
    return preview(db, payload.model_dump())


@router.post("/dictionary/apply", response_model=DictionaryApplied, summary="Correct a batch of transcripts (Admin)")
def apply_dictionary(db=Depends(get_db), _user=Admin):
    # One batch at a time; a second caller waits rather than rewriting the same rows.
    db.execute(text("SELECT pg_advisory_xact_lock(1048273002)"))
    result = sync_dictionary(db, max_videos=APPLY_VIDEOS)
    db.commit()
    for video_id in result["video_ids"]:
        invalidate_video_data(video_id)
    return result


_VALUES = {"term", "heard", "case_sensitive", "note", "active"}


@router.post("/dictionary", response_model=DictionaryEntry, status_code=201, summary="Add a dictionary entry (Admin)")
def create_dictionary_entry(payload: DictionaryInput, request: Request, db=Depends(get_db), user=Admin):
    _validate_entry(db, payload)
    entry_id = db.execute(
        text("""
            INSERT INTO dictionary_entries (term, heard, case_sensitive, note, active)
            VALUES (:term, :heard, :case_sensitive, :note, :active) RETURNING id
        """),
        payload.model_dump(include=_VALUES),
    ).scalar_one()
    _audit(db, request, user, "dictionary.create", "dictionary_entry", entry_id, payload.model_dump())
    db.commit()
    return _entry(db, entry_id)


@router.put("/dictionary/{entry_id}", response_model=DictionaryEntry, summary="Change a dictionary entry (Admin)")
def update_dictionary_entry(entry_id: UUID, payload: DictionaryInput, request: Request, db=Depends(get_db), user=Admin):
    before = _entry(db, entry_id, lock=True)
    _validate_entry(db, payload, entry_id)
    db.execute(
        text("""
            UPDATE dictionary_entries SET term = :term, heard = :heard, case_sensitive = :case_sensitive,
                note = :note, active = :active, updated_at = now() WHERE id = :id
        """),
        {**payload.model_dump(include=_VALUES), "id": str(entry_id)},
    )
    details = {"before": {key: before[key] for key in _VALUES}, "after": payload.model_dump()}
    _audit(db, request, user, "dictionary.update", "dictionary_entry", entry_id, details)
    db.commit()
    return _entry(db, entry_id)


@router.delete("/dictionary/{entry_id}", status_code=204, summary="Delete a dictionary entry (Admin)")
def delete_dictionary_entry(entry_id: UUID, request: Request, db=Depends(get_db), user=Admin):
    before = _entry(db, entry_id, lock=True)
    db.execute(text("DELETE FROM dictionary_entries WHERE id = :id"), {"id": str(entry_id)})
    _audit(db, request, user, "dictionary.delete", "dictionary_entry", entry_id, {key: before[key] for key in _VALUES})
    db.commit()
