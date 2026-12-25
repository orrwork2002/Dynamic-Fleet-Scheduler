from __future__ import annotations

import html
import logging
import time
from collections.abc import Mapping
from datetime import datetime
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
)
from src.history_store import run_async
from src.models import (
    GIVE_SHIFT_PARTNER_KEY,
    MAX_CONSECUTIVE_DAYS_LIMIT,
    OPEN_SHIFT_LABEL,
    OPEN_SHIFTS_KEY,
    SEAT_2_SUFFIX,
    TIME_OFF_PARTNER_KEY,
    CycleDateConfig,
    ScheduleResult,
    _extract_called_out_driver,
    _get_co_driver_on_slot,
    _get_driver_exact_seat_key_on_day,
    _get_vehicle_crew_size,
    _is_called_out_cell,
    _is_driver_two_person_qualified,
    _is_open_or_unassigned_cell,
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
)
from src.ui.individual_schedule import _render_driver_pin_gate

logger = logging.getLogger(__name__)

PACIFIC_TZ = ZoneInfo("America/Los_Angeles")
ALLOWED_EXTERNAL_URL_SCHEMES: frozenset[str] = frozenset({"http", "https", "mailto"})
SWAP_SUBMIT_RATE_LIMIT_KEY: str = "_swap_submit_timestamps"
MAX_SWAP_SUBMISSIONS_PER_WINDOW: int = 5
SWAP_SUBMISSION_WINDOW_SECONDS: float = 60.0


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


