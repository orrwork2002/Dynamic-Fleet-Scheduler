"""Async Alembic migration environment targeting direct Neon PostgreSQL endpoints."""

from __future__ import annotations

import asyncio
import logging
import os
from logging.config import fileConfig
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import dotenv_values
from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from alembic import context
from src.database import (
    Base,
    _resolve_neon_database_url,
    build_asyncpg_connect_args,
    normalize_database_url,
)

logger = logging.getLogger("alembic.env")

_REPO_ROOT = Path(__file__).resolve().parent.parent
_PLACEHOLDER_HOST_TOKENS: tuple[str, ...] = (
    "<",
    ">",
    "ep-example",
    "ep-your-dev-branch",
)

config = context.config
if config.config_file_name is not None:
    # Keep loggers created before Alembic loads (application modules, pytest caplog targets)
    # enabled when migrations run in-process; the default `True` silently disables them.
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata

LOCK_TIMEOUT_SQL = "SET lock_timeout = '5s'"
STATEMENT_TIMEOUT_SQL = "SET statement_timeout = '30s'"


def _read_dotenv_values() -> dict[str, str]:
    """Reads non-empty key/value pairs from `.env` without mutating `os.environ`."""
    env_path = _REPO_ROOT / ".env"
    if not env_path.is_file():
        return {}
    return {
        key: value.strip()
        for key, value in dotenv_values(env_path).items()
        if key and isinstance(value, str) and value.strip()
    }


def resolve_migration_url(configured_url: str | None = None) -> str:
    """
    Resolves and validates the migration database URL.
    Prefers an explicit programmatic `configured_url` (for tests), then
    `ALEMBIC_DATABASE_URL`, then `LOCAL_DEV_DATABASE_URL` / `DATABASE_URL` /
    `NEON_DATABASE_URL` (reading `.env` via `dotenv_values()` without mutating
    `os.environ`), falling back to `_resolve_neon_database_url()`. Rejects Neon
    PgBouncer `-pooler` endpoints and unfilled template placeholders so DDL only
    runs against a direct target.
    """
    raw_url = (configured_url or "").strip()
    if not raw_url:
        dotenv_map = _read_dotenv_values()
        raw_url = (
            os.getenv("ALEMBIC_DATABASE_URL", "").strip()
            or dotenv_map.get("ALEMBIC_DATABASE_URL", "")
            or os.getenv("LOCAL_DEV_DATABASE_URL", "").strip()
            or dotenv_map.get("LOCAL_DEV_DATABASE_URL", "")
            or os.getenv("DATABASE_URL", "").strip()
            or dotenv_map.get("DATABASE_URL", "")
            or os.getenv("NEON_DATABASE_URL", "").strip()
            or dotenv_map.get("NEON_DATABASE_URL", "")
            or _resolve_neon_database_url()
        )
    if raw_url.startswith(("postgres://", "postgresql://", "postgresql+asyncpg://")):
        url = normalize_database_url(raw_url)
        hostname = (urlsplit(url).hostname or "").strip().lower()
        if not hostname or any(token in hostname for token in _PLACEHOLDER_HOST_TOKENS):
            raise RuntimeError(
                "Migration database URL contains an invalid or placeholder host. "
                "Set a direct non-production PostgreSQL URL in LOCAL_DEV_DATABASE_URL."
            )
        if "-pooler" in hostname:
            raise RuntimeError(
                "Refusing to run Alembic DDL against a PgBouncer '-pooler' endpoint; "
                "configure a direct Neon endpoint in LOCAL_DEV_DATABASE_URL."
            )
        return url
    return raw_url


def do_run_migrations(connection: Connection) -> None:
    """Configures Alembic migration context and executes pending revisions."""
    is_sqlite = connection.dialect.name == "sqlite"
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        compare_server_default=True,
        render_as_batch=is_sqlite,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_offline() -> None:
    """Runs migrations in offline (`--sql`) mode without opening a DB connection."""
    url = resolve_migration_url(config.get_main_option("sqlalchemy.url"))
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        compare_server_default=True,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """Opens a direct async connection, applies PostgreSQL DDL timeouts, and runs migrations."""
    target_url = resolve_migration_url(config.get_main_option("sqlalchemy.url"))
    clean_url, connect_args = build_asyncpg_connect_args(target_url)

    engine_kwargs: dict[str, object] = {"connect_args": connect_args}
    if ":memory:" not in clean_url:
        engine_kwargs["poolclass"] = NullPool

    connectable = create_async_engine(clean_url, **engine_kwargs)
    try:
        async with connectable.connect() as connection:
            if connection.dialect.name == "postgresql":
                await connection.execute(text(LOCK_TIMEOUT_SQL))
                await connection.execute(text(STATEMENT_TIMEOUT_SQL))
                await connection.commit()
            await connection.run_sync(do_run_migrations)
    finally:
        await connectable.dispose()


def run_migrations_online() -> None:
    """Runs migrations in online mode, reusing a caller-provided connection when present."""
    existing_connection = config.attributes.get("connection")
    if existing_connection is not None:
        do_run_migrations(existing_connection)
        return
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
