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
from dataclasses import replace
from datetime import UTC, date, datetime
from typing import Any, Literal, TypeVar

from sqlalchemy.ext.asyncio import AsyncSession

from src.attendance_service import update_tardiness_excused
from src.auth import AuthContext, require_explicit_manager
from src.database import (
    AsyncSessionLocal,
    init_db,
)
from src.models import (
    DRIVER_NAME_ALIASES,
    _extract_called_out_driver,
    _is_called_out_cell,
    get_hub_today,
    normalize_driver_name,
)
from src.performance_engine import (
    DailyTrendPointDTO,
    build_driver_scorecard,
    build_hub_overview,
    classify_driver_shift_type,
    compute_daily_trend_points,
)
from src.performance_models import (
    CanonicalDriverIdentity,
    CoachingStatus,
    DateWindow,
    DriverCoachingRecordDTO,
    DriverScorecardProjection,
    EmployeePrintScorecardDTO,
    ExceptionExclusionFlags,
    HubOverviewProjection,
    PerformanceExceptionAuditDTO,
    PerformanceExceptionCategory,
    PerformanceExceptionDTO,
    PerformancePolicyConfig,
    PerformanceReviewSnapshotDTO,
    VerifiedAttendanceEventDTO,
)
from src.performance_store import (
    _UNSET,
    PerformanceConflictError,
    PerformanceDataBundle,
    PerformanceImmutableError,
    PerformanceNotFoundError,
    SamsaraImportBatchSummaryDTO,
    UnifiedIncidentRecordDTO,
    coerce_driver_identity,
    create_coaching_record_in_session,
    create_performance_exception_in_session,
    create_review_snapshot_in_session,
    get_coaching_record_in_session,
    get_performance_exception_in_session,
    get_review_snapshot_in_session,
    is_non_human_driver_identifier,
    list_coaching_records_in_session,
    list_exception_audit_logs_in_session,
    list_import_batches_in_session,
    list_performance_exceptions_in_session,
    list_review_snapshots_in_session,
    list_unified_incidents_in_session,
    load_all_historical_driver_identifiers_in_session,
    load_performance_data_bundle_in_session,
    soft_delete_performance_exception_in_session,
    update_coaching_record_in_session,
    update_performance_exception_in_session,
)
from src.schedule_ledger_store import acquire_d008_system_lock
from src.scorecard_export import (
    DEFAULT_REVIEWER_LABEL,
    EmployeePrintDocument,
    build_employee_print_dto,
    build_employee_print_filename,
    render_employee_print_html_bytes,
)
from src.swap_routes import AttendanceConflictError, update_call_out_excused

logger = logging.getLogger(__name__)

_T = TypeVar("_T")
SessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]


# ==============================================================================
# 1. TRANSACTION & D-008 LOCK ORDERING HELPERS
# ==============================================================================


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
                await acquire_d008_system_lock(db)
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
    today: date | None = None,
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
            today=today,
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
    today: date | None = None,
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
            today=today,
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
    today: date | None = None,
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
            today=today,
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


# ==============================================================================
# 3. SINGLE MANAGER READ MODEL (TASK 17)
# ==============================================================================


def _project_driver_scorecard_from_bundle(
    bundle: PerformanceDataBundle,
    driver_identity_or_key: CanonicalDriverIdentity | str,
) -> DriverScorecardProjection:
    """Projects one `DriverScorecardProjection` directly from a loaded `PerformanceDataBundle`."""
    archived_labels = {
        arch_id: (dto.display_label, dto.external_samsara_id)
        for arch_id, dto in bundle.archived_drivers.items()
    }
    scheduler_display_names = {name.lower(): name for name in bundle.roster_shift_types}
    identity = coerce_driver_identity(
        driver_identity_or_key,
        archived_labels=archived_labels,
        scheduler_display_names=scheduler_display_names,
    )
    driver_key = identity.canonical_key
    is_active_roster = driver_key in bundle.active_driver_keys

    driver_coaching = tuple(
        c
        for c in bundle.coaching_records
        if c.driver_identity.canonical_key == driver_key
    )
    driver_reviews = tuple(
        r
        for r in bundle.review_snapshots
        if r.driver_identity.canonical_key == driver_key
    )

    return build_driver_scorecard(
        identity,
        window=bundle.window,
        shifts=bundle.current_shifts,
        exceptions=bundle.current_exceptions,
        attendance_events=bundle.attendance_events,
        swap_cancellations=bundle.swap_cancellations,
        total_scheduled_shifts=bundle.scheduled_counts_by_driver.get(driver_key, 0),
        driver_summary=bundle.current_driver_summaries.get(driver_key),
        previous_shifts=bundle.previous_shifts,
        previous_exceptions=bundle.previous_exceptions,
        previous_driver_summary=bundle.previous_driver_summaries.get(driver_key),
        roster_shift_types=bundle.roster_shift_types,
        is_active_roster=is_active_roster,
        policy=bundle.policy,
        as_of_date=bundle.as_of_date,
        coaching_records=driver_coaching,
        review_snapshots=driver_reviews,
        include_approx_vs_total_drive=True,
    )


