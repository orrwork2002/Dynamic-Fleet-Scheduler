from __future__ import annotations

import logging
import re
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from typing import Any

from src.default_data import get_default_drivers
from src.models import (
    OPEN_SHIFT_LABEL,
    SEAT_1_SUFFIX,
    SEAT_2_SUFFIX,
    AssignmentRecord,
    CycleDateConfig,
    DriverProfile,
    HistoricalCycleRecord,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
    _extract_called_out_driver,
    _format_called_out_cell,
    _get_vehicle_crew_size,
    _is_called_out_cell,
    _is_called_out_label,
    _is_driver_fill_in,
    _is_driver_two_person_qualified,
    _normalize_crew_size,
    get_solver_num_workers_limit,
    is_synthetic_slot_status,
    is_worked_driver_lookup_entry,
    normalize_driver_name,
    normalize_raw_shift,
)

logger = logging.getLogger(__name__)


def _lookup_case_insensitive(mapping: dict[str, Any], key: str) -> tuple[bool, Any]:
    """Looks up `key` in `mapping` with exact match first, then case-insensitive fallback."""
    if key in mapping:
        return True, mapping[key]
    key_low = key.strip().lower()
    for raw_k, val in mapping.items():
        if str(raw_k).strip().lower() == key_low:
            return True, val
    return False, None


def _collect_grid_driver_shift_votes(
    parsed_grid: dict[tuple[int, str, str], str],
) -> dict[str, dict[str, int]]:
    """
    Scans a `(day_idx, vehicle_id, shift_key) -> occupant` grid and collects all real
    (non-synthetic) driver names along with their Morning/Afternoon occurrence counts.
    Handles solo cells, 2-crew `'A + B'` cells, and `'CALLED OUT: <Driver>'` cells.
    """
    votes: dict[str, dict[str, int]] = {}
    canonical_by_lower: dict[str, str] = {}

    for (_, _, s_key), raw_val in parsed_grid.items():
        raw_str = str(raw_val or "").strip()
        if not raw_str:
            continue
        base_shf = normalize_raw_shift(s_key)
        parts = (
            [p.replace("👥", "").strip() for p in raw_str.split("+")]
            if "+" in raw_str
            else [raw_str]
        )
        for part in parts:
            if not part:
                continue
            if _is_called_out_cell(part):
                drv_name = _extract_called_out_driver(part)
            elif is_synthetic_slot_status(part):
                continue
            else:
                drv_name = normalize_driver_name(part)
            if not drv_name or is_synthetic_slot_status(drv_name):
                continue
            low = drv_name.lower()
            canon = canonical_by_lower.setdefault(low, drv_name)
            entry = votes.setdefault(canon, {"Morning": 0, "Afternoon": 0})
            entry[base_shf] = entry.get(base_shf, 0) + 1
    return votes


def _build_archived_driver_profile(
    driver_name: str,
    shift_votes: dict[str, int] | None = None,
    target_2wk_override: int | None = None,
    previous_cycle_shifts_override: int | None = None,
    default_drivers_by_lower: dict[str, DriverProfile] | None = None,
) -> DriverProfile:
    """
    Builds a pure fallback `DriverProfile` (`status='Inactive'`) for a former/removed roster
    driver who still appears on a current, stacked, or historic schedule.
    """
    norm_name = normalize_driver_name(driver_name)
    defaults_map = (
        default_drivers_by_lower
        if default_drivers_by_lower is not None
        else {d.name.strip().lower(): d for d in get_default_drivers()}
    )
    base_default = defaults_map.get(norm_name.lower())

    if base_default is not None:
        prof = deepcopy(base_default)
        prof.name = norm_name
        prof.status = "Inactive"
        prof.priority_boost = False
        prof.two_person_qualified = False
        prof.is_fill_in = False
        prof.custom_notes = "Former Roster Driver (Preserved on Schedule)"
    else:
        am_votes = int((shift_votes or {}).get("Morning", 0))
        pm_votes = int((shift_votes or {}).get("Afternoon", 0))
        inferred_shift = "Afternoon" if pm_votes > am_votes else "Morning"
        total_votes = am_votes + pm_votes
        default_t2 = (
            int(target_2wk_override)
            if target_2wk_override is not None
            else (total_votes if total_votes > 0 else 8)
        )
        default_prev = (
            int(previous_cycle_shifts_override)
            if previous_cycle_shifts_override is not None
            else total_votes
        )
        prof = DriverProfile(
            name=norm_name,
            shift_type=inferred_shift,
            status="Inactive",
            avail_days_per_wk=7,
            min_wkly=0,
            max_wkly=5,
            target_2wk=default_t2,
            target_w1=(default_t2 + 1) // 2,
            target_w2=default_t2 // 2,
            preferred_vehicles=[],
            available_weekdays=[0, 1, 2, 3, 4, 5, 6],
            unavailable_days=[],
            require_consecutive_days=False,
            min_weekend_days_off=0,
            max_consecutive_days=5,
            priority_boost=False,
            previous_cycle_shifts=default_prev,
            last_30_days_shifts=default_prev * 2,
            custom_notes="Former Roster Driver (Preserved on Schedule)",
            two_person_qualified=False,
            is_fill_in=False,
        )

    if target_2wk_override is not None:
        t_2wk = int(target_2wk_override)
        prof.target_2wk = t_2wk
        prof.target_w1 = (t_2wk + 1) // 2
        prof.target_w2 = t_2wk // 2
    if previous_cycle_shifts_override is not None:
        prof.previous_cycle_shifts = int(previous_cycle_shifts_override)

    return prof


