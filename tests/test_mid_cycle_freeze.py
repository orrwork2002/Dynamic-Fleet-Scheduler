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
from src.ranking_engine import DriverRankingSnapshot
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


def _make_ranking_snapshot(
    drv: DriverProfile,
    *,
    final_shift_rank: int,
    tier: int = 1,
    eff_min_wkly: int | None = None,
    eff_max_wkly: int | None = None,
    composite_score: float = 90.0,
) -> DriverRankingSnapshot:
    e_min = int(drv.min_wkly) if eff_min_wkly is None else eff_min_wkly
    e_max = int(drv.max_wkly) if eff_max_wkly is None else eff_max_wkly
    return DriverRankingSnapshot(
        driver_name=drv.name,
        shift_type=drv.shift_type,
        is_fill_in=bool(drv.is_fill_in),
        tier=tier,
        in_grace_period=False,
        effective_scheduled_shifts=10,
        unexcused_callouts=0 if tier == 1 else 2,
        excused_callouts=0,
        unexcused_tardies=0,
        excused_tardies=0,
        attendance_reliability_pct=100.0 if tier == 1 else 80.0,
        on_time_pct=100.0,
        available_days_per_wk=len(drv.available_weekdays),
        composite_score=composite_score,
        computed_shift_rank=final_shift_rank,
        final_shift_rank=final_shift_rank,
        is_manually_overridden=False,
        manual_rank=None,
        override_reason="",
        base_min_wkly=int(drv.min_wkly),
        base_max_wkly=int(drv.max_wkly),
        hard_min_wkly=int(drv.hard_min_wkly),
        eff_min_wkly=e_min,
        eff_max_wkly=e_max,
    )


def test_rank_phases_a_to_c_top_down_surplus_and_tier2_soft_cap_vs_spillover() -> None:
    """Phases A-C protect Hard Floors, raise to Eff Min by rank, cap Tier 2 at eff_max when covered, and spill over up to base_max under shortage (D-013a/b)."""
    # 2 active solo vehicles -> 14 Morning seats/week (28 over 2 weeks)
    fleet_normal = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1),
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=1),
    ]
    d1 = _make_driver(
        "Rank1", min_wkly=3, max_wkly=5, target_2wk=7, target_w1=3, target_w2=4
    )
    d2 = _make_driver(
        "Rank2", min_wkly=3, max_wkly=5, target_2wk=7, target_w1=3, target_w2=4
    )
    d3_t2 = _make_driver(
        "Rank3Tier2", min_wkly=3, max_wkly=5, target_2wk=8, target_w1=4, target_w2=4
    )
    d4 = _make_driver(
        "Rank4", min_wkly=3, max_wkly=5, target_2wk=8, target_w1=4, target_w2=4
    )
    for d in (d1, d2, d3_t2, d4):
        d.hard_min_wkly = 2
    drivers = [d1, d2, d3_t2, d4]

    snapshots = {
        "Rank1": _make_ranking_snapshot(
            d1, final_shift_rank=1, tier=1, eff_min_wkly=3, eff_max_wkly=5
        ),
        "Rank2": _make_ranking_snapshot(
            d2, final_shift_rank=2, tier=1, eff_min_wkly=3, eff_max_wkly=5
        ),
        "Rank3Tier2": _make_ranking_snapshot(
            d3_t2, final_shift_rank=3, tier=2, eff_min_wkly=2, eff_max_wkly=3
        ),
        "Rank4": _make_ranking_snapshot(
            d4, final_shift_rank=4, tier=1, eff_min_wkly=3, eff_max_wkly=5
        ),
    }
    cd = CycleDateConfig(week1_start=date(2026, 10, 25), cycle_length_days=14)
    locked_state = extract_locked_cycle_state(None, fleet_normal, drivers, 14, 0)

    # Tier 1+2 soft capacity/wk = 5 + 5 + 3 + 5 = 18 >= 14 seats/wk:
    # Phase A: [2, 2, 2, 2] (8) -> Phase B: [3, 3, 2, 3] (11) -> Phase C1 waterfall (+3):
    # Rank1 gets +2 -> 5, Rank2 gets +1 -> 4, Rank3Tier2 stays at 2 (<= eff_max 3), Rank4 stays at 3.
    scaled_normal = compute_crew_aware_scaled_targets(
        fleet=fleet_normal,
        drivers=drivers,
        veh_crew_sizes={"101": 1, "102": 1},
        locked_state=locked_state,
        num_days=14,
        cycle_dates=cd,
        ranking_snapshots=snapshots,
        use_rank_priority_mode=True,
    )
    assert scaled_normal["Rank1"] == (10, 5, 5)
    assert scaled_normal["Rank2"] == (8, 4, 4)
    assert scaled_normal["Rank3Tier2"] == (4, 2, 2)
    assert scaled_normal["Rank4"] == (6, 3, 3)

    # Fleet shortage (3 active vehicles -> 21 seats/wk > soft capacity 18, hard capacity = 20):
    # Phase C1 fills soft caps [5, 5, 3, 5] (18), then D-013a Phase C2 spills Rank3Tier2 up to base_max=5!
    fleet_shortage = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1),
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=1),
        VehicleSpec(vehicle_id="103", status="Active", shifts_per_day=2, crew_size=1),
    ]
    scaled_shortage = compute_crew_aware_scaled_targets(
        fleet=fleet_shortage,
        drivers=drivers,
        veh_crew_sizes={"101": 1, "102": 1, "103": 1},
        locked_state=locked_state,
        num_days=14,
        cycle_dates=cd,
        ranking_snapshots=snapshots,
        use_rank_priority_mode=True,
    )
    assert scaled_shortage["Rank1"] == (10, 5, 5)
    assert scaled_shortage["Rank2"] == (10, 5, 5)
    assert scaled_shortage["Rank3Tier2"] == (10, 5, 5)
    assert scaled_shortage["Rank4"] == (10, 5, 5)


