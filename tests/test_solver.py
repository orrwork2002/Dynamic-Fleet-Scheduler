"""Test Harness 1: CP-SAT Solver Optimization & Domain Model Properties."""

from __future__ import annotations

from copy import deepcopy
from datetime import date
import json

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

import src.models as models_mod
import src.solver as solver_mod
from src.database import (
    EMAIL_SETTINGS_META_ID,
    PAYLOAD_JSON_KEY,
    ActiveScheduleMetadataORM,
    CycleDateConfigORM,
    DriverProfileORM,
    SolverConfigORM,
    SystemConstraintParamsORM,
    VehicleSpecORM,
)
from src.default_data import (
    ACTIVE_VEHICLES,
    CONTROL_PANEL_REFERENCE_MATRIX,
    SHIFTS,
    get_default_drivers,
    get_default_fleet,
)
from src.models import (
    MAX_CONSECUTIVE_DAYS_LIMIT,
    SEAT_2_SUFFIX,
    CycleDateConfig,
    DriverProfile,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
)
from src.solver import FleetScheduleSolver


def _count_reference_matches(res: ScheduleResult) -> int:
    """Counts unlocked active vehicle-shift slots matching `CONTROL_PANEL_REFERENCE_MATRIX`."""
    matches = 0
    for t, day_dict in CONTROL_PANEL_REFERENCE_MATRIX.items():
        for s_name in SHIFTS:
            ref_list = day_dict.get(s_name, [])
            for ref_pos, ref_vid in enumerate(ACTIVE_VEHICLES):
                if ref_pos >= len(ref_list):
                    continue
                ref_drv = ref_list[ref_pos]
                if not ref_drv or ref_drv.upper() in ("OFF", "OPEN"):
                    continue
                occ1 = res.grid_lookup.get((t, ref_vid, s_name))
                occ2 = res.grid_lookup.get((t, ref_vid, f"{s_name}{SEAT_2_SUFFIX}"))
                if occ1 == ref_drv or occ2 == ref_drv:
                    matches += 1
    return matches


def test_domain_models_native_properties_without_monkey_patching() -> None:
    """Verifies `VehicleSpec` and `DriverProfile` define native properties without import-time monkey-patching."""
    assert not hasattr(models_mod, "_ORIG_TWO_WEEK_DEMAND_PROP")
    assert not hasattr(models_mod, "_patched_vehicle_crew_size_fget")
    assert not hasattr(models_mod, "_patched_vehicle_two_week_demand_fget")
    assert not hasattr(models_mod, "_patched_driver_qualified_fget")

    assert isinstance(VehicleSpec.__dict__.get("crew_size"), property)
    assert isinstance(VehicleSpec.__dict__.get("two_week_shift_demand"), property)
    assert isinstance(DriverProfile.__dict__.get("two_person_qualified"), property)

    v_solo = VehicleSpec(vehicle_id="730", status="Active", crew_size=1)
    assert v_solo.crew_size == 1
    assert v_solo.two_week_shift_demand == 28

    v_pair = VehicleSpec(vehicle_id="731", status="Active", crew_size=2)
    assert v_pair.crew_size == 2
    assert v_pair.two_week_shift_demand == 56

    v_grounded = VehicleSpec(
        vehicle_id="766",
        status="Grounded",
        grounded_from_day_idx=7,
        crew_size=2,
    )
    assert v_grounded.crew_size == 2
    assert v_grounded.two_week_shift_demand == 28

    d_qual = DriverProfile(
        name="Alex",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=7,
        min_wkly=3,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
        two_person_qualified=True,
    )
    assert d_qual.two_person_qualified is True
    d_qual.two_person_qualified = False
    assert d_qual.two_person_qualified is False


def test_solver_class_methods_are_native_without_monkey_patching() -> None:
    """Verifies `FleetScheduleSolver` methods are natively defined without import-time replacement."""
    assert not hasattr(solver_mod, "_ORIG_FLEET_SOLVER_INIT")
    assert not hasattr(solver_mod, "_ORIG_FLEET_SOLVER_FROM_DB")
    assert not hasattr(solver_mod, "_patched_solver_init")
    assert not hasattr(solver_mod, "_patched_solver_from_db_session")
    assert not hasattr(solver_mod, "_solve_schedule_with_two_person_crew_cp_sat")

    assert FleetScheduleSolver.__init__.__name__ == "__init__"
    assert FleetScheduleSolver.solve.__name__ == "solve"
    assert FleetScheduleSolver.from_db_session.__name__ == "from_db_session"


