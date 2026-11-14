from __future__ import annotations
import asyncio
import copy
from copy import deepcopy
import datetime as dt
from datetime import date, datetime, timedelta
import logging
from typing import Any, Dict, List, Optional, Tuple
import streamlit as st
from sqlalchemy import and_, delete, select, update

logger = logging.getLogger(__name__)
from src.auth import (
    DEFAULT_DESIGNATED_MANAGER_EMAILS,
    DEFAULT_MANAGER_PIN,
    _get_manager_auth_config,
)
from src.database import (
    ARCHIVE_SNAPSHOTS_META_ID,
    ActiveScheduleMetadataORM,
    AssignmentRecordORM,
    CycleDateConfigORM,
    DriverProfileORM,
    SystemConstraintParamsORM,
    VehicleGroundedDayORM,
    VehicleSpecORM,
    get_db_session,
    init_db,
)
from src.default_data import (
    ALL_VEHICLES,
    build_control_panel_baseline_result,
    get_default_drivers,
    get_default_fleet,
)
from src.history_store import (
    apply_historical_priority_boosts,
    archive_current_schedule,
    archive_current_schedule_sync,
    load_persistent_app_state_sync,
    load_schedule_history,
    load_schedule_history_sync,
    run_async,
    save_persistent_app_state_sync,
)
from src.models import (
    DRIVER_EMAILS,
    SEAT_2_SUFFIX,
    AssignmentRecord,
    CycleDateConfig,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
    _get_vehicle_crew_size,
    _is_driver_two_person_qualified,
    _normalize_crew_size,
    _set_driver_qualified_attr,
    _set_vehicle_crew_size_attr,
    is_synthetic_slot_status,
)
from src.serialization import (
    _deserialize_schedule_result,
    _rebuild_assignments_and_lookups_from_grid,
    _reconstruct_schedule_from_history_record,
    _serialize_schedule_result,
)
from src.state_persistence import (
    _load_extended_state_from_db,
    _load_json_meta_row,
    _persist_and_sync_state,
    _save_archive_snapshot_to_db,
    _save_draft_bundle_to_db,
    _save_email_settings_and_log_to_db,
    _save_json_meta_row,
    _save_stacked_blocks_to_db,
)
from src.swap_routes import _execute_list_swaps


def _resolve_grounded_from_day_idx(
    new_status: str,
    old_vehicle: VehicleSpec,
    freeze_cutoff: int,
    prev_result: Optional[ScheduleResult],
) -> Optional[int]:
    """
    Determines `grounded_from_day_idx` when updating a vehicle's status:
    - If Active -> None.
    - If Grounded and `freeze_cutoff > 0`, checks whether the vehicle was worked in `0 .. freeze_cutoff - 1`
      (across both Seat 1 and Seat 2); if so, sets `grounded_from_day_idx = freeze_cutoff` so past days
      stay locked and active.
    """
    if new_status.strip().lower() == "active":
        return None
    if freeze_cutoff > 0:
        if old_vehicle.is_active:
            return freeze_cutoff
        if old_vehicle.grounded_from_day_idx is not None:
            return old_vehicle.grounded_from_day_idx
        if prev_result is not None:
            had_prior_work = any(
                prev_result.grid_lookup.get((t, old_vehicle.vehicle_id, s), "GROUNDED")
                not in ("GROUNDED", "UNASSIGNED", "UNASSIGNED (Click Solve)", "OPEN (Unfilled)", "—")
                for t in range(freeze_cutoff)
                for s in (
                    "Morning",
                    f"Morning{SEAT_2_SUFFIX}",
                    "Afternoon",
                    f"Afternoon{SEAT_2_SUFFIX}",
                )
            )
            if had_prior_work:
                return freeze_cutoff
    return None


