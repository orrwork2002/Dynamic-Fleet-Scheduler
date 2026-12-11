"""Tests for interactive Master Board wiring (`src/ui/master_board.py` and `app.py`)."""

from __future__ import annotations

import ast
from datetime import date
from pathlib import Path
from typing import Any, Self
from unittest.mock import MagicMock

import pytest
import streamlit as st

from src.auth import (
    SESSION_DRIVER_NAME_KEY,
    SESSION_DRIVER_PIN_VERSION_KEY,
    SESSION_MANAGER_EMAIL_KEY,
    SESSION_PASSCODE_VERIFIED_KEY,
    SESSION_PASSCODE_VERSION_KEY,
)
from src.board_actions import BoardEditAction, BoardSlotRef
from src.models import (
    OPEN_SHIFT_LABEL,
    CycleDateConfig,
    DriverProfile,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
)
from src.ui.board_dialogs import (
    BOARD_FLASH_NOTICE_KEY,
    PENDING_LIVE_EDIT_KEY,
    PENDING_PICKUP_EVENT_KEY,
)
from src.ui.interactive_board import (
    InteractiveBoardPickupEvent,
    InteractiveBoardSaveEvent,
)
from src.ui.master_board import _render_master_schedule_section


class _AttrDict(dict[str, Any]):
    def __getattr__(self, key: str) -> Any:
        try:
            return self[key]
        except KeyError as exc:
            raise AttributeError(key) from exc

    def __setattr__(self, key: str, value: Any) -> None:
        self[key] = value


class _DummyCtx:
    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        return None


@pytest.fixture
def isolated_session_state(monkeypatch: pytest.MonkeyPatch) -> _AttrDict:
    fake_state = _AttrDict()
    monkeypatch.setattr(st, "session_state", fake_state)
    return fake_state


def _make_schedule(week1_start: date = date(2026, 7, 5)) -> ScheduleResult:
    cd = CycleDateConfig(week1_start=week1_start, cycle_length_days=14)
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1),
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=2),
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
            preferred_vehicles=["101"],
            available_weekdays=[0, 1, 2, 3, 4, 5, 6],
            two_person_qualified=True,
        ),
        DriverProfile(
            name="Bob",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            preferred_vehicles=["102"],
            available_weekdays=[0, 1, 2, 3, 4, 5, 6],
            two_person_qualified=True,
        ),
    ]
    grid_lookup: dict[tuple[int, str, str], str] = {
        (0, "101", "Morning"): "Alice",
        (0, "101", "Afternoon"): OPEN_SHIFT_LABEL,
        (0, "102", "Morning"): "CALLED OUT: Bob",
        (0, "102", "Morning (Seat 2)"): OPEN_SHIFT_LABEL,
        (1, "101", "Morning"): OPEN_SHIFT_LABEL,
    }
    driver_lookup: dict[tuple[str, int], tuple[str, str]] = {
        ("Alice", 0): ("Morning", "101"),
        ("Bob", 0): ("CALLED OUT (Morning)", "102"),
    }
    return ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.1,
        fleet=fleet,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        driver_profiles=drivers,
        assignments=[],
        grid_lookup=grid_lookup,
        driver_lookup=driver_lookup,
        config=SolverConfig(),
    )


def _patch_master_board_st(
    monkeypatch: pytest.MonkeyPatch,
    *,
    toggle_value: bool = False,
) -> dict[str, list[Any]]:
    captured: dict[str, list[Any]] = {
        "markdown": [],
        "warning": [],
        "success": [],
        "info": [],
        "toggle_calls": [],
    }
    monkeypatch.setattr(
        st,
        "columns",
        lambda spec, **kw: [
            _DummyCtx() for _ in range(spec if isinstance(spec, int) else len(spec))
        ],
    )
    monkeypatch.setattr(st, "radio", lambda label, options, **kw: options[0])
    monkeypatch.setattr(st, "selectbox", lambda label, options, **kw: options[0])
    monkeypatch.setattr(
        st, "markdown", lambda body, **kw: captured["markdown"].append(str(body))
    )
    monkeypatch.setattr(
        st, "warning", lambda msg, **kw: captured["warning"].append(str(msg))
    )
    monkeypatch.setattr(
        st, "success", lambda msg, **kw: captured["success"].append(str(msg))
    )
    monkeypatch.setattr(st, "info", lambda msg, **kw: captured["info"].append(str(msg)))
    monkeypatch.setattr(st, "caption", lambda *a, **kw: None)

    def _fake_toggle(label: str, **kw: Any) -> bool:
        captured["toggle_calls"].append(
            {"label": label, "disabled": kw.get("disabled")}
        )
        return False if kw.get("disabled") else toggle_value

    monkeypatch.setattr(st, "toggle", _fake_toggle)
    return captured


