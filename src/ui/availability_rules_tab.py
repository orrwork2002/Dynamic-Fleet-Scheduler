from __future__ import annotations

import logging
from collections.abc import Sequence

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
from src.history_store import run_async
from src.models import (
    CycleDateConfig,
    DriverProfile,
    ScheduleResult,
    VehicleSpec,
    _get_vehicle_crew_size,
    _is_driver_fill_in,
    _is_driver_two_person_qualified,
    _normalize_crew_size,
    _set_driver_fill_in_attr,
    _set_driver_qualified_attr,
    _set_vehicle_crew_size_attr,
)
from src.ranking_engine import DriverRankingSnapshot
from src.schedule_consistency import is_solution_status
from src.schedule_manager import (
    _load_live_ranking_snapshots_for_solve_async,
    _resolve_grounded_from_day_idx,
)
from src.state_persistence import _persist_and_sync_state
from src.ui.components import _render_driver_roster_add_remove_email_manager
from src.ui.performance_tab import render_manager_scorecard_shortcut_button
from src.ui.rankings_tab import (
    _clamp_hard_min_wkly,
    _format_rank_preview,
    _ranking_rerun_cache_key,
)

logger = logging.getLogger(__name__)

_PTO_STAGED_MAP_KEY = "rules_pto_staged_edits"
_PTO_STAGED_CYCLE_KEY = "rules_pto_staged_cycle_id"
_PTO_WIDGET_PREFIX = "rules_pto_multiselect_"


def _load_ranking_snapshots_safe(
    drivers: Sequence[DriverProfile],
    *,
    auth_context: AuthContext,
    db_degraded: bool,
    use_rerun_cache: bool = True,
) -> dict[str, DriverRankingSnapshot]:
    """Loads live ranking snapshots for previews, degrading gracefully if unavailable."""
    if db_degraded:
        return {}
    memo = st.session_state.get("_ranking_rerun_memo") if use_rerun_cache else None
    cache_key = (
        _ranking_rerun_cache_key(drivers, auth_context)
        if isinstance(memo, dict)
        else None
    )
    if isinstance(memo, dict) and cache_key in memo:
        cached = memo[cache_key]
        return dict(cached) if cached else {}
    try:
        loaded = run_async(
            _load_live_ranking_snapshots_for_solve_async(
                drivers, auth_context=auth_context
            )
        )
        if isinstance(memo, dict) and cache_key is not None:
            memo[cache_key] = loaded
        return dict(loaded) if loaded else {}
    except (
        SQLAlchemyError,
        DatabaseConfigurationError,
        OSError,
        TimeoutError,
        RuntimeError,
    ) as exc:
        logger.warning("Ranking snapshots unavailable in Availability Rules: %s", exc)
        return {}


def _clear_pto_widget_keys(session_state: object) -> None:
    """Pops stale `rules_pto_multiselect_*` keys so widgets reinitialize from persisted PTO."""
    if not hasattr(session_state, "keys") or not hasattr(session_state, "pop"):
        return
    for key in [
        k for k in list(session_state.keys()) if str(k).startswith(_PTO_WIDGET_PREFIX)
    ]:
        session_state.pop(key, None)


def _pto_multiselect_key(cycle_scope: str, driver_name: str) -> str:
    """Returns a cycle- and driver-scoped Streamlit key for the PTO multiselect widget."""
    return f"{_PTO_WIDGET_PREFIX}{cycle_scope}_{driver_name}"


def _get_staged_pto_map(cycle_scope: str) -> dict[str, list[int]]:
    """Returns the per-driver staged PTO blackout map, resetting if the cycle window changed."""
    if st.session_state.get(_PTO_STAGED_CYCLE_KEY) != cycle_scope:
        _clear_pto_widget_keys(st.session_state)
        st.session_state[_PTO_STAGED_CYCLE_KEY] = cycle_scope
        st.session_state[_PTO_STAGED_MAP_KEY] = {}
    staged = st.session_state.get(_PTO_STAGED_MAP_KEY)
    if not isinstance(staged, dict):
        staged = {}
        st.session_state[_PTO_STAGED_MAP_KEY] = staged
    return staged


