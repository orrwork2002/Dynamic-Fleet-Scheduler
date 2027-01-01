from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Literal, overload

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
from src.email_service import _get_driver_email_map
from src.history_store import run_async
from src.mid_cycle_freeze import find_immediately_preceding_published_block
from src.models import (
    CycleDateConfig,
    DriverProfile,
    ScheduleResult,
    SystemConstraintParams,
    VehicleSpec,
    _get_vehicle_crew_size,
    _is_driver_fill_in,
    _is_driver_two_person_qualified,
    _normalize_crew_size,
    _set_driver_fill_in_attr,
    _set_driver_qualified_attr,
    _set_vehicle_crew_size_attr,
    is_worked_driver_lookup_entry,
)
from src.ranking_engine import DriverRankingSnapshot
from src.schedule_consistency import (
    is_solution_status,
    resolve_consistency_reference_blocks,
)
from src.schedule_manager import (
    RankingLoadResult,
    _add_or_update_stacked_schedule_block,
    _coerce_ranking_load_result,
    _find_stack_window_conflict,
    _get_published_schedule_blocks,
    _load_live_ranking_snapshots_for_solve_async,
    _refresh_session_cache_from_db,
    _resolve_grounded_from_day_idx,
    _unpack_ranking_load_for_solver,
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
from src.ui.rankings_tab import (
    _clamp_hard_min_wkly,
    _format_rank_preview,
    _ranking_rerun_cache_key,
)

logger = logging.getLogger(__name__)


@overload
def _load_ranking_snapshots_safe(
    drivers: Sequence[DriverProfile],
    *,
    auth_context: AuthContext,
    db_degraded: bool,
    use_rerun_cache: bool = True,
    return_load_result: Literal[False] = False,
) -> dict[str, DriverRankingSnapshot] | None: ...


@overload
def _load_ranking_snapshots_safe(
    drivers: Sequence[DriverProfile],
    *,
    auth_context: AuthContext,
    db_degraded: bool,
    use_rerun_cache: bool = True,
    return_load_result: Literal[True],
) -> RankingLoadResult: ...


def _load_ranking_snapshots_safe(
    drivers: Sequence[DriverProfile],
    *,
    auth_context: AuthContext,
    db_degraded: bool,
    use_rerun_cache: bool = True,
    return_load_result: bool = False,
) -> dict[str, DriverRankingSnapshot] | RankingLoadResult | None:
    """Loads live ranking snapshots for previews (graceful) or solves (`return_load_result=True`)."""
    if db_degraded:
        if return_load_result:
            return RankingLoadResult(
                policy_enabled=None,
                snapshots=None,
                error="Database is currently in degraded mode; ranking data unavailable.",
            )
        return None
    memo = (
        st.session_state.get("_ranking_rerun_memo")
        if (use_rerun_cache and not return_load_result)
        else None
    )
    cache_key = (
        _ranking_rerun_cache_key(drivers, auth_context)
        if isinstance(memo, dict)
        else None
    )
    if isinstance(memo, dict) and cache_key in memo:
        return memo[cache_key]
    try:
        if return_load_result:
            raw_res = run_async(
                _load_live_ranking_snapshots_for_solve_async(
                    drivers, auth_context=auth_context, return_load_result=True
                )
            )
            return _coerce_ranking_load_result(raw_res)
        result = run_async(
            _load_live_ranking_snapshots_for_solve_async(
                drivers, auth_context=auth_context
            )
        )
        if isinstance(memo, dict) and cache_key is not None:
            memo[cache_key] = result
        return result
    except (
        SQLAlchemyError,
        DatabaseConfigurationError,
        OSError,
        TimeoutError,
        RuntimeError,
        ValueError,
        TypeError,
        KeyError,
        ArithmeticError,
    ) as exc:
        logger.warning("Ranking snapshots unavailable in Control Panel: %s", exc)
        if return_load_result:
            return RankingLoadResult(
                policy_enabled=None, snapshots=None, error=str(exc)
            )
        return None


def _clamp_weekly_bounds(
    min_wkly: int,
    max_wkly: int,
    available_days_count: int,
) -> tuple[int, int]:
    """Clamps `(min_wkly, max_wkly)` to `[0, available_days_count]` with `min_wkly <= max_wkly`."""
    cap = max(0, int(available_days_count))
    clamped_max = max(0, min(int(max_wkly), cap))
    clamped_min = max(0, min(int(min_wkly), clamped_max))
    return clamped_min, clamped_max


def _render_control_panel_tab(
    res: ScheduleResult | None = None,
    cd: CycleDateConfig | None = None,
    anchor_ref: bool = False,
) -> None:
    try:
        auth_ctx = require_manager(get_current_auth_context())
    except AuthorizationError:
        st.error(
            "Manager access required to view or edit the Interactive Control Panel."
        )
        return

    res = res if res is not None else st.session_state.schedule_result
    cd = cd if cd is not None else st.session_state.cycle_dates
    anchor_ref = bool(st.session_state.get("sidebar_anchor_ref", anchor_ref))
    db_degraded = bool(st.session_state.get("db_read_error", False))
    if db_degraded:
        st.warning(
            "Database connection is currently degraded. Control Panel save and solve actions are temporarily disabled."
        )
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
                    if (
                        not v.is_active
                        and v.grounded_from_day_idx is not None
                        and v.grounded_from_day_idx < len(cd.day_labels)
                    )
                    else ("All Cycle" if not v.is_active else "—")
                ),
                "2-Week Demand (Auto)": v.two_week_shift_demand,
            }
            for v in st.session_state.fleet
        ]
        edited_cp_fleet = st.data_editor(
            pd.DataFrame(cp_fleet_rows),
            width="stretch",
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

    st.subheader(
        "4. Driver Roster, Email Directory & Priority Shift Allocator (Editable)"
    )
    _render_driver_roster_add_remove_email_manager(key_suffix="cp_tab")
    driver_email_map = _get_driver_email_map()
    preview_snapshots = (
        _load_ranking_snapshots_safe(
            list(st.session_state.drivers),
            auth_context=auth_ctx,
            db_degraded=db_degraded,
        )
        or {}
    )
    horizon_days = max(1, int(cd.cycle_length_days))
    w1_end = min(7, horizon_days)
    am_drivers = [d for d in st.session_state.drivers if d.shift_type == "Morning"]
    pm_drivers = [d for d in st.session_state.drivers if d.shift_type == "Afternoon"]
    cp_driver_rows = []
    for prof in am_drivers + pm_drivers:
        w1 = sum(
            1
            for t in range(w1_end)
            if is_worked_driver_lookup_entry(res.driver_lookup.get((prof.name, t)))
        )
        w2 = sum(
            1
            for t in range(w1_end, horizon_days)
            if is_worked_driver_lookup_entry(res.driver_lookup.get((prof.name, t)))
        )
        tot_act = w1 + w2
        var = tot_act - prof.target_2wk
        rank_lbl, tier_lbl, perf_score_lbl, eff_bounds_lbl = _format_rank_preview(
            preview_snapshots.get(prof.name)
        )
        cp_driver_rows.append(
            {
                "Driver Name": prof.name,
                "Email Address": driver_email_map.get(prof.name, ""),
                "Shift Type": prof.shift_type,
                "Status": prof.status,
                "2-Person Qualified 👥": _is_driver_two_person_qualified(
                    prof, result=res
                ),
                "Fill-In 🔄": _is_driver_fill_in(prof, result=res),
                "Priority Boost ⭐": bool(prof.priority_boost),
                "Last 30d Shifts": int(prof.last_30_days_shifts),
                "Avail Days/Wk": len(prof.available_weekdays),
                "Available Weekdays": prof.available_weekdays_label,
                "Shift Rank": rank_lbl,
                "Tier": tier_lbl,
                "Performance Score": perf_score_lbl,
                "Eff Min–Max": eff_bounds_lbl,
                "Hard Floor": int(prof.hard_min_wkly),
                "Min Wkly": int(prof.min_wkly),
                "Max Wkly": int(prof.max_wkly),
                "2-Wk Target": int(prof.target_2wk),
                "W1 Target": int(prof.target_w1),
                "W2 Target": int(prof.target_w2),
                "W1 Actual": w1,
                "W2 Actual": w2,
                "Total Actual": tot_act,
                "Variance": var,
                "Allocation Status": "✅ Priority Met"
                if var == 0
                else f"⚠️ Variance ({var:+d})",
            }
        )

    edited_cp_drivers = st.data_editor(
        pd.DataFrame(cp_driver_rows),
        width="stretch",
        hide_index=True,
        height=640,
        disabled=[
            "Driver Name",
            "Avail Days/Wk",
            "Available Weekdays",
            "Shift Rank",
            "Tier",
            "Performance Score",
            "Eff Min–Max",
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
            "Fill-In 🔄": st.column_config.CheckboxColumn(
                "Fill-In 🔄",
                default=False,
                help="Enable if this driver is a Fill-In driver (only assigned remaining shifts after primary drivers are scheduled).",
            ),
            "Priority Boost ⭐": st.column_config.CheckboxColumn("Priority Boost ⭐"),
            "Last 30d Shifts": st.column_config.NumberColumn(
                "Last 30d Shifts", min_value=0, max_value=31, step=1
            ),
            "Hard Floor": st.column_config.NumberColumn(
                "Hard Floor",
                min_value=0,
                max_value=7,
                step=1,
                help="Minimum weekly shifts protected for this driver even in Tier 2 (clamped <= Min Wkly).",
            ),
        },
        key="cp_drivers_editor",
    )

    btn_cp1, btn_cp2, btn_cp3, btn_cp4 = st.columns(4)
    with btn_cp1:
        save_cp_only = st.button(
            "💾 Save Control Panel Changes",
            width="stretch",
            disabled=db_degraded,
        )
    with btn_cp2:
        save_cp_and_solve = st.button(
            "⚡ Save & Re-Solve Primary Schedule",
            type="primary",
            width="stretch",
            disabled=db_degraded,
        )
    with btn_cp3:
        solve_cp_and_stack = st.button(
            "➕ Solve & Stack on Top of Current Schedule",
            type="primary",
            width="stretch",
            disabled=db_degraded,
        )
    with btn_cp4:
        solve_cp_to_draft = st.button(
            "🧪 Solve into Draft Sandbox (Private)",
            width="stretch",
            disabled=db_degraded,
        )

    if save_cp_only or save_cp_and_solve or solve_cp_and_stack or solve_cp_to_draft:
        if solve_cp_and_stack:
            stack_conflict = _find_stack_window_conflict(
                CycleDateConfig(week1_start=new_start_date),
                st.session_state.schedule_result.cycle_dates,
                _get_published_schedule_blocks(),
            )
            if stack_conflict:
                st.error(stack_conflict)
                return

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
        updated_cp_emails = dict(driver_email_map)
        new_drivers = []
        for _, r in edited_cp_drivers.iterrows():
            name = str(r["Driver Name"])
            if "Email Address" in r and str(r["Email Address"]).strip():
                updated_cp_emails[name] = str(r["Email Address"]).strip()
            old_d = old_map[name]
            avail_count = len(old_d.available_weekdays)
            clamped_min, clamped_max = _clamp_weekly_bounds(
                int(r["Min Wkly"]),
                int(r["Max Wkly"]),
                avail_count,
            )
            clamped_hard_min = _clamp_hard_min_wkly(
                r.get("Hard Floor", old_d.hard_min_wkly),
                clamped_min,
            )
            new_drivers.append(
                _set_driver_fill_in_attr(
                    _set_driver_qualified_attr(
                        DriverProfile(
                            name=name,
                            shift_type=str(r["Shift Type"]),
                            status=str(r["Status"]),
                            avail_days_per_wk=avail_count,
                            min_wkly=clamped_min,
                            max_wkly=clamped_max,
                            hard_min_wkly=clamped_hard_min,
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
                    ),
                    bool(r.get("Fill-In 🔄", False)),
                )
            )
        updated_crew_sizes = {
            v.vehicle_id: _get_vehicle_crew_size(v) for v in new_fleet
        }
        updated_two_person_qualified = {
            d.name: _is_driver_two_person_qualified(d) for d in new_drivers
        }
        updated_fill_in = {d.name: _is_driver_fill_in(d) for d in new_drivers}
        try:

            def _commit_cp_id5_and_session() -> None:
                run_async(
                    _save_email_settings_and_log_to_db(
                        custom_emails=updated_cp_emails,
                        vehicle_crew_sizes=updated_crew_sizes,
                        driver_two_person_qualified=updated_two_person_qualified,
                        driver_fill_in=updated_fill_in,
                        auth_context=auth_ctx,
                    )
                )
                st.session_state["custom_driver_emails"] = updated_cp_emails
                st.session_state["vehicle_crew_sizes"] = updated_crew_sizes
                st.session_state["driver_two_person_qualified"] = (
                    updated_two_person_qualified
                )
                st.session_state["driver_fill_in"] = updated_fill_in

            if solve_cp_and_stack:
                published_now = _get_published_schedule_blocks()
                stack_cd = CycleDateConfig(
                    week1_start=new_cycle_dates.week1_start,
                    cycle_length_days=int(new_cycle_dates.cycle_length_days),
                )
                preceding_block = find_immediately_preceding_published_block(
                    stack_cd, published_now
                )
                stack_consistency_refs = resolve_consistency_reference_blocks(
                    stack_cd,
                    published_now,
                    archive_snapshots_map=st.session_state.get("archive_snapshots_map"),
                )
                stack_rank_load = (
                    _coerce_ranking_load_result(
                        _load_ranking_snapshots_safe(
                            new_drivers,
                            auth_context=auth_ctx,
                            db_degraded=db_degraded,
                            use_rerun_cache=False,
                            return_load_result=True,
                        )
                    )
                    if bool(st.session_state.config.use_rank_priority_mode)
                    else None
                )
                stack_ranking_snapshots, stack_policy_off, stack_ranking_err = (
                    _unpack_ranking_load_for_solver(
                        st.session_state.config, stack_rank_load
                    )
                )
                stack_solver = FleetScheduleSolver(
                    fleet=new_fleet,
                    drivers=new_drivers,
                    system_params=new_sys_params,
                    cycle_dates=stack_cd,
                    config=st.session_state.config,
                    previous_result=None,
                    preceding_published_block=preceding_block,
                    ranking_snapshots=stack_ranking_snapshots,
                    consistency_reference_blocks=stack_consistency_refs,
                    ranking_policy_disabled=stack_policy_off,
                    ranking_load_error=stack_ranking_err,
                )
                solved_stk = stack_solver.solve(anchor_to_reference=anchor_ref)
                if not is_solution_status(solved_stk.status):
                    st.error(
                        f"Schedule solve did not produce a verified solution ({solved_stk.status}); "
                        "live stacked schedules were not modified."
                    )
                else:
                    _commit_cp_id5_and_session()
                    stacked_out = _add_or_update_stacked_schedule_block(
                        solved_stk,
                        block_label=f"Cycle: {stack_cd.window_summary}",
                        notes="Solved & stacked from Control Panel",
                        auth_context=auth_ctx,
                    )
                    st.success(
                        f"Solved & stacked **{stacked_out.cycle_dates.window_summary}** on top of your schedule! Both 2-week blocks are now live."
                    )
                    st.rerun()
            elif solve_cp_to_draft:
                published_now = _get_published_schedule_blocks()
                preceding_block = find_immediately_preceding_published_block(
                    new_cycle_dates, published_now
                )
                draft_consistency_refs = resolve_consistency_reference_blocks(
                    new_cycle_dates,
                    published_now,
                    archive_snapshots_map=st.session_state.get("archive_snapshots_map"),
                )
                draft_rank_load = (
                    _coerce_ranking_load_result(
                        _load_ranking_snapshots_safe(
                            new_drivers,
                            auth_context=auth_ctx,
                            db_degraded=db_degraded,
                            use_rerun_cache=False,
                            return_load_result=True,
                        )
                    )
                    if bool(st.session_state.config.use_rank_priority_mode)
                    else None
                )
                draft_ranking_snapshots, draft_policy_off, draft_ranking_err = (
                    _unpack_ranking_load_for_solver(
                        st.session_state.config, draft_rank_load
                    )
                )
                draft_solver = FleetScheduleSolver(
                    fleet=new_fleet,
                    drivers=new_drivers,
                    system_params=new_sys_params,
                    cycle_dates=new_cycle_dates,
                    config=st.session_state.config,
                    previous_result=None,
                    preceding_published_block=preceding_block,
                    ranking_snapshots=draft_ranking_snapshots,
                    consistency_reference_blocks=draft_consistency_refs,
                    ranking_policy_disabled=draft_policy_off,
                    ranking_load_error=draft_ranking_err,
                )
                solved_d = draft_solver.solve(anchor_to_reference=anchor_ref)
                if not is_solution_status(solved_d.status):
                    st.error(
                        f"Schedule solve did not produce a verified solution ({solved_d.status}); "
                        "Draft Sandbox was not overwritten."
                    )
                else:
                    _commit_cp_id5_and_session()
                    solved_d.status = f"DRAFT — {solved_d.status}"
                    run_async(
                        _save_draft_bundle_to_db(
                            _serialize_schedule_result(
                                solved_d,
                                block_label=f"Draft: {new_cycle_dates.window_summary}",
                                notes="Solved from Control Panel into Draft Sandbox",
                            ),
                            auth_context=auth_ctx,
                        )
                    )
                    _refresh_session_cache_from_db(auth_context=auth_ctx)
                    st.success(
                        f"Solved **{new_cycle_dates.window_summary}** into the **🧪 Draft Schedule Sandbox** without modifying the live schedule!"
                    )
                    st.rerun()
            else:
                if not save_cp_and_solve:
                    _commit_cp_id5_and_session()
                solved_live = _persist_and_sync_state(
                    re_solve=save_cp_and_solve,
                    anchor_ref=anchor_ref,
                    fleet_updates=new_fleet,
                    driver_updates=new_drivers,
                    system_params_update=new_sys_params,
                    cycle_dates_update=new_cycle_dates,
                    auth_context=auth_ctx,
                )
                if (
                    save_cp_and_solve
                    and solved_live is not None
                    and not is_solution_status(solved_live.status)
                ):
                    st.error(
                        f"Live schedule solve did not produce a verified solution ({solved_live.status}); "
                        "Control Panel changes and live schedule were NOT saved."
                    )
                else:
                    if save_cp_and_solve:
                        _commit_cp_id5_and_session()
                    st.success(
                        "Control Panel changes saved to PostgreSQL via SQL UPDATE!"
                    )
                    st.rerun()
        except AuthorizationError:
            st.error("Manager access required to save or solve Control Panel changes.")
        except ValueError as exc:
            st.error(str(exc))
        except Exception:
            logger.exception("Control Panel save/solve action failed")
            st.error(
                "Unable to complete the Control Panel action. Please check the server logs and try again."
            )
