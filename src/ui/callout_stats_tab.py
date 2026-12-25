"""Tier 3 UI View: Manager Call-Out, Tardiness & Fleet Reliability Analytics Tab."""

from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any

import pandas as pd
import streamlit as st
from pandas.io.formats.style import Styler
from sqlalchemy.exc import SQLAlchemyError

from src.attendance_service import (
    EXCUSED_TARDY_CATEGORY,
    UNEXCUSED_TARDY_CATEGORY,
    _collect_all_schedule_blocks_for_analytics,
    _compute_rolling_callout_metrics,
    _db_delete_tardiness_record,
    _db_list_incidents_for_date,
    _db_record_tardiness,
    _find_driver_shift_on_date,
    _get_driver_scheduled_dates_list,
    find_default_shift_index_for_date,
    list_scheduled_shifts_for_date,
    update_tardiness_excused,
)
from src.auth import AuthorizationError, get_current_auth_context, require_manager
from src.database import DatabaseConfigurationError
from src.email_service import _notify_eligible_drivers_of_open_shift
from src.history_store import run_async
from src.models import ScheduleResult, _ordinal, get_hub_today
from src.schedule_manager import (
    _get_published_schedule_blocks,
    _refresh_session_cache_from_db,
)
from src.swap_routes import (
    UNEXCUSED_CALLOUT_CATEGORY,
    AttendanceConflictError,
    _execute_clear_call_out_record,
    _execute_mark_slot_called_out,
    _execute_update_call_out_excused,
)
from src.ui.board_dialogs import (
    REDACTED_OPEN_SHIFT_BROADCAST_CONTEXT,
    _parse_optional_non_negative_int,
    _parse_optional_shift_clock_time,
)
from src.ui.performance_tab import (
    CALLOUT_STATS_TAB_LABEL,
    render_manager_performance_exceptions_shortcut_button,
    render_manager_scorecard_shortcut_button,
    resolve_scheduler_scorecard_driver_key,
)

logger = logging.getLogger(__name__)

_CALLOUT_CLASSIFICATION_OPTIONS: dict[str, tuple[bool, str]] = {
    "Unexcused Call-Out": (False, UNEXCUSED_CALLOUT_CATEGORY),
    "Excused — Sick / Medical": (True, "excused_sick"),
    "Excused — PTO / Approved Leave": (True, "excused_pto"),
    "Excused — Other Approved": (True, "excused_other"),
}

_EXCUSED_CALLOUT_CATEGORY_OPTIONS: dict[str, str] = {
    "Excused — Sick / Medical": "excused_sick",
    "Excused — PTO / Approved Leave": "excused_pto",
    "Excused — Other Approved": "excused_other",
}

_TARDY_CLASSIFICATION_OPTIONS: dict[str, tuple[bool, str]] = {
    "Unexcused Tardy": (False, UNEXCUSED_TARDY_CATEGORY),
    "Excused Tardy": (True, EXCUSED_TARDY_CATEGORY),
}

_QUICK_LOG_CLASSIFICATION_OPTIONS: dict[str, tuple[bool, str, str]] = {
    "Unexcused": (False, UNEXCUSED_CALLOUT_CATEGORY, UNEXCUSED_TARDY_CATEGORY),
    "Excused — Sick / Medical": (True, "excused_sick", EXCUSED_TARDY_CATEGORY),
    "Excused — PTO / Approved Leave": (True, "excused_pto", EXCUSED_TARDY_CATEGORY),
    "Excused — Other Approved": (True, "excused_other", EXCUSED_TARDY_CATEGORY),
}

_CATEGORY_LABELS: dict[str, str] = {
    "unexcused_callout": "Unexcused Call-Out",
    "excused_sick": "Excused — Sick",
    "excused_pto": "Excused — PTO",
    "excused_other": "Excused — Other",
    "unexcused_tardy": "Unexcused Tardy",
    "excused_tardy": "Excused Tardy",
}


def _incident_restore_checkbox_key(ev: dict[str, Any]) -> str:
    """Returns an incident-scoped Streamlit key for the Call-Out restore checkbox."""
    return (
        "callout_stats_restore_checkbox_"
        f"{ev.get('incident_type', '')}_"
        f"{ev.get('calendar_date', '')}_"
        f"{ev.get('driver', '')}_"
        f"{ev.get('vehicle', '')}_"
        f"{ev.get('shift_key', '')}"
    )


def _quick_log_row_key(row: dict[str, Any]) -> str:
    """Returns a shift-scoped Streamlit widget key for a Daily Quick-Log row."""
    return (
        f"{row.get('calendar_date', '')}_"
        f"{row.get('driver', '')}_"
        f"{row.get('vehicle', '')}_"
        f"{row.get('shift_key', '')}"
    )


def _default_quick_log_classification_index(
    row: dict[str, Any],
    class_labels: list[str],
) -> int:
    """Maps a row's stored DB incident classification to its Daily Quick-Log selectbox index."""
    if bool(row.get("has_callout")):
        stored_cat = str(row.get("callout_category") or "").strip().lower()
        stored_exc = bool(row.get("callout_is_excused", False))
        for idx, label in enumerate(class_labels):
            opt_exc, opt_co_cat, _ = _QUICK_LOG_CLASSIFICATION_OPTIONS[label]
            if opt_exc == stored_exc and opt_co_cat == stored_cat:
                return idx
        if stored_exc:
            for idx, label in enumerate(class_labels):
                if _QUICK_LOG_CLASSIFICATION_OPTIONS[label][0]:
                    return idx
        return 0
    if bool(row.get("has_tardy")):
        if bool(row.get("tardy_is_excused", False)):
            for idx, label in enumerate(class_labels):
                if _QUICK_LOG_CLASSIFICATION_OPTIONS[label][1] == "excused_other":
                    return idx
        return 0
    return 0


