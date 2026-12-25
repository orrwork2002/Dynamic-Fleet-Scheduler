"""Tests for Task 11: Excel import/export security, leap-year/9-van round-trip & RFC 5545 .ics export."""

from __future__ import annotations

import io
import zipfile
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import patch

import openpyxl  # type: ignore[import-untyped]
import pytest
import streamlit as st
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import StaticPool

import src.calendar_export as cal_export
import src.database as db_mod
from src.auth import (
    ROLE_DRIVER,
    ROLE_MANAGER,
    ROLE_UNAUTHENTICATED,
    AuthContext,
    AuthorizationError,
)
from src.calendar_export import (
    _build_google_calendar_event_Links,
    _generate_driver_ics_calendar,
)
from src.database import Base, DriverProfileORM, run_async
from src.excel_exporter import (
    _export_schedule_to_excel_crew_aware,
    export_schedule_to_excel,
)
from src.excel_importer import (
    import_control_panel_csv,
    import_schedule_from_excel,
)
from src.history_store import save_persistent_app_state
from src.models import (
    SEAT_2_SUFFIX,
    SHIFT_TIME_WINDOWS,
    AssignmentRecord,
    CycleDateConfig,
    DriverProfile,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
)
from src.schedule_manager import _apply_imported_excel_schedule
from src.serialization import _deserialize_schedule_result, _serialize_schedule_result
from tests.conftest import AttrDict

_MANAGER_CTX = AuthContext(role=ROLE_MANAGER, manager_email="mgr@example.com")


def _make_driver(
    name: str,
    *,
    shift_type: str = "Morning",
    available_weekdays: list[int] | None = None,
    two_person_qualified: bool = False,
    is_fill_in: bool = False,
    custom_notes: str = "",
) -> DriverProfile:
    wkdays = (
        available_weekdays if available_weekdays is not None else [0, 1, 2, 3, 4, 5, 6]
    )
    return DriverProfile(
        name=name,
        shift_type=shift_type,
        status="Active",
        avail_days_per_wk=len(wkdays),
        min_wkly=0,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
        available_weekdays=wkdays,
        two_person_qualified=two_person_qualified,
        is_fill_in=is_fill_in,
        custom_notes=custom_notes,
    )


def _make_schedule(
    *,
    week1_start: date = date(2026, 10, 25),
    cycle_length_days: int = 14,
    fleet: list[VehicleSpec] | None = None,
    drivers: list[DriverProfile] | None = None,
    assignments: list[AssignmentRecord] | None = None,
    grid_lookup: dict[tuple[int, str, str], str] | None = None,
    driver_lookup: dict[tuple[str, int], tuple[str, str]] | None = None,
) -> ScheduleResult:
    v_list = (
        fleet
        if fleet is not None
        else [
            VehicleSpec(
                vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1
            ),
            VehicleSpec(
                vehicle_id="102", status="Active", shifts_per_day=2, crew_size=1
            ),
        ]
    )
    d_list = (
        drivers
        if drivers is not None
        else [
            _make_driver("Alex", shift_type="Morning"),
            _make_driver("Jordan", shift_type="Afternoon"),
        ]
    )
    return ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.1,
        fleet=v_list,
        system_params=SystemConstraintParams(),
        cycle_dates=CycleDateConfig(
            week1_start=week1_start, cycle_length_days=cycle_length_days
        ),
        driver_profiles=d_list,
        assignments=assignments or [],
        grid_lookup=grid_lookup or {},
        driver_lookup=driver_lookup or {},
        config=SolverConfig(),
    )


# ==============================================================================
# 1. EXCEL IMPORTER SECURITY: ZIP-BOMB, DIMENSION CAPS, PATH VS STR & VALIDATION
# ==============================================================================


