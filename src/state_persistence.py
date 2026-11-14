from __future__ import annotations
import asyncio
import datetime as dt
from datetime import datetime
import json
from typing import Any, Dict, List, Optional, Tuple
import streamlit as st
from sqlalchemy import and_, delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from src.database import (
    ARCHIVE_SNAPSHOT_META_ID,
    ARCHIVE_SNAPSHOTS_META_ID,
    DRAFT_SANDBOX_META_ID,
    EMAIL_SETTINGS_META_ID,
    PAYLOAD_JSON_KEY,
    PRIMARY_ACTIVE_META_ID,
    STACKED_BLOCKS_META_ID,
    ActiveScheduleMetadataORM,
    AssignmentRecordORM,
    CycleDateConfigORM,
    DriverAvailableWeekdayORM,
    DriverPreferredVehicleORM,
    DriverProfileORM,
    DriverUnavailableDayORM,
    SolverConfigORM,
    SystemConstraintParamsORM,
    VehicleGroundedDayORM,
    VehicleSpecORM,
    get_db_session,
    init_db,
)
from src.email_service import _get_driver_email_map
from src.history_store import run_async
from src.models import (
    ALL_VEHICLES,
    OPEN_SHIFT_LABEL,
    SEAT_2_SUFFIX,
    CycleDateConfig,
    DriverProfile,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
    _get_driver_two_person_qualified_map,
    _get_vehicle_crew_size,
    _get_vehicle_crew_size_map,
    _is_driver_two_person_qualified,
    _normalize_crew_size,
)
from src.serialization import _deserialize_schedule_result, _serialize_schedule_result
from src.solver import FleetScheduleSolver

async def _load_json_meta_row(session: AsyncSession, row_id: int) -> Optional[Dict[str, Any]]:
    """Loads a JSON payload stored inside `ActiveScheduleMetadataORM(id=row_id)`."""
    meta_orm = await session.get(ActiveScheduleMetadataORM, row_id)
    if meta_orm is None or not meta_orm.grid_lookup_serialized:
        return None
    raw_dict = dict(meta_orm.grid_lookup_serialized)
    if PAYLOAD_JSON_KEY in raw_dict:
        try:
            return json.loads(raw_dict[PAYLOAD_JSON_KEY])
        except Exception:
            return None
    return raw_dict

async def _save_json_meta_row(
    session: AsyncSession,
    row_id: int,
    status_label: str,
    payload: Dict[str, Any],
) -> None:
    """Persists a JSON payload into `ActiveScheduleMetadataORM(id=row_id)` via SQL upsert."""
    encoded = {PAYLOAD_JSON_KEY: json.dumps(payload)}
    existing = await session.get(ActiveScheduleMetadataORM, row_id)
    if existing is not None:
        await session.execute(
            update(ActiveScheduleMetadataORM)
            .where(ActiveScheduleMetadataORM.id == row_id)
            .values(
                status=status_label[:120],
                objective_value=0.0,
                solve_time_seconds=0.0,
                grid_lookup_serialized=encoded,
                driver_lookup_serialized={},
                saved_at=datetime.now(),
            )
        )
    else:
        session.add(
            ActiveScheduleMetadataORM(
                id=row_id,
                status=status_label[:120],
                objective_value=0.0,
                solve_time_seconds=0.0,
                grid_lookup_serialized=encoded,
                driver_lookup_serialized={},
                saved_at=datetime.now(),
            )
        )

