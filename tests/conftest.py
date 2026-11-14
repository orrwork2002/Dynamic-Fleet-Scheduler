"""Shared pytest fixtures and SQLAlchemy/Streamlit test helpers."""

from __future__ import annotations

from pathlib import Path
import sys
from typing import AsyncGenerator

import pytest
import pytest_asyncio
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.database import Base  # noqa: E402


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(type_, compiler, **kw) -> str:
    """Compiles PostgreSQL JSONB columns as standard JSON when testing on SQLite."""
    return "JSON"


class AttrDict(dict):
    """Dictionary supporting both key and attribute access like Streamlit SessionStateProxy."""

    def __getattr__(self, key: str):
        try:
            return self[key]
        except KeyError as exc:
            raise AttributeError(key) from exc

    def __setattr__(self, key: str, val) -> None:
        self[key] = val


@pytest.fixture
def fake_session_state() -> AttrDict:
    """Provides an isolated Streamlit-like session_state object."""
    return AttrDict()


@pytest_asyncio.fixture
async def async_db_engine() -> AsyncGenerator[AsyncEngine, None]:
    """Creates an isolated in-memory async SQLite engine with all ORM tables initialized."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def async_db_session(async_db_engine: AsyncEngine) -> AsyncGenerator[AsyncSession, None]:
    """Provides an isolated SQLAlchemy AsyncSession bound to the in-memory test engine."""
    session_factory = async_sessionmaker(
        bind=async_db_engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    async with session_factory() as session:
        yield session
