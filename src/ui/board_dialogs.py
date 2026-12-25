"""Streamlit dialogs for Driver open-shift pickup and Manager live-edit review."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import UTC, date, datetime, time
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st
from sqlalchemy.exc import SQLAlchemyError

from src.attendance_service import (
    EXCUSED_TARDY_CATEGORY,
    UNEXCUSED_TARDY_CATEGORY,
    _db_record_tardiness,
)
from src.auth import (
    AuthContext,
    AuthorizationError,
    get_current_auth_context,
    require_manager,
    require_passcode,
)
from src.board_actions import (
    BoardConflictError,
    BoardEditAction,
    BoardEditValidationError,
    BoardSlotRef,
    apply_board_edits,
    commit_live_board_edits_db,
    preview_open_shift_pickup,
    submit_open_shift_pickup_db,
)
from src.database import DatabaseConfigurationError
from src.email_service import (
    _get_driver_email_map,
    _notify_eligible_drivers_of_open_shift,
    _notify_on_new_driver_request,
    _send_hub_email_notification,
)
from src.history_store import run_async
from src.models import (
    MAX_CONSECUTIVE_DAYS_LIMIT,
    DriverProfile,
    ScheduleResult,
    get_hub_today,
    normalize_driver_name,
)
from src.schedule_diff import ScheduleDiffReport
from src.swap_routes import (
    UNEXCUSED_CALLOUT_CATEGORY,
    AttendanceConflictError,
    SwapConflictError,
    _execute_mark_slot_called_out,
)
from src.ui.individual_schedule import _render_driver_pin_gate
from src.ui.interactive_board import InteractiveBoardAttendanceEvent
from src.ui.swap_portal_tab import (
    _check_swap_submission_rate_limit,
    _record_swap_submission,
    _sync_session_schedule_from_db,
)

logger = logging.getLogger(__name__)
_PACIFIC_TZ = ZoneInfo("America/Los_Angeles")


def _parse_optional_non_negative_int(
    raw_value: str | None,
    *,
    field_label: str,
) -> tuple[int | None, str | None]:
    """Parses an optional non-negative integer input (`''` -> `None`, `'0'` -> `0`)."""
    if raw_value is None:
        return None, None
    cleaned = str(raw_value).strip()
    if not cleaned:
        return None, None
    if cleaned.startswith("+"):
        cleaned = cleaned[1:].strip()
    if not cleaned.isascii() or not cleaned.isdigit():
        return (
            None,
            f"{field_label} must be a whole number >= 0 (or leave blank if unknown).",
        )
    return int(cleaned), None


def _parse_optional_shift_clock_time(
    raw_value: str | None,
    *,
    calendar_date_iso: str,
    field_label: str,
) -> tuple[datetime | None, str | None]:
    """Parses an optional HH:MM (Pacific) or tz-aware ISO datetime into UTC."""
    if raw_value is None:
        return None, None
    cleaned = str(raw_value).strip()
    if not cleaned:
        return None, None
    if "T" in cleaned or " " in cleaned:
        iso_candidate = f"{cleaned[:-1]}+00:00" if cleaned.endswith("Z") else cleaned
        try:
            parsed_dt = datetime.fromisoformat(iso_candidate)
        except ValueError:
            return (
                None,
                f"{field_label} must be in HH:MM 24-hour format (e.g. 06:15) or leave blank.",
            )
        if parsed_dt.tzinfo is None or parsed_dt.utcoffset() is None:
            return (
                None,
                f"{field_label} must include a timezone or use HH:MM 24-hour Pacific format.",
            )
        return parsed_dt.astimezone(UTC), None
    if ":" not in cleaned:
        return (
            None,
            f"{field_label} must be in HH:MM 24-hour format (e.g. 06:15) or leave blank.",
        )
    try:
        parsed_time = time.fromisoformat(cleaned)
        shift_date = date.fromisoformat(str(calendar_date_iso)[:10])
    except ValueError:
        return (
            None,
            f"{field_label} must be in HH:MM 24-hour format (e.g. 06:15) or leave blank.",
        )
    if parsed_time.tzinfo is not None:
        return (
            None,
            f"{field_label} must be in HH:MM 24-hour format (e.g. 06:15) or leave blank.",
        )
    local_dt = datetime.combine(shift_date, parsed_time, tzinfo=_PACIFIC_TZ)
    return local_dt.astimezone(UTC), None


PENDING_PICKUP_EVENT_KEY: str = "_iboard_pending_pickup"
PENDING_LIVE_EDIT_KEY: str = "_iboard_pending_live_edit"
PENDING_ATTENDANCE_EVENT_KEY: str = "_iboard_pending_attendance"
BOARD_FLASH_NOTICE_KEY: str = "_iboard_flash_notice"
PICKUP_CONFLICT_KEY_PREFIX: str = "_iboard_pickup_conflict"
LIVE_EDIT_CONFLICT_KEY_PREFIX: str = "_iboard_live_edit_conflict"
ATTENDANCE_ERROR_KEY_PREFIX: str = "_iboard_attendance_error"

# D-003 / Audit Coverage #7: Redacted broadcast reason (zero medical/excused/driver attribution)
REDACTED_OPEN_SHIFT_BROADCAST_CONTEXT: str = "Open Shift Coverage Needed"

_UNSET_AUTH_CONTEXT: object = object()

_CALLOUT_CLASSIFICATION_OPTIONS: dict[str, tuple[bool, str]] = {
    "Unexcused Call-Out": (False, UNEXCUSED_CALLOUT_CATEGORY),
    "Excused — Sick / Medical": (True, "excused_sick"),
    "Excused — PTO / Approved Leave": (True, "excused_pto"),
    "Excused — Other Approved": (True, "excused_other"),
}

_TARDY_CLASSIFICATION_OPTIONS: dict[str, tuple[bool, str]] = {
    "Unexcused Tardy": (False, UNEXCUSED_TARDY_CATEGORY),
    "Excused Tardy": (True, EXCUSED_TARDY_CATEGORY),
}


def _attendance_error_key(key_prefix: str) -> str:
    return f"{ATTENDANCE_ERROR_KEY_PREFIX}::{key_prefix}"


def _pickup_conflict_key(key_prefix: str) -> str:
    return f"{PICKUP_CONFLICT_KEY_PREFIX}::{key_prefix}"


def _live_edit_conflict_key(key_prefix: str) -> str:
    return f"{LIVE_EDIT_CONFLICT_KEY_PREFIX}::{key_prefix}"


def board_flash_notice_key(key_prefix: str) -> str:
    """Returns a session-state flash-notice key scoped to a specific board `key_prefix`."""
    clean_prefix = key_prefix.strip()
    return (
        f"{BOARD_FLASH_NOTICE_KEY}::{clean_prefix}"
        if clean_prefix
        else BOARD_FLASH_NOTICE_KEY
    )


def _resolve_active_roster_names(
    result: ScheduleResult,
    session_drivers: Sequence[DriverProfile] | None = None,
) -> list[str]:
    """
    Returns sorted unique active driver names (`D-003` safe — excludes inactive/removed drivers).
    Uses `session_drivers` when populated so live roster removals take effect immediately.
    """
    source = list(session_drivers) if session_drivers else list(result.driver_profiles)
    active = {
        normalize_driver_name(d.name)
        for d in source
        if str(d.status).strip().lower() != "inactive" and normalize_driver_name(d.name)
    }
    return sorted(active)


def _notify_affected_drivers_of_live_edits(
    block_res: ScheduleResult,
    diff_report: ScheduleDiffReport,
    affected_drivers: Sequence[str],
    *,
    auth_context: AuthContext | None = None,
) -> dict[str, Any]:
    """
    Manager-only email alert to drivers whose shifts changed in a live board batch edit.
    Delegates recipient resolution and TLS SMTP delivery to `src/email_service.py`.
    """
    ctx = auth_context if auth_context is not None else get_current_auth_context()
    require_manager(ctx)

    clean_drivers = sorted(
        {
            normalize_driver_name(name)
            for name in affected_drivers
            if normalize_driver_name(name)
        }
    )
    email_map = _get_driver_email_map(drivers=block_res.driver_profiles)
    recipients = sorted({email_map[d] for d in clean_drivers if email_map.get(d)})

    change_lines: list[str] = []
    for slot_diff in diff_report.changed_slots:
        change_lines.append(
            f"• {slot_diff.day_label} (W{slot_diff.week_num}, {slot_diff.iso_date}) — "
            f"Van {slot_diff.vehicle_id} {slot_diff.shift_key}: "
            f"{slot_diff.reference_value} → {slot_diff.draft_value}"
        )

    subject = f"📅 Live Schedule Update — Cycle {block_res.cycle_dates.window_summary}"
    body = (
        f"Hello {', '.join(clean_drivers) or 'Team'},\n\n"
        f"Dispatch has updated the live schedule for cycle {block_res.cycle_dates.window_summary}:\n\n"
        f"{chr(10).join(change_lines) if change_lines else '• Schedule assignments updated.'}\n\n"
        "Please check your Individual Schedule tab in the Fleet Hub Portal for your latest shifts.\n\n"
        "— Fleet Hub Dispatch"
    )
    outcome = _send_hub_email_notification(
        recipients=recipients,
        subject=subject,
        body=body,
        category="Live Schedule Update",
    )
    outcome["notified_drivers"] = clean_drivers
    return outcome


def _render_open_shift_pickup_body(
    result: ScheduleResult,
    slot: BoardSlotRef,
    *,
    published_blocks: list[tuple[str, str, ScheduleResult, bool]] | None = None,
    key_prefix: str = "iboard",
    flash_notice_target: str | None = None,
    today: date | None = None,
) -> None:
    """
    Renders the Driver PIN–gated open-shift pickup confirmation workflow (`D-009`).
    Enforces passcode auth, `db_read_error` lockout, active-roster filtering (`D-003`),
    `_render_driver_pin_gate` for unverified Drivers, per-session rate limiting, and
    atomic `Pending` submission via `submit_open_shift_pickup_db`.
    """
    auth_ctx = get_current_auth_context()
    try:
        require_passcode(auth_ctx)
    except AuthorizationError as exc:
        st.error(str(exc))
        return

    db_degraded = bool(st.session_state.get("db_read_error", False))
    if db_degraded:
        st.error(
            "Database is currently in read-only degraded mode. "
            "Open-shift pickup requests are disabled until connectivity is restored."
        )
        return

    day_labels = result.cycle_dates.day_labels
    if 0 <= slot.day_idx < len(day_labels):
        _, wk_num, day_lbl, iso_dt = day_labels[slot.day_idx]
    else:
        wk_num, day_lbl, iso_dt = (slot.day_idx // 7) + 1, f"Day {slot.day_idx}", ""

    st.markdown(
        f"**Target Shift:** {day_lbl} (Week {wk_num}, `{iso_dt}`) • "
        f"**Van {slot.vehicle_id}** • `{slot.shift_key}`"
    )

    active_today = today if today is not None else get_hub_today()
    if iso_dt and iso_dt[:10] < active_today.isoformat():
        st.session_state.pop(PENDING_PICKUP_EVENT_KEY, None)
        st.error(
            f"Cannot pick up past-date shift on {day_lbl} ({iso_dt[:10]}). "
            f"Only today ({active_today.isoformat()}) or future open shifts can be claimed."
        )
        return

    session_drivers = st.session_state.get("drivers")
    active_roster = _resolve_active_roster_names(
        result,
        session_drivers if isinstance(session_drivers, Sequence) else None,
    )
    if not active_roster:
        st.warning("No active drivers are available on the current roster.")
        return

    selected_driver: str
    if auth_ctx.is_manager:
        selected_driver = str(
            st.selectbox(
                "Requesting Driver (Dispatch Manager Submission):",
                options=active_roster,
                key=f"{key_prefix}_pickup_drv_select",
            )
            or active_roster[0]
        )
    elif (
        auth_ctx.driver_pin_verified
        and auth_ctx.driver_name
        and normalize_driver_name(auth_ctx.driver_name) in active_roster
    ):
        selected_driver = normalize_driver_name(auth_ctx.driver_name)
        st.caption(f"🔓 Verified Driver PIN active for **{selected_driver}**.")
    else:
        selected_driver = str(
            st.selectbox(
                "Select Your Name:",
                options=active_roster,
                key=f"{key_prefix}_pickup_drv_select",
            )
            or active_roster[0]
        )
        st.info(
            "Verify your personal Driver PIN below to check live eligibility and submit "
            "this open-shift pickup request."
        )
        _render_driver_pin_gate(
            selected_driver,
            key_prefix=f"{key_prefix}_pickup_pin",
            db_degraded=db_degraded,
        )
        return

    # Consume pending pickup state once past the PIN gate so ×/Escape dismissal never reopens.
    st.session_state.pop(PENDING_PICKUP_EVENT_KEY, None)

    conflict_key = _pickup_conflict_key(key_prefix)

    try:
        preview = preview_open_shift_pickup(
            result,
            slot,
            driver_name=selected_driver,
            auth_context=auth_ctx,
            all_blocks=published_blocks,
            today=active_today,
        )
    except AuthorizationError as exc:
        st.error(str(exc))
        return
    except BoardEditValidationError as exc:
        st.warning(str(exc))
        if st.button(
            "🔄 Reload Latest Schedule",
            key=f"{key_prefix}_pickup_reload_invalid_btn",
        ):
            st.session_state.pop(conflict_key, None)
            st.session_state.pop(PENDING_PICKUP_EVENT_KEY, None)
            _sync_session_schedule_from_db(auth_context=auth_ctx)
            st.rerun()
        return

    badge_col1, badge_col2, badge_col3 = st.columns(3)
    with badge_col1:
        avail_badge = (
            "✅ Available" if preview.is_available_day else "⚠️ Marked Off / Unavail"
        )
        st.markdown(f"**Availability:** {avail_badge}")
    with badge_col2:
        if preview.crew_size == 2:
            qual_badge = (
                "✅ 2-Crew Qualified"
                if preview.two_person_qualified
                else "⚠️ Not 2-Crew Qualified"
            )
            st.markdown(f"**2-Crew Van:** {qual_badge}")
        else:
            st.markdown("**Crew Size:** 1-Person Van")
    with badge_col3:
        streak_badge = (
            f"⚠️ {preview.projected_streak_days}d (>{MAX_CONSECUTIVE_DAYS_LIMIT}d cap)"
            if preview.projected_streak_days > MAX_CONSECUTIVE_DAYS_LIMIT
            else f"✅ {preview.projected_streak_days}d streak"
        )
        st.markdown(f"**6-Day Cap:** {streak_badge}")

    for blocker in preview.blockers:
        st.error(blocker)
    for warning in preview.warnings:
        st.warning(warning)

    notes = st.text_input(
        "Optional note for Dispatch:",
        value="",
        max_chars=240,
        key=f"{key_prefix}_pickup_notes",
    )

    btn_col1, btn_col2 = st.columns(2)
    with btn_col1:
        submit_clicked = st.button(
            "✅ Submit Pickup Request",
            type="primary",
            width="stretch",
            disabled=db_degraded or not preview.is_eligible,
            key=f"{key_prefix}_pickup_submit_btn",
        )
    with btn_col2:
        cancel_clicked = st.button(
            "Cancel",
            width="stretch",
            key=f"{key_prefix}_pickup_cancel_btn",
        )

    if cancel_clicked:
        st.session_state.pop(conflict_key, None)
        st.session_state.pop(PENDING_PICKUP_EVENT_KEY, None)
        st.rerun()
        return

    if submit_clicked:
        if not auth_ctx.is_manager:
            allowed, rate_err = _check_swap_submission_rate_limit()
            if not allowed:
                st.error(rate_err)
                return

        try:
            mutation = run_async(
                submit_open_shift_pickup_db(
                    result,
                    slot,
                    driver_name=selected_driver,
                    notes=notes,
                    auth_context=auth_ctx,
                    all_blocks=published_blocks,
                    today=active_today,
                )
            )
        except AuthorizationError as exc:
            st.error(str(exc))
            return
        except (BoardConflictError, BoardEditValidationError, SwapConflictError) as exc:
            st.session_state[conflict_key] = str(exc)
        except (
            SQLAlchemyError,
            DatabaseConfigurationError,
            OSError,
            TimeoutError,
            RuntimeError,
        ):
            logger.exception(
                "Failed to submit open-shift pickup for %s.", selected_driver
            )
            st.error("Unable to submit open-shift pickup right now. Please try again.")
            return
        else:
            if not auth_ctx.is_manager:
                _record_swap_submission()

            try:
                _notify_on_new_driver_request(
                    mutation.request,
                    blocks_list=published_blocks,
                )
            except (OSError, TimeoutError, RuntimeError, ValueError, SQLAlchemyError):
                logger.exception(
                    "Failed to dispatch manager email alert for pickup %s.",
                    mutation.request.id,
                )

            st.session_state.pop(conflict_key, None)
            st.session_state.pop(PENDING_PICKUP_EVENT_KEY, None)
            st.session_state[
                board_flash_notice_key(flash_notice_target or key_prefix)
            ] = (
                f"Submitted Pending pickup request **{mutation.request.id}** for **{selected_driver}** "
                f"({preview.day_label}, Van {preview.vehicle_id} {preview.shift_key}). "
                "Dispatch Managers have been notified."
            )
            st.rerun()
            return

    # Render persisted conflict banner + Reload button at top level so clicks survive Streamlit reruns.
    conflict_msg = st.session_state.get(conflict_key)
    if isinstance(conflict_msg, str) and conflict_msg.strip():
        st.error(conflict_msg)
        if st.button(
            "🔄 Reload Latest Schedule",
            type="primary",
            key=f"{key_prefix}_pickup_reload_conflict_btn",
        ):
            st.session_state.pop(conflict_key, None)
            st.session_state.pop(PENDING_PICKUP_EVENT_KEY, None)
            _sync_session_schedule_from_db(auth_context=auth_ctx)
            st.rerun()


def _render_live_edit_review_body(
    block_result: ScheduleResult,
    edits: Sequence[BoardEditAction],
    *,
    block_id: str,
    expected_version_token: str | None,
    published_blocks: list[tuple[str, str, ScheduleResult, bool]] | None = None,
    key_prefix: str = "iboard",
    flash_notice_target: str | None = None,
) -> None:
    """
    Renders the Manager live-edit diff review & commit workflow (`D-010`).
    Enforces `require_manager`, `db_read_error` lockout, dry-run diff preview, optional
    affected-driver email notifications, and fail-closed `BoardConflictError` reload recovery.
    """
    auth_ctx = get_current_auth_context()
    try:
        require_manager(auth_ctx)
    except AuthorizationError as exc:
        st.error(str(exc))
        return

    db_degraded = bool(st.session_state.get("db_read_error", False))
    if db_degraded:
        st.error(
            "Database is currently in read-only degraded mode. "
            "Live schedule edits are disabled until connectivity is restored."
        )
        return

    # Consume pending live-edit state on open (`@st.dialog` reruns its own fragment;
    # ×/Escape dismissal skips Cancel and must never reopen on unrelated reruns).
    st.session_state.pop(PENDING_LIVE_EDIT_KEY, None)

    conflict_key = _live_edit_conflict_key(key_prefix)

    try:
        preview = apply_board_edits(
            block_result,
            edits,
            all_blocks=published_blocks,
        )
    except BoardEditValidationError as exc:
        st.error(f"Cannot apply staged edits: {exc}")
        if st.button("Close", key=f"{key_prefix}_live_close_invalid_btn"):
            st.session_state.pop(conflict_key, None)
            st.session_state.pop(PENDING_LIVE_EDIT_KEY, None)
            st.rerun()
        return

    changed = preview.diff_report.changed_slots
    st.markdown(
        f"**Cycle:** {block_result.cycle_dates.window_summary} • "
        f"**{len(changed)} slot change(s)** affecting "
        f"**{len(preview.affected_drivers)} driver(s)**"
    )
    if preview.affected_drivers:
        st.caption(f"Affected drivers: {', '.join(preview.affected_drivers)}")

    if changed:
        diff_rows = [
            {
                "Day": f"{s.day_label} (W{s.week_num})",
                "Date": s.iso_date,
                "Van": f"Van {s.vehicle_id}",
                "Shift": s.shift_key,
                "Before": s.reference_value,
                "After": s.draft_value,
            }
            for s in changed
        ]
        st.dataframe(pd.DataFrame(diff_rows), width="stretch", hide_index=True)

    for warning in preview.warnings:
        st.warning(warning)

    notify_drivers = st.checkbox(
        "📧 Email affected drivers about this live schedule change",
        value=False,
        disabled=not preview.affected_drivers,
        key=f"{key_prefix}_live_notify_chk",
    )

    btn_col1, btn_col2 = st.columns(2)
    with btn_col1:
        confirm_clicked = st.button(
            "✅ Confirm & Apply Live Changes",
            type="primary",
            width="stretch",
            disabled=db_degraded or not changed,
            key=f"{key_prefix}_live_confirm_btn",
        )
    with btn_col2:
        cancel_clicked = st.button(
            "Cancel",
            width="stretch",
            key=f"{key_prefix}_live_cancel_btn",
        )

    if cancel_clicked:
        st.session_state.pop(conflict_key, None)
        st.session_state.pop(PENDING_LIVE_EDIT_KEY, None)
        st.rerun()
        return

    if confirm_clicked:
        try:
            commit_res = run_async(
                commit_live_board_edits_db(
                    edits,
                    block_id=block_id,
                    auth_context=auth_ctx,
                    expected_version_token=expected_version_token,
                    all_blocks=published_blocks,
                )
            )
        except AuthorizationError as exc:
            st.error(str(exc))
            return
        except BoardConflictError as exc:
            st.session_state[conflict_key] = (
                f"⚠️ Schedule Conflict: {exc} "
                "No changes were written. Reload the latest schedule before retrying."
            )
        except BoardEditValidationError as exc:
            st.error(f"Validation failed on commit: {exc}")
            return
        except (
            SQLAlchemyError,
            DatabaseConfigurationError,
            OSError,
            TimeoutError,
            RuntimeError,
        ):
            logger.exception(
                "Failed to commit live board edits for block %s.", block_id
            )
            st.error(
                "Unable to save live schedule changes right now. Please try again."
            )
            return
        else:
            email_note = ""
            if notify_drivers and commit_res.affected_drivers:
                try:
                    email_res = _notify_affected_drivers_of_live_edits(
                        commit_res.updated_result,
                        commit_res.diff_report,
                        commit_res.affected_drivers,
                        auth_context=auth_ctx,
                    )
                    log_entry = email_res.get("log_entry")
                    raw_status = (
                        log_entry.get("delivery_status")
                        if isinstance(log_entry, dict)
                        else None
                    ) or email_res.get("mode", "prepared")
                    status_str = str(raw_status)
                    err_detail = str(email_res.get("error") or "").strip()
                    if status_str == "error" and err_detail:
                        email_note = f" Email notification status: `{status_str}` ({err_detail})."
                    else:
                        email_note = f" Email notification status: `{status_str}`."
                except (
                    OSError,
                    TimeoutError,
                    RuntimeError,
                    ValueError,
                    SQLAlchemyError,
                ):
                    logger.exception(
                        "Failed to email affected drivers after live board commit."
                    )
                    email_note = " (Schedule saved, but driver email delivery failed — check SMTP settings.)"

            _sync_session_schedule_from_db(auth_context=auth_ctx)
            st.session_state.pop(conflict_key, None)
            st.session_state.pop(PENDING_LIVE_EDIT_KEY, None)
            st.session_state[
                board_flash_notice_key(flash_notice_target or key_prefix)
            ] = (
                f"Applied **{len(commit_res.diff_report.changed_slots)}** live schedule change(s) to "
                f"**{commit_res.updated_result.cycle_dates.window_summary}**.{email_note}"
            )
            st.rerun()
            return

    # Render persisted conflict banner + Reload button at top level so clicks survive Streamlit reruns.
    conflict_msg = st.session_state.get(conflict_key)
    if isinstance(conflict_msg, str) and conflict_msg.strip():
        st.error(conflict_msg)
        if st.button(
            "🔄 Reload Latest Schedule",
            type="primary",
            key=f"{key_prefix}_live_reload_btn",
        ):
            st.session_state.pop(conflict_key, None)
            st.session_state.pop(PENDING_LIVE_EDIT_KEY, None)
            _sync_session_schedule_from_db(auth_context=auth_ctx)
            st.rerun()


def _render_attendance_quick_log_body(
    block_result: ScheduleResult,
    event: InteractiveBoardAttendanceEvent,
    *,
    published_blocks: list[tuple[str, str, ScheduleResult, bool]] | None = None,
    key_prefix: str = "iboard",
    flash_notice_target: str | None = None,
    auth_context: AuthContext | None | object = _UNSET_AUTH_CONTEXT,
    board_mode: str = "manager_live_edit",
    has_staged_edits: bool = False,
) -> None:
    """
    Renders the Manager-only Live Master Board attendance quick-log workflow (`A6`/`A9`).
    Enforces server-side `require_manager`, `db_read_error` lockout, live-only mode and
    no-staged-edits guards, excused/unexcused classification parity, optional timing
    validation, and `D-003` redacted open-shift broadcast emails.
    """
    if auth_context is _UNSET_AUTH_CONTEXT:
        resolved_auth: AuthContext | None = get_current_auth_context()
    elif isinstance(auth_context, AuthContext):
        resolved_auth = auth_context
    else:
        resolved_auth = None

    try:
        if resolved_auth is None:
            raise AuthorizationError("Dispatch Manager authentication is required.")
        auth_ctx = require_manager(resolved_auth)
    except AuthorizationError as exc:
        st.error(str(exc))
        return

    db_degraded = bool(st.session_state.get("db_read_error", False))
    if db_degraded:
        st.error(
            "Database is currently in read-only degraded mode. "
            "Attendance quick-log is disabled until connectivity is restored."
        )
        return

    if board_mode != "manager_live_edit":
        st.error(
            "Attendance quick-log is only available on the Live Master Schedule "
            "(disabled in Draft and Past Schedule views)."
        )
        return

    if has_staged_edits or bool(st.session_state.get(PENDING_LIVE_EDIT_KEY)):
        st.error(
            "Apply or discard staged live schedule edits before logging an attendance incident."
        )
        return

    # Consume pending attendance state on open so ×/Escape dismissal never reopens.
    st.session_state.pop(PENDING_ATTENDANCE_EVENT_KEY, None)
    error_key = _attendance_error_key(key_prefix)
    widget_prefix = f"_iboard_attendance_{key_prefix}"

    day_labels = block_result.cycle_dates.day_labels
    if 0 <= event.slot.day_idx < len(day_labels):
        _, wk_num, day_lbl, iso_dt = day_labels[event.slot.day_idx]
    else:
        wk_num, day_lbl, iso_dt = (
            (event.slot.day_idx // 7) + 1,
            f"Day {event.slot.day_idx}",
            event.iso_date,
        )

    clean_driver = normalize_driver_name(event.driver_name)
    action_heading = (
        "Log Call-Out / Absence" if event.action == "callout" else "Log Tardy"
    )
    st.markdown(
        f"**{action_heading}** — **{clean_driver}** • {day_lbl} (Week {wk_num}, `{iso_dt}`) • "
        f"**Van {event.slot.vehicle_id}** • `{event.slot.shift_key}`"
    )

    if event.action == "callout":
        class_labels = list(_CALLOUT_CLASSIFICATION_OPTIONS.keys())
        selected_class = str(
            st.radio(
                "Absence Classification:",
                options=class_labels,
                key=f"{widget_prefix}_class",
            )
            or class_labels[0]
        )
        is_excused, incident_category = _CALLOUT_CLASSIFICATION_OPTIONS.get(
            selected_class, (False, UNEXCUSED_CALLOUT_CATEGORY)
        )
        vacate_to_open = bool(
            st.checkbox(
                "Vacate slot to ★ OPEN SHIFT (allow drivers to claim)",
                value=False,
                key=f"{widget_prefix}_vacate_chk",
            )
        )
        broadcast_open = bool(
            st.checkbox(
                "📧 Broadcast Open Shift Alert email to eligible drivers",
                value=False,
                disabled=not vacate_to_open,
                key=f"{widget_prefix}_broadcast_chk",
            )
        )
        notes = str(
            st.text_input(
                "Manager Notes (internal only — never included in driver emails):",
                value="",
                max_chars=240,
                key=f"{widget_prefix}_notes",
            )
            or ""
        )
        with st.expander(
            "⏱️ Optional Timing Details (Leave Blank for Fast Quick-Log)",
            expanded=False,
        ):
            t_col1, t_col2 = st.columns(2)
            with t_col1:
                notice_raw = str(
                    st.text_input(
                        "Call-Out Notice (min, optional):",
                        value="",
                        placeholder="e.g. 45 or 0",
                        key=f"{widget_prefix}_notice_min",
                    )
                    or ""
                )
            with t_col2:
                co_sched_start_raw = str(
                    st.text_input(
                        "Scheduled Start (HH:MM PT, optional):",
                        value="",
                        placeholder="e.g. 06:00",
                        key=f"{widget_prefix}_sched_start",
                    )
                    or ""
                )
            _, inline_notice_err = _parse_optional_non_negative_int(
                notice_raw, field_label="Call-Out Notice (min)"
            )
            _, inline_co_sched_err = _parse_optional_shift_clock_time(
                co_sched_start_raw,
                calendar_date_iso=iso_dt or event.iso_date,
                field_label="Scheduled Start",
            )
            if inline_notice_err:
                st.warning(inline_notice_err)
            if inline_co_sched_err:
                st.warning(inline_co_sched_err)

        btn_col1, btn_col2 = st.columns(2)
        with btn_col1:
            submit_clicked = st.button(
                "✅ Log Call-Out",
                type="primary",
                width="stretch",
                disabled=db_degraded,
                key=f"{widget_prefix}_submit_btn",
            )
        with btn_col2:
            cancel_clicked = st.button(
                "Cancel",
                width="stretch",
                key=f"{widget_prefix}_cancel_btn",
            )

        if cancel_clicked:
            st.session_state.pop(error_key, None)
            st.session_state.pop(PENDING_ATTENDANCE_EVENT_KEY, None)
            st.rerun()
            return

        if submit_clicked:
            parsed_notice, notice_err = _parse_optional_non_negative_int(
                notice_raw, field_label="Call-Out Notice (min)"
            )
            parsed_co_sched, co_sched_err = _parse_optional_shift_clock_time(
                co_sched_start_raw,
                calendar_date_iso=iso_dt or event.iso_date,
                field_label="Scheduled Start",
            )
            if notice_err or co_sched_err:
                st.error(notice_err or co_sched_err or "Invalid timing input.")
                return
            try:
                run_async(
                    _execute_mark_slot_called_out(
                        day_idx=event.slot.day_idx,
                        vehicle_id=event.slot.vehicle_id,
                        shift=event.slot.shift_key,
                        driver_name=clean_driver,
                        block_week_of=event.block_id,
                        vacate_to_open=vacate_to_open,
                        notes=notes,
                        is_excused=is_excused,
                        incident_category=incident_category,
                        scheduled_start_time=parsed_co_sched,
                        notice_minutes=parsed_notice,
                        auth_context=auth_ctx,
                    )
                )
            except AuthorizationError as exc:
                st.error(str(exc))
                return
            except AttendanceConflictError as exc:
                _sync_session_schedule_from_db(auth_context=auth_ctx)
                st.session_state[error_key] = str(exc)
            except (LookupError, ValueError) as exc:
                st.session_state[error_key] = str(exc)
            except (
                SQLAlchemyError,
                DatabaseConfigurationError,
                OSError,
                TimeoutError,
                RuntimeError,
            ):
                logger.exception(
                    "Failed to log quick call-out for %s on %s.",
                    clean_driver,
                    iso_dt,
                )
                st.error("Unable to log call-out right now. Please try again.")
                return
            else:
                email_note = ""
                if vacate_to_open and broadcast_open:
                    try:
                        email_res = _notify_eligible_drivers_of_open_shift(
                            block_result,
                            day_idx=event.slot.day_idx,
                            vehicle_id=event.slot.vehicle_id,
                            raw_shift=event.slot.shift_key,
                            reason_context=REDACTED_OPEN_SHIFT_BROADCAST_CONTEXT,
                            blocks_list=published_blocks,
                            auth_context=auth_ctx,
                        )
                        log_entry = email_res.get("log_entry")
                        raw_status = (
                            log_entry.get("delivery_status")
                            if isinstance(log_entry, dict)
                            else None
                        ) or email_res.get("mode", "prepared")
                        email_note = f" Open-shift broadcast status: `{raw_status}`."
                    except (
                        OSError,
                        TimeoutError,
                        RuntimeError,
                        ValueError,
                        SQLAlchemyError,
                    ):
                        logger.exception(
                            "Failed to broadcast open-shift alert after quick call-out."
                        )
                        email_note = (
                            " (Call-out saved, but open-shift broadcast email failed.)"
                        )

                _sync_session_schedule_from_db(auth_context=auth_ctx)
                st.session_state.pop(error_key, None)
                st.session_state.pop(PENDING_ATTENDANCE_EVENT_KEY, None)
                vacate_note = " and vacated to ★ OPEN SHIFT" if vacate_to_open else ""
                st.session_state[
                    board_flash_notice_key(flash_notice_target or key_prefix)
                ] = (
                    f"Logged **{selected_class}** for **{clean_driver}** "
                    f"({day_lbl}, Van {event.slot.vehicle_id} {event.slot.shift_key}){vacate_note}.{email_note}"
                )
                st.rerun()
                return
    else:
        tardy_labels = list(_TARDY_CLASSIFICATION_OPTIONS.keys())
        selected_tardy_class = str(
            st.radio(
                "Tardiness Classification:",
                options=tardy_labels,
                key=f"{widget_prefix}_class",
            )
            or tardy_labels[0]
        )
        is_excused_tardy, tardy_category = _TARDY_CLASSIFICATION_OPTIONS.get(
            selected_tardy_class, (False, UNEXCUSED_TARDY_CATEGORY)
        )
        notes = str(
            st.text_input(
                "Manager Notes (internal only):",
                value="",
                max_chars=240,
                key=f"{widget_prefix}_notes",
            )
            or ""
        )
        with st.expander(
            "⏱️ Optional Timing Details (Leave Blank for Fast Quick-Log)",
            expanded=False,
        ):
            td_c1, td_c2, td_c3 = st.columns(3)
            with td_c1:
                td_sched_start_raw = str(
                    st.text_input(
                        "Scheduled Start (HH:MM PT, optional):",
                        value="",
                        placeholder="e.g. 06:00",
                        key=f"{widget_prefix}_sched_start",
                    )
                    or ""
                )
            with td_c2:
                td_actual_arrival_raw = str(
                    st.text_input(
                        "Actual Arrival (HH:MM PT, optional):",
                        value="",
                        placeholder="e.g. 06:15",
                        key=f"{widget_prefix}_actual_arrival",
                    )
                    or ""
                )
            with td_c3:
                td_mins_late_raw = str(
                    st.text_input(
                        "Minutes Late (optional):",
                        value="",
                        placeholder="e.g. 15 or 0",
                        key=f"{widget_prefix}_mins_late",
                    )
                    or ""
                )
            td_inline_iso = iso_dt or event.iso_date
            _, inline_td_sched_err = _parse_optional_shift_clock_time(
                td_sched_start_raw,
                calendar_date_iso=td_inline_iso,
                field_label="Scheduled Start",
            )
            _, inline_td_arr_err = _parse_optional_shift_clock_time(
                td_actual_arrival_raw,
                calendar_date_iso=td_inline_iso,
                field_label="Actual Arrival",
            )
            _, inline_td_min_err = _parse_optional_non_negative_int(
                td_mins_late_raw,
                field_label="Minutes Late",
            )
            if inline_td_sched_err:
                st.warning(inline_td_sched_err)
            if inline_td_arr_err:
                st.warning(inline_td_arr_err)
            if inline_td_min_err:
                st.warning(inline_td_min_err)

        btn_col1, btn_col2 = st.columns(2)
        with btn_col1:
            submit_clicked = st.button(
                "✅ Log Tardy",
                type="primary",
                width="stretch",
                disabled=db_degraded,
                key=f"{widget_prefix}_submit_btn",
            )
        with btn_col2:
            cancel_clicked = st.button(
                "Cancel",
                width="stretch",
                key=f"{widget_prefix}_cancel_btn",
            )

        if cancel_clicked:
            st.session_state.pop(error_key, None)
            st.session_state.pop(PENDING_ATTENDANCE_EVENT_KEY, None)
            st.rerun()
            return

        if submit_clicked:
            td_iso_date = iso_dt or event.iso_date
            parsed_td_sched, td_sched_err = _parse_optional_shift_clock_time(
                td_sched_start_raw,
                calendar_date_iso=td_iso_date,
                field_label="Scheduled Start",
            )
            parsed_td_arr, td_arr_err = _parse_optional_shift_clock_time(
                td_actual_arrival_raw,
                calendar_date_iso=td_iso_date,
                field_label="Actual Arrival",
            )
            parsed_td_min, td_min_err = _parse_optional_non_negative_int(
                td_mins_late_raw,
                field_label="Minutes Late",
            )
            first_td_err = td_sched_err or td_arr_err or td_min_err
            if first_td_err:
                st.error(first_td_err)
                return

            clean_notes = notes.strip()
            if parsed_td_min is not None and parsed_td_min > 0:
                combined_notes = (
                    f"{parsed_td_min} min late — {clean_notes}"
                    if clean_notes
                    else f"{parsed_td_min} min late"
                )
            else:
                combined_notes = clean_notes

            try:
                td_saved = run_async(
                    _db_record_tardiness(
                        calendar_date_iso=td_iso_date,
                        driver_name=clean_driver,
                        vehicle_id=event.slot.vehicle_id,
                        shift_key=event.slot.shift_key,
                        day_idx=event.slot.day_idx,
                        day_label=day_lbl,
                        week_of=event.block_id,
                        notes=combined_notes,
                        is_excused=is_excused_tardy,
                        incident_category=tardy_category,
                        scheduled_start_time=parsed_td_sched,
                        actual_arrival_time=parsed_td_arr,
                        minutes_late=parsed_td_min,
                        auth_context=auth_ctx,
                    )
                )
            except AuthorizationError as exc:
                st.error(str(exc))
                return
            except ValueError as exc:
                st.session_state[error_key] = str(exc)
            except (
                SQLAlchemyError,
                DatabaseConfigurationError,
                OSError,
                TimeoutError,
                RuntimeError,
            ):
                logger.exception(
                    "Failed to log quick tardy for %s on %s.",
                    clean_driver,
                    iso_dt,
                )
                st.error("Unable to log tardiness right now. Please try again.")
                return
            else:
                st.session_state.pop(error_key, None)
                st.session_state.pop(PENDING_ATTENDANCE_EVENT_KEY, None)
                saved_mins = (
                    td_saved.get("minutesLate")
                    if isinstance(td_saved, dict)
                    else parsed_td_min
                )
                late_suffix = (
                    f" ({saved_mins} min late)"
                    if isinstance(saved_mins, int) and saved_mins > 0
                    else ""
                )
                st.session_state[
                    board_flash_notice_key(flash_notice_target or key_prefix)
                ] = (
                    f"Logged **{selected_tardy_class}**{late_suffix} for **{clean_driver}** "
                    f"({day_lbl}, Van {event.slot.vehicle_id} {event.slot.shift_key})."
                )
                st.rerun()
                return

    err_msg = st.session_state.get(error_key)
    if isinstance(err_msg, str) and err_msg.strip():
        st.error(err_msg)


@st.dialog("★ Pick Up Open Shift")
def open_shift_pickup_dialog(
    result: ScheduleResult,
    slot: BoardSlotRef,
    *,
    published_blocks: list[tuple[str, str, ScheduleResult, bool]] | None = None,
    key_prefix: str = "iboard",
    flash_notice_target: str | None = None,
) -> None:
    """Modal dialog for Driver PIN–gated open-shift pickup confirmation."""
    _render_open_shift_pickup_body(
        result,
        slot,
        published_blocks=published_blocks,
        key_prefix=key_prefix,
        flash_notice_target=flash_notice_target,
    )


@st.dialog("📋 Review & Apply Live Schedule Changes")
def live_edit_review_dialog(
    block_result: ScheduleResult,
    edits: Sequence[BoardEditAction],
    *,
    block_id: str,
    expected_version_token: str | None,
    published_blocks: list[tuple[str, str, ScheduleResult, bool]] | None = None,
    key_prefix: str = "iboard",
    flash_notice_target: str | None = None,
) -> None:
    """Modal dialog for Manager live-edit diff review and optional driver email dispatch."""
    _render_live_edit_review_body(
        block_result,
        edits,
        block_id=block_id,
        expected_version_token=expected_version_token,
        published_blocks=published_blocks,
        key_prefix=key_prefix,
        flash_notice_target=flash_notice_target,
    )


@st.dialog("📋 Quick-Log Attendance Incident")
def attendance_quick_log_dialog(
    block_result: ScheduleResult,
    event: InteractiveBoardAttendanceEvent,
    *,
    published_blocks: list[tuple[str, str, ScheduleResult, bool]] | None = None,
    key_prefix: str = "iboard",
    flash_notice_target: str | None = None,
) -> None:
    """Modal dialog for Manager-only Live Master Board attendance quick-log (`A6`/`A9`)."""
    _render_attendance_quick_log_body(
        block_result,
        event,
        published_blocks=published_blocks,
        key_prefix=key_prefix,
        flash_notice_target=flash_notice_target,
    )


__all__ = [
    "ATTENDANCE_ERROR_KEY_PREFIX",
    "BOARD_FLASH_NOTICE_KEY",
    "LIVE_EDIT_CONFLICT_KEY_PREFIX",
    "PENDING_ATTENDANCE_EVENT_KEY",
    "PENDING_LIVE_EDIT_KEY",
    "PENDING_PICKUP_EVENT_KEY",
    "PICKUP_CONFLICT_KEY_PREFIX",
    "REDACTED_OPEN_SHIFT_BROADCAST_CONTEXT",
    "_attendance_error_key",
    "_live_edit_conflict_key",
    "_notify_affected_drivers_of_live_edits",
    "_parse_optional_non_negative_int",
    "_parse_optional_shift_clock_time",
    "_pickup_conflict_key",
    "_render_attendance_quick_log_body",
    "_render_live_edit_review_body",
    "_render_open_shift_pickup_body",
    "_resolve_active_roster_names",
    "attendance_quick_log_dialog",
    "board_flash_notice_key",
    "live_edit_review_dialog",
    "open_shift_pickup_dialog",
]
