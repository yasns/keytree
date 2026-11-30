from datetime import datetime
from typing import Any, Literal, NamedTuple, cast

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import ColumnElement, Select, delete, select, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import InstrumentedAttribute, aliased
from tsgauth.fastapi import JWTBearerClaims

from app.authz import require_writable
from app.db.base import SessionDep
from app.db.models import (
    Changeset,
    Key,
    Mode,
    Namespace,
    NamespaceEdge,
    StagedArchival,
    StagedDecommission,
    StagedEdit,
    Subsystem,
)
from app.routers.keys import key_ancestry, key_or_404, keys_by_locator
from app.routers.namespaces import visible_to
from app.routers.user import upsert_app_user

router = APIRouter(
    prefix="/staging",
    dependencies=[Depends(JWTBearerClaims())],
    tags=["staging"],
)


class PendingChild(BaseModel):
    mode_name: str
    """Mode of the alias's namespace whose version this changeset produces."""


class StagedEditIn(BaseModel):
    subsystem_name: str
    namespace_name: str
    mode_name: str
    base_version: int
    proposed_payload: str | None = None
    proposed_children: dict[str, int | PendingChild] | None = None
    """alias -> child key id, or the mode whose staged version fills it."""
    comment: str
    validation_status: Literal["skipped", "passed", "failed"] = "skipped"

    @model_validator(mode="after")
    def _proposes_something(self) -> "StagedEditIn":
        if self.proposed_payload is None and self.proposed_children is None:
            raise ValueError("staged edit must propose a payload or children")
        return self


class ForkIn(StagedEditIn):
    new_mode_name: str = Field(min_length=1, max_length=64, pattern=r"^[a-z0-9_]+$")
    description: str = Field(min_length=1, max_length=255)


class CopyIn(StagedEditIn):
    target_mode_name: str


class ArchivalIn(BaseModel):
    mode_id: int


class DecommissionIn(BaseModel):
    key_id: int


class ProposedChildOut(BaseModel):
    key_id: int
    mode_name: str
    version: int
    label: str


class StagedEditOut(BaseModel):
    id: int
    subsystem_name: str
    namespace_name: str
    mode_name: str
    base_version: int | None
    """Not necessarily the mode's tip. None for a forked mode's v1."""
    expected_version: int
    category: str | None
    visible: bool
    """False for edits on external leaf namespaces, which the UI hides from the changes list."""
    proposed_payload: str | None
    proposed_children: dict[str, ProposedChildOut | PendingChild] | None
    copied_from: ProposedChildOut | None
    based_on: ProposedChildOut | None
    """The fork/copy source, or its previous version otherwise."""
    comment: str
    created_by: str
    validation_status: str


class StagedArchivalOut(BaseModel):
    mode_id: int
    subsystem_name: str
    namespace_name: str
    mode_name: str
    archived: bool


class StagedDecommissionOut(BaseModel):
    key_id: int
    subsystem_name: str
    namespace_name: str
    mode_name: str
    version: int
    label: str
    decommissioned: bool


class ChangesetOut(BaseModel):
    id: int
    created_by: str
    created_at: datetime
    edits: list[StagedEditOut]
    archivals: list[StagedArchivalOut]
    decommissions: list[StagedDecommissionOut]


_EditRow = tuple[StagedEdit, str, str, str, int | None, str | None]
_ArchivalRow = tuple[StagedArchival, str, str, str]
_DecommissionRow = tuple[StagedDecommission, str, str, str, int, str]


StoredChildren = dict[str, int | dict[str, int]]
"""alias -> child key id, or {"mode_id": ...} for the version this changeset stages on that mode."""


def concrete_children(proposed_children: object) -> set[int]:
    """Child key ids actually pinned."""
    children = cast(StoredChildren, proposed_children or {})
    return {child for child in children.values() if isinstance(child, int)}


def pending_children(proposed_children: object) -> dict[str, int]:
    """alias -> mode id, for pending children only."""
    children = cast(StoredChildren, proposed_children or {})
    return {alias: child["mode_id"] for alias, child in children.items() if isinstance(child, dict)}


def _build_children(
    proposed_children: object,
    child_modes: dict[int, ProposedChildOut],
    mode_names: dict[int, str],
) -> dict[str, ProposedChildOut | PendingChild] | None:
    if proposed_children is None:
        return None
    children = cast(StoredChildren, proposed_children)
    return {
        alias: child_modes[child]
        if isinstance(child, int)
        else PendingChild(mode_name=mode_names[child["mode_id"]])
        for alias, child in children.items()
    }


