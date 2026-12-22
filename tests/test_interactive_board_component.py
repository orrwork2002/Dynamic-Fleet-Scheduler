"""Tests for the Streamlit Interactive Schedule Board component wrapper (`src/ui/interactive_board`)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import streamlit as st

import src.ui.interactive_board as iboard
from src.board_actions import BoardEditAction, BoardSlotRef
from src.ui.interactive_board import (
    FRONTEND_BUILD_DIR,
    InteractiveBoardAttendanceEvent,
    InteractiveBoardPickupEvent,
    InteractiveBoardSaveEvent,
    build_static_fallback_html,
    get_interactive_board_component,
    has_built_frontend_assets,
    parse_board_component_event,
    render_interactive_board,
)


def _sample_payload(
    *,
    mode: str = "driver_pickup",
    db_read_error: bool = False,
    can_quick_log_attendance: bool = False,
) -> dict[str, Any]:
    return {
        "boardMode": mode,
        "canQuickLogAttendance": can_quick_log_attendance,
        "blockId": "2026-10-25",
        "blockLabel": "Cycle: Oct 25 – Nov 07",
        "isPrimary": True,
        "weekFilter": 0,
        "weekOffset": 0,
        "highlightDriver": "ALL",
        "todayIso": "2026-10-26",
        "freezeBeforeDayIdx": 1,
        "maxConsecutiveDaysLimit": 6,
        "dbReadError": db_read_error,
        "versionToken": "tok-1",
        "vehicles": [
            {
                "vehicleId": "101",
                "status": "Active",
                "isActive": True,
                "crewSize": 1,
                "groundedFromDayIdx": None,
            }
        ],
        "rows": [
            {
                "dayIdx": 1,
                "weekNum": 1,
                "displayWeekNum": 1,
                "dayLabel": "Mon Oct 26",
                "isoDate": "2026-10-26",
                "weekdayIdx": 0,
                "shift": "Morning",
                "isToday": True,
                "isFrozen": False,
                "cells": [
                    {
                        "vehicleId": "101",
                        "crewSize": 1,
                        "isGrounded": False,
                        "seats": [
                            {
                                "seatIdx": 1,
                                "shiftKey": "Morning",
                                "status": "called_out",
                                "driver": None,
                                "calledOutDriver": None,
                                "displayLabel": "🚨 CALLED OUT",
                                "isTappable": False,
                                "isDraggable": False,
                                "isDropTarget": False,
                                "isHighlighted": False,
                            }
                        ],
                    }
                ],
            }
        ],
        "drivers": [],
    }


def test_committed_frontend_bundle_assets_exist() -> None:
    """Committed Vite build assets must exist under `frontend/build/index.html` (D-011)."""
    assert has_built_frontend_assets(FRONTEND_BUILD_DIR) is True


def test_missing_bundle_falls_back_to_static_html(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When `frontend/build/` is absent and no dev URL is set, render static HTML cleanly."""
    monkeypatch.delenv("INTERACTIVE_BOARD_DEV_URL", raising=False)
    monkeypatch.setattr(iboard, "_COMPONENT_CACHE", {})
    rendered_html: list[str] = []

    def _fake_markdown(body: str, *, unsafe_allow_html: bool = False) -> None:
        assert unsafe_allow_html is True
        rendered_html.append(body)

    monkeypatch.setattr(st, "markdown", _fake_markdown)

    missing_dir = tmp_path / "missing_build"
    assert has_built_frontend_assets(missing_dir) is False
    assert get_interactive_board_component(build_dir=missing_dir) is None

    payload = _sample_payload(mode="read_only")
    evt = render_interactive_board(payload, key="test_missing", build_dir=missing_dir)
    assert evt is None
    assert len(rendered_html) == 1
    assert "master-dispatch-table" in rendered_html[0]
    assert "🚨 CALLED OUT" in rendered_html[0]

    # Custom fallback_html takes precedence when supplied
    rendered_html.clear()
    evt2 = render_interactive_board(
        payload,
        key="test_custom_fb",
        fallback_html="<div class='custom-fallback'>Fallback</div>",
        build_dir=missing_dir,
    )
    assert evt2 is None
    assert rendered_html == ["<div class='custom-fallback'>Fallback</div>"]


def test_static_fallback_html_escapes_untrusted_text() -> None:
    """Static fallback HTML must escape special HTML characters to prevent XSS."""
    payload = _sample_payload(mode="read_only")
    payload["rows"][0]["dayLabel"] = "<script>alert(1)</script>"
    markup = build_static_fallback_html(payload)
    assert "<script>" not in markup
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in markup


