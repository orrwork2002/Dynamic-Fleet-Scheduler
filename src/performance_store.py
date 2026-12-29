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
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.attendance_time import coerce_db_utc_datetime, normalize_aware_utc_datetime
from src.auth import AuthContext, format_manager_actor, require_explicit_manager
from src.database import (
    Base,
    CallOutRecordORM,
    DriverCoachingRecordORM,
    DriverPinORM,
    DriverProfileORM,
    DriverRankingValueORM,
    DriverRankOverrideORM,
    HistoricalDriverStatORM,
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
    DRIVER_NAME_ALIASES,
    GIVE_SHIFT_PARTNER_KEY,
    OPEN_SHIFTS_KEY,
    TIME_OFF_PARTNER_KEY,
    DriverProfile,
    _extract_called_out_driver,
    _is_called_out_cell,
    get_hub_today,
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
from src.schedule_ledger_store import (
    EVENT_INVALID_CALLOUT_DATE,
    EVENT_INVALID_TARDINESS_DATE,
    SlotKey,
    load_all_schedule_slots_in_session,
    load_schedule_and_attendance_in_session,
    load_schedule_slots_in_session,
    parse_iso_ledger_date,
)

logger = logging.getLogger(__name__)

_UNSET: Any = object()

VALID_EXCEPTION_UPDATE_ACTIONS: frozenset[str] = frozenset({"update", "reclassify"})
EVENT_INVALID_HUB_SUMMARY_VALIDATION: str = "invalid_hub_summary_validation_result"
EVENT_INVALID_REVIEW_SNAPSHOT_TIMESTAMP: str = "invalid_review_snapshot_timestamp"
EVENT_INVALID_SWAP_REQUEST_DATE: str = "invalid_swap_request_date"

_SWAP_REQUEST_MAX_DAY_OFFSET: int = 14
_LEGACY_TIME_OFF_DRIVER2_LABELS: tuple[str, ...] = (
    "PTO",
    "DAY OFF",
    "DAYS OFF",
    "DROP SHIFT",
    "UNAVAILABLE",
)
_NON_HUMAN_GIVEAWAY_PARTNERS: tuple[str, ...] = (
    "",
    "OPEN SHIFTS",
    "CALL OUT",
    *_LEGACY_TIME_OFF_DRIVER2_LABELS,
)
_NON_HUMAN_DRIVER_SENTINELS: frozenset[str] = frozenset(
    {
        OPEN_SHIFTS_KEY.upper(),
        TIME_OFF_PARTNER_KEY.upper(),
        GIVE_SHIFT_PARTNER_KEY.upper(),
        "CALL OUT",
        "CALLED OUT",
        "🚨 CALLED OUT",
        "DAY(S) OFF",
        "GROUNDED",
        "OFF",
        "OPEN",
        "UNASSIGNED",
        "UNFILLED",
        "—",
        "★ OPEN SHIFT",
        "★ OPEN SEAT",
        *_LEGACY_TIME_OFF_DRIVER2_LABELS,
    }
)
# Require end-of-string or a non-alphanumeric delimiter after prefix sentinels so real
# human surnames like "Openshaw" or "Openheimer" are never misclassified as sentinels.
_NON_HUMAN_PREFIX_SENTINEL_RE: re.Pattern[str] = re.compile(
    r"^(?:OPEN|UNASSIGNED|UNFILLED|PTO|TIME\s+OFF)(?:$|[^A-Z0-9])"
)
_NON_HUMAN_TIME_OFF_RE: re.Pattern[str] = re.compile(
    r"(?<![A-Z0-9])TIME\s+OFF(?![A-Z0-9])"
)


def is_non_human_driver_identifier(raw_value: str | None) -> bool:
    """Returns True if `raw_value` is a non-human swap sentinel or synthetic slot status.

    Preserves real human driver names (including surnames starting with 'Open'/'Off',
    departed, archived, and alias names) and non-empty `archived:<id>` keys.
    """
    if not isinstance(raw_value, str):
        return True
    cleaned = raw_value.strip()
    if not cleaned:
        return True
    low = cleaned.lower()
    if low.startswith("archived:"):
        return not cleaned[len("archived:") :].strip()
    candidate = (
        cleaned[len("scheduler:") :].strip()
        if low.startswith("scheduler:")
        else cleaned
    )
    if not candidate:
        return True
    up = candidate.upper()
    return (
        up in _NON_HUMAN_DRIVER_SENTINELS
        or _NON_HUMAN_PREFIX_SENTINEL_RE.match(up) is not None
        or _NON_HUMAN_TIME_OFF_RE.search(up) is not None
        or _is_called_out_cell(candidate)
    )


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


def _resolve_effective_today(today: date | None) -> date:
    if today is not None and (
        not isinstance(today, date) or isinstance(today, datetime)
    ):
        raise TypeError(
            f"today must be datetime.date or None, got {type(today).__name__}"
        )
    return today if today is not None else get_hub_today()


def _guard_future_tardiness_exception(
    category: PerformanceExceptionCategory,
    shift_date: date,
    effective_today: date,
) -> None:
    if (
        category is PerformanceExceptionCategory.TARDINESS
        and shift_date > effective_today
    ):
        raise ValueError(
            f"Cannot record tardiness exception for future shift date "
            f"{shift_date.isoformat()} (hub today is {effective_today.isoformat()})."
        )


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
    occ_utc = coerce_db_utc_datetime(row.occurred_at)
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
        occurred_at_utc=coerce_db_utc_datetime(row.occurred_at),
        duration_minutes=(
            int(row.duration_minutes) if row.duration_minutes is not None else None
        ),
        custom_reason=row.custom_reason,
        notes=row.notes or None,
        is_active=bool(row.is_active),
        version=int(row.version),
        created_by=row.created_by,
        updated_by=row.updated_by,
        created_at_utc=coerce_db_utc_datetime(row.created_at),
        updated_at_utc=coerce_db_utc_datetime(row.updated_at),
    )


