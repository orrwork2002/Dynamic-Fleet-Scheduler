"""Test Harness 3: Database Engine, Background Event Loop, Session Lifecycle & State Persistence."""

from __future__ import annotations

import asyncio
import threading
import tomllib
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import streamlit as st
from packaging.requirements import Requirement
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

import src.database as db_mod
import src.schedule_manager as sm_mod
from src.auth import AuthContext, AuthorizationError
from src.database import (
    PRIMARY_ACTIVE_META_ID,
    ActiveScheduleMetadataORM,
    CallOutRecordORM,
    DriverProfileORM,
    DriverRankingValueORM,
    DriverRankOverrideORM,
    HistoricalCycleRecordORM,
    RankingMetricDefinitionORM,
    RankingPolicyConfigORM,
    SolverConfigORM,
    TardinessRecordORM,
    get_background_event_loop,
    init_db,
)
from src.default_data import (
    build_control_panel_baseline_result,
    get_default_drivers,
    get_default_fleet,
)
from src.history_store import (
    apply_historical_priority_boosts,
    archive_current_schedule,
    load_persistent_app_state,
    load_schedule_history,
    run_async,
    save_persistent_app_state,
)
from src.models import (
    CycleDateConfig,
    DriverProfile,
    SolverConfig,
    SystemConstraintParams,
)
from tests.conftest import REPO_ROOT, AttrDict

_UNAUTH_CTX = AuthContext.unauthenticated()
_DRV_CTX = AuthContext.driver(
    passcode_version=1,
    driver_name="Alex",
    driver_pin_verified=True,
    driver_pin_version=1,
)
_MGR_CTX = AuthContext.manager("fleet.manager@example.com")


@pytest.mark.asyncio
async def test_init_db_executes_once_for_default_engine_and_runs_for_custom_engine(
    async_db_engine: AsyncEngine,
) -> None:
    """Verifies `init_db` guards default engine DDL with `_db_initialized` while allowing custom `target_engine`."""
    mock_conn = MagicMock()
    mock_conn.run_sync = AsyncMock()
    mock_ctx = MagicMock()
    mock_ctx.__aenter__ = AsyncMock(return_value=mock_conn)
    mock_ctx.__aexit__ = AsyncMock(return_value=None)

    fake_default_engine = MagicMock()
    fake_default_engine.begin.return_value = mock_ctx

    orig_flag = db_mod._db_initialized
    try:
        db_mod._db_initialized = False
        with patch.object(db_mod, "engine", fake_default_engine):
            await init_db()
            await init_db()
            await init_db()
            assert mock_conn.run_sync.await_count == 1
            assert db_mod._db_initialized is True

            # Custom target_engine still runs create_all when passed explicitly
            await init_db(target_engine=async_db_engine)
    finally:
        db_mod._db_initialized = orig_flag


def test_background_event_loop_and_run_async_single_loop_invariant() -> None:
    """Verifies `run_async` executes all coroutines on a single persistent background event loop thread."""
    loop1 = get_background_event_loop()
    loop2 = get_background_event_loop()
    assert loop1 is loop2
    assert loop1.is_running()

    async def _probe_loop_and_thread() -> tuple[int, int]:
        await asyncio.sleep(0.005)
        return id(asyncio.get_running_loop()), threading.get_ident()

    r1 = run_async(_probe_loop_and_thread())
    r2 = run_async(_probe_loop_and_thread())
    assert r1 == r2
    assert r1[0] == id(loop1)
    assert r1[1] != threading.get_ident()


@pytest.mark.asyncio
async def test_save_and_load_persistent_app_state_round_trip_and_session_boundaries(
    async_db_session: AsyncSession,
) -> None:
    """Verifies `save_persistent_app_state` and `load_persistent_app_state` round-trip and caller-owned session `flush()` discipline."""
    # 1. Empty database returns None without raising
    empty_state = await load_persistent_app_state(
        session=async_db_session, auth_context=_DRV_CTX
    )
    assert empty_state is None

    # 2. Prepare customized fleet, drivers, and baseline schedule result
    fleet = get_default_fleet()
    drivers = get_default_drivers()
    for d in drivers:
        if d.name == "Alex":
            d.unavailable_days = [1, 5]
            d.preferred_vehicles = ["102", "103"]

    sys_params = SystemConstraintParams()
    cycle_dates = CycleDateConfig()
    config = SolverConfig(freeze_before_day_idx=2)
    sched_res = build_control_panel_baseline_result(
        fleet, drivers, sys_params, cycle_dates, config
    )

    with (
        patch.object(
            async_db_session, "commit", wraps=async_db_session.commit
        ) as spy_commit,
        patch.object(
            async_db_session, "flush", wraps=async_db_session.flush
        ) as spy_flush,
    ):
        await save_persistent_app_state(
            fleet=fleet,
            drivers=drivers,
            system_params=sys_params,
            cycle_dates=cycle_dates,
            config=config,
            schedule_result=sched_res,
            session=async_db_session,
            auth_context=AuthContext.manager("fleet.manager@example.com"),
        )
        # When an external session is provided, save_persistent_app_state must flush, NOT commit prematurely
        assert spy_flush.await_count >= 1
        assert spy_commit.await_count == 0

    await async_db_session.commit()

    loaded = await load_persistent_app_state(
        session=async_db_session, auth_context=_DRV_CTX
    )
    assert loaded is not None
    l_fleet, l_drivers, _l_sys, _l_dates, l_cfg, l_res = loaded
    assert len(l_fleet) == len(fleet)
    assert len(l_drivers) == len(drivers)
    assert l_cfg.freeze_before_day_idx == 2
    alex = next(d for d in l_drivers if d.name == "Alex")
    assert alex.unavailable_days == [1, 5]
    assert alex.preferred_vehicles == ["102", "103"]
    assert l_res.status == sched_res.status


@pytest.mark.asyncio
async def test_load_persistent_app_state_and_init_session_state_read_error_safety(
    fake_session_state: AttrDict,
) -> None:
    """Verifies read errors raise in `load_persistent_app_state` and never trigger destructive DB overwrites in `_init_session_state`."""
    broken_session = MagicMock()
    broken_session.execute = AsyncMock(
        side_effect=ConnectionError("Neon DB unreachable")
    )

    with pytest.raises(ConnectionError):
        await load_persistent_app_state(session=broken_session, auth_context=_DRV_CTX)

    assert (
        await load_persistent_app_state(
            session=broken_session, raise_on_error=False, auth_context=_DRV_CTX
        )
        is None
    )

    # Simulate DB read failure during _init_session_state -> must NOT call save_persistent_app_state_sync
    with (
        patch.object(st, "session_state", fake_session_state),
        patch.object(
            sm_mod,
            "load_persistent_app_state_sync",
            side_effect=RuntimeError("Transient DB timeout"),
        ) as mock_load,
        patch.object(sm_mod, "save_persistent_app_state_sync") as mock_save,
        patch.object(sm_mod, "_refresh_session_cache_from_db") as mock_refresh,
    ):
        sm_mod._init_session_state(auth_context=_DRV_CTX)
        mock_load.assert_called_once()
        mock_save.assert_not_called()
        mock_refresh.assert_not_called()
        assert fake_session_state.get("db_read_error") is True
        assert fake_session_state.get("initialized_from_disk") is False
        assert "schedule_result" in fake_session_state


@pytest.mark.asyncio
async def test_archive_current_schedule_and_fairness_priority_boosts(
    async_db_session: AsyncSession,
) -> None:
    """Verifies `archive_current_schedule`, `load_schedule_history`, and `apply_historical_priority_boosts`."""
    fleet = get_default_fleet()
    drivers = get_default_drivers()
    res = build_control_panel_baseline_result(
        fleet, drivers, SystemConstraintParams(), CycleDateConfig(), SolverConfig()
    )

    with patch.object(
        async_db_session, "commit", wraps=async_db_session.commit
    ) as spy_commit:
        rec = await archive_current_schedule(
            result=res,
            cycle_label="Cycle Nov 8 – Nov 21, 2026",
            notes="Test archive",
            session=async_db_session,
            auth_context=AuthContext.manager("fleet.manager@example.com"),
        )
        # External session passed -> must not commit prematurely
        assert spy_commit.await_count == 0
        assert rec.cycle_label == "Cycle Nov 8 – Nov 21, 2026"

    await async_db_session.commit()

    history = await load_schedule_history(
        session=async_db_session, auth_context=_MGR_CTX
    )
    assert len(history) >= 2  # Seed record + newly archived record
    assert any(h.cycle_label == "Cycle Nov 8 – Nov 21, 2026" for h in history)

    seed_rec = next(h for h in history if h.record_id == "cycle-2026-10-11")
    boosted_drivers = apply_historical_priority_boosts(
        get_default_drivers(), seed_rec, all_records=history
    )
    casey = next(d for d in boosted_drivers if d.name == "Casey")
    assert casey.priority_boost is True


@pytest.mark.parametrize(
    ("role_label", "ctx", "allow_state", "allow_history"),
    [
        ("unauthenticated", _UNAUTH_CTX, False, False),
        ("driver", _DRV_CTX, True, False),
        ("manager", _MGR_CTX, True, True),
    ],
)
@pytest.mark.asyncio
async def test_history_and_state_loads_enforce_3_role_rbac(
    role_label: str,
    ctx: AuthContext,
    allow_state: bool,
    allow_history: bool,
    async_db_session: AsyncSession,
) -> None:
    """
    Verifies `load_persistent_app_state` requires passcode (even with `raise_on_error=False`)
    and `load_schedule_history` requires Manager (preventing unauthenticated seed writes).
    """
    from sqlalchemy import select

    if allow_state:
        assert (
            await load_persistent_app_state(
                session=async_db_session, raise_on_error=False, auth_context=ctx
            )
            is None
        )
    else:
        with pytest.raises(AuthorizationError):
            await load_persistent_app_state(
                session=async_db_session, raise_on_error=False, auth_context=ctx
            )

    if allow_history:
        rows = await load_schedule_history(session=async_db_session, auth_context=ctx)
        assert len(rows) >= 1
    else:
        with pytest.raises(AuthorizationError):
            await load_schedule_history(session=async_db_session, auth_context=ctx)
        # Denied caller must NOT have triggered the empty-table seed write
        seeded = (
            (await async_db_session.execute(select(HistoricalCycleRecordORM)))
            .scalars()
            .all()
        )
        assert seeded == [], f"{role_label} must not trigger archive seeding"