async def _load_extended_state_from_db() -> Tuple[
    Optional[Dict[str, Any]],
    List[Dict[str, Any]],
    Dict[str, Dict[str, Any]],
    Dict[str, Any],
]:
    """Loads `(draft_payload, stacked_blocks_list, archive_snapshots_map, email_meta_bundle)` from PostgreSQL."""
    await init_db()
    async with get_db_session() as session:
        draft_data = await _load_json_meta_row(session, DRAFT_SANDBOX_META_ID)
        stacked_wrapper = await _load_json_meta_row(session, STACKED_BLOCKS_META_ID)
        archive_wrapper = await _load_json_meta_row(session, ARCHIVE_SNAPSHOTS_META_ID)
        email_wrapper = await _load_json_meta_row(session, EMAIL_SETTINGS_META_ID)

        primary_meta = await session.get(ActiveScheduleMetadataORM, 1)
        if primary_meta is None and PRIMARY_ACTIVE_META_ID != 1:
            primary_meta = await session.get(ActiveScheduleMetadataORM, PRIMARY_ACTIVE_META_ID)

        a_rows = (
            await session.execute(
                select(AssignmentRecordORM).order_by(
                    AssignmentRecordORM.day_idx,
                    AssignmentRecordORM.vehicle,
                    AssignmentRecordORM.shift,
                )
            )
        ).scalars().all()
        d_rows = (await session.execute(select(DriverProfileORM))).scalars().all()
        valid_driver_names = {d.name for d in d_rows}

        stacked_list: List[Dict[str, Any]] = []
        if stacked_wrapper and isinstance(stacked_wrapper.get("blocks"), list):
            stacked_list = list(stacked_wrapper["blocks"])

        archive_map: Dict[str, Dict[str, Any]] = {}
        if archive_wrapper and isinstance(archive_wrapper.get("snapshots"), dict):
            archive_map = dict(archive_wrapper["snapshots"])

        email_bundle: Dict[str, Any] = dict(email_wrapper) if isinstance(email_wrapper, dict) else {}
        if isinstance(email_bundle.get("smtp_config"), dict):
            email_bundle["smtp_config"] = {
                str(k): v
                for k, v in email_bundle["smtp_config"].items()
                if str(k).strip().lower() not in ("password", "smtp_password")
            }
        primary_grid: Dict[str, str] = {}
        if primary_meta is not None and primary_meta.grid_lookup_serialized:
            raw_grid = dict(primary_meta.grid_lookup_serialized)
            if PAYLOAD_JSON_KEY in raw_grid:
                try:
                    loaded_payload = json.loads(raw_grid[PAYLOAD_JSON_KEY])
                    if isinstance(loaded_payload, dict):
                        raw_grid = loaded_payload
                except Exception:
                    raw_grid = {}
            for k_str, val in raw_grid.items():
                if k_str != PAYLOAD_JSON_KEY and isinstance(val, str):
                    primary_grid[str(k_str)] = val

        if a_rows:
            assigned_keys = {
                f"{int(a_row.day_idx)}|{a_row.vehicle}|{a_row.shift}": a_row.driver
                for a_row in a_rows
            }
            for k_str, val in list(primary_grid.items()):
                if val in valid_driver_names and k_str not in assigned_keys:
                    primary_grid[k_str] = OPEN_SHIFT_LABEL
            primary_grid.update(assigned_keys)

        if primary_grid:
            email_bundle["__primary_grid_serialized__"] = primary_grid
        return draft_data, stacked_list, archive_map, email_bundle

