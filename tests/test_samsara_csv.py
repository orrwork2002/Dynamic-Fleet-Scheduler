"""Unit tests for Task 7 & Task 8: Samsara CSV detection, bounds, sanitization, and Pacific shift parsing."""

from __future__ import annotations

import ast
import csv
import io
from datetime import date
from pathlib import Path

from src.performance_models import CsvFileKind, DateWindow, PreviewSeverity
from src.samsara_csv import (
    CsvImportLimits,
    RawCsvUpload,
    export_safe_csv,
    parse_samsara_csv_file,
    parse_samsara_uploads,
)

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "scorecards"
DRIVERS_CSV = FIXTURE_DIR / "drivers.csv"
SHIFTS_CSV = FIXTURE_DIR / "shifts.csv"
HUB_CSV = FIXTURE_DIR / "hub.csv"

CSV1_HEADERS = [
    "Driver name",
    "Driver status",
    "Total shifts worked",
    "Total drive time (HH:MM)",
    "Avg drive time per shift (HH:MM)",
    "Avg on-duty time per shift (HH:MM)",
    "Avg garage departure time",
    "Avg garage return time",
    "Avg total break time per shift (HH:MM)",
    "Avg speeding percentage (pooled)",
    "Total speeding duration (HH:MM)",
    "Shifts with >=6:00 driving",
    "% shifts meeting 6:30 target",
    "Shifts with <6:00 driving",
    "Shifts with <4:00 driving",
    "Data notes",
]

CSV2_HEADERS = [
    "Driver name",
    "Shift date (PT, date shift began)",
    "On-duty start time",
    "Garage departure time (first drive segment start)",
    "Garage return time (last drive segment end)",
    "Off-duty time",
    "Total driving duration (HH:MM)",
    "Total on-duty duration (HH:MM)",
    "Total break duration (HH:MM)",
    "Total speeding duration (HH:MM)",
    "Speeding percentage",
    "6h30m driving target achieved",
    "First trip departed from (address)",
    "Last trip arrived at (address)",
    "Data notes",
]

CSV3_HEADERS = ["Metric", "Value", "Basis / note"]


def _make_csv_bytes(
    headers: list[str], rows: list[list[str]], *, bom: bool = False
) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(headers)
    writer.writerows(rows)
    encoded = buf.getvalue().encode("utf-8")
    return (b"\xef\xbb\xbf" + encoded) if bom else encoded


def _sample_csv2_row(
    *,
    driver: str = "Avery",
    shift_date: str = "2026-12-09",
    on_duty_start: str = "06:00",
    dep: str = "06:05",
    ret: str = "13:14",
    off_duty: str = "13:19",
    drive: str = "06:15",
    duty: str = "07:19",
    brk: str = "01:04",
    speed: str = "00:01",
    speed_pct: str = "0.27%",
    target: str = "No",
    origin: str = "DROP_ORIGIN_CANARY",
    dest: str = "DROP_DESTINATION_CANARY",
    notes: str = "",
) -> list[str]:
    return [
        driver,
        shift_date,
        on_duty_start,
        dep,
        ret,
        off_duty,
        drive,
        duty,
        brk,
        speed,
        speed_pct,
        target,
        origin,
        dest,
        notes,
    ]


