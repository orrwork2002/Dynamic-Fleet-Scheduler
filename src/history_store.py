"""Asynchronous PostgreSQL State Store & Schedule Archive for Neon Serverless Postgres."""

from __future__ import annotations

import json
import logging
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.auth import AuthContext, require_manager, require_passcode
from src.database import (
    EMAIL_SETTINGS_META_ID,
    PAYLOAD_JSON_KEY,
    PRIMARY_ACTIVE_META_ID,
    ActiveScheduleMetadataORM,
    AssignmentRecordORM,
    CycleDateConfigORM,
    DriverProfileORM,
    HistoricalCycleRecordORM,
    HistoricalDriverStatORM,
    SolverConfigORM,
    SystemConstraintParamsORM,
    VehicleSpecORM,
    get_db_session,
    init_db,
    run_async,
)
from src.default_data import (
    build_control_panel_baseline_result,
    get_default_drivers,
)
from src.models import (
    OPEN_SHIFT_LABEL,
    CycleDateConfig,
    DriverProfile,
    HistoricalCycleRecord,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
    _extract_called_out_driver,
    _is_called_out_cell,
    _is_driver_fill_in,
    is_synthetic_slot_status,
    is_worked_driver_lookup_entry,
    normalize_driver_name,
)

logger = logging.getLogger(__name__)

# Re-export `database.run_async` for backwards-compatible UI/service imports
__all__ = [
    "DEFAULT_ARCHIVE_PATH",
    "DEFAULT_STATE_PATH",
    "HISTORY_DIR",
    "_update_historical_record_counts_in_db",
    "apply_historical_priority_boosts",
    "archive_current_schedule",
    "archive_current_schedule_sync",
    "load_persistent_app_state",
    "load_persistent_app_state_sync",
    "load_schedule_history",
    "load_schedule_history_sync",
    "reset_persistent_app_state",
    "run_async",
    "save_history_records",
    "save_persistent_app_state",
    "save_persistent_app_state_sync",
]

# Legacy path constants retained for signature backwards-compatibility
HISTORY_DIR = Path(__file__).resolve().parent.parent / "history"
DEFAULT_ARCHIVE_PATH = HISTORY_DIR / "schedule_archive.json"
DEFAULT_STATE_PATH = HISTORY_DIR / "app_state.json"


def _build_seed_historical_record() -> HistoricalCycleRecord:
    """Constructs the default seeded historical cycle record when the archive table is empty."""
    return HistoricalCycleRecord(
        record_id="cycle-2026-10-11",
        cycle_label="Prior 2-Week Cycle: Oct 11, 2026 – Oct 24, 2026",
        saved_at="2026-10-24T17:30:00+00:00",
        driver_shift_counts={
            "Alex": 8,
            "Taylor": 7,
            "Jordan": 8,
            "Morgan": 8,
            "Chris": 8,
            "Sam": 7,
            "Jamie": 8,
            "Casey": 6,
            "Riley": 8,
            "Dana": 8,
            "Avery": 8,
            "Reese": 7,
            "Quinn": 7,
            "Dakota": 8,
            "Harper": 8,
            "Logan": 6,
            "Peyton": 6,
            "Kendall": 8,
        },
        driver_targets={
            "Alex": 8,
            "Taylor": 7,
            "Jordan": 7,
            "Morgan": 8,
            "Chris": 8,
            "Sam": 7,
            "Jamie": 8,
            "Casey": 8,
            "Riley": 8,
            "Dana": 8,
            "Avery": 8,
            "Reese": 7,
            "Quinn": 7,
            "Dakota": 8,
            "Harper": 8,
            "Logan": 8,
            "Peyton": 6,
            "Kendall": 7,
        },
        grid_lookup_serialized={},
        notes="Seeded historical cycle: Casey (6 vs 8) and Logan (6 vs 8) were under-scheduled by 2 shifts.",
    )


# ==============================================================================
# 1. ASYNCHRONOUS POSTGRESQL CRUD FUNCTIONS
# ==============================================================================


