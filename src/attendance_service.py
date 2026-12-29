"""Tier 2 Service Layer: Attendance, Call-Out & Tardiness Analytics and PostgreSQL CRUD."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any, TypeVar
from zoneinfo import ZoneInfo

import streamlit as st
from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from src.attendance_time import coerce_db_utc_datetime, normalize_aware_utc_datetime
from src.auth import AuthContext, AuthorizationError, require_manager
from src.database import (
    CallOutRecordORM,
    CycleDateConfigORM,
    TardinessRecordORM,
    get_db_session,
    init_db,
)
from src.history_store import run_async
from src.models import (
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    _extract_called_out_driver,
    _is_called_out_cell,
    _ordinal,
    get_hub_today,
    is_synthetic_slot_status,
    normalize_driver_name,
    normalize_raw_shift,
)
from src.ranking_engine import DriverAttendanceSummary
from src.schedule_manager import _get_published_schedule_blocks
from src.serialization import _reconstruct_schedule_from_history_record
from src.swap_routes import (
    AttendanceConflictError,
    CallOutRecordResponse,
    _execute_list_call_out_records,
)

logger = logging.getLogger(__name__)

PACIFIC_TZ = ZoneInfo("America/Los_Angeles")

UNEXCUSED_TARDY_CATEGORY: str = "unexcused_tardy"
EXCUSED_TARDY_CATEGORY: str = "excused_tardy"
VALID_TARDY_CATEGORIES: frozenset[str] = frozenset(
    {UNEXCUSED_TARDY_CATEGORY, EXCUSED_TARDY_CATEGORY}
)


def _pacific_today() -> date:
    """Returns the current operational calendar date in `America/Los_Angeles`."""
    return get_hub_today()


def _require_explicit_manager_attendance(
    auth_context: AuthContext | None,
) -> AuthContext:
    """Fail-closed Dispatch Manager guard for attendance mutations and roster reads (`D-003`)."""
    if auth_context is None:
        raise AuthorizationError(
            "Explicit Dispatch Manager auth_context is required for attendance operations."
        )
    return require_manager(auth_context)


def _validate_tardy_excused_category(
    is_excused: bool,
    incident_category: str | None = None,
) -> tuple[bool, str]:
    """Validates `is_excused` <-> `incident_category` parity matching `tardiness_records` CHECK."""
    if not isinstance(is_excused, bool):
        raise TypeError(f"is_excused must be a bool, got {is_excused!r}.")
    cleaned = str(incident_category or "").strip().lower()
    if not cleaned:
        return (
            is_excused,
            EXCUSED_TARDY_CATEGORY if is_excused else UNEXCUSED_TARDY_CATEGORY,
        )
    if not is_excused:
        if cleaned != UNEXCUSED_TARDY_CATEGORY:
            raise ValueError(
                f"Unexcused tardiness must use category '{UNEXCUSED_TARDY_CATEGORY}', "
                f"got {cleaned!r}."
            )
        return (False, UNEXCUSED_TARDY_CATEGORY)
    if cleaned != EXCUSED_TARDY_CATEGORY:
        raise ValueError(
            f"Excused tardiness must use category '{EXCUSED_TARDY_CATEGORY}', "
            f"got {cleaned!r}."
        )
    return (True, EXCUSED_TARDY_CATEGORY)


def _validate_tardiness_timing_details(
    scheduled_start_time: datetime | None = None,
    actual_arrival_time: datetime | None = None,
    minutes_late: int | None = None,
) -> tuple[datetime | None, datetime | None, int | None]:
    """Validates optional verified tardiness timing fields (`minutes_late >= 0`, tz-aware instants).

    - Distinguishes `None` (unknown) from `0`.
    - Auto-derives `minutes_late` ONLY when `minutes_late is None` and both
      `scheduled_start_time` and `actual_arrival_time` are provided with
      `actual_arrival_time >= scheduled_start_time`.
    - Validates consistency when all three fields are provided.
    """
    norm_sched = normalize_aware_utc_datetime(
        scheduled_start_time, "scheduled_start_time"
    )
    norm_arr = normalize_aware_utc_datetime(actual_arrival_time, "actual_arrival_time")
    if minutes_late is not None:
        if isinstance(minutes_late, bool) or not isinstance(minutes_late, int):
            raise TypeError(
                f"minutes_late must be an int or None, got {type(minutes_late).__name__}."
            )
        if minutes_late < 0:
            raise ValueError(f"minutes_late must be >= 0, got {minutes_late}.")
        if norm_sched is not None and norm_arr is not None:
            delta_seconds = (norm_arr - norm_sched).total_seconds()
            if delta_seconds < 0:
                if minutes_late > 0:
                    raise ValueError(
                        "minutes_late cannot be positive when actual_arrival_time "
                        "precedes scheduled_start_time."
                    )
            elif abs(delta_seconds - minutes_late * 60) >= 60:
                expected_min = int(delta_seconds // 60)
                raise ValueError(
                    f"minutes_late ({minutes_late}) is not consistent with "
                    f"scheduled_start_time and actual_arrival_time (expected {expected_min} min)."
                )
        norm_minutes: int | None = int(minutes_late)
    elif norm_sched is not None and norm_arr is not None:
        delta_seconds = (norm_arr - norm_sched).total_seconds()
        norm_minutes = int(delta_seconds // 60) if delta_seconds >= 0 else None
    else:
        norm_minutes = None
    return (norm_sched, norm_arr, norm_minutes)


def _tardiness_orm_to_dict(t_orm: TardinessRecordORM) -> dict[str, Any]:
    """Serializes `TardinessRecordORM` including optional verified arrival/minutes fields."""
    payload = t_orm.to_dict()
    payload["scheduledStartTime"] = coerce_db_utc_datetime(t_orm.scheduled_start_time)
    payload["actualArrivalTime"] = coerce_db_utc_datetime(t_orm.actual_arrival_time)
    payload["minutesLate"] = (
        int(t_orm.minutes_late) if t_orm.minutes_late is not None else None
    )
    return payload


# ==============================================================================
# 1. TARDINESS ASYNC DATABASE CRUD (DISPATCH MANAGER ONLY)
# ==============================================================================


async def _db_record_tardiness(
    calendar_date_iso: str,
    driver_name: str,
    vehicle_id: str,
    shift_key: str,
    day_idx: int = 0,
    day_label: str = "",
    week_of: str = "",
    notes: str = "",
    *,
    is_excused: bool = False,
    incident_category: str | None = None,
    scheduled_start_time: datetime | None = None,
    actual_arrival_time: datetime | None = None,
    minutes_late: int | None = None,
    allow_overwrite_existing: bool = False,
    today: date | None = None,
    session: AsyncSession | None = None,
    auth_context: AuthContext | None = None,
) -> dict[str, Any]:
    """
    Inserts or updates an internal tardiness record in `tardiness_records`.
    Requires explicit Dispatch Manager authorization and uses UTC `TIMESTAMPTZ` timestamps.
    Rejects future calendar dates (`calendar_date > effective_today`) with `ValueError`.
    """
    _require_explicit_manager_attendance(auth_context)
    validated_excused, validated_category = _validate_tardy_excused_category(
        is_excused, incident_category
    )
    norm_sched, norm_arr, norm_minutes = _validate_tardiness_timing_details(
        scheduled_start_time=scheduled_start_time,
        actual_arrival_time=actual_arrival_time,
        minutes_late=minutes_late,
    )

    iso_clean = str(calendar_date_iso or "").strip()[:10]
    try:
        calendar_date = date.fromisoformat(iso_clean)
    except ValueError as exc:
        raise ValueError(
            f"Invalid calendar_date_iso for tardiness record: {calendar_date_iso!r}."
        ) from exc
    effective_today = (
        today.date()
        if isinstance(today, datetime)
        else (today if today is not None else get_hub_today())
    )
    if calendar_date > effective_today:
        raise ValueError(
            f"Cannot record tardiness for future date {iso_clean} "
            f"(hub today is {effective_today.isoformat()})."
        )

    if session is None:
        await init_db()

    norm_drv = normalize_driver_name(driver_name)

    if not day_label:
        day_label = f"{calendar_date.strftime('%a')} {_ordinal(calendar_date.day)}"

    async def _run(db: AsyncSession) -> dict[str, Any]:
        resolved_week_of = week_of
        if not resolved_week_of:
            cd_orm = await db.get(CycleDateConfigORM, 1)
            resolved_week_of = (
                cd_orm.week1_start.isoformat() if cd_orm is not None else iso_clean
            )

        stmt = (
            select(TardinessRecordORM)
            .where(
                and_(
                    TardinessRecordORM.calendar_date == iso_clean,
                    func.lower(TardinessRecordORM.driver) == norm_drv.lower(),
                    TardinessRecordORM.vehicle == vehicle_id,
                    TardinessRecordORM.shift == shift_key,
                )
            )
            .with_for_update()
        )
        existing = (await db.execute(stmt)).scalars().first()
        now_utc = datetime.now(UTC)
        if existing is not None:
            if not allow_overwrite_existing:
                existing_label = (
                    "Excused Tardy" if existing.is_excused else "Unexcused Tardy"
                )
                raise AttendanceConflictError(
                    f"A tardiness record ({existing_label}) is already logged for {norm_drv} on "
                    f"{iso_clean} (Van {vehicle_id} {shift_key}). Refresh and use 1-Click "
                    "Reclassification to change its classification."
                )
            existing.is_excused = validated_excused
            existing.incident_category = validated_category
            if norm_sched is not None:
                existing.scheduled_start_time = norm_sched
            if norm_arr is not None:
                existing.actual_arrival_time = norm_arr
            if norm_minutes is not None:
                existing.minutes_late = norm_minutes
            existing.notes = notes.strip() or existing.notes
            existing.created_at = now_utc
            tardy_orm = existing
        else:
            tardy_orm = TardinessRecordORM(
                week_of=resolved_week_of,
                day_idx=int(day_idx),
                day_label=day_label,
                calendar_date=iso_clean,
                vehicle=vehicle_id,
                shift=shift_key,
                driver=norm_drv,
                is_excused=validated_excused,
                incident_category=validated_category,
                scheduled_start_time=norm_sched,
                actual_arrival_time=norm_arr,
                minutes_late=norm_minutes,
                notes=notes.strip(),
                created_at=now_utc,
            )
            db.add(tardy_orm)

        if session is None:
            await db.commit()
            await db.refresh(tardy_orm)
        else:
            await db.flush()
            await db.refresh(tardy_orm)
        return _tardiness_orm_to_dict(tardy_orm)

    if session is not None:
        return await _run(session)
    async with get_db_session() as new_session:
        return await _run(new_session)


async def _db_list_tardiness_records(
    *,
    session: AsyncSession | None = None,
    auth_context: AuthContext | None = None,
) -> list[dict[str, Any]]:
    """Loads all persisted `TardinessRecordORM` rows from PostgreSQL (Dispatch Manager only)."""
    require_manager(auth_context)
    if session is None:
        await init_db()

    async def _run(db: AsyncSession) -> list[dict[str, Any]]:
        stmt = select(TardinessRecordORM).order_by(
            TardinessRecordORM.calendar_date.desc(),
            TardinessRecordORM.created_at.desc(),
            TardinessRecordORM.id.desc(),
        )
        rows = (await db.execute(stmt)).scalars().all()
        return [_tardiness_orm_to_dict(r) for r in rows]

    if session is not None:
        return await _run(session)
    async with get_db_session() as new_session:
        return await _run(new_session)


async def _db_delete_tardiness_record(
    calendar_date_iso: str,
    driver_name: str,
    vehicle_id: str,
    shift_key: str,
    *,
    session: AsyncSession | None = None,
    auth_context: AuthContext | None = None,
) -> None:
    """Deletes a single tardiness record from PostgreSQL (Dispatch Manager only)."""
    require_manager(auth_context)
    if session is None:
        await init_db()

    norm_drv = normalize_driver_name(driver_name)

    async def _run(db: AsyncSession) -> None:
        await db.execute(
            delete(TardinessRecordORM).where(
                and_(
                    TardinessRecordORM.calendar_date == calendar_date_iso[:10],
                    func.lower(TardinessRecordORM.driver) == norm_drv.lower(),
                    TardinessRecordORM.vehicle == vehicle_id,
                    TardinessRecordORM.shift == shift_key,
                )
            )
        )
        if session is None:
            await db.commit()
        else:
            await db.flush()

    if session is not None:
        await _run(session)
    else:
        async with get_db_session() as new_session:
            await _run(new_session)


async def _db_list_incidents_for_date(
    calendar_date_iso: str,
    *,
    session: AsyncSession | None = None,
    auth_context: AuthContext | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """
    Loads all persisted call-out and tardiness rows for `calendar_date_iso` directly
    from the database (Dispatch Manager only), independent of rolling analytics filters.
    Ordered ascending by `(created_at, id)` so the latest record deterministically wins.
    """
    _require_explicit_manager_attendance(auth_context)
    iso_clean = str(calendar_date_iso or "").strip()[:10]
    if not iso_clean:
        return ([], [])
    if session is None:
        await init_db()

    async def _run(
        db: AsyncSession,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        co_stmt = (
            select(CallOutRecordORM)
            .where(CallOutRecordORM.calendar_date == iso_clean)
            .order_by(CallOutRecordORM.created_at.asc(), CallOutRecordORM.id.asc())
        )
        td_stmt = (
            select(TardinessRecordORM)
            .where(TardinessRecordORM.calendar_date == iso_clean)
            .order_by(TardinessRecordORM.created_at.asc(), TardinessRecordORM.id.asc())
        )
        co_rows = (await db.execute(co_stmt)).scalars().all()
        td_rows = (await db.execute(td_stmt)).scalars().all()
        co_dicts = [
            {
                "id": r.id,
                "incident_type": "Call-Out",
                "calendar_date": r.calendar_date,
                "day_label": r.day_label,
                "week_of": r.week_of,
                "day_idx": r.day_idx,
                "driver": normalize_driver_name(r.driver),
                "vehicle": r.vehicle,
                "shift": normalize_raw_shift(r.shift),
                "shift_key": r.shift,
                "vacated_to_open": bool(r.vacated_to_open),
                "is_excused": bool(r.is_excused),
                "incident_category": r.incident_category
                or ("excused_other" if r.is_excused else "unexcused_callout"),
                "scheduled_start_time": coerce_db_utc_datetime(r.scheduled_start_time),
                "cancelled_at": coerce_db_utc_datetime(r.cancelled_at),
                "notice_minutes": (
                    int(r.notice_minutes) if r.notice_minutes is not None else None
                ),
                "SlotAction": (
                    "Vacated to OPEN SHIFT"
                    if r.vacated_to_open
                    else "Kept Marked as Called Out"
                ),
                "notes": r.notes or "",
                "created_at": r.created_at.isoformat() if r.created_at else "",
            }
            for r in co_rows
        ]
        td_dicts = [
            {
                "id": r.id,
                "incident_type": "Tardy",
                "calendar_date": r.calendar_date,
                "day_label": r.day_label,
                "week_of": r.week_of,
                "day_idx": r.day_idx,
                "driver": normalize_driver_name(r.driver),
                "vehicle": r.vehicle,
                "shift": normalize_raw_shift(r.shift),
                "shift_key": r.shift,
                "is_excused": bool(r.is_excused),
                "incident_category": r.incident_category
                or (
                    EXCUSED_TARDY_CATEGORY if r.is_excused else UNEXCUSED_TARDY_CATEGORY
                ),
                "scheduled_start_time": coerce_db_utc_datetime(r.scheduled_start_time),
                "actual_arrival_time": coerce_db_utc_datetime(r.actual_arrival_time),
                "minutes_late": (
                    int(r.minutes_late) if r.minutes_late is not None else None
                ),
                "SlotAction": "Internal Tardy Log (No Schedule Change)",
                "notes": r.notes or "",
                "created_at": r.created_at.isoformat() if r.created_at else "",
            }
            for r in td_rows
        ]
        return (co_dicts, td_dicts)

    if session is not None:
        return await _run(session)
    async with get_db_session() as new_session:
        return await _run(new_session)


async def _db_update_tardiness_excused(
    record_id: int | None = None,
    *,
    is_excused: bool,
    incident_category: str | None = None,
    notes: str | None = None,
    scheduled_start_time: datetime | None = None,
    actual_arrival_time: datetime | None = None,
    minutes_late: int | None = None,
    calendar_date_iso: str | None = None,
    driver_name: str | None = None,
    vehicle_id: str | None = None,
    shift_key: str | None = None,
    expected_is_excused: bool | None = None,
    session: AsyncSession | None = None,
    auth_context: AuthContext | None = None,
) -> dict[str, Any]:
    """
    Manager utility: Row-locked 1-click excused toggle for `tardiness_records`.

    Looks up by `record_id` when provided, or by natural key
    `(calendar_date, lower(driver), vehicle, shift)` when `record_id is None`.
    """
    _require_explicit_manager_attendance(auth_context)
    validated_excused, validated_category = _validate_tardy_excused_category(
        is_excused, incident_category
    )
    norm_sched, norm_arr, norm_minutes = _validate_tardiness_timing_details(
        scheduled_start_time=scheduled_start_time,
        actual_arrival_time=actual_arrival_time,
        minutes_late=minutes_late,
    )
    if session is None:
        await init_db()

    async def _run(db: AsyncSession) -> dict[str, Any]:
        async def _lock_tardy_slot_siblings(
            cal_iso: str,
            drv_lower: str,
            base_shift: str,
            *,
            include_id: int | None = None,
        ) -> list[TardinessRecordORM]:
            # `include_id` folds the target row into the SAME single ascending lock even
            # when its stored `driver` is a legacy alias / un-normalized spelling that
            # the normalized `lower(driver)` sibling predicate would not match.
            slot_pred = and_(
                TardinessRecordORM.calendar_date == cal_iso,
                func.lower(TardinessRecordORM.driver) == drv_lower,
            )
            where_pred = (
                slot_pred
                if include_id is None
                else or_(slot_pred, TardinessRecordORM.id == int(include_id))
            )
            sib_rows = (
                (
                    await db.execute(
                        select(TardinessRecordORM)
                        .where(where_pred)
                        .order_by(TardinessRecordORM.id.asc())
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                )
                .scalars()
                .all()
            )
            return [
                r
                for r in sib_rows
                if normalize_raw_shift(r.shift) == base_shift
                or (include_id is not None and int(r.id) == int(include_id))
            ]

        def _tardy_slot_winner(
            rows: list[TardinessRecordORM],
        ) -> TardinessRecordORM | None:
            if not rows:
                return None
            return max(
                rows,
                key=lambda r: (
                    coerce_db_utc_datetime(r.created_at)
                    or datetime.min.replace(tzinfo=UTC),
                    int(r.id),
                ),
            )

        if record_id is not None:
            # Resolve the slot key with a plain UNLOCKED read, then acquire row locks
            # exactly once in strictly ascending `id` order. Locking `record_id` first
            # would invert lock order against a concurrent update of a lower-id
            # sibling (AB-BA deadlock on PostgreSQL).
            slot_key = (
                await db.execute(
                    select(
                        TardinessRecordORM.calendar_date,
                        TardinessRecordORM.driver,
                        TardinessRecordORM.shift,
                    ).where(TardinessRecordORM.id == int(record_id))
                )
            ).first()
            if slot_key is None:
                raise LookupError(f"Tardiness record id={record_id} not found.")
            lookup_key = (
                str(slot_key.calendar_date),
                normalize_driver_name(slot_key.driver).strip().lower(),
                normalize_raw_shift(slot_key.shift),
            )
            siblings = await _lock_tardy_slot_siblings(
                *lookup_key, include_id=int(record_id)
            )
            tardy_orm = next((r for r in siblings if int(r.id) == int(record_id)), None)
            if tardy_orm is None:
                # Deleted by a concurrent session between the unlocked lookup and the
                # locked fetch (the `id` predicate always matches a surviving row).
                raise LookupError(f"Tardiness record id={record_id} not found.")
            locked_key = (
                str(tardy_orm.calendar_date),
                normalize_driver_name(tardy_orm.driver).strip().lower(),
                normalize_raw_shift(tardy_orm.shift),
            )
            if locked_key != lookup_key:
                # Re-keyed to another slot by a concurrent session after the lookup.
                raise AttendanceConflictError(
                    f"Tardiness record id={record_id} was moved by another session. "
                    "Refresh to view the current classification."
                )
        else:
            iso_clean = str(calendar_date_iso or "").strip()[:10]
            norm_drv = normalize_driver_name(str(driver_name or "")).strip()
            clean_veh = str(vehicle_id or "").strip()
            clean_shift = str(shift_key or "").strip()
            if not (iso_clean and norm_drv and clean_veh and clean_shift):
                raise ValueError(
                    "calendar_date_iso, driver_name, vehicle_id, and shift_key are required "
                    "when record_id is None."
                )
            siblings = await _lock_tardy_slot_siblings(
                iso_clean, norm_drv.lower(), normalize_raw_shift(clean_shift)
            )
            tardy_orm = next(
                (
                    r
                    for r in siblings
                    if r.vehicle == clean_veh and r.shift == clean_shift
                ),
                None,
            )
            if tardy_orm is None:
                raise LookupError(
                    f"Tardiness record for ({iso_clean}, {norm_drv}, {clean_veh}, {clean_shift}) not found."
                )

        if expected_is_excused is not None and bool(tardy_orm.is_excused) != bool(
            expected_is_excused
        ):
            raise AttendanceConflictError(
                f"Tardiness record for {tardy_orm.driver} on {tardy_orm.calendar_date} "
                "was already updated by another session. Refresh to view the current classification."
            )

        winner = _tardy_slot_winner(siblings)
        is_winner = winner is None or int(winner.id) == int(tardy_orm.id)
        has_metadata_edit = (
            notes is not None
            or norm_sched is not None
            or norm_arr is not None
            or norm_minutes is not None
        )
        category_unchanged_or_omitted = (
            not str(incident_category or "").strip()
            or str(tardy_orm.incident_category or "") == validated_category
        )
        superseded_metadata_only = (
            not is_winner
            and bool(tardy_orm.is_excused) == validated_excused
            and category_unchanged_or_omitted
            and has_metadata_edit
        )
        if not superseded_metadata_only:
            tardy_orm.is_excused = validated_excused
            tardy_orm.incident_category = validated_category
            tardy_orm.created_at = datetime.now(UTC)
            for sib in siblings:
                if int(sib.id) != int(tardy_orm.id):
                    sib.is_excused = validated_excused
                    sib.incident_category = validated_category
                    flag_modified(sib, "created_at")
        else:
            flag_modified(tardy_orm, "created_at")
        if norm_sched is not None:
            tardy_orm.scheduled_start_time = norm_sched
        if norm_arr is not None:
            tardy_orm.actual_arrival_time = norm_arr
        if norm_minutes is not None:
            tardy_orm.minutes_late = norm_minutes
        if notes is not None:
            tardy_orm.notes = notes.strip()

        if session is None:
            await db.commit()
            await db.refresh(tardy_orm)
        else:
            await db.flush()
            await db.refresh(tardy_orm)
        return _tardiness_orm_to_dict(tardy_orm)

    if session is not None:
        return await _run(session)
    async with get_db_session() as new_session:
        return await _run(new_session)


async def update_tardiness_excused(
    record_id: int | None = None,
    *,
    is_excused: bool,
    incident_category: str | None = None,
    notes: str | None = None,
    scheduled_start_time: datetime | None = None,
    actual_arrival_time: datetime | None = None,
    minutes_late: int | None = None,
    calendar_date_iso: str | None = None,
    driver_name: str | None = None,
    vehicle_id: str | None = None,
    shift_key: str | None = None,
    expected_is_excused: bool | None = None,
    session: AsyncSession | None = None,
    auth_context: AuthContext | None = None,
) -> dict[str, Any]:
    """Public Manager-only wrapper for `_db_update_tardiness_excused`."""
    return await _db_update_tardiness_excused(
        record_id,
        is_excused=is_excused,
        incident_category=incident_category,
        notes=notes,
        scheduled_start_time=scheduled_start_time,
        actual_arrival_time=actual_arrival_time,
        minutes_late=minutes_late,
        calendar_date_iso=calendar_date_iso,
        driver_name=driver_name,
        vehicle_id=vehicle_id,
        shift_key=shift_key,
        expected_is_excused=expected_is_excused,
        session=session,
        auth_context=auth_context,
    )


def list_scheduled_shifts_for_date(
    target_iso_date: str,
    all_blocks: Sequence[tuple[str, ScheduleResult, bool]],
    *,
    callout_events: Sequence[Mapping[str, Any]] = (),
    tardy_events: Sequence[Mapping[str, Any]] = (),
    auth_context: AuthContext | None = None,
) -> list[dict[str, Any]]:
    """
    Returns the Daily Quick-Log roster sheet for `target_iso_date` (Dispatch Manager only).

    Lists every scheduled shift across `all_blocks` on `target_iso_date` (plus any vacated
    call-out events on that date), annotated with current excused/unexcused call-out and
    tardiness status.
    """
    _require_explicit_manager_attendance(auth_context)
    iso_clean = str(target_iso_date or "").strip()[:10]
    if not iso_clean:
        return []

    def _event_recency_key(ev: Mapping[str, Any]) -> tuple[str, int]:
        raw_id = ev.get("id")
        try:
            id_num = int(raw_id) if raw_id is not None else -1
        except (TypeError, ValueError):
            id_num = -1
        return (str(ev.get("created_at") or ev.get("createdAt") or ""), id_num)

    co_by_key: dict[tuple[str, str], Mapping[str, Any]] = {}
    for ev in callout_events:
        if str(ev.get("calendar_date") or "")[:10] != iso_clean:
            continue
        drv = normalize_driver_name(str(ev.get("driver") or "")).strip()
        base_shf = normalize_raw_shift(
            str(ev.get("shift") or ev.get("shift_key") or "")
        )
        if drv:
            slot_pair = (drv.lower(), base_shf)
            prev = co_by_key.get(slot_pair)
            if prev is None or _event_recency_key(ev) >= _event_recency_key(prev):
                co_by_key[slot_pair] = ev

    td_by_key: dict[tuple[str, str], Mapping[str, Any]] = {}
    for ev in tardy_events:
        if str(ev.get("calendar_date") or "")[:10] != iso_clean:
            continue
        drv = normalize_driver_name(str(ev.get("driver") or "")).strip()
        base_shf = normalize_raw_shift(
            str(ev.get("shift") or ev.get("shift_key") or "")
        )
        if drv:
            slot_pair = (drv.lower(), base_shf)
            prev = td_by_key.get(slot_pair)
            if prev is None or _event_recency_key(ev) >= _event_recency_key(prev):
                td_by_key[slot_pair] = ev

    rows_by_slot: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    seen_driver_shift: set[tuple[str, str]] = set()
    block_label_by_week: dict[str, str] = {}

    for source_lbl, b_res, is_live in all_blocks:
        wk_of = b_res.cycle_dates.week1_start.isoformat()
        block_label_by_week.setdefault(wk_of, source_lbl)
        for day_idx, _wk_num, day_label, iso_date in b_res.cycle_dates.day_labels:
            if iso_date[:10] != iso_clean:
                continue
            for (t_k, v_k, s_k), raw_occ in b_res.grid_lookup.items():
                if t_k != day_idx:
                    continue
                occ_str = str(raw_occ or "").strip()
                if is_synthetic_slot_status(occ_str) and not _is_called_out_cell(
                    occ_str
                ):
                    continue
                is_grid_co = _is_called_out_cell(occ_str)
                drv_name = (
                    _extract_called_out_driver(occ_str)
                    if is_grid_co
                    else normalize_driver_name(occ_str)
                ).strip()
                if not drv_name:
                    continue
                base_shf = normalize_raw_shift(s_k)
                slot_k = (drv_name.lower(), base_shf, str(v_k), str(s_k))
                if slot_k in rows_by_slot:
                    continue
                seen_driver_shift.add((drv_name.lower(), base_shf))

                co_ev = co_by_key.get((drv_name.lower(), base_shf))
                td_ev = td_by_key.get((drv_name.lower(), base_shf))
                has_co = co_ev is not None or is_grid_co
                co_excused = bool(co_ev.get("is_excused", False)) if co_ev else False
                has_td = td_ev is not None
                td_excused = bool(td_ev.get("is_excused", False)) if td_ev else False

                if has_co:
                    status_lbl = "Excused Absence" if co_excused else "Called Out"
                elif has_td:
                    status_lbl = "Excused Tardy" if td_excused else "Tardy"
                else:
                    status_lbl = "Scheduled"

                rows_by_slot[slot_k] = {
                    "calendar_date": iso_clean,
                    "day_idx": int(day_idx),
                    "day_label": day_label,
                    "week_of": wk_of,
                    "driver": drv_name,
                    "vehicle": str(v_k),
                    "shift_key": str(s_k),
                    "base_shift": base_shf,
                    "source_label": source_lbl,
                    "is_live": bool(is_live),
                    "status": status_lbl,
                    "has_callout": has_co,
                    "callout_id": co_ev.get("id") if co_ev else None,
                    "callout_vacated_to_open": (
                        bool(
                            co_ev.get("vacated_to_open")
                            or ("vacated" in str(co_ev.get("SlotAction", "")).lower())
                        )
                        if co_ev
                        else False
                    ),
                    "callout_is_excused": co_excused,
                    "callout_category": (
                        co_ev.get("incident_category")
                        if co_ev
                        else ("unexcused_callout" if is_grid_co else None)
                    ),
                    "callout_scheduled_start_time": (
                        co_ev.get("scheduled_start_time") if co_ev else None
                    ),
                    "callout_cancelled_at": (
                        co_ev.get("cancelled_at") if co_ev else None
                    ),
                    "callout_notice_minutes": (
                        co_ev.get("notice_minutes") if co_ev else None
                    ),
                    "callout_notes": str(co_ev.get("notes") or "") if co_ev else "",
                    "has_tardy": has_td,
                    "tardy_id": td_ev.get("id") if td_ev else None,
                    "tardy_is_excused": td_excused,
                    "tardy_category": (
                        td_ev.get("incident_category") if td_ev else None
                    ),
                    "tardy_scheduled_start_time": (
                        td_ev.get("scheduled_start_time") if td_ev else None
                    ),
                    "tardy_actual_arrival_time": (
                        td_ev.get("actual_arrival_time") if td_ev else None
                    ),
                    "tardy_minutes_late": (
                        td_ev.get("minutes_late") if td_ev else None
                    ),
                    "tardy_notes": str(td_ev.get("notes") or "") if td_ev else "",
                }

    # Include call-out events whose slot was vacated to OPEN SHIFT so they still show in Quick-Log
    for (drv_lower, base_shf), co_ev in co_by_key.items():
        if (drv_lower, base_shf) in seen_driver_shift:
            continue
        drv_name = normalize_driver_name(str(co_ev.get("driver") or "")).strip()
        veh_str = str(co_ev.get("vehicle") or "")
        shf_key = str(co_ev.get("shift_key") or co_ev.get("shift") or base_shf)
        co_excused = bool(co_ev.get("is_excused", False))
        td_ev = td_by_key.get((drv_lower, base_shf))
        has_td = td_ev is not None
        td_excused = bool(td_ev.get("is_excused", False)) if td_ev else False
        rows_by_slot[(drv_lower, base_shf, veh_str, shf_key)] = {
            "calendar_date": iso_clean,
            "day_idx": int(co_ev.get("day_idx", 0)),
            "day_label": str(co_ev.get("day_label") or iso_clean),
            "week_of": str(co_ev.get("week_of") or iso_clean),
            "driver": drv_name,
            "vehicle": veh_str,
            "shift_key": shf_key,
            "base_shift": base_shf,
            "source_label": block_label_by_week.get(
                str(co_ev.get("week_of") or ""),
                f"Cycle {co_ev.get('week_of', '')}".strip(),
            ),
            "is_live": True,
            "status": "Excused Absence" if co_excused else "Called Out",
            "has_callout": True,
            "callout_id": co_ev.get("id"),
            "callout_vacated_to_open": bool(
                co_ev.get("vacated_to_open")
                or ("vacated" in str(co_ev.get("SlotAction", "")).lower())
            ),
            "callout_is_excused": co_excused,
            "callout_category": co_ev.get("incident_category") or "unexcused_callout",
            "callout_scheduled_start_time": co_ev.get("scheduled_start_time"),
            "callout_cancelled_at": co_ev.get("cancelled_at"),
            "callout_notice_minutes": co_ev.get("notice_minutes"),
            "callout_notes": str(co_ev.get("notes") or ""),
            "has_tardy": has_td,
            "tardy_id": td_ev.get("id") if td_ev else None,
            "tardy_is_excused": td_excused,
            "tardy_category": td_ev.get("incident_category") if td_ev else None,
            "tardy_scheduled_start_time": (
                td_ev.get("scheduled_start_time") if td_ev else None
            ),
            "tardy_actual_arrival_time": (
                td_ev.get("actual_arrival_time") if td_ev else None
            ),
            "tardy_minutes_late": td_ev.get("minutes_late") if td_ev else None,
            "tardy_notes": str(td_ev.get("notes") or "") if td_ev else "",
        }

    return sorted(
        rows_by_slot.values(),
        key=lambda r: (
            0 if r["base_shift"] == "Morning" else 1,
            r["driver"].lower(),
            r["vehicle"],
            r["shift_key"],
        ),
    )


# ==============================================================================
# 2. SCHEDULE BLOCK COLLECTION & ROLLING 60-DAY ANALYTICS ENGINE (MANAGER ONLY)
# ==============================================================================


def _collect_all_schedule_blocks_for_analytics(
    *,
    auth_context: AuthContext | None = None,
) -> list[tuple[str, ScheduleResult, bool]]:
    """Collects active, stacked, and archived schedule blocks for rolling window coverage."""
    require_manager(auth_context)

    published = _get_published_schedule_blocks()
    collected: list[tuple[str, ScheduleResult, bool]] = []
    seen_week_starts: set[str] = set()

    for _b_id, b_lbl, b_res, _ in published:
        wk_iso = b_res.cycle_dates.week1_start.isoformat()
        seen_week_starts.add(wk_iso)
        collected.append((b_lbl, b_res, True))

    history_records = st.session_state.get("history_records", [])
    ext_snapshots = st.session_state.get("archive_snapshots_map", {})
    base_fleet = st.session_state.get("fleet", [])
    base_drivers = st.session_state.get("drivers", [])
    base_sys_params = st.session_state.get("system_params") or SystemConstraintParams()
    base_config = st.session_state.get("config") or SolverConfig()

    for rec in history_records:
        try:
            h_res = _reconstruct_schedule_from_history_record(
                rec,
                ext_snapshots=ext_snapshots,
                base_fleet=base_fleet,
                base_drivers=base_drivers,
                base_sys_params=base_sys_params,
                base_config=base_config,
            )
            wk_iso = h_res.cycle_dates.week1_start.isoformat()
            if wk_iso not in seen_week_starts:
                seen_week_starts.add(wk_iso)
                collected.append((rec.cycle_label, h_res, False))
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            logger.warning(
                "Skipping historical cycle record %s during analytics collection: %s",
                getattr(rec, "record_id", "unknown"),
                exc,
            )
            continue

    return collected


def _find_driver_shift_on_date(
    driver_name: str,
    target_iso_date: str,
    all_blocks: list[tuple[str, ScheduleResult, bool]],
    *,
    auth_context: AuthContext | None = None,
) -> dict[str, Any] | None:
    """Finds a driver's scheduled shift on `target_iso_date` across any schedule block."""
    require_manager(auth_context)

    norm_target = normalize_driver_name(driver_name).lower()
    iso_clean = target_iso_date[:10]

    for source_lbl, b_res, is_live in all_blocks:
        wk_of = b_res.cycle_dates.week1_start.isoformat()
        for day_idx, _wk_num, day_label, iso_date in b_res.cycle_dates.day_labels:
            if iso_date[:10] != iso_clean:
                continue
            for (t_k, v_k, s_k), raw_occ in b_res.grid_lookup.items():
                if t_k != day_idx:
                    continue
                occ_str = str(raw_occ or "").strip()
                if is_synthetic_slot_status(occ_str) and not _is_called_out_cell(
                    occ_str
                ):
                    continue
                cell_drv = (
                    _extract_called_out_driver(occ_str)
                    if _is_called_out_cell(occ_str)
                    else normalize_driver_name(occ_str)
                )
                if cell_drv.lower() == norm_target:
                    return {
                        "calendar_date": iso_clean,
                        "day_idx": int(day_idx),
                        "day_label": day_label,
                        "week_of": wk_of,
                        "vehicle": str(v_k),
                        "shift_key": str(s_k),
                        "base_shift": normalize_raw_shift(s_k),
                        "source_label": source_lbl,
                        "is_live": bool(is_live),
                        "block_res": b_res,
                    }
    return None


