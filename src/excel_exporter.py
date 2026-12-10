"""Multi-sheet OpenPyXL exporter generating the Control_Panel, B1-anchored Master Schedules, Copy_Paste_Schedule, and Individual Driver Tabs."""

import io
import re
from datetime import date
from pathlib import Path
from typing import Any

import openpyxl  # type: ignore[import-untyped]
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side  # type: ignore[import-untyped]
from openpyxl.utils import get_column_letter  # type: ignore[import-untyped]
from openpyxl.worksheet.worksheet import Worksheet  # type: ignore[import-untyped]

from src.auth import AuthContext, require_manager
from src.models import (
    OPEN_SHIFT_LABEL,
    SEAT_1_SUFFIX,
    SEAT_2_SUFFIX,
    DriverProfile,
    ScheduleResult,
    VehicleSpec,
    _extract_called_out_driver,
    _get_vehicle_crew_size,
    _is_called_out_cell,
    _is_open_or_unassigned_cell,
    is_worked_driver_lookup_entry,
    normalize_driver_name,
)
from src.serialization import _ensure_schedule_driver_profiles

_FORMULA_INJECTION_PREFIXES: tuple[str, ...] = ("=", "+", "-", "@", "\t", "\r")
_INVALID_SHEET_TITLE_RE = re.compile(r"[\[\]:*?/\\]+")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]+")
_ILLEGAL_XML_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]+")


def _sanitize_excel_text(value: Any) -> Any:
    """Strips illegal XML control chars and neutralizes formula injection (=, +, -, @, \\t, \\r)."""
    if not isinstance(value, str) or not value:
        return value
    cleaned = _ILLEGAL_XML_CHAR_RE.sub("", value)
    if not cleaned:
        return ""
    if cleaned[0] in _FORMULA_INJECTION_PREFIXES:
        return "'" + cleaned
    return cleaned


def _sanitize_worksheet_title(raw_title: str, existing_titles: set[str]) -> str:
    """Sanitizes an Excel worksheet title (<=31 chars, no forbidden/control chars, no edge apostrophes)."""
    no_ctrl = _CONTROL_CHAR_RE.sub("", str(raw_title or ""))
    cleaned = _INVALID_SHEET_TITLE_RE.sub("_", no_ctrl).strip().strip("'")
    # Re-strip after slicing to 31 chars so truncation cannot expose a trailing apostrophe/space.
    base = cleaned[:31].strip().strip("'")
    if not base:
        base = "Driver"
    candidate = base
    suffix_idx = 2
    while candidate.lower() in existing_titles:
        suffix = f"_{suffix_idx}"
        prefix = base[: 31 - len(suffix)].strip().strip("'") or "Driver"
        candidate = f"{prefix}{suffix}"
        suffix_idx += 1
    existing_titles.add(candidate.lower())
    return candidate

FONT_FAMILY = "Calibri"

TARGET_VEHICLE_ORDER: list[str] = ["101", "102", "107", "103", "104", "105", "106"]
COPY_PASTE_SHEET_TITLE: str = "Copy_Paste_Schedule"

# Fills
HEADER_BLUE_FILL = PatternFill(start_color="2F5597", end_color="2F5597", fill_type="solid")
SECTION_BANNER_FILL = PatternFill(start_color="1F4E79", end_color="1F4E79", fill_type="solid")
DAY_COL_FILL = PatternFill(start_color="D9E1F2", end_color="D9E1F2", fill_type="solid")
MORNING_FILL = PatternFill(start_color="FEF2CB", end_color="FEF2CB", fill_type="solid")
AFTERNOON_FILL = PatternFill(start_color="E2EFDA", end_color="E2EFDA", fill_type="solid")
OFF_ROW_FILL = PatternFill(start_color="F2F2F2", end_color="F2F2F2", fill_type="solid")
GROUNDED_FILL = PatternFill(start_color="EDEDED", end_color="EDEDED", fill_type="solid")
PRIORITY_MET_FILL = PatternFill(start_color="E2EFDA", end_color="E2EFDA", fill_type="solid")
BOOST_FILL = PatternFill(start_color="FFF2CC", end_color="FFF2CC", fill_type="solid")
TOTAL_ROW_FILL = PatternFill(start_color="D9E1F2", end_color="D9E1F2", fill_type="solid")

# Fonts
FONT_HEADER = Font(name=FONT_FAMILY, size=11, bold=True, color="FFFFFF")
FONT_TITLE = Font(name=FONT_FAMILY, size=14, bold=True, color="2F5597")
FONT_SUBTITLE = Font(name=FONT_FAMILY, size=11, bold=False, color="595959")
FONT_BANNER_12 = Font(name=FONT_FAMILY, size=12, bold=True, color="2F5597")
FONT_BANNER_11 = Font(name=FONT_FAMILY, size=11, bold=True, color="2F5597")
FONT_BOLD_BLACK = Font(name=FONT_FAMILY, size=11, bold=True, color="000000")
FONT_REGULAR_BLACK = Font(name=FONT_FAMILY, size=11, bold=False, color="000000")
FONT_OFF_GRAY = Font(name=FONT_FAMILY, size=11, bold=False, color="7F7F7F")
FONT_PRIORITY_MET = Font(name=FONT_FAMILY, size=11, bold=True, color="274E13")

