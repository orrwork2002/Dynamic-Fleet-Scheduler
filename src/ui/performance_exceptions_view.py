"""Manager-only Incident & Exception Eligibility view (`src/ui/performance_exceptions_view.py`, Rows 34a–34b).

Enforces fail-closed server-side `require_explicit_manager(auth_context)` before any DB query
or UI render, delegates all reads and mutations strictly to `src.performance_service`, owns
`perf_exc_*` Streamlit widget/session keys exclusively, never mutates a widget key after its
widget is instantiated in the same run, and never imports SQLAlchemy or store modules.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Literal

import pandas as pd
import streamlit as st

from src.attendance_service import AttendanceConflictError
from src.auth import AuthContext, AuthorizationError, require_explicit_manager
from src.history_store import run_async
from src.models import get_hub_today
from src.performance_models import (
    CanonicalDriverIdentity,
    DateWindow,
    DriverIdentityKind,
    ExceptionExclusionFlags,
    PerformanceExceptionAuditDTO,
    PerformanceExceptionCategory,
    PerformanceExceptionDTO,
    SamsaraShiftRecordDTO,
    VerifiedAttendanceEventDTO,
)
from src.performance_service import (
    PerformanceConflictError,
    PerformanceNotFoundError,
    SessionFactory,
    UnifiedIncidentRecordDTO,
    create_performance_exception,
    get_performance_exception_audit_logs,
    list_unified_incidents_and_exceptions,
    load_driver_scorecard,
    load_hub_overview,
    reclassify_attendance_incident,
    soft_delete_performance_exception,
    update_performance_exception,
)
from src.ui.performance_overview_view import resolve_overview_date_window

logger = logging.getLogger(__name__)

_KEEP: Any = object()

ALL_DRIVERS_OPTION: str = "__all__"
ALL_CATEGORIES_OPTION: str = "All"
NO_LINKED_SHIFT_OPTION: str = "__none__"

EXC_DATE_MODE_OPTIONS: tuple[str, ...] = (
    "60 days (Rolling)",
    "14 days",
    "30 days",
    "90 days",
    "Custom Range",
    "All History (Outside Rolling)",
)
DEFAULT_EXC_DATE_MODE: str = "60 days (Rolling)"

_DATE_MODE_TO_OVERVIEW_PRESET: dict[str, str] = {
    "14 days": "14",
    "30 days": "30",
    "60 days (Rolling)": "60",
    "90 days": "90",
    "Custom Range": "custom",
}

_EXC_PRESET_DAYS_TO_MODE: dict[int, str] = {
    14: "14 days",
    30: "30 days",
    60: "60 days (Rolling)",
    90: "90 days",
}

EXC_SOURCE_OPTIONS: tuple[str, ...] = (
    "All",
    "Call-Out Ledger",
    "Tardiness Ledger",
    "Performance Exception",
)
_SOURCE_LABEL_TO_KIND: dict[str, str | None] = {
    "All": None,
    "Call-Out Ledger": "callout",
    "Tardiness Ledger": "tardiness",
    "Performance Exception": "performance_exception",
}
_SOURCE_KIND_TO_LABEL: dict[str, str] = {
    "callout": "Call-Out Ledger",
    "tardiness": "Tardiness Ledger",
    "performance_exception": "Performance Exception",
}

EXCUSED_CALLOUT_CATEGORIES: tuple[str, ...] = (
    "excused_sick",
    "excused_pto",
    "excused_other",
)

_CATEGORY_LABELS: dict[str, str] = {
    PerformanceExceptionCategory.TARDINESS.value: "Tardiness",
    PerformanceExceptionCategory.ABSENCE.value: "Absence",
    PerformanceExceptionCategory.LATE_CANCELLATION.value: "Late Cancellation",
    PerformanceExceptionCategory.EARLY_DEPARTURE.value: "Early Departure",
    PerformanceExceptionCategory.INCOMPLETE_SHIFT.value: "Incomplete Shift",
    PerformanceExceptionCategory.VEHICLE_FAILURE.value: "Vehicle Failure",
    PerformanceExceptionCategory.WEATHER_INTERRUPTION.value: "Weather Interruption",
    PerformanceExceptionCategory.MANDATORY_MEETING.value: "Mandatory Meeting",
    PerformanceExceptionCategory.TRAINING.value: "Training",
    PerformanceExceptionCategory.MANAGEMENT_DIRECTED.value: "Management Directed",
    PerformanceExceptionCategory.SAFETY_FATIGUE_RETURN.value: "Safety / Fatigue Return",
    PerformanceExceptionCategory.OTHER.value: "Other",
    "unexcused_callout": "Unexcused Call-Out",
    "excused_sick": "Excused Sick",
    "excused_pto": "Excused PTO",
    "excused_other": "Excused Other",
    "unexcused_tardy": "Unexcused Tardy",
    "excused_tardy": "Excused Tardy",
}


@dataclass(frozen=True)
class ExceptionsViewResult:
    """Result returned by `render_performance_exceptions_view` (Rows 34a–34b)."""

    date_mode: str
    window: DateWindow | None
    driver_filter: str = ALL_DRIVERS_OPTION
    source_filter: str = "All"
    category_filter: str = ALL_CATEGORIES_OPTION
    include_inactive: bool = False
    visible_incidents: tuple[UnifiedIncidentRecordDTO, ...] = ()
    selected_audit_exception_id: int | None = None
    audit_logs: tuple[PerformanceExceptionAuditDTO, ...] = ()
    last_action_status: str | None = None
    last_action_message: str | None = None
    last_saved_exception_id: int | None = None


def resolve_exceptions_date_window(
    mode: str,
    *,
    today: date | None = None,
    custom_start: date | None = None,
    custom_end: date | None = None,
) -> DateWindow | None:
    """Resolves a date filter mode into an inclusive PT `DateWindow`, or `None` for All History."""
    clean_mode = str(mode or "").strip()
    if clean_mode == "All History (Outside Rolling)":
        return None
    overview_preset = _DATE_MODE_TO_OVERVIEW_PRESET.get(clean_mode)
    if overview_preset is None:
        raise ValueError(f"Unsupported exceptions date mode: {mode!r}")
    return resolve_overview_date_window(
        overview_preset,
        today=today,
        custom_start=custom_start,
        custom_end=custom_end,
    )


def format_driver_display_badge(identity: CanonicalDriverIdentity) -> str:
    """Formats a driver's display name with an explicit `[Archived]` badge when archived."""
    if identity.kind is DriverIdentityKind.ARCHIVED:
        return f"{identity.display_label} [Archived]"
    return identity.display_label


def format_source_badge(source_kind: str) -> str:
    """Formats a `UnifiedIncidentRecordDTO.source_kind` into a human-readable provenance badge."""
    return _SOURCE_KIND_TO_LABEL.get(source_kind, source_kind)


def format_category_label(category: str, custom_reason: str | None = None) -> str:
    """Formats an incident/exception category, appending `custom_reason` when present."""
    base = _CATEGORY_LABELS.get(category, category.replace("_", " ").title())
    clean_reason = (custom_reason or "").strip()
    if clean_reason:
        return f"{base}: {clean_reason}"
    return base


def format_linked_shift(item: UnifiedIncidentRecordDTO) -> str:
    """Formats linked Samsara shift identity and/or scheduled vehicle+shift tuple."""
    parts: list[str] = []
    if item.linked_logical_shift_key and item.linked_shift_record_id is not None:
        parts.append(
            f"{item.linked_logical_shift_key} (Shift #{item.linked_shift_record_id})"
        )
    elif item.linked_logical_shift_key:
        parts.append(item.linked_logical_shift_key)
    elif item.linked_shift_record_id is not None:
        parts.append(f"Shift #{item.linked_shift_record_id}")

    sched_bits = [
        bit
        for bit in (item.scheduled_vehicle_id, item.scheduled_shift_key)
        if bit and bit.strip()
    ]
    if sched_bits:
        parts.append(" / ".join(sched_bits))

    return " · ".join(parts) if parts else "—"


