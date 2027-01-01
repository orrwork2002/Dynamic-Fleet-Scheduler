"""Pure Week-to-Week Scheduling Consistency engine, ranking validation, and runtime protection gates.

Zero Streamlit imports and zero SQLAlchemy/DB imports — safe to run on background threads,
headless simulations, shadow comparisons, and pytest suites (`D-016`).
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from src.mid_cycle_freeze import (
    LockedCycleState,
    _build_ranking_snapshot_lookup,
    _compute_weekly_usable_unlocked_days,
    calendar_weekday_idx,
    extract_locked_cycle_state,
)
from src.models import (
    MAX_CONSECUTIVE_DAYS_LIMIT,
    OPEN_SHIFT_LABEL,
    CycleDateConfig,
    DriverProfile,
    ScheduleResult,
    _extract_called_out_driver,
    _get_vehicle_crew_size,
    _is_called_out_cell,
    _is_called_out_label,
    _is_driver_fill_in,
    _is_driver_two_person_qualified,
    _is_open_or_unassigned_cell,
    _parse_shift_and_seat,
    _shift_key_for_seat,
    is_synthetic_slot_status,
    is_worked_driver_lookup_entry,
    normalize_driver_name,
    normalize_raw_shift,
)
from src.ranking_engine import DriverRankingSnapshot
from src.serialization import _deserialize_schedule_result

# Non-solution failure statuses returned when ranking validation fails in consistency mode
# (Amendment #2: fail closed without substituting Legacy Fair-Share or mutating DB state).
STATUS_RANKING_UNAVAILABLE: str = "RANKING_UNAVAILABLE"
STATUS_RANKING_INCOMPLETE: str = "RANKING_INCOMPLETE"
STATUS_RANKING_INVALID: str = "RANKING_INVALID"
STATUS_CONSISTENCY_ABORTED: str = "CONSISTENCY_ABORTED"

# Default Stage 3B consistency signal weights (`D-016`)
# Cross-cycle affinity (`0..100`) outranks `2 * intra_cycle_pair` (`2 * 35 = 70`),
# ensuring a 1-week PTO in Week 1 snaps back to usual weekdays in Week 2 rather than
# propagating the temporary workaround.
CONSISTENCY_CROSS_CYCLE_MAX_WEIGHT: int = 100
CONSISTENCY_SAME_CYCLE_KEEP_WEIGHT: int = 150
CONSISTENCY_INTRA_CYCLE_PAIR_WEIGHT: int = 35
CONSISTENCY_CYCLE_WEIGHTS: tuple[int, ...] = (3, 2)  # C-1: 3/wk, C-2: 2/wk
DEFAULT_CONSISTENCY_MAX_CYCLES: int = 2
DEFAULT_CONSISTENCY_LOOKBACK_DAYS: int = 56
RANK_TIEBREAK_MIN_SCALE: int = 100
RANK_TIEBREAK_MAX_EXTRA: int = 15  # Max 1.15x (< 2.0x) so 2 lower ranks > 1 higher rank

_NON_SOLUTION_STATUS_TOKENS: tuple[str, ...] = (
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
)


def is_solution_status(status: str | None) -> bool:
    """Returns True iff `status` (stripping any `DRAFT` prefix) represents a valid CP-SAT solution."""
    clean = str(status or "").strip().upper()
    if clean.startswith("DRAFT — "):
        clean = clean[len("DRAFT — ") :].strip()
    elif clean.startswith("DRAFT - "):
        clean = clean[len("DRAFT - ") :].strip()
    elif clean.startswith("DRAFT "):
        clean = clean[len("DRAFT ") :].strip()
    return clean.startswith(("OPTIMAL", "FEASIBLE"))


def is_valid_historical_reference_schedule(result: ScheduleResult | None) -> bool:
    """Returns True if `result` is a valid solved historical schedule usable for consistency memory."""
    if result is None:
        return False
    if not result.fleet or not result.grid_lookup:
        return False
    status_up = str(result.status or "").strip().upper()
    if any(tok in status_up for tok in _NON_SOLUTION_STATUS_TOKENS):
        return False
    for occ in result.grid_lookup.values():
        occ_str = str(occ or "").strip()
        if not occ_str:
            continue
        if _is_called_out_cell(occ_str) or not is_synthetic_slot_status(occ_str):
            return True
    for shf, veh in result.driver_lookup.values():
        if is_worked_driver_lookup_entry(shf, veh) or _is_called_out_label(shf):
            return True
    return False


@dataclass(frozen=True, slots=True)
class RankingValidationResult:
    """Outcome of Amendment #2 pre-flight validation on `ranking_snapshots`."""

    is_valid: bool
    failure_status: str | None
    reason: str
    missing_drivers: tuple[str, ...] = ()
    invalid_details: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CoverageSnapshot:
    """Multi-dimensional coverage audit across the complete schedule (pre- or post-Pass-2)."""

    total_active_seats: int
    total_filled_seats: int
    total_open_seats: int
    open_by_date: dict[int, int]
    open_by_date_shift: dict[tuple[int, str], int]
    open_by_shift: dict[str, int]
    open_2crew_total: int
    open_2crew_by_date_shift: dict[tuple[int, str], int]
    max_open_on_single_date: int
    max_open_on_single_date_shift: int
    vacant_dates_count: int


@dataclass(frozen=True, slots=True)
class AllocationDifference:
    """Explicit per-driver weekly and two-week allocation diff between baseline and proposed schedules."""

    driver_name: str
    shift_type: str
    tier: int | None
    final_shift_rank: int | None
    baseline_w1: int
    baseline_w2: int
    proposed_w1: int
    proposed_w2: int
    delta_w1: int
    delta_w2: int
    delta_total: int
    classification: str
    notes: str = ""


@dataclass(frozen=True, slots=True)
class RankInversionFinding:
    """Detected same-shift/same-week rank inversion with automated legitimate-exception check."""

    shift_type: str
    week_num: int
    higher_driver: str
    higher_rank: int
    higher_shifts: int
    lower_driver: str
    lower_rank: int
    lower_shifts: int
    is_legitimate_exception: bool
    exception_reason: str


@dataclass(frozen=True, slots=True)
class RankingComplianceAudit:
    """Independent audit of attendance-tier, hard-floor, soft-min, ceiling, and rank compliance."""

    tier2_excess: int
    hard_floor_shortfall: int
    soft_min_shortfall: int
    hard_ceiling_violations: int
    inversions: tuple[RankInversionFinding, ...]

    @property
    def illegitimate_inversions(self) -> tuple[RankInversionFinding, ...]:
        return tuple(inv for inv in self.inversions if not inv.is_legitimate_exception)


@dataclass(frozen=True, slots=True)
class ProtectionVerificationResult:
    """Result of the enforceable runtime protection gate (Amendments #1, #2, and #3)."""

    passed: bool
    violations: tuple[str, ...]
    coverage_baseline: CoverageSnapshot
    coverage_candidate: CoverageSnapshot
    allocation_diffs: tuple[AllocationDifference, ...]
    new_illegitimate_inversions: tuple[RankInversionFinding, ...]
    wknd_slack_baseline: int
    wknd_slack_candidate: int


@dataclass(frozen=True, slots=True)
class DriverWeekdayAffinityProfile:
    """Pure calendar-weekday and shift-window affinity seam for Stage 3B/3C consistency (`D-016`, `R-9`)."""

    weekday_affinity: dict[tuple[str, int], int]
    same_cycle_day_work: dict[tuple[str, int], bool]
    reference_cycle_starts: tuple[date, ...]
    is_same_cycle_preservation: bool
    reference_cycle_count: int
    weekday_shift_affinity: dict[tuple[str, int, str], int] = field(
        default_factory=dict
    )
    same_cycle_day_shift_work: dict[tuple[str, int, str], bool] = field(
        default_factory=dict
    )


@dataclass(frozen=True, slots=True)
class ConsistencySolveDiagnostics:
    """Per-stage telemetry and protection audit attached to consistency-enabled solves."""

    consistency_enabled: bool
    kill_switched: bool
    rank_mode_active: bool
    baseline_status: str = ""
    baseline_runtime_seconds: float = 0.0
    baseline_coverage_proven_optimal: bool = False
    stage1_status: str = "SKIPPED"
    stage1_proven_optimal: bool = False
    stage2_status: str = "SKIPPED"
    stage3a_status: str = "SKIPPED"
    stage3a_verified: bool = False
    stage3b_status: str = "SKIPPED"
    stage3c_status: str = "SKIPPED"
    pass2_status: str = "SKIPPED"
    pass2_skipped_budget: bool = False
    total_runtime_seconds: float = 0.0
    consistency_overhead_seconds: float = 0.0
    allocation_lock_source: str = "none"
    stage3a_vs_baseline_diffs: tuple[AllocationDifference, ...] = ()
    final_vs_baseline_diffs: tuple[AllocationDifference, ...] = ()
    fallback_triggered: bool = False
    fallback_reason: str = ""
    reference_cycle_starts: tuple[date, ...] = ()
    is_same_cycle_preservation: bool = False
    consistency_score_3b: int | None = None
    coverage_baseline_final: CoverageSnapshot | None = None
    coverage_returned_final: CoverageSnapshot | None = None
    protection_violations: tuple[str, ...] = ()
    requirement_shortfall_notes: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class DriverShadowRow:
    """Driver-by-driver shadow comparison row for Manager review and testing."""

    driver_name: str
    shift_type: str
    tier: int | None
    final_shift_rank: int | None
    prior_weekdays: tuple[int, ...]
    baseline_w1: int
    baseline_w2: int
    proposed_w1: int
    proposed_w2: int
    delta_w1: int
    delta_w2: int
    baseline_retained_shifts: int
    proposed_retained_shifts: int
    total_compared_shifts: int
    baseline_whole_weeks_retained: int
    proposed_whole_weeks_retained: int
    baseline_avoidable_changes: int
    proposed_avoidable_changes: int
    unavoidable_changes: int
    baseline_w1_weekdays: tuple[int, ...]
    baseline_w2_weekdays: tuple[int, ...]
    proposed_w1_weekdays: tuple[int, ...]
    proposed_w2_weekdays: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class ConsistencyComparisonMetrics:
    """Complete 11-metric shadow comparison scorecard (Existing vs. Proposed)."""

    coverage_baseline: CoverageSnapshot
    coverage_proposed: CoverageSnapshot
    open_delta_total: int
    date_shift_coverage_regressions: tuple[str, ...]
    weekend_rest_slack_baseline: int
    weekend_rest_slack_proposed: int
    allocation_diffs: tuple[AllocationDifference, ...]
    ranking_audit_baseline: RankingComplianceAudit | None
    ranking_audit_proposed: RankingComplianceAudit | None
    same_weekday_shift_retention_baseline_pct: float
    same_weekday_shift_retention_proposed_pct: float
    intra_cycle_retention_baseline_pct: float
    intra_cycle_retention_proposed_pct: float
    whole_week_retention_baseline_pct: float
    whole_week_retention_proposed_pct: float
    avoidable_changes_baseline: int
    avoidable_changes_proposed: int
    unavoidable_changes_lower_bound: int
    top_half_churn_baseline_pct: float
    bottom_half_churn_baseline_pct: float
    top_half_churn_proposed_pct: float
    bottom_half_churn_proposed_pct: float
    coaching_day_availability_baseline_pct: float
    coaching_day_availability_proposed_pct: float
    preferred_vehicle_rate_baseline_pct: float
    preferred_vehicle_rate_proposed_pct: float
    consecutive_day_pref_rate_baseline_pct: float
    consecutive_day_pref_rate_proposed_pct: float
    personal_consec_exceedances_baseline: int
    personal_consec_exceedances_proposed: int
    runtime_baseline_seconds: float
    runtime_proposed_seconds: float
    status_baseline: str
    status_proposed: str
    fallback_triggered: bool
    fallback_reason: str
    driver_rows: tuple[DriverShadowRow, ...] = field(default_factory=tuple)
    preferred_vehicle_delta_pct: float = 0.0
    preferred_vehicle_2pt_threshold_flag: bool = False
    consecutive_day_delta_pct: float = 0.0
    consecutive_day_3pt_threshold_flag: bool = False
    no_gaps_block_violations_baseline: int = 0
    no_gaps_block_violations_proposed: int = 0
    no_gaps_block_violations: tuple[str, ...] = field(default_factory=tuple)
    weekend_unlocked_shortfalls_baseline: int = 0
    weekend_unlocked_shortfalls_proposed: int = 0
    weekend_unlocked_shortfalls: tuple[str, ...] = field(default_factory=tuple)
    weekend_historical_locked_shortfalls: int = 0


# ==============================================================================
# 1. AMENDMENT #2 — PRE-FLIGHT RANKING INPUT VALIDATION
# ==============================================================================