def test_import_rejects_oversized_upload_and_zip_bomb() -> None:
    """Oversized uploads and high-compression zip bombs are rejected before openpyxl opens them."""
    with pytest.raises(ValueError, match="maximum allowed size"):
        import_schedule_from_excel(b"PK\x03\x04" + b"0" * 512, max_upload_bytes=128)

    # Create a tiny compressed zip whose uncompressed entry exceeds max_uncompressed_bytes
    bomb_buf = io.BytesIO()
    with zipfile.ZipFile(bomb_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/worksheets/sheet1.xml", "A" * 50_000)
    bomb_bytes = bomb_buf.getvalue()
    assert len(bomb_bytes) < 1000

    with pytest.raises(ValueError, match="uncompressed size"):
        import_schedule_from_excel(bomb_bytes, max_uncompressed_bytes=4096)


def test_import_rejects_excessive_worksheet_dimensions() -> None:
    """Worksheets exceeding max_rows or max_cols are rejected."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "2-Week Master Schedule"
    ws.cell(row=1, column=2, value="Date")
    ws.cell(row=1, column=3, value=101)
    ws.cell(row=60, column=2, value="25-Oct")
    buf = io.BytesIO()
    wb.save(buf)

    with pytest.raises(ValueError, match="maximum dimensions"):
        import_schedule_from_excel(buf.getvalue(), max_rows=50, max_cols=50)


def test_import_rejects_unknown_driver_and_double_booking() -> None:
    """Unknown roster drivers and same-day double-bookings raise ValueError."""
    drivers = [_make_driver("Alex"), _make_driver("Jordan", shift_type="Afternoon")]
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1),
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=1),
    ]

    # Case 1: Unknown driver
    wb_unk = openpyxl.Workbook()
    ws = wb_unk.active
    ws.title = "2-Week Master Schedule"
    ws.cell(row=1, column=2, value="Date")
    ws.cell(row=1, column=3, value=101)
    ws.cell(row=1, column=4, value=101)
    ws.cell(row=2, column=2, value="25-Oct")
    ws.cell(row=2, column=3, value="GhostDriver")
    buf_unk = io.BytesIO()
    wb_unk.save(buf_unk)

    with pytest.raises(ValueError, match="Unknown driver"):
        import_schedule_from_excel(
            buf_unk.getvalue(), base_fleet=fleet, base_drivers=drivers
        )

    # Case 2: Same-day double-booking (Alex assigned to both Van 101 and Van 102 on Day 0)
    wb_dup = openpyxl.Workbook()
    ws2 = wb_dup.active
    ws2.title = "2-Week Master Schedule"
    ws2.cell(row=1, column=2, value="Date")
    ws2.cell(row=1, column=3, value=101)
    ws2.cell(row=1, column=4, value=101)
    ws2.cell(row=1, column=5, value=102)
    ws2.cell(row=1, column=6, value=102)
    ws2.cell(row=2, column=2, value="25-Oct")
    ws2.cell(row=2, column=3, value="Alex")
    ws2.cell(row=2, column=5, value="Alex")
    buf_dup = io.BytesIO()
    wb_dup.save(buf_dup)

    with pytest.raises(ValueError, match="Double-booking"):
        import_schedule_from_excel(
            buf_dup.getvalue(), base_fleet=fleet, base_drivers=drivers
        )


def test_import_control_panel_csv_separates_path_from_raw_str(tmp_path: Path) -> None:
    """Passing a `str` never probes disk; passing a `Path` reads the CSV file."""
    csv_text = (
        "1. Active Fleet\n"
        "Vehicle ID;Status;Shifts/Day\n"
        "101;Active;2\n"
        "4. Driver Roster\n"
        "Driver Name;Shift Type;Status;Avail;Min;Max;Target;W1;W2\n"
        "Alex;Morning;Active;5;3;5;8;4;4\n"
    )
    csv_file = tmp_path / "control_panel.csv"
    csv_file.write_text(csv_text, encoding="utf-8")

    # Path reads the file from disk
    fleet_path, drivers_path = import_control_panel_csv(csv_file)
    assert [v.vehicle_id for v in fleet_path] == ["101"]
    assert [d.name for d in drivers_path] == ["Alex"]

    # Passing the filesystem path as a plain `str` treats it as raw CSV text (does NOT read file)
    fleet_str, _ = import_control_panel_csv(str(csv_file))
    assert (
        len(fleet_str) == 7
    )  # fell back to default fleet because raw path string had no rows


def test_import_rejects_oversized_path_via_stat_and_spoofed_zip_header(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Oversized Path inputs fail via stat() before reading into RAM, and spoofed ZIP headers fail streaming."""
    oversized_xlsx = tmp_path / "huge.xlsx"
    oversized_xlsx.write_bytes(b"PK\x03\x04" + b"0" * 512)
    oversized_csv = tmp_path / "huge.csv"
    oversized_csv.write_bytes(b"A" * 512)

    orig_open = Path.open

    def _forbid_open(self: Path, *args: object, **kwargs: object) -> object:
        if self in (oversized_xlsx, oversized_csv):
            raise AssertionError(
                "Oversized file should be rejected via stat() before open()"
            )
        return orig_open(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "open", _forbid_open)
    with pytest.raises(ValueError, match="maximum allowed size"):
        import_schedule_from_excel(oversized_xlsx, max_upload_bytes=128)
    with pytest.raises(ValueError, match="maximum allowed size"):
        import_control_panel_csv(oversized_csv, max_upload_bytes=128)
    monkeypatch.setattr(Path, "open", orig_open)

    # Build a valid compressed zip then spoof info.file_size to 1 byte in-memory.
    bomb_buf = io.BytesIO()
    with zipfile.ZipFile(bomb_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/worksheets/sheet1.xml", "A" * 50_000)
    bomb_bytes = bomb_buf.getvalue()

    orig_infolist = zipfile.ZipFile.infolist

    def _spoofed_infolist(self: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
        infos = orig_infolist(self)
        for info in infos:
            info.file_size = 1
        return infos

    monkeypatch.setattr(zipfile.ZipFile, "infolist", _spoofed_infolist)
    with pytest.raises(ValueError, match="uncompressed size|Invalid \\.xlsx archive"):
        import_schedule_from_excel(bomb_bytes, max_uncompressed_bytes=4096)

    # Even if a spoofed stream bypasses CRC checks, the streaming byte counter stops at the cap.
    monkeypatch.setattr(
        zipfile.ZipFile,
        "open",
        lambda _self, _info, _mode="r": io.BytesIO(b"A" * 10_000),
    )
    with pytest.raises(ValueError, match="uncompressed size"):
        import_schedule_from_excel(bomb_bytes, max_uncompressed_bytes=4096)


def test_import_standalone_feb29_infers_leap_year_and_populates_called_out_driver_lookup() -> (
    None
):
    """Standalone sheet without Control_Panel infers a leap year for 29-Feb and populates called-out driver_lookup."""
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1)
    ]
    drivers = [
        _make_driver("Alex Rivera", shift_type="Morning"),
        _make_driver("Jordan", shift_type="Afternoon"),
    ]
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Standalone_Sheet"
    ws.cell(row=1, column=2, value="Date")
    ws.cell(row=1, column=3, value=101)
    ws.cell(row=1, column=4, value=101)
    ws.cell(row=2, column=2, value="28-Feb")
    ws.cell(row=2, column=3, value="CALLED OUT: Alex")
    ws.cell(row=2, column=4, value="Jordan")
    ws.cell(row=3, column=2, value="29-Feb")
    ws.cell(row=3, column=3, value="Alex")
    ws.cell(row=3, column=4, value="Jordan")
    buf = io.BytesIO()
    wb.save(buf)

    # Non-leap base_cycle_dates (2026) without Control_Panel must infer leap year 2028.
    imported = import_schedule_from_excel(
        buf.getvalue(),
        base_fleet=fleet,
        base_drivers=drivers,
        base_cycle_dates=CycleDateConfig(
            week1_start=date(2026, 2, 1), cycle_length_days=14
        ),
    )
    assert imported.cycle_dates.week1_start == date(2028, 2, 28)
    assert imported.cycle_dates.day_labels[1][3] == "2028-02-29"
    assert imported.grid_lookup[(0, "101", "Morning")] == "CALLED OUT: Alex Rivera"
    assert imported.driver_lookup[("Alex Rivera", 0)] == ("CALLED OUT (Morning)", "101")
    assert imported.driver_lookup[("Alex Rivera", 1)] == ("Morning", "101")


# ==============================================================================
# 2. EXCEL EXPORTER SECURITY: FORMULA INJECTION & WORKSHEET TITLE SANITIZATION
# ==============================================================================


def test_export_neutralizes_formula_injection_and_sanitizes_sheet_titles() -> None:
    """Leading =, +, -, @, \\t, \\r are neutralized while intentional formulas remain intact."""
    evil_drivers = [
        _make_driver("=CMD|'/C calc'!A0", custom_notes='+HYPERLINK("http://evil")'),
        _make_driver("@SUM(1+1)", shift_type="Afternoon"),
        _make_driver("-2+3", shift_type="Morning"),
        _make_driver("Bad:Name/With*[Chars]?12345678901234567890"),
    ]
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1),
    ]
    sched = _make_schedule(
        fleet=fleet,
        drivers=evil_drivers,
        grid_lookup={
            (0, "101", "Morning"): "=CMD|'/C calc'!A0",
            (0, "101", "Afternoon"): "@SUM(1+1)",
        },
        driver_lookup={
            ("=CMD|'/C calc'!A0", 0): ("Morning", "101"),
            ("@SUM(1+1)", 0): ("Afternoon", "101"),
        },
    )

    xlsx_bytes = export_schedule_to_excel(sched, auth_context=_MANAGER_CTX)
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=False)

    # Worksheet titles are <=31 chars and have no forbidden characters
    for name in wb.sheetnames:
        assert len(name) <= 31
        assert not any(ch in name for ch in r"[]:*?/\\")

    # Control_Panel neutralizes injected driver names/notes but keeps real SUM/IF formulas
    ws_cp = wb["Control_Panel"]
    assert ws_cp["D13"].value == "=SUM(D6:D6)" or str(ws_cp["D7"].value).startswith(
        "=SUM("
    )
    driver_cells = [
        str(ws_cp.cell(row=r, column=1).value or "")
        for r in range(1, ws_cp.max_row + 1)
    ]
    assert any(val.startswith("'=CMD") for val in driver_cells)
    assert any(val.startswith("'@SUM") for val in driver_cells)
    assert any(val.startswith("'-2+3") for val in driver_cells)

    # Master schedule neutralizes leading formula prefixes on driver cells
    ws_master = wb["2-Week Master Schedule"]
    assert str(ws_master["C2"].value).startswith("'=CMD")
    assert str(ws_master["D2"].value).startswith("'@SUM")