def format_incident_timing(item: UnifiedIncidentRecordDTO) -> str:
    """Formats optional incident timing metadata (`notice_minutes`, `minutes_late`, `duration_minutes`)."""
    parts: list[str] = []
    if item.notice_minutes is not None:
        parts.append(f"{item.notice_minutes}m notice")
    if item.minutes_late is not None:
        parts.append(f"{item.minutes_late}m late")
    if item.duration_minutes is not None:
        parts.append(f"{item.duration_minutes}m duration")
    return " · ".join(parts) if parts else "—"


def _format_bool_flag(value: bool | None) -> str:
    if value is None:
        return "—"
    return "Yes" if value else "No"


def format_audit_payload_summary(payload: Mapping[str, Any] | None) -> str:
    """Formats an immutable audit payload mapping into a concise read-only summary."""
    if not payload:
        return "—"
    keys_of_interest = (
        "category",
        "is_excused",
        "is_active",
        "version",
        "duration_minutes",
        "custom_reason",
        "notes",
        "exclude_from_attendance",
        "exclude_from_punctuality",
        "exclude_from_drive_time",
        "exclude_from_target_rate",
        "exclude_from_incomplete_rate",
    )
    parts: list[str] = []
    for key in keys_of_interest:
        if key in payload and payload[key] is not None:
            parts.append(f"{key}={payload[key]}")
    if not parts:
        for key in sorted(payload):
            if payload[key] is not None:
                parts.append(f"{key}={payload[key]}")
    return "; ".join(parts) if parts else "—"


def _attendance_item_key(item: UnifiedIncidentRecordDTO) -> str:
    """Returns a stable deterministic key for a DB-backed or grid-only attendance item."""
    if item.record_id is not None:
        return f"{item.source_kind}:{int(item.record_id)}"
    return (
        f"{item.source_kind}:grid:{item.shift_date.isoformat()}:"
        f"{item.driver_identity.canonical_key}:"
        f"{item.scheduled_vehicle_id or ''}:{item.scheduled_shift_key or ''}"
    )


def _incident_record_tag(item: UnifiedIncidentRecordDTO) -> str:
    return f"#{item.record_id}" if item.record_id is not None else "(Grid)"


def filter_unified_incidents(
    items: Sequence[UnifiedIncidentRecordDTO],
    *,
    driver_filter: str = ALL_DRIVERS_OPTION,
    source_filter: str = "All",
    category_filter: str = ALL_CATEGORIES_OPTION,
) -> tuple[UnifiedIncidentRecordDTO, ...]:
    """Filters unified incidents deterministically while preserving single-source uniqueness."""
    target_source = _SOURCE_LABEL_TO_KIND.get(source_filter)
    if source_filter not in _SOURCE_LABEL_TO_KIND:
        raise ValueError(f"Unsupported source filter: {source_filter!r}")

    seen_keys: set[str] = set()
    filtered: list[UnifiedIncidentRecordDTO] = []
    for item in items:
        dedup_key = _attendance_item_key(item)
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)

        if (
            driver_filter != ALL_DRIVERS_OPTION
            and item.driver_identity.canonical_key != driver_filter
        ):
            continue
        if target_source is not None and item.source_kind != target_source:
            continue
        if (
            category_filter != ALL_CATEGORIES_OPTION
            and item.category != category_filter
        ):
            continue
        filtered.append(item)

    return tuple(filtered)


def build_unified_incidents_df(
    items: Sequence[UnifiedIncidentRecordDTO],
) -> pd.DataFrame:
    """Builds the formatted single-source incident DataFrame for `st.dataframe` display."""
    rows: list[dict[str, Any]] = []
    for item in items:
        flags = item.exclusion_flags
        rows.append(
            {
                "Date": item.shift_date.isoformat(),
                "Driver": format_driver_display_badge(item.driver_identity),
                "Source": format_source_badge(item.source_kind),
                "Category": format_category_label(item.category, item.custom_reason),
                "Status": "Excused" if item.is_excused else "Unexcused",
                "Record State": (
                    "Active" if item.is_active else "Inactive / Soft-Deleted"
                ),
                "Excl: Attendance": _format_bool_flag(
                    flags.exclude_from_attendance if flags is not None else None
                ),
                "Excl: Punctuality": _format_bool_flag(
                    flags.exclude_from_punctuality if flags is not None else None
                ),
                "Excl: Drive Time": _format_bool_flag(
                    flags.exclude_from_drive_time if flags is not None else None
                ),
                "Excl: Target Rate": _format_bool_flag(
                    flags.exclude_from_target_rate if flags is not None else None
                ),
                "Excl: Incomplete Rate": _format_bool_flag(
                    flags.exclude_from_incomplete_rate if flags is not None else None
                ),
                "Linked Shift": format_linked_shift(item),
                "Timing": format_incident_timing(item),
                "Notes": item.notes.strip() if item.notes else "—",
            }
        )
    return pd.DataFrame(rows)


def build_exception_audit_df(
    audit_logs: Sequence[PerformanceExceptionAuditDTO],
) -> pd.DataFrame:
    """Builds the read-only DataFrame for `PerformanceExceptionAuditDTO` audit history."""
    rows: list[dict[str, Any]] = []
    for log in audit_logs:
        rows.append(
            {
                "Audit ID": int(log.audit_id) if log.audit_id is not None else "—",
                "Action": log.action,
                "Actor": log.actor,
                "Timestamp (UTC)": log.created_at_utc.isoformat(),
                "Before Summary": format_audit_payload_summary(log.before_payload),
                "After Summary": format_audit_payload_summary(log.after_payload),
            }
        )
    return pd.DataFrame(rows)


def _ensure_writable(db_degraded: bool) -> None:
    if db_degraded or bool(st.session_state.get("db_read_error", False)):
        raise RuntimeError(
            "Database connection is currently degraded; write operations are disabled."
        )


def _coerce_category(
    category: PerformanceExceptionCategory | str,
) -> PerformanceExceptionCategory:
    if isinstance(category, PerformanceExceptionCategory):
        return category
    return PerformanceExceptionCategory(str(category).strip())


def load_unified_incidents(
    *,
    window: DateWindow | None = None,
    driver_key: str | None = None,
    include_inactive: bool = False,
    auth_context: AuthContext | None = None,
    session_factory: SessionFactory | None = None,
    async_runner: Callable[
        [Awaitable[tuple[UnifiedIncidentRecordDTO, ...]]],
        tuple[UnifiedIncidentRecordDTO, ...],
    ]
    | None = None,
) -> tuple[UnifiedIncidentRecordDTO, ...]:
    """Enforces explicit manager auth and loads unified incidents via `src.performance_service`."""
    ctx = require_explicit_manager(auth_context)
    runner = async_runner if async_runner is not None else run_async
    return runner(
        list_unified_incidents_and_exceptions(
            window=window,
            driver_key=driver_key,
            include_inactive=include_inactive,
            auth_context=ctx,
            session_factory=session_factory,
        )
    )


def load_exception_audit_trail(
    exception_id: int,
    *,
    auth_context: AuthContext | None = None,
    session_factory: SessionFactory | None = None,
    async_runner: Callable[
        [Awaitable[tuple[PerformanceExceptionAuditDTO, ...]]],
        tuple[PerformanceExceptionAuditDTO, ...],
    ]
    | None = None,
) -> tuple[PerformanceExceptionAuditDTO, ...]:
    """Enforces explicit manager auth and loads immutable audit logs for `exception_id`."""
    ctx = require_explicit_manager(auth_context)
    runner = async_runner if async_runner is not None else run_async
    return runner(
        get_performance_exception_audit_logs(
            exception_id,
            auth_context=ctx,
            session_factory=session_factory,
        )
    )