@pytest.mark.asyncio
async def test_archive_excludes_called_out_shifts_and_reload_preserves_called_out_entries(
    async_db_session: AsyncSession,
) -> None:
    """
    Verifies `H11`:
    1. `archive_current_schedule` excludes `"CALLED OUT (Morning)"` from `driver_shift_counts`
       via `is_worked_driver_lookup_entry()`.
    2. `load_persistent_app_state` merges called-out entries from `driver_lookup_serialized`
       even when `AssignmentRecordORM` is non-empty.
    """
    fleet = get_default_fleet()
    drivers = get_default_drivers()
    sys_params = SystemConstraintParams()
    cycle_dates = CycleDateConfig()
    config = SolverConfig()
    res = build_control_panel_baseline_result(
        fleet, drivers, sys_params, cycle_dates, config
    )

    # Set Alex to work day 0 and be called out on day 1; clear all other days for Alex
    alex_days = [t for (d, t) in list(res.driver_lookup.keys()) if d == "Alex"]
    for t in alex_days:
        res.driver_lookup[("Alex", t)] = ("OFF", "—")
    res.driver_lookup[("Alex", 0)] = ("Morning", "102")
    res.driver_lookup[("Alex", 1)] = ("CALLED OUT (Morning)", "102")
    res.grid_lookup[(1, "102", "Morning")] = "CALLED OUT: Alex"
    res.assignments = [
        a for a in res.assignments if not (a.driver == "Alex" and a.day_idx == 1)
    ]

    # 1. Archive must count only 1 worked shift for Alex (excluding called-out day 1)
    rec = await archive_current_schedule(
        result=res,
        cycle_label="Callout Equity Check",
        session=async_db_session,
        auth_context=_MGR_CTX,
    )
    assert rec.driver_shift_counts["Alex"] == 1

    # 2. Save primary state with non-empty assignments + called-out driver_lookup_serialized
    await save_persistent_app_state(
        fleet=fleet,
        drivers=drivers,
        system_params=sys_params,
        cycle_dates=cycle_dates,
        config=config,
        schedule_result=res,
        session=async_db_session,
        auth_context=_MGR_CTX,
    )
    await async_db_session.commit()

    meta1 = await async_db_session.get(
        ActiveScheduleMetadataORM, PRIMARY_ACTIVE_META_ID
    )
    assert meta1 is not None
    assert meta1.driver_lookup_serialized["Alex|1"] == ["CALLED OUT (Morning)", "102"]

    loaded = await load_persistent_app_state(
        session=async_db_session, auth_context=_DRV_CTX
    )
    assert loaded is not None
    _, _, _, _, _, reloaded_res = loaded
    assert len(reloaded_res.assignments) > 0
    assert reloaded_res.driver_lookup[("Alex", 1)] == ("CALLED OUT (Morning)", "102")


