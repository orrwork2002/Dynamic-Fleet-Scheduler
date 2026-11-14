from __future__ import annotations
import datetime as dt
from datetime import datetime, timezone
import urllib.parse
from urllib.parse import quote
import uuid
from typing import Any, Dict, List, Optional, Tuple
from src.models import (
    SHIFT_TIME_WINDOWS,
    ScheduleResult,
    _get_co_driver_on_slot,
    _parse_shift_and_seat,
    normalize_driver_name,
)

def _generate_driver_ics_calendar(
    blocks_to_render: List[Tuple[str, str, ScheduleResult, bool]],
    driver_name: str,
) -> str:
    """
    Generates an RFC 5545 `.ics` iCalendar file containing all scheduled shifts for
    `driver_name` across the provided 2-week schedule blocks. Compatible with Google Calendar,
    Apple Calendar, and Microsoft Outlook.
    """
    norm_drv = normalize_driver_name(driver_name)
    dtstamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Seattle Hub Driver Scheduling Engine//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:Seattle Hub Shifts - {norm_drv}",
        "X-WR-TIMEZONE:America/Los_Angeles",
    ]

    for _, b_lbl, b_res, _ in blocks_to_render:
        for day_idx, wk_num, day_lbl, iso_dt in b_res.cycle_dates.day_labels:
            shf, veh = b_res.driver_lookup.get((norm_drv, day_idx), ("OFF", "—"))
            if shf == "OFF" or veh in ("—", "GROUNDED"):
                continue
            ymd = iso_dt.replace("-", "")
            start_hms, end_hms, human_hours = SHIFT_TIME_WINDOWS.get(
                shf, ("080000", "163000", "Scheduled Shift")
            )
            co_driver = _get_co_driver_on_slot(b_res, norm_drv, day_idx)
            veh_partner_label = f"🚐 Van {veh} • Partner: {co_driver}" if co_driver else f"Van {veh}"
            uid = f"seattle-hub-{ymd}-{norm_drv.lower().replace(' ', '')}-van{veh}@fleet-scheduler.example.com"
            summary = (
                f"🚐 Van {veh} • Partner: {co_driver} • {shf} Shift ({norm_drv})"
                if co_driver
                else f"🚐 Van {veh} • {shf} Shift ({norm_drv})"
            )
            desc = (
                f"Seattle Hub Scheduled Shift\\n"
                f"Driver: {norm_drv}\\n"
                f"Shift Window: {shf} ({human_hours})\\n"
                f"Assigned Vehicle: {veh_partner_label}\\n"
                f"Cycle: {b_res.cycle_dates.window_summary} (Week {wk_num}, {day_lbl})"
            )
            lines.extend(
                [
                    "BEGIN:VEVENT",
                    f"UID:{uid}",
                    f"DTSTAMP:{dtstamp}",
                    f"DTSTART;TZID=America/Los_Angeles:{ymd}T{start_hms}",
                    f"DTEND;TZID=America/Los_Angeles:{ymd}T{end_hms}",
                    f"SUMMARY:{summary}",
                    f"LOCATION:Seattle Hub — Van {veh}",
                    f"DESCRIPTION:{desc}",
                    "BEGIN:VALARM",
                    "TRIGGER:-PT60M",
                    "ACTION:DISPLAY",
                    "DESCRIPTION:Upcoming Seattle Hub Shift Reminder",
                    "END:VALARM",
                    "END:VEVENT",
                ]
            )

    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"

def _build_google_calendar_event_Links(
    blocks_to_render: List[Tuple[str, str, ScheduleResult, bool]],
    driver_name: str,
) -> List[Dict[str, str]]:
    """Builds 1-click Google Calendar template URLs for each scheduled shift."""
    norm_drv = normalize_driver_name(driver_name)
    links: List[Dict[str, str]] = []
    for _, _, b_res, _ in blocks_to_render:
        for day_idx, wk_num, day_lbl, iso_dt in b_res.cycle_dates.day_labels:
            shf, veh = b_res.driver_lookup.get((norm_drv, day_idx), ("OFF", "—"))
            if shf == "OFF" or veh in ("—", "GROUNDED"):
                continue
            ymd = iso_dt.replace("-", "")
            start_hms, end_hms, human_hours = SHIFT_TIME_WINDOWS.get(
                shf, ("080000", "163000", "Scheduled Shift")
            )
            co_driver = _get_co_driver_on_slot(b_res, norm_drv, day_idx)
            veh_disp = f"{veh} • Partner: {co_driver}" if co_driver else str(veh)
            title = (
                f"🚐 Seattle Hub: {shf} Shift (Van {veh} • Partner: {co_driver})"
                if co_driver
                else f"🚐 Seattle Hub: {shf} Shift (Van {veh})"
            )
            details = f"Driver: {norm_drv} | Shift: {shf} ({human_hours}) | Assigned Vehicle: Van {veh_disp}"
            location = f"Seattle Hub — Van {veh}"
            gcal_url = (
                "https://calendar.google.com/calendar/render?action=TEMPLATE"
                f"&text={quote(title)}"
                f"&dates={ymd}T{start_hms}/{ymd}T{end_hms}"
                f"&details={quote(details)}"
                f"&location={quote(location)}"
                "&ctz=America/Los_Angeles"
            )
            links.append(
                {
                    "date": iso_dt,
                    "day_label": f"{day_lbl} (W{wk_num})",
                    "shift": shf,
                    "vehicle": veh_disp,
                    "hours": human_hours,
                    "url": gcal_url,
                }
            )
    return links
