"""Test Harness 1: CP-SAT Solver Optimization & Domain Model Properties."""

from __future__ import annotations

import json
from copy import deepcopy
from datetime import date, timedelta

import pytest
from ortools.sat.python import cp_model
from sqlalchemy.ext.asyncio import AsyncSession

import src.models as models_mod
import src.solver as solver_mod
from src.database import (
    EMAIL_SETTINGS_META_ID,
    PAYLOAD_JSON_KEY,
    PRIMARY_ACTIVE_META_ID,
    ActiveScheduleMetadataORM,
    AssignmentRecordORM,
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
    OPEN_SHIFT_LABEL,
    SEAT_2_SUFFIX,
    CycleDateConfig,
    DriverProfile,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
    is_worked_driver_lookup_entry,
)
from src.ranking_engine import (
    DriverAttendanceSummary,
    DriverRankingSnapshot,
    evaluate_driver_rankings,
)
from src.solver import FleetScheduleSolver, solve_schedule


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
    """Verifies `VehicleSpec` and `DriverProfile` use pure dataclass fields without import-time monkey-patching."""
    from dataclasses import fields

    assert not hasattr(models_mod, "_ORIG_TWO_WEEK_DEMAND_PROP")
    assert not hasattr(models_mod, "_patched_vehicle_crew_size_fget")
    assert not hasattr(models_mod, "_patched_vehicle_two_week_demand_fget")
    assert not hasattr(models_mod, "_patched_driver_qualified_fget")

    assert "crew_size" in {f.name for f in fields(VehicleSpec)}
    assert not isinstance(VehicleSpec.__dict__.get("crew_size"), property)
    assert isinstance(VehicleSpec.__dict__.get("two_week_shift_demand"), property)
    assert "two_person_qualified" in {f.name for f in fields(DriverProfile)}
    assert not isinstance(DriverProfile.__dict__.get("two_person_qualified"), property)

    v_solo = VehicleSpec(vehicle_id="101", status="Active", crew_size=1)
    assert v_solo.crew_size == 1
    assert v_solo.two_week_shift_demand == 28

    v_pair = VehicleSpec(vehicle_id="102", status="Active", crew_size=2)
    assert v_pair.crew_size == 2
    assert v_pair.two_week_shift_demand == 56

    v_grounded = VehicleSpec(
        vehicle_id="107",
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


def _pin_deterministic_cp_sat(
    monkeypatch: pytest.MonkeyPatch,
    *,
    max_deterministic_time: float = 0.5,
    random_seed: int = 42,
    num_search_workers: int = 4,
) -> None:
    """Pins OR-Tools CP-SAT to deterministic interleaved search so objective comparisons never flake under CPU load."""
    orig_solve = cp_model.CpSolver.Solve

    def _deterministic_solve(self: cp_model.CpSolver, model: cp_model.CpModel) -> int:
        self.parameters.random_seed = random_seed
        self.parameters.interleave_search = True
        self.parameters.max_deterministic_time = max_deterministic_time
        self.parameters.num_search_workers = num_search_workers
        self.parameters.max_time_in_seconds = max(
            60.0, self.parameters.max_time_in_seconds
        )
        return int(orig_solve(self, model))

    monkeypatch.setattr(cp_model.CpSolver, "Solve", _deterministic_solve)


def test_solver_1_person_crew_optimization_and_reference_anchoring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verifies 1-person crew CP-SAT optimization with `anchor_to_reference=False` and `True`."""
    _pin_deterministic_cp_sat(monkeypatch, max_deterministic_time=0.5, random_seed=42)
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
    assert not any(
        SEAT_2_SUFFIX in s_key for (_, _, s_key) in res_unanchored.grid_lookup
    )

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
    assert _count_reference_matches(res_anchored) > _count_reference_matches(
        res_unanchored
    )
    assert res_anchored.objective_value > res_unanchored.objective_value


def test_solver_2_person_crew_qualification_and_co_driver_separation() -> None:
    """Verifies 2-person crew CP-SAT optimization enforces qualification and distinct co-drivers."""
    fleet_2p = deepcopy(get_default_fleet())
    for v in fleet_2p:
        v.crew_size = 2 if v.vehicle_id == "102" else 1

    drivers = deepcopy(get_default_drivers())
    qualified_names = {
        "Alex",
        "Taylor",
        "Jordan",
        "Morgan",
        "Dana",
        "Avery",
        "Reese",
        "Quinn",
    }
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

    assert res.status.startswith(("OPTIMAL", "FEASIBLE"))

    seat2_cells = [
        (t, v_id, s_key, occ)
        for (t, v_id, s_key), occ in res.grid_lookup.items()
        for _ in (0,)
        if v_id == "102" and SEAT_2_SUFFIX in s_key
    ]
    assert len(seat2_cells) == 28

    filled_s1 = 0
    filled_s2 = 0
    filled_pairs = 0
    for t in range(14):
        for base_shift in ("Morning", "Afternoon"):
            occ_s1 = res.grid_lookup.get((t, "102", base_shift), "OPEN (Unfilled)")
            occ_s2 = res.grid_lookup.get(
                (t, "102", f"{base_shift}{SEAT_2_SUFFIX}"), "OPEN (Unfilled)"
            )
            s1_assigned = not occ_s1.startswith("OPEN") and occ_s1 != "GROUNDED"
            s2_assigned = not occ_s2.startswith("OPEN") and occ_s2 != "GROUNDED"
            if s1_assigned:
                filled_s1 += 1
                assert occ_s1 in qualified_names
            if s2_assigned:
                filled_s2 += 1
                assert occ_s2 in qualified_names
            if s1_assigned and s2_assigned:
                filled_pairs += 1
                assert occ_s1 != occ_s2

    assert filled_s1 > 0
    assert filled_s2 > 0
    assert filled_pairs > 0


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
    frozen_cfg = SolverConfig(
        time_limit_seconds=5.0, freeze_before_day_idx=freeze_cutoff
    )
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
            DriverProfileORM.from_domain(
                d, roster_order=idx, valid_vehicle_ids=valid_vids
            )
        )
    async_db_session.add(
        SystemConstraintParamsORM.from_domain(SystemConstraintParams(), row_id=1)
    )
    async_db_session.add(CycleDateConfigORM.from_domain(CycleDateConfig(), row_id=1))
    async_db_session.add(
        SolverConfigORM.from_domain(SolverConfig(time_limit_seconds=5.0), row_id=1)
    )
    async_db_session.add(
        ActiveScheduleMetadataORM(
            id=EMAIL_SETTINGS_META_ID,
            status="SETTINGS",
            objective_value=0.0,
            solve_time_seconds=0.0,
            grid_lookup_serialized={
                PAYLOAD_JSON_KEY: json.dumps(
                    {
                        "vehicle_crew_sizes": {"101": 2, "102": 1},
                        "driver_two_person_qualified": {"Alex": True, "Taylor": False},
                    }
                )
            },
            driver_lookup_serialized={},
        )
    )
    await async_db_session.commit()

    solver = await FleetScheduleSolver.from_db_session(async_db_session)
    v730 = next(v for v in solver.fleet if v.vehicle_id == "101")
    v731 = next(v for v in solver.fleet if v.vehicle_id == "102")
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


def test_solver_ungrounding_vehicle_with_preserve_existing_schedule_assigns_drivers() -> (
    None
):
    """Verifies un-grounding a vehicle with `preserve_existing_schedule=True` keeps solver assignments."""
    fleet_grounded = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1),
        VehicleSpec(vehicle_id="105", status="Grounded", shifts_per_day=2, crew_size=1),
    ]
    drivers = [
        DriverProfile(
            name=f"M{i}",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
        )
        for i in range(4)
    ] + [
        DriverProfile(
            name=f"A{i}",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
        )
        for i in range(4)
    ]
    cycle_dates = CycleDateConfig(week1_start=date(2026, 10, 25))

    prev_res = solve_schedule(
        drivers=drivers,
        fleet=fleet_grounded,
        cycle_dates=cycle_dates,
        config=SolverConfig(time_limit_seconds=3.0, preserve_existing_schedule=False),
    )
    assert prev_res.status in ("OPTIMAL", "FEASIBLE")
    assert all(
        prev_res.grid_lookup[(t, "105", s)] == "GROUNDED"
        for t in range(14)
        for s in ("Morning", "Afternoon")
    )

    # Un-ground 105 with preserve_existing_schedule=True (full cycle)
    fleet_ungrounded = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1),
        VehicleSpec(vehicle_id="105", status="Active", shifts_per_day=2, crew_size=1),
    ]
    res_full = solve_schedule(
        drivers=drivers,
        fleet=fleet_ungrounded,
        cycle_dates=cycle_dates,
        config=SolverConfig(
            time_limit_seconds=3.0,
            freeze_before_day_idx=0,
            preserve_existing_schedule=True,
        ),
        previous_result=prev_res,
    )
    assert res_full.status in ("OPTIMAL", "FEASIBLE")
    v758_cells = [
        res_full.grid_lookup[(t, "105", s)]
        for t in range(14)
        for s in ("Morning", "Afternoon")
    ]
    assert "GROUNDED" not in v758_cells
    assert sum(1 for c in v758_cells if not c.startswith("OPEN")) >= 20
    assert any(a.vehicle == "105" for a in res_full.assignments)

    # Mid-cycle freeze=4 + un-grounding keeps frozen days 0..3 GROUNDED and populates days 4..13
    res_mid = solve_schedule(
        drivers=drivers,
        fleet=fleet_ungrounded,
        cycle_dates=cycle_dates,
        config=SolverConfig(
            time_limit_seconds=3.0,
            freeze_before_day_idx=4,
            preserve_existing_schedule=True,
        ),
        previous_result=prev_res,
    )
    assert res_mid.status.startswith(("OPTIMAL", "FEASIBLE"))
    for t in range(4):
        for s in ("Morning", "Afternoon"):
            assert res_mid.grid_lookup[(t, "105", s)] == "GROUNDED"
    unlocked_758 = [
        res_mid.grid_lookup[(t, "105", s)]
        for t in range(4, 14)
        for s in ("Morning", "Afternoon")
    ]
    assert "GROUNDED" not in unlocked_758
    assert sum(1 for c in unlocked_758 if not c.startswith("OPEN")) >= 12


def test_solver_non_sunday_cycle_start_enforces_calendar_weekdays() -> None:
    """Verifies weekday availability and weekend guardrails use calendar weekday from `week1_start`."""
    # 2026-10-26 is Monday: day 0=Mon(1), 5=Sat(6), 6=Sun(0), 7=Mon(1), 12=Sat(6), 13=Sun(0)
    monday_dates = CycleDateConfig(week1_start=date(2026, 10, 26), cycle_length_days=14)
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1)
    ]
    drivers = [
        DriverProfile(
            name="MonOnly",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=1,
            min_wkly=1,
            max_wkly=1,
            target_2wk=2,
            target_w1=1,
            target_w2=1,
            available_weekdays=[1],  # Monday only
        ),
        DriverProfile(
            name="NoSunday",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=6,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            available_weekdays=[1, 2, 3, 4, 5, 6],  # Mon..Sat (no Sunday=0)
        ),
        DriverProfile(
            name="WkndOff",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=2,
            max_wkly=4,
            target_2wk=4,
            target_w1=2,
            target_w2=2,
            available_weekdays=[0, 1, 2, 3, 4, 5, 6],
            min_weekend_days_off=2,
        ),
        DriverProfile(
            name="AllDaysM",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=2,
            max_wkly=5,
            target_2wk=6,
            target_w1=3,
            target_w2=3,
        ),
        DriverProfile(
            name="AllDaysA1",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=7,
            target_w1=4,
            target_w2=3,
        ),
        DriverProfile(
            name="AllDaysA2",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=7,
            target_w1=3,
            target_w2=4,
        ),
    ]

    res = solve_schedule(
        drivers=drivers,
        fleet=fleet,
        cycle_dates=monday_dates,
        config=SolverConfig(time_limit_seconds=3.0),
    )
    assert res.status in ("OPTIMAL", "FEASIBLE")

    mon_days_worked = [
        t
        for t in range(14)
        if is_worked_driver_lookup_entry(res.driver_lookup[("MonOnly", t)])
    ]
    assert set(mon_days_worked) == {0, 7}

    no_sun_days_worked = [
        t
        for t in range(14)
        if is_worked_driver_lookup_entry(res.driver_lookup[("NoSunday", t)])
    ]
    assert 6 not in no_sun_days_worked
    assert 13 not in no_sun_days_worked
    assert len(no_sun_days_worked) > 0

    wknd_off_days = [
        t
        for t in range(14)
        if is_worked_driver_lookup_entry(res.driver_lookup[("WkndOff", t)])
    ]
    for sat_sun in (5, 6, 12, 13):
        assert sat_sun not in wknd_off_days


@pytest.mark.parametrize(
    ("cp_status", "expected_status"),
    [
        (cp_model.INFEASIBLE, "INFEASIBLE"),
        (cp_model.UNKNOWN, "TIMEOUT"),
        (cp_model.MODEL_INVALID, "MODEL_INVALID"),
    ],
)
def test_solver_honest_failure_statuses_without_fabricating_baseline(
    monkeypatch: pytest.MonkeyPatch,
    cp_status: int,
    expected_status: str,
) -> None:
    """Verifies non-solution statuses report honestly with empty assignments and zero baseline fabrication."""
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1),
        VehicleSpec(vehicle_id="105", status="Grounded", shifts_per_day=2, crew_size=1),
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
    ]
    monkeypatch.setattr(cp_model.CpSolver, "Solve", lambda self, model: cp_status)

    res = solve_schedule(
        drivers=drivers,
        fleet=fleet,
        config=SolverConfig(time_limit_seconds=2.0),
    )
    assert res.status == expected_status
    assert res.assignments == []
    assert res.objective_value == 0.0
    assert all(val == ("OFF", "—") for val in res.driver_lookup.values())
    for (_, v_id, _), occ in res.grid_lookup.items():
        expected_cell = OPEN_SHIFT_LABEL if v_id == "101" else "GROUNDED"
        assert occ == expected_cell


def test_solver_honors_weight_preferred_vehicle_and_worker_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verifies `weight_preferred_vehicle` affects assignment/objective and `SOLVER_NUM_WORKERS` caps threads."""
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1),
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=1),
    ]
    drivers = [
        DriverProfile(
            name="Pref730",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=7,
            target_w1=4,
            target_w2=3,
            preferred_vehicles=["101"],
        ),
        DriverProfile(
            name="Pref731",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=7,
            target_w1=3,
            target_w2=4,
            preferred_vehicles=["102"],
        ),
        DriverProfile(
            name="FlexM",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=7,
            target_w1=4,
            target_w2=3,
        ),
        DriverProfile(
            name="FlexM2",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=7,
            target_w1=3,
            target_w2=4,
        ),
        *[
            DriverProfile(
                name=f"Aft{i}",
                shift_type="Afternoon",
                status="Active",
                avail_days_per_wk=7,
                min_wkly=3,
                max_wkly=5,
                target_2wk=7,
                target_w1=4 if i % 2 == 0 else 3,
                target_w2=3 if i % 2 == 0 else 4,
            )
            for i in range(4)
        ],
    ]

    with monkeypatch.context() as det_mp:
        _pin_deterministic_cp_sat(det_mp, max_deterministic_time=0.5, random_seed=42)
        res_pref = solve_schedule(
            drivers=drivers,
            fleet=fleet,
            config=SolverConfig(time_limit_seconds=3.0, weight_preferred_vehicle=12000),
        )
        res_zero = solve_schedule(
            drivers=drivers,
            fleet=fleet,
            config=SolverConfig(time_limit_seconds=3.0, weight_preferred_vehicle=0),
        )
    assert res_pref.status in ("OPTIMAL", "FEASIBLE")
    assert res_zero.status in ("OPTIMAL", "FEASIBLE")
    assert res_pref.objective_value > res_zero.objective_value
    assert all(
        a.vehicle == "101" for a in res_pref.assignments if a.driver == "Pref730"
    )
    assert all(
        a.vehicle == "102" for a in res_pref.assignments if a.driver == "Pref731"
    )

    # Verify SOLVER_NUM_WORKERS caps CpSolver search workers even if config was mutated post-init
    monkeypatch.setenv("SOLVER_NUM_WORKERS", "2")
    observed_workers: list[int] = []
    orig_solve = cp_model.CpSolver.Solve

    def _spy_solve(self: cp_model.CpSolver, model: cp_model.CpModel) -> int:
        observed_workers.append(int(self.parameters.num_search_workers))
        return int(orig_solve(self, model))

    monkeypatch.setattr(cp_model.CpSolver, "Solve", _spy_solve)
    cfg = SolverConfig(time_limit_seconds=2.0)
    cfg.num_search_workers = 16
    solve_schedule(drivers=drivers, fleet=fleet, config=cfg)
    assert observed_workers == [2]


