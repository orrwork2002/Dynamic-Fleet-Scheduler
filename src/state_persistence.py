"""Tier 2 Persistence Layer: Atomic State Synchronization, Roster & Metadata Persistence."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import streamlit as st
from sqlalchemy import and_, delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from src.auth import AuthContext, require_manager, require_passcode
from src.auth_store import clear_driver_pin_in_session
from src.database import (
    ARCHIVE_SNAPSHOTS_META_ID,
    DRAFT_SANDBOX_META_ID,
    EMAIL_SETTINGS_META_ID,
    PAYLOAD_JSON_KEY,
    PRIMARY_ACTIVE_META_ID,
    STACKED_BLOCKS_META_ID,
    ActiveScheduleMetadataORM,
    AssignmentRecordORM,
    CycleDateConfigORM,
    DatabaseConfigurationError,
    DriverAvailableWeekdayORM,
    DriverPreferredVehicleORM,
    DriverProfileORM,
    DriverUnavailableDayORM,
    HistoricalCycleRecordORM,
    SolverConfigORM,
    SystemConstraintParamsORM,
    VehicleGroundedDayORM,
    VehicleSpecORM,
    get_db_session,
    init_db,
)
from src.history_store import run_async
from src.mid_cycle_freeze import find_immediately_preceding_published_block
from src.models import (
    ALL_VEHICLES,
    DRIVER_EMAILS,
    OPEN_SHIFT_LABEL,
    SEAT_2_SUFFIX,
    CycleDateConfig,
    DriverProfile,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
    _get_vehicle_crew_size,
    _is_driver_fill_in,
    _is_driver_two_person_qualified,
    _normalize_crew_size,
    is_synthetic_slot_status,
)
from src.ranking_engine import DriverRankingSnapshot
from src.ranking_store import (
    SessionFactory,
    _execute_get_ranking_policy,
    apply_driver_ranking_value_changes,
    compute_live_ranking_snapshots_db,
)
from src.schedule_block_windows import (
    extract_cycle_dates_from_raw_stacked_blocks,
    find_overlapping_block_windows,
    format_primary_overlap_error,
)
from src.schedule_consistency import (
    is_solution_status,
    resolve_consistency_reference_blocks,
)
from src.serialization import (
    _deserialize_schedule_result,
    _rebuild_assignments_and_lookups_from_grid,
    _serialize_schedule_result,
)
from src.solver import FleetScheduleSolver

logger = logging.getLogger(__name__)


def _normalize_utc_dt(value: datetime | None) -> datetime | None:
    """Normalizes naive (SQLite) or aware `datetime` values to UTC for version comparisons."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _strip_smtp_passwords(raw_cfg: dict[str, Any]) -> dict[str, Any]:
    """Removes plaintext SMTP password fields before persisting metadata."""
    return {
        str(k): v
        for k, v in raw_cfg.items()
        if str(k).strip().lower() not in ("password", "smtp_password")
    }


def _build_upsert_stmt(
    session: AsyncSession,
    model: Any,
    values: dict[str, Any],
    index_elements: list[str],
    update_values: dict[str, Any],
) -> Any:
    """Constructs a PostgreSQL or SQLite `INSERT ... ON CONFLICT DO UPDATE` statement."""
    bind = session.get_bind()
    dialect_name = bind.dialect.name if bind is not None else "postgresql"
    if dialect_name == "sqlite":
        return (
            sqlite_insert(model)
            .values(**values)
            .on_conflict_do_update(index_elements=index_elements, set_=update_values)
        )
    return (
        pg_insert(model)
        .values(**values)
        .on_conflict_do_update(index_elements=index_elements, set_=update_values)
    )


async def _resolve_cycle_length_days(session: AsyncSession, fallback: int = 14) -> int:
    """Reads the active cycle horizon length from `CycleDateConfigORM(id=1)`."""
    cd_orm = await session.get(CycleDateConfigORM, 1)
    if cd_orm is not None and cd_orm.cycle_length_days is not None:
        return max(1, int(cd_orm.cycle_length_days))
    return max(1, int(fallback))


def _decode_meta_payload(
    meta_orm: ActiveScheduleMetadataORM | None,
) -> dict[str, Any] | None:
    """Decodes the JSON payload stored inside an `ActiveScheduleMetadataORM` row."""
    if meta_orm is None or not meta_orm.grid_lookup_serialized:
        return None
    raw_dict = dict(meta_orm.grid_lookup_serialized)
    if PAYLOAD_JSON_KEY in raw_dict:
        try:
            decoded = json.loads(raw_dict[PAYLOAD_JSON_KEY])
            return decoded if isinstance(decoded, dict) else None
        except (ValueError, TypeError):
            return None
    return raw_dict


async def _load_json_meta_row(
    session: AsyncSession,
    row_id: int,
    *,
    for_update: bool = False,
) -> dict[str, Any] | None:
    """Loads a JSON payload stored inside `ActiveScheduleMetadataORM(id=row_id)`."""
    stmt = select(ActiveScheduleMetadataORM).where(
        ActiveScheduleMetadataORM.id == row_id
    )
    if for_update:
        stmt = stmt.with_for_update()
    meta_orm = (await session.execute(stmt)).scalars().first()
    return _decode_meta_payload(meta_orm)


_ROW_UNSET: Any = object()


async def _save_json_meta_row(
    session: AsyncSession,
    row_id: int,
    status_label: str,
    payload: dict[str, Any],
    *,
    expected_saved_at: datetime | None = None,
    require_existing: bool = False,
    existing_row: Any = _ROW_UNSET,
) -> datetime:
    """
    Persists a JSON payload into `ActiveScheduleMetadataORM(id=row_id)` under a
    `SELECT ... FOR UPDATE` row lock (or `ON CONFLICT DO UPDATE` upsert on first write),
    refusing stale versions (`ValueError`) or missing targets (`LookupError`).
    When `existing_row` is supplied by a caller that already locked `row_id`, reuses it
    without issuing a redundant `SELECT ... FOR UPDATE`.
    """
    encoded = {PAYLOAD_JSON_KEY: json.dumps(payload)}
    now_utc = datetime.now(UTC)

    if existing_row is _ROW_UNSET:
        stmt = (
            select(ActiveScheduleMetadataORM)
            .where(ActiveScheduleMetadataORM.id == row_id)
            .with_for_update()
        )
        existing: ActiveScheduleMetadataORM | None = (
            (await session.execute(stmt)).scalars().first()
        )
    else:
        existing = existing_row

    if existing is None and (require_existing or expected_saved_at is not None):
        raise LookupError(f"Metadata row id={row_id} not found or has been deleted.")

    if (
        expected_saved_at is not None
        and existing is not None
        and _normalize_utc_dt(existing.saved_at) != _normalize_utc_dt(expected_saved_at)
    ):
        raise ValueError(
            f"Stale metadata version for row id={row_id}; reload before saving."
        )

    if existing is not None:
        existing.status = status_label[:120]
        existing.objective_value = 0.0
        existing.solve_time_seconds = 0.0
        existing.grid_lookup_serialized = encoded
        existing.driver_lookup_serialized = {}
        existing.saved_at = now_utc
        flag_modified(existing, "grid_lookup_serialized")
        flag_modified(existing, "driver_lookup_serialized")
    else:
        upsert_stmt = _build_upsert_stmt(
            session,
            ActiveScheduleMetadataORM,
            values={
                "id": row_id,
                "status": status_label[:120],
                "objective_value": 0.0,
                "solve_time_seconds": 0.0,
                "grid_lookup_serialized": encoded,
                "driver_lookup_serialized": {},
                "saved_at": now_utc,
            },
            index_elements=["id"],
            update_values={
                "status": status_label[:120],
                "objective_value": 0.0,
                "solve_time_seconds": 0.0,
                "grid_lookup_serialized": encoded,
                "driver_lookup_serialized": {},
                "saved_at": now_utc,
            },
        )
        await session.execute(upsert_stmt)

    return now_utc