THIN_SIDE = Side(style="thin", color="BFBFBF")
DOUBLE_BOTTOM = Side(style="double", color="1F4E79")
THIN_BORDER = Border(left=THIN_SIDE, right=THIN_SIDE, top=THIN_SIDE, bottom=THIN_SIDE)
TOTAL_BORDER = Border(left=THIN_SIDE, right=THIN_SIDE, top=THIN_SIDE, bottom=DOUBLE_BOTTOM)

ALIGN_CENTER = Alignment(horizontal="center", vertical="center")
ALIGN_LEFT = Alignment(horizontal="left", vertical="center")


def _get_ordered_fleet(result: ScheduleResult) -> list[VehicleSpec]:
    """
    Orders fleet vehicles according to `TARGET_VEHICLE_ORDER` (101, 102, 107, 103, 104, 105, 106).
    If legacy vehicle IDs exist in `result.fleet` that are not in `TARGET_VEHICLE_ORDER`,
    they are mapped positionally or appended so all 7 fleet slots are represented.
    """
    fleet_by_id: dict[str, VehicleSpec] = {str(v.vehicle_id).strip(): v for v in result.fleet}
    ordered: list[VehicleSpec] = []
    used_ids: set[str] = set()

    for target_vid in TARGET_VEHICLE_ORDER:
        if target_vid in fleet_by_id:
            ordered.append(fleet_by_id[target_vid])
            used_ids.add(target_vid)

    remaining = [v for v in result.fleet if str(v.vehicle_id).strip() not in used_ids]
    if not ordered and len(result.fleet) == len(TARGET_VEHICLE_ORDER):
        return list(result.fleet)

    return ordered + remaining


def _get_ambiguous_first_names(drivers: list[DriverProfile]) -> set[str]:
    """Returns lowercase first names shared by more than one active driver profile (e.g., 'james')."""
    counts: dict[str, int] = {}
    for d in drivers:
        parts = d.name.strip().split()
        if parts:
            first = parts[0].lower()
            counts[first] = counts.get(first, 0) + 1
    return {first for first, cnt in counts.items() if cnt > 1}


def _format_driver_cell_for_export(
    raw_occ: str | None,
    ambiguous_first_names: set[str],
    preserve_grounded_and_callouts: bool,
) -> str | None:
    """
    Formats a schedule slot occupant string for export:
    - Unfilled / Open slots -> `None` (renders as a truly empty Excel cell).
    - Grounded slots -> `'GROUNDED'` when `preserve_grounded_and_callouts=True`, else `None`.
    - Called-out slots -> `'CALLED OUT: <Name>'` when `preserve_grounded_and_callouts=True`, else `None`.
    - Assigned driver -> First name only (keeping disambiguating initial on importable tabs if needed).
    """
    if raw_occ is None:
        return None
    txt = str(raw_occ).strip()
    if not txt or _is_open_or_unassigned_cell(txt):
        return None

    if txt.upper() == "GROUNDED" or "GROUNDED" in txt.upper():
        return "GROUNDED" if preserve_grounded_and_callouts else None

    if _is_called_out_cell(txt):
        if not preserve_grounded_and_callouts:
            return None
        co_drv = _extract_called_out_driver(txt)
        return str(_sanitize_excel_text(f"CALLED OUT: {co_drv}")) if co_drv else None

    # Strip any seat suffixes before extracting driver name
    cleaned = (
        txt.replace(SEAT_1_SUFFIX, "")
        .replace(SEAT_2_SUFFIX, "")
        .replace("(Seat 1)", "")
        .replace("(Seat 2)", "")
        .strip()
    )
    norm_name = normalize_driver_name(cleaned)
    parts = norm_name.split()
    if not parts:
        return None

    first_name = parts[0]
    if preserve_grounded_and_callouts and first_name.lower() in ambiguous_first_names and len(parts) > 1:
        return str(_sanitize_excel_text(f"{first_name} {parts[1]}"))
    return str(_sanitize_excel_text(first_name))


def _format_short_date_label(iso_date_str: str) -> str:
    """Formats an ISO date string (`'2026-11-10'`) into `'10-Nov'`."""
    dt_obj = date.fromisoformat(iso_date_str)
    return f"{dt_obj.day}-{dt_obj.strftime('%b')}"


