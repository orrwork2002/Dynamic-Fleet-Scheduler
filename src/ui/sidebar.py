from __future__ import annotations

import hashlib
import json
import logging
from copy import deepcopy

import streamlit as st
from sqlalchemy.exc import SQLAlchemyError

from src.auth import (
    AuthContext,
    AuthorizationError,
    _is_manager_authenticated,
    authenticate_manager,
    get_current_auth_context,
    logout_manager,
    manager_reset_driver_pin,
    require_manager,
    rotate_shared_app_passcode,
)
from src.database import DatabaseConfigurationError
from src.excel_exporter import _export_schedule_to_excel_crew_aware
from src.excel_importer import import_schedule_from_excel
from src.history_store import (
    archive_current_schedule_sync,
    reset_persistent_app_state,
    run_async,
)
from src.mid_cycle_freeze import find_immediately_preceding_published_block
from src.models import (
    CycleDateConfig,
    ScheduleResult,
    SolverConfig,
    VehicleSpec,
    _get_vehicle_crew_size,
    _is_driver_fill_in,
    _set_vehicle_crew_size_attr,
    is_schedule_consistency_env_enabled,
)
from src.schedule_consistency import (
    is_solution_status,
    is_valid_historical_reference_schedule,
    resolve_consistency_reference_blocks,
)
from src.schedule_manager import (
    RankingLoadResult,
    _add_or_update_stacked_schedule_block,
    _apply_imported_excel_schedule,
    _coerce_ranking_load_result,
    _get_published_schedule_blocks,
    _load_live_ranking_snapshots_for_solve_async,
    _reconcile_driver_profiles_with_active_roster,
    _refresh_session_cache_from_db,
    _resolve_grounded_from_day_idx,
    _unpack_ranking_load_for_solver,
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

logger = logging.getLogger(__name__)

_PRESERVED_AUTH_SESSION_KEYS: tuple[str, ...] = (
    "authenticated_manager_email",
    "app_passcode_verified",
    "app_passcode_version",
)


def _compute_schedule_revision_token(res: ScheduleResult) -> str:
    """Computes a deterministic revision token for revision-keyed Excel export caching."""
    grid_items = sorted(
        (int(t), str(v), str(s), str(val)) for (t, v, s), val in res.grid_lookup.items()
    )
    driver_lookup_items = sorted(
        (str(drv), int(t), str(shf), str(veh))
        for (drv, t), (shf, veh) in res.driver_lookup.items()
    )
    fleet_items = sorted(
        (
            str(v.vehicle_id),
            str(v.status),
            int(v.shifts_per_day),
            int(_get_vehicle_crew_size(v, result=res)),
            v.grounded_from_day_idx,
        )
        for v in res.fleet
    )
    driver_items = sorted(
        (
            str(d.name),
            str(d.shift_type),
            str(d.status),
            int(d.avail_days_per_wk),
            int(d.min_wkly),
            int(d.hard_min_wkly),
            int(d.max_wkly),
            int(d.target_2wk),
            int(d.target_w1),
            int(d.target_w2),
            tuple(str(v_id) for v_id in d.preferred_vehicles),
            tuple(sorted(int(w) for w in d.available_weekdays)),
            tuple(sorted(int(u) for u in d.unavailable_days)),
            bool(d.require_consecutive_days),
            int(d.min_weekend_days_off),
            int(d.max_consecutive_days),
            bool(d.priority_boost),
            int(d.previous_cycle_shifts),
            int(d.last_30_days_shifts),
            str(d.custom_notes),
            bool(d.two_person_qualified),
            bool(_is_driver_fill_in(d, result=res)),
        )
        for d in res.driver_profiles
    )
    sp = res.system_params
    sys_params_payload = {
        "max_shifts_per_driver_day": int(sp.max_shifts_per_driver_day),
        "high_availability_threshold_days": int(sp.high_availability_threshold_days),
        "target_band_min": int(sp.target_band_min),
        "target_band_max": int(sp.target_band_max),
        "fair_share_target_avg": int(sp.fair_share_target_avg),
        "total_driver_headcount": int(sp.total_driver_headcount),
        "morning_drivers_headcount": int(sp.morning_drivers_headcount),
        "afternoon_drivers_headcount": int(sp.afternoon_drivers_headcount),
    }
    payload = {
        "week1_start": res.cycle_dates.week1_start.isoformat(),
        "cycle_length_days": int(res.cycle_dates.cycle_length_days),
        "status": str(res.status),
        "freeze_before_day_idx": int(res.config.freeze_before_day_idx),
        "use_rank_priority_mode": bool(res.config.use_rank_priority_mode),
        "enable_schedule_consistency": bool(res.config.enable_schedule_consistency),
        "grid": grid_items,
        "driver_lookup": driver_lookup_items,
        "fleet": fleet_items,
        "drivers": driver_items,
        "system_params": sys_params_payload,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


@st.cache_data(show_spinner=False, max_entries=32)
def _cached_export_schedule_excel_bytes(
    revision_token: str,
    _res: ScheduleResult,
    _auth_context: AuthContext | None = None,
) -> bytes:
    _ = revision_token
    return _export_schedule_to_excel_crew_aware(_res, auth_context=_auth_context)


def _cached_export_schedule_excel(
    revision_token: str,
    _res: ScheduleResult,
    *,
    auth_context: AuthContext | None = None,
) -> bytes:
    """Caches serialized `.xlsx` bytes keyed on the schedule's deterministic revision token."""
    ctx = require_manager(auth_context)
    return _cached_export_schedule_excel_bytes(revision_token, _res, _auth_context=ctx)


_cached_export_schedule_excel.clear = _cached_export_schedule_excel_bytes.clear  # type: ignore[attr-defined]


def render_sidebar(
    cd: CycleDateConfig | None = None,
    published_blocks: list[tuple[str, str, ScheduleResult, bool]] | None = None,
) -> bool:
    auth_ctx = get_current_auth_context()
    is_manager = _is_manager_authenticated(auth_ctx)
    db_degraded = bool(st.session_state.get("db_read_error", False))
    cd = cd if cd is not None else st.session_state.cycle_dates
    published_blocks = (
        published_blocks
        if published_blocks is not None
        else _get_published_schedule_blocks()
    )

    anchor_ref = False
    with st.sidebar:
        st.subheader("🔐 Role & Access Control")
        if is_manager:
            st.success(
                f"Unlocked as Manager:\n**{st.session_state.authenticated_manager_email}**"
            )
            if st.button(
                "🔒 Lock Manager Mode (Switch to Driver View)", width="stretch"
            ):
                logout_manager()
                st.rerun()
        else:
            with st.expander("🔑 Manager Login (Dispatch Only)", expanded=False):
                st.caption(
                    "Enter a Designated Manager Email and Access PIN to unlock schedule editing, "
                    "Draft Sandbox, CP-SAT solving, and swap approvals."
                )
                with st.form("sidebar_manager_login_form", clear_on_submit=True):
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
                    if st.form_submit_button(
                        "🔓 Unlock Manager Mode",
                        type="primary",
                        width="stretch",
                    ):
                        ok, msg = authenticate_manager(login_email, login_pin)
                        if not ok:
                            st.error(msg)
                        else:
                            # Hydrate manager-only datasets (drafts, history, email logs) immediately on unlock.
                            try:
                                _refresh_session_cache_from_db(
                                    auth_context=get_current_auth_context()
                                )
                            except (
                                SQLAlchemyError,
                                DatabaseConfigurationError,
                                OSError,
                                TimeoutError,
                                RuntimeError,
                            ):
                                logger.exception(
                                    "Failed to hydrate manager session state after sidebar unlock."
                                )
                            st.rerun()

        st.divider()

        if is_manager:
            with st.expander("🛡️ Security: Passcode & Driver PINs", expanded=False):
                st.caption(
                    "Rotating the shared app passcode immediately signs out active Driver sessions "
                    "on their next interaction."
                )
                with st.form("sidebar_rotate_passcode_form", clear_on_submit=True):
                    new_passcode = st.text_input(
                        "New Shared App Passcode:",
                        type="password",
                        placeholder="Minimum 4 characters",
                        key="sidebar_new_app_passcode",
                    )
                    confirm_passcode = st.text_input(
                        "Confirm New Passcode:",
                        type="password",
                        placeholder="Re-enter new passcode",
                        key="sidebar_confirm_app_passcode",
                    )
                    if st.form_submit_button(
                        "🔄 Rotate Shared App Passcode",
                        width="stretch",
                        disabled=db_degraded,
                    ):
                        if not new_passcode.strip():
                            st.error("Please enter a new shared app passcode.")
                        elif new_passcode.strip() != confirm_passcode.strip():
                            st.error("Passcode entries do not match.")
                        else:
                            try:
                                rec = run_async(
                                    rotate_shared_app_passcode(
                                        new_passcode.strip(),
                                        auth_context=auth_ctx,
                                    )
                                )
                                st.success(
                                    f"Rotated shared app passcode (version {rec.passcode_version}). "
                                    "Active Driver sessions will be prompted for the new passcode."
                                )
                            except (ValueError, AuthorizationError) as exc:
                                st.error(str(exc))
                            except (
                                SQLAlchemyError,
                                DatabaseConfigurationError,
                                OSError,
                                TimeoutError,
                                RuntimeError,
                            ):
                                logger.exception(
                                    "Failed to rotate shared app passcode."
                                )
                                st.error(
                                    "Unable to rotate the shared passcode right now. Please try again."
                                )

                st.divider()
                roster_names = sorted(
                    d.name for d in st.session_state.get("drivers", [])
                )
                if roster_names:
                    reset_drv = st.selectbox(
                        "Reset Driver Personal PIN:",
                        options=roster_names,
                        key="sidebar_reset_driver_pin_select",
                    )
                    if st.button(
                        "🔑 Clear Selected Driver PIN",
                        width="stretch",
                        disabled=db_degraded,
                        key="sidebar_btn_reset_driver_pin",
                    ):
                        try:
                            run_async(
                                manager_reset_driver_pin(
                                    reset_drv,
                                    auth_context=auth_ctx,
                                )
                            )
                            st.success(
                                f"Cleared personal PIN for **{reset_drv}**. "
                                "They can now set a new 4–6 digit PIN on their next access, and any "
                                "session still using the old PIN is signed out of it on its next click."
                            )
                        except (ValueError, AuthorizationError) as exc:
                            st.error(str(exc))
                        except (
                            SQLAlchemyError,
                            DatabaseConfigurationError,
                            OSError,
                            TimeoutError,
                            RuntimeError,
                        ):
                            logger.exception(
                                "Failed to reset Driver PIN for %s.", reset_drv
                            )
                            st.error(
                                "Unable to reset Driver PIN right now. Please try again."
                            )

            st.divider()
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
                help=(
                    "When enabled, keeps unaffected drivers on their currently assigned vehicles "
                    "and days, only redistributing shifts needed to balance grounded vehicles "
                    "using 30-day rolling shift history."
                ),
            )
            use_rank_priority_mode = st.checkbox(
                "Rank-Prioritized Shift Allocation",
                value=bool(st.session_state.config.use_rank_priority_mode),
                key="sidebar_use_rank_priority_mode",
                help=(
                    "When enabled (and Ranking Policy is ON in 🏆 Driver Rankings & Priority), "
                    "solves group drivers by Attendance Priority Tier (Tier 1 before Tier 2), "
                    "rank within each tier by Performance Score, protect Hard Floors, apply "
                    "Two-Tier reliability bounds, and award surplus/preferred shifts by shift "
                    "rank (`D-013c`)."
                ),
            )
            consistency_live_unlocked = is_schedule_consistency_env_enabled()
            if consistency_live_unlocked:
                enable_schedule_consistency = st.checkbox(
                    "Stabilize Week-to-Week Working Days (Stage 3B)",
                    value=bool(st.session_state.config.enable_schedule_consistency),
                    key="sidebar_enable_schedule_consistency",
                    help=(
                        "Optimizes week-to-week calendar-weekday consistency AFTER locking "
                        "coverage, weekend rest, and individual weekly shift allocations (`D-016`)."
                    ),
                )
            else:
                enable_schedule_consistency = False
            anchor_ref = st.checkbox(
                "Anchor Tie-Breaker to Reference Rotation", value=False
            )
            st.session_state["sidebar_anchor_ref"] = bool(anchor_ref)

            st.subheader("🔒 Mid-Cycle Lock / Effective Date")
            lock_options = {0: "Full 2-Week Solve (No Locked Days)"}
            for d_idx, _wk_num, d_lbl, iso_dt in cd.day_labels:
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
                help=(
                    "Pick the day a mid-week change happens (e.g. Fri 30th). "
                    "All days before that date are hard-locked so historical shifts never change."
                ),
            )
            if (
                not db_degraded
                and selected_freeze_idx != st.session_state.config.freeze_before_day_idx
            ):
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
                try:
                    _persist_and_sync_state(
                        re_solve=False,
                        fleet_updates=updated_fleet,
                        config_update=updated_cfg,
                        auth_context=auth_ctx,
                    )
                except AuthorizationError as exc:
                    st.error(str(exc))
                except (
                    ValueError,
                    SQLAlchemyError,
                    DatabaseConfigurationError,
                    OSError,
                    TimeoutError,
                    RuntimeError,
                ):
                    logger.exception("Failed to save mid-cycle effective freeze date.")
                    st.error(
                        "Unable to save the effective freeze date right now. Please try again."
                    )

            confirm_factory_reset = st.checkbox(
                "Confirm Factory Reset (resets primary active cycle only)",
                value=False,
                disabled=db_degraded,
                key="sidebar_confirm_factory_reset",
            )

            col1, col2 = st.columns(2)
            with col1:
                if st.button(
                    "🚀 Solve Schedule",
                    type="primary",
                    width="stretch",
                    disabled=db_degraded,
                ):
                    updated_cfg = SolverConfig(
                        **{
                            **st.session_state.config.__dict__,
                            "time_limit_seconds": float(time_limit),
                            "enforce_exact_weekly_targets": bool(strict_weekly),
                            "preserve_existing_schedule": bool(preserve_existing),
                            "use_rank_priority_mode": bool(use_rank_priority_mode),
                            "enable_schedule_consistency": bool(
                                enable_schedule_consistency
                            ),
                            "freeze_before_day_idx": int(selected_freeze_idx),
                        }
                    )
                    try:
                        if solve_target_mode == "draft":
                            cur_draft_raw = st.session_state.get("draft_payload")
                            base_for_draft = (
                                _deserialize_schedule_result(cur_draft_raw)
                                if cur_draft_raw is not None
                                else deepcopy(st.session_state.schedule_result)
                            )
                            active_roster_now = list(
                                st.session_state.get("drivers") or []
                            )
                            if active_roster_now:
                                base_for_draft.driver_profiles = (
                                    _reconcile_driver_profiles_with_active_roster(
                                        base_for_draft,
                                        active_roster_now,
                                        preserve_active_roster_profiles=False,
                                    )
                                )
                                base_for_draft.system_params.total_driver_headcount = (
                                    len(base_for_draft.driver_profiles)
                                )
                                base_for_draft.system_params.morning_drivers_headcount = sum(
                                    1
                                    for d in base_for_draft.driver_profiles
                                    if d.shift_type == "Morning"
                                )
                                base_for_draft.system_params.afternoon_drivers_headcount = sum(
                                    1
                                    for d in base_for_draft.driver_profiles
                                    if d.shift_type == "Afternoon"
                                )
                            preceding_blk = find_immediately_preceding_published_block(
                                base_for_draft.cycle_dates,
                                published_blocks,
                            )
                            draft_consistency_refs = (
                                resolve_consistency_reference_blocks(
                                    base_for_draft.cycle_dates,
                                    published_blocks,
                                    archive_snapshots_map=st.session_state.get(
                                        "archive_snapshots_map"
                                    ),
                                )
                            )
                            draft_rank_load: RankingLoadResult | None = None
                            if bool(updated_cfg.use_rank_priority_mode):
                                try:
                                    raw_sb_rank = run_async(
                                        _load_live_ranking_snapshots_for_solve_async(
                                            base_for_draft.driver_profiles,
                                            auth_context=auth_ctx,
                                            return_load_result=True,
                                        )
                                    )
                                    draft_rank_load = _coerce_ranking_load_result(
                                        raw_sb_rank
                                    )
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
                                    logger.warning(
                                        "Ranking snapshots unavailable in Sidebar draft solve: %s",
                                        exc,
                                    )
                                    draft_rank_load = RankingLoadResult(
                                        policy_enabled=None,
                                        snapshots=None,
                                        error=str(exc),
                                    )
                            (
                                draft_ranking_snapshots,
                                draft_policy_off,
                                draft_ranking_err,
                            ) = _unpack_ranking_load_for_solver(
                                updated_cfg, draft_rank_load
                            )
                            prev_ref_for_draft = (
                                base_for_draft
                                if (
                                    int(updated_cfg.freeze_before_day_idx) > 0
                                    or (
                                        preserve_existing
                                        and is_valid_historical_reference_schedule(
                                            base_for_draft
                                        )
                                    )
                                )
                                else None
                            )
                            solver = FleetScheduleSolver(
                                fleet=base_for_draft.fleet,
                                drivers=base_for_draft.driver_profiles,
                                system_params=base_for_draft.system_params,
                                cycle_dates=base_for_draft.cycle_dates,
                                config=updated_cfg,
                                previous_result=prev_ref_for_draft,
                                preceding_published_block=preceding_blk,
                                ranking_snapshots=draft_ranking_snapshots,
                                consistency_reference_blocks=draft_consistency_refs,
                                ranking_policy_disabled=draft_policy_off,
                                ranking_load_error=draft_ranking_err,
                            )
                            solved_draft = solver.solve(anchor_to_reference=anchor_ref)
                            if not is_solution_status(solved_draft.status):
                                st.error(
                                    f"Draft solve did not produce a verified solution ({solved_draft.status}); "
                                    "existing Draft Sandbox was preserved."
                                )
                            else:
                                solved_draft.status = f"DRAFT — {solved_draft.status}"
                                run_async(
                                    _save_draft_bundle_to_db(
                                        _serialize_schedule_result(
                                            solved_draft,
                                            block_label=f"Draft: {solved_draft.cycle_dates.window_summary}",
                                            notes="Solved in Draft Sandbox",
                                        ),
                                        auth_context=auth_ctx,
                                    )
                                )
                                _refresh_session_cache_from_db(auth_context=auth_ctx)
                                st.success(
                                    f"Solved in Draft Sandbox ({solved_draft.status})! "
                                    "Open the 🧪 Draft Sandbox tab to fine-tune or publish."
                                )
                                st.rerun()
                        else:
                            solved_res = _persist_and_sync_state(
                                re_solve=True,
                                anchor_ref=anchor_ref,
                                config_update=updated_cfg,
                                auth_context=auth_ctx,
                            )
                            res_solve = (
                                solved_res
                                if solved_res is not None
                                else st.session_state.schedule_result
                            )
                            if not is_solution_status(res_solve.status):
                                if "INFEASIBLE" in res_solve.status:
                                    st.error(
                                        "No feasible schedule found! Check if you have enough "
                                        "available drivers on every day to cover all Active vehicles."
                                    )
                                else:
                                    st.error(
                                        f"Live schedule solve did not produce a verified solution ({res_solve.status}); "
                                        "live schedule and settings were preserved untouched."
                                    )
                            else:
                                st.success(
                                    f"Solved ({res_solve.status}) & saved to PostgreSQL!"
                                )
                                st.rerun()
                    except AuthorizationError as exc:
                        st.error(str(exc))
                    except (
                        ValueError,
                        SQLAlchemyError,
                        DatabaseConfigurationError,
                        OSError,
                        TimeoutError,
                        RuntimeError,
                    ):
                        logger.exception("Sidebar schedule solve failed.")
                        st.error(
                            "Unable to complete schedule solve right now. Check logs for details."
                        )

            with col2:
                if st.button(
                    "🔄 Factory Reset",
                    width="stretch",
                    disabled=(not confirm_factory_reset) or db_degraded,
                ):
                    try:
                        run_async(reset_persistent_app_state(auth_context=auth_ctx))
                        preserved = {
                            k: st.session_state[k]
                            for k in _PRESERVED_AUTH_SESSION_KEYS
                            if k in st.session_state
                        }
                        for k in list(st.session_state.keys()):
                            del st.session_state[k]
                        for k, v in preserved.items():
                            st.session_state[k] = v
                        st.rerun()
                    except AuthorizationError as exc:
                        st.error(str(exc))
                    except (
                        SQLAlchemyError,
                        DatabaseConfigurationError,
                        OSError,
                        TimeoutError,
                        RuntimeError,
                    ):
                        logger.exception("Factory reset failed.")
                        st.error(
                            "Factory Reset could not be completed due to a database error."
                        )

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
                    else (
                        "🧪 Load into Draft Sandbox"
                        if x == "draft"
                        else "➕ Stack on Top of Active Schedule"
                    )
                ),
                key="sidebar_xlsx_dest",
            )
            sync_import_to_archive = st.checkbox(
                "Also Save to Past Archive & Sync 30-Day Shifts",
                value=True,
                key="sidebar_sync_import_archive",
            )
            if uploaded_xlsx is not None and st.button(
                "✅ Apply Imported Excel Schedule",
                type="primary",
                width="stretch",
                disabled=db_degraded,
            ):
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
                        imported_res.status = (
                            f"DRAFT (Imported from {uploaded_xlsx.name})"
                        )
                        run_async(
                            _save_draft_bundle_to_db(
                                _serialize_schedule_result(
                                    imported_res,
                                    block_label=f"Draft: {imported_res.cycle_dates.window_summary}",
                                    notes=f"Imported from {uploaded_xlsx.name}",
                                ),
                                auth_context=auth_ctx,
                            )
                        )
                        _refresh_session_cache_from_db(auth_context=auth_ctx)
                        st.success(
                            f"Loaded `{uploaded_xlsx.name}` into the 🧪 Draft Sandbox!"
                        )
                    elif import_dest == "stack":
                        try:
                            _add_or_update_stacked_schedule_block(
                                imported_res,
                                block_label=imp_label,
                                notes=f"Imported from {uploaded_xlsx.name} and stacked",
                                auth_context=auth_ctx,
                            )
                        except ValueError as exc:
                            st.error(str(exc))
                        else:
                            st.success(
                                f"Stacked `{uploaded_xlsx.name}` ({imp_label}) onto the live schedule!"
                            )
                            st.rerun()
                    else:
                        _apply_imported_excel_schedule(
                            imported_res,
                            also_archive_and_sync_history=sync_import_to_archive,
                            archive_label=imp_label,
                            archive_notes=(
                                f"Imported from edited Excel ({uploaded_xlsx.name}) "
                                "with call-out/shift-pickup updates."
                            ),
                            auth_context=auth_ctx,
                        )
                        st.success(
                            f"Imported `{uploaded_xlsx.name}` ({len(imported_res.assignments)} shifts) "
                            "and updated PostgreSQL!"
                        )
                        st.rerun()
                    if import_dest == "draft":
                        st.rerun()
                except (ValueError, AuthorizationError) as exc:
                    st.error(f"Could not import Excel file: {exc}")
                except (
                    SQLAlchemyError,
                    DatabaseConfigurationError,
                    OSError,
                    TimeoutError,
                    RuntimeError,
                ):
                    logger.exception("Sidebar Excel import failed.")
                    st.error(
                        "Could not import the Excel workbook. Verify the file format and try again."
                    )

            st.divider()
            st.subheader("💾 Save to Past Schedule Archive")
            archive_label = st.text_input(
                "Cycle Name", value=f"Cycle: {cd.window_summary}"
            )
            archive_notes = st.text_input(
                "Archive Notes", value="Completed 2-week rotation"
            )
            if st.button(
                "📌 Save Current Schedule to History",
                width="stretch",
                disabled=db_degraded,
            ):
                try:
                    rec = archive_current_schedule_sync(
                        st.session_state.schedule_result,
                        cycle_label=archive_label,
                        notes=archive_notes,
                        auth_context=auth_ctx,
                    )
                    run_async(
                        _save_archive_snapshot_to_db(
                            rec.record_id,
                            st.session_state.schedule_result,
                            archive_label,
                            archive_notes,
                            auth_context=auth_ctx,
                        )
                    )
                    _refresh_session_cache_from_db(auth_context=auth_ctx)
                    st.success(
                        f"Saved '{archive_label}' (with full 14-day schedule snapshot) to history database!"
                    )
                except AuthorizationError as exc:
                    st.error(str(exc))
                except (
                    ValueError,
                    SQLAlchemyError,
                    DatabaseConfigurationError,
                    OSError,
                    TimeoutError,
                    RuntimeError,
                ):
                    logger.exception("Failed to archive schedule from sidebar.")
                    st.error(
                        "Could not save the schedule archive right now. Please try again."
                    )
            st.divider()
        else:
            anchor_ref = False
            st.session_state["sidebar_anchor_ref"] = False
            if auth_ctx.has_app_access:
                if st.button(
                    "🔄 Refresh Schedule",
                    width="stretch",
                    key="sidebar_driver_refresh_schedule",
                ):
                    try:
                        _refresh_session_cache_from_db(
                            auth_context=auth_ctx,
                            raise_on_primary_error=True,
                        )
                        st.session_state["db_read_error"] = False
                        st.session_state["initialized_from_disk"] = True
                        st.session_state["_schedule_auto_refreshed_notice"] = (
                            "🔄 Schedule refreshed with the latest published updates."
                        )
                    except AuthorizationError as exc:
                        st.error(str(exc))
                    except (
                        SQLAlchemyError,
                        DatabaseConfigurationError,
                        OSError,
                        TimeoutError,
                        RuntimeError,
                    ):
                        logger.exception("Driver sidebar schedule refresh failed.")
                        st.error(
                            "Unable to refresh the schedule right now. Please try again shortly."
                        )
                    else:
                        st.rerun()
                st.caption(
                    "📅 Drivers: export your own shifts from the **Individual Schedule** tab "
                    "(.ics / Google Calendar)."
                )

        # The workbook is a Manager artifact: its Control_Panel sheet carries every driver's
        # targets, priority boosts, 30-day counts and custom notes, and its master/individual
        # sheets name called-out drivers and PTO days (Invariant 4 / D-003).
        if is_manager:
            st.subheader("📤 Download Schedule (.xlsx)")
            if len(published_blocks) > 1:
                dl_blk_idx = st.selectbox(
                    "Select Published Block to Download:",
                    options=list(range(len(published_blocks))),
                    format_func=lambda i: (
                        f"B{i + 1}: {published_blocks[i][2].cycle_dates.window_summary}"
                    ),
                    key="sidebar_dl_block_select",
                )
                dl_res = published_blocks[dl_blk_idx][2]
                dl_fname = f"Fleet_Hub_Schedule_{dl_res.cycle_dates.week1_start.isoformat()}.xlsx"
            else:
                dl_res = st.session_state.schedule_result
                dl_fname = "Fleet_Hub_Driver_Master_and_Individual_Schedules.xlsx"

            rev_token = _compute_schedule_revision_token(dl_res)
            excel_bytes = _cached_export_schedule_excel(
                rev_token, dl_res, auth_context=auth_ctx
            )
            st.download_button(
                label="⬇️ Download Fleet Hub Schedule (.xlsx)",
                data=excel_bytes,
                file_name=dl_fname,
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                type="primary",
                width="stretch",
            )
    return bool(anchor_ref)
