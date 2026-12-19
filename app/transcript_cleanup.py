"""Clean one freshly stored transcript, in the transaction that stored it."""

from __future__ import annotations

from app.archive.stream_start import refresh_stream_start
from app.dictionary import sync_dictionary
from app.transcript_corrections import reapply_corrections


def clean_transcript(db, video_id, source: str) -> None:
    """Apply the dictionary, then reviewed corrections, then find where the broadcast starts."""
    sync_dictionary(db, video_id=video_id, source=source)
    reapply_corrections(db, video_id, source)
    refresh_stream_start(db, video_id)