def _build_control_panel_sheet(wb: openpyxl.Workbook, result: ScheduleResult) -> None:
    """Builds Sheet 1: `Control_Panel` with Fleet, Parameters, Cycle Dates, and Priority Shift Allocator."""
    ws = wb.active
    ws.title = "Control_Panel"
    ws.views.sheetView[0].showGridLines = True

    ws.cell(row=1, column=1, value="Availability-Prioritized Driver Scheduling Engine").font = FONT_TITLE
    ws.cell(
        row=2,
        column=1,
        value="Base Fleet Control, Availability Tiering, Historical Priority Boosts, and Roster Equity Master",
    ).font = FONT_SUBTITLE

    ws.row_dimensions[4].height = 24.0
    ws.cell(row=4, column=1, value="1. Active Fleet & Shift Capacity Engine").font = FONT_BANNER_11
    ws.cell(row=4, column=7, value="2. System Constraint Parameters").font = FONT_BANNER_11
    ws.cell(row=4, column=10, value="3. Modular Cycle Date Engine").font = FONT_BANNER_11

    ws.row_dimensions[5].height = 22.0
    s1_cols = ["Vehicle ID", "Status", "Shifts/Day", "Shifts/Week", "2-Week Shift Demand"]
    for idx, text in enumerate(s1_cols, start=1):
        c = ws.cell(row=5, column=idx, value=text)
        c.font = FONT_HEADER
        c.fill = SECTION_BANNER_FILL
        c.alignment = ALIGN_CENTER
        c.border = THIN_BORDER

    s2_cols = ["Parameter Identifier", "Value", "Unit / Operational Policy"]
    for idx, text in enumerate(s2_cols, start=7):
        c = ws.cell(row=5, column=idx, value=text)
        c.font = FONT_HEADER
        c.fill = SECTION_BANNER_FILL
        c.alignment = ALIGN_CENTER
        c.border = THIN_BORDER

    s3_cols = ["Cycle Parameter", "Modular Date", "Active Cycle Window"]
    for idx, text in enumerate(s3_cols, start=10):
        c = ws.cell(row=5, column=idx, value=text)
        c.font = FONT_HEADER
        c.fill = SECTION_BANNER_FILL
        c.alignment = ALIGN_CENTER
        c.border = THIN_BORDER

    ordered_fleet = _get_ordered_fleet(result)
    cycle_len = result.cycle_dates.cycle_length_days
    fleet_start_row = 6
    for offset, v_spec in enumerate(ordered_fleet, start=fleet_start_row):
        ws.row_dimensions[offset].height = 20.0
        crew_sz = _get_vehicle_crew_size(v_spec, result=result)
        vid_display: Any = (
            int(v_spec.vehicle_id)
            if v_spec.vehicle_id.isdigit()
            else _sanitize_excel_text(v_spec.vehicle_id)
        )
        row_vals: list[Any] = [
            vid_display,
            _sanitize_excel_text(v_spec.status),
            v_spec.shifts_per_day,
            (v_spec.shifts_per_week * crew_sz)
            if v_spec.grounded_from_day_idx is not None
            else f'=IF(B{offset}="Active", C{offset}*7*{crew_sz}, 0)',
            v_spec.two_week_shift_demand
            if v_spec.grounded_from_day_idx is not None
            else f'=IF(B{offset}="Active", C{offset}*{cycle_len}*{crew_sz}, 0)',
        ]
        is_grounded = not v_spec.is_active and v_spec.grounded_from_day_idx is None
        for c_idx, val in enumerate(row_vals, start=1):
            c = ws.cell(row=offset, column=c_idx, value=val)
            c.font = (
                FONT_OFF_GRAY
                if is_grounded
                else (FONT_BOLD_BLACK if c_idx == 1 else FONT_REGULAR_BLACK)
            )
            c.fill = GROUNDED_FILL if is_grounded else PatternFill(fill_type=None)
            c.alignment = ALIGN_CENTER
            c.border = THIN_BORDER

    fleet_end_row = max(fleet_start_row, fleet_start_row + len(ordered_fleet) - 1)
    fleet_total_row = fleet_end_row + 1
    ws.row_dimensions[fleet_total_row].height = 22.0
    ws.cell(row=fleet_total_row, column=1, value="Total Required Shifts").font = FONT_BOLD_BLACK
    if ordered_fleet:
        ws.cell(row=fleet_total_row, column=4, value=f"=SUM(D{fleet_start_row}:D{fleet_end_row})").font = FONT_BOLD_BLACK
        ws.cell(row=fleet_total_row, column=5, value=f"=SUM(E{fleet_start_row}:E{fleet_end_row})").font = FONT_BOLD_BLACK
    else:
        ws.cell(row=fleet_total_row, column=4, value=0).font = FONT_BOLD_BLACK
        ws.cell(row=fleet_total_row, column=5, value=0).font = FONT_BOLD_BLACK
    for c_idx in range(1, 6):
        cell = ws.cell(row=fleet_total_row, column=c_idx)
        cell.fill = TOTAL_ROW_FILL
        cell.border = TOTAL_BORDER
        cell.alignment = ALIGN_LEFT if c_idx == 1 else ALIGN_CENTER

    sp = result.system_params
    s2_rows: list[tuple[str, Any, str]] = [
        ("Max Shifts per Driver / Day", sp.max_shifts_per_driver_day, "Strict Limit (No Double-Booking)"),
        ("High Availability Threshold", f"≥ {sp.high_availability_threshold_days} Days", "Priority Tier for 10 Shifts / 2 Weeks"),
        ("Target Band (Availability-Tiered)", f"{sp.target_band_min} - {sp.target_band_max}", f"Compressed Spread (Min {sp.target_band_min}, Max {sp.target_band_max} per 2-Wk Cycle)"),
        ("Fair Share Target (Average)", sp.fair_share_target_avg, "Shifts / 2-Week Cycle"),
        ("Total Driver Headcount", sp.total_driver_headcount, "Active Roster"),
        ("Morning Drivers Headcount", sp.morning_drivers_headcount, "Dedicated AM Shift Drivers"),
        ("Afternoon Drivers Headcount", sp.afternoon_drivers_headcount, "Dedicated PM Shift Drivers"),
    ]
    for offset, (p_id, p_val, p_unit) in enumerate(s2_rows, start=6):
        for c_idx, val in enumerate([p_id, p_val, p_unit], start=7):
            c = ws.cell(row=offset, column=c_idx, value=val)
            c.font = FONT_BOLD_BLACK if c_idx == 8 else FONT_REGULAR_BLACK
            c.alignment = ALIGN_CENTER if c_idx == 8 else ALIGN_LEFT
            c.border = THIN_BORDER

    cd = result.cycle_dates
    w1_s = cd.week1_start.strftime("%m/%d/%y")
    w1_e = cd.week1_end.strftime("%m/%d/%y")
    w2_s = cd.week2_start.strftime("%m/%d/%y")
    w2_e = cd.week2_end.strftime("%m/%d/%y")
    freeze_idx = result.config.freeze_before_day_idx
    freeze_lbl = (
        "None (Full 2-Week Solve)"
        if freeze_idx <= 0
        else f"Days 0–{freeze_idx - 1} Locked (Changes from Day {freeze_idx})"
    )
    s3_rows = [
        (f"Week 1 Start ({cd.week1_start.strftime('%a')})", cd.week1_start.isoformat(), f"{w1_s} - {w1_e}"),
        (f"Week 1 End ({cd.week1_end.strftime('%a')})", cd.week1_end.isoformat(), "Week 1 Active Window (7 Days)"),
        (f"Week 2 Start ({cd.week2_start.strftime('%a')})", cd.week2_start.isoformat(), f"{w2_s} - {w2_e}"),
        (f"Week 2 End ({cd.week2_end.strftime('%a')})", cd.week2_end.isoformat(), "Week 2 Active Window (7 Days)"),
        ("Cycle Length", f"{cd.cycle_length_days} Days", f"{w1_s} - {w2_e} ({cd.cycle_length_days}-Day Master Cycle)"),
        ("Mid-Cycle Lock Window", f"Day {freeze_idx}", freeze_lbl),
    ]
    for offset, (c_param, c_date, c_win) in enumerate(s3_rows, start=6):
        for c_idx, val in enumerate([c_param, c_date, c_win], start=10):
            c = ws.cell(row=offset, column=c_idx, value=val)
            c.font = FONT_BOLD_BLACK if c_idx == 11 else FONT_REGULAR_BLACK
            c.alignment = ALIGN_CENTER if c_idx == 11 else ALIGN_LEFT
            c.border = THIN_BORDER

    section4_banner_row = max(fleet_total_row, 13) + 2
    driver_header_row = section4_banner_row + 1
    driver_start_row = driver_header_row + 1

    ws.row_dimensions[section4_banner_row].height = 24.0
    ws.cell(row=section4_banner_row, column=1, value="4. Driver Roster & Priority Shift Allocator").font = FONT_BANNER_11

    s4_cols = [
        "Driver Name",
        "Shift Type",
        "Status",
        "Avail Days/Wk",
        "Min Wkly",
        "Max Wkly",
        "2-Wk Target",
        f"W1 ({w1_s}-{w1_e})",
        f"W2 ({w2_s}-{w2_e})",
        "Total Actual",
        "Variance",
        "Priority Allocation Status",
        "Prior Cycle Shifts",
        "Last 30-Day Shifts",
        "Next-Cycle Priority Boost",
        "Available Weekdays & Custom Rules",
    ]
    ws.row_dimensions[driver_header_row].height = 24.0
    for c_idx, text in enumerate(s4_cols, start=1):
        c = ws.cell(row=driver_header_row, column=c_idx, value=text)
        c.font = FONT_HEADER
        c.fill = SECTION_BANNER_FILL
        c.alignment = ALIGN_CENTER
        c.border = THIN_BORDER

    effective_drivers = _ensure_schedule_driver_profiles(
        result.driver_profiles, result.grid_lookup
    )
    am_drivers = [d for d in effective_drivers if d.shift_type == "Morning"]
    pm_drivers = [d for d in effective_drivers if d.shift_type == "Afternoon"]
    ordered_drivers: list[DriverProfile] = am_drivers + pm_drivers

    w1_days = range(min(7, cycle_len))
    w2_days = range(7, cycle_len)

    for idx, prof in enumerate(ordered_drivers, start=driver_start_row):
        ws.row_dimensions[idx].height = 20.0
        w1_actual = sum(
            1
            for t in w1_days
            if is_worked_driver_lookup_entry(result.driver_lookup.get((prof.name, t), ("OFF", "—")))
        )
        w2_actual = sum(
            1
            for t in w2_days
            if is_worked_driver_lookup_entry(result.driver_lookup.get((prof.name, t), ("OFF", "—")))
        )

        rules_summary = [f"Days: {prof.available_weekdays_label}"]
        if prof.require_consecutive_days:
            rules_summary.append("Consecutive (No Gaps)")
        if prof.min_weekend_days_off > 0:
            rules_summary.append(f"Min {prof.min_weekend_days_off} Wknd Day(s) Off")
        if prof.custom_notes:
            rules_summary.append(prof.custom_notes)

        row_vals = [
            _sanitize_excel_text(prof.name),
            _sanitize_excel_text(prof.shift_type),
            _sanitize_excel_text(prof.status),
            len(prof.available_weekdays),
            prof.min_wkly,
            prof.max_wkly,
            prof.target_2wk,
            w1_actual,
            w2_actual,
            f"=H{idx}+I{idx}",
            f"=J{idx}-G{idx}",
            f'=IF(K{idx}=0, "Priority Met", "Variance Alert")',
            prof.previous_cycle_shifts,
            prof.last_30_days_shifts,
            "BOOSTED (High Priority)" if prof.priority_boost else "Standard",
            _sanitize_excel_text(" | ".join(rules_summary)),
        ]
        shift_fill = MORNING_FILL if prof.shift_type == "Morning" else AFTERNOON_FILL

        for c_idx, val in enumerate(row_vals, start=1):
            c = ws.cell(row=idx, column=c_idx, value=val)
            c.border = THIN_BORDER
            c.alignment = ALIGN_LEFT if c_idx in (1, 16) else ALIGN_CENTER
            if c_idx == 1:
                c.font = FONT_BOLD_BLACK
            elif c_idx == 2:
                c.font = FONT_REGULAR_BLACK
                c.fill = shift_fill
            elif c_idx == 12:
                c.font = FONT_PRIORITY_MET
                c.fill = PRIORITY_MET_FILL
            elif c_idx == 15 and prof.priority_boost:
                c.font = FONT_BOLD_BLACK
                c.fill = BOOST_FILL
            elif c_idx in (7, 10):
                c.font = FONT_BOLD_BLACK
            else:
                c.font = FONT_REGULAR_BLACK

    total_row = driver_start_row + len(ordered_drivers)
    ws.row_dimensions[total_row].height = 22.0
    ws.cell(row=total_row, column=1, value="Total Scheduled Shifts").font = FONT_BOLD_BLACK
    if ordered_drivers:
        last_drv_row = total_row - 1
        ws.cell(row=total_row, column=7, value=f"=SUM(G{driver_start_row}:G{last_drv_row})").font = FONT_BOLD_BLACK
        ws.cell(row=total_row, column=8, value=f"=SUM(H{driver_start_row}:H{last_drv_row})").font = FONT_BOLD_BLACK
        ws.cell(row=total_row, column=9, value=f"=SUM(I{driver_start_row}:I{last_drv_row})").font = FONT_BOLD_BLACK
        ws.cell(row=total_row, column=10, value=f"=SUM(J{driver_start_row}:J{last_drv_row})").font = FONT_BOLD_BLACK
        ws.cell(row=total_row, column=11, value=f"=SUM(K{driver_start_row}:K{last_drv_row})").font = FONT_BOLD_BLACK
    else:
        for col_idx in (7, 8, 9, 10, 11):
            ws.cell(row=total_row, column=col_idx, value=0).font = FONT_BOLD_BLACK

    for c_idx in range(1, 17):
        c = ws.cell(row=total_row, column=c_idx)
        c.fill = TOTAL_ROW_FILL
        c.border = TOTAL_BORDER
        c.alignment = ALIGN_LEFT if c_idx == 1 else ALIGN_CENTER

    col_widths = {
        "A": 24.0, "B": 14.0, "C": 14.0, "D": 16.0, "E": 22.0, "F": 12.0,
        "G": 30.0, "H": 18.0, "I": 38.0, "J": 22.0, "K": 16.0, "L": 34.0,
        "M": 18.0, "N": 18.0, "O": 24.0, "P": 48.0,
    }
    for col_letter, width in col_widths.items():
        ws.column_dimensions[col_letter].width = width


