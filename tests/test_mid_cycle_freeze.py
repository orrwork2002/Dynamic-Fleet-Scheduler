"""Unit tests for mid-cycle freeze extraction, grounding resolution, and crew-aware target scaling."""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from src.mid_cycle_freeze import (
    calendar_weekday_idx,
    compute_crew_aware_scaled_targets,
    extract_locked_cycle_state,
    resolve_fleet_grounding_for_mid_cycle,
)
from src.models import (
    CycleDateConfig,
    DriverProfile,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
    is_worked_driver_lookup_entry,
)
from src.solver import solve_schedule


def _make_driver(
    name: str,
    *,
    shift_type: str = "Morning",
    avail_weekdays: list[int] | None = None,
    min_wkly: int = 3,
    max_wkly: int = 5,
    target_2wk: int = 8,
    target_w1: int = 4,
    target_w2: int = 4,
    last_30_days_shifts: int = 16,
    priority_boost: bool = False,
) -> DriverProfile:
    wkdays = (
        list(avail_weekdays) if avail_weekdays is not None else [0, 1, 2, 3, 4, 5, 6]
    )
    return DriverProfile(
        name=name,
        shift_type=shift_type,
        status="Active",
        avail_days_per_wk=len(wkdays),
        min_wkly=min_wkly,
        max_wkly=max_wkly,
        target_2wk=target_2wk,
        target_w1=target_w1,
        target_w2=target_w2,
        available_weekdays=wkdays,
        last_30_days_shifts=last_30_days_shifts,
        priority_boost=priority_boost,
    )


def _make_schedule_result(
    fleet: list[VehicleSpec],
    drivers: list[DriverProfile],
    grid_lookup: dict[tuple[int, str, str], str],
    driver_lookup: dict[tuple[str, int], tuple[str, str]],
    *,
    cycle_dates: CycleDateConfig | None = None,
) -> ScheduleResult:
    cd = cycle_dates or CycleDateConfig(
        week1_start=date(2026, 10, 25), cycle_length_days=14
    )
    return ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.1,
        fleet=fleet,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        driver_profiles=drivers,
        assignments=[],
        grid_lookup=grid_lookup,
        driver_lookup=driver_lookup,
        config=SolverConfig(),
    )


def test_removed_locked_vehicle_preserves_work_counts_and_solves_feasibly() -> None:
    """Removing a vehicle worked on locked days must preserve counts/streaks and never trigger INFEASIBLE."""
    old_fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1),
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=1),
    ]
    reduced_fleet = [
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=1),
    ]
    drivers = [
        _make_driver(
            "Alex", shift_type="Morning", target_2wk=8, target_w1=4, target_w2=4
        ),
        _make_driver(
            "Taylor", shift_type="Morning", target_2wk=6, target_w1=3, target_w2=3
        ),
        _make_driver(
            "Jordan", shift_type="Afternoon", target_2wk=7, target_w1=4, target_w2=3
        ),
        _make_driver(
            "Morgan", shift_type="Afternoon", target_2wk=7, target_w1=3, target_w2=4
        ),
    ]

    grid_lookup: dict[tuple[int, str, str], str] = {}
    driver_lookup: dict[tuple[str, int], tuple[str, str]] = {
        (d.name, t): ("OFF", "—") for d in drivers for t in range(14)
    }
    # Alex worked locked days 0..5 on vehicle 101 (6 consecutive days), Taylor worked 102 on days 0..2
    for t in range(6):
        grid_lookup[(t, "101", "Morning")] = "Alex"
        driver_lookup[("Alex", t)] = ("Morning", "101")
    for t in range(3):
        grid_lookup[(t, "102", "Morning")] = "Taylor"
        driver_lookup[("Taylor", t)] = ("Morning", "102")
        grid_lookup[(t, "102", "Afternoon")] = "Jordan"
        driver_lookup[("Jordan", t)] = ("Afternoon", "102")

    lock_source = _make_schedule_result(old_fleet, drivers, grid_lookup, driver_lookup)

    locked_state = extract_locked_cycle_state(
        lock_source=lock_source,
        fleet=reduced_fleet,
        drivers=drivers,
        num_days=14,
        freeze_before_day_idx=6,
    )
    assert locked_state.locked_w1_counts["Alex"] == 6
    assert locked_state.pre_cutoff_consecutive_streak["Alex"] == 6
    assert all(v_id != "101" for (_, v_id, _) in locked_state.locked_slot_occupants)
    assert ("Alex", 0) in locked_state.locked_removed_vehicle_shifts

    res = solve_schedule(
        drivers=drivers,
        fleet=reduced_fleet,
        config=SolverConfig(time_limit_seconds=3.0, freeze_before_day_idx=6),
        previous_result=lock_source,
    )
    assert res.status.startswith(("OPTIMAL", "FEASIBLE"))
    # Alex already worked 6 locked days (0..5) on removed vehicle 101, so day 6 MUST be OFF
    assert not is_worked_driver_lookup_entry(res.driver_lookup[("Alex", 6)])