def test_requirements_txt_manifest_integrity() -> None:
    """Verifies `requirements.txt` and `pyproject.toml` runtime dependencies have valid syntax, no duplicates, and exact parity."""
    req_lines = [
        line.strip()
        for line in (REPO_ROOT / "requirements.txt")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    req_parsed = [Requirement(line) for line in req_lines]
    req_names = [r.name.lower() for r in req_parsed]
    assert len(req_names) == len(set(req_names))

    pyproject_data = tomllib.loads(
        (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    )
    pyproject_deps = pyproject_data["project"]["dependencies"]
    py_parsed = [Requirement(dep) for dep in pyproject_deps]
    py_names = [r.name.lower() for r in py_parsed]
    assert len(py_names) == len(set(py_names))

    def _normalize(reqs: list[Requirement]) -> dict[str, tuple[tuple[str, ...], str]]:
        return {
            r.name.lower(): (
                tuple(sorted(e.lower() for e in r.extras)),
                str(r.specifier),
            )
            for r in reqs
        }

    assert _normalize(req_parsed) == _normalize(py_parsed)
    assert "pytest" not in req_names
    assert "pyinstaller" not in req_names
    assert "python-dotenv" in req_names
    assert "alembic" in req_names


def test_driver_profile_hard_min_wkly_defaults_and_clamping() -> None:
    """Verifies `DriverProfile.hard_min_wkly` defaults to 2 and clamps to `0 <= hard_min_wkly <= min_wkly`."""
    regular = DriverProfile(
        name="Alex",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=5,
        min_wkly=3,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
    )
    assert regular.hard_min_wkly == 2

    clamped_high = DriverProfile(
        name="Taylor",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=5,
        min_wkly=3,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
        hard_min_wkly=5,
    )
    assert clamped_high.hard_min_wkly == 3

    clamped_low = DriverProfile(
        name="Jordan",
        shift_type="Afternoon",
        status="Active",
        avail_days_per_wk=5,
        min_wkly=3,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
        hard_min_wkly=-2,
    )
    assert clamped_low.hard_min_wkly == 0

    fill_in = DriverProfile(
        name="FillInOne",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=7,
        min_wkly=0,
        max_wkly=5,
        target_2wk=0,
        target_w1=0,
        target_w2=0,
        is_fill_in=True,
    )
    assert fill_in.hard_min_wkly == 0


def test_solver_config_rank_fields_defaults_and_clamping() -> None:
    """Verifies `SolverConfig` rank-priority defaults (`D-013a`, `D-013c`) and non-negative weight clamping."""
    cfg = SolverConfig()
    assert cfg.use_rank_priority_mode is True
    assert cfg.weight_tier2_soft_max_excess == 180000
    assert cfg.weight_hard_floor_shortfall == 80000
    assert cfg.weight_soft_min_shortfall == 35000
    assert cfg.weight_rank_priority_bonus == 4000

    clamped = SolverConfig(
        use_rank_priority_mode=False,
        weight_tier2_soft_max_excess=-10,
        weight_hard_floor_shortfall=-5,
        weight_soft_min_shortfall=-1,
        weight_rank_priority_bonus=-100,
    )
    assert clamped.use_rank_priority_mode is False
    assert clamped.weight_tier2_soft_max_excess == 0
    assert clamped.weight_hard_floor_shortfall == 0
    assert clamped.weight_soft_min_shortfall == 0
    assert clamped.weight_rank_priority_bonus == 0


@pytest.mark.asyncio
async def test_driver_profile_and_solver_config_orm_rank_roundtrip_and_constraints(
    async_db_session: AsyncSession,
) -> None:
    """Verifies `hard_min_wkly` and `SolverConfig` rank fields round-trip and enforce DB constraints."""
    fleet = get_default_fleet()
    drivers = get_default_drivers()
    for drv in drivers:
        if drv.name == "Alex":
            drv.hard_min_wkly = 1
        elif drv.name == "Taylor":
            drv.min_wkly = 0
            drv.is_fill_in = True
            drv.hard_min_wkly = 0

    sys_params = SystemConstraintParams()
    cycle_dates = CycleDateConfig()
    config = SolverConfig(
        use_rank_priority_mode=False,
        weight_tier2_soft_max_excess=190000,
        weight_hard_floor_shortfall=85000,
        weight_soft_min_shortfall=40000,
        weight_rank_priority_bonus=4500,
    )
    sched_res = build_control_panel_baseline_result(
        fleet, drivers, sys_params, cycle_dates, config
    )

    await save_persistent_app_state(
        fleet=fleet,
        drivers=drivers,
        system_params=sys_params,
        cycle_dates=cycle_dates,
        config=config,
        schedule_result=sched_res,
        session=async_db_session,
        auth_context=_MGR_CTX,
    )
    await async_db_session.commit()

    loaded = await load_persistent_app_state(
        session=async_db_session, auth_context=_DRV_CTX
    )
    assert loaded is not None
    _, l_drivers, _, _, l_cfg, _ = loaded
    alex = next(d for d in l_drivers if d.name == "Alex")
    taylor = next(d for d in l_drivers if d.name == "Taylor")
    assert alex.hard_min_wkly == 1
    assert taylor.hard_min_wkly == 0
    assert l_cfg.use_rank_priority_mode is False
    assert l_cfg.weight_tier2_soft_max_excess == 190000
    assert l_cfg.weight_hard_floor_shortfall == 85000
    assert l_cfg.weight_soft_min_shortfall == 40000
    assert l_cfg.weight_rank_priority_bonus == 4500

    # Omitted hard_min_wkly on a min_wkly=0 Fill-In ORM insert clamps to 0 via context-sensitive default
    omitted_fill_in = DriverProfileORM(
        name="OmittedFillIn",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=7,
        min_wkly=0,
        max_wkly=5,
        target_2wk=0,
        target_w1=0,
        target_w2=0,
    )
    async_db_session.add(omitted_fill_in)
    await async_db_session.flush()
    assert omitted_fill_in.hard_min_wkly == 0

    # Explicit invalid hard_min_wkly > min_wkly must fail CheckConstraint
    async with async_db_session.begin_nested():
        async_db_session.add(
            DriverProfileORM(
                name="InvalidFloorDriver",
                shift_type="Morning",
                status="Active",
                avail_days_per_wk=5,
                min_wkly=2,
                max_wkly=5,
                target_2wk=6,
                target_w1=3,
                target_w2=3,
                hard_min_wkly=3,
            )
        )
        with pytest.raises(IntegrityError):
            await async_db_session.flush()

    # Negative rank weight on SolverConfigORM must fail CheckConstraint
    async with async_db_session.begin_nested():
        async_db_session.add(
            SolverConfigORM(
                id=99,
                weight_hard_floor_shortfall=-1,
            )
        )
        with pytest.raises(IntegrityError):
            await async_db_session.flush()


@pytest.mark.asyncio
async def test_callout_and_tardiness_excused_parity_constraints(
    async_db_session: AsyncSession,
) -> None:
    """Verifies `is_excused` <-> `incident_category` defaults, valid categories, and parity CheckConstraints."""
    default_co = CallOutRecordORM(
        week_of="2026-10-25",
        day_idx=0,
        day_label="Sun 25th",
        calendar_date="2026-10-25",
        vehicle="101",
        shift="Morning",
        driver="Alex",
    )
    excused_co = CallOutRecordORM(
        week_of="2026-10-25",
        day_idx=1,
        day_label="Mon 26th",
        calendar_date="2026-10-26",
        vehicle="101",
        shift="Morning",
        driver="Alex",
        is_excused=True,
        incident_category="excused_pto",
    )
    default_td = TardinessRecordORM(
        week_of="2026-10-25",
        day_idx=0,
        day_label="Sun 25th",
        calendar_date="2026-10-25",
        vehicle="102",
        shift="Morning",
        driver="Taylor",
    )
    excused_td = TardinessRecordORM(
        week_of="2026-10-25",
        day_idx=1,
        day_label="Mon 26th",
        calendar_date="2026-10-26",
        vehicle="102",
        shift="Morning",
        driver="Taylor",
        is_excused=True,
        incident_category="excused_tardy",
    )
    async_db_session.add_all([default_co, excused_co, default_td, excused_td])
    await async_db_session.flush()

    assert default_co.to_dict()["isExcused"] is False
    assert default_co.to_dict()["incidentCategory"] == "unexcused_callout"
    assert excused_co.to_dict()["isExcused"] is True
    assert excused_co.to_dict()["incidentCategory"] == "excused_pto"
    assert default_td.to_dict()["isExcused"] is False
    assert default_td.to_dict()["incidentCategory"] == "unexcused_tardy"
    assert excused_td.to_dict()["isExcused"] is True
    assert excused_td.to_dict()["incidentCategory"] == "excused_tardy"

    # Mismatched CallOutRecordORM parity (is_excused=True with unexcused_callout)
    async with async_db_session.begin_nested():
        async_db_session.add(
            CallOutRecordORM(
                week_of="2026-10-25",
                day_idx=2,
                day_label="Tue 27th",
                calendar_date="2026-10-27",
                vehicle="101",
                shift="Morning",
                driver="Alex",
                is_excused=True,
                incident_category="unexcused_callout",
            )
        )
        with pytest.raises(IntegrityError):
            await async_db_session.flush()

    # Mismatched CallOutRecordORM parity (is_excused=False with excused_sick)
    async with async_db_session.begin_nested():
        async_db_session.add(
            CallOutRecordORM(
                week_of="2026-10-25",
                day_idx=3,
                day_label="Wed 28th",
                calendar_date="2026-10-28",
                vehicle="101",
                shift="Morning",
                driver="Alex",
                is_excused=False,
                incident_category="excused_sick",
            )
        )
        with pytest.raises(IntegrityError):
            await async_db_session.flush()

    # Mismatched TardinessRecordORM parity (is_excused=True with unexcused_tardy)
    async with async_db_session.begin_nested():
        async_db_session.add(
            TardinessRecordORM(
                week_of="2026-10-25",
                day_idx=2,
                day_label="Tue 27th",
                calendar_date="2026-10-27",
                vehicle="102",
                shift="Morning",
                driver="Taylor",
                is_excused=True,
                incident_category="unexcused_tardy",
            )
        )
        with pytest.raises(IntegrityError):
            await async_db_session.flush()


@pytest.mark.asyncio
async def test_normalized_ranking_tables_constraints_and_roster_reload_survival(
    async_db_session: AsyncSession,
) -> None:
    """Verifies the 4 normalized ranking ORM tables, their constraints, and survival across `delete(DriverProfileORM)`."""
    # Seed a driver profile to verify delete(DriverProfileORM) does not cascade into ranking tables
    async_db_session.add(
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
    policy = RankingPolicyConfigORM(id=1)
    metric = RankingMetricDefinitionORM(
        metric_key="safety_score",
        display_name="Safety Score",
        is_builtin=False,
        is_active=True,
        weight=25.0,
        direction="higher_is_better",
        normalization_mode="percent_0_100",
        display_order=10,
    )
    async_db_session.add_all([policy, metric])
    await async_db_session.flush()

    val = DriverRankingValueORM(
        driver_name="Alex",
        metric_key="safety_score",
        numeric_value=94.5,
        updated_by="fleet.manager@example.com",
    )
    override = DriverRankOverrideORM(
        driver_name="Alex",
        manual_rank=1,
        override_reason="Senior lead trainer",
        updated_by="fleet.manager@example.com",
    )
    async_db_session.add_all([val, override])
    await async_db_session.commit()

    # Verify policy defaults
    loaded_policy = await async_db_session.get(RankingPolicyConfigORM, 1)
    assert loaded_policy is not None
    assert loaded_policy.enabled is True
    assert loaded_policy.tier1_reliability_threshold == 95.0
    assert loaded_policy.tier2_floor_reliability_pct == 70.0
    assert loaded_policy.tardy_weight == 0.5
    assert loaded_policy.lookback_days == 60
    assert loaded_policy.min_scheduled_shifts_for_tier2 == 5
    assert loaded_policy.legacy_review_acknowledged is False

    # Verify delete(DriverProfileORM) preserves driver_ranking_values and driver_rank_overrides
    await async_db_session.execute(delete(DriverProfileORM))
    await async_db_session.commit()

    surviving_vals = (
        (await async_db_session.execute(select(DriverRankingValueORM))).scalars().all()
    )
    surviving_overrides = (
        (await async_db_session.execute(select(DriverRankOverrideORM))).scalars().all()
    )
    assert len(surviving_vals) == 1
    assert surviving_vals[0].driver_name == "Alex"
    assert surviving_vals[0].numeric_value == 94.5
    assert len(surviving_overrides) == 1
    assert surviving_overrides[0].driver_name == "Alex"
    assert surviving_overrides[0].manual_rank == 1

    # Verify CheckConstraints reject invalid rows
    async with async_db_session.begin_nested():
        async_db_session.add(RankingPolicyConfigORM(id=2))
        with pytest.raises(IntegrityError):
            await async_db_session.flush()

    async with async_db_session.begin_nested():
        async_db_session.add(
            RankingMetricDefinitionORM(
                metric_key="bad_norm",
                display_name="Bad Norm",
                normalization_mode="invalid_mode",
            )
        )
        with pytest.raises(IntegrityError):
            await async_db_session.flush()

    async with async_db_session.begin_nested():
        async_db_session.add(
            DriverRankOverrideORM(
                driver_name="Taylor",
                manual_rank=0,
                override_reason="Invalid rank",
            )
        )
        with pytest.raises(IntegrityError):
            await async_db_session.flush()

    async with async_db_session.begin_nested():
        async_db_session.add(
            DriverRankOverrideORM(
                driver_name="Taylor",
                manual_rank=2,
                override_reason="   ",
            )
        )
        with pytest.raises(IntegrityError):
            await async_db_session.flush()

    # Case-insensitive unique index on driver_rank_overrides.driver_name
    async with async_db_session.begin_nested():
        async_db_session.add(
            DriverRankOverrideORM(
                driver_name="alex",
                manual_rank=2,
                override_reason="Duplicate case-insensitive name",
            )
        )
        with pytest.raises(IntegrityError):
            await async_db_session.flush()

    # Verify FK on metric_key cascades when custom metric is deleted
    await async_db_session.execute(
        delete(RankingMetricDefinitionORM).where(
            RankingMetricDefinitionORM.metric_key == "safety_score"
        )
    )
    await async_db_session.commit()
    remaining_vals = (
        (await async_db_session.execute(select(DriverRankingValueORM))).scalars().all()
    )
    assert remaining_vals == []


@pytest.mark.asyncio
async def test_tardiness_excused_crud_parity_and_rbac(
    async_db_session: AsyncSession,
    fake_session_state: AttrDict,
) -> None:
    """Verifies excused tardiness CRUD, parity validation, 1-click toggle, and fail-closed RBAC."""
    import streamlit as st

    import src.attendance_service as att_mod
    from src.auth import AuthContext, AuthorizationError

    mgr_ctx = AuthContext.manager("fleet.manager@example.com")
    drv_ctx = AuthContext.driver(
        passcode_version=1,
        driver_name="Alex",
        driver_pin_verified=True,
        driver_pin_version=1,
    )
    unauth_ctx = AuthContext.unauthenticated()

    # Poison session_state to prove fail-closed when auth_context is None
    fake_session_state["is_manager_mode"] = True
    fake_session_state["manager_email"] = "fleet.manager@example.com"
    fake_session_state["passcode_authenticated"] = True

    with patch.object(st, "session_state", fake_session_state):
        # 1. Manager logs default unexcused tardy
        unexcused = await att_mod._db_record_tardiness(
            "2026-10-26",
            "Alex",
            "102",
            "Morning",
            day_idx=1,
            week_of="2026-10-25",
            notes="10 min late",
            session=async_db_session,
            auth_context=mgr_ctx,
        )
        assert unexcused["isExcused"] is False
        assert unexcused["incidentCategory"] == "unexcused_tardy"

        # 2. Manager logs explicit excused tardy
        excused = await att_mod._db_record_tardiness(
            "2026-10-27",
            "Alex",
            "102",
            "Morning",
            day_idx=2,
            week_of="2026-10-25",
            notes="Approved traffic delay",
            is_excused=True,
            incident_category="excused_tardy",
            session=async_db_session,
            auth_context=mgr_ctx,
        )
        assert excused["isExcused"] is True
        assert excused["incidentCategory"] == "excused_tardy"

        # 3. Parity violations raise ValueError / TypeError
        with pytest.raises(ValueError, match="unexcused_tardy"):
            await att_mod._db_record_tardiness(
                "2026-10-28",
                "Alex",
                "102",
                "Morning",
                is_excused=False,
                incident_category="excused_tardy",
                session=async_db_session,
                auth_context=mgr_ctx,
            )
        with pytest.raises(ValueError, match="excused_tardy"):
            await att_mod._db_record_tardiness(
                "2026-10-28",
                "Alex",
                "102",
                "Morning",
                is_excused=True,
                incident_category="excused_sick",
                session=async_db_session,
                auth_context=mgr_ctx,
            )

        # 4. 1-click toggle by ID and by natural key
        toggled = await att_mod._db_update_tardiness_excused(
            unexcused["id"],
            is_excused=True,
            session=async_db_session,
            auth_context=mgr_ctx,
        )
        assert toggled["id"] == unexcused["id"]
        assert toggled["isExcused"] is True
        assert toggled["incidentCategory"] == "excused_tardy"

        toggled_back = await att_mod.update_tardiness_excused(
            None,
            is_excused=False,
            calendar_date_iso="2026-10-26",
            driver_name="alex",
            vehicle_id="102",
            shift_key="Morning",
            session=async_db_session,
            auth_context=mgr_ctx,
        )
        assert toggled_back["id"] == unexcused["id"]
        assert toggled_back["isExcused"] is False
        assert toggled_back["incidentCategory"] == "unexcused_tardy"

        with pytest.raises(LookupError, match="999999"):
            await att_mod._db_update_tardiness_excused(
                999999,
                is_excused=True,
                session=async_db_session,
                auth_context=mgr_ctx,
            )

        # 5. Fail-closed RBAC: None, Unauthenticated, and Driver denied
        for denied_ctx in (None, unauth_ctx, drv_ctx):
            with pytest.raises(AuthorizationError):
                await att_mod._db_record_tardiness(
                    "2026-10-29",
                    "Alex",
                    "102",
                    "Morning",
                    is_excused=True,
                    session=async_db_session,
                    auth_context=denied_ctx,
                )
            with pytest.raises(AuthorizationError):
                await att_mod._db_update_tardiness_excused(
                    unexcused["id"],
                    is_excused=True,
                    session=async_db_session,
                    auth_context=denied_ctx,
                )


def test_list_scheduled_shifts_for_date_and_excused_rolling_metrics(
    tmp_path: Path,
    fake_session_state: AttrDict,
) -> None:
    """Verifies Daily Quick-Log shift listing (including vacated call-outs) and denominator-excluding excused metrics against real SQLite collaborators."""
    from contextlib import asynccontextmanager
    from datetime import date

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    import src.attendance_service as att_mod
    import src.swap_routes as sr_mod
    from src.database import Base, CycleDateConfigORM
    from src.models import OPEN_SHIFT_LABEL, ScheduleResult, VehicleSpec

    mgr_ctx = AuthContext.manager("fleet.manager@example.com")
    drv_ctx = AuthContext.driver(
        passcode_version=1,
        driver_name="Alex",
        driver_pin_verified=True,
        driver_pin_version=1,
    )
    unauth_ctx = AuthContext.unauthenticated()

    week1_start = date(2026, 10, 25)
    cd = CycleDateConfig(week1_start=week1_start, cycle_length_days=14)
    fleet = [
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2),
        VehicleSpec(vehicle_id="103", status="Active", shifts_per_day=2),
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
        ),
        DriverProfile(
            name="Taylor",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
        ),
    ]
    # Alex scheduled 5 days (Sun Oct 25..Thu Oct 29), Taylor scheduled 4 days (Sun..Wed).
    # Day 1 (Oct 26) for Alex is vacated to OPEN_SHIFT_LABEL so list_scheduled_shifts_for_date
    # exercises its vacated-slot call-out branch alongside Taylor's on-grid call-out.
    grid: dict[tuple[int, str, str], str] = {
        (0, "102", "Morning"): "Alex",
        (1, "102", "Morning"): OPEN_SHIFT_LABEL,
        (2, "102", "Morning"): "Alex",
        (3, "102", "Morning"): "Alex",
        (4, "102", "Morning"): "Alex",
        (0, "103", "Afternoon"): "Taylor",
        (1, "103", "Afternoon"): "Taylor",
        (2, "103", "Afternoon"): "Taylor",
        (3, "103", "Afternoon"): "Taylor",
    }
    res = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.1,
        fleet=fleet,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        driver_profiles=drivers,
        assignments=[],
        grid_lookup=grid,
        driver_lookup={},
        config=SolverConfig(),
    )

    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'attendance_metrics.db').as_posix()}"

    @asynccontextmanager
    async def _sqlite_db_ctx():
        engine = create_async_engine(db_url)
        try:
            sf = async_sessionmaker(
                bind=engine, class_=AsyncSession, expire_on_commit=False
            )
            async with sf() as sess:
                yield sess
        finally:
            await engine.dispose()

    async def _seed_real_incidents() -> None:
        engine = create_async_engine(db_url)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
        finally:
            await engine.dispose()

        async with _sqlite_db_ctx() as seed_sess:
            seed_sess.add(CycleDateConfigORM.from_domain(cd))
            seed_sess.add(
                ActiveScheduleMetadataORM(
                    id=PRIMARY_ACTIVE_META_ID,
                    status="OPTIMAL",
                    grid_lookup_serialized={
                        "1|102|Morning": "Alex",
                        "1|103|Afternoon": "Taylor",
                    },
                    driver_lookup_serialized={},
                )
            )
            await seed_sess.commit()

        # Alex: 1 excused call-out (vacated_to_open=True on Oct 26) + 1 excused tardy (Oct 27)
        await sr_mod._execute_mark_slot_called_out(
            1,
            "102",
            "Morning",
            "Alex",
            vacate_to_open=True,
            is_excused=True,
            incident_category="excused_sick",
            notes="Doctor note",
            auth_context=mgr_ctx,
        )
        await att_mod._db_record_tardiness(
            "2026-10-27",
            "Alex",
            "102",
            "Morning",
            day_idx=2,
            week_of="2026-10-25",
            notes="Approved delay",
            is_excused=True,
            incident_category="excused_tardy",
            auth_context=mgr_ctx,
        )
        # Taylor: 1 unexcused call-out (Oct 26) + 1 unexcused tardy (Oct 27)
        await sr_mod._execute_mark_slot_called_out(
            1,
            "103",
            "Afternoon",
            "Taylor",
            vacate_to_open=False,
            is_excused=False,
            incident_category="unexcused_callout",
            notes="No-show",
            auth_context=mgr_ctx,
        )
        await att_mod._db_record_tardiness(
            "2026-10-27",
            "Taylor",
            "103",
            "Afternoon",
            day_idx=2,
            week_of="2026-10-25",
            notes="Late 20m",
            is_excused=False,
            incident_category="unexcused_tardy",
            auth_context=mgr_ctx,
        )

    # RBAC check on list_scheduled_shifts_for_date
    blocks = [("Active Cycle", res, True)]
    for denied_ctx in (None, unauth_ctx, drv_ctx):
        with pytest.raises(AuthorizationError):
            att_mod.list_scheduled_shifts_for_date(
                "2026-10-26", blocks, auth_context=denied_ctx
            )

    fake_session_state.fleet = fleet
    fake_session_state.drivers = drivers
    fake_session_state.schedule_result = res
    fake_session_state.stacked_blocks_raw = []
    fake_session_state.history_records = []
    fake_session_state.archive_snapshots_map = {}

    with (
        patch.object(st, "session_state", fake_session_state),
        patch.object(att_mod, "_pacific_today", return_value=date(2026, 10, 29)),
        patch.object(sr_mod, "init_db", AsyncMock()),
        patch.object(sr_mod, "get_db_session", _sqlite_db_ctx),
        patch.object(att_mod, "init_db", AsyncMock()),
        patch.object(att_mod, "get_db_session", _sqlite_db_ctx),
        patch.object(att_mod, "run_async", side_effect=asyncio.run),
    ):
        asyncio.run(_seed_real_incidents())
        metrics = att_mod._compute_rolling_callout_metrics(
            window_days=60,
            include_future_cycle_days=False,
            auth_context=mgr_ctx,
        )

    # Verify Daily Quick-Log roster sheet on 2026-10-26 (Alex recovered via vacated call-out branch!)
    quick_rows = att_mod.list_scheduled_shifts_for_date(
        "2026-10-26",
        blocks,
        callout_events=metrics["callout_events"],
        tardy_events=metrics["tardy_events"],
        auth_context=mgr_ctx,
    )
    assert [(r["driver"], r["base_shift"], r["status"]) for r in quick_rows] == [
        ("Alex", "Morning", "Excused Absence"),
        ("Taylor", "Afternoon", "Called Out"),
    ]

    # Verify denominator-excluding attendance_summaries
    summaries = metrics["attendance_summaries"]
    assert summaries["Alex"].total_scheduled_shifts == 5
    assert summaries["Alex"].excused_callouts == 1
    assert summaries["Alex"].unexcused_callouts == 0
    assert summaries["Alex"].excused_tardies == 1
    assert summaries["Alex"].effective_scheduled_shifts == 4

    assert summaries["Taylor"].total_scheduled_shifts == 4
    assert summaries["Taylor"].unexcused_callouts == 1
    assert summaries["Taylor"].unexcused_tardies == 1
    assert summaries["Taylor"].effective_scheduled_shifts == 4

    # Verify legacy driver_rows keys preserved & excused reliability math updated
    rows_by_drv = {r["Driver"]: r for r in metrics["driver_rows"]}
    expected_legacy_keys = {
        "Driver",
        "Shift Window",
        "Scheduled Shifts",
        "Shifts Worked",
        "Call-Outs",
        "Call-Out %",
        "Tardies",
        "Tardy %",
        "Attendance Reliability %",
        "On-Time %",
        "Call-Out Dates & Notes",
        "Tardy Dates & Notes",
    }
    assert expected_legacy_keys.issubset(rows_by_drv["Alex"].keys())
    assert rows_by_drv["Alex"]["Attendance Reliability %"] == 100.0
    assert rows_by_drv["Alex"]["On-Time %"] == 100.0
    assert rows_by_drv["Alex"]["Excused Call-Outs"] == 1
    assert rows_by_drv["Alex"]["Effective Scheduled Shifts"] == 4
    assert rows_by_drv["Taylor"]["Attendance Reliability %"] == 75.0
    assert rows_by_drv["Taylor"]["Unexcused Call-Outs"] == 1


