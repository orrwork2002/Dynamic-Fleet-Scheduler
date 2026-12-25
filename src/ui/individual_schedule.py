from __future__ import annotations

import html
import logging
from collections.abc import MutableMapping, Sequence
from datetime import date
from typing import Any, cast

import pandas as pd
import streamlit as st
from pandas.io.formats.style import Styler
from sqlalchemy.exc import SQLAlchemyError

from src.auth import (
    AuthContext,
    AuthorizationError,
    authenticate_driver_pin,
    clear_driver_pin_session,
    get_current_auth_context,
    register_driver_pin,
    snapshot_auth_session_state,
    sync_auth_session_state,
)
from src.auth_store import DriverPinAlreadySetError, get_driver_pin_status
from src.calendar_export import (
    _build_google_calendar_event_Links,
    _generate_driver_ics_calendar,
    build_driver_ics_filename,
)
from src.database import DatabaseConfigurationError
from src.guardrails import _evaluate_driver_consecutive_streak
from src.history_store import run_async
from src.mid_cycle_freeze import calendar_weekday_idx
from src.models import (
    MAX_CONSECUTIVE_DAYS_LIMIT,
    DriverProfile,
    ScheduleResult,
    _get_co_driver_on_slot,
    _get_vehicle_crew_size,
    _is_driver_fill_in,
    _is_driver_two_person_qualified,
    _parse_shift_and_seat,
    get_hub_today,
    is_worked_driver_lookup_entry,
    normalize_driver_name,
)
from src.performance_models import CanonicalDriverIdentity
from src.schedule_block_windows import (
    analyze_published_block_coverage,
    classify_block_role_badge,
)
from src.serialization import (
    _build_archived_driver_profile,
    _collect_grid_driver_shift_votes,
)
from src.swap_routes import CallOutRecordResponse, _execute_list_call_out_records
from src.ui.performance_tab import (
    PERFORMANCE_TAB_LABEL,
    SUBVIEW_DRIVER_SCORECARDS,
    request_performance_navigation,
)

logger = logging.getLogger(__name__)


def _resolve_driver_profile_for_view(
    result: ScheduleResult,
    driver_name: str,
    blocks: Sequence[tuple[str, str, ScheduleResult, bool]] | None = None,
) -> DriverProfile:
    """
    Returns the matching `DriverProfile` for `driver_name` from `result` or `blocks`,
    falling back to a reconstructed archived `Inactive` profile rather than an unrelated driver.
    """
    target_low = str(driver_name or "").strip().lower()
    for d in result.driver_profiles:
        if d.name.strip().lower() == target_low:
            return d
    for _, _, b_res, _ in blocks or ():
        for d in b_res.driver_profiles:
            if d.name.strip().lower() == target_low:
                return d
    shift_votes = _collect_grid_driver_shift_votes(result.grid_lookup)
    for _, _, b_res, _ in blocks or ():
        for g_name, b_votes in _collect_grid_driver_shift_votes(
            b_res.grid_lookup
        ).items():
            cur = shift_votes.setdefault(g_name, {"Morning": 0, "Afternoon": 0})
            cur["Morning"] = cur.get("Morning", 0) + b_votes.get("Morning", 0)
            cur["Afternoon"] = cur.get("Afternoon", 0) + b_votes.get("Afternoon", 0)
    votes_for_drv = next(
        (v for k, v in shift_votes.items() if k.strip().lower() == target_low),
        None,
    )
    return _build_archived_driver_profile(driver_name, shift_votes=votes_for_drv)


def _can_view_driver_private_details(
    driver_name: str,
    auth_context: AuthContext | None = None,
) -> bool:
    """
    Returns True when the caller is an authenticated Dispatch Manager or holds a
    verified personal Driver PIN matching `driver_name`.
    """
    ctx = auth_context if auth_context is not None else get_current_auth_context()
    if ctx.is_manager:
        return True
    if not ctx.driver_pin_verified or not ctx.driver_name:
        return False
    canonical_target = normalize_driver_name(str(driver_name or "")).strip().lower()
    canonical_caller = normalize_driver_name(str(ctx.driver_name)).strip().lower()
    return bool(canonical_target) and canonical_target == canonical_caller


def _resolve_scorecard_driver_key(driver_name: str) -> str | None:
    """Resolves a scheduler driver name into its canonical performance scorecard key."""
    normalized = normalize_driver_name(str(driver_name or "")).strip()
    if not normalized:
        return None
    try:
        return CanonicalDriverIdentity.for_scheduler(normalized).canonical_key
    except (TypeError, ValueError):
        return None


def _render_manager_scorecard_shortcut(
    driver_name: str,
    *,
    key_prefix: str,
    auth_context: AuthContext | None = None,
    db_degraded: bool = False,
) -> None:
    """Renders a Manager-only shortcut to open the selected driver's Performance Scorecard."""
    ctx = auth_context if auth_context is not None else get_current_auth_context()
    if not ctx.is_manager:
        return

    canonical_key = _resolve_scorecard_driver_key(driver_name)
    shortcut_key_suffix = canonical_key if canonical_key is not None else "invalid"
    if st.button(
        f"📈 Open {driver_name}'s Performance Scorecard",
        key=f"perf_indiv_open_scorecard_{key_prefix}_{shortcut_key_suffix}",
        disabled=db_degraded,
    ):
        if canonical_key is None:
            st.info("Unable to open a performance scorecard for this driver selection.")
            return
        try:
            request_performance_navigation(
                cast(MutableMapping[str, Any], st.session_state),
                subview=SUBVIEW_DRIVER_SCORECARDS,
                driver_key=canonical_key,
                source="Individual Schedule",
                auth_context=ctx,
            )
        except AuthorizationError:
            st.error(
                "Dispatch Manager authorization is required to view Performance & Rankings."
            )
            return
        except ValueError:
            st.info("Unable to open a performance scorecard for this driver selection.")
            return
        st.success(
            f"Performance Scorecard queued for **{driver_name}** — open the "
            f"**{PERFORMANCE_TAB_LABEL}** tab (Tab 9) to view it."
        )


