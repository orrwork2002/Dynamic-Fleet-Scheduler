"""Pure Python server-side services for the Interactive Schedule Board.

Zero Streamlit imports — safe to execute on background event loops, worker threads,
and headless tests.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, Literal

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.orm.attributes import flag_modified

from src.auth import (
    AuthContext,
    AuthorizationError,
    require_driver_pin,
    require_manager,
    require_passcode,
    verify_session_driver_pin_current,
    verify_session_passcode_current,
)
from src.database import (
    DRAFT_SANDBOX_META_ID,
    EMAIL_SETTINGS_META_ID,
    PAYLOAD_JSON_KEY,
    PRIMARY_ACTIVE_META_ID,
    STACKED_BLOCKS_META_ID,
    ActiveScheduleMetadataORM,
    AssignmentRecordORM,
    CycleDateConfigORM,
    DriverProfileORM,
    SolverConfigORM,
    SwapRequest,
    SystemConstraintParamsORM,
    VehicleSpecORM,
    get_db_session,
    init_db,
)
from src.guardrails import _evaluate_driver_consecutive_streak
from src.mid_cycle_freeze import calendar_weekday_idx
from src.models import (
    MAX_CONSECUTIVE_DAYS_LIMIT,
    OPEN_SHIFT_LABEL,
    OPEN_SHIFTS_KEY,
    SEAT_2_SUFFIX,
    CycleDateConfig,
    DriverProfile,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
    _extract_called_out_driver,
    _get_vehicle_crew_size,
    _is_called_out_cell,
    _is_open_or_unassigned_cell,
    _normalize_crew_size,
    get_hub_today,
    is_synthetic_slot_status,
    is_worked_driver_lookup_entry,
    normalize_driver_name,
    normalize_raw_shift,
)
from src.schedule_diff import (
    ScheduleDiffReport,
    _normalize_cell_value,
    compute_schedule_diff,
)
from src.serialization import (
    _deserialize_schedule_result,
    _ensure_schedule_driver_profiles,
    _rebuild_assignments_and_lookups_from_grid,
    _serialize_schedule_result,
)
from src.state_persistence import (
    _decode_meta_payload,
    _format_published_version_token,
    _normalize_utc_dt,
    _parse_driver_serialized_to_tuples,
    _parse_grid_serialized_to_tuples,
    _save_json_meta_row,
    get_published_schedule_version_token,
)
from src.swap_routes import (
    SwapConflictError,
    SwapMutationResult,
    SwapRequestCreatePayload,
    _load_roster_drivers_from_db,
    _merge_roster_drivers_into_result,
    submit_swap_request_db,
)

logger = logging.getLogger(__name__)

BoardMode = Literal["read_only", "driver_pickup", "manager_edit"]

BOARD_MODES: tuple[BoardMode, ...] = ("read_only", "driver_pickup", "manager_edit")

BoardEditTarget = Literal["live", "draft"]

BOARD_EDIT_TARGETS: tuple[BoardEditTarget, ...] = ("live", "draft")

BoardEditKind = Literal["move", "swap", "assign", "open"]


class BoardEditValidationError(ValueError):
    """Raised when a staged board edit violates hard schedule or guardrail rules."""


class BoardConflictError(ValueError):
    """Raised when a draft or live board commit fails optimistic concurrency checks."""


@dataclass(slots=True, frozen=True)
class BoardSlotRef:
    """Identifies one seat slot on a schedule board."""

    day_idx: int
    vehicle_id: str
    shift_key: str


@dataclass(slots=True, frozen=True)
class BoardEditAction:
    """Single manager board edit action (`move`, `swap`, `assign`, or `open`)."""

    kind: BoardEditKind
    target: BoardSlotRef
    source: BoardSlotRef | None = None
    driver: str | None = None


@dataclass(slots=True, frozen=True)
class BoardBatchApplyResult:
    """Validated in-memory result of applying a batch of board edits."""

    updated_result: ScheduleResult
    diff_report: ScheduleDiffReport
    affected_drivers: list[str]
    warnings: list[str]


@dataclass(slots=True, frozen=True)
class BoardCommitResult:
    """Result of committing a validated batch of board edits to PostgreSQL."""

    updated_result: ScheduleResult
    diff_report: ScheduleDiffReport
    affected_drivers: list[str]
    warnings: list[str]
    saved_at: datetime
    version_token: str | None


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
        day_labels = b_res.cycle_dates.day_labels
        for (raw_drv, day_idx), entry in b_res.driver_lookup.items():
            if not is_worked_driver_lookup_entry(entry):
                continue
            norm_drv = normalize_driver_name(raw_drv)
            if not norm_drv:
                continue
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
    is_past_date: bool = False,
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
                and not is_past_date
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
    edit_target: BoardEditTarget | None = None,
    allow_quick_log_attendance: bool = False,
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
    if edit_target is not None and edit_target not in BOARD_EDIT_TARGETS:
        raise ValueError(f"Unsupported edit_target: {edit_target!r}")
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
        is_past_date = iso_date[:10] < today_iso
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
                            is_past_date=is_past_date,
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
                            is_past_date=is_past_date,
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
                            is_past_date=is_past_date,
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

    resolved_edit_target: BoardEditTarget | None = (
        (edit_target if edit_target is not None else "live")
        if board_mode == "manager_edit"
        else None
    )
    can_quick_log_attendance = bool(
        allow_quick_log_attendance
        and is_manager
        and not db_read_error
        and board_mode in ("read_only", "manager_edit")
        and edit_target != "draft"
    )

    return {
        "boardMode": board_mode,
        "editTarget": resolved_edit_target,
        "canQuickLogAttendance": can_quick_log_attendance,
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
    edit_target: BoardEditTarget | None = None,
    allow_quick_log_attendance: bool = False,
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
        edit_target=edit_target,
        allow_quick_log_attendance=allow_quick_log_attendance,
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


def _validate_slot_ref(
    result: ScheduleResult,
    slot: BoardSlotRef,
    fleet_by_id: dict[str, VehicleSpec],
    crew_sizes: dict[str, int],
    grid: dict[tuple[int, str, str], str],
    *,
    label: str,
) -> tuple[int, str, str]:
    """Validates day bounds, freeze cutoff, grounding status, and shift/seat key for one slot."""
    num_days = int(result.cycle_dates.cycle_length_days)
    freeze_cutoff = max(0, int(result.config.freeze_before_day_idx))

    if not (0 <= int(slot.day_idx) < num_days):
        raise BoardEditValidationError(
            f"Invalid {label} day index {slot.day_idx}; must be in 0..{num_days - 1}."
        )
    if int(slot.day_idx) < freeze_cutoff:
        raise BoardEditValidationError(
            f"Cannot edit frozen day {slot.day_idx} (freeze cutoff is day {freeze_cutoff})."
        )

    v_id = str(slot.vehicle_id or "").strip()
    v_spec = fleet_by_id.get(v_id)
    if v_spec is None:
        raise BoardEditValidationError(f"Unknown {label} vehicle '{v_id}'.")

    c_size = crew_sizes.get(v_id, 1)
    valid_keys = (
        ("Morning", f"Morning{SEAT_2_SUFFIX}", "Afternoon", f"Afternoon{SEAT_2_SUFFIX}")
        if c_size == 2
        else ("Morning", "Afternoon")
    )
    s_key = str(slot.shift_key or "").strip()
    if s_key not in valid_keys:
        raise BoardEditValidationError(
            f"Invalid {label} shift key '{s_key}' for Van {v_id} (crew_size={c_size})."
        )

    key = (int(slot.day_idx), v_id, s_key)
    raw_val = str(grid.get(key, OPEN_SHIFT_LABEL)).strip()
    sibling_grounded = False
    if c_size == 2:
        base_shift = normalize_raw_shift(s_key)
        sibling_key = (
            base_shift
            if s_key.endswith(SEAT_2_SUFFIX)
            else f"{base_shift}{SEAT_2_SUFFIX}"
        )
        sibling_raw = str(grid.get((int(slot.day_idx), v_id, sibling_key), "")).strip()
        sibling_grounded = sibling_raw.upper() == "GROUNDED"
    if (
        not v_spec.is_active_on_day(int(slot.day_idx))
        or raw_val.upper() == "GROUNDED"
        or sibling_grounded
    ):
        raise BoardEditValidationError(
            f"Cannot edit grounded slot Van {v_id} on day {slot.day_idx}."
        )
    return key


def apply_board_edits(
    result: ScheduleResult,
    edits: Sequence[BoardEditAction],
    *,
    all_blocks: Sequence[tuple[str, str, ScheduleResult, bool]] | None = None,
) -> BoardBatchApplyResult:
    """
    Validates and applies a sequence of manager board edits (`move`, `swap`, `assign`, `open`)
    to a cloned `ScheduleResult`, enforcing hard constraints and collecting soft guardrail warnings.

    Hard blocks (`BoardEditValidationError`):
    - Frozen days (`day_idx < freeze_before_day_idx`) or grounded vehicles/cells
    - Using a `CALLED OUT` cell as a draggable source or swap endpoint (`D-010`)
    - Same-day double-booking for any driver

    Preserves original drivers' `CALLED OUT` entries in `driver_lookup` when backfilling (`D-010`).
    """
    fleet_by_id = {v.vehicle_id: v for v in result.fleet}
    crew_sizes = {
        v.vehicle_id: _get_vehicle_crew_size(v, result=result) for v in result.fleet
    }
    active_profiles_by_lower = {
        normalize_driver_name(d.name).lower(): d
        for d in result.driver_profiles
        if d.status.strip().lower() == "active"
    }
    grid = dict(result.grid_lookup)

    for edit in edits:
        target_key = _validate_slot_ref(
            result, edit.target, fleet_by_id, crew_sizes, grid, label="target"
        )
        target_raw = str(grid.get(target_key, OPEN_SHIFT_LABEL)).strip()

        if edit.kind == "move":
            if edit.source is None:
                raise BoardEditValidationError(
                    "A source slot is required for move edits."
                )
            src_key = _validate_slot_ref(
                result, edit.source, fleet_by_id, crew_sizes, grid, label="source"
            )
            if src_key == target_key:
                continue
            src_raw = str(grid.get(src_key, OPEN_SHIFT_LABEL)).strip()
            if _is_called_out_cell(src_raw):
                raise BoardEditValidationError(
                    "CALLED OUT cells cannot be moved as a source; drop a replacement driver onto them to backfill."
                )
            if _is_open_or_unassigned_cell(src_raw) or is_synthetic_slot_status(
                src_raw
            ):
                raise BoardEditValidationError(
                    "Source slot has no assigned driver to move."
                )
            if (
                not _is_open_or_unassigned_cell(target_raw)
                and not _is_called_out_cell(target_raw)
                and not is_synthetic_slot_status(target_raw)
            ):
                raise BoardEditValidationError(
                    "Target slot is already occupied; use swap to exchange two drivers."
                )
            grid[target_key] = normalize_driver_name(src_raw)
            grid[src_key] = OPEN_SHIFT_LABEL

        elif edit.kind == "swap":
            if edit.source is None:
                raise BoardEditValidationError(
                    "A source slot is required for swap edits."
                )
            src_key = _validate_slot_ref(
                result, edit.source, fleet_by_id, crew_sizes, grid, label="source"
            )
            if src_key == target_key:
                continue
            src_raw = str(grid.get(src_key, OPEN_SHIFT_LABEL)).strip()
            if _is_called_out_cell(src_raw) or _is_called_out_cell(target_raw):
                raise BoardEditValidationError(
                    "CALLED OUT cells cannot be swapped; drop a replacement driver onto them to backfill."
                )
            src_is_drv = not (
                _is_open_or_unassigned_cell(src_raw)
                or is_synthetic_slot_status(src_raw)
            )
            tgt_is_drv = not (
                _is_open_or_unassigned_cell(target_raw)
                or is_synthetic_slot_status(target_raw)
            )
            if not src_is_drv and not tgt_is_drv:
                raise BoardEditValidationError(
                    "At least one slot in a swap must have an assigned driver."
                )
            grid[src_key] = (
                normalize_driver_name(target_raw) if tgt_is_drv else OPEN_SHIFT_LABEL
            )
            grid[target_key] = (
                normalize_driver_name(src_raw) if src_is_drv else OPEN_SHIFT_LABEL
            )

        elif edit.kind == "assign":
            raw_drv = str(edit.driver or "").strip()
            if "|" in raw_drv or "+" in raw_drv:
                raise BoardEditValidationError(
                    "Driver name contains invalid delimiter characters ('|' or '+')."
                )
            drv_name = normalize_driver_name(raw_drv)
            if (
                not drv_name
                or is_synthetic_slot_status(drv_name)
                or "|" in drv_name
                or "+" in drv_name
            ):
                raise BoardEditValidationError(
                    "A valid driver name is required for assign edits."
                )
            active_prof = active_profiles_by_lower.get(drv_name.lower())
            if active_prof is None:
                raise BoardEditValidationError(
                    f"Driver '{drv_name}' is not on the active driver roster."
                )
            grid[target_key] = normalize_driver_name(active_prof.name)

        elif edit.kind == "open":
            grid[target_key] = OPEN_SHIFT_LABEL

        else:
            raise BoardEditValidationError(
                f"Unsupported board edit kind: {edit.kind!r}"
            )

    # Hard check: zero same-day double-bookings across the resulting grid
    seen_driver_days: dict[tuple[int, str], tuple[str, str]] = {}
    for (day_idx, v_id, s_key), raw_val in grid.items():
        cleaned = str(raw_val or "").strip()
        if (
            not cleaned
            or _is_open_or_unassigned_cell(cleaned)
            or _is_called_out_cell(cleaned)
            or is_synthetic_slot_status(cleaned)
        ):
            continue
        norm_d = normalize_driver_name(cleaned)
        day_key = (day_idx, norm_d.lower())
        if day_key in seen_driver_days:
            prev_v, prev_s = seen_driver_days[day_key]
            raise BoardEditValidationError(
                f"Driver '{norm_d}' is already scheduled on day {day_idx} "
                f"(Van {prev_v} {prev_s}); same-day double-booking is not allowed."
            )
        seen_driver_days[day_key] = (v_id, s_key)

    fleet_copy = deepcopy(result.fleet)
    drivers_copy = deepcopy(result.driver_profiles)
    cycle_copy = deepcopy(result.cycle_dates)
    assignments, clean_grid, driver_lookup = _rebuild_assignments_and_lookups_from_grid(
        grid,
        fleet_copy,
        drivers_copy,
        cycle_copy,
        existing_driver_lookup=result.driver_lookup,
    )
    updated_result = ScheduleResult(
        status=result.status,
        objective_value=result.objective_value,
        solve_time_seconds=result.solve_time_seconds,
        fleet=fleet_copy,
        system_params=deepcopy(result.system_params),
        cycle_dates=cycle_copy,
        driver_profiles=drivers_copy,
        assignments=assignments,
        grid_lookup=clean_grid,
        driver_lookup=driver_lookup,
        config=deepcopy(result.config),
    )

    diff_report = compute_schedule_diff(updated_result, result)
    affected_set: set[str] = set()
    for sd in diff_report.changed_slots:
        ref_cat, ref_disp = _normalize_cell_value(sd.reference_value)
        draft_cat, draft_disp = _normalize_cell_value(sd.draft_value)
        if ref_cat == "driver":
            affected_set.add(ref_disp)
        if draft_cat == "driver":
            affected_set.add(draft_disp)

    warnings: list[str] = []
    profiles_by_lower = {
        normalize_driver_name(d.name).lower(): d for d in updated_result.driver_profiles
    }
    block_id = updated_result.cycle_dates.week1_start.isoformat()
    streak_blocks: list[tuple[str, str, ScheduleResult, bool]] = []
    if all_blocks:
        replaced = False
        for b_id, b_lbl, b_res, b_prim in all_blocks:
            if b_id == block_id:
                streak_blocks.append((b_id, b_lbl, updated_result, b_prim))
                replaced = True
            else:
                streak_blocks.append((b_id, b_lbl, b_res, b_prim))
        if not replaced:
            streak_blocks.append(
                (block_id, f"Cycle: {cycle_copy.window_summary}", updated_result, True)
            )
    else:
        streak_blocks.append(
            (block_id, f"Cycle: {cycle_copy.window_summary}", updated_result, True)
        )

    streak_checked: set[str] = set()
    for sd in diff_report.changed_slots:
        if sd.kind not in ("added", "reassigned"):
            continue
        draft_cat, drv_name = _normalize_cell_value(sd.draft_value)
        if draft_cat != "driver":
            continue
        d_prof = profiles_by_lower.get(drv_name.lower())
        if d_prof is not None:
            if (
                crew_sizes.get(sd.vehicle_id, 1) == 2
                and not d_prof.two_person_qualified
            ):
                warnings.append(
                    f"2-Crew Warning: {drv_name} is not 2-Person Qualified for Van {sd.vehicle_id} on {sd.day_label}."
                )
            if sd.day_idx in d_prof.unavailable_days:
                warnings.append(
                    f"PTO Warning: {drv_name} is marked unavailable on {sd.day_label}."
                )
            wkday = calendar_weekday_idx(cycle_copy.week1_start, sd.day_idx)
            if wkday not in d_prof.available_weekdays:
                warnings.append(
                    f"Availability Warning: {drv_name} is normally unavailable on {sd.day_label}."
                )
            base_shift = normalize_raw_shift(sd.shift_key)
            if d_prof.shift_type != base_shift:
                warnings.append(
                    f"Shift Mismatch: {drv_name} ({d_prof.shift_type}) assigned to {base_shift} on {sd.day_label}."
                )
        if drv_name.lower() not in streak_checked:
            streak_checked.add(drv_name.lower())
            max_streak, _ = _evaluate_driver_consecutive_streak(drv_name, streak_blocks)
            if max_streak > MAX_CONSECUTIVE_DAYS_LIMIT:
                warnings.append(
                    f"Streak Warning: {drv_name} would work {max_streak} consecutive days (limit {MAX_CONSECUTIVE_DAYS_LIMIT})."
                )

    return BoardBatchApplyResult(
        updated_result=updated_result,
        diff_report=diff_report,
        affected_drivers=sorted(affected_set),
        warnings=warnings,
    )


async def get_draft_schedule_version(
    *,
    auth_context: AuthContext | None,
    session: AsyncSession | None = None,
) -> datetime | None:
    """Returns the UTC `saved_at` timestamp of the Manager's Draft Sandbox (`id=2`)."""
    require_manager(_require_explicit_auth_context(auth_context))

    async def _probe(read_session: AsyncSession) -> datetime | None:
        saved_at = (
            await read_session.execute(
                select(ActiveScheduleMetadataORM.saved_at).where(
                    ActiveScheduleMetadataORM.id == DRAFT_SANDBOX_META_ID
                )
            )
        ).scalar_one_or_none()
        return _normalize_utc_dt(saved_at)

    if session is not None:
        return await _probe(session)

    await init_db()
    async with get_db_session() as own_session:
        return await _probe(own_session)


