#!/usr/bin/env python3
from __future__ import annotations

import sys
from pathlib import Path
from time import monotonic

# Ensure repo root on path
REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.archive.intelligence_repository import refresh_archive_intelligence
from app.archive.labeling.pipeline import pending_canonical_label_videos, recognize_canonical_labels
from app.archive.subject_connections import refresh_subject_connections
from app.db import session_scope
from app.search.result_cache import warm_topic_mention_maps


def main() -> None:
    # The cheap canonical pass runs independently of the paid enrichment queue.
    try:
        with session_scope() as db:
            video_ids = pending_canonical_label_videos(db, limit=5, recent_only=True)
    except Exception as exc:
        print(f"canonical label selection failed: {exc}", file=sys.stderr)
        video_ids = []
    for video_id in video_ids:
        try:
            with session_scope() as db:
                print(f"canonical labels: {recognize_canonical_labels(db, video_id)}")
        except Exception as exc:
            print(f"canonical label recognition failed for {video_id}: {exc}", file=sys.stderr)
    with session_scope() as db:
        stats = refresh_archive_intelligence(db, quick=False)
    print("archive intelligence refreshed: " + " ".join(f"{key}={value}" for key, value in sorted(stats.items())))
    started = monotonic()
    with session_scope() as db:
        connections = refresh_subject_connections(db, only_if_due=True)
    if connections is None:
        print("subject connections skipped: snapshot less than 24 hours old")
    else:
        print(f"subject connections refreshed: rows={connections} seconds={monotonic() - started:.2f}")
    # Topic pages run the slowest searches; serve them from a warm cache.
    try:
        with session_scope() as db:
            print(f"topic mention maps warmed: {warm_topic_mention_maps(db)}")
    except Exception as exc:  # A cold cache is slower, not wrong.
        print(f"topic mention map warm-up failed: {exc}", file=sys.stderr)


if __name__ == "__main__":
    main()
