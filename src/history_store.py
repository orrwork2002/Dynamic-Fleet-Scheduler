"""Asynchronous PostgreSQL State Store & Schedule Archive for Neon Serverless Postgres."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import logging
from pathlib import Path
from typing import Dict, List, Optional, Tuple
import uuid

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

logger = logging.getLogger(__name__)

from src.database import (
    ActiveScheduleMetadataORM,
    AssignmentRecordORM,
    AsyncSessionLocal,
    CycleDateConfigORM,
    DriverProfileORM,
    HistoricalCycleRecordORM,
    SolverConfigORM,
    SystemConstraintParamsORM,
    VehicleSpecORM,
    get_background_event_loop,
    get_db_session,
    init_db,
)
from src.default_data import (
    build_control_panel_baseline_result,
    get_default_drivers,
    get_default_fleet,
)
from src.models import (
    OPEN_SHIFT_LABEL,
    AssignmentRecord,
    CycleDateConfig,
    DriverProfile,
    HistoricalCycleRecord,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
)

# Legacy path constants retained for signature backwards-compatibility
HISTORY_DIR = Path(__file__).resolve().parent.parent / "history"
DEFAULT_ARCHIVE_PATH = HISTORY_DIR / "schedule_archive.json"
DEFAULT_STATE_PATH = HISTORY_DIR / "app_state.json"


def run_async(coro):
    """
    Executes an async coroutine safely from synchronous Streamlit script runs
    on a persistent background event loop thread via `asyncio.run_coroutine_threadsafe`
    so `AsyncEngine` connections never cross event loops.
    """
    loop = get_background_event_loop()
    future = asyncio.run_coroutine_threadsafe(coro, loop)
    return future.result()


def _build_seed_historical_record() -> HistoricalCycleRecord:
    """Constructs the default seeded historical cycle record when the archive table is empty."""
    return HistoricalCycleRecord(
        record_id="cycle-2026-10-11",
        cycle_label="Prior 2-Week Cycle: Oct 11, 2026 – Oct 24, 2026",
        saved_at="2026-10-24 17:30:00",
        driver_shift_counts={
            "Alex": 8, "Taylor": 7, "Jordan": 8, "Morgan": 8, "Chris": 8,
            "Sam": 7, "Jamie": 8, "Casey": 6, "Riley": 8,
            "Dana": 8, "Avery": 8, "Reese": 7, "Quinn": 7, "Dakota": 8,
            "Harper": 8, "Logan": 6, "Peyton": 6, "Kendall": 8,
        },
        driver_targets={
            "Alex": 8, "Taylor": 7, "Jordan": 7, "Morgan": 8, "Chris": 8,
            "Sam": 7, "Jamie": 8, "Casey": 8, "Riley": 8,
            "Dana": 8, "Avery": 8, "Reese": 7, "Quinn": 7, "Dakota": 8,
            "Harper": 8, "Logan": 8, "Peyton": 6, "Kendall": 7,
        },
        grid_lookup_serialized={},
        notes="Seeded historical cycle: Casey (6 vs 8) and Logan (6 vs 8) were under-scheduled by 2 shifts.",
    )


# ==============================================================================
# 1. ASYNCHRONOUS POSTGRESQL CRUD FUNCTIONS
# ==============================================================================


async def save_persistent_app_state(
    fleet: List[VehicleSpec],
    drivers: List[DriverProfile],
    system_params: SystemConstraintParams,
    cycle_dates: CycleDateConfig,
    config: SolverConfig,
    schedule_result: Optional[ScheduleResult] = None,
    state_path: Path = DEFAULT_STATE_PATH,  # Unused; retained for API compatibility
    session: Optional[AsyncSession] = None,
) -> None:
    """
    Asynchronously persists all live settings, system constraint parameters,
    cycle dates, solver config, fleet specs (with grounded_from_day_idx junction rows),
    driver profiles (with available_weekdays, unavailable_days, and preferred_vehicles
    junction rows), and active schedule assignments directly to Neon PostgreSQL.
    """
    if session is None:
        await init_db()

    async def _execute_save(db: AsyncSession) -> None:
        # 1. Upsert singleton configuration tables
        await db.merge(SystemConstraintParamsORM.from_domain(system_params, row_id=1))
        await db.merge(CycleDateConfigORM.from_domain(cycle_dates, row_id=1))
        await db.merge(SolverConfigORM.from_domain(config, row_id=1))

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
        valid_driver_names = {d.name for d in drivers}
        for idx, drv in enumerate(drivers):
            db.add(
                DriverProfileORM.from_domain(
                    drv,
                    roster_order=idx,
                    valid_vehicle_ids=valid_vehicle_ids,
                )
            )
        await db.flush()

        # 6. Persist active ScheduleResult assignments and metadata
        if schedule_result is not None:
            seen_slots: set[Tuple[int, str, str]] = set()
            for a_rec in schedule_result.assignments:
                slot_key = (int(a_rec.day_idx), a_rec.vehicle, a_rec.shift)
                if (
                    a_rec.vehicle in valid_vehicle_ids
                    and a_rec.driver in valid_driver_names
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
            await db.merge(
                ActiveScheduleMetadataORM(
                    id=1,
                    status=schedule_result.status,
                    objective_value=float(schedule_result.objective_value),
                    solve_time_seconds=float(schedule_result.solve_time_seconds),
                    grid_lookup_serialized=grid_serialized,
                    driver_lookup_serialized=driver_serialized,
                    saved_at=datetime.now(),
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
    session: Optional[AsyncSession] = None,
    raise_on_error: bool = True,
) -> Optional[
    Tuple[
        List[VehicleSpec],
        List[DriverProfile],
        SystemConstraintParams,
        CycleDateConfig,
        SolverConfig,
        ScheduleResult,
    ]
]:
    """
    Asynchronously loads the saved application state from Neon PostgreSQL on startup.
    Returns `None` only if the database is genuinely empty (no vehicles or drivers saved yet).
    Raises on database read/connection exceptions when `raise_on_error=True` (default).
    """

    async def _execute_load(
        db: AsyncSession,
    ) -> Optional[
        Tuple[
            List[VehicleSpec],
            List[DriverProfile],
            SystemConstraintParams,
            CycleDateConfig,
            SolverConfig,
            ScheduleResult,
        ]
    ]:
        # Load vehicles with `grounding_record` junction table
        v_stmt = (
            select(VehicleSpecORM)
            .options(selectinload(VehicleSpecORM.grounding_record))
            .order_by(VehicleSpecORM.display_order, VehicleSpecORM.vehicle_id)
        )
        v_rows = (await db.execute(v_stmt)).scalars().all()
        if not v_rows:
            return None

        # Load drivers with all 3 junction tables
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
        drivers: List[DriverProfile] = []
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

        meta_orm = await db.get(ActiveScheduleMetadataORM, 1)
        a_stmt = select(AssignmentRecordORM).order_by(
            AssignmentRecordORM.day_idx,
            AssignmentRecordORM.vehicle,
            AssignmentRecordORM.shift,
        )
        a_rows = (await db.execute(a_stmt)).scalars().all()

        if meta_orm is not None or a_rows:
            assignments = [a.to_domain() for a in a_rows]
            valid_driver_names = {d.name for d in drivers}
            assigned_slot_map: Dict[Tuple[int, str, str], str] = {
                (int(a.day_idx), a.vehicle, a.shift): a.driver for a in assignments
            }
            grid_lookup: Dict[Tuple[int, str, str], str] = {}
            driver_lookup: Dict[Tuple[str, int], Tuple[str, str]] = {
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

            if not assignments and meta_orm is not None and meta_orm.driver_lookup_serialized:
                for k_str, val_list in meta_orm.driver_lookup_serialized.items():
                    parts = k_str.split("|")
                    if len(parts) == 2 and len(val_list) >= 2:
                        driver_lookup[(parts[0], int(parts[1]))] = (val_list[0], val_list[1])

            # Ensure relational AssignmentRecord rows populate grid_lookup & driver_lookup
            for a in assignments:
                grid_lookup[(a.day_idx, a.vehicle, a.shift)] = a.driver
                driver_lookup[(a.driver, a.day_idx)] = (a.shift, a.vehicle)

            # Sync unlocked days with current vehicle Active/Grounded state
            freeze_cutoff = max(0, int(config.freeze_before_day_idx))
            for day_idx, _, _, _ in cycle_dates.day_labels:
                if day_idx < freeze_cutoff:
                    continue
                for v_spec in fleet:
                    is_act = v_spec.is_active_on_day(day_idx)
                    for shf in ("Morning", "Afternoon"):
                        if not is_act:
                            grid_lookup[(day_idx, v_spec.vehicle_id, shf)] = "GROUNDED"
                        elif grid_lookup.get((day_idx, v_spec.vehicle_id, shf)) in (None, "GROUNDED"):
                            grid_lookup[(day_idx, v_spec.vehicle_id, shf)] = "UNASSIGNED (Click Solve)"

            result = ScheduleResult(
                status=meta_orm.status if meta_orm else "OPTIMAL",
                objective_value=float(meta_orm.objective_value) if meta_orm else 0.0,
                solve_time_seconds=float(meta_orm.solve_time_seconds) if meta_orm else 0.0,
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
    session: Optional[AsyncSession] = None,
) -> None:
    """Clears all active app state tables in PostgreSQL so factory defaults reload."""
    if session is None:
        await init_db()

    async def _execute_reset(db: AsyncSession) -> None:
        await db.execute(delete(AssignmentRecordORM))
        await db.execute(delete(ActiveScheduleMetadataORM))
        await db.execute(delete(DriverProfileORM))
        await db.execute(delete(VehicleSpecORM))
        await db.execute(delete(SystemConstraintParamsORM))
        await db.execute(delete(CycleDateConfigORM))
        await db.execute(delete(SolverConfigORM))
        await db.commit()

    if session is not None:
        await _execute_reset(session)
    else:
        async with get_db_session() as new_session:
            await _execute_reset(new_session)


async def load_schedule_history(
    archive_path: Path = DEFAULT_ARCHIVE_PATH,  # Unused; retained for API compatibility
    session: Optional[AsyncSession] = None,
) -> List[HistoricalCycleRecord]:
    """
    Asynchronously loads all archived `HistoricalCycleRecord` rows from Neon PostgreSQL.
    Seeds the initial historical record if the archive table is empty.
    """
    if session is None:
        await init_db()

    async def _execute_load_history(db: AsyncSession) -> List[HistoricalCycleRecord]:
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
    except Exception:
        return []


async def save_history_records(
    records: List[HistoricalCycleRecord],
    archive_path: Path = DEFAULT_ARCHIVE_PATH,  # Unused; retained for API compatibility
    session: Optional[AsyncSession] = None,
) -> None:
    """Asynchronously replaces or synchronizes the full list of `HistoricalCycleRecord` items in PostgreSQL."""
    if session is None:
        await init_db()

    async def _execute_save_records(db: AsyncSession) -> None:
        await db.execute(delete(HistoricalCycleRecordORM))
        await db.flush()
        for rec in records:
            db.add(HistoricalCycleRecordORM.from_domain(rec))
        await db.commit()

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
    session: Optional[AsyncSession] = None,
) -> HistoricalCycleRecord:
    """
    Asynchronously archives a solved or imported `ScheduleResult` into PostgreSQL
    (`historical_cycle_records`, `historical_driver_stats`, and `historical_grid_cells`).
    If `overwrite_matching_label` is True and a record with the same `cycle_label`
    (case-insensitive) exists, updates that record in-place.
    """
    if session is None:
        await init_db()

    shift_counts: Dict[str, int] = {}
    targets: Dict[str, int] = {}
    for prof in result.driver_profiles:
        worked = sum(
            1
            for t in range(result.cycle_dates.cycle_length_days)
            if result.driver_lookup.get((prof.name, t), ("OFF", "—"))[0] != "OFF"
        )
        shift_counts[prof.name] = worked
        targets[prof.name] = prof.target_2wk

    serialized_grid = {
        f"{day_idx}|{veh}|{shift}": drv
        for (day_idx, veh, shift), drv in result.grid_lookup.items()
    }

    async def _execute_archive(db: AsyncSession) -> HistoricalCycleRecord:
        # Ensure seed record exists if table is completely empty
        count_stmt = select(HistoricalCycleRecordORM.record_id).limit(1)
        has_any = (await db.execute(count_stmt)).scalar_one_or_none()
        if has_any is None:
            seed_rec = _build_seed_historical_record()
            if seed_rec.cycle_label.strip().lower() != cycle_label.strip().lower():
                db.add(HistoricalCycleRecordORM.from_domain(seed_rec))
                await db.flush()

        existing_orm: Optional[HistoricalCycleRecordORM] = None
        if overwrite_matching_label:
            stmt = select(HistoricalCycleRecordORM).where(
                HistoricalCycleRecordORM.cycle_label.ilike(cycle_label.strip())
            )
            existing_orm = (await db.execute(stmt)).scalars().first()

        if existing_orm is not None:
            rec_id = existing_orm.record_id
            await db.delete(existing_orm)
            await db.flush()
        else:
            rec_id = f"cycle-{uuid.uuid4().hex[:8]}"

        new_rec = HistoricalCycleRecord(
            record_id=rec_id,
            cycle_label=cycle_label,
            saved_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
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
    drivers: List[DriverProfile],
    past_record: HistoricalCycleRecord,
    fair_share_benchmark: int = 8,
    boost_shift_bonus: int = 1,
    all_records: Optional[List[HistoricalCycleRecord]] = None,
) -> List[DriverProfile]:
    """
    Updates each driver's `previous_cycle_shifts`, computes `last_30_days_shifts` (using the last 2
    archived cycles when available), and sets `priority_boost = True` for under-scheduled drivers.
    """
    updated: List[DriverProfile] = []
    recent_two = (all_records or [past_record])[:2]
    for d in drivers:
        prev_shifts = past_record.driver_shift_counts.get(d.name, d.previous_cycle_shifts)
        prev_target = past_record.driver_targets.get(d.name, d.target_2wk)
        d.previous_cycle_shifts = prev_shifts

        if len(recent_two) >= 2:
            d.last_30_days_shifts = sum(
                r.driver_shift_counts.get(d.name, prev_shifts) for r in recent_two
            )
        else:
            d.last_30_days_shifts = prev_shifts * 2

        under_target = prev_shifts < prev_target
        under_benchmark = (prev_shifts < fair_share_benchmark) and (len(d.available_weekdays) >= 5)

        if under_target or under_benchmark:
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
    fleet: List[VehicleSpec],
    drivers: List[DriverProfile],
    system_params: SystemConstraintParams,
    cycle_dates: CycleDateConfig,
    config: SolverConfig,
    schedule_result: Optional[ScheduleResult] = None,
) -> None:
    """Synchronous convenience wrapper around `save_persistent_app_state` for Streamlit callbacks."""
    run_async(
        save_persistent_app_state(
            fleet=fleet,
            drivers=drivers,
            system_params=system_params,
            cycle_dates=cycle_dates,
            config=config,
            schedule_result=schedule_result,
        )
    )


def load_persistent_app_state_sync(
    raise_on_error: bool = True,
) -> Optional[
    Tuple[
        List[VehicleSpec],
        List[DriverProfile],
        SystemConstraintParams,
        CycleDateConfig,
        SolverConfig,
        ScheduleResult,
    ]
]:
    """Synchronous convenience wrapper around `load_persistent_app_state` for Streamlit startup."""
    return run_async(load_persistent_app_state(raise_on_error=raise_on_error))


def archive_current_schedule_sync(
    result: ScheduleResult,
    cycle_label: str,
    notes: str = "",
    overwrite_matching_label: bool = True,
) -> HistoricalCycleRecord:
    """Synchronous convenience wrapper around `archive_current_schedule` for Streamlit callbacks."""
    return run_async(
        archive_current_schedule(
            result=result,
            cycle_label=cycle_label,
            notes=notes,
            overwrite_matching_label=overwrite_matching_label,
        )
    )


def load_schedule_history_sync() -> List[HistoricalCycleRecord]:
    """Synchronous convenience wrapper around `load_schedule_history` for Streamlit startup."""
    return run_async(load_schedule_history())

# --- Merged via refactoring_blueprint.txt ---
async def _update_historical_record_counts_in_db(
    record_id: str,
    updated_counts: Dict[str, int],
    updated_targets: Dict[str, int],
    updated_notes: str,
) -> None:
    """Updates a `HistoricalCycleRecord`'s driver shift counts, targets, and notes in PostgreSQL."""
    await init_db()
    async with get_db_session() as session:
        rec_orm = await session.get(HistoricalCycleRecordORM, record_id)
        if rec_orm is not None:
            dom = rec_orm.to_domain()
            dom.driver_shift_counts = updated_counts
            dom.driver_targets = updated_targets
            dom.notes = updated_notes
            await session.delete(rec_orm)
            await session.flush()
            session.add(HistoricalCycleRecordORM.from_domain(dom))
            await session.commit()
