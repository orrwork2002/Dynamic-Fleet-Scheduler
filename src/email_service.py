from __future__ import annotations
import datetime as dt
from datetime import datetime
from email.message import EmailMessage
import os
import re
import smtplib
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple
import urllib.parse
from urllib.parse import quote
import streamlit as st
from src.auth import _get_manager_auth_config
from src.guardrails import (
    _check_swap_request_consecutive_flag,
    _check_swap_request_qualification_flag,
    _evaluate_driver_consecutive_streak,
    _is_shift_giveaway_request,
    _is_time_off_request,
)
from src.history_store import run_async
from src.models import (
    DRIVER_EMAILS,
    MAX_CONSECUTIVE_DAYS_LIMIT,
    SHIFT_TIME_WINDOWS,
    DriverProfile,
    ScheduleResult,
    _get_vehicle_crew_size,
    _is_driver_two_person_qualified,
    _parse_shift_and_seat,
    is_open_shift_entity,
    normalize_driver_name,
    normalize_raw_shift,
)

if TYPE_CHECKING:
    from src.swap_routes import SwapRequestResponse

def _get_smtp_configuration() -> Dict[str, Any]:
    """
    Resolves non-secret SMTP settings from PostgreSQL-persisted settings, `st.secrets`,
    or environment variables, and resolves `SMTP_PASSWORD` strictly from `st.secrets`,
    environment variables, or ephemeral session state.
    """
    cfg: Dict[str, Any] = {
        "host": os.getenv("SMTP_HOST", "smtp.gmail.com"),
        "port": int(os.getenv("SMTP_PORT", "587") or 587),
        "user": os.getenv("SMTP_USER", ""),
        "password": "",
        "from_email": os.getenv("SMTP_FROM", ""),
    }
    try:
        if "SMTP_HOST" in st.secrets:
            cfg["host"] = str(st.secrets["SMTP_HOST"]).strip()
        if "SMTP_PORT" in st.secrets:
            cfg["port"] = int(st.secrets["SMTP_PORT"])
        if "SMTP_USER" in st.secrets:
            cfg["user"] = str(st.secrets["SMTP_USER"]).strip()
        if "SMTP_FROM" in st.secrets:
            cfg["from_email"] = str(st.secrets["SMTP_FROM"]).strip()
    except Exception:
        pass

    db_smtp = st.session_state.get("persisted_smtp_config", {})
    if isinstance(db_smtp, dict):
        if db_smtp.get("host"):
            cfg["host"] = str(db_smtp["host"]).strip()
        if db_smtp.get("port"):
            cfg["port"] = int(db_smtp["port"])
        if db_smtp.get("user") is not None and str(db_smtp.get("user", "")).strip():
            cfg["user"] = str(db_smtp["user"]).strip()
        if db_smtp.get("from_email") is not None and str(db_smtp.get("from_email", "")).strip():
            cfg["from_email"] = str(db_smtp["from_email"]).strip()

    # Resolve SMTP_PASSWORD from st.secrets / environment variables or ephemeral session state
    # (never from PostgreSQL-persisted active_schedule_metadata id=5).
    for session_pw_key in ("smtp_password", "SMTP_PASSWORD", "ephemeral_smtp_password"):
        raw_session_pw = st.session_state.get(session_pw_key)
        if raw_session_pw is not None and str(raw_session_pw).strip():
            cfg["password"] = str(raw_session_pw).strip()
            break

    env_pw = os.getenv("SMTP_PASSWORD")
    if env_pw is not None and env_pw.strip():
        cfg["password"] = env_pw.strip()

    try:
        if "SMTP_PASSWORD" in st.secrets:
            raw_sec_pw = st.secrets["SMTP_PASSWORD"]
            if raw_sec_pw is not None and str(raw_sec_pw).strip():
                cfg["password"] = str(raw_sec_pw).strip()
    except Exception:
        pass

    if not cfg["from_email"]:
        cfg["from_email"] = cfg["user"] or "dispatch.lead@example.com"
    return cfg


_get_smtp_config = _get_smtp_configuration