def _ensure_schedule_driver_profiles(
    profiles: list[DriverProfile],
    parsed_grid: dict[tuple[int, str, str], str],
    driver_shift_counts: dict[str, int] | None = None,
    driver_targets: dict[str, int] | None = None,
) -> list[DriverProfile]:
    """
    Returns `profiles` supplemented with reconstructed archived `DriverProfile` entries
    for any non-synthetic driver present in `parsed_grid`, `driver_shift_counts`, or
    `driver_targets` who is no longer on the active roster.
    """
    result_profiles = list(profiles)
    existing_lower = {d.name.strip().lower() for d in result_profiles}
    grid_votes = _collect_grid_driver_shift_votes(parsed_grid)

    candidate_names: list[str] = []
    seen_candidates: set[str] = set()

    def _add_candidate(raw_n: str) -> None:
        norm_n = normalize_driver_name(raw_n)
        if not norm_n or is_synthetic_slot_status(norm_n):
            return
        low = norm_n.lower()
        if low not in existing_lower and low not in seen_candidates:
            seen_candidates.add(low)
            candidate_names.append(norm_n)

    for g_name in grid_votes:
        _add_candidate(g_name)
    for stat_name in driver_shift_counts or {}:
        _add_candidate(stat_name)
    for tgt_name in driver_targets or {}:
        _add_candidate(tgt_name)

    if not candidate_names:
        return result_profiles

    default_drivers_by_lower = {
        d.name.strip().lower(): d for d in get_default_drivers()
    }
    counts_by_lower = {
        normalize_driver_name(k).lower(): int(v)
        for k, v in (driver_shift_counts or {}).items()
    }
    targets_by_lower = {
        normalize_driver_name(k).lower(): int(v)
        for k, v in (driver_targets or {}).items()
    }
    votes_by_lower = {k.lower(): v for k, v in grid_votes.items()}

    for name in sorted(candidate_names):
        low = name.lower()
        result_profiles.append(
            _build_archived_driver_profile(
                driver_name=name,
                shift_votes=votes_by_lower.get(low),
                target_2wk_override=targets_by_lower.get(low),
                previous_cycle_shifts_override=counts_by_lower.get(low),
                default_drivers_by_lower=default_drivers_by_lower,
            )
        )
        existing_lower.add(low)

    return result_profiles


def _serialize_schedule_result(
    res: ScheduleResult,
    block_label: str = "",
    notes: str = "",
    *,
    vehicle_crew_sizes: dict[str, int] | None = None,
    driver_two_person_qualified: dict[str, bool] | None = None,
    driver_fill_in: dict[str, bool] | None = None,
) -> dict[str, Any]:
    """Serializes a complete `ScheduleResult` (including fleet, drivers, dates, config & grid) to a JSON-safe dict."""
    label = block_label.strip() or f"Cycle: {res.cycle_dates.window_summary}"
    return {
        "block_id": res.cycle_dates.week1_start.isoformat(),
        "block_label": label,
        "notes": notes,
        "status": res.status,
        "objective_value": float(res.objective_value),
        "solve_time_seconds": float(res.solve_time_seconds),
        "saved_at": datetime.now(UTC).isoformat(),
        "cycle_dates": {
            "week1_start": res.cycle_dates.week1_start.isoformat(),
            "cycle_length_days": int(res.cycle_dates.cycle_length_days),
        },
        "system_params": {
            "max_shifts_per_driver_day": int(
                res.system_params.max_shifts_per_driver_day
            ),
            "high_availability_threshold_days": int(
                res.system_params.high_availability_threshold_days
            ),
            "target_band_min": int(res.system_params.target_band_min),
            "target_band_max": int(res.system_params.target_band_max),
            "fair_share_target_avg": int(res.system_params.fair_share_target_avg),
            "total_driver_headcount": int(res.system_params.total_driver_headcount),
            "morning_drivers_headcount": int(
                res.system_params.morning_drivers_headcount
            ),
            "afternoon_drivers_headcount": int(
                res.system_params.afternoon_drivers_headcount
            ),
        },
        "config": {
            "time_limit_seconds": float(res.config.time_limit_seconds),
            "num_search_workers": int(res.config.num_search_workers),
            "enforce_exact_weekly_targets": bool(
                res.config.enforce_exact_weekly_targets
            ),
            "strict_shift_type": bool(res.config.strict_shift_type),
            "freeze_before_day_idx": int(res.config.freeze_before_day_idx),
            "preserve_existing_schedule": bool(res.config.preserve_existing_schedule),
            "weight_2wk_variance": int(res.config.weight_2wk_variance),
            "weight_weekly_split_variance": int(
                res.config.weight_weekly_split_variance
            ),
            "weight_priority_boost_bonus": int(res.config.weight_priority_boost_bonus),
            "weight_30d_equity_bonus": int(res.config.weight_30d_equity_bonus),
            "weight_preferred_vehicle": int(res.config.weight_preferred_vehicle),
            "weight_vehicle_consistency": int(res.config.weight_vehicle_consistency),
            "weight_consecutive_days": int(res.config.weight_consecutive_days),
            "weight_reference_similarity": int(res.config.weight_reference_similarity),
            "weight_day_work_change": int(res.config.weight_day_work_change),
            "weight_unaffected_vehicle_change": int(
                res.config.weight_unaffected_vehicle_change
            ),
            "use_rank_priority_mode": bool(res.config.use_rank_priority_mode),
            "weight_tier2_soft_max_excess": int(
                res.config.weight_tier2_soft_max_excess
            ),
            "weight_hard_floor_shortfall": int(res.config.weight_hard_floor_shortfall),
            "weight_soft_min_shortfall": int(res.config.weight_soft_min_shortfall),
            "weight_rank_priority_bonus": int(res.config.weight_rank_priority_bonus),
            "enable_schedule_consistency": bool(res.config.enable_schedule_consistency),
        },
        "vehicle_crew_sizes": {
            v.vehicle_id: _get_vehicle_crew_size(
                v, result=res, crew_sizes_override=vehicle_crew_sizes
            )
            for v in res.fleet
        },
        "driver_two_person_qualified": {
            d.name: _is_driver_two_person_qualified(
                d, result=res, qualified_map_override=driver_two_person_qualified
            )
            for d in res.driver_profiles
        },
        "driver_fill_in": {
            d.name: _is_driver_fill_in(
                d, result=res, fill_in_map_override=driver_fill_in
            )
            for d in res.driver_profiles
        },
        "fleet": [
            {
                "vehicle_id": v.vehicle_id,
                "status": v.status,
                "shifts_per_day": int(v.shifts_per_day),
                "crew_size": _get_vehicle_crew_size(
                    v, result=res, crew_sizes_override=vehicle_crew_sizes
                ),
                "grounded_from_day_idx": v.grounded_from_day_idx,
            }
            for v in res.fleet
        ],
        "driver_profiles": [
            {
                "name": d.name,
                "shift_type": d.shift_type,
                "status": d.status,
                "two_person_qualified": _is_driver_two_person_qualified(
                    d, result=res, qualified_map_override=driver_two_person_qualified
                ),
                "is_fill_in": _is_driver_fill_in(
                    d, result=res, fill_in_map_override=driver_fill_in
                ),
                "avail_days_per_wk": int(d.avail_days_per_wk),
                "min_wkly": int(d.min_wkly),
                "hard_min_wkly": int(d.hard_min_wkly),
                "max_wkly": int(d.max_wkly),
                "target_2wk": int(d.target_2wk),
                "target_w1": int(d.target_w1),
                "target_w2": int(d.target_w2),
                "preferred_vehicles": list(d.preferred_vehicles),
                "available_weekdays": list(d.available_weekdays),
                "unavailable_days": list(d.unavailable_days),
                "require_consecutive_days": bool(d.require_consecutive_days),
                "min_weekend_days_off": int(d.min_weekend_days_off),
                "max_consecutive_days": int(d.max_consecutive_days),
                "priority_boost": bool(d.priority_boost),
                "previous_cycle_shifts": int(d.previous_cycle_shifts),
                "last_30_days_shifts": int(d.last_30_days_shifts),
                "custom_notes": d.custom_notes or "",
            }
            for d in res.driver_profiles
        ],
        "grid_lookup_serialized": {
            f"{k[0]}|{k[1]}|{k[2]}": str(v) for k, v in res.grid_lookup.items()
        },
        "driver_lookup_serialized": {
            f"{k[0]}|{k[1]}": [str(v[0]), str(v[1])]
            for k, v in res.driver_lookup.items()
        },
    }