def load_driver_shifts_for_date(
    driver_key: str,
    shift_date: date,
    *,
    auth_context: AuthContext | None = None,
    session_factory: SessionFactory | None = None,
    async_runner: Callable[[Awaitable[Any]], Any] | None = None,
) -> tuple[SamsaraShiftRecordDTO, ...]:
    """Loads exact Samsara shifts for `(driver_key, shift_date)` via `load_driver_scorecard`."""
    ctx = require_explicit_manager(auth_context)
    runner = async_runner if async_runner is not None else run_async
    day_window = DateWindow(start_date=shift_date, end_date=shift_date)
    try:
        projection = runner(
            load_driver_scorecard(
                driver_key,
                window=day_window,
                as_of_date=shift_date,
                auth_context=ctx,
                session_factory=session_factory,
            )
        )
    except PerformanceNotFoundError:
        return ()
    return tuple(s for s in projection.shifts if s.shift_date == shift_date)


def submit_create_performance_exception(
    *,
    driver_identity: CanonicalDriverIdentity | str,
    shift_date: date,
    category: PerformanceExceptionCategory | str,
    is_excused: bool,
    exclusion_flags: ExceptionExclusionFlags,
    linked_shift_record_id: int | None = None,
    linked_logical_shift_key: str | None = None,
    scheduled_vehicle_id: str | None = None,
    scheduled_shift_key: str | None = None,
    duration_minutes: int | None = None,
    custom_reason: str | None = None,
    notes: str | None = None,
    today: date | None = None,
    auth_context: AuthContext | None = None,
    db_degraded: bool = False,
    session_factory: SessionFactory | None = None,
    async_runner: Callable[[Awaitable[Any]], Any] | None = None,
) -> PerformanceExceptionDTO:
    """Enforces manager auth + writable DB, validates inputs, and creates an exception."""
    ctx = require_explicit_manager(auth_context)
    _ensure_writable(db_degraded)
    cat_enum = _coerce_category(category)
    clean_reason = (custom_reason or "").strip() or None
    if cat_enum is PerformanceExceptionCategory.OTHER and clean_reason is None:
        raise ValueError(
            "custom_reason is required when category is PerformanceExceptionCategory.OTHER."
        )
    clean_notes = (notes or "").strip() or None
    runner = async_runner if async_runner is not None else run_async
    return runner(
        create_performance_exception(
            driver_identity=driver_identity,
            shift_date=shift_date,
            category=cat_enum,
            is_excused=bool(is_excused),
            exclusion_flags=exclusion_flags,
            scheduled_vehicle_id=scheduled_vehicle_id,
            scheduled_shift_key=scheduled_shift_key,
            linked_shift_record_id=linked_shift_record_id,
            linked_logical_shift_key=linked_logical_shift_key,
            duration_minutes=duration_minutes,
            custom_reason=clean_reason,
            notes=clean_notes,
            today=today,
            auth_context=ctx,
            session_factory=session_factory,
        )
    )


def submit_update_performance_exception(
    exception_id: int,
    *,
    expected_version: int,
    category: PerformanceExceptionCategory | str | None = None,
    is_excused: bool | None = None,
    exclusion_flags: ExceptionExclusionFlags | None = None,
    duration_minutes: Any = _KEEP,
    custom_reason: Any = _KEEP,
    notes: Any = _KEEP,
    today: date | None = None,
    auth_context: AuthContext | None = None,
    db_degraded: bool = False,
    session_factory: SessionFactory | None = None,
    async_runner: Callable[[Awaitable[Any]], Any] | None = None,
) -> PerformanceExceptionDTO:
    """Enforces manager auth + writable DB and updates an exception with optimistic locking."""
    ctx = require_explicit_manager(auth_context)
    _ensure_writable(db_degraded)
    cat_enum = _coerce_category(category) if category is not None else None
    clean_reason: str | None = None
    if custom_reason is not _KEEP:
        clean_reason = (
            (str(custom_reason).strip() or None) if custom_reason is not None else None
        )
        if cat_enum is PerformanceExceptionCategory.OTHER and clean_reason is None:
            raise ValueError(
                "custom_reason is required when category is PerformanceExceptionCategory.OTHER."
            )
    runner = async_runner if async_runner is not None else run_async
    kwargs: dict[str, Any] = {
        "expected_version": int(expected_version),
        "today": today,
        "auth_context": ctx,
        "session_factory": session_factory,
    }
    if cat_enum is not None:
        kwargs["category"] = cat_enum
    if is_excused is not None:
        kwargs["is_excused"] = bool(is_excused)
    if exclusion_flags is not None:
        kwargs["exclusion_flags"] = exclusion_flags
    if duration_minutes is not _KEEP:
        kwargs["duration_minutes"] = (
            int(duration_minutes) if duration_minutes is not None else None
        )
    if custom_reason is not _KEEP:
        kwargs["custom_reason"] = clean_reason
    if notes is not _KEEP:
        kwargs["notes"] = (str(notes).strip() or None) if notes is not None else None
    return runner(update_performance_exception(int(exception_id), **kwargs))


def submit_soft_delete_performance_exception(
    exception_id: int,
    *,
    expected_version: int,
    notes: str | None = None,
    auth_context: AuthContext | None = None,
    db_degraded: bool = False,
    session_factory: SessionFactory | None = None,
    async_runner: Callable[[Awaitable[Any]], Any] | None = None,
) -> PerformanceExceptionDTO:
    """Enforces manager auth + writable DB and soft-deletes an exception with optimistic locking."""
    ctx = require_explicit_manager(auth_context)
    _ensure_writable(db_degraded)
    clean_notes = (notes or "").strip() or None
    runner = async_runner if async_runner is not None else run_async
    return runner(
        soft_delete_performance_exception(
            int(exception_id),
            expected_version=int(expected_version),
            notes=clean_notes,
            auth_context=ctx,
            session_factory=session_factory,
        )
    )


def submit_reclassify_attendance_incident(
    *,
    incident_kind: str,
    record_id: int | None = None,
    is_excused: bool,
    expected_is_excused: bool | None = None,
    incident_category: str | None = None,
    notes: str | None = None,
    calendar_date: str | None = None,
    driver_name: str | None = None,
    vehicle_id: str | None = None,
    shift_key: str | None = None,
    auth_context: AuthContext | None = None,
    db_degraded: bool = False,
    session_factory: SessionFactory | None = None,
    async_runner: Callable[[Awaitable[Any]], Any] | None = None,
) -> VerifiedAttendanceEventDTO:
    """Enforces manager auth + writable DB and reclassifies a call-out or tardiness in place."""
    ctx = require_explicit_manager(auth_context)
    _ensure_writable(db_degraded)
    clean_kind = str(incident_kind or "").strip().lower()
    if clean_kind not in ("callout", "tardiness"):
        raise ValueError(
            f"incident_kind must be 'callout' or 'tardiness', got {incident_kind!r}"
        )
    typed_kind: Literal["callout", "tardiness"] = (
        "callout" if clean_kind == "callout" else "tardiness"
    )
    excused_bool = bool(is_excused)
    if typed_kind == "callout":
        if not excused_bool:
            resolved_category = "unexcused_callout"
        elif incident_category in EXCUSED_CALLOUT_CATEGORIES:
            resolved_category = incident_category
        else:
            resolved_category = "excused_other"
    else:
        resolved_category = "excused_tardy" if excused_bool else "unexcused_tardy"

    clean_notes = (notes or "").strip() if notes is not None else None
    runner = async_runner if async_runner is not None else run_async
    return runner(
        reclassify_attendance_incident(
            incident_kind=typed_kind,
            is_excused=excused_bool,
            record_id=int(record_id) if record_id is not None else None,
            incident_category=resolved_category,
            notes=clean_notes,
            calendar_date=calendar_date,
            driver_name=driver_name,
            vehicle_id=vehicle_id,
            shift_key=shift_key,
            expected_is_excused=expected_is_excused,
            auth_context=ctx,
            session_factory=session_factory,
        )
    )


