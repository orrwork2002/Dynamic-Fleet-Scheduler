"""Manager-only Driver Scorecard drill-down view (`src/ui/driver_scorecard_view.py`, Row 30a).

Enforces fail-closed server-side `require_explicit_manager(auth_context)` before
any DB query or UI render, delegates all metric computations to
`src.performance_service` (`load_driver_scorecard`, `load_hub_overview`), reuses
pure formatting/window helpers from `src.performance_engine` and
`src.ui.performance_overview_view`, and owns `scorecard_*` widget/session keys
exclusively.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, MutableMapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

import pandas as pd
import streamlit as st

from src.auth import AuthContext, AuthorizationError, require_explicit_manager
from src.history_store import run_async
from src.models import get_hub_today
from src.performance_engine import (
    PT_TZ,
    SPEEDING_UNAVAILABLE_LABEL,
    build_driver_shift_drilldown,
    format_seconds_hm,
    format_speeding_provenance_label,
    round_half_up_pct,
)
from src.performance_models import (
    CancellationEventDTO,
    DateWindow,
    DriverScorecardProjection,
    ExceptionExclusionFlags,
    MetricSkipReason,
    MetricValueWithEligibility,
    PerformanceExceptionCategory,
    PerformanceExceptionDTO,
    PerformancePolicyConfig,
    SpeedingProvenance,
)
from src.performance_service import (
    SessionFactory,
    create_performance_exception,
    load_driver_scorecard,
    load_hub_overview,
)
from src.ui.performance_overview_view import (
    DEFAULT_OVERVIEW_PRESET,
    OVERVIEW_PRESET_OPTIONS,
    format_overview_row_label,
    format_period_delta,
    resolve_overview_date_window,
)
from src.ui.scorecard_coaching import (
    ScorecardCoachingResult,
    ScorecardPrintResult,
    render_employee_print_section,
    render_scorecard_coaching_section,
)

logger = logging.getLogger(__name__)

_PRESET_DAYS_TO_LABEL: dict[int, str] = {
    14: "Last 14 days",
    30: "Last 30 days",
    60: "Last 60 days",
    90: "Last 90 days",
}

SCORECARD_PENDING_REASON_RESET_KEY: str = "scorecard_pending_reason_reset"
SCORECARD_FEEDBACK_SUCCESS_KEY: str = "scorecard_feedback_success"

_SCORECARD_PERSISTENT_CONTROL_KEYS: frozenset[str] = frozenset(
    {
        "scorecard_driver_key",
        "scorecard_date_preset",
        "scorecard_custom_start",
        "scorecard_custom_end",
        "scorecard_active_driver_key",
        "scorecard_active_window_start",
        "scorecard_active_window_end",
        "scorecard_last_requested_driver_key",
    }
)

_CANCELLATION_KIND_LABELS: dict[str, str] = {
    "callout": "Call-Out",
    "time_off_request": "Time-Off Request",
    "giveaway_request": "Shift Giveaway",
    "late_cancellation_exception": "Late Cancellation Exception",
}

_ON_TIME_SOURCE_NOTE: str = (
    "Verified attendance ledger only (never inferred from departure delay)."
)
_DEPARTURE_DELAY_DISCLAIMER: str = (
    "Informational productivity indicator only — non-ranking and never used as "
    "attendance or late-arrival proof."
)


@dataclass(frozen=True)
class ScorecardDriverOptionDTO:
    """Selectable active or archived driver entry for the scorecard dropdown."""

    canonical_key: str
    display_label: str
    is_active_roster: bool
    shift_type: str | None
    formatted_label: str


@dataclass(frozen=True)
class ScorecardAttendanceViewDTO:
    """Formatted verified attendance & chronological cancellation history section."""

    total_scheduled_shifts: int
    effective_scheduled_shifts: int
    verified_worked_opportunities: int
    unexcused_absences: int
    excused_absences: int
    unexcused_tardies: int
    excused_tardies: int
    on_time_pct_text: str
    on_time_source_note: str
    on_time_eligibility_badge: str
    reliability_pct_text: str
    avg_minutes_late_text: str
    cancellation_count: int
    cancellation_rows: tuple[dict[str, Any], ...] = ()
    applied_exception_reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class ScorecardProductivityViewDTO:
    """Formatted raw/adjusted/credited productivity, duty completeness, and departure delay."""

    total_shifts: int
    raw_total_driving_hm: str
    raw_avg_driving_hm: str
    adjusted_eligible_drive_n: int
    adjusted_avg_driving_hm: str
    adjusted_avg_driving_delta: str
    credited_avg_driving_hm: str
    credited_drive_score_text: str
    credited_drive_score_delta: str
    credited_drive_eligibility_badge: str
    driving_target_minutes: int
    driving_target_hm: str
    raw_target_attainment_text: str
    adjusted_target_attainment_text: str
    adjusted_target_eligible_n: int
    shifts_gte_6h: int
    shifts_gte_6h30_fixed: int
    shifts_gte_7h: int
    shifts_gte_target: int
    shifts_lt_6h: int
    shifts_lt_4h: int
    raw_short_shift_rate_text: str
    adjusted_short_shift_rate_text: str
    adjusted_short_eligible_n: int
    avg_on_duty_hm: str
    avg_on_duty_delta: str
    duty_eligible_n: int
    duty_incomplete_n: int
    duty_incomplete_badge: str | None
    avg_break_hm: str
    break_n: int
    departure_delay_text: str
    departure_delay_excluded_n: int
    departure_delay_disclaimer: str
    applied_exception_reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class ScorecardSafetyViewDTO:
    """Formatted pooled speeding safety summary with exact provenance & denominator."""

    total_speeding_hm: str
    total_speed_tracked_hm: str
    eligible_n: int
    pooled_speeding_text: str
    provenance: SpeedingProvenance
    provenance_label: str
    pooled_speeding_delta: str
    eligibility_badge: str
    approx_vs_total_drive_text: str | None = None


@dataclass(frozen=True)
class ScorecardShiftTargetDTO:
    """Stable shift target identity for the Add Reason / Excuse form (`scorecard_*`)."""

    canonical_driver_key: str
    window_start: date
    window_end: date
    shift_record_id: int | None
    logical_shift_key: str
    shift_date: date


@dataclass(frozen=True)
class ScorecardShiftRowViewDTO:
    """Formatted chronological shift drill-down row with stable action key."""

    shift_date_text: str
    departure_pt_text: str
    return_pt_text: str
    driving_hm: str
    on_duty_text: str
    break_hm: str
    speeding_hm: str
    departure_delay_text: str
    is_short_shift: bool
    needs_reason_prompt: bool
    short_shift_badge: str
    duty_incomplete: bool
    exception_reasons: tuple[str, ...]
    explanations_text: str
    shift_record_id: int | None
    logical_shift_key: str
    shift_date: date
    canonical_driver_key: str
    action_button_key: str


@dataclass(frozen=True)
class DriverScorecardViewModel:
    """Complete pure presentation model for Row 30a–30b driver scorecard sections."""

    driver_key: str
    display_label: str
    status_badge: str
    shift_badge: str
    window: DateWindow
    window_label: str
    latest_shift_date_text: str
    days_with_data: int
    total_shifts: int
    coverage_warnings: tuple[str, ...]
    attendance: ScorecardAttendanceViewDTO
    productivity: ScorecardProductivityViewDTO
    safety: ScorecardSafetyViewDTO
    period_deltas: dict[str, str] = field(default_factory=dict)
    metric_eligibility_badges: dict[str, str] = field(default_factory=dict)
    shift_rows: tuple[ScorecardShiftRowViewDTO, ...] = ()


@dataclass(frozen=True)
class DriverScorecardViewResult:
    """Result returned by `render_driver_scorecard_view` to the Wave 8 router."""

    driver_key: str
    window: DateWindow
    view_model: DriverScorecardViewModel
    projection: DriverScorecardProjection
    state_was_reset: bool = False
    active_shift_target: ScorecardShiftTargetDTO | None = None
    created_exception: PerformanceExceptionDTO | None = None
    coaching_result: ScorecardCoachingResult | None = None
    print_result: ScorecardPrintResult | None = None


def _format_shift_badge(shift_type: str | None) -> str:
    if shift_type == "Morning":
        return "AM"
    if shift_type == "Afternoon":
        return "PM"
    return "Unclassified"


def _format_optional_hm(seconds: float | None) -> str:
    if seconds is None:
        return "Unavailable"
    return format_seconds_hm(seconds)


def _format_optional_pct(value: float | None, *, decimals: int = 1) -> str:
    if value is None:
        return "Unavailable"
    return f"{round_half_up_pct(value, decimals=decimals)}%"


def _format_eligibility_badge(metric: MetricValueWithEligibility | None) -> str:
    if metric is None:
        return "Unavailable"
    if metric.is_eligible:
        return "Eligible"
    if metric.skipped_reason is MetricSkipReason.INSUFFICIENT_SAMPLE:
        return "Insufficient sample"
    if metric.skipped_reason is MetricSkipReason.ZERO_WEIGHT:
        return "Informational (0 weight)"
    if metric.skipped_reason is MetricSkipReason.INSUFFICIENT_COMPARATIVE_PEERS:
        return "Insufficient peers"
    return "Unavailable"


def _fallback_driver_option(canonical_key: str) -> ScorecardDriverOptionDTO:
    """Builds a safe dropdown option when a target key has 0 shifts in the current window."""
    clean = canonical_key.strip()
    if clean.startswith("scheduler:"):
        raw_name = clean[len("scheduler:") :].strip()
        label = raw_name.title() if raw_name == raw_name.lower() else raw_name
        return ScorecardDriverOptionDTO(
            canonical_key=clean,
            display_label=label or clean,
            is_active_roster=True,
            shift_type=None,
            formatted_label=f"{label or clean} (Active · No Samsara shifts in window)",
        )
    if clean.startswith("archived:"):
        arch_id = clean[len("archived:") :].strip()
        label = f"Archived #{arch_id}" if arch_id else clean
        return ScorecardDriverOptionDTO(
            canonical_key=clean,
            display_label=label,
            is_active_roster=False,
            shift_type=None,
            formatted_label=f"{label} (Archived · No Samsara shifts in window)",
        )
    return ScorecardDriverOptionDTO(
        canonical_key=clean,
        display_label=clean,
        is_active_roster=False,
        shift_type=None,
        formatted_label=clean,
    )


def reset_transient_scorecard_state(
    session_state: MutableMapping[Any, Any],
    *,
    driver_key: str,
    window: DateWindow,
) -> bool:
    """Clears stale transient `scorecard_*` keys whenever driver identity or window changes."""
    prev_driver = session_state.get("scorecard_active_driver_key")
    prev_start = session_state.get("scorecard_active_window_start")
    prev_end = session_state.get("scorecard_active_window_end")
    next_start = window.start_date.isoformat()
    next_end = window.end_date.isoformat()

    changed = prev_driver is not None and (
        prev_driver != driver_key or prev_start != next_start or prev_end != next_end
    )
    if changed:
        stale_keys = [
            key
            for key in list(session_state.keys())
            if str(key).startswith("scorecard_")
            and str(key) not in _SCORECARD_PERSISTENT_CONTROL_KEYS
        ]
        for key in stale_keys:
            session_state.pop(key, None)

    session_state["scorecard_active_driver_key"] = driver_key
    session_state["scorecard_active_window_start"] = next_start
    session_state["scorecard_active_window_end"] = next_end
    return changed


def build_cancellation_history_df(
    cancellations: Sequence[CancellationEventDTO],
) -> pd.DataFrame:
    """Builds the chronological cancellation/PTO/giveaway DataFrame (requests never proven absences)."""
    rows: list[dict[str, Any]] = []
    for ev in cancellations:
        kind_label = _CANCELLATION_KIND_LABELS.get(ev.source_kind, ev.source_kind)
        if ev.is_proven_absence:
            impact = "Proven absence"
        else:
            impact = "Request only — not counted as absence"
        if ev.is_excused is True:
            excused_label = "Excused"
        elif ev.is_excused is False:
            excused_label = "Unexcused"
        else:
            excused_label = "N/A"
        notice_label = (
            f"{ev.notice_minutes} min" if ev.notice_minutes is not None else "—"
        )
        rows.append(
            {
                "Date": ev.shift_date.isoformat(),
                "Type": kind_label,
                "Status": ev.status,
                "Absence Impact": impact,
                "Excused": excused_label,
                "Notice": notice_label,
                "Details": ev.reason_summary or "—",
            }
        )
    return pd.DataFrame(rows)


def _format_pt_clock(dt_utc: datetime | None) -> str:
    if dt_utc is None:
        return "—"
    return dt_utc.astimezone(PT_TZ).strftime("%I:%M %p PT")


def _stable_shift_button_key(
    *,
    canonical_driver_key: str,
    shift_record_id: int | None,
    logical_shift_key: str,
) -> str:
    rec_part = str(shift_record_id) if shift_record_id is not None else "none"
    raw = f"scorecard_add_reason_{canonical_driver_key}_{rec_part}_{logical_shift_key}"
    return "_".join(raw.split())


def build_shift_history_view_rows(
    projection: DriverScorecardProjection,
) -> tuple[ScorecardShiftRowViewDTO, ...]:
    """Builds chronological shift drill-down view rows reusing `build_driver_shift_drilldown`."""
    policy = PerformancePolicyConfig(
        driving_target_minutes=projection.productivity.driving_target_minutes,
        short_shift_display_minutes=projection.productivity.short_shift_threshold_minutes,
    )
    drilldown_rows = build_driver_shift_drilldown(
        projection.shifts,
        projection.exceptions,
        policy=policy,
        window=projection.window,
    )
    driver_key = projection.driver_identity.canonical_key
    result: list[ScorecardShiftRowViewDTO] = []
    for row in drilldown_rows:
        shift = row.shift
        if row.duty_incomplete:
            on_duty_text = "Duty log incomplete"
        else:
            on_duty_text = _format_optional_hm(shift.on_duty_seconds)
        dep_delay_text = (
            f"{row.departure_delay_minutes:+.1f} min"
            if row.departure_delay_minutes is not None
            else "N/A"
        )
        if row.needs_reason_prompt:
            short_badge = "Short shift (needs reason)"
        elif row.is_short_shift:
            short_badge = "Short shift (explained)"
        else:
            short_badge = ""
        explanations_text = (
            "; ".join(row.exception_reasons) if row.exception_reasons else "—"
        )
        result.append(
            ScorecardShiftRowViewDTO(
                shift_date_text=shift.shift_date.isoformat(),
                departure_pt_text=_format_pt_clock(shift.first_drive_departure_utc),
                return_pt_text=_format_pt_clock(shift.last_drive_return_utc),
                driving_hm=format_seconds_hm(shift.driving_seconds),
                on_duty_text=on_duty_text,
                break_hm=format_seconds_hm(shift.break_seconds),
                speeding_hm=format_seconds_hm(shift.speeding_seconds),
                departure_delay_text=dep_delay_text,
                is_short_shift=row.is_short_shift,
                needs_reason_prompt=row.needs_reason_prompt,
                short_shift_badge=short_badge,
                duty_incomplete=row.duty_incomplete,
                exception_reasons=row.exception_reasons,
                explanations_text=explanations_text,
                shift_record_id=shift.shift_record_id,
                logical_shift_key=shift.natural_shift_key,
                shift_date=shift.shift_date,
                canonical_driver_key=driver_key,
                action_button_key=_stable_shift_button_key(
                    canonical_driver_key=driver_key,
                    shift_record_id=shift.shift_record_id,
                    logical_shift_key=shift.natural_shift_key,
                ),
            )
        )
    return tuple(result)


def build_shift_history_df(
    shift_rows: Sequence[ScorecardShiftRowViewDTO],
) -> pd.DataFrame:
    """Builds the formatted chronological shift history DataFrame for display."""
    rows: list[dict[str, Any]] = []
    for row in shift_rows:
        rows.append(
            {
                "Date": row.shift_date_text,
                "First Drive (PT)": row.departure_pt_text,
                "Last Return (PT)": row.return_pt_text,
                "Drive": row.driving_hm,
                "On-Duty": row.on_duty_text,
                "Break": row.break_hm,
                "Speeding": row.speeding_hm,
                "Departure Delay": row.departure_delay_text,
                "Status": row.short_shift_badge or "Standard",
                "Explanations": row.explanations_text,
            }
        )
    return pd.DataFrame(rows)


def validate_shift_target_against_projection(
    target: ScorecardShiftTargetDTO | None,
    projection: DriverScorecardProjection,
) -> ScorecardShiftRowViewDTO | None:
    """Returns the matching displayed shift row iff `target` matches active driver, window, and shift."""
    if target is None:
        return None
    if target.canonical_driver_key != projection.driver_identity.canonical_key:
        return None
    if (
        target.window_start != projection.window.start_date
        or target.window_end != projection.window.end_date
    ):
        return None

    for row in build_shift_history_view_rows(projection):
        if row.logical_shift_key != target.logical_shift_key:
            continue
        if row.shift_date != target.shift_date:
            continue
        if (
            target.shift_record_id is not None or row.shift_record_id is not None
        ) and row.shift_record_id != target.shift_record_id:
            continue
        return row
    return None


def _clear_reason_form_state(session_state: MutableMapping[Any, Any]) -> None:
    for key in list(session_state.keys()):
        if str(key).startswith("scorecard_reason_"):
            session_state.pop(key, None)


def submit_shift_exception_reason(
    *,
    target: ScorecardShiftTargetDTO | None,
    projection: DriverScorecardProjection,
    category: PerformanceExceptionCategory | str,
    is_excused: bool,
    exclusion_flags: ExceptionExclusionFlags,
    custom_reason: str | None = None,
    notes: str | None = None,
    db_degraded: bool = False,
    auth_context: AuthContext | None = None,
    session_factory: SessionFactory | None = None,
    async_runner: Callable[
        [Awaitable[PerformanceExceptionDTO]], PerformanceExceptionDTO
    ]
    | None = None,
) -> PerformanceExceptionDTO:
    """Enforces manager auth, degraded-DB guard, and target freshness before creating an exception."""
    ctx = require_explicit_manager(auth_context)
    if db_degraded:
        raise RuntimeError(
            "Database connection is degraded; saving shift exceptions is disabled."
        )

    matched_row = validate_shift_target_against_projection(target, projection)
    if matched_row is None:
        raise ValueError(
            "Selected shift target is stale or no longer matches the active driver and window."
        )

    resolved_cat = (
        category
        if isinstance(category, PerformanceExceptionCategory)
        else PerformanceExceptionCategory(str(category).strip())
    )
    clean_custom = (custom_reason or "").strip() or None
    if resolved_cat is PerformanceExceptionCategory.OTHER and clean_custom is None:
        raise ValueError("Custom reason is required when category is 'other'.")
    clean_notes = (notes or "").strip() or None

    runner = async_runner if async_runner is not None else run_async
    return runner(
        create_performance_exception(
            driver_identity=projection.driver_identity,
            shift_date=matched_row.shift_date,
            category=resolved_cat,
            auth_context=ctx,
            is_excused=is_excused,
            exclusion_flags=exclusion_flags,
            linked_shift_record_id=matched_row.shift_record_id,
            linked_logical_shift_key=matched_row.logical_shift_key,
            custom_reason=clean_custom,
            notes=clean_notes,
            session_factory=session_factory,
        )
    )


def build_driver_scorecard_view_model(
    projection: DriverScorecardProjection,
) -> DriverScorecardViewModel:
    """Transforms `DriverScorecardProjection` into formatted Row 30a presentation DTOs."""
    prod = projection.productivity
    att = projection.attendance
    safety = projection.safety
    cov = projection.coverage

    delta_by_key = {d.metric_key: d for d in projection.period_deltas}
    period_deltas = {
        key: format_period_delta(delta_by_key.get(key))
        for key in (
            "avg_driving_seconds",
            "credited_drive_score_pct",
            "avg_on_duty_seconds",
            "pooled_speeding_pct",
        )
    }

    metric_by_key = {m.metric_key: m for m in projection.metrics}
    eligibility_badges = {
        key: _format_eligibility_badge(metric_by_key.get(key))
        for key in (
            "credited_drive_score",
            "on_time_pct",
            "pooled_speeding_pct",
            "target_attainment_pct",
            "short_shift_rate_pct",
        )
    }

    # 1. Verified Attendance & Cancellation History
    avg_late_text = (
        f"{att.avg_minutes_late:.1f} min (n={att.known_tardy_minutes_n})"
        if att.avg_minutes_late is not None and att.known_tardy_minutes_n > 0
        else "Unavailable"
    )
    cancel_df = build_cancellation_history_df(projection.cancellations)
    cancel_rows = tuple(cancel_df.to_dict(orient="records"))

    attendance_vm = ScorecardAttendanceViewDTO(
        total_scheduled_shifts=int(att.total_scheduled_shifts),
        effective_scheduled_shifts=int(att.effective_scheduled_shifts),
        verified_worked_opportunities=int(att.verified_worked_opportunities),
        unexcused_absences=int(att.unexcused_absences),
        excused_absences=int(att.excused_absences),
        unexcused_tardies=int(att.unexcused_tardies),
        excused_tardies=int(att.excused_tardies),
        on_time_pct_text=_format_optional_pct(att.on_time_pct, decimals=1),
        on_time_source_note=_ON_TIME_SOURCE_NOTE,
        on_time_eligibility_badge=eligibility_badges["on_time_pct"],
        reliability_pct_text=_format_optional_pct(
            att.attendance_reliability_pct, decimals=1
        ),
        avg_minutes_late_text=avg_late_text,
        cancellation_count=len(projection.cancellations),
        cancellation_rows=cancel_rows,
        applied_exception_reasons=tuple(att.applied_exception_reasons),
    )

    # 2. Productivity, Duty & Departure Delay
    duty_incomplete_badge: str | None = None
    if prod.duty_incomplete_n > 0:
        duty_incomplete_badge = (
            f"Duty log incomplete ({prod.duty_incomplete_n} shift(s) excluded from "
            "mean on-duty only; drive rows kept)"
        )

    dep = prod.departure_delay
    if dep.qualifying_n > 0 and dep.avg_delay_minutes is not None:
        dep_text = (
            f"{dep.avg_delay_minutes:+.1f} min "
            f"(n={dep.qualifying_n} qualifying in [-90, +180] min)"
        )
    else:
        dep_text = "N/A (no qualifying shifts in [-90, +180] min)"

    productivity_vm = ScorecardProductivityViewDTO(
        total_shifts=int(prod.total_shifts),
        raw_total_driving_hm=format_seconds_hm(prod.raw_total_driving_seconds),
        raw_avg_driving_hm=_format_optional_hm(prod.raw_avg_driving_seconds),
        adjusted_eligible_drive_n=int(prod.adjusted_eligible_drive_n),
        adjusted_avg_driving_hm=_format_optional_hm(prod.adjusted_avg_driving_seconds),
        adjusted_avg_driving_delta=period_deltas["avg_driving_seconds"],
        credited_avg_driving_hm=_format_optional_hm(prod.credited_avg_driving_seconds),
        credited_drive_score_text=_format_optional_pct(
            prod.credited_drive_score_pct, decimals=1
        ),
        credited_drive_score_delta=period_deltas["credited_drive_score_pct"],
        credited_drive_eligibility_badge=eligibility_badges["credited_drive_score"],
        driving_target_minutes=int(prod.driving_target_minutes),
        driving_target_hm=format_seconds_hm(prod.driving_target_minutes * 60),
        raw_target_attainment_text=_format_optional_pct(
            prod.raw_target_attainment_pct, decimals=1
        ),
        adjusted_target_attainment_text=_format_optional_pct(
            prod.adjusted_target_attainment_pct, decimals=1
        ),
        adjusted_target_eligible_n=int(prod.adjusted_target_eligible_n),
        shifts_gte_6h=int(prod.shifts_gte_6h),
        shifts_gte_6h30_fixed=int(prod.shifts_gte_6h30_fixed),
        shifts_gte_7h=int(prod.shifts_gte_7h),
        shifts_gte_target=int(prod.shifts_gte_target),
        shifts_lt_6h=int(prod.shifts_lt_6h),
        shifts_lt_4h=int(prod.shifts_lt_4h),
        raw_short_shift_rate_text=_format_optional_pct(
            prod.raw_short_shift_rate_pct, decimals=1
        ),
        adjusted_short_shift_rate_text=_format_optional_pct(
            prod.adjusted_short_shift_rate_pct, decimals=1
        ),
        adjusted_short_eligible_n=int(prod.adjusted_short_eligible_n),
        avg_on_duty_hm=_format_optional_hm(prod.avg_on_duty_seconds),
        avg_on_duty_delta=period_deltas["avg_on_duty_seconds"],
        duty_eligible_n=int(prod.duty_eligible_n),
        duty_incomplete_n=int(prod.duty_incomplete_n),
        duty_incomplete_badge=duty_incomplete_badge,
        avg_break_hm=_format_optional_hm(prod.avg_break_seconds),
        break_n=int(prod.break_n),
        departure_delay_text=dep_text,
        departure_delay_excluded_n=int(dep.excluded_secondary_or_outlier_n),
        departure_delay_disclaimer=_DEPARTURE_DELAY_DISCLAIMER,
        applied_exception_reasons=tuple(prod.applied_exception_reasons),
    )

    # 3. Safety (Speeding) with Provenance & Denominator
    if (
        safety.provenance
        in (SpeedingProvenance.EXACT_SHIFT, SpeedingProvenance.VALIDATED_CSV1_BRIDGE)
        and safety.pooled_speeding_pct is not None
    ):
        decimals = (
            safety.bridge_precision
            if (
                safety.provenance is SpeedingProvenance.VALIDATED_CSV1_BRIDGE
                and safety.bridge_precision is not None
            )
            else 2
        )
        pooled_speeding_text = _format_optional_pct(
            safety.pooled_speeding_pct, decimals=decimals
        )
        provenance_label = format_speeding_provenance_label(safety)
    else:
        pooled_speeding_text = "Unavailable"
        provenance_label = SPEEDING_UNAVAILABLE_LABEL

    approx_text = (
        f"Informational speeding vs total drive: "
        f"{round_half_up_pct(safety.approx_vs_total_drive_pct, decimals=2)}% "
        "(not a substitute for pooled speeding %)"
        if safety.approx_vs_total_drive_pct is not None
        else None
    )

    safety_vm = ScorecardSafetyViewDTO(
        total_speeding_hm=format_seconds_hm(safety.total_speeding_seconds),
        total_speed_tracked_hm=_format_optional_hm(safety.total_speed_tracked_seconds),
        eligible_n=int(safety.eligible_n),
        pooled_speeding_text=pooled_speeding_text,
        provenance=safety.provenance,
        provenance_label=provenance_label,
        pooled_speeding_delta=period_deltas["pooled_speeding_pct"],
        eligibility_badge=eligibility_badges["pooled_speeding_pct"],
        approx_vs_total_drive_text=approx_text,
    )

    status_badge = "Active" if projection.is_active_roster else "Archived"
    shift_badge = _format_shift_badge(projection.shift_type)
    window_label = (
        f"{projection.window.start_date.isoformat()} to "
        f"{projection.window.end_date.isoformat()} "
        f"({projection.window.num_days} days, PT)"
    )
    latest_text = (
        cov.latest_shift_date.isoformat()
        if cov.latest_shift_date is not None
        else "None"
    )

    coverage_warnings = list(cov.warning_messages)
    if cov.total_shifts == 0 and att.total_scheduled_shifts > 0:
        coverage_warnings.append(
            f"Scheduler attendance metrics remain active from the hub schedule "
            f"({att.total_scheduled_shifts} scheduled shift(s)), even though no "
            "Samsara telemetry shifts were recorded in this window."
        )

    return DriverScorecardViewModel(
        driver_key=projection.driver_identity.canonical_key,
        display_label=projection.driver_identity.display_label,
        status_badge=status_badge,
        shift_badge=shift_badge,
        window=projection.window,
        window_label=window_label,
        latest_shift_date_text=latest_text,
        days_with_data=int(cov.days_with_data),
        total_shifts=int(cov.total_shifts),
        coverage_warnings=tuple(coverage_warnings),
        attendance=attendance_vm,
        productivity=productivity_vm,
        safety=safety_vm,
        period_deltas=period_deltas,
        metric_eligibility_badges=eligibility_badges,
        shift_rows=build_shift_history_view_rows(projection),
    )


def load_scorecard_driver_options(
    *,
    window: DateWindow,
    as_of_date: date | None = None,
    auth_context: AuthContext | None = None,
    session_factory: SessionFactory | None = None,
    async_runner: Callable[[Awaitable[Any]], Any] | None = None,
) -> tuple[ScorecardDriverOptionDTO, ...]:
    """Enforces explicit manager auth and loads selectable active & archived drivers."""
    ctx = require_explicit_manager(auth_context)
    runner = async_runner if async_runner is not None else run_async
    overview = runner(
        load_hub_overview(
            window=window,
            as_of_date=as_of_date,
            auth_context=ctx,
            session_factory=session_factory,
        )
    )
    options = [
        ScorecardDriverOptionDTO(
            canonical_key=row.driver_identity.canonical_key,
            display_label=row.driver_identity.display_label,
            is_active_roster=row.is_active_roster,
            shift_type=row.shift_type,
            formatted_label=format_overview_row_label(row),
        )
        for row in overview.rows
    ]
    return tuple(options)


def load_driver_scorecard_projection(
    driver_key: str,
    *,
    window: DateWindow,
    as_of_date: date | None = None,
    auth_context: AuthContext | None = None,
    session_factory: SessionFactory | None = None,
    async_runner: Callable[
        [Awaitable[DriverScorecardProjection]], DriverScorecardProjection
    ]
    | None = None,
) -> DriverScorecardProjection:
    """Enforces explicit manager auth and loads `DriverScorecardProjection` via service."""
    ctx = require_explicit_manager(auth_context)
    runner = async_runner if async_runner is not None else run_async
    return runner(
        load_driver_scorecard(
            driver_key,
            window=window,
            as_of_date=as_of_date,
            auth_context=ctx,
            session_factory=session_factory,
        )
    )


def _render_attendance_section(att: ScorecardAttendanceViewDTO) -> None:
    st.subheader("1. Verified Attendance & Cancellation History")
    st.caption(
        f"{att.on_time_source_note} · On-Time Eligibility: {att.on_time_eligibility_badge}"
    )

    c1, c2, c3, c4 = st.columns(4)
    with c1:
        st.metric(
            f"Verified On-Time % (n={att.verified_worked_opportunities})",
            att.on_time_pct_text,
        )
    with c2:
        st.metric(
            f"Reliability % (eff={att.effective_scheduled_shifts}/{att.total_scheduled_shifts})",
            att.reliability_pct_text,
        )
    with c3:
        st.metric(
            "Absences (Unexcused / Excused)",
            f"{att.unexcused_absences} / {att.excused_absences}",
        )
    with c4:
        st.metric(
            "Tardies (Unexcused / Excused)",
            f"{att.unexcused_tardies} / {att.excused_tardies}",
        )

    st.caption(
        f"Scheduled Shifts: {att.total_scheduled_shifts} · "
        f"Verified Worked Opportunities: {att.verified_worked_opportunities} · "
        f"Avg Minutes Late: {att.avg_minutes_late_text}"
    )
    if att.applied_exception_reasons:
        st.caption(
            "Applied attendance exceptions: " + "; ".join(att.applied_exception_reasons)
        )

    if att.cancellation_rows:
        st.markdown(
            f"**Cancellation, PTO & Giveaway History ({att.cancellation_count})** — "
            "PTO and giveaway requests are never counted as proven absences."
        )
        st.dataframe(
            pd.DataFrame(att.cancellation_rows),
            width="stretch",
            hide_index=True,
        )
    else:
        st.info(
            "No call-outs, PTO requests, or shift giveaways recorded in this window."
        )


def _render_productivity_section(prod: ScorecardProductivityViewDTO) -> None:
    st.subheader("2. Productivity, Duty & Departure Delay")

    if prod.duty_incomplete_badge:
        st.info(prod.duty_incomplete_badge)

    p1, p2, p3, p4 = st.columns(4)
    with p1:
        st.metric(
            f"Raw Mean Drive (n={prod.total_shifts})",
            prod.raw_avg_driving_hm,
        )
    with p2:
        st.metric(
            f"Adjusted Mean Drive (n={prod.adjusted_eligible_drive_n})",
            prod.adjusted_avg_driving_hm,
            delta=prod.adjusted_avg_driving_delta,
            delta_color=(
                "off"
                if prod.adjusted_avg_driving_delta == "No prior data"
                else "normal"
            ),
        )
    with p3:
        st.metric(
            f"Credited Drive Score ({prod.credited_drive_eligibility_badge})",
            prod.credited_drive_score_text,
            delta=prod.credited_drive_score_delta,
            delta_color=(
                "off"
                if prod.credited_drive_score_delta == "No prior data"
                else "normal"
            ),
        )
    with p4:
        st.metric(
            f"Total Drive ({prod.total_shifts} shifts)",
            prod.raw_total_driving_hm,
        )

    d1, d2, d3, d4 = st.columns(4)
    with d1:
        st.metric(
            f"Target Attainment ≥{prod.driving_target_hm} (Adj n={prod.adjusted_target_eligible_n})",
            prod.adjusted_target_attainment_text,
        )
    with d2:
        duty_label = f"Mean On-Duty (n={prod.duty_eligible_n}" + (
            f", {prod.duty_incomplete_n} incomplete)"
            if prod.duty_incomplete_n > 0
            else ")"
        )
        st.metric(
            duty_label,
            prod.avg_on_duty_hm,
            delta=prod.avg_on_duty_delta,
            delta_color="off"
            if prod.avg_on_duty_delta == "No prior data"
            else "normal",
        )
    with d3:
        st.metric(f"Mean Break (n={prod.break_n})", prod.avg_break_hm)
    with d4:
        st.metric("Departure Delay (Informational)", prod.departure_delay_text)

    st.caption(
        f"Credited Mean Drive: {prod.credited_avg_driving_hm} · "
        f"Raw Target Attainment: {prod.raw_target_attainment_text} · "
        f"Fixed Thresholds: ≥7h={prod.shifts_gte_7h} · ≥6h30={prod.shifts_gte_6h30_fixed} · "
        f"≥6h={prod.shifts_gte_6h} · <6h={prod.shifts_lt_6h} · <4h={prod.shifts_lt_4h} · "
        f"Short-Shift Rate (Raw / Adj): {prod.raw_short_shift_rate_text} / "
        f"{prod.adjusted_short_shift_rate_text}"
    )
    st.caption(
        f"Departure Delay Note: {prod.departure_delay_disclaimer}"
        + (
            f" ({prod.departure_delay_excluded_n} secondary/outlier segment(s) excluded.)"
            if prod.departure_delay_excluded_n > 0
            else ""
        )
    )
    if prod.applied_exception_reasons:
        st.caption(
            "Applied productivity exceptions: "
            + "; ".join(prod.applied_exception_reasons)
        )


def _render_safety_section(safety: ScorecardSafetyViewDTO) -> None:
    st.subheader("3. Safety (Speeding) & Provenance")

    s1, s2, s3 = st.columns(3)
    with s1:
        st.metric(
            f"Pooled Speeding % ({safety.eligibility_badge})",
            safety.pooled_speeding_text,
            delta=safety.pooled_speeding_delta,
            delta_color=(
                "off" if safety.pooled_speeding_delta == "No prior data" else "inverse"
            ),
        )
    with s2:
        st.metric(f"Total Speeding (n={safety.eligible_n})", safety.total_speeding_hm)
    with s3:
        st.metric("Speed-Tracked Denominator", safety.total_speed_tracked_hm)

    st.caption(f"Speeding Provenance: {safety.provenance_label}")
    if safety.approx_vs_total_drive_text:
        st.caption(safety.approx_vs_total_drive_text)


def _render_shift_history_and_reason_section(
    *,
    projection: DriverScorecardProjection,
    shift_rows: Sequence[ScorecardShiftRowViewDTO],
    db_degraded: bool,
    auth_context: AuthContext,
    session_factory: SessionFactory | None,
    async_runner: Callable[[Awaitable[Any]], Any] | None,
) -> tuple[ScorecardShiftTargetDTO | None, PerformanceExceptionDTO | None]:
    """Renders Section 4 chronological shift history and targeted Add Reason / Excuse form."""
    if bool(st.session_state.pop(SCORECARD_PENDING_REASON_RESET_KEY, False)):
        _clear_reason_form_state(st.session_state)

    st.subheader("4. Chronological Shift History & Exceptions")

    flash_success = st.session_state.pop(SCORECARD_FEEDBACK_SUCCESS_KEY, None)
    if isinstance(flash_success, str) and flash_success:
        st.success(flash_success)

    if not shift_rows:
        _clear_reason_form_state(st.session_state)
        st.info(
            "No shift records (Samsara telemetry) in the selected reporting window."
        )
        return None, None

    st.dataframe(
        build_shift_history_df(shift_rows),
        width="stretch",
        hide_index=True,
    )

    unresolved_short = [r for r in shift_rows if r.needs_reason_prompt]
    if unresolved_short:
        st.markdown(
            f"**Unresolved Short Shifts ({len(unresolved_short)})** — "
            "click below to log a reason or operational excuse for an exact shift:"
        )
        for row in unresolved_short:
            if st.button(
                f"Add Reason / Excuse · {row.shift_date_text} ({row.departure_pt_text}, {row.driving_hm})",
                key=row.action_button_key,
                disabled=db_degraded,
            ):
                _clear_reason_form_state(st.session_state)
                st.session_state["scorecard_reason_target"] = ScorecardShiftTargetDTO(
                    canonical_driver_key=row.canonical_driver_key,
                    window_start=projection.window.start_date,
                    window_end=projection.window.end_date,
                    shift_record_id=row.shift_record_id,
                    logical_shift_key=row.logical_shift_key,
                    shift_date=row.shift_date,
                )

    other_rows = [r for r in shift_rows if not r.needs_reason_prompt]
    if other_rows:
        with st.expander("Add Reason / Excuse for Other Shifts", expanded=False):
            for row in other_rows:
                if st.button(
                    f"Add Reason / Excuse · {row.shift_date_text} ({row.departure_pt_text}, {row.driving_hm})",
                    key=row.action_button_key,
                    disabled=db_degraded,
                ):
                    _clear_reason_form_state(st.session_state)
                    st.session_state["scorecard_reason_target"] = (
                        ScorecardShiftTargetDTO(
                            canonical_driver_key=row.canonical_driver_key,
                            window_start=projection.window.start_date,
                            window_end=projection.window.end_date,
                            shift_record_id=row.shift_record_id,
                            logical_shift_key=row.logical_shift_key,
                            shift_date=row.shift_date,
                        )
                    )

    raw_target = st.session_state.get("scorecard_reason_target")
    pending_target = (
        raw_target if isinstance(raw_target, ScorecardShiftTargetDTO) else None
    )
    matched_row = validate_shift_target_against_projection(pending_target, projection)
    if pending_target is not None and matched_row is None:
        _clear_reason_form_state(st.session_state)
        return None, None

    if pending_target is None or matched_row is None:
        return None, None

    st.markdown(
        f"**Add Reason / Excuse for Shift:** `{matched_row.shift_date_text}` · "
        f"`{matched_row.departure_pt_text}` · Drive `{matched_row.driving_hm}` · "
        f"Key `{matched_row.logical_shift_key}`"
    )

    category_values = [cat.value for cat in PerformanceExceptionCategory]
    selected_cat_val = str(
        st.selectbox(
            "Exception Category",
            options=category_values,
            index=category_values.index(
                PerformanceExceptionCategory.VEHICLE_FAILURE.value
            ),
            key="scorecard_reason_category",
        )
    )
    selected_cat = PerformanceExceptionCategory(selected_cat_val)

    if st.session_state.get("scorecard_reason_last_category") != selected_cat.value:
        defaults = ExceptionExclusionFlags.default_for_category(selected_cat)
        st.session_state["scorecard_reason_is_excused"] = (
            ExceptionExclusionFlags.default_is_excused(selected_cat)
        )
        st.session_state["scorecard_reason_excl_attendance"] = (
            defaults.exclude_from_attendance
        )
        st.session_state["scorecard_reason_excl_punctuality"] = (
            defaults.exclude_from_punctuality
        )
        st.session_state["scorecard_reason_excl_drive_time"] = (
            defaults.exclude_from_drive_time
        )
        st.session_state["scorecard_reason_excl_target_rate"] = (
            defaults.exclude_from_target_rate
        )
        st.session_state["scorecard_reason_excl_incomplete_rate"] = (
            defaults.exclude_from_incomplete_rate
        )
        st.session_state["scorecard_reason_last_category"] = selected_cat.value

    is_excused = bool(
        st.checkbox(
            "Excused operational/documented reason",
            value=bool(st.session_state.get("scorecard_reason_is_excused", False)),
            key="scorecard_reason_is_excused",
        )
    )
    e1, e2, e3, e4, e5 = st.columns(5)
    with e1:
        excl_att = bool(
            st.checkbox(
                "Exclude Attendance",
                value=bool(
                    st.session_state.get("scorecard_reason_excl_attendance", False)
                ),
                key="scorecard_reason_excl_attendance",
            )
        )
    with e2:
        excl_punc = bool(
            st.checkbox(
                "Exclude Punctuality",
                value=bool(
                    st.session_state.get("scorecard_reason_excl_punctuality", False)
                ),
                key="scorecard_reason_excl_punctuality",
            )
        )
    with e3:
        excl_drive = bool(
            st.checkbox(
                "Exclude Drive Time",
                value=bool(
                    st.session_state.get("scorecard_reason_excl_drive_time", False)
                ),
                key="scorecard_reason_excl_drive_time",
            )
        )
    with e4:
        excl_target = bool(
            st.checkbox(
                "Exclude Target Rate",
                value=bool(
                    st.session_state.get("scorecard_reason_excl_target_rate", False)
                ),
                key="scorecard_reason_excl_target_rate",
            )
        )
    with e5:
        excl_incomp = bool(
            st.checkbox(
                "Exclude Short-Shift Rate",
                value=bool(
                    st.session_state.get("scorecard_reason_excl_incomplete_rate", False)
                ),
                key="scorecard_reason_excl_incomplete_rate",
            )
        )

    custom_reason: str | None = None
    if selected_cat is PerformanceExceptionCategory.OTHER:
        custom_reason = str(
            st.text_input(
                "Custom Reason (required for Other)",
                value="",
                key="scorecard_reason_custom_reason",
            )
        )

    notes = str(
        st.text_area(
            "Manager Notes (optional)",
            value="",
            key="scorecard_reason_notes",
        )
    )

    b_col1, b_col2 = st.columns(2)
    with b_col1:
        submitted = st.button(
            "Save Shift Reason / Excuse",
            key="scorecard_reason_submit",
            disabled=db_degraded,
        )
    with b_col2:
        cancelled = st.button("Cancel", key="scorecard_reason_cancel")

    if cancelled:
        st.session_state[SCORECARD_PENDING_REASON_RESET_KEY] = True
        st.rerun()
        return None, None

    if submitted:
        flags = ExceptionExclusionFlags(
            exclude_from_attendance=excl_att,
            exclude_from_punctuality=excl_punc,
            exclude_from_drive_time=excl_drive,
            exclude_from_target_rate=excl_target,
            exclude_from_incomplete_rate=excl_incomp,
        )
        try:
            created = submit_shift_exception_reason(
                target=pending_target,
                projection=projection,
                category=selected_cat,
                is_excused=is_excused,
                exclusion_flags=flags,
                custom_reason=custom_reason,
                notes=notes,
                db_degraded=db_degraded,
                auth_context=auth_context,
                session_factory=session_factory,
                async_runner=async_runner,
            )
        except AuthorizationError:
            st.error(
                "Dispatch Manager authorization is required to save shift exceptions."
            )
            return pending_target, None
        except ValueError as exc:
            st.error(str(exc))
            return pending_target, None
        except Exception:
            logger.exception("Failed to save shift exception from Driver Scorecard.")
            st.warning(
                "Unable to save shift exception right now. Please try again shortly."
            )
            return pending_target, None

        success_msg = (
            f"Saved exception for shift {matched_row.shift_date_text} "
            f"({matched_row.logical_shift_key})."
        )
        st.session_state[SCORECARD_PENDING_REASON_RESET_KEY] = True
        st.session_state[SCORECARD_FEEDBACK_SUCCESS_KEY] = success_msg
        st.success(success_msg)
        st.rerun()
        return None, created

    return pending_target, None


def _seed_initial_window_state(
    initial_window: DateWindow | None,
    *,
    ref_today: date,
) -> None:
    if initial_window is None or "scorecard_date_preset" in st.session_state:
        return
    if (
        initial_window.end_date == ref_today
        and initial_window.num_days in _PRESET_DAYS_TO_LABEL
    ):
        st.session_state["scorecard_date_preset"] = _PRESET_DAYS_TO_LABEL[
            initial_window.num_days
        ]
    else:
        st.session_state["scorecard_date_preset"] = "Custom range"
        st.session_state["scorecard_custom_start"] = initial_window.start_date
        st.session_state["scorecard_custom_end"] = initial_window.end_date


def render_driver_scorecard_view(
    *,
    selected_driver_key: str | None = None,
    initial_window: DateWindow | None = None,
    driver_options: Sequence[ScorecardDriverOptionDTO] | None = None,
    auth_context: AuthContext | None = None,
    session_factory: SessionFactory | None = None,
    as_of_date: date | None = None,
    async_runner: Callable[[Awaitable[Any]], Any] | None = None,
) -> DriverScorecardViewResult | None:
    """Renders the Manager-only Driver Scorecard drill-down summary sections (Row 30a)."""
    try:
        ctx = require_explicit_manager(auth_context)
    except AuthorizationError:
        st.error("Dispatch Manager authorization is required to view Driver Scorecard.")
        return None

    if bool(st.session_state.get("db_read_error", False)):
        st.warning(
            "Database connection is currently degraded. Driver Scorecard is "
            "temporarily unavailable until connectivity is restored."
        )
        return None

    st.subheader("🪪 Driver Scorecard")
    ref_today = as_of_date if as_of_date is not None else get_hub_today()
    _seed_initial_window_state(initial_window, ref_today=ref_today)
    if "scorecard_date_preset" not in st.session_state:
        st.session_state["scorecard_date_preset"] = DEFAULT_OVERVIEW_PRESET

    preset = str(
        st.selectbox(
            "Reporting Period",
            options=list(OVERVIEW_PRESET_OPTIONS),
            key="scorecard_date_preset",
        )
    )

    custom_start: date | None = None
    custom_end: date | None = None
    if preset == "Custom range":
        d_col1, d_col2 = st.columns(2)
        with d_col1:
            custom_start = st.date_input(
                "Start Date (PT)",
                value=ref_today - timedelta(days=59),
                key="scorecard_custom_start",
            )
        with d_col2:
            custom_end = st.date_input(
                "End Date (PT)",
                value=ref_today,
                key="scorecard_custom_end",
            )

    try:
        window = resolve_overview_date_window(
            preset,
            today=ref_today,
            custom_start=custom_start,
            custom_end=custom_end,
        )
    except ValueError:
        st.error("Custom start date must be on or before end date.")
        return None

    try:
        options_list = (
            list(driver_options)
            if driver_options is not None
            else list(
                load_scorecard_driver_options(
                    window=window,
                    as_of_date=ref_today,
                    auth_context=ctx,
                    session_factory=session_factory,
                    async_runner=async_runner,
                )
            )
        )
    except AuthorizationError:
        st.error("Dispatch Manager authorization is required to view Driver Scorecard.")
        return None
    except Exception:
        logger.exception("Failed to load selectable drivers for Driver Scorecard.")
        st.warning(
            "Unable to load driver scorecard right now. Please try again shortly."
        )
        return None

    options_by_key: dict[str, ScorecardDriverOptionDTO] = {
        opt.canonical_key: opt for opt in options_list
    }
    requested_key = (
        selected_driver_key.strip()
        if isinstance(selected_driver_key, str) and selected_driver_key.strip()
        else None
    )
    existing_key = st.session_state.get("scorecard_driver_key")
    clean_existing_key = (
        existing_key.strip()
        if isinstance(existing_key, str) and existing_key.strip()
        else None
    )

    for candidate_key in (requested_key, clean_existing_key):
        if candidate_key is not None and candidate_key not in options_by_key:
            fallback_opt = _fallback_driver_option(candidate_key)
            options_by_key[candidate_key] = fallback_opt
            options_list.append(fallback_opt)

    if not options_list:
        st.info("No drivers with recorded activity in the selected reporting window.")
        return None

    option_keys = [opt.canonical_key for opt in options_list]
    last_requested = st.session_state.get("scorecard_last_requested_driver_key")
    if requested_key is not None and requested_key != last_requested:
        st.session_state["scorecard_driver_key"] = requested_key
    elif st.session_state.get("scorecard_driver_key") not in options_by_key:
        st.session_state["scorecard_driver_key"] = option_keys[0]
    st.session_state["scorecard_last_requested_driver_key"] = requested_key

    chosen_driver_key = str(
        st.selectbox(
            "Driver",
            options=option_keys,
            index=0,
            format_func=lambda k: options_by_key[str(k)].formatted_label,
            key="scorecard_driver_key",
        )
    )

    state_was_reset = reset_transient_scorecard_state(
        st.session_state,
        driver_key=chosen_driver_key,
        window=window,
    )

    try:
        projection = load_driver_scorecard_projection(
            chosen_driver_key,
            window=window,
            as_of_date=ref_today,
            auth_context=ctx,
            session_factory=session_factory,
            async_runner=async_runner,
        )
    except AuthorizationError:
        st.error("Dispatch Manager authorization is required to view Driver Scorecard.")
        return None
    except Exception:
        logger.exception("Failed to load Driver Scorecard projection.")
        st.warning(
            "Unable to load driver scorecard right now. Please try again shortly."
        )
        return None

    view_model = build_driver_scorecard_view_model(projection)

    st.markdown(
        f"**{view_model.display_label}** · "
        f"`{view_model.status_badge}` · `{view_model.shift_badge}`"
    )
    st.caption(
        f"Window: {view_model.window_label} · "
        f"Samsara days with data: {view_model.days_with_data} · "
        f"Samsara shifts: {view_model.total_shifts} · "
        f"Scheduled shifts: {view_model.attendance.total_scheduled_shifts} · "
        f"Latest Samsara shift: {view_model.latest_shift_date_text}"
    )
    if view_model.coverage_warnings:
        st.warning(" ".join(view_model.coverage_warnings))

    _render_attendance_section(view_model.attendance)
    st.divider()
    _render_productivity_section(view_model.productivity)
    st.divider()
    _render_safety_section(view_model.safety)
    st.divider()

    active_shift_target, created_exception = _render_shift_history_and_reason_section(
        projection=projection,
        shift_rows=view_model.shift_rows,
        db_degraded=bool(st.session_state.get("db_read_error", False)),
        auth_context=ctx,
        session_factory=session_factory,
        async_runner=async_runner,
    )

    if created_exception is not None:
        try:
            projection = load_driver_scorecard_projection(
                chosen_driver_key,
                window=window,
                as_of_date=ref_today,
                auth_context=ctx,
                session_factory=session_factory,
                async_runner=async_runner,
            )
            view_model = build_driver_scorecard_view_model(projection)
        except Exception:
            logger.exception(
                "Failed to refresh Driver Scorecard after saving exception."
            )

    st.divider()
    coaching_result = render_scorecard_coaching_section(
        projection=projection,
        db_degraded=bool(st.session_state.get("db_read_error", False)),
        auth_context=ctx,
        session_factory=session_factory,
        as_of_date=ref_today,
        async_runner=async_runner,
    )

    if coaching_result is not None and (
        coaching_result.created_coaching is not None
        or coaching_result.updated_coaching is not None
        or coaching_result.saved_review_snapshot is not None
    ):
        try:
            projection = load_driver_scorecard_projection(
                chosen_driver_key,
                window=window,
                as_of_date=ref_today,
                auth_context=ctx,
                session_factory=session_factory,
                async_runner=async_runner,
            )
            view_model = build_driver_scorecard_view_model(projection)
        except Exception:
            logger.exception(
                "Failed to refresh Driver Scorecard after coaching/review write."
            )

    st.divider()
    print_result = render_employee_print_section(
        projection=projection,
        db_degraded=bool(st.session_state.get("db_read_error", False)),
        auth_context=ctx,
        session_factory=session_factory,
        as_of_date=ref_today,
        async_runner=async_runner,
    )

    return DriverScorecardViewResult(
        driver_key=view_model.driver_key,
        window=window,
        view_model=view_model,
        projection=projection,
        state_was_reset=state_was_reset,
        active_shift_target=active_shift_target,
        created_exception=created_exception,
        coaching_result=coaching_result,
        print_result=print_result,
    )


__all__ = [
    "SCORECARD_FEEDBACK_SUCCESS_KEY",
    "SCORECARD_PENDING_REASON_RESET_KEY",
    "DriverScorecardViewModel",
    "DriverScorecardViewResult",
    "ScorecardAttendanceViewDTO",
    "ScorecardDriverOptionDTO",
    "ScorecardProductivityViewDTO",
    "ScorecardSafetyViewDTO",
    "ScorecardShiftRowViewDTO",
    "ScorecardShiftTargetDTO",
    "build_cancellation_history_df",
    "build_driver_scorecard_view_model",
    "build_shift_history_df",
    "build_shift_history_view_rows",
    "load_driver_scorecard_projection",
    "load_scorecard_driver_options",
    "render_driver_scorecard_view",
    "reset_transient_scorecard_state",
    "run_async",
    "submit_shift_exception_reason",
    "validate_shift_target_against_projection",
]