def _rebuild_assignments_and_lookups_from_grid(
    grid_lookup: dict[tuple[int, str, str], str],
    fleet: list[VehicleSpec],
    drivers: list[DriverProfile],
    cycle_dates: CycleDateConfig,
    *,
    vehicle_crew_sizes: dict[str, int] | None = None,
    existing_driver_lookup: dict[tuple[str, int], tuple[str, str]] | None = None,
) -> tuple[
    list[AssignmentRecord],
    dict[tuple[int, str, str], str],
    dict[tuple[str, int], tuple[str, str]],
]:
    """
    Rebuilds consistent `assignments`, `grid_lookup`, and `driver_lookup` from a `(day_idx, veh, shift)` grid,
    supporting Solo (`Crew Size = 1`), 2-Person Crew (`Crew Size = 2`), half-day `"GROUNDED"` slots,
    `CALLED OUT: <Driver>` statuses, and former/removed roster drivers already present on the grid,
    while excluding synthetic tokens from `assignments`.
    """
    canonical_by_lower: dict[str, str] = {}
    for d in drivers:
        canonical_by_lower[d.name.strip().lower()] = d.name
        canonical_by_lower[normalize_driver_name(d.name).lower()] = d.name
    day_labels = cycle_dates.day_labels

    clean_grid: dict[tuple[int, str, str], str] = {}
    driver_lookup: dict[tuple[str, int], tuple[str, str]] = {
        (d.name, day_idx): ("OFF", "—")
        for d in drivers
        for day_idx in range(cycle_dates.cycle_length_days)
    }
    initialized_drivers: set[str] = {d.name for d in drivers}
    assignments: list[AssignmentRecord] = []

    def _ensure_driver_lookup_initialized(drv_name: str) -> None:
        if drv_name not in initialized_drivers:
            for d_i in range(cycle_dates.cycle_length_days):
                driver_lookup.setdefault((drv_name, d_i), ("OFF", "—"))
            initialized_drivers.add(drv_name)

    for day_idx, week_num, day_label, iso_date in day_labels:
        worked_today: set[str] = set()
        for shift in ("Morning", "Afternoon"):
            for v_spec in fleet:
                v_id = v_spec.vehicle_id
                c_size = _get_vehicle_crew_size(
                    v_spec, crew_sizes_override=vehicle_crew_sizes
                )
                s2_key = f"{shift}{SEAT_2_SUFFIX}"
                raw_s2 = str(grid_lookup.get((day_idx, v_id, s2_key), "")).strip()
                has_preserved_s2 = bool(
                    raw_s2
                    and (
                        not is_synthetic_slot_status(raw_s2)
                        or _is_called_out_cell(raw_s2)
                    )
                )
                seat_keys = (
                    [shift, s2_key] if (c_size == 2 or has_preserved_s2) else [shift]
                )

                for s_idx, s_key in enumerate(seat_keys, start=1):
                    raw_occ = str(grid_lookup.get((day_idx, v_id, s_key), "")).strip()
                    if not raw_occ and s_idx == 1:
                        raw_occ = str(
                            grid_lookup.get(
                                (day_idx, v_id, f"{shift}{SEAT_1_SUFFIX}"), ""
                            )
                        ).strip()

                    if "+" in raw_occ and c_size == 2:
                        pair_parts = [
                            p.replace("👥", "").strip() for p in raw_occ.split("+")
                        ]
                        raw_occ = (
                            pair_parts[0]
                            if s_idx == 1
                            else (pair_parts[1] if len(pair_parts) > 1 else "")
                        )

                    if not raw_occ:
                        raw_occ = (
                            OPEN_SHIFT_LABEL
                            if v_spec.is_active_on_day(day_idx)
                            else "GROUNDED"
                        )

                    if _is_called_out_cell(raw_occ) and v_spec.is_active_on_day(
                        day_idx
                    ):
                        co_raw = _extract_called_out_driver(raw_occ)
                        if co_raw and not is_synthetic_slot_status(co_raw):
                            co_drv = canonical_by_lower.get(co_raw.lower(), co_raw)
                            _ensure_driver_lookup_initialized(co_drv)
                            clean_grid[(day_idx, v_id, s_key)] = (
                                _format_called_out_cell(co_drv)
                            )
                            cur_entry = driver_lookup.get(
                                (co_drv, day_idx), ("OFF", "—")
                            )
                            if not is_worked_driver_lookup_entry(
                                cur_entry
                            ) and not _is_called_out_label(cur_entry[0]):
                                driver_lookup[(co_drv, day_idx)] = (
                                    f"CALLED OUT ({shift})",
                                    v_id,
                                )
                            continue

                    seat1_grounded = (
                        c_size == 2
                        and s_idx == 2
                        and clean_grid.get((day_idx, v_id, shift)) == "GROUNDED"
                    )

                    is_synth = is_synthetic_slot_status(raw_occ)
                    norm_occ = (
                        normalize_driver_name(raw_occ) if not is_synth else raw_occ
                    )
                    canon_drv = (
                        canonical_by_lower.get(norm_occ.lower(), norm_occ)
                        if not is_synth
                        else ""
                    )
                    if (
                        canon_drv
                        and not is_synth
                        and not is_synthetic_slot_status(canon_drv)
                        and canon_drv not in worked_today
                        and v_spec.is_active_on_day(day_idx)
                    ):
                        worked_today.add(canon_drv)
                        _ensure_driver_lookup_initialized(canon_drv)
                        clean_grid[(day_idx, v_id, s_key)] = canon_drv
                        driver_lookup[(canon_drv, day_idx)] = (shift, v_id)
                        assignments.append(
                            AssignmentRecord(
                                day_idx=day_idx,
                                week_num=week_num,
                                day_label=day_label,
                                calendar_date=iso_date,
                                vehicle=v_id,
                                shift=s_key,
                                driver=canon_drv,
                            )
                        )
                    else:
                        if (
                            raw_occ.upper() == "GROUNDED"
                            or seat1_grounded
                            or not v_spec.is_active_on_day(day_idx)
                        ):
                            clean_grid[(day_idx, v_id, s_key)] = "GROUNDED"
                        else:
                            clean_grid[(day_idx, v_id, s_key)] = OPEN_SHIFT_LABEL

    if existing_driver_lookup:
        for (raw_drv, day_idx), prev_entry in existing_driver_lookup.items():
            if not (0 <= day_idx < cycle_dates.cycle_length_days):
                continue
            if not prev_entry or len(prev_entry) < 2:
                continue
            prev_shf, prev_veh = str(prev_entry[0]), str(prev_entry[1])
            if not _is_called_out_label(prev_shf) or is_worked_driver_lookup_entry(
                prev_shf, prev_veh
            ):
                continue
            norm_drv = normalize_driver_name(raw_drv)
            if not norm_drv or is_synthetic_slot_status(norm_drv):
                continue
            canon_drv = canonical_by_lower.get(norm_drv.lower(), norm_drv)
            _ensure_driver_lookup_initialized(canon_drv)
            cur_entry = driver_lookup.get((canon_drv, day_idx), ("OFF", "—"))
            if not is_worked_driver_lookup_entry(
                cur_entry
            ) and not _is_called_out_label(cur_entry[0]):
                driver_lookup[(canon_drv, day_idx)] = (prev_shf, prev_veh)

    return assignments, clean_grid, driver_lookup


