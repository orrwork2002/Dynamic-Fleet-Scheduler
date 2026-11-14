from __future__ import annotations
import html
from typing import Any, Dict, List, Optional, Tuple
import pandas as pd
from pandas.io.formats.style import Styler
import streamlit as st
from src.models import (
    MAX_CONSECUTIVE_DAYS_LIMIT,
    SHIFT_TIME_WINDOWS,
    ScheduleResult,
    _get_co_driver_on_slot,
    _get_vehicle_crew_size,
    _is_driver_two_person_qualified,
    _parse_shift_and_seat,
)
from src.calendar_export import _build_google_calendar_event_Links, _generate_driver_ics_calendar
from src.guardrails import _evaluate_driver_consecutive_streak
from src.history_store import run_async
from src.schedule_manager import _get_published_schedule_blocks
from src.swap_routes import CallOutRecordResponse, _execute_list_call_out_records


def _get_driver_callouts_by_date(driver_name: str) -> Dict[str, CallOutRecordResponse]:
    """Loads persisted call-out records for `driver_name` keyed by `YYYY-MM-DD` date string."""
    try:
        db_callouts: List[CallOutRecordResponse] = run_async(_execute_list_call_out_records())
        return {
            c.calendarDate[:10]: c
            for c in db_callouts
            if c.driver.strip().lower() == driver_name.strip().lower()
        }
    except Exception:
        return {}


def _build_individual_dataframe(
    result: ScheduleResult,
    driver_name: str,
    week_offset: int = 0,
    block_tag: str = "",
    driver_callouts_by_date: Optional[Dict[str, CallOutRecordResponse]] = None,
) -> pd.DataFrame:
    """Builds the 14-day schedule table for a single selected driver with semantic badges."""
    prof = next((d for d in result.driver_profiles if d.name == driver_name), result.driver_profiles[0])
    freeze_cutoff = max(0, int(result.config.freeze_before_day_idx))
    callouts_map = (
        driver_callouts_by_date
        if driver_callouts_by_date is not None
        else _get_driver_callouts_by_date(driver_name)
    )
    rows = []
    for day_idx, week_num, day_label, iso_date in result.cycle_dates.day_labels:
        shift_win, veh = result.driver_lookup.get((driver_name, day_idx), ("OFF", "—"))
        weekday_avail = (day_idx % 7) in prof.available_weekdays and (
            day_idx not in prof.unavailable_days
        )
        is_locked = day_idx < freeze_cutoff

        co_rec = callouts_map.get(iso_date[:10])
        is_called_out = (co_rec is not None) or shift_win.upper().startswith("CALLED OUT")
        is_working = (shift_win != "OFF") and not is_called_out

        if is_called_out:
            co_shf = (
                co_rec.shift
                if co_rec is not None
                else shift_win.replace("CALLED OUT (", "").rstrip(")")
            )
            co_veh = co_rec.vehicle if co_rec is not None else veh
            status_str = "🚨 CALLED OUT (Scheduled)"
            shift_str = f"🚨 {co_shf} (Called Out)"
            veh_str = f"🚐 Van {co_veh} (Called Out)"
        elif is_working:
            co_driver = _get_co_driver_on_slot(result, driver_name, day_idx)
            status_str = "🟢 ON SHIFT (Locked)" if is_locked else "🟢 ON SHIFT"
            shift_str = "☀️ Morning" if shift_win == "Morning" else f"🌇 {shift_win}"
            veh_str = (
                f"🚐 Van {veh} • Partner: {co_driver}"
                if co_driver
                else f"🚐 Van {veh}"
            )
        else:
            status_str = "⚪ Day Off" if weekday_avail else "🚫 Unavailable (Off)"
            shift_str = "—"
            veh_str = "—"

        row_dict: Dict[str, Any] = {}
        if block_tag:
            row_dict["Schedule Block"] = block_tag
        row_dict.update(
            {
                "Week": f"Week {week_num + week_offset}",
                "Day": f"🔒 {day_label}" if is_locked else day_label,
                "Calendar Date": iso_date,
                "Status": status_str,
                "Shift Window": shift_str,
                "Assigned Vehicle": veh_str,
                "Availability": "✅ Available" if weekday_avail else "🚫 Unavailable",
            }
        )
        rows.append(row_dict)
    return pd.DataFrame(rows)


