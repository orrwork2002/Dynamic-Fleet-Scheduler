from __future__ import annotations
import asyncio
import copy
import datetime as dt
from datetime import timedelta
from typing import Optional
import pandas as pd
import streamlit as st
from src.email_service import _get_driver_email_map
from src.history_store import run_async
from src.models import (
    CycleDateConfig,
    DriverProfile,
    ScheduleResult,
    SystemConstraintParams,
    VehicleSpec,
    _get_vehicle_crew_size,
    _is_driver_two_person_qualified,
    _normalize_crew_size,
    _set_driver_qualified_attr,
    _set_vehicle_crew_size_attr,
)
from src.schedule_manager import (
    _activate_schedule_result_as_primary,
    _add_or_update_stacked_schedule_block,
    _get_published_schedule_blocks,
    _refresh_session_cache_from_db,
    _resolve_grounded_from_day_idx,
)
from src.serialization import _serialize_schedule_result
from src.solver import FleetScheduleSolver
from src.state_persistence import (
    _persist_and_sync_state,
    _save_draft_bundle_to_db,
    _save_email_settings_and_log_to_db,
)
from src.ui.components import (
    _render_driver_roster_add_remove_email_manager,
    _render_published_blocks_manager_card,
)

def _render_control_panel_tab(
    res: Optional[ScheduleResult] = None,
    cd: Optional[CycleDateConfig] = None,
    anchor_ref: bool = False,
) -> None:
    res = res if res is not None else st.session_state.schedule_result
    cd = cd if cd is not None else st.session_state.cycle_dates
    anchor_ref = bool(st.session_state.get("sidebar_anchor_ref", anchor_ref))
    st.info(
        "💡 **Interactive Control Panel:** Manage the **Primary Active Schedule** here, or switch to the **🧪 Draft Schedule Sandbox** tab to create and fine-tune a new 2-week block privately before publishing or stacking it on top of the current schedule!"
    )
    _render_published_blocks_manager_card(key_suffix="cp_tab")

    c_left, c_right = st.columns([1.15, 1.0])

    with c_left:
        st.subheader("1. Active Fleet & Shift Capacity Engine (Editable)")
        cp_fleet_rows = [
            {
                "Vehicle ID": v.vehicle_id,
                "Status": v.status,
                "Crew Size (1 or 2)": _get_vehicle_crew_size(v, result=res),
                "Shifts/Day": int(v.shifts_per_day),
                "Grounded From": (
                    f"Day {v.grounded_from_day_idx} ({cd.day_labels[v.grounded_from_day_idx][2]})"
                    if (not v.is_active and v.grounded_from_day_idx is not None and v.grounded_from_day_idx < len(cd.day_labels))
                    else ("All Cycle" if not v.is_active else "—")
                ),
                "2-Week Demand (Auto)": v.two_week_shift_demand,
            }
            for v in st.session_state.fleet
        ]
        edited_cp_fleet = st.data_editor(
            pd.DataFrame(cp_fleet_rows),
            use_container_width=True,
            hide_index=True,
            disabled=["Vehicle ID", "Grounded From", "2-Week Demand (Auto)"],
            column_config={
                "Status": st.column_config.SelectboxColumn(
                    "Status", options=["Active", "Grounded"], required=True
                ),
                "Crew Size (1 or 2)": st.column_config.SelectboxColumn(
                    "Crew Size (1 or 2)",
                    options=[1, 2],
                    required=True,
                    help="Set to 2 for a 2-person vehicle crew (doubles 2-Week Demand from 28 to 56 driver-shifts).",
                ),
                "Shifts/Day": st.column_config.NumberColumn(
                    "Shifts/Day", min_value=1, max_value=4, step=1
                ),
            },
            key="cp_fleet_editor",
        )

    with c_right:
        st.subheader("3. Modular Cycle Date Engine (Editable)")
        new_start_date = st.date_input(
            "Week 1 Start Date (Sunday):",
            value=st.session_state.cycle_dates.week1_start,
            key="cp_start_date_picker",
        )
        preview_cd = CycleDateConfig(week1_start=new_start_date)
        st.caption(
            f"**Week 1:** `{preview_cd.week1_start.isoformat()}` to `{preview_cd.week1_end.isoformat()}` | "
            f"**Week 2:** `{preview_cd.week2_start.isoformat()}` to `{preview_cd.week2_end.isoformat()}` (14 Days)"
        )

        st.subheader("2. System Constraint Parameters (Editable)")
        sp_cur: SystemConstraintParams = st.session_state.system_params
        sp_col1, sp_col2, sp_col3 = st.columns(3)
        with sp_col1:
            new_high_avail = st.number_input(
                "High Avail Threshold (Days)",
                min_value=1,
                max_value=7,
                value=int(sp_cur.high_availability_threshold_days),
            )
        with sp_col2:
            new_fair_share = st.number_input(
                "Fair Share Avg Target",
                min_value=1,
                max_value=14,
                value=int(sp_cur.fair_share_target_avg),
            )
        with sp_col3:
            new_max_daily = st.number_input(
                "Max Shifts/Driver/Day",
                min_value=1,
                max_value=2,
                value=int(sp_cur.max_shifts_per_driver_day),
            )

    st.subheader("4. Driver Roster, Email Directory & Priority Shift Allocator (Editable)")
    _render_driver_roster_add_remove_email_manager(key_suffix="cp_tab")
    am_drivers = [d for d in st.session_state.drivers if d.shift_type == "Morning"]
    pm_drivers = [d for d in st.session_state.drivers if d.shift_type == "Afternoon"]
    cp_driver_rows = []
    for prof in am_drivers + pm_drivers:
        w1 = sum(
            1
            for t in range(0, 7)
            if res.driver_lookup.get((prof.name, t), ("OFF", "—"))[0] != "OFF"
        )
        w2 = sum(
            1
            for t in range(7, 14)
            if res.driver_lookup.get((prof.name, t), ("OFF", "—"))[0] != "OFF"
        )
        tot_act = w1 + w2
        var = tot_act - prof.target_2wk
        cp_driver_rows.append(
            {
                "Driver Name": prof.name,
                "Email Address": _get_driver_email_map().get(prof.name, ""),
                "Shift Type": prof.shift_type,
                "Status": prof.status,
                "2-Person Qualified 👥": _is_driver_two_person_qualified(prof, result=res),
                "Priority Boost ⭐": bool(prof.priority_boost),
                "Last 30d Shifts": int(prof.last_30_days_shifts),
                "Avail Days/Wk": len(prof.available_weekdays),
                "Available Weekdays": prof.available_weekdays_label,
                "Min Wkly": int(prof.min_wkly),
                "Max Wkly": int(prof.max_wkly),
                "2-Wk Target": int(prof.target_2wk),
                "W1 Target": int(prof.target_w1),
                "W2 Target": int(prof.target_w2),
                "W1 Actual": w1,
                "W2 Actual": w2,
                "Total Actual": tot_act,
                "Variance": var,
                "Allocation Status": "✅ Priority Met" if var == 0 else f"⚠️ Variance ({var:+d})",
            }
        )

    edited_cp_drivers = st.data_editor(
        pd.DataFrame(cp_driver_rows),
        use_container_width=True,
        hide_index=True,
        height=640,
        disabled=[
            "Driver Name",
            "Avail Days/Wk",
            "Available Weekdays",
            "W1 Actual",
            "W2 Actual",
            "Total Actual",
            "Variance",
            "Allocation Status",
        ],
        column_config={
            "Shift Type": st.column_config.SelectboxColumn(
                "Shift Type", options=["Morning", "Afternoon"], required=True
            ),
            "Status": st.column_config.SelectboxColumn(
                "Status", options=["Active", "Inactive"], required=True
            ),
            "2-Person Qualified 👥": st.column_config.CheckboxColumn(
                "2-Person Qualified 👥",
                default=False,
                help="Enable if this driver is qualified to operate or swap into a 2-person crew vehicle.",
            ),
            "Priority Boost ⭐": st.column_config.CheckboxColumn("Priority Boost ⭐"),
            "Last 30d Shifts": st.column_config.NumberColumn(
                "Last 30d Shifts", min_value=0, max_value=31, step=1
            ),
        },
        key="cp_drivers_editor",
    )

    btn_cp1, btn_cp2, btn_cp3, btn_cp4 = st.columns(4)
    with btn_cp1:
        save_cp_only = st.button(
            "💾 Save Control Panel Changes",
            use_container_width=True,
        )
    with btn_cp2:
        save_cp_and_solve = st.button(
            "⚡ Save & Re-Solve Primary Schedule",
            type="primary",
            use_container_width=True,
        )
    with btn_cp3:
        solve_cp_and_stack = st.button(
            "➕ Solve & Stack on Top of Current Schedule",
            type="primary",
            use_container_width=True,
        )
    with btn_cp4:
        solve_cp_to_draft = st.button(
            "🧪 Solve into Draft Sandbox (Private)",
            use_container_width=True,
        )

    if save_cp_only or save_cp_and_solve or solve_cp_and_stack or solve_cp_to_draft:
        old_fleet_map = {v.vehicle_id: v for v in st.session_state.fleet}
        cur_freeze_cutoff = int(st.session_state.config.freeze_before_day_idx)
        new_fleet = []
        for _, r in edited_cp_fleet.iterrows():
            vid = str(r["Vehicle ID"])
            new_st = str(r["Status"])
            c_sz = _normalize_crew_size(r.get("Crew Size (1 or 2)", 1))
            old_v = old_fleet_map[vid]
            g_from = _resolve_grounded_from_day_idx(
                new_st, old_v, cur_freeze_cutoff, st.session_state.schedule_result
            )
            new_fleet.append(
                _set_vehicle_crew_size_attr(
                    VehicleSpec(
                        vehicle_id=vid,
                        status=new_st,
                        shifts_per_day=int(r["Shifts/Day"]),
                        grounded_from_day_idx=g_from,
                    ),
                    c_sz,
                )
            )
        new_cycle_dates = CycleDateConfig(week1_start=new_start_date)
        new_sys_params = SystemConstraintParams(
            max_shifts_per_driver_day=int(new_max_daily),
            high_availability_threshold_days=int(new_high_avail),
            fair_share_target_avg=int(new_fair_share),
        )
        old_map = {d.name: d for d in st.session_state.drivers}
        updated_cp_emails = _get_driver_email_map()
        new_drivers = []
        for _, r in edited_cp_drivers.iterrows():
            name = str(r["Driver Name"])
            if "Email Address" in r and str(r["Email Address"]).strip():
                updated_cp_emails[name] = str(r["Email Address"]).strip()
        st.session_state["custom_driver_emails"] = updated_cp_emails
        run_async(_save_email_settings_and_log_to_db(custom_emails=updated_cp_emails))
        for _, r in edited_cp_drivers.iterrows():
            name = str(r["Driver Name"])
            old_d = old_map[name]
            new_drivers.append(
                _set_driver_qualified_attr(
                    DriverProfile(
                        name=name,
                        shift_type=str(r["Shift Type"]),
                        status=str(r["Status"]),
                        avail_days_per_wk=len(old_d.available_weekdays),
                        min_wkly=int(r["Min Wkly"]),
                        max_wkly=int(r["Max Wkly"]),
                        target_2wk=int(r["2-Wk Target"]),
                        target_w1=int(r["W1 Target"]),
                        target_w2=int(r["W2 Target"]),
                        preferred_vehicles=old_d.preferred_vehicles,
                        available_weekdays=old_d.available_weekdays,
                        unavailable_days=old_d.unavailable_days,
                        require_consecutive_days=old_d.require_consecutive_days,
                        min_weekend_days_off=old_d.min_weekend_days_off,
                        max_consecutive_days=old_d.max_consecutive_days,
                        priority_boost=bool(r["Priority Boost ⭐"]),
                        previous_cycle_shifts=old_d.previous_cycle_shifts,
                        last_30_days_shifts=int(r["Last 30d Shifts"]),
                        custom_notes=old_d.custom_notes,
                    ),
                    bool(r.get("2-Person Qualified 👥", False)),
                )
            )
        st.session_state["vehicle_crew_sizes"] = {
            v.vehicle_id: _get_vehicle_crew_size(v) for v in new_fleet
        }
        st.session_state["driver_two_person_qualified"] = {
            d.name: _is_driver_two_person_qualified(d) for d in new_drivers
        }
        run_async(
            _save_email_settings_and_log_to_db(
                custom_emails=updated_cp_emails,
                vehicle_crew_sizes=st.session_state["vehicle_crew_sizes"],
                driver_two_person_qualified=st.session_state["driver_two_person_qualified"],
            )
        )

        if solve_cp_and_stack:
            published_now = _get_published_schedule_blocks()
            existing_starts = {b[2].cycle_dates.week1_start for b in published_now}
            latest_start = max(existing_starts) if existing_starts else st.session_state.cycle_dates.week1_start
            stack_start = (
                latest_start + timedelta(days=14)
                if new_cycle_dates.week1_start in existing_starts
                else new_cycle_dates.week1_start
            )
            stack_cd = CycleDateConfig(week1_start=stack_start, cycle_length_days=14)
            stack_solver = FleetScheduleSolver(
                fleet=new_fleet,
                drivers=new_drivers,
                system_params=new_sys_params,
                cycle_dates=stack_cd,
                config=st.session_state.config,
                previous_result=None,
            )
            solved_stk = stack_solver.solve(anchor_to_reference=anchor_ref)
            stacked_out = _add_or_update_stacked_schedule_block(
                solved_stk,
                block_label=f"Cycle: {stack_cd.window_summary}",
                notes="Solved & stacked from Control Panel",
            )
            st.success(
                f"Solved & stacked **{stacked_out.cycle_dates.window_summary}** on top of your schedule! Both 2-week blocks are now live."
            )
            st.rerun()
        elif solve_cp_to_draft:
            draft_solver = FleetScheduleSolver(
                fleet=new_fleet,
                drivers=new_drivers,
                system_params=new_sys_params,
                cycle_dates=new_cycle_dates,
                config=st.session_state.config,
                previous_result=None,
            )
            solved_d = draft_solver.solve(anchor_to_reference=anchor_ref)
            solved_d.status = f"DRAFT — {solved_d.status}"
            run_async(
                _save_draft_bundle_to_db(
                    _serialize_schedule_result(
                        solved_d,
                        block_label=f"Draft: {new_cycle_dates.window_summary}",
                        notes="Solved from Control Panel into Draft Sandbox",
                    )
                )
            )
            _refresh_session_cache_from_db()
            st.success(
                f"Solved **{new_cycle_dates.window_summary}** into the **🧪 Draft Schedule Sandbox** without modifying the live schedule!"
            )
            st.rerun()
        else:
            _persist_and_sync_state(
                re_solve=save_cp_and_solve,
                anchor_ref=anchor_ref,
                fleet_updates=new_fleet,
                driver_updates=new_drivers,
                system_params_update=new_sys_params,
                cycle_dates_update=new_cycle_dates,
            )
            st.success("Control Panel changes saved to PostgreSQL via SQL UPDATE!")
            st.rerun()