def test_rank_phase_d_grounding_cuts_lowest_ranks_first_and_protects_hard_floors() -> (
    None
):
    """Phase D cuts lowest-ranked drivers down to hard_min_wkly first under van grounding, and under-floor bottom-up only in emergency (D-013b)."""
    drivers = [
        _make_driver(
            f"M{idx}", min_wkly=4, max_wkly=5, target_2wk=8, target_w1=4, target_w2=4
        )
        for idx in range(1, 5)
    ]
    for d in drivers:
        d.hard_min_wkly = 2
    snapshots = {
        d.name: _make_ranking_snapshot(
            d, final_shift_rank=idx, tier=1, eff_min_wkly=4, eff_max_wkly=5
        )
        for idx, d in enumerate(drivers, start=1)
    }
    cd = CycleDateConfig(week1_start=date(2026, 10, 25), cycle_length_days=14)

    # 1. Moderate grounding in W2: 2 vans active W1 (14 seats), 1 van grounded from day 9 -> W2 has 7 + 2 = 9 seats.
    # Sum(hard_min)=8, Sum(eff_min)=16. In W2 (9 seats): M1 gets 3 (2 floor + 1 toward eff_min), M2..M4 protected at hard_min=2!
    fleet_mod = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1),
        VehicleSpec(
            vehicle_id="102",
            status="Grounded",
            shifts_per_day=2,
            grounded_from_day_idx=9,
            crew_size=1,
        ),
    ]
    locked_mod = extract_locked_cycle_state(None, fleet_mod, drivers, 14, 0)
    scaled_mod = compute_crew_aware_scaled_targets(
        fleet=fleet_mod,
        drivers=drivers,
        veh_crew_sizes={"101": 1, "102": 1},
        locked_state=locked_mod,
        num_days=14,
        cycle_dates=cd,
        ranking_snapshots=snapshots,
        use_rank_priority_mode=True,
    )
    # W1 (14 seats, eff_min=4 each): [4, 4, 4, 2] -> M4 absorbed cut down to hard_min=2!
    # W2 (9 seats): [3, 2, 2, 2] -> M4, M3, M2 cut to hard_min=2, M1 gets 3; zero drivers < hard_min=2!
    assert [scaled_mod[f"M{i}"][1] for i in range(1, 5)] == [4, 4, 4, 2]
    assert [scaled_mod[f"M{i}"][2] for i in range(1, 5)] == [3, 2, 2, 2]

    # 2. Severe emergency grounding: 1 van grounded from day 5 -> W1=7+5=12 seats, W2=7 seats (< sum(hard_min)=8).
    # In W2 (7 seats), M4 (Rank #4) absorbs the 1 emergency under-floor cut (2 -> 1), while M1..M3 keep hard_min=2!
    fleet_emerg = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1),
        VehicleSpec(
            vehicle_id="102",
            status="Grounded",
            shifts_per_day=2,
            grounded_from_day_idx=5,
            crew_size=1,
        ),
    ]
    locked_emerg = extract_locked_cycle_state(None, fleet_emerg, drivers, 14, 0)
    scaled_emerg = compute_crew_aware_scaled_targets(
        fleet=fleet_emerg,
        drivers=drivers,
        veh_crew_sizes={"101": 1, "102": 1},
        locked_state=locked_emerg,
        num_days=14,
        cycle_dates=cd,
        ranking_snapshots=snapshots,
        use_rank_priority_mode=True,
    )
    assert [scaled_emerg[f"M{i}"][2] for i in range(1, 5)] == [2, 2, 2, 1]


