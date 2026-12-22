"""Importers for `Fleet Hub Driver Schedule(Control_Panel).csv` and multi-sheet `.xlsx` workbooks."""

import calendar
import csv
import io
import logging
import re
import zipfile
import zlib
from collections.abc import Sequence
from datetime import date, datetime
from pathlib import Path
from typing import Any

import openpyxl  # type: ignore[import-untyped]

from src.default_data import get_default_drivers, get_default_fleet
from src.models import (
    SEAT_1_SUFFIX,
    SEAT_2_SUFFIX,
    AssignmentRecord,
    CycleDateConfig,
    DriverProfile,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
    _extract_called_out_driver,
    _format_called_out_cell,
    _is_called_out_cell,
    _set_vehicle_crew_size_attr,
    is_open_shift_entity,
    is_synthetic_slot_status,
    is_worked_driver_lookup_entry,
    normalize_driver_name,
)

logger = logging.getLogger(__name__)

MAX_UPLOAD_BYTES: int = 10 * 1024 * 1024  # 10 MiB compressed upload cap
MAX_ZIP_UNCOMPRESSED_BYTES: int = 50 * 1024 * 1024  # 50 MiB uncompressed zip-bomb cap
MAX_ZIP_ENTRIES: int = 500
MAX_SHEET_ROWS: int = 2000
MAX_SHEET_COLS: int = 200
_ZIP_STREAM_CHUNK_BYTES: int = 65_536

TARGET_VEHICLE_ORDER: list[str] = ["101", "102", "107", "103", "104", "105", "106"]
IGNORED_IMPORT_SHEETS = {"Copy_Paste_Schedule", "Control_Panel"}
_MASTER_SCHEDULE_SHEET_TITLES = {
    "2-Week Master Schedule",
    "Week 1 Master",
    "Week 2 Master",
    "Copy_Paste_Schedule",
    "Control_Panel",
}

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


def _validate_xlsx_bytes(
    raw_bytes: bytes,
    *,
    max_upload_bytes: int = MAX_UPLOAD_BYTES,
    max_uncompressed_bytes: int = MAX_ZIP_UNCOMPRESSED_BYTES,
    max_zip_entries: int = MAX_ZIP_ENTRIES,
) -> None:
    """Enforces upload size, zip entry count, and streaming uncompressed size caps to block zip bombs."""
    if len(raw_bytes) > max_upload_bytes:
        raise ValueError(
            f"Uploaded Excel file exceeds maximum allowed size ({max_upload_bytes} bytes)."
        )
    try:
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
            infos = zf.infolist()
            if len(infos) > max_zip_entries:
                raise ValueError(
                    f"Uploaded Excel archive exceeds maximum zip entry count ({max_zip_entries})."
                )
            declared_uncompressed = 0
            actual_uncompressed = 0
            for info in infos:
                if info.file_size < 0:
                    raise ValueError(
                        "Invalid negative uncompressed size in Excel archive."
                    )
                declared_uncompressed += info.file_size
                if declared_uncompressed > max_uncompressed_bytes:
                    raise ValueError(
                        "Uploaded Excel archive exceeds maximum uncompressed size "
                        f"({max_uncompressed_bytes} bytes)."
                    )
                # Stream-decompress each entry in bounded chunks to defeat spoofed ZIP headers.
                with zf.open(info, "r") as entry_fh:
                    while True:
                        remaining = max_uncompressed_bytes - actual_uncompressed + 1
                        chunk = entry_fh.read(min(_ZIP_STREAM_CHUNK_BYTES, remaining))
                        if not chunk:
                            break
                        actual_uncompressed += len(chunk)
                        if actual_uncompressed > max_uncompressed_bytes:
                            raise ValueError(
                                "Uploaded Excel archive exceeds maximum uncompressed size "
                                f"({max_uncompressed_bytes} bytes)."
                            )
    except (zipfile.BadZipFile, zlib.error) as exc:
        raise ValueError(
            "Invalid .xlsx archive: file is not a valid ZIP workbook."
        ) from exc


def _validate_workbook_dimensions(
    wb: Any,
    *,
    max_rows: int = MAX_SHEET_ROWS,
    max_cols: int = MAX_SHEET_COLS,
) -> None:
    """Enforces per-worksheet row and column caps before iterating cells."""
    for sheet_name in wb.sheetnames:
        ws = wb[sheet_name]
        if (ws.max_row or 0) > max_rows or (ws.max_column or 0) > max_cols:
            raise ValueError(
                f"Worksheet '{sheet_name}' exceeds maximum dimensions "
                f"({ws.max_row}x{ws.max_column} > {max_rows}x{max_cols})."
            )


