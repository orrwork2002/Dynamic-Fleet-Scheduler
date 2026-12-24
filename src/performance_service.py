"""Authenticated Manager-only orchestration service for Driver Performance Scorecards (`D-014`).

Strict layer contract (`docs/ROADMAP.md` §"Module contracts"):
- Enforces `require_explicit_manager(auth_context)` at EVERY public entry point BEFORE
  opening a session or querying/mutating any DB state.
- Owns one outer transaction per logical action, respecting `D-008` lock ordering
  (`SystemConstraintParamsORM(1)` -> `ActiveScheduleMetadataORM(1..5)` -> feature rows).
- Calls lower modules only (`performance_store`, `performance_engine`, `swap_routes`,
  `attendance_service`). Zero `streamlit` imports and zero `run_async()` calls.
- Supports clean `session_factory` injection (defaulting to `AsyncSessionLocal`) so
  async integration tests execute against real SQLite/PostgreSQL with zero mocks.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from datetime import date, datetime
from typing import Any, Literal, TypeVar

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.attendance_service import update_tardiness_excused
from src.auth import AuthContext, require_explicit_manager
from src.database import (
    AsyncSessionLocal,
    SystemConstraintParamsORM,
    init_db,
)
from src.performance_models import (
    CanonicalDriverIdentity,
    DateWindow,
    ExceptionExclusionFlags,
    PerformanceExceptionAuditDTO,
    PerformanceExceptionCategory,
    PerformanceExceptionDTO,
    VerifiedAttendanceEventDTO,
)
from src.performance_store import (
    _UNSET,
    PerformanceConflictError,
    PerformanceImmutableError,
    PerformanceNotFoundError,
    create_performance_exception_in_session,
    get_performance_exception_in_session,
    list_exception_audit_logs_in_session,
    list_performance_exceptions_in_session,
    soft_delete_performance_exception_in_session,
    update_performance_exception_in_session,
)
from src.swap_routes import AttendanceConflictError, update_call_out_excused

logger = logging.getLogger(__name__)

_T = TypeVar("_T")
SessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]


# ==============================================================================
# 1. TRANSACTION & D-008 LOCK ORDERING HELPERS
# ==============================================================================


async def _acquire_d008_system_lock(session: AsyncSession) -> None:
    """Acquires the canonical `D-008` outer lock on `SystemConstraintParamsORM(1)` if present."""
    await session.execute(
        select(SystemConstraintParamsORM)
        .where(SystemConstraintParamsORM.id == 1)
        .with_for_update()
    )


async def _run_read(
    fn: Callable[[AsyncSession], Awaitable[_T]],
    *,
    session_factory: SessionFactory | None = None,
) -> _T:
    if session_factory is None:
        await init_db()
    factory: SessionFactory = (
        session_factory if session_factory is not None else AsyncSessionLocal
    )
    async with factory() as db:
        return await fn(db)


async def _run_write(
    fn: Callable[[AsyncSession], Awaitable[_T]],
    *,
    session_factory: SessionFactory | None = None,
    acquire_system_lock: bool = True,
) -> _T:
    """Executes `fn(db)` inside one outer atomic transaction with rollback on any error."""
    if session_factory is None:
        await init_db()
    factory: SessionFactory = (
        session_factory if session_factory is not None else AsyncSessionLocal
    )
    async with factory() as db:
        try:
            if acquire_system_lock:
                await _acquire_d008_system_lock(db)
            result = await fn(db)
            await db.commit()
            return result
        except Exception:
            await db.rollback()
            raise


# ==============================================================================
# 2. PERFORMANCE EXCEPTIONS & UNIFIED ATTENDANCE RECLASSIFICATION (TASK 16)
# ==============================================================================


async def create_performance_exception(
    *,
    driver_identity: CanonicalDriverIdentity | str,
    shift_date: date,
    category: PerformanceExceptionCategory | str,
    auth_context: AuthContext | None = None,
    is_excused: bool | None = None,
    exclusion_flags: ExceptionExclusionFlags | None = None,
    scheduled_vehicle_id: str | None = None,
    scheduled_shift_key: str | None = None,
    schedule_calendar_date: str | None = None,
    linked_shift_record_id: int | None = None,
    linked_logical_shift_key: str | None = None,
    occurred_at_utc: datetime | None = None,
    duration_minutes: int | None = None,
    custom_reason: str | None = None,
    notes: str | None = None,
    session_factory: SessionFactory | None = None,
) -> PerformanceExceptionDTO:
    """Creates a versioned performance exception and its `'create'` audit row atomically."""
    ctx = require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> PerformanceExceptionDTO:
        return await create_performance_exception_in_session(
            db,
            driver_identity=driver_identity,
            shift_date=shift_date,
            category=category,
            auth_context=ctx,
            is_excused=is_excused,
            exclusion_flags=exclusion_flags,
            scheduled_vehicle_id=scheduled_vehicle_id,
            scheduled_shift_key=scheduled_shift_key,
            schedule_calendar_date=schedule_calendar_date,
            linked_shift_record_id=linked_shift_record_id,
            linked_logical_shift_key=linked_logical_shift_key,
            occurred_at_utc=occurred_at_utc,
            duration_minutes=duration_minutes,
            custom_reason=custom_reason,
            notes=notes,
        )

    return await _run_write(_op, session_factory=session_factory)


async def update_performance_exception(
    exception_id: int,
    *,
    expected_version: int,
    auth_context: AuthContext | None = None,
    category: PerformanceExceptionCategory | str | None = None,
    is_excused: bool | None = None,
    exclusion_flags: ExceptionExclusionFlags | None = None,
    apply_category_defaults: bool = False,
    scheduled_vehicle_id: Any = _UNSET,
    scheduled_shift_key: Any = _UNSET,
    linked_shift_record_id: Any = _UNSET,
    linked_logical_shift_key: Any = _UNSET,
    occurred_at_utc: Any = _UNSET,
    duration_minutes: Any = _UNSET,
    custom_reason: Any = _UNSET,
    notes: Any = _UNSET,
    session_factory: SessionFactory | None = None,
) -> PerformanceExceptionDTO:
    """Updates an active performance exception under optimistic locking + `'update'` audit."""
    ctx = require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> PerformanceExceptionDTO:
        return await update_performance_exception_in_session(
            db,
            exception_id,
            expected_version=expected_version,
            auth_context=ctx,
            action="update",
            category=category,
            is_excused=is_excused,
            exclusion_flags=exclusion_flags,
            apply_category_defaults=apply_category_defaults,
            scheduled_vehicle_id=scheduled_vehicle_id,
            scheduled_shift_key=scheduled_shift_key,
            linked_shift_record_id=linked_shift_record_id,
            linked_logical_shift_key=linked_logical_shift_key,
            occurred_at_utc=occurred_at_utc,
            duration_minutes=duration_minutes,
            custom_reason=custom_reason,
            notes=notes,
        )

    return await _run_write(_op, session_factory=session_factory)


async def reclassify_performance_exception(
    exception_id: int,
    *,
    expected_version: int,
    category: PerformanceExceptionCategory | str | None = None,
    is_excused: bool | None = None,
    exclusion_flags: ExceptionExclusionFlags | None = None,
    apply_category_defaults: bool = False,
    custom_reason: Any = _UNSET,
    notes: Any = _UNSET,
    auth_context: AuthContext | None = None,
    session_factory: SessionFactory | None = None,
) -> PerformanceExceptionDTO:
    """Reclassifies an active performance exception under optimistic locking + `'reclassify'` audit."""
    ctx = require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> PerformanceExceptionDTO:
        return await update_performance_exception_in_session(
            db,
            exception_id,
            expected_version=expected_version,
            auth_context=ctx,
            action="reclassify",
            category=category,
            is_excused=is_excused,
            exclusion_flags=exclusion_flags,
            apply_category_defaults=apply_category_defaults,
            custom_reason=custom_reason,
            notes=notes,
        )

    return await _run_write(_op, session_factory=session_factory)


async def soft_delete_performance_exception(
    exception_id: int,
    *,
    expected_version: int,
    notes: str | None = None,
    auth_context: AuthContext | None = None,
    session_factory: SessionFactory | None = None,
) -> PerformanceExceptionDTO:
    """Soft-deletes (`is_active=False`) an exception and appends a `'soft_delete'` audit row."""
    ctx = require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> PerformanceExceptionDTO:
        return await soft_delete_performance_exception_in_session(
            db,
            exception_id,
            expected_version=expected_version,
            auth_context=ctx,
            notes=notes,
        )

    return await _run_write(_op, session_factory=session_factory)


async def get_performance_exception(
    exception_id: int,
    *,
    auth_context: AuthContext | None = None,
    session_factory: SessionFactory | None = None,
) -> PerformanceExceptionDTO | None:
    """Reads a single performance exception by ID (Dispatch Manager only)."""
    ctx = require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> PerformanceExceptionDTO | None:
        return await get_performance_exception_in_session(
            db, exception_id, auth_context=ctx
        )

    return await _run_read(_op, session_factory=session_factory)


async def list_performance_exceptions(
    *,
    driver_key: str | None = None,
    window: DateWindow | None = None,
    include_inactive: bool = False,
    auth_context: AuthContext | None = None,
    session_factory: SessionFactory | None = None,
) -> tuple[PerformanceExceptionDTO, ...]:
    """Lists performance exceptions (Dispatch Manager only)."""
    ctx = require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> tuple[PerformanceExceptionDTO, ...]:
        return await list_performance_exceptions_in_session(
            db,
            auth_context=ctx,
            driver_key=driver_key,
            window=window,
            include_inactive=include_inactive,
        )

    return await _run_read(_op, session_factory=session_factory)


async def get_performance_exception_audit_logs(
    exception_id: int,
    *,
    auth_context: AuthContext | None = None,
    session_factory: SessionFactory | None = None,
) -> tuple[PerformanceExceptionAuditDTO, ...]:
    """Lists the immutable append-only audit trail for `exception_id` (Dispatch Manager only)."""
    ctx = require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> tuple[PerformanceExceptionAuditDTO, ...]:
        return await list_exception_audit_logs_in_session(
            db, exception_id, auth_context=ctx
        )

    return await _run_read(_op, session_factory=session_factory)


async def reclassify_attendance_incident(
    *,
    incident_kind: Literal["callout", "tardiness"],
    is_excused: bool,
    record_id: int | None = None,
    incident_category: str | None = None,
    notes: str | None = None,
    scheduled_start_time: datetime | None = None,
    cancelled_at: datetime | None = None,
    notice_minutes: int | None = None,
    actual_arrival_time: datetime | None = None,
    minutes_late: int | None = None,
    calendar_date: str | None = None,
    driver_name: str | None = None,
    vehicle_id: str | None = None,
    shift_key: str | None = None,
    day_idx: int | None = None,
    day_label: str | None = None,
    week_of: str | None = None,
    vacated_to_open: bool = False,
    expected_is_excused: bool | None = None,
    auth_context: AuthContext | None = None,
    session_factory: SessionFactory | None = None,
) -> VerifiedAttendanceEventDTO:
    """Reclassifies an existing call-out or tardiness incident via its owning service.

    Reuses `src.swap_routes.update_call_out_excused` and
    `src.attendance_service.update_tardiness_excused` inside one outer transaction so
    one incident keeps ONE authoritative ledger source and never spawns a duplicate
    `call_out_records`, `tardiness_records`, or `performance_exceptions` row.

    Translates stale-write `AttendanceConflictError` into `PerformanceConflictError`.
    """
    ctx = require_explicit_manager(auth_context)
    clean_kind = str(incident_kind or "").strip().lower()
    if clean_kind not in ("callout", "tardiness"):
        raise ValueError(
            f"incident_kind must be 'callout' or 'tardiness', got {incident_kind!r}"
        )

    async def _op(db: AsyncSession) -> VerifiedAttendanceEventDTO:
        try:
            if clean_kind == "callout":
                co_resp = await update_call_out_excused(
                    record_id,
                    is_excused=is_excused,
                    incident_category=incident_category,
                    notes=notes,
                    scheduled_start_time=scheduled_start_time,
                    cancelled_at=cancelled_at,
                    notice_minutes=notice_minutes,
                    calendar_date=calendar_date,
                    driver_name=driver_name,
                    vehicle_id=vehicle_id,
                    shift=shift_key,
                    day_idx=day_idx,
                    day_label=day_label,
                    week_of=week_of,
                    vacated_to_open=vacated_to_open,
                    expected_is_excused=expected_is_excused,
                    session=db,
                    auth_context=ctx,
                )
                return VerifiedAttendanceEventDTO(
                    event_kind="callout",
                    driver_identity=CanonicalDriverIdentity.for_scheduler(
                        co_resp.driver
                    ),
                    shift_date=date.fromisoformat(co_resp.calendarDate[:10]),
                    is_excused=bool(co_resp.isExcused),
                    incident_category=str(
                        co_resp.incidentCategory
                        or (
                            "excused_other"
                            if co_resp.isExcused
                            else "unexcused_callout"
                        )
                    ),
                    record_id=int(co_resp.id),
                    scheduled_vehicle_id=co_resp.vehicle,
                    scheduled_shift_key=co_resp.shift,
                    scheduled_start_utc=co_resp.scheduledStartTime,
                    cancelled_at_utc=co_resp.cancelledAt,
                    notice_minutes=co_resp.noticeMinutes,
                    notes=co_resp.notes or None,
                )

            td_dict = await update_tardiness_excused(
                record_id,
                is_excused=is_excused,
                incident_category=incident_category,
                notes=notes,
                scheduled_start_time=scheduled_start_time,
                actual_arrival_time=actual_arrival_time,
                minutes_late=minutes_late,
                calendar_date_iso=calendar_date,
                driver_name=driver_name,
                vehicle_id=vehicle_id,
                shift_key=shift_key,
                expected_is_excused=expected_is_excused,
                session=db,
                auth_context=ctx,
            )
            return VerifiedAttendanceEventDTO(
                event_kind="tardiness",
                driver_identity=CanonicalDriverIdentity.for_scheduler(
                    str(td_dict["driver"])
                ),
                shift_date=date.fromisoformat(str(td_dict["calendarDate"])[:10]),
                is_excused=bool(td_dict["isExcused"]),
                incident_category=str(td_dict["incidentCategory"]),
                record_id=int(td_dict["id"]),
                scheduled_vehicle_id=str(td_dict["vehicle"]),
                scheduled_shift_key=str(td_dict["shift"]),
                scheduled_start_utc=td_dict.get("scheduledStartTime"),
                actual_arrival_utc=td_dict.get("actualArrivalTime"),
                minutes_late=td_dict.get("minutesLate"),
                notes=str(td_dict.get("notes") or "") or None,
            )
        except AttendanceConflictError as exc:
            raise PerformanceConflictError(str(exc)) from exc
        except LookupError as exc:
            raise PerformanceNotFoundError(str(exc)) from exc

    return await _run_write(_op, session_factory=session_factory)


__all__ = [
    "PerformanceConflictError",
    "PerformanceImmutableError",
    "PerformanceNotFoundError",
    "SessionFactory",
    "create_performance_exception",
    "get_performance_exception",
    "get_performance_exception_audit_logs",
    "list_performance_exceptions",
    "reclassify_attendance_incident",
    "reclassify_performance_exception",
    "soft_delete_performance_exception",
    "update_performance_exception",
]