def _vehicle_id_sort_key(vehicle_id: str) -> tuple[int, int, str]:
    """Deterministic sort key: numeric vehicle IDs ascending, then lexicographic."""
    stripped = vehicle_id.strip()
    if stripped.isdigit():
        return (0, int(stripped), stripped)
    return (1, 0, stripped)


def _infer_vehicle_spec_from_grid(
    vehicle_id: str,
    parsed_grid: dict[tuple[int, str, str], str],
    *,
    two_crew_vids: set[str],
    base_vehicle: VehicleSpec | None = None,
) -> VehicleSpec:
    """
    Infers a `VehicleSpec` for a vehicle observed in `parsed_grid` without inventing
    mid-cycle `grounded_from_day_idx` cutoffs.

    - If every observed cell for `vehicle_id` is `"GROUNDED"` (or blank/dash),
      returns `status="Grounded"`, `grounded_from_day_idx=None`.
    - Otherwise returns `status="Active"`, `grounded_from_day_idx=None` so per-day
      `"GROUNDED"` cells are preserved by `_rebuild_assignments_and_lookups_from_grid`
      without clobbering other days.
    """
    has_non_grounded = any(
        str(val or "").strip().upper() not in ("GROUNDED", "—", "")
        for (_day_idx, v_id, _s_key), val in parsed_grid.items()
        if v_id == vehicle_id
    )
    shifts_per_day = base_vehicle.shifts_per_day if base_vehicle is not None else 2
    crew_size = 2 if vehicle_id in two_crew_vids else 1
    return VehicleSpec(
        vehicle_id=vehicle_id,
        status="Active" if has_non_grounded else "Grounded",
        shifts_per_day=shifts_per_day,
        grounded_from_day_idx=None,
        crew_size=crew_size,
    )


def _infer_fleet_from_grid(
    parsed_grid: dict[tuple[int, str, str], str],
    *,
    two_crew_vids: set[str],
    reference_fleet: list[VehicleSpec] | None = None,
) -> list[VehicleSpec]:
    """
    Builds a fleet strictly from the distinct vehicle IDs observed in `parsed_grid`.
    Preserves `reference_fleet` ordering for vehicles present in `parsed_grid`, followed
    by any grid-only vehicles in deterministic ID order. Never injects unrelated vehicles
    from `reference_fleet` that do not appear in `parsed_grid`.
    """
    observed_vids = {
        str(v_id).strip()
        for (_day_idx, v_id, _s_key) in parsed_grid
        if str(v_id).strip()
    }
    if not observed_vids:
        return []

    ref_by_id: dict[str, VehicleSpec] = {
        v.vehicle_id: v for v in (reference_fleet or [])
    }
    ordered_vids: list[str] = []
    seen: set[str] = set()
    for v in reference_fleet or []:
        if v.vehicle_id in observed_vids and v.vehicle_id not in seen:
            ordered_vids.append(v.vehicle_id)
            seen.add(v.vehicle_id)
    ordered_vids.extend(sorted(observed_vids - seen, key=_vehicle_id_sort_key))

    return [
        _infer_vehicle_spec_from_grid(
            vid,
            parsed_grid,
            two_crew_vids=two_crew_vids,
            base_vehicle=ref_by_id.get(vid),
        )
        for vid in ordered_vids
    ]


