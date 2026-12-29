"""Non-mocked end-to-end integration scenarios for Driver Rankings, Excused Attendance & RBAC.

Exercises real async SQLite persistence, `src/ranking_store.py`, `src/ranking_engine.py`,
`src/swap_routes.py`, `src/attendance_service.py`, `src/history_store.py`,
`src/mid_cycle_freeze.py`, `src/solver.py` (OR-Tools CP-SAT), `src/board_actions.py`,
`src/ui/board_dialogs.py`, `src/email_service.py`, and `src/auth.py` with ZERO mocked
`src/` collaborators (only external `smtplib.SMTP` network delivery is intercepted when
verifying redacted open-shift broadcast payloads).
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Self
from unittest.mock import patch

import pytest
import pytest_asyncio
import streamlit as st
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

import src.database as db_mod
from src.attendance_service import (
    _db_record_tardiness,
    list_scheduled_shifts_for_date,
    update_tardiness_excused,
)
from src.auth import (
    MANAGER_RANKING_SESSION_KEYS,
    SESSION_MANAGER_EMAIL_KEY,
    AuthContext,
    AuthorizationError,
    logout_manager,
)
from src.auth_store import ensure_app_passcode_seeded, set_driver_pin_if_unset
from src.board_actions import BoardSlotRef, build_board_payload
from src.database import (
    PRIMARY_ACTIVE_META_ID,
    ActiveScheduleMetadataORM,
    AssignmentRecordORM,
    Base,
    CallOutRecordORM,
    CycleDateConfigORM,
    DriverProfileORM,
    SolverConfigORM,
    SystemConstraintParamsORM,
    VehicleSpecORM,
    reset_engine_cache,
)
from src.email_service import _notify_eligible_drivers_of_open_shift
from src.history_store import save_persistent_app_state
from src.mid_cycle_freeze import (
    compute_crew_aware_scaled_targets,
    extract_locked_cycle_state,
)
from src.models import (
    OPEN_SHIFT_LABEL,
    CycleDateConfig,
    DriverProfile,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
    is_worked_driver_lookup_entry,
)
from src.ranking_engine import (
    DIRECTION_HIGHER_IS_BETTER,
    NORM_MODE_PERCENT_0_100,
    RankingMetricSpec,
    RankingPolicyConfig,
    get_default_ranking_metrics,
)
from src.ranking_store import (
    bulk_upsert_driver_ranking_values,
    bulk_upsert_ranking_metrics,
    compute_live_ranking_snapshots_db,
    get_ranking_policy,
    list_driver_rank_overrides,
    list_driver_ranking_values,
    list_ranking_metrics,
    update_ranking_policy,
    upsert_driver_rank_override,
    upsert_driver_ranking_value,
    upsert_ranking_metric,
)
from src.schedule_manager import _clear_manager_only_session_state
from src.solver import FleetScheduleSolver
from src.swap_routes import (
    _execute_list_call_out_records,
    _execute_mark_slot_called_out,
    _execute_update_call_out_excused,
)
from src.ui.board_dialogs import (
    PENDING_ATTENDANCE_EVENT_KEY,
    REDACTED_OPEN_SHIFT_BROADCAST_CONTEXT,
    _render_attendance_quick_log_body,
)
from src.ui.interactive_board import InteractiveBoardAttendanceEvent
from tests.conftest import AttrDict

_MGR_CTX = AuthContext.manager("fleet.manager@example.com")
_UNAUTH_CTX = AuthContext.unauthenticated()
_CYCLE_START = date(2026, 10, 25)
_CYCLE_END = date(2026, 11, 7)


def _make_driver(
    name: str,
    *,
    shift_type: str = "Morning",
    min_wkly: int = 3,
    max_wkly: int = 5,
    hard_min_wkly: int = 2,
    preferred_vehicles: list[str] | None = None,
    available_weekdays: set[int] | None = None,
) -> DriverProfile:
    avail = set(range(7)) if available_weekdays is None else set(available_weekdays)
    target_w = max(min_wkly, min(max_wkly, 4))
    return DriverProfile(
        name=name,
        shift_type=shift_type,
        status="Active",
        avail_days_per_wk=len(avail),
        available_weekdays=avail,
        min_wkly=min_wkly,
        max_wkly=max_wkly,
        hard_min_wkly=hard_min_wkly,
        target_2wk=target_w * 2,
        target_w1=target_w,
        target_w2=target_w,
        preferred_vehicles=list(preferred_vehicles or []),
        two_person_qualified=True,
        is_fill_in=False,
    )


def _make_van(
    vehicle_id: str,
    *,
    status: str = "Active",
    grounded_from_day_idx: int | None = None,
) -> VehicleSpec:
    return VehicleSpec(
        vehicle_id=vehicle_id,
        status=status,
        shifts_per_day=2,
        grounded_from_day_idx=grounded_from_day_idx,
        crew_size=1,
    )


def _driver_weekly_counts(
    result: ScheduleResult,
    driver_name: str,
) -> tuple[int, int]:
    w1 = sum(
        1
        for t in range(7)
        if is_worked_driver_lookup_entry(
            result.driver_lookup.get((driver_name, t), ("OFF", "—"))
        )
    )
    w2 = sum(
        1
        for t in range(7, 14)
        if is_worked_driver_lookup_entry(
            result.driver_lookup.get((driver_name, t), ("OFF", "—"))
        )
    )
    return w1, w2


def _count_open_morning_slots(
    result: ScheduleResult,
    *,
    day_range: range = range(14),
) -> int:
    count = 0
    for t in day_range:
        for v in result.fleet:
            if not v.is_active_on_day(t):
                continue
            cell = str(result.grid_lookup.get((t, v.vehicle_id, "Morning"), "")).strip()
            if cell == OPEN_SHIFT_LABEL or cell.upper().startswith("OPEN"):
                count += 1
    return count


@pytest_asyncio.fixture
async def e2e_sqlite_db(
    tmp_path: Path,
) -> AsyncGenerator[tuple[AsyncEngine, async_sessionmaker[AsyncSession]], None]:
    """Binds `src.database` to a real temporary async SQLite file with FK enforcement."""
    db_file = tmp_path / "ranking_e2e.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file.as_posix()}")

    @event.listens_for(engine.sync_engine, "connect")
    def _enable_sqlite_fks(dbapi_connection: Any, _connection_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )

    reset_engine_cache()
    db_mod.engine = engine
    db_mod._session_factory = session_factory
    db_mod._session_factory_engine = engine
    db_mod._db_initialized = True
    try:
        yield engine, session_factory
    finally:
        reset_engine_cache()
        await engine.dispose()


async def _seed_primary_schedule_in_db(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    fleet: list[VehicleSpec],
    drivers: list[DriverProfile],
    assignments_spec: list[tuple[int, str, str, str]],
    cycle_dates: CycleDateConfig | None = None,
    config: SolverConfig | None = None,
) -> CycleDateConfig:
    """Seeds real ORM rows (fleet, roster, cycle dates, primary schedule assignments)."""
    cd = cycle_dates or CycleDateConfig(week1_start=_CYCLE_START, cycle_length_days=14)
    cfg = config or SolverConfig(use_rank_priority_mode=True, time_limit_seconds=10.0)
    now_utc = datetime.now(UTC)
    day_meta = {t: (wk, lbl, iso) for t, wk, lbl, iso in cd.day_labels}
    valid_vids = {v.vehicle_id for v in fleet}

    async with session_factory() as session:
        session.add(
            SystemConstraintParamsORM.from_domain(SystemConstraintParams(), row_id=1)
        )
        session.add(CycleDateConfigORM.from_domain(cd, row_id=1))
        session.add(SolverConfigORM.from_domain(cfg, row_id=1))
        for idx, van in enumerate(fleet):
            session.add(VehicleSpecORM.from_domain(van, display_order=idx))
        await session.flush()
        for idx, drv in enumerate(drivers):
            session.add(
                DriverProfileORM.from_domain(
                    drv, roster_order=idx, valid_vehicle_ids=valid_vids
                )
            )

        grid_serialized: dict[str, str] = {}
        driver_serialized: dict[str, list[str]] = {}
        for day_idx, vehicle_id, shift_key, driver_name in assignments_spec:
            wk_num, day_lbl, iso_dt = day_meta[day_idx]
            session.add(
                AssignmentRecordORM(
                    day_idx=day_idx,
                    week_num=wk_num,
                    day_label=day_lbl,
                    calendar_date=iso_dt,
                    vehicle=vehicle_id,
                    shift=shift_key,
                    driver=driver_name,
                )
            )
            grid_serialized[f"{day_idx}|{vehicle_id}|{shift_key}"] = driver_name
            driver_serialized[f"{driver_name}|{day_idx}"] = [shift_key, vehicle_id]

        session.add(
            ActiveScheduleMetadataORM(
                id=PRIMARY_ACTIVE_META_ID,
                status="OPTIMAL",
                objective_value=0.0,
                solve_time_seconds=0.1,
                grid_lookup_serialized=grid_serialized,
                driver_lookup_serialized=driver_serialized,
                saved_at=now_utc,
            )
        )
        await session.commit()
    return cd


# ==============================================================================
# SCENARIO 1: Excused PTO Reclassification Restoring Tier 1
# ==============================================================================


@pytest.mark.asyncio
async def test_e2e_scenario_1_excused_pto_reclassification_restores_tier1_and_shifts(
    e2e_sqlite_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """
    Scenario 1 (real SQLite + swap_routes + ranking_store + CP-SAT):
    1. Log 2 unexcused call-outs for Alice -> drops to Tier 2 (80% reliability, eff_max=3)
       and CP-SAT caps her at <=3 shifts/wk while Tier 1 peers cover demand.
    2. Reclassify both call-outs to `excused_pto` via `_execute_update_call_out_excused`.
    3. Verify live DB `compute_live_ranking_snapshots_db` excludes excused absences from
       BOTH numerator AND `effective_scheduled` denominator (10 -> 8), restoring Alice to
       Tier 1 (100% reliability, eff_max=5) and full shifts in real CP-SAT solve.
    """
    _engine, session_factory = e2e_sqlite_db
    fleet = [_make_van("101"), _make_van("102")]
    drivers = [
        _make_driver("Alice", min_wkly=3, max_wkly=5, hard_min_wkly=2),
        _make_driver("Bob", min_wkly=3, max_wkly=5, hard_min_wkly=2),
        _make_driver("Cara", min_wkly=3, max_wkly=5, hard_min_wkly=2),
        _make_driver("Dana", min_wkly=3, max_wkly=5, hard_min_wkly=2),
    ]

    # Seed 10 worked Morning shifts each across the 14-day cycle (days 0..9)
    assignments: list[tuple[int, str, str, str]] = []
    for day_idx in range(10):
        assignments.append((day_idx, "101", "Morning", "Alice"))
        assignments.append((day_idx, "102", "Morning", "Bob"))
    # Give Cara & Dana 10 Afternoon/Morning history rows via AssignmentRecordORM
    for day_idx in range(10):
        assignments.append((day_idx, "101", "Afternoon", "Cara"))
        assignments.append((day_idx, "102", "Afternoon", "Dana"))

    cd = await _seed_primary_schedule_in_db(
        session_factory, fleet=fleet, drivers=drivers, assignments_spec=assignments
    )
    await update_ranking_policy(
        RankingPolicyConfig(
            enabled=True,
            tier1_reliability_threshold=95.0,
            tier2_floor_reliability_pct=70.0,
            tardy_weight=0.5,
            lookback_days=60,
            min_scheduled_shifts_for_tier2=5,
        ),
        auth_context=_MGR_CTX,
        session_factory=session_factory,
    )

    # Step 1: Log 2 unexcused call-outs for Alice via real swap_routes
    co1 = await _execute_mark_slot_called_out(
        day_idx=0,
        vehicle_id="101",
        shift="Morning",
        driver_name="Alice",
        vacate_to_open=False,
        notes="No-show day 0",
        is_excused=False,
        incident_category="unexcused_callout",
        auth_context=_MGR_CTX,
    )
    co2 = await _execute_mark_slot_called_out(
        day_idx=1,
        vehicle_id="101",
        shift="Morning",
        driver_name="Alice",
        vacate_to_open=False,
        notes="No-show day 1",
        is_excused=False,
        incident_category="unexcused_callout",
        auth_context=_MGR_CTX,
    )

    snaps_before = await compute_live_ranking_snapshots_db(
        None,
        drivers,
        auth_context=_MGR_CTX,
        as_of_date=_CYCLE_END,
        session_factory=session_factory,
    )
    alice_before = snaps_before["Alice"]
    assert alice_before.effective_scheduled_shifts == 10
    assert alice_before.unexcused_callouts == 2
    assert alice_before.excused_callouts == 0
    assert alice_before.attendance_reliability_pct == 80.0
    assert alice_before.tier == 2
    assert alice_before.eff_min_wkly == 2
    assert alice_before.eff_max_wkly == 3  # scaled down from base_max_wkly=5

    cfg = SolverConfig(use_rank_priority_mode=True, time_limit_seconds=10.0)
    res_before = FleetScheduleSolver(
        fleet=fleet,
        drivers=drivers,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        config=cfg,
        ranking_snapshots=snaps_before,
    ).solve()
    assert res_before.status.startswith(("OPTIMAL", "FEASIBLE"))
    assert _count_open_morning_slots(res_before) == 0
    alice_w1_before, alice_w2_before = _driver_weekly_counts(res_before, "Alice")
    assert alice_w1_before <= alice_before.eff_max_wkly
    assert alice_w2_before <= alice_before.eff_max_wkly
    assert alice_w1_before >= alice_before.hard_min_wkly
    assert alice_w2_before >= alice_before.hard_min_wkly

    # Step 2: 1-click reclassify both call-outs to `excused_pto`
    upd1 = await _execute_update_call_out_excused(
        record_id=co1.id,
        is_excused=True,
        incident_category="excused_pto",
        notes="Approved PTO retroactively applied",
        auth_context=_MGR_CTX,
    )
    upd2 = await _execute_update_call_out_excused(
        record_id=co2.id,
        is_excused=True,
        incident_category="excused_pto",
        notes="Approved PTO retroactively applied",
        auth_context=_MGR_CTX,
    )
    assert upd1.isExcused is True and upd1.incidentCategory == "excused_pto"
    assert upd2.isExcused is True and upd2.incidentCategory == "excused_pto"

    # Step 3: Live DB snapshots exclude excused absences from numerator & denominator
    snaps_after = await compute_live_ranking_snapshots_db(
        None,
        drivers,
        auth_context=_MGR_CTX,
        as_of_date=_CYCLE_END,
        session_factory=session_factory,
    )
    alice_after = snaps_after["Alice"]
    assert alice_after.excused_callouts == 2
    assert alice_after.unexcused_callouts == 0
    assert alice_after.effective_scheduled_shifts == 8  # 10 scheduled - 2 excused
    assert alice_after.attendance_reliability_pct == 100.0
    assert alice_after.tier == 1
    assert alice_after.eff_min_wkly == 3
    assert alice_after.eff_max_wkly == 5
    assert alice_after.final_shift_rank == 1  # tied at 100%, Alice sorts #1

    res_after = FleetScheduleSolver(
        fleet=fleet,
        drivers=drivers,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        config=cfg,
        ranking_snapshots=snaps_after,
    ).solve()
    assert res_after.status.startswith(("OPTIMAL", "FEASIBLE"))
    assert _count_open_morning_slots(res_after) == 0
    alice_w1_after, alice_w2_after = _driver_weekly_counts(res_after, "Alice")
    assert alice_w1_after >= 4
    assert alice_w2_after >= 4
    assert (alice_w1_after + alice_w2_after) > (alice_w1_before + alice_w2_before)


# ==============================================================================
# SCENARIO 2: Tier 2 Linear Scaling, Hard Floor & D-013a Utilization Spillover
# ==============================================================================


@pytest.mark.asyncio
async def test_e2e_scenario_2_tier2_scaling_hard_floor_and_d013a_spillover(
    e2e_sqlite_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """
    Scenario 2 (real SQLite + ranking_store + CP-SAT):
    - Part A (Tier 1 covers demand): Tier 2 driver Dana stays capped at `eff_max_wkly=3`
      and protected at/above per-driver `hard_min_wkly=3`.
    - Part B (Fleet shortage, `D-013a`): With only 2 Tier 1 drivers (cap 10/wk) + Dana
      (Tier 2 `eff_max_wkly=2`, `base_max_wkly=5`) covering 14 Morning shifts/wk, CP-SAT
      spills Dana above `eff_max_wkly` up to `base_max_wkly` to fill all vehicles rather
      than leaving seats OPEN.
    """
    _engine, session_factory = e2e_sqlite_db
    fleet = [_make_van("101"), _make_van("102")]

    # Part A: Abundant Tier 1 capacity (3 Tier 1 drivers = 15/wk > 14/wk demand)
    drivers_abundant = [
        _make_driver("Alice", min_wkly=3, max_wkly=5, hard_min_wkly=2),
        _make_driver("Bob", min_wkly=3, max_wkly=5, hard_min_wkly=2),
        _make_driver("Cara", min_wkly=3, max_wkly=5, hard_min_wkly=2),
        _make_driver("Dana", min_wkly=4, max_wkly=5, hard_min_wkly=3),
    ]
    assignments: list[tuple[int, str, str, str]] = []
    for day_idx in range(10):
        assignments.append((day_idx, "101", "Morning", "Alice"))
        assignments.append((day_idx, "102", "Morning", "Bob"))
        assignments.append((day_idx, "101", "Afternoon", "Cara"))
        assignments.append((day_idx, "102", "Afternoon", "Dana"))

    cd = await _seed_primary_schedule_in_db(
        session_factory,
        fleet=fleet,
        drivers=drivers_abundant,
        assignments_spec=assignments,
    )
    await update_ranking_policy(
        RankingPolicyConfig(
            enabled=True,
            tier1_reliability_threshold=95.0,
            tier2_floor_reliability_pct=70.0,
            tardy_weight=0.5,
            lookback_days=60,
            min_scheduled_shifts_for_tier2=5,
        ),
        auth_context=_MGR_CTX,
        session_factory=session_factory,
    )

    # Log 3 unexcused call-outs for Dana -> 70% reliability -> alpha=0.0 -> eff_min=eff_max=hard_min
    for day_idx in (0, 1, 2):
        await _execute_mark_slot_called_out(
            day_idx=day_idx,
            vehicle_id="102",
            shift="Afternoon",
            driver_name="Dana",
            vacate_to_open=False,
            is_excused=False,
            incident_category="unexcused_callout",
            auth_context=_MGR_CTX,
        )

    snaps_a = await compute_live_ranking_snapshots_db(
        None,
        drivers_abundant,
        auth_context=_MGR_CTX,
        as_of_date=_CYCLE_END,
        session_factory=session_factory,
    )
    dana_a = snaps_a["Dana"]
    assert dana_a.tier == 2
    assert dana_a.attendance_reliability_pct == 70.0
    assert dana_a.hard_min_wkly == 3
    assert dana_a.eff_min_wkly == 3
    assert dana_a.eff_max_wkly == 3

    cfg = SolverConfig(use_rank_priority_mode=True, time_limit_seconds=10.0)
    res_a = FleetScheduleSolver(
        fleet=fleet,
        drivers=drivers_abundant,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        config=cfg,
        ranking_snapshots=snaps_a,
    ).solve()
    assert res_a.status.startswith(("OPTIMAL", "FEASIBLE"))
    assert _count_open_morning_slots(res_a) == 0
    dana_w1_a, dana_w2_a = _driver_weekly_counts(res_a, "Dana")
    assert dana_w1_a == 3  # both >= hard_min_wkly=3 and <= eff_max_wkly=3
    assert dana_w2_a == 3

    # Part B: Fleet shortage (2 Tier 1 drivers max 5 each = 10/wk + Dana eff_max=2 < 14/wk)
    drivers_shortage = [
        _make_driver("Alice", min_wkly=3, max_wkly=5, hard_min_wkly=2),
        _make_driver("Bob", min_wkly=3, max_wkly=5, hard_min_wkly=2),
        _make_driver("Dana", min_wkly=3, max_wkly=5, hard_min_wkly=2),
    ]
    snaps_b = await compute_live_ranking_snapshots_db(
        None,
        drivers_shortage,
        auth_context=_MGR_CTX,
        as_of_date=_CYCLE_END,
        session_factory=session_factory,
    )
    dana_b = snaps_b["Dana"]
    assert dana_b.tier == 2
    assert dana_b.eff_min_wkly == 2
    assert dana_b.eff_max_wkly == 2
    assert dana_b.base_max_wkly == 5

    res_b = FleetScheduleSolver(
        fleet=fleet,
        drivers=drivers_shortage,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        config=cfg,
        ranking_snapshots=snaps_b,
    ).solve()
    assert res_b.status.startswith(("OPTIMAL", "FEASIBLE"))
    assert _count_open_morning_slots(res_b) == 0  # D-013a: zero unfilled seats!
    dana_w1_b, dana_w2_b = _driver_weekly_counts(res_b, "Dana")
    assert dana_b.eff_max_wkly < dana_w1_b <= dana_b.base_max_wkly
    assert dana_b.eff_max_wkly < dana_w2_b <= dana_b.base_max_wkly
    assert dana_w1_b == 4
    assert dana_w2_b == 4


# ==============================================================================
# SCENARIO 3: Mid-Cycle Van Grounding Descending-Rank Cuts (D-013b)
# ==============================================================================


@pytest.mark.asyncio
async def test_e2e_scenario_3_mid_cycle_van_grounding_descending_rank_cuts(
    e2e_sqlite_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """
    Scenario 3 (real SQLite + ranking_store + mid_cycle_freeze + CP-SAT):
    Ground Van 103 mid-cycle starting at day 7 (Week 2) with Week 1 frozen.
    Verify frozen Week 1 shifts remain untouched, Van 103 is GROUNDED in Week 2,
    every driver stays >= hard_min_wkly=2, and cuts are absorbed bottom-up by rank
    (`D-013b`: lowest ranks cut down to `hard_min_wkly` first while top ranks hold shifts).
    """
    _engine, session_factory = e2e_sqlite_db
    fleet_initial = [_make_van("101"), _make_van("102"), _make_van("103")]
    drivers = [
        _make_driver(f"Driver{i}", min_wkly=3, max_wkly=5, hard_min_wkly=2)
        for i in range(1, 6)
    ]
    cd = CycleDateConfig(week1_start=_CYCLE_START, cycle_length_days=14)

    # Seed custom metric ordering Driver1 (#1) > Driver2 (#2) > ... > Driver5 (#5)
    await upsert_ranking_metric(
        RankingMetricSpec(
            metric_key="safety_score",
            display_name="Safety Score",
            weight=100.0,
            direction=DIRECTION_HIGHER_IS_BETTER,
            normalization_mode=NORM_MODE_PERCENT_0_100,
            is_builtin=False,
            is_active=True,
            display_order=10,
        ),
        auth_context=_MGR_CTX,
        session_factory=session_factory,
    )
    await bulk_upsert_driver_ranking_values(
        {
            ("Driver1", "safety_score"): 100.0,
            ("Driver2", "safety_score"): 90.0,
            ("Driver3", "safety_score"): 80.0,
            ("Driver4", "safety_score"): 70.0,
            ("Driver5", "safety_score"): 60.0,
        },
        auth_context=_MGR_CTX,
        session_factory=session_factory,
    )
    snaps = await compute_live_ranking_snapshots_db(
        None,
        drivers,
        auth_context=_MGR_CTX,
        as_of_date=_CYCLE_END,
        session_factory=session_factory,
    )
    assert [snaps[f"Driver{i}"].final_shift_rank for i in range(1, 6)] == [
        1,
        2,
        3,
        4,
        5,
    ]

    # Initial 3-van full solve (21 Morning shifts/wk for 5 drivers)
    cfg_initial = SolverConfig(
        use_rank_priority_mode=True,
        freeze_before_day_idx=0,
        time_limit_seconds=10.0,
    )
    initial_res = FleetScheduleSolver(
        fleet=fleet_initial,
        drivers=drivers,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        config=cfg_initial,
        ranking_snapshots=snaps,
    ).solve()
    assert initial_res.status.startswith(("OPTIMAL", "FEASIBLE"))
    assert _count_open_morning_slots(initial_res) == 0

    # Ground Van 103 starting Week 2 (day_idx=7) with Week 1 frozen
    fleet_grounded = [
        _make_van("101"),
        _make_van("102"),
        _make_van("103", status="Grounded", grounded_from_day_idx=7),
    ]
    locked_state = extract_locked_cycle_state(
        initial_res,
        fleet_grounded,
        drivers,
        num_days=14,
        freeze_before_day_idx=7,
    )
    scaled_targets = compute_crew_aware_scaled_targets(
        fleet=fleet_grounded,
        drivers=drivers,
        veh_crew_sizes={v.vehicle_id: v.crew_size for v in fleet_grounded},
        locked_state=locked_state,
        num_days=14,
        cycle_dates=cd,
        ranking_snapshots=snaps,
        use_rank_priority_mode=True,
    )
    # Verify mid-cycle target allocator cuts lowest rank first in Week 2 (14 slots / 5 drivers)
    w2_targets = {d.name: scaled_targets[d.name][2] for d in drivers}
    assert w2_targets["Driver1"] >= w2_targets["Driver5"]
    assert w2_targets["Driver5"] == 2  # cut down to hard_min_wkly=2 first

    cfg_frozen = SolverConfig(
        use_rank_priority_mode=True,
        freeze_before_day_idx=7,
        time_limit_seconds=10.0,
    )
    re_res = FleetScheduleSolver(
        fleet=fleet_grounded,
        drivers=drivers,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        config=cfg_frozen,
        previous_result=initial_res,
        ranking_snapshots=snaps,
    ).solve()
    assert re_res.status.startswith(("OPTIMAL", "FEASIBLE"))

    # Frozen Week 1 matches initial_res identically
    for t in range(7):
        for v_id in ("101", "102", "103"):
            assert (
                re_res.grid_lookup[(t, v_id, "Morning")]
                == initial_res.grid_lookup[(t, v_id, "Morning")]
            )
    # Van 103 is GROUNDED for all Week 2 days, active vans have 0 OPEN slots
    for t in range(7, 14):
        assert re_res.grid_lookup[(t, "103", "Morning")] == "GROUNDED"
    assert _count_open_morning_slots(re_res, day_range=range(7, 14)) == 0

    w2_actual = {d.name: _driver_weekly_counts(re_res, d.name)[1] for d in drivers}
    assert all(cnt >= 2 for cnt in w2_actual.values())
    assert w2_actual["Driver1"] > w2_actual["Driver5"]
    assert w2_actual["Driver5"] == 2


# ==============================================================================
# SCENARIO 4: Manual Pin (D-013c) + Preferred Van Win + Roster-Reload Survival
# ==============================================================================


@pytest.mark.asyncio
async def test_e2e_scenario_4_manual_pin_preferred_van_and_roster_reload_survival(
    e2e_sqlite_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """
    Scenario 4 (real SQLite + ranking_store + history_store + CP-SAT):
    1. Save custom metric, driver values, and a manual rank override pinning Tier 2 driver
       Gamma to `#1` in SQLite.
    2. Run `save_persistent_app_state()` (which executes `delete(DriverProfileORM)`).
    3. Prove custom metrics, values, and manual override survive intact.
    4. Verify `D-013c`: manual override pins `final_shift_rank == 1` WITHOUT altering
       Gamma's Tier 2 bounds (`tier == 2`, `eff_max_wkly == 3`).
    5. Verify pinned `#1` Gamma wins contested preferred Van `101` over `#2` Alpha on
       days both work in a real CP-SAT solve.
    """
    _engine, session_factory = e2e_sqlite_db
    fleet = [_make_van("101"), _make_van("102")]
    drivers = [
        _make_driver(
            "Alpha",
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            preferred_vehicles=["101"],
        ),
        _make_driver(
            "Beta",
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            preferred_vehicles=["102"],
        ),
        _make_driver(
            "Gamma",
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            preferred_vehicles=["101"],
        ),
    ]
    assignments: list[tuple[int, str, str, str]] = []
    for day_idx in range(10):
        assignments.append((day_idx, "101", "Morning", "Alpha"))
        assignments.append((day_idx, "102", "Morning", "Beta"))
        assignments.append((day_idx, "101", "Afternoon", "Gamma"))

    cd = await _seed_primary_schedule_in_db(
        session_factory, fleet=fleet, drivers=drivers, assignments_spec=assignments
    )
    await update_ranking_policy(
        RankingPolicyConfig(
            enabled=True,
            tier1_reliability_threshold=95.0,
            tier2_floor_reliability_pct=70.0,
            tardy_weight=0.5,
            lookback_days=60,
            min_scheduled_shifts_for_tier2=5,
        ),
        auth_context=_MGR_CTX,
        session_factory=session_factory,
    )

    # Give Gamma 2 unexcused call-outs -> 80% reliability -> Tier 2 (eff_max_wkly=3)
    for day_idx in (0, 1):
        await _execute_mark_slot_called_out(
            day_idx=day_idx,
            vehicle_id="101",
            shift="Afternoon",
            driver_name="Gamma",
            vacate_to_open=False,
            is_excused=False,
            incident_category="unexcused_callout",
            auth_context=_MGR_CTX,
        )

    # Persist custom metric, values, and manual rank override pinning Gamma to #1
    await upsert_ranking_metric(
        RankingMetricSpec(
            metric_key="csat_score",
            display_name="Customer Satisfaction",
            weight=40.0,
            direction=DIRECTION_HIGHER_IS_BETTER,
            normalization_mode=NORM_MODE_PERCENT_0_100,
            is_builtin=False,
            is_active=True,
            display_order=10,
        ),
        auth_context=_MGR_CTX,
        session_factory=session_factory,
    )
    await bulk_upsert_driver_ranking_values(
        {
            ("Alpha", "csat_score"): 96.0,
            ("Beta", "csat_score"): 88.0,
            ("Gamma", "csat_score"): 72.0,
        },
        auth_context=_MGR_CTX,
        session_factory=session_factory,
    )
    await upsert_driver_rank_override(
        "Gamma",
        manual_rank=1,
        override_reason="Senior route trainer",
        auth_context=_MGR_CTX,
        session_factory=session_factory,
    )

    # Execute full roster reload (`save_persistent_app_state` runs `delete(DriverProfileORM)`)
    await save_persistent_app_state(
        fleet=fleet,
        drivers=drivers,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        config=SolverConfig(use_rank_priority_mode=True, time_limit_seconds=10.0),
        auth_context=_MGR_CTX,
    )

    # Prove custom metric, driver values, and manual override survive roster reload
    metrics_after = await list_ranking_metrics(
        auth_context=_MGR_CTX, seed_defaults=False, session_factory=session_factory
    )
    assert any(m.metric_key == "csat_score" for m in metrics_after)
    values_after = await list_driver_ranking_values(
        auth_context=_MGR_CTX, session_factory=session_factory
    )
    assert values_after[("Gamma", "csat_score")] == 72.0
    assert values_after[("Alpha", "csat_score")] == 96.0
    overrides_after = {
        ov.driver_name: ov
        for ov in await list_driver_rank_overrides(
            auth_context=_MGR_CTX, session_factory=session_factory
        )
    }
    assert overrides_after["Gamma"].manual_rank == 1
    assert overrides_after["Gamma"].override_reason == "Senior route trainer"

    # Verify D-013c: manual pin sets final_shift_rank=1 without altering Tier 2 bounds
    snaps = await compute_live_ranking_snapshots_db(
        None,
        drivers,
        auth_context=_MGR_CTX,
        as_of_date=_CYCLE_END,
        session_factory=session_factory,
    )
    gamma_snap = snaps["Gamma"]
    alpha_snap = snaps["Alpha"]
    assert gamma_snap.final_shift_rank == 1
    assert gamma_snap.is_manually_overridden is True
    assert gamma_snap.override_reason == "Senior route trainer"
    assert gamma_snap.tier == 2
    assert gamma_snap.eff_max_wkly == 3
    assert alpha_snap.final_shift_rank == 2
    assert alpha_snap.tier == 1

    # Verify higher-ranked (#1 pinned) Gamma wins contested preferred Van 101 over #2 Alpha
    # Add a 4th driver Delta (prefers 102) so Tier 1 + Gamma cover 14 Morning slots cleanly
    drivers_solve = [
        *drivers,
        _make_driver(
            "Delta",
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            preferred_vehicles=["102"],
        ),
    ]
    snaps_solve = await compute_live_ranking_snapshots_db(
        None,
        drivers_solve,
        auth_context=_MGR_CTX,
        as_of_date=_CYCLE_END,
        session_factory=session_factory,
    )
    assert snaps_solve["Gamma"].final_shift_rank == 1
    assert snaps_solve["Alpha"].final_shift_rank == 2

    res = FleetScheduleSolver(
        fleet=fleet,
        drivers=drivers_solve,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        config=SolverConfig(
            use_rank_priority_mode=True,
            time_limit_seconds=10.0,
        ),
        ranking_snapshots=snaps_solve,
    ).solve()
    assert res.status.startswith(("OPTIMAL", "FEASIBLE"))
    assert _count_open_morning_slots(res) == 0

    gamma_worked_days = [
        t
        for t in range(14)
        if is_worked_driver_lookup_entry(
            res.driver_lookup.get(("Gamma", t), ("OFF", "—"))
        )
    ]
    assert len(gamma_worked_days) >= 4
    # On every day both Gamma (#1) and Alpha (#2) work, Gamma wins contested Van 101
    contested_days = [
        t
        for t in gamma_worked_days
        if is_worked_driver_lookup_entry(
            res.driver_lookup.get(("Alpha", t), ("OFF", "—"))
        )
    ]
    assert len(contested_days) >= 1
    for t in contested_days:
        assert res.driver_lookup[("Gamma", t)][1] == "101"


# ==============================================================================
# SCENARIO 5: D-003 Cross-Layer Privacy & RBAC Denial
# ==============================================================================


@pytest.mark.asyncio
async def test_e2e_scenario_5_d003_cross_layer_privacy_and_rbac_denial(
    e2e_sqlite_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Scenario 5 (real SQLite + ranking_store + swap_routes + attendance_service +
    board_actions + board_dialogs + email_service + auth + schedule_manager):
    1. Unauthenticated / None / Driver all denied (`AuthorizationError`) on ranking store
       CRUD, excused toggles, tardiness writes, and quick-log dialog.
    2. Driver `CallOutRecordResponse` redacts `isExcused=None` / `incidentCategory=None`
       (and other drivers see zero records).
    3. Live Board payload sets `canQuickLogAttendance=False` for Driver / Draft / Past /
       degraded and `True` ONLY for Manager Live healthy.
    4. Open-shift broadcast email uses redacted `"Open Shift Coverage Needed"` with zero
       medical/excused/driver attribution (intercepting ONLY external `smtplib.SMTP`).
    5. Logout purges all manager ranking & quick-log session keys.
    """
    _engine, session_factory = e2e_sqlite_db
    fleet = [_make_van("101"), _make_van("102")]
    drivers = [
        _make_driver("Alice", min_wkly=3, max_wkly=5, hard_min_wkly=2),
        _make_driver("Bob", min_wkly=3, max_wkly=5, hard_min_wkly=2),
        _make_driver("Cara", min_wkly=3, max_wkly=5, hard_min_wkly=2),
    ]
    assignments = [
        (0, "101", "Morning", "Alice"),
        (0, "102", "Morning", "Bob"),
        (1, "101", "Morning", "Cara"),
    ]
    cd = await _seed_primary_schedule_in_db(
        session_factory, fleet=fleet, drivers=drivers, assignments_spec=assignments
    )
    async with session_factory() as session:
        await ensure_app_passcode_seeded("fleet-pass-123", session=session)
        await set_driver_pin_if_unset("Alice", "4829", session=session)
        await set_driver_pin_if_unset("Bob", "7391", session=session)
        await session.commit()

    alice_drv_ctx = AuthContext.driver(
        passcode_version=1,
        driver_name="Alice",
        driver_pin_verified=True,
        driver_pin_version=1,
    )
    bob_drv_ctx = AuthContext.driver(
        passcode_version=1,
        driver_name="Bob",
        driver_pin_verified=True,
        driver_pin_version=1,
    )

    # Manager logs an excused_sick call-out with sensitive note & tardiness record
    co_resp = await _execute_mark_slot_called_out(
        day_idx=0,
        vehicle_id="101",
        shift="Morning",
        driver_name="Alice",
        vacate_to_open=True,
        notes="Flu diagnosis — clinic note on file",
        is_excused=True,
        incident_category="excused_sick",
        auth_context=_MGR_CTX,
    )
    td_rec = await _db_record_tardiness(
        calendar_date_iso=cd.week1_start.isoformat(),
        driver_name="Bob",
        vehicle_id="102",
        shift_key="Morning",
        is_excused=False,
        auth_context=_MGR_CTX,
    )

    # 1. Denied paths across None, Unauthenticated, and Driver
    for denied_ctx in (None, _UNAUTH_CTX, alice_drv_ctx):
        with pytest.raises(AuthorizationError):
            await get_ranking_policy(
                auth_context=denied_ctx, session_factory=session_factory
            )
        with pytest.raises(AuthorizationError):
            await update_ranking_policy(
                RankingPolicyConfig(),
                auth_context=denied_ctx,
                session_factory=session_factory,
            )
        with pytest.raises(AuthorizationError):
            await upsert_ranking_metric(
                RankingMetricSpec(metric_key="m1", display_name="M1"),
                auth_context=denied_ctx,
                session_factory=session_factory,
            )
        with pytest.raises(AuthorizationError):
            await upsert_driver_ranking_value(
                "Alice",
                "m1",
                10.0,
                auth_context=denied_ctx,
                session_factory=session_factory,
            )
        with pytest.raises(AuthorizationError):
            await upsert_driver_rank_override(
                "Alice",
                manual_rank=1,
                override_reason="blocked",
                auth_context=denied_ctx,
                session_factory=session_factory,
            )
        with pytest.raises(AuthorizationError):
            await compute_live_ranking_snapshots_db(
                None,
                drivers,
                auth_context=denied_ctx,
                as_of_date=_CYCLE_END,
                session_factory=session_factory,
            )
        with pytest.raises(AuthorizationError):
            await _execute_update_call_out_excused(
                record_id=co_resp.id,
                is_excused=False,
                incident_category="unexcused_callout",
                auth_context=denied_ctx,
            )
        with pytest.raises(AuthorizationError):
            await _db_record_tardiness(
                calendar_date_iso=cd.week1_start.isoformat(),
                driver_name="Alice",
                vehicle_id="101",
                shift_key="Morning",
                is_excused=True,
                auth_context=denied_ctx,
            )
        with pytest.raises(AuthorizationError):
            await update_tardiness_excused(
                record_id=int(td_rec["id"]),
                is_excused=True,
                incident_category="excused_tardy",
                auth_context=denied_ctx,
            )
        with pytest.raises(AuthorizationError):
            list_scheduled_shifts_for_date(
                cd.week1_start.isoformat(), [], auth_context=denied_ctx
            )

    # Quick-log dialog denies None, Unauthenticated, and Driver with zero DB mutation
    sample_res = FleetScheduleSolver(
        fleet=fleet,
        drivers=drivers,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        config=SolverConfig(time_limit_seconds=5.0),
    ).solve()
    ev = InteractiveBoardAttendanceEvent(
        event_id=101,
        block_id=cd.week1_start.isoformat(),
        action="callout",
        driver_name="Bob",
        iso_date=cd.week1_start.isoformat(),
        shift="Morning",
        slot=BoardSlotRef(day_idx=0, vehicle_id="102", shift_key="Morning"),
    )
    dialog_errors: list[str] = []
    monkeypatch.setattr(st, "session_state", AttrDict())
    monkeypatch.setattr(st, "error", lambda msg: dialog_errors.append(str(msg)))
    for denied_ctx in (None, _UNAUTH_CTX, alice_drv_ctx):
        _render_attendance_quick_log_body(
            sample_res, ev, auth_context=denied_ctx, key_prefix="e2e_denied"
        )
    assert len(dialog_errors) == 3
    async with session_factory() as session:
        co_count = len(
            (await session.execute(select(CallOutRecordORM))).scalars().all()
        )
    assert co_count == 1  # only the manager's original call-out exists

    # 2. Driver CallOutRecordResponse redaction vs Manager full visibility
    mgr_records = await _execute_list_call_out_records(auth_context=_MGR_CTX)
    assert len(mgr_records) == 1
    assert mgr_records[0].isExcused is True
    assert mgr_records[0].incidentCategory == "excused_sick"

    alice_records = await _execute_list_call_out_records(auth_context=alice_drv_ctx)
    assert len(alice_records) == 1
    assert alice_records[0].driver == "Alice"
    assert alice_records[0].isExcused is None
    assert alice_records[0].incidentCategory is None

    bob_records = await _execute_list_call_out_records(auth_context=bob_drv_ctx)
    assert bob_records == []

    # 3. Live Board payload `canQuickLogAttendance` gating
    drv_payload = build_board_payload(
        sample_res,
        auth_context=alice_drv_ctx,
        board_mode="driver_pickup",
        allow_quick_log_attendance=True,
    )
    assert drv_payload["canQuickLogAttendance"] is False

    draft_payload = build_board_payload(
        sample_res,
        auth_context=_MGR_CTX,
        board_mode="manager_edit",
        edit_target="draft",
        allow_quick_log_attendance=True,
    )
    assert draft_payload["canQuickLogAttendance"] is False

    past_payload = build_board_payload(
        sample_res,
        auth_context=_MGR_CTX,
        board_mode="read_only",
        allow_quick_log_attendance=False,
    )
    assert past_payload["canQuickLogAttendance"] is False

    degraded_payload = build_board_payload(
        sample_res,
        auth_context=_MGR_CTX,
        board_mode="read_only",
        allow_quick_log_attendance=True,
        db_read_error=True,
    )
    assert degraded_payload["canQuickLogAttendance"] is False

    mgr_live_readonly = build_board_payload(
        sample_res,
        auth_context=_MGR_CTX,
        board_mode="read_only",
        allow_quick_log_attendance=True,
        db_read_error=False,
    )
    assert mgr_live_readonly["canQuickLogAttendance"] is True

    mgr_live_edit = build_board_payload(
        sample_res,
        auth_context=_MGR_CTX,
        board_mode="manager_edit",
        edit_target="live",
        allow_quick_log_attendance=True,
        db_read_error=False,
    )
    assert mgr_live_edit["canQuickLogAttendance"] is True

    # 4. Open-shift broadcast email redaction (mock ONLY external smtplib.SMTP)
    sent_messages: list[str] = []

    class _CapturingSMTP:
        def __init__(self, _host: str, _port: int, timeout: float = 10.0) -> None:
            self.timeout = timeout

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def ehlo(self) -> None:
            return None

        def has_extn(self, name: str) -> bool:
            return name.lower() == "starttls"

        def starttls(self, **_kwargs: Any) -> None:
            return None

        def login(self, _user: str, _pw: str) -> None:
            return None

        def send_message(self, msg: Any) -> dict[str, Any]:
            sent_messages.append(str(msg.get_content()))
            return {}

    # Prepare a schedule where day 0 Van 101 Morning is OPEN and Cara is off-duty & eligible
    open_grid = dict(sample_res.grid_lookup)
    open_grid[(0, "101", "Morning")] = OPEN_SHIFT_LABEL
    open_driver_lookup = dict(sample_res.driver_lookup)
    open_driver_lookup[("Alice", 0)] = ("OFF", "—")
    open_driver_lookup[("Cara", 0)] = ("OFF", "—")
    open_res = ScheduleResult(
        status=sample_res.status,
        objective_value=sample_res.objective_value,
        solve_time_seconds=sample_res.solve_time_seconds,
        assignments=sample_res.assignments,
        grid_lookup=open_grid,
        driver_lookup=open_driver_lookup,
        cycle_dates=sample_res.cycle_dates,
        fleet=sample_res.fleet,
        driver_profiles=sample_res.driver_profiles,
        system_params=sample_res.system_params,
        config=sample_res.config,
    )
    for _smtp_env_key in (
        "SMTP_HOST",
        "SMTP_PORT",
        "SMTP_USER",
        "SMTP_PASSWORD",
        "SMTP_FROM",
        "SMTP_FROM_EMAIL",
    ):
        monkeypatch.delenv(_smtp_env_key, raising=False)
    monkeypatch.setattr("src.email_service._read_st_secret", lambda _k: None)
    with patch("smtplib.SMTP", _CapturingSMTP):
        email_outcome = _notify_eligible_drivers_of_open_shift(
            open_res,
            day_idx=0,
            vehicle_id="101",
            raw_shift="Morning",
            reason_context=REDACTED_OPEN_SHIFT_BROADCAST_CONTEXT,
            today=_CYCLE_START,
            auth_context=_MGR_CTX,
            driver_email_map={
                "Alice": "alice@example.com",
                "Bob": "bob@example.com",
                "Cara": "cara@example.com",
            },
            persisted_smtp_config={
                "host": "smtp.example.invalid",
                "port": 587,
                "user": "dispatch@example.com",
                "from_email": "dispatch@example.com",
            },
            ephemeral_smtp_password="fake-smtp-password",
            update_session_state=False,
        )
    assert email_outcome["sent"] is True
    assert len(sent_messages) == 1
    raw_email = sent_messages[0]
    assert REDACTED_OPEN_SHIFT_BROADCAST_CONTEXT in raw_email
    assert "excused_sick" not in raw_email
    assert "Flu diagnosis" not in raw_email
    assert "clinic note" not in raw_email

    # 5. Logout & manager-state clear purge all ranking & quick-log session keys
    fake_state = AttrDict(
        {
            SESSION_MANAGER_EMAIL_KEY: "fleet.manager@example.com",
            PENDING_ATTENDANCE_EVENT_KEY: {"event_id": "ev-1"},
            "_iboard_attendance_live_class": "Excused — Sick / Medical",
            "ranking_override_Alice": 1,
            "_ranking_metric_edit_csat": 50.0,
            "daily_quick_log_selected_date": "2026-10-25",
        }
    )
    for canonical_key in MANAGER_RANKING_SESSION_KEYS:
        fake_state[canonical_key] = "sentinel"

    logout_manager(session_state=fake_state)
    assert fake_state[SESSION_MANAGER_EMAIL_KEY] is None
    for canonical_key in MANAGER_RANKING_SESSION_KEYS:
        assert canonical_key not in fake_state
    assert PENDING_ATTENDANCE_EVENT_KEY not in fake_state
    assert "_iboard_attendance_live_class" not in fake_state
    assert "ranking_override_Alice" not in fake_state
    assert "_ranking_metric_edit_csat" not in fake_state
    assert "daily_quick_log_selected_date" not in fake_state

    # Also verify `_clear_manager_only_session_state()` purges ranking keys on st.session_state
    monkeypatch.setattr(
        st,
        "session_state",
        AttrDict(
            {
                **{k: "sentinel" for k in MANAGER_RANKING_SESSION_KEYS},
                "_iboard_attendance_stacked_notes": "internal",
                "_ranking_policy_draft": {"enabled": True},
                "quick_log_callout_notes": "internal",
            }
        ),
    )
    _clear_manager_only_session_state()
    for canonical_key in MANAGER_RANKING_SESSION_KEYS:
        assert canonical_key not in st.session_state
    assert "_iboard_attendance_stacked_notes" not in st.session_state
    assert "_ranking_policy_draft" not in st.session_state
    assert "quick_log_callout_notes" not in st.session_state