def import_control_panel_csv(
    csv_source: str | Path | bytes | io.StringIO,
    *,
    max_upload_bytes: int = MAX_UPLOAD_BYTES,
    base_drivers: list[DriverProfile] | None = None,
) -> tuple[list[VehicleSpec], list[DriverProfile]]:
    """
    Parses `Fleet Hub Driver Schedule(Control_Panel).csv` (semicolon-delimited)
    into a `list[VehicleSpec]` and `list[DriverProfile]`.

    Pass a `pathlib.Path` to read from disk; `str` is always treated as raw CSV content.
    """
    if isinstance(csv_source, Path):
        if csv_source.stat().st_size > max_upload_bytes:
            raise ValueError(
                f"CSV file exceeds maximum allowed size ({max_upload_bytes} bytes)."
            )
        with csv_source.open("rb") as fh:
            raw_bytes = fh.read(max_upload_bytes + 1)
        if len(raw_bytes) > max_upload_bytes:
            raise ValueError(
                f"CSV file exceeds maximum allowed size ({max_upload_bytes} bytes)."
            )
        text = raw_bytes.decode("utf-8-sig")
    elif isinstance(csv_source, bytes):
        if len(csv_source) > max_upload_bytes:
            raise ValueError(
                f"CSV upload exceeds maximum allowed size ({max_upload_bytes} bytes)."
            )
        text = csv_source.decode("utf-8-sig")
    elif isinstance(csv_source, io.StringIO):
        text = csv_source.getvalue()
        if len(text.encode("utf-8")) > max_upload_bytes:
            raise ValueError(
                f"CSV upload exceeds maximum allowed size ({max_upload_bytes} bytes)."
            )
    elif isinstance(csv_source, str):
        if len(csv_source.encode("utf-8")) > max_upload_bytes:
            raise ValueError(
                f"CSV text exceeds maximum allowed size ({max_upload_bytes} bytes)."
            )
        text = csv_source
    else:
        raise TypeError(f"Unsupported csv_source type: {type(csv_source).__name__}")

    reader = list(csv.reader(io.StringIO(text), delimiter=";"))
    default_driver_map = {
        d.name: d
        for d in (base_drivers if base_drivers is not None else get_default_drivers())
    }

    fleet: list[VehicleSpec] = []
    drivers: list[DriverProfile] = []

    mode = None
    csv_hard_min_col: int | None = None
    for row in reader:
        if not any(cell.strip() for cell in row):
            continue
        first_cell = row[0].strip()
        if first_cell.startswith("1. Active Fleet"):
            mode = "fleet"
            continue
        elif first_cell.startswith("4. Driver Roster"):
            mode = "drivers"
            csv_hard_min_col = None
            continue
        elif first_cell == "Driver Name":
            csv_hard_min_col = None
            for col_i, raw_hdr in enumerate(row):
                hdr_norm = raw_hdr.strip().lower().replace("_", " ")
                if "hard" in hdr_norm and ("floor" in hdr_norm or "min" in hdr_norm):
                    csv_hard_min_col = col_i
                    break
            continue
        elif first_cell in (
            "Vehicle ID",
            "Total Required Shifts",
            "Total Scheduled Shifts",
        ):
            continue

        if mode == "fleet" and first_cell.isdigit():
            v_id = first_cell
            raw_status = row[1].strip() if len(row) > 1 else ""
            status = "Active" if raw_status.lower() == "active" else "Grounded"
            shifts_day = (
                int(row[2].strip()) if len(row) > 2 and row[2].strip().isdigit() else 2
            )
            fleet.append(
                VehicleSpec(vehicle_id=v_id, status=status, shifts_per_day=shifts_day)
            )

        elif (
            mode == "drivers"
            and len(row) >= 9
            and row[1].strip() in ("Morning", "Afternoon")
        ):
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
            parsed_hard_min: int | None = None
            if csv_hard_min_col is not None and len(row) > csv_hard_min_col:
                raw_hm = row[csv_hard_min_col].strip()
                if raw_hm:
                    try:
                        parsed_hard_min = int(float(raw_hm))
                    except ValueError:
                        parsed_hard_min = None
            if parsed_hard_min is not None:
                hard_min_val = max(0, min(parsed_hard_min, max(0, min_wk)))
            elif base is not None:
                hard_min_val = max(0, min(int(base.hard_min_wkly), max(0, min_wk)))
            else:
                hard_min_val = max(0, min(2, max(0, min_wk)))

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
                    available_weekdays=base.available_weekdays
                    if base
                    else list(range(avail_days)),
                    unavailable_days=base.unavailable_days if base else [],
                    require_consecutive_days=base.require_consecutive_days
                    if base
                    else False,
                    min_weekend_days_off=base.min_weekend_days_off if base else 0,
                    priority_boost=base.priority_boost if base else False,
                    previous_cycle_shifts=base.previous_cycle_shifts if base else 8,
                    last_30_days_shifts=base.last_30_days_shifts if base else 16,
                    custom_notes=base.custom_notes if base else "",
                    two_person_qualified=base.two_person_qualified if base else False,
                    is_fill_in=base.is_fill_in if base else False,
                    hard_min_wkly=hard_min_val,
                )
            )

    return (fleet or get_default_fleet(), drivers or get_default_drivers())


