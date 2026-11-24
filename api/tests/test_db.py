"""Smoke tests for the database migrations."""

from typing import Any, TypedDict

import pytest
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError

import migrations.seed as seed_module

pytestmark = pytest.mark.db


class ProbeRow(TypedDict):
    slug: str
    display_name: str
    meta: dict[str, Any] | None


def test_both_branches_applied(engine, alembic_config):
    script = ScriptDirectory.from_config(alembic_config)
    with engine.connect() as conn:
        stored = set(conn.scalars(text("SELECT version_num FROM alembic_version")))

    assert {rev.revision for rev in script.get_all_current(tuple(stored))} == set(
        script.get_heads()
    )


def test_schema_branch_effects(engine):
    with engine.connect() as conn:
        assert conn.scalar(
            text("SELECT NOT rolcanlogin FROM pg_roles WHERE rolname = 'keytree_app'")
        ), "keytree_app must be a privilege bundle, not a login"


def test_ready_reports_ok(client):
    response = client.get("/api/health/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_seed_inserts_then_upserts(engine, monkeypatch):
    rows: list[ProbeRow] = [
        {"slug": "cms", "display_name": "CMS", "meta": {"kind": "root"}},
        {"slug": "l1_hlt", "display_name": "L1 + HLT", "meta": None},
    ]
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE probe (id serial PRIMARY KEY, slug text UNIQUE, "
                "display_name text, meta jsonb)"
            )
        )
        monkeypatch.setattr(seed_module.op, "get_bind", lambda: conn)

        seed_module.upsert("probe", rows, key=["slug"])
        assert conn.execute(text("SELECT count(*) FROM probe")).scalar() == 2

        seed_module.upsert("probe", rows, key=["slug"])  # idempotent
        assert conn.execute(text("SELECT count(*) FROM probe")).scalar() == 2

        renamed: list[ProbeRow] = [{"slug": "cms", "display_name": "RENAMED", "meta": None}]
        seed_module.upsert("probe", renamed, key=["slug"])
        assert conn.execute(text("SELECT count(*) FROM probe")).scalar() == 2
        assert (
            conn.execute(text("SELECT display_name FROM probe WHERE slug = 'cms'")).scalar()
            == "RENAMED"
        )

        conn.execute(text("DROP TABLE probe"))


def test_app_role_reads_but_cannot_write(app_engine):
    with app_engine.connect() as conn:
        assert conn.scalar(text("SELECT version_num FROM alembic_version"))
    for statement in (
        "CREATE TABLE nope (id int)",
        "INSERT INTO alembic_version VALUES ('x')",
    ):
        with app_engine.connect() as conn:
            with pytest.raises(ProgrammingError, match="permission denied"):
                conn.execute(text(statement))