# ==============================================================================
# 3. LEAP-YEAR (FEB 29), >7 VEHICLES, CREW SIZE & SHORT CYCLE ROUND-TRIP
# ==============================================================================


def test_feb29_leap_year_and_nine_vehicle_crew_round_trip() -> None:
    """Feb 29 leap year, 9 vehicles (>7), crew_size=2, and two_person_qualified round-trip cleanly."""
    fleet = [
        VehicleSpec(
            vehicle_id=str(101 + i),
            status="Active",
            shifts_per_day=2,
            crew_size=(2 if i == 0 else 1),
        )
        for i in range(9)
    ]
    drivers = [
        _make_driver("Alex", shift_type="Morning", two_person_qualified=True),
        _make_driver("Jordan", shift_type="Morning", two_person_qualified=True),
        _make_driver("Morgan", shift_type="Afternoon", two_person_qualified=True),
    ]
    # 2028 is a leap year: week1_start=2028-02-27 -> day_idx 2 is 2028-02-29
    sched = _make_schedule(
        week1_start=date(2028, 2, 27),
        fleet=fleet,
        drivers=drivers,
        grid_lookup={
            (2, "101", "Morning"): "Alex",
            (2, "101", f"Morning{SEAT_2_SUFFIX}"): "Jordan",
            (2, "109", "Afternoon"): "Morgan",
        },
        driver_lookup={
            ("Alex", 2): ("Morning", "101"),
            ("Jordan", 2): (f"Morning{SEAT_2_SUFFIX}", "101"),
            ("Morgan", 2): ("Afternoon", "109"),
        },
    )

    xlsx_bytes = export_schedule_to_excel(sched, auth_context=_MANAGER_CTX)
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=False)
    ws_cp = wb["Control_Panel"]
    # Dynamic fleet total row for 9 vehicles: rows 6..14 -> total at row 15
    assert ws_cp["A15"].value == "Total Required Shifts"
    assert ws_cp["D15"].value == "=SUM(D6:D14)"
    # Crew size 2 multiplied into Van 101 demand formula
    assert "*2" in str(ws_cp["D6"].value)
    assert "*2" in str(ws_cp["E6"].value)

    # Round-trip import preserves Feb 29, all 9 vehicles, crew_size=2, and two_person_qualified
    reimported = import_schedule_from_excel(
        xlsx_bytes, base_fleet=fleet, base_drivers=drivers
    )
    assert reimported.cycle_dates.week1_start == date(2028, 2, 27)
    assert reimported.cycle_dates.day_labels[2][3] == "2028-02-29"
    assert len(reimported.fleet) == 9
    van_101 = next(v for v in reimported.fleet if v.vehicle_id == "101")
    assert van_101.crew_size == 2
    assert reimported.grid_lookup[(2, "101", "Morning")] == "Alex"
    assert reimported.grid_lookup[(2, "101", f"Morning{SEAT_2_SUFFIX}")] == "Jordan"
    assert reimported.grid_lookup[(2, "109", "Afternoon")] == "Morgan"
    alex_prof = next(d for d in reimported.driver_profiles if d.name == "Alex")
    assert alex_prof.two_person_qualified is True


def test_export_non_sunday_weekdays_called_out_and_short_cycle() -> None:
    """Non-Sunday cycles compute calendar weekdays accurately, exclude called-outs, and support <14 days."""
    # 2026-10-28 is a Wednesday (Sun=0, Mon=1, Tue=2, Wed=3)
    drivers = [
        _make_driver("WedOnly", available_weekdays=[3]),
        _make_driver("SunOnly", available_weekdays=[0]),
    ]
    sched = _make_schedule(
        week1_start=date(2026, 10, 28),
        cycle_length_days=7,
        drivers=drivers,
        driver_lookup={
            ("WedOnly", 0): ("OFF", "—"),
            ("WedOnly", 1): ("CALLED OUT (Morning)", "101"),
            ("SunOnly", 0): ("OFF", "—"),
        },
    )

    xlsx_bytes = export_schedule_to_excel(sched, auth_context=_MANAGER_CTX)
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=False)
    assert "Week 2 Master" not in wb.sheetnames

    # WedOnly is available on Wed (Day 0 -> "Day Off") and called out on Day 1 ("Called Out")
    assert wb["WedOnly"]["F5"].value == "Day Off"
    assert wb["WedOnly"]["F6"].value == "Called Out"
    # SunOnly is NOT available on Wed (Day 0 -> "Unavailable (Off)")
    assert wb["SunOnly"]["F5"].value == "Unavailable (Off)"

    # Control_Panel W1 actual count excludes called-out shift (0, not 1)
    ws_cp = wb["Control_Panel"]
    wed_row = next(
        r
        for r in range(1, ws_cp.max_row + 1)
        if ws_cp.cell(row=r, column=1).value == "WedOnly"
    )
    assert ws_cp.cell(row=wed_row, column=8).value == 0


def test_export_schedule_to_excel_enforces_manager_rbac_all_roles() -> None:
    """Excel exports reject unauthenticated and Driver roles server-side and allow Dispatch Managers."""
    sched = _make_schedule(
        drivers=[_make_driver("Alex")],
        grid_lookup={(0, "101", "Morning"): "Alex"},
        driver_lookup={("Alex", 0): ("Morning", "101")},
    )
    denied_contexts = [
        AuthContext(role=ROLE_UNAUTHENTICATED),
        AuthContext(role=ROLE_DRIVER, passcode_verified=True, passcode_version=1),
        AuthContext(
            role=ROLE_DRIVER,
            passcode_verified=True,
            passcode_version=1,
            driver_name="Alex",
            driver_pin_verified=True,
            driver_pin_version=1,
        ),
    ]
    for ctx in denied_contexts:
        with pytest.raises(AuthorizationError):
            export_schedule_to_excel(sched, auth_context=ctx)
        with pytest.raises(AuthorizationError):
            _export_schedule_to_excel_crew_aware(sched, auth_context=ctx)

    mgr_bytes = export_schedule_to_excel(sched, auth_context=_MANAGER_CTX)
    crew_bytes = _export_schedule_to_excel_crew_aware(sched, auth_context=_MANAGER_CTX)
    assert mgr_bytes[:2] == b"PK"
    assert crew_bytes[:2] == b"PK"