def _has_eligible_open_pickup_slot(
    result: ScheduleResult,
    prof: DriverProfile,
    day_idx: int,
) -> bool:
    """
    Returns True iff `prof` is available and off on `day_idx` AND at least one
    `OPEN (Unfilled)` slot exists on `day_idx` matching `prof.shift_type` and
    2-person qualification requirements.
    """
    cal_wkday = calendar_weekday_idx(result.cycle_dates.week1_start, day_idx)
    if cal_wkday not in prof.available_weekdays or day_idx in prof.unavailable_days:
        return False

    cur_shift, cur_veh = result.driver_lookup.get((prof.name, day_idx), ("OFF", "—"))
    if is_worked_driver_lookup_entry(cur_shift, cur_veh):
        return False
    if str(cur_shift).strip().upper().startswith("CALLED OUT"):
        return False

    driver_shift_lower = prof.shift_type.strip().lower()
    driver_two_person = _is_driver_two_person_qualified(prof, result=result)

    for (t_idx, veh_id, shift_key), val in result.grid_lookup.items():
        if int(t_idx) != int(day_idx):
            continue
        val_clean = str(val or "").strip()
        if not val_clean.upper().startswith("OPEN"):
            continue
        base_shift, seat_num = _parse_shift_and_seat(str(shift_key))
        if base_shift.strip().lower() != driver_shift_lower:
            continue
        needs_two_person = (
            seat_num >= 2 or _get_vehicle_crew_size(veh_id, result=result) >= 2
        )
        if needs_two_person and not driver_two_person:
            continue
        return True
    return False


def _get_driver_callouts_by_date(
    driver_name: str,
    *,
    auth_context: AuthContext | None = None,
) -> dict[str, CallOutRecordResponse]:
    """
    Loads persisted call-out records for `driver_name` keyed by `YYYY-MM-DD` date string.
    Requires Manager role or verified Driver PIN matching `driver_name`; logs DB errors
    and displays a sanitized warning banner rather than silently swallowing failures.
    """
    ctx = auth_context if auth_context is not None else get_current_auth_context()
    if not _can_view_driver_private_details(driver_name, ctx):
        return {}
    try:
        db_callouts: list[CallOutRecordResponse] = run_async(
            _execute_list_call_out_records(auth_context=ctx)
        )
        return {
            c.calendarDate[:10]: c
            for c in db_callouts
            if c.driver.strip().lower() == driver_name.strip().lower()
        }
    except AuthorizationError:
        return {}
    except (
        SQLAlchemyError,
        DatabaseConfigurationError,
        OSError,
        TimeoutError,
        RuntimeError,
    ):
        logger.exception("Failed to load call-out records for driver %s.", driver_name)
        st.warning(
            "Unable to load personal call-out records from PostgreSQL right now. "
            "Showing schedule slots only."
        )
        return {}


def _render_driver_pin_gate(
    driver_name: str,
    *,
    key_prefix: str,
    db_degraded: bool = False,
) -> None:
    """Renders an inline personal Driver PIN verification or first-time registration control."""
    try:
        pin_status = run_async(get_driver_pin_status(driver_name))
        has_pin = bool(pin_status.has_pin)
    except (
        SQLAlchemyError,
        DatabaseConfigurationError,
        OSError,
        TimeoutError,
        RuntimeError,
    ):
        logger.exception("Failed to check Driver PIN status for %s.", driver_name)
        st.warning(
            "Unable to check Driver PIN status right now. Personal call-out details remain hidden."
        )
        return

    with st.expander(
        f"🔐 Verify Personal PIN for {driver_name} to View Own Call-Outs & Personal Details",
        expanded=False,
    ):
        if has_pin:
            st.caption(
                "Enter your personal 4–6 digit Driver PIN to unlock your call-out history "
                "and personal schedule notices. Forgot your PIN? Ask a Dispatch Manager to reset it."
            )
            with st.form(
                f"{key_prefix}_drv_pin_verify_form_{driver_name}", clear_on_submit=True
            ):
                pin_val = st.text_input(
                    "Personal Driver PIN (4–6 digits):",
                    type="password",
                    max_chars=6,
                    key=f"{key_prefix}_drv_pin_verify_{driver_name}",
                )
                if st.form_submit_button(
                    "🔓 Verify My Driver PIN",
                    type="primary",
                    disabled=db_degraded,
                ):
                    auth_snapshot = snapshot_auth_session_state()
                    try:
                        ok, err_msg = run_async(
                            authenticate_driver_pin(
                                driver_name,
                                pin_val,
                                session_state=auth_snapshot,
                            )
                        )
                    except AuthorizationError as exc:
                        st.error(str(exc))
                    except (
                        SQLAlchemyError,
                        DatabaseConfigurationError,
                        OSError,
                        TimeoutError,
                        RuntimeError,
                    ):
                        logger.exception(
                            "Failed to verify Driver PIN for %s.", driver_name
                        )
                        st.error(
                            "Unable to verify Driver PIN right now. Please try again."
                        )
                    else:
                        if ok:
                            sync_auth_session_state(auth_snapshot)
                            st.success(
                                f"Verified personal Driver PIN for **{driver_name}**."
                            )
                            st.rerun()
                        else:
                            st.error(err_msg)
                    finally:
                        sync_auth_session_state(auth_snapshot)
        else:
            st.caption(
                f"No personal PIN is set yet for **{driver_name}**. Register a 4–6 digit PIN "
                "to protect your personal call-outs and shift swap submissions. "
                "Avoid easy-to-guess patterns like `0000`, `1111`, `1234`, `4321`, `1212`, "
                "`1122`, or `2580`."
            )
            with st.form(
                f"{key_prefix}_drv_pin_setup_form_{driver_name}", clear_on_submit=True
            ):
                new_pin = st.text_input(
                    "Choose a 4–6 Digit Personal PIN:",
                    type="password",
                    max_chars=6,
                    key=f"{key_prefix}_drv_pin_setup_{driver_name}",
                )
                confirm_pin = st.text_input(
                    "Confirm Personal PIN:",
                    type="password",
                    max_chars=6,
                    key=f"{key_prefix}_drv_pin_setup_confirm_{driver_name}",
                )
                if st.form_submit_button(
                    "🛡️ Register My Driver PIN",
                    type="primary",
                    disabled=db_degraded,
                ):
                    if new_pin.strip() != confirm_pin.strip():
                        st.error("PIN entries do not match.")
                    else:
                        auth_snapshot = snapshot_auth_session_state()
                        try:
                            run_async(
                                register_driver_pin(
                                    driver_name,
                                    new_pin.strip(),
                                    session_state=auth_snapshot,
                                )
                            )
                        except (
                            ValueError,
                            DriverPinAlreadySetError,
                            AuthorizationError,
                        ) as exc:
                            st.error(str(exc))
                        except (
                            SQLAlchemyError,
                            DatabaseConfigurationError,
                            OSError,
                            TimeoutError,
                            RuntimeError,
                        ):
                            logger.exception(
                                "Failed to register Driver PIN for %s.", driver_name
                            )
                            st.error(
                                "Unable to register Driver PIN right now. Please try again."
                            )
                        else:
                            sync_auth_session_state(auth_snapshot)
                            st.success(
                                f"Personal Driver PIN registered for **{driver_name}**!"
                            )
                            st.rerun()
                        finally:
                            sync_auth_session_state(auth_snapshot)


