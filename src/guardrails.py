"""Schedule Compliance Guardrails: 2-Person Qualification, Consecutive Streaks & Structured PTO Parsing."""

from __future__ import annotations

import logging
from datetime import date
from typing import TYPE_CHECKING, Any

from src.database import SwapRequest
from src.models import (
    MAX_CONSECUTIVE_DAYS_LIMIT,
    ScheduleResult,
    _get_vehicle_crew_size,
    _is_driver_two_person_qualified,
    _normalize_shift_preserving_seat,
    is_open_shift_entity,
    is_worked_driver_lookup_entry,
    normalize_driver_name,
)

if TYPE_CHECKING:
    from src.swap_routes import SwapRequestResponse

logger = logging.getLogger(__name__)

_SYNTHETIC_VEHICLE_TOKENS: frozenset[str] = frozenset({"", "—", "OFF", "GROUNDED", "NONE"})


def _get_structured_request_kind(obj: Any) -> str | None:
    """Reads `request_kind` (ORM) or `requestKind` (Pydantic response) without inspecting `notes`."""
    raw = getattr(obj, "request_kind", None)
    if raw is None:
        raw = getattr(obj, "requestKind", None)
    if raw is None:
        return None
    cleaned = str(raw).strip().lower()
    return cleaned or None


def _is_time_off_request(
    req_or_driver2: Any,
    notes_val: str | None = "",
) -> bool:
    """
    Returns True if a SwapRequest / SwapRequestResponse / driver2 token represents a
    Time-Off / Day-Off / Drop-Shift request.
    Reads structured `request_kind` / `driver2` metadata ONLY — never parses user `notes`.
    """
    del notes_val  # Intentionally unused: free-text notes must never hijack classification
    if hasattr(req_or_driver2, "driver2"):
        kind = _get_structured_request_kind(req_or_driver2)
        if kind is not None:
            return kind == "time_off"
        d2 = str(getattr(req_or_driver2, "driver2", "") or "").strip().upper()
    else:
        d2 = str(req_or_driver2 or "").strip().upper()

    return d2.startswith("TIME OFF") or d2 in (
        "PTO",
        "DAY OFF",
        "DAYS OFF",
        "DROP SHIFT",
        "CALL OUT",
    )


def _is_shift_giveaway_request(
    req_or_driver2: Any,
    notes_val: str | None = "",
    open_mode: str | None = None,
) -> bool:
    """
    Returns True if a SwapRequest / SwapRequestResponse represents a 1-way shift giveaway
    where `driver1` gives their shift to `driver2` (without `driver2` trading a shift back).
    Reads structured columns ONLY — never parses user `notes` for `[GIVEAWAY]`.
    """
    del notes_val  # Intentionally unused: free-text notes must never hijack classification
    if hasattr(req_or_driver2, "driver2") and hasattr(req_or_driver2, "openShiftRequestMode"):
        kind = _get_structured_request_kind(req_or_driver2)
        if kind is not None:
            return kind == "giveaway"

        d1_val = str(getattr(req_or_driver2, "driver1", "") or "").strip()
        d2_val = str(getattr(req_or_driver2, "driver2", "") or "").strip()
        mode_val = str(getattr(req_or_driver2, "openShiftRequestMode", "") or "").strip().lower()
        d1_idx = getattr(req_or_driver2, "driver1DayIdx", None)
        d2_idx = getattr(req_or_driver2, "driver2DayIdx", None)
        if _is_time_off_request(req_or_driver2) or is_open_shift_entity(d2_val) or is_open_shift_entity(d1_val):
            return False
        if mode_val == "giveaway":
            return True
        return bool(d1_idx is not None and d2_idx is None and d1_val and d2_val)

    d2 = str(req_or_driver2 or "").strip()
    mode_clean = str(open_mode or "").strip().lower()
    if _is_time_off_request(d2) or is_open_shift_entity(d2):
        return False
    return mode_clean == "giveaway"


def _resolve_target_block_for_request(
    week_of: str | None,
    blocks_list: list[tuple[str, str, ScheduleResult, bool]],
) -> ScheduleResult | None:
    """
    Resolves the exact `ScheduleResult` matching `week_of`.
    When `week_of` is specified and missing from `blocks_list`, returns `None` rather than
    falling back to a different cycle block.
    """
    clean_week = str(week_of or "").strip()
    if clean_week:
        return next((b[2] for b in blocks_list if b[0] == clean_week), None)
    if not blocks_list:
        return None
    primary = next((b[2] for b in blocks_list if b[3]), None)
    return primary if primary is not None else blocks_list[0][2]