def _build_changeset(
    changeset: Changeset,
    rows: list[_EditRow],
    child_modes: dict[int, ProposedChildOut],
    mode_names: dict[int, str],
    archival_rows: list[_ArchivalRow],
    decommission_rows: list[_DecommissionRow],
) -> ChangesetOut:
    return ChangesetOut(
        id=changeset.id,
        created_by=changeset.created_by,
        created_at=changeset.created_at,
        archivals=[
            StagedArchivalOut(
                mode_id=archival.mode_id,
                subsystem_name=subsystem_name,
                namespace_name=namespace_name,
                mode_name=mode_name,
                archived=archival.archived,
            )
            for archival, subsystem_name, namespace_name, mode_name in archival_rows
        ],
        decommissions=[
            StagedDecommissionOut(
                key_id=decommission.key_id,
                subsystem_name=subsystem_name,
                namespace_name=namespace_name,
                mode_name=mode_name,
                version=version,
                label=label,
                decommissioned=decommission.decommissioned,
            )
            for decommission, subsystem_name, namespace_name, mode_name, version, label in (
                decommission_rows
            )
        ],
        edits=[
            StagedEditOut(
                id=edit.id,
                subsystem_name=subsystem_name,
                namespace_name=namespace_name,
                mode_name=mode_name,
                base_version=base_version,
                expected_version=edit.expected_version,
                category=category,
                visible=category != "external",
                proposed_payload=edit.proposed_payload,
                proposed_children=_build_children(edit.proposed_children, child_modes, mode_names),
                copied_from=child_modes.get(edit.copied_from_key_id)
                if edit.copied_from_key_id is not None
                else None,
                based_on=child_modes.get(aid)
                if (aid := edit.copied_from_key_id or edit.base_key_id) is not None
                else None,
                comment=edit.comment,
                created_by=changeset.created_by,
                validation_status=edit.validation_status,
            )
            for edit, subsystem_name, namespace_name, mode_name, base_version, category in rows
        ],
    )


async def open_changeset(cern_login: str, session: SessionDep) -> Changeset | None:
    return await session.scalar(
        select(Changeset)
        .where(Changeset.created_by == cern_login, Changeset.committed_at.is_(None))
        .with_for_update()
    )


async def _get_or_create_open_changeset(cern_login: str, session: SessionDep) -> Changeset:
    changeset = await open_changeset(cern_login, session)
    if changeset is not None:
        return changeset

    stmt = insert(Changeset).values(created_by=cern_login)
    stmt = stmt.on_conflict_do_nothing(
        index_elements=[Changeset.created_by], index_where=Changeset.committed_at.is_(None)
    )
    _ = await session.execute(stmt)
    await session.commit()
    changeset = await open_changeset(cern_login, session)
    assert changeset is not None
    return changeset


def join_mode_names(
    stmt: Select[Any], mode_id: ColumnElement[int] | InstrumentedAttribute[int]
) -> Select[Any]:
    """mode_id can be any FK column pointing at Mode.id."""
    return (
        stmt.join(Mode, Mode.id == mode_id)
        .join(Namespace, Namespace.id == Mode.namespace_id)
        .join(Subsystem, Subsystem.id == Namespace.subsystem_id)
    )


async def _edit_rows(changeset_id: int, session: SessionDep) -> list[_EditRow]:
    rows = await session.execute(
        join_mode_names(
            select(
                StagedEdit,
                Subsystem.name,
                Namespace.name,
                Mode.name,
                Key.version,
                Namespace.category,
            ),
            StagedEdit.mode_id,
        )
        .outerjoin(Key, Key.id == StagedEdit.base_key_id)
        .where(StagedEdit.changeset_id == changeset_id)
    )
    return list(rows.tuples())


async def _child_modes(rows: list[_EditRow], session: SessionDep) -> dict[int, ProposedChildOut]:
    """Covers proposed children plus fork/copy/base key refs, in one query."""
    key_ids = {
        key_id for edit, *_ in rows for key_id in concrete_children(edit.proposed_children)
    } | {edit.copied_from_key_id for edit, *_ in rows if edit.copied_from_key_id is not None}
    key_ids |= {edit.base_key_id for edit, *_ in rows if edit.base_key_id is not None}
    if not key_ids:
        return {}
    rows_ = await session.execute(
        select(Key.id, Mode.name, Key.version, Key.label)
        .join(Mode, Mode.id == Key.mode_id)
        .where(Key.id.in_(key_ids))
    )
    return {
        key_id: ProposedChildOut(key_id=key_id, mode_name=mode_name, version=version, label=label)
        for key_id, mode_name, version, label in rows_.tuples()
    }


