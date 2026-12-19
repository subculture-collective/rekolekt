import pytest
from sqlalchemy import text

from app import crud
from app.search.highlights import HIGHLIGHT_END, HIGHLIGHT_START, POSTGRES_HEADLINE_OPTIONS, normalize_search_rows
from app.search.repositories import PostgresSearchBackend
from app.search.segment_repository import _NATIVE_LINES, SearchRepository, _match_expressions
from app.search.types import SearchRequest


class FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def mappings(self):
        return self

    def all(self):
        return self._rows

    def scalar(self):
        # EXPLAIN (FORMAT JSON) for the common-query estimate: a rare query.
        return [{"Plan": {"Plan Rows": 1}}]


class FakeDB:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def execute(self, statement, params):
        self.calls.append({"statement": statement, "params": params})
        return FakeResult(self.rows)


@pytest.mark.parametrize("mode", ["topic", "whole_word", "exact_phrase"])
@pytest.mark.parametrize("sort", ["relevance", "date_desc", "date_asc", "duration_desc", "duration_asc"])
@pytest.mark.parametrize("filtered", [False, True])
def test_native_branch_search_preserves_or_query_results(db_session, mode, sort, filtered):
    for sql in [
        "CREATE TEMP TABLE videos (id text, title text, uploaded_at timestamptz, duration_seconds int, content_start_ms int, "
        "channel_name text, category text, language text"
        ", broadcast_date date GENERATED ALWAYS AS ((uploaded_at AT TIME ZONE 'UTC')::date) STORED) ON COMMIT DROP",
        "CREATE TEMP TABLE segments (id bigint, video_id text, start_ms int, end_ms int, text text, "
        "text_tsv tsvector, speaker_label text) ON COMMIT DROP",
        "INSERT INTO videos VALUES ('v1','needle','2026-01-01',100,NULL,'one','news','en'), "
        "('v2','other','2026-02-01',200,NULL,'two','news','fr')",
        "INSERT INTO segments VALUES "
        "(1,'v1',100,200,'needle',to_tsvector('english','needle'),'speaker'), "
        "(2,'v1',200,300,'unrelated',to_tsvector('english','unrelated'),NULL), "
        "(3,'v1',300,400,NULL,NULL,NULL), "
        "(4,'v2',400,500,'needle needle',to_tsvector('english','needle needle'),NULL)",
    ]:
        db_session.execute(text(sql))
    filters = {"match_mode": mode}
    if filtered:
        filters.update(language="en", has_speaker_labels=False)
    capture = FakeDB([])
    SearchRepository().search_native(capture, q="needle", limit=2, offset=1, sort_by=sort, filters=filters)
    params = capture.calls[0]["params"]
    match, headline, rank, title_match = _match_expressions("s", "needle", filters, params)
    order = {
        "relevance": "rank DESC, title_match DESC, s.start_ms ASC",
        "date_desc": "v.broadcast_date DESC NULLS LAST, s.start_ms ASC",
        "date_asc": "v.broadcast_date ASC NULLS LAST, s.start_ms ASC",
        "duration_desc": "v.duration_seconds DESC NULLS LAST, s.start_ms ASC",
        "duration_asc": "v.duration_seconds ASC NULLS LAST, s.start_ms ASC",
    }[sort]
    extra = "AND v.language = :language AND s.speaker_label IS NULL" if filtered else ""
    original = f"""
        SELECT s.id,s.video_id,s.start_ms,s.end_ms,
            CASE WHEN {match} THEN {headline} ELSE coalesce(v.title,s.text) END AS snippet,
            {rank} AS rank, CASE WHEN {title_match} THEN 1 ELSE 0 END AS title_match
        FROM segments s JOIN videos v ON s.video_id=v.id
        WHERE ({match} OR {title_match}) {extra}
        ORDER BY {order} LIMIT :limit OFFSET :offset
    """
    expected = normalize_search_rows(db_session.execute(text(original), params).mappings().all())
    actual = SearchRepository().search_native(db_session, q="needle", limit=2, offset=1, sort_by=sort, filters=filters)
    assert actual == expected
    assert len({r["id"] for r in actual}) == len(actual)