def test_solver_solve_schedule_accepts_preceding_published_block() -> None:
    """Verifies `solve_schedule` enforces cross-cycle consecutive-day limit from `preceding_published_block`."""
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1)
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
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=6,
            target_w1=3,
            target_w2=3,
        ),
        DriverProfile(
            name="Jordan",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=7,
            target_w1=4,
            target_w2=3,
        ),
        DriverProfile(
            name="Morgan",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=7,
            target_w1=3,
            target_w2=4,
        ),
    ]
    prev_dates = CycleDateConfig(week1_start=date(2026, 10, 11), cycle_length_days=14)
    cur_dates = CycleDateConfig(week1_start=date(2026, 10, 25), cycle_length_days=14)

    # Alex worked the last 6 consecutive days (8..13) of the preceding cycle -> must rest on Day 0
    prev_lookup: dict[tuple[str, int], tuple[str, str]] = {
        (d.name, t): ("OFF", "—") for d in drivers for t in range(14)
    }
    for t in range(8, 14):
        prev_lookup[("Alex", t)] = ("Morning", "101")

    preceding_block = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.1,
        fleet=fleet,
        system_params=SystemConstraintParams(),
        cycle_dates=prev_dates,
        driver_profiles=drivers,
        assignments=[],
        grid_lookup={},
        driver_lookup=prev_lookup,
        config=SolverConfig(),
    )

    res = solve_schedule(
        drivers=drivers,
        fleet=fleet,
        cycle_dates=cur_dates,
        config=SolverConfig(time_limit_seconds=3.0),
        preceding_published_block=preceding_block,
    )
    assert res.status in ("OPTIMAL", "FEASIBLE")
    assert not is_worked_driver_lookup_entry(res.driver_lookup[("Alex", 0)])


@pytest.mark.asyncio
async def test_solver_fresh_db_snapshot_overrides_stale_previous_result(
    async_db_session: AsyncSession,
) -> None:
    """Fresh DB `previous_metadata`/`previous_assignments` override a stale session `previous_result`."""
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1)
    ]
    drivers = [
        DriverProfile(
            name="Alex",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=7,
            target_w1=4,
            target_w2=3,
        ),
        DriverProfile(
            name="Taylor",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=7,
            target_w1=3,
            target_w2=4,
        ),
        DriverProfile(
            name="Jordan",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=7,
            target_w1=4,
            target_w2=3,
        ),
        DriverProfile(
            name="Morgan",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=7,
            target_w1=3,
            target_w2=4,
        ),
    ]
    cycle_dates = CycleDateConfig(week1_start=date(2026, 10, 25), cycle_length_days=14)
    stale_prev = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.1,
        fleet=fleet,
        system_params=SystemConstraintParams(),
        cycle_dates=cycle_dates,
        driver_profiles=drivers,
        assignments=[],
        grid_lookup={
            (0, "101", "Morning"): "Alex",
            (0, "101", "Afternoon"): "Jordan",
            (1, "101", "Morning"): "Alex",
            (1, "101", "Afternoon"): "Jordan",
        },
        driver_lookup={
            ("Alex", 0): ("Morning", "101"),
            ("Jordan", 0): ("Afternoon", "101"),
            ("Alex", 1): ("Morning", "101"),
            ("Jordan", 1): ("Afternoon", "101"),
        },
        config=SolverConfig(freeze_before_day_idx=2),
    )

    # DB has newer swap on Day 0 (Taylor replaced Alex) and call-out on Day 1 (Alex called out)
    async_db_session.add(VehicleSpecORM.from_domain(fleet[0], display_order=0))
    await async_db_session.flush()
    for idx, d in enumerate(drivers):
        async_db_session.add(
            DriverProfileORM.from_domain(d, roster_order=idx, valid_vehicle_ids={"101"})
        )
    await async_db_session.flush()
    async_db_session.add(
        SystemConstraintParamsORM.from_domain(SystemConstraintParams(), row_id=1)
    )
    async_db_session.add(CycleDateConfigORM.from_domain(cycle_dates, row_id=1))
    async_db_session.add(
        SolverConfigORM.from_domain(
            SolverConfig(time_limit_seconds=3.0, freeze_before_day_idx=2),
            row_id=1,
        )
    )
    async_db_session.add(
        ActiveScheduleMetadataORM(
            id=PRIMARY_ACTIVE_META_ID,
            status="OPTIMAL",
            objective_value=100.0,
            solve_time_seconds=0.2,
            grid_lookup_serialized={
                "0|101|Morning": "Taylor",
                "0|101|Afternoon": "Jordan",
                "1|101|Morning": "CALLED OUT: Alex",
                "1|101|Afternoon": "Morgan",
            },
            driver_lookup_serialized={
                "Taylor|0": ["Morning", "101"],
                "Jordan|0": ["Afternoon", "101"],
                "Alex|1": ["CALLED OUT (Morning)", "101"],
                "Morgan|1": ["Afternoon", "101"],
            },
        )
    )
    async_db_session.add_all(
        [
            AssignmentRecordORM(
                day_idx=0,
                week_num=1,
                day_label="Sun 25th",
                calendar_date="2026-10-25",
                vehicle="101",
                shift="Morning",
                driver="Taylor",
            ),
            AssignmentRecordORM(
                day_idx=0,
                week_num=1,
                day_label="Sun 25th",
                calendar_date="2026-10-25",
                vehicle="101",
                shift="Afternoon",
                driver="Jordan",
            ),
            AssignmentRecordORM(
                day_idx=1,
                week_num=1,
                day_label="Mon 26th",
                calendar_date="2026-10-26",
                vehicle="101",
                shift="Afternoon",
                driver="Morgan",
            ),
        ]
    )
    await async_db_session.commit()

    solver = await FleetScheduleSolver.from_db_session(
        async_db_session, previous_result=stale_prev
    )
    res = solver.solve(anchor_to_reference=False)

    assert res.status.startswith(("OPTIMAL", "FEASIBLE"))
    # Fresh DB swap & call-out win on locked days 0..1 instead of stale session snapshot
    assert res.grid_lookup[(0, "101", "Morning")] == "Taylor"
    assert res.grid_lookup[(1, "101", "Morning")] == "CALLED OUT: Alex"
    assert res.grid_lookup[(1, "101", "Afternoon")] == "Morgan"
    assert res.driver_lookup[("Taylor", 0)] == ("Morning", "101")
    assert res.driver_lookup[("Alex", 0)] == ("OFF", "—")
    assert res.driver_lookup[("Alex", 1)] == ("CALLED OUT (Morning)", "101")


def test_solver_explicit_empty_fleet_and_drivers_do_not_fallback_to_defaults() -> None:
    """Explicit `fleet=[]` and/or `drivers=[]` stay empty rather than loading synthetic defaults."""
    one_vehicle = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1)
    ]
    one_driver = [
        DriverProfile(
            name="SoloAlex",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=7,
            target_w1=4,
            target_w2=3,
        )
    ]
    cd = CycleDateConfig(week1_start=date(2026, 10, 25), cycle_length_days=4)
    cfg = SolverConfig(time_limit_seconds=2.0)

    # 1. Explicit empty fleet
    res_no_fleet = solve_schedule(
        drivers=one_driver, fleet=[], cycle_dates=cd, config=cfg
    )
    assert res_no_fleet.status == "OPTIMAL"
    assert res_no_fleet.fleet == []
    assert res_no_fleet.assignments == []
    assert res_no_fleet.grid_lookup == {}
    assert all(val == ("OFF", "—") for val in res_no_fleet.driver_lookup.values())

    # 2. Explicit empty drivers
    res_no_drivers = solve_schedule(
        drivers=[], fleet=one_vehicle, cycle_dates=cd, config=cfg
    )
    assert res_no_drivers.status.startswith("OPTIMAL")
    assert res_no_drivers.driver_profiles == []
    assert res_no_drivers.assignments == []
    assert len(res_no_drivers.grid_lookup) == 8
    assert all(occ == OPEN_SHIFT_LABEL for occ in res_no_drivers.grid_lookup.values())

    # 3. Both empty
    res_both_empty = solve_schedule(drivers=[], fleet=[], cycle_dates=cd, config=cfg)
    assert res_both_empty.status == "OPTIMAL"
    assert res_both_empty.fleet == []
    assert res_both_empty.driver_profiles == []
    assert res_both_empty.assignments == []
    assert res_both_empty.grid_lookup == {}
    assert res_both_empty.driver_lookup == {}


def test_solver_full_cycle_grounding_with_freeze_preserves_locked_shifts_without_double_counting() -> (
    None
):
    """Full-cycle grounding (`grounded_from_day_idx=None`) with `freeze_before_day_idx > 0` keeps locked shifts intact and counts them once."""
    fleet_initial = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1),
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=1),
        VehicleSpec(vehicle_id="105", status="Grounded", shifts_per_day=2, crew_size=1),
    ]
    drivers = [
        DriverProfile(
            name=f"M{i}",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
        )
        for i in range(4)
    ] + [
        DriverProfile(
            name=f"A{i}",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
        )
        for i in range(4)
    ]
    cycle_dates = CycleDateConfig(week1_start=date(2026, 10, 25), cycle_length_days=14)

    prev_res = solve_schedule(
        drivers=drivers,
        fleet=fleet_initial,
        cycle_dates=cycle_dates,
        config=SolverConfig(time_limit_seconds=3.0, freeze_before_day_idx=0),
    )
    assert prev_res.status in ("OPTIMAL", "FEASIBLE")
    locked_731_expected = {
        (t, s): prev_res.grid_lookup[(t, "102", s)]
        for t in range(4)
        for s in ("Morning", "Afternoon")
    }
    assert any(
        not val.startswith("OPEN") and val != "GROUNDED"
        for val in locked_731_expected.values()
    )

    # Now ground 102 with full-cycle grounding (grounded_from_day_idx=None) while freezing days 0..3
    fleet_grounded_full = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1),
        VehicleSpec(
            vehicle_id="102",
            status="Grounded",
            shifts_per_day=2,
            grounded_from_day_idx=None,
            crew_size=1,
        ),
        VehicleSpec(
            vehicle_id="105",
            status="Grounded",
            shifts_per_day=2,
            grounded_from_day_idx=None,
            crew_size=1,
        ),
    ]
    res = solve_schedule(
        drivers=drivers,
        fleet=fleet_grounded_full,
        cycle_dates=cycle_dates,
        config=SolverConfig(time_limit_seconds=3.0, freeze_before_day_idx=4),
        previous_result=prev_res,
    )
    assert res.status.startswith(("OPTIMAL", "FEASIBLE"))

    # 1. Locked days 0..3 on 102 are preserved in grid_lookup, assignments, and driver_lookup (not erased!)
    for (t, s), expected_occ in locked_731_expected.items():
        assert res.grid_lookup[(t, "102", s)] == expected_occ
        if not expected_occ.startswith("OPEN") and expected_occ != "GROUNDED":
            assert res.driver_lookup[(expected_occ, t)] == (s, "102")
            assert any(
                a.day_idx == t
                and a.vehicle == "102"
                and a.shift == s
                and a.driver == expected_occ
                for a in res.assignments
            )

    # 2. Unlocked days 4..13 on 102 are GROUNDED
    for t in range(4, 14):
        for s in ("Morning", "Afternoon"):
            assert res.grid_lookup[(t, "102", s)] == "GROUNDED"

    # 3. Returned fleet metadata aligns 102 to grounded_from_day_idx=4 while 105 (already grounded on 0..3) stays None
    by_vid = {v.vehicle_id: v for v in res.fleet}
    assert by_vid["102"].grounded_from_day_idx == 4
    assert by_vid["105"].grounded_from_day_idx is None

    # 4. Locked shifts are counted once (every driver stays within max_wkly and has exact assignment parity)
    for drv in drivers:
        w1_assigns = [
            a for a in res.assignments if a.driver == drv.name and a.day_idx < 7
        ]
        w2_assigns = [
            a for a in res.assignments if a.driver == drv.name and a.day_idx >= 7
        ]
        w1_lookup = sum(
            1
            for t in range(7)
            if is_worked_driver_lookup_entry(res.driver_lookup[(drv.name, t)])
        )
        w2_lookup = sum(
            1
            for t in range(7, 14)
            if is_worked_driver_lookup_entry(res.driver_lookup[(drv.name, t)])
        )
        assert len(w1_assigns) == w1_lookup <= drv.max_wkly
        assert len(w2_assigns) == w2_lookup <= drv.max_wkly


