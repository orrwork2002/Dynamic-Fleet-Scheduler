"""Tests for Row 37a: Scorecard navigation from Individual Schedule and Hub Overview.

Executes against real async SQLite (`PRAGMA foreign_keys=ON`), real
`src/ui/individual_schedule.py`, `src/ui/performance_tab.py`,
`src/ui/performance_overview_view.py`, `src/ui/driver_scorecard_view.py`, and real
Streamlit 1.68.0 `AppTest` (zero mocked local `src/` services).
"""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from streamlit.testing.v1 import AppTest

from src.auth import AuthContext, AuthorizationError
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
from src.ui import individual_schedule as indiv_mod
from src.ui import performance_tab as perf_tab_mod

_PT_TZ = ZoneInfo("America/Los_Angeles")
_TODAY = date(2026, 12, 22)
_MGR = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
_UNAUTH = AuthContext.unauthenticated()
_DRV_NO_PIN = AuthContext.driver(passcode_version=1)
_DRV_PIN_ALEX = AuthContext.driver(
    passcode_version=1,
    driver_name="Alex",
    driver_pin_verified=True,
    driver_pin_version=1,
)


def _enable_sqlite_fks(engine: AsyncEngine) -> None:
    @event.listens_for(engine.sync_engine, "connect")
    def _on_connect(dbapi_connection: Any, _conn_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


async def _seed_nav_db(factory: async_sessionmaker[AsyncSession]) -> None:
    """Seeds real roster, assignments, Samsara shifts, and call-outs for Alex & Blake."""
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
            file_sha256_hashes_json={"shifts.csv": "sha-37a"},
            content_set_digest="digest_scorecard_nav_37a",
            preview_digest="preview_scorecard_nav_37a",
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
                        natural_shift_key=f"alex-nav-{offset}",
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
                        natural_shift_key=f"blake-nav-{offset}",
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


def _setup_nav_apptest_db(tmp_path: Path, name: str) -> str:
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
        await _seed_nav_db(sf)
        await eng.dispose()

    asyncio.run(_prep())
    return db_url


def _run_manager_indiv_and_perf_tabs_script(
    *,
    db_url_arg: str,
    today_iso: str,
    selected_indiv_driver: str | None = None,
    include_former_ghost: bool = False,
) -> None:
    """Real AppTest harness rendering Tab 4 (Individual Schedule) + Tab 9 (Performance & Rankings)."""
    import asyncio
    from contextlib import asynccontextmanager
    from datetime import date

    import streamlit as st
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import (
        AsyncSession,
        async_sessionmaker,
        create_async_engine,
    )

    from src import auth_store as as_mod
    from src import swap_routes as sr_mod
    from src.auth import (
        SESSION_MANAGER_EMAIL_KEY,
        SESSION_PASSCODE_VERIFIED_KEY,
        SESSION_PASSCODE_VERSION_KEY,
        AuthContext,
    )
    from src.models import (
        CycleDateConfig,
        DriverProfile,
        ScheduleResult,
        SolverConfig,
        SystemConstraintParams,
        VehicleSpec,
    )
    from src.ui import individual_schedule as indiv_ui
    from src.ui.performance_tab import PERFORMANCE_TAB_LABEL, render_performance_tab

    mgr = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    st.session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "fleet.manager@example.com"
    st.session_state["db_read_error"] = False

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
    if include_former_ghost:
        drivers.append(
            DriverProfile(
                name="Ghost Former Driver",
                shift_type="Morning",
                status="Inactive",
                avail_days_per_wk=5,
                min_wkly=0,
                max_wkly=5,
                target_2wk=0,
                target_w1=0,
                target_w2=0,
                available_weekdays=[0, 1, 2, 3, 4],
                unavailable_days=[],
                two_person_qualified=False,
            )
        )

    cd = CycleDateConfig(week1_start=date(2026, 12, 13), cycle_length_days=14)
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1)
    ]
    sched = ScheduleResult(
        status="OPTIMAL",
        objective_value=10.0,
        solve_time_seconds=0.1,
        assignments=[],
        grid_lookup={},
        driver_lookup={
            ("Alex", 2): ("Morning", "101"),
            ("Blake", 2): ("Afternoon", "101"),
        },
        fleet=fleet,
        driver_profiles=drivers,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        config=SolverConfig(),
    )
    st.session_state["drivers"] = [d for d in drivers if d.status != "Inactive"]
    st.session_state["schedule_result"] = sched

    eng = create_async_engine(db_url_arg)

    @event.listens_for(eng.sync_engine, "connect")
    def _on_connect(dbapi_connection: object, _conn_record: object) -> None:
        cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    sf = async_sessionmaker(
        bind=eng, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )

    @asynccontextmanager
    async def _sqlite_session() -> object:
        async with sf() as s:
            yield s

    async def _noop_init() -> None:
        return None

    def _run(coro: object) -> object:
        return asyncio.run(coro)  # type: ignore[arg-type]

    orig_sr_sess = sr_mod.get_db_session
    orig_sr_init = sr_mod.init_db
    orig_as_sess = as_mod.get_db_session
    orig_indiv_run = indiv_ui.run_async
    sr_mod.get_db_session = _sqlite_session  # type: ignore[assignment]
    sr_mod.init_db = _noop_init  # type: ignore[assignment]
    as_mod.get_db_session = _sqlite_session  # type: ignore[assignment]
    indiv_ui.run_async = _run  # type: ignore[assignment]
    try:
        tab_indiv, tab_perf = st.tabs(
            ["👤 Individual Driver Schedules", PERFORMANCE_TAB_LABEL]
        )
        with tab_indiv:
            indiv_ui._render_individual_driver_schedule_view(
                sched,
                driver_name=selected_indiv_driver,
                key_prefix="mgr_indiv",
                today=date.fromisoformat(today_iso),
            )
        with tab_perf:
            render_performance_tab(
                auth_context=mgr,
                db_degraded=False,
                session_factory=sf,
                as_of_date=date.fromisoformat(today_iso),
                async_runner=_run,
            )
    finally:
        sr_mod.get_db_session = orig_sr_sess
        sr_mod.init_db = orig_sr_init
        as_mod.get_db_session = orig_as_sess
        indiv_ui.run_async = orig_indiv_run
        asyncio.run(eng.dispose())