def _build_driver_lookup_maps(
    drivers: list[DriverProfile],
    preserved_names: dict[str, str] | None = None,
) -> tuple[dict[str, str], dict[str, list[str]]]:
    """Builds exact lowercase map and first-name fallback map across active and preserved drivers."""
    exact_map: dict[str, str] = {}
    first_name_map: dict[str, list[str]] = {}
    seen_first_candidates: set[tuple[str, str]] = set()
    for d in drivers:
        canonical = d.name.strip()
        exact_map[canonical.lower()] = canonical
        parts = canonical.split()
        if parts:
            f_low = parts[0].lower()
            if (f_low, canonical.lower()) not in seen_first_candidates:
                first_name_map.setdefault(f_low, []).append(canonical)
                seen_first_candidates.add((f_low, canonical.lower()))
    for preserved_canon in (preserved_names or {}).values():
        parts = preserved_canon.split()
        if parts:
            f_low = parts[0].lower()
            if (f_low, preserved_canon.lower()) not in seen_first_candidates:
                first_name_map.setdefault(f_low, []).append(preserved_canon)
                seen_first_candidates.add((f_low, preserved_canon.lower()))
    return exact_map, first_name_map


def _clean_driver_cell(
    raw_val: object,
    shift_prefix: str,
    canonical_names: dict[str, str],
    first_name_map: dict[str, list[str]] | None = None,
    preserved_names: dict[str, str] | None = None,
) -> tuple[str, str]:
    """
    Parses a Master Schedule cell (`'Morgan'`, `'Morning: Morgan'`, `'GROUNDED'`, or blank).
    Returns `(state, canonical_driver_name)` where `state` is `'ASSIGNED'`, `'GROUNDED'`, `'CALLED_OUT'`, or `'OPEN'`.
    Restricts first-name fallback to strictly single-token cells so multi-token names like
    `'Alex A'` never silently rewrite to `'Alex N'`. Accepts preserved schedule drivers
    present in the workbook while rejecting unknown typos.
    """
    if raw_val is None:
        return ("OPEN", "OPEN (Unfilled)")
    txt = str(raw_val).strip()
    if not txt:
        return ("OPEN", "OPEN (Unfilled)")

    if _is_called_out_cell(txt):
        co_drv = _extract_called_out_driver(txt)
        if co_drv:
            aliased_co = normalize_driver_name(co_drv)
            co_low = aliased_co.lower()
            resolved_co = canonical_names.get(co_low)
            if resolved_co is None and preserved_names:
                resolved_co = preserved_names.get(co_low)
            if resolved_co is None and first_name_map:
                co_tokens = co_low.split()
                if len(co_tokens) == 1:
                    candidates = first_name_map.get(co_tokens[0], [])
                    if len(candidates) == 1:
                        resolved_co = candidates[0]
            return ("CALLED_OUT", _format_called_out_cell(resolved_co or aliased_co))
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

    # Normalize via alias table first (e.g., 'Avry' -> 'Avery', 'Chris.' -> 'Chris')
    aliased = normalize_driver_name(txt)
    aliased_low = aliased.lower()

    if aliased_low in canonical_names:
        return ("ASSIGNED", canonical_names[aliased_low])

    if preserved_names and aliased_low in preserved_names:
        return ("ASSIGNED", preserved_names[aliased_low])

    if first_name_map:
        tokens = aliased_low.split()
        if len(tokens) == 1:
            candidates = first_name_map.get(tokens[0], [])
            if len(candidates) == 1:
                return ("ASSIGNED", candidates[0])

    raise ValueError(
        f"Unknown driver {aliased!r} in uploaded schedule is not on the active roster."
    )


