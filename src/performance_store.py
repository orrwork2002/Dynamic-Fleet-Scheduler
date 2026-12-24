"""Async, explicit-manager persistence layer for Driver Performance Scorecards (`D-014`).

Strict layer contract (`docs/ROADMAP.md` §"Module contracts"):
- Accepts an existing SQLAlchemy 2.0 `AsyncSession` and flushes ONLY — never commits
  or rolls back a caller-owned transaction.
- Every public function requires an explicit `auth_context: AuthContext | None` and
  enforces `require_explicit_manager(auth_context)` BEFORE any DB query or write.
- Zero `streamlit` imports, zero `run_async()` calls, and zero imports of
  `src.ranking_store`, `src.ranking_engine`, or `src.performance_service`.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.auth import AuthContext, require_explicit_manager
from src.database import (
    ARCHIVE_SNAPSHOTS_META_ID,
    PAYLOAD_JSON_KEY,
    PRIMARY_ACTIVE_META_ID,
    STACKED_BLOCKS_META_ID,
    ActiveScheduleMetadataORM,
    AssignmentRecordORM,
    CallOutRecordORM,
    CycleDateConfigORM,
    DriverCoachingRecordORM,
    DriverProfileORM,
    HistoricalCycleRecordORM,
    PerformanceArchivedDriverORM,
    PerformanceExceptionAuditLogORM,
    PerformanceExceptionORM,
    PerformanceReviewSnapshotORM,
    RankingPolicyConfigORM,
    SamsaraDriverMappingORM,
    SamsaraDriverSummaryORM,
    SamsaraHubSummaryORM,
    SamsaraImportBatchORM,
    SamsaraShiftRecordORM,
    SwapRequest,
    TardinessRecordORM,
)
from src.models import (
    DriverProfile,
    _extract_called_out_driver,
    _is_called_out_cell,
    get_hub_today,
    is_synthetic_slot_status,
    normalize_driver_name,
    normalize_raw_shift,
)
from src.performance_engine import (
    build_scorecard_metric_inputs,
    previous_period_window,
    reduce_attendance,
    reduce_productivity,
    resolve_driver_speeding,
)
from src.performance_models import (
    VALID_EXCEPTION_AUDIT_ACTIONS,
    CancellationEventDTO,
    CanonicalDriverIdentity,
    CoachingStatus,
    DateWindow,
    DriverCoachingRecordDTO,
    DriverIdentityKind,
    ExceptionExclusionFlags,
    PerformanceExceptionAuditDTO,
    PerformanceExceptionCategory,
    PerformanceExceptionDTO,
    PerformancePolicyConfig,
    PerformanceReviewSnapshotDTO,
    SamsaraDriverSummaryDTO,
    SamsaraHubSummaryDTO,
    SamsaraShiftRecordDTO,
    ScorecardMetricInputsDTO,
    ShiftQualityCode,
    SummaryValidationResult,
    VerifiedAttendanceEventDTO,
)
from src.serialization import _parse_start_date_from_cycle_label

logger = logging.getLogger(__name__)

_UNSET: Any = object()

VALID_EXCEPTION_UPDATE_ACTIONS: frozenset[str] = frozenset({"update", "reclassify"})


# ==============================================================================
# 1. DOMAIN EXCEPTIONS
# ==============================================================================


class PerformanceConflictError(ValueError):
    """Raised on stale optimistic-lock version, soft-deleted parent mutation, or conflict."""


class PerformanceNotFoundError(LookupError):
    """Raised when a referenced performance record cannot be found."""


class PerformanceImmutableError(PermissionError):
    """Raised when a caller attempts to mutate an immutable historical record."""


# ==============================================================================
# 2. INTERNAL COERCION & SERIALIZATION HELPERS
# ==============================================================================


def _actor_from_ctx(ctx: AuthContext) -> str:
    actor = (ctx.manager_email or "manager").strip()
    return actor[:128] if actor else "manager"


def _coerce_db_utc_datetime(value: datetime | None) -> datetime | None:
    """Coerces a DB-returned `datetime` (naive UTC on SQLite or aware on PG) to UTC."""
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _normalize_aware_utc_datetime(
    value: datetime | None, field_name: str
) -> datetime | None:
    """Validates an optional timezone-aware `datetime` and normalizes it to UTC."""
    if value is None:
        return None
    if not isinstance(value, datetime):
        raise TypeError(
            f"{field_name} must be a timezone-aware datetime or None, "
            f"got {type(value).__name__}."
        )
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(
            f"{field_name} must be timezone-aware (naive datetime rejected)."
        )
    return value.astimezone(UTC)


def _clean_optional_str(value: str | None, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be str or None, got {type(value).__name__}")
    cleaned = value.strip()
    return cleaned or None


def _coerce_category(
    category: PerformanceExceptionCategory | str,
) -> PerformanceExceptionCategory:
    if isinstance(category, PerformanceExceptionCategory):
        return category
    if isinstance(category, str):
        cleaned = category.strip().lower()
        try:
            return PerformanceExceptionCategory(cleaned)
        except ValueError as exc:
            raise ValueError(
                f"Invalid performance exception category {category!r}."
            ) from exc
    raise TypeError(
        f"category must be PerformanceExceptionCategory or str, got {type(category).__name__}"
    )


def _validate_duration_minutes(duration_minutes: int | None) -> int | None:
    if duration_minutes is None:
        return None
    if isinstance(duration_minutes, bool) or not isinstance(duration_minutes, int):
        raise TypeError(
            f"duration_minutes must be int or None, got {type(duration_minutes).__name__}"
        )
    if duration_minutes < 0:
        raise ValueError(f"duration_minutes must be >= 0, got {duration_minutes}")
    return int(duration_minutes)


def _validate_expected_version(expected_version: int) -> int:
    if isinstance(expected_version, bool) or not isinstance(expected_version, int):
        raise TypeError(
            f"expected_version must be a positive int, got {type(expected_version).__name__}"
        )
    if expected_version < 1:
        raise ValueError(f"expected_version must be >= 1, got {expected_version}")
    return int(expected_version)


def parse_canonical_driver_identity(
    canonical_key: str,
    *,
    archived_labels: Mapping[int, tuple[str, str | None]] | None = None,
    scheduler_display_names: Mapping[str, str] | None = None,
) -> CanonicalDriverIdentity:
    """Reconstructs a `CanonicalDriverIdentity` from its persisted namespaced key."""
    if not isinstance(canonical_key, str) or not canonical_key.strip():
        raise ValueError("canonical_key must be a non-empty string.")
    cleaned = canonical_key.strip()
    if cleaned.startswith("scheduler:"):
        suffix = cleaned[len("scheduler:") :].strip()
        if not suffix:
            raise ValueError(f"Malformed scheduler canonical_key: {canonical_key!r}")
        lookup_lower = suffix.lower()
        display_name = (
            scheduler_display_names.get(lookup_lower)
            if scheduler_display_names is not None
            else None
        ) or normalize_driver_name(suffix)
        return CanonicalDriverIdentity.for_scheduler(display_name)
    if cleaned.startswith("archived:"):
        raw_id = cleaned[len("archived:") :].strip()
        if not raw_id.isdigit() or int(raw_id) < 1:
            raise ValueError(f"Malformed archived canonical_key: {canonical_key!r}")
        arch_id = int(raw_id)
        label_tuple = (
            archived_labels.get(arch_id) if archived_labels is not None else None
        )
        if label_tuple is not None:
            display_label, ext_id = label_tuple
        else:
            display_label, ext_id = f"Archived Driver #{arch_id}", None
        return CanonicalDriverIdentity.for_archived(
            arch_id, display_label, external_samsara_id=ext_id
        )
    raise ValueError(
        f"canonical_key must start with 'scheduler:' or 'archived:', got {canonical_key!r}"
    )


def coerce_driver_identity(
    driver_identity: CanonicalDriverIdentity | str,
    *,
    archived_labels: Mapping[int, tuple[str, str | None]] | None = None,
    scheduler_display_names: Mapping[str, str] | None = None,
) -> CanonicalDriverIdentity:
    """Accepts a `CanonicalDriverIdentity` or canonical key string."""
    if isinstance(driver_identity, CanonicalDriverIdentity):
        return driver_identity
    if isinstance(driver_identity, str):
        return parse_canonical_driver_identity(
            driver_identity,
            archived_labels=archived_labels,
            scheduler_display_names=scheduler_display_names,
        )
    raise TypeError(
        "driver_identity must be CanonicalDriverIdentity or str, "
        f"got {type(driver_identity).__name__}"
    )


async def _load_identity_display_lookups(
    session: AsyncSession,
) -> tuple[dict[int, tuple[str, str | None]], dict[str, str]]:
    """Batch-loads archived driver labels and active roster display names in 2 bounded queries."""
    arch_rows = (
        await session.execute(
            select(
                PerformanceArchivedDriverORM.id,
                PerformanceArchivedDriverORM.display_label,
                PerformanceArchivedDriverORM.samsara_driver_id,
            )
        )
    ).all()
    archived_labels: dict[int, tuple[str, str | None]] = {
        int(row.id): (str(row.display_label), row.samsara_driver_id)
        for row in arch_rows
    }

    roster_rows = (await session.execute(select(DriverProfileORM.name))).scalars().all()
    scheduler_display_names: dict[str, str] = {
        str(name).strip().lower(): str(name).strip()
        for name in roster_rows
        if str(name).strip()
    }
    return archived_labels, scheduler_display_names


def _exception_snapshot_payload(row: PerformanceExceptionORM) -> dict[str, Any]:
    """Builds a deterministic, sanitized JSON snapshot for `performance_exception_audit_logs`."""
    occ_utc = _coerce_db_utc_datetime(row.occurred_at)
    return {
        "id": int(row.id) if row.id is not None else None,
        "canonical_driver_key": str(row.canonical_driver_key),
        "shift_date": row.shift_date.isoformat(),
        "schedule_calendar_date": row.schedule_calendar_date,
        "schedule_vehicle": row.schedule_vehicle,
        "schedule_shift_key": row.schedule_shift_key,
        "samsara_shift_record_id": (
            int(row.samsara_shift_record_id)
            if row.samsara_shift_record_id is not None
            else None
        ),
        "logical_shift_key": row.logical_shift_key,
        "occurred_at": occ_utc.isoformat() if occ_utc is not None else None,
        "duration_minutes": (
            int(row.duration_minutes) if row.duration_minutes is not None else None
        ),
        "category": str(row.category),
        "custom_reason": row.custom_reason,
        "notes": row.notes or "",
        "is_excused": bool(row.is_excused),
        "exclude_from_attendance": bool(row.exclude_from_attendance),
        "exclude_from_punctuality": bool(row.exclude_from_punctuality),
        "exclude_from_drive_time": bool(row.exclude_from_drive_time),
        "exclude_from_target_rate": bool(row.exclude_from_target_rate),
        "exclude_from_incomplete_rate": bool(row.exclude_from_incomplete_rate),
        "is_active": bool(row.is_active),
        "version": int(row.version),
        "updated_by": str(row.updated_by),
    }


def _exception_orm_to_dto(
    row: PerformanceExceptionORM,
    *,
    archived_labels: Mapping[int, tuple[str, str | None]] | None = None,
    scheduler_display_names: Mapping[str, str] | None = None,
) -> PerformanceExceptionDTO:
    identity = parse_canonical_driver_identity(
        row.canonical_driver_key,
        archived_labels=archived_labels,
        scheduler_display_names=scheduler_display_names,
    )
    return PerformanceExceptionDTO(
        exception_id=int(row.id),
        driver_identity=identity,
        shift_date=row.shift_date,
        category=PerformanceExceptionCategory(row.category),
        is_excused=bool(row.is_excused),
        exclusion_flags=ExceptionExclusionFlags(
            exclude_from_attendance=bool(row.exclude_from_attendance),
            exclude_from_punctuality=bool(row.exclude_from_punctuality),
            exclude_from_drive_time=bool(row.exclude_from_drive_time),
            exclude_from_target_rate=bool(row.exclude_from_target_rate),
            exclude_from_incomplete_rate=bool(row.exclude_from_incomplete_rate),
        ),
        scheduled_vehicle_id=row.schedule_vehicle,
        scheduled_shift_key=row.schedule_shift_key,
        linked_shift_record_id=(
            int(row.samsara_shift_record_id)
            if row.samsara_shift_record_id is not None
            else None
        ),
        linked_logical_shift_key=row.logical_shift_key,
        occurred_at_utc=_coerce_db_utc_datetime(row.occurred_at),
        duration_minutes=(
            int(row.duration_minutes) if row.duration_minutes is not None else None
        ),
        custom_reason=row.custom_reason,
        notes=row.notes or None,
        is_active=bool(row.is_active),
        version=int(row.version),
        created_by=row.created_by,
        updated_by=row.updated_by,
        created_at_utc=_coerce_db_utc_datetime(row.created_at),
        updated_at_utc=_coerce_db_utc_datetime(row.updated_at),
    )


def _audit_orm_to_dto(
    row: PerformanceExceptionAuditLogORM,
) -> PerformanceExceptionAuditDTO:
    created_utc = _coerce_db_utc_datetime(row.created_at) or datetime.now(UTC)
    return PerformanceExceptionAuditDTO(
        audit_id=int(row.id),
        exception_id=int(row.exception_id),
        actor=row.actor,
        action=row.action,
        before_payload=dict(row.before_json) if row.before_json is not None else None,
        after_payload=dict(row.after_json) if row.after_json is not None else None,
        created_at_utc=created_utc,
    )


# ==============================================================================
# 3. PERFORMANCE EXCEPTIONS & IMMUTABLE AUDIT LOGS (TASK 16)
# ==============================================================================


async def append_exception_audit_log_in_session(
    session: AsyncSession,
    *,
    exception_id: int,
    action: str,
    before_payload: Mapping[str, Any] | None,
    after_payload: Mapping[str, Any],
    auth_context: AuthContext | None,
    created_at_utc: datetime | None = None,
) -> PerformanceExceptionAuditDTO:
    """Appends one immutable audit row to `performance_exception_audit_logs` (flushes only)."""
    ctx = require_explicit_manager(auth_context)
    clean_action = str(action or "").strip().lower()
    if clean_action not in VALID_EXCEPTION_AUDIT_ACTIONS:
        raise ValueError(
            f"Invalid audit action {action!r}; expected one of "
            f"{sorted(VALID_EXCEPTION_AUDIT_ACTIONS)}."
        )
    if (
        isinstance(exception_id, bool)
        or not isinstance(exception_id, int)
        or exception_id < 1
    ):
        raise ValueError(f"exception_id must be a positive int, got {exception_id!r}")
    if not isinstance(after_payload, Mapping):
        raise TypeError("after_payload must be a Mapping.")

    now_utc = (
        _normalize_aware_utc_datetime(created_at_utc, "created_at_utc")
        if created_at_utc is not None
        else datetime.now(UTC)
    )
    assert now_utc is not None
    audit_orm = PerformanceExceptionAuditLogORM(
        exception_id=int(exception_id),
        actor=_actor_from_ctx(ctx),
        action=clean_action,
        before_json=dict(before_payload) if before_payload is not None else None,
        after_json=dict(after_payload),
        created_at=now_utc,
    )
    session.add(audit_orm)
    await session.flush()
    return _audit_orm_to_dto(audit_orm)


async def _resolve_exception_shift_link_in_session(
    session: AsyncSession,
    *,
    canonical_driver_key: str,
    current_shift_record_id: int | None,
    current_logical_shift_key: str | None,
    linked_shift_record_id: Any,
    linked_logical_shift_key: Any,
) -> tuple[int | None, str | None]:
    """Validates and resolves `(samsara_shift_record_id, logical_shift_key)` atomically."""
    if linked_shift_record_id is _UNSET and linked_logical_shift_key is _UNSET:
        return current_shift_record_id, current_logical_shift_key

    if linked_shift_record_id is _UNSET:
        target_shift_id = current_shift_record_id
    elif linked_shift_record_id is None:
        target_shift_id = None
    else:
        if isinstance(linked_shift_record_id, bool) or not isinstance(
            linked_shift_record_id, int
        ):
            raise TypeError("linked_shift_record_id must be int or None.")
        if linked_shift_record_id < 1:
            raise ValueError("linked_shift_record_id must be >= 1.")
        target_shift_id = int(linked_shift_record_id)

    explicit_key_provided = linked_logical_shift_key is not _UNSET
    cleaned_explicit_key = (
        _clean_optional_str(linked_logical_shift_key, "linked_logical_shift_key")
        if explicit_key_provided
        else None
    )

    if target_shift_id is None:
        if explicit_key_provided:
            return None, cleaned_explicit_key
        return None, current_logical_shift_key

    shift_row = await session.get(SamsaraShiftRecordORM, target_shift_id)
    if shift_row is None:
        raise PerformanceNotFoundError(
            f"Linked samsara_shift_records id={target_shift_id} not found."
        )
    if shift_row.canonical_driver_key != canonical_driver_key:
        raise ValueError(
            f"Linked shift id={target_shift_id} belongs to "
            f"{shift_row.canonical_driver_key!r}, not {canonical_driver_key!r}."
        )
    if explicit_key_provided and cleaned_explicit_key != shift_row.natural_shift_key:
        raise ValueError(
            f"Conflicting shift link for samsara_shift_records id={target_shift_id}: "
            f"linked_logical_shift_key={cleaned_explicit_key!r} does not match "
            f"shift natural_shift_key={shift_row.natural_shift_key!r}."
        )
    return target_shift_id, shift_row.natural_shift_key


async def create_performance_exception_in_session(
    session: AsyncSession,
    *,
    driver_identity: CanonicalDriverIdentity | str,
    shift_date: date,
    category: PerformanceExceptionCategory | str,
    auth_context: AuthContext | None,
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
) -> PerformanceExceptionDTO:
    """Creates a `performance_exceptions` row + `'create'` audit log in the same session."""
    ctx = require_explicit_manager(auth_context)

    if not isinstance(shift_date, date) or isinstance(shift_date, datetime):
        raise TypeError(
            f"shift_date must be datetime.date, got {type(shift_date).__name__}"
        )

    cat = _coerce_category(category)
    resolved_excused = (
        ExceptionExclusionFlags.default_is_excused(cat)
        if is_excused is None
        else is_excused
    )
    if not isinstance(resolved_excused, bool):
        raise TypeError(
            f"is_excused must be a bool, got {type(resolved_excused).__name__}"
        )

    resolved_flags = (
        ExceptionExclusionFlags.default_for_category(cat)
        if exclusion_flags is None
        else exclusion_flags
    )
    if not isinstance(resolved_flags, ExceptionExclusionFlags):
        raise TypeError(
            "exclusion_flags must be ExceptionExclusionFlags or None, "
            f"got {type(resolved_flags).__name__}"
        )

    clean_custom_reason = _clean_optional_str(custom_reason, "custom_reason")
    if cat is PerformanceExceptionCategory.OTHER and clean_custom_reason is None:
        raise ValueError(
            "custom_reason is required when category is PerformanceExceptionCategory.OTHER."
        )

    clean_veh = _clean_optional_str(scheduled_vehicle_id, "scheduled_vehicle_id")
    clean_shift_key = _clean_optional_str(scheduled_shift_key, "scheduled_shift_key")
    clean_sched_cal = _clean_optional_str(
        schedule_calendar_date, "schedule_calendar_date"
    )
    if clean_sched_cal is None and (
        clean_veh is not None or clean_shift_key is not None
    ):
        clean_sched_cal = shift_date.isoformat()

    norm_occ = _normalize_aware_utc_datetime(occurred_at_utc, "occurred_at_utc")
    norm_dur = _validate_duration_minutes(duration_minutes)
    clean_notes = _clean_optional_str(notes, "notes") or ""

    archived_labels, scheduler_display_names = await _load_identity_display_lookups(
        session
    )
    identity = coerce_driver_identity(
        driver_identity,
        archived_labels=archived_labels,
        scheduler_display_names=scheduler_display_names,
    )
    if (
        identity.kind is DriverIdentityKind.ARCHIVED
        and identity.archived_driver_id is not None
        and identity.archived_driver_id not in archived_labels
    ):
        archived_labels[identity.archived_driver_id] = (
            identity.display_label,
            identity.external_samsara_id,
        )

    (
        resolved_shift_id,
        resolved_logical_key,
    ) = await _resolve_exception_shift_link_in_session(
        session,
        canonical_driver_key=identity.canonical_key,
        current_shift_record_id=None,
        current_logical_shift_key=None,
        linked_shift_record_id=linked_shift_record_id,
        linked_logical_shift_key=(
            _UNSET if linked_logical_shift_key is None else linked_logical_shift_key
        ),
    )

    actor = _actor_from_ctx(ctx)
    now_utc = datetime.now(UTC)

    exc_orm = PerformanceExceptionORM(
        canonical_driver_key=identity.canonical_key,
        shift_date=shift_date,
        schedule_calendar_date=clean_sched_cal,
        schedule_vehicle=clean_veh,
        schedule_shift_key=clean_shift_key,
        samsara_shift_record_id=resolved_shift_id,
        logical_shift_key=resolved_logical_key,
        occurred_at=norm_occ,
        duration_minutes=norm_dur,
        category=cat.value,
        custom_reason=clean_custom_reason,
        notes=clean_notes,
        is_excused=resolved_excused,
        exclude_from_attendance=resolved_flags.exclude_from_attendance,
        exclude_from_punctuality=resolved_flags.exclude_from_punctuality,
        exclude_from_drive_time=resolved_flags.exclude_from_drive_time,
        exclude_from_target_rate=resolved_flags.exclude_from_target_rate,
        exclude_from_incomplete_rate=resolved_flags.exclude_from_incomplete_rate,
        is_active=True,
        version=1,
        created_by=actor,
        updated_by=actor,
        created_at=now_utc,
        updated_at=now_utc,
    )
    session.add(exc_orm)
    await session.flush()

    after_payload = _exception_snapshot_payload(exc_orm)
    await append_exception_audit_log_in_session(
        session,
        exception_id=int(exc_orm.id),
        action="create",
        before_payload=None,
        after_payload=after_payload,
        auth_context=ctx,
        created_at_utc=now_utc,
    )

    return _exception_orm_to_dto(
        exc_orm,
        archived_labels=archived_labels,
        scheduler_display_names=scheduler_display_names,
    )


async def get_performance_exception_in_session(
    session: AsyncSession,
    exception_id: int,
    *,
    auth_context: AuthContext | None,
) -> PerformanceExceptionDTO | None:
    """Fetches a single `PerformanceExceptionDTO` by ID (including inactive rows)."""
    require_explicit_manager(auth_context)
    if (
        isinstance(exception_id, bool)
        or not isinstance(exception_id, int)
        or exception_id < 1
    ):
        raise ValueError(f"exception_id must be a positive int, got {exception_id!r}")
    row = await session.get(PerformanceExceptionORM, int(exception_id))
    if row is None:
        return None
    archived_labels, scheduler_display_names = await _load_identity_display_lookups(
        session
    )
    return _exception_orm_to_dto(
        row,
        archived_labels=archived_labels,
        scheduler_display_names=scheduler_display_names,
    )


async def list_performance_exceptions_in_session(
    session: AsyncSession,
    *,
    auth_context: AuthContext | None,
    driver_key: str | None = None,
    window: DateWindow | None = None,
    include_inactive: bool = False,
) -> tuple[PerformanceExceptionDTO, ...]:
    """Lists persisted `PerformanceExceptionDTO` records in deterministic order."""
    require_explicit_manager(auth_context)

    stmt = select(PerformanceExceptionORM)
    if not include_inactive:
        stmt = stmt.where(PerformanceExceptionORM.is_active.is_(True))
    if driver_key is not None and driver_key.strip():
        stmt = stmt.where(
            PerformanceExceptionORM.canonical_driver_key == driver_key.strip()
        )
    if window is not None:
        stmt = stmt.where(
            PerformanceExceptionORM.shift_date >= window.start_date,
            PerformanceExceptionORM.shift_date <= window.end_date,
        )
    stmt = stmt.order_by(
        PerformanceExceptionORM.shift_date.asc(),
        PerformanceExceptionORM.id.asc(),
    )

    rows = (await session.execute(stmt)).scalars().all()
    if not rows:
        return ()

    archived_labels, scheduler_display_names = await _load_identity_display_lookups(
        session
    )
    return tuple(
        _exception_orm_to_dto(
            r,
            archived_labels=archived_labels,
            scheduler_display_names=scheduler_display_names,
        )
        for r in rows
    )


async def list_exception_audit_logs_in_session(
    session: AsyncSession,
    exception_id: int,
    *,
    auth_context: AuthContext | None,
) -> tuple[PerformanceExceptionAuditDTO, ...]:
    """Lists the append-only audit trail for `exception_id` ordered chronologically."""
    require_explicit_manager(auth_context)
    if (
        isinstance(exception_id, bool)
        or not isinstance(exception_id, int)
        or exception_id < 1
    ):
        raise ValueError(f"exception_id must be a positive int, got {exception_id!r}")

    stmt = (
        select(PerformanceExceptionAuditLogORM)
        .where(PerformanceExceptionAuditLogORM.exception_id == int(exception_id))
        .order_by(
            PerformanceExceptionAuditLogORM.created_at.asc(),
            PerformanceExceptionAuditLogORM.id.asc(),
        )
    )
    rows = (await session.execute(stmt)).scalars().all()
    return tuple(_audit_orm_to_dto(r) for r in rows)


async def update_performance_exception_in_session(
    session: AsyncSession,
    exception_id: int,
    *,
    expected_version: int,
    auth_context: AuthContext | None,
    action: str = "update",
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
) -> PerformanceExceptionDTO:
    """Optimistically locked update or reclassification of an active exception + audit log."""
    ctx = require_explicit_manager(auth_context)
    clean_action = str(action or "").strip().lower()
    if clean_action not in VALID_EXCEPTION_UPDATE_ACTIONS:
        raise ValueError(
            f"action must be one of {sorted(VALID_EXCEPTION_UPDATE_ACTIONS)}, got {action!r}"
        )
    exp_ver = _validate_expected_version(expected_version)
    if (
        isinstance(exception_id, bool)
        or not isinstance(exception_id, int)
        or exception_id < 1
    ):
        raise ValueError(f"exception_id must be a positive int, got {exception_id!r}")

    stmt = (
        select(PerformanceExceptionORM)
        .where(PerformanceExceptionORM.id == int(exception_id))
        .with_for_update()
    )
    row = (await session.execute(stmt)).scalars().first()
    if row is None:
        raise PerformanceNotFoundError(
            f"Performance exception id={exception_id} not found."
        )
    if not row.is_active:
        raise PerformanceConflictError(
            f"Performance exception id={exception_id} is soft-deleted (is_active=False) "
            "and cannot be modified."
        )
    if int(row.version) != exp_ver:
        raise PerformanceConflictError(
            f"Stale version for performance exception id={exception_id}: "
            f"expected version {exp_ver}, current version is {row.version}."
        )

    before_payload = _exception_snapshot_payload(row)

    new_cat = (
        _coerce_category(category)
        if category is not None
        else PerformanceExceptionCategory(row.category)
    )

    if is_excused is not None:
        if not isinstance(is_excused, bool):
            raise TypeError(
                f"is_excused must be a bool, got {type(is_excused).__name__}"
            )
        new_excused = is_excused
    elif apply_category_defaults and category is not None:
        new_excused = ExceptionExclusionFlags.default_is_excused(new_cat)
    else:
        new_excused = bool(row.is_excused)

    if exclusion_flags is not None:
        if not isinstance(exclusion_flags, ExceptionExclusionFlags):
            raise TypeError(
                "exclusion_flags must be ExceptionExclusionFlags or None, "
                f"got {type(exclusion_flags).__name__}"
            )
        new_flags = exclusion_flags
    elif apply_category_defaults and category is not None:
        new_flags = ExceptionExclusionFlags.default_for_category(new_cat)
    else:
        new_flags = ExceptionExclusionFlags(
            exclude_from_attendance=bool(row.exclude_from_attendance),
            exclude_from_punctuality=bool(row.exclude_from_punctuality),
            exclude_from_drive_time=bool(row.exclude_from_drive_time),
            exclude_from_target_rate=bool(row.exclude_from_target_rate),
            exclude_from_incomplete_rate=bool(row.exclude_from_incomplete_rate),
        )

    new_custom_reason = (
        _clean_optional_str(custom_reason, "custom_reason")
        if custom_reason is not _UNSET
        else row.custom_reason
    )
    if new_cat is PerformanceExceptionCategory.OTHER and not new_custom_reason:
        raise ValueError(
            "custom_reason is required when category is PerformanceExceptionCategory.OTHER."
        )

    (
        new_shift_record_id,
        new_logical_shift_key,
    ) = await _resolve_exception_shift_link_in_session(
        session,
        canonical_driver_key=row.canonical_driver_key,
        current_shift_record_id=row.samsara_shift_record_id,
        current_logical_shift_key=row.logical_shift_key,
        linked_shift_record_id=linked_shift_record_id,
        linked_logical_shift_key=linked_logical_shift_key,
    )

    if scheduled_vehicle_id is not _UNSET:
        row.schedule_vehicle = _clean_optional_str(
            scheduled_vehicle_id, "scheduled_vehicle_id"
        )
    if scheduled_shift_key is not _UNSET:
        row.schedule_shift_key = _clean_optional_str(
            scheduled_shift_key, "scheduled_shift_key"
        )
    if row.schedule_calendar_date is None and (
        row.schedule_vehicle is not None or row.schedule_shift_key is not None
    ):
        row.schedule_calendar_date = row.shift_date.isoformat()

    row.samsara_shift_record_id = new_shift_record_id
    row.logical_shift_key = new_logical_shift_key

    if occurred_at_utc is not _UNSET:
        row.occurred_at = _normalize_aware_utc_datetime(
            occurred_at_utc, "occurred_at_utc"
        )
    if duration_minutes is not _UNSET:
        row.duration_minutes = _validate_duration_minutes(duration_minutes)
    if notes is not _UNSET:
        row.notes = _clean_optional_str(notes, "notes") or ""

    actor = _actor_from_ctx(ctx)
    now_utc = datetime.now(UTC)

    row.category = new_cat.value
    row.custom_reason = new_custom_reason
    row.is_excused = new_excused
    row.exclude_from_attendance = new_flags.exclude_from_attendance
    row.exclude_from_punctuality = new_flags.exclude_from_punctuality
    row.exclude_from_drive_time = new_flags.exclude_from_drive_time
    row.exclude_from_target_rate = new_flags.exclude_from_target_rate
    row.exclude_from_incomplete_rate = new_flags.exclude_from_incomplete_rate
    row.version = int(row.version) + 1
    row.updated_by = actor
    row.updated_at = now_utc

    await session.flush()

    after_payload = _exception_snapshot_payload(row)
    await append_exception_audit_log_in_session(
        session,
        exception_id=int(row.id),
        action=clean_action,
        before_payload=before_payload,
        after_payload=after_payload,
        auth_context=ctx,
        created_at_utc=now_utc,
    )

    archived_labels, scheduler_display_names = await _load_identity_display_lookups(
        session
    )
    return _exception_orm_to_dto(
        row,
        archived_labels=archived_labels,
        scheduler_display_names=scheduler_display_names,
    )


async def soft_delete_performance_exception_in_session(
    session: AsyncSession,
    exception_id: int,
    *,
    expected_version: int,
    auth_context: AuthContext | None,
    notes: str | None = None,
) -> PerformanceExceptionDTO:
    """Soft-deletes (`is_active=False`) an active exception and logs `'soft_delete'`."""
    ctx = require_explicit_manager(auth_context)
    exp_ver = _validate_expected_version(expected_version)
    if (
        isinstance(exception_id, bool)
        or not isinstance(exception_id, int)
        or exception_id < 1
    ):
        raise ValueError(f"exception_id must be a positive int, got {exception_id!r}")

    stmt = (
        select(PerformanceExceptionORM)
        .where(PerformanceExceptionORM.id == int(exception_id))
        .with_for_update()
    )
    row = (await session.execute(stmt)).scalars().first()
    if row is None:
        raise PerformanceNotFoundError(
            f"Performance exception id={exception_id} not found."
        )
    if not row.is_active:
        raise PerformanceConflictError(
            f"Performance exception id={exception_id} is already soft-deleted."
        )
    if int(row.version) != exp_ver:
        raise PerformanceConflictError(
            f"Stale version for performance exception id={exception_id}: "
            f"expected version {exp_ver}, current version is {row.version}."
        )

    before_payload = _exception_snapshot_payload(row)
    actor = _actor_from_ctx(ctx)
    now_utc = datetime.now(UTC)

    row.is_active = False
    if notes is not None:
        cleaned_note = _clean_optional_str(notes, "notes")
        if cleaned_note is not None:
            row.notes = cleaned_note
    row.version = int(row.version) + 1
    row.updated_by = actor
    row.updated_at = now_utc

    await session.flush()

    after_payload = _exception_snapshot_payload(row)
    await append_exception_audit_log_in_session(
        session,
        exception_id=int(row.id),
        action="soft_delete",
        before_payload=before_payload,
        after_payload=after_payload,
        auth_context=ctx,
        created_at_utc=now_utc,
    )

    archived_labels, scheduler_display_names = await _load_identity_display_lookups(
        session
    )
    return _exception_orm_to_dto(
        row,
        archived_labels=archived_labels,
        scheduler_display_names=scheduler_display_names,
    )


# ==============================================================================
# 4. SHARED READ-MODEL DTOs & BOUNDED BATCH DATA BUNDLE (TASK 17)
# ==============================================================================


@dataclass(frozen=True)
class PerformanceArchivedDriverDTO:
    """Persisted archived performance-only driver decoupled from active roster."""

    archived_driver_id: int
    display_label: str
    normalized_label: str
    external_samsara_id: str | None = None


@dataclass(frozen=True)
class SamsaraDriverMappingDTO:
    """Persisted Samsara source-key -> canonical driver mapping."""

    mapping_id: int
    source_key: str
    source_label: str
    samsara_driver_id: str | None
    scheduler_driver_name: str | None
    archived_driver_id: int | None
    actor: str
    version: int


@dataclass(frozen=True)
class SamsaraImportBatchSummaryDTO:
    """Sanitized import batch metadata for batch history views."""

    batch_id: int
    status: str
    window: DateWindow
    source_basenames: tuple[str, ...]
    content_set_digest: str
    preview_digest: str
    inserted_shift_count: int
    updated_shift_count: int
    unchanged_shift_count: int
    skipped_shift_count: int
    actor: str
    created_at_utc: datetime | None
    committed_at_utc: datetime | None
    rolled_back_at_utc: datetime | None
    rolled_back_by: str | None
    version: int


@dataclass(frozen=True)
class UnifiedIncidentRecordDTO:
    """Unified read-only projection across call-outs, tardiness, and performance exceptions."""

    source_kind: Literal["callout", "tardiness", "performance_exception"]
    record_id: int
    driver_identity: CanonicalDriverIdentity
    shift_date: date
    category: str
    is_excused: bool
    is_active: bool
    notes: str = ""
    scheduled_vehicle_id: str | None = None
    scheduled_shift_key: str | None = None
    linked_shift_record_id: int | None = None
    linked_logical_shift_key: str | None = None
    minutes_late: int | None = None
    notice_minutes: int | None = None
    duration_minutes: int | None = None
    custom_reason: str | None = None
    exclusion_flags: ExceptionExclusionFlags | None = None
    version: int | None = None
    created_at_utc: datetime | None = None
    updated_at_utc: datetime | None = None


@dataclass(frozen=True)
class PerformanceDataBundle:
    """Single bounded-query data cut feeding Hub Overview, Scorecards, and Ranking inputs."""

    window: DateWindow
    previous_window: DateWindow
    as_of_date: date
    policy: PerformancePolicyConfig
    lookback_days: int
    tardy_weight: float
    roster_shift_types: Mapping[str, str]
    active_driver_keys: frozenset[str]
    archived_drivers: Mapping[int, PerformanceArchivedDriverDTO]
    mappings: tuple[SamsaraDriverMappingDTO, ...]
    current_shifts: tuple[SamsaraShiftRecordDTO, ...]
    previous_shifts: tuple[SamsaraShiftRecordDTO, ...]
    current_driver_summaries: Mapping[str, SamsaraDriverSummaryDTO]
    previous_driver_summaries: Mapping[str, SamsaraDriverSummaryDTO]
    hub_summaries: tuple[SamsaraHubSummaryDTO, ...]
    scheduled_counts_by_driver: Mapping[str, int]
    attendance_events: tuple[VerifiedAttendanceEventDTO, ...]
    swap_cancellations: tuple[CancellationEventDTO, ...]
    current_exceptions: tuple[PerformanceExceptionDTO, ...]
    previous_exceptions: tuple[PerformanceExceptionDTO, ...]
    coaching_records: tuple[DriverCoachingRecordDTO, ...]
    review_snapshots: tuple[PerformanceReviewSnapshotDTO, ...]


def _policy_from_orm_row(
    row: RankingPolicyConfigORM | None,
) -> tuple[PerformancePolicyConfig, int, float]:
    """Extracts `(PerformancePolicyConfig, lookback_days, tardy_weight)` read-only."""
    if row is None:
        return (PerformancePolicyConfig(), 60, 0.5)
    policy = PerformancePolicyConfig(
        use_scorecard_ranking_inputs=bool(row.use_scorecard_ranking_inputs),
        driving_target_minutes=int(row.driving_target_minutes),
        min_performance_shifts=int(row.min_performance_shifts),
        morning_shift_start_time=(
            row.morning_shift_start_time
            if isinstance(row.morning_shift_start_time, time)
            else time(6, 0)
        ),
        afternoon_shift_start_time=(
            row.afternoon_shift_start_time
            if isinstance(row.afternoon_shift_start_time, time)
            else time(14, 30)
        ),
        shift_midpoint_cutoff_time=(
            row.shift_midpoint_cutoff_time
            if isinstance(row.shift_midpoint_cutoff_time, time)
            else time(12, 0)
        ),
        short_shift_display_minutes=int(row.short_shift_display_minutes),
        scorecard_drive_weight=Decimal(str(row.scorecard_drive_weight)),
        scorecard_on_time_weight=Decimal(str(row.scorecard_on_time_weight)),
        scorecard_speed_weight=Decimal(str(row.scorecard_speed_weight)),
        scorecard_target_weight=Decimal(str(row.scorecard_target_weight)),
        scorecard_incomplete_weight=Decimal(str(row.scorecard_incomplete_weight)),
    )
    return (policy, int(row.lookback_days), float(row.tardy_weight))


async def get_performance_policy_in_session(
    session: AsyncSession,
    *,
    auth_context: AuthContext | None,
    seed_defaults: bool = False,
) -> PerformancePolicyConfig:
    """Reads `PerformancePolicyConfig` from `ranking_policy_configs(1)` (read-only default)."""
    ctx = require_explicit_manager(auth_context)
    row = await session.get(RankingPolicyConfigORM, 1)
    if row is None and seed_defaults:
        now_utc = datetime.now(UTC)
        row = RankingPolicyConfigORM(
            id=1,
            updated_by=_actor_from_ctx(ctx),
            updated_at=now_utc,
        )
        session.add(row)
        await session.flush()
    policy, _, _ = _policy_from_orm_row(row)
    return policy


def _shift_orm_to_dto(
    row: SamsaraShiftRecordORM,
    *,
    archived_labels: Mapping[int, tuple[str, str | None]],
    scheduler_display_names: Mapping[str, str],
) -> SamsaraShiftRecordDTO:
    identity = parse_canonical_driver_identity(
        row.canonical_driver_key,
        archived_labels=archived_labels,
        scheduler_display_names=scheduler_display_names,
    )
    quality_codes: list[ShiftQualityCode] = []
    for raw_code in row.quality_codes_json or ():
        try:
            quality_codes.append(ShiftQualityCode(str(raw_code)))
        except ValueError:
            logger.warning(
                "Skipping unrecognized ShiftQualityCode %r on shift id=%s",
                raw_code,
                row.id,
            )

    return SamsaraShiftRecordDTO(
        shift_record_id=int(row.id),
        driver_identity=identity,
        shift_date=row.shift_date,
        driving_seconds=int(row.driving_seconds),
        break_seconds=int(row.break_seconds),
        speeding_seconds=int(row.speeding_seconds),
        on_duty_seconds=(
            int(row.on_duty_seconds) if row.on_duty_seconds is not None else None
        ),
        speed_tracked_seconds=(
            int(row.speed_tracked_seconds)
            if row.speed_tracked_seconds is not None
            else None
        ),
        on_duty_start_utc=_coerce_db_utc_datetime(row.on_duty_start_at),
        first_drive_departure_utc=_coerce_db_utc_datetime(row.first_drive_departure_at),
        last_drive_return_utc=_coerce_db_utc_datetime(row.last_drive_return_at),
        off_duty_utc=_coerce_db_utc_datetime(row.off_duty_at),
        duty_record_incomplete=bool(row.duty_record_incomplete),
        quality_codes=tuple(quality_codes),
        samsara_shift_id=row.samsara_shift_id,
        natural_shift_key=row.natural_shift_key,
        source_import_batch_id=int(row.source_import_batch_id),
        last_updated_batch_id=int(row.last_updated_batch_id),
        version=int(row.version),
        displayed_speeding_pct=(
            Decimal(str(row.displayed_speeding_pct))
            if row.displayed_speeding_pct is not None
            else None
        ),
        data_notes_sanitized=row.data_notes_sanitized,
    )


def _driver_summary_orm_to_dto(
    row: SamsaraDriverSummaryORM,
    *,
    archived_labels: Mapping[int, tuple[str, str | None]],
    scheduler_display_names: Mapping[str, str],
) -> SamsaraDriverSummaryDTO:
    resolved_ident = (
        parse_canonical_driver_identity(
            row.resolved_driver_key,
            archived_labels=archived_labels,
            scheduler_display_names=scheduler_display_names,
        )
        if row.resolved_driver_key
        else None
    )
    raw_meta = row.raw_summary_json if isinstance(row.raw_summary_json, Mapping) else {}
    ext_id = raw_meta.get("external_samsara_id")
    notes = raw_meta.get("data_notes_sanitized")
    return SamsaraDriverSummaryDTO(
        source_identity_key=row.source_identity_key,
        source_driver_name=row.source_driver_name,
        driver_status=row.driver_status,
        reporting_window=DateWindow(
            start_date=row.window_start_date,
            end_date=row.window_end_date,
        ),
        total_shifts_worked=int(row.total_shifts_worked),
        total_drive_seconds=int(row.total_drive_seconds),
        avg_drive_seconds=(
            int(row.avg_drive_seconds) if row.avg_drive_seconds is not None else None
        ),
        avg_on_duty_seconds=(
            int(row.avg_on_duty_seconds)
            if row.avg_on_duty_seconds is not None
            else None
        ),
        avg_break_seconds=(
            int(row.avg_break_seconds) if row.avg_break_seconds is not None else None
        ),
        total_speeding_seconds=(
            int(row.total_speeding_seconds)
            if row.total_speeding_seconds is not None
            else None
        ),
        pooled_speeding_pct=(
            Decimal(str(row.pooled_speeding_pct))
            if row.pooled_speeding_pct is not None
            else None
        ),
        pooled_speeding_precision=int(row.speeding_pct_precision),
        shifts_gte_6h=(
            int(row.shifts_gte_6h) if row.shifts_gte_6h is not None else None
        ),
        pct_meeting_6h30_target=(
            Decimal(str(row.pct_meeting_6h30_target))
            if row.pct_meeting_6h30_target is not None
            else None
        ),
        shifts_lt_6h=(int(row.shifts_lt_6h) if row.shifts_lt_6h is not None else None),
        shifts_lt_4h=(int(row.shifts_lt_4h) if row.shifts_lt_4h is not None else None),
        resolved_identity=resolved_ident,
        validation_result=SummaryValidationResult(row.validation_result),
        covered_row_fingerprint=row.covered_row_fingerprint,
        source_batch_id=int(row.batch_id),
        external_samsara_id=str(ext_id) if ext_id else None,
        data_notes_sanitized=str(notes) if notes else None,
    )


def _hub_summary_orm_to_dto(row: SamsaraHubSummaryORM) -> SamsaraHubSummaryDTO:
    val_meta = (
        row.validation_delta_json
        if isinstance(row.validation_delta_json, Mapping)
        else {}
    )
    raw_result = str(val_meta.get("validation_result") or "unvalidated").strip().lower()
    try:
        val_result = SummaryValidationResult(raw_result)
    except ValueError:
        val_result = SummaryValidationResult.UNVALIDATED
    raw_delta = val_meta.get("validation_delta")
    val_delta = Decimal(str(raw_delta)) if raw_delta is not None else None
    raw_dur = val_meta.get("duration_seconds")
    dur_s = (
        int(raw_dur)
        if isinstance(raw_dur, int) and not isinstance(raw_dur, bool)
        else None
    )
    return SamsaraHubSummaryDTO(
        metric_name=row.metric_name,
        value_text=row.value_text,
        unit=row.unit or "",
        basis_note=row.basis_note or "",
        numeric_value=(
            Decimal(str(row.numeric_value)) if row.numeric_value is not None else None
        ),
        duration_seconds=dur_s,
        validation_result=val_result,
        validation_delta=val_delta,
        source_batch_id=int(row.batch_id),
    )


def _coaching_orm_to_dto(
    row: DriverCoachingRecordORM,
    *,
    archived_labels: Mapping[int, tuple[str, str | None]],
    scheduler_display_names: Mapping[str, str],
    attached_review_snapshot_id: int | None = None,
) -> DriverCoachingRecordDTO:
    identity = parse_canonical_driver_identity(
        row.canonical_driver_key,
        archived_labels=archived_labels,
        scheduler_display_names=scheduler_display_names,
    )
    return DriverCoachingRecordDTO(
        coaching_id=int(row.id),
        driver_identity=identity,
        coaching_date=row.coaching_date,
        agreed_objectives=row.agreed_objectives,
        manager_notes=row.manager_notes or "",
        follow_up_date=row.follow_up_date,
        status=CoachingStatus(row.completion_status),
        attached_review_snapshot_id=attached_review_snapshot_id,
        version=int(row.version),
        created_by=row.created_by,
        updated_by=row.updated_by,
        created_at_utc=_coerce_db_utc_datetime(row.created_at),
        updated_at_utc=_coerce_db_utc_datetime(row.updated_at),
    )


def _review_snapshot_orm_to_dto(
    row: PerformanceReviewSnapshotORM,
    *,
    archived_labels: Mapping[int, tuple[str, str | None]],
    scheduler_display_names: Mapping[str, str],
) -> PerformanceReviewSnapshotDTO:
    payload = (
        row.snapshot_payload_json
        if isinstance(row.snapshot_payload_json, Mapping)
        else {}
    )
    kpi_payload = (
        dict(payload.get("kpi_payload", {}))
        if isinstance(payload.get("kpi_payload"), Mapping)
        else dict(payload)
    )
    elig_payload = (
        dict(payload.get("eligibility_payload", {}))
        if isinstance(payload.get("eligibility_payload"), Mapping)
        else {}
    )
    raw_batches = payload.get("source_batch_ids", ())
    batch_ids: list[int] = []
    if isinstance(raw_batches, (list, tuple)):
        for b_id in raw_batches:
            if isinstance(b_id, int) and not isinstance(b_id, bool) and b_id >= 1:
                batch_ids.append(int(b_id))

    raw_as_of_utc = payload.get("as_of_utc")
    as_of_utc: datetime | None = None
    if isinstance(raw_as_of_utc, str) and raw_as_of_utc.strip():
        try:
            parsed = datetime.fromisoformat(raw_as_of_utc.strip())
            as_of_utc = _coerce_db_utc_datetime(parsed)
        except ValueError:
            as_of_utc = None
    if as_of_utc is None:
        as_of_utc = _coerce_db_utc_datetime(row.created_at) or datetime(
            row.as_of_date.year,
            row.as_of_date.month,
            row.as_of_date.day,
            tzinfo=UTC,
        )

    identity = parse_canonical_driver_identity(
        row.canonical_driver_key,
        archived_labels=archived_labels,
        scheduler_display_names=scheduler_display_names,
    )
    return PerformanceReviewSnapshotDTO(
        snapshot_id=int(row.id),
        driver_identity=identity,
        as_of_utc=as_of_utc,
        window=DateWindow(
            start_date=row.window_start_date,
            end_date=row.window_end_date,
        ),
        actor=row.actor,
        kpi_payload=kpi_payload,
        eligibility_payload=elig_payload,
        source_batch_ids=tuple(batch_ids),
        coaching_record_id=(
            int(row.coaching_record_id) if row.coaching_record_id is not None else None
        ),
    )


def _decode_meta_json_payload(
    meta_row: ActiveScheduleMetadataORM | None,
) -> dict[str, Any] | None:
    if meta_row is None or not meta_row.grid_lookup_serialized:
        return None
    raw_dict = dict(meta_row.grid_lookup_serialized)
    if PAYLOAD_JSON_KEY in raw_dict:
        try:
            decoded = json.loads(raw_dict[PAYLOAD_JSON_KEY])
            return decoded if isinstance(decoded, dict) else None
        except (TypeError, ValueError) as exc:
            logger.warning(
                "Skipping corrupt JSON payload in active_schedule_metadata id=%s: %s",
                meta_row.id,
                exc,
            )
            return None
    return raw_dict


def _ingest_grid_slots_for_window(
    grid_serialized: Mapping[str, Any],
    week1_start: date,
    *,
    window: DateWindow,
    scheduled_slots: dict[tuple[str, str, str], str],
    grid_callout_slots: dict[tuple[str, str, str], tuple[str, str, str]],
) -> None:
    """Collects scheduled and grid-only called-out shift slots within `window`."""
    for raw_key, raw_occ in grid_serialized.items():
        parts = str(raw_key).split("|")
        if len(parts) != 3 or not parts[0].strip().lstrip("-").isdigit():
            continue
        day_idx = int(parts[0].strip())
        if day_idx < 0:
            continue
        cal_dt = week1_start + timedelta(days=day_idx)
        if not window.contains(cal_dt):
            continue

        occ_str = str(raw_occ or "").strip()
        if not occ_str or (
            is_synthetic_slot_status(occ_str) and not _is_called_out_cell(occ_str)
        ):
            continue

        cal_iso = cal_dt.isoformat()
        veh_str = parts[1].strip()
        raw_shift_str = parts[2].strip()
        base_shift = normalize_raw_shift(raw_shift_str)
        if _is_called_out_cell(occ_str):
            co_drv = normalize_driver_name(_extract_called_out_driver(occ_str)).strip()
            if not co_drv:
                continue
            slot_key = (cal_iso, co_drv.lower(), base_shift)
            scheduled_slots.setdefault(slot_key, co_drv)
            grid_callout_slots.setdefault(slot_key, (co_drv, veh_str, raw_shift_str))
        else:
            norm_drv = normalize_driver_name(occ_str).strip()
            if not norm_drv:
                continue
            slot_key = (cal_iso, norm_drv.lower(), base_shift)
            scheduled_slots.setdefault(slot_key, norm_drv)


def _ingest_serialized_block_for_window(
    block: Mapping[str, Any],
    *,
    window: DateWindow,
    scheduled_slots: dict[tuple[str, str, str], str],
    grid_callout_slots: dict[tuple[str, str, str], tuple[str, str, str]],
) -> None:
    cycle_raw = block.get("cycle_dates")
    if not isinstance(cycle_raw, Mapping):
        return
    wk_start_raw = cycle_raw.get("week1_start")
    if not isinstance(wk_start_raw, str) or len(wk_start_raw.strip()) < 10:
        return
    try:
        wk_start = date.fromisoformat(wk_start_raw.strip()[:10])
    except ValueError:
        return

    grid_raw = block.get("grid_lookup_serialized")
    if isinstance(grid_raw, Mapping):
        _ingest_grid_slots_for_window(
            grid_raw,
            wk_start,
            window=window,
            scheduled_slots=scheduled_slots,
            grid_callout_slots=grid_callout_slots,
        )


def _extract_swap_cancellations_for_window(
    swap_rows: Sequence[SwapRequest],
    *,
    window: DateWindow,
    scheduler_display_names: Mapping[str, str],
) -> tuple[CancellationEventDTO, ...]:
    """Projects `time_off` and `giveaway` `SwapRequest` rows into `CancellationEventDTO`s.

    Requests NEVER have `is_proven_absence=True`.
    """
    events: list[CancellationEventDTO] = []
    for row in swap_rows:
        d1_clean = normalize_driver_name(str(row.driver1 or "")).strip()
        d2_raw = str(row.driver2 or "").strip()
        d2_up = d2_raw.upper()

        is_time_off = row.request_kind == "time_off" or (
            row.request_kind is None
            and (
                d2_up.startswith("TIME OFF")
                or d2_up in ("PTO", "DAY OFF", "DAYS OFF", "DROP SHIFT", "UNAVAILABLE")
            )
        )
        is_non_human_partner = (
            not d2_up or d2_up == "OPEN SHIFTS" or is_time_off or d2_up == "CALL OUT"
        )
        is_giveaway = (
            row.request_kind == "giveaway"
            or row.openShiftRequestMode == "giveaway"
            or (
                row.request_kind is None
                and row.openShiftRequestMode == "swap"
                and row.driver1DayIdx is not None
                and row.driver2DayIdx is None
                and bool(d1_clean)
                and not is_non_human_partner
            )
        )
        if not (is_time_off or is_giveaway):
            continue

        base_start_str = str(row.weekOf or "").strip()[:10]
        if not base_start_str:
            base_start_str = str(row.submittedAt or "").strip()[:10]
        try:
            wk_start = date.fromisoformat(base_start_str)
        except ValueError:
            continue

        # Target driver for time_off / giveaway
        d1_up = d1_clean.upper()
        if is_time_off and (d1_up.startswith("TIME OFF") or d1_up == "PTO"):
            target_drv = normalize_driver_name(d2_raw).strip()
        else:
            target_drv = d1_clean
        if not target_drv:
            continue
        display_drv = scheduler_display_names.get(target_drv.lower(), target_drv)
        driver_ident = CanonicalDriverIdentity.for_scheduler(display_drv)
        status_label = str(row.status or "Pending").strip() or "Pending"
        updated_utc = _coerce_db_utc_datetime(row.updatedAt)

        if is_time_off:
            day_indices: list[int] = []
            if isinstance(row.pto_day_indices, list) and row.pto_day_indices:
                day_indices = [
                    int(idx)
                    for idx in row.pto_day_indices
                    if isinstance(idx, int) and not isinstance(idx, bool) and idx >= 0
                ]
            elif isinstance(row.vacated_slots, list) and row.vacated_slots:
                for slot in row.vacated_slots:
                    if isinstance(slot, Mapping):
                        raw_idx = slot.get("day_idx")
                        if (
                            isinstance(raw_idx, int)
                            and not isinstance(raw_idx, bool)
                            and raw_idx >= 0
                        ):
                            day_indices.append(int(raw_idx))
            else:
                for cand in (row.driver1DayIdx, row.driver2DayIdx):
                    if cand is not None and int(cand) >= 0:
                        day_indices.append(int(cand))

            target_dates = (
                sorted({wk_start + timedelta(days=idx) for idx in day_indices})
                if day_indices
                else [wk_start]
            )
            for s_dt in target_dates:
                if not window.contains(s_dt):
                    continue
                events.append(
                    CancellationEventDTO(
                        source_kind="time_off_request",
                        driver_identity=driver_ident,
                        shift_date=s_dt,
                        status=status_label,
                        is_proven_absence=False,
                        is_excused=None,
                        cancelled_at_utc=updated_utc,
                        reason_summary=f"Time-Off Request ({status_label})",
                        source_record_id=None,
                    )
                )
        else:
            s_dt = (
                wk_start + timedelta(days=int(row.driver1DayIdx))
                if row.driver1DayIdx is not None and int(row.driver1DayIdx) >= 0
                else wk_start
            )
            if window.contains(s_dt):
                events.append(
                    CancellationEventDTO(
                        source_kind="giveaway_request",
                        driver_identity=driver_ident,
                        shift_date=s_dt,
                        status=status_label,
                        is_proven_absence=False,
                        is_excused=None,
                        cancelled_at_utc=updated_utc,
                        reason_summary=(
                            f"Shift Giveaway to {normalize_driver_name(d2_raw)} ({status_label})"
                        ),
                        source_record_id=None,
                    )
                )

    events.sort(
        key=lambda c: (
            c.shift_date,
            c.driver_identity.canonical_key,
            c.source_kind,
            c.status,
        )
    )
    return tuple(events)


async def load_performance_data_bundle_in_session(
    session: AsyncSession,
    *,
    window: DateWindow,
    auth_context: AuthContext | None,
    as_of_date: date | None = None,
    include_previous_window: bool = True,
    include_coaching_and_reviews: bool = True,
    seed_defaults: bool = False,
) -> PerformanceDataBundle:
    """Batch-loads all scorecard inputs in a constant, bounded number of SQL queries.

    - Enforces `require_explicit_manager(auth_context)` before any DB query.
    - `seed_defaults=False` read-only default guarantees preview/read paths never mutate DB.
    - ZERO N+1 per-driver fan-out, zero `st.session_state`, zero nested `run_async()`.
    - Reuses canonical schedule aggregation across active, stacked, archived (`id=4`
      unwrapping `archive_map.get("snapshots")`), and `HistoricalCycleRecordORM`, plus
      latest `(created_at, id)` tie-break on per-shift attendance rows.
    """
    ctx = require_explicit_manager(auth_context)
    if not isinstance(window, DateWindow):
        raise TypeError(f"window must be DateWindow, got {type(window).__name__}")

    effective_as_of = as_of_date if as_of_date is not None else get_hub_today()
    prev_window = previous_period_window(window)
    fetch_start = (
        prev_window.start_date if include_previous_window else window.start_date
    )
    start_iso = window.start_date.isoformat()
    end_iso = window.end_date.isoformat()

    # 1. Ranking policy config (read-only unless seed_defaults=True).
    policy_orm = await session.get(RankingPolicyConfigORM, 1)
    if policy_orm is None and seed_defaults:
        now_utc = datetime.now(UTC)
        policy_orm = RankingPolicyConfigORM(
            id=1,
            updated_by=_actor_from_ctx(ctx),
            updated_at=now_utc,
        )
        session.add(policy_orm)
        await session.flush()
    policy, lookback_days, tardy_weight = _policy_from_orm_row(policy_orm)

    # 2. Active roster (scalar projection avoids 3 junction selectinloads!)
    roster_rows = (
        await session.execute(
            select(DriverProfileORM.name, DriverProfileORM.shift_type)
        )
    ).all()
    roster_shift_types: dict[str, str] = {}
    scheduler_display_names: dict[str, str] = {}
    active_keys: set[str] = set()
    for r_name, r_shift in roster_rows:
        clean_name = str(r_name or "").strip()
        if not clean_name:
            continue
        roster_shift_types[clean_name] = str(r_shift or "").strip()
        scheduler_display_names[clean_name.lower()] = clean_name
        active_keys.add(f"scheduler:{clean_name.lower()}")

    # 3. Archived performance-only drivers (strictly distinct from active roster).
    archived_rows = (
        (
            await session.execute(
                select(PerformanceArchivedDriverORM).order_by(
                    PerformanceArchivedDriverORM.id.asc()
                )
            )
        )
        .scalars()
        .all()
    )
    archived_drivers: dict[int, PerformanceArchivedDriverDTO] = {}
    archived_labels: dict[int, tuple[str, str | None]] = {}
    for arch in archived_rows:
        arch_id = int(arch.id)
        archived_drivers[arch_id] = PerformanceArchivedDriverDTO(
            archived_driver_id=arch_id,
            display_label=arch.display_label,
            normalized_label=arch.normalized_label,
            external_samsara_id=arch.samsara_driver_id,
        )
        archived_labels[arch_id] = (arch.display_label, arch.samsara_driver_id)

    # 4. Saved Samsara driver mappings.
    mapping_rows = (
        (
            await session.execute(
                select(SamsaraDriverMappingORM).order_by(
                    SamsaraDriverMappingORM.id.asc()
                )
            )
        )
        .scalars()
        .all()
    )
    mappings = tuple(
        SamsaraDriverMappingDTO(
            mapping_id=int(m.id),
            source_key=m.source_key,
            source_label=m.source_label,
            samsara_driver_id=m.samsara_driver_id,
            scheduler_driver_name=m.scheduler_driver_name,
            archived_driver_id=(
                int(m.archived_driver_id) if m.archived_driver_id is not None else None
            ),
            actor=m.actor,
            version=int(m.version),
        )
        for m in mapping_rows
    )

    # 5. Accepted Samsara shift records across [fetch_start, window.end_date].
    shift_rows = (
        (
            await session.execute(
                select(SamsaraShiftRecordORM)
                .where(
                    SamsaraShiftRecordORM.shift_date >= fetch_start,
                    SamsaraShiftRecordORM.shift_date <= window.end_date,
                )
                .order_by(
                    SamsaraShiftRecordORM.shift_date.asc(),
                    SamsaraShiftRecordORM.id.asc(),
                )
            )
        )
        .scalars()
        .all()
    )
    current_shifts: list[SamsaraShiftRecordDTO] = []
    previous_shifts: list[SamsaraShiftRecordDTO] = []
    for s_row in shift_rows:
        dto = _shift_orm_to_dto(
            s_row,
            archived_labels=archived_labels,
            scheduler_display_names=scheduler_display_names,
        )
        if window.contains(dto.shift_date):
            current_shifts.append(dto)
        elif include_previous_window and prev_window.contains(dto.shift_date):
            previous_shifts.append(dto)

    # 6. Committed CSV 1 driver summaries (excludes preview & rolled_back batches).
    drv_sum_stmt = (
        select(SamsaraDriverSummaryORM)
        .join(
            SamsaraImportBatchORM,
            SamsaraDriverSummaryORM.batch_id == SamsaraImportBatchORM.id,
        )
        .where(
            SamsaraImportBatchORM.status == "committed",
            SamsaraDriverSummaryORM.window_start_date >= fetch_start,
            SamsaraDriverSummaryORM.window_end_date <= window.end_date,
        )
        .order_by(
            SamsaraImportBatchORM.committed_at.desc(),
            SamsaraImportBatchORM.id.desc(),
            SamsaraDriverSummaryORM.id.desc(),
        )
    )
    drv_sum_rows = (await session.execute(drv_sum_stmt)).scalars().all()
    current_driver_summaries: dict[str, SamsaraDriverSummaryDTO] = {}
    previous_driver_summaries: dict[str, SamsaraDriverSummaryDTO] = {}
    for ds_row in drv_sum_rows:
        ds_dto = _driver_summary_orm_to_dto(
            ds_row,
            archived_labels=archived_labels,
            scheduler_display_names=scheduler_display_names,
        )
        if ds_dto.resolved_identity is None:
            continue
        key = ds_dto.resolved_identity.canonical_key
        if ds_dto.reporting_window == window:
            current_driver_summaries.setdefault(key, ds_dto)
        elif include_previous_window and ds_dto.reporting_window == prev_window:
            previous_driver_summaries.setdefault(key, ds_dto)

    # 7. Committed CSV 3 hub summaries overlapping the window.
    hub_sum_stmt = (
        select(SamsaraHubSummaryORM)
        .join(
            SamsaraImportBatchORM,
            SamsaraHubSummaryORM.batch_id == SamsaraImportBatchORM.id,
        )
        .where(
            SamsaraImportBatchORM.status == "committed",
            SamsaraImportBatchORM.window_start_date <= window.end_date,
            SamsaraImportBatchORM.window_end_date >= window.start_date,
        )
        .order_by(
            SamsaraImportBatchORM.committed_at.desc(),
            SamsaraImportBatchORM.id.desc(),
            SamsaraHubSummaryORM.id.asc(),
        )
    )
    hub_sum_rows = (await session.execute(hub_sum_stmt)).scalars().all()
    hub_summaries = tuple(_hub_summary_orm_to_dto(h) for h in hub_sum_rows)

    # 8. Canonical schedule blocks (active assignments + primary/stacked/archived metadata + historical).
    scheduled_slots: dict[tuple[str, str, str], str] = {}
    grid_callout_slots: dict[tuple[str, str, str], tuple[str, str, str]] = {}

    assign_rows = (
        (
            await session.execute(
                select(AssignmentRecordORM).where(
                    AssignmentRecordORM.calendar_date >= start_iso,
                    AssignmentRecordORM.calendar_date <= end_iso,
                )
            )
        )
        .scalars()
        .all()
    )
    for rec in assign_rows:
        cal_iso = str(rec.calendar_date or "")[:10]
        try:
            cal_dt = date.fromisoformat(cal_iso)
        except ValueError:
            continue
        if not window.contains(cal_dt):
            continue
        raw_drv = str(rec.driver or "").strip()
        if not raw_drv or is_synthetic_slot_status(raw_drv):
            continue
        norm_drv = normalize_driver_name(raw_drv).strip()
        if not norm_drv:
            continue
        slot_key = (cal_iso, norm_drv.lower(), normalize_raw_shift(rec.shift))
        scheduled_slots.setdefault(slot_key, norm_drv)

    cycle_cfg = await session.get(CycleDateConfigORM, 1)
    meta_rows = (
        (
            await session.execute(
                select(ActiveScheduleMetadataORM).where(
                    ActiveScheduleMetadataORM.id.in_(
                        (
                            PRIMARY_ACTIVE_META_ID,
                            STACKED_BLOCKS_META_ID,
                            ARCHIVE_SNAPSHOTS_META_ID,
                        )
                    )
                )
            )
        )
        .scalars()
        .all()
    )
    meta_by_id = {int(r.id): r for r in meta_rows}

    primary_meta = meta_by_id.get(PRIMARY_ACTIVE_META_ID)
    if (
        primary_meta is not None
        and cycle_cfg is not None
        and isinstance(primary_meta.grid_lookup_serialized, Mapping)
    ):
        _ingest_grid_slots_for_window(
            primary_meta.grid_lookup_serialized,
            cycle_cfg.week1_start,
            window=window,
            scheduled_slots=scheduled_slots,
            grid_callout_slots=grid_callout_slots,
        )

    stacked_wrapper = _decode_meta_json_payload(meta_by_id.get(STACKED_BLOCKS_META_ID))
    if isinstance(stacked_wrapper, Mapping) and isinstance(
        stacked_wrapper.get("blocks"), list
    ):
        for blk in stacked_wrapper["blocks"]:
            if isinstance(blk, Mapping):
                _ingest_serialized_block_for_window(
                    blk,
                    window=window,
                    scheduled_slots=scheduled_slots,
                    grid_callout_slots=grid_callout_slots,
                )

    ingested_archive_ids: set[str] = set()
    archive_map = _decode_meta_json_payload(meta_by_id.get(ARCHIVE_SNAPSHOTS_META_ID))
    if isinstance(archive_map, Mapping):
        nested_snapshots = archive_map.get("snapshots")
        snapshot_entries: Mapping[str, Any] = (
            nested_snapshots if isinstance(nested_snapshots, Mapping) else archive_map
        )
        for rec_id, snap in snapshot_entries.items():
            if isinstance(snap, Mapping):
                ingested_archive_ids.add(str(rec_id))
                _ingest_serialized_block_for_window(
                    snap,
                    window=window,
                    scheduled_slots=scheduled_slots,
                    grid_callout_slots=grid_callout_slots,
                )

    hist_rows = (
        (
            await session.execute(
                select(HistoricalCycleRecordORM).options(
                    selectinload(HistoricalCycleRecordORM.grid_cell_rows)
                )
            )
        )
        .scalars()
        .all()
    )
    for hist in hist_rows:
        if hist.record_id in ingested_archive_ids:
            continue
        hist_grid: dict[str, str] = (
            {
                f"{c.day_idx}|{c.vehicle_id}|{c.shift}": c.assigned_value
                for c in hist.grid_cell_rows
            }
            if hist.grid_cell_rows
            else dict(hist.grid_lookup_serialized or {})
        )
        if not hist_grid:
            continue
        hist_start = _parse_start_date_from_cycle_label(hist.cycle_label, hist.saved_at)
        _ingest_grid_slots_for_window(
            hist_grid,
            hist_start,
            window=window,
            scheduled_slots=scheduled_slots,
            grid_callout_slots=grid_callout_slots,
        )

    # 9. Authoritative DB call-outs (oldest -> newest so latest (created_at, id) wins).
    callout_events_by_slot: dict[tuple[str, str, str], VerifiedAttendanceEventDTO] = {}
    for slot_key, (drv_disp, veh_str, shift_str) in grid_callout_slots.items():
        cal_iso = slot_key[0]
        display_name = scheduler_display_names.get(drv_disp.lower(), drv_disp)
        callout_events_by_slot[slot_key] = VerifiedAttendanceEventDTO(
            event_kind="callout",
            driver_identity=CanonicalDriverIdentity.for_scheduler(display_name),
            shift_date=date.fromisoformat(cal_iso),
            is_excused=False,
            incident_category="unexcused_callout",
            record_id=None,
            scheduled_vehicle_id=veh_str or None,
            scheduled_shift_key=shift_str or None,
        )

    co_rows = (
        (
            await session.execute(
                select(CallOutRecordORM)
                .where(
                    CallOutRecordORM.calendar_date >= start_iso,
                    CallOutRecordORM.calendar_date <= end_iso,
                )
                .order_by(
                    CallOutRecordORM.created_at.asc(),
                    CallOutRecordORM.id.asc(),
                )
            )
        )
        .scalars()
        .all()
    )
    for co in co_rows:
        cal_iso = str(co.calendar_date or "")[:10]
        try:
            cal_dt = date.fromisoformat(cal_iso)
        except ValueError:
            continue
        if not window.contains(cal_dt):
            continue
        norm_drv = normalize_driver_name(co.driver).strip()
        if not norm_drv:
            continue
        display_name = scheduler_display_names.get(norm_drv.lower(), norm_drv)
        slot_key = (cal_iso, norm_drv.lower(), normalize_raw_shift(co.shift))
        scheduled_slots[slot_key] = display_name
        callout_events_by_slot[slot_key] = VerifiedAttendanceEventDTO(
            event_kind="callout",
            driver_identity=CanonicalDriverIdentity.for_scheduler(display_name),
            shift_date=cal_dt,
            is_excused=bool(co.is_excused),
            incident_category=str(
                co.incident_category
                or ("excused_other" if co.is_excused else "unexcused_callout")
            ),
            record_id=int(co.id),
            scheduled_vehicle_id=co.vehicle or None,
            scheduled_shift_key=co.shift or None,
            scheduled_start_utc=_coerce_db_utc_datetime(co.scheduled_start_time),
            cancelled_at_utc=_coerce_db_utc_datetime(co.cancelled_at),
            notice_minutes=(
                int(co.notice_minutes) if co.notice_minutes is not None else None
            ),
            notes=co.notes or None,
        )

    # 10. Authoritative DB tardiness records (oldest -> newest so latest (created_at, id) wins).
    tardy_events_by_slot: dict[tuple[str, str, str], VerifiedAttendanceEventDTO] = {}
    td_rows = (
        (
            await session.execute(
                select(TardinessRecordORM)
                .where(
                    TardinessRecordORM.calendar_date >= start_iso,
                    TardinessRecordORM.calendar_date <= end_iso,
                )
                .order_by(
                    TardinessRecordORM.created_at.asc(),
                    TardinessRecordORM.id.asc(),
                )
            )
        )
        .scalars()
        .all()
    )
    for td in td_rows:
        cal_iso = str(td.calendar_date or "")[:10]
        try:
            cal_dt = date.fromisoformat(cal_iso)
        except ValueError:
            continue
        if not window.contains(cal_dt):
            continue
        norm_drv = normalize_driver_name(td.driver).strip()
        if not norm_drv:
            continue
        display_name = scheduler_display_names.get(norm_drv.lower(), norm_drv)
        slot_key = (cal_iso, norm_drv.lower(), normalize_raw_shift(td.shift))
        scheduled_slots.setdefault(slot_key, display_name)
        tardy_events_by_slot[slot_key] = VerifiedAttendanceEventDTO(
            event_kind="tardiness",
            driver_identity=CanonicalDriverIdentity.for_scheduler(display_name),
            shift_date=cal_dt,
            is_excused=bool(td.is_excused),
            incident_category=str(
                td.incident_category
                or ("excused_tardy" if td.is_excused else "unexcused_tardy")
            ),
            record_id=int(td.id),
            scheduled_vehicle_id=td.vehicle or None,
            scheduled_shift_key=td.shift or None,
            scheduled_start_utc=_coerce_db_utc_datetime(td.scheduled_start_time),
            actual_arrival_utc=_coerce_db_utc_datetime(td.actual_arrival_time),
            minutes_late=(
                int(td.minutes_late) if td.minutes_late is not None else None
            ),
            notes=td.notes or None,
        )

    scheduled_counts_by_driver: dict[str, int] = {}
    for _cal_iso, drv_lower, _base_shift in scheduled_slots:
        canon_key = f"scheduler:{drv_lower}"
        scheduled_counts_by_driver[canon_key] = (
            scheduled_counts_by_driver.get(canon_key, 0) + 1
        )

    attendance_events = tuple(
        sorted(
            [*callout_events_by_slot.values(), *tardy_events_by_slot.values()],
            key=lambda e: (
                e.shift_date,
                e.driver_identity.canonical_key,
                e.event_kind,
                e.record_id or 0,
            ),
        )
    )

    # 11. Swap / PTO / giveaway requests (NEVER counted as proven absences).
    swap_rows = (
        (
            await session.execute(
                select(SwapRequest).order_by(
                    SwapRequest.submittedAt.asc(), SwapRequest.id.asc()
                )
            )
        )
        .scalars()
        .all()
    )
    swap_cancellations = _extract_swap_cancellations_for_window(
        swap_rows,
        window=window,
        scheduler_display_names=scheduler_display_names,
    )

    # 12. Active performance exceptions across [fetch_start, window.end_date].
    exc_rows = (
        (
            await session.execute(
                select(PerformanceExceptionORM)
                .where(
                    PerformanceExceptionORM.is_active.is_(True),
                    PerformanceExceptionORM.shift_date >= fetch_start,
                    PerformanceExceptionORM.shift_date <= window.end_date,
                )
                .order_by(
                    PerformanceExceptionORM.shift_date.asc(),
                    PerformanceExceptionORM.id.asc(),
                )
            )
        )
        .scalars()
        .all()
    )
    current_exceptions: list[PerformanceExceptionDTO] = []
    previous_exceptions: list[PerformanceExceptionDTO] = []
    for e_row in exc_rows:
        e_dto = _exception_orm_to_dto(
            e_row,
            archived_labels=archived_labels,
            scheduler_display_names=scheduler_display_names,
        )
        if window.contains(e_dto.shift_date):
            current_exceptions.append(e_dto)
        elif include_previous_window and prev_window.contains(e_dto.shift_date):
            previous_exceptions.append(e_dto)

    # 13. Coaching records & immutable review snapshots (optional for ranking-only reads).
    coaching_records: tuple[DriverCoachingRecordDTO, ...] = ()
    review_snapshots: tuple[PerformanceReviewSnapshotDTO, ...] = ()
    if include_coaching_and_reviews:
        review_rows = (
            (
                await session.execute(
                    select(PerformanceReviewSnapshotORM).order_by(
                        PerformanceReviewSnapshotORM.as_of_date.desc(),
                        PerformanceReviewSnapshotORM.id.desc(),
                    )
                )
            )
            .scalars()
            .all()
        )
        attached_by_coaching_id: dict[int, int] = {}
        review_dtos: list[PerformanceReviewSnapshotDTO] = []
        for rev in review_rows:
            rev_dto = _review_snapshot_orm_to_dto(
                rev,
                archived_labels=archived_labels,
                scheduler_display_names=scheduler_display_names,
            )
            review_dtos.append(rev_dto)
            if rev.coaching_record_id is not None:
                attached_by_coaching_id.setdefault(
                    int(rev.coaching_record_id), int(rev.id)
                )
        review_snapshots = tuple(review_dtos)

        coaching_rows = (
            (
                await session.execute(
                    select(DriverCoachingRecordORM).order_by(
                        DriverCoachingRecordORM.coaching_date.desc(),
                        DriverCoachingRecordORM.id.desc(),
                    )
                )
            )
            .scalars()
            .all()
        )
        coaching_records = tuple(
            _coaching_orm_to_dto(
                c,
                archived_labels=archived_labels,
                scheduler_display_names=scheduler_display_names,
                attached_review_snapshot_id=attached_by_coaching_id.get(int(c.id)),
            )
            for c in coaching_rows
        )

    return PerformanceDataBundle(
        window=window,
        previous_window=prev_window,
        as_of_date=effective_as_of,
        policy=policy,
        lookback_days=lookback_days,
        tardy_weight=tardy_weight,
        roster_shift_types=roster_shift_types,
        active_driver_keys=frozenset(active_keys),
        archived_drivers=archived_drivers,
        mappings=mappings,
        current_shifts=tuple(current_shifts),
        previous_shifts=tuple(previous_shifts),
        current_driver_summaries=current_driver_summaries,
        previous_driver_summaries=previous_driver_summaries,
        hub_summaries=hub_summaries,
        scheduled_counts_by_driver=scheduled_counts_by_driver,
        attendance_events=attendance_events,
        swap_cancellations=swap_cancellations,
        current_exceptions=tuple(current_exceptions),
        previous_exceptions=tuple(previous_exceptions),
        coaching_records=coaching_records,
        review_snapshots=review_snapshots,
    )


async def load_scorecard_ranking_inputs_in_session(
    session: AsyncSession,
    *,
    drivers: Sequence[DriverProfile],
    auth_context: AuthContext | None,
    as_of_date: date | None = None,
    lookback_days: int | None = None,
    policy_override: PerformancePolicyConfig | None = None,
    tardy_weight_override: float | None = None,
) -> tuple[PerformancePolicyConfig, dict[str, ScorecardMetricInputsDTO]]:
    """Same-session read-only adapter supplying `ScorecardMetricInputsDTO` for Wave 5 ranking.

    - Enforces `require_explicit_manager(auth_context)` before any DB query.
    - Uses `seed_defaults=False` read-only queries (never mutates DB).
    - Evaluates ONLY the supplied active `drivers` (archived drivers are never ranked).
    - Zero imports of `src.ranking_store`, `src.ranking_engine`, or `src.performance_service`.
    """
    ctx = require_explicit_manager(auth_context)
    end_dt = as_of_date if as_of_date is not None else get_hub_today()

    policy_orm = await session.get(RankingPolicyConfigORM, 1)
    db_policy, db_lookback, db_tardy_weight = _policy_from_orm_row(policy_orm)
    effective_policy = policy_override if policy_override is not None else db_policy
    effective_lookback = (
        max(1, int(lookback_days))
        if lookback_days is not None
        else max(1, int(db_lookback))
    )
    effective_tardy_weight = (
        float(tardy_weight_override)
        if tardy_weight_override is not None
        else float(db_tardy_weight)
    )

    driver_list = list(drivers)
    if not driver_list:
        return (effective_policy, {})

    window = DateWindow(
        start_date=end_dt - timedelta(days=effective_lookback - 1),
        end_date=end_dt,
    )
    bundle = await load_performance_data_bundle_in_session(
        session,
        window=window,
        auth_context=ctx,
        as_of_date=end_dt,
        include_previous_window=False,
        include_coaching_and_reviews=False,
        seed_defaults=False,
    )

    shifts_by_key: dict[str, list[SamsaraShiftRecordDTO]] = {}
    for shift in bundle.current_shifts:
        shifts_by_key.setdefault(shift.driver_identity.canonical_key, []).append(shift)

    excs_by_key: dict[str, list[PerformanceExceptionDTO]] = {}
    for exc in bundle.current_exceptions:
        excs_by_key.setdefault(exc.driver_identity.canonical_key, []).append(exc)

    result: dict[str, ScorecardMetricInputsDTO] = {}
    for drv in driver_list:
        ident = CanonicalDriverIdentity.for_scheduler(drv.name)
        c_key = ident.canonical_key
        d_shifts = shifts_by_key.get(c_key, [])
        d_excs = excs_by_key.get(c_key, [])
        prod = reduce_productivity(
            d_shifts,
            exceptions=d_excs,
            policy=effective_policy,
            window=window,
        )
        att = reduce_attendance(
            ident,
            total_scheduled_shifts=bundle.scheduled_counts_by_driver.get(c_key, 0),
            attendance_events=bundle.attendance_events,
            exceptions=d_excs,
            swap_cancellations=bundle.swap_cancellations,
            window=window,
            tardy_weight=effective_tardy_weight,
        )
        safety = resolve_driver_speeding(
            d_shifts,
            window=window,
            driver_summary=bundle.current_driver_summaries.get(c_key),
        )
        result[drv.name] = build_scorecard_metric_inputs(
            drv.name,
            prod,
            att,
            safety,
            policy=effective_policy,
        )
    return (effective_policy, result)


async def list_import_batches_in_session(
    session: AsyncSession,
    *,
    auth_context: AuthContext | None,
    status: str | None = None,
    limit: int = 50,
) -> tuple[SamsaraImportBatchSummaryDTO, ...]:
    """Lists sanitized Samsara import batch history rows (newest first)."""
    require_explicit_manager(auth_context)
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError(f"limit must be a positive int, got {limit!r}")

    stmt = select(SamsaraImportBatchORM)
    if status is not None and status.strip():
        stmt = stmt.where(SamsaraImportBatchORM.status == status.strip().lower())
    stmt = stmt.order_by(
        SamsaraImportBatchORM.created_at.desc(),
        SamsaraImportBatchORM.id.desc(),
    ).limit(int(limit))

    rows = (await session.execute(stmt)).scalars().all()
    return tuple(
        SamsaraImportBatchSummaryDTO(
            batch_id=int(b.id),
            status=b.status,
            window=DateWindow(
                start_date=b.window_start_date,
                end_date=b.window_end_date,
            ),
            source_basenames=tuple(str(x) for x in (b.source_basenames_json or ())),
            content_set_digest=b.content_set_digest,
            preview_digest=b.preview_digest,
            inserted_shift_count=int(b.inserted_shift_count),
            updated_shift_count=int(b.updated_shift_count),
            unchanged_shift_count=int(b.unchanged_shift_count),
            skipped_shift_count=int(b.skipped_shift_count),
            actor=b.actor,
            created_at_utc=_coerce_db_utc_datetime(b.created_at),
            committed_at_utc=_coerce_db_utc_datetime(b.committed_at),
            rolled_back_at_utc=_coerce_db_utc_datetime(b.rolled_back_at),
            rolled_back_by=b.rolled_back_by,
            version=int(b.version),
        )
        for b in rows
    )


async def list_unified_incidents_in_session(
    session: AsyncSession,
    *,
    auth_context: AuthContext | None,
    window: DateWindow | None = None,
    driver_key: str | None = None,
    include_inactive: bool = False,
) -> tuple[UnifiedIncidentRecordDTO, ...]:
    """Lists verified call-outs, verified tardies, and manual performance exceptions together."""
    require_explicit_manager(auth_context)
    archived_labels, scheduler_display_names = await _load_identity_display_lookups(
        session
    )
    clean_driver_key = driver_key.strip() if driver_key and driver_key.strip() else None

    items: list[UnifiedIncidentRecordDTO] = []

    # 1. Performance exceptions (all or active-only).
    exc_stmt = select(PerformanceExceptionORM)
    if not include_inactive:
        exc_stmt = exc_stmt.where(PerformanceExceptionORM.is_active.is_(True))
    if clean_driver_key is not None:
        exc_stmt = exc_stmt.where(
            PerformanceExceptionORM.canonical_driver_key == clean_driver_key
        )
    if window is not None:
        exc_stmt = exc_stmt.where(
            PerformanceExceptionORM.shift_date >= window.start_date,
            PerformanceExceptionORM.shift_date <= window.end_date,
        )
    exc_rows = (await session.execute(exc_stmt)).scalars().all()
    for row in exc_rows:
        dto = _exception_orm_to_dto(
            row,
            archived_labels=archived_labels,
            scheduler_display_names=scheduler_display_names,
        )
        assert dto.exception_id is not None
        items.append(
            UnifiedIncidentRecordDTO(
                source_kind="performance_exception",
                record_id=dto.exception_id,
                driver_identity=dto.driver_identity,
                shift_date=dto.shift_date,
                category=dto.category.value,
                is_excused=dto.is_excused,
                is_active=dto.is_active,
                notes=dto.notes or "",
                scheduled_vehicle_id=dto.scheduled_vehicle_id,
                scheduled_shift_key=dto.scheduled_shift_key,
                linked_shift_record_id=dto.linked_shift_record_id,
                linked_logical_shift_key=dto.linked_logical_shift_key,
                duration_minutes=dto.duration_minutes,
                custom_reason=dto.custom_reason,
                exclusion_flags=dto.exclusion_flags,
                version=dto.version,
                created_at_utc=dto.created_at_utc,
                updated_at_utc=dto.updated_at_utc,
            )
        )

    # Attendance ledgers belong strictly to scheduler-identity drivers.
    include_attendance = clean_driver_key is None or clean_driver_key.startswith(
        "scheduler:"
    )
    if include_attendance:
        co_stmt = select(CallOutRecordORM)
        td_stmt = select(TardinessRecordORM)
        if window is not None:
            start_iso = window.start_date.isoformat()
            end_iso = window.end_date.isoformat()
            co_stmt = co_stmt.where(
                CallOutRecordORM.calendar_date >= start_iso,
                CallOutRecordORM.calendar_date <= end_iso,
            )
            td_stmt = td_stmt.where(
                TardinessRecordORM.calendar_date >= start_iso,
                TardinessRecordORM.calendar_date <= end_iso,
            )

        co_rows = (await session.execute(co_stmt)).scalars().all()
        for co in co_rows:
            norm_drv = normalize_driver_name(co.driver).strip()
            if not norm_drv:
                continue
            display_name = scheduler_display_names.get(norm_drv.lower(), norm_drv)
            ident = CanonicalDriverIdentity.for_scheduler(display_name)
            if clean_driver_key is not None and ident.canonical_key != clean_driver_key:
                continue
            try:
                s_dt = date.fromisoformat(str(co.calendar_date)[:10])
            except ValueError:
                continue
            items.append(
                UnifiedIncidentRecordDTO(
                    source_kind="callout",
                    record_id=int(co.id),
                    driver_identity=ident,
                    shift_date=s_dt,
                    category=str(co.incident_category),
                    is_excused=bool(co.is_excused),
                    is_active=True,
                    notes=co.notes or "",
                    scheduled_vehicle_id=co.vehicle or None,
                    scheduled_shift_key=co.shift or None,
                    notice_minutes=(
                        int(co.notice_minutes)
                        if co.notice_minutes is not None
                        else None
                    ),
                    created_at_utc=_coerce_db_utc_datetime(co.created_at),
                    updated_at_utc=_coerce_db_utc_datetime(co.created_at),
                )
            )

        td_rows = (await session.execute(td_stmt)).scalars().all()
        for td in td_rows:
            norm_drv = normalize_driver_name(td.driver).strip()
            if not norm_drv:
                continue
            display_name = scheduler_display_names.get(norm_drv.lower(), norm_drv)
            ident = CanonicalDriverIdentity.for_scheduler(display_name)
            if clean_driver_key is not None and ident.canonical_key != clean_driver_key:
                continue
            try:
                s_dt = date.fromisoformat(str(td.calendar_date)[:10])
            except ValueError:
                continue
            items.append(
                UnifiedIncidentRecordDTO(
                    source_kind="tardiness",
                    record_id=int(td.id),
                    driver_identity=ident,
                    shift_date=s_dt,
                    category=str(td.incident_category),
                    is_excused=bool(td.is_excused),
                    is_active=True,
                    notes=td.notes or "",
                    scheduled_vehicle_id=td.vehicle or None,
                    scheduled_shift_key=td.shift or None,
                    minutes_late=(
                        int(td.minutes_late) if td.minutes_late is not None else None
                    ),
                    created_at_utc=_coerce_db_utc_datetime(td.created_at),
                    updated_at_utc=_coerce_db_utc_datetime(td.created_at),
                )
            )

    items.sort(
        key=lambda i: (
            i.shift_date,
            i.driver_identity.display_label.lower(),
            i.source_kind,
            i.record_id,
        ),
        reverse=True,
    )
    return tuple(items)


# ==============================================================================
# 5. COACHING RECORDS & IMMUTABLE PERFORMANCE REVIEW SNAPSHOTS (TASK 18)
# ==============================================================================


def _coerce_coaching_status(status: CoachingStatus | str) -> CoachingStatus:
    if isinstance(status, CoachingStatus):
        return status
    if isinstance(status, str):
        cleaned = status.strip()
        try:
            return CoachingStatus(cleaned)
        except ValueError as exc:
            raise ValueError(
                f"Invalid coaching completion status {status!r}; expected one of "
                f"{[s.value for s in CoachingStatus]}."
            ) from exc
    raise TypeError(
        f"status must be CoachingStatus or str, got {type(status).__name__}"
    )


def _validate_coaching_dates(
    coaching_date: date,
    follow_up_date: date | None,
) -> tuple[date, date | None]:
    if not isinstance(coaching_date, date) or isinstance(coaching_date, datetime):
        raise TypeError(
            f"coaching_date must be datetime.date, got {type(coaching_date).__name__}"
        )
    if follow_up_date is not None:
        if not isinstance(follow_up_date, date) or isinstance(follow_up_date, datetime):
            raise TypeError(
                "follow_up_date must be datetime.date or None, "
                f"got {type(follow_up_date).__name__}"
            )
        if follow_up_date < coaching_date:
            raise ValueError(
                f"follow_up_date ({follow_up_date.isoformat()}) cannot precede "
                f"coaching_date ({coaching_date.isoformat()})."
            )
    return coaching_date, follow_up_date


async def create_coaching_record_in_session(
    session: AsyncSession,
    *,
    driver_identity: CanonicalDriverIdentity | str,
    coaching_date: date,
    agreed_objectives: str,
    auth_context: AuthContext | None,
    manager_notes: str = "",
    follow_up_date: date | None = None,
    status: CoachingStatus | str = CoachingStatus.OPEN,
) -> DriverCoachingRecordDTO:
    """Creates a Manager-only dated 1-on-1 coaching record (flushes only)."""
    ctx = require_explicit_manager(auth_context)
    c_date, f_date = _validate_coaching_dates(coaching_date, follow_up_date)
    clean_objectives = _clean_optional_str(agreed_objectives, "agreed_objectives")
    if clean_objectives is None:
        raise ValueError("agreed_objectives must be non-empty.")
    if not isinstance(manager_notes, str):
        raise TypeError(
            f"manager_notes must be str, got {type(manager_notes).__name__}"
        )
    clean_notes = manager_notes.strip()
    coerced_status = _coerce_coaching_status(status)

    archived_labels, scheduler_display_names = await _load_identity_display_lookups(
        session
    )
    identity = coerce_driver_identity(
        driver_identity,
        archived_labels=archived_labels,
        scheduler_display_names=scheduler_display_names,
    )
    if (
        identity.kind is DriverIdentityKind.ARCHIVED
        and identity.archived_driver_id is not None
        and identity.archived_driver_id not in archived_labels
    ):
        archived_labels[identity.archived_driver_id] = (
            identity.display_label,
            identity.external_samsara_id,
        )

    actor = _actor_from_ctx(ctx)
    now_utc = datetime.now(UTC)

    row = DriverCoachingRecordORM(
        canonical_driver_key=identity.canonical_key,
        coaching_date=c_date,
        agreed_objectives=clean_objectives,
        manager_notes=clean_notes,
        follow_up_date=f_date,
        completion_status=coerced_status.value,
        created_by=actor,
        updated_by=actor,
        created_at=now_utc,
        updated_at=now_utc,
        version=1,
    )
    session.add(row)
    await session.flush()

    return _coaching_orm_to_dto(
        row,
        archived_labels=archived_labels,
        scheduler_display_names=scheduler_display_names,
        attached_review_snapshot_id=None,
    )


async def get_coaching_record_in_session(
    session: AsyncSession,
    coaching_id: int,
    *,
    auth_context: AuthContext | None,
) -> DriverCoachingRecordDTO | None:
    """Reads a single Manager-only coaching record by ID with any attached review ID."""
    require_explicit_manager(auth_context)
    if (
        isinstance(coaching_id, bool)
        or not isinstance(coaching_id, int)
        or coaching_id < 1
    ):
        raise ValueError(f"coaching_id must be a positive int, got {coaching_id!r}")

    row = await session.get(DriverCoachingRecordORM, int(coaching_id))
    if row is None:
        return None

    attached_rev_id = (
        await session.execute(
            select(PerformanceReviewSnapshotORM.id)
            .where(PerformanceReviewSnapshotORM.coaching_record_id == int(coaching_id))
            .order_by(PerformanceReviewSnapshotORM.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    archived_labels, scheduler_display_names = await _load_identity_display_lookups(
        session
    )
    return _coaching_orm_to_dto(
        row,
        archived_labels=archived_labels,
        scheduler_display_names=scheduler_display_names,
        attached_review_snapshot_id=(
            int(attached_rev_id) if attached_rev_id is not None else None
        ),
    )


async def list_coaching_records_in_session(
    session: AsyncSession,
    *,
    auth_context: AuthContext | None,
    driver_key: str | None = None,
) -> tuple[DriverCoachingRecordDTO, ...]:
    """Lists Manager-only coaching records newest-first, annotated with attached review IDs."""
    require_explicit_manager(auth_context)

    stmt = select(DriverCoachingRecordORM)
    if driver_key is not None and driver_key.strip():
        stmt = stmt.where(
            DriverCoachingRecordORM.canonical_driver_key == driver_key.strip()
        )
    stmt = stmt.order_by(
        DriverCoachingRecordORM.coaching_date.desc(),
        DriverCoachingRecordORM.id.desc(),
    )
    rows = (await session.execute(stmt)).scalars().all()
    if not rows:
        return ()

    coaching_ids = [int(r.id) for r in rows]
    rev_links = (
        await session.execute(
            select(
                PerformanceReviewSnapshotORM.coaching_record_id,
                PerformanceReviewSnapshotORM.id,
            )
            .where(PerformanceReviewSnapshotORM.coaching_record_id.in_(coaching_ids))
            .order_by(PerformanceReviewSnapshotORM.id.desc())
        )
    ).all()
    attached_map: dict[int, int] = {}
    for c_id, r_id in rev_links:
        if c_id is not None:
            attached_map.setdefault(int(c_id), int(r_id))

    archived_labels, scheduler_display_names = await _load_identity_display_lookups(
        session
    )
    return tuple(
        _coaching_orm_to_dto(
            r,
            archived_labels=archived_labels,
            scheduler_display_names=scheduler_display_names,
            attached_review_snapshot_id=attached_map.get(int(r.id)),
        )
        for r in rows
    )


async def update_coaching_record_in_session(
    session: AsyncSession,
    coaching_id: int,
    *,
    expected_version: int,
    auth_context: AuthContext | None,
    coaching_date: date | None = None,
    agreed_objectives: str | None = None,
    manager_notes: Any = _UNSET,
    follow_up_date: Any = _UNSET,
    status: CoachingStatus | str | None = None,
) -> DriverCoachingRecordDTO:
    """Optimistically locked update of a Manager-only coaching record (flushes only)."""
    ctx = require_explicit_manager(auth_context)
    exp_ver = _validate_expected_version(expected_version)
    if (
        isinstance(coaching_id, bool)
        or not isinstance(coaching_id, int)
        or coaching_id < 1
    ):
        raise ValueError(f"coaching_id must be a positive int, got {coaching_id!r}")

    stmt = (
        select(DriverCoachingRecordORM)
        .where(DriverCoachingRecordORM.id == int(coaching_id))
        .with_for_update()
    )
    row = (await session.execute(stmt)).scalars().first()
    if row is None:
        raise PerformanceNotFoundError(f"Coaching record id={coaching_id} not found.")
    if int(row.version) != exp_ver:
        raise PerformanceConflictError(
            f"Stale version for coaching record id={coaching_id}: "
            f"expected version {exp_ver}, current version is {row.version}."
        )

    new_c_date = coaching_date if coaching_date is not None else row.coaching_date
    new_f_date = follow_up_date if follow_up_date is not _UNSET else row.follow_up_date
    validated_c_date, validated_f_date = _validate_coaching_dates(
        new_c_date, new_f_date
    )

    if agreed_objectives is not None:
        clean_obj = _clean_optional_str(agreed_objectives, "agreed_objectives")
        if clean_obj is None:
            raise ValueError("agreed_objectives must be non-empty.")
        row.agreed_objectives = clean_obj

    if manager_notes is not _UNSET:
        if not isinstance(manager_notes, str):
            raise TypeError(
                f"manager_notes must be str, got {type(manager_notes).__name__}"
            )
        row.manager_notes = manager_notes.strip()

    if status is not None:
        row.completion_status = _coerce_coaching_status(status).value

    actor = _actor_from_ctx(ctx)
    now_utc = datetime.now(UTC)

    row.coaching_date = validated_c_date
    row.follow_up_date = validated_f_date
    row.version = int(row.version) + 1
    row.updated_by = actor
    row.updated_at = now_utc

    await session.flush()

    attached_rev_id = (
        await session.execute(
            select(PerformanceReviewSnapshotORM.id)
            .where(PerformanceReviewSnapshotORM.coaching_record_id == int(coaching_id))
            .order_by(PerformanceReviewSnapshotORM.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    archived_labels, scheduler_display_names = await _load_identity_display_lookups(
        session
    )
    return _coaching_orm_to_dto(
        row,
        archived_labels=archived_labels,
        scheduler_display_names=scheduler_display_names,
        attached_review_snapshot_id=(
            int(attached_rev_id) if attached_rev_id is not None else None
        ),
    )


async def create_review_snapshot_in_session(
    session: AsyncSession,
    *,
    driver_identity: CanonicalDriverIdentity | str,
    as_of_date: date,
    window: DateWindow,
    kpi_payload: Mapping[str, Any],
    eligibility_payload: Mapping[str, Any],
    auth_context: AuthContext | None,
    source_batch_ids: Sequence[int] = (),
    coaching_record_id: int | None = None,
    as_of_utc: datetime | None = None,
) -> PerformanceReviewSnapshotDTO:
    """Appends one strictly immutable `performance_review_snapshots` row (flushes only).

    Historical review snapshots have NO update or overwrite operation.
    """
    ctx = require_explicit_manager(auth_context)
    if not isinstance(as_of_date, date) or isinstance(as_of_date, datetime):
        raise TypeError(
            f"as_of_date must be datetime.date, got {type(as_of_date).__name__}"
        )
    if not isinstance(window, DateWindow):
        raise TypeError(f"window must be DateWindow, got {type(window).__name__}")
    if not isinstance(kpi_payload, Mapping):
        raise TypeError("kpi_payload must be a Mapping.")
    if not isinstance(eligibility_payload, Mapping):
        raise TypeError("eligibility_payload must be a Mapping.")

    clean_batch_ids: list[int] = []
    for b_id in source_batch_ids:
        if isinstance(b_id, bool) or not isinstance(b_id, int) or b_id < 1:
            raise ValueError(
                f"source_batch_ids entries must be positive ints, got {b_id!r}"
            )
        if b_id not in clean_batch_ids:
            clean_batch_ids.append(int(b_id))
    clean_batch_ids.sort()

    archived_labels, scheduler_display_names = await _load_identity_display_lookups(
        session
    )
    identity = coerce_driver_identity(
        driver_identity,
        archived_labels=archived_labels,
        scheduler_display_names=scheduler_display_names,
    )
    if (
        identity.kind is DriverIdentityKind.ARCHIVED
        and identity.archived_driver_id is not None
        and identity.archived_driver_id not in archived_labels
    ):
        archived_labels[identity.archived_driver_id] = (
            identity.display_label,
            identity.external_samsara_id,
        )

    resolved_coaching_id: int | None = None
    if coaching_record_id is not None:
        if (
            isinstance(coaching_record_id, bool)
            or not isinstance(coaching_record_id, int)
            or coaching_record_id < 1
        ):
            raise ValueError(
                f"coaching_record_id must be a positive int, got {coaching_record_id!r}"
            )
        coaching_row = await session.get(
            DriverCoachingRecordORM, int(coaching_record_id)
        )
        if coaching_row is None:
            raise PerformanceNotFoundError(
                f"Coaching record id={coaching_record_id} not found."
            )
        if coaching_row.canonical_driver_key != identity.canonical_key:
            raise ValueError(
                f"Coaching record id={coaching_record_id} belongs to "
                f"{coaching_row.canonical_driver_key!r}, not {identity.canonical_key!r}."
            )
        resolved_coaching_id = int(coaching_record_id)

    now_utc = (
        _normalize_aware_utc_datetime(as_of_utc, "as_of_utc")
        if as_of_utc is not None
        else datetime.now(UTC)
    )
    assert now_utc is not None
    actor = _actor_from_ctx(ctx)

    payload_json: dict[str, Any] = {
        "driver_display_label": identity.display_label,
        "as_of_utc": now_utc.isoformat(),
        "source_batch_ids": clean_batch_ids,
        "kpi_payload": dict(kpi_payload),
        "eligibility_payload": dict(eligibility_payload),
    }

    snap_orm = PerformanceReviewSnapshotORM(
        canonical_driver_key=identity.canonical_key,
        as_of_date=as_of_date,
        window_start_date=window.start_date,
        window_end_date=window.end_date,
        actor=actor,
        snapshot_payload_json=payload_json,
        coaching_record_id=resolved_coaching_id,
        created_at=now_utc,
    )
    session.add(snap_orm)
    await session.flush()

    return _review_snapshot_orm_to_dto(
        snap_orm,
        archived_labels=archived_labels,
        scheduler_display_names=scheduler_display_names,
    )


async def get_review_snapshot_in_session(
    session: AsyncSession,
    snapshot_id: int,
    *,
    auth_context: AuthContext | None,
) -> PerformanceReviewSnapshotDTO | None:
    """Reads a single frozen historical `PerformanceReviewSnapshotDTO` by ID."""
    require_explicit_manager(auth_context)
    if (
        isinstance(snapshot_id, bool)
        or not isinstance(snapshot_id, int)
        or snapshot_id < 1
    ):
        raise ValueError(f"snapshot_id must be a positive int, got {snapshot_id!r}")

    row = await session.get(PerformanceReviewSnapshotORM, int(snapshot_id))
    if row is None:
        return None
    archived_labels, scheduler_display_names = await _load_identity_display_lookups(
        session
    )
    return _review_snapshot_orm_to_dto(
        row,
        archived_labels=archived_labels,
        scheduler_display_names=scheduler_display_names,
    )


async def list_review_snapshots_in_session(
    session: AsyncSession,
    *,
    auth_context: AuthContext | None,
    driver_key: str | None = None,
) -> tuple[PerformanceReviewSnapshotDTO, ...]:
    """Lists frozen historical `PerformanceReviewSnapshotDTO` rows newest-first."""
    require_explicit_manager(auth_context)

    stmt = select(PerformanceReviewSnapshotORM)
    if driver_key is not None and driver_key.strip():
        stmt = stmt.where(
            PerformanceReviewSnapshotORM.canonical_driver_key == driver_key.strip()
        )
    stmt = stmt.order_by(
        PerformanceReviewSnapshotORM.as_of_date.desc(),
        PerformanceReviewSnapshotORM.id.desc(),
    )
    rows = (await session.execute(stmt)).scalars().all()
    if not rows:
        return ()

    archived_labels, scheduler_display_names = await _load_identity_display_lookups(
        session
    )
    return tuple(
        _review_snapshot_orm_to_dto(
            r,
            archived_labels=archived_labels,
            scheduler_display_names=scheduler_display_names,
        )
        for r in rows
    )


__all__ = [
    "VALID_EXCEPTION_UPDATE_ACTIONS",
    "PerformanceArchivedDriverDTO",
    "PerformanceConflictError",
    "PerformanceDataBundle",
    "PerformanceImmutableError",
    "PerformanceNotFoundError",
    "SamsaraDriverMappingDTO",
    "SamsaraImportBatchSummaryDTO",
    "UnifiedIncidentRecordDTO",
    "append_exception_audit_log_in_session",
    "coerce_driver_identity",
    "create_coaching_record_in_session",
    "create_performance_exception_in_session",
    "create_review_snapshot_in_session",
    "get_coaching_record_in_session",
    "get_performance_exception_in_session",
    "get_performance_policy_in_session",
    "get_review_snapshot_in_session",
    "list_coaching_records_in_session",
    "list_exception_audit_logs_in_session",
    "list_import_batches_in_session",
    "list_performance_exceptions_in_session",
    "list_review_snapshots_in_session",
    "list_unified_incidents_in_session",
    "load_performance_data_bundle_in_session",
    "load_scorecard_ranking_inputs_in_session",
    "parse_canonical_driver_identity",
    "soft_delete_performance_exception_in_session",
    "update_coaching_record_in_session",
    "update_performance_exception_in_session",
]