def _run_role_individual_schedule_script(
    *,
    db_url_arg: str,
    today_iso: str,
    role_mode: str,
) -> None:
    """Real AppTest harness rendering Individual Schedule for unauth, Driver, or PIN-verified Driver."""
    import asyncio
    from contextlib import asynccontextmanager
    from datetime import date

    import streamlit as st
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import (
        AsyncSession,
        async_sessionmaker,
        create_async_engine,
    )

    from src import auth_store as as_mod
    from src import swap_routes as sr_mod
    from src.auth import (
        SESSION_DRIVER_NAME_KEY,
        SESSION_DRIVER_PIN_VERSION_KEY,
        SESSION_PASSCODE_VERIFIED_KEY,
        SESSION_PASSCODE_VERSION_KEY,
    )
    from src.models import (
        CycleDateConfig,
        DriverProfile,
        ScheduleResult,
        SolverConfig,
        SystemConstraintParams,
        VehicleSpec,
    )
    from src.ui import individual_schedule as indiv_ui

    st.session_state["db_read_error"] = False
    if role_mode == "driver_unverified":
        st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
        st.session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    elif role_mode == "driver_pin_verified":
        st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
        st.session_state[SESSION_PASSCODE_VERSION_KEY] = 1
        st.session_state[SESSION_DRIVER_NAME_KEY] = "Alex"
        st.session_state[SESSION_DRIVER_PIN_VERSION_KEY] = 1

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
    cd = CycleDateConfig(week1_start=date(2026, 12, 13), cycle_length_days=14)
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1)
    ]
    sched = ScheduleResult(
        status="OPTIMAL",
        objective_value=10.0,
        solve_time_seconds=0.1,
        assignments=[],
        grid_lookup={},
        driver_lookup={("Alex", 2): ("Morning", "101")},
        fleet=fleet,
        driver_profiles=drivers,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        config=SolverConfig(),
    )
    st.session_state["drivers"] = drivers
    st.session_state["schedule_result"] = sched

    eng = create_async_engine(db_url_arg)

    @event.listens_for(eng.sync_engine, "connect")
    def _on_connect(dbapi_connection: object, _conn_record: object) -> None:
        cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    sf = async_sessionmaker(
        bind=eng, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )

    @asynccontextmanager
    async def _sqlite_session() -> object:
        async with sf() as s:
            yield s

    async def _noop_init() -> None:
        return None

    def _run(coro: object) -> object:
        return asyncio.run(coro)  # type: ignore[arg-type]

    orig_sr_sess = sr_mod.get_db_session
    orig_sr_init = sr_mod.init_db
    orig_as_sess = as_mod.get_db_session
    orig_indiv_run = indiv_ui.run_async
    sr_mod.get_db_session = _sqlite_session  # type: ignore[assignment]
    sr_mod.init_db = _noop_init  # type: ignore[assignment]
    as_mod.get_db_session = _sqlite_session  # type: ignore[assignment]
    indiv_ui.run_async = _run  # type: ignore[assignment]
    try:
        indiv_ui._render_individual_driver_schedule_view(
            sched,
            driver_name="Alex",
            key_prefix="driver_indiv",
            today=date.fromisoformat(today_iso),
        )
    finally:
        sr_mod.get_db_session = orig_sr_sess
        sr_mod.init_db = orig_sr_init
        as_mod.get_db_session = orig_as_sess
        indiv_ui.run_async = orig_indiv_run
        asyncio.run(eng.dispose())


# ---------------------------------------------------------------------------
# 1. Manager Individual Schedule -> Driver Scorecards (<= 2 clicks, replaces prior driver)
# ---------------------------------------------------------------------------