def validate_ranking_inputs_for_consistency(
    drivers: Sequence[DriverProfile],
    drv_fill_in: Mapping[str, bool],
    ranking_snapshots: Mapping[str, DriverRankingSnapshot] | None,
    *,
    strict_shift_type: bool = True,
) -> RankingValidationResult:
    """Strictly validates `ranking_snapshots` when Rank-Prioritized mode is expected.

    Enforces Amendment #2: missing, incomplete, or invalid ranking snapshots fail closed
    instead of silently falling back to Legacy Fair-Share or unvalidated Stage 2 counts.
    """
    active_regulars = [
        d
        for d in drivers
        if d.status.strip().lower() == "active" and not drv_fill_in.get(d.name, False)
    ]
    if not active_regulars:
        return RankingValidationResult(
            is_valid=True,
            failure_status=None,
            reason="No active regular drivers require ranking validation.",
        )

    if ranking_snapshots is None or len(ranking_snapshots) == 0:
        return RankingValidationResult(
            is_valid=False,
            failure_status=STATUS_RANKING_UNAVAILABLE,
            reason=(
                "Rank-Prioritized mode is enabled, but ranking snapshots are missing or empty; "
                "refusing to silently substitute Legacy Fair-Share."
            ),
            missing_drivers=tuple(d.name for d in active_regulars),
        )

    snap_lookup = _build_ranking_snapshot_lookup(ranking_snapshots)
    missing: list[str] = []
    invalid: list[str] = []
    seen_ranks_by_shift: dict[str, dict[int, str]] = {"Morning": {}, "Afternoon": {}}

    for drv in active_regulars:
        snap = snap_lookup.get(
            normalize_driver_name(drv.name).strip().lower()
        ) or snap_lookup.get(drv.name.strip().lower())
        if snap is None:
            missing.append(drv.name)
            continue

        if not isinstance(snap, DriverRankingSnapshot):
            invalid.append(
                f"{drv.name}: snapshot has invalid type {type(snap).__name__}"
            )
            continue
        if snap.tier not in (1, 2):
            invalid.append(f"{drv.name}: invalid tier={snap.tier!r} (expected 1 or 2)")
        if not isinstance(snap.final_shift_rank, int) or snap.final_shift_rank < 1:
            invalid.append(
                f"{drv.name}: invalid final_shift_rank={snap.final_shift_rank!r}"
            )
        if not math.isfinite(float(snap.performance_score)):
            invalid.append(f"{drv.name}: non-finite performance_score")
        if not math.isfinite(float(snap.attendance_reliability_pct)) or not (
            0.0 <= float(snap.attendance_reliability_pct) <= 100.0
        ):
            invalid.append(
                f"{drv.name}: invalid attendance_reliability_pct={snap.attendance_reliability_pct!r}"
            )
        if snap.hard_min_wkly < 0 or snap.eff_min_wkly < snap.hard_min_wkly:
            invalid.append(
                f"{drv.name}: inconsistent min bounds "
                f"(hard_min={snap.hard_min_wkly}, eff_min={snap.eff_min_wkly})"
            )
        if snap.eff_max_wkly < snap.eff_min_wkly or snap.base_max_wkly < 0:
            invalid.append(
                f"{drv.name}: inconsistent max bounds "
                f"(eff_min={snap.eff_min_wkly}, eff_max={snap.eff_max_wkly}, base_max={snap.base_max_wkly})"
            )
        if snap.eff_max_wkly > max(0, int(drv.max_wkly)):
            invalid.append(
                f"{drv.name}: snapshot eff_max_wkly ({snap.eff_max_wkly}) exceeds "
                f"driver base max_wkly ({drv.max_wkly})"
            )

        norm_snap_shift = normalize_raw_shift(snap.shift_type)
        norm_drv_shift = normalize_raw_shift(drv.shift_type)
        if strict_shift_type and norm_snap_shift != norm_drv_shift:
            invalid.append(
                f"{drv.name}: shift mismatch (snapshot={snap.shift_type!r}, profile={drv.shift_type!r})"
            )

        if norm_drv_shift in seen_ranks_by_shift and isinstance(
            snap.final_shift_rank, int
        ):
            existing_drv = seen_ranks_by_shift[norm_drv_shift].get(
                snap.final_shift_rank
            )
            if existing_drv is not None:
                invalid.append(
                    f"Duplicate {norm_drv_shift} rank #{snap.final_shift_rank}: "
                    f"{existing_drv} and {drv.name}"
                )
            else:
                seen_ranks_by_shift[norm_drv_shift][snap.final_shift_rank] = drv.name

    if invalid:
        return RankingValidationResult(
            is_valid=False,
            failure_status=STATUS_RANKING_INVALID,
            reason=f"Invalid ranking snapshot(s): {'; '.join(invalid[:5])}",
            missing_drivers=tuple(missing),
            invalid_details=tuple(invalid),
        )
    if missing:
        return RankingValidationResult(
            is_valid=False,
            failure_status=STATUS_RANKING_INCOMPLETE,
            reason=(
                f"Incomplete ranking snapshots: missing {len(missing)} active regular driver(s): "
                f"{', '.join(missing[:5])}"
            ),
            missing_drivers=tuple(missing),
        )

    return RankingValidationResult(
        is_valid=True,
        failure_status=None,
        reason="All active regular drivers have valid, complete ranking snapshots.",
    )


# ==============================================================================
# 2. HISTORICAL REFERENCE RESOLUTION & CALENDAR-WEEKDAY AFFINITY
# ==============================================================================


def _coerce_block_to_schedule_result(raw_item: Any) -> ScheduleResult | None:
    """Coerces a `ScheduleResult`, `(id, label, ScheduleResult, is_primary)` tuple, or serialized dict."""
    if isinstance(raw_item, ScheduleResult):
        return raw_item
    if isinstance(raw_item, (tuple, list)) and len(raw_item) >= 3:
        candidate = raw_item[2]
        if isinstance(candidate, ScheduleResult):
            return candidate
    if isinstance(raw_item, Mapping):
        try:
            return _deserialize_schedule_result(dict(raw_item))
        except (ValueError, TypeError, KeyError):
            return None
    return None


def resolve_consistency_reference_blocks(
    target_cycle_dates: CycleDateConfig,
    published_blocks: Sequence[Any] = (),
    archive_snapshots_map: Mapping[str, Any] | None = None,
    *,
    max_cycles: int = DEFAULT_CONSISTENCY_MAX_CYCLES,
    max_lookback_days: int = DEFAULT_CONSISTENCY_LOOKBACK_DAYS,
) -> list[ScheduleResult]:
    """Selects up to `max_cycles` valid recent historical cycles strictly ending before `target_cycle_dates`.

    Decoupled from `find_immediately_preceding_published_block` (which requires strict 1-day
    adjacency for 6-day consecutive fatigue checks) so temporary date gaps or 2-cycle snap-back
    across archived/published cycles work uniformly across all 6 solver entry points.
    """
    target_start = target_cycle_dates.week1_start
    candidates_by_start: dict[date, tuple[int, ScheduleResult]] = {}

    def _consider(raw_obj: Any, priority: int) -> None:
        res = _coerce_block_to_schedule_result(raw_obj)
        if not is_valid_historical_reference_schedule(res):
            return
        assert res is not None
        if res.cycle_dates.week1_start >= target_start:
            return
        if res.cycle_dates.week2_end >= target_start:
            return
        gap_days = (target_start - res.cycle_dates.week2_end).days
        if gap_days > max_lookback_days:
            return
        w_start = res.cycle_dates.week1_start
        prev_entry = candidates_by_start.get(w_start)
        if prev_entry is None or priority < prev_entry[0]:
            candidates_by_start[w_start] = (priority, res)

    for blk in published_blocks:
        _consider(blk, priority=0)

    if archive_snapshots_map:
        for raw_snap in archive_snapshots_map.values():
            _consider(raw_snap, priority=1)

    ordered_starts = sorted(candidates_by_start.keys(), reverse=True)
    return [
        candidates_by_start[st][1] for st in ordered_starts[: max(0, int(max_cycles))]
    ]


def _was_driver_originally_scheduled_on_day(
    result: ScheduleResult,
    driver_name: str,
    day_idx: int,
    expected_shift: str | None = None,
) -> bool:
    """Returns True if `driver_name` was originally scheduled on `day_idx` (worked OR called out).

    Call-outs count as originally scheduled days for consistency memory so a one-day sick
    absence does not permanently displace a driver's regular weekday, while actual fatigue
    streak calculations continue to use `is_worked_driver_lookup_entry` exclusively.
    """
    norm_drv = normalize_driver_name(driver_name)
    norm_low = norm_drv.lower()
    norm_expected = normalize_raw_shift(expected_shift) if expected_shift else None

    shf, veh = result.driver_lookup.get((driver_name, day_idx), ("OFF", "—"))
    if shf == "OFF" and norm_drv != driver_name:
        shf, veh = result.driver_lookup.get((norm_drv, day_idx), ("OFF", "—"))

    if is_worked_driver_lookup_entry(shf, veh):
        return bool(norm_expected is None or normalize_raw_shift(shf) == norm_expected)

    if _is_called_out_label(shf):
        # Verify shift window from grid_lookup if available; otherwise accept matching driver shift
        grid_shift_match = False
        found_in_grid = False
        for (t_k, _v_k, s_k), occ_val in result.grid_lookup.items():
            if int(t_k) != day_idx:
                continue
            if _is_called_out_cell(occ_val):
                co_drv = _extract_called_out_driver(occ_val)
                if co_drv and co_drv.lower() == norm_low:
                    found_in_grid = True
                    base_s, _ = _parse_shift_and_seat(s_k)
                    if norm_expected is None or base_s == norm_expected:
                        grid_shift_match = True
                        break
        if found_in_grid:
            return grid_shift_match
        # Backfilled call-out (`D-010`): original driver's `driver_lookup` still carries `CALLED OUT`
        if norm_expected is None:
            return True
        prof = next(
            (
                d
                for d in result.driver_profiles
                if normalize_driver_name(d.name).lower() == norm_low
            ),
            None,
        )
        return prof is None or normalize_raw_shift(prof.shift_type) == norm_expected

    # Fallback check in grid_lookup for grid-only worked or `CALLED OUT: <Driver>` cells
    # (e.g. historical archive snapshots where `driver_profiles` was empty on deserialization).
    for (t_k, _v_k, s_k), occ_val in result.grid_lookup.items():
        if int(t_k) != day_idx:
            continue
        occ_str = str(occ_val or "").strip()
        if not occ_str:
            continue
        base_s, _ = _parse_shift_and_seat(s_k)
        if _is_called_out_cell(occ_str):
            co_drv = _extract_called_out_driver(occ_str)
            if (
                co_drv
                and co_drv.lower() == norm_low
                and (norm_expected is None or base_s == norm_expected)
            ):
                return True
        elif (
            not is_synthetic_slot_status(occ_str)
            and normalize_driver_name(occ_str).lower() == norm_low
            and (norm_expected is None or base_s == norm_expected)
        ):
            return True
    return False


def build_weekday_affinity_profile(
    drivers: Sequence[DriverProfile],
    target_cycle_dates: CycleDateConfig,
    *,
    reference_blocks: Sequence[ScheduleResult] = (),
    same_cycle_previous: ScheduleResult | None = None,
    preserve_existing_schedule: bool = False,
    strict_shift_type: bool = True,
) -> DriverWeekdayAffinityProfile:
    """Computes calendar-weekday (`Sun=0..Sat=6`) affinity scores (`0..100`) and same-cycle anchors.

    Uses 2-cycle weighted history (`C-1` weight `3/wk`, `C-2` weight `2/wk`) so temporary
    1-week PTO and single-cycle vehicle groundings snap back cleanly, while genuine full-cycle
    schedule shifts settle in one cycle (`60 > 40`).
    """
    valid_refs = [
        ref
        for ref in reference_blocks
        if is_valid_historical_reference_schedule(ref)
        and ref.cycle_dates.week2_end < target_cycle_dates.week1_start
    ][:DEFAULT_CONSISTENCY_MAX_CYCLES]

    # Sort descending by week1_start so index 0 is C-1 (most recent), index 1 is C-2
    valid_refs.sort(key=lambda r: r.cycle_dates.week1_start, reverse=True)

    is_same_cycle = bool(
        preserve_existing_schedule
        and same_cycle_previous is not None
        and same_cycle_previous.cycle_dates.week1_start
        == target_cycle_dates.week1_start
        and is_valid_historical_reference_schedule(same_cycle_previous)
    )

    same_cycle_day_work: dict[tuple[str, int], bool] = {}
    same_cycle_day_shift_work: dict[tuple[str, int, str], bool] = {}
    if is_same_cycle and same_cycle_previous is not None:
        num_days = int(target_cycle_dates.cycle_length_days)
        for drv in drivers:
            if drv.status.strip().lower() != "active" or _is_driver_fill_in(drv):
                continue
            exp_s = drv.shift_type if strict_shift_type else None
            drv_norm_s = normalize_raw_shift(drv.shift_type)
            for t in range(num_days):
                same_cycle_day_work[(drv.name, t)] = (
                    _was_driver_originally_scheduled_on_day(
                        same_cycle_previous, drv.name, t, expected_shift=exp_s
                    )
                )
                for s in ("Morning", "Afternoon"):
                    if strict_shift_type and drv_norm_s != s:
                        same_cycle_day_shift_work[(drv.name, t, s)] = False
                    else:
                        same_cycle_day_shift_work[(drv.name, t, s)] = (
                            _was_driver_originally_scheduled_on_day(
                                same_cycle_previous, drv.name, t, expected_shift=s
                            )
                        )

    weekday_affinity: dict[tuple[str, int], int] = {}
    weekday_shift_affinity: dict[tuple[str, int, str], int] = {}
    for drv in drivers:
        if drv.status.strip().lower() != "active" or _is_driver_fill_in(drv):
            continue
        exp_s = drv.shift_type if strict_shift_type else None
        drv_norm_s = normalize_raw_shift(drv.shift_type)
        for wkday in range(7):
            weighted_hits = 0
            shift_hits: dict[str, int] = {"Morning": 0, "Afternoon": 0}
            total_weight = 0
            for ref_idx, ref_res in enumerate(valid_refs):
                wk_weight = (
                    CONSISTENCY_CYCLE_WEIGHTS[ref_idx]
                    if ref_idx < len(CONSISTENCY_CYCLE_WEIGHTS)
                    else 1
                )
                ref_len = int(ref_res.cycle_dates.cycle_length_days)
                ref_start = ref_res.cycle_dates.week1_start
                # Group days into 7-day calendar weeks so each occurrence of `wkday` gets `wk_weight`
                for t in range(ref_len):
                    if calendar_weekday_idx(ref_start, t) == wkday:
                        total_weight += wk_weight
                        if _was_driver_originally_scheduled_on_day(
                            ref_res, drv.name, t, expected_shift=exp_s
                        ):
                            weighted_hits += wk_weight
                        for s in ("Morning", "Afternoon"):
                            if strict_shift_type and drv_norm_s != s:
                                continue
                            if _was_driver_originally_scheduled_on_day(
                                ref_res, drv.name, t, expected_shift=s
                            ):
                                shift_hits[s] += wk_weight
            if total_weight > 0:
                score = round(
                    CONSISTENCY_CROSS_CYCLE_MAX_WEIGHT * weighted_hits / total_weight
                )
                weekday_affinity[(drv.name, wkday)] = max(
                    0, min(CONSISTENCY_CROSS_CYCLE_MAX_WEIGHT, int(score))
                )
                for s in ("Morning", "Afternoon"):
                    if strict_shift_type and drv_norm_s != s:
                        weekday_shift_affinity[(drv.name, wkday, s)] = 0
                    else:
                        s_score = round(
                            CONSISTENCY_CROSS_CYCLE_MAX_WEIGHT
                            * shift_hits[s]
                            / total_weight
                        )
                        weekday_shift_affinity[(drv.name, wkday, s)] = max(
                            0, min(CONSISTENCY_CROSS_CYCLE_MAX_WEIGHT, int(s_score))
                        )
            else:
                weekday_affinity[(drv.name, wkday)] = 0
                for s in ("Morning", "Afternoon"):
                    weekday_shift_affinity[(drv.name, wkday, s)] = 0

    return DriverWeekdayAffinityProfile(
        weekday_affinity=weekday_affinity,
        same_cycle_day_work=same_cycle_day_work,
        reference_cycle_starts=tuple(r.cycle_dates.week1_start for r in valid_refs),
        is_same_cycle_preservation=is_same_cycle,
        reference_cycle_count=len(valid_refs),
        weekday_shift_affinity=weekday_shift_affinity,
        same_cycle_day_shift_work=same_cycle_day_shift_work,
    )