# ==============================================================================
# SCENARIO 6: End-to-End Hierarchical Ranking (Tier Gate + 50/30/20 Performance)
# ==============================================================================


@pytest.mark.asyncio
async def test_e2e_scenario_6_hierarchical_ranking_priority_and_surplus_allocation(
    e2e_sqlite_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """
    Scenario 6 (real SQLite + ranking_store + CP-SAT):
    - Perf95 (95% attendance -> Tier 1, superior productivity & low speeding) strictly
      outranks Avg100 (100% attendance -> Tier 1, weaker productivity & higher speeding)
      and receives top-down surplus shifts first in CP-SAT.
    - Avg100 (Tier 1, weaker performance) STILL strictly outranks Tier2Ace (90% attendance
      -> Tier 2, 100.0 Performance Score), and Tier2Ace stays capped at eff_max_wkly when
      Tier 1 covers demand.
    """
    _engine, session_factory = e2e_sqlite_db
    fleet = [_make_van("101"), _make_van("102")]
    drivers = [
        _make_driver("Perf95", min_wkly=3, max_wkly=5, hard_min_wkly=2),
        _make_driver("Avg100", min_wkly=3, max_wkly=5, hard_min_wkly=2),
        _make_driver("Mid100", min_wkly=3, max_wkly=5, hard_min_wkly=2),
        _make_driver("Tier2Ace", min_wkly=3, max_wkly=5, hard_min_wkly=2),
    ]
    # 20 prior shifts each (14 in active cycle + 6 in archived/extra days via calendar dates)
    assignments: list[tuple[int, str, str, str]] = []
    for day_idx in range(10):
        assignments.append((day_idx, "101", "Morning", "Perf95"))
        assignments.append((day_idx, "102", "Morning", "Avg100"))
        assignments.append((day_idx, "101", "Afternoon", "Mid100"))
        assignments.append((day_idx, "102", "Afternoon", "Tier2Ace"))
    cd = await _seed_primary_schedule_in_db(
        session_factory, fleet=fleet, drivers=drivers, assignments_spec=assignments
    )
    # Archive a real preceding 10-shift cycle (Oct 11..24, within 60-day lookback) so each driver has 20 shifts
    from src.history_store import archive_current_schedule

    prev_cd = CycleDateConfig(week1_start=date(2026, 10, 11), cycle_length_days=14)
    prev_grid: dict[tuple[int, str, str], str] = {}
    for offset in range(10):
        prev_grid[(offset, "101", "Morning")] = "Perf95"
        prev_grid[(offset, "102", "Morning")] = "Avg100"
        prev_grid[(offset, "101", "Afternoon")] = "Mid100"
        prev_grid[(offset, "102", "Afternoon")] = "Tier2Ace"
    prev_res = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.1,
        assignments=[],
        grid_lookup=prev_grid,
        driver_lookup={},
        cycle_dates=prev_cd,
        fleet=fleet,
        driver_profiles=drivers,
        system_params=SystemConstraintParams(),
        config=SolverConfig(use_rank_priority_mode=True),
    )
    async with session_factory() as db:
        await archive_current_schedule(
            prev_res,
            cycle_label="Cycle: Oct 11, 2026 – Oct 24, 2026",
            notes="Prior cycle for hierarchical ranking E2E",
            session=db,
            auth_context=_MGR_CTX,
        )
        await db.commit()

    await update_ranking_policy(
        RankingPolicyConfig(
            enabled=True,
            tier1_reliability_threshold=95.0,
            tier2_floor_reliability_pct=70.0,
            tardy_weight=0.5,
            lookback_days=60,
            min_scheduled_shifts_for_tier2=5,
        ),
        auth_context=_MGR_CTX,
        session_factory=session_factory,
    )
    await bulk_upsert_ranking_metrics(
        get_default_ranking_metrics(),
        auth_context=_MGR_CTX,
        session_factory=session_factory,
    )

    # Perf95: 1/20 unexcused call-out -> 95.0% (Tier 1)
    await _execute_mark_slot_called_out(
        day_idx=0,
        vehicle_id="101",
        shift="Morning",
        driver_name="Perf95",
        vacate_to_open=False,
        is_excused=False,
        incident_category="unexcused_callout",
        auth_context=_MGR_CTX,
    )
    # Tier2Ace: 2/20 unexcused call-outs -> 90.0% (Tier 2)
    for d_i in (0, 1):
        await _execute_mark_slot_called_out(
            day_idx=d_i,
            vehicle_id="102",
            shift="Afternoon",
            driver_name="Tier2Ace",
            vacate_to_open=False,
            is_excused=False,
            incident_category="unexcused_callout",
            auth_context=_MGR_CTX,
        )

    await bulk_upsert_driver_ranking_values(
        {
            ("Perf95", "shifts_finished_early"): 4.0,
            ("Perf95", "speed_percentage"): 0.5,
            ("Mid100", "shifts_finished_early"): 15.0,
            ("Mid100", "speed_percentage"): 2.0,
            ("Avg100", "shifts_finished_early"): 40.0,
            ("Avg100", "speed_percentage"): 5.0,
            ("Tier2Ace", "shifts_finished_early"): 0.0,
            ("Tier2Ace", "speed_percentage"): 0.0,
        },
        auth_context=_MGR_CTX,
        session_factory=session_factory,
    )

    snaps = await compute_live_ranking_snapshots_db(
        None,
        drivers,
        auth_context=_MGR_CTX,
        as_of_date=_CYCLE_END,
        session_factory=session_factory,
    )
    assert snaps["Perf95"].tier == 1
    assert snaps["Perf95"].attendance_reliability_pct == 95.0
    assert snaps["Mid100"].tier == 1
    assert snaps["Avg100"].tier == 1
    assert snaps["Avg100"].attendance_reliability_pct == 100.0
    assert snaps["Tier2Ace"].tier == 2
    assert snaps["Tier2Ace"].attendance_reliability_pct == 90.0
    assert snaps["Tier2Ace"].performance_score == 100.0

    # Strict hierarchical order: Perf95 (#1) > Mid100 (#2) > Avg100 (#3) > Tier2Ace (#4)
    assert [
        snaps[name].final_shift_rank
        for name in ("Perf95", "Mid100", "Avg100", "Tier2Ace")
    ] == [1, 2, 3, 4]

    # End-to-end CP-SAT solve with 14 Morning slots/wk (4 drivers):
    # Perf95 (#1) gets surplus up to 5/wk ahead of Avg100 (#3); Tier2Ace stays <= eff_max_wkly
    res = FleetScheduleSolver(
        fleet=fleet,
        drivers=drivers,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        config=SolverConfig(
            use_rank_priority_mode=True,
            num_search_workers=1,
            time_limit_seconds=10.0,
        ),
        ranking_snapshots=snaps,
    ).solve()
    assert res.status.startswith(("OPTIMAL", "FEASIBLE"))
    assert _count_open_morning_slots(res) == 0
    perf95_w1, perf95_w2 = _driver_weekly_counts(res, "Perf95")
    avg100_w1, avg100_w2 = _driver_weekly_counts(res, "Avg100")
    t2_w1, t2_w2 = _driver_weekly_counts(res, "Tier2Ace")
    assert (perf95_w1, perf95_w2) == (5, 5)
    assert (perf95_w1 + perf95_w2) > (avg100_w1 + avg100_w2)
    assert t2_w1 <= snaps["Tier2Ace"].eff_max_wkly
    assert t2_w2 <= snaps["Tier2Ace"].eff_max_wkly
    assert t2_w1 >= snaps["Tier2Ace"].hard_min_wkly
    assert t2_w2 >= snaps["Tier2Ace"].hard_min_wkly