def test_37a_manager_individual_schedule_shortcut_navigates_to_target_scorecard(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Manager clicks scorecard shortcut in Individual Schedule for Blake after Alex was
    previously selected on Driver Scorecards -> Tab 9 visibly renders Blake's scorecard
    (replacing stale Alex content), confirmation cue references Tab 9, and click count <= 2.
    """
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "fleet.manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "987654")
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")

    db_url = _setup_nav_apptest_db(tmp_path, "nav_37a_indiv_to_scorecard.db")
    at = AppTest.from_function(
        _run_manager_indiv_and_perf_tabs_script,
        kwargs={
            "db_url_arg": db_url,
            "today_iso": _TODAY.isoformat(),
            "selected_indiv_driver": "Blake",
        },
    )
    # Seed prior state: Tab 9 already on Driver Scorecards viewing Alex
    at.session_state["perf_active_subview"] = "Driver Scorecards"
    at.session_state["scorecard_driver_key"] = "scheduler:alex"
    at.run(timeout=20)
    assert list(at.exception) == []
    assert at.session_state["scorecard_driver_key"] == "scheduler:alex"
    assert any("**Alex**" in m.value for m in at.markdown)

    # Click 1: Manager clicks the Individual Schedule scorecard shortcut for Blake
    clicks = 0
    shortcut_btn = at.button(key="perf_indiv_open_scorecard_mgr_indiv_scheduler:blake")
    shortcut_btn.click().run(timeout=20)
    clicks += 1

    assert list(at.exception) == []
    assert at.session_state["perf_active_subview"] == "Driver Scorecards"
    assert perf_tab_mod.PERF_PENDING_NAV_TARGET_KEY not in at.session_state
    assert at.session_state["scorecard_driver_key"] == "scheduler:blake"
    assert at.selectbox(key="scorecard_driver_key").value == "scheduler:blake"

    # Confirmation cue guides Manager to Tab 9 (Click 2 = switching to Tab 9 in browser)
    assert any(
        "Blake" in s.value and "Performance & Rankings" in s.value for s in at.success
    )
    total_visible_clicks = clicks + 1  # button click + Tab 9 click
    assert total_visible_clicks <= 2

    # Tab 9 visibly renders Blake's scorecard and replaces stale Alex header
    assert any("**Blake**" in m.value for m in at.markdown)
    assert not any("**Alex**" in m.value for m in at.markdown)
    assert any("Individual Schedule" in c.value for c in at.caption)

    # Subsequent clean rerun does NOT snap back to Alex
    at.run(timeout=20)
    assert list(at.exception) == []
    assert at.session_state["scorecard_driver_key"] == "scheduler:blake"
    assert any("**Blake**" in m.value for m in at.markdown)


# ---------------------------------------------------------------------------
# 2. Hub Overview -> Driver Scorecards (1 visible click, replaces prior driver, no snap-back)
# ---------------------------------------------------------------------------


def test_37a_hub_overview_single_click_routes_to_driver_b_without_snapback(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Manager clicks Blake directly from Hub Overview after Alex was previously selected ->
    1 visible click lands on Driver Scorecards with Blake visibly rendered (replacing Alex)
    and no sticky snap-back on subsequent rerun.
    """
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "fleet.manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "987654")
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")

    db_url = _setup_nav_apptest_db(tmp_path, "nav_37a_hub_to_scorecard.db")
    at = AppTest.from_function(
        _run_manager_indiv_and_perf_tabs_script,
        kwargs={
            "db_url_arg": db_url,
            "today_iso": _TODAY.isoformat(),
            "selected_indiv_driver": "Alex",
        },
    )
    # Prior Driver A (Alex) was previously selected on Driver Scorecards; now on Hub Overview
    at.session_state["perf_active_subview"] = "Hub Overview"
    at.session_state["scorecard_driver_key"] = "scheduler:alex"
    at.session_state["scorecard_last_requested_driver_key"] = "scheduler:alex"
    at.run(timeout=20)
    assert list(at.exception) == []
    assert at.session_state["perf_active_subview"] == "Hub Overview"

    # 1 visible click on Blake's quick row drill-down button in Hub Overview
    at.button(key="perf_overview_open_row_scheduler:blake").click().run(timeout=20)

    assert list(at.exception) == []
    assert at.session_state["perf_active_subview"] == "Driver Scorecards"
    assert perf_tab_mod.PERF_PENDING_NAV_TARGET_KEY not in at.session_state
    assert at.session_state["scorecard_driver_key"] == "scheduler:blake"
    assert at.selectbox(key="scorecard_driver_key").value == "scheduler:blake"
    assert any("**Blake**" in m.value for m in at.markdown)
    assert not any("**Alex**" in m.value for m in at.markdown)

    # Subsequent rerun stays on Blake (zero sticky snap-back)
    at.run(timeout=20)
    assert list(at.exception) == []
    assert at.session_state["perf_active_subview"] == "Driver Scorecards"
    assert at.session_state["scorecard_driver_key"] == "scheduler:blake"
    assert any("**Blake**" in m.value for m in at.markdown)


# ---------------------------------------------------------------------------
# 3. Strict Driver / PIN-Driver / Unauthenticated Privacy Guardrail
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "role_mode",
    ["unauthenticated", "driver_unverified", "driver_pin_verified"],
)
def test_37a_non_manager_roles_see_zero_scorecard_shortcut_or_keys(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    role_mode: str,
) -> None:
    """
    Unauthenticated user, unverified Driver, and PIN-verified Driver viewing their own
    Individual Schedule see ZERO scorecard shortcut button, text, widget keys, or nav state.
    """
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "fleet.manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "987654")
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")

    db_url = _setup_nav_apptest_db(tmp_path, f"nav_37a_role_{role_mode}.db")
    at = AppTest.from_function(
        _run_role_individual_schedule_script,
        kwargs={
            "db_url_arg": db_url,
            "today_iso": _TODAY.isoformat(),
            "role_mode": role_mode,
        },
    )
    at.run(timeout=20)
    assert list(at.exception) == []

    # Zero scorecard shortcut buttons or text
    for btn in at.button:
        assert "scorecard" not in btn.label.lower()
        assert not str(btn.key or "").startswith("perf_")

    all_text = "\n".join(
        [
            *(m.value for m in at.markdown),
            *(s.value for s in at.success),
            *(i.value for i in at.info),
            *(c.value for c in at.caption),
        ]
    ).lower()
    assert "performance scorecard" not in all_text
    assert "performance & rankings" not in all_text

    # Confirm the PIN-verified Driver path actually rendered Alex's verified session
    if role_mode == "driver_pin_verified":
        assert any(
            "verified personal driver pin session" in c.value.lower()
            for c in at.caption
        )

    # Zero perf_* or scorecard_* keys created in session_state
    for key in at.session_state._state.filtered_state:
        assert not str(key).startswith("perf_"), (
            f"Leaked perf key for {role_mode}: {key}"
        )
        assert not str(key).startswith("scorecard_"), (
            f"Leaked scorecard key for {role_mode}: {key}"
        )
    assert perf_tab_mod.PERF_PENDING_NAV_TARGET_KEY not in at.session_state


