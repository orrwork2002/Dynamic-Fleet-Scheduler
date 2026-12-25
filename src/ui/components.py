from __future__ import annotations

import logging
import re
from copy import deepcopy
from datetime import timedelta

import pandas as pd
import streamlit as st
from sqlalchemy.exc import SQLAlchemyError

from src.auth import AuthorizationError, get_current_auth_context
from src.database import DatabaseConfigurationError
from src.email_service import _get_driver_email_map
from src.history_store import run_async
from src.models import (
    SEAT_2_SUFFIX,
    DriverProfile,
    ScheduleResult,
    _get_vehicle_crew_size,
    _is_open_or_unassigned_cell,
    _set_driver_fill_in_attr,
    _set_driver_qualified_attr,
    get_default_driver_email_domain,
)
from src.schedule_block_windows import (
    analyze_published_block_coverage,
    classify_block_role_badge,
)
from src.schedule_manager import (
    _activate_schedule_result_as_primary,
    _add_or_update_stacked_schedule_block,
    _get_published_schedule_blocks,
    _reconcile_driver_profiles_with_active_roster,
    _refresh_session_cache_from_db,
    _remove_stacked_schedule_block,
    build_next_block_schedule_for_stack,
)
from src.serialization import _serialize_schedule_result
from src.state_persistence import (
    _add_new_driver_to_roster_db,
    _remove_driver_from_roster_db,
    _save_draft_bundle_to_db,
    _save_email_settings_and_log_to_db,
)

logger = logging.getLogger(__name__)


def _count_open_slots(result: ScheduleResult) -> int:
    """Counts unfilled/open active vehicle slots in `result` without circular UI imports."""
    count = 0
    for day_idx, _, _, _ in result.cycle_dates.day_labels:
        for shift in ("Morning", "Afternoon"):
            for v_spec in result.fleet:
                if not v_spec.is_active_on_day(day_idx):
                    continue
                c_size = _get_vehicle_crew_size(v_spec, result=result)
                seat_keys = (
                    [shift, f"{shift}{SEAT_2_SUFFIX}"] if c_size == 2 else [shift]
                )
                for s_key in seat_keys:
                    occ = str(
                        result.grid_lookup.get(
                            (day_idx, v_spec.vehicle_id, s_key), "OPEN (Unfilled)"
                        )
                    ).strip()
                    if occ != "GROUNDED" and _is_open_or_unassigned_cell(occ):
                        count += 1
    return count