def test_dev_url_env_registers_component(monkeypatch: pytest.MonkeyPatch) -> None:
    """Setting `INTERACTIVE_BOARD_DEV_URL` declares the component with `url=`."""
    captured: list[tuple[str, str | None, str | None]] = []

    def _fake_declare(
        name: str, path: str | None = None, url: str | None = None
    ) -> Any:
        captured.append((name, path, url))
        return lambda **_kwargs: None

    monkeypatch.setattr(iboard, "_COMPONENT_CACHE", {})
    monkeypatch.setattr(iboard, "declare_component", _fake_declare)
    monkeypatch.setenv("INTERACTIVE_BOARD_DEV_URL", "http://localhost:5173")

    comp = get_interactive_board_component()
    assert comp is not None
    assert captured == [("interactive_schedule_board", None, "http://localhost:5173")]


def test_event_id_deduplication_across_reruns(
    fake_session_state: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Replayed or stale `event_id` values must be ignored across Streamlit reruns."""
    monkeypatch.setattr(st, "session_state", fake_session_state)

    returned_events: list[dict[str, Any] | None] = [
        {
            "event_id": 1001,
            "type": "pickup_tap",
            "block_id": "2026-10-25",
            "slot": {"day_idx": 1, "vehicle_id": "101", "shift_key": "Morning"},
        },
        # Replay of 1001 on next rerun
        {
            "event_id": 1001,
            "type": "pickup_tap",
            "block_id": "2026-10-25",
            "slot": {"day_idx": 1, "vehicle_id": "101", "shift_key": "Morning"},
        },
        # Out-of-order older event
        {
            "event_id": 999,
            "type": "pickup_tap",
            "block_id": "2026-10-25",
            "slot": {"day_idx": 1, "vehicle_id": "101", "shift_key": "Morning"},
        },
        # New monotonic event
        {
            "event_id": 1002,
            "type": "pickup_tap",
            "block_id": "2026-10-25",
            "slot": {"day_idx": 2, "vehicle_id": "101", "shift_key": "Morning"},
        },
    ]

    def _fake_component(**_kwargs: Any) -> dict[str, Any] | None:
        return returned_events.pop(0)

    monkeypatch.setattr(
        iboard, "get_interactive_board_component", lambda **_kw: _fake_component
    )
    payload = _sample_payload(mode="driver_pickup")

    first = render_interactive_board(payload, key="drv_board")
    assert first == InteractiveBoardPickupEvent(
        event_id=1001,
        block_id="2026-10-25",
        slot=BoardSlotRef(day_idx=1, vehicle_id="101", shift_key="Morning"),
    )

    # Replayed & older event IDs are ignored
    assert render_interactive_board(payload, key="drv_board") is None
    assert render_interactive_board(payload, key="drv_board") is None

    # Strictly newer event ID is accepted
    fourth = render_interactive_board(payload, key="drv_board")
    assert fourth == InteractiveBoardPickupEvent(
        event_id=1002,
        block_id="2026-10-25",
        slot=BoardSlotRef(day_idx=2, vehicle_id="101", shift_key="Morning"),
    )


def test_manager_save_event_and_mode_gating(
    fake_session_state: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Validates `save_edits` parsing and rejects cross-mode or degraded-DB events."""
    monkeypatch.setattr(st, "session_state", fake_session_state)

    raw_save = {
        "event_id": 2001,
        "type": "save_edits",
        "block_id": "2026-10-25",
        "version_token": "tok-1",
        "edits": [
            {
                "kind": "move",
                "source": {"day_idx": 1, "vehicle_id": "101", "shift_key": "Morning"},
                "target": {
                    "day_idx": 1,
                    "vehicle_id": "102",
                    "shift_key": "Morning__S2",
                },
            },
            {
                "kind": "assign",
                "target": {"day_idx": 1, "vehicle_id": "101", "shift_key": "Morning"},
                "driver": "Alex",
            },
        ],
    }

    monkeypatch.setattr(
        iboard,
        "get_interactive_board_component",
        lambda **_kw: lambda **_k: raw_save,
    )

    # Rejected in read_only, driver_pickup, and degraded DB mode
    assert render_interactive_board(_sample_payload(mode="read_only"), key="ro") is None
    assert (
        render_interactive_board(_sample_payload(mode="driver_pickup"), key="dp")
        is None
    )
    assert (
        render_interactive_board(
            _sample_payload(mode="manager_edit", db_read_error=True), key="mgr_err"
        )
        is None
    )

    # Accepted in manager_edit mode
    parsed = render_interactive_board(_sample_payload(mode="manager_edit"), key="mgr")
    assert parsed == InteractiveBoardSaveEvent(
        event_id=2001,
        block_id="2026-10-25",
        version_token="tok-1",
        edits=(
            BoardEditAction(
                kind="move",
                source=BoardSlotRef(day_idx=1, vehicle_id="101", shift_key="Morning"),
                target=BoardSlotRef(
                    day_idx=1, vehicle_id="102", shift_key="Morning__S2"
                ),
            ),
            BoardEditAction(
                kind="assign",
                target=BoardSlotRef(day_idx=1, vehicle_id="101", shift_key="Morning"),
                driver="Alex",
            ),
        ),
    )


def test_parse_board_component_event_rejects_malformed_inputs() -> None:
    """Malformed or mismatched events return None without raising."""
    assert parse_board_component_event(None) is None
    assert parse_board_component_event({"event_id": True, "type": "pickup_tap"}) is None
    assert parse_board_component_event({"event_id": 0, "type": "pickup_tap"}) is None
    assert (
        parse_board_component_event(
            {
                "event_id": 10,
                "type": "pickup_tap",
                "block_id": "2026-10-25",
                "slot": {"day_idx": -1, "vehicle_id": "101", "shift_key": "Morning"},
            }
        )
        is None
    )
    assert (
        parse_board_component_event(
            {
                "event_id": 11,
                "type": "save_edits",
                "block_id": "2026-10-25",
                "edits": [
                    {
                        "kind": "assign",
                        "target": {
                            "day_idx": 1,
                            "vehicle_id": "101",
                            "shift_key": "Morning",
                        },
                    }
                ],
            }
        )
        is None
    )
    assert (
        parse_board_component_event(
            {
                "event_id": 12,
                "type": "pickup_tap",
                "block_id": "other-block",
                "slot": {"day_idx": 1, "vehicle_id": "101", "shift_key": "Morning"},
            },
            expected_block_id="2026-10-25",
        )
        is None
    )


def test_parse_attendance_action_event_contract_and_gating() -> None:
    """Task 11: Parses exact #49 `attendance_action` JSON only when `allow_quick_log_attendance=True`."""
    raw_callout = {
        "event_id": 3001,
        "type": "attendance_action",
        "block_id": "2026-10-25",
        "action": "callout",
        "slot": {"day_idx": 1, "vehicle_id": "102", "shift_key": "Morning__S2"},
        "driver_name": "Taylor",
        "iso_date": "2026-10-26",
        "shift": "Morning",
    }
    raw_tardy = {
        "event_id": 3002,
        "type": "attendance_action",
        "block_id": "2026-10-25",
        "action": "tardy",
        "slot": {"day_idx": 2, "vehicle_id": "101", "shift_key": "Afternoon"},
        "driver_name": "Alex",
        "iso_date": "2026-10-27",
        "shift": "Afternoon",
    }

    # Rejected by default (allow_quick_log_attendance=False)
    assert (
        parse_board_component_event(
            raw_callout, expected_mode="read_only", expected_block_id="2026-10-25"
        )
        is None
    )
    assert (
        parse_board_component_event(
            raw_callout,
            expected_mode="manager_edit",
            expected_block_id="2026-10-25",
            allow_quick_log_attendance=False,
        )
        is None
    )
    # Rejected in driver_pickup even if allow_quick_log_attendance=True
    assert (
        parse_board_component_event(
            raw_callout,
            expected_mode="driver_pickup",
            expected_block_id="2026-10-25",
            allow_quick_log_attendance=True,
        )
        is None
    )

    # Accepted in read_only (Manager Live Edit OFF) and manager_edit (Manager Live Edit ON)
    parsed_ro = parse_board_component_event(
        raw_callout,
        expected_mode="read_only",
        expected_block_id="2026-10-25",
        allow_quick_log_attendance=True,
    )
    assert parsed_ro == InteractiveBoardAttendanceEvent(
        event_id=3001,
        block_id="2026-10-25",
        action="callout",
        slot=BoardSlotRef(day_idx=1, vehicle_id="102", shift_key="Morning__S2"),
        driver_name="Taylor",
        iso_date="2026-10-26",
        shift="Morning",
    )

    parsed_edit = parse_board_component_event(
        raw_tardy,
        expected_mode="manager_edit",
        expected_block_id="2026-10-25",
        allow_quick_log_attendance=True,
    )
    assert parsed_edit == InteractiveBoardAttendanceEvent(
        event_id=3002,
        block_id="2026-10-25",
        action="tardy",
        slot=BoardSlotRef(day_idx=2, vehicle_id="101", shift_key="Afternoon"),
        driver_name="Alex",
        iso_date="2026-10-27",
        shift="Afternoon",
    )

    # Malformed fields rejected cleanly
    assert (
        parse_board_component_event(
            {**raw_callout, "action": "delete_all"},
            expected_mode="read_only",
            allow_quick_log_attendance=True,
        )
        is None
    )
    assert (
        parse_board_component_event(
            {**raw_callout, "shift": "Night"},
            expected_mode="read_only",
            allow_quick_log_attendance=True,
        )
        is None
    )
    assert (
        parse_board_component_event(
            {**raw_callout, "iso_date": "not-a-date"},
            expected_mode="read_only",
            allow_quick_log_attendance=True,
        )
        is None
    )
    assert (
        parse_board_component_event(
            {**raw_callout, "driver_name": "   "},
            expected_mode="read_only",
            allow_quick_log_attendance=True,
        )
        is None
    )


def test_render_interactive_board_attendance_dedupe_and_readonly_safety(
    fake_session_state: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`read_only` Live accepts & dedupes `attendance_action` while still rejecting `save_edits`/`pickup_tap`."""
    monkeypatch.setattr(st, "session_state", fake_session_state)

    raw_att = {
        "event_id": 4001,
        "type": "attendance_action",
        "block_id": "2026-10-25",
        "action": "callout",
        "slot": {"day_idx": 1, "vehicle_id": "101", "shift_key": "Morning"},
        "driver_name": "Alex",
        "iso_date": "2026-10-26",
        "shift": "Morning",
    }
    raw_save = {
        "event_id": 4002,
        "type": "save_edits",
        "block_id": "2026-10-25",
        "edits": [
            {
                "kind": "open",
                "target": {"day_idx": 1, "vehicle_id": "101", "shift_key": "Morning"},
            }
        ],
    }
    raw_pickup = {
        "event_id": 4003,
        "type": "pickup_tap",
        "block_id": "2026-10-25",
        "slot": {"day_idx": 1, "vehicle_id": "101", "shift_key": "Morning"},
    }

    events_queue: list[dict[str, Any]] = [raw_att, raw_att, raw_save, raw_pickup]
    monkeypatch.setattr(
        iboard,
        "get_interactive_board_component",
        lambda **_kw: lambda **_k: events_queue.pop(0),
    )

    ro_live_payload = _sample_payload(mode="read_only", can_quick_log_attendance=True)
    # 1. First attendance_action accepted
    evt1 = render_interactive_board(ro_live_payload, key="mgr_ro_live")
    assert evt1 == InteractiveBoardAttendanceEvent(
        event_id=4001,
        block_id="2026-10-25",
        action="callout",
        slot=BoardSlotRef(day_idx=1, vehicle_id="101", shift_key="Morning"),
        driver_name="Alex",
        iso_date="2026-10-26",
        shift="Morning",
    )
    # 2. Duplicate event_id deduplicated
    assert render_interactive_board(ro_live_payload, key="mgr_ro_live") is None
    # 3. save_edits still strictly rejected in read_only even when canQuickLogAttendance=True
    assert render_interactive_board(ro_live_payload, key="mgr_ro_live") is None
    # 4. pickup_tap still strictly rejected in read_only even when canQuickLogAttendance=True
    assert render_interactive_board(ro_live_payload, key="mgr_ro_live") is None

    # Rejected when canQuickLogAttendance=False (Past/Draft/Driver) or dbReadError=True
    monkeypatch.setattr(
        iboard,
        "get_interactive_board_component",
        lambda **_kw: lambda **_k: {**raw_att, "event_id": 4010},
    )
    assert (
        render_interactive_board(
            _sample_payload(mode="read_only", can_quick_log_attendance=False),
            key="past_ro",
        )
        is None
    )
    assert (
        render_interactive_board(
            _sample_payload(
                mode="read_only", can_quick_log_attendance=True, db_read_error=True
            ),
            key="degraded_ro",
        )
        is None
    )