def _build_individual_dataframe(
    result: ScheduleResult,
    driver_name: str,
    week_offset: int = 0,
    block_tag: str = "",
    driver_callouts_by_date: dict[str, CallOutRecordResponse] | None = None,
    today: date | None = None,
    *,
    show_private_details: bool | None = None,
    auth_context: AuthContext | None = None,
    mask_callout_names: bool | None = None,
    verified_driver_name: str | None = None,
) -> pd.DataFrame:
    """Builds the 14-day schedule table for a single selected driver with semantic badges."""
    prof = _resolve_driver_profile_for_view(result, driver_name)
    freeze_cutoff = max(0, int(result.config.freeze_before_day_idx))
    today_iso = (today or get_hub_today()).isoformat()
    current_week_nums = {
        wk_num
        for _, wk_num, _, iso_d in result.cycle_dates.day_labels
        if iso_d[:10] == today_iso
    }
    ctx = auth_context if auth_context is not None else get_current_auth_context()
    can_view_private = (
        show_private_details
        if show_private_details is not None
        else _can_view_driver_private_details(driver_name, ctx)
    )
    eff_mask_callouts = (
        (not ctx.is_manager) if mask_callout_names is None else bool(mask_callout_names)
    )
    eff_verified_self = (
        verified_driver_name
        if verified_driver_name is not None
        else (ctx.driver_name if ctx.driver_pin_verified else None)
    )
    callouts_map = (
        (
            driver_callouts_by_date
            if driver_callouts_by_date is not None
            else _get_driver_callouts_by_date(driver_name)
        )
        if can_view_private
        else {}
    )
    rows = []
    for day_idx, week_num, day_label, iso_date in result.cycle_dates.day_labels:
        shift_win, veh = result.driver_lookup.get((driver_name, day_idx), ("OFF", "—"))
        cal_wkday = calendar_weekday_idx(result.cycle_dates.week1_start, day_idx)
        weekday_avail = cal_wkday in prof.available_weekdays and (
            day_idx not in prof.unavailable_days
        )
        is_locked = day_idx < freeze_cutoff
        is_current_week = week_num in current_week_nums
        is_today = iso_date[:10] == today_iso

        co_rec = callouts_map.get(iso_date[:10]) if can_view_private else None
        raw_called_out = (co_rec is not None) or str(
            shift_win
        ).strip().upper().startswith("CALLED OUT")
        is_called_out = raw_called_out and can_view_private
        is_working = (
            is_worked_driver_lookup_entry(shift_win, veh) and not raw_called_out
        )

        if is_called_out:
            co_shf = (
                co_rec.shift
                if co_rec is not None
                else shift_win.replace("CALLED OUT (", "").rstrip(")")
            )
            co_veh = co_rec.vehicle if co_rec is not None else veh
            status_str = "🚨 CALLED OUT (Scheduled)"
            shift_str = f"🚨 {co_shf} (Called Out)"
            veh_str = f"🚐 Van {co_veh} (Called Out)"
        elif is_working:
            co_driver = _get_co_driver_on_slot(
                result,
                driver_name,
                day_idx,
                mask_callout_names=eff_mask_callouts,
                verified_driver_name=eff_verified_self,
            )
            status_str = "🟢 ON SHIFT (Locked)" if is_locked else "🟢 ON SHIFT"
            shift_str = "☀️ Morning" if shift_win == "Morning" else f"🌇 {shift_win}"
            veh_str = (
                f"🚐 Van {veh} • Partner: {co_driver}" if co_driver else f"🚐 Van {veh}"
            )
        else:
            status_str = "⚪ Day Off" if weekday_avail else "🚫 Unavailable (Off)"
            shift_str = "—"
            veh_str = "—"

        disp_wk = week_num + week_offset
        week_lbl = (
            f"🟢 Week {disp_wk} (Current)" if is_current_week else f"Week {disp_wk}"
        )
        base_day_lbl = f"🔒 {day_label}" if is_locked else day_label
        day_lbl = f"🟢 TODAY • {base_day_lbl}" if is_today else base_day_lbl

        row_dict: dict[str, Any] = {}
        if block_tag:
            row_dict["Schedule Block"] = block_tag
        row_dict.update(
            {
                "Week": week_lbl,
                "Day": day_lbl,
                "Calendar Date": iso_date,
                "Status": status_str,
                "Shift Window": shift_str,
                "Assigned Vehicle": veh_str,
                "Availability": "✅ Available" if weekday_avail else "🚫 Unavailable",
            }
        )
        rows.append(row_dict)
    return pd.DataFrame(rows)