def _render_driver_roster_add_remove_email_manager(key_suffix: str) -> None:
    """
    Renders an interactive manager panel to:
    1. Add a New Driver to the Roster (with shift type, email, weekday availability, targets & preferred vans).
    2. Remove / Subtract an Existing Driver from the Roster (preserving existing shifts on current, stacked, and historic schedules while revoking their Driver PIN).
    3. Edit Driver Email Addresses in bulk and save to PostgreSQL.
    """
    auth_ctx = get_current_auth_context()
    if not auth_ctx.is_manager:
        st.error(
            "Dispatch Manager authorization is required to manage the driver roster."
        )
        return

    db_degraded = bool(st.session_state.get("db_read_error", False))

    with st.expander(
        "👥 Add / Remove Drivers & Edit Driver Email Directory", expanded=False
    ):
        r_tab_add, r_tab_remove, r_tab_emails = st.tabs(
            [
                "➕ Add New Driver to Roster",
                "➖ Remove Driver from Roster",
                "📧 Edit Driver Email Addresses",
            ]
        )

        with r_tab_add:
            st.caption(
                "Add a new driver to the Fleet Hub roster. They will immediately appear in the "
                "Control Panel, Solver, Individual Schedules, and Shift Swap Portal."
            )
            a_c1, a_c2, a_c3, a_c4, a_c4b, a_c4c = st.columns(
                [1.1, 1.3, 0.9, 0.8, 0.9, 0.85]
            )
            with a_c1:
                new_d_name = st.text_input(
                    "New Driver Name:",
                    placeholder="e.g., Alex M",
                    key=f"add_drv_name_{key_suffix}",
                )
            with a_c2:
                default_domain = get_default_driver_email_domain()
                new_d_email = st.text_input(
                    "Driver Email Address:",
                    placeholder=f"e.g., alex.m@{default_domain}",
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
            with a_c4c:
                new_d_fill_in = st.checkbox(
                    "Fill-In Driver 🔄",
                    value=False,
                    key=f"add_drv_fill_in_{key_suffix}",
                )

            a_c5, a_c6, a_c7, a_c8 = st.columns([1.5, 1.2, 0.8, 0.8])
            day_name_to_idx = {
                "Sun": 0,
                "Mon": 1,
                "Tue": 2,
                "Wed": 3,
                "Thu": 4,
                "Fri": 5,
                "Sat": 6,
            }
            with a_c5:
                new_d_wkdays = st.multiselect(
                    "Available Days of Week (Sun–Sat):",
                    options=list(day_name_to_idx.keys()),
                    default=list(day_name_to_idx.keys()),
                    key=f"add_drv_wkdays_{key_suffix}",
                )
            live_fleet = st.session_state.get("fleet") or (
                st.session_state.schedule_result.fleet
                if st.session_state.get("schedule_result") is not None
                else []
            )
            live_vehicle_ids = [
                v.vehicle_id for v in live_fleet if str(v.vehicle_id).strip()
            ]
            active_vehicle_ids = [
                v.vehicle_id
                for v in live_fleet
                if v.is_active and str(v.vehicle_id).strip()
            ]
            default_pref_vehs = (
                [active_vehicle_ids[0]]
                if active_vehicle_ids
                else ([live_vehicle_ids[0]] if live_vehicle_ids else [])
            )
            with a_c6:
                new_d_prefs = st.multiselect(
                    "Preferred Vehicles (Ranked):",
                    options=live_vehicle_ids,
                    default=default_pref_vehs,
                    key=f"add_drv_prefs_{key_suffix}",
                )
            with a_c7:
                new_d_target2wk = st.number_input(
                    "2-Wk Target Shifts:",
                    min_value=0,
                    max_value=14,
                    value=0 if new_d_fill_in else 8,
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
                disabled=db_degraded,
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
                        is_new_fill_in = bool(new_d_fill_in)
                        t2 = 0 if is_new_fill_in else int(new_d_target2wk)
                        w1_t = 0 if is_new_fill_in else (t2 + 1) // 2
                        w2_t = 0 if is_new_fill_in else t2 // 2
                        eff_min_wkly = (
                            0 if is_new_fill_in else min(3, len(avail_indices))
                        )
                        eff_hard_min_wkly = (
                            0 if is_new_fill_in else max(0, min(2, eff_min_wkly))
                        )
                        eff_priority_boost = (
                            False if is_new_fill_in else bool(new_d_boost)
                        )
                        slug = re.sub(r"[^a-z0-9]", "", clean_name.lower())
                        final_email = (
                            new_d_email.strip()
                            or f"{slug}@{get_default_driver_email_domain()}"
                        )
                        new_prof = _set_driver_fill_in_attr(
                            _set_driver_qualified_attr(
                                DriverProfile(
                                    name=clean_name,
                                    shift_type=new_d_shift,
                                    status="Active",
                                    avail_days_per_wk=len(avail_indices),
                                    min_wkly=eff_min_wkly,
                                    hard_min_wkly=eff_hard_min_wkly,
                                    max_wkly=min(int(new_d_maxwk), len(avail_indices)),
                                    target_2wk=t2,
                                    target_w1=w1_t,
                                    target_w2=w2_t,
                                    preferred_vehicles=list(new_d_prefs)
                                    or list(default_pref_vehs),
                                    available_weekdays=avail_indices,
                                    unavailable_days=[],
                                    require_consecutive_days=False,
                                    min_weekend_days_off=0,
                                    max_consecutive_days=5,
                                    priority_boost=eff_priority_boost,
                                    previous_cycle_shifts=t2,
                                    last_30_days_shifts=t2 * 2,
                                    custom_notes="Added via Driver Roster Manager",
                                ),
                                bool(new_d_two_person_qual),
                            ),
                            is_new_fill_in,
                        )
                        run_async(
                            _add_new_driver_to_roster_db(
                                new_prof,
                                final_email,
                                auth_context=auth_ctx,
                            )
                        )
                        _refresh_session_cache_from_db(auth_context=auth_ctx)
                        st.success(
                            f"Added **{clean_name}** ({new_d_shift}, `{final_email}`) to the roster in PostgreSQL! "
                            "Click **🚀 Solve Schedule** when ready to assign them shifts."
                        )
                        st.rerun()
                    except (AuthorizationError, ValueError) as exc:
                        st.error(f"Could not add driver: {exc}")
                    except (
                        SQLAlchemyError,
                        DatabaseConfigurationError,
                        OSError,
                        TimeoutError,
                        RuntimeError,
                    ):
                        logger.exception(
                            "Failed to add new driver %s to roster.", clean_name
                        )
                        st.error(
                            "Unable to add driver due to a database error. Please try again."
                        )

        with r_tab_remove:
            st.caption(
                "Removing a driver removes them from the active roster for future schedules and solves "
                "and revokes their personal Driver PIN, while keeping their existing shifts on the "
                "current schedule, stacked blocks, and all historic schedules intact."
            )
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
                    disabled=(not confirm_rem) or db_degraded,
                    width="stretch",
                    key=f"btn_rem_drv_{key_suffix}",
                ):
                    if len(cur_driver_names) <= 1:
                        st.error(
                            "Cannot remove the last remaining driver on the roster."
                        )
                    else:
                        try:
                            kept_cnt = run_async(
                                _remove_driver_from_roster_db(
                                    drv_to_remove,
                                    auth_context=auth_ctx,
                                )
                            )
                            _refresh_session_cache_from_db(auth_context=auth_ctx)
                            st.success(
                                f"Removed **{drv_to_remove}** from the active roster and revoked their Driver PIN! "
                                f"Their {kept_cnt} shift(s) on the current schedule, any stacked blocks, "
                                "and all historic schedules remain intact."
                            )
                            st.rerun()
                        except (AuthorizationError, ValueError, LookupError) as exc:
                            st.error(f"Could not remove driver: {exc}")
                        except (
                            SQLAlchemyError,
                            DatabaseConfigurationError,
                            OSError,
                            TimeoutError,
                            RuntimeError,
                        ):
                            logger.exception(
                                "Failed to remove driver %s from roster.", drv_to_remove
                            )
                            st.error(
                                "Unable to remove driver due to a database error. Please try again."
                            )

        with r_tab_emails:
            st.caption(
                "Edit any driver's email address below and click **💾 Save Driver Email Directory** to persist changes in PostgreSQL."
            )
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
                width="stretch",
                hide_index=True,
                disabled=["Driver Name", "Shift Type", "Status"],
                key=f"drv_email_dir_editor_{key_suffix}",
            )
            if st.button(
                "💾 Save Driver Email Directory to PostgreSQL",
                type="primary",
                disabled=db_degraded,
                key=f"btn_save_email_dir_{key_suffix}",
            ):
                updated_emails = dict(cur_email_map)
                for _, row in edited_email_df.iterrows():
                    updated_emails[str(row["Driver Name"])] = str(
                        row["Email Address"]
                    ).strip()
                try:
                    run_async(
                        _save_email_settings_and_log_to_db(
                            custom_emails=updated_emails,
                            auth_context=auth_ctx,
                        )
                    )
                    st.session_state["custom_driver_emails"] = updated_emails
                    st.success("Saved updated Driver Email Directory to PostgreSQL!")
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
                    logger.exception("Failed to save driver email directory.")
                    st.error(
                        "Unable to save driver email directory due to a database error. Please try again."
                    )