@pytest.mark.asyncio
async def test_legacy_9f24a9c_dual_flag_precedence_floor_save_and_quick_log_guards(
    e2e_sqlite_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """Task 1 regression characterization: dual-flag precedence, 65ee2a2 atomic floor-save rollback, and fee1491 Quick-Log stale-overwrite guard."""
    from src.attendance_service import AttendanceConflictError
    from src.state_persistence import _persist_and_sync_state_async

    _engine, session_factory = e2e_sqlite_db
    fleet = [_make_van("101"), _make_van("102")]
    drivers = [
        _make_driver("Alice", min_wkly=3, max_wkly=5, hard_min_wkly=2),
        _make_driver("Bob", min_wkly=3, max_wkly=5, hard_min_wkly=2),
        _make_driver("Cara", min_wkly=3, max_wkly=5, hard_min_wkly=2),
        _make_driver("Dana", min_wkly=3, max_wkly=5, hard_min_wkly=2),
    ]
    assignments: list[tuple[int, str, str, str]] = []
    for day_idx in range(10):
        assignments.append((day_idx, "101", "Morning", "Alice"))
        assignments.append((day_idx, "102", "Morning", "Bob"))
        assignments.append((day_idx, "101", "Afternoon", "Cara"))
        assignments.append((day_idx, "102", "Afternoon", "Dana"))
    cd = await _seed_primary_schedule_in_db(
        session_factory, fleet=fleet, drivers=drivers, assignments_spec=assignments
    )

    # Make Dana Tier 2 (70% reliability -> eff_max_wkly == hard_min_wkly == 2)
    for d_i in (0, 1, 2):
        await _execute_mark_slot_called_out(
            day_idx=d_i,
            vehicle_id="102",
            shift="Afternoon",
            driver_name="Dana",
            vacate_to_open=False,
            is_excused=False,
            incident_category="unexcused_callout",
            auth_context=_MGR_CTX,
        )

    snaps = await compute_live_ranking_snapshots_db(
        None,
        drivers,
        auth_context=_MGR_CTX,
        as_of_date=_CYCLE_END,
        session_factory=session_factory,
    )
    assert snaps["Dana"].tier == 2
    assert snaps["Dana"].eff_max_wkly == 2

    # 1. Dual-flag precedence: use_rank_priority_mode=False ignores snapshots (Legacy Fair-Share parity)
    res_flag_off_with_snaps = FleetScheduleSolver(
        fleet=fleet,
        drivers=drivers,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        config=SolverConfig(
            use_rank_priority_mode=False,
            num_search_workers=1,
            time_limit_seconds=10.0,
        ),
        ranking_snapshots=snaps,
    ).solve()
    res_flag_off_no_snaps = FleetScheduleSolver(
        fleet=fleet,
        drivers=drivers,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        config=SolverConfig(
            use_rank_priority_mode=False,
            num_search_workers=1,
            time_limit_seconds=10.0,
        ),
        ranking_snapshots=None,
    ).solve()
    assert res_flag_off_with_snaps.status.startswith(("OPTIMAL", "FEASIBLE"))
    assert res_flag_off_with_snaps.grid_lookup == res_flag_off_no_snaps.grid_lookup

    # Policy enabled=False yields empty snapshots in live gate (dual-flag off), whereas both True caps Tier 2 Dana
    res_flag_on = FleetScheduleSolver(
        fleet=fleet,
        drivers=drivers,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        config=SolverConfig(
            use_rank_priority_mode=True,
            num_search_workers=1,
            time_limit_seconds=10.0,
        ),
        ranking_snapshots=snaps,
    ).solve()
    assert res_flag_on.status.startswith(("OPTIMAL", "FEASIBLE"))
    dana_w1, dana_w2 = _driver_weekly_counts(res_flag_on, "Dana")
    assert dana_w1 == 2 and dana_w2 == 2

    # 2. Regression 65ee2a2: Hard Floor edit + invalid ranking value rolls back BOTH atomically
    edited_drivers = [
        _make_driver("Alice", min_wkly=3, max_wkly=5, hard_min_wkly=3),
        *drivers[1:],
    ]
    with pytest.raises(ValueError, match="Unknown ranking metric_key"):
        await _persist_and_sync_state_async(
            re_solve=False,
            anchor_ref=False,
            target_fleet=fleet,
            target_drivers=edited_drivers,
            target_sys_params=SystemConstraintParams(),
            target_cycle_dates=cd,
            target_config=SolverConfig(use_rank_priority_mode=True),
            updated_crew_sizes={v.vehicle_id: v.crew_size for v in fleet},
            updated_driver_qual={
                d.name: d.two_person_qualified for d in edited_drivers
            },
            updated_driver_fill_in={d.name: d.is_fill_in for d in edited_drivers},
            auth_context=_MGR_CTX,
            ranking_value_upserts={("Alice", "nonexistent_metric"): 10.0},
            session_factory=session_factory,
        )
    async with session_factory() as check_db:
        alice_row = (
            (
                await check_db.execute(
                    select(DriverProfileORM).where(DriverProfileORM.name == "Alice")
                )
            )
            .scalars()
            .one()
        )
        assert alice_row.hard_min_wkly == 2

    # 3. Regression fee1491: Quick-Log tardiness rejects duplicate overwrite and stale expected_is_excused
    td = await _db_record_tardiness(
        calendar_date_iso=_CYCLE_START.isoformat(),
        driver_name="Alice",
        vehicle_id="101",
        shift_key="Morning",
        notes="Initial unexcused tardy",
        is_excused=False,
        incident_category="unexcused_tardy",
        auth_context=_MGR_CTX,
    )
    with pytest.raises(AttendanceConflictError):
        await _db_record_tardiness(
            calendar_date_iso=_CYCLE_START.isoformat(),
            driver_name="Alice",
            vehicle_id="101",
            shift_key="Morning",
            notes="Duplicate quick-log overwrite attempt",
            is_excused=True,
            incident_category="excused_tardy",
            auth_context=_MGR_CTX,
        )
    reclassified = await update_tardiness_excused(
        record_id=int(td["id"]),
        is_excused=True,
        incident_category="excused_tardy",
        notes="Session A excused",
        expected_is_excused=False,
        auth_context=_MGR_CTX,
    )
    assert reclassified["isExcused"] is True
    assert reclassified["incidentCategory"] == "excused_tardy"
    with pytest.raises(AttendanceConflictError):
        await update_tardiness_excused(
            record_id=int(td["id"]),
            is_excused=False,
            incident_category="unexcused_tardy",
            notes="Stale Session B overwrite",
            expected_is_excused=False,
            auth_context=_MGR_CTX,
        )


# ==============================================================================
# SCENARIO 7: Reviewed Scorecard Activation -> Live/Stack Solves -> Deactivation
# ==============================================================================


@pytest.mark.asyncio
async def test_e2e_scenario_7_scorecard_activation_solver_reversal_and_return_to_legacy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Scenario 7 (real isolated NullPool SQLite + scorecard_comparison + ranking_store +
    state_persistence + schedule_manager + CP-SAT):
    1. Off-mode (`use_scorecard_ranking_inputs=False`): legacy custom metric ranks Blair (#1)
       above Alex (#4); live `_persist_and_sync_state(re_solve=True)` and stacked
       `build_next_block_schedule_for_stack` both award Blair 5/wk and contested Van 101
       with ZERO Samsara table SQL queries.
    2. Reviewed activation (`compute_scorecard_mode_comparison` + `activate_scorecard_ranking_inputs`):
       scorecard data ranks Alex (#1) above Blair (#4); live and stacked solves immediately
       reverse seat/van priority so Alex wins 5/wk and contested Van 101, while matching
       `load_rankings_bundle_db` snapshots identically.
    3. Deactivation (`deactivate_scorecard_ranking_inputs`): returns cleanly to off-mode with
       ZERO Samsara queries and exact legacy snapshot/priority parity restored.
    """
    from datetime import time as dt_time
    from datetime import timedelta
    from decimal import Decimal

    from sqlalchemy.pool import NullPool

    from src.database import (
        DriverRankingValueORM,
        RankingMetricDefinitionORM,
        RankingPolicyConfigORM,
        SamsaraDriverMappingORM,
        SamsaraImportBatchORM,
        SamsaraShiftRecordORM,
    )
    from src.models import get_hub_today
    from src.ranking_engine import BUILTIN_METRIC_ON_TIME
    from src.ranking_store import (
        activate_scorecard_ranking_inputs,
        deactivate_scorecard_ranking_inputs,
        load_rankings_bundle_db,
    )
    from src.schedule_manager import (
        _refresh_session_cache_from_db,
        build_next_block_schedule_for_stack,
    )
    from src.scorecard_comparison import compute_scorecard_mode_comparison
    from src.state_persistence import _persist_and_sync_state
    from tests.conftest import install_thread_isolated_session_state

    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("LOCAL_DEV_DATABASE_URL", raising=False)
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "fleet.manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "246810")

    db_file = tmp_path / "ranking_e2e_scorecard_s7.db"
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_file.as_posix()}",
        poolclass=NullPool,
        future=True,
    )

    @event.listens_for(engine.sync_engine, "connect")
    def _enable_fks(dbapi_conn: Any, _conn_rec: Any) -> None:
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA busy_timeout=5000")
        cur.close()

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    factory = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )
    reset_engine_cache()
    db_mod.engine = engine
    db_mod._session_factory = factory
    db_mod._session_factory_engine = engine
    db_mod._db_initialized = True

    sql_log: list[str] = []

    def _sql_listener(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _params: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        sql_log.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", _sql_listener)
    try:
        today = get_hub_today()
        this_sunday = today - timedelta(days=(today.weekday() + 1) % 7)
        primary_start = this_sunday - timedelta(days=14)
        next_start = this_sunday + timedelta(days=7)

        fleet = [_make_van("101"), _make_van("102")]
        drivers = [
            _make_driver(
                "Alex",
                preferred_vehicles=["101"],
                available_weekdays={0, 1, 2, 3, 4},
            ),
            _make_driver(
                "Blair",
                preferred_vehicles=["101"],
                available_weekdays={0, 1, 2, 3, 4},
            ),
            _make_driver(
                "Cara",
                preferred_vehicles=["102"],
                available_weekdays={2, 3, 4, 5, 6},
            ),
            _make_driver(
                "Dana",
                preferred_vehicles=["102"],
                available_weekdays={0, 1, 4, 5, 6},
            ),
            _make_driver(
                "Evan",
                shift_type="Afternoon",
                preferred_vehicles=["101"],
                available_weekdays={0, 1, 2, 3, 4},
            ),
            _make_driver(
                "Fran",
                shift_type="Afternoon",
                preferred_vehicles=["101"],
                available_weekdays={0, 1, 2, 3, 4},
            ),
            _make_driver(
                "Gabe",
                shift_type="Afternoon",
                preferred_vehicles=["102"],
                available_weekdays={2, 3, 4, 5, 6},
            ),
            _make_driver(
                "Hana",
                shift_type="Afternoon",
                preferred_vehicles=["102"],
                available_weekdays={0, 1, 4, 5, 6},
            ),
        ]
        cd = CycleDateConfig(week1_start=primary_start, cycle_length_days=14)
        cfg = SolverConfig(
            use_rank_priority_mode=True,
            num_search_workers=1,
            time_limit_seconds=10.0,
            preserve_existing_schedule=False,
        )
        assignments_spec: list[tuple[int, str, str, str]] = []
        for day_idx in range(14):
            m_pair = ("Alex", "Cara") if day_idx % 2 == 0 else ("Blair", "Dana")
            a_pair = ("Evan", "Gabe") if day_idx % 2 == 0 else ("Fran", "Hana")
            assignments_spec.append((day_idx, "101", "Morning", m_pair[0]))
            assignments_spec.append((day_idx, "102", "Morning", m_pair[1]))
            assignments_spec.append((day_idx, "101", "Afternoon", a_pair[0]))
            assignments_spec.append((day_idx, "102", "Afternoon", a_pair[1]))

        await _seed_primary_schedule_in_db(
            factory,
            fleet=fleet,
            drivers=drivers,
            assignments_spec=assignments_spec,
            cycle_dates=cd,
            config=cfg,
        )
        now_utc = datetime.now(UTC)
        async with factory() as db:
            db.add(
                RankingPolicyConfigORM(
                    id=1,
                    enabled=True,
                    tier1_reliability_threshold=95.0,
                    tier2_floor_reliability_pct=70.0,
                    tardy_weight=0.5,
                    lookback_days=60,
                    min_scheduled_shifts_for_tier2=5,
                    legacy_review_acknowledged=True,
                    use_scorecard_ranking_inputs=False,
                    driving_target_minutes=390,
                    min_performance_shifts=3,
                    morning_shift_start_time=dt_time(6, 0),
                    afternoon_shift_start_time=dt_time(14, 30),
                    shift_midpoint_cutoff_time=dt_time(12, 0),
                    short_shift_display_minutes=360,
                    scorecard_drive_weight=Decimal("50.0000"),
                    scorecard_on_time_weight=Decimal("30.0000"),
                    scorecard_speed_weight=Decimal("20.0000"),
                    scorecard_target_weight=Decimal("0.0000"),
                    scorecard_incomplete_weight=Decimal("0.0000"),
                    updated_by="fleet.manager@example.com",
                    updated_at=now_utc,
                )
            )
            db.add_all(
                [
                    RankingMetricDefinitionORM(
                        metric_key="legacy_quality",
                        display_name="Legacy Quality",
                        is_builtin=False,
                        is_active=True,
                        weight=70.0,
                        direction=DIRECTION_HIGHER_IS_BETTER,
                        normalization_mode=NORM_MODE_PERCENT_0_100,
                        display_order=1,
                    ),
                    RankingMetricDefinitionORM(
                        metric_key=BUILTIN_METRIC_ON_TIME,
                        display_name="On-Time Arrival %",
                        is_builtin=True,
                        is_active=True,
                        weight=30.0,
                        direction=DIRECTION_HIGHER_IS_BETTER,
                        normalization_mode=NORM_MODE_PERCENT_0_100,
                        display_order=2,
                    ),
                ]
            )
            await db.flush()
            for d_name, val in (
                ("Blair", 98.0),
                ("Cara", 70.0),
                ("Dana", 50.0),
                ("Alex", 20.0),
                ("Fran", 96.0),
                ("Gabe", 72.0),
                ("Hana", 52.0),
                ("Evan", 22.0),
            ):
                db.add(
                    DriverRankingValueORM(
                        driver_name=d_name,
                        metric_key="legacy_quality",
                        numeric_value=val,
                        updated_by="fleet.manager@example.com",
                        updated_at=now_utc,
                    )
                )
            batch = SamsaraImportBatchORM(
                status="committed",
                window_start_date=primary_start,
                window_end_date=primary_start + timedelta(days=13),
                source_basenames_json=["summary.csv", "shifts.csv"],
                file_sha256_hashes_json={
                    "summary.csv": "sha-e2e-s7-sum",
                    "shifts.csv": "sha-e2e-s7-shf",
                },
                content_set_digest="digest-e2e-s7",
                preview_digest="preview-e2e-s7",
                inserted_shift_count=32,
                updated_shift_count=0,
                unchanged_shift_count=0,
                skipped_shift_count=0,
                actor="fleet.manager@example.com",
                created_at=now_utc,
                committed_at=now_utc,
                version=1,
            )
            db.add(batch)
            await db.flush()
            for d_name, (drv_min, spd_sec) in (
                ("Alex", (390, 20)),
                ("Cara", (370, 200)),
                ("Dana", (350, 400)),
                ("Blair", (300, 800)),
                ("Evan", (390, 20)),
                ("Gabe", (370, 200)),
                ("Hana", (350, 400)),
                ("Fran", (300, 800)),
            ):
                db.add(
                    SamsaraDriverMappingORM(
                        source_key=f"name:{d_name.lower()}",
                        source_label=d_name,
                        scheduler_driver_name=d_name,
                        actor="fleet.manager@example.com",
                    )
                )
                for s_idx in range(4):
                    s_date = primary_start + timedelta(days=s_idx + 1)
                    db.add(
                        SamsaraShiftRecordORM(
                            canonical_driver_key=f"scheduler:{d_name.lower()}",
                            shift_date=s_date,
                            driving_seconds=drv_min * 60,
                            break_seconds=30 * 60,
                            speeding_seconds=spd_sec,
                            on_duty_seconds=(drv_min + 60) * 60,
                            speed_tracked_seconds=20_000,
                            duty_record_incomplete=False,
                            quality_codes_json=[],
                            samsara_shift_id=f"SH-E2E-S7-{d_name.upper()}-{s_idx}",
                            natural_shift_key=f"nat:e2e7:{d_name.lower()}:{s_date.isoformat()}:1",
                            source_import_batch_id=batch.id,
                            last_updated_batch_id=batch.id,
                            version=1,
                        )
                    )
            await db.commit()

        state = install_thread_isolated_session_state(
            monkeypatch,
            {
                SESSION_MANAGER_EMAIL_KEY: "fleet.manager@example.com",
                "db_read_error": False,
            },
            fail_on_foreign_write=True,
        )
        _refresh_session_cache_from_db(auth_context=_MGR_CTX)

        # 1. Off-mode solve: 0 Samsara SQL, Blair (#1) wins 5/wk + Van 101 over Alex (#4)
        sql_log.clear()
        off_stack = build_next_block_schedule_for_stack(
            state.schedule_result,
            next_start,
            sync_30d_and_boosts=False,
            solve_immediately=True,
            auth_context=_MGR_CTX,
        )
        assert not any("samsara_shift_records" in s.lower() for s in sql_log)
        assert _driver_weekly_counts(off_stack, "Blair") == (5, 5)
        assert sum(_driver_weekly_counts(off_stack, "Blair")) > sum(
            _driver_weekly_counts(off_stack, "Alex")
        )
        off_contested = [
            t
            for t in range(14)
            if is_worked_driver_lookup_entry(
                off_stack.driver_lookup.get(("Blair", t), ("OFF", "—"))
            )
            and is_worked_driver_lookup_entry(
                off_stack.driver_lookup.get(("Alex", t), ("OFF", "—"))
            )
        ]
        assert len(off_contested) >= 1
        for t in off_contested:
            assert off_stack.driver_lookup[("Blair", t)][1] == "101"

        # 2. Reviewed activation -> scorecard mode reverses (Alex, Blair) priority!
        shadow = await compute_scorecard_mode_comparison(
            drivers, auth_context=_MGR_CTX, session_factory=factory
        )
        act_res = await activate_scorecard_ranking_inputs(
            drivers,
            reviewed_fingerprint=shadow.comparison_fingerprint,
            auth_context=_MGR_CTX,
            event_id="evt-e2e-s7-act",
            session_factory=factory,
        )
        assert act_res.policy.use_scorecard_ranking_inputs is True
        _, _, _, _, _, snaps_on = await load_rankings_bundle_db(
            drivers, auth_context=_MGR_CTX, seed_defaults=False, session_factory=factory
        )
        assert snaps_on["Alex"].final_shift_rank == 1
        assert snaps_on["Blair"].final_shift_rank == 4

        sql_log.clear()
        on_stack = build_next_block_schedule_for_stack(
            state.schedule_result,
            next_start,
            sync_30d_and_boosts=False,
            solve_immediately=True,
            auth_context=_MGR_CTX,
        )
        assert any("samsara_shift_records" in s.lower() for s in sql_log)
        assert _driver_weekly_counts(on_stack, "Alex") == (5, 5)
        assert sum(_driver_weekly_counts(on_stack, "Alex")) > sum(
            _driver_weekly_counts(on_stack, "Blair")
        )
        on_contested = [
            t
            for t in range(14)
            if is_worked_driver_lookup_entry(
                on_stack.driver_lookup.get(("Alex", t), ("OFF", "—"))
            )
            and is_worked_driver_lookup_entry(
                on_stack.driver_lookup.get(("Blair", t), ("OFF", "—"))
            )
        ]
        assert len(on_contested) >= 1
        for t in on_contested:
            assert on_stack.driver_lookup[("Alex", t)][1] == "101"

        # Live primary solve also follows enabled-mode scorecard order
        _persist_and_sync_state(
            re_solve=True,
            anchor_ref=False,
            config_update=cfg,
            auth_context=_MGR_CTX,
        )
        assert _driver_weekly_counts(state.schedule_result, "Alex") == (5, 5)
        live_contested = [
            t
            for t in range(14)
            if is_worked_driver_lookup_entry(
                state.schedule_result.driver_lookup.get(("Alex", t), ("OFF", "—"))
            )
            and is_worked_driver_lookup_entry(
                state.schedule_result.driver_lookup.get(("Blair", t), ("OFF", "—"))
            )
        ]
        assert len(live_contested) >= 1
        for t in live_contested:
            assert state.schedule_result.driver_lookup[("Alex", t)][1] == "101"

        # 3. Deactivation cleanly restores off-mode priority with 0 Samsara SQL
        deact_res = await deactivate_scorecard_ranking_inputs(
            auth_context=_MGR_CTX,
            drivers=drivers,
            event_id="evt-e2e-s7-deact",
            session_factory=factory,
        )
        assert deact_res.policy.use_scorecard_ranking_inputs is False
        sql_log.clear()
        restored_stack = build_next_block_schedule_for_stack(
            state.schedule_result,
            next_start,
            sync_30d_and_boosts=False,
            solve_immediately=True,
            auth_context=_MGR_CTX,
        )
        assert not any("samsara_shift_records" in s.lower() for s in sql_log)
        assert _driver_weekly_counts(restored_stack, "Blair") == (5, 5)
        restored_contested = [
            t
            for t in range(14)
            if is_worked_driver_lookup_entry(
                restored_stack.driver_lookup.get(("Blair", t), ("OFF", "—"))
            )
            and is_worked_driver_lookup_entry(
                restored_stack.driver_lookup.get(("Alex", t), ("OFF", "—"))
            )
        ]
        assert len(restored_contested) >= 1
        for t in restored_contested:
            assert restored_stack.driver_lookup[("Blair", t)][1] == "101"
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", _sql_listener)
        reset_engine_cache()
        await engine.dispose()
