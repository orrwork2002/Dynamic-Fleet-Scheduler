from __future__ import annotations

import re
from datetime import UTC, datetime
from urllib.parse import quote

from src.models import (
    SHIFT_TIME_WINDOWS,
    ScheduleResult,
    _get_co_driver_on_slot,
    _parse_shift_and_seat,
    is_worked_driver_lookup_entry,
    normalize_driver_name,
)

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_UID_SAFE_RE = re.compile(r"[^a-z0-9._-]+")

_PACIFIC_VTIMEZONE_LINES: tuple[str, ...] = (
    "BEGIN:VTIMEZONE",
    "TZID:America/Los_Angeles",
    "X-LIC-LOCATION:America/Los_Angeles",
    "BEGIN:DAYLIGHT",
    "TZOFFSETFROM:-0800",
    "TZOFFSETTO:-0700",
    "TZNAME:PDT",
    "DTSTART:19700308T020000",
    "RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=2SU",
    "END:DAYLIGHT",
    "BEGIN:STANDARD",
    "TZOFFSETFROM:-0700",
    "TZOFFSETTO:-0800",
    "TZNAME:PST",
    "DTSTART:19701101T020000",
    "RRULE:FREQ=YEARLY;BYMONTH=11;BYDAY=1SU",
    "END:STANDARD",
    "END:VTIMEZONE",
)


def _escape_ics_text(value: str) -> str:
    """Escapes text per RFC 5545 §3.3.11 and strips control characters to block CRLF injection."""
    cleaned = _CONTROL_CHARS_RE.sub("", str(value or ""))
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = cleaned.replace("\\", "\\\\")
    cleaned = cleaned.replace(";", "\\;")
    cleaned = cleaned.replace(",", "\\,")
    cleaned = cleaned.replace("\n", "\\n")
    return cleaned


def _fold_ics_line(line: str, max_octets: int = 75) -> str:
    """Folds a single RFC 5545 content line so no segment exceeds `max_octets` UTF-8 bytes."""
    if len(line.encode("utf-8")) <= max_octets:
        return line

    chunks: list[str] = []
    current: list[str] = []
    current_bytes = 0
    limit = max_octets

    for ch in line:
        ch_bytes = len(ch.encode("utf-8"))
        if current and current_bytes + ch_bytes > limit:
            chunks.append("".join(current))
            current = [ch]
            limit = max_octets - 1
            current_bytes = ch_bytes
        else:
            current.append(ch)
            current_bytes += ch_bytes

    if current:
        chunks.append("".join(current))
    return "\r\n ".join(chunks)


def _sanitize_uid_token(value: str) -> str:
    return _UID_SAFE_RE.sub("-", value.lower()).strip("-") or "slot"


def _resolve_calendar_co_driver(
    b_res: ScheduleResult,
    norm_drv: str,
    day_idx: int,
    *,
    mask_callout_names: bool,
    verified_driver_name: str | None,
) -> str | None:
    """Redacts another driver's called-out co-driver slot to '★ OPEN SEAT' for non-Managers."""
    co_driver = _get_co_driver_on_slot(
        b_res,
        norm_drv,
        day_idx,
        mask_callout_names=mask_callout_names,
        verified_driver_name=verified_driver_name,
    )
    if mask_callout_names and co_driver == "🚨 CALLED OUT":
        return "★ OPEN SEAT"
    return co_driver


