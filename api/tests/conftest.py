import os
from contextlib import ExitStack
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import NullPool, create_engine, make_url, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from testcontainers.community.postgres import PostgresContainer

os.environ.setdefault("ENVIRONMENT", "test")
os.environ.setdefault("GIT_SHA", "testsha")
os.environ.setdefault("SECRET_KEY", "test-secret")

API_DIR = Path(__file__).resolve().parent.parent
APP_USER = "app_role_test"
APP_PASSWORD = "app-role-test"
POSTGRES_IMAGE = os.environ.get("POSTGRES_IMAGE", "postgres:17")


@pytest.fixture(scope="session")
def alembic_config():
    return Config(str(API_DIR / "alembic.ini"))


@pytest.fixture(scope="session")
def postgres_url(alembic_config):
    """Migrated via `alembic upgrade heads`, to preserve grants.

    POSTGRES_TEST_URL (CI) must be an empty, throwaway database: roles are created in it.
    Without it, a testcontainer is started.
    """
    with ExitStack() as stack:
        url = (
            os.environ.get("POSTGRES_TEST_URL")
            or stack.enter_context(
                PostgresContainer(
                    POSTGRES_IMAGE,
                    username="keytree",
                    password="keytree",
                    dbname="keytree",
                    driver="psycopg",
                )
            ).get_connection_url()
        )
        with create_engine(url).begin() as conn:
            conn.execute(text("CREATE ROLE keytree_app NOLOGIN"))
        alembic_config.set_main_option("sqlalchemy.url", url)
        command.upgrade(alembic_config, "heads")
        yield url


@pytest.fixture(scope="session")
def engine(postgres_url):
    """Sync, connects as owner: migrations need it."""
    engine = create_engine(postgres_url)
    yield engine
    engine.dispose()


@pytest.fixture(scope="session")
def app_engine(postgres_url, engine):
    """App role only, minimum grants the API needs."""
    with engine.begin() as conn:
        conn.execute(text(f"CREATE USER {APP_USER} PASSWORD '{APP_PASSWORD}' IN ROLE keytree_app"))
    url = make_url(postgres_url).set(username=APP_USER, password=APP_PASSWORD)
    engine = create_engine(url)
    yield engine
    engine.dispose()


@pytest.fixture
def session_factory(app_engine):
    """App role, isolated per test."""
    # NullPool: connections mustn't outlive their event loop
    async_engine = create_async_engine(app_engine.url, poolclass=NullPool)
    return async_sessionmaker(async_engine, expire_on_commit=False)


@pytest.fixture
def client(session_factory):
    """Same app role the API runs as."""
    from fastapi.testclient import TestClient

    from app.db.base import get_session
    from app.main import app

    async def override():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_session] = override
    yield TestClient(app)
    app.dependency_overrides.clear()
