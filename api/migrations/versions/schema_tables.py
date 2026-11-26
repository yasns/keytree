"""core_tables

Revision ID: schema_tables
Revises: schema_grants
Create Date: 2026-08-24 17:21:05.645905

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "schema_tables"
down_revision: str | Sequence[str] | None = "schema_grants"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    _ = op.create_table(
        "app_user",
        sa.Column("cern_login", sa.String(length=64), nullable=False),
        sa.Column("display_name", sa.String(length=64), nullable=False),
        sa.Column("email", sa.String(length=254), nullable=True),
        sa.PrimaryKeyConstraint("cern_login", name=op.f("pk_app_user")),
    )
    op.execute("GRANT SELECT, INSERT ON app_user TO keytree_app")
    op.execute("GRANT UPDATE (display_name, email) ON app_user TO keytree_app")

    _ = op.create_table(
        "role",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("cern_role_name", sa.String(length=64), nullable=False),
        sa.Column("notification_email", sa.String(length=254), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_role")),
        sa.UniqueConstraint("cern_role_name", name=op.f("uq_role_cern_role_name")),
    )
    op.execute("GRANT SELECT ON role TO keytree_app")

    _ = op.create_table(
        "subsystem",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("display_name", sa.String(length=64), nullable=True),
        sa.Column("category", sa.String(length=64), nullable=False),
        sa.CheckConstraint(
            "category IN ('top_level', 'subsystem')", name=op.f("ck_subsystem_category_enum")
        ),
        sa.CheckConstraint("name ~ '^[a-z0-9_]+$'", name=op.f("ck_subsystem_name_slug")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_subsystem")),
        sa.UniqueConstraint("name", name=op.f("uq_subsystem_name")),
    )
    op.execute("GRANT SELECT ON subsystem TO keytree_app")

    _ = op.create_table(
        "changeset",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("created_by", sa.String(length=64), nullable=False),
        sa.Column("committed_with_roles", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("committed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "(committed_at IS NULL) = (committed_with_roles IS NULL)",
            name=op.f("ck_changeset_commit_complete"),
        ),
        sa.ForeignKeyConstraint(
            ["created_by"], ["app_user.cern_login"], name=op.f("fk_changeset_created_by_app_user")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_changeset")),
    )
    op.create_index(
        "uq_changeset_created_by_open",
        "changeset",
        ["created_by"],
        unique=True,
        postgresql_where=sa.text("committed_at IS NULL"),
    )
    op.execute("GRANT SELECT, INSERT, DELETE ON changeset TO keytree_app")
    op.execute("GRANT UPDATE (committed_with_roles, committed_at) ON changeset TO keytree_app")
    op.execute("GRANT USAGE ON SEQUENCE changeset_id_seq TO keytree_app")

    _ = op.create_table(
        "role_subsystem",
        sa.Column("role_id", sa.Integer(), nullable=False),
        sa.Column("subsystem_id", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["role_id"], ["role.id"], name=op.f("fk_role_subsystem_role_id_role")
        ),
        sa.ForeignKeyConstraint(
            ["subsystem_id"],
            ["subsystem.id"],
            name=op.f("fk_role_subsystem_subsystem_id_subsystem"),
        ),
        sa.PrimaryKeyConstraint("role_id", "subsystem_id", name=op.f("pk_role_subsystem")),
    )
    op.execute("GRANT SELECT ON role_subsystem TO keytree_app")

    _ = op.create_table(
        "namespace",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("subsystem_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("category", sa.String(length=64), nullable=True),
        sa.Column("format", sa.String(length=32), nullable=True),
        sa.CheckConstraint(
            "category IN "
            + "('algo', 'infra', 'run_settings', 'hardware', 'tcds', 'l1_menu', 'external')",
            name=op.f("ck_namespace_category_enum"),
        ),
        sa.CheckConstraint(
            "category IS NOT NULL OR format IS NULL", name=op.f("ck_namespace_format_leaf_only")
        ),
        sa.CheckConstraint("name ~ '^[a-z0-9_]+$'", name=op.f("ck_namespace_name_slug")),
        sa.ForeignKeyConstraint(
            ["subsystem_id"], ["subsystem.id"], name=op.f("fk_namespace_subsystem_id_subsystem")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_namespace")),
        sa.UniqueConstraint("subsystem_id", "name", name=op.f("uq_namespace_subsystem_id_name")),
    )
    op.execute("GRANT SELECT ON namespace TO keytree_app")

    _ = op.create_table(
        "mode",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("namespace_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("description", sa.String(length=255), nullable=False),
        sa.Column("forked_from_key_id", sa.Integer(), nullable=True),
        sa.Column("created_by", sa.String(length=64), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("archived_by", sa.String(length=64), nullable=True),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("name ~ '^[a-z0-9_]+$'", name=op.f("ck_mode_name_slug")),
        sa.CheckConstraint(
            "(archived_at IS NULL) = (archived_by IS NULL)",
            name=op.f("ck_mode_archival_complete"),
        ),
        sa.ForeignKeyConstraint(
            ["created_by"], ["app_user.cern_login"], name=op.f("fk_mode_created_by_app_user")
        ),
        sa.ForeignKeyConstraint(
            ["archived_by"],
            ["app_user.cern_login"],
            name=op.f("fk_mode_archived_by_app_user"),
        ),
        sa.ForeignKeyConstraint(
            ["forked_from_key_id", "namespace_id"],
            ["key.id", "key.namespace_id"],
            name=op.f("fk_mode_forked_from_key_id_namespace_id_key"),
            use_alter=True,
        ),
        sa.ForeignKeyConstraint(
            ["namespace_id"], ["namespace.id"], name=op.f("fk_mode_namespace_id_namespace")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_mode")),
        sa.UniqueConstraint("id", "namespace_id", name=op.f("uq_mode_id_namespace_id")),
        sa.UniqueConstraint("namespace_id", "name", name=op.f("uq_mode_namespace_id_name")),
    )
    op.execute("GRANT SELECT, INSERT, DELETE ON mode TO keytree_app")
    op.execute("GRANT UPDATE (archived_by, archived_at) ON mode TO keytree_app")
    op.execute("GRANT USAGE ON SEQUENCE mode_id_seq TO keytree_app")

    _ = op.create_table(
        "staged_archival",
        sa.Column("changeset_id", sa.Integer(), nullable=False),
        sa.Column("mode_id", sa.Integer(), nullable=False),
        sa.Column("archived", sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(
            ["changeset_id"],
            ["changeset.id"],
            name=op.f("fk_staged_archival_changeset_id_changeset"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["mode_id"], ["mode.id"], name=op.f("fk_staged_archival_mode_id_mode")
        ),
        sa.PrimaryKeyConstraint("changeset_id", "mode_id", name=op.f("pk_staged_archival")),
    )
    op.execute("GRANT SELECT, INSERT, DELETE ON staged_archival TO keytree_app")

    _ = op.create_table(
        "namespace_edge",
        sa.Column("parent_namespace_id", sa.Integer(), nullable=False),
        sa.Column("child_namespace_id", sa.Integer(), nullable=False),
        sa.Column("alias", sa.String(length=64), nullable=False),
        sa.CheckConstraint("alias ~ '^[a-z0-9_]+$'", name=op.f("ck_namespace_edge_alias_slug")),
        sa.CheckConstraint(
            "parent_namespace_id <> child_namespace_id", name=op.f("ck_namespace_edge_no_self_loop")
        ),
        sa.ForeignKeyConstraint(
            ["child_namespace_id"],
            ["namespace.id"],
            name=op.f("fk_namespace_edge_child_namespace_id_namespace"),
        ),
        sa.ForeignKeyConstraint(
            ["parent_namespace_id"],
            ["namespace.id"],
            name=op.f("fk_namespace_edge_parent_namespace_id_namespace"),
        ),
        sa.PrimaryKeyConstraint(
            "parent_namespace_id", "child_namespace_id", "alias", name=op.f("pk_namespace_edge")
        ),
        sa.UniqueConstraint(
            "parent_namespace_id", "alias", name=op.f("uq_namespace_edge_parent_namespace_id_alias")
        ),
    )
    op.execute("GRANT SELECT ON namespace_edge TO keytree_app")

    _ = op.create_table(
        "staged_edit",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("changeset_id", sa.Integer(), nullable=False),
        sa.Column("mode_id", sa.Integer(), nullable=False),
        sa.Column("base_key_id", sa.Integer(), nullable=True),
        sa.Column("copied_from_key_id", sa.Integer(), nullable=True),
        sa.Column("expected_version", sa.Integer(), nullable=False),
        sa.Column("proposed_payload", sa.Text(), nullable=True),
        sa.Column("proposed_children", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("comment", sa.Text(), nullable=False),
        sa.Column("validation_status", sa.String(length=255), nullable=False),
        sa.CheckConstraint(
            "validation_status IN ('skipped', 'passed', 'failed')",
            name=op.f("ck_staged_edit_validation_status_enum"),
        ),
        sa.CheckConstraint(
            "proposed_payload IS NOT NULL OR proposed_children IS NOT NULL",
            name=op.f("ck_staged_edit_proposes_something"),
        ),
        sa.CheckConstraint(
            "expected_version > 0",
            name=op.f("ck_staged_edit_expected_version_positive"),
        ),
        sa.ForeignKeyConstraint(
            ["base_key_id", "mode_id"],
            ["key.id", "key.mode_id"],
            name=op.f("fk_staged_edit_base_key_id_mode_id_key"),
            use_alter=True,
        ),
        sa.ForeignKeyConstraint(
            ["changeset_id"],
            ["changeset.id"],
            name=op.f("fk_staged_edit_changeset_id_changeset"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["copied_from_key_id"],
            ["key.id"],
            name=op.f("fk_staged_edit_copied_from_key_id_key"),
            use_alter=True,
        ),
        sa.ForeignKeyConstraint(["mode_id"], ["mode.id"], name=op.f("fk_staged_edit_mode_id_mode")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_staged_edit")),
        sa.UniqueConstraint(
            "changeset_id", "mode_id", name=op.f("uq_staged_edit_changeset_id_mode_id")
        ),
    )
    op.execute("GRANT SELECT, INSERT, DELETE ON staged_edit TO keytree_app")
    op.execute("GRANT USAGE ON SEQUENCE staged_edit_id_seq TO keytree_app")

    _ = op.create_table(
        "key",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("mode_id", sa.Integer(), nullable=False),
        sa.Column("namespace_id", sa.Integer(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("label", sa.String(length=255), nullable=False),
        sa.Column("payload", sa.Text(), nullable=True),
        sa.Column("staged_edit_id", sa.Integer(), nullable=False),
        sa.Column("created_by", sa.String(length=64), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("comment", sa.Text(), nullable=False),
        sa.Column("validation_status", sa.String(length=255), nullable=False),
        sa.Column("decommissioned_by", sa.String(length=64), nullable=True),
        sa.Column("decommissioned_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "validation_status IN ('skipped', 'passed', 'failed')",
            name=op.f("ck_key_validation_status_enum"),
        ),
        sa.CheckConstraint(
            "label ~ '^[a-z0-9_]+/[a-z0-9_]+/[a-z0-9_]+/v[0-9]+$'", name=op.f("ck_key_label_format")
        ),
        sa.CheckConstraint("version > 0", name=op.f("ck_key_version_positive")),
        sa.CheckConstraint(
            "(decommissioned_at IS NULL) = (decommissioned_by IS NULL)",
            name=op.f("ck_key_decommission_complete"),
        ),
        sa.ForeignKeyConstraint(
            ["created_by"], ["app_user.cern_login"], name=op.f("fk_key_created_by_app_user")
        ),
        sa.ForeignKeyConstraint(
            ["decommissioned_by"],
            ["app_user.cern_login"],
            name=op.f("fk_key_decommissioned_by_app_user"),
        ),
        sa.ForeignKeyConstraint(
            ["mode_id", "namespace_id"],
            ["mode.id", "mode.namespace_id"],
            name=op.f("fk_key_mode_id_namespace_id_mode"),
        ),
        sa.ForeignKeyConstraint(
            ["staged_edit_id"], ["staged_edit.id"], name=op.f("fk_key_staged_edit_id_staged_edit")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_key")),
        sa.UniqueConstraint("id", "mode_id", name=op.f("uq_key_id_mode_id")),
        sa.UniqueConstraint("id", "namespace_id", name=op.f("uq_key_id_namespace_id")),
        sa.UniqueConstraint("label", name=op.f("uq_key_label")),
        sa.UniqueConstraint("mode_id", "version", name=op.f("uq_key_mode_id_version")),
        sa.UniqueConstraint("staged_edit_id", name=op.f("uq_key_staged_edit_id")),
    )
    op.execute("GRANT SELECT, INSERT ON key TO keytree_app")
    op.execute("GRANT UPDATE (decommissioned_by, decommissioned_at) ON key TO keytree_app")
    op.execute("GRANT USAGE ON SEQUENCE key_id_seq TO keytree_app")

    _ = op.create_table(
        "key_child",
        sa.Column("parent_key_id", sa.Integer(), nullable=False),
        sa.Column("alias", sa.String(length=64), nullable=False),
        sa.Column("child_key_id", sa.Integer(), nullable=False),
        sa.Column("parent_namespace_id", sa.Integer(), nullable=False),
        sa.Column("child_namespace_id", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["child_key_id", "child_namespace_id"],
            ["key.id", "key.namespace_id"],
            name=op.f("fk_key_child_child_key_id_child_namespace_id_key"),
        ),
        sa.ForeignKeyConstraint(
            ["parent_key_id", "parent_namespace_id"],
            ["key.id", "key.namespace_id"],
            name=op.f("fk_key_child_parent_key_id_parent_namespace_id_key"),
        ),
        sa.ForeignKeyConstraint(
            ["parent_namespace_id", "child_namespace_id", "alias"],
            [
                "namespace_edge.parent_namespace_id",
                "namespace_edge.child_namespace_id",
                "namespace_edge.alias",
            ],
            name=op.f("fk_key_child_parent_namespace_id_child_namespace_id_alias_namespace_edge"),
        ),
        sa.PrimaryKeyConstraint("parent_key_id", "alias", name=op.f("pk_key_child")),
    )
    op.execute("GRANT SELECT, INSERT ON key_child TO keytree_app")

    _ = op.create_table(
        "staged_decommission",
        sa.Column("changeset_id", sa.Integer(), nullable=False),
        sa.Column("key_id", sa.Integer(), nullable=False),
        sa.Column("decommissioned", sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(
            ["changeset_id"],
            ["changeset.id"],
            name=op.f("fk_staged_decommission_changeset_id_changeset"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["key_id"], ["key.id"], name=op.f("fk_staged_decommission_key_id_key")
        ),
        sa.PrimaryKeyConstraint("changeset_id", "key_id", name=op.f("pk_staged_decommission")),
    )
    op.execute("GRANT SELECT, INSERT, DELETE ON staged_decommission TO keytree_app")


def downgrade() -> None:
    op.drop_table("staged_decommission")
    op.drop_table("key_child")
    op.drop_table("key")
    op.drop_table("staged_edit")
    op.drop_table("namespace_edge")
    op.drop_table("staged_archival")
    op.drop_table("mode")
    op.drop_table("namespace")
    op.drop_table("role_subsystem")
    op.drop_index(
        "uq_changeset_created_by_open",
        table_name="changeset",
        postgresql_where=sa.text("committed_at IS NULL"),
    )
    op.drop_table("changeset")
    op.drop_table("subsystem")
    op.drop_table("role")
    op.drop_table("app_user")