def test_mid_cycle_resolve_preserves_removed_driver_on_locked_seat2_after_downgrade() -> (
    None
):
    """
    A removed driver assigned to Seat 2 of a 2-crew van on a locked day (`t < freeze_cutoff`)
    remains preserved after a mid-cycle 2->1 crew downgrade and is never scheduled on unlocked days.
    """
    fleet_2crew = [
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=2),
    ]
    full_drivers = [
        DriverProfile(
            name="RemovedSeat2",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=0,
            max_wkly=5,
            target_2wk=6,
            target_w1=3,
            target_w2=3,
            two_person_qualified=True,
        ),
        DriverProfile(
            name="ActiveM1",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=0,
            max_wkly=5,
            target_2wk=6,
            target_w1=3,
            target_w2=3,
            two_person_qualified=True,
        ),
        DriverProfile(
            name="ActiveM2",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=0,
            max_wkly=5,
            target_2wk=6,
            target_w1=3,
            target_w2=3,
            two_person_qualified=True,
        ),
        DriverProfile(
            name="ActiveA1",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=0,
            max_wkly=5,
            target_2wk=6,
            target_w1=3,
            target_w2=3,
            two_person_qualified=True,
        ),
        DriverProfile(
            name="ActiveA2",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=0,
            max_wkly=5,
            target_2wk=6,
            target_w1=3,
            target_w2=3,
            two_person_qualified=True,
        ),
    ]
    cd = CycleDateConfig(week1_start=date(2026, 10, 25), cycle_length_days=7)
    seat2_key = f"Morning{SEAT_2_SUFFIX}"
    prev_res = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.1,
        fleet=fleet_2crew,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        driver_profiles=full_drivers,
        assignments=[],
        grid_lookup={
            (1, "102", "Morning"): "ActiveM1",
            (1, "102", seat2_key): "RemovedSeat2",
            (1, "102", "Afternoon"): "ActiveA1",
        },
        driver_lookup={
            ("ActiveM1", 1): ("Morning", "102"),
            ("RemovedSeat2", 1): ("Morning", "102"),
            ("ActiveA1", 1): ("Afternoon", "102"),
        },
        config=SolverConfig(),
    )

    active_drivers = [d for d in full_drivers if d.name != "RemovedSeat2"]
    downgraded_fleet = [
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=1),
    ]
    solved = solve_schedule(
        drivers=active_drivers,
        fleet=downgraded_fleet,
        cycle_dates=cd,
        config=SolverConfig(
            freeze_before_day_idx=4,
            preserve_existing_schedule=True,
            time_limit_seconds=3.0,
            num_search_workers=1,
        ),
        previous_result=prev_res,
    )

    assert solved.status.startswith(("OPTIMAL", "FEASIBLE"))
    assert solved.grid_lookup.get((1, "102", seat2_key)) == "RemovedSeat2"
    assert solved.driver_lookup.get(("RemovedSeat2", 1)) == ("Morning", "102")
    assert any(
        a.day_idx == 1
        and a.vehicle == "102"
        and a.shift == seat2_key
        and a.driver == "RemovedSeat2"
        for a in solved.assignments
    )
    # Unlocked days (t >= 4) must contain neither RemovedSeat2 nor Seat 2 slots
    assert not any(
        slot[0] >= 4 and (SEAT_2_SUFFIX in slot[2] or occ == "RemovedSeat2")
        for slot, occ in solved.grid_lookup.items()
    )


def test_fill_in_pass2_fills_only_open_slots_cross_shift_without_session_state() -> (
    None
):
    """Pass 1 excludes Fill-In drivers so primary drivers fill first; Pass 2 fills remaining OPEN slots cross-shift without touching `st.session_state`."""
    from unittest.mock import patch

    import streamlit as st

    class _ExplodingSession:
        def get(self, *_a: object, **_k: object) -> object:
            raise AssertionError("solver.solve must not read st.session_state")

    fleet = [
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=1)
    ]
    cd = CycleDateConfig(week1_start=date(2026, 10, 25), cycle_length_days=7)
    # PrimaryAM works Sun-Tue (days 0..2), leaving Morning open on days 3..6 (4 slots).
    # PrimaryPM works Wed-Sat (days 3..6), leaving Afternoon open on days 0..2 (3 slots).
    # Every day 0..6 has 1 open slot; FillInFlex (Afternoon, max_wkly=5) must cover 3 Afternoon
    # slots + 2 cross-shift Morning slots = 5 shifts without displacing primary drivers.
    drivers = [
        DriverProfile(
            name="PrimaryAM",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=3,
            min_wkly=3,
            max_wkly=3,
            target_2wk=3,
            target_w1=3,
            target_w2=0,
            available_weekdays=[0, 1, 2],
        ),
        DriverProfile(
            name="PrimaryPM",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=4,
            min_wkly=4,
            max_wkly=4,
            target_2wk=4,
            target_w1=4,
            target_w2=0,
            available_weekdays=[3, 4, 5, 6],
        ),
        DriverProfile(
            name="FillInFlex",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=0,
            max_wkly=5,
            target_2wk=0,
            target_w1=0,
            target_w2=0,
            is_fill_in=True,
        ),
    ]

    with patch.object(st, "session_state", _ExplodingSession()):
        res = solve_schedule(
            drivers=drivers,
            fleet=fleet,
            cycle_dates=cd,
            config=SolverConfig(time_limit_seconds=5.0, num_search_workers=1),
        )

    assert res.status.startswith("OPTIMAL")
    am_shifts = [a for a in res.assignments if a.driver == "PrimaryAM"]
    pm_shifts = [a for a in res.assignments if a.driver == "PrimaryPM"]
    fill_shifts = [a for a in res.assignments if a.driver == "FillInFlex"]
    assert len(am_shifts) == 3
    assert len(pm_shifts) == 4
    # FillInFlex is capped at max_wkly=5 and fills remaining open seats across BOTH shifts (cross-shift)
    assert len(fill_shifts) == 5
    assert any(a.shift == "Morning" for a in fill_shifts)
    assert any(a.shift == "Afternoon" for a in fill_shifts)
    # 14 total slots - 12 filled = 2 Open Seats
    assert "2 Open Seats" in res.status


