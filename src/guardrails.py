from __future__ import annotations
import datetime as dt
from datetime import date
import re
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Set, Tuple
import streamlit as st
from src.database import SwapRequest
from src.models import (
    MAX_CONSECUTIVE_DAYS_LIMIT,
    TIME_OFF_PARTNER_KEY,
    ScheduleResult,
    _get_vehicle_crew_size,
    _is_driver_two_person_qualified,
    _is_open_or_unassigned_cell,
    _normalize_shift_preserving_seat,
    _parse_shift_and_seat,
    is_open_shift_entity,
    normalize_driver_name,
)

if TYPE_CHECKING:
    from src.swap_routes import SwapRequestResponse


def _is_shift_giveaway_request(
    req_or_driver2: Any,
    notes_val: Optional[str] = "",
    open_mode: Optional[str] = None,
) -> bool:
    """
    Returns True if a SwapRequest / SwapRequestResponse represents a 1-way shift giveaway
    where `driver1` gives their shift to `driver2` (without `driver2` trading a shift back).
    """
    if hasattr(req_or_driver2, "driver2") and hasattr(req_or_driver2, "openShiftRequestMode"):
        d1_val = str(getattr(req_or_driver2, "driver1", "") or "").strip()
        d2_val = str(getattr(req_or_driver2, "driver2", "") or "").strip()
        nt_val = str(getattr(req_or_driver2, "notes", "") or "").strip().upper()
        mode_val = str(getattr(req_or_driver2, "openShiftRequestMode", "") or "").strip().lower()
        d1_idx = getattr(req_or_driver2, "driver1DayIdx", None)
        d2_idx = getattr(req_or_driver2, "driver2DayIdx", None)
        d2_shf = str(getattr(req_or_driver2, "driver2Shift", "") or "").strip().upper()
        if _is_time_off_request(d2_val, nt_val) or is_open_shift_entity(d2_val) or is_open_shift_entity(d1_val):
            return False
        if mode_val == "giveaway" or "[GIVEAWAY]" in nt_val or "SHIFT GIVEAWAY:" in nt_val:
            return True
        if d2_shf.startswith("TAKE OVER") or d2_shf.startswith("COVERING SHIFT") or "1-WAY GIVEAWAY" in d2_shf:
            return True
        if d1_idx is not None and d2_idx is None and d1_val and d2_val:
            return True
        return False

    d2 = str(req_or_driver2 or "").strip()
    nt = str(notes_val or "").strip().upper()
    mode_clean = str(open_mode or "").strip().lower()
    if _is_time_off_request(d2, nt) or is_open_shift_entity(d2):
        return False
    return mode_clean == "giveaway" or "[GIVEAWAY]" in nt or "SHIFT GIVEAWAY:" in nt


def _check_swap_request_qualification_flag(
    req: SwapRequestResponse,
    blocks_list: List[Tuple[str, str, ScheduleResult, bool]],
) -> Optional[str]:
    """
    Checks whether `req` places an unqualified driver (`not two_person_qualified`) into a
    `Crew Size = 2` vehicle (via Open Shift pickup, 1-way shift giveaway, or 2-way shift trade).
    Returns the exact warning string (`🚫 Qualification Alert: [Driver] is not flagged as 2-Person Qualified for Van [X]`)
    or `None` if all incoming drivers are qualified.
    """
    if _is_time_off_request(req.driver2, req.notes):
        return None

    target_res = next(
        (b[2] for b in blocks_list if b[0] == req.weekOf),
        blocks_list[0][2] if blocks_list else st.session_state.get("schedule_result"),
    )
    alerts: List[str] = []

    if _is_shift_giveaway_request(req):
        v1_id = (req.driver1Vehicle or req.driver2Vehicle or "").strip()
        if v1_id and _get_vehicle_crew_size(v1_id, result=target_res) == 2:
            if not _is_driver_two_person_qualified(req.driver2, result=target_res):
                alerts.append(
                    f"🚫 Qualification Alert: {req.driver2} is not flagged as 2-Person Qualified for Van {v1_id}"
                )
        return " • ".join(alerts) if alerts else None

    # 1. Check driver1 moving into driver2Vehicle
    v2_id = (req.driver2Vehicle or "").strip()
    if v2_id and _get_vehicle_crew_size(v2_id, result=target_res) == 2:
        if not _is_driver_two_person_qualified(req.driver1, result=target_res):
            alerts.append(
                f"🚫 Qualification Alert: {req.driver1} is not flagged as 2-Person Qualified for Van {v2_id}"
            )

    # 2. Check driver2 (if a human trade partner) moving into driver1Vehicle
    if (
        req.openShiftRequestMode != "pickup"
        and req.driver2
        and not is_open_shift_entity(req.driver2)
    ):
        v1_id = (req.driver1Vehicle or "").strip()
        if v1_id and _get_vehicle_crew_size(v1_id, result=target_res) == 2:
            if not _is_driver_two_person_qualified(req.driver2, result=target_res):
                alerts.append(
                    f"🚫 Qualification Alert: {req.driver2} is not flagged as 2-Person Qualified for Van {v1_id}"
                )

    return " • ".join(alerts) if alerts else None


