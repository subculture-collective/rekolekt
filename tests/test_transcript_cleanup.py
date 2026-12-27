import uuid

import pytest
from sqlalchemy import text

from app.archive.enrichment_exporter import export_enrichment_input
from app.archive.public_labels import PUBLIC_ASSIGNMENT
from app.archive.stream_start import decide_start, find_greeting, refresh_stream_start
from app.dictionary import Replacer, sync_dictionary
from app.search.segment_repository import SearchRepository
from app.settings import settings
from app.transcript_cleanup import clean_transcript
from tests.test_clip_handoff import add_captions, add_video, add_whisper

GREETING = [
    "What's going on everybody?",
    "Ladies and gentlemen, boys, girls and Enbies, I hope everyone is having a fantastic one",
    "because today is a beautiful day. Coming to you live from sunny Los Angeles, California.",
]
MINUTE = 60_000


def stream(start_ms, *, before=("[Music]", "late night in the city"), after="Let's talk about tariffs"):
    """A transcript with sparse pre-show lines, a greeting at ``start_ms`` and talk after it."""
    lines = [(i * 2 * MINUTE, before[i % len(before)]) for i in range(start_ms // (2 * MINUTE))]
    lines += [(start_ms + i * 5000, value) for i, value in enumerate(GREETING)]
    return lines + [(start_ms + 30_000 + i * 10_000, after) for i in range(30)]


def rows(lines):
    return [(start, start + 4000, value) for start, value in lines]


def test_greeting_is_placed_on_its_first_words():
    assert find_greeting(stream(12 * MINUTE), "hasanara")[1] == 12 * MINUTE
    assert find_greeting(stream(12 * MINUTE), "generic") == (0, 0)


def test_only_an_undisputed_greeting_hides_text():
    clean = stream(12 * MINUTE)
    assert decide_start(clean, [], "hasanara").status == "auto"
    assert decide_start(clean, stream(12 * MINUTE + 8000), "hasanara").start_ms == 12 * MINUTE
    # The two transcripts disagree, so the earlier one is only suggested.
    disputed = decide_start(clean, stream(8 * MINUTE), "hasanara")
    assert (disputed.status, disputed.start_ms, disputed.suggested_ms) == ("review", None, 8 * MINUTE)
    assert decide_start(stream(31 * MINUTE), [], "hasanara").status == "review"
    # Steady speech long before the greeting means the show had already begun.
    talking = sorted(stream(15 * MINUTE) + [(i * 5000, "so this bill would raise the wage") for i in range(130)])
    assert decide_start(talking, [], "hasanara").status == "review"
    assert decide_start([(0, "Okay so where were we")], [], "hasanara").status == "none"
    assert decide_start([], [], "hasanara").status == "none"


@pytest.fixture
def recording(db_session, monkeypatch):
    monkeypatch.setattr(settings, "ARCHIVE_EDITORIAL_PRESET", "hasanara")
    video = str(uuid.uuid4())
    add_video(db_session, video, duration=3 * 3600)
    add_whisper(db_session, video, rows(stream(12 * MINUTE)))
    return db_session, video


def start_of(db, video):
    return tuple(
        db.execute(text("SELECT content_start_status, content_start_ms FROM videos WHERE id = :v"), {"v": video}).one()
    )


def test_manual_start_survives_a_new_transcript(recording):
    db, video = recording
    clean_transcript(db, video, "whisper")
    assert start_of(db, video) == ("auto", 12 * MINUTE)
    db.execute(
        text("UPDATE videos SET content_start_ms = 5, content_start_status = 'manual' WHERE id = :v"), {"v": video}
    )
    clean_transcript(db, video, "whisper")
    assert start_of(db, video) == ("manual", 5)
    db.execute(text("UPDATE videos SET title = 'HasanAbi May 1, 2026 Part 2' WHERE id = :v"), {"v": video})
    refresh_stream_start(db, video, force=True)
    assert start_of(db, video) == ("none", None)


@pytest.mark.parametrize("method", ["search_best", "search_native", "search_youtube"])
@pytest.mark.parametrize("mode", ["topic", "exact_phrase"])
def test_search_skips_the_preshow(recording, method, mode):
    db, video = recording
    if method == "search_youtube":
        add_captions(db, video, rows(stream(12 * MINUTE)))
    search = getattr(SearchRepository(), method)
    filters = {"match_mode": mode}
    assert search(db, "late night", filters=filters)
    refresh_stream_start(db, video)
    assert search(db, "late night", filters=filters) == []
    assert search(db, "tariffs", filters=filters)
    db.execute(text("UPDATE videos SET title = 'late night' WHERE id = :v"), {"v": video})
    titles = search(db, "late night", filters=filters)
    assert titles and min(row["start_ms"] for row in titles) == 12 * MINUTE


def test_chapters_enrichment_and_topics_skip_the_preshow(client, recording):
    db, video = recording
    refresh_stream_start(db, video)
    chapters = client.get(f"/videos/{video}/chapters").json()["chapters"]
    assert chapters and min(chapter["start_ms"] for chapter in chapters) >= 12 * MINUTE
    for index, (start, end) in enumerate([(0, 2), (2, 14), (14, 180)]):
        db.execute(
            text("""
                INSERT INTO archive_video_chapters (video_id, chapter_index, start_ms, end_ms, title, status, source)
                VALUES (:v, :i, :s, :e, 'Chapter', 'published', 'automatic')
            """),
            {"v": video, "i": index, "s": start * MINUTE, "e": end * MINUTE},
        )
    chapters = client.get(f"/videos/{video}/chapters").json()["chapters"]
    assert [chapter["start_ms"] for chapter in chapters] == [12 * MINUTE, 14 * MINUTE]
    assert client.get(f"/videos/{video}").json()["content_start_ms"] == 12 * MINUTE

    packet = export_enrichment_input(db, pipeline_version="test", video_ids=[video])
    assert "late night" not in " ".join(block.text for block in packet.episodes[0].blocks)

    label = db.execute(
        text(
            "INSERT INTO archive_labels (slug, label, kind, status, source) "
            "VALUES ('night','Night','topic','published','admin') RETURNING id"
        )
    ).scalar_one()
    for start in (MINUTE, 20 * MINUTE):
        db.execute(
            text("""
                INSERT INTO archive_label_assignments
                    (label_id, video_id, unit_type, start_ms, end_ms, status, publish_tier, source, assignment_key)
                VALUES (:l, :v, 'window', :s, :s + 120000, 'admin_approved', 'gold', 'admin', :k)
            """),
            {"l": label, "v": video, "s": start, "k": str(start)},
        )
    visible = db.execute(text(f"SELECT a.start_ms FROM archive_label_assignments a WHERE {PUBLIC_ASSIGNMENT}"))
    assert visible.scalars().all() == [20 * MINUTE]


def test_replacer_matches_whole_phrases_once():
    replace = Replacer(
        [
            {"term": "Enbies", "heard": ["MBS", "NBs"], "case_sensitive": True},
            {"term": "boys, girls and Enbies", "heard": ["boys girls and MPs"]},
            {"term": "El-Sayed", "heard": ["Elsa Ed", "el say'd"]},
            {"term": "HasanAbi", "heard": ["Hasan Abi", "hasanabi"]},
        ]
    )
    assert replace("Boys, girls, and MPs") == "boys, girls and Enbies"
    assert replace("Boys, girls and MPs, the MPs voted") == "boys, girls and Enbies, the MPs voted"
    assert replace("girls and MBS, mbs") == "girls and Enbies, mbs"
    assert replace("Abdul elsa-ed's plan; el say\u2019d; Elsa education") == (
        "Abdul El-Sayed's plan; El-Sayed; Elsa education"
    )
    assert replace("hasan abi and HasanAbi") == "HasanAbi and HasanAbi"
    assert Replacer([])("text") == "text"
    # A longer phrase that does not match must not hide a shorter one, and quotes count as the first character.
    quoted = Replacer([{"term": "A", "heard": ["'tis new day", "zoran"]}, {"term": "B", "heard": ["zoran mom donnie"]}])
    assert quoted("(Zoran) zoran, mom donnie \u2019tis new day zorans") == "(A) B A zorans"


@pytest.fixture
def admin(client, db_session):
    user = {"id": uuid.uuid4(), "role": "admin", "name": "admin"}
    db_session.execute(text("INSERT INTO users(id,role,name) VALUES (:id,:role,:name)"), user)
    current = {"user": user}
    from unittest.mock import patch

    with patch("app.security.require_auth", lambda request, db: current["user"]):
        yield client, db_session, current


def segment_texts(db, video):
    return (
        db.execute(text("SELECT text FROM segments WHERE video_id = :v ORDER BY start_ms"), {"v": video})
        .scalars()
        .all()
    )


def apply_all(client):
    changed = 0
    while True:
        result = client.post("/admin/transcripts/dictionary/apply").json()
        changed += result["changed"]
        if not result["remaining"]:
            return changed


def test_dictionary_corrects_existing_text_and_undoes_it(admin):
    client, db, _ = admin
    video = str(uuid.uuid4())
    add_video(db, video, duration=20)
    original = ["Abdul Elsa Ed won", "nothing here", "I like Elsa"]
    add_whisper(db, video, [(i * 1000, i * 1000 + 900, value) for i, value in enumerate(original)])
    url = "/admin/transcripts/dictionary"
    body = {"term": "El-Sayed", "heard": ["Elsa Ed"], "note": "Michigan Senate candidate"}

    shown = client.post(f"{url}/preview", json=body).json()
    assert (shown["segments"], shown["recordings"]) == (1, 1)
    assert shown["samples"][0]["after"] == "Abdul El-Sayed won"
    assert segment_texts(db, video) == original

    created = client.post(url, json=body)
    assert created.status_code == 201, created.text
    assert apply_all(client) == 1 and apply_all(client) == 0
    assert segment_texts(db, video)[0] == "Abdul El-Sayed won"
    assert SearchRepository().search_native(db, "El-Sayed")
    full = db.execute(text("SELECT full_text FROM transcripts WHERE video_id = :v"), {"v": video}).scalar()
    assert full.startswith("Abdul El-Sayed won")
    assert client.get(url).json()["corrected_segments"] == 1

    entry = created.json()["id"]
    changed = client.put(f"{url}/{entry}", json={**body, "term": "El\u2011Sayed"})
    assert changed.status_code == 200 and apply_all(client) == 1
    assert segment_texts(db, video)[0] == "Abdul El\u2011Sayed won"
    assert client.delete(f"{url}/{entry}").status_code == 204
    assert apply_all(client) == 1
    assert segment_texts(db, video) == original
    assert client.get(url).json() == {"items": [], "corrected_segments": 0}
    assert db.execute(text("SELECT count(*) FROM audit_logs WHERE action LIKE 'dictionary.%'")).scalar() == 3


def test_dictionary_rejects_unusable_entries(admin):
    client, _, current = admin
    url = "/admin/transcripts/dictionary"
    assert client.post(url, json={"term": "Enbies", "heard": ["and the"]}).status_code == 422
    assert client.post(url, json={"term": "Enbies", "heard": ["Enbies"]}).status_code == 422
    assert client.post(url, json={"term": "Enbies"}).status_code == 201
    assert client.post(url, json={"term": "enbies"}).status_code == 422
    current["user"] = {**current["user"], "role": "user"}
    for call in (client.get(url), client.post(f"{url}/apply"), client.get("/admin/transcripts/stream-starts")):
        assert call.status_code == 403


def test_accepted_correction_wins_and_new_transcripts_are_corrected(admin):
    _, db, _ = admin
    db.execute(text("INSERT INTO dictionary_entries (term, heard) VALUES ('El-Sayed', '{Elsa Ed}')"))
    video = str(uuid.uuid4())
    add_video(db, video, duration=20)
    add_whisper(db, video, [(0, 900, "Elsa Ed one"), (1000, 1900, "Elsa Ed two")])
    db.execute(
        text("""
            INSERT INTO segment_corrections (video_id, source, start_ms, end_ms, original_sha256, original_text,
                corrected_text, status, accepted_at)
            VALUES (:v, 'whisper', 0, 900, repeat('a', 64), 'x', 'Elsa Ed one', 'accepted', now())
        """),
        {"v": video},
    )
    assert sync_dictionary(db)["changed"] == 1
    assert segment_texts(db, video) == ["Elsa Ed one", "El-Sayed two"]

    db.execute(text("DELETE FROM segments WHERE video_id = :v"), {"v": video})
    add_captions(db, video, [(0, 900, "elsa ed three")])
    clean_transcript(db, video, "whisper")
    clean_transcript(db, video, "youtube")
    assert db.execute(text("SELECT source, corrected_text FROM dictionary_edits")).all() == [
        ("youtube", "El-Sayed three")
    ]


def test_admin_reviews_stream_starts(admin, recording):
    client, db, _ = admin
    _, video = recording
    add_captions(db, video, rows(stream(8 * MINUTE)))
    refresh_stream_start(db, video)
    url = "/admin/transcripts/stream-starts"
    page = client.get(url).json()
    assert page["counts"] == {"review": 1} and page["total"] == 1
    assert page["items"][0]["suggested_ms"] == 8 * MINUTE and page["items"][0]["content_start_ms"] is None
    assert client.put(f"{url}/{video}", json={"start_ms": 99_999_999}).status_code == 422
    assert client.put(f"{url}/{uuid.uuid4()}", json={"start_ms": 0}).status_code == 404
    saved = client.put(f"{url}/{video}", json={"start_ms": 12 * MINUTE}).json()
    assert (saved["status"], saved["content_start_ms"]) == ("manual", 12 * MINUTE)
    assert saved["opening"].startswith("What's going on everybody?")
    assert client.delete(f"{url}/{video}").json()["status"] == "review"
