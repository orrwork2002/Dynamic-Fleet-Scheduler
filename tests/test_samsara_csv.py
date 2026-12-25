"""Unit tests for Task 7 & Task 8: Samsara CSV detection, bounds, sanitization, and Pacific shift parsing."""

from __future__ import annotations

import ast
import csv
import io
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from src.performance_models import (
    CanonicalDriverIdentity,
    CsvFileKind,
    DateWindow,
    PreviewSeverity,
    SamsaraShiftRecordDTO,
    ShiftDiffOperation,
    ShiftQualityCode,
)
from src.samsara_csv import (
    CsvImportLimits,
    ParsedShiftRow,
    RawCsvUpload,
    ShiftMatchDecision,
    compute_natural_shift_key,
    export_safe_csv,
    filter_shifts_by_window,
    match_and_diff_shifts,
    parse_duration_to_seconds,
    parse_percentage_decimal,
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


# ==============================================================================
# TASK 8: PACIFIC SHIFTS, DURATIONS, DST, AND TELEMETRY GAPS
# ==============================================================================


def test_parse_durations_gt24h_seconds_and_percentage_precision() -> None:
    """Parses strict HH:MM & HH:MM:SS (>24h included) and preserves Decimal percentage precision."""
    assert parse_duration_to_seconds("631:10") == 2_272_200
    assert parse_duration_to_seconds("612:41:05") == 612 * 3600 + 41 * 60 + 5
    assert parse_duration_to_seconds("00:00") == 0
    assert parse_duration_to_seconds("00:00:01") == 1

    for bad_dur in ("-01:00", "05:60", "05:00:60", "5:5", "abc", ""):
        with pytest.raises(ValueError):
            parse_duration_to_seconds(bad_dur)

    dec2, prec2 = parse_percentage_decimal("0.40%")
    assert dec2 == Decimal("0.40") and prec2 == 2
    dec4, prec4 = parse_percentage_decimal("0.4026%")
    assert dec4 == Decimal("0.4026") and prec4 == 4
    dec0, prec0 = parse_percentage_decimal("0%")
    assert dec0 == Decimal(0) and prec0 == 0

    for bad_pct in ("NaN", "Inf", "-1.0%", "100.01%", "abc"):
        with pytest.raises(ValueError):
            parse_percentage_decimal(bad_pct)


def test_overnight_pacific_shift_and_iso_timestamps() -> None:
    """Resolves overnight PT wall times by event order with UTC elapsed check, and ISO-8601 offsets."""
    headers = [*CSV2_HEADERS, "Speed-tracked driving duration (HH:MM:SS)"]
    row_overnight = [
        *_sample_csv2_row(
            shift_date="2026-12-10",
            on_duty_start="22:30",
            dep="22:45",
            ret="04:15",
            off_duty="04:30",
            drive="05:00",
            duty="06:00",
            brk="01:00",
            speed="00:00:30",
            speed_pct="0.17%",
        ),
        "04:50:00",
    ]
    row_iso = [
        *_sample_csv2_row(
            shift_date="2026-12-10",
            on_duty_start="2026-12-10T14:30:00-08:00",
            dep="2026-12-10T14:35:00-08:00",
            ret="2026-12-10T22:04:00-08:00",
            off_duty="2026-12-10T22:09:00-08:00",
            drive="06:35:00",
            duty="07:39:00",
            brk="01:04:00",
            speed="00:01:00",
            speed_pct="0.26%",
            target="Yes",
        ),
        "06:25:00",
    ]
    res = parse_samsara_csv_file(
        RawCsvUpload("shifts.csv", _make_csv_bytes(headers, [row_overnight, row_iso]))
    )
    assert not res.has_red_issues
    assert len(res.shift_rows) == 2

    sh_ov = res.shift_rows[0]
    assert ShiftQualityCode.OVERNIGHT_RESOLVED in sh_ov.quality_codes
    assert sh_ov.on_duty_start_utc == datetime(2026, 12, 11, 6, 30, tzinfo=UTC)
    assert sh_ov.off_duty_utc == datetime(2026, 12, 11, 12, 30, tzinfo=UTC)
    assert sh_ov.speeding_seconds == 30
    assert sh_ov.speed_tracked_seconds == 4 * 3600 + 50 * 60

    sh_iso = res.shift_rows[1]
    assert sh_iso.on_duty_start_utc == datetime(2026, 12, 10, 22, 30, tzinfo=UTC)
    assert sh_iso.off_duty_utc == datetime(2026, 12, 11, 6, 9, tzinfo=UTC)
    assert sh_iso.target_6h30_achieved is True


def test_dst_spring_forward_gap_and_fall_back_fold_handling() -> None:
    """Detects DST spring-forward gap (RED) and fall-back fold (ambiguous RED, event-order fold=1, ISO unambiguous)."""
    headers = [*CSV2_HEADERS, "Speed-tracked driving duration (HH:MM)"]

    # 1. Spring-forward gap: 2026-03-08 02:30 PT does not exist!
    gap_row = [
        *_sample_csv2_row(
            shift_date="2026-03-08",
            on_duty_start="02:30",
            dep="03:05",
            ret="09:30",
            off_duty="09:40",
        ),
        "06:00",
    ]
    res_gap = parse_samsara_csv_file(
        RawCsvUpload("dst_gap.csv", _make_csv_bytes(headers, [gap_row]))
    )
    assert res_gap.has_red_issues
    gap_issue = res_gap.issues[0]
    assert gap_issue.severity is PreviewSeverity.RED
    assert gap_issue.code == "NONEXISTENT_LOCAL_TIME"
    assert gap_issue.physical_row == 2
    assert gap_issue.field_name == "On-duty start time"

    # 2. Fall-back fold ambiguous legacy wall time: 2026-11-01 01:30 PT (both PDT -07 & PST -08 valid)
    fold_ambig_row = [
        *_sample_csv2_row(
            shift_date="2026-11-01",
            on_duty_start="01:30",
            dep="01:35",
            ret="08:00",
            off_duty="08:10",
        ),
        "06:00",
    ]
    res_fold = parse_samsara_csv_file(
        RawCsvUpload("dst_fold.csv", _make_csv_bytes(headers, [fold_ambig_row]))
    )
    assert res_fold.has_red_issues
    ambig_issues = [i for i in res_fold.issues if i.code == "AMBIGUOUS_LOCAL_TIME"]
    assert len(ambig_issues) >= 1
    assert ambig_issues[0].physical_row == 2
    assert ambig_issues[0].field_name == "On-duty start time"
    assert len(res_fold.shift_rows) == 1
    assert ShiftQualityCode.AMBIGUOUS_LOCAL_TIME in res_fold.shift_rows[0].quality_codes

    # 3. Fall-back fold with explicit ISO-8601 offsets (-07:00 PDT then -08:00 PST) -> unambiguous!
    fold_iso_row = [
        *_sample_csv2_row(
            shift_date="2026-11-01",
            on_duty_start="2026-11-01T01:30:00-07:00",
            dep="2026-11-01T01:30:00-08:00",
            ret="2026-11-01T07:30:00-08:00",
            off_duty="2026-11-01T07:40:00-08:00",
        ),
        "06:00",
    ]
    res_iso = parse_samsara_csv_file(
        RawCsvUpload("dst_iso.csv", _make_csv_bytes(headers, [fold_iso_row]))
    )
    assert not res_iso.has_red_issues
    sh = res_iso.shift_rows[0]
    assert sh.on_duty_start_utc == datetime(2026, 11, 1, 8, 30, tzinfo=UTC)
    assert sh.first_drive_departure_utc == datetime(2026, 11, 1, 9, 30, tzinfo=UTC)

    # 4. Fall-back fold event-order resolution: 01:45 PDT -> 01:15 PST (30 min later, same date!)
    fold_order_row = [
        *_sample_csv2_row(
            shift_date="2026-11-01",
            on_duty_start="2026-11-01T01:45:00-07:00",
            dep="01:15",
            ret="07:30",
            off_duty="07:40",
        ),
        "06:00",
    ]
    res_ord = parse_samsara_csv_file(
        RawCsvUpload("dst_ord.csv", _make_csv_bytes(headers, [fold_order_row]))
    )
    assert not res_ord.has_red_issues
    sh_ord = res_ord.shift_rows[0]
    assert sh_ord.on_duty_start_utc == datetime(2026, 11, 1, 8, 45, tzinfo=UTC)
    assert sh_ord.first_drive_departure_utc == datetime(2026, 11, 1, 9, 15, tzinfo=UTC)
    assert ShiftQualityCode.AMBIGUOUS_LOCAL_TIME in sh_ord.quality_codes


def test_duty_incomplete_missing_tracked_zero_tracked_and_corrupt_time_locations() -> (
    None
):
    """Tests duty_record_incomplete (GREEN_BLUE, never 0), missing tracked (YELLOW), zero tracked, and corrupt times."""
    # 1. Missing duty fields & recognized incomplete note (never infers 0) + missing speed-tracked (YELLOW)
    row_blank_duty = _sample_csv2_row(
        off_duty="", duty="", notes="Incomplete on/off-duty record"
    )
    row_note_only_duty = _sample_csv2_row(
        duty="07:00", notes="Duty log incomplete per ELD sync"
    )
    res_gaps = parse_samsara_csv_file(
        RawCsvUpload(
            "gaps.csv",
            _make_csv_bytes(CSV2_HEADERS, [row_blank_duty, row_note_only_duty]),
        )
    )
    assert not res_gaps.has_red_issues
    assert len(res_gaps.shift_rows) == 2
    for sh in res_gaps.shift_rows:
        assert sh.on_duty_seconds is None
        assert sh.duty_record_incomplete is True
        assert ShiftQualityCode.DUTY_LOG_INCOMPLETE in sh.quality_codes
        assert sh.speed_tracked_seconds is None
        assert ShiftQualityCode.MISSING_SPEED_TRACKED_DENOMINATOR in sh.quality_codes
    assert any(
        i.severity is PreviewSeverity.GREEN_BLUE and i.code == "DUTY_LOG_INCOMPLETE"
        for i in res_gaps.issues
    )
    assert any(
        i.severity is PreviewSeverity.YELLOW
        and i.code == "MISSING_SPEED_TRACKED_DENOMINATOR"
        for i in res_gaps.issues
    )

    # 2. Zero tracked time (00:00 with 00:00 speeding -> valid 0; 00:00 with 00:01 speeding -> RED)
    headers_trk = [*CSV2_HEADERS, "Speed-tracked driving duration (HH:MM)"]
    row_zero_ok = [*_sample_csv2_row(speed="00:00", speed_pct="0.00%"), "00:00"]
    row_zero_bad = [*_sample_csv2_row(speed="00:01", speed_pct="0.27%"), "00:00"]
    row_corrupt_time = [*_sample_csv2_row(dep="25:99"), "06:00"]
    res_edge = parse_samsara_csv_file(
        RawCsvUpload(
            "edges.csv",
            _make_csv_bytes(headers_trk, [row_zero_ok, row_zero_bad, row_corrupt_time]),
        )
    )
    assert len(res_edge.shift_rows) == 1
    assert res_edge.shift_rows[0].speed_tracked_seconds == 0
    reds = [i for i in res_edge.issues if i.severity is PreviewSeverity.RED]
    assert len(reds) == 2
    assert reds[0].physical_row == 3
    assert reds[0].field_name == "Total speeding duration (HH:MM)"
    assert reds[1].physical_row == 4
    assert reds[1].field_name == "Garage departure time (first drive segment start)"


def test_exact_parsing_of_104_shift_scorecard_fixture_and_boundary_dates() -> None:
    """Parses all three fixture CSVs and verifies exact totals, 99/104 duty split, and Dec 8 / Dec 23 exclusion."""
    win = DateWindow(date(2026, 12, 9), date(2026, 12, 22))
    bundle = parse_samsara_uploads(
        [
            RawCsvUpload("drivers.csv", DRIVERS_CSV.read_bytes()),
            RawCsvUpload("shifts.csv", SHIFTS_CSV.read_bytes()),
            RawCsvUpload("hub.csv", HUB_CSV.read_bytes()),
        ],
        reporting_window=win,
    )
    assert not bundle.has_red_issues
    assert len(bundle.yellow_issues) == 0  # fixture includes Speed-tracked column
    assert len(bundle.driver_summaries) == 38
    assert len(bundle.shift_rows) == 106
    assert len(bundle.hub_summaries) == 15

    in_win, excluded = filter_shifts_by_window(bundle.shift_rows, win)
    assert len(in_win) == 104
    assert sorted(s.samsara_shift_id or "" for s in excluded) == ["S105", "S106"]
    assert {s.shift_date for s in excluded} == {date(2026, 12, 8), date(2026, 12, 23)}

    assert sum(s.driving_seconds for s in in_win) == 2_272_200
    complete_duty = [s for s in in_win if not s.duty_record_incomplete]
    incomplete_duty = [s for s in in_win if s.duty_record_incomplete]
    assert len(complete_duty) == 99
    assert len(incomplete_duty) == 5
    assert all(s.on_duty_seconds is None for s in incomplete_duty)
    assert sum(s.on_duty_seconds or 0 for s in complete_duty) == 2_548_260
    assert sum(s.break_seconds for s in in_win) == 399_360
    assert sum(s.speeding_seconds for s in in_win) == 8_880
    assert sum(s.speed_tracked_seconds or 0 for s in in_win) == 2_205_660


# ==============================================================================
# REM-04 — CSV 3 EXACT PHYSICAL ROWS FOR INTRA-FILE & CROSS-FILE DUPLICATES
# ==============================================================================


def test_rem04_csv3_intra_file_conflict_reports_exact_physical_row_after_invalid_row() -> (
    None
):
    """Invalid row 2 must NOT shift the duplicate/conflict physical row off by one."""
    raw = _make_csv_bytes(
        CSV3_HEADERS,
        [
            ["Total drive time (HH:MM)", "10:99", "invalid minutes"],  # row 2 (invalid)
            ["Total Shifts", "104", "n=104"],  # row 3
            ["Total Shifts", "105", "n=105"],  # row 4 (conflict)
        ],
    )
    res = parse_samsara_csv_file(RawCsvUpload("hub.csv", raw))

    invalid = [i for i in res.issues if i.code == "INVALID_FIELD_VALUE"]
    assert [i.physical_row for i in invalid] == [2]

    conflicts = [i for i in res.issues if i.code == "DUPLICATE_HUB_METRIC_IN_BATCH"]
    assert len(conflicts) == 1
    assert conflicts[0].severity is PreviewSeverity.RED
    assert conflicts[0].physical_row == 4
    assert "conflicts with hub.csv row 3" in conflicts[0].reason

    # Only the first parsed row survives, aligned with its exact physical row.
    assert [h.metric_name for h in res.hub_summaries] == ["Total Shifts"]
    assert res.hub_summary_physical_rows == (3,)

    # Identical duplicate after an invalid row also reports the exact rows.
    raw_dedup = _make_csv_bytes(
        CSV3_HEADERS,
        [
            ["Total drive time (HH:MM)", "10:99", "invalid minutes"],  # row 2
            ["Total Shifts", "104", "n=104"],  # row 3
            ["Total Shifts", "104", "n=104"],  # row 4 (identical)
        ],
    )
    res_dedup = parse_samsara_csv_file(RawCsvUpload("hub.csv", raw_dedup))
    dedups = [
        i for i in res_dedup.issues if i.code == "DUPLICATE_HUB_METRIC_DEDUPLICATED"
    ]
    assert len(dedups) == 1
    assert dedups[0].physical_row == 4
    assert "matches row 3" in dedups[0].reason


def test_rem04_csv3_cross_file_conflict_reports_exact_physical_rows_in_both_files() -> (
    None
):
    """Cross-file CSV 3 duplicates carry the real physical rows of BOTH files (no `h_idx + 2`)."""
    hub_1 = _make_csv_bytes(
        CSV3_HEADERS,
        [
            ["Total drive time (HH:MM)", "10:99", "invalid minutes"],  # row 2 (invalid)
            ["Total Shifts", "104", "n=104"],  # row 3
        ],
    )
    hub_2 = _make_csv_bytes(
        CSV3_HEADERS,
        [
            ["Total drive time (HH:MM)", "10:99", "invalid minutes"],  # row 2 (invalid)
            [
                "Avg speeding percentage (pooled)",
                "NaN%",
                "nonfinite",
            ],  # row 3 (invalid)
            ["Total Shifts", "105", "n=105"],  # row 4 (conflict)
        ],
    )
    hub_3 = _make_csv_bytes(
        CSV3_HEADERS,
        [
            [
                "Avg speeding percentage (pooled)",
                "NaN%",
                "nonfinite",
            ],  # row 2 (invalid)
            ["Total Shifts", "104", "n=104"],  # row 3 (identical to hub_1 row 3)
        ],
    )
    bundle = parse_samsara_uploads(
        [
            RawCsvUpload("hub_1.csv", hub_1),
            RawCsvUpload("hub_2.csv", hub_2),
            RawCsvUpload("hub_3.csv", hub_3),
        ]
    )

    per_file = {f.filename: f for f in bundle.files}
    assert per_file["hub_1.csv"].hub_summary_physical_rows == (3,)
    assert per_file["hub_2.csv"].hub_summary_physical_rows == (4,)
    assert per_file["hub_3.csv"].hub_summary_physical_rows == (3,)

    conflicts = [i for i in bundle.issues if i.code == "DUPLICATE_HUB_METRIC_IN_BATCH"]
    assert len(conflicts) == 1
    assert conflicts[0].severity is PreviewSeverity.RED
    assert conflicts[0].filename == "hub_2.csv"
    assert conflicts[0].physical_row == 4
    assert "conflicts with hub_1.csv row 3" in conflicts[0].reason

    dedups = [i for i in bundle.issues if i.code == "DUPLICATE_HUB_METRIC_DEDUPLICATED"]
    assert len(dedups) == 1
    assert dedups[0].severity is PreviewSeverity.GREEN_BLUE
    assert dedups[0].filename == "hub_3.csv"
    assert dedups[0].physical_row == 3
    assert "matches hub_1.csv row 3" in dedups[0].reason

    # Exactly one authoritative `Total Shifts` survives batch-level dedup.
    assert [h.metric_name for h in bundle.hub_summaries] == ["Total Shifts"]


# ==============================================================================
# REM-05 NIT — REJECTED CHECK #3 ROW MUST NOT POISON `seen_incoming_sids`
# ==============================================================================


def _rem05_shift_row(
    *,
    physical_row: int,
    driver_name: str,
    shift_id: str | None,
    shift_date: date = date(2026, 12, 10),
    driving_seconds: int = 22_500,
) -> ParsedShiftRow:
    return ParsedShiftRow(
        physical_row=physical_row,
        source_filename="shifts.csv",
        source_driver_name=driver_name,
        shift_date=shift_date,
        driving_seconds=driving_seconds,
        break_seconds=3_840,
        speeding_seconds=60,
        on_duty_seconds=26_340,
        speed_tracked_seconds=21_900,
        on_duty_start_utc=datetime(
            shift_date.year, shift_date.month, shift_date.day, 14, 0, tzinfo=UTC
        ),
        first_drive_departure_utc=datetime(
            shift_date.year, shift_date.month, shift_date.day, 14, 5, tzinfo=UTC
        ),
        last_drive_return_utc=datetime(
            shift_date.year, shift_date.month, shift_date.day, 21, 0, tzinfo=UTC
        ),
        off_duty_utc=datetime(
            shift_date.year, shift_date.month, shift_date.day, 21, 10, tzinfo=UTC
        ),
        samsara_shift_id=shift_id,
        displayed_speeding_pct=Decimal("0.27"),
        displayed_speeding_precision=2,
    )


def _rem05_existing_from_parsed(
    sh: ParsedShiftRow, ident: CanonicalDriverIdentity, *, record_id: int
) -> SamsaraShiftRecordDTO:
    nat_key = compute_natural_shift_key(
        driver_identity=ident,
        shift_date=sh.shift_date,
        on_duty_start_utc=sh.on_duty_start_utc,
        first_drive_departure_utc=sh.first_drive_departure_utc,
        last_drive_return_utc=sh.last_drive_return_utc,
        off_duty_utc=sh.off_duty_utc,
        samsara_shift_id=sh.samsara_shift_id,
    )
    return SamsaraShiftRecordDTO(
        driver_identity=ident,
        shift_date=sh.shift_date,
        driving_seconds=sh.driving_seconds,
        break_seconds=sh.break_seconds,
        speeding_seconds=sh.speeding_seconds,
        natural_shift_key=nat_key,
        on_duty_seconds=sh.on_duty_seconds,
        speed_tracked_seconds=sh.speed_tracked_seconds,
        on_duty_start_utc=sh.on_duty_start_utc,
        first_drive_departure_utc=sh.first_drive_departure_utc,
        last_drive_return_utc=sh.last_drive_return_utc,
        off_duty_utc=sh.off_duty_utc,
        duty_record_incomplete=sh.duty_record_incomplete,
        quality_codes=sh.quality_codes,
        samsara_shift_id=sh.samsara_shift_id,
        shift_record_id=record_id,
        source_import_batch_id=1,
        last_updated_batch_id=1,
        version=1,
        displayed_speeding_pct=sh.displayed_speeding_pct,
        data_notes_sanitized=sh.data_notes_sanitized,
    )


def test_rem05_rejected_duplicate_target_row_does_not_emit_spurious_shift_id_collision() -> (
    None
):
    """A row rejected by check #3 (`DUPLICATE_SHIFT_MATCH_TARGET`) must not reserve its Shift ID."""
    avery = CanonicalDriverIdentity.for_scheduler("Avery")
    dana = CanonicalDriverIdentity.for_scheduler("Dana")
    resolved = {"name:avery": avery, "name:dana": dana}

    ex_sh100 = _rem05_existing_from_parsed(
        _rem05_shift_row(physical_row=2, driver_name="Avery", shift_id="SH-100"),
        avery,
        record_id=10,
    )

    # Row 2 claims SH-100's existing shift (sid match + update).
    row_2 = _rem05_shift_row(
        physical_row=2, driver_name="Avery", shift_id="SH-100", driving_seconds=22_000
    )
    # Row 3 explicitly targets the SAME existing shift carrying a brand-new SH-NEW
    # -> passes checks #1/#2 but is rejected by check #3 DUPLICATE_SHIFT_MATCH_TARGET.
    row_3 = _rem05_shift_row(
        physical_row=3, driver_name="Avery", shift_id="SH-NEW", driving_seconds=23_000
    )
    # Row 4 legitimately inserts a distinct Dana shift carrying SH-NEW.
    row_4 = _rem05_shift_row(
        physical_row=4,
        driver_name="Dana",
        shift_id="SH-NEW",
        shift_date=date(2026, 12, 11),
    )

    res = match_and_diff_shifts(
        shift_rows=[row_2, row_3, row_4],
        resolved_identities=resolved,
        existing_shifts=[ex_sh100],
        match_decisions=[
            ShiftMatchDecision(
                incoming_row_key="shifts.csv:3",
                action="match_existing",
                target_logical_shift_key=ex_sh100.natural_shift_key,
            )
        ],
    )

    dup_target = [i for i in res.issues if i.code == "DUPLICATE_SHIFT_MATCH_TARGET"]
    assert [i.physical_row for i in dup_target] == [3]
    assert all(i.severity is PreviewSeverity.RED for i in dup_target)

    # Zero false SHIFT_ID_COLLISION on row 4 (or anywhere else).
    collisions = [i for i in res.issues if i.code == "SHIFT_ID_COLLISION"]
    assert collisions == [], collisions

    # Row 2 -> UPDATE of SH-100, row 4 -> INSERT of Dana's SH-NEW shift.
    assert res.update_count == 1
    assert res.insert_count == 1
    inserted = [d for d in res.diffs if d.operation is ShiftDiffOperation.INSERT]
    assert len(inserted) == 1
    assert inserted[0].after is not None
    assert inserted[0].after.samsara_shift_id == "SH-NEW"
    assert inserted[0].driver_identity == dana

    # Negative control: a genuine in-batch duplicate SH-NEW on two distinct ACCEPTED-path
    # rows (Dana row 4 inserted first, Avery row 5) still collides on the later row.
    row_5 = _rem05_shift_row(
        physical_row=5,
        driver_name="Avery",
        shift_id="SH-NEW",
        shift_date=date(2026, 12, 12),
    )
    res_dup = match_and_diff_shifts(
        shift_rows=[row_4, row_5],
        resolved_identities=resolved,
        existing_shifts=[ex_sh100],
    )
    dup_collisions = [i for i in res_dup.issues if i.code == "SHIFT_ID_COLLISION"]
    assert [i.physical_row for i in dup_collisions] == [5]
    assert "conflicts with shifts.csv:4" in dup_collisions[0].reason


def test_rem05_rejected_natural_key_collision_row_does_not_poison_seen_incoming_sids() -> (
    None
):
    """A row rejected by check #4 (`NATURAL_SHIFT_KEY_COLLISION`) must not reserve its Shift ID."""
    from dataclasses import replace

    avery = CanonicalDriverIdentity.for_scheduler("Avery")
    dana = CanonicalDriverIdentity.for_scheduler("Dana")
    resolved = {"name:avery": avery, "name:dana": dana}

    row_2 = _rem05_shift_row(physical_row=2, driver_name="Avery", shift_id="SH-888")
    # Stored shift previously had SH-888 cleared (samsara_shift_id=None), while its
    # natural_shift_key still carries `...|sid:SH-888`.
    existing_cleared = replace(
        _rem05_existing_from_parsed(row_2, avery, record_id=20),
        samsara_shift_id=None,
    )
    row_3 = _rem05_shift_row(
        physical_row=3,
        driver_name="Dana",
        shift_id="SH-888",
        shift_date=date(2026, 12, 11),
    )

    res = match_and_diff_shifts(
        shift_rows=[row_2, row_3],
        resolved_identities=resolved,
        existing_shifts=[existing_cleared],
        match_decisions=[
            ShiftMatchDecision(
                incoming_row_key="shifts.csv:2",
                action="insert_new",
                target_logical_shift_key=None,
            )
        ],
    )

    nat_collisions = [i for i in res.issues if i.code == "NATURAL_SHIFT_KEY_COLLISION"]
    assert [i.physical_row for i in nat_collisions] == [2]
    assert [i for i in res.issues if i.code == "SHIFT_ID_COLLISION"] == []
    assert res.insert_count == 1