async def save_persistent_app_state(
    fleet: list[VehicleSpec],
    drivers: list[DriverProfile],
    system_params: SystemConstraintParams,
    cycle_dates: CycleDateConfig,
    config: SolverConfig,
    schedule_result: ScheduleResult | None = None,
    state_path: Path = DEFAULT_STATE_PATH,  # Unused; retained for API compatibility
    session: AsyncSession | None = None,
    *,
    auth_context: AuthContext | None = None,
    caller_holds_d008_locks: bool = False,
) -> None:
    """
    Asynchronously persists all live settings, system constraint parameters,
    cycle dates, solver config, fleet specs, driver profiles, and active schedule
    assignments directly to Neon PostgreSQL. Requires Dispatch Manager authorization.
    When `caller_holds_d008_locks=True` (requires a caller-managed `session`), skips
    re-issuing `FOR UPDATE` on `SystemConstraintParamsORM(1)` and `Meta(1)` so callers
    that already locked `SysParams(1) -> Meta(1) -> Meta(3)` preserve monotonic lock order.
    """
    require_manager(auth_context)
    if caller_holds_d008_locks and session is None:
        raise ValueError(
            "caller_holds_d008_locks=True requires a caller-managed session."
        )
    if session is None:
        await init_db()

    async def _execute_save(db: AsyncSession) -> None:
        now_utc = datetime.now(UTC)

        if caller_holds_d008_locks:
            existing_meta = await db.get(
                ActiveScheduleMetadataORM, PRIMARY_ACTIVE_META_ID
            )
        else:
            # Canonical lock order (D-008): SystemConstraintParamsORM(1) BEFORE ActiveScheduleMetadataORM(1)
            await db.execute(
                select(SystemConstraintParamsORM)
                .where(SystemConstraintParamsORM.id == 1)
                .with_for_update()
            )
            primary_meta_stmt = (
                select(ActiveScheduleMetadataORM)
                .where(ActiveScheduleMetadataORM.id == PRIMARY_ACTIVE_META_ID)
                .with_for_update()
            )
            existing_meta = (await db.execute(primary_meta_stmt)).scalars().first()

        # 1. Upsert singleton configuration tables
        sp_orm = SystemConstraintParamsORM.from_domain(system_params, row_id=1)
        sp_orm.updated_at = now_utc
        await db.merge(sp_orm)

        cd_orm = CycleDateConfigORM.from_domain(cycle_dates, row_id=1)
        cd_orm.updated_at = now_utc
        await db.merge(cd_orm)

        cfg_orm = SolverConfigORM.from_domain(config, row_id=1)
        cfg_orm.updated_at = now_utc
        await db.merge(cfg_orm)

        # 2. Replace active assignments first (avoids FK constraint violations during fleet/driver sync)
        await db.execute(delete(AssignmentRecordORM))

        # 3. Replace DriverProfile & VehicleSpec rows (cascades to all junction tables)
        await db.execute(delete(DriverProfileORM))
        await db.execute(delete(VehicleSpecORM))
        await db.flush()

        # 4. Insert VehicleSpec rows and `vehicle_grounded_days` junction rows
        valid_vehicle_ids = {v.vehicle_id for v in fleet}
        for idx, v_spec in enumerate(fleet):
            db.add(VehicleSpecORM.from_domain(v_spec, display_order=idx))
        await db.flush()

        # 5. Insert DriverProfile rows and 3 junction tables
        for idx, drv in enumerate(drivers):
            db.add(
                DriverProfileORM.from_domain(
                    drv,
                    roster_order=idx,
                    valid_vehicle_ids=valid_vehicle_ids,
                )
            )
        await db.flush()

        # 6. Persist active ScheduleResult assignments and metadata (including Seat 2 & removed drivers)
        if schedule_result is not None:
            seen_slots: set[tuple[int, str, str]] = set()
            for a_rec in schedule_result.assignments:
                drv_clean = str(a_rec.driver or "").strip()
                slot_key = (int(a_rec.day_idx), a_rec.vehicle, a_rec.shift)
                if (
                    a_rec.vehicle in valid_vehicle_ids
                    and drv_clean
                    and not is_synthetic_slot_status(drv_clean)
                    and slot_key not in seen_slots
                ):
                    seen_slots.add(slot_key)
                    db.add(AssignmentRecordORM.from_domain(a_rec))

            grid_serialized = {
                f"{k[0]}|{k[1]}|{k[2]}": v
                for k, v in schedule_result.grid_lookup.items()
            }
            driver_serialized = {
                f"{k[0]}|{k[1]}": [v[0], v[1]]
                for k, v in schedule_result.driver_lookup.items()
            }
            if existing_meta is not None:
                existing_meta.status = schedule_result.status
                existing_meta.objective_value = float(schedule_result.objective_value)
                existing_meta.solve_time_seconds = float(
                    schedule_result.solve_time_seconds
                )
                existing_meta.grid_lookup_serialized = grid_serialized
                existing_meta.driver_lookup_serialized = driver_serialized
                existing_meta.saved_at = now_utc
            else:
                db.add(
                    ActiveScheduleMetadataORM(
                        id=PRIMARY_ACTIVE_META_ID,
                        status=schedule_result.status,
                        objective_value=float(schedule_result.objective_value),
                        solve_time_seconds=float(schedule_result.solve_time_seconds),
                        grid_lookup_serialized=grid_serialized,
                        driver_lookup_serialized=driver_serialized,
                        saved_at=now_utc,
                    )
                )

        if session is None:
            await db.commit()
        else:
            await db.flush()

    if session is not None:
        await _execute_save(session)
    else:
        async with get_db_session() as new_session:
            await _execute_save(new_session)