async def _pending_mode_names(rows: list[_EditRow], session: SessionDep) -> dict[int, str]:
    mode_ids = {
        mode_id
        for edit, *_ in rows
        for mode_id in pending_children(edit.proposed_children).values()
    }
    if not mode_ids:
        return {}
    names = await session.execute(select(Mode.id, Mode.name).where(Mode.id.in_(mode_ids)))
    return dict(names.tuples().all())


async def _archival_rows(changeset_id: int, session: SessionDep) -> list[_ArchivalRow]:
    rows = await session.execute(
        join_mode_names(
            select(StagedArchival, Subsystem.name, Namespace.name, Mode.name),
            StagedArchival.mode_id,
        ).where(StagedArchival.changeset_id == changeset_id)
    )
    return list(rows.tuples())


async def _decommission_rows(changeset_id: int, session: SessionDep) -> list[_DecommissionRow]:
    rows = await session.execute(
        join_mode_names(
            select(
                StagedDecommission,
                Subsystem.name,
                Namespace.name,
                Mode.name,
                Key.version,
                Key.label,
            ).join(Key, Key.id == StagedDecommission.key_id),
            Key.mode_id,
        ).where(StagedDecommission.changeset_id == changeset_id)
    )
    return list(rows.tuples())


def effective_flag(staged: bool | None, committed: bool) -> bool:
    """Own-changeset staged toggle overriding committed state, when there is one."""
    return staged if staged is not None else committed


async def retired_key_labels(
    key_ids: set[int], changeset_id: int, session: SessionDep
) -> list[str]:
    """Labels retired by either cause, own-changeset staged toggles overriding committed state."""
    if not key_ids:
        return []
    rows = await session.execute(
        select(
            Key.label,
            Key.decommissioned_at,
            StagedDecommission.decommissioned,
            Mode.archived_at,
            StagedArchival.archived,
        )
        .select_from(Key)
        .join(Mode, Mode.id == Key.mode_id)
        .outerjoin(
            StagedDecommission,
            (StagedDecommission.changeset_id == changeset_id)
            & (StagedDecommission.key_id == Key.id),
        )
        .outerjoin(
            StagedArchival,
            (StagedArchival.changeset_id == changeset_id) & (StagedArchival.mode_id == Key.mode_id),
        )
        .where(Key.id.in_(key_ids))
        # Holds off a concurrent retirement until this transaction ends
        .with_for_update(read=True, of=[Key, Mode])
    )
    labels = []
    for label, decommissioned_at, staged_dec, archived_at, staged_arch in rows.tuples():
        if effective_flag(staged_dec, decommissioned_at is not None):
            labels.append(f"{label} (decommissioned)")
        elif effective_flag(staged_arch, archived_at is not None):
            labels.append(f"{label} (mode archived)")
    return labels


async def blocking_edit_labels(
    rows: list[_EditRow], key_ids: set[int], mode_ids: set[int], session: SessionDep
) -> list[str]:
    """Staged edits in this changeset that pin the given keys as children, or touch the given modes.

    An edit's own base key doesn't count, so it may be decommissioned alongside the edit.
    """
    if not key_ids and not mode_ids:
        return []
    children = {edit.id: concrete_children(edit.proposed_children) for edit, *_ in rows}

    child_modes: dict[int, int] = {}
    if mode_ids and (referenced := set[int]().union(*children.values())):
        modes = await session.execute(select(Key.id, Key.mode_id).where(Key.id.in_(referenced)))
        child_modes = {key_id: mode_id for key_id, mode_id in modes.tuples()}

    labels = []
    for edit, subsystem_name, namespace_name, mode_name, *_ in rows:
        refs = children[edit.id]
        hits_mode = edit.mode_id in mode_ids or any(
            child_modes.get(key_id) in mode_ids for key_id in refs
        )
        if refs & key_ids or hits_mode:
            labels.append(f"{subsystem_name}/{namespace_name}/{mode_name}/v{edit.expected_version}")
    return labels


