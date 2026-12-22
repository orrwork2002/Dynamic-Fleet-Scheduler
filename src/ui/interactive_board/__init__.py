"""Thin Streamlit custom component wrapper for the Interactive Schedule Board."""

from __future__ import annotations

import html
import logging
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Literal, cast

import streamlit as st
from streamlit.components.v1 import declare_component

from src.board_actions import BoardEditAction, BoardEditKind, BoardSlotRef

logger = logging.getLogger(__name__)

COMPONENT_NAME = "interactive_schedule_board"
DEV_URL_ENV_VAR = "INTERACTIVE_BOARD_DEV_URL"
FRONTEND_BUILD_DIR = Path(__file__).resolve().parent / "frontend" / "build"

_VALID_EDIT_KINDS: frozenset[str] = frozenset({"move", "swap", "assign", "open"})
_VALID_ATTENDANCE_ACTIONS: frozenset[str] = frozenset({"callout", "tardy"})
_VALID_ATTENDANCE_SHIFTS: frozenset[str] = frozenset({"Morning", "Afternoon"})
_COMPONENT_CACHE: dict[str, Callable[..., Any]] = {}

AttendanceActionKind = Literal["callout", "tardy"]
AttendanceShiftName = Literal["Morning", "Afternoon"]


@dataclass(slots=True, frozen=True)
class InteractiveBoardPickupEvent:
    """Validated driver tap-to-pick-up event emitted by the React board."""

    event_id: int
    block_id: str
    slot: BoardSlotRef


@dataclass(slots=True, frozen=True)
class InteractiveBoardSaveEvent:
    """Validated manager staged-edits commit event emitted by the React board."""

    event_id: int
    block_id: str
    version_token: str | None
    edits: tuple[BoardEditAction, ...]


@dataclass(slots=True, frozen=True)
class InteractiveBoardAttendanceEvent:
    """Validated manager quick-log attendance event emitted by the React board."""

    event_id: int
    block_id: str
    action: AttendanceActionKind
    slot: BoardSlotRef
    driver_name: str
    iso_date: str
    shift: AttendanceShiftName


InteractiveBoardEvent = (
    InteractiveBoardPickupEvent
    | InteractiveBoardSaveEvent
    | InteractiveBoardAttendanceEvent
)


def _event_state_key(component_key: str) -> str:
    return f"_iboard_last_event_id::{component_key}"


def has_built_frontend_assets(build_dir: Path | None = None) -> bool:
    """Returns True when compiled Vite bundle assets exist under `frontend/build/`."""
    target_dir = build_dir or FRONTEND_BUILD_DIR
    return (target_dir / "index.html").is_file()


def get_interactive_board_component(
    *,
    build_dir: Path | None = None,
) -> Callable[..., Any] | None:
    """
    Returns the declared Streamlit custom component callable targeting either
    `INTERACTIVE_BOARD_DEV_URL` or `frontend/build/`, or `None` if assets are absent.
    """
    dev_url = os.getenv(DEV_URL_ENV_VAR, "").strip()
    if dev_url:
        cache_key = f"url:{dev_url}"
        cached = _COMPONENT_CACHE.get(cache_key)
        if cached is None:
            cached = declare_component(COMPONENT_NAME, url=dev_url)
            _COMPONENT_CACHE[cache_key] = cached
        return cached

    target_dir = (build_dir or FRONTEND_BUILD_DIR).resolve()
    if not has_built_frontend_assets(target_dir):
        return None

    cache_key = f"path:{target_dir}"
    cached = _COMPONENT_CACHE.get(cache_key)
    if cached is None:
        cached = declare_component(COMPONENT_NAME, path=str(target_dir))
        _COMPONENT_CACHE[cache_key] = cached
    return cached


def _parse_slot_ref(raw: object) -> BoardSlotRef | None:
    if not isinstance(raw, Mapping):
        return None
    day_idx = raw.get("day_idx")
    vehicle_id = raw.get("vehicle_id")
    shift_key = raw.get("shift_key")
    if type(day_idx) is not int or day_idx < 0:
        return None
    if not isinstance(vehicle_id, str) or not vehicle_id.strip():
        return None
    if not isinstance(shift_key, str) or not shift_key.strip():
        return None
    return BoardSlotRef(
        day_idx=day_idx,
        vehicle_id=vehicle_id.strip(),
        shift_key=shift_key.strip(),
    )


def _parse_edit_action(raw: object) -> BoardEditAction | None:
    if not isinstance(raw, Mapping):
        return None
    kind = raw.get("kind")
    if not isinstance(kind, str) or kind not in _VALID_EDIT_KINDS:
        return None
    target = _parse_slot_ref(raw.get("target"))
    if target is None:
        return None

    source_raw = raw.get("source")
    source: BoardSlotRef | None = None
    if source_raw is not None:
        source = _parse_slot_ref(source_raw)
        if source is None:
            return None

    driver_raw = raw.get("driver")
    driver = (
        driver_raw.strip()
        if isinstance(driver_raw, str) and driver_raw.strip()
        else None
    )

    if kind in ("move", "swap") and source is None:
        return None
    if kind == "assign" and driver is None:
        return None

    return BoardEditAction(
        kind=cast(BoardEditKind, kind),
        target=target,
        source=source,
        driver=driver,
    )