async def get_live_schedule_version_token(
    *,
    auth_context: AuthContext | None,
    session: AsyncSession | None = None,
) -> str | None:
    """
    Returns the optimistic concurrency version token for published schedules (`id=1` + `id=3`).
    Re-validates non-manager `passcode_version` against PostgreSQL.
    """
    explicit_ctx = _require_explicit_auth_context(auth_context)
    verified_ctx = await verify_session_passcode_current(explicit_ctx, session=session)
    return await get_published_schedule_version_token(
        auth_context=verified_ctx, session=session
    )


async def _load_primary_schedule_in_session(
    tx_session: AsyncSession,
    primary_meta: ActiveScheduleMetadataORM,
    *,
    lock_assignments: bool = False,
) -> ScheduleResult:
    """Reconstructs the primary `ScheduleResult` inside an active DB transaction without reading `st.session_state`."""
    cd_orm = await tx_session.get(CycleDateConfigORM, 1)
    cycle_dates = cd_orm.to_domain() if cd_orm is not None else CycleDateConfig()

    sp_orm = await tx_session.get(SystemConstraintParamsORM, 1)
    system_params = (
        sp_orm.to_domain() if sp_orm is not None else SystemConstraintParams()
    )

    cfg_orm = await tx_session.get(SolverConfigORM, 1)
    config = cfg_orm.to_domain() if cfg_orm is not None else SolverConfig()

    email_meta_row = await tx_session.get(
        ActiveScheduleMetadataORM, EMAIL_SETTINGS_META_ID
    )
    email_payload = _decode_meta_payload(email_meta_row) or {}
    crew_map: dict[str, int] = {
        str(k): _normalize_crew_size(v)
        for k, v in (email_payload.get("vehicle_crew_sizes") or {}).items()
    }
    qual_map: dict[str, bool] = {
        str(k).strip().lower(): bool(v)
        for k, v in (email_payload.get("driver_two_person_qualified") or {}).items()
    }
    fill_in_map: dict[str, bool] = {
        str(k).strip().lower(): bool(v)
        for k, v in (email_payload.get("driver_fill_in") or {}).items()
    }

    # Unwrap PAYLOAD_JSON_KEY if present, matching src/state_persistence.py
    raw_grid_dict: dict[str, str] = {}
    decoded_grid = _decode_meta_payload(primary_meta)
    if isinstance(decoded_grid, dict):
        raw_grid_dict = {
            str(k): val
            for k, val in decoded_grid.items()
            if k != PAYLOAD_JSON_KEY and isinstance(val, str)
        }
    parsed_grid = _parse_grid_serialized_to_tuples(raw_grid_dict)

    drv_rows = (
        (
            await tx_session.execute(
                select(DriverProfileORM)
                .options(
                    selectinload(DriverProfileORM.available_weekday_rows),
                    selectinload(DriverProfileORM.unavailable_day_rows),
                    selectinload(DriverProfileORM.preferred_vehicle_rows),
                )
                .order_by(DriverProfileORM.roster_order, DriverProfileORM.name)
            )
        )
        .scalars()
        .all()
    )
    drivers: list[DriverProfile] = []
    for d_orm in drv_rows:
        prof = d_orm.to_domain()
        low_name = prof.name.strip().lower()
        prof.two_person_qualified = qual_map.get(low_name, False)
        prof.is_fill_in = fill_in_map.get(low_name, False)
        drivers.append(prof)

    # Reconcile authoritative AssignmentRecordORM rows onto primary_meta.grid_lookup_serialized
    a_stmt = select(AssignmentRecordORM).order_by(
        AssignmentRecordORM.day_idx,
        AssignmentRecordORM.vehicle,
        AssignmentRecordORM.shift,
    )
    if lock_assignments:
        a_stmt = a_stmt.with_for_update()
    a_rows = (await tx_session.execute(a_stmt)).scalars().all()
    if a_rows:
        valid_driver_names = {d.name for d in drivers}
        assigned_slot_map: dict[tuple[int, str, str], str] = {
            (int(a.day_idx), a.vehicle, a.shift): a.driver for a in a_rows
        }
        for slot_key, val in list(parsed_grid.items()):
            if val in valid_driver_names and slot_key not in assigned_slot_map:
                parsed_grid[slot_key] = OPEN_SHIFT_LABEL
        parsed_grid.update(assigned_slot_map)

    inferred_two_crew = {
        v_id for (_, v_id, s_key) in parsed_grid if str(s_key).endswith(SEAT_2_SUFFIX)
    }

    veh_rows = (
        (
            await tx_session.execute(
                select(VehicleSpecORM)
                .options(selectinload(VehicleSpecORM.grounding_record))
                .order_by(VehicleSpecORM.display_order, VehicleSpecORM.vehicle_id)
            )
        )
        .scalars()
        .all()
    )
    fleet: list[VehicleSpec] = []
    for v_orm in veh_rows:
        v_spec = v_orm.to_domain()
        v_spec.crew_size = crew_map.get(
            v_spec.vehicle_id, 2 if v_spec.vehicle_id in inferred_two_crew else 1
        )
        fleet.append(v_spec)

    drivers = _ensure_schedule_driver_profiles(drivers, parsed_grid)
    existing_drv_lookup = _parse_driver_serialized_to_tuples(
        dict(primary_meta.driver_lookup_serialized or {})
    )
    assignments, clean_grid, driver_lookup = _rebuild_assignments_and_lookups_from_grid(
        parsed_grid,
        fleet,
        drivers,
        cycle_dates,
        existing_driver_lookup=existing_drv_lookup or None,
    )
    return ScheduleResult(
        status=primary_meta.status or "OPTIMAL",
        objective_value=float(primary_meta.objective_value or 0.0),
        solve_time_seconds=float(primary_meta.solve_time_seconds or 0.0),
        fleet=fleet,
        system_params=system_params,
        cycle_dates=cycle_dates,
        driver_profiles=drivers,
        assignments=assignments,
        grid_lookup=clean_grid,
        driver_lookup=driver_lookup,
        config=config,
    )