async def load_hub_overview(
    *,
    window: DateWindow,
    shift_type_filter: str | None = None,
    as_of_date: date | None = None,
    auth_context: AuthContext | None = None,
    session_factory: SessionFactory | None = None,
) -> HubOverviewProjection:
    """Loads the Manager-only Hub Overview projection in bounded SQL queries (`seed_defaults=False`)."""
    ctx = require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> HubOverviewProjection:
        bundle = await load_performance_data_bundle_in_session(
            db,
            window=window,
            auth_context=ctx,
            as_of_date=as_of_date,
            include_previous_window=True,
            include_coaching_and_reviews=False,
            include_swap_cancellations=False,
            seed_defaults=False,
        )
        return build_hub_overview(
            window=bundle.window,
            shifts=bundle.current_shifts,
            exceptions=bundle.current_exceptions,
            attendance_events=bundle.attendance_events,
            scheduled_counts_by_driver=bundle.scheduled_counts_by_driver,
            driver_summaries_by_key=bundle.current_driver_summaries,
            previous_shifts=bundle.previous_shifts,
            previous_exceptions=bundle.previous_exceptions,
            roster_shift_types=bundle.roster_shift_types,
            active_driver_keys=bundle.active_driver_keys,
            shift_type_filter=shift_type_filter,
            policy=bundle.policy,
            as_of_date=bundle.as_of_date,
        )

    return await _run_read(_op, session_factory=session_factory)


async def load_driver_scorecard(
    driver_identity_or_key: CanonicalDriverIdentity | str,
    *,
    window: DateWindow,
    as_of_date: date | None = None,
    auth_context: AuthContext | None = None,
    session_factory: SessionFactory | None = None,
) -> DriverScorecardProjection:
    """Loads one driver's full Manager-only scorecard projection in bounded SQL queries."""
    ctx = require_explicit_manager(auth_context)
    target_driver_key = coerce_driver_identity(driver_identity_or_key).canonical_key

    async def _op(db: AsyncSession) -> DriverScorecardProjection:
        bundle = await load_performance_data_bundle_in_session(
            db,
            window=window,
            auth_context=ctx,
            as_of_date=as_of_date,
            include_previous_window=True,
            include_coaching_and_reviews=True,
            include_swap_cancellations=True,
            swap_cancellation_driver_key=target_driver_key,
            coaching_and_review_driver_key=target_driver_key,
            seed_defaults=False,
        )
        return _project_driver_scorecard_from_bundle(bundle, driver_identity_or_key)

    return await _run_read(_op, session_factory=session_factory)


async def list_unified_incidents_and_exceptions(
    *,
    window: DateWindow | None = None,
    driver_key: str | None = None,
    include_inactive: bool = False,
    auth_context: AuthContext | None = None,
    session_factory: SessionFactory | None = None,
) -> tuple[UnifiedIncidentRecordDTO, ...]:
    """Lists call-outs, tardies, and manual performance exceptions in one unified read model."""
    ctx = require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> tuple[UnifiedIncidentRecordDTO, ...]:
        return await list_unified_incidents_in_session(
            db,
            auth_context=ctx,
            window=window,
            driver_key=driver_key,
            include_inactive=include_inactive,
        )

    return await _run_read(_op, session_factory=session_factory)


async def list_import_batches(
    *,
    status: str | None = None,
    limit: int = 50,
    auth_context: AuthContext | None = None,
    session_factory: SessionFactory | None = None,
) -> tuple[SamsaraImportBatchSummaryDTO, ...]:
    """Lists sanitized Samsara import batch history (Dispatch Manager only)."""
    ctx = require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> tuple[SamsaraImportBatchSummaryDTO, ...]:
        return await list_import_batches_in_session(
            db,
            auth_context=ctx,
            status=status,
            limit=limit,
        )

    return await _run_read(_op, session_factory=session_factory)