def _build_driver_filter_options(
    items: Sequence[UnifiedIncidentRecordDTO],
    extra_identities: Sequence[CanonicalDriverIdentity] = (),
) -> tuple[list[str], dict[str, str]]:
    identities_by_key: dict[str, CanonicalDriverIdentity] = {}
    for ident in extra_identities:
        identities_by_key.setdefault(ident.canonical_key, ident)
    for item in items:
        identities_by_key.setdefault(
            item.driver_identity.canonical_key, item.driver_identity
        )
    sorted_keys = sorted(
        identities_by_key,
        key=lambda k: (
            identities_by_key[k].display_label.lower(),
            k,
        ),
    )
    options = [ALL_DRIVERS_OPTION, *sorted_keys]
    labels: dict[str, str] = {ALL_DRIVERS_OPTION: "All Drivers"}
    for key in sorted_keys:
        labels[key] = format_driver_display_badge(identities_by_key[key])
    return options, labels


def _build_category_filter_options(
    items: Sequence[UnifiedIncidentRecordDTO],
) -> list[str]:
    known_categories = [cat.value for cat in PerformanceExceptionCategory]
    extra_categories = sorted(
        {item.category for item in items if item.category not in known_categories}
    )
    return [ALL_CATEGORIES_OPTION, *known_categories, *extra_categories]


def _load_extra_driver_identities(
    *,
    window: DateWindow | None,
    ref_today: date,
    ctx: AuthContext,
    session_factory: SessionFactory | None,
    async_runner: Callable[[Awaitable[Any]], Any] | None,
) -> tuple[CanonicalDriverIdentity, ...]:
    overview_window = (
        window
        if window is not None
        else resolve_overview_date_window("60", today=ref_today)
    )
    runner = async_runner if async_runner is not None else run_async
    try:
        proj = runner(
            load_hub_overview(
                window=overview_window,
                as_of_date=ref_today,
                auth_context=ctx,
                session_factory=session_factory,
            )
        )
        return tuple(row.driver_identity for row in proj.rows)
    except Exception:
        logger.debug("Optional hub overview driver lookup skipped.", exc_info=True)
        return ()


def _format_shift_option_label(shift: SamsaraShiftRecordDTO) -> str:
    hrs = shift.driving_seconds // 3600
    mins = (shift.driving_seconds % 3600) // 60
    return (
        f"Shift #{shift.shift_record_id} · {shift.natural_shift_key} "
        f"({hrs:02d}:{mins:02d} drive)"
    )


def _render_create_exception_section(
    *,
    driver_keys: Sequence[str],
    driver_labels: Mapping[str, str],
    ref_today: date,
    ctx: AuthContext,
    db_degraded: bool,
    session_factory: SessionFactory | None,
    async_runner: Callable[[Awaitable[Any]], Any] | None,
) -> tuple[str | None, str | None, int | None]:
    """Renders the Manager-only Create Performance / Operational Exception section."""
    st.subheader("➕ Log Performance / Operational Exception")
    if not driver_keys:
        st.info("No drivers available to log an exception.")
        return None, None, None

    if st.session_state.get("perf_exc_create_driver_key") not in driver_keys:
        st.session_state["perf_exc_create_driver_key"] = driver_keys[0]

    c_col1, c_col2 = st.columns(2)
    with c_col1:
        create_driver_key = str(
            st.selectbox(
                "Driver",
                options=list(driver_keys),
                index=0,
                format_func=lambda k: driver_labels.get(str(k), str(k)),
                key="perf_exc_create_driver_key",
            )
        )
    with c_col2:
        create_shift_date = st.date_input(
            "Shift Date (PT)",
            value=ref_today,
            key="perf_exc_create_shift_date",
        )

    day_shifts: tuple[SamsaraShiftRecordDTO, ...] = ()
    try:
        day_shifts = load_driver_shifts_for_date(
            create_driver_key,
            create_shift_date,
            auth_context=ctx,
            session_factory=session_factory,
            async_runner=async_runner,
        )
    except Exception:
        logger.debug("Unable to load same-day shifts for linking.", exc_info=True)

    shifts_by_opt = {
        str(s.shift_record_id): s for s in day_shifts if s.shift_record_id is not None
    }
    shift_options = [NO_LINKED_SHIFT_OPTION, *shifts_by_opt.keys()]
    if st.session_state.get("perf_exc_create_linked_shift") not in shift_options:
        st.session_state["perf_exc_create_linked_shift"] = NO_LINKED_SHIFT_OPTION

    selected_shift_opt = str(
        st.selectbox(
            "Linked Samsara Shift (Optional)",
            options=shift_options,
            index=0,
            format_func=lambda opt: (
                "No linked shift"
                if str(opt) == NO_LINKED_SHIFT_OPTION
                else _format_shift_option_label(shifts_by_opt[str(opt)])
            ),
            key="perf_exc_create_linked_shift",
        )
    )

    category_values = [cat.value for cat in PerformanceExceptionCategory]
    create_category_val = str(
        st.selectbox(
            "Exception Category",
            options=category_values,
            index=0,
            format_func=lambda c: format_category_label(str(c)),
            key="perf_exc_create_category",
        )
    )
    cat_enum = PerformanceExceptionCategory(create_category_val)

    # Pre-widget category default sync (never mutates after checkboxes are instantiated)
    if st.session_state.get("perf_exc_create_last_category") != create_category_val:
        defaults = ExceptionExclusionFlags.default_for_category(cat_enum)
        st.session_state["perf_exc_create_is_excused"] = (
            ExceptionExclusionFlags.default_is_excused(cat_enum)
        )
        st.session_state["perf_exc_create_excl_attendance"] = (
            defaults.exclude_from_attendance
        )
        st.session_state["perf_exc_create_excl_punctuality"] = (
            defaults.exclude_from_punctuality
        )
        st.session_state["perf_exc_create_excl_drive_time"] = (
            defaults.exclude_from_drive_time
        )
        st.session_state["perf_exc_create_excl_target_rate"] = (
            defaults.exclude_from_target_rate
        )
        st.session_state["perf_exc_create_excl_incomplete_rate"] = (
            defaults.exclude_from_incomplete_rate
        )
        st.session_state["perf_exc_create_last_category"] = create_category_val

    create_is_excused = bool(
        st.checkbox(
            "Excused",
            key="perf_exc_create_is_excused",
        )
    )
    f1, f2, f3, f4, f5 = st.columns(5)
    with f1:
        excl_att = bool(
            st.checkbox("Excl: Attendance", key="perf_exc_create_excl_attendance")
        )
    with f2:
        excl_punc = bool(
            st.checkbox("Excl: Punctuality", key="perf_exc_create_excl_punctuality")
        )
    with f3:
        excl_drive = bool(
            st.checkbox("Excl: Drive Time", key="perf_exc_create_excl_drive_time")
        )
    with f4:
        excl_target = bool(
            st.checkbox("Excl: Target Rate", key="perf_exc_create_excl_target_rate")
        )
    with f5:
        excl_inc = bool(
            st.checkbox(
                "Excl: Incomplete Rate", key="perf_exc_create_excl_incomplete_rate"
            )
        )

    m_col1, m_col2, m_col3 = st.columns([2.0, 1.0, 2.0])
    with m_col1:
        create_custom_reason = str(
            st.text_input(
                "Custom Reason (required for Other)",
                value="",
                key="perf_exc_create_custom_reason",
            )
        )
    with m_col2:
        create_duration_raw = int(
            st.number_input(
                "Duration (min, 0=none)",
                min_value=0,
                value=0,
                step=5,
                key="perf_exc_create_duration_minutes",
            )
        )
    with m_col3:
        create_notes = str(
            st.text_input(
                "Manager Notes",
                value="",
                key="perf_exc_create_notes",
            )
        )

    is_future_tardiness = (
        cat_enum is PerformanceExceptionCategory.TARDINESS
        and create_shift_date > ref_today
    )
    if is_future_tardiness:
        st.warning(
            f"Cannot log a Tardiness exception for future shift date "
            f"{create_shift_date.isoformat()} (hub today is {ref_today.isoformat()}). "
            "Select today or a past date, or choose a non-tardiness category."
        )

    if st.button(
        "Create Exception",
        key="perf_exc_btn_create_submit",
        disabled=db_degraded or is_future_tardiness,
    ):
        linked_shift = (
            shifts_by_opt.get(selected_shift_opt)
            if selected_shift_opt != NO_LINKED_SHIFT_OPTION
            else None
        )
        flags = ExceptionExclusionFlags(
            exclude_from_attendance=excl_att,
            exclude_from_punctuality=excl_punc,
            exclude_from_drive_time=excl_drive,
            exclude_from_target_rate=excl_target,
            exclude_from_incomplete_rate=excl_inc,
        )
        try:
            saved = submit_create_performance_exception(
                driver_identity=create_driver_key,
                shift_date=create_shift_date,
                category=cat_enum,
                is_excused=create_is_excused,
                exclusion_flags=flags,
                linked_shift_record_id=(
                    linked_shift.shift_record_id if linked_shift is not None else None
                ),
                linked_logical_shift_key=(
                    linked_shift.natural_shift_key if linked_shift is not None else None
                ),
                duration_minutes=create_duration_raw
                if create_duration_raw > 0
                else None,
                custom_reason=create_custom_reason,
                notes=create_notes,
                today=ref_today,
                auth_context=ctx,
                db_degraded=db_degraded,
                session_factory=session_factory,
                async_runner=async_runner,
            )
        except ValueError:
            msg = (
                "Custom reason is required when category is 'Other'."
                if cat_enum is PerformanceExceptionCategory.OTHER
                else (
                    "Tardiness exceptions cannot be logged for future shift dates."
                    if is_future_tardiness
                    else "Invalid exception input. Please check the form fields and try again."
                )
            )
            st.error(msg)
            return "validation_error", msg, None
        except AuthorizationError:
            msg = "Dispatch Manager authorization is required to create exceptions."
            st.error(msg)
            return "unauthorized", msg, None
        except Exception:
            logger.exception("Failed to create performance exception.")
            msg = "Unable to save performance exception right now. Please try again shortly."
            st.warning(msg)
            return "error", msg, None

        msg = f"Created performance exception #{saved.exception_id}."
        st.session_state["perf_exc_feedback_success"] = msg
        st.success(msg)
        st.rerun()
        return "created", msg, saved.exception_id

    return None, None, None