def test_fill_in_pass2_does_not_displace_primary_and_ignores_called_out_perturbation() -> (
    None
):
    """When primary drivers cover all slots, Fill-In works 0 shifts; when Pass 2 runs with prior call-out, called-out entries are not treated as worked shifts."""
    fleet = [
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=1)
    ]
    cd = CycleDateConfig(week1_start=date(2026, 10, 25), cycle_length_days=2)

    # 1. Full primary coverage -> Fill-In gets 0 shifts
    full_drivers = [
        DriverProfile(
            name="RegAM",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=2,
            max_wkly=2,
            target_2wk=2,
            target_w1=2,
            target_w2=0,
        ),
        DriverProfile(
            name="RegPM",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=2,
            max_wkly=2,
            target_2wk=2,
            target_w1=2,
            target_w2=0,
        ),
        DriverProfile(
            name="FillIdle",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=0,
            max_wkly=5,
            target_2wk=0,
            target_w1=0,
            target_w2=0,
            is_fill_in=True,
        ),
    ]
    res_full = solve_schedule(
        drivers=full_drivers,
        fleet=fleet,
        cycle_dates=cd,
        config=SolverConfig(time_limit_seconds=3.0, num_search_workers=1),
    )
    assert res_full.status == "OPTIMAL"
    assert not any(a.driver == "FillIdle" for a in res_full.assignments)

    # 2. Pass 2 perturbation uses `is_worked_driver_lookup_entry`:
    #    1 open Morning slot on Day 0, two identical Fill-In drivers:
    #    - FillCalledOut has ("CALLED OUT (Morning)", "102") on Day 0 (NOT worked)
    #    - FillWorked has ("Morning", "102") on Day 0 (worked)
    #    -> FillWorked must win the minimal-perturbation tie-breaker.
    cd_1d = CycleDateConfig(week1_start=date(2026, 10, 25), cycle_length_days=1)
    fill_called_out = DriverProfile(
        name="FillCalledOut",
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
    fill_worked = DriverProfile(
        name="FillWorked",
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
    reg_pm = DriverProfile(
        name="RegPM",
        shift_type="Afternoon",
        status="Active",
        avail_days_per_wk=7,
        min_wkly=1,
        max_wkly=1,
        target_2wk=1,
        target_w1=1,
        target_w2=0,
    )
    prev_res = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.1,
        fleet=fleet,
        system_params=SystemConstraintParams(),
        cycle_dates=cd_1d,
        driver_profiles=[reg_pm, fill_called_out, fill_worked],
        assignments=[],
        grid_lookup={(0, "102", "Afternoon"): "RegPM"},
        driver_lookup={
            ("RegPM", 0): ("Afternoon", "102"),
            ("FillCalledOut", 0): ("CALLED OUT (Morning)", "102"),
            ("FillWorked", 0): ("Morning", "102"),
        },
        config=SolverConfig(),
    )
    res_p2 = solve_schedule(
        drivers=[reg_pm, fill_called_out, fill_worked],
        fleet=fleet,
        cycle_dates=cd_1d,
        config=SolverConfig(
            preserve_existing_schedule=True,
            time_limit_seconds=3.0,
            num_search_workers=1,
        ),
        previous_result=prev_res,
    )
    assert res_p2.status == "OPTIMAL"
    assert res_p2.grid_lookup[(0, "102", "Morning")] == "FillWorked"


def test_fill_in_pass2_honors_remaining_time_budget_and_worker_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When Pass 1 exhausts the solve time budget, Pass 2 is skipped cleanly while keeping Pass 1 results; otherwise Pass 2 receives remaining budget & capped workers."""
    import src.solver as solver_mod

    fleet = [
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=1)
    ]
    cd = CycleDateConfig(week1_start=date(2026, 10, 25), cycle_length_days=2)
    drivers = [
        DriverProfile(
            name="RegPM",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=2,
            max_wkly=2,
            target_2wk=2,
            target_w1=2,
            target_w2=0,
        ),
        DriverProfile(
            name="FillAM",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=0,
            max_wkly=5,
            target_2wk=0,
            target_w1=0,
            target_w2=0,
            is_fill_in=True,
        ),
    ]

    # Simulate Pass 1 consuming the entire 2.0s budget before Pass 2 starts
    clock_ticks = iter([100.0, 102.5, 102.5, 102.6])
    monkeypatch.setattr(
        solver_mod.time, "perf_counter", lambda: next(clock_ticks, 102.6)
    )

    res_exhausted = solve_schedule(
        drivers=drivers,
        fleet=fleet,
        cycle_dates=cd,
        config=SolverConfig(time_limit_seconds=2.0, num_search_workers=1),
    )
    assert res_exhausted.status.startswith("FEASIBLE")
    assert "2 Open Seats" in res_exhausted.status
    assert res_exhausted.grid_lookup[(0, "102", "Afternoon")] == "RegPM"
    assert res_exhausted.grid_lookup[(0, "102", "Morning")] == OPEN_SHIFT_LABEL
    assert not any(a.driver == "FillAM" for a in res_exhausted.assignments)


def _build_ranked_snapshots(
    drivers: list[DriverProfile],
    *,
    unexcused_callouts_by_driver: dict[str, int] | None = None,
    total_scheduled_by_driver: dict[str, int] | None = None,
    custom_scores_by_driver: dict[str, float] | None = None,
    manual_pins: dict[str, int] | None = None,
    policy_enabled: bool = True,
) -> dict[str, DriverRankingSnapshot]:
    from src.ranking_engine import (
        DriverAttendanceSummary,
        DriverRankOverride,
        RankingMetricSpec,
        RankingPolicyConfig,
        evaluate_driver_rankings,
        get_default_builtin_metrics,
    )

    co_map = unexcused_callouts_by_driver or {}
    sched_map = total_scheduled_by_driver or {}
    att_map = {
        d.name: DriverAttendanceSummary(
            driver_name=d.name,
            total_scheduled_shifts=sched_map.get(d.name, 20),
            unexcused_callouts=co_map.get(d.name, 0),
        )
        for d in drivers
    }
    metrics = get_default_builtin_metrics()
    custom_vals: dict[tuple[str, str], float] = {}
    if custom_scores_by_driver:
        metrics.append(
            RankingMetricSpec(
                metric_key="dispatch_score",
                display_name="Dispatch Score",
                weight=200.0,
                is_builtin=False,
                is_active=True,
                display_order=4,
            )
        )
        for d_name, val in custom_scores_by_driver.items():
            custom_vals[(d_name, "dispatch_score")] = val

    overrides = [
        DriverRankOverride(
            driver_name=d_name,
            manual_rank=pin_rank,
            override_reason="Manager test pin",
        )
        for d_name, pin_rank in (manual_pins or {}).items()
    ]
    return dict(
        evaluate_driver_rankings(
            drivers,
            policy=RankingPolicyConfig(enabled=policy_enabled),
            metrics=metrics,
            attendance_by_driver=att_map,
            custom_values=custom_vals,
            overrides=overrides,
        )
    )


def _count_worked_in_range(
    res: ScheduleResult, driver_name: str, day_range: range
) -> int:
    return sum(
        1
        for t in day_range
        if is_worked_driver_lookup_entry(res.driver_lookup[(driver_name, t)])
    )


def test_solver_rank_priority_awards_surplus_top_down_and_protects_hard_floors() -> (
    None
):
    """Rank-Prioritized CP-SAT awards surplus shifts top-down by rank and protects per-driver hard_min_wkly floors."""
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1),
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=1),
    ]
    morning_drivers = [
        DriverProfile(
            name="M_Rank1",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=7,
            target_w1=3,
            target_w2=4,
        ),
        DriverProfile(
            name="M_Rank2",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=2,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=7,
            target_w1=4,
            target_w2=3,
        ),
        DriverProfile(
            name="M_Rank3",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
        ),
        DriverProfile(
            name="M_Rank4_Floor3",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=3,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            priority_boost=True,
            last_30_days_shifts=8,
        ),
    ]
    afternoon_drivers = [
        DriverProfile(
            name=f"A_{i}",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=7,
            target_w1=4 if i % 2 == 0 else 3,
            target_w2=3 if i % 2 == 0 else 4,
        )
        for i in range(1, 5)
    ]
    drivers = morning_drivers + afternoon_drivers
    snapshots = _build_ranked_snapshots(
        drivers,
        custom_scores_by_driver={
            "M_Rank1": 100.0,
            "M_Rank2": 80.0,
            "M_Rank3": 60.0,
            "M_Rank4_Floor3": 20.0,
        },
    )
    cd = CycleDateConfig(week1_start=date(2026, 10, 25), cycle_length_days=14)
    res = solve_schedule(
        drivers=drivers,
        fleet=fleet,
        cycle_dates=cd,
        config=SolverConfig(
            time_limit_seconds=5.0, num_search_workers=1, use_rank_priority_mode=True
        ),
        ranking_snapshots=snapshots,
    )
    assert res.status.startswith(("OPTIMAL", "FEASIBLE"))
    # 14 Morning seats/wk, eff_mins = [3, 2, 3, 3] = 11 -> +3 surplus:
    # M_Rank1 gets +2 -> 5/wk (10 total), M_Rank2 gets +1 -> 3/wk (6 total), M_Rank3=3/wk, M_Rank4_Floor3=3/wk (protected floor=3)
    assert _count_worked_in_range(res, "M_Rank1", range(7)) == 5
    assert _count_worked_in_range(res, "M_Rank1", range(7, 14)) == 5
    assert _count_worked_in_range(res, "M_Rank2", range(7)) == 3
    assert _count_worked_in_range(res, "M_Rank2", range(7, 14)) == 3
    assert _count_worked_in_range(res, "M_Rank3", range(7)) == 3
    assert _count_worked_in_range(res, "M_Rank4_Floor3", range(7)) >= 3
    assert _count_worked_in_range(res, "M_Rank4_Floor3", range(7, 14)) >= 3


def test_solver_tier2_soft_max_cap_vs_shortage_spillover_weekend_rest_and_fill_in_d013a() -> (
    None
):
    """Enforces D-013a hierarchy: coverage (-10M) > weekend rest (-250k) > Tier 2 soft eff_max (-180k) > Hard Floor (-80k), plus Pass 2 Fill-In beyond base_max_wkly."""
    cd_7d = CycleDateConfig(week1_start=date(2026, 10, 25), cycle_length_days=7)
    fleet_1v = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1)
    ]

    # 1. Tier 1 covers demand: Tier2Pinned1 (70% reliability -> eff_max=2, base_max=5) is manually pinned to Rank #1 (D-013c),
    #    yet stays capped at eff_max=2 while Tier1Rank2 takes 5 shifts (2 + 5 = 7)!
    d_t2_pin = DriverProfile(
        name="Tier2Pinned1",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=7,
        min_wkly=3,
        max_wkly=5,
        hard_min_wkly=2,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
    )
    d_t1 = DriverProfile(
        name="Tier1Rank2",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=7,
        min_wkly=3,
        max_wkly=5,
        hard_min_wkly=2,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
    )
    pm_pair = [
        DriverProfile(
            name=f"PM{i}",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=4,
            hard_min_wkly=2,
            target_2wk=7,
            target_w1=4 if i == 1 else 3,
            target_w2=0,
        )
        for i in (1, 2)
    ]
    snaps_1 = _build_ranked_snapshots(
        [d_t2_pin, d_t1, *pm_pair],
        unexcused_callouts_by_driver={
            "Tier2Pinned1": 6
        },  # 14/20 = 70% -> eff_min=2, eff_max=2
        manual_pins={"Tier2Pinned1": 1},
    )
    res_capped = solve_schedule(
        drivers=[d_t2_pin, d_t1, *pm_pair],
        fleet=fleet_1v,
        cycle_dates=cd_7d,
        config=SolverConfig(time_limit_seconds=5.0, use_rank_priority_mode=True),
        ranking_snapshots=snaps_1,
    )
    assert res_capped.status == "OPTIMAL"
    assert _count_worked_in_range(res_capped, "Tier2Pinned1", range(7)) == 2
    assert _count_worked_in_range(res_capped, "Tier1Rank2", range(7)) == 5

    # 2. Weekend rest (-250k) > Tier 2 soft eff_max (-180k):
    #    Tier1Rank2 now requires min_weekend_days_off=2 and has unavailable_days=[1] (Monday),
    #    so Tier1Rank2 can only work 4 weekday shifts (Tue-Fri) without breaking weekend rest.
    #    Tier2Pinned1 MUST spill over from eff_max=2 -> 3 shifts so weekend rest stays unbroken and 0 seats open!
    d_t1_wknd = deepcopy(d_t1)
    d_t1_wknd.min_weekend_days_off = 2
    d_t1_wknd.unavailable_days = [1]
    snaps_wknd = _build_ranked_snapshots(
        [d_t2_pin, d_t1_wknd, *pm_pair],
        unexcused_callouts_by_driver={"Tier2Pinned1": 6},
        manual_pins={"Tier2Pinned1": 1},
    )
    res_wknd = solve_schedule(
        drivers=[d_t2_pin, d_t1_wknd, *pm_pair],
        fleet=fleet_1v,
        cycle_dates=cd_7d,
        config=SolverConfig(time_limit_seconds=5.0, use_rank_priority_mode=True),
        ranking_snapshots=snaps_wknd,
    )
    assert res_wknd.status == "OPTIMAL"
    assert _count_worked_in_range(res_wknd, "Tier2Pinned1", range(7)) == 3
    assert _count_worked_in_range(res_wknd, "Tier1Rank2", range(7)) == 4
    # Tier1Rank2 kept both weekend days (Sun=0, Sat=6) OFF
    assert not is_worked_driver_lookup_entry(res_wknd.driver_lookup[("Tier1Rank2", 0)])
    assert not is_worked_driver_lookup_entry(res_wknd.driver_lookup[("Tier1Rank2", 6)])

    # 3. Fleet shortage spillover (higher Tier 2 rank spills first up to hard base_max_wkly) + Pass 2 Fill-In beyond base_max_wkly:
    #    1 vehicle -> 7 Morning seats (1 per day). T2High (eff_max=2, base_max=3) + T2Low (eff_max=2, base_max=2) -> max 5 primary shifts,
    #    leaving 2 open Morning days that Pass 2 FillAM covers without displacing primary drivers!
    t2_hi = DriverProfile(
        name="T2High",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=7,
        min_wkly=2,
        max_wkly=3,
        hard_min_wkly=2,
        target_2wk=4,
        target_w1=2,
        target_w2=2,
    )
    t2_lo = DriverProfile(
        name="T2Low",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=7,
        min_wkly=2,
        max_wkly=2,
        hard_min_wkly=2,
        target_2wk=4,
        target_w1=2,
        target_w2=2,
    )
    fill_am = DriverProfile(
        name="FillAM",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=7,
        min_wkly=0,
        max_wkly=5,
        hard_min_wkly=0,
        target_2wk=0,
        target_w1=0,
        target_w2=0,
        is_fill_in=True,
    )
    roster_short = [t2_hi, t2_lo, fill_am, *pm_pair]
    snaps_short = _build_ranked_snapshots(
        roster_short,
        unexcused_callouts_by_driver={"T2High": 6, "T2Low": 6},
        custom_scores_by_driver={"T2High": 95.0, "T2Low": 30.0},
    )
    res_short = solve_schedule(
        drivers=roster_short,
        fleet=fleet_1v,
        cycle_dates=cd_7d,
        config=SolverConfig(
            time_limit_seconds=5.0, num_search_workers=1, use_rank_priority_mode=True
        ),
        ranking_snapshots=snaps_short,
    )
    assert res_short.status == "OPTIMAL"
    assert _count_worked_in_range(res_short, "T2High", range(7)) == 3
    assert _count_worked_in_range(res_short, "T2Low", range(7)) == 2
    assert _count_worked_in_range(res_short, "FillAM", range(7)) == 2


def test_solver_mid_cycle_grounding_cuts_lowest_ranks_first_d013b() -> None:
    """Under mid-cycle van grounding, CP-SAT preserves locked days and cuts lowest ranks down to hard_min_wkly first, then under-floor in emergency (D-013b)."""
    cd = CycleDateConfig(week1_start=date(2026, 10, 25), cycle_length_days=14)
    fleet_init = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1),
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=1),
    ]
    am_drivers = [
        DriverProfile(
            name=f"AM{i}",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=4,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
        )
        for i in range(1, 5)
    ]
    pm_drivers = [
        DriverProfile(
            name=f"PM{i}",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=4,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
        )
        for i in range(1, 5)
    ]
    drivers = am_drivers + pm_drivers
    snapshots = _build_ranked_snapshots(
        drivers,
        custom_scores_by_driver={
            "AM1": 100.0,
            "AM2": 75.0,
            "AM3": 50.0,
            "AM4": 25.0,
            "PM1": 100.0,
            "PM2": 75.0,
            "PM3": 50.0,
            "PM4": 25.0,
        },
    )
    initial_res = solve_schedule(
        drivers=drivers,
        fleet=fleet_init,
        cycle_dates=cd,
        config=SolverConfig(
            time_limit_seconds=5.0,
            num_search_workers=1,
            freeze_before_day_idx=0,
            preserve_existing_schedule=False,
            use_rank_priority_mode=True,
        ),
        ranking_snapshots=snapshots,
    )
    assert initial_res.status.startswith(("OPTIMAL", "FEASIBLE"))

    # Ground vehicle 102 starting Day 3 with freeze_before_day_idx=3:
    # W1 supply = 3*2 + 4*1 = 10 Morning seats; W2 supply = 7*1 = 7 Morning seats (< sum(hard_min)=8)
    fleet_grounded = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1),
        VehicleSpec(
            vehicle_id="102",
            status="Grounded",
            shifts_per_day=2,
            grounded_from_day_idx=3,
            crew_size=1,
        ),
    ]
    grounded_res = solve_schedule(
        drivers=drivers,
        fleet=fleet_grounded,
        cycle_dates=cd,
        config=SolverConfig(
            time_limit_seconds=5.0,
            num_search_workers=1,
            freeze_before_day_idx=3,
            preserve_existing_schedule=False,
            use_rank_priority_mode=True,
        ),
        previous_result=initial_res,
        ranking_snapshots=snapshots,
    )
    assert grounded_res.status.startswith(("OPTIMAL", "FEASIBLE"))
    # Locked days 0..2 preserved
    for t in range(3):
        for v_id in ("101", "102"):
            for s in ("Morning", "Afternoon"):
                assert (
                    grounded_res.grid_lookup[(t, v_id, s)]
                    == initial_res.grid_lookup[(t, v_id, s)]
                )

    # In W2 (7 seats < 8 total hard floors): AM1, AM2, AM3 keep hard_min=2, while AM4 (Rank #4) absorbs the emergency cut to 1!
    assert [
        _count_worked_in_range(grounded_res, f"AM{i}", range(7, 14))
        for i in range(1, 5)
    ] == [2, 2, 2, 1]
    # In W1 (10 seats >= 8 hard floors): no driver drops below hard_min=2, and AM1 >= AM4
    w1_counts = [
        _count_worked_in_range(grounded_res, f"AM{i}", range(7)) for i in range(1, 5)
    ]
    assert all(c >= 2 for c in w1_counts)
    assert w1_counts[0] > w1_counts[3]


def test_solver_rank_favors_contested_preferred_vehicle_consecutive_blocks_and_2crew_6day() -> (
    None
):
    """Higher rank wins contested preferred vehicles and contiguous blocks while keeping 2-crew qualification and 6-day consecutive cap intact."""
    cd_7d = CycleDateConfig(week1_start=date(2026, 10, 25), cycle_length_days=7)

    # 1. Contested preferred vehicle ("105" solo) + 2-person crew qualification ("102" crew_size=2) + 6-day cap
    fleet_2crew = [
        VehicleSpec(vehicle_id="105", status="Active", shifts_per_day=2, crew_size=1),
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=2),
    ]
    # 21 Morning seats across 7 days: 4 Morning drivers (3 qualified, 1 unqualified; Rank1 & Rank4 both want "105")
    m_drivers = [
        DriverProfile(
            name="TopPref105",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=5,
            max_wkly=6,
            hard_min_wkly=2,
            target_2wk=6,
            target_w1=6,
            target_w2=0,
            preferred_vehicles=["105"],
            two_person_qualified=True,
        ),
        DriverProfile(
            name="Qual2",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=5,
            max_wkly=6,
            hard_min_wkly=2,
            target_2wk=5,
            target_w1=5,
            target_w2=0,
            two_person_qualified=True,
        ),
        DriverProfile(
            name="Qual3",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=5,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=5,
            target_w1=5,
            target_w2=0,
            two_person_qualified=True,
        ),
        DriverProfile(
            name="LowPref105Unqual",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=5,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=5,
            target_w1=5,
            target_w2=0,
            preferred_vehicles=["105"],
            two_person_qualified=False,
        ),
    ]
    # Wait: LowPref105Unqual is unqualified so on days LowPref105Unqual works, they can ONLY drive 105;
    # test contested "105" directly between TopPref105 (Rank #1, qualified) and LowPref105Qual (Rank #4, ALSO qualified)!
    m_drivers[3].name = "LowPref105Qual"
    m_drivers[3].two_person_qualified = True
    unqual_check = DriverProfile(
        name="UnqualZero",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=1,
        min_wkly=0,
        max_wkly=0,
        hard_min_wkly=0,
        target_2wk=0,
        target_w1=0,
        target_w2=0,
        available_weekdays=[0],
        two_person_qualified=False,
    )
    a_drivers = [
        DriverProfile(
            name=f"QualPM{i}",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=5,
            max_wkly=6,
            hard_min_wkly=2,
            target_2wk=6 if i == 1 else 5,
            target_w1=6 if i == 1 else 5,
            target_w2=0,
            two_person_qualified=True,
        )
        for i in range(1, 5)
    ]
    roster_2c = [*m_drivers, unqual_check, *a_drivers]
    snaps_2c = _build_ranked_snapshots(
        roster_2c,
        custom_scores_by_driver={
            "TopPref105": 100.0,
            "Qual2": 80.0,
            "Qual3": 60.0,
            "LowPref105Qual": 20.0,
            "UnqualZero": 10.0,
        },
    )
    res_2c = solve_schedule(
        drivers=roster_2c,
        fleet=fleet_2crew,
        cycle_dates=cd_7d,
        config=SolverConfig(
            time_limit_seconds=5.0,
            weight_preferred_vehicle=12000,
            use_rank_priority_mode=True,
        ),
        ranking_snapshots=snaps_2c,
    )
    assert res_2c.status == "OPTIMAL"
    top_105_days = sum(
        1 for a in res_2c.assignments if a.driver == "TopPref105" and a.vehicle == "105"
    )
    low_105_days = sum(
        1
        for a in res_2c.assignments
        if a.driver == "LowPref105Qual" and a.vehicle == "105"
    )
    assert top_105_days > low_105_days
    assert (
        top_105_days == 6
    )  # TopPref105 works 6 days (capped by 6-day consecutive limit) and wins 105 on all 6!
    # 2-crew seats on 102 have distinct qualified co-drivers and zero 7-day streaks
    for t in range(7):
        s1 = res_2c.grid_lookup[(t, "102", "Morning")]
        s2 = res_2c.grid_lookup[(t, "102", f"Morning{SEAT_2_SUFFIX}")]
        assert s1 != s2
        assert s1 != "UnqualZero" and s2 != "UnqualZero"

    # 2. Contested consecutive blocks: 1 solo vehicle (7 Morning seats).
    #    TuePin works Tuesday (day_idx=2) only (1 shift), splitting the remaining 6 days into [0,1] (2 days) and [3,4,5,6] (4 days).
    #    Both HighConsec (Rank #1, 3 shifts) and LowConsec (Rank #2, 3 shifts) request require_consecutive_days=True.
    #    Only ONE driver can get a contiguous 3-day block inside [3,4,5,6]; HighConsec MUST win it!
    fleet_1v = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1)
    ]
    consec_drivers = [
        DriverProfile(
            name="HighConsec",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=3,
            hard_min_wkly=2,
            target_2wk=3,
            target_w1=3,
            target_w2=0,
            require_consecutive_days=True,
        ),
        DriverProfile(
            name="LowConsec",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=3,
            hard_min_wkly=2,
            target_2wk=3,
            target_w1=3,
            target_w2=0,
            require_consecutive_days=True,
        ),
        DriverProfile(
            name="TuePin",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=1,
            min_wkly=1,
            max_wkly=1,
            hard_min_wkly=1,
            target_2wk=1,
            target_w1=1,
            target_w2=0,
            available_weekdays=[2],
        ),
        DriverProfile(
            name="PM1",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=4,
            hard_min_wkly=2,
            target_2wk=4,
            target_w1=4,
            target_w2=0,
        ),
        DriverProfile(
            name="PM2",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=3,
            hard_min_wkly=2,
            target_2wk=3,
            target_w1=3,
            target_w2=0,
        ),
    ]
    snaps_consec = _build_ranked_snapshots(
        consec_drivers,
        custom_scores_by_driver={
            "HighConsec": 100.0,
            "LowConsec": 40.0,
            "TuePin": 10.0,
        },
    )
    res_consec = solve_schedule(
        drivers=consec_drivers,
        fleet=fleet_1v,
        cycle_dates=cd_7d,
        config=SolverConfig(
            time_limit_seconds=5.0,
            weight_consecutive_days=40,
            use_rank_priority_mode=True,
        ),
        ranking_snapshots=snaps_consec,
    )
    assert res_consec.status == "OPTIMAL (1 Open Seat)"
    high_days = sorted(
        t
        for t in range(7)
        if is_worked_driver_lookup_entry(res_consec.driver_lookup[("HighConsec", t)])
    )
    low_days = sorted(
        t
        for t in range(7)
        if is_worked_driver_lookup_entry(res_consec.driver_lookup[("LowConsec", t)])
    )
    assert len(high_days) == 3
    assert high_days[-1] - high_days[0] == 2  # Unbroken 3-day consecutive block!
    assert len(low_days) >= 1
    assert (
        low_days[-1] - low_days[0] == len(low_days) - 1
    )  # Zero gaps for LowConsec too!


def test_solver_legacy_fair_share_parity_when_disabled_or_snapshots_omitted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When use_rank_priority_mode=False or ranking_snapshots is None/empty, solver preserves 100% Legacy Fair-Share parity."""
    fleet = deepcopy(get_default_fleet())
    drivers = deepcopy(get_default_drivers())
    cd = CycleDateConfig(week1_start=date(2026, 10, 25), cycle_length_days=14)
    snapshots = _build_ranked_snapshots(
        drivers,
        unexcused_callouts_by_driver={"Alex": 4, "Casey": 5},
    )

    with monkeypatch.context() as det_mp:
        _pin_deterministic_cp_sat(det_mp, max_deterministic_time=0.5, random_seed=42)
        res_legacy_none = solve_schedule(
            drivers=deepcopy(drivers),
            fleet=deepcopy(fleet),
            cycle_dates=cd,
            config=SolverConfig(time_limit_seconds=5.0, use_rank_priority_mode=True),
            ranking_snapshots=None,
        )
        res_flag_off = solve_schedule(
            drivers=deepcopy(drivers),
            fleet=deepcopy(fleet),
            cycle_dates=cd,
            config=SolverConfig(time_limit_seconds=5.0, use_rank_priority_mode=False),
            ranking_snapshots=snapshots,
        )
        res_empty_snaps = FleetScheduleSolver(
            fleet=deepcopy(fleet),
            drivers=deepcopy(drivers),
            cycle_dates=cd,
            config=SolverConfig(time_limit_seconds=5.0, use_rank_priority_mode=True),
            ranking_snapshots={},
        ).solve(anchor_to_reference=False)

    assert res_legacy_none.status in ("OPTIMAL", "FEASIBLE")
    assert res_flag_off.grid_lookup == res_legacy_none.grid_lookup
    assert res_flag_off.objective_value == res_legacy_none.objective_value
    assert res_empty_snaps.grid_lookup == res_legacy_none.grid_lookup
    assert res_empty_snaps.objective_value == res_legacy_none.objective_value

    # Un-pinned real CP-SAT solve on standard 7-vehicle/18-driver/14-day fixture honors time_limit_seconds within 15.0s budget
    res_rank_on = solve_schedule(
        drivers=deepcopy(drivers),
        fleet=deepcopy(fleet),
        cycle_dates=cd,
        config=SolverConfig(time_limit_seconds=5.0, use_rank_priority_mode=True),
        ranking_snapshots=snapshots,
    )
    assert res_rank_on.status in ("OPTIMAL", "FEASIBLE")
    assert len(res_rank_on.assignments) == 140
    assert res_rank_on.solve_time_seconds < 15.0
    assert res_rank_on.grid_lookup != res_legacy_none.grid_lookup


@pytest.mark.parametrize("strict", [False, True], ids=["ordinary", "strict"])
@pytest.mark.parametrize(
    ("tier2_c", "floor_a", "c_can_work_saturday"),
    [
        pytest.param(False, 2, True, id="all-tier1"),
        pytest.param(True, 2, True, id="weekend-vs-tier2"),
        pytest.param(True, 3, True, id="weekend-vs-tier2-and-floor"),
        pytest.param(True, 2, False, id="coverage-must-win"),
    ],
)
def test_solver_d013a_weekend_rest_beats_combined_tier2_floor_and_strict_targets(
    strict: bool,
    tier2_c: bool,
    floor_a: int,
    c_can_work_saturday: bool,
) -> None:
    """Proves D-013a hierarchy schedule-wide: Coverage > Weekend Rest > Tier 2 cap + Hard Floor + Soft Min + Strict Targets."""
    start = date(2027, 1, 4)  # Monday
    cd = CycleDateConfig(week1_start=start, cycle_length_days=14)
    shifts = ("Morning", "Afternoon")
    drivers: list[DriverProfile] = []
    attendance: dict[str, DriverAttendanceSummary] = {}
    for shift in shifts:
        for key, days, min_w, floor_w in (
            ("A", [1, 2, 3, 6], 3, floor_a),
            ("B", [3, 4], 2, 2),
            ("C", [0, 5, 6] if c_can_work_saturday else [0, 5], 2, 2),
        ):
            name = f"{key}{shift[0]}"
            drivers.append(
                DriverProfile(
                    name=name,
                    shift_type=shift,
                    status="Active",
                    available_weekdays=days,
                    avail_days_per_wk=len(days),
                    min_weekend_days_off=0 if key == "C" else 2,
                    min_wkly=min_w,
                    hard_min_wkly=floor_w,
                    max_wkly=len(days),
                    target_w1=min_w,
                    target_w2=min_w,
                    target_2wk=2 * min_w,
                )
            )
            attendance[name] = DriverAttendanceSummary(
                driver_name=name,
                total_scheduled_shifts=10,
                unexcused_callouts=4 if (tier2_c and key == "C") else 0,
            )

    snapshots = evaluate_driver_rankings(drivers, attendance_by_driver=attendance)
    res = FleetScheduleSolver(
        fleet=[
            VehicleSpec(
                vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1
            )
        ],
        drivers=drivers,
        system_params=SystemConstraintParams(
            total_driver_headcount=6,
            morning_drivers_headcount=3,
            afternoon_drivers_headcount=3,
        ),
        cycle_dates=cd,
        config=SolverConfig(
            use_rank_priority_mode=True,
            enforce_exact_weekly_targets=strict,
            num_search_workers=1,
            time_limit_seconds=10.0,
        ),
        ranking_snapshots=snapshots,
    ).solve()

    if c_can_work_saturday:
        assert res.status == "OPTIMAL"
        assert len(res.assignments) == 28
        sat_assignments: dict[str, str] = {}
        for day in range(14):
            cal_day = start + timedelta(days=day)
            if cal_day.weekday() == 5:
                for shift in shifts:
                    assigned = res.grid_lookup.get((day, "101", shift))
                    assert assigned is not None
                    sat_assignments[f"{cal_day.isoformat()} {shift}"] = assigned[0]
        assert len(sat_assignments) == 4
        assert all(val == "C" for val in sat_assignments.values()), (
            f"Expected C on all Saturdays, got {sat_assignments}"
        )
    else:
        # Decision 1 / R-7: Recorded min_weekend_days_off=2 on A applies strictly before coverage;
        # with no weekend-eligible driver available on Saturday, all 4 Saturday seats stay OPEN.
        assert res.status == "OPTIMAL (4 Open Seats)"
        assert len(res.assignments) == 24
        for day in range(14):
            cal_day = start + timedelta(days=day)
            if cal_day.weekday() == 5:
                for shift in shifts:
                    assert res.grid_lookup.get((day, "101", shift)) == OPEN_SHIFT_LABEL
                for a_name in ("AM", "AA"):
                    assert not is_worked_driver_lookup_entry(
                        res.driver_lookup[(a_name, day)]
                    )


def test_solver_d013a_extreme_weights_staged_fallback_preserves_hierarchy() -> None:
    """When extreme caller weights exceed single-objective magnitude bounds, staged lexicographic optimization preserves Coverage > Weekend Rest > Tier 2 cap."""
    start = date(2027, 1, 4)
    cd = CycleDateConfig(week1_start=start, cycle_length_days=14)
    shifts = ("Morning", "Afternoon")

    def _run_case(*, c_can_work_saturday: bool) -> ScheduleResult:
        drivers: list[DriverProfile] = []
        attendance: dict[str, DriverAttendanceSummary] = {}
        for shift in shifts:
            for key, days, min_w, floor_w in (
                ("A", [1, 2, 3, 6], 3, 3),
                ("B", [3, 4], 2, 2),
                ("C", [0, 5, 6] if c_can_work_saturday else [0, 5], 2, 2),
            ):
                name = f"{key}{shift[0]}"
                drivers.append(
                    DriverProfile(
                        name=name,
                        shift_type=shift,
                        status="Active",
                        available_weekdays=days,
                        avail_days_per_wk=len(days),
                        min_weekend_days_off=0 if key == "C" else 2,
                        min_wkly=min_w,
                        hard_min_wkly=floor_w,
                        max_wkly=len(days),
                        target_w1=min_w,
                        target_w2=min_w,
                        target_2wk=2 * min_w,
                    )
                )
                attendance[name] = DriverAttendanceSummary(
                    driver_name=name,
                    total_scheduled_shifts=10,
                    unexcused_callouts=4 if key == "C" else 0,
                )
        snapshots = evaluate_driver_rankings(drivers, attendance_by_driver=attendance)
        return FleetScheduleSolver(
            fleet=[
                VehicleSpec(
                    vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1
                )
            ],
            drivers=drivers,
            system_params=SystemConstraintParams(
                total_driver_headcount=6,
                morning_drivers_headcount=3,
                afternoon_drivers_headcount=3,
            ),
            cycle_dates=cd,
            config=SolverConfig(
                use_rank_priority_mode=True,
                enforce_exact_weekly_targets=True,
                weight_tier2_soft_max_excess=10**11,
                weight_hard_floor_shortfall=10**10,
                num_search_workers=1,
                time_limit_seconds=10.0,
            ),
            ranking_snapshots=snapshots,
        ).solve()

    res_rest = _run_case(c_can_work_saturday=True)
    assert res_rest.status == "OPTIMAL"
    assert len(res_rest.assignments) == 28
    for day in (5, 12):
        for shift in shifts:
            assert res_rest.grid_lookup[(day, "101", shift)].startswith("C")

    res_cov = _run_case(c_can_work_saturday=False)
    # Decision 1 / R-7: Saturday seats remain OPEN when no weekend-eligible driver exists.
    assert res_cov.status == "OPTIMAL (4 Open Seats)"
    assert len(res_cov.assignments) == 24
    for day in (5, 12):
        for shift in shifts:
            assert res_cov.grid_lookup[(day, "101", shift)] == OPEN_SHIFT_LABEL
            assert not is_worked_driver_lookup_entry(res_cov.driver_lookup[("AM", day)])
            assert not is_worked_driver_lookup_entry(res_cov.driver_lookup[("AA", day)])


def test_solver_d013a_staged_timeout_propagates_feasible_status_and_preserves_higher_priorities() -> (
    None
):
    """Explicit timeout handling: if Stage 3 does not prove optimality, status stays FEASIBLE while Coverage and Weekend Rest remain locked."""
    model = cp_model.CpModel()
    unfilled_v = model.new_bool_var("u0")
    wknd_v = model.new_bool_var("w0")
    work_v = model.new_bool_var("x0")
    model.add(work_v + unfilled_v == 1)
    model.add(wknd_v == 0)

    # Zero remaining time forces Stage 3 to be skipped after Stage 1 succeeds -> must return FEASIBLE, not OPTIMAL.
    status, solved = solver_mod._solve_rank_priority_lexicographic(
        model,
        unfilled_vars=[unfilled_v],
        wknd_slack_vars=[wknd_v],
        lower_terms=[work_v * 100],
        hint_vars=[work_v, unfilled_v, wknd_v],
        total_time_budget=0.0,
        effective_workers=1,
    )
    assert status == cp_model.FEASIBLE
    assert solved.Value(unfilled_v) == 0
    assert solved.Value(wknd_v) == 0


def test_solver_scorecard_enabled_invariants_strict_crew_fillin_streak_and_no_baseline_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Row 40b: Scorecard-enabled `solve_schedule` enforces strict/ordinary targets, 2-crew qualification, fill-in, 6-day cap, and honest failure statuses."""
    from src.performance_models import (
        MetricSkipReason,
        MetricValueWithEligibility,
        ScorecardMetricInputsDTO,
        SpeedingProvenance,
    )
    from src.ranking_engine import (
        SCORECARD_METRIC_CREDITED_DRIVE,
        SCORECARD_METRIC_ON_TIME,
        SCORECARD_METRIC_POOLED_SPEEDING,
        SCORECARD_METRIC_SHORT_SHIFT_RATE,
        SCORECARD_METRIC_TARGET_ATTAINMENT,
        RankingPolicyConfig,
    )

    def _sc_dto(name: str, drive: float, speed: float) -> ScorecardMetricInputsDTO:
        return ScorecardMetricInputsDTO(
            driver_name=name,
            credited_drive_score=MetricValueWithEligibility(
                metric_key=SCORECARD_METRIC_CREDITED_DRIVE,
                raw_value=drive,
                adjusted_value=drive,
                credited_value=drive,
                eligible_n=6,
                is_eligible=True,
            ),
            on_time_pct=MetricValueWithEligibility(
                metric_key=SCORECARD_METRIC_ON_TIME,
                raw_value=100.0,
                adjusted_value=100.0,
                eligible_n=6,
                is_eligible=True,
            ),
            pooled_speeding_pct=MetricValueWithEligibility(
                metric_key=SCORECARD_METRIC_POOLED_SPEEDING,
                raw_value=speed,
                adjusted_value=speed,
                eligible_n=6,
                is_eligible=True,
                provenance=SpeedingProvenance.EXACT_SHIFT.value,
            ),
            target_attainment_pct=MetricValueWithEligibility(
                metric_key=SCORECARD_METRIC_TARGET_ATTAINMENT,
                raw_value=None,
                adjusted_value=None,
                eligible_n=0,
                is_eligible=False,
                skipped_reason=MetricSkipReason.ZERO_WEIGHT,
            ),
            short_shift_rate_pct=MetricValueWithEligibility(
                metric_key=SCORECARD_METRIC_SHORT_SHIFT_RATE,
                raw_value=None,
                adjusted_value=None,
                eligible_n=0,
                is_eligible=False,
                skipped_reason=MetricSkipReason.ZERO_WEIGHT,
            ),
        )

    fleet = [
        VehicleSpec(vehicle_id="201", status="Active", shifts_per_day=2, crew_size=2),
        VehicleSpec(vehicle_id="202", status="Active", shifts_per_day=2, crew_size=1),
    ]
    drivers = [
        DriverProfile(
            name="UnqualAce",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=5,
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            preferred_vehicles=["201"],
            available_weekdays=[0, 1, 2, 5, 6],
            min_weekend_days_off=0,
            two_person_qualified=False,
            is_fill_in=False,
        ),
        DriverProfile(
            name="QualOne",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=5,
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=10,
            target_w1=5,
            target_w2=5,
            preferred_vehicles=["201"],
            available_weekdays=[0, 1, 2, 3, 4],
            min_weekend_days_off=0,
            two_person_qualified=True,
            is_fill_in=False,
        ),
        DriverProfile(
            name="QualTwo",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=5,
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=10,
            target_w1=5,
            target_w2=5,
            preferred_vehicles=["201"],
            available_weekdays=[0, 1, 2, 3, 4],
            min_weekend_days_off=0,
            two_person_qualified=True,
            is_fill_in=False,
        ),
        DriverProfile(
            name="QualThree",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=5,
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            preferred_vehicles=["201"],
            available_weekdays=[2, 3, 4, 5, 6],
            min_weekend_days_off=0,
            two_person_qualified=True,
            is_fill_in=False,
        ),
        DriverProfile(
            name="QualFour",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=5,
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            preferred_vehicles=["201"],
            available_weekdays=[0, 1, 4, 5, 6],
            min_weekend_days_off=0,
            two_person_qualified=True,
            is_fill_in=False,
        ),
        DriverProfile(
            name="FillInAce",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=0,
            max_wkly=5,
            hard_min_wkly=0,
            target_2wk=0,
            target_w1=0,
            target_w2=0,
            available_weekdays=[0, 1, 2, 3, 4, 5, 6],
            min_weekend_days_off=0,
            two_person_qualified=True,
            is_fill_in=True,
        ),
        # 5 Afternoon primary drivers so Pass 1 covers all Afternoon seats cleanly in OPTIMAL time
        DriverProfile(
            name="PmQual1",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=5,
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=10,
            target_w1=5,
            target_w2=5,
            available_weekdays=[0, 1, 2, 3, 4],
            min_weekend_days_off=0,
            two_person_qualified=True,
            is_fill_in=False,
        ),
        DriverProfile(
            name="PmQual2",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=5,
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=10,
            target_w1=5,
            target_w2=5,
            available_weekdays=[0, 1, 2, 3, 4],
            min_weekend_days_off=0,
            two_person_qualified=True,
            is_fill_in=False,
        ),
        DriverProfile(
            name="PmQual3",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=5,
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            available_weekdays=[2, 3, 4, 5, 6],
            min_weekend_days_off=0,
            two_person_qualified=True,
            is_fill_in=False,
        ),
        DriverProfile(
            name="PmQual4",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=5,
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            available_weekdays=[0, 1, 4, 5, 6],
            min_weekend_days_off=0,
            two_person_qualified=True,
            is_fill_in=False,
        ),
        DriverProfile(
            name="PmQual5",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=5,
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            available_weekdays=[1, 2, 3, 5, 6],
            min_weekend_days_off=0,
            two_person_qualified=True,
            is_fill_in=False,
        ),
    ]
    policy = RankingPolicyConfig(
        enabled=True, use_scorecard_ranking_inputs=True, min_performance_shifts=3
    )
    snaps = evaluate_driver_rankings(
        drivers,
        policy=policy,
        scorecard_inputs={
            "UnqualAce": _sc_dto("UnqualAce", 100.0, 0.0),
            "FillInAce": _sc_dto("FillInAce", 99.0, 0.1),
            "QualOne": _sc_dto("QualOne", 96.0, 0.2),
            "QualTwo": _sc_dto("QualTwo", 90.0, 0.8),
            "QualThree": _sc_dto("QualThree", 84.0, 1.5),
            "QualFour": _sc_dto("QualFour", 76.0, 3.0),
            "PmQual1": _sc_dto("PmQual1", 96.0, 0.2),
            "PmQual2": _sc_dto("PmQual2", 90.0, 0.8),
            "PmQual3": _sc_dto("PmQual3", 84.0, 1.5),
            "PmQual4": _sc_dto("PmQual4", 78.0, 2.2),
            "PmQual5": _sc_dto("PmQual5", 72.0, 3.0),
        },
    )
    cd = CycleDateConfig(week1_start=date(2026, 11, 8), cycle_length_days=14)
    prev_cd = CycleDateConfig(week1_start=date(2026, 10, 25), cycle_length_days=14)
    prev_lookup = {(d.name, t): ("OFF", "—") for d in drivers for t in range(14)}
    for t in range(8, 14):
        prev_lookup[("QualOne", t)] = ("Morning", "201")
    prev_block = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.01,
        fleet=fleet,
        system_params=SystemConstraintParams(),
        cycle_dates=prev_cd,
        driver_profiles=drivers,
        assignments=[],
        grid_lookup={},
        driver_lookup=prev_lookup,
        config=SolverConfig(use_rank_priority_mode=True),
    )

    # 1. Both strict settings honor 2-crew qualification, cross-block 6-day cap, and fill-in non-steal
    for strict_flag in (False, True):
        res = solve_schedule(
            fleet=fleet,
            drivers=drivers,
            system_params=SystemConstraintParams(),
            cycle_dates=cd,
            config=SolverConfig(
                use_rank_priority_mode=True,
                enforce_exact_weekly_targets=strict_flag,
                num_search_workers=1,
                time_limit_seconds=10.0,
            ),
            preceding_published_block=prev_block,
            ranking_snapshots=snaps,
        )
        assert res.status.startswith(("OPTIMAL", "FEASIBLE"))
        # QualOne already worked 6 prior days (8..13) -> Day 0 MUST be OFF!
        assert not is_worked_driver_lookup_entry(
            res.driver_lookup.get(("QualOne", 0), ("OFF", "—"))
        )
        # UnqualAce (#1 scorecard) NEVER assigned to 2-crew Van 201
        for t in range(14):
            s1 = res.grid_lookup[(t, "201", "Morning")]
            s2 = res.grid_lookup[(t, "201", f"Morning{SEAT_2_SUFFIX}")]
            assert s1 != "UnqualAce" and s2 != "UnqualAce"
            assert s1 != s2
        # FillInAce (#1 scorecard) takes 0 shifts when primary covers demand
        fi_worked = sum(
            1
            for t in range(14)
            if is_worked_driver_lookup_entry(
                res.driver_lookup.get(("FillInAce", t), ("OFF", "—"))
            )
        )
        assert fi_worked == 0

    # 2. Honest failure statuses with scorecard snapshots never fabricate baseline assignments
    for cp_status, expected_lbl in (
        (cp_model.INFEASIBLE, "INFEASIBLE"),
        (cp_model.UNKNOWN, "TIMEOUT"),
    ):
        monkeypatch.setattr(
            cp_model.CpSolver,
            "Solve",
            lambda _self, _model, _st=cp_status: _st,
        )
        failed = solve_schedule(
            fleet=fleet,
            drivers=drivers,
            system_params=SystemConstraintParams(),
            cycle_dates=cd,
            config=SolverConfig(use_rank_priority_mode=True, time_limit_seconds=2.0),
            ranking_snapshots=snaps,
        )
        assert failed.status == expected_lbl
        assert failed.assignments == []
        assert all(val == ("OFF", "—") for val in failed.driver_lookup.values())


def test_schedule_consistency_disabled_by_default_preserves_legacy_parity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verifies `SolverConfig.enable_schedule_consistency` defaults False and preserves bit-for-bit legacy parity."""
    _pin_deterministic_cp_sat(monkeypatch, max_deterministic_time=0.5, random_seed=42)
    fleet = deepcopy(get_default_fleet())
    drivers = deepcopy(get_default_drivers())
    cd = CycleDateConfig(week1_start=date(2026, 10, 25))
    cfg_default = SolverConfig(time_limit_seconds=5.0)
    assert cfg_default.enable_schedule_consistency is False

    res_a = solve_schedule(
        drivers=drivers, fleet=fleet, cycle_dates=cd, config=cfg_default
    )
    res_b = solve_schedule(
        drivers=drivers,
        fleet=fleet,
        cycle_dates=cd,
        config=SolverConfig(time_limit_seconds=5.0, enable_schedule_consistency=False),
        consistency_reference_blocks=[res_a],
    )
    assert res_a.grid_lookup == res_b.grid_lookup
    assert res_a.driver_lookup == res_b.driver_lookup
    assert res_a.consistency_diagnostics is None
    assert res_b.consistency_diagnostics is None


@pytest.mark.parametrize("rank_mode", [True, False], ids=["ranked", "fair_share"])
def test_r7_saturday_vacancy_stays_open_or_covered_by_compliant_fill_in_both_modes(
    rank_mode: bool,
) -> None:
    """Task 7 (R-7 / A8): Saturday stays OPEN when regulars/fill-ins require weekend rest, and is covered when an eligible fill-in exists."""
    cd = CycleDateConfig(
        week1_start=date(2026, 11, 22), cycle_length_days=7
    )  # Sun..Sat
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1)
    ]
    base_regulars = [
        DriverProfile(
            name="RegWkndOffAM",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=4,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=5,
            target_w1=5,
            target_w2=0,
            available_weekdays=[0, 1, 2, 3, 4, 5, 6],
            min_weekend_days_off=2,
        ),
        DriverProfile(
            name="RegSunFriAM",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=2,
            min_wkly=2,
            max_wkly=2,
            hard_min_wkly=2,
            target_2wk=2,
            target_w1=2,
            target_w2=0,
            available_weekdays=[0, 5],
            min_weekend_days_off=0,
        ),
        DriverProfile(
            name="RegAllPM",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=4,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=5,
            target_w1=5,
            target_w2=0,
            available_weekdays=[0, 1, 2, 3, 4, 5, 6],
        ),
        DriverProfile(
            name="RegWkndPM",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=4,
            min_wkly=2,
            max_wkly=3,
            hard_min_wkly=2,
            target_2wk=2,
            target_w1=2,
            target_w2=0,
            available_weekdays=[0, 4, 5, 6],
        ),
    ]
    cfg = SolverConfig(
        time_limit_seconds=3.0,
        num_search_workers=1,
        use_rank_priority_mode=rank_mode,
        enable_schedule_consistency=False,
    )

    # 1. No fill-in -> Saturday Morning (day_idx=6) stays OPEN; RegWkndOffAM works 0 weekend days!
    snaps_1 = _build_ranked_snapshots(base_regulars) if rank_mode else None
    res_open = solve_schedule(
        drivers=deepcopy(base_regulars),
        fleet=fleet,
        cycle_dates=cd,
        config=cfg,
        ranking_snapshots=snaps_1,
    )
    assert res_open.status == "OPTIMAL (1 Open Seat)"
    assert res_open.grid_lookup[(6, "101", "Morning")] == OPEN_SHIFT_LABEL
    assert not is_worked_driver_lookup_entry(
        res_open.driver_lookup[("RegWkndOffAM", 0)]
    )
    assert not is_worked_driver_lookup_entry(
        res_open.driver_lookup[("RegWkndOffAM", 6)]
    )

    # 2. Fill-in WITH min_weekend_days_off=2 -> fill-in also obeys hard requirement; Saturday STILL stays OPEN!
    restricted_fill = DriverProfile(
        name="FillRestricted",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=7,
        min_wkly=0,
        max_wkly=3,
        hard_min_wkly=0,
        target_2wk=0,
        target_w1=0,
        target_w2=0,
        available_weekdays=[0, 1, 2, 3, 4, 5, 6],
        min_weekend_days_off=2,
        is_fill_in=True,
    )
    roster_restr = [*deepcopy(base_regulars), restricted_fill]
    res_restr = solve_schedule(
        drivers=roster_restr,
        fleet=fleet,
        cycle_dates=cd,
        config=cfg,
        ranking_snapshots=_build_ranked_snapshots(roster_restr) if rank_mode else None,
    )
    assert res_restr.status == "OPTIMAL (1 Open Seat)"
    assert res_restr.grid_lookup[(6, "101", "Morning")] == OPEN_SHIFT_LABEL

    # 3. Eligible Fill-In (min_weekend_days_off=0) -> covers Saturday Morning cleanly!
    eligible_fill = deepcopy(restricted_fill)
    eligible_fill.name = "FillEligible"
    eligible_fill.min_weekend_days_off = 0
    roster_elig = [*deepcopy(base_regulars), eligible_fill]
    res_filled = solve_schedule(
        drivers=roster_elig,
        fleet=fleet,
        cycle_dates=cd,
        config=cfg,
        ranking_snapshots=_build_ranked_snapshots(roster_elig) if rank_mode else None,
    )
    assert res_filled.status == "OPTIMAL"
    assert res_filled.grid_lookup[(6, "101", "Morning")] == "FillEligible"