def _refresh_session_cache_from_db() -> None:
    """Reloads `st.session_state` read-cache directly from the authoritative PostgreSQL database."""
    draft_data, stacked_list, archive_map, email_bundle = run_async(_load_extended_state_from_db())
    st.session_state.draft_payload = draft_data
    st.session_state.stacked_blocks_raw = stacked_list
    st.session_state.archive_snapshots_map = archive_map

    if isinstance(email_bundle.get("custom_driver_emails"), dict):
        st.session_state.custom_driver_emails = dict(email_bundle["custom_driver_emails"])
    elif "custom_driver_emails" not in st.session_state:
        st.session_state.custom_driver_emails = dict(DRIVER_EMAILS)
    if isinstance(email_bundle.get("smtp_config"), dict):
        st.session_state.persisted_smtp_config = {
            str(k): v
            for k, v in email_bundle["smtp_config"].items()
            if str(k).strip().lower() not in ("password", "smtp_password")
        }
    if isinstance(email_bundle.get("email_dispatch_log"), list) and "email_dispatch_log" not in st.session_state:
        st.session_state.email_dispatch_log = list(email_bundle["email_dispatch_log"])

    if isinstance(email_bundle.get("vehicle_crew_sizes"), dict):
        st.session_state.vehicle_crew_sizes = {
            str(k): _normalize_crew_size(v) for k, v in email_bundle["vehicle_crew_sizes"].items()
        }
    elif "vehicle_crew_sizes" not in st.session_state:
        st.session_state.vehicle_crew_sizes = {v_id: 1 for v_id in ALL_VEHICLES}

    if isinstance(email_bundle.get("driver_two_person_qualified"), dict):
        st.session_state.driver_two_person_qualified = {
            str(k): bool(v) for k, v in email_bundle["driver_two_person_qualified"].items()
        }
    elif "driver_two_person_qualified" not in st.session_state:
        st.session_state.driver_two_person_qualified = {}

    try:
        loaded = load_persistent_app_state_sync()
    except Exception as exc:
        logger.error("Failed to reload persistent app state in _refresh_session_cache_from_db: %s", exc)
        loaded = None
    if loaded is not None:
        fleet, drivers, sys_params, cyc_dates, cfg, sched_res = loaded
        c_map = st.session_state.get("vehicle_crew_sizes", {})
        q_map = st.session_state.get("driver_two_person_qualified", {})

        raw_p_grid = email_bundle.get("__primary_grid_serialized__")
        merged_grid = dict(sched_res.grid_lookup)
        if isinstance(raw_p_grid, dict):
            for k_str, val in raw_p_grid.items():
                parts = str(k_str).split("|")
                if len(parts) == 3 and parts[0].strip().lstrip("-").isdigit():
                    t_i, v_i, s_i = int(parts[0]), parts[1], parts[2]
                    merged_grid[(t_i, v_i, s_i)] = str(val)
                    if s_i.endswith(SEAT_2_SUFFIX) and c_map.get(v_i, 1) < 2:
                        c_map[v_i] = 2

        for v_spec in fleet:
            _set_vehicle_crew_size_attr(v_spec, c_map.get(v_spec.vehicle_id, 1))
        for v_spec in sched_res.fleet:
            _set_vehicle_crew_size_attr(v_spec, c_map.get(v_spec.vehicle_id, 1))
        for d_prof in drivers:
            _set_driver_qualified_attr(d_prof, q_map.get(d_prof.name, False))
        for d_prof in sched_res.driver_profiles:
            _set_driver_qualified_attr(d_prof, q_map.get(d_prof.name, False))

        assignments, clean_grid, driver_lookup = _rebuild_assignments_and_lookups_from_grid(
            merged_grid, sched_res.fleet, sched_res.driver_profiles, cyc_dates
        )
        sched_res.assignments = assignments
        sched_res.grid_lookup = clean_grid
        sched_res.driver_lookup = driver_lookup

        st.session_state.fleet = fleet
        st.session_state.drivers = drivers
        st.session_state.system_params = sys_params
        st.session_state.cycle_dates = cyc_dates
        st.session_state.config = cfg
        st.session_state.schedule_result = sched_res

    st.session_state.history_records = load_schedule_history_sync()
    st.session_state.swap_requests = run_async(_execute_list_swaps())


