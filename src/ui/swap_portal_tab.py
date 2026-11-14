from __future__ import annotations
import asyncio
from datetime import datetime
import html
from typing import Any, Dict, List, Optional, Tuple
import pandas as pd
from pandas.io.formats.style import Styler
import streamlit as st
from src.auth import DEFAULT_DESIGNATED_MANAGER_EMAILS
from src.database import SwapRequest
from src.default_data import ALL_VEHICLES
from src.email_service import (
    _build_gmail_and_mailto_links,
    _find_eligible_drivers_for_open_shift,
    _get_driver_email_map,
    _get_smtp_configuration,
    _notify_eligible_drivers_of_open_shift,
    _notify_on_new_driver_request,
    _persist_email_dispatch_log_safely,
    _send_hub_email_notification,
    send_status_notification_email,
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
    _get_co_driver_on_slot,
    _get_driver_exact_seat_key_on_day,
    _get_vehicle_crew_size,
    _is_driver_two_person_qualified,
    _is_open_or_unassigned_cell,
    _parse_shift_and_seat,
    is_open_shift_entity,
    normalize_raw_shift,
    _extract_called_out_driver,
    _is_called_out_cell,
)
from src.swap_routes import (
    SwapRequestCreatePayload,
    SwapRequestResponse,
    SwapStatusUpdatePayload,
    _execute_list_swaps,
    _execute_mark_slot_open,
    _execute_swap_status_update,
    _execute_swap_submit,
    _execute_time_off_submit,
    _execute_mark_slot_called_out,
)
from src.schedule_manager import _get_published_schedule_blocks, _refresh_session_cache_from_db
from src.state_persistence import _save_email_settings_and_log_to_db
from src.gemini_swap_assistant import (
    GEMINI_FLASH_LITE_MODEL,
    GeminiConfigError,
    ParsedSwapIntent,
    get_gemini_api_key,
    parse_driver_swap_request,
)


def _sync_session_schedule_from_db() -> List[Tuple[str, str, ScheduleResult, bool]]:
    """
    Reloads `st.session_state.schedule_result` and `st.session_state.stacked_blocks_raw`
    directly from PostgreSQL without writing stale in-memory state back to the DB,
    and clears any memoized Streamlit data caches so the 7-Vehicle Master Schedule tab
    immediately reflects approved swaps, pickups, call-outs, and PTO requests.
    """
    _refresh_session_cache_from_db()
    try:
        st.cache_data.clear()
    except Exception:
        pass
    updated_blocks = _get_published_schedule_blocks()
    if updated_blocks:
        primary_blk = next((b for b in updated_blocks if b[3]), updated_blocks[0])
        st.session_state.schedule_result = primary_blk[2]
    return updated_blocks


