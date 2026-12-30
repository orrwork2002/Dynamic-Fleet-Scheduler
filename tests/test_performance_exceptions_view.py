"""Tests for Manager-only Incident & Exception Eligibility view (`src/ui/performance_exceptions_view.py`, Row 34a).

Executes against real async SQLite and real `src/performance_service.py` services
(`list_unified_incidents_and_exceptions`, `get_performance_exception_audit_logs`,
`create_performance_exception`, `update_performance_exception`,
`soft_delete_performance_exception`), mocking only the Streamlit UI widget boundary.
"""

from __future__ import annotations

import ast
import asyncio
from collections.abc import Generator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Self

import pandas as pd
import pytest
import streamlit as st
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from streamlit.testing.v1 import AppTest

from src.auth import (
    SESSION_MANAGER_EMAIL_KEY,
    AuthContext,
    AuthorizationError,
    logout_manager,
)
from src.database import (
    Base,
    CallOutRecordORM,
    DriverProfileORM,
    PerformanceArchivedDriverORM,
    PerformanceExceptionORM,
    SamsaraImportBatchORM,
    SamsaraShiftRecordORM,
    TardinessRecordORM,
)
from src.performance_models import (
    CanonicalDriverIdentity,
    DateWindow,
    ExceptionExclusionFlags,
    PerformanceExceptionCategory,
)
from src.performance_service import (
    PerformanceConflictError,
    create_performance_exception,
    get_performance_exception,
    get_performance_exception_audit_logs,
    soft_delete_performance_exception,
    update_performance_exception,
)
from src.ui import performance_exceptions_view as exc_mod

_TODAY = date(2026, 12, 22)
_MGR = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
_UNAUTH = AuthContext.unauthenticated()
_DRV_NO_PIN = AuthContext.driver(passcode_version=1)
_DRV_PIN = AuthContext.driver(
    passcode_version=1,
    driver_name="Alex",
    driver_pin_verified=True,
    driver_pin_version=1,
)

_WRITE_SQL_PREFIXES = (
    "INSERT",
    "UPDATE",
    "DELETE",
    "REPLACE",
    "CREATE",
    "DROP",
    "ALTER",
)


class _AttrDict(dict[str, Any]):
    def __getattr__(self, key: str) -> Any:
        try:
            return self[key]
        except KeyError as exc:
            raise AttributeError(key) from exc

    def __setattr__(self, key: str, value: Any) -> None:
        self[key] = value


class _DummyCtx:
    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> bool:
        return False