def _render_published_blocks_manager_card(key_suffix: str) -> None:
    """Renders an always-visible manager control bar showing all currently published 2-week schedule blocks."""
    auth_ctx = get_current_auth_context()
    if not auth_ctx.is_manager:
        st.error(
            "Dispatch Manager authorization is required to manage published schedule blocks."
        )
        return

    db_degraded = bool(st.session_state.get("db_read_error", False))
    published = _get_published_schedule_blocks()
    coverage_summary = analyze_published_block_coverage(published)
    with st.expander(
        f"📚 Published 2-Week Schedule Blocks Live for Drivers ({len(published)} Active Block{'s' if len(published) != 1 else ''} • {coverage_summary.coverage_label} Visible to Drivers{coverage_summary.short_status_suffix})",
        expanded=True,
    ):
        st.caption(
            "Drivers can view and submit shift swap or open-shift requests for **all** published 2-week blocks listed below."
        )
        if coverage_summary.warning_message:
            st.warning(
                f"⚠️ **{coverage_summary.warning_message}**\n\n"
                "**Safe Remediation:** If you need a backup first, copy into Draft or export Excel "
                "(**🧪 Copy into Draft Sandbox** / Excel export), then select the superseded or conflicting "
                "stacked block below and click **🗑️ Unpublish Stacked Block**."
            )
        b_rows = []
        for idx, (b_id, _b_lbl, b_res, is_prim) in enumerate(published, start=1):
            open_cnt = _count_open_slots(b_res)
            b_rows.append(
                {
                    "Block #": f"Block {idx}",
                    "Role": classify_block_role_badge(
                        b_res.cycle_dates, is_primary=is_prim
                    ),
                    "2-Week Window": b_res.cycle_dates.window_summary,
                    "Week 1 Start": b_id,
                    "Assigned Shifts": len(b_res.assignments),
                    "Open Shifts": open_cnt,
                    "Status": b_res.status,
                }
            )
        st.dataframe(pd.DataFrame(b_rows), width="stretch", hide_index=True)

        latest_blk_res = published[-1][2]
        next_blk_start = latest_blk_res.cycle_dates.week1_start + timedelta(days=14)
        next_blk_end = next_blk_start + timedelta(days=13)
        q_col1, q_col2 = st.columns([1.8, 1.2])
        with q_col1:
            st.caption(
                f"💡 Want to add another 2-week block on top? Next consecutive 2-week window is "
                f"**{next_blk_start.strftime('%b %d, %Y')} – {next_blk_end.strftime('%b %d, %Y')}** "
                f"(Weeks {len(published) * 2 + 1}–{len(published) * 2 + 2})."
            )
        with q_col2:
            if st.button(
                f"➕ Generate & Stack Next 2-Week Block ({next_blk_start.strftime('%b %d')} – {next_blk_end.strftime('%b %d')})",
                type="primary",
                width="stretch",
                disabled=db_degraded,
                key=f"btn_quick_stack_next_{key_suffix}",
            ):
                try:
                    new_stk_res = build_next_block_schedule_for_stack(
                        latest_blk_res,
                        next_blk_start,
                        published_blocks=published,
                        auth_context=auth_ctx,
                    )
                    new_stk_res.status = new_stk_res.status.replace(
                        "DRAFT — ", ""
                    ).replace("DRAFT ", "")
                    stacked_out = _add_or_update_stacked_schedule_block(
                        new_stk_res,
                        block_label=f"Cycle: {new_stk_res.cycle_dates.window_summary}",
                        notes="Generated & stacked via Quick-Stack",
                        auth_context=auth_ctx,
                    )
                    cov_after = analyze_published_block_coverage(
                        _get_published_schedule_blocks()
                    )
                    st.success(
                        f"Stacked **{stacked_out.cycle_dates.window_summary}** on top of your schedule! "
                        f"{cov_after.coverage_label} are now live across all tabs."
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
                    logger.exception("Failed to generate and stack next 2-week block.")
                    st.error(
                        "Unable to generate and stack the next block right now. Please try again."
                    )

        stacked_only = [b for b in published if not b[3]]
        if stacked_only:
            m_col1, m_col2, m_col3, m_col4 = st.columns([1.6, 1.2, 1.1, 1.0])
            stacked_map = {b[0]: b for b in stacked_only}
            with m_col1:
                sel_stk_id = st.selectbox(
                    "Select Stacked Block to Manage:",
                    options=list(stacked_map.keys()),
                    format_func=lambda k: (
                        f"{stacked_map[k][2].cycle_dates.window_summary} ({k})"
                    ),
                    key=f"stk_mgr_select_{key_suffix}",
                )
            with m_col2:
                st.write("")
                st.write("")
                if st.button(
                    "⬆️ Make Primary Active (Archive Old Primary)",
                    type="primary",
                    width="stretch",
                    disabled=db_degraded,
                    key=f"btn_promote_stk_{key_suffix}",
                ):
                    try:
                        target_res = stacked_map[sel_stk_id][2]
                        _activate_schedule_result_as_primary(
                            target_res,
                            archive_outgoing=True,
                            outgoing_notes="Auto-archived when promoting stacked schedule block to Primary",
                            remove_from_stacked_if_present=True,
                            preserve_active_roster_profiles=False,
                            auth_context=auth_ctx,
                        )
                        st.success(
                            f"Promoted **{target_res.cycle_dates.window_summary}** to Primary Active Schedule and archived the prior cycle!"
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
                            "Failed to promote stacked block %s.", sel_stk_id
                        )
                        st.error(
                            "Unable to promote the stacked block right now. Please try again."
                        )
            with m_col3:
                st.write("")
                st.write("")
                if st.button(
                    "🧪 Copy into Draft Sandbox",
                    width="stretch",
                    disabled=db_degraded,
                    key=f"btn_copy_stk_draft_{key_suffix}",
                ):
                    try:
                        target_res = deepcopy(stacked_map[sel_stk_id][2])
                        active_roster_now = list(st.session_state.get("drivers") or [])
                        if active_roster_now:
                            target_res.driver_profiles = (
                                _reconcile_driver_profiles_with_active_roster(
                                    target_res,
                                    active_roster_now,
                                    preserve_active_roster_profiles=False,
                                )
                            )
                        payload = _serialize_schedule_result(
                            target_res,
                            block_label=f"Draft: {target_res.cycle_dates.window_summary}",
                            notes="Copied from stacked block for editing",
                        )
                        run_async(
                            _save_draft_bundle_to_db(payload, auth_context=auth_ctx)
                        )
                        _refresh_session_cache_from_db(auth_context=auth_ctx)
                        st.success(
                            f"Loaded **{target_res.cycle_dates.window_summary}** into the Draft Sandbox!"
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
                            "Failed to copy stacked block %s into Draft.", sel_stk_id
                        )
                        st.error(
                            "Unable to copy the stacked block into Draft right now. Please try again."
                        )
            with m_col4:
                st.write("")
                st.write("")
                if st.button(
                    "🗑️ Unpublish Stacked Block",
                    width="stretch",
                    disabled=db_degraded,
                    key=f"btn_remove_stk_{key_suffix}",
                ):
                    try:
                        _remove_stacked_schedule_block(
                            sel_stk_id, auth_context=auth_ctx
                        )
                        st.info(
                            f"Unpublished stacked block `{sel_stk_id}` from Driver View."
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
                            "Failed to unpublish stacked block %s.", sel_stk_id
                        )
                        st.error(
                            "Unable to unpublish the stacked block right now. Please try again."
                        )