def test_rank_weekend_rest_clamping_locked_over_cap_partial_snapshots_and_legacy_parity() -> (
    None
):
    """Clamps weekend-rest feasible capacity, preserves locked_w > eff_max_wkly, handles partial snapshots, and keeps 100% Legacy parity when disabled."""
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1),
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=1),
    ]
    # WkndClamped is available Fri(5), Sat(6), Sun(0) (3 days), hard_min=2, min=3, max=3,
    # BUT min_weekend_days_off=2 -> can work at most 0 weekend days, so feasible weekly cap is 1 (Friday only)!
    d_wknd = _make_driver(
        "WkndClamped",
        avail_weekdays=[0, 5, 6],
        min_wkly=3,
        max_wkly=3,
        target_2wk=6,
        target_w1=3,
        target_w2=3,
    )
    d_wknd.hard_min_wkly = 2
    d_wknd.min_weekend_days_off = 2

    # LockedOver is Tier 2 (eff_min=2, eff_max=2, base_max=5) who already worked 4 locked days (0..3) in W1!
    d_locked_t2 = _make_driver(
        "LockedOverT2",
        min_wkly=3,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
    )
    d_locked_t2.hard_min_wkly = 2

    # RankedTop is Rank #2 Tier 1
    d_top = _make_driver(
        "RankedTop",
        min_wkly=3,
        max_wkly=5,
        target_2wk=7,
        target_w1=3,
        target_w2=4,
        last_30_days_shifts=20,
    )
    d_top.hard_min_wkly = 2

    # UnrankedNew is omitted from ranking_snapshots (partial-snapshot fallback)
    d_unranked = _make_driver(
        "UnrankedNew",
        min_wkly=3,
        max_wkly=5,
        target_2wk=7,
        target_w1=4,
        target_w2=3,
        last_30_days_shifts=12,
        priority_boost=True,
    )
    d_unranked.hard_min_wkly = 2

    drivers = [d_wknd, d_locked_t2, d_top, d_unranked]
    cd = CycleDateConfig(week1_start=date(2026, 10, 25), cycle_length_days=14)

    grid_lookup: dict[tuple[int, str, str], str] = {}
    driver_lookup: dict[tuple[str, int], tuple[str, str]] = {
        (d.name, t): ("OFF", "—") for d in drivers for t in range(14)
    }
    for t in range(4):
        grid_lookup[(t, "101", "Morning")] = "LockedOverT2"
        driver_lookup[("LockedOverT2", t)] = ("Morning", "101")

    lock_source = _make_schedule_result(
        fleet, drivers, grid_lookup, driver_lookup, cycle_dates=cd
    )
    locked_state = extract_locked_cycle_state(
        lock_source, fleet, drivers, 14, freeze_before_day_idx=4
    )

    partial_snapshots = {
        "WkndClamped": _make_ranking_snapshot(
            d_wknd, final_shift_rank=1, tier=1, eff_min_wkly=3, eff_max_wkly=3
        ),
        "RankedTop": _make_ranking_snapshot(
            d_top, final_shift_rank=2, tier=1, eff_min_wkly=3, eff_max_wkly=5
        ),
        "LockedOverT2": _make_ranking_snapshot(
            d_locked_t2, final_shift_rank=3, tier=2, eff_min_wkly=2, eff_max_wkly=2
        ),
        # UnrankedNew intentionally omitted
    }

    scaled_rank = compute_crew_aware_scaled_targets(
        fleet=fleet,
        drivers=drivers,
        veh_crew_sizes={"101": 1, "102": 1},
        locked_state=locked_state,
        num_days=14,
        cycle_dates=cd,
        ranking_snapshots=partial_snapshots,
        use_rank_priority_mode=True,
    )
    # W1 supply = 4 locked + 3 days * 2 vans = 10 seats:
    # - WkndClamped clamped to 1 in W1 and 1 in W2 (only Friday is non-weekend available!)
    # - LockedOverT2 preserves locked_w1=4 despite eff_max=2, and caps at eff_max=2 in W2
    # - RankedTop (unlocked days 4,5,6 -> max 3 in W1, 5 in W2): gets 3 in W1, 5 in W2
    # - UnrankedNew (partial fallback after ranked drivers): gets remaining 2 in W1 (10 - 1 - 4 - 3 = 2), 5 in W2 (14 - 1 - 2 - 5 = 6 -> capped at max_wkly=5)
    assert scaled_rank["WkndClamped"] == (2, 1, 1)
    assert scaled_rank["LockedOverT2"] == (7, 4, 3)
    assert scaled_rank["RankedTop"] == (8, 3, 5)
    assert scaled_rank["UnrankedNew"][1] == 2
    assert scaled_rank["UnrankedNew"][2] == 5

    # Legacy Fair-Share parity: disabled flag OR empty/None snapshots must match legacy baseline 100%
    scaled_legacy_baseline = compute_crew_aware_scaled_targets(
        fleet=fleet,
        drivers=drivers,
        veh_crew_sizes={"101": 1, "102": 1},
        locked_state=locked_state,
        num_days=14,
        cycle_dates=cd,
    )
    scaled_flag_off = compute_crew_aware_scaled_targets(
        fleet=fleet,
        drivers=drivers,
        veh_crew_sizes={"101": 1, "102": 1},
        locked_state=locked_state,
        num_days=14,
        cycle_dates=cd,
        ranking_snapshots=partial_snapshots,
        use_rank_priority_mode=False,
    )
    scaled_empty_snaps = compute_crew_aware_scaled_targets(
        fleet=fleet,
        drivers=drivers,
        veh_crew_sizes={"101": 1, "102": 1},
        locked_state=locked_state,
        num_days=14,
        cycle_dates=cd,
        ranking_snapshots={},
        use_rank_priority_mode=True,
    )
    assert scaled_flag_off == scaled_legacy_baseline
    assert scaled_empty_snaps == scaled_legacy_baseline


