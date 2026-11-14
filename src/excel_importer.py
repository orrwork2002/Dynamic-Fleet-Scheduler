"""Importers for `Seattle Hub Driver Schedule(Control_Panel).csv` and multi-sheet `.xlsx` workbooks."""

import csv
from datetime import date, datetime, timedelta
import io
from pathlib import Path
import re
from typing import Dict, List, Optional, Tuple, Union
import openpyxl

from src.default_data import get_default_drivers, get_default_fleet
from src.models import (
    AssignmentRecord,
    CycleDateConfig,
    DriverProfile,
    SEAT_1_SUFFIX,
    SEAT_2_SUFFIX,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
    _extract_called_out_driver,
    _format_called_out_cell,
    _is_called_out_cell,
    _set_vehicle_crew_size_attr,
    is_open_shift_entity,
    normalize_driver_name,
)

TARGET_VEHICLE_ORDER: List[str] = ["730", "731", "766", "745", "753", "758", "763"]
IGNORED_IMPORT_SHEETS = {"Copy_Paste_Schedule", "Control_Panel"}

UNASSIGNED_TOKENS = {
    "",
    "—",
    "-",
    "none",
    "off",
    "unassigned",
    "unassigned (click solve)",
    "open",
    "open (unfilled)",
    "★ open seat",
    "★ open shift",
}


def import_control_panel_csv(
    csv_source: Union[str, Path, bytes, io.StringIO]
) -> Tuple[List[VehicleSpec], List[DriverProfile]]:
    """
    Parses `Seattle Hub Driver Schedule(Control_Panel).csv` (semicolon-delimited)
    into a 7-vehicle `List[VehicleSpec]` and 18-driver `List[DriverProfile]`.
    """
    if isinstance(csv_source, bytes):
        text = csv_source.decode("utf-8-sig")
    elif isinstance(csv_source, (str, Path)) and Path(csv_source).exists():
        text = Path(csv_source).read_text(encoding="utf-8-sig")
    elif isinstance(csv_source, io.StringIO):
        text = csv_source.getvalue()
    else:
        text = str(csv_source)

    reader = list(csv.reader(io.StringIO(text), delimiter=";"))
    default_driver_map = {d.name: d for d in get_default_drivers()}

    fleet: List[VehicleSpec] = []
    drivers: List[DriverProfile] = []

    mode = None
    for row in reader:
        if not any(cell.strip() for cell in row):
            continue
        first_cell = row[0].strip()
        if first_cell.startswith("1. Active Fleet"):
            mode = "fleet"
            continue
        elif first_cell.startswith("4. Driver Roster"):
            mode = "drivers"
            continue
        elif first_cell in ("Vehicle ID", "Driver Name", "Total Required Shifts", "Total Scheduled Shifts"):
            continue

        if mode == "fleet" and first_cell.isdigit():
            v_id = first_cell
            raw_status = row[1].strip() if len(row) > 1 else ""
            status = "Active" if raw_status.lower() == "active" else "Grounded"
            shifts_day = int(row[2].strip()) if len(row) > 2 and row[2].strip().isdigit() else 2
            fleet.append(VehicleSpec(vehicle_id=v_id, status=status, shifts_per_day=shifts_day))

        elif mode == "drivers" and len(row) >= 9 and row[1].strip() in ("Morning", "Afternoon"):
            name = first_cell
            shift_type = row[1].strip()
            status = row[2].strip() or "Active"
            avail_days = int(row[3].strip())
            min_wk = int(row[4].strip())
            max_wk = int(row[5].strip())
            target_2wk = int(row[6].strip())
            w1_target = int(row[7].strip())
            w2_target = int(row[8].strip())

            base = default_driver_map.get(name)
            drivers.append(
                DriverProfile(
                    name=name,
                    shift_type=shift_type,
                    status=status,
                    avail_days_per_wk=avail_days,
                    min_wkly=min_wk,
                    max_wkly=max_wk,
                    target_2wk=target_2wk,
                    target_w1=w1_target,
                    target_w2=w2_target,
                    preferred_vehicles=base.preferred_vehicles if base else [],
                    available_weekdays=base.available_weekdays if base else list(range(avail_days)),
                    unavailable_days=base.unavailable_days if base else [],
                    require_consecutive_days=base.require_consecutive_days if base else False,
                    min_weekend_days_off=base.min_weekend_days_off if base else 0,
                    priority_boost=base.priority_boost if base else False,
                    previous_cycle_shifts=base.previous_cycle_shifts if base else 8,
                    last_30_days_shifts=base.last_30_days_shifts if base else 16,
                    custom_notes=base.custom_notes if base else "",
                )
            )

    return (fleet or get_default_fleet(), drivers or get_default_drivers())