async def _save_email_settings_and_log_to_db(
    custom_emails: Optional[Dict[str, str]] = None,
    smtp_config: Optional[Dict[str, Any]] = None,
    vehicle_crew_sizes: Optional[Dict[str, int]] = None,
    driver_two_person_qualified: Optional[Dict[str, bool]] = None,
) -> None:
    """
    Persists the Driver Email Directory, non-secret SMTP configuration, recent Email Dispatch Log,
    `vehicle_crew_sizes`, and `driver_two_person_qualified` in PostgreSQL (`id=5`).
    SMTP passwords are never persisted in plaintext to PostgreSQL; any provided password
    is kept only in ephemeral `st.session_state`.
    """
    await init_db()
    emails_to_save = (
        custom_emails
        if custom_emails is not None
        else dict(st.session_state.get("custom_driver_emails", _get_driver_email_map()))
    )
    raw_smtp = (
        dict(smtp_config)
        if smtp_config is not None
        else dict(st.session_state.get("persisted_smtp_config", {}))
    )
    for pw_key in ("password", "smtp_password", "SMTP_PASSWORD"):
        if pw_key in raw_smtp:
            pw_val = raw_smtp.pop(pw_key)
            if pw_val is not None and str(pw_val).strip():
                st.session_state["smtp_password"] = str(pw_val).strip()

    smtp_to_save = {
        str(k): v
        for k, v in raw_smtp.items()
        if str(k).strip().lower() not in ("password", "smtp_password")
    }
    st.session_state["persisted_smtp_config"] = dict(smtp_to_save)

    crew_sizes_to_save = {
        str(k): _normalize_crew_size(v)
        for k, v in (
            vehicle_crew_sizes
            if vehicle_crew_sizes is not None
            else _get_vehicle_crew_size_map()
        ).items()
    }
    qualified_to_save = {
        str(k): bool(v)
        for k, v in (
            driver_two_person_qualified
            if driver_two_person_qualified is not None
            else _get_driver_two_person_qualified_map()
        ).items()
    }
    st.session_state["vehicle_crew_sizes"] = crew_sizes_to_save
    st.session_state["driver_two_person_qualified"] = qualified_to_save

    logs_to_save = list(st.session_state.get("email_dispatch_log", []))[:40]
    payload = {
        "custom_driver_emails": emails_to_save,
        "smtp_config": smtp_to_save,
        "email_dispatch_log": logs_to_save,
        "vehicle_crew_sizes": crew_sizes_to_save,
        "driver_two_person_qualified": qualified_to_save,
    }
    async with get_db_session() as session:
        await _save_json_meta_row(
            session,
            EMAIL_SETTINGS_META_ID,
            status_label=f"SETTINGS ({len(emails_to_save)} drivers, {sum(1 for v in crew_sizes_to_save.values() if v == 2)} 2-crew)",
            payload=payload,
        )
        await session.commit()


_save_email_settings_to_db = _save_email_settings_and_log_to_db

async def _add_new_driver_to_roster_db(
    new_driver: DriverProfile,
    driver_email: str,
) -> None:
    """
    Adds a new driver to `driver_profiles` (and junction tables) in PostgreSQL, updates
    `system_constraint_params` headcounts, initializes their `driver_lookup_serialized` entries,
    and saves their email address to the persistent email directory.
    """
    await init_db()
    async with get_db_session() as session:
        existing = await session.get(DriverProfileORM, new_driver.name)
        if existing is not None:
            raise ValueError(f"Driver '{new_driver.name}' already exists on the roster.")

        v_rows = (await session.execute(select(VehicleSpecORM))).scalars().all()
        valid_vids = {v.vehicle_id for v in v_rows} or set(ALL_VEHICLES)

        d_rows = (await session.execute(select(DriverProfileORM))).scalars().all()
        next_order = len(d_rows)

        session.add(
            DriverProfileORM.from_domain(
                new_driver,
                roster_order=next_order,
                valid_vehicle_ids=valid_vids,
            )
        )
        await session.flush()

        # Recompute headcounts in SystemConstraintParamsORM
        all_d_rows = (await session.execute(select(DriverProfileORM))).scalars().all()
        am_cnt = sum(1 for d in all_d_rows if d.shift_type == "Morning")
        pm_cnt = sum(1 for d in all_d_rows if d.shift_type == "Afternoon")
        await session.execute(
            update(SystemConstraintParamsORM)
            .where(SystemConstraintParamsORM.id == 1)
            .values(
                total_driver_headcount=len(all_d_rows),
                morning_drivers_headcount=am_cnt,
                afternoon_drivers_headcount=pm_cnt,
                updated_at=datetime.now(),
            )
        )

        # Initialize OFF entries in ActiveScheduleMetadataORM(id=1)
        meta_orm = await session.get(ActiveScheduleMetadataORM, 1)
        if meta_orm is not None:
            drv_ser = dict(meta_orm.driver_lookup_serialized or {})
            for t in range(14):
                drv_ser[f"{new_driver.name}|{t}"] = ["OFF", "—"]
            await session.execute(
                update(ActiveScheduleMetadataORM)
                .where(ActiveScheduleMetadataORM.id == 1)
                .values(driver_lookup_serialized=drv_ser, saved_at=datetime.now())
            )

        await session.commit()

    cur_emails = _get_driver_email_map()
    if driver_email.strip():
        cur_emails[new_driver.name] = driver_email.strip()
    st.session_state["custom_driver_emails"] = cur_emails
    cur_qual = _get_driver_two_person_qualified_map()
    cur_qual[new_driver.name] = _is_driver_two_person_qualified(new_driver)
    st.session_state["driver_two_person_qualified"] = cur_qual
    await _save_email_settings_and_log_to_db(
        custom_emails=cur_emails,
        driver_two_person_qualified=cur_qual,
    )

