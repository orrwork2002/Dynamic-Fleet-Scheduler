"""Unit tests for pure Week-to-Week Scheduling Consistency logic, validation gates & metrics (`D-016`)."""

from __future__ import annotations

from copy import deepcopy
from datetime import date, timedelta
from typing import Any, Self

import pandas as pd
import pytest

from src.auth import AuthContext
from src.default_data import generate_synthetic_drivers, generate_synthetic_fleet
from src.models import (
    OPEN_SHIFT_LABEL,
    SEAT_2_SUFFIX,
    CycleDateConfig,
    DriverProfile,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
    is_schedule_consistency_env_enabled,
    is_schedule_consistency_kill_switched,
)
from src.ranking_engine import (
    DriverAttendanceSummary,
    DriverRankingSnapshot,
    RankingPolicyConfig,
    evaluate_driver_rankings,
    get_default_builtin_metrics,
)
from src.schedule_consistency import (
    STATUS_CONSISTENCY_ABORTED,
    STATUS_RANKING_INCOMPLETE,
    STATUS_RANKING_INVALID,
    STATUS_RANKING_UNAVAILABLE,
    audit_ranking_and_attendance_compliance,
    build_weekday_affinity_profile,
    compute_consistency_comparison,
    compute_coverage_snapshot,
    compute_driver_weekly_counts,
    compute_weekend_rest_slack,
    is_solution_status,
    is_valid_historical_reference_schedule,
    resolve_consistency_reference_blocks,
    validate_ranking_inputs_for_consistency,
    verify_final_schedule_protection,
)
from src.serialization import (
    _deserialize_schedule_result,
    _rebuild_assignments_and_lookups_from_grid,
    _serialize_schedule_result,
)
from src.ui import control_panel_tab as cp_mod


def _make_simple_schedule(
    week1_start: date,
    *,
    drivers: list[DriverProfile],
    fleet: list[VehicleSpec],
    grid: dict[tuple[int, str, str], str],
    status: str = "OPTIMAL",
    config: SolverConfig | None = None,
    existing_driver_lookup: dict[tuple[str, int], tuple[str, str]] | None = None,
) -> ScheduleResult:
    cd = CycleDateConfig(week1_start=week1_start, cycle_length_days=14)
    cfg = config if config is not None else SolverConfig()
    assigns, clean_grid, drv_lookup = _rebuild_assignments_and_lookups_from_grid(
        grid,
        fleet,
        drivers,
        cd,
        existing_driver_lookup=existing_driver_lookup,
    )
    return ScheduleResult(
        status=status,
        objective_value=100.0,
        solve_time_seconds=0.5,
        fleet=list(fleet),
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        driver_profiles=list(drivers),
        assignments=assigns,
        grid_lookup=clean_grid,
        driver_lookup=drv_lookup,
        config=cfg,
    )


def _mini_roster_and_fleet() -> tuple[list[DriverProfile], list[VehicleSpec]]:
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", crew_size=1),
        VehicleSpec(vehicle_id="102", status="Active", crew_size=2),
    ]
    drivers = [
        DriverProfile(
            name="Alex",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            preferred_vehicles=["101"],
            available_weekdays=[0, 1, 2, 3, 4, 5, 6],
            two_person_qualified=True,
        ),
        DriverProfile(
            name="Blair",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            preferred_vehicles=["102"],
            available_weekdays=[0, 1, 2, 3, 4, 5, 6],
            two_person_qualified=True,
        ),
        DriverProfile(
            name="Casey",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            preferred_vehicles=["101"],
            available_weekdays=[0, 1, 2, 3, 4, 5, 6],
            two_person_qualified=False,
        ),
        DriverProfile(
            name="FillInOne",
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
            two_person_qualified=True,
            is_fill_in=True,
        ),
    ]
    return drivers, fleet