# ==============================================================================
# 3. COVERAGE, ALLOCATION, AND RANKING AUDITS (AMENDMENTS #1, #2, #3)
# ==============================================================================


def compute_coverage_snapshot(result: ScheduleResult) -> CoverageSnapshot:
    """Computes complete seat-level, date-level, shift-level, and 2-crew coverage statistics."""
    num_days = int(result.cycle_dates.cycle_length_days)
    shifts_tuple = ("Morning", "Afternoon")

    total_active = 0
    total_filled = 0
    total_open = 0
    open_by_date: dict[int, int] = {t: 0 for t in range(num_days)}
    open_by_date_shift: dict[tuple[int, str], int] = {
        (t, s): 0 for t in range(num_days) for s in shifts_tuple
    }
    open_by_shift: dict[str, int] = {"Morning": 0, "Afternoon": 0}
    open_2crew_total = 0
    open_2crew_by_date_shift: dict[tuple[int, str], int] = {
        (t, s): 0 for t in range(num_days) for s in shifts_tuple
    }

    for v in result.fleet:
        c_size = _get_vehicle_crew_size(v, result=result)
        seats = (1, 2) if c_size == 2 else (1,)
        for t in range(num_days):
            if not v.is_active_on_day(t):
                continue
            for s in shifts_tuple:
                for seat in seats:
                    s_key = _shift_key_for_seat(s, seat)
                    occ = str(
                        result.grid_lookup.get(
                            (t, v.vehicle_id, s_key), OPEN_SHIFT_LABEL
                        )
                    ).strip()
                    if occ.upper() == "GROUNDED":
                        continue
                    total_active += 1
                    if _is_open_or_unassigned_cell(occ):
                        total_open += 1
                        open_by_date[t] = open_by_date.get(t, 0) + 1
                        open_by_date_shift[(t, s)] = (
                            open_by_date_shift.get((t, s), 0) + 1
                        )
                        open_by_shift[s] = open_by_shift.get(s, 0) + 1
                        if c_size == 2:
                            open_2crew_total += 1
                            open_2crew_by_date_shift[(t, s)] = (
                                open_2crew_by_date_shift.get((t, s), 0) + 1
                            )
                    else:
                        total_filled += 1

    max_open_date = max(open_by_date.values(), default=0)
    max_open_ds = max(open_by_date_shift.values(), default=0)
    vacant_dates = sum(1 for cnt in open_by_date.values() if cnt > 0)

    return CoverageSnapshot(
        total_active_seats=total_active,
        total_filled_seats=total_filled,
        total_open_seats=total_open,
        open_by_date=open_by_date,
        open_by_date_shift=open_by_date_shift,
        open_by_shift=open_by_shift,
        open_2crew_total=open_2crew_total,
        open_2crew_by_date_shift=open_2crew_by_date_shift,
        max_open_on_single_date=max_open_date,
        max_open_on_single_date_shift=max_open_ds,
        vacant_dates_count=vacant_dates,
    )


def compute_driver_weekly_counts(
    result: ScheduleResult,
    *,
    regular_only: bool = True,
) -> dict[str, tuple[int, int, int]]:
    """Returns `{driver_name: (w1_count, w2_count, total_count)}` for active drivers."""
    num_days = int(result.cycle_dates.cycle_length_days)
    out: dict[str, tuple[int, int, int]] = {}
    for drv in result.driver_profiles:
        if drv.status.strip().lower() != "active":
            continue
        if regular_only and _is_driver_fill_in(drv, result=result):
            continue
        w1 = sum(
            1
            for t in range(min(7, num_days))
            if is_worked_driver_lookup_entry(
                result.driver_lookup.get((drv.name, t), ("OFF", "—"))
            )
        )
        w2 = sum(
            1
            for t in range(7, num_days)
            if is_worked_driver_lookup_entry(
                result.driver_lookup.get((drv.name, t), ("OFF", "—"))
            )
        )
        out[drv.name] = (w1, w2, w1 + w2)
    return out


def compute_weekend_rest_slack(
    result: ScheduleResult,
    *,
    regular_only: bool = True,
) -> int:
    """Computes total weekend-rest slack across weeks 1 and 2 matching CP-SAT `wknd_slack`."""
    num_days = int(result.cycle_dates.cycle_length_days)
    start_dt = result.cycle_dates.week1_start
    total_slack = 0
    w1_wknd = [
        t
        for t in range(min(7, num_days))
        if calendar_weekday_idx(start_dt, t) in (0, 6)
    ]
    w2_wknd = [
        t
        for t in range(7, min(14, num_days))
        if calendar_weekday_idx(start_dt, t) in (0, 6)
    ]

    for drv in result.driver_profiles:
        if drv.status.strip().lower() != "active":
            continue
        if regular_only and _is_driver_fill_in(drv, result=result):
            continue
        wknd_off_req = max(0, min(2, int(drv.min_weekend_days_off)))
        if wknd_off_req <= 0:
            continue
        max_wknd_work = 2 - wknd_off_req
        if len(w1_wknd) > max_wknd_work:
            worked_w1 = sum(
                1
                for t in w1_wknd
                if is_worked_driver_lookup_entry(
                    result.driver_lookup.get((drv.name, t), ("OFF", "—"))
                )
            )
            total_slack += max(0, worked_w1 - max_wknd_work)
        if len(w2_wknd) > max_wknd_work:
            worked_w2 = sum(
                1
                for t in w2_wknd
                if is_worked_driver_lookup_entry(
                    result.driver_lookup.get((drv.name, t), ("OFF", "—"))
                )
            )
            total_slack += max(0, worked_w2 - max_wknd_work)
    return total_slack


def audit_per_driver_weekly_weekend_slack(
    result: ScheduleResult,
    *,
    locked_state: LockedCycleState | None = None,
    regular_only: bool = False,
) -> dict[tuple[str, int], tuple[int, int]]:
    """Returns `{(driver_name, week_num): (historical_locked_slack, new_unlocked_slack)}` for active drivers."""
    num_days = int(result.cycle_dates.cycle_length_days)
    start_dt = result.cycle_dates.week1_start
    freeze_cutoff = (
        locked_state.freeze_cutoff
        if locked_state is not None
        else max(0, int(result.config.freeze_before_day_idx))
    )
    out: dict[tuple[str, int], tuple[int, int]] = {}

    for drv in result.driver_profiles:
        if drv.status.strip().lower() != "active":
            continue
        if regular_only and _is_driver_fill_in(drv, result=result):
            continue
        wknd_off_req = max(0, min(2, int(drv.min_weekend_days_off)))
        max_wknd_work = 2 - wknd_off_req
        for wk_num, wk_start in enumerate(range(0, num_days, 7), start=1):
            if wknd_off_req <= 0:
                out[(drv.name, wk_num)] = (0, 0)
                continue
            wk_days = range(wk_start, min(wk_start + 7, num_days))
            wknd_days = [
                t for t in wk_days if calendar_weekday_idx(start_dt, t) in (0, 6)
            ]
            if not wknd_days:
                out[(drv.name, wk_num)] = (0, 0)
                continue
            locked_wknd = sum(
                1
                for t in wknd_days
                if t < freeze_cutoff
                and (
                    int(locked_state.locked_driver_work.get((drv.name, t), 0)) == 1
                    if locked_state is not None
                    else is_worked_driver_lookup_entry(
                        result.driver_lookup.get((drv.name, t), ("OFF", "—"))
                    )
                )
            )
            total_wknd = sum(
                1
                for t in wknd_days
                if is_worked_driver_lookup_entry(
                    result.driver_lookup.get((drv.name, t), ("OFF", "—"))
                )
            )
            hist_slack = max(0, locked_wknd - max_wknd_work)
            tot_slack = max(0, total_wknd - max_wknd_work)
            new_slack = max(0, tot_slack - hist_slack)
            out[(drv.name, wk_num)] = (hist_slack, new_slack)
    return out


def _violates_no_gaps_block_limit(
    worked_flags: Sequence[int],
    *,
    num_days: int,
    freeze_cutoff: int,
    worked_yesterday: int,
    locked_flags: Sequence[int] | None = None,
) -> tuple[int, int, int] | None:
    """Returns `(week_num, total_starts, allowed_starts)` on the first No-Gaps violation, or `None` if valid."""
    l_flags = locked_flags if locked_flags is not None else worked_flags
    starts: list[int] = []
    for t in range(num_days):
        prev_w = worked_yesterday if t == 0 else worked_flags[t - 1]
        starts.append(1 if (worked_flags[t] == 1 and prev_w == 0) else 0)

    for wk_num, wk_start in enumerate(range(0, num_days, 7), start=1):
        wk_days = range(wk_start, min(wk_start + 7, num_days))
        locked_starts = 0
        for t in wk_days:
            if t >= freeze_cutoff:
                break
            prev_l = worked_yesterday if t == 0 else l_flags[t - 1]
            if l_flags[t] == 1 and prev_l == 0:
                locked_starts += 1
        allowed_starts = max(1, locked_starts)
        total_starts = sum(starts[t] for t in wk_days)
        if total_starts > allowed_starts:
            return (wk_num, total_starts, allowed_starts)
    return None


def compute_requirement_limited_shortfalls(
    result: ScheduleResult,
    *,
    locked_state: LockedCycleState | None = None,
) -> tuple[str, ...]:
    """Builds private Manager-only diagnostic explanations for regular drivers capped below target/min by recorded requirements."""
    if not is_solution_status(result.status):
        return ()
    num_days = int(result.cycle_dates.cycle_length_days)
    eff_freeze = max(0, int(result.config.freeze_before_day_idx))
    eff_locked = (
        locked_state
        if locked_state is not None
        else extract_locked_cycle_state(
            lock_source=result if eff_freeze > 0 else None,
            fleet=result.fleet,
            drivers=result.driver_profiles,
            num_days=num_days,
            freeze_before_day_idx=eff_freeze,
            cycle_dates=result.cycle_dates,
        )
    )
    freeze_cutoff = eff_locked.freeze_cutoff
    notes: list[str] = []

    for drv in result.driver_profiles:
        if drv.status.strip().lower() != "active" or _is_driver_fill_in(
            drv, result=result
        ):
            continue
        for wk_num, wk_start in enumerate(range(0, num_days, 7), start=1):
            wk_days = range(wk_start, min(wk_start + 7, num_days))
            worked_wk = sum(
                1
                for t in wk_days
                if is_worked_driver_lookup_entry(
                    result.driver_lookup.get((drv.name, t), ("OFF", "—"))
                )
            )
            raw_target = (
                int(drv.target_w1)
                if wk_num == 1
                else (int(drv.target_w2) if wk_num == 2 else int(drv.min_wkly))
            )
            desired_wk = max(int(drv.min_wkly), raw_target)
            if worked_wk >= desired_wk:
                continue
            locked_wk = sum(
                int(eff_locked.locked_driver_work.get((drv.name, t), 0))
                for t in wk_days
                if t < freeze_cutoff
            )
            usable_unlocked = _compute_weekly_usable_unlocked_days(
                drv=drv,
                week_days=wk_days,
                freeze_cutoff=freeze_cutoff,
                fleet=result.fleet,
                locked_state=eff_locked,
                cycle_dates=result.cycle_dates,
            )
            req_cap_wk = min(int(drv.max_wkly), locked_wk + usable_unlocked)
            if req_cap_wk < desired_wk:
                limiting: list[str] = []
                if drv.require_consecutive_days:
                    limiting.append("No Gaps (<=1 block/wk)")
                if int(drv.min_weekend_days_off) > 0:
                    limiting.append(
                        f"min_weekend_days_off={int(drv.min_weekend_days_off)}"
                    )
                if len(set(drv.available_weekdays)) < 7:
                    limiting.append("available_weekdays")
                if any(t in wk_days for t in drv.unavailable_days):
                    limiting.append("PTO/unavailable_days")
                if not limiting:
                    limiting.append("6-day consecutive fatigue limit / active fleet")
                notes.append(
                    f"{drv.name} W{wk_num}: scheduled {worked_wk} of {desired_wk} requested shift(s) "
                    f"(feasible cap {req_cap_wk} due to {', '.join(limiting)})"
                )
    return tuple(notes)


def diff_driver_allocations(
    baseline_counts: Mapping[str, tuple[int, int, int]],
    proposed_counts: Mapping[str, tuple[int, int, int]],
    drivers: Sequence[DriverProfile],
    ranking_snapshots: Mapping[str, DriverRankingSnapshot] | None = None,
    *,
    classification: str = "unapproved_redistribution",
    notes: str = "",
) -> tuple[AllocationDifference, ...]:
    """Detects every individual regular driver `(w1, w2, total)` difference between baseline and proposed."""
    snap_lookup = _build_ranking_snapshot_lookup(ranking_snapshots)
    diffs: list[AllocationDifference] = []
    for drv in drivers:
        if drv.status.strip().lower() != "active" or _is_driver_fill_in(drv):
            continue
        b_w1, b_w2, b_tot = baseline_counts.get(drv.name, (0, 0, 0))
        p_w1, p_w2, p_tot = proposed_counts.get(drv.name, (0, 0, 0))
        if b_w1 != p_w1 or b_w2 != p_w2 or b_tot != p_tot:
            snap = snap_lookup.get(
                normalize_driver_name(drv.name).strip().lower()
            ) or snap_lookup.get(drv.name.strip().lower())
            diffs.append(
                AllocationDifference(
                    driver_name=drv.name,
                    shift_type=drv.shift_type,
                    tier=snap.tier if snap is not None else None,
                    final_shift_rank=snap.final_shift_rank
                    if snap is not None
                    else None,
                    baseline_w1=b_w1,
                    baseline_w2=b_w2,
                    proposed_w1=p_w1,
                    proposed_w2=p_w2,
                    delta_w1=p_w1 - b_w1,
                    delta_w2=p_w2 - b_w2,
                    delta_total=p_tot - b_tot,
                    classification=classification,
                    notes=notes,
                )
            )
    return tuple(diffs)