async def _remove_driver_from_roster_db(driver_name: str) -> int:
    """
    Removes `driver_name` from `driver_profiles` in PostgreSQL, vacates any shifts assigned
    to that driver into `OPEN (Unfilled)` slots so no coverage requirement is lost, updates
    headcount totals, and removes them from the email directory. Returns number of vacated shifts.
    """
    await init_db()
    vacated_count = 0
    async with get_db_session() as session:
        existing_assigns = (
            await session.execute(
                select(AssignmentRecordORM).where(AssignmentRecordORM.driver == driver_name)
            )
        ).scalars().all()

        meta_orm = await session.get(ActiveScheduleMetadataORM, 1)
        grid_ser = dict(meta_orm.grid_lookup_serialized or {}) if meta_orm else {}
        drv_ser = dict(meta_orm.driver_lookup_serialized or {}) if meta_orm else {}

        for a_row in existing_assigns:
            grid_ser[f"{int(a_row.day_idx)}|{a_row.vehicle}|{a_row.shift}"] = OPEN_SHIFT_LABEL
            vacated_count += 1
            await session.delete(a_row)

        for k in list(drv_ser.keys()):
            if k.startswith(f"{driver_name}|"):
                del drv_ser[k]

        if meta_orm is not None:
            await session.execute(
                update(ActiveScheduleMetadataORM)
                .where(ActiveScheduleMetadataORM.id == 1)
                .values(
                    grid_lookup_serialized=grid_ser,
                    driver_lookup_serialized=drv_ser,
                    saved_at=datetime.now(),
                )
            )

        await session.execute(
            delete(DriverProfileORM).where(DriverProfileORM.name == driver_name)
        )
        await session.flush()

        all_d_rows = (await session.execute(select(DriverProfileORM))).scalars().all()
        am_cnt = sum(1 for d in all_d_rows if d.shift_type == "Morning")
        pm_cnt = sum(1 for d in all_d_rows if d.shift_type == "Afternoon")
        await session.execute(
            update(SystemConstraintParamsORM)
            .where(SystemConstraintParamsORM.id == 1)
            .values(
                total_driver_headcount=len(all_d_rows),
                morning_drivers_headcount=am_cnt,
                afternoon_drivers_headcount=pm_cnt,
                updated_at=datetime.now(),
            )
        )
        await session.commit()

    cur_emails = _get_driver_email_map()
    cur_emails.pop(driver_name, None)
    st.session_state["custom_driver_emails"] = cur_emails
    cur_qual = _get_driver_two_person_qualified_map()
    cur_qual.pop(driver_name, None)
    st.session_state["driver_two_person_qualified"] = cur_qual
    await _save_email_settings_and_log_to_db(
        custom_emails=cur_emails,
        driver_two_person_qualified=cur_qual,
    )
    return vacated_count