def _parse_excel_date_token(raw_val: object, reference_year: int) -> date | None:
    """Parses Column B date tokens (`'10-Nov'`, `'29-Feb'`, `datetime`, or ISO string) into a `date`."""
    if raw_val is None:
        return None
    if isinstance(raw_val, datetime):
        return raw_val.date()
    if isinstance(raw_val, date):
        return raw_val
    txt = str(raw_val).strip()
    if not txt:
        return None

    # Include `reference_year` in the parse format so leap-year dates like "29-Feb" parse accurately.
    for fmt in ("%d-%b", "%d-%B", "%b-%d", "%d %b", "%b %d"):
        try:
            return datetime.strptime(f"{txt} {reference_year}", f"{fmt} %Y").date()
        except ValueError:
            continue

    for iso_fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y"):
        try:
            return datetime.strptime(txt[:10], iso_fmt).date()
        except ValueError:
            continue

    return None


def _extract_vehicle_id_token(raw_hdr: object, valid_vids: list[str]) -> str | None:
    """Extracts a vehicle ID (e.g. `'101'`) from a Row 1 header cell."""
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


def _is_b1_anchored_sheet(ws, valid_vids: list[str]) -> bool:
    """
    Detects whether `ws` uses the B1-anchored layout (Vehicle IDs starting at C1,
    dates in Column B starting at B2).
    """
    c1_vid = _extract_vehicle_id_token(ws.cell(row=1, column=3).value, valid_vids)
    b2_val = ws.cell(row=2, column=2).value
    # Use a leap year (2024) for detection so schedules starting on "29-Feb" are recognized.
    if c1_vid is not None and _parse_excel_date_token(b2_val, 2024) is not None:
        return True
    b1_str = str(ws.cell(row=1, column=2).value or "").strip().lower()
    return b1_str == "date" and c1_vid is not None


def _extract_b1_anchored_sheet(
    ws,
    fleet: list[VehicleSpec],
    cycle_dates: CycleDateConfig,
    canonical_names: dict[str, str],
    first_name_map: dict[str, list[str]],
    day_offset: int = 0,
    allow_leap_year_inference: bool = False,
    preserved_names: dict[str, str] | None = None,
) -> tuple[dict[tuple[int, str, str], tuple[str, str]], dict[str, int], list[date]]:
    """
    Parses the B1-anchored schedule grid:
    - Row 1, Columns C+: Vehicle IDs (2 columns = Solo, 4 columns = 2-Person Crew).
    - Rows 2+, Column B: Dates (`10-Nov`, `11-Nov`, ...).
    Returns `(cell_map, detected_crew_sizes, parsed_dates)`.
    """
    valid_vids = list(
        dict.fromkeys([v.vehicle_id for v in fleet] + TARGET_VEHICLE_ORDER)
    )

    # Group contiguous columns in Row 1 (starting at Column C = 3) by vehicle_id
    vehicle_col_groups: list[tuple[str, list[int]]] = []
    for col_idx in range(3, ws.max_column + 1):
        hdr_val = ws.cell(row=1, column=col_idx).value
        vid = _extract_vehicle_id_token(hdr_val, valid_vids)
        if vid is not None:
            if (
                vehicle_col_groups
                and vehicle_col_groups[-1][0] == vid
                and len(vehicle_col_groups[-1][1]) < 4
            ):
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
    col_to_slot: dict[int, tuple[str, str, str]] = {}
    detected_crew_sizes: dict[str, int] = {}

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

    block_data: dict[tuple[int, str, str], tuple[str, str]] = {}
    parsed_dates: list[date] = []
    ref_year = cycle_dates.week1_start.year

    # Standalone sheets without Control_Panel may contain "29-Feb" while default ref_year is non-leap.
    if allow_leap_year_inference and not calendar.isleap(ref_year):
        for scan_row in range(2, ws.max_row + 1):
            raw_scan = ws.cell(row=scan_row, column=2).value
            if _parse_excel_date_token(raw_scan, ref_year) is None:
                leap_probe = _parse_excel_date_token(raw_scan, 2024)
                if (
                    leap_probe is not None
                    and leap_probe.month == 2
                    and leap_probe.day == 29
                ):
                    while not calendar.isleap(ref_year):
                        ref_year += 1
                    break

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
                raw_cell, base_shf, canonical_names, first_name_map, preserved_names
            )

        rel_idx += 1

    return block_data, detected_crew_sizes, parsed_dates