async def _upsert_email_settings_in_session(
    session: AsyncSession,
    *,
    custom_emails: dict[str, str] | None = None,
    smtp_config: dict[str, Any] | None = None,
    vehicle_crew_sizes: dict[str, int] | None = None,
    driver_two_person_qualified: dict[str, bool] | None = None,
    driver_fill_in: dict[str, bool] | None = None,
    enable_schedule_consistency: bool | None = None,
    email_updates: dict[str, str] | None = None,
    qual_updates: dict[str, bool] | None = None,
    fill_in_updates: dict[str, bool] | None = None,
    remove_drivers: Sequence[str] = (),
    expected_saved_at: datetime | None = None,
) -> dict[str, Any]:
    """
    Merges and persists `EMAIL_SETTINGS_META_ID` (`id=5`) inside an existing DB transaction
    under a single `SELECT ... FOR UPDATE` lock without reading `st.session_state` or storing
    `email_dispatch_log` (which lives in append-only `EmailDispatchLogORM`).
    """
    stmt = (
        select(ActiveScheduleMetadataORM)
        .where(ActiveScheduleMetadataORM.id == EMAIL_SETTINGS_META_ID)
        .with_for_update()
    )
    existing = (await session.execute(stmt)).scalars().first()

    if existing is None and expected_saved_at is not None:
        raise LookupError(
            f"Metadata row id={EMAIL_SETTINGS_META_ID} not found or has been deleted."
        )
    if (
        expected_saved_at is not None
        and existing is not None
        and _normalize_utc_dt(existing.saved_at) != _normalize_utc_dt(expected_saved_at)
    ):
        raise ValueError(
            f"Stale metadata version for row id={EMAIL_SETTINGS_META_ID}; reload before saving."
        )

    existing_bundle = _decode_meta_payload(existing)
    base_bundle: dict[str, Any] = (
        dict(existing_bundle) if isinstance(existing_bundle, dict) else {}
    )

    emails_final = (
        dict(custom_emails)
        if custom_emails is not None
        else (
            dict(base_bundle["custom_driver_emails"])
            if isinstance(base_bundle.get("custom_driver_emails"), dict)
            else dict(DRIVER_EMAILS)
        )
    )
    if email_updates:
        for drv_name, drv_email in email_updates.items():
            if drv_name and drv_email:
                emails_final[str(drv_name)] = str(drv_email)
    for rem_drv in remove_drivers:
        emails_final.pop(rem_drv, None)

    raw_smtp = (
        dict(smtp_config)
        if smtp_config is not None
        else (
            dict(base_bundle["smtp_config"])
            if isinstance(base_bundle.get("smtp_config"), dict)
            else {}
        )
    )
    smtp_final = _strip_smtp_passwords(raw_smtp)

    crew_source = (
        vehicle_crew_sizes
        if vehicle_crew_sizes is not None
        else (
            base_bundle["vehicle_crew_sizes"]
            if isinstance(base_bundle.get("vehicle_crew_sizes"), dict)
            else {v_id: 1 for v_id in ALL_VEHICLES}
        )
    )
    crew_final = {str(k): _normalize_crew_size(v) for k, v in crew_source.items()}

    qual_source = (
        driver_two_person_qualified
        if driver_two_person_qualified is not None
        else (
            base_bundle["driver_two_person_qualified"]
            if isinstance(base_bundle.get("driver_two_person_qualified"), dict)
            else {}
        )
    )
    qual_final = {str(k): bool(v) for k, v in qual_source.items()}
    if qual_updates:
        for drv_name, is_qual in qual_updates.items():
            if drv_name:
                qual_final[str(drv_name)] = bool(is_qual)
    for rem_drv in remove_drivers:
        qual_final.pop(rem_drv, None)

    fill_in_source = (
        driver_fill_in
        if driver_fill_in is not None
        else (
            base_bundle["driver_fill_in"]
            if isinstance(base_bundle.get("driver_fill_in"), dict)
            else {}
        )
    )
    fill_in_final = {str(k): bool(v) for k, v in fill_in_source.items()}
    if fill_in_updates:
        for drv_name, is_fill in fill_in_updates.items():
            if drv_name:
                fill_in_final[str(drv_name)] = bool(is_fill)
    for rem_drv in remove_drivers:
        fill_in_final.pop(rem_drv, None)

    enable_consistency_final = (
        bool(enable_schedule_consistency)
        if enable_schedule_consistency is not None
        else bool(base_bundle.get("enable_schedule_consistency", False))
    )

    payload: dict[str, Any] = {
        "custom_driver_emails": emails_final,
        "smtp_config": smtp_final,
        "vehicle_crew_sizes": crew_final,
        "driver_two_person_qualified": qual_final,
        "driver_fill_in": fill_in_final,
        "enable_schedule_consistency": enable_consistency_final,
    }
    status_label = (
        f"SETTINGS ({len(emails_final)} drivers, "
        f"{sum(1 for v in crew_final.values() if v == 2)} 2-crew)"
    )[:120]
    await _save_json_meta_row(
        session,
        EMAIL_SETTINGS_META_ID,
        status_label=status_label,
        payload=payload,
        expected_saved_at=expected_saved_at,
        existing_row=existing,
    )
    return payload


def _format_published_version_token(
    primary_saved_at: datetime | None,
    stacked_saved_at: datetime | None,
) -> str | None:
    """Builds a deterministic version token from published metadata `saved_at` timestamps."""
    primary_dt = _normalize_utc_dt(primary_saved_at)
    stacked_dt = _normalize_utc_dt(stacked_saved_at)
    primary_ts = primary_dt.isoformat() if primary_dt is not None else ""
    stacked_ts = stacked_dt.isoformat() if stacked_dt is not None else ""
    if not primary_ts and not stacked_ts:
        return None
    return f"{primary_ts}|{stacked_ts}"


async def get_published_schedule_version_token(
    *,
    auth_context: AuthContext | None = None,
    session: AsyncSession | None = None,
) -> str | None:
    """
    Lightweight read probe returning a version token derived from the `saved_at` timestamps
    of published schedule metadata rows (`id=1` Primary Active and `id=3` Stacked Blocks).
    Enforces `require_passcode(auth_context)` and returns `None` when neither row exists.
    """
    require_passcode(auth_context)

    async def _run_probe(read_session: AsyncSession) -> str | None:
        rows = (
            await read_session.execute(
                select(
                    ActiveScheduleMetadataORM.id,
                    ActiveScheduleMetadataORM.saved_at,
                ).where(
                    ActiveScheduleMetadataORM.id.in_(
                        (PRIMARY_ACTIVE_META_ID, STACKED_BLOCKS_META_ID)
                    )
                )
            )
        ).all()
        if not rows:
            return None
        by_id: dict[int, datetime | None] = {
            int(row_id): saved_at for row_id, saved_at in rows
        }
        return _format_published_version_token(
            by_id.get(PRIMARY_ACTIVE_META_ID),
            by_id.get(STACKED_BLOCKS_META_ID),
        )

    if session is not None:
        return await _run_probe(session)

    await init_db()
    async with get_db_session() as own_session:
        return await _run_probe(own_session)