def _style_individual_dataframe(
    df: pd.DataFrame,
    today: date | None = None,
) -> Styler:
    """Highlights scheduled workdays in vivid emerald/blue, call-outs in crimson, current week in green, and dims off/unavailable rows."""
    today_iso = (today or get_hub_today()).isoformat()

    def _style_row(row: pd.Series) -> list[str]:
        status_val = str(row.get("Status", ""))
        shift_val = str(row.get("Shift Window", ""))
        is_current_week = "(Current)" in str(row.get("Week", ""))
        is_today = str(row.get("Calendar Date", ""))[:10] == today_iso

        if "CALLED OUT" in status_val:
            base_style = "background-color: rgba(244, 63, 94, 0.26); color: #fda4af; font-weight: 800;"
        elif "ON SHIFT" in status_val:
            if "Morning" in shift_val:
                base_style = "background-color: rgba(14, 165, 233, 0.20); color: #f8fafc; font-weight: 700;"
            else:
                base_style = "background-color: rgba(245, 158, 11, 0.20); color: #f8fafc; font-weight: 700;"
        elif "Unavailable" in status_val:
            base_style = "background-color: rgba(15, 23, 42, 0.35); color: #475569;"
        else:
            base_style = "background-color: rgba(15, 23, 42, 0.55); color: #64748b;"

        styles: list[str] = []
        for col in df.columns:
            if col == "Week" and is_current_week:
                styles.append(
                    "background-color: rgba(74, 222, 128, 0.24); color: #bbf7d0; font-weight: 800;"
                )
            elif col in ("Day", "Calendar Date") and is_today:
                styles.append(
                    "background-color: rgba(74, 222, 128, 0.20); color: #dcfce7; font-weight: 800;"
                )
            else:
                styles.append(base_style)
        return styles

    return df.style.apply(_style_row, axis=1)


