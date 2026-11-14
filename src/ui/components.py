from __future__ import annotations
import asyncio
import datetime as dt
from datetime import timedelta
import re
from typing import Any, Dict, List, Optional
import pandas as pd
import streamlit as st
from src.default_data import ALL_VEHICLES
from src.email_service import _get_driver_email_map
from src.history_store import run_async
from src.models import (
    OPEN_SHIFTS_KEY,
    DriverProfile,
    _is_driver_two_person_qualified,
    _set_driver_qualified_attr,
)
from src.schedule_manager import (
    _activate_schedule_result_as_primary,
    _add_or_update_stacked_schedule_block,
    _get_published_schedule_blocks,
    _refresh_session_cache_from_db,
    _remove_stacked_schedule_block,
    _shift_schedule_result_to_start_date,
)
from src.serialization import _serialize_schedule_result
from src.state_persistence import (
    _add_new_driver_to_roster_db,
    _persist_and_sync_state,
    _remove_driver_from_roster_db,
    _save_draft_bundle_to_db,
    _save_email_settings_and_log_to_db,
)

def _render_driver_roster_add_remove_email_manager(key_suffix: str) -> None:
    """
    Renders an interactive manager panel to:
    1. ➕ Add a New Driver to the Roster (with shift type, email, weekday availability, targets & preferred vans).
    2. ➖ Remove / Subtract an Existing Driver from the Roster (automatically vacating any assigned shifts to OPEN).
    3. 📧 Edit Driver Email Addresses in bulk and save to PostgreSQL.
    """
    with st.expander("👥 Add / Remove Drivers & Edit Driver Email Directory", expanded=False):
        r_tab_add, r_tab_remove, r_tab_emails = st.tabs(
            [
                "➕ Add New Driver to Roster",
                "➖ Remove Driver from Roster",
                "📧 Edit Driver Email Addresses",
            ]
        )

        with r_tab_add:
            st.caption("Add a new driver to the Seattle Hub roster. They will immediately appear in the Control Panel, Solver, Individual Schedules, and Shift Swap Portal.")
            a_c1, a_c2, a_c3, a_c4, a_c4b = st.columns([1.15, 1.35, 0.95, 0.85, 0.95])
            with a_c1:
                new_d_name = st.text_input(
                    "New Driver Name:",
                    placeholder="e.g., Alex M",
                    key=f"add_drv_name_{key_suffix}",
                )
            with a_c2:
                new_d_email = st.text_input(
                    "Driver Email Address:",
                    placeholder="e.g., alex.m@example.com",
                    key=f"add_drv_email_{key_suffix}",
                )
            with a_c3:
                new_d_shift = st.selectbox(
                    "Shift Window:",
                    options=["Morning", "Afternoon"],
                    key=f"add_drv_shift_{key_suffix}",
                )
            with a_c4:
                new_d_boost = st.checkbox(
                    "Priority Boost ⭐",
                    value=False,
                    key=f"add_drv_boost_{key_suffix}",
                )
            with a_c4b:
                new_d_two_person_qual = st.checkbox(
                    "2-Person Qualified 👥",
                    value=False,
                    key=f"add_drv_2p_qual_{key_suffix}",
                )

            a_c5, a_c6, a_c7, a_c8 = st.columns([1.5, 1.2, 0.8, 0.8])
            day_name_to_idx = {"Sun": 0, "Mon": 1, "Tue": 2, "Wed": 3, "Thu": 4, "Fri": 5, "Sat": 6}
            with a_c5:
                new_d_wkdays = st.multiselect(
                    "Available Days of Week (Sun–Sat):",
                    options=list(day_name_to_idx.keys()),
                    default=list(day_name_to_idx.keys()),
                    key=f"add_drv_wkdays_{key_suffix}",
                )
            with a_c6:
                new_d_prefs = st.multiselect(
                    "Preferred Vehicles (Ranked):",
                    options=ALL_VEHICLES,
                    default=["731"],
                    key=f"add_drv_prefs_{key_suffix}",
                )
            with a_c7:
                new_d_target2wk = st.number_input(
                    "2-Wk Target Shifts:",
                    min_value=1,
                    max_value=14,
                    value=8,
                    step=1,
                    key=f"add_drv_t2wk_{key_suffix}",
                )
            with a_c8:
                new_d_maxwk = st.number_input(
                    "Max Shifts/Wk:",
                    min_value=1,
                    max_value=7,
                    value=5,
                    step=1,
                    key=f"add_drv_maxwk_{key_suffix}",
                )

            if st.button(
                "➕ Add Driver to Roster & Persist to PostgreSQL",
                type="primary",
                key=f"btn_submit_add_drv_{key_suffix}",
            ):
                clean_name = new_d_name.strip()
                if not clean_name:
                    st.error("Please enter a Driver Name.")
                elif not new_d_wkdays:
                    st.error("Please select at least one available day of the week.")
                else:
                    try:
                        avail_indices = sorted(day_name_to_idx[k] for k in new_d_wkdays)
                        t2 = int(new_d_target2wk)
                        w1_t = (t2 + 1) // 2
                        w2_t = t2 // 2
                        slug = re.sub(r"[^a-z0-9]", "", clean_name.lower())
                        final_email = new_d_email.strip() or f"{slug}@example.com"
                        new_prof = _set_driver_qualified_attr(
                            DriverProfile(
                                name=clean_name,
                                shift_type=new_d_shift,
                                status="Active",
                                avail_days_per_wk=len(avail_indices),
                                min_wkly=min(3, len(avail_indices)),
                                max_wkly=min(int(new_d_maxwk), len(avail_indices)),
                                target_2wk=t2,
                                target_w1=w1_t,
                                target_w2=w2_t,
                                preferred_vehicles=list(new_d_prefs) or ["731"],
                                available_weekdays=avail_indices,
                                unavailable_days=[],
                                require_consecutive_days=False,
                                min_weekend_days_off=0,
                                max_consecutive_days=5,
                                priority_boost=bool(new_d_boost),
                                previous_cycle_shifts=t2,
                                last_30_days_shifts=t2 * 2,
                                custom_notes="Added via Driver Roster Manager",
                            ),
                            bool(new_d_two_person_qual),
                        )
                        run_async(_add_new_driver_to_roster_db(new_prof, final_email))
                        _refresh_session_cache_from_db()
                        st.success(
                            f"Added **{clean_name}** ({new_d_shift}, `{final_email}`) to the roster in PostgreSQL! Click **🚀 Solve Schedule** when ready to assign them shifts."
                        )
                        st.rerun()
                    except Exception as exc:
                        st.error(f"Could not add driver: {exc}")

        with r_tab_remove:
            st.caption("Removing a driver deletes them from the active roster and automatically converts any shifts they were scheduled on into **★ OPEN (Unfilled)** slots so you can reassign or broadcast them.")
            cur_driver_names = [d.name for d in st.session_state.drivers]
            rem_c1, rem_c2, rem_c3 = st.columns([1.4, 1.2, 1.0])
            with rem_c1:
                drv_to_remove = st.selectbox(
                    "Select Driver to Remove:",
                    options=cur_driver_names,
                    key=f"rem_drv_select_{key_suffix}",
                )
            with rem_c2:
                st.write("")
                confirm_rem = st.checkbox(
                    f"Confirm removing {drv_to_remove}",
                    value=False,
                    key=f"rem_drv_confirm_{key_suffix}",
                )
            with rem_c3:
                st.write("")
                if st.button(
                    "🗑️ Remove Driver from Roster",
                    type="primary",
                    disabled=not confirm_rem,
                    use_container_width=True,
                    key=f"btn_rem_drv_{key_suffix}",
                ):
                    if len(cur_driver_names) <= 1:
                        st.error("Cannot remove the last remaining driver on the roster.")
                    else:
                        vac_cnt = run_async(_remove_driver_from_roster_db(drv_to_remove))
                        _refresh_session_cache_from_db()
                        st.success(
                            f"Removed **{drv_to_remove}** from the roster and marked {vac_cnt} scheduled shift(s) as **★ OPEN (Unfilled)**!"
                        )
                        st.rerun()

        with r_tab_emails:
            st.caption("Edit any driver's email address below and click **💾 Save Driver Email Directory** to persist changes in PostgreSQL.")
            cur_email_map = _get_driver_email_map()
            email_rows = [
                {
                    "Driver Name": d.name,
                    "Shift Type": d.shift_type,
                    "Status": d.status,
                    "Email Address": cur_email_map.get(d.name, ""),
                }
                for d in st.session_state.drivers
            ]
            edited_email_df = st.data_editor(
                pd.DataFrame(email_rows),
                use_container_width=True,
                hide_index=True,
                disabled=["Driver Name", "Shift Type", "Status"],
                key=f"drv_email_dir_editor_{key_suffix}",
            )
            if st.button(
                "💾 Save Driver Email Directory to PostgreSQL",
                type="primary",
                key=f"btn_save_email_dir_{key_suffix}",
            ):
                updated_emails = dict(cur_email_map)
                for _, row in edited_email_df.iterrows():
                    updated_emails[str(row["Driver Name"])] = str(row["Email Address"]).strip()
                st.session_state["custom_driver_emails"] = updated_emails
                run_async(_save_email_settings_and_log_to_db(custom_emails=updated_emails))
                st.success("Saved updated Driver Email Directory to PostgreSQL!")
                st.rerun()