async def _load_extended_state_from_db(
    *,
    auth_context: AuthContext | None = None,
    session: AsyncSession | None = None,
) -> tuple[
    dict[str, Any] | None,
    list[dict[str, Any]],
    dict[str, dict[str, Any]],
    dict[str, Any],
]:
    """
    Loads `(draft_payload, stacked_blocks_list, archive_snapshots_map, email_meta_bundle)`
    from PostgreSQL. Enforces `require_passcode(auth_context)`: skips `id=2` (drafts) and
    `id=4` (archives) and strips manager-only `id=5` fields unless `ctx.is_manager`.
    """
    ctx = require_passcode(auth_context)

    async def _run_read(
        read_session: AsyncSession,
    ) -> tuple[
        dict[str, Any] | None,
        list[dict[str, Any]],
        dict[str, dict[str, Any]],
        dict[str, Any],
    ]:
        draft_data: dict[str, Any] | None = None
        draft_saved_at_iso: str | None = None
        archive_wrapper: dict[str, Any] | None = None
        if ctx.is_manager:
            draft_data = await _load_json_meta_row(read_session, DRAFT_SANDBOX_META_ID)
            if draft_data is not None:
                draft_meta = await read_session.get(
                    ActiveScheduleMetadataORM, DRAFT_SANDBOX_META_ID
                )
                draft_saved_dt = (
                    _normalize_utc_dt(draft_meta.saved_at)
                    if draft_meta is not None
                    else None
                )
                if draft_saved_dt is not None:
                    draft_saved_at_iso = draft_saved_dt.isoformat()
            archive_wrapper = await _load_json_meta_row(
                read_session, ARCHIVE_SNAPSHOTS_META_ID
            )

        stacked_meta = await read_session.get(
            ActiveScheduleMetadataORM, STACKED_BLOCKS_META_ID
        )
        stacked_wrapper = _decode_meta_payload(stacked_meta)
        email_wrapper = await _load_json_meta_row(read_session, EMAIL_SETTINGS_META_ID)

        primary_meta = await read_session.get(ActiveScheduleMetadataORM, 1)
        if primary_meta is None and PRIMARY_ACTIVE_META_ID != 1:
            primary_meta = await read_session.get(
                ActiveScheduleMetadataORM, PRIMARY_ACTIVE_META_ID
            )

        a_rows = (
            (
                await read_session.execute(
                    select(AssignmentRecordORM).order_by(
                        AssignmentRecordORM.day_idx,
                        AssignmentRecordORM.vehicle,
                        AssignmentRecordORM.shift,
                    )
                )
            )
            .scalars()
            .all()
        )
        d_rows = (await read_session.execute(select(DriverProfileORM))).scalars().all()
        valid_driver_names = {d.name for d in d_rows}

        stacked_list: list[dict[str, Any]] = []
        if stacked_wrapper and isinstance(stacked_wrapper.get("blocks"), list):
            stacked_list = list(stacked_wrapper["blocks"])

        archive_map: dict[str, dict[str, Any]] = {}
        if (
            ctx.is_manager
            and archive_wrapper
            and isinstance(archive_wrapper.get("snapshots"), dict)
        ):
            archive_map = dict(archive_wrapper["snapshots"])

        raw_email_bundle: dict[str, Any] = (
            dict(email_wrapper) if isinstance(email_wrapper, dict) else {}
        )
        if ctx.is_manager:
            email_bundle: dict[str, Any] = dict(raw_email_bundle)
            if isinstance(email_bundle.get("smtp_config"), dict):
                email_bundle["smtp_config"] = _strip_smtp_passwords(
                    email_bundle["smtp_config"]
                )
        else:
            # Strip all manager-only fields (custom_driver_emails, smtp_config, email_dispatch_log)
            email_bundle = {}
            if isinstance(raw_email_bundle.get("vehicle_crew_sizes"), dict):
                email_bundle["vehicle_crew_sizes"] = dict(
                    raw_email_bundle["vehicle_crew_sizes"]
                )
            if isinstance(raw_email_bundle.get("driver_two_person_qualified"), dict):
                email_bundle["driver_two_person_qualified"] = dict(
                    raw_email_bundle["driver_two_person_qualified"]
                )
            if isinstance(raw_email_bundle.get("driver_fill_in"), dict):
                email_bundle["driver_fill_in"] = {
                    str(k): bool(v)
                    for k, v in raw_email_bundle["driver_fill_in"].items()
                }

        primary_grid: dict[str, str] = {}
        if primary_meta is not None and primary_meta.grid_lookup_serialized:
            raw_grid = dict(primary_meta.grid_lookup_serialized)
            if PAYLOAD_JSON_KEY in raw_grid:
                try:
                    loaded_payload = json.loads(raw_grid[PAYLOAD_JSON_KEY])
                    if isinstance(loaded_payload, dict):
                        raw_grid = loaded_payload
                except (ValueError, TypeError):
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
        pub_version_token = _format_published_version_token(
            primary_meta.saved_at if primary_meta is not None else None,
            stacked_meta.saved_at if stacked_meta is not None else None,
        )
        if pub_version_token is not None:
            email_bundle["__published_schedule_version_token__"] = pub_version_token
        if ctx.is_manager and draft_saved_at_iso is not None:
            email_bundle["__draft_schedule_saved_at__"] = draft_saved_at_iso
        return draft_data, stacked_list, archive_map, email_bundle

    if session is not None:
        return await _run_read(session)

    await init_db()
    async with get_db_session() as own_session:
        return await _run_read(own_session)


async def _save_email_settings_and_log_to_db(
    custom_emails: dict[str, str] | None = None,
    smtp_config: dict[str, Any] | None = None,
    vehicle_crew_sizes: dict[str, int] | None = None,
    driver_two_person_qualified: dict[str, bool] | None = None,
    driver_fill_in: dict[str, bool] | None = None,
    *,
    session: AsyncSession | None = None,
    auth_context: AuthContext | None = None,
    expected_saved_at: datetime | None = None,
) -> dict[str, Any]:
    """
    Persists the Driver Email Directory, non-secret SMTP configuration, `vehicle_crew_sizes`,
    `driver_two_person_qualified`, and `driver_fill_in` in PostgreSQL (`id=5`).
    Requires Dispatch Manager authorization. SMTP passwords are never persisted to PostgreSQL
    and `st.session_state` is never mutated on the DB thread; callers receive the saved dict.
    """
    require_manager(auth_context)

    raw_smtp: dict[str, Any] | None = (
        dict(smtp_config) if smtp_config is not None else None
    )
    if raw_smtp is not None:
        for pw_key in ("password", "smtp_password", "SMTP_PASSWORD"):
            raw_smtp.pop(pw_key, None)

    if session is not None:
        saved_payload = await _upsert_email_settings_in_session(
            session,
            custom_emails=custom_emails,
            smtp_config=raw_smtp,
            vehicle_crew_sizes=vehicle_crew_sizes,
            driver_two_person_qualified=driver_two_person_qualified,
            driver_fill_in=driver_fill_in,
            expected_saved_at=expected_saved_at,
        )
        await session.flush()
    else:
        await init_db()
        async with get_db_session() as own_session:
            saved_payload = await _upsert_email_settings_in_session(
                own_session,
                custom_emails=custom_emails,
                smtp_config=raw_smtp,
                vehicle_crew_sizes=vehicle_crew_sizes,
                driver_two_person_qualified=driver_two_person_qualified,
                driver_fill_in=driver_fill_in,
                expected_saved_at=expected_saved_at,
            )
            await own_session.commit()

    return saved_payload


_save_email_settings_to_db = _save_email_settings_and_log_to_db


async def _add_new_driver_to_roster_db(
    new_driver: DriverProfile,
    driver_email: str,
    *,
    session: AsyncSession | None = None,
    auth_context: AuthContext | None = None,
) -> dict[str, Any]:
    """
    Atomically adds a new driver to `driver_profiles` (and junction tables), updates
    `system_constraint_params` headcounts, initializes `driver_lookup_serialized` across
    the dynamic `cycle_length_days`, and saves their email/qualification in `id=5` within
    one single row-locked transaction in canonical lock order
    (`SystemConstraintParamsORM(1)` -> `DriverProfileORM` -> `ActiveScheduleMetadataORM(1)`
    -> `ActiveScheduleMetadataORM(5)`).
    Requires Dispatch Manager authorization. Never mutates `st.session_state` on the DB thread.
    """
    require_manager(auth_context)
    clean_email = driver_email.strip()
    is_two_person = _is_driver_two_person_qualified(new_driver)
    is_fill_in = _is_driver_fill_in(new_driver)

    async def _run_in_tx(tx_session: AsyncSession) -> dict[str, Any]:
        now_utc = datetime.now(UTC)
        # Canonical lock order: SystemConstraintParamsORM(1) -> DriverProfileORM -> Meta(1) -> Meta(5)
        sp_orm = (
            (
                await tx_session.execute(
                    select(SystemConstraintParamsORM)
                    .where(SystemConstraintParamsORM.id == 1)
                    .with_for_update()
                )
            )
            .scalars()
            .first()
        )

        existing = (
            (
                await tx_session.execute(
                    select(DriverProfileORM)
                    .where(DriverProfileORM.name == new_driver.name)
                    .with_for_update()
                )
            )
            .scalars()
            .first()
        )
        if existing is not None:
            raise ValueError(
                f"Driver '{new_driver.name}' already exists on the roster."
            )

        v_rows = (await tx_session.execute(select(VehicleSpecORM))).scalars().all()
        valid_vids = {v.vehicle_id for v in v_rows} or set(ALL_VEHICLES)

        d_rows = (await tx_session.execute(select(DriverProfileORM))).scalars().all()
        next_order = len(d_rows)

        tx_session.add(
            DriverProfileORM.from_domain(
                new_driver,
                roster_order=next_order,
                valid_vehicle_ids=valid_vids,
            )
        )
        await tx_session.flush()

        all_d_rows = (
            (await tx_session.execute(select(DriverProfileORM))).scalars().all()
        )
        am_cnt = sum(1 for d in all_d_rows if d.shift_type == "Morning")
        pm_cnt = sum(1 for d in all_d_rows if d.shift_type == "Afternoon")

        if sp_orm is not None:
            sp_orm.total_driver_headcount = len(all_d_rows)
            sp_orm.morning_drivers_headcount = am_cnt
            sp_orm.afternoon_drivers_headcount = pm_cnt
            sp_orm.updated_at = now_utc

        cycle_len = await _resolve_cycle_length_days(tx_session)
        meta_orm = (
            (
                await tx_session.execute(
                    select(ActiveScheduleMetadataORM)
                    .where(ActiveScheduleMetadataORM.id == PRIMARY_ACTIVE_META_ID)
                    .with_for_update()
                )
            )
            .scalars()
            .first()
        )
        if meta_orm is not None:
            drv_ser = dict(meta_orm.driver_lookup_serialized or {})
            for t in range(cycle_len):
                # Preserve any existing shifts or call-out entries if a former driver is re-added mid-cycle.
                drv_ser.setdefault(f"{new_driver.name}|{t}", ["OFF", "—"])
            meta_orm.driver_lookup_serialized = drv_ser
            meta_orm.saved_at = now_utc
            flag_modified(meta_orm, "driver_lookup_serialized")

        return await _upsert_email_settings_in_session(
            tx_session,
            email_updates={new_driver.name: clean_email} if clean_email else None,
            qual_updates={new_driver.name: is_two_person},
            fill_in_updates={new_driver.name: is_fill_in},
        )

    if session is not None:
        saved_bundle = await _run_in_tx(session)
        await session.flush()
    else:
        await init_db()
        async with get_db_session() as own_session:
            saved_bundle = await _run_in_tx(own_session)
            await own_session.commit()

    return saved_bundle