async def commit_draft_board_edits_db(
    edits: Sequence[BoardEditAction],
    *,
    auth_context: AuthContext | None,
    expected_saved_at: datetime | None = None,
    all_blocks: Sequence[tuple[str, str, ScheduleResult, bool]] | None = None,
    session: AsyncSession | None = None,
) -> BoardCommitResult:
    """
    Atomically validates and persists a batch of Manager drag-and-drop edits to the
    Draft Sandbox (`ActiveScheduleMetadataORM(id=2)`) under `SELECT ... FOR UPDATE`.

    Raises `AuthorizationError` for non-managers, `BoardEditValidationError` for invalid
    edits, and `BoardConflictError` if the draft was modified concurrently or is missing.
    """
    require_manager(_require_explicit_auth_context(auth_context))

    async def _run_in_tx(tx_session: AsyncSession) -> BoardCommitResult:
        draft_row = (
            (
                await tx_session.execute(
                    select(ActiveScheduleMetadataORM)
                    .where(ActiveScheduleMetadataORM.id == DRAFT_SANDBOX_META_ID)
                    .with_for_update()
                )
            )
            .scalars()
            .first()
        )
        if draft_row is None:
            raise BoardConflictError(
                "Draft schedule not found or has been cleared; reload before saving."
            )
        current_saved_at = _normalize_utc_dt(draft_row.saved_at)
        if current_saved_at is not None and (
            expected_saved_at is None
            or current_saved_at != _normalize_utc_dt(expected_saved_at)
        ):
            raise BoardConflictError(
                "Draft schedule was modified in another session; reload before saving."
            )

        draft_payload = _decode_meta_payload(draft_row)
        if not isinstance(draft_payload, dict):
            raise BoardConflictError("Draft schedule payload is corrupted or empty.")

        draft_res = _deserialize_schedule_result(
            draft_payload, include_grid_former_drivers=True
        )
        roster_drivers = await _load_roster_drivers_from_db(tx_session)
        _merge_roster_drivers_into_result(draft_res, roster_drivers)
        applied = apply_board_edits(draft_res, edits, all_blocks=all_blocks)
        block_label = str(draft_payload.get("block_label", "") or "")
        notes = str(draft_payload.get("notes", "") or "")
        updated_payload = _serialize_schedule_result(
            applied.updated_result,
            block_label=block_label,
            notes=notes,
        )
        new_saved_at = await _save_json_meta_row(
            tx_session,
            DRAFT_SANDBOX_META_ID,
            status_label=f"DRAFT: {updated_payload.get('block_label', 'Sandbox')}",
            payload=updated_payload,
            existing_row=draft_row,
        )
        return BoardCommitResult(
            updated_result=applied.updated_result,
            diff_report=applied.diff_report,
            affected_drivers=applied.affected_drivers,
            warnings=applied.warnings,
            saved_at=new_saved_at,
            version_token=new_saved_at.isoformat(),
        )

    if session is not None:
        res = await _run_in_tx(session)
        await session.flush()
        return res

    await init_db()
    async with get_db_session() as own_session:
        res = await _run_in_tx(own_session)
        await own_session.commit()
        return res