@pytest.mark.parametrize(
    ("first_excused", "second_excused"),
    [(False, True), (True, False)],
    ids=["unexcused_then_excused", "excused_then_unexcused"],
)
def test_conflicting_attendance_records_match_between_attendance_ui_and_ranking_store_in_both_orders(
    tmp_path: Path,
    fake_session_state: AttrDict,
    first_excused: bool,
    second_excused: bool,
) -> None:
    """Conflicting records on the same (date, driver, base_shift) across vehicles resolve deterministically to the latest (created_at, id) in BOTH attendance_service and ranking_store."""
    from contextlib import asynccontextmanager
    from datetime import UTC, date, datetime, timedelta
    from typing import Any
    from unittest.mock import AsyncMock, patch

    import streamlit as st
    from sqlalchemy.ext.asyncio import (
        AsyncSession,
        async_sessionmaker,
        create_async_engine,
    )

    from src import attendance_service as att_mod
    from src import ranking_store as rs_mod
    from src import swap_routes as sr_mod
    from src.auth import AuthContext
    from src.database import (
        Base,
        CallOutRecordORM,
        CycleDateConfigORM,
        TardinessRecordORM,
    )
    from src.models import (
        CycleDateConfig,
        DriverProfile,
        ScheduleResult,
        SolverConfig,
        SystemConstraintParams,
        VehicleSpec,
    )

    db_path = tmp_path / f"conflict_{first_excused}_{second_excused}.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    mgr_ctx = AuthContext.manager("fleet.manager@example.com")

    @asynccontextmanager
    async def _db_ctx():
        async with maker() as s:
            yield s

    t1 = datetime(2026, 10, 26, 10, 0, 0, tzinfo=UTC)
    t2 = t1 + timedelta(minutes=5)

    async def _seed() -> tuple[int, int]:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with maker() as s:
            s.add(
                CycleDateConfigORM(
                    id=1, week1_start=date(2026, 10, 25), cycle_length_days=14
                )
            )
            co1 = CallOutRecordORM(
                week_of="2026-10-25",
                day_idx=1,
                day_label="Mon 26th",
                calendar_date="2026-10-26",
                vehicle="101",
                shift="Morning",
                driver="Alex",
                is_excused=first_excused,
                incident_category="excused_sick"
                if first_excused
                else "unexcused_callout",
                created_at=t1,
            )
            co2 = CallOutRecordORM(
                week_of="2026-10-25",
                day_idx=1,
                day_label="Mon 26th",
                calendar_date="2026-10-26",
                vehicle="102",
                shift="Morning",
                driver="Alex",
                is_excused=second_excused,
                incident_category="excused_sick"
                if second_excused
                else "unexcused_callout",
                created_at=t2,
            )
            td1 = TardinessRecordORM(
                week_of="2026-10-25",
                day_idx=2,
                day_label="Tue 27th",
                calendar_date="2026-10-27",
                vehicle="101",
                shift="Morning",
                driver="Alex",
                is_excused=first_excused,
                incident_category="excused_tardy"
                if first_excused
                else "unexcused_tardy",
                created_at=t1,
            )
            td2 = TardinessRecordORM(
                week_of="2026-10-25",
                day_idx=2,
                day_label="Tue 27th",
                calendar_date="2026-10-27",
                vehicle="102",
                shift="Morning",
                driver="Alex",
                is_excused=second_excused,
                incident_category="excused_tardy"
                if second_excused
                else "unexcused_tardy",
                created_at=t2,
            )
            s.add_all([co1, co2, td1, td2])
            await s.commit()
            return int(co1.id), int(td1.id)

    co1_id, td1_id = asyncio.run(_seed())
    cd = CycleDateConfig(week1_start=date(2026, 10, 25), cycle_length_days=14)
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2),
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2),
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
        )
    ]
    res = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.1,
        fleet=fleet,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        driver_profiles=drivers,
        assignments=[],
        grid_lookup={},
        driver_lookup={},
        config=SolverConfig(),
    )
    fake_session_state.fleet = fleet
    fake_session_state.drivers = drivers
    fake_session_state.schedule_result = res
    fake_session_state.stacked_blocks_raw = []
    fake_session_state.history_records = []
    fake_session_state.archive_snapshots_map = {}

    async def _load_rank_summary() -> Any:
        async with maker() as s:
            return await rs_mod._load_db_attendance_summaries(
                s,
                lookback_days=60,
                as_of_date=date(2026, 10, 29),
                auth_context=mgr_ctx,
            )

    async def _load_rank_summary_denied() -> Any:
        async with maker() as s:
            return await rs_mod._load_db_attendance_summaries(
                s, lookback_days=60, as_of_date=date(2026, 10, 29)
            )

    with (
        patch.object(st, "session_state", fake_session_state),
        patch.object(att_mod, "_pacific_today", return_value=date(2026, 10, 29)),
        patch.object(sr_mod, "init_db", AsyncMock()),
        patch.object(sr_mod, "get_db_session", _db_ctx),
        patch.object(att_mod, "init_db", AsyncMock()),
        patch.object(att_mod, "get_db_session", _db_ctx),
        patch.object(att_mod, "run_async", side_effect=asyncio.run),
    ):
        with pytest.raises(AuthorizationError):
            asyncio.run(_load_rank_summary_denied())
        ui_metrics = att_mod._compute_rolling_callout_metrics(
            window_days=60, include_future_cycle_days=False, auth_context=mgr_ctx
        )
        db_sums = asyncio.run(_load_rank_summary())

        # Second (latest) record must win in BOTH Attendance UI and Ranking Store
        ui_alex = ui_metrics["attendance_summaries"]["Alex"]
        db_alex = db_sums["Alex"]
        assert ui_alex == db_alex
        assert db_alex.excused_callouts == (1 if second_excused else 0)
        assert db_alex.unexcused_callouts == (0 if second_excused else 1)
        assert db_alex.excused_tardies == (1 if second_excused else 0)
        assert db_alex.unexcused_tardies == (0 if second_excused else 1)

        # Reclassifying the OLDER row (co1, td1) bumps its created_at so it becomes the latest decision in BOTH layers!
        async def _reclass_older() -> None:
            async with maker() as s:
                await sr_mod._execute_update_call_out_excused(
                    co1_id,
                    is_excused=not second_excused,
                    incident_category="excused_pto"
                    if not second_excused
                    else "unexcused_callout",
                    session=s,
                    auth_context=mgr_ctx,
                )
                await att_mod._db_update_tardiness_excused(
                    td1_id,
                    is_excused=not second_excused,
                    incident_category="excused_tardy"
                    if not second_excused
                    else "unexcused_tardy",
                    session=s,
                    auth_context=mgr_ctx,
                )
                await s.commit()

        asyncio.run(_reclass_older())
        ui_after = att_mod._compute_rolling_callout_metrics(
            window_days=60, include_future_cycle_days=False, auth_context=mgr_ctx
        )["attendance_summaries"]["Alex"]
        db_after = asyncio.run(_load_rank_summary())["Alex"]
        assert ui_after == db_after
        assert db_after.excused_callouts == (1 if not second_excused else 0)
        assert db_after.excused_tardies == (1 if not second_excused else 0)

    asyncio.run(engine.dispose())