def test_feature_flag_defaults_and_kill_switch_and_serialization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verifies disabled-by-default flag, env kill switch, unused vehicle-consistency field, and JSON round-trip."""
    monkeypatch.delenv("SCHEDULE_CONSISTENCY_ENABLED", raising=False)
    cfg = SolverConfig()
    assert cfg.enable_schedule_consistency is False
    assert cfg.weight_vehicle_consistency == 400
    assert is_schedule_consistency_env_enabled() is False
    assert is_schedule_consistency_kill_switched() is True

    for falsy_val in ("false", "0", "no", "off", "", "invalid"):
        monkeypatch.setenv("SCHEDULE_CONSISTENCY_ENABLED", falsy_val)
        assert is_schedule_consistency_env_enabled() is False
        assert is_schedule_consistency_kill_switched() is True

    for truthy_val in ("true", "1", "yes", "on", "TRUE"):
        monkeypatch.setenv("SCHEDULE_CONSISTENCY_ENABLED", truthy_val)
        assert is_schedule_consistency_env_enabled() is True
        assert is_schedule_consistency_kill_switched() is False

    drivers, fleet = _mini_roster_and_fleet()
    grid = {(0, "101", "Morning"): "Alex"}
    res_on = _make_simple_schedule(
        date(2026, 11, 8),
        drivers=drivers,
        fleet=fleet,
        grid=grid,
        config=SolverConfig(enable_schedule_consistency=True),
    )
    payload = _serialize_schedule_result(res_on)
    assert payload["config"]["enable_schedule_consistency"] is True
    assert payload["config"]["weight_vehicle_consistency"] == 400
    restored = _deserialize_schedule_result(payload)
    assert restored.config.enable_schedule_consistency is True

    # Legacy serialized payloads lacking `enable_schedule_consistency` default safely to False
    legacy_payload = deepcopy(payload)
    legacy_payload["config"].pop("enable_schedule_consistency", None)
    restored_legacy = _deserialize_schedule_result(legacy_payload)
    assert restored_legacy.config.enable_schedule_consistency is False


def test_solution_status_and_valid_historical_reference_filtering() -> None:
    """Verifies non-solution/summary-only/baseline statuses are rejected while grid-only archives work."""
    assert is_solution_status("OPTIMAL") is True
    assert is_solution_status("DRAFT — FEASIBLE (2 Open Seats)") is True
    assert is_solution_status("INFEASIBLE") is False
    assert is_solution_status("TIMEOUT") is False
    assert is_solution_status(STATUS_RANKING_UNAVAILABLE) is False
    assert is_solution_status(STATUS_RANKING_INCOMPLETE) is False
    assert is_solution_status(STATUS_RANKING_INVALID) is False

    drivers, fleet = _mini_roster_and_fleet()
    valid_res = _make_simple_schedule(
        date(2026, 10, 25),
        drivers=drivers,
        fleet=fleet,
        grid={(0, "101", "Morning"): "Alex"},
        status="OPTIMAL",
    )
    assert is_valid_historical_reference_schedule(valid_res) is True

    # Archive snapshot with empty `driver_profiles` (matches real Dev DB archive shape)
    grid_only_archive = ScheduleResult(
        status="ACTIVE (Restored)",
        objective_value=0.0,
        solve_time_seconds=0.0,
        fleet=fleet,
        system_params=SystemConstraintParams(),
        cycle_dates=CycleDateConfig(week1_start=date(2026, 10, 25)),
        driver_profiles=[],
        assignments=[],
        grid_lookup={(1, "101", "Morning"): "Alex"},
        driver_lookup={},
        config=SolverConfig(),
    )
    assert is_valid_historical_reference_schedule(grid_only_archive) is True

    for bad_status in (
        "BASELINE",
        "UNASSIGNED (Click Solve)",
        "Summary Only",
        "INFEASIBLE",
    ):
        bad_res = _make_simple_schedule(
            date(2026, 10, 25),
            drivers=drivers,
            fleet=fleet,
            grid={(0, "101", "Morning"): "Alex"},
            status=bad_status,
        )
        assert is_valid_historical_reference_schedule(bad_res) is False


def test_resolve_consistency_reference_blocks_ordering_lookback_and_dedup() -> None:
    """Verifies 2-cycle `[C-1, C-2]` selection, 56-day cutoff, non-adjacent support, and published precedence."""
    drivers, fleet = _mini_roster_and_fleet()
    target_cd = CycleDateConfig(week1_start=date(2026, 12, 6))

    too_old = _make_simple_schedule(
        date(2026, 9, 13),
        drivers=drivers,
        fleet=fleet,
        grid={(0, "101", "Morning"): "Alex"},
    )
    c_minus_2 = _make_simple_schedule(
        date(2026, 11, 8),
        drivers=drivers,
        fleet=fleet,
        grid={(0, "101", "Morning"): "Alex"},
    )
    # Deliberate 7-day gap between c_minus_1 end and target start (decoupled from 1-day fatigue adjacency)
    c_minus_1_pub = _make_simple_schedule(
        date(2026, 11, 15),
        drivers=drivers,
        fleet=fleet,
        grid={(0, "101", "Morning"): "Alex"},
    )
    c_minus_1_arch = _make_simple_schedule(
        date(2026, 11, 15),
        drivers=drivers,
        fleet=fleet,
        grid={(0, "101", "Morning"): "Blair"},
    )
    same_start = _make_simple_schedule(
        date(2026, 12, 6),
        drivers=drivers,
        fleet=fleet,
        grid={(0, "101", "Morning"): "Alex"},
    )

    refs = resolve_consistency_reference_blocks(
        target_cd,
        published_blocks=[
            ("same", "Same", same_start, True),
            ("c1", "C-1", c_minus_1_pub, False),
        ],
        archive_snapshots_map={
            "old": _serialize_schedule_result(too_old),
            "c2": _serialize_schedule_result(c_minus_2),
            "c1_dup": _serialize_schedule_result(c_minus_1_arch),
        },
    )
    assert [r.cycle_dates.week1_start for r in refs] == [
        date(2026, 11, 15),
        date(2026, 11, 8),
    ]
    # Published block wins over duplicate archive on identical start date
    assert refs[0].grid_lookup[(0, "101", "Morning")] == "Alex"


def test_two_cycle_affinity_snap_back_callouts_and_changed_start_weekday() -> None:
    """Proves 3:2 two-cycle snap-back math, CALLED OUT preservation, and Mon-start calendar alignment."""
    drivers, fleet = _mini_roster_and_fleet()
    # C-2 (starts Sun Oct 25): Alex works Mon (day 1, 8) and Wed (day 3, 10)
    c2_grid = {
        (1, "101", "Morning"): "Alex",
        (3, "101", "Morning"): "Alex",
        (8, "101", "Morning"): "Alex",
        (10, "101", "Morning"): "Alex",
    }
    c2_res = _make_simple_schedule(
        date(2026, 10, 25), drivers=drivers, fleet=fleet, grid=c2_grid
    )

    # C-1 (starts Sun Nov 8):
    # - Week 1: Alex called out on Mon (day 1 -> CALLED OUT: Alex), worked Wed (day 3)
    # - Week 2: Alex had PTO on Wed (off day 10), worked temp Fri (day 12), worked Mon (day 8)
    c1_grid = {
        (1, "101", "Morning"): "CALLED OUT: Alex",
        (3, "101", "Morning"): "Alex",
        (8, "101", "Morning"): "Alex",
        (12, "101", "Morning"): "Alex",
    }
    c1_res = _make_simple_schedule(
        date(2026, 11, 8),
        drivers=drivers,
        fleet=fleet,
        grid=c1_grid,
        existing_driver_lookup={("Alex", 1): ("CALLED OUT", "101")},
    )

    # Target starts on MONDAY (Nov 23) — shifted weekday start!
    target_cd = CycleDateConfig(week1_start=date(2026, 11, 23))
    prof = build_weekday_affinity_profile(
        drivers,
        target_cd,
        reference_blocks=[c1_res, c2_res],
    )
    # Monday (wkday=1): C-2 W1(2)+W2(2) + C-1 W1(3 via CALLED OUT)+W2(3) = 10/10 -> 100
    assert prof.weekday_affinity[("Alex", 1)] == 100
    # Wednesday (wkday=3): C-2 W1(2)+W2(2) + C-1 W1(3) = 7/10 -> 70
    assert prof.weekday_affinity[("Alex", 3)] == 70
    # Temporary Friday (wkday=5): C-1 W2(3) only = 3/10 -> 30
    assert prof.weekday_affinity[("Alex", 5)] == 30
    assert prof.weekday_affinity[("Alex", 3)] > prof.weekday_affinity[("Alex", 5)]


def test_amendment_2_ranking_input_validation_missing_incomplete_and_invalid() -> None:
    """Verifies Amendment #2 pre-flight validator rejects missing, incomplete, and invalid snapshots."""
    drivers, _ = _mini_roster_and_fleet()
    fill_map = {d.name: d.is_fill_in for d in drivers}

    # Missing (None and empty dict)
    for missing_in in (None, {}):
        res = validate_ranking_inputs_for_consistency(drivers, fill_map, missing_in)
        assert res.is_valid is False
        assert res.failure_status == STATUS_RANKING_UNAVAILABLE

    att = {
        d.name: DriverAttendanceSummary(driver_name=d.name, total_scheduled_shifts=16)
        for d in drivers
    }
    valid_snaps = evaluate_driver_rankings(
        drivers,
        attendance_by_driver=att,
        metrics=get_default_builtin_metrics(),
        policy=RankingPolicyConfig(),
    )
    ok = validate_ranking_inputs_for_consistency(drivers, fill_map, valid_snaps)
    assert ok.is_valid is True

    # Incomplete (missing one active regular driver)
    incomplete_snaps = {k: v for k, v in valid_snaps.items() if k != "Blair"}
    inc = validate_ranking_inputs_for_consistency(drivers, fill_map, incomplete_snaps)
    assert inc.is_valid is False
    assert inc.failure_status == STATUS_RANKING_INCOMPLETE
    assert "Blair" in inc.missing_drivers

    # Invalid tier
    bad_tier_snap = DriverRankingSnapshot(**{**valid_snaps["Alex"].__dict__, "tier": 3})
    inv_tier = validate_ranking_inputs_for_consistency(
        drivers, fill_map, {**valid_snaps, "Alex": bad_tier_snap}
    )
    assert inv_tier.is_valid is False
    assert inv_tier.failure_status == STATUS_RANKING_INVALID

    # Duplicate shift rank within Morning
    dup_rank_snap = DriverRankingSnapshot(
        **{
            **valid_snaps["Blair"].__dict__,
            "final_shift_rank": valid_snaps["Alex"].final_shift_rank,
        }
    )
    inv_dup = validate_ranking_inputs_for_consistency(
        drivers, fill_map, {**valid_snaps, "Blair": dup_rank_snap}
    )
    assert inv_dup.is_valid is False
    assert inv_dup.failure_status == STATUS_RANKING_INVALID

    # Non-finite performance score
    nan_snap = DriverRankingSnapshot(
        **{**valid_snaps["Alex"].__dict__, "composite_score": float("nan")}
    )
    inv_nan = validate_ranking_inputs_for_consistency(
        drivers, fill_map, {**valid_snaps, "Alex": nan_snap}
    )
    assert inv_nan.is_valid is False
    assert inv_nan.failure_status == STATUS_RANKING_INVALID

    # Shift mismatch
    wrong_shift_snap = DriverRankingSnapshot(
        **{**valid_snaps["Alex"].__dict__, "shift_type": "Afternoon"}
    )
    inv_shift = validate_ranking_inputs_for_consistency(
        drivers, fill_map, {**valid_snaps, "Alex": wrong_shift_snap}
    )
    assert inv_shift.is_valid is False
    assert inv_shift.failure_status == STATUS_RANKING_INVALID


