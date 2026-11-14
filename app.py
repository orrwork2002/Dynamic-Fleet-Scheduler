#!/usr/bin/env python3
"""
Tier 4 Application Root: Orchestrates Tier 3 UI Views.
Generated according to refactoring_blueprint.txt.
"""

from __future__ import annotations

import streamlit as st

from src.auth import _is_manager_authenticated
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
from src.ui.sidebar import render_sidebar
from src.ui.styles import _inject_custom_ui_styles, _render_top_hub_banner
from src.ui.swap_portal_tab import _render_shift_swap_portal_tab


def main() -> None:
    st.set_page_config(
        page_title="7-Vehicle Dynamic Fleet Scheduling System",
        page_icon="🚐",
        layout="wide",
        initial_sidebar_state="expanded",
    )

    _init_session_state()
    _inject_custom_ui_styles()
    _render_top_hub_banner()
    render_sidebar()

    is_manager = _is_manager_authenticated()
    published_blocks = _get_published_schedule_blocks()

    if not is_manager:
        driver_tabs = st.tabs([
            "📅 Master Schedule Board",
            "👤 My Individual Schedule",
            "🔄 Shift Swap & Time-Off Portal",
        ])
        with driver_tabs[0]:
            _render_master_schedule_section(
                st.session_state.get("schedule_result"),
                published_blocks=published_blocks,
                key_prefix="driver_master",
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
        ) = st.tabs([
            "🎛️ Interactive Control Panel",
            "🧪 Draft Schedule Sandbox",
            "📅 7-Vehicle Master Schedule",
            "👤 Individual Driver Schedules",
            "📋 Driver Availability & Custom Rules",
            "🗂️ Past Schedules & Priority Boosts",
            "🔄 Shift Swap & Time-Off Portal",
            "📊 Call-Out & Reliability Stats",
        ])

        with tab_cp:
            _render_control_panel_tab()
        with tab_draft:
            _render_draft_sandbox_tab()
        with tab_master:
            _render_master_schedule_section(
                st.session_state.get("schedule_result"),
                published_blocks=published_blocks,
                key_prefix="mgr_master",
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


if __name__ == "__main__":
    main()