def import_schedule_from_excel(
    file_source: str | Path | bytes | io.BytesIO,
    base_fleet: list[VehicleSpec] | None = None,
    base_drivers: list[DriverProfile] | None = None,
    base_system_params: SystemConstraintParams | None = None,
    base_cycle_dates: CycleDateConfig | None = None,
    base_config: SolverConfig | None = None,
    *,
    preserved_drivers: Sequence[str] | None = None,
    max_upload_bytes: int = MAX_UPLOAD_BYTES,
    max_uncompressed_bytes: int = MAX_ZIP_UNCOMPRESSED_BYTES,
    max_rows: int = MAX_SHEET_ROWS,
    max_cols: int = MAX_SHEET_COLS,
) -> ScheduleResult:
    """
    Parses a Fleet Hub `.xlsx` workbook back into a `ScheduleResult`.
    Enforces upload size, zip uncompressed size, and row/column caps, loads with `data_only=True`,
    rejects unknown roster drivers and same-day double-bookings, and preserves `crew_size` and
    `two_person_qualified`.
    """
    if isinstance(file_source, bytes):
        raw_bytes = file_source
    elif isinstance(file_source, io.BytesIO):
        file_source.seek(0)
        raw_bytes = file_source.read(max_upload_bytes + 1)
    elif isinstance(file_source, (str, Path)):
        path_obj = Path(file_source)
        if path_obj.stat().st_size > max_upload_bytes:
            raise ValueError(
                f"Uploaded Excel file exceeds maximum allowed size ({max_upload_bytes} bytes)."
            )
        with path_obj.open("rb") as fh:
            raw_bytes = fh.read(max_upload_bytes + 1)
    else:
        raise TypeError(f"Unsupported file_source type: {type(file_source).__name__}")

    _validate_xlsx_bytes(
        raw_bytes,
        max_upload_bytes=max_upload_bytes,
        max_uncompressed_bytes=max_uncompressed_bytes,
    )
    wb_ro = openpyxl.load_workbook(
        io.BytesIO(raw_bytes), read_only=True, data_only=True
    )
    try:
        _validate_workbook_dimensions(wb_ro, max_rows=max_rows, max_cols=max_cols)
    finally:
        wb_ro.close()
    wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), data_only=True)
    _validate_workbook_dimensions(wb, max_rows=max_rows, max_cols=max_cols)

    fleet = [
        VehicleSpec(
            vehicle_id=v.vehicle_id,
            status=v.status,
            shifts_per_day=v.shifts_per_day,
            grounded_from_day_idx=v.grounded_from_day_idx,
            crew_size=v.crew_size,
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
            two_person_qualified=d.two_person_qualified,
            is_fill_in=d.is_fill_in,
            hard_min_wkly=d.hard_min_wkly,
        )
        for d in (base_drivers or get_default_drivers())
    ]
    system_params = base_system_params or SystemConstraintParams()
    cycle_dates = base_cycle_dates or CycleDateConfig()
    config = base_config or SolverConfig()

    control_panel_defined_start = False
    workbook_preserved_names: dict[str, str] = {}

    def _register_preserved_driver(raw_name: object) -> None:
        if raw_name is None:
            return
        cleaned = str(raw_name).strip().lstrip("'").strip()
        if not cleaned:
            return
        norm = normalize_driver_name(cleaned)
        if not norm or is_synthetic_slot_status(norm):
            return
        workbook_preserved_names.setdefault(norm.lower(), norm)

    for extra_drv in preserved_drivers or ():
        _register_preserved_driver(extra_drv)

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
            except (ValueError, TypeError) as exc:
                logger.warning(
                    "Ignoring unparseable Control_Panel week1_start %r: %s",
                    raw_start,
                    exc,
                )

        fleet_by_id = {v.vehicle_id: v for v in fleet}
        cp_fleet_order: list[VehicleSpec] = []
        for r_idx in range(6, ws_cp.max_row + 1):
            vid_cell = ws_cp.cell(row=r_idx, column=1).value
            if vid_cell is None:
                break
            vid_str = str(vid_cell).strip()
            if not vid_str or vid_str.lower().startswith("total required"):
                break
            st_cell = ws_cp.cell(row=r_idx, column=2).value
            shf_cell = ws_cp.cell(row=r_idx, column=3).value
            status_val = (
                "Active"
                if str(st_cell or "Active").strip().lower() == "active"
                else "Grounded"
            )
            shifts_val = (
                int(str(shf_cell).strip())
                if str(shf_cell or "").strip().isdigit()
                else 2
            )
            if vid_str in fleet_by_id:
                v_obj = fleet_by_id[vid_str]
                v_obj.status = status_val
                v_obj.shifts_per_day = shifts_val
            else:
                v_obj = VehicleSpec(
                    vehicle_id=vid_str, status=status_val, shifts_per_day=shifts_val
                )
            cp_fleet_order.append(v_obj)
        if cp_fleet_order:
            fleet = cp_fleet_order

        # Locate the dynamic Driver Roster table header row (supports >7 vehicles)
        driver_header_row = 16
        for r_scan in range(10, ws_cp.max_row + 1):
            hdr_val = str(ws_cp.cell(row=r_scan, column=1).value or "").strip().lower()
            if hdr_val == "driver name":
                driver_header_row = r_scan
                break

        hard_min_col: int | None = None
        for c_scan in range(1, (ws_cp.max_column or 0) + 1):
            c_hdr = (
                str(ws_cp.cell(row=driver_header_row, column=c_scan).value or "")
                .strip()
                .lower()
                .replace("_", " ")
            )
            if "hard" in c_hdr and ("floor" in c_hdr or "min" in c_hdr):
                hard_min_col = c_scan
                break

        drv_by_name = {d.name.lower(): d for d in drivers}
        for r_idx in range(driver_header_row + 1, ws_cp.max_row + 1):
            d_name_val = ws_cp.cell(row=r_idx, column=1).value
            if not d_name_val:
                break
            d_key = str(d_name_val).strip().lower()
            if d_key.startswith("total scheduled"):
                break
            if d_key in drv_by_name:
                prof = drv_by_name[d_key]
                min_w = ws_cp.cell(row=r_idx, column=5).value
                max_w = ws_cp.cell(row=r_idx, column=6).value
                t_2wk = ws_cp.cell(row=r_idx, column=7).value
                if isinstance(min_w, (int, float)) and not isinstance(min_w, bool):
                    prof.min_wkly = max(0, int(min_w))
                if isinstance(max_w, (int, float)) and not isinstance(max_w, bool):
                    prof.max_wkly = max(0, int(max_w))
                if isinstance(t_2wk, (int, float)) and not isinstance(t_2wk, bool):
                    prof.target_2wk = max(0, int(t_2wk))
                parsed_hm: int | None = None
                if hard_min_col is not None:
                    raw_hm = ws_cp.cell(row=r_idx, column=hard_min_col).value
                    if isinstance(raw_hm, (int, float)) and not isinstance(
                        raw_hm, bool
                    ):
                        parsed_hm = int(raw_hm)
                    elif isinstance(raw_hm, str) and raw_hm.strip():
                        try:
                            parsed_hm = int(float(raw_hm.strip()))
                        except ValueError:
                            parsed_hm = None
                effective_hm = (
                    parsed_hm if parsed_hm is not None else int(prof.hard_min_wkly)
                )
                prof.hard_min_wkly = max(
                    0, min(effective_hm, max(0, int(prof.min_wkly)))
                )
            else:
                # Register preserved former schedule drivers listed on Control_Panel
                _register_preserved_driver(d_name_val)

    # Also recognize individual driver tabs in exported workbooks as preserved schedule drivers
    for sheet_title in wb.sheetnames:
        if sheet_title in _MASTER_SCHEDULE_SHEET_TITLES:
            continue
        ws_tab = wb[sheet_title]
        a1_val = str(ws_tab.cell(row=1, column=1).value or "").strip()
        if a1_val.startswith("Individual Schedule:"):
            _register_preserved_driver(a1_val.split(":", 1)[1])

    active_lower = {d.name.strip().lower() for d in drivers}
    preserved_names = {
        low: canon
        for low, canon in workbook_preserved_names.items()
        if low not in active_lower
    }
    canonical_names, first_name_map = _build_driver_lookup_maps(
        drivers, preserved_names=preserved_names
    )
    valid_vids = list(
        dict.fromkeys([v.vehicle_id for v in fleet] + TARGET_VEHICLE_ORDER)
    )

    def _extract_legacy_block_from_sheet(
        ws, start_row: int, day_offset: int
    ) -> dict[tuple[int, str, str], tuple[str, str]]:
        """Fallback parser for legacy 2-row-per-day Column A master schedule blocks."""
        block_data: dict[tuple[int, str, str], tuple[str, str]] = {}
        col_to_vid: dict[int, str] = {}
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
                    am_raw, "Morning", canonical_names, first_name_map, preserved_names
                )
                block_data[(day_idx, v_id, "Afternoon")] = _clean_driver_cell(
                    pm_raw,
                    "Afternoon",
                    canonical_names,
                    first_name_map,
                    preserved_names,
                )
        return block_data

    detected_crew_sizes: dict[str, int] = {}
    parsed_sheet_dates: list[date] = []

    weekly_cells: dict[tuple[int, str, str], tuple[str, str]] = {}
    if "Week 1 Master" in wb.sheetnames:
        ws_w1 = wb["Week 1 Master"]
        if _is_b1_anchored_sheet(ws_w1, valid_vids):
            b_data, c_sizes, p_dates = _extract_b1_anchored_sheet(
                ws_w1,
                fleet,
                cycle_dates,
                canonical_names,
                first_name_map,
                day_offset=0,
                allow_leap_year_inference=not control_panel_defined_start,
                preserved_names=preserved_names,
            )
            weekly_cells.update(b_data)
            detected_crew_sizes.update(c_sizes)
            if p_dates and not parsed_sheet_dates:
                parsed_sheet_dates = p_dates
        else:
            weekly_cells.update(
                _extract_legacy_block_from_sheet(ws_w1, start_row=1, day_offset=0)
            )

    if "Week 2 Master" in wb.sheetnames:
        ws_w2 = wb["Week 2 Master"]
        if _is_b1_anchored_sheet(ws_w2, valid_vids):
            b_data, c_sizes, _ = _extract_b1_anchored_sheet(
                ws_w2,
                fleet,
                cycle_dates,
                canonical_names,
                first_name_map,
                day_offset=7,
                allow_leap_year_inference=not control_panel_defined_start,
                preserved_names=preserved_names,
            )
            weekly_cells.update(b_data)
            detected_crew_sizes.update(c_sizes)
        else:
            weekly_cells.update(
                _extract_legacy_block_from_sheet(ws_w2, start_row=1, day_offset=7)
            )

    two_week_cells: dict[tuple[int, str, str], tuple[str, str]] = {}
    if "2-Week Master Schedule" in wb.sheetnames:
        ws_2wk = wb["2-Week Master Schedule"]
        if _is_b1_anchored_sheet(ws_2wk, valid_vids):
            b_data, c_sizes, p_dates = _extract_b1_anchored_sheet(
                ws_2wk,
                fleet,
                cycle_dates,
                canonical_names,
                first_name_map,
                day_offset=0,
                allow_leap_year_inference=not control_panel_defined_start,
                preserved_names=preserved_names,
            )
            two_week_cells.update(b_data)
            detected_crew_sizes.update(c_sizes)
            if p_dates:
                parsed_sheet_dates = p_dates
        else:
            two_week_cells.update(
                _extract_legacy_block_from_sheet(ws_2wk, start_row=1, day_offset=0)
            )
            w2_header_row = 17
            for r_scan in range(15, 22):
                val = str(ws_2wk.cell(row=r_scan, column=1).value or "").strip()
                if val.lower() == "day":
                    w2_header_row = r_scan
                    break
            two_week_cells.update(
                _extract_legacy_block_from_sheet(
                    ws_2wk, start_row=w2_header_row, day_offset=7
                )
            )

    # Support standalone external workbooks where neither '2-Week Master Schedule' nor 'Week 1 Master' is named
    if not two_week_cells and not weekly_cells:
        for candidate_name in wb.sheetnames:
            if candidate_name in IGNORED_IMPORT_SHEETS:
                continue
            ws_cand = wb[candidate_name]
            if _is_b1_anchored_sheet(ws_cand, valid_vids):
                b_data, c_sizes, p_dates = _extract_b1_anchored_sheet(
                    ws_cand,
                    fleet,
                    cycle_dates,
                    canonical_names,
                    first_name_map,
                    day_offset=0,
                    allow_leap_year_inference=not control_panel_defined_start,
                    preserved_names=preserved_names,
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

    # Synchronize fleet list with detected vehicles (supporting >7 vehicles as well)
    if detected_crew_sizes:
        existing_by_id = {v.vehicle_id: v for v in fleet}
        rebuilt_fleet: list[VehicleSpec] = []
        seen_vids: set[str] = set()
        for vid in TARGET_VEHICLE_ORDER:
            if vid in existing_by_id:
                v_obj = existing_by_id[vid]
            elif vid in detected_crew_sizes:
                v_obj = VehicleSpec(vehicle_id=vid, status="Active", shifts_per_day=2)
            else:
                continue
            _set_vehicle_crew_size_attr(
                v_obj, detected_crew_sizes.get(vid, v_obj.crew_size)
            )
            rebuilt_fleet.append(v_obj)
            seen_vids.add(vid)
        for v_obj in fleet:
            if v_obj.vehicle_id not in seen_vids:
                _set_vehicle_crew_size_attr(
                    v_obj, detected_crew_sizes.get(v_obj.vehicle_id, v_obj.crew_size)
                )
                rebuilt_fleet.append(v_obj)
                seen_vids.add(v_obj.vehicle_id)
        for vid, c_sz in detected_crew_sizes.items():
            if vid not in seen_vids:
                v_obj = VehicleSpec(
                    vehicle_id=vid, status="Active", shifts_per_day=2, crew_size=c_sz
                )
                rebuilt_fleet.append(v_obj)
                seen_vids.add(vid)
        if rebuilt_fleet:
            fleet = rebuilt_fleet

    merged_cells: dict[tuple[int, str, str], tuple[str, str]] = {}
    all_keys = set(weekly_cells.keys()) | set(two_week_cells.keys())
    for key in sorted(all_keys):
        if key in two_week_cells:
            merged_cells[key] = two_week_cells[key]
        else:
            merged_cells[key] = weekly_cells[key]

    dynamic_labels = cycle_dates.day_labels
    assignments: list[AssignmentRecord] = []
    grid_lookup: dict[tuple[int, str, str], str] = {}
    driver_lookup: dict[tuple[str, int], tuple[str, str]] = {
        (d.name, day_idx): ("OFF", "—")
        for d in drivers
        for day_idx in range(cycle_dates.cycle_length_days)
    }
    initialized_lookup_drivers: set[str] = {d.name for d in drivers}

    def _ensure_import_driver_lookup(d_name: str) -> None:
        if d_name not in initialized_lookup_drivers:
            for d_i in range(cycle_dates.cycle_length_days):
                driver_lookup.setdefault((d_name, d_i), ("OFF", "—"))
            initialized_lookup_drivers.add(d_name)

    for day_idx, week_num, day_label, iso_date in dynamic_labels:
        for v_spec in fleet:
            v_id = v_spec.vehicle_id
            crew_sz = detected_crew_sizes.get(v_id, v_spec.crew_size)
            shift_keys = (
                [
                    "Morning",
                    f"Morning{SEAT_2_SUFFIX}",
                    "Afternoon",
                    f"Afternoon{SEAT_2_SUFFIX}",
                ]
                if crew_sz >= 2
                else ["Morning", "Afternoon"]
            )
            for shf_key in shift_keys:
                base_shf = "Morning" if shf_key.startswith("Morning") else "Afternoon"
                state, drv_name = merged_cells.get(
                    (day_idx, v_id, shf_key), ("OPEN", "OPEN (Unfilled)")
                )
                if state == "GROUNDED":
                    grid_lookup[(day_idx, v_id, shf_key)] = "GROUNDED"
                elif state == "OPEN":
                    grid_lookup[(day_idx, v_id, shf_key)] = "OPEN (Unfilled)"
                elif state == "CALLED_OUT":
                    grid_lookup[(day_idx, v_id, shf_key)] = drv_name
                    co_drv = _extract_called_out_driver(drv_name)
                    if co_drv:
                        _ensure_import_driver_lookup(co_drv)
                        existing_entry = driver_lookup.get(
                            (co_drv, day_idx), ("OFF", "—")
                        )
                        if not is_worked_driver_lookup_entry(existing_entry):
                            driver_lookup[(co_drv, day_idx)] = (
                                f"CALLED OUT ({base_shf})",
                                v_id,
                            )
                else:
                    _ensure_import_driver_lookup(drv_name)
                    existing_entry = driver_lookup.get(
                        (drv_name, day_idx), ("OFF", "—")
                    )
                    if is_worked_driver_lookup_entry(existing_entry):
                        raise ValueError(
                            f"Double-booking detected in uploaded schedule: driver {drv_name!r} "
                            f"is assigned multiple shifts on day {day_idx} ({iso_date})."
                        )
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
        crew_sz = detected_crew_sizes.get(v_id, v_spec.crew_size)
        shift_keys = (
            [
                "Morning",
                f"Morning{SEAT_2_SUFFIX}",
                "Afternoon",
                f"Afternoon{SEAT_2_SUFFIX}",
            ]
            if crew_sz >= 2
            else ["Morning", "Afternoon"]
        )
        active_days = [
            t
            for t in range(cycle_dates.cycle_length_days)
            if any(
                grid_lookup.get((t, v_id, s)) not in ("GROUNDED", None)
                for s in shift_keys
            )
        ]
        if not active_days:
            v_spec.status = "Grounded"
            v_spec.grounded_from_day_idx = None
        elif len(active_days) < cycle_dates.cycle_length_days:
            last_act = max(active_days)
            if last_act < cycle_dates.cycle_length_days - 1 and active_days == list(
                range(last_act + 1)
            ):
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