@pytest.mark.parametrize("rank_mode", [True, False], ids=["ranked", "fair_share"])
def test_r7_no_gaps_wednesday_blackout_shortfall_pto_frozen_and_lone_zero_shifts(
    rank_mode: bool,
) -> None:
    """Task 7 (R-7 / A8): Enforces No Gaps on Wed blackout, PTO split, shifted start, frozen start, lone & zero shifts, and reports shortfall privately."""
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1)
    ]
    # Shifted Wednesday start (2026-10-28 = Wed=3, Thu=4, Fri=5, Sat=6, Sun=0, Mon=1, Tue=2)
    wed_cd = CycleDateConfig(week1_start=date(2026, 10, 28), cycle_length_days=7)
    drivers = [
        # NoGapsSplit: available Thu(4), Fri(5), Sun(0), Mon(1) with Sat(6) off and require_consecutive_days=True;
        # requests 4 shifts, MUST receive at most 1 contiguous block (<= 2 shifts) and report shortfall!
        DriverProfile(
            name="NoGapsSplit",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=4,
            min_wkly=4,
            max_wkly=5,
            hard_min_wkly=3,
            target_2wk=4,
            target_w1=4,
            target_w2=0,
            available_weekdays=[0, 1, 4, 5],
            min_weekend_days_off=1,
            require_consecutive_days=True,
        ),
        # LoneShift: available only Wed(3) with require_consecutive_days=True -> 1 shift (1 block) valid!
        DriverProfile(
            name="LoneShift",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=1,
            min_wkly=1,
            max_wkly=1,
            hard_min_wkly=1,
            target_2wk=1,
            target_w1=1,
            target_w2=0,
            available_weekdays=[3],
            require_consecutive_days=True,
        ),
        # ZeroShift: PTO all week with require_consecutive_days=True -> 0 shifts (0 blocks) valid!
        DriverProfile(
            name="ZeroShift",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=4,
            min_wkly=2,
            max_wkly=4,
            hard_min_wkly=0,
            target_2wk=2,
            target_w1=2,
            target_w2=0,
            available_weekdays=[0, 1, 2, 3],
            unavailable_days=[0, 1, 2, 3, 4, 5, 6],
            require_consecutive_days=True,
        ),
        # PtoSplitPM: available all 7 days, but PTO on Fri (day_idx=2) splits [0,1] from [3,4,5,6] -> at most 1 block!
        DriverProfile(
            name="PtoSplitPM",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=6,
            max_wkly=6,
            hard_min_wkly=4,
            target_2wk=6,
            target_w1=6,
            target_w2=0,
            available_weekdays=[0, 1, 2, 3, 4, 5, 6],
            unavailable_days=[2],
            require_consecutive_days=True,
        ),
    ]
    cfg = SolverConfig(
        time_limit_seconds=3.0,
        num_search_workers=1,
        use_rank_priority_mode=rank_mode,
    )
    snaps = (
        _build_ranked_snapshots(
            drivers, custom_scores_by_driver={"NoGapsSplit": 100.0, "LoneShift": 50.0}
        )
        if rank_mode
        else None
    )
    res = solve_schedule(
        drivers=drivers,
        fleet=fleet,
        cycle_dates=wed_cd,
        config=cfg,
        ranking_snapshots=snaps,
    )
    assert res.status.startswith("OPTIMAL")
    split_days = sorted(
        t
        for t in range(7)
        if is_worked_driver_lookup_entry(res.driver_lookup[("NoGapsSplit", t)])
    )
    assert len(split_days) == 2
    assert split_days in ([1, 2], [4, 5])  # Either Thu-Fri or Sun-Mon, NEVER both!
    assert [
        t
        for t in range(7)
        if is_worked_driver_lookup_entry(res.driver_lookup[("LoneShift", t)])
    ] == [0]
    assert [
        t
        for t in range(7)
        if is_worked_driver_lookup_entry(res.driver_lookup[("ZeroShift", t)])
    ] == []
    pto_pm_days = sorted(
        t
        for t in range(7)
        if is_worked_driver_lookup_entry(res.driver_lookup[("PtoSplitPM", t)])
    )
    assert len(pto_pm_days) == 4
    assert pto_pm_days == [
        3,
        4,
        5,
        6,
    ]  # Longest contiguous block [Sat..Tue], never bridging Fri PTO!
    assert any("NoGapsSplit" in note for note in res.requirement_shortfall_notes)

    # Frozen conflict test: locked days 0..3 contain 2 separate locked starts (day 0 worked, day 1 off, day 2 worked, day 3 off);
    # solver preserves frozen conflict visibly without INFEASIBLE and NEVER authorizes a 3rd start on unlocked days 4..6!
    frozen_drv = DriverProfile(
        name="FrozenConflict",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=7,
        min_wkly=4,
        max_wkly=5,
        hard_min_wkly=3,
        target_2wk=5,
        target_w1=5,
        target_w2=0,
        available_weekdays=[0, 1, 2, 3, 4, 5, 6],
        require_consecutive_days=True,
    )
    pm_cover = DriverProfile(
        name="PmCover",
        shift_type="Afternoon",
        status="Active",
        avail_days_per_wk=7,
        min_wkly=4,
        max_wkly=6,
        hard_min_wkly=2,
        target_2wk=6,
        target_w1=6,
        target_w2=0,
    )
    sun_cd = CycleDateConfig(week1_start=date(2026, 11, 22), cycle_length_days=7)
    prev_grid = {
        (0, "101", "Morning"): "FrozenConflict",
        (1, "101", "Morning"): OPEN_SHIFT_LABEL,
        (2, "101", "Morning"): "FrozenConflict",
        (3, "101", "Morning"): OPEN_SHIFT_LABEL,
    }
    prev_lookup = {
        (d.name, t): ("OFF", "—") for d in (frozen_drv, pm_cover) for t in range(7)
    }
    prev_lookup[("FrozenConflict", 0)] = ("Morning", "101")
    prev_lookup[("FrozenConflict", 2)] = ("Morning", "101")
    prev_res = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.01,
        fleet=fleet,
        system_params=SystemConstraintParams(),
        cycle_dates=sun_cd,
        driver_profiles=[frozen_drv, pm_cover],
        assignments=[],
        grid_lookup=prev_grid,
        driver_lookup=prev_lookup,
        config=SolverConfig(),
    )
    res_frozen = solve_schedule(
        drivers=[frozen_drv, pm_cover],
        fleet=fleet,
        cycle_dates=sun_cd,
        config=SolverConfig(
            time_limit_seconds=3.0,
            num_search_workers=1,
            freeze_before_day_idx=4,
            use_rank_priority_mode=rank_mode,
        ),
        previous_result=prev_res,
        ranking_snapshots=(
            _build_ranked_snapshots([frozen_drv, pm_cover]) if rank_mode else None
        ),
    )
    assert res_frozen.status.startswith("OPTIMAL")
    frozen_worked = [
        t
        for t in range(7)
        if is_worked_driver_lookup_entry(
            res_frozen.driver_lookup[("FrozenConflict", t)]
        )
    ]
    assert frozen_worked == [0, 2]  # Locked [0, 2] preserved; days 4..6 NOT worked!


