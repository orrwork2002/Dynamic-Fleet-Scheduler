from __future__ import annotations
import asyncio
import copy
from copy import deepcopy
import datetime as dt
from datetime import date, datetime, timedelta
import html
from typing import Any, Dict, List, Optional, Tuple
import pandas as pd
import streamlit as st
from src.default_data import ALL_VEHICLES, build_control_panel_baseline_result
from src.excel_exporter import _export_schedule_to_excel_crew_aware
from src.guardrails import _evaluate_driver_consecutive_streak
from src.history_store import apply_historical_priority_boosts, run_async
from src.mid_cycle_freeze import (
    compute_crew_aware_scaled_targets,
    extract_locked_cycle_state,
    find_immediately_preceding_published_block,
    resolve_authoritative_lock_source,
    resolve_fleet_grounding_for_mid_cycle,
    sync_locked_days_into_draft_grid,
)
from src.models import (
    MAX_CONSECUTIVE_DAYS_LIMIT,
    OPEN_SHIFT_LABEL,
    SEAT_1_SUFFIX,
    SEAT_2_SUFFIX,
    CycleDateConfig,
    DriverProfile,
    HistoricalCycleRecord,
    ScheduleResult,
    VehicleSpec,
    _get_vehicle_crew_size,
    _is_driver_two_person_qualified,
    _is_open_or_unassigned_cell,
    _normalize_crew_size,
    _parse_shift_and_seat,
    _set_driver_qualified_attr,
    _set_vehicle_crew_size_attr,
    _shift_key_for_seat,
)
from src.schedule_manager import (
    _activate_schedule_result_as_primary,
    _add_or_update_stacked_schedule_block,
    _apply_imported_excel_schedule,
    _get_published_schedule_blocks,
    _refresh_session_cache_from_db,
)
from src.serialization import (
    _deserialize_schedule_result,
    _rebuild_assignments_and_lookups_from_grid,
    _serialize_schedule_result,
)
from src.solver import FleetScheduleSolver
from src.state_persistence import _save_draft_bundle_to_db
from src.ui.components import (
    _render_driver_roster_add_remove_email_manager,
    _render_published_blocks_manager_card,
)
from src.ui.individual_schedule import _render_individual_driver_schedule_view
from src.ui.master_board import _render_master_schedule_section


def _infer_default_mid_cycle_cutoff(cycle_dates: CycleDateConfig) -> int:
    """Returns today's day index (1..13) if `date.today()` falls inside `cycle_dates`, else 0."""
    delta = (date.today() - cycle_dates.week1_start).days
    if 1 <= delta < int(cycle_dates.cycle_length_days):
        return int(delta)
    return 0


def _initialize_new_draft_result(
    mode: str,
    custom_start_date: Optional[date] = None,
    sync_30d_and_boosts: bool = True,
    solve_immediately: bool = True,
) -> Tuple[ScheduleResult, str, str]:
    """
    Creates a new Draft `ScheduleResult`:
    - `mode == 'next_block'`: Sets `week1_start` to 14 days after the latest published block's `week1_start`,
      optionally syncs 30-day rolling counts and Priority Boosts from the current active schedule, and solves.
    - `mode == 'clone_active'`: Deep-copies the current Primary Active Schedule for private tinkering or mid-cycle re-solve.
    """
    published = _get_published_schedule_blocks()
    latest_res = published[-1][2] if published else st.session_state.schedule_result
    primary_res: ScheduleResult = st.session_state.schedule_result

    if mode == "clone_active":
        cloned = deepcopy(primary_res)
        inferred_cutoff = int(cloned.config.freeze_before_day_idx) or _infer_default_mid_cycle_cutoff(
            cloned.cycle_dates
        )
        cloned.config.freeze_before_day_idx = inferred_cutoff
        cloned.config.preserve_existing_schedule = True
        cloned.status = f"DRAFT (Cloned from {primary_res.cycle_dates.window_summary})"
        lbl = f"Draft: {cloned.cycle_dates.window_summary}"
        return cloned, lbl, "Cloned from live active schedule for private fine-tuning / mid-cycle re-solve"

    next_start = custom_start_date or (latest_res.cycle_dates.week1_start + timedelta(days=14))
    draft_cd = CycleDateConfig(week1_start=next_start, cycle_length_days=14)
    draft_fleet = [
        _set_vehicle_crew_size_attr(
            VehicleSpec(
                vehicle_id=v.vehicle_id,
                status=v.status,
                shifts_per_day=v.shifts_per_day,
                grounded_from_day_idx=None,
            ),
            _get_vehicle_crew_size(v),
        )
        for v in deepcopy(st.session_state.fleet)
    ]
    draft_drivers = [
        _set_driver_qualified_attr(deepcopy(d), _is_driver_two_person_qualified(d))
        for d in st.session_state.drivers
    ]
    for d in draft_drivers:
        d.unavailable_days = []

    if sync_30d_and_boosts:
        shift_counts = {
            d.name: sum(
                1
                for t in range(latest_res.cycle_dates.cycle_length_days)
                if latest_res.driver_lookup.get((d.name, t), ("OFF", "—"))[0] != "OFF"
            )
            for d in draft_drivers
        }
        targets_map = {d.name: d.target_2wk for d in draft_drivers}
        synthetic_rec = HistoricalCycleRecord(
            record_id="temp-latest",
            cycle_label=f"Cycle: {latest_res.cycle_dates.window_summary}",
            saved_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            driver_shift_counts=shift_counts,
            driver_targets=targets_map,
            grid_lookup_serialized={},
            notes="",
        )
        all_hist = [synthetic_rec] + list(st.session_state.get("history_records", []))
        draft_drivers = apply_historical_priority_boosts(
            draft_drivers,
            synthetic_rec,
            fair_share_benchmark=int(st.session_state.system_params.fair_share_target_avg),
            boost_shift_bonus=1,
            all_records=all_hist,
        )

    draft_cfg = deepcopy(st.session_state.config)
    draft_cfg.freeze_before_day_idx = 0
    draft_cfg.preserve_existing_schedule = False

    if solve_immediately:
        solver = FleetScheduleSolver(
            fleet=draft_fleet,
            drivers=draft_drivers,
            system_params=deepcopy(st.session_state.system_params),
            cycle_dates=draft_cd,
            config=draft_cfg,
            previous_result=None,
        )
        solver.preceding_published_block = find_immediately_preceding_published_block(draft_cd, published)
        draft_res = solver.solve(anchor_to_reference=False)
        draft_res.status = f"DRAFT — {draft_res.status}"
    else:
        draft_res = build_control_panel_baseline_result(
            draft_fleet,
            draft_drivers,
            deepcopy(st.session_state.system_params),
            draft_cd,
            draft_cfg,
        )
        draft_res.status = "DRAFT (Baseline — Click Solve to Optimize)"

    lbl = f"Upcoming Cycle Draft: {draft_cd.window_summary}"
    return draft_res, lbl, "Created in Draft Sandbox (Hidden from Drivers until Published)"