async def archived_labels(mode_ids: set[int], changeset_id: int, session: SessionDep) -> list[str]:
    """Labels effectively archived, own-changeset staged toggle overriding committed state."""
    if not mode_ids:
        return []
    rows = await session.execute(
        select(Subsystem.name, Namespace.name, Mode.name, Mode.archived_at, StagedArchival.archived)
        .select_from(Mode)
        .join(Namespace, Namespace.id == Mode.namespace_id)
        .join(Subsystem, Subsystem.id == Namespace.subsystem_id)
        .outerjoin(
            StagedArchival,
            (StagedArchival.changeset_id == changeset_id) & (StagedArchival.mode_id == Mode.id),
        )
        .where(Mode.id.in_(mode_ids))
    )
    labels = []
    for subsystem_name, namespace_name, mode_name, archived_at, staged in rows.tuples():
        if effective_flag(staged, archived_at is not None):
            labels.append(f"{subsystem_name}/{namespace_name}/{mode_name}")
    return labels


async def changeset_out(
    changeset: Changeset, session: SessionDep, rows: list[_EditRow] | None = None
) -> ChangesetOut:
    if rows is None:
        rows = await _edit_rows(changeset.id, session)
    archival_rows = await _archival_rows(changeset.id, session)
    decommission_rows = await _decommission_rows(changeset.id, session)
    return _build_changeset(
        changeset,
        rows,
        await _child_modes(rows, session),
        await _pending_mode_names(rows, session),
        archival_rows,
        decommission_rows,
    )


async def _tip_keys(mode_ids: set[int], session: SessionDep) -> dict[int, tuple[int, int]]:
    """Modes with no keys yet are absent from the result."""
    rows = await session.execute(
        select(Key.mode_id, Key.id, Key.version)
        .where(Key.mode_id.in_(mode_ids))
        .order_by(Key.mode_id, Key.version.desc())
        .distinct(Key.mode_id)
    )
    return {mode_id: (key_id, version) for mode_id, key_id, version in rows.tuples()}


@router.get("/")
async def get_changeset(request: Request, session: SessionDep) -> ChangesetOut | None:
    """Fetches the caller's open changeset and its staged edits, or null if none is open."""
    changeset = await open_changeset(request.state.claims["cern_upn"], session)
    if changeset is None:
        return None
    return await changeset_out(changeset, session)


class _ResolvedBase(NamedTuple):
    mode_id: int
    base_key_id: int | None
    expected_version: int
    copied_from_key_id: int | None


async def _resolve_bases(
    edits: list[StagedEditIn], changeset_id: int, session: SessionDep
) -> list[_ResolvedBase]:
    """In request order."""
    locators = [(e.subsystem_name, e.namespace_name, e.mode_name, e.base_version) for e in edits]
    keys = await keys_by_locator(locators, session)

    unresolved = [e for e, locator in zip(edits, locators, strict=True) if locator not in keys]
    mode_ids_by_name: dict[tuple[str, str, str], int] = {}
    if unresolved:
        names = {(e.subsystem_name, e.namespace_name, e.mode_name) for e in unresolved}
        rows = await session.execute(
            select(Subsystem.name, Namespace.name, Mode.name, Mode.id)
            .select_from(Mode)
            .join(Namespace, Namespace.id == Mode.namespace_id)
            .join(Subsystem, Subsystem.id == Namespace.subsystem_id)
            .where(tuple_(Subsystem.name, Namespace.name, Mode.name).in_(names))
        )
        mode_ids_by_name = {(s, n, m): mode_id for s, n, m, mode_id in rows.tuples()}

    mode_ids = {key.mode_id for key in keys.values()} | set(mode_ids_by_name.values())
    own_edits: dict[int, StagedEdit] = {}
    if mode_ids:
        rows = await session.execute(
            select(StagedEdit).where(
                StagedEdit.changeset_id == changeset_id,
                StagedEdit.mode_id.in_(mode_ids),
            )
        )
        own_edits = {edit.mode_id: edit for edit in rows.scalars()}

    tips = await _tip_keys({key.mode_id for key in keys.values()}, session)

    bases: list[_ResolvedBase] = []
    for edit_in, locator in zip(edits, locators, strict=True):
        key = keys.get(locator)
        key_name = (edit_in.subsystem_name, edit_in.namespace_name, edit_in.mode_name)
        mode_id = key.mode_id if key is not None else mode_ids_by_name.get(key_name)
        own = own_edits.get(mode_id) if mode_id is not None else None
        # A key on the pending version was committed elsewhere: keep the staged base so it conflicts
        if own is not None and own.expected_version == edit_in.base_version:
            bases.append(
                _ResolvedBase(
                    own.mode_id, own.base_key_id, own.expected_version, own.copied_from_key_id
                )
            )
        elif key is not None:
            bases.append(_ResolvedBase(key.mode_id, key.id, tips[key.mode_id][1] + 1, None))
        else:
            raise HTTPException(status_code=404, detail="key not found")
    return bases