def test_solver_1_person_crew_optimization_and_reference_anchoring() -> None:
    """Verifies 1-person crew CP-SAT optimization with `anchor_to_reference=False` and `True`."""
    fleet_1p = deepcopy(get_default_fleet())
    for v in fleet_1p:
        v.crew_size = 1

    drivers = deepcopy(get_default_drivers())
    cycle_dates = CycleDateConfig(week1_start=date(2026, 10, 25))
    config = SolverConfig(time_limit_seconds=5.0, weight_reference_similarity=500)

    res_unanchored = FleetScheduleSolver(
        fleet=fleet_1p,
        drivers=drivers,
        cycle_dates=cycle_dates,
        config=config,
    ).solve(anchor_to_reference=False)

    assert res_unanchored.status in ("OPTIMAL", "FEASIBLE")
    assert len(res_unanchored.assignments) > 0
    assert not any(SEAT_2_SUFFIX in s_key for (_, _, s_key) in res_unanchored.grid_lookup)

    # Verify no driver exceeds MAX_CONSECUTIVE_DAYS_LIMIT (6 days)
    for drv in drivers:
        streak = 0
        for t in range(cycle_dates.cycle_length_days):
            shf, veh = res_unanchored.driver_lookup.get((drv.name, t), ("OFF", "—"))
            if shf != "OFF" and veh not in ("—", "GROUNDED"):
                streak += 1
                assert streak <= MAX_CONSECUTIVE_DAYS_LIMIT
            else:
                streak = 0

    res_anchored = FleetScheduleSolver(
        fleet=fleet_1p,
        drivers=drivers,
        cycle_dates=cycle_dates,
        config=config,
    ).solve(anchor_to_reference=True)

    assert res_anchored.status in ("OPTIMAL", "FEASIBLE")
    assert _count_reference_matches(res_anchored) > _count_reference_matches(res_unanchored)
    assert res_anchored.objective_value > res_unanchored.objective_value


def test_solver_2_person_crew_qualification_and_co_driver_separation() -> None:
    """Verifies 2-person crew CP-SAT optimization enforces qualification and distinct co-drivers."""
    fleet_2p = deepcopy(get_default_fleet())
    for v in fleet_2p:
        v.crew_size = 2 if v.vehicle_id == "730" else 1

    drivers = deepcopy(get_default_drivers())
    qualified_names = {"Alex", "Taylor", "Jordan", "Morgan", "Dana", "Avery", "Reese", "Quinn"}
    for d in drivers:
        d.two_person_qualified = d.name in qualified_names

    cycle_dates = CycleDateConfig(week1_start=date(2026, 10, 25))
    config = SolverConfig(time_limit_seconds=5.0, weight_reference_similarity=500)

    res = FleetScheduleSolver(
        fleet=fleet_2p,
        drivers=drivers,
        cycle_dates=cycle_dates,
        config=config,
    ).solve(anchor_to_reference=False)

    assert res.status in ("OPTIMAL", "FEASIBLE")

    seat2_cells = [
        (t, v_id, s_key, occ)
        for (t, v_id, s_key), occ in res.grid_lookup.items()
        for _ in (0,)
        if v_id == "730" and SEAT_2_SUFFIX in s_key
    ]
    assert len(seat2_cells) == 28

    for t in range(14):
        for base_shift in ("Morning", "Afternoon"):
            occ_s1 = res.grid_lookup.get((t, "730", base_shift), "OPEN (Unfilled)")
            occ_s2 = res.grid_lookup.get(
                (t, "730", f"{base_shift}{SEAT_2_SUFFIX}"), "OPEN (Unfilled)"
            )
            if not occ_s1.startswith("OPEN") and occ_s1 != "GROUNDED":
                assert occ_s1 in qualified_names
            if not occ_s2.startswith("OPEN") and occ_s2 != "GROUNDED":
                assert occ_s2 in qualified_names
            if (
                not occ_s1.startswith("OPEN")
                and occ_s1 != "GROUNDED"
                and not occ_s2.startswith("OPEN")
                and occ_s2 != "GROUNDED"
            ):
                assert occ_s1 != occ_s2