def _get_driver_email_map() -> Dict[str, str]:
    """Returns the active driver name -> email dictionary (merging defaults with PostgreSQL-persisted custom emails)."""
    base_map = dict(DRIVER_EMAILS)
    custom_map = st.session_state.get("custom_driver_emails", {})
    if isinstance(custom_map, dict):
        for k, v in custom_map.items():
            if k and v is not None:
                base_map[str(k).strip()] = str(v).strip()
    # Ensure every driver currently on the roster has an entry
    for d in st.session_state.get("drivers", []):
        if d.name not in base_map:
            slug = re.sub(r"[^a-z0-9]", "", d.name.lower())
            base_map[d.name] = f"{slug}@example.com"
    return base_map

def _build_gmail_and_mailto_links(
    recipients: List[str],
    subject: str,
    body: str,
) -> Tuple[str, str]:
    """Builds 1-click Gmail Web Compose and standard `mailto:` URLs as an instant browser fallback."""
    to_joined = ",".join(r.strip() for r in recipients if r and "@" in r)
    gmail_url = (
        "https://mail.google.com/mail/?view=cm&fs=1"
        f"&to={quote(to_joined)}"
        f"&su={quote(subject)}"
        f"&body={quote(body)}"
    )
    mailto_url = (
        f"mailto:{quote(to_joined)}"
        f"?subject={quote(subject)}"
        f"&body={quote(body)}"
    )
    return gmail_url, mailto_url

def _deliver_smtp_message(smtp_cfg: Dict[str, Any], msg: EmailMessage) -> None:
    """Delivers `msg` using either `SMTP_SSL` (port 465) or `SMTP` + `STARTTLS` (port 587/25)."""
    host = str(smtp_cfg.get("host", "")).strip()
    port = int(smtp_cfg.get("port", 587))
    user = str(smtp_cfg.get("user", "")).strip()
    # Gmail App Passwords are often pasted with spaces (e.g. "abcd efgh ijkl mnop"); strip spaces for auth
    raw_pw = str(smtp_cfg.get("password", "")).strip()
    pw = raw_pw.replace(" ", "") if "gmail" in host.lower() else raw_pw

    if port == 465:
        with smtplib.SMTP_SSL(host, port, timeout=12) as server:
            server.ehlo()
            if user and pw:
                server.login(user, pw)
            server.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=12) as server:
            server.ehlo()
            if port in (587, 25, 2525):
                server.starttls()
                server.ehlo()
            if user and pw:
                server.login(user, pw)
            server.send_message(msg)

def _persist_email_dispatch_log_safely() -> None:
    """Persists the email dispatch log to PostgreSQL when called outside an active event loop."""
    try:
        import asyncio

        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if running_loop is not None and running_loop.is_running():
            return
        from src.state_persistence import _save_email_settings_and_log_to_db

        run_async(_save_email_settings_and_log_to_db())
    except Exception:
        pass