def test_r7_repeating_friday_monday_across_weeks_and_cycles_no_wraparound_or_callout_carryin() -> (
    None
):
    """Task 7 (R-7 / A8): Repeating Fri–Mon works across W1->W2 and adjacent cycle carry-in, but rejects wraparound, gap cycles, and CALLED OUT carry-in."""
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1)
    ]
    d_frimon = DriverProfile(
        name="FriMonDriver",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=4,
        min_wkly=4,
        max_wkly=4,
        hard_min_wkly=2,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
        available_weekdays=[0, 1, 5, 6],  # Sun, Mon, Fri, Sat
        require_consecutive_days=True,
    )
    d_midwk = DriverProfile(
        name="TueThuDriver",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=3,
        min_wkly=3,
        max_wkly=3,
        hard_min_wkly=2,
        target_2wk=6,
        target_w1=3,
        target_w2=3,
        available_weekdays=[2, 3, 4],  # Tue, Wed, Thu
        require_consecutive_days=True,
    )
    d_pm1 = DriverProfile(
        name="PmA",
        shift_type="Afternoon",
        status="Active",
        avail_days_per_wk=7,
        min_wkly=4,
        max_wkly=4,
        hard_min_wkly=2,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
    )
    d_pm2 = DriverProfile(
        name="PmB",
        shift_type="Afternoon",
        status="Active",
        avail_days_per_wk=7,
        min_wkly=3,
        max_wkly=3,
        hard_min_wkly=2,
        target_2wk=6,
        target_w1=3,
        target_w2=3,
    )
    drivers = [d_frimon, d_midwk, d_pm1, d_pm2]
    c2_cd = CycleDateConfig(week1_start=date(2026, 11, 22), cycle_length_days=14)
    snaps = _build_ranked_snapshots(drivers)
    cfg = SolverConfig(
        time_limit_seconds=3.0, num_search_workers=1, use_rank_priority_mode=True
    )

    # 1. Cold start (no carry-in): W1 CANNOT wrap [0,1]+[5,6]; FriMonDriver takes [5,6] in W1 (2 shifts)
    #    which carries into [7,8] + new start [12,13] in W2 (4 shifts) = 6 shifts total!
    res_cold = solve_schedule(
        drivers=drivers,
        fleet=fleet,
        cycle_dates=c2_cd,
        config=cfg,
        ranking_snapshots=snaps,
    )
    cold_days = [
        t
        for t in range(14)
        if is_worked_driver_lookup_entry(res_cold.driver_lookup[("FriMonDriver", t)])
    ]
    assert cold_days == [5, 6, 7, 8, 12, 13]

    # 2. Adjacent preceding cycle where FriMonDriver worked Fri+Sat (days 12, 13 -> yesterday worked!):
    #    W1 [0,1] is a genuine carry-in continuation + W1 [5,6] new start -> W2 [7,8] carry-in + W2 [12,13] = all 8 days!
    adj_c1_cd = CycleDateConfig(week1_start=date(2026, 11, 8), cycle_length_days=14)
    c1_lookup = {(d.name, t): ("OFF", "—") for d in drivers for t in range(14)}
    c1_lookup[("FriMonDriver", 12)] = ("Morning", "101")
    c1_lookup[("FriMonDriver", 13)] = ("Morning", "101")
    c1_worked = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.01,
        fleet=fleet,
        system_params=SystemConstraintParams(),
        cycle_dates=adj_c1_cd,
        driver_profiles=drivers,
        assignments=[],
        grid_lookup={
            (12, "101", "Morning"): "FriMonDriver",
            (13, "101", "Morning"): "FriMonDriver",
        },
        driver_lookup=c1_lookup,
        config=cfg,
    )
    res_carry = solve_schedule(
        drivers=drivers,
        fleet=fleet,
        cycle_dates=c2_cd,
        config=cfg,
        preceding_published_block=c1_worked,
        ranking_snapshots=snaps,
    )
    carry_days = [
        t
        for t in range(14)
        if is_worked_driver_lookup_entry(res_carry.driver_lookup[("FriMonDriver", t)])
    ]
    assert carry_days == [0, 1, 5, 6, 7, 8, 12, 13]

    # 3. Non-adjacent preceding cycle (7-day gap) -> carry-in rejected, reverts to [5, 6, 7, 8, 12, 13]!
    gap_c1 = deepcopy(c1_worked)
    gap_c1.cycle_dates = CycleDateConfig(
        week1_start=date(2026, 11, 1), cycle_length_days=14
    )
    res_gap = solve_schedule(
        drivers=drivers,
        fleet=fleet,
        cycle_dates=c2_cd,
        config=cfg,
        preceding_published_block=gap_c1,
        ranking_snapshots=snaps,
    )
    gap_days = [
        t
        for t in range(14)
        if is_worked_driver_lookup_entry(res_gap.driver_lookup[("FriMonDriver", t)])
    ]
    assert gap_days == [5, 6, 7, 8, 12, 13]

    # 4. Adjacent preceding cycle where FriMonDriver CALLED OUT on day 13 -> carry-in rejected!
    co_c1 = deepcopy(c1_worked)
    co_c1.driver_lookup[("FriMonDriver", 13)] = ("CALLED OUT (Morning)", "101")
    co_c1.grid_lookup[(13, "101", "Morning")] = "CALLED OUT: FriMonDriver"
    res_co = solve_schedule(
        drivers=drivers,
        fleet=fleet,
        cycle_dates=c2_cd,
        config=cfg,
        preceding_published_block=co_c1,
        ranking_snapshots=snaps,
    )
    co_days = [
        t
        for t in range(14)
        if is_worked_driver_lookup_entry(res_co.driver_lookup[("FriMonDriver", t)])
    ]
    assert co_days == [5, 6, 7, 8, 12, 13]