async def load_daily_trend_points(
    *,
    window: DateWindow,
    driver_key: str | None = None,
    shift_type_filter: str | None = None,
    as_of_date: date | None = None,
    auth_context: AuthContext | None = None,
    session_factory: SessionFactory | None = None,
) -> tuple[DailyTrendPointDTO, ...]:
    """Loads weighted daily trend points for the hub or a filtered driver/shift subset."""
    ctx = require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> tuple[DailyTrendPointDTO, ...]:
        bundle = await load_performance_data_bundle_in_session(
            db,
            window=window,
            auth_context=ctx,
            as_of_date=as_of_date,
            include_previous_window=False,
            include_coaching_and_reviews=False,
            include_swap_cancellations=False,
            seed_defaults=False,
        )
        shifts = bundle.current_shifts
        if driver_key is not None and driver_key.strip():
            target_key = driver_key.strip()
            shifts = tuple(
                s for s in shifts if s.driver_identity.canonical_key == target_key
            )
        if shift_type_filter is not None:
            shifts_by_key: dict[str, list[Any]] = {}
            for s in shifts:
                shifts_by_key.setdefault(s.driver_identity.canonical_key, []).append(s)
            allowed_keys = {
                k
                for k, drv_shifts in shifts_by_key.items()
                if classify_driver_shift_type(
                    drv_shifts[0].driver_identity,
                    drv_shifts,
                    roster_shift_types=bundle.roster_shift_types,
                    policy=bundle.policy,
                )
                == shift_type_filter
            }
            shifts = tuple(
                s for s in shifts if s.driver_identity.canonical_key in allowed_keys
            )
        return compute_daily_trend_points(shifts, bundle.window, policy=bundle.policy)

    return await _run_read(_op, session_factory=session_factory)


# ==============================================================================
# 4. COACHING RECORDS & IMMUTABLE FROZEN PERFORMANCE REVIEWS (TASK 18)
# ==============================================================================


