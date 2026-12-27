"""Admin-owned archive entities, evidence and editorial history."""

import uuid
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import text

from ..archive.entity_sql import LABEL_FAMILY
from ..archive.labeling.normalization import normalized_alias, slugify_label
from ..archive.labeling.repository import assignment_key
from ..archive.public_labels import PUBLIC_LABEL
from ..cache import invalidate_cache_pattern
from ..db import get_db
from ..exceptions import NotFoundError, ValidationError
from ..schemas import ArchiveLabelResponse
from ..security import ROLE_ADMIN, require_role
from .archive import _fetch_all_rows, _fetch_first_row, _insert_label_feedback

router = APIRouter(prefix="/admin/archive/entities", tags=["Archive editorial"])
EntityKind = Literal["topic", "person", "series", "category", "event", "game", "org", "meme", "place", "issue"]
EntityStatus = Literal["candidate", "review", "published", "hidden", "rejected"]
Admin = Depends(require_role(ROLE_ADMIN))


class Entity(ArchiveLabelResponse):
    parent_id: uuid.UUID | None = None
    canonical_id: uuid.UUID | None = None


class EntityPage(BaseModel):
    items: list[Entity]
    has_more: bool


class EntityAlias(BaseModel):
    alias: str = Field(min_length=1, max_length=200)
    status: Literal["active", "inactive"] = "active"
    is_ambiguous: bool = False


class EntityDetail(Entity):
    aliases: list[EntityAlias]
    history: list[dict[str, Any]]
    publication_approved: bool


class EditorialChange(BaseModel):
    reason: str | None = Field(default=None, max_length=1000)


class EntityCreate(EditorialChange):
    label: str = Field(min_length=1, max_length=200)
    kind: EntityKind
    description: str | None = Field(default=None, max_length=2000)
    parent_id: uuid.UUID | None = None


class EntityUpdate(EditorialChange):
    label: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    parent_id: uuid.UUID | None = None
    status: EntityStatus | None = None
    approve_publication: bool = False


class AliasUpdate(EntityAlias, EditorialChange):
    pass


class EntityMerge(EditorialChange):
    target_id: uuid.UUID


class AssignmentPromotion(EditorialChange):
    tier: Literal["gold", "silver"]


class AssignmentModeration(EditorialChange):
    action: Literal["hide", "reject"]


class ManualEvidence(EditorialChange):
    video_id: uuid.UUID
    start_ms: int = Field(ge=0, le=2147483647)
    person_role: Literal["subject", "mentioned", "guest", "caller", "host"] | None = None


def _id(value):
    return str(value) if value is not None else None


def _fetch(db, query, **params):
    return _fetch_first_row(db.execute(text(query), params))


def _lock_editorial(db) -> None:
    # A short shared lock makes cross-entity alias and graph checks atomic.
    db.execute(text("SELECT pg_advisory_xact_lock(1048273001)"))


def _entity(db, label_id, *, lock=False):
    row = _fetch(
        db,
        f"SELECT * FROM archive_labels WHERE id = :label_id {'FOR UPDATE' if lock else ''}",
        label_id=str(label_id),
    )
    if row is None:
        raise NotFoundError(f"Archive entity {label_id} not found", resource_type="archive_label")
    return row


def _editable(row):
    if row["status"] == "merged":
        raise ValidationError("Undo the merge before editing this entity")


def _slug(label):
    if not normalized_alias(label):
        raise ValidationError("Name must contain a letter or digit", field="label")
    return slugify_label(label)


def _check_name(db, label, label_id=None):
    slug = _slug(label)
    conflict = _fetch(
        db,
        """
        SELECT id FROM archive_labels WHERE slug = :slug AND id IS DISTINCT FROM CAST(:id AS uuid)
        UNION ALL
        SELECT label_id FROM archive_label_aliases
        WHERE normalized_alias = :alias AND status = 'active' AND NOT is_ambiguous
          AND label_id IS DISTINCT FROM CAST(:id AS uuid)
        LIMIT 1
    """,
        slug=slug,
        alias=normalized_alias(label),
        id=_id(label_id),
    )
    if conflict:
        raise ValidationError("An entity already owns this name or exact alias", field="label")
    return slug