def test_export_empty_roster_avoids_circular_sum_and_sanitizes_31_char_sheet_titles() -> (
    None
):
    """Empty rosters emit literal 0 totals (no circular =SUM) and 31-char titles strip trailing apostrophes/control chars."""
    empty_sched = _make_schedule(fleet=[], drivers=[])
    empty_bytes = export_schedule_to_excel(empty_sched, auth_context=_MANAGER_CTX)
    wb_empty = openpyxl.load_workbook(io.BytesIO(empty_bytes), data_only=False)
    ws_cp = wb_empty["Control_Panel"]

    fleet_total_row = next(
        r
        for r in range(1, ws_cp.max_row + 1)
        if ws_cp.cell(row=r, column=1).value == "Total Required Shifts"
    )
    assert ws_cp.cell(row=fleet_total_row, column=4).value == 0
    assert ws_cp.cell(row=fleet_total_row, column=5).value == 0

    driver_total_row = next(
        r
        for r in range(1, ws_cp.max_row + 1)
        if ws_cp.cell(row=r, column=1).value == "Total Scheduled Shifts"
    )
    for col_idx in (7, 8, 9, 10, 11):
        val = ws_cp.cell(row=driver_total_row, column=col_idx).value
        assert val == 0
        assert not (isinstance(val, str) and val.startswith("=SUM("))

    # 31-char truncation landing on an apostrophe or containing control characters must be stripped.
    tricky_drivers = [
        _make_driver("A" * 30 + "'rest_of_name"),
        _make_driver("B\x00\x07\x1f\x7f" + "C" * 30 + "'tail"),
        _make_driver("'''\x00\n\t'''"),
    ]
    tricky_sched = _make_schedule(drivers=tricky_drivers)
    tricky_bytes = export_schedule_to_excel(tricky_sched, auth_context=_MANAGER_CTX)
    wb_tricky = openpyxl.load_workbook(io.BytesIO(tricky_bytes), data_only=False)
    for title in wb_tricky.sheetnames:
        assert len(title) <= 31
        assert not title.startswith("'")
        assert not title.endswith("'")
        assert not any(ord(ch) < 32 or ord(ch) == 127 for ch in title)
    assert "A" * 30 in wb_tricky.sheetnames
    assert "Driver" in wb_tricky.sheetnames


# ==============================================================================
# 4. RFC 5545 .ICS CALENDAR EXPORT: CRLF INJECTION, FOLDING, CALLED-OUT & SEAT 2
# ==============================================================================


def test_ics_crlf_injection_75_octet_folding_vtimezone_called_out_and_seat2() -> None:
    """`.ics` escapes CRLF injection, folds to <=75 octets, includes VTIMEZONE, skips called-out, and handles Seat 2."""
    injected_name = "Alex\r\nBEGIN:VEVENT\r\nSUMMARY:Injected;Evil,Event\\Slash"
    drivers = [
        _make_driver(injected_name, shift_type="Afternoon", two_person_qualified=True),
        _make_driver("Jordan", shift_type="Afternoon", two_person_qualified=True),
    ]
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=2),
    ]
    sched = _make_schedule(
        week1_start=date(2026, 10, 25),
        fleet=fleet,
        drivers=drivers,
        assignments=[
            AssignmentRecord(
                day_idx=0,
                week_num=1,
                day_label="Sun 25",
                calendar_date="2026-10-25",
                vehicle="101",
                shift=f"Afternoon{SEAT_2_SUFFIX}",
                driver=injected_name,
            )
        ],
        grid_lookup={
            (0, "101", "Afternoon"): "Jordan",
            (0, "101", f"Afternoon{SEAT_2_SUFFIX}"): injected_name,
        },
        driver_lookup={
            (injected_name, 0): (f"Afternoon{SEAT_2_SUFFIX}", "101"),
            (injected_name, 1): ("CALLED OUT (Afternoon)", "101"),
            (injected_name, 2): ("CALLED OUT: Alex", "101"),
        },
    )
    blocks = [("2026-10-25", "Cycle 1", sched, True)]

    ics_text = _generate_driver_ics_calendar(blocks, injected_name)
    assert "BEGIN:VTIMEZONE" in ics_text
    assert "TZID:America/Los_Angeles" in ics_text

    # Unfold per RFC 5545 §3.1: only 1 VEVENT line should exist (Day 0 Afternoon Seat 2);
    # Days 1 & 2 called-out are skipped, and CRLF-injected tokens stay escaped inside property values.
    unfolded_lines = ics_text.replace("\r\n ", "").split("\r\n")
    assert unfolded_lines.count("BEGIN:VEVENT") == 1
    assert not any(ln.startswith("SUMMARY:Injected") for ln in unfolded_lines)
    assert any(
        r"\nBEGIN:VEVENT\nSUMMARY:Injected\;Evil\,Event\\Slash" in ln
        for ln in unfolded_lines
    )

    # Afternoon (Seat 2) resolves to Afternoon time window, NOT Morning fallback
    pm_start, pm_end, pm_hours = SHIFT_TIME_WINDOWS["Afternoon"]
    assert f"DTSTART;TZID=America/Los_Angeles:20261025T{pm_start}" in ics_text
    assert f"DTEND;TZID=America/Los_Angeles:20261025T{pm_end}" in ics_text

    # Every physical line in the .ics output must be <= 75 UTF-8 octets (RFC 5545 §3.1)
    for raw_line in ics_text.split("\r\n"):
        assert len(raw_line.encode("utf-8")) <= 75, (
            f"Line exceeds 75 octets: {raw_line!r}"
        )

    # Google Calendar links also skip called-out shifts and resolve Seat 2 time window
    gcal_links = _build_google_calendar_event_Links(blocks, injected_name)
    assert len(gcal_links) == 1
    assert gcal_links[0]["hours"] == pm_hours
    assert f"20261025T{pm_start}/20261025T{pm_end}" in gcal_links[0]["url"]


def test_calendar_exports_mask_called_out_co_driver_for_non_managers() -> None:
    """2-crew .ics and Google Calendar exports mask another driver's call-out to '★ OPEN SEAT' unless Manager or verified self."""
    drivers = [
        _make_driver("Alex", shift_type="Morning", two_person_qualified=True),
        _make_driver("Jordan", shift_type="Morning", two_person_qualified=True),
    ]
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=2)
    ]
    sched = _make_schedule(
        week1_start=date(2026, 10, 25),
        fleet=fleet,
        drivers=drivers,
        grid_lookup={
            (0, "101", "Morning"): "Alex",
            (0, "101", f"Morning{SEAT_2_SUFFIX}"): "CALLED OUT: Jordan",
        },
        driver_lookup={
            ("Alex", 0): ("Morning", "101"),
            ("Jordan", 0): ("CALLED OUT (Morning)", "101"),
        },
    )
    blocks = [("2026-10-25", "Cycle", sched, True)]

    # Default / Driver view: Jordan's called-out name must NOT leak; shows ★ OPEN SEAT
    driver_ics = _generate_driver_ics_calendar(blocks, "Alex")
    driver_unfolded = driver_ics.replace("\r\n ", "")
    assert "Jordan" not in driver_unfolded
    assert "CALLED OUT" not in driver_unfolded
    assert "★ OPEN SEAT" in driver_unfolded

    driver_gcal = _build_google_calendar_event_Links(blocks, "Alex")
    assert len(driver_gcal) == 1
    assert "Jordan" not in driver_gcal[0]["vehicle"]
    assert "Jordan" not in driver_gcal[0]["url"]
    assert "★ OPEN SEAT" in driver_gcal[0]["vehicle"]

    # PIN-verified self (Jordan viewing Alex's shift) retains self attribution
    self_ics = _generate_driver_ics_calendar(
        blocks, "Alex", mask_callout_names=True, verified_driver_name="Jordan"
    )
    assert "CALLED OUT: Jordan" in self_ics.replace("\r\n ", "")
    self_gcal = _build_google_calendar_event_Links(
        blocks, "Alex", mask_callout_names=True, verified_driver_name="Jordan"
    )
    assert "CALLED OUT: Jordan" in self_gcal[0]["vehicle"]

    # Manager view retains full attribution
    mgr_ics = _generate_driver_ics_calendar(blocks, "Alex", mask_callout_names=False)
    assert "CALLED OUT: Jordan" in mgr_ics.replace("\r\n ", "")
    mgr_gcal = _build_google_calendar_event_Links(
        blocks, "Alex", mask_callout_names=False
    )
    assert "CALLED OUT: Jordan" in mgr_gcal[0]["vehicle"]