def _serialize_scorecard_for_review_snapshot(
    scorecard: DriverScorecardProjection,
    policy: PerformancePolicyConfig,
) -> tuple[dict[str, Any], dict[str, Any], tuple[int, ...]]:
    """Freezes point-in-time scorecard KPIs, eligibility, policy, and batch provenance."""
    prod = scorecard.productivity
    att = scorecard.attendance
    safety = scorecard.safety
    cov = scorecard.coverage

    kpi_payload: dict[str, Any] = {
        "driver_key": scorecard.driver_identity.canonical_key,
        "driver_label": scorecard.driver_identity.display_label,
        "shift_type": scorecard.shift_type,
        "is_active_roster": scorecard.is_active_roster,
        "window_start": scorecard.window.start_date.isoformat(),
        "window_end": scorecard.window.end_date.isoformat(),
        "policy": {
            "driving_target_minutes": policy.driving_target_minutes,
            "min_performance_shifts": policy.min_performance_shifts,
            "short_shift_display_minutes": policy.short_shift_display_minutes,
            "morning_shift_start_time": policy.morning_shift_start_time.isoformat(),
            "afternoon_shift_start_time": policy.afternoon_shift_start_time.isoformat(),
            "shift_midpoint_cutoff_time": policy.shift_midpoint_cutoff_time.isoformat(),
            "use_scorecard_ranking_inputs": policy.use_scorecard_ranking_inputs,
        },
        "productivity": {
            "total_shifts": prod.total_shifts,
            "raw_total_driving_seconds": prod.raw_total_driving_seconds,
            "raw_avg_driving_seconds": prod.raw_avg_driving_seconds,
            "adjusted_eligible_drive_n": prod.adjusted_eligible_drive_n,
            "adjusted_total_driving_seconds": prod.adjusted_total_driving_seconds,
            "adjusted_avg_driving_seconds": prod.adjusted_avg_driving_seconds,
            "credited_avg_driving_seconds": prod.credited_avg_driving_seconds,
            "credited_drive_score_pct": prod.credited_drive_score_pct,
            "duty_eligible_n": prod.duty_eligible_n,
            "duty_incomplete_n": prod.duty_incomplete_n,
            "total_on_duty_seconds": prod.total_on_duty_seconds,
            "avg_on_duty_seconds": prod.avg_on_duty_seconds,
            "break_n": prod.break_n,
            "total_break_seconds": prod.total_break_seconds,
            "avg_break_seconds": prod.avg_break_seconds,
            "shifts_gte_6h": prod.shifts_gte_6h,
            "shifts_gte_target": prod.shifts_gte_target,
            "shifts_gte_6h30_fixed": prod.shifts_gte_6h30_fixed,
            "shifts_gte_7h": prod.shifts_gte_7h,
            "shifts_lt_6h": prod.shifts_lt_6h,
            "shifts_lt_4h": prod.shifts_lt_4h,
            "shifts_lt_short_threshold": prod.shifts_lt_short_threshold,
            "driving_target_minutes": prod.driving_target_minutes,
            "short_shift_threshold_minutes": prod.short_shift_threshold_minutes,
            "raw_target_attainment_pct": prod.raw_target_attainment_pct,
            "adjusted_target_attainment_pct": prod.adjusted_target_attainment_pct,
            "adjusted_target_eligible_n": prod.adjusted_target_eligible_n,
            "raw_short_shift_rate_pct": prod.raw_short_shift_rate_pct,
            "adjusted_short_shift_rate_pct": prod.adjusted_short_shift_rate_pct,
            "adjusted_short_eligible_n": prod.adjusted_short_eligible_n,
            "departure_delay_qualifying_n": prod.departure_delay.qualifying_n,
            "departure_delay_avg_minutes": prod.departure_delay.avg_delay_minutes,
            "applied_exception_reasons": list(prod.applied_exception_reasons),
        },
        "attendance": {
            "total_scheduled_shifts": att.total_scheduled_shifts,
            "effective_scheduled_shifts": att.effective_scheduled_shifts,
            "unexcused_absences": att.unexcused_absences,
            "excused_absences": att.excused_absences,
            "unexcused_tardies": att.unexcused_tardies,
            "excused_tardies": att.excused_tardies,
            "verified_worked_opportunities": att.verified_worked_opportunities,
            "on_time_pct": att.on_time_pct,
            "attendance_reliability_pct": att.attendance_reliability_pct,
            "total_minutes_late": att.total_minutes_late,
            "known_tardy_minutes_n": att.known_tardy_minutes_n,
            "avg_minutes_late": att.avg_minutes_late,
            "cancellation_count": att.cancellation_count,
            "applied_exception_reasons": list(att.applied_exception_reasons),
        },
        "safety": {
            "total_speeding_seconds": safety.total_speeding_seconds,
            "total_speed_tracked_seconds": safety.total_speed_tracked_seconds,
            "pooled_speeding_pct": safety.pooled_speeding_pct,
            "provenance": safety.provenance.value,
            "eligible_n": safety.eligible_n,
            "source_batch_id": safety.source_batch_id,
            "bridge_precision": safety.bridge_precision,
            "approx_vs_total_drive_pct": safety.approx_vs_total_drive_pct,
        },
        "coverage": {
            "latest_shift_date": (
                cov.latest_shift_date.isoformat()
                if cov.latest_shift_date is not None
                else None
            ),
            "days_with_data": cov.days_with_data,
            "total_shifts": cov.total_shifts,
            "complete_duty_shifts": cov.complete_duty_shifts,
            "incomplete_duty_shifts": cov.incomplete_duty_shifts,
            "speed_tracked_shifts": cov.speed_tracked_shifts,
            "is_stale": cov.is_stale,
            "is_incomplete": cov.is_incomplete,
            "warning_messages": list(cov.warning_messages),
        },
        "period_deltas": [
            {
                "metric_key": d.metric_key,
                "current_value": d.current_value,
                "previous_value": d.previous_value,
                "delta_value": d.delta_value,
                "unit": d.unit,
            }
            for d in scorecard.period_deltas
        ],
    }

    eligibility_payload: dict[str, Any] = {
        m.metric_key: {
            "raw_value": m.raw_value,
            "adjusted_value": m.adjusted_value,
            "credited_value": m.credited_value,
            "eligible_n": m.eligible_n,
            "raw_n": m.raw_n,
            "is_eligible": m.is_eligible,
            "provenance": m.provenance,
            "skipped_reason": (
                m.skipped_reason.value if m.skipped_reason is not None else None
            ),
            "source_batch_id": m.source_batch_id,
            "applied_exception_reasons": list(m.applied_exception_reasons),
        }
        for m in scorecard.metrics
    }

    batch_ids: set[int] = set()
    for shift in scorecard.shifts:
        if shift.source_import_batch_id is not None:
            batch_ids.add(int(shift.source_import_batch_id))
        if shift.last_updated_batch_id is not None:
            batch_ids.add(int(shift.last_updated_batch_id))
    if safety.source_batch_id is not None:
        batch_ids.add(int(safety.source_batch_id))

    return (kpi_payload, eligibility_payload, tuple(sorted(batch_ids)))