async def _save_draft_bundle_to_db(draft_payload: Optional[Dict[str, Any]]) -> None:
    """Saves or clears the Manager's private Draft Sandbox schedule in PostgreSQL (`id=2`)."""
    await init_db()
    async with get_db_session() as session:
        if draft_payload is None:
            await session.execute(
                delete(ActiveScheduleMetadataORM).where(
                    ActiveScheduleMetadataORM.id == DRAFT_SANDBOX_META_ID
                )
            )
        else:
            await _save_json_meta_row(
                session,
                DRAFT_SANDBOX_META_ID,
                status_label=f"DRAFT: {draft_payload.get('block_label', 'Sandbox')}",
                payload=draft_payload,
            )
        await session.commit()

async def _save_stacked_blocks_to_db(blocks_serialized: List[Dict[str, Any]]) -> None:
    """Saves the list of additional published 2-week schedule blocks in PostgreSQL (`id=3`)."""
    await init_db()
    async with get_db_session() as session:
        await _save_json_meta_row(
            session,
            STACKED_BLOCKS_META_ID,
            status_label=f"STACKED_BLOCKS ({len(blocks_serialized)})",
            payload={"blocks": blocks_serialized},
        )
        await session.commit()

async def _save_archive_snapshot_to_db(record_id: str, res: ScheduleResult, label: str, notes: str) -> None:
    """Stores the full `ScheduleResult` snapshot for an archived `HistoricalCycleRecord` (`id=4`)."""
    await init_db()
    async with get_db_session() as session:
        wrapper = await _load_json_meta_row(session, ARCHIVE_SNAPSHOTS_META_ID)
        snapshots: Dict[str, Any] = (
            dict(wrapper.get("snapshots", {})) if isinstance(wrapper, dict) else {}
        )
        snapshots[record_id] = _serialize_schedule_result(res, block_label=label, notes=notes)
        await _save_json_meta_row(
            session,
            ARCHIVE_SNAPSHOTS_META_ID,
            status_label=f"ARCHIVE_SNAPSHOTS ({len(snapshots)})",
            payload={"snapshots": snapshots},
        )
        await session.commit()