@pytest.mark.asyncio
async def test_record_tardiness_rejects_stale_overwrite_and_date_loader_enforces_rbac(
    async_db_session: AsyncSession,
) -> None:
    """Rejects repeat tardy writes by default, guards stale reclassifications, and enforces RBAC on date loader."""
    from src import attendance_service as att_mod
    from src.database import CallOutRecordORM, TardinessRecordORM

    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    drv_ctx = AuthContext.driver(passcode_version=1)
    unauth_ctx = AuthContext.unauthenticated()

    created = await att_mod._db_record_tardiness(
        "2026-11-15",
        "Alex",
        "102",
        "Morning",
        day_idx=2,
        week_of="2026-11-13",
        notes="Approved clinic visit",
        is_excused=True,
        incident_category="excused_tardy",
        session=async_db_session,
        auth_context=mgr_ctx,
    )

    # Stale repeat tardy write with default Unexcused must fail and preserve excused_tardy
    with pytest.raises(ValueError, match="already logged"):
        await att_mod._db_record_tardiness(
            "2026-11-15",
            "Alex",
            "102",
            "Morning",
            day_idx=2,
            week_of="2026-11-13",
            is_excused=False,
            session=async_db_session,
            auth_context=mgr_ctx,
        )

    row = await async_db_session.get(TardinessRecordORM, created["id"])
    assert row is not None
    assert row.is_excused is True
    assert row.incident_category == "excused_tardy"

    # Seed a future call-out on the same date and verify date-independent incident loader + RBAC
    async_db_session.add(
        CallOutRecordORM(
            week_of="2026-11-13",
            day_idx=2,
            day_label="Sun 15th",
            calendar_date="2026-11-15",
            vehicle="103",
            shift="Afternoon",
            driver="Taylor",
            vacated_to_open=True,
            is_excused=True,
            incident_category="excused_sick",
            notes="Clinic",
        )
    )
    await async_db_session.flush()

    for denied in (None, unauth_ctx, drv_ctx):
        with pytest.raises(AuthorizationError):
            await att_mod._db_list_incidents_for_date(
                "2026-11-15",
                session=async_db_session,
                auth_context=denied,
            )

    co_day, td_day = await att_mod._db_list_incidents_for_date(
        "2026-11-15",
        session=async_db_session,
        auth_context=mgr_ctx,
    )
    assert len(co_day) == 1
    assert co_day[0]["driver"] == "Taylor"
    assert co_day[0]["is_excused"] is True
    assert co_day[0]["incident_category"] == "excused_sick"
    assert len(td_day) == 1
    assert td_day[0]["driver"] == "Alex"
    assert td_day[0]["is_excused"] is True

    # Deliberate reclassification with matching expected_is_excused succeeds; stale second toggle fails
    updated = await att_mod.update_tardiness_excused(
        created["id"],
        is_excused=False,
        expected_is_excused=True,
        session=async_db_session,
        auth_context=mgr_ctx,
    )
    assert updated["isExcused"] is False
    with pytest.raises(ValueError, match="already updated|changed"):
        await att_mod.update_tardiness_excused(
            created["id"],
            is_excused=False,
            expected_is_excused=True,
            session=async_db_session,
            auth_context=mgr_ctx,
        )


