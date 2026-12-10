"""Unit tests for Fleet Hub date helpers, smart date/block selection, and schedule highlights."""

from __future__ import annotations

import logging
from copy import deepcopy
from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from streamlit.testing.v1 import AppTest

from src.attendance_service import (
    _coerce_item_date,
    _pacific_today,
    find_default_block_index_for_date,
    find_default_shift_index_for_date,
)
from src.auth import AuthContext
from src.default_data import (
    build_control_panel_baseline_result,
    get_default_drivers,
    get_default_fleet,
)
from src.models import (
    HUB_TIMEZONE,
    SEAT_2_SUFFIX,
    CycleDateConfig,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    get_hub_today,
)
from src.swap_routes import CallOutRecordResponse
from src.ui.individual_schedule import (
    _build_driver_calendar_weeks_html,
    _build_individual_dataframe,
    _style_individual_dataframe,
)
from src.ui.master_board import (
    _build_master_dataframe,
    _build_visual_master_board_html,
    _style_master_dataframe,
)
from src.ui.styles import _inject_custom_ui_styles


def _make_baseline_block(week_start: date = date(2026, 10, 25)) -> ScheduleResult:
    fleet = deepcopy(get_default_fleet())
    drivers = deepcopy(get_default_drivers())
    return build_control_panel_baseline_result(
        fleet=fleet,
        drivers=drivers,
        system_params=SystemConstraintParams(),
        cycle_dates=CycleDateConfig(week1_start=week_start),
        config=SolverConfig(),
    )