def _check_swap_request_qualification_flag(
    req: SwapRequestResponse,
    blocks_list: list[tuple[str, str, ScheduleResult, bool]],
) -> str | None:
    """
    Checks whether `req` places an unqualified driver (`not two_person_qualified`) into a
    `Crew Size = 2` vehicle (via Open Shift pickup, 1-way shift giveaway, or 2-way shift trade).
    Returns `None` if `req.weekOf` does not match any block in `blocks_list`.
    """
    if _is_time_off_request(req):
        return None

    target_res = _resolve_target_block_for_request(req.weekOf, blocks_list)
    if target_res is None:
        return None

    alerts: list[str] = []

    if _is_shift_giveaway_request(req):
        v1_id = (req.driver1Vehicle or req.driver2Vehicle or "").strip()
        if (
            v1_id
            and _get_vehicle_crew_size(v1_id, result=target_res) == 2
            and not _is_driver_two_person_qualified(req.driver2, result=target_res)
        ):
            alerts.append(
                f"🚫 Qualification Alert: {req.driver2} is not flagged as 2-Person Qualified for Van {v1_id}"
            )
        return " • ".join(alerts) if alerts else None

    # 1. Check driver1 moving into driver2Vehicle
    v2_id = (req.driver2Vehicle or "").strip()
    if (
        v2_id
        and _get_vehicle_crew_size(v2_id, result=target_res) == 2
        and not _is_driver_two_person_qualified(req.driver1, result=target_res)
    ):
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
        if (
            v1_id
            and _get_vehicle_crew_size(v1_id, result=target_res) == 2
            and not _is_driver_two_person_qualified(req.driver2, result=target_res)
        ):
            alerts.append(
                f"🚫 Qualification Alert: {req.driver2} is not flagged as 2-Person Qualified for Van {v1_id}"
            )

    return " • ".join(alerts) if alerts else None


def _extract_pto_days_and_slots(
    swap_req: SwapRequest | SwapRequestResponse,
) -> tuple[list[int], dict[int, tuple[str, str]]]:
    """
    Extracts `(day_indices, vacated_slots_by_day)` from a Time-Off `SwapRequest` using
    structured metadata columns (`pto_day_indices` / `ptoDayIndices` and `vacated_slots` /
    `vacatedSlots`). Never parses user free-text `notes` for `[PTO_DAYS:...]` or `[VACATED:...]`.
    """
    raw_pto_days = getattr(swap_req, "pto_day_indices", None)
    if raw_pto_days is None:
        raw_pto_days = getattr(swap_req, "ptoDayIndices", None)

    raw_vacated = getattr(swap_req, "vacated_slots", None)
    if raw_vacated is None:
        raw_vacated = getattr(swap_req, "vacatedSlots", None)

    days: list[int] = []
    vacated: dict[int, tuple[str, str]] = {}

    has_structured_metadata = raw_pto_days is not None or raw_vacated is not None

    if isinstance(raw_pto_days, (list, tuple, set)):
        for raw_d in raw_pto_days:
            if isinstance(raw_d, bool):
                continue
            try:
                d_int = int(raw_d)
            except (ValueError, TypeError):
                continue
            if d_int >= 0:
                days.append(d_int)

    if isinstance(raw_vacated, (list, tuple)):
        for entry in raw_vacated:
            if not isinstance(entry, dict):
                continue
            raw_d = entry.get("day_idx", entry.get("dayIdx"))
            raw_shift = entry.get("shift", "")
            raw_veh = entry.get("vehicle", entry.get("vehicle_id", ""))
            if raw_d is None or isinstance(raw_d, bool):
                continue
            try:
                day_idx = int(raw_d)
            except (ValueError, TypeError):
                continue
            veh_clean = str(raw_veh or "").strip()
            if day_idx < 0 or veh_clean.upper() in _SYNTHETIC_VEHICLE_TOKENS:
                continue
            vacated[day_idx] = (
                _normalize_shift_preserving_seat(str(raw_shift or "")),
                veh_clean,
            )
            days.append(day_idx)

    # Legacy single-day fallback ONLY when neither structured metadata column is populated
    if not has_structured_metadata and swap_req.driver1DayIdx is not None:
        d1_idx = int(swap_req.driver1DayIdx)
        if d1_idx >= 0:
            days.append(d1_idx)
            v1_clean = (swap_req.driver1Vehicle or "").strip()
            is_single_day_legacy = (
                swap_req.driver2DayIdx is None or int(swap_req.driver2DayIdx) == d1_idx
            )
            if is_single_day_legacy and v1_clean.upper() not in _SYNTHETIC_VEHICLE_TOKENS:
                vacated[d1_idx] = (
                    _normalize_shift_preserving_seat(swap_req.driver1Shift),
                    v1_clean,
                )

    return sorted(set(days)), vacated