async def create_coaching_record(
    *,
    driver_identity: CanonicalDriverIdentity | str,
    coaching_date: date,
    agreed_objectives: str,
    manager_notes: str = "",
    follow_up_date: date | None = None,
    status: CoachingStatus | str = CoachingStatus.OPEN,
    attach_review_window: DateWindow | None = None,
    as_of_date: date | None = None,
    auth_context: AuthContext | None = None,
    session_factory: SessionFactory | None = None,
) -> tuple[DriverCoachingRecordDTO, PerformanceReviewSnapshotDTO | None]:
    """Creates a Manager-only coaching record and optional attached frozen review atomically.

    When `attach_review_window` is provided, both the `driver_coaching_records` row and
    the frozen `performance_review_snapshots` row (projected from the exact same
    `load_driver_scorecard` data cut) are written in ONE atomic transaction; if the
    review snapshot insert fails, the coaching record rolls back cleanly.
    """
    ctx = require_explicit_manager(auth_context)

    async def _op(
        db: AsyncSession,
    ) -> tuple[DriverCoachingRecordDTO, PerformanceReviewSnapshotDTO | None]:
        coaching_dto = await create_coaching_record_in_session(
            db,
            driver_identity=driver_identity,
            coaching_date=coaching_date,
            agreed_objectives=agreed_objectives,
            manager_notes=manager_notes,
            follow_up_date=follow_up_date,
            status=status,
            auth_context=ctx,
        )
        if attach_review_window is None:
            return (coaching_dto, None)

        effective_as_of = as_of_date if as_of_date is not None else get_hub_today()
        bundle = await load_performance_data_bundle_in_session(
            db,
            window=attach_review_window,
            auth_context=ctx,
            as_of_date=effective_as_of,
            include_previous_window=True,
            include_coaching_and_reviews=False,
            include_swap_cancellations=True,
            swap_cancellation_driver_key=coaching_dto.driver_identity.canonical_key,
            coaching_and_review_driver_key=coaching_dto.driver_identity.canonical_key,
            seed_defaults=False,
        )
        scorecard = _project_driver_scorecard_from_bundle(
            bundle, coaching_dto.driver_identity
        )
        kpi_payload, elig_payload, source_batches = (
            _serialize_scorecard_for_review_snapshot(scorecard, bundle.policy)
        )
        snapshot_dto = await create_review_snapshot_in_session(
            db,
            driver_identity=scorecard.driver_identity,
            as_of_date=effective_as_of,
            window=attach_review_window,
            kpi_payload=kpi_payload,
            eligibility_payload=elig_payload,
            source_batch_ids=source_batches,
            coaching_record_id=coaching_dto.coaching_id,
            as_of_utc=datetime.now(UTC),
            auth_context=ctx,
        )
        linked_coaching = replace(
            coaching_dto, attached_review_snapshot_id=snapshot_dto.snapshot_id
        )
        return (linked_coaching, snapshot_dto)

    return await _run_write(_op, session_factory=session_factory)


async def update_coaching_record(
    coaching_id: int,
    *,
    expected_version: int,
    coaching_date: date | None = None,
    agreed_objectives: str | None = None,
    manager_notes: Any = _UNSET,
    follow_up_date: Any = _UNSET,
    status: CoachingStatus | str | None = None,
    auth_context: AuthContext | None = None,
    session_factory: SessionFactory | None = None,
) -> DriverCoachingRecordDTO:
    """Updates an existing Manager-only coaching record under optimistic version locking."""
    ctx = require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> DriverCoachingRecordDTO:
        return await update_coaching_record_in_session(
            db,
            coaching_id,
            expected_version=expected_version,
            coaching_date=coaching_date,
            agreed_objectives=agreed_objectives,
            manager_notes=manager_notes,
            follow_up_date=follow_up_date,
            status=status,
            auth_context=ctx,
        )

    return await _run_write(_op, session_factory=session_factory)


async def get_coaching_record(
    coaching_id: int,
    *,
    auth_context: AuthContext | None = None,
    session_factory: SessionFactory | None = None,
) -> DriverCoachingRecordDTO | None:
    """Reads a single Manager-only coaching record by ID."""
    ctx = require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> DriverCoachingRecordDTO | None:
        return await get_coaching_record_in_session(db, coaching_id, auth_context=ctx)

    return await _run_read(_op, session_factory=session_factory)


async def list_coaching_records(
    *,
    driver_key: str | None = None,
    auth_context: AuthContext | None = None,
    session_factory: SessionFactory | None = None,
) -> tuple[DriverCoachingRecordDTO, ...]:
    """Lists Manager-only coaching records newest-first."""
    ctx = require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> tuple[DriverCoachingRecordDTO, ...]:
        return await list_coaching_records_in_session(
            db, auth_context=ctx, driver_key=driver_key
        )

    return await _run_read(_op, session_factory=session_factory)