@router.post("/")
async def stage_edits(
    edits: list[StagedEditIn], request: Request, session: SessionDep
) -> ChangesetOut:
    """Stages (or re-stages) a set of edits in the caller's open changeset."""
    claims = request.state.claims
    cern_login = claims["cern_upn"]

    await require_writable({e.subsystem_name for e in edits}, claims, session)

    if len({(e.subsystem_name, e.namespace_name, e.mode_name) for e in edits}) < len(edits):
        raise HTTPException(status_code=400, detail="more than one edit for the same mode")

    await upsert_app_user(claims, session)

    changeset = await _get_or_create_open_changeset(cern_login, session)

    bases = await _resolve_bases(edits, changeset.id, session)

    # A decommissioned base is fine (that's how it gets fixed); only children are checked.
    check_ids: set[int] = set()
    for edit_in in edits:
        check_ids |= concrete_children(edit_in.proposed_children)
    await _guard_retired_refs(check_ids, changeset.id, session)

    if archived := await archived_labels({base.mode_id for base in bases}, changeset.id, session):
        raise HTTPException(
            status_code=400,
            detail=f"cannot edit archived mode(s): {', '.join(sorted(archived))}",
        )

    stored = [
        await _stored_children(base.mode_id, edit_in.proposed_children, cern_login, session)
        for edit_in, base in zip(edits, bases, strict=True)
    ]

    _ = await session.execute(
        delete(StagedEdit).where(
            StagedEdit.changeset_id == changeset.id,
            StagedEdit.mode_id.in_({base.mode_id for base in bases}),
        )
    )

    base_ids = {base.base_key_id for base in bases if base.base_key_id is not None}
    base_payloads, base_children = await key_ancestry(base_ids, session)

    for edit_in, base, children in zip(edits, bases, stored, strict=True):
        if _is_noop(
            base.base_key_id, edit_in.proposed_payload, children, base_payloads, base_children
        ):
            continue
        session.add(
            StagedEdit(
                changeset_id=changeset.id,
                mode_id=base.mode_id,
                base_key_id=base.base_key_id,
                copied_from_key_id=base.copied_from_key_id,
                expected_version=base.expected_version,
                proposed_payload=edit_in.proposed_payload,
                proposed_children=children,
                comment=edit_in.comment,
                validation_status=edit_in.validation_status,
            )
        )

    await session.flush()
    await _reset_dangling_children(
        changeset.id, session, {base.mode_id: base.base_key_id for base in bases}
    )
    await session.commit()
    return await changeset_out(changeset, session)


async def _guard_referenced(
    rows: list[_EditRow],
    ends_retired: bool,
    key_ids: set[int],
    mode_ids: set[int],
    subject: str,
    session: SessionDep,
) -> None:
    if not ends_retired:
        return
    if blocking := await blocking_edit_labels(rows, key_ids, mode_ids, session):
        raise HTTPException(
            status_code=400,
            detail=f"cannot {subject} referenced by staged edit(s): {', '.join(sorted(blocking))}",
        )


@router.post("/archive")
async def toggle_archival(body: ArchivalIn, request: Request, session: SessionDep) -> ChangesetOut:
    """Stages a mode's archive/unarchive, flipped from current state. A second toggle cancels it."""
    claims = request.state.claims
    cern_login = claims["cern_upn"]
    await upsert_app_user(claims, session)

    mode_row = (
        await session.execute(
            select(Mode, Subsystem.name)
            .join(Namespace, Namespace.id == Mode.namespace_id)
            .join(Subsystem, Subsystem.id == Namespace.subsystem_id)
            .where(Mode.id == body.mode_id)
        )
    ).first()
    if mode_row is None:
        raise HTTPException(status_code=404, detail="mode not found")
    mode, subsystem_name = mode_row

    await require_writable({subsystem_name}, claims, session)

    changeset = await _get_or_create_open_changeset(cern_login, session)

    rows = await _edit_rows(changeset.id, session)
    existing = await session.get(StagedArchival, (changeset.id, body.mode_id))
    # Cancelling reverts to committed state, so either branch can be the one that ends up archived.
    ends_archived = (mode.archived_at is not None) == (existing is not None)
    await _guard_referenced(rows, ends_archived, set(), {body.mode_id}, "archive a mode", session)

    if existing is not None:
        await session.delete(existing)
    else:
        session.add(
            StagedArchival(
                changeset_id=changeset.id,
                mode_id=body.mode_id,
                archived=mode.archived_at is None,
            )
        )

    await session.commit()
    return await changeset_out(changeset, session, rows)