def _merge_reclassifiable_events(
    combined_events: list[dict[str, Any]],
    qlog_callouts: list[dict[str, Any]],
    qlog_tardies: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Merges rolling-window incidents with selected Quick-Log date incidents without duplicates."""
    merged: list[dict[str, Any]] = list(combined_events)
    seen_ids: set[tuple[str, int]] = set()
    seen_nat: set[tuple[str, str, str, str, str]] = set()

    def _keys(
        ev: dict[str, Any],
    ) -> tuple[tuple[str, int] | None, tuple[str, str, str, str, str]]:
        itype = str(ev.get("incident_type") or "")
        raw_id = ev.get("id")
        id_key = (itype, int(raw_id)) if raw_id is not None else None
        nat_key = (
            itype,
            str(ev.get("calendar_date") or "")[:10],
            str(ev.get("driver") or "").strip().lower(),
            str(ev.get("vehicle") or "").strip(),
            str(ev.get("shift_key") or ev.get("shift") or "").strip(),
        )
        return id_key, nat_key

    for ev in merged:
        id_key, nat_key = _keys(ev)
        if id_key is not None:
            seen_ids.add(id_key)
        seen_nat.add(nat_key)

    for ev in (*qlog_callouts, *qlog_tardies):
        id_key, nat_key = _keys(ev)
        if (id_key is not None and id_key in seen_ids) or nat_key in seen_nat:
            continue
        merged.append(ev)
        if id_key is not None:
            seen_ids.add(id_key)
        seen_nat.add(nat_key)
    return merged


def _resolve_block_res_for_row(
    row: dict[str, Any],
    all_blocks: list[tuple[str, ScheduleResult, bool]],
    fallback_res: ScheduleResult,
) -> ScheduleResult:
    """Finds the `ScheduleResult` matching a Daily Quick-Log row's cycle window."""
    target_wk = str(row.get("week_of") or "")
    target_iso = str(row.get("calendar_date") or "")[:10]
    for _lbl, b_res, _is_live in all_blocks:
        if target_wk and b_res.cycle_dates.week1_start.isoformat() == target_wk:
            return b_res
    for _lbl, b_res, _is_live in all_blocks:
        if any(iso[:10] == target_iso for _, _, _, iso in b_res.cycle_dates.day_labels):
            return b_res
    return fallback_res


def _format_incident_category(
    raw_cat: object, *, is_excused: bool, is_tardy: bool
) -> str:
    """Formats a persisted `incident_category` code for display in the Incident Log."""
    cat = str(raw_cat or "").strip().lower()
    if cat in _CATEGORY_LABELS:
        return _CATEGORY_LABELS[cat]
    if is_tardy:
        return "Excused Tardy" if is_excused else "Unexcused Tardy"
    return "Excused — Other" if is_excused else "Unexcused Call-Out"


def _style_driver_callout_dataframe(df: pd.DataFrame) -> Styler:
    """Applies conditional color styling to Call-Outs, Tardies, Reliability %, and On-Time % columns."""

    def _style_bad_pct(val: Any) -> str:
        try:
            v = float(val)
        except (ValueError, TypeError):
            return ""
        if v == 0.0:
            return "background-color: rgba(16, 185, 129, 0.18); color: #6ee7b7; font-weight: 700;"
        if v < 10.0:
            return "background-color: rgba(245, 158, 11, 0.22); color: #fcd34d; font-weight: 800;"
        return "background-color: rgba(244, 63, 94, 0.28); color: #fda4af; font-weight: 800;"

    def _style_good_pct(val: Any) -> str:
        try:
            v = float(val)
        except (ValueError, TypeError):
            return ""
        if v >= 95.0:
            return "color: #6ee7b7; font-weight: 700;"
        if v >= 88.0:
            return "color: #fcd34d; font-weight: 700;"
        return "color: #fda4af; font-weight: 800;"

    styler = df.style.format(
        {
            "Call-Out %": "{:.1f}%",
            "Tardy %": "{:.1f}%",
            "Attendance Reliability %": "{:.1f}%",
            "On-Time %": "{:.1f}%",
        }
    )
    for col in ("Call-Out %", "Call-Outs", "Tardy %", "Tardies"):
        if col in df.columns:
            styler = styler.map(_style_bad_pct, subset=[col])
    for col in ("Attendance Reliability %", "On-Time %"):
        if col in df.columns:
            styler = styler.map(_style_good_pct, subset=[col])
    return styler


def _render_callout_stats_tab() -> None:
    """Renders the Manager Call-Out, Tardiness & Reliability Statistics tab."""
    try:
        auth_ctx = require_manager(get_current_auth_context())
    except AuthorizationError:
        st.error(
            "Manager access required to view or manage Call-Out & Reliability Stats."
        )
        return

    db_degraded = bool(st.session_state.get("db_read_error", False))
    raw_win = st.session_state.get("callout_stats_window_days", 60)
    intro_window_days = (
        int(raw_win)
        if isinstance(raw_win, int)
        and not isinstance(raw_win, bool)
        and raw_win in (30, 60, 90)
        else 60
    )
    st.markdown("### 📊 Driver Call-Out, Tardiness & Fleet Reliability Analytics")
    st.caption(
        f"Manager-only console to log and track **Call-Outs** and **Tardiness** over a rolling **{intro_window_days}-day window**. "
        "Excused absences are excluded from reliability penalties and effective scheduled denominators."
    )
    if db_degraded:
        st.warning(
            "Database connection is currently degraded. Attendance writes and rolling analytics are temporarily disabled."
        )

    if db_degraded:
        all_blocks: list[tuple[str, ScheduleResult, bool]] = []
    else:
        try:
            all_blocks = _collect_all_schedule_blocks_for_analytics(
                auth_context=auth_ctx
            )
        except (
            SQLAlchemyError,
            DatabaseConfigurationError,
            OSError,
            TimeoutError,
            RuntimeError,
        ):
            logger.exception(
                "Failed to collect schedule blocks for attendance analytics."
            )
            st.warning(
                "Unable to load attendance schedule blocks right now. Please try refreshing in a moment."
            )
            return

    primary_res: ScheduleResult = st.session_state.schedule_result
    driver_names = [d.name for d in primary_res.driver_profiles]
    driver_shift_map = {d.name: d.shift_type for d in primary_res.driver_profiles}
    hub_today = get_hub_today()

    # ── Reciprocal Manager-Only Navigation to Performance & Rankings (Tab 9) ─
    with st.container(border=True):
        nav_c1, nav_c2, nav_c3 = st.columns([1.4, 1.3, 1.3])
        with nav_c1:
            if driver_names:
                nav_driver = str(
                    st.selectbox(
                        "Jump to Driver Scorecard (Tab 9):",
                        options=driver_names,
                        key="callout_stats_scorecard_driver_select",
                    )
                    or driver_names[0]
                )
            else:
                nav_driver = ""
        with nav_c2:
            if nav_driver:
                st.write("")
                nav_driver_canonical = (
                    resolve_scheduler_scorecard_driver_key(nav_driver) or nav_driver
                )
                render_manager_scorecard_shortcut_button(
                    nav_driver,
                    source=CALLOUT_STATS_TAB_LABEL,
                    button_key=f"callout_stats_open_scorecard_btn_{nav_driver_canonical}",
                    auth_context=auth_ctx,
                    db_degraded=db_degraded,
                )
        with nav_c3:
            st.write("")
            render_manager_performance_exceptions_shortcut_button(
                source=CALLOUT_STATS_TAB_LABEL,
                button_key="callout_stats_open_exceptions_btn",
                auth_context=auth_ctx,
                db_degraded=db_degraded,
            )

    ctrl_col1, ctrl_col2, ctrl_col3 = st.columns([1.15, 1.35, 1.0])
    with ctrl_col1:
        window_days = st.selectbox(
            "📅 Rolling Lookback Window:",
            options=[30, 60, 90],
            index=1,
            format_func=lambda d: (
                f"Last {d} Days (Standard)" if d == 60 else f"Last {d} Days"
            ),
            key="callout_stats_window_days",
        )
    with ctrl_col2:
        include_future = st.checkbox(
            "Include Upcoming Scheduled Days in Active Cycle",
            value=True,
            help="Includes all days in the currently published 2-week block(s) so incidents logged for today or later this week appear immediately.",
            key="callout_stats_include_future",
        )
    with ctrl_col3:
        sort_mode = st.selectbox(
            "Sort Drivers By:",
            options=[
                "callout_pct_desc",
                "tardy_pct_desc",
                "tardies_desc",
                "callouts_desc",
                "name_asc",
            ],
            format_func=lambda m: {
                "callout_pct_desc": "🚨 Highest Call-Out % First",
                "tardy_pct_desc": "⏱️ Highest Tardy % First",
                "tardies_desc": "⏱️ Most Tardies First",
                "callouts_desc": "📉 Most Call-Outs First",
                "name_asc": "🔤 Driver Name (A–Z)",
            }.get(m, m),
            key="callout_stats_sort_mode",
        )

    metrics: dict[str, Any] | None = None
    if not db_degraded:
        try:
            metrics = _compute_rolling_callout_metrics(
                window_days=int(window_days),
                include_future_cycle_days=bool(include_future),
                today=hub_today,
                auth_context=auth_ctx,
            )
        except (
            SQLAlchemyError,
            DatabaseConfigurationError,
            OSError,
            TimeoutError,
            RuntimeError,
        ):
            logger.exception("Failed to compute rolling call-out metrics.")
            st.warning(
                "Unable to load rolling attendance analytics right now. Please try refreshing in a moment."
            )
            return

    # ── Daily Quick-Log Roster Sheet ─────────────────────────────────────────
    qlog_co_events: list[dict[str, Any]] = []
    qlog_td_events: list[dict[str, Any]] = []
    with st.container(border=True):
        st.markdown("#### ⚡ Daily Quick-Log Roster Sheet")
        st.caption(
            "Log **Unexcused/Excused Call-Outs** or **Tardies** directly on any scheduled shift for the selected date. "
            "Existing incidents display their saved status independent of the rolling analytics filter; use "
            "**1-Click Excused / Unexcused Reclassification** below to edit an existing classification. "
            "Vacating a shift sends a redacted open-shift alert email (`Open Shift Coverage Needed`) with zero medical or driver attribution."
        )
        quick_log_dt = st.date_input(
            "Daily Quick-Log Date:",
            value=hub_today,
            key="stats_daily_quick_log_date",
        )
        quick_log_date = (
            quick_log_dt.date() if isinstance(quick_log_dt, datetime) else quick_log_dt
        )
        quick_log_iso = quick_log_date.isoformat()
        is_future_quick_log_date = quick_log_date > hub_today
        if db_degraded:
            st.info(
                "Daily Quick-Log is paused while the database connection is degraded."
            )
        else:
            if is_future_quick_log_date:
                st.warning(
                    f"Selected date `{quick_log_iso}` is in the future (after `{hub_today.isoformat()}`). "
                    "Tardiness cannot be logged for future dates; future Call-Outs remain enabled."
                )
            qlog_load_failed = False
            try:
                qlog_co_events, qlog_td_events = run_async(
                    _db_list_incidents_for_date(quick_log_iso, auth_context=auth_ctx)
                )
            except (
                SQLAlchemyError,
                DatabaseConfigurationError,
                OSError,
                TimeoutError,
                RuntimeError,
            ):
                logger.exception(
                    "Failed to load Daily Quick-Log incidents for %s.", quick_log_iso
                )
                st.warning(
                    "Unable to load attendance records for the selected date right now."
                )
                qlog_load_failed = True

            if not qlog_load_failed:
                qlog_rows = list_scheduled_shifts_for_date(
                    quick_log_iso,
                    all_blocks,
                    callout_events=qlog_co_events,
                    tardy_events=qlog_td_events,
                    auth_context=auth_ctx,
                )
                if not qlog_rows:
                    st.info(
                        f"No scheduled shifts found on `{quick_log_iso}` across loaded schedule blocks."
                    )
                else:
                    distinct_live_weeks = {
                        str(r.get("week_of") or "").strip()
                        for r in qlog_rows
                        if bool(r.get("is_live", False))
                        and str(r.get("week_of") or "").strip()
                    }
                    distinct_live_sources = {
                        str(r.get("source_label") or "").strip()
                        for r in qlog_rows
                        if bool(r.get("is_live", False))
                        and str(r.get("source_label") or "").strip()
                    }
                    show_source_tag = (
                        len(distinct_live_weeks) > 1 and len(distinct_live_sources) > 1
                    )
                    class_labels = list(_QUICK_LOG_CLASSIFICATION_OPTIONS.keys())
                    for row in qlog_rows:
                        rkey = _quick_log_row_key(row)
                        is_live_row = bool(row.get("is_live", False))
                        has_existing_co = bool(row.get("has_callout", False))
                        has_existing_td = bool(row.get("has_tardy", False))
                        default_class_idx = _default_quick_log_classification_index(
                            row, class_labels
                        )
                        source_lbl = str(row.get("source_label") or "").strip()
                        source_tag = (
                            f" • `{source_lbl}`"
                            if (show_source_tag and source_lbl)
                            else ""
                        )
                        q_c1, q_c2, q_c3, q_c4, q_c5 = st.columns(
                            [1.8, 1.35, 0.9, 0.8, 0.75]
                        )
                        with q_c1:
                            st.markdown(
                                f"**{row['driver']}** • `{row['shift_key']}` • "
                                f"Van {row['vehicle']} — *{row['status']}*{source_tag}"
                            )
                        with q_c2:
                            sel_q_class = str(
                                st.selectbox(
                                    f"Classification ({row['driver']} {row['shift_key']})",
                                    options=class_labels,
                                    index=default_class_idx,
                                    disabled=db_degraded
                                    or (has_existing_co and has_existing_td),
                                    key=f"qlog_class_{rkey}",
                                    label_visibility="collapsed",
                                )
                                or class_labels[default_class_idx]
                            )
                        q_excused, q_co_cat, q_td_cat = (
                            _QUICK_LOG_CLASSIFICATION_OPTIONS.get(
                                sel_q_class,
                                (
                                    False,
                                    UNEXCUSED_CALLOUT_CATEGORY,
                                    UNEXCUSED_TARDY_CATEGORY,
                                ),
                            )
                        )
                        with q_c3:
                            q_vacate = bool(
                                st.checkbox(
                                    "Vacate to OPEN",
                                    value=bool(
                                        row.get("callout_vacated_to_open", False)
                                    ),
                                    disabled=db_degraded
                                    or (not is_live_row)
                                    or has_existing_co,
                                    key=f"qlog_vacate_{rkey}",
                                )
                            )
                        with q_c4:
                            q_co_clicked = st.button(
                                "🚨 Call-Out",
                                width="stretch",
                                disabled=db_degraded
                                or (not is_live_row)
                                or has_existing_co,
                                help=(
                                    "Call-out already logged — use 1-Click Reclassification below to edit."
                                    if has_existing_co
                                    else None
                                ),
                                key=f"btn_qlog_callout_{rkey}",
                            )
                        with q_c5:
                            q_td_clicked = st.button(
                                "⏱️ Tardy",
                                width="stretch",
                                disabled=db_degraded
                                or has_existing_td
                                or is_future_quick_log_date,
                                help=(
                                    "Tardiness cannot be logged for future dates."
                                    if is_future_quick_log_date
                                    else (
                                        "Tardy already logged — use 1-Click Reclassification below to edit."
                                        if has_existing_td
                                        else None
                                    )
                                ),
                                key=f"btn_qlog_tardy_{rkey}",
                            )

                        with st.expander(
                            f"⏱️ Optional Timing Details — {row['driver']} ({row['shift_key']}, Van {row['vehicle']})",
                            expanded=False,
                        ):
                            t_c1, t_c2, t_c3, t_c4 = st.columns(4)
                            with t_c1:
                                q_notice_raw = st.text_input(
                                    "Call-Out Notice (min)",
                                    value="",
                                    placeholder="e.g. 45 or 0",
                                    disabled=db_degraded
                                    or (not is_live_row)
                                    or has_existing_co,
                                    key=f"qlog_notice_min_{rkey}",
                                )
                            with t_c2:
                                q_sched_start_raw = st.text_input(
                                    "Scheduled Start (HH:MM PT)",
                                    value="",
                                    placeholder="e.g. 06:00",
                                    disabled=db_degraded
                                    or (has_existing_co and has_existing_td),
                                    key=f"qlog_sched_start_{rkey}",
                                )
                            with t_c3:
                                q_actual_arrival_raw = st.text_input(
                                    "Actual Arrival (HH:MM PT)",
                                    value="",
                                    placeholder="e.g. 06:15",
                                    disabled=db_degraded or has_existing_td,
                                    key=f"qlog_actual_arrival_{rkey}",
                                )
                            with t_c4:
                                q_minutes_late_raw = st.text_input(
                                    "Minutes Late",
                                    value="",
                                    placeholder="e.g. 15 or 0",
                                    disabled=db_degraded or has_existing_td,
                                    key=f"qlog_minutes_late_{rkey}",
                                )

                            parsed_notice, notice_err = (
                                _parse_optional_non_negative_int(
                                    q_notice_raw, field_label="Call-Out Notice (min)"
                                )
                            )
                            parsed_q_sched, q_sched_err = (
                                _parse_optional_shift_clock_time(
                                    q_sched_start_raw,
                                    calendar_date_iso=str(row["calendar_date"]),
                                    field_label="Scheduled Start",
                                )
                            )
                            parsed_td_arr, td_arr_err = (
                                _parse_optional_shift_clock_time(
                                    q_actual_arrival_raw,
                                    calendar_date_iso=str(row["calendar_date"]),
                                    field_label="Actual Arrival",
                                )
                            )
                            parsed_td_min, td_min_err = (
                                _parse_optional_non_negative_int(
                                    q_minutes_late_raw, field_label="Minutes Late"
                                )
                            )
                            for timing_err in (
                                notice_err,
                                q_sched_err,
                                td_arr_err,
                                td_min_err,
                            ):
                                if timing_err:
                                    st.warning(timing_err)

                        if q_co_clicked:
                            if notice_err or q_sched_err:
                                st.error(
                                    notice_err or q_sched_err or "Invalid timing input."
                                )
                            else:
                                try:
                                    co_rec = run_async(
                                        _execute_mark_slot_called_out(
                                            day_idx=int(row["day_idx"]),
                                            vehicle_id=str(row["vehicle"]),
                                            shift=str(row["shift_key"]),
                                            driver_name=str(row["driver"]),
                                            block_week_of=str(row["week_of"]),
                                            vacate_to_open=q_vacate,
                                            notes="",
                                            is_excused=q_excused,
                                            incident_category=q_co_cat,
                                            scheduled_start_time=parsed_q_sched,
                                            notice_minutes=parsed_notice,
                                            auth_context=auth_ctx,
                                        )
                                    )
                                    email_warning = False
                                    if q_vacate and is_live_row:
                                        try:
                                            target_res = _resolve_block_res_for_row(
                                                row, all_blocks, primary_res
                                            )
                                            published_blocks = (
                                                _get_published_schedule_blocks()
                                            )
                                            _notify_eligible_drivers_of_open_shift(
                                                target_res,
                                                day_idx=int(row["day_idx"]),
                                                vehicle_id=str(row["vehicle"]),
                                                raw_shift=str(row["shift_key"]),
                                                reason_context=REDACTED_OPEN_SHIFT_BROADCAST_CONTEXT,
                                                blocks_list=published_blocks,
                                                auth_context=auth_ctx,
                                                active_roster=list(
                                                    st.session_state.get("drivers")
                                                    or []
                                                ),
                                            )
                                        except (
                                            OSError,
                                            RuntimeError,
                                            ValueError,
                                            SQLAlchemyError,
                                            DatabaseConfigurationError,
                                        ):
                                            logger.exception(
                                                "Call-out saved, but open-shift broadcast email failed for %s on %s",
                                                row.get("driver"),
                                                quick_log_iso,
                                            )
                                            email_warning = True
                                    _refresh_session_cache_from_db(
                                        auth_context=auth_ctx
                                    )
                                    if email_warning:
                                        st.warning(
                                            "Call-out saved, but the open-shift alert email could not be sent."
                                        )
                                    st.success(
                                        f"Logged **{'Excused Absence' if q_excused else 'Call-Out'}** "
                                        f"for **{row['driver']}** on **{co_rec.calendarDate}**."
                                    )
                                    st.rerun()
                                except AuthorizationError:
                                    st.error(
                                        "Manager access required to record attendance incidents."
                                    )
                                except AttendanceConflictError as exc:
                                    _refresh_session_cache_from_db(
                                        auth_context=auth_ctx
                                    )
                                    st.warning(str(exc))
                                except ValueError as exc:
                                    st.error(str(exc))
                                except Exception:
                                    logger.exception(
                                        "Failed to log Daily Quick-Log call-out for %s on %s",
                                        row.get("driver"),
                                        quick_log_iso,
                                    )
                                    st.error(
                                        "Unable to save the call-out right now. Please try again."
                                    )
                        elif q_td_clicked:
                            first_td_err = q_sched_err or td_arr_err or td_min_err
                            if first_td_err:
                                st.error(first_td_err)
                            else:
                                try:
                                    td_saved = run_async(
                                        _db_record_tardiness(
                                            calendar_date_iso=str(row["calendar_date"]),
                                            driver_name=str(row["driver"]),
                                            vehicle_id=str(row["vehicle"]),
                                            shift_key=str(row["shift_key"]),
                                            day_idx=int(row["day_idx"]),
                                            day_label=str(row["day_label"]),
                                            week_of=str(row["week_of"]),
                                            notes="",
                                            is_excused=q_excused,
                                            incident_category=q_td_cat,
                                            scheduled_start_time=parsed_q_sched,
                                            actual_arrival_time=parsed_td_arr,
                                            minutes_late=parsed_td_min,
                                            today=hub_today,
                                            auth_context=auth_ctx,
                                        )
                                    )
                                    st.success(
                                        f"Logged **{'Excused Tardy' if q_excused else 'Tardy'}** "
                                        f"for **{row['driver']}** on **{td_saved['calendarDate']}**."
                                    )
                                    st.rerun()
                                except AuthorizationError:
                                    st.error(
                                        "Manager access required to record attendance incidents."
                                    )
                                except AttendanceConflictError as exc:
                                    st.warning(str(exc))
                                except ValueError as exc:
                                    st.error(str(exc))
                                except Exception:
                                    logger.exception(
                                        "Failed to log Daily Quick-Log tardy for %s on %s",
                                        row.get("driver"),
                                        quick_log_iso,
                                    )
                                    st.error(
                                        "Unable to save the tardiness record right now. Please try again."
                                    )

    # ── Ad-Hoc Single-Driver Logging Form (Expander) ─────────────────────────
    with st.expander(
        "📝 Log Ad-Hoc / Off-Grid Incident (Single Driver Form)",
        expanded=False,
    ):
        top_c1, top_c2, top_c3 = st.columns([1.1, 1.35, 1.45])

        with top_c1:
            sel_driver = st.selectbox(
                "1. Select Driver:",
                options=driver_names,
                key="stats_log_driver_select",
            )

        with top_c2:
            date_pick_mode = st.radio(
                "2. Date Selection Mode:",
                options=["scheduled_list", "calendar_picker"],
                format_func=lambda m: (
                    "📅 Pick from Driver's Scheduled Shifts"
                    if m == "scheduled_list"
                    else "🗓️ Pick Any Date on Calendar"
                ),
                horizontal=False,
                key="stats_log_date_mode",
            )

        with top_c3:
            incident_mode = st.radio(
                "3. Mark Shift As:",
                options=["tardy", "callout_keep", "callout_vacate"],
                format_func=lambda m: (
                    "⏱️ Tardy (Internal Statistic Only — No Schedule Change)"
                    if m == "tardy"
                    else (
                        "🚨 Called Out (Mark 'CALLED OUT' on Schedule Grid)"
                        if m == "callout_keep"
                        else "🚨 Called Out (Vacate Van to OPEN SHIFT & Email Drivers)"
                    )
                ),
                key="stats_log_incident_mode",
            )

        if incident_mode == "tardy":
            td_labels = list(_TARDY_CLASSIFICATION_OPTIONS.keys())
            sel_td_class = str(
                st.selectbox(
                    "Tardy Classification:",
                    options=td_labels,
                    key="stats_log_tardy_category",
                )
                or td_labels[0]
            )
            adhoc_is_excused, adhoc_category = _TARDY_CLASSIFICATION_OPTIONS.get(
                sel_td_class, (False, UNEXCUSED_TARDY_CATEGORY)
            )
        else:
            co_labels = list(_CALLOUT_CLASSIFICATION_OPTIONS.keys())
            sel_co_class = str(
                st.selectbox(
                    "Call-Out Classification:",
                    options=co_labels,
                    key="stats_log_callout_category",
                )
                or co_labels[0]
            )
            adhoc_is_excused, adhoc_category = _CALLOUT_CLASSIFICATION_OPTIONS.get(
                sel_co_class, (False, UNEXCUSED_CALLOUT_CATEGORY)
            )

        driver_sched_list = _get_driver_scheduled_dates_list(
            sel_driver, all_blocks, window_days=90, auth_context=auth_ctx
        )
        resolved_shift_info: dict[str, Any] | None = None

        mid_c1, mid_c2, mid_c3 = st.columns([1.6, 0.9, 1.5])
        with mid_c1:
            if date_pick_mode == "scheduled_list" and driver_sched_list:
                default_sched_idx = find_default_shift_index_for_date(
                    driver_sched_list,
                    hub_today,
                    lambda item: item.get("calendar_date"),
                )
                sel_idx = st.selectbox(
                    f"Select {sel_driver}'s Shift Date:",
                    options=list(range(len(driver_sched_list))),
                    index=default_sched_idx,
                    format_func=lambda i: (
                        f"{driver_sched_list[i]['calendar_date']} ({driver_sched_list[i]['day_label']}) • "
                        f"{driver_sched_list[i]['shift_key']} • Van {driver_sched_list[i]['vehicle']} "
                        f"[{driver_sched_list[i]['status_tag']}]"
                    ),
                    key=f"stats_sched_date_sel_{sel_driver}",
                )
                resolved_shift_info = driver_sched_list[sel_idx]
            else:
                picked_dt = st.date_input(
                    f"Select Date for {sel_driver}:",
                    value=hub_today,
                    key=f"stats_cal_date_picker_{sel_driver}",
                )
                picked_iso = picked_dt.isoformat()
                found_on_grid = _find_driver_shift_on_date(
                    sel_driver, picked_iso, all_blocks, auth_context=auth_ctx
                )
                if found_on_grid is not None:
                    resolved_shift_info = found_on_grid
                    st.caption(
                        f"✅ Matched scheduled shift: **{found_on_grid['shift_key']}** on **Van {found_on_grid['vehicle']}** ({found_on_grid['day_label']})"
                    )
                else:
                    default_shf = driver_shift_map.get(sel_driver, "Morning")
                    fallback_van = next(
                        (v.vehicle_id for v in primary_res.fleet if v.is_active),
                        primary_res.fleet[0].vehicle_id if primary_res.fleet else "",
                    )
                    resolved_shift_info = {
                        "calendar_date": picked_iso,
                        "day_idx": 0,
                        "day_label": f"{picked_dt.strftime('%a')} {_ordinal(picked_dt.day)}",
                        "week_of": primary_res.cycle_dates.week1_start.isoformat(),
                        "vehicle": fallback_van,
                        "shift_key": default_shf,
                        "base_shift": default_shf,
                        "source_label": "Manual Date Entry",
                        "is_live": False,
                        "block_res": primary_res,
                    }

        with mid_c2:
            active_vans = [v.vehicle_id for v in primary_res.fleet] or ["—"]
            default_van = (
                resolved_shift_info["vehicle"]
                if (
                    resolved_shift_info
                    and resolved_shift_info["vehicle"] in active_vans
                )
                else active_vans[0]
            )
            chosen_van = st.selectbox(
                "Vehicle #:",
                options=active_vans,
                index=active_vans.index(default_van),
                key=f"stats_van_override_{sel_driver}_{resolved_shift_info['calendar_date'] if resolved_shift_info else 'none'}",
            )

        with mid_c3:
            note_placeholder = (
                "e.g., arrived at 6:29 AM"
                if incident_mode == "tardy"
                else "e.g., call out sick at 5:29 AM"
            )
            incident_notes = st.text_input(
                "4. Note (Arrival Time / Call-Out Reason):",
                placeholder=note_placeholder,
                key="stats_log_notes_input",
            )

        adhoc_notice_raw = ""
        adhoc_sched_start_raw = ""
        adhoc_actual_arrival_raw = ""
        adhoc_minutes_late_raw = ""
        if incident_mode == "tardy":
            at_c1, at_c2, at_c3 = st.columns(3)
            with at_c1:
                adhoc_sched_start_raw = st.text_input(
                    "Scheduled Start (HH:MM PT, optional):",
                    value="",
                    placeholder="e.g. 06:00",
                    key="stats_log_sched_start_input",
                )
            with at_c2:
                adhoc_actual_arrival_raw = st.text_input(
                    "Actual Arrival (HH:MM PT, optional):",
                    value="",
                    placeholder="e.g. 06:15",
                    key="stats_log_actual_arrival_input",
                )
            with at_c3:
                adhoc_minutes_late_raw = st.text_input(
                    "Minutes Late (optional):",
                    value="",
                    placeholder="e.g. 15 or 0",
                    key="stats_log_minutes_late_input",
                )
        else:
            ac_c1, ac_c2 = st.columns(2)
            with ac_c1:
                adhoc_notice_raw = st.text_input(
                    "Notice Given (minutes, optional):",
                    value="",
                    placeholder="e.g. 45 or 0",
                    key="stats_log_notice_minutes_input",
                )
            with ac_c2:
                adhoc_sched_start_raw = st.text_input(
                    "Scheduled Start (HH:MM PT, optional):",
                    value="",
                    placeholder="e.g. 06:00",
                    key="stats_log_sched_start_input",
                )

        adhoc_cal_iso = (
            str(resolved_shift_info["calendar_date"])
            if resolved_shift_info is not None
            else hub_today.isoformat()
        )
        a_sched: datetime | None = None
        a_sched_err: str | None = None
        a_arr: datetime | None = None
        a_arr_err: str | None = None
        a_min: int | None = None
        a_min_err: str | None = None
        a_notice: int | None = None
        a_notice_err: str | None = None
        a_co_sched: datetime | None = None
        a_co_sched_err: str | None = None
        if incident_mode == "tardy":
            a_sched, a_sched_err = _parse_optional_shift_clock_time(
                adhoc_sched_start_raw,
                calendar_date_iso=adhoc_cal_iso,
                field_label="Scheduled Start",
            )
            a_arr, a_arr_err = _parse_optional_shift_clock_time(
                adhoc_actual_arrival_raw,
                calendar_date_iso=adhoc_cal_iso,
                field_label="Actual Arrival",
            )
            a_min, a_min_err = _parse_optional_non_negative_int(
                adhoc_minutes_late_raw,
                field_label="Minutes Late",
            )
            for timing_err in (a_sched_err, a_arr_err, a_min_err):
                if timing_err:
                    st.warning(timing_err)
        else:
            a_notice, a_notice_err = _parse_optional_non_negative_int(
                adhoc_notice_raw,
                field_label="Notice Given (minutes)",
            )
            a_co_sched, a_co_sched_err = _parse_optional_shift_clock_time(
                adhoc_sched_start_raw,
                calendar_date_iso=adhoc_cal_iso,
                field_label="Scheduled Start",
            )
            for timing_err in (a_notice_err, a_co_sched_err):
                if timing_err:
                    st.warning(timing_err)

        adhoc_selected_date: date | None = None
        if resolved_shift_info is not None:
            try:
                adhoc_selected_date = date.fromisoformat(
                    str(resolved_shift_info["calendar_date"])[:10]
                )
            except ValueError:
                adhoc_selected_date = None
        is_future_adhoc_tardy = (
            incident_mode == "tardy"
            and adhoc_selected_date is not None
            and adhoc_selected_date > hub_today
        )
        if is_future_adhoc_tardy and adhoc_selected_date is not None:
            st.warning(
                f"Selected date `{adhoc_selected_date.isoformat()}` is in the future "
                f"(after `{hub_today.isoformat()}`). Tardiness cannot be logged for future dates; "
                "switch to a Call-Out mode if logging an advance call-out."
            )

        is_unmatched_callout = (incident_mode != "tardy") and (
            resolved_shift_info is None
            or not bool(resolved_shift_info.get("is_live", False))
        )
        if is_unmatched_callout:
            st.warning(
                f"No live scheduled shift found for **{sel_driver}** on "
                f"**{resolved_shift_info['calendar_date'] if resolved_shift_info else 'selected date'}**. "
                "Call-Outs require a live scheduled shift; pick a scheduled shift date or choose **Tardy**."
            )

        btn_label = (
            f"⏱️ Save Tardiness for {sel_driver} (Internal Stat Only)"
            if incident_mode == "tardy"
            else f"🚨 Record Call-Out for {sel_driver} & Update Schedule"
        )
        if (
            st.button(
                btn_label,
                type="primary",
                width="stretch",
                disabled=db_degraded or is_unmatched_callout or is_future_adhoc_tardy,
                key="btn_stats_submit_incident",
            )
            and resolved_shift_info is not None
        ):
            c_cal_dt = str(resolved_shift_info["calendar_date"])
            c_day_idx = int(resolved_shift_info["day_idx"])
            c_day_lbl = str(resolved_shift_info["day_label"])
            c_wk_of = str(resolved_shift_info["week_of"])
            c_shf_key = str(resolved_shift_info["shift_key"])

            try:
                if incident_mode == "tardy":
                    first_adhoc_err = a_sched_err or a_arr_err or a_min_err
                    if first_adhoc_err:
                        st.error(first_adhoc_err)
                    else:
                        td_saved = run_async(
                            _db_record_tardiness(
                                calendar_date_iso=c_cal_dt,
                                driver_name=sel_driver,
                                vehicle_id=chosen_van,
                                shift_key=c_shf_key,
                                day_idx=c_day_idx,
                                day_label=c_day_lbl,
                                week_of=c_wk_of,
                                notes=incident_notes,
                                is_excused=adhoc_is_excused,
                                incident_category=adhoc_category,
                                scheduled_start_time=a_sched,
                                actual_arrival_time=a_arr,
                                minutes_late=a_min,
                                today=hub_today,
                                auth_context=auth_ctx,
                            )
                        )
                        st.success(
                            f"Saved internal **Tardiness** for **{sel_driver}** on **{td_saved['calendarDate']}** "
                            f"({c_shf_key}, Van {chosen_van}) — Note: *{td_saved['notes'] or '—'}*"
                        )
                        st.rerun()
                elif not bool(resolved_shift_info.get("is_live", False)):
                    st.error(
                        f"Cannot record a Call-Out for {sel_driver} on {c_cal_dt}: no live scheduled shift matches that date."
                    )
                else:
                    if a_notice_err or a_co_sched_err:
                        st.error(
                            a_notice_err or a_co_sched_err or "Invalid timing input."
                        )
                    else:
                        vacate_bool = incident_mode == "callout_vacate"
                        co_rec = run_async(
                            _execute_mark_slot_called_out(
                                day_idx=c_day_idx,
                                vehicle_id=chosen_van,
                                shift=c_shf_key,
                                driver_name=sel_driver,
                                block_week_of=c_wk_of,
                                vacate_to_open=vacate_bool,
                                notes=incident_notes,
                                is_excused=adhoc_is_excused,
                                incident_category=adhoc_category,
                                scheduled_start_time=a_co_sched,
                                notice_minutes=a_notice,
                                auth_context=auth_ctx,
                            )
                        )
                        email_warning = False
                        if vacate_bool and resolved_shift_info.get("is_live"):
                            try:
                                published_blocks = _get_published_schedule_blocks()
                                _notify_eligible_drivers_of_open_shift(
                                    resolved_shift_info["block_res"],
                                    day_idx=c_day_idx,
                                    vehicle_id=chosen_van,
                                    raw_shift=c_shf_key,
                                    reason_context=REDACTED_OPEN_SHIFT_BROADCAST_CONTEXT,
                                    blocks_list=published_blocks,
                                    auth_context=auth_ctx,
                                    active_roster=list(
                                        st.session_state.get("drivers") or []
                                    ),
                                )
                            except (
                                OSError,
                                RuntimeError,
                                ValueError,
                                SQLAlchemyError,
                                DatabaseConfigurationError,
                            ):
                                logger.exception(
                                    "Call-out saved, but open-shift broadcast email failed for %s on %s",
                                    sel_driver,
                                    c_cal_dt,
                                )
                                email_warning = True
                        _refresh_session_cache_from_db(auth_context=auth_ctx)
                        if email_warning:
                            st.warning(
                                "Call-out saved, but the open-shift alert email could not be sent."
                            )
                        st.success(
                            f"Recorded **Call-Out** for **{sel_driver}** on **{co_rec.calendarDate}** "
                            f"({c_shf_key}, Van {chosen_van}) — Note: *{co_rec.notes or '—'}*"
                        )
                        st.rerun()
            except AuthorizationError:
                st.error("Manager access required to record attendance incidents.")
            except AttendanceConflictError as exc:
                st.warning(str(exc))
            except ValueError as exc:
                st.error(str(exc))
            except Exception:
                logger.exception("Failed to record attendance incident")
                st.error(
                    "Unable to save the incident right now. Please check the server logs and try again."
                )

    if db_degraded or metrics is None:
        st.info(
            "Rolling attendance analytics are paused while the database connection is degraded."
        )
        return

    fleet_unexcused_co = int(
        metrics.get("fleet_unexcused_callouts", metrics["fleet_callouts"])
    )
    fleet_excused_co = int(metrics.get("fleet_excused_callouts", 0))
    fleet_unexcused_td = int(
        metrics.get("fleet_unexcused_tardies", metrics["fleet_tardies"])
    )
    fleet_excused_td = int(metrics.get("fleet_excused_tardies", 0))
    fleet_eff_sched = int(
        metrics.get("fleet_effective_scheduled", metrics["fleet_scheduled"])
    )

    st.markdown(
        (
            "<div class='driver-kpi-ribbon'>"
            "<div class='driver-kpi-card'>"
            f"<div class='driver-kpi-label'>Fleet Call-Out Rate ({metrics['window_days']}d)</div>"
            f"<div class='driver-kpi-value' style='color:#fda4af;'>🚨 {metrics['fleet_co_pct']:.1f}%</div>"
            f"<div class='driver-kpi-sub'>{fleet_unexcused_co} Unexcused • {fleet_excused_co} Excused / {fleet_eff_sched} Eff. Scheduled ({metrics['fleet_scheduled']} Total)</div>"
            "</div>"
            "<div class='driver-kpi-card'>"
            f"<div class='driver-kpi-label'>Fleet Tardiness Rate ({metrics['window_days']}d)</div>"
            f"<div class='driver-kpi-value' style='color:#fcd34d;'>⏱️ {metrics['fleet_td_pct']:.1f}%</div>"
            f"<div class='driver-kpi-sub'>{fleet_unexcused_td} Unexcused • {fleet_excused_td} Excused / {metrics['fleet_worked']} Worked ({metrics['fleet_ontime_pct']:.1f}% On-Time)</div>"
            "</div>"
            "<div class='driver-kpi-card'>"
            f"<div class='driver-kpi-label'>Fleet Attendance Reliability</div>"
            f"<div class='driver-kpi-value' style='color:#6ee7b7;'>✅ {metrics['fleet_rel_pct']:.1f}%</div>"
            f"<div class='driver-kpi-sub'>{metrics['fleet_worked']} Worked • {fleet_excused_co} Excused Excluded</div>"
            "</div>"
            "<div class='driver-kpi-card'>"
            "<div class='driver-kpi-label'>☀️ AM vs 🌇 PM Incidents</div>"
            f"<div class='driver-kpi-value'>{metrics['morning_callouts']} CO / {metrics['morning_tardies']} TD (AM)</div>"
            f"<div class='driver-kpi-sub'>🌇 PM: {metrics['afternoon_callouts']} Call-Outs • {metrics['afternoon_tardies']} Tardies</div>"
            "</div>"
            "</div>"
        ),
        unsafe_allow_html=True,
    )

    st.caption(
        f"**Active Evaluation Window:** `{metrics['start_cutoff']}` through `{metrics['end_cutoff']}` "
        f"• Deduplicated across active, stacked, and archived schedule blocks."
    )

    driver_rows = list(metrics["driver_rows"])
    if sort_mode == "callout_pct_desc":
        driver_rows.sort(
            key=lambda r: (
                -float(r["Call-Out %"]),
                -int(r["Call-Outs"]),
                str(r["Driver"]),
            )
        )
    elif sort_mode == "tardy_pct_desc":
        driver_rows.sort(
            key=lambda r: (-float(r["Tardy %"]), -int(r["Tardies"]), str(r["Driver"]))
        )
    elif sort_mode == "tardies_desc":
        driver_rows.sort(
            key=lambda r: (-int(r["Tardies"]), -float(r["Tardy %"]), str(r["Driver"]))
        )
    elif sort_mode == "callouts_desc":
        driver_rows.sort(
            key=lambda r: (
                -int(r["Call-Outs"]),
                -float(r["Call-Out %"]),
                str(r["Driver"]),
            )
        )
    else:
        driver_rows.sort(key=lambda r: str(r["Driver"]))

    st.markdown(
        f"#### 👤 Individual Driver Call-Out & Tardiness Breakdown (Last {metrics['window_days']} Days)"
    )
    driver_df = pd.DataFrame(driver_rows)
    st.dataframe(
        _style_driver_callout_dataframe(driver_df),
        width="stretch",
        hide_index=True,
        height=680,
    )

    drivers_with_incidents = [
        r for r in driver_rows if int(r["Call-Outs"]) > 0 or int(r["Tardies"]) > 0
    ]
    if drivers_with_incidents:
        st.markdown("##### 📈 Individual Call-Out % & Tardy % Comparison")
        chart_df = pd.DataFrame(
            [
                {
                    "Driver": r["Driver"],
                    "Call-Out %": float(r["Call-Out %"]),
                    "Tardy %": float(r["Tardy %"]),
                }
                for r in drivers_with_incidents
            ]
        ).set_index("Driver")
        st.bar_chart(chart_df[["Call-Out %", "Tardy %"]], height=260)

    st.markdown("#### 🗂️ Recorded Call-Out & Tardiness Incident Log")
    combined_events = list(metrics["combined_events"])
    reclass_events = _merge_reclassifiable_events(
        combined_events, qlog_co_events, qlog_td_events
    )
    if not combined_events:
        st.info(
            f"No call-outs or tardies recorded during `{metrics['start_cutoff']}` – `{metrics['end_cutoff']}`."
        )
    else:
        event_df = pd.DataFrame(
            [
                {
                    "Date": ev["calendar_date"],
                    "Day": ev["day_label"],
                    "Type": (
                        "⏱️ Tardy" if ev["incident_type"] == "Tardy" else "🚨 Call-Out"
                    ),
                    "Driver": ev["driver"],
                    "Shift": ev["shift_key"],
                    "Vehicle": f"Van {ev['vehicle']}",
                    "Status": (
                        "Excused" if bool(ev.get("is_excused", False)) else "Unexcused"
                    ),
                    "Category": _format_incident_category(
                        ev.get("incident_category"),
                        is_excused=bool(ev.get("is_excused", False)),
                        is_tardy=ev["incident_type"] == "Tardy",
                    ),
                    "Schedule Impact": ev["SlotAction"],
                    "Note / Timestamp": ev["notes"] or "—",
                }
                for ev in combined_events
            ]
        )
        st.dataframe(event_df, width="stretch", hide_index=True)

    if reclass_events:
        with st.container(border=True):
            st.markdown("##### 🔄 1-Click Excused / Unexcused Reclassification")
            rc_c1, rc_c2, rc_c3 = st.columns([2.1, 1.2, 0.9])
            with rc_c1:
                reclass_idx = st.selectbox(
                    "Select Incident to Reclassify:",
                    options=list(range(len(reclass_events))),
                    format_func=lambda idx: (
                        f"[{'⏱️ TARDY' if reclass_events[idx]['incident_type'] == 'Tardy' else '🚨 CALL-OUT'} • "
                        f"{'EXCUSED' if bool(reclass_events[idx].get('is_excused', False)) else 'UNEXCUSED'}] "
                        f"{reclass_events[idx]['calendar_date']} ({reclass_events[idx]['day_label']}) — "
                        f"{reclass_events[idx]['driver']} • {reclass_events[idx]['shift_key']} • Van {reclass_events[idx]['vehicle']}"
                    ),
                    key="callout_stats_reclassify_select",
                )
            reclass_ev = reclass_events[reclass_idx]
            reclass_is_tardy = reclass_ev["incident_type"] == "Tardy"
            reclass_cur_excused = bool(reclass_ev.get("is_excused", False))

            chosen_exc_cat_code = "excused_other"
            with rc_c2:
                if (not reclass_is_tardy) and (not reclass_cur_excused):
                    exc_cat_labels = list(_EXCUSED_CALLOUT_CATEGORY_OPTIONS.keys())
                    sel_exc_lbl = str(
                        st.selectbox(
                            "Excused Category:",
                            options=exc_cat_labels,
                            key="callout_stats_reclassify_cat",
                        )
                        or exc_cat_labels[0]
                    )
                    chosen_exc_cat_code = _EXCUSED_CALLOUT_CATEGORY_OPTIONS.get(
                        sel_exc_lbl, "excused_other"
                    )
                else:
                    st.caption(
                        f"Current: **{_format_incident_category(reclass_ev.get('incident_category'), is_excused=reclass_cur_excused, is_tardy=reclass_is_tardy)}**"
                    )

            with rc_c3:
                st.write("")
                toggle_label = (
                    "⚠️ Mark Unexcused" if reclass_cur_excused else "✅ Mark Excused"
                )
                if st.button(
                    toggle_label,
                    width="stretch",
                    disabled=db_degraded,
                    key="btn_reclassify_excused_toggle",
                ):
                    target_excused = not reclass_cur_excused
                    try:
                        if reclass_is_tardy:
                            target_td_cat = (
                                EXCUSED_TARDY_CATEGORY
                                if target_excused
                                else UNEXCUSED_TARDY_CATEGORY
                            )
                            run_async(
                                update_tardiness_excused(
                                    reclass_ev.get("id"),
                                    is_excused=target_excused,
                                    incident_category=target_td_cat,
                                    calendar_date_iso=str(reclass_ev["calendar_date"]),
                                    driver_name=str(reclass_ev["driver"]),
                                    vehicle_id=str(reclass_ev["vehicle"]),
                                    shift_key=str(reclass_ev["shift_key"]),
                                    expected_is_excused=reclass_cur_excused,
                                    auth_context=auth_ctx,
                                )
                            )
                        else:
                            target_co_cat = (
                                chosen_exc_cat_code
                                if target_excused
                                else UNEXCUSED_CALLOUT_CATEGORY
                            )
                            run_async(
                                _execute_update_call_out_excused(
                                    reclass_ev.get("id"),
                                    is_excused=target_excused,
                                    incident_category=target_co_cat,
                                    calendar_date=str(reclass_ev["calendar_date"]),
                                    driver_name=str(reclass_ev["driver"]),
                                    vehicle_id=str(reclass_ev["vehicle"]),
                                    shift=str(reclass_ev["shift_key"]),
                                    day_idx=int(reclass_ev.get("day_idx", 0)),
                                    day_label=str(reclass_ev.get("day_label", "")),
                                    week_of=str(reclass_ev.get("week_of", "")),
                                    vacated_to_open=(
                                        "vacated"
                                        in str(reclass_ev.get("SlotAction", "")).lower()
                                    ),
                                    expected_is_excused=reclass_cur_excused,
                                    auth_context=auth_ctx,
                                )
                            )
                            _refresh_session_cache_from_db(auth_context=auth_ctx)
                        st.success(
                            f"Updated **{reclass_ev['driver']}** ({reclass_ev['calendar_date']}) to "
                            f"**{'Excused' if target_excused else 'Unexcused'}**."
                        )
                        st.rerun()
                    except AuthorizationError:
                        st.error(
                            "Manager access required to reclassify attendance incidents."
                        )
                    except AttendanceConflictError as exc:
                        _refresh_session_cache_from_db(auth_context=auth_ctx)
                        st.warning(str(exc))
                    except Exception:
                        logger.exception(
                            "Failed to reclassify attendance incident for %s on %s",
                            reclass_ev.get("driver"),
                            reclass_ev.get("calendar_date"),
                        )
                        st.error(
                            "Unable to update incident classification right now. Please try again."
                        )

    if combined_events:
        with st.expander(
            "🛠️ Remove a Tardiness Record or Revert a Call-Out", expanded=False
        ):
            rev_c1, rev_c2, rev_c3 = st.columns([2.1, 1.1, 0.9])
            with rev_c1:
                sel_ev_idx = st.selectbox(
                    "Select Incident to Remove / Revert:",
                    options=list(range(len(combined_events))),
                    format_func=lambda idx: (
                        f"[{'⏱️ TARDY' if combined_events[idx]['incident_type'] == 'Tardy' else '🚨 CALL-OUT'}] "
                        f"{combined_events[idx]['calendar_date']} ({combined_events[idx]['day_label']}) — "
                        f"{combined_events[idx]['driver']} • {combined_events[idx]['shift_key']} • Van {combined_events[idx]['vehicle']} "
                        f"({combined_events[idx]['notes'] or 'No notes'})"
                    ),
                    key="callout_stats_revert_select",
                )
            chosen_ev = combined_events[sel_ev_idx]
            is_tardy_ev = chosen_ev["incident_type"] == "Tardy"

            with rev_c2:
                restore_to_grid = st.checkbox(
                    "Restore Driver onto Vehicle Slot",
                    value=(not is_tardy_ev),
                    disabled=is_tardy_ev,
                    help="Applies only to Call-Outs. Places the driver back onto their vehicle slot on the schedule grid.",
                    key=_incident_restore_checkbox_key(chosen_ev),
                )
            with rev_c3:
                st.write("")
                if st.button(
                    "↩️ Remove Incident",
                    width="stretch",
                    disabled=db_degraded,
                    key="btn_revert_callout_record",
                ):
                    try:
                        if is_tardy_ev:
                            run_async(
                                _db_delete_tardiness_record(
                                    calendar_date_iso=chosen_ev["calendar_date"],
                                    driver_name=chosen_ev["driver"],
                                    vehicle_id=str(chosen_ev["vehicle"]),
                                    shift_key=str(chosen_ev["shift_key"]),
                                    auth_context=auth_ctx,
                                )
                            )
                            st.success(
                                f"Removed tardiness record for **{chosen_ev['driver']}** on **{chosen_ev['calendar_date']}**!"
                            )
                        else:
                            run_async(
                                _execute_clear_call_out_record(
                                    calendar_date=chosen_ev["calendar_date"],
                                    driver_name=chosen_ev["driver"],
                                    day_idx=int(chosen_ev["day_idx"]),
                                    vehicle_id=str(chosen_ev["vehicle"]),
                                    shift_key=str(chosen_ev["shift_key"]),
                                    block_week_of=str(chosen_ev["week_of"]),
                                    restore_driver_to_slot=bool(restore_to_grid),
                                    auth_context=auth_ctx,
                                )
                            )
                            _refresh_session_cache_from_db(auth_context=auth_ctx)
                            st.success(
                                f"Reverted call-out for **{chosen_ev['driver']}** on **{chosen_ev['calendar_date']}**!"
                            )
                        st.rerun()
                    except AuthorizationError:
                        st.error(
                            "Manager access required to remove or revert incidents."
                        )
                    except Exception:
                        logger.exception(
                            "Failed to remove or revert attendance incident"
                        )
                        st.error(
                            "Unable to remove or revert the incident right now. Please check the server logs and try again."
                        )