@pytest.mark.parametrize("strict_targets", [False, True], ids=["ordinary", "strict"])
def test_mid_cycle_freeze_scorecard_enabled_preserves_frozen_edits_and_caps_boundary_streak(
    strict_targets: bool,
) -> None:
    """Row 40b: With scorecard-enabled snapshots, frozen edits stay locked, cross-freeze streak caps at 6, and W2 follows scorecard rank."""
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
        evaluate_driver_rankings,
    )

    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1),
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=1),
    ]
    drivers = [
        DriverProfile(
            name="Alex",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=6,
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            preferred_vehicles=["101"],
            available_weekdays=[0, 1, 2, 3, 4, 5],
        ),
        DriverProfile(
            name="Blair",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=5,
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            preferred_vehicles=["101"],
            available_weekdays=[0, 1, 2, 3, 4],
        ),
        DriverProfile(
            name="Cara",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=5,
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            preferred_vehicles=["102"],
            available_weekdays=[2, 3, 4, 5, 6],
        ),
        DriverProfile(
            name="Dana",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=5,
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            preferred_vehicles=["102"],
            available_weekdays=[0, 1, 4, 5, 6],
        ),
    ]
    cd = CycleDateConfig(week1_start=date(2026, 10, 25), cycle_length_days=14)

    def _sc_dto(
        name: str, drive_score: float, speed_pct: float
    ) -> ScorecardMetricInputsDTO:
        return ScorecardMetricInputsDTO(
            driver_name=name,
            credited_drive_score=MetricValueWithEligibility(
                metric_key=SCORECARD_METRIC_CREDITED_DRIVE,
                raw_value=drive_score,
                adjusted_value=drive_score,
                credited_value=drive_score,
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
                raw_value=speed_pct,
                adjusted_value=speed_pct,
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

    policy = RankingPolicyConfig(
        enabled=True, use_scorecard_ranking_inputs=True, min_performance_shifts=3
    )
    snaps = evaluate_driver_rankings(
        drivers,
        policy=policy,
        scorecard_inputs={
            "Alex": _sc_dto("Alex", 100.0, 0.1),
            "Cara": _sc_dto("Cara", 92.0, 1.0),
            "Dana": _sc_dto("Dana", 85.0, 2.0),
            "Blair": _sc_dto("Blair", 75.0, 4.0),
        },
    )
    assert snaps["Alex"].final_shift_rank == 1
    assert snaps["Blair"].final_shift_rank == 4

    # Frozen Week 1: Cara works days 1..6 (6 consecutive days ending on day 6!) and Blair is manually placed on Van 101 day 2
    grid_lookup: dict[tuple[int, str, str], str] = {}
    driver_lookup: dict[tuple[str, int], tuple[str, str]] = {
        (d.name, t): ("OFF", "—") for d in drivers for t in range(14)
    }
    w1_rows = [
        ("Alex", "Dana"),  # day 0
        ("Alex", "Cara"),  # day 1 (Cara streak 1)
        ("Blair", "Cara"),  # day 2 — manual edit: Blair on 101 (Cara streak 2)
        ("Blair", "Cara"),  # day 3 (Cara streak 3)
        ("Alex", "Cara"),  # day 4 (Cara streak 4)
        ("Alex", "Cara"),  # day 5 (Cara streak 5)
        ("Dana", "Cara"),  # day 6 (Cara streak 6!)
    ]
    for t, (m1, m2) in enumerate(w1_rows):
        grid_lookup[(t, "101", "Morning")] = m1
        grid_lookup[(t, "102", "Morning")] = m2
        driver_lookup[(m1, t)] = ("Morning", "101")
        driver_lookup[(m2, t)] = ("Morning", "102")

    lock_source = _make_schedule_result(
        fleet, drivers, grid_lookup, driver_lookup, cycle_dates=cd
    )
    locked = extract_locked_cycle_state(
        lock_source, fleet, drivers, 14, freeze_before_day_idx=7
    )
    assert locked.pre_cutoff_consecutive_streak["Cara"] == 6

    res = solve_schedule(
        fleet=fleet,
        drivers=drivers,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        config=SolverConfig(
            use_rank_priority_mode=True,
            enforce_exact_weekly_targets=strict_targets,
            freeze_before_day_idx=7,
            num_search_workers=1,
            time_limit_seconds=10.0,
        ),
        previous_result=lock_source,
        ranking_snapshots=snaps,
    )
    assert res.status.startswith(("OPTIMAL", "FEASIBLE"))
    # Frozen Week 1 manual edit preserved verbatim
    for t in range(7):
        assert (
            res.grid_lookup[(t, "101", "Morning")] == grid_lookup[(t, "101", "Morning")]
        )
        assert (
            res.grid_lookup[(t, "102", "Morning")] == grid_lookup[(t, "102", "Morning")]
        )
    # Cara worked 6 consecutive frozen days (1..6) -> day 7 MUST be OFF!
    assert not is_worked_driver_lookup_entry(
        res.driver_lookup.get(("Cara", 7), ("OFF", "—"))
    )
    # Unfrozen Week 2 honors scorecard rank #1 Alex over #4 Blair
    alex_w2 = sum(
        1
        for t in range(7, 14)
        if is_worked_driver_lookup_entry(
            res.driver_lookup.get(("Alex", t), ("OFF", "—"))
        )
    )
    blair_w2 = sum(
        1
        for t in range(7, 14)
        if is_worked_driver_lookup_entry(
            res.driver_lookup.get(("Blair", t), ("OFF", "—"))
        )
    )
    assert alex_w2 >= blair_w2
    for t in range(7, 14):
        if is_worked_driver_lookup_entry(
            res.driver_lookup.get(("Alex", t), ("OFF", "—"))
        ) and is_worked_driver_lookup_entry(
            res.driver_lookup.get(("Blair", t), ("OFF", "—"))
        ):
            assert res.driver_lookup[("Alex", t)][1] == "101"


def test_r7_real_date_adjacency_guard_and_called_out_carry_in_exclusion() -> None:
    """Task 7 (R-7): Carry-in & trailing streak require exact 1-day calendar adjacency and actual worked shift (never CALLED OUT)."""
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1)
    ]
    drivers = [
        _make_driver("WorkedSat", shift_type="Morning"),
        _make_driver("CalledOutSat", shift_type="Afternoon"),
    ]
    target_cd = CycleDateConfig(week1_start=date(2026, 11, 22), cycle_length_days=14)

    # 1. Adjacent preceding block (2026-11-08 .. 2026-11-21, ending Saturday yesterday):
    #    WorkedSat worked Fri+Sat (days 12, 13); CalledOutSat worked Fri (12) and CALLED OUT Sat (13).
    adj_cd = CycleDateConfig(week1_start=date(2026, 11, 8), cycle_length_days=14)
    adj_lookup: dict[tuple[str, int], tuple[str, str]] = {
        (d.name, t): ("OFF", "—") for d in drivers for t in range(14)
    }
    adj_lookup[("WorkedSat", 12)] = ("Morning", "101")
    adj_lookup[("WorkedSat", 13)] = ("Morning", "101")
    adj_lookup[("CalledOutSat", 12)] = ("Afternoon", "101")
    adj_lookup[("CalledOutSat", 13)] = ("CALLED OUT (Afternoon)", "101")
    adj_grid = {
        (12, "101", "Morning"): "WorkedSat",
        (13, "101", "Morning"): "WorkedSat",
        (12, "101", "Afternoon"): "CalledOutSat",
        (13, "101", "Afternoon"): "CALLED OUT: CalledOutSat",
    }
    adj_block = _make_schedule_result(
        fleet, drivers, adj_grid, adj_lookup, cycle_dates=adj_cd
    )

    state_adj = extract_locked_cycle_state(
        lock_source=None,
        fleet=fleet,
        drivers=drivers,
        num_days=14,
        freeze_before_day_idx=0,
        preceding_block=adj_block,
        cycle_dates=target_cd,
    )
    assert state_adj.prior_cycle_trailing_streak["WorkedSat"] == 2
    assert state_adj.worked_day_before_cycle["WorkedSat"] == 1
    assert state_adj.prior_cycle_trailing_streak["CalledOutSat"] == 0
    assert state_adj.worked_day_before_cycle["CalledOutSat"] == 0

    # 2. Non-adjacent preceding block (2026-11-01 .. 2026-11-14 -> 7-day gap before 2026-11-22!):
    #    Must NEVER fabricate a trailing streak or carry-in!
    gap_cd = CycleDateConfig(week1_start=date(2026, 11, 1), cycle_length_days=14)
    gap_block = _make_schedule_result(
        fleet, drivers, adj_grid, adj_lookup, cycle_dates=gap_cd
    )
    state_gap = extract_locked_cycle_state(
        lock_source=None,
        fleet=fleet,
        drivers=drivers,
        num_days=14,
        freeze_before_day_idx=0,
        preceding_block=gap_block,
        cycle_dates=target_cd,
    )
    assert state_gap.prior_cycle_trailing_streak["WorkedSat"] == 0
    assert state_gap.worked_day_before_cycle["WorkedSat"] == 0