async def load_persistent_app_state(
    state_path: Path = DEFAULT_STATE_PATH,  # Unused; retained for API compatibility
    session: AsyncSession | None = None,
    raise_on_error: bool = True,
    *,
    auth_context: AuthContext | None = None,
) -> (
    tuple[
        list[VehicleSpec],
        list[DriverProfile],
        SystemConstraintParams,
        CycleDateConfig,
        SolverConfig,
        ScheduleResult,
    ]
    | None
):
    """
    Asynchronously loads the saved application state from Neon PostgreSQL on startup.
    Enforces `require_passcode(auth_context)` before touching PostgreSQL.
    Returns `None` only if the database is genuinely empty (no vehicles or drivers saved yet).
    Raises on database read/connection exceptions when `raise_on_error=True` (default).
    """
    ctx = require_passcode(auth_context)

    async def _execute_load(
        db: AsyncSession,
    ) -> (
        tuple[
            list[VehicleSpec],
            list[DriverProfile],
            SystemConstraintParams,
            CycleDateConfig,
            SolverConfig,
            ScheduleResult,
        ]
        | None
    ):
        v_stmt = (
            select(VehicleSpecORM)
            .options(selectinload(VehicleSpecORM.grounding_record))
            .order_by(VehicleSpecORM.display_order, VehicleSpecORM.vehicle_id)
        )
        v_rows = (await db.execute(v_stmt)).scalars().all()
        if not v_rows:
            return None

        d_stmt = (
            select(DriverProfileORM)
            .options(
                selectinload(DriverProfileORM.available_weekday_rows),
                selectinload(DriverProfileORM.unavailable_day_rows),
                selectinload(DriverProfileORM.preferred_vehicle_rows),
            )
            .order_by(DriverProfileORM.roster_order, DriverProfileORM.name)
        )
        d_rows = (await db.execute(d_stmt)).scalars().all()
        if not d_rows:
            return None

        fleet = [v.to_domain() for v in v_rows]
        default_drv_map = {d.name: d for d in get_default_drivers()}
        drivers: list[DriverProfile] = []
        for d_orm in d_rows:
            prof = d_orm.to_domain()
            if prof.last_30_days_shifts is None:
                base_d = default_drv_map.get(prof.name)
                prof.last_30_days_shifts = (
                    base_d.last_30_days_shifts
                    if base_d is not None
                    else int(prof.previous_cycle_shifts) * 2
                )
            drivers.append(prof)

        sp_orm = await db.get(SystemConstraintParamsORM, 1)
        system_params = sp_orm.to_domain() if sp_orm else SystemConstraintParams()

        cd_orm = await db.get(CycleDateConfigORM, 1)
        cycle_dates = cd_orm.to_domain() if cd_orm else CycleDateConfig()

        cfg_orm = await db.get(SolverConfigORM, 1)
        config = cfg_orm.to_domain() if cfg_orm else SolverConfig()

        if ctx.is_manager:
            meta5_orm = await db.get(ActiveScheduleMetadataORM, EMAIL_SETTINGS_META_ID)
            if meta5_orm is not None and meta5_orm.grid_lookup_serialized:
                raw_meta5 = dict(meta5_orm.grid_lookup_serialized)
                meta5_payload: dict[str, Any] | None = None
                if PAYLOAD_JSON_KEY in raw_meta5:
                    try:
                        decoded_meta5 = json.loads(raw_meta5[PAYLOAD_JSON_KEY])
                        if isinstance(decoded_meta5, dict):
                            meta5_payload = decoded_meta5
                    except (TypeError, ValueError):
                        meta5_payload = None
                else:
                    meta5_payload = raw_meta5
                if (
                    isinstance(meta5_payload, dict)
                    and "enable_schedule_consistency" in meta5_payload
                ):
                    config.enable_schedule_consistency = bool(
                        meta5_payload.get("enable_schedule_consistency", False)
                    )

        meta_orm = await db.get(ActiveScheduleMetadataORM, PRIMARY_ACTIVE_META_ID)
        a_stmt = select(AssignmentRecordORM).order_by(
            AssignmentRecordORM.day_idx,
            AssignmentRecordORM.vehicle,
            AssignmentRecordORM.shift,
        )
        a_rows = (await db.execute(a_stmt)).scalars().all()

        if meta_orm is not None or a_rows:
            assignments = [a.to_domain() for a in a_rows]
            valid_driver_names = {d.name for d in drivers}
            assigned_slot_map: dict[tuple[int, str, str], str] = {
                (int(a.day_idx), a.vehicle, a.shift): a.driver for a in assignments
            }
            grid_lookup: dict[tuple[int, str, str], str] = {}
            driver_lookup: dict[tuple[str, int], tuple[str, str]] = {
                (d.name, day_idx): ("OFF", "—")
                for d in drivers
                for day_idx in range(cycle_dates.cycle_length_days)
            }

            if meta_orm is not None and meta_orm.grid_lookup_serialized:
                for k_str, val in meta_orm.grid_lookup_serialized.items():
                    parts = k_str.split("|")
                    if len(parts) == 3:
                        slot_key = (int(parts[0]), parts[1], parts[2])
                        if (
                            assignments
                            and val in valid_driver_names
                            and slot_key not in assigned_slot_map
                        ):
                            grid_lookup[slot_key] = OPEN_SHIFT_LABEL
                        else:
                            grid_lookup[slot_key] = val

            seen_lookup_drivers: set[str] = {d.name for d in drivers}

            def _ensure_driver_days_initialized(drv_name: str) -> None:
                if drv_name not in seen_lookup_drivers:
                    for d_i in range(cycle_dates.cycle_length_days):
                        driver_lookup.setdefault((drv_name, d_i), ("OFF", "—"))
                    seen_lookup_drivers.add(drv_name)

            if meta_orm is not None and meta_orm.driver_lookup_serialized:
                for k_str, val_list in meta_orm.driver_lookup_serialized.items():
                    parts = k_str.split("|")
                    if (
                        len(parts) == 2
                        and len(val_list) >= 2
                        and parts[1].strip().lstrip("-").isdigit()
                    ):
                        shift_str, veh_str = str(val_list[0]), str(val_list[1])
                        if (not assignments) or ("CALLED OUT" in shift_str.upper()):
                            _ensure_driver_days_initialized(parts[0])
                            driver_lookup[(parts[0], int(parts[1]))] = (
                                shift_str,
                                veh_str,
                            )

            for a in assignments:
                _ensure_driver_days_initialized(a.driver)
                grid_lookup[(a.day_idx, a.vehicle, a.shift)] = a.driver
                driver_lookup[(a.driver, a.day_idx)] = (a.shift, a.vehicle)

            # Also restore CALLED OUT entries into driver_lookup for both active and former drivers
            for (g_day, g_veh, g_shf), g_val in grid_lookup.items():
                if _is_called_out_cell(g_val):
                    co_drv = _extract_called_out_driver(g_val)
                    if co_drv and not is_synthetic_slot_status(co_drv):
                        _ensure_driver_days_initialized(co_drv)
                        if driver_lookup.get((co_drv, g_day), ("OFF", "—"))[0] == "OFF":
                            base_shf = (
                                "Morning"
                                if str(g_shf).startswith("Morning")
                                else "Afternoon"
                            )
                            driver_lookup[(co_drv, g_day)] = (
                                f"CALLED OUT ({base_shf})",
                                g_veh,
                            )

            freeze_cutoff = max(0, int(config.freeze_before_day_idx))
            for day_idx, _, _, _ in cycle_dates.day_labels:
                if day_idx < freeze_cutoff:
                    continue
                for v_spec in fleet:
                    is_act = v_spec.is_active_on_day(day_idx)
                    for shf in ("Morning", "Afternoon"):
                        if not is_act:
                            grid_lookup[(day_idx, v_spec.vehicle_id, shf)] = "GROUNDED"
                        elif grid_lookup.get((day_idx, v_spec.vehicle_id, shf)) in (
                            None,
                            "GROUNDED",
                        ):
                            grid_lookup[(day_idx, v_spec.vehicle_id, shf)] = (
                                "UNASSIGNED (Click Solve)"
                            )

            result = ScheduleResult(
                status=meta_orm.status if meta_orm else "OPTIMAL",
                objective_value=float(meta_orm.objective_value) if meta_orm else 0.0,
                solve_time_seconds=float(meta_orm.solve_time_seconds)
                if meta_orm
                else 0.0,
                fleet=fleet,
                system_params=system_params,
                cycle_dates=cycle_dates,
                driver_profiles=drivers,
                assignments=assignments,
                grid_lookup=grid_lookup,
                driver_lookup=driver_lookup,
                config=config,
            )
        else:
            result = build_control_panel_baseline_result(
                fleet, drivers, system_params, cycle_dates, config
            )

        return fleet, drivers, system_params, cycle_dates, config, result

    try:
        if session is not None:
            return await _execute_load(session)
        await init_db()
        async with get_db_session() as new_session:
            return await _execute_load(new_session)
    except Exception as exc:
        logger.error("Failed to load persistent app state from database: %s", exc)
        if raise_on_error:
            raise
        return None