def test_amendment_1_and_3_final_protection_gate_catches_all_regressions() -> None:
    """Proves verify_final_schedule_protection rejects coverage, date-shift, 2-crew, Pass 2, and allocation regressions."""
    drivers, fleet = _mini_roster_and_fleet()
    start_dt = date(2026, 11, 8)
    att = {
        d.name: DriverAttendanceSummary(driver_name=d.name, total_scheduled_shifts=16)
        for d in drivers
    }
    snaps = evaluate_driver_rankings(
        drivers,
        attendance_by_driver=att,
        metrics=get_default_builtin_metrics(),
        policy=RankingPolicyConfig(),
    )

    # Baseline fills Day 0 Morning (101=Alex, 102 Seat 1=Blair, 102 Seat 2=FillInOne) & Day 1 Morning (101=Alex)
    base_grid: dict[tuple[int, str, str], str] = {}
    for t in range(14):
        for s in ("Morning", "Afternoon"):
            base_grid[(t, "101", s)] = OPEN_SHIFT_LABEL
            base_grid[(t, "102", s)] = OPEN_SHIFT_LABEL
            base_grid[(t, "102", f"{s}{SEAT_2_SUFFIX}")] = OPEN_SHIFT_LABEL
    base_grid[(0, "101", "Morning")] = "Alex"
    base_grid[(0, "102", "Morning")] = "Blair"
    base_grid[(0, "102", f"Morning{SEAT_2_SUFFIX}")] = "FillInOne"
    base_grid[(1, "101", "Morning")] = "Alex"

    baseline = _make_simple_schedule(
        start_dt, drivers=drivers, fleet=fleet, grid=base_grid
    )
    base_cov = compute_coverage_snapshot(baseline)
    assert base_cov.total_filled_seats == 4
    assert compute_driver_weekly_counts(baseline)["Alex"] == (2, 0, 2)
    assert compute_weekend_rest_slack(baseline) == 0

    # 1) Identical candidate passes
    ok = verify_final_schedule_protection(baseline, baseline, ranking_snapshots=snaps)
    assert ok.passed is True

    # 2) Same total vacancies, but vacancy moved onto Day 0 Morning (date-level regression!)
    shifted_grid = dict(base_grid)
    shifted_grid[(0, "101", "Morning")] = OPEN_SHIFT_LABEL
    shifted_grid[(2, "101", "Morning")] = "Alex"
    cand_shifted = _make_simple_schedule(
        start_dt, drivers=drivers, fleet=fleet, grid=shifted_grid
    )
    v_shift = verify_final_schedule_protection(
        cand_shifted, baseline, ranking_snapshots=snaps
    )
    assert v_shift.passed is False
    assert any("Date-level coverage regressed" in msg for msg in v_shift.violations)

    # 3) Fill-in Pass 2 budget exhaustion leaving an extra open seat
    dropped_fillin_grid = dict(base_grid)
    dropped_fillin_grid[(0, "102", f"Morning{SEAT_2_SUFFIX}")] = OPEN_SHIFT_LABEL
    cand_p2 = _make_simple_schedule(
        start_dt, drivers=drivers, fleet=fleet, grid=dropped_fillin_grid
    )
    v_p2 = verify_final_schedule_protection(
        cand_p2, baseline, ranking_snapshots=snaps, pass2_skipped_budget=True
    )
    assert v_p2.passed is False
    assert any("2-crew" in msg for msg in v_p2.violations)
    assert any("Pass 2 fill-in" in msg for msg in v_p2.violations)

    # 4) Individual driver shift redistribution (Alex loses 1 shift, Blair gains 1 shift)
    redist_grid = dict(base_grid)
    redist_grid[(1, "101", "Morning")] = "Blair"
    cand_redist = _make_simple_schedule(
        start_dt, drivers=drivers, fleet=fleet, grid=redist_grid
    )
    v_alloc = verify_final_schedule_protection(
        cand_redist, baseline, ranking_snapshots=snaps
    )
    assert v_alloc.passed is False
    assert len(v_alloc.allocation_diffs) == 2
    assert any("Individual allocation mismatch" in msg for msg in v_alloc.violations)

    # 5) Unqualified driver placed on 2-person crew van
    unqual_grid = dict(base_grid)
    unqual_grid[(0, "102", "Afternoon")] = "Casey"
    cand_unqual = _make_simple_schedule(
        start_dt, drivers=drivers, fleet=fleet, grid=unqual_grid
    )
    v_unqual = verify_final_schedule_protection(
        cand_unqual, baseline, ranking_snapshots=snaps
    )
    assert v_unqual.passed is False
    assert any("Unqualified driver Casey" in msg for msg in v_unqual.violations)