def _generate_driver_ics_calendar(
    blocks_to_render: list[tuple[str, str, ScheduleResult, bool]],
    driver_name: str,
    *,
    mask_callout_names: bool = True,
    verified_driver_name: str | None = None,
) -> str:
    """
    Generates an RFC 5545 `.ics` iCalendar file containing all scheduled shifts for
    `driver_name` across the provided 2-week schedule blocks. Compatible with Google Calendar,
    Apple Calendar, and Microsoft Outlook.
    """
    norm_drv = normalize_driver_name(driver_name)
    dtstamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    raw_lines: list[str] = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Fleet Hub Driver Scheduling Engine//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:{_escape_ics_text(f'Fleet Hub Shifts - {norm_drv}')}",
        "X-WR-TIMEZONE:America/Los_Angeles",
        *_PACIFIC_VTIMEZONE_LINES,
    ]

    for _, _b_lbl, b_res, _ in blocks_to_render:
        for day_idx, wk_num, day_lbl, iso_dt in b_res.cycle_dates.day_labels:
            shf, veh = b_res.driver_lookup.get((norm_drv, day_idx), ("OFF", "—"))
            if not is_worked_driver_lookup_entry((shf, veh)):
                continue
            ymd = iso_dt.replace("-", "")
            base_shf, _seat_num = _parse_shift_and_seat(shf)
            start_hms, end_hms, human_hours = SHIFT_TIME_WINDOWS.get(
                base_shf, ("080000", "163000", "Scheduled Shift")
            )
            co_driver = _resolve_calendar_co_driver(
                b_res,
                norm_drv,
                day_idx,
                mask_callout_names=mask_callout_names,
                verified_driver_name=verified_driver_name,
            )
            veh_partner_label = (
                f"🚐 Van {veh} • Partner: {co_driver}" if co_driver else f"Van {veh}"
            )
            uid = (
                f"fleet-hub-{ymd}-{_sanitize_uid_token(norm_drv)}"
                f"-van{_sanitize_uid_token(str(veh))}@fleet-scheduler.example.com"
            )
            summary = (
                f"🚐 Van {veh} • Partner: {co_driver} • {shf} Shift ({norm_drv})"
                if co_driver
                else f"🚐 Van {veh} • {shf} Shift ({norm_drv})"
            )
            desc = (
                f"Fleet Hub Scheduled Shift\n"
                f"Driver: {norm_drv}\n"
                f"Shift Window: {shf} ({human_hours})\n"
                f"Assigned Vehicle: {veh_partner_label}\n"
                f"Cycle: {b_res.cycle_dates.window_summary} (Week {wk_num}, {day_lbl})"
            )
            raw_lines.extend(
                [
                    "BEGIN:VEVENT",
                    f"UID:{uid}",
                    f"DTSTAMP:{dtstamp}",
                    f"DTSTART;TZID=America/Los_Angeles:{ymd}T{start_hms}",
                    f"DTEND;TZID=America/Los_Angeles:{ymd}T{end_hms}",
                    f"SUMMARY:{_escape_ics_text(summary)}",
                    f"LOCATION:{_escape_ics_text(f'Fleet Hub — Van {veh}')}",
                    f"DESCRIPTION:{_escape_ics_text(desc)}",
                    "BEGIN:VALARM",
                    "TRIGGER:-PT60M",
                    "ACTION:DISPLAY",
                    "DESCRIPTION:Upcoming Fleet Hub Shift Reminder",
                    "END:VALARM",
                    "END:VEVENT",
                ]
            )

    raw_lines.append("END:VCALENDAR")
    folded_lines = [_fold_ics_line(line) for line in raw_lines]
    return "\r\n".join(folded_lines) + "\r\n"


def _build_google_calendar_event_Links(
    blocks_to_render: list[tuple[str, str, ScheduleResult, bool]],
    driver_name: str,
    *,
    mask_callout_names: bool = True,
    verified_driver_name: str | None = None,
) -> list[dict[str, str]]:
    """Builds 1-click Google Calendar template URLs for each scheduled shift."""
    norm_drv = normalize_driver_name(driver_name)
    links: list[dict[str, str]] = []
    for _, _, b_res, _ in blocks_to_render:
        for day_idx, wk_num, day_lbl, iso_dt in b_res.cycle_dates.day_labels:
            shf, veh = b_res.driver_lookup.get((norm_drv, day_idx), ("OFF", "—"))
            if not is_worked_driver_lookup_entry((shf, veh)):
                continue
            ymd = iso_dt.replace("-", "")
            base_shf, _seat_num = _parse_shift_and_seat(shf)
            start_hms, end_hms, human_hours = SHIFT_TIME_WINDOWS.get(
                base_shf, ("080000", "163000", "Scheduled Shift")
            )
            co_driver = _resolve_calendar_co_driver(
                b_res,
                norm_drv,
                day_idx,
                mask_callout_names=mask_callout_names,
                verified_driver_name=verified_driver_name,
            )
            veh_disp = f"{veh} • Partner: {co_driver}" if co_driver else str(veh)
            title = (
                f"🚐 Fleet Hub: {shf} Shift (Van {veh} • Partner: {co_driver})"
                if co_driver
                else f"🚐 Fleet Hub: {shf} Shift (Van {veh})"
            )
            details = f"Driver: {norm_drv} | Shift: {shf} ({human_hours}) | Assigned Vehicle: Van {veh_disp}"
            location = f"Fleet Hub — Van {veh}"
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