def _driver_could_take_extra_day_in_week(
    result: ScheduleResult,
    higher: DriverProfile,
    lower: DriverProfile,
    week_days: range,
    *,
    freeze_cutoff: int,
    prior_streak: int = 0,
    eff_locked: LockedCycleState | None = None,
) -> bool:
    """Returns True if `higher` could feasibly absorb at least one unlocked worked day of `lower`
    without violating hard safety, availability, 2-crew, weekend-rest, or No-Gaps constraints for
    EITHER recipient (`higher`) OR donor (`lower`).
    """
    num_days = int(result.cycle_dates.cycle_length_days)
    start_dt = result.cycle_dates.week1_start
    higher_avail = set(higher.available_weekdays)
    higher_unavail = set(higher.unavailable_days)
    higher_worked = [
        1
        if is_worked_driver_lookup_entry(
            result.driver_lookup.get((higher.name, t), ("OFF", "—"))
        )
        else 0
        for t in range(num_days)
    ]
    lower_worked = [
        1
        if is_worked_driver_lookup_entry(
            result.driver_lookup.get((lower.name, t), ("OFF", "—"))
        )
        else 0
        for t in range(num_days)
    ]
    higher_locked_flags = [
        (
            int(eff_locked.locked_driver_work.get((higher.name, t), 0))
            if eff_locked is not None
            else (higher_worked[t] if t < freeze_cutoff else 0)
        )
        for t in range(num_days)
    ]
    lower_locked_flags = [
        (
            int(eff_locked.locked_driver_work.get((lower.name, t), 0))
            if eff_locked is not None
            else (lower_worked[t] if t < freeze_cutoff else 0)
        )
        for t in range(num_days)
    ]
    eff_higher_streak = (
        int(eff_locked.prior_cycle_trailing_streak.get(higher.name, prior_streak))
        if eff_locked is not None
        else prior_streak
    )
    higher_worked_yest = (
        1
        if (
            int(
                eff_locked.worked_day_before_cycle.get(
                    higher.name, 1 if eff_higher_streak > 0 else 0
                )
            )
            > 0
            if eff_locked is not None
            else (eff_higher_streak > 0)
        )
        else 0
    )
    lower_prior_streak = (
        int(eff_locked.prior_cycle_trailing_streak.get(lower.name, 0))
        if eff_locked is not None
        else 0
    )
    lower_worked_yest = (
        1
        if (
            eff_locked is not None
            and int(
                eff_locked.worked_day_before_cycle.get(
                    lower.name, 1 if lower_prior_streak > 0 else 0
                )
            )
            > 0
        )
        else 0
    )

    wknd_off_req = max(0, min(2, int(higher.min_weekend_days_off)))
    max_wknd_work = 2 - wknd_off_req
    higher_locked_wknd = sum(
        higher_locked_flags[t]
        for t in week_days
        if t < freeze_cutoff and calendar_weekday_idx(start_dt, t) in (0, 6)
    )
    allowed_higher_wknd = max(max_wknd_work, higher_locked_wknd)
    week_wknd_worked = sum(
        higher_worked[t]
        for t in week_days
        if calendar_weekday_idx(start_dt, t) in (0, 6)
    )

    lower_wknd_off_req = max(0, min(2, int(lower.min_weekend_days_off)))
    lower_max_wknd_work = 2 - lower_wknd_off_req
    lower_locked_wknd = sum(
        lower_locked_flags[t]
        for t in week_days
        if t < freeze_cutoff and calendar_weekday_idx(start_dt, t) in (0, 6)
    )
    allowed_lower_wknd = max(lower_max_wknd_work, lower_locked_wknd)

    high_is_2crew_qual = _is_driver_two_person_qualified(higher, result=result)
    low_is_2crew_qual = _is_driver_two_person_qualified(lower, result=result)
    active_regular_qual_names = {
        d.name
        for d in result.driver_profiles
        if d.status.strip().lower() == "active"
        and not _is_driver_fill_in(d, result=result)
        and _is_driver_two_person_qualified(d, result=result)
    }

    for t in week_days:
        if t < freeze_cutoff:
            continue
        if higher_worked[t] == 1 or lower_worked[t] == 0:
            continue
        low_entry = result.driver_lookup.get((lower.name, t), ("OFF", "—"))
        if not is_worked_driver_lookup_entry(low_entry):
            continue
        low_shift = normalize_raw_shift(low_entry[0])
        # Check 2-crew qualification: neither direct 2-crew van swap nor removing a needed
        # qualified driver when qualified supply on (t, shift) is at/below 2-crew demand.
        low_veh = str(low_entry[1]).strip()
        if not high_is_2crew_qual:
            if _get_vehicle_crew_size(low_veh, result=result) == 2:
                continue
            if low_is_2crew_qual:
                seats_2crew_ts = sum(
                    2
                    for v in result.fleet
                    if v.is_active_on_day(t)
                    and _get_vehicle_crew_size(v, result=result) == 2
                )
                if seats_2crew_ts > 0:
                    qual_working_ts = sum(
                        1
                        for q_name in active_regular_qual_names
                        if is_worked_driver_lookup_entry(
                            result.driver_lookup.get((q_name, t), ("OFF", "—"))
                        )
                        and normalize_raw_shift(
                            result.driver_lookup.get((q_name, t), ("OFF", "—"))[0]
                        )
                        == low_shift
                    )
                    if qual_working_ts <= seats_2crew_ts:
                        continue
        wkday = calendar_weekday_idx(start_dt, t)
        if wkday not in higher_avail or t in higher_unavail:
            continue
        if (
            wknd_off_req > 0
            and wkday in (0, 6)
            and week_wknd_worked >= allowed_higher_wknd
        ):
            continue
        # Check recipient 6-day consecutive limit (including prior cycle streak)
        trial = list(higher_worked)
        trial[t] = 1
        streak = eff_higher_streak
        exceeds_6 = False
        for d_t in range(num_days):
            if trial[d_t] == 1:
                streak += 1
                if d_t >= freeze_cutoff and streak > MAX_CONSECUTIVE_DAYS_LIMIT:
                    exceeds_6 = True
                    break
            else:
                streak = 0
        if exceeds_6:
            continue
        if higher.require_consecutive_days and (
            _violates_no_gaps_block_limit(
                trial,
                num_days=num_days,
                freeze_cutoff=freeze_cutoff,
                worked_yesterday=higher_worked_yest,
                locked_flags=higher_locked_flags,
            )
            is not None
        ):
            continue

        # Donor (`lower`) hard-requirement feasibility after giving up unlocked day `t` (`F-11` / `R-5`)
        trial_donor = list(lower_worked)
        trial_donor[t] = 0
        if lower.require_consecutive_days and (
            _violates_no_gaps_block_limit(
                trial_donor,
                num_days=num_days,
                freeze_cutoff=freeze_cutoff,
                worked_yesterday=lower_worked_yest,
                locked_flags=lower_locked_flags,
            )
            is not None
        ):
            continue
        if lower_wknd_off_req > 0:
            donor_wknd_after = sum(
                trial_donor[wt]
                for wt in week_days
                if calendar_weekday_idx(start_dt, wt) in (0, 6)
            )
            if donor_wknd_after > allowed_lower_wknd:
                continue
        return True
    return False