def _render_availability_rules_tab(
    res: ScheduleResult | None = None,
    cd: CycleDateConfig | None = None,
    anchor_ref: bool = False,
) -> None:
    try:
        auth_ctx = require_manager(get_current_auth_context())
    except AuthorizationError:
        st.error(
            "Manager access required to view or edit Driver Availability & Custom Rules."
        )
        return

    res = res if res is not None else st.session_state.schedule_result
    cd = cd if cd is not None else st.session_state.cycle_dates
    anchor_ref = bool(st.session_state.get("sidebar_anchor_ref", anchor_ref))
    db_degraded = bool(st.session_state.get("db_read_error", False))
    if db_degraded:
        st.warning(
            "Database connection is currently degraded. Availability & Rules save actions are temporarily disabled."
        )
    st.subheader(
        "🗓️ Edit Specific Available Days (Sun–Sat), Custom Driver Rules & 30-Day History"
    )
    _render_driver_roster_add_remove_email_manager(key_suffix="rules_tab")
    st.caption(
        "Check/uncheck exact days of the week each driver is available (`Sun`..`Sat`), adjust **Last 30d Shifts**, enable **Consecutive Days (No Gaps)** or **Min Weekend Days Off**, or check **Priority Boost ⭐**."
    )

    preview_snapshots = _load_ranking_snapshots_safe(
        list(st.session_state.drivers),
        auth_context=auth_ctx,
        db_degraded=db_degraded,
    )
    rule_rows = []
    for d in st.session_state.drivers:
        avail_set = set(d.available_weekdays)
        rank_lbl, tier_lbl, perf_score_lbl, eff_bounds_lbl = _format_rank_preview(
            preview_snapshots.get(d.name)
        )
        rule_rows.append(
            {
                "Driver Name": d.name,
                "Shift": d.shift_type,
                "2-Person Qualified 👥": _is_driver_two_person_qualified(d, result=res),
                "Fill-In 🔄": _is_driver_fill_in(d, result=res),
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
                "Shift Rank": rank_lbl,
                "Tier": tier_lbl,
                "Performance Score": perf_score_lbl,
                "Eff Min–Max": eff_bounds_lbl,
                "Hard Floor": int(d.hard_min_wkly),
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
        width="stretch",
        hide_index=True,
        height=650,
        disabled=[
            "Driver Name",
            "Shift Rank",
            "Tier",
            "Performance Score",
            "Eff Min–Max",
        ],
        column_config={
            "Shift": st.column_config.SelectboxColumn(
                "Shift", options=["Morning", "Afternoon"], required=True
            ),
            "2-Person Qualified 👥": st.column_config.CheckboxColumn(
                "2-Person Qualified 👥", default=False
            ),
            "Fill-In 🔄": st.column_config.CheckboxColumn("Fill-In 🔄", default=False),
            "Priority Boost ⭐": st.column_config.CheckboxColumn(
                "Priority Boost ⭐", default=False
            ),
            "Last 30d Shifts": st.column_config.NumberColumn(
                "Last 30d Shifts", min_value=0, max_value=31, step=1
            ),
            "Consecutive Days (No Gaps)": st.column_config.CheckboxColumn(
                "Consecutive (No Gaps)", default=False
            ),
            "Min Weekend Days Off (0-2)": st.column_config.NumberColumn(
                "Min Wknd Off", min_value=0, max_value=2, step=1
            ),
            "Hard Floor": st.column_config.NumberColumn(
                "Hard Floor",
                min_value=0,
                max_value=7,
                step=1,
                help="Minimum weekly shifts protected for this driver even in Tier 2 (clamped <= Min Wkly).",
            ),
            "2-Wk Target": st.column_config.NumberColumn(
                "2-Wk Target", min_value=0, max_value=14, step=1
            ),
        },
        key="rules_matrix_editor",
    )

    st.markdown("#### Specific Single-Date PTO / Blackouts & Fleet Status")
    cycle_scope = cd.week1_start.isoformat()
    staged_pto_map = _get_staged_pto_map(cycle_scope)
    col_pto, col_flt = st.columns([1.3, 1.0])
    with col_pto:
        sel_pto_driver = st.selectbox(
            f"Select Driver to Add/Remove Specific Calendar Date Blackouts ({cd.window_summary}):",
            [d.name for d in st.session_state.drivers],
            key="pto_driver_select",
        )
        pto_prof = next(d for d in st.session_state.drivers if d.name == sel_pto_driver)
        day_options = {
            f"{lbl} ({iso}) [Day {idx}]": idx for idx, _, lbl, iso in cd.day_labels
        }
        initial_pto_days = set(
            staged_pto_map.get(sel_pto_driver, pto_prof.unavailable_days)
        )
        default_pto_labels = [
            f"{lbl} ({iso}) [Day {idx}]"
            for idx, _, lbl, iso in cd.day_labels
            if idx in initial_pto_days
        ]
        selected_pto_labels = st.multiselect(
            f"Specific Dates {sel_pto_driver} Cannot Work (PTO / Appointments):",
            options=list(day_options.keys()),
            default=default_pto_labels,
            key=_pto_multiselect_key(cycle_scope, sel_pto_driver),
        )
        staged_pto_map[sel_pto_driver] = sorted(
            {day_options[lbl] for lbl in selected_pto_labels if lbl in day_options}
        )
        if sel_pto_driver:
            render_manager_scorecard_shortcut_button(
                str(sel_pto_driver),
                source="Availability & Rules",
                button_key="perf_rules_open_scorecard",
                auth_context=auth_ctx,
                db_degraded=db_degraded,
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
            width="stretch",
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
            width="stretch",
            disabled=db_degraded,
        )
    with r_btn2:
        save_rules_and_solve = st.button(
            "⚡ Save Availability & Rules + Re-Solve Schedule",
            type="primary",
            width="stretch",
            disabled=db_degraded,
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
        valid_vehicle_ids = {v.vehicle_id for v in updated_fleet}
        old_map = {d.name: d for d in st.session_state.drivers}
        updated_drivers: list[DriverProfile] = []
        for _, r in edited_rules_df.iterrows():
            name = str(r["Driver Name"])
            avail_wkdays = [
                idx
                for idx, day_col in enumerate(
                    ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
                )
                if bool(r[day_col])
            ]
            vehs = [
                v.strip()
                for v in str(r["Preferred Vehicles"]).split(",")
                if v.strip() in valid_vehicle_ids
            ]
            unavail_dates = (
                list(staged_pto_map[name])
                if name in staged_pto_map
                else list(old_map[name].unavailable_days)
            )
            avail_count = len(avail_wkdays)
            clamped_max_wkly = max(0, min(int(r["Max Wkly"]), avail_count))
            clamped_min_wkly = max(0, min(int(r["Min Wkly"]), clamped_max_wkly))
            clamped_hard_min = _clamp_hard_min_wkly(
                r.get("Hard Floor", old_map[name].hard_min_wkly),
                clamped_min_wkly,
            )
            updated_drivers.append(
                _set_driver_fill_in_attr(
                    _set_driver_qualified_attr(
                        DriverProfile(
                            name=name,
                            shift_type=str(r["Shift"]),
                            status=old_map[name].status,
                            avail_days_per_wk=avail_count,
                            min_wkly=clamped_min_wkly,
                            max_wkly=clamped_max_wkly,
                            hard_min_wkly=clamped_hard_min,
                            target_2wk=int(r["2-Wk Target"]),
                            target_w1=int(r["W1 Target"]),
                            target_w2=int(r["W2 Target"]),
                            preferred_vehicles=vehs,
                            available_weekdays=avail_wkdays,
                            unavailable_days=unavail_dates,
                            require_consecutive_days=bool(
                                r["Consecutive Days (No Gaps)"]
                            ),
                            min_weekend_days_off=int(r["Min Weekend Days Off (0-2)"]),
                            max_consecutive_days=old_map[name].max_consecutive_days,
                            priority_boost=bool(r["Priority Boost ⭐"]),
                            previous_cycle_shifts=int(r["Prior Cycle Shifts"]),
                            last_30_days_shifts=int(r["Last 30d Shifts"]),
                            custom_notes=str(r["Custom Notes"]),
                        ),
                        bool(r.get("2-Person Qualified 👥", False)),
                    ),
                    bool(r.get("Fill-In 🔄", False)),
                )
            )
        try:
            solved_rules = _persist_and_sync_state(
                re_solve=save_rules_and_solve,
                anchor_ref=anchor_ref,
                fleet_updates=updated_fleet,
                driver_updates=updated_drivers,
                auth_context=auth_ctx,
            )
            if (
                save_rules_and_solve
                and solved_rules is not None
                and not is_solution_status(solved_rules.status)
            ):
                st.error(
                    f"Live schedule solve did not produce a verified solution ({solved_rules.status}); "
                    "availability rules, staged PTO, and live schedule were NOT saved."
                )
            else:
                st.session_state.pop(_PTO_STAGED_MAP_KEY, None)
                _clear_pto_widget_keys(st.session_state)
                st.success(
                    "Saved all driver availability, PTO blackouts, fleet status, and custom rules via SQL UPDATE!"
                )
                st.rerun()
        except AuthorizationError:
            st.error(
                "Manager access required to save Driver Availability & Custom Rules."
            )
        except Exception:
            logger.exception("Failed to save Driver Availability & Custom Rules")
            st.error(
                "Unable to save availability rules right now. Please check the server logs and try again."
            )
