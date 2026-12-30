"""Tests for Manager-only Performance & Rankings router (`src/ui/performance_tab.py`, Row 36a).

Executes against real async SQLite, real Wave 7 / Task 35 `src/ui/` views, and real
Streamlit 1.68.0 `AppTest` (zero mocked local `src/` services).
"""

from __future__ import annotations

import ast
import asyncio
from collections.abc import AsyncGenerator
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Self
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
import streamlit as st
from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from streamlit.testing.v1 import AppTest

import app as app_module
from src.auth import (
    SESSION_MANAGER_EMAIL_KEY,
    SESSION_PASSCODE_VERIFIED_KEY,
    SESSION_PASSCODE_VERSION_KEY,
    AuthContext,
    AuthorizationError,
)
from src.database import (
    AssignmentRecordORM,
    Base,
    CallOutRecordORM,
    CycleDateConfigORM,
    DriverProfileORM,
    SamsaraImportBatchORM,
    SamsaraShiftRecordORM,
    VehicleSpecORM,
)
from src.models import (
    CycleDateConfig,
    DriverProfile,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
)
from src.performance_models import DateWindow
from src.ui import performance_tab as perf_tab_mod

_PT_TZ = ZoneInfo("America/Los_Angeles")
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

EXPECTED_MANAGER_TABS: list[str] = [
    "🎛️ Interactive Control Panel",
    "🧪 Draft Schedule Sandbox",
    "📅 7-Vehicle Master Schedule",
    "👤 Individual Driver Schedules",
    "📋 Driver Availability & Custom Rules",
    "🗂️ Past Schedules & Priority Boosts",
    "🔄 Shift Swap & Time-Off Portal",
    "📊 Call-Out & Reliability Stats",
    "📈 Performance & Rankings",
]

EXPECTED_DRIVER_TABS: list[str] = [
    "📅 Master Schedule Board",
    "👤 My Individual Schedule",
    "🔄 Shift Swap & Time-Off Portal",
]

EXPECTED_SUBVIEWS: tuple[str, ...] = (
    "Hub Overview",
    "Driver Scorecards",
    "Performance Exceptions",
    "Samsara Imports & History",
    "Performance & Ranking Config",
)


class _AttrDict(dict[str, Any]):
    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    def __setattr__(self, name: str, value: Any) -> None:
        self[name] = value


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


@pytest_asyncio.fixture
async def sqlite_env(
    tmp_path: Path,
) -> AsyncGenerator[tuple[AsyncEngine, async_sessionmaker[AsyncSession]], None]:
    db_file = tmp_path / "perf_tab_36a.db"
    url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    engine = create_async_engine(url)
    _enable_sqlite_fks(engine)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(
        bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )
    try:
        yield engine, factory
    finally:
        await engine.dispose()


def _make_sample_drivers() -> list[DriverProfile]:
    return [
        DriverProfile(
            name="Alex",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            available_weekdays=[0, 1, 2, 3, 4, 5, 6],
            unavailable_days=[],
            two_person_qualified=False,
        ),
        DriverProfile(
            name="Blake",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            available_weekdays=[0, 1, 2, 3, 4, 5, 6],
            unavailable_days=[],
            two_person_qualified=True,
        ),
    ]


def _make_sample_schedule() -> ScheduleResult:
    cd = CycleDateConfig(week1_start=date(2026, 12, 13), cycle_length_days=14)
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1),
    ]
    return ScheduleResult(
        status="OPTIMAL",
        objective_value=10.0,
        solve_time_seconds=0.1,
        assignments=[],
        grid_lookup={},
        driver_lookup={},
        fleet=fleet,
        driver_profiles=_make_sample_drivers(),
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        config=SolverConfig(),
    )