def _render_edit_and_soft_delete_section(
    *,
    active_exceptions: Sequence[UnifiedIncidentRecordDTO],
    ctx: AuthContext,
    db_degraded: bool,
    session_factory: SessionFactory | None,
    async_runner: Callable[[Awaitable[Any]], Any] | None,
    ref_today: date | None = None,
) -> tuple[str | None, str | None, int | None]:
    """Renders Manager-only Edit and Soft-Delete controls with optimistic-lock conflict handling."""
    st.subheader("✏️ Edit / Soft-Delete Exception")
    if not active_exceptions:
        st.info("No active performance exceptions in the current view to edit.")
        return None, None, None

    exc_ids = [
        int(item.record_id) for item in active_exceptions if item.record_id is not None
    ]
    exc_by_id = {
        int(item.record_id): item
        for item in active_exceptions
        if item.record_id is not None
    }
    if not exc_ids:
        st.info("No active performance exceptions in the current view to edit.")
        return None, None, None

    prev_loaded_id = st.session_state.get("perf_exc_edit_loaded_id")
    target_disappeared = prev_loaded_id is not None and prev_loaded_id not in exc_by_id

    if st.session_state.get("perf_exc_edit_target_id") not in exc_by_id:
        st.session_state["perf_exc_edit_target_id"] = exc_ids[0]

    edit_target_id = int(
        st.selectbox(
            "Select Active Exception to Edit",
            options=exc_ids,
            index=0,
            format_func=lambda eid: (
                f"#{eid} · {exc_by_id[int(eid)].shift_date.isoformat()} · "
                f"{format_driver_display_badge(exc_by_id[int(eid)].driver_identity)} · "
                f"{format_category_label(exc_by_id[int(eid)].category, exc_by_id[int(eid)].custom_reason)}"
            ),
            key="perf_exc_edit_target_id",
        )
    )
    target = exc_by_id[edit_target_id]
    target_changed = prev_loaded_id is not None and prev_loaded_id != edit_target_id

    # Pre-widget state load (tracks loaded id + expected_version so stale concurrent edits conflict cleanly)
    if prev_loaded_id != edit_target_id:
        t_flags = target.exclusion_flags or ExceptionExclusionFlags()
        st.session_state["perf_exc_edit_expected_version"] = int(target.version or 1)
        st.session_state["perf_exc_edit_category"] = target.category
        st.session_state["perf_exc_edit_is_excused"] = bool(target.is_excused)
        st.session_state["perf_exc_edit_excl_attendance"] = (
            t_flags.exclude_from_attendance
        )
        st.session_state["perf_exc_edit_excl_punctuality"] = (
            t_flags.exclude_from_punctuality
        )
        st.session_state["perf_exc_edit_excl_drive_time"] = (
            t_flags.exclude_from_drive_time
        )
        st.session_state["perf_exc_edit_excl_target_rate"] = (
            t_flags.exclude_from_target_rate
        )
        st.session_state["perf_exc_edit_excl_incomplete_rate"] = (
            t_flags.exclude_from_incomplete_rate
        )
        st.session_state["perf_exc_edit_custom_reason"] = target.custom_reason or ""
        st.session_state["perf_exc_edit_duration_minutes"] = int(
            target.duration_minutes or 0
        )
        st.session_state["perf_exc_edit_notes"] = target.notes or ""
        st.session_state["perf_exc_edit_loaded_id"] = edit_target_id

    if target_disappeared:
        st.warning(
            f"Previously selected exception #{prev_loaded_id} is no longer active; "
            f"selection refreshed to #{edit_target_id}."
        )

    expected_version = int(
        st.session_state.get("perf_exc_edit_expected_version", target.version or 1)
    )
    category_values = [cat.value for cat in PerformanceExceptionCategory]
    if st.session_state.get("perf_exc_edit_category") not in category_values:
        st.session_state["perf_exc_edit_category"] = (
            target.category
            if target.category in category_values
            else category_values[0]
        )
    edit_category_val = str(
        st.selectbox(
            "Category",
            options=category_values,
            format_func=lambda c: format_category_label(str(c)),
            key="perf_exc_edit_category",
        )
    )
    edit_is_excused = bool(st.checkbox("Excused", key="perf_exc_edit_is_excused"))
    e1, e2, e3, e4, e5 = st.columns(5)
    with e1:
        e_att = bool(
            st.checkbox("Excl: Attendance", key="perf_exc_edit_excl_attendance")
        )
    with e2:
        e_punc = bool(
            st.checkbox("Excl: Punctuality", key="perf_exc_edit_excl_punctuality")
        )
    with e3:
        e_drive = bool(
            st.checkbox("Excl: Drive Time", key="perf_exc_edit_excl_drive_time")
        )
    with e4:
        e_target = bool(
            st.checkbox("Excl: Target Rate", key="perf_exc_edit_excl_target_rate")
        )
    with e5:
        e_inc = bool(
            st.checkbox(
                "Excl: Incomplete Rate", key="perf_exc_edit_excl_incomplete_rate"
            )
        )

    em1, em2, em3 = st.columns([2.0, 1.0, 2.0])
    with em1:
        edit_custom_reason = str(
            st.text_input(
                "Custom Reason (required for Other)",
                key="perf_exc_edit_custom_reason",
            )
        )
    with em2:
        edit_duration_raw = int(
            st.number_input(
                "Duration (min, 0=none)",
                min_value=0,
                step=5,
                key="perf_exc_edit_duration_minutes",
            )
        )
    with em3:
        edit_notes = str(st.text_input("Manager Notes", key="perf_exc_edit_notes"))

    effective_today = ref_today if ref_today is not None else get_hub_today()
    is_future_tardiness_edit = (
        edit_category_val == PerformanceExceptionCategory.TARDINESS.value
        and target.shift_date > effective_today
    )
    if is_future_tardiness_edit:
        st.warning(
            f"Cannot reclassify future shift date {target.shift_date.isoformat()} "
            f"as Tardiness (hub today is {effective_today.isoformat()})."
        )

    b_col1, b_col2 = st.columns(2)
    with b_col1:
        save_clicked = st.button(
            "Save Changes",
            key=f"perf_exc_btn_edit_save_{edit_target_id}",
            disabled=db_degraded or is_future_tardiness_edit,
        )
    with b_col2:
        delete_clicked = st.button(
            "Soft Delete Exception",
            key=f"perf_exc_btn_soft_delete_{edit_target_id}",
            disabled=db_degraded,
        )

    if (save_clicked or delete_clicked) and target_changed:
        msg = (
            f"Selection changed from exception #{prev_loaded_id} to #{edit_target_id}; "
            "action cancelled. Please review the refreshed record and try again."
        )
        st.warning(msg)
        return "stale_target", msg, edit_target_id

    if save_clicked:
        flags = ExceptionExclusionFlags(
            exclude_from_attendance=e_att,
            exclude_from_punctuality=e_punc,
            exclude_from_drive_time=e_drive,
            exclude_from_target_rate=e_target,
            exclude_from_incomplete_rate=e_inc,
        )
        try:
            updated = submit_update_performance_exception(
                edit_target_id,
                expected_version=expected_version,
                category=edit_category_val,
                is_excused=edit_is_excused,
                exclusion_flags=flags,
                duration_minutes=edit_duration_raw if edit_duration_raw > 0 else None,
                custom_reason=edit_custom_reason,
                notes=edit_notes,
                today=effective_today,
                auth_context=ctx,
                db_degraded=db_degraded,
                session_factory=session_factory,
                async_runner=async_runner,
            )
        except PerformanceConflictError:
            st.session_state.pop("perf_exc_edit_loaded_id", None)
            msg = (
                "This exception was modified by another manager. "
                "Reloaded latest version — please review and submit again."
            )
            st.session_state["perf_exc_feedback_warning"] = msg
            st.warning(msg)
            st.rerun()
            return "conflict", msg, edit_target_id
        except ValueError:
            msg = (
                "Custom reason is required when category is 'Other'."
                if edit_category_val == PerformanceExceptionCategory.OTHER.value
                else "Invalid exception input. Please check the form fields and try again."
            )
            st.error(msg)
            return "validation_error", msg, edit_target_id
        except AuthorizationError:
            msg = "Dispatch Manager authorization is required to update exceptions."
            st.error(msg)
            return "unauthorized", msg, edit_target_id
        except Exception:
            logger.exception("Failed to update performance exception.")
            msg = "Unable to update performance exception right now. Please try again shortly."
            st.warning(msg)
            return "error", msg, edit_target_id

        st.session_state.pop("perf_exc_edit_loaded_id", None)
        msg = f"Updated exception #{updated.exception_id} (v{updated.version})."
        st.session_state["perf_exc_feedback_success"] = msg
        st.success(msg)
        st.rerun()
        return "updated", msg, updated.exception_id

    if delete_clicked:
        try:
            deleted = submit_soft_delete_performance_exception(
                edit_target_id,
                expected_version=expected_version,
                notes=edit_notes,
                auth_context=ctx,
                db_degraded=db_degraded,
                session_factory=session_factory,
                async_runner=async_runner,
            )
        except PerformanceConflictError:
            st.session_state.pop("perf_exc_edit_loaded_id", None)
            msg = (
                "This exception was modified by another manager before soft delete. "
                "Please review the latest version and try again."
            )
            st.session_state["perf_exc_feedback_warning"] = msg
            st.warning(msg)
            st.rerun()
            return "conflict", msg, edit_target_id
        except AuthorizationError:
            msg = (
                "Dispatch Manager authorization is required to soft-delete exceptions."
            )
            st.error(msg)
            return "unauthorized", msg, edit_target_id
        except Exception:
            logger.exception("Failed to soft-delete performance exception.")
            msg = "Unable to soft-delete performance exception right now. Please try again shortly."
            st.warning(msg)
            return "error", msg, edit_target_id

        st.session_state.pop("perf_exc_edit_loaded_id", None)
        st.session_state.pop("perf_exc_edit_target_id", None)
        msg = f"Soft-deleted exception #{deleted.exception_id} (v{deleted.version})."
        st.session_state["perf_exc_feedback_success"] = msg
        st.success(msg)
        st.rerun()
        return "soft_deleted", msg, deleted.exception_id

    return None, None, None