@router.post("/decommission")
async def toggle_decommission(
    body: DecommissionIn, request: Request, session: SessionDep
) -> ChangesetOut:
    """Stages a key's decommission/recommission; a second toggle cancels."""
    claims = request.state.claims
    cern_login = claims["cern_upn"]
    await upsert_app_user(claims, session)

    key_row = (
        await session.execute(
            select(Key, Subsystem.name)
            .join(Mode, Mode.id == Key.mode_id)
            .join(Namespace, Namespace.id == Mode.namespace_id)
            .join(Subsystem, Subsystem.id == Namespace.subsystem_id)
            .where(Key.id == body.key_id)
        )
    ).first()
    if key_row is None:
        raise HTTPException(status_code=404, detail="key not found")
    key, subsystem_name = key_row

    await require_writable({subsystem_name}, claims, session)

    changeset = await _get_or_create_open_changeset(cern_login, session)

    rows = await _edit_rows(changeset.id, session)
    existing = await session.get(StagedDecommission, (changeset.id, body.key_id))
    # Cancelling reverts to committed state, so either branch can be the one that ends up retired.
    ends_retired = (key.decommissioned_at is not None) == (existing is not None)
    await _guard_referenced(rows, ends_retired, {body.key_id}, set(), "decommission a key", session)

    if existing is not None:
        await session.delete(existing)
    else:
        session.add(
            StagedDecommission(
                changeset_id=changeset.id,
                key_id=body.key_id,
                decommissioned=key.decommissioned_at is None,
            )
        )

    await session.commit()
    return await changeset_out(changeset, session, rows)


async def _login_and_source(
    body: StagedEditIn, request: Request, session: SessionDep
) -> tuple[str, Key]:
    claims = request.state.claims
    cern_login = claims["cern_upn"]
    await require_writable({body.subsystem_name}, claims, session)
    await upsert_app_user(claims, session)
    source = await key_or_404(
        body.subsystem_name, body.namespace_name, body.mode_name, body.base_version, session
    )
    return cern_login, source


async def _stored_children(
    parent_mode_id: int,
    children: dict[str, int | PendingChild] | None,
    cern_login: str,
    session: SessionDep,
) -> StoredChildren | None:
    """Rejects aliases or keys off the parent's namespace edges; resolves pending mode names."""
    if children is None:
        return None
    parent_mode = aliased(Mode)
    edge_rows = await session.execute(
        select(NamespaceEdge.alias, NamespaceEdge.child_namespace_id)
        .join(parent_mode, parent_mode.namespace_id == NamespaceEdge.parent_namespace_id)
        .where(parent_mode.id == parent_mode_id, NamespaceEdge.alias.in_(list(children)))
    )
    child_namespaces = dict(edge_rows.tuples().all())
    key_ids = {child for child in children.values() if isinstance(child, int)}
    key_namespaces: dict[int, int] = {}
    if key_ids:
        key_rows = await session.execute(
            select(Key.id, Key.namespace_id).where(Key.id.in_(key_ids))
        )
        key_namespaces = dict(key_rows.tuples().all())
    if invalid := sorted(
        alias
        for alias, child in children.items()
        if alias not in child_namespaces
        or (isinstance(child, int) and key_namespaces.get(child) != child_namespaces[alias])
    ):
        raise HTTPException(
            status_code=400, detail=f"invalid child for alias(es): {', '.join(invalid)}"
        )
    pending = {
        alias: child.mode_name for alias, child in children.items() if not isinstance(child, int)
    }
    mode_ids: dict[str, int] = {}
    if pending:
        rows = await session.execute(
            select(NamespaceEdge.alias, Mode.id)
            .select_from(NamespaceEdge)
            .join(parent_mode, parent_mode.namespace_id == NamespaceEdge.parent_namespace_id)
            .join(Mode, Mode.namespace_id == NamespaceEdge.child_namespace_id)
            .where(
                parent_mode.id == parent_mode_id,
                tuple_(NamespaceEdge.alias, Mode.name).in_(list(pending.items())),
                visible_to(cern_login),
            )
        )
        mode_ids = dict(rows.tuples().all())
        if missing := sorted(pending.keys() - mode_ids.keys()):
            raise HTTPException(
                status_code=400, detail=f"no such mode for alias(es): {', '.join(missing)}"
            )
    return {
        alias: child if isinstance(child, int) else {"mode_id": mode_ids[alias]}
        for alias, child in children.items()
    }