@pytest.mark.asyncio
async def test_save_persistent_app_state_roster_reload_preserves_all_performance_tables(
    async_db_session: AsyncSession,
) -> None:
    """
    Verifies full roster replacement via `save_persistent_app_state()` leaves ALL 12
    scorecard/performance tables plus additive policy/attendance columns 100% intact.
    """
    from datetime import UTC, date, datetime, time
    from decimal import Decimal

    from src.database import (
        DriverCoachingRecordORM,
        PerformanceArchivedDriverORM,
        PerformanceExceptionAuditLogORM,
        PerformanceExceptionORM,
        PerformanceReviewSnapshotORM,
        RankingSnapshotORM,
        SamsaraDriverMappingORM,
        SamsaraDriverSummaryORM,
        SamsaraHubSummaryORM,
        SamsaraImportBatchORM,
        SamsaraShiftRecordORM,
        SamsaraShiftRevisionORM,
    )

    fleet = get_default_fleet()
    drivers = get_default_drivers()
    sys_params = SystemConstraintParams()
    cycle_dates = CycleDateConfig()
    config = SolverConfig()
    sched_res = build_control_panel_baseline_result(
        fleet, drivers, sys_params, cycle_dates, config
    )

    # 1. Persist initial roster state
    await save_persistent_app_state(
        fleet=fleet,
        drivers=drivers,
        system_params=sys_params,
        cycle_dates=cycle_dates,
        config=config,
        schedule_result=sched_res,
        session=async_db_session,
        auth_context=_MGR_CTX,
    )

    # 2. Populate policy, attendance ledgers with new fields, and all 12 performance tables
    policy = RankingPolicyConfigORM(
        id=1,
        use_scorecard_ranking_inputs=True,
        driving_target_minutes=400,
        morning_shift_start_time=time(5, 45),
        shift_midpoint_cutoff_time=time(11, 30),
        afternoon_shift_start_time=time(14, 15),
        scorecard_drive_weight=Decimal("45.0000"),
    )
    callout = CallOutRecordORM(
        week_of="2026-12-06",
        day_idx=1,
        day_label="Mon 7th",
        calendar_date="2026-12-07",
        vehicle="102",
        shift="Morning",
        driver="Alex",
        scheduled_start_time=datetime(2026, 12, 7, 14, 0, tzinfo=UTC),
        cancelled_at=datetime(2026, 12, 7, 13, 0, tzinfo=UTC),
        notice_minutes=60,
    )
    tardy = TardinessRecordORM(
        week_of="2026-12-06",
        day_idx=2,
        day_label="Tue 8th",
        calendar_date="2026-12-08",
        vehicle="102",
        shift="Morning",
        driver="Alex",
        scheduled_start_time=datetime(2026, 12, 8, 14, 0, tzinfo=UTC),
        actual_arrival_time=datetime(2026, 12, 8, 14, 15, tzinfo=UTC),
        minutes_late=15,
    )
    batch = SamsaraImportBatchORM(
        status="committed",
        window_start_date=date(2026, 12, 9),
        window_end_date=date(2026, 12, 22),
        content_set_digest="sha256:save-state-reload",
        preview_digest="sha256:prev-save-state",
        actor="fleet.manager@example.com",
    )
    archived = PerformanceArchivedDriverORM(
        display_label="Archived D18",
        normalized_label="archived d18",
        samsara_driver_id="ext-d18-reload",
        created_by="fleet.manager@example.com",
    )
    async_db_session.add_all([policy, callout, tardy, batch, archived])
    await async_db_session.flush()

    mapping = SamsaraDriverMappingORM(
        source_key="id:ext-alex-reload",
        source_label="Alex",
        samsara_driver_id="ext-alex-reload",
        scheduler_driver_name="Alex",
        actor="fleet.manager@example.com",
    )
    shift = SamsaraShiftRecordORM(
        canonical_driver_key="scheduler:alex",
        shift_date=date(2026, 12, 9),
        driving_seconds=23400,
        natural_shift_key="scheduler:alex|2026-12-09|reload-test",
        source_import_batch_id=batch.id,
        last_updated_batch_id=batch.id,
    )
    async_db_session.add_all([mapping, shift])
    await async_db_session.flush()

    rev = SamsaraShiftRevisionORM(
        batch_id=batch.id,
        logical_shift_key=shift.natural_shift_key,
        sequence_no=1,
        operation="insert",
        after_json={"driving_seconds": 23400},
        resulting_version=1,
    )
    drv_sum = SamsaraDriverSummaryORM(
        batch_id=batch.id,
        source_identity_key="id:ext-alex-reload",
        source_driver_name="Alex",
        resolved_driver_key="scheduler:alex",
        driver_status="Active",
        window_start_date=date(2026, 12, 9),
        window_end_date=date(2026, 12, 22),
        total_shifts_worked=1,
        total_drive_seconds=23400,
        validation_result="validated",
    )
    hub_sum = SamsaraHubSummaryORM(
        batch_id=batch.id,
        metric_name="Total Driving Time",
        value_text="06:30",
        numeric_value=Decimal("23400.0000"),
    )
    exc = PerformanceExceptionORM(
        canonical_driver_key="scheduler:alex",
        shift_date=date(2026, 12, 9),
        samsara_shift_record_id=shift.id,
        logical_shift_key=shift.natural_shift_key,
        category="weather_interruption",
        is_excused=True,
        exclude_from_drive_time=True,
        created_by="fleet.manager@example.com",
        updated_by="fleet.manager@example.com",
    )
    coaching = DriverCoachingRecordORM(
        canonical_driver_key="scheduler:alex",
        coaching_date=date(2026, 12, 23),
        agreed_objectives="Consistent on-time departure",
        created_by="fleet.manager@example.com",
        updated_by="fleet.manager@example.com",
    )
    async_db_session.add_all([rev, drv_sum, hub_sum, exc, coaching])
    await async_db_session.flush()

    audit = PerformanceExceptionAuditLogORM(
        exception_id=exc.id,
        actor="fleet.manager@example.com",
        action="create",
        after_json={"category": "weather_interruption"},
    )
    review_snap = PerformanceReviewSnapshotORM(
        canonical_driver_key="scheduler:alex",
        as_of_date=date(2026, 12, 23),
        window_start_date=date(2026, 12, 9),
        window_end_date=date(2026, 12, 22),
        actor="fleet.manager@example.com",
        snapshot_payload_json={"avg_drive_seconds": 23400},
        coaching_record_id=coaching.id,
    )
    rank_snap = RankingSnapshotORM(
        event_id="evt-reload-001",
        cause="samsara_import_commit",
        import_batch_id=batch.id,
        actor="fleet.manager@example.com",
        window_start_date=date(2026, 12, 9),
        window_end_date=date(2026, 12, 22),
        ranking_mode="scorecard",
        policy_json={},
        weights_json={},
        input_summary_json={},
        driver_entries_json=[],
    )
    async_db_session.add_all([audit, review_snap, rank_snap])
    await async_db_session.commit()

    # 3. Full roster replacement via save_persistent_app_state() removing "Alex"
    replaced_drivers = [d for d in drivers if d.name != "Alex"]
    replaced_res = build_control_panel_baseline_result(
        fleet, replaced_drivers, sys_params, cycle_dates, config
    )
    await save_persistent_app_state(
        fleet=fleet,
        drivers=replaced_drivers,
        system_params=sys_params,
        cycle_dates=cycle_dates,
        config=config,
        schedule_result=replaced_res,
        session=async_db_session,
        auth_context=_MGR_CTX,
    )
    await async_db_session.commit()

    # 4. Verify "Alex" is gone from driver_profiles, while ALL 12 performance tables & policy/ledgers survive
    assert await async_db_session.get(DriverProfileORM, "Alex") is None

    reloaded_policy = await async_db_session.get(RankingPolicyConfigORM, 1)
    assert reloaded_policy is not None
    assert reloaded_policy.use_scorecard_ranking_inputs is True
    assert reloaded_policy.driving_target_minutes == 400
    assert reloaded_policy.scorecard_drive_weight == Decimal("45.0000")

    reloaded_co = (
        await async_db_session.execute(
            select(CallOutRecordORM).where(CallOutRecordORM.driver == "Alex")
        )
    ).scalar_one()
    assert reloaded_co.notice_minutes == 60
    reloaded_td = (
        await async_db_session.execute(
            select(TardinessRecordORM).where(TardinessRecordORM.driver == "Alex")
        )
    ).scalar_one()
    assert reloaded_td.minutes_late == 15

    for orm_cls in (
        SamsaraImportBatchORM,
        PerformanceArchivedDriverORM,
        SamsaraDriverMappingORM,
        SamsaraShiftRecordORM,
        SamsaraShiftRevisionORM,
        SamsaraDriverSummaryORM,
        SamsaraHubSummaryORM,
        PerformanceExceptionORM,
        PerformanceExceptionAuditLogORM,
        DriverCoachingRecordORM,
        PerformanceReviewSnapshotORM,
        RankingSnapshotORM,
    ):
        rows = (await async_db_session.execute(select(orm_cls))).scalars().all()
        assert len(rows) == 1, (
            f"{orm_cls.__tablename__} lost rows after save_persistent_app_state() roster reload"
        )


