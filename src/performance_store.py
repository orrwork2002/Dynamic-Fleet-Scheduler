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

import logging
from collections.abc import Mapping
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth import AuthContext, require_explicit_manager
from src.database import (
    DriverProfileORM,
    PerformanceArchivedDriverORM,
    PerformanceExceptionAuditLogORM,
    PerformanceExceptionORM,
    SamsaraShiftRecordORM,
)
from src.models import normalize_driver_name
from src.performance_models import (
    VALID_EXCEPTION_AUDIT_ACTIONS,
    CanonicalDriverIdentity,
    DateWindow,
    DriverIdentityKind,
    ExceptionExclusionFlags,
    PerformanceExceptionAuditDTO,
    PerformanceExceptionCategory,
    PerformanceExceptionDTO,
)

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

    resolved_shift_id: int | None = None
    if linked_shift_record_id is not None:
        if isinstance(linked_shift_record_id, bool) or not isinstance(
            linked_shift_record_id, int
        ):
            raise TypeError("linked_shift_record_id must be an int or None.")
        if linked_shift_record_id < 1:
            raise ValueError("linked_shift_record_id must be >= 1.")
        resolved_shift_id = int(linked_shift_record_id)

    resolved_logical_key = _clean_optional_str(
        linked_logical_shift_key, "linked_logical_shift_key"
    )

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

    # Auto-resolve durable logical_shift_key when linked_shift_record_id is supplied.
    if resolved_shift_id is not None:
        shift_row = await session.get(SamsaraShiftRecordORM, resolved_shift_id)
        if shift_row is None:
            raise PerformanceNotFoundError(
                f"Linked samsara_shift_records id={resolved_shift_id} not found."
            )
        if shift_row.canonical_driver_key != identity.canonical_key:
            raise ValueError(
                f"Linked shift id={resolved_shift_id} belongs to "
                f"{shift_row.canonical_driver_key!r}, not {identity.canonical_key!r}."
            )
        if resolved_logical_key is None:
            resolved_logical_key = shift_row.natural_shift_key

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

    if linked_shift_record_id is not _UNSET:
        if linked_shift_record_id is None:
            row.samsara_shift_record_id = None
        else:
            if isinstance(linked_shift_record_id, bool) or not isinstance(
                linked_shift_record_id, int
            ):
                raise TypeError("linked_shift_record_id must be int or None.")
            if linked_shift_record_id < 1:
                raise ValueError("linked_shift_record_id must be >= 1.")
            shift_row = await session.get(
                SamsaraShiftRecordORM, int(linked_shift_record_id)
            )
            if shift_row is None:
                raise PerformanceNotFoundError(
                    f"Linked samsara_shift_records id={linked_shift_record_id} not found."
                )
            if shift_row.canonical_driver_key != row.canonical_driver_key:
                raise ValueError(
                    f"Linked shift id={linked_shift_record_id} belongs to "
                    f"{shift_row.canonical_driver_key!r}, not {row.canonical_driver_key!r}."
                )
            row.samsara_shift_record_id = int(linked_shift_record_id)
            if linked_logical_shift_key is _UNSET and row.logical_shift_key is None:
                row.logical_shift_key = shift_row.natural_shift_key

    if linked_logical_shift_key is not _UNSET:
        row.logical_shift_key = _clean_optional_str(
            linked_logical_shift_key, "linked_logical_shift_key"
        )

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


__all__ = [
    "VALID_EXCEPTION_UPDATE_ACTIONS",
    "PerformanceConflictError",
    "PerformanceImmutableError",
    "PerformanceNotFoundError",
    "append_exception_audit_log_in_session",
    "coerce_driver_identity",
    "create_performance_exception_in_session",
    "get_performance_exception_in_session",
    "list_exception_audit_logs_in_session",
    "list_performance_exceptions_in_session",
    "parse_canonical_driver_identity",
    "soft_delete_performance_exception_in_session",
    "update_performance_exception_in_session",
]
