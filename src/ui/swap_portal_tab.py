from __future__ import annotations

import html
import logging
import time
from collections.abc import Mapping
from datetime import date, datetime, timedelta
from typing import Any, Literal
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st
from google.genai import errors as genai_errors
from pandas.io.formats.style import Styler
from sqlalchemy.exc import SQLAlchemyError

from src.attendance_service import (
    find_default_block_index_for_date,
    find_default_shift_index_for_date,
)
from src.auth import (
    DEFAULT_DESIGNATED_MANAGER_EMAILS,
    AuthContext,
    AuthorizationError,
    get_current_auth_context,
)
from src.database import DatabaseConfigurationError
from src.email_service import (
    _find_eligible_drivers_for_open_shift,
    _get_smtp_configuration,
    _notify_eligible_drivers_of_open_shift,
    _notify_on_new_driver_request,
    _send_hub_email_notification,
    save_smtp_configuration,
)
from src.gemini_swap_assistant import (
    GeminiConfigError,
    GeminiDisabledError,
    ParsedSwapIntent,
    get_gemini_api_key,
    get_gemini_model,
    is_gemini_swap_enabled,
    parse_driver_swap_request,
)
from src.guardrails import (
    _check_swap_request_consecutive_flag,
    _check_swap_request_qualification_flag,
    _evaluate_driver_consecutive_streak,
    _extract_pto_days_and_slots,
    _is_shift_giveaway_request,
    _is_time_off_request,
    _resolve_target_block_for_request,
)
from src.history_store import run_async
from src.mid_cycle_freeze import calendar_weekday_idx
from src.models import (
    GIVE_SHIFT_PARTNER_KEY,
    MAX_CONSECUTIVE_DAYS_LIMIT,
    OPEN_SHIFT_LABEL,
    OPEN_SHIFTS_KEY,
    SEAT_2_SUFFIX,
    TIME_OFF_PARTNER_KEY,
    CycleDateConfig,
    DriverProfile,
    ScheduleResult,
    _extract_called_out_driver,
    _get_co_driver_on_slot,
    _get_driver_exact_seat_key_on_day,
    _get_vehicle_crew_size,
    _is_called_out_cell,
    _is_driver_two_person_qualified,
    _is_open_or_unassigned_cell,
    _parse_shift_and_seat,
    _shift_key_for_seat,
    get_hub_today,
    is_open_shift_entity,
    is_worked_driver_lookup_entry,
    normalize_driver_name,
    normalize_raw_shift,
)
from src.schedule_block_windows import analyze_published_block_coverage
from src.schedule_manager import (
    _get_published_schedule_blocks,
    _refresh_session_cache_from_db,
)
from src.serialization import _deserialize_schedule_result
from src.swap_routes import (
    SwapConflictError,
    SwapRequestCreatePayload,
    SwapRequestResponse,
    SwapStatusUpdatePayload,
    _execute_list_swaps,
    _execute_mark_slot_called_out,
    _execute_mark_slot_open,
    _execute_swap_status_update,
    _execute_swap_submit,
    _execute_time_off_submit,
    _normalize_shift_preserving_seat,
)
from src.ui.individual_schedule import _render_driver_pin_gate

logger = logging.getLogger(__name__)

PACIFIC_TZ = ZoneInfo("America/Los_Angeles")
ALLOWED_EXTERNAL_URL_SCHEMES: frozenset[str] = frozenset({"http", "https", "mailto"})
SWAP_SUBMIT_RATE_LIMIT_KEY: str = "_swap_submit_timestamps"
MAX_SWAP_SUBMISSIONS_PER_WINDOW: int = 5
SWAP_SUBMISSION_WINDOW_SECONDS: float = 60.0
_MGR_SWAP_PORTAL_FLASH_SUCCESS_KEY: str = "mgr_swap_portal_flash_success"
_MGR_SWAP_PORTAL_FLASH_WARNING_KEY: str = "mgr_swap_portal_flash_warning"


def _is_safe_external_url(raw_url: str | None) -> bool:
    """Allows only safe `http`, `https`, or `mailto` URLs in rendered markdown links."""
    if not raw_url or not isinstance(raw_url, str):
        return False
    cleaned = raw_url.strip()
    if not cleaned or any(ch in cleaned for ch in ("\r", "\n", "\x00")):
        return False
    try:
        parsed = urlparse(cleaned)
    except ValueError:
        return False
    scheme = (parsed.scheme or "").lower()
    if scheme not in ALLOWED_EXTERNAL_URL_SCHEMES:
        return False
    if scheme in ("http", "https"):
        return bool(parsed.netloc)
    return bool(parsed.path)


def _resolve_slot_iso_date(
    slot: Mapping[str, Any] | None,
    fallback_res: ScheduleResult,
) -> str | None:
    """Resolves a slot's `YYYY-MM-DD` calendar ISO date from `iso_date` or `day_labels`."""
    if not slot:
        return None
    raw_iso = str(slot.get("iso_date") or "").strip()
    if len(raw_iso) >= 10:
        return raw_iso[:10]
    raw_day = slot.get("day_idx")
    if raw_day is None:
        return None
    try:
        day_idx = int(raw_day)
    except (TypeError, ValueError):
        return None
    blk_res = slot.get("block_res")
    res_src = blk_res if isinstance(blk_res, ScheduleResult) else fallback_res
    for d_idx, _, _, d_iso in res_src.cycle_dates.day_labels:
        if int(d_idx) == day_idx and d_iso:
            return str(d_iso)[:10]
    return None


def _slots_represent_same_slot(
    slot_a: Mapping[str, Any],
    slot_b: Mapping[str, Any],
    fallback_res: ScheduleResult,
) -> bool:
    """Returns True when two UI slot dicts point to the exact same calendar date, vehicle, and seat."""
    iso_a = _resolve_slot_iso_date(slot_a, fallback_res)
    iso_b = _resolve_slot_iso_date(slot_b, fallback_res)
    if iso_a and iso_b:
        if iso_a != iso_b:
            return False
    else:
        if str(slot_a.get("week_of") or "") != str(slot_b.get("week_of") or ""):
            return False
        if slot_a.get("day_idx") != slot_b.get("day_idx"):
            return False

    veh_a = str(slot_a.get("vehicle") or "").strip()
    veh_b = str(slot_b.get("vehicle") or "").strip()
    if not veh_a or veh_a != veh_b:
        return False

    skey_a = str(slot_a.get("shift_key") or "").strip().lower()
    skey_b = str(slot_b.get("shift_key") or "").strip().lower()
    if skey_a and skey_b:
        return skey_a == skey_b
    return (
        str(slot_a.get("shift") or "").strip().lower()
        == str(slot_b.get("shift") or "").strip().lower()
    )


def _find_driver_worked_entry_on_iso_date(
    driver_name: str,
    target_iso: str | None,
    blocks_to_check: list[tuple[str, str, ScheduleResult, bool]],
    *,
    exclude_block_day: tuple[str, int] | None = None,
) -> tuple[str, str, str] | None:
    """
    Returns `(shift, vehicle, block_window_summary)` if `driver_name` has a worked shift on
    `target_iso` in any block in `blocks_to_check` (optionally excluding `exclude_block_day`).
    """
    if not target_iso:
        return None
    norm_drv = normalize_driver_name(driver_name).strip().lower()
    if not norm_drv:
        return None
    for _b_id, _b_lbl, b_res, _is_prim in blocks_to_check:
        b_wk_iso = b_res.cycle_dates.week1_start.isoformat()
        for d_idx, _wk, _dlbl, d_iso in b_res.cycle_dates.day_labels:
            if str(d_iso)[:10] != target_iso:
                continue
            if (
                exclude_block_day is not None
                and (b_wk_iso, int(d_idx)) == exclude_block_day
            ):
                continue
            entry = b_res.driver_lookup.get((driver_name, d_idx), ("OFF", "—"))
            if not is_worked_driver_lookup_entry(entry):
                for (k_drv, k_day), k_val in b_res.driver_lookup.items():
                    if (
                        int(k_day) == int(d_idx)
                        and normalize_driver_name(k_drv).strip().lower() == norm_drv
                        and is_worked_driver_lookup_entry(k_val)
                    ):
                        entry = k_val
                        break
            if is_worked_driver_lookup_entry(entry):
                return (str(entry[0]), str(entry[1]), b_res.cycle_dates.window_summary)
    return None


def _detect_same_day_swap_conflicts(
    *,
    open_mode: str,
    selected_d1: str,
    effective_partner: str,
    chosen_d1_slot: dict[str, Any] | None,
    chosen_d2_slot: dict[str, Any] | None,
    active_block_res: ScheduleResult,
    blocks_list: list[tuple[str, str, ScheduleResult, bool]] | None = None,
) -> list[str]:
    """
    Returns blocking same-slot and same-day/cross-block double-booking conflict messages for
    the selected Swap Portal request (pickup, 1-way giveaway, or 2-way swap / move-into-open-slot).
    Same-day move-into-open-slot or same-day 2-way trade on distinct slots (`d1_iso == d2_iso`)
    is valid unless the driver also works on that ISO date in another overlapping block.
    """
    blocks_to_check: list[tuple[str, str, ScheduleResult, bool]] = (
        blocks_list
        if blocks_list
        else [
            (
                active_block_res.cycle_dates.week1_start.isoformat(),
                active_block_res.cycle_dates.window_summary,
                active_block_res,
                True,
            )
        ]
    )
    conflicts: list[str] = []
    if open_mode == "pickup" and chosen_d2_slot is not None:
        d2_iso = _resolve_slot_iso_date(chosen_d2_slot, active_block_res)
        hit = _find_driver_worked_entry_on_iso_date(
            selected_d1, d2_iso, blocks_to_check
        )
        if hit is not None:
            existing_shf, existing_veh, hit_win = hit
            iso_note = f" ({d2_iso}, {hit_win})" if d2_iso else ""
            conflicts.append(
                f"🚫 **Same-Day Conflict:** {selected_d1} is already scheduled on "
                f"**{chosen_d2_slot['day_str']}**{iso_note} ({existing_shf}, Van {existing_veh}). "
                "Drivers cannot work two shifts on the same day. To switch into this open slot "
                'instead of your current shift, select **"🔄 Move One of My Shifts Into Open Slot"** above.'
            )
    elif open_mode == "giveaway" and chosen_d1_slot is not None:
        d1_iso = _resolve_slot_iso_date(chosen_d1_slot, active_block_res)
        hit = _find_driver_worked_entry_on_iso_date(
            effective_partner, d1_iso, blocks_to_check
        )
        if hit is not None:
            shf_w, veh_w, hit_win = hit
            iso_note = f" ({d1_iso}, {hit_win})" if d1_iso else ""
            conflicts.append(
                f"🚫 **Same-Day Conflict:** {effective_partner} is already scheduled on "
                f"**{chosen_d1_slot['day_str']}**{iso_note} ({shf_w}, Van {veh_w}). "
                "A driver cannot take over a second shift on a day they are already working."
            )
    elif (
        open_mode == "swap"
        and chosen_d1_slot is not None
        and chosen_d2_slot is not None
    ):
        if _slots_represent_same_slot(chosen_d1_slot, chosen_d2_slot, active_block_res):
            conflicts.append(
                f"🚫 **Same-Slot Conflict:** Cannot trade the exact same shift slot "
                f"({chosen_d1_slot['day_str']}, {chosen_d1_slot['shift']}, Van {chosen_d1_slot['vehicle']}) with itself."
            )
            return conflicts

        d1_day = int(chosen_d1_slot["day_idx"])
        d2_day = int(chosen_d2_slot["day_idx"])
        d1_iso = _resolve_slot_iso_date(chosen_d1_slot, active_block_res)
        d2_iso = _resolve_slot_iso_date(chosen_d2_slot, active_block_res)
        d1_blk_iso = str(
            chosen_d1_slot.get("week_of")
            or active_block_res.cycle_dates.week1_start.isoformat()
        )
        d2_blk_iso = str(
            chosen_d2_slot.get("week_of")
            or active_block_res.cycle_dates.week1_start.isoformat()
        )
        same_calendar_day = (
            d1_iso == d2_iso if (d1_iso and d2_iso) else d1_day == d2_day
        )

        hit_d1 = _find_driver_worked_entry_on_iso_date(
            selected_d1,
            d2_iso,
            blocks_to_check,
            exclude_block_day=(d1_blk_iso, d1_day) if same_calendar_day else None,
        )
        if hit_d1 is not None:
            shf1, veh1, win1 = hit_d1
            iso_note = f" ({d2_iso}, {win1})" if d2_iso else ""
            conflicts.append(
                f"🚫 **Same-Day Conflict:** {selected_d1} is already working on "
                f"**{chosen_d2_slot['day_str']}**{iso_note} ({shf1}, Van {veh1}). "
                "Drivers cannot be double-booked on the same day."
            )
        if effective_partner != OPEN_SHIFTS_KEY:
            hit_d2 = _find_driver_worked_entry_on_iso_date(
                effective_partner,
                d1_iso,
                blocks_to_check,
                exclude_block_day=(d2_blk_iso, d2_day) if same_calendar_day else None,
            )
            if hit_d2 is not None:
                shf2, veh2, win2 = hit_d2
                iso_note = f" ({d1_iso}, {win2})" if d1_iso else ""
                conflicts.append(
                    f"🚫 **Same-Day Conflict:** {effective_partner} is already working on "
                    f"**{chosen_d1_slot['day_str']}**{iso_note} ({shf2}, Van {veh2}). "
                    "Drivers cannot be double-booked on the same day."
                )
    return conflicts


def _resolve_driver_profile_for_block(
    driver_name: str,
    target_res: ScheduleResult,
    session_drivers: list[DriverProfile] | None = None,
) -> DriverProfile | None:
    """Resolves a driver's profile combining active roster window/weekdays with block PTO days."""
    norm = normalize_driver_name(driver_name).strip().lower()
    if not norm:
        return None
    blk_prof = next(
        (
            d
            for d in target_res.driver_profiles
            if normalize_driver_name(d.name).strip().lower() == norm
        ),
        None,
    )
    sess_list = (
        session_drivers
        if session_drivers is not None
        else list(st.session_state.get("drivers") or [])
    )
    sess_prof = next(
        (d for d in sess_list if normalize_driver_name(d.name).strip().lower() == norm),
        None,
    )
    if sess_prof is not None and blk_prof is not None:
        merged_unavail = sorted(
            {int(x) for x in sess_prof.unavailable_days}
            | {int(x) for x in blk_prof.unavailable_days}
        )
        return DriverProfile(
            name=sess_prof.name,
            shift_type=sess_prof.shift_type,
            status=sess_prof.status,
            avail_days_per_wk=sess_prof.avail_days_per_wk,
            min_wkly=sess_prof.min_wkly,
            max_wkly=sess_prof.max_wkly,
            target_2wk=sess_prof.target_2wk,
            target_w1=sess_prof.target_w1,
            target_w2=sess_prof.target_w2,
            preferred_vehicles=list(sess_prof.preferred_vehicles),
            available_weekdays=list(sess_prof.available_weekdays),
            unavailable_days=merged_unavail,
            two_person_qualified=sess_prof.two_person_qualified,
            is_fill_in=sess_prof.is_fill_in,
        )
    return sess_prof or blk_prof


def _can_view_driver_availability(
    driver_name: str,
    auth_context: AuthContext,
) -> bool:
    """Enforces `D-003`: only Managers or the PIN-verified driver may see private PTO/availability."""
    if auth_context.is_manager:
        return True
    if not auth_context.driver_pin_verified or not auth_context.driver_name:
        return False
    return (
        normalize_driver_name(driver_name).strip().lower()
        == normalize_driver_name(auth_context.driver_name).strip().lower()
    )


def _collect_slot_shift_window_and_availability_warnings(
    driver_name: str,
    slot_day_idx: int,
    slot_raw_shift: str,
    target_res: ScheduleResult,
    *,
    include_availability: bool,
    session_drivers: list[DriverProfile] | None = None,
) -> list[str]:
    """
    Collects non-blocking Shift Window Mismatch and (when authorized) Availability / PTO
    warnings matching `src/board_actions.py` parity.
    """
    d_prof = _resolve_driver_profile_for_block(
        driver_name, target_res, session_drivers=session_drivers
    )
    if d_prof is None:
        return []
    norm_drv = normalize_driver_name(d_prof.name)
    base_shift = normalize_raw_shift(slot_raw_shift)
    day_label = next(
        (
            lbl
            for d_i, _wk, lbl, _iso in target_res.cycle_dates.day_labels
            if int(d_i) == int(slot_day_idx)
        ),
        f"Day {slot_day_idx}",
    )
    warnings: list[str] = []
    if d_prof.shift_type != base_shift:
        warnings.append(
            f"Shift Window: {norm_drv} is a {d_prof.shift_type} driver taking a {base_shift} shift."
        )
    if include_availability:
        wkday = calendar_weekday_idx(target_res.cycle_dates.week1_start, slot_day_idx)
        if int(slot_day_idx) in {int(x) for x in d_prof.unavailable_days}:
            warnings.append(
                f"PTO / Unavailable: {norm_drv} has {day_label} marked off."
            )
        elif wkday not in {int(x) for x in d_prof.available_weekdays}:
            warnings.append(
                f"Availability: {norm_drv} is normally unavailable on {day_label}."
            )
    return warnings


def _resolve_req_day_idx(
    raw_idx: int | None,
    day_text: str | None,
    target_res: ScheduleResult,
) -> int | None:
    """Resolves a 0-based `day_idx` from structured index or fallback human-readable day text."""
    if raw_idx is not None:
        return int(raw_idx)
    if not day_text:
        return None
    raw_clean = str(day_text).strip().lower()
    for d_idx, _wk, d_lbl, iso_dt in target_res.cycle_dates.day_labels:
        if iso_dt and iso_dt.lower() in raw_clean:
            return int(d_idx)
        if d_lbl and d_lbl.lower() in raw_clean:
            return int(d_idx)
    return None


def _collect_request_window_and_availability_warnings(
    req: SwapRequestResponse,
    blocks_list: list[tuple[str, str, ScheduleResult, bool]],
    *,
    session_drivers: list[DriverProfile] | None = None,
) -> list[str]:
    """Manager-only helper summarizing Shift Window & Availability/PTO warnings on a queued request."""
    if _is_time_off_request(req):
        return []
    target_res = _resolve_target_block_for_request(req.weekOf, blocks_list)
    if target_res is None:
        return []

    warnings: list[str] = []
    if _is_shift_giveaway_request(req):
        d1_idx = _resolve_req_day_idx(req.driver1DayIdx, req.driver1Day, target_res)
        if d1_idx is not None:
            warnings.extend(
                _collect_slot_shift_window_and_availability_warnings(
                    req.driver2,
                    d1_idx,
                    req.driver1Shift,
                    target_res,
                    include_availability=True,
                    session_drivers=session_drivers,
                )
            )
        return warnings

    d2_idx = _resolve_req_day_idx(req.driver2DayIdx, req.driver2Day, target_res)
    if d2_idx is not None:
        warnings.extend(
            _collect_slot_shift_window_and_availability_warnings(
                req.driver1,
                d2_idx,
                req.driver2Shift,
                target_res,
                include_availability=True,
                session_drivers=session_drivers,
            )
        )
    if (
        req.openShiftRequestMode != "pickup"
        and req.driver2
        and not is_open_shift_entity(req.driver2)
    ):
        d1_idx = _resolve_req_day_idx(req.driver1DayIdx, req.driver1Day, target_res)
        if d1_idx is not None:
            warnings.extend(
                _collect_slot_shift_window_and_availability_warnings(
                    req.driver2,
                    d1_idx,
                    req.driver1Shift,
                    target_res,
                    include_availability=True,
                    session_drivers=session_drivers,
                )
            )
    return warnings