@pytest.mark.asyncio
async def test_tardiness_optional_arrival_and_minutes_validation_derivation_and_two_session_conflicts(
    tmp_path: Path,
) -> None:
    """Task 15: Optional arrival/minutes validation, derivation, persistence, date reads, and two-session conflict guards."""
    from datetime import UTC, date, datetime
    from zoneinfo import ZoneInfo

    from sqlalchemy.ext.asyncio import (
        AsyncSession,
        async_sessionmaker,
        create_async_engine,
    )

    from src import attendance_service as att_mod
    from src.database import Base, CallOutRecordORM, CycleDateConfigORM
    from src.swap_routes import AttendanceConflictError

    pt_tz = ZoneInfo("America/Los_Angeles")
    db_path = tmp_path / "tardiness_task15.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with maker() as seed:
        seed.add(
            CycleDateConfigORM(
                id=1, week1_start=date(2026, 10, 25), cycle_length_days=14
            )
        )
        await seed.commit()

    sched_pt = datetime(2026, 10, 26, 6, 0, tzinfo=pt_tz)
    arr_pt = datetime(2026, 10, 26, 6, 18, tzinfo=pt_tz)
    early_pt = datetime(2026, 10, 26, 5, 55, tzinfo=pt_tz)
    sched_utc = sched_pt.astimezone(UTC)
    arr_utc = arr_pt.astimezone(UTC)
    early_utc = early_pt.astimezone(UTC)

    try:
        async with maker() as s1:
            # 1. Legacy quick entry (all None) -> unknown distinct from 0
            legacy = await att_mod._db_record_tardiness(
                "2026-10-26",
                "Alex",
                "102",
                "Morning",
                day_idx=1,
                notes="Legacy quick tardy",
                session=s1,
                auth_context=_MGR_CTX,
            )
            assert legacy["scheduledStartTime"] is None
            assert legacy["actualArrivalTime"] is None
            assert legacy["minutesLate"] is None

            # 2. Explicit 0 minutes late (distinct from None)
            zero_late = await att_mod._db_record_tardiness(
                "2026-10-27",
                "Alex",
                "102",
                "Morning",
                day_idx=2,
                minutes_late=0,
                session=s1,
                auth_context=_MGR_CTX,
            )
            assert zero_late["minutesLate"] == 0

            # 3. Auto-derive minutes_late when both aware timestamps provided and actual >= scheduled
            derived = await att_mod._db_record_tardiness(
                "2026-10-28",
                "Alex",
                "102",
                "Morning",
                day_idx=3,
                scheduled_start_time=sched_pt,
                actual_arrival_time=arr_pt,
                session=s1,
                auth_context=_MGR_CTX,
            )
            assert derived["scheduledStartTime"] == sched_utc
            assert derived["actualArrivalTime"] == arr_utc
            assert derived["minutesLate"] == 18

            # 4. When actual < scheduled and minutes_late omitted -> do NOT derive negative; remains None
            early_rec = await att_mod._db_record_tardiness(
                "2026-10-29",
                "Alex",
                "102",
                "Morning",
                day_idx=4,
                scheduled_start_time=sched_pt,
                actual_arrival_time=early_pt,
                session=s1,
                auth_context=_MGR_CTX,
            )
            assert early_rec["scheduledStartTime"] == sched_utc
            assert early_rec["actualArrivalTime"] == early_utc
            assert early_rec["minutesLate"] is None

            # 5. All 3 consistent -> succeeds; inconsistent all 3 -> ValueError
            consistent = await att_mod._db_record_tardiness(
                "2026-08-10",  # past date outside rolling 60-day window
                "Taylor",
                "103",
                "Afternoon",
                day_idx=0,
                scheduled_start_time=sched_pt,
                actual_arrival_time=arr_pt,
                minutes_late=18,
                is_excused=True,
                incident_category="excused_tardy",
                session=s1,
                auth_context=_MGR_CTX,
            )
            assert consistent["minutesLate"] == 18
            assert consistent["isExcused"] is True

            # Seed a future call-out with notice details on a future date outside rolling cutoff
            s1.add(
                CallOutRecordORM(
                    week_of="2026-12-06",
                    day_idx=3,
                    day_label="Wed 9th",
                    calendar_date="2026-12-09",
                    vehicle="103",
                    shift="Afternoon",
                    driver="Taylor",
                    vacated_to_open=True,
                    is_excused=False,
                    incident_category="unexcused_callout",
                    scheduled_start_time=sched_utc,
                    cancelled_at=early_utc,
                    notice_minutes=5,
                )
            )

            # Validation errors (negative minutes, inconsistent 3-tuple, naive datetimes)
            with pytest.raises(ValueError, match="minutes_late"):
                await att_mod._db_record_tardiness(
                    "2026-10-30",
                    "Alex",
                    "102",
                    "Morning",
                    minutes_late=-3,
                    session=s1,
                    auth_context=_MGR_CTX,
                )
            with pytest.raises(ValueError, match="consistent|match|minutes_late"):
                await att_mod._db_record_tardiness(
                    "2026-10-30",
                    "Alex",
                    "102",
                    "Morning",
                    scheduled_start_time=sched_pt,
                    actual_arrival_time=arr_pt,
                    minutes_late=45,
                    session=s1,
                    auth_context=_MGR_CTX,
                )
            with pytest.raises(ValueError, match="timezone-aware"):
                await att_mod._db_record_tardiness(
                    "2026-10-30",
                    "Alex",
                    "102",
                    "Morning",
                    scheduled_start_time=datetime(2026, 10, 30, 6, 0),
                    session=s1,
                    auth_context=_MGR_CTX,
                )
            with pytest.raises(ValueError, match="timezone-aware"):
                await att_mod._db_record_tardiness(
                    "2026-10-30",
                    "Alex",
                    "102",
                    "Morning",
                    actual_arrival_time=datetime(2026, 10, 30, 6, 10),
                    session=s1,
                    auth_context=_MGR_CTX,
                )
            await s1.commit()

        # 6. Second independent session: stale repeat write rejected (AttendanceConflictError)
        async with maker() as s2:
            with pytest.raises(AttendanceConflictError, match="already logged"):
                await att_mod._db_record_tardiness(
                    "2026-10-28",
                    "Alex",
                    "102",
                    "Morning",
                    minutes_late=99,
                    session=s2,
                    auth_context=_MGR_CTX,
                )

            # 1-click reclassification without timing args preserves derived minutes_late=18!
            reclassed = await att_mod.update_tardiness_excused(
                derived["id"],
                is_excused=True,
                incident_category="excused_tardy",
                expected_is_excused=False,
                session=s2,
                auth_context=_MGR_CTX,
            )
            assert reclassed["isExcused"] is True
            assert reclassed["scheduledStartTime"] == sched_utc
            assert reclassed["actualArrivalTime"] == arr_utc
            assert reclassed["minutesLate"] == 18
            await s2.commit()

        # 7. Third session: stale reclassification rejected; explicit timing enrichment works
        async with maker() as s3:
            with pytest.raises(AttendanceConflictError, match="already updated"):
                await att_mod.update_tardiness_excused(
                    derived["id"],
                    is_excused=True,
                    expected_is_excused=False,
                    session=s3,
                    auth_context=_MGR_CTX,
                )

            enriched = await att_mod.update_tardiness_excused(
                legacy["id"],
                is_excused=False,
                scheduled_start_time=sched_pt,
                actual_arrival_time=arr_pt,
                session=s3,
                auth_context=_MGR_CTX,
            )
            assert enriched["minutesLate"] == 18
            assert enriched["scheduledStartTime"] == sched_utc
            assert enriched["actualArrivalTime"] == arr_utc
            await s3.commit()

            # List all tardiness records + selected-day reads outside rolling window (past & future)
            listed = await att_mod._db_list_tardiness_records(
                session=s3, auth_context=_MGR_CTX
            )
            by_id = {r["id"]: r for r in listed}
            assert by_id[zero_late["id"]]["minutesLate"] == 0
            assert by_id[early_rec["id"]]["minutesLate"] is None
            assert by_id[derived["id"]]["minutesLate"] == 18

            _, past_tds = await att_mod._db_list_incidents_for_date(
                "2026-08-10", session=s3, auth_context=_MGR_CTX
            )
            assert len(past_tds) == 1
            assert past_tds[0]["minutes_late"] == 18
            assert past_tds[0]["scheduled_start_time"] == sched_utc
            assert past_tds[0]["actual_arrival_time"] == arr_utc

            future_cos, _ = await att_mod._db_list_incidents_for_date(
                "2026-12-09", session=s3, auth_context=_MGR_CTX
            )
            assert len(future_cos) == 1
            assert future_cos[0]["notice_minutes"] == 5
            assert future_cos[0]["scheduled_start_time"] == sched_utc
            assert future_cos[0]["cancelled_at"] == early_utc
    finally:
        await engine.dispose()


def test_rolling_callout_metrics_known_tardy_minutes_vs_unknown_and_legacy_keys(
    tmp_path: Path,
    fake_session_state: AttrDict,
) -> None:
    """Task 15: Rolling metrics average tardiness minutes strictly over known values (distinguishing 0 from None) using real SQLite persistence while preserving all legacy keys."""
    from contextlib import asynccontextmanager
    from datetime import UTC, date, datetime
    from unittest.mock import AsyncMock, patch

    import streamlit as st
    from sqlalchemy.ext.asyncio import (
        AsyncSession,
        async_sessionmaker,
        create_async_engine,
    )

    from src import attendance_service as att_mod
    from src import swap_routes as sr_mod
    from src.database import Base, CycleDateConfigORM
    from src.models import (
        CycleDateConfig,
        DriverProfile,
        ScheduleResult,
        SolverConfig,
        SystemConstraintParams,
        VehicleSpec,
    )

    db_path = tmp_path / "rolling_tardy_mins.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    @asynccontextmanager
    async def _db_ctx():
        async with maker() as s:
            yield s

    sched_utc = datetime(2026, 10, 26, 13, 0, tzinfo=UTC)
    arr_utc = datetime(2026, 10, 26, 13, 20, tzinfo=UTC)

    async def _seed() -> None:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with maker() as s:
            s.add(
                CycleDateConfigORM(
                    id=1, week1_start=date(2026, 10, 25), cycle_length_days=14
                )
            )
            await s.flush()
            # Alex: 1 unknown (None) + 1 known (20 min via timestamps)
            await att_mod._db_record_tardiness(
                "2026-10-25",
                "Alex",
                "101",
                "Morning",
                day_idx=0,
                week_of="2026-10-25",
                session=s,
                auth_context=_MGR_CTX,
            )
            await att_mod._db_record_tardiness(
                "2026-10-26",
                "Alex",
                "101",
                "Morning",
                day_idx=1,
                week_of="2026-10-25",
                scheduled_start_time=sched_utc,
                actual_arrival_time=arr_utc,
                session=s,
                auth_context=_MGR_CTX,
            )
            # Taylor: 2 known (0 min explicit + 10 min explicit)
            await att_mod._db_record_tardiness(
                "2026-10-25",
                "Taylor",
                "102",
                "Afternoon",
                day_idx=0,
                week_of="2026-10-25",
                minutes_late=0,
                session=s,
                auth_context=_MGR_CTX,
            )
            await att_mod._db_record_tardiness(
                "2026-10-26",
                "Taylor",
                "102",
                "Afternoon",
                day_idx=1,
                week_of="2026-10-25",
                minutes_late=10,
                session=s,
                auth_context=_MGR_CTX,
            )
            await s.commit()

    asyncio.run(_seed())

    cd = CycleDateConfig(week1_start=date(2026, 10, 25), cycle_length_days=14)
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2),
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2),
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
        ),
        DriverProfile(
            name="Taylor",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
        ),
    ]
    res = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.1,
        fleet=fleet,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        driver_profiles=drivers,
        assignments=[],
        grid_lookup={
            (0, "101", "Morning"): "Alex",
            (1, "101", "Morning"): "Alex",
            (0, "102", "Afternoon"): "Taylor",
            (1, "102", "Afternoon"): "Taylor",
        },
        driver_lookup={},
        config=SolverConfig(),
    )
    fake_session_state.fleet = fleet
    fake_session_state.drivers = drivers
    fake_session_state.schedule_result = res
    fake_session_state.stacked_blocks_raw = []
    fake_session_state.history_records = []
    fake_session_state.archive_snapshots_map = {}

    try:
        with (
            patch.object(st, "session_state", fake_session_state),
            patch.object(att_mod, "_pacific_today", return_value=date(2026, 10, 29)),
            patch.object(sr_mod, "init_db", AsyncMock()),
            patch.object(sr_mod, "get_db_session", _db_ctx),
            patch.object(att_mod, "init_db", AsyncMock()),
            patch.object(att_mod, "get_db_session", _db_ctx),
            patch.object(att_mod, "run_async", side_effect=asyncio.run),
        ):
            metrics = att_mod._compute_rolling_callout_metrics(
                window_days=60, include_future_cycle_days=False, auth_context=_MGR_CTX
            )
    finally:
        asyncio.run(engine.dispose())

    assert metrics["fleet_known_tardy_minutes_n"] == 3
    assert metrics["fleet_total_minutes_late"] == 30
    assert metrics["fleet_avg_minutes_late"] == 10.0

    rows_by_drv = {r["Driver"]: r for r in metrics["driver_rows"]}
    # Alex: 1 unknown + 1 known (20 min) -> avg 20.0 over n=1 (NEVER divided by 2!)
    assert rows_by_drv["Alex"]["Known Tardy Minutes n"] == 1
    assert rows_by_drv["Alex"]["Total Minutes Late"] == 20
    assert rows_by_drv["Alex"]["Avg Minutes Late"] == 20.0
    # Taylor: 2 known (0 min + 10 min) -> avg 5.0 over n=2!
    assert rows_by_drv["Taylor"]["Known Tardy Minutes n"] == 2
    assert rows_by_drv["Taylor"]["Total Minutes Late"] == 10
    assert rows_by_drv["Taylor"]["Avg Minutes Late"] == 5.0
    # Legacy keys preserved
    for legacy_key in (
        "Driver",
        "Shift Window",
        "Scheduled Shifts",
        "Shifts Worked",
        "Call-Outs",
        "Tardies",
        "Attendance Reliability %",
        "On-Time %",
    ):
        assert legacy_key in rows_by_drv["Alex"]