def _render_draft_sandbox_tab() -> None:
    """
    Renders the `🧪 Draft Schedule Sandbox (Create & Fine-Tune)` tab with Mid-Cycle Freeze Lock
    enforcement, Cumulative Cycle Shift Accounting, and Read-Only Frozen Day protection.
    """
    st.markdown(
        """
        <div class="block-banner-card draft">
            <div>
                <div class="block-banner-title">🧪 Private Draft Schedule Sandbox — Invisible to Drivers Until You Publish</div>
                <div class="block-banner-sub">Create a new 2-week block or clone the active cycle for a mid-cycle re-solve, lock completed past days, adjust fleet groundings & PTO, and fine-tune shifts before publishing.</div>
            </div>
            <span class="hub-pill hub-pill-draft">🔒 Manager Sandbox Mode</span>
        </div>
        """,
        unsafe_allow_html=True,
    )

    _render_published_blocks_manager_card(key_suffix="draft_tab")

    draft_payload: Optional[Dict[str, Any]] = st.session_state.get("draft_payload")
    published = _get_published_schedule_blocks()
    primary_res: ScheduleResult = st.session_state.schedule_result

    # --------------------------------------------------------------------------
    # Step 1: Initialize / Reset Draft Schedule
    # --------------------------------------------------------------------------
    with st.container(border=True):
        st.markdown("#### 1️⃣ Initialize or Load a Draft Schedule")
        latest_pub_res = published[-1][2] if published else primary_res
        suggested_next_start = latest_pub_res.cycle_dates.week1_start + timedelta(days=14)

        init_c1, init_c2, init_c3, init_c4 = st.columns([1.15, 1.3, 1.15, 1.1])
        with init_c1:
            next_start_input = st.date_input(
                "New Draft Week 1 Start (Sunday):",
                value=suggested_next_start,
                key="draft_init_start_date",
            )
        with init_c2:
            sync_30d_chk = st.checkbox(
                "Auto-Sync 30-Day Shifts & Priority Boosts from Current Cycle",
                value=True,
                key="draft_init_sync_30d",
            )
            solve_on_init_chk = st.checkbox(
                "Run CP-SAT Solver Immediately on Creation",
                value=True,
                key="draft_init_solve_now",
            )
        with init_c3:
            st.write("")
            if st.button(
                "✨ Create New 2-Week Draft",
                type="primary",
                use_container_width=True,
                key="btn_create_new_draft",
            ):
                new_draft_res, lbl, notes = _initialize_new_draft_result(
                    mode="next_block",
                    custom_start_date=next_start_input,
                    sync_30d_and_boosts=sync_30d_chk,
                    solve_immediately=solve_on_init_chk,
                )
                payload = _serialize_schedule_result(new_draft_res, block_label=lbl, notes=notes)
                run_async(_save_draft_bundle_to_db(payload))
                _refresh_session_cache_from_db()
                st.success(f"Created new Draft schedule for **{new_draft_res.cycle_dates.window_summary}**!")
                st.rerun()
        with init_c4:
            st.write("")
            if st.button(
                "📋 Clone Current Live Schedule into Draft",
                use_container_width=True,
                key="btn_clone_active_to_draft",
            ):
                cloned_res, lbl, notes = _initialize_new_draft_result(mode="clone_active")
                payload = _serialize_schedule_result(cloned_res, block_label=lbl, notes=notes)
                run_async(_save_draft_bundle_to_db(payload))
                _refresh_session_cache_from_db()
                st.success(
                    f"Cloned active schedule (**{cloned_res.cycle_dates.window_summary}**) into Draft Sandbox!"
                )
                st.rerun()

    if draft_payload is None:
        st.info(
            "👆 **No active draft in the sandbox yet.** Click **✨ Create New 2-Week Draft** (or **📋 Clone Current Live Schedule into Draft**, or load any Past Schedule from the **📜 Past Schedules** tab) to begin tinkering!"
        )
        return

    draft_res = _deserialize_schedule_result(
        draft_payload,
        fallback_fleet=st.session_state.fleet,
        fallback_drivers=st.session_state.drivers,
    )
    draft_cd = draft_res.cycle_dates
    draft_label = str(draft_payload.get("block_label") or f"Draft: {draft_cd.window_summary}")
    draft_notes = str(draft_payload.get("notes") or "")
    active_freeze_cutoff = max(
        0, min(int(draft_res.config.freeze_before_day_idx), int(draft_cd.cycle_length_days))
    )

    # Resolve authoritative published schedule for mid-cycle lock enforcement
    lock_source_res = resolve_authoritative_lock_source(
        draft_cycle_dates=draft_cd,
        published_blocks=published,
        primary_result=primary_res,
        fallback_result=draft_res,
    )
    preceding_pub_block = find_immediately_preceding_published_block(draft_cd, published)
    locked_state = extract_locked_cycle_state(
        lock_source=lock_source_res,
        fleet=draft_res.fleet,
        drivers=draft_res.driver_profiles,
        num_days=int(draft_cd.cycle_length_days),
        freeze_before_day_idx=active_freeze_cutoff,
        preceding_block=preceding_pub_block,
    )

    # --------------------------------------------------------------------------
    # Step 2: Publish / Stack / Discard Action Bar
    # --------------------------------------------------------------------------
    with st.container(border=True):
        st.markdown(
            f"#### 🚀 Publish or Stack Draft: **{html.escape(draft_cd.window_summary)}** (`{html.escape(draft_res.status)}`)",
            unsafe_allow_html=True,
        )
        if active_freeze_cutoff > 0:
            cutoff_lbl = draft_cd.day_labels[active_freeze_cutoff - 1][2]
            cutoff_iso = draft_cd.day_labels[active_freeze_cutoff - 1][3]
            st.info(
                f"🔒 **Mid-Cycle Freeze Active (`freeze_before_day_idx = {active_freeze_cutoff}`):** "
                f"Days `0–{active_freeze_cutoff - 1}` (through **{cutoff_lbl}, {cutoff_iso}**) are locked from the published schedule and counted toward all 7–9 shift cycle targets and $>6$ consecutive-day rest guardrails."
            )

        p_col1, p_col2, p_col3, p_col4 = st.columns([1.35, 1.45, 0.95, 0.75])
        with p_col1:
            archive_before_replace = st.checkbox(
                "Auto-archive outgoing primary schedule when replacing",
                value=True,
                key="draft_pub_archive_prev",
            )
            if st.button(
                "🟢 Publish as Primary Active Schedule (Replace Current)",
                type="primary",
                use_container_width=True,
                key="btn_publish_draft_replace",
            ):
                draft_res.status = draft_res.status.replace("DRAFT — ", "").replace("DRAFT ", "")
                _activate_schedule_result_as_primary(
                    draft_res,
                    archive_outgoing=archive_before_replace,
                    outgoing_notes="Auto-archived when publishing new Draft Schedule as Primary",
                )
                st.success(
                    f"Published **{draft_cd.window_summary}** as the new Primary Active Schedule!"
                )
                st.rerun()
        with p_col2:
            st.caption(
                "Keep the current 2-week schedule active AND add this 2-week block on top so drivers can view & swap shifts across both:"
            )
            if st.button(
                "➕ Publish & Stack on Top of Current Schedule (Multi-Week Live)",
                type="primary",
                use_container_width=True,
                key="btn_publish_draft_stack",
            ):
                clean_res = deepcopy(draft_res)
                clean_res.status = clean_res.status.replace("DRAFT — ", "").replace("DRAFT ", "")
                stacked_out = _add_or_update_stacked_schedule_block(
                    clean_res,
                    block_label=f"Cycle: {clean_res.cycle_dates.window_summary}",
                    notes=draft_notes or "Published as stacked 2-week block from Draft Sandbox",
                )
                st.success(
                    f"Stacked **{stacked_out.cycle_dates.window_summary}** on top of the active schedule! Drivers can now view and request swaps across all {len(_get_published_schedule_blocks()) * 2} published weeks."
                )
                st.rerun()
        with p_col3:
            st.write("")
            draft_xlsx_bytes = _export_schedule_to_excel_crew_aware(draft_res)
            st.download_button(
                label="⬇️ Download Draft (.xlsx)",
                data=draft_xlsx_bytes,
                file_name=f"Draft_Seattle_Hub_Schedule_{draft_cd.week1_start.isoformat()}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                use_container_width=True,
                key="btn_download_draft_xlsx",
            )
        with p_col4:
            st.write("")
            if st.button("🗑️ Discard Draft", use_container_width=True, key="btn_discard_draft"):
                run_async(_save_draft_bundle_to_db(None))
                _refresh_session_cache_from_db()
                st.info("Cleared Draft Sandbox.")
                st.rerun()

    # --------------------------------------------------------------------------
    # Step 3: Draft Configuration, Solver & Manual Shift Fine-Tuner Sub-Tabs
    # --------------------------------------------------------------------------
    d_sub_tinker, d_sub_solver, d_sub_master, d_sub_indiv, d_sub_scorecard = st.tabs(
        [
            "🎯 Manual Shift Fine-Tuner (Edit Cells & Swap Slots)",
            "⚙️ Draft Fleet, PTO & CP-SAT Solver",
            "📅 Preview Draft Master Board",
            "👤 Preview Draft Individual Schedules (18)",
            "📊 Draft Target & Variance Scorecard",
        ]
    )

    with d_sub_tinker:
        st.markdown("##### 🎯 Fine-Tune Individual Shift Assignments in Draft (No Re-Solve Required)")
        if active_freeze_cutoff > 0:
            st.warning(
                f"🔒 **Read-Only Past Days:** Days `0–{active_freeze_cutoff - 1}` are frozen by the mid-cycle cutoff (`freeze_before_day_idx = {active_freeze_cutoff}`). "
                f"Only mutable days (`Day {active_freeze_cutoff}+`) can be edited or swapped unless you lower the cutoff in **⚙️ Draft Fleet, PTO & CP-SAT Solver**."
            )
        else:
            st.caption(
                "Directly assign any driver (or `★ OPEN (Unfilled)` / `— GROUNDED`) to a specific vehicle and shift slot, or swap two slots inside the Draft before publishing."
            )
        t_left, t_right = st.columns(2)

        with t_left:
            with st.container(border=True):
                st.markdown("**✏️ Single-Slot Assignment Editor**")
                day_choices = {
                    day_idx: (
                        f"🔒 Day {day_idx}: {day_lbl} (W{wk_num}, {iso_dt}) [FROZEN]"
                        if day_idx < active_freeze_cutoff
                        else f"Day {day_idx}: {day_lbl} (W{wk_num}, {iso_dt})"
                    )
                    for day_idx, wk_num, day_lbl, iso_dt in draft_cd.day_labels
                }
                default_edit_day_idx = min(active_freeze_cutoff, len(day_choices) - 1)
                sel_edit_day = st.selectbox(
                    "1. Select Day:",
                    options=list(day_choices.keys()),
                    index=default_edit_day_idx,
                    format_func=lambda k: day_choices[k],
                    key="draft_cell_day",
                )
                is_selected_day_frozen = sel_edit_day < active_freeze_cutoff

                c_shf, c_veh = st.columns(2)
                with c_veh:
                    sel_edit_veh = st.selectbox(
                        "2. Vehicle #:",
                        options=[v.vehicle_id for v in draft_res.fleet],
                        format_func=lambda vid: (
                            f"👥 Van {vid} (2-Crew)"
                            if _get_vehicle_crew_size(vid, result=draft_res) == 2
                            else f"Van {vid}"
                        ),
                        key="draft_cell_veh",
                    )
                with c_shf:
                    draft_shift_opts = (
                        ["Morning", f"Morning{SEAT_2_SUFFIX}", "Afternoon", f"Afternoon{SEAT_2_SUFFIX}"]
                        if _get_vehicle_crew_size(sel_edit_veh, result=draft_res) == 2
                        else ["Morning", "Afternoon"]
                    )
                    sel_edit_shift = st.selectbox(
                        "3. Shift Window / Seat:",
                        options=draft_shift_opts,
                        format_func=lambda s: (
                            f"{s} (Seat 1)"
                            if (s in ("Morning", "Afternoon") and len(draft_shift_opts) == 4)
                            else s
                        ),
                        key="draft_cell_shift",
                    )

                cur_occ = draft_res.grid_lookup.get(
                    (sel_edit_day, sel_edit_veh, sel_edit_shift), OPEN_SHIFT_LABEL
                )
                st.info(
                    f"**Current Slot Occupant:** `{cur_occ}` on **{day_choices[sel_edit_day]}** • **{sel_edit_shift}** • **Van {sel_edit_veh}**"
                )

                occupant_options = [OPEN_SHIFT_LABEL, "GROUNDED"] + [
                    d.name for d in draft_res.driver_profiles
                ]
                draft_blk_tuple = [(draft_cd.week1_start.isoformat(), draft_label, draft_res, False)]

                def _format_draft_occ(opt: str) -> str:
                    if opt == OPEN_SHIFT_LABEL:
                        return "★ OPEN (Unfilled Shift Slot)"
                    if opt == "GROUNDED":
                        return "— GROUNDED (Vehicle Offline)"
                    d_prof = next((d for d in draft_res.driver_profiles if d.name == opt), None)
                    cur_shf, cur_v = draft_res.driver_lookup.get((opt, sel_edit_day), ("OFF", "—"))
                    avail_ok = (
                        d_prof is not None
                        and ((sel_edit_day % 7) in d_prof.available_weekdays)
                        and (sel_edit_day not in d_prof.unavailable_days)
                    )
                    qual_badge = (
                        " • 👥 2-Crew Qualified"
                        if (d_prof and _is_driver_two_person_qualified(d_prof, result=draft_res))
                        else (
                            " • 🚫 Not 2-Crew Qualified"
                            if _get_vehicle_crew_size(sel_edit_veh, result=draft_res) == 2
                            else ""
                        )
                    )
                    shf_tag = f"{d_prof.shift_type}{qual_badge}" if d_prof else ""
                    max_s, _ = _evaluate_driver_consecutive_streak(
                        opt,
                        draft_blk_tuple,
                        target_block_week_of=draft_cd.week1_start.isoformat(),
                        extra_work_days_in_target=[sel_edit_day],
                    )
                    streak_warn = (
                        f" 🚨 [{max_s}d Consecutive Streak (>6d!)]"
                        if max_s > MAX_CONSECUTIVE_DAYS_LIMIT
                        else ""
                    )
                    if cur_shf != "OFF":
                        return f"👤 {opt} ({shf_tag}) — ⚠️ Working {cur_shf} Van {cur_v} today{streak_warn}"
                    if not avail_ok:
                        return f"👤 {opt} ({shf_tag}) — 🚫 Marked Unavailable/PTO today{streak_warn}"
                    return f"👤 {opt} ({shf_tag}) — 🟢 Off & Available today{streak_warn}"

                default_occ_idx = (
                    occupant_options.index(cur_occ) if cur_occ in occupant_options else 0
                )
                new_occ_val = st.selectbox(
                    "4. New Driver / Status for This Slot:",
                    options=occupant_options,
                    index=default_occ_idx,
                    format_func=_format_draft_occ,
                    disabled=is_selected_day_frozen,
                    key="draft_cell_new_occ",
                )

                if st.button(
                    "🔒 Day Frozen by Mid-Cycle Cutoff"
                    if is_selected_day_frozen
                    else "✅ Apply Slot Change to Draft",
                    type="primary",
                    use_container_width=True,
                    disabled=is_selected_day_frozen,
                    key="btn_apply_draft_cell",
                ):
                    grid_mut = dict(draft_res.grid_lookup)
                    if new_occ_val not in (OPEN_SHIFT_LABEL, "GROUNDED"):
                        for (t_k, v_k, s_k), occ_k in list(grid_mut.items()):
                            if (
                                t_k == sel_edit_day
                                and occ_k == new_occ_val
                                and (v_k != sel_edit_veh or s_k != sel_edit_shift)
                            ):
                                grid_mut[(t_k, v_k, s_k)] = OPEN_SHIFT_LABEL
                    grid_mut[(sel_edit_day, sel_edit_veh, sel_edit_shift)] = new_occ_val
                    assignments, clean_grid, driver_lookup = _rebuild_assignments_and_lookups_from_grid(
                        grid_mut, draft_res.fleet, draft_res.driver_profiles, draft_cd
                    )
                    draft_res.assignments = assignments
                    draft_res.grid_lookup = clean_grid
                    draft_res.driver_lookup = driver_lookup
                    draft_res.status = "DRAFT (Manually Fine-Tuned)"
                    updated_payload = _serialize_schedule_result(
                        draft_res, block_label=draft_label, notes=draft_notes
                    )
                    run_async(_save_draft_bundle_to_db(updated_payload))
                    _refresh_session_cache_from_db()
                    st.success(
                        f"Updated **{day_choices[sel_edit_day]} • {sel_edit_shift} • Van {sel_edit_veh}** → **{new_occ_val}** in Draft!"
                    )
                    st.rerun()

        with t_right:
            with st.container(border=True):
                st.markdown("**⇄ Quick 2-Slot Swap Inside Draft (Unlocked Days Only)**")
                all_active_draft_slots: List[Tuple[int, str, str, str]] = []
                for day_idx, wk_num, day_lbl, iso_dt in draft_cd.day_labels:
                    if day_idx < active_freeze_cutoff:
                        continue
                    for shf in ("Morning", "Afternoon"):
                        for v_spec in draft_res.fleet:
                            if not v_spec.is_active_on_day(day_idx):
                                continue
                            c_size = _get_vehicle_crew_size(v_spec, result=draft_res)
                            s_keys = [shf, f"{shf}{SEAT_2_SUFFIX}"] if c_size == 2 else [shf]
                            for s_k in s_keys:
                                occ = draft_res.grid_lookup.get(
                                    (day_idx, v_spec.vehicle_id, s_k), OPEN_SHIFT_LABEL
                                )
                                if occ != "GROUNDED":
                                    disp = f"Day {day_idx} ({day_lbl}, {iso_dt}) • {s_k} • Van {v_spec.vehicle_id} — [{occ}]"
                                    all_active_draft_slots.append(
                                        (day_idx, v_spec.vehicle_id, s_k, disp)
                                    )

                if all_active_draft_slots:
                    slot_a_idx = st.selectbox(
                        "Slot A:",
                        options=list(range(len(all_active_draft_slots))),
                        format_func=lambda i: all_active_draft_slots[i][3],
                        key="draft_swap_slot_a",
                    )
                    slot_b_idx = st.selectbox(
                        "Slot B:",
                        options=list(range(len(all_active_draft_slots))),
                        index=min(1, len(all_active_draft_slots) - 1),
                        format_func=lambda i: all_active_draft_slots[i][3],
                        key="draft_swap_slot_b",
                    )
                    if st.button(
                        "⇄ Swap Slot A & Slot B in Draft",
                        type="primary",
                        use_container_width=True,
                        key="btn_swap_draft_slots",
                    ):
                        da, va, sa, _ = all_active_draft_slots[slot_a_idx]
                        db_idx, vb, sb, _ = all_active_draft_slots[slot_b_idx]
                        grid_mut = dict(draft_res.grid_lookup)
                        occ_a = grid_mut.get((da, va, sa), OPEN_SHIFT_LABEL)
                        occ_b = grid_mut.get((db_idx, vb, sb), OPEN_SHIFT_LABEL)
                        grid_mut[(da, va, sa)] = occ_b
                        grid_mut[(db_idx, vb, sb)] = occ_a
                        assignments, clean_grid, driver_lookup = (
                            _rebuild_assignments_and_lookups_from_grid(
                                grid_mut, draft_res.fleet, draft_res.driver_profiles, draft_cd
                            )
                        )
                        draft_res.assignments = assignments
                        draft_res.grid_lookup = clean_grid
                        draft_res.driver_lookup = driver_lookup
                        draft_res.status = "DRAFT (Manually Fine-Tuned)"
                        updated_payload = _serialize_schedule_result(
                            draft_res, block_label=draft_label, notes=draft_notes
                        )
                        run_async(_save_draft_bundle_to_db(updated_payload))
                        _refresh_session_cache_from_db()
                        st.success(
                            f"Swapped **{occ_a}** (Van {va}) ⇄ **{occ_b}** (Van {vb}) in Draft!"
                        )
                        st.rerun()
                else:
                    st.info("All days in this cycle are currently frozen. Lower the freeze cutoff to swap slots.")

    with d_sub_solver:
        st.markdown(
            "##### ⚙️ Edit Draft Cycle Dates, Mid-Cycle Freeze Cutoff, Fleet Status, Driver Targets/PTO & Run CP-SAT Solver"
        )
        sc1, sc2 = st.columns([1.25, 1.0])
        with sc2:
            new_draft_start = st.date_input(
                "Draft Week 1 Start Date (Sunday):",
                value=draft_cd.week1_start,
                key="draft_edit_week1_start",
            )
            preview_draft_cd = CycleDateConfig(week1_start=new_draft_start, cycle_length_days=14)

            freeze_options: Dict[int, str] = {
                0: "0 — No Freeze (Optimize Full 14-Day Cycle)"
            }
            for d_idx, wk_num, d_lbl, iso_dt in preview_draft_cd.day_labels:
                if d_idx > 0:
                    prev_lbl = preview_draft_cd.day_labels[d_idx - 1][2]
                    freeze_options[d_idx] = (
                        f"Day {d_idx} ({d_lbl}, {iso_dt}) — Lock Days 0–{d_idx - 1} (thru {prev_lbl})"
                    )
            freeze_options[14] = "14 — Lock Entire 14-Day Cycle (Days 0–13 Frozen)"

            fc_col1, fc_col2 = st.columns([1.65, 0.85])
            with fc_col2:
                st.write("")
                if st.button(
                    "📅 Cutoff = Today",
                    use_container_width=True,
                    key="btn_draft_cutoff_today",
                ):
                    inferred = _infer_default_mid_cycle_cutoff(preview_draft_cd)
                    st.session_state["draft_freeze_cutoff_select"] = inferred
                    draft_res.config.freeze_before_day_idx = inferred
                    synced = sync_locked_days_into_draft_grid(draft_res, lock_source_res, inferred)
                    run_async(
                        _save_draft_bundle_to_db(
                            _serialize_schedule_result(
                                synced, block_label=draft_label, notes=draft_notes
                            )
                        )
                    )
                    _refresh_session_cache_from_db()
                    st.rerun()

            with fc_col1:
                sel_freeze_cutoff = st.selectbox(
                    "🔒 Mid-Cycle Re-Optimization Cutoff (`freeze_before_day_idx`):",
                    options=list(freeze_options.keys()),
                    index= list(freeze_options.keys()).index(active_freeze_cutoff)
                    if active_freeze_cutoff in freeze_options
                    else 0,
                    format_func=lambda k: freeze_options[k],
                    key="draft_freeze_cutoff_select",
                )

            pull_locked_from_published = st.checkbox(
                "Pull Locked Past Days (< Cutoff) from Published Active Schedule",
                value=True,
                disabled=(sel_freeze_cutoff == 0),
                key="draft_pull_locked_from_pub_chk",
            )
            draft_solve_time = st.slider(
                "Draft CP-SAT Max Solve Time (s)",
                1.0,
                60.0,
                float(draft_res.config.time_limit_seconds),
                1.0,
                key="draft_solve_time_slider",
            )
            draft_strict_wk = st.checkbox(
                "Lock Exact W1/W2 Weekly Split in Draft",
                value=bool(draft_res.config.enforce_exact_weekly_targets),
                key="draft_strict_wk_chk",
            )
            draft_preserve = st.checkbox(
                "Minimize Changes to Unlocked Draft Assignments (d >= Cutoff)",
                value=bool(draft_res.config.preserve_existing_schedule) or (sel_freeze_cutoff > 0),
                key="draft_preserve_chk",
            )

        with sc1:
            g_day_options = ["Auto (Freeze Cutoff)"] + [
                f"Day {idx} ({lbl})" for idx, _, lbl, _ in preview_draft_cd.day_labels
            ]
            draft_fleet_rows = []
            for v in draft_res.fleet:
                if v.is_active:
                    g_from_str = "Auto (Freeze Cutoff)"
                elif v.grounded_from_day_idx is not None and 0 <= int(v.grounded_from_day_idx) < 14:
                    g_idx = int(v.grounded_from_day_idx)
                    g_lbl = preview_draft_cd.day_labels[g_idx][2]
                    g_from_str = f"Day {g_idx} ({g_lbl})"
                elif sel_freeze_cutoff > 0:
                    g_lbl = preview_draft_cd.day_labels[min(sel_freeze_cutoff, 13)][2]
                    g_from_str = f"Day {min(sel_freeze_cutoff, 13)} ({g_lbl})"
                else:
                    g_from_str = "Day 0 (Sun 25th)" if preview_draft_cd.day_labels else "Auto (Freeze Cutoff)"

                draft_fleet_rows.append(
                    {
                        "Vehicle ID": v.vehicle_id,
                        "Status": v.status,
                        "Grounded From Day": g_from_str,
                        "Crew Size (1 or 2)": _get_vehicle_crew_size(v, result=draft_res),
                        "Shifts/Day": int(v.shifts_per_day),
                        "2-Week Demand": v.two_week_shift_demand,
                    }
                )
            edited_draft_fleet = st.data_editor(
                pd.DataFrame(draft_fleet_rows),
                use_container_width=True,
                hide_index=True,
                disabled=["Vehicle ID", "2-Week Demand"],
                column_config={
                    "Status": st.column_config.SelectboxColumn(
                        "Status", options=["Active", "Grounded"], required=True
                    ),
                    "Grounded From Day": st.column_config.SelectboxColumn(
                        "Grounded From Day",
                        options=g_day_options,
                        required=True,
                        help="When Status is Grounded, days prior to Grounded From Day stay Active/Locked.",
                    ),
                    "Crew Size (1 or 2)": st.column_config.SelectboxColumn(
                        "Crew Size (1 or 2)", options=[1, 2], required=True
                    ),
                    "Shifts/Day": st.column_config.NumberColumn(
                        "Shifts/Day", min_value=1, max_value=4, step=1
                    ),
                },
                key="draft_fleet_editor",
            )

        # Preview scaled targets and locked shift counts for the Driver Editor table
        preview_lock_src = lock_source_res if pull_locked_from_published else draft_res
        preview_locked_state = extract_locked_cycle_state(
            lock_source=preview_lock_src,
            fleet=draft_res.fleet,
            drivers=draft_res.driver_profiles,
            num_days=int(preview_draft_cd.cycle_length_days),
            freeze_before_day_idx=int(sel_freeze_cutoff),
            preceding_block=preceding_pub_block,
        )
        preview_crew_map = {
            str(r["Vehicle ID"]): _normalize_crew_size(r.get("Crew Size (1 or 2)", 1))
            for _, r in edited_draft_fleet.iterrows()
        }
        preview_fleet_specs = resolve_fleet_grounding_for_mid_cycle(
            edited_fleet_df=edited_draft_fleet,
            old_fleet=draft_res.fleet,
            freeze_cutoff=int(sel_freeze_cutoff),
            lock_source=preview_lock_src,
        )
        preview_scaled_targets = compute_crew_aware_scaled_targets(
            fleet=preview_fleet_specs,
            drivers=draft_res.driver_profiles,
            veh_crew_sizes=preview_crew_map,
            locked_state=preview_locked_state,
            num_days=int(preview_draft_cd.cycle_length_days),
        )

        st.markdown(
            "###### Draft Driver Targets, Cumulative Locked Shifts (`< Cutoff`), Weekday Availability (`Sun..Sat`) & PTO"
        )
        draft_drv_rows = []
        for d in draft_res.driver_profiles:
            avail_s = set(d.available_weekdays)
            locked_cnt = preview_locked_state.locked_2wk_counts.get(d.name, 0)
            unlocked_cnt = sum(
                1
                for t in range(int(sel_freeze_cutoff), 14)
                if draft_res.driver_lookup.get((d.name, t), ("OFF", "—"))[0] != "OFF"
            )
            eff_2wk_t, _, _ = preview_scaled_targets.get(
                d.name, (int(d.target_2wk), int(d.target_w1), int(d.target_w2))
            )
            draft_drv_rows.append(
                {
                    "Driver Name": d.name,
                    "Shift": d.shift_type,
                    "2-Person Qualified 👥": _is_driver_two_person_qualified(d, result=draft_res),
                    "Priority Boost ⭐": bool(d.priority_boost),
                    "Last 30d Shifts": int(d.last_30_days_shifts),
                    "Sun": 0 in avail_s,
                    "Mon": 1 in avail_s,
                    "Tue": 2 in avail_s,
                    "Wed": 3 in avail_s,
                    "Thu": 4 in avail_s,
                    "Fri": 5 in avail_s,
                    "Sat": 6 in avail_s,
                    "Consecutive": bool(d.require_consecutive_days),
                    "Min Wknd Off": int(d.min_weekend_days_off),
                    "Min Wkly": int(d.min_wkly),
                    "Max Wkly": int(d.max_wkly),
                    "2-Wk Target": int(d.target_2wk),
                    "Scaled 2-Wk Target": int(eff_2wk_t),
                    "W1 Target": int(d.target_w1),
                    "W2 Target": int(d.target_w2),
                    "Locked (< Cutoff)": int(locked_cnt),
                    "Draft Actual": int(locked_cnt + unlocked_cnt),
                    "Preferred Vehicles": ", ".join(d.preferred_vehicles),
                }
            )
        edited_draft_drivers = st.data_editor(
            pd.DataFrame(draft_drv_rows),
            use_container_width=True,
            hide_index=True,
            height=520,
            disabled=["Driver Name", "Scaled 2-Wk Target", "Locked (< Cutoff)", "Draft Actual"],
            key="draft_drivers_editor",
        )

        # Single-date PTO selector for Draft
        pto_c1, pto_c2 = st.columns([1.1, 1.9])
        with pto_c1:
            draft_pto_drv = st.selectbox(
                "Driver Specific-Date PTO Blackouts (in Draft):",
                options=[d.name for d in draft_res.driver_profiles],
                key="draft_pto_drv_select",
            )
        draft_pto_prof = next(d for d in draft_res.driver_profiles if d.name == draft_pto_drv)
        draft_day_opts = {
            f"{lbl} ({iso}) [Day {idx}]": idx
            for idx, _, lbl, iso in preview_draft_cd.day_labels
        }
        default_draft_pto = [
            f"{lbl} ({iso}) [Day {idx}]"
            for idx, _, lbl, iso in preview_draft_cd.day_labels
            if idx in draft_pto_prof.unavailable_days
        ]
        with pto_c2:
            sel_draft_pto = st.multiselect(
                f"Dates {draft_pto_drv} Cannot Work in Draft ({preview_draft_cd.window_summary}):",
                options=list(draft_day_opts.keys()),
                default=default_draft_pto,
                key="draft_pto_days_multiselect",
            )

        db_btn1, db_btn2 = st.columns(2)
        with db_btn1:
            save_draft_only = st.button(
                "💾 Save Draft Parameters & Sync Frozen Days (Without Re-Solving)",
                use_container_width=True,
                key="btn_save_draft_params_only",
            )
        with db_btn2:
            solve_draft_now = st.button(
                "🚀 Save Draft Parameters & Run CP-SAT Solver on Draft",
                type="primary",
                use_container_width=True,
                key="btn_solve_draft_cp_sat",
            )

        if save_draft_only or solve_draft_now:
            chosen_cutoff = int(sel_freeze_cutoff)
            effective_lock_src = (
                lock_source_res
                if (chosen_cutoff > 0 and pull_locked_from_published and lock_source_res is not None)
                else draft_res
            )

            new_d_fleet = resolve_fleet_grounding_for_mid_cycle(
                edited_fleet_df=edited_draft_fleet,
                old_fleet=draft_res.fleet,
                freeze_cutoff=chosen_cutoff,
                lock_source=effective_lock_src,
            )

            old_d_map = {d.name: d for d in draft_res.driver_profiles}
            new_d_drivers: List[DriverProfile] = []
            for _, r in edited_draft_drivers.iterrows():
                d_name = str(r["Driver Name"])
                old_d = old_d_map[d_name]
                avail_wkdays = [
                    idx
                    for idx, col in enumerate(["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"])
                    if bool(r[col])
                ]
                pref_vehs = [
                    v.strip()
                    for v in str(r["Preferred Vehicles"]).split(",")
                    if v.strip() in ALL_VEHICLES
                ]
                unavail_list = (
                    [draft_day_opts[k] for k in sel_draft_pto]
                    if d_name == draft_pto_drv
                    else old_d.unavailable_days
                )
                avail_cnt = len(avail_wkdays)
                new_d_drivers.append(
                    _set_driver_qualified_attr(
                        DriverProfile(
                            name=d_name,
                            shift_type=str(r["Shift"]),
                            status=old_d.status,
                            avail_days_per_wk=avail_cnt,
                            min_wkly=min(int(r["Min Wkly"]), avail_cnt),
                            max_wkly=min(int(r["Max Wkly"]), avail_cnt),
                            target_2wk=int(r["2-Wk Target"]),
                            target_w1=int(r["W1 Target"]),
                            target_w2=int(r["W2 Target"]),
                            preferred_vehicles=pref_vehs,
                            available_weekdays=avail_wkdays,
                            unavailable_days=unavail_list,
                            require_consecutive_days=bool(r["Consecutive"]),
                            min_weekend_days_off=int(r["Min Wknd Off"]),
                            max_consecutive_days=old_d.max_consecutive_days,
                            priority_boost=bool(r["Priority Boost ⭐"]),
                            previous_cycle_shifts=old_d.previous_cycle_shifts,
                            last_30_days_shifts=int(r["Last 30d Shifts"]),
                            custom_notes=old_d.custom_notes,
                        ),
                        bool(r.get("2-Person Qualified 👥", False)),
                    )
                )

            new_d_cfg = deepcopy(draft_res.config)
            new_d_cfg.time_limit_seconds = float(draft_solve_time)
            new_d_cfg.enforce_exact_weekly_targets = bool(draft_strict_wk)
            new_d_cfg.preserve_existing_schedule = bool(draft_preserve)
            new_d_cfg.freeze_before_day_idx = chosen_cutoff

            # Merge locked days (< chosen_cutoff) from effective_lock_src into reference schedule before solving
            base_ref_schedule = sync_locked_days_into_draft_grid(
                draft_res=draft_res,
                lock_source=effective_lock_src,
                freeze_before_day_idx=chosen_cutoff,
            )

            if solve_draft_now:
                solver = FleetScheduleSolver(
                    fleet=new_d_fleet,
                    drivers=new_d_drivers,
                    system_params=draft_res.system_params,
                    cycle_dates=preview_draft_cd,
                    config=new_d_cfg,
                    previous_result=(
                        base_ref_schedule if (chosen_cutoff > 0 or draft_preserve) else None
                    ),
                )
                solver.preceding_published_block = find_immediately_preceding_published_block(
                    preview_draft_cd, published
                )
                solved_draft = solver.solve(anchor_to_reference=False)
                solved_draft.status = f"DRAFT — {solved_draft.status}"
                target_to_save = solved_draft
            else:
                assignments, clean_grid, driver_lookup = _rebuild_assignments_and_lookups_from_grid(
                    base_ref_schedule.grid_lookup, new_d_fleet, new_d_drivers, preview_draft_cd
                )
                target_to_save = ScheduleResult(
                    status=draft_res.status,
                    objective_value=draft_res.objective_value,
                    solve_time_seconds=draft_res.solve_time_seconds,
                    fleet=new_d_fleet,
                    system_params=draft_res.system_params,
                    cycle_dates=preview_draft_cd,
                    driver_profiles=new_d_drivers,
                    assignments=assignments,
                    grid_lookup=clean_grid,
                    driver_lookup=driver_lookup,
                    config=new_d_cfg,
                )

            new_lbl = f"Upcoming Cycle Draft: {preview_draft_cd.window_summary}"
            run_async(
                _save_draft_bundle_to_db(
                    _serialize_schedule_result(target_to_save, block_label=new_lbl, notes=draft_notes)
                )
            )
            _refresh_session_cache_from_db()
            st.success(
                f"{'Solved and saved' if solve_draft_now else 'Saved'} Draft Schedule ({preview_draft_cd.window_summary}) in Sandbox!"
            )
            st.rerun()

    with d_sub_master:
        if active_freeze_cutoff > 0:
            frozen_pills = " • ".join(
                f"🔒 Day {idx} ({lbl})"
                for idx, _, lbl, _ in draft_cd.day_labels[:active_freeze_cutoff]
            )
            st.caption(f"**Frozen Historical Horizon (Read-Only):** {frozen_pills}")
        _render_master_schedule_section(draft_res, draft_cd, key_prefix="draft_sandbox")

    with d_sub_indiv:
        d_names = [d.name for d in sorted(draft_res.driver_profiles, key=lambda x: x.name)]
        sel_d_col, _ = st.columns([1.2, 2.0])
        with sel_d_col:
            sel_draft_drv = st.selectbox(
                "Select Driver to Preview in Draft:",
                options=d_names,
                key="draft_indiv_driver_select",
            )
        _render_individual_driver_schedule_view(
            draft_res,
            sel_draft_drv,
            show_manager_metrics=True,
            key_prefix="draft_sandbox_indiv",
        )

    with d_sub_scorecard:
        crew_map_sc = {
            v.vehicle_id: _get_vehicle_crew_size(v, result=draft_res) for v in draft_res.fleet
        }
        scaled_sc = compute_crew_aware_scaled_targets(
            fleet=draft_res.fleet,
            drivers=draft_res.driver_profiles,
            veh_crew_sizes=crew_map_sc,
            locked_state=locked_state,
            num_days=int(draft_cd.cycle_length_days),
        )
        score_rows = []
        for d in draft_res.driver_profiles:
            locked_s = sum(
                1
                for t in range(0, active_freeze_cutoff)
                if draft_res.driver_lookup.get((d.name, t), ("OFF", "—"))[0] != "OFF"
            )
            rem_s = sum(
                1
                for t in range(active_freeze_cutoff, 14)
                if draft_res.driver_lookup.get((d.name, t), ("OFF", "—"))[0] != "OFF"
            )
            w1 = sum(
                1
                for t in range(0, 7)
                if draft_res.driver_lookup.get((d.name, t), ("OFF", "—"))[0] != "OFF"
            )
            w2 = sum(
                1
                for t in range(7, 14)
                if draft_res.driver_lookup.get((d.name, t), ("OFF", "—"))[0] != "OFF"
            )
            tot = w1 + w2
            eff_t2wk, eff_tw1, eff_tw2 = scaled_sc.get(
                d.name, (int(d.target_2wk), int(d.target_w1), int(d.target_w2))
            )
            var_base = tot - int(d.target_2wk)
            var_scaled = tot - int(eff_t2wk)
            score_rows.append(
                {
                    "Driver Name": d.name,
                    "Shift Type": d.shift_type,
                    "Priority Boost ⭐": "⭐ Yes" if d.priority_boost else "No",
                    "Last 30d Shifts": d.last_30_days_shifts,
                    "Locked (< Cutoff)": locked_s,
                    "Remaining (>= Cutoff)": rem_s,
                    "W1 Target": f"{d.target_w1} (Eff: {eff_tw1})",
                    "W1 Draft": w1,
                    "W2 Target": f"{d.target_w2} (Eff: {eff_tw2})",
                    "W2 Draft": w2,
                    "Base 2-Wk Target": d.target_2wk,
                    "Scaled 2-Wk Target": eff_t2wk,
                    "2-Wk Draft Total": tot,
                    "Vs Scaled Target": var_scaled,
                    "Vs Base Target": var_base,
                    "Status": (
                        "✅ Exact Scaled Target"
                        if var_scaled == 0
                        else f"⚠️ {var_scaled:+d} vs Scaled ({var_base:+d} Base)"
                    ),
                }
            )
        st.dataframe(
            pd.DataFrame(score_rows),
            use_container_width=True,
            hide_index=True,
            height=620,
        )