def _grid_slot_occupant(
    res: ScheduleResult,
    day_idx: int,
    vehicle_id: str,
    shift_label: str,
) -> str:
    """Reads the current live occupant of `(day_idx, vehicle_id, shift)` from `res.grid_lookup`."""
    base_shf, seat_num = _parse_shift_and_seat(shift_label)
    s_key = _shift_key_for_seat(base_shf, seat_num)
    if (day_idx, vehicle_id, s_key) in res.grid_lookup:
        return str(res.grid_lookup[(day_idx, vehicle_id, s_key)]).strip()
    if seat_num == 1 and (day_idx, vehicle_id, base_shf) in res.grid_lookup:
        return str(res.grid_lookup[(day_idx, vehicle_id, base_shf)]).strip()
    return "OPEN (Unfilled)"


def _swap_request_fingerprint(
    req: SwapRequestResponse,
    target_res: ScheduleResult | None,
) -> tuple[Any, ...]:
    """Builds a canonical fingerprint to detect duplicate Swap / PTO requests."""
    kind = (
        "time_off"
        if _is_time_off_request(req)
        else (
            "giveaway"
            if _is_shift_giveaway_request(req)
            else ("pickup" if req.openShiftRequestMode == "pickup" else "swap")
        )
    )
    d1_norm = normalize_driver_name(req.driver1).strip().lower()
    d2_norm = (
        OPEN_SHIFTS_KEY
        if is_open_shift_entity(req.driver2)
        else normalize_driver_name(req.driver2).strip().lower()
    )
    if kind == "time_off":
        pto_days, _ = _extract_pto_days_and_slots(req)
        return (req.weekOf.strip(), kind, d1_norm, tuple(pto_days))
    d1_idx = (
        _resolve_req_day_idx(req.driver1DayIdx, req.driver1Day, target_res)
        if target_res is not None
        else req.driver1DayIdx
    )
    d2_idx = (
        _resolve_req_day_idx(req.driver2DayIdx, req.driver2Day, target_res)
        if target_res is not None
        else req.driver2DayIdx
    )
    return (
        req.weekOf.strip(),
        kind,
        d1_norm,
        d2_norm,
        d1_idx,
        str(req.driver1Vehicle or "").strip(),
        _normalize_shift_preserving_seat(req.driver1Shift) if req.driver1Shift else "",
        d2_idx,
        str(req.driver2Vehicle or "").strip(),
        _normalize_shift_preserving_seat(req.driver2Shift) if req.driver2Shift else "",
    )


def _collect_adjacent_archive_blocks_for_streak(
    target_res: ScheduleResult,
    blocks_list: list[tuple[str, str, ScheduleResult, bool]],
    archive_snapshots_map: Mapping[str, Any] | None,
) -> list[tuple[str, str, ScheduleResult, bool]]:
    """Deserializes archived cycle snapshots overlapping `target_res`'s +/-6d streak boundary."""
    if not isinstance(archive_snapshots_map, Mapping) or not archive_snapshots_map:
        return []
    nested = archive_snapshots_map.get("snapshots")
    entries: Mapping[str, Any] = (
        nested if isinstance(nested, Mapping) else archive_snapshots_map
    )
    live_ids = {b[0] for b in blocks_list}
    win_start = target_res.cycle_dates.week1_start - timedelta(
        days=MAX_CONSECUTIVE_DAYS_LIMIT
    )
    win_end = target_res.cycle_dates.week1_start + timedelta(
        days=int(target_res.cycle_dates.cycle_length_days) + MAX_CONSECUTIVE_DAYS_LIMIT
    )
    out: list[tuple[str, str, ScheduleResult, bool]] = []
    seen_ids: set[str] = set()
    for snap in entries.values():
        if isinstance(snap, ScheduleResult):
            snap_start = snap.cycle_dates.week1_start
            snap_id = snap_start.isoformat()
            if snap_id in live_ids or snap_id in seen_ids:
                continue
            snap_end = snap_start + timedelta(
                days=max(0, int(snap.cycle_dates.cycle_length_days) - 1)
            )
            if snap_end < win_start or snap_start > win_end:
                continue
            seen_ids.add(snap_id)
            out.append((snap_id, f"Archive {snap_id}", snap, False))
            continue
        if not isinstance(snap, Mapping):
            continue
        cd_raw = snap.get("cycle_dates")
        if not isinstance(cd_raw, Mapping):
            continue
        raw_start = str(cd_raw.get("week1_start") or "").strip()[:10]
        try:
            snap_start = date.fromisoformat(raw_start)
        except ValueError:
            continue
        snap_id = snap_start.isoformat()
        if snap_id in live_ids or snap_id in seen_ids:
            continue
        try:
            snap_len = int(cd_raw.get("cycle_length_days", 14) or 14)
        except (ValueError, TypeError) as exc:
            logger.warning(
                "Skipping corrupt archive snapshot %s with invalid cycle_length_days: %s",
                snap_id,
                exc,
            )
            continue
        snap_end = snap_start + timedelta(days=max(0, snap_len - 1))
        if snap_end < win_start or snap_start > win_end:
            continue
        try:
            snap_res = _deserialize_schedule_result(
                dict(snap), include_grid_former_drivers=True
            )
        except (ValueError, TypeError, KeyError) as exc:
            logger.warning(
                "Skipping corrupt archive snapshot %s during pickup streak check: %s",
                snap_id,
                exc,
            )
            continue
        seen_ids.add(snap_id)
        out.append((snap_id, f"Archive {snap_id}", snap_res, False))
    return out


def _evaluate_queue_request_eligibility(
    req: SwapRequestResponse,
    all_requests: list[SwapRequestResponse],
    blocks_list: list[tuple[str, str, ScheduleResult, bool]],
    *,
    hub_today: date,
    session_drivers: list[DriverProfile] | None = None,
    archive_snapshots_map: Mapping[str, Any] | None = None,
    driver_two_person_qualified: Mapping[str, bool] | None = None,
) -> tuple[bool, bool, str]:
    """
    Evaluates a queued request's live block presence, shift date freshness, duplicate status,
    live slot ownership, and (for Pending pickups) server-aligned safety gates (2-crew
    qualification, >6 consecutive working days, approved PTO/blackout, active vehicle/Seat-2,
    same-day conflict, and active driver status).
    Returns `(is_live_block, can_approve, status_summary)`.
    """
    target_res = _resolve_target_block_for_request(req.weekOf, blocks_list)
    if target_res is None:
        return (False, False, "📦 Archived / Not Live Block")

    is_primary_target = any(
        b_res is target_res and is_prim for _b_id, _b_lbl, b_res, is_prim in blocks_list
    )
    is_pickup = (req.requestKind == "pickup") or (req.openShiftRequestMode == "pickup")

    iso_by_day: dict[int, str] = {
        int(d_idx): str(iso_dt)[:10]
        for d_idx, _wk, _lbl, iso_dt in target_res.cycle_dates.day_labels
        if iso_dt
    }
    ref_day_indices: list[int] = []
    if _is_time_off_request(req):
        pto_days, vacated_map = _extract_pto_days_and_slots(req)
        ref_day_indices.extend(pto_days)
    elif _is_shift_giveaway_request(req):
        vacated_map = {}
        d1_idx = _resolve_req_day_idx(req.driver1DayIdx, req.driver1Day, target_res)
        if d1_idx is not None:
            ref_day_indices.append(d1_idx)
    elif is_pickup:
        vacated_map = {}
        d2_idx = _resolve_req_day_idx(req.driver2DayIdx, req.driver2Day, target_res)
        if d2_idx is not None:
            ref_day_indices.append(d2_idx)
    else:
        vacated_map = {}
        d1_idx = _resolve_req_day_idx(req.driver1DayIdx, req.driver1Day, target_res)
        d2_idx = _resolve_req_day_idx(req.driver2DayIdx, req.driver2Day, target_res)
        if d1_idx is not None:
            ref_day_indices.append(d1_idx)
        if d2_idx is not None:
            ref_day_indices.append(d2_idx)

    past_dates: list[str] = []
    for d_idx in sorted(set(ref_day_indices)):
        iso_s = iso_by_day.get(d_idx)
        if iso_s:
            try:
                if date.fromisoformat(iso_s) < hub_today:
                    past_dates.append(iso_s)
            except ValueError:
                continue

    if req.status != "Pending":
        if past_dates:
            return (True, False, f"📅 Past Date ({', '.join(past_dates)})")
        return (
            True,
            False,
            "✅ Applied on Live Block" if req.status == "Approved" else "— (Declined)",
        )

    issues: list[str] = []
    if past_dates:
        issues.append(f"📅 Past Date ({', '.join(past_dates)})")

    my_fp = _swap_request_fingerprint(req, target_res)
    stale_duplicate = False
    for other in all_requests:
        if other.id == req.id or other.status not in ("Approved", "Pending"):
            continue
        if _swap_request_fingerprint(other, target_res) != my_fp:
            continue
        if other.status == "Approved":
            issues.append(f"⚠️ Duplicate of Approved {other.id}")
            stale_duplicate = True
        elif (other.submittedAt or "", other.id) < (req.submittedAt or "", req.id):
            issues.append(f"⚠️ Duplicate of Pending {other.id}")
            stale_duplicate = True

    d1_norm = normalize_driver_name(req.driver1).strip().lower()
    d2_norm = normalize_driver_name(req.driver2).strip().lower()
    ownership_mismatch = False
    pickup_safety_blocked = False
    if _is_time_off_request(req):
        for v_day_idx, (v_shf, v_vid) in vacated_map.items():
            occ = _grid_slot_occupant(target_res, v_day_idx, v_vid, v_shf)
            if normalize_driver_name(occ).strip().lower() != d1_norm:
                ownership_mismatch = True
                break
    elif _is_shift_giveaway_request(req):
        d1_idx = _resolve_req_day_idx(req.driver1DayIdx, req.driver1Day, target_res)
        v1 = str(req.driver1Vehicle or "").strip()
        if d1_idx is not None and v1:
            occ = _grid_slot_occupant(target_res, d1_idx, v1, req.driver1Shift)
            if normalize_driver_name(occ).strip().lower() != d1_norm:
                ownership_mismatch = True
    elif is_pickup:
        d2_idx = _resolve_req_day_idx(req.driver2DayIdx, req.driver2Day, target_res)
        v2 = str(req.driver2Vehicle or "").strip()
        base_shf, seat_num = _parse_shift_and_seat(req.driver2Shift)
        s_key = _shift_key_for_seat(base_shf, seat_num)
        c_size = _get_vehicle_crew_size(v2, result=target_res) if v2 else 1
        seat2_key = f"{base_shf}{SEAT_2_SUFFIX}"
        has_seat2_in_grid = bool(
            d2_idx is not None
            and v2
            and (d2_idx, v2, seat2_key) in target_res.grid_lookup
        )
        if d2_idx is not None and v2:
            if target_res.fleet:
                matched_v = next(
                    (v for v in target_res.fleet if v.vehicle_id == v2), None
                )
                if matched_v is None or not matched_v.is_active_on_day(d2_idx):
                    ownership_mismatch = True
            if (
                seat_num == 2
                and c_size != 2
                and (d2_idx, v2, s_key) not in target_res.grid_lookup
            ):
                ownership_mismatch = True
            occ = _grid_slot_occupant(target_res, d2_idx, v2, req.driver2Shift)
            if not _is_open_or_unassigned_cell(occ):
                ownership_mismatch = True

        # Server-aligned safety gates for Pending pickups (`R-8` / Gap E);
        # normal weekday-off & shift-window warnings remain advisory and approvable.
        d2_iso = iso_by_day.get(d2_idx) if d2_idx is not None else None
        if (
            d2_iso
            and _find_driver_worked_entry_on_iso_date(req.driver1, d2_iso, blocks_list)
            is not None
        ):
            issues.append("🚫 Same-Day Shift Conflict")
            pickup_safety_blocked = True

        sess_list = (
            session_drivers
            if session_drivers is not None
            else list(st.session_state.get("drivers") or [])
        )
        sess_prof = next(
            (
                d
                for d in sess_list
                if normalize_driver_name(d.name).strip().lower() == d1_norm
            ),
            None,
        )
        blk_prof = next(
            (
                d
                for d in target_res.driver_profiles
                if normalize_driver_name(d.name).strip().lower() == d1_norm
            ),
            None,
        )

        # 2-crew qualification check (live `id=5` `driver_two_person_qualified` first, matching server)
        requires_two_person = bool(
            v2 and (c_size == 2 or has_seat2_in_grid or seat_num == 2)
        )
        if requires_two_person:
            eff_qual_map = (
                driver_two_person_qualified
                if driver_two_person_qualified is not None
                else st.session_state.get("driver_two_person_qualified")
            )
            is_qualified: bool | None = None
            if isinstance(eff_qual_map, Mapping) and eff_qual_map:
                for q_k, q_v in eff_qual_map.items():
                    if normalize_driver_name(str(q_k)).strip().lower() == d1_norm:
                        is_qualified = bool(q_v)
                        break
            if is_qualified is None:
                if is_primary_target and sess_prof is not None:
                    is_qualified = bool(sess_prof.two_person_qualified)
                elif blk_prof is not None:
                    is_qualified = bool(blk_prof.two_person_qualified)
                elif sess_prof is not None:
                    is_qualified = bool(sess_prof.two_person_qualified)
            if not bool(is_qualified):
                issues.append(
                    f"🚫 Qualification Alert: {req.driver1} is not flagged as 2-Person Qualified for Van {v2}"
                )
                pickup_safety_blocked = True

        # >6 consecutive working days check (server parity: live blocks + adjacent archives,
        # handles `driver2DayIdx=None`, blocks iff `d2_iso` lies inside an over-limit streak)
        if d2_idx is not None and d2_iso:
            eff_archive_map = (
                archive_snapshots_map
                if archive_snapshots_map is not None
                else st.session_state.get("archive_snapshots_map")
            )
            streak_blocks = list(blocks_list) + (
                _collect_adjacent_archive_blocks_for_streak(
                    target_res, blocks_list, eff_archive_map
                )
                if isinstance(eff_archive_map, Mapping)
                else []
            )
            _max_s, over_streaks = _evaluate_driver_consecutive_streak(
                req.driver1,
                streak_blocks,
                target_block_week_of=target_res.cycle_dates.week1_start.isoformat(),
                extra_work_days_in_target=[int(d2_idx)],
            )
            for streak_start_iso, streak_end_iso in over_streaks:
                if streak_start_iso <= d2_iso <= streak_end_iso:
                    streak_days = (
                        date.fromisoformat(streak_end_iso)
                        - date.fromisoformat(streak_start_iso)
                    ).days + 1
                    issues.append(
                        f"🚨 >6 Consecutive Days ({req.driver1}: {streak_days}d streak "
                        f"{streak_start_iso} to {streak_end_iso})"
                    )
                    pickup_safety_blocked = True
                    break

        active_check_prof = sess_prof if (is_primary_target and sess_prof) else blk_prof
        if (
            active_check_prof is not None
            and str(active_check_prof.status or "").strip().lower() != "active"
        ):
            issues.append(f"🚫 Inactive Driver ({active_check_prof.status})")
            pickup_safety_blocked = True

        if d2_idx is not None and d2_iso:
            blackout_isos: set[str] = set()
            for other in all_requests:
                if other.status != "Approved" or not _is_time_off_request(other):
                    continue
                o_drv = (
                    other.driver2
                    if _is_time_off_request(other.driver1)
                    else other.driver1
                )
                if normalize_driver_name(o_drv).strip().lower() != d1_norm:
                    continue
                o_days, _ = _extract_pto_days_and_slots(other)
                if not o_days and other.driver1DayIdx is not None:
                    o_days = [int(other.driver1DayIdx)]
                o_wk_start: date | None
                try:
                    o_wk_start = date.fromisoformat(
                        str(other.weekOf or "").strip()[:10]
                    )
                except ValueError:
                    o_wk_start = None
                for o_day in o_days:
                    if o_wk_start is not None:
                        blackout_isos.add(
                            (o_wk_start + timedelta(days=int(o_day))).isoformat()
                        )
                    elif (
                        str(other.weekOf or "").strip() == str(req.weekOf or "").strip()
                    ):
                        o_iso = iso_by_day.get(int(o_day))
                        if o_iso:
                            blackout_isos.add(o_iso)

            for _b_id, _b_lbl, b_res, is_prim in blocks_list:
                b_iso_by_day = {
                    int(d_i): str(d_iso)[:10]
                    for d_i, _wk, _lbl, d_iso in b_res.cycle_dates.day_labels
                    if d_iso
                }
                b_prof = next(
                    (
                        d
                        for d in b_res.driver_profiles
                        if normalize_driver_name(d.name).strip().lower() == d1_norm
                    ),
                    None,
                )
                if b_prof is not None:
                    for u_day in b_prof.unavailable_days:
                        u_iso = b_iso_by_day.get(int(u_day))
                        if u_iso:
                            blackout_isos.add(u_iso)
                if is_prim and sess_prof is not None:
                    for u_day in sess_prof.unavailable_days:
                        u_iso = b_iso_by_day.get(int(u_day))
                        if u_iso:
                            blackout_isos.add(u_iso)

            if d2_iso in blackout_isos:
                issues.append("🚫 Approved PTO / Blackout Day")
                pickup_safety_blocked = True
    else:
        d1_idx = _resolve_req_day_idx(req.driver1DayIdx, req.driver1Day, target_res)
        d2_idx = _resolve_req_day_idx(req.driver2DayIdx, req.driver2Day, target_res)
        v1 = str(req.driver1Vehicle or "").strip()
        v2 = str(req.driver2Vehicle or "").strip()
        if d1_idx is not None and v1:
            occ1 = _grid_slot_occupant(target_res, d1_idx, v1, req.driver1Shift)
            if normalize_driver_name(occ1).strip().lower() != d1_norm:
                ownership_mismatch = True
        if d2_idx is not None and v2:
            occ2 = _grid_slot_occupant(target_res, d2_idx, v2, req.driver2Shift)
            if is_open_shift_entity(req.driver2):
                if not _is_open_or_unassigned_cell(occ2):
                    ownership_mismatch = True
            elif normalize_driver_name(occ2).strip().lower() != d2_norm:
                ownership_mismatch = True

    if ownership_mismatch:
        issues.append("⚠️ Slot Ownership Changed / No Longer Live")

    can_approve = not (
        past_dates or stale_duplicate or ownership_mismatch or pickup_safety_blocked
    )
    summary = " • ".join(issues) if issues else "✅ Live & Eligible"
    return (True, can_approve, summary)


