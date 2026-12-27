from datetime import date
from unittest.mock import Mock

from app.archive.intelligence_repository import published_label_cards_for_period


def test_published_label_cards_rank_evidence_per_label():
    result = Mock()
    result.mappings.return_value.all.return_value = []
    db = Mock()
    db.execute.return_value = result

    assert published_label_cards_for_period(db, date(2026, 6, 1), date(2026, 6, 30), limit=8) == []

    statement, params = db.execute.call_args.args
    sql = str(statement)
    assert "CROSS JOIN LATERAL" in sql
    assert "a.label_id = family.label_id" in sql
    assert "l.source IN ('admin', 'seed', 'hybrid')" in sql
    assert "COUNT(DISTINCT a.video_id) AS total_videos" in sql
    assert "(v.broadcast_date::timestamp AT TIME ZONE 'UTC') >= :date_from" in sql
    assert "LIMIT 2" in sql
    assert params["limit"] == 8