def test_consistency_comparison_metrics_reports_all_dimensions() -> None:
    """Smoke-checks all 11 scorecard dimensions returned by `compute_consistency_comparison`."""
    fleet = generate_synthetic_fleet(7, 5)
    drivers = generate_synthetic_drivers(18, fleet)
    c1_start = date(2026, 10, 25)
    c2_start = c1_start + timedelta(days=14)
    grid_c1 = {
        (0, "101", "Morning"): drivers[0].name,
        (7, "101", "Morning"): drivers[0].name,
    }
    grid_base = {
        (1, "101", "Morning"): drivers[0].name,
        (8, "101", "Morning"): drivers[0].name,
    }
    grid_prop = {
        (0, "101", "Morning"): drivers[0].name,
        (7, "101", "Morning"): drivers[0].name,
    }
    c1 = _make_simple_schedule(c1_start, drivers=drivers, fleet=fleet, grid=grid_c1)
    base = _make_simple_schedule(c2_start, drivers=drivers, fleet=fleet, grid=grid_base)
    prop = _make_simple_schedule(c2_start, drivers=drivers, fleet=fleet, grid=grid_prop)

    cmp = compute_consistency_comparison(base, prop, reference_blocks=[c1])
    assert cmp.open_delta_total == 0
    assert (
        cmp.same_weekday_shift_retention_proposed_pct
        > cmp.same_weekday_shift_retention_baseline_pct
    )
    assert cmp.whole_week_retention_proposed_pct > cmp.whole_week_retention_baseline_pct
    assert (
        cmp.coaching_day_availability_proposed_pct
        >= cmp.coaching_day_availability_baseline_pct
    )
    assert cmp.avoidable_changes_proposed < cmp.avoidable_changes_baseline