def test_called_out_shifts_excluded_in_both_parenthesized_and_colon_forms() -> None:
    """Neither `CALLED OUT (Morning)` nor `CALLED OUT: <Driver>` may be counted as worked."""
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1)
    ]
    drivers = [
        _make_driver("Alex", shift_type="Morning"),
        _make_driver("Taylor", shift_type="Afternoon"),
    ]
    prev_dates = CycleDateConfig(week1_start=date(2026, 10, 11), cycle_length_days=14)

    prev_lookup: dict[tuple[str, int], tuple[str, str]] = {
        (d.name, t): ("OFF", "—") for d in drivers for t in range(14)
    }
    # Preceding block: Alex worked day 12 then called out (parenthesized) on day 13;
    # Taylor worked day 12 then called out (colon form) on day 13.
    prev_lookup[("Alex", 12)] = ("Morning", "101")
    prev_lookup[("Alex", 13)] = ("CALLED OUT (Morning)", "101")
    prev_lookup[("Taylor", 12)] = ("Afternoon", "101")
    prev_lookup[("Taylor", 13)] = ("CALLED OUT: Taylor", "101")
    preceding_block = _make_schedule_result(
        fleet, drivers, {}, prev_lookup, cycle_dates=prev_dates
    )

    # Current lock source: day 0 worked, day 1 parenthesized call-out, day 2 colon call-out
    cur_grid: dict[tuple[int, str, str], str] = {
        (0, "101", "Morning"): "Alex",
        (1, "101", "Morning"): "CALLED OUT: Alex",
        (2, "101", "Afternoon"): "CALLED OUT: Taylor",
    }
    cur_lookup: dict[tuple[str, int], tuple[str, str]] = {
        (d.name, t): ("OFF", "—") for d in drivers for t in range(14)
    }
    cur_lookup[("Alex", 0)] = ("Morning", "101")
    cur_lookup[("Alex", 1)] = ("CALLED OUT (Morning)", "101")
    cur_lookup[("Alex", 2)] = ("CALLED OUT: Alex", "101")
    cur_lookup[("Taylor", 1)] = ("CALLED OUT (Afternoon)", "101")
    cur_lookup[("Taylor", 2)] = ("CALLED OUT: Taylor", "101")

    lock_source = _make_schedule_result(fleet, drivers, cur_grid, cur_lookup)
    locked_state = extract_locked_cycle_state(
        lock_source=lock_source,
        fleet=fleet,
        drivers=drivers,
        num_days=14,
        freeze_before_day_idx=3,
        preceding_block=preceding_block,
    )

    assert locked_state.prior_cycle_trailing_streak["Alex"] == 0
    assert locked_state.prior_cycle_trailing_streak["Taylor"] == 0
    assert locked_state.locked_driver_work[("Alex", 0)] == 1
    assert locked_state.locked_driver_work[("Alex", 1)] == 0
    assert locked_state.locked_driver_work[("Alex", 2)] == 0
    assert locked_state.locked_driver_work[("Taylor", 1)] == 0
    assert locked_state.locked_driver_work[("Taylor", 2)] == 0
    assert locked_state.locked_w1_counts["Alex"] == 1
    assert locked_state.locked_w1_counts["Taylor"] == 0
    assert (1, "101", "Morning") not in locked_state.locked_slot_occupants
    assert (2, "101", "Afternoon") not in locked_state.locked_slot_occupants