def test_samsara_csv_module_has_zero_forbidden_imports() -> None:
    """Enforces zero streamlit, sqlalchemy, or performance_engine imports in `src/samsara_csv.py`."""
    source = Path("src/samsara_csv.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    for mod in imported:
        assert not mod.startswith("streamlit"), f"Forbidden import: {mod}"
        assert not mod.startswith("sqlalchemy"), f"Forbidden import: {mod}"
        assert mod != "src.performance_engine", f"Forbidden import: {mod}"


def test_header_signature_detection_ignores_filenames_and_handles_bom_reordering_and_aliases() -> (
    None
):
    """Detects CSV 1/2/3 strictly by headers (even with misleading filenames, BOM, reordered & extra cols)."""
    # Misleading filenames: drivers.csv content named "hub_export.csv", etc.
    c1_headers = [*reversed(CSV1_HEADERS), "Driver ID", "Custom Fleet Tag"]
    c1_row_map = {
        "Driver name": "Avery",
        "Driver status": "Active",
        "Total shifts worked": "5",
        "Total drive time (HH:MM)": "32:30",
        "Avg drive time per shift (HH:MM)": "06:30",
        "Avg on-duty time per shift (HH:MM)": "07:34",
        "Avg garage departure time": "06:05",
        "Avg garage return time": "13:34",
        "Avg total break time per shift (HH:MM)": "01:04",
        "Avg speeding percentage (pooled)": "0.40%",
        "Total speeding duration (HH:MM)": "00:08",
        "Shifts with >=6:00 driving": "5",
        "% shifts meeting 6:30 target": "100.00%",
        "Shifts with <6:00 driving": "0",
        "Shifts with <4:00 driving": "0",
        "Data notes": "Note, with comma",
        "Driver ID": "DRV-01",
        "Custom Fleet Tag": "Seattle-North",
    }
    c1_bytes = _make_csv_bytes(
        c1_headers, [[c1_row_map[h] for h in c1_headers]], bom=True
    )

    c2_headers = [
        "Samsara shift ID",
        "Applicable driving duration for speeding % (HH:MM)",
        "Driver ID",
        *reversed(CSV2_HEADERS),
        "Extra Unknown Col",
    ]
    c2_base = dict(
        zip(CSV2_HEADERS, _sample_csv2_row(notes="Quoted, note"), strict=True)
    )
    c2_base["Samsara shift ID"] = "SH-900"
    c2_base["Applicable driving duration for speeding % (HH:MM)"] = "06:05"
    c2_base["Driver ID"] = "DRV-01"
    c2_base["Extra Unknown Col"] = "ignored"
    c2_bytes = _make_csv_bytes(c2_headers, [[c2_base[h] for h in c2_headers]], bom=True)

    c3_headers = ["Basis / note", "Value", "Metric"]
    c3_bytes = _make_csv_bytes(
        c3_headers, [["n=104, exact", "631:10", "Total drive time (HH:MM)"]], bom=True
    )

    win = DateWindow(date(2026, 12, 9), date(2026, 12, 22))
    bundle = parse_samsara_uploads(
        [
            RawCsvUpload("totally_wrong_hub.csv", c1_bytes),
            RawCsvUpload("drivers_summary_fake.csv", c2_bytes),
            RawCsvUpload("shifts_fake.csv", c3_bytes),
        ],
        reporting_window=win,
    )

    assert not bundle.has_red_issues
    assert set(bundle.file_kinds_present) == {
        CsvFileKind.DRIVER_SUMMARY,
        CsvFileKind.SHIFT_RECORDS,
        CsvFileKind.HUB_SUMMARY,
    }
    assert bundle.files[0].file_kind is CsvFileKind.DRIVER_SUMMARY
    assert bundle.files[1].file_kind is CsvFileKind.SHIFT_RECORDS
    assert bundle.files[2].file_kind is CsvFileKind.HUB_SUMMARY

    # Green/Blue automatic notices for reordered & extra columns.
    gb_codes = {i.code for i in bundle.green_blue_issues}
    assert "REORDERED_COLUMNS" in gb_codes
    assert "EXTRA_OPTIONAL_COLUMNS" in gb_codes

    assert len(bundle.driver_summaries) == 1
    assert bundle.driver_summaries[0].external_samsara_id == "DRV-01"
    assert bundle.driver_summaries[0].data_notes_sanitized == "Note, with comma"

    assert len(bundle.shift_rows) == 1
    sh = bundle.shift_rows[0]
    assert sh.external_samsara_id == "DRV-01"
    assert sh.samsara_shift_id == "SH-900"
    assert sh.speed_tracked_seconds == 6 * 3600 + 5 * 60
    assert sh.data_notes_sanitized == "Quoted, note"

    assert len(bundle.hub_summaries) == 1
    assert bundle.hub_summaries[0].duration_seconds == 631 * 3600 + 10 * 60


def test_address_canaries_never_survive_parse() -> None:
    """DROP_ORIGIN_CANARY and DROP_DESTINATION_CANARY must never appear in any parsed output or issue."""
    raw = SHIFTS_CSV.read_bytes()
    assert b"DROP_ORIGIN_CANARY" in raw
    assert b"DROP_DESTINATION_CANARY" in raw

    res = parse_samsara_csv_file(RawCsvUpload("shifts.csv", raw))
    assert not res.has_red_issues
    assert len(res.shift_rows) == 106

    serialized = repr(res)
    assert "DROP_ORIGIN_CANARY" not in serialized
    assert "DROP_DESTINATION_CANARY" not in serialized


def test_bounded_limits_pass_at_limit_and_fail_red_at_limit_plus_one() -> None:
    """Enforces max_files, max_bytes_per_file, max_rows_per_file, and max_field_length at limit vs limit+1."""
    # 1. max_files: at limit (2) passes, at limit+1 (3) RED
    c3_ok = _make_csv_bytes(CSV3_HEADERS, [["Total shifts", "10", "n=10"]])
    limits_files = CsvImportLimits(max_files=2)
    ok_bundle = parse_samsara_uploads(
        [RawCsvUpload("a.csv", c3_ok), RawCsvUpload("b.csv", c3_ok)],
        limits=limits_files,
    )
    assert not ok_bundle.has_red_issues
    bad_bundle = parse_samsara_uploads(
        [
            RawCsvUpload("a.csv", c3_ok),
            RawCsvUpload("b.csv", c3_ok),
            RawCsvUpload("c.csv", c3_ok),
        ],
        limits=limits_files,
    )
    assert bad_bundle.has_red_issues
    assert bad_bundle.red_issues[0].code == "FILE_COUNT_LIMIT_EXCEEDED"

    # 2. max_bytes_per_file: at exact len passes, at len-1 (so content is limit+1) RED
    exact_len = len(c3_ok)
    res_bytes_ok = parse_samsara_csv_file(
        RawCsvUpload("hub.csv", c3_ok),
        limits=CsvImportLimits(max_bytes_per_file=exact_len),
    )
    assert not res_bytes_ok.has_red_issues
    res_bytes_bad = parse_samsara_csv_file(
        RawCsvUpload("hub.csv", c3_ok),
        limits=CsvImportLimits(max_bytes_per_file=exact_len - 1),
    )
    assert res_bytes_bad.has_red_issues
    assert res_bytes_bad.issues[0].code == "FILE_SIZE_LIMIT_EXCEEDED"

    # 3. max_rows_per_file: at limit (2) passes, at limit+1 (3) RED
    c3_two = _make_csv_bytes(CSV3_HEADERS, [["M1", "1", "b"], ["M2", "2", "b"]])
    c3_three = _make_csv_bytes(
        CSV3_HEADERS, [["M1", "1", "b"], ["M2", "2", "b"], ["M3", "3", "b"]]
    )
    limits_rows = CsvImportLimits(max_rows_per_file=2)
    assert not parse_samsara_csv_file(
        RawCsvUpload("two.csv", c3_two), limits=limits_rows
    ).has_red_issues
    res_rows_bad = parse_samsara_csv_file(
        RawCsvUpload("three.csv", c3_three), limits=limits_rows
    )
    assert res_rows_bad.has_red_issues
    assert res_rows_bad.issues[0].code == "ROW_LIMIT_EXCEEDED"

    # 4. max_field_length: at limit (20) passes, at limit+1 (21) RED
    limits_field = CsvImportLimits(max_field_length=20)
    c3_field_ok = _make_csv_bytes(CSV3_HEADERS, [["M1", "1", "x" * 20]])
    c3_field_bad = _make_csv_bytes(CSV3_HEADERS, [["M1", "1", "x" * 21]])
    assert not parse_samsara_csv_file(
        RawCsvUpload("ok.csv", c3_field_ok), limits=limits_field
    ).has_red_issues
    res_field_bad = parse_samsara_csv_file(
        RawCsvUpload("bad.csv", c3_field_bad), limits=limits_field
    )
    assert res_field_bad.has_red_issues
    assert res_field_bad.issues[0].code == "FIELD_LENGTH_LIMIT_EXCEEDED"
    assert res_field_bad.issues[0].physical_row == 2


def test_red_errors_for_unrecognized_missing_duplicate_conflicting_utf8_quotes_and_bad_values() -> (
    None
):
    """Rejects unrecognized schema, missing/duplicate/conflicting headers, bad UTF-8, bad quotes, invalid units/pcts."""
    # Unrecognized schema
    unrec = parse_samsara_csv_file(
        RawCsvUpload("unknown.csv", b"Alpha,Beta,Gamma\n1,2,3\n")
    )
    assert unrec.has_red_issues
    assert unrec.issues[0].code == "UNRECOGNIZED_FILE_SIGNATURE"
    assert unrec.issues[0].physical_row == 1

    # Missing required header (line 1 + column name)
    missing_hdrs = [h for h in CSV3_HEADERS if h != "Basis / note"]
    miss = parse_samsara_csv_file(
        RawCsvUpload("hub.csv", _make_csv_bytes(missing_hdrs, [["Total", "5"]]))
    )
    assert miss.has_red_issues
    assert miss.issues[0].code == "MISSING_REQUIRED_HEADER"
    assert miss.issues[0].physical_row == 1
    assert miss.issues[0].field_name == "Basis / note"

    # Duplicate normalized header (line 1 + column name)
    dup_hdrs = [*CSV3_HEADERS, "  metric  "]
    dup = parse_samsara_csv_file(
        RawCsvUpload("hub.csv", _make_csv_bytes(dup_hdrs, [["A", "1", "n", "A"]]))
    )
    assert dup.has_red_issues
    assert any(
        i.code == "DUPLICATE_OR_CONFLICTING_HEADER" and i.physical_row == 1
        for i in dup.issues
    )

    # Conflicting optional alias headers (both "Samsara driver ID" and "Driver ID")
    conflict_hdrs = [*CSV2_HEADERS, "Samsara driver ID", "Driver ID"]
    conflict = parse_samsara_csv_file(
        RawCsvUpload(
            "shifts.csv",
            _make_csv_bytes(conflict_hdrs, [[*_sample_csv2_row(), "D1", "D1"]]),
        )
    )
    assert conflict.has_red_issues
    assert any(
        i.code == "DUPLICATE_OR_CONFLICTING_HEADER"
        and i.physical_row == 1
        and i.field_name == "Driver ID"
        for i in conflict.issues
    )

    # Malformed UTF-8
    bad_utf8 = parse_samsara_csv_file(RawCsvUpload("bad.csv", b"\xff\xfeinvalid"))
    assert bad_utf8.has_red_issues
    assert bad_utf8.issues[0].code == "MALFORMED_UTF8"

    # Unclosed quotes
    bad_quotes = parse_samsara_csv_file(
        RawCsvUpload("quotes.csv", b'Metric,Value,Basis / note\n"Unclosed,1,ok\n')
    )
    assert bad_quotes.has_red_issues
    assert bad_quotes.issues[0].code == "MALFORMED_CSV_QUOTES"

    # Invalid units & nonfinite percentages
    bad_vals = parse_samsara_csv_file(
        RawCsvUpload(
            "hub.csv",
            _make_csv_bytes(
                CSV3_HEADERS,
                [
                    ["Total drive time (HH:MM)", "10:99", "bad minutes"],
                    ["Avg speeding percentage (pooled)", "NaN%", "nonfinite"],
                    ["Avg speeding percentage (pooled)", "150.00%", "out of range"],
                ],
            ),
        )
    )
    assert bad_vals.has_red_issues
    red_rows = [
        (i.physical_row, i.field_name)
        for i in bad_vals.issues
        if i.severity is PreviewSeverity.RED
    ]
    assert red_rows == [(2, "Value"), (3, "Value"), (4, "Value")]


def test_export_safe_csv_neutralizes_formula_injection_including_leading_whitespace() -> (
    None
):
    """Reuses `sanitize_csv_text_cell` to neutralize formula prefixes with and without leading whitespace."""
    out = export_safe_csv(
        ["Driver name", "=BadHeader", "Count"],
        [
            ["=CMD|'/C calc'!A0", "  +1+1", 5],
            ["\t@SUM(A1:A2)", " -2+3", -1],
            ["Normal Driver", "Safe note", 10],
        ],
        numeric_columns=frozenset({2}),
    )
    rows = list(csv.reader(io.StringIO(out)))
    assert rows[0] == ["Driver name", "'=BadHeader", "Count"]
    assert rows[1][0].startswith("'")
    assert rows[1][1].startswith("'")
    assert rows[1][2] == "5"
    assert rows[2][0].startswith("'")
    assert rows[2][1].startswith("'")
    assert rows[2][2] == "-1"
    assert rows[3] == ["Normal Driver", "Safe note", "10"]