def test_search_statement_correlates_only_valid_server_request_ids():
    from app.logging_config import request_id_ctx

    token = request_id_ctx.set("d3ff25d4-d46c-4b13-808a-c8575ab55820")
    try:
        db = FakeDB([])
        SearchRepository().search_native(db, q="private query")
        sql = str(db.calls[0]["statement"])
        assert sql.startswith("/* hasanara.search request_id=d3ff25d4-d46c-4b13-808a-c8575ab55820 */")
        assert "private query" not in sql
        request_id_ctx.set("untrusted */ SELECT 'not a UUID'")
        SearchRepository().search_native(db, q="private query")
        assert "untrusted" not in str(db.calls[-1]["statement"])
    finally:
        request_id_ctx.reset(token)


@pytest.mark.parametrize("method", ["search_youtube", "search_best"])
def test_title_search_selects_earliest_segment_across_transcripts(db_session, method):
    # Temporary relations keep this regression independent of the archive size.
    for sql in [
        "CREATE TEMP TABLE videos (id text, title text, youtube_id text, uploaded_at timestamptz, "
        "duration_seconds int, content_start_ms int, channel_name text, category text, language text"
        ", broadcast_date date GENERATED ALWAYS AS ((uploaded_at AT TIME ZONE 'UTC')::date) STORED) ON COMMIT DROP",
        "CREATE TEMP TABLE segments (id bigint, video_id text, start_ms int, end_ms int, "
        "text text, text_tsv tsvector, speaker_label text) ON COMMIT DROP",
        "CREATE TEMP TABLE youtube_transcripts (id bigint, video_id text, "
        "overshadowed boolean NOT NULL DEFAULT false) ON COMMIT DROP",
        "CREATE TEMP TABLE youtube_segments (id bigint, youtube_transcript_id bigint, "
        "start_ms int, end_ms int, text text, text_tsv tsvector, overshadowed boolean NOT NULL DEFAULT false) "
        "ON COMMIT DROP",
        "INSERT INTO videos (id,title,youtube_id,channel_name) VALUES "
        "('v1','titleonlyneedle','yt1','channel'), ('empty','titleonlyneedle','yt2','channel')",
        "INSERT INTO youtube_transcripts VALUES (1,'v1'), (2,'v1'), (3,'empty')",
        "INSERT INTO youtube_segments VALUES "
        "(1,1,5000,6000,'later',to_tsvector('english','later')), "
        "(2,1,1000,2000,'first',to_tsvector('english','first')), "
        "(3,2,0,1000,'earliest',to_tsvector('english','earliest'))",
    ]:
        db_session.execute(text(sql))

    search = getattr(SearchRepository(), method)
    rows = search(db_session, q="titleonlyneedle", limit=10)
    assert [(row["id"], row["video_id"], row["start_ms"]) for row in rows] == [(3, "v1", 0)]
    assert search(db_session, q="titleonlyneedle", filters={"channel": "excluded"}) == []


def test_search_native_builds_expected_sql_and_params():
    rows = [
        {
            "id": 1,
            "video_id": "v1",
            "start_ms": 10,
            "end_ms": 20,
            "snippet": f"🚀 {HIGHLIGHT_START}hello{HIGHLIGHT_END}",
            "rank": 1.0,
        }
    ]
    db = FakeDB(rows)
    repo = SearchRepository()

    result = repo.search_native(
        db,
        q="hello world",
        video_id="video-1",
        limit=5,
        offset=2,
        sort_by="date_desc",
        filters={
            "date_from": "2024-01-01",
            "date_to": "2024-12-31",
            "min_duration": 10,
            "max_duration": 600,
            "channel": "Hasan",
            "language": "en",
            "category": "news",
            "has_speaker_labels": True,
        },
    )

    assert result == [
        {
            **rows[0],
            "snippet": "🚀 hello",
            "highlights": [{"start": 2, "end": 7}],
        }
    ]
    sql = str(db.calls[0]["statement"])
    assert _NATIVE_LINES in sql
    assert "CASE WHEN s.text_tsv @@ websearch_to_tsquery('english', :q)" in sql
    assert "ORDER BY v.broadcast_date DESC NULLS LAST, s.start_ms ASC" in sql
    assert db.calls[0]["params"]["title_q"] == "%hello world%"
    assert db.calls[0]["params"]["vid"] == "video-1"
    assert db.calls[0]["params"]["channel"] == "%Hasan%"
    assert db.calls[0]["params"]["language"] == "en"
    assert db.calls[0]["params"]["headline_options"] == POSTGRES_HEADLINE_OPTIONS


def test_search_native_whole_word_mode_uses_unstemmed_full_text_index():
    db = FakeDB([])
    SearchRepository().search_native(
        db,
        q="house",
        filters={"match_mode": "whole_word"},
    )

    sql = str(db.calls[0]["statement"])
    assert "to_tsvector('simple', coalesce(s.text, '')) @@ plainto_tsquery('simple', :q)" in sql
    assert "websearch_to_tsquery" not in sql