def test_solver_mid_cycle_freeze_preserves_locked_days() -> None:
    """Verifies `freeze_before_day_idx` clamps days `0..freeze_cutoff-1` to `previous_result`."""
    fleet = deepcopy(get_default_fleet())
    drivers = deepcopy(get_default_drivers())
    cycle_dates = CycleDateConfig(week1_start=date(2026, 10, 25))

    initial_res = FleetScheduleSolver(
        fleet=fleet,
        drivers=drivers,
        cycle_dates=cycle_dates,
        config=SolverConfig(time_limit_seconds=5.0, freeze_before_day_idx=0),
    ).solve(anchor_to_reference=False)

    freeze_cutoff = 4
    frozen_cfg = SolverConfig(time_limit_seconds=5.0, freeze_before_day_idx=freeze_cutoff)
    frozen_res = FleetScheduleSolver(
        fleet=fleet,
        drivers=drivers,
        cycle_dates=cycle_dates,
        config=frozen_cfg,
        previous_result=initial_res,
    ).solve(anchor_to_reference=False)

    assert "Locked Days 0–3" in frozen_res.status
    for (t, v_id, s_key), prev_occ in initial_res.grid_lookup.items():
        if t < freeze_cutoff:
            assert frozen_res.grid_lookup.get((t, v_id, s_key)) == prev_occ


@pytest.mark.asyncio
async def test_solver_from_db_session_hydrates_orm_and_crew_metadata(
    async_db_session: AsyncSession,
) -> None:
    """Verifies `FleetScheduleSolver.from_db_session` loads ORM entities and metadata row `id=5`."""
    fleet = get_default_fleet()
    drivers = get_default_drivers()
    valid_vids = {v.vehicle_id for v in fleet}

    for idx, v in enumerate(fleet):
        async_db_session.add(VehicleSpecORM.from_domain(v, display_order=idx))
    await async_db_session.flush()

    for idx, d in enumerate(drivers):
        async_db_session.add(
            DriverProfileORM.from_domain(d, roster_order=idx, valid_vehicle_ids=valid_vids)
        )
    async_db_session.add(SystemConstraintParamsORM.from_domain(SystemConstraintParams(), row_id=1))
    async_db_session.add(CycleDateConfigORM.from_domain(CycleDateConfig(), row_id=1))
    async_db_session.add(SolverConfigORM.from_domain(SolverConfig(time_limit_seconds=5.0), row_id=1))
    async_db_session.add(
        ActiveScheduleMetadataORM(
            id=EMAIL_SETTINGS_META_ID,
            status="SETTINGS",
            objective_value=0.0,
            solve_time_seconds=0.0,
            grid_lookup_serialized={
                PAYLOAD_JSON_KEY: json.dumps(
                    {
                        "vehicle_crew_sizes": {"730": 2, "731": 1},
                        "driver_two_person_qualified": {"Alex": True, "Taylor": False},
                    }
                )
            },
            driver_lookup_serialized={},
        )
    )
    await async_db_session.commit()

    solver = await FleetScheduleSolver.from_db_session(async_db_session)
    v730 = next(v for v in solver.fleet if v.vehicle_id == "730")
    v731 = next(v for v in solver.fleet if v.vehicle_id == "731")
    d_alex = next(d for d in solver.drivers if d.name == "Alex")
    d_taylor = next(d for d in solver.drivers if d.name == "Taylor")

    assert v730.crew_size == 2
    assert v731.crew_size == 1
    assert d_alex.two_person_qualified is True
    assert d_taylor.two_person_qualified is False


def test_headless_solve_schedule_and_synthetic_factories() -> None:
    """Verifies `generate_synthetic_fleet`, `generate_synthetic_drivers`, and headless `solve_schedule`."""
    from src.default_data import generate_synthetic_drivers, generate_synthetic_fleet
    from src.solver import solve_schedule

    syn_fleet = generate_synthetic_fleet(num_vehicles=7, active_count=5)
    syn_drivers = generate_synthetic_drivers(num_drivers=18, fleet=syn_fleet, seed=42)
    assert len(syn_fleet) == 7
    assert len(syn_drivers) == 18

    res = solve_schedule(
        drivers=syn_drivers,
        fleet=syn_fleet,
        config=SolverConfig(time_limit_seconds=3.0),
    )
    assert res.status in ("OPTIMAL", "FEASIBLE")
    assert len(res.assignments) > 0

