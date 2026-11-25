.PHONY: setup migrate up test check types

setup:
	cd api && uv sync
	[ -f api/.env ] || sed "s/^SECRET_KEY=$$/SECRET_KEY=$$(openssl rand -hex 32)/" api/.env.example > api/.env
	cd web && npm install
	$(MAKE) migrate
	@echo "Fill in OIDC_CLIENT_ID and OIDC_CLIENT_SECRET in api/.env, then run: make up"

# Runs as the owner; the API itself connects as keytree_api.
migrate:
	docker compose up -d --wait db
	cd api && POSTGRES_USER=keytree POSTGRES_PASSWORD=keytree uv run alembic upgrade heads

up:
	docker compose up -d

test:
	cd api && uv run pytest tests
	cd web && npm run test:unit -- --run

# Everything CI runs before deploying.
check:
	cd api && uv run ruff check . && uv run ruff format --check .
	cd web && npm run lint && npm run type-check
	$(MAKE) test

# Needs the API running (make up).
types:
	cd web && npm run gen:api-types