def _detect_same_day_swap_conflicts(
    *,
    open_mode: str,
    selected_d1: str,
    effective_partner: str,
    chosen_d1_slot: dict[str, Any] | None,
    chosen_d2_slot: dict[str, Any] | None,
    active_block_res: ScheduleResult,
) -> list[str]:
    """
    Returns blocking same-day double-booking conflict messages for the selected Swap Portal
    request (pickup, 1-way giveaway, or cross-day 2-way swap / move-into-open-slot).
    Same-day move-into-open-slot or same-day 2-way trade (`d1_day == d2_day`) is valid
    because the driver gives up their existing shift on that same day.
    """
    conflicts: list[str] = []
    if open_mode == "pickup" and chosen_d2_slot is not None:
        t_day = int(chosen_d2_slot["day_idx"])
        existing_shf, existing_veh = active_block_res.driver_lookup.get(
            (selected_d1, t_day), ("OFF", "—")
        )
        if is_worked_driver_lookup_entry(existing_shf, existing_veh):
            conflicts.append(
                f"🚫 **Same-Day Conflict:** {selected_d1} is already scheduled on "
                f"**{chosen_d2_slot['day_str']}** ({existing_shf}, Van {existing_veh}). "
                "Drivers cannot work two shifts on the same day. To switch into this open slot "
                'instead of your current shift, select **"🔄 Move One of My Shifts Into Open Slot"** above.'
            )
    elif open_mode == "giveaway" and chosen_d1_slot is not None:
        d1_day = int(chosen_d1_slot["day_idx"])
        d2_on_d1 = active_block_res.driver_lookup.get(
            (effective_partner, d1_day), ("OFF", "—")
        )
        if is_worked_driver_lookup_entry(d2_on_d1):
            conflicts.append(
                f"🚫 **Same-Day Conflict:** {effective_partner} is already scheduled on "
                f"**{chosen_d1_slot['day_str']}** ({d2_on_d1[0]}, Van {d2_on_d1[1]}). "
                "A driver cannot take over a second shift on a day they are already working."
            )
    elif (
        open_mode == "swap"
        and chosen_d1_slot is not None
        and chosen_d2_slot is not None
    ):
        d1_day = int(chosen_d1_slot["day_idx"])
        d2_day = int(chosen_d2_slot["day_idx"])
        if d1_day != d2_day:
            d1_on_d2 = active_block_res.driver_lookup.get(
                (selected_d1, d2_day), ("OFF", "—")
            )
            if is_worked_driver_lookup_entry(d1_on_d2):
                conflicts.append(
                    f"🚫 **Same-Day Conflict:** {selected_d1} is already working on "
                    f"**{chosen_d2_slot['day_str']}** ({d1_on_d2[0]}, Van {d1_on_d2[1]}). "
                    "Drivers cannot be double-booked on the same day."
                )
            if effective_partner != OPEN_SHIFTS_KEY:
                d2_on_d1 = active_block_res.driver_lookup.get(
                    (effective_partner, d1_day), ("OFF", "—")
                )
                if is_worked_driver_lookup_entry(d2_on_d1):
                    conflicts.append(
                        f"🚫 **Same-Day Conflict:** {effective_partner} is already working on "
                        f"**{chosen_d1_slot['day_str']}** ({d2_on_d1[0]}, Van {d2_on_d1[1]}). "
                        "Drivers cannot be double-booked on the same day."
                    )
    return conflicts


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
        if "⚠️" in s or "🚨" in s or "🚫" in s:
            return "background-color: rgba(244, 63, 94, 0.25); color: #fda4af; font-weight: 800;"
        return "color: #6ee7b7; font-weight: 600;"

    styler = df.style
    if "Status" in df.columns:
        styler = styler.map(_style_status, subset=["Status"])
    if "Consecutive Days Check" in df.columns:
        styler = styler.map(_style_consec, subset=["Consecutive Days Check"])
    if "2-Person Qualification Check" in df.columns:
        styler = styler.map(_style_consec, subset=["2-Person Qualification Check"])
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
                if (pto_day_filter == "scheduled_only" and scheduled_day_keys)
                else list(day_info_map.keys())
            )
            default_pto_sel = [candidate_day_keys[0]] if candidate_day_keys else []

            selected_pto_keys = st.multiselect(
                f"Select Day(s) {selected_d1} Needs Off ({horizon_summary_str}):",
                options=candidate_day_keys,
                default=default_pto_sel,
                format_func=lambda k: day_info_map[k],
                key=f"swap_form_pto_days_{len(scoped_blocks_with_idx)}_{target_block_id}_{selected_d1}",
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
            all_cycle_fallback_slots: list[dict[str, Any]] = []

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

                for d_idx, wk_num, d_lbl, iso_dt in b_res_item.cycle_dates.day_labels:
                    g_wk = wk_num + (b_idx_num * 2)
                    for shf in ("Morning", "Afternoon"):
                        for v_spec in b_res_item.fleet:
                            if v_spec.is_active_on_day(d_idx):
                                all_cycle_fallback_slots.append(
                                    {
                                        "week_of": b_wk_iso,
                                        "block_res": b_res_item,
                                        "day_idx": d_idx,
                                        "week_num": wk_num,
                                        "day_str": f"{d_lbl} (W{g_wk})",
                                        "iso_date": iso_dt,
                                        "shift": f"{shf} Shift",
                                        "raw_shift": shf,
                                        "vehicle": v_spec.vehicle_id,
                                        "display": f"{prefix_b}{d_lbl} (W{g_wk}, {iso_dt}) • {shf} Shift • Van {v_spec.vehicle_id}",
                                    }
                                )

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
                else:
                    d1_pool = d1_slots if d1_slots else all_cycle_fallback_slots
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
                    chosen_d1_slot = d1_pool[d1_idx] if d1_pool else None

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
                    raw_d2_pool = d2_slots if d2_slots else all_cycle_fallback_slots
                    # If performing a 2-way swap, prefer target shifts in the same 2-week block as chosen_d1_slot
                    if open_mode == "swap" and chosen_d1_slot is not None:
                        same_blk_d2 = [
                            s
                            for s in raw_d2_pool
                            if s.get("week_of") == chosen_d1_slot.get("week_of")
                        ]
                        d2_pool = same_blk_d2 if same_blk_d2 else raw_d2_pool
                    else:
                        d2_pool = raw_d2_pool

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
                    chosen_d2_slot = d2_pool[d2_idx] if d2_pool else None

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

            # 1) Blocking same-day double-booking conflict check & 2) >6 Consecutive Working Days Guardrail Flag
            same_day_conflicts = _detect_same_day_swap_conflicts(
                open_mode=open_mode,
                selected_d1=selected_d1,
                effective_partner=effective_partner,
                chosen_d1_slot=chosen_d1_slot,
                chosen_d2_slot=chosen_d2_slot,
                active_block_res=active_block_res,
            )
            for conflict_msg in same_day_conflicts:
                st.error(conflict_msg)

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
                submit_swap_btn = st.button(
                    submit_btn_label,
                    type="primary",
                    width="stretch",
                    disabled=(not can_submit_as_d1)
                    or db_degraded
                    or has_same_day_conflict,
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
                            email_blast = _notify_eligible_drivers_of_open_shift(
                                refreshed_co_blk_res,
                                day_idx=c_day_idx,
                                vehicle_id=c_veh_id,
                                raw_shift=c_shf_key,
                                reason_context=f"Call-Out Coverage Needed ({co_driver_sel} called out)",
                                blocks_list=updated_blocks,
                                auth_context=auth_ctx,
                                active_roster=list(st.session_state.get("drivers", [])),
                                **_snapshot_email_runtime_context(),
                            )
                            elig_str = (
                                ", ".join(email_blast.get("eligible_drivers", []))
                                or "None"
                            )
                            st.success(
                                f"Recorded Call-Out for **{co_driver_sel}** on **{co_rec.calendarDate}** (Van {c_veh_id}), vacated slot to OPEN, and emailed eligible drivers ({elig_str})!"
                            )
                        else:
                            st.success(
                                f"Marked **{co_driver_sel}** as **🚨 CALLED OUT** on **{co_rec.calendarDate}** ({c_shf_key}, Van {c_veh_id})!"
                            )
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
                        email_blast = _notify_eligible_drivers_of_open_shift(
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
                        elig_names = (
                            ", ".join(email_blast.get("eligible_drivers", [])) or "None"
                        )
                        st.success(
                            f"Marked Day {target_d_idx} {open_shf} (Van {open_vid}) as OPEN on `{mgr_blk_iso}` and emailed eligible off-duty drivers ({elig_names})!"
                        )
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
                    if st.button(
                        "📧 Send Open Shift Email Alert Now",
                        type="primary",
                        disabled=db_degraded,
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
        swap_list: list[SwapRequestResponse] = run_async(
            _execute_list_swaps(
                status_filter=None
                if queue_status_filter == "ALL"
                else queue_status_filter,
                week_of=None if queue_block_filter == "ALL" else queue_block_filter,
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
    for r in swap_list:
        status_badge = (
            "✅ Approved"
            if r.status == "Approved"
            else ("❌ Declined" if r.status == "Declined" else "⏳ Pending")
        )
        cycle_disp = block_label_by_week_of.get(r.weekOf, f"Cycle {r.weekOf}")
        c_flag = _check_swap_request_consecutive_flag(r, blocks_list)
        q_flag = _check_swap_request_qualification_flag(r, blocks_list)
        consec_flags_by_id[r.id] = c_flag
        qual_flags_by_id[r.id] = q_flag
        queue_rows.append(
            {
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
                "2-Person Qualification Check": q_flag
                if q_flag
                else "✅ Qualified / Solo OK",
                "Consecutive Days Check": f"🚨 {c_flag}" if c_flag else "✅ ≤6 Days OK",
                "Notes": _redact_swap_notes_for_viewer(r, auth_ctx),
                "Submitted": r.submittedAt,
            }
        )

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
        selected_req = req_map[selected_req_id]
        can_reset_pending = selected_req.status == "Approved"
        with act_col2:
            st.write("")
            st.write("")
            approve_clicked = st.button(
                "✅ Approve & Apply",
                type="primary",
                width="stretch",
                disabled=db_degraded,
                key="btn_approve_swap_req",
            )
        with act_col3:
            st.write("")
            st.write("")
            decline_clicked = st.button(
                "❌ Decline",
                width="stretch",
                disabled=db_degraded,
                key="btn_decline_swap_req",
            )
        with act_col4:
            st.write("")
            st.write("")
            pending_clicked = st.button(
                "⏳ Reset Pending",
                width="stretch",
                disabled=db_degraded or (not can_reset_pending),
                key="btn_pending_swap_req",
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
                if new_status_val == "Approved":
                    post_email_snap = _snapshot_email_runtime_context()
                    post_active_roster = list(st.session_state.get("drivers", []))
                    if _is_time_off_request(req_obj, req_obj.notes):
                        _, vac_map = _extract_pto_days_and_slots(req_obj)
                        for v_day_idx, (v_shf, v_vid) in vac_map.items():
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
                    elif (
                        is_open_shift_entity(req_obj.driver2)
                        and req_obj.openShiftRequestMode == "swap"
                        and req_obj.driver1DayIdx is not None
                        and req_obj.driver1Vehicle
                    ):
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

                sched_msg = (
                    f" & updated live schedule block (`{mut_res.request.weekOf}`)"
                    if mut_res.scheduleUpdated
                    else ""
                )
                st.success(
                    f"Request **{mut_res.id}** marked as **{mut_res.status}**{sched_msg} and email notifications dispatched!"
                )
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