def _is_time_off_request(driver2_val: Optional[str], notes_val: Optional[str] = "") -> bool:
    """Returns True if a SwapRequest record represents a driver Time-Off / Day-Off / Drop-Shift request."""
    d2 = (driver2_val or "").strip().upper()
    nt = (notes_val or "").strip().upper()
    return (
        d2.startswith("TIME OFF")
        or d2 in ("PTO", "DAY OFF", "DAYS OFF", "DROP SHIFT", "CALL OUT")
        or "[PTO_DAYS:" in nt
        or "[VACATED:" in nt
    )


def _extract_pto_days_and_slots(
    swap_req: SwapRequest,
) -> Tuple[List[int], Dict[int, Tuple[str, str]]]:
    """
    Extracts `(day_indices, vacated_slots_by_day)` from a Time-Off `SwapRequest`.
    `vacated_slots_by_day` maps `day_idx -> (raw_shift, vehicle_id)` for days where the driver
    was scheduled on a van when requesting time off.
    """
    notes = swap_req.notes or ""
    days: List[int] = []
    vacated: Dict[int, Tuple[str, str]] = {}

    for m_days in re.finditer(r"\[PTO_DAYS:\s*([0-9,\s]+)\]", notes, flags=re.IGNORECASE):
        for tok in m_days.group(1).split(","):
            tok_clean = tok.strip()
            if tok_clean.isdigit():
                days.append(int(tok_clean))

    for m_slots in re.finditer(r"\[VACATED:\s*([^\]]+)\]", notes, flags=re.IGNORECASE):
        for item in m_slots.group(1).split(","):
            item_clean = item.strip()
            if item_clean.count(":") < 2:
                continue
            day_str, rest = item_clean.split(":", 1)
            raw_shift, veh_id = rest.rsplit(":", 1)
            day_clean = day_str.strip()
            veh_clean = veh_id.strip()
            if day_clean.isdigit() and veh_clean and veh_clean.upper() not in ("—", "OFF", "GROUNDED", "NONE"):
                day_idx = int(day_clean)
                vacated[day_idx] = (
                    _normalize_shift_preserving_seat(raw_shift.strip()),
                    veh_clean,
                )
                days.append(day_idx)

    if swap_req.driver1DayIdx is not None:
        d1_idx = int(swap_req.driver1DayIdx)
        if not days:
            days.append(d1_idx)
        v1_clean = (swap_req.driver1Vehicle or "").strip()
        if (
            d1_idx not in vacated
            and (d1_idx in days or not vacated)
            and v1_clean
            and v1_clean.upper() not in ("—", "OFF", "GROUNDED", "NONE")
        ):
            vacated[d1_idx] = (
                _normalize_shift_preserving_seat(swap_req.driver1Shift),
                v1_clean,
            )
            days.append(d1_idx)

    return sorted(set(days)), vacated


