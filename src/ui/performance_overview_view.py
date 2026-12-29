"""Manager-only Hub Performance Overview view (`src/ui/performance_overview_view.py`, Rows 29a–29b).

Enforces fail-closed server-side `require_explicit_manager(auth_context)` before
any DB query or UI render, delegates all metric computations to
`src.performance_service` (`load_hub_overview`, `load_daily_trend_points`), owns
`perf_overview_*` widget/session keys exclusively, and returns the exact selected
`canonical_driver_key` and period summary for the Wave 8 router.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pandas as pd
import streamlit as st

from src.auth import AuthContext, AuthorizationError, require_explicit_manager
from src.history_store import run_async
from src.models import get_hub_today
from src.performance_engine import (
    SPEEDING_EXACT_LABEL,
    SPEEDING_UNAVAILABLE_LABEL,
    DailyTrendPointDTO,
    format_seconds_hm,
    format_speeding_provenance_label,
    round_half_up_pct,
)
from src.performance_models import (
    DateWindow,
    DriverSafetySummaryDTO,
    HubOverviewProjection,
    HubOverviewRowDTO,
    PeriodDeltaDTO,
    SpeedingProvenance,
)
from src.performance_service import (
    SessionFactory,
    load_daily_trend_points,
    load_hub_overview,
)

logger = logging.getLogger(__name__)

OVERVIEW_PRESET_OPTIONS: tuple[str, ...] = (
    "Last 14 days",
    "Last 30 days",
    "Last 60 days",
    "Last 90 days",
    "Custom range",
)
DEFAULT_OVERVIEW_PRESET: str = "Last 60 days"
OVERVIEW_PRESET_DAYS: dict[str, int] = {
    "Last 14 days": 14,
    "Last 30 days": 30,
    "Last 60 days": 60,
    "Last 90 days": 90,
    "14": 14,
    "30": 30,
    "60": 60,
    "90": 90,
}

OVERVIEW_SHIFT_OPTIONS: tuple[str, ...] = ("All", "AM", "PM")
_SHIFT_TO_SERVICE_FILTER: dict[str, str | None] = {
    "All": None,
    "AM": "Morning",
    "PM": "Afternoon",
}

OVERVIEW_SORT_OPTIONS: tuple[tuple[str, str], ...] = (
    ("driver_name", "Driver Name"),
    ("shift_type", "Shift"),
    ("total_shifts", "Shifts Worked"),
    ("adjusted_avg_driving_seconds", "Avg Drive Time (Adj)"),
    ("raw_avg_driving_seconds", "Avg Drive Time (Raw)"),
    ("credited_drive_score_pct", "Credited Drive Score %"),
    ("avg_on_duty_seconds", "Avg On-Duty"),
    ("avg_break_seconds", "Avg Break"),
    ("on_time_pct", "On-Time %"),
    ("attendance_reliability_pct", "Reliability %"),
    ("pooled_speeding_pct", "Speeding %"),
    ("target_attainment_pct", "Target Attainment %"),
    ("short_shift_count", "Short Shifts"),
    ("exception_count", "Exceptions"),
)
_SORT_LABELS: dict[str, str] = dict(OVERVIEW_SORT_OPTIONS)

_SHIFT_SORT_ORDER: dict[str, int] = {"Morning": 0, "Afternoon": 1}


def _shift_sort_key(shift_type: str | None) -> int | None:
    if shift_type is None:
        return None
    return _SHIFT_SORT_ORDER.get(shift_type)


_SORT_EXTRACTORS: dict[str, Callable[[HubOverviewRowDTO], str | int | float | None]] = {
    "driver_name": lambda r: r.driver_identity.display_label.lower(),
    "shift_type": lambda r: _shift_sort_key(r.shift_type),
    "total_shifts": lambda r: r.total_shifts,
    "adjusted_avg_driving_seconds": lambda r: r.adjusted_avg_driving_seconds,
    "raw_avg_driving_seconds": lambda r: r.raw_avg_driving_seconds,
    "credited_drive_score_pct": lambda r: r.credited_drive_score_pct,
    "avg_on_duty_seconds": lambda r: r.avg_on_duty_seconds,
    "avg_break_seconds": lambda r: r.avg_break_seconds,
    "on_time_pct": lambda r: r.on_time_pct,
    "attendance_reliability_pct": lambda r: r.attendance_reliability_pct,
    "pooled_speeding_pct": lambda r: r.pooled_speeding_pct,
    "target_attainment_pct": lambda r: r.target_attainment_pct,
    "short_shift_count": lambda r: r.short_shift_count,
    "exception_count": lambda r: r.exception_count,
}


@dataclass(frozen=True)
class OverviewPeriodSummaryDTO:
    """Formatted Hub period KPI summary, coverage status, and prior-period deltas."""

    total_driving_hm: str
    mean_driving_hm: str
    mean_driving_n: int
    mean_on_duty_hm: str
    mean_on_duty_n: int
    duty_incomplete_n: int
    mean_break_hm: str
    mean_break_n: int
    pooled_speeding_text: str
    speeding_provenance_label: str
    speeding_tracked_n: int
    speeding_total_n: int
    shifts_gte_target: int
    shifts_gte_6h: int
    shifts_lt_6h: int
    coverage_status: str
    coverage_warnings: tuple[str, ...]
    latest_shift_date: date | None
    days_with_data: int
    total_shifts: int
    active_drivers_with_activity: int
    archived_drivers_with_activity: int
    deltas: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class OverviewViewResult:
    """Result returned by `render_performance_overview_view` to the Wave 8 router."""

    window: DateWindow
    selected_driver_key: str | None = None
    shift_filter: str = "All"
    include_inactive_or_archived: bool = True
    search_query: str = ""
    sort_by: str = "driver_name"
    sort_ascending: bool = True
    visible_driver_keys: tuple[str, ...] = ()
    period_summary: OverviewPeriodSummaryDTO | None = None
    daily_trend_count: int = 0


def resolve_overview_date_window(
    preset: str,
    *,
    today: date | None = None,
    custom_start: date | None = None,
    custom_end: date | None = None,
) -> DateWindow:
    """Resolves a Hub Overview date preset or custom range into an inclusive PT `DateWindow`."""
    ref_today = today if today is not None else get_hub_today()
    clean_preset = str(preset or "").strip()
    if clean_preset in ("Custom range", "custom"):
        if custom_start is None or custom_end is None:
            raise ValueError("Both custom start date and end date are required.")
        if custom_start > custom_end:
            raise ValueError("Custom start date must be on or before end date.")
        return DateWindow(start_date=custom_start, end_date=custom_end)

    days = OVERVIEW_PRESET_DAYS.get(clean_preset)
    if days is None:
        raise ValueError(f"Unsupported overview date preset: {preset!r}")
    return DateWindow(
        start_date=ref_today - timedelta(days=days - 1),
        end_date=ref_today,
    )


def map_shift_filter_to_service(shift_filter: str) -> str | None:
    """Maps UI shift filter (`All` / `AM` / `PM`) to `load_hub_overview(shift_type_filter=...)`."""
    clean = str(shift_filter or "").strip()
    if clean not in _SHIFT_TO_SERVICE_FILTER:
        raise ValueError(f"Unsupported shift filter: {shift_filter!r}")
    return _SHIFT_TO_SERVICE_FILTER[clean]


def _format_shift_badge(shift_type: str | None) -> str:
    if shift_type == "Morning":
        return "AM"
    if shift_type == "Afternoon":
        return "PM"
    return "Unclassified"


def format_overview_row_label(row: HubOverviewRowDTO) -> str:
    """Formats a human-readable driver selector label preserving active/archived status."""
    status_label = "Active" if row.is_active_roster else "Archived / Inactive"
    shift_label = _format_shift_badge(row.shift_type)
    return f"{row.driver_identity.display_label} ({status_label} · {shift_label})"


def filter_and_sort_overview_rows(
    rows: Sequence[HubOverviewRowDTO],
    *,
    shift_filter: str = "All",
    include_inactive: bool = True,
    search_query: str = "",
    sort_by: str = "driver_name",
    sort_ascending: bool = True,
) -> tuple[HubOverviewRowDTO, ...]:
    """Filters and deterministically sorts `HubOverviewRowDTO` rows with `None` always last."""
    target_shift = map_shift_filter_to_service(shift_filter)
    extractor = _SORT_EXTRACTORS.get(sort_by)
    if extractor is None:
        raise ValueError(f"Unsupported overview sort column: {sort_by!r}")

    clean_query = str(search_query or "").strip().lower()
    filtered: list[HubOverviewRowDTO] = []
    for row in rows:
        if target_shift is not None and row.shift_type != target_shift:
            continue
        if not include_inactive and not row.is_active_roster:
            continue
        if clean_query:
            display_lc = row.driver_identity.display_label.lower()
            sched_lc = (row.driver_identity.scheduler_driver_name or "").lower()
            if clean_query not in display_lc and clean_query not in sched_lc:
                continue
        filtered.append(row)

    # Sort by tie-breaker first (Timsort is stable), then partition None values to the bottom.
    tie_sorted = sorted(
        filtered,
        key=lambda r: (
            r.driver_identity.display_label.lower(),
            r.driver_identity.canonical_key,
        ),
    )
    present: list[HubOverviewRowDTO] = []
    missing: list[HubOverviewRowDTO] = []
    for row in tie_sorted:
        if extractor(row) is None:
            missing.append(row)
        else:
            present.append(row)

    # extractor(row) is guaranteed non-None inside `present`.
    def _non_null_key(row: HubOverviewRowDTO) -> Any:
        val = extractor(row)
        assert val is not None
        return val

    sorted_present = sorted(present, key=_non_null_key, reverse=not sort_ascending)
    return tuple(sorted_present) + tuple(missing)


def _format_optional_pct(value: float | None, *, decimals: int = 1) -> str:
    if value is None:
        return "—"
    return f"{round_half_up_pct(value, decimals=decimals)}%"


def _format_optional_hm(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    return format_seconds_hm(seconds)


def build_overview_comparison_df(rows: Sequence[HubOverviewRowDTO]) -> pd.DataFrame:
    """Builds the formatted comparison DataFrame for `st.dataframe` display."""
    formatted_rows: list[dict[str, Any]] = []
    for row in rows:
        on_duty_text = (
            f"{format_seconds_hm(row.avg_on_duty_seconds)} (n={row.duty_eligible_n})"
            if row.avg_on_duty_seconds is not None
            else "—"
        )
        if row.pooled_speeding_pct is not None:
            speeding_text = _format_optional_pct(row.pooled_speeding_pct, decimals=2)
        elif row.speeding_provenance is SpeedingProvenance.UNAVAILABLE:
            speeding_text = "Unavailable"
        else:
            speeding_text = "—"

        formatted_rows.append(
            {
                "Driver": row.driver_identity.display_label,
                "Status": "Active" if row.is_active_roster else "Archived / Inactive",
                "Shift": _format_shift_badge(row.shift_type),
                "Shifts": int(row.total_shifts),
                "Avg Drive (Adj)": _format_optional_hm(
                    row.adjusted_avg_driving_seconds
                ),
                "Avg Drive (Raw)": _format_optional_hm(row.raw_avg_driving_seconds),
                "Credited Score": _format_optional_pct(
                    row.credited_drive_score_pct, decimals=1
                ),
                "Avg On-Duty": on_duty_text,
                "Avg Break": _format_optional_hm(row.avg_break_seconds),
                "On-Time %": _format_optional_pct(row.on_time_pct, decimals=1),
                "Reliability %": _format_optional_pct(
                    row.attendance_reliability_pct, decimals=1
                ),
                "Speeding %": speeding_text,
                "Target Attainment %": _format_optional_pct(
                    row.target_attainment_pct, decimals=1
                ),
                "Short Shifts": int(row.short_shift_count),
                "Exceptions": int(row.exception_count),
            }
        )
    return pd.DataFrame(formatted_rows)


def format_period_delta(delta: PeriodDeltaDTO | None) -> str:
    """Formats a `PeriodDeltaDTO` for Hub KPI cards, returning `'No prior data'` if absent."""
    if delta is None or delta.delta_value is None or delta.previous_value is None:
        return "No prior data"
    val = delta.delta_value
    if delta.unit == "s":
        hm = format_seconds_hm(abs(val))
        if hm == "00:00":
            return "00:00 vs prior"
        sign = "+" if val > 0 else "-"
        return f"{sign}{hm} vs prior"
    if delta.unit == "%":
        rounded = round_half_up_pct(val, decimals=2)
        if rounded == Decimal("0.00"):
            return "0.00 pp vs prior"
        sign = "+" if rounded > 0 else ""
        return f"{sign}{rounded} pp vs prior"
    return f"{val:+.2f} {delta.unit}".strip()


def build_overview_period_summary(
    projection: HubOverviewProjection,
) -> OverviewPeriodSummaryDTO:
    """Builds the formatted Hub KPI, coverage, provenance, and delta summary from `HubOverviewProjection`."""
    cov = projection.coverage
    has_exact_hub_speed = (
        projection.hub_speeding_provenance is SpeedingProvenance.EXACT_SHIFT
        and projection.hub_pooled_speeding_pct is not None
        and projection.hub_total_speed_tracked_seconds is not None
        and projection.hub_total_speed_tracked_seconds > 0
    )
    effective_provenance = (
        SpeedingProvenance.EXACT_SHIFT
        if has_exact_hub_speed
        else SpeedingProvenance.UNAVAILABLE
    )
    safety_dto = DriverSafetySummaryDTO(
        total_speeding_seconds=projection.hub_total_speeding_seconds,
        total_speed_tracked_seconds=(
            projection.hub_total_speed_tracked_seconds if has_exact_hub_speed else None
        ),
        pooled_speeding_pct=(
            projection.hub_pooled_speeding_pct if has_exact_hub_speed else None
        ),
        provenance=effective_provenance,
        eligible_n=cov.speed_tracked_shifts,
    )
    provenance_label = format_speeding_provenance_label(safety_dto)
    if has_exact_hub_speed and projection.hub_pooled_speeding_pct is not None:
        pooled_speeding_text = _format_optional_pct(
            projection.hub_pooled_speeding_pct, decimals=2
        )
    else:
        pooled_speeding_text = "Unavailable"

    warnings = list(cov.warning_messages)
    has_end_lag = (
        cov.latest_shift_date is not None
        and cov.latest_shift_date < cov.window.end_date
    )
    if cov.total_shifts == 0:
        coverage_status = "uncovered"
        if not any("no samsara" in w.lower() for w in warnings):
            warnings.insert(
                0, "No Samsara shift data recorded in the selected reporting window."
            )
    elif cov.is_stale or has_end_lag:
        coverage_status = "stale_or_partial"
        if has_end_lag and cov.latest_shift_date is not None:
            lag_msg = (
                f"Stale / partial window coverage: latest shift date is "
                f"{cov.latest_shift_date.isoformat()}, before selected window end "
                f"{cov.window.end_date.isoformat()}."
            )
            if lag_msg not in warnings:
                warnings.insert(0, lag_msg)
    elif cov.is_incomplete or warnings:
        coverage_status = "partial_metrics"
    else:
        coverage_status = "complete"

    delta_by_key = {d.metric_key: d for d in projection.period_deltas}
    deltas = {
        key: format_period_delta(delta_by_key.get(key))
        for key in (
            "hub_avg_driving_seconds",
            "hub_avg_on_duty_seconds",
            "hub_avg_break_seconds",
            "hub_pooled_speeding_pct",
        )
    }

    return OverviewPeriodSummaryDTO(
        total_driving_hm=format_seconds_hm(projection.hub_total_driving_seconds),
        mean_driving_hm=_format_optional_hm(projection.hub_avg_driving_seconds),
        mean_driving_n=int(projection.total_shifts),
        mean_on_duty_hm=_format_optional_hm(projection.hub_avg_on_duty_seconds),
        mean_on_duty_n=int(projection.hub_duty_eligible_n),
        duty_incomplete_n=int(cov.incomplete_duty_shifts),
        mean_break_hm=_format_optional_hm(projection.hub_avg_break_seconds),
        mean_break_n=int(projection.total_shifts),
        pooled_speeding_text=pooled_speeding_text,
        speeding_provenance_label=provenance_label,
        speeding_tracked_n=int(cov.speed_tracked_shifts),
        speeding_total_n=int(cov.total_shifts),
        shifts_gte_target=int(projection.hub_shifts_gte_target),
        shifts_gte_6h=int(projection.hub_shifts_gte_6h),
        shifts_lt_6h=int(projection.hub_shifts_lt_6h),
        coverage_status=coverage_status,
        coverage_warnings=tuple(warnings),
        latest_shift_date=cov.latest_shift_date,
        days_with_data=int(cov.days_with_data),
        total_shifts=int(cov.total_shifts),
        active_drivers_with_activity=int(projection.total_active_drivers_with_activity),
        archived_drivers_with_activity=int(
            projection.total_archived_drivers_with_activity
        ),
        deltas=deltas,
    )


def build_daily_trend_df(points: Sequence[DailyTrendPointDTO]) -> pd.DataFrame:
    """Transforms `DailyTrendPointDTO` sequence into structured daily trend table & chart rows."""
    if not points:
        return pd.DataFrame()
    rows: list[dict[str, Any]] = []
    for pt in points:
        if (
            pt.speeding_provenance is SpeedingProvenance.EXACT_SHIFT
            and pt.pooled_speeding_pct is not None
        ):
            speeding_text = _format_optional_pct(pt.pooled_speeding_pct, decimals=2)
            prov_text = SPEEDING_EXACT_LABEL
        else:
            speeding_text = "Unavailable"
            prov_text = SPEEDING_UNAVAILABLE_LABEL
        on_duty_text = (
            f"{format_seconds_hm(pt.avg_on_duty_seconds)} (n={pt.duty_eligible_n})"
            if pt.avg_on_duty_seconds is not None
            else "—"
        )
        rows.append(
            {
                "Date": pt.shift_date.isoformat(),
                "Shifts": int(pt.total_shifts),
                "Total Drive": format_seconds_hm(pt.total_driving_seconds),
                "Avg Drive": _format_optional_hm(pt.avg_driving_seconds),
                "Avg Drive (hrs)": (
                    round(pt.avg_driving_seconds / 3600.0, 2)
                    if pt.avg_driving_seconds is not None
                    else None
                ),
                "Avg On-Duty": on_duty_text,
                "Speeding %": speeding_text,
                "Speeding Source": prov_text,
            }
        )
    return pd.DataFrame(rows)


def load_overview_projection(
    *,
    window: DateWindow,
    shift_type_filter: str | None = None,
    as_of_date: date | None = None,
    auth_context: AuthContext | None = None,
    session_factory: SessionFactory | None = None,
    async_runner: Callable[[Awaitable[HubOverviewProjection]], HubOverviewProjection]
    | None = None,
) -> HubOverviewProjection:
    """Enforces explicit manager auth and loads `HubOverviewProjection` via `load_hub_overview`."""
    ctx = require_explicit_manager(auth_context)
    runner = async_runner if async_runner is not None else run_async
    return runner(
        load_hub_overview(
            window=window,
            shift_type_filter=shift_type_filter,
            as_of_date=as_of_date,
            auth_context=ctx,
            session_factory=session_factory,
        )
    )


def load_overview_daily_trends(
    *,
    window: DateWindow,
    driver_key: str | None = None,
    shift_type_filter: str | None = None,
    as_of_date: date | None = None,
    auth_context: AuthContext | None = None,
    session_factory: SessionFactory | None = None,
    async_runner: Callable[
        [Awaitable[tuple[DailyTrendPointDTO, ...]]], tuple[DailyTrendPointDTO, ...]
    ]
    | None = None,
) -> tuple[DailyTrendPointDTO, ...]:
    """Enforces explicit manager auth and loads daily trend points via `load_daily_trend_points`."""
    ctx = require_explicit_manager(auth_context)
    runner = async_runner if async_runner is not None else run_async
    return runner(
        load_daily_trend_points(
            window=window,
            driver_key=driver_key,
            shift_type_filter=shift_type_filter,
            as_of_date=as_of_date,
            auth_context=ctx,
            session_factory=session_factory,
        )
    )


def _render_period_explanation_section(summary: OverviewPeriodSummaryDTO) -> None:
    """Renders coverage warnings, Hub KPI cards with prior-period deltas, and speeding source."""
    if summary.coverage_status in ("uncovered", "stale_or_partial"):
        st.warning(" ".join(summary.coverage_warnings))
    elif summary.coverage_status == "partial_metrics" and summary.coverage_warnings:
        st.info(" ".join(summary.coverage_warnings))

    latest_label = (
        summary.latest_shift_date.isoformat()
        if summary.latest_shift_date is not None
        else "None"
    )
    st.caption(
        f"Coverage: {summary.days_with_data} day(s) with data · "
        f"{summary.total_shifts} shift(s) "
        f"({summary.active_drivers_with_activity} active, "
        f"{summary.archived_drivers_with_activity} archived/inactive) · "
        f"Latest shift: {latest_label} · "
        f"Speeding Source: {summary.speeding_provenance_label}"
    )

    k1, k2, k3, k4, k5 = st.columns(5)
    with k1:
        st.metric(
            f"Total Drive ({summary.total_shifts} shifts)",
            summary.total_driving_hm,
        )
    with k2:
        drv_delta = summary.deltas.get("hub_avg_driving_seconds", "No prior data")
        st.metric(
            f"Mean Drive (n={summary.mean_driving_n})",
            summary.mean_driving_hm,
            delta=drv_delta,
            delta_color="off" if drv_delta == "No prior data" else "normal",
        )
    with k3:
        duty_delta = summary.deltas.get("hub_avg_on_duty_seconds", "No prior data")
        duty_label = f"Mean On-Duty (n={summary.mean_on_duty_n}" + (
            f", {summary.duty_incomplete_n} incomplete)"
            if summary.duty_incomplete_n > 0
            else ")"
        )
        st.metric(
            duty_label,
            summary.mean_on_duty_hm,
            delta=duty_delta,
            delta_color="off" if duty_delta == "No prior data" else "normal",
        )
    with k4:
        brk_delta = summary.deltas.get("hub_avg_break_seconds", "No prior data")
        st.metric(
            f"Mean Break (n={summary.mean_break_n})",
            summary.mean_break_hm,
            delta=brk_delta,
            delta_color="off" if brk_delta == "No prior data" else "normal",
        )
    with k5:
        spd_delta = summary.deltas.get("hub_pooled_speeding_pct", "No prior data")
        st.metric(
            f"Pooled Speeding ({summary.speeding_tracked_n}/{summary.speeding_total_n} tracked)",
            summary.pooled_speeding_text,
            delta=spd_delta,
            delta_color="off" if spd_delta == "No prior data" else "inverse",
        )

    st.caption(
        f"Thresholds: {summary.shifts_gte_target} ≥ target · "
        f"{summary.shifts_gte_6h} ≥ 6h · {summary.shifts_lt_6h} < 6h"
    )


def _render_daily_trends_section(trend_points: Sequence[DailyTrendPointDTO]) -> None:
    """Renders daily trend chart and tabular series from `load_daily_trend_points`."""
    st.subheader("📈 Daily Trends")
    if not trend_points:
        st.info("No daily trend points recorded for the selected filters and window.")
        return

    trend_df = build_daily_trend_df(trend_points)
    chart_df = trend_df.set_index("Date")[["Avg Drive (hrs)"]]
    st.line_chart(chart_df)
    st.dataframe(
        trend_df.drop(columns=["Avg Drive (hrs)"]),
        width="stretch",
        hide_index=True,
    )


def render_performance_overview_view(
    *,
    auth_context: AuthContext | None = None,
    session_factory: SessionFactory | None = None,
    as_of_date: date | None = None,
    async_runner: Callable[[Awaitable[Any]], Any] | None = None,
) -> OverviewViewResult | None:
    """Renders the Manager-only Hub Performance Overview comparison table and drill-down."""
    try:
        ctx = require_explicit_manager(auth_context)
    except AuthorizationError:
        st.error(
            "Dispatch Manager authorization is required to view Hub Performance Overview."
        )
        return None

    if bool(st.session_state.get("db_read_error", False)):
        st.warning(
            "Database connection is currently degraded. Hub Performance Overview is "
            "temporarily unavailable until connectivity is restored."
        )
        return None

    st.subheader("📊 Hub Performance Overview")
    st.caption(
        "Manager-only fleet comparison across active roster drivers and archived "
        "performance history. Active drivers follow their roster shift; archived "
        "drivers classify by their actual PT shift start against the noon cutoff."
    )

    ref_today = as_of_date if as_of_date is not None else get_hub_today()
    preset = str(
        st.selectbox(
            "Reporting Period",
            options=list(OVERVIEW_PRESET_OPTIONS),
            index=OVERVIEW_PRESET_OPTIONS.index(DEFAULT_OVERVIEW_PRESET),
            key="perf_overview_date_preset",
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
                key="perf_overview_custom_start",
            )
        with d_col2:
            custom_end = st.date_input(
                "End Date (PT)",
                value=ref_today,
                key="perf_overview_custom_end",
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

    f_col1, f_col2, f_col3 = st.columns([1.2, 1.2, 1.6])
    with f_col1:
        shift_filter = str(
            st.radio(
                "Shift",
                options=list(OVERVIEW_SHIFT_OPTIONS),
                index=0,
                horizontal=True,
                key="perf_overview_shift_filter",
            )
        )
    with f_col2:
        include_inactive = bool(
            st.checkbox(
                "Include inactive & archived history",
                value=True,
                key="perf_overview_include_inactive",
            )
        )
    with f_col3:
        search_query = str(
            st.text_input(
                "Search Driver",
                value="",
                placeholder="Filter by driver name...",
                key="perf_overview_search_query",
            )
        )

    s_col1, s_col2 = st.columns([2.0, 1.0])
    with s_col1:
        sort_by = str(
            st.selectbox(
                "Sort By",
                options=[key for key, _label in OVERVIEW_SORT_OPTIONS],
                index=0,
                format_func=lambda k: _SORT_LABELS.get(str(k), str(k)),
                key="perf_overview_sort_by",
            )
        )
    with s_col2:
        sort_ascending = bool(
            st.checkbox(
                "Ascending",
                value=True,
                key="perf_overview_sort_asc",
            )
        )

    try:
        service_shift_filter = map_shift_filter_to_service(shift_filter)
        projection = load_overview_projection(
            window=window,
            shift_type_filter=service_shift_filter,
            as_of_date=ref_today,
            auth_context=ctx,
            session_factory=session_factory,
            async_runner=async_runner,
        )
        trend_points = load_overview_daily_trends(
            window=window,
            shift_type_filter=service_shift_filter,
            as_of_date=ref_today,
            auth_context=ctx,
            session_factory=session_factory,
            async_runner=async_runner,
        )
    except AuthorizationError:
        st.error(
            "Dispatch Manager authorization is required to view Hub Performance Overview."
        )
        return None
    except Exception:
        logger.exception("Failed to load Hub Performance Overview projection.")
        st.warning(
            "Unable to load hub performance overview right now. Please try again shortly."
        )
        return None

    period_summary = build_overview_period_summary(projection)
    _render_period_explanation_section(period_summary)

    filtered_rows = filter_and_sort_overview_rows(
        projection.rows,
        shift_filter=shift_filter,
        include_inactive=include_inactive,
        search_query=search_query,
        sort_by=sort_by,
        sort_ascending=sort_ascending,
    )
    visible_keys = tuple(row.driver_identity.canonical_key for row in filtered_rows)

    selected_driver_key: str | None = None
    if not filtered_rows:
        st.info("No drivers match the selected filters and reporting window.")
        _render_daily_trends_section(trend_points)
        return OverviewViewResult(
            window=window,
            selected_driver_key=None,
            shift_filter=shift_filter,
            include_inactive_or_archived=include_inactive,
            search_query=search_query,
            sort_by=sort_by,
            sort_ascending=sort_ascending,
            visible_driver_keys=(),
            period_summary=period_summary,
            daily_trend_count=len(trend_points),
        )

    st.dataframe(
        build_overview_comparison_df(filtered_rows),
        width="stretch",
        hide_index=True,
    )

    row_by_key = {row.driver_identity.canonical_key: row for row in filtered_rows}
    if st.session_state.get("perf_overview_selected_driver_key") not in row_by_key:
        st.session_state["perf_overview_selected_driver_key"] = visible_keys[0]

    sel_col1, sel_col2 = st.columns([3.0, 1.0])
    with sel_col1:
        chosen_key = str(
            st.selectbox(
                "Driver Scorecard Drill-Down",
                options=list(visible_keys),
                index=0,
                format_func=lambda k: format_overview_row_label(row_by_key[str(k)]),
                key="perf_overview_selected_driver_key",
            )
        )
    with sel_col2:
        open_selected = st.button(
            "Open Scorecard",
            key="perf_overview_btn_open_scorecard",
            width="stretch",
        )

    if open_selected and chosen_key in row_by_key:
        selected_driver_key = chosen_key

    with st.expander("Quick Row Drill-Down", expanded=False):
        for row in filtered_rows:
            c_key = row.driver_identity.canonical_key
            if st.button(
                f"Open {format_overview_row_label(row)}",
                key=f"perf_overview_open_row_{c_key}",
                width="stretch",
            ):
                selected_driver_key = c_key

    _render_daily_trends_section(trend_points)

    return OverviewViewResult(
        window=window,
        selected_driver_key=selected_driver_key,
        shift_filter=shift_filter,
        include_inactive_or_archived=include_inactive,
        search_query=search_query,
        sort_by=sort_by,
        sort_ascending=sort_ascending,
        visible_driver_keys=visible_keys,
        period_summary=period_summary,
        daily_trend_count=len(trend_points),
    )


__all__ = [
    "DEFAULT_OVERVIEW_PRESET",
    "OVERVIEW_PRESET_DAYS",
    "OVERVIEW_PRESET_OPTIONS",
    "OVERVIEW_SHIFT_OPTIONS",
    "OVERVIEW_SORT_OPTIONS",
    "OverviewPeriodSummaryDTO",
    "OverviewViewResult",
    "build_daily_trend_df",
    "build_overview_comparison_df",
    "build_overview_period_summary",
    "filter_and_sort_overview_rows",
    "format_overview_row_label",
    "format_period_delta",
    "load_overview_daily_trends",
    "load_overview_projection",
    "map_shift_filter_to_service",
    "render_performance_overview_view",
    "resolve_overview_date_window",
    "run_async",
]