async def reset_persistent_app_state(
    state_path: Path = DEFAULT_STATE_PATH,  # Unused; retained for API compatibility
    session: AsyncSession | None = None,
    *,
    auth_context: AuthContext | None = None,
) -> None:
    """
    Clears only primary active app state (`id=1`) so factory defaults reload while
    preserving Draft Sandbox (`id=2`), Stacked Blocks (`id=3`), Archive Snapshots (`id=4`),
    and Settings (`id=5`). Requires Dispatch Manager authorization.
    """
    require_manager(auth_context)
    if session is None:
        await init_db()

    async def _execute_reset(db: AsyncSession) -> None:
        # Lock primary metadata row before deleting; preserve metadata rows id=2..5
        primary_stmt = (
            select(ActiveScheduleMetadataORM)
            .where(ActiveScheduleMetadataORM.id == PRIMARY_ACTIVE_META_ID)
            .with_for_update()
        )
        primary_row = (await db.execute(primary_stmt)).scalars().first()

        await db.execute(delete(AssignmentRecordORM))
        if primary_row is not None:
            await db.delete(primary_row)
        await db.execute(delete(DriverProfileORM))
        await db.execute(delete(VehicleSpecORM))
        await db.execute(delete(SystemConstraintParamsORM))
        await db.execute(delete(CycleDateConfigORM))
        await db.execute(delete(SolverConfigORM))

        if session is None:
            await db.commit()
        else:
            await db.flush()

    if session is not None:
        await _execute_reset(session)
    else:
        async with get_db_session() as new_session:
            await _execute_reset(new_session)


