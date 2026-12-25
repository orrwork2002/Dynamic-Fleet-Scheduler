from __future__ import annotations

from datetime import date
from typing import Any, Self

import pandas as pd
import pytest
import streamlit as st

from src.auth import (
    SESSION_MANAGER_EMAIL_KEY,
    SESSION_PASSCODE_VERIFIED_KEY,
    SESSION_PASSCODE_VERSION_KEY,
)
from src.models import (
    CycleDateConfig,
    DriverProfile,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
)
from src.swap_routes import SwapRequestResponse
from src.ui import components as components_mod
from src.ui import styles as styles_mod
from src.ui import swap_portal_tab as portal_mod


class _AttrDict(dict[str, Any]):
    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    def __setattr__(self, name: str, value: Any) -> None:
        self[name] = value

    def __delattr__(self, name: str) -> None:
        try:
            del self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


class _DummyCtx:
    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> bool:
        return False


@pytest.fixture(autouse=True)
def _isolated_session(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(st, "session_state", _AttrDict())
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "mgr@example.com")
    monkeypatch.setenv("MANAGER_PIN", "987654")
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")
    monkeypatch.setenv("GEMINI_SWAP_ENABLED", "false")


def _make_block_result(week1_start: date) -> ScheduleResult:
    cd = CycleDateConfig(week1_start=week1_start, cycle_length_days=14)
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1)
    ]
    drivers = [
        DriverProfile(
            name="Alice",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            available_weekdays=[0, 1, 2, 3, 4, 5, 6],
            unavailable_days=[],
        ),
        DriverProfile(
            name="Bob",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            available_weekdays=[0, 1, 2, 3, 4, 5, 6],
            unavailable_days=[],
        ),
    ]
    return ScheduleResult(
        status="OPTIMAL",
        objective_value=1.0,
        solve_time_seconds=0.1,
        assignments=[],
        grid_lookup={
            (0, "101", "Morning"): "Alice",
            (1, "101", "Morning"): "Bob",
            (2, "101", "Morning"): "OPEN (Unfilled)",
        },
        driver_lookup={
            ("Alice", 0): ("Morning", "101"),
            ("Bob", 1): ("Morning", "101"),
        },
        fleet=fleet,
        driver_profiles=drivers,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        config=SolverConfig(),
    )


def _contiguous_blocks() -> list[tuple[str, str, ScheduleResult, bool]]:
    b1 = _make_block_result(date(2026, 11, 22))
    b2 = _make_block_result(date(2026, 12, 6))
    b3 = _make_block_result(date(2026, 12, 20))
    return [
        (b1.cycle_dates.week1_start.isoformat(), "Block 1", b1, True),
        (b2.cycle_dates.week1_start.isoformat(), "Block 2", b2, False),
        (b3.cycle_dates.week1_start.isoformat(), "Block 3", b3, False),
    ]


def _overlapping_gapped_blocks() -> list[tuple[str, str, ScheduleResult, bool]]:
    b1 = _make_block_result(date(2026, 11, 22))  # Nov 22 - Dec 5
    b2 = _make_block_result(date(2026, 12, 9))  # Dec 9 - Dec 22 (3-day gap)
    b3 = _make_block_result(date(2026, 12, 10))  # Dec 10 - Dec 23 (13-day overlap)
    return [
        (b1.cycle_dates.week1_start.isoformat(), "Block 1", b1, True),
        (b2.cycle_dates.week1_start.isoformat(), "Block 2", b2, False),
        (b3.cycle_dates.week1_start.isoformat(), "Block 3", b3, False),
    ]