def _write_master_week_block(
    ws: Worksheet,
    result: ScheduleResult,
    day_indices: list[int],
    start_row: int = 1,
    preserve_grounded_and_callouts: bool = True,
    apply_styling: bool = True,
) -> int:
    """
    Writes an unmerged schedule grid anchored at `B{start_row}`:
    - Cell `B{start_row}`: `'Date'` (or blank on pure copy-paste tab if desired; `'Date'` anchors B1).
    - Row `start_row`, Columns `C` onward: Vehicle IDs in `101, 102, 107, 103, 104, 105, 106` order.
      - Solo vehicle (`Crew Size = 1`): 2 columns (Morning, Afternoon).
      - 2-Person crew vehicle (`Crew Size = 2`): 4 columns (Morning Seat 1, Morning Seat 2, Afternoon Seat 1, Afternoon Seat 2).
    - Rows `start_row + 1` onward, Column `B`: Dates formatted as `'10-Nov'`, `'11-Nov'`.
    - Zero merged cells across the entire sheet.
    """
    ordered_fleet = _get_ordered_fleet(result)
    dynamic_labels = result.cycle_dates.day_labels
    effective_drivers = _ensure_schedule_driver_profiles(
        result.driver_profiles, result.grid_lookup
    )
    ambiguous_first_names = _get_ambiguous_first_names(effective_drivers)

    # Build column specification list starting at Column C (col_idx = 3)
    # Each entry is (col_idx, v_spec, shift_key, base_shift)
    col_specs: list[tuple[int, VehicleSpec, str, str]] = []
    curr_col = 3
    for v_spec in ordered_fleet:
        crew_size = _get_vehicle_crew_size(v_spec, result=result)
        if crew_size >= 2:
            shift_keys = [
                ("Morning", "Morning"),
                (f"Morning{SEAT_2_SUFFIX}", "Morning"),
                ("Afternoon", "Afternoon"),
                (f"Afternoon{SEAT_2_SUFFIX}", "Afternoon"),
            ]
        else:
            shift_keys = [
                ("Morning", "Morning"),
                ("Afternoon", "Afternoon"),
            ]
        for shf_key, base_shf in shift_keys:
            col_specs.append((curr_col, v_spec, shf_key, base_shf))
            curr_col += 1

    # Row 1: Header row starting at B1 (Date anchor) and C1.. (Vehicle IDs)
    ws.row_dimensions[start_row].height = 22.0
    b1_cell = ws.cell(row=start_row, column=2, value="Date")
    if apply_styling:
        b1_cell.font = FONT_HEADER
        b1_cell.fill = HEADER_BLUE_FILL
        b1_cell.alignment = ALIGN_CENTER
        b1_cell.border = THIN_BORDER

    for col_idx, v_spec, _, _ in col_specs:
        vid_val: int | str = (
            int(v_spec.vehicle_id)
            if str(v_spec.vehicle_id).isdigit()
            else str(_sanitize_excel_text(v_spec.vehicle_id))
        )
        hdr_cell = ws.cell(row=start_row, column=col_idx, value=vid_val)
        if apply_styling:
            hdr_cell.font = FONT_HEADER
            hdr_cell.fill = HEADER_BLUE_FILL
            hdr_cell.alignment = ALIGN_CENTER
            hdr_cell.border = THIN_BORDER

    # Rows 2+: Date rows in Column B (B2 downward) and shift assignments in Columns C+
    curr_row = start_row + 1
    for day_idx in day_indices:
        _, _, _, iso_date = dynamic_labels[day_idx]
        short_date_str = _format_short_date_label(iso_date)

        ws.row_dimensions[curr_row].height = 20.0
        date_cell = ws.cell(row=curr_row, column=2, value=short_date_str)
        if apply_styling:
            date_cell.font = FONT_BOLD_BLACK
            date_cell.fill = DAY_COL_FILL
            date_cell.alignment = ALIGN_CENTER
            date_cell.border = THIN_BORDER

        for col_idx, v_spec, shf_key, base_shf in col_specs:
            v_id = v_spec.vehicle_id
            raw_occ = result.grid_lookup.get((day_idx, v_id, shf_key))
            if raw_occ is None and shf_key.endswith(SEAT_2_SUFFIX):
                # Inherit GROUNDED from Seat 1 if vehicle is grounded on this day
                base_occ = result.grid_lookup.get((day_idx, v_id, base_shf), OPEN_SHIFT_LABEL)
                raw_occ = "GROUNDED" if base_occ == "GROUNDED" else OPEN_SHIFT_LABEL

            is_slot_grounded = (raw_occ == "GROUNDED") or (
                not v_spec.is_active_on_day(day_idx) and _is_open_or_unassigned_cell(raw_occ)
            )
            effective_occ = "GROUNDED" if is_slot_grounded else raw_occ

            formatted_val = _format_driver_cell_for_export(
                effective_occ,
                ambiguous_first_names=ambiguous_first_names,
                preserve_grounded_and_callouts=preserve_grounded_and_callouts,
            )

            data_cell = ws.cell(row=curr_row, column=col_idx, value=formatted_val)
            if apply_styling:
                data_cell.alignment = ALIGN_CENTER
                data_cell.border = THIN_BORDER
                if formatted_val == "GROUNDED":
                    data_cell.font = FONT_OFF_GRAY
                    data_cell.fill = GROUNDED_FILL
                else:
                    data_cell.font = FONT_REGULAR_BLACK
                    data_cell.fill = MORNING_FILL if base_shf == "Morning" else AFTERNOON_FILL

        curr_row += 1

    ws.column_dimensions["A"].width = 4.0
    ws.column_dimensions["B"].width = 12.0
    for col_idx, _, _, _ in col_specs:
        ws.column_dimensions[get_column_letter(col_idx)].width = 14.0

    return curr_row