def _deserialize_schedule_result(
    data: dict[str, Any],
    fallback_fleet: list[VehicleSpec] | None = None,
    fallback_drivers: list[DriverProfile] | None = None,
    *,
    vehicle_crew_sizes: dict[str, int] | None = None,
    driver_two_person_qualified: dict[str, bool] | None = None,
    driver_fill_in: dict[str, bool] | None = None,
    supplement_drivers: list[DriverProfile] | None = None,
    include_grid_former_drivers: bool = False,
) -> ScheduleResult:
    """Reconstructs a `ScheduleResult` from a serialized dictionary produced by `_serialize_schedule_result`."""
    cd_raw = data.get("cycle_dates") or {}
    start_str = str(cd_raw.get("week1_start", "2026-10-25"))
    try:
        start_dt = date.fromisoformat(start_str[:10])
    except ValueError:
        logger.debug(
            "Invalid serialized week1_start %r; defaulting to 2026-10-25", start_str
        )
        start_dt = date(2026, 10, 25)
    cycle_dates = CycleDateConfig(
        week1_start=start_dt,
        cycle_length_days=int(cd_raw.get("cycle_length_days", 14)),
    )

    sp_raw = data.get("system_params") or {}
    system_params = SystemConstraintParams(
        max_shifts_per_driver_day=int(sp_raw.get("max_shifts_per_driver_day", 1)),
        high_availability_threshold_days=int(
            sp_raw.get("high_availability_threshold_days", 6)
        ),
        target_band_min=int(sp_raw.get("target_band_min", 7)),
        target_band_max=int(sp_raw.get("target_band_max", 9)),
        fair_share_target_avg=int(sp_raw.get("fair_share_target_avg", 8)),
        total_driver_headcount=int(sp_raw.get("total_driver_headcount", 18)),
        morning_drivers_headcount=int(sp_raw.get("morning_drivers_headcount", 9)),
        afternoon_drivers_headcount=int(sp_raw.get("afternoon_drivers_headcount", 9)),
    )

    cfg_raw = data.get("config") or {}
    config = SolverConfig(
        time_limit_seconds=float(cfg_raw.get("time_limit_seconds", 15.0)),
        num_search_workers=int(
            cfg_raw.get("num_search_workers", get_solver_num_workers_limit())
        ),
        enforce_exact_weekly_targets=bool(
            cfg_raw.get("enforce_exact_weekly_targets", False)
        ),
        strict_shift_type=bool(cfg_raw.get("strict_shift_type", True)),
        freeze_before_day_idx=int(cfg_raw.get("freeze_before_day_idx", 0)),
        preserve_existing_schedule=bool(
            cfg_raw.get("preserve_existing_schedule", True)
        ),
        weight_2wk_variance=int(cfg_raw.get("weight_2wk_variance", 1200)),
        weight_weekly_split_variance=int(
            cfg_raw.get("weight_weekly_split_variance", 250)
        ),
        weight_priority_boost_bonus=int(
            cfg_raw.get("weight_priority_boost_bonus", 600)
        ),
        weight_30d_equity_bonus=int(cfg_raw.get("weight_30d_equity_bonus", 350)),
        weight_preferred_vehicle=int(cfg_raw.get("weight_preferred_vehicle", 12000)),
        weight_vehicle_consistency=int(cfg_raw.get("weight_vehicle_consistency", 400)),
        weight_consecutive_days=int(cfg_raw.get("weight_consecutive_days", 40)),
        weight_reference_similarity=int(cfg_raw.get("weight_reference_similarity", 10)),
        weight_day_work_change=int(cfg_raw.get("weight_day_work_change", 450)),
        weight_unaffected_vehicle_change=int(
            cfg_raw.get("weight_unaffected_vehicle_change", 1400)
        ),
        use_rank_priority_mode=bool(
            cfg_raw.get("use_rank_priority_mode", True)
            if cfg_raw.get("use_rank_priority_mode") is not None
            else True
        ),
        weight_tier2_soft_max_excess=int(
            cfg_raw.get("weight_tier2_soft_max_excess", 180000)
            if cfg_raw.get("weight_tier2_soft_max_excess") is not None
            else 180000
        ),
        weight_hard_floor_shortfall=int(
            cfg_raw.get("weight_hard_floor_shortfall", 80000)
            if cfg_raw.get("weight_hard_floor_shortfall") is not None
            else 80000
        ),
        weight_soft_min_shortfall=int(
            cfg_raw.get("weight_soft_min_shortfall", 35000)
            if cfg_raw.get("weight_soft_min_shortfall") is not None
            else 35000
        ),
        weight_rank_priority_bonus=int(
            cfg_raw.get("weight_rank_priority_bonus", 4000)
            if cfg_raw.get("weight_rank_priority_bonus") is not None
            else 4000
        ),
        enable_schedule_consistency=bool(
            cfg_raw.get("enable_schedule_consistency", False)
            if cfg_raw.get("enable_schedule_consistency") is not None
            else False
        ),
    )

    raw_grid_ser = data.get("grid_lookup_serialized") or {}
    parsed_grid: dict[tuple[int, str, str], str] = {}
    inferred_two_crew_vids: set[str] = set()
    if isinstance(raw_grid_ser, dict):
        for k_str, val in raw_grid_ser.items():
            parts = str(k_str).split("|")
            if len(parts) == 3 and parts[0].strip().lstrip("-").isdigit():
                vid_clean = parts[1].strip()
                if not vid_clean:
                    continue
                parsed_grid[(int(parts[0]), vid_clean, parts[2])] = str(val)
                if parts[2].endswith(SEAT_2_SUFFIX):
                    inferred_two_crew_vids.add(vid_clean)

    raw_drv_lookup_ser = data.get("driver_lookup_serialized")
    parsed_existing_driver_lookup: dict[tuple[str, int], tuple[str, str]] = {}
    if isinstance(raw_drv_lookup_ser, dict):
        for k_str, val in raw_drv_lookup_ser.items():
            parts = str(k_str).split("|")
            if (
                len(parts) == 2
                and parts[1].strip().lstrip("-").isdigit()
                and isinstance(val, (list, tuple))
                and len(val) >= 2
            ):
                parsed_existing_driver_lookup[(parts[0], int(parts[1]))] = (
                    str(val[0]),
                    str(val[1]),
                )

    fleet_raw = data.get("fleet")
    if fleet_raw:
        fleet = [
            VehicleSpec(
                vehicle_id=str(v["vehicle_id"]),
                status=str(v.get("status", "Active")),
                shifts_per_day=int(v.get("shifts_per_day", 2)),
                grounded_from_day_idx=(
                    int(v["grounded_from_day_idx"])
                    if v.get("grounded_from_day_idx") is not None
                    else None
                ),
                crew_size=_normalize_crew_size(v.get("crew_size", 1)),
            )
            for v in fleet_raw
            if isinstance(v, dict) and v.get("vehicle_id") is not None
        ]
        existing_vids = {v.vehicle_id for v in fleet}
        extra_grid_vids = sorted(
            {
                str(v_id).strip()
                for (_d_i, v_id, _s_k) in parsed_grid
                if str(v_id).strip() and str(v_id).strip() not in existing_vids
            },
            key=_vehicle_id_sort_key,
        )
        ref_by_id = {v.vehicle_id: v for v in (fallback_fleet or [])}
        for extra_vid in extra_grid_vids:
            fleet.append(
                _infer_vehicle_spec_from_grid(
                    extra_vid,
                    parsed_grid,
                    two_crew_vids=inferred_two_crew_vids,
                    base_vehicle=ref_by_id.get(extra_vid),
                )
            )
    elif parsed_grid:
        fleet = _infer_fleet_from_grid(
            parsed_grid,
            two_crew_vids=inferred_two_crew_vids,
            reference_fleet=fallback_fleet,
        )
    else:
        fleet = deepcopy(fallback_fleet) if fallback_fleet is not None else []

    drv_raw = data.get("driver_profiles")
    if drv_raw:
        drivers = [
            DriverProfile(
                name=str(d["name"]),
                shift_type=str(d.get("shift_type", "Morning")),
                status=str(d.get("status", "Active")),
                avail_days_per_wk=int(
                    d.get(
                        "avail_days_per_wk",
                        len(d.get("available_weekdays", [0, 1, 2, 3, 4, 5, 6])),
                    )
                ),
                min_wkly=int(d.get("min_wkly", 3)),
                max_wkly=int(d.get("max_wkly", 5)),
                target_2wk=int(d.get("target_2wk", 8)),
                target_w1=int(d.get("target_w1", 4)),
                target_w2=int(d.get("target_w2", 4)),
                preferred_vehicles=[str(x) for x in d.get("preferred_vehicles", [])],
                available_weekdays=[
                    int(x) for x in d.get("available_weekdays", [0, 1, 2, 3, 4, 5, 6])
                ],
                unavailable_days=[int(x) for x in d.get("unavailable_days", [])],
                require_consecutive_days=bool(d.get("require_consecutive_days", False)),
                min_weekend_days_off=int(d.get("min_weekend_days_off", 0)),
                max_consecutive_days=int(d.get("max_consecutive_days", 5)),
                priority_boost=bool(d.get("priority_boost", False)),
                previous_cycle_shifts=int(d.get("previous_cycle_shifts", 8)),
                last_30_days_shifts=int(d.get("last_30_days_shifts", 16)),
                custom_notes=str(d.get("custom_notes", "")),
                two_person_qualified=bool(d.get("two_person_qualified", False)),
                is_fill_in=bool(d.get("is_fill_in", False)),
                hard_min_wkly=(
                    int(d["hard_min_wkly"]) if d.get("hard_min_wkly") is not None else 2
                ),
            )
            for d in drv_raw
            if isinstance(d, dict) and d.get("name") is not None
        ]
    else:
        observed_driver_lowers: set[str] = set()
        if parsed_grid:
            observed_driver_lowers.update(
                name.lower() for name in _collect_grid_driver_shift_votes(parsed_grid)
            )
        for raw_drv, _day_i in parsed_existing_driver_lookup:
            norm_d = normalize_driver_name(raw_drv)
            if norm_d and not is_synthetic_slot_status(norm_d):
                observed_driver_lowers.add(norm_d.lower())

        if observed_driver_lowers:
            drivers = [
                deepcopy(d)
                for d in (fallback_drivers or [])
                if d.name.strip().lower() in observed_driver_lowers
                or normalize_driver_name(d.name).lower() in observed_driver_lowers
            ]
            drivers = _ensure_schedule_driver_profiles(drivers, parsed_grid)
            if parsed_existing_driver_lookup:
                existing_low = {d.name.strip().lower() for d in drivers}
                lookup_only_counts = {
                    normalize_driver_name(raw_drv): 0
                    for (raw_drv, _d_i) in parsed_existing_driver_lookup
                    if normalize_driver_name(raw_drv)
                    and not is_synthetic_slot_status(normalize_driver_name(raw_drv))
                    and normalize_driver_name(raw_drv).lower() not in existing_low
                }
                if lookup_only_counts:
                    drivers = _ensure_schedule_driver_profiles(
                        drivers, {}, driver_shift_counts=lookup_only_counts
                    )
        else:
            drivers = deepcopy(fallback_drivers) if fallback_drivers is not None else []

    raw_crew_map = data.get("vehicle_crew_sizes")
    crew_map_data: dict[str, Any] = (
        raw_crew_map if isinstance(raw_crew_map, dict) else {}
    )
    fleet_raw_map: dict[str, dict[str, Any]] = {
        str(v.get("vehicle_id")): v
        for v in (data.get("fleet") or [])
        if isinstance(v, dict) and v.get("vehicle_id")
    }
    for v_spec in fleet:
        vid = v_spec.vehicle_id
        raw_v_dict = fleet_raw_map.get(vid, {})
        if "crew_size" in raw_v_dict and raw_v_dict["crew_size"] is not None:
            c_val = raw_v_dict["crew_size"]
        elif vid in crew_map_data and crew_map_data[vid] is not None:
            c_val = crew_map_data[vid]
        elif vehicle_crew_sizes is not None and vid in vehicle_crew_sizes:
            c_val = vehicle_crew_sizes[vid]
        elif vid in inferred_two_crew_vids:
            c_val = 2
        else:
            c_val = v_spec.crew_size
        v_spec.crew_size = _normalize_crew_size(c_val)

    raw_qual_map = data.get("driver_two_person_qualified")
    qual_map_data: dict[str, Any] = (
        raw_qual_map if isinstance(raw_qual_map, dict) else {}
    )
    raw_fill_in_map = data.get("driver_fill_in")
    fill_in_map_data: dict[str, Any] = (
        raw_fill_in_map if isinstance(raw_fill_in_map, dict) else {}
    )
    drv_raw_map: dict[str, dict[str, Any]] = {
        str(d.get("name")): d
        for d in (data.get("driver_profiles") or [])
        if isinstance(d, dict) and d.get("name")
    }
    for d_prof in drivers:
        found_raw, raw_d_obj = _lookup_case_insensitive(drv_raw_map, d_prof.name)
        raw_d_dict = raw_d_obj if (found_raw and isinstance(raw_d_obj, dict)) else {}
        found_qual_data, qual_data_val = _lookup_case_insensitive(
            qual_map_data, d_prof.name
        )
        found_override, override_val = (
            _lookup_case_insensitive(driver_two_person_qualified, d_prof.name)
            if driver_two_person_qualified is not None
            else (False, None)
        )
        if (
            "two_person_qualified" in raw_d_dict
            and raw_d_dict["two_person_qualified"] is not None
        ):
            q_val = raw_d_dict["two_person_qualified"]
        elif found_qual_data and qual_data_val is not None:
            q_val = qual_data_val
        elif found_override and override_val is not None:
            q_val = override_val
        else:
            q_val = d_prof.two_person_qualified
        d_prof.two_person_qualified = bool(q_val)

        found_fill_data, fill_data_val = _lookup_case_insensitive(
            fill_in_map_data, d_prof.name
        )
        found_fill_override, fill_override_val = (
            _lookup_case_insensitive(driver_fill_in, d_prof.name)
            if driver_fill_in is not None
            else (False, None)
        )
        if "is_fill_in" in raw_d_dict and raw_d_dict["is_fill_in"] is not None:
            f_val = raw_d_dict["is_fill_in"]
        elif found_fill_data and fill_data_val is not None:
            f_val = fill_data_val
        elif found_fill_override and fill_override_val is not None:
            f_val = fill_override_val
        else:
            f_val = d_prof.is_fill_in
        d_prof.is_fill_in = bool(f_val)

    if supplement_drivers:
        existing_driver_names = {d.name.strip().lower() for d in drivers}
        for sup_d in supplement_drivers:
            sup_key = sup_d.name.strip().lower()
            if sup_key and sup_key not in existing_driver_names:
                sup_copy = deepcopy(sup_d)
                found_qual_data, qual_data_val = _lookup_case_insensitive(
                    qual_map_data, sup_copy.name
                )
                found_override, override_val = (
                    _lookup_case_insensitive(driver_two_person_qualified, sup_copy.name)
                    if driver_two_person_qualified is not None
                    else (False, None)
                )
                if found_qual_data and qual_data_val is not None:
                    sup_copy.two_person_qualified = bool(qual_data_val)
                elif found_override and override_val is not None:
                    sup_copy.two_person_qualified = bool(override_val)
                else:
                    sup_copy.two_person_qualified = bool(sup_d.two_person_qualified)

                found_fill_data, fill_data_val = _lookup_case_insensitive(
                    fill_in_map_data, sup_copy.name
                )
                found_fill_override, fill_override_val = (
                    _lookup_case_insensitive(driver_fill_in, sup_copy.name)
                    if driver_fill_in is not None
                    else (False, None)
                )
                if found_fill_data and fill_data_val is not None:
                    sup_copy.is_fill_in = bool(fill_data_val)
                elif found_fill_override and fill_override_val is not None:
                    sup_copy.is_fill_in = bool(fill_override_val)
                else:
                    sup_copy.is_fill_in = bool(sup_d.is_fill_in)

                drivers.append(sup_copy)
                existing_driver_names.add(sup_key)

    if include_grid_former_drivers:
        drivers = _ensure_schedule_driver_profiles(drivers, parsed_grid)

    assignments, clean_grid, driver_lookup = _rebuild_assignments_and_lookups_from_grid(
        parsed_grid,
        fleet,
        drivers,
        cycle_dates,
        existing_driver_lookup=parsed_existing_driver_lookup or None,
    )

    return ScheduleResult(
        status=str(data.get("status", "OPTIMAL")),
        objective_value=float(data.get("objective_value", 0.0)),
        solve_time_seconds=float(data.get("solve_time_seconds", 0.0)),
        fleet=fleet,
        system_params=system_params,
        cycle_dates=cycle_dates,
        driver_profiles=drivers,
        assignments=assignments,
        grid_lookup=clean_grid,
        driver_lookup=driver_lookup,
        config=config,
    )