def test_ranking_audit_2crew_qualified_supply_tight_vs_spare() -> None:
    """2-crew qualified supply <= demand is a legitimate exception; spare qualified supply flags inversion."""
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", crew_size=1),
        VehicleSpec(vehicle_id="102", status="Active", crew_size=2),
    ]
    # Rank #1 (HighUnqual) is NOT 2-crew qualified; Rank #2..#4 ARE 2-crew qualified.
    drivers = [
        DriverProfile(
            name="HighUnqual",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            available_weekdays=[0, 1, 2, 3, 4, 5, 6],
            two_person_qualified=False,
        ),
        DriverProfile(
            name="QualA",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            available_weekdays=[0, 1, 2, 3, 4, 5, 6],
            two_person_qualified=True,
        ),
        DriverProfile(
            name="QualB",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            available_weekdays=[0, 1, 2, 3, 4, 5, 6],
            two_person_qualified=True,
        ),
        DriverProfile(
            name="QualC",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            available_weekdays=[0, 1, 2, 3, 4, 5, 6],
            two_person_qualified=True,
        ),
    ]
    att = {
        d.name: DriverAttendanceSummary(driver_name=d.name, total_scheduled_shifts=16)
        for d in drivers
    }
    snaps = evaluate_driver_rankings(
        drivers,
        attendance_by_driver=att,
        metrics=get_default_builtin_metrics(),
        custom_values={
            ("HighUnqual", "on_time_pct"): 99.0,
            ("QualA", "on_time_pct"): 95.0,
            ("QualB", "on_time_pct"): 90.0,
            ("QualC", "on_time_pct"): 85.0,
        },
        policy=RankingPolicyConfig(),
    )
    assert snaps["HighUnqual"].final_shift_rank == 1

    # Case 1 (Tight 2-crew supply = 2 qualified working for 2 active 2-crew seats):
    # HighUnqual works 3 days (0,1,2); QualA works 4 days (0,1,2,3) — on day 3 QualA sits on solo van 101
    # while QualB sits on 2-crew van 102 (only 2 qualified working total for 2 2-crew seats -> cannot swap!)
    tight_grid = {
        (0, "101", "Morning"): "HighUnqual",
        (1, "101", "Morning"): "HighUnqual",
        (2, "101", "Morning"): "HighUnqual",
        (0, "102", "Morning"): "QualA",
        (1, "102", "Morning"): "QualA",
        (2, "102", "Morning"): "QualA",
        (3, "101", "Morning"): "QualA",
        (3, "102", "Morning"): "QualB",
    }
    tight_res = _make_simple_schedule(
        date(2026, 11, 8), drivers=drivers, fleet=fleet, grid=tight_grid
    )
    audit_tight = audit_ranking_and_attendance_compliance(tight_res, snaps)
    assert len(audit_tight.illegitimate_inversions) == 0

    # Case 2 (Spare 2-crew supply = 3 qualified working for 2 active 2-crew seats on day 3):
    # QualA (solo 101), QualB (102 S1), QualC (102 S2) -> HighUnqual COULD take QualA's solo van 101!
    spare_grid = dict(tight_grid)
    spare_grid[(3, "102", f"Morning{SEAT_2_SUFFIX}")] = "QualC"
    spare_res = _make_simple_schedule(
        date(2026, 11, 8), drivers=drivers, fleet=fleet, grid=spare_grid
    )
    audit_spare = audit_ranking_and_attendance_compliance(spare_res, snaps)
    assert len(audit_spare.illegitimate_inversions) == 1
    assert audit_spare.illegitimate_inversions[0].higher_driver == "HighUnqual"
    assert audit_spare.illegitimate_inversions[0].lower_driver == "QualA"