def parse_board_component_event(
    raw_event: object,
    *,
    expected_mode: str | None = None,
    expected_block_id: str | None = None,
    allow_quick_log_attendance: bool = False,
) -> InteractiveBoardEvent | None:
    """
    Validates and converts a raw JSON payload returned by the React component into a typed
    `InteractiveBoardEvent`, returning `None` if malformed or disallowed for `expected_mode`.
    """
    if not isinstance(raw_event, Mapping):
        return None

    event_id = raw_event.get("event_id")
    if type(event_id) is not int or event_id <= 0:
        return None

    event_type = raw_event.get("type")
    block_id = raw_event.get("block_id")
    if not isinstance(block_id, str) or not block_id.strip():
        return None
    clean_block_id = block_id.strip()
    if expected_block_id is not None and clean_block_id != expected_block_id:
        return None

    if event_type == "pickup_tap":
        if expected_mode is not None and expected_mode != "driver_pickup":
            return None
        slot = _parse_slot_ref(raw_event.get("slot"))
        if slot is None:
            return None
        return InteractiveBoardPickupEvent(
            event_id=event_id,
            block_id=clean_block_id,
            slot=slot,
        )

    if event_type == "save_edits":
        if expected_mode is not None and expected_mode != "manager_edit":
            return None
        raw_edits = raw_event.get("edits")
        if not isinstance(raw_edits, list) or not raw_edits:
            return None
        parsed_edits: list[BoardEditAction] = []
        for item in raw_edits:
            action = _parse_edit_action(item)
            if action is None:
                return None
            parsed_edits.append(action)
        ver_raw = raw_event.get("version_token")
        version_token = ver_raw if isinstance(ver_raw, str) else None
        return InteractiveBoardSaveEvent(
            event_id=event_id,
            block_id=clean_block_id,
            version_token=version_token,
            edits=tuple(parsed_edits),
        )

    if event_type == "attendance_action":
        if not allow_quick_log_attendance:
            return None
        if expected_mode is not None and expected_mode not in (
            "read_only",
            "manager_edit",
        ):
            return None
        action_raw = raw_event.get("action")
        if (
            not isinstance(action_raw, str)
            or action_raw not in _VALID_ATTENDANCE_ACTIONS
        ):
            return None
        slot = _parse_slot_ref(raw_event.get("slot"))
        if slot is None:
            return None
        driver_raw = raw_event.get("driver_name")
        if not isinstance(driver_raw, str) or not driver_raw.strip():
            return None
        iso_raw = raw_event.get("iso_date")
        if not isinstance(iso_raw, str):
            return None
        clean_iso = iso_raw.strip()
        if len(clean_iso) != 10:
            return None
        try:
            date.fromisoformat(clean_iso)
        except ValueError:
            return None
        shift_raw = raw_event.get("shift")
        if not isinstance(shift_raw, str) or shift_raw not in _VALID_ATTENDANCE_SHIFTS:
            return None
        return InteractiveBoardAttendanceEvent(
            event_id=event_id,
            block_id=clean_block_id,
            action=cast(AttendanceActionKind, action_raw),
            slot=slot,
            driver_name=driver_raw.strip(),
            iso_date=clean_iso,
            shift=cast(AttendanceShiftName, shift_raw),
        )

    return None


