from __future__ import annotations
import asyncio
from copy import deepcopy
import html
from typing import Any, Dict, List, Optional
import pandas as pd
import streamlit as st
from src.excel_exporter import _export_schedule_to_excel_crew_aware
from src.excel_importer import import_schedule_from_excel
from src.history_store import (
    _update_historical_record_counts_in_db,
    apply_historical_priority_boosts,
    run_async,
)
from src.models import CycleDateConfig, HistoricalCycleRecord, ScheduleResult
from src.schedule_manager import (
    _activate_schedule_result_as_primary,
    _add_or_update_stacked_schedule_block,
    _apply_imported_excel_schedule,
    _refresh_session_cache_from_db,
)
from src.serialization import (
    _reconstruct_schedule_from_history_record,
    _serialize_schedule_result,
)
from src.state_persistence import (
    _persist_and_sync_state,
    _save_archive_snapshot_to_db,
    _save_draft_bundle_to_db,
)
from src.ui.individual_schedule import _render_individual_driver_schedule_view
from src.ui.master_board import _render_master_schedule_section

def _render_past_schedules_tab(
    res: Optional[ScheduleResult] = None,
    cd: Optional[CycleDateConfig] = None,
) -> None:
    res = res if res is not None else st.session_state.schedule_result
    cd = cd if cd is not None else st.session_state.cycle_dates
    """
    Renders Feature 1:
    The overhauled `📜 Past Schedules & Priority Boosts` tab allowing managers to:
    1. View entire past schedules (7-Vehicle Master Schedule & 18 Individual Driver Schedules)
       alongside targets, variances, and Priority Boost controls.
    2. Make any past schedule the Active Schedule (or stack it on top of the current schedule,
       or load it into the Draft Sandbox to tweak first).
    """
    st.subheader("📜 Past Schedule Archive, Full Schedule Viewer & Priority Boost Engine")

    records: List[HistoricalCycleRecord] = st.session_state.get("history_records", [])
    ext_snapshots: Dict[str, Dict[str, Any]] = st.session_state.get("archive_snapshots_map", {})

    if not records:
        st.info("No past schedules archived yet. Click '📌 Save Current Schedule to History' in the sidebar.")
    else:
        rec_labels = [f"{r.cycle_label} (Saved {r.saved_at})" for r in records]
        sel_col1, sel_col2 = st.columns([2.1, 1.1])
        with sel_col1:
            selected_rec_idx = st.selectbox(
                "📂 Select Past Schedule Record to Inspect or Activate:",
                range(len(records)),
                format_func=lambda i: rec_labels[i],
                key="hist_archive_record_select",
            )
        sel_rec = records[selected_rec_idx]

        # Reconstruct full ScheduleResult for the selected historical cycle
        past_res = _reconstruct_schedule_from_history_record(
            sel_rec,
            ext_snapshots=ext_snapshots,
            base_fleet=st.session_state.fleet,
            base_drivers=st.session_state.drivers,
            base_sys_params=st.session_state.system_params,
            base_config=st.session_state.config,
        )
        past_cd = past_res.cycle_dates

        with sel_col2:
            st.write("")
            past_xlsx_bytes = _export_schedule_to_excel_crew_aware(past_res)
            st.download_button(
                label=f"⬇️ Download Past Schedule (.xlsx)",
                data=past_xlsx_bytes,
                file_name=f"Archived_Schedule_{past_cd.week1_start.isoformat()}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                use_container_width=True,
                key=f"btn_dl_past_{sel_rec.record_id}",
            )

        # Action Bar: Make Active Schedule / Stack / Load into Draft Sandbox
        with st.container(border=True):
            st.markdown(
                f"#### ⚡ Actions for **{html.escape(sel_rec.cycle_label)}** (`{html.escape(past_cd.window_summary)}`)",
                unsafe_allow_html=True,
            )
            st.caption(f"**Notes:** {sel_rec.notes or 'No notes recorded.'}")
            act_c1, act_c2, act_c3 = st.columns(3)
            with act_c1:
                auto_arch_cur = st.checkbox(
                    "Auto-archive current live schedule before replacing",
                    value=True,
                    key=f"hist_auto_arch_{sel_rec.record_id}",
                )
                if st.button(
                    "🟢 Make This the Primary Active Schedule",
                    type="primary",
                    use_container_width=True,
                    key=f"btn_activate_past_{sel_rec.record_id}",
                ):
                    activated_copy = deepcopy(past_res)
                    activated_copy.status = f"ACTIVE (Restored from {sel_rec.cycle_label})"
                    _activate_schedule_result_as_primary(
                        activated_copy,
                        archive_outgoing=auto_arch_cur,
                        outgoing_notes=f"Auto-archived before restoring '{sel_rec.cycle_label}' as active schedule",
                    )
                    st.success(
                        f"Restored **{sel_rec.cycle_label}** (`{past_cd.window_summary}`) as the live Primary Active Schedule!"
                    )
                    st.rerun()
            with act_c2:
                st.caption("Keep current schedule active and add this 2-week block alongside it:")
                if st.button(
                    "➕ Stack on Top of Current Active Schedule",
                    use_container_width=True,
                    key=f"btn_stack_past_{sel_rec.record_id}",
                ):
                    stacked_copy = deepcopy(past_res)
                    stacked_copy.status = f"ACTIVE BLOCK ({sel_rec.cycle_label})"
                    _add_or_update_stacked_schedule_block(
                        stacked_copy,
                        block_label=sel_rec.cycle_label,
                        notes=sel_rec.notes,
                    )
                    st.success(
                        f"Stacked **{sel_rec.cycle_label}** on top of the active schedule for drivers!"
                    )
                    st.rerun()
            with act_c3:
                st.caption("Load into the private Draft Sandbox to edit dates, vans, or shifts first:")
                if st.button(
                    "🧪 Load into Draft Sandbox to Tinker",
                    use_container_width=True,
                    key=f"btn_draft_past_{sel_rec.record_id}",
                ):
                    draft_copy = deepcopy(past_res)
                    draft_copy.status = f"DRAFT (Loaded from {sel_rec.cycle_label})"
                    payload = _serialize_schedule_result(
                        draft_copy,
                        block_label=f"Draft from {sel_rec.cycle_label}",
                        notes=sel_rec.notes,
                    )
                    run_async(_save_draft_bundle_to_db(payload))
                    _refresh_session_cache_from_db()
                    st.success(
                        f"Loaded **{sel_rec.cycle_label}** into the **🧪 Draft Schedule Sandbox** tab!"
                    )
                    st.rerun()

        # Sub-Tabs to view the ENTIRE Past Schedule + Targets/Variances/Priority Boosts
        hist_sub_master, hist_sub_indiv, hist_sub_boosts = st.tabs(
            [
                f"📅 Past 7-Vehicle Master Schedule ({past_cd.window_summary})",
                "👤 Past Individual Driver Schedules (18)",
                "📊 Targets, Variances & Priority Boost Controls",
            ]
        )

        with hist_sub_master:
            _render_master_schedule_section(
                past_res,
                past_cd,
                key_prefix=f"past_view_{sel_rec.record_id}",
            )

        with hist_sub_indiv:
            p_driver_names = [d.name for d in sorted(past_res.driver_profiles, key=lambda x: x.name)]
            p_sel_col, _ = st.columns([1.2, 2.0])
            with p_sel_col:
                sel_past_driver = st.selectbox(
                    f"Select Driver to View Past 14-Day Schedule ({past_cd.window_summary}):",
                    options=p_driver_names,
                    key=f"past_indiv_drv_{sel_rec.record_id}",
                )
            _render_individual_driver_schedule_view(
                past_res,
                sel_past_driver,
                show_manager_metrics=True,
                key_prefix=f"past_hist_indiv_{sel_rec.record_id}",
            )

        with hist_sub_boosts:
            hist_rows = []
            for d in st.session_state.drivers:
                grid_worked = sum(
                    1
                    for t in range(past_cd.cycle_length_days)
                    if past_res.driver_lookup.get((d.name, t), ("OFF", "—"))[0] != "OFF"
                )
                past_actual = int(sel_rec.driver_shift_counts.get(d.name, grid_worked))
                past_target = int(sel_rec.driver_targets.get(d.name, d.target_2wk))
                delta = past_actual - past_target
                needs_boost = (past_actual < past_target) or (
                    past_actual < 8 and len(d.available_weekdays) >= 5
                )
                hist_rows.append(
                    {
                        "Driver Name": d.name,
                        "Shift Type": d.shift_type,
                        "Available Days/Wk": len(d.available_weekdays),
                        "Last 30d Shifts": int(d.last_30_days_shifts),
                        "Past Cycle Shifts Worked": past_actual,
                        "Past Cycle Target": past_target,
                        "Past Variance": delta,
                        "Recommended Next-Cycle Action": "⭐ Boost Priority (Under-Scheduled)"
                        if needs_boost
                        else "Standard Priority",
                        "Currently Boosted?": "⭐ Yes" if d.priority_boost else "No",
                    }
                )

            edited_hist_df = st.data_editor(
                pd.DataFrame(hist_rows),
                use_container_width=True,
                hide_index=True,
                disabled=[
                    "Driver Name",
                    "Shift Type",
                    "Available Days/Wk",
                    "Last 30d Shifts",
                    "Past Variance",
                    "Recommended Next-Cycle Action",
                    "Currently Boosted?",
                ],
                column_config={
                    "Past Cycle Shifts Worked": st.column_config.NumberColumn(
                        "Past Cycle Shifts Worked", min_value=0, max_value=14, step=1
                    ),
                    "Past Cycle Target": st.column_config.NumberColumn(
                        "Past Cycle Target", min_value=0, max_value=14, step=1
                    ),
                },
                key=f"hist_boost_editor_{sel_rec.record_id}",
            )

            col_b0, col_b1, col_b2 = st.columns([1.15, 1.45, 1.0])
            with col_b0:
                if st.button(
                    "💾 Save Edited Past Counts/Targets",
                    use_container_width=True,
                    key=f"btn_save_hist_counts_{sel_rec.record_id}",
                ):
                    new_counts = {
                        str(r["Driver Name"]): int(r["Past Cycle Shifts Worked"])
                        for _, r in edited_hist_df.iterrows()
                    }
                    new_targets = {
                        str(r["Driver Name"]): int(r["Past Cycle Target"])
                        for _, r in edited_hist_df.iterrows()
                    }
                    run_async(
                        _update_historical_record_counts_in_db(
                            sel_rec.record_id, new_counts, new_targets, sel_rec.notes
                        )
                    )
                    _refresh_session_cache_from_db()
                    st.success("Updated historical cycle shift counts and targets in PostgreSQL!")
                    st.rerun()
            with col_b1:
                if st.button(
                    "⚡ Auto-Check 'Priority Boost ⭐' & Sync 30-Day Shifts from Archive",
                    type="primary",
                    use_container_width=True,
                    key=f"btn_auto_boost_{sel_rec.record_id}",
                ):
                    boosted_drivers = apply_historical_priority_boosts(
                        deepcopy(st.session_state.drivers),
                        sel_rec,
                        fair_share_benchmark=st.session_state.system_params.fair_share_target_avg,
                        boost_shift_bonus=1,
                        all_records=records,
                    )
                    _persist_and_sync_state(
                        re_solve=False,
                        driver_updates=boosted_drivers,
                    )
                    st.success(
                        "Updated 'Prior Cycle Shifts', 'Last 30d Shifts', and 'Priority Boost ⭐' in PostgreSQL!"
                    )
                    st.rerun()
            with col_b2:
                if st.button(
                    "🧹 Clear All Priority Boost Checkboxes",
                    use_container_width=True,
                    key=f"btn_clear_boost_{sel_rec.record_id}",
                ):
                    cleared_drivers = deepcopy(st.session_state.drivers)
                    for d in cleared_drivers:
                        d.priority_boost = False
                    _persist_and_sync_state(
                        re_solve=False,
                        driver_updates=cleared_drivers,
                    )
                    st.info("Cleared all Priority Boost checkboxes via SQL UPDATE.")
                    st.rerun()

    st.divider()
    st.subheader("📥 Import Edited Excel Schedule (.xlsx) & Preview Shift Changes")
    hist_xlsx = st.file_uploader(
        "Select Edited Seattle Hub `.xlsx` Workbook:",
        type=["xlsx"],
        key="history_tab_xlsx_uploader",
    )
    if hist_xlsx is not None:
        try:
            preview_res = import_schedule_from_excel(
                hist_xlsx.getvalue(),
                base_fleet=st.session_state.fleet,
                base_drivers=st.session_state.drivers,
                base_system_params=st.session_state.system_params,
                base_cycle_dates=st.session_state.cycle_dates,
                base_config=st.session_state.config,
            )
            diff_rows = []
            for d in st.session_state.drivers:
                old_cnt = sum(
                    1
                    for t in range(cd.cycle_length_days)
                    if res.driver_lookup.get((d.name, t), ("OFF", "—"))[0] != "OFF"
                )
                new_cnt = sum(
                    1
                    for t in range(preview_res.cycle_dates.cycle_length_days)
                    if preview_res.driver_lookup.get((d.name, t), ("OFF", "—"))[0] != "OFF"
                )
                delta_cnt = new_cnt - old_cnt
                diff_rows.append(
                    {
                        "Driver Name": d.name,
                        "Shift Type": d.shift_type,
                        "Previous Saved Shifts": old_cnt,
                        "Imported Excel Shifts": new_cnt,
                        "Call-Out / Pick-Up Delta": f"{delta_cnt:+d}" if delta_cnt != 0 else "No Change",
                        "2-Wk Target": d.target_2wk,
                        "New Variance vs Target": new_cnt - d.target_2wk,
                    }
                )
            st.dataframe(pd.DataFrame(diff_rows), use_container_width=True, hide_index=True)

            imp_col1, imp_col2, imp_col3 = st.columns(3)
            with imp_col1:
                if st.button(
                    "✅ Apply to Live Schedule & Update Archive + 30-Day Counts",
                    type="primary",
                    use_container_width=True,
                    key="btn_apply_hist_xlsx_all",
                ):
                    _apply_imported_excel_schedule(
                        preview_res,
                        also_archive_and_sync_history=True,
                        archive_label=f"Cycle: {preview_res.cycle_dates.window_summary}",
                        archive_notes=f"Updated from Excel ({hist_xlsx.name}) with call-out and shift-pickup changes.",
                    )
                    st.success("Applied Excel edits to live schedule, updated archive, and synced 30-day shift totals!")
                    st.rerun()
            with imp_col2:
                if st.button(
                    "➕ Stack Imported Excel on Top of Current Schedule",
                    use_container_width=True,
                    key="btn_stack_hist_xlsx",
                ):
                    _add_or_update_stacked_schedule_block(
                        preview_res,
                        block_label=f"Cycle: {preview_res.cycle_dates.window_summary}",
                        notes=f"Imported from {hist_xlsx.name} and stacked",
                    )
                    st.success(f"Stacked imported schedule ({preview_res.cycle_dates.window_summary}) onto live schedule!")
                    st.rerun()
            with imp_col3:
                if st.button(
                    "🧪 Load Imported Excel into Draft Sandbox",
                    use_container_width=True,
                    key="btn_draft_hist_xlsx",
                ):
                    preview_res.status = f"DRAFT (Imported from {hist_xlsx.name})"
                    run_async(
                        _save_draft_bundle_to_db(
                            _serialize_schedule_result(
                                preview_res,
                                block_label=f"Draft from {hist_xlsx.name}",
                                notes="Imported from Excel into Draft Sandbox",
                            )
                        )
                    )
                    _refresh_session_cache_from_db()
                    st.success(f"Loaded `{hist_xlsx.name}` into the Draft Schedule Sandbox!")
                    st.rerun()
        except Exception as exc:
            st.error(f"Error reading uploaded Excel workbook: {exc}")