def _persist_and_sync_state(
    re_solve: bool = False,
    anchor_ref: bool = False,
    fleet_updates: Optional[List[VehicleSpec]] = None,
    driver_updates: Optional[List[DriverProfile]] = None,
    system_params_update: Optional[SystemConstraintParams] = None,
    cycle_dates_update: Optional[CycleDateConfig] = None,
    config_update: Optional[SolverConfig] = None,
) -> None:
    """
    Executes SQL `UPDATE` statements against Neon PostgreSQL for any modified fleet specs,
    driver profiles, system constraint parameters, cycle dates, and solver config.
    """
    target_fleet = fleet_updates if fleet_updates is not None else st.session_state.get("fleet", [])
    target_drivers = driver_updates if driver_updates is not None else st.session_state.get("drivers", [])
    target_sys_params = (
        system_params_update
        if system_params_update is not None
        else st.session_state.get("system_params", SystemConstraintParams())
    )
    target_cycle_dates = (
        cycle_dates_update
        if cycle_dates_update is not None
        else st.session_state.get("cycle_dates", CycleDateConfig())
    )
    target_config = (
        config_update
        if config_update is not None
        else st.session_state.get("config", SolverConfig())
    )

    updated_crew_sizes = {
        v.vehicle_id: _get_vehicle_crew_size(v) for v in target_fleet
    }
    updated_driver_qual = {
        d.name: _is_driver_two_person_qualified(d) for d in target_drivers
    }
    st.session_state["vehicle_crew_sizes"] = updated_crew_sizes
    st.session_state["driver_two_person_qualified"] = updated_driver_qual
    run_async(
        _save_email_settings_and_log_to_db(
            vehicle_crew_sizes=updated_crew_sizes,
            driver_two_person_qualified=updated_driver_qual,
        )
    )

    async def _execute_sql_updates_and_sync() -> None:
        await init_db()
        async with get_db_session() as session:
            # 1. SQL UPDATE on SystemConstraintParamsORM (id = 1)
            sp_res = await session.execute(
                update(SystemConstraintParamsORM)
                .where(SystemConstraintParamsORM.id == 1)
                .values(
                    max_shifts_per_driver_day=int(target_sys_params.max_shifts_per_driver_day),
                    high_availability_threshold_days=int(
                        target_sys_params.high_availability_threshold_days
                    ),
                    target_band_min=int(target_sys_params.target_band_min),
                    target_band_max=int(target_sys_params.target_band_max),
                    fair_share_target_avg=int(target_sys_params.fair_share_target_avg),
                    total_driver_headcount=int(target_sys_params.total_driver_headcount),
                    morning_drivers_headcount=int(target_sys_params.morning_drivers_headcount),
                    afternoon_drivers_headcount=int(target_sys_params.afternoon_drivers_headcount),
                    updated_at=datetime.now(),
                )
            )
            if sp_res.rowcount == 0:
                session.add(SystemConstraintParamsORM.from_domain(target_sys_params, row_id=1))

            # 2. SQL UPDATE on CycleDateConfigORM (id = 1)
            cd_res = await session.execute(
                update(CycleDateConfigORM)
                .where(CycleDateConfigORM.id == 1)
                .values(
                    week1_start=target_cycle_dates.week1_start,
                    cycle_length_days=int(target_cycle_dates.cycle_length_days),
                    updated_at=datetime.now(),
                )
            )
            if cd_res.rowcount == 0:
                session.add(CycleDateConfigORM.from_domain(target_cycle_dates, row_id=1))

            # 3. SQL UPDATE on SolverConfigORM (id = 1)
            cfg_res = await session.execute(
                update(SolverConfigORM)
                .where(SolverConfigORM.id == 1)
                .values(
                    time_limit_seconds=float(target_config.time_limit_seconds),
                    num_search_workers=int(target_config.num_search_workers),
                    enforce_exact_weekly_targets=bool(target_config.enforce_exact_weekly_targets),
                    strict_shift_type=bool(target_config.strict_shift_type),
                    freeze_before_day_idx=int(target_config.freeze_before_day_idx),
                    preserve_existing_schedule=bool(target_config.preserve_existing_schedule),
                    weight_2wk_variance=int(target_config.weight_2wk_variance),
                    weight_weekly_split_variance=int(target_config.weight_weekly_split_variance),
                    weight_priority_boost_bonus=int(target_config.weight_priority_boost_bonus),
                    weight_30d_equity_bonus=int(target_config.weight_30d_equity_bonus),
                    weight_preferred_vehicle=int(target_config.weight_preferred_vehicle),
                    weight_vehicle_consistency=int(target_config.weight_vehicle_consistency),
                    weight_consecutive_days=int(target_config.weight_consecutive_days),
                    weight_reference_similarity=int(target_config.weight_reference_similarity),
                    weight_day_work_change=int(target_config.weight_day_work_change),
                    weight_unaffected_vehicle_change=int(
                        target_config.weight_unaffected_vehicle_change
                    ),
                    updated_at=datetime.now(),
                )
            )
            if cfg_res.rowcount == 0:
                session.add(SolverConfigORM.from_domain(target_config, row_id=1))

            # 4. SQL UPDATE on VehicleSpecORM + `vehicle_grounded_days` junction table
            valid_vehicle_ids = {v.vehicle_id for v in target_fleet}
            for idx, v_spec in enumerate(target_fleet):
                v_upd = await session.execute(
                    update(VehicleSpecORM)
                    .where(VehicleSpecORM.vehicle_id == v_spec.vehicle_id)
                    .values(
                        status=v_spec.status,
                        shifts_per_day=int(v_spec.shifts_per_day),
                        display_order=idx,
                    )
                )
                if v_upd.rowcount == 0:
                    session.add(VehicleSpecORM.from_domain(v_spec, display_order=idx))
                else:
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
            await session.flush()

            # 5. SQL UPDATE on DriverProfileORM + junction tables
            for idx, drv in enumerate(target_drivers):
                unique_weekdays = sorted(
                    {int(w) for w in drv.available_weekdays if 0 <= int(w) <= 6}
                )
                unique_unavail = sorted({int(d) for d in drv.unavailable_days if int(d) >= 0})
                seen_vehs: set[str] = set()
                ordered_prefs: List[str] = []
                for v_id in drv.preferred_vehicles:
                    if v_id in valid_vehicle_ids and v_id not in seen_vehs:
                        seen_vehs.add(v_id)
                        ordered_prefs.append(v_id)

                d_upd = await session.execute(
                    update(DriverProfileORM)
                    .where(DriverProfileORM.name == drv.name)
                    .values(
                        shift_type=drv.shift_type,
                        status=drv.status,
                        avail_days_per_wk=len(unique_weekdays),
                        min_wkly=int(drv.min_wkly),
                        max_wkly=int(drv.max_wkly),
                        target_2wk=int(drv.target_2wk),
                        target_w1=int(drv.target_w1),
                        target_w2=int(drv.target_w2),
                        require_consecutive_days=bool(drv.require_consecutive_days),
                        min_weekend_days_off=int(drv.min_weekend_days_off),
                        max_consecutive_days=int(drv.max_consecutive_days),
                        priority_boost=bool(drv.priority_boost),
                        previous_cycle_shifts=int(drv.previous_cycle_shifts),
                        last_30_days_shifts=int(drv.last_30_days_shifts),
                        custom_notes=drv.custom_notes or "",
                        roster_order=idx,
                    )
                )
                if d_upd.rowcount == 0:
                    session.add(
                        DriverProfileORM.from_domain(
                            drv, roster_order=idx, valid_vehicle_ids=valid_vehicle_ids
                        )
                    )
                else:
                    await session.execute(
                        delete(DriverAvailableWeekdayORM).where(
                            DriverAvailableWeekdayORM.driver_name == drv.name
                        )
                    )
                    for w_idx in unique_weekdays:
                        session.add(
                            DriverAvailableWeekdayORM(
                                driver_name=drv.name, weekday_idx=w_idx
                            )
                        )

                    await session.execute(
                        delete(DriverUnavailableDayORM).where(
                            DriverUnavailableDayORM.driver_name == drv.name
                        )
                    )
                    for d_idx in unique_unavail:
                        session.add(
                            DriverUnavailableDayORM(driver_name=drv.name, day_idx=d_idx)
                        )

                    await session.execute(
                        delete(DriverPreferredVehicleORM).where(
                            DriverPreferredVehicleORM.driver_name == drv.name
                        )
                    )
                    for rank_idx, v_id in enumerate(ordered_prefs):
                        session.add(
                            DriverPreferredVehicleORM(
                                driver_name=drv.name,
                                vehicle_id=v_id,
                                preference_rank=rank_idx,
                            )
                        )

            await session.flush()

            # 6. Either re-solve using SQLAlchemy ORM models from the DB session,
            #    or execute SQL UPDATE on the unlocked schedule grid metadata
            freeze_cutoff = max(0, int(target_config.freeze_before_day_idx))

            if re_solve:
                solver = await FleetScheduleSolver.from_db_session(session)
                solver.fleet = list(target_fleet)
                solver.drivers = list(target_drivers)
                solver.system_params = target_sys_params
                solver.cycle_dates = target_cycle_dates
                solver.config = target_config
                if getattr(solver, "previous_result", None) is None:
                    solver.previous_result = st.session_state.get("schedule_result")
                solved_res = solver.solve(anchor_to_reference=anchor_ref)

                await session.execute(delete(AssignmentRecordORM))
                await session.flush()

                valid_driver_names = {d.name for d in target_drivers}
                seen_slots: set[Tuple[int, str, str]] = set()
                for a_rec in solved_res.assignments:
                    slot_key = (int(a_rec.day_idx), a_rec.vehicle, a_rec.shift)
                    if (
                        a_rec.vehicle in valid_vehicle_ids
                        and a_rec.driver in valid_driver_names
                        and slot_key not in seen_slots
                    ):
                        seen_slots.add(slot_key)
                        session.add(AssignmentRecordORM.from_domain(a_rec))

                grid_serialized = {
                    f"{k[0]}|{k[1]}|{k[2]}": v
                    for k, v in solved_res.grid_lookup.items()
                }
                driver_serialized = {
                    f"{k[0]}|{k[1]}": [v[0], v[1]]
                    for k, v in solved_res.driver_lookup.items()
                }
                meta_upd = await session.execute(
                    update(ActiveScheduleMetadataORM)
                    .where(ActiveScheduleMetadataORM.id == 1)
                    .values(
                        status=solved_res.status,
                        objective_value=float(solved_res.objective_value),
                        solve_time_seconds=float(solved_res.solve_time_seconds),
                        grid_lookup_serialized=grid_serialized,
                        driver_lookup_serialized=driver_serialized,
                        saved_at=datetime.now(),
                    )
                )
                if meta_upd.rowcount == 0:
                    session.add(
                        ActiveScheduleMetadataORM(
                            id=1,
                            status=solved_res.status,
                            objective_value=float(solved_res.objective_value),
                            solve_time_seconds=float(solved_res.solve_time_seconds),
                            grid_lookup_serialized=grid_serialized,
                            driver_lookup_serialized=driver_serialized,
                            saved_at=datetime.now(),
                        )
                    )
            else:
                meta_orm = await session.get(ActiveScheduleMetadataORM, 1)
                if meta_orm is not None:
                    grid_serialized = dict(meta_orm.grid_lookup_serialized or {})
                    for day_idx, _, _, _ in target_cycle_dates.day_labels:
                        if day_idx < freeze_cutoff:
                            continue
                        for v_spec in target_fleet:
                            is_act_today = v_spec.is_active_on_day(day_idx)
                            c_size = updated_crew_sizes.get(v_spec.vehicle_id, 1)
                            seat_shifts = (
                                ("Morning", f"Morning{SEAT_2_SUFFIX}", "Afternoon", f"Afternoon{SEAT_2_SUFFIX}")
                                if c_size == 2
                                else ("Morning", "Afternoon")
                            )
                            for shf in seat_shifts:
                                cell_key = f"{day_idx}|{v_spec.vehicle_id}|{shf}"
                                if not is_act_today:
                                    grid_serialized[cell_key] = "GROUNDED"
                                    await session.execute(
                                        delete(AssignmentRecordORM).where(
                                            and_(
                                                AssignmentRecordORM.day_idx == day_idx,
                                                AssignmentRecordORM.vehicle == v_spec.vehicle_id,
                                                AssignmentRecordORM.shift == shf,
                                            )
                                        )
                                    )
                                elif grid_serialized.get(cell_key) in (None, "GROUNDED"):
                                    grid_serialized[cell_key] = "UNASSIGNED (Click Solve)"
                            if c_size == 1:
                                for s2_shf in (f"Morning{SEAT_2_SUFFIX}", f"Afternoon{SEAT_2_SUFFIX}"):
                                    grid_serialized.pop(f"{day_idx}|{v_spec.vehicle_id}|{s2_shf}", None)
                                    await session.execute(
                                        delete(AssignmentRecordORM).where(
                                            and_(
                                                AssignmentRecordORM.day_idx == day_idx,
                                                AssignmentRecordORM.vehicle == v_spec.vehicle_id,
                                                AssignmentRecordORM.shift == s2_shf,
                                            )
                                        )
                                    )

                    await session.execute(
                        update(ActiveScheduleMetadataORM)
                        .where(ActiveScheduleMetadataORM.id == 1)
                        .values(
                            grid_lookup_serialized=grid_serialized,
                            saved_at=datetime.now(),
                        )
                    )

            await session.commit()

    from src.schedule_manager import _refresh_session_cache_from_db
    run_async(_execute_sql_updates_and_sync())
    _refresh_session_cache_from_db()