def _style_individual_dataframe(df: pd.DataFrame) -> Styler:
    """Highlights scheduled workdays in vivid emerald/blue, call-outs in crimson, and dims off/unavailable rows."""

    def _style_row(row: pd.Series) -> List[str]:
        status_val = str(row.get("Status", ""))
        shift_val = str(row.get("Shift Window", ""))
        if "CALLED OUT" in status_val:
            return [
                "background-color: rgba(244, 63, 94, 0.26); color: #fda4af; font-weight: 800;"
                for _ in row
            ]
        if "ON SHIFT" in status_val:
            if "Morning" in shift_val:
                return [
                    "background-color: rgba(14, 165, 233, 0.20); color: #f8fafc; font-weight: 700;"
                    for _ in row
                ]
            return [
                "background-color: rgba(245, 158, 11, 0.20); color: #f8fafc; font-weight: 700;"
                for _ in row
            ]
        if "Unavailable" in status_val:
            return [
                "background-color: rgba(15, 23, 42, 0.35); color: #475569;"
                for _ in row
            ]
        return [
            "background-color: rgba(15, 23, 42, 0.55); color: #64748b;"
            for _ in row
        ]

    return df.style.apply(_style_row, axis=1)


def _render_driver_calendar_weeks_html(
    result: ScheduleResult,
    driver_name: str,
    week_offset: int = 0,
    block_prefix: str = "",
    driver_callouts_by_date: Optional[Dict[str, CallOutRecordResponse]] = None,
) -> Tuple[int, int, Dict[str, int]]:
    """Renders the 7-column visual calendar cards for a 2-week `ScheduleResult` and returns `(w1_shifts, w2_shifts, vans_count)`."""
    prof = next((d for d in result.driver_profiles if d.name == driver_name), result.driver_profiles[0])
    freeze_cutoff = max(0, int(result.config.freeze_before_day_idx))
    callouts_map = (
        driver_callouts_by_date
        if driver_callouts_by_date is not None
        else _get_driver_callouts_by_date(driver_name)
    )

    w1_shifts = 0
    w2_shifts = 0
    assigned_vans: Dict[str, int] = {}
    for day_idx, week_num, _, iso_date in result.cycle_dates.day_labels:
        shf, veh = result.driver_lookup.get((driver_name, day_idx), ("OFF", "—"))
        co_rec = callouts_map.get(iso_date[:10])
        if shf != "OFF" or co_rec is not None:
            if week_num == 1:
                w1_shifts += 1
            else:
                w2_shifts += 1
            eff_veh = co_rec.vehicle if co_rec is not None else veh
            if eff_veh and eff_veh != "—":
                assigned_vans[eff_veh] = assigned_vans.get(eff_veh, 0) + 1

    for wk_num in (1, 2):
        wk_days = [d for d in result.cycle_dates.day_labels if d[1] == wk_num]
        if not wk_days:
            continue
        wk_start_iso = wk_days[0][3]
        wk_end_iso = wk_days[-1][3]
        wk_count = w1_shifts if wk_num == 1 else w2_shifts
        disp_wk = wk_num + week_offset
        prefix_str = f"{block_prefix} • " if block_prefix else ""

        st.markdown(
            f"<div class='cal-week-title'>📅 {html.escape(prefix_str)}Week {disp_wk} ({wk_start_iso} – {wk_end_iso}) "
            f"• <span style='color:#38bdf8;'>{wk_count} Shifts Scheduled</span></div>",
            unsafe_allow_html=True,
        )

        cards_html: List[str] = []
        for day_idx, _, day_label, iso_date in wk_days:
            shift_win, veh = result.driver_lookup.get((driver_name, day_idx), ("OFF", "—"))
            weekday_avail = (day_idx % 7) in prof.available_weekdays and (
                day_idx not in prof.unavailable_days
            )
            is_locked = day_idx < freeze_cutoff
            lock_badge = "🔒 " if is_locked else ""

            co_rec = callouts_map.get(iso_date[:10])
            is_called_out = (co_rec is not None) or shift_win.upper().startswith("CALLED OUT")

            if is_called_out:
                co_shf = (
                    co_rec.shift
                    if co_rec is not None
                    else shift_win.replace("CALLED OUT (", "").rstrip(")")
                )
                co_veh = co_rec.vehicle if co_rec is not None else veh
                card_cls = "cal-card-unavail"
                bottom_html = (
                    "<div><span class='cal-shift-pill' style='background:rgba(244,63,94,0.28);color:#fda4af;border:1px solid #f43f5e;font-weight:800;'>🚨 CALLED OUT</span>"
                    f"<div class='cal-van-badge' style='font-size:0.84rem;color:#fda4af;'>Scheduled: {html.escape(str(co_shf))} • Van {html.escape(str(co_veh))}</div></div>"
                )
            elif shift_win != "OFF":
                co_driver = _get_co_driver_on_slot(result, driver_name, day_idx)
                card_cls = "cal-card-morning" if shift_win == "Morning" else "cal-card-afternoon"
                pill_cls = "pill-am" if shift_win == "Morning" else "pill-pm"
                shift_icon_s = "☀️ AM SHIFT" if shift_win == "Morning" else "🌇 PM SHIFT"
                van_badge_text = (
                    f"🚐 Van {html.escape(str(veh))} • Partner: {html.escape(co_driver)}"
                    if co_driver
                    else f"🚐 Van {html.escape(str(veh))}"
                )
                bottom_html = (
                    f"<div><span class='cal-shift-pill {pill_cls}'>{shift_icon_s}</span>"
                    f"<div class='cal-van-badge' style='font-size:0.86rem;flex-wrap:wrap;'>{van_badge_text}</div></div>"
                )
            elif weekday_avail:
                card_cls = "cal-card-off"
                bottom_html = (
                    "<div><span class='cal-shift-pill pill-off'>⚪ DAY OFF</span>"
                    "<div style='font-size:0.75rem;color:#64748b;margin-top:6px;'>Available for Pickup</div></div>"
                )
            else:
                card_cls = "cal-card-unavail"
                bottom_html = (
                    "<div><span class='cal-shift-pill pill-unavail'>🚫 UNAVAILABLE</span>"
                    "<div style='font-size:0.75rem;color:#64748b;margin-top:6px;'>Regular Off / PTO</div></div>"
                )

            cards_html.append(
                f"<div class='cal-day-card {card_cls}'>"
                f"<div class='cal-day-top'>"
                f"<span class='cal-day-name'>{lock_badge}{html.escape(day_label)}</span>"
                f"<span class='cal-day-iso'>{html.escape(iso_date[5:])}</span>"
                f"</div>"
                f"{bottom_html}"
                f"</div>"
            )

        st.markdown(
            f"<div class='cal-grid-7'>{''.join(cards_html)}</div>",
            unsafe_allow_html=True,
        )

    return w1_shifts, w2_shifts, assigned_vans


