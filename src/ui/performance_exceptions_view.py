"""Manager-only Incident & Exception Eligibility view (`src/ui/performance_exceptions_view.py`, Row 34a).

Row 34a scope (strictly READ-ONLY):
- Fail-closed server-side `require_explicit_manager(auth_context)` before any DB query or UI render.
- Unified single-source incident listing across Call-Out Ledger, Tardiness Ledger, and
  Performance Exceptions via `src.performance_service.list_unified_incidents_and_exceptions`.
- Date range filtering including `All History (Outside Rolling)` and `Custom Range` so incidents
  older than the default 60-day rolling filter are cleanly discoverable and inspectable.
- Driver (active + archived), source/provenance, category, and include-inactive/soft-deleted filters.
- Read-only immutable audit trail inspector via `src.performance_service.get_performance_exception_audit_logs`.
- Owns `perf_exc_*` Streamlit widget/session keys exclusively and never imports SQLAlchemy or store modules.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

import pandas as pd
import streamlit as st

from src.auth import AuthContext, AuthorizationError, require_explicit_manager
from src.history_store import run_async
from src.models import get_hub_today
from src.performance_models import (
    CanonicalDriverIdentity,
    DateWindow,
    DriverIdentityKind,
    PerformanceExceptionAuditDTO,
    PerformanceExceptionCategory,
)
from src.performance_service import (
    SessionFactory,
    UnifiedIncidentRecordDTO,
    get_performance_exception_audit_logs,
    list_unified_incidents_and_exceptions,
)
from src.ui.performance_overview_view import resolve_overview_date_window

logger = logging.getLogger(__name__)

ALL_DRIVERS_OPTION: str = "__all__"
ALL_CATEGORIES_OPTION: str = "All"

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
    """Read-only result returned by `render_performance_exceptions_view` (Row 34a)."""

    date_mode: str
    window: DateWindow | None
    driver_filter: str = ALL_DRIVERS_OPTION
    source_filter: str = "All"
    category_filter: str = ALL_CATEGORIES_OPTION
    include_inactive: bool = False
    visible_incidents: tuple[UnifiedIncidentRecordDTO, ...] = ()
    selected_audit_exception_id: int | None = None
    audit_logs: tuple[PerformanceExceptionAuditDTO, ...] = ()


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

    seen_keys: set[tuple[str, int]] = set()
    filtered: list[UnifiedIncidentRecordDTO] = []
    for item in items:
        dedup_key = (item.source_kind, int(item.record_id))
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


def _build_driver_filter_options(
    items: Sequence[UnifiedIncidentRecordDTO],
) -> tuple[list[str], dict[str, str]]:
    identities_by_key: dict[str, CanonicalDriverIdentity] = {}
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


def render_performance_exceptions_view(
    *,
    auth_context: AuthContext | None = None,
    session_factory: SessionFactory | None = None,
    as_of_date: date | None = None,
    async_runner: Callable[[Awaitable[Any]], Any] | None = None,
) -> ExceptionsViewResult | None:
    """Renders the read-only Manager Incident & Exception Eligibility view (Row 34a)."""
    try:
        ctx = require_explicit_manager(auth_context)
    except AuthorizationError:
        st.error(
            "Dispatch Manager authorization is required to view Incident & Exception Eligibility."
        )
        return None

    if bool(st.session_state.get("db_read_error", False)):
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

    ref_today = as_of_date if as_of_date is not None else get_hub_today()

    top_col1, top_col2 = st.columns([2.0, 1.5])
    with top_col1:
        date_mode = str(
            st.selectbox(
                "Date Range",
                options=list(EXC_DATE_MODE_OPTIONS),
                index=EXC_DATE_MODE_OPTIONS.index(DEFAULT_EXC_DATE_MODE),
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
        d_col1, d_col2 = st.columns(2)
        with d_col1:
            custom_start = st.date_input(
                "Start Date (PT)",
                value=ref_today - timedelta(days=59),
                key="perf_exc_custom_start",
            )
        with d_col2:
            custom_end = st.date_input(
                "End Date (PT)",
                value=ref_today,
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

    driver_options, driver_labels = _build_driver_filter_options(raw_incidents)
    category_options = _build_category_filter_options(raw_incidents)

    if st.session_state.get("perf_exc_driver_filter") not in driver_options:
        st.session_state["perf_exc_driver_filter"] = ALL_DRIVERS_OPTION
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

    if not visible_incidents:
        st.info("No incidents or performance exceptions match the selected filters.")
        return ExceptionsViewResult(
            date_mode=date_mode,
            window=window,
            driver_filter=driver_filter,
            source_filter=source_filter,
            category_filter=category_filter,
            include_inactive=include_inactive,
            visible_incidents=(),
            selected_audit_exception_id=None,
            audit_logs=(),
        )

    st.dataframe(
        build_unified_incidents_df(visible_incidents),
        width="stretch",
        hide_index=True,
    )

    # Read-only immutable audit trail inspector for performance_exception entries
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
        return ExceptionsViewResult(
            date_mode=date_mode,
            window=window,
            driver_filter=driver_filter,
            source_filter=source_filter,
            category_filter=category_filter,
            include_inactive=include_inactive,
            visible_incidents=visible_incidents,
            selected_audit_exception_id=None,
            audit_logs=(),
        )

    exc_ids = [int(item.record_id) for item in exception_items]
    exc_by_id = {int(item.record_id): item for item in exception_items}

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
        return ExceptionsViewResult(
            date_mode=date_mode,
            window=window,
            driver_filter=driver_filter,
            source_filter=source_filter,
            category_filter=category_filter,
            include_inactive=include_inactive,
            visible_incidents=visible_incidents,
            selected_audit_exception_id=selected_audit_id,
            audit_logs=(),
        )

    if not audit_logs:
        st.info("No audit log entries recorded for this exception.")
    else:
        st.dataframe(
            build_exception_audit_df(audit_logs),
            width="stretch",
            hide_index=True,
        )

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
    )


__all__ = [
    "ALL_CATEGORIES_OPTION",
    "ALL_DRIVERS_OPTION",
    "DEFAULT_EXC_DATE_MODE",
    "EXC_DATE_MODE_OPTIONS",
    "EXC_SOURCE_OPTIONS",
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
    "load_exception_audit_trail",
    "load_unified_incidents",
    "render_performance_exceptions_view",
    "resolve_exceptions_date_window",
    "run_async",
]