def _get_driver_scheduled_dates_list(
    driver_name: str,
    all_blocks: list[tuple[str, ScheduleResult, bool]],
    window_days: int = 90,
    *,
    auth_context: AuthContext | None = None,
) -> list[dict[str, Any]]:
    """
    Returns all scheduled shifts for `driver_name` across live and historical blocks,
    keyed by `(calendar_date, base_shift)` so same-day double shifts are preserved.
    """
    require_manager(auth_context)

    norm_target = normalize_driver_name(driver_name).lower()
    today_dt = _pacific_today()
    start_cutoff_dt = today_dt - timedelta(days=max(1, int(window_days) - 1))

    by_date_shift: dict[tuple[str, str], dict[str, Any]] = {}
    for source_lbl, b_res, is_live in all_blocks:
        wk_of = b_res.cycle_dates.week1_start.isoformat()
        for day_idx, _wk_num, day_label, iso_date in b_res.cycle_dates.day_labels:
            try:
                cur_dt = date.fromisoformat(iso_date[:10])
            except ValueError:
                continue
            if cur_dt < start_cutoff_dt and not is_live:
                continue

            for (t_k, v_k, s_k), raw_occ in b_res.grid_lookup.items():
                if t_k != day_idx:
                    continue
                occ_str = str(raw_occ or "").strip()
                if is_synthetic_slot_status(occ_str) and not _is_called_out_cell(
                    occ_str
                ):
                    continue
                if _is_called_out_cell(occ_str):
                    cell_drv = _extract_called_out_driver(occ_str)
                    status_tag = "🚨 Marked Called Out"
                else:
                    cell_drv = normalize_driver_name(occ_str)
                    status_tag = "🟢 Scheduled"

                if cell_drv.lower() == norm_target:
                    iso_clean = iso_date[:10]
                    base_shf = normalize_raw_shift(s_k)
                    by_date_shift.setdefault(
                        (iso_clean, base_shf),
                        {
                            "calendar_date": iso_clean,
                            "day_idx": int(day_idx),
                            "day_label": day_label,
                            "week_of": wk_of,
                            "vehicle": str(v_k),
                            "shift_key": str(s_k),
                            "base_shift": base_shf,
                            "source_label": source_lbl,
                            "is_live": bool(is_live),
                            "status_tag": status_tag,
                            "block_res": b_res,
                        },
                    )
    return sorted(
        by_date_shift.values(),
        key=lambda x: (x["calendar_date"], x["base_shift"]),
        reverse=True,
    )


