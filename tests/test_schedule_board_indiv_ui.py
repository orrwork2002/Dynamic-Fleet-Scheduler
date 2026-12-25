"""UI regression tests for published block coverage warnings, temporal badges, and driver-scoped shortcut keys.

Covers:
1. Overlapping/gapped 3-block fixture (`Nov 22–Dec 5`, `Dec 9–22`, `Dec 10–23`):
   - Never claims `"6 Weeks"` on Individual Schedule or Master Board.
   - Manager View renders `summary.warning_message` overlap/gap banner.
   - Driver View renders role-safe `summary.driver_notice` when `overlap_days > 0`
     (including Tue Dec 22 overlap contradiction) without leaking manager-only details (`D-003`).
   - Contiguous 3-block positive control shows `"6 Weeks"` with zero warnings.
   - Gaps-only 2-block control shows Manager warning but zero Driver notice.
2. Temporal block role badges (`Past` / `Active` / `Upcoming` relative to Dec 25, 2026)
   on both Individual Schedule and Master Board.
3. Bidirectional driver-scoped scorecard shortcut key rerun races on both
   Individual Schedule and Master Board (plus Master Board persistent ledger copy).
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
from src.ui import performance_tab as perf_tab_mod

_PT_TZ = ZoneInfo("America/Los_Angeles")
_TODAY_RACE = date(2026, 12, 22)
_TODAY_DEC25 = date(2026, 12, 25)


def _enable_sqlite_fks(engine: AsyncEngine) -> None:
    @event.listens_for(engine.sync_engine, "connect")
    def _on_connect(dbapi_connection: Any, _conn_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


def _make_drivers() -> list[DriverProfile]:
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
            preferred_vehicles=["101"],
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
            preferred_vehicles=["101"],
            available_weekdays=[0, 1, 2, 3, 4, 5, 6],
            unavailable_days=[],
            two_person_qualified=True,
        ),
    ]


def _make_block_tuple(
    week1_start: date,
    *,
    is_primary: bool,
    label: str | None = None,
    alex_days: tuple[int, ...] = (0, 1),
    blake_days: tuple[int, ...] = (2, 3),
) -> tuple[str, str, ScheduleResult, bool]:
    cd = CycleDateConfig(week1_start=week1_start, cycle_length_days=14)
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1)
    ]
    drivers = _make_drivers()
    grid_lookup: dict[tuple[int, str, str], str] = {}
    driver_lookup: dict[tuple[str, int], tuple[str, str]] = {}
    for d_idx in alex_days:
        grid_lookup[(d_idx, "101", "Morning")] = "Alex"
        driver_lookup[("Alex", d_idx)] = ("Morning", "101")
    for d_idx in blake_days:
        grid_lookup[(d_idx, "101", "Afternoon")] = "Blake"
        driver_lookup[("Blake", d_idx)] = ("Afternoon", "101")

    res = ScheduleResult(
        status="OPTIMAL",
        objective_value=10.0,
        solve_time_seconds=0.1,
        assignments=[],
        grid_lookup=grid_lookup,
        driver_lookup=driver_lookup,
        fleet=fleet,
        driver_profiles=drivers,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        config=SolverConfig(),
    )
    blk_label = label or f"Cycle: {cd.window_summary}"
    return (week1_start.isoformat(), blk_label, res, is_primary)


def _setup_nav_db(tmp_path: Path, db_name: str) -> str:
    db_file = tmp_path / db_name
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"

    async def _prep() -> None:
        eng = create_async_engine(db_url)
        _enable_sqlite_fks(eng)
        async with eng.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        sf = async_sessionmaker(
            bind=eng, class_=AsyncSession, expire_on_commit=False, autoflush=False
        )
        w1_start = date(2026, 12, 13)
        d1 = date(2026, 12, 15)
        d2 = date(2026, 12, 16)
        async with sf() as session:
            session.add(
                VehicleSpecORM(
                    vehicle_id="101",
                    status="Active",
                    shifts_per_day=2,
                    display_order=0,
                )
            )
            session.add(
                CycleDateConfigORM(id=1, week1_start=w1_start, cycle_length_days=14)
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
                ]
            )
            batch = SamsaraImportBatchORM(
                status="committed",
                window_start_date=date(2026, 11, 1),
                window_end_date=date(2026, 12, 22),
                source_basenames_json=["shifts.csv"],
                file_sha256_hashes_json={"shifts.csv": "sha-ui"},
                content_set_digest="digest_ui_race",
                preview_digest="preview_ui_race",
                inserted_shift_count=2,
                actor="fleet.manager@example.com",
                committed_at=datetime(2026, 12, 20, 18, 0, tzinfo=UTC),
            )
            session.add(batch)
            await session.flush()
            for idx, (drv_key, hr) in enumerate(
                [("scheduler:alex", 6), ("scheduler:blake", 14)]
            ):
                start_dt = datetime.combine(d1, time(hr, 0), tzinfo=_PT_TZ).astimezone(
                    UTC
                )
                end_dt = start_dt + timedelta(hours=8)
                session.add(
                    SamsaraShiftRecordORM(
                        canonical_driver_key=drv_key,
                        shift_date=d1,
                        natural_shift_key=f"ui-race-{idx}",
                        driving_seconds=25_200,
                        break_seconds=1_800,
                        on_duty_seconds=28_800,
                        speeding_seconds=60,
                        speed_tracked_seconds=24_000,
                        on_duty_start_at=start_dt,
                        first_drive_departure_at=start_dt + timedelta(minutes=10),
                        last_drive_return_at=end_dt - timedelta(minutes=15),
                        off_duty_at=end_dt,
                        duty_record_incomplete=False,
                        source_import_batch_id=batch.id,
                        last_updated_batch_id=batch.id,
                    )
                )
            session.add(
                CallOutRecordORM(
                    week_of="2026-12-13",
                    day_idx=1,
                    day_label="Mon",
                    calendar_date=d2.isoformat(),
                    vehicle="101",
                    shift="Morning",
                    driver="Alex",
                    is_excused=False,
                    incident_category="unexcused_callout",
                )
            )
            await session.commit()
        await eng.dispose()

    asyncio.run(_prep())
    return db_url


def _run_coverage_and_badges_script(
    *,
    db_url_arg: str,
    role_mode: str,
    fixture_mode: str,
    today_iso: str,
    view_target: str,
) -> None:
    """AppTest runner for Individual Schedule and Master Board coverage/badges tests."""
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
    from src.ui.master_board import _render_master_schedule_section

    st.session_state["db_read_error"] = False
    st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    st.session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    if role_mode == "manager":
        st.session_state[SESSION_MANAGER_EMAIL_KEY] = "fleet.manager@example.com"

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
            preferred_vehicles=["101"],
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
            preferred_vehicles=["101"],
            available_weekdays=[0, 1, 2, 3, 4, 5, 6],
            unavailable_days=[],
            two_person_qualified=True,
        ),
    ]
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1)
    ]

    def _mk_blk(
        wk1: date,
        is_prim: bool,
        *,
        alex_days: tuple[int, ...] = (0,),
    ) -> tuple[str, str, ScheduleResult, bool]:
        cd = CycleDateConfig(week1_start=wk1, cycle_length_days=14)
        grid: dict[tuple[int, str, str], str] = {}
        drv_lk: dict[tuple[str, int], tuple[str, str]] = {}
        for d_idx in alex_days:
            grid[(d_idx, "101", "Morning")] = "Alex"
            drv_lk[("Alex", d_idx)] = ("Morning", "101")
        grid[(2, "101", "Afternoon")] = "Blake"
        drv_lk[("Blake", 2)] = ("Afternoon", "101")
        res = ScheduleResult(
            status="OPTIMAL",
            objective_value=10.0,
            solve_time_seconds=0.1,
            assignments=[],
            grid_lookup=grid,
            driver_lookup=drv_lk,
            fleet=fleet,
            driver_profiles=drivers,
            system_params=SystemConstraintParams(),
            cycle_dates=cd,
            config=SolverConfig(),
        )
        return (wk1.isoformat(), f"Cycle: {cd.window_summary}", res, is_prim)

    if fixture_mode == "overlap_gap_3":
        # Nov 22–Dec 5, Dec 9–22 (Alex works Tue Dec 22 = day_idx 13), Dec 10–23 (Alex OFF Tue Dec 22 = day_idx 12)
        blocks = [
            _mk_blk(date(2026, 11, 22), True, alex_days=(0, 1)),
            _mk_blk(date(2026, 12, 9), False, alex_days=(13,)),
            _mk_blk(date(2026, 12, 10), False, alex_days=(0,)),
        ]
    elif fixture_mode == "contiguous_3":
        blocks = [
            _mk_blk(date(2026, 11, 22), True),
            _mk_blk(date(2026, 12, 6), False),
            _mk_blk(date(2026, 12, 20), False),
        ]
    elif fixture_mode == "gap_only_2":
        blocks = [
            _mk_blk(date(2026, 11, 22), True),
            _mk_blk(date(2026, 12, 9), False),
        ]
    elif fixture_mode == "dec25_badges_stacked":
        # On Dec 25, 2026: Primary Past, Stacked Past, Stacked Active, Stacked Upcoming
        blocks = [
            _mk_blk(date(2026, 11, 22), True),
            _mk_blk(date(2026, 12, 10), False),
            _mk_blk(date(2026, 12, 20), False),
            _mk_blk(date(2026, 12, 27), False),
        ]
    else:
        # On Dec 25, 2026: Primary Active + Stacked Past + Primary Upcoming check via separate case
        blocks = [
            _mk_blk(date(2026, 12, 20), True),
            _mk_blk(date(2026, 11, 22), False),
            _mk_blk(date(2026, 12, 27), False),
        ]

    st.session_state["drivers"] = drivers
    st.session_state["schedule_result"] = blocks[0][2]
    today_dt = date.fromisoformat(today_iso)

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
    orig_as_init = as_mod.init_db
    orig_indiv_run = indiv_ui.run_async
    sr_mod.get_db_session = _sqlite_session  # type: ignore[assignment]
    sr_mod.init_db = _noop_init  # type: ignore[assignment]
    as_mod.get_db_session = _sqlite_session  # type: ignore[assignment]
    as_mod.init_db = _noop_init  # type: ignore[assignment]
    indiv_ui.run_async = _run  # type: ignore[assignment]
    try:
        if view_target == "individual":
            indiv_ui._render_individual_driver_schedule_view(
                blocks[0][2],
                driver_name="Alex",
                published_blocks=blocks,
                key_prefix="cov_indiv",
                today=today_dt,
            )
        else:
            _render_master_schedule_section(
                blocks[0][2],
                published_blocks=blocks,
                key_prefix="cov_master",
                today=today_dt,
                board_mode="manager_live_edit"
                if role_mode == "manager"
                else "driver_pickup",
            )
    finally:
        sr_mod.get_db_session = orig_sr_sess
        sr_mod.init_db = orig_sr_init
        as_mod.get_db_session = orig_as_sess
        as_mod.init_db = orig_as_init
        indiv_ui.run_async = orig_indiv_run
        asyncio.run(eng.dispose())


def _run_scoped_shortcut_race_script(
    *,
    db_url_arg: str,
    today_iso: str,
    origin: str,
) -> None:
    """Real AppTest harness with real SQLite + Performance tab to prove bidirectional shortcut key race safety."""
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
    cd = CycleDateConfig(week1_start=date(2026, 12, 13), cycle_length_days=14)
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1)
    ]
    sched = ScheduleResult(
        status="OPTIMAL",
        objective_value=10.0,
        solve_time_seconds=0.1,
        assignments=[],
        grid_lookup={(2, "101", "Morning"): "Alex", (2, "101", "Afternoon"): "Blake"},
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
    orig_as_init = as_mod.init_db
    orig_indiv_run = indiv_ui.run_async
    orig_master_run = master_ui.run_async
    sr_mod.get_db_session = _sqlite_session  # type: ignore[assignment]
    sr_mod.init_db = _noop_init  # type: ignore[assignment]
    as_mod.get_db_session = _sqlite_session  # type: ignore[assignment]
    as_mod.init_db = _noop_init  # type: ignore[assignment]
    indiv_ui.run_async = _run  # type: ignore[assignment]
    master_ui.run_async = _run  # type: ignore[assignment]
    try:
        tab_origin, tab_perf = st.tabs(["Origin", PERFORMANCE_TAB_LABEL])
        with tab_origin:
            if origin == "individual":
                indiv_ui._render_individual_driver_schedule_view(
                    sched,
                    driver_name=None,
                    key_prefix="mgr_indiv",
                    today=date.fromisoformat(today_iso),
                )
            else:
                master_ui._render_master_schedule_section(
                    sched,
                    key_prefix="mgr_master",
                    today=date.fromisoformat(today_iso),
                    board_mode="manager_live_edit",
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
        as_mod.init_db = orig_as_init
        indiv_ui.run_async = orig_indiv_run
        master_ui.run_async = orig_master_run
        asyncio.run(eng.dispose())


def _collect_all_rendered_text(at: AppTest) -> str:
    parts: list[str] = [
        *(m.value for m in at.markdown),
        *(w.value for w in at.warning),
        *(i.value for i in at.info),
        *(s.value for s in at.success),
        *(e.value for e in at.error),
        *(c.value for c in at.caption),
    ]
    for exp in at.expander:
        parts.append(str(getattr(exp, "label", "")))
    for rad in at.radio:
        parts.extend(str(o) for o in getattr(rad, "options", []))
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# 1. Coverage Labels & Manager/Driver Overlap Warnings (Issue 1 read-side + Driver #1)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("view_target", ["individual", "master"])
def test_overlapping_gapped_3_blocks_never_claims_6_weeks_and_warns_by_role(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    view_target: str,
) -> None:
    """
    Overlapping/gapped 3-block fixture (Nov 22–Dec 5, Dec 9–22, Dec 10–23 = 29 distinct days,
    13 overlap, 3 gap) never claims '6 Weeks', shows Manager overlap/gap warning_message,
    and shows role-safe Driver driver_notice (incl. Tue Dec 22 overlap contradiction) with zero D-003 leaks.
    """
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "fleet.manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "987654")
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")
    db_url = _setup_nav_db(tmp_path, f"cov_ov_{view_target}.db")

    # 1. Manager view
    at_mgr = AppTest.from_function(
        _run_coverage_and_badges_script,
        kwargs={
            "db_url_arg": db_url,
            "role_mode": "manager",
            "fixture_mode": "overlap_gap_3",
            "today_iso": "2026-12-22",
            "view_target": view_target,
        },
    )
    at_mgr.run(timeout=20)
    assert list(at_mgr.exception) == []
    mgr_text = _collect_all_rendered_text(at_mgr)
    assert "6 Weeks" not in mgr_text
    assert "6-Week" not in mgr_text
    assert "29 Distinct Days" in mgr_text
    mgr_warnings = "\n".join(w.value for w in at_mgr.warning)
    assert "29 Distinct Days" in mgr_warnings
    assert "13 overlapping days" in mgr_warnings
    assert "3 uncovered gap days" in mgr_warnings
    assert "Dec 06, 2026" in mgr_warnings

    # 2. Driver view (role-safe notice + Tue Dec 22 contradiction across Block 2 & Block 3 + zero D-003 leaks)
    at_drv = AppTest.from_function(
        _run_coverage_and_badges_script,
        kwargs={
            "db_url_arg": db_url,
            "role_mode": "driver",
            "fixture_mode": "overlap_gap_3",
            "today_iso": "2026-12-22",
            "view_target": view_target,
        },
    )
    at_drv.run(timeout=20)
    assert list(at_drv.exception) == []
    drv_text = _collect_all_rendered_text(at_drv)
    assert "6 Weeks" not in drv_text
    assert "6-Week" not in drv_text
    assert "29 Distinct Days" in drv_text

    drv_warnings = "\n".join(w.value for w in at_drv.warning)
    assert "overlap on shared dates" in drv_warnings.lower()
    assert "confirm with dispatch" in drv_warnings.lower()

    # D-003: zero manager-only internal details in Driver View
    drv_text_low = drv_text.lower()
    for forbidden in (
        "non-contiguously",
        "13 overlapping",
        "3 uncovered gap",
        "dec 06, 2026",
        "draft",
        "sandbox",
        "unpublish",
        "ranking",
        "scorecard",
    ):
        assert forbidden not in drv_text_low

    # Tue Dec 22 contradiction is visible across Block 2 (Dec 09 - Dec 22) and Block 3 (Dec 10 - Dec 23)
    if view_target == "individual":
        assert "2026-12-09" in drv_text
        assert "2026-12-10" in drv_text
        assert "AM SHIFT" in drv_text
        assert "DAY OFF" in drv_text
    else:
        assert "Block 2" in drv_text
        assert "Block 3" in drv_text


@pytest.mark.parametrize("view_target", ["individual", "master"])
@pytest.mark.parametrize("role_mode", ["manager", "driver"])
def test_contiguous_3_blocks_positive_control_shows_6_weeks_and_no_warning(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    view_target: str,
    role_mode: str,
) -> None:
    """Contiguous 3-block fixture shows '6 Weeks' and zero overlap/gap warnings for both roles."""
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "fleet.manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "987654")
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")
    db_url = _setup_nav_db(tmp_path, f"cov_contig_{role_mode}_{view_target}.db")

    at = AppTest.from_function(
        _run_coverage_and_badges_script,
        kwargs={
            "db_url_arg": db_url,
            "role_mode": role_mode,
            "fixture_mode": "contiguous_3",
            "today_iso": "2026-12-22",
            "view_target": view_target,
        },
    )
    at.run(timeout=20)
    assert list(at.exception) == []
    text = _collect_all_rendered_text(at)
    assert "6 Weeks" in text
    assert list(at.warning) == []


@pytest.mark.parametrize("view_target", ["individual", "master"])
def test_gap_only_2_blocks_warns_manager_without_driver_overlap_notice(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    view_target: str,
) -> None:
    """Gaps-only blocks (overlap_days=0, gap_days=3) warn Manager but show zero Driver overlap notice."""
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "fleet.manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "987654")
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")
    db_url = _setup_nav_db(tmp_path, f"cov_gap_{view_target}.db")

    at_mgr = AppTest.from_function(
        _run_coverage_and_badges_script,
        kwargs={
            "db_url_arg": db_url,
            "role_mode": "manager",
            "fixture_mode": "gap_only_2",
            "today_iso": "2026-12-22",
            "view_target": view_target,
        },
    )
    at_mgr.run(timeout=20)
    assert list(at_mgr.exception) == []
    assert any("uncovered gap days" in w.value.lower() for w in at_mgr.warning)
    assert "4 Weeks" not in _collect_all_rendered_text(at_mgr)

    at_drv = AppTest.from_function(
        _run_coverage_and_badges_script,
        kwargs={
            "db_url_arg": db_url,
            "role_mode": "driver",
            "fixture_mode": "gap_only_2",
            "today_iso": "2026-12-22",
            "view_target": view_target,
        },
    )
    at_drv.run(timeout=20)
    assert list(at_drv.exception) == []
    assert list(at_drv.warning) == []


# ---------------------------------------------------------------------------
# 2. Dec 25, 2026 Temporal Role Badges (Issue 2)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("view_target", ["individual", "master"])
def test_dec25_2026_past_active_upcoming_badges_on_both_views(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    view_target: str,
) -> None:
    """On Dec 25, 2026, Primary/Stacked blocks show accurate Past / Active / Upcoming badges."""
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "fleet.manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "987654")
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")
    db_url = _setup_nav_db(tmp_path, f"dec25_{view_target}.db")

    # Case A: Primary Past + Stacked Past + Stacked Active + Stacked Upcoming
    at_a = AppTest.from_function(
        _run_coverage_and_badges_script,
        kwargs={
            "db_url_arg": db_url,
            "role_mode": "driver",
            "fixture_mode": "dec25_badges_stacked",
            "today_iso": _TODAY_DEC25.isoformat(),
            "view_target": view_target,
        },
    )
    at_a.run(timeout=20)
    assert list(at_a.exception) == []
    md_a = "\n".join(m.value for m in at_a.markdown)
    assert "Primary Past Cycle" in md_a
    assert "Stacked Past Cycle" in md_a
    assert "Stacked Active Cycle" in md_a
    assert "Stacked Upcoming Cycle" in md_a
    # Stacked Past block (Dec 10 - Dec 23) must carry Stacked Past Cycle, not Upcoming
    assert md_a.count("Stacked Upcoming Cycle") == 1

    # Case B: Primary Active + Stacked Past + Stacked Upcoming
    at_b = AppTest.from_function(
        _run_coverage_and_badges_script,
        kwargs={
            "db_url_arg": db_url,
            "role_mode": "manager",
            "fixture_mode": "dec25_badges_primary_active",
            "today_iso": _TODAY_DEC25.isoformat(),
            "view_target": view_target,
        },
    )
    at_b.run(timeout=20)
    assert list(at_b.exception) == []
    md_b = "\n".join(m.value for m in at_b.markdown)
    assert "Primary Active Cycle" in md_b
    assert "Stacked Past Cycle" in md_b
    assert "Stacked Upcoming Cycle" in md_b


# ---------------------------------------------------------------------------
# 3. Bidirectional Driver-Scoped Shortcut Key Rerun Races + Master Board Copy
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("origin", ["individual", "master"])
def test_bidirectional_driver_scoped_scorecard_shortcut_rerun_races(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    origin: str,
) -> None:
    """
    Proves BOTH rerun-race directions on Individual Schedule and Master Board:
    1) Switching Driver A (Alex) -> Driver B (Blake) with a queued stale click on A's
       shortcut key executes against NEITHER Alex NOR Blake.
    2) Clicking B's shortcut key after selecting B targets strictly Blake and NEVER Alex,
       even with lingering session state referencing Alex.
    """
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "fleet.manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "987654")
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")

    db_url = _setup_nav_db(tmp_path, f"ui_race_{origin}.db")
    select_key = (
        "mgr_indiv_auto_driver_select"
        if origin == "individual"
        else "mgr_master_master_hl_driver"
    )
    key_prefix = "mgr_indiv" if origin == "individual" else "mgr_master"
    btn_prefix = (
        "perf_indiv_open_scorecard"
        if origin == "individual"
        else "perf_master_open_scorecard"
    )
    alex_btn_key = f"{btn_prefix}_{key_prefix}_scheduler:alex"
    blake_btn_key = f"{btn_prefix}_{key_prefix}_scheduler:blake"

    # Direction 1: Select Alex on Run 1, then switch -> Blake with queued stale click on Alex's key
    at_d1 = AppTest.from_function(
        _run_scoped_shortcut_race_script,
        kwargs={
            "db_url_arg": db_url,
            "today_iso": _TODAY_RACE.isoformat(),
            "origin": origin,
        },
    )
    at_d1.session_state["perf_active_subview"] = "Driver Scorecards"
    at_d1.session_state["scorecard_driver_key"] = "scheduler:alex"
    at_d1.session_state[select_key] = "Alex"
    at_d1.run(timeout=20)
    assert list(at_d1.exception) == []
    assert at_d1.button(key=alex_btn_key) is not None

    # Simultaneous stale click on Alex's button + driver switch to Blake before next run
    at_d1.button(key=alex_btn_key).click()
    at_d1.selectbox(key=select_key).set_value("Blake")
    at_d1.run(timeout=20)
    assert list(at_d1.exception) == []
    assert perf_tab_mod.PERF_PENDING_NAV_TARGET_KEY not in at_d1.session_state
    assert at_d1.session_state["scorecard_driver_key"] == "scheduler:alex"
    assert not any("Performance Scorecard queued" in s.value for s in at_d1.success)
    # Blake's scoped button is now rendered cleanly
    assert at_d1.button(key=blake_btn_key) is not None

    # Direction 2: Selecting Blake + lingering Alex state + clicking Blake's key targets strictly Blake
    at_d2 = AppTest.from_function(
        _run_scoped_shortcut_race_script,
        kwargs={
            "db_url_arg": db_url,
            "today_iso": _TODAY_RACE.isoformat(),
            "origin": origin,
        },
    )
    at_d2.session_state["perf_active_subview"] = "Driver Scorecards"
    at_d2.session_state["scorecard_driver_key"] = "scheduler:alex"
    at_d2.session_state["scorecard_last_requested_driver_key"] = "scheduler:alex"
    at_d2.session_state[alex_btn_key] = True
    at_d2.session_state[select_key] = "Blake"
    at_d2.run(timeout=20)
    assert list(at_d2.exception) == []
    # Lingering stale Alex key did NOT fire on initial load
    assert at_d2.session_state["scorecard_driver_key"] == "scheduler:alex"

    at_d2.button(key=blake_btn_key).click().run(timeout=20)
    assert list(at_d2.exception) == []
    assert at_d2.session_state["scorecard_driver_key"] == "scheduler:blake"
    assert any("**Blake**" in m.value for m in at_d2.markdown)
    assert not any("**Alex**" in m.value for m in at_d2.markdown)
    assert any("Blake" in s.value for s in at_d2.success)


def test_master_board_live_edit_caption_uses_persistent_callout_ledger_copy(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Issue 4: Master Board live-edit caption uses 'the persistent call-out ledger'."""
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "fleet.manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "987654")
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")
    db_url = _setup_nav_db(tmp_path, "master_copy_check.db")

    at = AppTest.from_function(
        _run_coverage_and_badges_script,
        kwargs={
            "db_url_arg": db_url,
            "role_mode": "manager",
            "fixture_mode": "contiguous_3",
            "today_iso": "2026-12-22",
            "view_target": "master",
        },
    )
    at.session_state["_published_schedule_sync_token"] = "tok-copy-check"
    at.session_state["cov_master_live_edit_was_enabled"] = True
    at.session_state["cov_master_live_edit_toggle"] = True
    at.run(timeout=20)
    assert list(at.exception) == []
    captions = "\n".join(c.value for c in at.caption)
    assert "the persistent call-out ledger" in captions
    assert "60-day call-out ledger" not in captions