def _install_chrome_widgets(
    monkeypatch: pytest.MonkeyPatch,
    *,
    button_clicks: dict[str, bool] | None = None,
) -> dict[str, list[Any]]:
    recorded: dict[str, list[Any]] = {
        "expanders": [],
        "warnings": [],
        "errors": [],
        "infos": [],
        "successes": [],
        "captions": [],
        "markdown": [],
        "dataframes": [],
        "radios": [],
        "selectboxes": [],
    }
    btn_clicks = button_clicks or {}

    monkeypatch.setattr(st, "container", lambda **_kw: _DummyCtx())
    monkeypatch.setattr(st, "spinner", lambda *_a, **_kw: _DummyCtx())
    monkeypatch.setattr(
        st,
        "columns",
        lambda spec: [
            _DummyCtx() for _ in (range(spec) if isinstance(spec, int) else spec)
        ],
    )
    monkeypatch.setattr(st, "tabs", lambda labels: [_DummyCtx() for _ in labels])
    monkeypatch.setattr(st, "write", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "code", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "number_input", lambda _l, value=587, **_kw: value)
    monkeypatch.setattr(st, "text_input", lambda _l, value="", **_kw: value)
    monkeypatch.setattr(
        st, "multiselect", lambda _l, options, default=None, **_kw: list(default or [])
    )
    monkeypatch.setattr(
        st,
        "button",
        lambda label, **kw: bool(btn_clicks.get(str(kw.get("key") or label), False)),
    )
    monkeypatch.setattr(st, "form", lambda *_a, **_kw: _DummyCtx())
    monkeypatch.setattr(st, "form_submit_button", lambda *_a, **_kw: False)
    monkeypatch.setattr(
        st, "warning", lambda msg, **_kw: recorded["warnings"].append(str(msg))
    )
    monkeypatch.setattr(
        st, "error", lambda msg, **_kw: recorded["errors"].append(str(msg))
    )
    monkeypatch.setattr(
        st, "info", lambda msg, **_kw: recorded["infos"].append(str(msg))
    )
    monkeypatch.setattr(
        st, "success", lambda msg, **_kw: recorded["successes"].append(str(msg))
    )
    monkeypatch.setattr(
        st, "caption", lambda msg, **_kw: recorded["captions"].append(str(msg))
    )
    monkeypatch.setattr(
        st, "markdown", lambda msg, **_kw: recorded["markdown"].append(str(msg))
    )
    monkeypatch.setattr(
        st, "dataframe", lambda df, **_kw: recorded["dataframes"].append(df)
    )

    def _fake_expander(label: str, **_kw: Any) -> _DummyCtx:
        recorded["expanders"].append(label)
        return _DummyCtx()

    def _fake_selectbox(label: str, options: list[Any], **kw: Any) -> Any:
        recorded["selectboxes"].append(
            {"label": label, "key": kw.get("key"), "options": list(options)}
        )
        return options[int(kw.get("index", 0))]

    def _fake_radio(label: str, options: list[Any], **kw: Any) -> Any:
        fmt = kw.get("format_func")
        formatted = (
            [fmt(opt) for opt in options]
            if callable(fmt)
            else [str(opt) for opt in options]
        )
        recorded["radios"].append(
            {
                "label": label,
                "key": kw.get("key"),
                "options": list(options),
                "formatted": formatted,
            }
        )
        return options[int(kw.get("index", 0))]

    monkeypatch.setattr(st, "expander", _fake_expander)
    monkeypatch.setattr(st, "selectbox", _fake_selectbox)
    monkeypatch.setattr(st, "radio", _fake_radio)
    return recorded


def test_published_blocks_card_contiguous_vs_overlapping_coverage_and_role_badges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "mgr@example.com"

    # Case 1: Contiguous 3 blocks (Nov 22..Dec 5, Dec 6..Dec 19, Dec 20..Jan 2) on Dec 10
    contig = _contiguous_blocks()
    st.session_state["schedule_result"] = contig[0][2]
    monkeypatch.setattr(
        components_mod, "_get_published_schedule_blocks", lambda: contig
    )
    monkeypatch.setattr(
        "src.schedule_block_windows.get_hub_today", lambda: date(2026, 12, 10)
    )
    rec_contig = _install_chrome_widgets(monkeypatch)
    components_mod._render_published_blocks_manager_card("contig")

    assert any("6 Weeks Visible to Drivers" in e for e in rec_contig["expanders"])
    assert rec_contig["warnings"] == []
    df_contig: pd.DataFrame = rec_contig["dataframes"][0]
    assert list(df_contig["Role"]) == [
        "Primary Past Cycle",
        "Stacked Active Cycle",
        "Stacked Upcoming Cycle",
    ]

    # Case 2: Overlapping + gapped blocks (Nov 22-Dec 5, Dec 9-22, Dec 10-23) on Dec 15
    overlapped = _overlapping_gapped_blocks()
    st.session_state["schedule_result"] = overlapped[0][2]
    monkeypatch.setattr(
        components_mod, "_get_published_schedule_blocks", lambda: overlapped
    )
    monkeypatch.setattr(
        "src.schedule_block_windows.get_hub_today", lambda: date(2026, 12, 15)
    )
    rec_ov = _install_chrome_widgets(monkeypatch)
    components_mod._render_published_blocks_manager_card("overlap")

    assert any("29 Distinct Days Visible to Drivers" in e for e in rec_ov["expanders"])
    assert any("13 Overlap, 3 Gap Days" in e for e in rec_ov["expanders"])
    assert any(
        "29 Distinct Days" in w
        and "Unpublish Stacked Block" in w
        and ("copy" in w.lower() or "export" in w.lower() or "backup" in w.lower())
        for w in rec_ov["warnings"]
    )
    df_ov: pd.DataFrame = rec_ov["dataframes"][0]
    assert list(df_ov["Role"]) == [
        "Primary Past Cycle",
        "Stacked Active Cycle",
        "Stacked Active Cycle",
    ]