def test_app_py_passes_explicit_board_modes_and_past_schedules_defaults_read_only() -> (
    None
):
    """Runtime + AST seam check: app.py imports cleanly and passes driver_pickup & manager_live_edit; past_schedules_tab stays read_only."""
    import app as app_mod

    assert callable(app_mod.main)
    assert app_mod._render_master_schedule_section is _render_master_schedule_section

    app_src = Path("app.py").read_text(encoding="utf-8")
    tree = ast.parse(app_src)
    board_modes_in_app: list[str] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_render_master_schedule_section"
        ):
            for kw in node.keywords:
                if kw.arg == "board_mode" and isinstance(kw.value, ast.Constant):
                    board_modes_in_app.append(str(kw.value.value))

    assert "driver_pickup" in board_modes_in_app
    assert "manager_live_edit" in board_modes_in_app

    past_src = Path("src/ui/past_schedules_tab.py").read_text(encoding="utf-8")
    past_tree = ast.parse(past_src)
    for node in ast.walk(past_tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_render_master_schedule_section"
        ):
            for kw in node.keywords:
                assert kw.arg != "board_mode" or (
                    isinstance(kw.value, ast.Constant) and kw.value.value == "read_only"
                )


def test_default_read_only_mode_does_not_mount_interactive_component_or_toggle(
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "1234")
    isolated_session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    isolated_session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    isolated_session_state[SESSION_MANAGER_EMAIL_KEY] = "manager@example.com"

    captured = _patch_master_board_st(monkeypatch)
    render_spy = MagicMock(return_value=None)
    monkeypatch.setattr("src.ui.master_board.render_interactive_board", render_spy)

    res = _make_schedule()
    _render_master_schedule_section(res, key_prefix="past_ro")

    render_spy.assert_not_called()
    assert captured["toggle_calls"] == []
    assert any("master-dispatch-table" in html for html in captured["markdown"])


