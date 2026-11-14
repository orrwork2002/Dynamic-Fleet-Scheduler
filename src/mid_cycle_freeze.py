"""Mid-cycle freeze state extraction, crew-aware target scaling, and CP-SAT boundary guardrails."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pandas as pd

from src.models import (
    MAX_CONSECUTIVE_DAYS_LIMIT,
    OPEN_SHIFT_LABEL,
    SEAT_2_SUFFIX,
    CycleDateConfig,
    DriverProfile,
    ScheduleResult,
    VehicleSpec,
    _get_vehicle_crew_size,
    _is_called_out_cell,
    _is_driver_two_person_qualified,
    _is_open_or_unassigned_cell,
    _normalize_crew_size,
    _set_vehicle_crew_size_attr,
    _shift_key_for_seat,
    normalize_driver_name,
    normalize_raw_shift,
)
from src.serialization import _rebuild_assignments_and_lookups_from_grid


@dataclass
class LockedCycleState:
    """Authoritative locked shift state for days `0 <= d < freeze_cutoff`."""

    freeze_cutoff: int
    num_days: int
    locked_slot_occupants: Dict[Tuple[int, str, str], str] = field(default_factory=dict)
    locked_driver_work: Dict[Tuple[str, int], int] = field(default_factory=dict)
    locked_driver_shift_veh: Dict[Tuple[str, int], Tuple[str, str]] = field(default_factory=dict)
    locked_w1_counts: Dict[str, int] = field(default_factory=dict)
    locked_w2_counts: Dict[str, int] = field(default_factory=dict)
    locked_2wk_counts: Dict[str, int] = field(default_factory=dict)
    prior_cycle_trailing_streak: Dict[str, int] = field(default_factory=dict)
    pre_cutoff_consecutive_streak: Dict[str, int] = field(default_factory=dict)


def _is_valid_worked_occupant(raw_occ: Optional[str], valid_driver_names_lower: Dict[str, str]) -> Optional[str]:
    """
    Returns the canonical driver name if `raw_occ` represents an actual worked assignment
    (excluding OPEN, GROUNDED, OFF, and CALLED OUT tokens).
    """
    if not raw_occ:
        return None
    s = str(raw_occ).strip()
    if s == "GROUNDED" or _is_open_or_unassigned_cell(s) or _is_called_out_cell(s):
        return None
    norm = normalize_driver_name(s)
    return valid_driver_names_lower.get(norm.lower())


def resolve_authoritative_lock_source(
    draft_cycle_dates: CycleDateConfig,
    published_blocks: Sequence[Tuple[str, str, ScheduleResult, bool]],
    primary_result: Optional[ScheduleResult],
    fallback_result: Optional[ScheduleResult] = None,
) -> Optional[ScheduleResult]:
    """
    Finds the published `ScheduleResult` matching `draft_cycle_dates.week1_start`.
    Falls back to `primary_result` (live active schedule) or `fallback_result` (current draft).
    """
    target_start = draft_cycle_dates.week1_start
    for _, _, blk_res, _ in published_blocks:
        if blk_res.cycle_dates.week1_start == target_start:
            return blk_res
    if primary_result is not None and primary_result.cycle_dates.week1_start == target_start:
        return primary_result
    if fallback_result is not None:
        return fallback_result
    return primary_result


def find_immediately_preceding_published_block(
    draft_cycle_dates: CycleDateConfig,
    published_blocks: Sequence[Tuple[str, str, ScheduleResult, bool]],
) -> Optional[ScheduleResult]:
    """
    Returns the published `ScheduleResult` whose cycle ends the day before `draft_cycle_dates.week1_start`,
    enabling consecutive-day streak checks across 2-week cycle boundaries.
    """
    expected_prev_end = draft_cycle_dates.week1_start - timedelta(days=1)
    for _, _, blk_res, _ in published_blocks:
        if blk_res.cycle_dates.week2_end == expected_prev_end:
            return blk_res
    return None


def extract_locked_cycle_state(
    lock_source: Optional[ScheduleResult],
    fleet: Sequence[VehicleSpec],
    drivers: Sequence[DriverProfile],
    num_days: int,
    freeze_before_day_idx: int,
    preceding_block: Optional[ScheduleResult] = None,
) -> LockedCycleState:
    """
    Extracts locked shift assignments and cumulative worked shift counts for `0 <= d < freeze_cutoff`
    from `lock_source`, plus trailing consecutive work streaks entering `freeze_cutoff`.
    """
    freeze_cutoff = max(0, min(int(freeze_before_day_idx), int(num_days)))
    if lock_source is None:
        freeze_cutoff = 0

    valid_drivers_lower: Dict[str, str] = {d.name.strip().lower(): d.name for d in drivers}
    for d in drivers:
        norm_d = normalize_driver_name(d.name)
        valid_drivers_lower[norm_d.lower()] = d.name

    state = LockedCycleState(
        freeze_cutoff=freeze_cutoff,
        num_days=num_days,
        locked_w1_counts={d.name: 0 for d in drivers},
        locked_w2_counts={d.name: 0 for d in drivers},
        locked_2wk_counts={d.name: 0 for d in drivers},
        prior_cycle_trailing_streak={d.name: 0 for d in drivers},
        pre_cutoff_consecutive_streak={d.name: 0 for d in drivers},
    )

    for d in drivers:
        for t in range(num_days):
            state.locked_driver_work[(d.name, t)] = 0
            state.locked_driver_shift_veh[(d.name, t)] = ("OFF", "—")

    # 1. Compute trailing consecutive streak from the immediately preceding 2-week cycle (if any)
    if preceding_block is not None:
        prev_len = int(preceding_block.cycle_dates.cycle_length_days)
        for d in drivers:
            streak = 0
            for t in range(prev_len - 1, -1, -1):
                shf_p, veh_p = preceding_block.driver_lookup.get((d.name, t), ("OFF", "—"))
                if shf_p != "OFF" and veh_p not in ("—", "GROUNDED") and not _is_called_out_cell(shf_p):
                    streak += 1
                else:
                    break
            state.prior_cycle_trailing_streak[d.name] = streak

    if freeze_cutoff <= 0 or lock_source is None:
        for d in drivers:
            state.pre_cutoff_consecutive_streak[d.name] = state.prior_cycle_trailing_streak[d.name]
        return state

    # 2. Extract locked slot occupants and driver work indicators for 0 <= t < freeze_cutoff
    shifts_tuple = ("Morning", "Afternoon")
    for t in range(freeze_cutoff):
        worked_today: set[str] = set()
        for v_spec in fleet:
            v_id = v_spec.vehicle_id
            for s in shifts_tuple:
                for seat in (1, 2):
                    s_key = _shift_key_for_seat(s, seat)
                    raw_occ = lock_source.grid_lookup.get((t, v_id, s_key))
                    matched_drv = _is_valid_worked_occupant(raw_occ, valid_drivers_lower)
                    if matched_drv is not None and matched_drv not in worked_today:
                        state.locked_slot_occupants[(t, v_id, s_key)] = matched_drv
                        state.locked_driver_work[(matched_drv, t)] = 1
                        state.locked_driver_shift_veh[(matched_drv, t)] = (s_key, v_id)
                        worked_today.add(matched_drv)

        # Fallback check against lock_source.driver_lookup in case a vehicle ID or seat key changed
        for d in drivers:
            if d.name in worked_today:
                continue
            shf_l, veh_l = lock_source.driver_lookup.get((d.name, t), ("OFF", "—"))
            if shf_l != "OFF" and veh_l not in ("—", "GROUNDED") and not _is_called_out_cell(shf_l):
                state.locked_driver_work[(d.name, t)] = 1
                state.locked_driver_shift_veh[(d.name, t)] = (shf_l, veh_l)
                s_norm = normalize_raw_shift(shf_l)
                s_key = _shift_key_for_seat(s_norm, 2 if s_norm != shf_l and SEAT_2_SUFFIX in shf_l else 1)
                if (t, veh_l, s_key) not in state.locked_slot_occupants:
                    state.locked_slot_occupants[(t, veh_l, s_key)] = d.name
                worked_today.add(d.name)

    # 3. Aggregate cumulative W1, W2, and 2-Week locked shift counts per driver
    for d in drivers:
        w1_cnt = sum(state.locked_driver_work[(d.name, t)] for t in range(min(7, freeze_cutoff)))
        w2_cnt = sum(state.locked_driver_work[(d.name, t)] for t in range(7, min(num_days, freeze_cutoff)))
        state.locked_w1_counts[d.name] = w1_cnt
        state.locked_w2_counts[d.name] = w2_cnt
        state.locked_2wk_counts[d.name] = w1_cnt + w2_cnt

        # Compute trailing streak immediately preceding `freeze_cutoff`
        streak = 0
        hit_start = True
        for t in range(freeze_cutoff - 1, -1, -1):
            if state.locked_driver_work[(d.name, t)] == 1:
                streak += 1
            else:
                hit_start = False
                break
        if hit_start:
            streak += state.prior_cycle_trailing_streak.get(d.name, 0)
        state.pre_cutoff_consecutive_streak[d.name] = streak

    return state


def sync_locked_days_into_draft_grid(
    draft_res: ScheduleResult,
    lock_source: Optional[ScheduleResult],
    freeze_before_day_idx: int,
) -> ScheduleResult:
    """
    Overwrites `0 <= day_idx < freeze_before_day_idx` in `draft_res` with the authoritative
    assignments from `lock_source` and rebuilds `assignments` and `driver_lookup`.
    """
    num_days = int(draft_res.cycle_dates.cycle_length_days)
    freeze_cutoff = max(0, min(int(freeze_before_day_idx), num_days))
    updated = deepcopy(draft_res)
    updated.config.freeze_before_day_idx = freeze_cutoff

    if freeze_cutoff <= 0 or lock_source is None:
        return updated

    merged_grid = dict(updated.grid_lookup)
    # Clear existing keys in [0 .. freeze_cutoff - 1]
    for (t_k, v_k, s_k) in list(merged_grid.keys()):
        if 0 <= int(t_k) < freeze_cutoff:
            del merged_grid[(t_k, v_k, s_k)]

    # Copy all keys in [0 .. freeze_cutoff - 1] from lock_source
    for (t_k, v_k, s_k), occ_val in lock_source.grid_lookup.items():
        if 0 <= int(t_k) < freeze_cutoff:
            merged_grid[(int(t_k), v_k, s_k)] = occ_val

    assignments, clean_grid, driver_lookup = _rebuild_assignments_and_lookups_from_grid(
        merged_grid,
        updated.fleet,
        updated.driver_profiles,
        updated.cycle_dates,
    )
    updated.assignments = assignments
    updated.grid_lookup = clean_grid
    updated.driver_lookup = driver_lookup
    return updated


def resolve_fleet_grounding_for_mid_cycle(
    edited_fleet_df: pd.DataFrame,
    old_fleet: Sequence[VehicleSpec],
    freeze_cutoff: int,
    lock_source: Optional[ScheduleResult],
) -> List[VehicleSpec]:
    """
    Constructs `List[VehicleSpec]` from the Draft Fleet editor DataFrame while preserving or
    inferring `grounded_from_day_idx` during mid-cycle re-solves:
    - If Status is `'Active'`, `grounded_from_day_idx = None`.
    - If Status is `'Grounded'`:
      1. Uses explicit `'Grounded From Day'` from the editor if set to `0..13`.
      2. Otherwise, if `freeze_cutoff > 0` and the vehicle was previously active or had worked
         shifts in `0 .. freeze_cutoff - 1`, sets `grounded_from_day_idx = freeze_cutoff`
         so locked historical days stay active and only `t >= freeze_cutoff` is grounded.
    """
    old_map: Dict[str, VehicleSpec] = {v.vehicle_id: v for v in old_fleet}
    resolved_fleet: List[VehicleSpec] = []

    for _, row in edited_fleet_df.iterrows():
        v_id = str(row["Vehicle ID"]).strip()
        status_str = str(row["Status"]).strip()
        shifts_per_day = int(row["Shifts/Day"])
        crew_sz = _normalize_crew_size(row.get("Crew Size (1 or 2)", 1))
        old_v = old_map.get(v_id)

        grounded_from: Optional[int] = None
        if status_str.lower() != "active":
            raw_g_day = row.get("Grounded From Day")
            parsed_g_day: Optional[int] = None
            if raw_g_day is not None and not pd.isna(raw_g_day):
                s_val = str(raw_g_day).strip()
                if s_val.isdigit():
                    parsed_g_day = int(s_val)
                elif s_val.startswith("Day "):
                    num_part = s_val.replace("Day ", "").split(" ")[0].strip()
                    if num_part.isdigit():
                        parsed_g_day = int(num_part)

            if parsed_g_day is not None and 0 <= parsed_g_day <= 13:
                grounded_from = parsed_g_day if parsed_g_day > 0 else None
            elif freeze_cutoff > 0:
                if old_v is not None and old_v.is_active:
                    grounded_from = freeze_cutoff
                elif old_v is not None and old_v.grounded_from_day_idx is not None:
                    grounded_from = int(old_v.grounded_from_day_idx)
                elif lock_source is not None:
                    had_locked_work = any(
                        not _is_open_or_unassigned_cell(
                            lock_source.grid_lookup.get((t, v_id, s_k), "GROUNDED")
                        )
                        and lock_source.grid_lookup.get((t, v_id, s_k), "GROUNDED") != "GROUNDED"
                        for t in range(freeze_cutoff)
                        for s_k in ("Morning", f"Morning{SEAT_2_SUFFIX}", "Afternoon", f"Afternoon{SEAT_2_SUFFIX}")
                    )
                    if had_locked_work:
                        grounded_from = freeze_cutoff

        v_spec = _set_vehicle_crew_size_attr(
            VehicleSpec(
                vehicle_id=v_id,
                status=status_str,
                shifts_per_day=shifts_per_day,
                grounded_from_day_idx=grounded_from,
            ),
            crew_sz,
        )
        resolved_fleet.append(v_spec)

    return resolved_fleet


def compute_crew_aware_scaled_targets(
    fleet: Sequence[VehicleSpec],
    drivers: Sequence[DriverProfile],
    veh_crew_sizes: Dict[str, int],
    locked_state: LockedCycleState,
    num_days: int = 14,
) -> Dict[str, Tuple[int, int, int]]:
    """
    Computes `(eff_target_2wk, eff_target_w1, eff_target_w2)` for every driver, accounting for:
    1. Locked shifts already worked in `0 <= d < freeze_cutoff` (`locked_w1`, `locked_w2`, `locked_2wk`).
    2. Remaining available days for each driver in Week 1 (`freeze_cutoff .. 6`) and Week 2 (`max(7, freeze_cutoff) .. 13`).
    3. Exact seat supply (`crew_size` 1 vs 2) across locked days + remaining ungrounded days (`d >= freeze_cutoff`).
    When mid-cycle vehicle grounding reduces total shift supply below the sum of driver targets,
    target reductions are distributed equitably across drivers who still have mutable target headroom.
    """
    freeze_cutoff = locked_state.freeze_cutoff
    scaled: Dict[str, Tuple[int, int, int]] = {}
    shifts_tuple = ("Morning", "Afternoon")

    for s in shifts_tuple:
        shift_drivers = [
            d for d in drivers if d.status.strip().lower() == "active" and d.shift_type == s
        ]
        if not shift_drivers:
            continue

        # Locked seats actually worked in this shift window for t < freeze_cutoff
        w1_locked_supply = sum(
            1
            for d in shift_drivers
            for t in range(min(7, freeze_cutoff))
            if locked_state.locked_driver_work.get((d.name, t), 0) == 1
        )
        w2_locked_supply = sum(
            1
            for d in shift_drivers
            for t in range(7, min(num_days, freeze_cutoff))
            if locked_state.locked_driver_work.get((d.name, t), 0) == 1
        )

        # Open mutable seats in this shift window for t >= freeze_cutoff
        w1_open_supply = sum(
            veh_crew_sizes.get(v.vehicle_id, 1)
            for v in fleet
            for t in range(min(7, freeze_cutoff), min(7, num_days))
            if v.is_active_on_day(t)
        )
        w2_open_supply = sum(
            veh_crew_sizes.get(v.vehicle_id, 1)
            for v in fleet
            for t in range(max(7, freeze_cutoff), num_days)
            if v.is_active_on_day(t)
        )

        w1_total_supply = w1_locked_supply + w1_open_supply
        w2_total_supply = w2_locked_supply + w2_open_supply
        total_supply = w1_total_supply + w2_total_supply

        eff_w1: Dict[str, int] = {}
        eff_w2: Dict[str, int] = {}
        eff_2wk: Dict[str, int] = {}
        max_possible_w1: Dict[str, int] = {}
        max_possible_w2: Dict[str, int] = {}

        for d in shift_drivers:
            l_w1 = locked_state.locked_w1_counts.get(d.name, 0)
            l_w2 = locked_state.locked_w2_counts.get(d.name, 0)
            l_2wk = locked_state.locked_2wk_counts.get(d.name, 0)

            avail_wkdays = set(d.available_weekdays)
            unavail_days = set(d.unavailable_days)

            rem_avail_w1 = sum(
                1
                for t in range(min(7, freeze_cutoff), min(7, num_days))
                if (t % 7) in avail_wkdays and t not in unavail_days
            )
            rem_avail_w2 = sum(
                1
                for t in range(max(7, freeze_cutoff), num_days)
                if (t % 7) in avail_wkdays and t not in unavail_days
            )

            cap_w1 = max(l_w1, min(int(d.max_wkly), l_w1 + rem_avail_w1))
            cap_w2 = max(l_w2, min(int(d.max_wkly), l_w2 + rem_avail_w2))
            max_possible_w1[d.name] = cap_w1
            max_possible_w2[d.name] = cap_w2

            t_w1 = max(l_w1, min(int(d.target_w1), cap_w1))
            t_w2 = max(l_w2, min(int(d.target_w2), cap_w2))
            t_2wk = max(l_2wk, min(int(d.target_2wk), cap_w1 + cap_w2))

            # Keep W1 + W2 aligned with 2-week target
            while t_w1 + t_w2 < t_2wk:
                if t_w2 < cap_w2 and (t_w2 <= t_w1 or t_w1 >= cap_w1):
                    t_w2 += 1
                elif t_w1 < cap_w1:
                    t_w1 += 1
                else:
                    break
            while t_w1 + t_w2 > t_2wk:
                if t_w2 > l_w2 and (t_w2 >= t_w1 or t_w1 <= l_w1):
                    t_w2 -= 1
                elif t_w1 > l_w1:
                    t_w1 -= 1
                else:
                    break

            eff_w1[d.name] = t_w1
            eff_w2[d.name] = t_w2
            eff_2wk[d.name] = t_w1 + t_w2

        reductions_taken: Dict[str, int] = {d.name: 0 for d in shift_drivers}

        # Scale down W1 targets if W1 fleet supply dropped below sum(eff_w1)
        while sum(eff_w1.values()) > w1_total_supply:
            candidates = [
                d
                for d in shift_drivers
                if eff_w1[d.name] > locked_state.locked_w1_counts.get(d.name, 0)
            ]
            if not candidates:
                break
            candidates.sort(
                key=lambda d: (
                    reductions_taken[d.name] * 4
                    - int(d.last_30_days_shifts)
                    + (4 if bool(d.priority_boost) else 0)
                    - eff_w1[d.name] * 2
                    - eff_2wk[d.name]
                )
            )
            chosen = candidates[0]
            eff_w1[chosen.name] -= 1
            eff_2wk[chosen.name] = eff_w1[chosen.name] + eff_w2[chosen.name]
            reductions_taken[chosen.name] += 1

        # Scale down W2 targets if W2 fleet supply dropped below sum(eff_w2)
        while sum(eff_w2.values()) > w2_total_supply:
            candidates = [
                d
                for d in shift_drivers
                if eff_w2[d.name] > locked_state.locked_w2_counts.get(d.name, 0)
            ]
            if not candidates:
                break
            candidates.sort(
                key=lambda d: (
                    reductions_taken[d.name] * 4
                    - int(d.last_30_days_shifts)
                    + (4 if bool(d.priority_boost) else 0)
                    - eff_w2[d.name] * 2
                    - eff_2wk[d.name]
                )
            )
            chosen = candidates[0]
            eff_w2[chosen.name] -= 1
            eff_2wk[chosen.name] = eff_w1[chosen.name] + eff_w2[chosen.name]
            reductions_taken[chosen.name] += 1

        # Final check on total 2-week supply
        while sum(eff_2wk.values()) > total_supply:
            candidates = [
                d
                for d in shift_drivers
                if eff_2wk[d.name] > locked_state.locked_2wk_counts.get(d.name, 0)
            ]
            if not candidates:
                break
            candidates.sort(
                key=lambda d: (
                    reductions_taken[d.name] * 4
                    - int(d.last_30_days_shifts)
                    + (4 if bool(d.priority_boost) else 0)
                    - eff_2wk[d.name] * 2
                )
            )
            chosen = candidates[0]
            l_w1 = locked_state.locked_w1_counts.get(chosen.name, 0)
            l_w2 = locked_state.locked_w2_counts.get(chosen.name, 0)
            if eff_w2[chosen.name] > l_w2 and (eff_w2[chosen.name] >= eff_w1[chosen.name] or eff_w1[chosen.name] <= l_w1):
                eff_w2[chosen.name] -= 1
            elif eff_w1[chosen.name] > l_w1:
                eff_w1[chosen.name] -= 1
            else:
                break
            eff_2wk[chosen.name] = eff_w1[chosen.name] + eff_w2[chosen.name]
            reductions_taken[chosen.name] += 1

        for d in shift_drivers:
            scaled[d.name] = (eff_2wk[d.name], eff_w1[d.name], eff_w2[d.name])

    for d in drivers:
        if d.name not in scaled:
            l_w1 = locked_state.locked_w1_counts.get(d.name, 0)
            l_w2 = locked_state.locked_w2_counts.get(d.name, 0)
            scaled[d.name] = (
                max(l_w1 + l_w2, int(d.target_2wk)),
                max(l_w1, int(d.target_w1)),
                max(l_w2, int(d.target_w2)),
            )

    return scaled