@pytest.mark.asyncio
async def test_attendance_time_canonical_utc_helpers_and_consumer_deduplication(
    async_db_engine: AsyncEngine,
) -> None:
    """R05: `src/attendance_time.py` is the single UTC conversion owner across all three consumers."""
    import ast
    from datetime import UTC, date, datetime, timedelta, timezone, tzinfo
    from zoneinfo import ZoneInfo

    from sqlalchemy.ext.asyncio import async_sessionmaker

    import src.attendance_service as att_mod
    import src.swap_routes as sr_mod
    from src.attendance_time import (
        coerce_db_utc_datetime,
        normalize_aware_utc_datetime,
    )

    class _NullOffsetTZ(tzinfo):
        def utcoffset(self, dt: datetime | None) -> timedelta | None:
            return None

        def dst(self, dt: datetime | None) -> timedelta | None:
            return None

        def tzname(self, dt: datetime | None) -> str | None:
            return "NULL"

    # 1. Layer & zero-duplication AST checks
    time_source = (REPO_ROOT / "src" / "attendance_time.py").read_text(encoding="utf-8")
    time_tree = ast.parse(time_source)
    time_imports: set[str] = set()
    for node in ast.walk(time_tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                time_imports.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            time_imports.add(node.module.split(".")[0])
    assert "streamlit" not in time_imports
    assert "sqlalchemy" not in time_imports
    assert "src" not in time_imports

    for consumer_rel in (
        "src/attendance_service.py",
        "src/swap_routes.py",
        "src/performance_store.py",
    ):
        consumer_src = (REPO_ROOT / consumer_rel).read_text(encoding="utf-8")
        consumer_tree = ast.parse(consumer_src)
        defined_funcs = {
            node.name
            for node in ast.walk(consumer_tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        imported_from_time = {
            alias.name
            for node in ast.walk(consumer_tree)
            if isinstance(node, ast.ImportFrom) and node.module == "src.attendance_time"
            for alias in node.names
        }
        assert "_coerce_db_utc_datetime" not in defined_funcs, consumer_rel
        assert "_normalize_aware_utc_datetime" not in defined_funcs, consumer_rel
        assert {
            "coerce_db_utc_datetime",
            "normalize_aware_utc_datetime",
        }.issubset(imported_from_time), consumer_rel

    # 2. Direct unit proofs: nulls, aware offsets, naive DB reads, rejected naive & bad types
    assert normalize_aware_utc_datetime(None, "ts") is None
    assert coerce_db_utc_datetime(None) is None

    utc_dt = datetime(2026, 11, 2, 14, 30, tzinfo=UTC)
    assert normalize_aware_utc_datetime(utc_dt, "ts") == utc_dt
    assert coerce_db_utc_datetime(utc_dt) == utc_dt

    pacific_pst = datetime(
        2026, 11, 2, 6, 30, tzinfo=ZoneInfo("America/Los_Angeles")
    )  # UTC-8
    ist_plus = datetime(
        2026, 11, 2, 20, 0, tzinfo=timezone(timedelta(hours=5, minutes=30))
    )
    assert normalize_aware_utc_datetime(pacific_pst, "scheduled_start_time") == utc_dt
    assert normalize_aware_utc_datetime(ist_plus, "cancelled_at") == utc_dt
    assert coerce_db_utc_datetime(pacific_pst) == utc_dt
    assert coerce_db_utc_datetime(ist_plus) == utc_dt

    # Naive DB read coerced to UTC without shifting wall-clock time
    naive_dt = datetime(2026, 11, 2, 14, 30)
    coerced_naive = coerce_db_utc_datetime(naive_dt)
    assert coerced_naive == utc_dt
    assert coerced_naive is not None and coerced_naive.tzinfo is UTC

    null_offset_dt = datetime(2026, 11, 2, 14, 30, tzinfo=_NullOffsetTZ())
    assert coerce_db_utc_datetime(null_offset_dt) == utc_dt

    # Naive input & null-offset tzinfo rejected by normalize_aware_utc_datetime
    with pytest.raises(ValueError, match="scheduled_start_time.*timezone-aware"):
        normalize_aware_utc_datetime(naive_dt, "scheduled_start_time")
    with pytest.raises(ValueError, match="cancelled_at.*timezone-aware"):
        normalize_aware_utc_datetime(null_offset_dt, "cancelled_at")

    # Non-datetime inputs rejected with TypeError
    for bad_val in (date(2026, 11, 2), "2026-11-02T14:30:00Z", 12345):
        with pytest.raises(TypeError, match="occurred_at_utc"):
            normalize_aware_utc_datetime(bad_val, "occurred_at_utc")  # type: ignore[arg-type]

    # 3. End-to-end SQLite round-trip through attendance_service and swap_routes
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    sched_pacific = datetime(
        2026, 11, 2, 6, 0, tzinfo=ZoneInfo("America/Los_Angeles")
    )  # 14:00Z
    arrival_pacific = datetime(
        2026, 11, 2, 6, 15, tzinfo=ZoneInfo("America/Los_Angeles")
    )  # 14:15Z
    cancelled_pacific = datetime(
        2026, 11, 2, 5, 0, tzinfo=ZoneInfo("America/Los_Angeles")
    )  # 13:00Z

    async with session_factory() as db:
        with pytest.raises(ValueError, match="timezone-aware"):
            await att_mod._db_record_tardiness(
                "2026-11-02",
                "Alex",
                "101",
                "Morning",
                scheduled_start_time=datetime(2026, 11, 2, 14, 0),
                session=db,
                auth_context=_MGR_CTX,
            )

        tardy_resp = await att_mod._db_record_tardiness(
            "2026-11-02",
            "Alex",
            "101",
            "Morning",
            day_idx=1,
            week_of="2026-11-01",
            scheduled_start_time=sched_pacific,
            actual_arrival_time=arrival_pacific,
            session=db,
            auth_context=_MGR_CTX,
        )
        assert tardy_resp["scheduledStartTime"] == datetime(
            2026, 11, 2, 14, 0, tzinfo=UTC
        )
        assert tardy_resp["actualArrivalTime"] == datetime(
            2026, 11, 2, 14, 15, tzinfo=UTC
        )
        assert tardy_resp["minutesLate"] == 15

        co_row = CallOutRecordORM(
            week_of="2026-11-01",
            day_idx=1,
            day_label="Mon 2nd",
            calendar_date="2026-11-02",
            vehicle="101",
            shift="Morning",
            driver="Alex",
            vacated_to_open=False,
            is_excused=False,
            incident_category="unexcused_callout",
            notes="R05 callout",
        )
        db.add(co_row)
        await db.flush()
        co_id = int(co_row.id)

        with pytest.raises(ValueError, match="timezone-aware"):
            await sr_mod.update_call_out_excused(
                record_id=co_id,
                is_excused=True,
                incident_category="excused_sick",
                cancelled_at=datetime(2026, 11, 2, 13, 0),
                session=db,
                auth_context=_MGR_CTX,
            )

        co_resp = await sr_mod.update_call_out_excused(
            record_id=co_id,
            is_excused=True,
            incident_category="excused_sick",
            scheduled_start_time=sched_pacific,
            cancelled_at=cancelled_pacific,
            session=db,
            auth_context=_MGR_CTX,
        )
        assert co_resp.scheduledStartTime == datetime(2026, 11, 2, 14, 0, tzinfo=UTC)
        assert co_resp.cancelledAt == datetime(2026, 11, 2, 13, 0, tzinfo=UTC)
        assert co_resp.noticeMinutes == 60
        await db.commit()


@pytest.mark.asyncio
async def test_save_persistent_app_state_caller_holds_d008_locks_guard_and_behavior(
    async_db_session: AsyncSession,
) -> None:
    """`caller_holds_d008_locks=True` requires an explicit session and updates metadata cleanly."""
    from datetime import date

    from src.default_data import generate_synthetic_drivers, generate_synthetic_fleet
    from src.models import ScheduleResult

    fleet = generate_synthetic_fleet(1, 1)
    drivers = generate_synthetic_drivers(2, fleet)
    sys_params = SystemConstraintParams(
        total_driver_headcount=2,
        morning_drivers_headcount=1,
        afternoon_drivers_headcount=1,
    )
    cycle_dates = CycleDateConfig(week1_start=date(2026, 11, 1))
    config = SolverConfig()
    res = ScheduleResult(
        status="OPTIMAL",
        objective_value=1.0,
        solve_time_seconds=0.1,
        fleet=fleet,
        driver_profiles=drivers,
        system_params=sys_params,
        cycle_dates=cycle_dates,
        config=config,
        assignments=[],
        grid_lookup={},
        driver_lookup={},
    )

    with pytest.raises(ValueError, match="caller-managed session"):
        await save_persistent_app_state(
            fleet=fleet,
            drivers=drivers,
            system_params=sys_params,
            cycle_dates=cycle_dates,
            config=config,
            schedule_result=res,
            session=None,
            auth_context=_MGR_CTX,
            caller_holds_d008_locks=True,
        )

    await save_persistent_app_state(
        fleet=fleet,
        drivers=drivers,
        system_params=sys_params,
        cycle_dates=cycle_dates,
        config=config,
        schedule_result=res,
        session=async_db_session,
        auth_context=_MGR_CTX,
        caller_holds_d008_locks=True,
    )
    await async_db_session.commit()

    loaded = await load_persistent_app_state(
        session=async_db_session, auth_context=_MGR_CTX
    )
    assert loaded is not None
    assert loaded[5].status == "OPTIMAL"