async def save_performance_review_snapshot(
    driver_identity_or_key: CanonicalDriverIdentity | str,
    *,
    window: DateWindow,
    as_of_date: date | None = None,
    coaching_record_id: int | None = None,
    auth_context: AuthContext | None = None,
    session_factory: SessionFactory | None = None,
) -> PerformanceReviewSnapshotDTO:
    """Standalone 1-click frozen review snapshot using the exact `load_driver_scorecard` cut.

    Persisted review snapshots are strictly immutable: no update/overwrite endpoint exists.
    """
    ctx = require_explicit_manager(auth_context)
    target_driver_key = coerce_driver_identity(driver_identity_or_key).canonical_key

    async def _op(db: AsyncSession) -> PerformanceReviewSnapshotDTO:
        effective_as_of = as_of_date if as_of_date is not None else get_hub_today()
        bundle = await load_performance_data_bundle_in_session(
            db,
            window=window,
            auth_context=ctx,
            as_of_date=effective_as_of,
            include_previous_window=True,
            include_coaching_and_reviews=False,
            include_swap_cancellations=True,
            swap_cancellation_driver_key=target_driver_key,
            coaching_and_review_driver_key=target_driver_key,
            seed_defaults=False,
        )
        scorecard = _project_driver_scorecard_from_bundle(
            bundle, driver_identity_or_key
        )
        kpi_payload, elig_payload, source_batches = (
            _serialize_scorecard_for_review_snapshot(scorecard, bundle.policy)
        )
        return await create_review_snapshot_in_session(
            db,
            driver_identity=scorecard.driver_identity,
            as_of_date=effective_as_of,
            window=window,
            kpi_payload=kpi_payload,
            eligibility_payload=elig_payload,
            source_batch_ids=source_batches,
            coaching_record_id=coaching_record_id,
            as_of_utc=datetime.now(UTC),
            auth_context=ctx,
        )

    return await _run_write(_op, session_factory=session_factory)


async def get_performance_review_snapshot(
    snapshot_id: int,
    *,
    auth_context: AuthContext | None = None,
    session_factory: SessionFactory | None = None,
) -> PerformanceReviewSnapshotDTO | None:
    """Reads a single frozen historical `PerformanceReviewSnapshotDTO` by ID."""
    ctx = require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> PerformanceReviewSnapshotDTO | None:
        return await get_review_snapshot_in_session(db, snapshot_id, auth_context=ctx)

    return await _run_read(_op, session_factory=session_factory)


async def list_performance_review_snapshots(
    *,
    driver_key: str | None = None,
    auth_context: AuthContext | None = None,
    session_factory: SessionFactory | None = None,
) -> tuple[PerformanceReviewSnapshotDTO, ...]:
    """Lists frozen historical `PerformanceReviewSnapshotDTO` rows newest-first."""
    ctx = require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> tuple[PerformanceReviewSnapshotDTO, ...]:
        return await list_review_snapshots_in_session(
            db, auth_context=ctx, driver_key=driver_key
        )

    return await _run_read(_op, session_factory=session_factory)


# ==============================================================================
# 5. EMPLOYEE-FACING PRINTABLE 1-ON-1 PROJECTION (TASK 19 / ROW 19a)
# ==============================================================================