def _evaluate_driver_consecutive_streak(
    driver_name: str,
    blocks_list: list[tuple[str, str, ScheduleResult, bool]],
    target_block_week_of: str | None = None,
    extra_work_days_in_target: list[int] | None = None,
    removed_work_days_in_target: list[int] | None = None,
) -> tuple[int, list[tuple[str, str]]]:
    """
    Computes a driver's maximum consecutive working days across all published schedule blocks
    (or a single block), optionally simulating `extra_work_days_in_target` (days added)
    and `removed_work_days_in_target` (days given up) in the block matching `target_block_week_of`.
    Excludes called-out, OFF, and unassigned entries via `is_worked_driver_lookup_entry()`.
    """
    norm_drv = normalize_driver_name(driver_name)
    add_set = {int(x) for x in (extra_work_days_in_target or [])}
    rem_set = {int(x) for x in (removed_work_days_in_target or [])}

    worked_dates: set[date] = set()
    for b_id, _, b_res, _ in blocks_list:
        is_target_blk = (target_block_week_of is None) or (b_id == target_block_week_of)
        for day_idx, _, _, iso_dt in b_res.cycle_dates.day_labels:
            shf, veh = b_res.driver_lookup.get((norm_drv, day_idx), ("OFF", "—"))
            is_working = is_worked_driver_lookup_entry(shf, veh)
            if is_target_blk:
                if day_idx in rem_set:
                    is_working = False
                if day_idx in add_set:
                    is_working = True
            if is_working:
                try:
                    worked_dates.add(date.fromisoformat(iso_dt[:10]))
                except (ValueError, TypeError) as exc:
                    logger.debug("Skipping unparseable schedule date %r: %s", iso_dt, exc)

    if not worked_dates:
        return 0, []

    sorted_dates = sorted(worked_dates)
    max_streak = 1
    cur_start = sorted_dates[0]
    cur_end = sorted_dates[0]
    cur_len = 1
    over_limit_streaks: list[tuple[str, str]] = []

    for dt_val in sorted_dates[1:]:
        if (dt_val - cur_end).days == 1:
            cur_end = dt_val
            cur_len += 1
        else:
            if cur_len > MAX_CONSECUTIVE_DAYS_LIMIT:
                over_limit_streaks.append((cur_start.isoformat(), cur_end.isoformat()))
            max_streak = max(max_streak, cur_len)
            cur_start = dt_val
            cur_end = dt_val
            cur_len = 1

    if cur_len > MAX_CONSECUTIVE_DAYS_LIMIT:
        over_limit_streaks.append((cur_start.isoformat(), cur_end.isoformat()))
    max_streak = max(max_streak, cur_len)

    return max_streak, over_limit_streaks


def _check_swap_request_consecutive_flag(
    req: SwapRequestResponse,
    blocks_list: list[tuple[str, str, ScheduleResult, bool]],
) -> str | None:
    """
    Evaluates whether approving `req` would cause `driver1` or `driver2` to exceed
    6 consecutive working days (7+ days in a row). Returns `None` if `req.weekOf`
    does not match any block in `blocks_list`.
    """
    if _is_time_off_request(req):
        return None

    target_res = _resolve_target_block_for_request(req.weekOf, blocks_list)
    if target_res is None:
        return None
    resolved_week_of = target_res.cycle_dates.week1_start.isoformat()

    warnings: list[str] = []
    if _is_shift_giveaway_request(req) and req.driver1DayIdx is not None:
        d1_idx = int(req.driver1DayIdx)
        max_s2, over_w2 = _evaluate_driver_consecutive_streak(
            req.driver2,
            blocks_list,
            target_block_week_of=resolved_week_of,
            extra_work_days_in_target=[d1_idx],
        )
        if max_s2 > MAX_CONSECUTIVE_DAYS_LIMIT and over_w2:
            warnings.append(f"⚠️ {req.driver2}: {max_s2}d streak ({over_w2[0][0]} to {over_w2[0][1]})")
    elif req.openShiftRequestMode == "pickup" and req.driver2DayIdx is not None:
        max_s, over_w = _evaluate_driver_consecutive_streak(
            req.driver1,
            blocks_list,
            target_block_week_of=resolved_week_of,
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
            target_block_week_of=resolved_week_of,
            extra_work_days_in_target=[d2_idx],
            removed_work_days_in_target=[d1_idx],
        )
        if max_s1 > MAX_CONSECUTIVE_DAYS_LIMIT and over_w1:
            warnings.append(f"⚠️ {req.driver1}: {max_s1}d streak ({over_w1[0][0]} to {over_w1[0][1]})")

        if not is_open_shift_entity(req.driver2):
            max_s2, over_w2 = _evaluate_driver_consecutive_streak(
                req.driver2,
                blocks_list,
                target_block_week_of=resolved_week_of,
                extra_work_days_in_target=[d1_idx],
                removed_work_days_in_target=[d2_idx],
            )
            if max_s2 > MAX_CONSECUTIVE_DAYS_LIMIT and over_w2:
                warnings.append(f"⚠️ {req.driver2}: {max_s2}d streak ({over_w2[0][0]} to {over_w2[0][1]})")

    return " • ".join(warnings) if warnings else None