def test_individual_schedule_stacked_block_calendar_export_scope_and_gcal_links(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stacked-block .ics & 1-click Google Calendar exports support All Published Blocks and individual stacked blocks."""
    from datetime import date
    from typing import Self

    import streamlit as st

    import src.ui.individual_schedule as indiv_mod
    from src.auth import AuthContext
    from src.models import (
        CycleDateConfig,
        DriverProfile,
        ScheduleResult,
        SolverConfig,
        SystemConstraintParams,
        VehicleSpec,
    )

    fleet = [VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2)]
    drivers = [
        DriverProfile(
            name="Alex",
            status="Active",
            shift_type="Morning",
            avail_days_per_wk=7,
            target_w1=1,
            target_w2=1,
            target_2wk=2,
            min_wkly=1,
            max_wkly=5,
            available_weekdays=(0, 1, 2, 3, 4, 5, 6),
        )
    ]
    sys_params = SystemConstraintParams()
    cfg = SolverConfig()

    cd_primary = CycleDateConfig(week1_start=date(2026, 12, 6))
    cd_stacked = CycleDateConfig(week1_start=date(2026, 12, 20))

    primary_res = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.1,
        cycle_dates=cd_primary,
        fleet=fleet,
        driver_profiles=drivers,
        system_params=sys_params,
        assignments=[],
        grid_lookup={(0, "101", "Morning"): "Alex"},
        driver_lookup={("Alex", 0): ("Morning", "101")},
        config=cfg,
    )
    stacked_res = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.1,
        cycle_dates=cd_stacked,
        fleet=fleet,
        driver_profiles=drivers,
        system_params=sys_params,
        assignments=[],
        grid_lookup={(1, "101", "Morning"): "Alex"},
        driver_lookup={("Alex", 1): ("Morning", "101")},
        config=cfg,
    )
    published_blocks = [
        (
            cd_primary.week1_start.isoformat(),
            f"Cycle: {cd_primary.window_summary}",
            primary_res,
            True,
        ),
        (
            cd_stacked.week1_start.isoformat(),
            f"Cycle: {cd_stacked.window_summary}",
            stacked_res,
            False,
        ),
    ]

    class _NoopCtx:
        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_a: object) -> bool:
            return False

    def _run_render(scope_choice: int | None, blocks_arg: list[Any]) -> dict[str, Any]:
        captured: dict[str, Any] = {
            "downloads": [],
            "markdowns": [],
            "selectboxes": [],
        }
        monkeypatch.setattr(
            indiv_mod,
            "get_current_auth_context",
            lambda: AuthContext.driver(
                passcode_version=1,
                driver_name="Alex",
                driver_pin_verified=True,
                driver_pin_version=1,
            ),
        )
        monkeypatch.setattr(
            indiv_mod, "_get_driver_callouts_by_date", lambda *_a, **_kw: {}
        )
        monkeypatch.setattr(
            indiv_mod,
            "_render_driver_calendar_weeks_html",
            lambda *_a, **_kw: (1, 0, 1),
        )
        monkeypatch.setattr(
            st,
            "columns",
            lambda spec, **_kw: [
                _NoopCtx()
                for _ in range(
                    len(spec) if isinstance(spec, (list, tuple)) else int(spec)
                )
            ],
        )
        monkeypatch.setattr(st, "expander", lambda *_a, **_kw: _NoopCtx())
        monkeypatch.setattr(st, "warning", lambda *_a, **_kw: None)
        monkeypatch.setattr(st, "caption", lambda *_a, **_kw: None)
        monkeypatch.setattr(st, "button", lambda *_a, **_kw: False)
        monkeypatch.setattr(st, "checkbox", lambda *_a, **_kw: False)
        monkeypatch.setattr(
            st, "markdown", lambda body, **_kw: captured["markdowns"].append(str(body))
        )
        monkeypatch.setattr(
            st,
            "download_button",
            lambda **kw: captured["downloads"].append(kw) or False,
        )

        def _fake_selectbox(label: str, options: list[Any], **kw: Any) -> Any:
            captured["selectboxes"].append((label, list(options), kw.get("key")))
            if scope_choice is not None and scope_choice in options:
                return scope_choice
            return options[0]

        monkeypatch.setattr(st, "selectbox", _fake_selectbox)
        indiv_mod._render_individual_driver_schedule_view(
            result=primary_res,
            driver_name="Alex",
            published_blocks=blocks_arg,
            key_prefix="stk_cal",
            today=date(2026, 12, 10),
        )
        return captured

    # 1. Default "All Published Blocks" includes BOTH Primary (2026-12-06) and Stacked (2026-12-21)
    cap_all = _run_render(scope_choice=0, blocks_arg=published_blocks)
    assert any(
        k == "stk_cal_cal_export_scope_Alex" for _, _, k in cap_all["selectboxes"]
    )
    assert len(cap_all["downloads"]) == 1
    dl_all = cap_all["downloads"][0]
    ics_all = dl_all["data"].decode("utf-8")
    assert "20261206T" in ics_all
    assert "20261221T" in ics_all
    assert "2026-12-06_to_2027-01-02" in dl_all["file_name"]
    all_md = "\n".join(cap_all["markdowns"])
    assert "B1 •" in all_md and "B2 •" in all_md

    # 2. Selecting Stacked Block 2 specifically exports ONLY Block 2's shift (2026-12-21) & filename
    cap_b2 = _run_render(scope_choice=2, blocks_arg=published_blocks)
    dl_b2 = cap_b2["downloads"][0]
    ics_b2 = dl_b2["data"].decode("utf-8")
    assert "20261221T" in ics_b2
    assert "20261206T" not in ics_b2
    assert dl_b2["file_name"] == "Fleet_Hub_Alex_Shifts_2026-12-20.ics"
    assert dl_b2["key"] != dl_all["key"]

    # 3. Single-element published_blocks=[stacked] respects that stacked block instead of falling back to primary
    cap_single_stacked = _run_render(
        scope_choice=None, blocks_arg=[published_blocks[1]]
    )
    dl_single = cap_single_stacked["downloads"][0]
    ics_single = dl_single["data"].decode("utf-8")
    assert "20261221T" in ics_single
    assert "20261206T" not in ics_single
    assert dl_single["file_name"] == "Fleet_Hub_Alex_Shifts_2026-12-20.ics"