async def load_schedule_history(
    archive_path: Path = DEFAULT_ARCHIVE_PATH,  # Unused; retained for API compatibility
    session: AsyncSession | None = None,
    *,
    auth_context: AuthContext | None = None,
) -> list[HistoricalCycleRecord]:
    """
    Asynchronously loads all archived `HistoricalCycleRecord` rows from Neon PostgreSQL.
    Requires Dispatch Manager authorization (`require_manager`) so non-managers cannot
    read archived schedules or trigger the empty-table seed write.
    """
    require_manager(auth_context)
    if session is None:
        await init_db()

    async def _execute_load_history(db: AsyncSession) -> list[HistoricalCycleRecord]:
        stmt = (
            select(HistoricalCycleRecordORM)
            .options(
                selectinload(HistoricalCycleRecordORM.driver_stat_rows),
                selectinload(HistoricalCycleRecordORM.grid_cell_rows),
            )
            .order_by(HistoricalCycleRecordORM.saved_at.desc())
        )
        rows = (await db.execute(stmt)).scalars().all()
        if not rows:
            seed_rec = _build_seed_historical_record()
            db.add(HistoricalCycleRecordORM.from_domain(seed_rec))
            if session is None:
                await db.commit()
            else:
                await db.flush()
            return [seed_rec]
        return [r.to_domain() for r in rows]

    try:
        if session is not None:
            return await _execute_load_history(session)
        async with get_db_session() as new_session:
            return await _execute_load_history(new_session)
    except Exception as exc:
        logger.error("Failed to load schedule history from database: %s", exc)
        raise