def test_search_best_exact_phrase_mode_uses_unstemmed_phrase_query_for_both_sources():
    db = FakeDB([])
    SearchRepository().search_best(
        db,
        q="public housing",
        filters={"match_mode": "exact_phrase"},
    )

    sql = str(db.calls[-1]["statement"])
    assert "to_tsvector('simple', coalesce(s.text, '')) @@ phraseto_tsquery('simple', :q)" in sql
    assert "to_tsvector('simple', coalesce(ys.text, '')) @@ phraseto_tsquery('simple', :q)" in sql


def test_search_youtube_builds_expected_sql_and_params():
    rows = [
        {
            "id": 2,
            "video_id": "v2",
            "start_ms": 30,
            "end_ms": 40,
            "snippet": f"{HIGHLIGHT_START}caption{HIGHLIGHT_END}",
            "rank": 0.7,
            "title_match": 1,
            "uploaded_at": None,
            "duration_seconds": None,
            "video_title": "Title",
            "channel_name": "Channel",
        }
    ]
    db = FakeDB(rows)
    repo = SearchRepository()

    result = repo.search_youtube(db, q="caption", limit=3, offset=1, sort_by="relevance", filters={})

    assert result == [{**rows[0], "snippet": "caption", "highlights": [{"start": 0, "end": 7}]}]
    sql = str(db.calls[0]["statement"])
    assert "WITH text_hits AS (" in sql
    assert "title_hits AS (" in sql
    assert "ORDER BY title_match DESC, rank DESC, start_ms ASC" in sql
    assert db.calls[0]["params"]["branch_limit"] == 5
    assert db.calls[0]["params"]["title_q"] == "%caption%"
    assert db.calls[0]["params"]["headline_options"] == POSTGRES_HEADLINE_OPTIONS


def test_search_best_builds_expected_sql_and_preserves_source():
    rows = [
        {
            "id": 3,
            "video_id": "v3",
            "start_ms": 50,
            "end_ms": 60,
            "snippet": f"<script>x</script> {HIGHLIGHT_START}best{HIGHLIGHT_END}",
            "source": "youtube",
            "rank": 0.5,
            "title_match": 1,
            "uploaded_at": None,
            "duration_seconds": None,
            "video_title": "Best Title",
            "channel_name": "Best Channel",
        }
    ]
    db = FakeDB(rows)
    repo = SearchRepository()

    result = repo.search_best(db, q="best", limit=7, offset=0, sort_by="duration_asc", filters={})

    assert result == [
        {
            **rows[0],
            "snippet": "<script>x</script> best",
            "highlights": [{"start": 19, "end": 23}],
        }
    ]
    sql = str(db.calls[0]["statement"])
    # Captions of transcribed videos are flagged, so the partial caption indexes skip them.
    assert "NOT yt.overshadowed" in sql
    assert "NOT ys.overshadowed" in sql
    assert "NOT EXISTS (SELECT 1 FROM segments native_s" not in sql
    assert "s.text_tsv @@ websearch_to_tsquery('english', :q) OR v.title ILIKE :title_q" not in sql
    assert "FROM segments s" in sql
    assert "WHERE s.text_tsv @@ websearch_to_tsquery('english', :q)" in sql
    assert "JOIN LATERAL" in sql
    assert "WHERE v.title ILIKE :title_q" in sql
    assert "ORDER BY duration_seconds ASC NULLS LAST, start_ms ASC" in sql
    assert "WITH matching_titles AS MATERIALIZED (" in sql
    assert "native_text_hits AS (" in sql
    assert "youtube_title_hits AS (" in sql
    assert db.calls[0]["params"]["branch_limit"] == 8
    assert db.calls[0]["params"]["headline_options"] == POSTGRES_HEADLINE_OPTIONS