def _compute_rolling_callout_metrics(
    window_days: int = 60,
    include_future_cycle_days: bool = False,
    *,
    today: date | None = None,
    auth_context: AuthContext | None = None,
) -> dict[str, Any]:
    """
    Computes rolling 60-day statistics for both Call-Outs and Tardiness (Dispatch Manager only).
    - Uses `America/Los_Angeles` operational dates for rolling window cutoffs.
    - Keys shift maps by `(calendar_date, driver_lower, base_shift)` so same-day multi-shift
      assignments, call-outs, and tardies never clobber one another.
    - Includes former drivers present in historical blocks or incident ledgers in fleet totals
      and `driver_rows`.
    """
    ctx = require_manager(auth_context)

    today_dt = today if today is not None else _pacific_today()
    start_cutoff_dt = today_dt - timedelta(days=max(1, int(window_days) - 1))

    all_blocks = _collect_all_schedule_blocks_for_analytics(auth_context=ctx)
    primary_res: ScheduleResult = st.session_state.schedule_result

    max_published_dt = max(
        (b_res.cycle_dates.week2_end for _, b_res, is_live in all_blocks if is_live),
        default=today_dt,
    )
    end_cutoff_dt = (
        max(today_dt, max_published_dt) if include_future_cycle_days else today_dt
    )

    db_callouts: list[CallOutRecordResponse] = run_async(
        _execute_list_call_out_records(auth_context=ctx)
    )
    db_tardies: list[dict[str, Any]] = run_async(
        _db_list_tardiness_records(auth_context=ctx)
    )

    # Keyed by (calendar_date_iso, driver_lower, base_shift) to support multi-shift days
    scheduled_by_slot: dict[tuple[str, str, str], dict[str, str]] = {}
    callout_by_slot: dict[tuple[str, str, str], dict[str, Any]] = {}
    tardy_by_slot: dict[tuple[str, str, str], dict[str, Any]] = {}

    for source_lbl, b_res, _ in all_blocks:
        for day_idx, _wk_num, day_label, iso_date in b_res.cycle_dates.day_labels:
            cal_iso = iso_date[:10]
            try:
                cur_dt = date.fromisoformat(cal_iso)
            except ValueError:
                continue
            if not (start_cutoff_dt <= cur_dt <= end_cutoff_dt):
                continue

            for (t_k, v_k, s_k), raw_occ in b_res.grid_lookup.items():
                if t_k != day_idx:
                    continue
                occ_str = str(raw_occ or "").strip()
                if is_synthetic_slot_status(occ_str) and not _is_called_out_cell(
                    occ_str
                ):
                    continue

                base_shf = normalize_raw_shift(s_k)
                if _is_called_out_cell(occ_str):
                    co_drv = _extract_called_out_driver(occ_str)
                    if co_drv:
                        key = (cal_iso, co_drv.lower(), base_shf)
                        scheduled_by_slot.setdefault(
                            key,
                            {
                                "calendar_date": cal_iso,
                                "day_label": day_label,
                                "driver": co_drv,
                                "vehicle": v_k,
                                "shift": base_shf,
                                "shift_key": s_k,
                                "source": source_lbl,
                            },
                        )
                        callout_by_slot.setdefault(
                            key,
                            {
                                "id": None,
                                "incident_type": "Call-Out",
                                "calendar_date": cal_iso,
                                "day_label": day_label,
                                "week_of": b_res.cycle_dates.week1_start.isoformat(),
                                "day_idx": day_idx,
                                "driver": co_drv,
                                "vehicle": v_k,
                                "shift": base_shf,
                                "shift_key": s_k,
                                "is_excused": False,
                                "incident_category": "unexcused_callout",
                                "SlotAction": "Marked on Grid",
                                "notes": "Marked Called Out on Schedule Grid",
                            },
                        )
                else:
                    norm_drv = normalize_driver_name(occ_str)
                    if norm_drv:
                        key = (cal_iso, norm_drv.lower(), base_shf)
                        scheduled_by_slot.setdefault(
                            key,
                            {
                                "calendar_date": cal_iso,
                                "day_label": day_label,
                                "driver": norm_drv,
                                "vehicle": v_k,
                                "shift": base_shf,
                                "shift_key": s_k,
                                "source": source_lbl,
                            },
                        )

    # Iterate ascending (oldest -> newest) so the latest (created_at, id) wins per slot,
    # matching `src/ranking_store.py:_load_db_attendance_summaries`.
    for co_rec in reversed(db_callouts):
        cal_iso = co_rec.calendarDate[:10]
        try:
            co_dt = date.fromisoformat(cal_iso)
        except ValueError:
            continue
        if not (start_cutoff_dt <= co_dt <= end_cutoff_dt):
            continue

        norm_drv = normalize_driver_name(co_rec.driver)
        base_shf = normalize_raw_shift(co_rec.shift)
        key = (cal_iso, norm_drv.lower(), base_shf)

        scheduled_by_slot[key] = {
            "calendar_date": cal_iso,
            "day_label": co_rec.dayLabel,
            "driver": norm_drv,
            "vehicle": co_rec.vehicle,
            "shift": base_shf,
            "shift_key": co_rec.shift,
            "source": f"Cycle {co_rec.weekOf}",
        }
        co_excused_flag = bool(co_rec.isExcused)
        co_category = co_rec.incidentCategory or (
            "excused_other" if co_excused_flag else "unexcused_callout"
        )
        callout_by_slot[key] = {
            "id": co_rec.id,
            "incident_type": "Call-Out",
            "calendar_date": cal_iso,
            "day_label": co_rec.dayLabel,
            "week_of": co_rec.weekOf,
            "day_idx": co_rec.dayIdx,
            "driver": norm_drv,
            "vehicle": co_rec.vehicle,
            "shift": base_shf,
            "shift_key": co_rec.shift,
            "is_excused": co_excused_flag,
            "incident_category": co_category,
            "scheduled_start_time": co_rec.scheduledStartTime,
            "cancelled_at": co_rec.cancelledAt,
            "notice_minutes": co_rec.noticeMinutes,
            "SlotAction": (
                "Vacated to OPEN SHIFT"
                if co_rec.vacatedToOpen
                else "Kept Marked as Called Out"
            ),
            "notes": co_rec.notes or "",
            "created_at": co_rec.createdAt,
        }

    for td_rec in reversed(db_tardies):
        cal_iso = str(td_rec["calendarDate"])[:10]
        try:
            td_dt = date.fromisoformat(cal_iso)
        except ValueError:
            continue
        if not (start_cutoff_dt <= td_dt <= end_cutoff_dt):
            continue

        norm_drv = normalize_driver_name(str(td_rec["driver"]))
        base_shf = normalize_raw_shift(str(td_rec["shift"]))
        key = (cal_iso, norm_drv.lower(), base_shf)

        scheduled_by_slot.setdefault(
            key,
            {
                "calendar_date": cal_iso,
                "day_label": str(td_rec["dayLabel"]),
                "driver": norm_drv,
                "vehicle": str(td_rec["vehicle"]),
                "shift": base_shf,
                "shift_key": str(td_rec["shift"]),
                "source": f"Cycle {td_rec['weekOf']}",
            },
        )
        td_excused_flag = bool(td_rec.get("isExcused", False))
        td_category = str(
            td_rec.get("incidentCategory")
            or (EXCUSED_TARDY_CATEGORY if td_excused_flag else UNEXCUSED_TARDY_CATEGORY)
        )
        raw_min_late = td_rec.get("minutesLate")
        tardy_by_slot[key] = {
            "id": td_rec["id"],
            "incident_type": "Tardy",
            "calendar_date": cal_iso,
            "day_label": str(td_rec["dayLabel"]),
            "week_of": str(td_rec["weekOf"]),
            "day_idx": int(td_rec["dayIdx"]),
            "driver": norm_drv,
            "vehicle": str(td_rec["vehicle"]),
            "shift": base_shf,
            "shift_key": str(td_rec["shift"]),
            "is_excused": td_excused_flag,
            "incident_category": td_category,
            "scheduled_start_time": td_rec.get("scheduledStartTime"),
            "actual_arrival_time": td_rec.get("actualArrivalTime"),
            "minutes_late": (int(raw_min_late) if raw_min_late is not None else None),
            "SlotAction": "Internal Tardy Log (No Schedule Change)",
            "notes": str(td_rec.get("notes") or ""),
            "created_at": str(td_rec.get("createdAt") or ""),
        }

    # Build ordered list of active roster drivers plus any former drivers seen in the window
    active_roster_lower: set[str] = set()
    driver_entries: list[tuple[str, str, bool]] = []
    for d_prof in primary_res.driver_profiles:
        active_roster_lower.add(d_prof.name.strip().lower())
        is_inactive = d_prof.status.strip().lower() == "inactive"
        driver_entries.append((d_prof.name, d_prof.shift_type, is_inactive))

    former_display_names: dict[str, str] = {}
    former_shift_votes: dict[str, dict[str, int]] = {}
    for _map in (scheduled_by_slot, callout_by_slot, tardy_by_slot):
        for (_cal, drv_lower, shf), item in _map.items():
            raw_drv_name = normalize_driver_name(str(item["driver"]))
            if not raw_drv_name or is_synthetic_slot_status(raw_drv_name):
                continue
            if drv_lower not in active_roster_lower:
                former_display_names.setdefault(drv_lower, raw_drv_name)
                votes = former_shift_votes.setdefault(
                    drv_lower, {"Morning": 0, "Afternoon": 0}
                )
                votes["Morning" if shf == "Morning" else "Afternoon"] += 1

    for drv_lower in sorted(former_display_names.keys()):
        votes = former_shift_votes.get(drv_lower, {"Morning": 0, "Afternoon": 0})
        inferred_window = (
            "Afternoon" if votes["Afternoon"] > votes["Morning"] else "Morning"
        )
        driver_entries.append((former_display_names[drv_lower], inferred_window, True))

    driver_rows: list[dict[str, Any]] = []
    attendance_summaries: dict[str, DriverAttendanceSummary] = {}
    fleet_scheduled = 0
    fleet_effective_scheduled = 0
    fleet_callouts = 0
    fleet_unexcused_callouts = 0
    fleet_excused_callouts = 0
    fleet_tardies = 0
    fleet_unexcused_tardies = 0
    fleet_excused_tardies = 0
    fleet_known_tardy_minutes_n = 0
    fleet_total_minutes_late = 0
    morning_scheduled = 0
    morning_callouts = 0
    morning_tardies = 0
    afternoon_scheduled = 0
    afternoon_callouts = 0
    afternoon_tardies = 0

    for d_name, shift_window, is_former in driver_entries:
        d_lower = d_name.lower()
        d_sched_items = [
            v for (_dt, drv, _shf), v in scheduled_by_slot.items() if drv == d_lower
        ]
        d_co_items = [
            v for (_dt, drv, _shf), v in callout_by_slot.items() if drv == d_lower
        ]
        d_td_items = [
            v for (_dt, drv, _shf), v in tardy_by_slot.items() if drv == d_lower
        ]

        sched_cnt = len(d_sched_items)
        co_cnt = len(d_co_items)
        excused_co_cnt = sum(1 for item in d_co_items if item.get("is_excused"))
        unexcused_co_cnt = co_cnt - excused_co_cnt
        td_cnt = len(d_td_items)
        excused_td_cnt = sum(1 for item in d_td_items if item.get("is_excused"))
        unexcused_td_cnt = td_cnt - excused_td_cnt
        known_td_mins = [
            int(item["minutes_late"])
            for item in d_td_items
            if item.get("minutes_late") is not None
        ]
        known_td_min_n = len(known_td_mins)
        total_td_min = sum(known_td_mins)
        avg_td_min = (
            round(total_td_min / known_td_min_n, 1) if known_td_min_n > 0 else None
        )

        effective_sched_cnt = max(0, sched_cnt - excused_co_cnt)
        worked_cnt = max(0, sched_cnt - co_cnt)
        co_pct = (
            (unexcused_co_cnt / effective_sched_cnt * 100.0)
            if effective_sched_cnt > 0
            else 0.0
        )
        rel_pct = 100.0 - co_pct if effective_sched_cnt > 0 else 100.0
        td_pct = (unexcused_td_cnt / worked_cnt * 100.0) if worked_cnt > 0 else 0.0
        ontime_pct = max(0.0, 100.0 - td_pct) if worked_cnt > 0 else 100.0

        fleet_scheduled += sched_cnt
        fleet_effective_scheduled += effective_sched_cnt
        fleet_callouts += co_cnt
        fleet_unexcused_callouts += unexcused_co_cnt
        fleet_excused_callouts += excused_co_cnt
        fleet_tardies += td_cnt
        fleet_unexcused_tardies += unexcused_td_cnt
        fleet_excused_tardies += excused_td_cnt
        fleet_known_tardy_minutes_n += known_td_min_n
        fleet_total_minutes_late += total_td_min

        attendance_summaries[d_name] = DriverAttendanceSummary(
            driver_name=d_name,
            total_scheduled_shifts=sched_cnt,
            unexcused_callouts=unexcused_co_cnt,
            excused_callouts=excused_co_cnt,
            unexcused_tardies=unexcused_td_cnt,
            excused_tardies=excused_td_cnt,
        )

        for item in d_sched_items:
            if item["shift"] == "Morning":
                morning_scheduled += 1
            else:
                afternoon_scheduled += 1
        for item in d_co_items:
            if item["shift"] == "Morning":
                morning_callouts += 1
            else:
                afternoon_callouts += 1
        for item in d_td_items:
            if item["shift"] == "Morning":
                morning_tardies += 1
            else:
                afternoon_tardies += 1

        co_dates_formatted = [
            f"{item['calendar_date']} ({item['day_label']} • {item['shift']} • Van {item['vehicle']}"
            + (f" — {item['notes']}" if item.get("notes") else "")
            + ")"
            for item in sorted(
                d_co_items, key=lambda x: (x["calendar_date"], x["shift"]), reverse=True
            )
        ]
        td_dates_formatted = [
            f"{item['calendar_date']} ({item['day_label']} • {item['shift']} • Van {item['vehicle']}"
            + (f" — {item['notes']}" if item.get("notes") else "")
            + ")"
            for item in sorted(
                d_td_items, key=lambda x: (x["calendar_date"], x["shift"]), reverse=True
            )
        ]

        window_badge = (
            f"☀️ {shift_window}" if shift_window == "Morning" else f"🌇 {shift_window}"
        )
        if is_former:
            window_badge = f"{window_badge} (Former)"

        driver_rows.append(
            {
                "Driver": d_name,
                "Shift Window": window_badge,
                "Scheduled Shifts": sched_cnt,
                "Effective Scheduled Shifts": effective_sched_cnt,
                "Shifts Worked": worked_cnt,
                "Call-Outs": co_cnt,
                "Unexcused Call-Outs": unexcused_co_cnt,
                "Excused Call-Outs": excused_co_cnt,
                "Call-Out %": round(co_pct, 1),
                "Tardies": td_cnt,
                "Unexcused Tardies": unexcused_td_cnt,
                "Excused Tardies": excused_td_cnt,
                "Known Tardy Minutes n": known_td_min_n,
                "Total Minutes Late": total_td_min,
                "Avg Minutes Late": avg_td_min,
                "Tardy %": round(td_pct, 1),
                "Attendance Reliability %": round(rel_pct, 1),
                "On-Time %": round(ontime_pct, 1),
                "Call-Out Dates & Notes": (
                    ", ".join(co_dates_formatted) if co_dates_formatted else "— None"
                ),
                "Tardy Dates & Notes": (
                    ", ".join(td_dates_formatted) if td_dates_formatted else "— None"
                ),
            }
        )

    fleet_worked = max(0, fleet_scheduled - fleet_callouts)
    fleet_co_pct = (
        (fleet_unexcused_callouts / fleet_effective_scheduled * 100.0)
        if fleet_effective_scheduled > 0
        else 0.0
    )
    fleet_rel_pct = 100.0 - fleet_co_pct if fleet_effective_scheduled > 0 else 100.0
    fleet_td_pct = (
        (fleet_unexcused_tardies / fleet_worked * 100.0) if fleet_worked > 0 else 0.0
    )
    fleet_ontime_pct = max(0.0, 100.0 - fleet_td_pct) if fleet_worked > 0 else 100.0
    fleet_avg_minutes_late = (
        round(fleet_total_minutes_late / fleet_known_tardy_minutes_n, 1)
        if fleet_known_tardy_minutes_n > 0
        else None
    )

    am_co_pct = (
        (morning_callouts / morning_scheduled * 100.0) if morning_scheduled > 0 else 0.0
    )
    pm_co_pct = (
        (afternoon_callouts / afternoon_scheduled * 100.0)
        if afternoon_scheduled > 0
        else 0.0
    )

    all_callout_events = sorted(
        callout_by_slot.values(),
        key=lambda x: (x["calendar_date"], x["shift"]),
        reverse=True,
    )
    all_tardy_events = sorted(
        tardy_by_slot.values(),
        key=lambda x: (x["calendar_date"], x["shift"]),
        reverse=True,
    )
    combined_events = sorted(
        all_callout_events + all_tardy_events,
        key=lambda x: (x["calendar_date"], x["shift"], x["incident_type"]),
        reverse=True,
    )

    return {
        "start_cutoff": start_cutoff_dt.isoformat(),
        "end_cutoff": end_cutoff_dt.isoformat(),
        "window_days": window_days,
        "fleet_scheduled": fleet_scheduled,
        "fleet_effective_scheduled": fleet_effective_scheduled,
        "fleet_worked": fleet_worked,
        "fleet_callouts": fleet_callouts,
        "fleet_unexcused_callouts": fleet_unexcused_callouts,
        "fleet_excused_callouts": fleet_excused_callouts,
        "fleet_co_pct": round(fleet_co_pct, 2),
        "fleet_rel_pct": round(fleet_rel_pct, 2),
        "fleet_tardies": fleet_tardies,
        "fleet_unexcused_tardies": fleet_unexcused_tardies,
        "fleet_excused_tardies": fleet_excused_tardies,
        "fleet_known_tardy_minutes_n": fleet_known_tardy_minutes_n,
        "fleet_total_minutes_late": fleet_total_minutes_late,
        "fleet_avg_minutes_late": fleet_avg_minutes_late,
        "fleet_td_pct": round(fleet_td_pct, 2),
        "fleet_ontime_pct": round(fleet_ontime_pct, 2),
        "morning_scheduled": morning_scheduled,
        "morning_callouts": morning_callouts,
        "morning_tardies": morning_tardies,
        "am_co_pct": round(am_co_pct, 2),
        "afternoon_scheduled": afternoon_scheduled,
        "afternoon_callouts": afternoon_callouts,
        "afternoon_tardies": afternoon_tardies,
        "pm_co_pct": round(pm_co_pct, 2),
        "driver_rows": driver_rows,
        "attendance_summaries": attendance_summaries,
        "callout_events": all_callout_events,
        "tardy_events": all_tardy_events,
        "combined_events": combined_events,
    }