def _can_submit_for_driver(
    driver_name: str,
    auth_context: AuthContext | None = None,
) -> bool:
    """Returns True when caller is a Dispatch Manager or holds a verified PIN for `driver_name`."""
    ctx = auth_context if auth_context is not None else get_current_auth_context()
    if ctx.is_manager:
        return True
    if not ctx.driver_pin_verified or not ctx.driver_name:
        return False
    target = normalize_driver_name(str(driver_name or "")).strip().lower()
    caller = normalize_driver_name(str(ctx.driver_name)).strip().lower()
    return bool(target) and target == caller


def _redact_swap_notes_for_viewer(
    req: SwapRequestResponse,
    auth_context: AuthContext | None = None,
) -> str:
    """
    Hides other drivers' free-text PTO/swap notes in Driver View (`D-003`).
    Dispatch Managers see all notes; PIN-verified drivers see only their own requests' notes.
    """
    ctx = auth_context if auth_context is not None else get_current_auth_context()
    if ctx.is_manager:
        return req.notes or ""
    if ctx.driver_pin_verified and ctx.driver_name:
        caller = normalize_driver_name(str(ctx.driver_name)).strip().lower()
        owner = normalize_driver_name(str(req.driver1 or "")).strip().lower()
        if caller and caller == owner:
            return req.notes or ""
    return ""


def _check_swap_submission_rate_limit(
    *,
    now: float | None = None,
    max_submissions: int = MAX_SWAP_SUBMISSIONS_PER_WINDOW,
    window_seconds: float = SWAP_SUBMISSION_WINDOW_SECONDS,
) -> tuple[bool, str]:
    """Enforces a per-session submission rate limit for driver swap/PTO requests."""
    current = time.monotonic() if now is None else float(now)
    raw = st.session_state.get(SWAP_SUBMIT_RATE_LIMIT_KEY, [])
    recent = [
        float(ts)
        for ts in (raw if isinstance(raw, list) else [])
        if current - float(ts) < window_seconds
    ]
    st.session_state[SWAP_SUBMIT_RATE_LIMIT_KEY] = recent
    if len(recent) >= max_submissions:
        return (
            False,
            (
                f"Submission rate limit reached ({max_submissions} requests per {int(window_seconds)}s). "
                "Please wait a moment before submitting another request."
            ),
        )
    return (True, "")


def _record_swap_submission(*, now: float | None = None) -> None:
    """Records a successful swap/PTO submission timestamp for per-session throttling."""
    current = time.monotonic() if now is None else float(now)
    raw = st.session_state.get(SWAP_SUBMIT_RATE_LIMIT_KEY, [])
    recent = [
        float(ts)
        for ts in (raw if isinstance(raw, list) else [])
        if current - float(ts) < SWAP_SUBMISSION_WINDOW_SECONDS
    ]
    recent.append(current)
    st.session_state[SWAP_SUBMIT_RATE_LIMIT_KEY] = recent


def _sync_session_schedule_from_db(
    *,
    auth_context: AuthContext | None = None,
) -> list[tuple[str, str, ScheduleResult, bool]]:
    """
    Reloads `st.session_state.schedule_result` and `st.session_state.stacked_blocks_raw`
    directly from PostgreSQL without writing stale in-memory state back to the DB,
    and clears any memoized Streamlit data caches so the 7-Vehicle Master Schedule tab
    immediately reflects approved swaps, pickups, call-outs, and PTO requests.
    """
    _refresh_session_cache_from_db(auth_context=auth_context)
    try:
        st.cache_data.clear()
    except (AttributeError, RuntimeError) as exc:
        logger.debug("Skipped Streamlit cache clear during swap sync: %s", exc)
    updated_blocks = _get_published_schedule_blocks()
    if updated_blocks:
        primary_blk = next((b for b in updated_blocks if b[3]), updated_blocks[0])
        st.session_state.schedule_result = primary_blk[2]
    return updated_blocks


def _snapshot_email_runtime_context() -> dict[str, Any]:
    """Snapshots email/SMTP session state on the Streamlit script thread for thread-safe helpers."""
    raw_custom = st.session_state.get("custom_driver_emails")
    custom_emails = dict(raw_custom) if isinstance(raw_custom, Mapping) else {}
    raw_smtp = st.session_state.get("persisted_smtp_config")
    persisted_smtp = dict(raw_smtp) if isinstance(raw_smtp, Mapping) else {}
    raw_pw = (
        st.session_state.get("smtp_password")
        or st.session_state.get("SMTP_PASSWORD")
        or st.session_state.get("ephemeral_smtp_password")
        or ""
    )
    ephemeral_pw = str(raw_pw).strip()
    return {
        "custom_driver_emails": custom_emails,
        "persisted_smtp_config": persisted_smtp,
        "ephemeral_smtp_password": ephemeral_pw,
    }


def _format_co_driver_label(
    raw_partner: str,
    *,
    mask_callout_names: bool = True,
    verified_driver_name: str | None = None,
) -> str:
    """Formats a 2-crew partner cell while masking called-out driver names for non-Managers."""
    if _is_open_or_unassigned_cell(raw_partner):
        return "★ OPEN SEAT"
    if _is_called_out_cell(raw_partner):
        if not mask_callout_names:
            return raw_partner
        co_drv = _extract_called_out_driver(raw_partner).strip()
        if (
            verified_driver_name
            and co_drv
            and co_drv.lower()
            == normalize_driver_name(verified_driver_name).strip().lower()
        ):
            return raw_partner
        return "🚨 CALLED OUT"
    return raw_partner


def _get_entity_scheduled_slots(
    result: ScheduleResult,
    entity_name: str,
    *,
    mask_callout_names: bool = True,
    verified_driver_name: str | None = None,
) -> list[dict[str, Any]]:
    """
    Returns all scheduled slots (or available OPEN slots when `entity_name == 'OPEN SHIFTS'`)
    across the 14-day cycle from `result.grid_lookup`, including individual seats (`Seat 1`, `Seat 2`)
    and co-driver labels on 2-person crew vehicles (masking called-out partner names by default).
    """
    slots: list[dict[str, Any]] = []
    is_open_target = entity_name.strip().upper() == OPEN_SHIFTS_KEY
    for day_idx, week_num, day_label, iso_date in result.cycle_dates.day_labels:
        for shift in ("Morning", "Afternoon"):
            for v_spec in result.fleet:
                if not v_spec.is_active_on_day(day_idx):
                    continue
                v_id = v_spec.vehicle_id
                c_size = _get_vehicle_crew_size(v_spec, result=result)
                seat_defs = (
                    [(1, shift), (2, f"{shift}{SEAT_2_SUFFIX}")]
                    if c_size == 2
                    else [(1, shift)]
                )

                for seat_num, s_key in seat_defs:
                    occ = str(
                        result.grid_lookup.get(
                            (day_idx, v_id, s_key), "OPEN (Unfilled)"
                        )
                    ).strip()
                    if occ == "GROUNDED":
                        continue
                    occ_is_open = _is_open_or_unassigned_cell(occ)

                    other_seat_key = (
                        f"{shift}{SEAT_2_SUFFIX}" if seat_num == 1 else shift
                    )
                    other_raw = (
                        str(
                            result.grid_lookup.get(
                                (day_idx, v_id, other_seat_key), OPEN_SHIFT_LABEL
                            )
                        ).strip()
                        if c_size == 2
                        else ""
                    )
                    partner_disp = (
                        _format_co_driver_label(
                            other_raw,
                            mask_callout_names=mask_callout_names,
                            verified_driver_name=verified_driver_name,
                        )
                        if c_size == 2
                        else None
                    )
                    shift_label = (
                        f"{shift} Shift (Seat {seat_num})"
                        if c_size == 2
                        else f"{shift} Shift"
                    )

                    if is_open_target and occ_is_open:
                        van_disp = (
                            f"👥 OPEN Van {v_id} (2-Crew • Partner: {partner_disp})"
                            if c_size == 2
                            else f"OPEN Van {v_id}"
                        )
                        slots.append(
                            {
                                "day_idx": day_idx,
                                "week_num": week_num,
                                "day_str": f"{day_label} (W{week_num})",
                                "iso_date": iso_date,
                                "shift": shift_label,
                                "raw_shift": shift,
                                "shift_key": s_key,
                                "seat_idx": seat_num,
                                "crew_size": c_size,
                                "co_driver": partner_disp,
                                "vehicle": v_id,
                                "display": f"{day_label} (W{week_num}, {iso_date}) • {shift_label} • {van_disp}",
                            }
                        )
                    elif (
                        (not is_open_target)
                        and (not occ_is_open)
                        and occ.lower() == entity_name.strip().lower()
                    ):
                        van_disp = (
                            f"👥 Van {v_id} (2-Crew • Partner: {partner_disp})"
                            if c_size == 2
                            else f"Van {v_id}"
                        )
                        slots.append(
                            {
                                "day_idx": day_idx,
                                "week_num": week_num,
                                "day_str": f"{day_label} (W{week_num})",
                                "iso_date": iso_date,
                                "shift": shift_label,
                                "raw_shift": shift,
                                "shift_key": s_key,
                                "seat_idx": seat_num,
                                "crew_size": c_size,
                                "co_driver": partner_disp,
                                "vehicle": v_id,
                                "display": f"{day_label} (W{week_num}, {iso_date}) • {shift_label} • {van_disp}",
                            }
                        )
    return slots


def _style_swap_queue_dataframe(df: pd.DataFrame) -> Styler:
    """Applies status color pills to Pending, Approved, and Declined swap requests."""

    def _style_status(val: object) -> str:
        s = str(val)
        if "Approved" in s:
            return "background-color: rgba(16, 185, 129, 0.22); color: #6ee7b7; font-weight: 800;"
        if "Declined" in s:
            return "background-color: rgba(244, 63, 94, 0.22); color: #fda4af; font-weight: 800;"
        return "background-color: rgba(245, 158, 11, 0.22); color: #fcd34d; font-weight: 800;"

    def _style_consec(val: object) -> str:
        s = str(val)
        if "🚨" in s or "🚫" in s or "Slot Ownership" in s or "Past Date" in s:
            return "background-color: rgba(244, 63, 94, 0.25); color: #fda4af; font-weight: 800;"
        if (
            "⚠️" in s
            or "Shift Window" in s
            or "Availability" in s
            or "PTO" in s
            or "Duplicate" in s
        ):
            return "background-color: rgba(245, 158, 11, 0.22); color: #fcd34d; font-weight: 700;"
        if "Archived" in s or "Not Live" in s or "📦" in s:
            return "color: #94a3b8; font-weight: 600;"
        return "color: #6ee7b7; font-weight: 600;"

    styler = df.style
    if "Status" in df.columns:
        styler = styler.map(_style_status, subset=["Status"])
    if "Consecutive Days Check" in df.columns:
        styler = styler.map(_style_consec, subset=["Consecutive Days Check"])
    if "2-Person Qualification Check" in df.columns:
        styler = styler.map(_style_consec, subset=["2-Person Qualification Check"])
    if "Shift Window & Availability" in df.columns:
        styler = styler.map(_style_consec, subset=["Shift Window & Availability"])
    if "Live Eligibility / Staleness" in df.columns:
        styler = styler.map(_style_consec, subset=["Live Eligibility / Staleness"])
    return styler