def _check_parent(db, parent_id, label_id):
    if parent_id is None:
        return
    _editable(_entity(db, parent_id))
    conflict = _fetch(
        db,
        """
        WITH RECURSIVE lineage(id, next_id) AS (
            SELECT id, CASE WHEN status = 'merged' THEN canonical_id ELSE parent_id END
            FROM archive_labels WHERE id = :parent
            UNION
            SELECT l.id, CASE WHEN l.status = 'merged' THEN l.canonical_id ELSE l.parent_id END
            FROM archive_labels l JOIN lineage ON lineage.next_id = l.id
        )
        SELECT id FROM lineage WHERE id = :label_id
    """,
        parent=str(parent_id),
        label_id=_id(label_id),
    )
    if conflict:
        raise ValidationError("This relationship would create an entity cycle", field="parent_id")


def _alias(db, label_id, key):
    return _fetch(
        db,
        """
        SELECT alias, status, is_ambiguous, source FROM archive_label_aliases
        WHERE label_id = :label_id AND normalized_alias = :key
    """,
        label_id=str(label_id),
        key=key,
    )


def _write_alias(db, label_id, key, values):
    if values is None:
        db.execute(
            text("""
            DELETE FROM archive_label_aliases WHERE label_id = :label_id AND normalized_alias = :key
        """),
            {"label_id": str(label_id), "key": key},
        )
        return
    db.execute(
        text("""
        INSERT INTO archive_label_aliases (label_id, normalized_alias, alias, status, is_ambiguous, source)
        VALUES (:label_id, :key, :alias, :status, :is_ambiguous, :source)
        ON CONFLICT (label_id, normalized_alias) DO UPDATE SET alias = EXCLUDED.alias,
            status = EXCLUDED.status, is_ambiguous = EXCLUDED.is_ambiguous, source = EXCLUDED.source
    """),
        {"label_id": str(label_id), "key": key, **values},
    )


def _fields(row):
    return {name: row[name] for name in ("label", "slug", "description", "status")} | {
        "parent_id": _id(row["parent_id"]),
        "canonical_id": _id(row["canonical_id"]),
    }


def _write_fields(db, label_id, fields):
    db.execute(
        text("""
        UPDATE archive_labels SET label = :label, slug = :slug, description = :description,
            status = :status, parent_id = :parent_id, canonical_id = :canonical_id, updated_at = now()
        WHERE id = :label_id
    """),
        {**fields, "label_id": str(label_id)},
    )


def _record(db, label_id, action, old, new, reason, user, assignment_id=None):
    return _insert_label_feedback(
        db,
        label_id=label_id,
        assignment_id=assignment_id,
        action=action,
        old_value=old,
        new_value=new,
        reason=reason,
        user=user,
    )


def _publication_approved(db, label_id):
    return db.execute(
        text(f"SELECT ({PUBLIC_LABEL}) FROM archive_labels l WHERE l.id = :id"), {"id": str(label_id)}
    ).scalar_one()


def _detail(db, label_id):
    row = _entity(db, label_id)
    aliases = _fetch_all_rows(
        db.execute(
            text("""
        SELECT alias, status, is_ambiguous FROM archive_label_aliases
        WHERE label_id = :label_id ORDER BY normalized_alias
    """),
            {"label_id": str(label_id)},
        )
    )
    history = _fetch_all_rows(
        db.execute(
            text("""
        SELECT id, action, old_value, new_value, reason, user_id, created_at
        FROM archive_label_feedback WHERE label_id = :label_id
          AND (user_id IS NOT NULL OR action LIKE 'editorial_%' OR new_value->>'review_origin' = 'editorial')
        ORDER BY id DESC LIMIT 30
    """),
            {"label_id": str(label_id)},
        )
    )
    return EntityDetail(
        **row, aliases=aliases, history=history, publication_approved=_publication_approved(db, label_id)
    )


def _commit(db, label_id):
    result = _detail(db, label_id)
    db.commit()
    invalidate_cache_pattern("video:*")
    return result


