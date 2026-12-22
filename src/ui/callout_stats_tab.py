"""Tier 3 UI View: Manager Call-Out, Tardiness & Fleet Reliability Analytics Tab."""

from __future__ import annotations

import logging
from typing import Any

import pandas as pd
import streamlit as st
from pandas.io.formats.style import Styler
from sqlalchemy.exc import SQLAlchemyError

from src.attendance_service import (
    _collect_all_schedule_blocks_for_analytics,
    _compute_rolling_callout_metrics,
    _db_delete_tardiness_record,
    _db_record_tardiness,
    _find_driver_shift_on_date,
    _get_driver_scheduled_dates_list,
    find_default_shift_index_for_date,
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
    _execute_clear_call_out_record,
    _execute_mark_slot_called_out,
)

logger = logging.getLogger(__name__)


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
    st.markdown("### 📊 Driver Call-Out, Tardiness & Fleet Reliability Analytics")
    st.caption(
        "Manager-only console to log and track **Call-Outs** and **Tardiness** over a rolling **60-day window**. "
        "Call-outs update the live schedule board as usual, while tardiness is saved strictly as an internal manager statistic."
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

    with st.container(border=True):
        st.markdown("#### 📝 Record Driver Tardiness or Call-Out")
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

        driver_sched_list = _get_driver_scheduled_dates_list(
            sel_driver, all_blocks, window_days=90, auth_context=auth_ctx
        )
        resolved_shift_info: dict[str, Any] | None = None
        hub_today = get_hub_today()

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
                disabled=db_degraded or is_unmatched_callout,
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
                            auth_context=auth_ctx,
                        )
                    )
                    if vacate_bool and resolved_shift_info.get("is_live"):
                        published_blocks = _get_published_schedule_blocks()
                        _notify_eligible_drivers_of_open_shift(
                            resolved_shift_info["block_res"],
                            day_idx=c_day_idx,
                            vehicle_id=chosen_van,
                            raw_shift=c_shf_key,
                            reason_context=f"Call-Out Coverage Needed ({sel_driver} called out)",
                            blocks_list=published_blocks,
                            auth_context=auth_ctx,
                            active_roster=list(st.session_state.get("drivers") or []),
                        )
                    _refresh_session_cache_from_db(auth_context=auth_ctx)
                    st.success(
                        f"Recorded **Call-Out** for **{sel_driver}** on **{co_rec.calendarDate}** "
                        f"({c_shf_key}, Van {chosen_van}) — Note: *{co_rec.notes or '—'}*"
                    )
                    st.rerun()
            except AuthorizationError:
                st.error("Manager access required to record attendance incidents.")
            except Exception:
                logger.exception("Failed to record attendance incident")
                st.error(
                    "Unable to save the incident right now. Please check the server logs and try again."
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

    if db_degraded:
        st.info(
            "Rolling attendance analytics are paused while the database connection is degraded."
        )
        return

    try:
        metrics = _compute_rolling_callout_metrics(
            window_days=int(window_days),
            include_future_cycle_days=bool(include_future),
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

    st.markdown(
        (
            "<div class='driver-kpi-ribbon'>"
            "<div class='driver-kpi-card'>"
            f"<div class='driver-kpi-label'>Fleet Call-Out Rate ({metrics['window_days']}d)</div>"
            f"<div class='driver-kpi-value' style='color:#fda4af;'>🚨 {metrics['fleet_co_pct']:.1f}%</div>"
            f"<div class='driver-kpi-sub'>{metrics['fleet_callouts']} Call-Outs / {metrics['fleet_scheduled']} Scheduled Shifts</div>"
            "</div>"
            "<div class='driver-kpi-card'>"
            f"<div class='driver-kpi-label'>Fleet Tardiness Rate ({metrics['window_days']}d)</div>"
            f"<div class='driver-kpi-value' style='color:#fcd34d;'>⏱️ {metrics['fleet_td_pct']:.1f}%</div>"
            f"<div class='driver-kpi-sub'>{metrics['fleet_tardies']} Tardies / {metrics['fleet_worked']} Worked Shifts ({metrics['fleet_ontime_pct']:.1f}% On-Time)</div>"
            "</div>"
            "<div class='driver-kpi-card'>"
            f"<div class='driver-kpi-label'>Fleet Attendance Reliability</div>"
            f"<div class='driver-kpi-value' style='color:#6ee7b7;'>✅ {metrics['fleet_rel_pct']:.1f}%</div>"
            f"<div class='driver-kpi-sub'>{metrics['fleet_worked']} Shifts Completed Without Call-Out</div>"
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
    combined_events = metrics["combined_events"]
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
                    "Type": "⏱️ Tardy"
                    if ev["incident_type"] == "Tardy"
                    else "🚨 Call-Out",
                    "Driver": ev["driver"],
                    "Shift": ev["shift_key"],
                    "Vehicle": f"Van {ev['vehicle']}",
                    "Schedule Impact": ev["SlotAction"],
                    "Note / Timestamp": ev["notes"] or "—",
                }
                for ev in combined_events
            ]
        )
        st.dataframe(event_df, width="stretch", hide_index=True)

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
