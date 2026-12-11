"""Pure Python server-side services for the Interactive Schedule Board.

Zero Streamlit imports — safe to execute on background event loops, worker threads,
and headless tests.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import date
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from src.auth import (
    AuthContext,
    AuthorizationError,
    require_manager,
    require_passcode,
    verify_session_driver_pin_current,
    verify_session_passcode_current,
)
from src.mid_cycle_freeze import calendar_weekday_idx
from src.models import (
    MAX_CONSECUTIVE_DAYS_LIMIT,
    SEAT_2_SUFFIX,
    ScheduleResult,
    _extract_called_out_driver,
    _get_vehicle_crew_size,
    _is_called_out_cell,
    _is_open_or_unassigned_cell,
    get_hub_today,
    is_worked_driver_lookup_entry,
    normalize_driver_name,
)

logger = logging.getLogger(__name__)

BoardMode = Literal["read_only", "driver_pickup", "manager_edit"]

BOARD_MODES: tuple[BoardMode, ...] = ("read_only", "driver_pickup", "manager_edit")


def _require_explicit_auth_context(auth_context: AuthContext | None) -> AuthContext:
    """Fails closed when a caller omits `auth_context` so `board_actions` never touches `st.session_state`."""
    if auth_context is None:
        raise AuthorizationError("Authentication context is required.")
    return auth_context


def _format_board_callout_seat(
    raw_cell: str,
    *,
    is_manager: bool,
    verified_driver_name: str | None,
) -> tuple[str | None, str]:
    """
    Applies `D-003` call-out privacy rules and returns `(called_out_driver, display_label)`.
    - Managers see full attribution.
    - PIN-verified Drivers see their own name on their own call-out slot only.
    - Other drivers' call-out names are redacted (`None`, `'🚨 CALLED OUT'`).
    """
    co_name = _extract_called_out_driver(raw_cell).strip()
    can_reveal = is_manager or (
        bool(verified_driver_name)
        and bool(co_name)
        and co_name.lower() == str(verified_driver_name).strip().lower()
    )
    if not can_reveal or not co_name:
        return (None, "🚨 CALLED OUT")
    return (co_name, f"🚨 CALLED OUT: {co_name}")


def _collect_worked_dates_by_driver(
    blocks: Sequence[tuple[str, str, ScheduleResult, bool]],
) -> dict[str, list[str]]:
    """Collects sorted ISO dates worked per normalized driver across all provided schedule blocks."""
    dates_by_driver: dict[str, set[str]] = {}
    for _, _, b_res, _ in blocks:
        for (raw_drv, day_idx), entry in b_res.driver_lookup.items():
            if not is_worked_driver_lookup_entry(entry):
                continue
            norm_drv = normalize_driver_name(raw_drv)
            if not norm_drv:
                continue
            day_labels = b_res.cycle_dates.day_labels
            if 0 <= day_idx < len(day_labels):
                iso_dt = day_labels[day_idx][3][:10]
                dates_by_driver.setdefault(norm_drv.lower(), set()).add(iso_dt)
    return {k: sorted(v) for k, v in dates_by_driver.items()}


def _build_seat_payload(
    *,
    raw_val: str,
    seat_idx: int,
    shift_key: str,
    crew_size: int,
    is_grounded: bool,
    is_frozen: bool,
    effective_mode: BoardMode,
    is_manager: bool,
    verified_driver_name: str | None,
    highlight_lower: str,
    db_read_error: bool,
) -> dict[str, Any]:
    """Serializes one seat inside a vehicle cell with role-safe attribution and interaction flags."""
    if is_grounded or raw_val.upper() == "GROUNDED":
        return {
            "seatIdx": seat_idx,
            "shiftKey": shift_key,
            "status": "grounded",
            "driver": None,
            "calledOutDriver": None,
            "displayLabel": "— Grounded",
            "isTappable": False,
            "isDraggable": False,
            "isDropTarget": False,
            "isHighlighted": False,
        }

    if _is_called_out_cell(raw_val):
        co_driver, co_label = _format_board_callout_seat(
            raw_val,
            is_manager=is_manager,
            verified_driver_name=verified_driver_name,
        )
        is_hl = bool(
            highlight_lower and co_driver and co_driver.lower() == highlight_lower
        )
        # D-009: Masked/called-out cells are NEVER tappable by Drivers.
        # D-010: Called-out cells are drop-targets only (never draggable sources) for Managers.
        return {
            "seatIdx": seat_idx,
            "shiftKey": shift_key,
            "status": "called_out",
            "driver": None,
            "calledOutDriver": co_driver,
            "displayLabel": co_label,
            "isTappable": False,
            "isDraggable": False,
            "isDropTarget": bool(
                effective_mode == "manager_edit" and not is_frozen and not db_read_error
            ),
            "isHighlighted": is_hl,
        }

    if _is_open_or_unassigned_cell(raw_val):
        open_label = "★ OPEN SEAT" if crew_size == 2 else "★ OPEN SHIFT"
        return {
            "seatIdx": seat_idx,
            "shiftKey": shift_key,
            "status": "open",
            "driver": None,
            "calledOutDriver": None,
            "displayLabel": open_label,
            "isTappable": bool(
                effective_mode == "driver_pickup"
                and not is_frozen
                and not db_read_error
            ),
            "isDraggable": False,
            "isDropTarget": bool(
                effective_mode == "manager_edit" and not is_frozen and not db_read_error
            ),
            "isHighlighted": False,
        }

    driver_name = normalize_driver_name(raw_val)
    is_hl = bool(highlight_lower and driver_name.lower() == highlight_lower)
    return {
        "seatIdx": seat_idx,
        "shiftKey": shift_key,
        "status": "assigned",
        "driver": driver_name,
        "calledOutDriver": None,
        "displayLabel": driver_name,
        "isTappable": False,
        "isDraggable": bool(
            effective_mode == "manager_edit" and not is_frozen and not db_read_error
        ),
        "isDropTarget": bool(
            effective_mode == "manager_edit" and not is_frozen and not db_read_error
        ),
        "isHighlighted": is_hl,
    }


def build_board_payload(
    result: ScheduleResult,
    *,
    auth_context: AuthContext | None,
    board_mode: BoardMode = "read_only",
    week_filter: int = 0,
    week_offset: int = 0,
    highlight_driver: str = "ALL",
    block_label: str = "",
    is_primary: bool = True,
    today: date | None = None,
    all_blocks: Sequence[tuple[str, str, ScheduleResult, bool]] | None = None,
    db_read_error: bool = False,
    version_token: str | None = None,
    current_passcode_version: int | None = None,
) -> dict[str, Any]:
    """
    Serializes a `ScheduleResult` block into a role-safe JSON-serializable payload for the
    Interactive Schedule Board component.

    Enforces:
    - `require_passcode` (rejects unauthenticated and stale `passcode_version` sessions)
    - `require_manager` whenever `board_mode == "manager_edit"`
    - `D-003` call-out redaction and active-roster filtering (no manager notes, PTO days,
      or inactive/removed drivers in non-Manager payloads)
    - `D-009` / `D-010` cell interactivity flags and `db_read_error` write lockouts
    """
    explicit_ctx = _require_explicit_auth_context(auth_context)
    ctx = require_passcode(
        explicit_ctx, current_passcode_version=current_passcode_version
    )

    if board_mode not in BOARD_MODES:
        raise ValueError(f"Unsupported board_mode: {board_mode!r}")
    if board_mode == "manager_edit":
        require_manager(ctx)

    is_manager = ctx.is_manager
    verified_driver_name = (
        ctx.driver_name
        if (not is_manager and ctx.driver_pin_verified and ctx.driver_name)
        else None
    )
    freeze_cutoff = max(0, int(result.config.freeze_before_day_idx))
    today_iso = (today or get_hub_today()).isoformat()
    highlight_lower = (
        highlight_driver.strip().lower()
        if highlight_driver and highlight_driver.strip().upper() != "ALL"
        else ""
    )
    resolved_block_id = result.cycle_dates.week1_start.isoformat()
    resolved_block_label = (
        block_label.strip() or f"Cycle: {result.cycle_dates.window_summary}"
    )

    crew_sizes = {
        v.vehicle_id: _get_vehicle_crew_size(v, result=result) for v in result.fleet
    }
    vehicles_payload = [
        {
            "vehicleId": v.vehicle_id,
            "status": v.status,
            "isActive": bool(v.is_active),
            "crewSize": crew_sizes[v.vehicle_id],
            "groundedFromDayIdx": v.grounded_from_day_idx,
        }
        for v in result.fleet
    ]

    rows_payload: list[dict[str, Any]] = []
    for day_idx, week_num, day_label, iso_date in result.cycle_dates.day_labels:
        if week_filter in (1, 2) and week_num != week_filter:
            continue
        is_frozen = day_idx < freeze_cutoff
        is_today = iso_date[:10] == today_iso
        display_week = week_num + int(week_offset)
        weekday_idx = calendar_weekday_idx(result.cycle_dates.week1_start, day_idx)

        for shift in ("Morning", "Afternoon"):
            cells_payload: list[dict[str, Any]] = []
            for v_spec in result.fleet:
                v_id = v_spec.vehicle_id
                c_size = crew_sizes[v_id]
                raw_s1 = str(
                    result.grid_lookup.get((day_idx, v_id, shift), "UNASSIGNED")
                ).strip()
                if c_size == 2:
                    s2_key = f"{shift}{SEAT_2_SUFFIX}"
                    raw_s2 = str(
                        result.grid_lookup.get((day_idx, v_id, s2_key), "UNASSIGNED")
                    ).strip()
                    cell_grounded = (
                        raw_s1.upper() == "GROUNDED"
                        or raw_s2.upper() == "GROUNDED"
                        or (not v_spec.is_active_on_day(day_idx) and not is_frozen)
                    )
                    seats = [
                        _build_seat_payload(
                            raw_val=raw_s1,
                            seat_idx=1,
                            shift_key=shift,
                            crew_size=2,
                            is_grounded=cell_grounded,
                            is_frozen=is_frozen,
                            effective_mode=board_mode,
                            is_manager=is_manager,
                            verified_driver_name=verified_driver_name,
                            highlight_lower=highlight_lower,
                            db_read_error=db_read_error,
                        ),
                        _build_seat_payload(
                            raw_val=raw_s2,
                            seat_idx=2,
                            shift_key=s2_key,
                            crew_size=2,
                            is_grounded=cell_grounded,
                            is_frozen=is_frozen,
                            effective_mode=board_mode,
                            is_manager=is_manager,
                            verified_driver_name=verified_driver_name,
                            highlight_lower=highlight_lower,
                            db_read_error=db_read_error,
                        ),
                    ]
                else:
                    cell_grounded = raw_s1.upper() == "GROUNDED" or (
                        not v_spec.is_active_on_day(day_idx) and not is_frozen
                    )
                    seats = [
                        _build_seat_payload(
                            raw_val=raw_s1,
                            seat_idx=1,
                            shift_key=shift,
                            crew_size=1,
                            is_grounded=cell_grounded,
                            is_frozen=is_frozen,
                            effective_mode=board_mode,
                            is_manager=is_manager,
                            verified_driver_name=verified_driver_name,
                            highlight_lower=highlight_lower,
                            db_read_error=db_read_error,
                        )
                    ]

                cells_payload.append(
                    {
                        "vehicleId": v_id,
                        "crewSize": c_size,
                        "isGrounded": cell_grounded,
                        "seats": seats,
                    }
                )

            rows_payload.append(
                {
                    "dayIdx": day_idx,
                    "weekNum": week_num,
                    "displayWeekNum": display_week,
                    "dayLabel": day_label,
                    "isoDate": iso_date,
                    "weekdayIdx": weekday_idx,
                    "shift": shift,
                    "isToday": is_today,
                    "isFrozen": is_frozen,
                    "cells": cells_payload,
                }
            )

    drivers_payload: list[dict[str, Any]] = []
    if is_manager:
        blocks_for_streaks: Sequence[tuple[str, str, ScheduleResult, bool]] = (
            all_blocks
            if all_blocks
            else [(resolved_block_id, resolved_block_label, result, is_primary)]
        )
        worked_dates_map = _collect_worked_dates_by_driver(blocks_for_streaks)
        num_days = int(result.cycle_dates.cycle_length_days)
        for d_prof in result.driver_profiles:
            norm_name = normalize_driver_name(d_prof.name)
            scheduled_count = sum(
                1
                for t in range(num_days)
                if is_worked_driver_lookup_entry(
                    result.driver_lookup.get((norm_name, t), ("OFF", "—"))
                )
            )
            drivers_payload.append(
                {
                    "name": norm_name,
                    "shiftType": d_prof.shift_type,
                    "isActive": d_prof.status.strip().lower() == "active",
                    "twoPersonQualified": bool(d_prof.two_person_qualified),
                    "isFillIn": bool(d_prof.is_fill_in),
                    "availableWeekdays": sorted(
                        int(w) for w in d_prof.available_weekdays
                    ),
                    "unavailableDays": sorted(int(u) for u in d_prof.unavailable_days),
                    "preferredVehicles": [str(v) for v in d_prof.preferred_vehicles],
                    "maxConsecutiveDays": int(d_prof.max_consecutive_days),
                    "target2wk": int(d_prof.target_2wk),
                    "scheduledShifts": scheduled_count,
                    "workedDates": worked_dates_map.get(norm_name.lower(), []),
                }
            )
    else:
        # D-003: Driver payloads omit inactive/removed drivers, manager notes, and other drivers' PTO.
        for d_prof in result.driver_profiles:
            if d_prof.status.strip().lower() != "active":
                continue
            drivers_payload.append(
                {
                    "name": normalize_driver_name(d_prof.name),
                    "shiftType": d_prof.shift_type,
                    "isActive": True,
                    "twoPersonQualified": bool(d_prof.two_person_qualified),
                    "isFillIn": bool(d_prof.is_fill_in),
                }
            )

    return {
        "boardMode": board_mode,
        "blockId": resolved_block_id,
        "blockLabel": resolved_block_label,
        "isPrimary": bool(is_primary),
        "weekFilter": int(week_filter),
        "weekOffset": int(week_offset),
        "highlightDriver": highlight_driver,
        "todayIso": today_iso,
        "freezeBeforeDayIdx": freeze_cutoff,
        "maxConsecutiveDaysLimit": MAX_CONSECUTIVE_DAYS_LIMIT,
        "dbReadError": bool(db_read_error),
        "versionToken": version_token,
        "vehicles": vehicles_payload,
        "rows": rows_payload,
        "drivers": drivers_payload,
    }


async def build_board_payload_verified(
    result: ScheduleResult,
    *,
    auth_context: AuthContext | None,
    board_mode: BoardMode = "read_only",
    week_filter: int = 0,
    week_offset: int = 0,
    highlight_driver: str = "ALL",
    block_label: str = "",
    is_primary: bool = True,
    today: date | None = None,
    all_blocks: Sequence[tuple[str, str, ScheduleResult, bool]] | None = None,
    db_read_error: bool = False,
    version_token: str | None = None,
    session: AsyncSession | None = None,
) -> dict[str, Any]:
    """
    Async wrapper around `build_board_payload` that re-validates `passcode_version` and
    (when PIN-verified) `pin_version` against PostgreSQL before serializing the board.
    """
    explicit_ctx = _require_explicit_auth_context(auth_context)
    verified_ctx = await verify_session_passcode_current(explicit_ctx, session=session)
    if not verified_ctx.is_manager and verified_ctx.driver_pin_verified:
        verified_ctx = await verify_session_driver_pin_current(
            verified_ctx, session=session
        )

    return build_board_payload(
        result,
        auth_context=verified_ctx,
        board_mode=board_mode,
        week_filter=week_filter,
        week_offset=week_offset,
        highlight_driver=highlight_driver,
        block_label=block_label,
        is_primary=is_primary,
        today=today,
        all_blocks=all_blocks,
        db_read_error=db_read_error,
        version_token=version_token,
    )
