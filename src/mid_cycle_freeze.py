"""Mid-cycle freeze state extraction, crew-aware target scaling, and CP-SAT boundary guardrails."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

import pandas as pd

from src.models import (
    MAX_CONSECUTIVE_DAYS_LIMIT,
    SEAT_2_SUFFIX,
    CycleDateConfig,
    DriverProfile,
    ScheduleResult,
    VehicleSpec,
    _is_called_out_cell,
    _is_called_out_label,
    _is_driver_fill_in,
    _is_open_or_unassigned_cell,
    _normalize_crew_size,
    _set_vehicle_crew_size_attr,
    _shift_key_for_seat,
    is_synthetic_slot_status,
    is_worked_driver_lookup_entry,
    normalize_driver_name,
    normalize_raw_shift,
)
from src.ranking_engine import DriverRankingSnapshot
from src.serialization import _rebuild_assignments_and_lookups_from_grid


def calendar_weekday_idx(week1_start: date, day_idx: int) -> int:
    """Returns the Sun=0..Sat=6 weekday index for `week1_start + timedelta(days=day_idx)`."""
    return ((week1_start + timedelta(days=int(day_idx))).weekday() + 1) % 7


@dataclass
class LockedCycleState:
    """Authoritative locked shift state for days `0 <= d < freeze_cutoff`."""

    freeze_cutoff: int
    num_days: int
    locked_slot_occupants: dict[tuple[int, str, str], str] = field(default_factory=dict)
    locked_driver_work: dict[tuple[str, int], int] = field(default_factory=dict)
    locked_driver_shift_veh: dict[tuple[str, int], tuple[str, str]] = field(
        default_factory=dict
    )
    locked_removed_vehicle_shifts: dict[tuple[str, int], tuple[str, str]] = field(
        default_factory=dict
    )
    locked_w1_counts: dict[str, int] = field(default_factory=dict)
    locked_w2_counts: dict[str, int] = field(default_factory=dict)
    locked_2wk_counts: dict[str, int] = field(default_factory=dict)
    prior_cycle_trailing_streak: dict[str, int] = field(default_factory=dict)
    pre_cutoff_consecutive_streak: dict[str, int] = field(default_factory=dict)
    worked_day_before_cycle: dict[str, int] = field(default_factory=dict)


def _is_valid_worked_occupant(
    raw_occ: str | None, valid_driver_names_lower: dict[str, str]
) -> str | None:
    """
    Returns the canonical driver name if `raw_occ` represents an actual worked assignment
    (excluding OPEN, GROUNDED, OFF, PTO, and CALLED OUT tokens).
    """
    if not raw_occ:
        return None
    s = str(raw_occ).strip()
    if (
        s.upper() == "GROUNDED"
        or _is_open_or_unassigned_cell(s)
        or _is_called_out_cell(s)
        or is_synthetic_slot_status(s)
    ):
        return None
    norm = normalize_driver_name(s)
    return valid_driver_names_lower.get(norm.lower())


def resolve_authoritative_lock_source(
    draft_cycle_dates: CycleDateConfig,
    published_blocks: Sequence[tuple[str, str, ScheduleResult, bool]],
    primary_result: ScheduleResult | None,
    fallback_result: ScheduleResult | None = None,
) -> ScheduleResult | None:
    """
    Finds the published `ScheduleResult` matching `draft_cycle_dates.week1_start`.
    Falls back to `primary_result` (live active schedule) or `fallback_result` (current draft).
    """
    target_start = draft_cycle_dates.week1_start
    for _, _, blk_res, _ in published_blocks:
        if blk_res.cycle_dates.week1_start == target_start:
            return blk_res
    if (
        primary_result is not None
        and primary_result.cycle_dates.week1_start == target_start
    ):
        return primary_result
    if fallback_result is not None:
        return fallback_result
    return primary_result


def find_immediately_preceding_published_block(
    draft_cycle_dates: CycleDateConfig,
    published_blocks: Sequence[tuple[str, str, ScheduleResult, bool]],
) -> ScheduleResult | None:
    """
    Returns the published `ScheduleResult` whose cycle ends the day before `draft_cycle_dates.week1_start`,
    enabling consecutive-day streak checks across 2-week cycle boundaries.
    """
    expected_prev_end = draft_cycle_dates.week1_start - timedelta(days=1)
    for _, _, blk_res, _ in published_blocks:
        if blk_res.cycle_dates.week2_end == expected_prev_end:
            return blk_res
    return None


def _driver_actually_worked_on_block_day(
    block: ScheduleResult,
    driver_name: str,
    day_idx: int,
) -> bool:
    """Returns True iff `driver_name` actually worked on `day_idx` in `block` (excluding CALLED OUT)."""
    norm_drv = normalize_driver_name(driver_name)
    norm_low = norm_drv.lower()

    if (driver_name, day_idx) in block.driver_lookup:
        shf_p, veh_p = block.driver_lookup[(driver_name, day_idx)]
        if _is_called_out_label(shf_p):
            return False
        return is_worked_driver_lookup_entry(shf_p, veh_p)
    if norm_drv != driver_name and (norm_drv, day_idx) in block.driver_lookup:
        shf_p, veh_p = block.driver_lookup[(norm_drv, day_idx)]
        if _is_called_out_label(shf_p):
            return False
        return is_worked_driver_lookup_entry(shf_p, veh_p)

    # Fallback for archive/grid-only schedules where `driver_lookup` was omitted
    for (t_k, _v_k, _s_k), occ_val in block.grid_lookup.items():
        if int(t_k) != day_idx:
            continue
        occ_str = str(occ_val or "").strip()
        if (
            not occ_str
            or occ_str.upper() == "GROUNDED"
            or _is_open_or_unassigned_cell(occ_str)
            or _is_called_out_cell(occ_str)
            or is_synthetic_slot_status(occ_str)
        ):
            continue
        if normalize_driver_name(occ_str).lower() == norm_low:
            return True
    return False


def extract_locked_cycle_state(
    lock_source: ScheduleResult | None,
    fleet: Sequence[VehicleSpec],
    drivers: Sequence[DriverProfile],
    num_days: int,
    freeze_before_day_idx: int,
    preceding_block: ScheduleResult | None = None,
    *,
    cycle_dates: CycleDateConfig | None = None,
    reference_blocks: Sequence[ScheduleResult] = (),
) -> LockedCycleState:
    """
    Extracts locked shift assignments and cumulative worked shift counts for `0 <= d < freeze_cutoff`
    from `lock_source`, plus real-date-verified trailing consecutive work streaks entering `freeze_cutoff`.
    """
    freeze_cutoff = max(0, min(int(freeze_before_day_idx), int(num_days)))
    if lock_source is None:
        freeze_cutoff = 0

    valid_drivers_lower: dict[str, str] = {
        d.name.strip().lower(): d.name for d in drivers
    }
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
        worked_day_before_cycle={d.name: 0 for d in drivers},
    )

    for d in drivers:
        for t in range(num_days):
            state.locked_driver_work[(d.name, t)] = 0
            state.locked_driver_shift_veh[(d.name, t)] = ("OFF", "—")

    # 1. Compute trailing consecutive streak from an adjacent prior block covering `yesterday`
    target_start: date | None = (
        cycle_dates.week1_start
        if cycle_dates is not None
        else (lock_source.cycle_dates.week1_start if lock_source is not None else None)
    )
    prior_candidates: list[ScheduleResult] = []
    if preceding_block is not None:
        prior_candidates.append(preceding_block)
    for ref_blk in reference_blocks:
        if ref_blk is not None and all(ref_blk is not ex for ex in prior_candidates):
            prior_candidates.append(ref_blk)

    if target_start is not None:
        yesterday = target_start - timedelta(days=1)
        matched_prior: tuple[ScheduleResult, int] | None = None
        for cand_blk in prior_candidates:
            prev_len = int(cand_blk.cycle_dates.cycle_length_days)
            y_idx = (yesterday - cand_blk.cycle_dates.week1_start).days
            if 0 <= y_idx < prev_len:
                matched_prior = (cand_blk, y_idx)
                break
        if matched_prior is not None:
            adj_blk, y_idx = matched_prior
            for d in drivers:
                streak = 0
                for t in range(y_idx, -1, -1):
                    if _driver_actually_worked_on_block_day(adj_blk, d.name, t):
                        streak += 1
                    else:
                        break
                state.prior_cycle_trailing_streak[d.name] = streak
                state.worked_day_before_cycle[d.name] = 1 if streak > 0 else 0
    elif preceding_block is not None:
        prev_len = int(preceding_block.cycle_dates.cycle_length_days)
        for d in drivers:
            streak = 0
            for t in range(prev_len - 1, -1, -1):
                if _driver_actually_worked_on_block_day(preceding_block, d.name, t):
                    streak += 1
                else:
                    break
            state.prior_cycle_trailing_streak[d.name] = streak
            state.worked_day_before_cycle[d.name] = 1 if streak > 0 else 0

    if freeze_cutoff <= 0 or lock_source is None:
        for d in drivers:
            state.pre_cutoff_consecutive_streak[d.name] = (
                state.prior_cycle_trailing_streak[d.name]
            )
        return state

    # 2. Extract locked slot occupants and driver work indicators for 0 <= t < freeze_cutoff
    current_fleet_ids: set[str] = {v.vehicle_id for v in fleet}
    shifts_tuple = ("Morning", "Afternoon")
    for t in range(freeze_cutoff):
        worked_today: set[str] = set()
        for v_spec in fleet:
            v_id = v_spec.vehicle_id
            for s in shifts_tuple:
                for seat in (1, 2):
                    s_key = _shift_key_for_seat(s, seat)
                    raw_occ = lock_source.grid_lookup.get((t, v_id, s_key))
                    matched_drv = _is_valid_worked_occupant(
                        raw_occ, valid_drivers_lower
                    )
                    if matched_drv is not None and matched_drv not in worked_today:
                        state.locked_slot_occupants[(t, v_id, s_key)] = matched_drv
                        state.locked_driver_work[(matched_drv, t)] = 1
                        state.locked_driver_shift_veh[(matched_drv, t)] = (s_key, v_id)
                        worked_today.add(matched_drv)

        # Preserve locked driver work on vehicles removed from `fleet` (do not add to `locked_slot_occupants`)
        for (t_k, v_k, s_k), raw_occ in lock_source.grid_lookup.items():
            if int(t_k) != t or v_k in current_fleet_ids:
                continue
            matched_drv = _is_valid_worked_occupant(raw_occ, valid_drivers_lower)
            if matched_drv is not None and matched_drv not in worked_today:
                state.locked_driver_work[(matched_drv, t)] = 1
                state.locked_driver_shift_veh[(matched_drv, t)] = (str(s_k), str(v_k))
                state.locked_removed_vehicle_shifts[(matched_drv, t)] = (
                    str(s_k),
                    str(v_k),
                )
                worked_today.add(matched_drv)

        # Fallback check against lock_source.driver_lookup in case a vehicle ID or seat key changed
        for d in drivers:
            if d.name in worked_today:
                continue
            shf_l, veh_l = lock_source.driver_lookup.get((d.name, t), ("OFF", "—"))
            if is_worked_driver_lookup_entry(shf_l, veh_l):
                state.locked_driver_work[(d.name, t)] = 1
                state.locked_driver_shift_veh[(d.name, t)] = (shf_l, veh_l)
                if veh_l in current_fleet_ids:
                    s_norm = normalize_raw_shift(shf_l)
                    s_key = _shift_key_for_seat(
                        s_norm, 2 if s_norm != shf_l and SEAT_2_SUFFIX in shf_l else 1
                    )
                    if (t, veh_l, s_key) not in state.locked_slot_occupants:
                        state.locked_slot_occupants[(t, veh_l, s_key)] = d.name
                else:
                    state.locked_removed_vehicle_shifts[(d.name, t)] = (shf_l, veh_l)
                worked_today.add(d.name)

    # 3. Aggregate cumulative W1, W2, and 2-Week locked shift counts per driver
    for d in drivers:
        w1_cnt = sum(
            state.locked_driver_work[(d.name, t)] for t in range(min(7, freeze_cutoff))
        )
        w2_cnt = sum(
            state.locked_driver_work[(d.name, t)]
            for t in range(7, min(num_days, freeze_cutoff))
        )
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
    lock_source: ScheduleResult | None,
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
    for t_k, v_k, s_k in list(merged_grid.keys()):
        if 0 <= int(t_k) < freeze_cutoff:
            del merged_grid[(t_k, v_k, s_k)]

    # Copy all keys in [0 .. freeze_cutoff - 1] from lock_source
    for (t_k, v_k, s_k), occ_val in lock_source.grid_lookup.items():
        if 0 <= int(t_k) < freeze_cutoff:
            merged_grid[(int(t_k), v_k, s_k)] = occ_val

    locked_existing_lookup = {
        (drv_k, int(day_k)): val
        for (drv_k, day_k), val in lock_source.driver_lookup.items()
        if 0 <= int(day_k) < freeze_cutoff
    }
    assignments, clean_grid, driver_lookup = _rebuild_assignments_and_lookups_from_grid(
        merged_grid,
        updated.fleet,
        updated.driver_profiles,
        updated.cycle_dates,
        existing_driver_lookup=locked_existing_lookup,
    )
    updated.assignments = assignments
    updated.grid_lookup = clean_grid
    updated.driver_lookup = driver_lookup
    return updated


def _parse_grounded_from_day_value(raw_g_day: Any) -> int | None:
    """
    Parses a Draft Fleet editor `'Grounded From Day'` cell value into an explicit `day_idx >= 0`,
    or `None` when set to `'Auto (Freeze Cutoff)'` / empty / NaN.
    Supports `'Full Cycle (Day 0)'`, `'Full Cycle'`, `'Day N (...)'`, and numeric strings/ints.
    """
    if raw_g_day is None or pd.isna(raw_g_day):
        return None
    if isinstance(raw_g_day, (int, float)) and not isinstance(raw_g_day, bool):
        f_val = float(raw_g_day)
        if f_val.is_integer() and f_val >= 0:
            return int(f_val)
        return None
    s_val = str(raw_g_day).strip()
    if not s_val:
        return None
    low = s_val.lower()
    if "auto" in low:
        return None
    if "full cycle" in low:
        return 0
    if s_val.isdigit():
        return int(s_val)
    match = re.search(r"\bday\s*(\d+)\b", s_val, flags=re.IGNORECASE)
    if match:
        return int(match.group(1))
    return None


def _safe_shifts_per_day(raw_shifts: Any, default_shifts: int = 2) -> int:
    """Safely coerces editor `'Shifts/Day'` cell values (including `NaN`/`None`) to an int >= 1."""
    fallback = max(1, int(default_shifts))
    if raw_shifts is None or pd.isna(raw_shifts):
        return fallback
    try:
        parsed = int(float(raw_shifts))
        return parsed if parsed >= 1 else fallback
    except (TypeError, ValueError):
        return fallback


def resolve_fleet_grounding_for_mid_cycle(
    edited_fleet_df: pd.DataFrame,
    old_fleet: Sequence[VehicleSpec],
    freeze_cutoff: int,
    lock_source: ScheduleResult | None,
) -> list[VehicleSpec]:
    """
    Constructs `list[VehicleSpec]` from the Draft Fleet editor DataFrame while preserving or
    inferring `grounded_from_day_idx` during mid-cycle re-solves:
    - If Status is `'Active'`, `grounded_from_day_idx = None`.
    - If Status is `'Grounded'`:
      1. Uses explicit `'Grounded From Day'` from the editor (including `'Full Cycle (Day 0)'`
         -> `grounded_from_day_idx = None`, never inheriting stale prior mid-week groundings).
      2. Otherwise (`'Auto (Freeze Cutoff)'` / unset), if `freeze_cutoff > 0` and the vehicle
         was previously active or had worked shifts in `0 .. freeze_cutoff - 1`, sets
         `grounded_from_day_idx = freeze_cutoff` so locked historical days stay active.
    """
    old_map: dict[str, VehicleSpec] = {v.vehicle_id: v for v in old_fleet}
    resolved_fleet: list[VehicleSpec] = []

    for _, row in edited_fleet_df.iterrows():
        v_id = str(row["Vehicle ID"]).strip()
        status_str = str(row["Status"]).strip()
        old_v = old_map.get(v_id)
        default_shifts = int(old_v.shifts_per_day) if old_v is not None else 2
        shifts_per_day = _safe_shifts_per_day(
            row.get("Shifts/Day"), default_shifts=default_shifts
        )
        crew_sz = _normalize_crew_size(row.get("Crew Size (1 or 2)", 1))

        grounded_from: int | None = None
        if status_str.lower() != "active":
            parsed_g_day = _parse_grounded_from_day_value(row.get("Grounded From Day"))

            if parsed_g_day is not None and parsed_g_day >= 0:
                grounded_from = parsed_g_day if parsed_g_day > 0 else None
            elif freeze_cutoff > 0:
                if old_v is not None and old_v.is_active:
                    grounded_from = freeze_cutoff
                elif old_v is not None and old_v.grounded_from_day_idx is not None:
                    grounded_from = int(old_v.grounded_from_day_idx)
                elif lock_source is not None:
                    had_locked_work = any(
                        not _is_open_or_unassigned_cell(occ)
                        and not _is_called_out_cell(occ)
                        and str(occ).strip().upper() != "GROUNDED"
                        for t in range(freeze_cutoff)
                        for s_k in (
                            "Morning",
                            f"Morning{SEAT_2_SUFFIX}",
                            "Afternoon",
                            f"Afternoon{SEAT_2_SUFFIX}",
                        )
                        for occ in (
                            lock_source.grid_lookup.get((t, v_id, s_k), "GROUNDED"),
                        )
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


def _build_ranking_snapshot_lookup(
    ranking_snapshots: Mapping[str, DriverRankingSnapshot] | None,
) -> dict[str, DriverRankingSnapshot]:
    """Builds a case-insensitive normalized driver-name lookup for `DriverRankingSnapshot`."""
    if not ranking_snapshots:
        return {}
    lookup: dict[str, DriverRankingSnapshot] = {}
    for raw_key, snap in ranking_snapshots.items():
        clean_key = str(raw_key or "").strip().lower()
        if clean_key:
            lookup[clean_key] = snap
        norm_key = normalize_driver_name(raw_key).strip().lower()
        if norm_key:
            lookup[norm_key] = snap
        snap_norm = normalize_driver_name(snap.driver_name).strip().lower()
        if snap_norm:
            lookup[snap_norm] = snap
    return lookup


def _compute_weekly_usable_unlocked_days(
    drv: DriverProfile,
    week_days: range,
    freeze_cutoff: int,
    fleet: Sequence[VehicleSpec],
    locked_state: LockedCycleState,
    cycle_dates: CycleDateConfig | None,
) -> int:
    """Computes unlocked usable days in `week_days` clamped by availability, active fleet, 6-day streak, weekend rest, and No Gaps."""
    if not week_days:
        return 0

    avail_wkdays = set(drv.available_weekdays)
    unavail_days = set(drv.unavailable_days)
    pre_streak = int(locked_state.pre_cutoff_consecutive_streak.get(drv.name, 0))
    has_fleet = len(fleet) > 0

    def _wkday(day_t: int) -> int:
        if cycle_dates is not None:
            return calendar_weekday_idx(cycle_dates.week1_start, day_t)
        return day_t % 7

    def _is_unlocked_day_eligible(day_t: int) -> bool:
        if day_t < freeze_cutoff:
            return False
        if has_fleet and not any(v.is_active_on_day(day_t) for v in fleet):
            return False
        if day_t == freeze_cutoff and pre_streak >= MAX_CONSECUTIVE_DAYS_LIMIT:
            return False
        w_idx = _wkday(day_t)
        return w_idx in avail_wkdays and day_t not in unavail_days

    wknd_off_req = max(0, min(2, int(drv.min_weekend_days_off)))
    max_wknd_work = 2 - wknd_off_req
    wknd_days = [t for t in week_days if _wkday(t) in (0, 6)]
    locked_wknd_worked = sum(
        int(locked_state.locked_driver_work.get((drv.name, t), 0))
        for t in wknd_days
        if t < freeze_cutoff
    )

    if bool(drv.require_consecutive_days):
        first_t = week_days[0]
        if first_t == 0:
            p_streak = int(locked_state.prior_cycle_trailing_streak.get(drv.name, 0))
            worked_yest = int(
                locked_state.worked_day_before_cycle.get(
                    drv.name, 1 if p_streak > 0 else 0
                )
            )
            possible_prev_states: list[tuple[int, int]] = [
                (1 if worked_yest > 0 else 0, p_streak if worked_yest > 0 else 0)
            ]
        else:
            prev_t = first_t - 1
            if prev_t < freeze_cutoff:
                s_cnt = 0
                hit_zero = True
                for k in range(prev_t, -1, -1):
                    if int(locked_state.locked_driver_work.get((drv.name, k), 0)) == 1:
                        s_cnt += 1
                    else:
                        hit_zero = False
                        break
                if hit_zero:
                    s_cnt += int(
                        locked_state.prior_cycle_trailing_streak.get(drv.name, 0)
                    )
                possible_prev_states = [(1 if s_cnt > 0 else 0, s_cnt)]
            else:
                possible_prev_states = [(0, 0)]
                prev_wknd_blocked = False
                if wknd_off_req > 0 and _wkday(prev_t) in (0, 6):
                    locked_wknd_prev_wk = sum(
                        int(locked_state.locked_driver_work.get((drv.name, k), 0))
                        for k in range(max(0, first_t - 7), first_t)
                        if k < freeze_cutoff and _wkday(k) in (0, 6)
                    )
                    if max_wknd_work == 0 or locked_wknd_prev_wk >= max_wknd_work:
                        prev_wknd_blocked = True
                if not prev_wknd_blocked and _is_unlocked_day_eligible(prev_t):
                    min_enter = 1 + (pre_streak if prev_t == freeze_cutoff else 0)
                    if min_enter <= MAX_CONSECUTIVE_DAYS_LIMIT:
                        possible_prev_states.append((1, min_enter))

        unlocked_elig = [
            t for t in week_days if t >= freeze_cutoff and _is_unlocked_day_eligible(t)
        ]
        allowed_wknd = max(max_wknd_work, locked_wknd_worked)
        best_unlocked = 0

        for mask in range(1 << len(unlocked_elig)):
            if mask.bit_count() <= best_unlocked:
                continue
            chosen_set = {
                unlocked_elig[i] for i in range(len(unlocked_elig)) if (mask >> i) & 1
            }
            w_map = {
                t: (
                    int(locked_state.locked_driver_work.get((drv.name, t), 0))
                    if t < freeze_cutoff
                    else (1 if t in chosen_set else 0)
                )
                for t in week_days
            }
            if (
                wknd_off_req > 0
                and wknd_days
                and sum(w_map[t] for t in wknd_days) > allowed_wknd
            ):
                continue

            for prev_w0, enter_streak in possible_prev_states:
                streak = enter_streak
                exceeds_6 = False
                prev_w = prev_w0
                locked_starts = 0
                total_starts = 0
                for t in week_days:
                    wt = w_map[t]
                    if wt == 1:
                        streak += 1
                        if t >= freeze_cutoff and streak > MAX_CONSECUTIVE_DAYS_LIMIT:
                            exceeds_6 = True
                            break
                    else:
                        streak = 0
                    st = 1 if (wt == 1 and prev_w == 0) else 0
                    total_starts += st
                    if t < freeze_cutoff:
                        locked_starts += st
                    prev_w = wt
                if not exceeds_6 and total_starts <= max(1, locked_starts):
                    best_unlocked = mask.bit_count()
                    break

        return best_unlocked

    avail_unlocked_weekday = 0
    avail_unlocked_weekend = 0
    for t in week_days:
        if not _is_unlocked_day_eligible(t):
            continue
        if _wkday(t) in (0, 6):
            avail_unlocked_weekend += 1
        else:
            avail_unlocked_weekday += 1

    if wknd_off_req > 0 and wknd_days:
        rem_wknd_allowance = max(0, max_wknd_work - locked_wknd_worked)
        return avail_unlocked_weekday + min(avail_unlocked_weekend, rem_wknd_allowance)

    return avail_unlocked_weekday + avail_unlocked_weekend


def _allocate_rank_prioritized_week(
    ranked_drivers: Sequence[DriverProfile],
    snap_lookup: Mapping[str, DriverRankingSnapshot],
    locked_counts: Mapping[str, int],
    week_days: range,
    week_supply: int,
    freeze_cutoff: int,
    fleet: Sequence[VehicleSpec],
    locked_state: LockedCycleState,
    cycle_dates: CycleDateConfig | None,
) -> dict[str, int]:
    """
    Executes Rank-Prioritized Phases A–D for a single week (`D-013a`, `D-013b`):
    - Phase A: Protect `hard_min_wkly` floors first (respecting locked shifts & weekend-rest / available-day clamping).
    - Phase B: Raise drivers toward `eff_min_wkly` in ascending `final_shift_rank` order.
    - Phase C: Award surplus top-down by `final_shift_rank` up to `eff_max_wkly`, spilling over Tier 2 up to
      `base_max_wkly` (higher ranks first) ONLY when `week_supply` exceeds Tier 1+2 soft capacity (`D-013a`).
    - Phase D: Under van groundings/shortfalls, cut bottom-up (lowest ranks first) down to `hard_min_wkly`,
      then below floor down to `locked_w` only in emergency (`D-013b`).
    """
    if not week_days:
        return {d.name: 0 for d in ranked_drivers}

    consec_wk_cap = (
        MAX_CONSECUTIVE_DAYS_LIMIT
        if (
            len(week_days) > MAX_CONSECUTIVE_DAYS_LIMIT
            and week_days[-1] >= freeze_cutoff
        )
        else len(week_days)
    )

    hard_cap: dict[str, int] = {}
    soft_cap: dict[str, int] = {}
    eff_min_cap: dict[str, int] = {}
    floor_cap: dict[str, int] = {}

    for d in ranked_drivers:
        locked_w = max(0, int(locked_counts.get(d.name, 0)))
        rem_usable = _compute_weekly_usable_unlocked_days(
            drv=d,
            week_days=week_days,
            freeze_cutoff=freeze_cutoff,
            fleet=fleet,
            locked_state=locked_state,
            cycle_dates=cycle_dates,
        )
        snap = snap_lookup.get(
            normalize_driver_name(d.name).strip().lower()
        ) or snap_lookup.get(d.name.strip().lower())

        base_max = max(0, int(d.max_wkly))
        base_min = min(base_max, max(0, int(d.min_wkly)))
        if snap is not None:
            hard_min = max(0, min(base_max, int(snap.hard_min_wkly)))
            eff_min = max(hard_min, min(base_max, int(snap.eff_min_wkly)))
            eff_max = max(eff_min, min(base_max, int(snap.eff_max_wkly)))
        else:
            hard_min = max(0, min(base_min, int(d.hard_min_wkly)))
            eff_min = base_min
            eff_max = base_max

        h_cap = max(locked_w, min(base_max, consec_wk_cap, locked_w + rem_usable))
        s_cap = max(locked_w, min(eff_max, h_cap))
        e_min_cap = max(locked_w, min(eff_min, s_cap))
        f_cap = max(locked_w, min(hard_min, s_cap))

        hard_cap[d.name] = h_cap
        soft_cap[d.name] = s_cap
        eff_min_cap[d.name] = e_min_cap
        floor_cap[d.name] = f_cap

    # Phase A: Protect per-driver Hard Floors first
    alloc: dict[str, int] = {d.name: floor_cap[d.name] for d in ranked_drivers}

    # Phase B: Raise drivers toward Effective Min in ascending final_shift_rank order
    for d in ranked_drivers:
        if sum(alloc.values()) >= week_supply:
            break
        give = min(
            eff_min_cap[d.name] - alloc[d.name], week_supply - sum(alloc.values())
        )
        if give > 0:
            alloc[d.name] += give

    # Phase C1: Top-down surplus waterfall up to Tier-aware eff_max_wkly (D-013b)
    for d in ranked_drivers:
        if sum(alloc.values()) >= week_supply:
            break
        give = min(soft_cap[d.name] - alloc[d.name], week_supply - sum(alloc.values()))
        if give > 0:
            alloc[d.name] += give

    # Phase C2: D-013a utilization spillover above Tier 2 eff_max_wkly up to base_max_wkly
    # ONLY when fleet demand exceeds Tier 1 + Tier 2 soft capacity (higher ranks first)
    if sum(alloc.values()) < week_supply:
        for d in ranked_drivers:
            if sum(alloc.values()) >= week_supply:
                break
            give = min(
                hard_cap[d.name] - alloc[d.name], week_supply - sum(alloc.values())
            )
            if give > 0:
                alloc[d.name] += give

    # Phase D: Grounding / shortfall cuts strictly bottom-up (lowest ranks first, D-013b)
    if sum(alloc.values()) > week_supply:
        # Phase D1: Cut mutable shifts above Hard Floor first
        for d in reversed(ranked_drivers):
            excess = sum(alloc.values()) - week_supply
            if excess <= 0:
                break
            protected_floor = max(int(locked_counts.get(d.name, 0)), floor_cap[d.name])
            cut = min(max(0, alloc[d.name] - protected_floor), excess)
            if cut > 0:
                alloc[d.name] -= cut

    if sum(alloc.values()) > week_supply:
        # Phase D2: Emergency under-floor cuts strictly bottom-up down to immutable locked_w
        for d in reversed(ranked_drivers):
            excess = sum(alloc.values()) - week_supply
            if excess <= 0:
                break
            locked_w = max(0, int(locked_counts.get(d.name, 0)))
            cut = min(max(0, alloc[d.name] - locked_w), excess)
            if cut > 0:
                alloc[d.name] -= cut

    return alloc


def compute_crew_aware_scaled_targets(
    fleet: Sequence[VehicleSpec],
    drivers: Sequence[DriverProfile],
    veh_crew_sizes: dict[str, int],
    locked_state: LockedCycleState,
    num_days: int = 14,
    cycle_dates: CycleDateConfig | None = None,
    ranking_snapshots: Mapping[str, DriverRankingSnapshot] | None = None,
    use_rank_priority_mode: bool = True,
) -> dict[str, tuple[int, int, int]]:
    """
    Computes `(eff_target_2wk, eff_target_w1, eff_target_w2)` for every driver, accounting for:
    1. Locked shifts already worked in `0 <= d < freeze_cutoff` (`locked_w1`, `locked_w2`, `locked_2wk`).
    2. Remaining available days for each driver in Week 1 (`freeze_cutoff .. 6`) and Week 2 (`max(7, freeze_cutoff) .. 13`).
    3. Exact seat supply (`crew_size` 1 vs 2) across locked days + remaining ungrounded days (`d >= freeze_cutoff`).
    When mid-cycle vehicle grounding reduces total shift supply below the sum of driver targets,
    target reductions are distributed equitably across drivers who still have mutable target headroom.
    """
    freeze_cutoff = locked_state.freeze_cutoff
    scaled: dict[str, tuple[int, int, int]] = {}
    shifts_tuple = ("Morning", "Afternoon")
    snap_lookup = (
        _build_ranking_snapshot_lookup(ranking_snapshots)
        if use_rank_priority_mode and ranking_snapshots
        else {}
    )
    rank_mode_active = bool(use_rank_priority_mode and snap_lookup)

    for s in shifts_tuple:
        shift_drivers = [
            d
            for d in drivers
            if d.status.strip().lower() == "active"
            and d.shift_type == s
            and not _is_driver_fill_in(d)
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

        if rank_mode_active:
            w1_days = range(min(7, num_days))
            w2_days = range(7, max(7, num_days))
            locked_w1_map = {
                d.name: max(
                    int(locked_state.locked_w1_counts.get(d.name, 0)),
                    sum(
                        1
                        for t in range(min(7, freeze_cutoff, num_days))
                        if locked_state.locked_driver_work.get((d.name, t), 0) == 1
                    ),
                )
                for d in shift_drivers
            }
            locked_w2_map = {
                d.name: (
                    max(
                        int(locked_state.locked_w2_counts.get(d.name, 0)),
                        sum(
                            1
                            for t in range(7, min(num_days, freeze_cutoff))
                            if locked_state.locked_driver_work.get((d.name, t), 0) == 1
                        ),
                    )
                    if num_days > 7
                    else 0
                )
                for d in shift_drivers
            }
            rank_w1_supply = sum(locked_w1_map.values()) + w1_open_supply
            rank_w2_supply = sum(locked_w2_map.values()) + w2_open_supply

            def _driver_rank_sort_key(
                drv_item: DriverProfile,
            ) -> tuple[int, int, int, float, float, str]:
                s_item = snap_lookup.get(
                    normalize_driver_name(drv_item.name).strip().lower()
                ) or snap_lookup.get(drv_item.name.strip().lower())
                if s_item is not None:
                    return (
                        0,
                        int(s_item.final_shift_rank),
                        int(s_item.tier),
                        -float(s_item.performance_score),
                        -float(s_item.attendance_reliability_pct),
                        drv_item.name.lower(),
                    )
                return (
                    1,
                    0 if bool(drv_item.priority_boost) else 1,
                    -int(drv_item.avail_days_per_wk),
                    0.0,
                    0.0,
                    drv_item.name.lower(),
                )

            ranked_shift_drivers = sorted(shift_drivers, key=_driver_rank_sort_key)
            alloc_w1 = _allocate_rank_prioritized_week(
                ranked_drivers=ranked_shift_drivers,
                snap_lookup=snap_lookup,
                locked_counts=locked_w1_map,
                week_days=w1_days,
                week_supply=rank_w1_supply,
                freeze_cutoff=freeze_cutoff,
                fleet=fleet,
                locked_state=locked_state,
                cycle_dates=cycle_dates,
            )
            alloc_w2 = _allocate_rank_prioritized_week(
                ranked_drivers=ranked_shift_drivers,
                snap_lookup=snap_lookup,
                locked_counts=locked_w2_map,
                week_days=w2_days,
                week_supply=rank_w2_supply,
                freeze_cutoff=freeze_cutoff,
                fleet=fleet,
                locked_state=locked_state,
                cycle_dates=cycle_dates,
            )
            for d in shift_drivers:
                scaled[d.name] = (
                    alloc_w1[d.name] + alloc_w2[d.name],
                    alloc_w1[d.name],
                    alloc_w2[d.name],
                )
            continue

        eff_w1: dict[str, int] = {}
        eff_w2: dict[str, int] = {}
        eff_2wk: dict[str, int] = {}
        max_possible_w1: dict[str, int] = {}
        max_possible_w2: dict[str, int] = {}

        for d in shift_drivers:
            l_w1 = locked_state.locked_w1_counts.get(d.name, 0)
            l_w2 = locked_state.locked_w2_counts.get(d.name, 0)
            l_2wk = locked_state.locked_2wk_counts.get(d.name, 0)

            avail_wkdays = set(d.available_weekdays)
            unavail_days = set(d.unavailable_days)

            if bool(d.require_consecutive_days) or int(d.min_weekend_days_off) > 0:
                rem_avail_w1 = _compute_weekly_usable_unlocked_days(
                    drv=d,
                    week_days=range(min(7, num_days)),
                    freeze_cutoff=freeze_cutoff,
                    fleet=fleet,
                    locked_state=locked_state,
                    cycle_dates=cycle_dates,
                )
                rem_avail_w2 = (
                    _compute_weekly_usable_unlocked_days(
                        drv=d,
                        week_days=range(7, num_days),
                        freeze_cutoff=freeze_cutoff,
                        fleet=fleet,
                        locked_state=locked_state,
                        cycle_dates=cycle_dates,
                    )
                    if num_days > 7
                    else 0
                )
            else:
                rem_avail_w1 = sum(
                    1
                    for t in range(min(7, freeze_cutoff), min(7, num_days))
                    if (
                        calendar_weekday_idx(cycle_dates.week1_start, t)
                        if cycle_dates is not None
                        else (t % 7)
                    )
                    in avail_wkdays
                    and t not in unavail_days
                )
                rem_avail_w2 = sum(
                    1
                    for t in range(max(7, freeze_cutoff), num_days)
                    if (
                        calendar_weekday_idx(cycle_dates.week1_start, t)
                        if cycle_dates is not None
                        else (t % 7)
                    )
                    in avail_wkdays
                    and t not in unavail_days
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

        reductions_taken: dict[str, int] = {d.name: 0 for d in shift_drivers}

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
            if eff_w2[chosen.name] > l_w2 and (
                eff_w2[chosen.name] >= eff_w1[chosen.name]
                or eff_w1[chosen.name] <= l_w1
            ):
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
        if _is_driver_fill_in(d):
            scaled[d.name] = (0, 0, 0)
        elif d.name not in scaled:
            l_w1 = locked_state.locked_w1_counts.get(d.name, 0)
            l_w2 = locked_state.locked_w2_counts.get(d.name, 0)
            scaled[d.name] = (
                max(l_w1 + l_w2, int(d.target_2wk)),
                max(l_w1, int(d.target_w1)),
                max(l_w2, int(d.target_w2)),
            )

    return scaled