def test_legacy_postgres_search_paths_return_plain_snippets(monkeypatch):
    monkeypatch.setattr(
        "app.metrics.search_queries_total.labels", lambda **_kwargs: type("Metric", (), {"inc": lambda self: None})()
    )
    native_db = FakeDB(
        [
            {
                "id": 4,
                "video_id": "v4",
                "start_ms": 0,
                "end_ms": 1,
                "snippet": f"literal <img onerror=x> {HIGHLIGHT_START}match{HIGHLIGHT_END}",
                "rank": 1.0,
            }
        ]
    )
    youtube_db = FakeDB(
        [
            {
                "id": 5,
                "video_id": "v5",
                "start_ms": 0,
                "end_ms": 1,
                "snippet": f"{HIGHLIGHT_START}match{HIGHLIGHT_END} &lt;safe&gt;",
                "rank": 1.0,
            }
        ]
    )

    native = crud.search_segments(native_db, q="match")
    youtube = crud.search_youtube_segments(youtube_db, q="match")

    assert native[0]["snippet"] == "literal <img onerror=x> match"
    assert native[0]["highlights"] == [{"start": 24, "end": 29}]
    assert youtube[0]["snippet"] == "match &lt;safe&gt;"
    assert youtube[0]["highlights"] == [{"start": 0, "end": 5}]
    assert native_db.calls[0]["params"]["headline_options"] == POSTGRES_HEADLINE_OPTIONS
    assert youtube_db.calls[0]["params"]["headline_options"] == POSTGRES_HEADLINE_OPTIONS


def test_crud_wrappers_delegate_to_search_repository(monkeypatch):
    calls = {}

    def fake_native(db, **kwargs):
        calls["native"] = (db, kwargs)
        return [{"id": 1, "video_id": "v1", "start_ms": 0, "end_ms": 1, "snippet": "n", "rank": 1.0}]

    def fake_youtube(db, **kwargs):
        calls["youtube"] = (db, kwargs)
        return [{"id": 2, "video_id": "v2", "start_ms": 0, "end_ms": 1, "snippet": "y", "rank": 1.0}]

    def fake_best(db, **kwargs):
        calls["best"] = (db, kwargs)
        return [{"id": 3, "video_id": "v3", "start_ms": 0, "end_ms": 1, "snippet": "b", "source": "whisper"}]

    monkeypatch.setattr(crud._search_repository, "search_native", fake_native)
    monkeypatch.setattr(crud._search_repository, "search_youtube", fake_youtube)
    monkeypatch.setattr(crud._search_repository, "search_best", fake_best)

    db = object()
    assert crud.search_segments_advanced(db, q="q", limit=4, offset=2) == [
        {"id": 1, "video_id": "v1", "start_ms": 0, "end_ms": 1, "snippet": "n", "rank": 1.0}
    ]
    assert crud.search_youtube_segments_advanced(db, q="q", limit=4, offset=2) == [
        {"id": 2, "video_id": "v2", "start_ms": 0, "end_ms": 1, "snippet": "y", "rank": 1.0}
    ]
    assert crud.search_best_segments_advanced(db, q="q", limit=4, offset=2) == [
        {"id": 3, "video_id": "v3", "start_ms": 0, "end_ms": 1, "snippet": "b", "source": "whisper"}
    ]

    assert calls["native"][0] is db
    assert calls["youtube"][1]["q"] == "q"
    assert calls["best"][1]["offset"] == 2


def test_postgres_backend_uses_repository(monkeypatch):
    calls = {}

    class FakeRepository:
        def search_native(self, db, **kwargs):
            calls["db"] = db
            calls["kwargs"] = kwargs
            return [
                {
                    "id": 7,
                    "video_id": "v7",
                    "start_ms": 10,
                    "end_ms": 20,
                    "snippet": "snip",
                    "highlights": [{"start": 0, "end": 4}],
                    "rank": 1.5,
                }
            ]

    backend = PostgresSearchBackend(db=object(), repository=FakeRepository())
    results = backend.search(SearchRequest(q="hello", source="native", limit=5, offset=2, sort_by="date_desc"))

    assert calls["db"] is backend.db
    assert calls["kwargs"]["q"] == "hello"
    assert results[0].id == 7
    assert results[0].video_id == "v7"
    assert results[0].snippet == "snip"
    assert results[0].highlights == ({"start": 0, "end": 4},)


