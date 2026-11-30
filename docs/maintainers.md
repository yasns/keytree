# Keytree maintainer guide

This guide explains how Keytree is built, secured and deployed, and how to change its catalog. For using the editor, see [operators.md](operators.md). For local setup, see the [README](../README.md).

## Contents
1. [Architecture](#architecture)
2. [Domain model](#domain-model)
3. [Access control](#access-control)
4. [Retiring modes and keys](#retiring-modes-and-keys)
5. [Validation](#validation)
6. [Reading configurations (`/aggregate`)](#reading-configurations-aggregate)
7. [CERN Application Portal and groups](#cern-application-portal-and-groups)
8. [Recipes: changing the catalog](#recipes-changing-the-catalog)
9. [Migrations](#migrations)
10. [Commissioning: replacing the legacy catalog](#commissioning-replacing-the-legacy-catalog)
11. [Deployment and database bootstrap](#deployment-and-database-bootstrap)
12. [Local development](#local-development)

## Architecture

| Part | Stack | Where |
|---|---|---|
| API | FastAPI, async SQLAlchemy (psycopg), [tsgauth](https://pypi.org/project/tsgauth/) for CERN SSO (OIDC) | `api/` |
| Web | Vue, Vuetify, Pinia, Monaco (YAML editor with JSON-schema validation) | `web/` |
| Database | PostgreSQL ([DBoD](https://dbod.web.cern.ch) when deployed), schema and data managed by Alembic | `api/migrations/` |
| Mail | SMTP. Locally it goes to Mailpit | `api/` |

There are three environments, `main`, `dev` and `test`. Each is a branch that deploys itself (see [Deployment](#deployment-and-database-bootstrap)).

Every `/api` route needs a CERN SSO login, except the health checks, the login flow and the OpenAPI docs (`/api/docs`). Any logged-in user can read everything; writing needs a role (see [Access control](#access-control)).

## Domain model

The tables are defined in [`api/app/db/models.py`](../api/app/db/models.py). Any name that appears in URLs and key labels (subsystem, namespace, mode, edge alias) must match `^[a-z0-9_]+$`, and the database rejects anything else.

```mermaid
erDiagram
    SUBSYSTEM ||--o{ NAMESPACE : owns
    NAMESPACE ||--o{ NAMESPACE_EDGE : "parent of"
    NAMESPACE ||--o{ NAMESPACE_EDGE : "child of"
    NAMESPACE ||--o{ MODE : has
    MODE ||--o{ KEY : "versions v1..vN"
    KEY |o--o{ MODE : "forked into"
    KEY ||--o{ KEY_CHILD : "bundle points to"
    KEY ||--o{ KEY_CHILD : "pointed to by"
    KEY_CHILD }o--|| NAMESPACE_EDGE : "allowed by"
    CHANGESET ||--o{ STAGED_EDIT : contains
    CHANGESET ||--o{ STAGED_ARCHIVAL : contains
    CHANGESET ||--o{ STAGED_DECOMMISSION : contains
    STAGED_EDIT }o--|| MODE : "next version of"
    STAGED_EDIT }o--o| KEY : "based on"
    STAGED_EDIT }o--o| KEY : "copied from"
    STAGED_EDIT ||--o| KEY : "becomes on commit"
    STAGED_ARCHIVAL }o--|| MODE : toggles
    STAGED_DECOMMISSION }o--|| KEY : toggles
    ROLE ||--o{ ROLE_SUBSYSTEM : grants
    SUBSYSTEM ||--o{ ROLE_SUBSYSTEM : "writable via"
    APP_USER ||--o{ CHANGESET : creates
```

### Catalog (written only by migrations)

- A **subsystem** is a unit of ownership, such as `ugt`. Its `category` is `top_level` for run-level trees and `subsystem` for everything else.
- A **namespace** is a slot inside a subsystem that holds configuration. There are two kinds:
  - A **leaf** has a `category` (e.g. `algo`, `hardware`, `external`) and holds a text payload. Its `format` (e.g. `yaml`) picks the editor language. An `external` leaf holds a single value chosen from a list owned by another system, such as HLT menus, CMSSW releases or run keys. For now those lists are placeholders in [`web/src/external.ts`](../web/src/external.ts) (see [Commissioning](#what-is-legacy-or-demo)).
  - A **bundle** has neither `category` nor `format`, and no payload. Its keys point at keys in child namespaces.
- A **namespace edge** is a named (aliased) link from a parent namespace to a child, and together a bundle's edges define its slots. Edges may cross subsystems. Aliases only need to be unique within a parent, so a parent can point at the same child several times under different names.

### Access (written only by migrations)

- A **role** is the name of a CERN Application Portal role (`cern_role_name`) plus one `notification_email`.
- **Role subsystems** say which subsystems each role may write.

### Content (written through the API)

- A **mode** is a named line of versions in a namespace, such as `ugt/conf/pp`. A forked mode remembers the key it started from in `forked_from_key_id`, which must be in the same namespace; the seeded `default` modes have none. A mode can be archived, which sets `archived_at` and `archived_by`.
- A **key** is one immutable version of a mode. Its label, `<subsystem>/<namespace>/<mode>/v<N>`, is unique across the whole database.
  - A leaf key stores a `payload`. A bundle key instead has one `key_child` row per alias, and each row must match a `namespace_edge`, so a bundle can only point where the catalog allows.
  - The editor records a `validation_status` (`skipped`, `passed` or `failed`) when the key is saved.
  - A key can be decommissioned, which sets `decommissioned_at` and `decommissioned_by`. It is never deleted.
- A **changeset** is a user's unit of work, and each user has at most one open at a time (a unique index enforces this). It holds:
  - **staged edits**, each a proposed next version of a mode. There is at most one per mode, and staging the same mode again replaces it. An edit carries the payload or children, a comment, the `expected_version` used to detect conflicts, and optionally the `base_key_id` it builds on and the `copied_from_key_id` it was copied from;
  - **staged archivals** and **staged decommissions**, which archive or unarchive a mode and decommission or recommission a key.

  Committing turns the staged edits into keys and applies the archivals and decommissions, all in one transaction. The staged edits are kept, and each new key points back to its edit through `staged_edit_id`. The commit also sets `committed_at` and records the user's roles at that moment in `committed_with_roles`.
- An **app user** is created or updated from the SSO claims whenever someone stages a change. The `keytree_app` user ("System") is the author of all seeded rows.

### Invariants the database enforces

The API connects as `keytree_api`, which only has the privileges granted to `keytree_app` (see [Grants](#grants)). That means:
- The catalog tables (`subsystem`, `namespace`, `namespace_edge`, `role`, `role_subsystem`) are read-only for the API. Only migrations change them.
- `key` and `key_child` are insert-only, except that the API may update the decommission columns on `key`.
- `mode` rows can be inserted and deleted (when a staged fork is discarded), but the only columns the API can update are the archival ones.

## Access control

Write access is worked out in three steps:
1. The SSO token's `resource_access.keytree.roles` claim lists the user's roles in the `keytree` application.
2. Those role names are looked up in `role.cern_role_name`, and `role_subsystem` turns them into a set of writable subsystems.
3. Any request that touches a subsystem outside that set is rejected with a 403. The check runs on every write and again at commit, so a role that is removed mid-session takes effect at commit time.

The web app fetches the same set to decide which keys to open read-only.

`keytree_superuser` is mapped to every subsystem, but only because each subsystem was added to it explicitly. A new subsystem has to be added too (see [recipes](#add-a-subsystem-namespaces-and-edges)).

## Retiring modes and keys

When to archive a mode and when to decommission a key is covered in [operators.md](operators.md#archive-or-decommission). Whichever way a key was retired, the API applies the same rules:
- **Pointing at it:** new staged edits can't use a retired key as a bundle child, and the commit checks this again.
- **Building on it:** a decommissioned key can still be the base of a new version, or the source of a fork or copy, because that's how you fix a broken version. An archived mode takes no new versions, but you can still fork from it, because forking is the only way off a frozen mode.
- **Retiring it:** you can't retire something that your own pending edits still use as a child, and you can't archive a mode you have a pending edit on.

## Validation

### Today: JSON Schema in the editor

Validation currently runs in the browser while the user edits. Every YAML payload is checked against a single schema, [`web/src/schemas/shepherd.json`](../web/src/schemas/shepherd.json). XML and plain text are not checked.

Because it only ever sees one document, it can't check consistency across keys (for example, prescales against the algorithms in the L1 menu), values owned by other systems, or anything about the actual hardware.

The schema describes [ShepHerd](https://shepherd-fwk.docs.cern.ch/user-guide/config-file.html) config files and uses most JSON Schema features, so it's a good starting point for writing new schemas.

Here's how the result travels:
1. When the user saves, the editor records a `validation_status`: `passed`, `failed` (any error or warning), or `skipped` (non-YAML content, bundle edits and external values).
2. The status is stored on the staged edit and copied to the key at commit.
3. Pending Changes flags failed edits, and committing them needs an explicit confirmation.

So it's a warning, not a gate. It's also **asserted by the client**: the API stores whatever status it is sent and does not re-validate.

### Future: validation against external systems

Checks that need outside knowledge, such as prescales against the menu or the prescale service, belong on the server, which would call the owning systems' APIs. Such validation should:
- be computed by the server, not asserted by the client;
- block the stage or commit with a 4xx that names the problem, instead of just recording a warning;
- show its results per edit in Pending Changes, where `validation_status` appears today;
- use per-namespace schemas in place of the single YAML schema.

Adding a new status value needs a schema migration, because a check constraint on `staged_edit` and `key` limits `validation_status` to the current values.

## Reading configurations (`/aggregate`)

This endpoint is a **demo**. Nothing calls it yet, and its shape may change.

```
GET /api/keys/{subsystem}/{namespace}/{mode}/v{N}/aggregate
```

It returns everything under one key as a nested tree, following bundle children recursively across subsystems all the way down to the payloads. This is what a downstream system such as run control or the online software would read to get the full configuration behind a key. The response schema is in `/api/docs`.

Before anyone depends on it, keep in mind:
- It needs a CERN SSO login like every other key route, and there is no way yet for a machine consumer to obtain a token.
- It doesn't filter retired keys. It returns whatever the bundle points to, including decommissioned keys and keys of archived modes.
- A key that reappears among its own ancestors is returned without children, so a cycle can't recurse forever.

## CERN Application Portal and groups

Groups control both write access and notifications. Adding or removing a person only means changing a group's membership; requests go to `keytree-admins@cern.ch`.

```mermaid
flowchart LR
    person([Person]) -- member of --> group["keytree-#lt;subsystem#gt; group"]
    group -- linked to --> role["keytree_#lt;subsystem#gt;_expert role<br/>(App Portal)"]
    role -- "role_subsystem (Keytree DB)" --> subsystems["Writable subsystem(s)"]
    group -- group address --> email["role.notification_email"]
    email -. commit mails .-> group
```

### The application and its OIDC client

The API authenticates against an application registered in the [CERN Application Portal](https://application-portal.web.cern.ch/), and `OIDC_CLIENT_ID` and `OIDC_CLIENT_SECRET` come from its SSO registration.

The client ID must be `keytree` in every environment where people should be able to write. Roles are read from the token's `resource_access.keytree`, so a client with any other ID, such as `keytree-dev`, delivers its roles under a different key and leaves everyone read-only.

### Roles

Each role in the portal needs an identifier that matches a `role.cern_role_name` in the database, for example `keytree_ugt_expert`. A role that exists on only one side grants nothing.

To add one:
1. In the Application Portal, open the Keytree application, go to *Roles* and choose *Add role*. Use the identifier `keytree_<subsystem>_expert`.
2. Link the role to the `keytree-<subsystem>` group.
3. Leave "required to access my application" off, so that other groups can still log in.
4. Leave "applies to all authenticated users" off, so that the role really requires group membership.
5. Set a minimum level of assurance if you need one.

### Groups and notification addresses

Each role is linked to its own group, for example `keytree_ugt_expert` to `keytree-ugt`. The admin role, `keytree_superuser`, is linked to `keytree-admins`.

The portal creates a mailing address for each group (`<group>@cern.ch`), and that address is what goes into `role.notification_email`.

Make sure the group accepts mail from the `SMTP_FROM` address, otherwise notifications are silently dropped. In the Groups Portal, under the group's email properties, either add that address as a custom sender or restrict sending to authenticated senders with a CERN mailbox.

### Who receives commit emails

After each commit, Keytree sends one email per subsystem the commit touched. It goes to the `notification_email` of every role mapped to that subsystem, with duplicates removed. In practice:
- `keytree-admins`, through `keytree_superuser`, receives every subsystem's email;
- roles that share an address only produce one copy;
- a subsystem whose roles have no address gets no email.

Each email lists the changes, with links back to the app built from `APP_BASE_URL`.

Sending is best-effort and happens after the commit is already saved. A failure is logged and not retried. Leaving `SMTP_HOST` empty turns sending off entirely.

## Recipes: changing the catalog

Every catalog change is a **new revision on the `data` branch**. Never edit a revision that has already been applied (see [the cut-over rule](#4-the-cut-over-rule)). Create the revision from `api/` (see [Migrations](#migrations)), then run `make test`. The helpers used in the examples below live in [`api/migrations/seed.py`](../api/migrations/seed.py).

### Add a subsystem, namespaces and edges

A new subsystem needs:
- its subsystem row;
- its namespaces;
- edges between its namespaces, plus an edge from an existing parent bundle so that it's reachable from the top-level tree;
- write access for its expert role and for `keytree_superuser`;
- **a `default` mode with an empty v1 key in every new namespace**.

Your revision has to create all of these itself, because the seed revisions only covered the namespaces that existed when they ran.

```python
"""add the foo subsystem

Revision ID: data_add_foo
Revises: <current data head>
"""

from alembic import op

from migrations.seed import (
    DEFAULT_MODE_DESCRIPTION,
    insert_changeset,
    insert_key,
    insert_mode,
    namespace_ids_global,
    subsystem_ids,
    upsert,
)

revision = "data_add_foo"
down_revision = "<current data head>"
branch_labels = None
depends_on = "<schema revision that creates the tables>"

# namespace -> (category, format); category None = bundle
NAMESPACES = {"conf": (None, None), "algo": ("algo", "yaml"), "hw": ("hardware", "yaml")}


def upgrade() -> None:
    bind = op.get_bind()
    upsert("subsystem", [{"name": "foo", "display_name": "Foo", "category": "subsystem"}], key=["name"])
    foo = subsystem_ids(bind)["foo"]
    upsert(
        "namespace",
        [
            {"subsystem_id": foo, "name": name, "category": category, "format": fmt}
            for name, (category, fmt) in NAMESPACES.items()
        ],
        key=["subsystem_id", "name"],
    )

    ns = namespace_ids_global(bind)
    edges = [
        (("foo", "conf"), ("foo", "algo"), "algo"),
        (("foo", "conf"), ("foo", "hw"), "hw"),
        (("<parent subsystem>", "conf"), ("foo", "conf"), "foo_conf"),  # hook into the global tree
    ]
    upsert(
        "namespace_edge",
        [{"parent_namespace_id": ns[p], "child_namespace_id": ns[c], "alias": a} for p, c, a in edges],
        key=["parent_namespace_id", "child_namespace_id", "alias"],
    )

    # default mode + empty v1 key per new namespace
    changeset_id = insert_changeset(bind, "keytree_app", ["keytree_superuser"])
    for name, (category, _) in NAMESPACES.items():
        namespace_id = ns[("foo", name)]
        mode_id = insert_mode(bind, namespace_id, "default", DEFAULT_MODE_DESCRIPTION, "keytree_app")
        insert_key(
            bind,
            changeset_id=changeset_id,
            mode_id=mode_id,
            namespace_id=namespace_id,
            version=1,
            label=f"foo/{name}/default/v1",
            created_by="keytree_app",
            comment=DEFAULT_MODE_DESCRIPTION,
            **({"payload": ""} if category else {"children": {}}),
        )

    # write access: see "Add a role" below


def downgrade() -> None:
    pass
```

A few things to watch:
- **Naming:** leaves under a nested bundle are prefixed with the bundle's name (`rs` → `rs_mp7`), while leaves directly under `conf` keep their own name.
- **Parent bundles:** adding an edge to an existing bundle doesn't change any of its existing keys. The new slot stays empty until someone commits a new version of the parent.
- **External leaves:** until the option lists come from the owning systems, a new `external` leaf also needs a hard-coded list in [`web/src/external.ts`](../web/src/external.ts).

### Add a role, or change which subsystems it can write

1. Create the group and the portal role, and link them (see [above](#cern-application-portal-and-groups)).
2. Add a data revision:

```python
upsert(
    "role",
    [{"cern_role_name": "keytree_foo_expert", "notification_email": "keytree-foo@cern.ch"}],
    key=["cern_role_name"],
)
bind = op.get_bind()
role_id = bind.scalar(text("SELECT id FROM role WHERE cern_role_name = 'keytree_foo_expert'"))
superuser_id = bind.scalar(text("SELECT id FROM role WHERE cern_role_name = 'keytree_superuser'"))
foo = subsystem_ids(bind)["foo"]
upsert(
    "role_subsystem",
    [{"role_id": role_id, "subsystem_id": foo}, {"role_id": superuser_id, "subsystem_id": foo}],
    key=["role_id", "subsystem_id"],
)
```

A role can be mapped to several subsystems, and a subsystem to several roles. In that case, all of those roles' addresses receive the subsystem's emails.

### Change a notification address

```python
op.execute(
    "UPDATE role SET notification_email = 'keytree-foo-experts@cern.ch' "
    "WHERE cern_role_name = 'keytree_foo_expert'"
)
```

Setting the address to `NULL` stops that role's emails without changing its access.

### Remove access, or remove a role

```python
op.execute("""
    DELETE FROM role_subsystem
    WHERE role_id = (SELECT id FROM role WHERE cern_role_name = 'keytree_foo_expert')
""")  # add "AND subsystem_id = ..." to revoke a single subsystem
op.execute("DELETE FROM role WHERE cern_role_name = 'keytree_foo_expert'")
```

Then delete the role in the Application Portal as well. Commit history isn't affected, because `changeset.committed_with_roles` stores role names as JSON rather than foreign keys.

### Retire a subsystem or namespace

The normal way is for experts to archive its modes in the UI. The catalog rows and keys stay, everything remains readable, and nothing can be edited any more.

Deleting catalog rows is only possible while nothing references them. Keys are insert-only and referenced from bundles, changesets and staged edits, so once real keys exist, deleting means rewriting history. Don't do it.

Before any real keys exist, you can delete in a revision, in foreign-key order: `key_child`, then `staged_*` and `key`, then `mode`, `namespace_edge`, `namespace`, `role_subsystem` and finally `subsystem`. Because `key` and `staged_edit` reference each other, clear `staged_edit.base_key_id` and `copied_from_key_id` first. During commissioning, [the reset](#commissioning-replacing-the-legacy-catalog) is usually easier.

### Rename a subsystem, namespace or mode

A name is copied into the stored `label` of every key (e.g. `ugt/conf/pp/v3`), into URLs, and into the links in emails that have already gone out. A rename revision therefore has to rewrite `key.label` for every affected key, and old links will break anyway. During commissioning, it's much simpler to rename in the new catalog chain before the reset.

## Migrations

Alembic lives in [`api/migrations/`](../api/migrations/). It reads its configuration from `api/.env`, where `ENVIRONMENT` and `SECRET_KEY` must be set even though migrations don't use them.

### Two branches

The migrations are split into two branches:
1. **`schema`** defines the tables, constraints and grants.
2. **`data`** seeds the catalog rows and starter content.

The two branches don't run in any fixed order relative to each other. A data revision that writes to a table must therefore declare `depends_on` pointing at the schema revision that creates that table.

### Commands

Migrations run as the database **owner**: `keytree` locally and `keytree_owner` in CI. The API's own user, `keytree_api`, can't create tables.

```bash
make migrate                                        # apply both branches (local)
```

From `api/`:

```bash
uv run alembic heads                                # where the branches end
uv run alembic history                              # full graph

# New data revision. Pick a readable --rev-id, named data_<verb>_<what>.
uv run alembic revision -m "add foo subsystem" --head=data@head --rev-id data_add_foo

# New schema revision. Change api/app/db/models.py first; autogenerate diffs against it.
POSTGRES_USER=keytree POSTGRES_PASSWORD=keytree \
  uv run alembic revision --autogenerate -m "add foo column" --head=schema@head --rev-id schema_add_foo

POSTGRES_USER=keytree POSTGRES_PASSWORD=keytree \
  uv run alembic downgrade schema@-1                # one branch only
```

Some conventions:
- Data revisions upsert catalog rows, so running one again is harmless. Modes and keys are plain inserts, which is fine because a revision only runs once.
- Data revisions have empty downgrades. Schema downgrades should actually undo the change.
- After changing an API route or schema, run `make types` (with the API running) to regenerate the web app's API types.
- To test a revision on a clean database, run `docker compose down -v && make migrate`. This wipes the local volume. `make test` also migrates a fresh database.
- CI runs `alembic upgrade heads` before every deploy (see [Deployment](#deployment-and-database-bootstrap)).

### Grants

Every revision that creates a table must also grant privileges on it. Otherwise the table is invisible to the API, and autogenerate won't add the grants for you.

`keytree_app` is a `NOLOGIN` role that bundles the privileges. Grants go to it, and the API's login, `keytree_api`, inherits them. Grant the narrowest thing that works, down to individual columns:

```sql
GRANT SELECT ON namespace TO keytree_app;                        -- read-only
GRANT UPDATE (archived_by, archived_at) ON mode TO keytree_app;  -- only the mutable columns
GRANT USAGE ON SEQUENCE mode_id_seq TO keytree_app;              -- if the API inserts rows with serial ids
```

Use the grants in the existing schema revisions as your reference.

## Commissioning: replacing the legacy catalog

The data in Keytree today is a **placeholder**, built from the legacy L1CE database plus some demo content. Expect it to be replaced wholesale by the real Phase-2 catalog. Once that's done, delete this section.

### What is legacy or demo

| Revision | Seeds |
|---|---|
| `data_seed_legacy_catalog` | Subsystems, namespaces, edges |
| `data_seed_demo_roles` | Roles, their subsystems, their group addresses |
| `data_seed_default_modes` | The `keytree_app` system user, a `default` mode per namespace |
| `data_seed_v1_keys` | An empty v1 key per default mode |
| `data_seed_shepherd_demo` | `shepherd_demo` modes from `fixtures/shepherd.json` |
| `data_seed_legacy_keys` | Legacy modes and keys from `fixtures/legacy_*.json` |

There are also placeholders outside the database:
- [`web/src/external.ts`](../web/src/external.ts) holds hard-coded option lists for `external` leaves, which should eventually come from the owning systems' APIs.
- [`web/src/schemas/`](../web/src/schemas/) holds the ShepHerd schema used to validate YAML.
- The API tests in [`api/tests/`](../api/tests/) use legacy names, because they run against the seeded database.

### Procedure (while no environment holds real data)

As long as the data is throwaway, it's simpler to rewrite the data chain and reset the databases than to pile "delete everything" migrations on top of placeholder history.

#### 1. Write the real catalog as a new data chain

Branch it from `data_base`, with one revision per concern: the catalog; roles and addresses; the `keytree_app` user with default modes and v1 keys; and any imported keys. The catalog structures and builders in `data_seed_legacy_catalog.py` can be reused as they are.

#### 2. Delete the legacy revisions and their fixtures

Update the tests and the placeholders listed above to the new names too. Then run `make test` and `docker compose down -v && make migrate`.

#### 3. Reset every deployed database (`test`, `dev`, `main`)

Their `alembic_version` points at revisions that no longer exist, so `upgrade heads` would fail.

For each instance, run the statements below as the DBoD `admin`. Roles are shared across the whole cluster and survive the drop, so don't rerun the `CREATE ROLE`/`CREATE USER` lines from the [one-time setup](#one-time-database-setup).

```sql
DROP DATABASE keytree WITH (FORCE);             -- FORCE ends the API's open connections
CREATE DATABASE keytree;
ALTER DATABASE keytree OWNER TO keytree_owner;
\c keytree
GRANT ALL ON SCHEMA public TO keytree_owner;
```

Then rerun the pipeline, which migrates from scratch. Until it has, `/api/health/ready` returns 503.

#### 4. The cut-over rule

Once an environment holds keys that someone relies on, its history is frozen. From then on, changes are **additive data revisions only**: applied revisions are never edited, and the database is never reset. Anything that has to go after that point is removed or archived by a new revision. Treat the cut-over of `main` as one-way.

## Deployment and database bootstrap

### Pipeline

The pipeline is defined in [`.gitlab-ci.yml`](../.gitlab-ci.yml). Pushing to `main`, `dev` or `test` lints, tests, builds, migrates and deploys to the environment of the same name, while merge requests only lint and test. Images go to the project registry and are deployed to the OKD project `keytree`.

If a migration fails, the pipeline stops before deploying, so the running version stays up on the old schema.

### Credentials

Migrations and the running API connect to the database as different users:
- The migration step uses environment-scoped GitLab CI variables (`POSTGRES_*`) holding the `keytree_owner` credentials.
- The API connects as `keytree_api`, using its own `POSTGRES_*` variables in the OKD secret, which is defined in the GitLab CI/CD variables.

All of the API's variables are documented in [`api/.env.example`](../api/.env.example). For a deployed environment, set:

| Variable | Deployed value |
|---|---|
| `ENVIRONMENT` | `main` / `dev` / `test` |
| `SECRET_KEY` | `openssl rand -hex 32`, different per environment |
| `OIDC_CLIENT_ID` / `OIDC_CLIENT_SECRET` | From the Application Portal |
| `OIDC_SESSION_COOKIE_SECURE` | `True` |
| `POSTGRES_HOST` / `POSTGRES_PORT` / `POSTGRES_DB` | The environment's DBoD instance, as shown on the [DBoD dashboard](https://dbod.web.cern.ch) |
| `POSTGRES_USER` / `POSTGRES_PASSWORD` | `keytree_api` and its password |
| `POSTGRES_SSLMODE` | `require` |
| `SMTP_HOST` / `SMTP_PORT` | `cernmx.cern.ch` / `25`. Leave the host empty to disable mail |
| `SMTP_FROM` | `keytree@cern.ch` |
| `APP_BASE_URL` | The environment's public URL, used for links in emails |

### Health

- `GET /api/health/live` answers as long as the process is up. The container health check uses it.
- `GET /api/health/ready` answers only when the database is reachable and migrated, and returns 503 otherwise.

### One-time database setup

Each environment has its own PostgreSQL instance on [DBoD](https://dbod.web.cern.ch). Run the following once per instance, by hand, as the instance's `admin` user:

```sql
CREATE DATABASE keytree;
CREATE USER keytree_owner PASSWORD '...';                   -- database owner for running migrations
GRANT keytree_owner TO admin;                               -- admin needs the role to hand ownership over
ALTER DATABASE keytree OWNER TO keytree_owner;
GRANT ALL ON SCHEMA public TO keytree_owner;                -- the owner can create tables, etc.
CREATE ROLE keytree_app NOLOGIN;                            -- the privilege bundle migrations grant to
CREATE USER keytree_api PASSWORD '...' IN ROLE keytree_app; -- API's user, lowest-privilege
```

Then put the `keytree_owner` credentials in the CI variables and the `keytree_api` credentials in the OKD secret, and run the pipeline.

## Local development

Setup, running the app, tests and `make check` are covered in the [README](../README.md). A few things worth knowing locally:

- `docker compose` runs Postgres, the API, the web dev server and Mailpit. Mailpit (<http://localhost:8025/>) catches every commit email.
- On a fresh volume, [`api/initdb.sql`](../api/initdb.sql) creates `keytree_app` and `keytree_api` (password `keytree_api`). Migrations run as the owner, `keytree` (password `keytree`).
- To write locally, your OIDC client in `api/.env` needs to give you a `keytree_*` role (see [Roles](#roles)).
