"""
Tier 4 Application Root: Orchestrates Tier 3 UI Views.
Enforces the shared app entry passcode gate and `passcode_version` check
before hydrating operational data or rendering the top hub banner / sidebar.
"""

from __future__ import annotations

import logging
from typing import Any

import streamlit as st
from sqlalchemy.exc import SQLAlchemyError

from src.auth import (
    AuthorizationError,
    _is_manager_authenticated,
    authenticate_app_passcode,
    authenticate_manager,
    clear_driver_pin_session,
    get_current_auth_context,
    purge_manager_only_session_keys,
    purge_manager_performance_session_keys,
    purge_manager_ranking_session_keys,
    snapshot_auth_session_state,
    sync_auth_session_state,
    verify_session_driver_pin_current,
    verify_session_passcode_current,
)
from src.database import DatabaseConfigurationError
from src.history_store import run_async
from src.schedule_manager import (
    _get_published_schedule_blocks,
    _init_session_state,
)
from src.ui.availability_rules_tab import _render_availability_rules_tab
from src.ui.callout_stats_tab import _render_callout_stats_tab
from src.ui.control_panel_tab import _render_control_panel_tab
from src.ui.draft_sandbox_tab import _render_draft_sandbox_tab
from src.ui.individual_schedule import _render_individual_driver_schedule_view
from src.ui.master_board import _render_master_schedule_section
from src.ui.past_schedules_tab import _render_past_schedules_tab
from src.ui.performance_tab import PERFORMANCE_TAB_LABEL, render_performance_tab
from src.ui.sidebar import render_sidebar
from src.ui.styles import _inject_custom_ui_styles, _render_top_hub_banner
from src.ui.swap_portal_tab import _render_shift_swap_portal_tab

logger = logging.getLogger(__name__)


def _render_entry_passcode_gate(*, notice: str | None = None) -> None:
    """Renders the unauthenticated entry gate without hydrating any operational data."""
    st.title("🔐 Fleet Hub Fleet Scheduler — Access Gate")
    st.caption("Enter the shared app access passcode to view published schedules.")

    if notice:
        st.warning(notice)

    with st.form("entry_passcode_form", clear_on_submit=True):
        passcode_input = st.text_input(
            "Shared App Access Passcode:",
            type="password",
            placeholder="Enter shared passcode",
            key="entry_passcode_input",
        )
        submitted = st.form_submit_button("🔓 Enter Scheduler", type="primary")
        if submitted:
            auth_snapshot = snapshot_auth_session_state()
            try:
                ok, err_msg = run_async(
                    authenticate_app_passcode(
                        passcode_input, session_state=auth_snapshot
                    )
                )
            except (
                SQLAlchemyError,
                DatabaseConfigurationError,
                OSError,
                TimeoutError,
                RuntimeError,
            ):
                logger.exception(
                    "Database error while verifying shared app passcode at entry gate."
                )
                st.error(
                    "Unable to verify the shared passcode because the database is temporarily unreachable. "
                    "Please try again shortly."
                )
                return
            finally:
                sync_auth_session_state(auth_snapshot)

            if ok:
                st.rerun()
            else:
                st.error(err_msg)

    with (
        st.expander("🔑 Dispatch Manager Login", expanded=False),
        st.form("entry_manager_login_form", clear_on_submit=True),
    ):
        mgr_email = st.text_input(
            "Designated Manager Email:",
            placeholder="e.g., fleet.manager@example.com",
            key="entry_mgr_email_input",
        )
        mgr_pin = st.text_input(
            "Manager Access PIN:",
            type="password",
            placeholder="Enter Manager PIN",
            key="entry_mgr_pin_input",
        )
        mgr_submitted = st.form_submit_button("🔓 Unlock Manager Mode", type="primary")
        if mgr_submitted:
            ok, result_msg = authenticate_manager(mgr_email, mgr_pin)
            if ok:
                st.rerun()
            else:
                st.error(result_msg)


def _drop_stale_driver_pin_session(auth_snapshot: dict[str, Any]) -> None:
    """
    Ends a personal Driver PIN session that a Dispatch Manager reset has made stale.
    Runs on every rerun, before any tab or button handler, so the old PIN stops unlocking
    private details and swap submissions on the very next click. Access to the shared
    (passcode-level) views stays, since the passcode itself is still current.
    """
    try:
        run_async(verify_session_driver_pin_current(session_state=auth_snapshot))
    except AuthorizationError as exc:
        clear_driver_pin_session(session_state=auth_snapshot)
        st.warning(str(exc))
    except (
        SQLAlchemyError,
        DatabaseConfigurationError,
        OSError,
        TimeoutError,
        RuntimeError,
    ):
        logger.exception("Database error while verifying active Driver PIN version.")
        # Fail closed for personal data only: drop the PIN identity rather than trusting it.
        clear_driver_pin_session(session_state=auth_snapshot)
        st.warning(
            "Couldn't confirm your Driver PIN is still current, so your personal details are "
            "locked for now. Verify your PIN again once the connection is back."
        )