def _render_attendance_reclassification_section(
    *,
    attendance_items: Sequence[UnifiedIncidentRecordDTO],
    ctx: AuthContext,
    db_degraded: bool,
    session_factory: SessionFactory | None,
    async_runner: Callable[[Awaitable[Any]], Any] | None,
) -> tuple[str | None, str | None]:
    """Renders Manager-only in-place Call-Out / Tardiness reclassification controls."""
    st.subheader("🔄 Reclassify Attendance Incident (Call-Out / Tardiness)")
    if not attendance_items:
        st.info(
            "No call-out or tardiness ledger entries in the current view to reclassify."
        )
        return None, None

    att_keys = [_attendance_item_key(item) for item in attendance_items]
    att_by_key = {_attendance_item_key(item): item for item in attendance_items}

    prev_loaded_key = st.session_state.get("perf_exc_reclass_loaded_key")
    reclass_disappeared = (
        prev_loaded_key is not None and prev_loaded_key not in att_by_key
    )

    if st.session_state.get("perf_exc_reclass_target_key") not in att_by_key:
        st.session_state["perf_exc_reclass_target_key"] = att_keys[0]

    reclass_key = str(
        st.selectbox(
            "Select Call-Out or Tardiness Entry",
            options=att_keys,
            index=0,
            format_func=lambda k: (
                f"{format_source_badge(att_by_key[str(k)].source_kind)} {_incident_record_tag(att_by_key[str(k)])} · "
                f"{att_by_key[str(k)].shift_date.isoformat()} · "
                f"{format_driver_display_badge(att_by_key[str(k)].driver_identity)} · "
                f"{'Excused' if att_by_key[str(k)].is_excused else 'Unexcused'}"
            ),
            key="perf_exc_reclass_target_key",
        )
    )
    att_item = att_by_key[reclass_key]
    reclass_changed = prev_loaded_key is not None and prev_loaded_key != reclass_key

    if prev_loaded_key != reclass_key:
        st.session_state["perf_exc_reclass_expected_excused"] = bool(
            att_item.is_excused
        )
        st.session_state["perf_exc_reclass_is_excused"] = bool(att_item.is_excused)
        st.session_state["perf_exc_reclass_callout_category"] = (
            att_item.category
            if att_item.category in EXCUSED_CALLOUT_CATEGORIES
            else "excused_other"
        )
        st.session_state["perf_exc_reclass_notes"] = att_item.notes or ""
        st.session_state["perf_exc_reclass_loaded_key"] = reclass_key

    if reclass_disappeared:
        st.warning(
            "Previously selected attendance incident is no longer in the current view; "
            "selection refreshed."
        )

    expected_excused = bool(
        st.session_state.get("perf_exc_reclass_expected_excused", att_item.is_excused)
    )
    reclass_is_excused = bool(st.checkbox("Excused", key="perf_exc_reclass_is_excused"))
    reclass_cat: str | None = None
    if att_item.source_kind == "callout" and reclass_is_excused:
        reclass_cat = str(
            st.selectbox(
                "Excused Call-Out Category",
                options=list(EXCUSED_CALLOUT_CATEGORIES),
                index=0,
                format_func=lambda c: format_category_label(str(c)),
                key="perf_exc_reclass_callout_category",
            )
        )
    reclass_notes = str(
        st.text_input("Reclassification Notes", key="perf_exc_reclass_notes")
    )

    if st.button(
        "Save Classification",
        key=f"perf_exc_btn_reclass_save_{reclass_key}",
        disabled=db_degraded,
    ):
        if reclass_changed:
            msg = (
                "Attendance incident selection changed before save; action cancelled. "
                "Please review the refreshed entry and try again."
            )
            st.warning(msg)
            return "stale_target", msg
        try:
            updated_att = submit_reclassify_attendance_incident(
                incident_kind=att_item.source_kind,
                record_id=att_item.record_id,
                is_excused=reclass_is_excused,
                expected_is_excused=expected_excused,
                incident_category=reclass_cat,
                notes=reclass_notes,
                calendar_date=att_item.shift_date.isoformat(),
                driver_name=(
                    att_item.driver_identity.scheduler_driver_name
                    or att_item.driver_identity.display_label
                ),
                vehicle_id=att_item.scheduled_vehicle_id,
                shift_key=att_item.scheduled_shift_key,
                auth_context=ctx,
                db_degraded=db_degraded,
                session_factory=session_factory,
                async_runner=async_runner,
            )
        except (PerformanceConflictError, AttendanceConflictError):
            st.session_state.pop("perf_exc_reclass_loaded_key", None)
            msg = (
                "This attendance incident was reclassified by another manager. "
                "Please review the latest status and try again."
            )
            st.session_state["perf_exc_feedback_warning"] = msg
            st.warning(msg)
            st.rerun()
            return "conflict", msg
        except AuthorizationError:
            msg = "Dispatch Manager authorization is required to reclassify attendance incidents."
            st.error(msg)
            return "unauthorized", msg
        except Exception:
            logger.exception("Failed to reclassify attendance incident.")
            msg = "Unable to reclassify attendance incident right now. Please try again shortly."
            st.warning(msg)
            return "error", msg

        st.session_state.pop("perf_exc_reclass_loaded_key", None)
        status_txt = "Excused" if updated_att.is_excused else "Unexcused"
        msg = f"Reclassified {format_source_badge(att_item.source_kind)} {_incident_record_tag(att_item)} to {status_txt}."
        st.session_state["perf_exc_feedback_success"] = msg
        st.success(msg)
        st.rerun()
        return "reclassified", msg

    return None, None