def _render_ai_swap_assistant_box(
    *,
    selected_d1: str,
    teammate_names: list[str],
    scoped_blocks_with_idx: list[tuple[int, str, str, ScheduleResult, bool]],
    blocks_list: list[tuple[str, str, ScheduleResult, bool]],
    open_slots_all: list[dict[str, Any]],
    auth_context: AuthContext | None = None,
    can_submit: bool = True,
    db_degraded: bool = False,
) -> None:
    """Renders a natural-language swap/time-off request box when `GEMINI_SWAP_ENABLED=true`."""
    if not is_gemini_swap_enabled():
        return

    resolved_auth_ctx = (
        auth_context if auth_context is not None else get_current_auth_context()
    )
    model_name = get_gemini_model()
    with st.expander(f"✨ Quick AI Request ({model_name})", expanded=True):
        api_key = get_gemini_api_key()
        if not api_key:
            st.info(
                f"Set `GEMINI_API_KEY` in your environment or `.streamlit/secrets.toml` to let "
                f"**{model_name}** create swap and time-off requests from plain English."
            )
            return

        ai_col1, ai_col2 = st.columns([3.5, 1.0])
        with ai_col1:
            user_prompt = st.text_input(
                f"Ask for time off, a giveaway, or a swap as {selected_d1}",
                placeholder="e.g., 'I want Saturday off' or 'give my shift on Monday to Alex'",
                key=f"ai_swap_prompt_input_{selected_d1}",
            )
        with ai_col2:
            st.write("")
            parse_btn = st.button(
                "✨ Parse Request",
                width="stretch",
                key=f"ai_swap_parse_btn_{selected_d1}",
            )

        if parse_btn:
            if not user_prompt.strip():
                st.warning("Type a request first (for example: 'I want Saturday off').")
            else:
                driver_slots: list[dict[str, Any]] = []
                available_days: list[dict[str, Any]] = []
                teammate_slots: list[dict[str, Any]] = []

                ai_mask_callouts = not resolved_auth_ctx.is_manager
                ai_verified_drv = (
                    resolved_auth_ctx.driver_name
                    if resolved_auth_ctx.driver_pin_verified
                    else None
                )
                for b_idx_num, _, _, b_res_item, _ in scoped_blocks_with_idx:
                    b_wk_iso = b_res_item.cycle_dates.week1_start.isoformat()
                    for sl in _get_entity_scheduled_slots(
                        b_res_item,
                        selected_d1,
                        mask_callout_names=ai_mask_callouts,
                        verified_driver_name=ai_verified_drv,
                    ):
                        sl_c = dict(sl)
                        g_wk = int(sl_c["week_num"]) + (b_idx_num * 2)
                        sl_c["week_of"] = b_wk_iso
                        sl_c["block_res"] = b_res_item
                        sl_c["day_str"] = (
                            f"{str(sl_c['day_str']).split(' (')[0]} (W{g_wk})"
                        )
                        driver_slots.append(sl_c)

                    for (
                        d_idx,
                        wk_num,
                        d_lbl,
                        iso_dt,
                    ) in b_res_item.cycle_dates.day_labels:
                        g_wk = wk_num + (b_idx_num * 2)
                        shf_w, veh_w = b_res_item.driver_lookup.get(
                            (selected_d1, d_idx), ("OFF", "—")
                        )
                        available_days.append(
                            {
                                "key": f"{b_wk_iso}|{d_idx}",
                                "week_of": b_wk_iso,
                                "day_idx": d_idx,
                                "day_str": f"{d_lbl} (W{g_wk})",
                                "iso_date": iso_dt,
                                "on_shift": is_worked_driver_lookup_entry(shf_w, veh_w),
                                "block_res": b_res_item,
                            }
                        )

                    for tm_name in teammate_names:
                        for sl in _get_entity_scheduled_slots(
                            b_res_item,
                            tm_name,
                            mask_callout_names=ai_mask_callouts,
                            verified_driver_name=ai_verified_drv,
                        ):
                            sl_c = dict(sl)
                            g_wk = int(sl_c["week_num"]) + (b_idx_num * 2)
                            sl_c["driver"] = tm_name
                            sl_c["week_of"] = b_wk_iso
                            sl_c["block_res"] = b_res_item
                            sl_c["day_str"] = (
                                f"{str(sl_c['day_str']).split(' (')[0]} (W{g_wk})"
                            )
                            teammate_slots.append(sl_c)

                try:
                    with st.spinner(f"Understanding request with {model_name}..."):
                        parsed = parse_driver_swap_request(
                            driver_name=selected_d1,
                            user_message=user_prompt,
                            driver_slots=driver_slots,
                            available_days=available_days,
                            teammate_names=teammate_names,
                            teammate_slots=teammate_slots,
                            open_slots=[dict(s) for s in open_slots_all],
                            api_key=api_key,
                        )
                    st.session_state["ai_swap_proposal"] = {
                        "driver": selected_d1,
                        "parsed": parsed,
                        "driver_slots": driver_slots,
                        "available_days": available_days,
                        "teammate_slots": teammate_slots,
                        "open_slots": [dict(s) for s in open_slots_all],
                    }
                except (GeminiDisabledError, GeminiConfigError) as cfg_err:
                    st.error(str(cfg_err))
                except (
                    genai_errors.APIError,
                    ValueError,
                    RuntimeError,
                    TimeoutError,
                    OSError,
                ):
                    logger.exception(
                        "Gemini AI swap parsing failed for driver %s.", selected_d1
                    )
                    st.error(
                        "Could not parse request with AI right now. Please use the manual form below."
                    )

        proposal = st.session_state.get("ai_swap_proposal")
        if not proposal or proposal.get("driver") != selected_d1:
            return

        parsed_obj: ParsedSwapIntent = proposal["parsed"]
        if parsed_obj.action_type == "clarify":
            st.warning(
                parsed_obj.clarification_question
                or "Please clarify your request with a specific date or teammate."
            )
            return

        action_badges = {
            "time_off": "🏖️ Time Off / Drop Shift",
            "give_shift": "🎁 1-Way Shift Giveaway",
            "two_way_swap": "🔄 2-Way Shift Trade",
            "claim_open_shift": "★ Claim Open Shift",
        }
        badge = action_badges.get(parsed_obj.action_type, parsed_obj.action_type)
        day_lookup = {str(d["key"]): d for d in proposal["available_days"]}
        d_slots: list[dict[str, Any]] = list(proposal.get("driver_slots", []))
        t_slots: list[dict[str, Any]] = list(proposal.get("teammate_slots", []))
        o_slots: list[dict[str, Any]] = list(proposal.get("open_slots", []))

        def _safe_slot(
            pool: list[dict[str, Any]], idx: int | None
        ) -> dict[str, Any] | None:
            if not isinstance(idx, int) or idx < 0 or idx >= len(pool):
                return None
            return pool[idx]

        detail_lines: list[str] = [f"**{badge}**"]
        if parsed_obj.summary:
            detail_lines.append(parsed_obj.summary)

        if parsed_obj.action_type == "time_off":
            picked_days = [
                day_lookup[k] for k in parsed_obj.time_off_day_keys if k in day_lookup
            ]
            if not picked_days:
                st.session_state.pop("ai_swap_proposal", None)
                st.warning(
                    "AI suggestion referenced stale schedule dates. Please parse your request again."
                )
                return
            date_list = ", ".join(
                f"{d['day_str']} ({d['iso_date']})" for d in picked_days
            )
            detail_lines.append(f"**Days Off:** {date_list}")
        elif parsed_obj.action_type == "give_shift":
            src = _safe_slot(d_slots, parsed_obj.source_slot_idx)
            if src is None:
                st.session_state.pop("ai_swap_proposal", None)
                st.warning(
                    "AI suggestion referenced a stale shift slot. Please parse your request again."
                )
                return
            detail_lines.append(
                f"**Giving Shift:** {src['day_str']} ({src['iso_date']}) • {src['shift']} • Van {src['vehicle']} ➔ **{parsed_obj.target_driver}**"
            )
        elif parsed_obj.action_type == "two_way_swap":
            src = _safe_slot(d_slots, parsed_obj.source_slot_idx)
            tgt = _safe_slot(t_slots, parsed_obj.target_slot_idx)
            if src is None or tgt is None:
                st.session_state.pop("ai_swap_proposal", None)
                st.warning(
                    "AI suggestion referenced stale shift slots. Please parse your request again."
                )
                return
            if str(src.get("week_of", "")) != str(tgt.get("week_of", "")):
                st.session_state.pop("ai_swap_proposal", None)
                st.warning(
                    "2-way shift trades must be within the same 2-week schedule block. "
                    "Please pick shifts in the same block or submit separate requests."
                )
                return
            detail_lines.append(
                f"**Trading:** Your {src['day_str']} ({src['shift']}, Van {src['vehicle']}) ⇄ "
                f"**{parsed_obj.target_driver}**'s {tgt['day_str']} ({tgt['shift']}, Van {tgt['vehicle']})"
            )
        elif parsed_obj.action_type == "claim_open_shift":
            tgt = _safe_slot(o_slots, parsed_obj.target_slot_idx)
            if tgt is None:
                st.session_state.pop("ai_swap_proposal", None)
                st.warning(
                    "AI suggestion referenced a stale open slot. Please parse your request again."
                )
                return
            detail_lines.append(
                f"**Claiming Open Slot:** {tgt['day_str']} ({tgt['iso_date']}) • {tgt['shift']} • Van {tgt['vehicle']}"
            )

        st.info("\n\n".join(detail_lines))
        ai_notes = st.text_input(
            "Notes (Optional)",
            value=parsed_obj.reason_notes,
            key=f"ai_swap_confirm_notes_{selected_d1}",
        )

        btn_c1, btn_c2, _ = st.columns([1.3, 0.8, 2.0])
        with btn_c1:
            confirm_btn = st.button(
                "✅ Confirm & Submit Request",
                type="primary",
                width="stretch",
                disabled=(not can_submit) or db_degraded,
                key=f"ai_swap_confirm_btn_{selected_d1}",
            )
        with btn_c2:
            clear_btn = st.button(
                "✖️ Clear",
                width="stretch",
                key=f"ai_swap_clear_btn_{selected_d1}",
            )

        if clear_btn:
            st.session_state.pop("ai_swap_proposal", None)
            st.rerun()

        if confirm_btn:
            if not _can_submit_for_driver(selected_d1, resolved_auth_ctx):
                st.error(
                    f"Verify your personal Driver PIN for {selected_d1} before submitting."
                )
                return
            if not resolved_auth_ctx.is_manager:
                rate_ok, rate_msg = _check_swap_submission_rate_limit()
                if not rate_ok:
                    st.error(rate_msg)
                    return
            try:
                if parsed_obj.action_type == "time_off":
                    grouped: dict[str, tuple[list[int], ScheduleResult]] = {}
                    for k in parsed_obj.time_off_day_keys:
                        if k not in day_lookup:
                            continue
                        d_info = day_lookup[k]
                        wk_iso = str(d_info["week_of"])
                        if wk_iso not in grouped:
                            grouped[wk_iso] = ([], d_info["block_res"])
                        grouped[wk_iso][0].append(int(d_info["day_idx"]))

                    email_snap = _snapshot_email_runtime_context()
                    created_ids: list[str] = []
                    for wk_iso, (day_idx_list, b_res_item) in grouped.items():
                        pto_res = run_async(
                            _execute_time_off_submit(
                                driver_name=selected_d1,
                                week_of_iso=wk_iso,
                                selected_day_indices=day_idx_list,
                                block_res=b_res_item,
                                reason_notes=ai_notes.strip(),
                                auth_context=resolved_auth_ctx,
                            )
                        )
                        _notify_on_new_driver_request(
                            pto_res, blocks_list, **email_snap
                        )
                        created_ids.append(pto_res.id)

                    _record_swap_submission()
                    _sync_session_schedule_from_db(auth_context=resolved_auth_ctx)
                    st.session_state.pop("ai_swap_proposal", None)
                    st.success(
                        f"Submitted Time-Off request ({', '.join(created_ids)}) for {selected_d1}!"
                    )
                    st.rerun()

                elif parsed_obj.action_type == "give_shift":
                    src = _safe_slot(d_slots, parsed_obj.source_slot_idx)
                    if src is None:
                        st.error(
                            "Selected shift slot is no longer valid. Please try again."
                        )
                        return
                    payload = SwapRequestCreatePayload(
                        weekOf=str(src["week_of"]),
                        driver1=selected_d1,
                        driver2=str(parsed_obj.target_driver),
                        driver1DayIdx=int(src["day_idx"]),
                        driver1Day=str(src["day_str"]),
                        driver1Shift=str(src["shift"]),
                        driver1Vehicle=str(src["vehicle"]),
                        driver2DayIdx=None,
                        driver2Day=f"Covers {src['day_str']}",
                        driver2Shift=f"Take Over {src['shift']}",
                        driver2Vehicle=str(src["vehicle"]),
                        openShiftRequestMode="giveaway",
                        notes=ai_notes.strip(),
                        status="Pending",
                    )
                    submit_res = run_async(
                        _execute_swap_submit(payload, auth_context=resolved_auth_ctx)
                    )
                    _notify_on_new_driver_request(
                        submit_res.request,
                        blocks_list,
                        **_snapshot_email_runtime_context(),
                    )
                    _record_swap_submission()
                    _sync_session_schedule_from_db(auth_context=resolved_auth_ctx)
                    st.session_state.pop("ai_swap_proposal", None)
                    st.success(
                        f"Submitted giveaway request **{submit_res.id}** ({selected_d1} ➔ {parsed_obj.target_driver})!"
                    )
                    st.rerun()

                elif parsed_obj.action_type == "two_way_swap":
                    src = _safe_slot(d_slots, parsed_obj.source_slot_idx)
                    tgt = _safe_slot(t_slots, parsed_obj.target_slot_idx)
                    if src is None or tgt is None:
                        st.error(
                            "Selected shift slots are no longer valid. Please try again."
                        )
                        return
                    if str(src.get("week_of", "")) != str(tgt.get("week_of", "")):
                        st.session_state.pop("ai_swap_proposal", None)
                        st.error(
                            "2-way shift trades must be within the same 2-week schedule block. "
                            "Please pick shifts in the same block or submit separate requests."
                        )
                        return
                    payload = SwapRequestCreatePayload(
                        weekOf=str(src["week_of"]),
                        driver1=selected_d1,
                        driver2=str(parsed_obj.target_driver),
                        driver1DayIdx=int(src["day_idx"]),
                        driver1Day=str(src["day_str"]),
                        driver1Shift=str(src["shift"]),
                        driver1Vehicle=str(src["vehicle"]),
                        driver2DayIdx=int(tgt["day_idx"]),
                        driver2Day=str(tgt["day_str"]),
                        driver2Shift=str(tgt["shift"]),
                        driver2Vehicle=str(tgt["vehicle"]),
                        openShiftRequestMode="swap",
                        notes=ai_notes.strip(),
                        status="Pending",
                    )
                    submit_res = run_async(
                        _execute_swap_submit(payload, auth_context=resolved_auth_ctx)
                    )
                    _notify_on_new_driver_request(
                        submit_res.request,
                        blocks_list,
                        **_snapshot_email_runtime_context(),
                    )
                    _record_swap_submission()
                    _sync_session_schedule_from_db(auth_context=resolved_auth_ctx)
                    st.session_state.pop("ai_swap_proposal", None)
                    st.success(
                        f"Submitted 2-way swap request **{submit_res.id}** ({selected_d1} ⇄ {parsed_obj.target_driver})!"
                    )
                    st.rerun()

                elif parsed_obj.action_type == "claim_open_shift":
                    tgt = _safe_slot(o_slots, parsed_obj.target_slot_idx)
                    if tgt is None:
                        st.error(
                            "Selected open slot is no longer valid. Please try again."
                        )
                        return
                    payload = SwapRequestCreatePayload(
                        weekOf=str(tgt["week_of"]),
                        driver1=selected_d1,
                        driver2=OPEN_SHIFTS_KEY,
                        driver1DayIdx=None,
                        driver1Day="Pick Up Only (No Shift Given Up)",
                        driver1Shift="Extra Shift Pickup",
                        driver1Vehicle="",
                        driver2DayIdx=int(tgt["day_idx"]),
                        driver2Day=str(tgt["day_str"]),
                        driver2Shift=str(tgt["shift"]),
                        driver2Vehicle=str(tgt["vehicle"]),
                        openShiftRequestMode="pickup",
                        notes=ai_notes.strip(),
                        status="Pending",
                    )
                    submit_res = run_async(
                        _execute_swap_submit(payload, auth_context=resolved_auth_ctx)
                    )
                    _notify_on_new_driver_request(
                        submit_res.request,
                        blocks_list,
                        **_snapshot_email_runtime_context(),
                    )
                    _record_swap_submission()
                    _sync_session_schedule_from_db(auth_context=resolved_auth_ctx)
                    st.session_state.pop("ai_swap_proposal", None)
                    st.success(
                        f"Submitted open-shift claim **{submit_res.id}** for {selected_d1}!"
                    )
                    st.rerun()
            except (
                AuthorizationError,
                SwapConflictError,
                ValueError,
                LookupError,
            ) as exc:
                st.error(f"Could not submit request: {exc}")
            except (
                SQLAlchemyError,
                DatabaseConfigurationError,
                OSError,
                TimeoutError,
                RuntimeError,
            ):
                logger.exception(
                    "AI swap request submission failed for %s.", selected_d1
                )
                st.error(
                    "Could not submit request due to a server error. Please try again."
                )