def _evaluate_driver_consecutive_streak(
    driver_name: str,
    blocks_list: List[Tuple[str, str, ScheduleResult, bool]],
    target_block_week_of: Optional[str] = None,
    extra_work_days_in_target: Optional[List[int]] = None,
    removed_work_days_in_target: Optional[List[int]] = None,
) -> Tuple[int, List[Tuple[str, str]]]:
    """
    Computes a driver's maximum consecutive working days across all published 2-week blocks
    (or a single block), optionally simulating `extra_work_days_in_target` (days added)
    and `removed_work_days_in_target` (days given up) in the block matching `target_block_week_of`.

    Returns `(max_consecutive_days, streak_windows_over_6)`:
    - `max_consecutive_days`: highest number of consecutive days worked in a row.
    - `streak_windows_over_6`: list of `(start_iso, end_iso)` for any continuous streak > 6 days.
    """
    norm_drv = normalize_driver_name(driver_name)
    add_set = set(int(x) for x in (extra_work_days_in_target or []))
    rem_set = set(int(x) for x in (removed_work_days_in_target or []))

    worked_dates: set[date] = set()
    for b_id, _, b_res, _ in blocks_list:
        is_target_blk = (target_block_week_of is None) or (b_id == target_block_week_of)
        for day_idx, _, _, iso_dt in b_res.cycle_dates.day_labels:
            shf, veh = b_res.driver_lookup.get((norm_drv, day_idx), ("OFF", "—"))
            is_working = shf != "OFF" and veh not in ("—", "GROUNDED")
            if is_target_blk:
                if day_idx in rem_set:
                    is_working = False
                if day_idx in add_set:
                    is_working = True
            if is_working:
                try:
                    worked_dates.add(date.fromisoformat(iso_dt[:10]))
                except Exception:
                    pass

    if not worked_dates:
        return 0, []

    sorted_dates = sorted(worked_dates)
    max_streak = 1
    cur_start = sorted_dates[0]
    cur_end = sorted_dates[0]
    cur_len = 1
    over_limit_streaks: List[Tuple[str, str]] = []

    for dt in sorted_dates[1:]:
        if (dt - cur_end).days == 1:
            cur_end = dt
            cur_len += 1
        else:
            if cur_len > MAX_CONSECUTIVE_DAYS_LIMIT:
                over_limit_streaks.append((cur_start.isoformat(), cur_end.isoformat()))
            max_streak = max(max_streak, cur_len)
            cur_start = dt
            cur_end = dt
            cur_len = 1

    if cur_len > MAX_CONSECUTIVE_DAYS_LIMIT:
        over_limit_streaks.append((cur_start.isoformat(), cur_end.isoformat()))
    max_streak = max(max_streak, cur_len)

    return max_streak, over_limit_streaks


def _check_swap_request_consecutive_flag(
    req: SwapRequestResponse,
    blocks_list: List[Tuple[str, str, ScheduleResult, bool]],
) -> Optional[str]:
    """
    Evaluates whether approving `req` would cause `driver1` or `driver2` to exceed
    6 consecutive working days (7+ days in a row). Returns a concise warning string or `None`.
    """
    if _is_time_off_request(req.driver2, req.notes):
        return None

    warnings: List[str] = []
    if _is_shift_giveaway_request(req) and req.driver1DayIdx is not None:
        d1_idx = int(req.driver1DayIdx)
        max_s2, over_w2 = _evaluate_driver_consecutive_streak(
            req.driver2,
            blocks_list,
            target_block_week_of=req.weekOf,
            extra_work_days_in_target=[d1_idx],
        )
        if max_s2 > MAX_CONSECUTIVE_DAYS_LIMIT and over_w2:
            warnings.append(f"⚠️ {req.driver2}: {max_s2}d streak ({over_w2[0][0]} to {over_w2[0][1]})")
    elif req.openShiftRequestMode == "pickup" and req.driver2DayIdx is not None:
        max_s, over_w = _evaluate_driver_consecutive_streak(
            req.driver1,
            blocks_list,
            target_block_week_of=req.weekOf,
            extra_work_days_in_target=[int(req.driver2DayIdx)],
        )
        if max_s > MAX_CONSECUTIVE_DAYS_LIMIT and over_w:
            warnings.append(f"⚠️ {req.driver1}: {max_s}d streak ({over_w[0][0]} to {over_w[0][1]})")
    elif req.driver1DayIdx is not None and req.driver2DayIdx is not None:
        d1_idx = int(req.driver1DayIdx)
        d2_idx = int(req.driver2DayIdx)
        max_s1, over_w1 = _evaluate_driver_consecutive_streak(
            req.driver1,
            blocks_list,
            target_block_week_of=req.weekOf,
            extra_work_days_in_target=[d2_idx],
            removed_work_days_in_target=[d1_idx],
        )
        if max_s1 > MAX_CONSECUTIVE_DAYS_LIMIT and over_w1:
            warnings.append(f"⚠️ {req.driver1}: {max_s1}d streak ({over_w1[0][0]} to {over_w1[0][1]})")

        if not is_open_shift_entity(req.driver2):
            max_s2, over_w2 = _evaluate_driver_consecutive_streak(
                req.driver2,
                blocks_list,
                target_block_week_of=req.weekOf,
                extra_work_days_in_target=[d1_idx],
                removed_work_days_in_target=[d2_idx],
            )
            if max_s2 > MAX_CONSECUTIVE_DAYS_LIMIT and over_w2:
                warnings.append(f"⚠️ {req.driver2}: {max_s2}d streak ({over_w2[0][0]} to {over_w2[0][1]})")

    return " • ".join(warnings) if warnings else None