async def _remove_driver_from_roster_db(
    driver_name: str,
    *,
    session: AsyncSession | None = None,
    auth_context: AuthContext | None = None,
) -> int:
    """
    Atomically removes `driver_name` from the active `driver_profiles` roster, updates
    active headcount totals, removes them from `id=5` email/qualification settings, and
    revokes their personal Driver PIN (`driver_pins.pin_version` bump with
    `CLEARED_DRIVER_PIN_HASH`) inside one single row-locked transaction in canonical lock
    order (`SystemConstraintParamsORM(1)` -> `DriverProfileORM` ->
    `ActiveScheduleMetadataORM(1)` -> `ActiveScheduleMetadataORM(5)` -> `DriverPinORM`).
    Leaves all existing shifts on the current schedule, stacked blocks, and historic
    schedules completely intact.
    Returns the number of existing shifts preserved on the current schedule.
    Raises `LookupError` if `driver_name` does not exist.
    Requires Dispatch Manager auth. Never mutates `st.session_state` on the DB thread.
    """
    ctx = require_manager(auth_context)
    actor = ctx.manager_email or "manager"

    async def _run_in_tx(tx_session: AsyncSession) -> int:
        now_utc = datetime.now(UTC)
        # Canonical lock order: SystemConstraintParamsORM(1) -> DriverProfileORM -> Meta(1) -> Meta(5) -> DriverPinORM
        sp_orm = (
            (
                await tx_session.execute(
                    select(SystemConstraintParamsORM)
                    .where(SystemConstraintParamsORM.id == 1)
                    .with_for_update()
                )
            )
            .scalars()
            .first()
        )

        target_driver = (
            (
                await tx_session.execute(
                    select(DriverProfileORM)
                    .where(DriverProfileORM.name == driver_name)
                    .with_for_update()
                )
            )
            .scalars()
            .first()
        )
        if target_driver is None:
            raise LookupError(f"Driver '{driver_name}' not found on the roster.")

        existing_assigns = (
            (
                await tx_session.execute(
                    select(AssignmentRecordORM).where(
                        AssignmentRecordORM.driver == driver_name
                    )
                )
            )
            .scalars()
            .all()
        )
        preserved_count = len(existing_assigns)

        meta_orm = (
            (
                await tx_session.execute(
                    select(ActiveScheduleMetadataORM)
                    .where(ActiveScheduleMetadataORM.id == PRIMARY_ACTIVE_META_ID)
                    .with_for_update()
                )
            )
            .scalars()
            .first()
        )
        if meta_orm is not None:
            # Keep grid_lookup_serialized and driver_lookup_serialized intact while advancing
            # saved_at so open sessions observe the updated active roster on next refresh.
            meta_orm.saved_at = now_utc

        await tx_session.delete(target_driver)
        await tx_session.flush()

        all_d_rows = (
            (await tx_session.execute(select(DriverProfileORM))).scalars().all()
        )
        am_cnt = sum(1 for d in all_d_rows if d.shift_type == "Morning")
        pm_cnt = sum(1 for d in all_d_rows if d.shift_type == "Afternoon")

        if sp_orm is not None:
            sp_orm.total_driver_headcount = len(all_d_rows)
            sp_orm.morning_drivers_headcount = am_cnt
            sp_orm.afternoon_drivers_headcount = pm_cnt
            sp_orm.updated_at = now_utc

        await _upsert_email_settings_in_session(
            tx_session,
            remove_drivers=(driver_name,),
        )

        await clear_driver_pin_in_session(
            tx_session,
            driver_name,
            reset_by=actor,
        )
        return preserved_count

    if session is not None:
        preserved_count = await _run_in_tx(session)
        await session.flush()
    else:
        await init_db()
        async with get_db_session() as own_session:
            preserved_count = await _run_in_tx(own_session)
            await own_session.commit()

    return preserved_count


async def _save_draft_bundle_to_db(
    draft_payload: dict[str, Any] | None,
    *,
    session: AsyncSession | None = None,
    auth_context: AuthContext | None = None,
    expected_saved_at: datetime | None = None,
) -> None:
    """
    Saves or clears the Manager's private Draft Sandbox schedule in PostgreSQL (`id=2`)
    under a `SELECT ... FOR UPDATE` lock. Requires Dispatch Manager authorization.
    """
    require_manager(auth_context)

    async def _run_in_tx(tx_session: AsyncSession) -> None:
        if draft_payload is None:
            existing = (
                (
                    await tx_session.execute(
                        select(ActiveScheduleMetadataORM)
                        .where(ActiveScheduleMetadataORM.id == DRAFT_SANDBOX_META_ID)
                        .with_for_update()
                    )
                )
                .scalars()
                .first()
            )
            if expected_saved_at is not None:
                if existing is None:
                    raise LookupError(
                        f"Metadata row id={DRAFT_SANDBOX_META_ID} not found or has been deleted."
                    )
                if _normalize_utc_dt(existing.saved_at) != _normalize_utc_dt(
                    expected_saved_at
                ):
                    raise ValueError(
                        f"Stale metadata version for row id={DRAFT_SANDBOX_META_ID}; reload before clearing."
                    )
            if existing is not None:
                await tx_session.delete(existing)
        else:
            await _save_json_meta_row(
                tx_session,
                DRAFT_SANDBOX_META_ID,
                status_label=f"DRAFT: {draft_payload.get('block_label', 'Sandbox')}",
                payload=draft_payload,
                expected_saved_at=expected_saved_at,
            )

    if session is not None:
        await _run_in_tx(session)
        await session.flush()
    else:
        await init_db()
        async with get_db_session() as own_session:
            await _run_in_tx(own_session)
            await own_session.commit()


async def _save_stacked_blocks_to_db(
    blocks_serialized: list[dict[str, Any]],
    *,
    session: AsyncSession | None = None,
    auth_context: AuthContext | None = None,
    expected_saved_at: datetime | None = None,
) -> None:
    """
    Saves the list of additional published schedule blocks in PostgreSQL (`id=3`)
    under a `SELECT ... FOR UPDATE` lock. Requires Dispatch Manager authorization.
    """
    require_manager(auth_context)

    async def _run_in_tx(tx_session: AsyncSession) -> None:
        await _save_json_meta_row(
            tx_session,
            STACKED_BLOCKS_META_ID,
            status_label=f"STACKED_BLOCKS ({len(blocks_serialized)})",
            payload={"blocks": blocks_serialized},
            expected_saved_at=expected_saved_at,
        )

    if session is not None:
        await _run_in_tx(session)
        await session.flush()
    else:
        await init_db()
        async with get_db_session() as own_session:
            await _run_in_tx(own_session)
            await own_session.commit()