def _build_driver_lookup_maps(drivers: List[DriverProfile]) -> Tuple[Dict[str, str], Dict[str, List[str]]]:
    """Builds exact lowercase map and first-name fallback map for driver resolution."""
    exact_map: Dict[str, str] = {}
    first_name_map: Dict[str, List[str]] = {}
    for d in drivers:
        canonical = d.name.strip()
        exact_map[canonical.lower()] = canonical
        parts = canonical.split()
        if parts:
            f_low = parts[0].lower()
            first_name_map.setdefault(f_low, []).append(canonical)
    return exact_map, first_name_map


def _clean_driver_cell(
    raw_val: object,
    shift_prefix: str,
    canonical_names: Dict[str, str],
    first_name_map: Optional[Dict[str, List[str]]] = None,
) -> Tuple[str, str]:
    """
    Parses a Master Schedule cell (`'Morgan'`, `'Morning: Morgan'`, `'GROUNDED'`, or blank).
    Returns `(state, canonical_driver_name)` where `state` is `'ASSIGNED'`, `'GROUNDED'`, `'CALLED_OUT'`, or `'OPEN'`.
    """
    if raw_val is None:
        return ("OPEN", "OPEN (Unfilled)")
    txt = str(raw_val).strip()
    if not txt:
        return ("OPEN", "OPEN (Unfilled)")

    if _is_called_out_cell(txt):
        co_drv = _extract_called_out_driver(txt)
        if co_drv:
            resolved_co = canonical_names.get(co_drv.lower(), co_drv)
            return ("CALLED_OUT", _format_called_out_cell(resolved_co))
        return ("OPEN", "OPEN (Unfilled)")

    if ":" in txt:
        prefix_part, remainder = txt.split(":", 1)
        if prefix_part.strip().lower() in ("morning", "afternoon"):
            txt = remainder.strip()
    if shift_prefix and txt.lower().startswith(shift_prefix.lower()):
        txt = txt[len(shift_prefix) :].lstrip(": ").strip()

    # Strip seat suffixes if present in cell text
    txt = (
        txt.replace(SEAT_1_SUFFIX, "")
        .replace(SEAT_2_SUFFIX, "")
        .replace("(Seat 1)", "")
        .replace("(Seat 2)", "")
        .strip()
    )

    low = txt.lower()
    if low in ("grounded", "gnd") or "grounded" in low:
        return ("GROUNDED", "GROUNDED")
    if low in UNASSIGNED_TOKENS or is_open_shift_entity(txt) or "unassigned" in low:
        return ("OPEN", "OPEN (Unfilled)")

    # Normalize via alias table first (e.g., 'Avry' -> 'Avery', 'Logon' -> 'Logan')
    aliased = normalize_driver_name(txt)
    aliased_low = aliased.lower()

    if aliased_low in canonical_names:
        return ("ASSIGNED", canonical_names[aliased_low])

    if first_name_map:
        first_token = aliased_low.split()[0] if aliased_low.split() else ""
        candidates = first_name_map.get(first_token, [])
        if len(candidates) == 1:
            return ("ASSIGNED", candidates[0])

    return ("ASSIGNED", aliased)


def _parse_excel_date_token(raw_val: object, reference_year: int) -> Optional[date]:
    """Parses Column B date tokens (`'10-Nov'`, `datetime`, or ISO string) into a `date`."""
    if raw_val is None:
        return None
    if isinstance(raw_val, datetime):
        return raw_val.date()
    if isinstance(raw_val, date):
        return raw_val
    txt = str(raw_val).strip()
    if not txt:
        return None

    for fmt in ("%d-%b", "%d-%B", "%b-%d", "%d %b", "%b %d"):
        try:
            dt_parsed = datetime.strptime(txt, fmt)
            return date(reference_year, dt_parsed.month, dt_parsed.day)
        except ValueError:
            continue

    for iso_fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y"):
        try:
            return datetime.strptime(txt[:10], iso_fmt).date()
        except ValueError:
            continue

    return None


