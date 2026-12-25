from __future__ import annotations

import hashlib
import json
import logging
from copy import deepcopy
from typing import Any

import pandas as pd
import streamlit as st
from sqlalchemy.exc import SQLAlchemyError

from src.auth import (
    AuthContext,
    AuthorizationError,
    get_current_auth_context,
    require_manager,
)
from src.database import DatabaseConfigurationError
from src.excel_exporter import _export_schedule_to_excel_crew_aware
from src.excel_importer import import_schedule_from_excel
from src.history_store import (
    _update_historical_record_counts_in_db,
    apply_historical_priority_boosts,
    run_async,
)
from src.models import (
    CycleDateConfig,
    HistoricalCycleRecord,
    ScheduleResult,
    is_worked_driver_lookup_entry,
)
from src.schedule_manager import (
    _activate_schedule_result_as_primary,
    _add_or_update_stacked_schedule_block,
    _apply_imported_excel_schedule,
    _is_summary_only_schedule_result,
    _reconcile_driver_profiles_with_active_roster,
    _refresh_session_cache_from_db,
)
from src.serialization import (
    _reconstruct_schedule_from_history_record,
    _serialize_schedule_result,
)
from src.state_persistence import (
    _persist_and_sync_state,
    _save_draft_bundle_to_db,
)
from src.ui.individual_schedule import _render_individual_driver_schedule_view
from src.ui.master_board import _render_master_schedule_section
from src.ui.sidebar import _compute_schedule_revision_token

logger = logging.getLogger(__name__)


