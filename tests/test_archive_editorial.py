import uuid

import pytest
from sqlalchemy import text

from app.archive.labeling.pipeline import _load_existing_aliases
from app.archive.public_labels import PUBLIC_LABEL
from app.archive.video_metadata_repository import get_video_metadata_map
from app.exceptions import ValidationError
from app.routes.archive import admin_list_archive_label_assignments
from app.routes.archive_editorial import (
    AliasUpdate,
    AssignmentModeration,
    AssignmentPromotion,
    EditorialChange,
    EntityCreate,
    EntityMerge,
    EntityUpdate,
    ManualEvidence,
    add_manual_evidence,
    create_entity,
    list_entities,
    merge_entity,
    moderate_assignment,
    promote_assignment,
    undo_entity_change,
    update_alias,
    update_entity,
)


@pytest.fixture
def archive_editor(db_session, monkeypatch):
    # Keep this test's writes in the existing rollback-only test transaction.
    monkeypatch.setattr("app.routes.archive_editorial.invalidate_cache_pattern", lambda *_: None)
    return db_session


def test_merge_preserves_original_assignment_and_undo_restores_it(archive_editor):
    db = archive_editor
    key = uuid.uuid4().hex
    video_id = uuid.uuid4()
    job_id = uuid.uuid4()
    db.execute(
        text("INSERT INTO jobs(id,kind,input_url,state) VALUES (:job,'single','https://example.test','completed')"),
        {"job": job_id},
    )
    db.execute(
        text("""
        INSERT INTO videos(id,job_id,youtube_id,idx,title,duration_seconds,state)
        VALUES (:video,:job,:youtube,0,'Interview',600,'completed')
    """),
        {"video": video_id, "job": job_id, "youtube": key[:11]},
    )
    db.execute(
        text("""
        INSERT INTO segments(video_id,start_ms,end_ms,text) VALUES (:video,1000,2000,'The guest described the event')
    """),
        {"video": video_id},
    )
    source = create_entity(EntityCreate(label=f"Guest {key}", kind="person"), db, None)
    target = create_entity(EntityCreate(label=f"Speaker {key}", kind="person"), db, None)
    update_entity(target.id, EntityUpdate(status="published"), db, None)
    with pytest.raises(ValidationError, match="inside a transcript cue"):
        add_manual_evidence(source.id, ManualEvidence(video_id=video_id, start_ms=0), db, None)
    add_manual_evidence(source.id, ManualEvidence(video_id=video_id, start_ms=1100, person_role="guest"), db, None)
    historical = admin_list_archive_label_assignments(source.id, None, 10, 0, db, None).items[0]
    assert historical.evidence == [{"text": "The guest described the event", "person_role": "guest"}]
    promote_assignment(source.id, historical.id, AssignmentPromotion(tier="gold"), db, None)
    merged = merge_entity(source.id, EntityMerge(target_id=target.id), db, None)
    assert merged.canonical_id == target.id
    visible = admin_list_archive_label_assignments(target.id, None, 10, 0, db, None).items[0]
    assert visible.id == historical.id and visible.publish_tier == "gold" and visible.label.id == target.id
    assert (
        db.execute(
            text("SELECT label_id FROM archive_label_assignments WHERE id = :id"), {"id": historical.id}
        ).scalar()
        == source.id
    )
    people = get_video_metadata_map(db, [video_id])[str(video_id)]["people"]
    assert [(person["slug"], person["role"]) for person in people] == [(target.slug, "guest")]
    moderate_assignment(target.id, historical.id, AssignmentModeration(action="hide"), db, None)
    assert not get_video_metadata_map(db, [video_id])[str(video_id)]["people"]
    undo_entity_change(target.id, EditorialChange(reason="Restore evidence"), db, None)
    assert admin_list_archive_label_assignments(target.id, None, 10, 0, db, None).items[0].status == "admin_approved"
    restored = undo_entity_change(source.id, EditorialChange(reason="Separate people"), db, None)
    assert restored.status == "review" and restored.canonical_id is None
    assert admin_list_archive_label_assignments(target.id, None, 10, 0, db, None).items == []


