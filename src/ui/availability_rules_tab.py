from __future__ import annotations
import asyncio
import datetime as dt
from typing import List, Optional
import pandas as pd
import streamlit as st
from src.default_data import ALL_VEHICLES
from src.models import (
    CycleDateConfig,
    DriverProfile,
    ScheduleResult,
    VehicleSpec,
    _get_vehicle_crew_size,
    _is_driver_two_person_qualified,
    _normalize_crew_size,
    _set_driver_qualified_attr,
    _set_vehicle_crew_size_attr,
)
from src.schedule_manager import _resolve_grounded_from_day_idx
from src.state_persistence import _persist_and_sync_state
from src.ui.components import _render_driver_roster_add_remove_email_manager

def _render_availability_rules_tab(
    res: Optional[ScheduleResult] = None,
    cd: Optional[CycleDateConfig] = None,
    anchor_ref: bool = False,
) -> None:
    res = res if res is not None else st.session_state.schedule_result
    cd = cd if cd is not None else st.session_state.cycle_dates
    anchor_ref = bool(st.session_state.get("sidebar_anchor_ref", anchor_ref))
    st.subheader("🗓️ Edit Specific Available Days (Sun–Sat), Custom Driver Rules & 30-Day History")
    _render_driver_roster_add_remove_email_manager(key_suffix="rules_tab")
    st.caption(
        "Check/uncheck exact days of the week each driver is available (`Sun`..`Sat`), adjust **Last 30d Shifts**, enable **Consecutive Days (No Gaps)** or **Min Weekend Days Off**, or check **Priority Boost ⭐**."
    )

    rule_rows = []
    for d in st.session_state.drivers:
        avail_set = set(d.available_weekdays)
        rule_rows.append(
            {
                "Driver Name": d.name,
                "Shift": d.shift_type,
                "2-Person Qualified 👥": _is_driver_two_person_qualified(d, result=res),
                "Priority Boost ⭐": bool(d.priority_boost),
                "Prior Cycle Shifts": int(d.previous_cycle_shifts),
                "Last 30d Shifts": int(d.last_30_days_shifts),
                "Sun": 0 in avail_set,
                "Mon": 1 in avail_set,
                "Tue": 2 in avail_set,
                "Wed": 3 in avail_set,
                "Thu": 4 in avail_set,
                "Fri": 5 in avail_set,
                "Sat": 6 in avail_set,
                "Consecutive Days (No Gaps)": bool(d.require_consecutive_days),
                "Min Weekend Days Off (0-2)": int(d.min_weekend_days_off),
                "Min Wkly": int(d.min_wkly),
                "Max Wkly": int(d.max_wkly),
                "2-Wk Target": int(d.target_2wk),
                "W1 Target": int(d.target_w1),
                "W2 Target": int(d.target_w2),
                "Preferred Vehicles": ", ".join(d.preferred_vehicles),
                "Custom Notes": d.custom_notes,
            }
        )

    edited_rules_df = st.data_editor(
        pd.DataFrame(rule_rows),
        use_container_width=True,
        hide_index=True,
        height=650,
        disabled=["Driver Name"],
        column_config={
            "2-Person Qualified 👥": st.column_config.CheckboxColumn("2-Person Qualified 👥", default=False),
            "Priority Boost ⭐": st.column_config.CheckboxColumn("Priority Boost ⭐", default=False),
            "Last 30d Shifts": st.column_config.NumberColumn("Last 30d Shifts", min_value=0, max_value=31, step=1),
            "Consecutive Days (No Gaps)": st.column_config.CheckboxColumn("Consecutive (No Gaps)", default=False),
            "Min Weekend Days Off (0-2)": st.column_config.NumberColumn("Min Wknd Off", min_value=0, max_value=2, step=1),
            "2-Wk Target": st.column_config.NumberColumn("2-Wk Target", min_value=0, max_value=14, step=1),
        },
        key="rules_matrix_editor",
    )

    st.markdown("#### Specific Single-Date PTO / Blackouts & Fleet Status")
    col_pto, col_flt = st.columns([1.3, 1.0])
    with col_pto:
        sel_pto_driver = st.selectbox(
            f"Select Driver to Add/Remove Specific Calendar Date Blackouts ({cd.window_summary}):",
            [d.name for d in st.session_state.drivers],
            key="pto_driver_select",
        )
        pto_prof = next(d for d in st.session_state.drivers if d.name == sel_pto_driver)
        day_options = {
            f"{lbl} ({iso}) [Day {idx}]": idx
            for idx, _, lbl, iso in cd.day_labels
        }
        default_pto_labels = [
            f"{lbl} ({iso}) [Day {idx}]"
            for idx, _, lbl, iso in cd.day_labels
            if idx in pto_prof.unavailable_days
        ]
        selected_pto_labels = st.multiselect(
            f"Specific Dates {sel_pto_driver} Cannot Work (PTO / Appointments):",
            options=list(day_options.keys()),
            default=default_pto_labels,
        )

    with col_flt:
        fleet_edit_df = st.data_editor(
            pd.DataFrame(
                [
                    {
                        "Vehicle ID": v.vehicle_id,
                        "Status": v.status,
                        "Crew Size (1 or 2)": _get_vehicle_crew_size(v, result=res),
                        "Shifts/Day": v.shifts_per_day,
                        "2-Week Demand (Auto)": v.two_week_shift_demand,
                    }
                    for v in st.session_state.fleet
                ]
            ),
            use_container_width=True,
            hide_index=True,
            disabled=["Vehicle ID", "2-Week Demand (Auto)"],
            column_config={
                "Status": st.column_config.SelectboxColumn(
                    "Status", options=["Active", "Grounded"], required=True
                ),
                "Crew Size (1 or 2)": st.column_config.SelectboxColumn(
                    "Crew Size (1 or 2)", options=[1, 2], required=True
                ),
            },
            key="fleet_editor_table",
        )

    r_btn1, r_btn2 = st.columns(2)
    with r_btn1:
        save_rules_only = st.button(
            "💾 Save Availability & Rules (Persist to Database)",
            use_container_width=True,
        )
    with r_btn2:
        save_rules_and_solve = st.button(
            "⚡ Save Availability & Rules + Re-Solve Schedule",
            type="primary",
            use_container_width=True,
        )

    if save_rules_only or save_rules_and_solve:
        old_fleet_map = {v.vehicle_id: v for v in st.session_state.fleet}
        cur_freeze_cutoff = int(st.session_state.config.freeze_before_day_idx)
        updated_fleet = [
            _set_vehicle_crew_size_attr(
                VehicleSpec(
                    vehicle_id=str(r["Vehicle ID"]),
                    status=str(r["Status"]),
                    shifts_per_day=int(r["Shifts/Day"]),
                    grounded_from_day_idx=_resolve_grounded_from_day_idx(
                        str(r["Status"]),
                        old_fleet_map[str(r["Vehicle ID"])],
                        cur_freeze_cutoff,
                        st.session_state.schedule_result,
                    ),
                ),
                _normalize_crew_size(r.get("Crew Size (1 or 2)", 1)),
            )
            for _, r in fleet_edit_df.iterrows()
        ]
        old_map = {d.name: d for d in st.session_state.drivers}
        updated_drivers: List[DriverProfile] = []
        for _, r in edited_rules_df.iterrows():
            name = str(r["Driver Name"])
            avail_wkdays = [
                idx
                for idx, day_col in enumerate(["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"])
                if bool(r[day_col])
            ]
            vehs = [
                v.strip()
                for v in str(r["Preferred Vehicles"]).split(",")
                if v.strip() in ALL_VEHICLES
            ]
            unavail_dates = (
                [day_options[lbl] for lbl in selected_pto_labels]
                if name == sel_pto_driver
                else old_map[name].unavailable_days
            )
            avail_count = len(avail_wkdays)
            updated_drivers.append(
                _set_driver_qualified_attr(
                    DriverProfile(
                        name=name,
                        shift_type=str(r["Shift"]),
                        status=old_map[name].status,
                        avail_days_per_wk=avail_count,
                        min_wkly=min(int(r["Min Wkly"]), avail_count),
                        max_wkly=min(int(r["Max Wkly"]), avail_count),
                        target_2wk=int(r["2-Wk Target"]),
                        target_w1=int(r["W1 Target"]),
                        target_w2=int(r["W2 Target"]),
                        preferred_vehicles=vehs,
                        available_weekdays=avail_wkdays,
                        unavailable_days=unavail_dates,
                        require_consecutive_days=bool(r["Consecutive Days (No Gaps)"]),
                        min_weekend_days_off=int(r["Min Weekend Days Off (0-2)"]),
                        max_consecutive_days=old_map[name].max_consecutive_days,
                        priority_boost=bool(r["Priority Boost ⭐"]),
                        previous_cycle_shifts=int(r["Prior Cycle Shifts"]),
                        last_30_days_shifts=int(r["Last 30d Shifts"]),
                        custom_notes=str(r["Custom Notes"]),
                    ),
                    bool(r.get("2-Person Qualified 👥", False)),
                )
            )
        _persist_and_sync_state(
            re_solve=save_rules_and_solve,
            anchor_ref=anchor_ref,
            fleet_updates=updated_fleet,
            driver_updates=updated_drivers,
        )
        st.success("Saved all driver availability, PTO blackouts, fleet status, and custom rules via SQL UPDATE!")
        st.rerun()