def _render_shift_swap_portal_tab(
    result: ScheduleResult | None = None,
    cd: CycleDateConfig | None = None,
    is_manager: bool | None = None,
    published_blocks: list[tuple[str, str, ScheduleResult, bool]] | None = None,
) -> None:
    """
    Renders the `🔀 Shift Swap Portal` tab with full Multi-Block Schedule support:
    - Allows drivers to select any published 2-week schedule block (current or stacked upcoming block)
      and submit shift swaps or open-shift pickups for that block.
    - Allows managers to post open shifts and approve/decline swap requests across any published block.
    """
    auth_ctx = get_current_auth_context()
    if not auth_ctx.has_app_access:
        st.warning(
            "Shared app access passcode verification is required to use the Shift Swap Portal."
        )
        return

    result = result if result is not None else st.session_state.schedule_result
    cd = cd if cd is not None else result.cycle_dates
    effective_is_manager = (
        bool(is_manager) and auth_ctx.is_manager
        if is_manager is not None
        else auth_ctx.is_manager
    )
    is_manager = effective_is_manager
    if is_manager:
        flash_warn = st.session_state.pop(_MGR_SWAP_PORTAL_FLASH_WARNING_KEY, None)
        if isinstance(flash_warn, str) and flash_warn.strip():
            st.warning(flash_warn)
        flash_ok = st.session_state.pop(_MGR_SWAP_PORTAL_FLASH_SUCCESS_KEY, None)
        if isinstance(flash_ok, str) and flash_ok.strip():
            st.success(flash_ok)
    else:
        st.session_state.pop(_MGR_SWAP_PORTAL_FLASH_WARNING_KEY, None)
        st.session_state.pop(_MGR_SWAP_PORTAL_FLASH_SUCCESS_KEY, None)
    db_degraded = bool(st.session_state.get("db_read_error", False))
    if published_blocks is None:
        published_blocks = _get_published_schedule_blocks()
    blocks_list: list[tuple[str, str, ScheduleResult, bool]] = (
        published_blocks
        if published_blocks
        else [(cd.week1_start.isoformat(), f"Cycle: {cd.window_summary}", result, True)]
    )
    block_label_by_week_of = {
        b_id: f"Block {idx + 1}: {b_res.cycle_dates.window_summary}"
        for idx, (b_id, _, b_res, _) in enumerate(blocks_list)
    }

    with st.container(border=True):
        st.markdown(
            "#### 🔀 Request Time Off / Days Off, Give a Shift, Shift Swaps & Open Shift Claims"
        )
        st.caption(
            "Select the **2-Week Schedule Block**, choose your name, and pick **🎁 GIVE A SHIFT TO SOMEONE ELSE** "
            "(for another driver to pick up/cover your shift in one step), **🏖️ REQUEST TIME OFF / DAYS OFF** "
            "(to drop a scheduled shift or request PTO days), **★ OPEN SHIFTS** (to claim or move into an empty van), "
            "or a **Teammate** (to give them a shift or do a 2-way shift trade)."
        )

        if len(blocks_list) > 1:
            coverage_summary = analyze_published_block_coverage(blocks_list)
            block_scope_choice = st.radio(
                "📅 Schedule Horizon for Shift / Time-Off Selection:",
                options=["ALL"] + [str(i) for i in range(len(blocks_list))],
                format_func=lambda v: (
                    f"📚 All Published Weeks Combined ({coverage_summary.coverage_label}{coverage_summary.short_status_suffix}: "
                    f"{blocks_list[0][2].cycle_dates.week1_start.strftime('%b %d')} – "
                    f"{blocks_list[-1][2].cycle_dates.week2_end.strftime('%b %d, %Y')})"
                    if v == "ALL"
                    else (
                        f"📅 Block {int(v) + 1}: {blocks_list[int(v)][2].cycle_dates.window_summary} "
                        f"(Weeks {int(v) * 2 + 1}–{int(v) * 2 + 2} • "
                        f"{len(_get_entity_scheduled_slots(blocks_list[int(v)][2], OPEN_SHIFTS_KEY))} Open Shifts)"
                    )
                ),
                horizontal=True,
                key="swap_portal_target_block_scope",
            )
            scoped_blocks_with_idx: list[tuple[int, str, str, ScheduleResult, bool]] = (
                [(idx, b[0], b[1], b[2], b[3]) for idx, b in enumerate(blocks_list)]
                if block_scope_choice == "ALL"
                else [(int(block_scope_choice), *blocks_list[int(block_scope_choice)])]
            )
        else:
            scoped_blocks_with_idx = [(0, *blocks_list[0])]

        target_block_id, _target_block_lbl, active_block_res, _ = (
            scoped_blocks_with_idx[0][1],
            scoped_blocks_with_idx[0][2],
            scoped_blocks_with_idx[0][3],
            scoped_blocks_with_idx[0][4],
        )
        active_block_cd = active_block_res.cycle_dates
        horizon_summary_str = (
            f"{scoped_blocks_with_idx[0][3].cycle_dates.week1_start.strftime('%b %d, %Y')} – "
            f"{scoped_blocks_with_idx[-1][3].cycle_dates.week2_end.strftime('%b %d, %Y')}"
        )

        mask_callouts = not is_manager
        verified_driver_name = (
            auth_ctx.driver_name if auth_ctx.driver_pin_verified else None
        )
        # Dropdowns are strictly limited to active roster drivers even when a stacked block retains former drivers.
        session_roster = list(st.session_state.get("drivers") or [])
        active_roster = (
            [d for d in session_roster if str(d.status).strip().lower() != "inactive"]
            if session_roster
            else [
                d
                for d in active_block_res.driver_profiles
                if str(d.status).strip().lower() != "inactive"
            ]
        )
        driver_names: list[str] = sorted({str(d.name) for d in active_roster})
        if not driver_names:
            st.info(
                "No active drivers on the roster are available for swap or time-off requests."
            )
            return
        open_slots_all: list[dict[str, Any]] = []
        for b_idx_num, _b_wk_id, _, b_res_item, _ in scoped_blocks_with_idx:
            b_wk_iso = b_res_item.cycle_dates.week1_start.isoformat()
            for sl in _get_entity_scheduled_slots(
                b_res_item,
                OPEN_SHIFTS_KEY,
                mask_callout_names=mask_callouts,
                verified_driver_name=verified_driver_name,
            ):
                sl_copy = dict(sl)
                g_wk = int(sl_copy["week_num"]) + (b_idx_num * 2)
                sl_copy["week_of"] = b_wk_iso
                sl_copy["block_idx"] = b_idx_num
                sl_copy["global_week_num"] = g_wk
                sl_copy["day_str"] = (
                    f"{str(sl_copy['day_str']).split(' (')[0]} (W{g_wk})"
                )
                prefix_b = (
                    f"[B{b_idx_num + 1} • W{g_wk}] " if len(blocks_list) > 1 else ""
                )
                sl_copy["display"] = f"{prefix_b}{sl['display']}"
                open_slots_all.append(sl_copy)

        sel_col1, sel_col2, sel_col3 = st.columns([1.05, 1.35, 1.15])
        with sel_col1:
            selected_d1 = st.selectbox(
                "1. Your Name (Requesting Driver)",
                options=driver_names,
                key="swap_portal_driver1_select",
            )
        teammate_names = [d for d in driver_names if d != selected_d1]
        with sel_col2:
            d2_options = [
                GIVE_SHIFT_PARTNER_KEY,
                TIME_OFF_PARTNER_KEY,
                OPEN_SHIFTS_KEY,
            ] + teammate_names
            selected_d2 = st.selectbox(
                "2. Action / Trade Partner / Open Shifts",
                options=d2_options,
                format_func=lambda x: (
                    "🎁 GIVE A SHIFT TO SOMEONE ELSE (1-Way Shift Cover / Giveaway)"
                    if x == GIVE_SHIFT_PARTNER_KEY
                    else (
                        "🏖️ REQUEST TIME OFF / DAYS OFF (PTO or Drop Scheduled Shift)"
                        if x == TIME_OFF_PARTNER_KEY
                        else (
                            f"★ OPEN SHIFTS ({len(open_slots_all)} Empty Van Slots in This Block)"
                            if x == OPEN_SHIFTS_KEY
                            else f"👤 {x} (Give Shift or 2-Way Trade)"
                        )
                    )
                ),
                key="swap_portal_driver2_select",
            )
        with sel_col3:
            is_time_off_mode = selected_d2 == TIME_OFF_PARTNER_KEY
            is_open_partner = selected_d2 == OPEN_SHIFTS_KEY
            is_give_shift_action = selected_d2 == GIVE_SHIFT_PARTNER_KEY
            if is_time_off_mode:
                pto_day_filter = st.radio(
                    "3. Time-Off Selection Scope",
                    options=["all_days", "scheduled_only"],
                    format_func=lambda m: (
                        "📅 Any Day(s) in This 2-Week Block (PTO / Unavailability)"
                        if m == "all_days"
                        else "🚐 Only My Currently Scheduled Shifts (Call-Out / Drop)"
                    ),
                    horizontal=False,
                    key="swap_portal_pto_scope_radio",
                )
                open_mode = "swap"
                effective_partner = TIME_OFF_PARTNER_KEY
            elif is_give_shift_action:
                effective_partner = st.selectbox(
                    "3. Driver Picking Up / Covering Shift",
                    options=teammate_names,
                    format_func=lambda d_name: (
                        f"👤 {d_name} (Will Take Over Your Shift)"
                    ),
                    key="swap_portal_giveaway_recipient_select",
                )
                open_mode = "giveaway"
            elif is_open_partner:
                selected_mode_label = st.radio(
                    "3. Request Type",
                    options=["pickup", "swap"],
                    format_func=lambda m: (
                        "➕ Pick Up Extra Shift (Keep My Current Shifts)"
                        if m == "pickup"
                        else "🔄 Move One of My Shifts Into Open Slot"
                    ),
                    horizontal=False,
                    key="swap_portal_open_mode_radio",
                )
                open_mode = selected_mode_label
                effective_partner = OPEN_SHIFTS_KEY
            else:
                effective_partner = selected_d2
                selected_teammate_mode = st.radio(
                    "3. Request Type",
                    options=["giveaway", "swap"],
                    format_func=lambda m: (
                        f"🎁 Give Shift to {effective_partner} (1-Way Cover — No Trade)"
                        if m == "giveaway"
                        else f"🔄 2-Way Shift Trade with {effective_partner} (Swap Shifts)"
                    ),
                    horizontal=False,
                    key="swap_portal_teammate_mode_radio",
                )
                open_mode = selected_teammate_mode

        can_submit_as_d1 = _can_submit_for_driver(selected_d1, auth_ctx)
        if not can_submit_as_d1:
            st.info(
                f"🔐 Verify your personal 4–6 digit Driver PIN for **{selected_d1}** "
                "below to submit shift swaps, giveaways, open-shift claims, or time-off requests."
            )
            _render_driver_pin_gate(
                selected_d1,
                key_prefix="swap_portal",
                db_degraded=db_degraded,
            )

        _render_ai_swap_assistant_box(
            selected_d1=selected_d1,
            teammate_names=teammate_names,
            scoped_blocks_with_idx=scoped_blocks_with_idx,
            blocks_list=blocks_list,
            open_slots_all=open_slots_all,
            auth_context=auth_ctx,
            can_submit=can_submit_as_d1,
            db_degraded=db_degraded,
        )

        if is_time_off_mode:
            # Multi-block aware Time-Off day options: key is f"{b_wk_iso}|{d_idx}"
            day_info_map: dict[str, str] = {}
            day_meta_map: dict[str, tuple[str, int, str, ScheduleResult]] = {}
            scheduled_day_keys: list[str] = []

            for b_idx_num, b_wk_id, _, b_res_item, _ in scoped_blocks_with_idx:
                b_wk_iso = b_res_item.cycle_dates.week1_start.isoformat()
                for d_idx, wk_num, d_lbl, iso_dt in b_res_item.cycle_dates.day_labels:
                    g_wk = wk_num + (b_idx_num * 2)
                    composite_key = f"{b_wk_iso}|{d_idx}"
                    shf_w, veh_w = b_res_item.driver_lookup.get(
                        (selected_d1, d_idx), ("OFF", "—")
                    )
                    blk_prefix = (
                        f"[B{b_idx_num + 1} • W{g_wk}] "
                        if len(blocks_list) > 1
                        else f"W{g_wk} • "
                    )
                    day_meta_map[composite_key] = (
                        b_wk_iso,
                        d_idx,
                        f"{d_lbl} (W{g_wk})",
                        b_res_item,
                    )
                    if is_worked_driver_lookup_entry(shf_w, veh_w):
                        scheduled_day_keys.append(composite_key)
                        co_drv = _get_co_driver_on_slot(
                            b_res_item,
                            selected_d1,
                            d_idx,
                            mask_callout_names=mask_callouts,
                            verified_driver_name=verified_driver_name,
                        )
                        seat_info = _get_driver_exact_seat_key_on_day(
                            b_res_item, selected_d1, d_idx
                        )
                        seat_num_p = seat_info[2] if seat_info else 1
                        partner_note = (
                            f" (Seat {seat_num_p} • Partner {co_drv} stays on shift; only your seat vacates to OPEN)"
                            if co_drv
                            else " (Will Vacate to OPEN)"
                        )
                        day_info_map[composite_key] = (
                            f"{blk_prefix}{d_lbl} ({iso_dt}) — 🟢 ON SHIFT: {shf_w} • Van {veh_w}{partner_note}"
                        )
                    else:
                        day_info_map[composite_key] = (
                            f"{blk_prefix}{d_lbl} ({iso_dt}) — ⚪ Currently Off (Will Lock Day as PTO / Unavailable)"
                        )

            candidate_day_keys = (
                scheduled_day_keys
                if pto_day_filter == "scheduled_only"
                else list(day_info_map.keys())
            )
            if pto_day_filter == "scheduled_only" and not scheduled_day_keys:
                st.info(
                    f"ℹ️ {selected_d1} has no currently scheduled shifts in this horizon."
                )

            selected_pto_keys = st.multiselect(
                f"Select Day(s) {selected_d1} Needs Off ({horizon_summary_str}):",
                options=candidate_day_keys,
                default=[],
                format_func=lambda k: day_info_map[k],
                key=f"swap_form_pto_days_{len(scoped_blocks_with_idx)}_{target_block_id}_{selected_d1}_{pto_day_filter}",
            )

            vacated_count = sum(1 for k in selected_pto_keys if k in scheduled_day_keys)
            left_main = (
                f"👤 {html.escape(selected_d1)} • {len(selected_pto_keys)} Day(s) Requested Off"
                if selected_pto_keys
                else "No Days Selected Yet"
            )
            left_sub = (
                ", ".join(day_meta_map[k][2] for k in selected_pto_keys)
                if selected_pto_keys
                else "Pick one or more dates above"
            )
            right_main = (
                f"🏖️ {vacated_count} Scheduled Shift(s) Vacated to ★ OPEN SHIFT"
                if vacated_count > 0
                else "🏖️ Marks Selected Date(s) as Approved PTO / Unavailable"
            )
            right_sub = (
                f"Locks {len(selected_pto_keys)} day(s) in {html.escape(selected_d1)}'s PTO calendar upon manager approval"
                if selected_pto_keys
                else "—"
            )

            st.markdown(
                (
                    "<div class='swap-preview-box'>"
                    "<div class='swap-slot-card'>"
                    f"<div class='swap-slot-title'>Requesting Time Off ({html.escape(horizon_summary_str)})</div>"
                    f"<div class='swap-slot-main'>{left_main}</div>"
                    f"<div class='swap-slot-sub'>{html.escape(left_sub)}</div>"
                    "</div>"
                    "<div class='swap-arrow-icon'>🏖️</div>"
                    "<div class='swap-slot-card target'>"
                    "<div class='swap-slot-title'>Schedule & PTO Impact When Approved</div>"
                    f"<div class='swap-slot-main'>{right_main}</div>"
                    f"<div class='swap-slot-sub'>{right_sub}</div>"
                    "</div>"
                    "</div>"
                ),
                unsafe_allow_html=True,
            )

            n_col1, n_col2 = st.columns([2.2, 1.0])
            with n_col1:
                notes_val = st.text_input(
                    "Reason for Time Off / Dispatch Notes (Optional)",
                    placeholder="e.g., Doctor appointment, family trip, calling out sick...",
                    key=f"swap_form_notes_pto_{target_block_id}_{selected_d1}",
                )
            with n_col2:
                st.write("")
                submit_pto_btn = st.button(
                    "📨 Submit Time-Off Request",
                    type="primary",
                    width="stretch",
                    disabled=(not can_submit_as_d1) or db_degraded,
                    key="btn_submit_pto_request",
                )

            if submit_pto_btn:
                if not _can_submit_for_driver(selected_d1, auth_ctx):
                    st.error(
                        f"Verify your personal Driver PIN for {selected_d1} before submitting."
                    )
                elif not selected_pto_keys:
                    st.error("Please select at least one day you need off.")
                else:
                    if not is_manager:
                        rate_ok, rate_msg = _check_swap_submission_rate_limit()
                        if not rate_ok:
                            st.error(rate_msg)
                            return
                    try:
                        # Group selected PTO days by their explicit 2-week block `week1_start.isoformat()`
                        grouped_by_block: dict[
                            str, tuple[list[int], ScheduleResult]
                        ] = {}
                        for k in selected_pto_keys:
                            b_wk_iso, d_idx, _, b_res_item = day_meta_map[k]
                            resolved_wk_iso = (
                                b_res_item.cycle_dates.week1_start.isoformat()
                                or b_wk_iso
                            )
                            if resolved_wk_iso not in grouped_by_block:
                                grouped_by_block[resolved_wk_iso] = ([], b_res_item)
                            grouped_by_block[resolved_wk_iso][0].append(d_idx)

                        email_snap = _snapshot_email_runtime_context()
                        created_ids: list[str] = []
                        total_emailed = 0
                        for b_wk_iso, (
                            day_idx_list,
                            b_res_item,
                        ) in grouped_by_block.items():
                            pto_res = run_async(
                                _execute_time_off_submit(
                                    driver_name=selected_d1,
                                    week_of_iso=b_wk_iso,
                                    selected_day_indices=day_idx_list,
                                    block_res=b_res_item,
                                    reason_notes=notes_val,
                                    auth_context=auth_ctx,
                                )
                            )
                            email_res = _notify_on_new_driver_request(
                                pto_res,
                                blocks_list,
                                **email_snap,
                            )
                            created_ids.append(pto_res.id)
                            total_emailed = max(
                                total_emailed, len(email_res.get("recipients", []))
                            )

                        _record_swap_submission()
                        _sync_session_schedule_from_db(auth_context=auth_ctx)
                        st.success(
                            f"Submitted Time-Off request ({', '.join(created_ids)}) for {selected_d1} and notified dispatch ({total_emailed} email recipient(s))!"
                        )
                        st.rerun()
                    except (
                        AuthorizationError,
                        SwapConflictError,
                        ValueError,
                        LookupError,
                    ) as exc:
                        st.error(f"Could not submit time-off request: {exc}")
                    except (
                        SQLAlchemyError,
                        DatabaseConfigurationError,
                        OSError,
                        TimeoutError,
                        RuntimeError,
                    ):
                        logger.exception(
                            "Time-off submission failed for %s.", selected_d1
                        )
                        st.error(
                            "Could not submit time-off request due to a server error. Please try again."
                        )

        else:
            # Build multi-block shift pools across all `scoped_blocks_with_idx`
            d1_slots: list[dict[str, Any]] = []
            d2_slots: list[dict[str, Any]] = []

            for b_idx_num, _b_wk_id, _, b_res_item, _ in scoped_blocks_with_idx:
                b_wk_iso = b_res_item.cycle_dates.week1_start.isoformat()
                prefix_b = f"[B{b_idx_num + 1}] " if len(blocks_list) > 1 else ""
                for sl in _get_entity_scheduled_slots(
                    b_res_item,
                    selected_d1,
                    mask_callout_names=mask_callouts,
                    verified_driver_name=verified_driver_name,
                ):
                    sl_c = dict(sl)
                    g_wk = int(sl_c["week_num"]) + (b_idx_num * 2)
                    sl_c["week_of"] = b_wk_iso
                    sl_c["block_res"] = b_res_item
                    sl_c["day_str"] = f"{str(sl_c['day_str']).split(' (')[0]} (W{g_wk})"
                    c_sz = int(sl_c.get("crew_size", 1) or 1)
                    co_d = sl_c.get("co_driver")
                    van_lbl_1 = (
                        f"👥 Van {sl_c['vehicle']} (2-Crew • Partner: {co_d})"
                        if c_sz == 2
                        else f"Van {sl_c['vehicle']}"
                    )
                    sl_c["display"] = (
                        f"{prefix_b}{sl_c['day_str']} ({sl_c['iso_date']}) • {sl_c['shift']} • {van_lbl_1}"
                    )
                    d1_slots.append(sl_c)

                if open_mode != "giveaway":
                    for sl in _get_entity_scheduled_slots(
                        b_res_item,
                        effective_partner,
                        mask_callout_names=mask_callouts,
                        verified_driver_name=verified_driver_name,
                    ):
                        sl_c = dict(sl)
                        g_wk = int(sl_c["week_num"]) + (b_idx_num * 2)
                        sl_c["week_of"] = b_wk_iso
                        sl_c["block_res"] = b_res_item
                        sl_c["day_str"] = (
                            f"{str(sl_c['day_str']).split(' (')[0]} (W{g_wk})"
                        )
                        c_sz = int(sl_c.get("crew_size", 1) or 1)
                        co_d = sl_c.get("co_driver")
                        if effective_partner == OPEN_SHIFTS_KEY:
                            van_lbl = (
                                f"👥 OPEN Van {sl_c['vehicle']} (2-Crew • Partner: {co_d})"
                                if c_sz == 2
                                else f"OPEN Van {sl_c['vehicle']}"
                            )
                        else:
                            van_lbl = (
                                f"👥 Van {sl_c['vehicle']} (2-Crew • Partner: {co_d})"
                                if c_sz == 2
                                else f"Van {sl_c['vehicle']}"
                            )
                        sl_c["display"] = (
                            f"{prefix_b}{sl_c['day_str']} ({sl_c['iso_date']}) • {sl_c['shift']} • {van_lbl}"
                        )
                        d2_slots.append(sl_c)

            f_col1, f_col2 = st.columns(2)
            with f_col1:
                if open_mode == "pickup":
                    st.text_input(
                        f"{selected_d1}'s Shift Given Up",
                        value="None — Picking Up Extra Open Shift",
                        disabled=True,
                        key="swap_pickup_readonly_input",
                    )
                    chosen_d1_slot = None
                elif d1_slots:
                    d1_pool = d1_slots
                    d1_select_label = (
                        f"Select {selected_d1}'s Shift to Give Away ({horizon_summary_str})"
                        if open_mode == "giveaway"
                        else f"Select {selected_d1}'s Shift to Give Up ({horizon_summary_str})"
                    )
                    d1_idx = st.selectbox(
                        d1_select_label,
                        options=list(range(len(d1_pool))),
                        format_func=lambda i: str(d1_pool[i]["display"]),
                        key=f"swap_form_d1_slot_idx_{len(scoped_blocks_with_idx)}_{target_block_id}_{selected_d1}_{effective_partner}_{open_mode}",
                    )
                    chosen_d1_slot = d1_pool[d1_idx]
                else:
                    st.info(
                        f"ℹ️ {selected_d1} has no scheduled shifts in the selected schedule block."
                    )
                    chosen_d1_slot = None

            with f_col2:
                if open_mode == "giveaway":
                    st.text_input(
                        f"Receiving Driver ({effective_partner})",
                        value=f"👤 {effective_partner} Covers This Shift (No Shift Traded Back)",
                        disabled=True,
                        key="swap_giveaway_readonly_input",
                    )
                    chosen_d2_slot = None
                else:
                    # If performing a 2-way swap, scope target shifts to the same 2-week block as chosen_d1_slot
                    if open_mode == "swap" and chosen_d1_slot is not None:
                        d2_pool = [
                            s
                            for s in d2_slots
                            if s.get("week_of") == chosen_d1_slot.get("week_of")
                        ]
                    else:
                        d2_pool = d2_slots

                    if d2_pool:
                        d2_label = (
                            f"Select Open Vehicle Slot to Claim ({horizon_summary_str})"
                            if effective_partner == OPEN_SHIFTS_KEY
                            else f"Select {effective_partner}'s Shift to Receive ({horizon_summary_str})"
                        )
                        d2_idx = st.selectbox(
                            d2_label,
                            options=list(range(len(d2_pool))),
                            format_func=lambda i: str(d2_pool[i]["display"]),
                            key=f"swap_form_d2_slot_idx_{len(scoped_blocks_with_idx)}_{target_block_id}_{selected_d1}_{effective_partner}_{open_mode}",
                        )
                        chosen_d2_slot = d2_pool[d2_idx]
                    else:
                        if effective_partner == OPEN_SHIFTS_KEY:
                            st.info(
                                "ℹ️ No open vehicle slots are available in the selected schedule block."
                            )
                        else:
                            st.info(
                                f"ℹ️ {effective_partner} has no scheduled shifts in the selected schedule block."
                            )
                        chosen_d2_slot = None

            # Bind `active_block_res`, `active_block_cd`, and `target_block_id` to the chosen slot's block!
            slot_for_blk = (
                (chosen_d1_slot or chosen_d2_slot)
                if open_mode in ("swap", "giveaway")
                else (chosen_d2_slot or chosen_d1_slot)
            )
            if slot_for_blk is not None and isinstance(
                slot_for_blk.get("block_res"), ScheduleResult
            ):
                active_block_res = slot_for_blk["block_res"]
                active_block_cd = active_block_res.cycle_dates
                target_block_id = str(
                    slot_for_blk.get("week_of")
                    or active_block_cd.week1_start.isoformat()
                )
            else:
                target_block_id = active_block_cd.week1_start.isoformat()

            left_title = (
                f"Giving Away Shift ({active_block_cd.window_summary})"
                if open_mode == "giveaway"
                else (
                    f"Giving Up ({active_block_cd.window_summary})"
                    if open_mode == "swap"
                    else f"Current Schedule Impact ({active_block_cd.window_summary})"
                )
            )
            if open_mode == "pickup":
                left_main = f"👤 {html.escape(selected_d1)} — Extra Shift Pickup"
                left_sub = "No existing shift given up"
            elif chosen_d1_slot is not None:
                left_main = f"👤 {html.escape(selected_d1)} • {html.escape(str(chosen_d1_slot['day_str']))}"
                left_sub = f"{html.escape(str(chosen_d1_slot['shift']))} • 🚐 Van {html.escape(str(chosen_d1_slot['vehicle']))}"
            else:
                left_main = "No Shift Selected"
                left_sub = "—"

            if open_mode == "giveaway":
                if chosen_d1_slot is not None:
                    right_main = f"👤 {html.escape(effective_partner)} • Covers {html.escape(str(chosen_d1_slot['day_str']))}"
                    right_sub = (
                        f"Takes over {html.escape(str(chosen_d1_slot['shift']))} • "
                        f"🚐 Van {html.escape(str(chosen_d1_slot['vehicle']))} (1-Way Giveaway)"
                    )
                else:
                    right_main = f"👤 {html.escape(effective_partner)}"
                    right_sub = "Select a shift on the left to give away"
            elif chosen_d2_slot is not None:
                partner_lbl = (
                    "★ OPEN SHIFT"
                    if effective_partner == OPEN_SHIFTS_KEY
                    else f"👤 {effective_partner}"
                )
                right_main = f"{html.escape(partner_lbl)} • {html.escape(str(chosen_d2_slot['day_str']))}"
                right_sub = f"{html.escape(str(chosen_d2_slot['shift']))} • 🚐 Van {html.escape(str(chosen_d2_slot['vehicle']))}"
            else:
                right_main = "No Target Shift Selected"
                right_sub = "—"

            arrow_icon = "🎁" if open_mode == "giveaway" else "⇄"
            right_title = (
                f"Taking Over / Covering Shift ({html.escape(active_block_cd.window_summary)})"
                if open_mode == "giveaway"
                else f"Claiming / Receiving ({html.escape(active_block_cd.window_summary)})"
            )
            st.markdown(
                (
                    "<div class='swap-preview-box'>"
                    "<div class='swap-slot-card'>"
                    f"<div class='swap-slot-title'>{html.escape(left_title)}</div>"
                    f"<div class='swap-slot-main'>{left_main}</div>"
                    f"<div class='swap-slot-sub'>{left_sub}</div>"
                    "</div>"
                    f"<div class='swap-arrow-icon'>{arrow_icon}</div>"
                    "<div class='swap-slot-card target'>"
                    f"<div class='swap-slot-title'>{right_title}</div>"
                    f"<div class='swap-slot-main'>{right_main}</div>"
                    f"<div class='swap-slot-sub'>{right_sub}</div>"
                    "</div>"
                    "</div>"
                ),
                unsafe_allow_html=True,
            )

            # 0) 2-Person Crew Qualification Validation Guardrail (Blueprint Section 4.3)
            portal_qual_alerts: list[str] = []
            if open_mode != "giveaway" and chosen_d2_slot is not None:
                v2_check = str(chosen_d2_slot["vehicle"])
                if _get_vehicle_crew_size(
                    v2_check, result=active_block_res
                ) == 2 and not _is_driver_two_person_qualified(
                    selected_d1, result=active_block_res
                ):
                    portal_qual_alerts.append(
                        f"🚫 Qualification Alert: {selected_d1} is not flagged as 2-Person Qualified for Van {v2_check}"
                    )
            if (
                open_mode in ("swap", "giveaway")
                and chosen_d1_slot is not None
                and effective_partner not in (OPEN_SHIFTS_KEY, TIME_OFF_PARTNER_KEY)
            ):
                v1_check = str(chosen_d1_slot["vehicle"])
                if _get_vehicle_crew_size(
                    v1_check, result=active_block_res
                ) == 2 and not _is_driver_two_person_qualified(
                    effective_partner, result=active_block_res
                ):
                    portal_qual_alerts.append(
                        f"🚫 Qualification Alert: {effective_partner} is not flagged as 2-Person Qualified for Van {v1_check}"
                    )
            for q_alert in portal_qual_alerts:
                st.error(
                    f"**{q_alert}** — Only drivers with **2-Person Qualified 👥** enabled should be assigned to or swap into 2-person crew vehicles."
                )

            # 1) Blocking same-slot / same-day / cross-block double-booking conflict check & 2) >6 Consecutive Working Days Guardrail Flag
            same_day_conflicts = _detect_same_day_swap_conflicts(
                open_mode=open_mode,
                selected_d1=selected_d1,
                effective_partner=effective_partner,
                chosen_d1_slot=chosen_d1_slot,
                chosen_d2_slot=chosen_d2_slot,
                active_block_res=active_block_res,
                blocks_list=blocks_list,
            )
            for conflict_msg in same_day_conflicts:
                st.error(conflict_msg)

            # 2b) Non-blocking Shift Window Mismatch & Privacy-Safe Availability / PTO warnings (`D-003`)
            preview_wa_warnings: list[str] = []
            if open_mode == "pickup" and chosen_d2_slot is not None:
                preview_wa_warnings.extend(
                    _collect_slot_shift_window_and_availability_warnings(
                        selected_d1,
                        int(chosen_d2_slot["day_idx"]),
                        str(chosen_d2_slot["raw_shift"]),
                        active_block_res,
                        include_availability=_can_view_driver_availability(
                            selected_d1, auth_ctx
                        ),
                        session_drivers=session_roster,
                    )
                )
            elif open_mode == "giveaway" and chosen_d1_slot is not None:
                preview_wa_warnings.extend(
                    _collect_slot_shift_window_and_availability_warnings(
                        effective_partner,
                        int(chosen_d1_slot["day_idx"]),
                        str(chosen_d1_slot["raw_shift"]),
                        active_block_res,
                        include_availability=_can_view_driver_availability(
                            effective_partner, auth_ctx
                        ),
                        session_drivers=session_roster,
                    )
                )
            elif (
                open_mode == "swap"
                and chosen_d1_slot is not None
                and chosen_d2_slot is not None
            ):
                preview_wa_warnings.extend(
                    _collect_slot_shift_window_and_availability_warnings(
                        selected_d1,
                        int(chosen_d2_slot["day_idx"]),
                        str(chosen_d2_slot["raw_shift"]),
                        active_block_res,
                        include_availability=_can_view_driver_availability(
                            selected_d1, auth_ctx
                        ),
                        session_drivers=session_roster,
                    )
                )
                if effective_partner != OPEN_SHIFTS_KEY:
                    preview_wa_warnings.extend(
                        _collect_slot_shift_window_and_availability_warnings(
                            effective_partner,
                            int(chosen_d1_slot["day_idx"]),
                            str(chosen_d1_slot["raw_shift"]),
                            active_block_res,
                            include_availability=_can_view_driver_availability(
                                effective_partner, auth_ctx
                            ),
                            session_drivers=session_roster,
                        )
                    )
            for wa_warn in preview_wa_warnings:
                st.warning(f"⚠️ **{wa_warn}**")

            if open_mode == "pickup" and chosen_d2_slot is not None:
                t_day = int(chosen_d2_slot["day_idx"])
                max_s1, over_w1 = _evaluate_driver_consecutive_streak(
                    selected_d1,
                    blocks_list,
                    target_block_week_of=target_block_id,
                    extra_work_days_in_target=[t_day],
                )
                if max_s1 > MAX_CONSECUTIVE_DAYS_LIMIT and over_w1:
                    st.warning(
                        f"🚨 **>6 Consecutive Working Days Flag:** Picking up **{chosen_d2_slot['day_str']}** schedules **{selected_d1}** for **{max_s1} consecutive working days** ({over_w1[0][0]} to {over_w1[0][1]}), exceeding the 6-day consecutive limit!"
                    )
            elif open_mode == "giveaway" and chosen_d1_slot is not None:
                d1_day = int(chosen_d1_slot["day_idx"])
                max_s2, over_w2 = _evaluate_driver_consecutive_streak(
                    effective_partner,
                    blocks_list,
                    target_block_week_of=target_block_id,
                    extra_work_days_in_target=[d1_day],
                )
                if max_s2 > MAX_CONSECUTIVE_DAYS_LIMIT and over_w2:
                    st.warning(
                        f"🚨 **>6 Consecutive Working Days Flag:** Taking over **{chosen_d1_slot['day_str']}** schedules **{effective_partner}** for **{max_s2} consecutive working days** ({over_w2[0][0]} to {over_w2[0][1]}), exceeding the 6-day consecutive limit!"
                    )
            elif (
                open_mode == "swap"
                and chosen_d1_slot is not None
                and chosen_d2_slot is not None
            ):
                d1_day = int(chosen_d1_slot["day_idx"])
                d2_day = int(chosen_d2_slot["day_idx"])

                max_s1, over_w1 = _evaluate_driver_consecutive_streak(
                    selected_d1,
                    blocks_list,
                    target_block_week_of=target_block_id,
                    extra_work_days_in_target=[d2_day],
                    removed_work_days_in_target=[d1_day],
                )
                if max_s1 > MAX_CONSECUTIVE_DAYS_LIMIT and over_w1:
                    st.warning(
                        f"🚨 **>6 Consecutive Working Days Flag:** This trade schedules **{selected_d1}** for **{max_s1} consecutive working days** ({over_w1[0][0]} to {over_w1[0][1]}), exceeding the 6-day consecutive limit!"
                    )
                if effective_partner != OPEN_SHIFTS_KEY:
                    max_s2, over_w2 = _evaluate_driver_consecutive_streak(
                        effective_partner,
                        blocks_list,
                        target_block_week_of=target_block_id,
                        extra_work_days_in_target=[d1_day],
                        removed_work_days_in_target=[d2_day],
                    )
                    if max_s2 > MAX_CONSECUTIVE_DAYS_LIMIT and over_w2:
                        st.warning(
                            f"🚨 **>6 Consecutive Working Days Flag:** This trade schedules **{effective_partner}** for **{max_s2} consecutive working days** ({over_w2[0][0]} to {over_w2[0][1]}), exceeding the 6-day consecutive limit!"
                        )

            n_col1, n_col2 = st.columns([2.2, 1.0])
            with n_col1:
                notes_val = st.text_input(
                    "Reason / Dispatch Notes (Optional)",
                    placeholder="e.g., Dental appointment on Tuesday / giving shift to teammate",
                    key=f"swap_form_notes_{target_block_id}_{selected_d1}_{effective_partner}_{open_mode}",
                )
            with n_col2:
                st.write("")
                submit_btn_label = (
                    f"🎁 Give Shift to {effective_partner}"
                    if open_mode == "giveaway"
                    else "📨 Submit Shift Request"
                )
                has_same_day_conflict = bool(same_day_conflicts)
                missing_required_slot = (
                    open_mode != "pickup" and chosen_d1_slot is None
                ) or (open_mode != "giveaway" and chosen_d2_slot is None)
                submit_swap_btn = st.button(
                    submit_btn_label,
                    type="primary",
                    width="stretch",
                    disabled=(not can_submit_as_d1)
                    or db_degraded
                    or has_same_day_conflict
                    or missing_required_slot,
                    key="btn_submit_swap_request",
                )

            if submit_swap_btn:
                if not _can_submit_for_driver(selected_d1, auth_ctx):
                    st.error(
                        f"Verify your personal Driver PIN for {selected_d1} before submitting."
                    )
                elif has_same_day_conflict:
                    st.error(same_day_conflicts[0])
                elif open_mode == "giveaway" and chosen_d1_slot is None:
                    st.error(f"Please select a shift for {selected_d1} to give away.")
                elif open_mode != "giveaway" and chosen_d2_slot is None:
                    st.error("Please select a valid target shift slot.")
                elif open_mode == "swap" and chosen_d1_slot is None:
                    st.error(f"Please select a shift for {selected_d1} to swap.")
                else:
                    if not is_manager:
                        rate_ok, rate_msg = _check_swap_submission_rate_limit()
                        if not rate_ok:
                            st.error(rate_msg)
                            return
                    try:
                        # Explicitly resolve the selected schedule block's `week1_start.isoformat()`
                        week_of_iso = str(
                            (
                                chosen_d1_slot.get("week_of")
                                if (
                                    open_mode in ("swap", "giveaway") and chosen_d1_slot
                                )
                                else None
                            )
                            or (
                                chosen_d2_slot.get("week_of")
                                if chosen_d2_slot
                                else None
                            )
                            or active_block_cd.week1_start.isoformat()
                        )
                        if open_mode == "pickup" and chosen_d2_slot is not None:
                            payload = SwapRequestCreatePayload(
                                weekOf=week_of_iso,
                                driver1=selected_d1,
                                driver2=OPEN_SHIFTS_KEY,
                                driver1DayIdx=None,
                                driver1Day="Pick Up Only (No Shift Given Up)",
                                driver1Shift="Extra Shift Pickup",
                                driver1Vehicle="",
                                driver2DayIdx=int(chosen_d2_slot["day_idx"]),
                                driver2Day=str(chosen_d2_slot["day_str"]),
                                driver2Shift=str(chosen_d2_slot["shift"]),
                                driver2Vehicle=str(chosen_d2_slot["vehicle"]),
                                openShiftRequestMode="pickup",
                                notes=notes_val.strip(),
                                status="Pending",
                            )
                        elif open_mode == "giveaway" and chosen_d1_slot is not None:
                            payload = SwapRequestCreatePayload(
                                weekOf=week_of_iso,
                                driver1=selected_d1,
                                driver2=effective_partner,
                                driver1DayIdx=int(chosen_d1_slot["day_idx"]),
                                driver1Day=str(chosen_d1_slot["day_str"]),
                                driver1Shift=str(chosen_d1_slot["shift"]),
                                driver1Vehicle=str(chosen_d1_slot["vehicle"]),
                                driver2DayIdx=None,
                                driver2Day=f"Covers {chosen_d1_slot['day_str']}",
                                driver2Shift=f"Take Over {chosen_d1_slot['shift']}",
                                driver2Vehicle=str(chosen_d1_slot["vehicle"]),
                                openShiftRequestMode="giveaway",
                                notes=notes_val.strip(),
                                status="Pending",
                            )
                        elif chosen_d1_slot is not None and chosen_d2_slot is not None:
                            payload = SwapRequestCreatePayload(
                                weekOf=week_of_iso,
                                driver1=selected_d1,
                                driver2=effective_partner,
                                driver1DayIdx=int(chosen_d1_slot["day_idx"]),
                                driver1Day=str(chosen_d1_slot["day_str"]),
                                driver1Shift=str(chosen_d1_slot["shift"]),
                                driver1Vehicle=str(chosen_d1_slot["vehicle"]),
                                driver2DayIdx=int(chosen_d2_slot["day_idx"]),
                                driver2Day=str(chosen_d2_slot["day_str"]),
                                driver2Shift=str(chosen_d2_slot["shift"]),
                                driver2Vehicle=str(chosen_d2_slot["vehicle"]),
                                openShiftRequestMode="swap",
                                notes=notes_val.strip(),
                                status="Pending",
                            )
                        else:
                            st.error(
                                "Please select valid shift slots before submitting."
                            )
                            return

                        submit_res = run_async(
                            _execute_swap_submit(payload, auth_context=auth_ctx)
                        )
                        email_res = _notify_on_new_driver_request(
                            submit_res.request,
                            blocks_list,
                            **_snapshot_email_runtime_context(),
                        )
                        _record_swap_submission()
                        _sync_session_schedule_from_db(auth_context=auth_ctx)
                        action_sym = "🎁 ➔" if open_mode == "giveaway" else "⇄"
                        st.success(
                            f"Submitted request **{submit_res.id}** ({submit_res.request.driver1} {action_sym} {submit_res.request.driver2} for cycle `{week_of_iso}`) and notified {len(email_res.get('recipients', []))} recipient(s)!"
                        )
                        st.rerun()
                    except (
                        AuthorizationError,
                        SwapConflictError,
                        ValueError,
                        LookupError,
                    ) as exc:
                        st.error(f"Could not submit shift swap request: {exc}")
                    except (
                        SQLAlchemyError,
                        DatabaseConfigurationError,
                        OSError,
                        TimeoutError,
                        RuntimeError,
                    ):
                        logger.exception(
                            "Shift swap submission failed for %s.", selected_d1
                        )
                        st.error(
                            "Could not submit shift swap request due to a server error. Please try again."
                        )

    # --------------------------------------------------------------------------
    # Section B: Submitted Requests Log (Read-Only for Drivers; Actionable for Managers)
    # --------------------------------------------------------------------------
    if is_manager:
        with st.expander(
            "🚨 Mark a Scheduled Shift as CALLED OUT (Tracks Driver Call-Out + Optional Open Shift Broadcast)",
            expanded=True,
        ):
            st.caption(
                "Marks a driver's scheduled shift as **Called Out** so it still counts toward their scheduled shifts "
                "and logs a Call-Out in the **📊 Call-Out & Reliability Stats** tab."
            )
            hub_today = get_hub_today()
            default_co_blk_idx = find_default_block_index_for_date(
                blocks_list, hub_today
            )
            co_c0, co_c1, co_c2, co_c3 = st.columns([1.15, 1.15, 1.5, 1.2])
            with co_c0:
                co_blk_idx = st.selectbox(
                    "Schedule Block:",
                    options=list(range(len(blocks_list))),
                    index=default_co_blk_idx,
                    format_func=lambda i: (
                        f"B{i + 1}: {blocks_list[i][2].cycle_dates.window_summary}"
                    ),
                    key="mgr_callout_block_idx",
                )
            _co_blk_id, _, co_blk_res, _ = blocks_list[co_blk_idx]
            co_blk_iso = co_blk_res.cycle_dates.week1_start.isoformat()
            co_driver_names = [d.name for d in co_blk_res.driver_profiles]
            with co_c1:
                co_driver_sel = st.selectbox(
                    "Driver Calling Out:",
                    options=co_driver_names,
                    key="mgr_callout_driver_sel",
                )
            co_driver_slots = _get_entity_scheduled_slots(
                co_blk_res,
                co_driver_sel,
                mask_callout_names=False,
            )
            with co_c2:
                if co_driver_slots:
                    default_co_slot_idx = find_default_shift_index_for_date(
                        co_driver_slots,
                        hub_today,
                        lambda slot: slot.get("iso_date"),
                    )
                    co_slot_idx = st.selectbox(
                        f"Select {co_driver_sel}'s Scheduled Shift:",
                        options=list(range(len(co_driver_slots))),
                        index=default_co_slot_idx,
                        format_func=lambda i: str(co_driver_slots[i]["display"]),
                        key=f"mgr_callout_slot_sel_{co_blk_iso}_{co_driver_sel}",
                    )
                    chosen_co_slot = co_driver_slots[co_slot_idx]
                else:
                    st.info(f"{co_driver_sel} has no active shifts in this block.")
                    chosen_co_slot = None
            with co_c3:
                co_slot_mode = st.radio(
                    "Vehicle Slot Handling:",
                    options=["keep_marked", "vacate_open"],
                    format_func=lambda m: (
                        "🚨 Keep Slot Marked 'CALLED OUT' on Board"
                        if m == "keep_marked"
                        else "🟢 Vacate Van to OPEN SHIFT & Email Eligible Drivers"
                    ),
                    key="mgr_callout_slot_mode",
                )

            co_n1, co_n2 = st.columns([2.2, 1.0])
            with co_n1:
                co_reason_note = st.text_input(
                    "Call-Out Reason / Dispatch Notes (Optional):",
                    placeholder="e.g., Called out sick at 5:15 AM, family emergency...",
                    key="mgr_callout_notes_input",
                )
            with co_n2:
                st.write("")
                if (
                    st.button(
                        "🚨 Record Shift as CALLED OUT",
                        type="primary",
                        width="stretch",
                        disabled=(chosen_co_slot is None) or db_degraded,
                        key="btn_mgr_record_callout",
                    )
                    and chosen_co_slot is not None
                ):
                    try:
                        c_day_idx = int(chosen_co_slot["day_idx"])
                        c_veh_id = str(chosen_co_slot["vehicle"])
                        c_shf_key = str(chosen_co_slot["shift_key"])
                        vacate_bool = co_slot_mode == "vacate_open"
                        co_rec = run_async(
                            _execute_mark_slot_called_out(
                                day_idx=c_day_idx,
                                vehicle_id=c_veh_id,
                                shift=c_shf_key,
                                driver_name=co_driver_sel,
                                block_week_of=co_blk_iso,
                                vacate_to_open=vacate_bool,
                                notes=co_reason_note,
                                auth_context=auth_ctx,
                            )
                        )
                        updated_blocks = _sync_session_schedule_from_db(
                            auth_context=auth_ctx
                        )
                        refreshed_co_blk_res = next(
                            (b[2] for b in updated_blocks if b[0] == co_blk_iso),
                            co_blk_res,
                        )
                        if vacate_bool:
                            email_warning: str | None = None
                            co_email_blast: dict[str, Any] = {}
                            try:
                                co_email_blast = _notify_eligible_drivers_of_open_shift(
                                    refreshed_co_blk_res,
                                    day_idx=c_day_idx,
                                    vehicle_id=c_veh_id,
                                    raw_shift=c_shf_key,
                                    reason_context=f"Call-Out Coverage Needed ({co_driver_sel} called out)",
                                    blocks_list=updated_blocks,
                                    auth_context=auth_ctx,
                                    active_roster=list(
                                        st.session_state.get("drivers", [])
                                    ),
                                    **_snapshot_email_runtime_context(),
                                )
                            except (
                                ValueError,
                                OSError,
                                TimeoutError,
                                RuntimeError,
                                SQLAlchemyError,
                                DatabaseConfigurationError,
                            ):
                                logger.exception(
                                    "Call-out saved for %s on %s, but open-shift broadcast email failed.",
                                    co_driver_sel,
                                    co_rec.calendarDate,
                                )
                                email_warning = (
                                    f"Call-out saved for **{co_driver_sel}** on **{co_rec.calendarDate}** and slot vacated to OPEN, "
                                    "but the open-shift alert email could not be sent."
                                )
                            if email_warning:
                                st.session_state[_MGR_SWAP_PORTAL_FLASH_WARNING_KEY] = (
                                    email_warning
                                )
                                st.warning(email_warning)
                                success_msg = (
                                    f"Recorded Call-Out for **{co_driver_sel}** on **{co_rec.calendarDate}** "
                                    f"(Van {c_veh_id}) and vacated slot to OPEN."
                                )
                            else:
                                elig_str = (
                                    ", ".join(
                                        co_email_blast.get("eligible_drivers", [])
                                    )
                                    or "None"
                                )
                                success_msg = (
                                    f"Recorded Call-Out for **{co_driver_sel}** on **{co_rec.calendarDate}** "
                                    f"(Van {c_veh_id}), vacated slot to OPEN, and emailed eligible drivers ({elig_str})!"
                                )
                            st.session_state[_MGR_SWAP_PORTAL_FLASH_SUCCESS_KEY] = (
                                success_msg
                            )
                            st.success(success_msg)
                        else:
                            success_msg = (
                                f"Marked **{co_driver_sel}** as **🚨 CALLED OUT** on "
                                f"**{co_rec.calendarDate}** ({c_shf_key}, Van {c_veh_id})!"
                            )
                            st.session_state[_MGR_SWAP_PORTAL_FLASH_SUCCESS_KEY] = (
                                success_msg
                            )
                            st.success(success_msg)
                        st.rerun()
                    except (AuthorizationError, ValueError, LookupError) as exc:
                        st.error(f"Could not record call-out: {exc}")
                    except (
                        SQLAlchemyError,
                        DatabaseConfigurationError,
                        OSError,
                        TimeoutError,
                        RuntimeError,
                    ):
                        logger.exception(
                            "Failed to record call-out for %s.", co_driver_sel
                        )
                        st.error(
                            "Could not record call-out due to a server error. Please try again."
                        )

        st.markdown("#### 🛠️ Manager Dispatch Tools & Request Approval Queue")
        with st.expander(
            "🟢 Post / Vacate a Vehicle Slot as OPEN SHIFT (Call-Outs / Unassigned Vans)",
            expanded=False,
        ):
            m_col0, m_col1, m_col2, m_col3, m_col4 = st.columns(
                [1.3, 1.3, 0.9, 0.9, 0.95]
            )
            with m_col0:
                mgr_open_blk_idx = st.selectbox(
                    "Schedule Block:",
                    options=list(range(len(blocks_list))),
                    format_func=lambda i: (
                        f"B{i + 1}: {blocks_list[i][2].cycle_dates.window_summary}"
                    ),
                    key="mgr_open_slot_block_idx",
                )
            _mgr_blk_id, _, mgr_blk_res, _ = blocks_list[mgr_open_blk_idx]
            mgr_blk_iso = mgr_blk_res.cycle_dates.week1_start.isoformat()
            day_map = {
                f"Day {idx}: {lbl} (W{wk}, {iso})": idx
                for idx, wk, lbl, iso in mgr_blk_res.cycle_dates.day_labels
            }
            with m_col1:
                open_day_lbl = st.selectbox(
                    "Select Day:",
                    options=list(day_map.keys()),
                    key="mgr_open_slot_day",
                )
            with m_col3:
                active_vids = (
                    [v.vehicle_id for v in mgr_blk_res.fleet if v.is_active]
                    or [v.vehicle_id for v in mgr_blk_res.fleet]
                    or ["—"]
                )
                open_vid = st.selectbox(
                    "Vehicle #:",
                    options=active_vids,
                    format_func=lambda vid: (
                        f"👥 Van {vid} (2-Crew)"
                        if _get_vehicle_crew_size(vid, result=mgr_blk_res) == 2
                        else f"Van {vid}"
                    ),
                    key="mgr_open_slot_vid",
                )
            with m_col2:
                shift_opts_for_open = (
                    [
                        "Morning",
                        f"Morning{SEAT_2_SUFFIX}",
                        "Afternoon",
                        f"Afternoon{SEAT_2_SUFFIX}",
                    ]
                    if _get_vehicle_crew_size(open_vid, result=mgr_blk_res) == 2
                    else ["Morning", "Afternoon"]
                )
                open_shf = st.selectbox(
                    "Shift Window / Seat:",
                    options=shift_opts_for_open,
                    format_func=lambda s: (
                        f"{s} (Seat 1)"
                        if (
                            s in ("Morning", "Afternoon")
                            and len(shift_opts_for_open) == 4
                        )
                        else s
                    ),
                    key="mgr_open_slot_shift",
                )
            with m_col4:
                st.write("")
                st.write("")
                if st.button(
                    "📌 Mark Slot as OPEN & Email Eligible Drivers",
                    width="stretch",
                    disabled=db_degraded or open_vid == "—",
                    key="btn_mgr_mark_open",
                ):
                    target_d_idx = day_map[open_day_lbl]
                    try:
                        run_async(
                            _execute_mark_slot_open(
                                target_d_idx,
                                open_vid,
                                open_shf,
                                block_week_of=mgr_blk_iso,
                                auth_context=auth_ctx,
                            )
                        )
                        updated_blocks = _sync_session_schedule_from_db(
                            auth_context=auth_ctx
                        )
                        refreshed_mgr_blk_res = next(
                            (b[2] for b in updated_blocks if b[0] == mgr_blk_iso),
                            mgr_blk_res,
                        )
                        email_warning_msg: str | None = None
                        open_email_blast: dict[str, Any] = {}
                        try:
                            open_email_blast = _notify_eligible_drivers_of_open_shift(
                                refreshed_mgr_blk_res,
                                day_idx=target_d_idx,
                                vehicle_id=open_vid,
                                raw_shift=open_shf,
                                reason_context="Manager vacated slot to OPEN SHIFT",
                                blocks_list=updated_blocks,
                                auth_context=auth_ctx,
                                active_roster=list(st.session_state.get("drivers", [])),
                                **_snapshot_email_runtime_context(),
                            )
                        except (
                            ValueError,
                            OSError,
                            TimeoutError,
                            RuntimeError,
                            SQLAlchemyError,
                            DatabaseConfigurationError,
                        ):
                            logger.exception(
                                "Marked slot open on %s (Day %s, Van %s %s), but open-shift broadcast email failed.",
                                mgr_blk_iso,
                                target_d_idx,
                                open_vid,
                                open_shf,
                            )
                            email_warning_msg = (
                                f"Marked Day {target_d_idx} {open_shf} (Van {open_vid}) as OPEN on `{mgr_blk_iso}`, "
                                "but the open-shift alert email could not be sent."
                            )
                        if email_warning_msg:
                            st.session_state[_MGR_SWAP_PORTAL_FLASH_WARNING_KEY] = (
                                email_warning_msg
                            )
                            st.warning(email_warning_msg)
                            success_msg = f"Marked Day {target_d_idx} {open_shf} (Van {open_vid}) as OPEN on `{mgr_blk_iso}`."
                        else:
                            elig_names = (
                                ", ".join(open_email_blast.get("eligible_drivers", []))
                                or "None"
                            )
                            success_msg = (
                                f"Marked Day {target_d_idx} {open_shf} (Van {open_vid}) as OPEN on `{mgr_blk_iso}` "
                                f"and emailed eligible off-duty drivers ({elig_names})!"
                            )
                        st.session_state[_MGR_SWAP_PORTAL_FLASH_SUCCESS_KEY] = (
                            success_msg
                        )
                        st.success(success_msg)
                        st.rerun()
                    except (AuthorizationError, ValueError, LookupError) as exc:
                        st.error(f"Could not mark slot as open: {exc}")
                    except (
                        SQLAlchemyError,
                        DatabaseConfigurationError,
                        OSError,
                        TimeoutError,
                        RuntimeError,
                    ):
                        logger.exception("Failed to mark slot open on %s.", mgr_blk_iso)
                        st.error(
                            "Could not mark slot as open due to a server error. Please try again."
                        )

        with st.expander(
            "📧 Email Alert Center: Broadcast Open Shifts, View Sent Log & Configure SMTP",
            expanded=False,
        ):
            em_tab_blast, em_tab_log, em_tab_cfg = st.tabs(
                [
                    "📣 Broadcast Open Shift Email Alert",
                    f"📬 Sent Email Activity Log ({len(st.session_state.get('email_dispatch_log', []))})",
                    "⚙️ SMTP & Driver Email Settings",
                ]
            )
            with em_tab_blast:
                st.caption(
                    "Select any open vehicle slot across your published schedule blocks to email all eligible, available off-duty drivers (automatically filtering out drivers who would exceed 6 consecutive working days)."
                )
                b_col1, b_col2 = st.columns([1.1, 1.9])
                with b_col1:
                    blast_blk_idx = st.selectbox(
                        "Published Block:",
                        options=list(range(len(blocks_list))),
                        format_func=lambda i: (
                            f"B{i + 1}: {blocks_list[i][2].cycle_dates.window_summary}"
                        ),
                        key="email_blast_blk_idx",
                    )
                _, _, blast_res, _ = blocks_list[blast_blk_idx]
                blast_blk_iso = blast_res.cycle_dates.week1_start.isoformat()
                open_slots_for_blast = _get_entity_scheduled_slots(
                    blast_res,
                    OPEN_SHIFTS_KEY,
                    mask_callout_names=False,
                )
                with b_col2:
                    if not open_slots_for_blast:
                        st.info(
                            "No open shifts currently in this block. Use 'Post / Vacate a Vehicle Slot as OPEN SHIFT' above to create one."
                        )
                        chosen_blast_slot = None
                    else:
                        blast_slot_idx = st.selectbox(
                            "Select Open Shift to Broadcast via Email:",
                            options=list(range(len(open_slots_for_blast))),
                            format_func=lambda i: str(
                                open_slots_for_blast[i]["display"]
                            ),
                            key=f"email_blast_slot_select_{blast_blk_iso}",
                        )
                        chosen_blast_slot = open_slots_for_blast[blast_slot_idx]

                if chosen_blast_slot is not None:
                    b_day = int(chosen_blast_slot["day_idx"])
                    b_shf = str(chosen_blast_slot["raw_shift"])
                    b_veh = str(chosen_blast_slot["vehicle"])
                    blast_email_snap = _snapshot_email_runtime_context()
                    active_roster_snap = list(st.session_state.get("drivers", []))
                    elig_list = _find_eligible_drivers_for_open_shift(
                        blast_res,
                        day_idx=b_day,
                        raw_shift=b_shf,
                        match_shift_type_only=True,
                        blocks_list=blocks_list,
                        vehicle_id=b_veh,
                        active_roster=active_roster_snap,
                        custom_driver_emails=blast_email_snap["custom_driver_emails"],
                    )
                    safe_names = [
                        f"{d.name} ({em})" for d, em, ex6 in elig_list if not ex6
                    ]
                    flagged_names = [
                        f"{d.name} (⚠️ >6 Consec Days)" for d, _, ex6 in elig_list if ex6
                    ]
                    st.markdown(
                        f"**Eligible Off-Duty {b_shf} Drivers (≤6 Consecutive Days):** "
                        + (", ".join(safe_names) if safe_names else "None")
                    )
                    if flagged_names:
                        st.caption(
                            f"Excluded due to >6 consecutive working days guardrail: {', '.join(flagged_names)}"
                        )

                    custom_blast_note = st.text_input(
                        "Optional Custom Message to Include in Email:",
                        placeholder="e.g., Urgent coverage needed for Thursday morning route",
                        key=f"email_blast_custom_note_{blast_blk_iso}_{b_day}_{b_veh}_{b_shf}",
                    )
                    blast_hub_today = get_hub_today()
                    blast_slot_iso = str(chosen_blast_slot.get("iso_date") or "")[:10]
                    is_past_blast_slot = False
                    if blast_slot_iso:
                        try:
                            is_past_blast_slot = (
                                date.fromisoformat(blast_slot_iso) < blast_hub_today
                            )
                        except ValueError:
                            is_past_blast_slot = False
                    if is_past_blast_slot:
                        st.warning(
                            f"⚠️ Past-date open shifts ({blast_slot_iso}) cannot be broadcast by email "
                            f"(today is {blast_hub_today.isoformat()})."
                        )
                    if st.button(
                        "📧 Send Open Shift Email Alert Now",
                        type="primary",
                        disabled=db_degraded or is_past_blast_slot,
                        key=f"btn_send_open_blast_{blast_blk_iso}_{b_day}_{b_veh}_{b_shf}",
                    ):
                        try:
                            blast_out = _notify_eligible_drivers_of_open_shift(
                                blast_res,
                                day_idx=b_day,
                                vehicle_id=b_veh,
                                raw_shift=b_shf,
                                reason_context=custom_blast_note.strip()
                                or "Manager Open Shift Broadcast",
                                blocks_list=blocks_list,
                                auth_context=auth_ctx,
                                active_roster=active_roster_snap,
                                **blast_email_snap,
                            )
                            log_entry = blast_out.get("log_entry")
                            delivery_status = (
                                str(
                                    blast_out.get("delivery_status")
                                    or (
                                        log_entry.get("delivery_status")
                                        if isinstance(log_entry, Mapping)
                                        else None
                                    )
                                    or blast_out.get("mode")
                                    or ""
                                )
                                .strip()
                                .lower()
                            )
                            if delivery_status == "error" or (
                                not delivery_status
                                and blast_out.get("error")
                                and not blast_out.get("sent")
                            ):
                                st.error(
                                    f"Open Shift email broadcast failed ({blast_out.get('error') or 'delivery error'})."
                                )
                            elif delivery_status == "skipped":
                                st.warning(
                                    f"Open Shift email broadcast skipped ({blast_out.get('error') or 'no eligible recipients'})."
                                )
                            elif delivery_status == "prepared":
                                st.info(
                                    f"Prepared Open Shift email alert for {len(blast_out.get('recipients', []))} recipient(s) "
                                    f"({', '.join(blast_out.get('eligible_drivers', []))}) — open Sent Email Activity Log or configure SMTP App Password to auto-send."
                                )
                            else:
                                st.success(
                                    f"Dispatched Open Shift email alert to {len(blast_out.get('recipients', []))} recipient(s) ({', '.join(blast_out.get('eligible_drivers', []))})!"
                                )
                                st.rerun()
                        except (AuthorizationError, ValueError, LookupError) as exc:
                            st.error(f"Could not send open-shift email alert: {exc}")
                        except (
                            SQLAlchemyError,
                            DatabaseConfigurationError,
                            OSError,
                            TimeoutError,
                            RuntimeError,
                        ):
                            logger.exception(
                                "Open shift email broadcast failed for %s.",
                                blast_blk_iso,
                            )
                            st.error(
                                "Could not send open-shift email alert right now. Please try again."
                            )

            with em_tab_log:
                logs = st.session_state.get("email_dispatch_log", [])
                if not logs:
                    st.info(
                        "No emails dispatched yet. Submitting requests, approving requests, or posting open shifts will log all email notifications here."
                    )
                else:
                    latest_item = logs[0]
                    g_url = str(latest_item.get("gmail_url", "") or "")
                    m_url = str(latest_item.get("mailto_url", "") or "")
                    safe_links: list[str] = []
                    if _is_safe_external_url(g_url):
                        safe_links.append(
                            f"[📨 Open Latest Email in Gmail Web Compose]({g_url})"
                        )
                    if _is_safe_external_url(m_url):
                        safe_links.append(
                            f"[✉️ Open in Default Email App (`mailto:`)]({m_url})"
                        )
                    if safe_links:
                        st.markdown(
                            "**Latest Notification Quick-Send Fallback:** "
                            + " &nbsp;|&nbsp; ".join(safe_links)
                        )
                    log_df = pd.DataFrame(
                        [
                            {
                                "Time": item["timestamp"],
                                "Category": item["category"],
                                "Subject": item["subject"],
                                "Recipients": ", ".join(item["recipients"]),
                                "Delivery Status": item["delivery"],
                            }
                            for item in logs
                        ]
                    )
                    st.dataframe(log_df, width="stretch", hide_index=True)
                    with st.expander(
                        "🔍 Inspect Latest Email Message Body", expanded=False
                    ):
                        st.code(latest_item["body"], language="text")

            with em_tab_cfg:
                cur_smtp = _get_smtp_configuration()
                st.info(
                    "💡 **How to Enable Automatic Background Emails with Gmail:**\n"
                    "1. Keep **SMTP Host** as `smtp.gmail.com` and **Port** as `587` (STARTTLS) or `465` (SSL).\n"
                    "2. Enter your dispatch email address (e.g., `dispatch.lead@example.com`) as **SMTP Username**.\n"
                    "3. Enter a 16-character **Google App Password** (created at `myaccount.google.com/apppasswords`) in **SMTP App Password** and click **💾 Save SMTP Settings to PostgreSQL**."
                )
                with st.form("swap_portal_smtp_cfg_form", clear_on_submit=True):
                    s_c1, s_c2, s_c3 = st.columns([1.3, 0.7, 1.0])
                    with s_c1:
                        smtp_h = st.text_input(
                            "SMTP Host:",
                            value=cur_smtp["host"],
                            placeholder="smtp.gmail.com",
                            key="ui_smtp_host",
                        )
                    with s_c2:
                        smtp_p = st.number_input(
                            "SMTP Port (587 or 465):",
                            min_value=1,
                            max_value=65535,
                            value=int(cur_smtp["port"]),
                            key="ui_smtp_port",
                        )
                    with s_c3:
                        smtp_f = st.text_input(
                            "From Email:",
                            value=cur_smtp["from_email"],
                            placeholder="dispatch.lead@example.com",
                            key="ui_smtp_from",
                        )
                    s_c4, s_c5 = st.columns(2)
                    with s_c4:
                        smtp_u = st.text_input(
                            "SMTP Username (Email Address):",
                            value=cur_smtp["user"],
                            placeholder="dispatch.lead@example.com",
                            key="ui_smtp_user",
                        )
                    with s_c5:
                        smtp_pw = st.text_input(
                            "SMTP App Password (leave blank to keep existing):",
                            value="",
                            type="password",
                            placeholder="Enter new 16-char App Password to update",
                            key="ui_smtp_pw",
                        )
                    pw_configured = bool(cur_smtp.get("password"))
                    st.caption(
                        "🔐 SMTP App Password status: **Configured** (secret never prefilled into browser)"
                        if pw_configured
                        else "🔐 SMTP App Password status: **Not configured**"
                    )

                    btn_s1, btn_s2 = st.columns(2)
                    with btn_s1:
                        save_smtp_clicked = st.form_submit_button(
                            "💾 Save SMTP Settings to PostgreSQL",
                            type="primary",
                            width="stretch",
                            disabled=db_degraded,
                        )
                    with btn_s2:
                        test_smtp_clicked = st.form_submit_button(
                            "🧪 Save & Send Test Email Now",
                            width="stretch",
                            disabled=db_degraded,
                        )

                if save_smtp_clicked:
                    new_smtp_dict = {
                        "host": smtp_h.strip() or "smtp.gmail.com",
                        "port": int(smtp_p),
                        "user": smtp_u.strip(),
                        "from_email": smtp_f.strip() or smtp_u.strip(),
                    }
                    try:
                        saved_cfg = run_async(
                            save_smtp_configuration(
                                new_smtp_dict,
                                auth_context=auth_ctx,
                            )
                        )
                        st.session_state["persisted_smtp_config"] = dict(saved_cfg)
                        if smtp_pw.strip():
                            st.session_state["smtp_password"] = smtp_pw.strip()
                        st.success(
                            "Saved SMTP configuration permanently to PostgreSQL!"
                        )
                    except (AuthorizationError, ValueError) as exc:
                        st.error(str(exc))
                    except (
                        SQLAlchemyError,
                        DatabaseConfigurationError,
                        OSError,
                        TimeoutError,
                        RuntimeError,
                    ):
                        logger.exception("Failed to save SMTP configuration.")
                        st.error(
                            "Unable to save SMTP configuration right now. Please try again."
                        )
                elif test_smtp_clicked:
                    new_smtp_dict = {
                        "host": smtp_h.strip() or "smtp.gmail.com",
                        "port": int(smtp_p),
                        "user": smtp_u.strip(),
                        "from_email": smtp_f.strip() or smtp_u.strip(),
                    }
                    try:
                        saved_cfg = run_async(
                            save_smtp_configuration(
                                new_smtp_dict,
                                auth_context=auth_ctx,
                            )
                        )
                        st.session_state["persisted_smtp_config"] = dict(saved_cfg)
                        if smtp_pw.strip():
                            st.session_state["smtp_password"] = smtp_pw.strip()
                    except (AuthorizationError, ValueError) as exc:
                        st.error(str(exc))
                        return
                    except (
                        SQLAlchemyError,
                        DatabaseConfigurationError,
                        OSError,
                        TimeoutError,
                        RuntimeError,
                    ):
                        logger.exception(
                            "Failed to save SMTP configuration before test send."
                        )
                        st.error(
                            "Unable to save SMTP configuration right now. Please try again."
                        )
                        return
                    test_recip = (
                        smtp_u.strip()
                        or st.session_state.get("authenticated_manager_email")
                        or DEFAULT_DESIGNATED_MANAGER_EMAILS[0]
                    )
                    sent_pacific = datetime.now(PACIFIC_TZ).strftime(
                        "%Y-%m-%d %H:%M:%S %Z"
                    )
                    test_email_snap = _snapshot_email_runtime_context()
                    try:
                        test_res = _send_hub_email_notification(
                            recipients=[test_recip],
                            subject="✅ Fleet Hub Scheduler — Test Email Notification",
                            body=(
                                "This is a live test email from your Fleet Hub Driver Scheduling & Shift Swap Portal.\n\n"
                                f"SMTP Host: {new_smtp_dict['host']}:{new_smtp_dict['port']}\n"
                                f"Sent At: {sent_pacific}\n"
                            ),
                            category="SMTP Test",
                            persisted_smtp_config=saved_cfg,
                            ephemeral_smtp_password=test_email_snap[
                                "ephemeral_smtp_password"
                            ],
                        )
                    except (ValueError, OSError, TimeoutError, RuntimeError):
                        logger.exception("Failed to dispatch SMTP test email.")
                        st.error(
                            "Unable to send test email right now. Please check your SMTP settings and try again."
                        )
                        return
                    if test_res.get("sent"):
                        st.success(
                            f"✅ Test email delivered via SMTP to **{test_recip}**!"
                        )
                    else:
                        g_fallback = str(test_res.get("gmail_url", "") or "")
                        fallback_md = (
                            f" — You can also [📨 Click Here to Send via Gmail Web]({g_fallback})."
                            if _is_safe_external_url(g_fallback)
                            else "."
                        )
                        st.warning(
                            f"⚠️ Automatic SMTP send returned: `{test_res.get('error')}`{fallback_md}"
                        )
    else:
        st.markdown("#### 📋 Submitted Shift Swap, Open Shift & Time-Off Requests")

    q_col1, q_col2, q_col3, q_col4 = st.columns([0.95, 1.1, 1.25, 0.7])
    with q_col1:
        queue_status_filter = st.selectbox(
            "Filter by Status",
            options=["ALL", "Pending", "Approved", "Declined"],
            key="swap_queue_status_filter",
        )
    with q_col2:
        block_filter_opts = ["ALL"] + [b[0] for b in blocks_list]
        queue_block_filter = st.selectbox(
            "Filter by Schedule Block",
            options=block_filter_opts,
            format_func=lambda w: (
                "All Schedule Blocks"
                if w == "ALL"
                else block_label_by_week_of.get(w, f"Week of {w}")
            ),
            key="swap_queue_block_filter",
        )
    with q_col3:
        queue_search = st.text_input(
            "Search Driver, Van, or Day",
            placeholder="e.g., Alex, OPEN SHIFTS, Van 103...",
            key="swap_queue_search_input",
        )
    with q_col4:
        st.write("")
        st.write("")
        if st.button(
            "🔄 Refresh Queue",
            width="stretch",
            disabled=db_degraded,
            key="btn_refresh_swap_queue",
        ):
            try:
                _sync_session_schedule_from_db(auth_context=auth_ctx)
                st.rerun()
            except (
                SQLAlchemyError,
                DatabaseConfigurationError,
                OSError,
                TimeoutError,
                RuntimeError,
            ):
                logger.exception("Failed to refresh swap queue from database.")
                st.warning(
                    "Unable to refresh swap queue right now. Please try again in a moment."
                )

    if db_degraded:
        st.warning(
            "Database connection is currently degraded. Submitted swap requests cannot be loaded "
            "and write actions are temporarily disabled."
        )
        return

    try:
        all_swap_requests: list[SwapRequestResponse] = run_async(
            _execute_list_swaps(
                status_filter=None,
                week_of=None,
                auth_context=auth_ctx,
            )
        )
    except (
        SQLAlchemyError,
        DatabaseConfigurationError,
        OSError,
        TimeoutError,
        RuntimeError,
    ):
        logger.exception("Failed to load swap requests queue.")
        st.warning(
            "Unable to load submitted swap requests right now. Please try refreshing in a moment."
        )
        return
    swap_list: list[SwapRequestResponse] = list(all_swap_requests)
    if queue_status_filter != "ALL":
        swap_list = [r for r in swap_list if r.status == queue_status_filter]
    if queue_block_filter != "ALL":
        swap_list = [r for r in swap_list if r.weekOf == queue_block_filter]
    if queue_search.strip():
        q_low = queue_search.strip().lower()
        swap_list = [
            r
            for r in swap_list
            if q_low in r.id.lower()
            or q_low in r.driver1.lower()
            or q_low in r.driver2.lower()
            or q_low in (r.driver1Day or "").lower()
            or q_low in (r.driver2Day or "").lower()
            or q_low in _redact_swap_notes_for_viewer(r, auth_ctx).lower()
        ]

    if not swap_list:
        st.info("No shift swap or open-shift requests match the current filter.")
        return

    queue_rows = []
    consec_flags_by_id: dict[str, str | None] = {}
    qual_flags_by_id: dict[str, str | None] = {}
    wa_flags_by_id: dict[str, list[str]] = {}
    elig_summary_by_id: dict[str, str] = {}
    can_approve_by_id: dict[str, bool] = {}
    queue_hub_today = get_hub_today()
    queue_session_roster = list(st.session_state.get("drivers") or [])
    raw_arch_map = st.session_state.get("archive_snapshots_map")
    queue_archive_map = raw_arch_map if isinstance(raw_arch_map, Mapping) else None
    raw_qual_map = st.session_state.get("driver_two_person_qualified")
    queue_qual_map = raw_qual_map if isinstance(raw_qual_map, Mapping) else None
    for r in swap_list:
        status_badge = (
            "✅ Approved"
            if r.status == "Approved"
            else ("❌ Declined" if r.status == "Declined" else "⏳ Pending")
        )
        cycle_disp = block_label_by_week_of.get(r.weekOf, f"Cycle {r.weekOf}")
        is_live_blk, can_approve_req, elig_label = _evaluate_queue_request_eligibility(
            r,
            all_swap_requests,
            blocks_list,
            hub_today=queue_hub_today,
            session_drivers=queue_session_roster,
            archive_snapshots_map=queue_archive_map,
            driver_two_person_qualified=queue_qual_map,
        )
        can_approve_by_id[r.id] = can_approve_req
        elig_summary_by_id[r.id] = elig_label
        if is_live_blk:
            c_flag = _check_swap_request_consecutive_flag(r, blocks_list)
            q_flag = _check_swap_request_qualification_flag(r, blocks_list)
            wa_flags = (
                _collect_request_window_and_availability_warnings(
                    r, blocks_list, session_drivers=queue_session_roster
                )
                if is_manager
                else []
            )
            qual_cell = q_flag if q_flag else "✅ Qualified / Solo OK"
            consec_cell = f"🚨 {c_flag}" if c_flag else "✅ ≤6 Days OK"
        else:
            c_flag = None
            q_flag = None
            wa_flags = []
            qual_cell = "— (Archived / Not Live)"
            consec_cell = "— (Archived / Not Live)"
        consec_flags_by_id[r.id] = c_flag
        qual_flags_by_id[r.id] = q_flag
        wa_flags_by_id[r.id] = wa_flags

        row_dict: dict[str, Any] = {
            "ID": r.id,
            "Status": status_badge,
            "Schedule Block": cycle_disp,
            "Type": (
                "🏖️ Time Off / PTO"
                if _is_time_off_request(r.driver2, r.notes)
                else (
                    "🎁 Shift Giveaway"
                    if _is_shift_giveaway_request(r)
                    else (
                        "➕ Open Pickup"
                        if r.openShiftRequestMode == "pickup"
                        else "🔄 Shift Trade"
                    )
                )
            ),
            "Requesting Driver": f"{r.driver1} • {r.driver1Day} ({r.driver1Shift}"
            + (f", Van {r.driver1Vehicle})" if r.driver1Vehicle else ")"),
            "Target Shift / Partner": f"{r.driver2} • {r.driver2Day} ({r.driver2Shift}"
            + (f", Van {r.driver2Vehicle})" if r.driver2Vehicle else ")"),
            "2-Person Qualification Check": qual_cell,
            "Consecutive Days Check": consec_cell,
        }
        if is_manager:
            row_dict["Shift Window & Availability"] = (
                "— (Archived / Not Live)"
                if not is_live_blk
                else (" • ".join(wa_flags) if wa_flags else "✅ Aligned & Available")
            )
            row_dict["Live Eligibility / Staleness"] = elig_label
        row_dict["Notes"] = _redact_swap_notes_for_viewer(r, auth_ctx)
        row_dict["Submitted"] = r.submittedAt
        queue_rows.append(row_dict)

    queue_df = pd.DataFrame(queue_rows)
    st.dataframe(
        _style_swap_queue_dataframe(queue_df),
        width="stretch",
        hide_index=True,
    )

    # Manager-Only Action Controls
    if is_manager:
        st.markdown("##### ⚡ Execute Manager Decision (Approve / Decline)")
        act_col1, act_col2, act_col3, act_col4 = st.columns([2.2, 1.0, 1.0, 1.0])
        req_map = {r.id: r for r in swap_list}
        with act_col1:
            selected_req_id = st.selectbox(
                "Select Request to Review:",
                options=list(req_map.keys()),
                format_func=lambda rid: (
                    f"{rid} [{req_map[rid].status} • {req_map[rid].weekOf}] — {req_map[rid].driver1} "
                    f"{'➔' if _is_shift_giveaway_request(req_map[rid]) else '⇄'} {req_map[rid].driver2} "
                    f"({req_map[rid].driver1Day if _is_shift_giveaway_request(req_map[rid]) else req_map[rid].driver2Day}, "
                    f"Van {(req_map[rid].driver1Vehicle if _is_shift_giveaway_request(req_map[rid]) else req_map[rid].driver2Vehicle) or 'Auto'})"
                    + (
                        f" [{qual_flags_by_id[rid]}]"
                        if qual_flags_by_id.get(rid)
                        else ""
                    )
                    + (
                        f" 🚨 [{consec_flags_by_id[rid]}]"
                        if consec_flags_by_id[rid]
                        else ""
                    )
                ),
                key="swap_manager_target_id",
            )
        if qual_flags_by_id.get(selected_req_id):
            st.error(
                f"**{qual_flags_by_id[selected_req_id]}** (Request `{selected_req_id}`)"
            )
        if consec_flags_by_id.get(selected_req_id):
            st.warning(
                f"🚨 **>6 Consecutive Working Days Guardrail on {selected_req_id}:** {consec_flags_by_id[selected_req_id]}"
            )
        for wa_q_warn in wa_flags_by_id.get(selected_req_id, []):
            st.warning(f"⚠️ **{wa_q_warn}** (Request `{selected_req_id}`)")
        selected_req = req_map[selected_req_id]
        can_approve_selected = can_approve_by_id.get(selected_req_id, False)
        if selected_req.status == "Pending" and not can_approve_selected:
            st.warning(
                f"⚠️ **Cannot Approve `{selected_req_id}`:** {elig_summary_by_id.get(selected_req_id, 'Stale or non-live request')}. "
                "Use **❌ Decline** to clear it from the queue."
            )
        can_reset_pending = selected_req.status == "Approved"
        with act_col2:
            st.write("")
            st.write("")
            approve_clicked = st.button(
                "✅ Approve & Apply",
                type="primary",
                width="stretch",
                disabled=db_degraded or (not can_approve_selected),
                key=f"btn_approve_swap_req_{selected_req_id}",
            )
        with act_col3:
            st.write("")
            st.write("")
            decline_clicked = st.button(
                "❌ Decline",
                width="stretch",
                disabled=db_degraded,
                key=f"btn_decline_swap_req_{selected_req_id}",
            )
        with act_col4:
            st.write("")
            st.write("")
            pending_clicked = st.button(
                "⏳ Reset Pending",
                width="stretch",
                disabled=db_degraded or (not can_reset_pending),
                key=f"btn_pending_swap_req_{selected_req_id}",
            )

        if approve_clicked or decline_clicked or pending_clicked:
            new_status_val: Literal["Pending", "Approved", "Declined"] = (
                "Approved"
                if approve_clicked
                else ("Declined" if decline_clicked else "Pending")
            )
            status_payload = SwapStatusUpdatePayload(status=new_status_val)
            try:
                status_email_snap = _snapshot_email_runtime_context()
                mut_res = run_async(
                    _execute_swap_status_update(
                        selected_req_id,
                        status_payload,
                        auth_context=auth_ctx,
                        allow_revert=bool(pending_clicked and can_reset_pending),
                        persisted_smtp_config=status_email_snap["persisted_smtp_config"]
                        or None,
                        ephemeral_smtp_password=status_email_snap[
                            "ephemeral_smtp_password"
                        ],
                    )
                )
                req_obj = mut_res.request

                # Sync session cache once from PostgreSQL BEFORE any email helper
                # runs so that `st.session_state.schedule_result` and `stacked_blocks_raw`
                # hold the post-mutation DB state and cannot be overwritten by stale state.
                updated_blocks = _sync_session_schedule_from_db(auth_context=auth_ctx)
                target_b_res = next(
                    (b[2] for b in updated_blocks if b[0] == req_obj.weekOf),
                    st.session_state.schedule_result,
                )

                # If an approved Time-Off / Swap into OPEN SHIFTS vacated a shift, email eligible off-duty drivers!
                broadcast_failed_slots: list[str] = []
                if new_status_val == "Approved":
                    post_email_snap = _snapshot_email_runtime_context()
                    post_active_roster = list(st.session_state.get("drivers", []))
                    if _is_time_off_request(req_obj, req_obj.notes):
                        _, vac_map = _extract_pto_days_and_slots(req_obj)
                        for v_day_idx, (v_shf, v_vid) in vac_map.items():
                            try:
                                _notify_eligible_drivers_of_open_shift(
                                    target_b_res,
                                    day_idx=v_day_idx,
                                    vehicle_id=v_vid,
                                    raw_shift=v_shf,
                                    reason_context=f"Vacated via approved Time-Off ({req_obj.id})",
                                    blocks_list=updated_blocks,
                                    auth_context=auth_ctx,
                                    active_roster=post_active_roster,
                                    **post_email_snap,
                                )
                            except (
                                ValueError,
                                OSError,
                                TimeoutError,
                                RuntimeError,
                                SQLAlchemyError,
                                DatabaseConfigurationError,
                            ):
                                logger.exception(
                                    "Approved %s, but open-shift broadcast email failed for Day %s Van %s (%s).",
                                    req_obj.id,
                                    v_day_idx,
                                    v_vid,
                                    v_shf,
                                )
                                broadcast_failed_slots.append(
                                    f"Day {v_day_idx} Van {v_vid} {v_shf}"
                                )
                    elif (
                        is_open_shift_entity(req_obj.driver2)
                        and req_obj.openShiftRequestMode == "swap"
                        and req_obj.driver1DayIdx is not None
                        and req_obj.driver1Vehicle
                    ):
                        try:
                            _notify_eligible_drivers_of_open_shift(
                                target_b_res,
                                day_idx=int(req_obj.driver1DayIdx),
                                vehicle_id=req_obj.driver1Vehicle,
                                raw_shift=normalize_raw_shift(req_obj.driver1Shift),
                                reason_context=f"Vacated via approved shift move ({req_obj.id})",
                                blocks_list=updated_blocks,
                                auth_context=auth_ctx,
                                active_roster=post_active_roster,
                                **post_email_snap,
                            )
                        except (
                            ValueError,
                            OSError,
                            TimeoutError,
                            RuntimeError,
                            SQLAlchemyError,
                            DatabaseConfigurationError,
                        ):
                            logger.exception(
                                "Approved %s, but open-shift broadcast email failed for Day %s Van %s.",
                                req_obj.id,
                                req_obj.driver1DayIdx,
                                req_obj.driver1Vehicle,
                            )
                            broadcast_failed_slots.append(
                                f"Day {req_obj.driver1DayIdx} Van {req_obj.driver1Vehicle}"
                            )

                sched_msg = (
                    f" & updated live schedule block (`{mut_res.request.weekOf}`)"
                    if mut_res.scheduleUpdated
                    else ""
                )
                if broadcast_failed_slots:
                    warn_msg = (
                        f"Request **{mut_res.id}** was approved, but the open-shift broadcast email "
                        f"could not be sent ({', '.join(broadcast_failed_slots)})."
                    )
                    st.session_state[_MGR_SWAP_PORTAL_FLASH_WARNING_KEY] = warn_msg
                    st.warning(warn_msg)
                    success_msg = f"Request **{mut_res.id}** marked as **{mut_res.status}**{sched_msg}."
                else:
                    success_msg = (
                        f"Request **{mut_res.id}** marked as **{mut_res.status}**{sched_msg} "
                        "and email notifications dispatched!"
                    )
                st.session_state[_MGR_SWAP_PORTAL_FLASH_SUCCESS_KEY] = success_msg
                st.success(success_msg)
                st.rerun()
            except (
                AuthorizationError,
                SwapConflictError,
                ValueError,
                LookupError,
            ) as exc:
                st.error(f"Failed to update status for {selected_req_id}: {exc}")
            except (
                SQLAlchemyError,
                DatabaseConfigurationError,
                OSError,
                TimeoutError,
                RuntimeError,
            ):
                logger.exception(
                    "Failed to update swap status for %s.", selected_req_id
                )
                st.error(
                    f"Failed to update status for {selected_req_id} due to a server error."
                )