def test_get_hub_today_respects_pacific_timezone_and_warns_on_invalid_tz(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verifies `get_hub_today` uses America/Los_Angeles and logs warning on invalid zone fallback."""
    assert HUB_TIMEZONE == "America/Los_Angeles"
    assert isinstance(get_hub_today(), date)

    with caplog.at_level(logging.WARNING, logger="src.models"):
        fallback = get_hub_today("Invalid/Timezone_Name")
    assert isinstance(fallback, date)
    assert any("Invalid/Timezone_Name" in rec.message for rec in caplog.records)

    # 2026-11-20 02:30 UTC == 2026-11-19 18:30 PST (America/Los_Angeles)
    utc_evening = datetime(2026, 11, 20, 2, 30, tzinfo=UTC)

    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return utc_evening.astimezone(tz) if tz is not None else utc_evening.replace(tzinfo=None)

    with patch("src.models.datetime", _FrozenDatetime):
        assert get_hub_today("America/Los_Angeles") == date(2026, 11, 19)
        assert get_hub_today("UTC") == date(2026, 11, 20)
        assert _pacific_today() == date(2026, 11, 19)


def test_coerce_item_date_handles_dates_datetimes_iso_strings_and_bad_inputs() -> None:
    """Verifies `_coerce_item_date` parses valid inputs and returns None on malformed values."""
    assert _coerce_item_date(None) is None
    assert _coerce_item_date(date(2026, 11, 5)) == date(2026, 11, 5)
    assert _coerce_item_date(datetime(2026, 11, 5, 18, 45, tzinfo=UTC)) == date(2026, 11, 5)
    assert _coerce_item_date(" 2026-11-05 ") == date(2026, 11, 5)
    assert _coerce_item_date("2026-11-05T14:20:00Z") == date(2026, 11, 5)
    assert _coerce_item_date("not-a-date-at-all") is None
    assert _coerce_item_date("2026-11") is None
    assert _coerce_item_date(12345) is None


def test_find_default_shift_index_for_date_matches_exact_closest_and_malformed() -> None:
    """Verifies exact match, closest-day tie breaking, default hub today, and malformed-input safety."""
    assert find_default_shift_index_for_date([]) == 0
    assert find_default_shift_index_for_date(["bad", None], target_date=date(2026, 11, 5)) == 0

    shifts = [
        {"calendar_date": "2026-11-01", "shift": "Morning"},
        {"calendar_date": "2026-11-03", "shift": "Morning"},
        {"calendar_date": "2026-11-07", "shift": "Afternoon"},
    ]
    assert (
        find_default_shift_index_for_date(
            shifts,
            target_date=date(2026, 11, 3),
            date_getter=lambda s: s["calendar_date"],
        )
        == 1
    )
    # Tie at delta == 2 days (Nov 3 vs Nov 7 for Nov 5) -> earliest index (1) wins
    assert (
        find_default_shift_index_for_date(
            shifts,
            target_date=date(2026, 11, 5),
            date_getter=lambda s: s["calendar_date"],
        )
        == 1
    )
    # Closest without tie
    assert (
        find_default_shift_index_for_date(
            shifts,
            target_date=date(2026, 11, 8),
            date_getter=lambda s: s["calendar_date"],
        )
        == 2
    )

    # Malformed items where date_getter raises KeyError / AttributeError are skipped cleanly
    mixed: list[dict[str, str]] = [
        {"wrong_key": "2026-11-01"},
        {"calendar_date": "invalid"},
        {"calendar_date": "2026-11-10"},
    ]
    assert (
        find_default_shift_index_for_date(
            mixed,
            target_date=date(2026, 11, 10),
            date_getter=lambda s: s["calendar_date"],
        )
        == 2
    )

    # None target_date falls back to get_hub_today()
    with patch("src.attendance_service.get_hub_today", return_value=date(2026, 11, 7)):
        assert (
            find_default_shift_index_for_date(
                shifts,
                target_date=None,
                date_getter=lambda s: s["calendar_date"],
            )
            == 2
        )


def test_find_default_block_index_for_date_matches_window_and_closest_fallback() -> None:
    """Verifies block selection across 4-tuple blocks, direct CycleDate objects, and boundaries."""
    assert find_default_block_index_for_date([]) == 0

    b1 = SimpleNamespace(cycle_dates=CycleDateConfig(week1_start=date(2026, 10, 25)))
    b2 = SimpleNamespace(cycle_dates=CycleDateConfig(week1_start=date(2026, 11, 8)))
    blocks_4tuple = [
        ("2026-10-25", "Block 1", b1, True),
        ("2026-11-08", "Block 2", b2, False),
    ]

    # Exact boundaries for Block 1 (Oct 25 .. Nov 7) and Block 2 (Nov 8 .. Nov 21)
    assert find_default_block_index_for_date(blocks_4tuple, date(2026, 10, 25)) == 0
    assert find_default_block_index_for_date(blocks_4tuple, date(2026, 11, 7)) == 0
    assert find_default_block_index_for_date(blocks_4tuple, date(2026, 11, 8)) == 1
    assert find_default_block_index_for_date(blocks_4tuple, date(2026, 11, 21)) == 1

    # Outside both blocks -> closest distance wins (Nov 25 is 4 days from b2 end)
    assert find_default_block_index_for_date(blocks_4tuple, date(2026, 11, 25)) == 1
    assert find_default_block_index_for_date(blocks_4tuple, date(2026, 10, 20)) == 0

    # Malformed blocks without cycle_dates are ignored safely
    assert find_default_block_index_for_date([("bad", "x", object(), False)], date(2026, 11, 10)) == 0

    # Default target_date uses get_hub_today()
    with patch("src.attendance_service.get_hub_today", return_value=date(2026, 11, 10)):
        assert find_default_block_index_for_date(blocks_4tuple) == 1


def test_master_board_html_outlines_only_current_day() -> None:
    """Verifies Visual Dispatch Board HTML outlines both AM and PM rows of today across W1, Day 0, W2, and filters."""
    res = _make_baseline_block(date(2026, 10, 25))

    # Day 0 (very first row right below <thead>)
    html_d0 = _build_visual_master_board_html(
        res,
        week_filter=0,
        today=date(2026, 10, 25),
        is_manager=True,
    )
    assert html_d0.count("today-row today-row-am") == 1
    assert html_d0.count("today-row today-row-pm") == 1
    assert "(10-25)</span><span class='today-pill'>TODAY</span>" in html_d0

    # Mid-Week 1
    today_w1 = date(2026, 10, 28)
    html_w1 = _build_visual_master_board_html(
        res,
        week_filter=0,
        today=today_w1,
        is_manager=True,
    )
    assert html_w1.count("today-row today-row-am") == 1
    assert html_w1.count("today-row today-row-pm") == 1
    assert html_w1.count("class='today-pill'>TODAY</span>") == 1
    assert "(10-28)</span><span class='today-pill'>TODAY</span>" in html_w1

    # Filtering to Week 2 excludes Week 1's current day cleanly
    html_filt_w2 = _build_visual_master_board_html(
        res,
        week_filter=2,
        today=today_w1,
        is_manager=True,
    )
    assert "today-row" not in html_filt_w2
    assert "today-pill" not in html_filt_w2

    # Filtering to Week 1 excludes Week 2's current day cleanly
    today_w2 = date(2026, 11, 4)
    html_filt_w1 = _build_visual_master_board_html(
        res,
        week_filter=1,
        today=today_w2,
        is_manager=True,
    )
    assert "today-row" not in html_filt_w1
    assert "today-pill" not in html_filt_w1

    # Today outside the active cycle produces no highlights
    html_outside = _build_visual_master_board_html(
        res,
        week_filter=0,
        today=date(2026, 12, 1),
        is_manager=True,
    )
    assert "today-row" not in html_outside
    assert "today-pill" not in html_outside


def test_master_board_html_multi_block_outlines_only_matching_block() -> None:
    """Verifies stacked multi-block Master Board outlines only the block containing today."""
    block1 = _make_baseline_block(date(2026, 10, 25))
    block2 = _make_baseline_block(date(2026, 11, 8))
    today = date(2026, 11, 10)  # Inside Block 2, Week 1 (displayed as W3)

    b1_html = _build_visual_master_board_html(block1, week_offset=0, today=today, is_manager=True)
    b2_html = _build_visual_master_board_html(block2, week_offset=2, today=today, is_manager=True)

    assert "today-row" not in b1_html
    assert b2_html.count("today-row today-row-am") == 1
    assert b2_html.count("today-row today-row-pm") == 1
    assert ">W3</td>" in b2_html
    assert "(11-10)</span><span class='today-pill'>TODAY</span>" in b2_html


def test_master_board_html_today_coexists_with_driver_highlight() -> None:
    """Verifies today's outline stays intact when filtering/highlighting a specific driver."""
    res = _make_baseline_block(date(2026, 10, 25))
    today = date(2026, 10, 26)
    first_driver = res.driver_profiles[0].name

    html_out = _build_visual_master_board_html(
        res,
        week_filter=0,
        highlight_driver=first_driver,
        today=today,
        is_manager=True,
    )
    assert "today-row today-row-am" in html_out
    assert "today-row today-row-pm" in html_out
    assert "disp-chip-highlight" in html_out


def test_master_board_highlights_preserve_badges_and_driver_redaction() -> None:
    """Verifies frozen, called-out, open, grounded, 2-crew badges and D-003 redaction on today's rows."""
    res = _make_baseline_block(date(2026, 10, 25))
    today_idx = 2  # Tue 27th (2026-10-27)
    today = date(2026, 10, 27)
    res.config.freeze_before_day_idx = 4  # Today is frozen

    v_ids = [v.vehicle_id for v in res.fleet]
    d0, d1, d2 = (d.name for d in res.driver_profiles[:3])
    res.fleet[0].crew_size = 2  # 2-Crew van
    res.grid_lookup[(today_idx, v_ids[0], "Morning")] = d0
    res.grid_lookup[(today_idx, v_ids[0], f"Morning{SEAT_2_SUFFIX}")] = d1
    res.grid_lookup[(today_idx, v_ids[1], "Morning")] = f"CALLED OUT: {d2}"
    res.grid_lookup[(today_idx, v_ids[2], "Morning")] = "OPEN"
    res.grid_lookup[(today_idx, v_ids[3], "Morning")] = "GROUNDED"

    # Manager view sees full call-out attribution on today's outlined row
    mgr_html = _build_visual_master_board_html(res, week_filter=0, today=today, is_manager=True)
    assert "today-row today-row-am" in mgr_html
    assert "today-row today-row-pm" in mgr_html
    assert "🔒 Tue 27th" in mgr_html
    assert f"👥 {d0} + {d1}" in mgr_html
    assert f"🚨 CALLED OUT: {d2}" in mgr_html
    assert "★ OPEN SHIFT" in mgr_html
    assert "— Grounded" in mgr_html

    # Unverified Driver view sees today's outline & badges, but call-out name is redacted
    drv_html = _build_visual_master_board_html(
        res,
        week_filter=0,
        today=today,
        is_manager=False,
        verified_driver_name="",
    )
    assert "today-row today-row-am" in drv_html
    assert "🚨 CALLED OUT" in drv_html
    assert f"CALLED OUT: {d2}" not in drv_html


def test_master_dataframe_and_styler_highlight_current_day() -> None:
    """Verifies Color-Coded Grid DataFrame marks and styles only the current day's AM and PM rows."""
    res = _make_baseline_block(date(2026, 10, 25))
    today = date(2026, 11, 3)  # Tue Nov 3rd (Week 2)

    df = _build_master_dataframe(res, week_filter=0, today=today, is_manager=True)
    today_rows = df[df["Date"] == "2026-11-03"]
    other_rows = df[df["Date"] != "2026-11-03"]

    assert len(today_rows) == 2
    assert all(str(val).startswith("🟢 TODAY •") for val in today_rows["Day"])
    assert not any("TODAY" in str(val) for val in other_rows["Day"])

    styled_html = _style_master_dataframe(df, today=today).to_html()
    assert "rgba(74, 222, 128, 0.22)" in styled_html


def test_individual_calendar_html_highlights_current_week_and_boundaries() -> None:
    """Verifies Individual Calendar highlights only the current week (including Sun/Sat boundaries) and subtly marks today."""
    res = _make_baseline_block(date(2026, 10, 25))
    driver_name = res.driver_profiles[0].name
    mgr_ctx = AuthContext.manager("mgr@example.com")

    # Sunday start of Week 1 & Saturday end of Week 1
    for w1_boundary in (date(2026, 10, 25), date(2026, 10, 31)):
        sections_w1, _, _, _ = _build_driver_calendar_weeks_html(
            res,
            driver_name,
            driver_callouts_by_date={},
            today=w1_boundary,
            auth_context=mgr_ctx,
        )
        assert len(sections_w1) == 2
        assert "cal-week-section cal-week-current" in sections_w1[0]
        assert "class='current-week-pill'>CURRENT WEEK</span>" in sections_w1[0]
        assert sections_w1[0].count("cal-card-today") == 1
        assert sections_w1[0].count("class='cal-today-pill'>TODAY</span>") == 1
        assert "cal-week-current" not in sections_w1[1]
        assert "cal-card-today" not in sections_w1[1]

    # Sunday start of Week 2 & mid-Week 2
    for w2_date in (date(2026, 11, 1), date(2026, 11, 5)):
        sections_w2, _, _, _ = _build_driver_calendar_weeks_html(
            res,
            driver_name,
            driver_callouts_by_date={},
            today=w2_date,
            auth_context=mgr_ctx,
        )
        assert "cal-week-current" not in sections_w2[0]
        assert "cal-card-today" not in sections_w2[0]
        assert "cal-week-section cal-week-current" in sections_w2[1]
        assert "class='current-week-pill'>CURRENT WEEK</span>" in sections_w2[1]
        assert sections_w2[1].count("cal-card-today") == 1
        assert sections_w2[1].count("class='cal-today-pill'>TODAY</span>") == 1

    # Date outside cycle
    sections_out, _, _, _ = _build_driver_calendar_weeks_html(
        res,
        driver_name,
        driver_callouts_by_date={},
        today=date(2026, 12, 15),
        auth_context=mgr_ctx,
    )
    assert all("cal-week-current" not in sec for sec in sections_out)
    assert all("cal-card-today" not in sec for sec in sections_out)


def test_individual_calendar_multi_block_highlights_only_matching_week() -> None:
    """Verifies stacked multi-block schedules highlight strictly the one week containing today."""
    block1 = _make_baseline_block(date(2026, 10, 25))
    block2 = _make_baseline_block(date(2026, 11, 8))
    driver_name = block1.driver_profiles[0].name
    today = date(2026, 11, 10)  # Inside Block 2, Week 1 (displayed as Week 3)
    mgr_ctx = AuthContext.manager("mgr@example.com")

    b1_sections, _, _, _ = _build_driver_calendar_weeks_html(
        block1,
        driver_name,
        week_offset=0,
        block_prefix="Block 1",
        driver_callouts_by_date={},
        today=today,
        auth_context=mgr_ctx,
    )
    b2_sections, _, _, _ = _build_driver_calendar_weeks_html(
        block2,
        driver_name,
        week_offset=2,
        block_prefix="Block 2",
        driver_callouts_by_date={},
        today=today,
        auth_context=mgr_ctx,
    )

    assert all("cal-week-current" not in sec for sec in b1_sections)
    assert "cal-week-section cal-week-current" in b2_sections[0]
    assert "Week 3" in b2_sections[0]
    assert "cal-week-current" not in b2_sections[1]


def test_individual_calendar_highlights_preserve_frozen_callout_and_pin_redaction() -> None:
    """Verifies frozen + called-out today card renders for Manager/verified Driver and stays masked when unverified."""
    res = _make_baseline_block(date(2026, 10, 25))
    today_idx = 2  # Tue 27th (2026-10-27)
    today = date(2026, 10, 27)
    res.config.freeze_before_day_idx = 4
    driver_name = res.driver_profiles[0].name
    v_id = res.fleet[0].vehicle_id
    res.driver_lookup[(driver_name, today_idx)] = ("CALLED OUT (Morning)", v_id)

    callout_rec = CallOutRecordResponse(
        id=1,
        driver=driver_name,
        weekOf="2026-10-25",
        dayIdx=today_idx,
        dayLabel="Tue 27th",
        calendarDate="2026-10-27",
        shift="Morning",
        vehicle=v_id,
        reason="Sick",
        vacatedToOpen=True,
        notes="",
        createdAt="2026-10-27T06:00:00Z",
    )

    mgr_sections, _, _, _ = _build_driver_calendar_weeks_html(
        res,
        driver_name,
        driver_callouts_by_date={"2026-10-27": callout_rec},
        today=today,
        auth_context=AuthContext.manager("mgr@example.com"),
    )
    assert "cal-week-section cal-week-current" in mgr_sections[0]
    assert "cal-card-today" in mgr_sections[0]
    assert "🔒 Tue 27th<span class='cal-today-pill'>TODAY</span>" in mgr_sections[0]
    assert "🚨 CALLED OUT" in mgr_sections[0]

    unverified_sections, _, _, _ = _build_driver_calendar_weeks_html(
        res,
        driver_name,
        driver_callouts_by_date={"2026-10-27": callout_rec},
        today=today,
        auth_context=AuthContext.driver(passcode_version=1),
    )
    assert "cal-week-section cal-week-current" in unverified_sections[0]
    assert "cal-card-today" in unverified_sections[0]
    assert "🚨 CALLED OUT" not in unverified_sections[0]


def test_individual_dataframe_and_styler_highlight_current_week_and_today() -> None:
    """Verifies Individual Schedule expandable table tags and styles current-week and today rows."""
    res = _make_baseline_block(date(2026, 10, 25))
    driver_name = res.driver_profiles[0].name
    today = date(2026, 10, 29)  # Thu Oct 29 (Week 1)

    df = _build_individual_dataframe(
        res,
        driver_name,
        driver_callouts_by_date={},
        today=today,
        auth_context=AuthContext.manager("mgr@example.com"),
    )

    w1_rows = df.iloc[:7]
    w2_rows = df.iloc[7:]
    assert all("(Current)" in str(val) for val in w1_rows["Week"])
    assert not any("(Current)" in str(val) for val in w2_rows["Week"])

    today_rows = df[df["Calendar Date"] == "2026-10-29"]
    other_rows = df[df["Calendar Date"] != "2026-10-29"]
    assert len(today_rows) == 1
    assert str(today_rows["Day"].iloc[0]).startswith("🟢 TODAY •")
    assert not any("TODAY" in str(val) for val in other_rows["Day"])

    styled_html = _style_individual_dataframe(df, today=today).to_html()
    assert "rgba(74, 222, 128, 0.24)" in styled_html
    assert "rgba(74, 222, 128, 0.20)" in styled_html


def test_streamlit_runtime_smoke_driver_and_manager_views() -> None:
    """Executes Master Schedule and Individual Schedule views inside Streamlit AppTest across Driver & Manager modes."""
    smoke_script = """
import os
from copy import deepcopy
from datetime import date
from unittest.mock import patch
import streamlit as st
from src.auth import (
    AuthContext,
    SESSION_MANAGER_EMAIL_KEY,
    SESSION_PASSCODE_VERIFIED_KEY,
    SESSION_PASSCODE_VERSION_KEY,
)
from src.default_data import build_control_panel_baseline_result, get_default_drivers, get_default_fleet
from src.models import CycleDateConfig, SolverConfig, SystemConstraintParams
from src.ui.styles import _inject_custom_ui_styles
from src.ui.master_board import _render_master_schedule_section
from src.ui.individual_schedule import _render_individual_driver_schedule_view

os.environ["DESIGNATED_MANAGER_EMAILS"] = "mgr@example.com"
res = build_control_panel_baseline_result(
    fleet=deepcopy(get_default_fleet()),
    drivers=deepcopy(get_default_drivers()),
    system_params=SystemConstraintParams(),
    cycle_dates=CycleDateConfig(week1_start=date(2026, 10, 25)),
    config=SolverConfig(),
)
st.session_state.drivers = res.driver_profiles
st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
st.session_state[SESSION_PASSCODE_VERSION_KEY] = 1
target_today = date(2026, 10, 28)

_inject_custom_ui_styles()
with (
    patch("src.ui.individual_schedule._get_driver_callouts_by_date", return_value={}),
    patch("src.ui.individual_schedule._render_driver_pin_gate"),
):
    with (
        patch("src.ui.master_board.get_current_auth_context", return_value=AuthContext.driver(passcode_version=1)),
        patch("src.ui.individual_schedule.get_current_auth_context", return_value=AuthContext.driver(passcode_version=1)),
    ):
        _render_master_schedule_section(res, key_prefix="driver_master", today=target_today)
        _render_individual_driver_schedule_view(
            res,
            driver_name=res.driver_profiles[0].name,
            show_manager_metrics=False,
            key_prefix="driver_indiv",
            today=target_today,
        )
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "mgr@example.com"
    with (
        patch("src.ui.master_board.get_current_auth_context", return_value=AuthContext.manager("mgr@example.com")),
        patch("src.ui.individual_schedule.get_current_auth_context", return_value=AuthContext.manager("mgr@example.com")),
    ):
        _render_master_schedule_section(res, key_prefix="mgr_master", today=target_today)
        _render_individual_driver_schedule_view(
            res,
            driver_name=res.driver_profiles[0].name,
            show_manager_metrics=True,
            key_prefix="mgr_indiv",
            today=target_today,
        )
"""
    at = AppTest.from_string(smoke_script, default_timeout=15)
    at.run()
    assert not at.exception, f"Streamlit smoke test raised: {at.exception}"

    css_block = at.markdown[0].value
    body_markdown = "\n".join(m.value for m in at.markdown[1:])
    assert "border-collapse: separate;" in css_block
    assert "tr.today-row-am td" in css_block
    assert "border-top-left-radius: 14px;" in css_block
    assert "background-color: transparent;" in css_block
    assert ".cal-week-section.cal-week-current" in css_block
    assert "background: transparent;" in css_block
    assert ".cal-day-card.cal-card-today" in css_block
    assert body_markdown.count("today-row today-row-am") == 2
    assert body_markdown.count("today-row today-row-pm") == 2
    assert body_markdown.count("cal-week-section cal-week-current") == 2
    assert body_markdown.count("cal-card-today") == 2

    at.radio(key="driver_master_master_display_mode").set_value("📊 Color-Coded Grid").run()
    assert not at.exception
    assert len(at.dataframe) >= 3


def test_streamlit_runtime_smoke_multi_block_stacked_views() -> None:
    """Executes stacked multi-block Master and Individual views inside Streamlit AppTest."""
    smoke_script = """
import os
from copy import deepcopy
from datetime import date
from unittest.mock import patch
import streamlit as st
from src.auth import (
    AuthContext,
    SESSION_MANAGER_EMAIL_KEY,
    SESSION_PASSCODE_VERIFIED_KEY,
    SESSION_PASSCODE_VERSION_KEY,
)
from src.default_data import build_control_panel_baseline_result, get_default_drivers, get_default_fleet
from src.models import CycleDateConfig, SolverConfig, SystemConstraintParams
from src.ui.styles import _inject_custom_ui_styles
from src.ui.master_board import _render_master_schedule_section
from src.ui.individual_schedule import _render_individual_driver_schedule_view

os.environ["DESIGNATED_MANAGER_EMAILS"] = "mgr@example.com"
b1 = build_control_panel_baseline_result(
    fleet=deepcopy(get_default_fleet()),
    drivers=deepcopy(get_default_drivers()),
    system_params=SystemConstraintParams(),
    cycle_dates=CycleDateConfig(week1_start=date(2026, 10, 25)),
    config=SolverConfig(),
)
b2 = build_control_panel_baseline_result(
    fleet=deepcopy(get_default_fleet()),
    drivers=deepcopy(get_default_drivers()),
    system_params=SystemConstraintParams(),
    cycle_dates=CycleDateConfig(week1_start=date(2026, 11, 8)),
    config=SolverConfig(),
)
st.session_state.drivers = b1.driver_profiles
st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
st.session_state[SESSION_PASSCODE_VERSION_KEY] = 1
st.session_state[SESSION_MANAGER_EMAIL_KEY] = "mgr@example.com"
published_blocks = [
    ("2026-10-25", f"Cycle: {b1.cycle_dates.window_summary}", b1, True),
    ("2026-11-08", f"Cycle: {b2.cycle_dates.window_summary}", b2, False),
]
target_today = date(2026, 11, 10)  # Block 2, Week 1 (displayed as Week 3)

_inject_custom_ui_styles()
with (
    patch("src.ui.individual_schedule._get_driver_callouts_by_date", return_value={}),
    patch("src.ui.master_board.get_current_auth_context", return_value=AuthContext.manager("mgr@example.com")),
    patch("src.ui.individual_schedule.get_current_auth_context", return_value=AuthContext.manager("mgr@example.com")),
):
    _render_master_schedule_section(
        b1,
        published_blocks=published_blocks,
        key_prefix="stacked_master",
        today=target_today,
    )
    _render_individual_driver_schedule_view(
        b1,
        driver_name=b1.driver_profiles[0].name,
        published_blocks=published_blocks,
        key_prefix="stacked_indiv",
        today=target_today,
    )
"""
    at = AppTest.from_string(smoke_script, default_timeout=15)
    at.run()
    assert not at.exception, f"Stacked multi-block smoke test raised: {at.exception}"

    body_markdown = "\n".join(m.value for m in at.markdown[1:])
    assert body_markdown.count("today-row today-row-am") == 1
    assert body_markdown.count("today-row today-row-pm") == 1
    assert body_markdown.count("cal-week-section cal-week-current") == 1
    assert body_markdown.count("cal-card-today") == 1

    at.radio(key="stacked_master_master_display_mode").set_value("📊 Color-Coded Grid").run()
    assert not at.exception
    assert len(at.dataframe) >= 2


def test_streamlit_runtime_smoke_individual_schedule_fill_in_vs_regular_kpi() -> None:
    """Verifies Fill-In drivers render Fill-In badge and on-demand KPI alongside current-week highlights."""
    smoke_script = """
import os
from copy import deepcopy
from datetime import date
from unittest.mock import patch
import streamlit as st
from src.auth import (
    AuthContext,
    SESSION_MANAGER_EMAIL_KEY,
    SESSION_PASSCODE_VERIFIED_KEY,
    SESSION_PASSCODE_VERSION_KEY,
)
from src.default_data import (
    build_control_panel_baseline_result,
    get_default_drivers,
    get_default_fleet,
)
from src.models import (
    CycleDateConfig,
    DriverProfile,
    SolverConfig,
    SystemConstraintParams,
)
from src.ui.individual_schedule import _render_individual_driver_schedule_view

os.environ["DESIGNATED_MANAGER_EMAILS"] = "mgr@example.com"
drivers = deepcopy(get_default_drivers())
fill_in_driver = DriverProfile(
    name="FillInZeroShifts",
    shift_type="Morning",
    status="Active",
    avail_days_per_wk=7,
    min_wkly=0,
    max_wkly=5,
    target_2wk=8,
    target_w1=4,
    target_w2=4,
    is_fill_in=True,
)
regular_driver = drivers[0]
drivers.append(fill_in_driver)

res = build_control_panel_baseline_result(
    fleet=deepcopy(get_default_fleet()),
    drivers=drivers,
    system_params=SystemConstraintParams(),
    cycle_dates=CycleDateConfig(week1_start=date(2026, 10, 25)),
    config=SolverConfig(),
)
res.driver_lookup = {
    k: v for k, v in res.driver_lookup.items() if k[0] != "FillInZeroShifts"
}
res.driver_lookup = {
    k: v for k, v in res.driver_lookup.items() if k[0] != regular_driver.name
}
st.session_state.drivers = drivers
st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
st.session_state[SESSION_PASSCODE_VERSION_KEY] = 1
st.session_state[SESSION_MANAGER_EMAIL_KEY] = "mgr@example.com"

target_today = date(2026, 10, 28)
with (
    patch("src.ui.individual_schedule._get_driver_callouts_by_date", return_value={}),
    patch("src.ui.individual_schedule.get_current_auth_context", return_value=AuthContext.manager("mgr@example.com")),
):
    _render_individual_driver_schedule_view(
        res,
        driver_name="FillInZeroShifts",
        show_manager_metrics=True,
        key_prefix="fill_in_kpi",
        today=target_today,
    )
    _render_individual_driver_schedule_view(
        res,
        driver_name=regular_driver.name,
        show_manager_metrics=True,
        key_prefix="regular_kpi",
        today=target_today,
    )
"""
    at = AppTest.from_string(smoke_script, default_timeout=15)
    at.run()
    assert not at.exception, f"Fill-In KPI smoke test raised: {at.exception}"

    kpi_blocks = [m.value for m in at.markdown if "driver-kpi-ribbon" in m.value]
    assert len(kpi_blocks) == 2

    fill_in_kpi_html, regular_kpi_html = kpi_blocks[0], kpi_blocks[1]
    assert "• 🔄 Fill-In" in fill_in_kpi_html
    assert "Fill-In • On-Demand" in fill_in_kpi_html
    assert "0 Shifts" in fill_in_kpi_html
    assert "vs Target" not in fill_in_kpi_html
    assert "Max Streak:" in fill_in_kpi_html

    assert "vs Target" in regular_kpi_html
    assert "• 🔄 Fill-In" not in regular_kpi_html
    assert "Max Streak:" in regular_kpi_html


def test_inject_custom_ui_styles_renders_today_and_current_week_css(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ensures `src/ui/styles.py` injects schedule highlight and dispatch-chip CSS cleanly."""
    import streamlit as st

    rendered_blocks: list[tuple[str, bool]] = []
    monkeypatch.setattr(
        st,
        "markdown",
        lambda body, unsafe_allow_html=False, **_kw: rendered_blocks.append(
            (str(body), bool(unsafe_allow_html))
        ),
    )

    _inject_custom_ui_styles()

    assert len(rendered_blocks) == 1
    css_body, allow_html = rendered_blocks[0]
    assert allow_html is True
    assert ".hub-header-banner" in css_body
    assert ".disp-chip-am" in css_body
    assert ".disp-chip-pm" in css_body

