# Keytree
**The CMS L1T configuration database editor for the Phase-2 upgrade.**

## Setup

> Requires [uv](https://docs.astral.sh/uv/getting-started/installation/), Node, and Docker.

Install the dependencies, create `api/.env`, start the database and run the migrations:
```bash
make setup
```

Then fill in `OIDC_CLIENT_ID` and `OIDC_CLIENT_SECRET` in `api/.env`.

`OIDC_CLIENT_ID` and `OIDC_CLIENT_SECRET` come from a client registered in the CERN Application Portal. Write access requires one of that client's `keytree_*` roles (e.g. `keytree_ugt_expert`, or `keytree_superuser` for every subsystem). See [Access control](docs/maintainers.md#access-control) for how roles map to subsystems.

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

## Documentation

- [docs/operators.md](docs/operators.md): using the editor.
- [docs/maintainers.md](docs/maintainers.md): architecture, access control, migrations and deployment.