def _get_published_schedule_blocks() -> List[Tuple[str, str, ScheduleResult, bool]]:
    """
    Returns all currently published 2-week schedule blocks visible to drivers, sorted chronologically:
    Each item is `(block_id_week_of, block_label, ScheduleResult, is_primary)`.
    """
    primary_res: ScheduleResult = st.session_state.schedule_result
    primary_id = primary_res.cycle_dates.week1_start.isoformat()
    primary_lbl = f"Cycle: {primary_res.cycle_dates.window_summary}"

    blocks_by_id: Dict[str, Tuple[str, str, ScheduleResult, bool]] = {
        primary_id: (primary_id, primary_lbl, primary_res, True)
    }

    for raw_b in st.session_state.get("stacked_blocks_raw", []):
        try:
            b_res = _deserialize_schedule_result(
                raw_b,
                fallback_fleet=st.session_state.fleet,
                fallback_drivers=st.session_state.drivers,
            )
            b_id = b_res.cycle_dates.week1_start.isoformat()
            if b_id == primary_id:
                continue
            b_lbl = str(raw_b.get("block_label") or f"Cycle: {b_res.cycle_dates.window_summary}")
            blocks_by_id[b_id] = (b_id, b_lbl, b_res, False)
        except Exception:
            continue

    sorted_blocks = sorted(blocks_by_id.values(), key=lambda x: x[2].cycle_dates.week1_start)
    return sorted_blocks


def _shift_schedule_result_to_start_date(
    res: ScheduleResult,
    new_week1_start: date,
) -> ScheduleResult:
    """Returns a copy of `res` with its 14-day window shifted to `new_week1_start`."""
    shifted = deepcopy(res)
    new_cd = CycleDateConfig(
        week1_start=new_week1_start,
        cycle_length_days=int(res.cycle_dates.cycle_length_days),
    )
    shifted.cycle_dates = new_cd
    assignments, clean_grid, driver_lookup = _rebuild_assignments_and_lookups_from_grid(
        shifted.grid_lookup,
        shifted.fleet,
        shifted.driver_profiles,
        new_cd,
    )
    shifted.assignments = assignments
    shifted.grid_lookup = clean_grid
    shifted.driver_lookup = driver_lookup
    return shifted


def _add_or_update_stacked_schedule_block(
    new_block_res: ScheduleResult,
    block_label: str = "",
    notes: str = "",
    overwrite_same_date: bool = False,
) -> ScheduleResult:
    """
    Stacks a 2-week `ScheduleResult` block on top of the current schedule so multiple
    2-week blocks are concurrently visible and available for driver swap requests.
    """
    published = _get_published_schedule_blocks()
    existing_starts = {b[2].cycle_dates.week1_start for b in published}
    latest_start = max(existing_starts) if existing_starts else st.session_state.schedule_result.cycle_dates.week1_start

    target_block = deepcopy(new_block_res)
    if (not overwrite_same_date) and (target_block.cycle_dates.week1_start in existing_starts):
        next_start = latest_start + timedelta(days=14)
        target_block = _shift_schedule_result_to_start_date(target_block, next_start)

    new_id = target_block.cycle_dates.week1_start.isoformat()
    primary_id = st.session_state.schedule_result.cycle_dates.week1_start.isoformat()
    lbl = f"Cycle: {target_block.cycle_dates.window_summary}"
    if block_label.strip() and target_block.cycle_dates.window_summary in block_label:
        lbl = block_label.strip()

    if new_id == primary_id and overwrite_same_date:
        _activate_schedule_result_as_primary(
            target_block,
            archive_outgoing=False,
            outgoing_label="",
        )
        return target_block

    current_raw: List[Dict[str, Any]] = list(st.session_state.get("stacked_blocks_raw", []))
    serialized_new = _serialize_schedule_result(target_block, block_label=lbl, notes=notes)

    replaced = False
    for idx, existing in enumerate(current_raw):
        ex_id = str(existing.get("block_id") or (existing.get("cycle_dates") or {}).get("week1_start", ""))
        if ex_id == new_id:
            current_raw[idx] = serialized_new
            replaced = True
            break
    if not replaced:
        current_raw.append(serialized_new)

    current_raw.sort(key=lambda b: str((b.get("cycle_dates") or {}).get("week1_start", "")))
    st.session_state.stacked_blocks_raw = current_raw
    run_async(_save_stacked_blocks_to_db(current_raw))
    _refresh_session_cache_from_db()
    return target_block