async def _save_archive_snapshot_to_db(
    record_id: str,
    res: ScheduleResult,
    label: str,
    notes: str,
    *,
    session: AsyncSession | None = None,
    auth_context: AuthContext | None = None,
    expected_saved_at: datetime | None = None,
) -> None:
    """
    Stores the full `ScheduleResult` snapshot for an existing archived `HistoricalCycleRecord`
    in PostgreSQL (`id=4`) under row locks. Raises `LookupError` if `record_id` is missing or
    deleted. Requires Dispatch Manager authorization.
    """
    require_manager(auth_context)

    async def _run_in_tx(tx_session: AsyncSession) -> None:
        hist_row = (
            (
                await tx_session.execute(
                    select(HistoricalCycleRecordORM)
                    .where(HistoricalCycleRecordORM.record_id == record_id)
                    .with_for_update()
                )
            )
            .scalars()
            .first()
        )
        if hist_row is None:
            raise LookupError(
                f"HistoricalCycleRecord '{record_id}' not found or has been deleted."
            )

        wrapper = await _load_json_meta_row(
            tx_session, ARCHIVE_SNAPSHOTS_META_ID, for_update=True
        )
        snapshots: dict[str, Any] = (
            dict(wrapper.get("snapshots", {})) if isinstance(wrapper, dict) else {}
        )
        snapshots[record_id] = _serialize_schedule_result(
            res, block_label=label, notes=notes
        )
        await _save_json_meta_row(
            tx_session,
            ARCHIVE_SNAPSHOTS_META_ID,
            status_label=f"ARCHIVE_SNAPSHOTS ({len(snapshots)})",
            payload={"snapshots": snapshots},
            expected_saved_at=expected_saved_at,
        )

    if session is not None:
        await _run_in_tx(session)
        await session.flush()
    else:
        await init_db()
        async with get_db_session() as own_session:
            await _run_in_tx(own_session)
            await own_session.commit()


def _parse_grid_serialized_to_tuples(
    raw_grid: dict[str, str],
) -> dict[tuple[int, str, str], str]:
    """Converts `'day_idx|veh|shift' -> occupant` strings into `(day_idx, veh, shift)` tuples."""
    parsed: dict[tuple[int, str, str], str] = {}
    for k_str, val in raw_grid.items():
        parts = str(k_str).split("|")
        if len(parts) == 3 and parts[0].strip().lstrip("-").isdigit():
            parsed[(int(parts[0]), parts[1], parts[2])] = str(val)
    return parsed


def _parse_driver_serialized_to_tuples(
    raw_driver_lookup: dict[str, list[str]],
) -> dict[tuple[str, int], tuple[str, str]]:
    """Converts `'driver|day_idx' -> [shift, veh]` strings into `(driver, day_idx)` tuples."""
    parsed: dict[tuple[str, int], tuple[str, str]] = {}
    for k_str, val_list in raw_driver_lookup.items():
        parts = str(k_str).split("|")
        if (
            len(parts) == 2
            and parts[1].strip().lstrip("-").isdigit()
            and len(val_list) >= 2
        ):
            parsed[(parts[0], int(parts[1]))] = (str(val_list[0]), str(val_list[1]))
    return parsed


@asynccontextmanager
async def _persist_session_scope(
    session_factory: SessionFactory | None = None,
) -> AsyncGenerator[AsyncSession, None]:
    """Yields a transactional `AsyncSession` with explicit rollback on error."""
    if session_factory is None:
        async with get_db_session() as session:
            yield session
        return
    async with session_factory() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise


async def _persist_and_sync_state_async(
    *,
    re_solve: bool,
    anchor_ref: bool,
    target_fleet: list[VehicleSpec],
    target_drivers: list[DriverProfile],
    target_sys_params: SystemConstraintParams,
    target_cycle_dates: CycleDateConfig,
    target_config: SolverConfig,
    updated_crew_sizes: dict[str, int],
    updated_driver_qual: dict[str, bool],
    updated_driver_fill_in: dict[str, bool] | None = None,
    previous_result: ScheduleResult | None = None,
    auth_context: AuthContext | None = None,
    expected_saved_at: datetime | None = None,
    ranking_value_upserts: Mapping[tuple[str, str], float] | None = None,
    ranking_value_deletes: Sequence[tuple[str, str]] | None = None,
    session_factory: SessionFactory | None = None,
) -> ScheduleResult | None:
    """
    Async implementation of `_persist_and_sync_state`:
    1. Enforces `require_manager(auth_context)`.
    2. When `re_solve=True`, reads prior assignments/metadata in a short read-only session,
       closes that session completely, and runs `solver.solve()` off `_bg_loop` via
       `asyncio.to_thread` with ZERO open DB transactions.
    3. Commits all ORM config/fleet/driver/email-meta/assignment/active-metadata and optional
       custom ranking value writes in ONE single atomic transaction using `ON CONFLICT DO UPDATE`
       and `SELECT ... FOR UPDATE`.
    """
    ctx = require_manager(auth_context)
    if session_factory is None:
        await init_db()

    solved_res: ScheduleResult | None = None
    if re_solve:
        ranking_snapshots: dict[str, DriverRankingSnapshot] | None = None
        ranking_policy_disabled = False
        ranking_load_error: str | None = None
        preceding_published_block: ScheduleResult | None = None
        consistency_reference_blocks: list[ScheduleResult] = []
        # Short read-only session to snapshot prior assignments/metadata/history, then CLOSE before solve
        async with _persist_session_scope(session_factory) as read_session:
            prev_meta = await read_session.get(
                ActiveScheduleMetadataORM, PRIMARY_ACTIVE_META_ID
            )
            prev_cd_orm = await read_session.get(CycleDateConfigORM, 1)
            stacked_meta = await read_session.get(
                ActiveScheduleMetadataORM, STACKED_BLOCKS_META_ID
            )
            archive_meta = await read_session.get(
                ActiveScheduleMetadataORM, ARCHIVE_SNAPSHOTS_META_ID
            )
            prev_assigns = (
                (
                    await read_session.execute(
                        select(AssignmentRecordORM).order_by(
                            AssignmentRecordORM.day_idx,
                            AssignmentRecordORM.vehicle,
                            AssignmentRecordORM.shift,
                        )
                    )
                )
                .scalars()
                .all()
            )
            if prev_meta is not None:
                read_session.expunge(prev_meta)
            for row in prev_assigns:
                read_session.expunge(row)

            # Reconstruct published & archived schedule blocks for cross-cycle fatigue & consistency
            published_candidates: list[tuple[str, str, ScheduleResult, bool]] = []
            if (
                prev_meta is not None
                and prev_cd_orm is not None
                and prev_meta.grid_lookup_serialized
                and prev_cd_orm.week1_start < target_cycle_dates.week1_start
            ):
                prev_cd_dom = prev_cd_orm.to_domain()
                prev_grid_tuples = _parse_grid_serialized_to_tuples(
                    dict(prev_meta.grid_lookup_serialized)
                )
                prev_drv_tuples = _parse_driver_serialized_to_tuples(
                    dict(prev_meta.driver_lookup_serialized or {})
                )
                for a_orm in prev_assigns:
                    t_idx = int(a_orm.day_idx)
                    prev_grid_tuples[(t_idx, a_orm.vehicle, a_orm.shift)] = a_orm.driver
                    prev_drv_tuples[(a_orm.driver, t_idx)] = (
                        a_orm.shift,
                        a_orm.vehicle,
                    )

                prev_inferred_crew_sizes: dict[str, int] = {}
                prev_active_vids: set[str] = set()
                for (_t_k, v_k, s_k), occ_val in prev_grid_tuples.items():
                    if str(s_k).endswith(SEAT_2_SUFFIX):
                        prev_inferred_crew_sizes[v_k] = 2
                    else:
                        prev_inferred_crew_sizes.setdefault(v_k, 1)
                    occ_clean = str(occ_val or "").strip().upper()
                    if occ_clean not in ("", "GROUNDED", "—"):
                        prev_active_vids.add(v_k)

                known_vids = {v.vehicle_id for v in target_fleet}
                prev_fleet: list[VehicleSpec] = [
                    VehicleSpec(
                        vehicle_id=v.vehicle_id,
                        status=(
                            "Active" if v.vehicle_id in prev_active_vids else v.status
                        ),
                        shifts_per_day=v.shifts_per_day,
                        grounded_from_day_idx=(
                            None
                            if v.vehicle_id in prev_active_vids
                            else v.grounded_from_day_idx
                        ),
                        crew_size=prev_inferred_crew_sizes.get(v.vehicle_id, 1),
                    )
                    for v in target_fleet
                ]
                for extra_vid in sorted(prev_active_vids - known_vids):
                    prev_fleet.append(
                        VehicleSpec(
                            vehicle_id=extra_vid,
                            status="Active",
                            shifts_per_day=2,
                            crew_size=prev_inferred_crew_sizes.get(extra_vid, 1),
                        )
                    )

                p_assigns, p_clean_grid, p_drv_lookup = (
                    _rebuild_assignments_and_lookups_from_grid(
                        prev_grid_tuples,
                        prev_fleet,
                        list(target_drivers),
                        prev_cd_dom,
                        vehicle_crew_sizes=prev_inferred_crew_sizes,
                        existing_driver_lookup=prev_drv_tuples,
                    )
                )
                published_candidates.append(
                    (
                        "primary",
                        f"Primary ({prev_cd_dom.window_summary})",
                        ScheduleResult(
                            status=str(prev_meta.status or "OPTIMAL"),
                            objective_value=float(prev_meta.objective_value or 0.0),
                            solve_time_seconds=float(
                                prev_meta.solve_time_seconds or 0.0
                            ),
                            fleet=prev_fleet,
                            system_params=target_sys_params,
                            cycle_dates=prev_cd_dom,
                            driver_profiles=list(target_drivers),
                            assignments=p_assigns,
                            grid_lookup=p_clean_grid,
                            driver_lookup=p_drv_lookup,
                            config=target_config,
                        ),
                        True,
                    )
                )

            def _unpack_meta_payload(
                meta_row: ActiveScheduleMetadataORM | None,
            ) -> dict[str, Any]:
                if meta_row is None or not meta_row.grid_lookup_serialized:
                    return {}
                raw_m = dict(meta_row.grid_lookup_serialized)
                if PAYLOAD_JSON_KEY in raw_m:
                    try:
                        decoded = json.loads(raw_m[PAYLOAD_JSON_KEY])
                        return decoded if isinstance(decoded, dict) else {}
                    except (TypeError, json.JSONDecodeError):
                        return {}
                return raw_m

            stk_payload = _unpack_meta_payload(stacked_meta)
            raw_stk_blocks = stk_payload.get("blocks")
            if isinstance(raw_stk_blocks, list):
                for b_idx, raw_blk in enumerate(raw_stk_blocks):
                    if not isinstance(raw_blk, dict):
                        continue
                    try:
                        blk_res = _deserialize_schedule_result(raw_blk)
                        published_candidates.append(
                            (
                                str(raw_blk.get("block_id") or f"stacked-{b_idx}"),
                                str(raw_blk.get("block_label") or "Stacked Block"),
                                blk_res,
                                False,
                            )
                        )
                    except (ValueError, TypeError, KeyError):
                        continue

            arch_payload = _unpack_meta_payload(archive_meta)
            raw_arch_snaps = arch_payload.get("snapshots")
            arch_map: dict[str, Any] = (
                dict(raw_arch_snaps) if isinstance(raw_arch_snaps, dict) else {}
            )

            preceding_published_block = find_immediately_preceding_published_block(
                target_cycle_dates, published_candidates
            )
            consistency_reference_blocks = resolve_consistency_reference_blocks(
                target_cycle_dates,
                published_candidates,
                archive_snapshots_map=arch_map,
            )

            if bool(target_config.use_rank_priority_mode):
                try:
                    ranking_policy = await _execute_get_ranking_policy(
                        read_session, auth_context=ctx, seed_if_missing=False
                    )
                    if not ranking_policy.enabled:
                        ranking_policy_disabled = True
                        ranking_snapshots = None
                    else:
                        ranking_snapshots = await compute_live_ranking_snapshots_db(
                            read_session,
                            target_drivers,
                            auth_context=ctx,
                            policy_override=ranking_policy,
                        )
                except (
                    SQLAlchemyError,
                    DatabaseConfigurationError,
                    OSError,
                    TimeoutError,
                    RuntimeError,
                    ValueError,
                    TypeError,
                    KeyError,
                    ArithmeticError,
                ) as exc:
                    logger.warning(
                        "Failed to load live ranking policy/snapshots during re-solve: %s",
                        exc,
                    )
                    ranking_snapshots = None
                    ranking_load_error = str(exc)

        # DB session is now CLOSED; execute CPU-bound CP-SAT solve off the async event loop
        is_roll_forward = (
            prev_cd_orm is not None
            and prev_cd_orm.week1_start != target_cycle_dates.week1_start
        )
        effective_previous_result = (
            None
            if (
                is_roll_forward
                or (
                    previous_result is not None
                    and previous_result.cycle_dates.week1_start
                    != target_cycle_dates.week1_start
                )
            )
            else previous_result
        )
        solver = FleetScheduleSolver(
            fleet=list(target_fleet),
            drivers=list(target_drivers),
            system_params=target_sys_params,
            cycle_dates=target_cycle_dates,
            config=target_config,
            previous_result=effective_previous_result,
            previous_assignments=(
                None if is_roll_forward else (prev_assigns if prev_assigns else None)
            ),
            previous_metadata=None if is_roll_forward else prev_meta,
            preceding_published_block=preceding_published_block,
            ranking_snapshots=ranking_snapshots,
            consistency_reference_blocks=consistency_reference_blocks,
            ranking_policy_disabled=ranking_policy_disabled,
            ranking_load_error=ranking_load_error,
        )
        solved_res = await asyncio.to_thread(
            solver.solve, anchor_to_reference=anchor_ref
        )
        if solved_res is not None and not is_solution_status(solved_res.status):
            logger.warning(
                "Aborting live persistence transaction before DB write after non-solution solve status=%s.",
                solved_res.status,
            )
            return solved_res

    now_utc = datetime.now(UTC)
    async with _persist_session_scope(session_factory) as session:
        # 0. Strict canonical D-008 ascending lock order before any mutation:
        #    SystemConstraintParamsORM(1) -> ActiveScheduleMetadataORM(1)
        #    -> ActiveScheduleMetadataORM(3) -> ActiveScheduleMetadataORM(5).
        sp_orm = (
            (
                await session.execute(
                    select(SystemConstraintParamsORM)
                    .where(SystemConstraintParamsORM.id == 1)
                    .with_for_update()
                )
            )
            .scalars()
            .first()
        )
        meta_orm = (
            (
                await session.execute(
                    select(ActiveScheduleMetadataORM)
                    .where(ActiveScheduleMetadataORM.id == PRIMARY_ACTIVE_META_ID)
                    .with_for_update()
                )
            )
            .scalars()
            .first()
        )
        if expected_saved_at is not None:
            if meta_orm is None:
                raise LookupError(
                    f"Primary active schedule metadata (id={PRIMARY_ACTIVE_META_ID}) is missing."
                )
            if _normalize_utc_dt(meta_orm.saved_at) != _normalize_utc_dt(
                expected_saved_at
            ):
                raise ValueError(
                    "Stale active schedule metadata version; reload before saving."
                )

        stacked_wrapper = await _load_json_meta_row(
            session, STACKED_BLOCKS_META_ID, for_update=True
        )
        raw_stacked_blocks: list[Mapping[str, Any]] = (
            [b for b in stacked_wrapper["blocks"] if isinstance(b, Mapping)]
            if isinstance(stacked_wrapper, dict)
            and isinstance(stacked_wrapper.get("blocks"), list)
            else []
        )
        existing_stacked_windows = extract_cycle_dates_from_raw_stacked_blocks(
            raw_stacked_blocks
        )
        overlapping_stacked = find_overlapping_block_windows(
            target_cycle_dates, existing_stacked_windows
        )
        if overlapping_stacked:
            action_label = (
                "re-solve and save the Primary Active schedule"
                if re_solve
                else "save the Primary Active schedule"
            )
            raise ValueError(
                format_primary_overlap_error(
                    target_cycle_dates,
                    overlapping_stacked,
                    action_label=action_label,
                )
            )

        # 1. Update locked SystemConstraintParamsORM (id=1) or atomic upsert if absent
        sp_vals: dict[str, Any] = {
            "max_shifts_per_driver_day": int(
                target_sys_params.max_shifts_per_driver_day
            ),
            "high_availability_threshold_days": int(
                target_sys_params.high_availability_threshold_days
            ),
            "target_band_min": int(target_sys_params.target_band_min),
            "target_band_max": int(target_sys_params.target_band_max),
            "fair_share_target_avg": int(target_sys_params.fair_share_target_avg),
            "total_driver_headcount": int(target_sys_params.total_driver_headcount),
            "morning_drivers_headcount": int(
                target_sys_params.morning_drivers_headcount
            ),
            "afternoon_drivers_headcount": int(
                target_sys_params.afternoon_drivers_headcount
            ),
            "updated_at": now_utc,
        }
        if sp_orm is not None:
            sp_orm.max_shifts_per_driver_day = int(
                target_sys_params.max_shifts_per_driver_day
            )
            sp_orm.high_availability_threshold_days = int(
                target_sys_params.high_availability_threshold_days
            )
            sp_orm.target_band_min = int(target_sys_params.target_band_min)
            sp_orm.target_band_max = int(target_sys_params.target_band_max)
            sp_orm.fair_share_target_avg = int(target_sys_params.fair_share_target_avg)
            sp_orm.total_driver_headcount = int(
                target_sys_params.total_driver_headcount
            )
            sp_orm.morning_drivers_headcount = int(
                target_sys_params.morning_drivers_headcount
            )
            sp_orm.afternoon_drivers_headcount = int(
                target_sys_params.afternoon_drivers_headcount
            )
            sp_orm.updated_at = now_utc
        else:
            await session.execute(
                _build_upsert_stmt(
                    session,
                    SystemConstraintParamsORM,
                    values={"id": 1, **sp_vals},
                    index_elements=["id"],
                    update_values=sp_vals,
                )
            )

        # 2. Atomic upsert on CycleDateConfigORM (id=1)
        cd_vals: dict[str, Any] = {
            "week1_start": target_cycle_dates.week1_start,
            "cycle_length_days": int(target_cycle_dates.cycle_length_days),
            "updated_at": now_utc,
        }
        await session.execute(
            _build_upsert_stmt(
                session,
                CycleDateConfigORM,
                values={"id": 1, **cd_vals},
                index_elements=["id"],
                update_values=cd_vals,
            )
        )

        # 3. Atomic upsert on SolverConfigORM (id=1)
        cfg_vals: dict[str, Any] = {
            "time_limit_seconds": float(target_config.time_limit_seconds),
            "num_search_workers": int(target_config.num_search_workers),
            "enforce_exact_weekly_targets": bool(
                target_config.enforce_exact_weekly_targets
            ),
            "strict_shift_type": bool(target_config.strict_shift_type),
            "freeze_before_day_idx": int(target_config.freeze_before_day_idx),
            "preserve_existing_schedule": bool(
                target_config.preserve_existing_schedule
            ),
            "weight_2wk_variance": int(target_config.weight_2wk_variance),
            "weight_weekly_split_variance": int(
                target_config.weight_weekly_split_variance
            ),
            "weight_priority_boost_bonus": int(
                target_config.weight_priority_boost_bonus
            ),
            "weight_30d_equity_bonus": int(target_config.weight_30d_equity_bonus),
            "weight_preferred_vehicle": int(target_config.weight_preferred_vehicle),
            "weight_vehicle_consistency": int(target_config.weight_vehicle_consistency),
            "weight_consecutive_days": int(target_config.weight_consecutive_days),
            "weight_reference_similarity": int(
                target_config.weight_reference_similarity
            ),
            "weight_day_work_change": int(target_config.weight_day_work_change),
            "weight_unaffected_vehicle_change": int(
                target_config.weight_unaffected_vehicle_change
            ),
            "use_rank_priority_mode": bool(target_config.use_rank_priority_mode),
            "weight_tier2_soft_max_excess": int(
                target_config.weight_tier2_soft_max_excess
            ),
            "weight_hard_floor_shortfall": int(
                target_config.weight_hard_floor_shortfall
            ),
            "weight_soft_min_shortfall": int(target_config.weight_soft_min_shortfall),
            "weight_rank_priority_bonus": int(target_config.weight_rank_priority_bonus),
            "updated_at": now_utc,
        }
        await session.execute(
            _build_upsert_stmt(
                session,
                SolverConfigORM,
                values={"id": 1, **cfg_vals},
                index_elements=["id"],
                update_values=cfg_vals,
            )
        )

        # 4. Atomic upserts on VehicleSpecORM + `vehicle_grounded_days`
        valid_vehicle_ids = {v.vehicle_id for v in target_fleet}
        for idx, v_spec in enumerate(target_fleet):
            v_vals: dict[str, Any] = {
                "status": v_spec.status,
                "shifts_per_day": int(v_spec.shifts_per_day),
                "display_order": idx,
            }
            await session.execute(
                _build_upsert_stmt(
                    session,
                    VehicleSpecORM,
                    values={"vehicle_id": v_spec.vehicle_id, **v_vals},
                    index_elements=["vehicle_id"],
                    update_values=v_vals,
                )
            )
        await session.flush()

        for v_spec in target_fleet:
            if v_spec.grounded_from_day_idx is None:
                await session.execute(
                    delete(VehicleGroundedDayORM).where(
                        VehicleGroundedDayORM.vehicle_id == v_spec.vehicle_id
                    )
                )
            else:
                g_val = int(v_spec.grounded_from_day_idx)
                await session.execute(
                    _build_upsert_stmt(
                        session,
                        VehicleGroundedDayORM,
                        values={
                            "vehicle_id": v_spec.vehicle_id,
                            "grounded_from_day_idx": g_val,
                        },
                        index_elements=["vehicle_id"],
                        update_values={"grounded_from_day_idx": g_val},
                    )
                )
        await session.flush()

        # 5. Atomic upserts on DriverProfileORM + junction tables
        for idx, drv in enumerate(target_drivers):
            unique_weekdays = sorted(
                {int(w) for w in drv.available_weekdays if 0 <= int(w) <= 6}
            )
            unique_unavail = sorted(
                {int(d) for d in drv.unavailable_days if int(d) >= 0}
            )
            seen_vehs: set[str] = set()
            ordered_prefs: list[str] = []
            for v_id in drv.preferred_vehicles:
                if v_id in valid_vehicle_ids and v_id not in seen_vehs:
                    seen_vehs.add(v_id)
                    ordered_prefs.append(v_id)

            d_vals: dict[str, Any] = {
                "shift_type": drv.shift_type,
                "status": drv.status,
                "avail_days_per_wk": len(unique_weekdays),
                "min_wkly": int(drv.min_wkly),
                "hard_min_wkly": max(
                    0, min(int(drv.hard_min_wkly), max(0, int(drv.min_wkly)))
                ),
                "max_wkly": int(drv.max_wkly),
                "target_2wk": int(drv.target_2wk),
                "target_w1": int(drv.target_w1),
                "target_w2": int(drv.target_w2),
                "require_consecutive_days": bool(drv.require_consecutive_days),
                "min_weekend_days_off": int(drv.min_weekend_days_off),
                "max_consecutive_days": int(drv.max_consecutive_days),
                "priority_boost": bool(drv.priority_boost),
                "previous_cycle_shifts": int(drv.previous_cycle_shifts),
                "last_30_days_shifts": int(drv.last_30_days_shifts),
                "custom_notes": drv.custom_notes or "",
                "roster_order": idx,
            }
            await session.execute(
                _build_upsert_stmt(
                    session,
                    DriverProfileORM,
                    values={"name": drv.name, **d_vals},
                    index_elements=["name"],
                    update_values=d_vals,
                )
            )
            await session.flush()

            await session.execute(
                delete(DriverAvailableWeekdayORM).where(
                    DriverAvailableWeekdayORM.driver_name == drv.name
                )
            )
            for w_idx in unique_weekdays:
                session.add(
                    DriverAvailableWeekdayORM(driver_name=drv.name, weekday_idx=w_idx)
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

        # 6. Update primary ActiveScheduleMetadataORM (`id=1`, already locked in step 0)
        #    and `AssignmentRecordORM` before locking `id=5`.
        freeze_cutoff = max(0, int(target_config.freeze_before_day_idx))

        if re_solve and solved_res is not None:
            if is_solution_status(solved_res.status):
                await session.execute(delete(AssignmentRecordORM))
                await session.flush()

                seen_slots: set[tuple[int, str, str]] = set()
                for a_rec in solved_res.assignments:
                    slot_key = (int(a_rec.day_idx), a_rec.vehicle, a_rec.shift)
                    drv_clean = str(a_rec.driver or "").strip()
                    if (
                        a_rec.vehicle in valid_vehicle_ids
                        and drv_clean
                        and not is_synthetic_slot_status(drv_clean)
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
                if meta_orm is not None:
                    meta_orm.status = solved_res.status
                    meta_orm.objective_value = float(solved_res.objective_value)
                    meta_orm.solve_time_seconds = float(solved_res.solve_time_seconds)
                    meta_orm.grid_lookup_serialized = grid_serialized
                    meta_orm.driver_lookup_serialized = driver_serialized
                    meta_orm.saved_at = now_utc
                    flag_modified(meta_orm, "grid_lookup_serialized")
                    flag_modified(meta_orm, "driver_lookup_serialized")
                else:
                    meta_vals: dict[str, Any] = {
                        "status": solved_res.status,
                        "objective_value": float(solved_res.objective_value),
                        "solve_time_seconds": float(solved_res.solve_time_seconds),
                        "grid_lookup_serialized": grid_serialized,
                        "driver_lookup_serialized": driver_serialized,
                        "saved_at": now_utc,
                    }
                    await session.execute(
                        _build_upsert_stmt(
                            session,
                            ActiveScheduleMetadataORM,
                            values={"id": PRIMARY_ACTIVE_META_ID, **meta_vals},
                            index_elements=["id"],
                            update_values=meta_vals,
                        )
                    )
            else:
                logger.warning(
                    "Preserving live primary assignments and metadata (id=%d) after non-solution solve status=%s.",
                    PRIMARY_ACTIVE_META_ID,
                    solved_res.status,
                )
        elif meta_orm is not None:
            grid_serialized = dict(meta_orm.grid_lookup_serialized or {})
            existing_drv_tuples = _parse_driver_serialized_to_tuples(
                dict(meta_orm.driver_lookup_serialized or {})
            )
            horizon_days = int(target_cycle_dates.cycle_length_days)

            for day_idx, _, _, _ in target_cycle_dates.day_labels:
                if day_idx < freeze_cutoff:
                    continue
                for v_spec in target_fleet:
                    is_act_today = v_spec.is_active_on_day(day_idx)
                    c_size = updated_crew_sizes.get(v_spec.vehicle_id, 1)
                    seat_shifts = (
                        (
                            "Morning",
                            f"Morning{SEAT_2_SUFFIX}",
                            "Afternoon",
                            f"Afternoon{SEAT_2_SUFFIX}",
                        )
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
                                        AssignmentRecordORM.vehicle
                                        == v_spec.vehicle_id,
                                        AssignmentRecordORM.shift == shf,
                                    )
                                )
                            )
                        elif grid_serialized.get(cell_key) in (None, "GROUNDED"):
                            grid_serialized[cell_key] = "UNASSIGNED (Click Solve)"
                    if c_size == 1:
                        for s2_shf in (
                            f"Morning{SEAT_2_SUFFIX}",
                            f"Afternoon{SEAT_2_SUFFIX}",
                        ):
                            grid_serialized.pop(
                                f"{day_idx}|{v_spec.vehicle_id}|{s2_shf}", None
                            )
                            await session.execute(
                                delete(AssignmentRecordORM).where(
                                    and_(
                                        AssignmentRecordORM.day_idx == day_idx,
                                        AssignmentRecordORM.vehicle
                                        == v_spec.vehicle_id,
                                        AssignmentRecordORM.shift == s2_shf,
                                    )
                                )
                            )

            # Remove stale assignments beyond horizon_days if cycle length shrank
            await session.execute(
                delete(AssignmentRecordORM).where(
                    AssignmentRecordORM.day_idx >= horizon_days
                )
            )

            # Rebuild driver_lookup_serialized in sync with the updated grid & dynamic cycle horizon
            grid_tuples = _parse_grid_serialized_to_tuples(grid_serialized)
            _, _, rebuilt_driver_lookup = _rebuild_assignments_and_lookups_from_grid(
                grid_tuples,
                list(target_fleet),
                list(target_drivers),
                target_cycle_dates,
                vehicle_crew_sizes=updated_crew_sizes,
                existing_driver_lookup=existing_drv_tuples,
            )
            rebuilt_driver_serialized = {
                f"{k[0]}|{k[1]}": [v[0], v[1]] for k, v in rebuilt_driver_lookup.items()
            }

            meta_orm.grid_lookup_serialized = grid_serialized
            meta_orm.driver_lookup_serialized = rebuilt_driver_serialized
            meta_orm.saved_at = now_utc
            flag_modified(meta_orm, "grid_lookup_serialized")
            flag_modified(meta_orm, "driver_lookup_serialized")

        # 7. Consolidate crew_size, 2-person qualification & fill-in metadata (`id=5`) AFTER `id=1`
        effective_driver_fill_in = (
            updated_driver_fill_in
            if updated_driver_fill_in is not None
            else {d.name: _is_driver_fill_in(d) for d in target_drivers}
        )
        await _upsert_email_settings_in_session(
            session,
            vehicle_crew_sizes=updated_crew_sizes,
            driver_two_person_qualified=updated_driver_qual,
            driver_fill_in=effective_driver_fill_in,
            enable_schedule_consistency=bool(target_config.enable_schedule_consistency),
        )

        # 8. Optional custom ranking metric upserts/deletes inside the same atomic commit
        if ranking_value_upserts or ranking_value_deletes:
            await apply_driver_ranking_value_changes(
                ranking_value_upserts or {},
                ranking_value_deletes or (),
                auth_context=ctx,
                session=session,
            )

        await session.commit()

    return solved_res


