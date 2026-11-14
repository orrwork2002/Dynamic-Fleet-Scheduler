from __future__ import annotations
from copy import deepcopy
import datetime as dt
from datetime import date, datetime, timedelta
import json
import re
from typing import Any, Dict, List, Optional, Tuple
from src.default_data import (
    build_control_panel_baseline_result,
    get_default_drivers,
    get_default_fleet,
)
from src.models import (
    OPEN_SHIFT_LABEL,
    SEAT_1_SUFFIX,
    SEAT_2_SUFFIX,
    TIME_OFF_PARTNER_KEY,
    AssignmentRecord,
    CycleDateConfig,
    DriverProfile,
    HistoricalCycleRecord,
    ScheduleResult,
    ShiftAssignment,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
    _extract_called_out_driver,
    _format_called_out_cell,
    _get_vehicle_crew_size,
    _is_called_out_cell,
    _is_driver_two_person_qualified,
    _is_open_or_unassigned_cell,
    _normalize_crew_size,
    _parse_shift_and_seat,
    _set_driver_qualified_attr,
    _set_vehicle_crew_size_attr,
    is_synthetic_slot_status,
    normalize_driver_name,
)


def _serialize_schedule_result(
    res: ScheduleResult,
    block_label: str = "",
    notes: str = "",
) -> Dict[str, Any]:
    """Serializes a complete `ScheduleResult` (including fleet, drivers, dates, config & grid) to a JSON-safe dict."""
    label = block_label.strip() or f"Cycle: {res.cycle_dates.window_summary}"
    return {
        "block_id": res.cycle_dates.week1_start.isoformat(),
        "block_label": label,
        "notes": notes,
        "status": res.status,
        "objective_value": float(res.objective_value),
        "solve_time_seconds": float(res.solve_time_seconds),
        "saved_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "cycle_dates": {
            "week1_start": res.cycle_dates.week1_start.isoformat(),
            "cycle_length_days": int(res.cycle_dates.cycle_length_days),
        },
        "system_params": {
            "max_shifts_per_driver_day": int(res.system_params.max_shifts_per_driver_day),
            "high_availability_threshold_days": int(res.system_params.high_availability_threshold_days),
            "target_band_min": int(res.system_params.target_band_min),
            "target_band_max": int(res.system_params.target_band_max),
            "fair_share_target_avg": int(res.system_params.fair_share_target_avg),
            "total_driver_headcount": int(res.system_params.total_driver_headcount),
            "morning_drivers_headcount": int(res.system_params.morning_drivers_headcount),
            "afternoon_drivers_headcount": int(res.system_params.afternoon_drivers_headcount),
        },
        "config": {
            "time_limit_seconds": float(res.config.time_limit_seconds),
            "num_search_workers": int(res.config.num_search_workers),
            "enforce_exact_weekly_targets": bool(res.config.enforce_exact_weekly_targets),
            "strict_shift_type": bool(res.config.strict_shift_type),
            "freeze_before_day_idx": int(res.config.freeze_before_day_idx),
            "preserve_existing_schedule": bool(res.config.preserve_existing_schedule),
            "weight_2wk_variance": int(res.config.weight_2wk_variance),
            "weight_weekly_split_variance": int(res.config.weight_weekly_split_variance),
            "weight_priority_boost_bonus": int(res.config.weight_priority_boost_bonus),
            "weight_30d_equity_bonus": int(res.config.weight_30d_equity_bonus),
            "weight_preferred_vehicle": int(res.config.weight_preferred_vehicle),
            "weight_vehicle_consistency": int(res.config.weight_vehicle_consistency),
            "weight_consecutive_days": int(res.config.weight_consecutive_days),
            "weight_reference_similarity": int(res.config.weight_reference_similarity),
            "weight_day_work_change": int(res.config.weight_day_work_change),
            "weight_unaffected_vehicle_change": int(res.config.weight_unaffected_vehicle_change),
        },
        "vehicle_crew_sizes": {
            v.vehicle_id: _get_vehicle_crew_size(v, result=res) for v in res.fleet
        },
        "driver_two_person_qualified": {
            d.name: _is_driver_two_person_qualified(d, result=res) for d in res.driver_profiles
        },
        "fleet": [
            {
                "vehicle_id": v.vehicle_id,
                "status": v.status,
                "shifts_per_day": int(v.shifts_per_day),
                "crew_size": _get_vehicle_crew_size(v, result=res),
                "grounded_from_day_idx": v.grounded_from_day_idx,
            }
            for v in res.fleet
        ],
        "driver_profiles": [
            {
                "name": d.name,
                "shift_type": d.shift_type,
                "status": d.status,
                "two_person_qualified": _is_driver_two_person_qualified(d, result=res),
                "avail_days_per_wk": int(d.avail_days_per_wk),
                "min_wkly": int(d.min_wkly),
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
            f"{k[0]}|{k[1]}": [str(v[0]), str(v[1])] for k, v in res.driver_lookup.items()
        },
    }