def _remove_stacked_schedule_block(block_id_week_of: str) -> None:
    """Removes a stacked 2-week schedule block from the published multi-block store."""
    current_raw: List[Dict[str, Any]] = [
        b
        for b in st.session_state.get("stacked_blocks_raw", [])
        if str(b.get("block_id") or (b.get("cycle_dates") or {}).get("week1_start", "")) != block_id_week_of
    ]
    run_async(_save_stacked_blocks_to_db(current_raw))
    _refresh_session_cache_from_db()


def _activate_schedule_result_as_primary(
    target_res: ScheduleResult,
    archive_outgoing: bool = True,
    outgoing_label: str = "",
    outgoing_notes: str = "Auto-archived when activating a new primary schedule",
    remove_from_stacked_if_present: bool = True,
) -> None:
    """
    Sets `target_res` (from a Past Schedule, a Draft Sandbox schedule, or a Stacked Block)
    as the live Primary Active Schedule in PostgreSQL (`id=1` and `assignment_records`).
    """
    outgoing_res: Optional[ScheduleResult] = st.session_state.get("schedule_result")
    if archive_outgoing and outgoing_res is not None:
        lbl = outgoing_label.strip() or f"Cycle: {outgoing_res.cycle_dates.window_summary}"
        rec = archive_current_schedule_sync(
            outgoing_res,
            cycle_label=lbl,
            notes=outgoing_notes,
            overwrite_matching_label=True,
        )
        run_async(_save_archive_snapshot_to_db(rec.record_id, outgoing_res, lbl, outgoing_notes))

    c_map_act = {v.vehicle_id: _get_vehicle_crew_size(v, result=target_res) for v in target_res.fleet}
    q_map_act = {d.name: _is_driver_two_person_qualified(d, result=target_res) for d in target_res.driver_profiles}
    st.session_state["vehicle_crew_sizes"] = c_map_act
    st.session_state["driver_two_person_qualified"] = q_map_act
    run_async(
        _save_email_settings_and_log_to_db(
            vehicle_crew_sizes=c_map_act,
            driver_two_person_qualified=q_map_act,
        )
    )

    save_persistent_app_state_sync(
        fleet=target_res.fleet,
        drivers=target_res.driver_profiles,
        system_params=target_res.system_params,
        cycle_dates=target_res.cycle_dates,
        config=target_res.config,
        schedule_result=target_res,
    )

    async def _ensure_seat2_persisted_in_primary_db() -> None:
        valid_driver_names = {
            d.name.strip()
            for d in target_res.driver_profiles
            if d.name and d.name.strip()
        }
        async with get_db_session() as session:
            await session.execute(delete(AssignmentRecordORM))
            await session.flush()
            seen_sk: set[Tuple[int, str, str]] = set()
            for a_rec in target_res.assignments:
                drv_clean = str(a_rec.driver or "").strip()
                if drv_clean not in valid_driver_names or is_synthetic_slot_status(drv_clean):
                    continue
                sk = (int(a_rec.day_idx), a_rec.vehicle, a_rec.shift)
                if sk not in seen_sk:
                    seen_sk.add(sk)
                    session.add(AssignmentRecordORM.from_domain(a_rec))
            grid_ser = {f"{k[0]}|{k[1]}|{k[2]}": v for k, v in target_res.grid_lookup.items()}
            drv_ser = {f"{k[0]}|{k[1]}": [v[0], v[1]] for k, v in target_res.driver_lookup.items()}
            await session.execute(
                update(ActiveScheduleMetadataORM)
                .where(ActiveScheduleMetadataORM.id == 1)
                .values(
                    status=target_res.status,
                    objective_value=float(target_res.objective_value),
                    solve_time_seconds=float(target_res.solve_time_seconds),
                    grid_lookup_serialized=grid_ser,
                    driver_lookup_serialized=drv_ser,
                    saved_at=datetime.now(),
                )
            )
            await session.commit()

    run_async(_ensure_seat2_persisted_in_primary_db())

    if remove_from_stacked_if_present:
        target_week_of = target_res.cycle_dates.week1_start.isoformat()
        remaining_stacked = [
            b
            for b in st.session_state.get("stacked_blocks_raw", [])
            if str(b.get("block_id") or (b.get("cycle_dates") or {}).get("week1_start", "")) != target_week_of
        ]
        if len(remaining_stacked) != len(st.session_state.get("stacked_blocks_raw", [])):
            run_async(_save_stacked_blocks_to_db(remaining_stacked))

    _refresh_session_cache_from_db()