def _persist_and_sync_state(
    re_solve: bool = False,
    anchor_ref: bool = False,
    fleet_updates: list[VehicleSpec] | None = None,
    driver_updates: list[DriverProfile] | None = None,
    system_params_update: SystemConstraintParams | None = None,
    cycle_dates_update: CycleDateConfig | None = None,
    config_update: SolverConfig | None = None,
    *,
    auth_context: AuthContext | None = None,
    expected_saved_at: datetime | None = None,
    ranking_value_upserts: Mapping[tuple[str, str], float] | None = None,
    ranking_value_deletes: Sequence[tuple[str, str]] | None = None,
    session_factory: SessionFactory | None = None,
) -> ScheduleResult | None:
    """
    Synchronizes modified fleet specs, driver profiles, system constraint parameters,
    cycle dates, solver config, active schedule metadata, and optional custom ranking
    metric edits in a single atomic transaction.
    When `re_solve=True`, executes CP-SAT off `_bg_loop` outside any DB session before
    opening the commit transaction. Requires Dispatch Manager authorization.
    """
    ctx = require_manager(auth_context)

    target_fleet = (
        list(fleet_updates)
        if fleet_updates is not None
        else list(st.session_state.get("fleet", []))
    )
    target_drivers = (
        list(driver_updates)
        if driver_updates is not None
        else list(st.session_state.get("drivers", []))
    )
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
    prev_result_snapshot = st.session_state.get("schedule_result")

    updated_crew_sizes = {v.vehicle_id: _get_vehicle_crew_size(v) for v in target_fleet}
    updated_driver_qual = {
        d.name: _is_driver_two_person_qualified(d) for d in target_drivers
    }
    updated_driver_fill_in = {d.name: _is_driver_fill_in(d) for d in target_drivers}

    solved_res = run_async(
        _persist_and_sync_state_async(
            re_solve=re_solve,
            anchor_ref=anchor_ref,
            target_fleet=target_fleet,
            target_drivers=target_drivers,
            target_sys_params=target_sys_params,
            target_cycle_dates=target_cycle_dates,
            target_config=target_config,
            updated_crew_sizes=updated_crew_sizes,
            updated_driver_qual=updated_driver_qual,
            updated_driver_fill_in=updated_driver_fill_in,
            previous_result=prev_result_snapshot,
            auth_context=ctx,
            expected_saved_at=expected_saved_at,
            ranking_value_upserts=ranking_value_upserts,
            ranking_value_deletes=ranking_value_deletes,
            session_factory=session_factory,
        )
    )

    if (
        re_solve
        and solved_res is not None
        and not is_solution_status(solved_res.status)
    ):
        return solved_res

    st.session_state["vehicle_crew_sizes"] = updated_crew_sizes
    st.session_state["driver_two_person_qualified"] = updated_driver_qual
    st.session_state["driver_fill_in"] = updated_driver_fill_in

    if session_factory is None:
        from src.schedule_manager import _refresh_session_cache_from_db

        _refresh_session_cache_from_db(auth_context=ctx)
    else:
        st.session_state["drivers"] = list(target_drivers)

    return solved_res