def _parse_start_date_from_cycle_label(cycle_label: str, saved_at: str = "") -> date:
    """Extracts the `week1_start` date from a cycle label."""
    if not cycle_label:
        return date(2026, 10, 25)

    iso_match = re.search(r"(\d{4}-\d{2}-\d{2})", cycle_label)
    if iso_match:
        try:
            return date.fromisoformat(iso_match.group(1))
        except ValueError:
            logger.debug("Invalid ISO date in cycle_label: %r", cycle_label)

    month_match = re.search(
        r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+(\d{1,2}),?\s+(\d{4})",
        cycle_label,
        flags=re.IGNORECASE,
    )
    if month_match:
        mon_str = month_match.group(1)[:3].title()
        day_num = int(month_match.group(2))
        yr_num = int(month_match.group(3))
        try:
            return datetime.strptime(
                f"{mon_str} {day_num:02d} {yr_num}", "%b %d %Y"
            ).date()
        except ValueError:
            logger.debug("Invalid month date in cycle_label: %r", cycle_label)

    if saved_at:
        iso_saved = re.search(r"(\d{4}-\d{2}-\d{2})", saved_at)
        if iso_saved:
            try:
                saved_dt = date.fromisoformat(iso_saved.group(1))
                approx_start = saved_dt - timedelta(days=13)
                days_since_sunday = (approx_start.weekday() + 1) % 7
                return approx_start - timedelta(days=days_since_sunday)
            except ValueError:
                logger.debug("Invalid saved_at date: %r", saved_at)

    return date(2026, 10, 11)