def _build_two_week_master_sheet(wb: openpyxl.Workbook, result: ScheduleResult) -> None:
    """Builds Sheet 2: `2-Week Master Schedule` as a contiguous 14-day B1-anchored table (zero merged cells)."""
    ws = wb.create_sheet(title="2-Week Master Schedule")
    ws.views.sheetView[0].showGridLines = True
    all_days = list(range(result.cycle_dates.cycle_length_days))
    _write_master_week_block(
        ws,
        result,
        day_indices=all_days,
        start_row=1,
        preserve_grounded_and_callouts=True,
        apply_styling=True,
    )


def _build_copy_paste_schedule_sheet(wb: openpyxl.Workbook, result: ScheduleResult) -> None:
    """
    Builds `Copy_Paste_Schedule` anchored at B1 with zero grounded tokens, zero merged cells,
    and zero conditional styling decoration for direct 1:1 clipboard range pasting.
    Ignored by the Excel importer.
    """
    ws = wb.create_sheet(title=COPY_PASTE_SHEET_TITLE)
    ws.views.sheetView[0].showGridLines = True
    all_days = list(range(result.cycle_dates.cycle_length_days))
    _write_master_week_block(
        ws,
        result,
        day_indices=all_days,
        start_row=1,
        preserve_grounded_and_callouts=False,
        apply_styling=False,
    )