@pytest.mark.parametrize(
    "full_cycle_label",
    ["Full Cycle (Day 0)", "Full Cycle", "Day 0 (Sun 25th)", "0", 0],
)
def test_full_cycle_grounding_override_does_not_inherit_stale_mid_week_grounding(
    full_cycle_label: str | int,
) -> None:
    """Explicit Day 0 / Full Cycle grounding clears any prior mid-week `grounded_from_day_idx`."""
    old_fleet = [
        VehicleSpec(
            vehicle_id="105",
            status="Grounded",
            shifts_per_day=2,
            grounded_from_day_idx=5,
            crew_size=1,
        ),
        VehicleSpec(
            vehicle_id="106",
            status="Grounded",
            shifts_per_day=2,
            grounded_from_day_idx=6,
            crew_size=1,
        ),
    ]
    edited_df = pd.DataFrame(
        [
            {
                "Vehicle ID": "105",
                "Status": "Grounded",
                "Grounded From Day": full_cycle_label,
                "Crew Size (1 or 2)": 1,
                "Shifts/Day": 2,
            },
            {
                "Vehicle ID": "106",
                "Status": "Grounded",
                "Grounded From Day": "Auto (Freeze Cutoff)",
                "Crew Size (1 or 2)": 1,
                "Shifts/Day": 2,
            },
        ]
    )

    resolved = resolve_fleet_grounding_for_mid_cycle(
        edited_fleet_df=edited_df,
        old_fleet=old_fleet,
        freeze_cutoff=4,
        lock_source=None,
    )
    by_id = {v.vehicle_id: v for v in resolved}

    assert by_id["105"].status == "Grounded"
    assert by_id["105"].grounded_from_day_idx is None
    assert all(not by_id["105"].is_active_on_day(t) for t in range(14))

    # Auto mode with freeze_cutoff > 0 still preserves prior mid-week grounding
    assert by_id["106"].grounded_from_day_idx == 6


def test_resolve_fleet_grounding_safely_defaults_nan_shifts_per_day() -> None:
    """`NaN`/`None` `Shifts/Day` cells from Streamlit data_editor fall back cleanly without ValueError."""
    old_fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=3, crew_size=2),
    ]
    edited_df = pd.DataFrame(
        [
            {
                "Vehicle ID": "101",
                "Status": "Active",
                "Grounded From Day": "Auto (Freeze Cutoff)",
                "Crew Size (1 or 2)": 2,
                "Shifts/Day": float("nan"),
            },
            {
                "Vehicle ID": "999",
                "Status": "Active",
                "Grounded From Day": "Auto (Freeze Cutoff)",
                "Crew Size (1 or 2)": 1,
                "Shifts/Day": None,
            },
        ]
    )

    resolved = resolve_fleet_grounding_for_mid_cycle(
        edited_fleet_df=edited_df,
        old_fleet=old_fleet,
        freeze_cutoff=0,
        lock_source=None,
    )
    by_id = {v.vehicle_id: v for v in resolved}
    assert by_id["101"].shifts_per_day == 3
    assert by_id["101"].crew_size == 2
    assert by_id["999"].shifts_per_day == 2