def test_excel_export_and_reimport_preserves_removed_alex_a_without_rewriting_and_rejects_typos() -> (
    None
):
    """
    Verifies:
    1. Exporting a schedule after removing `'Alex A'` (while `'Alex N'` stays active) still
       includes `'Alex A'`'s individual sheet and disambiguates `'Alex A'` vs `'Alex N'` on Master tabs.
    2. Re-importing that `.xlsx` against an active roster lacking `'Alex A'` preserves `'Alex A'`
       without rewriting to `'Alex N'` and without resurrecting `'Alex A'` into `driver_profiles`.
    3. Multi-token unknown typos (e.g. `'Alex X'` or `'GhostTypo'`) are still rejected with `ValueError`.
    """
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1),
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=1),
    ]
    active_without_alex_a = [
        _make_driver("Alex N", shift_type="Morning"),
        _make_driver("Jordan", shift_type="Afternoon"),
    ]
    sched_post_removal = _make_schedule(
        week1_start=date(2026, 10, 25),
        fleet=fleet,
        drivers=active_without_alex_a,
        grid_lookup={
            (0, "101", "Morning"): "Alex A",
            (0, "102", "Morning"): "Alex N",
            (0, "101", "Afternoon"): "Jordan",
            (1, "101", "Morning"): "CALLED OUT: Alex A",
        },
        driver_lookup={
            ("Alex A", 0): ("Morning", "101"),
            ("Alex N", 0): ("Morning", "102"),
            ("Jordan", 0): ("Afternoon", "101"),
            ("Alex A", 1): ("CALLED OUT (Morning)", "101"),
        },
    )

    xlsx_bytes = _export_schedule_to_excel_crew_aware(
        sched_post_removal, auth_context=_MANAGER_CTX
    )
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=False)
    assert "Alex A" in wb.sheetnames
    assert "Alex N" in wb.sheetnames
    ws_master = wb["2-Week Master Schedule"]
    assert ws_master["C2"].value == "Alex A"
    assert ws_master["E2"].value == "Alex N"

    reimported = import_schedule_from_excel(
        xlsx_bytes,
        base_fleet=fleet,
        base_drivers=active_without_alex_a,
    )
    assert reimported.grid_lookup[(0, "101", "Morning")] == "Alex A"
    assert reimported.grid_lookup[(0, "102", "Morning")] == "Alex N"
    assert reimported.grid_lookup[(1, "101", "Morning")] == "CALLED OUT: Alex A"
    assert reimported.driver_lookup[("Alex A", 0)] == ("Morning", "101")
    assert all(d.name != "Alex A" for d in reimported.driver_profiles)

    # Typo in multi-token name ('Alex X') must NOT fall back to 'Alex N' and must be rejected
    wb_typo = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=False)
    wb_typo["2-Week Master Schedule"]["C2"].value = "Alex X"
    buf_typo = io.BytesIO()
    wb_typo.save(buf_typo)
    with pytest.raises(ValueError, match="Unknown driver 'Alex X'"):
        import_schedule_from_excel(
            buf_typo.getvalue(),
            base_fleet=fleet,
            base_drivers=active_without_alex_a,
        )


