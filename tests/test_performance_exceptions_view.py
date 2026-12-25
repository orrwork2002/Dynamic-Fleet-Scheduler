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
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Self

import pandas as pd
import pytest
import streamlit as st
from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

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
    TardinessRecordORM,
)
from src.performance_models import (
    CanonicalDriverIdentity,
    DateWindow,
    ExceptionExclusionFlags,
    PerformanceExceptionCategory,
)
from src.performance_service import (
    create_performance_exception,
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
def _isolated_session(monkeypatch: pytest.MonkeyPatch) -> _AttrDict:
    state = _AttrDict(db_read_error=False)
    monkeypatch.setattr(st, "session_state", state)
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "fleet.manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "987654")
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")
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

    monkeypatch.setattr(st, "selectbox", _selectbox)
    monkeypatch.setattr(st, "checkbox", _checkbox)
    monkeypatch.setattr(st, "date_input", _date_input)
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