def _build_single_week_master_sheet(
    wb: openpyxl.Workbook, result: ScheduleResult, title: str, day_indices: list[int]
) -> None:
    """Builds `Week 1 Master` or `Week 2 Master` sheet using the B1-anchored unmerged layout."""
    ws = wb.create_sheet(title=title)
    ws.views.sheetView[0].showGridLines = True
    _write_master_week_block(
        ws,
        result,
        day_indices=day_indices,
        start_row=1,
        preserve_grounded_and_callouts=True,
        apply_styling=True,
    )


def _write_driver_day_row(
    ws: Worksheet,
    prof: DriverProfile,
    result: ScheduleResult,
    dynamic_labels: list[tuple[int, int, str, str]],
    row_num: int,
    day_idx: int,
) -> None:
    """Writes a single day row on an individual driver worksheet without loop-variable closures."""
    ws.row_dimensions[row_num].height = 20.0
    _, week_num, day_label, iso_date = dynamic_labels[day_idx]
    shift_win, assigned_veh = result.driver_lookup.get((prof.name, day_idx), ("OFF", "—"))
    is_worked = is_worked_driver_lookup_entry((shift_win, assigned_veh))
    is_called_out = "CALLED OUT" in str(shift_win).upper()
    cal_weekday = (date.fromisoformat(iso_date).weekday() + 1) % 7
    weekday_avail = cal_weekday in prof.available_weekdays and (
        day_idx not in prof.unavailable_days
    )
    if is_worked:
        status_str = "Scheduled"
    elif is_called_out:
        status_str = "Called Out"
    else:
        status_str = "Day Off" if weekday_avail else "Unavailable (Off)"

    row_vals = [
        f"Week {week_num}",
        day_label,
        iso_date,
        _sanitize_excel_text(shift_win),
        _sanitize_excel_text(assigned_veh),
        status_str,
    ]
    row_fill = (
        (MORNING_FILL if "Morning" in shift_win else AFTERNOON_FILL)
        if is_worked
        else OFF_ROW_FILL
    )
    row_font = FONT_BOLD_BLACK if is_worked else FONT_OFF_GRAY

    for col_idx, val in enumerate(row_vals, start=1):
        c = ws.cell(row=row_num, column=col_idx, value=val)
        c.fill = row_fill
        c.font = row_font
        c.alignment = ALIGN_CENTER
        c.border = THIN_BORDER


