from __future__ import annotations
import asyncio
from copy import deepcopy
import datetime as dt
from typing import List, Optional, Tuple
import streamlit as st
from src.auth import _get_manager_auth_config, _is_manager_authenticated
from src.excel_exporter import _export_schedule_to_excel_crew_aware
from src.excel_importer import import_schedule_from_excel
from src.history_store import (
    archive_current_schedule_sync,
    reset_persistent_app_state,
    run_async,
)
from src.models import (
    CycleDateConfig,
    ScheduleResult,
    SolverConfig,
    VehicleSpec,
    _get_vehicle_crew_size,
    _set_vehicle_crew_size_attr,
)
from src.schedule_manager import (
    _add_or_update_stacked_schedule_block,
    _apply_imported_excel_schedule,
    _get_published_schedule_blocks,
    _refresh_session_cache_from_db,
    _resolve_grounded_from_day_idx,
)
from src.serialization import (
    _deserialize_schedule_result,
    _serialize_schedule_result,
)
from src.solver import FleetScheduleSolver
from src.state_persistence import (
    _persist_and_sync_state,
    _save_archive_snapshot_to_db,
    _save_draft_bundle_to_db,
)

def render_sidebar(
    cd: Optional[CycleDateConfig] = None,
    published_blocks: Optional[List[Tuple[str, str, ScheduleResult, bool]]] = None,
) -> bool:
    is_manager = _is_manager_authenticated()
    allowed_emails, manager_pin = _get_manager_auth_config()
    cd = cd if cd is not None else st.session_state.cycle_dates
    published_blocks = published_blocks if published_blocks is not None else _get_published_schedule_blocks()
    with st.sidebar:
        st.subheader("🔐 Role & Access Control")
        if is_manager:
            st.success(f"Unlocked as Manager:\n**{st.session_state.authenticated_manager_email}**")
            if st.button("🔒 Lock Manager Mode (Switch to Driver View)", use_container_width=True):
                st.session_state.authenticated_manager_email = None
                st.rerun()
        else:
            with st.expander("🔑 Manager Login (Dispatch Only)", expanded=False):
                st.caption("Enter a Designated Manager Email and Access PIN to unlock schedule editing, Draft Sandbox, CP-SAT solving, and swap approvals.")
                login_email = st.text_input(
                    "Designated Manager Email:",
                    placeholder="e.g., fleet.manager@example.com",
                    key="mgr_login_email_input",
                )
                login_pin = st.text_input(
                    "Manager Access PIN:",
                    type="password",
                    placeholder="Enter 4+ digit PIN",
                    key="mgr_login_pin_input",
                )
                if st.button("🔓 Unlock Manager Mode", type="primary", use_container_width=True):
                    clean_email = login_email.strip().lower()
                    if clean_email not in allowed_emails:
                        st.error("Access denied: email is not on the Designated Manager allowlist.")
                    elif login_pin.strip() != manager_pin:
                        st.error("Invalid Manager Access PIN.")
                    else:
                        st.session_state.authenticated_manager_email = clean_email
                        st.rerun()

        st.divider()

        if is_manager:
            st.header("⚙️ OR-Tools CP-SAT Controls")
            solve_target_mode = st.radio(
                "Target Workspace for Sidebar Solve:",
                options=["live", "draft"],
                format_func=lambda m: (
                    "🟢 Primary Active Schedule"
                    if m == "live"
                    else "🧪 Draft Sandbox (Private)"
                ),
                key="sidebar_solve_target_radio",
            )
            time_limit = st.slider(
                "Max Solve Time (s)",
                1.0,
                60.0,
                float(st.session_state.config.time_limit_seconds),
                1.0,
            )
            strict_weekly = st.checkbox(
                "Lock Exact W1/W2 Targets",
                value=bool(st.session_state.config.enforce_exact_weekly_targets),
            )
            preserve_existing = st.checkbox(
                "Minimize Changes to Existing Schedule",
                value=bool(st.session_state.config.preserve_existing_schedule),
                help="When enabled, keeps unaffected drivers on their currently assigned vehicles and days, only redistributing shifts needed to balance grounded vehicles using 30-day rolling shift history.",
            )
            anchor_ref = st.checkbox(
                "Anchor Tie-Breaker to Reference Rotation", value=False
            )
            st.session_state["sidebar_anchor_ref"] = bool(anchor_ref)

            st.subheader("🔒 Mid-Cycle Lock / Effective Date")
            lock_options = {0: "Full 2-Week Solve (No Locked Days)"}
            for d_idx, wk_num, d_lbl, iso_dt in cd.day_labels:
                if d_idx > 0:
                    lock_options[d_idx] = (
                        f"Changes on {d_lbl} ({iso_dt}) — Lock Days 0–{d_idx - 1}"
                    )
            cur_freeze = int(st.session_state.config.freeze_before_day_idx)
            if cur_freeze not in lock_options:
                cur_freeze = 0
            selected_freeze_idx = st.selectbox(
                "Effective Date for Fleet / PTO Changes:",
                options=list(lock_options.keys()),
                index=list(lock_options.keys()).index(cur_freeze),
                format_func=lambda k: lock_options[k],
                help="Pick the day a mid-week change happens (e.g. Fri 30th). All days before that date are hard-locked so historical shifts never change.",
            )
            if selected_freeze_idx != st.session_state.config.freeze_before_day_idx:
                updated_cfg = SolverConfig(
                    **{
                        **st.session_state.config.__dict__,
                        "freeze_before_day_idx": int(selected_freeze_idx),
                    }
                )
                updated_fleet = [
                    _set_vehicle_crew_size_attr(
                        VehicleSpec(
                            vehicle_id=v_spec.vehicle_id,
                            status=v_spec.status,
                            shifts_per_day=v_spec.shifts_per_day,
                            grounded_from_day_idx=(
                                _resolve_grounded_from_day_idx(
                                    v_spec.status,
                                    v_spec,
                                    int(selected_freeze_idx),
                                    st.session_state.schedule_result,
                                )
                                if not v_spec.is_active
                                else None
                            ),
                        ),
                        _get_vehicle_crew_size(v_spec),
                    )
                    for v_spec in st.session_state.fleet
                ]
                _persist_and_sync_state(
                    re_solve=False,
                    fleet_updates=updated_fleet,
                    config_update=updated_cfg,
                )

            col1, col2 = st.columns(2)
            with col1:
                if st.button("🚀 Solve Schedule", type="primary", use_container_width=True):
                    updated_cfg = SolverConfig(
                        **{
                            **st.session_state.config.__dict__,
                            "time_limit_seconds": float(time_limit),
                            "enforce_exact_weekly_targets": bool(strict_weekly),
                            "preserve_existing_schedule": bool(preserve_existing),
                            "freeze_before_day_idx": int(selected_freeze_idx),
                        }
                    )
                    if solve_target_mode == "draft":
                        cur_draft_raw = st.session_state.get("draft_payload")
                        base_for_draft = (
                            _deserialize_schedule_result(cur_draft_raw)
                            if cur_draft_raw is not None
                            else deepcopy(st.session_state.schedule_result)
                        )
                        solver = FleetScheduleSolver(
                            fleet=base_for_draft.fleet,
                            drivers=base_for_draft.driver_profiles,
                            system_params=base_for_draft.system_params,
                            cycle_dates=base_for_draft.cycle_dates,
                            config=updated_cfg,
                            previous_result=base_for_draft if preserve_existing else None,
                        )
                        solved_draft = solver.solve(anchor_to_reference=anchor_ref)
                        solved_draft.status = f"DRAFT — {solved_draft.status}"
                        run_async(
                            _save_draft_bundle_to_db(
                                _serialize_schedule_result(
                                    solved_draft,
                                    block_label=f"Draft: {solved_draft.cycle_dates.window_summary}",
                                    notes="Solved in Draft Sandbox",
                                )
                            )
                        )
                        _refresh_session_cache_from_db()
                        st.success(f"Solved in Draft Sandbox ({solved_draft.status})! Open the 🧪 Draft Sandbox tab to fine-tune or publish.")
                        st.rerun()
                    else:
                        _persist_and_sync_state(
                            re_solve=True,
                            anchor_ref=anchor_ref,
                            config_update=updated_cfg,
                        )
                        res_solve = st.session_state.schedule_result
                        if "INFEASIBLE" in res_solve.status:
                            st.error(
                                "No feasible schedule found! Check if you have enough available drivers on every day to cover all Active vehicles."
                            )
                        else:
                            st.success(f"Solved ({res_solve.status}) & saved to PostgreSQL!")
                            st.rerun()

            with col2:
                if st.button("🔄 Factory Reset", use_container_width=True):
                    run_async(reset_persistent_app_state())
                    for k in list(st.session_state.keys()):
                        del st.session_state[k]
                    st.rerun()

            st.divider()
            st.subheader("📥 Import Edited Excel Schedule (.xlsx)")
            uploaded_xlsx = st.file_uploader(
                "Upload Edited `.xlsx` (Call-Outs / Shift Swaps):",
                type=["xlsx"],
                key="sidebar_xlsx_uploader",
            )
            import_dest = st.radio(
                "Import Destination:",
                options=["live", "draft", "stack"],
                format_func=lambda x: (
                    "🟢 Replace Live Active Schedule"
                    if x == "live"
                    else ("🧪 Load into Draft Sandbox" if x == "draft" else "➕ Stack on Top of Active Schedule")
                ),
                key="sidebar_xlsx_dest",
            )
            sync_import_to_archive = st.checkbox(
                "Also Save to Past Archive & Sync 30-Day Shifts",
                value=True,
                key="sidebar_sync_import_archive",
            )
            if uploaded_xlsx is not None:
                if st.button("✅ Apply Imported Excel Schedule", type="primary", use_container_width=True):
                    try:
                        imported_res = import_schedule_from_excel(
                            uploaded_xlsx.getvalue(),
                            base_fleet=st.session_state.fleet,
                            base_drivers=st.session_state.drivers,
                            base_system_params=st.session_state.system_params,
                            base_cycle_dates=st.session_state.cycle_dates,
                            base_config=st.session_state.config,
                        )
                        imp_label = f"Cycle: {imported_res.cycle_dates.window_summary}"
                        if import_dest == "draft":
                            imported_res.status = f"DRAFT (Imported from {uploaded_xlsx.name})"
                            run_async(
                                _save_draft_bundle_to_db(
                                    _serialize_schedule_result(
                                        imported_res,
                                        block_label=f"Draft: {imported_res.cycle_dates.window_summary}",
                                        notes=f"Imported from {uploaded_xlsx.name}",
                                    )
                                )
                            )
                            _refresh_session_cache_from_db()
                            st.success(f"Loaded `{uploaded_xlsx.name}` into the 🧪 Draft Sandbox!")
                        elif import_dest == "stack":
                            _add_or_update_stacked_schedule_block(
                                imported_res,
                                block_label=imp_label,
                                notes=f"Imported from {uploaded_xlsx.name} and stacked",
                            )
                            st.success(f"Stacked `{uploaded_xlsx.name}` ({imp_label}) onto the live schedule!")
                        else:
                            _apply_imported_excel_schedule(
                                imported_res,
                                also_archive_and_sync_history=sync_import_to_archive,
                                archive_label=imp_label,
                                archive_notes=f"Imported from edited Excel ({uploaded_xlsx.name}) with call-out/shift-pickup updates.",
                            )
                            st.success(
                                f"Imported `{uploaded_xlsx.name}` ({len(imported_res.assignments)} shifts) and updated PostgreSQL!"
                            )
                        st.rerun()
                    except Exception as exc:
                        st.error(f"Could not import Excel file: {exc}")

            st.divider()
            st.subheader("💾 Save to Past Schedule Archive")
            archive_label = st.text_input(
                "Cycle Name", value=f"Cycle: {cd.window_summary}"
            )
            archive_notes = st.text_input(
                "Archive Notes", value="Completed 2-week rotation"
            )
            if st.button("📌 Save Current Schedule to History", use_container_width=True):
                rec = archive_current_schedule_sync(
                    st.session_state.schedule_result,
                    cycle_label=archive_label,
                    notes=archive_notes,
                )
                run_async(
                    _save_archive_snapshot_to_db(
                        rec.record_id,
                        st.session_state.schedule_result,
                        archive_label,
                        archive_notes,
                    )
                )
                _refresh_session_cache_from_db()
                st.success(f"Saved '{archive_label}' (with full 14-day schedule snapshot) to history database!")
            st.divider()
        else:
            anchor_ref = False
            st.session_state["sidebar_anchor_ref"] = False

        st.subheader("📤 Download Schedule (.xlsx)")
        if len(published_blocks) > 1:
            dl_blk_idx = st.selectbox(
                "Select Published Block to Download:",
                options=list(range(len(published_blocks))),
                format_func=lambda i: f"B{i + 1}: {published_blocks[i][2].cycle_dates.window_summary}",
                key="sidebar_dl_block_select",
            )
            dl_res = published_blocks[dl_blk_idx][2]
            dl_fname = f"Seattle_Hub_Schedule_{dl_res.cycle_dates.week1_start.isoformat()}.xlsx"
        else:
            dl_res = st.session_state.schedule_result
            dl_fname = "Seattle_Hub_Driver_Master_and_Individual_Schedules.xlsx"

        excel_bytes = _export_schedule_to_excel_crew_aware(dl_res)
        st.download_button(
            label="⬇️ Download Seattle Hub Schedule (.xlsx)",
            data=excel_bytes,
            file_name=dl_fname,
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            type="primary",
            use_container_width=True,
        )
    return bool(anchor_ref)