async def _guard_retired_refs(child_ids: set[int], changeset_id: int, session: SessionDep) -> None:
    """Retired keys may not be pinned as children. Any base or source, retired or not, may seed."""
    if retired := await retired_key_labels(child_ids, changeset_id, session):
        raise HTTPException(
            status_code=400, detail=f"cannot use retired key(s): {', '.join(sorted(retired))}"
        )


@router.post("/fork")
async def fork_mode(body: ForkIn, request: Request, session: SessionDep) -> ChangesetOut:
    """Branches a key's content into a brand new mode on the same namespace, staged as its v1."""
    cern_login, source = await _login_and_source(body, request, session)

    namespace = await session.get(Namespace, source.namespace_id)
    assert namespace is not None

    changeset = await _get_or_create_open_changeset(cern_login, session)

    await _guard_retired_refs(concrete_children(body.proposed_children), changeset.id, session)
    children = await _stored_children(source.mode_id, body.proposed_children, cern_login, session)

    mode = Mode(
        namespace_id=source.namespace_id,
        name=body.new_mode_name,
        description=body.description,
        forked_from_key_id=source.id,
        created_by=cern_login,
    )
    session.add(mode)
    try:
        await session.flush()
    except IntegrityError as e:
        raise HTTPException(status_code=409, detail="mode already exists") from e

    session.add(
        StagedEdit(
            changeset_id=changeset.id,
            mode_id=mode.id,
            base_key_id=None,
            copied_from_key_id=source.id,
            expected_version=1,
            proposed_payload=body.proposed_payload,
            proposed_children=children,
            comment=body.comment,
            validation_status=body.validation_status,
        )
    )

    await session.commit()
    return await changeset_out(changeset, session)


@router.post("/copy")
async def copy_to_mode(body: CopyIn, request: Request, session: SessionDep) -> ChangesetOut:
    """Copies a key's content onto another existing mode, staged as that mode's next version."""
    cern_login, source = await _login_and_source(body, request, session)

    target = await session.scalar(
        select(Mode).where(
            Mode.namespace_id == source.namespace_id,
            Mode.name == body.target_mode_name,
            visible_to(cern_login),
        )
    )
    if target is None:
        raise HTTPException(status_code=404, detail="target mode not found")

    changeset = await _get_or_create_open_changeset(cern_login, session)

    if await archived_labels({target.id}, changeset.id, session):
        raise HTTPException(status_code=400, detail="target mode is archived")

    await _guard_retired_refs(concrete_children(body.proposed_children), changeset.id, session)
    children = await _stored_children(source.mode_id, body.proposed_children, cern_login, session)

    _ = await session.execute(
        delete(StagedEdit).where(
            StagedEdit.changeset_id == changeset.id, StagedEdit.mode_id == target.id
        )
    )
    tip_key_id, tip_version = (await _tip_keys({target.id}, session)).get(target.id, (None, 0))
    session.add(
        StagedEdit(
            changeset_id=changeset.id,
            mode_id=target.id,
            base_key_id=tip_key_id,
            copied_from_key_id=source.id,
            expected_version=tip_version + 1,
            proposed_payload=body.proposed_payload,
            proposed_children=children,
            comment=body.comment,
            validation_status=body.validation_status,
        )
    )

    await session.commit()
    return await changeset_out(changeset, session)


def _is_noop(
    base_key_id: int | None,
    payload: object,
    children: object,
    base_payloads: dict[int, str | None],
    base_children: dict[int, dict[str, int]],
) -> bool:
    """An edit back at its committed base undoes itself; a fresh fork has no base, so it stays."""
    return (
        base_key_id is not None
        and payload == base_payloads.get(base_key_id)
        and (children or {}) == base_children.get(base_key_id, {})
    )


