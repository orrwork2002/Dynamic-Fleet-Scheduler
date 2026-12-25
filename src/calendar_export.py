from __future__ import annotations

import re
from dataclasses import dataclass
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
_FILENAME_SAFE_RE = re.compile(r"[^A-Za-z0-9_-]+")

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


@dataclass(frozen=True)
class _CalendarShiftEvent:
    iso_dt: str
    ymd: str
    start_hms: str
    end_hms: str
    human_hours: str
    shift: str
    base_shift: str
    vehicle: str
    co_driver: str | None
    week_num: int
    day_label: str
    block_index: int
    block_label: str
    cycle_window: str
    block_start_iso: str
    is_primary: bool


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


def _sanitize_filename_token(value: str, fallback: str = "Driver") -> str:
    cleaned = _CONTROL_CHARS_RE.sub("", str(value or ""))
    token = _FILENAME_SAFE_RE.sub("_", cleaned).strip("_")
    return token or fallback


def _canonical_driver_key(name: str) -> str:
    collapsed = " ".join(str(name or "").split())
    return normalize_driver_name(collapsed).casefold()


def _build_driver_fallback_index(
    b_res: ScheduleResult,
    target_key: str,
) -> dict[int, tuple[str, str, str]]:
    """Builds a day_idx -> (matched_driver_key, shift, vehicle) fallback map for a block."""
    fallback_by_day: dict[int, tuple[str, str, str]] = {}
    if not target_key:
        return fallback_by_day
    for (k_drv, k_day), (k_shf, k_veh) in b_res.driver_lookup.items():
        if _canonical_driver_key(k_drv) != target_key:
            continue
        existing_fb = fallback_by_day.get(k_day)
        if existing_fb is None or (
            not is_worked_driver_lookup_entry((existing_fb[1], existing_fb[2]))
            and is_worked_driver_lookup_entry((k_shf, k_veh))
        ):
            fallback_by_day[k_day] = (k_drv, k_shf, k_veh)
    return fallback_by_day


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


def _collect_driver_calendar_events(
    blocks_to_render: list[tuple[str, str, ScheduleResult, bool]],
    driver_name: str,
    *,
    mask_callout_names: bool = True,
    verified_driver_name: str | None = None,
    excluded_callout_dates: set[str] | None = None,
) -> list[_CalendarShiftEvent]:
    """
    Collects, deduplicates, and chronologically sorts all worked shifts for `driver_name`
    across one or more stacked schedule blocks.
    """
    norm_drv = normalize_driver_name(driver_name)
    target_key = _canonical_driver_key(driver_name)
    excluded_dates: set[str] = (
        {str(d).strip()[:10] for d in excluded_callout_dates if str(d).strip()}
        if excluded_callout_dates
        else set()
    )
    events_by_key: dict[tuple[str, str, str], _CalendarShiftEvent] = {}

    for b_idx, (_b_id, b_lbl, b_res, is_prim) in enumerate(blocks_to_render, start=1):
        block_start_iso = b_res.cycle_dates.week1_start.isoformat()
        cycle_window = b_res.cycle_dates.window_summary
        clean_block_label = str(b_lbl or "").strip() or cycle_window
        fallback_by_day = _build_driver_fallback_index(b_res, target_key)

        for day_idx, wk_num, day_lbl, iso_dt in b_res.cycle_dates.day_labels:
            if iso_dt[:10] in excluded_dates:
                continue
            exact = b_res.driver_lookup.get((norm_drv, day_idx))
            if exact is not None:
                matched_drv, shf, veh = norm_drv, exact[0], exact[1]
            else:
                fb = fallback_by_day.get(day_idx)
                if fb is None:
                    continue
                matched_drv, shf, veh = fb

            if not is_worked_driver_lookup_entry((shf, veh)):
                continue

            veh_str = str(veh).strip()
            ymd = iso_dt.replace("-", "")
            base_shf, _seat_num = _parse_shift_and_seat(shf)
            start_hms, end_hms, human_hours = SHIFT_TIME_WINDOWS.get(
                base_shf, ("080000", "163000", "Scheduled Shift")
            )
            co_driver = _resolve_calendar_co_driver(
                b_res,
                matched_drv,
                day_idx,
                mask_callout_names=mask_callout_names,
                verified_driver_name=verified_driver_name,
            )
            candidate = _CalendarShiftEvent(
                iso_dt=iso_dt,
                ymd=ymd,
                start_hms=start_hms,
                end_hms=end_hms,
                human_hours=human_hours,
                shift=shf,
                base_shift=base_shf,
                vehicle=veh_str,
                co_driver=co_driver,
                week_num=wk_num,
                day_label=day_lbl,
                block_index=b_idx,
                block_label=clean_block_label,
                cycle_window=cycle_window,
                block_start_iso=block_start_iso,
                is_primary=bool(is_prim),
            )
            dedup_key = (iso_dt, base_shf, veh_str)
            existing = events_by_key.get(dedup_key)
            if (
                existing is None
                or (candidate.is_primary and not existing.is_primary)
                or (
                    candidate.is_primary == existing.is_primary
                    and candidate.block_start_iso < existing.block_start_iso
                )
            ):
                events_by_key[dedup_key] = candidate

    return sorted(
        events_by_key.values(),
        key=lambda ev: (ev.iso_dt, ev.start_hms, ev.vehicle),
    )