async def commit_live_board_edits_db(
    edits: Sequence[BoardEditAction],
    *,
    block_id: str | None = None,
    auth_context: AuthContext | None,
    expected_version_token: str | None = None,
    all_blocks: Sequence[tuple[str, str, ScheduleResult, bool]] | None = None,
    session: AsyncSession | None = None,
) -> BoardCommitResult:
    """
    Atomically validates and persists a batch of Manager live-schedule edits across either
    the primary active schedule (`id=1` + `AssignmentRecordORM`) or a stacked block (`id=3`).

    Follows `D-008` canonical lock ordering:
    `SystemConstraintParamsORM(1)` -> `ActiveScheduleMetadataORM(1)` -> `ActiveScheduleMetadataORM(3)`.
    Never deletes or alters `CallOutRecordORM` rows when backfilling `CALLED OUT` cells (`D-010`).
    Raises `BoardConflictError` with zero partial writes if `expected_version_token` is stale.
    """
    require_manager(_require_explicit_auth_context(auth_context))

    async def _run_in_tx(tx_session: AsyncSession) -> BoardCommitResult:
        # D-008 canonical lock order: SystemConstraintParamsORM(1) -> meta(1) -> meta(3)
        await tx_session.execute(
            select(SystemConstraintParamsORM)
            .where(SystemConstraintParamsORM.id == 1)
            .with_for_update()
        )
        primary_meta = (
            (
                await tx_session.execute(
                    select(ActiveScheduleMetadataORM)
                    .where(ActiveScheduleMetadataORM.id == PRIMARY_ACTIVE_META_ID)
                    .with_for_update()
                )
            )
            .scalars()
            .first()
        )
        stacked_meta = (
            (
                await tx_session.execute(
                    select(ActiveScheduleMetadataORM)
                    .where(ActiveScheduleMetadataORM.id == STACKED_BLOCKS_META_ID)
                    .with_for_update()
                )
            )
            .scalars()
            .first()
        )

        current_token = _format_published_version_token(
            primary_meta.saved_at if primary_meta is not None else None,
            stacked_meta.saved_at if stacked_meta is not None else None,
        )
        if current_token is not None and (
            expected_version_token is None or current_token != expected_version_token
        ):
            raise BoardConflictError(
                "Live schedule changed concurrently (e.g. a swap or pickup was applied). "
                "Reload before applying edits."
            )

        if primary_meta is None:
            raise BoardConflictError(
                f"Primary active schedule metadata (id={PRIMARY_ACTIVE_META_ID}) is missing."
            )

        cd_orm = await tx_session.get(CycleDateConfigORM, 1)
        primary_block_id = (
            cd_orm.to_domain() if cd_orm is not None else CycleDateConfig()
        ).week1_start.isoformat()
        clean_block_id = (block_id or "").strip()
        is_primary_target = (not clean_block_id) or (clean_block_id == primary_block_id)

        if is_primary_target:
            primary_res = await _load_primary_schedule_in_session(
                tx_session, primary_meta, lock_assignments=True
            )
            applied = apply_board_edits(primary_res, edits, all_blocks=all_blocks)
            valid_vehicle_ids = {v.vehicle_id for v in applied.updated_result.fleet}

            await tx_session.execute(delete(AssignmentRecordORM))
            await tx_session.flush()

            seen_slots: set[tuple[int, str, str]] = set()
            for a_rec in applied.updated_result.assignments:
                slot_key = (int(a_rec.day_idx), a_rec.vehicle, a_rec.shift)
                drv_clean = str(a_rec.driver or "").strip()
                if (
                    a_rec.vehicle in valid_vehicle_ids
                    and drv_clean
                    and not is_synthetic_slot_status(drv_clean)
                    and slot_key not in seen_slots
                ):
                    seen_slots.add(slot_key)
                    tx_session.add(AssignmentRecordORM.from_domain(a_rec))

            now_utc = datetime.now(UTC)
            primary_meta.grid_lookup_serialized = {
                f"{k[0]}|{k[1]}|{k[2]}": v
                for k, v in applied.updated_result.grid_lookup.items()
            }
            primary_meta.driver_lookup_serialized = {
                f"{k[0]}|{k[1]}": [v[0], v[1]]
                for k, v in applied.updated_result.driver_lookup.items()
            }
            primary_meta.saved_at = now_utc
            flag_modified(primary_meta, "grid_lookup_serialized")
            flag_modified(primary_meta, "driver_lookup_serialized")

            new_token = _format_published_version_token(
                now_utc,
                stacked_meta.saved_at if stacked_meta is not None else None,
            )
            return BoardCommitResult(
                updated_result=applied.updated_result,
                diff_report=applied.diff_report,
                affected_drivers=applied.affected_drivers,
                warnings=applied.warnings,
                saved_at=now_utc,
                version_token=new_token,
            )

        # Stacked block target (id=3)
        stacked_wrapper = _decode_meta_payload(stacked_meta)
        raw_blocks = (
            list(stacked_wrapper.get("blocks", []))
            if isinstance(stacked_wrapper, dict)
            and isinstance(stacked_wrapper.get("blocks"), list)
            else []
        )
        target_idx: int | None = None
        for idx, blk in enumerate(raw_blocks):
            if isinstance(blk, dict) and (
                str(blk.get("block_id") or "").strip() == clean_block_id
                or str((blk.get("cycle_dates") or {}).get("week1_start") or "").strip()
                == clean_block_id
            ):
                target_idx = idx
                break
        if target_idx is None:
            raise BoardConflictError(
                f"Stacked schedule block '{clean_block_id}' not found; reload before saving."
            )

        target_block_dict = raw_blocks[target_idx]
        stacked_res = _deserialize_schedule_result(
            target_block_dict, include_grid_former_drivers=True
        )
        roster_drivers = await _load_roster_drivers_from_db(tx_session)
        _merge_roster_drivers_into_result(stacked_res, roster_drivers)
        applied = apply_board_edits(stacked_res, edits, all_blocks=all_blocks)
        raw_blocks[target_idx] = _serialize_schedule_result(
            applied.updated_result,
            block_label=str(target_block_dict.get("block_label", "") or ""),
            notes=str(target_block_dict.get("notes", "") or ""),
        )
        new_stacked_saved_at = await _save_json_meta_row(
            tx_session,
            STACKED_BLOCKS_META_ID,
            status_label=f"STACKED_BLOCKS ({len(raw_blocks)})",
            payload={"blocks": raw_blocks},
            existing_row=stacked_meta,
        )
        new_token = _format_published_version_token(
            primary_meta.saved_at,
            new_stacked_saved_at,
        )
        return BoardCommitResult(
            updated_result=applied.updated_result,
            diff_report=applied.diff_report,
            affected_drivers=applied.affected_drivers,
            warnings=applied.warnings,
            saved_at=new_stacked_saved_at,
            version_token=new_token,
        )

    if session is not None:
        res = await _run_in_tx(session)
        await session.flush()
        return res

    await init_db()
    async with get_db_session() as own_session:
        res = await _run_in_tx(own_session)
        await own_session.commit()
        return res