def _get_entity_scheduled_slots(
    result: ScheduleResult,
    entity_name: str,
) -> List[Dict[str, object]]:
    """
    Returns all scheduled slots (or available OPEN slots when `entity_name == 'OPEN SHIFTS'`)
    across the 14-day cycle from `result.grid_lookup`, including individual seats (`Seat 1`, `Seat 2`)
    and co-driver labels on 2-person crew vehicles.
    """
    slots: List[Dict[str, object]] = []
    is_open_target = entity_name.strip().upper() == OPEN_SHIFTS_KEY
    for day_idx, week_num, day_label, iso_date in result.cycle_dates.day_labels:
        for shift in ("Morning", "Afternoon"):
            for v_spec in result.fleet:
                if not v_spec.is_active_on_day(day_idx):
                    continue
                v_id = v_spec.vehicle_id
                c_size = _get_vehicle_crew_size(v_spec, result=result)
                seat_defs = [(1, shift), (2, f"{shift}{SEAT_2_SUFFIX}")] if c_size == 2 else [(1, shift)]

                for seat_num, s_key in seat_defs:
                    occ = str(result.grid_lookup.get((day_idx, v_id, s_key), "OPEN (Unfilled)")).strip()
                    if occ == "GROUNDED":
                        continue
                    occ_is_open = _is_open_or_unassigned_cell(occ)

                    other_seat_key = f"{shift}{SEAT_2_SUFFIX}" if seat_num == 1 else shift
                    other_raw = (
                        str(result.grid_lookup.get((day_idx, v_id, other_seat_key), OPEN_SHIFT_LABEL)).strip()
                        if c_size == 2
                        else ""
                    )
                    partner_disp = (
                        ("★ OPEN SEAT" if _is_open_or_unassigned_cell(other_raw) else other_raw)
                        if c_size == 2
                        else None
                    )
                    shift_label = f"{shift} Shift (Seat {seat_num})" if c_size == 2 else f"{shift} Shift"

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
    teammate_names: List[str],
    scoped_blocks_with_idx: List[Tuple[int, str, str, ScheduleResult, bool]],
    blocks_list: List[Tuple[str, str, ScheduleResult, bool]],
    open_slots_all: List[Dict[str, object]],
) -> None:
    """Renders a natural-language swap/time-off request box powered strictly by Gemini 3.5 Flash-Lite."""
    with st.expander(f"✨ Quick AI Request ({GEMINI_FLASH_LITE_MODEL})", expanded=True):
        api_key = get_gemini_api_key()
        if not api_key:
            st.info(
                f"Set `GEMINI_API_KEY` in your environment or `.streamlit/secrets.toml` to let "
                f"**{GEMINI_FLASH_LITE_MODEL}** create swap and time-off requests from plain English."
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
                use_container_width=True,
                key=f"ai_swap_parse_btn_{selected_d1}",
            )

        if parse_btn:
            if not user_prompt.strip():
                st.warning("Type a request first (for example: 'I want Saturday off').")
            else:
                driver_slots: List[Dict[str, Any]] = []
                available_days: List[Dict[str, Any]] = []
                teammate_slots: List[Dict[str, Any]] = []

                for b_idx_num, _, _, b_res_item, _ in scoped_blocks_with_idx:
                    b_wk_iso = b_res_item.cycle_dates.week1_start.isoformat()
                    for sl in _get_entity_scheduled_slots(b_res_item, selected_d1):
                        sl_c = dict(sl)
                        g_wk = int(sl_c["week_num"]) + (b_idx_num * 2)
                        sl_c["week_of"] = b_wk_iso
                        sl_c["block_res"] = b_res_item
                        sl_c["day_str"] = f"{str(sl_c['day_str']).split(' (')[0]} (W{g_wk})"
                        driver_slots.append(sl_c)

                    for d_idx, wk_num, d_lbl, iso_dt in b_res_item.cycle_dates.day_labels:
                        g_wk = wk_num + (b_idx_num * 2)
                        shf_w, veh_w = b_res_item.driver_lookup.get((selected_d1, d_idx), ("OFF", "—"))
                        available_days.append(
                            {
                                "key": f"{b_wk_iso}|{d_idx}",
                                "week_of": b_wk_iso,
                                "day_idx": d_idx,
                                "day_str": f"{d_lbl} (W{g_wk})",
                                "iso_date": iso_dt,
                                "on_shift": shf_w != "OFF" and veh_w not in ("—", "GROUNDED"),
                                "block_res": b_res_item,
                            }
                        )

                    for tm_name in teammate_names:
                        for sl in _get_entity_scheduled_slots(b_res_item, tm_name):
                            sl_c = dict(sl)
                            g_wk = int(sl_c["week_num"]) + (b_idx_num * 2)
                            sl_c["driver"] = tm_name
                            sl_c["week_of"] = b_wk_iso
                            sl_c["block_res"] = b_res_item
                            sl_c["day_str"] = f"{str(sl_c['day_str']).split(' (')[0]} (W{g_wk})"
                            teammate_slots.append(sl_c)

                try:
                    with st.spinner(f"Understanding request with {GEMINI_FLASH_LITE_MODEL}..."):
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
                except GeminiConfigError as cfg_err:
                    st.error(str(cfg_err))
                except Exception as exc:
                    st.error(f"Could not parse request with Gemini: {exc}")

        proposal = st.session_state.get("ai_swap_proposal")
        if not proposal or proposal.get("driver") != selected_d1:
            return

        parsed_obj: ParsedSwapIntent = proposal["parsed"]
        if parsed_obj.action_type == "clarify":
            st.warning(parsed_obj.clarification_question or "Please clarify your request with a specific date or teammate.")
            return

        action_badges = {
            "time_off": "🏖️ Time Off / Drop Shift",
            "give_shift": "🎁 1-Way Shift Giveaway",
            "two_way_swap": "🔄 2-Way Shift Trade",
            "claim_open_shift": "★ Claim Open Shift",
        }
        badge = action_badges.get(parsed_obj.action_type, parsed_obj.action_type)
        day_lookup = {str(d["key"]): d for d in proposal["available_days"]}
        d_slots = proposal["driver_slots"]
        t_slots = proposal["teammate_slots"]
        o_slots = proposal["open_slots"]

        detail_lines: List[str] = [f"**{badge}**"]
        if parsed_obj.summary:
            detail_lines.append(parsed_obj.summary)

        if parsed_obj.action_type == "time_off":
            picked_days = [day_lookup[k] for k in parsed_obj.time_off_day_keys if k in day_lookup]
            date_list = ", ".join(f"{d['day_str']} ({d['iso_date']})" for d in picked_days)
            detail_lines.append(f"**Days Off:** {date_list}")
        elif parsed_obj.action_type == "give_shift":
            src = d_slots[parsed_obj.source_slot_idx]  # type: ignore[index]
            detail_lines.append(
                f"**Giving Shift:** {src['day_str']} ({src['iso_date']}) • {src['shift']} • Van {src['vehicle']} ➔ **{parsed_obj.target_driver}**"
            )
        elif parsed_obj.action_type == "two_way_swap":
            src = d_slots[parsed_obj.source_slot_idx]  # type: ignore[index]
            tgt = t_slots[parsed_obj.target_slot_idx]  # type: ignore[index]
            detail_lines.append(
                f"**Trading:** Your {src['day_str']} ({src['shift']}, Van {src['vehicle']}) ⇄ "
                f"**{parsed_obj.target_driver}**'s {tgt['day_str']} ({tgt['shift']}, Van {tgt['vehicle']})"
            )
        elif parsed_obj.action_type == "claim_open_shift":
            tgt = o_slots[parsed_obj.target_slot_idx]  # type: ignore[index]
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
                use_container_width=True,
                key=f"ai_swap_confirm_btn_{selected_d1}",
            )
        with btn_c2:
            clear_btn = st.button(
                "✖️ Clear",
                use_container_width=True,
                key=f"ai_swap_clear_btn_{selected_d1}",
            )

        if clear_btn:
            st.session_state.pop("ai_swap_proposal", None)
            st.rerun()

        if confirm_btn:
            try:
                if parsed_obj.action_type == "time_off":
                    grouped: Dict[str, Tuple[List[int], ScheduleResult]] = {}
                    for k in parsed_obj.time_off_day_keys:
                        d_info = day_lookup[k]
                        wk_iso = str(d_info["week_of"])
                        if wk_iso not in grouped:
                            grouped[wk_iso] = ([], d_info["block_res"])
                        grouped[wk_iso][0].append(int(d_info["day_idx"]))

                    created_ids: List[str] = []
                    for wk_iso, (day_idx_list, b_res_item) in grouped.items():
                        pto_res = run_async(
                            _execute_time_off_submit(
                                driver_name=selected_d1,
                                week_of_iso=wk_iso,
                                selected_day_indices=day_idx_list,
                                block_res=b_res_item,
                                reason_notes=ai_notes.strip(),
                            )
                        )
                        _notify_on_new_driver_request(pto_res, blocks_list)
                        created_ids.append(pto_res.id)

                    _sync_session_schedule_from_db()
                    st.session_state.pop("ai_swap_proposal", None)
                    st.success(f"Submitted Time-Off request ({', '.join(created_ids)}) for {selected_d1}!")
                    st.rerun()

                elif parsed_obj.action_type == "give_shift":
                    src = d_slots[parsed_obj.source_slot_idx]  # type: ignore[index]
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
                    submit_res = run_async(_execute_swap_submit(payload))
                    _notify_on_new_driver_request(submit_res.request, blocks_list)
                    _sync_session_schedule_from_db()
                    st.session_state.pop("ai_swap_proposal", None)
                    st.success(f"Submitted giveaway request **{submit_res.id}** ({selected_d1} ➔ {parsed_obj.target_driver})!")
                    st.rerun()

                elif parsed_obj.action_type == "two_way_swap":
                    src = d_slots[parsed_obj.source_slot_idx]  # type: ignore[index]
                    tgt = t_slots[parsed_obj.target_slot_idx]  # type: ignore[index]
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
                    submit_res = run_async(_execute_swap_submit(payload))
                    _notify_on_new_driver_request(submit_res.request, blocks_list)
                    _sync_session_schedule_from_db()
                    st.session_state.pop("ai_swap_proposal", None)
                    st.success(f"Submitted 2-way swap request **{submit_res.id}** ({selected_d1} ⇄ {parsed_obj.target_driver})!")
                    st.rerun()

                elif parsed_obj.action_type == "claim_open_shift":
                    tgt = o_slots[parsed_obj.target_slot_idx]  # type: ignore[index]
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
                    submit_res = run_async(_execute_swap_submit(payload))
                    _notify_on_new_driver_request(submit_res.request, blocks_list)
                    _sync_session_schedule_from_db()
                    st.session_state.pop("ai_swap_proposal", None)
                    st.success(f"Submitted open-shift claim **{submit_res.id}** for {selected_d1}!")
                    st.rerun()
            except Exception as exc:
                st.error(f"Could not submit request: {exc}")