def _render_individual_driver_schedule_view(
    result: Optional[ScheduleResult] = None,
    driver_name: Optional[str] = None,
    show_manager_metrics: Optional[bool] = None,
    additional_blocks: Optional[List[Tuple[str, str, ScheduleResult, bool]]] = None,
    key_prefix: str = "indiv",
    published_blocks: Optional[List[Tuple[str, str, ScheduleResult, bool]]] = None,
) -> None:
    """
    Renders:
    1. A 4-Card KPI Summary Ribbon for the selected driver (supporting single 2-week block or stacked multi-block view).
    2. 2-Week Visual Calendar Grid(s) (7 columns: Sun–Sat) where scheduled days and call-outs pop out immediately.
    3. A toggleable color-coded table view underneath.
    """
    result = result if result is not None else st.session_state.schedule_result
    if show_manager_metrics is None:
        show_manager_metrics = bool(st.session_state.get("authenticated_manager_email"))
    blocks_arg = additional_blocks if additional_blocks is not None else published_blocks
    blocks_to_render: List[Tuple[str, str, ScheduleResult, bool]] = (
        blocks_arg
        if blocks_arg and len(blocks_arg) > 1
        else [(result.cycle_dates.week1_start.isoformat(), f"Cycle: {result.cycle_dates.window_summary}", result, True)]
    )
    if not driver_name:
        d_names = [d.name for d in sorted(result.driver_profiles, key=lambda x: x.name)]
        sel_col, _ = st.columns([1.2, 2.0])
        with sel_col:
            driver_name = st.selectbox(
                "👤 Select Driver to View Individual Schedule:",
                options=d_names,
                key=f"{key_prefix}_auto_driver_select",
            )

    prof = next((d for d in result.driver_profiles if d.name == driver_name), result.driver_profiles[0])
    callouts_map = _get_driver_callouts_by_date(driver_name)
    total_scheduled_all = 0
    total_target_all = 0
    combined_vans: Dict[str, int] = {}
    per_block_Sub: List[str] = []

    for b_idx, (_, _, b_res, _) in enumerate(blocks_to_render, start=1):
        b_prof = next((d for d in b_res.driver_profiles if d.name == driver_name), prof)
        b_worked = 0
        for day_idx, _, _, iso_date in b_res.cycle_dates.day_labels:
            shf, veh = b_res.driver_lookup.get((driver_name, day_idx), ("OFF", "—"))
            co_rec = callouts_map.get(iso_date[:10])
            if shf != "OFF" or co_rec is not None:
                b_worked += 1
                eff_veh = co_rec.vehicle if co_rec is not None else veh
                if eff_veh and eff_veh != "—":
                    combined_vans[eff_veh] = combined_vans.get(eff_veh, 0) + 1
        total_scheduled_all += b_worked
        total_target_all += int(b_prof.target_2wk)
        per_block_Sub.append(f"B{b_idx}: {b_worked}/{b_prof.target_2wk}")

    primary_van = (
        max(combined_vans.items(), key=lambda kv: kv[1])[0]
        if combined_vans
        else (prof.preferred_vehicles[0] if prof.preferred_vehicles else "—")
    )
    shift_icon = "☀️ Morning" if prof.shift_type == "Morning" else "🌇 Afternoon"
    delta_target = total_scheduled_all - total_target_all
    delta_label = "Exact Target Met" if delta_target == 0 else f"{delta_target:+d} vs Target"

    qual_tag_str = "👥 2-Person Qualified" if _is_driver_two_person_qualified(prof, result=result) else "👤 Solo Van Standard"
    extra_mgr_sub = (
        f"{qual_tag_str} • 30d: {prof.last_30_days_shifts} • Boost: {'⭐ Yes' if prof.priority_boost else 'No'}"
        if show_manager_metrics
        else f"{qual_tag_str} • Avail ({len(prof.available_weekdays)}d): {prof.available_weekdays_label}"
    )

    horizon_lbl = (
        f"Scheduled ({len(blocks_to_render) * 2}-Week Total)"
        if len(blocks_to_render) > 1
        else "2-Week Scheduled Shifts"
    )
    sub_breakdown = " • ".join(per_block_Sub) + f" ({delta_label})"

    max_streak, over_6_windows = _evaluate_driver_consecutive_streak(
        driver_name,
        blocks_to_render,
    )
    if max_streak > MAX_CONSECUTIVE_DAYS_LIMIT:
        streak_badge_val = f"🚨 {max_streak}d Streak (>6d Flag!)"
        streak_sub_val = f"Exceeds 6d cap ({over_6_windows[0][0]} to {over_6_windows[0][1]})"
    else:
        streak_badge_val = f"✅ Max Streak: {max_streak}d (≤6d OK)"
        streak_sub_val = (
            f"{'Consecutive Block' if prof.require_consecutive_days else 'Flexible Days'} • "
            f"Min Wknd Off: {prof.min_weekend_days_off}d/wk"
        )

    st.markdown(
        (
            "<div class='driver-kpi-ribbon'>"
            "<div class='driver-kpi-card'>"
            "<div class='driver-kpi-label'>Driver & Shift Window</div>"
            f"<div class='driver-kpi-value'>{html.escape(prof.name)} • {shift_icon}</div>"
            f"<div class='driver-kpi-sub'>{html.escape(extra_mgr_sub)}</div>"
            "</div>"
            "<div class='driver-kpi-card'>"
            f"<div class='driver-kpi-label'>{html.escape(horizon_lbl)}</div>"
            f"<div class='driver-kpi-value'>{total_scheduled_all} / {total_target_all} Shifts</div>"
            f"<div class='driver-kpi-sub'>{html.escape(sub_breakdown)}</div>"
            "</div>"
            "<div class='driver-kpi-card'>"
            "<div class='driver-kpi-label'>Primary Assigned Vehicle</div>"
            f"<div class='driver-kpi-value'>🚐 Van {html.escape(str(primary_van))}</div>"
            f"<div class='driver-kpi-sub'>Preferred: {html.escape(', '.join(prof.preferred_vehicles) or 'Any')}</div>"
            "</div>"
            "<div class='driver-kpi-card'>"
            "<div class='driver-kpi-label'>Consecutive Days Guardrail</div>"
            f"<div class='driver-kpi-value'>{html.escape(streak_badge_val)}</div>"
            f"<div class='driver-kpi-sub'>{html.escape(streak_sub_val)}</div>"
            "</div>"
            "</div>"
        ),
        unsafe_allow_html=True,
    )

    if max_streak > MAX_CONSECUTIVE_DAYS_LIMIT and over_6_windows:
        win_str = ", ".join(f"{w[0]} – {w[1]}" for w in over_6_windows)
        st.warning(
            f"⚠️ **>6 Consecutive Working Days Flag:** **{driver_name}** is currently scheduled for **{max_streak} consecutive days in a row** ({win_str}), which exceeds the 6-consecutive-day limit."
        )

    ics_content = _generate_driver_ics_calendar(blocks_to_render, driver_name)
    gcal_links = _build_google_calendar_event_Links(blocks_to_render, driver_name)
    cal_c1, cal_c2 = st.columns([1.25, 1.75])
    with cal_c1:
        first_wk_iso = blocks_to_render[0][2].cycle_dates.week1_start.isoformat()
        st.download_button(
            label=f"📅 Add {driver_name}'s Shifts to Calendar (.ics — Google / Apple / Outlook)",
            data=ics_content.encode("utf-8"),
            file_name=f"Seattle_Hub_{driver_name.replace(' ', '_')}_Shifts_{first_wk_iso}.ics",
            mime="text/calendar",
            use_container_width=True,
            key=f"{key_prefix}_btn_dl_ics_{driver_name}_{first_wk_iso}_{len(blocks_to_render)}",
        )
    with cal_c2:
        with st.expander(f"🔗 1-Click Add Individual Shifts to Google Calendar ({len(gcal_links)} Scheduled Shifts)", expanded=False):
            if not gcal_links:
                st.caption("No scheduled shifts in the selected window.")
            else:
                link_items = [
                    f"• **{item['day_label']} ({item['date']})** — {item['shift']} ({item['hours']}) • Van {item['vehicle']} 👉 [➕ Add to Google Calendar]({item['url']})"
                    for item in gcal_links
                ]
                st.markdown("\n".join(link_items))

    all_dfs: List[pd.DataFrame] = []
    for b_idx, (b_id, b_lbl, b_res, is_prim) in enumerate(blocks_to_render):
        wk_offset = b_idx * 2
        b_tag = f"Block {b_idx + 1} ({b_res.cycle_dates.window_summary})"
        if len(blocks_to_render) > 1:
            role_tag = "Primary Active Cycle" if is_prim else "Stacked Upcoming Cycle"
            cls_extra = "" if is_prim else "stacked"
            st.markdown(
                f"""
                <div class="block-banner-card {cls_extra}">
                    <div>
                        <div class="block-banner-title">📅 Block {b_idx + 1}: {html.escape(b_res.cycle_dates.window_summary)}</div>
                        <div class="block-banner-sub">{html.escape(b_lbl)} • Weeks {wk_offset + 1}–{wk_offset + 2}</div>
                    </div>
                    <span class="hub-pill {'hub-pill-cycle' if is_prim else 'hub-pill-multiblock'}">{role_tag}</span>
                </div>
                """,
                unsafe_allow_html=True,
            )

        _render_driver_calendar_weeks_html(
            b_res,
            driver_name,
            week_offset=wk_offset,
            block_prefix=f"Block {b_idx + 1}" if len(blocks_to_render) > 1 else "",
            driver_callouts_by_date=callouts_map,
        )
        all_dfs.append(
            _build_individual_dataframe(
                b_res,
                driver_name,
                week_offset=wk_offset,
                block_tag=b_tag if len(blocks_to_render) > 1 else "",
                driver_callouts_by_date=callouts_map,
            )
        )

    combined_indiv_df = pd.concat(all_dfs, ignore_index=True) if len(all_dfs) > 1 else all_dfs[0]
    with st.expander(f"📋 View Detailed {len(blocks_to_render) * 14}-Day Table View (Color-Coded)", expanded=False):
        st.dataframe(
            _style_individual_dataframe(combined_indiv_df),
            use_container_width=True,
            hide_index=True,
            height=530,
        )