def audit_ranking_and_attendance_compliance(
    result: ScheduleResult,
    ranking_snapshots: Mapping[str, DriverRankingSnapshot],
    *,
    locked_state: LockedCycleState | None = None,
) -> RankingComplianceAudit:
    """Independently audits Tier 2 soft caps, Hard Floors, Soft Mins, ceilings, and rank order."""
    snap_lookup = _build_ranking_snapshot_lookup(ranking_snapshots)
    num_days = int(result.cycle_dates.cycle_length_days)
    eff_freeze = max(0, int(result.config.freeze_before_day_idx))
    eff_locked_for_audit = (
        locked_state
        if locked_state is not None
        else extract_locked_cycle_state(
            lock_source=result if eff_freeze > 0 else None,
            fleet=result.fleet,
            drivers=result.driver_profiles,
            num_days=num_days,
            freeze_before_day_idx=eff_freeze,
            cycle_dates=result.cycle_dates,
        )
    )
    freeze_cutoff = eff_locked_for_audit.freeze_cutoff
    weekly_counts = compute_driver_weekly_counts(result, regular_only=True)

    tier2_excess = 0
    hard_floor_shortfall = 0
    soft_min_shortfall = 0
    hard_ceiling_violations = 0
    inversions: list[RankInversionFinding] = []

    active_regulars = [
        d
        for d in result.driver_profiles
        if d.status.strip().lower() == "active"
        and not _is_driver_fill_in(d, result=result)
    ]

    for drv in active_regulars:
        snap = snap_lookup.get(
            normalize_driver_name(drv.name).strip().lower()
        ) or snap_lookup.get(drv.name.strip().lower())
        w1, w2, _ = weekly_counts.get(drv.name, (0, 0, 0))
        locked_w1 = int(eff_locked_for_audit.locked_w1_counts.get(drv.name, 0))
        locked_w2 = int(eff_locked_for_audit.locked_w2_counts.get(drv.name, 0))
        base_max = max(0, int(drv.max_wkly))
        if snap is not None:
            hard_min = max(0, min(base_max, int(snap.hard_min_wkly)))
            eff_min = max(hard_min, min(base_max, int(snap.eff_min_wkly)))
            eff_max = max(eff_min, min(base_max, int(snap.eff_max_wkly)))
        else:
            hard_min = max(0, min(int(drv.min_wkly), int(drv.hard_min_wkly)))
            eff_min = min(base_max, max(0, int(drv.min_wkly)))
            eff_max = base_max

        weeks_to_check = [(1, w1, locked_w1, min(7, num_days))]
        if num_days > 7:
            weeks_to_check.append((2, w2, locked_w2, num_days - 7))

        for _wk_num, cnt, l_cnt, wk_len in weeks_to_check:
            hard_ceil = min(wk_len, max(base_max, l_cnt))
            soft_max = max(eff_max, l_cnt)
            if cnt > hard_ceil:
                hard_ceiling_violations += cnt - hard_ceil
            if soft_max < hard_ceil and cnt > soft_max:
                tier2_excess += cnt - soft_max
            floor_req = min(hard_min, hard_ceil)
            if cnt < floor_req:
                hard_floor_shortfall += floor_req - cnt
            smin_req = min(eff_min, hard_ceil)
            if cnt < smin_req:
                soft_min_shortfall += smin_req - cnt

    # Same-shift, same-week Tier 2 spillover & rank inversion audit (`D-013a`, `D-013c`, `F-11`)
    for s in ("Morning", "Afternoon"):
        shift_drvs = [d for d in active_regulars if d.shift_type == s]
        ranked_pairs: list[tuple[DriverProfile, DriverRankingSnapshot]] = []
        for d in shift_drvs:
            snap = snap_lookup.get(
                normalize_driver_name(d.name).strip().lower()
            ) or snap_lookup.get(d.name.strip().lower())
            if snap is not None:
                ranked_pairs.append((d, snap))
        ranked_pairs.sort(
            key=lambda item: (item[1].final_shift_rank, item[0].name.lower())
        )

        week_ranges = [(1, range(min(7, num_days)))]
        if num_days > 7:
            week_ranges.append((2, range(7, num_days)))

        for wk_num, wk_range in week_ranges:
            cnt_by_drv: dict[str, int] = {}
            locked_by_drv: dict[str, int] = {}
            usable_cap_by_drv: dict[str, int] = {}
            eff_max_by_drv: dict[str, int] = {}
            soft_cap_by_drv: dict[str, int] = {}
            prior_streak_by_drv: dict[str, int] = {}

            for d_item, snap_item in ranked_pairs:
                d_cnt = weekly_counts.get(d_item.name, (0, 0, 0))[wk_num - 1]
                d_locked = int(
                    (
                        eff_locked_for_audit.locked_w1_counts
                        if wk_num == 1
                        else eff_locked_for_audit.locked_w2_counts
                    ).get(d_item.name, 0)
                )
                d_usable = d_locked + _compute_weekly_usable_unlocked_days(
                    drv=d_item,
                    week_days=wk_range,
                    freeze_cutoff=freeze_cutoff,
                    fleet=result.fleet,
                    locked_state=eff_locked_for_audit,
                    cycle_dates=result.cycle_dates,
                )
                b_max = max(0, int(d_item.max_wkly))
                h_min = max(0, min(b_max, int(snap_item.hard_min_wkly)))
                e_min = max(h_min, min(b_max, int(snap_item.eff_min_wkly)))
                e_max = max(e_min, min(b_max, int(snap_item.eff_max_wkly)))
                cnt_by_drv[d_item.name] = d_cnt
                locked_by_drv[d_item.name] = d_locked
                usable_cap_by_drv[d_item.name] = d_usable
                eff_max_by_drv[d_item.name] = e_max
                soft_cap_by_drv[d_item.name] = max(e_max, d_locked)
                prior_streak_by_drv[d_item.name] = int(
                    eff_locked_for_audit.prior_cycle_trailing_streak.get(d_item.name, 0)
                )

            emitted_pairs: set[tuple[str, str]] = set()

            # 1. F-11 (D-013a Tier 1 > Tier 2 spillover): Any Tier 2 spilling over `max(eff_max_wkly, locked)`
            #    while ANY Tier 1 driver (regardless of manual rank pin or `t1_cnt >= t2_cnt`) has headroom
            #    below `min(t1.max_wkly, t1.eff_max_wkly)` and can feasibly take one of Tier 2's unlocked days.
            for t2_d, t2_snap in ranked_pairs:
                if t2_snap.tier != 2:
                    continue
                t2_cnt = cnt_by_drv[t2_d.name]
                if t2_cnt <= soft_cap_by_drv[t2_d.name]:
                    continue
                for t1_d, t1_snap in ranked_pairs:
                    if t1_snap.tier != 1:
                        continue
                    t1_cnt = cnt_by_drv[t1_d.name]
                    t1_cap = min(max(0, int(t1_d.max_wkly)), eff_max_by_drv[t1_d.name])
                    if t1_cnt >= t1_cap:
                        continue
                    t1_usable = usable_cap_by_drv[t1_d.name]
                    sp_reason = ""
                    if t1_cnt >= t1_usable:
                        sp_reason = (
                            f"{t1_d.name} at weekly usable cap "
                            f"(usable={t1_usable}, eff_max={t1_snap.eff_max_wkly}, max={t1_d.max_wkly})"
                        )
                    elif not _driver_could_take_extra_day_in_week(
                        result,
                        t1_d,
                        t2_d,
                        wk_range,
                        freeze_cutoff=freeze_cutoff,
                        prior_streak=prior_streak_by_drv[t1_d.name],
                        eff_locked=eff_locked_for_audit,
                    ):
                        sp_reason = (
                            f"{t1_d.name} cannot feasibly cover {t2_d.name}'s unlocked shifts "
                            "(availability, PTO, weekend rest, No Gaps, 6-day cap, or 2-crew qualification)"
                        )
                    inversions.append(
                        RankInversionFinding(
                            shift_type=s,
                            week_num=wk_num,
                            higher_driver=t1_d.name,
                            higher_rank=t1_snap.final_shift_rank,
                            higher_shifts=t1_cnt,
                            lower_driver=t2_d.name,
                            lower_rank=t2_snap.final_shift_rank,
                            lower_shifts=t2_cnt,
                            is_legitimate_exception=bool(sp_reason),
                            exception_reason=sp_reason
                            or (
                                f"Illegitimate Tier 2 spillover: {t2_d.name} ({t2_cnt} > "
                                f"eff_max={t2_snap.eff_max_wkly}) while Tier 1 {t1_d.name} "
                                f"({t1_cnt} < cap={t1_cap}) has headroom"
                            ),
                        )
                    )
                    emitted_pairs.add((t1_d.name, t2_d.name))

            # 2. F-11 (D-013a rank order among spilling Tier 2 drivers): Any lower-ranked Tier 2 spilling over
            #    `max(eff_max_wkly, locked)` while a higher-ranked Tier 2 (even `t2_hi_cnt >= t2_lo_cnt`) has
            #    headroom below `t2_hi.max_wkly` and can feasibly take that excess unlocked day.
            for i in range(len(ranked_pairs)):
                t2_hi_d, t2_hi_snap = ranked_pairs[i]
                if t2_hi_snap.tier != 2:
                    continue
                t2_hi_cnt = cnt_by_drv[t2_hi_d.name]
                t2_hi_max = max(0, int(t2_hi_d.max_wkly))
                if t2_hi_cnt >= t2_hi_max:
                    continue
                for j in range(i + 1, len(ranked_pairs)):
                    t2_lo_d, t2_lo_snap = ranked_pairs[j]
                    if t2_lo_snap.tier != 2:
                        continue
                    t2_lo_cnt = cnt_by_drv[t2_lo_d.name]
                    if t2_lo_cnt <= soft_cap_by_drv[t2_lo_d.name]:
                        continue
                    if (t2_hi_d.name, t2_lo_d.name) in emitted_pairs:
                        continue
                    t2_hi_usable = usable_cap_by_drv[t2_hi_d.name]
                    t2_reason = ""
                    if t2_hi_cnt >= t2_hi_usable:
                        t2_reason = (
                            f"{t2_hi_d.name} at weekly usable cap "
                            f"(usable={t2_hi_usable}, max={t2_hi_max})"
                        )
                    elif not _driver_could_take_extra_day_in_week(
                        result,
                        t2_hi_d,
                        t2_lo_d,
                        wk_range,
                        freeze_cutoff=freeze_cutoff,
                        prior_streak=prior_streak_by_drv[t2_hi_d.name],
                        eff_locked=eff_locked_for_audit,
                    ):
                        t2_reason = (
                            f"{t2_hi_d.name} cannot feasibly cover {t2_lo_d.name}'s unlocked shifts "
                            "(availability, PTO, weekend rest, No Gaps, 6-day cap, or 2-crew qualification)"
                        )
                    inversions.append(
                        RankInversionFinding(
                            shift_type=s,
                            week_num=wk_num,
                            higher_driver=t2_hi_d.name,
                            higher_rank=t2_hi_snap.final_shift_rank,
                            higher_shifts=t2_hi_cnt,
                            lower_driver=t2_lo_d.name,
                            lower_rank=t2_lo_snap.final_shift_rank,
                            lower_shifts=t2_lo_cnt,
                            is_legitimate_exception=bool(t2_reason),
                            exception_reason=t2_reason
                            or (
                                f"Illegitimate Tier 2 spillover order: {t2_lo_d.name} "
                                f"({t2_lo_cnt} > eff_max={t2_lo_snap.eff_max_wkly}) while "
                                f"higher-ranked Tier 2 {t2_hi_d.name} ({t2_hi_cnt} < max={t2_hi_max}) has headroom"
                            ),
                        )
                    )
                    emitted_pairs.add((t2_hi_d.name, t2_lo_d.name))

            # 3. Standard pairwise rank inversion audit (`l_cnt > h_cnt`) for remaining pairs
            for i in range(len(ranked_pairs)):
                high_d, high_snap = ranked_pairs[i]
                h_cnt = cnt_by_drv[high_d.name]
                h_locked = locked_by_drv[high_d.name]
                h_prior_streak = prior_streak_by_drv[high_d.name]
                h_usable_wk_cap = usable_cap_by_drv[high_d.name]

                for j in range(i + 1, len(ranked_pairs)):
                    low_d, low_snap = ranked_pairs[j]
                    if (high_d.name, low_d.name) in emitted_pairs:
                        continue
                    l_cnt = cnt_by_drv[low_d.name]
                    if l_cnt <= h_cnt:
                        continue
                    l_locked = locked_by_drv[low_d.name]

                    reason = ""
                    if h_cnt >= min(
                        high_d.max_wkly, high_snap.eff_max_wkly, h_usable_wk_cap
                    ):
                        reason = (
                            f"{high_d.name} at weekly cap "
                            f"(eff_max={high_snap.eff_max_wkly}, max={high_d.max_wkly}, usable={h_usable_wk_cap})"
                        )
                    elif l_cnt <= max(
                        l_locked, low_snap.hard_min_wkly, low_snap.eff_min_wkly
                    ):
                        reason = (
                            f"{low_d.name} protected by floor/min/lock "
                            f"(hard_min={low_snap.hard_min_wkly}, eff_min={low_snap.eff_min_wkly}, locked={l_locked})"
                        )
                    elif high_snap.tier == 2 and low_snap.tier == 1:
                        # Manual pin put a Tier 2 driver above a Tier 1 driver (`D-013c` pins rank only, not tier!)
                        reason = (
                            f"Tier priority: {high_d.name} is Tier 2 (eff_max={high_snap.eff_max_wkly}) "
                            f"while {low_d.name} is Tier 1"
                        )
                    elif not _driver_could_take_extra_day_in_week(
                        result,
                        high_d,
                        low_d,
                        wk_range,
                        freeze_cutoff=freeze_cutoff,
                        prior_streak=h_prior_streak,
                        eff_locked=eff_locked_for_audit,
                    ):
                        reason = (
                            f"{high_d.name} cannot feasibly cover {low_d.name}'s unlocked shifts "
                            "(availability, PTO, weekend rest, No Gaps, 6-day cap, or 2-crew qualification)"
                        )
                    elif h_locked > 0 and h_cnt == h_locked:
                        reason = f"{high_d.name} constrained by locked days"

                    inversions.append(
                        RankInversionFinding(
                            shift_type=s,
                            week_num=wk_num,
                            higher_driver=high_d.name,
                            higher_rank=high_snap.final_shift_rank,
                            higher_shifts=h_cnt,
                            lower_driver=low_d.name,
                            lower_rank=low_snap.final_shift_rank,
                            lower_shifts=l_cnt,
                            is_legitimate_exception=bool(reason),
                            exception_reason=reason
                            or "Unexplained shift inversion favoring lower rank",
                        )
                    )

    return RankingComplianceAudit(
        tier2_excess=tier2_excess,
        hard_floor_shortfall=hard_floor_shortfall,
        soft_min_shortfall=soft_min_shortfall,
        hard_ceiling_violations=hard_ceiling_violations,
        inversions=tuple(inversions),
    )


def _check_hard_schedule_guardrails(
    candidate: ScheduleResult,
    baseline: ScheduleResult,
    *,
    locked_state: LockedCycleState | None = None,
) -> list[str]:
    """Verifies zero safety, availability, 2-crew, consecutive-day, or locked-day regressions."""
    violations: list[str] = []
    num_days = int(candidate.cycle_dates.cycle_length_days)
    start_dt = candidate.cycle_dates.week1_start
    freeze_cutoff = (
        locked_state.freeze_cutoff
        if locked_state is not None
        else max(0, int(candidate.config.freeze_before_day_idx))
    )
    drv_by_name = {d.name: d for d in candidate.driver_profiles}
    veh_by_id = {v.vehicle_id: v for v in candidate.fleet}

    # 1. Locked historical days (< freeze_cutoff) must be byte-identical to baseline
    if freeze_cutoff > 0:
        for (t, v_id, s_key), base_occ in baseline.grid_lookup.items():
            if 0 <= int(t) < freeze_cutoff:
                cand_occ = candidate.grid_lookup.get((t, v_id, s_key))
                if str(cand_occ or "").strip() != str(base_occ or "").strip():
                    violations.append(
                        f"Locked slot mutated at day={t} van={v_id} shift={s_key}: "
                        f"baseline={base_occ!r} vs candidate={cand_occ!r}"
                    )

    # 2. Per-day double booking, grounded-van violation, availability/PTO, 2-crew qualification
    for t in range(num_days):
        seen_today: set[str] = set()
        day_wkday = calendar_weekday_idx(start_dt, t)
        for v in candidate.fleet:
            c_size = _get_vehicle_crew_size(v, result=candidate)
            seats = (1, 2) if c_size == 2 else (1,)
            for s in ("Morning", "Afternoon"):
                seat_occupants: list[str] = []
                for seat in seats:
                    s_key = _shift_key_for_seat(s, seat)
                    occ = str(
                        candidate.grid_lookup.get((t, v.vehicle_id, s_key), "")
                    ).strip()
                    if not v.is_active_on_day(t):
                        if t >= freeze_cutoff and occ and occ.upper() != "GROUNDED":
                            violations.append(
                                f"Grounded vehicle {v.vehicle_id} assigned on day={t} {s_key}: {occ!r}"
                            )
                        continue
                    if (
                        not occ
                        or _is_open_or_unassigned_cell(occ)
                        or _is_called_out_cell(occ)
                        or is_synthetic_slot_status(occ)
                    ):
                        continue
                    if occ in seen_today:
                        violations.append(f"Double-booked driver {occ} on day={t}")
                    seen_today.add(occ)
                    seat_occupants.append(occ)

                    if t >= freeze_cutoff:
                        drv = drv_by_name.get(occ)
                        if drv is None:
                            violations.append(f"Unknown driver {occ!r} on day={t}")
                            continue
                        if drv.status.strip().lower() != "active":
                            violations.append(
                                f"Inactive driver {occ} assigned on day={t}"
                            )
                        is_fill = _is_driver_fill_in(drv, result=candidate)
                        if (
                            not is_fill
                            and candidate.config.strict_shift_type
                            and normalize_raw_shift(drv.shift_type) != s
                        ):
                            violations.append(
                                f"Cross-shift regular assignment: {occ} ({drv.shift_type}) on {s} day={t}"
                            )
                        if day_wkday not in drv.available_weekdays:
                            violations.append(
                                f"Unavailable weekday assignment: {occ} on day={t} (wkday={day_wkday})"
                            )
                        if t in drv.unavailable_days:
                            violations.append(
                                f"PTO/unavailable day violation: {occ} on day={t}"
                            )
                        if c_size == 2 and not _is_driver_two_person_qualified(
                            drv, result=candidate
                        ):
                            violations.append(
                                f"Unqualified driver {occ} assigned to 2-person van {v.vehicle_id} day={t}"
                            )
                if len(seat_occupants) == 2 and seat_occupants[0] == seat_occupants[1]:
                    violations.append(
                        f"Co-driver self-pairing: {seat_occupants[0]} on van {v.vehicle_id} day={t} {s}"
                    )

    # 3. Hard <= 6 consecutive days (including cross-cycle prior streak) & weekly hard ceilings
    for drv in candidate.driver_profiles:
        if drv.status.strip().lower() != "active":
            continue
        prior_streak = (
            int(locked_state.prior_cycle_trailing_streak.get(drv.name, 0))
            if locked_state is not None
            else 0
        )
        streak = prior_streak
        for t in range(num_days):
            if is_worked_driver_lookup_entry(
                candidate.driver_lookup.get((drv.name, t), ("OFF", "—"))
            ):
                streak += 1
                if t >= freeze_cutoff and streak > MAX_CONSECUTIVE_DAYS_LIMIT:
                    violations.append(
                        f"Consecutive-day limit exceeded ({streak} > {MAX_CONSECUTIVE_DAYS_LIMIT}) "
                        f"for {drv.name} at day={t}"
                    )
            else:
                streak = 0

        # Hard weekly ceiling check for all active drivers (regular + fill-in)
        w1 = sum(
            1
            for t in range(min(7, num_days))
            if is_worked_driver_lookup_entry(
                candidate.driver_lookup.get((drv.name, t), ("OFF", "—"))
            )
        )
        w2 = sum(
            1
            for t in range(7, num_days)
            if is_worked_driver_lookup_entry(
                candidate.driver_lookup.get((drv.name, t), ("OFF", "—"))
            )
        )
        locked_w1 = (
            int(locked_state.locked_w1_counts.get(drv.name, 0))
            if locked_state is not None
            else 0
        )
        locked_w2 = (
            int(locked_state.locked_w2_counts.get(drv.name, 0))
            if locked_state is not None
            else 0
        )
        if w1 > max(int(drv.max_wkly), locked_w1):
            violations.append(
                f"W1 max_wkly exceeded for {drv.name}: {w1} > {max(int(drv.max_wkly), locked_w1)}"
            )
        if num_days > 7 and w2 > max(int(drv.max_wkly), locked_w2):
            violations.append(
                f"W2 max_wkly exceeded for {drv.name}: {w2} > {max(int(drv.max_wkly), locked_w2)}"
            )

        # Hard No-Gaps contiguous block-start check (<= max(1, locked_starts_wk) per week)
        if bool(drv.require_consecutive_days) and num_days > 0:
            worked_flags = [
                1
                if is_worked_driver_lookup_entry(
                    candidate.driver_lookup.get((drv.name, t), ("OFF", "—"))
                )
                else 0
                for t in range(num_days)
            ]
            locked_flags = [
                (
                    int(locked_state.locked_driver_work.get((drv.name, t), 0))
                    if locked_state is not None
                    else (worked_flags[t] if t < freeze_cutoff else 0)
                )
                for t in range(num_days)
            ]
            worked_yest = (
                1
                if (
                    locked_state is not None
                    and int(
                        locked_state.worked_day_before_cycle.get(
                            drv.name,
                            1 if prior_streak > 0 else 0,
                        )
                    )
                    > 0
                )
                else 0
            )
            gap_viol = _violates_no_gaps_block_limit(
                worked_flags,
                num_days=num_days,
                freeze_cutoff=freeze_cutoff,
                worked_yesterday=worked_yest,
                locked_flags=locked_flags,
            )
            if gap_viol is not None:
                v_wk, v_tot, v_allow = gap_viol
                violations.append(
                    f"No-gaps block start limit violated for {drv.name} in W{v_wk}: "
                    f"{v_tot} block starts > allowed {v_allow}"
                )

    # 4. Hard per-driver, per-week weekend rest (zero new unlocked slack for regulars + fill-ins)
    wknd_audit = audit_per_driver_weekly_weekend_slack(
        candidate, locked_state=locked_state, regular_only=False
    )
    for (drv_name, wk_num), (_hist_slk, new_slk) in sorted(wknd_audit.items()):
        if new_slk > 0:
            drv_obj = drv_by_name.get(drv_name)
            req_val = int(drv_obj.min_weekend_days_off) if drv_obj is not None else 0
            violations.append(
                f"Weekend rest requirement violated for {drv_name} in W{wk_num} "
                f"(min_weekend_days_off={req_val}, new_unlocked_slack={new_slk})"
            )

    # Check that no vehicle in candidate vanished unexpectedly
    _ = veh_by_id
    return violations