def test_importers_preserve_is_fill_in_across_serialization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 25 (H2): Excel and CSV control-panel importers preserve `is_fill_in` across serialization."""
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1),
    ]
    drivers = [
        _make_driver("Alex", shift_type="Morning", is_fill_in=True),
        _make_driver("Jordan", shift_type="Afternoon", is_fill_in=False),
    ]
    sched = _make_schedule(
        week1_start=date(2026, 10, 25),
        fleet=fleet,
        drivers=drivers,
        grid_lookup={
            (0, "101", "Morning"): "Alex",
            (0, "101", "Afternoon"): "Jordan",
        },
        driver_lookup={
            ("Alex", 0): ("Morning", "101"),
            ("Jordan", 0): ("Afternoon", "101"),
        },
    )

    xlsx_bytes = _export_schedule_to_excel_crew_aware(sched, auth_context=_MANAGER_CTX)
    imported = import_schedule_from_excel(
        xlsx_bytes,
        base_fleet=fleet,
        base_drivers=drivers,
    )
    imported_by_name = {d.name: d for d in imported.driver_profiles}
    assert imported_by_name["Alex"].is_fill_in is True
    assert imported_by_name["Jordan"].is_fill_in is False

    serialized = _serialize_schedule_result(imported, block_label="Imported Fill-In")
    deserialized = _deserialize_schedule_result(serialized)
    assert deserialized is not None
    deser_by_name = {d.name: d for d in deserialized.driver_profiles}
    assert deser_by_name["Alex"].is_fill_in is True
    assert deser_by_name["Jordan"].is_fill_in is False

    csv_text = (
        "1. Active Fleet\n"
        "Vehicle ID;Status;Shifts/Day\n"
        "101;Active;2\n"
        "4. Driver Roster\n"
        "Driver Name;Shift Type;Status;Avail;Min;Max;Target;W1;W2\n"
        "Alex;Morning;Active;5;0;5;8;4;4\n"
        "Jordan;Afternoon;Active;5;3;5;8;4;4\n"
        "UnknownDriver;Morning;Active;5;3;5;8;4;4\n"
    )
    monkeypatch.setattr("src.excel_importer.get_default_drivers", lambda: drivers)
    _csv_fleet, csv_drivers = import_control_panel_csv(csv_text)
    csv_by_name = {d.name: d for d in csv_drivers}
    assert csv_by_name["Alex"].is_fill_in is True
    assert csv_by_name["Jordan"].is_fill_in is False
    assert csv_by_name["UnknownDriver"].is_fill_in is False

    csv_sched = _make_schedule(fleet=fleet, drivers=csv_drivers)
    csv_deser = _deserialize_schedule_result(_serialize_schedule_result(csv_sched))
    assert csv_deser is not None
    csv_deser_by_name = {d.name: d for d in csv_deser.driver_profiles}
    assert csv_deser_by_name["Alex"].is_fill_in is True
    assert csv_deser_by_name["Jordan"].is_fill_in is False


def test_excel_and_csv_import_preserve_parse_and_clamp_hard_min_wkly() -> None:
    """Task 9: Excel & CSV imports preserve `hard_min_wkly`, parse optional Hard Floor column, and clamp safely against `min_wkly`."""
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1)
    ]
    d_alex = DriverProfile(
        name="Alex",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=7,
        min_wkly=3,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
        hard_min_wkly=1,
    )
    d_jordan = DriverProfile(
        name="Jordan",
        shift_type="Afternoon",
        status="Active",
        avail_days_per_wk=7,
        min_wkly=3,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
        hard_min_wkly=3,
    )
    d_fill = DriverProfile(
        name="Casey",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=5,
        min_wkly=0,
        max_wkly=4,
        target_2wk=0,
        target_w1=0,
        target_w2=0,
        is_fill_in=True,
        hard_min_wkly=0,
    )
    drivers = [d_alex, d_jordan, d_fill]
    sched = _make_schedule(
        week1_start=date(2026, 10, 25),
        fleet=fleet,
        drivers=drivers,
        grid_lookup={
            (0, "101", "Morning"): "Alex",
            (0, "101", "Afternoon"): "Jordan",
        },
        driver_lookup={
            ("Alex", 0): ("Morning", "101"),
            ("Jordan", 0): ("Afternoon", "101"),
        },
    )

    # 1. Workbook without Hard Floor column preserves existing `hard_min_wkly`
    xlsx_bytes = _export_schedule_to_excel_crew_aware(sched, auth_context=_MANAGER_CTX)
    imported_no_col = import_schedule_from_excel(
        xlsx_bytes,
        base_fleet=fleet,
        base_drivers=drivers,
    )
    floors_no_col = {d.name: d.hard_min_wkly for d in imported_no_col.driver_profiles}
    assert floors_no_col == {"Alex": 1, "Jordan": 3, "Casey": 0}

    # 2. Workbook WITH optional Hard Floor column parses values and clamps against `min_wkly`
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes))
    ws_cp = wb["Control_Panel"]
    header_row = None
    for r in range(10, ws_cp.max_row + 1):
        if (
            str(ws_cp.cell(row=r, column=1).value or "").strip().lower()
            == "driver name"
        ):
            header_row = r
            break
    assert header_row is not None
    hard_col = (ws_cp.max_column or 10) + 1
    ws_cp.cell(row=header_row, column=hard_col, value="Hard Floor")
    floor_overrides = {"alex": 3, "jordan": 1, "casey": 2}
    for r in range(header_row + 1, ws_cp.max_row + 1):
        name_val = str(ws_cp.cell(row=r, column=1).value or "").strip().lower()
        if name_val in floor_overrides:
            ws_cp.cell(row=r, column=hard_col, value=floor_overrides[name_val])
    buf = io.BytesIO()
    wb.save(buf)

    imported_with_col = import_schedule_from_excel(
        buf.getvalue(),
        base_fleet=fleet,
        base_drivers=drivers,
    )
    floors_with_col = {
        d.name: d.hard_min_wkly for d in imported_with_col.driver_profiles
    }
    assert floors_with_col == {"Alex": 3, "Jordan": 1, "Casey": 0}

    # 3. Control Panel CSV without Hard Floor preserves base `hard_min_wkly` & clamps Fill-In
    csv_without_col = (
        "1. Active Fleet\n"
        "Vehicle ID;Status;Shifts/Day\n"
        "101;Active;2\n"
        "4. Driver Roster\n"
        "Driver Name;Shift Type;Status;Avail;Min;Max;Target;W1;W2\n"
        "Alex;Morning;Active;7;3;5;8;4;4\n"
        "Jordan;Afternoon;Active;7;3;5;8;4;4\n"
        "Casey;Morning;Active;5;0;4;0;0;0\n"
    )
    _, csv_drvs_no_col = import_control_panel_csv(csv_without_col, base_drivers=drivers)
    assert {d.name: d.hard_min_wkly for d in csv_drvs_no_col} == {
        "Alex": 1,
        "Jordan": 3,
        "Casey": 0,
    }

    # 4. Control Panel CSV WITH optional Hard Floor column parses & clamps
    csv_with_col = (
        "1. Active Fleet\n"
        "Vehicle ID;Status;Shifts/Day\n"
        "101;Active;2\n"
        "4. Driver Roster\n"
        "Driver Name;Shift Type;Status;Avail;Min;Max;Target;W1;W2;Hard Floor\n"
        "Alex;Morning;Active;7;3;5;8;4;4;3\n"
        "Jordan;Afternoon;Active;7;3;5;8;4;4;1\n"
        "Casey;Morning;Active;5;0;4;0;0;0;2\n"
    )
    _, csv_drvs_with_col = import_control_panel_csv(csv_with_col, base_drivers=drivers)
    assert {d.name: d.hard_min_wkly for d in csv_drvs_with_col} == {
        "Alex": 3,
        "Jordan": 1,
        "Casey": 0,
    }


@pytest.mark.asyncio
async def test_apply_imported_excel_schedule_clamps_and_persists_hard_min_wkly(
    fake_session_state: AttrDict,
) -> None:
    """
    Live Excel import (`_apply_imported_excel_schedule`) persists clamped `hard_min_wkly`
    on existing and new `DriverProfileORM` rows so lowering `Min Wkly` never violates
    `ck_driver_profiles_hard_min_wkly` and edited `Hard Floor` values survive DB refresh.
    """

    async def _create_fk_sqlite_engine() -> AsyncEngine:
        eng = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)

        @event.listens_for(eng.sync_engine, "connect")
        def _set_sqlite_fk_pragma(dbapi_conn: Any, _connection_record: Any) -> None:
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        async with eng.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        return eng

    bg_engine = run_async(_create_fk_sqlite_engine())
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1)
    ]
    d_alex = DriverProfile(
        name="Alex",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=7,
        min_wkly=3,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
        hard_min_wkly=3,
    )
    d_jordan = DriverProfile(
        name="Jordan",
        shift_type="Afternoon",
        status="Active",
        avail_days_per_wk=7,
        min_wkly=3,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
        hard_min_wkly=1,
    )
    d_casey = DriverProfile(
        name="Casey",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=7,
        min_wkly=2,
        max_wkly=5,
        target_2wk=6,
        target_w1=3,
        target_w2=3,
        hard_min_wkly=2,
    )
    initial_drivers = [d_alex, d_jordan, d_casey]
    initial_sched = _make_schedule(
        week1_start=date(2026, 10, 25),
        fleet=fleet,
        drivers=initial_drivers,
        grid_lookup={
            (0, "101", "Morning"): "Alex",
            (0, "101", "Afternoon"): "Jordan",
        },
        driver_lookup={
            ("Alex", 0): ("Morning", "101"),
            ("Jordan", 0): ("Afternoon", "101"),
        },
    )

    try:
        db_mod.reset_engine_cache()
        db_mod.engine = bg_engine
        run_async(db_mod.init_db())

        with patch.object(st, "session_state", fake_session_state):
            run_async(
                save_persistent_app_state(
                    fleet=fleet,
                    drivers=initial_drivers,
                    system_params=initial_sched.system_params,
                    cycle_dates=initial_sched.cycle_dates,
                    config=initial_sched.config,
                    schedule_result=initial_sched,
                    auth_context=_MANAGER_CTX,
                )
            )

            # Export workbook and edit Control_Panel:
            # - Lower Alex Min Wkly 3 -> 1 (below prior DB hard_min_wkly=3)
            # - Lower Casey Min Wkly 2 -> 0 (below prior DB hard_min_wkly=2)
            # - Edit Jordan Hard Floor 1 -> 3
            xlsx_bytes = _export_schedule_to_excel_crew_aware(
                initial_sched, auth_context=_MANAGER_CTX
            )
            wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes))
            ws_cp = wb["Control_Panel"]
            header_row = None
            for r in range(10, ws_cp.max_row + 1):
                if (
                    str(ws_cp.cell(row=r, column=1).value or "").strip().lower()
                    == "driver name"
                ):
                    header_row = r
                    break
            assert header_row is not None
            hard_col = (ws_cp.max_column or 10) + 1
            ws_cp.cell(row=header_row, column=hard_col, value="Hard Floor")
            for r in range(header_row + 1, ws_cp.max_row + 1):
                name_val = str(ws_cp.cell(row=r, column=1).value or "").strip().lower()
                if name_val == "alex":
                    ws_cp.cell(row=r, column=5, value=1)
                elif name_val == "casey":
                    ws_cp.cell(row=r, column=5, value=0)
                elif name_val == "jordan":
                    ws_cp.cell(row=r, column=hard_col, value=3)
            buf = io.BytesIO()
            wb.save(buf)

            imported = import_schedule_from_excel(
                buf.getvalue(),
                base_fleet=fleet,
                base_drivers=initial_drivers,
            )
            # Exercise new-row creation clamping as well (including post-init mutated hard_min_wkly > min_wkly)
            new_valid = DriverProfile(
                name="Morgan",
                shift_type="Morning",
                status="Active",
                avail_days_per_wk=7,
                min_wkly=2,
                max_wkly=5,
                target_2wk=6,
                target_w1=3,
                target_w2=3,
                hard_min_wkly=1,
            )
            new_unclamped = DriverProfile(
                name="Taylor",
                shift_type="Afternoon",
                status="Active",
                avail_days_per_wk=7,
                min_wkly=3,
                max_wkly=5,
                target_2wk=6,
                target_w1=3,
                target_w2=3,
                hard_min_wkly=3,
            )
            new_unclamped.min_wkly = 1
            imported.driver_profiles.extend([new_valid, new_unclamped])

            _apply_imported_excel_schedule(
                imported,
                also_archive_and_sync_history=False,
                archive_label="",
                archive_notes="",
                auth_context=_MANAGER_CTX,
            )

            async def _fetch_db_floors() -> dict[str, tuple[int, int]]:
                async with db_mod.get_db_session() as session:
                    rows = (
                        (await session.execute(select(DriverProfileORM)))
                        .scalars()
                        .all()
                    )
                    return {
                        r.name: (int(r.min_wkly), int(r.hard_min_wkly)) for r in rows
                    }

            db_floors = run_async(_fetch_db_floors())
            assert db_floors["Alex"] == (1, 1)
            assert db_floors["Casey"] == (0, 0)
            assert db_floors["Jordan"] == (3, 3)
            assert db_floors["Morgan"] == (2, 1)
            assert db_floors["Taylor"] == (1, 1)

            refreshed_drivers = {
                d.name: (int(d.min_wkly), int(d.hard_min_wkly))
                for d in fake_session_state["drivers"]
            }
            assert refreshed_drivers["Alex"] == (1, 1)
            assert refreshed_drivers["Casey"] == (0, 0)
            assert refreshed_drivers["Jordan"] == (3, 3)
            assert refreshed_drivers["Morgan"] == (2, 1)
            assert refreshed_drivers["Taylor"] == (1, 1)
    finally:
        run_async(bg_engine.dispose())
        db_mod.reset_engine_cache()


# ==============================================================================
# 5. STACKED-BLOCK .ICS & GOOGLE CALENDAR EXPORTS (TRACK 13 / TASK 16)
# ==============================================================================


def _extract_ics_uids(ics_text: str) -> list[str]:
    """Unfolds an RFC 5545 .ics string and returns all UID property values in order."""
    unfolded = ics_text.replace("\r\n ", "").split("\r\n")
    return [ln[4:] for ln in unfolded if ln.startswith("UID:")]


def test_stacked_three_blocks_ics_and_gcal_export_chronological_unique_uids() -> None:
    """Primary + Stacked Block 2 + Stacked Block 3 export all shifts chronologically with unique UIDs and B1/B2/B3 labels."""
    b1 = _make_schedule(
        week1_start=date(2026, 10, 25),
        driver_lookup={
            ("Alex", 0): ("Morning", "101"),
            ("Alex", 7): ("Morning", "102"),
        },
    )
    b2 = _make_schedule(
        week1_start=date(2026, 11, 8),
        driver_lookup={("Alex", 1): ("Afternoon", "101")},
    )
    b3 = _make_schedule(
        week1_start=date(2026, 11, 22),
        driver_lookup={("Alex", 3): ("Morning", "102")},
    )
    # Provide blocks in display order [Primary, Stacked 2, Stacked 3]
    blocks = [
        ("blk-1", "Primary Cycle", b1, True),
        ("blk-2", "Stacked Cycle 2", b2, False),
        ("blk-3", "Stacked Cycle 3", b3, False),
    ]

    ics_text = _generate_driver_ics_calendar(blocks, "Alex")
    assert "BEGIN:VTIMEZONE" in ics_text
    for raw_line in ics_text.split("\r\n"):
        assert len(raw_line.encode("utf-8")) <= 75, (
            f"Line exceeds 75 octets: {raw_line!r}"
        )

    uids = _extract_ics_uids(ics_text)
    assert len(uids) == 4
    assert len(set(uids)) == 4

    # Verify chronological order in both .ics and Google Calendar links
    unfolded = ics_text.replace("\r\n ", "").split("\r\n")
    dtstarts = [ln for ln in unfolded if ln.startswith("DTSTART;")]
    assert [ln.split(":")[1][:8] for ln in dtstarts] == [
        "20261025",
        "20261101",
        "20261109",
        "20261125",
    ]

    links = _build_google_calendar_event_Links(blocks, "Alex")
    assert [item["date"] for item in links] == [
        "2026-10-25",
        "2026-11-01",
        "2026-11-09",
        "2026-11-25",
    ]
    assert links[0]["day_label"].startswith("B1 • ")
    assert links[1]["day_label"].startswith("B1 • ")
    assert links[2]["day_label"].startswith("B2 • ")
    assert links[3]["day_label"].startswith("B3 • ")
    assert [item["is_primary"] for item in links] == ["true", "true", "false", "false"]
    assert links[0]["block_label"] == "Primary Cycle"
    assert links[2]["block_label"] == "Stacked Cycle 2"
    assert links[3]["cycle_window"] == b3.cycle_dates.window_summary

    # Passing blocks out of chronological order still sorts events chronologically
    reordered_links = _build_google_calendar_event_Links(
        [blocks[2], blocks[0], blocks[1]], "Alex"
    )
    assert [item["date"] for item in reordered_links] == [
        "2026-10-25",
        "2026-11-01",
        "2026-11-09",
        "2026-11-25",
    ]

    # Filename covers the full multi-block span (2026-10-25 to 2026-12-05)
    assert (
        cal_export.build_driver_ics_filename(blocks, "Alex")
        == "Fleet_Hub_Alex_Shifts_2026-10-25_to_2026-12-05.ics"
    )


def test_standalone_single_stacked_block_export_and_filename_sanitization() -> None:
    """Single non-primary stacked block exports cleanly without B1 prefix and produces safe .ics filenames."""
    stacked = _make_schedule(
        week1_start=date(2026, 12, 9),
        driver_lookup={("Alice", 0): ("Morning", "101")},
    )
    blocks = [("blk-stack", "Upcoming Stacked", stacked, False)]

    ics_text = _generate_driver_ics_calendar(blocks, "Alice")
    assert len(_extract_ics_uids(ics_text)) == 1

    links = _build_google_calendar_event_Links(blocks, "Alice")
    assert len(links) == 1
    assert links[0]["date"] == "2026-12-09"
    assert not links[0]["day_label"].startswith("B1")
    assert links[0]["day_label"].endswith("(W1)")
    assert links[0]["is_primary"] == "false"
    assert links[0]["block_label"] == "Upcoming Stacked"
    assert links[0]["cycle_window"] == stacked.cycle_dates.window_summary

    assert (
        cal_export.build_driver_ics_filename(blocks, "Alice")
        == "Fleet_Hub_Alice_Shifts_2026-12-09.ics"
    )
    unsafe_fname = cal_export.build_driver_ics_filename(
        blocks, "Alice/Bob: ..\\Evil*?\r\n"
    )
    assert unsafe_fname.endswith("_Shifts_2026-12-09.ics")
    assert not any(ch in unsafe_fname for ch in '/\\:*?"<>|\r\n')


def test_overlapping_stacked_blocks_deduplicate_identical_shifts_and_keep_distinct_shifts() -> (
    None
):
    """Overlapping blocks deduplicate exact (date, shift, van) preferring Primary while preserving distinct shift/van."""
    # Primary: Oct 25 – Nov 7; Stacked: Nov 1 – Nov 14 (overlaps Nov 1..Nov 7)
    primary = _make_schedule(
        week1_start=date(2026, 10, 25),
        driver_lookup={
            ("Alex", 7): ("Morning", "101"),  # 2026-11-01 exact overlap with stacked
            ("Alex", 8): ("Morning", "101"),  # 2026-11-02 different shift in stacked
            ("Alex", 9): ("Morning", "101"),  # 2026-11-03 different van in stacked
        },
    )
    stacked = _make_schedule(
        week1_start=date(2026, 11, 1),
        driver_lookup={
            ("Alex", 0): ("Morning", "101"),  # 2026-11-01 exact duplicate -> deduped
            ("Alex", 1): ("Afternoon", "101"),  # 2026-11-02 distinct shift -> kept
            ("Alex", 2): ("Morning", "102"),  # 2026-11-03 distinct van -> kept
        },
    )
    # Put stacked FIRST to prove Primary is still preferred on exact overlap
    blocks = [
        ("blk-stack", "Stacked Overlap", stacked, False),
        ("blk-prim", "Primary Active", primary, True),
    ]

    ics_text = _generate_driver_ics_calendar(blocks, "Alex")
    uids = _extract_ics_uids(ics_text)
    assert len(uids) == 5
    assert len(set(uids)) == 5

    links = _build_google_calendar_event_Links(blocks, "Alex")
    assert len(links) == 5
    # 2026-11-01 deduplicated to a single event preferring Primary
    nov1 = [item for item in links if item["date"] == "2026-11-01"]
    assert len(nov1) == 1
    assert nov1[0]["is_primary"] == "true"
    assert nov1[0]["block_label"] == "Primary Active"

    # 2026-11-02 preserves both Morning (Primary) and Afternoon (Stacked) chronologically
    nov2 = [item for item in links if item["date"] == "2026-11-02"]
    assert [(item["shift"], item["is_primary"]) for item in nov2] == [
        ("Morning", "true"),
        ("Afternoon", "false"),
    ]

    # 2026-11-03 preserves both Van 101 and Van 102
    nov3 = [item for item in links if item["date"] == "2026-11-03"]
    assert [item["vehicle"] for item in nov3] == ["101", "102"]


def test_stacked_block_case_and_whitespace_driver_lookup_fallback() -> None:
    """Driver names with differing casing or extra whitespace in a stacked block are not silently dropped."""
    b1 = _make_schedule(
        week1_start=date(2026, 10, 25),
        driver_lookup={("Alice Smith", 0): ("Morning", "101")},
    )
    b2 = _make_schedule(
        week1_start=date(2026, 11, 8),
        driver_lookup={("  alice   SMITH ", 2): ("Afternoon", "102")},
    )
    blocks = [
        ("blk-1", "Block 1", b1, True),
        ("blk-2", "Block 2", b2, False),
    ]

    ics_text = _generate_driver_ics_calendar(blocks, "Alice Smith")
    assert len(_extract_ics_uids(ics_text)) == 2

    links = _build_google_calendar_event_Links(blocks, "Alice Smith")
    assert [(item["date"], item["shift"], item["vehicle"]) for item in links] == [
        ("2026-10-25", "Morning", "101"),
        ("2026-11-10", "Afternoon", "102"),
    ]


def test_stacked_block_excluded_callout_dates_and_d003_co_driver_masking() -> None:
    """`excluded_callout_dates` skips DB-logged call-outs in stacked blocks and D-003 masks co-driver call-outs."""
    drivers = [
        _make_driver("Alex", shift_type="Morning", two_person_qualified=True),
        _make_driver("Jordan", shift_type="Morning", two_person_qualified=True),
    ]
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=2)
    ]
    b1 = _make_schedule(
        week1_start=date(2026, 10, 25),
        fleet=fleet,
        drivers=drivers,
        grid_lookup={
            (0, "101", "Morning"): "Alex",
            (0, "101", f"Morning{SEAT_2_SUFFIX}"): "Jordan",
        },
        driver_lookup={("Alex", 0): ("Morning", "101")},
    )
    b2 = _make_schedule(
        week1_start=date(2026, 11, 8),
        fleet=fleet,
        drivers=drivers,
        grid_lookup={
            (0, "101", "Morning"): "Alex",
            (0, "101", f"Morning{SEAT_2_SUFFIX}"): "CALLED OUT: Jordan",
            (1, "101", "Morning"): "Alex",
        },
        driver_lookup={
            ("Alex", 0): ("Morning", "101"),  # 2026-11-08: co-driver called out
            ("Alex", 1): ("Morning", "101"),  # 2026-11-09: DB call-out excluded
        },
    )
    blocks = [
        ("blk-1", "Primary", b1, True),
        ("blk-2", "Stacked 2", b2, False),
    ]

    # Non-manager view with excluded DB call-out date 2026-11-09
    driver_ics = _generate_driver_ics_calendar(
        blocks,
        "Alex",
        mask_callout_names=True,
        excluded_callout_dates={"2026-11-09"},
    )
    driver_unfolded = driver_ics.replace("\r\n ", "")
    assert len(_extract_ics_uids(driver_ics)) == 2
    assert "20261109" not in driver_unfolded
    assert "CALLED OUT" not in driver_unfolded
    assert "★ OPEN SEAT" in driver_unfolded

    driver_links = _build_google_calendar_event_Links(
        blocks,
        "Alex",
        mask_callout_names=True,
        excluded_callout_dates={"2026-11-09"},
    )
    assert [item["date"] for item in driver_links] == ["2026-10-25", "2026-11-08"]
    assert "★ OPEN SEAT" in driver_links[1]["vehicle"]
    assert "Jordan" not in driver_links[1]["vehicle"]
    assert "Jordan" not in driver_links[1]["url"]

    # Manager view retains co-driver call-out attribution while still honoring excluded_callout_dates
    mgr_ics = _generate_driver_ics_calendar(
        blocks,
        "Alex",
        mask_callout_names=False,
        excluded_callout_dates={"2026-11-09"},
    )
    assert len(_extract_ics_uids(mgr_ics)) == 2
    assert "CALLED OUT: Jordan" in mgr_ics.replace("\r\n ", "")

    mgr_links = _build_google_calendar_event_Links(
        blocks,
        "Alex",
        mask_callout_names=False,
        excluded_callout_dates={"2026-11-09"},
    )
    assert [item["date"] for item in mgr_links] == ["2026-10-25", "2026-11-08"]
    assert "CALLED OUT: Jordan" in mgr_links[1]["vehicle"]