async def save_history_records(
    records: list[HistoricalCycleRecord],
    archive_path: Path = DEFAULT_ARCHIVE_PATH,  # Unused; retained for API compatibility
    session: AsyncSession | None = None,
    *,
    auth_context: AuthContext | None = None,
) -> None:
    """
    Asynchronously replaces or synchronizes the full list of `HistoricalCycleRecord` items
    in PostgreSQL. Requires Dispatch Manager authorization and respects caller-owned sessions.
    """
    require_manager(auth_context)
    if session is None:
        await init_db()

    async def _execute_save_records(db: AsyncSession) -> None:
        existing_stmt = (
            select(HistoricalCycleRecordORM)
            .options(
                selectinload(HistoricalCycleRecordORM.driver_stat_rows),
                selectinload(HistoricalCycleRecordORM.grid_cell_rows),
            )
            .with_for_update()
        )
        existing_rows = (await db.execute(existing_stmt)).scalars().all()
        for existing_row in existing_rows:
            await db.delete(existing_row)
        await db.flush()
        for rec in records:
            db.add(HistoricalCycleRecordORM.from_domain(rec))
        if session is None:
            await db.commit()
        else:
            await db.flush()

    if session is not None:
        await _execute_save_records(session)
    else:
        async with get_db_session() as new_session:
            await _execute_save_records(new_session)


async def archive_current_schedule(
    result: ScheduleResult,
    cycle_label: str,
    notes: str = "",
    archive_path: Path = DEFAULT_ARCHIVE_PATH,  # Unused; retained for API compatibility
    overwrite_matching_label: bool = True,
    session: AsyncSession | None = None,
    *,
    auth_context: AuthContext | None = None,
) -> HistoricalCycleRecord:
    """
    Asynchronously archives a solved or imported `ScheduleResult` into PostgreSQL.
    Requires Dispatch Manager authorization, locks any matching label row with
    `SELECT ... FOR UPDATE`, matches labels with exact case-insensitive equality
    (safe against SQL `ILIKE` wildcards), and refuses overwriting an existing archived
    cycle when `overwrite_matching_label=False`.
    """
    require_manager(auth_context)
    if session is None:
        await init_db()

    shift_counts: dict[str, int] = {}
    targets: dict[str, int] = {}
    profile_names_lower: set[str] = set()
    for prof in result.driver_profiles:
        worked = sum(
            1
            for t in range(result.cycle_dates.cycle_length_days)
            if is_worked_driver_lookup_entry(
                result.driver_lookup.get((prof.name, t), ("OFF", "—"))
            )
        )
        shift_counts[prof.name] = worked
        targets[prof.name] = prof.target_2wk
        profile_names_lower.add(prof.name.strip().lower())

    extra_drivers: dict[str, str] = {}
    for (drv_name, _), entry in result.driver_lookup.items():
        if not is_worked_driver_lookup_entry(entry):
            continue
        norm_d = normalize_driver_name(drv_name)
        if (
            norm_d
            and not is_synthetic_slot_status(norm_d)
            and norm_d.lower() not in profile_names_lower
        ):
            extra_drivers.setdefault(norm_d.lower(), norm_d)
    for raw_occ in result.grid_lookup.values():
        occ_s = str(raw_occ or "").strip()
        if not occ_s:
            continue
        drv_candidate = (
            _extract_called_out_driver(occ_s)
            if _is_called_out_cell(occ_s)
            else (
                "" if is_synthetic_slot_status(occ_s) else normalize_driver_name(occ_s)
            )
        )
        if (
            drv_candidate
            and not is_synthetic_slot_status(drv_candidate)
            and drv_candidate.lower() not in profile_names_lower
        ):
            extra_drivers.setdefault(drv_candidate.lower(), drv_candidate)

    for extra_name in sorted(extra_drivers.values()):
        worked = sum(
            1
            for t in range(result.cycle_dates.cycle_length_days)
            if is_worked_driver_lookup_entry(
                result.driver_lookup.get((extra_name, t), ("OFF", "—"))
            )
        )
        shift_counts[extra_name] = worked
        targets[extra_name] = worked

    serialized_grid = {
        f"{day_idx}|{veh}|{shift}": drv
        for (day_idx, veh, shift), drv in result.grid_lookup.items()
    }
    clean_label = cycle_label.strip()
    normalized_label = clean_label.lower()

    async def _execute_archive(db: AsyncSession) -> HistoricalCycleRecord:
        count_stmt = select(HistoricalCycleRecordORM.record_id).limit(1)
        has_any = (await db.execute(count_stmt)).scalar_one_or_none()
        if has_any is None:
            seed_rec = _build_seed_historical_record()
            if seed_rec.cycle_label.strip().lower() != normalized_label:
                db.add(HistoricalCycleRecordORM.from_domain(seed_rec))
                await db.flush()

        # Exact case-insensitive match via func.lower() avoids SQL ILIKE %/_ wildcard injection
        match_stmt = (
            select(HistoricalCycleRecordORM)
            .where(
                func.lower(func.trim(HistoricalCycleRecordORM.cycle_label))
                == normalized_label
            )
            .with_for_update()
        )
        existing_orm = (await db.execute(match_stmt)).scalars().first()

        if existing_orm is not None:
            if not overwrite_matching_label:
                raise ValueError(
                    f"Archived cycle '{clean_label}' already exists and cannot be overwritten "
                    "when overwrite_matching_label is False."
                )
            rec_id = existing_orm.record_id
            await db.delete(existing_orm)
            await db.flush()
        else:
            rec_id = f"cycle-{uuid.uuid4().hex[:8]}"

        new_rec = HistoricalCycleRecord(
            record_id=rec_id,
            cycle_label=cycle_label,
            saved_at=datetime.now(UTC).isoformat(),
            driver_shift_counts=shift_counts,
            driver_targets=targets,
            grid_lookup_serialized=serialized_grid,
            notes=notes,
        )
        db.add(HistoricalCycleRecordORM.from_domain(new_rec))
        if session is None:
            await db.commit()
        else:
            await db.flush()
        return new_rec

    if session is not None:
        return await _execute_archive(session)
    async with get_db_session() as new_session:
        return await _execute_archive(new_session)