def _apply_imported_excel_schedule(
    imported_res: ScheduleResult,
    also_archive_and_sync_history: bool,
    archive_label: str,
    archive_notes: str,
) -> None:
    """
    Executes SQL `UPDATE` statements in PostgreSQL to apply an imported `.xlsx` schedule
    (call-outs, shift pickups, vehicle grounding, cycle dates, and driver targets).
    """
    for v_spec in imported_res.fleet:
        _set_vehicle_crew_size_attr(v_spec, _get_vehicle_crew_size(v_spec.vehicle_id))
    for d_prof in imported_res.driver_profiles:
        _set_driver_qualified_attr(d_prof, _is_driver_two_person_qualified(d_prof.name))
    imp_assigns, imp_grid, imp_drv_lk = _rebuild_assignments_and_lookups_from_grid(
        imported_res.grid_lookup,
        imported_res.fleet,
        imported_res.driver_profiles,
        imported_res.cycle_dates,
    )
    imported_res.assignments = imp_assigns
    imported_res.grid_lookup = imp_grid
    imported_res.driver_lookup = imp_drv_lk

    async def _execute_excel_import_sql() -> None:
        await init_db()
        async with get_db_session() as session:
            await session.execute(
                update(CycleDateConfigORM)
                .where(CycleDateConfigORM.id == 1)
                .values(
                    week1_start=imported_res.cycle_dates.week1_start,
                    cycle_length_days=int(imported_res.cycle_dates.cycle_length_days),
                    updated_at=datetime.now(),
                )
            )

            valid_vehicle_ids = {v.vehicle_id for v in imported_res.fleet}
            for idx, v_spec in enumerate(imported_res.fleet):
                await session.execute(
                    update(VehicleSpecORM)
                    .where(VehicleSpecORM.vehicle_id == v_spec.vehicle_id)
                    .values(
                        status=v_spec.status,
                        shifts_per_day=int(v_spec.shifts_per_day),
                        display_order=idx,
                    )
                )
                if v_spec.grounded_from_day_idx is None:
                    await session.execute(
                        delete(VehicleGroundedDayORM).where(
                            VehicleGroundedDayORM.vehicle_id == v_spec.vehicle_id
                        )
                    )
                else:
                    g_upd = await session.execute(
                        update(VehicleGroundedDayORM)
                        .where(VehicleGroundedDayORM.vehicle_id == v_spec.vehicle_id)
                        .values(grounded_from_day_idx=int(v_spec.grounded_from_day_idx))
                    )
                    if g_upd.rowcount == 0:
                        session.add(
                            VehicleGroundedDayORM(
                                vehicle_id=v_spec.vehicle_id,
                                grounded_from_day_idx=int(v_spec.grounded_from_day_idx),
                            )
                        )

            drivers_to_persist = list(imported_res.driver_profiles)
            if also_archive_and_sync_history:
                rec = await archive_current_schedule(
                    imported_res,
                    cycle_label=archive_label,
                    notes=archive_notes,
                    overwrite_matching_label=True,
                    session=session,
                )
                all_recs = await load_schedule_history(session=session)
                sp_orm = await session.get(SystemConstraintParamsORM, 1)
                fair_share_bench = (
                    int(sp_orm.fair_share_target_avg)
                    if sp_orm is not None
                    else int(imported_res.system_params.fair_share_target_avg)
                )
                drivers_to_persist = apply_historical_priority_boosts(
                    drivers_to_persist,
                    rec,
                    fair_share_benchmark=fair_share_bench,
                    boost_shift_bonus=1,
                    all_records=all_recs,
                )

                wrapper = await _load_json_meta_row(session, ARCHIVE_SNAPSHOTS_META_ID)
                snaps = dict(wrapper.get("snapshots", {})) if isinstance(wrapper, dict) else {}
                snaps[rec.record_id] = _serialize_schedule_result(
                    imported_res, block_label=archive_label, notes=archive_notes
                )
                await _save_json_meta_row(
                    session,
                    ARCHIVE_SNAPSHOTS_META_ID,
                    status_label=f"ARCHIVE_SNAPSHOTS ({len(snaps)})",
                    payload={"snapshots": snaps},
                )

            valid_driver_names = {d.name for d in drivers_to_persist}
            for d_prof in drivers_to_persist:
                await session.execute(
                    update(DriverProfileORM)
                    .where(DriverProfileORM.name == d_prof.name)
                    .values(
                        min_wkly=int(d_prof.min_wkly),
                        max_wkly=int(d_prof.max_wkly),
                        target_2wk=int(d_prof.target_2wk),
                        target_w1=int(d_prof.target_w1),
                        target_w2=int(d_prof.target_w2),
                        priority_boost=bool(d_prof.priority_boost),
                        previous_cycle_shifts=int(d_prof.previous_cycle_shifts),
                        last_30_days_shifts=int(d_prof.last_30_days_shifts),
                    )
                )

            existing_rows = (
                await session.execute(select(AssignmentRecordORM))
            ).scalars().all()
            existing_by_slot: Dict[Tuple[int, str, str], AssignmentRecordORM] = {
                (int(r.day_idx), r.vehicle, r.shift): r for r in existing_rows
            }

            imported_by_slot: Dict[Tuple[int, str, str], AssignmentRecord] = {}
            for a_rec in imported_res.assignments:
                slot = (int(a_rec.day_idx), a_rec.vehicle, a_rec.shift)
                if (
                    a_rec.vehicle in valid_vehicle_ids
                    and a_rec.driver in valid_driver_names
                    and not is_synthetic_slot_status(a_rec.driver)
                    and slot not in imported_by_slot
                ):
                    imported_by_slot[slot] = a_rec

            for slot, old_orm in existing_by_slot.items():
                if slot not in imported_by_slot:
                    await session.delete(old_orm)

            for slot, a_rec in imported_by_slot.items():
                if slot in existing_by_slot:
                    await session.execute(
                        update(AssignmentRecordORM)
                        .where(
                            and_(
                                AssignmentRecordORM.day_idx == slot[0],
                                AssignmentRecordORM.vehicle == slot[1],
                                AssignmentRecordORM.shift == slot[2],
                            )
                        )
                        .values(
                            week_num=int(a_rec.week_num),
                            day_label=a_rec.day_label,
                            calendar_date=a_rec.calendar_date,
                            driver=a_rec.driver,
                        )
                    )
                else:
                    session.add(AssignmentRecordORM.from_domain(a_rec))

            grid_serialized = {
                f"{k[0]}|{k[1]}|{k[2]}": v
                for k, v in imported_res.grid_lookup.items()
            }
            driver_serialized = {
                f"{k[0]}|{k[1]}": [v[0], v[1]]
                for k, v in imported_res.driver_lookup.items()
            }
            meta_upd = await session.execute(
                update(ActiveScheduleMetadataORM)
                .where(ActiveScheduleMetadataORM.id == 1)
                .values(
                    status=imported_res.status,
                    objective_value=float(imported_res.objective_value),
                    solve_time_seconds=float(imported_res.solve_time_seconds),
                    grid_lookup_serialized=grid_serialized,
                    driver_lookup_serialized=driver_serialized,
                    saved_at=datetime.now(),
                )
            )
            if meta_upd.rowcount == 0:
                session.add(
                    ActiveScheduleMetadataORM(
                        id=1,
                        status=imported_res.status,
                        objective_value=float(imported_res.objective_value),
                        solve_time_seconds=float(imported_res.solve_time_seconds),
                        grid_lookup_serialized=grid_serialized,
                        driver_lookup_serialized=driver_serialized,
                        saved_at=datetime.now(),
                    )
                )

            await session.commit()

    run_async(_execute_excel_import_sql())
    _refresh_session_cache_from_db()