def build_driver_ics_filename(
    blocks_to_render: list[tuple[str, str, ScheduleResult, bool]],
    driver_name: str,
) -> str:
    """
    Returns a safe `.ics` filename covering the single block's start date for 1 block
    or the full chronological span for multi-block stacked schedules.
    """
    safe_driver = _sanitize_filename_token(normalize_driver_name(driver_name))
    if not blocks_to_render:
        return f"Fleet_Hub_{safe_driver}_Shifts.ics"
    if len(blocks_to_render) == 1:
        start_iso = blocks_to_render[0][2].cycle_dates.week1_start.isoformat()
        return f"Fleet_Hub_{safe_driver}_Shifts_{start_iso}.ics"
    earliest_start = min(
        b_res.cycle_dates.week1_start for _, _, b_res, _ in blocks_to_render
    )
    latest_end = max(b_res.cycle_dates.week2_end for _, _, b_res, _ in blocks_to_render)
    if earliest_start == latest_end:
        return f"Fleet_Hub_{safe_driver}_Shifts_{earliest_start.isoformat()}.ics"
    return (
        f"Fleet_Hub_{safe_driver}_Shifts_"
        f"{earliest_start.isoformat()}_to_{latest_end.isoformat()}.ics"
    )


def _generate_driver_ics_calendar(
    blocks_to_render: list[tuple[str, str, ScheduleResult, bool]],
    driver_name: str,
    *,
    mask_callout_names: bool = True,
    verified_driver_name: str | None = None,
    excluded_callout_dates: set[str] | None = None,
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

    events = _collect_driver_calendar_events(
        blocks_to_render,
        driver_name,
        mask_callout_names=mask_callout_names,
        verified_driver_name=verified_driver_name,
        excluded_callout_dates=excluded_callout_dates,
    )
    for ev in events:
        veh_partner_label = (
            f"🚐 Van {ev.vehicle} • Partner: {ev.co_driver}"
            if ev.co_driver
            else f"Van {ev.vehicle}"
        )
        block_start_ymd = ev.block_start_iso.replace("-", "")
        uid = (
            f"fleet-hub-{ev.ymd}-{_sanitize_uid_token(ev.base_shift)}"
            f"-{_sanitize_uid_token(norm_drv)}"
            f"-van{_sanitize_uid_token(ev.vehicle)}"
            f"-b{_sanitize_uid_token(block_start_ymd)}@fleet-scheduler.example.com"
        )
        summary = (
            f"🚐 Van {ev.vehicle} • Partner: {ev.co_driver} • {ev.shift} Shift ({norm_drv})"
            if ev.co_driver
            else f"🚐 Van {ev.vehicle} • {ev.shift} Shift ({norm_drv})"
        )
        desc = (
            f"Fleet Hub Scheduled Shift\n"
            f"Driver: {norm_drv}\n"
            f"Shift Window: {ev.shift} ({ev.human_hours})\n"
            f"Assigned Vehicle: {veh_partner_label}\n"
            f"Cycle: {ev.cycle_window} (Week {ev.week_num}, {ev.day_label})"
        )
        raw_lines.extend(
            [
                "BEGIN:VEVENT",
                f"UID:{uid}",
                f"DTSTAMP:{dtstamp}",
                f"DTSTART;TZID=America/Los_Angeles:{ev.ymd}T{ev.start_hms}",
                f"DTEND;TZID=America/Los_Angeles:{ev.ymd}T{ev.end_hms}",
                f"SUMMARY:{_escape_ics_text(summary)}",
                f"LOCATION:{_escape_ics_text(f'Fleet Hub — Van {ev.vehicle}')}",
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
    excluded_callout_dates: set[str] | None = None,
) -> list[dict[str, str]]:
    """Builds 1-click Google Calendar template URLs for each scheduled shift."""
    norm_drv = normalize_driver_name(driver_name)
    is_multi_block = len(blocks_to_render) > 1
    events = _collect_driver_calendar_events(
        blocks_to_render,
        driver_name,
        mask_callout_names=mask_callout_names,
        verified_driver_name=verified_driver_name,
        excluded_callout_dates=excluded_callout_dates,
    )
    links: list[dict[str, str]] = []
    for ev in events:
        veh_disp = (
            f"{ev.vehicle} • Partner: {ev.co_driver}" if ev.co_driver else ev.vehicle
        )
        title = (
            f"🚐 Fleet Hub: {ev.shift} Shift (Van {ev.vehicle} • Partner: {ev.co_driver})"
            if ev.co_driver
            else f"🚐 Fleet Hub: {ev.shift} Shift (Van {ev.vehicle})"
        )
        details = (
            f"Driver: {norm_drv} | Shift: {ev.shift} ({ev.human_hours}) "
            f"| Assigned Vehicle: Van {veh_disp}"
        )
        location = f"Fleet Hub — Van {ev.vehicle}"
        gcal_url = (
            "https://calendar.google.com/calendar/render?action=TEMPLATE"
            f"&text={quote(title)}"
            f"&dates={ev.ymd}T{ev.start_hms}/{ev.ymd}T{ev.end_hms}"
            f"&details={quote(details)}"
            f"&location={quote(location)}"
            "&ctz=America/Los_Angeles"
        )
        day_label = (
            f"B{ev.block_index} • {ev.day_label} (W{ev.week_num})"
            if is_multi_block
            else f"{ev.day_label} (W{ev.week_num})"
        )
        links.append(
            {
                "date": ev.iso_dt,
                "day_label": day_label,
                "shift": ev.shift,
                "vehicle": veh_disp,
                "hours": ev.human_hours,
                "url": gcal_url,
                "block_label": ev.block_label,
                "cycle_window": ev.cycle_window,
                "is_primary": "true" if ev.is_primary else "false",
            }
        )
    return links