# ==============================================================================
# 2. HISTORICAL PRIORITY BOOST COMPUTATION & SYNCHRONOUS BRIDGES
# ==============================================================================


def apply_historical_priority_boosts(
    drivers: list[DriverProfile],
    past_record: HistoricalCycleRecord,
    fair_share_benchmark: int = 8,
    boost_shift_bonus: int = 1,
    all_records: list[HistoricalCycleRecord] | None = None,
) -> list[DriverProfile]:
    """
    Updates each driver's `previous_cycle_shifts`, computes `last_30_days_shifts` (using the last 2
    archived cycles when available), and sets `priority_boost = True` for under-scheduled drivers.
    """
    updated: list[DriverProfile] = []
    recent_two = (all_records or [past_record])[:2]
    for d in drivers:
        prev_shifts = past_record.driver_shift_counts.get(
            d.name, d.previous_cycle_shifts
        )
        prev_target = past_record.driver_targets.get(d.name, d.target_2wk)
        d.previous_cycle_shifts = prev_shifts

        if len(recent_two) >= 2:
            d.last_30_days_shifts = sum(
                r.driver_shift_counts.get(d.name, prev_shifts) for r in recent_two
            )
        else:
            d.last_30_days_shifts = prev_shifts * 2

        under_target = prev_shifts < prev_target
        under_benchmark = (prev_shifts < fair_share_benchmark) and (
            len(d.available_weekdays) >= 5
        )

        if not _is_driver_fill_in(d) and (under_target or under_benchmark):
            d.priority_boost = True
            max_2wk_cap = min(d.max_wkly * 2, len(d.available_weekdays) * 2)
            if boost_shift_bonus > 0 and d.target_2wk < max_2wk_cap:
                d.target_2wk = min(
                    max_2wk_cap,
                    max(d.target_2wk, fair_share_benchmark + boost_shift_bonus),
                )
                d.target_w1 = (d.target_2wk + 1) // 2
                d.target_w2 = d.target_2wk // 2
        else:
            d.priority_boost = False
        updated.append(d)
    return updated