def _send_hub_email_notification(
    recipients: List[str],
    subject: str,
    body: str,
    category: str = "Alert",
) -> Dict[str, Any]:
    """
    Sends an email to `recipients` via SMTP if credentials are configured, records the event
    in `st.session_state.email_dispatch_log` (and persists to PostgreSQL), and generates
    1-click Gmail Web / `mailto:` compose links.
    """
    clean_recipients = sorted({r.strip() for r in recipients if r and "@" in r})
    timestamp_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    smtp_cfg = _get_smtp_configuration()
    gmail_url, mailto_url = _build_gmail_and_mailto_links(clean_recipients, subject, body)

    if "email_dispatch_log" not in st.session_state:
        st.session_state.email_dispatch_log = []

    if not clean_recipients:
        entry = {
            "timestamp": timestamp_str,
            "category": category,
            "subject": subject,
            "recipients": [],
            "delivery": "⚠️ Skipped (No valid recipient emails)",
            "body": body,
            "gmail_url": gmail_url,
            "mailto_url": mailto_url,
        }
        st.session_state.email_dispatch_log.insert(0, entry)
        return {"sent": False, "mode": "skipped", "recipients": [], "error": "No recipients", "gmail_url": gmail_url, "mailto_url": mailto_url}

    has_creds = bool(smtp_cfg.get("host") and smtp_cfg.get("user") and smtp_cfg.get("password"))
    if not has_creds:
        entry = {
            "timestamp": timestamp_str,
            "category": category,
            "subject": subject,
            "recipients": clean_recipients,
            "delivery": "📋 Prepared (Enter Gmail/SMTP App Password in Email Settings for auto-send, or click 'Open in Gmail')",
            "body": body,
            "gmail_url": gmail_url,
            "mailto_url": mailto_url,
        }
        st.session_state.email_dispatch_log.insert(0, entry)
        _persist_email_dispatch_log_safely()
        return {"sent": False, "mode": "prepared", "recipients": clean_recipients, "error": "SMTP credentials not configured", "gmail_url": gmail_url, "mailto_url": mailto_url}

    try:
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = smtp_cfg["from_email"]
        msg["To"] = ", ".join(clean_recipients)
        msg.set_content(body)

        _deliver_smtp_message(smtp_cfg, msg)

        entry = {
            "timestamp": timestamp_str,
            "category": category,
            "subject": subject,
            "recipients": clean_recipients,
            "delivery": f"✅ Sent via SMTP ({smtp_cfg['host']}:{smtp_cfg['port']})",
            "body": body,
            "gmail_url": gmail_url,
            "mailto_url": mailto_url,
        }
        st.session_state.email_dispatch_log.insert(0, entry)
        _persist_email_dispatch_log_safely()
        return {"sent": True, "mode": "smtp", "recipients": clean_recipients, "error": None, "gmail_url": gmail_url, "mailto_url": mailto_url}
    except Exception as exc:
        entry = {
            "timestamp": timestamp_str,
            "category": category,
            "subject": subject,
            "recipients": clean_recipients,
            "delivery": f"❌ SMTP Error: {exc}",
            "body": body,
            "gmail_url": gmail_url,
            "mailto_url": mailto_url,
        }
        st.session_state.email_dispatch_log.insert(0, entry)
        _persist_email_dispatch_log_safely()
        return {"sent": False, "mode": "error", "recipients": clean_recipients, "error": str(exc), "gmail_url": gmail_url, "mailto_url": mailto_url}

def _find_eligible_drivers_for_open_shift(
    block_res: ScheduleResult,
    day_idx: int,
    raw_shift: str,
    match_shift_type_only: bool = True,
    blocks_list: Optional[List[Tuple[str, str, ScheduleResult, bool]]] = None,
    vehicle_id: Optional[str] = None,
) -> List[Tuple[DriverProfile, str, bool]]:
    """
    Finds active drivers who are OFF and available on `day_idx` for `raw_shift`.
    Returns a list of `(DriverProfile, email_address, would_exceed_6_consec_days)`.
    """
    email_map = _get_driver_email_map()
    all_blks = blocks_list or [
        (block_res.cycle_dates.week1_start.isoformat(), f"Cycle: {block_res.cycle_dates.window_summary}", block_res, True)
    ]
    blk_id = block_res.cycle_dates.week1_start.isoformat()
    eligible: List[Tuple[DriverProfile, str, bool]] = []

    base_raw_shift = normalize_raw_shift(raw_shift)
    requires_two_person = bool(
        vehicle_id and _get_vehicle_crew_size(vehicle_id, result=block_res) == 2
    )
    for d in block_res.driver_profiles:
        if d.status.strip().lower() != "active":
            continue
        if match_shift_type_only and d.shift_type != base_raw_shift:
            continue
        if requires_two_person and not _is_driver_two_person_qualified(d, result=block_res):
            continue
        cur_shf, _ = block_res.driver_lookup.get((d.name, day_idx), ("OFF", "—"))
        if cur_shf != "OFF":
            continue
        if (day_idx % 7) not in d.available_weekdays:
            continue
        if day_idx in d.unavailable_days:
            continue

        max_s, _ = _evaluate_driver_consecutive_streak(
            d.name,
            all_blks,
            target_block_week_of=blk_id,
            extra_work_days_in_target=[day_idx],
        )
        exceeds_6 = max_s > MAX_CONSECUTIVE_DAYS_LIMIT
        drv_email = email_map.get(d.name, "")
        eligible.append((d, drv_email, exceeds_6))

    return eligible