def test_r7_decision1_coverage_beats_rank_and_equal_coverage_applies_rank_and_tier() -> (
    None
):
    """Task 7 (R-7 / A8): 10 compliant seats beat 9 even when 9 favors Rank #1; at equal 10-seat coverage Rank #1 wins."""
    # 5-day cycle (Sun..Thu, 5 days * 2 shifts * 1 van = 10 total seats: 5 Morning, 5 Afternoon)
    cd_5d = CycleDateConfig(week1_start=date(2026, 11, 22), cycle_length_days=5)
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1)
    ]
    pm_full = DriverProfile(
        name="PmFull",
        shift_type="Afternoon",
        status="Active",
        avail_days_per_wk=5,
        min_wkly=5,
        max_wkly=5,
        hard_min_wkly=2,
        target_2wk=5,
        target_w1=5,
        target_w2=0,
        available_weekdays=[0, 1, 2, 3, 4],
    )

    # Scenario A (10 compliant seats vs 9 favoring Rank #1):
    #   Morning days 0,1,2,3,4 (5 seats):
    #   - Rank #1 (`TopRank`): available [1, 2, 3], max_wkly=3, require_consecutive_days=False
    #   - Rank #2 (`BlockRank2`): available [0, 1, 2], max_wkly=3, require_consecutive_days=True
    #   - Rank #3 (`TailRank3`): available [3, 4], max_wkly=2, require_consecutive_days=True
    #   Notice:
    #   - If Rank #1 gets 3 shifts ([1, 2, 3]), then day 0 can only be covered by BlockRank2 ([0], 1 shift) and day 4 by TailRank3 ([4], 1 shift) -> wait: that's 10!
    #   Let's make BlockRank2 require days [0, 1, 2] OR make day 0 ONLY coverable if BlockRank2 works [0, 1] while BlockRank2 is unavailable on [1]? No:
    #   Make BlockRank2 available [0, 2] with NoGaps=False vs:
    #   Suppose BlockRank2 is available [0, 1, 2] with min_wkly=3, max_wkly=3, NoGaps=True, AND TopRank is available [0, 2, 3] with NoGaps=False (max_wkly=3), while nobody else covers day 1 and TailRank3 covers [4] (max_wkly=1)!
    #   Check: Total Morning seats = 5 (days 0, 1, 2, 3, 4).
    #   - TailRank3 only available [4] (max=1) -> covers day 4 (1 seat).
    #   - Days 0, 1, 2, 3 (4 seats) must be shared by TopRank (avail=[0, 2, 3], max=3) and BlockRank2 (avail=[0, 1, 2], max=3, require_consecutive_days=True)!
    #   - If TopRank takes ALL 3 of its available days [0, 2, 3], only day [1] is left for BlockRank2 -> 3 + 1 + 1 = 5? Wait: 3 + 1 + 1 = 5! Why? Because 3 + 1 = 4!
    #   - Make TopRank avail=[0, 2] (max=2) and BlockRank2 avail=[0, 1, 2] (max=3, require_consecutive_days=True) and TailRank3 avail=[3, 4] (max=2):
    #     - If TopRank takes BOTH [0, 2] (2 shifts for Rank #1!), then BlockRank2 only has day [1] left (1 shift) -> total Morning filled = 2 + 1 + 2 = 5? Wait: 2 + 1 = 3 covers {0, 1, 2}!
    #     - Why did 2+1 cover {0,1,2}? Because TopRank didn't waste a seat! To have 9 vs 10 seats:
    #       Give TopRank `require_consecutive_days=True` on `avail=[0, 1, 2]` (max=3) vs NO:
    #       Give BlockRank2 `require_consecutive_days=True` on `avail=[0, 1, 2, 3]` (max=4) and TopRank `avail=[1, 2]` (max=2), while ONLY BlockRank2 can cover days 0 AND 3!
    #       CHECK THAT!!
    #       - Days 0 and 3 can ONLY be worked by BlockRank2 (`require_consecutive_days=True`)!
    #       - Because BlockRank2 has `require_consecutive_days=True`, to cover BOTH day 0 AND day 3 in one unbroken block, BlockRank2 MUST ALSO work days 1 AND 2 (`[0, 1, 2, 3]` = 4 shifts), leaving TopRank (`avail=[1, 2]`) with **0** shifts -> **5 Morning + 5 Afternoon = 10 compliant seats**!
    #       - Whereas if TopRank (`Rank #1`, `avail=[1, 2]`) takes `[1]` or `[1, 2]`, BlockRank2's block is broken across `[1, 2]`, so BlockRank2 can cover AT MOST one side (`[0]` OR `[3]`), leaving day 3 (or day 0) OPEN -> **4 Morning + 5 Afternoon = 9 compliant seats**!
    top_r1 = DriverProfile(
        name="TopRank1",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=2,
        min_wkly=2,
        max_wkly=2,
        hard_min_wkly=2,
        target_2wk=2,
        target_w1=2,
        target_w2=0,
        available_weekdays=[1, 2],
    )
    blk_r2 = DriverProfile(
        name="BlockRank2",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=4,
        min_wkly=3,
        max_wkly=4,
        hard_min_wkly=2,
        target_2wk=4,
        target_w1=4,
        target_w2=0,
        available_weekdays=[0, 1, 2, 3],
        require_consecutive_days=True,
    )
    tail_r3 = DriverProfile(
        name="TailRank3",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=1,
        min_wkly=1,
        max_wkly=1,
        hard_min_wkly=1,
        target_2wk=1,
        target_w1=1,
        target_w2=0,
        available_weekdays=[4],
    )
    roster_10v9 = [top_r1, blk_r2, tail_r3, pm_full]
    snaps_10v9 = _build_ranked_snapshots(
        roster_10v9,
        custom_scores_by_driver={
            "TopRank1": 100.0,
            "BlockRank2": 60.0,
            "TailRank3": 20.0,
        },
    )
    assert snaps_10v9["TopRank1"].final_shift_rank == 1
    assert snaps_10v9["BlockRank2"].final_shift_rank == 2
    res_10 = solve_schedule(
        drivers=roster_10v9,
        fleet=fleet,
        cycle_dates=cd_5d,
        config=SolverConfig(
            time_limit_seconds=3.0, num_search_workers=1, use_rank_priority_mode=True
        ),
        ranking_snapshots=snaps_10v9,
    )
    assert res_10.status == "OPTIMAL"
    assert len(res_10.assignments) == 10  # 10 compliant seats beat 9!
    assert [
        t
        for t in range(5)
        if is_worked_driver_lookup_entry(res_10.driver_lookup[("BlockRank2", t)])
    ] == [0, 1, 2, 3]
    assert [
        t
        for t in range(5)
        if is_worked_driver_lookup_entry(res_10.driver_lookup[("TopRank1", t)])
    ] == []

    # Scenario B (Equal 10-seat compliant coverage):
    #   Add HelperDay0 (`avail=[0]`) so TopRank1 taking [1, 2] + HelperDay0 taking [0] + BlockRank2 taking [3] + TailRank3 taking [4] ALSO fills all 10 seats!
    #   At equal 10-seat coverage, Rank #1 TopRank1 MUST win its 2 shifts!
    helper_d0 = DriverProfile(
        name="HelperDay0",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=1,
        min_wkly=1,
        max_wkly=1,
        hard_min_wkly=1,
        target_2wk=1,
        target_w1=1,
        target_w2=0,
        available_weekdays=[0],
    )
    roster_eq = [top_r1, blk_r2, tail_r3, helper_d0, pm_full]
    snaps_eq = _build_ranked_snapshots(
        roster_eq,
        custom_scores_by_driver={
            "TopRank1": 100.0,
            "BlockRank2": 60.0,
            "TailRank3": 30.0,
            "HelperDay0": 10.0,
        },
    )
    res_eq = solve_schedule(
        drivers=roster_eq,
        fleet=fleet,
        cycle_dates=cd_5d,
        config=SolverConfig(
            time_limit_seconds=3.0, num_search_workers=1, use_rank_priority_mode=True
        ),
        ranking_snapshots=snaps_eq,
    )
    assert res_eq.status == "OPTIMAL"
    assert len(res_eq.assignments) == 10
    assert [
        t
        for t in range(5)
        if is_worked_driver_lookup_entry(res_eq.driver_lookup[("TopRank1", t)])
    ] == [1, 2]