def _common_query_tables(db_session):
    for sql in [
        "CREATE TEMP TABLE videos (id text, title text, youtube_id text, uploaded_at timestamptz, "
        "duration_seconds int, content_start_ms int, channel_name text, category text, language text"
        ", broadcast_date date GENERATED ALWAYS AS ((uploaded_at AT TIME ZONE 'UTC')::date) STORED) ON COMMIT DROP",
        "CREATE TEMP TABLE segments (id bigint, video_id text, start_ms int, end_ms int, "
        "text text, text_tsv tsvector, speaker_label text) ON COMMIT DROP",
        "CREATE TEMP TABLE youtube_transcripts (id bigint, video_id text, "
        "overshadowed boolean NOT NULL DEFAULT false) ON COMMIT DROP",
        "CREATE TEMP TABLE youtube_segments (id bigint, youtube_transcript_id bigint, "
        "start_ms int, end_ms int, text text, text_tsv tsvector, overshadowed boolean NOT NULL DEFAULT false) "
        "ON COMMIT DROP",
        "INSERT INTO videos (id, title, youtube_id, uploaded_at) VALUES "
        "('native_old','a','y1','2020-01-01'), ('native_new','b','y2','2026-01-01'), "
        "('caption_old','c','y3','2019-01-01'), ('caption_new','d','y4','2025-01-01')",
        "INSERT INTO segments VALUES "
        "(1,'native_old',0,1000,'going going going',to_tsvector('english','going going going'),NULL), "
        "(2,'native_new',0,1000,'going',to_tsvector('english','going'),NULL)",
        "INSERT INTO youtube_transcripts (id, video_id) VALUES (1,'caption_old'), (2,'caption_new')",
        "INSERT INTO youtube_segments VALUES "
        "(1,1,0,1000,'going going going',to_tsvector('english','going going going'),false), "
        "(2,2,0,1000,'going',to_tsvector('english','going'),false)",
    ]:
        db_session.execute(text(sql))


@pytest.mark.parametrize("mode", ["topic", "exact_phrase", "whole_word"])
def test_best_search_only_counts_youtube_id_as_a_caption_title(db_session, mode):
    _common_query_tables(db_session)
    db_session.execute(text("UPDATE videos SET youtube_id = 'going' WHERE id = 'native_old'"))
    db_session.execute(text("UPDATE videos SET youtube_id = 'going2' WHERE id = 'caption_old'"))
    db_session.execute(text("UPDATE videos SET title = 'Going home' WHERE id = 'native_new'"))

    rows = SearchRepository().search_best(db_session, q="going", filters={"match_mode": mode})
    assert sorted((r["video_id"], r["title_match"]) for r in rows) == [
        ("caption_new", 0),
        ("caption_old", 1),
        ("caption_old", 1),
        ("native_new", 1),
        ("native_new", 1),
        ("native_old", 0),
    ]


@pytest.mark.parametrize("multiple", [2, 20])
def test_very_common_query_ranks_only_the_newest_videos(db_session, monkeypatch, multiple):
    import app.search.segment_repository as repository

    _common_query_tables(db_session)
    repo = SearchRepository()
    # The older videos repeat the word, so full ranking puts them first.
    assert repo.search_best(db_session, q="going")[0]["video_id"] in {"native_old", "caption_old"}

    monkeypatch.setattr(repository, "_estimated_matches", lambda *_args: multiple * repository.COMMON_QUERY_MATCHES)
    rows = repo.search_best(db_session, q="going")
    # Both scan strategies must rank the same newest video per source.
    assert {row["video_id"] for row in rows} == {"native_new", "caption_new"}
    # Date order and filtered searches keep every match.
    assert {row["video_id"] for row in repo.search_best(db_session, q="going", sort_by="date_desc")} == {
        "native_old",
        "native_new",
        "caption_old",
        "caption_new",
    }
    filtered = repo.search_best(db_session, q="going", filters={"date_from": "2000-01-01"})
    assert {row["video_id"] for row in filtered} == {"native_old", "native_new", "caption_old", "caption_new"}


def test_common_query_chooses_the_scan_per_source(monkeypatch):
    import app.search.segment_repository as repository

    # Wide native window and narrow caption window on the same request.
    estimates = iter([30_000, 300_000])
    monkeypatch.setattr(repository, "_estimated_matches", lambda *_args: next(estimates))
    db = FakeDB([])
    SearchRepository().search_best(db, q="going")
    assert len(db.calls) == 1  # No separate count of videos with segments.
    sql = str(db.calls[0]["statement"])
    assert "(s.video_id IN (" in sql
    assert "ys.youtube_transcript_id = ANY(ARRAY(" in sql


def test_rare_query_is_not_capped():
    db = FakeDB([])
    SearchRepository().search_best(db, q="needle")
    statements = [str(call["statement"]) for call in db.calls]
    assert len(statements) == 3
    assert all("EXPLAIN (FORMAT JSON)" in sql for sql in statements[:2])
    assert ":native_estimate" not in statements[-1]
    assert ":caption_estimate" not in statements[-1]

    db = FakeDB([])
    SearchRepository().search_best(db, q="needle", sort_by="date_desc")
    assert len(db.calls) == 1