def build_static_fallback_html(payload: Mapping[str, Any]) -> str:
    """
    Renders a static HTML dispatch table directly from a role-safe `BoardPayload`
    when compiled frontend bundle assets are missing (`D-011`).
    """
    vehicles = payload.get("vehicles") or []
    rows = payload.get("rows") or []

    header_cells = ["<th>Week</th>", "<th>Day / Date</th>", "<th>Shift</th>"]
    for veh in vehicles:
        if not isinstance(veh, Mapping):
            continue
        v_id = html.escape(str(veh.get("vehicleId", "")))
        dot = "🟢" if veh.get("isActive") else "🔴"
        crew_size = veh.get("crewSize", 1)
        if crew_size == 2:
            header_cells.append(f"<th>{dot} 👥 Van {v_id} (2-Crew)</th>")
        else:
            header_cells.append(f"<th>{dot} Van {v_id}</th>")

    body_rows: list[str] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        shift = str(row.get("shift", "Morning"))
        is_pm = shift == "Afternoon"
        is_today = bool(row.get("isToday"))
        is_frozen = bool(row.get("isFrozen"))
        disp_wk = int(row.get("displayWeekNum", row.get("weekNum", 1)))
        day_lbl = html.escape(str(row.get("dayLabel", "")))
        iso_date = html.escape(str(row.get("isoDate", ""))[5:])
        lock_icon = "🔒 " if is_frozen else ""
        today_badge = (
            "<span class='today-pill'>TODAY</span>" if (is_today and not is_pm) else ""
        )
        shift_badge = (
            "<span class='pill-pm'>🌇 PM</span>"
            if is_pm
            else "<span class='pill-am'>☀️ AM</span>"
        )

        row_classes: list[str] = []
        if is_pm:
            row_classes.append("day-separator")
        if is_today:
            row_classes.extend(
                ["today-row", "today-row-pm" if is_pm else "today-row-am"]
            )

        cells_html = [
            f"<td>W{disp_wk}</td>",
            f"<td><strong>{lock_icon}{day_lbl}</strong> <span>({iso_date})</span>{today_badge}</td>",
            f"<td>{shift_badge}</td>",
        ]
        for cell in row.get("cells") or []:
            if not isinstance(cell, Mapping):
                continue
            seats = [s for s in (cell.get("seats") or []) if isinstance(s, Mapping)]
            if cell.get("isGrounded"):
                cells_html.append(
                    "<td><div class='disp-chip disp-chip-grounded'>— Grounded</div></td>"
                )
                continue
            seat_labels: list[str] = []
            has_co = False
            has_open = False
            for seat in seats:
                status = str(seat.get("status", ""))
                lbl = html.escape(str(seat.get("displayLabel", "")))
                if status == "called_out":
                    has_co = True
                elif status == "open":
                    has_open = True
                seat_labels.append(lbl)
            joined = " + ".join(seat_labels)
            if len(seats) == 2:
                joined = f"👥 {joined}"
            elif seats and seats[0].get("status") == "assigned":
                joined = f"👤 {joined}"
            if has_co:
                cls = "disp-chip"
                style = " style='background:rgba(244,63,94,0.25);color:#fda4af;'"
            elif has_open:
                cls = "disp-chip disp-chip-open"
                style = ""
            else:
                cls = "disp-chip disp-chip-pm" if is_pm else "disp-chip disp-chip-am"
                style = ""
            cells_html.append(f"<td><div class='{cls}'{style}>{joined}</div></td>")

        body_rows.append(
            f"<tr class='{' '.join(row_classes)}'>{''.join(cells_html)}</tr>"
        )

    return (
        "<div class='master-board-wrap'>"
        "<table class='master-dispatch-table'>"
        f"<thead><tr>{''.join(header_cells)}</tr></thead>"
        f"<tbody>{''.join(body_rows)}</tbody>"
        "</table></div>"
    )


def render_interactive_board(
    payload: dict[str, Any],
    *,
    key: str,
    fallback_html: str | None = None,
    build_dir: Path | None = None,
) -> InteractiveBoardEvent | None:
    """
    Renders the bidirectional React Interactive Schedule Board component, deduplicates
    returned events by monotonic `event_id` per widget `key`, and falls back to static
    HTML when compiled frontend assets are absent (`D-011`).
    """
    component_fn = get_interactive_board_component(build_dir=build_dir)
    if component_fn is None:
        logger.warning(
            "Interactive board frontend bundle missing at %s; rendering static HTML fallback.",
            build_dir or FRONTEND_BUILD_DIR,
        )
        html_markup = (
            fallback_html
            if fallback_html is not None
            else build_static_fallback_html(payload)
        )
        st.markdown(html_markup, unsafe_allow_html=True)
        return None

    raw_event = component_fn(payload=payload, key=key, default=None)

    if bool(payload.get("dbReadError")):
        return None
    can_quick_log = bool(payload.get("canQuickLogAttendance"))
    board_mode = str(payload.get("boardMode") or "read_only")
    if board_mode == "read_only" and not can_quick_log:
        return None

    block_id_raw = payload.get("blockId")
    expected_block_id = str(block_id_raw).strip() if block_id_raw is not None else None
    parsed = parse_board_component_event(
        raw_event,
        expected_mode=board_mode,
        expected_block_id=expected_block_id,
        allow_quick_log_attendance=can_quick_log,
    )
    if parsed is None:
        return None

    state_key = _event_state_key(key)
    last_seen = st.session_state.get(state_key)
    if type(last_seen) is int and parsed.event_id <= last_seen:
        return None

    st.session_state[state_key] = parsed.event_id
    return parsed


__all__ = [
    "COMPONENT_NAME",
    "DEV_URL_ENV_VAR",
    "FRONTEND_BUILD_DIR",
    "AttendanceActionKind",
    "AttendanceShiftName",
    "InteractiveBoardAttendanceEvent",
    "InteractiveBoardEvent",
    "InteractiveBoardPickupEvent",
    "InteractiveBoardSaveEvent",
    "build_static_fallback_html",
    "get_interactive_board_component",
    "has_built_frontend_assets",
    "parse_board_component_event",
    "render_interactive_board",
]