def test_driver_pickup_mode_renders_redacted_payload_and_opens_pickup_dialog(
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    isolated_session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    isolated_session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    isolated_session_state[SESSION_DRIVER_NAME_KEY] = "Alice"
    isolated_session_state[SESSION_DRIVER_PIN_VERSION_KEY] = 1
    isolated_session_state[BOARD_FLASH_NOTICE_KEY] = "Submitted Pending pickup!"

    captured = _patch_master_board_st(monkeypatch)
    res = _make_schedule()
    slot = BoardSlotRef(day_idx=1, vehicle_id="101", shift_key="Morning")
    pickup_event = InteractiveBoardPickupEvent(
        event_id=7,
        block_id=res.cycle_dates.week1_start.isoformat(),
        slot=slot,
    )

    seen_payloads: list[dict[str, Any]] = []

    def _fake_render(payload: dict[str, Any], **kw: Any) -> Any:
        seen_payloads.append(payload)
        return pickup_event

    dialog_spy = MagicMock()
    monkeypatch.setattr("src.ui.master_board.render_interactive_board", _fake_render)
    monkeypatch.setattr("src.ui.master_board.open_shift_pickup_dialog", dialog_spy)

    _render_master_schedule_section(
        res,
        key_prefix="drv_live",
        board_mode="driver_pickup",
    )

    assert len(seen_payloads) == 1
    payload = seen_payloads[0]
    assert payload["boardMode"] == "driver_pickup"
    assert "isManager" not in payload
    # D-003: Bob's call-out name must be masked in Driver payload
    assert "CALLED OUT: Bob" not in str(payload)
    assert captured["success"] == ["Submitted Pending pickup!"]
    dialog_spy.assert_called_once()
    assert isolated_session_state[PENDING_PICKUP_EVENT_KEY]["slot"] == slot


def test_driver_cannot_escalate_to_manager_live_edit_mode(
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    isolated_session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    isolated_session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    isolated_session_state[SESSION_DRIVER_NAME_KEY] = "Alice"
    isolated_session_state[SESSION_DRIVER_PIN_VERSION_KEY] = 1

    captured = _patch_master_board_st(monkeypatch, toggle_value=True)
    render_spy = MagicMock(return_value=None)
    monkeypatch.setattr("src.ui.master_board.render_interactive_board", render_spy)

    res = _make_schedule()
    _render_master_schedule_section(
        res,
        key_prefix="drv_escalate",
        board_mode="manager_live_edit",
    )

    # Driver must never get manager edit toggle or manager_edit component
    assert captured["toggle_calls"] == []
    render_spy.assert_not_called()


def test_manager_live_edit_supports_stacked_blocks_and_opens_review_dialog(
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "1234")
    isolated_session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    isolated_session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    isolated_session_state[SESSION_MANAGER_EMAIL_KEY] = "manager@example.com"

    captured = _patch_master_board_st(monkeypatch, toggle_value=True)
    res_primary = _make_schedule(date(2026, 7, 5))
    res_stacked = _make_schedule(date(2026, 7, 19))
    blocks = [
        (
            res_primary.cycle_dates.week1_start.isoformat(),
            "Primary",
            res_primary,
            True,
        ),
        (
            res_stacked.cycle_dates.week1_start.isoformat(),
            "Stacked",
            res_stacked,
            False,
        ),
    ]

    stacked_edit = BoardEditAction(
        kind="move",
        source=BoardSlotRef(day_idx=0, vehicle_id="101", shift_key="Morning"),
        target=BoardSlotRef(day_idx=1, vehicle_id="101", shift_key="Morning"),
    )
    save_event = InteractiveBoardSaveEvent(
        event_id=12,
        block_id=res_stacked.cycle_dates.week1_start.isoformat(),
        version_token="ver-token-99",
        edits=(stacked_edit,),
    )

    seen_block_ids: list[str] = []

    def _fake_render(payload: dict[str, Any], **kw: Any) -> Any:
        seen_block_ids.append(str(payload["blockId"]))
        if payload["blockId"] == res_stacked.cycle_dates.week1_start.isoformat():
            return save_event
        return None

    async def _fake_ver_token(*args: Any, **kwargs: Any) -> str:
        return "ver-token-99"

    dialog_spy = MagicMock()
    monkeypatch.setattr("src.ui.master_board.render_interactive_board", _fake_render)
    monkeypatch.setattr("src.ui.master_board.live_edit_review_dialog", dialog_spy)
    monkeypatch.setattr(
        "src.ui.master_board.get_live_schedule_version_token", _fake_ver_token
    )

    def _fake_run_async(coro: Any) -> str:
        coro.close()
        return "ver-token-99"

    monkeypatch.setattr("src.ui.master_board.run_async", _fake_run_async)

    _render_master_schedule_section(
        res_primary,
        published_blocks=blocks,
        key_prefix="mgr_live_stacked",
        board_mode="manager_live_edit",
    )

    assert len(captured["toggle_calls"]) == 1
    assert captured["toggle_calls"][0]["disabled"] is False
    assert seen_block_ids == [
        res_primary.cycle_dates.week1_start.isoformat(),
        res_stacked.cycle_dates.week1_start.isoformat(),
    ]
    dialog_spy.assert_called_once()
    assert (
        isolated_session_state[PENDING_LIVE_EDIT_KEY]["block_id"]
        == res_stacked.cycle_dates.week1_start.isoformat()
    )


def test_db_read_error_locks_out_live_edit_toggle_and_driver_pickup_dialog(
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "1234")
    isolated_session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    isolated_session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    isolated_session_state[SESSION_MANAGER_EMAIL_KEY] = "manager@example.com"
    isolated_session_state["db_read_error"] = True

    captured = _patch_master_board_st(monkeypatch, toggle_value=True)
    render_spy = MagicMock(return_value=None)
    monkeypatch.setattr("src.ui.master_board.render_interactive_board", render_spy)

    res = _make_schedule()
    _render_master_schedule_section(
        res,
        key_prefix="mgr_degraded",
        board_mode="manager_live_edit",
    )

    assert len(captured["toggle_calls"]) == 1
    assert captured["toggle_calls"][0]["disabled"] is True
    render_spy.assert_not_called()