def _audit_orm_to_dto(
    row: PerformanceExceptionAuditLogORM,
) -> PerformanceExceptionAuditDTO:
    created_utc = coerce_db_utc_datetime(row.created_at) or datetime.now(UTC)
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
        normalize_aware_utc_datetime(created_at_utc, "created_at_utc")
        if created_at_utc is not None
        else datetime.now(UTC)
    )
    assert now_utc is not None
    audit_orm = PerformanceExceptionAuditLogORM(
        exception_id=int(exception_id),
        actor=format_manager_actor(ctx),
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
    today: date | None = None,
) -> PerformanceExceptionDTO:
    """Creates a `performance_exceptions` row + `'create'` audit log in the same session."""
    ctx = require_explicit_manager(auth_context)

    if not isinstance(shift_date, date) or isinstance(shift_date, datetime):
        raise TypeError(
            f"shift_date must be datetime.date, got {type(shift_date).__name__}"
        )

    effective_today = _resolve_effective_today(today)
    cat = _coerce_category(category)
    _guard_future_tardiness_exception(cat, shift_date, effective_today)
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

    norm_occ = normalize_aware_utc_datetime(occurred_at_utc, "occurred_at_utc")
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

    actor = format_manager_actor(ctx)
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
    today: date | None = None,
) -> PerformanceExceptionDTO:
    """Optimistically locked update or reclassification of an active exception + audit log."""
    ctx = require_explicit_manager(auth_context)
    effective_today = _resolve_effective_today(today)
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
    if category is not None:
        _guard_future_tardiness_exception(new_cat, row.shift_date, effective_today)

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
        row.occurred_at = normalize_aware_utc_datetime(
            occurred_at_utc, "occurred_at_utc"
        )
    if duration_minutes is not _UNSET:
        row.duration_minutes = _validate_duration_minutes(duration_minutes)
    if notes is not _UNSET:
        row.notes = _clean_optional_str(notes, "notes") or ""

    actor = format_manager_actor(ctx)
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
    actor = format_manager_actor(ctx)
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
    record_id: int | None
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
            updated_by=format_manager_actor(ctx),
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
        on_duty_start_utc=coerce_db_utc_datetime(row.on_duty_start_at),
        first_drive_departure_utc=coerce_db_utc_datetime(row.first_drive_departure_at),
        last_drive_return_utc=coerce_db_utc_datetime(row.last_drive_return_at),
        off_duty_utc=coerce_db_utc_datetime(row.off_duty_at),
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
    safe_record_id = (
        str(row.id)
        if isinstance(row.id, int) and not isinstance(row.id, bool)
        else "unknown"
    )
    malformed_validation = False
    val_meta: Mapping[str, Any]
    if row.validation_delta_json is None:
        val_meta = {}
    elif isinstance(row.validation_delta_json, Mapping):
        val_meta = row.validation_delta_json
    else:
        malformed_validation = True
        val_meta = {}

    raw_result_val = val_meta.get("validation_result")
    if raw_result_val is None:
        val_result = SummaryValidationResult.UNVALIDATED
    elif not isinstance(raw_result_val, str):
        malformed_validation = True
        val_result = SummaryValidationResult.UNVALIDATED
    else:
        try:
            val_result = SummaryValidationResult(raw_result_val.strip().lower())
        except ValueError:
            malformed_validation = True
            val_result = SummaryValidationResult.UNVALIDATED

    if malformed_validation:
        logger.warning(
            "event=%s source_table=%s record_id=%s",
            EVENT_INVALID_HUB_SUMMARY_VALIDATION,
            "samsara_hub_summaries",
            safe_record_id,
        )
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
        created_at_utc=coerce_db_utc_datetime(row.created_at),
        updated_at_utc=coerce_db_utc_datetime(row.updated_at),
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

    safe_record_id = (
        str(row.id)
        if isinstance(row.id, int) and not isinstance(row.id, bool)
        else "unknown"
    )
    raw_as_of_utc = payload.get("as_of_utc")
    as_of_utc: datetime | None = None
    malformed_as_of_utc = False
    if raw_as_of_utc is not None:
        if not isinstance(raw_as_of_utc, str) or not raw_as_of_utc.strip():
            malformed_as_of_utc = True
        else:
            try:
                parsed = datetime.fromisoformat(raw_as_of_utc.strip())
                as_of_utc = normalize_aware_utc_datetime(parsed, "as_of_utc")
            except ValueError:
                malformed_as_of_utc = True
                as_of_utc = None
    if malformed_as_of_utc:
        logger.warning(
            "event=%s source_table=%s record_id=%s",
            EVENT_INVALID_REVIEW_SNAPSHOT_TIMESTAMP,
            "performance_review_snapshots",
            safe_record_id,
        )
    if as_of_utc is None:
        as_of_utc = coerce_db_utc_datetime(row.created_at) or datetime(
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


def _swap_driver_match_candidates(canonical_driver_key: str) -> tuple[str, ...]:
    """Expands a `scheduler:<name>` key into lowercase raw/alias names for SQL pre-filtering."""
    if not canonical_driver_key.startswith("scheduler:"):
        return ()
    raw_lower = canonical_driver_key[len("scheduler:") :].strip().lower()
    if not raw_lower:
        return ()
    canonical_lower = normalize_driver_name(raw_lower).strip().lower()
    candidates = {raw_lower, canonical_lower}
    for alias_key, alias_target in DRIVER_NAME_ALIASES.items():
        if alias_target.strip().lower() == canonical_lower:
            cleaned_alias = alias_key.strip().lower()
            if cleaned_alias:
                candidates.add(cleaned_alias)
    return tuple(sorted(c for c in candidates if c))


def _build_swap_cancellation_query(
    *,
    window: DateWindow,
    driver_key: str | None = None,
) -> Any:
    """Builds a bounded `select(SwapRequest)` query filtered in SQL before materialization.

    Preserves:
    - `time_off`, `giveaway`, and legacy `request_kind IS NULL` fallback rows.
    - Giveaway direction (giving driver in `driver1`, never receiving `driver2`), plus
      reversed `time_off` rows where `driver1` holds the PTO token and `driver2` holds the driver.
    - 14-day cycle `weekOf` offsets (`day_idx` 0..13), overlapping multi-day PTO, empty-`weekOf`
      `submittedAt` fallback, and malformed in-range/relevant week strings so Python can log
      safe diagnostics without materializing unrelated rows.
    """
    d2_upper = func.upper(func.trim(SwapRequest.driver2))
    relevant_kind_clause = or_(
        SwapRequest.request_kind.in_(("time_off", "giveaway")),
        SwapRequest.openShiftRequestMode == "giveaway",
        and_(
            SwapRequest.request_kind.is_(None),
            or_(
                d2_upper.like("TIME OFF%"),
                d2_upper.in_(_LEGACY_TIME_OFF_DRIVER2_LABELS),
                and_(
                    SwapRequest.openShiftRequestMode == "swap",
                    SwapRequest.driver1DayIdx.is_not(None),
                    SwapRequest.driver2DayIdx.is_(None),
                    ~d2_upper.like("TIME OFF%"),
                    ~d2_upper.in_(_NON_HUMAN_GIVEAWAY_PARTNERS),
                ),
            ),
        ),
    )

    trimmed_week_of = func.trim(SwapRequest.weekOf)
    trimmed_submitted_at = func.trim(SwapRequest.submittedAt)
    effective_date_prefix = func.substr(
        case(
            (trimmed_week_of != "", trimmed_week_of),
            else_=trimmed_submitted_at,
        ),
        1,
        10,
    )
    submitted_prefix = func.substr(trimmed_submitted_at, 1, 10)
    min_week_iso = (
        window.start_date - timedelta(days=_SWAP_REQUEST_MAX_DAY_OFFSET)
    ).isoformat()
    max_week_iso = window.end_date.isoformat()
    date_clause = or_(
        and_(
            effective_date_prefix >= min_week_iso,
            effective_date_prefix <= max_week_iso,
        ),
        and_(
            trimmed_week_of != "",
            ~trimmed_week_of.like("____-__-__%"),
            submitted_prefix >= min_week_iso,
            submitted_prefix <= max_week_iso,
        ),
    )

    stmt = select(SwapRequest).where(relevant_kind_clause, date_clause)
    if driver_key is not None:
        candidates = _swap_driver_match_candidates(driver_key)
        d1_lower = func.lower(func.trim(SwapRequest.driver1))
        d2_lower = func.lower(func.trim(SwapRequest.driver2))
        d1_upper = func.upper(func.trim(SwapRequest.driver1))
        driver_clause = or_(
            d1_lower.in_(candidates),
            and_(
                SwapRequest.request_kind == "time_off",
                or_(d1_upper.like("TIME OFF%"), d1_upper == "PTO"),
                d2_lower.in_(candidates),
            ),
        )
        stmt = stmt.where(driver_clause)

    return stmt.order_by(SwapRequest.submittedAt.asc(), SwapRequest.id.asc())


def _extract_swap_cancellations_for_window(
    swap_rows: Sequence[SwapRequest],
    *,
    window: DateWindow,
    scheduler_display_names: Mapping[str, str],
    driver_key: str | None = None,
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
                d2_up.startswith("TIME OFF") or d2_up in _LEGACY_TIME_OFF_DRIVER2_LABELS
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

        # Target driver for time_off / giveaway (giveaway belongs to driver1 only)
        d1_up = d1_clean.upper()
        if is_time_off and (d1_up.startswith("TIME OFF") or d1_up == "PTO"):
            target_drv = normalize_driver_name(d2_raw).strip()
        else:
            target_drv = d1_clean
        if not target_drv:
            continue
        display_drv = scheduler_display_names.get(target_drv.lower(), target_drv)
        driver_ident = CanonicalDriverIdentity.for_scheduler(display_drv)
        if driver_key is not None and driver_ident.canonical_key != driver_key:
            continue

        raw_week = str(row.weekOf or "").strip()
        raw_date = raw_week if raw_week else str(row.submittedAt or "").strip()
        wk_start = parse_iso_ledger_date(
            raw_date,
            event=EVENT_INVALID_SWAP_REQUEST_DATE,
            source_table="swap_requests",
            record_id=row.id,
        )
        if wk_start is None:
            continue
        status_label = str(row.status or "Pending").strip() or "Pending"
        updated_utc = coerce_db_utc_datetime(row.updatedAt)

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


async def load_approved_time_off_dates_in_session(
    session: AsyncSession,
    *,
    window: DateWindow,
    auth_context: AuthContext | None,
    scheduler_display_names: Mapping[str, str] | None = None,
) -> dict[str, frozenset[date]]:
    """Loads Approved `time_off` PT dates inside `window`, keyed by canonical scheduler key.

    - Enforces `require_explicit_manager(auth_context)` BEFORE ANY SQL query.
    - Strictly read-only (never commits, rolls back, or mutates any row).
    - Reuses `_build_swap_cancellation_query` and `_extract_swap_cancellations_for_window`
      so multi-day `pto_day_indices`, `vacated_slots`, `driver1DayIdx`, legacy `driver2`
      labels, and reversed `driver1='TIME OFF'` rows stay 100% consistent.
    - Excludes `Pending`, `Declined`, and `giveaway` requests and never reads or returns
      free-text request notes.
    """
    require_explicit_manager(auth_context)
    if not isinstance(window, DateWindow):
        raise TypeError(f"window must be DateWindow, got {type(window).__name__}")

    stmt = _build_swap_cancellation_query(window=window).where(
        func.lower(func.trim(SwapRequest.status)) == "approved"
    )
    swap_rows = (await session.execute(stmt)).scalars().all()
    events = _extract_swap_cancellations_for_window(
        swap_rows,
        window=window,
        scheduler_display_names=scheduler_display_names or {},
    )
    dates_by_key: dict[str, set[date]] = {}
    for ev in events:
        if (
            ev.source_kind == "time_off_request"
            and ev.status.strip().lower() == "approved"
        ):
            dates_by_key.setdefault(ev.driver_identity.canonical_key, set()).add(
                ev.shift_date
            )
    return {
        driver_key: frozenset(sorted(dates))
        for driver_key, dates in sorted(dates_by_key.items())
    }


async def load_performance_data_bundle_in_session(
    session: AsyncSession,
    *,
    window: DateWindow,
    auth_context: AuthContext | None,
    as_of_date: date | None = None,
    include_previous_window: bool = True,
    include_coaching_and_reviews: bool = True,
    include_swap_cancellations: bool = True,
    swap_cancellation_driver_key: CanonicalDriverIdentity | str | None = None,
    coaching_and_review_driver_key: CanonicalDriverIdentity | str | None = None,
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
    canonical_swap_driver_key = (
        coerce_driver_identity(swap_cancellation_driver_key).canonical_key
        if swap_cancellation_driver_key is not None
        else None
    )
    canonical_review_driver_key = (
        coerce_driver_identity(coaching_and_review_driver_key).canonical_key
        if coaching_and_review_driver_key is not None
        else None
    )

    effective_as_of = as_of_date if as_of_date is not None else get_hub_today()
    prev_window = previous_period_window(window)
    fetch_start = (
        prev_window.start_date if include_previous_window else window.start_date
    )

    # 1. Ranking policy config (read-only unless seed_defaults=True).
    policy_orm = await session.get(RankingPolicyConfigORM, 1)
    if policy_orm is None and seed_defaults:
        now_utc = datetime.now(UTC)
        policy_orm = RankingPolicyConfigORM(
            id=1,
            updated_by=format_manager_actor(ctx),
            updated_at=now_utc,
        )
        session.add(policy_orm)
        await session.flush()
    policy, lookback_days, tardy_weight = _policy_from_orm_row(policy_orm)

    # 2. Active roster (scalar projection avoids 3 junction selectinloads!)
    roster_rows = (
        await session.execute(
            select(
                DriverProfileORM.name,
                DriverProfileORM.shift_type,
                DriverProfileORM.status,
            )
        )
    ).all()
    roster_shift_types: dict[str, str] = {}
    scheduler_display_names: dict[str, str] = {}
    active_keys: set[str] = set()
    for r_name, r_shift, r_status in roster_rows:
        clean_name = str(r_name or "").strip()
        if not clean_name:
            continue
        roster_shift_types[clean_name] = str(r_shift or "").strip()
        scheduler_display_names[clean_name.lower()] = clean_name
        if str(r_status or "").strip().lower() == "active":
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
    grouped_current: dict[str, dict[int, list[SamsaraDriverSummaryDTO]]] = {}
    grouped_previous: dict[str, dict[int, list[SamsaraDriverSummaryDTO]]] = {}
    for ds_row in drv_sum_rows:
        ds_dto = _driver_summary_orm_to_dto(
            ds_row,
            archived_labels=archived_labels,
            scheduler_display_names=scheduler_display_names,
        )
        if ds_dto.resolved_identity is None:
            continue
        key = ds_dto.resolved_identity.canonical_key
        batch_id = int(ds_row.batch_id)
        if ds_dto.reporting_window == window:
            grouped_current.setdefault(key, {}).setdefault(batch_id, []).append(ds_dto)
        elif include_previous_window and ds_dto.reporting_window == prev_window:
            grouped_previous.setdefault(key, {}).setdefault(batch_id, []).append(ds_dto)

    def _resolve_latest_batch_summaries(
        grouped: Mapping[str, Mapping[int, list[SamsaraDriverSummaryDTO]]],
    ) -> dict[str, SamsaraDriverSummaryDTO]:
        resolved: dict[str, SamsaraDriverSummaryDTO] = {}
        for c_key, batches_map in grouped.items():
            # Preserve query order `(committed_at DESC, batch.id DESC)`; attach only
            # an unambiguous single VALIDATED summary from the latest batch (D-014h).
            latest_rows = next(iter(batches_map.values()))
            if (
                len(latest_rows) == 1
                and latest_rows[0].validation_result
                is SummaryValidationResult.VALIDATED
            ):
                resolved[c_key] = latest_rows[0]
        return resolved

    current_driver_summaries = _resolve_latest_batch_summaries(grouped_current)
    previous_driver_summaries = _resolve_latest_batch_summaries(grouped_previous)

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

    # 8-10. Canonical schedule blocks & authoritative call-out / tardiness ledgers.
    ledger = await load_schedule_and_attendance_in_session(
        session,
        start_date=window.start_date,
        end_date=window.end_date,
        auth_context=ctx,
    )

    scheduled_counts_by_driver: dict[str, int] = {}
    for _cal_iso, drv_lower, _base_shift in ledger.scheduled_slots:
        canon_key = f"scheduler:{drv_lower}"
        scheduled_counts_by_driver[canon_key] = (
            scheduled_counts_by_driver.get(canon_key, 0) + 1
        )

    projected_events: list[VerifiedAttendanceEventDTO] = []
    for ev in (
        *ledger.callout_events_by_slot.values(),
        *ledger.tardiness_events_by_slot.values(),
    ):
        display_name = scheduler_display_names.get(
            ev.driver_name.lower(), ev.driver_name
        )
        projected_events.append(
            VerifiedAttendanceEventDTO(
                event_kind=ev.event_kind,
                driver_identity=CanonicalDriverIdentity.for_scheduler(display_name),
                shift_date=ev.shift_date,
                is_excused=ev.is_excused,
                incident_category=ev.incident_category,
                record_id=ev.record_id,
                scheduled_vehicle_id=ev.scheduled_vehicle_id,
                scheduled_shift_key=ev.scheduled_shift_key,
                scheduled_start_utc=ev.scheduled_start_utc,
                cancelled_at_utc=ev.cancelled_at_utc,
                notice_minutes=ev.notice_minutes,
                actual_arrival_utc=ev.actual_arrival_utc,
                minutes_late=ev.minutes_late,
                notes=ev.notes,
            )
        )

    attendance_events = tuple(
        sorted(
            projected_events,
            key=lambda e: (
                e.shift_date,
                e.driver_identity.canonical_key,
                e.event_kind,
                e.record_id or 0,
            ),
        )
    )

    # 11. Swap / PTO / giveaway requests (NEVER counted as proven absences).
    # Optional and SQL-bounded so overview/trend/ranking skip the table and single-driver
    # scorecards/reviews materialize only that scheduler driver's relevant in-range rows.
    swap_cancellations: tuple[CancellationEventDTO, ...] = ()
    if include_swap_cancellations and (
        canonical_swap_driver_key is None
        or canonical_swap_driver_key.startswith("scheduler:")
    ):
        swap_stmt = _build_swap_cancellation_query(
            window=window,
            driver_key=canonical_swap_driver_key,
        )
        swap_rows = (await session.execute(swap_stmt)).scalars().all()
        swap_cancellations = _extract_swap_cancellations_for_window(
            swap_rows,
            window=window,
            scheduler_display_names=scheduler_display_names,
            driver_key=canonical_swap_driver_key,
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

    # 13. Coaching records & immutable review snapshots (optional & driver-bounded in SQL).
    coaching_records: tuple[DriverCoachingRecordDTO, ...] = ()
    review_snapshots: tuple[PerformanceReviewSnapshotDTO, ...] = ()
    if include_coaching_and_reviews:
        review_stmt = select(PerformanceReviewSnapshotORM)
        if canonical_review_driver_key is not None:
            review_stmt = review_stmt.where(
                PerformanceReviewSnapshotORM.canonical_driver_key
                == canonical_review_driver_key
            )
        review_stmt = review_stmt.order_by(
            PerformanceReviewSnapshotORM.as_of_date.desc(),
            PerformanceReviewSnapshotORM.id.desc(),
        )
        review_rows = (await session.execute(review_stmt)).scalars().all()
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

        coaching_stmt = select(DriverCoachingRecordORM)
        if canonical_review_driver_key is not None:
            coaching_stmt = coaching_stmt.where(
                DriverCoachingRecordORM.canonical_driver_key
                == canonical_review_driver_key
            )
        coaching_stmt = coaching_stmt.order_by(
            DriverCoachingRecordORM.coaching_date.desc(),
            DriverCoachingRecordORM.id.desc(),
        )
        coaching_rows = (await session.execute(coaching_stmt)).scalars().all()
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

    if (
        policy_override is not None
        and lookback_days is not None
        and tardy_weight_override is not None
    ):
        effective_policy = policy_override
        effective_lookback = max(1, int(lookback_days))
        effective_tardy_weight = float(tardy_weight_override)
    else:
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

    driver_list = [
        drv for drv in drivers if str(drv.status or "").strip().lower() == "active"
    ]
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
        include_swap_cancellations=False,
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
        ident = CanonicalDriverIdentity.for_scheduler(normalize_driver_name(drv.name))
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
            created_at_utc=coerce_db_utc_datetime(b.created_at),
            committed_at_utc=coerce_db_utc_datetime(b.committed_at),
            rolled_back_at_utc=coerce_db_utc_datetime(b.rolled_back_at),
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
    ctx = require_explicit_manager(auth_context)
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
        if window is not None and clean_driver_key is None:
            ledger = await load_schedule_and_attendance_in_session(
                session,
                start_date=window.start_date,
                end_date=window.end_date,
                auth_context=ctx,
            )
            for ev in ledger.callout_events_by_slot.values():
                display_name = scheduler_display_names.get(
                    ev.driver_name.lower(), ev.driver_name
                )
                ident = CanonicalDriverIdentity.for_scheduler(display_name)
                items.append(
                    UnifiedIncidentRecordDTO(
                        source_kind="callout",
                        record_id=ev.record_id,
                        driver_identity=ident,
                        shift_date=ev.shift_date,
                        category=ev.incident_category,
                        is_excused=ev.is_excused,
                        is_active=True,
                        notes=ev.notes or "",
                        scheduled_vehicle_id=ev.scheduled_vehicle_id,
                        scheduled_shift_key=ev.scheduled_shift_key,
                        notice_minutes=ev.notice_minutes,
                        created_at_utc=ev.created_at_utc,
                        updated_at_utc=ev.updated_at_utc,
                    )
                )
            for ev in ledger.tardiness_events_by_slot.values():
                display_name = scheduler_display_names.get(
                    ev.driver_name.lower(), ev.driver_name
                )
                ident = CanonicalDriverIdentity.for_scheduler(display_name)
                items.append(
                    UnifiedIncidentRecordDTO(
                        source_kind="tardiness",
                        record_id=ev.record_id,
                        driver_identity=ident,
                        shift_date=ev.shift_date,
                        category=ev.incident_category,
                        is_excused=ev.is_excused,
                        is_active=True,
                        notes=ev.notes or "",
                        scheduled_vehicle_id=ev.scheduled_vehicle_id,
                        scheduled_shift_key=ev.scheduled_shift_key,
                        minutes_late=ev.minutes_late,
                        created_at_utc=ev.created_at_utc,
                        updated_at_utc=ev.updated_at_utc,
                    )
                )
        else:
            # Per-slot resolution matching `schedule_ledger_store` (oldest -> newest
            # so latest (created_at, id) wins per (date, driver_lower, base_shift))
            # while preserving clean_driver_key filtering before date diagnostics.
            co_by_slot: dict[SlotKey, UnifiedIncidentRecordDTO] = {}
            if window is not None:
                slots_snapshot = await load_schedule_slots_in_session(
                    session,
                    start_date=window.start_date,
                    end_date=window.end_date,
                    auth_context=ctx,
                )
            else:
                slots_snapshot = await load_all_schedule_slots_in_session(
                    session,
                    auth_context=ctx,
                )
            for slot_key, co_slot in slots_snapshot.grid_callout_slots.items():
                cal_iso, _drv_lower, _base_shift = slot_key
                display_name = scheduler_display_names.get(
                    co_slot.driver_name.lower(), co_slot.driver_name
                )
                ident = CanonicalDriverIdentity.for_scheduler(display_name)
                if (
                    clean_driver_key is not None
                    and ident.canonical_key != clean_driver_key
                ):
                    continue
                co_by_slot[slot_key] = UnifiedIncidentRecordDTO(
                    source_kind="callout",
                    record_id=None,
                    driver_identity=ident,
                    shift_date=date.fromisoformat(cal_iso),
                    category="unexcused_callout",
                    is_excused=False,
                    is_active=True,
                    notes="",
                    scheduled_vehicle_id=co_slot.vehicle_id or None,
                    scheduled_shift_key=co_slot.raw_shift or None,
                )

            co_stmt = select(CallOutRecordORM).order_by(
                CallOutRecordORM.created_at.asc(),
                CallOutRecordORM.id.asc(),
            )
            td_stmt = select(TardinessRecordORM).order_by(
                TardinessRecordORM.created_at.asc(),
                TardinessRecordORM.id.asc(),
            )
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
                if (
                    clean_driver_key is not None
                    and ident.canonical_key != clean_driver_key
                ):
                    continue
                s_dt = parse_iso_ledger_date(
                    co.calendar_date,
                    event=EVENT_INVALID_CALLOUT_DATE,
                    source_table="call_out_records",
                    record_id=co.id,
                )
                if s_dt is None or (window is not None and not window.contains(s_dt)):
                    continue
                slot_key = (
                    s_dt.isoformat(),
                    norm_drv.lower(),
                    normalize_raw_shift(co.shift),
                )
                co_by_slot[slot_key] = UnifiedIncidentRecordDTO(
                    source_kind="callout",
                    record_id=int(co.id),
                    driver_identity=ident,
                    shift_date=s_dt,
                    category=str(
                        co.incident_category
                        or ("excused_other" if co.is_excused else "unexcused_callout")
                    ),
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
                    created_at_utc=coerce_db_utc_datetime(co.created_at),
                    updated_at_utc=coerce_db_utc_datetime(co.created_at),
                )

            td_by_slot: dict[SlotKey, UnifiedIncidentRecordDTO] = {}
            td_rows = (await session.execute(td_stmt)).scalars().all()
            for td in td_rows:
                norm_drv = normalize_driver_name(td.driver).strip()
                if not norm_drv:
                    continue
                display_name = scheduler_display_names.get(norm_drv.lower(), norm_drv)
                ident = CanonicalDriverIdentity.for_scheduler(display_name)
                if (
                    clean_driver_key is not None
                    and ident.canonical_key != clean_driver_key
                ):
                    continue
                s_dt = parse_iso_ledger_date(
                    td.calendar_date,
                    event=EVENT_INVALID_TARDINESS_DATE,
                    source_table="tardiness_records",
                    record_id=td.id,
                )
                if s_dt is None or (window is not None and not window.contains(s_dt)):
                    continue
                slot_key = (
                    s_dt.isoformat(),
                    norm_drv.lower(),
                    normalize_raw_shift(td.shift),
                )
                td_by_slot[slot_key] = UnifiedIncidentRecordDTO(
                    source_kind="tardiness",
                    record_id=int(td.id),
                    driver_identity=ident,
                    shift_date=s_dt,
                    category=str(
                        td.incident_category
                        or ("excused_tardy" if td.is_excused else "unexcused_tardy")
                    ),
                    is_excused=bool(td.is_excused),
                    is_active=True,
                    notes=td.notes or "",
                    scheduled_vehicle_id=td.vehicle or None,
                    scheduled_shift_key=td.shift or None,
                    minutes_late=(
                        int(td.minutes_late) if td.minutes_late is not None else None
                    ),
                    created_at_utc=coerce_db_utc_datetime(td.created_at),
                    updated_at_utc=coerce_db_utc_datetime(td.created_at),
                )

            items.extend(co_by_slot.values())
            items.extend(td_by_slot.values())

    items.sort(
        key=lambda i: (
            i.shift_date,
            i.driver_identity.display_label.lower(),
            i.source_kind,
            i.record_id if i.record_id is not None else -1,
            i.scheduled_vehicle_id or "",
            i.scheduled_shift_key or "",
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

    actor = format_manager_actor(ctx)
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
        canonical_driver_key = coerce_driver_identity(driver_key).canonical_key
        stmt = stmt.where(
            DriverCoachingRecordORM.canonical_driver_key == canonical_driver_key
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

    actor = format_manager_actor(ctx)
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
        normalize_aware_utc_datetime(as_of_utc, "as_of_utc")
        if as_of_utc is not None
        else datetime.now(UTC)
    )
    assert now_utc is not None
    actor = format_manager_actor(ctx)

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
        canonical_driver_key = coerce_driver_identity(driver_key).canonical_key
        stmt = stmt.where(
            PerformanceReviewSnapshotORM.canonical_driver_key == canonical_driver_key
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


async def load_all_historical_driver_identifiers_in_session(
    session: AsyncSession,
    *,
    auth_context: AuthContext | None,
) -> tuple[str, ...]:
    """Loads distinct historical driver names/keys across all off-window tables for print scrubbing.

    Enforces `require_explicit_manager(auth_context)` BEFORE any SQL query and stays
    strictly read-only (never commits, rolls back, or writes).
    """
    require_explicit_manager(auth_context)

    raw_columns: list[Any] = [
        SamsaraShiftRecordORM.canonical_driver_key,
        SamsaraDriverSummaryORM.source_driver_name,
        PerformanceExceptionORM.canonical_driver_key,
        DriverCoachingRecordORM.canonical_driver_key,
        PerformanceReviewSnapshotORM.canonical_driver_key,
        CallOutRecordORM.driver,
        TardinessRecordORM.driver,
        HistoricalDriverStatORM.driver_name,
        DriverPinORM.driver_name,
        DriverRankingValueORM.driver_name,
        DriverRankOverrideORM.driver_name,
        SwapRequest.driver1,
        SwapRequest.driver2,
    ]
    assignments_tbl = Base.metadata.tables.get("assignment_records")
    if assignments_tbl is not None and "driver" in assignments_tbl.c:
        raw_columns.append(assignments_tbl.c.driver)

    identifiers: set[str] = set()
    for col in raw_columns:
        vals = (
            (await session.execute(select(col).where(col.is_not(None)).distinct()))
            .scalars()
            .all()
        )
        for val in vals:
            if isinstance(val, str):
                cleaned = val.strip()
                if not cleaned:
                    continue
                if _is_called_out_cell(cleaned):
                    cleaned = _extract_called_out_driver(cleaned).strip()
                    if not cleaned:
                        continue
                if is_non_human_driver_identifier(cleaned):
                    continue
                identifiers.add(cleaned)

    return tuple(sorted(identifiers))


__all__ = [
    "EVENT_INVALID_HUB_SUMMARY_VALIDATION",
    "EVENT_INVALID_REVIEW_SNAPSHOT_TIMESTAMP",
    "EVENT_INVALID_SWAP_REQUEST_DATE",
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
    "is_non_human_driver_identifier",
    "list_coaching_records_in_session",
    "list_exception_audit_logs_in_session",
    "list_import_batches_in_session",
    "list_performance_exceptions_in_session",
    "list_review_snapshots_in_session",
    "list_unified_incidents_in_session",
    "load_all_historical_driver_identifiers_in_session",
    "load_approved_time_off_dates_in_session",
    "load_performance_data_bundle_in_session",
    "load_scorecard_ranking_inputs_in_session",
    "parse_canonical_driver_identity",
    "soft_delete_performance_exception_in_session",
    "update_coaching_record_in_session",
    "update_performance_exception_in_session",
]