def test_crew_aware_target_scaling_and_non_sunday_calendar_weekdays() -> None:
    """Verifies crew_size=2 supply scaling and non-Sunday weekday calculation in target scaling."""
    # 2026-10-28 is Wednesday (Sun=0..Sat=6 -> Wed=3, Thu=4, Fri=5, Sat=6, Sun=0, Mon=1, Tue=2)
    wed_dates = CycleDateConfig(week1_start=date(2026, 10, 28), cycle_length_days=14)
    assert calendar_weekday_idx(wed_dates.week1_start, 0) == 3  # Wed
    assert calendar_weekday_idx(wed_dates.week1_start, 1) == 4  # Thu
    assert calendar_weekday_idx(wed_dates.week1_start, 3) == 6  # Sat
    assert calendar_weekday_idx(wed_dates.week1_start, 4) == 0  # Sun

    fleet_solo = [
        VehicleSpec(
            vehicle_id="101",
            status="Grounded",
            shifts_per_day=2,
            grounded_from_day_idx=2,
            crew_size=1,
        )
    ]
    fleet_pair = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=2)
    ]
    drivers = [
        _make_driver(
            "WedThuOnly",
            shift_type="Morning",
            avail_weekdays=[3, 4],
            target_2wk=4,
            target_w1=2,
            target_w2=2,
            last_30_days_shifts=10,
        ),
        _make_driver(
            "AllWeek1",
            shift_type="Morning",
            avail_weekdays=[0, 1, 2, 3, 4, 5, 6],
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            last_30_days_shifts=20,
        ),
        _make_driver(
            "AllWeek2",
            shift_type="Morning",
            avail_weekdays=[0, 1, 2, 3, 4, 5, 6],
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            last_30_days_shifts=14,
            priority_boost=True,
        ),
    ]

    # Freeze cutoff=2 means Wed (day 0) & Thu (day 1) are already past in Week 1;
    # WedThuOnly worked 0 locked days and has 0 remaining Wed/Thu days in Week 1 (days 2..6 are Fri..Tue).
    empty_lock = _make_schedule_result(
        fleet_pair,
        drivers,
        {},
        {(d.name, t): ("OFF", "—") for d in drivers for t in range(14)},
        cycle_dates=wed_dates,
    )
    locked_state = extract_locked_cycle_state(
        lock_source=empty_lock,
        fleet=fleet_pair,
        drivers=drivers,
        num_days=14,
        freeze_before_day_idx=2,
    )

    scaled_pair = compute_crew_aware_scaled_targets(
        fleet=fleet_pair,
        drivers=drivers,
        veh_crew_sizes={"101": 2},
        locked_state=locked_state,
        num_days=14,
        cycle_dates=wed_dates,
    )
    # Crew size 2 gives 10 mutable seats in W1 (days 2..6) & 14 in W2 -> AllWeek drivers keep full targets,
    # while WedThuOnly is capped to W1=0 (no Wed/Thu left in W1) and W2=2 (Wed day 7 & Thu day 8).
    assert scaled_pair["WedThuOnly"] == (2, 0, 2)
    assert scaled_pair["AllWeek1"] == (8, 4, 4)
    assert scaled_pair["AllWeek2"] == (8, 4, 4)

    # When 101 is grounded from day 2 (0 mutable open seats left), targets must scale down to 0
    scaled_grounded = compute_crew_aware_scaled_targets(
        fleet=fleet_solo,
        drivers=drivers,
        veh_crew_sizes={"101": 1},
        locked_state=locked_state,
        num_days=14,
        cycle_dates=wed_dates,
    )
    assert sum(t[0] for t in scaled_grounded.values()) == 0


def test_fill_in_targets_scale_to_zero_and_excluded_from_priority_boost() -> None:
    """Fill-In drivers always scale to `(0, 0, 0)` without consuming regular supply and never receive historical `priority_boost`."""
    from src.history_store import apply_historical_priority_boosts
    from src.models import HistoricalCycleRecord

    fleet = [
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=1),
    ]
    cd = CycleDateConfig(week1_start=date(2026, 10, 25), cycle_length_days=14)
    reg_drv = DriverProfile(
        name="RegMorning",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=7,
        min_wkly=3,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
    )
    fill_drv = DriverProfile(
        name="FillMorning",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=7,
        min_wkly=0,
        max_wkly=5,
        target_2wk=8,  # Even if stale non-zero target exists, Fill-In scales to (0, 0, 0)
        target_w1=4,
        target_w2=4,
        is_fill_in=True,
    )
    drivers = [reg_drv, fill_drv]
    locked_state = extract_locked_cycle_state(
        lock_source=None,
        fleet=fleet,
        drivers=drivers,
        num_days=14,
        freeze_before_day_idx=0,
    )
    scaled = compute_crew_aware_scaled_targets(
        fleet=fleet,
        drivers=drivers,
        veh_crew_sizes={"102": 1},
        locked_state=locked_state,
        num_days=14,
        cycle_dates=cd,
    )
    assert scaled["FillMorning"] == (0, 0, 0)
    assert scaled["RegMorning"] == (8, 4, 4)

    # Historical priority boosts must boost under-scheduled RegMorning but never FillMorning
    past_rec = HistoricalCycleRecord(
        record_id="hist-fill-test",
        cycle_label="Cycle: Oct 11, 2026 – Oct 24, 2026",
        saved_at="2026-10-24T20:00:00+00:00",
        driver_shift_counts={"RegMorning": 5, "FillMorning": 2},
        driver_targets={"RegMorning": 8, "FillMorning": 0},
        grid_lookup_serialized={},
    )
    fill_drv.target_2wk = 0
    fill_drv.target_w1 = 0
    fill_drv.target_w2 = 0
    fill_drv.priority_boost = True
    updated = apply_historical_priority_boosts(
        [reg_drv, fill_drv],
        past_rec,
        fair_share_benchmark=8,
        boost_shift_bonus=1,
    )
    by_name = {d.name: d for d in updated}
    assert by_name["RegMorning"].priority_boost is True
    assert by_name["RegMorning"].target_2wk == 9
    assert by_name["FillMorning"].priority_boost is False
    assert by_name["FillMorning"].target_2wk == 0
