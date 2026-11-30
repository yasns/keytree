import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import NamedTuple

import pytest
from fastapi import BackgroundTasks, HTTPException
from psycopg.errors import DeadlockDetected
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from app.db.models import (
    AppUser,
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
from app.main import deadlock_conflict
from app.routers import commit as commit_module
from app.routers.commit import (
    _build_key_children,
    _build_keys,
    _commit_rows,
    _CommitRow,
    _conflicts,
    _rebased_edits,
    commit_changeset,
    rebase_changeset,
)
from app.routers.namespaces import get_namespace
from app.routers.staging import (
    CopyIn,
    ForkIn,
    PendingChild,
    ProposedChildOut,
    StagedArchivalOut,
    StagedDecommissionOut,
    StagedEditIn,
    _build_changeset,
    _get_or_create_open_changeset,
    _resolve_bases,
    copy_to_mode,
    discard_edit,
    fork_mode,
    open_changeset,
    retired_key_labels,
    stage_edits,
)
from app.routers.user import upsert_app_user


def _fake_request(cern_login: str) -> SimpleNamespace:
    return SimpleNamespace(state=SimpleNamespace(claims={"cern_upn": cern_login}))


def test_build_changeset_assembles_edits_and_ripple():
    changeset = Changeset(
        id=7,
        created_by="jdoe",
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )

    payload_edit = StagedEdit(
        id=1,
        changeset_id=7,
        mode_id=118,
        base_key_id=5,
        expected_version=4,
        proposed_payload="LHC",
        proposed_children=None,
        comment="switch clock source",
        validation_status="failed",
    )
    rebundle_edit = StagedEdit(
        id=2,
        changeset_id=7,
        mode_id=119,
        base_key_id=6,
        expected_version=2,
        proposed_payload=None,
        proposed_children={"clock_source": {"mode_id": 118}, "other_child": 9},
        comment="point at the new clock source",
        validation_status="skipped",
    )

    rows = [
        (payload_edit, "cms_run", "clock_source", "default", 3, "external"),
        (rebundle_edit, "cms_run", "conf", "default", 1, "algo"),
    ]

    archival = StagedArchival(changeset_id=7, mode_id=120, archived=True)
    archival_rows = [(archival, "cms_run", "conf", "retired")]

    decommission = StagedDecommission(changeset_id=7, key_id=42, decommissioned=True)
    decommission_rows = [(decommission, "cms_run", "conf", "default", 3, "cms_run/conf/default/v3")]

    out = _build_changeset(
        changeset,
        rows,
        {
            9: ProposedChildOut(
                key_id=9, mode_name="special", version=5, label="cms_run/conf/special/v5"
            )
        },
        {118: "default"},
        archival_rows,
        decommission_rows,
    )

    assert out.id == 7
    assert out.created_by == "jdoe"
    assert [e.namespace_name for e in out.edits] == ["clock_source", "conf"]

    assert out.archivals == [
        StagedArchivalOut(
            mode_id=120,
            subsystem_name="cms_run",
            namespace_name="conf",
            mode_name="retired",
            archived=True,
        )
    ]

    assert out.decommissions == [
        StagedDecommissionOut(
            key_id=42,
            subsystem_name="cms_run",
            namespace_name="conf",
            mode_name="default",
            version=3,
            label="cms_run/conf/default/v3",
            decommissioned=True,
        )
    ]

    external_edit, bundle_edit = out.edits
    assert external_edit.base_version == 3
    assert external_edit.category == "external"
    assert external_edit.proposed_payload == "LHC"
    assert external_edit.validation_status == "failed"

    assert bundle_edit.base_version == 1
    assert bundle_edit.proposed_children is not None
    assert bundle_edit.proposed_children["clock_source"] == PendingChild(mode_name="default")
    assert bundle_edit.proposed_children["other_child"] == ProposedChildOut(
        key_id=9, mode_name="special", version=5, label="cms_run/conf/special/v5"
    )


def test_build_changeset_handles_a_fork_with_no_base_key():
    """base_version is None when there's no base key."""
    changeset = Changeset(id=7, created_by="jdoe", created_at=datetime(2026, 1, 1, tzinfo=UTC))
    fork_edit = StagedEdit(
        id=1,
        changeset_id=7,
        mode_id=118,
        base_key_id=None,
        expected_version=1,
        proposed_payload="LHC",
        proposed_children=None,
        comment="fork",
        validation_status="skipped",
    )

    rows = [(fork_edit, "cms_run", "clock_source", "collisions2026", None, "external")]

    out = _build_changeset(changeset, rows, {}, {}, [], [])

    assert out.edits[0].base_version is None
    assert out.edits[0].expected_version == 1


def test_build_changeset_reports_the_fork_source():
    changeset = Changeset(id=7, created_by="jdoe", created_at=datetime(2026, 1, 1, tzinfo=UTC))
    fork_edit = StagedEdit(
        id=1,
        changeset_id=7,
        mode_id=118,
        base_key_id=None,
        copied_from_key_id=42,
        expected_version=1,
        proposed_payload="LHC",
        proposed_children=None,
        comment="fork",
        validation_status="skipped",
    )

    rows = [(fork_edit, "cms_run", "clock_source", "collisions2026", None, "external")]
    out = _build_changeset(
        changeset,
        rows,
        {
            42: ProposedChildOut(
                key_id=42, mode_name="default", version=3, label="cms_run/clock_source/default/v3"
            )
        },
        {},
        [],
        [],
    )

    assert out.edits[0].copied_from == ProposedChildOut(
        key_id=42, mode_name="default", version=3, label="cms_run/clock_source/default/v3"
    )


def _fresh_mode_row() -> _CommitRow:
    """tip_version 0, no base key; commits as v1."""
    edit = StagedEdit(
        id=1,
        changeset_id=7,
        mode_id=118,
        base_key_id=None,
        expected_version=1,
        proposed_payload="x",
    )
    return _CommitRow(edit, "cms_run", "clock_source", "collisions2026", None, 10, None, 0, "algo")


def test_build_keys_lands_on_v1_for_a_fresh_mode():
    changeset = Changeset(id=7, created_by="jdoe")

    keys = _build_keys([_fresh_mode_row()], changeset)

    assert [k.version for k in keys] == [1]
    assert keys[0].label == "cms_run/clock_source/collisions2026/v1"


def test_conflicts_is_empty_for_a_fresh_mode():
    """v1 vs tip 0 isn't a conflict, it's the first key."""
    assert _conflicts([_fresh_mode_row()]) == []


@pytest.mark.db
def test_get_or_create_open_changeset_is_race_safe(
    session_factory: async_sessionmaker[AsyncSession],
):
    async def run() -> tuple[int, int, list[int]]:
        async with session_factory() as setup:
            setup.add(AppUser(cern_login="racer", display_name="Racer"))
            await setup.commit()

        async def request() -> int:
            async with session_factory() as session:
                return (await _get_or_create_open_changeset("racer", session)).id

        id_a, id_b = await asyncio.gather(request(), request())

        async with session_factory() as session:
            open_ids = (
                await session.scalars(
                    select(Changeset.id).where(
                        Changeset.created_by == "racer", Changeset.committed_at.is_(None)
                    )
                )
            ).all()
        return id_a, id_b, list(open_ids)

    id_a, id_b, open_ids = asyncio.run(run())
    assert id_a == id_b
    assert open_ids == [id_a]


@pytest.mark.db
def test_open_changeset_blocks_a_concurrent_writer_until_released(
    session_factory: async_sessionmaker[AsyncSession],
):
    async def run() -> None:
        async with session_factory() as setup:
            setup.add(AppUser(cern_login="locker", display_name="Locker"))
            await setup.commit()
            await _get_or_create_open_changeset("locker", setup)
            await setup.commit()

        async with session_factory() as holder, session_factory() as waiter:
            assert await open_changeset("locker", holder) is not None
            await waiter.execute(text("SET LOCAL lock_timeout = '200ms'"))
            with pytest.raises(OperationalError):
                await open_changeset("locker", waiter)

    asyncio.run(run())


@pytest.mark.db
def test_commit_checks_hold_off_a_concurrent_retirement(
    session_factory: async_sessionmaker[AsyncSession],
):
    cern_login = "retire_race"

    async def run() -> None:
        _, leaf = await _committed_chain(session_factory, cern_login, 2)
        async with session_factory() as session:
            await stage_edits(
                [_edit_in(leaf, cern_login, proposed_payload="v2")],
                _superuser_request(cern_login),
                session,
            )
            changeset = await open_changeset(cern_login, session)
            assert changeset is not None
            changeset_id = changeset.id

        retirements = [
            (
                "UPDATE mode SET archived_at = now(), archived_by = :login WHERE id = :id",
                leaf.mode_id,
            ),
            (
                "UPDATE key SET decommissioned_at = now(), decommissioned_by = :login"
                " WHERE id = :id",
                leaf.key_id,
            ),
        ]
        for statement, row_id in retirements:
            async with session_factory() as holder, session_factory() as waiter:
                await _commit_rows(changeset_id, holder)
                await retired_key_labels({leaf.key_id}, changeset_id, holder)
                await waiter.execute(text("SET LOCAL lock_timeout = '200ms'"))
                with pytest.raises(OperationalError):
                    await waiter.execute(text(statement), {"login": cern_login, "id": row_id})

    asyncio.run(run())


def test_a_deadlock_reads_as_a_retryable_conflict():
    error = OperationalError("SELECT 1", {}, DeadlockDetected("deadlock detected"))

    response = asyncio.run(deadlock_conflict(SimpleNamespace(), error))

    assert response.status_code == 409


@pytest.mark.db
def test_a_failing_notification_still_reports_the_commit(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
):
    cern_login = "notify_fails"

    async def failing_context(*_: object) -> None:
        raise RuntimeError("recipient lookup failed")

    async def run() -> tuple[bool, list[int]]:
        _, leaf = await _committed_chain(session_factory, cern_login, 2)
        async with session_factory() as session:
            await stage_edits(
                [_edit_in(leaf, cern_login, proposed_payload="v2")],
                _superuser_request(cern_login),
                session,
            )
        monkeypatch.setattr(commit_module.settings, "smtp_host", "smtp.example")
        monkeypatch.setattr(commit_module, "_notification_context", failing_context)
        async with session_factory() as session:
            await commit_changeset(_superuser_request(cern_login), session, BackgroundTasks())
        async with session_factory() as session:
            versions = await session.scalars(
                select(Key.version).where(Key.mode_id == leaf.mode_id).order_by(Key.version)
            )
            return await open_changeset(cern_login, session) is not None, list(versions)

    assert asyncio.run(run()) == (False, [1, 2])


async def _forked_mode(
    session_factory: async_sessionmaker[AsyncSession], *, cern_login: str, mode_name: str
) -> tuple[int, int]:
    """Fresh fork, no key yet, staged as v1 on the seeded cms_run/clock_source namespace."""
    async with session_factory() as session:
        session.add(AppUser(cern_login=cern_login, display_name=cern_login))
        namespace_id = await session.scalar(
            select(Namespace.id)
            .join(Subsystem, Subsystem.id == Namespace.subsystem_id)
            .where(Subsystem.name == "cms_run", Namespace.name == "clock_source")
        )
        assert namespace_id is not None
        mode = Mode(
            namespace_id=namespace_id, name=mode_name, description="d", created_by=cern_login
        )
        session.add(mode)
        changeset = Changeset(created_by=cern_login)
        session.add(changeset)
        await session.flush()
        session.add(
            StagedEdit(
                changeset_id=changeset.id,
                mode_id=mode.id,
                base_key_id=None,
                expected_version=1,
                proposed_payload="LHC",
                comment="fork",
                validation_status="skipped",
            )
        )
        await session.commit()
        return changeset.id, mode.id


@pytest.mark.db
def test_discard_edit_removes_only_that_edit_and_its_orphan_fork(
    session_factory: async_sessionmaker[AsyncSession],
):
    async def run() -> tuple[bool, bool, bool]:
        changeset_id, forked_mode_id = await _forked_mode(
            session_factory, cern_login="discarder", mode_name="fork_to_discard"
        )
        async with session_factory() as session:
            edit_id = await session.scalar(
                select(StagedEdit.id).where(StagedEdit.mode_id == forked_mode_id)
            )
            assert edit_id is not None

            namespace_id = await session.scalar(
                select(Namespace.id)
                .join(Subsystem, Subsystem.id == Namespace.subsystem_id)
                .where(Subsystem.name == "cms_run", Namespace.name == "clock_source")
            )
            other_mode = Mode(
                namespace_id=namespace_id,
                name="fork_to_keep",
                description="d",
                created_by="discarder",
            )
            session.add(other_mode)
            await session.flush()
            session.add(
                StagedEdit(
                    changeset_id=changeset_id,
                    mode_id=other_mode.id,
                    base_key_id=None,
                    expected_version=1,
                    proposed_payload="LHC",
                    comment="fork",
                    validation_status="skipped",
                )
            )
            await session.commit()
            other_mode_id = other_mode.id

        request = _fake_request("discarder")
        async with session_factory() as session:
            await discard_edit(edit_id, request, session)

        async with session_factory() as session:
            discarded_edit_gone = (await session.get(StagedEdit, edit_id)) is None
            forked_mode_gone = (await session.get(Mode, forked_mode_id)) is None
            other_edit_remains = (
                await session.scalar(
                    select(StagedEdit.id).where(StagedEdit.mode_id == other_mode_id)
                )
            ) is not None

        return discarded_edit_gone, forked_mode_gone, other_edit_remains

    discarded_edit_gone, forked_mode_gone, other_edit_remains = asyncio.run(run())
    assert discarded_edit_gone
    assert forked_mode_gone
    assert other_edit_remains


def _superuser_request(cern_login: str) -> SimpleNamespace:
    return SimpleNamespace(
        state=SimpleNamespace(
            claims={
                "cern_upn": cern_login,
                "name": cern_login,
                "resource_access": {"keytree": {"roles": ["keytree_superuser"]}},
            }
        )
    )


class _Level(NamedTuple):
    mode_id: int
    key_id: int
    subsystem: str
    namespace: str
    alias: str | None


async def _committed_chain(
    session_factory: async_sessionmaker[AsyncSession], cern_login: str, depth: int
) -> list[_Level]:
    """A parent->child chain of namespaces, each with a v1 key on mode `cern_login`."""
    request = _superuser_request(cern_login)
    async with session_factory() as session:
        await upsert_app_user({"cern_upn": cern_login, "name": cern_login}, session)
        edges = [aliased(NamespaceEdge) for _ in range(depth - 1)]
        query = select(edges[0].parent_namespace_id).select_from(edges[0])
        for i, edge in enumerate(edges):
            child = aliased(Namespace)
            if i:
                query = query.join(
                    edge, edge.parent_namespace_id == edges[i - 1].child_namespace_id
                )
            query = (
                query.join(child, child.id == edge.child_namespace_id)
                .where(child.category.is_distinct_from("external"))
                .add_columns(edge.alias, edge.child_namespace_id)
            )
        top, *rest = (await session.execute(query.limit(1))).one()
        namespace_ids = [top, *rest[1::2]]
        aliases: list[str | None] = [*rest[0::2], None]
        modes = [
            Mode(namespace_id=ns, name=cern_login, description="d", created_by=cern_login)
            for ns in namespace_ids
        ]
        changeset = Changeset(created_by=cern_login)
        session.add_all([*modes, changeset])
        await session.flush()
        for mode, child_mode, alias in zip(modes, [*modes[1:], None], aliases, strict=True):
            session.add(
                StagedEdit(
                    changeset_id=changeset.id,
                    mode_id=mode.id,
                    base_key_id=None,
                    expected_version=1,
                    proposed_payload="v1" if alias is None else None,
                    proposed_children=None
                    if alias is None or child_mode is None
                    else {alias: {"mode_id": child_mode.id}},
                    comment="seed",
                    validation_status="skipped",
                )
            )
        await session.commit()
        mode_ids = [mode.id for mode in modes]

    async with session_factory() as session:
        await commit_changeset(request, session, BackgroundTasks())

    async with session_factory() as session:
        rows = {
            mode_id: (key_id, subsystem, namespace)
            for mode_id, key_id, subsystem, namespace in (
                await session.execute(
                    select(Mode.id, Key.id, Subsystem.name, Namespace.name)
                    .join(Key, Key.mode_id == Mode.id)
                    .join(Namespace, Namespace.id == Mode.namespace_id)
                    .join(Subsystem, Subsystem.id == Namespace.subsystem_id)
                    .where(Mode.id.in_(mode_ids))
                )
            ).tuples()
        }
    return [_Level(m, *rows[m], alias) for m, alias in zip(mode_ids, aliases, strict=True)]


def _edit_in(
    level: _Level,
    cern_login: str,
    proposed_payload: str | None = None,
    proposed_children: dict[str, int | PendingChild] | None = None,
) -> StagedEditIn:
    return StagedEditIn(
        subsystem_name=level.subsystem,
        namespace_name=level.namespace,
        mode_name=cern_login,
        base_version=1,
        proposed_payload=proposed_payload,
        proposed_children=proposed_children,
        comment="edit",
    )


async def _open_edits(session: AsyncSession, cern_login: str) -> dict[int, StagedEdit]:
    rows = await session.scalars(
        select(StagedEdit)
        .join(Changeset, Changeset.id == StagedEdit.changeset_id)
        .where(Changeset.created_by == cern_login, Changeset.committed_at.is_(None))
    )
    return {edit.mode_id: edit for edit in rows}


async def _stage_child_and_take_it(
    session_factory: async_sessionmaker[AsyncSession], cern_login: str, chain: list[_Level]
) -> int:
    """Stages the leaf's v2 with every level above taking it; returns the leaf edit's id."""
    *parents, leaf = chain
    async with session_factory() as session:
        await stage_edits(
            [
                _edit_in(leaf, cern_login, proposed_payload="v2"),
                *(
                    _edit_in(
                        p,
                        cern_login,
                        proposed_children={p.alias: PendingChild(mode_name=cern_login)},
                    )
                    for p in parents
                ),
            ],
            _superuser_request(cern_login),
            session,
        )
        return (await _open_edits(session, cern_login))[leaf.mode_id].id


@pytest.mark.db
def test_restaging_a_child_to_its_base_drops_a_parent_back_at_its_base(
    session_factory: async_sessionmaker[AsyncSession],
):
    cern_login = "dangler_restage"

    async def run() -> dict[int, StagedEdit]:
        chain = await _committed_chain(session_factory, cern_login, 2)
        _ = await _stage_child_and_take_it(session_factory, cern_login, chain)
        async with session_factory() as session:
            await stage_edits(
                [_edit_in(chain[-1], cern_login, proposed_payload="v1")],
                _superuser_request(cern_login),
                session,
            )
            return await _open_edits(session, cern_login)

    assert asyncio.run(run()) == {}


@pytest.mark.db
def test_a_parent_taking_a_child_dropped_in_the_same_request_is_reset(
    session_factory: async_sessionmaker[AsyncSession],
):
    cern_login = "dangler_same_request"

    async def run() -> dict[int, StagedEdit]:
        parent, leaf = await _committed_chain(session_factory, cern_login, 2)
        assert parent.alias is not None
        async with session_factory() as session:
            await stage_edits(
                [
                    _edit_in(leaf, cern_login, proposed_payload="v1"),
                    _edit_in(
                        parent,
                        cern_login,
                        proposed_children={parent.alias: PendingChild(mode_name=cern_login)},
                    ),
                ],
                _superuser_request(cern_login),
                session,
            )
            return await _open_edits(session, cern_login)

    assert asyncio.run(run()) == {}


@pytest.mark.db
def test_a_parent_taking_a_dropped_child_pins_the_childs_base(
    session_factory: async_sessionmaker[AsyncSession],
):
    cern_login = "dangler_pins_base"
    request = _superuser_request(cern_login)

    async def run() -> tuple[str, int, list[dict[str, object] | None]]:
        parent, leaf = await _committed_chain(session_factory, cern_login, 2)
        assert parent.alias is not None
        async with session_factory() as session:
            await stage_edits([_edit_in(leaf, cern_login, proposed_payload="v2")], request, session)
        async with session_factory() as session:
            await commit_changeset(request, session, BackgroundTasks())
        async with session_factory() as session:
            await stage_edits(
                [
                    _edit_in(leaf, cern_login, proposed_payload="v2").model_copy(
                        update={"base_version": 2}
                    ),
                    _edit_in(
                        parent,
                        cern_login,
                        proposed_children={parent.alias: PendingChild(mode_name=cern_login)},
                    ),
                ],
                request,
                session,
            )
            leaf_v2 = await session.scalar(
                select(Key.id).where(Key.mode_id == leaf.mode_id, Key.version == 2)
            )
            assert leaf_v2 is not None
            edits = await _open_edits(session, cern_login)
            return parent.alias, leaf_v2, [edit.proposed_children for edit in edits.values()]

    alias, leaf_v2, children = asyncio.run(run())
    assert children == [{alias: leaf_v2}]


@pytest.mark.db
def test_discarding_a_child_edit_cascades_through_dropped_parents(
    session_factory: async_sessionmaker[AsyncSession],
):
    cern_login = "dangler_cascade"

    async def run() -> dict[int, StagedEdit]:
        chain = await _committed_chain(session_factory, cern_login, 3)
        child_edit_id = await _stage_child_and_take_it(session_factory, cern_login, chain)
        async with session_factory() as session:
            await discard_edit(child_edit_id, _superuser_request(cern_login), session)
        async with session_factory() as session:
            return await _open_edits(session, cern_login)

    assert asyncio.run(run()) == {}


@pytest.mark.db
def test_discarding_a_child_edit_resets_its_parent_despite_another_staged_mode(
    session_factory: async_sessionmaker[AsyncSession],
):
    cern_login = "dangler_sibling"

    async def run() -> tuple[set[int], int]:
        chain = await _committed_chain(session_factory, cern_login, 2)
        child = chain[-1]
        child_edit_id = await _stage_child_and_take_it(session_factory, cern_login, chain)
        async with session_factory() as session:
            namespace_id = await session.scalar(
                select(Mode.namespace_id).where(Mode.id == child.mode_id)
            )
            assert namespace_id is not None
            sibling = Mode(
                namespace_id=namespace_id,
                name=f"{cern_login}_b",
                description="d",
                created_by=cern_login,
            )
            session.add(sibling)
            await session.flush()
            session.add(
                StagedEdit(
                    changeset_id=(await _open_edits(session, cern_login))[
                        child.mode_id
                    ].changeset_id,
                    mode_id=sibling.id,
                    base_key_id=None,
                    copied_from_key_id=child.key_id,
                    expected_version=1,
                    proposed_payload="b",
                    comment="sibling",
                    validation_status="skipped",
                )
            )
            await session.commit()
            sibling_id = sibling.id
        async with session_factory() as session:
            await discard_edit(child_edit_id, _superuser_request(cern_login), session)
        async with session_factory() as session:
            return set(await _open_edits(session, cern_login)), sibling_id

    staged_modes, sibling_id = asyncio.run(run())
    assert staged_modes == {sibling_id}


@pytest.mark.db
def test_stage_edits_rejects_a_pending_child_on_an_unknown_mode(
    session_factory: async_sessionmaker[AsyncSession],
):
    cern_login = "pending_unknown_mode"

    async def run() -> tuple[int, dict[int, StagedEdit]]:
        parent, _ = await _committed_chain(session_factory, cern_login, 2)
        async with session_factory() as session:
            with pytest.raises(HTTPException) as exc_info:
                await stage_edits(
                    [
                        _edit_in(
                            parent,
                            cern_login,
                            proposed_children={
                                parent.alias: PendingChild(mode_name="no_such_mode")
                            },
                        )
                    ],
                    _superuser_request(cern_login),
                    session,
                )
        async with session_factory() as session:
            return exc_info.value.status_code, await _open_edits(session, cern_login)

    status, edits = asyncio.run(run())
    assert status == 400
    assert edits == {}


@pytest.mark.db
@pytest.mark.parametrize("wrong", ["alias", "namespace"])
def test_stage_edits_rejects_a_concrete_child_off_the_namespace_edges(
    session_factory: async_sessionmaker[AsyncSession], wrong: str
):
    cern_login = f"concrete_wrong_{wrong}"

    async def run() -> tuple[int, dict[int, StagedEdit]]:
        parent, child = await _committed_chain(session_factory, cern_login, 2)
        assert parent.alias is not None
        children = (
            {"no_such_alias": child.key_id} if wrong == "alias" else {parent.alias: parent.key_id}
        )
        async with session_factory() as session:
            with pytest.raises(HTTPException) as exc_info:
                await stage_edits(
                    [_edit_in(parent, cern_login, proposed_children=children)],
                    _superuser_request(cern_login),
                    session,
                )
        async with session_factory() as session:
            return exc_info.value.status_code, await _open_edits(session, cern_login)

    status, edits = asyncio.run(run())
    assert status == 400
    assert edits == {}


@pytest.mark.db
def test_an_uncommitted_fork_is_hidden_from_other_users(
    session_factory: async_sessionmaker[AsyncSession],
):
    cern_login = "hidden_fork"
    other_login = f"{cern_login}_other"
    fork_name = f"{cern_login}_fork"

    async def run() -> tuple[bool, bool, int, int]:
        parent, leaf = await _committed_chain(session_factory, cern_login, 2)
        async with session_factory() as session:
            namespace_id = await session.scalar(
                select(Mode.namespace_id).where(Mode.id == leaf.mode_id)
            )
            assert namespace_id is not None
            fork = Mode(
                namespace_id=namespace_id, name=fork_name, description="d", created_by=cern_login
            )
            session.add(fork)
            await session.commit()

        async def mode_names(login: str) -> set[str]:
            async with session_factory() as session:
                detail = await get_namespace(namespace_id, _fake_request(login), session)
                return {mode.name for mode in detail.modes}

        owner_sees = fork_name in await mode_names(cern_login)
        other_sees = fork_name in await mode_names(other_login)

        async with session_factory() as session:
            with pytest.raises(HTTPException) as pending_error:
                await stage_edits(
                    [
                        _edit_in(
                            parent,
                            cern_login,
                            proposed_children={parent.alias: PendingChild(mode_name=fork_name)},
                        )
                    ],
                    _superuser_request(other_login),
                    session,
                )
        async with session_factory() as session:
            with pytest.raises(HTTPException) as copy_error:
                await copy_to_mode(
                    CopyIn(
                        **_edit_in(leaf, cern_login, proposed_payload="x").model_dump(),
                        target_mode_name=fork_name,
                    ),
                    _superuser_request(other_login),
                    session,
                )
        return (
            owner_sees,
            other_sees,
            pending_error.value.status_code,
            copy_error.value.status_code,
        )

    assert asyncio.run(run()) == (True, False, 400, 404)


@pytest.mark.db
def test_stage_edits_keeps_a_submitted_pending_child_with_nothing_staged(
    session_factory: async_sessionmaker[AsyncSession],
):
    cern_login = "dangler_submitted"

    async def run() -> tuple[str | None, int, dict[int, StagedEdit]]:
        parent, child = await _committed_chain(session_factory, cern_login, 2)
        async with session_factory() as session:
            await stage_edits(
                [
                    _edit_in(
                        parent,
                        cern_login,
                        proposed_children={parent.alias: PendingChild(mode_name=cern_login)},
                    )
                ],
                _superuser_request(cern_login),
                session,
            )
            return parent.alias, child.mode_id, await _open_edits(session, cern_login)

    alias, child_mode_id, edits = asyncio.run(run())
    assert [edit.proposed_children for edit in edits.values()] == [
        {alias: {"mode_id": child_mode_id}}
    ]


async def _staged_fork_taking_the_child(
    session_factory: async_sessionmaker[AsyncSession],
    cern_login: str,
    chain: list[_Level],
    base_key_id: int | None = None,  # set: the fork is a copy of the parent at this base
) -> tuple[int, StagedEdit]:
    """Stages leaf v2 and a fork of its parent taking it; returns the leaf edit id and the fork."""
    parent, child = chain
    child_edit_id = await _stage_child_and_take_it(session_factory, cern_login, chain)
    async with session_factory() as session:
        namespace_id = await session.scalar(
            select(Mode.namespace_id).where(Mode.id == parent.mode_id)
        )
        assert namespace_id is not None
        fork = Mode(
            namespace_id=namespace_id,
            name=f"{cern_login}_copy",
            description="d",
            created_by=cern_login,
        )
        session.add(fork)
        await session.flush()
        fork_edit = StagedEdit(
            changeset_id=(await _open_edits(session, cern_login))[child.mode_id].changeset_id,
            mode_id=fork.id,
            base_key_id=base_key_id,
            copied_from_key_id=parent.key_id,
            expected_version=1,
            proposed_children={parent.alias: {"mode_id": child.mode_id}},
            comment="fork",
            validation_status="passed",
        )
        session.add(fork_edit)
        await session.commit()
    return child_edit_id, fork_edit


@pytest.mark.db
def test_reset_points_a_fork_at_its_sources_child(
    session_factory: async_sessionmaker[AsyncSession],
):
    cern_login = "dangler_fork"

    async def run() -> tuple[list[_Level], StagedEdit]:
        chain = await _committed_chain(session_factory, cern_login, 2)
        child_edit_id, fork_edit = await _staged_fork_taking_the_child(
            session_factory, cern_login, chain
        )
        async with session_factory() as session:
            await discard_edit(child_edit_id, _superuser_request(cern_login), session)
        async with session_factory() as session:
            return chain, (await _open_edits(session, cern_login))[fork_edit.mode_id]

    (parent, child), after = asyncio.run(run())
    assert after.proposed_children == {parent.alias: child.key_id}
    assert after.validation_status == "passed"


@pytest.mark.db
def test_reset_points_at_a_child_the_changeset_retires(
    session_factory: async_sessionmaker[AsyncSession],
):
    cern_login = "dangler_retired"

    async def run() -> tuple[list[_Level], StagedEdit]:
        chain = await _committed_chain(session_factory, cern_login, 2)
        child_edit_id, fork_edit = await _staged_fork_taking_the_child(
            session_factory, cern_login, chain
        )
        async with session_factory() as session:
            session.add(
                StagedDecommission(
                    changeset_id=fork_edit.changeset_id,
                    key_id=chain[-1].key_id,
                    decommissioned=True,
                )
            )
            await session.commit()
        async with session_factory() as session:
            await discard_edit(child_edit_id, _superuser_request(cern_login), session)
        async with session_factory() as session:
            return chain, (await _open_edits(session, cern_login))[fork_edit.mode_id]

    (parent, child), fork = asyncio.run(run())
    assert fork.proposed_children == {parent.alias: child.key_id}


@pytest.mark.db
def test_reset_points_a_copy_at_its_sources_child_not_the_targets(
    session_factory: async_sessionmaker[AsyncSession],
):
    cern_login = "dangler_copy"

    async def run() -> tuple[list[_Level], StagedEdit]:
        chain = await _committed_chain(session_factory, cern_login, 2)
        # The leaf key has no children, so it stands in for a target tip lacking the alias
        child_edit_id, copy_edit = await _staged_fork_taking_the_child(
            session_factory, cern_login, chain, base_key_id=chain[-1].key_id
        )
        async with session_factory() as session:
            await discard_edit(child_edit_id, _superuser_request(cern_login), session)
        async with session_factory() as session:
            return chain, (await _open_edits(session, cern_login))[copy_edit.mode_id]

    (parent, child), copy = asyncio.run(run())
    assert copy.proposed_children == {parent.alias: child.key_id}


@pytest.mark.db
def test_resolve_bases_restages_onto_a_forked_modes_own_edit(
    session_factory: async_sessionmaker[AsyncSession],
):
    """Fork's v1 has no key for keys_by_locator; must match its own staged edit, not 404."""
    changeset_id, mode_id = asyncio.run(
        _forked_mode(session_factory, cern_login="forker", mode_name="collisions2026")
    )

    async def run():
        async with session_factory() as session:
            return await _resolve_bases(
                [
                    StagedEditIn(
                        subsystem_name="cms_run",
                        namespace_name="clock_source",
                        mode_name="collisions2026",
                        base_version=1,
                        proposed_payload="new payload",
                        comment="edit",
                    )
                ],
                changeset_id,
                session,
            )

    [base] = asyncio.run(run())
    assert base.mode_id == mode_id
    assert base.base_key_id is None
    assert base.expected_version == 1
    assert base.copied_from_key_id is None


@pytest.mark.db
def test_restaging_a_pending_version_taken_by_another_commit_still_conflicts(
    session_factory: async_sessionmaker[AsyncSession],
):
    cern_login = "restage_taken"
    other_request = _superuser_request(f"{cern_login}_other")

    async def run() -> object:
        _, leaf = await _committed_chain(session_factory, cern_login, 2)
        async with session_factory() as session:
            await stage_edits(
                [_edit_in(leaf, cern_login, proposed_payload="mine")],
                _superuser_request(cern_login),
                session,
            )
        async with session_factory() as session:
            await stage_edits(
                [_edit_in(leaf, cern_login, proposed_payload="theirs")], other_request, session
            )
        async with session_factory() as session:
            await commit_changeset(other_request, session, BackgroundTasks())
        async with session_factory() as session:
            await stage_edits(
                [
                    _edit_in(leaf, cern_login, proposed_payload="mine, tweaked").model_copy(
                        update={"base_version": 2}
                    )
                ],
                _superuser_request(cern_login),
                session,
            )
        async with session_factory() as session:
            with pytest.raises(HTTPException) as exc_info:
                await commit_changeset(_superuser_request(cern_login), session, BackgroundTasks())
        return exc_info.value

    error = asyncio.run(run())
    assert isinstance(error, HTTPException)
    assert error.status_code == 409
    assert [(c["base_version"], c["expected_version"], c["tip_version"]) for c in error.detail] == [
        (1, 2, 2)
    ]


@pytest.mark.db
def test_rebase_moves_a_conflicted_edit_onto_the_new_tip_and_commits(
    session_factory: async_sessionmaker[AsyncSession],
):
    cern_login = "rebase_taken"
    request = _superuser_request(cern_login)
    other_request = _superuser_request(f"{cern_login}_other")

    async def run() -> tuple[int, int, int, list[tuple[int, str | None]]]:
        _, leaf = await _committed_chain(session_factory, cern_login, 2)
        async with session_factory() as session:
            await stage_edits(
                [_edit_in(leaf, cern_login, proposed_payload="mine")], request, session
            )
        async with session_factory() as session:
            await stage_edits(
                [_edit_in(leaf, cern_login, proposed_payload="theirs")], other_request, session
            )
        async with session_factory() as session:
            await commit_changeset(other_request, session, BackgroundTasks())
        async with session_factory() as session:
            [edit] = (await rebase_changeset(request, session)).edits
        async with session_factory() as session:
            await commit_changeset(request, session, BackgroundTasks())
        async with session_factory() as session:
            versions = await session.execute(
                select(Key.version, Key.payload)
                .where(Key.mode_id == leaf.mode_id)
                .order_by(Key.version)
            )
            assert edit.based_on is not None
            return (
                edit.based_on.version,
                edit.expected_version,
                list(versions.tuples()),
            )

    based_on, expected, versions = asyncio.run(run())
    assert (based_on, expected) == (2, 3)
    assert versions == [(1, "v1"), (2, "theirs"), (3, "mine")]


@pytest.mark.db
def test_restaging_a_fresh_fork_back_to_its_source_keeps_it_staged(
    session_factory: async_sessionmaker[AsyncSession],
):
    cern_login = "fork_noop"
    request = _superuser_request(cern_login)

    async def run() -> int | None:
        async with session_factory() as session:
            await upsert_app_user({"cern_upn": cern_login, "name": cern_login}, session)
            namespace_id = await session.scalar(
                select(Namespace.id)
                .join(Subsystem, Subsystem.id == Namespace.subsystem_id)
                .where(Subsystem.name == "cms_run", Namespace.name == "clock_source")
            )
            assert namespace_id is not None
            source_mode = Mode(
                namespace_id=namespace_id,
                name="fork_noop_source",
                description="d",
                created_by=cern_login,
            )
            session.add(source_mode)
            changeset = Changeset(created_by=cern_login)
            session.add(changeset)
            await session.flush()
            session.add(
                StagedEdit(
                    changeset_id=changeset.id,
                    mode_id=source_mode.id,
                    base_key_id=None,
                    expected_version=1,
                    proposed_payload="original content",
                    comment="seed",
                    validation_status="skipped",
                )
            )
            await session.commit()

        async with session_factory() as session:
            await commit_changeset(request, session, BackgroundTasks())

        async with session_factory() as session:
            await fork_mode(
                ForkIn(
                    subsystem_name="cms_run",
                    namespace_name="clock_source",
                    mode_name="fork_noop_source",
                    base_version=1,
                    proposed_payload="original content",
                    comment="fork",
                    new_mode_name="fork_noop_target",
                    description="fork",
                ),
                request,
                session,
            )

        async with session_factory() as session:
            await stage_edits(
                [
                    StagedEditIn(
                        subsystem_name="cms_run",
                        namespace_name="clock_source",
                        mode_name="fork_noop_target",
                        base_version=1,
                        proposed_payload="original content",
                        comment="revert",
                    )
                ],
                request,
                session,
            )

        async with session_factory() as session:
            return await session.scalar(
                select(StagedEdit.copied_from_key_id)
                .join(Mode, Mode.id == StagedEdit.mode_id)
                .where(Mode.namespace_id == namespace_id, Mode.name == "fork_noop_target")
            )

    assert asyncio.run(run()) is not None


def test_conflicts_ignores_an_old_base_and_flags_a_taken_version():
    """v1 staged while v3 exists is fine; conflict only once v4 is committed."""
    promoting_edit = StagedEdit(
        id=1, changeset_id=7, mode_id=118, base_key_id=5, expected_version=4, proposed_payload="x"
    )
    taken_edit = StagedEdit(
        id=2, changeset_id=7, mode_id=119, base_key_id=6, expected_version=2, proposed_payload="y"
    )

    rows = [
        # base v1, targets v4, mode still on v3: fine
        _CommitRow(promoting_edit, "cms_run", "clock_source", "default", None, 10, 1, 3, "algo"),
        # targeted v2, tip moved to v2 since: conflict
        _CommitRow(taken_edit, "cms_run", "conf", "default", None, 11, 1, 2, "algo"),
    ]

    conflicts = _conflicts(rows)

    assert len(conflicts) == 1
    assert conflicts[0].namespace_name == "conf"
    assert conflicts[0].base_version == 1
    assert conflicts[0].expected_version == 2
    assert conflicts[0].tip_version == 2


def test_build_keys_lands_on_the_tip_not_the_base():
    """v1 edit promoted while the mode's on v3 commits as v4."""
    edit = StagedEdit(
        id=1,
        changeset_id=7,
        mode_id=118,
        base_key_id=5,
        expected_version=4,
        proposed_payload="x",
        validation_status="passed",
    )
    changeset = Changeset(id=7, created_by="jdoe")

    rows = [_CommitRow(edit, "cms_run", "clock_source", "default", None, 10, 1, 3, "algo")]

    keys = _build_keys(rows, changeset)

    assert [k.version for k in keys] == [4]
    assert keys[0].label == "cms_run/clock_source/default/v4"
    assert keys[0].mode_id == 118
    assert keys[0].namespace_id == 10
    assert keys[0].validation_status == "passed"


def test_rebased_edits_move_the_base_and_keep_the_proposal():
    edit = StagedEdit(
        id=2,
        changeset_id=7,
        mode_id=119,
        base_key_id=6,
        expected_version=2,
        proposed_payload="y",
        proposed_children={"clock": 9},
        comment="point at the new clock",
        validation_status="skipped",
    )

    rebased = _rebased_edits(
        [_CommitRow(edit, "cms_run", "conf", "default", None, 11, 1, 2, None)],
        tip_keys={119: (60, 2)},
    )

    assert len(rebased) == 1
    # Rebased onto the key committed since, so the next commit lands on v3
    assert rebased[0].base_key_id == 60
    assert rebased[0].expected_version == 3
    # The staged proposal survives untouched
    assert rebased[0].proposed_payload == "y"
    assert rebased[0].proposed_children == {"clock": 9}
    assert rebased[0].comment == "point at the new clock"


def test_build_key_children_resolves_pending_to_same_changeset_key():
    parent_key = Key(id=100, mode_id=1, namespace_id=11, version=2, label="cms_run/conf/default/v2")
    child_key = Key(id=101, mode_id=2, namespace_id=20, version=1, label="cms_run/clock/default/v1")

    edit = StagedEdit(
        id=1,
        changeset_id=7,
        mode_id=1,
        base_key_id=5,
        proposed_children={"clock_source": {"mode_id": 2}, "other_child": 9},
    )
    rows = [_CommitRow(edit, "cms_run", "conf", "default", None, 11, 1, 1, None)]

    children = _build_key_children(rows, keys=[parent_key, child_key], namespace_of_key={9: 30})

    by_alias = {c.alias: c for c in children}
    assert by_alias["clock_source"].child_key_id == 101
    assert by_alias["clock_source"].child_namespace_id == 20
    assert by_alias["other_child"].child_key_id == 9
    assert by_alias["other_child"].child_namespace_id == 30
    assert all(c.parent_key_id == 100 and c.parent_namespace_id == 11 for c in children)


def test_build_key_children_raises_when_pending_mode_has_no_key():
    """Another mode of the same namespace being staged doesn't stand in for the named one."""
    parent_key = Key(id=100, mode_id=1, namespace_id=11, version=2, label="cms_run/conf/default/v2")
    other_mode_key = Key(id=102, mode_id=3, namespace_id=20, version=1, label="cms_run/clock/b/v1")
    edit = StagedEdit(
        id=1,
        changeset_id=7,
        mode_id=1,
        base_key_id=5,
        proposed_children={"clock_source": {"mode_id": 2}},
    )
    rows = [_CommitRow(edit, "cms_run", "conf", "default", None, 11, 1, 1, None)]

    with pytest.raises(HTTPException) as exc_info:
        _ = _build_key_children(rows, keys=[parent_key, other_mode_key], namespace_of_key={})

    assert exc_info.value.status_code == 400


def test_build_key_children_picks_the_named_mode_among_two_staged():
    parent_key = Key(id=100, mode_id=1, namespace_id=11, version=2, label="cms_run/conf/default/v2")
    child_a = Key(id=101, mode_id=2, namespace_id=20, version=1, label="cms_run/clock/a/v1")
    child_b = Key(id=102, mode_id=3, namespace_id=20, version=1, label="cms_run/clock/b/v1")
    edit = StagedEdit(
        id=1,
        changeset_id=7,
        mode_id=1,
        base_key_id=5,
        proposed_children={"clock_source": {"mode_id": 3}},
    )
    rows = [_CommitRow(edit, "cms_run", "conf", "default", None, 11, 1, 1, None)]

    [child] = _build_key_children(rows, keys=[parent_key, child_a, child_b], namespace_of_key={})

    assert child.child_key_id == 102


def test_build_key_children_keys_parent_by_mode_not_namespace():
    """Same namespace, two modes edited: each gets its own parent key, not whichever built last."""
    default_key = Key(
        id=100, mode_id=1, namespace_id=11, version=2, label="cms_run/conf/default/v2"
    )
    algo_key = Key(id=200, mode_id=2, namespace_id=11, version=4, label="cms_run/conf/algo/v4")

    default_edit = StagedEdit(
        id=1, changeset_id=7, mode_id=1, base_key_id=5, proposed_children={"a": 9}
    )
    algo_edit = StagedEdit(
        id=2, changeset_id=7, mode_id=2, base_key_id=6, proposed_children={"b": 9}
    )
    rows = [
        _CommitRow(default_edit, "cms_run", "conf", "default", None, 11, 1, 1, None),
        _CommitRow(algo_edit, "cms_run", "conf", "algo", None, 11, 3, 3, None),
    ]

    children = _build_key_children(rows, keys=[default_key, algo_key], namespace_of_key={9: 30})

    by_alias = {c.alias: c for c in children}
    assert by_alias["a"].parent_key_id == 100
    assert by_alias["b"].parent_key_id == 200


def test_build_key_children_raises_on_unknown_concrete_key_id():
    parent_key = Key(id=100, mode_id=1, namespace_id=11, version=2, label="cms_run/conf/default/v2")
    edit = StagedEdit(
        id=1, changeset_id=7, mode_id=1, base_key_id=5, proposed_children={"clock_source": 999}
    )
    rows = [_CommitRow(edit, "cms_run", "conf", "default", None, 11, 1, 1, None)]

    with pytest.raises(HTTPException) as exc_info:
        _ = _build_key_children(rows, keys=[parent_key], namespace_of_key={})

    assert exc_info.value.status_code == 400


@pytest.mark.db
def test_stage_edits_rejects_two_edits_for_the_same_mode(
    session_factory: async_sessionmaker[AsyncSession],
):
    request = _superuser_request("dup_mode")
    edits = [
        StagedEditIn(
            subsystem_name="cms_run",
            namespace_name="clock_source",
            mode_name="default",
            base_version=1,
            proposed_payload=payload,
            comment="dup",
        )
        for payload in ("LHC", "LOCAL")
    ]

    async def run() -> None:
        async with session_factory() as session:
            await stage_edits(edits, request, session)

    with pytest.raises(HTTPException) as exc:
        asyncio.run(run())
    assert exc.value.status_code == 400