async def _reset_dangling_children(
    changeset_id: int, session: SessionDep, submitted: dict[int, int | None] | None = None
) -> None:
    """Points pending children whose mode has nothing staged back at the base's child."""
    submitted = submitted or {}  # mode -> base key of its submitted edit
    while True:
        edits = (
            await session.scalars(select(StagedEdit).where(StagedEdit.changeset_id == changeset_id))
        ).all()
        staged_modes = {edit.mode_id for edit in edits}
        dangling: list[tuple[StagedEdit, dict[str, int]]] = []
        for edit in edits:
            kept = edit.mode_id in submitted  # commit reports its other dangling children
            targets = {
                alias: mode_id
                for alias, mode_id in pending_children(edit.proposed_children).items()
                if mode_id not in staged_modes and (not kept or mode_id in submitted)
            }
            if targets:
                dangling.append((edit, targets))
        if not dangling:
            return
        base_ids = {
            key_id
            for edit, _ in dangling
            for key_id in (edit.copied_from_key_id, edit.base_key_id)
            if key_id is not None
        }
        base_payloads, base_children = await key_ancestry(base_ids, session)
        replacements: list[StagedEdit] = []
        for edit, targets in dangling:
            base_id = edit.copied_from_key_id or edit.base_key_id
            base = base_children.get(base_id, {}) if base_id is not None else {}
            children = dict(cast(StoredChildren, edit.proposed_children))
            for alias, target in targets.items():
                if (pinned := submitted.get(target)) is not None:  # child dropped as a no-op
                    children[alias] = pinned
                elif alias in base:
                    children[alias] = base[alias]
                else:
                    del children[alias]
            if _is_noop(
                edit.base_key_id, edit.proposed_payload, children, base_payloads, base_children
            ):
                continue
            replacements.append(
                StagedEdit(
                    changeset_id=edit.changeset_id,
                    mode_id=edit.mode_id,
                    base_key_id=edit.base_key_id,
                    copied_from_key_id=edit.copied_from_key_id,
                    expected_version=edit.expected_version,
                    proposed_payload=edit.proposed_payload,
                    proposed_children=children,
                    comment=edit.comment,
                    validation_status=edit.validation_status,
                )
            )
        _ = await session.execute(
            delete(StagedEdit).where(StagedEdit.id.in_({edit.id for edit, _ in dangling}))
        )
        session.add_all(replacements)
        await session.flush()
        if len(replacements) == len(dangling):
            return


async def _delete_orphan_modes(cern_login: str, session: SessionDep) -> None:
    """Modes created while forking that no longer have any staged or committed content."""
    _ = await session.execute(
        delete(Mode).where(
            Mode.created_by == cern_login,
            ~select(Key.id).where(Key.mode_id == Mode.id).exists(),
            ~select(StagedEdit.id).where(StagedEdit.mode_id == Mode.id).exists(),
            ~select(StagedArchival.mode_id).where(StagedArchival.mode_id == Mode.id).exists(),
        )
    )


@router.delete("/", status_code=204)
async def discard_changeset(request: Request, session: SessionDep) -> None:
    """Discards the caller's open changeset and all its staged edits, including any modes created
    while forking."""
    cern_login = request.state.claims["cern_upn"]
    _ = await session.execute(
        delete(Changeset).where(
            Changeset.created_by == cern_login, Changeset.committed_at.is_(None)
        )
    )
    await _delete_orphan_modes(cern_login, session)
    await session.commit()


@router.delete("/edits/{edit_id}", status_code=204)
async def discard_edit(edit_id: int, request: Request, session: SessionDep) -> None:
    """Discards one staged edit, keeping the rest of the changeset intact."""
    cern_login = request.state.claims["cern_upn"]
    changeset = await open_changeset(cern_login, session)
    if changeset is None:
        raise HTTPException(status_code=404, detail="no open changeset")
    result = await session.execute(
        delete(StagedEdit)
        .where(StagedEdit.id == edit_id, StagedEdit.changeset_id == changeset.id)
        .returning(StagedEdit.base_key_id)
    )
    row = result.first()
    if row is None:
        raise HTTPException(status_code=404, detail="staged edit not found")
    await _reset_dangling_children(changeset.id, session)
    if row[0] is None:  # was a fork's v1 edit: its mode may now be orphaned
        await _delete_orphan_modes(cern_login, session)
    await session.commit()