def _render_published_blocks_manager_card(key_suffix: str) -> None:
    from src.ui.draft_sandbox_tab import _initialize_new_draft_result
    from src.ui.swap_portal_tab import _get_entity_scheduled_slots
    """Renders an always-visible manager control bar showing all currently published 2-week schedule blocks."""
    published = _get_published_schedule_blocks()
    with st.expander(
        f"📚 Published 2-Week Schedule Blocks Live for Drivers ({len(published)} Active Block{'s' if len(published) != 1 else ''} • {len(published) * 2} Weeks Visible to Drivers)",
        expanded=True,
    ):
        st.caption(
            "Drivers can view and submit shift swap or open-shift requests for **all** published 2-week blocks listed below."
        )
        b_rows = []
        for idx, (b_id, b_lbl, b_res, is_prim) in enumerate(published, start=1):
            open_cnt = len(_get_entity_scheduled_slots(b_res, OPEN_SHIFTS_KEY))
            b_rows.append(
                {
                    "Block #": f"Block {idx}",
                    "Role": "🟢 Primary Active Schedule" if is_prim else "➕ Stacked Active Block",
                    "2-Week Window": b_res.cycle_dates.window_summary,
                    "Week 1 Start": b_id,
                    "Assigned Shifts": len(b_res.assignments),
                    "Open Shifts": open_cnt,
                    "Status": b_res.status,
                }
            )
        st.dataframe(pd.DataFrame(b_rows), use_container_width=True, hide_index=True)

        latest_blk_res = published[-1][2]
        next_blk_start = latest_blk_res.cycle_dates.week1_start + timedelta(days=14)
        next_blk_end = next_blk_start + timedelta(days=13)
        q_col1, q_col2 = st.columns([1.8, 1.2])
        with q_col1:
            st.caption(
                f"💡 Want to add another 2-week block on top? Next consecutive 2-week window is **{next_blk_start.strftime('%b %d, %Y')} – {next_blk_end.strftime('%b %d, %Y')}** (Weeks {len(published) * 2 + 1}–{len(published) * 2 + 2})."
            )
        with q_col2:
            if st.button(
                f"➕ Generate & Stack Next 2-Week Block ({next_blk_start.strftime('%b %d')} – {next_blk_end.strftime('%b %d')})",
                type="primary",
                use_container_width=True,
                key=f"btn_quick_stack_next_{key_suffix}",
            ):
                new_stk_res, stk_lbl, stk_notes = _initialize_new_draft_result(
                    mode="next_block",
                    custom_start_date=next_blk_start,
                    sync_30d_and_boosts=True,
                    solve_immediately=True,
                )
                new_stk_res.status = new_stk_res.status.replace("DRAFT — ", "").replace("DRAFT ", "")
                stacked_out = _add_or_update_stacked_schedule_block(
                    new_stk_res,
                    block_label=f"Cycle: {new_stk_res.cycle_dates.window_summary}",
                    notes="Generated & stacked via Quick-Stack",
                )
                st.success(
                    f"Stacked **{stacked_out.cycle_dates.window_summary}** on top of your schedule! {len(_get_published_schedule_blocks()) * 2} weeks are now live across all tabs."
                )
                st.rerun()

        stacked_only = [b for b in published if not b[3]]
        if stacked_only:
            m_col1, m_col2, m_col3, m_col4 = st.columns([1.6, 1.2, 1.1, 1.0])
            stacked_map = {b[0]: b for b in stacked_only}
            with m_col1:
                sel_stk_id = st.selectbox(
                    "Select Stacked Block to Manage:",
                    options=list(stacked_map.keys()),
                    format_func=lambda k: f"{stacked_map[k][2].cycle_dates.window_summary} ({k})",
                    key=f"stk_mgr_select_{key_suffix}",
                )
            with m_col2:
                st.write("")
                st.write("")
                if st.button(
                    "⬆️ Make Primary Active (Archive Old Primary)",
                    type="primary",
                    use_container_width=True,
                    key=f"btn_promote_stk_{key_suffix}",
                ):
                    target_res = stacked_map[sel_stk_id][2]
                    _activate_schedule_result_as_primary(
                        target_res,
                        archive_outgoing=True,
                        outgoing_notes="Auto-archived when promoting upcoming stacked schedule block to Primary",
                        remove_from_stacked_if_present=True,
                    )
                    st.success(
                        f"Promoted **{target_res.cycle_dates.window_summary}** to Primary Active Schedule and archived the prior cycle!"
                    )
                    st.rerun()
            with m_col3:
                st.write("")
                st.write("")
                if st.button(
                    "🧪 Copy into Draft Sandbox",
                    use_container_width=True,
                    key=f"btn_copy_stk_draft_{key_suffix}",
                ):
                    target_res = stacked_map[sel_stk_id][2]
                    payload = _serialize_schedule_result(
                        target_res,
                        block_label=f"Draft: {target_res.cycle_dates.window_summary}",
                        notes="Copied from stacked block for editing",
                    )
                    run_async(_save_draft_bundle_to_db(payload))
                    _refresh_session_cache_from_db()
                    st.success(f"Loaded **{target_res.cycle_dates.window_summary}** into the Draft Sandbox!")
                    st.rerun()
            with m_col4:
                st.write("")
                st.write("")
                if st.button(
                    "🗑️ Unpublish Stacked Block",
                    use_container_width=True,
                    key=f"btn_remove_stk_{key_suffix}",
                ):
                    _remove_stacked_schedule_block(sel_stk_id)
                    st.info(f"Unpublished stacked block `{sel_stk_id}` from Driver View.")
                    st.rerun()