def _build_individual_driver_sheets(wb: openpyxl.Workbook, result: ScheduleResult) -> None:
    """Builds individual driver tabs (including preserved former drivers) with sanitized titles."""
    effective_drivers = _ensure_schedule_driver_profiles(
        result.driver_profiles, result.grid_lookup
    )
    sorted_drivers = sorted(effective_drivers, key=lambda d: d.name)
    dynamic_labels = result.cycle_dates.day_labels
    cycle_len = result.cycle_dates.cycle_length_days
    existing_titles: set[str] = {name.lower() for name in wb.sheetnames}

    for prof in sorted_drivers:
        safe_title = _sanitize_worksheet_title(prof.name, existing_titles)
        ws = wb.create_sheet(title=safe_title)
        ws.views.sheetView[0].showGridLines = True

        ws.cell(
            row=1, column=1, value=_sanitize_excel_text(f"Individual Schedule: {prof.name}")
        ).font = FONT_TITLE
        rules_tags = []
        if prof.require_consecutive_days:
            rules_tags.append("Consecutive Days (No Gaps)")
        if prof.min_weekend_days_off > 0:
            rules_tags.append(f"Min {prof.min_weekend_days_off} Wknd Off")
        if prof.priority_boost:
            rules_tags.append("Priority Boosted")
        rules_str = " | ".join(rules_tags) if rules_tags else "Standard Rotation"

        ws.cell(
            row=2,
            column=1,
            value=_sanitize_excel_text(
                f"Period: {result.cycle_dates.window_summary} | Shift: {prof.shift_type} | "
                f"Avail Days ({len(prof.available_weekdays)}): {prof.available_weekdays_label} | "
                f"Target: {prof.target_2wk} (W1:{prof.target_w1}, W2:{prof.target_w2}) | "
                f"30-Day Shifts: {prof.last_30_days_shifts} | {rules_str}"
            ),
        ).font = FONT_SUBTITLE

        headers = [
            "Week",
            "Date",
            "Calendar Date",
            "Shift Window",
            "Assigned Vehicle",
            "Status",
        ]
        ws.row_dimensions[4].height = 24.0
        for col_idx, h_text in enumerate(headers, start=1):
            c = ws.cell(row=4, column=col_idx, value=h_text)
            c.font = FONT_HEADER
            c.fill = HEADER_BLUE_FILL
            c.alignment = ALIGN_CENTER
            c.border = THIN_BORDER

        w1_count = min(7, cycle_len)
        for offset, day_idx in enumerate(range(w1_count), start=5):
            _write_driver_day_row(ws, prof, result, dynamic_labels, offset, day_idx)

        if cycle_len > 7:
            div_row = 5 + w1_count
            ws.merge_cells(f"A{div_row}:F{div_row}")
            ws.row_dimensions[div_row].height = 22.0
            div_cell = ws.cell(
                row=div_row, column=1, value="--- WEEK 2 SCHEDULE (BALANCED ROTATION) ---"
            )
            div_cell.font = FONT_BANNER_11
            div_cell.alignment = ALIGN_CENTER

            for offset, day_idx in enumerate(range(7, cycle_len), start=div_row + 1):
                _write_driver_day_row(ws, prof, result, dynamic_labels, offset, day_idx)

        col_widths = {"A": 12.0, "B": 14.0, "C": 16.0, "D": 16.0, "E": 18.0, "F": 18.0}
        for col_letter, width in col_widths.items():
            ws.column_dimensions[col_letter].width = width