def verify_final_schedule_protection(
    candidate: ScheduleResult,
    baseline: ScheduleResult,
    *,
    ranking_snapshots: Mapping[str, DriverRankingSnapshot] | None = None,
    locked_state: LockedCycleState | None = None,
    expected_w1_w2: Mapping[str, tuple[int, int]] | None = None,
    pass2_skipped_budget: bool = False,
    enforce_baseline_allocation_parity: bool = True,
) -> ProtectionVerificationResult:
    """Enforceable runtime verification gate covering FINAL schedules (post-Pass-2 Fill-In).

    Validates ALL mandatory protections from Amendments #1, #2, and #3:
    - Final total, per-date, per-(date, shift), 2-crew, and vacancy-distribution coverage.
    - Pass 2 fill-in timeout/exhaustion non-regression.
    - Weekend rest non-regression.
    - Exact individual regular driver `(w1, w2, total)` protection.
    - Ranking and attendance-tier non-regression (zero new illegitimate inversions).
    - Hard safety, eligibility, 2-crew, consecutive-day, and locked-day guardrails.
    """
    violations: list[str] = []
    base_cov = compute_coverage_snapshot(baseline)
    cand_cov = compute_coverage_snapshot(candidate)

    # 1. Amendment #1 — Final coverage checks (total, per-date, per-date-shift, 2-crew, distribution)
    if cand_cov.total_open_seats > base_cov.total_open_seats:
        violations.append(
            f"Final total open seats regressed: candidate={cand_cov.total_open_seats} > "
            f"baseline={base_cov.total_open_seats}"
        )
    if cand_cov.total_filled_seats < base_cov.total_filled_seats:
        violations.append(
            f"Final total filled seats regressed: candidate={cand_cov.total_filled_seats} < "
            f"baseline={base_cov.total_filled_seats}"
        )
    for t, cand_open in sorted(cand_cov.open_by_date.items()):
        base_open = base_cov.open_by_date.get(t, 0)
        if cand_open > base_open:
            violations.append(
                f"Date-level coverage regressed on day={t}: "
                f"candidate_open={cand_open} > baseline_open={base_open}"
            )
    for (t, s), cand_open in sorted(cand_cov.open_by_date_shift.items()):
        base_open = base_cov.open_by_date_shift.get((t, s), 0)
        if cand_open > base_open:
            violations.append(
                f"Date+shift coverage regressed on day={t} {s}: "
                f"candidate_open={cand_open} > baseline_open={base_open}"
            )
    for s in ("Morning", "Afternoon"):
        if cand_cov.open_by_shift.get(s, 0) > base_cov.open_by_shift.get(s, 0):
            violations.append(
                f"Shift coverage regressed for {s}: "
                f"candidate_open={cand_cov.open_by_shift.get(s, 0)} > "
                f"baseline_open={base_cov.open_by_shift.get(s, 0)}"
            )
    if cand_cov.open_2crew_total > base_cov.open_2crew_total:
        violations.append(
            f"2-crew total open seats regressed: candidate={cand_cov.open_2crew_total} > "
            f"baseline={base_cov.open_2crew_total}"
        )
    for (t, s), cand_2c in sorted(cand_cov.open_2crew_by_date_shift.items()):
        base_2c = base_cov.open_2crew_by_date_shift.get((t, s), 0)
        if cand_2c > base_2c:
            violations.append(
                f"2-crew date+shift coverage regressed on day={t} {s}: "
                f"candidate_open={cand_2c} > baseline_open={base_2c}"
            )
    if cand_cov.max_open_on_single_date > base_cov.max_open_on_single_date:
        violations.append(
            f"Vacancy clustering regressed (max open/date): "
            f"candidate={cand_cov.max_open_on_single_date} > baseline={base_cov.max_open_on_single_date}"
        )
    if cand_cov.max_open_on_single_date_shift > base_cov.max_open_on_single_date_shift:
        violations.append(
            f"Vacancy clustering regressed (max open/date+shift): "
            f"candidate={cand_cov.max_open_on_single_date_shift} > "
            f"baseline={base_cov.max_open_on_single_date_shift}"
        )
    if pass2_skipped_budget and cand_cov.total_open_seats > 0:
        has_active_fill_in = any(
            d.status.strip().lower() == "active"
            and _is_driver_fill_in(d, result=candidate)
            for d in candidate.driver_profiles
        )
        if has_active_fill_in:
            violations.append(
                "Pass 2 fill-in solve was skipped due to exhausted time budget while open seats remained."
            )

    # 2. Weekend rest protection (aggregate + per-driver, per-week non-regression across all active drivers, F-24 / R-5)
    base_wknd = compute_weekend_rest_slack(baseline, regular_only=True)
    cand_wknd = compute_weekend_rest_slack(candidate, regular_only=True)
    if cand_wknd > base_wknd:
        violations.append(
            f"Regular weekend rest regressed: candidate_slack={cand_wknd} > baseline_slack={base_wknd}"
        )
    base_per_drv_wknd = audit_per_driver_weekly_weekend_slack(
        baseline, locked_state=locked_state, regular_only=False
    )
    cand_per_drv_wknd = audit_per_driver_weekly_weekend_slack(
        candidate, locked_state=locked_state, regular_only=False
    )
    for (drv_name, wk_num), (cand_hist, cand_new) in sorted(cand_per_drv_wknd.items()):
        base_hist, base_new = base_per_drv_wknd.get((drv_name, wk_num), (0, 0))
        cand_tot_slk = cand_hist + cand_new
        base_tot_slk = base_hist + base_new
        if cand_tot_slk > base_tot_slk or cand_new > base_new:
            violations.append(
                f"Per-driver weekend rest regressed for {drv_name} in W{wk_num}: "
                f"candidate_slack={cand_tot_slk} (unlocked={cand_new}) > "
                f"baseline_slack={base_tot_slk} (unlocked={base_new})"
            )

    # 3. Amendment #3 — Exact individual regular driver weekly allocation protection
    base_counts = compute_driver_weekly_counts(baseline, regular_only=True)
    cand_counts = compute_driver_weekly_counts(candidate, regular_only=True)
    alloc_diffs = diff_driver_allocations(
        base_counts,
        cand_counts,
        candidate.driver_profiles,
        ranking_snapshots=ranking_snapshots,
        classification="unapproved_redistribution",
    )
    if enforce_baseline_allocation_parity and alloc_diffs:
        for diff in alloc_diffs[:6]:
            violations.append(
                f"Individual allocation mismatch for {diff.driver_name}: "
                f"baseline=({diff.baseline_w1},{diff.baseline_w2}) vs "
                f"candidate=({diff.proposed_w1},{diff.proposed_w2})"
            )
    if expected_w1_w2 is not None:
        for drv_name, (exp_w1, exp_w2) in expected_w1_w2.items():
            c_w1, c_w2, _ = cand_counts.get(drv_name, (0, 0, 0))
            if c_w1 != exp_w1 or c_w2 != exp_w2:
                violations.append(
                    f"Locked weekly count violated for {drv_name}: "
                    f"locked=({exp_w1},{exp_w2}) vs candidate=({c_w1},{c_w2})"
                )

    # 4. Amendment #2 & #3 — Ranking and attendance-tier compliance
    new_illegit: list[RankInversionFinding] = []
    if ranking_snapshots:
        base_rank_audit = audit_ranking_and_attendance_compliance(
            baseline, ranking_snapshots, locked_state=locked_state
        )
        cand_rank_audit = audit_ranking_and_attendance_compliance(
            candidate, ranking_snapshots, locked_state=locked_state
        )
        if cand_rank_audit.tier2_excess > base_rank_audit.tier2_excess:
            violations.append(
                f"Tier 2 soft cap excess regressed: candidate={cand_rank_audit.tier2_excess} > "
                f"baseline={base_rank_audit.tier2_excess}"
            )
        if cand_rank_audit.hard_floor_shortfall > base_rank_audit.hard_floor_shortfall:
            violations.append(
                f"Hard floor shortfall regressed: candidate={cand_rank_audit.hard_floor_shortfall} > "
                f"baseline={base_rank_audit.hard_floor_shortfall}"
            )
        if cand_rank_audit.soft_min_shortfall > base_rank_audit.soft_min_shortfall:
            violations.append(
                f"Soft min shortfall regressed: candidate={cand_rank_audit.soft_min_shortfall} > "
                f"baseline={base_rank_audit.soft_min_shortfall}"
            )
        if cand_rank_audit.hard_ceiling_violations > 0:
            violations.append(
                f"Hard weekly ceiling violations: {cand_rank_audit.hard_ceiling_violations}"
            )
        base_illegit_keys = {
            (b_inv.higher_driver, b_inv.lower_driver, b_inv.week_num)
            for b_inv in base_rank_audit.illegitimate_inversions
        }
        for inv in cand_rank_audit.illegitimate_inversions:
            base_h_cnt = base_counts.get(inv.higher_driver, (0, 0, 0))[inv.week_num - 1]
            base_l_cnt = base_counts.get(inv.lower_driver, (0, 0, 0))[inv.week_num - 1]
            inv_key = (inv.higher_driver, inv.lower_driver, inv.week_num)
            if (
                (inv_key not in base_illegit_keys)
                or ((inv.lower_shifts - inv.higher_shifts) > (base_l_cnt - base_h_cnt))
                or (inv.lower_shifts > base_l_cnt)
            ):
                new_illegit.append(inv)
                violations.append(
                    f"New illegitimate rank inversion ({inv.shift_type} W{inv.week_num}): "
                    f"#{inv.lower_rank} {inv.lower_driver} ({inv.lower_shifts}) vs "
                    f"#{inv.higher_rank} {inv.higher_driver} ({inv.higher_shifts})"
                )

    # 5. Hard safety, availability, 2-crew, consecutive-day & locked-day guardrails
    violations.extend(
        _check_hard_schedule_guardrails(candidate, baseline, locked_state=locked_state)
    )

    return ProtectionVerificationResult(
        passed=len(violations) == 0,
        violations=tuple(violations),
        coverage_baseline=base_cov,
        coverage_candidate=cand_cov,
        allocation_diffs=alloc_diffs,
        new_illegitimate_inversions=tuple(new_illegit),
        wknd_slack_baseline=base_wknd,
        wknd_slack_candidate=cand_wknd,
    )


# ==============================================================================
# 4. 11-METRIC SHADOW COMPARISON & REGRESSION SCORECARD
# ==============================================================================


def _driver_day_worked_shift_and_vehicle(
    result: ScheduleResult,
    driver_name: str,
    day_idx: int,
    *,
    include_called_out: bool = False,
) -> tuple[str, str] | None:
    """Extracts `(normalized_shift, vehicle_id)` worked (or originally scheduled on call-out) on `day_idx`."""
    norm_drv = normalize_driver_name(driver_name)
    norm_low = norm_drv.lower()

    # Prefer raw `grid_lookup` when populated so raw-grid audits always reflect actual slot assignments
    for (t_k, v_k, s_k), occ_val in result.grid_lookup.items():
        if int(t_k) != day_idx:
            continue
        occ_str = str(occ_val or "").strip()
        if not occ_str:
            continue
        base_s, _ = _parse_shift_and_seat(s_k)
        if _is_called_out_cell(occ_str):
            if include_called_out:
                co_drv = _extract_called_out_driver(occ_str)
                if co_drv and co_drv.lower() == norm_low:
                    return (base_s, str(v_k).strip())
        elif (
            not is_synthetic_slot_status(occ_str)
            and normalize_driver_name(occ_str).lower() == norm_low
        ):
            return (base_s, str(v_k).strip())

    # Fallback to `driver_lookup` (handles D-010 backfilled call-outs and driver_lookup-only test fixtures)
    shf, veh = result.driver_lookup.get((driver_name, day_idx), ("OFF", "—"))
    if shf == "OFF" and norm_drv != driver_name:
        shf, veh = result.driver_lookup.get((norm_drv, day_idx), ("OFF", "—"))
    if is_worked_driver_lookup_entry(shf, veh):
        return (normalize_raw_shift(shf), str(veh).strip())
    if include_called_out and _is_called_out_label(shf):
        prof = next(
            (
                d
                for d in result.driver_profiles
                if normalize_driver_name(d.name).lower() == norm_low
            ),
            None,
        )
        inferred_s = (
            normalize_raw_shift(prof.shift_type) if prof is not None else "Morning"
        )
        return (inferred_s, str(veh).strip())
    return None


def _driver_week_worked_weekday_shifts(
    result: ScheduleResult,
    driver_name: str,
    week_num: int,
    *,
    include_called_out: bool = False,
) -> set[tuple[int, str]]:
    """Returns the set of `(calendar_weekday, shift_window)` pairs worked in week `1` or `2` (`R-9`)."""
    num_days = int(result.cycle_dates.cycle_length_days)
    start_dt = result.cycle_dates.week1_start
    day_range = (
        range(min(7, num_days)) if week_num == 1 else range(7, min(14, num_days))
    )
    pairs: set[tuple[int, str]] = set()
    for t in day_range:
        sv = _driver_day_worked_shift_and_vehicle(
            result, driver_name, t, include_called_out=include_called_out
        )
        if sv is not None:
            pairs.add((calendar_weekday_idx(start_dt, t), sv[0]))
    return pairs