def _enforce_entry_passcode_gate() -> bool:
    """
    Verifies that the current session holds a valid Manager session or a current
    shared app passcode matching the authoritative `passcode_version` in PostgreSQL,
    then drops a personal Driver PIN identity whose `pin_version` is no longer current.

    Returns `True` when access is granted, or renders the entry gate and returns `False`.
    """
    ctx = get_current_auth_context()
    if ctx.is_manager:
        return True

    notice: str | None = None
    if ctx.passcode_verified and ctx.passcode_version is not None:
        auth_snapshot = snapshot_auth_session_state()
        try:
            run_async(verify_session_passcode_current(session_state=auth_snapshot))
        except AuthorizationError as exc:
            notice = str(exc)
        except (
            SQLAlchemyError,
            DatabaseConfigurationError,
            OSError,
            TimeoutError,
            RuntimeError,
        ):
            logger.exception(
                "Database error while verifying active session passcode version."
            )
            # Fail closed by re-showing the gate, but leave `db_read_error` alone: only
            # `_init_session_state` clears it, and only on a fresh load, so setting it here
            # would pin an already-hydrated session in read-only mode after a transient blip.
            notice = (
                "Database connectivity is currently unavailable to verify your session. "
                "Please retry once connectivity is restored."
            )
        else:
            _drop_stale_driver_pin_session(auth_snapshot)
            return True
        finally:
            sync_auth_session_state(auth_snapshot)

    purge_manager_only_session_keys()
    _render_entry_passcode_gate(notice=notice)
    return False


def main() -> None:
    st.set_page_config(
        page_title="7-Vehicle Dynamic Fleet Scheduling System",
        page_icon="🚐",
        layout="wide",
        initial_sidebar_state="expanded",
    )

    if not _enforce_entry_passcode_gate():
        return

    _init_session_state()
    _inject_custom_ui_styles()
    _render_top_hub_banner()

    if st.session_state.get("db_read_error", False):
        st.error(
            "⚠️ **Database Degraded (Read-Only Mode):** Could not load live schedule data from "
            "PostgreSQL during startup. Schedule solves, edits, imports, and security changes are "
            "disabled until database connectivity is restored."
        )

    refresh_notice = st.session_state.pop("_schedule_auto_refreshed_notice", None)
    if refresh_notice:
        st.info(
            str(refresh_notice)
            if isinstance(refresh_notice, str)
            else "🔄 Schedule updated automatically with the latest published changes."
        )

    render_sidebar()

    is_manager = _is_manager_authenticated()
    published_blocks = _get_published_schedule_blocks()

    if not is_manager:
        purge_manager_performance_session_keys()
        purge_manager_ranking_session_keys()
        driver_tabs = st.tabs(
            [
                "📅 Master Schedule Board",
                "👤 My Individual Schedule",
                "🔄 Shift Swap & Time-Off Portal",
            ]
        )
        with driver_tabs[0]:
            _render_master_schedule_section(
                st.session_state.get("schedule_result"),
                published_blocks=published_blocks,
                key_prefix="driver_master",
                board_mode="driver_pickup",
            )
        with driver_tabs[1]:
            _render_individual_driver_schedule_view(
                st.session_state.get("schedule_result"),
                published_blocks=published_blocks,
                key_prefix="driver_indiv",
            )
        with driver_tabs[2]:
            _render_shift_swap_portal_tab(is_manager=False)
    else:
        (
            tab_cp,
            tab_draft,
            tab_master,
            tab_indiv,
            tab_rules,
            tab_history,
            tab_swaps,
            tab_stats,
            tab_performance,
        ) = st.tabs(
            [
                "🎛️ Interactive Control Panel",
                "🧪 Draft Schedule Sandbox",
                "📅 7-Vehicle Master Schedule",
                "👤 Individual Driver Schedules",
                "📋 Driver Availability & Custom Rules",
                "🗂️ Past Schedules & Priority Boosts",
                "🔄 Shift Swap & Time-Off Portal",
                "📊 Call-Out & Reliability Stats",
                PERFORMANCE_TAB_LABEL,
            ]
        )

        st.session_state["_ranking_rerun_memo"] = {}
        try:
            with tab_cp:
                _render_control_panel_tab()
            with tab_draft:
                _render_draft_sandbox_tab()
            with tab_master:
                _render_master_schedule_section(
                    st.session_state.get("schedule_result"),
                    published_blocks=published_blocks,
                    key_prefix="mgr_master",
                    board_mode="manager_live_edit",
                )
            with tab_indiv:
                _render_individual_driver_schedule_view(
                    st.session_state.get("schedule_result"),
                    published_blocks=published_blocks,
                    key_prefix="mgr_indiv",
                )
            with tab_rules:
                _render_availability_rules_tab()
            with tab_history:
                _render_past_schedules_tab()
            with tab_swaps:
                _render_shift_swap_portal_tab(is_manager=True)
            with tab_stats:
                _render_callout_stats_tab()
            with tab_performance:
                render_performance_tab(
                    auth_context=get_current_auth_context(),
                    db_degraded=bool(st.session_state.get("db_read_error", False)),
                )
        finally:
            st.session_state.pop("_ranking_rerun_memo", None)


if __name__ == "__main__":
    main()