def _build_driver_calendar_weeks_html(
    result: ScheduleResult,
    driver_name: str,
    week_offset: int = 0,
    block_prefix: str = "",
    driver_callouts_by_date: dict[str, CallOutRecordResponse] | None = None,
    today: date | None = None,
    *,
    show_private_details: bool | None = None,
    auth_context: AuthContext | None = None,
    mask_callout_names: bool | None = None,
    verified_driver_name: str | None = None,
) -> tuple[list[str], int, int, dict[str, int]]:
    """Builds the 7-column visual calendar HTML sections for a 2-week `ScheduleResult` with current-week and today highlights."""
    prof = _resolve_driver_profile_for_view(result, driver_name)
    freeze_cutoff = max(0, int(result.config.freeze_before_day_idx))
    today_iso = (today or get_hub_today()).isoformat()
    ctx = auth_context if auth_context is not None else get_current_auth_context()
    can_view_private = (
        show_private_details
        if show_private_details is not None
        else _can_view_driver_private_details(driver_name, ctx)
    )
    eff_mask_callouts = (
        (not ctx.is_manager) if mask_callout_names is None else bool(mask_callout_names)
    )
    eff_verified_self = (
        verified_driver_name
        if verified_driver_name is not None
        else (ctx.driver_name if ctx.driver_pin_verified else None)
    )
    callouts_map = (
        (
            driver_callouts_by_date
            if driver_callouts_by_date is not None
            else _get_driver_callouts_by_date(driver_name)
        )
        if can_view_private
        else {}
    )

    w1_shifts = 0
    w2_shifts = 0
    assigned_vans: dict[str, int] = {}
    for day_idx, week_num, _, iso_date in result.cycle_dates.day_labels:
        shf, veh = result.driver_lookup.get((driver_name, day_idx), ("OFF", "—"))
        co_rec = callouts_map.get(iso_date[:10]) if can_view_private else None
        if is_worked_driver_lookup_entry(shf, veh) and co_rec is None:
            if week_num == 1:
                w1_shifts += 1
            else:
                w2_shifts += 1
            if veh and veh != "—":
                assigned_vans[veh] = assigned_vans.get(veh, 0) + 1

    week_sections_html: list[str] = []
    for wk_num in (1, 2):
        wk_days = [d for d in result.cycle_dates.day_labels if d[1] == wk_num]
        if not wk_days:
            continue
        wk_start_iso = wk_days[0][3]
        wk_end_iso = wk_days[-1][3]
        wk_count = w1_shifts if wk_num == 1 else w2_shifts
        disp_wk = wk_num + week_offset
        prefix_str = f"{block_prefix} • " if block_prefix else ""
        is_current_week = any(d[3][:10] == today_iso for d in wk_days)
        week_section_cls = (
            "cal-week-section cal-week-current"
            if is_current_week
            else "cal-week-section"
        )
        current_wk_badge = (
            "<span class='current-week-pill'>CURRENT WEEK</span> "
            if is_current_week
            else ""
        )

        title_html = (
            f"<div class='cal-week-title'>📅 {html.escape(prefix_str)}Week {disp_wk} ({wk_start_iso} – {wk_end_iso}) "
            f"{current_wk_badge}"
            f"• <span style='color:#38bdf8;'>{wk_count} Shifts Scheduled</span></div>"
        )

        cards_html: list[str] = []
        for day_idx, _, day_label, iso_date in wk_days:
            shift_win, veh = result.driver_lookup.get(
                (driver_name, day_idx), ("OFF", "—")
            )
            cal_wkday = calendar_weekday_idx(result.cycle_dates.week1_start, day_idx)
            weekday_avail = cal_wkday in prof.available_weekdays and (
                day_idx not in prof.unavailable_days
            )
            is_locked = day_idx < freeze_cutoff
            lock_badge = "🔒 " if is_locked else ""
            is_today = iso_date[:10] == today_iso
            today_card_cls = " cal-card-today" if is_today else ""
            today_pill_html = (
                "<span class='cal-today-pill'>TODAY</span>" if is_today else ""
            )

            co_rec = callouts_map.get(iso_date[:10]) if can_view_private else None
            raw_called_out = (co_rec is not None) or str(
                shift_win
            ).strip().upper().startswith("CALLED OUT")
            is_called_out = raw_called_out and can_view_private
            is_working = (
                is_worked_driver_lookup_entry(shift_win, veh) and not raw_called_out
            )

            if is_called_out:
                co_shf = (
                    co_rec.shift
                    if co_rec is not None
                    else shift_win.replace("CALLED OUT (", "").rstrip(")")
                )
                co_veh = co_rec.vehicle if co_rec is not None else veh
                card_cls = "cal-card-unavail"
                bottom_html = (
                    "<div><span class='cal-shift-pill' style='background:rgba(244,63,94,0.28);color:#fda4af;border:1px solid #f43f5e;font-weight:800;'>🚨 CALLED OUT</span>"
                    f"<div class='cal-van-badge' style='font-size:0.84rem;color:#fda4af;'>Scheduled: {html.escape(str(co_shf))} • Van {html.escape(str(co_veh))}</div></div>"
                )
            elif is_working:
                co_driver = _get_co_driver_on_slot(
                    result,
                    driver_name,
                    day_idx,
                    mask_callout_names=eff_mask_callouts,
                    verified_driver_name=eff_verified_self,
                )
                card_cls = (
                    "cal-card-morning"
                    if shift_win == "Morning"
                    else "cal-card-afternoon"
                )
                pill_cls = "pill-am" if shift_win == "Morning" else "pill-pm"
                shift_icon_s = "☀️ AM SHIFT" if shift_win == "Morning" else "🌇 PM SHIFT"
                van_badge_text = (
                    f"🚐 Van {html.escape(str(veh))} • Partner: {html.escape(co_driver)}"
                    if co_driver
                    else f"🚐 Van {html.escape(str(veh))}"
                )
                bottom_html = (
                    f"<div><span class='cal-shift-pill {pill_cls}'>{shift_icon_s}</span>"
                    f"<div class='cal-van-badge' style='font-size:0.86rem;flex-wrap:wrap;'>{van_badge_text}</div></div>"
                )
            elif weekday_avail:
                card_cls = "cal-card-off"
                has_pickup = _has_eligible_open_pickup_slot(result, prof, day_idx)
                off_subtext = (
                    "Available for Pickup" if has_pickup else "Scheduled Day Off"
                )
                bottom_html = (
                    "<div><span class='cal-shift-pill pill-off'>⚪ DAY OFF</span>"
                    f"<div style='font-size:0.75rem;color:#64748b;margin-top:6px;'>{off_subtext}</div></div>"
                )
            else:
                card_cls = "cal-card-unavail"
                unavail_subtext = (
                    "Regular Off / PTO" if can_view_private else "Regular Off"
                )
                bottom_html = (
                    "<div><span class='cal-shift-pill pill-unavail'>🚫 UNAVAILABLE</span>"
                    f"<div style='font-size:0.75rem;color:#64748b;margin-top:6px;'>{unavail_subtext}</div></div>"
                )

            cards_html.append(
                f"<div class='cal-day-card {card_cls}{today_card_cls}'>"
                f"<div class='cal-day-top'>"
                f"<span class='cal-day-name'>{lock_badge}{html.escape(day_label)}{today_pill_html}</span>"
                f"<span class='cal-day-iso'>{html.escape(iso_date[5:])}</span>"
                f"</div>"
                f"{bottom_html}"
                f"</div>"
            )

        week_sections_html.append(
            f"<div class='{week_section_cls}'>{title_html}<div class='cal-grid-7'>{''.join(cards_html)}</div></div>"
        )

    return week_sections_html, w1_shifts, w2_shifts, assigned_vans


def _render_driver_calendar_weeks_html(
    result: ScheduleResult,
    driver_name: str,
    week_offset: int = 0,
    block_prefix: str = "",
    driver_callouts_by_date: dict[str, CallOutRecordResponse] | None = None,
    today: date | None = None,
    *,
    show_private_details: bool | None = None,
    auth_context: AuthContext | None = None,
    mask_callout_names: bool | None = None,
    verified_driver_name: str | None = None,
) -> tuple[int, int, dict[str, int]]:
    """Renders the 7-column visual calendar cards for a 2-week `ScheduleResult` and returns `(w1_shifts, w2_shifts, vans_count)`."""
    week_sections_html, w1_shifts, w2_shifts, assigned_vans = (
        _build_driver_calendar_weeks_html(
            result,
            driver_name,
            week_offset=week_offset,
            block_prefix=block_prefix,
            driver_callouts_by_date=driver_callouts_by_date,
            today=today,
            show_private_details=show_private_details,
            auth_context=auth_context,
            mask_callout_names=mask_callout_names,
            verified_driver_name=verified_driver_name,
        )
    )
    for section_html in week_sections_html:
        st.markdown(section_html, unsafe_allow_html=True)

    return w1_shifts, w2_shifts, assigned_vans