def _extract_vehicle_id_token(raw_hdr: object, valid_vids: List[str]) -> Optional[str]:
    """Extracts a vehicle ID (e.g. `'730'`) from a Row 1 header cell."""
    if raw_hdr is None:
        return None
    s = str(raw_hdr).strip()
    if not s:
        return None
    if s.isdigit():
        return s
    m = re.match(r"^(\d{3})\b", s)
    if m:
        return m.group(1)
    for vid in valid_vids:
        if s.startswith(vid):
            return vid
    return None


def _is_b1_anchored_sheet(ws, valid_vids: List[str]) -> bool:
    """
    Detects whether `ws` uses the B1-anchored layout (Vehicle IDs starting at C1,
    dates in Column B starting at B2).
    """
    c1_vid = _extract_vehicle_id_token(ws.cell(row=1, column=3).value, valid_vids)
    b2_val = ws.cell(row=2, column=2).value
    if c1_vid is not None and _parse_excel_date_token(b2_val, 2026) is not None:
        return True
    b1_str = str(ws.cell(row=1, column=2).value or "").strip().lower()
    return b1_str == "date" and c1_vid is not None


def _extract_b1_anchored_sheet(
    ws,
    fleet: List[VehicleSpec],
    cycle_dates: CycleDateConfig,
    canonical_names: Dict[str, str],
    first_name_map: Dict[str, List[str]],
    day_offset: int = 0,
) -> Tuple[Dict[Tuple[int, str, str], Tuple[str, str]], Dict[str, int], List[date]]:
    """
    Parses the B1-anchored schedule grid:
    - Row 1, Columns C+: Vehicle IDs (2 columns = Solo, 4 columns = 2-Person Crew).
    - Rows 2+, Column B: Dates (`10-Nov`, `11-Nov`, ...).
    Returns `(cell_map, detected_crew_sizes, parsed_dates)`.
    """
    valid_vids = list(dict.fromkeys([v.vehicle_id for v in fleet] + TARGET_VEHICLE_ORDER))

    # Group contiguous columns in Row 1 (starting at Column C = 3) by vehicle_id
    vehicle_col_groups: List[Tuple[str, List[int]]] = []
    for col_idx in range(3, ws.max_column + 1):
        hdr_val = ws.cell(row=1, column=col_idx).value
        vid = _extract_vehicle_id_token(hdr_val, valid_vids)
        if vid is not None:
            if vehicle_col_groups and vehicle_col_groups[-1][0] == vid and len(vehicle_col_groups[-1][1]) < 4:
                vehicle_col_groups[-1][1].append(col_idx)
            else:
                vehicle_col_groups.append((vid, [col_idx]))
        elif vehicle_col_groups and len(vehicle_col_groups[-1][1]) < 4:
            # Handle external sheets where only the first column of a vehicle has the header value
            has_col_data = any(
                ws.cell(row=r, column=col_idx).value is not None
                for r in range(2, min(ws.max_row + 1, 18))
            )
            if has_col_data or len(vehicle_col_groups[-1][1]) == 1:
                vehicle_col_groups[-1][1].append(col_idx)

    # Map each column to (vehicle_id, shift_key, base_shift)
    col_to_slot: Dict[int, Tuple[str, str, str]] = {}
    detected_crew_sizes: Dict[str, int] = {}

    for vid, cols in vehicle_col_groups:
        if len(cols) >= 4:
            detected_crew_sizes[vid] = 2
            col_to_slot[cols[0]] = (vid, "Morning", "Morning")
            col_to_slot[cols[1]] = (vid, f"Morning{SEAT_2_SUFFIX}", "Morning")
            col_to_slot[cols[2]] = (vid, "Afternoon", "Afternoon")
            col_to_slot[cols[3]] = (vid, f"Afternoon{SEAT_2_SUFFIX}", "Afternoon")
        else:
            detected_crew_sizes[vid] = 1
            if len(cols) >= 1:
                col_to_slot[cols[0]] = (vid, "Morning", "Morning")
            if len(cols) >= 2:
                col_to_slot[cols[1]] = (vid, "Afternoon", "Afternoon")

    block_data: Dict[Tuple[int, str, str], Tuple[str, str]] = {}
    parsed_dates: List[date] = []
    ref_year = cycle_dates.week1_start.year

    rel_idx = 0
    for row_idx in range(2, ws.max_row + 1):
        raw_b = ws.cell(row=row_idx, column=2).value
        row_date = _parse_excel_date_token(raw_b, ref_year)
        if row_date is None:
            continue

        # Handle Dec -> Jan year rollover within a cycle
        if parsed_dates and row_date.month == 1 and parsed_dates[-1].month == 12:
            row_date = date(parsed_dates[-1].year + 1, row_date.month, row_date.day)
            ref_year = row_date.year

        parsed_dates.append(row_date)
        day_idx = day_offset + rel_idx
        if day_idx >= cycle_dates.cycle_length_days:
            break

        for col_idx, (vid, shf_key, base_shf) in col_to_slot.items():
            raw_cell = ws.cell(row=row_idx, column=col_idx).value
            block_data[(day_idx, vid, shf_key)] = _clean_driver_cell(
                raw_cell, base_shf, canonical_names, first_name_map
            )

        rel_idx += 1

    return block_data, detected_crew_sizes, parsed_dates