def save_persistent_app_state_sync(
    fleet: list[VehicleSpec],
    drivers: list[DriverProfile],
    system_params: SystemConstraintParams,
    cycle_dates: CycleDateConfig,
    config: SolverConfig,
    schedule_result: ScheduleResult | None = None,
    *,
    auth_context: AuthContext | None = None,
) -> None:
    """Synchronous convenience wrapper around `save_persistent_app_state` for Streamlit callbacks."""
    ctx = require_manager(auth_context)
    run_async(
        save_persistent_app_state(
            fleet=fleet,
            drivers=drivers,
            system_params=system_params,
            cycle_dates=cycle_dates,
            config=config,
            schedule_result=schedule_result,
            auth_context=ctx,
        )
    )


def load_persistent_app_state_sync(
    raise_on_error: bool = True,
    *,
    auth_context: AuthContext | None = None,
) -> (
    tuple[
        list[VehicleSpec],
        list[DriverProfile],
        SystemConstraintParams,
        CycleDateConfig,
        SolverConfig,
        ScheduleResult,
    ]
    | None
):
    """Synchronous convenience wrapper around `load_persistent_app_state` for Streamlit startup."""
    ctx = require_passcode(auth_context)
    return run_async(
        load_persistent_app_state(raise_on_error=raise_on_error, auth_context=ctx)
    )


def archive_current_schedule_sync(
    result: ScheduleResult,
    cycle_label: str,
    notes: str = "",
    overwrite_matching_label: bool = True,
    *,
    auth_context: AuthContext | None = None,
) -> HistoricalCycleRecord:
    """Synchronous convenience wrapper around `archive_current_schedule` for Streamlit callbacks."""
    ctx = require_manager(auth_context)
    return run_async(
        archive_current_schedule(
            result=result,
            cycle_label=cycle_label,
            notes=notes,
            overwrite_matching_label=overwrite_matching_label,
            auth_context=ctx,
        )
    )


def load_schedule_history_sync(
    *,
    auth_context: AuthContext | None = None,
) -> list[HistoricalCycleRecord]:
    """Synchronous convenience wrapper around `load_schedule_history` for Streamlit startup."""
    ctx = require_manager(auth_context)
    return run_async(load_schedule_history(auth_context=ctx))


async def _update_historical_record_counts_in_db(
    record_id: str,
    updated_counts: dict[str, int],
    updated_targets: dict[str, int],
    updated_notes: str,
    *,
    session: AsyncSession | None = None,
    auth_context: AuthContext | None = None,
) -> HistoricalCycleRecord:
    """
    Updates a `HistoricalCycleRecord`'s driver shift counts, targets, and notes in PostgreSQL.
    Requires Dispatch Manager authorization, locks the target row via `SELECT ... FOR UPDATE`,
    and raises `LookupError` if the target `record_id` has been deleted or does not exist.
    """
    require_manager(auth_context)
    if session is None:
        await init_db()

    async def _execute_update(db: AsyncSession) -> HistoricalCycleRecord:
        stmt = (
            select(HistoricalCycleRecordORM)
            .options(
                selectinload(HistoricalCycleRecordORM.driver_stat_rows),
                selectinload(HistoricalCycleRecordORM.grid_cell_rows),
            )
            .where(HistoricalCycleRecordORM.record_id == record_id)
            .with_for_update()
        )
        rec_orm = (await db.execute(stmt)).scalars().first()
        if rec_orm is None:
            raise LookupError(
                f"Historical cycle record '{record_id}' was not found or has been deleted."
            )

        clean_counts = {str(k): int(v) for k, v in updated_counts.items()}
        clean_targets = {str(k): int(v) for k, v in updated_targets.items()}
        all_drivers = sorted(set(clean_counts.keys()) | set(clean_targets.keys()))

        rec_orm.driver_shift_counts = clean_counts
        rec_orm.driver_targets = clean_targets
        rec_orm.notes = updated_notes or ""
        rec_orm.driver_stat_rows = [
            HistoricalDriverStatORM(
                record_id=rec_orm.record_id,
                driver_name=drv,
                shifts_worked=int(clean_counts.get(drv, 0)),
                target_shifts=int(clean_targets.get(drv, 8)),
            )
            for drv in all_drivers
        ]

        if session is None:
            await db.commit()
        else:
            await db.flush()
        return rec_orm.to_domain()

    if session is not None:
        return await _execute_update(session)
    async with get_db_session() as new_session:
        return await _execute_update(new_session)