def _enable_sqlite_fks(engine: AsyncEngine) -> None:
    @event.listens_for(engine.sync_engine, "connect")
    def _on_connect(dbapi_connection: Any, _conn_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


@pytest.fixture
def sqlite_env(
    tmp_path: Path,
) -> Generator[tuple[AsyncEngine, async_sessionmaker[AsyncSession]], None, None]:
    db_file = tmp_path / "perf_exceptions_34a_test.db"
    url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    engine = create_async_engine(url)
    _enable_sqlite_fks(engine)

    async def _init() -> None:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    asyncio.run(_init())
    factory = async_sessionmaker(
        bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )
    try:
        yield engine, factory
    finally:
        asyncio.run(engine.dispose())


@pytest.fixture(autouse=True)
def _isolated_session(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> _AttrDict:
    state = _AttrDict(db_read_error=False)
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "fleet.manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "987654")
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")
    if "apptest" not in request.node.name:
        monkeypatch.setattr(st, "session_state", state)
        monkeypatch.setattr(exc_mod, "run_async", lambda coro: asyncio.run(coro))
    return state


def _track_sql(engine: AsyncEngine) -> tuple[list[str], Any]:
    executed: list[str] = []

    def _listener(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _params: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        executed.append(statement.strip())

    event.listen(engine.sync_engine, "before_cursor_execute", _listener)
    return executed, _listener


def _untrack_sql(engine: AsyncEngine, listener: Any) -> None:
    event.remove(engine.sync_engine, "before_cursor_execute", listener)


def _assert_zero_writes(statements: list[str]) -> None:
    writes = [
        sql
        for sql in statements
        if sql.lstrip().upper().startswith(_WRITE_SQL_PREFIXES)
    ]
    assert writes == [], f"Expected zero write SQL statements, got: {writes}"


def _install_fake_widgets(
    monkeypatch: pytest.MonkeyPatch,
    *,
    inputs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    values = dict(inputs or {})
    recorded: dict[str, Any] = {
        "errors": [],
        "warnings": [],
        "infos": [],
        "captions": [],
        "subheaders": [],
        "dataframes": [],
        "selectboxes": {},
        "widget_keys": [],
    }

    monkeypatch.setattr(
        st, "subheader", lambda msg, **_kw: recorded["subheaders"].append(str(msg))
    )
    monkeypatch.setattr(
        st, "caption", lambda msg, **_kw: recorded["captions"].append(str(msg))
    )
    monkeypatch.setattr(st, "markdown", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "divider", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "expander", lambda *_a, **_kw: _DummyCtx())
    monkeypatch.setattr(st, "container", lambda *_a, **_kw: _DummyCtx())
    monkeypatch.setattr(
        st,
        "columns",
        lambda spec, **_kw: [
            _DummyCtx() for _ in (range(spec) if isinstance(spec, int) else spec)
        ],
    )
    monkeypatch.setattr(
        st, "error", lambda msg, **_kw: recorded["errors"].append(str(msg))
    )
    monkeypatch.setattr(
        st, "warning", lambda msg, **_kw: recorded["warnings"].append(str(msg))
    )
    monkeypatch.setattr(
        st, "info", lambda msg, **_kw: recorded["infos"].append(str(msg))
    )
    monkeypatch.setattr(
        st, "dataframe", lambda df, **_kw: recorded["dataframes"].append(df.copy())
    )

    def _selectbox(
        label: str,
        options: list[Any],
        index: int = 0,
        key: str | None = None,
        format_func: Any = None,
        **_kw: Any,
    ) -> Any:
        if key:
            recorded["widget_keys"].append(key)
        if key and key in values:
            val = values[key]
        elif key and key in st.session_state and st.session_state[key] in options:
            val = st.session_state[key]
        else:
            val = options[index]
        if key:
            st.session_state[key] = val
            recorded["selectboxes"][key] = {
                "label": label,
                "options": list(options),
                "selected": val,
                "formatted": (
                    [str(format_func(opt)) for opt in options]
                    if callable(format_func)
                    else [str(opt) for opt in options]
                ),
            }
        return val

    def _checkbox(
        label: str,
        value: bool = False,
        key: str | None = None,
        **_kw: Any,
    ) -> bool:
        del label
        if key:
            recorded["widget_keys"].append(key)
        val = bool(
            values[key]
            if key and key in values
            else st.session_state.get(key, value)
            if key
            else value
        )
        if key:
            st.session_state[key] = val
        return val

    def _date_input(
        label: str,
        value: date,
        key: str | None = None,
        **_kw: Any,
    ) -> date:
        del label
        if key:
            recorded["widget_keys"].append(key)
        val = (
            values[key]
            if key and key in values
            else st.session_state.get(key, value)
            if key
            else value
        )
        if key:
            st.session_state[key] = val
        return val

    def _text_input(
        label: str,
        value: str = "",
        key: str | None = None,
        **_kw: Any,
    ) -> str:
        del label
        if key:
            recorded["widget_keys"].append(key)
        val = str(
            values[key]
            if key and key in values
            else st.session_state.get(key, value)
            if key
            else value
        )
        if key:
            st.session_state[key] = val
        return val

    def _number_input(
        label: str,
        value: int = 0,
        key: str | None = None,
        **_kw: Any,
    ) -> int:
        del label
        if key:
            recorded["widget_keys"].append(key)
        val = int(
            values[key]
            if key and key in values
            else st.session_state.get(key, value)
            if key
            else value
        )
        if key:
            st.session_state[key] = val
        return val

    def _button(
        label: str,
        key: str | None = None,
        **_kw: Any,
    ) -> bool:
        del label
        if key:
            recorded["widget_keys"].append(key)
        return bool(values.get(key, False)) if key else False

    monkeypatch.setattr(st, "selectbox", _selectbox)
    monkeypatch.setattr(st, "checkbox", _checkbox)
    monkeypatch.setattr(st, "date_input", _date_input)
    monkeypatch.setattr(st, "text_input", _text_input)
    monkeypatch.setattr(st, "number_input", _number_input)
    monkeypatch.setattr(st, "button", _button)
    monkeypatch.setattr(st, "success", lambda *_a, **_kw: None)
    return recorded


async def _seed_incidents_fixture(
    factory: async_sessionmaker[AsyncSession],
) -> dict[str, Any]:
    """Seeds real drivers, call-outs, tardies, and versioned performance exceptions."""
    async with factory() as session:
        alex = DriverProfileORM(
            name="Alex",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=5,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            hard_min_wkly=2,
        )
        archived = PerformanceArchivedDriverORM(
            display_label="Jordan Former",
            normalized_label="jordan former",
            samsara_driver_id="sam-arch-99",
            created_by="fleet.manager@example.com",
        )
        session.add_all([alex, archived])
        await session.flush()
        archived_id = int(archived.id)

        recent_callout = CallOutRecordORM(
            week_of="2026-12-14",
            day_idx=3,
            day_label="Thu 12/17",
            calendar_date="2026-12-17",
            vehicle="V1",
            shift="Morning",
            driver="Alex",
            vacated_to_open=True,
            is_excused=False,
            incident_category="unexcused_callout",
            notice_minutes=45,
            notes="Called out 45m before morning departure",
        )
        old_callout = CallOutRecordORM(
            week_of="2026-09-14",
            day_idx=2,
            day_label="Wed 09/16",
            calendar_date="2026-09-16",
            vehicle="V1",
            shift="Morning",
            driver="Alex",
            vacated_to_open=False,
            is_excused=True,
            incident_category="excused_sick",
            notice_minutes=180,
            notes="Historic sick call-out outside 60-day rolling window",
        )
        recent_tardy = TardinessRecordORM(
            week_of="2026-12-14",
            day_idx=4,
            day_label="Fri 12/18",
            calendar_date="2026-12-18",
            vehicle="V2",
            shift="Afternoon",
            driver="Alex",
            is_excused=True,
            incident_category="excused_tardy",
            minutes_late=12,
            notes="Bridge closure caused 12m delay",
        )
        session.add_all([recent_callout, old_callout, recent_tardy])
        await session.flush()
        recent_callout_id = int(recent_callout.id)
        old_callout_id = int(old_callout.id)
        recent_tardy_id = int(recent_tardy.id)
        await session.commit()

    # Operational exception (active) -> created then updated for multi-entry audit trail
    created_exc = await create_performance_exception(
        driver_identity=CanonicalDriverIdentity.for_scheduler("Alex"),
        shift_date=date(2026, 12, 19),
        category=PerformanceExceptionCategory.VEHICLE_FAILURE,
        is_excused=True,
        exclusion_flags=ExceptionExclusionFlags(
            exclude_from_attendance=True,
            exclude_from_punctuality=False,
            exclude_from_drive_time=True,
            exclude_from_target_rate=False,
            exclude_from_incomplete_rate=True,
        ),
        scheduled_vehicle_id="V1",
        scheduled_shift_key="Morning",
        linked_logical_shift_key="2026-12-19|scheduler:alex|am",
        duration_minutes=90,
        notes="Alternator failure mid-route",
        auth_context=_MGR,
        session_factory=factory,
    )
    assert created_exc.exception_id is not None
    updated_exc = await update_performance_exception(
        created_exc.exception_id,
        expected_version=created_exc.version,
        notes="Alternator failure confirmed by fleet maintenance",
        duration_minutes=105,
        auth_context=_MGR,
        session_factory=factory,
    )

    # Archived driver exception with OTHER + custom_reason
    archived_ident = CanonicalDriverIdentity.for_archived(archived_id, "Jordan Former")
    archived_exc = await create_performance_exception(
        driver_identity=archived_ident,
        shift_date=date(2026, 12, 15),
        category=PerformanceExceptionCategory.OTHER,
        is_excused=True,
        exclusion_flags=ExceptionExclusionFlags(
            exclude_from_attendance=False,
            exclude_from_punctuality=True,
            exclude_from_drive_time=True,
            exclude_from_target_rate=True,
            exclude_from_incomplete_rate=False,
        ),
        custom_reason="Emergency road closure detour",
        notes="Archived driver historical operational exception",
        auth_context=_MGR,
        session_factory=factory,
    )

    # Older operational exception (95 days before _TODAY) outside default 60-day rolling filter
    old_exc = await create_performance_exception(
        driver_identity=CanonicalDriverIdentity.for_scheduler("Alex"),
        shift_date=_TODAY - timedelta(days=95),
        category=PerformanceExceptionCategory.WEATHER_INTERRUPTION,
        is_excused=True,
        notes="Severe storm pause outside 60-day rolling window",
        auth_context=_MGR,
        session_factory=factory,
    )

    # Soft-deleted exception (to verify Include inactive toggle + soft_delete audit)
    deleted_exc = await create_performance_exception(
        driver_identity=CanonicalDriverIdentity.for_scheduler("Alex"),
        shift_date=date(2026, 12, 16),
        category=PerformanceExceptionCategory.TRAINING,
        is_excused=True,
        notes="Duplicate entry to be soft-deleted",
        auth_context=_MGR,
        session_factory=factory,
    )
    assert deleted_exc.exception_id is not None
    soft_deleted_exc = await soft_delete_performance_exception(
        deleted_exc.exception_id,
        expected_version=deleted_exc.version,
        notes="Entered in error",
        auth_context=_MGR,
        session_factory=factory,
    )

    return {
        "archived_key": archived_ident.canonical_key,
        "updated_exc_id": int(updated_exc.exception_id or 0),
        "archived_exc_id": int(archived_exc.exception_id or 0),
        "old_exc_id": int(old_exc.exception_id or 0),
        "soft_deleted_exc_id": int(soft_deleted_exc.exception_id or 0),
        "recent_callout_id": recent_callout_id,
        "old_callout_id": old_callout_id,
        "recent_tardy_id": recent_tardy_id,
        "old_date": _TODAY - timedelta(days=95),
    }


@pytest.mark.parametrize(
    "bad_ctx,ambient_mgr",
    [
        (None, True),
        (_UNAUTH, False),
        (_DRV_NO_PIN, False),
        (_DRV_PIN, False),
    ],
)
def test_34a_rbac_fail_closed_before_any_sql(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    monkeypatch: pytest.MonkeyPatch,
    bad_ctx: AuthContext | None,
    ambient_mgr: bool,
) -> None:
    """Unauthenticated, driver, and None+ambient-manager callers are rejected with 0 SQL."""
    engine, factory = sqlite_env
    if ambient_mgr:
        st.session_state[SESSION_MANAGER_EMAIL_KEY] = "fleet.manager@example.com"

    recorded = _install_fake_widgets(monkeypatch)
    executed, listener = _track_sql(engine)
    try:
        with pytest.raises(AuthorizationError):
            exc_mod.load_unified_incidents(
                window=DateWindow(date(2026, 11, 1), _TODAY),
                auth_context=bad_ctx,
                session_factory=factory,
            )

        with pytest.raises(AuthorizationError):
            exc_mod.load_exception_audit_trail(
                1,
                auth_context=bad_ctx,
                session_factory=factory,
            )

        result = exc_mod.render_performance_exceptions_view(
            auth_context=bad_ctx,
            session_factory=factory,
            as_of_date=_TODAY,
        )
        assert result is None
        assert recorded["errors"]
        assert executed == [], (
            f"Expected 0 SQL queries for unauthorized caller, got {executed}"
        )
    finally:
        _untrack_sql(engine, listener)


def test_34a_date_window_resolution_and_inverted_custom_range_before_sql(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Date modes resolve cleanly (including All History -> None); inverted custom range stops before SQL."""
    engine, factory = sqlite_env

    w60 = exc_mod.resolve_exceptions_date_window("60 days (Rolling)", today=_TODAY)
    assert w60 == DateWindow(start_date=_TODAY - timedelta(days=59), end_date=_TODAY)
    assert (
        exc_mod.resolve_exceptions_date_window(
            "All History (Outside Rolling)", today=_TODAY
        )
        is None
    )
    w_custom = exc_mod.resolve_exceptions_date_window(
        "Custom Range",
        today=_TODAY,
        custom_start=date(2026, 9, 1),
        custom_end=date(2026, 9, 30),
    )
    assert w_custom == DateWindow(
        start_date=date(2026, 9, 1), end_date=date(2026, 9, 30)
    )

    with pytest.raises(ValueError):
        exc_mod.resolve_exceptions_date_window(
            "Custom Range",
            today=_TODAY,
            custom_start=date(2026, 12, 20),
            custom_end=date(2026, 12, 10),
        )

    recorded = _install_fake_widgets(
        monkeypatch,
        inputs={
            "perf_exc_date_mode": "Custom Range",
            "perf_exc_custom_start": date(2026, 12, 20),
            "perf_exc_custom_end": date(2026, 12, 10),
        },
    )
    executed, listener = _track_sql(engine)
    try:
        res = exc_mod.render_performance_exceptions_view(
            auth_context=_MGR,
            session_factory=factory,
            as_of_date=_TODAY,
        )
        assert res is None
        assert recorded["errors"]
        assert executed == [], "Inverted custom range must fail before executing SQL"
    finally:
        _untrack_sql(engine, listener)


def test_34a_unified_single_source_list_flags_provenance_and_audit_trail(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Call-out, tardiness, and operational exceptions appear ONCE with 5 flags, provenance, and audit trail."""
    engine, factory = sqlite_env
    seeded = asyncio.run(_seed_incidents_fixture(factory))

    recorded = _install_fake_widgets(
        monkeypatch,
        inputs={
            "perf_exc_date_mode": "60 days (Rolling)",
            "perf_exc_selected_audit_id": seeded["updated_exc_id"],
        },
    )
    executed, listener = _track_sql(engine)
    try:
        res = exc_mod.render_performance_exceptions_view(
            auth_context=_MGR,
            session_factory=factory,
            as_of_date=_TODAY,
        )
        _assert_zero_writes(executed)
    finally:
        _untrack_sql(engine, listener)

    assert res is not None
    # Default 60-day rolling active view: 1 recent callout, 1 recent tardy, 2 active recent exceptions
    # (excludes 95-day-old callout, 95-day-old exception, and soft-deleted exception)
    assert len(res.visible_incidents) == 4
    unique_keys = {(i.source_kind, i.record_id) for i in res.visible_incidents}
    assert len(unique_keys) == 4

    assert len(recorded["dataframes"]) >= 2
    incidents_df: pd.DataFrame = recorded["dataframes"][0]
    assert len(incidents_df) == 4

    # Verify provenance badges & single-source representation
    assert set(incidents_df["Source"]) == {
        "Call-Out Ledger",
        "Tardiness Ledger",
        "Performance Exception",
    }

    # Verify Call-Out row metadata
    co_row = incidents_df[incidents_df["Source"] == "Call-Out Ledger"].iloc[0]
    assert co_row["Driver"] == "Alex"
    assert co_row["Status"] == "Unexcused"
    assert "45m notice" in str(co_row["Timing"])
    assert "V1" in str(co_row["Linked Shift"])
    assert co_row["Excl: Attendance"] == "—"

    # Verify Tardiness row metadata
    td_row = incidents_df[incidents_df["Source"] == "Tardiness Ledger"].iloc[0]
    assert td_row["Driver"] == "Alex"
    assert td_row["Status"] == "Excused"
    assert "12m late" in str(td_row["Timing"])
    assert "V2" in str(td_row["Linked Shift"])

    # Verify updated Performance Exception row: 5 independent flags + linked shift + duration
    exc_rows = incidents_df[incidents_df["Source"] == "Performance Exception"]
    alex_exc_row = exc_rows[exc_rows["Driver"] == "Alex"].iloc[0]
    assert alex_exc_row["Excl: Attendance"] == "Yes"
    assert alex_exc_row["Excl: Punctuality"] == "No"
    assert alex_exc_row["Excl: Drive Time"] == "Yes"
    assert alex_exc_row["Excl: Target Rate"] == "No"
    assert alex_exc_row["Excl: Incomplete Rate"] == "Yes"
    assert "2026-12-19|scheduler:alex|am" in str(alex_exc_row["Linked Shift"])
    assert "105m duration" in str(alex_exc_row["Timing"])
    assert alex_exc_row["Record State"] == "Active"

    # Verify Archived driver badge + OTHER custom_reason
    arch_exc_row = exc_rows[exc_rows["Driver"].str.contains("Jordan Former")].iloc[0]
    assert "Archived" in str(arch_exc_row["Driver"])
    assert "Emergency road closure detour" in str(arch_exc_row["Category"])

    # Verify multi-entry immutable audit trail inspector
    assert res.selected_audit_exception_id == seeded["updated_exc_id"]
    assert [a.action for a in res.audit_logs] == ["create", "update"]
    audit_df: pd.DataFrame = recorded["dataframes"][1]
    assert list(audit_df["Action"]) == ["create", "update"]
    assert all(actor == "fleet.manager@example.com" for actor in audit_df["Actor"])


def test_34a_visibility_outside_rolling_filter_all_history_and_custom_range(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Incidents 90+ days old are hidden in default 60-day view, but surfaced in All History & Custom Range."""
    engine, factory = sqlite_env
    seeded = asyncio.run(_seed_incidents_fixture(factory))
    old_date: date = seeded["old_date"]

    # 1. Default 60-day rolling filter excludes 95-day-old incidents
    _install_fake_widgets(
        monkeypatch, inputs={"perf_exc_date_mode": "60 days (Rolling)"}
    )
    res_60 = exc_mod.render_performance_exceptions_view(
        auth_context=_MGR,
        session_factory=factory,
        as_of_date=_TODAY,
    )
    assert res_60 is not None
    assert all(
        i.shift_date >= _TODAY - timedelta(days=59) for i in res_60.visible_incidents
    )

    # 2. All History (Outside Rolling) surfaces BOTH 95-day-old callout and 95-day-old exception
    _install_fake_widgets(
        monkeypatch, inputs={"perf_exc_date_mode": "All History (Outside Rolling)"}
    )
    executed, listener = _track_sql(engine)
    try:
        res_all = exc_mod.render_performance_exceptions_view(
            auth_context=_MGR,
            session_factory=factory,
            as_of_date=_TODAY,
        )
        _assert_zero_writes(executed)
    finally:
        _untrack_sql(engine, listener)

    assert res_all is not None
    assert res_all.window is None
    assert len(res_all.visible_incidents) == 6
    old_items = [
        i
        for i in res_all.visible_incidents
        if i.shift_date < _TODAY - timedelta(days=60)
    ]
    assert len(old_items) == 2
    assert {i.source_kind for i in old_items} == {"callout", "performance_exception"}

    # 3. Custom Range covering old_date surfaces old incidents cleanly
    _install_fake_widgets(
        monkeypatch,
        inputs={
            "perf_exc_date_mode": "Custom Range",
            "perf_exc_custom_start": old_date - timedelta(days=5),
            "perf_exc_custom_end": old_date + timedelta(days=5),
        },
    )
    res_custom = exc_mod.render_performance_exceptions_view(
        auth_context=_MGR,
        session_factory=factory,
        as_of_date=_TODAY,
    )
    assert res_custom is not None
    assert len(res_custom.visible_incidents) == 2
    assert {i.source_kind for i in res_custom.visible_incidents} == {
        "callout",
        "performance_exception",
    }


def test_34a_include_inactive_toggle_and_filters(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Include inactive toggle reveals soft-deleted exceptions; driver/source/category filters narrow accurately."""
    engine, factory = sqlite_env
    seeded = asyncio.run(_seed_incidents_fixture(factory))

    # Include inactive=True exposes soft-deleted exception and its soft_delete audit log
    _install_fake_widgets(
        monkeypatch,
        inputs={
            "perf_exc_date_mode": "60 days (Rolling)",
            "perf_exc_include_inactive": True,
            "perf_exc_selected_audit_id": seeded["soft_deleted_exc_id"],
        },
    )
    executed, listener = _track_sql(engine)
    try:
        res_inact = exc_mod.render_performance_exceptions_view(
            auth_context=_MGR,
            session_factory=factory,
            as_of_date=_TODAY,
        )
        _assert_zero_writes(executed)
    finally:
        _untrack_sql(engine, listener)

    assert res_inact is not None
    assert len(res_inact.visible_incidents) == 5
    soft_del_items = [i for i in res_inact.visible_incidents if not i.is_active]
    assert len(soft_del_items) == 1
    assert soft_del_items[0].record_id == seeded["soft_deleted_exc_id"]
    assert [a.action for a in res_inact.audit_logs] == ["create", "soft_delete"]

    # Driver filter for archived driver
    _install_fake_widgets(
        monkeypatch,
        inputs={
            "perf_exc_date_mode": "60 days (Rolling)",
            "perf_exc_driver_filter": seeded["archived_key"],
        },
    )
    res_arch = exc_mod.render_performance_exceptions_view(
        auth_context=_MGR,
        session_factory=factory,
        as_of_date=_TODAY,
    )
    assert res_arch is not None
    assert len(res_arch.visible_incidents) == 1
    assert (
        res_arch.visible_incidents[0].driver_identity.canonical_key
        == seeded["archived_key"]
    )

    # Source filter = Tardiness Ledger (reset driver filter back to All Drivers)
    _install_fake_widgets(
        monkeypatch,
        inputs={
            "perf_exc_date_mode": "60 days (Rolling)",
            "perf_exc_driver_filter": exc_mod.ALL_DRIVERS_OPTION,
            "perf_exc_source_filter": "Tardiness Ledger",
            "perf_exc_category_filter": exc_mod.ALL_CATEGORIES_OPTION,
        },
    )
    res_td = exc_mod.render_performance_exceptions_view(
        auth_context=_MGR,
        session_factory=factory,
        as_of_date=_TODAY,
    )
    assert res_td is not None
    assert len(res_td.visible_incidents) == 1
    assert res_td.visible_incidents[0].source_kind == "tardiness"

    # Category filter = vehicle_failure (reset source filter back to All)
    _install_fake_widgets(
        monkeypatch,
        inputs={
            "perf_exc_date_mode": "60 days (Rolling)",
            "perf_exc_driver_filter": exc_mod.ALL_DRIVERS_OPTION,
            "perf_exc_source_filter": "All",
            "perf_exc_category_filter": PerformanceExceptionCategory.VEHICLE_FAILURE.value,
        },
    )
    res_cat = exc_mod.render_performance_exceptions_view(
        auth_context=_MGR,
        session_factory=factory,
        as_of_date=_TODAY,
    )
    assert res_cat is not None
    assert len(res_cat.visible_incidents) == 1
    assert res_cat.visible_incidents[0].record_id == seeded["updated_exc_id"]


def test_34a_degraded_db_and_error_dsn_sanitization(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Degraded DB flag executes 0 SQL; real DB errors never leak DSN/credentials."""
    engine, factory = sqlite_env
    st.session_state["db_read_error"] = True
    recorded = _install_fake_widgets(monkeypatch)
    executed, listener = _track_sql(engine)
    try:
        res = exc_mod.render_performance_exceptions_view(
            auth_context=_MGR,
            session_factory=factory,
            as_of_date=_TODAY,
        )
        assert res is None
        assert recorded["warnings"]
        assert executed == []
    finally:
        _untrack_sql(engine, listener)

    # Real DB exception with secret DSN must be sanitized
    st.session_state["db_read_error"] = False
    secret_dsn = "postgresql+asyncpg://secret_user:top_secret_pw@ep-db.neon.tech/prod"

    class _BrokenFactory:
        def __call__(self) -> Any:
            raise RuntimeError(f"Connection failed for {secret_dsn}")

    recorded_err = _install_fake_widgets(monkeypatch)
    res_err = exc_mod.render_performance_exceptions_view(
        auth_context=_MGR,
        session_factory=_BrokenFactory(),  # type: ignore[arg-type]
        as_of_date=_TODAY,
    )
    assert res_err is None
    assert recorded_err["warnings"]
    combined_ui = " ".join(
        recorded_err["warnings"] + recorded_err["errors"] + recorded_err["infos"]
    )
    assert "secret_user" not in combined_ui
    assert "top_secret_pw" not in combined_ui
    assert "ep-db.neon.tech" not in combined_ui


def test_34a_session_keys_namespace_logout_purge_and_ast_boundary(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only `perf_exc_*` keys are owned, logout purges them all, and UI module has zero store/ORM imports."""
    _engine, factory = sqlite_env
    asyncio.run(_seed_incidents_fixture(factory))

    recorded = _install_fake_widgets(monkeypatch)
    res = exc_mod.render_performance_exceptions_view(
        auth_context=_MGR,
        session_factory=factory,
        as_of_date=_TODAY,
    )
    assert res is not None
    assert recorded["widget_keys"]
    for key in recorded["widget_keys"]:
        assert key.startswith("perf_exc_"), (
            f"Unexpected non-namespaced widget key: {key}"
        )

    exc_keys_before = [k for k in st.session_state if str(k).startswith("perf_exc_")]
    assert exc_keys_before
    logout_manager(session_state=st.session_state)
    exc_keys_after = [k for k in st.session_state if str(k).startswith("perf_exc_")]
    assert exc_keys_after == []

    # AST boundary check: ZERO sqlalchemy, src.database, src.performance_store, src.samsara_import_store
    view_path = Path(exc_mod.__file__)
    tree = ast.parse(view_path.read_text(encoding="utf-8"))
    forbidden_prefixes = (
        "sqlalchemy",
        "src.database",
        "src.performance_store",
        "src.samsara_import_store",
    )
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith(forbidden_prefixes), (
                    f"Forbidden import in UI view: {alias.name}"
                )
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith(forbidden_prefixes), (
                f"Forbidden from-import in UI view: {node.module}"
            )


# ==============================================================================
# ROW 34b TESTS — CREATE, EDIT, SOFT DELETE, RECLASSIFY, RACES & REAL APPTEST
# ==============================================================================


async def _seed_two_same_day_shifts(
    factory: async_sessionmaker[AsyncSession],
    *,
    shift_date: date,
) -> dict[str, Any]:
    """Seeds two distinct same-day SamsaraShiftRecordORM rows (S1 AM, S2 PM) for Alex."""
    async with factory() as session:
        batch = SamsaraImportBatchORM(
            status="committed",
            window_start_date=shift_date,
            window_end_date=shift_date,
            source_basenames_json=["shifts.csv"],
            file_sha256_hashes_json={"shifts.csv": "sha-34b"},
            content_set_digest="digest_34b_same_day",
            preview_digest="preview_34b_same_day",
            inserted_shift_count=2,
            actor="fleet.manager@example.com",
            committed_at=datetime(2026, 12, 21, 18, 0, tzinfo=UTC),
        )
        session.add(batch)
        await session.flush()

        s1 = SamsaraShiftRecordORM(
            canonical_driver_key="scheduler:alex",
            shift_date=shift_date,
            natural_shift_key=f"{shift_date.isoformat()}|scheduler:alex|s1-am",
            driving_seconds=18_000,
            break_seconds=1_800,
            on_duty_seconds=21_600,
            speeding_seconds=0,
            speed_tracked_seconds=18_000,
            on_duty_start_at=datetime(2026, 12, 20, 14, 0, tzinfo=UTC),
            first_drive_departure_at=datetime(2026, 12, 20, 14, 15, tzinfo=UTC),
            duty_record_incomplete=False,
            source_import_batch_id=batch.id,
            last_updated_batch_id=batch.id,
        )
        s2 = SamsaraShiftRecordORM(
            canonical_driver_key="scheduler:alex",
            shift_date=shift_date,
            natural_shift_key=f"{shift_date.isoformat()}|scheduler:alex|s2-pm",
            driving_seconds=19_800,
            break_seconds=1_800,
            on_duty_seconds=23_400,
            speeding_seconds=0,
            speed_tracked_seconds=19_800,
            on_duty_start_at=datetime(2026, 12, 20, 22, 30, tzinfo=UTC),
            first_drive_departure_at=datetime(2026, 12, 20, 22, 45, tzinfo=UTC),
            duty_record_incomplete=False,
            source_import_batch_id=batch.id,
            last_updated_batch_id=batch.id,
        )
        session.add_all([s1, s2])
        await session.flush()
        s1_id, s2_id = int(s1.id), int(s2.id)
        await session.commit()
    return {
        "s1_id": s1_id,
        "s1_key": f"{shift_date.isoformat()}|scheduler:alex|s1-am",
        "s2_id": s2_id,
        "s2_key": f"{shift_date.isoformat()}|scheduler:alex|s2-pm",
    }


async def _table_counts(factory: async_sessionmaker[AsyncSession]) -> dict[str, int]:
    async with factory() as session:
        co_n = int(
            (
                await session.execute(
                    select(func.count()).select_from(CallOutRecordORM)
                )
            ).scalar_one()
        )
        td_n = int(
            (
                await session.execute(
                    select(func.count()).select_from(TardinessRecordORM)
                )
            ).scalar_one()
        )
        ex_n = int(
            (
                await session.execute(
                    select(func.count()).select_from(PerformanceExceptionORM)
                )
            ).scalar_one()
        )
    return {"callout": co_n, "tardiness": td_n, "exception": ex_n}


@pytest.mark.parametrize(
    "bad_ctx,ambient_mgr",
    [
        (None, True),
        (_UNAUTH, False),
        (_DRV_NO_PIN, False),
        (_DRV_PIN, False),
    ],
)
def test_34b_mutation_rbac_fail_closed_before_any_sql(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    bad_ctx: AuthContext | None,
    ambient_mgr: bool,
) -> None:
    """Every 34b mutation helper and shift loader rejects unauthorized callers with 0 SQL."""
    engine, factory = sqlite_env
    if ambient_mgr:
        st.session_state[SESSION_MANAGER_EMAIL_KEY] = "fleet.manager@example.com"

    executed, listener = _track_sql(engine)
    try:
        with pytest.raises(AuthorizationError):
            exc_mod.load_driver_shifts_for_date(
                "scheduler:alex",
                _TODAY,
                auth_context=bad_ctx,
                session_factory=factory,
            )
        with pytest.raises(AuthorizationError):
            exc_mod.submit_create_performance_exception(
                driver_identity="scheduler:alex",
                shift_date=_TODAY,
                category=PerformanceExceptionCategory.VEHICLE_FAILURE,
                is_excused=True,
                exclusion_flags=ExceptionExclusionFlags(),
                auth_context=bad_ctx,
                session_factory=factory,
            )
        with pytest.raises(AuthorizationError):
            exc_mod.submit_update_performance_exception(
                1,
                expected_version=1,
                notes="nope",
                auth_context=bad_ctx,
                session_factory=factory,
            )
        with pytest.raises(AuthorizationError):
            exc_mod.submit_soft_delete_performance_exception(
                1,
                expected_version=1,
                notes="nope",
                auth_context=bad_ctx,
                session_factory=factory,
            )
        with pytest.raises(AuthorizationError):
            exc_mod.submit_reclassify_attendance_incident(
                incident_kind="callout",
                record_id=1,
                is_excused=True,
                expected_is_excused=False,
                auth_context=bad_ctx,
                session_factory=factory,
            )
        assert executed == [], (
            f"Expected 0 SQL for unauthorized 34b calls, got {executed}"
        )
    finally:
        _untrack_sql(engine, listener)


def test_34b_degraded_db_refuses_all_writes_before_sql(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """When db_degraded=True (or db_read_error=True), all 4 mutation helpers refuse writes with 0 SQL."""
    engine, factory = sqlite_env
    st.session_state["db_read_error"] = True
    executed, listener = _track_sql(engine)
    try:
        with pytest.raises(RuntimeError):
            exc_mod.submit_create_performance_exception(
                driver_identity="scheduler:alex",
                shift_date=_TODAY,
                category=PerformanceExceptionCategory.VEHICLE_FAILURE,
                is_excused=True,
                exclusion_flags=ExceptionExclusionFlags(),
                auth_context=_MGR,
                db_degraded=True,
                session_factory=factory,
            )
        with pytest.raises(RuntimeError):
            exc_mod.submit_update_performance_exception(
                1,
                expected_version=1,
                notes="blocked",
                auth_context=_MGR,
                db_degraded=True,
                session_factory=factory,
            )
        with pytest.raises(RuntimeError):
            exc_mod.submit_soft_delete_performance_exception(
                1,
                expected_version=1,
                auth_context=_MGR,
                db_degraded=True,
                session_factory=factory,
            )
        with pytest.raises(RuntimeError):
            exc_mod.submit_reclassify_attendance_incident(
                incident_kind="callout",
                record_id=1,
                is_excused=True,
                expected_is_excused=False,
                auth_context=_MGR,
                db_degraded=True,
                session_factory=factory,
            )
        assert executed == [], f"Expected 0 SQL when db_degraded=True, got {executed}"
    finally:
        _untrack_sql(engine, listener)


def test_34b_category_defaults_other_custom_reason_and_five_independent_flags(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """Category defaults match D-014g, OTHER requires custom_reason, and all 5 flags persist independently."""
    engine, factory = sqlite_env
    asyncio.run(_seed_incidents_fixture(factory))

    # Vehicle failure defaults: excused=True + 4 operational exclusions (punctuality=False)
    vf_flags = ExceptionExclusionFlags.default_for_category(
        PerformanceExceptionCategory.VEHICLE_FAILURE
    )
    assert (
        ExceptionExclusionFlags.default_is_excused(
            PerformanceExceptionCategory.VEHICLE_FAILURE
        )
        is True
    )
    assert vf_flags == ExceptionExclusionFlags(
        exclude_from_attendance=True,
        exclude_from_punctuality=False,
        exclude_from_drive_time=True,
        exclude_from_target_rate=True,
        exclude_from_incomplete_rate=True,
    )

    # OTHER without custom_reason rejected BEFORE SQL
    executed, listener = _track_sql(engine)
    try:
        with pytest.raises(ValueError, match="custom_reason"):
            exc_mod.submit_create_performance_exception(
                driver_identity="scheduler:alex",
                shift_date=date(2026, 12, 21),
                category=PerformanceExceptionCategory.OTHER,
                is_excused=True,
                exclusion_flags=ExceptionExclusionFlags(),
                custom_reason="   ",
                auth_context=_MGR,
                session_factory=factory,
            )
        assert executed == [], "Blank custom_reason for OTHER must fail before SQL"
    finally:
        _untrack_sql(engine, listener)

    # Persist all 5 independent exclusion flags individually (non-default combo)
    custom_flags = ExceptionExclusionFlags(
        exclude_from_attendance=False,
        exclude_from_punctuality=True,
        exclude_from_drive_time=False,
        exclude_from_target_rate=True,
        exclude_from_incomplete_rate=False,
    )
    created = exc_mod.submit_create_performance_exception(
        driver_identity="scheduler:alex",
        shift_date=date(2026, 12, 21),
        category=PerformanceExceptionCategory.OTHER,
        is_excused=True,
        exclusion_flags=custom_flags,
        custom_reason="Custom yard dispatch hold",
        duration_minutes=40,
        notes="Independent 5-flag verification",
        auth_context=_MGR,
        session_factory=factory,
    )
    assert created is not None
    assert created.exception_id is not None
    reloaded = asyncio.run(
        get_performance_exception(
            created.exception_id, auth_context=_MGR, session_factory=factory
        )
    )
    assert reloaded.exclusion_flags == custom_flags
    assert reloaded.custom_reason == "Custom yard dispatch hold"
    assert reloaded.duration_minutes == 40


def test_34b_exact_shift_targeting_same_day_two_shifts(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """When a driver has 2 same-day shifts (S1, S2), linking to S2 binds strictly to S2.id + S2.natural_shift_key."""
    _engine, factory = sqlite_env
    asyncio.run(_seed_incidents_fixture(factory))
    target_date = date(2026, 12, 20)
    shifts_seeded = asyncio.run(
        _seed_two_same_day_shifts(factory, shift_date=target_date)
    )

    day_shifts = exc_mod.load_driver_shifts_for_date(
        "scheduler:alex",
        target_date,
        auth_context=_MGR,
        session_factory=factory,
    )
    assert len(day_shifts) == 2
    by_key = {s.natural_shift_key: s for s in day_shifts}
    s2 = by_key[shifts_seeded["s2_key"]]
    assert s2.shift_record_id == shifts_seeded["s2_id"]

    created = exc_mod.submit_create_performance_exception(
        driver_identity="scheduler:alex",
        shift_date=target_date,
        category=PerformanceExceptionCategory.VEHICLE_FAILURE,
        is_excused=True,
        exclusion_flags=ExceptionExclusionFlags.default_for_category(
            PerformanceExceptionCategory.VEHICLE_FAILURE
        ),
        linked_shift_record_id=s2.shift_record_id,
        linked_logical_shift_key=s2.natural_shift_key,
        notes="Linked strictly to S2 PM shift",
        auth_context=_MGR,
        session_factory=factory,
    )
    assert created is not None
    assert created.exception_id is not None
    assert created.linked_shift_record_id == shifts_seeded["s2_id"]
    assert created.linked_logical_shift_key == shifts_seeded["s2_key"]
    assert created.linked_shift_record_id != shifts_seeded["s1_id"]


def test_34b_two_session_stale_manager_race_update_soft_delete_and_reclassify(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """Stale manager update, soft-delete, and attendance reclassification raise PerformanceConflictError preserving Manager B's state."""
    _engine, factory = sqlite_env
    seeded = asyncio.run(_seed_incidents_fixture(factory))
    mgr_b = AuthContext.manager("manager.b@example.com", passcode_version=1)

    # Create fresh v1 exception seen by both Manager A and Manager B
    v1 = exc_mod.submit_create_performance_exception(
        driver_identity="scheduler:alex",
        shift_date=date(2026, 12, 20),
        category=PerformanceExceptionCategory.MANAGEMENT_DIRECTED,
        is_excused=True,
        exclusion_flags=ExceptionExclusionFlags.default_for_category(
            PerformanceExceptionCategory.MANAGEMENT_DIRECTED
        ),
        notes="Initial v1 note",
        auth_context=_MGR,
        session_factory=factory,
    )
    assert v1 is not None and v1.exception_id is not None
    assert v1.version == 1

    # Manager B updates v1 -> v2
    v2 = exc_mod.submit_update_performance_exception(
        v1.exception_id,
        expected_version=1,
        notes="Manager B authoritative v2 note",
        auth_context=mgr_b,
        session_factory=factory,
    )
    assert v2 is not None and v2.version == 2

    # Manager A tries stale update with expected_version=1 -> conflict!
    with pytest.raises(PerformanceConflictError):
        exc_mod.submit_update_performance_exception(
            v1.exception_id,
            expected_version=1,
            notes="Manager A stale overwrite attempt",
            auth_context=_MGR,
            session_factory=factory,
        )

    # Manager A tries stale soft-delete with expected_version=1 -> conflict!
    with pytest.raises(PerformanceConflictError):
        exc_mod.submit_soft_delete_performance_exception(
            v1.exception_id,
            expected_version=1,
            notes="Manager A stale delete attempt",
            auth_context=_MGR,
            session_factory=factory,
        )

    # Confirm Manager B's v2 state is preserved intact
    current = asyncio.run(
        get_performance_exception(
            v1.exception_id, auth_context=_MGR, session_factory=factory
        )
    )
    assert current.version == 2
    assert current.is_active is True
    assert current.notes == "Manager B authoritative v2 note"

    # Attendance stale race: Manager B flips recent_callout False -> True
    co_id = seeded["recent_callout_id"]
    reclass_b = exc_mod.submit_reclassify_attendance_incident(
        incident_kind="callout",
        record_id=co_id,
        is_excused=True,
        expected_is_excused=False,
        incident_category="excused_sick",
        notes="Manager B excused",
        auth_context=mgr_b,
        session_factory=factory,
    )
    assert reclass_b is not None and reclass_b.is_excused is True

    # Manager A submits stale expected_is_excused=False -> PerformanceConflictError
    with pytest.raises(PerformanceConflictError):
        exc_mod.submit_reclassify_attendance_incident(
            incident_kind="callout",
            record_id=co_id,
            is_excused=True,
            expected_is_excused=False,
            incident_category="excused_other",
            notes="Manager A stale reclass",
            auth_context=_MGR,
            session_factory=factory,
        )


def test_34b_in_place_reclassification_outside_rolling_window_zero_duplicates(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """Reclassifying 95-day-old callout and recent tardiness updates in place with ZERO duplicate ledger/exception rows."""
    _engine, factory = sqlite_env
    seeded = asyncio.run(_seed_incidents_fixture(factory))
    counts_before = asyncio.run(_table_counts(factory))

    # Reclassify 95-day-old call-out (outside default 60-day rolling filter): True -> False
    updated_co = exc_mod.submit_reclassify_attendance_incident(
        incident_kind="callout",
        record_id=seeded["old_callout_id"],
        is_excused=False,
        expected_is_excused=True,
        notes="Audit review reclassified historic call-out",
        auth_context=_MGR,
        session_factory=factory,
    )
    assert updated_co is not None
    assert updated_co.is_excused is False
    assert updated_co.incident_category == "unexcused_callout"

    # Reclassify recent tardiness: True -> False
    updated_td = exc_mod.submit_reclassify_attendance_incident(
        incident_kind="tardiness",
        record_id=seeded["recent_tardy_id"],
        is_excused=False,
        expected_is_excused=True,
        notes="Reclassified tardiness in place",
        auth_context=_MGR,
        session_factory=factory,
    )
    assert updated_td is not None
    assert updated_td.is_excused is False
    assert updated_td.incident_category == "unexcused_tardy"

    # Assert 100% unchanged row counts across ALL 3 tables (zero duplicates!)
    counts_after = asyncio.run(_table_counts(factory))
    assert counts_after == counts_before


def test_34b_soft_delete_and_audit_trail_visibility(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """Soft delete marks is_active=False, appends soft_delete audit log, and toggles visibility cleanly."""
    _engine, factory = sqlite_env
    seeded = asyncio.run(_seed_incidents_fixture(factory))
    target_id = seeded["archived_exc_id"]

    deleted = exc_mod.submit_soft_delete_performance_exception(
        target_id,
        expected_version=1,
        notes="Soft deleted during review",
        auth_context=_MGR,
        session_factory=factory,
    )
    assert deleted is not None
    assert deleted.is_active is False
    assert deleted.version == 2

    audits = asyncio.run(
        get_performance_exception_audit_logs(
            target_id, auth_context=_MGR, session_factory=factory
        )
    )
    assert [a.action for a in audits] == ["create", "soft_delete"]

    active_list = exc_mod.load_unified_incidents(
        window=None, include_inactive=False, auth_context=_MGR, session_factory=factory
    )
    assert all(
        not (i.source_kind == "performance_exception" and i.record_id == target_id)
        for i in active_list
    )

    all_list = exc_mod.load_unified_incidents(
        window=None, include_inactive=True, auth_context=_MGR, session_factory=factory
    )
    matched = [
        i
        for i in all_list
        if i.source_kind == "performance_exception" and i.record_id == target_id
    ]
    assert len(matched) == 1
    assert matched[0].is_active is False


def test_34b_real_streamlit_apptest_end_to_end_flows(
    tmp_path: Path,
) -> None:
    """Real Streamlit 1.68.0 AppTest exercises create/category-defaults/edit/soft-delete/reclassify with zero exceptions."""
    db_file = tmp_path / "perf_exc_34b_apptest.db"
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"

    async def _prepare() -> dict[str, Any]:
        eng = create_async_engine(db_url)
        _enable_sqlite_fks(eng)
        async with eng.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        fac = async_sessionmaker(
            bind=eng, class_=AsyncSession, expire_on_commit=False, autoflush=False
        )
        seeded = await _seed_incidents_fixture(fac)
        await eng.dispose()
        return seeded

    seeded = asyncio.run(_prepare())

    def _app_script(db_url_arg: str, today_iso: str) -> None:
        import asyncio as _asyncio
        from datetime import date as _date
        from typing import Any as _Any

        from sqlalchemy import event as _event
        from sqlalchemy.ext.asyncio import (
            AsyncSession as _AsyncSession,
        )
        from sqlalchemy.ext.asyncio import (
            async_sessionmaker as _async_sessionmaker,
        )
        from sqlalchemy.ext.asyncio import (
            create_async_engine as _create_async_engine,
        )

        from src.auth import AuthContext as _AuthContext
        from src.ui import performance_exceptions_view as _view

        _eng = _create_async_engine(db_url_arg)

        @_event.listens_for(_eng.sync_engine, "connect")
        def _on_conn(dbapi_conn: _Any, _rec: _Any) -> None:
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

        _fac = _async_sessionmaker(
            bind=_eng, class_=_AsyncSession, expire_on_commit=False, autoflush=False
        )
        _ctx = _AuthContext.manager("fleet.manager@example.com", passcode_version=1)
        try:
            _view.render_performance_exceptions_view(
                auth_context=_ctx,
                session_factory=_fac,
                as_of_date=_date.fromisoformat(today_iso),
                async_runner=_asyncio.run,
            )
        finally:
            _asyncio.run(_eng.dispose())

    at = AppTest.from_function(
        _app_script,
        kwargs={"db_url_arg": db_url, "today_iso": _TODAY.isoformat()},
    )
    at.run(timeout=15)
    assert list(at.exception) == []

    # 1. Change create category to vehicle_failure -> verify auto-defaults populate without post-widget mutation error
    vf_idx = list(PerformanceExceptionCategory).index(
        PerformanceExceptionCategory.VEHICLE_FAILURE
    )
    at.selectbox(key="perf_exc_create_category").select_index(vf_idx).run(timeout=15)
    assert list(at.exception) == []
    assert at.checkbox(key="perf_exc_create_is_excused").value is True
    assert at.checkbox(key="perf_exc_create_excl_attendance").value is True
    assert at.checkbox(key="perf_exc_create_excl_punctuality").value is False
    assert at.checkbox(key="perf_exc_create_excl_drive_time").value is True

    def _find_btn_prefix(prefix: str) -> Any:
        matches = [b for b in at.button if (b.key or "").startswith(prefix)]
        assert len(matches) == 1, f"Expected 1 button starting with {prefix!r}"
        return matches[0]

    # Toggle punctuality flag independently & create exception
    at.checkbox(key="perf_exc_create_excl_punctuality").check().run(timeout=15)
    at.text_input(key="perf_exc_create_notes").input("Created via AppTest 34b").run(
        timeout=15
    )
    at.button(key="perf_exc_btn_create_submit").click().run(timeout=15)
    assert list(at.exception) == []
    assert any(
        "Created via AppTest 34b" in str(v)
        for v in at.dataframe[0].value.values.ravel()
    )

    # 2. Edit an existing exception & save changes -> immediately refreshed in dataframe
    at.text_input(key="perf_exc_edit_notes").input("Edited via AppTest 34b").run(
        timeout=15
    )
    _find_btn_prefix("perf_exc_btn_edit_save_").click().run(timeout=15)
    assert list(at.exception) == []
    assert any(
        "Edited via AppTest 34b" in str(v) for v in at.dataframe[0].value.values.ravel()
    )

    # 3. Soft delete selected exception -> immediately removed from active table
    rows_before_del = len(at.dataframe[0].value)
    _find_btn_prefix("perf_exc_btn_soft_delete_").click().run(timeout=15)
    assert list(at.exception) == []
    assert len(at.dataframe[0].value) == rows_before_del - 1

    # 4. Switch to All History (Outside Rolling) and reclassify the 95-day-old call-out
    at.selectbox(key="perf_exc_date_mode").select("All History (Outside Rolling)").run(
        timeout=15
    )
    assert list(at.exception) == []
    reclass_sb = at.selectbox(key="perf_exc_reclass_target_key")
    old_co_idx = next(
        idx
        for idx, opt in enumerate(reclass_sb.options)
        if f"Call-Out Ledger #{seeded['old_callout_id']}" in str(opt)
    )
    reclass_sb.select_index(old_co_idx).run(timeout=15)
    assert list(at.exception) == []
    at.checkbox(key="perf_exc_reclass_is_excused").uncheck().run(timeout=15)
    _find_btn_prefix("perf_exc_btn_reclass_save_").click().run(timeout=15)
    assert list(at.exception) == []

    # Verify all session keys owned by view are strictly perf_exc_*
    non_exc_keys = [
        k
        for k in at.session_state._state.filtered_state
        if not str(k).startswith("perf_exc_")
    ]
    assert non_exc_keys == [], (
        f"Unexpected non-perf_exc_ keys in AppTest: {non_exc_keys}"
    )


def test_34b_edit_clear_duration_and_partial_update_preserve_fields(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """Explicit duration_minutes=None clears DB value; omitted duration/custom_reason preserves existing values."""
    _engine, factory = sqlite_env
    seeded = asyncio.run(_seed_incidents_fixture(factory))

    # (a) Seeded updated_exc_id has duration_minutes=105, version=2 -> explicit None clears it to None
    before = asyncio.run(
        get_performance_exception(
            seeded["updated_exc_id"], auth_context=_MGR, session_factory=factory
        )
    )
    assert before.duration_minutes == 105
    cleared = exc_mod.submit_update_performance_exception(
        seeded["updated_exc_id"],
        expected_version=before.version,
        duration_minutes=None,
        auth_context=_MGR,
        session_factory=factory,
    )
    assert cleared.duration_minutes is None
    reloaded_cleared = asyncio.run(
        get_performance_exception(
            seeded["updated_exc_id"], auth_context=_MGR, session_factory=factory
        )
    )
    assert reloaded_cleared.duration_minutes is None

    # (b) Partial update on OTHER exception omitting custom_reason & duration_minutes preserves both
    other_created = exc_mod.submit_create_performance_exception(
        driver_identity="scheduler:alex",
        shift_date=date(2026, 12, 21),
        category=PerformanceExceptionCategory.OTHER,
        is_excused=True,
        exclusion_flags=ExceptionExclusionFlags(),
        custom_reason="Yard gate outage",
        duration_minutes=55,
        notes="Initial other note",
        auth_context=_MGR,
        session_factory=factory,
    )
    assert other_created.exception_id is not None
    partial_updated = exc_mod.submit_update_performance_exception(
        other_created.exception_id,
        expected_version=other_created.version,
        category=PerformanceExceptionCategory.OTHER,
        notes="Updated note only",
        auth_context=_MGR,
        session_factory=factory,
    )
    assert partial_updated.custom_reason == "Yard gate outage"
    assert partial_updated.duration_minutes == 55
    assert partial_updated.notes == "Updated note only"


def test_rem09_apptest_guards_concurrent_soft_delete_preserves_checkbox_and_refreshes_table(
    tmp_path: Path,
) -> None:
    """REM-09 (44.5-H1): Concurrent soft-delete never deletes #2; edits refresh table immediately & preserve checkbox toggles."""
    from streamlit.testing.v1 import AppTest

    from src.performance_service import (
        create_performance_exception,
        get_performance_exception,
        soft_delete_performance_exception,
    )

    db_file = tmp_path / "rem09_apptest.db"
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"

    async def _seed_two() -> tuple[int, int]:
        eng = create_async_engine(db_url)
        _enable_sqlite_fks(eng)
        async with eng.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        fac = async_sessionmaker(
            bind=eng, class_=AsyncSession, expire_on_commit=False, autoflush=False
        )
        try:
            async with fac() as db:
                db.add_all(
                    [
                        DriverProfileORM(
                            name="Alex",
                            shift_type="Morning",
                            status="Active",
                            avail_days_per_wk=5,
                            min_wkly=3,
                            max_wkly=5,
                            target_2wk=8,
                            target_w1=4,
                            target_w2=4,
                            hard_min_wkly=2,
                        ),
                        DriverProfileORM(
                            name="Blake",
                            shift_type="Afternoon",
                            status="Active",
                            avail_days_per_wk=5,
                            min_wkly=3,
                            max_wkly=5,
                            target_2wk=8,
                            target_w1=4,
                            target_w2=4,
                            hard_min_wkly=2,
                        ),
                    ]
                )
                await db.commit()

            exc_alex = await create_performance_exception(
                driver_identity="scheduler:alex",
                shift_date=date(2026, 12, 18),
                category=PerformanceExceptionCategory.VEHICLE_FAILURE,
                notes="Alex v1 note",
                auth_context=_MGR,
                session_factory=fac,
            )
            exc_blake = await create_performance_exception(
                driver_identity="scheduler:blake",
                shift_date=date(2026, 12, 17),
                category=PerformanceExceptionCategory.WEATHER_INTERRUPTION,
                notes="Blake protected note",
                auth_context=_MGR,
                session_factory=fac,
            )
            assert exc_alex.exception_id is not None
            assert exc_blake.exception_id is not None
            return int(exc_alex.exception_id), int(exc_blake.exception_id)
        finally:
            await eng.dispose()

    alex_id, blake_id = asyncio.run(_seed_two())

    def _app_script(db_url_arg: str, today_iso: str) -> None:
        import asyncio as _asyncio
        from datetime import date as _date

        from sqlalchemy.ext.asyncio import (
            AsyncSession as _AsyncSession,
        )
        from sqlalchemy.ext.asyncio import (
            async_sessionmaker as _async_sessionmaker,
        )
        from sqlalchemy.ext.asyncio import (
            create_async_engine as _create_async_engine,
        )

        from src.auth import AuthContext as _AuthContext
        from src.ui import performance_exceptions_view as _view

        _eng = _create_async_engine(db_url_arg)
        _fac = _async_sessionmaker(
            bind=_eng, class_=_AsyncSession, expire_on_commit=False, autoflush=False
        )
        try:
            _view.render_performance_exceptions_view(
                auth_context=_AuthContext.manager("fleet.manager@example.com"),
                session_factory=_fac,
                as_of_date=_date.fromisoformat(today_iso),
                async_runner=_asyncio.run,
            )
        finally:
            _asyncio.run(_eng.dispose())

    def _find_btn(at_inst: Any, prefix: str) -> Any:
        matches = [b for b in at_inst.button if (b.key or "").startswith(prefix)]
        assert len(matches) == 1, (
            f"Expected 1 button starting with {prefix!r}, got {[b.key for b in at_inst.button]}"
        )
        return matches[0]

    at = AppTest.from_function(
        _app_script,
        kwargs={"db_url_arg": db_url, "today_iso": _TODAY.isoformat()},
    )
    at.run(timeout=15)
    assert list(at.exception) == []
    # Select Alex's exception explicitly
    edit_sb = at.selectbox(key="perf_exc_edit_target_id")
    alex_idx = next(
        i for i, opt in enumerate(edit_sb.options) if f"#{alex_id}" in str(opt)
    )
    edit_sb.select_index(alex_idx).run(timeout=15)

    # 1. Edit Alex's note -> post-save dataframe immediately shows 'Alex v2 note'
    at.text_input(key="perf_exc_edit_notes").input("Alex v2 note").run(timeout=15)
    _find_btn(at, "perf_exc_btn_edit_save").click().run(timeout=15)
    assert list(at.exception) == []
    df_after_save = at.dataframe[0].value
    assert any("Alex v2 note" in str(v) for v in df_after_save.values.ravel()), (
        f"Expected 'Alex v2 note' immediately in dataframe, got:\n{df_after_save}"
    )

    # 2. Consecutive checkbox toggle right after Save must stick (not be overwritten back to DB value)
    before_punc = bool(at.checkbox(key="perf_exc_edit_excl_punctuality").value)
    at.checkbox(key="perf_exc_edit_excl_punctuality").set_value(not before_punc).run(
        timeout=15
    )
    assert bool(at.checkbox(key="perf_exc_edit_excl_punctuality").value) is (
        not before_punc
    ), "Checkbox toggle after save was swallowed by stale loaded_id pop"

    # 3. Simulate concurrent Manager B soft-deleting Alex's exception in DB,
    # then Manager A clicking Soft Delete on the button they rendered for Alex -> Blake #2 MUST STAY ACTIVE!
    async def _concurrent_delete_alex() -> None:
        eng = create_async_engine(db_url)
        fac = async_sessionmaker(
            bind=eng, class_=AsyncSession, expire_on_commit=False, autoflush=False
        )
        try:
            cur = await get_performance_exception(
                alex_id, auth_context=_MGR, session_factory=fac
            )
            await soft_delete_performance_exception(
                alex_id,
                expected_version=cur.version,
                notes="Deleted by Manager B",
                auth_context=_MGR,
                session_factory=fac,
            )
        finally:
            await eng.dispose()

    asyncio.run(_concurrent_delete_alex())

    _find_btn(at, "perf_exc_btn_soft_delete").click().run(timeout=15)
    assert list(at.exception) == []

    async def _check_blake_active() -> bool:
        eng = create_async_engine(db_url)
        fac = async_sessionmaker(
            bind=eng, class_=AsyncSession, expire_on_commit=False, autoflush=False
        )
        try:
            blake_row = await get_performance_exception(
                blake_id, auth_context=_MGR, session_factory=fac
            )
            return bool(blake_row.is_active)
        finally:
            await eng.dispose()

    assert asyncio.run(_check_blake_active()) is True, (
        "Concurrent soft-delete of Alex #1 silently soft-deleted Blake #2!"
    )


def test_task2b_apptest_future_date_tardiness_guard(
    tmp_path: Path,
) -> None:
    """Task 2b: Selecting Dec 26 on Dec 25 with Tardiness warns & disables Create Exception; non-tardiness or Dec 25 stays enabled."""
    db_file = tmp_path / "task2b_future_tardy_apptest.db"
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    dec_25 = date(2026, 12, 25)
    dec_26 = date(2026, 12, 26)

    async def _seed_driver() -> None:
        eng = create_async_engine(db_url)
        _enable_sqlite_fks(eng)
        async with eng.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        fac = async_sessionmaker(
            bind=eng, class_=AsyncSession, expire_on_commit=False, autoflush=False
        )
        try:
            async with fac() as db:
                db.add(
                    DriverProfileORM(
                        name="Alex",
                        shift_type="Morning",
                        status="Active",
                        avail_days_per_wk=5,
                        min_wkly=3,
                        max_wkly=5,
                        target_2wk=8,
                        target_w1=4,
                        target_w2=4,
                        hard_min_wkly=2,
                    )
                )
                await db.commit()
            await create_performance_exception(
                driver_identity="scheduler:alex",
                shift_date=date(2026, 12, 20),
                category=PerformanceExceptionCategory.VEHICLE_FAILURE,
                notes="Existing past exception",
                today=dec_25,
                auth_context=_MGR,
                session_factory=fac,
            )
        finally:
            await eng.dispose()

    asyncio.run(_seed_driver())

    def _app_script(db_url_arg: str, today_iso: str) -> None:
        import asyncio as _asyncio
        from datetime import date as _date
        from typing import Any as _Any

        from sqlalchemy import event as _event
        from sqlalchemy.ext.asyncio import (
            AsyncSession as _AsyncSession,
        )
        from sqlalchemy.ext.asyncio import (
            async_sessionmaker as _async_sessionmaker,
        )
        from sqlalchemy.ext.asyncio import (
            create_async_engine as _create_async_engine,
        )

        from src.auth import AuthContext as _AuthContext
        from src.ui import performance_exceptions_view as _view

        _eng = _create_async_engine(db_url_arg)

        @_event.listens_for(_eng.sync_engine, "connect")
        def _on_conn(dbapi_conn: _Any, _rec: _Any) -> None:
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

        _fac = _async_sessionmaker(
            bind=_eng, class_=_AsyncSession, expire_on_commit=False, autoflush=False
        )
        _ctx = _AuthContext.manager("fleet.manager@example.com", passcode_version=1)
        try:
            _view.render_performance_exceptions_view(
                auth_context=_ctx,
                session_factory=_fac,
                as_of_date=_date.fromisoformat(today_iso),
                async_runner=_asyncio.run,
            )
        finally:
            _asyncio.run(_eng.dispose())

    at = AppTest.from_function(
        _app_script,
        kwargs={"db_url_arg": db_url, "today_iso": dec_25.isoformat()},
    )
    at.run(timeout=15)
    assert list(at.exception) == []

    # 1. Default Dec 25 + Tardiness: Create Exception enabled, no future warning
    assert at.button(key="perf_exc_btn_create_submit").disabled is False
    assert not any("future" in str(w.value).lower() for w in at.warning)

    # 2. Select Dec 26 with Tardiness: displays future-date warning & disables Create Exception
    at.date_input(key="perf_exc_create_shift_date").set_value(dec_26).run(timeout=15)
    assert list(at.exception) == []
    assert at.button(key="perf_exc_btn_create_submit").disabled is True
    assert any(
        "future" in str(w.value).lower() and "2026-12-26" in str(w.value)
        for w in at.warning
    ), f"Expected future-date warning, got {[w.value for w in at.warning]}"

    # 3. Switch to non-tardiness (Absence / Vehicle Failure) on Dec 26: enabled & no future warning
    absence_idx = list(PerformanceExceptionCategory).index(
        PerformanceExceptionCategory.ABSENCE
    )
    at.selectbox(key="perf_exc_create_category").select_index(absence_idx).run(
        timeout=15
    )
    assert list(at.exception) == []
    assert at.button(key="perf_exc_btn_create_submit").disabled is False
    assert not any("future" in str(w.value).lower() for w in at.warning)

    # 4. Switch back to Tardiness on Dec 26 -> disabled again, then back to Dec 25 -> enabled
    tardy_idx = list(PerformanceExceptionCategory).index(
        PerformanceExceptionCategory.TARDINESS
    )
    at.selectbox(key="perf_exc_create_category").select_index(tardy_idx).run(timeout=15)
    assert list(at.exception) == []
    assert at.button(key="perf_exc_btn_create_submit").disabled is True

    at.date_input(key="perf_exc_create_shift_date").set_value(dec_25).run(timeout=15)
    assert list(at.exception) == []
    assert at.button(key="perf_exc_btn_create_submit").disabled is False
    assert not any("future" in str(w.value).lower() for w in at.warning)

    # 5. Create future-dated Absence on Dec 26, switch to All History, and verify Edit guard blocks turning it into Tardiness
    at.date_input(key="perf_exc_create_shift_date").set_value(dec_26).run(timeout=15)
    at.selectbox(key="perf_exc_create_category").select_index(absence_idx).run(
        timeout=15
    )
    at.text_input(key="perf_exc_create_notes").input("Future absence allowed").run(
        timeout=15
    )
    at.button(key="perf_exc_btn_create_submit").click().run(timeout=15)
    assert list(at.exception) == []

    at.selectbox(key="perf_exc_date_mode").select("All History (Outside Rolling)").run(
        timeout=15
    )
    assert list(at.exception) == []
    assert any(
        "Future absence allowed" in str(v) for v in at.dataframe[0].value.values.ravel()
    )
    edit_sb = at.selectbox(key="perf_exc_edit_target_id")
    future_idx = next(
        i for i, opt in enumerate(edit_sb.options) if "2026-12-26" in str(opt)
    )
    edit_sb.select_index(future_idx).run(timeout=15)
    at.selectbox(key="perf_exc_edit_category").select_index(tardy_idx).run(timeout=15)
    assert list(at.exception) == []
    save_btns = [
        b for b in at.button if (b.key or "").startswith("perf_exc_btn_edit_save_")
    ]
    assert len(save_btns) == 1
    assert save_btns[0].disabled is True
    assert any(
        "future" in str(w.value).lower() and "2026-12-26" in str(w.value)
        for w in at.warning
    )


def test_d015_exceptions_navigation_prefilters_driver_window_and_purges_keys(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`render_performance_exceptions_view` honors `selected_driver_key` & `initial_window` cleanly."""
    _engine, factory = sqlite_env
    asyncio.run(_seed_incidents_fixture(factory))

    # 1. Custom covered window + valid driver pre-filters both filter and create driver
    recorded = _install_fake_widgets(monkeypatch)
    custom_win = DateWindow(start_date=date(2026, 12, 14), end_date=date(2026, 12, 19))
    res = exc_mod.render_performance_exceptions_view(
        selected_driver_key="scheduler:alex",
        initial_window=custom_win,
        auth_context=_MGR,
        session_factory=factory,
        as_of_date=_TODAY,
    )
    assert res is not None
    assert res.date_mode == "Custom Range"
    assert res.window == custom_win
    assert res.driver_filter == "scheduler:alex"
    assert st.session_state["perf_exc_create_driver_key"] == "scheduler:alex"
    assert res.visible_incidents
    assert all(
        item.driver_identity.canonical_key == "scheduler:alex"
        for item in res.visible_incidents
    )
    assert all(k.startswith("perf_exc_") for k in recorded["widget_keys"])

    # 2. Preset 14-day window ending today selects "14 days" and unknown driver falls back safely
    st.session_state.clear()
    st.session_state["db_read_error"] = False
    _install_fake_widgets(monkeypatch)
    preset_win = DateWindow(start_date=_TODAY - timedelta(days=13), end_date=_TODAY)
    res_preset = exc_mod.render_performance_exceptions_view(
        selected_driver_key="scheduler:nonexistent",
        initial_window=preset_win,
        auth_context=_MGR,
        session_factory=factory,
        as_of_date=_TODAY,
    )
    assert res_preset is not None
    assert res_preset.date_mode == "14 days"
    assert res_preset.window == preset_win
    assert res_preset.driver_filter == exc_mod.ALL_DRIVERS_OPTION

    # 3. Logout purges all perf_exc_* keys including perf_exc_last_requested_driver_key
    logout_manager(session_state=st.session_state)
    remaining = [k for k in st.session_state if str(k).startswith("perf_exc_")]
    assert remaining == []