def _collect_other_employee_identifiers(
    bundle: PerformanceDataBundle,
    *,
    selected_key: str,
    extra_historical_identifiers: tuple[str, ...] = (),
) -> tuple[str, ...]:
    """Collects all known names, aliases, canonical keys, and IDs of OTHER employees."""
    tokens: set[str] = set()

    def _add(value: str | None) -> None:
        if isinstance(value, str):
            cleaned = value.strip()
            if cleaned and not is_non_human_driver_identifier(cleaned):
                tokens.add(cleaned)

    def _add_canonical_key(key: str) -> None:
        clean_key = key.strip()
        if not clean_key or clean_key == selected_key:
            return
        _add(clean_key)
        if clean_key.startswith("scheduler:"):
            suffix = clean_key[len("scheduler:") :].strip()
            _add(suffix)

    # 1. Other active roster drivers and canonical keys.
    other_names_lower: set[str] = set()
    for driver_name in bundle.roster_shift_types:
        sched_key = f"scheduler:{driver_name.lower()}"
        if sched_key != selected_key:
            _add(driver_name)
            _add(sched_key)
            other_names_lower.add(driver_name.lower())

    # 2. Other archived performance-only drivers and canonical keys.
    for arch_id, arch in bundle.archived_drivers.items():
        arch_key = f"archived:{arch_id}"
        if arch_key != selected_key:
            _add(arch_key)
            _add(arch.display_label)
            _add(arch.normalized_label)
            _add(arch.external_samsara_id)

    # 3. Saved Samsara driver mappings targeting other employees.
    for mapping in bundle.mappings:
        if mapping.scheduler_driver_name:
            mapped_key = f"scheduler:{mapping.scheduler_driver_name.lower()}"
        elif mapping.archived_driver_id is not None:
            mapped_key = f"archived:{mapping.archived_driver_id}"
        else:
            mapped_key = ""
        if mapped_key != selected_key:
            _add(mapped_key)
            _add(mapping.source_label)
            _add(mapping.scheduler_driver_name)
            _add(mapping.samsara_driver_id)
            if mapping.scheduler_driver_name:
                other_names_lower.add(mapping.scheduler_driver_name.lower())

    # 4. Other drivers present in shifts, exceptions, schedule slots, attendance, or summaries.
    for shift in bundle.current_shifts:
        if shift.driver_identity.canonical_key != selected_key:
            _add_canonical_key(shift.driver_identity.canonical_key)
            _add(shift.driver_identity.display_label)
            _add(shift.driver_identity.scheduler_driver_name)
            _add(shift.driver_identity.external_samsara_id)
            other_names_lower.add(shift.driver_identity.display_label.lower())
    for exc in bundle.current_exceptions:
        if exc.driver_identity.canonical_key != selected_key:
            _add_canonical_key(exc.driver_identity.canonical_key)
            _add(exc.driver_identity.display_label)
            _add(exc.driver_identity.scheduler_driver_name)
            _add(exc.driver_identity.external_samsara_id)
            other_names_lower.add(exc.driver_identity.display_label.lower())
    for sched_key in bundle.scheduled_counts_by_driver:
        if sched_key != selected_key:
            _add_canonical_key(sched_key)
            if sched_key.startswith("scheduler:"):
                other_names_lower.add(sched_key[len("scheduler:") :].strip().lower())
    for event in bundle.attendance_events:
        if event.driver_identity.canonical_key != selected_key:
            _add_canonical_key(event.driver_identity.canonical_key)
            _add(event.driver_identity.display_label)
            other_names_lower.add(event.driver_identity.display_label.lower())
    for summary in bundle.current_driver_summaries.values():
        if (
            summary.resolved_identity is None
            or summary.resolved_identity.canonical_key != selected_key
        ):
            if summary.resolved_identity is not None:
                _add_canonical_key(summary.resolved_identity.canonical_key)
            _add(summary.source_driver_name)
            _add(summary.external_samsara_id)
            other_names_lower.add(summary.source_driver_name.lower())

    # 4b. Off-window historical driver names/keys across all driver-bearing tables (`D-014i`).
    for raw_ident in extra_historical_identifiers:
        cleaned = raw_ident.strip()
        if not cleaned:
            continue
        if _is_called_out_cell(cleaned):
            cleaned = _extract_called_out_driver(cleaned).strip()
            if not cleaned:
                continue
        if is_non_human_driver_identifier(cleaned):
            continue
        low = cleaned.lower()
        if low.startswith(("scheduler:", "archived:")):
            if low != selected_key:
                _add_canonical_key(low)
                if low.startswith("scheduler:"):
                    suffix = low[len("scheduler:") :].strip()
                    if suffix:
                        other_names_lower.add(suffix)
        else:
            norm_name = normalize_driver_name(cleaned).strip()
            if not norm_name or is_non_human_driver_identifier(norm_name):
                continue
            sched_key = f"scheduler:{norm_name.lower()}"
            if sched_key != selected_key:
                _add(cleaned)
                _add(norm_name)
                _add(sched_key)
                other_names_lower.add(norm_name.lower())

    # 5. Known aliases for any other referenced driver (active, archived, or historical).
    for alias, canonical_name in DRIVER_NAME_ALIASES.items():
        if (
            f"scheduler:{canonical_name.lower()}" != selected_key
            and canonical_name.lower() in other_names_lower
        ):
            _add(alias)

    return tuple(sorted(tokens))