def test_name_history_alias_conflicts_cycle_validation_and_search(archive_editor):
    db = archive_editor
    key = uuid.uuid4().hex
    first = create_entity(EntityCreate(label=f"Housing {key}", kind="topic"), db, None)
    alias = f"Homes and rent {key}"
    second = create_entity(EntityCreate(label=f"Rent {key}", kind="topic", parent_id=first.id), db, None)
    update_entity(second.id, EntityUpdate(status="published"), db, None)
    with pytest.raises(ValidationError, match="cycle"):
        merge_entity(first.id, EntityMerge(target_id=second.id), db, None)
    with pytest.raises(ValidationError, match="cycle"):
        update_entity(first.id, EntityUpdate(parent_id=second.id), db, None)
    update_alias(first.id, AliasUpdate(alias=alias), db, None)
    with pytest.raises(ValidationError, match="owns this name or exact alias"):
        update_alias(second.id, AliasUpdate(alias=alias), db, None)
    update_alias(second.id, AliasUpdate(alias=alias, is_ambiguous=True), db, None)
    page = list_entities(alias, "topic", None, 1, 0, db, None)
    next_page = list_entities(alias, "topic", None, 1, 1, db, None)
    assert page.has_more and not next_page.has_more
    assert {page.items[0].id, next_page.items[0].id} == {first.id, second.id}
    renamed = update_entity(first.id, EntityUpdate(label=f"Housing policy {key}"), db, None)
    assert any(item.alias == first.slug and item.status == "active" for item in renamed.aliases)
    restored = undo_entity_change(first.id, EditorialChange(), db, None)
    assert restored.slug == first.slug and all(item.alias != first.slug for item in restored.aliases)


def test_undo_revokes_the_edits_publication_provenance(archive_editor):
    db = archive_editor
    key = uuid.uuid4().hex
    subject = create_entity(EntityCreate(label=f"Housing {key}", kind="topic"), db, None)
    update_alias(subject.id, AliasUpdate(alias=f"Homes {key}"), db, None)
    params = {"id": subject.id}
    db.execute(text("UPDATE archive_labels SET source='automatic' WHERE id=:id"), params)

    def published():
        return db.execute(text(f"SELECT ({PUBLIC_LABEL}) FROM archive_labels l WHERE l.id=:id"), params).scalar()

    def aliases_enabled():
        return any(row["label_id"] == subject.id for row in _load_existing_aliases(db))

    update_entity(subject.id, EntityUpdate(status="published"), db, None)
    assert published() and aliases_enabled()
    undo_entity_change(subject.id, EditorialChange(), db, None)
    # An automatic status update cannot reactivate an undone editorial approval.
    db.execute(text("UPDATE archive_labels SET status='published' WHERE id=:id"), params)
    assert not published() and not aliases_enabled()
    duplicate = create_entity(EntityCreate(label=f"Other housing {key}", kind="topic"), db, None)
    with pytest.raises(ValidationError, match="published canonical"):
        merge_entity(duplicate.id, EntityMerge(target_id=subject.id), db, None)
    update_entity(subject.id, EntityUpdate(approve_publication=True), db, None)
    assert published() and aliases_enabled()
    restored = undo_entity_change(subject.id, EditorialChange(), db, None)
    assert restored.status == "published" and not restored.publication_approved
    assert not published() and not aliases_enabled()


def test_automatic_recognition_uses_names_and_reversible_merged_spellings(archive_editor):
    db = archive_editor
    key = uuid.uuid4().hex
    first = create_entity(EntityCreate(label=f"Organizing {key}", kind="topic"), db, None)
    second = create_entity(EntityCreate(label=f"Labor {key}", kind="topic"), db, None)
    update_entity(second.id, EntityUpdate(status="published"), db, None)

    def spellings():
        return {r["alias"] for r in _load_existing_aliases(db) if r["label_id"] == second.id}

    assert spellings() == {second.label}
    merge_entity(first.id, EntityMerge(target_id=second.id), db, None)
    assert spellings() == {first.label, second.label}
    undo_entity_change(first.id, EditorialChange(), db, None)
    assert spellings() == {second.label}
    update_alias(second.id, AliasUpdate(alias=second.label, status="inactive"), db, None)
    assert not spellings()