# ==============================================================================
# 3. DEFAULT DATE / BLOCK SELECTION HELPERS (FLEET HUB TIME)
# ==============================================================================

_T = TypeVar("_T")


def _coerce_item_date(raw_val: Any) -> date | None:
    """Coerces a date, datetime, or ISO date string into a `date`, or returns None."""
    if raw_val is None:
        return None
    if isinstance(raw_val, datetime):
        return raw_val.date()
    if isinstance(raw_val, date):
        return raw_val
    if isinstance(raw_val, str):
        cleaned = raw_val.strip()
        if len(cleaned) >= 10:
            try:
                return date.fromisoformat(cleaned[:10])
            except ValueError:
                return None
    return None


def find_default_shift_index_for_date(
    items: Sequence[_T],
    target_date: date | None = None,
    date_getter: Callable[[_T], Any] | None = None,
) -> int:
    """
    Returns the index in `items` matching `target_date` (defaulting to `get_hub_today()`).
    If no exact match exists, falls back to the closest shift by absolute day delta,
    breaking ties by earliest occurrence in `items`. Returns 0 if `items` is empty
    or no dates can be parsed.
    """
    if not items:
        return 0

    resolved_target = _coerce_item_date(target_date) or get_hub_today()
    getter: Callable[[_T], Any] = (
        date_getter if date_getter is not None else (lambda x: x)
    )

    best_idx = 0
    best_delta: int | None = None

    for idx, item in enumerate(items):
        try:
            raw_dt = getter(item)
        except (KeyError, TypeError, AttributeError, IndexError, ValueError):
            continue
        item_dt = _coerce_item_date(raw_dt)
        if item_dt is None:
            continue
        if item_dt == resolved_target:
            return idx
        delta = abs((item_dt - resolved_target).days)
        if best_delta is None or delta < best_delta:
            best_delta = delta
            best_idx = idx

    return best_idx


def find_default_block_index_for_date(
    blocks: Sequence[Any],
    target_date: date | None = None,
) -> int:
    """
    Returns the index of the published schedule block whose cycle window contains
    `target_date` (defaulting to `get_hub_today()`). Falls back to the closest
    block by day distance if none contains `target_date`, or 0 if `blocks` is empty.
    """
    if not blocks:
        return 0

    resolved_target = _coerce_item_date(target_date) or get_hub_today()
    best_idx = 0
    best_dist: int | None = None

    for idx, blk in enumerate(blocks):
        b_res = blk[2] if isinstance(blk, (tuple, list)) and len(blk) >= 3 else blk
        cycle_dates = getattr(b_res, "cycle_dates", None)
        if cycle_dates is None:
            continue
        start_dt = _coerce_item_date(getattr(cycle_dates, "week1_start", None))
        end_dt = _coerce_item_date(getattr(cycle_dates, "week2_end", None))
        if start_dt is None or end_dt is None:
            continue
        if start_dt <= resolved_target <= end_dt:
            return idx
        dist = min(
            abs((resolved_target - start_dt).days), abs((resolved_target - end_dt).days)
        )
        if best_dist is None or dist < best_dist:
            best_dist = dist
            best_idx = idx

    return best_idx