async def _seed_performance_db(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    """Seeds real roster, schedule, Samsara shifts, and a call-out for Alex & Blake."""
    w1_start = date(2026, 12, 13)
    d1 = date(2026, 12, 15)
    d2 = date(2026, 12, 16)
    async with factory() as session:
        session.add(
            VehicleSpecORM(
                vehicle_id="101",
                status="Active",
                shifts_per_day=2,
                display_order=0,
            )
        )
        session.add(
            CycleDateConfigORM(
                id=1,
                week1_start=w1_start,
                cycle_length_days=14,
            )
        )
        session.add_all(
            [
                DriverProfileORM(
                    name="Alex",
                    shift_type="Morning",
                    status="Active",
                    avail_days_per_wk=7,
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
                    avail_days_per_wk=7,
                    min_wkly=3,
                    max_wkly=5,
                    target_2wk=8,
                    target_w1=4,
                    target_w2=4,
                    hard_min_wkly=2,
                ),
            ]
        )
        await session.flush()
        session.add_all(
            [
                AssignmentRecordORM(
                    day_idx=2,
                    week_num=1,
                    day_label="Tue",
                    calendar_date=d1.isoformat(),
                    vehicle="101",
                    shift="Morning",
                    driver="Alex",
                ),
                AssignmentRecordORM(
                    day_idx=2,
                    week_num=1,
                    day_label="Tue",
                    calendar_date=d1.isoformat(),
                    vehicle="101",
                    shift="Afternoon",
                    driver="Blake",
                ),
                AssignmentRecordORM(
                    day_idx=3,
                    week_num=1,
                    day_label="Wed",
                    calendar_date=d2.isoformat(),
                    vehicle="101",
                    shift="Morning",
                    driver="Alex",
                ),
                AssignmentRecordORM(
                    day_idx=3,
                    week_num=1,
                    day_label="Wed",
                    calendar_date=d2.isoformat(),
                    vehicle="101",
                    shift="Afternoon",
                    driver="Blake",
                ),
            ]
        )
        batch = SamsaraImportBatchORM(
            status="committed",
            window_start_date=date(2026, 11, 1),
            window_end_date=date(2026, 12, 22),
            source_basenames_json=["shifts.csv"],
            file_sha256_hashes_json={"shifts.csv": "sha-36a"},
            content_set_digest="digest_perf_tab_36a",
            preview_digest="preview_perf_tab_36a",
            inserted_shift_count=4,
            actor="fleet.manager@example.com",
            committed_at=datetime(2026, 12, 20, 18, 0, tzinfo=UTC),
        )
        session.add(batch)
        await session.flush()

        for offset, day_dt in enumerate([d1, d2]):
            alex_start = datetime.combine(day_dt, time(6, 5), tzinfo=_PT_TZ).astimezone(
                UTC
            )
            alex_end = alex_start + timedelta(hours=7, minutes=30)
            blake_start = datetime.combine(
                day_dt, time(14, 10), tzinfo=_PT_TZ
            ).astimezone(UTC)
            blake_end = blake_start + timedelta(hours=8, minutes=0)

            session.add_all(
                [
                    SamsaraShiftRecordORM(
                        canonical_driver_key="scheduler:alex",
                        shift_date=day_dt,
                        natural_shift_key=f"alex-d{offset}",
                        driving_seconds=21_600,
                        break_seconds=1_800,
                        on_duty_seconds=27_000,
                        speeding_seconds=120,
                        speed_tracked_seconds=20_000,
                        on_duty_start_at=alex_start,
                        first_drive_departure_at=alex_start + timedelta(minutes=10),
                        last_drive_return_at=alex_end - timedelta(minutes=15),
                        off_duty_at=alex_end,
                        duty_record_incomplete=False,
                        source_import_batch_id=batch.id,
                        last_updated_batch_id=batch.id,
                    ),
                    SamsaraShiftRecordORM(
                        canonical_driver_key="scheduler:blake",
                        shift_date=day_dt,
                        natural_shift_key=f"blake-d{offset}",
                        driving_seconds=25_200,
                        break_seconds=1_800,
                        on_duty_seconds=28_800,
                        speeding_seconds=60,
                        speed_tracked_seconds=24_000,
                        on_duty_start_at=blake_start,
                        first_drive_departure_at=blake_start + timedelta(minutes=10),
                        last_drive_return_at=blake_end - timedelta(minutes=15),
                        off_duty_at=blake_end,
                        duty_record_incomplete=False,
                        source_import_batch_id=batch.id,
                        last_updated_batch_id=batch.id,
                    ),
                ]
            )
        session.add(
            CallOutRecordORM(
                week_of="2026-12-13",
                day_idx=1,
                day_label="Mon",
                calendar_date="2026-12-14",
                vehicle="101",
                shift="Morning",
                driver="Alex",
                is_excused=False,
                incident_category="unexcused_callout",
            )
        )
        await session.commit()


def _install_fake_app_widgets(
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, Any]:
    recorded: dict[str, Any] = {
        "tabs": [],
        "errors": [],
        "warnings": [],
        "infos": [],
    }
    monkeypatch.setattr(st, "set_page_config", lambda **_kw: None)
    monkeypatch.setattr(st, "title", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "header", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "subheader", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "caption", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "write", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "markdown", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        st, "error", lambda msg, **_kw: recorded["errors"].append(str(msg))
    )
    monkeypatch.setattr(
        st, "warning", lambda msg, **_kw: recorded["warnings"].append(str(msg))
    )
    monkeypatch.setattr(
        st, "info", lambda msg, **_kw: recorded["infos"].append(str(msg))
    )
    monkeypatch.setattr(st, "sidebar", _DummyCtx())
    monkeypatch.setattr(st, "expander", lambda *_a, **_kw: _DummyCtx())
    monkeypatch.setattr(st, "form", lambda *_a, **_kw: _DummyCtx())
    monkeypatch.setattr(st, "form_submit_button", lambda *_a, **_kw: False)
    monkeypatch.setattr(st, "text_input", lambda *_a, **_kw: "")

    def _fake_tabs(labels: list[str]) -> list[_DummyCtx]:
        recorded["tabs"].append(list(labels))
        return [_DummyCtx() for _ in labels]

    monkeypatch.setattr(st, "tabs", _fake_tabs)
    return recorded


# ---------------------------------------------------------------------------
# 1. Static Hygiene & Layer Boundary Checks
# ---------------------------------------------------------------------------


def test_36a_performance_tab_has_zero_raw_sqlalchemy_or_store_imports() -> None:
    """`src/ui/performance_tab.py` must not import SQLAlchemy, `src.database`, or store modules."""
    source_path = Path(perf_tab_mod.__file__).resolve()
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    forbidden_prefixes = (
        "sqlalchemy",
        "src.database",
        "src.performance_store",
        "src.samsara_import_store",
        "src.ranking_store",
        "src.ranking_history_store",
    )
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith(forbidden_prefixes):
                    found.append(alias.name)
        elif (
            isinstance(node, ast.ImportFrom)
            and node.module
            and node.module.startswith(forbidden_prefixes)
        ):
            found.append(node.module)
    assert found == [], f"Forbidden imports in performance_tab.py: {found}"


def test_36a_canonical_subview_constants_match_five_destinations() -> None:
    assert perf_tab_mod.PERFORMANCE_TAB_LABEL == "📈 Performance & Rankings"
    assert perf_tab_mod.PERFORMANCE_SUBVIEWS == EXPECTED_SUBVIEWS
    assert perf_tab_mod.PERF_ACTIVE_SUBVIEW_KEY.startswith("perf_")
    assert perf_tab_mod.PERF_PENDING_NAV_TARGET_KEY.startswith("perf_")


# ---------------------------------------------------------------------------
# 2. Exact 9 Manager Tabs & 3 Driver Tabs in app.py
# ---------------------------------------------------------------------------


def test_36a_app_manager_renders_exact_9_tabs_and_routes_tab_9(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_state = _AttrDict()
    monkeypatch.setattr(st, "session_state", fake_state)
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "fleet.manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "987654")
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")

    recorded = _install_fake_app_widgets(monkeypatch)
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "fleet.manager@example.com"
    sample = _make_sample_schedule()

    perf_mock = MagicMock()
    callout_mock = MagicMock()

    monkeypatch.setattr(
        app_module,
        "_init_session_state",
        lambda: st.session_state.update(
            {"schedule_result": sample, "db_read_error": False}
        ),
    )
    monkeypatch.setattr(app_module, "_inject_custom_ui_styles", MagicMock())
    monkeypatch.setattr(app_module, "_render_top_hub_banner", MagicMock())
    monkeypatch.setattr(app_module, "render_sidebar", MagicMock())
    monkeypatch.setattr(app_module, "_get_published_schedule_blocks", list)
    monkeypatch.setattr(app_module, "_render_control_panel_tab", MagicMock())
    monkeypatch.setattr(app_module, "_render_draft_sandbox_tab", MagicMock())
    monkeypatch.setattr(app_module, "_render_master_schedule_section", MagicMock())
    monkeypatch.setattr(
        app_module, "_render_individual_driver_schedule_view", MagicMock()
    )
    monkeypatch.setattr(app_module, "_render_availability_rules_tab", MagicMock())
    monkeypatch.setattr(app_module, "_render_past_schedules_tab", MagicMock())
    monkeypatch.setattr(app_module, "_render_shift_swap_portal_tab", MagicMock())
    monkeypatch.setattr(app_module, "_render_callout_stats_tab", callout_mock)
    monkeypatch.setattr(app_module, "render_performance_tab", perf_mock)

    app_module.main()

    assert recorded["tabs"] == [EXPECTED_MANAGER_TABS]
    assert len(recorded["tabs"][0]) == 9
    callout_mock.assert_called_once()
    perf_mock.assert_called_once()
    call_kwargs = perf_mock.call_args.kwargs
    assert isinstance(call_kwargs["auth_context"], AuthContext)
    assert call_kwargs["auth_context"].is_manager is True
    assert call_kwargs["db_degraded"] is False


def test_36a_app_driver_renders_exact_3_tabs_and_never_renders_performance_tab(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_state = _AttrDict()
    monkeypatch.setattr(st, "session_state", fake_state)
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "fleet.manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "987654")
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")

    recorded = _install_fake_app_widgets(monkeypatch)
    st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    st.session_state[SESSION_PASSCODE_VERSION_KEY] = 2
    sample = _make_sample_schedule()

    async def _fake_verify_ok(*_a: Any, **_kw: Any) -> AuthContext:
        return AuthContext.driver(passcode_version=2)

    perf_mock = MagicMock()
    monkeypatch.setattr(app_module, "verify_session_passcode_current", _fake_verify_ok)
    monkeypatch.setattr(
        app_module,
        "_init_session_state",
        lambda: st.session_state.update(
            {"schedule_result": sample, "db_read_error": False}
        ),
    )
    monkeypatch.setattr(app_module, "_inject_custom_ui_styles", MagicMock())
    monkeypatch.setattr(app_module, "_render_top_hub_banner", MagicMock())
    monkeypatch.setattr(app_module, "render_sidebar", MagicMock())
    monkeypatch.setattr(app_module, "_get_published_schedule_blocks", list)
    monkeypatch.setattr(app_module, "_render_master_schedule_section", MagicMock())
    monkeypatch.setattr(
        app_module, "_render_individual_driver_schedule_view", MagicMock()
    )
    monkeypatch.setattr(app_module, "_render_shift_swap_portal_tab", MagicMock())
    monkeypatch.setattr(app_module, "render_performance_tab", perf_mock)

    app_module.main()

    assert recorded["tabs"] == [EXPECTED_DRIVER_TABS]
    assert len(recorded["tabs"][0]) == 3
    assert not any(
        "Performance" in lbl or "Rankings" in lbl for lbl in recorded["tabs"][0]
    )
    perf_mock.assert_not_called()


# ---------------------------------------------------------------------------
# 3. Fail-Closed RBAC with Zero SQL
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("label", "auth_ctx", "set_ambient_manager"),
    [
        ("none_with_ambient_mgr", None, True),
        ("unauthenticated", _UNAUTH, False),
        ("driver_no_pin", _DRV_NO_PIN, False),
        ("driver_with_pin", _DRV_PIN, False),
    ],
)
def test_36a_fail_closed_rbac_zero_sql_on_render_and_navigation(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    label: str,
    auth_ctx: AuthContext | None,
    set_ambient_manager: bool,
) -> None:
    engine, factory = sqlite_env
    asyncio.run(_seed_performance_db(factory))

    fake_state = _AttrDict()
    if set_ambient_manager:
        fake_state[SESSION_MANAGER_EMAIL_KEY] = "fleet.manager@example.com"
    monkeypatch.setattr(st, "session_state", fake_state)
    recorded = _install_fake_app_widgets(monkeypatch)

    sql_statements: list[str] = []

    def _on_sql(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        sql_statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", _on_sql)
    try:
        res = perf_tab_mod.render_performance_tab(
            auth_context=auth_ctx,
            session_factory=factory,
            as_of_date=_TODAY,
            async_runner=asyncio.run,
        )
        assert res is None, f"Expected None for {label}"
        assert len(recorded["errors"]) == 1
        assert "Manager authorization" in recorded["errors"][0]
        assert sql_statements == [], (
            f"SQL ran on denied render ({label}): {sql_statements}"
        )

        with pytest.raises(AuthorizationError):
            perf_tab_mod.request_performance_navigation(
                fake_state,
                subview=perf_tab_mod.SUBVIEW_DRIVER_SCORECARDS,
                driver_key="scheduler:blake",
                auth_context=auth_ctx,
            )
        assert perf_tab_mod.PERF_PENDING_NAV_TARGET_KEY not in fake_state
        assert sql_statements == [], (
            f"SQL ran on denied nav ({label}): {sql_statements}"
        )
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", _on_sql)


def test_36a_request_navigation_rejects_unknown_subview() -> None:
    state: dict[str, Any] = {}
    with pytest.raises(ValueError, match="Unknown performance sub-view"):
        perf_tab_mod.request_performance_navigation(
            state,
            subview="Not A Real Subview",
            auth_context=_MGR,
        )
    assert perf_tab_mod.PERF_PENDING_NAV_TARGET_KEY not in state


# ---------------------------------------------------------------------------
# 4. Real Streamlit 1.68.0 AppTest + Real SQLite + All 5 Views
# ---------------------------------------------------------------------------


def _run_perf_tab_apptest_script(
    *,
    db_url_arg: str,
    today_iso: str,
    trigger_nav_to_blake: bool = False,
) -> None:
    import asyncio
    from datetime import date

    import streamlit as st
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import (
        AsyncSession,
        async_sessionmaker,
        create_async_engine,
    )

    from src.auth import SESSION_MANAGER_EMAIL_KEY, AuthContext
    from src.models import DriverProfile
    from src.ui import rankings_tab as rt_mod
    from src.ui.performance_tab import (
        SUBVIEW_DRIVER_SCORECARDS,
        render_performance_tab,
        request_performance_navigation,
    )

    mgr = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "fleet.manager@example.com"
    if "drivers" not in st.session_state:
        st.session_state["drivers"] = [
            DriverProfile(
                name="Alex",
                shift_type="Morning",
                status="Active",
                avail_days_per_wk=7,
                min_wkly=3,
                max_wkly=5,
                target_2wk=8,
                target_w1=4,
                target_w2=4,
                available_weekdays=[0, 1, 2, 3, 4, 5, 6],
                unavailable_days=[],
                two_person_qualified=False,
            ),
            DriverProfile(
                name="Blake",
                shift_type="Afternoon",
                status="Active",
                avail_days_per_wk=7,
                min_wkly=3,
                max_wkly=5,
                target_2wk=8,
                target_w1=4,
                target_w2=4,
                available_weekdays=[0, 1, 2, 3, 4, 5, 6],
                unavailable_days=[],
                two_person_qualified=True,
            ),
        ]

    eng = create_async_engine(db_url_arg)

    @event.listens_for(eng.sync_engine, "connect")
    def _on_connect(dbapi_connection: object, _conn_record: object) -> None:
        cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    sf = async_sessionmaker(
        bind=eng, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )

    def _run(coro: object) -> object:
        return asyncio.run(coro)  # type: ignore[arg-type]

    orig_rt_run = rt_mod.run_async
    rt_mod.run_async = _run  # type: ignore[assignment]
    try:
        if trigger_nav_to_blake and st.session_state.pop("_test_trigger_nav", False):
            request_performance_navigation(
                st.session_state,
                subview=SUBVIEW_DRIVER_SCORECARDS,
                driver_key="scheduler:blake",
                source="Individual Schedule",
                auth_context=mgr,
            )

        render_performance_tab(
            auth_context=mgr,
            db_degraded=False,
            session_factory=sf,
            as_of_date=date.fromisoformat(today_iso),
            async_runner=_run,
        )
    finally:
        rt_mod.run_async = orig_rt_run
        asyncio.run(eng.dispose())


def _setup_apptest_db(tmp_path: Path, name: str) -> str:
    db_file = tmp_path / name
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"

    async def _prep() -> None:
        eng = create_async_engine(db_url)
        _enable_sqlite_fks(eng)
        async with eng.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        sf = async_sessionmaker(
            bind=eng, class_=AsyncSession, expire_on_commit=False, autoflush=False
        )
        await _seed_performance_db(sf)
        await eng.dispose()

    asyncio.run(_prep())
    return db_url


def test_36a_apptest_all_five_destinations_render_cleanly(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """All 5 destinations render cleanly in real Streamlit 1.68.0 AppTest against real SQLite."""
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "fleet.manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "987654")
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")

    db_url = _setup_apptest_db(tmp_path, "apptest_36a_all5.db")
    at = AppTest.from_function(
        _run_perf_tab_apptest_script,
        kwargs={"db_url_arg": db_url, "today_iso": _TODAY.isoformat()},
    )
    at.run(timeout=20)
    assert list(at.exception) == []
    assert at.session_state["perf_active_subview"] == "Hub Overview"

    radio = at.radio(key="perf_active_subview")
    assert list(radio.options) == list(EXPECTED_SUBVIEWS)
    assert any("Hub Performance Overview" in s.value for s in at.subheader)

    expected_subheaders = {
        "Driver Scorecards": "Driver Scorecard",
        "Performance Exceptions": "Incident & Exception Eligibility",
        "Samsara Imports & History": "Samsara CSV Import",
        "Performance & Ranking Config": "Driver Rankings & Priority",
        "Hub Overview": "Hub Performance Overview",
    }
    for subview, expected_heading in expected_subheaders.items():
        at.radio(key="perf_active_subview").set_value(subview).run(timeout=20)
        assert list(at.exception) == [], f"Exception on {subview}: {at.exception}"
        assert at.session_state["perf_active_subview"] == subview
        assert any(expected_heading in s.value for s in at.subheader), (
            f"Missing heading {expected_heading!r} for {subview}; got {[s.value for s in at.subheader]}"
        )


def test_36a_apptest_pre_widget_navigation_overrides_prior_subview_and_driver(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Prior state has `perf_active_subview="Samsara Imports & History"` and
    `scorecard_driver_key="scheduler:alex"` -> request navigation to Driver Scorecards
    for `scheduler:blake` -> rerun in real Streamlit 1.68.0 AppTest ->
    zero exceptions, `perf_active_subview == "Driver Scorecards"`, visible rendered
    content shows Blake (not Alex!), and `perf_pending_nav_target` is consumed.
    """
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "fleet.manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "987654")
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")

    db_url = _setup_apptest_db(tmp_path, "apptest_36a_nav.db")
    at = AppTest.from_function(
        _run_perf_tab_apptest_script,
        kwargs={
            "db_url_arg": db_url,
            "today_iso": _TODAY.isoformat(),
            "trigger_nav_to_blake": True,
        },
    )
    # Seed prior state: viewing Samsara Imports & History with prior scorecard on Alex
    at.session_state["perf_active_subview"] = "Samsara Imports & History"
    at.session_state["scorecard_driver_key"] = "scheduler:alex"
    at.run(timeout=20)
    assert list(at.exception) == []
    assert at.session_state["perf_active_subview"] == "Samsara Imports & History"

    # Trigger pending navigation to Driver Scorecards -> Blake and rerun
    at.session_state["_test_trigger_nav"] = True
    at.run(timeout=20)

    assert list(at.exception) == []
    assert at.session_state["perf_active_subview"] == "Driver Scorecards"
    assert "perf_pending_nav_target" not in at.session_state
    assert at.session_state["scorecard_driver_key"] == "scheduler:blake"
    assert at.selectbox(key="scorecard_driver_key").value == "scheduler:blake"

    rendered_markdown = "\n".join(m.value for m in at.markdown)
    rendered_captions = "\n".join(c.value for c in at.caption)
    combined_visible = f"{rendered_markdown}\n{rendered_captions}"
    assert "Blake" in combined_visible
    assert "Individual Schedule" in combined_visible

    # Now manually switch dropdown back to Alex, then navigate to Blake AGAIN
    at.selectbox(key="scorecard_driver_key").set_value("scheduler:alex").run(timeout=20)
    assert list(at.exception) == []
    assert at.session_state["scorecard_driver_key"] == "scheduler:alex"

    at.session_state["_test_trigger_nav"] = True
    at.run(timeout=20)
    assert list(at.exception) == []
    assert at.session_state["scorecard_driver_key"] == "scheduler:blake"
    assert at.selectbox(key="scorecard_driver_key").value == "scheduler:blake"
    assert "perf_pending_nav_target" not in at.session_state


def test_36a_apptest_hub_overview_drilldown_routes_to_selected_driver_scorecard(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Clicking Open Scorecard in Hub Overview routes through performance_tab to Blake's scorecard."""
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "fleet.manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "987654")
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")

    db_url = _setup_apptest_db(tmp_path, "apptest_36a_drilldown.db")
    at = AppTest.from_function(
        _run_perf_tab_apptest_script,
        kwargs={"db_url_arg": db_url, "today_iso": _TODAY.isoformat()},
    )
    at.session_state["scorecard_driver_key"] = "scheduler:alex"
    at.run(timeout=20)
    assert list(at.exception) == []
    assert at.session_state["perf_active_subview"] == "Hub Overview"

    # Choose Blake in Hub Overview drill-down selectbox and click Open Scorecard
    at.selectbox(key="perf_overview_selected_driver_key").set_value(
        "scheduler:blake"
    ).run(timeout=20)
    assert list(at.exception) == []

    at.button(key="perf_overview_btn_open_scorecard").click().run(timeout=20)

    assert list(at.exception) == []
    assert at.session_state["perf_active_subview"] == "Driver Scorecards"
    assert "perf_pending_nav_target" not in at.session_state
    assert at.session_state["scorecard_driver_key"] == "scheduler:blake"
    assert at.selectbox(key="scorecard_driver_key").value == "scheduler:blake"
    assert any("Driver Scorecard" in s.value for s in at.subheader)


def test_36a_consume_pending_navigation_handles_window_and_ignores_malformed() -> None:
    """Valid window target is consumed and clears scorecard date keys; malformed target is safely dropped."""
    win = DateWindow(start_date=date(2026, 12, 1), end_date=date(2026, 12, 14))
    state: dict[str, Any] = {
        "perf_active_subview": "Hub Overview",
        "scorecard_date_preset": "Last 60 days",
        "scorecard_custom_start": date(2026, 10, 1),
        "scorecard_custom_end": date(2026, 11, 30),
        "scorecard_last_requested_driver_key": "scheduler:blake",
    }
    perf_tab_mod.request_performance_navigation(
        state,
        subview=perf_tab_mod.SUBVIEW_DRIVER_SCORECARDS,
        driver_key="scheduler:blake",
        window=win,
        source="Hub Overview",
        auth_context=_MGR,
    )
    target = perf_tab_mod.consume_pending_performance_navigation(state)
    assert target is not None
    assert target.subview == perf_tab_mod.SUBVIEW_DRIVER_SCORECARDS
    assert target.driver_key == "scheduler:blake"
    assert target.window == win
    assert target.source == "Hub Overview"
    assert state["perf_active_subview"] == perf_tab_mod.SUBVIEW_DRIVER_SCORECARDS
    assert perf_tab_mod.PERF_PENDING_NAV_TARGET_KEY not in state
    assert "scorecard_date_preset" not in state
    assert "scorecard_custom_start" not in state
    assert "scorecard_custom_end" not in state
    assert "scorecard_last_requested_driver_key" not in state

    # Malformed target is safely discarded without corrupting active subview
    state[perf_tab_mod.PERF_PENDING_NAV_TARGET_KEY] = {"subview": "Invalid View"}
    assert perf_tab_mod.consume_pending_performance_navigation(state) is None
    assert perf_tab_mod.PERF_PENDING_NAV_TARGET_KEY not in state
    assert state["perf_active_subview"] == perf_tab_mod.SUBVIEW_DRIVER_SCORECARDS


# ---------------------------------------------------------------------------
# 5. Row 36b — Role Downgrade, Stale/Tampered Links & Degraded DB Recovery
# ---------------------------------------------------------------------------


def test_36b_role_downgrade_purges_all_eight_prefixes_and_blocks_reauth_replay(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Manager populates all 8 private prefixes + `perf_pending_nav_target` -> downgrades to
    Driver -> 0 retained private keys, exact 3 Driver tabs, 0 performance UI -> re-authenticates
    as Manager -> pre-downgrade navigation target does NOT replay!
    """
    from src.auth import logout_manager

    fake_state = _AttrDict()
    monkeypatch.setattr(st, "session_state", fake_state)
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "fleet.manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "987654")
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")

    recorded = _install_fake_app_widgets(monkeypatch)
    sample = _make_sample_schedule()

    perf_mock = MagicMock()

    async def _fake_verify_driver(*_a: Any, **_kw: Any) -> AuthContext:
        return AuthContext.driver(passcode_version=2)

    monkeypatch.setattr(
        app_module, "verify_session_passcode_current", _fake_verify_driver
    )
    monkeypatch.setattr(
        app_module,
        "_init_session_state",
        lambda: st.session_state.update(
            {"schedule_result": sample, "db_read_error": False}
        ),
    )
    monkeypatch.setattr(app_module, "_inject_custom_ui_styles", MagicMock())
    monkeypatch.setattr(app_module, "_render_top_hub_banner", MagicMock())
    monkeypatch.setattr(app_module, "render_sidebar", MagicMock())
    monkeypatch.setattr(app_module, "_get_published_schedule_blocks", list)
    monkeypatch.setattr(app_module, "_render_control_panel_tab", MagicMock())
    monkeypatch.setattr(app_module, "_render_draft_sandbox_tab", MagicMock())
    monkeypatch.setattr(app_module, "_render_master_schedule_section", MagicMock())
    monkeypatch.setattr(
        app_module, "_render_individual_driver_schedule_view", MagicMock()
    )
    monkeypatch.setattr(app_module, "_render_availability_rules_tab", MagicMock())
    monkeypatch.setattr(app_module, "_render_past_schedules_tab", MagicMock())
    monkeypatch.setattr(app_module, "_render_shift_swap_portal_tab", MagicMock())
    monkeypatch.setattr(app_module, "_render_callout_stats_tab", MagicMock())
    monkeypatch.setattr(app_module, "render_performance_tab", perf_mock)

    # 1. Manager session renders 9 tabs and seeds private keys across all 8 prefixes
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "fleet.manager@example.com"
    st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    st.session_state[SESSION_PASSCODE_VERSION_KEY] = 2
    app_module.main()
    assert recorded["tabs"] == [EXPECTED_MANAGER_TABS]
    perf_mock.assert_called_once()

    private_keys: dict[str, Any] = {
        "perf_active_subview": "Driver Scorecards",
        "_perf_router_secret": "internal-canary",
        "perf_overview_selected_driver_key": "scheduler:blake",
        "scorecard_driver_key": "scheduler:blake",
        "coaching_manager_notes": "PRIVATE_COACHING_CANARY_36B",
        "samsara_last_preview_meta": {"actor": "fleet.manager@example.com"},
        "perf_exc_custom_reason": "Operational delay canary",
        "ranking_policy_config": {"enabled": True},
    }
    st.session_state.update(private_keys)
    perf_tab_mod.request_performance_navigation(
        st.session_state,
        subview=perf_tab_mod.SUBVIEW_DRIVER_SCORECARDS,
        driver_key="scheduler:blake",
        source="Individual Schedule",
        auth_context=_MGR,
    )
    assert perf_tab_mod.PERF_PENDING_NAV_TARGET_KEY in st.session_state

    # 2. Downgrade Manager -> Driver via logout_manager() + app.main()
    logout_manager(session_state=st.session_state)
    recorded["tabs"].clear()
    perf_mock.reset_mock()
    app_module.main()

    assert recorded["tabs"] == [EXPECTED_DRIVER_TABS]
    perf_mock.assert_not_called()
    for key in [*private_keys, perf_tab_mod.PERF_PENDING_NAV_TARGET_KEY]:
        assert key not in st.session_state, (
            f"Retained private key after downgrade: {key}"
        )

    # 3. Also test implicit role downgrade (email cleared without logout_manager)
    st.session_state.update(private_keys)
    st.session_state[perf_tab_mod.PERF_PENDING_NAV_TARGET_KEY] = {
        "subview": "Driver Scorecards",
        "driver_key": "scheduler:blake",
    }
    recorded["tabs"].clear()
    app_module.main()
    assert recorded["tabs"] == [EXPECTED_DRIVER_TABS]
    perf_mock.assert_not_called()
    for key in [*private_keys, perf_tab_mod.PERF_PENDING_NAV_TARGET_KEY]:
        assert key not in st.session_state, (
            f"Retained private key after implicit downgrade: {key}"
        )

    # 4. Re-enter Manager Mode in real AppTest -> pre-downgrade target does NOT replay!
    monkeypatch.undo()
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "fleet.manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "987654")
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")
    db_url = _setup_apptest_db(tmp_path, "apptest_36b_reauth.db")
    at = AppTest.from_function(
        _run_perf_tab_apptest_script,
        kwargs={"db_url_arg": db_url, "today_iso": _TODAY.isoformat()},
    )
    at.run(timeout=20)
    assert list(at.exception) == []
    assert at.session_state["perf_active_subview"] == "Hub Overview"
    assert "perf_pending_nav_target" not in at.session_state


@pytest.mark.parametrize(
    "tampered_payload",
    [
        "Driver Scorecards",
        12345,
        ["Driver Scorecards"],
        {"subview": "Secret Admin Panel"},
        {"subview": "Driver Scorecards", "driver_key": ["not-a-string"]},
        {"subview": "Driver Scorecards", "driver_key": 999},
        {"subview": "Driver Scorecards", "driver_key": "scheduler:" + ("x" * 200)},
        {"subview": "Driver Scorecards", "driver_key": "scheduler:alex\n<script>"},
        {
            "subview": "Driver Scorecards",
            "driver_key": "scheduler:blake",
            "window_start": "2026-12-20",
            "window_end": "2026-12-01",
        },
        {
            "subview": "Driver Scorecards",
            "driver_key": "scheduler:blake",
            "window_start": "not-a-date",
            "window_end": "2026-12-20",
        },
    ],
)
def test_36b_tampered_nav_target_rejected_cleanly_without_corrupting_subview(
    tampered_payload: Any,
) -> None:
    """Malformed/tampered pending targets are discarded with a sanitized notice and leave active subview intact."""
    state: dict[str, Any] = {
        perf_tab_mod.PERF_ACTIVE_SUBVIEW_KEY: perf_tab_mod.SUBVIEW_SAMSARA_IMPORTS,
        perf_tab_mod.PERF_PENDING_NAV_TARGET_KEY: tampered_payload,
    }
    consumed = perf_tab_mod.consume_pending_performance_navigation(state)
    assert consumed is None
    assert perf_tab_mod.PERF_PENDING_NAV_TARGET_KEY not in state
    assert state[perf_tab_mod.PERF_ACTIVE_SUBVIEW_KEY] == (
        perf_tab_mod.SUBVIEW_SAMSARA_IMPORTS
    )
    assert perf_tab_mod.PERF_NAV_NOTICE_KEY in state


def test_36b_apptest_stale_and_tampered_links_recover_cleanly_on_rerun(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Tampered targets and stale nonexistent driver keys degrade cleanly in real Streamlit 1.68.0 AppTest."""
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "fleet.manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "987654")
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")

    db_url = _setup_apptest_db(tmp_path, "apptest_36b_stale.db")
    at = AppTest.from_function(
        _run_perf_tab_apptest_script,
        kwargs={"db_url_arg": db_url, "today_iso": _TODAY.isoformat()},
    )
    # 1. Tampered payload (oversized driver key) -> discarded with sanitized notice, stays on Hub Overview
    at.session_state[perf_tab_mod.PERF_ACTIVE_SUBVIEW_KEY] = "Hub Overview"
    at.session_state[perf_tab_mod.PERF_PENDING_NAV_TARGET_KEY] = {
        "subview": "Driver Scorecards",
        "driver_key": "scheduler:" + ("z" * 200),
    }
    at.run(timeout=20)
    assert list(at.exception) == []
    assert at.session_state["perf_active_subview"] == "Hub Overview"
    assert perf_tab_mod.PERF_PENDING_NAV_TARGET_KEY not in at.session_state
    assert perf_tab_mod.PERF_NAV_NOTICE_KEY not in at.session_state
    assert any("ignored" in i.value.lower() for i in at.info)

    # 2. Stale deep link to a removed/nonexistent driver -> renders cleanly without crashing
    at.session_state[perf_tab_mod.PERF_PENDING_NAV_TARGET_KEY] = {
        "subview": "Driver Scorecards",
        "driver_key": "scheduler:removed_driver_999",
        "source": "Past Link",
    }
    at.run(timeout=20)
    assert list(at.exception) == []
    assert at.session_state["perf_active_subview"] == "Driver Scorecards"
    assert perf_tab_mod.PERF_PENDING_NAV_TARGET_KEY not in at.session_state

    # 3. Subsequent clean rerun stays healthy with zero exceptions
    at.run(timeout=20)
    assert list(at.exception) == []
    assert at.session_state["perf_active_subview"] == "Driver Scorecards"


def _run_degraded_recovery_apptest_script(
    *,
    db_url_arg: str,
    today_iso: str,
    secret_dsn: str,
) -> None:
    import asyncio
    from datetime import date

    import streamlit as st
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import (
        AsyncSession,
        async_sessionmaker,
        create_async_engine,
    )

    from src.auth import SESSION_MANAGER_EMAIL_KEY, AuthContext
    from src.ui.performance_tab import render_performance_tab

    mgr = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "fleet.manager@example.com"

    mode = str(st.session_state.get("_test_db_mode", "degraded_flag"))
    if mode == "degraded_flag":
        st.session_state["db_read_error"] = True
        render_performance_tab(
            auth_context=mgr,
            db_degraded=True,
            as_of_date=date.fromisoformat(today_iso),
        )
        return

    if mode == "secret_dsn_crash":
        st.session_state["db_read_error"] = False

        def _exploding_runner(_coro: object) -> object:
            # Close unawaited coroutine cleanly before raising DB error with secret DSN
            if hasattr(_coro, "close"):
                _coro.close()
            raise RuntimeError(f"connection failed to {secret_dsn}")

        render_performance_tab(
            auth_context=mgr,
            db_degraded=False,
            as_of_date=date.fromisoformat(today_iso),
            async_runner=_exploding_runner,
        )
        return

    # Healthy recovery mode: db_read_error clears and real SQLite loads live data
    st.session_state["db_read_error"] = False
    eng = create_async_engine(db_url_arg)

    @event.listens_for(eng.sync_engine, "connect")
    def _on_connect(dbapi_connection: object, _conn_record: object) -> None:
        cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    sf = async_sessionmaker(
        bind=eng, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )

    def _run(coro: object) -> object:
        return asyncio.run(coro)  # type: ignore[arg-type]

    try:
        render_performance_tab(
            auth_context=mgr,
            db_degraded=False,
            session_factory=sf,
            as_of_date=date.fromisoformat(today_iso),
            async_runner=_run,
        )
    finally:
        asyncio.run(eng.dispose())


def test_36b_apptest_degraded_db_and_secret_dsn_recover_cleanly_on_healthy_retry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Degraded DB & secret-DSN exception render sanitized banners (0 leaks) and recover cleanly on healthy rerun."""
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "fleet.manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "987654")
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")

    secret_dsn = "postgresql://admin:SuperSecretPass99@ep-cool-123.us-west-2.aws.neon.tech/neondb"
    db_url = _setup_apptest_db(tmp_path, "apptest_36b_recovery.db")
    at = AppTest.from_function(
        _run_degraded_recovery_apptest_script,
        kwargs={
            "db_url_arg": db_url,
            "today_iso": _TODAY.isoformat(),
            "secret_dsn": secret_dsn,
        },
    )

    # Phase 1: db_read_error=True -> sanitized degraded banner, zero exceptions
    at.session_state["_test_db_mode"] = "degraded_flag"
    at.run(timeout=20)
    assert list(at.exception) == []
    assert any("degraded" in w.value.lower() for w in at.warning)

    # Phase 2: transient DB error carrying secret DSN -> sanitized warning, ZERO DSN/password leaks
    at.session_state["_test_db_mode"] = "secret_dsn_crash"
    at.run(timeout=20)
    assert list(at.exception) == []
    assert any(
        "temporarily unavailable" in w.value.lower()
        or "unable to load" in w.value.lower()
        for w in at.warning
    )
    all_ui_text = "\n".join(
        [
            *(w.value for w in at.warning),
            *(e.value for e in at.error),
            *(i.value for i in at.info),
            *(m.value for m in at.markdown),
        ]
    )
    assert "SuperSecretPass99" not in all_ui_text
    assert "postgresql://" not in all_ui_text
    assert "neon.tech" not in all_ui_text

    # Phase 3: Healthy retry -> db_read_error cleared, zero degraded warnings, real SQLite data renders
    at.session_state["_test_db_mode"] = "healthy"
    at.run(timeout=20)
    assert list(at.exception) == []
    assert at.session_state.get("db_read_error") is False
    assert not any("degraded" in w.value.lower() for w in at.warning)
    assert any("Hub Performance Overview" in s.value for s in at.subheader)
    assert len(at.dataframe) >= 1
    df_text = at.dataframe[0].value.to_string()
    assert "Alex" in df_text
    assert "Blake" in df_text


def _run_driver_sidebar_purge_apptest_script() -> None:
    from datetime import date

    import streamlit as st

    from src.auth import (
        SESSION_PASSCODE_VERIFIED_KEY,
        SESSION_PASSCODE_VERSION_KEY,
        _is_manager_authenticated,
        purge_manager_performance_session_keys,
        purge_manager_ranking_session_keys,
    )
    from src.models import (
        CycleDateConfig,
        DriverProfile,
        ScheduleResult,
        SolverConfig,
        SystemConstraintParams,
        VehicleSpec,
    )
    from src.ui.sidebar import render_sidebar

    if SESSION_PASSCODE_VERIFIED_KEY not in st.session_state:
        st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
        st.session_state[SESSION_PASSCODE_VERSION_KEY] = 2
    if "cycle_dates" not in st.session_state:
        cd = CycleDateConfig(week1_start=date(2026, 12, 13), cycle_length_days=14)
        fleet = [
            VehicleSpec(
                vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1
            )
        ]
        drivers = [
            DriverProfile(
                name="Alex",
                shift_type="Morning",
                status="Active",
                avail_days_per_wk=7,
                min_wkly=3,
                max_wkly=5,
                target_2wk=8,
                target_w1=4,
                target_w2=4,
                available_weekdays=[0, 1, 2, 3, 4, 5, 6],
                unavailable_days=[],
                two_person_qualified=False,
            )
        ]
        res = ScheduleResult(
            status="OPTIMAL",
            objective_value=1.0,
            solve_time_seconds=0.05,
            assignments=[],
            grid_lookup={},
            driver_lookup={},
            fleet=fleet,
            driver_profiles=drivers,
            system_params=SystemConstraintParams(),
            cycle_dates=cd,
            config=SolverConfig(),
        )
        st.session_state["cycle_dates"] = cd
        st.session_state["fleet"] = fleet
        st.session_state["drivers"] = drivers
        st.session_state["schedule_result"] = res
        st.session_state["config"] = res.config
        st.session_state["db_read_error"] = False
        st.session_state["swap_requests"] = [{"id": 1, "status": "Pending"}]

    render_sidebar(cd=st.session_state["cycle_dates"], published_blocks=[])

    if not _is_manager_authenticated():
        purge_manager_performance_session_keys()
        purge_manager_ranking_session_keys()
        if st.button("Driver Ping", key="drv_ping_btn"):
            st.session_state["drv_ping_clicks"] = (
                int(st.session_state.get("drv_ping_clicks", 0)) + 1
            )
    else:
        st.success("Manager Mode Unlocked")


def test_36b_apptest_driver_sidebar_purge_preserves_login_widgets_and_swap_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Real Streamlit 1.68.0 AppTest regression test for #411:
    Driver Mode with `render_sidebar()` + Driver performance/ranking purge:
    (a) purges planted `perf_pending_nav_target` and private performance/ranking keys,
    (b) subsequent Driver button click completes with `at.exception == []` and keeps `swap_requests`,
    (c) submitting the sidebar Manager Login form unlocks Manager Mode with zero `KeyError`.
    """
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "fleet.manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "987654")
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")

    at = AppTest.from_function(_run_driver_sidebar_purge_apptest_script)
    planted = {
        "perf_pending_nav_target": {
            "subview": "Driver Scorecards",
            "driver_key": "scheduler:blake",
        },
        "perf_active_subview": "Driver Scorecards",
        "_perf_cache": "secret",
        "perf_overview_search": "Blake",
        "scorecard_driver_key": "scheduler:blake",
        "coaching_manager_notes": "PRIVATE_COACHING_CANARY",
        "samsara_last_preview_meta": {"actor": "fleet.manager@example.com"},
        "perf_exc_custom_reason": "Detour",
        "ranking_policy_config": {"enabled": True},
    }
    for k, v in planted.items():
        at.session_state[k] = v

    # (a) Initial Driver run purges all planted performance/ranking keys with zero exceptions
    at.run(timeout=20)
    assert list(at.exception) == []
    for k in planted:
        assert k not in at.session_state, f"Driver run retained {k}"
    assert at.session_state["swap_requests"] == [{"id": 1, "status": "Pending"}]

    # (b) Subsequent Driver button click succeeds with zero KeyError / StreamlitAPIException
    at.button(key="drv_ping_btn").click().run(timeout=20)
    assert list(at.exception) == []
    assert at.session_state["drv_ping_clicks"] == 1
    assert at.session_state["swap_requests"] == [{"id": 1, "status": "Pending"}]

    # (c) Submitting the sidebar Manager Login form delivers credentials and unlocks Manager Mode
    at.sidebar.text_input(key="mgr_login_email_input").input(
        "fleet.manager@example.com"
    )
    at.sidebar.text_input(key="mgr_login_pin_input").input("987654")
    at.sidebar.button[0].click().run(timeout=20)
    assert list(at.exception) == []
    assert at.session_state[SESSION_MANAGER_EMAIL_KEY] == "fleet.manager@example.com"
    assert any("Manager Mode Unlocked" in s.value for s in at.success)


def _run_exceptions_nav_apptest_script(
    *,
    db_url_arg: str,
    today_iso: str,
) -> None:
    import asyncio
    from datetime import date

    import streamlit as st
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import (
        AsyncSession,
        async_sessionmaker,
        create_async_engine,
    )

    from src.auth import AuthContext
    from src.performance_models import DateWindow
    from src.ui import rankings_tab as rt_mod
    from src.ui.performance_tab import (
        SUBVIEW_PERFORMANCE_EXCEPTIONS,
        render_performance_tab,
        request_performance_navigation,
    )

    mgr = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    eng = create_async_engine(db_url_arg)

    @event.listens_for(eng.sync_engine, "connect")
    def _on_connect(dbapi_connection: object, _conn_record: object) -> None:
        cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    sf = async_sessionmaker(
        bind=eng, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )

    def _run(coro: object) -> object:
        return asyncio.run(coro)  # type: ignore[arg-type]

    orig_rt_run = rt_mod.run_async
    rt_mod.run_async = _run  # type: ignore[assignment]
    try:
        pending_spec = st.session_state.pop("_test_queue_exc_nav", None)
        if isinstance(pending_spec, dict):
            win_start = date.fromisoformat(str(pending_spec["window_start"]))
            win_end = date.fromisoformat(str(pending_spec["window_end"]))
            request_performance_navigation(
                st.session_state,
                subview=SUBVIEW_PERFORMANCE_EXCEPTIONS,
                driver_key=str(pending_spec["driver_key"]),
                window=DateWindow(start_date=win_start, end_date=win_end),
                source="Samsara Imports & History",
                auth_context=mgr,
            )

        render_performance_tab(
            auth_context=mgr,
            db_degraded=False,
            session_factory=sf,
            as_of_date=date.fromisoformat(today_iso),
            async_runner=_run,
        )
    finally:
        rt_mod.run_async = orig_rt_run
        asyncio.run(eng.dispose())


def test_d015_apptest_navigation_to_performance_exceptions_prefilters_driver_and_window(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Real Streamlit AppTest: navigating from Samsara Imports & History to
    Performance Exceptions pre-filters driver and window, respects subsequent manual
    changes, and re-applies cleanly on a second navigation.
    """
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "fleet.manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "987654")
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")

    db_url = _setup_apptest_db(tmp_path, "apptest_d015_exc_nav.db")
    at = AppTest.from_function(
        _run_exceptions_nav_apptest_script,
        kwargs={"db_url_arg": db_url, "today_iso": _TODAY.isoformat()},
    )
    at.session_state["perf_active_subview"] = "Samsara Imports & History"
    at.session_state["perf_exc_date_mode"] = "60 days (Rolling)"
    at.session_state["perf_exc_driver_filter"] = "__all__"
    at.run(timeout=20)
    assert list(at.exception) == []

    # 1. Navigate to Performance Exceptions for Alex with a custom window
    at.session_state["_test_queue_exc_nav"] = {
        "driver_key": "scheduler:alex",
        "window_start": "2026-12-13",
        "window_end": "2026-12-18",
    }
    at.run(timeout=20)
    assert list(at.exception) == []
    assert at.session_state["perf_active_subview"] == "Performance Exceptions"
    assert "perf_pending_nav_target" not in at.session_state
    assert at.session_state["perf_exc_date_mode"] == "Custom Range"
    assert at.session_state["perf_exc_custom_start"] == date(2026, 12, 13)
    assert at.session_state["perf_exc_custom_end"] == date(2026, 12, 18)
    assert at.session_state["perf_exc_driver_filter"] == "scheduler:alex"
    assert at.session_state["perf_exc_create_driver_key"] == "scheduler:alex"
    assert at.selectbox(key="perf_exc_driver_filter").value == "scheduler:alex"

    # 2. Manual filter change persists on plain rerun (not overwritten)
    at.selectbox(key="perf_exc_driver_filter").set_value("__all__").run(timeout=20)
    assert list(at.exception) == []
    assert at.session_state["perf_exc_driver_filter"] == "__all__"

    # 3. Re-navigating to Blake with 14-day preset window resets and applies cleanly
    at.session_state["_test_queue_exc_nav"] = {
        "driver_key": "scheduler:blake",
        "window_start": (_TODAY - timedelta(days=13)).isoformat(),
        "window_end": _TODAY.isoformat(),
    }
    at.run(timeout=20)
    assert list(at.exception) == []
    assert at.session_state["perf_exc_date_mode"] == "14 days"
    assert at.session_state["perf_exc_driver_filter"] == "scheduler:blake"
    assert at.selectbox(key="perf_exc_driver_filter").value == "scheduler:blake"