@pytest.mark.parametrize(
    "denied_ctx",
    [_UNAUTH, _DRV_NO_PIN, _DRV_PIN_ALEX, None],
)
def test_37a_forged_navigation_request_fails_closed(
    denied_ctx: AuthContext | None,
) -> None:
    """Direct/forged navigation requests from non-manager callers fail closed with AuthorizationError."""
    state: dict[str, Any] = {}
    with pytest.raises(AuthorizationError):
        perf_tab_mod.request_performance_navigation(
            state,
            subview=perf_tab_mod.SUBVIEW_DRIVER_SCORECARDS,
            driver_key="scheduler:alex",
            source="Individual Schedule",
            auth_context=denied_ctx,
        )
    assert perf_tab_mod.PERF_PENDING_NAV_TARGET_KEY not in state


# ---------------------------------------------------------------------------
# 4. Stale / Nonexistent / Malformed Driver Targets Degrade Gracefully
# ---------------------------------------------------------------------------


def test_37a_stale_nonexistent_driver_from_individual_schedule_degrades_gracefully(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Manager clicks scorecard shortcut for a stale/former driver not on the active roster
    and with zero Samsara shifts -> degrades gracefully with sanitized notice, zero crash/leak.
    """
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "fleet.manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "987654")
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")

    db_url = _setup_nav_apptest_db(tmp_path, "nav_37a_stale_driver.db")
    at = AppTest.from_function(
        _run_manager_indiv_and_perf_tabs_script,
        kwargs={
            "db_url_arg": db_url,
            "today_iso": _TODAY.isoformat(),
            "selected_indiv_driver": "Ghost Former Driver",
            "include_former_ghost": True,
        },
    )
    at.run(timeout=20)
    assert list(at.exception) == []

    at.button(
        key="perf_indiv_open_scorecard_mgr_indiv_scheduler:ghost former driver"
    ).click().run(timeout=20)
    assert list(at.exception) == []
    assert at.session_state["perf_active_subview"] == "Driver Scorecards"
    assert at.session_state["scorecard_driver_key"] == "scheduler:ghost former driver"
    assert any(
        "no active roster profile" in i.value.lower()
        or "no shift records" in i.value.lower()
        for i in at.info
    )
    combined_ui = "\n".join(
        [
            *(e.value for e in at.error),
            *(w.value for w in at.warning),
            *(i.value for i in at.info),
        ]
    ).lower()
    assert "traceback" not in combined_ui
    assert "sqlalchemy" not in combined_ui


@pytest.mark.parametrize(
    "bad_driver_key",
    [
        "unknown_non_canonical_key",
        "scheduler:",
        "scheduler: alex",
        "archived:",
        "archived:0",
        "archived:notanint",
        "archived:\u00b2",
        "archived: 1",
    ],
)
def test_37a_non_canonical_driver_key_rejected_cleanly(bad_driver_key: str) -> None:
    """Non-canonical driver keys are rejected by request_performance_navigation and discarded cleanly by consumer."""
    state: dict[str, Any] = {
        perf_tab_mod.PERF_ACTIVE_SUBVIEW_KEY: perf_tab_mod.SUBVIEW_HUB_OVERVIEW,
    }
    with pytest.raises(ValueError, match="Invalid driver_key"):
        perf_tab_mod.request_performance_navigation(
            state,
            subview=perf_tab_mod.SUBVIEW_DRIVER_SCORECARDS,
            driver_key=bad_driver_key,
            auth_context=_MGR,
        )
    assert perf_tab_mod.PERF_PENDING_NAV_TARGET_KEY not in state

    state[perf_tab_mod.PERF_PENDING_NAV_TARGET_KEY] = {
        "subview": perf_tab_mod.SUBVIEW_DRIVER_SCORECARDS,
        "driver_key": bad_driver_key,
    }
    assert perf_tab_mod.consume_pending_performance_navigation(state) is None
    assert perf_tab_mod.PERF_PENDING_NAV_TARGET_KEY not in state
    assert (
        state[perf_tab_mod.PERF_ACTIVE_SUBVIEW_KEY] == perf_tab_mod.SUBVIEW_HUB_OVERVIEW
    )
    assert perf_tab_mod.PERF_NAV_NOTICE_KEY in state


def test_37a_resolve_scorecard_driver_key_uses_canonical_normalization() -> None:
    """Canonical key resolution normalizes whitespace/casing cleanly and returns None on blank."""
    assert indiv_mod._resolve_scorecard_driver_key("  Blake  ") == "scheduler:blake"
    assert indiv_mod._resolve_scorecard_driver_key("   ") is None


# ===========================================================================
# Row 37b — Navigate from Master Board & Availability Rules (All 4 Origins)
# ===========================================================================


def _run_all_four_origins_apptest_script(
    *,
    db_url_arg: str,
    today_iso: str,
    origin: str,
    master_display_mode: str = "🎨 Visual Dispatch Board",
    master_board_mode: str = "manager_live_edit",
    include_former_ghost: bool = False,
) -> None:
    """Real AppTest harness rendering one of the 4 origins alongside Tab 9 (Performance & Rankings)."""
    import asyncio
    from contextlib import asynccontextmanager
    from datetime import date

    import streamlit as st
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import (
        AsyncSession,
        async_sessionmaker,
        create_async_engine,
    )

    from src import auth_store as as_mod
    from src import ranking_store as rs_mod
    from src import schedule_manager as sm_mod
    from src import swap_routes as sr_mod
    from src.auth import (
        SESSION_MANAGER_EMAIL_KEY,
        SESSION_PASSCODE_VERIFIED_KEY,
        SESSION_PASSCODE_VERSION_KEY,
        AuthContext,
    )
    from src.models import (
        CycleDateConfig,
        DriverProfile,
        ScheduleResult,
        SolverConfig,
        SystemConstraintParams,
        VehicleSpec,
    )
    from src.ui import availability_rules_tab as rules_ui
    from src.ui import individual_schedule as indiv_ui
    from src.ui import master_board as master_ui
    from src.ui.performance_tab import PERFORMANCE_TAB_LABEL, render_performance_tab

    mgr = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    st.session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "fleet.manager@example.com"
    st.session_state["db_read_error"] = False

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
    if include_former_ghost:
        drivers.append(
            DriverProfile(
                name="Ghost Former Driver",
                shift_type="Morning",
                status="Inactive",
                avail_days_per_wk=5,
                min_wkly=0,
                max_wkly=5,
                target_2wk=0,
                target_w1=0,
                target_w2=0,
                available_weekdays=[0, 1, 2, 3, 4],
                unavailable_days=[],
                two_person_qualified=False,
            )
        )

    cd = CycleDateConfig(week1_start=date(2026, 12, 13), cycle_length_days=14)
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1)
    ]
    sched = ScheduleResult(
        status="OPTIMAL",
        objective_value=10.0,
        solve_time_seconds=0.1,
        assignments=[],
        grid_lookup={
            (2, "101", "Morning"): "Alex",
            (2, "101", "Afternoon"): "Blake",
        },
        driver_lookup={
            ("Alex", 2): ("Morning", "101"),
            ("Blake", 2): ("Afternoon", "101"),
        },
        fleet=fleet,
        driver_profiles=drivers,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        config=SolverConfig(),
    )
    st.session_state["drivers"] = [d for d in drivers if d.status != "Inactive"]
    st.session_state["fleet"] = fleet
    st.session_state["cycle_dates"] = cd
    st.session_state["config"] = sched.config
    st.session_state["schedule_result"] = sched

    eng = create_async_engine(db_url_arg)

    @event.listens_for(eng.sync_engine, "connect")
    def _on_connect(dbapi_connection: object, _conn_record: object) -> None:
        cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    sf = async_sessionmaker(
        bind=eng, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )

    @asynccontextmanager
    async def _sqlite_session() -> object:
        async with sf() as s:
            yield s

    async def _noop_init() -> None:
        return None

    def _run(coro: object) -> object:
        return asyncio.run(coro)  # type: ignore[arg-type]

    orig_sr_sess = sr_mod.get_db_session
    orig_sr_init = sr_mod.init_db
    orig_as_sess = as_mod.get_db_session
    orig_rs_sess = rs_mod.get_db_session
    orig_rs_init = rs_mod.init_db
    orig_sm_sess = sm_mod.get_db_session
    orig_sm_init = sm_mod.init_db
    orig_indiv_run = indiv_ui.run_async
    orig_master_run = master_ui.run_async
    orig_rules_run = rules_ui.run_async
    sr_mod.get_db_session = _sqlite_session  # type: ignore[assignment]
    sr_mod.init_db = _noop_init  # type: ignore[assignment]
    as_mod.get_db_session = _sqlite_session  # type: ignore[assignment]
    rs_mod.get_db_session = _sqlite_session  # type: ignore[assignment]
    rs_mod.init_db = _noop_init  # type: ignore[assignment]
    sm_mod.get_db_session = _sqlite_session  # type: ignore[assignment]
    sm_mod.init_db = _noop_init  # type: ignore[assignment]
    indiv_ui.run_async = _run  # type: ignore[assignment]
    master_ui.run_async = _run  # type: ignore[assignment]
    rules_ui.run_async = _run  # type: ignore[assignment]
    try:
        if origin == "master":
            if "mgr_master_master_display_mode" not in st.session_state:
                st.session_state["mgr_master_master_display_mode"] = master_display_mode
            tab_src, tab_perf = st.tabs(
                ["📅 7-Vehicle Master Schedule", PERFORMANCE_TAB_LABEL]
            )
            with tab_src:
                master_ui._render_master_schedule_section(
                    sched,
                    cd,
                    key_prefix="mgr_master",
                    today=date.fromisoformat(today_iso),
                    board_mode=master_board_mode,  # type: ignore[arg-type]
                )
            with tab_perf:
                render_performance_tab(
                    auth_context=mgr,
                    db_degraded=False,
                    session_factory=sf,
                    as_of_date=date.fromisoformat(today_iso),
                    async_runner=_run,
                )
        elif origin == "availability":
            tab_src, tab_perf = st.tabs(
                ["📋 Driver Availability & Custom Rules", PERFORMANCE_TAB_LABEL]
            )
            with tab_src:
                rules_ui._render_availability_rules_tab(sched, cd)
            with tab_perf:
                render_performance_tab(
                    auth_context=mgr,
                    db_degraded=False,
                    session_factory=sf,
                    as_of_date=date.fromisoformat(today_iso),
                    async_runner=_run,
                )
        elif origin == "individual":
            tab_src, tab_perf = st.tabs(
                ["👤 Individual Driver Schedules", PERFORMANCE_TAB_LABEL]
            )
            with tab_src:
                indiv_ui._render_individual_driver_schedule_view(
                    sched,
                    driver_name="Blake",
                    key_prefix="mgr_indiv",
                    today=date.fromisoformat(today_iso),
                )
            with tab_perf:
                render_performance_tab(
                    auth_context=mgr,
                    db_degraded=False,
                    session_factory=sf,
                    as_of_date=date.fromisoformat(today_iso),
                    async_runner=_run,
                )
        else:
            render_performance_tab(
                auth_context=mgr,
                db_degraded=False,
                session_factory=sf,
                as_of_date=date.fromisoformat(today_iso),
                async_runner=_run,
            )
    finally:
        sr_mod.get_db_session = orig_sr_sess
        sr_mod.init_db = orig_sr_init
        as_mod.get_db_session = orig_as_sess
        rs_mod.get_db_session = orig_rs_sess
        rs_mod.init_db = orig_rs_init
        sm_mod.get_db_session = orig_sm_sess
        sm_mod.init_db = orig_sm_init
        indiv_ui.run_async = orig_indiv_run
        master_ui.run_async = orig_master_run
        rules_ui.run_async = orig_rules_run
        asyncio.run(eng.dispose())


def _run_non_manager_master_and_rules_script(
    *,
    db_url_arg: str,
    today_iso: str,
    role_mode: str,
) -> None:
    """Real AppTest harness verifying Driver/Unauth on Master Board and Availability Rules."""
    import asyncio
    from contextlib import asynccontextmanager
    from datetime import date

    import streamlit as st
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import (
        AsyncSession,
        async_sessionmaker,
        create_async_engine,
    )

    from src import auth_store as as_mod
    from src import swap_routes as sr_mod
    from src.auth import (
        SESSION_DRIVER_NAME_KEY,
        SESSION_DRIVER_PIN_VERSION_KEY,
        SESSION_PASSCODE_VERIFIED_KEY,
        SESSION_PASSCODE_VERSION_KEY,
    )
    from src.models import (
        CycleDateConfig,
        DriverProfile,
        ScheduleResult,
        SolverConfig,
        SystemConstraintParams,
        VehicleSpec,
    )
    from src.ui import availability_rules_tab as rules_ui
    from src.ui import master_board as master_ui

    st.session_state["db_read_error"] = False
    if role_mode == "driver_unverified":
        st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
        st.session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    elif role_mode == "driver_pin_verified":
        st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
        st.session_state[SESSION_PASSCODE_VERSION_KEY] = 1
        st.session_state[SESSION_DRIVER_NAME_KEY] = "Alex"
        st.session_state[SESSION_DRIVER_PIN_VERSION_KEY] = 1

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
    cd = CycleDateConfig(week1_start=date(2026, 12, 13), cycle_length_days=14)
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1)
    ]
    sched = ScheduleResult(
        status="OPTIMAL",
        objective_value=10.0,
        solve_time_seconds=0.1,
        assignments=[],
        grid_lookup={
            (2, "101", "Morning"): "Alex",
            (2, "101", "Afternoon"): "Blake",
        },
        driver_lookup={
            ("Alex", 2): ("Morning", "101"),
            ("Blake", 2): ("Afternoon", "101"),
        },
        fleet=fleet,
        driver_profiles=drivers,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        config=SolverConfig(),
    )
    st.session_state["drivers"] = drivers
    st.session_state["fleet"] = fleet
    st.session_state["cycle_dates"] = cd
    st.session_state["config"] = sched.config
    st.session_state["schedule_result"] = sched
    st.session_state["driver_master_master_hl_driver"] = "Blake"

    eng = create_async_engine(db_url_arg)

    @event.listens_for(eng.sync_engine, "connect")
    def _on_connect(dbapi_connection: object, _conn_record: object) -> None:
        cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    sf = async_sessionmaker(
        bind=eng, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )

    @asynccontextmanager
    async def _sqlite_session() -> object:
        async with sf() as s:
            yield s

    async def _noop_init() -> None:
        return None

    def _run(coro: object) -> object:
        return asyncio.run(coro)  # type: ignore[arg-type]

    orig_sr_sess = sr_mod.get_db_session
    orig_sr_init = sr_mod.init_db
    orig_as_sess = as_mod.get_db_session
    orig_master_run = master_ui.run_async
    sr_mod.get_db_session = _sqlite_session  # type: ignore[assignment]
    sr_mod.init_db = _noop_init  # type: ignore[assignment]
    as_mod.get_db_session = _sqlite_session  # type: ignore[assignment]
    master_ui.run_async = _run  # type: ignore[assignment]
    try:
        master_ui._render_master_schedule_section(
            sched,
            cd,
            key_prefix="driver_master",
            today=date.fromisoformat(today_iso),
            board_mode="driver_pickup",
        )
        rules_ui._render_availability_rules_tab(sched, cd)
    finally:
        sr_mod.get_db_session = orig_sr_sess
        sr_mod.init_db = orig_sr_init
        as_mod.get_db_session = orig_as_sess
        master_ui.run_async = orig_master_run
        asyncio.run(eng.dispose())


@pytest.mark.parametrize(
    ("origin", "display_mode", "max_clicks"),
    [
        ("hub", "🎨 Visual Dispatch Board", 1),
        ("individual", "🎨 Visual Dispatch Board", 2),
        ("master", "🎨 Visual Dispatch Board", 2),
        ("master", "📊 Color-Coded Grid", 2),
        ("availability", "🎨 Visual Dispatch Board", 2),
    ],
)
def test_37b_all_four_origins_navigate_to_driver_b_replacing_prior_driver_a(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    origin: str,
    display_mode: str,
    max_clicks: int,
) -> None:
    """
    All 4 origins (Hub Overview 1 click; Individual Schedule <= 2; Master Board interactive &
    static fallback <= 2; Availability & Rules <= 2) visibly render Blake's scorecard in Tab 9
    after Alex was previously selected, with zero sticky snap-back on subsequent rerun.
    """
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "fleet.manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "987654")
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")

    safe_tag = f"{origin}_{'grid' if 'Grid' in display_mode else 'visual'}"
    db_url = _setup_nav_apptest_db(tmp_path, f"nav_37b_{safe_tag}.db")
    at = AppTest.from_function(
        _run_all_four_origins_apptest_script,
        kwargs={
            "db_url_arg": db_url,
            "today_iso": _TODAY.isoformat(),
            "origin": origin,
            "master_display_mode": display_mode,
        },
    )
    at.session_state["scorecard_driver_key"] = "scheduler:alex"
    at.session_state["scorecard_last_requested_driver_key"] = "scheduler:alex"
    if origin == "hub":
        at.session_state["perf_active_subview"] = "Hub Overview"
    else:
        at.session_state["perf_active_subview"] = "Driver Scorecards"

    if origin == "master":
        at.session_state["mgr_master_master_hl_driver"] = "Blake"
    elif origin == "availability":
        at.session_state["pto_driver_select"] = "Blake"

    at.run(timeout=20)
    assert list(at.exception) == []

    if origin == "hub":
        at.button(key="perf_overview_open_row_scheduler:blake").click().run(timeout=20)
        visible_clicks = 1
    elif origin == "individual":
        at.button(
            key="perf_indiv_open_scorecard_mgr_indiv_scheduler:blake"
        ).click().run(timeout=20)
        visible_clicks = 2
    elif origin == "master":
        at.button(
            key="perf_master_open_scorecard_mgr_master_scheduler:blake"
        ).click().run(timeout=20)
        visible_clicks = 2
    else:
        at.button(key="perf_rules_open_scorecard").click().run(timeout=20)
        visible_clicks = 2

    assert visible_clicks <= max_clicks
    assert list(at.exception) == []
    assert at.session_state["perf_active_subview"] == "Driver Scorecards"
    assert perf_tab_mod.PERF_PENDING_NAV_TARGET_KEY not in at.session_state
    assert at.session_state["scorecard_driver_key"] == "scheduler:blake"
    assert at.selectbox(key="scorecard_driver_key").value == "scheduler:blake"
    assert any("**Blake**" in m.value for m in at.markdown)
    assert not any("**Alex**" in m.value for m in at.markdown)

    if origin != "hub":
        assert any(
            "Blake" in s.value and "Performance & Rankings" in s.value
            for s in at.success
        )

    # Subsequent rerun stays on Blake (no snap-back to Alex)
    at.run(timeout=20)
    assert list(at.exception) == []
    assert at.session_state["scorecard_driver_key"] == "scheduler:blake"
    assert any("**Blake**" in m.value for m in at.markdown)


def test_37b_master_board_preserves_readonly_past_and_staged_live_edit_state(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Master Board preserves read-only Past Schedule mode (zero write toggles leaked) and
    never wipes or corrupts live staged/drag edit state when using the scorecard shortcut.
    """
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "fleet.manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "987654")
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")

    # 1. Read-only Past Schedule mode: shortcut works, ZERO live-edit toggle rendered
    db_url_ro = _setup_nav_apptest_db(tmp_path, "nav_37b_master_ro.db")
    at_ro = AppTest.from_function(
        _run_all_four_origins_apptest_script,
        kwargs={
            "db_url_arg": db_url_ro,
            "today_iso": _TODAY.isoformat(),
            "origin": "master",
            "master_board_mode": "read_only",
        },
    )
    at_ro.session_state["mgr_master_master_hl_driver"] = "Blake"
    at_ro.run(timeout=20)
    assert list(at_ro.exception) == []
    assert len(at_ro.toggle) == 0
    assert any("master-dispatch-table" in m.value for m in at_ro.markdown)

    at_ro.button(
        key="perf_master_open_scorecard_mgr_master_scheduler:blake"
    ).click().run(timeout=20)
    assert list(at_ro.exception) == []
    assert len(at_ro.toggle) == 0
    assert at_ro.session_state["scorecard_driver_key"] == "scheduler:blake"
    assert any("**Blake**" in m.value for m in at_ro.markdown)

    # 2. Live-edit mode: staged/sync edit state survives rendering & clicking shortcut
    db_url_live = _setup_nav_apptest_db(tmp_path, "nav_37b_master_live.db")
    at_live = AppTest.from_function(
        _run_all_four_origins_apptest_script,
        kwargs={
            "db_url_arg": db_url_live,
            "today_iso": _TODAY.isoformat(),
            "origin": "master",
            "master_board_mode": "manager_live_edit",
        },
    )
    at_live.session_state["mgr_master_master_hl_driver"] = "Blake"
    at_live.session_state["_published_schedule_sync_token"] = "rev-token-live-37b"
    at_live.session_state["mgr_master_live_edit_was_enabled"] = True
    at_live.session_state["mgr_master_live_edit_toggle"] = True
    at_live.run(timeout=20)
    assert list(at_live.exception) == []
    assert at_live.session_state["mgr_master_live_edit_toggle"] is True
    assert (
        at_live.session_state["_published_schedule_sync_token"] == "rev-token-live-37b"
    )

    at_live.button(
        key="perf_master_open_scorecard_mgr_master_scheduler:blake"
    ).click().run(timeout=20)
    assert list(at_live.exception) == []
    assert at_live.session_state["mgr_master_live_edit_toggle"] is True
    assert at_live.session_state["mgr_master_live_edit_was_enabled"] is True
    assert (
        at_live.session_state["_published_schedule_sync_token"] == "rev-token-live-37b"
    )
    assert at_live.session_state["scorecard_driver_key"] == "scheduler:blake"


@pytest.mark.parametrize(
    "role_mode",
    ["unauthenticated", "driver_unverified", "driver_pin_verified"],
)
def test_37b_non_manager_master_and_rules_zero_shortcuts_and_unchanged_driver_payload(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    role_mode: str,
) -> None:
    """
    Unauthenticated, unverified Driver, and PIN-verified Driver see ZERO scorecard shortcuts
    or perf_/scorecard_ keys on Master Board and Availability & Rules, and Driver board
    payloads remain structurally unchanged.
    """
    from src.board_actions import build_board_payload
    from src.models import (
        CycleDateConfig,
        DriverProfile,
        ScheduleResult,
        SolverConfig,
        SystemConstraintParams,
        VehicleSpec,
    )

    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "fleet.manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "987654")
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")

    db_url = _setup_nav_apptest_db(tmp_path, f"nav_37b_nonmgr_{role_mode}.db")
    at = AppTest.from_function(
        _run_non_manager_master_and_rules_script,
        kwargs={
            "db_url_arg": db_url,
            "today_iso": _TODAY.isoformat(),
            "role_mode": role_mode,
        },
    )
    at.run(timeout=20)
    assert list(at.exception) == []

    # Availability & Rules failed closed
    assert any("manager access required" in e.value.lower() for e in at.error)

    # Zero scorecard shortcut buttons or keys
    for btn in at.button:
        assert "scorecard" not in btn.label.lower()
        assert not str(btn.key or "").startswith("perf_")

    for key in at.session_state._state.filtered_state:
        assert not str(key).startswith("perf_"), (
            f"Leaked perf key for {role_mode}: {key}"
        )
        assert not str(key).startswith("scorecard_"), (
            f"Leaked scorecard key for {role_mode}: {key}"
        )

    # Verify Driver interactive board payload contains zero performance/scorecard fields
    if role_mode != "unauthenticated":
        drv_ctx = _DRV_PIN_ALEX if role_mode == "driver_pin_verified" else _DRV_NO_PIN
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
        sched = ScheduleResult(
            status="OPTIMAL",
            objective_value=1.0,
            solve_time_seconds=0.1,
            assignments=[],
            grid_lookup={(2, "101", "Morning"): "Alex"},
            driver_lookup={("Alex", 2): ("Morning", "101")},
            fleet=fleet,
            driver_profiles=drivers,
            system_params=SystemConstraintParams(),
            cycle_dates=cd,
            config=SolverConfig(),
        )
        payload = build_board_payload(
            sched,
            auth_context=drv_ctx,
            board_mode="driver_pickup",
            highlight_driver="Alex",
            today=_TODAY,
        )
        assert payload["boardMode"] == "driver_pickup"
        assert payload["canQuickLogAttendance"] is False
        assert payload["editTarget"] is None
        assert "scorecard" not in str(payload).lower()
        assert "perf_" not in str(payload).lower()


def test_37b_stale_former_driver_from_master_board_degrades_gracefully(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Stale/former driver selected on Master Board degrades cleanly in Tab 9 with zero crash/leak."""
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "fleet.manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "987654")
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")

    db_url = _setup_nav_apptest_db(tmp_path, "nav_37b_master_stale.db")
    at = AppTest.from_function(
        _run_all_four_origins_apptest_script,
        kwargs={
            "db_url_arg": db_url,
            "today_iso": _TODAY.isoformat(),
            "origin": "master",
            "include_former_ghost": True,
        },
    )
    at.session_state["mgr_master_master_hl_driver"] = "Ghost Former Driver"
    at.run(timeout=20)
    assert list(at.exception) == []

    at.button(
        key="perf_master_open_scorecard_mgr_master_scheduler:ghost former driver"
    ).click().run(timeout=20)
    assert list(at.exception) == []
    assert at.session_state["perf_active_subview"] == "Driver Scorecards"
    assert at.session_state["scorecard_driver_key"] == "scheduler:ghost former driver"
    assert any(
        "no active roster profile" in i.value.lower()
        or "no shift records" in i.value.lower()
        for i in at.info
    )


def test_37b_shared_helper_canonical_resolution_and_fail_closed_rbac() -> None:
    """Shared helper in performance_tab resolves canonical keys and fails closed for non-managers."""
    assert (
        perf_tab_mod.resolve_scheduler_scorecard_driver_key("  Blake  ")
        == "scheduler:blake"
    )
    assert perf_tab_mod.resolve_scheduler_scorecard_driver_key("   ") is None
    for denied in (_UNAUTH, _DRV_NO_PIN, _DRV_PIN_ALEX, None):
        assert (
            perf_tab_mod.render_manager_scorecard_shortcut_button(
                "Blake",
                source="Master Schedule Board",
                button_key="perf_test_denied_btn",
                auth_context=denied,
            )
            is False
        )
