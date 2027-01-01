"""Hybrid Approach B + Runtime Baseline-Verified Staged CP-SAT Consistency Solver (`D-016`).

Zero Streamlit imports and zero SQLAlchemy/DB imports.

Implements the approved 5-stage optimization hierarchy strengthened by Mandatory Amendments #1, #2, and #3:
- Pre-flight Amendment #2 validation: fails closed on missing, incomplete, or invalid ranking inputs
  when Rank-Prioritized mode is expected (never silently substituting Legacy Fair-Share).
- Unmodified existing-solver baseline (Pass 1 + Pass 2 Fill-In) for identical inputs.
- Approach B Phase 1 (Vehicle-Free exact network-flow model, ~14x fewer booleans):
    Stage 1  — Maximum vehicle shift coverage (`min sum(u_1 + u_2)`).
    Stage 2  — Weekend rest protection (`min sum(wknd_slack)`).
    Stage 3A — Pure ranking, attendance tiers, and individual weekly shift allocations
               (zero preferred-vehicle, consecutive-day, or consistency interference).
  Enforces Amendment #2 (never extracts Stage 2 allocations on Stage 3A failure/timeout;
  independently verifies Stage 3A FEASIBLE ranking compliance) and Amendment #3 (explicitly
  detects and records any Stage 3A vs. baseline allocation anomalies; preserves baseline
  individual `(w1, w2)` allocations via hybrid baseline lock until policy changes are approved).
- Approach B Phase 2 (Fresh clean model with per-date/shift/crew coverage locks, weekend rest lock,
  and exact individual `(w1, w2)` locks):
    Stage 3B — Week-to-week working-day consistency (2-cycle calendar-weekday affinity + W1<->W2).
    Stage 3C — Two-step secondary polish (3C-1 instant exact vehicle map + 3C-2 joint secondary
               polish with `consistency >= C*` locked, leaving `weight_vehicle_consistency` untouched).
- Pass 2 Fill-In isolation on remaining Pass 1 OPEN seats with reserved time budget.
- Post-Pass-2 Final Protection Verification Gate (Amendments #1, #2, #3): verifies FINAL coverage
  (total, per-date, per-date-shift, 2-crew, vacancy distribution, Pass 2 completion), weekend rest,
  individual `(w1, w2, 2wk)` allocations, ranking compliance, and all hard guardrails against the
  unmodified baseline; falls back automatically to the validated baseline on any violation or failure.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from ortools.sat.python import cp_model

from src.default_data import ACTIVE_VEHICLES, CONTROL_PANEL_REFERENCE_MATRIX
from src.mid_cycle_freeze import (
    LockedCycleState,
    _build_ranking_snapshot_lookup,
    calendar_weekday_idx,
)
from src.models import (
    MAX_CONSECUTIVE_DAYS_LIMIT,
    OPEN_SHIFT_LABEL,
    CycleDateConfig,
    DriverProfile,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
    _is_open_or_unassigned_cell,
    _shift_key_for_seat,
    is_worked_driver_lookup_entry,
    normalize_driver_name,
    normalize_raw_shift,
)
from src.ranking_engine import DriverRankingSnapshot
from src.schedule_consistency import (
    CONSISTENCY_INTRA_CYCLE_PAIR_WEIGHT,
    CONSISTENCY_SAME_CYCLE_KEEP_WEIGHT,
    RANK_TIEBREAK_MAX_EXTRA,
    RANK_TIEBREAK_MIN_SCALE,
    STATUS_CONSISTENCY_ABORTED,
    AllocationDifference,
    ConsistencySolveDiagnostics,
    DriverWeekdayAffinityProfile,
    RankInversionFinding,
    _check_hard_schedule_guardrails,
    audit_ranking_and_attendance_compliance,
    build_weekday_affinity_profile,
    compute_coverage_snapshot,
    compute_driver_weekly_counts,
    compute_requirement_limited_shortfalls,
    compute_weekend_rest_slack,
    diff_driver_allocations,
    is_solution_status,
    validate_ranking_inputs_for_consistency,
    verify_final_schedule_protection,
)
from src.serialization import _rebuild_assignments_and_lookups_from_grid

logger = logging.getLogger(__name__)

_SHIFTS_TUPLE: tuple[str, str] = ("Morning", "Afternoon")
_DEFAULT_CP_SAT_SEED: int = 42


def _status_name_clean(status_code: int) -> str:
    if status_code == cp_model.OPTIMAL:
        return "OPTIMAL"
    if status_code == cp_model.FEASIBLE:
        return "FEASIBLE"
    if status_code == cp_model.INFEASIBLE:
        return "INFEASIBLE"
    if status_code == cp_model.MODEL_INVALID:
        return "MODEL_INVALID"
    if status_code == cp_model.UNKNOWN:
        return "UNKNOWN"
    return f"STATUS_{status_code}"


def compute_consistency_baseline_budget(total_time_budget: float) -> float:
    """Computes the shared baseline solver budget for both live and shadow consistency runs (`F-08`).

    Reserves at least 45% of `total_time_budget` (capped at `8.25s` baseline on `>= 15s` runs)
    for fast vehicle-free Stages 1–3B, Stage 3C polish, and Pass 2 Fill-In so total wall-clock
    strictly tracks `config.time_limit_seconds` without inventing extra post-baseline seconds.
    """
    clean_total = max(0.2, float(total_time_budget))
    return round(min(clean_total * 0.55, 8.25), 3)


def _run_cp_sat_stage(
    stage_name: str,
    model: cp_model.CpModel,
    *,
    time_limit_seconds: float,
    num_search_workers: int,
    random_seed: int | None = None,
) -> tuple[int, cp_model.CpSolver]:
    """Single centralized CP-SAT execution seam for all consistency stages (cleanly testable)."""
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = max(0.05, float(time_limit_seconds))
    workers = max(1, int(num_search_workers))
    solver.parameters.num_search_workers = workers
    solver.parameters.random_seed = (
        _DEFAULT_CP_SAT_SEED if random_seed is None else int(random_seed)
    )
    if stage_name == "stage_3c2" and workers > 1:
        solver.parameters.interleave_search = True
    status = int(solver.Solve(model))
    return status, solver


def add_hard_driver_weekend_and_no_gaps_constraints(
    model: cp_model.CpModel,
    *,
    work_by_day: Mapping[int, cp_model.IntVar],
    drv: DriverProfile,
    cycle_dates: CycleDateConfig,
    locked_state: LockedCycleState,
    var_prefix: str,
) -> tuple[int, dict[int, cp_model.IntVar]]:
    """Enforces Decision 1 / R-7 hard weekend-rest and No-Gaps block-start limits for one active driver."""
    num_days = int(cycle_dates.cycle_length_days)
    freeze_cutoff = locked_state.freeze_cutoff
    start_dt = cycle_dates.week1_start

    # 1. Hard min_weekend_days_off per scheduling week (preserving locked historical work without new slack)
    wknd_off_req = max(0, min(2, int(drv.min_weekend_days_off)))
    if wknd_off_req > 0:
        max_wknd_work = 2 - wknd_off_req
        for wk_start in range(0, num_days, 7):
            wk_days = range(wk_start, min(wk_start + 7, num_days))
            wknd_days = [
                t for t in wk_days if calendar_weekday_idx(start_dt, t) in (0, 6)
            ]
            if not wknd_days or not any(t >= freeze_cutoff for t in wknd_days):
                continue
            locked_wknd = sum(
                int(locked_state.locked_driver_work.get((drv.name, t), 0))
                for t in wknd_days
                if t < freeze_cutoff
            )
            model.add(
                sum(work_by_day[t] for t in wknd_days)
                <= max(max_wknd_work, locked_wknd)
            )

    # 2. Hard require_consecutive_days ("No Gaps"): <= max(1, locked_starts_wk) block starts per week
    worked_yesterday = 0
    start_vars: dict[int, cp_model.IntVar] = {}
    if bool(drv.require_consecutive_days) and num_days > 0:
        worked_yesterday = (
            1
            if int(
                locked_state.worked_day_before_cycle.get(
                    drv.name,
                    1
                    if int(locked_state.prior_cycle_trailing_streak.get(drv.name, 0))
                    > 0
                    else 0,
                )
            )
            > 0
            else 0
        )
        for t in range(num_days):
            st_var = model.new_bool_var(f"{var_prefix}_bstart_t{t}")
            start_vars[t] = st_var
            w_t = work_by_day[t]
            if t == 0:
                if worked_yesterday == 1:
                    model.add(st_var == 0)
                else:
                    model.add(st_var == w_t)
            else:
                prev_w = work_by_day[t - 1]
                model.add(st_var >= w_t - prev_w)
                model.add(st_var <= w_t)
                model.add(st_var <= 1 - prev_w)

        for wk_start in range(0, num_days, 7):
            wk_days = range(wk_start, min(wk_start + 7, num_days))
            if not any(t >= freeze_cutoff for t in wk_days):
                continue
            locked_starts_wk = 0
            for t in wk_days:
                if t >= freeze_cutoff:
                    break
                lw_t = int(locked_state.locked_driver_work.get((drv.name, t), 0))
                prev_lw = (
                    worked_yesterday
                    if t == 0
                    else int(locked_state.locked_driver_work.get((drv.name, t - 1), 0))
                )
                if lw_t == 1 and prev_lw == 0:
                    locked_starts_wk += 1
            model.add(sum(start_vars[t] for t in wk_days) <= max(1, locked_starts_wk))

    return worked_yesterday, start_vars


@dataclass
class _VehicleFreeCoreModel:
    """Exact network-flow vehicle-free CP-SAT model (~14x fewer boolean variables than x-model)."""

    model: cp_model.CpModel
    work_s: dict[tuple[int, int, str], cp_model.IntVar]
    work: dict[tuple[int, int], cp_model.IntVar]
    u_1: dict[tuple[int, str], cp_model.IntVar]
    u_2: dict[tuple[int, str], cp_model.IntVar]
    q_crew: dict[tuple[int, str], cp_model.IntVar]
    q_solo: dict[tuple[int, str], cp_model.IntVar]
    unfilled_all: list[cp_model.IntVar]
    unfilled_by_shift: dict[str, list[cp_model.IntVar]]
    wknd_slack_vars: list[cp_model.IntVar]
    w1_exprs: dict[int, Any]
    w2_exprs: dict[int, Any]
    tot_exprs: dict[int, Any]


def _build_vehicle_free_core_model(
    *,
    fleet: Sequence[VehicleSpec],
    drivers: Sequence[DriverProfile],
    cycle_dates: CycleDateConfig,
    config: SolverConfig,
    locked_state: LockedCycleState,
    veh_crew_sizes: Mapping[str, int],
    drv_qualified: Mapping[str, bool],
    drv_fill_in: Mapping[str, bool],
    scaled_targets: Mapping[str, tuple[int, int, int]],
    rank_mode_active: bool,
    include_weekend_slack: bool,
) -> _VehicleFreeCoreModel:
    """Builds exact vehicle-free feasibility skeleton (`work_s`, `work`, `u_1`, `u_2`, `q_crew`, `q_solo`)."""
    model = cp_model.CpModel()
    num_days = int(cycle_dates.cycle_length_days)
    freeze_cutoff = locked_state.freeze_cutoff

    work_s: dict[tuple[int, int, str], cp_model.IntVar] = {}
    work: dict[tuple[int, int], cp_model.IntVar] = {}
    for d_idx in range(len(drivers)):
        for t in range(num_days):
            work[(d_idx, t)] = model.new_bool_var(f"vf_work_d{d_idx}_t{t}")
            for s in _SHIFTS_TUPLE:
                work_s[(d_idx, t, s)] = model.new_bool_var(f"vf_ws_d{d_idx}_t{t}_{s}")
            model.add(
                work[(d_idx, t)]
                == work_s[(d_idx, t, "Morning")] + work_s[(d_idx, t, "Afternoon")]
            )

    # Hard single-shift/day, locked days, inactive/fill-in, availability, PTO, and shift-window clamps
    for d_idx, drv in enumerate(drivers):
        is_act = drv.status.strip().lower() == "active"
        is_fill = drv_fill_in.get(drv.name, False)
        avail_set = set(drv.available_weekdays)
        unavail_set = set(drv.unavailable_days)

        for t in range(num_days):
            if t < freeze_cutoff:
                locked_w = int(locked_state.locked_driver_work.get((drv.name, t), 0))
                if locked_w == 1:
                    l_shf, _l_veh = locked_state.locked_driver_shift_veh.get(
                        (drv.name, t), ("Morning", "—")
                    )
                    norm_l_shf = normalize_raw_shift(l_shf)
                    for s in _SHIFTS_TUPLE:
                        model.add(
                            work_s[(d_idx, t, s)] == (1 if s == norm_l_shf else 0)
                        )
                else:
                    for s in _SHIFTS_TUPLE:
                        model.add(work_s[(d_idx, t, s)] == 0)
            else:
                day_wkday = calendar_weekday_idx(cycle_dates.week1_start, t)
                blocked_day = (
                    (not is_act)
                    or is_fill
                    or (day_wkday not in avail_set)
                    or (t in unavail_set)
                )
                for s in _SHIFTS_TUPLE:
                    if blocked_day or (
                        config.strict_shift_type
                        and normalize_raw_shift(drv.shift_type) != s
                    ):
                        model.add(work_s[(d_idx, t, s)] == 0)

    # Exact network-flow seat coverage equations per unlocked (t, s)
    u_1: dict[tuple[int, str], cp_model.IntVar] = {}
    u_2: dict[tuple[int, str], cp_model.IntVar] = {}
    q_crew: dict[tuple[int, str], cp_model.IntVar] = {}
    q_solo: dict[tuple[int, str], cp_model.IntVar] = {}
    unfilled_all: list[cp_model.IntVar] = []
    unfilled_by_shift: dict[str, list[cp_model.IntVar]] = {
        "Morning": [],
        "Afternoon": [],
    }

    qual_indices = [
        idx
        for idx, d in enumerate(drivers)
        if d.status.strip().lower() == "active"
        and not drv_fill_in.get(d.name, False)
        and drv_qualified.get(d.name, False)
    ]
    unqual_indices = [
        idx
        for idx, d in enumerate(drivers)
        if d.status.strip().lower() == "active"
        and not drv_fill_in.get(d.name, False)
        and not drv_qualified.get(d.name, False)
    ]

    for t in range(freeze_cutoff, num_days):
        s1_seats = sum(
            1
            for v in fleet
            if v.is_active_on_day(t) and veh_crew_sizes.get(v.vehicle_id, 1) == 1
        )
        s2_seats = sum(
            2
            for v in fleet
            if v.is_active_on_day(t) and veh_crew_sizes.get(v.vehicle_id, 1) == 2
        )
        for s in _SHIFTS_TUPLE:
            u1_v = model.new_int_var(0, s1_seats, f"vf_u1_t{t}_{s}")
            u2_v = model.new_int_var(0, s2_seats, f"vf_u2_t{t}_{s}")
            qc_v = model.new_int_var(0, s2_seats, f"vf_qc_t{t}_{s}")
            qs_v = model.new_int_var(0, s1_seats, f"vf_qs_t{t}_{s}")
            u_1[(t, s)] = u1_v
            u_2[(t, s)] = u2_v
            q_crew[(t, s)] = qc_v
            q_solo[(t, s)] = qs_v
            unfilled_all.extend((u1_v, u2_v))
            unfilled_by_shift[s].extend((u1_v, u2_v))

            qual_work = sum(work_s[(d_idx, t, s)] for d_idx in qual_indices)
            unqual_work = sum(work_s[(d_idx, t, s)] for d_idx in unqual_indices)
            model.add(qc_v + qs_v == qual_work)
            model.add(qc_v + u2_v == s2_seats)
            model.add(qs_v + unqual_work + u1_v == s1_seats)

    # Hard weekly ceilings, hard 6-day consecutive limits (intra & cross-cycle), optional weekend slack
    w1_exprs: dict[int, Any] = {}
    w2_exprs: dict[int, Any] = {}
    tot_exprs: dict[int, Any] = {}
    wknd_slack_vars: list[cp_model.IntVar] = []

    unlocked_w1_days = [t for t in range(min(7, freeze_cutoff), min(7, num_days))]
    unlocked_w2_days = [t for t in range(max(7, freeze_cutoff), min(14, num_days))]

    for d_idx, drv in enumerate(drivers):
        if drv.status.strip().lower() != "active" or drv_fill_in.get(drv.name, False):
            continue
        locked_w1 = int(locked_state.locked_w1_counts.get(drv.name, 0))
        locked_w2 = int(locked_state.locked_w2_counts.get(drv.name, 0))
        locked_2wk = int(locked_state.locked_2wk_counts.get(drv.name, 0))

        w1_sum = locked_w1 + sum(work[(d_idx, t)] for t in unlocked_w1_days)
        w2_sum = locked_w2 + sum(work[(d_idx, t)] for t in unlocked_w2_days)
        tot_sum = locked_2wk + sum(
            work[(d_idx, t)] for t in range(freeze_cutoff, num_days)
        )
        w1_exprs[d_idx] = w1_sum
        w2_exprs[d_idx] = w2_sum
        tot_exprs[d_idx] = tot_sum

        _eff_2wk, eff_target_w1, eff_target_w2 = scaled_targets[drv.name]
        if rank_mode_active:
            base_max = max(0, int(drv.max_wkly))
            model.add(w1_sum <= min(7, max(base_max, locked_w1)))
            if num_days > 7:
                model.add(w2_sum <= min(num_days - 7, max(base_max, locked_w2)))
        else:
            eff_max_w1 = max(int(drv.max_wkly), locked_w1, eff_target_w1)
            eff_max_w2 = max(int(drv.max_wkly), locked_w2, eff_target_w2)
            model.add(w1_sum <= min(7, eff_max_w1))
            if num_days > 7:
                model.add(w2_sum <= min(num_days - 7, eff_max_w2))

        # Hard 6-day consecutive limit (intra-cycle & cross-cycle boundary)
        window_len = MAX_CONSECUTIVE_DAYS_LIMIT + 1
        if num_days >= window_len:
            for start_t in range(num_days - window_len + 1):
                end_t = start_t + window_len - 1
                if end_t >= freeze_cutoff:
                    model.add(
                        sum(work[(d_idx, start_t + k)] for k in range(window_len))
                        <= MAX_CONSECUTIVE_DAYS_LIMIT
                    )

        prior_streak = int(locked_state.prior_cycle_trailing_streak.get(drv.name, 0))
        if prior_streak > 0:
            rem_allowed = max(0, MAX_CONSECUTIVE_DAYS_LIMIT - prior_streak)
            span_in_cur = rem_allowed + 1
            if span_in_cur <= num_days and (span_in_cur - 1) >= freeze_cutoff:
                model.add(
                    sum(work[(d_idx, t)] for t in range(span_in_cur)) <= rem_allowed
                )

        pre_cutoff_streak = int(
            locked_state.pre_cutoff_consecutive_streak.get(drv.name, 0)
        )
        if pre_cutoff_streak >= MAX_CONSECUTIVE_DAYS_LIMIT and freeze_cutoff < num_days:
            model.add(work[(d_idx, freeze_cutoff)] == 0)

        add_hard_driver_weekend_and_no_gaps_constraints(
            model,
            work_by_day={t: work[(d_idx, t)] for t in range(num_days)},
            drv=drv,
            cycle_dates=cycle_dates,
            locked_state=locked_state,
            var_prefix=f"vf_d{d_idx}",
        )

        if include_weekend_slack:
            wknd_off_req = max(0, min(2, int(drv.min_weekend_days_off)))
            if wknd_off_req > 0:
                max_wknd_work = 2 - wknd_off_req
                w1_wknd_days = [
                    t
                    for t in range(min(7, num_days))
                    if calendar_weekday_idx(cycle_dates.week1_start, t) in (0, 6)
                ]
                if len(w1_wknd_days) > max_wknd_work and any(
                    t >= freeze_cutoff for t in w1_wknd_days
                ):
                    locked_wknd_w1 = sum(
                        int(locked_state.locked_driver_work.get((drv.name, t), 0))
                        for t in w1_wknd_days
                        if t < freeze_cutoff
                    )
                    w1_slk = model.new_int_var(
                        0, len(w1_wknd_days), f"vf_wknd_w1_d{d_idx}"
                    )
                    model.add(
                        sum(work[(d_idx, t)] for t in w1_wknd_days)
                        - max(max_wknd_work, locked_wknd_w1)
                        <= w1_slk
                    )
                    wknd_slack_vars.append(w1_slk)
                if num_days > 7:
                    w2_wknd_days = [
                        t
                        for t in range(7, min(14, num_days))
                        if calendar_weekday_idx(cycle_dates.week1_start, t) in (0, 6)
                    ]
                    if len(w2_wknd_days) > max_wknd_work and any(
                        t >= freeze_cutoff for t in w2_wknd_days
                    ):
                        locked_wknd_w2 = sum(
                            int(locked_state.locked_driver_work.get((drv.name, t), 0))
                            for t in w2_wknd_days
                            if t < freeze_cutoff
                        )
                        w2_slk = model.new_int_var(
                            0, len(w2_wknd_days), f"vf_wknd_w2_d{d_idx}"
                        )
                        model.add(
                            sum(work[(d_idx, t)] for t in w2_wknd_days)
                            - max(max_wknd_work, locked_wknd_w2)
                            <= w2_slk
                        )
                        wknd_slack_vars.append(w2_slk)

    return _VehicleFreeCoreModel(
        model=model,
        work_s=work_s,
        work=work,
        u_1=u_1,
        u_2=u_2,
        q_crew=q_crew,
        q_solo=q_solo,
        unfilled_all=unfilled_all,
        unfilled_by_shift=unfilled_by_shift,
        wknd_slack_vars=wknd_slack_vars,
        w1_exprs=w1_exprs,
        w2_exprs=w2_exprs,
        tot_exprs=tot_exprs,
    )


def _evaluate_stage_3a_score_from_counts(
    weekly_counts: Mapping[str, tuple[int, int, int]],
    *,
    drivers: Sequence[DriverProfile],
    drv_fill_in: Mapping[str, bool],
    locked_state: LockedCycleState,
    num_days: int,
    config: SolverConfig,
    scaled_targets: Mapping[str, tuple[int, int, int]],
    snap_lookup: Mapping[str, DriverRankingSnapshot],
    rank_mode_active: bool,
    rank_shift_bonus_by_driver: Mapping[str, int],
) -> int:
    """Evaluates the exact pure Stage 3A allocation objective on any `(w1, w2, tot)` map."""
    total_score = 0
    max_30d = max(
        (
            int(d.last_30_days_shifts)
            for d in drivers
            if not drv_fill_in.get(d.name, False)
        ),
        default=16,
    )
    for drv in drivers:
        if drv.status.strip().lower() != "active" or drv_fill_in.get(drv.name, False):
            continue
        w1, w2, tot = weekly_counts.get(drv.name, (0, 0, 0))
        locked_w1 = int(locked_state.locked_w1_counts.get(drv.name, 0))
        locked_w2 = int(locked_state.locked_w2_counts.get(drv.name, 0))
        eff_target_2wk, eff_target_w1, eff_target_w2 = scaled_targets[drv.name]

        dev_2wk = abs(tot - eff_target_2wk)
        dev_w1 = abs(w1 - eff_target_w1)
        dev_w2 = abs(w2 - eff_target_w2)

        if rank_mode_active:
            snap = snap_lookup.get(
                normalize_driver_name(drv.name).strip().lower()
            ) or snap_lookup.get(drv.name.strip().lower())
            base_max = max(0, int(drv.max_wkly))
            base_min = min(base_max, max(0, int(drv.min_wkly)))
            if snap is not None:
                drv_hard_min = max(0, min(base_max, int(snap.hard_min_wkly)))
                drv_eff_min = max(drv_hard_min, min(base_max, int(snap.eff_min_wkly)))
                drv_eff_max = max(drv_eff_min, min(base_max, int(snap.eff_max_wkly)))
            else:
                drv_hard_min = max(0, min(base_min, int(drv.hard_min_wkly)))
                drv_eff_min = base_min
                drv_eff_max = base_max

            hard_ceil_w1 = min(7, max(base_max, locked_w1))
            soft_max_w1 = max(drv_eff_max, locked_w1)
            w_t2 = max(0, int(config.weight_tier2_soft_max_excess))
            if w_t2 > 0 and soft_max_w1 < hard_ceil_w1:
                total_score -= max(0, w1 - soft_max_w1) * w_t2
            w_hf = max(0, int(config.weight_hard_floor_shortfall))
            hf_w1 = min(drv_hard_min, hard_ceil_w1)
            if w_hf > 0 and hf_w1 > 0:
                total_score -= max(0, hf_w1 - w1) * w_hf
            w_sm = max(0, int(config.weight_soft_min_shortfall))
            sm_w1 = min(drv_eff_min, hard_ceil_w1)
            if w_sm > 0 and sm_w1 > 0:
                total_score -= max(0, sm_w1 - w1) * w_sm

            if num_days > 7:
                hard_ceil_w2 = min(num_days - 7, max(base_max, locked_w2))
                soft_max_w2 = max(drv_eff_max, locked_w2)
                if w_t2 > 0 and soft_max_w2 < hard_ceil_w2:
                    total_score -= max(0, w2 - soft_max_w2) * w_t2
                hf_w2 = min(drv_hard_min, hard_ceil_w2)
                if w_hf > 0 and hf_w2 > 0:
                    total_score -= max(0, hf_w2 - w2) * w_hf
                sm_w2 = min(drv_eff_min, hard_ceil_w2)
                if w_sm > 0 and sm_w2 > 0:
                    total_score -= max(0, sm_w2 - w2) * w_sm

            sharp_mult = 2 if config.enforce_exact_weekly_targets else 1
            w_2wk = min(
                12_000, max(4_500, int(config.weight_2wk_variance) * 4) * sharp_mult
            )
            w_wk_split = (
                12_000
                if config.enforce_exact_weekly_targets
                else min(
                    8_000, max(2_200, int(config.weight_weekly_split_variance) * 8)
                )
            )
            total_score -= dev_2wk * w_2wk
            total_score -= (dev_2wk * dev_2wk) * (2_000 * sharp_mult)
            total_score -= (dev_w1 + dev_w2) * w_wk_split
            total_score -= (dev_w1 * dev_w1 + dev_w2 * dev_w2) * 1_000
            rank_bonus = rank_shift_bonus_by_driver.get(drv.name, 0)
            if rank_bonus > 0:
                total_score += tot * rank_bonus
        else:
            eff_min_w1 = min(int(drv.min_wkly), eff_target_w1)
            eff_min_w2 = min(int(drv.min_wkly), eff_target_w2)
            if eff_min_w1 > 0:
                total_score -= max(0, eff_min_w1 - w1) * 35_000
            if num_days > 7 and eff_min_w2 > 0:
                total_score -= max(0, eff_min_w2 - w2) * 35_000
            boost_mult = 2 if drv.priority_boost else 1
            sharp_mult = 4 if config.enforce_exact_weekly_targets else 1
            w_2wk = (
                max(4_500, int(config.weight_2wk_variance) * 4)
                * boost_mult
                * sharp_mult
            )
            w_wk_split = (
                250_000
                if config.enforce_exact_weekly_targets
                else max(2_200, int(config.weight_weekly_split_variance) * 8)
                * boost_mult
            )
            total_score -= dev_2wk * w_2wk
            total_score -= (dev_2wk * dev_2wk) * (3_500 * sharp_mult)
            total_score -= (dev_w1 + dev_w2) * w_wk_split
            total_score -= (dev_w1 * dev_w1 + dev_w2 * dev_w2) * 1_500
            if drv.priority_boost:
                total_score += tot * min(600, int(config.weight_priority_boost_bonus))
            equity_gap = max(0, max_30d - int(drv.last_30_days_shifts))
            if equity_gap > 0:
                total_score += tot * min(
                    500,
                    equity_gap * max(10, int(config.weight_30d_equity_bonus) // 6),
                )
    return total_score


def _add_stage_3a_allocation_terms(
    core: _VehicleFreeCoreModel,
    *,
    drivers: Sequence[DriverProfile],
    drv_fill_in: Mapping[str, bool],
    locked_state: LockedCycleState,
    num_days: int,
    config: SolverConfig,
    scaled_targets: Mapping[str, tuple[int, int, int]],
    snap_lookup: Mapping[str, DriverRankingSnapshot],
    rank_mode_active: bool,
    rank_shift_bonus_by_driver: Mapping[str, int],
) -> list[Any]:
    """Adds ONLY Stage 3A ranking, attendance-tier, floor, min, and weekly-target terms."""
    model = core.model
    terms: list[Any] = []
    max_30d = max(
        (
            int(d.last_30_days_shifts)
            for d in drivers
            if not drv_fill_in.get(d.name, False)
        ),
        default=16,
    )

    for d_idx, drv in enumerate(drivers):
        if drv.status.strip().lower() != "active" or drv_fill_in.get(drv.name, False):
            continue
        w1_sum = core.w1_exprs[d_idx]
        w2_sum = core.w2_exprs[d_idx]
        tot_sum = core.tot_exprs[d_idx]
        locked_w1 = int(locked_state.locked_w1_counts.get(drv.name, 0))
        locked_w2 = int(locked_state.locked_w2_counts.get(drv.name, 0))
        eff_target_2wk, eff_target_w1, eff_target_w2 = scaled_targets[drv.name]

        dev_2wk = model.new_int_var(0, num_days, f"s3a_dev2wk_d{d_idx}")
        model.add(dev_2wk >= tot_sum - eff_target_2wk)
        model.add(dev_2wk >= eff_target_2wk - tot_sum)
        dev_2wk_sq = model.new_int_var(
            0, num_days * num_days, f"s3a_dev2wk_sq_d{d_idx}"
        )
        model.add_multiplication_equality(dev_2wk_sq, [dev_2wk, dev_2wk])

        dev_w1 = model.new_int_var(0, 7, f"s3a_devw1_d{d_idx}")
        model.add(dev_w1 >= w1_sum - eff_target_w1)
        model.add(dev_w1 >= eff_target_w1 - w1_sum)
        dev_w1_sq = model.new_int_var(0, 49, f"s3a_devw1_sq_d{d_idx}")
        model.add_multiplication_equality(dev_w1_sq, [dev_w1, dev_w1])

        dev_w2 = model.new_int_var(0, 7, f"s3a_devw2_d{d_idx}")
        model.add(dev_w2 >= w2_sum - eff_target_w2)
        model.add(dev_w2 >= eff_target_w2 - w2_sum)
        dev_w2_sq = model.new_int_var(0, 49, f"s3a_devw2_sq_d{d_idx}")
        model.add_multiplication_equality(dev_w2_sq, [dev_w2, dev_w2])

        if rank_mode_active:
            snap = snap_lookup.get(
                normalize_driver_name(drv.name).strip().lower()
            ) or snap_lookup.get(drv.name.strip().lower())
            base_max = max(0, int(drv.max_wkly))
            base_min = min(base_max, max(0, int(drv.min_wkly)))
            if snap is not None:
                drv_hard_min = max(0, min(base_max, int(snap.hard_min_wkly)))
                drv_eff_min = max(drv_hard_min, min(base_max, int(snap.eff_min_wkly)))
                drv_eff_max = max(drv_eff_min, min(base_max, int(snap.eff_max_wkly)))
            else:
                drv_hard_min = max(0, min(base_min, int(drv.hard_min_wkly)))
                drv_eff_min = base_min
                drv_eff_max = base_max

            hard_ceil_w1 = min(7, max(base_max, locked_w1))
            w_t2 = max(0, int(config.weight_tier2_soft_max_excess))
            soft_max_w1 = max(drv_eff_max, locked_w1)
            if w_t2 > 0 and soft_max_w1 < hard_ceil_w1:
                t2_ex_w1 = model.new_int_var(0, 7, f"s3a_t2ex_w1_d{d_idx}")
                model.add(t2_ex_w1 >= w1_sum - soft_max_w1)
                terms.append(t2_ex_w1 * (-w_t2))
            w_hf = max(0, int(config.weight_hard_floor_shortfall))
            hf_w1 = min(drv_hard_min, hard_ceil_w1)
            if w_hf > 0 and hf_w1 > 0:
                fs_w1 = model.new_int_var(0, 7, f"s3a_fl_w1_d{d_idx}")
                model.add(fs_w1 >= hf_w1 - w1_sum)
                terms.append(fs_w1 * (-w_hf))
            w_sm = max(0, int(config.weight_soft_min_shortfall))
            sm_w1 = min(drv_eff_min, hard_ceil_w1)
            if w_sm > 0 and sm_w1 > 0:
                ss_w1 = model.new_int_var(0, 7, f"s3a_sm_w1_d{d_idx}")
                model.add(ss_w1 >= sm_w1 - w1_sum)
                terms.append(ss_w1 * (-w_sm))

            if num_days > 7:
                hard_ceil_w2 = min(num_days - 7, max(base_max, locked_w2))
                soft_max_w2 = max(drv_eff_max, locked_w2)
                if w_t2 > 0 and soft_max_w2 < hard_ceil_w2:
                    t2_ex_w2 = model.new_int_var(0, 7, f"s3a_t2ex_w2_d{d_idx}")
                    model.add(t2_ex_w2 >= w2_sum - soft_max_w2)
                    terms.append(t2_ex_w2 * (-w_t2))
                hf_w2 = min(drv_hard_min, hard_ceil_w2)
                if w_hf > 0 and hf_w2 > 0:
                    fs_w2 = model.new_int_var(0, 7, f"s3a_fl_w2_d{d_idx}")
                    model.add(fs_w2 >= hf_w2 - w2_sum)
                    terms.append(fs_w2 * (-w_hf))
                sm_w2 = min(drv_eff_min, hard_ceil_w2)
                if w_sm > 0 and sm_w2 > 0:
                    ss_w2 = model.new_int_var(0, 7, f"s3a_sm_w2_d{d_idx}")
                    model.add(ss_w2 >= sm_w2 - w2_sum)
                    terms.append(ss_w2 * (-w_sm))

            sharp_mult = 2 if config.enforce_exact_weekly_targets else 1
            w_2wk = min(
                12_000, max(4_500, int(config.weight_2wk_variance) * 4) * sharp_mult
            )
            w_wk_split = (
                12_000
                if config.enforce_exact_weekly_targets
                else min(
                    8_000, max(2_200, int(config.weight_weekly_split_variance) * 8)
                )
            )
            terms.append(dev_2wk * (-w_2wk))
            terms.append(dev_2wk_sq * (-2_000 * sharp_mult))
            terms.append((dev_w1 + dev_w2) * (-w_wk_split))
            terms.append((dev_w1_sq + dev_w2_sq) * (-1_000))

            rank_bonus = rank_shift_bonus_by_driver.get(drv.name, 0)
            if rank_bonus > 0:
                terms.append(tot_sum * rank_bonus)
        else:
            eff_min_w1 = min(int(drv.min_wkly), eff_target_w1)
            eff_min_w2 = min(int(drv.min_wkly), eff_target_w2)
            if eff_min_w1 > 0:
                ss_w1 = model.new_int_var(0, 7, f"s3a_lsm_w1_d{d_idx}")
                model.add(ss_w1 >= eff_min_w1 - w1_sum)
                terms.append(ss_w1 * (-35_000))
            if num_days > 7 and eff_min_w2 > 0:
                ss_w2 = model.new_int_var(0, 7, f"s3a_lsm_w2_d{d_idx}")
                model.add(ss_w2 >= eff_min_w2 - w2_sum)
                terms.append(ss_w2 * (-35_000))

            boost_mult = 2 if drv.priority_boost else 1
            sharp_mult = 4 if config.enforce_exact_weekly_targets else 1
            w_2wk = (
                max(4_500, int(config.weight_2wk_variance) * 4)
                * boost_mult
                * sharp_mult
            )
            w_wk_split = (
                250_000
                if config.enforce_exact_weekly_targets
                else max(2_200, int(config.weight_weekly_split_variance) * 8)
                * boost_mult
            )
            terms.append(dev_2wk * (-w_2wk))
            terms.append(dev_2wk_sq * (-3_500 * sharp_mult))
            terms.append((dev_w1 + dev_w2) * (-w_wk_split))
            terms.append((dev_w1_sq + dev_w2_sq) * (-1_500))
            if drv.priority_boost:
                terms.append(
                    tot_sum * min(600, int(config.weight_priority_boost_bonus))
                )
            equity_gap = max(0, max_30d - int(drv.last_30_days_shifts))
            if equity_gap > 0:
                terms.append(
                    tot_sum
                    * min(
                        500,
                        equity_gap * max(10, int(config.weight_30d_equity_bonus) // 6),
                    )
                )
    return terms


def _build_consistency_objective_terms(
    model: cp_model.CpModel,
    work: Mapping[tuple[int, int], cp_model.IntVar],
    *,
    work_s: Mapping[tuple[int, int, str], cp_model.IntVar] | None = None,
    strict_shift_type: bool = True,
    locked_state: LockedCycleState | None = None,
    drivers: Sequence[DriverProfile],
    drv_fill_in: Mapping[str, bool],
    cycle_dates: CycleDateConfig,
    freeze_cutoff: int,
    affinity_profile: DriverWeekdayAffinityProfile,
    rank_mode_active: bool,
    rank_pos_by_driver: Mapping[str, tuple[int, int]],
    var_prefix: str = "s3b",
) -> tuple[list[Any], dict[tuple[int, int, str], cp_model.IntVar]]:
    """Constructs the exact Stage 3B/3C shift-window-aware consistency objective (`D-016`, `R-9`).

    Scores exact `(calendar_weekday, shift_window)` cross-cycle/same-cycle retention (Signal 1)
    and W1<->W2 same-`(weekday, shift)` equality (Signal 2) with bounded rank tie-break and
    zero vehicle terms so stable workdays and shift windows strictly outrank vehicle preferences.
    """
    num_days = int(cycle_dates.cycle_length_days)
    start_dt = cycle_dates.week1_start
    terms: list[Any] = []
    same_day_shift_vars: dict[tuple[int, int, str], cp_model.IntVar] = {}
    has_shift_aff = bool(affinity_profile.weekday_shift_affinity)
    has_same_cyc_shift = bool(affinity_profile.same_cycle_day_shift_work)

    for d_idx, drv in enumerate(drivers):
        if drv.status.strip().lower() != "active" or drv_fill_in.get(drv.name, False):
            continue

        if rank_mode_active and drv.name in rank_pos_by_driver:
            r_pos, n_s = rank_pos_by_driver[drv.name]
            rank_mult = (
                RANK_TIEBREAK_MIN_SCALE
                + round(RANK_TIEBREAK_MAX_EXTRA * (n_s - r_pos) / max(1, n_s - 1))
                if n_s > 1
                else RANK_TIEBREAK_MIN_SCALE
            )
        else:
            rank_mult = RANK_TIEBREAK_MIN_SCALE

        drv_norm_s = normalize_raw_shift(drv.shift_type)

        # Signal 1: Cross-cycle `(weekday, shift)` affinity (or same-cycle `(day, shift)` preservation)
        for t in range(freeze_cutoff, num_days):
            wkday = calendar_weekday_idx(start_dt, t)
            if work_s is None:
                if affinity_profile.is_same_cycle_preservation:
                    day_w = (
                        CONSISTENCY_SAME_CYCLE_KEEP_WEIGHT
                        if affinity_profile.same_cycle_day_work.get(
                            (drv.name, t), False
                        )
                        else affinity_profile.weekday_affinity.get((drv.name, wkday), 0)
                    )
                else:
                    day_w = affinity_profile.weekday_affinity.get((drv.name, wkday), 0)
                if day_w > 0:
                    terms.append(work[(d_idx, t)] * (day_w * rank_mult))
                continue

            for s in _SHIFTS_TUPLE:
                if strict_shift_type and drv_norm_s != s:
                    continue
                opp_s = "Afternoon" if s == "Morning" else "Morning"
                if affinity_profile.is_same_cycle_preservation:
                    if (
                        has_same_cyc_shift
                        and affinity_profile.same_cycle_day_shift_work.get(
                            (drv.name, t, s), False
                        )
                    ) or (
                        not has_same_cyc_shift
                        and drv_norm_s == s
                        and affinity_profile.same_cycle_day_work.get(
                            (drv.name, t), False
                        )
                    ):
                        exact_w = CONSISTENCY_SAME_CYCLE_KEEP_WEIGHT
                    elif has_shift_aff:
                        exact_w = affinity_profile.weekday_shift_affinity.get(
                            (drv.name, wkday, s), 0
                        )
                    else:
                        exact_w = (
                            affinity_profile.weekday_affinity.get((drv.name, wkday), 0)
                            if drv_norm_s == s
                            else 0
                        )
                elif has_shift_aff:
                    exact_w = affinity_profile.weekday_shift_affinity.get(
                        (drv.name, wkday, s), 0
                    )
                else:
                    exact_w = (
                        affinity_profile.weekday_affinity.get((drv.name, wkday), 0)
                        if drv_norm_s == s
                        else 0
                    )

                ws_w = exact_w
                if ws_w == 0 and not strict_shift_type:
                    if (
                        affinity_profile.is_same_cycle_preservation
                        and has_same_cyc_shift
                        and affinity_profile.same_cycle_day_shift_work.get(
                            (drv.name, t, opp_s), False
                        )
                    ):
                        opp_w = CONSISTENCY_SAME_CYCLE_KEEP_WEIGHT
                    elif has_shift_aff:
                        opp_w = affinity_profile.weekday_shift_affinity.get(
                            (drv.name, wkday, opp_s), 0
                        )
                    else:
                        opp_w = 0
                    if opp_w > 0:
                        ws_w = opp_w // 15

                if ws_w > 0:
                    terms.append(work_s[(d_idx, t, s)] * (ws_w * rank_mult))

        # Signal 2: Intra-cycle Week 1 <-> Week 2 same-`(weekday, shift)` equality (`t1` vs `t1 + 7`)
        pair_weight = CONSISTENCY_INTRA_CYCLE_PAIR_WEIGHT * rank_mult
        if num_days > 7 and pair_weight > 0:
            for t1 in range(min(7, num_days - 7)):
                t2 = t1 + 7
                if t1 < freeze_cutoff and t2 < freeze_cutoff:
                    continue
                if work_s is None:
                    sd_var = model.new_bool_var(f"{var_prefix}_sd_d{d_idx}_t{t1}")
                    model.add(sd_var <= 1 - work[(d_idx, t1)] + work[(d_idx, t2)])
                    model.add(sd_var <= 1 + work[(d_idx, t1)] - work[(d_idx, t2)])
                    same_day_shift_vars[(d_idx, t1, drv_norm_s)] = sd_var
                    terms.append(sd_var * pair_weight)
                    continue

                locked_t1_shift: str | None = None
                if (
                    t1 < freeze_cutoff
                    and locked_state is not None
                    and int(locked_state.locked_driver_work.get((drv.name, t1), 0)) == 1
                ):
                    l_shf, _l_v = locked_state.locked_driver_shift_veh.get(
                        (drv.name, t1), (drv_norm_s, "—")
                    )
                    locked_t1_shift = normalize_raw_shift(l_shf)

                for s in _SHIFTS_TUPLE:
                    if strict_shift_type and drv_norm_s != s and locked_t1_shift != s:
                        continue
                    sd_var = model.new_bool_var(f"{var_prefix}_sd_d{d_idx}_t{t1}_{s}")
                    model.add(
                        sd_var <= 1 - work_s[(d_idx, t1, s)] + work_s[(d_idx, t2, s)]
                    )
                    model.add(
                        sd_var <= 1 + work_s[(d_idx, t1, s)] - work_s[(d_idx, t2, s)]
                    )
                    same_day_shift_vars[(d_idx, t1, s)] = sd_var
                    terms.append(sd_var * pair_weight)

    return terms, same_day_shift_vars


def _map_work_s_to_vehicles_deterministic(
    work_s_vals: Mapping[tuple[int, int, str], int],
    *,
    fleet: Sequence[VehicleSpec],
    drivers: Sequence[DriverProfile],
    cycle_dates: CycleDateConfig,
    freeze_cutoff: int,
    locked_state: LockedCycleState,
    prev_result: ScheduleResult | None,
    seats_by_veh_day: Mapping[tuple[int, int], tuple[int, ...]],
    veh_crew_sizes: Mapping[str, int],
    drv_qualified: Mapping[str, bool],
) -> dict[tuple[int, str, str], str]:
    """O(V) guaranteed-feasible deterministic fallback vehicle mapper from a valid `work_s` assignment."""
    num_days = int(cycle_dates.cycle_length_days)
    raw_grid: dict[tuple[int, str, str], str] = {}

    for t in range(num_days):
        if t < freeze_cutoff:
            for v_idx, v_spec in enumerate(fleet):
                v_id = v_spec.vehicle_id
                for s in _SHIFTS_TUPLE:
                    for seat in seats_by_veh_day[(v_idx, t)]:
                        s_key = _shift_key_for_seat(s, seat)
                        locked_drv = locked_state.locked_slot_occupants.get(
                            (t, v_id, s_key)
                        )
                        if locked_drv is not None:
                            raw_grid[(t, v_id, s_key)] = locked_drv
                        elif (
                            prev_result is not None
                            and (t, v_id, s_key) in prev_result.grid_lookup
                        ):
                            raw_grid[(t, v_id, s_key)] = prev_result.grid_lookup[
                                (t, v_id, s_key)
                            ]
                        else:
                            raw_grid[(t, v_id, s_key)] = (
                                OPEN_SHIFT_LABEL
                                if v_spec.is_active_on_day(t)
                                else "GROUNDED"
                            )
            continue

        for s in _SHIFTS_TUPLE:
            working_drvs = [
                drivers[d_idx]
                for d_idx in range(len(drivers))
                if work_s_vals.get((d_idx, t, s), 0) == 1
            ]
            qual_drvs = [d for d in working_drvs if drv_qualified.get(d.name, False)]
            unqual_drvs = [
                d for d in working_drvs if not drv_qualified.get(d.name, False)
            ]

            two_crew_slots: list[tuple[str, str]] = []
            solo_slots: list[tuple[str, str]] = []
            for v_idx, v_spec in enumerate(fleet):
                v_id = v_spec.vehicle_id
                seats = seats_by_veh_day[(v_idx, t)]
                if not v_spec.is_active_on_day(t):
                    for seat in seats:
                        raw_grid[(t, v_id, _shift_key_for_seat(s, seat))] = "GROUNDED"
                    continue
                if veh_crew_sizes.get(v_id, 1) == 2:
                    for seat in seats:
                        two_crew_slots.append((v_id, _shift_key_for_seat(s, seat)))
                else:
                    for seat in seats:
                        solo_slots.append((v_id, _shift_key_for_seat(s, seat)))

            # Assign qualified drivers to 2-crew slots first, then remaining drivers to solo slots
            rem_qual = list(qual_drvs)
            for v_id, s_key in two_crew_slots:
                if rem_qual:
                    chosen = rem_qual.pop(0)
                    raw_grid[(t, v_id, s_key)] = chosen.name
                else:
                    raw_grid[(t, v_id, s_key)] = OPEN_SHIFT_LABEL

            rem_all = unqual_drvs + rem_qual
            for v_id, s_key in solo_slots:
                if rem_all:
                    chosen = rem_all.pop(0)
                    raw_grid[(t, v_id, s_key)] = chosen.name
                else:
                    raw_grid[(t, v_id, s_key)] = OPEN_SHIFT_LABEL

    return raw_grid


def _compute_driver_vehicle_slot_weights(
    *,
    fleet: Sequence[VehicleSpec],
    drivers: Sequence[DriverProfile],
    config: SolverConfig,
    freeze_cutoff: int,
    num_days: int,
    veh_crew_sizes: Mapping[str, int],
    drv_qualified: Mapping[str, bool],
    drv_fill_in: Mapping[str, bool],
    any_two_person_active: bool,
    rank_mode_active: bool,
    rank_pos_by_driver: Mapping[str, tuple[int, int]],
    prev_result: ScheduleResult | None,
    anchor_to_reference: bool,
) -> dict[tuple[int, int, int, str], int]:
    """Computes secondary per-(d_idx, v_idx, t, s) vehicle weights matching `src/solver.py`."""
    weights: dict[tuple[int, int, int, str], int] = {}
    raw_pref_weight = max(0, int(config.weight_preferred_vehicle))
    scaled_pref_top = (
        max(1, raw_pref_weight // 16) if raw_pref_weight >= 16 else raw_pref_weight
    )
    w_veh_keep = (
        min(650, max(100, int(config.weight_unaffected_vehicle_change) // 2))
        if (config.preserve_existing_schedule and prev_result is not None)
        else 0
    )

    for d_idx, drv in enumerate(drivers):
        if drv.status.strip().lower() != "active" or drv_fill_in.get(drv.name, False):
            continue
        rank_pos, n_shift = rank_pos_by_driver.get(drv.name, (1, 1))
        rank_frac = (n_shift - rank_pos) / max(1, n_shift - 1)
        active_pref_list = [
            v_id
            for v_id in (drv.preferred_vehicles or [])
            if any(
                v_obj.vehicle_id == v_id and v_obj.is_active_on_day(t)
                for v_obj in fleet
                for t in range(freeze_cutoff, num_days)
            )
        ]
        is_qual = drv_qualified.get(drv.name, False)

        for v_idx, v_spec in enumerate(fleet):
            v_id = v_spec.vehicle_id
            c_size = veh_crew_sizes.get(v_id, 1)
            pref_bonus = 0
            if scaled_pref_top > 0 and v_id in active_pref_list:
                r_idx = active_pref_list.index(v_id)
                if rank_mode_active:
                    choice_div = 1 if r_idx == 0 else 4 * (r_idx + 1)
                    base_pref = max(1, scaled_pref_top // choice_div)
                    pref_bonus = max(1, round(base_pref * (0.5 + 2.0 * rank_frac))) + (
                        n_shift - rank_pos
                    )
                else:
                    pref_bonus = max(1, scaled_pref_top // (r_idx + 1))

            qual_bonus = (
                (450 if c_size == 2 else -250)
                if (is_qual and any_two_person_active)
                else 0
            )
            base_w = pref_bonus + qual_bonus

            for t in range(freeze_cutoff, num_days):
                if not v_spec.is_active_on_day(t):
                    continue
                for s in _SHIFTS_TUPLE:
                    slot_w = base_w
                    if w_veh_keep > 0 and prev_result is not None:
                        prev_shf, prev_veh = prev_result.driver_lookup.get(
                            (drv.name, t), ("OFF", "—")
                        )
                        if (
                            is_worked_driver_lookup_entry(prev_shf, prev_veh)
                            and prev_veh == v_id
                            and normalize_raw_shift(prev_shf) == s
                        ):
                            slot_w += w_veh_keep
                    if slot_w != 0:
                        weights[(d_idx, v_idx, t, s)] = slot_w

    weight_ref = int(config.weight_reference_similarity)
    if anchor_to_reference and weight_ref > 0:
        drv_idx_map = {drv.name: idx for idx, drv in enumerate(drivers)}
        veh_idx_map = {v.vehicle_id: idx for idx, v in enumerate(fleet)}
        for t, day_dict in CONTROL_PANEL_REFERENCE_MATRIX.items():
            if freeze_cutoff <= t < num_days:
                for s in _SHIFTS_TUPLE:
                    ref_list = day_dict.get(s, [])
                    for ref_pos, ref_vid in enumerate(ACTIVE_VEHICLES):
                        if ref_pos >= len(ref_list):
                            continue
                        ref_v_idx = veh_idx_map.get(ref_vid)
                        if ref_v_idx is None or not fleet[ref_v_idx].is_active_on_day(
                            t
                        ):
                            continue
                        ref_d_idx = drv_idx_map.get(ref_list[ref_pos])
                        if ref_d_idx is not None and not drv_fill_in.get(
                            drivers[ref_d_idx].name, False
                        ):
                            key = (ref_d_idx, ref_v_idx, t, s)
                            weights[key] = weights.get(key, 0) + weight_ref

    return weights


def _solve_stage_3c1_vehicle_assignment(
    work_s_vals: Mapping[tuple[int, int, str], int],
    *,
    fleet: Sequence[VehicleSpec],
    drivers: Sequence[DriverProfile],
    cycle_dates: CycleDateConfig,
    freeze_cutoff: int,
    locked_state: LockedCycleState,
    prev_result: ScheduleResult | None,
    seats_by_veh_day: Mapping[tuple[int, int], tuple[int, ...]],
    veh_crew_sizes: Mapping[str, int],
    drv_qualified: Mapping[str, bool],
    slot_weights: Mapping[tuple[int, int, int, str], int],
    time_limit_seconds: float,
    num_search_workers: int,
    max_open_2crew_by_ds: Mapping[tuple[int, str], int] | None = None,
    random_seed: int | None = None,
) -> tuple[
    int, dict[tuple[int, str, str], str], dict[tuple[int, int, int, str, int], int]
]:
    """Step 3C-1: Instant exact vehicle assignment with fixed `work_s` (~0.02–0.08s)."""
    num_days = int(cycle_dates.cycle_length_days)
    model = cp_model.CpModel()
    x_sub: dict[tuple[int, int, int, str, int], cp_model.IntVar] = {}
    obj_terms: list[Any] = []

    for t in range(freeze_cutoff, num_days):
        for s in _SHIFTS_TUPLE:
            working_d_idxs = [
                d_idx
                for d_idx in range(len(drivers))
                if work_s_vals.get((d_idx, t, s), 0) == 1
            ]
            if not working_d_idxs:
                continue
            active_slots: list[tuple[int, int, int]] = []
            for v_idx, v_spec in enumerate(fleet):
                if not v_spec.is_active_on_day(t):
                    continue
                c_size = veh_crew_sizes.get(v_spec.vehicle_id, 1)
                for seat in seats_by_veh_day[(v_idx, t)]:
                    active_slots.append((v_idx, seat, c_size))

            for d_idx in working_d_idxs:
                is_q = drv_qualified.get(drivers[d_idx].name, False)
                d_slot_vars: list[cp_model.IntVar] = []
                for v_idx, seat, c_size in active_slots:
                    if c_size == 2 and not is_q:
                        continue
                    v_var = model.new_bool_var(
                        f"c1_x_d{d_idx}_v{v_idx}_t{t}_{s}_s{seat}"
                    )
                    x_sub[(d_idx, v_idx, t, s, seat)] = v_var
                    d_slot_vars.append(v_var)
                    sw = slot_weights.get((d_idx, v_idx, t, s), 0)
                    if sw != 0:
                        obj_terms.append(v_var * sw)
                model.add(sum(d_slot_vars) == 1)

            for v_idx, seat, _c_size in active_slots:
                s_vars = [
                    x_sub[(d_idx, v_idx, t, s, seat)]
                    for d_idx in working_d_idxs
                    if (d_idx, v_idx, t, s, seat) in x_sub
                ]
                if s_vars:
                    model.add(sum(s_vars) <= 1)

            if max_open_2crew_by_ds is not None and (t, s) in max_open_2crew_by_ds:
                two_crew_slots = [
                    (v_idx, seat) for v_idx, seat, c_size in active_slots if c_size == 2
                ]
                if two_crew_slots:
                    two_crew_vars = [
                        x_sub[(d_idx, v_idx, t, s, seat)]
                        for d_idx in working_d_idxs
                        for v_idx, seat in two_crew_slots
                        if (d_idx, v_idx, t, s, seat) in x_sub
                    ]
                    min_filled_2crew = max(
                        0,
                        len(two_crew_slots) - int(max_open_2crew_by_ds[(t, s)]),
                    )
                    if min_filled_2crew > 0:
                        model.add(sum(two_crew_vars) >= min_filled_2crew)

    if obj_terms:
        model.maximize(sum(obj_terms))

    status, solver = _run_cp_sat_stage(
        "stage_3c1",
        model,
        time_limit_seconds=time_limit_seconds,
        num_search_workers=num_search_workers,
        random_seed=random_seed,
    )
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        fallback_grid = _map_work_s_to_vehicles_deterministic(
            work_s_vals,
            fleet=fleet,
            drivers=drivers,
            cycle_dates=cycle_dates,
            freeze_cutoff=freeze_cutoff,
            locked_state=locked_state,
            prev_result=prev_result,
            seats_by_veh_day=seats_by_veh_day,
            veh_crew_sizes=veh_crew_sizes,
            drv_qualified=drv_qualified,
        )
        fb_x: dict[tuple[int, int, int, str, int], int] = {}
        drv_idx_by_name = {d.name: idx for idx, d in enumerate(drivers)}
        for t in range(freeze_cutoff, num_days):
            for v_idx, v_spec in enumerate(fleet):
                if not v_spec.is_active_on_day(t):
                    continue
                v_id = v_spec.vehicle_id
                for s in _SHIFTS_TUPLE:
                    for seat in seats_by_veh_day[(v_idx, t)]:
                        occ = fallback_grid.get(
                            (t, v_id, _shift_key_for_seat(s, seat)), ""
                        )
                        d_i = drv_idx_by_name.get(occ)
                        if d_i is not None:
                            fb_x[(d_i, v_idx, t, s, seat)] = 1
        return status, fallback_grid, fb_x

    raw_grid: dict[tuple[int, str, str], str] = {}
    x_solution: dict[tuple[int, int, int, str, int], int] = {}
    for t in range(num_days):
        if t < freeze_cutoff:
            for v_idx, v_spec in enumerate(fleet):
                v_id = v_spec.vehicle_id
                for s in _SHIFTS_TUPLE:
                    for seat in seats_by_veh_day[(v_idx, t)]:
                        s_key = _shift_key_for_seat(s, seat)
                        locked_drv = locked_state.locked_slot_occupants.get(
                            (t, v_id, s_key)
                        )
                        if locked_drv is not None:
                            raw_grid[(t, v_id, s_key)] = locked_drv
                        elif (
                            prev_result is not None
                            and (t, v_id, s_key) in prev_result.grid_lookup
                        ):
                            raw_grid[(t, v_id, s_key)] = prev_result.grid_lookup[
                                (t, v_id, s_key)
                            ]
                        else:
                            raw_grid[(t, v_id, s_key)] = (
                                OPEN_SHIFT_LABEL
                                if v_spec.is_active_on_day(t)
                                else "GROUNDED"
                            )
            continue

        for v_idx, v_spec in enumerate(fleet):
            v_id = v_spec.vehicle_id
            for s in _SHIFTS_TUPLE:
                for seat in seats_by_veh_day[(v_idx, t)]:
                    s_key = _shift_key_for_seat(s, seat)
                    if not v_spec.is_active_on_day(t):
                        raw_grid[(t, v_id, s_key)] = "GROUNDED"
                        continue
                    assigned: str | None = None
                    for d_idx, drv in enumerate(drivers):
                        key = (d_idx, v_idx, t, s, seat)
                        if key in x_sub and solver.Value(x_sub[key]) == 1:
                            assigned = drv.name
                            x_solution[key] = 1
                            break
                    raw_grid[(t, v_id, s_key)] = (
                        assigned if assigned is not None else OPEN_SHIFT_LABEL
                    )
    return status, raw_grid, x_solution


def _solve_stage_3c2_joint_polish(
    *,
    fleet: Sequence[VehicleSpec],
    drivers: Sequence[DriverProfile],
    cycle_dates: CycleDateConfig,
    config: SolverConfig,
    freeze_cutoff: int,
    locked_state: LockedCycleState,
    prev_result: ScheduleResult | None,
    seats_by_veh_day: Mapping[tuple[int, int], tuple[int, ...]],
    veh_crew_sizes: Mapping[str, int],
    drv_qualified: Mapping[str, bool],
    drv_fill_in: Mapping[str, bool],
    rank_mode_active: bool,
    rank_pos_by_driver: Mapping[str, tuple[int, int]],
    affinity_profile: DriverWeekdayAffinityProfile,
    slot_weights: Mapping[tuple[int, int, int, str], int],
    base_p1_open_by_ds: Mapping[tuple[int, str], int],
    base_p1_open_2crew_by_ds: Mapping[tuple[int, str], int],
    max_wknd_slack: int,
    locked_w1_w2: Mapping[str, tuple[int, int]],
    min_consistency_score: int,
    incumbent_x: Mapping[tuple[int, int, int, str, int], int],
    incumbent_work: Mapping[tuple[int, int], int],
    time_limit_seconds: float,
    num_search_workers: int,
    max_total_open: int | None = None,
    incumbent_work_s: Mapping[tuple[int, int, str], int] | None = None,
    random_seed: int | None = None,
) -> tuple[int, dict[tuple[int, str, str], str] | None, float]:
    """Step 3C-2: Joint secondary polish optimizing preferred vans & consecutive days with C* locked."""
    t_3c2_start = time.perf_counter()
    num_days = int(cycle_dates.cycle_length_days)
    model = cp_model.CpModel()
    x: dict[tuple[int, int, int, str, int], cp_model.IntVar] = {}
    work: dict[tuple[int, int], cp_model.IntVar] = {}
    work_s: dict[tuple[int, int, str], cp_model.IntVar] = {}
    unfilled: dict[tuple[int, int, str, int], cp_model.IntVar] = {}

    for d_idx in range(len(drivers)):
        for t in range(num_days):
            work[(d_idx, t)] = model.new_bool_var(f"c2_w_d{d_idx}_t{t}")
            for s in _SHIFTS_TUPLE:
                work_s[(d_idx, t, s)] = model.new_bool_var(f"c2_ws_d{d_idx}_t{t}_{s}")

    for v_idx in range(len(fleet)):
        for t in range(num_days):
            for s in _SHIFTS_TUPLE:
                for seat in seats_by_veh_day[(v_idx, t)]:
                    for d_idx in range(len(drivers)):
                        x[(d_idx, v_idx, t, s, seat)] = model.new_bool_var(
                            f"c2_x_d{d_idx}_v{v_idx}_t{t}_{s}_s{seat}"
                        )

    current_fleet_ids = {v.vehicle_id for v in fleet}
    locked_fleet_cnt: dict[tuple[str, int], int] = {}
    for (lt, lv, _ls), occ_drv in locked_state.locked_slot_occupants.items():
        if lv in current_fleet_ids:
            locked_fleet_cnt[(occ_drv, lt)] = locked_fleet_cnt.get((occ_drv, lt), 0) + 1

    # Complete, constraint-consistent incumbent evaluation across all days (frozen + unlocked)
    inc_x_full: dict[tuple[int, int, int, str, int], int] = {}
    inc_w_full: dict[tuple[int, int], int] = {}
    inc_ws_full: dict[tuple[int, int, str], int] = {}
    aux_hints: list[tuple[cp_model.IntVar, int]] = []
    for t in range(num_days):
        if t < freeze_cutoff:
            for v_idx, v_spec in enumerate(fleet):
                v_id = v_spec.vehicle_id
                for s in _SHIFTS_TUPLE:
                    for seat in seats_by_veh_day[(v_idx, t)]:
                        s_key = _shift_key_for_seat(s, seat)
                        locked_drv = locked_state.locked_slot_occupants.get(
                            (t, v_id, s_key)
                        )
                        matched = next(
                            (
                                idx
                                for idx, d_o in enumerate(drivers)
                                if locked_drv is not None and d_o.name == locked_drv
                            ),
                            None,
                        )
                        for d_idx in range(len(drivers)):
                            inc_x_full[(d_idx, v_idx, t, s, seat)] = (
                                1 if d_idx == matched else 0
                            )
            for d_idx, drv in enumerate(drivers):
                locked_w_h = int(locked_state.locked_driver_work.get((drv.name, t), 0))
                inc_w_full[(d_idx, t)] = locked_w_h
                if locked_w_h == 1:
                    l_shf_h, _l_veh_h = locked_state.locked_driver_shift_veh.get(
                        (drv.name, t), (drv.shift_type, "—")
                    )
                    norm_l_shf_h = normalize_raw_shift(l_shf_h)
                    for s in _SHIFTS_TUPLE:
                        inc_ws_full[(d_idx, t, s)] = 1 if s == norm_l_shf_h else 0
                else:
                    for s in _SHIFTS_TUPLE:
                        inc_ws_full[(d_idx, t, s)] = 0
        else:
            day_wkday_h = calendar_weekday_idx(cycle_dates.week1_start, t)
            for v_idx, v_spec in enumerate(fleet):
                v_act_h = v_spec.is_active_on_day(t)
                c_size_h = veh_crew_sizes.get(v_spec.vehicle_id, 1)
                for s in _SHIFTS_TUPLE:
                    for seat in seats_by_veh_day[(v_idx, t)]:
                        for d_idx, drv in enumerate(drivers):
                            disallow_h = (
                                drv.status.strip().lower() != "active"
                                or drv_fill_in.get(drv.name, False)
                                or (config.strict_shift_type and drv.shift_type != s)
                                or day_wkday_h not in drv.available_weekdays
                                or t in drv.unavailable_days
                                or (
                                    c_size_h == 2
                                    and not drv_qualified.get(drv.name, False)
                                )
                            )
                            x_k = (d_idx, v_idx, t, s, seat)
                            inc_x_full[x_k] = (
                                1
                                if (
                                    v_act_h
                                    and not disallow_h
                                    and incumbent_x.get(x_k, 0) == 1
                                )
                                else 0
                            )
            for d_idx, drv in enumerate(drivers):
                is_act_h = drv.status.strip().lower() == "active"
                is_fill_h = drv_fill_in.get(drv.name, False)
                drv_norm_s_h = normalize_raw_shift(drv.shift_type)
                if not is_act_h or is_fill_h:
                    for s in _SHIFTS_TUPLE:
                        inc_ws_full[(d_idx, t, s)] = 0
                    inc_w_full[(d_idx, t)] = 0
                elif incumbent_x:
                    for s in _SHIFTS_TUPLE:
                        inc_ws_full[(d_idx, t, s)] = sum(
                            inc_x_full[(d_idx, v_idx, t, s, seat)]
                            for v_idx in range(len(fleet))
                            for seat in seats_by_veh_day[(v_idx, t)]
                        )
                    inc_w_full[(d_idx, t)] = (
                        inc_ws_full[(d_idx, t, "Morning")]
                        + inc_ws_full[(d_idx, t, "Afternoon")]
                    )
                elif incumbent_work_s is not None:
                    for s in _SHIFTS_TUPLE:
                        inc_ws_full[(d_idx, t, s)] = (
                            1 if int(incumbent_work_s.get((d_idx, t, s), 0)) > 0 else 0
                        )
                    inc_w_full[(d_idx, t)] = min(
                        1,
                        inc_ws_full[(d_idx, t, "Morning")]
                        + inc_ws_full[(d_idx, t, "Afternoon")],
                    )
                else:
                    w_fb = 1 if int(incumbent_work.get((d_idx, t), 0)) > 0 else 0
                    for s in _SHIFTS_TUPLE:
                        inc_ws_full[(d_idx, t, s)] = w_fb if s == drv_norm_s_h else 0
                    inc_w_full[(d_idx, t)] = w_fb

    # 1. Single shift/day, shift-window `work_s` linkage & locked clamps
    for d_idx, drv in enumerate(drivers):
        is_act = drv.status.strip().lower() == "active"
        is_fill = drv_fill_in.get(drv.name, False)
        for t in range(num_days):
            day_vars = [
                x[(d_idx, v_idx, t, s, seat)]
                for v_idx in range(len(fleet))
                for s in _SHIFTS_TUPLE
                for seat in seats_by_veh_day[(v_idx, t)]
            ]
            if t < freeze_cutoff:
                locked_w = int(locked_state.locked_driver_work.get((drv.name, t), 0))
                model.add(work[(d_idx, t)] == locked_w)
                model.add(sum(day_vars) == int(locked_fleet_cnt.get((drv.name, t), 0)))
                if locked_w == 1:
                    l_shf, _l_veh = locked_state.locked_driver_shift_veh.get(
                        (drv.name, t), (drv.shift_type, "—")
                    )
                    norm_l_shf = normalize_raw_shift(l_shf)
                    for s in _SHIFTS_TUPLE:
                        model.add(
                            work_s[(d_idx, t, s)] == (1 if s == norm_l_shf else 0)
                        )
                else:
                    for s in _SHIFTS_TUPLE:
                        model.add(work_s[(d_idx, t, s)] == 0)
            else:
                for s in _SHIFTS_TUPLE:
                    s_day_vars = [
                        x[(d_idx, v_idx, t, s, seat)]
                        for v_idx in range(len(fleet))
                        for seat in seats_by_veh_day[(v_idx, t)]
                    ]
                    if not is_act or is_fill:
                        model.add(work_s[(d_idx, t, s)] == 0)
                    else:
                        model.add(work_s[(d_idx, t, s)] == sum(s_day_vars))
                model.add(
                    work[(d_idx, t)]
                    == work_s[(d_idx, t, "Morning")] + work_s[(d_idx, t, "Afternoon")]
                )
                if not is_act or is_fill:
                    model.add(work[(d_idx, t)] == 0)

    # 2. Coverage, locked slots, eligibility & Amendment #1 per-(date, shift, crew) coverage locks
    for t in range(num_days):
        is_locked = t < freeze_cutoff
        day_wkday = calendar_weekday_idx(cycle_dates.week1_start, t)
        for s in _SHIFTS_TUPLE:
            ds_u_vars: list[cp_model.IntVar] = []
            ds_2crew_u_vars: list[cp_model.IntVar] = []
            for v_idx, v_spec in enumerate(fleet):
                v_id = v_spec.vehicle_id
                c_size = veh_crew_sizes.get(v_id, 1)
                for seat in seats_by_veh_day[(v_idx, t)]:
                    s_key = _shift_key_for_seat(s, seat)
                    slot_vars = [
                        x[(d_idx, v_idx, t, s, seat)] for d_idx in range(len(drivers))
                    ]
                    if is_locked:
                        locked_drv = locked_state.locked_slot_occupants.get(
                            (t, v_id, s_key)
                        )
                        matched = next(
                            (
                                idx
                                for idx, d_o in enumerate(drivers)
                                if locked_drv is not None and d_o.name == locked_drv
                            ),
                            None,
                        )
                        for d_idx in range(len(drivers)):
                            model.add(
                                x[(d_idx, v_idx, t, s, seat)]
                                == (1 if d_idx == matched else 0)
                            )
                        continue
                    if not v_spec.is_active_on_day(t):
                        for d_idx in range(len(drivers)):
                            model.add(x[(d_idx, v_idx, t, s, seat)] == 0)
                        continue
                    for d_idx, drv in enumerate(drivers):
                        disallow = (
                            drv.status.strip().lower() != "active"
                            or drv_fill_in.get(drv.name, False)
                            or (config.strict_shift_type and drv.shift_type != s)
                            or day_wkday not in drv.available_weekdays
                            or t in drv.unavailable_days
                            or (c_size == 2 and not drv_qualified.get(drv.name, False))
                        )
                        if disallow:
                            model.add(x[(d_idx, v_idx, t, s, seat)] == 0)
                    u_v = model.new_bool_var(f"c2_u_v{v_idx}_t{t}_{s}_s{seat}")
                    unfilled[(v_idx, t, s, seat)] = u_v
                    model.add(sum(slot_vars) + u_v == 1)
                    slot_occ_h = sum(
                        inc_x_full[(d_idx, v_idx, t, s, seat)]
                        for d_idx in range(len(drivers))
                    )
                    aux_hints.append((u_v, 0 if slot_occ_h >= 1 else 1))
                    ds_u_vars.append(u_v)
                    if c_size == 2:
                        ds_2crew_u_vars.append(u_v)
            if not is_locked:
                if ds_u_vars:
                    model.add(sum(ds_u_vars) <= int(base_p1_open_by_ds.get((t, s), 0)))
                if ds_2crew_u_vars:
                    model.add(
                        sum(ds_2crew_u_vars)
                        <= int(base_p1_open_2crew_by_ds.get((t, s), 0))
                    )
    if max_total_open is not None:
        model.add(sum(unfilled.values()) <= int(max_total_open))

    # 3. Hard individual (w1, w2) locks (Amendment #3), weekend rest lock, 6-day consecutive cap, secondary objective
    wknd_slack_vars: list[cp_model.IntVar] = []
    sec_terms: list[Any] = []
    unlocked_w1_days = [t for t in range(min(7, freeze_cutoff), min(7, num_days))]
    unlocked_w2_days = [t for t in range(max(7, freeze_cutoff), min(14, num_days))]

    for d_idx, drv in enumerate(drivers):
        if drv.status.strip().lower() != "active" or drv_fill_in.get(drv.name, False):
            continue
        locked_w1 = int(locked_state.locked_w1_counts.get(drv.name, 0))
        locked_w2 = int(locked_state.locked_w2_counts.get(drv.name, 0))
        w1_sum = locked_w1 + sum(work[(d_idx, t)] for t in unlocked_w1_days)
        w2_sum = locked_w2 + sum(work[(d_idx, t)] for t in unlocked_w2_days)
        exp_w1, exp_w2 = locked_w1_w2[drv.name]
        model.add(w1_sum == int(exp_w1))
        if num_days > 7:
            model.add(w2_sum == int(exp_w2))

        # Unlocked weekend rest slack (excluding historical frozen weekend slack, F-06 / R-5)
        wknd_off_req = max(0, min(2, int(drv.min_weekend_days_off)))
        if wknd_off_req > 0:
            max_wknd_work = 2 - wknd_off_req
            w1_wknd = [
                t
                for t in range(min(7, num_days))
                if calendar_weekday_idx(cycle_dates.week1_start, t) in (0, 6)
            ]
            if len(w1_wknd) > max_wknd_work and any(
                t >= freeze_cutoff for t in w1_wknd
            ):
                locked_wknd_w1 = sum(
                    int(locked_state.locked_driver_work.get((drv.name, t), 0))
                    for t in w1_wknd
                    if t < freeze_cutoff
                )
                slk1 = model.new_int_var(0, len(w1_wknd), f"c2_wknd_w1_d{d_idx}")
                model.add(
                    sum(work[(d_idx, t)] for t in w1_wknd)
                    - max(max_wknd_work, locked_wknd_w1)
                    <= slk1
                )
                wknd_slack_vars.append(slk1)
                slk1_h = max(
                    0,
                    sum(inc_w_full[(d_idx, t)] for t in w1_wknd)
                    - max(max_wknd_work, locked_wknd_w1),
                )
                aux_hints.append((slk1, min(len(w1_wknd), slk1_h)))
            if num_days > 7:
                w2_wknd = [
                    t
                    for t in range(7, min(14, num_days))
                    if calendar_weekday_idx(cycle_dates.week1_start, t) in (0, 6)
                ]
                if len(w2_wknd) > max_wknd_work and any(
                    t >= freeze_cutoff for t in w2_wknd
                ):
                    locked_wknd_w2 = sum(
                        int(locked_state.locked_driver_work.get((drv.name, t), 0))
                        for t in w2_wknd
                        if t < freeze_cutoff
                    )
                    slk2 = model.new_int_var(0, len(w2_wknd), f"c2_wknd_w2_d{d_idx}")
                    model.add(
                        sum(work[(d_idx, t)] for t in w2_wknd)
                        - max(max_wknd_work, locked_wknd_w2)
                        <= slk2
                    )
                    wknd_slack_vars.append(slk2)
                    slk2_h = max(
                        0,
                        sum(inc_w_full[(d_idx, t)] for t in w2_wknd)
                        - max(max_wknd_work, locked_wknd_w2),
                    )
                    aux_hints.append((slk2, min(len(w2_wknd), slk2_h)))

        # Hard 6-day consecutive limit (intra & cross-cycle)
        window_len = MAX_CONSECUTIVE_DAYS_LIMIT + 1
        if num_days >= window_len:
            for start_t in range(num_days - window_len + 1):
                if start_t + window_len - 1 >= freeze_cutoff:
                    model.add(
                        sum(work[(d_idx, start_t + k)] for k in range(window_len))
                        <= MAX_CONSECUTIVE_DAYS_LIMIT
                    )
        prior_streak = int(locked_state.prior_cycle_trailing_streak.get(drv.name, 0))
        if prior_streak > 0:
            rem_allowed = max(0, MAX_CONSECUTIVE_DAYS_LIMIT - prior_streak)
            span_in_cur = rem_allowed + 1
            if span_in_cur <= num_days and (span_in_cur - 1) >= freeze_cutoff:
                model.add(
                    sum(work[(d_idx, t)] for t in range(span_in_cur)) <= rem_allowed
                )
        pre_cutoff_streak = int(
            locked_state.pre_cutoff_consecutive_streak.get(drv.name, 0)
        )
        if pre_cutoff_streak >= MAX_CONSECUTIVE_DAYS_LIMIT and freeze_cutoff < num_days:
            model.add(work[(d_idx, freeze_cutoff)] == 0)

        worked_yest_c2, bstart_vars_c2 = (
            add_hard_driver_weekend_and_no_gaps_constraints(
                model,
                work_by_day={t: work[(d_idx, t)] for t in range(num_days)},
                drv=drv,
                cycle_dates=cycle_dates,
                locked_state=locked_state,
                var_prefix=f"c2_d{d_idx}",
            )
        )
        for t_bs, st_var in bstart_vars_c2.items():
            if t_bs == 0:
                st_h = 0 if worked_yest_c2 == 1 else inc_w_full[(d_idx, 0)]
            else:
                st_h = (
                    1
                    if (
                        inc_w_full[(d_idx, t_bs)] == 1
                        and inc_w_full[(d_idx, t_bs - 1)] == 0
                    )
                    else 0
                )
            aux_hints.append((st_var, st_h))

        # Personal max_consecutive_days soft penalty (-4_500)
        consec_cap = max(
            1,
            min(
                MAX_CONSECUTIVE_DAYS_LIMIT,
                int(drv.max_consecutive_days or MAX_CONSECUTIVE_DAYS_LIMIT),
            ),
        )
        if consec_cap < MAX_CONSECUTIVE_DAYS_LIMIT and num_days >= consec_cap + 1:
            for start_t in range(num_days - consec_cap):
                if start_t + consec_cap >= freeze_cutoff:
                    ex_c = model.new_bool_var(f"c2_ex_d{d_idx}_t{start_t}")
                    model.add(
                        sum(work[(d_idx, start_t + k)] for k in range(consec_cap + 1))
                        <= consec_cap + ex_c
                    )
                    sec_terms.append(ex_c * (-4_500))
                    ex_h = (
                        1
                        if sum(
                            inc_w_full[(d_idx, start_t + k)]
                            for k in range(consec_cap + 1)
                        )
                        > consec_cap
                        else 0
                    )
                    aux_hints.append((ex_c, ex_h))

        # Consecutive working days preference
        if rank_mode_active:
            rank_pos, n_shift = rank_pos_by_driver.get(drv.name, (1, 1))
            rank_frac = (n_shift - rank_pos) / max(1, n_shift - 1)
            base_cw = (
                min(800, max(300, int(config.weight_consecutive_days) * 8))
                if drv.require_consecutive_days
                else min(150, int(config.weight_consecutive_days))
            )
            consec_w = (
                max(1, round(base_cw * (0.75 + 0.75 * rank_frac)))
                + (n_shift - rank_pos)
                if base_cw > 0
                else 0
            )
        else:
            consec_w = (
                min(800, max(300, int(config.weight_consecutive_days) * 8))
                if drv.require_consecutive_days
                else min(150, int(config.weight_consecutive_days))
            )
        if consec_w > 0:
            for t in range(max(0, freeze_cutoff - 1), num_days - 1):
                bw = model.new_bool_var(f"c2_adj_d{d_idx}_t{t}")
                model.add_bool_and(
                    [work[(d_idx, t)], work[(d_idx, t + 1)]]
                ).only_enforce_if(bw)
                model.add_bool_or(
                    [work[(d_idx, t)].Not(), work[(d_idx, t + 1)].Not()]
                ).only_enforce_if(bw.Not())
                sec_terms.append(bw * consec_w)
                bw_h = (
                    1
                    if (inc_w_full[(d_idx, t)] == 1 and inc_w_full[(d_idx, t + 1)] == 1)
                    else 0
                )
                aux_hints.append((bw, bw_h))

        # Vehicle preference, 2-crew capacity, vehicle preservation, and reference anchoring
        for v_idx in range(len(fleet)):
            for t in range(freeze_cutoff, num_days):
                for s in _SHIFTS_TUPLE:
                    sw = slot_weights.get((d_idx, v_idx, t, s), 0)
                    if sw != 0:
                        for seat in seats_by_veh_day[(v_idx, t)]:
                            sec_terms.append(x[(d_idx, v_idx, t, s, seat)] * sw)

    if wknd_slack_vars:
        model.add(sum(wknd_slack_vars) <= int(max_wknd_slack))

    # 4. Hard shift-window-aware consistency lower bound (`consistency_score >= C*`, `R-9`)
    c_terms, same_day_vars = _build_consistency_objective_terms(
        model,
        work,
        work_s=work_s,
        strict_shift_type=bool(config.strict_shift_type),
        locked_state=locked_state,
        drivers=drivers,
        drv_fill_in=drv_fill_in,
        cycle_dates=cycle_dates,
        freeze_cutoff=freeze_cutoff,
        affinity_profile=affinity_profile,
        rank_mode_active=rank_mode_active,
        rank_pos_by_driver=rank_pos_by_driver,
        var_prefix="c2",
    )
    if c_terms and min_consistency_score >= 0:
        model.add(sum(c_terms) >= int(min_consistency_score))

    # Complete warm-start from validated Step 3C-1 incumbent across all decision and auxiliary vars
    for x_key, x_var in x.items():
        model.add_hint(x_var, inc_x_full[x_key])
    for w_key, w_var in work.items():
        model.add_hint(w_var, inc_w_full[w_key])
    for ws_key, ws_var in work_s.items():
        model.add_hint(ws_var, inc_ws_full[ws_key])
    for (d_idx, t1, s), sd_var in same_day_vars.items():
        w1_h = inc_ws_full[(d_idx, t1, s)]
        w2_h = inc_ws_full[(d_idx, t1 + 7, s)]
        model.add_hint(sd_var, 1 if w1_h == w2_h else 0)
    for aux_var, aux_val in aux_hints:
        model.add_hint(aux_var, int(aux_val))

    if sec_terms:
        model.maximize(sum(sec_terms))

    eff_3c2_limit = max(
        0.05, float(time_limit_seconds) - (time.perf_counter() - t_3c2_start)
    )
    status, solver = _run_cp_sat_stage(
        "stage_3c2",
        model,
        time_limit_seconds=eff_3c2_limit,
        num_search_workers=num_search_workers,
        random_seed=random_seed,
    )
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return status, None, 0.0

    raw_grid: dict[tuple[int, str, str], str] = {}
    for t in range(num_days):
        if t < freeze_cutoff:
            for v_idx, v_spec in enumerate(fleet):
                v_id = v_spec.vehicle_id
                for s in _SHIFTS_TUPLE:
                    for seat in seats_by_veh_day[(v_idx, t)]:
                        s_key = _shift_key_for_seat(s, seat)
                        locked_drv = locked_state.locked_slot_occupants.get(
                            (t, v_id, s_key)
                        )
                        if locked_drv is not None:
                            raw_grid[(t, v_id, s_key)] = locked_drv
                        elif (
                            prev_result is not None
                            and (t, v_id, s_key) in prev_result.grid_lookup
                        ):
                            raw_grid[(t, v_id, s_key)] = prev_result.grid_lookup[
                                (t, v_id, s_key)
                            ]
                        else:
                            raw_grid[(t, v_id, s_key)] = (
                                OPEN_SHIFT_LABEL
                                if v_spec.is_active_on_day(t)
                                else "GROUNDED"
                            )
            continue

        for v_idx, v_spec in enumerate(fleet):
            v_id = v_spec.vehicle_id
            for s in _SHIFTS_TUPLE:
                for seat in seats_by_veh_day[(v_idx, t)]:
                    s_key = _shift_key_for_seat(s, seat)
                    if not v_spec.is_active_on_day(t):
                        raw_grid[(t, v_id, s_key)] = "GROUNDED"
                        continue
                    assigned: str | None = None
                    for d_idx, drv in enumerate(drivers):
                        if solver.Value(x[(d_idx, v_idx, t, s, seat)]) == 1:
                            assigned = drv.name
                            break
                    raw_grid[(t, v_id, s_key)] = (
                        assigned if assigned is not None else OPEN_SHIFT_LABEL
                    )
    return status, raw_grid, float(solver.ObjectiveValue())


def _extract_pass1_open_by_ds_from_grid(
    grid_lookup: Mapping[tuple[int, str, str], str],
    *,
    fleet: Sequence[VehicleSpec],
    num_days: int,
    freeze_cutoff: int,
    seats_by_veh_day: Mapping[tuple[int, int], tuple[int, ...]],
    veh_crew_sizes: Mapping[str, int],
) -> tuple[int, dict[tuple[int, str], int], dict[tuple[int, str], int], dict[str, int]]:
    """Extracts Pass 1 open-seat counts (total, per date+shift, 2-crew per date+shift, per shift)."""
    total_open = 0
    by_ds: dict[tuple[int, str], int] = {}
    by_2crew_ds: dict[tuple[int, str], int] = {}
    by_shift: dict[str, int] = {"Morning": 0, "Afternoon": 0}

    for t in range(freeze_cutoff, num_days):
        for s in _SHIFTS_TUPLE:
            cnt_ds = 0
            cnt_2c = 0
            for v_idx, v_spec in enumerate(fleet):
                if not v_spec.is_active_on_day(t):
                    continue
                v_id = v_spec.vehicle_id
                c_size = veh_crew_sizes.get(v_id, 1)
                for seat in seats_by_veh_day[(v_idx, t)]:
                    s_key = _shift_key_for_seat(s, seat)
                    occ = str(
                        grid_lookup.get((t, v_id, s_key), OPEN_SHIFT_LABEL)
                    ).strip()
                    if _is_open_or_unassigned_cell(occ):
                        cnt_ds += 1
                        if c_size == 2:
                            cnt_2c += 1
            by_ds[(t, s)] = cnt_ds
            by_2crew_ds[(t, s)] = cnt_2c
            by_shift[s] += cnt_ds
            total_open += cnt_ds
    return total_open, by_ds, by_2crew_ds, by_shift


def _extract_pass1_work_s_from_grid(
    grid_lookup: Mapping[tuple[int, str, str], str],
    *,
    fleet: Sequence[VehicleSpec],
    drivers: Sequence[DriverProfile],
    drv_fill_in: Mapping[str, bool],
    num_days: int,
    seats_by_veh_day: Mapping[tuple[int, int], tuple[int, ...]],
) -> dict[tuple[int, int, str], int]:
    """Extracts Pass 1 regular-driver `(d_idx, t, s) -> {0, 1}` from a Pass 1 grid."""
    drv_idx_by_name = {d.name: idx for idx, d in enumerate(drivers)}
    work_s_vals: dict[tuple[int, int, str], int] = {
        (d_idx, t, s): 0
        for d_idx in range(len(drivers))
        for t in range(num_days)
        for s in _SHIFTS_TUPLE
    }
    for t in range(num_days):
        for v_idx, v_spec in enumerate(fleet):
            v_id = v_spec.vehicle_id
            for s in _SHIFTS_TUPLE:
                for seat in seats_by_veh_day[(v_idx, t)]:
                    occ = str(
                        grid_lookup.get((t, v_id, _shift_key_for_seat(s, seat)), "")
                    ).strip()
                    d_idx = drv_idx_by_name.get(occ)
                    if d_idx is not None and not drv_fill_in.get(occ, False):
                        work_s_vals[(d_idx, t, s)] = 1
    return work_s_vals


def _build_empty_failure_result(
    *,
    status: str,
    elapsed: float,
    fleet: list[VehicleSpec],
    sys_params: SystemConstraintParams,
    cycle_dates: CycleDateConfig,
    drivers: list[DriverProfile],
    config: SolverConfig,
    seats_by_veh_day: Mapping[tuple[int, int], tuple[int, ...]],
    diagnostics: ConsistencySolveDiagnostics,
) -> ScheduleResult:
    num_days = int(cycle_dates.cycle_length_days)
    empty_grid: dict[tuple[int, str, str], str] = {}
    for day_idx, _, _, _ in cycle_dates.day_labels:
        for v_idx, v_spec in enumerate(fleet):
            v_id = v_spec.vehicle_id
            for s in _SHIFTS_TUPLE:
                for seat in seats_by_veh_day[(v_idx, day_idx)]:
                    s_key = _shift_key_for_seat(s, seat)
                    empty_grid[(day_idx, v_id, s_key)] = (
                        OPEN_SHIFT_LABEL
                        if v_spec.is_active_on_day(day_idx)
                        else "GROUNDED"
                    )
    empty_driver_lookup: dict[tuple[str, int], tuple[str, str]] = {
        (drv.name, day_idx): ("OFF", "—")
        for drv in drivers
        for day_idx in range(num_days)
    }
    return ScheduleResult(
        status=status,
        objective_value=0.0,
        solve_time_seconds=float(elapsed),
        fleet=fleet,
        system_params=sys_params,
        cycle_dates=cycle_dates,
        driver_profiles=drivers,
        assignments=[],
        grid_lookup=empty_grid,
        driver_lookup=empty_driver_lookup,
        config=config,
        consistency_diagnostics=diagnostics,
    )


BaselineBundle = (
    tuple[ScheduleResult, dict[tuple[int, str, str], str], bool]
    | tuple[ScheduleResult, dict[tuple[int, str, str], str], bool, bool]
)


def _unpack_baseline_bundle(
    bundle: BaselineBundle,
) -> tuple[ScheduleResult, dict[tuple[int, str, str], str], bool, bool]:
    if len(bundle) >= 4:
        return bundle[0], bundle[1], bool(bundle[2]), bool(bundle[3])
    return bundle[0], bundle[1], bool(bundle[2]), True


def _compute_locked_weekend_rest_slack(
    drivers: Sequence[DriverProfile],
    drv_fill_in: Mapping[str, bool],
    cycle_dates: CycleDateConfig,
    locked_state: LockedCycleState,
) -> int:
    """Computes historical regular weekend-rest slack locked on frozen days (`t < freeze_cutoff`, F-06)."""
    num_days = int(cycle_dates.cycle_length_days)
    freeze_cutoff = locked_state.freeze_cutoff
    if freeze_cutoff <= 0:
        return 0
    start_dt = cycle_dates.week1_start
    locked_slack = 0
    for drv in drivers:
        if drv.status.strip().lower() != "active" or drv_fill_in.get(drv.name, False):
            continue
        wknd_off_req = max(0, min(2, int(drv.min_weekend_days_off)))
        if wknd_off_req <= 0:
            continue
        max_wknd_work = 2 - wknd_off_req
        for wk_start in range(0, num_days, 7):
            wk_days = range(wk_start, min(wk_start + 7, num_days))
            wknd_days = [
                t for t in wk_days if calendar_weekday_idx(start_dt, t) in (0, 6)
            ]
            locked_wknd = sum(
                int(locked_state.locked_driver_work.get((drv.name, t), 0))
                for t in wknd_days
                if t < freeze_cutoff
            )
            locked_slack += max(0, locked_wknd - max_wknd_work)
    return locked_slack


def _is_amendment3_tier1_preference_tiebreak(
    inv: RankInversionFinding,
    result: ScheduleResult,
    snap_lookup: Mapping[str, DriverRankingSnapshot],
    scaled_targets: Mapping[str, tuple[int, int, int]] | None = None,
    locked_state: LockedCycleState | None = None,
) -> bool:
    """Returns True ONLY for a 1-shift zero-spillover preference/consecutive-day/scaled-target tie-break
    in a completed Stage 3 solve where the lower-ranked driver has ZERO Tier 2 soft-cap spillover
    and the higher-ranked driver already met their effective scaled weekly target (or `eff_tgt - 1`
    on grounded supply-shortage weeks) and hard floor (`D-016` Amendment #3).
    Never excuses unranked Stage 1/2 fallbacks, Tier 2 spillover, below-hard-floor inversions,
    or multi-shift inversions (`F-22`, `F-11`).
    """
    if inv.is_legitimate_exception:
        return True
    if (inv.lower_shifts - inv.higher_shifts) != 1:
        return False
    drv_map = {d.name: d for d in result.driver_profiles}
    h_drv = drv_map.get(inv.higher_driver)
    l_drv = drv_map.get(inv.lower_driver)
    if h_drv is None or l_drv is None:
        return False
    h_snap = snap_lookup.get(
        normalize_driver_name(h_drv.name).strip().lower()
    ) or snap_lookup.get(h_drv.name.strip().lower())
    l_snap = snap_lookup.get(
        normalize_driver_name(l_drv.name).strip().lower()
    ) or snap_lookup.get(l_drv.name.strip().lower())
    if h_snap is None or l_snap is None:
        return False
    l_locked = (
        int(
            (
                locked_state.locked_w1_counts
                if inv.week_num == 1
                else locked_state.locked_w2_counts
            ).get(l_drv.name, 0)
        )
        if locked_state is not None
        else 0
    )
    if l_snap.tier == 2 and inv.lower_shifts > max(int(l_snap.eff_max_wkly), l_locked):
        return False
    if inv.higher_shifts < int(h_snap.hard_min_wkly):
        return False
    h_raw_tgt = (
        int(h_drv.target_w1)
        if inv.week_num == 1
        else (int(h_drv.target_w2) if inv.week_num == 2 else int(h_drv.min_wkly))
    )
    if scaled_targets is not None and h_drv.name in scaled_targets:
        sc_tup = scaled_targets[h_drv.name]
        h_eff_tgt = int(sc_tup[1] if inv.week_num == 1 else sc_tup[2])
    else:
        h_eff_tgt = h_raw_tgt
    req_threshold = max(
        int(h_snap.hard_min_wkly),
        min(int(h_snap.eff_min_wkly), h_eff_tgt),
    )
    if inv.higher_shifts >= req_threshold:
        return True
    # On grounded/supply-constrained weeks where shift supply < sum(eff_min_wkly), non-rank-aware
    # target scaling can assign `h_eff_tgt - 1` (>= hard_min_wkly) to a manually pinned Tier 1 rank.
    num_days = int(result.cycle_dates.cycle_length_days)
    wk_days = range(min(7, num_days)) if inv.week_num == 1 else range(7, num_days)
    shift_supply = sum(
        int(getattr(v, "crew_size", 1) or 1)
        for v in result.fleet
        for t in wk_days
        if v.is_active_on_day(t)
    )
    shift_eff_min_sum = 0
    for d_o in result.driver_profiles:
        if (
            d_o.status.strip().lower() == "active"
            and not bool(getattr(d_o, "is_fill_in", False))
            and d_o.shift_type == inv.shift_type
        ):
            s_o = snap_lookup.get(
                normalize_driver_name(d_o.name).strip().lower()
            ) or snap_lookup.get(d_o.name.strip().lower())
            shift_eff_min_sum += (
                int(s_o.eff_min_wkly) if s_o is not None else int(d_o.min_wkly)
            )
    if shift_supply < shift_eff_min_sum:
        return inv.higher_shifts >= max(int(h_snap.hard_min_wkly), h_eff_tgt - 1)
    return False


def solve_hybrid_staged_consistency(
    *,
    fleet: list[VehicleSpec],
    drivers: list[DriverProfile],
    sys_params: SystemConstraintParams,
    cycle_dates: CycleDateConfig,
    config: SolverConfig,
    prev_result: ScheduleResult | None,
    locked_state: LockedCycleState,
    seats_by_veh_day: Mapping[tuple[int, int], tuple[int, ...]],
    veh_crew_sizes: Mapping[str, int],
    drv_qualified: Mapping[str, bool],
    drv_fill_in: Mapping[str, bool],
    any_two_person_active: bool,
    raw_snapshots: Mapping[str, DriverRankingSnapshot] | None,
    rank_pos_by_driver: Mapping[str, tuple[int, int]],
    rank_shift_bonus_by_driver: Mapping[str, int],
    scaled_targets: Mapping[str, tuple[int, int, int]],
    consistency_reference_blocks: Sequence[ScheduleResult],
    anchor_to_reference: bool,
    total_time_budget: float,
    effective_workers: int,
    run_existing_baseline: Callable[[float], BaselineBundle],
    run_pass2_fill_in: Callable[
        [dict[tuple[int, str, str], str], float],
        tuple[dict[tuple[int, str, str], str], int, int | None, bool, float],
    ],
    precomputed_baseline_bundle: BaselineBundle | None = None,
    random_seed: int | None = None,
) -> tuple[ScheduleResult, ConsistencySolveDiagnostics]:
    """Executes Hybrid Approach B + Runtime Baseline-Verified Staged Consistency (`D-016`)."""
    t_total_start = time.perf_counter()
    num_days = int(cycle_dates.cycle_length_days)
    freeze_cutoff = locked_state.freeze_cutoff
    effective_seed = _DEFAULT_CP_SAT_SEED if random_seed is None else int(random_seed)

    # ------------------------------------------------------------------
    # STEP 0 (Amendment #2): Strict Pre-Flight Ranking Input Validation
    # ------------------------------------------------------------------
    if bool(config.use_rank_priority_mode):
        val = validate_ranking_inputs_for_consistency(
            drivers,
            drv_fill_in,
            raw_snapshots,
            strict_shift_type=bool(config.strict_shift_type),
        )
        if not val.is_valid:
            elapsed = time.perf_counter() - t_total_start
            logger.warning(
                "Consistency solver aborted on ranking input validation failure (%s): %s",
                val.failure_status,
                val.reason,
            )
            diag = ConsistencySolveDiagnostics(
                consistency_enabled=True,
                kill_switched=False,
                rank_mode_active=False,
                baseline_status="SKIPPED",
                total_runtime_seconds=round(elapsed, 4),
                fallback_triggered=False,
                fallback_reason=val.reason,
                protection_violations=(val.reason,),
            )
            fail_res = _build_empty_failure_result(
                status=val.failure_status or "RANKING_INVALID",
                elapsed=elapsed,
                fleet=fleet,
                sys_params=sys_params,
                cycle_dates=cycle_dates,
                drivers=drivers,
                config=config,
                seats_by_veh_day=seats_by_veh_day,
                diagnostics=diag,
            )
            return fail_res, diag

    snap_lookup = (
        _build_ranking_snapshot_lookup(raw_snapshots)
        if (config.use_rank_priority_mode and raw_snapshots)
        else {}
    )
    rank_mode_active = bool(config.use_rank_priority_mode and snap_lookup)

    # Build calendar-weekday affinity profile from up to 2 recent cycles (or same-cycle anchor)
    affinity_profile = build_weekday_affinity_profile(
        drivers,
        cycle_dates,
        reference_blocks=consistency_reference_blocks,
        same_cycle_previous=prev_result,
        preserve_existing_schedule=bool(config.preserve_existing_schedule),
        strict_shift_type=bool(config.strict_shift_type),
    )

    # ------------------------------------------------------------------
    # STEP 1 (Amendments #1 & #3 + F-08): Shared Baseline Budget & Strict Wall-Clock Parity
    # ------------------------------------------------------------------
    # Both live consistency solves and `run_consistency_shadow_comparison` allocate the exact
    # same `compute_consistency_baseline_budget(total_time_budget)` to the unmodified baseline
    # and restrict post-baseline Stages 1–3C + Pass 2 strictly to the remaining wall-clock budget.
    if precomputed_baseline_bundle is not None:
        (
            raw_base_res,
            raw_base_p1,
            baseline_stage1_optimal,
            baseline_stage3_succeeded,
        ) = _unpack_baseline_bundle(precomputed_baseline_bundle)
        baseline_res = deepcopy(raw_base_res)
        baseline_p1_grid = dict(raw_base_p1)
        baseline_elapsed = max(0.0, float(baseline_res.solve_time_seconds))
        post_baseline_budget = max(0.0, total_time_budget - baseline_elapsed)
    else:
        baseline_budget = compute_consistency_baseline_budget(total_time_budget)
        t_base_start = time.perf_counter()
        (
            baseline_res,
            baseline_p1_grid,
            baseline_stage1_optimal,
            baseline_stage3_succeeded,
        ) = _unpack_baseline_bundle(run_existing_baseline(baseline_budget))
        baseline_elapsed = time.perf_counter() - t_base_start
        post_baseline_budget = max(0.0, total_time_budget - baseline_elapsed)
    t_post_start = time.perf_counter()

    def _remaining() -> float:
        return max(0.0, post_baseline_budget - (time.perf_counter() - t_post_start))

    def _total_elapsed_now() -> float:
        if precomputed_baseline_bundle is not None:
            return baseline_elapsed + (time.perf_counter() - t_post_start)
        return time.perf_counter() - t_total_start

    base_status_upper = str(baseline_res.status or "").strip().upper()
    if not is_solution_status(baseline_res.status) and base_status_upper in (
        "INFEASIBLE",
        "MODEL_INVALID",
    ):
        total_elapsed = _total_elapsed_now()
        diag = ConsistencySolveDiagnostics(
            consistency_enabled=True,
            kill_switched=False,
            rank_mode_active=rank_mode_active,
            baseline_status=str(baseline_res.status),
            baseline_runtime_seconds=round(baseline_elapsed, 4),
            baseline_coverage_proven_optimal=baseline_stage1_optimal,
            total_runtime_seconds=round(total_elapsed, 4),
            consistency_overhead_seconds=round(
                max(0.0, total_elapsed - baseline_elapsed), 4
            ),
            fallback_triggered=False,
            fallback_reason=f"Baseline solver returned non-solution status: {baseline_res.status}",
            reference_cycle_starts=affinity_profile.reference_cycle_starts,
            is_same_cycle_preservation=affinity_profile.is_same_cycle_preservation,
        )
        baseline_res.consistency_diagnostics = diag
        return baseline_res, diag

    base_is_solution = is_solution_status(baseline_res.status)
    base_hard_violations = (
        _check_hard_schedule_guardrails(
            baseline_res, baseline_res, locked_state=locked_state
        )
        if base_is_solution
        else ["baseline_non_solution"]
    )
    base_is_hard_compliant = base_is_solution and (len(base_hard_violations) == 0)

    base_final_cov = compute_coverage_snapshot(baseline_res)
    base_weekly_counts = (
        compute_driver_weekly_counts(baseline_res, regular_only=True)
        if base_is_solution
        else {
            d.name: (0, 0, 0)
            for d in drivers
            if d.status.strip().lower() == "active"
            and not drv_fill_in.get(d.name, False)
        }
    )
    base_wknd_slack = (
        compute_weekend_rest_slack(baseline_res, regular_only=True)
        if base_is_solution
        else 0
    )
    locked_wknd_slack = _compute_locked_weekend_rest_slack(
        drivers, drv_fill_in, cycle_dates, locked_state
    )
    unlocked_base_wknd_slack = max(0, base_wknd_slack - locked_wknd_slack)
    (
        base_p1_open_total,
        base_p1_open_by_ds,
        base_p1_open_2crew_by_ds,
        base_p1_open_by_shift,
    ) = _extract_pass1_open_by_ds_from_grid(
        baseline_p1_grid,
        fleet=fleet,
        num_days=num_days,
        freeze_cutoff=freeze_cutoff,
        seats_by_veh_day=seats_by_veh_day,
        veh_crew_sizes=veh_crew_sizes,
    )
    base_p1_work_s = _extract_pass1_work_s_from_grid(
        baseline_p1_grid,
        fleet=fleet,
        drivers=drivers,
        drv_fill_in=drv_fill_in,
        num_days=num_days,
        seats_by_veh_day=seats_by_veh_day,
    )
    base_rank_audit = (
        audit_ranking_and_attendance_compliance(
            baseline_res, raw_snapshots, locked_state=locked_state
        )
        if (base_is_solution and rank_mode_active and raw_snapshots)
        else None
    )
    baseline_verified = (
        base_is_solution
        and base_is_hard_compliant
        and (
            not rank_mode_active
            or (
                baseline_stage3_succeeded
                and base_rank_audit is not None
                and base_rank_audit.hard_ceiling_violations == 0
                and all(
                    _is_amendment3_tier1_preference_tiebreak(
                        inv, baseline_res, snap_lookup, scaled_targets, locked_state
                    )
                    for inv in base_rank_audit.illegitimate_inversions
                )
            )
        )
    )
    base_s3a_score = _evaluate_stage_3a_score_from_counts(
        base_weekly_counts,
        drivers=drivers,
        drv_fill_in=drv_fill_in,
        locked_state=locked_state,
        num_days=num_days,
        config=config,
        scaled_targets=scaled_targets,
        snap_lookup=snap_lookup,
        rank_mode_active=rank_mode_active,
        rank_shift_bonus_by_driver=rank_shift_bonus_by_driver,
    )

    locked_existing_lookup = (
        {
            (drv_k, int(day_k)): val
            for (drv_k, day_k), val in prev_result.driver_lookup.items()
            if 0 <= int(day_k) < freeze_cutoff
        }
        if prev_result is not None and freeze_cutoff > 0
        else None
    )

    def _fallback_or_abort(
        *,
        reason: str,
        stage1_st: str = "SKIPPED",
        stage1_opt: bool = False,
        stage2_st: str = "SKIPPED",
        stage3a_st: str = "SKIPPED",
        stage3a_ver: bool = False,
        stage3b_st: str = "SKIPPED",
        stage3c_st: str = "SKIPPED",
        pass2_st: str = "SKIPPED",
        pass2_skip: bool = False,
        alloc_source: str = "none",
        s3a_diffs: tuple[AllocationDifference, ...] = (),
        c_score: int | None = None,
        violations: tuple[str, ...] = (),
        verified_s3a_fallback: ScheduleResult | None = None,
        diff_classification: str = "baseline_unverified_stage3a_adopted",
        diff_notes: str = "",
    ) -> tuple[ScheduleResult, ConsistencySolveDiagnostics]:
        total_el = _total_elapsed_now()

        # 1. If a post-3A stage failed after Stage 3A was verified AND either baseline is unverified
        #    or verified Stage 3A achieved strictly better final coverage, return verified post-Pass-2 Stage 3A!
        if verified_s3a_fallback is not None and (
            not baseline_verified
            or compute_coverage_snapshot(verified_s3a_fallback).total_open_seats
            < base_final_cov.total_open_seats
        ):
            s3a_fb = deepcopy(verified_s3a_fallback)
            s3a_cov = compute_coverage_snapshot(s3a_fb)
            s3a_shortfalls = compute_requirement_limited_shortfalls(
                s3a_fb, locked_state=locked_state
            )
            s3a_fb.requirement_shortfall_notes = s3a_shortfalls
            fb_final_diffs = (
                diff_driver_allocations(
                    base_weekly_counts,
                    compute_driver_weekly_counts(s3a_fb, regular_only=True),
                    drivers,
                    ranking_snapshots=raw_snapshots if rank_mode_active else None,
                    classification=diff_classification,
                    notes=diff_notes,
                )
                if base_is_solution
                else ()
            )
            logger.warning(
                "Consistency optimization fell back to verified post-Pass-2 Stage 3A schedule (%s).",
                reason,
            )
            diag_s3a = ConsistencySolveDiagnostics(
                consistency_enabled=True,
                kill_switched=False,
                rank_mode_active=rank_mode_active,
                baseline_status=str(baseline_res.status),
                baseline_runtime_seconds=round(baseline_elapsed, 4),
                baseline_coverage_proven_optimal=baseline_stage1_optimal,
                stage1_status=stage1_st,
                stage1_proven_optimal=stage1_opt,
                stage2_status=stage2_st,
                stage3a_status=stage3a_st,
                stage3a_verified=True,
                stage3b_status=stage3b_st,
                stage3c_status=stage3c_st,
                pass2_status=pass2_st,
                pass2_skipped_budget=pass2_skip,
                total_runtime_seconds=round(total_el, 4),
                consistency_overhead_seconds=round(
                    max(0.0, total_el - baseline_elapsed), 4
                ),
                allocation_lock_source=alloc_source,
                stage3a_vs_baseline_diffs=s3a_diffs,
                final_vs_baseline_diffs=fb_final_diffs,
                fallback_triggered=True,
                fallback_reason=reason,
                reference_cycle_starts=affinity_profile.reference_cycle_starts,
                is_same_cycle_preservation=affinity_profile.is_same_cycle_preservation,
                consistency_score_3b=c_score,
                coverage_baseline_final=base_final_cov if base_is_solution else None,
                coverage_returned_final=s3a_cov,
                protection_violations=violations,
                requirement_shortfall_notes=s3a_shortfalls,
            )
            s3a_fb.solve_time_seconds = float(total_el)
            if s3a_fb.status.startswith("OPTIMAL"):
                s3a_fb.status = s3a_fb.status.replace("OPTIMAL", "FEASIBLE", 1)
            s3a_fb.consistency_diagnostics = diag_s3a
            return s3a_fb, diag_s3a

        # 2. If baseline itself is verified ranked & hard-compliant, return validated baseline!
        if baseline_verified:
            base_shortfalls = compute_requirement_limited_shortfalls(
                baseline_res, locked_state=locked_state
            )
            baseline_res.requirement_shortfall_notes = base_shortfalls
            logger.warning(
                "Consistency optimization fell back to validated baseline schedule (%s).",
                reason,
            )
            diag = ConsistencySolveDiagnostics(
                consistency_enabled=True,
                kill_switched=False,
                rank_mode_active=rank_mode_active,
                baseline_status=str(baseline_res.status),
                baseline_runtime_seconds=round(baseline_elapsed, 4),
                baseline_coverage_proven_optimal=baseline_stage1_optimal,
                stage1_status=stage1_st,
                stage1_proven_optimal=stage1_opt,
                stage2_status=stage2_st,
                stage3a_status=stage3a_st,
                stage3a_verified=stage3a_ver,
                stage3b_status=stage3b_st,
                stage3c_status=stage3c_st,
                pass2_status=pass2_st,
                pass2_skipped_budget=pass2_skip,
                total_runtime_seconds=round(total_el, 4),
                consistency_overhead_seconds=round(
                    max(0.0, total_el - baseline_elapsed), 4
                ),
                allocation_lock_source=alloc_source,
                stage3a_vs_baseline_diffs=s3a_diffs,
                final_vs_baseline_diffs=(),
                fallback_triggered=True,
                fallback_reason=reason,
                reference_cycle_starts=affinity_profile.reference_cycle_starts,
                is_same_cycle_preservation=affinity_profile.is_same_cycle_preservation,
                consistency_score_3b=c_score,
                coverage_baseline_final=base_final_cov,
                coverage_returned_final=base_final_cov,
                protection_violations=violations,
                requirement_shortfall_notes=base_shortfalls,
            )
            # Preserve honest status (do not claim OPTIMAL if fallback occurred after a non-optimal stage)
            baseline_res.solve_time_seconds = float(total_el)
            if baseline_res.status.startswith("OPTIMAL"):
                baseline_res.status = baseline_res.status.replace(
                    "OPTIMAL", "FEASIBLE", 1
                )
            baseline_res.consistency_diagnostics = diag
            return baseline_res, diag

        # 3. Dual failure (neither baseline nor Stage 3A is verified ranked & hard-compliant): fail closed!
        abort_reason = (
            f"Dual verification failure (baseline unverified, {reason})"
            if reason
            else "Dual verification failure (neither baseline nor Stage 3A verified)"
        )
        logger.warning(
            "Consistency solver aborted closed (%s): %s",
            STATUS_CONSISTENCY_ABORTED,
            abort_reason,
        )
        abort_diag = ConsistencySolveDiagnostics(
            consistency_enabled=True,
            kill_switched=False,
            rank_mode_active=rank_mode_active,
            baseline_status=str(baseline_res.status),
            baseline_runtime_seconds=round(baseline_elapsed, 4),
            baseline_coverage_proven_optimal=baseline_stage1_optimal,
            stage1_status=stage1_st,
            stage1_proven_optimal=stage1_opt,
            stage2_status=stage2_st,
            stage3a_status=stage3a_st,
            stage3a_verified=False,
            stage3b_status=stage3b_st,
            stage3c_status=stage3c_st,
            pass2_status=pass2_st,
            pass2_skipped_budget=pass2_skip,
            total_runtime_seconds=round(total_el, 4),
            consistency_overhead_seconds=round(
                max(0.0, total_el - baseline_elapsed), 4
            ),
            allocation_lock_source=alloc_source,
            stage3a_vs_baseline_diffs=s3a_diffs,
            final_vs_baseline_diffs=(),
            fallback_triggered=False,
            fallback_reason=abort_reason,
            reference_cycle_starts=affinity_profile.reference_cycle_starts,
            is_same_cycle_preservation=affinity_profile.is_same_cycle_preservation,
            consistency_score_3b=c_score,
            coverage_baseline_final=base_final_cov if base_is_solution else None,
            coverage_returned_final=None,
            protection_violations=violations or (abort_reason,),
        )
        abort_res = _build_empty_failure_result(
            status=STATUS_CONSISTENCY_ABORTED,
            elapsed=total_el,
            fleet=fleet,
            sys_params=sys_params,
            cycle_dates=cycle_dates,
            drivers=drivers,
            config=config,
            seats_by_veh_day=seats_by_veh_day,
            diagnostics=abort_diag,
        )
        return abort_res, abort_diag

    # Reserve Pass 2 Fill-In budget if Pass 1 could have open seats and active fill-in drivers exist
    has_active_fill_ins = any(
        d.status.strip().lower() == "active" and drv_fill_in.get(d.name, False)
        for d in drivers
    )
    pass2_reserve = (
        min(
            1.0,
            max(0.25, total_time_budget * 0.12),
            max(0.0, post_baseline_budget * 0.35),
        )
        if (
            has_active_fill_ins
            and (
                not base_is_solution
                or not base_is_hard_compliant
                or base_p1_open_total > 0
            )
        )
        else 0.0
    )

    def _rem_before_p2() -> float:
        return max(0.0, _remaining() - pass2_reserve)

    if _rem_before_p2() <= 0.15:
        return _fallback_or_abort(reason="insufficient_budget_after_baseline")

    # ------------------------------------------------------------------
    # STEP 2: Approach B Phase 1 (Vehicle-Free Stages 1 -> 2 -> 3A)
    # ------------------------------------------------------------------
    core1 = _build_vehicle_free_core_model(
        fleet=fleet,
        drivers=drivers,
        cycle_dates=cycle_dates,
        config=config,
        locked_state=locked_state,
        veh_crew_sizes=veh_crew_sizes,
        drv_qualified=drv_qualified,
        drv_fill_in=drv_fill_in,
        scaled_targets=scaled_targets,
        rank_mode_active=rank_mode_active,
        include_weekend_slack=False,
    )

    # Stage 1: Coverage (no consistency, no weekend rest, no preferences)
    stage1_status_code: int = int(cp_model.OPTIMAL)
    stage1_solver: cp_model.CpSolver | None = None
    s1_violated_base_shift_cap = False
    best_u_s1 = 0
    if core1.unfilled_all:
        s1_avail = _rem_before_p2()
        if s1_avail <= 0.05:
            return _fallback_or_abort(reason="insufficient_budget_after_baseline")
        core1.model.minimize(sum(core1.unfilled_all))
        s1_cap = min(
            _remaining(),
            s1_avail,
            max(0.50, post_baseline_budget * 0.25),
        )
        stage1_status_code, stage1_solver = _run_cp_sat_stage(
            "stage_1",
            core1.model,
            time_limit_seconds=s1_cap,
            num_search_workers=effective_workers,
            random_seed=effective_seed,
        )
        if stage1_status_code not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            return _fallback_or_abort(
                reason=f"stage_1_{_status_name_clean(stage1_status_code).lower()}",
                stage1_st=_status_name_clean(stage1_status_code),
                stage1_opt=False,
            )
        best_u_s1 = round(stage1_solver.ObjectiveValue())
        if baseline_verified and best_u_s1 > base_p1_open_total:
            return _fallback_or_abort(
                reason=(
                    f"stage_1_coverage_worse_than_baseline "
                    f"({best_u_s1} > {base_p1_open_total})"
                ),
                stage1_st=_status_name_clean(stage1_status_code),
                stage1_opt=(stage1_status_code == cp_model.OPTIMAL),
            )
        s1_total_cap = (
            min(best_u_s1, base_p1_open_total) if baseline_verified else best_u_s1
        )
        core1.model.add(sum(core1.unfilled_all) <= s1_total_cap)
        if bool(config.strict_shift_type):
            if stage1_status_code == cp_model.OPTIMAL:
                for s in _SHIFTS_TUPLE:
                    s_vars = core1.unfilled_by_shift[s]
                    if s_vars:
                        s1_s_val = sum(stage1_solver.Value(v) for v in s_vars)
                        s_cap = (
                            min(s1_s_val, int(base_p1_open_by_shift.get(s, 0)))
                            if baseline_verified
                            else s1_s_val
                        )
                        core1.model.add(sum(s_vars) <= s_cap)
            elif baseline_verified and best_u_s1 == base_p1_open_total:
                for s in _SHIFTS_TUPLE:
                    s_vars = core1.unfilled_by_shift[s]
                    if s_vars:
                        b_s_cap = int(base_p1_open_by_shift.get(s, 0))
                        s1_s_val = sum(stage1_solver.Value(v) for v in s_vars)
                        if s1_s_val > b_s_cap:
                            s1_violated_base_shift_cap = True
                        core1.model.add(sum(s_vars) <= b_s_cap)

    stage1_st_name = _status_name_clean(stage1_status_code)
    stage1_proven_opt = stage1_status_code == cp_model.OPTIMAL

    # Stage 2: Weekend Rest (inject unlocked weekend slack variables ONLY now, F-06 / R-5)
    wknd_vars_p1: list[cp_model.IntVar] = []
    for d_idx, drv in enumerate(drivers):
        if drv.status.strip().lower() != "active" or drv_fill_in.get(drv.name, False):
            continue
        wknd_off_req = max(0, min(2, int(drv.min_weekend_days_off)))
        if wknd_off_req <= 0:
            continue
        max_wknd_work = 2 - wknd_off_req
        w1_wknd = [
            t
            for t in range(min(7, num_days))
            if calendar_weekday_idx(cycle_dates.week1_start, t) in (0, 6)
        ]
        if len(w1_wknd) > max_wknd_work and any(t >= freeze_cutoff for t in w1_wknd):
            locked_wknd_w1 = sum(
                int(locked_state.locked_driver_work.get((drv.name, t), 0))
                for t in w1_wknd
                if t < freeze_cutoff
            )
            slk1 = core1.model.new_int_var(0, len(w1_wknd), f"p1_wknd_w1_d{d_idx}")
            core1.model.add(
                sum(core1.work[(d_idx, t)] for t in w1_wknd)
                - max(max_wknd_work, locked_wknd_w1)
                <= slk1
            )
            wknd_vars_p1.append(slk1)
        if num_days > 7:
            w2_wknd = [
                t
                for t in range(7, min(14, num_days))
                if calendar_weekday_idx(cycle_dates.week1_start, t) in (0, 6)
            ]
            if len(w2_wknd) > max_wknd_work and any(
                t >= freeze_cutoff for t in w2_wknd
            ):
                locked_wknd_w2 = sum(
                    int(locked_state.locked_driver_work.get((drv.name, t), 0))
                    for t in w2_wknd
                    if t < freeze_cutoff
                )
                slk2 = core1.model.new_int_var(0, len(w2_wknd), f"p1_wknd_w2_d{d_idx}")
                core1.model.add(
                    sum(core1.work[(d_idx, t)] for t in w2_wknd)
                    - max(max_wknd_work, locked_wknd_w2)
                    <= slk2
                )
                wknd_vars_p1.append(slk2)

    stage2_status_code: int = int(cp_model.OPTIMAL)
    stage2_solver = None if s1_violated_base_shift_cap else stage1_solver
    best_wknd_s2 = 0
    if wknd_vars_p1:
        # Check whether Stage 1 solution already achieves 0 unlocked weekend slack
        s1_wknd_est: int | None = None
        if s1_violated_base_shift_cap and baseline_verified:
            if unlocked_base_wknd_slack == 0:
                s1_wknd_est = 0
        elif stage1_solver is not None:
            est_val = 0
            for d_idx, drv in enumerate(drivers):
                if drv.status.strip().lower() != "active" or drv_fill_in.get(
                    drv.name, False
                ):
                    continue
                wknd_off_req = max(0, min(2, int(drv.min_weekend_days_off)))
                if wknd_off_req <= 0:
                    continue
                max_wknd_work = 2 - wknd_off_req
                for rng in (
                    range(min(7, num_days)),
                    range(7, min(14, num_days)) if num_days > 7 else range(0),
                ):
                    wd_list = [
                        t
                        for t in rng
                        if calendar_weekday_idx(cycle_dates.week1_start, t) in (0, 6)
                    ]
                    if len(wd_list) > max_wknd_work and any(
                        t >= freeze_cutoff for t in wd_list
                    ):
                        locked_wd = sum(
                            int(locked_state.locked_driver_work.get((drv.name, t), 0))
                            for t in wd_list
                            if t < freeze_cutoff
                        )
                        w_cnt = sum(
                            stage1_solver.Value(core1.work[(d_idx, t)]) for t in wd_list
                        )
                        est_val += max(0, w_cnt - max(max_wknd_work, locked_wd))
            s1_wknd_est = est_val

        if s1_wknd_est == 0:
            core1.model.add(sum(wknd_vars_p1) == 0)
            best_wknd_s2 = 0
        else:
            s2_avail = _rem_before_p2()
            if s2_avail <= 0.05:
                return _fallback_or_abort(
                    reason="stage_2_timeout_no_budget",
                    stage1_st=stage1_st_name,
                    stage1_opt=stage1_proven_opt,
                    stage2_st="TIMEOUT",
                )
            if s1_violated_base_shift_cap and baseline_verified:
                core1.model.clear_hints()
                for key, var in core1.work_s.items():
                    core1.model.add_hint(var, int(base_p1_work_s.get(key, 0)))
            elif stage1_solver is not None:
                core1.model.clear_hints()
                for var in core1.work_s.values():
                    core1.model.add_hint(var, stage1_solver.Value(var))
            core1.model.minimize(sum(wknd_vars_p1))
            s2_cap = min(
                _remaining(),
                s2_avail,
                max(0.30, post_baseline_budget * 0.18),
            )
            stage2_status_code, stage2_solver = _run_cp_sat_stage(
                "stage_2",
                core1.model,
                time_limit_seconds=s2_cap,
                num_search_workers=effective_workers,
                random_seed=effective_seed,
            )
            if stage2_status_code not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
                return _fallback_or_abort(
                    reason=f"stage_2_{_status_name_clean(stage2_status_code).lower()}",
                    stage1_st=stage1_st_name,
                    stage1_opt=stage1_proven_opt,
                    stage2_st=_status_name_clean(stage2_status_code),
                )
            best_wknd_s2 = round(stage2_solver.ObjectiveValue())
            if baseline_verified and best_wknd_s2 > unlocked_base_wknd_slack:
                return _fallback_or_abort(
                    reason=(
                        f"stage_2_weekend_rest_worse_than_baseline "
                        f"({best_wknd_s2} > {unlocked_base_wknd_slack})"
                    ),
                    stage1_st=stage1_st_name,
                    stage1_opt=stage1_proven_opt,
                    stage2_st=_status_name_clean(stage2_status_code),
                )
            wknd_cap_s2 = (
                min(best_wknd_s2, unlocked_base_wknd_slack)
                if baseline_verified
                else best_wknd_s2
            )
            core1.model.add(sum(wknd_vars_p1) <= wknd_cap_s2)

    stage2_st_name = _status_name_clean(stage2_status_code)

    # ------------------------------------------------------------------
    # Stage 3A (Amendment #2): Pure Ranking, Attendance Tiers & Allocations
    # NEVER extracts allocations from Stage 2 if Stage 3A fails or times out!
    # ------------------------------------------------------------------
    s3a_rem = _remaining() - pass2_reserve
    if s3a_rem <= 0.10:
        return _fallback_or_abort(
            reason="stage_3a_timeout_no_budget",
            stage1_st=stage1_st_name,
            stage1_opt=stage1_proven_opt,
            stage2_st=stage2_st_name,
            stage3a_st="TIMEOUT",
        )

    s3a_terms = _add_stage_3a_allocation_terms(
        core1,
        drivers=drivers,
        drv_fill_in=drv_fill_in,
        locked_state=locked_state,
        num_days=num_days,
        config=config,
        scaled_targets=scaled_targets,
        snap_lookup=snap_lookup,
        rank_mode_active=rank_mode_active,
        rank_shift_bonus_by_driver=rank_shift_bonus_by_driver,
    )
    if stage2_solver is not None:
        core1.model.clear_hints()
        for var in core1.work_s.values():
            core1.model.add_hint(var, stage2_solver.Value(var))
    elif s1_violated_base_shift_cap and baseline_verified:
        core1.model.clear_hints()
        for key, var in core1.work_s.items():
            core1.model.add_hint(var, int(base_p1_work_s.get(key, 0)))
    if s3a_terms:
        core1.model.maximize(sum(s3a_terms))

    s3a_cap = min(
        _remaining(),
        s3a_rem,
        max(0.45, post_baseline_budget * 0.28),
        max(0.10, s3a_rem * 0.50),
    )
    stage3a_status_code, stage3a_solver = _run_cp_sat_stage(
        "stage_3a",
        core1.model,
        time_limit_seconds=s3a_cap,
        num_search_workers=effective_workers,
        random_seed=effective_seed,
    )
    stage3a_st_name = _status_name_clean(stage3a_status_code)

    # Amendment #2: Strictly reject UNKNOWN / INFEASIBLE / MODEL_INVALID (never fall back to Stage 2 counts!)
    if stage3a_status_code not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return _fallback_or_abort(
            reason=f"stage_3a_{stage3a_st_name.lower()}",
            stage1_st=stage1_st_name,
            stage1_opt=stage1_proven_opt,
            stage2_st=stage2_st_name,
            stage3a_st=stage3a_st_name,
            stage3a_ver=False,
        )

    # Extract Stage 3A work_s and weekly allocations
    s3a_work_s: dict[tuple[int, int, str], int] = {
        key: int(stage3a_solver.Value(var)) for key, var in core1.work_s.items()
    }
    s3a_weekly_counts: dict[str, tuple[int, int, int]] = {}
    for d_idx, drv in enumerate(drivers):
        if drv.status.strip().lower() != "active" or drv_fill_in.get(drv.name, False):
            continue
        w1 = sum(
            int(stage3a_solver.Value(core1.work[(d_idx, t)]))
            for t in range(min(7, num_days))
        )
        w2 = sum(
            int(stage3a_solver.Value(core1.work[(d_idx, t)]))
            for t in range(7, num_days)
        )
        s3a_weekly_counts[drv.name] = (w1, w2, w1 + w2)

    def _materialize_s3a_post_pass2(
        work_s_in: Mapping[tuple[int, int, str], int],
    ) -> tuple[
        dict[tuple[int, str, str], str],
        ScheduleResult,
        bool,
        bool,
        int,
        dict[tuple[int, str], int],
        dict[tuple[int, str], int],
        dict[str, int],
    ]:
        p1_grid = _map_work_s_to_vehicles_deterministic(
            work_s_in,
            fleet=fleet,
            drivers=drivers,
            cycle_dates=cycle_dates,
            freeze_cutoff=freeze_cutoff,
            locked_state=locked_state,
            prev_result=prev_result,
            seats_by_veh_day=seats_by_veh_day,
            veh_crew_sizes=veh_crew_sizes,
            drv_qualified=drv_qualified,
        )
        p1_open_tot, p1_by_ds, p1_2c_by_ds, p1_by_shf = (
            _extract_pass1_open_by_ds_from_grid(
                p1_grid,
                fleet=fleet,
                num_days=num_days,
                freeze_cutoff=freeze_cutoff,
                seats_by_veh_day=seats_by_veh_day,
                veh_crew_sizes=veh_crew_sizes,
            )
        )
        need_p2_eval = (
            p1_open_tot > 0
            and has_active_fill_ins
            and ((not baseline_verified) or (p1_open_tot < base_p1_open_total))
        )
        p2_evaluated = need_p2_eval or (p1_open_tot == 0) or (not has_active_fill_ins)
        p2_skip_s3a = False
        p2_status_s3a: int | None = None
        if need_p2_eval:
            s3a_p2_cap = min(_remaining(), 1.0, max(0.06, _remaining() * 0.35))
            post_grid, post_unfilled, p2_status_s3a, p2_skip_s3a, _p2_delta = (
                run_pass2_fill_in(dict(p1_grid), s3a_p2_cap)
            )
        else:
            post_grid = dict(p1_grid)
            post_unfilled = p1_open_tot

        s3a_assigns, s3a_clean_grid, s3a_drv_lookup = (
            _rebuild_assignments_and_lookups_from_grid(
                post_grid,
                fleet,
                drivers,
                cycle_dates,
                existing_driver_lookup=locked_existing_lookup,
            )
        )
        s3a_all_opt = (
            stage1_status_code == cp_model.OPTIMAL
            and stage2_status_code == cp_model.OPTIMAL
            and stage3a_status_code == cp_model.OPTIMAL
            and not p2_skip_s3a
            and (p2_status_s3a is None or p2_status_s3a == cp_model.OPTIMAL)
        )
        st_label = "OPTIMAL" if s3a_all_opt else "FEASIBLE"
        if freeze_cutoff > 0:
            st_label = f"{st_label} (Locked Days 0–{freeze_cutoff - 1})"
        if post_unfilled > 0:
            st_label = (
                f"{st_label} ({post_unfilled} Open Seat"
                f"{'s' if post_unfilled != 1 else ''})"
            )
        res_out = ScheduleResult(
            status=st_label,
            objective_value=float(stage3a_solver.ObjectiveValue()),
            solve_time_seconds=0.0,
            fleet=fleet,
            system_params=sys_params,
            cycle_dates=cycle_dates,
            driver_profiles=drivers,
            assignments=s3a_assigns,
            grid_lookup=s3a_clean_grid,
            driver_lookup=s3a_drv_lookup,
            config=config,
        )
        return (
            p1_grid,
            res_out,
            p2_skip_s3a,
            p2_evaluated,
            p1_open_tot,
            p1_by_ds,
            p1_2c_by_ds,
            p1_by_shf,
        )

    (
        _s3a_p1_grid,
        s3a_final_res,
        s3a_p2_skipped,
        s3a_p2_evaluated,
        s3a_p1_open_total,
        s3a_p1_open_by_ds,
        s3a_p1_open_2crew_by_ds,
        s3a_p1_open_by_shift,
    ) = _materialize_s3a_post_pass2(s3a_work_s)
    s3a_final_cov = compute_coverage_snapshot(s3a_final_res)

    # Case 1B tie-protection: when Stage 3A genuinely improves post-Pass-2 final coverage over a
    # verified baseline, avoid gratuitously perturbing unrelated shifts or symmetric driver splits!
    if (
        baseline_verified
        and s3a_p2_evaluated
        and s3a_final_cov.total_open_seats < base_final_cov.total_open_seats
    ):
        updated_s3a = False
        if (
            stage3a_status_code == cp_model.OPTIMAL
            and s3a_terms
            and (_remaining() - pass2_reserve) > 0.15
        ):
            best_s3a_obj = round(stage3a_solver.ObjectiveValue())
            core1.model.add(sum(s3a_terms) >= best_s3a_obj)
            l1_terms: list[cp_model.IntVar] = []
            for d_idx, drv in enumerate(drivers):
                if drv.status.strip().lower() != "active" or drv_fill_in.get(
                    drv.name, False
                ):
                    continue
                b_w1, b_w2, _ = base_weekly_counts.get(drv.name, (0, 0, 0))
                dw1 = core1.model.new_int_var(0, 7, f"s3a_tie_dw1_d{d_idx}")
                core1.model.add(dw1 >= core1.w1_exprs[d_idx] - int(b_w1))
                core1.model.add(dw1 >= int(b_w1) - core1.w1_exprs[d_idx])
                l1_terms.append(dw1)
                if num_days > 7:
                    dw2 = core1.model.new_int_var(0, 7, f"s3a_tie_dw2_d{d_idx}")
                    core1.model.add(dw2 >= core1.w2_exprs[d_idx] - int(b_w2))
                    core1.model.add(dw2 >= int(b_w2) - core1.w2_exprs[d_idx])
                    l1_terms.append(dw2)
            if l1_terms:
                core1.model.clear_hints()
                for key, var in core1.work_s.items():
                    core1.model.add_hint(var, s3a_work_s[key])
                core1.model.minimize(sum(l1_terms))
                tie_cap = min(
                    _remaining(),
                    _rem_before_p2(),
                    0.20,
                    max(0.08, _rem_before_p2() * 0.25),
                )
                tie_st, tie_slv = _run_cp_sat_stage(
                    "stage_3a_tiebreak",
                    core1.model,
                    time_limit_seconds=tie_cap,
                    num_search_workers=effective_workers,
                    random_seed=effective_seed,
                )
                if tie_st in (cp_model.OPTIMAL, cp_model.FEASIBLE):
                    s3a_work_s = {
                        key: int(tie_slv.Value(var))
                        for key, var in core1.work_s.items()
                    }
                    updated_s3a = True
                    # Recompute post-tiebreak Pass 1 open-by-shift before strict-shift copy check.
                    s3a_p1_open_by_shift = {
                        s_k: sum(
                            max(
                                0,
                                sum(
                                    len(seats_by_veh_day[(v_idx, t)])
                                    for v_idx, v_spec in enumerate(fleet)
                                    if v_spec.is_active_on_day(t)
                                )
                                - sum(
                                    s3a_work_s.get((d_idx, t, s_k), 0)
                                    for d_idx in range(len(drivers))
                                ),
                            )
                            for t in range(freeze_cutoff, num_days)
                        )
                        for s_k in _SHIFTS_TUPLE
                    }

        if bool(config.strict_shift_type):
            for s_chk in _SHIFTS_TUPLE:
                if s3a_final_cov.open_by_shift.get(
                    s_chk, 0
                ) == base_final_cov.open_by_shift.get(
                    s_chk, 0
                ) and s3a_p1_open_by_shift.get(s_chk, 0) == int(
                    base_p1_open_by_shift.get(s_chk, 0)
                ):
                    for d_idx, drv in enumerate(drivers):
                        if (
                            drv.status.strip().lower() == "active"
                            and not drv_fill_in.get(drv.name, False)
                            and normalize_raw_shift(drv.shift_type) == s_chk
                        ):
                            for t in range(num_days):
                                s3a_work_s[(d_idx, t, s_chk)] = int(
                                    base_p1_work_s.get((d_idx, t, s_chk), 0)
                                )
                            updated_s3a = True

        if updated_s3a:
            for d_idx, drv in enumerate(drivers):
                if drv.status.strip().lower() != "active" or drv_fill_in.get(
                    drv.name, False
                ):
                    continue
                w1 = sum(
                    s3a_work_s[(d_idx, t, "Morning")]
                    + s3a_work_s[(d_idx, t, "Afternoon")]
                    for t in range(min(7, num_days))
                )
                w2 = sum(
                    s3a_work_s[(d_idx, t, "Morning")]
                    + s3a_work_s[(d_idx, t, "Afternoon")]
                    for t in range(7, num_days)
                )
                s3a_weekly_counts[drv.name] = (w1, w2, w1 + w2)
            (
                _s3a_p1_grid,
                s3a_final_res,
                s3a_p2_skipped,
                s3a_p2_evaluated,
                s3a_p1_open_total,
                s3a_p1_open_by_ds,
                s3a_p1_open_2crew_by_ds,
                s3a_p1_open_by_shift,
            ) = _materialize_s3a_post_pass2(s3a_work_s)
            s3a_final_cov = compute_coverage_snapshot(s3a_final_res)

    # Amendment #2 & R-4: Independently verify post-Pass-2 Stage 3A hard guardrails & ranking compliance
    s3a_verified = True
    s3a_verify_fail_reason = ""
    s3a_hard_viols = _check_hard_schedule_guardrails(
        s3a_final_res,
        baseline_res if base_is_hard_compliant else s3a_final_res,
        locked_state=locked_state,
    )
    if s3a_hard_viols:
        s3a_verified = False
        s3a_verify_fail_reason = (
            f"stage_3a_hard_guardrail_violation: {s3a_hard_viols[0]}"
        )
    elif s3a_p2_skipped and s3a_final_cov.total_open_seats > 0 and has_active_fill_ins:
        s3a_verified = False
        s3a_verify_fail_reason = "stage_3a_pass2_skipped_budget"
    elif (
        baseline_verified
        and s3a_p2_evaluated
        and s3a_final_cov.total_open_seats > base_final_cov.total_open_seats
    ):
        s3a_verified = False
        s3a_verify_fail_reason = (
            f"stage_3a_final_coverage_worse_than_baseline "
            f"({s3a_final_cov.total_open_seats} > {base_final_cov.total_open_seats})"
        )
    elif rank_mode_active and raw_snapshots:
        s3a_audit = audit_ranking_and_attendance_compliance(
            s3a_final_res, raw_snapshots, locked_state=locked_state
        )
        s3a_score = _evaluate_stage_3a_score_from_counts(
            s3a_weekly_counts,
            drivers=drivers,
            drv_fill_in=drv_fill_in,
            locked_state=locked_state,
            num_days=num_days,
            config=config,
            scaled_targets=scaled_targets,
            snap_lookup=snap_lookup,
            rank_mode_active=rank_mode_active,
            rank_shift_bonus_by_driver=rank_shift_bonus_by_driver,
        )
        if s3a_audit.hard_ceiling_violations > 0:
            s3a_verified = False
            s3a_verify_fail_reason = "stage_3a_hard_ceiling_violation"
        elif (
            (not baseline_verified)
            or (
                s3a_p2_evaluated
                and s3a_final_cov.total_open_seats < base_final_cov.total_open_seats
            )
            or (s3a_p1_open_total < base_p1_open_total)
        ):
            if s3a_audit.illegitimate_inversions:
                s3a_verified = False
                s3a_verify_fail_reason = "stage_3a_illegitimate_rank_inversion"
            elif (
                stage3a_status_code == cp_model.FEASIBLE
                and base_is_hard_compliant
                and s3a_final_cov.total_open_seats == base_final_cov.total_open_seats
                and s3a_p1_open_total == base_p1_open_total
                and s3a_score < base_s3a_score
            ):
                s3a_verified = False
                s3a_verify_fail_reason = "stage_3a_feasible_suboptimal_vs_baseline"
        elif base_rank_audit is not None:
            if s3a_audit.tier2_excess > base_rank_audit.tier2_excess:
                s3a_verified = False
                s3a_verify_fail_reason = "stage_3a_tier2_excess_regression"
            elif s3a_audit.hard_floor_shortfall > base_rank_audit.hard_floor_shortfall:
                s3a_verified = False
                s3a_verify_fail_reason = "stage_3a_hard_floor_regression"
            elif s3a_audit.soft_min_shortfall > base_rank_audit.soft_min_shortfall:
                s3a_verified = False
                s3a_verify_fail_reason = "stage_3a_soft_min_regression"
            else:
                base_illegit_keys = {
                    (b_inv.higher_driver, b_inv.lower_driver, b_inv.week_num)
                    for b_inv in base_rank_audit.illegitimate_inversions
                }
                new_illegit = []
                for inv in s3a_audit.illegitimate_inversions:
                    base_h_cnt = base_weekly_counts.get(inv.higher_driver, (0, 0, 0))[
                        inv.week_num - 1
                    ]
                    base_l_cnt = base_weekly_counts.get(inv.lower_driver, (0, 0, 0))[
                        inv.week_num - 1
                    ]
                    inv_key = (inv.higher_driver, inv.lower_driver, inv.week_num)
                    if (
                        (inv_key not in base_illegit_keys)
                        or (
                            (inv.lower_shifts - inv.higher_shifts)
                            > (base_l_cnt - base_h_cnt)
                        )
                        or (inv.lower_shifts > base_l_cnt)
                    ):
                        new_illegit.append(inv)
                if new_illegit:
                    s3a_verified = False
                    s3a_verify_fail_reason = "stage_3a_illegitimate_rank_inversion"
                elif (
                    stage3a_status_code == cp_model.FEASIBLE
                    and s3a_score < base_s3a_score
                ):
                    # FEASIBLE Stage 3A timed out before reaching baseline's pure ranking score
                    s3a_verified = False
                    s3a_verify_fail_reason = "stage_3a_feasible_suboptimal_vs_baseline"

    if not s3a_verified:
        return _fallback_or_abort(
            reason=s3a_verify_fail_reason or "stage_3a_feasible_unverified",
            stage1_st=stage1_st_name,
            stage1_opt=stage1_proven_opt,
            stage2_st=stage2_st_name,
            stage3a_st=stage3a_st_name,
            stage3a_ver=False,
        )

    # ------------------------------------------------------------------
    # Amendment #3 + R-4 (F-21 & F-22): Post-Pass-2 Coverage & Verified Baseline Lock
    # Compare FINAL post-Pass-2 coverage (`s3a_final_cov` vs `base_final_cov`) and `baseline_verified`:
    #   • Case 1A (`baseline_verified` and equal final coverage, even when Fill-In covered Pass 1 open seat):
    #     lock compliant `base_weekly_counts` (`enforce_baseline_allocation_parity=True`).
    #   • Case 1B (`baseline_verified` and strictly better post-Pass-2 final coverage):
    #     lock verified Stage 3A `(w1, w2)` counts (with unaffected shifts preserved) & log diffs.
    #   • Case 3A / R-4 (`not baseline_verified`, e.g. unranked baseline or noncompliant legacy reference):
    #     NEVER overwrite verified Stage 3A with unverified baseline counts!
    # ------------------------------------------------------------------
    post_pass2_improved_coverage = (
        baseline_verified
        and s3a_p2_evaluated
        and s3a_final_cov.total_open_seats < base_final_cov.total_open_seats
    )
    use_stage3a_reference = (not baseline_verified) or post_pass2_improved_coverage

    if not baseline_verified:
        s3a_diff_classification = (
            "noncompliant_reference_replaced_by_stage3a"
            if not base_is_hard_compliant
            else "unranked_baseline_replaced_by_stage3a"
        )
        s3a_diff_notes = (
            "Baseline/reference schedule failed hard requirement guardrails; adopting "
            "independently verified compliant Stage 3A allocations."
            if not base_is_hard_compliant
            else "Baseline solver did not produce a verified ranked Stage 3 schedule; "
            "adopting independently verified ranked Stage 3A allocations."
        )
    elif post_pass2_improved_coverage:
        s3a_diff_classification = "coverage_improvement_over_feasible_baseline"
        s3a_diff_notes = (
            "Post-Pass-2 final coverage strictly improved over the time-limited FEASIBLE "
            "baseline while preserving unaffected shift allocations."
        )
    else:
        s3a_diff_classification = "stage3a_vs_baseline_anomaly"
        s3a_diff_notes = (
            "Pure Stage 3A diverged from unmodified existing solver at equal post-Pass-2 "
            "final coverage. Preserving verified baseline weekly allocations per Amendment #3."
        )

    s3a_vs_base_diffs = (
        diff_driver_allocations(
            base_weekly_counts,
            s3a_weekly_counts,
            drivers,
            ranking_snapshots=raw_snapshots if rank_mode_active else None,
            classification=s3a_diff_classification,
            notes=s3a_diff_notes,
        )
        if base_is_solution
        else ()
    )

    if not baseline_verified:
        allocation_lock_source = "stage_3a_verified_over_unverified_baseline"
        locked_w1_w2: dict[str, tuple[int, int]] = {
            drv_name: (counts[0], counts[1])
            for drv_name, counts in s3a_weekly_counts.items()
        }
        phase2_warm_work_s = s3a_work_s
    elif post_pass2_improved_coverage:
        allocation_lock_source = "stage_3a_improved_coverage"
        locked_w1_w2 = {
            drv_name: (counts[0], counts[1])
            for drv_name, counts in s3a_weekly_counts.items()
        }
        phase2_warm_work_s = s3a_work_s
    elif s3a_vs_base_diffs:
        allocation_lock_source = "baseline_hybrid_lock"
        locked_w1_w2 = {
            drv_name: (counts[0], counts[1])
            for drv_name, counts in base_weekly_counts.items()
        }
        phase2_warm_work_s = base_p1_work_s
        logger.info(
            "Detected %d Stage 3A vs. verified baseline weekly allocation difference(s) at equal "
            "final coverage; enforcing hybrid baseline allocation lock per Amendment #3 / R-4.",
            len(s3a_vs_base_diffs),
        )
    else:
        allocation_lock_source = "stage_3a_matched_baseline"
        locked_w1_w2 = {
            drv_name: (counts[0], counts[1])
            for drv_name, counts in s3a_weekly_counts.items()
        }
        phase2_warm_work_s = base_p1_work_s

    target_p1_open_total = (
        s3a_p1_open_total if use_stage3a_reference else base_p1_open_total
    )
    target_p1_open_by_ds = (
        s3a_p1_open_by_ds if use_stage3a_reference else base_p1_open_by_ds
    )
    target_p1_open_2crew_by_ds = (
        s3a_p1_open_2crew_by_ds if use_stage3a_reference else base_p1_open_2crew_by_ds
    )
    unlocked_target_wknd_slack = (
        best_wknd_s2
        if not baseline_verified
        else max(0, base_wknd_slack - locked_wknd_slack)
    )
    protection_reference_res = s3a_final_res if use_stage3a_reference else baseline_res

    if has_active_fill_ins and target_p1_open_total > 0 and pass2_reserve == 0.0:
        pass2_reserve = min(
            1.0,
            max(0.25, total_time_budget * 0.12),
            max(0.0, _remaining() * 0.35),
        )

    # ------------------------------------------------------------------
    # STEP 3: Approach B Phase 2 — Stage 3B Week-to-Week Consistency
    # Fresh clean vehicle-free CpModel (ZERO dev_sq vars) with:
    #   • Per-(date, shift, crew) coverage <= target Pass 1 open seats
    #   • Weekend rest slack <= target weekend rest slack
    #   • Exact individual (w1, w2) == locked_w1_w2 for every regular driver
    # ------------------------------------------------------------------
    s3b_rem = _remaining() - pass2_reserve
    if s3b_rem <= 0.10:
        return _fallback_or_abort(
            reason="stage_3b_timeout_no_budget",
            stage1_st=stage1_st_name,
            stage1_opt=stage1_proven_opt,
            stage2_st=stage2_st_name,
            stage3a_st=stage3a_st_name,
            stage3a_ver=True,
            stage3b_st="TIMEOUT",
            alloc_source=allocation_lock_source,
            s3a_diffs=s3a_vs_base_diffs,
            verified_s3a_fallback=s3a_final_res,
            diff_classification=s3a_diff_classification,
            diff_notes=s3a_diff_notes,
        )

    core2 = _build_vehicle_free_core_model(
        fleet=fleet,
        drivers=drivers,
        cycle_dates=cycle_dates,
        config=config,
        locked_state=locked_state,
        veh_crew_sizes=veh_crew_sizes,
        drv_qualified=drv_qualified,
        drv_fill_in=drv_fill_in,
        scaled_targets=scaled_targets,
        rank_mode_active=rank_mode_active,
        include_weekend_slack=True,
    )

    # Hard Amendment #1 per-(date, shift, crew) coverage locks
    if use_stage3a_reference:
        core2.model.add(sum(core2.unfilled_all) <= int(target_p1_open_total))
    for t in range(freeze_cutoff, num_days):
        for s in _SHIFTS_TUPLE:
            core2.model.add(
                core2.u_1[(t, s)] + core2.u_2[(t, s)]
                <= int(target_p1_open_by_ds.get((t, s), 0))
            )
            core2.model.add(
                core2.u_2[(t, s)] <= int(target_p1_open_2crew_by_ds.get((t, s), 0))
            )

    # Hard unlocked weekend rest lock (`sum(unlocked_wknd_slack_vars) <= max(0, base_wknd_slack - locked_wknd_slack)`, F-06 / R-5)
    if core2.wknd_slack_vars:
        core2.model.add(sum(core2.wknd_slack_vars) <= int(unlocked_target_wknd_slack))

    # Hard Amendment #3 exact individual weekly allocation locks
    for d_idx, drv in enumerate(drivers):
        if drv.status.strip().lower() != "active" or drv_fill_in.get(drv.name, False):
            continue
        exp_w1, exp_w2 = locked_w1_w2[drv.name]
        core2.model.add(core2.w1_exprs[d_idx] == int(exp_w1))
        if num_days > 7:
            core2.model.add(core2.w2_exprs[d_idx] == int(exp_w2))

    # Consistency objective terms (Signal 1 + Signal 2 + bounded rank tie-break; zero vehicle terms, `R-9`)
    s3b_terms, s3b_same_day = _build_consistency_objective_terms(
        core2.model,
        core2.work,
        work_s=core2.work_s,
        strict_shift_type=bool(config.strict_shift_type),
        locked_state=locked_state,
        drivers=drivers,
        drv_fill_in=drv_fill_in,
        cycle_dates=cycle_dates,
        freeze_cutoff=freeze_cutoff,
        affinity_profile=affinity_profile,
        rank_mode_active=rank_mode_active,
        rank_pos_by_driver=rank_pos_by_driver,
        var_prefix="s3b",
    )
    if s3b_terms:
        core2.model.maximize(sum(s3b_terms))

    # Guaranteed-feasible warm-start from locked reference Pass 1 work_s
    for key, var in core2.work_s.items():
        core2.model.add_hint(var, int(phase2_warm_work_s.get(key, 0)))
    for (d_idx, t1, s), sd_var in s3b_same_day.items():
        w1_h = int(phase2_warm_work_s.get((d_idx, t1, s), 0))
        w2_h = int(phase2_warm_work_s.get((d_idx, t1 + 7, s), 0))
        core2.model.add_hint(sd_var, 1 if w1_h == w2_h else 0)

    s3b_cap = min(
        _remaining(),
        s3b_rem,
        max(0.45, post_baseline_budget * 0.30),
        max(0.10, s3b_rem * 0.50),
    )
    stage3b_status_code, stage3b_solver = _run_cp_sat_stage(
        "stage_3b",
        core2.model,
        time_limit_seconds=s3b_cap,
        num_search_workers=effective_workers,
        random_seed=effective_seed,
    )
    stage3b_st_name = _status_name_clean(stage3b_status_code)

    if stage3b_status_code not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return _fallback_or_abort(
            reason=f"stage_3b_{stage3b_st_name.lower()}",
            stage1_st=stage1_st_name,
            stage1_opt=stage1_proven_opt,
            stage2_st=stage2_st_name,
            stage3a_st=stage3a_st_name,
            stage3a_ver=True,
            stage3b_st=stage3b_st_name,
            alloc_source=allocation_lock_source,
            s3a_diffs=s3a_vs_base_diffs,
            verified_s3a_fallback=s3a_final_res,
            diff_classification=s3a_diff_classification,
            diff_notes=s3a_diff_notes,
        )

    best_3b_score = round(stage3b_solver.ObjectiveValue()) if s3b_terms else 0
    s3b_work_s = {
        key: int(stage3b_solver.Value(var)) for key, var in core2.work_s.items()
    }
    s3b_work = {key: int(stage3b_solver.Value(var)) for key, var in core2.work.items()}

    # ------------------------------------------------------------------
    # STEP 4: Approach B Phase 2 — Two-Step Stage 3C (Secondary Objectives)
    #   3C-1: Instant exact vehicle map with fixed `s3b_work_s` (<0.1s)
    #   3C-2: Joint secondary polish with `consistency >= best_3b_score` locked
    # ------------------------------------------------------------------
    slot_weights = _compute_driver_vehicle_slot_weights(
        fleet=fleet,
        drivers=drivers,
        config=config,
        freeze_cutoff=freeze_cutoff,
        num_days=num_days,
        veh_crew_sizes=veh_crew_sizes,
        drv_qualified=drv_qualified,
        drv_fill_in=drv_fill_in,
        any_two_person_active=any_two_person_active,
        rank_mode_active=rank_mode_active,
        rank_pos_by_driver=rank_pos_by_driver,
        prev_result=prev_result,
        anchor_to_reference=anchor_to_reference,
    )

    s3c1_cap = min(_remaining(), 0.50, max(0.05, _rem_before_p2()))
    s3c1_status_code, grid_3c1, x_3c1 = _solve_stage_3c1_vehicle_assignment(
        s3b_work_s,
        fleet=fleet,
        drivers=drivers,
        cycle_dates=cycle_dates,
        freeze_cutoff=freeze_cutoff,
        locked_state=locked_state,
        prev_result=prev_result,
        seats_by_veh_day=seats_by_veh_day,
        veh_crew_sizes=veh_crew_sizes,
        drv_qualified=drv_qualified,
        slot_weights=slot_weights,
        time_limit_seconds=s3c1_cap,
        num_search_workers=effective_workers,
        max_open_2crew_by_ds=target_p1_open_2crew_by_ds,
        random_seed=effective_seed,
    )

    chosen_p1_grid = grid_3c1
    stage3c_status_code = s3c1_status_code
    final_obj_val = float(best_3b_score)

    s3c2_rem = min(_remaining(), _rem_before_p2()) - 0.05
    if s3c2_rem > 0.20:
        s3c2_cap = min(_remaining(), s3c2_rem)
        s3c2_status_code, grid_3c2, s3c2_obj = _solve_stage_3c2_joint_polish(
            fleet=fleet,
            drivers=drivers,
            cycle_dates=cycle_dates,
            config=config,
            freeze_cutoff=freeze_cutoff,
            locked_state=locked_state,
            prev_result=prev_result,
            seats_by_veh_day=seats_by_veh_day,
            veh_crew_sizes=veh_crew_sizes,
            drv_qualified=drv_qualified,
            drv_fill_in=drv_fill_in,
            rank_mode_active=rank_mode_active,
            rank_pos_by_driver=rank_pos_by_driver,
            affinity_profile=affinity_profile,
            slot_weights=slot_weights,
            base_p1_open_by_ds=target_p1_open_by_ds,
            base_p1_open_2crew_by_ds=target_p1_open_2crew_by_ds,
            max_total_open=target_p1_open_total,
            max_wknd_slack=unlocked_target_wknd_slack,
            locked_w1_w2=locked_w1_w2,
            min_consistency_score=best_3b_score,
            incumbent_x=x_3c1,
            incumbent_work=s3b_work,
            incumbent_work_s=s3b_work_s,
            time_limit_seconds=s3c2_cap,
            num_search_workers=effective_workers,
            random_seed=effective_seed,
        )
        if grid_3c2 is not None and s3c2_status_code in (
            cp_model.OPTIMAL,
            cp_model.FEASIBLE,
        ):
            chosen_p1_grid = grid_3c2
            stage3c_status_code = s3c2_status_code
            final_obj_val = s3c2_obj
        else:
            # Stage 3C-2 timed out; retain validated 3C-1 vehicle assignment cleanly
            stage3c_status_code = int(cp_model.FEASIBLE)
    else:
        if stage3c_status_code == cp_model.OPTIMAL:
            stage3c_status_code = int(cp_model.FEASIBLE)

    stage3c_st_name = _status_name_clean(stage3c_status_code)

    # ------------------------------------------------------------------
    # STEP 5: Pass 2 Fill-In Drivers (Unchanged Isolation + Reserved Budget)
    # ------------------------------------------------------------------
    pass2_budget = _remaining()
    (
        final_raw_grid,
        final_unfilled_cnt,
        pass2_status_code,
        pass2_skipped,
        pass2_obj_delta,
    ) = run_pass2_fill_in(dict(chosen_p1_grid), pass2_budget)
    pass2_st_name = (
        "SKIPPED_BUDGET"
        if pass2_skipped
        else (
            _status_name_clean(pass2_status_code)
            if pass2_status_code is not None
            else "NOT_NEEDED"
        )
    )

    assignments, clean_grid, driver_lookup = _rebuild_assignments_and_lookups_from_grid(
        final_raw_grid,
        fleet,
        drivers,
        cycle_dates,
        existing_driver_lookup=locked_existing_lookup,
    )

    # Honest status: OPTIMAL only if EVERY executed stage (including verified baseline if relied on, 1, 2, 3A, 3B, 3C, Pass 2) reached OPTIMAL
    all_optimal = (
        (baseline_res.status.startswith("OPTIMAL") if baseline_verified else True)
        and stage1_status_code == cp_model.OPTIMAL
        and stage2_status_code == cp_model.OPTIMAL
        and stage3a_status_code == cp_model.OPTIMAL
        and stage3b_status_code == cp_model.OPTIMAL
        and stage3c_status_code == cp_model.OPTIMAL
        and not pass2_skipped
        and (pass2_status_code is None or pass2_status_code == cp_model.OPTIMAL)
    )
    status_str = "OPTIMAL" if all_optimal else "FEASIBLE"
    if freeze_cutoff > 0:
        status_str = f"{status_str} (Locked Days 0–{freeze_cutoff - 1})"
    if final_unfilled_cnt > 0:
        status_str = (
            f"{status_str} ({final_unfilled_cnt} Open Seat"
            f"{'s' if final_unfilled_cnt != 1 else ''})"
        )

    total_elapsed = _total_elapsed_now()
    candidate_res = ScheduleResult(
        status=status_str,
        objective_value=float(final_obj_val + pass2_obj_delta),
        solve_time_seconds=float(total_elapsed),
        fleet=fleet,
        system_params=sys_params,
        cycle_dates=cycle_dates,
        driver_profiles=drivers,
        assignments=assignments,
        grid_lookup=clean_grid,
        driver_lookup=driver_lookup,
        config=config,
    )

    # ------------------------------------------------------------------
    # STEP 6 (Amendments #1, #2, #3 + R-4): Enforceable Post-Pass-2 Final Verification Gate
    # ------------------------------------------------------------------
    verification = verify_final_schedule_protection(
        candidate_res,
        protection_reference_res,
        ranking_snapshots=raw_snapshots if rank_mode_active else None,
        locked_state=locked_state,
        expected_w1_w2=locked_w1_w2,
        pass2_skipped_budget=pass2_skipped,
        enforce_baseline_allocation_parity=True,
    )
    extra_gate_viols: list[str] = list(verification.violations)
    if freeze_cutoff > 0 and base_is_solution and use_stage3a_reference:
        for (t_k, v_k, s_k), b_occ in baseline_res.grid_lookup.items():
            if 0 <= int(t_k) < freeze_cutoff:
                c_occ = candidate_res.grid_lookup.get((t_k, v_k, s_k))
                if str(c_occ or "").strip() != str(b_occ or "").strip():
                    extra_gate_viols.append(
                        f"Locked slot mutated at day={t_k} van={v_k} shift={s_k}"
                    )
    if post_pass2_improved_coverage and (
        verification.coverage_candidate.total_open_seats
        >= base_final_cov.total_open_seats
    ):
        extra_gate_viols.append(
            f"Expected post-Pass-2 coverage improvement lost: "
            f"candidate_open={verification.coverage_candidate.total_open_seats} >= "
            f"baseline_open={base_final_cov.total_open_seats}"
        )

    if extra_gate_viols:
        return _fallback_or_abort(
            reason=f"final_protection_gate_failed: {'; '.join(extra_gate_viols[:3])}",
            stage1_st=stage1_st_name,
            stage1_opt=stage1_proven_opt,
            stage2_st=stage2_st_name,
            stage3a_st=stage3a_st_name,
            stage3a_ver=True,
            stage3b_st=stage3b_st_name,
            stage3c_st=stage3c_st_name,
            pass2_st=pass2_st_name,
            pass2_skip=pass2_skipped,
            alloc_source=allocation_lock_source,
            s3a_diffs=s3a_vs_base_diffs,
            c_score=best_3b_score,
            violations=tuple(extra_gate_viols),
            verified_s3a_fallback=s3a_final_res,
            diff_classification=s3a_diff_classification,
            diff_notes=s3a_diff_notes,
        )

    final_vs_base_diffs = (
        diff_driver_allocations(
            base_weekly_counts,
            compute_driver_weekly_counts(candidate_res, regular_only=True),
            drivers,
            ranking_snapshots=raw_snapshots if rank_mode_active else None,
            classification=s3a_diff_classification,
            notes=s3a_diff_notes,
        )
        if (use_stage3a_reference and base_is_solution)
        else verification.allocation_diffs
    )

    cand_shortfalls = compute_requirement_limited_shortfalls(
        candidate_res, locked_state=locked_state
    )
    candidate_res.requirement_shortfall_notes = cand_shortfalls
    final_diag = ConsistencySolveDiagnostics(
        consistency_enabled=True,
        kill_switched=False,
        rank_mode_active=rank_mode_active,
        baseline_status=str(baseline_res.status),
        baseline_runtime_seconds=round(baseline_elapsed, 4),
        baseline_coverage_proven_optimal=baseline_stage1_optimal,
        stage1_status=stage1_st_name,
        stage1_proven_optimal=stage1_proven_opt,
        stage2_status=stage2_st_name,
        stage3a_status=stage3a_st_name,
        stage3a_verified=True,
        stage3b_status=stage3b_st_name,
        stage3c_status=stage3c_st_name,
        pass2_status=pass2_st_name,
        pass2_skipped_budget=pass2_skipped,
        total_runtime_seconds=round(total_elapsed, 4),
        consistency_overhead_seconds=round(
            max(0.0, total_elapsed - baseline_elapsed), 4
        ),
        allocation_lock_source=allocation_lock_source,
        stage3a_vs_baseline_diffs=s3a_vs_base_diffs,
        final_vs_baseline_diffs=final_vs_base_diffs,
        fallback_triggered=False,
        fallback_reason="",
        reference_cycle_starts=affinity_profile.reference_cycle_starts,
        is_same_cycle_preservation=affinity_profile.is_same_cycle_preservation,
        consistency_score_3b=best_3b_score,
        coverage_baseline_final=base_final_cov if base_is_solution else None,
        coverage_returned_final=verification.coverage_candidate,
        protection_violations=(),
        requirement_shortfall_notes=cand_shortfalls,
    )
    candidate_res.consistency_diagnostics = final_diag
    return candidate_res, final_diag