def import_schedule_from_excel(
    file_source: Union[str, Path, bytes, io.BytesIO],
    base_fleet: Optional[List[VehicleSpec]] = None,
    base_drivers: Optional[List[DriverProfile]] = None,
    base_system_params: Optional[SystemConstraintParams] = None,
    base_cycle_dates: Optional[CycleDateConfig] = None,
    base_config: Optional[SolverConfig] = None,
) -> ScheduleResult:
    """
    Parses a Seattle Hub `.xlsx` workbook back into a `ScheduleResult`.
    Supports the B1-anchored 2-column/4-column layout on `2-Week Master Schedule`,
    `Week 1 Master`, `Week 2 Master`, or single-sheet external workbooks while
    explicitly ignoring `Copy_Paste_Schedule`.
    """
    if isinstance(file_source, bytes):
        wb = openpyxl.load_workbook(io.BytesIO(file_source), data_only=False)
    elif isinstance(file_source, io.BytesIO):
        file_source.seek(0)
        wb = openpyxl.load_workbook(file_source, data_only=False)
    else:
        wb = openpyxl.load_workbook(file_source, data_only=False)

    fleet = [
        VehicleSpec(
            vehicle_id=v.vehicle_id,
            status=v.status,
            shifts_per_day=v.shifts_per_day,
            grounded_from_day_idx=v.grounded_from_day_idx,
        )
        for v in (base_fleet or get_default_fleet())
    ]
    drivers = [
        DriverProfile(
            name=d.name,
            shift_type=d.shift_type,
            status=d.status,
            avail_days_per_wk=d.avail_days_per_wk,
            min_wkly=d.min_wkly,
            max_wkly=d.max_wkly,
            target_2wk=d.target_2wk,
            target_w1=d.target_w1,
            target_w2=d.target_w2,
            preferred_vehicles=list(d.preferred_vehicles),
            available_weekdays=list(d.available_weekdays),
            unavailable_days=list(d.unavailable_days),
            require_consecutive_days=d.require_consecutive_days,
            min_weekend_days_off=d.min_weekend_days_off,
            max_consecutive_days=d.max_consecutive_days,
            priority_boost=d.priority_boost,
            previous_cycle_shifts=d.previous_cycle_shifts,
            last_30_days_shifts=d.last_30_days_shifts,
            custom_notes=d.custom_notes,
        )
        for d in (base_drivers or get_default_drivers())
    ]
    system_params = base_system_params or SystemConstraintParams()
    cycle_dates = base_cycle_dates or CycleDateConfig()
    config = base_config or SolverConfig()

    control_panel_defined_start = False

    # 1. Read Control_Panel overrides if present
    if "Control_Panel" in wb.sheetnames:
        ws_cp = wb["Control_Panel"]
        raw_start = ws_cp.cell(row=6, column=11).value
        if raw_start:
            try:
                parsed_start = (
                    raw_start.date()
                    if hasattr(raw_start, "date")
                    else date.fromisoformat(str(raw_start).strip()[:10])
                )
                cycle_dates = CycleDateConfig(
                    week1_start=parsed_start,
                    cycle_length_days=cycle_dates.cycle_length_days,
                )
                control_panel_defined_start = True
            except Exception:
                pass

        fleet_by_id = {v.vehicle_id: v for v in fleet}
        cp_fleet_order: List[VehicleSpec] = []
        for r_idx in range(6, 13):
            vid_cell = ws_cp.cell(row=r_idx, column=1).value
            st_cell = ws_cp.cell(row=r_idx, column=2).value
            shf_cell = ws_cp.cell(row=r_idx, column=3).value
            if vid_cell is not None:
                vid_str = str(vid_cell).strip()
                status_val = "Active" if str(st_cell or "Active").strip().lower() == "active" else "Grounded"
                shifts_val = int(str(shf_cell).strip()) if str(shf_cell or "").strip().isdigit() else 2
                if vid_str in fleet_by_id:
                    v_obj = fleet_by_id[vid_str]
                    v_obj.status = status_val
                    v_obj.shifts_per_day = shifts_val
                else:
                    v_obj = VehicleSpec(vehicle_id=vid_str, status=status_val, shifts_per_day=shifts_val)
                cp_fleet_order.append(v_obj)
        if len(cp_fleet_order) == 7:
            fleet = cp_fleet_order

        drv_by_name = {d.name.lower(): d for d in drivers}
        for r_idx in range(17, 17 + len(drivers) + 2):
            d_name_val = ws_cp.cell(row=r_idx, column=1).value
            if not d_name_val:
                continue
            d_key = str(d_name_val).strip().lower()
            if d_key in drv_by_name:
                prof = drv_by_name[d_key]
                min_w = ws_cp.cell(row=r_idx, column=5).value
                max_w = ws_cp.cell(row=r_idx, column=6).value
                t_2wk = ws_cp.cell(row=r_idx, column=7).value
                if isinstance(min_w, (int, float)):
                    prof.min_wkly = int(min_w)
                if isinstance(max_w, (int, float)):
                    prof.max_wkly = int(max_w)
                if isinstance(t_2wk, (int, float)):
                    prof.target_2wk = int(t_2wk)

    canonical_names, first_name_map = _build_driver_lookup_maps(drivers)
    valid_vids = list(dict.fromkeys([v.vehicle_id for v in fleet] + TARGET_VEHICLE_ORDER))

    def _extract_legacy_block_from_sheet(
        ws, start_row: int, day_offset: int
    ) -> Dict[Tuple[int, str, str], Tuple[str, str]]:
        """Fallback parser for legacy 2-row-per-day Column A master schedule blocks."""
        block_data: Dict[Tuple[int, str, str], Tuple[str, str]] = {}
        col_to_vid: Dict[int, str] = {}
        for v_idx, v_spec in enumerate(fleet):
            col = 2 + v_idx
            hdr = str(ws.cell(row=start_row, column=col).value or "").strip()
            matched_vid = v_spec.vehicle_id
            for candidate_v in fleet:
                if hdr.startswith(candidate_v.vehicle_id):
                    matched_vid = candidate_v.vehicle_id
                    break
            col_to_vid[col] = matched_vid

        for d_rel in range(7):
            day_idx = day_offset + d_rel
            am_row = (start_row + 1) + d_rel * 2
            pm_row = am_row + 1
            for col, v_id in col_to_vid.items():
                am_raw = ws.cell(row=am_row, column=col).value
                pm_raw = ws.cell(row=pm_row, column=col).value
                block_data[(day_idx, v_id, "Morning")] = _clean_driver_cell(
                    am_raw, "Morning", canonical_names, first_name_map
                )
                block_data[(day_idx, v_id, "Afternoon")] = _clean_driver_cell(
                    pm_raw, "Afternoon", canonical_names, first_name_map
                )
        return block_data

    detected_crew_sizes: Dict[str, int] = {}
    parsed_sheet_dates: List[date] = []

    weekly_cells: Dict[Tuple[int, str, str], Tuple[str, str]] = {}
    if "Week 1 Master" in wb.sheetnames:
        ws_w1 = wb["Week 1 Master"]
        if _is_b1_anchored_sheet(ws_w1, valid_vids):
            b_data, c_sizes, p_dates = _extract_b1_anchored_sheet(
                ws_w1, fleet, cycle_dates, canonical_names, first_name_map, day_offset=0
            )
            weekly_cells.update(b_data)
            detected_crew_sizes.update(c_sizes)
            if p_dates and not parsed_sheet_dates:
                parsed_sheet_dates = p_dates
        else:
            weekly_cells.update(_extract_legacy_block_from_sheet(ws_w1, start_row=1, day_offset=0))

    if "Week 2 Master" in wb.sheetnames:
        ws_w2 = wb["Week 2 Master"]
        if _is_b1_anchored_sheet(ws_w2, valid_vids):
            b_data, c_sizes, _ = _extract_b1_anchored_sheet(
                ws_w2, fleet, cycle_dates, canonical_names, first_name_map, day_offset=7
            )
            weekly_cells.update(b_data)
            detected_crew_sizes.update(c_sizes)
        else:
            weekly_cells.update(_extract_legacy_block_from_sheet(ws_w2, start_row=1, day_offset=7))

    two_week_cells: Dict[Tuple[int, str, str], Tuple[str, str]] = {}
    if "2-Week Master Schedule" in wb.sheetnames:
        ws_2wk = wb["2-Week Master Schedule"]
        if _is_b1_anchored_sheet(ws_2wk, valid_vids):
            b_data, c_sizes, p_dates = _extract_b1_anchored_sheet(
                ws_2wk, fleet, cycle_dates, canonical_names, first_name_map, day_offset=0
            )
            two_week_cells.update(b_data)
            detected_crew_sizes.update(c_sizes)
            if p_dates:
                parsed_sheet_dates = p_dates
        else:
            two_week_cells.update(_extract_legacy_block_from_sheet(ws_2wk, start_row=1, day_offset=0))
            w2_header_row = 17
            for r_scan in range(15, 22):
                val = str(ws_2wk.cell(row=r_scan, column=1).value or "").strip()
                if val.lower() == "day":
                    w2_header_row = r_scan
                    break
            two_week_cells.update(
                _extract_legacy_block_from_sheet(ws_2wk, start_row=w2_header_row, day_offset=7)
            )

    # Support standalone external workbooks where neither '2-Week Master Schedule' nor 'Week 1 Master' is named
    if not two_week_cells and not weekly_cells:
        for candidate_name in wb.sheetnames:
            if candidate_name in IGNORED_IMPORT_SHEETS:
                continue
            ws_cand = wb[candidate_name]
            if _is_b1_anchored_sheet(ws_cand, valid_vids):
                b_data, c_sizes, p_dates = _extract_b1_anchored_sheet(
                    ws_cand, fleet, cycle_dates, canonical_names, first_name_map, day_offset=0
                )
                two_week_cells.update(b_data)
                detected_crew_sizes.update(c_sizes)
                if p_dates:
                    parsed_sheet_dates = p_dates
                break

    if not control_panel_defined_start and parsed_sheet_dates:
        cycle_dates = CycleDateConfig(
            week1_start=parsed_sheet_dates[0],
            cycle_length_days=cycle_dates.cycle_length_days,
        )

    # Synchronize fleet list with detected vehicles if external sheet uses TARGET_VEHICLE_ORDER
    if detected_crew_sizes:
        existing_by_id = {v.vehicle_id: v for v in fleet}
        rebuilt_fleet: List[VehicleSpec] = []
        for vid in TARGET_VEHICLE_ORDER:
            if vid in existing_by_id:
                v_obj = existing_by_id[vid]
            elif vid in detected_crew_sizes:
                v_obj = VehicleSpec(vehicle_id=vid, status="Active", shifts_per_day=2)
            else:
                continue
            _set_vehicle_crew_size_attr(v_obj, detected_crew_sizes.get(vid, 1))
            rebuilt_fleet.append(v_obj)
        for v_obj in fleet:
            if v_obj.vehicle_id not in {x.vehicle_id for x in rebuilt_fleet}:
                _set_vehicle_crew_size_attr(v_obj, detected_crew_sizes.get(v_obj.vehicle_id, 1))
                rebuilt_fleet.append(v_obj)
        if rebuilt_fleet:
            fleet = rebuilt_fleet

    merged_cells: Dict[Tuple[int, str, str], Tuple[str, str]] = {}
    all_keys = set(weekly_cells.keys()) | set(two_week_cells.keys())
    for key in sorted(all_keys):
        if key in two_week_cells:
            merged_cells[key] = two_week_cells[key]
        else:
            merged_cells[key] = weekly_cells[key]

    dynamic_labels = cycle_dates.day_labels
    assignments: List[AssignmentRecord] = []
    grid_lookup: Dict[Tuple[int, str, str], str] = {}
    driver_lookup: Dict[Tuple[str, int], Tuple[str, str]] = {
        (d.name, day_idx): ("OFF", "—")
        for d in drivers
        for day_idx in range(cycle_dates.cycle_length_days)
    }

    for day_idx, week_num, day_label, iso_date in dynamic_labels:
        for v_spec in fleet:
            v_id = v_spec.vehicle_id
            crew_sz = detected_crew_sizes.get(v_id, getattr(v_spec, "_crew_size_override", 1))
            shift_keys = (
                ["Morning", f"Morning{SEAT_2_SUFFIX}", "Afternoon", f"Afternoon{SEAT_2_SUFFIX}"]
                if crew_sz >= 2
                else ["Morning", "Afternoon"]
            )
            for shf_key in shift_keys:
                base_shf = "Morning" if shf_key.startswith("Morning") else "Afternoon"
                state, drv_name = merged_cells.get((day_idx, v_id, shf_key), ("OPEN", "OPEN (Unfilled)"))
                if state == "GROUNDED":
                    grid_lookup[(day_idx, v_id, shf_key)] = "GROUNDED"
                elif state == "OPEN":
                    grid_lookup[(day_idx, v_id, shf_key)] = "OPEN (Unfilled)"
                elif state == "CALLED_OUT":
                    grid_lookup[(day_idx, v_id, shf_key)] = drv_name
                else:
                    grid_lookup[(day_idx, v_id, shf_key)] = drv_name
                    assignments.append(
                        AssignmentRecord(
                            day_idx=day_idx,
                            week_num=week_num,
                            day_label=day_label,
                            calendar_date=iso_date,
                            vehicle=v_id,
                            shift=shf_key,
                            driver=drv_name,
                        )
                    )
                    driver_lookup[(drv_name, day_idx)] = (base_shf, v_id)

    # Infer per-vehicle grounded_from_day_idx accurately across 1-seat and 2-seat vehicles
    for v_spec in fleet:
        v_id = v_spec.vehicle_id
        crew_sz = detected_crew_sizes.get(v_id, getattr(v_spec, "_crew_size_override", 1))
        shift_keys = (
            ["Morning", f"Morning{SEAT_2_SUFFIX}", "Afternoon", f"Afternoon{SEAT_2_SUFFIX}"]
            if crew_sz >= 2
            else ["Morning", "Afternoon"]
        )
        active_days = [
            t
            for t in range(cycle_dates.cycle_length_days)
            if any(grid_lookup.get((t, v_id, s)) not in ("GROUNDED", None) for s in shift_keys)
        ]
        if not active_days:
            v_spec.status = "Grounded"
            v_spec.grounded_from_day_idx = None
        elif len(active_days) < cycle_dates.cycle_length_days:
            last_act = max(active_days)
            if last_act < cycle_dates.cycle_length_days - 1 and active_days == list(range(last_act + 1)):
                v_spec.status = "Grounded"
                v_spec.grounded_from_day_idx = last_act + 1
            else:
                v_spec.status = "Active"
                v_spec.grounded_from_day_idx = None
        else:
            v_spec.status = "Active"
            v_spec.grounded_from_day_idx = None

    return ScheduleResult(
        status="IMPORTED (.xlsx)",
        objective_value=0.0,
        solve_time_seconds=0.0,
        fleet=fleet,
        system_params=system_params,
        cycle_dates=cycle_dates,
        driver_profiles=drivers,
        assignments=assignments,
        grid_lookup=grid_lookup,
        driver_lookup=driver_lookup,
        config=config,
    )