def _notify_eligible_drivers_of_open_shift(
    block_res: ScheduleResult,
    day_idx: int,
    vehicle_id: str,
    raw_shift: str,
    reason_context: str = "New Open Shift Posted",
    blocks_list: Optional[List[Tuple[str, str, ScheduleResult, bool]]] = None,
) -> Dict[str, Any]:
    """
    Automatically sends an Open Shift Available email alert to all eligible off-duty drivers
    (excluding drivers who would exceed 6 consecutive working days, or noting them).
    """
    day_labels = block_res.cycle_dates.day_labels
    _, wk_num, day_lbl, iso_dt = next(
        (d for d in day_labels if d[0] == day_idx),
        (day_idx, (day_idx // 7) + 1, f"Day {day_idx}", ""),
    )
    base_shf, seat_num = _parse_shift_and_seat(raw_shift)
    eligible = _find_eligible_drivers_for_open_shift(
        block_res,
        day_idx=day_idx,
        raw_shift=base_shf,
        match_shift_type_only=True,
        blocks_list=blocks_list,
        vehicle_id=vehicle_id,
    )
    # Prefer drivers who do NOT exceed the 6-consecutive-day cap
    safe_eligible = [item for item in eligible if not item[2]]
    target_pool = safe_eligible if safe_eligible else eligible

    recipients = [em for _, em, _ in target_pool if em]
    driver_names = [d.name for d, _, _ in target_pool]
    _, _, human_hours = SHIFT_TIME_WINDOWS.get(raw_shift, ("", "", raw_shift))

    subject = f"🚐 Open {raw_shift} Shift Available: {day_lbl} ({iso_dt}) • Van {vehicle_id}"
    body = (
        f"Hello Seattle Hub {raw_shift} Team ({', '.join(driver_names) or 'Available Drivers'}),\n\n"
        f"An open shift is now available to claim in the Seattle Hub Driver Portal:\n\n"
        f"• Date: {day_lbl} (Week {wk_num}, {iso_dt})\n"
        f"• Shift Window: {raw_shift} ({human_hours})\n"
        f"• Vehicle: Van {vehicle_id}\n"
        f"• Cycle Window: {block_res.cycle_dates.window_summary}\n"
        f"• Context: {reason_context}\n\n"
        "To claim this shift:\n"
        "1. Open the Seattle Hub Driver Portal and go to the '🔀 Shift Swap & Open Shift Portal' tab.\n"
        "2. Select your name and choose '★ OPEN SHIFTS'.\n"
        "3. Choose '➕ Pick Up Extra Shift' (or move an existing shift) and submit for manager approval.\n\n"
        "— Seattle Hub Dispatch"
    )
    res = _send_hub_email_notification(
        recipients=recipients,
        subject=subject,
        body=body,
        category="Open Shift Alert",
    )
    res["eligible_drivers"] = driver_names
    return res

def _notify_on_new_driver_request(
    req: SwapRequestResponse,
    blocks_list: Optional[List[Tuple[str, str, ScheduleResult, bool]]] = None,
) -> Dict[str, Any]:
    """Emails Designated Managers (and any human trade partner) when a new request is submitted."""
    mgr_emails, _ = _get_manager_auth_config()
    email_map = _get_driver_email_map()
    recipients = list(mgr_emails)

    d1_em = email_map.get(req.driver1)
    if d1_em:
        recipients.append(d1_em)
    if req.driver2 and not is_open_shift_entity(req.driver2) and not _is_time_off_request(req.driver2, req.notes):
        d2_em = email_map.get(req.driver2)
        if d2_em:
            recipients.append(d2_em)

    req_type_str = (
        "Time Off / PTO Request"
        if _is_time_off_request(req.driver2, req.notes)
        else (
            "Shift Giveaway Request"
            if _is_shift_giveaway_request(req)
            else ("Open Shift Pickup" if req.openShiftRequestMode == "pickup" else "2-Way Shift Swap")
        )
    )
    consec_flag = (
        _check_swap_request_consecutive_flag(req, blocks_list)
        if blocks_list
        else None
    )
    qual_flag = (
        _check_swap_request_qualification_flag(req, blocks_list)
        if blocks_list
        else None
    )
    flag_line = f"\n⚠️ FATIGUE GUARDRAIL FLAG (>6 Consecutive Days): {consec_flag}\n" if consec_flag else ""
    if qual_flag:
        flag_line += f"\n{qual_flag}\n" ""

    subject = f"📨 New {req_type_str} Submitted ({req.id}): {req.driver1} — Cycle {req.weekOf}"
    body = (
        f"A new {req_type_str} ({req.id}) has been submitted in the Seattle Hub Portal:\n\n"
        f"• Request ID: {req.id}\n"
        f"• Schedule Block (Week Of): {req.weekOf}\n"
        f"• Requesting Driver: {req.driver1} ({req.driver1Day} • {req.driver1Shift})\n"
        f"• Target / Partner: {req.driver2} ({req.driver2Day} • {req.driver2Shift})\n"
        f"• Notes: {req.notes}\n"
        f"{flag_line}\n"
        "Managers can review and approve or decline this request in the '🔀 Shift Swap Portal (Manager Queue)' tab."
    )
    return _send_hub_email_notification(
        recipients=recipients,
        subject=subject,
        body=body,
        category=f"New {req_type_str}",
    )


def send_status_notification_email(
    swap_req: Any,
    new_status: str,
) -> Dict[str, Any]:
    """
    Dispatches a shift swap / open-shift pickup / Time-Off status notification email
    through `_send_hub_email_notification`, consolidating SMTP delivery, driver email
    resolution, and the live Email Dispatch Log in `src/email_service.py`.
    """
    driver1_raw = (getattr(swap_req, "driver1", "") or "").strip()
    driver2_raw = (getattr(swap_req, "driver2", "") or "").strip()
    notes = getattr(swap_req, "notes", "") or ""

    driver1 = normalize_driver_name(driver1_raw) if driver1_raw else ""
    driver2 = normalize_driver_name(driver2_raw) if driver2_raw else ""

    email_map = _get_driver_email_map()
    recipient1 = email_map.get(driver1) or email_map.get(driver1_raw)
    has_partner = bool(
        driver2_raw
        and not is_open_shift_entity(driver2_raw)
        and not _is_time_off_request(driver2_raw, notes)
    )
    recipient2 = (
        (email_map.get(driver2) or email_map.get(driver2_raw))
        if has_partner
        else None
    )

    recipients: List[str] = []
    if recipient1:
        recipients.append(recipient1)
    if recipient2 and recipient2 != recipient1:
        recipients.append(recipient2)

    req_id = getattr(swap_req, "id", "") or ""
    week_of = getattr(swap_req, "weekOf", "") or ""
    subject = f"Shift Request {req_id}: {new_status.upper()}"
    partner_greeting = f" & {driver2}" if has_partner else ""
    d1_day_display = getattr(swap_req, "driver1Day", None) or (
        f"Day {swap_req.driver1DayIdx}"
        if getattr(swap_req, "driver1DayIdx", None) is not None
        else "Pick Up Only (No Shift Given Up)"
    )
    d2_day_display = getattr(swap_req, "driver2Day", None) or (
        f"Day {swap_req.driver2DayIdx}"
        if getattr(swap_req, "driver2DayIdx", None) is not None
        else ""
    )
    cycle_clause = f" for cycle {week_of}" if week_of else ""
    body = (
        f"Hi {driver1}{partner_greeting},\n\n"
        f"Your shift request ({req_id}){cycle_clause} has been marked as {new_status.upper()} by dispatch.\n\n"
        f"• Driver 1 ({driver1}): {d1_day_display} – {getattr(swap_req, 'driver1Shift', '')}\n"
        f"• Driver 2 / Slot ({driver2_raw}): {d2_day_display} – {getattr(swap_req, 'driver2Shift', '')}\n"
        f"• Details / Vehicles: {notes}\n\n"
        "If you have questions, please reach out to dispatch."
    )

    res = _send_hub_email_notification(
        recipients=recipients,
        subject=subject,
        body=body,
        category=f"Request {new_status}",
    )
    if not recipients:
        res["error"] = f"No email mapped for driver: {driver1_raw}"
    return res


_notify_on_swap_status_change = send_status_notification_email