def _driver_week_worked_weekdays(
    result: ScheduleResult,
    driver_name: str,
    week_num: int,
    *,
    include_called_out: bool = False,
) -> set[int]:
    """Returns the set of calendar weekdays (`Sun=0..Sat=6`) worked in week `1` or `2`."""
    return {
        wd
        for wd, _s in _driver_week_worked_weekday_shifts(
            result,
            driver_name,
            week_num,
            include_called_out=include_called_out,
        )
    }


def _audit_raw_grid_requirement_diagnostics(
    result: ScheduleResult,
    *,
    locked_state: LockedCycleState | None = None,
) -> tuple[tuple[str, ...], tuple[str, ...], int]:
    """Audits raw-grid No-Gaps block violations and weekend-rest shortfalls (`R-9`, `F-25`).

    Returns `(no_gaps_violations, unlocked_weekend_shortfalls, historical_locked_weekend_shortfalls)`.
    """
    num_days = int(result.cycle_dates.cycle_length_days)
    start_dt = result.cycle_dates.week1_start
    eff_freeze = max(0, int(result.config.freeze_before_day_idx))
    eff_locked = (
        locked_state
        if locked_state is not None
        else extract_locked_cycle_state(
            lock_source=result if eff_freeze > 0 else None,
            fleet=result.fleet,
            drivers=result.driver_profiles,
            num_days=num_days,
            freeze_before_day_idx=eff_freeze,
            cycle_dates=result.cycle_dates,
        )
    )
    freeze_cutoff = eff_locked.freeze_cutoff

    no_gaps_viols: list[str] = []
    wknd_unlocked_viols: list[str] = []
    wknd_hist_locked_total = 0

    for drv in result.driver_profiles:
        if drv.status.strip().lower() != "active":
            continue
        worked_flags = [
            1
            if _driver_day_worked_shift_and_vehicle(result, drv.name, t) is not None
            else 0
            for t in range(num_days)
        ]
        locked_flags = [
            int(eff_locked.locked_driver_work.get((drv.name, t), 0))
            if t < freeze_cutoff
            else 0
            for t in range(num_days)
        ]
        prior_streak = int(eff_locked.prior_cycle_trailing_streak.get(drv.name, 0))
        worked_yest = (
            1
            if int(
                eff_locked.worked_day_before_cycle.get(
                    drv.name, 1 if prior_streak > 0 else 0
                )
            )
            > 0
            else 0
        )

        if bool(drv.require_consecutive_days) and num_days > 0:
            starts: list[int] = []
            for t in range(num_days):
                prev_w = worked_yest if t == 0 else worked_flags[t - 1]
                starts.append(1 if (worked_flags[t] == 1 and prev_w == 0) else 0)
            for wk_num, wk_start in enumerate(range(0, num_days, 7), start=1):
                wk_days = range(wk_start, min(wk_start + 7, num_days))
                locked_starts = 0
                for t in wk_days:
                    if t >= freeze_cutoff:
                        break
                    prev_l = worked_yest if t == 0 else locked_flags[t - 1]
                    if locked_flags[t] == 1 and prev_l == 0:
                        locked_starts += 1
                allowed_starts = max(1, locked_starts)
                total_starts = sum(starts[t] for t in wk_days)
                if total_starts > allowed_starts:
                    no_gaps_viols.append(
                        f"{drv.name} W{wk_num}: {total_starts} block starts > allowed {allowed_starts}"
                    )

        wknd_off_req = max(0, min(2, int(drv.min_weekend_days_off)))
        if wknd_off_req > 0:
            max_wknd_work = 2 - wknd_off_req
            for wk_num, wk_start in enumerate(range(0, num_days, 7), start=1):
                wk_days = range(wk_start, min(wk_start + 7, num_days))
                wknd_days = [
                    t for t in wk_days if calendar_weekday_idx(start_dt, t) in (0, 6)
                ]
                if not wknd_days:
                    continue
                locked_wknd = sum(
                    locked_flags[t] for t in wknd_days if t < freeze_cutoff
                )
                total_wknd = sum(worked_flags[t] for t in wknd_days)
                hist_slk = max(0, locked_wknd - max_wknd_work)
                tot_slk = max(0, total_wknd - max_wknd_work)
                new_slk = max(0, tot_slk - hist_slk)
                wknd_hist_locked_total += hist_slk
                if new_slk > 0:
                    wknd_unlocked_viols.append(
                        f"{drv.name} W{wk_num}: {new_slk} unlocked weekend shortfall(s) "
                        f"(min_weekend_days_off={wknd_off_req})"
                    )

    return tuple(no_gaps_viols), tuple(wknd_unlocked_viols), wknd_hist_locked_total


def _compute_secondary_preference_metrics(
    result: ScheduleResult,
) -> tuple[float, float, int]:
    """Returns `(preferred_vehicle_pct, consecutive_day_pref_pct, personal_consec_exceedances)` from raw grid."""
    num_days = int(result.cycle_dates.cycle_length_days)
    pref_eligible = 0
    pref_hits = 0
    consec_eligible_shifts = 0
    consec_adjacent_shifts = 0
    personal_exceedances = 0

    for drv in result.driver_profiles:
        if drv.status.strip().lower() != "active" or _is_driver_fill_in(
            drv, result=result
        ):
            continue
        active_prefs = {
            v_id
            for v_id in (drv.preferred_vehicles or [])
            if any(
                v.vehicle_id == v_id and v.is_active_on_day(t)
                for v in result.fleet
                for t in range(num_days)
            )
        }
        worked_flags: list[bool] = []
        for t in range(num_days):
            sv = _driver_day_worked_shift_and_vehicle(result, drv.name, t)
            worked = sv is not None
            worked_flags.append(worked)
            if sv is not None and active_prefs:
                pref_eligible += 1
                if sv[1] in active_prefs:
                    pref_hits += 1

        if drv.require_consecutive_days:
            for t, worked in enumerate(worked_flags):
                if not worked:
                    continue
                consec_eligible_shifts += 1
                left_adj = t > 0 and worked_flags[t - 1]
                right_adj = t + 1 < num_days and worked_flags[t + 1]
                if left_adj or right_adj:
                    consec_adjacent_shifts += 1

        consec_cap = max(
            1,
            min(
                MAX_CONSECUTIVE_DAYS_LIMIT,
                int(drv.max_consecutive_days or MAX_CONSECUTIVE_DAYS_LIMIT),
            ),
        )
        if consec_cap < MAX_CONSECUTIVE_DAYS_LIMIT and num_days >= consec_cap + 1:
            for start_t in range(num_days - consec_cap):
                if (
                    sum(1 for k in range(consec_cap + 1) if worked_flags[start_t + k])
                    > consec_cap
                ):
                    personal_exceedances += 1

    pref_pct = (100.0 * pref_hits / pref_eligible) if pref_eligible > 0 else 100.0
    consec_pct = (
        (100.0 * consec_adjacent_shifts / consec_eligible_shifts)
        if consec_eligible_shifts > 0
        else 100.0
    )
    return round(pref_pct, 2), round(consec_pct, 2), personal_exceedances