def test_published_blocks_promote_uses_neutral_archive_note_without_upcoming(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "mgr@example.com"
    contig = _contiguous_blocks()
    st.session_state["schedule_result"] = contig[0][2]
    monkeypatch.setattr(
        components_mod, "_get_published_schedule_blocks", lambda: contig
    )
    captured: dict[str, Any] = {}

    def _fake_activate(res: ScheduleResult, **kw: Any) -> None:
        captured["res"] = res
        captured.update(kw)

    monkeypatch.setattr(
        components_mod, "_activate_schedule_result_as_primary", _fake_activate
    )
    monkeypatch.setattr(st, "rerun", lambda: None)

    _install_chrome_widgets(
        monkeypatch, button_clicks={"btn_promote_stk_promote": True}
    )
    components_mod._render_published_blocks_manager_card("promote")

    assert "outgoing_notes" in captured
    assert "upcoming" not in str(captured["outgoing_notes"]).lower()


def test_top_hub_banner_uses_coverage_summary_for_contiguous_and_overlapping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    st.session_state[SESSION_PASSCODE_VERSION_KEY] = 1

    contig = _contiguous_blocks()
    st.session_state["schedule_result"] = contig[0][2]
    st.session_state["cycle_dates"] = contig[0][2].cycle_dates
    monkeypatch.setattr(
        "src.schedule_manager._get_published_schedule_blocks", lambda: contig
    )
    rec_contig = _install_chrome_widgets(monkeypatch)
    styles_mod._render_top_hub_banner()
    assert any("3 Published Blocks (6 Weeks Live)" in m for m in rec_contig["markdown"])

    overlapped = _overlapping_gapped_blocks()
    st.session_state["schedule_result"] = overlapped[0][2]
    st.session_state["cycle_dates"] = overlapped[0][2].cycle_dates
    monkeypatch.setattr(
        "src.schedule_manager._get_published_schedule_blocks", lambda: overlapped
    )
    rec_ov = _install_chrome_widgets(monkeypatch)
    styles_mod._render_top_hub_banner()
    assert any(
        "3 Published Blocks (29 Distinct Days Live" in m
        and "13 Overlap, 3 Gap Days" in m
        for m in rec_ov["markdown"]
    )
    assert not any("6 Weeks Live" in m for m in rec_ov["markdown"])


def test_swap_portal_combined_block_selector_uses_coverage_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    st.session_state[SESSION_PASSCODE_VERSION_KEY] = 1

    async def _empty_swaps(*_a: Any, **_kw: Any) -> list[SwapRequestResponse]:
        return []

    monkeypatch.setattr(portal_mod, "_execute_list_swaps", _empty_swaps)

    contig = _contiguous_blocks()
    st.session_state["schedule_result"] = contig[0][2]
    rec_contig = _install_chrome_widgets(monkeypatch)
    portal_mod._render_shift_swap_portal_tab(
        result=contig[0][2], is_manager=False, published_blocks=contig
    )
    scope_contig = next(
        r for r in rec_contig["radios"] if r["key"] == "swap_portal_target_block_scope"
    )
    assert "All Published Weeks Combined (6 Weeks:" in scope_contig["formatted"][0]

    overlapped = _overlapping_gapped_blocks()
    st.session_state["schedule_result"] = overlapped[0][2]
    rec_ov = _install_chrome_widgets(monkeypatch)
    portal_mod._render_shift_swap_portal_tab(
        result=overlapped[0][2], is_manager=False, published_blocks=overlapped
    )
    scope_ov = next(
        r for r in rec_ov["radios"] if r["key"] == "swap_portal_target_block_scope"
    )
    assert "29 Distinct Days" in scope_ov["formatted"][0]
    assert "13 Overlap, 3 Gap Days" in scope_ov["formatted"][0]
    assert "6 Weeks" not in scope_ov["formatted"][0]