def _render_individual_driver_schedule_view(
    result: ScheduleResult | None = None,
    driver_name: str | None = None,
    show_manager_metrics: bool | None = None,
    additional_blocks: list[tuple[str, str, ScheduleResult, bool]] | None = None,
    key_prefix: str = "indiv",
    published_blocks: list[tuple[str, str, ScheduleResult, bool]] | None = None,
    today: date | None = None,
) -> None:
    """
    Renders:
    1. A 4-Card KPI Summary Ribbon for the selected driver (supporting single 2-week block or stacked multi-block view).
    2. 2-Week Visual Calendar Grid(s) (7 columns: Sun–Sat) where scheduled days and call-outs pop out immediately.
    3. A toggleable color-coded table view underneath.
    """
    auth_ctx = get_current_auth_context()
    if not auth_ctx.has_app_access:
        st.warning(
            "Shared app access passcode verification is required to view schedules."
        )
        return

    result = result if result is not None else st.session_state.schedule_result
    if show_manager_metrics is None:
        show_manager_metrics = auth_ctx.is_manager
    blocks_arg = (
        additional_blocks if additional_blocks is not None else published_blocks
    )
    blocks_to_render: list[tuple[str, str, ScheduleResult, bool]] = (
        list(blocks_arg)
        if blocks_arg
        else [
            (
                result.cycle_dates.week1_start.isoformat(),
                f"Cycle: {result.cycle_dates.window_summary}",
                result,
                True,
            )
        ]
    )
    coverage_summary = analyze_published_block_coverage(blocks_to_render)
    if auth_ctx.is_manager and show_manager_metrics:
        if coverage_summary.warning_message:
            st.warning(f"⚠️ {coverage_summary.warning_message}")
    elif coverage_summary.driver_notice:
        st.warning(f"⚠️ {coverage_summary.driver_notice}")
    if not driver_name:
        session_roster = list(st.session_state.get("drivers") or [])
        active_roster_profiles = (
            [d for d in session_roster if str(d.status).strip().lower() != "inactive"]
            if session_roster
            else [
                d
                for d in result.driver_profiles
                if str(d.status).strip().lower() != "inactive"
            ]
        )
        active_roster_lower = {d.name.strip().lower() for d in active_roster_profiles}

        if auth_ctx.is_manager:
            # Manager Mode may inspect active drivers plus any preserved former drivers on the board.
            d_names_map: dict[str, str] = {
                d.name.strip().lower(): d.name for d in result.driver_profiles
            }
            for _, _, b_res, _ in blocks_to_render:
                for b_drv in b_res.driver_profiles:
                    d_names_map.setdefault(b_drv.name.strip().lower(), b_drv.name)
                for g_drv in _collect_grid_driver_shift_votes(b_res.grid_lookup):
                    d_names_map.setdefault(g_drv.strip().lower(), g_drv)
            d_names = sorted(d_names_map.values())
        else:
            # Driver View dropdown is strictly limited to active roster drivers (zero removed/called-out leaks).
            d_names = sorted({d.name for d in active_roster_profiles})

        sel_col, _ = st.columns([1.2, 2.0])
        with sel_col:
            driver_name = st.selectbox(
                "👤 Select Driver to View Individual Schedule:",
                options=d_names,
                format_func=(
                    (
                        lambda n: (
                            n
                            if n.strip().lower() in active_roster_lower
                            else f"{n} (Former)"
                        )
                    )
                    if auth_ctx.is_manager
                    else (lambda n: n)
                ),
                key=f"{key_prefix}_auto_driver_select",
            )

    prof = _resolve_driver_profile_for_view(
        result, driver_name, blocks=blocks_to_render
    )
    is_fill_in_prof = _is_driver_fill_in(prof, result=result)
    can_view_private = _can_view_driver_private_details(driver_name, auth_ctx)
    db_degraded = bool(st.session_state.get("db_read_error", False))

    if auth_ctx.is_manager and driver_name:
        _render_manager_scorecard_shortcut(
            driver_name,
            key_prefix=key_prefix,
            auth_context=auth_ctx,
            db_degraded=db_degraded,
        )

    if not can_view_private:
        _render_driver_pin_gate(
            driver_name, key_prefix=key_prefix, db_degraded=db_degraded
        )
    elif not auth_ctx.is_manager:
        ver_c1, ver_c2 = st.columns([3.0, 1.0])
        with ver_c1:
            st.caption(
                f"🔓 Verified personal Driver PIN session for **{driver_name}**."
            )
        with ver_c2:
            if st.button(
                "🔒 Lock Driver PIN",
                key=f"{key_prefix}_btn_lock_drv_pin_{driver_name}",
                width="stretch",
            ):
                clear_driver_pin_session()
                st.rerun()

    callouts_map = (
        _get_driver_callouts_by_date(driver_name, auth_context=auth_ctx)
        if can_view_private
        else {}
    )
    total_scheduled_all = 0
    total_target_all = 0
    combined_vans: dict[str, int] = {}
    per_block_sub: list[str] = []

    for b_idx, (_, _, b_res, _) in enumerate(blocks_to_render, start=1):
        b_prof = next((d for d in b_res.driver_profiles if d.name == driver_name), prof)
        b_worked = 0
        for day_idx, _, _, iso_date in b_res.cycle_dates.day_labels:
            shf, veh = b_res.driver_lookup.get((driver_name, day_idx), ("OFF", "—"))
            co_rec = callouts_map.get(iso_date[:10]) if can_view_private else None
            if is_worked_driver_lookup_entry(shf, veh) and co_rec is None:
                b_worked += 1
                if veh and veh != "—":
                    combined_vans[veh] = combined_vans.get(veh, 0) + 1
        total_scheduled_all += b_worked
        total_target_all += int(b_prof.target_2wk)
        if is_fill_in_prof:
            per_block_sub.append(f"B{b_idx}: {b_worked} Shifts")
        else:
            per_block_sub.append(f"B{b_idx}: {b_worked}/{b_prof.target_2wk}")

    primary_van = (
        max(combined_vans.items(), key=lambda kv: kv[1])[0]
        if combined_vans
        else (prof.preferred_vehicles[0] if prof.preferred_vehicles else "—")
    )
    shift_icon = "☀️ Morning" if prof.shift_type == "Morning" else "🌇 Afternoon"

    qual_tag_str = (
        "👥 2-Person Qualified"
        if _is_driver_two_person_qualified(prof, result=result)
        else "👤 Solo Van Standard"
    )
    fill_in_badge = " • 🔄 Fill-In" if is_fill_in_prof else ""
    extra_mgr_sub = (
        f"{qual_tag_str}{fill_in_badge} • 30d: {prof.last_30_days_shifts} • Boost: {'⭐ Yes' if prof.priority_boost else 'No'}"
        if show_manager_metrics
        else f"{qual_tag_str}{fill_in_badge} • Avail ({len(prof.available_weekdays)}d): {prof.available_weekdays_label}"
    )

    if len(blocks_to_render) > 1:
        horizon_lbl = (
            f"Scheduled ({coverage_summary.coverage_label} Total)"
            if coverage_summary.is_contiguous
            else f"Scheduled ({coverage_summary.coverage_label}{coverage_summary.short_status_suffix})"
        )
    else:
        horizon_lbl = "2-Week Scheduled Shifts"
    if is_fill_in_prof:
        shift_kpi_val = f"{total_scheduled_all} Shifts"
        sub_breakdown = " • ".join(per_block_sub) + " (Fill-In • On-Demand)"
    else:
        delta_target = total_scheduled_all - total_target_all
        delta_label = (
            "Exact Target Met" if delta_target == 0 else f"{delta_target:+d} vs Target"
        )
        shift_kpi_val = f"{total_scheduled_all} / {total_target_all} Shifts"
        sub_breakdown = " • ".join(per_block_sub) + f" ({delta_label})"

    max_streak, over_6_windows = _evaluate_driver_consecutive_streak(
        driver_name,
        blocks_to_render,
    )
    if max_streak > MAX_CONSECUTIVE_DAYS_LIMIT:
        streak_badge_val = f"🚨 {max_streak}d Streak (>6d Flag!)"
        streak_sub_val = (
            f"Exceeds 6d cap ({over_6_windows[0][0]} to {over_6_windows[0][1]})"
        )
    else:
        streak_badge_val = f"✅ Max Streak: {max_streak}d (≤6d OK)"
        streak_sub_val = (
            f"{'Consecutive Block' if prof.require_consecutive_days else 'Flexible Days'} • "
            f"Min Wknd Off: {prof.min_weekend_days_off}d/wk"
        )

    st.markdown(
        (
            "<div class='driver-kpi-ribbon'>"
            "<div class='driver-kpi-card'>"
            "<div class='driver-kpi-label'>Driver & Shift Window</div>"
            f"<div class='driver-kpi-value'>{html.escape(prof.name)} • {shift_icon}</div>"
            f"<div class='driver-kpi-sub'>{html.escape(extra_mgr_sub)}</div>"
            "</div>"
            "<div class='driver-kpi-card'>"
            f"<div class='driver-kpi-label'>{html.escape(horizon_lbl)}</div>"
            f"<div class='driver-kpi-value'>{html.escape(shift_kpi_val)}</div>"
            f"<div class='driver-kpi-sub'>{html.escape(sub_breakdown)}</div>"
            "</div>"
            "<div class='driver-kpi-card'>"
            "<div class='driver-kpi-label'>Primary Assigned Vehicle</div>"
            f"<div class='driver-kpi-value'>🚐 Van {html.escape(str(primary_van))}</div>"
            f"<div class='driver-kpi-sub'>Preferred: {html.escape(', '.join(prof.preferred_vehicles) or 'Any')}</div>"
            "</div>"
            "<div class='driver-kpi-card'>"
            "<div class='driver-kpi-label'>Consecutive Days Guardrail</div>"
            f"<div class='driver-kpi-value'>{html.escape(streak_badge_val)}</div>"
            f"<div class='driver-kpi-sub'>{html.escape(streak_sub_val)}</div>"
            "</div>"
            "</div>"
        ),
        unsafe_allow_html=True,
    )

    if max_streak > MAX_CONSECUTIVE_DAYS_LIMIT and over_6_windows:
        win_str = ", ".join(f"{w[0]} – {w[1]}" for w in over_6_windows)
        st.warning(
            f"⚠️ **>6 Consecutive Working Days Flag:** **{driver_name}** is currently scheduled for **{max_streak} consecutive days in a row** ({win_str}), which exceeds the 6-consecutive-day limit."
        )

    active_today = today or get_hub_today()
    verified_self = auth_ctx.driver_name if auth_ctx.driver_pin_verified else None
    mask_callouts = not auth_ctx.is_manager
    excluded_cal_dates = (
        set(callouts_map.keys()) if can_view_private and callouts_map else None
    )

    cal_blocks_selected = blocks_to_render
    if len(blocks_to_render) > 1:
        scope_options = list(range(len(blocks_to_render) + 1))

        def _fmt_cal_scope(opt_idx: int) -> str:
            if opt_idx == 0:
                return f"All Published Blocks ({coverage_summary.coverage_label})"
            _b_id, _b_lbl, b_res_opt, is_prim_opt = blocks_to_render[opt_idx - 1]
            role_opt = classify_block_role_badge(
                b_res_opt.cycle_dates,
                is_primary=is_prim_opt,
                today=active_today,
            )
            return (
                f"Block {opt_idx}: {b_res_opt.cycle_dates.window_summary} ({role_opt})"
            )

        selected_scope_idx = st.selectbox(
            "📅 Calendar Export Scope (Primary & Stacked Blocks):",
            options=scope_options,
            format_func=_fmt_cal_scope,
            key=f"{key_prefix}_cal_export_scope_{driver_name}",
        )
        if selected_scope_idx and 1 <= int(selected_scope_idx) <= len(blocks_to_render):
            cal_blocks_selected = [blocks_to_render[int(selected_scope_idx) - 1]]

    ics_content = _generate_driver_ics_calendar(
        cal_blocks_selected,
        driver_name,
        mask_callout_names=mask_callouts,
        verified_driver_name=verified_self,
        excluded_callout_dates=excluded_cal_dates,
    )
    gcal_links = _build_google_calendar_event_Links(
        cal_blocks_selected,
        driver_name,
        mask_callout_names=mask_callouts,
        verified_driver_name=verified_self,
        excluded_callout_dates=excluded_cal_dates,
    )
    cal_c1, cal_c2 = st.columns([1.25, 1.75])
    with cal_c1:
        ics_file_name = build_driver_ics_filename(cal_blocks_selected, driver_name)
        scope_token = "_".join(b[0] for b in cal_blocks_selected)
        st.download_button(
            label=(
                f"📅 Add {driver_name}'s Shifts to Calendar "
                f"(.ics — Google / Apple / Outlook, {len(gcal_links)} "
                f"Shift{'s' if len(gcal_links) != 1 else ''})"
            ),
            data=ics_content.encode("utf-8"),
            file_name=ics_file_name,
            mime="text/calendar",
            width="stretch",
            key=f"{key_prefix}_btn_dl_ics_{driver_name}_{scope_token}_{len(cal_blocks_selected)}",
        )
    with (
        cal_c2,
        st.expander(
            f"🔗 1-Click Add Individual Shifts to Google Calendar ({len(gcal_links)} Scheduled Shifts)",
            expanded=False,
        ),
    ):
        if not gcal_links:
            st.caption("No scheduled shifts in the selected window.")
        else:
            link_items = [
                f"• **{item['day_label']} ({item['date']})** — {item['shift']} ({item['hours']}) • Van {item['vehicle']} 👉 [➕ Add to Google Calendar]({item['url']})"
                for item in gcal_links
            ]
            st.markdown("\n".join(link_items))

    all_dfs: list[pd.DataFrame] = []
    for b_idx, (_b_id, b_lbl, b_res, is_prim) in enumerate(blocks_to_render):
        wk_offset = b_idx * 2
        b_tag = f"Block {b_idx + 1} ({b_res.cycle_dates.window_summary})"
        if len(blocks_to_render) > 1:
            role_tag = classify_block_role_badge(
                b_res.cycle_dates,
                is_primary=is_prim,
                today=active_today,
            )
            cls_extra = "" if is_prim else "stacked"
            st.markdown(
                f"""
                <div class="block-banner-card {cls_extra}">
                    <div>
                        <div class="block-banner-title">📅 Block {b_idx + 1}: {html.escape(b_res.cycle_dates.window_summary)}</div>
                        <div class="block-banner-sub">{html.escape(b_lbl)} • Weeks {wk_offset + 1}–{wk_offset + 2}</div>
                    </div>
                    <span class="hub-pill {"hub-pill-cycle" if is_prim else "hub-pill-multiblock"}">{role_tag}</span>
                </div>
                """,
                unsafe_allow_html=True,
            )

        _render_driver_calendar_weeks_html(
            b_res,
            driver_name,
            week_offset=wk_offset,
            block_prefix=f"Block {b_idx + 1}" if len(blocks_to_render) > 1 else "",
            driver_callouts_by_date=callouts_map,
            today=active_today,
            show_private_details=can_view_private,
            auth_context=auth_ctx,
            mask_callout_names=mask_callouts,
            verified_driver_name=verified_self,
        )
        all_dfs.append(
            _build_individual_dataframe(
                b_res,
                driver_name,
                week_offset=wk_offset,
                block_tag=b_tag if len(blocks_to_render) > 1 else "",
                driver_callouts_by_date=callouts_map,
                today=active_today,
                show_private_details=can_view_private,
                auth_context=auth_ctx,
                mask_callout_names=mask_callouts,
                verified_driver_name=verified_self,
            )
        )

    combined_indiv_df = (
        pd.concat(all_dfs, ignore_index=True) if len(all_dfs) > 1 else all_dfs[0]
    )
    table_expander_lbl = (
        f"📋 View Detailed {coverage_summary.coverage_label} Table View (Color-Coded)"
        if len(blocks_to_render) > 1
        else f"📋 View Detailed {len(blocks_to_render[0][2].cycle_dates.day_labels)}-Day Table View (Color-Coded)"
    )
    with st.expander(
        table_expander_lbl,
        expanded=False,
    ):
        st.dataframe(
            _style_individual_dataframe(combined_indiv_df, today=active_today),
            width="stretch",
            hide_index=True,
            height=530,
        )