@dataclass(slots=True, frozen=True)
class OpenShiftPickupPreview:
    """Live eligibility and guardrail preview for a tapped open shift slot."""

    driver_name: str
    block_id: str
    day_idx: int
    week_num: int
    day_label: str
    iso_date: str
    vehicle_id: str
    shift_key: str
    base_shift: str
    crew_size: int
    is_eligible: bool
    blockers: list[str]
    warnings: list[str]
    projected_streak_days: int
    two_person_qualified: bool
    is_available_day: bool


def preview_open_shift_pickup(
    result: ScheduleResult,
    slot: BoardSlotRef,
    *,
    driver_name: str,
    auth_context: AuthContext | None,
    all_blocks: Sequence[tuple[str, str, ScheduleResult, bool]] | None = None,
    today: date | None = None,
    current_passcode_version: int | None = None,
    current_pin_version: int | None = None,
) -> OpenShiftPickupPreview:
    """
    Computes live eligibility, 2-crew qualification, availability, and consecutive-day streak
    preview for a tapped `OPEN` shift slot.

    Enforces `require_driver_pin(..., allow_manager=True)` (`D-003`) so unverified or other
    drivers cannot read another driver's PTO or weekday availability, and rejects frozen,
    grounded, `CALLED OUT` (`D-009`), or already-assigned cells with `BoardEditValidationError`.
    """
    explicit_ctx = _require_explicit_auth_context(auth_context)
    require_driver_pin(
        driver_name,
        explicit_ctx,
        current_passcode_version=current_passcode_version,
        current_pin_version=current_pin_version,
        allow_manager=True,
    )

    fleet_by_id = {v.vehicle_id: v for v in result.fleet}
    crew_sizes = {
        v.vehicle_id: _get_vehicle_crew_size(v, result=result) for v in result.fleet
    }
    slot_key = _validate_slot_ref(
        result, slot, fleet_by_id, crew_sizes, result.grid_lookup, label="pickup"
    )
    raw_val = str(result.grid_lookup.get(slot_key, OPEN_SHIFT_LABEL)).strip()
    if _is_called_out_cell(raw_val):
        raise BoardEditValidationError(
            "CALLED OUT shifts cannot be tapped for pickup; a Dispatch Manager must open the shift first."
        )
    if not _is_open_or_unassigned_cell(raw_val):
        raise BoardEditValidationError(
            f"Van {slot.vehicle_id} ({slot.shift_key}) on day {slot.day_idx} is no longer open."
        )

    norm_driver = normalize_driver_name(driver_name)
    if not norm_driver or is_synthetic_slot_status(norm_driver):
        raise BoardEditValidationError(
            "A valid driver name is required for shift pickup."
        )

    day_idx, week_num, day_label, iso_date = result.cycle_dates.day_labels[slot.day_idx]
    block_id = result.cycle_dates.week1_start.isoformat()
    base_shift = normalize_raw_shift(slot.shift_key)
    c_size = crew_sizes.get(slot.vehicle_id, 1)

    d_prof = next(
        (
            d
            for d in result.driver_profiles
            if normalize_driver_name(d.name).lower() == norm_driver.lower()
        ),
        None,
    )

    blockers: list[str] = []
    warnings: list[str] = []
    effective_today = today if today is not None else get_hub_today()
    today_iso = effective_today.isoformat()
    target_iso_date = str(iso_date)[:10]
    if target_iso_date and target_iso_date < today_iso:
        blockers.append(
            f"Cannot pick up past-date shift on {day_label} ({target_iso_date}); "
            f"only today ({today_iso}) or future shifts can be claimed."
        )

    two_person_qualified = (
        bool(d_prof.two_person_qualified) if d_prof is not None else False
    )
    is_available_day = True

    if d_prof is None or d_prof.status.strip().lower() != "active":
        blockers.append(f"{norm_driver} is not on the active driver roster.")
    else:
        norm_driver = normalize_driver_name(d_prof.name)
        wkday = calendar_weekday_idx(result.cycle_dates.week1_start, day_idx)
        if day_idx in d_prof.unavailable_days:
            is_available_day = False
            warnings.append(
                f"PTO / Unavailable: {norm_driver} has {day_label} marked off."
            )
        elif wkday not in d_prof.available_weekdays:
            is_available_day = False
            warnings.append(
                f"Availability: {norm_driver} is normally unavailable on {day_label}."
            )
        if c_size == 2 and not two_person_qualified:
            warnings.append(
                f"2-Person Qualification: {norm_driver} is not flagged as 2-Person Qualified for Van {slot.vehicle_id}."
            )
        if d_prof.shift_type != base_shift:
            warnings.append(
                f"Shift Window: {norm_driver} is a {d_prof.shift_type} driver picking up a {base_shift} shift."
            )

    existing_entry = result.driver_lookup.get((norm_driver, day_idx), ("OFF", "—"))
    if not is_worked_driver_lookup_entry(existing_entry) and d_prof is not None:
        existing_entry = result.driver_lookup.get((d_prof.name, day_idx), ("OFF", "—"))
    if not is_worked_driver_lookup_entry(existing_entry):
        for (g_day, g_veh, g_shf), g_val in result.grid_lookup.items():
            if g_day != day_idx:
                continue
            g_clean = str(g_val or "").strip()
            if (
                not g_clean
                or _is_open_or_unassigned_cell(g_clean)
                or _is_called_out_cell(g_clean)
                or is_synthetic_slot_status(g_clean)
            ):
                continue
            if normalize_driver_name(g_clean).lower() == norm_driver.lower():
                existing_entry = (g_shf, g_veh)
                break
    if is_worked_driver_lookup_entry(existing_entry):
        blockers.append(
            f"{norm_driver} is already scheduled on {day_label} (Van {existing_entry[1]} {existing_entry[0]})."
        )

    if all_blocks and target_iso_date:
        for b_id, b_lbl, b_res, _b_prim in all_blocks:
            other_block_id = (
                str(b_id or "").strip() or b_res.cycle_dates.week1_start.isoformat()
            )
            if other_block_id == block_id:
                continue
            other_day_idx = next(
                (
                    d_i
                    for d_i, _, _, other_iso in b_res.cycle_dates.day_labels
                    if str(other_iso)[:10] == target_iso_date
                ),
                None,
            )
            if other_day_idx is None:
                continue
            other_entry: tuple[str, str] | None = None
            for (raw_drv, d_i), entry in b_res.driver_lookup.items():
                if d_i != other_day_idx:
                    continue
                if not is_worked_driver_lookup_entry(entry):
                    continue
                if normalize_driver_name(raw_drv).lower() == norm_driver.lower():
                    other_entry = entry
                    break
            if other_entry is None:
                for (g_day, g_veh, g_shf), g_val in b_res.grid_lookup.items():
                    if g_day != other_day_idx:
                        continue
                    g_clean = str(g_val or "").strip()
                    if (
                        not g_clean
                        or _is_open_or_unassigned_cell(g_clean)
                        or _is_called_out_cell(g_clean)
                        or is_synthetic_slot_status(g_clean)
                    ):
                        continue
                    if normalize_driver_name(g_clean).lower() == norm_driver.lower():
                        other_entry = (g_shf, g_veh)
                        break
            if other_entry is not None:
                block_ref = str(b_lbl or "").strip() or other_block_id
                blockers.append(
                    f"{norm_driver} is already scheduled on {day_label} ({target_iso_date}) "
                    f"in another published block ({block_ref}: Van {other_entry[1]} {other_entry[0]})."
                )

    blocks_for_streak: list[tuple[str, str, ScheduleResult, bool]] = []
    if all_blocks:
        replaced = False
        for b_id, b_lbl, b_res, b_prim in all_blocks:
            if b_id == block_id:
                blocks_for_streak.append((b_id, b_lbl, result, b_prim))
                replaced = True
            else:
                blocks_for_streak.append((b_id, b_lbl, b_res, b_prim))
        if not replaced:
            blocks_for_streak.append(
                (block_id, f"Cycle: {result.cycle_dates.window_summary}", result, True)
            )
    else:
        blocks_for_streak.append(
            (block_id, f"Cycle: {result.cycle_dates.window_summary}", result, True)
        )
    projected_streak, _ = _evaluate_driver_consecutive_streak(
        norm_driver,
        blocks_for_streak,
        target_block_week_of=block_id,
        extra_work_days_in_target=[day_idx],
    )
    if projected_streak > MAX_CONSECUTIVE_DAYS_LIMIT:
        warnings.append(
            f"Consecutive Streak: picking up this shift creates a {projected_streak}-day streak "
            f"(limit {MAX_CONSECUTIVE_DAYS_LIMIT})."
        )

    return OpenShiftPickupPreview(
        driver_name=norm_driver,
        block_id=block_id,
        day_idx=day_idx,
        week_num=week_num,
        day_label=day_label,
        iso_date=iso_date,
        vehicle_id=slot.vehicle_id,
        shift_key=slot.shift_key,
        base_shift=base_shift,
        crew_size=c_size,
        is_eligible=len(blockers) == 0,
        blockers=blockers,
        warnings=warnings,
        projected_streak_days=projected_streak,
        two_person_qualified=two_person_qualified,
        is_available_day=is_available_day,
    )