def _init_session_state() -> None:
    if "authenticated_manager_email" not in st.session_state:
        st.session_state.authenticated_manager_email = None
    resolved_emails, resolved_pin = _get_manager_auth_config()
    st.session_state.designated_manager_emails = list(resolved_emails)
    st.session_state.manager_access_pin = resolved_pin

    if not st.session_state.get("initialized_from_disk"):
        try:
            loaded = load_persistent_app_state_sync()
        except Exception as exc:
            logger.error(
                "Database read/connection error during _init_session_state; "
                "skipping save_persistent_app_state_sync and using in-memory fallback: %s",
                exc,
            )
            default_fleet = get_default_fleet()
            default_drivers = get_default_drivers()
            default_sys_params = SystemConstraintParams()
            default_cyc_dates = CycleDateConfig()
            default_cfg = SolverConfig()
            default_sched_res = build_control_panel_baseline_result(
                default_fleet,
                default_drivers,
                default_sys_params,
                default_cyc_dates,
                default_cfg,
            )
            if "fleet" not in st.session_state:
                st.session_state.fleet = default_fleet
            if "drivers" not in st.session_state:
                st.session_state.drivers = default_drivers
            if "system_params" not in st.session_state:
                st.session_state.system_params = default_sys_params
            if "cycle_dates" not in st.session_state:
                st.session_state.cycle_dates = default_cyc_dates
            if "config" not in st.session_state:
                st.session_state.config = default_cfg
            if "schedule_result" not in st.session_state:
                st.session_state.schedule_result = default_sched_res
            if "draft_payload" not in st.session_state:
                st.session_state.draft_payload = None
            if "stacked_blocks_raw" not in st.session_state:
                st.session_state.stacked_blocks_raw = []
            if "archive_snapshots_map" not in st.session_state:
                st.session_state.archive_snapshots_map = {}
            if "custom_driver_emails" not in st.session_state:
                st.session_state.custom_driver_emails = dict(DRIVER_EMAILS)
            if "vehicle_crew_sizes" not in st.session_state:
                st.session_state.vehicle_crew_sizes = {v_id: 1 for v_id in ALL_VEHICLES}
            if "driver_two_person_qualified" not in st.session_state:
                st.session_state.driver_two_person_qualified = {}
            if "history_records" not in st.session_state:
                st.session_state.history_records = []
            if "swap_requests" not in st.session_state:
                st.session_state.swap_requests = []
            st.session_state.db_read_error = True
            st.session_state.initialized_from_disk = False
            return

        st.session_state.db_read_error = False
        if loaded is None:
            default_fleet = get_default_fleet()
            default_drivers = get_default_drivers()
            default_sys_params = SystemConstraintParams()
            default_cyc_dates = CycleDateConfig()
            default_cfg = SolverConfig()
            default_sched_res = build_control_panel_baseline_result(
                default_fleet,
                default_drivers,
                default_sys_params,
                default_cyc_dates,
                default_cfg,
            )
            save_persistent_app_state_sync(
                default_fleet,
                default_drivers,
                default_sys_params,
                default_cyc_dates,
                default_cfg,
                default_sched_res,
            )
        _refresh_session_cache_from_db()
        st.session_state.initialized_from_disk = True