def test_r7_usable_weekly_days_and_scaled_targets_clamp_no_gaps_blocks() -> None:
    """Task 7 (R-7): Usable unlocked capacity and scaled targets reflect single-block No Gaps feasibility (with carry-in)."""
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1),
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=1),
    ]
    # WedBlackout: available Mon(1), Tue(2), Thu(4), Fri(5) with require_consecutive_days=True -> max 2/wk!
    d_wed_gap = _make_driver(
        "WedBlackout",
        shift_type="Morning",
        avail_weekdays=[1, 2, 4, 5],
        min_wkly=4,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
    )
    d_wed_gap.require_consecutive_days = True
    d_wed_gap.hard_min_wkly = 2

    # FriMonRepeat: available Sun(0), Mon(1), Fri(5), Sat(6) with require_consecutive_days=True
    d_fri_mon = _make_driver(
        "FriMonRepeat",
        shift_type="Morning",
        avail_weekdays=[0, 1, 5, 6],
        min_wkly=4,
        max_wkly=4,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
    )
    d_fri_mon.require_consecutive_days = True
    d_fri_mon.hard_min_wkly = 2

    d_fill_rest = _make_driver(
        "AllWeekHelper",
        shift_type="Morning",
        avail_weekdays=[0, 1, 2, 3, 4, 5, 6],
        min_wkly=3,
        max_wkly=5,
        target_2wk=10,
        target_w1=5,
        target_w2=5,
    )
    drivers = [d_wed_gap, d_fri_mon, d_fill_rest]
    target_cd = CycleDateConfig(week1_start=date(2026, 11, 22), cycle_length_days=14)

    # Case A: No prior carry-in -> FriMonRepeat capped at 2 in W1 (no wraparound!) and 4 in W2 (via W1 Fri-Sat carry-in);
    #         WedBlackout capped at 2 in W1 and 2 in W2.
    from src.ranking_engine import (
        DriverAttendanceSummary,
        DriverRankOverride,
        RankingPolicyConfig,
        evaluate_driver_rankings,
        get_default_builtin_metrics,
    )

    state_no_carry = extract_locked_cycle_state(
        None, fleet, drivers, 14, 0, cycle_dates=target_cd
    )
    snaps = evaluate_driver_rankings(
        drivers,
        attendance_by_driver={
            d.name: DriverAttendanceSummary(
                driver_name=d.name, total_scheduled_shifts=16
            )
            for d in drivers
        },
        metrics=get_default_builtin_metrics(),
        overrides=[
            DriverRankOverride(
                driver_name="WedBlackout", manual_rank=1, override_reason="pin"
            ),
            DriverRankOverride(
                driver_name="FriMonRepeat", manual_rank=2, override_reason="pin"
            ),
            DriverRankOverride(
                driver_name="AllWeekHelper", manual_rank=3, override_reason="pin"
            ),
        ],
        policy=RankingPolicyConfig(),
    )
    scaled_ranked = compute_crew_aware_scaled_targets(
        fleet=fleet,
        drivers=drivers,
        veh_crew_sizes={"101": 1, "102": 1},
        locked_state=state_no_carry,
        num_days=14,
        cycle_dates=target_cd,
        ranking_snapshots=snaps,
        use_rank_priority_mode=True,
    )
    assert scaled_ranked["WedBlackout"] == (4, 2, 2)
    assert scaled_ranked["FriMonRepeat"] == (6, 2, 4)

    scaled_fair = compute_crew_aware_scaled_targets(
        fleet=fleet,
        drivers=drivers,
        veh_crew_sizes={"101": 1, "102": 1},
        locked_state=state_no_carry,
        num_days=14,
        cycle_dates=target_cd,
        ranking_snapshots=None,
        use_rank_priority_mode=False,
    )
    assert scaled_fair["WedBlackout"] == (4, 2, 2)
    assert scaled_fair["FriMonRepeat"] == (6, 2, 4)

    # Case B: Genuine real-date carry-in from adjacent prior cycle -> FriMonRepeat gets (8, 4, 4)!
    adj_cd = CycleDateConfig(week1_start=date(2026, 11, 8), cycle_length_days=14)
    adj_lookup: dict[tuple[str, int], tuple[str, str]] = {
        (d.name, t): ("OFF", "—") for d in drivers for t in range(14)
    }
    adj_lookup[("FriMonRepeat", 12)] = ("Morning", "101")
    adj_lookup[("FriMonRepeat", 13)] = ("Morning", "101")
    adj_block = _make_schedule_result(
        fleet,
        drivers,
        {
            (12, "101", "Morning"): "FriMonRepeat",
            (13, "101", "Morning"): "FriMonRepeat",
        },
        adj_lookup,
        cycle_dates=adj_cd,
    )
    state_carry = extract_locked_cycle_state(
        None,
        fleet,
        drivers,
        14,
        0,
        preceding_block=adj_block,
        cycle_dates=target_cd,
    )
    scaled_carry = compute_crew_aware_scaled_targets(
        fleet=fleet,
        drivers=drivers,
        veh_crew_sizes={"101": 1, "102": 1},
        locked_state=state_carry,
        num_days=14,
        cycle_dates=target_cd,
        ranking_snapshots=snaps,
        use_rank_priority_mode=True,
    )
    assert scaled_carry["FriMonRepeat"] == (8, 4, 4)


