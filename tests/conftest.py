"""Shared pytest fixtures and SQLAlchemy/Streamlit test helpers."""

from __future__ import annotations

import sys
import threading
from collections.abc import AsyncGenerator, Iterator, Mapping, MutableMapping
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
import streamlit as st
from sqlalchemy import event
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.ext.compiler import compiles

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.database import Base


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


class ThreadAwareSessionState(MutableMapping[str, Any]):
    """
    Streamlit-like session state that isolates `_bg_loop` / `asyncio.to_thread` worker threads.

    The owning test thread sees and mutates `_owner_state`; any other thread sees an empty
    per-thread dictionary (matching Streamlit's missing ScriptRunContext on worker threads)
    and records foreign reads/writes so tests catch accidental background-thread coupling.
    """

    def __init__(
        self,
        initial: Mapping[str, Any] | None = None,
        *,
        owner_thread_id: int | None = None,
        fail_on_foreign_write: bool = False,
    ) -> None:
        object.__setattr__(self, "_owner_thread_id", owner_thread_id or threading.get_ident())
        object.__setattr__(self, "_owner_state", AttrDict(initial or {}))
        object.__setattr__(self, "_foreign_states", {})
        object.__setattr__(self, "_fail_on_foreign_write", fail_on_foreign_write)
        object.__setattr__(self, "_lock", threading.Lock())
        object.__setattr__(self, "foreign_reads", [])
        object.__setattr__(self, "foreign_writes", [])

    def _is_owner_thread(self) -> bool:
        return threading.get_ident() == object.__getattribute__(self, "_owner_thread_id")

    def _active_store(self) -> AttrDict:
        if self._is_owner_thread():
            return object.__getattribute__(self, "_owner_state")
        tid = threading.get_ident()
        lock: threading.Lock = object.__getattribute__(self, "_lock")
        foreign_states: dict[int, AttrDict] = object.__getattribute__(self, "_foreign_states")
        with lock:
            store = foreign_states.get(tid)
            if store is None:
                store = AttrDict()
                foreign_states[tid] = store
            return store

    def _record_foreign(self, *, write: bool, key: str) -> None:
        if self._is_owner_thread():
            return
        tid = threading.get_ident()
        lock: threading.Lock = object.__getattribute__(self, "_lock")
        with lock:
            target = (
                object.__getattribute__(self, "foreign_writes")
                if write
                else object.__getattribute__(self, "foreign_reads")
            )
            target.append((tid, key))
        if write and object.__getattribute__(self, "_fail_on_foreign_write"):
            raise RuntimeError(
                f"Background thread {tid} attempted to mutate st.session_state[{key!r}]."
            )

    def __getitem__(self, key: str) -> Any:
        self._record_foreign(write=False, key=key)
        return self._active_store()[key]

    def __setitem__(self, key: str, value: Any) -> None:
        self._record_foreign(write=True, key=key)
        self._active_store()[key] = value

    def __delitem__(self, key: str) -> None:
        self._record_foreign(write=True, key=key)
        del self._active_store()[key]

    def __iter__(self) -> Iterator[str]:
        self._record_foreign(write=False, key="<iter>")
        return iter(self._active_store())

    def __len__(self) -> int:
        self._record_foreign(write=False, key="<len>")
        return len(self._active_store())

    def __contains__(self, key: object) -> bool:
        self._record_foreign(write=False, key=str(key))
        return key in self._active_store()

    def copy(self) -> dict[str, Any]:
        self._record_foreign(write=False, key="<copy>")
        return dict(self._active_store())

    def __getattr__(self, key: str) -> Any:
        self._record_foreign(write=False, key=key)
        store = self._active_store()
        try:
            return store[key]
        except KeyError as exc:
            raise AttributeError(key) from exc

    def __setattr__(self, key: str, value: Any) -> None:
        self._record_foreign(write=True, key=key)
        self._active_store()[key] = value

    def __delattr__(self, key: str) -> None:
        self._record_foreign(write=True, key=key)
        store = self._active_store()
        try:
            del store[key]
        except KeyError as exc:
            raise AttributeError(key) from exc


def install_thread_isolated_session_state(
    monkeypatch: pytest.MonkeyPatch,
    initial: Mapping[str, Any] | None = None,
    *,
    fail_on_foreign_write: bool = False,
) -> ThreadAwareSessionState:
    """Patches `st.session_state` with a `ThreadAwareSessionState` bound to the calling thread."""
    state = ThreadAwareSessionState(
        initial,
        owner_thread_id=threading.get_ident(),
        fail_on_foreign_write=fail_on_foreign_write,
    )
    monkeypatch.setattr(st, "session_state", state)
    return state


@pytest.fixture
def fake_session_state() -> AttrDict:
    """Provides an isolated Streamlit-like session_state object."""
    return AttrDict()


@pytest.fixture
def thread_isolated_session_state(
    monkeypatch: pytest.MonkeyPatch,
) -> ThreadAwareSessionState:
    """Provides and installs a thread-isolated `st.session_state` bound to the test thread."""
    return install_thread_isolated_session_state(monkeypatch)


@pytest.fixture(autouse=True)
def _isolate_streamlit_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Keeps every test hermetic when a developer's `.streamlit/secrets.toml` is populated.

    `src.auth`, `src.email_service`, and `src.gemini_swap_assistant` read `st.secrets` before
    environment variables, so tests that configure roles via `monkeypatch.setenv` would otherwise
    pick up real local manager, passcode, SMTP, or Gemini settings. Tests that need specific
    secrets still patch `st.secrets` themselves.
    """
    monkeypatch.setattr(st, "secrets", {})


@pytest_asyncio.fixture
async def async_db_engine() -> AsyncGenerator[AsyncEngine, None]:
    """Creates an isolated in-memory async SQLite engine with foreign keys enabled."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")

    @event.listens_for(engine.sync_engine, "connect")
    def _enable_sqlite_foreign_keys(dbapi_connection: Any, _connection_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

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
