# Keytree
**The CMS L1T configuration database editor for the Phase-2 upgrade.**

## Setup

> Requires [uv](https://docs.astral.sh/uv/getting-started/installation/), Node, and Docker.

Install the dependencies, create `api/.env`, start the database and run the migrations:
```bash
make setup
```

Then fill in `OIDC_CLIENT_ID` and `OIDC_CLIENT_SECRET` in `api/.env`.

`OIDC_CLIENT_ID` and `OIDC_CLIENT_SECRET` come from a client registered in the CERN Application Portal. Write access requires one of that client's `keytree_*` roles (e.g. `keytree_ugt_expert`, or `keytree_superuser` for every subsystem). The roles map to subsystems in [api/migrations/versions/data_seed_demo_roles.py](api/migrations/versions/data_seed_demo_roles.py).

## Running

```bash
make up
```

Then: <http://localhost:5173/> for the app, <http://localhost:5173/api/docs> for the Swagger API docs, and <http://localhost:8025/> (Mailpit) for the commit notification emails.

## Development

### Tests

The database tests (marked `db`; skip them with `-m "not db"`) use an ephemeral `postgres` via testcontainers, so Docker must be running.
```bash
make test
```

### Before pushing

Run what CI runs:
```bash
make check
```

### Frontend API types

After changing an API route or schema, regenerate them with the API running:
```bash
make types
```

## Database

On a fresh volume, `api/initdb.sql` creates the `keytree_app` privilege bundle and the API's lowest-privilege login, `keytree_api` (password `keytree_api`). Migrations run as the owner, `keytree` (password `keytree`).

### Migrations

There are two migration branches:
1. `schema` defines the data structure and the grants.
2. `data` seeds catalog rows (subsystems, namespaces, ...) as they're added.

The branches are unordered, so a data revision that seeds a table must declare `depends_on` against the schema revision that creates it.

Apply both branches:
```bash
make migrate
```

Other examples, from `api/`:
```bash
uv run alembic revision -m "add namespace table" --head=schema@head # schema definition
uv run alembic revision -m "seed cms subsystems" --head=data@head   # catalog rows
uv run alembic heads                                                # where the branches end
POSTGRES_USER=keytree POSTGRES_PASSWORD=keytree \
  uv run alembic downgrade schema@-1                                # one branch only
```

### Grants

Every revision that creates a table grants its own privileges. A table whose revision forgets its grants is invisible to the API.

`keytree_app` is a `NOLOGIN` privilege bundle (role). Column-level grants should be assigned to it, to enable read/write access for the API, for example:
```sql
GRANT SELECT ON namespace TO keytree_app;                -- read-only
GRANT UPDATE (display_name) ON mode TO keytree_app;  -- if it's mutable
```

## Deployment

Pushing to `main`, `dev` or `test` builds the images, runs the migrations and deploys to that environment.

`POSTGRES_*` are environment-scoped CI variables, holding the `keytree_owner` credentials that `migrate-api` connects as. The running API connects separately, as `keytree_api`, via its own `POSTGRES_*` variables in the OKD secret.

Run these once per instance manually as the cluster admin:

```sql
CREATE DATABASE keytree;
CREATE USER keytree_owner PASSWORD '...';                   -- database owner for running migrations
GRANT keytree_owner TO admin;                               -- admin needs the role to hand ownership over
ALTER DATABASE keytree OWNER TO keytree_owner;
GRANT ALL ON SCHEMA public TO keytree_owner;                -- the owner can create tables, etc.
CREATE ROLE keytree_app NOLOGIN;                            -- the privilege bundle migrations grant to
CREATE USER keytree_api PASSWORD '...' IN ROLE keytree_app; -- API's user, lowest-privilege
```