async def submit_open_shift_pickup_db(
    result: ScheduleResult,
    slot: BoardSlotRef,
    *,
    driver_name: str,
    notes: str = "",
    auth_context: AuthContext | None,
    all_blocks: Sequence[tuple[str, str, ScheduleResult, bool]] | None = None,
    today: date | None = None,
    session: AsyncSession | None = None,
) -> SwapMutationResult:
    """
    Validates a Driver tap-to-pick-up request on an `OPEN` shift against authoritative live
    DB schedule state and submits a `Pending` Swap Portal request via `submit_swap_request_db`.

    Enforces `require_driver_pin(..., allow_manager=True)` and runs fail-closed DB
    `passcode_version` + `pin_version` re-checks at the start of the DB transaction before
    acquiring canonical D-008 locks (`Meta(1) -> Meta(3)`) and freshly loading all live
    published blocks. Raises `BoardConflictError` or `SwapConflictError` with zero DB writes
    on missing/stale blocks, filled slots, past dates, cross-block conflicts, or duplicate
    pending requests.
    """
    explicit_ctx = _require_explicit_auth_context(auth_context)
    ctx = require_driver_pin(driver_name, explicit_ctx, allow_manager=True)
    target_block_id = result.cycle_dates.week1_start.isoformat()
    _ = all_blocks  # Authoritative live blocks are always loaded freshly under DB locks.

    async def _run_in_tx(tx_session: AsyncSession) -> SwapMutationResult:
        # 1. Fail-closed DB revocation checks BEFORE any slot or eligibility validation
        verified_ctx = await verify_session_passcode_current(ctx, session=tx_session)
        if not verified_ctx.is_manager:
            verified_ctx = await verify_session_driver_pin_current(
                verified_ctx, session=tx_session
            )

        # 2. Canonical D-008 lock ordering: ActiveScheduleMetadataORM(1) -> ActiveScheduleMetadataORM(3)
        primary_meta = (
            (
                await tx_session.execute(
                    select(ActiveScheduleMetadataORM)
                    .where(ActiveScheduleMetadataORM.id == PRIMARY_ACTIVE_META_ID)
                    .with_for_update()
                )
            )
            .scalars()
            .first()
        )
        stacked_meta = (
            (
                await tx_session.execute(
                    select(ActiveScheduleMetadataORM)
                    .where(ActiveScheduleMetadataORM.id == STACKED_BLOCKS_META_ID)
                    .with_for_update()
                )
            )
            .scalars()
            .first()
        )

        # 3. Freshly load ALL live published blocks (primary + stacked) from the locked transaction
        live_blocks: list[tuple[str, str, ScheduleResult, bool]] = []
        authoritative_res: ScheduleResult | None = None

        if primary_meta is not None:
            loaded_primary = await _load_primary_schedule_in_session(
                tx_session, primary_meta
            )
            p_id = loaded_primary.cycle_dates.week1_start.isoformat()
            p_lbl = f"Cycle: {loaded_primary.cycle_dates.window_summary}"
            live_blocks.append((p_id, p_lbl, loaded_primary, True))
            if p_id == target_block_id:
                authoritative_res = loaded_primary

        if stacked_meta is not None:
            stacked_wrapper = _decode_meta_payload(stacked_meta)
            raw_blocks = (
                list(stacked_wrapper.get("blocks", []))
                if isinstance(stacked_wrapper, dict)
                and isinstance(stacked_wrapper.get("blocks"), list)
                else []
            )
            if raw_blocks:
                roster_drivers = await _load_roster_drivers_from_db(tx_session)
                for blk in raw_blocks:
                    if not isinstance(blk, dict):
                        continue
                    blk_res = _deserialize_schedule_result(
                        blk, include_grid_former_drivers=True
                    )
                    _merge_roster_drivers_into_result(blk_res, roster_drivers)
                    b_id = (
                        str(blk.get("block_id") or "").strip()
                        or blk_res.cycle_dates.week1_start.isoformat()
                    )
                    b_lbl = (
                        str(blk.get("block_label") or "").strip()
                        or f"Cycle: {blk_res.cycle_dates.window_summary}"
                    )
                    live_blocks.append((b_id, b_lbl, blk_res, False))
                    if authoritative_res is None and (
                        b_id == target_block_id
                        or blk_res.cycle_dates.week1_start.isoformat()
                        == target_block_id
                    ):
                        authoritative_res = blk_res

        if authoritative_res is None:
            raise BoardConflictError(
                f"Schedule block '{target_block_id}' is no longer live; reload before picking up a shift."
            )

        # 4. Re-run preview against authoritative live schedule state and ALL locked live blocks
        preview = preview_open_shift_pickup(
            authoritative_res,
            slot,
            driver_name=driver_name,
            auth_context=verified_ctx,
            all_blocks=live_blocks,
            today=today,
        )
        if not preview.is_eligible:
            raise SwapConflictError(" ".join(preview.blockers))

        # 5. Reject duplicate Pending pickup for the same (weekOf, driver1, day, vehicle, shift)
        # Unlocked SELECT: Meta(1) -> Meta(3) already serializes submits; locking SwapRequest after Meta(1) causes an AB-BA deadlock against update_swap_status_db.
        dup_stmt = select(SwapRequest.id).where(
            SwapRequest.status == "Pending",
            SwapRequest.openShiftRequestMode == "pickup",
            SwapRequest.weekOf == preview.block_id,
            func.lower(SwapRequest.driver1) == preview.driver_name.lower(),
            SwapRequest.driver2DayIdx == preview.day_idx,
            SwapRequest.driver2Vehicle == preview.vehicle_id,
            SwapRequest.driver2Shift == preview.shift_key,
        )
        existing_pending_id = (await tx_session.execute(dup_stmt)).scalars().first()
        if existing_pending_id is not None:
            raise SwapConflictError(
                f"A pending pickup request ({existing_pending_id}) already exists for "
                f"{preview.driver_name} on Van {preview.vehicle_id} ({preview.shift_key}) "
                f"for {preview.day_label}."
            )

        payload = SwapRequestCreatePayload(
            weekOf=preview.block_id,
            driver1=preview.driver_name,
            driver2=OPEN_SHIFTS_KEY,
            driver2DayIdx=preview.day_idx,
            driver2Day=f"{preview.day_label} (W{preview.week_num})",
            driver2Shift=preview.shift_key,
            driver2Vehicle=preview.vehicle_id,
            openShiftRequestMode="pickup",
            requestKind="pickup",
            notes=str(notes or "").strip(),
            status="Pending",
        )
        return await submit_swap_request_db(
            payload, tx_session, auth_context=verified_ctx, today=today
        )

    if session is not None:
        return await _run_in_tx(session)

    await init_db()
    async with get_db_session() as own_session:
        mutation = await _run_in_tx(own_session)
        await own_session.commit()
        return mutation
