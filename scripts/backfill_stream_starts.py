#!/usr/bin/env python3
"""Detect where each existing broadcast starts. Admin-set values are kept.

Without ``--apply`` nothing is written. Each recording commits on its own.
"""

from __future__ import annotations

import argparse
import collections
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import text  # noqa: E402

from app.archive.stream_start import refresh_stream_start  # noqa: E402
from app.cache import invalidate_video_data  # noqa: E402
from app.db import SessionLocal  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="store the results")
    parser.add_argument("--limit", type=int, default=10_000)
    args = parser.parse_args()
    counts: collections.Counter[str] = collections.Counter()
    db = SessionLocal()
    try:
        ids = (
            db.execute(
                text("""
                    SELECT v.id FROM videos v
                    WHERE v.content_start_status IS DISTINCT FROM 'manual'
                      AND (EXISTS (SELECT 1 FROM segments s WHERE s.video_id = v.id)
                        OR EXISTS (SELECT 1 FROM youtube_transcripts t WHERE t.video_id = v.id))
                    ORDER BY v.broadcast_date DESC NULLS LAST, v.id LIMIT :limit
                """),
                {"limit": args.limit},
            )
            .scalars()
            .all()
        )
        db.rollback()
        for video_id in ids:
            result = refresh_stream_start(db, video_id)
            counts[result.status if result else "skipped"] += 1
            if args.apply:
                db.commit()
                invalidate_video_data(video_id)
            else:
                db.rollback()
    finally:
        db.close()
    print(f"{'stored' if args.apply else 'dry run'}: {dict(counts)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