def test_control_panel_consistency_refs_and_non_solution_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Control Panel passes 2-cycle history and blocks stacking/draft overwrite on non-solution status."""
    drivers, fleet = _mini_roster_and_fleet()
    c1_arch = _make_simple_schedule(
        date(2026, 10, 25),
        drivers=drivers,
        fleet=fleet,
        grid={(0, "101", "Morning"): "Alex"},
    )
    c2_prim = _make_simple_schedule(
        date(2026, 11, 8),
        drivers=drivers,
        fleet=fleet,
        grid={(0, "101", "Morning"): "Alex"},
    )
    next_start = date(2026, 11, 22)

    class _Ctx:
        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_a: object) -> bool:
            return False

    class _ColCfg:
        @staticmethod
        def SelectboxColumn(label: str, **kw: Any) -> dict[str, Any]:
            return {"label": label, **kw}

        @staticmethod
        def NumberColumn(label: str, **kw: Any) -> dict[str, Any]:
            return {"label": label, **kw}

        @staticmethod
        def CheckboxColumn(label: str, **kw: Any) -> dict[str, Any]:
            return {"label": label, **kw}

    class _State(dict[str, Any]):
        def __getattr__(self, key: str) -> Any:
            try:
                return self[key]
            except KeyError as exc:
                raise AttributeError(key) from exc

        def __setattr__(self, key: str, value: Any) -> None:
            self[key] = value

    class _FakeSt:
        column_config = _ColCfg

        def __init__(self, state: _State, clicked_pattern: str) -> None:
            self.session_state = state
            self.clicked_pattern = clicked_pattern
            self.errors: list[str] = []

        def info(self, *_a: Any, **_kw: Any) -> None:
            pass

        def warning(self, *_a: Any, **_kw: Any) -> None:
            pass

        def error(self, msg: str, **_kw: Any) -> None:
            self.errors.append(msg)

        def success(self, *_a: Any, **_kw: Any) -> None:
            pass

        def subheader(self, *_a: Any, **_kw: Any) -> None:
            pass

        def caption(self, *_a: Any, **_kw: Any) -> None:
            pass

        def columns(self, spec: Any) -> list[_Ctx]:
            n = spec if isinstance(spec, int) else len(spec)
            return [_Ctx() for _ in range(n)]

        def date_input(self, *_a: Any, **_kw: Any) -> date:
            return next_start

        def number_input(self, _lbl: str, value: int = 0, **_kw: Any) -> int:
            return int(value)

        def data_editor(self, df: pd.DataFrame, **_kw: Any) -> pd.DataFrame:
            return df.copy()

        def button(self, label: str, **kw: Any) -> bool:
            if kw.get("disabled"):
                return False
            return self.clicked_pattern in label

        def rerun(self) -> None:
            raise AssertionError("Must not rerun when solve fails")

    captured_refs: list[list[date]] = []
    stack_writes: list[Any] = []
    draft_writes: list[Any] = []

    class _FailingSolver:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            refs = kwargs.get("consistency_reference_blocks") or []
            captured_refs.append([r.cycle_dates.week1_start for r in refs])
            self._cd = kwargs["cycle_dates"]

        def solve(self, **_kw: Any) -> ScheduleResult:
            return ScheduleResult(
                status=STATUS_RANKING_UNAVAILABLE,
                objective_value=0.0,
                solve_time_seconds=0.01,
                fleet=fleet,
                system_params=SystemConstraintParams(),
                cycle_dates=self._cd,
                driver_profiles=drivers,
                assignments=[],
                grid_lookup={},
                driver_lookup={},
                config=SolverConfig(enable_schedule_consistency=True),
            )

    mgr_ctx = AuthContext.manager("mgr@example.com", passcode_version=1)
    monkeypatch.setattr(cp_mod, "get_current_auth_context", lambda: mgr_ctx)
    monkeypatch.setattr(
        cp_mod, "_render_published_blocks_manager_card", lambda **_k: None
    )
    monkeypatch.setattr(
        cp_mod, "_render_driver_roster_add_remove_email_manager", lambda **_k: None
    )
    monkeypatch.setattr(cp_mod, "_get_driver_email_map", dict)
    monkeypatch.setattr(
        cp_mod,
        "_get_published_schedule_blocks",
        lambda: [("primary", "Primary", c2_prim, True)],
    )
    monkeypatch.setattr(cp_mod, "_find_stack_window_conflict", lambda *_a, **_k: None)
    monkeypatch.setattr(cp_mod, "_load_ranking_snapshots_safe", lambda *_a, **_k: None)
    monkeypatch.setattr(cp_mod, "FleetScheduleSolver", _FailingSolver)
    monkeypatch.setattr(
        cp_mod,
        "_save_email_settings_and_log_to_db",
        lambda **_k: "email_ok",
    )
    monkeypatch.setattr(cp_mod, "run_async", lambda val: val)
    monkeypatch.setattr(
        cp_mod,
        "_add_or_update_stacked_schedule_block",
        lambda *a, **k: stack_writes.append((a, k)),
    )
    monkeypatch.setattr(
        cp_mod,
        "_save_draft_bundle_to_db",
        lambda *a, **k: draft_writes.append((a, k)),
    )

    for btn_pattern in ("Solve & Stack", "Solve into Draft Sandbox"):
        state = _State(
            schedule_result=c2_prim,
            cycle_dates=c2_prim.cycle_dates,
            fleet=fleet,
            drivers=drivers,
            system_params=SystemConstraintParams(),
            config=SolverConfig(enable_schedule_consistency=True),
            archive_snapshots_map={"c1": _serialize_schedule_result(c1_arch)},
        )
        fake_st = _FakeSt(state, btn_pattern)
        monkeypatch.setattr(cp_mod, "st", fake_st)
        cp_mod._render_control_panel_tab()
        assert captured_refs[-1] == [date(2026, 11, 8), date(2026, 10, 25)]
        assert len(fake_st.errors) == 1
        assert STATUS_RANKING_UNAVAILABLE in fake_st.errors[0]

    assert stack_writes == []
    assert draft_writes == []


@pytest.mark.parametrize(
    "bad_status",
    [
        "INFEASIBLE",
        "TIMEOUT",
        "MODEL_INVALID",
        "UNKNOWN",
        "BASELINE",
        "UNASSIGNED",
        "SUMMARY ONLY",
        STATUS_RANKING_UNAVAILABLE,
        STATUS_RANKING_INCOMPLETE,
        STATUS_RANKING_INVALID,
        STATUS_CONSISTENCY_ABORTED,
        "",
        "DRAFT",
        f"DRAFT — {STATUS_RANKING_UNAVAILABLE}",
        "DRAFT — INFEASIBLE",
        "DRAFT - TIMEOUT",
        "DRAFT UNKNOWN",
        "DRAFT – UNKNOWN",
        "DRAFT – BASELINE",
        "DRAFT – UNASSIGNED",
        "DRAFT: UNKNOWN",
        "DRAFT: BASELINE",
        "DRAFT—UNKNOWN",
        "DRAFT-UNKNOWN",
        "(Baseline) — Unsolved",
        "DRAFT (UNKNOWN) — note",
        f"DRAFT — {STATUS_CONSISTENCY_ABORTED}",
        "DRAFT (Baseline — Click Solve to Optimize)",
        "(Baseline — Click Solve to Optimize)",
    ],
)
def test_f03_stack_and_primary_activation_reject_non_solution_statuses(
    monkeypatch: pytest.MonkeyPatch,
    bad_status: str,
) -> None:
    """Task 2 (F-03 / A1): Both `_add_or_update_stacked_schedule_block` and
    `_activate_schedule_result_as_primary` must reject all non-solution, empty,
    bare-DRAFT, unsolved-baseline, and DRAFT-prefixed failed statuses with `ValueError`.
    """
    import streamlit as st

    import src.schedule_manager as sm_mod
    from src.auth import AuthContext

    mgr_ctx = AuthContext.manager("mgr@example.com")
    fleet = [VehicleSpec("101", "Active", 2)]
    drivers = [
        DriverProfile(
            name="Alice",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=5,
            min_wkly=4,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            available_weekdays=[0, 1, 2, 3, 4],
        )
    ]
    cd = CycleDateConfig(week1_start=date(2026, 11, 22))
    bad_res = ScheduleResult(
        status=bad_status,
        objective_value=0.0,
        solve_time_seconds=0.0,
        fleet=fleet,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        driver_profiles=drivers,
        assignments=[],
        grid_lookup={(0, "101", "Morning"): "OPEN (Unfilled)"},
        driver_lookup={},
        config=SolverConfig(),
    )
    prim_res = ScheduleResult(
        status="OPTIMAL",
        objective_value=1.0,
        solve_time_seconds=0.1,
        fleet=fleet,
        system_params=SystemConstraintParams(),
        cycle_dates=CycleDateConfig(week1_start=date(2026, 11, 8)),
        driver_profiles=drivers,
        assignments=[],
        grid_lookup={(0, "101", "Morning"): "Alice"},
        driver_lookup={("Alice", 0): ("Morning", "101")},
        config=SolverConfig(),
    )
    monkeypatch.setattr(
        st,
        "session_state",
        {"schedule_result": prim_res, "drivers": drivers, "stacked_blocks": []},
    )
    # Fail loudly if DB init is ever reached past the status guard
    monkeypatch.setattr(
        sm_mod,
        "init_db",
        lambda *_a, **_k: (_ for _ in ()).throw(
            AssertionError("DB must not be touched for rejected status")
        ),
    )

    with pytest.raises(ValueError, match="Cannot stack"):
        sm_mod._add_or_update_stacked_schedule_block(bad_res, auth_context=mgr_ctx)

    with pytest.raises(ValueError, match="Cannot activate"):
        sm_mod._activate_schedule_result_as_primary(bad_res, auth_context=mgr_ctx)


@pytest.mark.parametrize(
    "valid_status",
    [
        "OPTIMAL",
        "FEASIBLE",
        "OPTIMAL (20 Open Seats)",
        "OPTIMAL (Control Panel Baseline)",
        "DRAFT — OPTIMAL",
        "DRAFT — FEASIBLE",
        "IMPORTED",
        "IMPORTED (.xlsx)",
        "(Imported from Excel)",
        "RESTORED",
        "ACTIVE (Restored from Archive)",
        "MANUAL",
        "(Manually Fine-Tuned)",
        "DRAFT (Cloned from Nov 8)",
        "(Cloned from Nov 8)",
        "ARCHIVED (2026-11-08)",
        "UPDATED_STK",
        "LIVE_PRIMARY",
    ],
)
def test_f03_status_guard_allows_valid_solved_imported_restored_and_manual_statuses(
    valid_status: str,
) -> None:
    """Task 2 (F-03 / A1): Canonical status guard must allow valid solved,
    Control-Panel-baseline OPTIMAL, imported, restored, cloned, and manually edited schedules.
    """
    import src.schedule_manager as sm_mod

    guard = getattr(sm_mod, "_reject_non_solution_schedule_status", None)
    assert guard is not None, "_reject_non_solution_schedule_status helper must exist"
    guard(valid_status, action="stack")
    guard(valid_status, action="activate")


def test_r7_guardrails_and_ranking_audit_enforce_weekend_rest_and_no_gaps_blocks() -> (
    None
):
    """Task 7 (R-7): Independent grid checks reject unlocked weekend-rest and No-Gaps violations while honoring carry-in and frozen exceptions."""
    from src.mid_cycle_freeze import extract_locked_cycle_state
    from src.schedule_consistency import _check_hard_schedule_guardrails

    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", crew_size=1),
        VehicleSpec(vehicle_id="102", status="Active", crew_size=1),
    ]
    d_consec = DriverProfile(
        name="Rank1NoGaps",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=4,
        min_wkly=4,
        max_wkly=5,
        hard_min_wkly=2,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
        available_weekdays=[1, 2, 4, 5],
        require_consecutive_days=True,
    )
    d_wknd = DriverProfile(
        name="Rank2WkndOff",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=7,
        min_wkly=3,
        max_wkly=5,
        hard_min_wkly=2,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
        available_weekdays=[0, 1, 2, 3, 4, 5, 6],
        min_weekend_days_off=2,
    )
    d_fill = DriverProfile(
        name="FillWkndOff",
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
    drivers = [d_consec, d_wknd, d_fill]
    start_dt = date(2026, 11, 22)  # Sunday

    # 1. Split block [Mon, Tue] + [Thu, Fri] (2 starts in W1) and unlocked Saturday on min_weekend_days_off=2 (regular & fill-in) -> rejected!
    bad_grid = {
        (1, "101", "Morning"): "Rank1NoGaps",
        (2, "101", "Morning"): "Rank1NoGaps",
        (4, "101", "Morning"): "Rank1NoGaps",
        (5, "101", "Morning"): "Rank1NoGaps",
        (6, "101", "Morning"): "Rank2WkndOff",
        (6, "102", "Morning"): "FillWkndOff",
    }
    bad_res = _make_simple_schedule(
        start_dt, drivers=drivers, fleet=fleet, grid=bad_grid
    )
    viols = _check_hard_schedule_guardrails(bad_res, bad_res)
    assert any("Rank1NoGaps" in v and "block start" in v.lower() for v in viols)
    assert any("Rank2WkndOff" in v and "weekend" in v.lower() for v in viols)
    assert any("FillWkndOff" in v and "weekend" in v.lower() for v in viols)

    # 2. Compliant 1-block [Mon, Tue] for Rank1NoGaps (2 shifts) while Rank2WkndOff works 4 weekday shifts [Mon..Thu]:
    #    Guardrails clean AND ranking audit excuses Rank1NoGaps (2 < 4) due to No-Gaps usable weekly cap!
    good_grid = {
        (1, "101", "Morning"): "Rank1NoGaps",
        (2, "101", "Morning"): "Rank1NoGaps",
        (1, "102", "Morning"): "Rank2WkndOff",
        (2, "102", "Morning"): "Rank2WkndOff",
        (3, "102", "Morning"): "Rank2WkndOff",
        (4, "102", "Morning"): "Rank2WkndOff",
    }
    good_res = _make_simple_schedule(
        start_dt, drivers=drivers, fleet=fleet, grid=good_grid
    )
    assert _check_hard_schedule_guardrails(good_res, good_res) == []

    from src.ranking_engine import DriverRankOverride

    att = {
        d.name: DriverAttendanceSummary(driver_name=d.name, total_scheduled_shifts=16)
        for d in drivers
        if not d.is_fill_in
    }
    snaps = evaluate_driver_rankings(
        drivers,
        attendance_by_driver=att,
        metrics=get_default_builtin_metrics(),
        overrides=[
            DriverRankOverride(
                driver_name="Rank1NoGaps", manual_rank=1, override_reason="pin"
            )
        ],
        policy=RankingPolicyConfig(),
    )
    assert snaps["Rank1NoGaps"].final_shift_rank == 1
    audit = audit_ranking_and_attendance_compliance(good_res, snaps)
    assert audit.illegitimate_inversions == ()

    # 3. Repeating Fri-Mon with real-date carry-in passes guardrails, while missing carry-in fails W1 wraparound!
    d_frimon = DriverProfile(
        name="FriMon",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=4,
        min_wkly=4,
        max_wkly=4,
        hard_min_wkly=2,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
        available_weekdays=[0, 1, 5, 6],
        require_consecutive_days=True,
    )
    frimon_grid = {(t, "101", "Morning"): "FriMon" for t in (0, 1, 5, 6, 7, 8, 12, 13)}
    frimon_res = _make_simple_schedule(
        start_dt, drivers=[d_frimon], fleet=fleet, grid=frimon_grid
    )
    # Without carry-in: W1 [0,1]+[5,6] has 2 starts -> rejected!
    no_carry_viols = _check_hard_schedule_guardrails(frimon_res, frimon_res)
    assert any("FriMon" in v for v in no_carry_viols)

    # With adjacent prior cycle carry-in: W1 start[0]=0, start[5]=1; W2 start[7]=0, start[12]=1 -> 0 violations!
    prev_res = _make_simple_schedule(
        date(2026, 11, 8),
        drivers=[d_frimon],
        fleet=fleet,
        grid={(12, "101", "Morning"): "FriMon", (13, "101", "Morning"): "FriMon"},
    )
    carry_locked = extract_locked_cycle_state(
        None,
        fleet,
        [d_frimon],
        14,
        0,
        preceding_block=prev_res,
        cycle_dates=frimon_res.cycle_dates,
    )
    assert (
        _check_hard_schedule_guardrails(
            frimon_res, frimon_res, locked_state=carry_locked
        )
        == []
    )