def _render_shift_swap_portal_tab(
    result: Optional[ScheduleResult] = None,
    cd: Optional[CycleDateConfig] = None,
    is_manager: Optional[bool] = None,
    published_blocks: Optional[List[Tuple[str, str, ScheduleResult, bool]]] = None,
) -> None:
    """
    Renders the `🔀 Shift Swap Portal` tab with full Multi-Block Schedule support:
    - Allows drivers to select any published 2-week schedule block (current or stacked upcoming block)
      and submit shift swaps or open-shift pickups for that block.
    - Allows managers to post open shifts and approve/decline swap requests across any published block.
    """
    result = result if result is not None else st.session_state.schedule_result
    cd = cd if cd is not None else result.cycle_dates
    if is_manager is None:
        is_manager = bool(st.session_state.get("authenticated_manager_email"))
    if published_blocks is None:
        published_blocks = _get_published_schedule_blocks()
    blocks_list: List[Tuple[str, str, ScheduleResult, bool]] = (
        published_blocks
        if published_blocks
        else [(cd.week1_start.isoformat(), f"Cycle: {cd.window_summary}", result, True)]
    )
    block_label_by_week_of = {
        b_id: f"Block {idx + 1}: {b_res.cycle_dates.window_summary}"
        for idx, (b_id, _, b_res, _) in enumerate(blocks_list)
    }

    with st.container(border=True):
        st.markdown("#### 🔀 Request Time Off / Days Off, Give a Shift, Shift Swaps & Open Shift Claims")
        st.caption(
            "Select the **2-Week Schedule Block**, choose your name, and pick **🎁 GIVE A SHIFT TO SOMEONE ELSE** "
            "(for another driver to pick up/cover your shift in one step), **🏖️ REQUEST TIME OFF / DAYS OFF** "
            "(to drop a scheduled shift or request PTO days), **★ OPEN SHIFTS** (to claim or move into an empty van), "
            "or a **Teammate** (to give them a shift or do a 2-way shift trade)."
        )

        if len(blocks_list) > 1:
            block_scope_choice = st.radio(
                "📅 Schedule Horizon for Shift / Time-Off Selection:",
                options=["ALL"] + [str(i) for i in range(len(blocks_list))],
                format_func=lambda v: (
                    f"📚 All Published Weeks Combined ({len(blocks_list) * 2} Weeks: "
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
            scoped_blocks_with_idx: List[Tuple[int, str, str, ScheduleResult, bool]] = (
                [(idx, b[0], b[1], b[2], b[3]) for idx, b in enumerate(blocks_list)]
                if block_scope_choice == "ALL"
                else [(int(block_scope_choice), *blocks_list[int(block_scope_choice)])]
            )
        else:
            scoped_blocks_with_idx = [(0, *blocks_list[0])]

        target_block_id, target_block_lbl, active_block_res, _ = (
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

        driver_names = [d.name for d in active_block_res.driver_profiles]
        open_slots_all: List[Dict[str, object]] = []
        for b_idx_num, b_wk_id, _, b_res_item, _ in scoped_blocks_with_idx:
             b_wk_iso = b_res_item.cycle_dates.week1_start.isoformat()
             for sl in _get_entity_scheduled_slots(b_res_item, OPEN_SHIFTS_KEY):
                sl_copy = dict(sl)
                g_wk = int(sl_copy["week_num"]) + (b_idx_num * 2)
                sl_copy["week_of"] = b_wk_iso
                sl_copy["block_idx"] = b_idx_num
                sl_copy["global_week_num"] = g_wk
                sl_copy["day_str"] = f"{sl_copy['day_str'].split(' (')[0]} (W{g_wk})"
                prefix_b = f"[B{b_idx_num + 1} • W{g_wk}] " if len(blocks_list) > 1 else ""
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
            d2_options = (
                [GIVE_SHIFT_PARTNER_KEY, TIME_OFF_PARTNER_KEY, OPEN_SHIFTS_KEY]
                + teammate_names
            )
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
                    format_func=lambda d_name: f"👤 {d_name} (Will Take Over Your Shift)",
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

        _render_ai_swap_assistant_box(
            selected_d1=selected_d1,
            teammate_names=teammate_names,
            scoped_blocks_with_idx=scoped_blocks_with_idx,
            blocks_list=blocks_list,
            open_slots_all=open_slots_all,
        )

        if is_time_off_mode:
            # Multi-block aware Time-Off day options: key is f"{b_wk_iso}|{d_idx}"
            day_info_map: Dict[str, str] = {}
            day_meta_map: Dict[str, Tuple[str, int, str, ScheduleResult]] = {}
            scheduled_day_keys: List[str] = []

            for b_idx_num, b_wk_id, _, b_res_item, _ in scoped_blocks_with_idx:
                b_wk_iso = b_res_item.cycle_dates.week1_start.isoformat()
                for d_idx, wk_num, d_lbl, iso_dt in b_res_item.cycle_dates.day_labels:
                    g_wk = wk_num + (b_idx_num * 2)
                    composite_key = f"{b_wk_iso}|{d_idx}"
                    shf_w, veh_w = b_res_item.driver_lookup.get((selected_d1, d_idx), ("OFF", "—"))
                    blk_prefix = f"[B{b_idx_num + 1} • W{g_wk}] " if len(blocks_list) > 1 else f"W{g_wk} • "
                    day_meta_map[composite_key] = (b_wk_iso, d_idx, f"{d_lbl} (W{g_wk})", b_res_item)
                    if shf_w != "OFF" and veh_w not in ("—", "GROUNDED"):
                        scheduled_day_keys.append(composite_key)
                        co_drv = _get_co_driver_on_slot(b_res_item, selected_d1, d_idx)
                        seat_info = _get_driver_exact_seat_key_on_day(b_res_item, selected_d1, d_idx)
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
                    key="swap_form_notes_pto",
                )
            with n_col2:
                st.write("")
                submit_pto_btn = st.button(
                    "📨 Submit Time-Off Request",
                    type="primary",
                    use_container_width=True,
                    key="btn_submit_pto_request",
                )

            if submit_pto_btn:
                if not selected_pto_keys:
                    st.error("Please select at least one day you need off.")
                else:
                    try:
                        # Group selected PTO days by their explicit 2-week block `week1_start.isoformat()`
                        grouped_by_block: Dict[str, Tuple[List[int], ScheduleResult]] = {}
                        for k in selected_pto_keys:
                            b_wk_iso, d_idx, _, b_res_item = day_meta_map[k]
                            resolved_wk_iso = b_res_item.cycle_dates.week1_start.isoformat() or b_wk_iso
                            if resolved_wk_iso not in grouped_by_block:
                                grouped_by_block[resolved_wk_iso] = ([], b_res_item)
                            grouped_by_block[resolved_wk_iso][0].append(d_idx)

                        created_ids: List[str] = []
                        total_emailed = 0
                        for b_wk_iso, (day_idx_list, b_res_item) in grouped_by_block.items():
                            pto_res = run_async(
                                _execute_time_off_submit(
                                    driver_name=selected_d1,
                                    week_of_iso=b_wk_iso,
                                    selected_day_indices=day_idx_list,
                                    block_res=b_res_item,
                                    reason_notes=notes_val,
                                )
                            )
                            email_res = _notify_on_new_driver_request(pto_res, blocks_list)
                            created_ids.append(pto_res.id)
                            total_emailed = max(total_emailed, len(email_res.get("recipients", [])))

                        _sync_session_schedule_from_db()
                        st.success(
                            f"Submitted Time-Off request ({', '.join(created_ids)}) for {selected_d1} and notified dispatch ({total_emailed} email recipient(s))!"
                        )
                        st.rerun()
                    except Exception as exc:
                        st.error(f"Could not submit time-off request: {exc}")

        else:
            # Build multi-block shift pools across all `scoped_blocks_with_idx`
            d1_slots: List[Dict[str, object]] = []
            d2_slots: List[Dict[str, object]] = []
            all_cycle_fallback_slots: List[Dict[str, object]] = []

            for b_idx_num, b_wk_id, _, b_res_item, _ in scoped_blocks_with_idx:
                b_wk_iso = b_res_item.cycle_dates.week1_start.isoformat()
                prefix_b = f"[B{b_idx_num + 1}] " if len(blocks_list) > 1 else ""
                for sl in _get_entity_scheduled_slots(b_res_item, selected_d1):
                    sl_c = dict(sl)
                    g_wk = int(sl_c["week_num"]) + (b_idx_num * 2)
                    sl_c["week_of"] = b_wk_iso
                    sl_c["block_res"] = b_res_item
                    sl_c["day_str"] = f"{sl_c['day_str'].split(' (')[0]} (W{g_wk})"
                    c_sz = int(sl_c.get("crew_size", 1) or 1)
                    co_d = sl_c.get("co_driver")
                    van_lbl_1 = f"👥 Van {sl_c['vehicle']} (2-Crew • Partner: {co_d})" if c_sz == 2 else f"Van {sl_c['vehicle']}"
                    sl_c["display"] = f"{prefix_b}{sl_c['day_str']} ({sl_c['iso_date']}) • {sl_c['shift']} • {van_lbl_1}"
                    d1_slots.append(sl_c)

                if open_mode != "giveaway":
                    for sl in _get_entity_scheduled_slots(b_res_item, effective_partner):
                        sl_c = dict(sl)
                        g_wk = int(sl_c["week_num"]) + (b_idx_num * 2)
                        sl_c["week_of"] = b_wk_iso
                        sl_c["block_res"] = b_res_item
                        sl_c["day_str"] = f"{sl_c['day_str'].split(' (')[0]} (W{g_wk})"
                        c_sz = int(sl_c.get("crew_size", 1) or 1)
                        co_d = sl_c.get("co_driver")
                        if effective_partner == OPEN_SHIFTS_KEY:
                            van_lbl = f"👥 OPEN Van {sl_c['vehicle']} (2-Crew • Partner: {co_d})" if c_sz == 2 else f"OPEN Van {sl_c['vehicle']}"
                        else:
                            van_lbl = f"👥 Van {sl_c['vehicle']} (2-Crew • Partner: {co_d})" if c_sz == 2 else f"Van {sl_c['vehicle']}"
                        sl_c["display"] = f"{prefix_b}{sl_c['day_str']} ({sl_c['iso_date']}) • {sl_c['shift']} • {van_lbl}"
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
                        key=f"swap_form_d1_slot_idx_{len(scoped_blocks_with_idx)}_{target_block_id}",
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
                        same_blk_d2 = [s for s in raw_d2_pool if s.get("week_of") == chosen_d1_slot.get("week_of")]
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
                        key=f"swap_form_d2_slot_idx_{len(scoped_blocks_with_idx)}_{target_block_id}",
                    )
                    chosen_d2_slot = d2_pool[d2_idx] if d2_pool else None

            # Bind `active_block_res`, `active_block_cd`, and `target_block_id` to the chosen slot's block!
            slot_for_blk = (
                (chosen_d1_slot or chosen_d2_slot)
                if open_mode in ("swap", "giveaway")
                else (chosen_d2_slot or chosen_d1_slot)
            )
            if slot_for_blk is not None and isinstance(slot_for_blk.get("block_res"), ScheduleResult):
                active_block_res = slot_for_blk["block_res"]
                active_block_cd = active_block_res.cycle_dates
                target_block_id = str(
                    slot_for_blk.get("week_of") or active_block_cd.week1_start.isoformat()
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
                partner_lbl = "★ OPEN SHIFT" if effective_partner == OPEN_SHIFTS_KEY else f"👤 {effective_partner}"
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
                    f"<div class='swap-slot-title'>{left_title}</div>"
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
            portal_qual_alerts: List[str] = []
            if open_mode != "giveaway" and chosen_d2_slot is not None:
                v2_check = str(chosen_d2_slot["vehicle"])
                if _get_vehicle_crew_size(v2_check, result=active_block_res) == 2:
                    if not _is_driver_two_person_qualified(selected_d1, result=active_block_res):
                        portal_qual_alerts.append(
                            f"🚫 Qualification Alert: {selected_d1} is not flagged as 2-Person Qualified for Van {v2_check}"
                        )
            if (
                open_mode in ("swap", "giveaway")
                and chosen_d1_slot is not None
                and effective_partner not in (OPEN_SHIFTS_KEY, TIME_OFF_PARTNER_KEY)
            ):
                v1_check = str(chosen_d1_slot["vehicle"])
                if _get_vehicle_crew_size(v1_check, result=active_block_res) == 2:
                    if not _is_driver_two_person_qualified(effective_partner, result=active_block_res):
                        portal_qual_alerts.append(
                            f"🚫 Qualification Alert: {effective_partner} is not flagged as 2-Person Qualified for Van {v1_check}"
                        )
            for q_alert in portal_qual_alerts:
                st.error(f"**{q_alert}** — Only drivers with **2-Person Qualified 👥** enabled should be assigned to or swap into 2-person crew vehicles.")

            # 1) Same-day double-booking conflict alerts & 2) >6 Consecutive Working Days Guardrail Flag
            if open_mode == "pickup" and chosen_d2_slot is not None:
                t_day = int(chosen_d2_slot["day_idx"])
                existing_shf, existing_veh = active_block_res.driver_lookup.get((selected_d1, t_day), ("OFF", "—"))
                if existing_shf != "OFF":
                    st.warning(
                        f"⚠️ **Conflict Alert:** {selected_d1} is already scheduled on **{chosen_d2_slot['day_str']}** "
                        f"({existing_shf}, Van {existing_veh}). Approving this pickup will reassign {selected_d1} on that day."
                    )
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
                d2_on_d1 = active_block_res.driver_lookup.get((effective_partner, d1_day), ("OFF", "—"))
                if d2_on_d1[0] != "OFF":
                    st.warning(
                        f"⚠️ **Conflict Alert:** {effective_partner} is already scheduled on **{chosen_d1_slot['day_str']}** "
                        f"({d2_on_d1[0]}, Van {d2_on_d1[1]}). Approving this shift giveaway will reassign {effective_partner} on that day."
                    )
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
            elif open_mode == "swap" and chosen_d1_slot is not None and chosen_d2_slot is not None:
                d1_day = int(chosen_d1_slot["day_idx"])
                d2_day = int(chosen_d2_slot["day_idx"])
                if d1_day != d2_day:
                    d1_on_d2 = active_block_res.driver_lookup.get((selected_d1, d2_day), ("OFF", "—"))
                    if d1_on_d2[0] != "OFF":
                        st.warning(
                            f"⚠️ **Conflict Alert:** {selected_d1} is already working on **{chosen_d2_slot['day_str']}** "
                            f"({d1_on_d2[0]}, Van {d1_on_d2[1]})."
                        )
                    if effective_partner != OPEN_SHIFTS_KEY:
                        d2_on_d1 = active_block_res.driver_lookup.get((effective_partner, d1_day), ("OFF", "—"))
                        if d2_on_d1[0] != "OFF":
                            st.warning(
                                f"⚠️ **Conflict Alert:** {effective_partner} is already working on **{chosen_d1_slot['day_str']}** "
                                f"({d2_on_d1[0]}, Van {d2_on_d1[1]})."
                            )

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
                    key="swap_form_notes",
                )
            with n_col2:
                st.write("")
                submit_btn_label = (
                    f"🎁 Give Shift to {effective_partner}"
                    if open_mode == "giveaway"
                    else "📨 Submit Shift Request"
                )
                submit_swap_btn = st.button(
                    submit_btn_label,
                    type="primary",
                    use_container_width=True,
                    key="btn_submit_swap_request",
                )

            if submit_swap_btn:
                if open_mode == "giveaway" and chosen_d1_slot is None:
                    st.error(f"Please select a shift for {selected_d1} to give away.")
                elif open_mode != "giveaway" and chosen_d2_slot is None:
                    st.error("Please select a valid target shift slot.")
                elif open_mode == "swap" and chosen_d1_slot is None:
                    st.error(f"Please select a shift for {selected_d1} to swap.")
                else:
                    try:
                        # Explicitly resolve the selected schedule block's `week1_start.isoformat()`
                        week_of_iso = str(
                            (chosen_d1_slot.get("week_of") if (open_mode in ("swap", "giveaway") and chosen_d1_slot) else None)
                            or (chosen_d2_slot.get("week_of") if chosen_d2_slot else None)
                            or active_block_cd.week1_start.isoformat()
                        )
                        if open_mode == "pickup":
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
                        elif open_mode == "giveaway":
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
                        else:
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

                        submit_res = run_async(_execute_swap_submit(payload))
                        email_res = _notify_on_new_driver_request(submit_res.request, blocks_list)
                        _sync_session_schedule_from_db()
                        action_sym = "🎁 ➔" if open_mode == "giveaway" else "⇄"
                        st.success(
                            f"Submitted request **{submit_res.id}** ({submit_res.request.driver1} {action_sym} {submit_res.request.driver2} for cycle `{week_of_iso}`) and notified {len(email_res.get('recipients', []))} recipient(s)!"
                        )
                        st.rerun()
                    except Exception as exc:
                        st.error(f"Could not submit shift swap request: {exc}")

    # --------------------------------------------------------------------------
    # Section B: Submitted Requests Log (Read-Only for Drivers; Actionable for Managers)
    # --------------------------------------------------------------------------
    if is_manager:
        with st.expander("🚨 Mark a Scheduled Shift as CALLED OUT (Tracks Driver Call-Out + Optional Open Shift Broadcast)", expanded=True):
            st.caption(
                "Marks a driver's scheduled shift as **Called Out** so it still counts toward their scheduled shifts "
                "and logs a Call-Out in the **📊 Call-Out & Reliability Stats** tab."
            )
            co_c0, co_c1, co_c2, co_c3 = st.columns([1.15, 1.15, 1.5, 1.2])
            with co_c0:
                co_blk_idx = st.selectbox(
                    "Schedule Block:",
                    options=list(range(len(blocks_list))),
                    format_func=lambda i: f"B{i + 1}: {blocks_list[i][2].cycle_dates.window_summary}",
                    key="mgr_callout_block_idx",
                )
            co_blk_id, _, co_blk_res, _ = blocks_list[co_blk_idx]
            co_blk_iso = co_blk_res.cycle_dates.week1_start.isoformat()
            co_driver_names = [d.name for d in co_blk_res.driver_profiles]
            with co_c1:
                co_driver_sel = st.selectbox(
                    "Driver Calling Out:",
                    options=co_driver_names,
                    key="mgr_callout_driver_sel",
                )
            co_driver_slots = _get_entity_scheduled_slots(co_blk_res, co_driver_sel)
            with co_c2:
                if co_driver_slots:
                    co_slot_idx = st.selectbox(
                        f"Select {co_driver_sel}'s Scheduled Shift:",
                        options=list(range(len(co_driver_slots))),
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
                if st.button(
                    "🚨 Record Shift as CALLED OUT",
                    type="primary",
                    use_container_width=True,
                    disabled=(chosen_co_slot is None),
                    key="btn_mgr_record_callout",
                ):
                    if chosen_co_slot is not None:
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
                            )
                        )
                        updated_blocks = _sync_session_schedule_from_db()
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
                            )
                            elig_str = ", ".join(email_blast.get("eligible_drivers", [])) or "None"
                            st.success(
                                f"Recorded Call-Out for **{co_driver_sel}** on **{co_rec.calendarDate}** (Van {c_veh_id}), vacated slot to OPEN, and emailed eligible drivers ({elig_str})!"
                            )
                        else:
                            st.success(
                                f"Marked **{co_driver_sel}** as **🚨 CALLED OUT** on **{co_rec.calendarDate}** ({c_shf_key}, Van {c_veh_id})!"
                            )
                        st.rerun()

        st.markdown("#### 🛠️ Manager Dispatch Tools & Request Approval Queue")
        with st.expander("🟢 Post / Vacate a Vehicle Slot as OPEN SHIFT (Call-Outs / Unassigned Vans)", expanded=False):
            m_col0, m_col1, m_col2, m_col3, m_col4 = st.columns([1.3, 1.3, 0.9, 0.9, 0.95])
            with m_col0:
                mgr_open_blk_idx = st.selectbox(
                    "Schedule Block:",
                    options=list(range(len(blocks_list))),
                    format_func=lambda i: f"B{i + 1}: {blocks_list[i][2].cycle_dates.window_summary}",
                    key="mgr_open_slot_block_idx",
                )
            mgr_blk_id, _, mgr_blk_res, _ = blocks_list[mgr_open_blk_idx]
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
                active_vids = [v.vehicle_id for v in mgr_blk_res.fleet if v.is_active] or ALL_VEHICLES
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
                    ["Morning", f"Morning{SEAT_2_SUFFIX}", "Afternoon", f"Afternoon{SEAT_2_SUFFIX}"]
                    if _get_vehicle_crew_size(open_vid, result=mgr_blk_res) == 2
                    else ["Morning", "Afternoon"]
                )
                open_shf = st.selectbox(
                    "Shift Window / Seat:",
                    options=shift_opts_for_open,
                    format_func=lambda s: f"{s} (Seat 1)" if (s in ("Morning", "Afternoon") and len(shift_opts_for_open) == 4) else s,
                    key="mgr_open_slot_shift",
                )
            with m_col4:
                st.write("")
                st.write("")
                if st.button("📌 Mark Slot as OPEN & Email Eligible Drivers", use_container_width=True, key="btn_mgr_mark_open"):
                    target_d_idx = day_map[open_day_lbl]
                    run_async(_execute_mark_slot_open(target_d_idx, open_vid, open_shf, block_week_of=mgr_blk_iso))
                    updated_blocks = _sync_session_schedule_from_db()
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
                    )
                    elig_names = ", ".join(email_blast.get("eligible_drivers", [])) or "None"
                    st.success(
                        f"Marked Day {target_d_idx} {open_shf} (Van {open_vid}) as OPEN on `{mgr_blk_iso}` and emailed eligible off-duty drivers ({elig_names})!"
                    )
                    st.rerun()

        with st.expander("📧 Email Alert Center: Broadcast Open Shifts, View Sent Log & Configure SMTP", expanded=False):
            em_tab_blast, em_tab_log, em_tab_cfg = st.tabs(
                [
                    "📣 Broadcast Open Shift Email Alert",
                    f"📬 Sent Email Activity Log ({len(st.session_state.get('email_dispatch_log', []))})",
                    "⚙️ SMTP & Driver Email Settings",
                ]
            )
            with em_tab_blast:
                st.caption("Select any open vehicle slot across your published schedule blocks to email all eligible, available off-duty drivers (automatically filtering out drivers who would exceed 6 consecutive working days).")
                b_col1, b_col2 = st.columns([1.1, 1.9])
                with b_col1:
                    blast_blk_idx = st.selectbox(
                        "Published Block:",
                        options=list(range(len(blocks_list))),
                        format_func=lambda i: f"B{i + 1}: {blocks_list[i][2].cycle_dates.window_summary}",
                        key="email_blast_blk_idx",
                    )
                _, _, blast_res, _ = blocks_list[blast_blk_idx]
                open_slots_for_blast = _get_entity_scheduled_slots(blast_res, OPEN_SHIFTS_KEY)
                with b_col2:
                    if not open_slots_for_blast:
                        st.info("No open shifts currently in this block. Use 'Post / Vacate a Vehicle Slot as OPEN SHIFT' above to create one.")
                        chosen_blast_slot = None
                    else:
                        blast_slot_idx = st.selectbox(
                            "Select Open Shift to Broadcast via Email:",
                            options=list(range(len(open_slots_for_blast))),
                            format_func=lambda i: str(open_slots_for_blast[i]["display"]),
                            key="email_blast_slot_select",
                        )
                        chosen_blast_slot = open_slots_for_blast[blast_slot_idx]

                if chosen_blast_slot is not None:
                    b_day = int(chosen_blast_slot["day_idx"])
                    b_shf = str(chosen_blast_slot["raw_shift"])
                    b_veh = str(chosen_blast_slot["vehicle"])
                    elig_list = _find_eligible_drivers_for_open_shift(
                        blast_res,
                        day_idx=b_day,
                        raw_shift=b_shf,
                        match_shift_type_only=True,
                        blocks_list=blocks_list,
                        vehicle_id=b_veh,
                    )
                    safe_names = [f"{d.name} ({em})" for d, em, ex6 in elig_list if not ex6]
                    flagged_names = [f"{d.name} (⚠️ >6 Consec Days)" for d, _, ex6 in elig_list if ex6]
                    st.markdown(
                        f"**Eligible Off-Duty {b_shf} Drivers (≤6 Consecutive Days):** "
                        + (", ".join(safe_names) if safe_names else "None")
                    )
                    if flagged_names:
                        st.caption(f"Excluded due to >6 consecutive working days guardrail: {', '.join(flagged_names)}")

                    custom_blast_note = st.text_input(
                        "Optional Custom Message to Include in Email:",
                        placeholder="e.g., Urgent coverage needed for Thursday morning route",
                        key="email_blast_custom_note",
                    )
                    if st.button("📧 Send Open Shift Email Alert Now", type="primary", key="btn_send_open_blast"):
                        blast_out = _notify_eligible_drivers_of_open_shift(
                            blast_res,
                            day_idx=b_day,
                            vehicle_id=b_veh,
                            raw_shift=b_shf,
                            reason_context=custom_blast_note.strip() or "Manager Open Shift Broadcast",
                            blocks_list=blocks_list,
                        )
                        st.success(
                            f"Dispatched Open Shift email alert to {len(blast_out.get('recipients', []))} recipient(s) ({', '.join(blast_out.get('eligible_drivers', []))})!"
                        )
                        st.rerun()

            with em_tab_log:
                logs = st.session_state.get("email_dispatch_log", [])
                if not logs:
                    st.info("No emails dispatched yet. Submitting requests, approving requests, or posting open shifts will log all email notifications here.")
                else:
                    latest_item = logs[0]
                    g_url = latest_item.get("gmail_url", "")
                    m_url = latest_item.get("mailto_url", "")
                    if g_url or m_url:
                        st.markdown(
                            f"**Latest Notification Quick-Send Fallback:** "
                            f"[📨 Open Latest Email in Gmail Web Compose]({g_url}) &nbsp;|&nbsp; "
                            f"[✉️ Open in Default Email App (`mailto:`)]({m_url})"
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
                    st.dataframe(log_df, use_container_width=True, hide_index=True)
                    with st.expander("🔍 Inspect Latest Email Message Body", expanded=False):
                        st.code(latest_item["body"], language="text")

            with em_tab_cfg:
                cur_smtp = _get_smtp_configuration()
                st.info(
                    "💡 **How to Enable Automatic Background Emails with Gmail:**\n"
                    "1. Keep **SMTP Host** as `smtp.gmail.com` and **Port** as `587` (STARTTLS) or `465` (SSL).\n"
                    "2. Enter your dispatch email address (e.g., `dispatch.lead@example.com`) as **SMTP Username**.\n"
                    "3. Enter a 16-character **Google App Password** (created at `myaccount.google.com/apppasswords`) in **SMTP App Password** and click **💾 Save SMTP Settings to PostgreSQL**."
                )
                s_c1, s_c2, s_c3 = st.columns([1.3, 0.7, 1.0])
                with s_c1:
                    smtp_h = st.text_input("SMTP Host:", value=cur_smtp["host"], placeholder="smtp.gmail.com", key="ui_smtp_host")
                with s_c2:
                    smtp_p = st.number_input("SMTP Port (587 or 465):", min_value=1, max_value=65535, value=int(cur_smtp["port"]), key="ui_smtp_port")
                with s_c3:
                    smtp_f = st.text_input("From Email:", value=cur_smtp["from_email"], placeholder="dispatch.lead@example.com", key="ui_smtp_from")
                s_c4, s_c5 = st.columns(2)
                with s_c4:
                    smtp_u = st.text_input("SMTP Username (Email Address):", value=cur_smtp["user"], placeholder="dispatch.lead@example.com", key="ui_smtp_user")
                with s_c5:
                    smtp_pw = st.text_input("SMTP App Password (16 chars):", value=cur_smtp["password"], type="password", key="ui_smtp_pw")

                btn_s1, btn_s2 = st.columns(2)
                with btn_s1:
                    if st.button("💾 Save SMTP Settings to PostgreSQL", type="primary", use_container_width=True, key="btn_save_smtp_cfg"):
                        new_smtp_dict = {
                            "host": smtp_h.strip() or "smtp.gmail.com",
                            "port": int(smtp_p),
                            "user": smtp_u.strip(),
                            "from_email": smtp_f.strip() or smtp_u.strip(),
                        }
                        st.session_state["smtp_password"] = smtp_pw.strip()
                        st.session_state["persisted_smtp_config"] = dict(new_smtp_dict)
                        run_async(_save_email_settings_and_log_to_db(smtp_config=new_smtp_dict))
                        st.success("Saved SMTP configuration permanently to PostgreSQL!")
                with btn_s2:
                    if st.button("🧪 Save & Send Test Email Now", use_container_width=True, key="btn_test_smtp_cfg"):
                        new_smtp_dict = {
                            "host": smtp_h.strip() or "smtp.gmail.com",
                            "port": int(smtp_p),
                            "user": smtp_u.strip(),
                            "from_email": smtp_f.strip() or smtp_u.strip(),
                        }
                        st.session_state["smtp_password"] = smtp_pw.strip()
                        st.session_state["persisted_smtp_config"] = dict(new_smtp_dict)
                        run_async(_save_email_settings_and_log_to_db(smtp_config=new_smtp_dict))
                        test_recip = smtp_u.strip() or st.session_state.get("authenticated_manager_email") or DEFAULT_DESIGNATED_MANAGER_EMAILS[0]
                        test_res = _send_hub_email_notification(
                            recipients=[test_recip],
                            subject="✅ Seattle Hub Scheduler — Test Email Notification",
                            body=(
                                "This is a live test email from your Seattle Hub Driver Scheduling & Shift Swap Portal.\n\n"
                                f"SMTP Host: {new_smtp_dict['host']}:{new_smtp_dict['port']}\n"
                                f"Sent At: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
                            ),
                            category="SMTP Test",
                        )
                        if test_res.get("sent"):
                            st.success(f"✅ Test email delivered via SMTP to **{test_recip}**!")
                        else:
                            st.warning(
                                f"⚠️ Automatic SMTP send returned: `{test_res.get('error')}` — "
                                f"You can also [📨 Click Here to Send via Gmail Web]({test_res.get('gmail_url', '')})."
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
            format_func=lambda w: "All Schedule Blocks" if w == "ALL" else block_label_by_week_of.get(w, f"Week of {w}"),
            key="swap_queue_block_filter",
        )
    with q_col3:
        queue_search = st.text_input(
            "Search Driver, Van, or Day",
            placeholder="e.g., Alex, OPEN SHIFTS, Van 745...",
            key="swap_queue_search_input",
        )
    with q_col4:
        st.write("")
        st.write("")
        if st.button("🔄 Refresh Queue", use_container_width=True, key="btn_refresh_swap_queue"):
            _sync_session_schedule_from_db()
            st.rerun()

    swap_list: List[SwapRequestResponse] = run_async(
        _execute_list_swaps(
            status_filter=None if queue_status_filter == "ALL" else queue_status_filter,
            week_of=None if queue_block_filter == "ALL" else queue_block_filter,
        )
    )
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
            or q_low in (r.notes or "").lower()
        ]

    if not swap_list:
        st.info("No shift swap or open-shift requests match the current filter.")
        return

    queue_rows = []
    consec_flags_by_id: Dict[str, Optional[str]] = {}
    qual_flags_by_id: Dict[str, Optional[str]] = {}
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
                        else ("➕ Open Pickup" if r.openShiftRequestMode == "pickup" else "🔄 Shift Trade")
                    )
                ),
                "Requesting Driver": f"{r.driver1} • {r.driver1Day} ({r.driver1Shift}"
                + (f", Van {r.driver1Vehicle})" if r.driver1Vehicle else ")"),
                "Target Shift / Partner": f"{r.driver2} • {r.driver2Day} ({r.driver2Shift}"
                + (f", Van {r.driver2Vehicle})" if r.driver2Vehicle else ")"),
                "2-Person Qualification Check": q_flag if q_flag else "✅ Qualified / Solo OK",
                "Consecutive Days Check": f"🚨 {c_flag}" if c_flag else "✅ ≤6 Days OK",
                "Notes": r.notes,
                "Submitted": r.submittedAt,
            }
        )

    queue_df = pd.DataFrame(queue_rows)
    st.dataframe(
        _style_swap_queue_dataframe(queue_df),
        use_container_width=True,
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
                    + (f" [{qual_flags_by_id[rid]}]" if qual_flags_by_id.get(rid) else "")
                    + (f" 🚨 [{consec_flags_by_id[rid]}]" if consec_flags_by_id[rid] else "")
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
        with act_col2:
            st.write("")
            st.write("")
            approve_clicked = st.button(
                "✅ Approve & Apply",
                type="primary",
                use_container_width=True,
                key="btn_approve_swap_req",
            )
        with act_col3:
            st.write("")
            st.write("")
            decline_clicked = st.button(
                "❌ Decline",
                use_container_width=True,
                key="btn_decline_swap_req",
            )
        with act_col4:
            st.write("")
            st.write("")
            pending_clicked = st.button(
                "⏳ Reset Pending",
                use_container_width=True,
                key="btn_pending_swap_req",
            )

        if approve_clicked or decline_clicked or pending_clicked:
            new_status_val = (
                "Approved"
                if approve_clicked
                else ("Declined" if decline_clicked else "Pending")
            )
            status_payload = SwapStatusUpdatePayload(status=new_status_val)
            try:
                mut_res = run_async(
                    _execute_swap_status_update(selected_req_id, status_payload)
                )
                req_obj = mut_res.request

                # Immediately sync session cache from PostgreSQL BEFORE any email helper
                # runs so that `st.session_state.schedule_result` and `stacked_blocks_raw`
                # hold the post-mutation DB state and cannot be overwritten by stale state.
                updated_blocks = _sync_session_schedule_from_db()
                target_b_res = next(
                    (b[2] for b in updated_blocks if b[0] == req_obj.weekOf),
                    st.session_state.schedule_result,
                )

                # Status decision email is consolidated through `src.email_service.send_status_notification_email`
                # inside `_execute_swap_status_update` / `update_swap_status_db`. Persist the updated log once synced.
                _persist_email_dispatch_log_safely()

                # If an approved Time-Off / Swap into OPEN SHIFTS vacated a shift, email eligible off-duty drivers!
                if new_status_val == "Approved":
                    if _is_time_off_request(req_obj.driver2, req_obj.notes):
                        fake_orm = SwapRequest(
                            notes=req_obj.notes,
                            driver1DayIdx=req_obj.driver1DayIdx,
                            driver1Shift=req_obj.driver1Shift,
                            driver1Vehicle=req_obj.driver1Vehicle,
                        )
                        _, vac_map = _extract_pto_days_and_slots(fake_orm)
                        for v_day_idx, (v_shf, v_vid) in vac_map.items():
                            _notify_eligible_drivers_of_open_shift(
                                target_b_res,
                                day_idx=v_day_idx,
                                vehicle_id=v_vid,
                                raw_shift=v_shf,
                                reason_context=f"Vacated via approved Time-Off ({req_obj.id})",
                                blocks_list=updated_blocks,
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
                        )

                # Final cache sync prior to rerun
                _sync_session_schedule_from_db()

                sched_msg = (
                    f" & updated live schedule block (`{mut_res.request.weekOf}`)"
                    if mut_res.scheduleUpdated
                    else ""
                )
                st.success(
                    f"Request **{mut_res.id}** marked as **{mut_res.status}**{sched_msg} and email notifications dispatched!"
                )
                st.rerun()
            except Exception as exc:
                st.error(f"Failed to update status for {selected_req_id}: {exc}")