@router.get("", response_model=EntityPage)
def list_entities(
    q: str = Query("", max_length=200),
    kind: EntityKind | None = None,
    status: str | None = Query(None, max_length=20),
    limit: int = Query(25, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db=Depends(get_db),
    user=Admin,
):
    clauses = []
    params: dict[str, Any] = {"limit": limit + 1, "offset": offset}
    if kind:
        clauses.append("l.kind = :kind")
        params["kind"] = kind
    if status:
        clauses.append("l.status = :status")
        params["status"] = status
    if q.strip():
        clauses.append("""(l.label ILIKE :query OR l.slug ILIKE :query OR CAST(l.id AS text) = :exact
             OR EXISTS (SELECT 1 FROM archive_label_aliases a WHERE a.label_id = l.id AND a.alias ILIKE :query))""")
        params.update(query=f"%{q.strip()}%", exact=q.strip())
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = _fetch_all_rows(
        db.execute(
            text(f"""
        SELECT l.* FROM archive_labels l {where}
        ORDER BY l.updated_at DESC, l.id LIMIT :limit OFFSET :offset
    """),
            params,
        )
    )
    return EntityPage(items=[Entity(**row) for row in rows[:limit]], has_more=len(rows) > limit)


@router.get("/{label_id}", response_model=EntityDetail)
def get_entity(label_id: uuid.UUID, db=Depends(get_db), user=Admin):
    return _detail(db, label_id)


@router.post("", response_model=EntityDetail, status_code=201)
def create_entity(payload: EntityCreate, db=Depends(get_db), user=Admin):
    _lock_editorial(db)
    label = payload.label.strip()
    slug = _check_name(db, label)
    _check_parent(db, payload.parent_id, None)
    row = _fetch(
        db,
        """
        INSERT INTO archive_labels (label, slug, kind, description, parent_id, source, status)
        VALUES (:label, :slug, :kind, :description, :parent_id, 'admin', 'review')
        ON CONFLICT (slug) DO NOTHING RETURNING *
    """,
        label=label,
        slug=slug,
        kind=payload.kind,
        description=payload.description,
        parent_id=_id(payload.parent_id),
    )
    if row is None:
        raise ValidationError("This entity name was claimed while you were editing", field="label")
    _record(db, row["id"], "create", {}, _fields(row), payload.reason, user)
    return _commit(db, row["id"])


@router.patch("/{label_id}", response_model=EntityDetail)
def update_entity(label_id: uuid.UUID, payload: EntityUpdate, db=Depends(get_db), user=Admin):
    _lock_editorial(db)
    row = _entity(db, label_id, lock=True)
    _editable(row)
    old = _fields(row)
    new = dict(old)
    edits = payload.model_dump(exclude_unset=True, exclude={"reason", "approve_publication"})
    alias_change = None
    if edits.get("label") is not None and edits["label"].strip() != old["label"]:
        new.update(label=edits["label"].strip(), slug=_check_name(db, edits["label"], label_id))
        if new["slug"] != old["slug"]:
            key = normalized_alias(old["slug"])
            previous_alias = _alias(db, label_id, key)
            # Preserve an editor's existing ambiguity or inactive decision.
            if previous_alias is None:
                _check_name(db, old["slug"], label_id)
                added = {"alias": old["slug"], "status": "active", "is_ambiguous": False, "source": "admin"}
                _write_alias(db, label_id, key, added)
                alias_change = {"key": key, "old": None, "new": added}
    if "description" in edits:
        new["description"] = edits["description"]
    if "parent_id" in edits and _id(edits["parent_id"]) != old["parent_id"]:
        _check_parent(db, edits["parent_id"], label_id)
        new["parent_id"] = _id(edits["parent_id"])
    if edits.get("status") is not None:
        new["status"] = edits["status"]
    if payload.approve_publication:
        if edits.get("status") not in {None, "published"}:
            raise ValidationError("Publication approval requires published status", field="status")
        new["status"] = "published"
    approval_changed = new["status"] == "published" and (
        old["status"] != "published" or (payload.approve_publication and not _publication_approved(db, label_id))
    )
    if old != new or approval_changed:
        _write_fields(db, label_id, new)
        feedback = _record(
            db, label_id, "editorial_update", old, new | {"alias_change": alias_change}, payload.reason, user
        )
        if approval_changed:
            _record(
                db,
                label_id,
                "publish",
                {"status": old["status"]},
                {"status": new["status"], "editorial_change_id": str(feedback.scalar_one())},
                payload.reason,
                user,
            )
    return _commit(db, label_id)


@router.put("/{label_id}/aliases", response_model=EntityDetail)
def update_alias(label_id: uuid.UUID, payload: AliasUpdate, db=Depends(get_db), user=Admin):
    _lock_editorial(db)
    _editable(_entity(db, label_id, lock=True))
    key = normalized_alias(payload.alias)
    if not key:
        raise ValidationError("Alias must contain a letter or digit", field="alias")
    if payload.status == "active" and not payload.is_ambiguous:
        _check_name(db, payload.alias, label_id)
    old = _alias(db, label_id, key)
    new = {
        "alias": payload.alias.strip(),
        "status": payload.status,
        "is_ambiguous": payload.is_ambiguous,
        "source": "admin",
    }
    if old != new:
        _write_alias(db, label_id, key, new)
        _record(db, label_id, "editorial_alias", {"alias": old}, {"key": key, "alias": new}, payload.reason, user)
    return _commit(db, label_id)


@router.post("/{label_id}/merge", response_model=EntityDetail)
def merge_entity(label_id: uuid.UUID, payload: EntityMerge, db=Depends(get_db), user=Admin):
    _lock_editorial(db)
    source = _entity(db, label_id, lock=True)
    target = _entity(db, payload.target_id, lock=True)
    if source["status"] == "merged" and source["canonical_id"] == target["id"]:
        return _commit(db, label_id)
    _editable(source)
    if source["kind"] != target["kind"] or not _publication_approved(db, target["id"]):
        raise ValidationError("Choose a published canonical entity of the same kind", field="target_id")
    _check_parent(db, target["id"], label_id)
    old = _fields(source)
    new = old | {"status": "merged", "canonical_id": str(target["id"])}
    _write_fields(db, label_id, new)
    _record(db, label_id, "editorial_merge", old, new, payload.reason, user)
    return _commit(db, label_id)


def _assignment(db, label_id, assignment_id):
    row = _fetch(
        db,
        f"""
        SELECT a.id, a.status, a.publish_tier, a.evidence, a.evidence_count
        FROM archive_label_assignments a JOIN archive_labels l ON l.id = :label_id
        WHERE a.id = :assignment_id AND a.label_id IN ({LABEL_FAMILY}) FOR UPDATE OF a
    """,
        label_id=str(label_id),
        assignment_id=str(assignment_id),
    )
    if row is None:
        raise NotFoundError(
            f"Assignment {assignment_id} not found on this entity", resource_type="archive_label_assignment"
        )
    return row


def _assignment_state(row):
    return {"status": row["status"], "publish_tier": row["publish_tier"]}


def _write_assignment_state(db, assignment_id, state):
    db.execute(
        text("""
        UPDATE archive_label_assignments SET status = :status, publish_tier = :publish_tier, updated_at = now()
        WHERE id = :id
    """),
        {**state, "id": str(assignment_id)},
    )


@router.post("/{label_id}/assignments", response_model=EntityDetail, status_code=201)
def add_manual_evidence(label_id: uuid.UUID, payload: ManualEvidence, db=Depends(get_db), user=Admin):
    _lock_editorial(db)
    label = _entity(db, label_id, lock=True)
    _editable(label)
    if payload.person_role and label["kind"] != "person":
        raise ValidationError("Only person evidence can specify a role", field="person_role")
    cue = _fetch(
        db,
        """
        SELECT cue.* FROM (
            SELECT id, start_ms, end_ms, text, 'whisper' AS source, 0 AS priority
            FROM segments WHERE video_id = :video_id AND start_ms <= :start_ms AND end_ms > :start_ms
            UNION ALL
            SELECT ys.id, ys.start_ms, ys.end_ms, ys.text, 'youtube', 1
            FROM youtube_segments ys JOIN youtube_transcripts yt ON yt.id = ys.youtube_transcript_id
            WHERE yt.video_id = :video_id AND ys.start_ms <= :start_ms AND ys.end_ms > :start_ms
        ) cue
        WHERE length(btrim(cue.text)) > 0
        ORDER BY priority, start_ms DESC, id LIMIT 1
    """,
        video_id=str(payload.video_id),
        start_ms=payload.start_ms,
    )
    if cue is None:
        raise ValidationError("Choose a timestamp inside a transcript cue on this VOD", field="start_ms")
    key = assignment_key(
        str(label_id), str(payload.video_id), "segment", "admin", cue["start_ms"], cue["end_ms"], None, None
    )
    row = _fetch(
        db,
        """
        INSERT INTO archive_label_assignments (
            label_id, video_id, unit_type, segment_id, segment_source, start_ms, end_ms,
            status, publish_tier, evidence_count, evidence, source, assignment_key
        ) VALUES (
            :label_id, :video_id, 'segment', :segment_id, :segment_source, :start_ms, :end_ms,
            'candidate', 'bronze', 1, jsonb_build_array(jsonb_strip_nulls(jsonb_build_object(
                'text', CAST(:quote AS text), 'person_role', CAST(:person_role AS text)
            ))), 'admin', :key
        ) ON CONFLICT (assignment_key) DO NOTHING RETURNING id
    """,
        label_id=str(label_id),
        video_id=str(payload.video_id),
        segment_id=cue["id"],
        segment_source=cue["source"],
        start_ms=cue["start_ms"],
        end_ms=cue["end_ms"],
        quote=cue["text"],
        key=key,
        person_role=payload.person_role,
    )
    if row is None:
        raise ValidationError("This transcript cue is already attached to the entity", field="start_ms")
    _record(
        db,
        label_id,
        "editorial_attach",
        {"status": "shadow", "publish_tier": "bronze"},
        {"status": "candidate", "publish_tier": "bronze"},
        payload.reason,
        user,
        assignment_id=row["id"],
    )
    return _commit(db, label_id)


@router.post("/{label_id}/assignments/{assignment_id}/promote", response_model=EntityDetail)
def promote_assignment(
    label_id: uuid.UUID, assignment_id: uuid.UUID, payload: AssignmentPromotion, db=Depends(get_db), user=Admin
):
    _lock_editorial(db)
    label = _entity(db, label_id, lock=True)
    _editable(label)
    if label["status"] in {"hidden", "rejected"}:
        raise ValidationError("Return this entity to review before promoting evidence")
    row = _assignment(db, label_id, assignment_id)
    if not row["evidence_count"] or not row["evidence"]:
        raise ValidationError("Add supporting evidence before promoting the assignment")
    old = _assignment_state(row)
    new = {"status": "admin_approved", "publish_tier": payload.tier}
    if old != new:
        _write_assignment_state(db, assignment_id, new)
        _record(db, label_id, "editorial_promote", old, new, payload.reason, user, assignment_id=assignment_id)
    return _commit(db, label_id)


@router.post("/{label_id}/assignments/{assignment_id}/moderate", response_model=EntityDetail)
def moderate_assignment(
    label_id: uuid.UUID, assignment_id: uuid.UUID, payload: AssignmentModeration, db=Depends(get_db), user=Admin
):
    _lock_editorial(db)
    _editable(_entity(db, label_id, lock=True))
    row = _assignment(db, label_id, assignment_id)
    old = _assignment_state(row)
    new = old | {"status": "shadow" if payload.action == "hide" else "rejected"}
    if old != new:
        _write_assignment_state(db, assignment_id, new)
        _record(db, label_id, "editorial_moderate", old, new, payload.reason, user, assignment_id=assignment_id)
    return _commit(db, label_id)


@router.post("/{label_id}/undo", response_model=EntityDetail)
def undo_entity_change(label_id: uuid.UUID, payload: EditorialChange, db=Depends(get_db), user=Admin):
    _lock_editorial(db)
    current = _entity(db, label_id, lock=True)
    change = _fetch(
        db,
        """
        SELECT f.id, f.action, f.old_value, f.new_value, f.assignment_id FROM archive_label_feedback f
        WHERE f.label_id = :label_id
          AND f.action IN ('editorial_update', 'editorial_alias', 'editorial_merge', 'editorial_promote', 'editorial_moderate', 'editorial_attach')
          AND NOT EXISTS (SELECT 1 FROM archive_label_feedback u WHERE u.label_id = f.label_id
              AND u.action = 'editorial_undo' AND u.new_value->>'undo_id' = CAST(f.id AS text))
        ORDER BY f.id DESC LIMIT 1
    """,
        label_id=str(label_id),
    )
    if change is None:
        raise ValidationError("There is no editorial change to undo")
    old, new = change["old_value"], change["new_value"]
    if change["assignment_id"] is not None:
        row = _assignment(db, label_id, change["assignment_id"])
        if _assignment_state(row) != new:
            raise ValidationError("The assignment changed after this edit")
        _write_assignment_state(db, change["assignment_id"], old)
    elif change["action"] == "editorial_alias":
        if _alias(db, label_id, new["key"]) != new["alias"]:
            raise ValidationError("The alias changed after this edit")
        if old["alias"] and old["alias"]["status"] == "active" and not old["alias"]["is_ambiguous"]:
            _check_name(db, old["alias"]["alias"], label_id)
        _write_alias(db, label_id, new["key"], old["alias"])
    else:
        alias_change = new.get("alias_change")
        if _fields(current) != {key: value for key, value in new.items() if key != "alias_change"}:
            raise ValidationError("The entity changed after this edit")
        if old["slug"] != current["slug"]:
            _check_name(db, old["slug"], label_id)
        if old["parent_id"] != _id(current["parent_id"]):
            _check_parent(db, old["parent_id"], label_id)
        if alias_change:
            if _alias(db, label_id, alias_change["key"]) != alias_change["new"]:
                raise ValidationError("The previous name alias changed after this edit")
            _write_alias(db, label_id, alias_change["key"], alias_change["old"])
        _write_fields(db, label_id, old)
    _record(
        db,
        label_id,
        "editorial_undo",
        new,
        old | {"undo_id": str(change["id"])},
        payload.reason,
        user,
        assignment_id=change["assignment_id"],
    )
    return _commit(db, label_id)