def _rebuild_assignments_and_lookups_from_grid(
    grid_lookup: Dict[Tuple[int, str, str], str],
    fleet: List[VehicleSpec],
    drivers: List[DriverProfile],
    cycle_dates: CycleDateConfig,
) -> Tuple[List[AssignmentRecord], Dict[Tuple[int, str, str], str], Dict[Tuple[str, int], Tuple[str, str]]]:
    """
    Rebuilds consistent `assignments`, `grid_lookup`, and `driver_lookup` from a `(day_idx, veh, shift)` grid,
    supporting Solo (`Crew Size = 1`), 2-Person Crew (`Crew Size = 2`), half-day `"GROUNDED"` slots,
    and `CALLED OUT: <Driver>` statuses while excluding synthetic tokens from `assignments`.
    """
    valid_drivers = {d.name for d in drivers}
    day_labels = cycle_dates.day_labels

    clean_grid: Dict[Tuple[int, str, str], str] = {}
    driver_lookup: Dict[Tuple[str, int], Tuple[str, str]] = {
        (d.name, day_idx): ("OFF", "—")
        for d in drivers
        for day_idx in range(cycle_dates.cycle_length_days)
    }
    assignments: List[AssignmentRecord] = []

    for day_idx, week_num, day_label, iso_date in day_labels:
        worked_today: set[str] = set()
        for shift in ("Morning", "Afternoon"):
            for v_spec in fleet:
                v_id = v_spec.vehicle_id
                c_size = _get_vehicle_crew_size(v_spec)
                seat_keys = [shift, f"{shift}{SEAT_2_SUFFIX}"] if c_size == 2 else [shift]

                for s_idx, s_key in enumerate(seat_keys, start=1):
                    raw_occ = str(grid_lookup.get((day_idx, v_id, s_key), "")).strip()
                    if not raw_occ and s_idx == 1:
                        raw_occ = str(grid_lookup.get((day_idx, v_id, f"{shift}{SEAT_1_SUFFIX}"), "")).strip()

                    if "+" in raw_occ and c_size == 2:
                        pair_parts = [
                            p.replace("👥", "").strip() for p in raw_occ.split("+")
                        ]
                        raw_occ = pair_parts[0] if s_idx == 1 else (pair_parts[1] if len(pair_parts) > 1 else "")

                    if not raw_occ:
                        raw_occ = OPEN_SHIFT_LABEL if v_spec.is_active_on_day(day_idx) else "GROUNDED"

                    if _is_called_out_cell(raw_occ) and v_spec.is_active_on_day(day_idx):
                        co_drv = _extract_called_out_driver(raw_occ)
                        if co_drv in valid_drivers:
                            clean_grid[(day_idx, v_id, s_key)] = _format_called_out_cell(co_drv)
                            if driver_lookup.get((co_drv, day_idx), ("OFF", "—"))[0] == "OFF":
                                driver_lookup[(co_drv, day_idx)] = (f"CALLED OUT ({shift})", v_id)
                            continue

                    seat1_grounded = (
                        c_size == 2
                        and s_idx == 2
                        and clean_grid.get((day_idx, v_id, shift)) == "GROUNDED"
                    )

                    norm_occ = (
                        normalize_driver_name(raw_occ)
                        if not is_synthetic_slot_status(raw_occ)
                        else raw_occ
                    )
                    if (
                        norm_occ in valid_drivers
                        and norm_occ not in worked_today
                        and v_spec.is_active_on_day(day_idx)
                        and not is_synthetic_slot_status(raw_occ)
                    ):
                        worked_today.add(norm_occ)
                        clean_grid[(day_idx, v_id, s_key)] = norm_occ
                        driver_lookup[(norm_occ, day_idx)] = (shift, v_id)
                        assignments.append(
                            AssignmentRecord(
                                day_idx=day_idx,
                                week_num=week_num,
                                day_label=day_label,
                                calendar_date=iso_date,
                                vehicle=v_id,
                                shift=s_key,
                                driver=norm_occ,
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

    return assignments, clean_grid, driver_lookup


def _deserialize_schedule_result(
    data: Dict[str, Any],
    fallback_fleet: Optional[List[VehicleSpec]] = None,
    fallback_drivers: Optional[List[DriverProfile]] = None,
) -> ScheduleResult:
    """Reconstructs a `ScheduleResult` from a serialized dictionary produced by `_serialize_schedule_result`."""
    cd_raw = data.get("cycle_dates") or {}
    start_str = str(cd_raw.get("week1_start", "2026-10-25"))
    try:
        start_dt = date.fromisoformat(start_str[:10])
    except Exception:
        start_dt = date(2026, 10, 25)
    cycle_dates = CycleDateConfig(
        week1_start=start_dt,
        cycle_length_days=int(cd_raw.get("cycle_length_days", 14)),
    )

    sp_raw = data.get("system_params") or {}
    system_params = SystemConstraintParams(
        max_shifts_per_driver_day=int(sp_raw.get("max_shifts_per_driver_day", 1)),
        high_availability_threshold_days=int(sp_raw.get("high_availability_threshold_days", 6)),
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
        num_search_workers=int(cfg_raw.get("num_search_workers", 8)),
        enforce_exact_weekly_targets=bool(cfg_raw.get("enforce_exact_weekly_targets", False)),
        strict_shift_type=bool(cfg_raw.get("strict_shift_type", True)),
        freeze_before_day_idx=int(cfg_raw.get("freeze_before_day_idx", 0)),
        preserve_existing_schedule=bool(cfg_raw.get("preserve_existing_schedule", True)),
        weight_2wk_variance=int(cfg_raw.get("weight_2wk_variance", 1200)),
        weight_weekly_split_variance=int(cfg_raw.get("weight_weekly_split_variance", 250)),
        weight_priority_boost_bonus=int(cfg_raw.get("weight_priority_boost_bonus", 600)),
        weight_30d_equity_bonus=int(cfg_raw.get("weight_30d_equity_bonus", 350)),
        weight_preferred_vehicle=int(cfg_raw.get("weight_preferred_vehicle", 12000)),
        weight_vehicle_consistency=int(cfg_raw.get("weight_vehicle_consistency", 400)),
        weight_consecutive_days=int(cfg_raw.get("weight_consecutive_days", 40)),
        weight_reference_similarity=int(cfg_raw.get("weight_reference_similarity", 10)),
        weight_day_work_change=int(cfg_raw.get("weight_day_work_change", 450)),
        weight_unaffected_vehicle_change=int(cfg_raw.get("weight_unaffected_vehicle_change", 1400)),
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
            )
            for v in fleet_raw
        ]
    else:
        fleet = deepcopy(fallback_fleet) if fallback_fleet else get_default_fleet()

    drv_raw = data.get("driver_profiles")
    if drv_raw:
        drivers = [
            DriverProfile(
                name=str(d["name"]),
                shift_type=str(d.get("shift_type", "Morning")),
                status=str(d.get("status", "Active")),
                avail_days_per_wk=int(d.get("avail_days_per_wk", len(d.get("available_weekdays", [0, 1, 2, 3, 4, 5, 6])))),
                min_wkly=int(d.get("min_wkly", 3)),
                max_wkly=int(d.get("max_wkly", 5)),
                target_2wk=int(d.get("target_2wk", 8)),
                target_w1=int(d.get("target_w1", 4)),
                target_w2=int(d.get("target_w2", 4)),
                preferred_vehicles=[str(x) for x in d.get("preferred_vehicles", [])],
                available_weekdays=[int(x) for x in d.get("available_weekdays", [0, 1, 2, 3, 4, 5, 6])],
                unavailable_days=[int(x) for x in d.get("unavailable_days", [])],
                require_consecutive_days=bool(d.get("require_consecutive_days", False)),
                min_weekend_days_off=int(d.get("min_weekend_days_off", 0)),
                max_consecutive_days=int(d.get("max_consecutive_days", 5)),
                priority_boost=bool(d.get("priority_boost", False)),
                previous_cycle_shifts=int(d.get("previous_cycle_shifts", 8)),
                last_30_days_shifts=int(d.get("last_30_days_shifts", 16)),
                custom_notes=str(d.get("custom_notes", "")),
            )
            for d in drv_raw
        ]
    else:
        drivers = deepcopy(fallback_drivers) if fallback_drivers else get_default_drivers()

    raw_grid_ser = data.get("grid_lookup_serialized") or {}
    parsed_grid: Dict[Tuple[int, str, str], str] = {}
    inferred_two_crew_vids: set[str] = set()
    for k_str, val in raw_grid_ser.items():
        parts = str(k_str).split("|")
        if len(parts) == 3 and parts[0].strip().lstrip("-").isdigit():
            parsed_grid[(int(parts[0]), parts[1], parts[2])] = str(val)
            if parts[2].endswith(SEAT_2_SUFFIX):
                inferred_two_crew_vids.add(parts[1])

    crew_map_data = data.get("vehicle_crew_sizes") if isinstance(data.get("vehicle_crew_sizes"), dict) else {}
    fleet_raw_map = {
        str(v.get("vehicle_id")): v for v in (data.get("fleet") or []) if isinstance(v, dict) and v.get("vehicle_id")
    }
    for v_spec in fleet:
        vid = v_spec.vehicle_id
        raw_v_dict = fleet_raw_map.get(vid, {})
        c_val = raw_v_dict.get("crew_size", crew_map_data.get(vid, 2 if vid in inferred_two_crew_vids else _get_vehicle_crew_size(vid)))
        _set_vehicle_crew_size_attr(v_spec, _normalize_crew_size(c_val))

    qual_map_data = data.get("driver_two_person_qualified") if isinstance(data.get("driver_two_person_qualified"), dict) else {}
    drv_raw_map = {
        str(d.get("name")): d for d in (data.get("driver_profiles") or []) if isinstance(d, dict) and d.get("name")
    }
    for d_prof in drivers:
        raw_d_dict = drv_raw_map.get(d_prof.name, {})
        q_val = raw_d_dict.get("two_person_qualified", qual_map_data.get(d_prof.name, _is_driver_two_person_qualified(d_prof.name)))
        _set_driver_qualified_attr(d_prof, bool(q_val))

    assignments, clean_grid, driver_lookup = _rebuild_assignments_and_lookups_from_grid(
        parsed_grid, fleet, drivers, cycle_dates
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
        except Exception:
            pass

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
            return datetime.strptime(f"{mon_str} {day_num:02d} {yr_num}", "%b %d %Y").date()
        except Exception:
            pass

    if saved_at:
        iso_saved = re.search(r"(\d{4}-\d{2}-\d{2})", saved_at)
        if iso_saved:
            try:
                dt = date.fromisoformat(iso_saved.group(1))
                approx_start = dt - timedelta(days=13)
                days_since_sunday = (approx_start.weekday() + 1) % 7
                return approx_start - timedelta(days=days_since_sunday)
            except Exception:
                pass

    return date(2026, 10, 11)


def _reconstruct_schedule_from_history_record(
    rec: HistoricalCycleRecord,
    ext_snapshots: Dict[str, Dict[str, Any]],
    base_fleet: List[VehicleSpec],
    base_drivers: List[DriverProfile],
    base_sys_params: SystemConstraintParams,
    base_config: SolverConfig,
) -> ScheduleResult:
    """Reconstructs a complete, viewable `ScheduleResult` from any `HistoricalCycleRecord`."""
    if rec.record_id in ext_snapshots:
        snap = deepcopy(ext_snapshots[rec.record_id])
        if rec.grid_lookup_serialized:
            snap["grid_lookup_serialized"] = dict(rec.grid_lookup_serialized)
        res = _deserialize_schedule_result(snap, fallback_fleet=base_fleet, fallback_drivers=base_drivers)
        for d in res.driver_profiles:
            if d.name in rec.driver_targets:
                d.target_2wk = int(rec.driver_targets[d.name])
                d.target_w1 = (d.target_2wk + 1) // 2
                d.target_w2 = d.target_2wk // 2
        return res

    start_dt = _parse_start_date_from_cycle_label(rec.cycle_label, rec.saved_at)
    cd = CycleDateConfig(week1_start=start_dt, cycle_length_days=14)

    drivers_cloned: List[DriverProfile] = []
    for d in base_drivers:
        d_copy = deepcopy(d)
        t_2wk = int(rec.driver_targets.get(d.name, d.target_2wk))
        d_copy.target_2wk = t_2wk
        d_copy.target_w1 = (t_2wk + 1) // 2
        d_copy.target_w2 = t_2wk // 2
        d_copy.previous_cycle_shifts = int(rec.driver_shift_counts.get(d.name, d.previous_cycle_shifts))
        drivers_cloned.append(d_copy)

    if rec.grid_lookup_serialized:
        parsed_grid: Dict[Tuple[int, str, str], str] = {}
        hist_two_crew_vids: set[str] = set()
        for k_str, val in rec.grid_lookup_serialized.items():
            parts = str(k_str).split("|")
            if len(parts) == 3 and parts[0].strip().lstrip("-").isdigit():
                parsed_grid[(int(parts[0]), parts[1], parts[2])] = str(val)
                if parts[2].endswith(SEAT_2_SUFFIX):
                    hist_two_crew_vids.add(parts[1])

        inferred_fleet: List[VehicleSpec] = []
        for v_base in base_fleet:
            vid = v_base.vehicle_id
            hist_c_size = 2 if vid in hist_two_crew_vids else _get_vehicle_crew_size(v_base)
            active_days = [
                t
                for t in range(cd.cycle_length_days)
                for s in ("Morning", "Afternoon")
                if parsed_grid.get((t, vid, s), "GROUNDED") not in ("GROUNDED", "—", "")
            ]
            if not active_days:
                inferred_fleet.append(
                    _set_vehicle_crew_size_attr(
                        VehicleSpec(vehicle_id=vid, status="Grounded", shifts_per_day=v_base.shifts_per_day, grounded_from_day_idx=None),
                        hist_c_size,
                    )
                )
            else:
                max_act_day = max(active_days)
                if max_act_day < cd.cycle_length_days - 1:
                    inferred_fleet.append(
                        _set_vehicle_crew_size_attr(
                            VehicleSpec(
                                vehicle_id=vid,
                                status="Grounded",
                                shifts_per_day=v_base.shifts_per_day,
                                grounded_from_day_idx=max_act_day + 1,
                            ),
                            hist_c_size,
                        )
                    )
                else:
                    inferred_fleet.append(
                        _set_vehicle_crew_size_attr(
                            VehicleSpec(vehicle_id=vid, status="Active", shifts_per_day=v_base.shifts_per_day, grounded_from_day_idx=None),
                            hist_c_size,
                        )
                    )

        assignments, clean_grid, driver_lookup = _rebuild_assignments_and_lookups_from_grid(
            parsed_grid, inferred_fleet, drivers_cloned, cd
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

    baseline_res = build_control_panel_baseline_result(
        deepcopy(base_fleet),
        drivers_cloned,
        deepcopy(base_sys_params),
        cd,
        deepcopy(base_config),
    )
    grid_mut = dict(baseline_res.grid_lookup)
    for drv_name, target_worked in (rec.driver_shift_counts or {}).items():
        norm_name = normalize_driver_name(drv_name)
        worked_slots = [
            slot for slot, occ in sorted(grid_mut.items()) if occ == norm_name
        ]
        while len(worked_slots) > int(target_worked) and worked_slots:
            slot_to_open = worked_slots.pop()
            grid_mut[slot_to_open] = OPEN_SHIFT_LABEL

    assignments, clean_grid, driver_lookup = _rebuild_assignments_and_lookups_from_grid(
        grid_mut, baseline_res.fleet, drivers_cloned, cd
    )
    return ScheduleResult(
        status=f"ARCHIVED ({rec.cycle_label})",
        objective_value=0.0,
        solve_time_seconds=0.0,
        fleet=baseline_res.fleet,
        system_params=baseline_res.system_params,
        cycle_dates=cd,
        driver_profiles=drivers_cloned,
        assignments=assignments,
        grid_lookup=clean_grid,
        driver_lookup=driver_lookup,
        config=baseline_res.config,
    )