def _reconstruct_schedule_from_history_record(
    rec: HistoricalCycleRecord,
    ext_snapshots: dict[str, dict[str, Any]],
    base_fleet: list[VehicleSpec],
    base_drivers: list[DriverProfile],
    base_sys_params: SystemConstraintParams,
    base_config: SolverConfig,
) -> ScheduleResult:
    """Reconstructs a complete, viewable `ScheduleResult` from any `HistoricalCycleRecord`."""
    targets_map = rec.driver_targets or {}
    counts_map = rec.driver_shift_counts or {}

    if rec.record_id in ext_snapshots:
        snap = deepcopy(ext_snapshots[rec.record_id])
        if rec.grid_lookup_serialized:
            snap["grid_lookup_serialized"] = dict(rec.grid_lookup_serialized)
        res = _deserialize_schedule_result(
            snap,
            fallback_fleet=base_fleet,
            fallback_drivers=base_drivers,
            include_grid_former_drivers=True,
        )
        res.driver_profiles = _ensure_schedule_driver_profiles(
            res.driver_profiles,
            res.grid_lookup,
            driver_shift_counts=counts_map,
            driver_targets=targets_map,
        )
        for d in res.driver_profiles:
            found_t, t_val = _lookup_case_insensitive(targets_map, d.name)
            if found_t:
                d.target_2wk = int(t_val)
                d.target_w1 = (d.target_2wk + 1) // 2
                d.target_w2 = d.target_2wk // 2
            found_c, c_val = _lookup_case_insensitive(counts_map, d.name)
            if found_c:
                d.previous_cycle_shifts = int(c_val)
        return res

    start_dt = _parse_start_date_from_cycle_label(rec.cycle_label, rec.saved_at)
    cd = CycleDateConfig(week1_start=start_dt, cycle_length_days=14)

    drivers_cloned: list[DriverProfile] = []
    for d in base_drivers:
        d_copy = deepcopy(d)
        found_t, t_val = _lookup_case_insensitive(targets_map, d.name)
        t_2wk = int(t_val) if found_t else d.target_2wk
        d_copy.target_2wk = t_2wk
        d_copy.target_w1 = (t_2wk + 1) // 2
        d_copy.target_w2 = t_2wk // 2
        found_c, c_val = _lookup_case_insensitive(counts_map, d.name)
        d_copy.previous_cycle_shifts = (
            int(c_val) if found_c else d.previous_cycle_shifts
        )
        drivers_cloned.append(d_copy)

    parsed_grid: dict[tuple[int, str, str], str] = {}
    hist_two_crew_vids: set[str] = set()
    if rec.grid_lookup_serialized:
        for k_str, val in rec.grid_lookup_serialized.items():
            parts = str(k_str).split("|")
            if len(parts) == 3 and parts[0].strip().lstrip("-").isdigit():
                vid_clean = parts[1].strip()
                if not vid_clean:
                    continue
                parsed_grid[(int(parts[0]), vid_clean, parts[2])] = str(val)
                if parts[2].endswith(SEAT_2_SUFFIX):
                    hist_two_crew_vids.add(vid_clean)

    if parsed_grid:
        drivers_cloned = _ensure_schedule_driver_profiles(
            drivers_cloned,
            parsed_grid,
            driver_shift_counts=counts_map,
            driver_targets=targets_map,
        )

        inferred_fleet = _infer_fleet_from_grid(
            parsed_grid,
            two_crew_vids=hist_two_crew_vids,
            reference_fleet=base_fleet,
        )

        assignments, clean_grid, driver_lookup = (
            _rebuild_assignments_and_lookups_from_grid(
                parsed_grid, inferred_fleet, drivers_cloned, cd
            )
        )
        return ScheduleResult(
            status=f"ARCHIVED ({rec.cycle_label})",
            objective_value=0.0,
            solve_time_seconds=0.0,
            fleet=inferred_fleet,
            system_params=deepcopy(base_sys_params),
            cycle_dates=cd,
            driver_profiles=drivers_cloned,
            assignments=assignments,
            grid_lookup=clean_grid,
            driver_lookup=driver_lookup,
            config=deepcopy(base_config),
        )

    drivers_cloned = _ensure_schedule_driver_profiles(
        drivers_cloned,
        {},
        driver_shift_counts=counts_map,
        driver_targets=targets_map,
    )
    return ScheduleResult(
        status="ARCHIVED — Summary Only (No Grid Snapshot)",
        objective_value=0.0,
        solve_time_seconds=0.0,
        fleet=[],
        system_params=deepcopy(base_sys_params),
        cycle_dates=cd,
        driver_profiles=drivers_cloned,
        assignments=[],
        grid_lookup={},
        driver_lookup={},
        config=deepcopy(base_config),
    )