def test_r7_monday_start_w2_nogaps_rejects_weekend_forbidden_prev_day_carryin() -> None:
    """Verifier-2 Defect #1 (R-7): On a Monday-start cycle, W2 (`first_t=7`) never fabricates No-Gaps carry-in
    from Sunday `prev_t=6` when `min_weekend_days_off` forbids working `prev_t=6` (either `max_wknd_work == 0`
    or prior-week `locked_wknd >= max_wknd_work`).
    """
    from src.mid_cycle_freeze import _compute_weekly_usable_unlocked_days
    from src.models import SolverConfig
    from src.solver import solve_schedule

    # Monday start: t=5 is Saturday (wkday=6), t=6 is Sunday (wkday=0), t=7 is Monday (wkday=1), t=9 is W2 Wednesday
    mon_cd = CycleDateConfig(week1_start=date(2026, 11, 23), cycle_length_days=14)
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=1, crew_size=1)
    ]

    # Case A: `min_weekend_days_off=2` (`max_wknd_work=0`) + W2 Wed PTO (`unavailable_days=[9]`) + `require_consecutive_days=True`
    # True W2 single-block capacity is 2 (`[7, 8]` Mon-Tue OR `[10, 11]` Thu-Fri; `t=12, 13` are W2 Sat/Sun forbidden!).
    drv_no_wknd = _make_driver(
        "MonStartNoWknd",
        avail_weekdays=[0, 1, 2, 3, 4, 5, 6],
        min_wkly=4,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
    )
    drv_no_wknd.unavailable_days = [9]
    drv_no_wknd.hard_min_wkly = 2
    drv_no_wknd.min_weekend_days_off = 2
    drv_no_wknd.require_consecutive_days = True

    empty_locked = extract_locked_cycle_state(
        None, fleet, [drv_no_wknd], 14, 0, cycle_dates=mon_cd
    )
    usable_w2_a = _compute_weekly_usable_unlocked_days(
        drv=drv_no_wknd,
        week_days=range(7, 14),
        freeze_cutoff=0,
        fleet=fleet,
        locked_state=empty_locked,
        cycle_dates=mon_cd,
    )
    assert usable_w2_a == 2

    scaled_a = compute_crew_aware_scaled_targets(
        fleet=fleet,
        drivers=[drv_no_wknd],
        veh_crew_sizes={"101": 1},
        locked_state=empty_locked,
        num_days=14,
        cycle_dates=mon_cd,
    )
    assert scaled_a["MonStartNoWknd"][2] == 2

    res_a = solve_schedule(
        drivers=[drv_no_wknd],
        fleet=fleet,
        cycle_dates=mon_cd,
        config=SolverConfig(time_limit_seconds=3.0, num_search_workers=1),
    )
    assert any(
        "MonStartNoWknd" in note and "W2" in note
        for note in res_a.requirement_shortfall_notes
    )

    # Case B: `min_weekend_days_off=1` (`max_wknd_work=1`) with Saturday `t=5` ALREADY locked worked (`freeze_before_day_idx=6`),
    # so unlocked Sunday `prev_t=6` cannot be worked (`locked_wknd_prev_wk=1 >= max_wknd_work=1`)!
    # In W2 (`7..13`), with `unavailable_days=[9, 12, 13]` (Wed + W2 weekend unavailable), max single block in W2 is 2 (`[7,8]` or `[10,11]`).
    drv_sat_locked = _make_driver(
        "MonStartSatLocked",
        avail_weekdays=[0, 1, 2, 3, 4, 5, 6],
        min_wkly=4,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
    )
    drv_sat_locked.unavailable_days = [9, 12, 13]
    drv_sat_locked.hard_min_wkly = 2
    drv_sat_locked.min_weekend_days_off = 1
    drv_sat_locked.require_consecutive_days = True

    sat_grid = {(5, "101", "Morning"): "MonStartSatLocked"}
    sat_lookup: dict[tuple[str, int], tuple[str, str]] = {
        ("MonStartSatLocked", t): ("Morning", "101") if t == 5 else ("OFF", "—")
        for t in range(14)
    }
    sat_prev = _make_schedule_result(
        fleet, [drv_sat_locked], sat_grid, sat_lookup, cycle_dates=mon_cd
    )
    sat_locked = extract_locked_cycle_state(
        sat_prev, fleet, [drv_sat_locked], 14, 6, cycle_dates=mon_cd
    )
    usable_w2_b = _compute_weekly_usable_unlocked_days(
        drv=drv_sat_locked,
        week_days=range(7, 14),
        freeze_cutoff=6,
        fleet=fleet,
        locked_state=sat_locked,
        cycle_dates=mon_cd,
    )
    assert usable_w2_b == 2