async def build_employee_print_projection(
    driver_identity_or_key: CanonicalDriverIdentity | str,
    *,
    window: DateWindow,
    as_of_date: date | None = None,
    review_date: date | None = None,
    reviewer_label: str = DEFAULT_REVIEWER_LABEL,
    include_employee_signature_line: bool = True,
    include_manager_signature_line: bool = True,
    auth_context: AuthContext | None = None,
    session_factory: SessionFactory | None = None,
) -> EmployeePrintScorecardDTO:
    """Builds the Manager-only, redacted `EmployeePrintScorecardDTO` for one employee.

    Enforces `require_explicit_manager(auth_context)` BEFORE any SQL, loads the
    selected employee's scorecard, anonymized hub averages, and other employees'
    identifiers in one read-only session via `load_performance_data_bundle_in_session`,
    and returns ONLY the allowlisted `EmployeePrintScorecardDTO`.
    """
    ctx = require_explicit_manager(auth_context)
    target_driver_key = coerce_driver_identity(driver_identity_or_key).canonical_key

    async def _op(db: AsyncSession) -> EmployeePrintScorecardDTO:
        effective_as_of = as_of_date if as_of_date is not None else get_hub_today()
        bundle = await load_performance_data_bundle_in_session(
            db,
            window=window,
            auth_context=ctx,
            as_of_date=effective_as_of,
            include_previous_window=False,
            include_coaching_and_reviews=True,
            include_swap_cancellations=False,
            coaching_and_review_driver_key=target_driver_key,
            seed_defaults=False,
        )
        scorecard = _project_driver_scorecard_from_bundle(
            bundle, driver_identity_or_key
        )
        hub_overview = build_hub_overview(
            window=bundle.window,
            shifts=bundle.current_shifts,
            exceptions=bundle.current_exceptions,
            attendance_events=bundle.attendance_events,
            scheduled_counts_by_driver=bundle.scheduled_counts_by_driver,
            driver_summaries_by_key=bundle.current_driver_summaries,
            previous_shifts=(),
            previous_exceptions=(),
            roster_shift_types=bundle.roster_shift_types,
            active_driver_keys=bundle.active_driver_keys,
            shift_type_filter=None,
            policy=bundle.policy,
            as_of_date=bundle.as_of_date,
        )
        historical_identifiers = (
            await load_all_historical_driver_identifiers_in_session(
                db, auth_context=ctx
            )
        )
        other_identifiers = _collect_other_employee_identifiers(
            bundle,
            selected_key=scorecard.driver_identity.canonical_key,
            extra_historical_identifiers=historical_identifiers,
        )
        effective_review_date = (
            review_date if review_date is not None else effective_as_of
        )
        return build_employee_print_dto(
            scorecard,
            hub_overview=hub_overview,
            other_employee_identifiers=other_identifiers,
            review_date=effective_review_date,
            reviewer_label=reviewer_label,
            include_employee_signature_line=include_employee_signature_line,
            include_manager_signature_line=include_manager_signature_line,
        )

    return await _run_read(_op, session_factory=session_factory)


async def export_employee_print_document(
    driver_identity_or_key: CanonicalDriverIdentity | str,
    *,
    window: DateWindow,
    as_of_date: date | None = None,
    review_date: date | None = None,
    reviewer_label: str = DEFAULT_REVIEWER_LABEL,
    include_employee_signature_line: bool = True,
    include_manager_signature_line: bool = True,
    auth_context: AuthContext | None = None,
    session_factory: SessionFactory | None = None,
) -> EmployeePrintDocument:
    """Builds the Manager-only self-contained HTML print document (preview & download).

    Reuses `build_employee_print_projection(...)` so explicit manager authorization is
    enforced before any SQL and both preview and download receive identical UTF-8 bytes.
    """
    dto = await build_employee_print_projection(
        driver_identity_or_key,
        window=window,
        as_of_date=as_of_date,
        review_date=review_date,
        reviewer_label=reviewer_label,
        include_employee_signature_line=include_employee_signature_line,
        include_manager_signature_line=include_manager_signature_line,
        auth_context=auth_context,
        session_factory=session_factory,
    )
    return EmployeePrintDocument(
        dto=dto,
        html_bytes=render_employee_print_html_bytes(dto),
        filename=build_employee_print_filename(dto),
    )


__all__ = [
    "DailyTrendPointDTO",
    "EmployeePrintDocument",
    "PerformanceConflictError",
    "PerformanceImmutableError",
    "PerformanceNotFoundError",
    "SamsaraImportBatchSummaryDTO",
    "SessionFactory",
    "UnifiedIncidentRecordDTO",
    "build_employee_print_projection",
    "create_coaching_record",
    "create_performance_exception",
    "export_employee_print_document",
    "get_coaching_record",
    "get_performance_exception",
    "get_performance_exception_audit_logs",
    "get_performance_review_snapshot",
    "list_coaching_records",
    "list_import_batches",
    "list_performance_exceptions",
    "list_performance_review_snapshots",
    "list_unified_incidents_and_exceptions",
    "load_daily_trend_points",
    "load_driver_scorecard",
    "load_hub_overview",
    "reclassify_attendance_incident",
    "reclassify_performance_exception",
    "save_performance_review_snapshot",
    "soft_delete_performance_exception",
    "update_coaching_record",
    "update_performance_exception",
]