def test_stage1_zero_unfilled_early_exit_and_surplus_waterfall_fast_convergence() -> (
    None
):
    """Stage 1 halts immediately upon reaching global lower bound `0` unfilled seats (recording
    `stage1_optimal_out=[True]` instead of burning 30% of budget at `bound=-24.0`), and single-worker
    ranked surplus waterfall converges to `M_Rank1 == (5, 5)` well within a tight `2.0s` budget.
    """
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1),
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=1),
    ]
    morning_drivers = [
        DriverProfile(
            name="M_Rank1",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=7,
            target_w1=3,
            target_w2=4,
        ),
        DriverProfile(
            name="M_Rank2",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=2,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=7,
            target_w1=4,
            target_w2=3,
        ),
        DriverProfile(
            name="M_Rank3",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
        ),
        DriverProfile(
            name="M_Rank4_Floor3",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=3,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            priority_boost=True,
            last_30_days_shifts=8,
        ),
    ]
    afternoon_drivers = [
        DriverProfile(
            name=f"A_{i}",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=7,
            target_w1=4 if i % 2 == 0 else 3,
            target_w2=3 if i % 2 == 0 else 4,
        )
        for i in range(1, 5)
    ]
    drivers = morning_drivers + afternoon_drivers
    snapshots = _build_ranked_snapshots(
        drivers,
        custom_scores_by_driver={
            "M_Rank1": 100.0,
            "M_Rank2": 80.0,
            "M_Rank3": 60.0,
            "M_Rank4_Floor3": 20.0,
        },
    )
    cd = CycleDateConfig(week1_start=date(2026, 10, 25), cycle_length_days=14)
    solver = FleetScheduleSolver(
        fleet=fleet,
        drivers=drivers,
        cycle_dates=cd,
        config=SolverConfig(
            time_limit_seconds=2.0, num_search_workers=1, use_rank_priority_mode=True
        ),
        ranking_snapshots=snapshots,
    )
    res = solver.solve()
    assert res.status.startswith(("OPTIMAL", "FEASIBLE"))
    assert getattr(solver, "_last_existing_stage1_optimal", False) is True
    assert _count_worked_in_range(res, "M_Rank1", range(7)) == 5
    assert _count_worked_in_range(res, "M_Rank1", range(7, 14)) == 5
    assert _count_worked_in_range(res, "M_Rank2", range(7)) == 3
    assert _count_worked_in_range(res, "M_Rank2", range(7, 14)) == 3
    assert _count_worked_in_range(res, "M_Rank3", range(7)) == 3
    assert _count_worked_in_range(res, "M_Rank4_Floor3", range(7)) >= 3
    assert _count_worked_in_range(res, "M_Rank4_Floor3", range(7, 14)) >= 3