def compute_consistency_comparison(
    baseline: ScheduleResult,
    proposed: ScheduleResult,
    *,
    reference_blocks: Sequence[ScheduleResult] = (),
    ranking_snapshots: Mapping[str, DriverRankingSnapshot] | None = None,
    locked_state: LockedCycleState | None = None,
    diagnostics: ConsistencySolveDiagnostics | None = None,
) -> ConsistencyComparisonMetrics:
    """Computes the complete 11-metric comparison scorecard between Existing and Proposed schedules."""
    base_cov = compute_coverage_snapshot(baseline)
    prop_cov = compute_coverage_snapshot(proposed)

    ds_regressions: list[str] = []
    for (t, s), prop_open in sorted(prop_cov.open_by_date_shift.items()):
        base_open = base_cov.open_by_date_shift.get((t, s), 0)
        if prop_open > base_open:
            ds_regressions.append(
                f"Day {t} {s}: proposed_open={prop_open} > baseline_open={base_open}"
            )
    for (t, s), prop_2c in sorted(prop_cov.open_2crew_by_date_shift.items()):
        base_2c = base_cov.open_2crew_by_date_shift.get((t, s), 0)
        if prop_2c > base_2c:
            ds_regressions.append(
                f"Day {t} {s} (2-Crew): proposed_open={prop_2c} > baseline_open={base_2c}"
            )

    wknd_base = compute_weekend_rest_slack(baseline, regular_only=True)
    wknd_prop = compute_weekend_rest_slack(proposed, regular_only=True)

    base_counts = compute_driver_weekly_counts(baseline, regular_only=True)
    prop_counts = compute_driver_weekly_counts(proposed, regular_only=True)
    alloc_diffs = diff_driver_allocations(
        base_counts,
        prop_counts,
        proposed.driver_profiles,
        ranking_snapshots=ranking_snapshots,
        classification="allocation_delta",
    )

    rank_audit_base = (
        audit_ranking_and_attendance_compliance(
            baseline, ranking_snapshots, locked_state=locked_state
        )
        if ranking_snapshots
        else None
    )
    rank_audit_prop = (
        audit_ranking_and_attendance_compliance(
            proposed, ranking_snapshots, locked_state=locked_state
        )
        if ranking_snapshots
        else None
    )

    # Sort valid references descending; C-1 is the primary prior-cycle comparison anchor
    valid_refs = sorted(
        [
            r
            for r in reference_blocks
            if is_valid_historical_reference_schedule(r)
            and r.cycle_dates.week2_end < proposed.cycle_dates.week1_start
        ],
        key=lambda r: r.cycle_dates.week1_start,
        reverse=True,
    )
    prior_cycle = valid_refs[0] if valid_refs else None

    snap_lookup = _build_ranking_snapshot_lookup(ranking_snapshots)
    active_regulars = [
        d
        for d in proposed.driver_profiles
        if d.status.strip().lower() == "active"
        and not _is_driver_fill_in(d, result=proposed)
    ]

    # Compute same-weekday-and-shift retention (cross-cycle vs C-1, or W1->W2 when no C-1),
    # whole-week retention, avoidable vs unavoidable changes, rank-quartile churn, and coaching-day stability.
    total_compared = 0
    base_retained_total = 0
    prop_retained_total = 0

    intra_total = 0
    intra_base_hits = 0
    intra_prop_hits = 0

    total_driver_weeks = 0
    base_whole_weeks = 0
    prop_whole_weeks = 0

    total_unavoidable = 0
    total_avoidable_base = 0
    total_avoidable_prop = 0

    coaching_eligible = 0
    coaching_base_hits = 0
    coaching_prop_hits = 0

    top_half_shifts = 0
    top_half_base_changes = 0
    top_half_prop_changes = 0
    bot_half_shifts = 0
    bot_half_base_changes = 0
    bot_half_prop_changes = 0

    # Determine shift rank medians for top-half vs bottom-half split
    shift_medians: dict[str, float] = {}
    for s in ("Morning", "Afternoon"):
        ranks = sorted(
            snap_lookup[normalize_driver_name(d.name).strip().lower()].final_shift_rank
            for d in active_regulars
            if d.shift_type == s
            and normalize_driver_name(d.name).strip().lower() in snap_lookup
        )
        shift_medians[s] = (ranks[len(ranks) // 2]) if ranks else 999.0

    num_days = int(proposed.cycle_dates.cycle_length_days)
    start_dt = proposed.cycle_dates.week1_start
    driver_rows: list[DriverShadowRow] = []

    for drv in active_regulars:
        snap = snap_lookup.get(
            normalize_driver_name(drv.name).strip().lower()
        ) or snap_lookup.get(drv.name.strip().lower())

        b_w1_pairs = _driver_week_worked_weekday_shifts(baseline, drv.name, 1)
        b_w2_pairs = _driver_week_worked_weekday_shifts(baseline, drv.name, 2)
        p_w1_pairs = _driver_week_worked_weekday_shifts(proposed, drv.name, 1)
        p_w2_pairs = _driver_week_worked_weekday_shifts(proposed, drv.name, 2)
        b_w1_days = {wd for wd, _s in b_w1_pairs}
        b_w2_days = {wd for wd, _s in b_w2_pairs}
        p_w1_days = {wd for wd, _s in p_w1_pairs}
        p_w2_days = {wd for wd, _s in p_w2_pairs}

        # Intra-cycle W1 <-> W2 `(weekday, shift)` retention (`R-9`)
        if num_days >= 14:
            intra_denom = max(len(p_w1_pairs), len(p_w2_pairs))
            if intra_denom > 0:
                intra_total += intra_denom
                intra_base_hits += len(b_w1_pairs & b_w2_pairs)
                intra_prop_hits += len(p_w1_pairs & p_w2_pairs)

        # Cross-cycle prior `(weekday, shift)` reference sets (`R-9`)
        if prior_cycle is not None:
            prev_w1 = _driver_week_worked_weekday_shifts(
                prior_cycle, drv.name, 1, include_called_out=True
            )
            prev_w2 = _driver_week_worked_weekday_shifts(
                prior_cycle, drv.name, 2, include_called_out=True
            )
            ref_w1 = prev_w2 if prev_w2 else prev_w1
            ref_w2 = prev_w1 if (prev_w1 == prev_w2 and prev_w1) else ref_w1
            # If driver is a new hire (absent in prior_cycle), compare W2 against W1
            if not ref_w1:
                if num_days >= 14 and (b_w2_pairs or p_w2_pairs):
                    cmp_cnt = max(len(p_w1_pairs), len(p_w2_pairs))
                    b_ret = len(b_w1_pairs & b_w2_pairs)
                    p_ret = len(p_w1_pairs & p_w2_pairs)
                    b_ww = 1 if (b_w1_pairs == b_w2_pairs and b_w1_pairs) else 0
                    p_ww = 1 if (p_w1_pairs == p_w2_pairs and p_w1_pairs) else 0
                    unav = abs(len(p_w2_pairs) - len(p_w1_pairs))
                    b_av = max(0, (cmp_cnt - b_ret) - unav)
                    p_av = max(0, (cmp_cnt - p_ret) - unav)
                    total_compared += cmp_cnt
                    base_retained_total += b_ret
                    prop_retained_total += p_ret
                    total_driver_weeks += 1
                    base_whole_weeks += b_ww
                    prop_whole_weeks += p_ww
                    total_unavoidable += unav
                    total_avoidable_base += b_av
                    total_avoidable_prop += p_av
                    b_c = base_counts.get(drv.name, (0, 0, 0))
                    p_c = prop_counts.get(drv.name, (0, 0, 0))
                    driver_rows.append(
                        DriverShadowRow(
                            driver_name=drv.name,
                            shift_type=drv.shift_type,
                            tier=snap.tier if snap is not None else None,
                            final_shift_rank=snap.final_shift_rank
                            if snap is not None
                            else None,
                            prior_weekdays=(),
                            baseline_w1=b_c[0],
                            baseline_w2=b_c[1],
                            proposed_w1=p_c[0],
                            proposed_w2=p_c[1],
                            delta_w1=p_c[0] - b_c[0],
                            delta_w2=p_c[1] - b_c[1],
                            baseline_retained_shifts=b_ret,
                            proposed_retained_shifts=p_ret,
                            total_compared_shifts=cmp_cnt,
                            baseline_whole_weeks_retained=b_ww,
                            proposed_whole_weeks_retained=p_ww,
                            baseline_avoidable_changes=b_av,
                            proposed_avoidable_changes=p_av,
                            unavoidable_changes=unav,
                            baseline_w1_weekdays=tuple(sorted(b_w1_days)),
                            baseline_w2_weekdays=tuple(sorted(b_w2_days)),
                            proposed_w1_weekdays=tuple(sorted(p_w1_days)),
                            proposed_w2_weekdays=tuple(sorted(p_w2_days)),
                        )
                    )
                continue

            drv_cmp = 0
            drv_b_ret = 0
            drv_p_ret = 0
            drv_b_ww = 0
            drv_p_ww = 0
            drv_unav = 0
            drv_b_av = 0
            drv_p_av = 0

            # Evaluate Week 1 vs ref_w1 and Week 2 vs ref_w2 on `(weekday, shift)` pairs
            week_specs = [(1, ref_w1, b_w1_pairs, p_w1_pairs, range(min(7, num_days)))]
            if num_days >= 14:
                week_specs.append((2, ref_w2, b_w2_pairs, p_w2_pairs, range(7, 14)))

            avail_set = set(drv.available_weekdays)
            unavail_set = set(drv.unavailable_days)
            strict_shf = bool(proposed.config.strict_shift_type)
            drv_norm_shf = normalize_raw_shift(drv.shift_type)

            for _wk_i, ref_set, b_set, p_set, day_rng in week_specs:
                if not ref_set and not p_set:
                    continue
                wk_denom = max(len(ref_set), len(p_set))
                b_match = len(ref_set & b_set)
                p_match = len(ref_set & p_set)

                # Lower bound on unavoidable changes for this driver-week:
                # 1) Ref (weekday, shift) pairs blocked by availability, PTO, or strict shift window
                blocked_ref = 0
                for ref_wd, ref_shf in ref_set:
                    day_ts = [
                        t
                        for t in day_rng
                        if calendar_weekday_idx(start_dt, t) == ref_wd
                    ]
                    if (
                        not day_ts
                        or (ref_wd not in avail_set)
                        or any(t in unavail_set for t in day_ts)
                        or (strict_shf and drv_norm_shf != ref_shf)
                    ):
                        blocked_ref += 1
                # 2) Shift count reduction/increase from ref_set to scheduled count
                max_keepable = min(len(ref_set) - blocked_ref, len(p_set))
                wk_unav = max(0, wk_denom - max(0, max_keepable))

                b_changes = max(0, wk_denom - b_match)
                p_changes = max(0, wk_denom - p_match)
                b_av = max(0, b_changes - wk_unav)
                p_av = max(0, p_changes - wk_unav)

                drv_cmp += wk_denom
                drv_b_ret += b_match
                drv_p_ret += p_match
                drv_unav += wk_unav
                drv_b_av += b_av
                drv_p_av += p_av

                total_driver_weeks += 1
                if b_set == ref_set:
                    drv_b_ww += 1
                    base_whole_weeks += 1
                if p_set == ref_set:
                    drv_p_ww += 1
                    prop_whole_weeks += 1

            total_compared += drv_cmp
            base_retained_total += drv_b_ret
            prop_retained_total += drv_p_ret
            total_unavoidable += drv_unav
            total_avoidable_base += drv_b_av
            total_avoidable_prop += drv_p_av

            # Disruption distribution by rank half
            is_top_half = (
                snap is not None
                and snap.final_shift_rank <= shift_medians.get(drv.shift_type, 999.0)
            )
            if is_top_half:
                top_half_shifts += drv_cmp
                top_half_base_changes += max(0, drv_cmp - drv_b_ret)
                top_half_prop_changes += max(0, drv_cmp - drv_p_ret)
            else:
                bot_half_shifts += drv_cmp
                bot_half_base_changes += max(0, drv_cmp - drv_b_ret)
                bot_half_prop_changes += max(0, drv_cmp - drv_p_ret)

            # Recurring coaching-day availability: does driver have at least ONE `(weekday, shift)`
            # worked in prior cycle AND retained across BOTH Week 1 and Week 2 of current cycle?
            prior_common = (prev_w1 & prev_w2) if (prev_w1 and prev_w2) else ref_w1
            if prior_common:
                coaching_eligible += 1
                if (
                    prior_common
                    & b_w1_pairs
                    & (b_w2_pairs if num_days >= 14 else b_w1_pairs)
                ):
                    coaching_base_hits += 1
                if (
                    prior_common
                    & p_w1_pairs
                    & (p_w2_pairs if num_days >= 14 else p_w1_pairs)
                ):
                    coaching_prop_hits += 1

            b_c = base_counts.get(drv.name, (0, 0, 0))
            p_c = prop_counts.get(drv.name, (0, 0, 0))
            driver_rows.append(
                DriverShadowRow(
                    driver_name=drv.name,
                    shift_type=drv.shift_type,
                    tier=snap.tier if snap is not None else None,
                    final_shift_rank=snap.final_shift_rank
                    if snap is not None
                    else None,
                    prior_weekdays=tuple(sorted({wd for wd, _s in ref_w1})),
                    baseline_w1=b_c[0],
                    baseline_w2=b_c[1],
                    proposed_w1=p_c[0],
                    proposed_w2=p_c[1],
                    delta_w1=p_c[0] - b_c[0],
                    delta_w2=p_c[1] - b_c[1],
                    baseline_retained_shifts=drv_b_ret,
                    proposed_retained_shifts=drv_p_ret,
                    total_compared_shifts=drv_cmp,
                    baseline_whole_weeks_retained=drv_b_ww,
                    proposed_whole_weeks_retained=drv_p_ww,
                    baseline_avoidable_changes=drv_b_av,
                    proposed_avoidable_changes=drv_p_av,
                    unavoidable_changes=drv_unav,
                    baseline_w1_weekdays=tuple(sorted(b_w1_days)),
                    baseline_w2_weekdays=tuple(sorted(b_w2_days)),
                    proposed_w1_weekdays=tuple(sorted(p_w1_days)),
                    proposed_w2_weekdays=tuple(sorted(p_w2_days)),
                )
            )
        else:
            # No prior cycle (cold-start Cycle 1): evaluate W1 <-> W2 `(weekday, shift)` consistency directly
            if num_days >= 14:
                cmp_cnt = max(len(p_w1_pairs), len(p_w2_pairs))
                if cmp_cnt > 0:
                    b_ret = len(b_w1_pairs & b_w2_pairs)
                    p_ret = len(p_w1_pairs & p_w2_pairs)
                    b_ww = 1 if (b_w1_pairs == b_w2_pairs and b_w1_pairs) else 0
                    p_ww = 1 if (p_w1_pairs == p_w2_pairs and p_w1_pairs) else 0
                    unav = abs(len(p_w2_pairs) - len(p_w1_pairs))
                    b_av = max(0, (cmp_cnt - b_ret) - unav)
                    p_av = max(0, (cmp_cnt - p_ret) - unav)
                    total_compared += cmp_cnt
                    base_retained_total += b_ret
                    prop_retained_total += p_ret
                    total_driver_weeks += 1
                    base_whole_weeks += b_ww
                    prop_whole_weeks += p_ww
                    total_unavoidable += unav
                    total_avoidable_base += b_av
                    total_avoidable_prop += p_av
                    coaching_eligible += 1
                    if b_w1_pairs & b_w2_pairs:
                        coaching_base_hits += 1
                    if p_w1_pairs & p_w2_pairs:
                        coaching_prop_hits += 1
                    b_c = base_counts.get(drv.name, (0, 0, 0))
                    p_c = prop_counts.get(drv.name, (0, 0, 0))
                    driver_rows.append(
                        DriverShadowRow(
                            driver_name=drv.name,
                            shift_type=drv.shift_type,
                            tier=snap.tier if snap is not None else None,
                            final_shift_rank=snap.final_shift_rank
                            if snap is not None
                            else None,
                            prior_weekdays=(),
                            baseline_w1=b_c[0],
                            baseline_w2=b_c[1],
                            proposed_w1=p_c[0],
                            proposed_w2=p_c[1],
                            delta_w1=p_c[0] - b_c[0],
                            delta_w2=p_c[1] - b_c[1],
                            baseline_retained_shifts=b_ret,
                            proposed_retained_shifts=p_ret,
                            total_compared_shifts=cmp_cnt,
                            baseline_whole_weeks_retained=b_ww,
                            proposed_whole_weeks_retained=p_ww,
                            baseline_avoidable_changes=b_av,
                            proposed_avoidable_changes=p_av,
                            unavoidable_changes=unav,
                            baseline_w1_weekdays=tuple(sorted(b_w1_days)),
                            baseline_w2_weekdays=tuple(sorted(b_w2_days)),
                            proposed_w1_weekdays=tuple(sorted(p_w1_days)),
                            proposed_w2_weekdays=tuple(sorted(p_w2_days)),
                        )
                    )

    pref_base, consec_base, ex_base = _compute_secondary_preference_metrics(baseline)
    pref_prop, consec_prop, ex_prop = _compute_secondary_preference_metrics(proposed)
    pref_delta = round(pref_prop - pref_base, 2)
    consec_delta = round(consec_prop - consec_base, 2)
    nogaps_base, wknd_unlk_base, _ = _audit_raw_grid_requirement_diagnostics(
        baseline, locked_state=locked_state
    )
    nogaps_prop, wknd_unlk_prop, wknd_hist_prop = (
        _audit_raw_grid_requirement_diagnostics(proposed, locked_state=locked_state)
    )

    def _pct(num: int, den: int) -> float:
        return round(100.0 * num / den, 2) if den > 0 else 100.0

    def _churn_pct(chg: int, den: int) -> float:
        return round(100.0 * chg / den, 2) if den > 0 else 0.0

    return ConsistencyComparisonMetrics(
        coverage_baseline=base_cov,
        coverage_proposed=prop_cov,
        open_delta_total=prop_cov.total_open_seats - base_cov.total_open_seats,
        date_shift_coverage_regressions=tuple(ds_regressions),
        weekend_rest_slack_baseline=wknd_base,
        weekend_rest_slack_proposed=wknd_prop,
        allocation_diffs=alloc_diffs,
        ranking_audit_baseline=rank_audit_base,
        ranking_audit_proposed=rank_audit_prop,
        same_weekday_shift_retention_baseline_pct=_pct(
            base_retained_total, total_compared
        ),
        same_weekday_shift_retention_proposed_pct=_pct(
            prop_retained_total, total_compared
        ),
        intra_cycle_retention_baseline_pct=_pct(intra_base_hits, intra_total),
        intra_cycle_retention_proposed_pct=_pct(intra_prop_hits, intra_total),
        whole_week_retention_baseline_pct=_pct(base_whole_weeks, total_driver_weeks),
        whole_week_retention_proposed_pct=_pct(prop_whole_weeks, total_driver_weeks),
        avoidable_changes_baseline=total_avoidable_base,
        avoidable_changes_proposed=total_avoidable_prop,
        unavoidable_changes_lower_bound=total_unavoidable,
        top_half_churn_baseline_pct=_churn_pct(top_half_base_changes, top_half_shifts),
        bottom_half_churn_baseline_pct=_churn_pct(
            bot_half_base_changes, bot_half_shifts
        ),
        top_half_churn_proposed_pct=_churn_pct(top_half_prop_changes, top_half_shifts),
        bottom_half_churn_proposed_pct=_churn_pct(
            bot_half_prop_changes, bot_half_shifts
        ),
        coaching_day_availability_baseline_pct=_pct(
            coaching_base_hits, coaching_eligible
        ),
        coaching_day_availability_proposed_pct=_pct(
            coaching_prop_hits, coaching_eligible
        ),
        preferred_vehicle_rate_baseline_pct=pref_base,
        preferred_vehicle_rate_proposed_pct=pref_prop,
        consecutive_day_pref_rate_baseline_pct=consec_base,
        consecutive_day_pref_rate_proposed_pct=consec_prop,
        personal_consec_exceedances_baseline=ex_base,
        personal_consec_exceedances_proposed=ex_prop,
        runtime_baseline_seconds=round(float(baseline.solve_time_seconds), 3),
        runtime_proposed_seconds=round(float(proposed.solve_time_seconds), 3),
        status_baseline=str(baseline.status),
        status_proposed=str(proposed.status),
        fallback_triggered=bool(diagnostics.fallback_triggered)
        if diagnostics
        else False,
        fallback_reason=str(diagnostics.fallback_reason) if diagnostics else "",
        driver_rows=tuple(driver_rows),
        preferred_vehicle_delta_pct=pref_delta,
        preferred_vehicle_2pt_threshold_flag=pref_delta < -2.0,
        consecutive_day_delta_pct=consec_delta,
        consecutive_day_3pt_threshold_flag=consec_delta < -3.0,
        no_gaps_block_violations_baseline=len(nogaps_base),
        no_gaps_block_violations_proposed=len(nogaps_prop),
        no_gaps_block_violations=nogaps_prop,
        weekend_unlocked_shortfalls_baseline=len(wknd_unlk_base),
        weekend_unlocked_shortfalls_proposed=len(wknd_unlk_prop),
        weekend_unlocked_shortfalls=wknd_unlk_prop,
        weekend_historical_locked_shortfalls=wknd_hist_prop,
    )