def export_schedule_to_excel(
    result: ScheduleResult,
    output_path: str | Path | None = None,
    *,
    auth_context: AuthContext | None = None,
) -> bytes:
    """Generates the multi-sheet Excel workbook including `Copy_Paste_Schedule` (Manager-only)."""
    require_manager(auth_context)
    wb = openpyxl.Workbook()

    cycle_len = result.cycle_dates.cycle_length_days
    w1_days = list(range(min(7, cycle_len)))
    w2_days = list(range(7, cycle_len))

    _build_control_panel_sheet(wb, result)
    _build_two_week_master_sheet(wb, result)
    _build_copy_paste_schedule_sheet(wb, result)
    _build_single_week_master_sheet(wb, result, "Week 1 Master", w1_days)
    if w2_days:
        _build_single_week_master_sheet(wb, result, "Week 2 Master", w2_days)
    _build_individual_driver_sheets(wb, result)

    buffer = io.BytesIO()
    wb.save(buffer)
    excel_bytes = buffer.getvalue()

    if output_path is not None:
        out_file = Path(output_path)
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_bytes(excel_bytes)

    return excel_bytes


def _export_schedule_to_excel_crew_aware(
    res: ScheduleResult,
    *,
    auth_context: AuthContext | None = None,
) -> bytes:
    """
    Exports `ScheduleResult` using the B1-anchored 2-column (solo) and 4-column (`Crew Size = 2`)
    vehicle layout across both `2-Week Master Schedule` and `Copy_Paste_Schedule` (Manager-only).
    """
    return export_schedule_to_excel(res, auth_context=auth_context)