def _compute_past_schedule_revision_token(
    record_id: str,
    res: ScheduleResult,
) -> str:
    """Computes a deterministic revision token for revision-keyed archived `.xlsx` export caching."""
    payload = {
        "record_id": str(record_id),
        "schedule_token": _compute_schedule_revision_token(res),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


@st.cache_data(show_spinner=False, max_entries=32)
def _cached_export_past_schedule_excel_bytes(
    revision_token: str,
    _res: ScheduleResult,
    _auth_context: AuthContext | None = None,
) -> bytes:
    _ = revision_token
    return _export_schedule_to_excel_crew_aware(_res, auth_context=_auth_context)


def _cached_export_past_schedule_excel(
    revision_token: str,
    _res: ScheduleResult,
    *,
    auth_context: AuthContext | None = None,
) -> bytes:
    """Caches archived schedule `.xlsx` export bytes keyed on the schedule revision token."""
    ctx = require_manager(auth_context)
    return _cached_export_past_schedule_excel_bytes(
        revision_token, _res, _auth_context=ctx
    )


_cached_export_past_schedule_excel.clear = (  # type: ignore[attr-defined]
    _cached_export_past_schedule_excel_bytes.clear
)


def _render_past_schedules_tab(
    res: ScheduleResult | None = None,
    cd: CycleDateConfig | None = None,
) -> None:
    """
    Renders the Manager-only `Past Schedules & Priority Boosts` tab allowing managers to:
    1. View entire past schedules alongside targets, variances, and Priority Boost controls.
    2. Make any past schedule the Active Schedule, stack it, or load it into Draft Sandbox.
    """
    auth_ctx = get_current_auth_context()
    if not auth_ctx.is_manager:
        st.error(
            "Dispatch Manager authorization is required to access Past Schedules & Priority Boosts."
        )
        return

    res = res if res is not None else st.session_state.schedule_result
    cd = cd if cd is not None else st.session_state.cycle_dates
    db_degraded = bool(st.session_state.get("db_read_error", False))
    fair_share_benchmark = int(st.session_state.system_params.fair_share_target_avg)

    st.subheader(
        "📜 Past Schedule Archive, Full Schedule Viewer & Priority Boost Engine"
    )

    records: list[HistoricalCycleRecord] = st.session_state.get("history_records", [])
    ext_snapshots: dict[str, dict[str, Any]] = st.session_state.get(
        "archive_snapshots_map", {}
    )

    if not records:
        st.info(
            "No past schedules archived yet. Click '📌 Save Current Schedule to History' in the sidebar."
        )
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
        is_summary_only_archive = _is_summary_only_schedule_result(past_res)

        with sel_col2:
            st.write("")
            rev_token = _compute_past_schedule_revision_token(
                sel_rec.record_id, past_res
            )
            past_xlsx_bytes = _cached_export_past_schedule_excel(
                rev_token, past_res, auth_context=auth_ctx
            )
            st.download_button(
                label="⬇️ Download Past Schedule (.xlsx)",
                data=past_xlsx_bytes,
                file_name=f"Archived_Schedule_{past_cd.week1_start.isoformat()}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                width="stretch",
                key=f"btn_dl_past_{sel_rec.record_id}",
            )

        # Action Bar: Make Active Schedule / Stack / Load into Draft Sandbox
        with st.container(border=True):
            st.markdown(
                f"#### ⚡ Actions for **{sel_rec.cycle_label}** (`{past_cd.window_summary}`)"
            )
            st.caption(f"**Notes:** {sel_rec.notes or 'No notes recorded.'}")
            if is_summary_only_archive:
                st.info(
                    "This archive contains summary shift counts only (no fleet/grid snapshot) "
                    "and cannot be activated, stacked, or loaded into Draft Sandbox."
                )
            action_disabled = db_degraded or is_summary_only_archive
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
                    width="stretch",
                    disabled=action_disabled,
                    key=f"btn_activate_past_{sel_rec.record_id}",
                ):
                    try:
                        if is_summary_only_archive:
                            raise ValueError(
                                "Cannot activate a summary-only archive (no fleet/grid snapshot)."
                            )
                        activated_copy = deepcopy(past_res)
                        activated_copy.status = (
                            f"ACTIVE (Restored from {sel_rec.cycle_label})"
                        )
                        _activate_schedule_result_as_primary(
                            activated_copy,
                            archive_outgoing=auto_arch_cur,
                            outgoing_notes=f"Auto-archived before restoring '{sel_rec.cycle_label}' as active schedule",
                            preserve_active_roster_profiles=True,
                            auth_context=auth_ctx,
                        )
                        st.success(
                            f"Restored **{sel_rec.cycle_label}** (`{past_cd.window_summary}`) as the live Primary Active Schedule!"
                        )
                        st.rerun()
                    except (AuthorizationError, ValueError) as exc:
                        st.error(str(exc))
                    except (
                        SQLAlchemyError,
                        DatabaseConfigurationError,
                        OSError,
                        TimeoutError,
                        RuntimeError,
                    ):
                        logger.exception(
                            "Failed to activate archived schedule %s.",
                            sel_rec.record_id,
                        )
                        st.error(
                            "Unable to activate the selected past schedule right now. Please try again."
                        )
            with act_c2:
                st.caption(
                    "Keep current schedule active and add this 2-week block alongside it:"
                )
                if st.button(
                    "➕ Stack on Top of Current Active Schedule",
                    width="stretch",
                    disabled=action_disabled,
                    key=f"btn_stack_past_{sel_rec.record_id}",
                ):
                    try:
                        if is_summary_only_archive:
                            raise ValueError(
                                "Cannot stack a summary-only archive (no fleet/grid snapshot)."
                            )
                        stacked_copy = deepcopy(past_res)
                        stacked_copy.status = f"ACTIVE BLOCK ({sel_rec.cycle_label})"
                        _add_or_update_stacked_schedule_block(
                            stacked_copy,
                            block_label=sel_rec.cycle_label,
                            notes=sel_rec.notes,
                            auth_context=auth_ctx,
                        )
                        st.success(
                            f"Stacked **{sel_rec.cycle_label}** on top of the active schedule for drivers!"
                        )
                        st.rerun()
                    except (AuthorizationError, ValueError) as exc:
                        st.error(str(exc))
                    except (
                        SQLAlchemyError,
                        DatabaseConfigurationError,
                        OSError,
                        TimeoutError,
                        RuntimeError,
                    ):
                        logger.exception(
                            "Failed to stack archived schedule %s.", sel_rec.record_id
                        )
                        st.error(
                            "Unable to stack the selected past schedule right now. Please try again."
                        )
            with act_c3:
                st.caption(
                    "Load into the private Draft Sandbox to edit dates, vans, or shifts first:"
                )
                if st.button(
                    "🧪 Load into Draft Sandbox to Tinker",
                    width="stretch",
                    disabled=action_disabled,
                    key=f"btn_draft_past_{sel_rec.record_id}",
                ):
                    try:
                        if is_summary_only_archive:
                            raise ValueError(
                                "Cannot load a summary-only archive (no fleet/grid snapshot) into Draft Sandbox."
                            )
                        draft_copy = deepcopy(past_res)
                        active_roster_now = list(st.session_state.get("drivers") or [])
                        if active_roster_now:
                            draft_copy.driver_profiles = (
                                _reconcile_driver_profiles_with_active_roster(
                                    draft_copy,
                                    active_roster_now,
                                    preserve_active_roster_profiles=True,
                                )
                            )
                        draft_copy.status = f"DRAFT (Loaded from {sel_rec.cycle_label})"
                        payload = _serialize_schedule_result(
                            draft_copy,
                            block_label=f"Draft from {sel_rec.cycle_label}",
                            notes=sel_rec.notes,
                        )
                        run_async(
                            _save_draft_bundle_to_db(payload, auth_context=auth_ctx)
                        )
                        _refresh_session_cache_from_db(auth_context=auth_ctx)
                        st.success(
                            f"Loaded **{sel_rec.cycle_label}** into the **🧪 Draft Schedule Sandbox** tab!"
                        )
                        st.rerun()
                    except (AuthorizationError, ValueError) as exc:
                        st.error(str(exc))
                    except (
                        SQLAlchemyError,
                        DatabaseConfigurationError,
                        OSError,
                        TimeoutError,
                        RuntimeError,
                    ):
                        logger.exception(
                            "Failed to load archived schedule %s into Draft.",
                            sel_rec.record_id,
                        )
                        st.error(
                            "Unable to load the selected past schedule into Draft right now. Please try again."
                        )

        # Sub-Tabs to view the ENTIRE Past Schedule + Targets/Variances/Priority Boosts
        hist_sub_master, hist_sub_indiv, hist_sub_boosts = st.tabs(
            [
                f"📅 Past 7-Vehicle Master Schedule ({past_cd.window_summary})",
                f"👤 Past Individual Driver Schedules ({len(past_res.driver_profiles)})",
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
            active_roster_lower = {
                d.name.strip().lower() for d in st.session_state.drivers
            }
            p_driver_names = [
                d.name for d in sorted(past_res.driver_profiles, key=lambda x: x.name)
            ]
            p_sel_col, _ = st.columns([1.2, 2.0])
            with p_sel_col:
                sel_past_driver = st.selectbox(
                    f"Select Driver to View Past 14-Day Schedule ({past_cd.window_summary}):",
                    options=p_driver_names,
                    format_func=lambda n: (
                        n
                        if n.strip().lower() in active_roster_lower
                        else f"{n} (Former)"
                    ),
                    key=f"past_indiv_drv_{sel_rec.record_id}",
                )
            _render_individual_driver_schedule_view(
                past_res,
                sel_past_driver,
                show_manager_metrics=True,
                key_prefix=f"past_hist_indiv_{sel_rec.record_id}",
            )

        with hist_sub_boosts:
            active_roster_map = {
                d.name.strip().lower(): d for d in st.session_state.drivers
            }
            hist_drivers_to_show = list(st.session_state.drivers)
            seen_hist_lower = set(active_roster_map.keys())
            for pd_prof in sorted(past_res.driver_profiles, key=lambda x: x.name):
                low_n = pd_prof.name.strip().lower()
                if low_n not in seen_hist_lower:
                    hist_drivers_to_show.append(pd_prof)
                    seen_hist_lower.add(low_n)

            hist_rows = []
            for d in hist_drivers_to_show:
                is_active_roster = d.name.strip().lower() in active_roster_map
                grid_worked = sum(
                    1
                    for t in range(past_cd.cycle_length_days)
                    if is_worked_driver_lookup_entry(
                        past_res.driver_lookup.get((d.name, t), ("OFF", "—"))
                    )
                )
                past_actual = int(sel_rec.driver_shift_counts.get(d.name, grid_worked))
                past_target = int(sel_rec.driver_targets.get(d.name, d.target_2wk))
                delta = past_actual - past_target
                needs_boost = is_active_roster and (
                    (past_actual < past_target)
                    or (
                        past_actual < fair_share_benchmark
                        and len(d.available_weekdays) >= 5
                    )
                )
                hist_rows.append(
                    {
                        "Driver Name": d.name,
                        "Roster Status": "Active Roster"
                        if is_active_roster
                        else "Former (Removed)",
                        "Shift Type": d.shift_type,
                        "Available Days/Wk": len(d.available_weekdays),
                        "Last 30d Shifts": int(d.last_30_days_shifts),
                        "Past Cycle Shifts Worked": past_actual,
                        "Past Cycle Target": past_target,
                        "Past Variance": delta,
                        "Recommended Next-Cycle Action": (
                            "Former Driver (Removed)"
                            if not is_active_roster
                            else (
                                "⭐ Boost Priority (Under-Scheduled)"
                                if needs_boost
                                else "Standard Priority"
                            )
                        ),
                        "Currently Boosted?": "⭐ Yes"
                        if (is_active_roster and d.priority_boost)
                        else "No",
                    }
                )

            edited_hist_df = st.data_editor(
                pd.DataFrame(hist_rows),
                width="stretch",
                hide_index=True,
                disabled=[
                    "Driver Name",
                    "Roster Status",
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
                    width="stretch",
                    disabled=db_degraded,
                    key=f"btn_save_hist_counts_{sel_rec.record_id}",
                ):
                    try:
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
                                sel_rec.record_id,
                                new_counts,
                                new_targets,
                                sel_rec.notes,
                                auth_context=auth_ctx,
                            )
                        )
                        _refresh_session_cache_from_db(auth_context=auth_ctx)
                        st.success(
                            "Updated historical cycle shift counts and targets in PostgreSQL!"
                        )
                        st.rerun()
                    except (AuthorizationError, ValueError, LookupError) as exc:
                        st.error(str(exc))
                    except (
                        SQLAlchemyError,
                        DatabaseConfigurationError,
                        OSError,
                        TimeoutError,
                        RuntimeError,
                    ):
                        logger.exception(
                            "Failed to save edited historical counts for %s.",
                            sel_rec.record_id,
                        )
                        st.error(
                            "Unable to save historical counts right now. Please try again."
                        )
            with col_b1:
                if st.button(
                    "⚡ Auto-Check 'Priority Boost ⭐' & Sync 30-Day Shifts from Archive",
                    type="primary",
                    width="stretch",
                    disabled=db_degraded,
                    key=f"btn_auto_boost_{sel_rec.record_id}",
                ):
                    try:
                        boosted_drivers = apply_historical_priority_boosts(
                            deepcopy(st.session_state.drivers),
                            sel_rec,
                            fair_share_benchmark=fair_share_benchmark,
                            boost_shift_bonus=1,
                            all_records=records,
                        )
                        _persist_and_sync_state(
                            re_solve=False,
                            driver_updates=boosted_drivers,
                            auth_context=auth_ctx,
                        )
                        st.success(
                            "Updated 'Prior Cycle Shifts', 'Last 30d Shifts', and 'Priority Boost ⭐' in PostgreSQL!"
                        )
                        st.rerun()
                    except (AuthorizationError, ValueError) as exc:
                        st.error(str(exc))
                    except (
                        SQLAlchemyError,
                        DatabaseConfigurationError,
                        OSError,
                        TimeoutError,
                        RuntimeError,
                    ):
                        logger.exception("Failed to apply historical priority boosts.")
                        st.error(
                            "Unable to sync priority boosts right now. Please try again."
                        )
            with col_b2:
                if st.button(
                    "🧹 Clear All Priority Boost Checkboxes",
                    width="stretch",
                    disabled=db_degraded,
                    key=f"btn_clear_boost_{sel_rec.record_id}",
                ):
                    try:
                        cleared_drivers = deepcopy(st.session_state.drivers)
                        for d in cleared_drivers:
                            d.priority_boost = False
                        _persist_and_sync_state(
                            re_solve=False,
                            driver_updates=cleared_drivers,
                            auth_context=auth_ctx,
                        )
                        st.info("Cleared all Priority Boost checkboxes via SQL UPDATE.")
                        st.rerun()
                    except (AuthorizationError, ValueError) as exc:
                        st.error(str(exc))
                    except (
                        SQLAlchemyError,
                        DatabaseConfigurationError,
                        OSError,
                        TimeoutError,
                        RuntimeError,
                    ):
                        logger.exception("Failed to clear priority boosts.")
                        st.error(
                            "Unable to clear priority boosts right now. Please try again."
                        )

    st.divider()
    st.subheader("📥 Import Edited Excel Schedule (.xlsx) & Preview Shift Changes")
    hist_xlsx = st.file_uploader(
        "Select Edited Fleet Hub `.xlsx` Workbook:",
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
                    if is_worked_driver_lookup_entry(
                        res.driver_lookup.get((d.name, t), ("OFF", "—"))
                    )
                )
                new_cnt = sum(
                    1
                    for t in range(preview_res.cycle_dates.cycle_length_days)
                    if is_worked_driver_lookup_entry(
                        preview_res.driver_lookup.get((d.name, t), ("OFF", "—"))
                    )
                )
                delta_cnt = new_cnt - old_cnt
                diff_rows.append(
                    {
                        "Driver Name": d.name,
                        "Shift Type": d.shift_type,
                        "Previous Saved Shifts": old_cnt,
                        "Imported Excel Shifts": new_cnt,
                        "Call-Out / Pick-Up Delta": f"{delta_cnt:+d}"
                        if delta_cnt != 0
                        else "No Change",
                        "2-Wk Target": d.target_2wk,
                        "New Variance vs Target": new_cnt - d.target_2wk,
                    }
                )
            st.dataframe(pd.DataFrame(diff_rows), width="stretch", hide_index=True)

            imp_col1, imp_col2, imp_col3 = st.columns(3)
            with imp_col1:
                if st.button(
                    "✅ Apply to Live Schedule & Update Archive + 30-Day Counts",
                    type="primary",
                    width="stretch",
                    disabled=db_degraded,
                    key="btn_apply_hist_xlsx_all",
                ):
                    _apply_imported_excel_schedule(
                        preview_res,
                        also_archive_and_sync_history=True,
                        archive_label=f"Cycle: {preview_res.cycle_dates.window_summary}",
                        archive_notes=f"Updated from Excel ({hist_xlsx.name}) with call-out and shift-pickup changes.",
                        auth_context=auth_ctx,
                    )
                    st.success(
                        "Applied Excel edits to live schedule, updated archive, and synced 30-day shift totals!"
                    )
                    st.rerun()
            with imp_col2:
                if st.button(
                    "➕ Stack Imported Excel on Top of Current Schedule",
                    width="stretch",
                    disabled=db_degraded,
                    key="btn_stack_hist_xlsx",
                ):
                    try:
                        _add_or_update_stacked_schedule_block(
                            preview_res,
                            block_label=f"Cycle: {preview_res.cycle_dates.window_summary}",
                            notes=f"Imported from {hist_xlsx.name} and stacked",
                            auth_context=auth_ctx,
                        )
                    except (AuthorizationError, ValueError) as exc:
                        st.error(str(exc))
                    else:
                        st.success(
                            f"Stacked imported schedule ({preview_res.cycle_dates.window_summary}) onto live schedule!"
                        )
                        st.rerun()
            with imp_col3:
                if st.button(
                    "🧪 Load Imported Excel into Draft Sandbox",
                    width="stretch",
                    disabled=db_degraded,
                    key="btn_draft_hist_xlsx",
                ):
                    preview_res.status = f"DRAFT (Imported from {hist_xlsx.name})"
                    run_async(
                        _save_draft_bundle_to_db(
                            _serialize_schedule_result(
                                preview_res,
                                block_label=f"Draft from {hist_xlsx.name}",
                                notes="Imported from Excel into Draft Sandbox",
                            ),
                            auth_context=auth_ctx,
                        )
                    )
                    _refresh_session_cache_from_db(auth_context=auth_ctx)
                    st.success(
                        f"Loaded `{hist_xlsx.name}` into the Draft Schedule Sandbox!"
                    )
                    st.rerun()
        except (ValueError, AuthorizationError) as exc:
            st.error(f"Error reading uploaded Excel workbook: {exc}")
        except (
            SQLAlchemyError,
            DatabaseConfigurationError,
            OSError,
            TimeoutError,
            RuntimeError,
        ):
            logger.exception(
                "Failed to read or apply uploaded Excel workbook in Past Schedules tab."
            )
            st.error(
                "Unable to process the uploaded Excel workbook right now. Verify the file and try again."
            )