def _seed_initial_exceptions_window_state(
    initial_window: DateWindow | None,
    *,
    ref_today: date,
) -> None:
    """Seeds `perf_exc_date_mode` (and custom dates) before widget creation when navigated."""
    if initial_window is None or "perf_exc_date_mode" in st.session_state:
        return
    if (
        initial_window.end_date == ref_today
        and initial_window.num_days in _EXC_PRESET_DAYS_TO_MODE
    ):
        st.session_state["perf_exc_date_mode"] = _EXC_PRESET_DAYS_TO_MODE[
            initial_window.num_days
        ]
    else:
        st.session_state["perf_exc_date_mode"] = "Custom Range"
        st.session_state["perf_exc_custom_start"] = initial_window.start_date
        st.session_state["perf_exc_custom_end"] = initial_window.end_date


def render_performance_exceptions_view(
    *,
    selected_driver_key: str | None = None,
    initial_window: DateWindow | None = None,
    auth_context: AuthContext | None = None,
    session_factory: SessionFactory | None = None,
    as_of_date: date | None = None,
    async_runner: Callable[[Awaitable[Any]], Any] | None = None,
) -> ExceptionsViewResult | None:
    """Renders the Manager Incident & Exception Eligibility view (Rows 34a–34b)."""
    try:
        ctx = require_explicit_manager(auth_context)
    except AuthorizationError:
        st.error(
            "Dispatch Manager authorization is required to view Incident & Exception Eligibility."
        )
        return None

    db_degraded = bool(st.session_state.get("db_read_error", False))
    if db_degraded:
        st.warning(
            "Database connection is currently degraded. Incident & Exception Eligibility "
            "is temporarily unavailable until connectivity is restored."
        )
        return None

    st.subheader("🛡️ Incident & Exception Eligibility")
    st.caption(
        "Unified single-source ledger of Call-Outs, Tardiness, and Operational Exceptions "
        "with provenance, independent metric exclusion flags, and immutable audit history."
    )

    flash_success = st.session_state.pop("perf_exc_feedback_success", None)
    if isinstance(flash_success, str) and flash_success.strip():
        st.success(flash_success)
    flash_warning = st.session_state.pop("perf_exc_feedback_warning", None)
    if isinstance(flash_warning, str) and flash_warning.strip():
        st.warning(flash_warning)

    ref_today = as_of_date if as_of_date is not None else get_hub_today()
    _seed_initial_exceptions_window_state(initial_window, ref_today=ref_today)
    if st.session_state.get("perf_exc_date_mode") not in EXC_DATE_MODE_OPTIONS:
        st.session_state["perf_exc_date_mode"] = DEFAULT_EXC_DATE_MODE

    top_col1, top_col2 = st.columns([2.0, 1.5])
    with top_col1:
        date_mode = str(
            st.selectbox(
                "Date Range",
                options=list(EXC_DATE_MODE_OPTIONS),
                key="perf_exc_date_mode",
            )
        )
    with top_col2:
        include_inactive = bool(
            st.checkbox(
                "Include inactive / soft-deleted",
                value=False,
                key="perf_exc_include_inactive",
            )
        )

    custom_start: date | None = None
    custom_end: date | None = None
    if date_mode == "Custom Range":
        raw_start = st.session_state.get("perf_exc_custom_start")
        default_start = (
            raw_start
            if isinstance(raw_start, date) and not isinstance(raw_start, datetime)
            else ref_today - timedelta(days=59)
        )
        raw_end = st.session_state.get("perf_exc_custom_end")
        default_end = (
            raw_end
            if isinstance(raw_end, date) and not isinstance(raw_end, datetime)
            else ref_today
        )
        d_col1, d_col2 = st.columns(2)
        with d_col1:
            custom_start = st.date_input(
                "Start Date (PT)",
                value=default_start,
                key="perf_exc_custom_start",
            )
        with d_col2:
            custom_end = st.date_input(
                "End Date (PT)",
                value=default_end,
                key="perf_exc_custom_end",
            )

    try:
        window = resolve_exceptions_date_window(
            date_mode,
            today=ref_today,
            custom_start=custom_start,
            custom_end=custom_end,
        )
    except ValueError:
        st.error("Custom start date must be on or before end date.")
        return None

    try:
        raw_incidents = load_unified_incidents(
            window=window,
            driver_key=None,
            include_inactive=include_inactive,
            auth_context=ctx,
            session_factory=session_factory,
            async_runner=async_runner,
        )
    except AuthorizationError:
        st.error(
            "Dispatch Manager authorization is required to view Incident & Exception Eligibility."
        )
        return None
    except Exception:
        logger.exception("Failed to load unified incidents and performance exceptions.")
        st.warning(
            "Unable to load incident and exception records right now. Please try again shortly."
        )
        return None

    extra_identities = _load_extra_driver_identities(
        window=window,
        ref_today=ref_today,
        ctx=ctx,
        session_factory=session_factory,
        async_runner=async_runner,
    )
    driver_options, driver_labels = _build_driver_filter_options(
        raw_incidents, extra_identities=extra_identities
    )
    category_options = _build_category_filter_options(raw_incidents)

    requested_driver_key = (
        selected_driver_key.strip()
        if isinstance(selected_driver_key, str) and selected_driver_key.strip()
        else None
    )
    last_requested_driver = st.session_state.get("perf_exc_last_requested_driver_key")
    apply_requested_driver = (
        requested_driver_key is not None
        and requested_driver_key != last_requested_driver
    )
    if apply_requested_driver and requested_driver_key in driver_options:
        st.session_state["perf_exc_driver_filter"] = requested_driver_key
    elif st.session_state.get("perf_exc_driver_filter") not in driver_options:
        st.session_state["perf_exc_driver_filter"] = ALL_DRIVERS_OPTION
    st.session_state["perf_exc_last_requested_driver_key"] = requested_driver_key
    if st.session_state.get("perf_exc_source_filter") not in EXC_SOURCE_OPTIONS:
        st.session_state["perf_exc_source_filter"] = "All"
    if st.session_state.get("perf_exc_category_filter") not in category_options:
        st.session_state["perf_exc_category_filter"] = ALL_CATEGORIES_OPTION

    f_col1, f_col2, f_col3 = st.columns(3)
    with f_col1:
        driver_filter = str(
            st.selectbox(
                "Driver",
                options=driver_options,
                index=0,
                format_func=lambda k: driver_labels.get(str(k), str(k)),
                key="perf_exc_driver_filter",
            )
        )
    with f_col2:
        source_filter = str(
            st.selectbox(
                "Source / Provenance",
                options=list(EXC_SOURCE_OPTIONS),
                index=0,
                key="perf_exc_source_filter",
            )
        )
    with f_col3:
        category_filter = str(
            st.selectbox(
                "Category",
                options=category_options,
                index=0,
                format_func=lambda c: (
                    "All Categories"
                    if str(c) == ALL_CATEGORIES_OPTION
                    else format_category_label(str(c))
                ),
                key="perf_exc_category_filter",
            )
        )

    visible_incidents = filter_unified_incidents(
        raw_incidents,
        driver_filter=driver_filter,
        source_filter=source_filter,
        category_filter=category_filter,
    )

    selected_audit_id: int | None = None
    audit_logs: tuple[PerformanceExceptionAuditDTO, ...] = ()

    if not visible_incidents:
        st.info("No incidents or performance exceptions match the selected filters.")
    else:
        st.dataframe(
            build_unified_incidents_df(visible_incidents),
            width="stretch",
            hide_index=True,
        )

        st.subheader("📜 Exception Audit Trail")
        exception_items = [
            item
            for item in visible_incidents
            if item.source_kind == "performance_exception"
        ]
        if not exception_items:
            st.info(
                "No performance exception entries in the current view to inspect audit history."
            )
        else:
            exc_ids = [
                int(item.record_id)
                for item in exception_items
                if item.record_id is not None
            ]
            exc_by_id = {
                int(item.record_id): item
                for item in exception_items
                if item.record_id is not None
            }

            if st.session_state.get("perf_exc_selected_audit_id") not in exc_by_id:
                st.session_state["perf_exc_selected_audit_id"] = exc_ids[0]

            selected_audit_id = int(
                st.selectbox(
                    "Inspect Audit History for Exception",
                    options=exc_ids,
                    index=0,
                    format_func=lambda eid: (
                        f"#{eid} · {exc_by_id[int(eid)].shift_date.isoformat()} · "
                        f"{format_driver_display_badge(exc_by_id[int(eid)].driver_identity)} · "
                        f"{format_category_label(exc_by_id[int(eid)].category, exc_by_id[int(eid)].custom_reason)} "
                        f"({'Active' if exc_by_id[int(eid)].is_active else 'Inactive'})"
                    ),
                    key="perf_exc_selected_audit_id",
                )
            )

            try:
                audit_logs = load_exception_audit_trail(
                    selected_audit_id,
                    auth_context=ctx,
                    session_factory=session_factory,
                    async_runner=async_runner,
                )
            except AuthorizationError:
                st.error(
                    "Dispatch Manager authorization is required to inspect exception audit history."
                )
                return None
            except Exception:
                logger.exception("Failed to load performance exception audit logs.")
                st.warning(
                    "Unable to load exception audit history right now. Please try again shortly."
                )
                audit_logs = ()
            else:
                if not audit_logs:
                    st.info("No audit log entries recorded for this exception.")
                else:
                    st.dataframe(
                        build_exception_audit_df(audit_logs),
                        width="stretch",
                        hide_index=True,
                    )

    # Row 34b — Manager-only mutation sections
    last_status: str | None = None
    last_msg: str | None = None
    last_saved_id: int | None = None

    create_driver_keys = [k for k in driver_options if k != ALL_DRIVERS_OPTION]
    if (
        apply_requested_driver
        and requested_driver_key is not None
        and requested_driver_key in create_driver_keys
    ):
        st.session_state["perf_exc_create_driver_key"] = requested_driver_key
    c_status, c_msg, c_id = _render_create_exception_section(
        driver_keys=create_driver_keys,
        driver_labels=driver_labels,
        ref_today=ref_today,
        ctx=ctx,
        db_degraded=db_degraded,
        session_factory=session_factory,
        async_runner=async_runner,
    )
    if c_status is not None:
        last_status, last_msg, last_saved_id = c_status, c_msg, c_id

    active_exceptions = [
        item
        for item in visible_incidents
        if item.source_kind == "performance_exception" and item.is_active
    ]
    e_status, e_msg, e_id = _render_edit_and_soft_delete_section(
        active_exceptions=active_exceptions,
        ctx=ctx,
        db_degraded=db_degraded,
        session_factory=session_factory,
        async_runner=async_runner,
        ref_today=ref_today,
    )
    if e_status is not None:
        last_status, last_msg, last_saved_id = e_status, e_msg, e_id

    attendance_items = [
        item
        for item in visible_incidents
        if item.source_kind in ("callout", "tardiness")
    ]
    r_status, r_msg = _render_attendance_reclassification_section(
        attendance_items=attendance_items,
        ctx=ctx,
        db_degraded=db_degraded,
        session_factory=session_factory,
        async_runner=async_runner,
    )
    if r_status is not None:
        last_status, last_msg = r_status, r_msg

    return ExceptionsViewResult(
        date_mode=date_mode,
        window=window,
        driver_filter=driver_filter,
        source_filter=source_filter,
        category_filter=category_filter,
        include_inactive=include_inactive,
        visible_incidents=visible_incidents,
        selected_audit_exception_id=selected_audit_id,
        audit_logs=audit_logs,
        last_action_status=last_status,
        last_action_message=last_msg,
        last_saved_exception_id=last_saved_id,
    )


__all__ = [
    "ALL_CATEGORIES_OPTION",
    "ALL_DRIVERS_OPTION",
    "DEFAULT_EXC_DATE_MODE",
    "EXCUSED_CALLOUT_CATEGORIES",
    "EXC_DATE_MODE_OPTIONS",
    "EXC_SOURCE_OPTIONS",
    "NO_LINKED_SHIFT_OPTION",
    "ExceptionsViewResult",
    "build_exception_audit_df",
    "build_unified_incidents_df",
    "filter_unified_incidents",
    "format_audit_payload_summary",
    "format_category_label",
    "format_driver_display_badge",
    "format_incident_timing",
    "format_linked_shift",
    "format_source_badge",
    "load_driver_shifts_for_date",
    "load_exception_audit_trail",
    "load_unified_incidents",
    "render_performance_exceptions_view",
    "resolve_exceptions_date_window",
    "run_async",
    "submit_create_performance_exception",
    "submit_reclassify_attendance_incident",
    "submit_soft_delete_performance_exception",
    "submit_update_performance_exception",
]
