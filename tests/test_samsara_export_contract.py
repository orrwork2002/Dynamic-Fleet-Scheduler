"""Contract tests for the canonical Samsara AI export prompt (`docs/SAMSARA_AI_EXPORT_PROMPT.md`, Row 28a).

Exercises the real `src/samsara_csv.py` parser and `src/samsara_preview.py` reconciliation
pipeline against the literal CSV 1, CSV 2, and CSV 3 header records extracted dynamically
from `docs/SAMSARA_AI_EXPORT_PROMPT.md` with zero mocked local `src/` collaborators:
- SHA-256 / non-empty integrity of `docs/SAMSARA_AI_EXPORT_PROMPT.md` and privacy/PII guard.
- Exact `detect_csv_kind_from_headers` and `parse_samsara_csv_file` routing for all 3
  dynamically extracted header records with zero RED errors.
- Documented optional columns (Samsara driver ID, Shift ID, Speed-tracked driving duration,
  UTC-offset ISO-8601 timestamps, speeding decimal precision) parsed when present AND
  handled cleanly when omitted without fabricating missing denominators.
- Explicit reporting-period coverage rule: clean reconciliation with explicit window,
  no fabrication of speed-tracked denominators from total driving duration or CSV 3, and
  withheld summary bridging when explicit reporting window is omitted.
- Negative falsification: dropping or corrupting a required header in any of the 3
  extracted header records produces a RED line-1 issue in `parse_samsara_csv_file`.
"""

from __future__ import annotations

import csv
import hashlib
import io
import re
from collections.abc import AsyncGenerator
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from src.auth import AuthContext
from src.database import Base, DriverProfileORM
from src.performance_models import (
    CsvFileKind,
    DateWindow,
    PreviewSeverity,
    ShiftQualityCode,
    SpeedingProvenance,
    SummaryValidationResult,
)
from src.samsara_csv import (
    DROPPED_ADDRESS_HEADERS,
    RawCsvUpload,
    detect_csv_kind_from_headers,
    normalize_header_name,
    parse_samsara_csv_file,
)
from src.samsara_preview import (
    reconcile_import_proposal,
    resolve_import_proposal_in_session,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
PROMPT_PATH = REPO_ROOT / "docs" / "SAMSARA_AI_EXPORT_PROMPT.md"
EXPECTED_PROMPT_SHA256 = (
    "8f78ec7e895314b0fabd5e250903757957bd1f7fe20f806cc8bbcb64e395f6ea"
)

_MGR = AuthContext.manager("fleet.manager@example.com")
_REPORTING_WINDOW = DateWindow(
    start_date=date(2026, 12, 9),
    end_date=date(2026, 12, 22),
)


def _extract_prompt_code_block(markdown_text: str) -> str:
    match = re.search(r"```text\r?\n(.*?)\r?\n```", markdown_text, flags=re.DOTALL)
    assert match is not None, "Expected a fenced ```text block in export prompt"
    return match.group(1)


def _extract_prompt_headers() -> dict[CsvFileKind, list[str]]:
    """Dynamically extracts the three literal CSV header records from the prompt doc."""
    text = PROMPT_PATH.read_text(encoding="utf-8")
    block = _extract_prompt_code_block(text)
    lines = block.splitlines()

    markers: tuple[tuple[str, CsvFileKind], ...] = (
        ("CSV 1", CsvFileKind.DRIVER_SUMMARY),
        ("CSV 2", CsvFileKind.SHIFT_RECORDS),
        ("CSV 3", CsvFileKind.HUB_SUMMARY),
    )
    extracted: dict[CsvFileKind, list[str]] = {}
    for prefix, kind in markers:
        idx = next(
            (i for i, line in enumerate(lines) if line.startswith(prefix)),
            None,
        )
        assert idx is not None, f"Missing '{prefix}' section in {PROMPT_PATH}"
        header_line = next(
            (line for line in lines[idx + 1 :] if line.strip()),
            None,
        )
        assert header_line is not None, f"Missing header line after '{prefix}'"
        parsed_rows = list(csv.reader(io.StringIO(header_line, newline="")))
        assert len(parsed_rows) == 1, f"Expected single CSV header row for {prefix}"
        extracted[kind] = parsed_rows[0]

    return extracted


def _encode_csv(headers: list[str], rows: list[list[str]]) -> bytes:
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(headers)
    for row in rows:
        writer.writerow(row)
    return buf.getvalue().encode("utf-8")


@pytest_asyncio.fixture
async def db_engine() -> AsyncGenerator[AsyncEngine, None]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def db_session(db_engine: AsyncEngine) -> AsyncGenerator[AsyncSession, None]:
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session:
        session.add(
            DriverProfileORM(
                name="Synthetic Driver A",
                shift_type="Morning",
                status="Active",
                roster_order=0,
            )
        )
        await session.flush()
        yield session


def test_prompt_integrity_checksum_and_privacy_contract() -> None:
    """Verifies exact SHA-256, non-empty content, and zero required PII/address columns."""
    assert PROMPT_PATH.is_file(), f"Missing canonical prompt file: {PROMPT_PATH}"
    raw_bytes = PROMPT_PATH.read_bytes()
    assert len(raw_bytes) > 0
    actual_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    assert actual_sha256 == EXPECTED_PROMPT_SHA256

    prompt_text = raw_bytes.decode("utf-8")
    lower_text = prompt_text.lower()
    # Explicit privacy directives and zero live PII tokens.
    assert "do not include addresses, route locations, employee emails" in lower_text
    assert "keep the two legacy address columns empty for compatibility" in lower_text
    assert "synthetic csvs" in lower_text
    assert "@" not in prompt_text
    assert not re.search(r"\b\d{3}-\d{3}-\d{4}\b", prompt_text)

    headers_by_kind = _extract_prompt_headers()
    forbidden_header_tokens = ("email", "phone", "ssn", "medical", "manager note")
    for kind, headers in headers_by_kind.items():
        norm_headers = [normalize_header_name(h) for h in headers]
        for token in forbidden_header_tokens:
            assert all(token not in h for h in norm_headers), (
                f"Forbidden PII column matching {token!r} found in {kind}: {headers}"
            )
        address_headers = [h for h in norm_headers if "address" in h]
        if kind is CsvFileKind.SHIFT_RECORDS:
            assert set(address_headers) == DROPPED_ADDRESS_HEADERS
        else:
            assert address_headers == []


def test_extracted_prompt_headers_detect_and_parse_cleanly() -> None:
    """Every literal header record extracted from the prompt routes cleanly with 0 errors."""
    headers_by_kind = _extract_prompt_headers()

    for expected_kind, headers in headers_by_kind.items():
        detected_kind, col_map, missing_req, extra_cols = detect_csv_kind_from_headers(
            headers
        )
        assert detected_kind is expected_kind
        assert missing_req == ()
        assert extra_cols == ()
        assert len(col_map) == len(headers)

    # CSV 1 with synthetic row (including >24h total drive time).
    csv1_headers = headers_by_kind[CsvFileKind.DRIVER_SUMMARY]
    csv1_bytes = _encode_csv(
        csv1_headers,
        [
            [
                "Synthetic Driver A",
                "Active",
                "4",
                "26:40",
                "06:40",
                "08:30",
                "06:15",
                "14:45",
                "00:30",
                "1.25%",
                "00:20",
                "4",
                "100.0%",
                "0",
                "0",
                "",
            ]
        ],
    )
    res1 = parse_samsara_csv_file(
        RawCsvUpload("unrelated_a.csv", csv1_bytes),
        reporting_window=_REPORTING_WINDOW,
    )
    assert res1.file_kind is CsvFileKind.DRIVER_SUMMARY
    assert not res1.has_red_issues
    assert res1.issues == ()
    assert len(res1.parsed_driver_summaries) == 1
    assert res1.parsed_driver_summaries[0].total_drive_seconds == 26 * 3600 + 40 * 60

    # CSV 2 with documented optional columns appended -> 0 issues total.
    csv2_headers = [
        *headers_by_kind[CsvFileKind.SHIFT_RECORDS],
        "Samsara driver ID",
        "Shift ID",
        "Speed-tracked driving duration (HH:MM)",
    ]
    csv2_bytes = _encode_csv(
        csv2_headers,
        [
            [
                "Synthetic Driver A",
                "2026-12-10",
                "2026-12-10T06:00:00-08:00",
                "2026-12-10T06:15:00-08:00",
                "2026-12-10T14:15:00-08:00",
                "2026-12-10T14:30:00-08:00",
                "06:40",
                "08:30",
                "00:30",
                "00:05",
                "1.250%",
                "Yes",
                "",
                "",
                "",
                "SAMSARA-001",
                "SHIFT-1001",
                "06:40",
            ]
        ],
    )
    res2 = parse_samsara_csv_file(RawCsvUpload("unrelated_b.csv", csv2_bytes))
    assert res2.file_kind is CsvFileKind.SHIFT_RECORDS
    assert not res2.has_red_issues
    assert res2.issues == ()
    assert len(res2.shift_rows) == 1

    # CSV 3 with synthetic hub metrics.
    csv3_headers = headers_by_kind[CsvFileKind.HUB_SUMMARY]
    csv3_bytes = _encode_csv(
        csv3_headers,
        [
            [
                "Total shifts worked",
                "1",
                "2026-12-09 to 2026-12-22; 1 eligible shift",
            ],
            [
                "Total drive time (HH:MM)",
                "06:40",
                "2026-12-09 to 2026-12-22; 1 eligible shift",
            ],
        ],
    )
    res3 = parse_samsara_csv_file(RawCsvUpload("unrelated_c.csv", csv3_bytes))
    assert res3.file_kind is CsvFileKind.HUB_SUMMARY
    assert not res3.has_red_issues
    assert res3.issues == ()
    assert len(res3.hub_summaries) == 2


def test_documented_optional_columns_present_and_omitted() -> None:
    """Verifies optional columns parse when present and degrade cleanly when omitted."""
    headers_by_kind = _extract_prompt_headers()

    # 1. Present: driver ID, shift ID, speed-tracked duration, UTC-offset overnight timestamps, precision.
    csv1_with_id = [*headers_by_kind[CsvFileKind.DRIVER_SUMMARY], "Samsara driver ID"]
    res1_present = parse_samsara_csv_file(
        RawCsvUpload(
            "c1_opt.csv",
            _encode_csv(
                csv1_with_id,
                [
                    [
                        "Synthetic Driver A",
                        "Active",
                        "1",
                        "06:40",
                        "06:40",
                        "08:30",
                        "18:15",
                        "02:00",
                        "00:30",
                        "1.235%",
                        "00:05",
                        "1",
                        "100.0%",
                        "0",
                        "0",
                        "",
                        "SAMSARA-A1",
                    ]
                ],
            ),
        ),
        reporting_window=_REPORTING_WINDOW,
    )
    assert res1_present.issues == ()
    row1 = res1_present.parsed_driver_summaries[0]
    assert row1.external_samsara_id == "SAMSARA-A1"
    assert row1.source_identity_key == "id:SAMSARA-A1"
    assert row1.pooled_speeding_pct == Decimal("1.235")
    assert row1.pooled_speeding_precision == 3

    csv2_with_opts = [
        *headers_by_kind[CsvFileKind.SHIFT_RECORDS],
        "Samsara driver ID",
        "Shift ID",
        "Speed-tracked driving duration (HH:MM)",
    ]
    res2_present = parse_samsara_csv_file(
        RawCsvUpload(
            "c2_opt.csv",
            _encode_csv(
                csv2_with_opts,
                [
                    [
                        "Synthetic Driver A",
                        "2026-12-10",
                        "2026-12-10T18:00:00-08:00",
                        "2026-12-10T18:15:00-08:00",
                        "2026-12-11T01:45:00-08:00",
                        "2026-12-11T02:00:00-08:00",
                        "06:40",
                        "08:00",
                        "00:30",
                        "00:05",
                        "1.235%",
                        "Yes",
                        "",
                        "",
                        "",
                        "SAMSARA-A1",
                        "SHIFT-OVN-1",
                        "06:40",
                    ]
                ],
            ),
        )
    )
    assert not res2_present.has_red_issues
    assert res2_present.issues == ()
    sh_present = res2_present.shift_rows[0]
    assert sh_present.external_samsara_id == "SAMSARA-A1"
    assert sh_present.samsara_shift_id == "SHIFT-OVN-1"
    assert sh_present.speed_tracked_seconds == 6 * 3600 + 40 * 60
    assert sh_present.displayed_speeding_pct == Decimal("1.235")
    assert sh_present.displayed_speeding_precision == 3
    assert sh_present.on_duty_start_utc == datetime(2026, 12, 11, 2, 0, tzinfo=UTC)
    assert sh_present.off_duty_utc == datetime(2026, 12, 11, 10, 0, tzinfo=UTC)
    assert ShiftQualityCode.OVERNIGHT_RESOLVED in sh_present.quality_codes

    # 2. Omitted: base prompt headers only (no optional columns, blank duty start/finish/duration).
    res1_omitted = parse_samsara_csv_file(
        RawCsvUpload(
            "c1_base.csv",
            _encode_csv(
                headers_by_kind[CsvFileKind.DRIVER_SUMMARY],
                [
                    [
                        "Synthetic Driver A",
                        "Deactivated",
                        "0",
                        "00:00",
                        "",
                        "",
                        "",
                        "",
                        "",
                        "",
                        "",
                        "0",
                        "",
                        "0",
                        "0",
                        "No shifts in window",
                    ]
                ],
            ),
        ),
        reporting_window=_REPORTING_WINDOW,
    )
    assert res1_omitted.issues == ()
    assert res1_omitted.parsed_driver_summaries[0].external_samsara_id is None
    assert res1_omitted.parsed_driver_summaries[0].total_shifts_worked == 0

    res2_omitted = parse_samsara_csv_file(
        RawCsvUpload(
            "c2_base.csv",
            _encode_csv(
                headers_by_kind[CsvFileKind.SHIFT_RECORDS],
                [
                    [
                        "Synthetic Driver A",
                        "2026-12-10",
                        "",
                        "06:15",
                        "14:15",
                        "",
                        "06:40",
                        "",
                        "00:30",
                        "00:05",
                        "1.25%",
                        "Yes",
                        "",
                        "",
                        "Incomplete duty log",
                    ]
                ],
            ),
        )
    )
    assert not res2_omitted.has_red_issues
    sh_omitted = res2_omitted.shift_rows[0]
    assert sh_omitted.external_samsara_id is None
    assert sh_omitted.samsara_shift_id is None
    assert sh_omitted.speed_tracked_seconds is None
    assert sh_omitted.on_duty_seconds is None
    assert sh_omitted.duty_record_incomplete is True
    assert sh_omitted.driving_seconds == 6 * 3600 + 40 * 60
    assert sh_omitted.break_seconds == 30 * 60
    assert (
        ShiftQualityCode.MISSING_SPEED_TRACKED_DENOMINATOR in sh_omitted.quality_codes
    )
    assert ShiftQualityCode.DUTY_LOG_INCOMPLETE in sh_omitted.quality_codes
    assert any(
        i.severity is PreviewSeverity.YELLOW
        and i.code == "MISSING_SPEED_TRACKED_DENOMINATOR"
        for i in res2_omitted.issues
    )


@pytest.mark.asyncio
async def test_reporting_period_reconciliation_and_no_denominator_fabrication(
    db_session: AsyncSession,
) -> None:
    """Verifies explicit reporting period reconciliation, CSV 1 bridge, and zero fabrication."""
    headers_by_kind = _extract_prompt_headers()
    csv1_headers = headers_by_kind[CsvFileKind.DRIVER_SUMMARY]
    csv2_base_headers = headers_by_kind[CsvFileKind.SHIFT_RECORDS]
    csv2_full_headers = [
        *csv2_base_headers,
        "Samsara driver ID",
        "Shift ID",
        "Speed-tracked driving duration (HH:MM)",
    ]
    csv3_headers = headers_by_kind[CsvFileKind.HUB_SUMMARY]

    # Case A: Full prompt-shaped 3-file export with explicit reporting period -> clean GREEN.
    csv1_with_id_upload = RawCsvUpload(
        "drivers_with_id.csv",
        _encode_csv(
            [*csv1_headers, "Samsara driver ID"],
            [
                [
                    "Synthetic Driver A",
                    "Active",
                    "1",
                    "06:40",
                    "06:40",
                    "08:30",
                    "06:15",
                    "14:15",
                    "00:30",
                    "1.25%",
                    "00:05",
                    "1",
                    "100.0%",
                    "0",
                    "0",
                    "",
                    "DRV-A",
                ]
            ],
        ),
    )
    csv1_upload = RawCsvUpload(
        "drivers.csv",
        _encode_csv(
            csv1_headers,
            [
                [
                    "Synthetic Driver A",
                    "Active",
                    "1",
                    "06:40",
                    "06:40",
                    "08:30",
                    "06:15",
                    "14:15",
                    "00:30",
                    "1.25%",
                    "00:05",
                    "1",
                    "100.0%",
                    "0",
                    "0",
                    "",
                ]
            ],
        ),
    )
    csv2_tracked_upload = RawCsvUpload(
        "shifts.csv",
        _encode_csv(
            csv2_full_headers,
            [
                [
                    "Synthetic Driver A",
                    "2026-12-10",
                    "2026-12-10T06:00:00-08:00",
                    "2026-12-10T06:15:00-08:00",
                    "2026-12-10T14:15:00-08:00",
                    "2026-12-10T14:30:00-08:00",
                    "06:40",
                    "08:30",
                    "00:30",
                    "00:05",
                    "1.25%",
                    "Yes",
                    "",
                    "",
                    "",
                    "DRV-A",
                    "SHF-1",
                    "06:40",
                ]
            ],
        ),
    )
    csv3_upload = RawCsvUpload(
        "hub.csv",
        _encode_csv(
            csv3_headers,
            [
                ["Total shifts worked", "1", "2026-12-09 to 2026-12-22; 1 shift"],
                ["Total drive time (HH:MM)", "06:40", "2026-12-09 to 2026-12-22"],
                [
                    "Speed-tracked driving duration (HH:MM)",
                    "06:40",
                    "2026-12-09 to 2026-12-22",
                ],
                [
                    "Avg speeding percentage (pooled)",
                    "1.25%",
                    "2026-12-09 to 2026-12-22",
                ],
            ],
        ),
    )

    prop_full = await resolve_import_proposal_in_session(
        db_session,
        (csv1_with_id_upload, csv2_tracked_upload, csv3_upload),
        auth_context=_MGR,
        selected_window=_REPORTING_WINDOW,
    )
    rec_full = reconcile_import_proposal(prop_full)
    assert rec_full.red_count == 0
    assert rec_full.yellow_count == 0
    assert len(rec_full.driver_validations) == 1
    assert (
        rec_full.driver_validations[0].validation_result
        is SummaryValidationResult.VALIDATED
    )
    driver_key = rec_full.accepted_shifts_in_window[0].driver_identity.canonical_key
    assert (
        rec_full.driver_safety_by_key[driver_key].provenance
        is SpeedingProvenance.EXACT_SHIFT
    )
    assert rec_full.driver_safety_by_key[driver_key].pooled_speeding_pct == Decimal(
        "1.25"
    )

    # Case B: CSV 2 missing tracked duration + CSV 3 present (NO CSV 1) ->
    # MUST NOT fabricate denominator from total driving duration or CSV 3!
    csv2_untracked_upload = RawCsvUpload(
        "shifts_untracked.csv",
        _encode_csv(
            csv2_base_headers,
            [
                [
                    "Synthetic Driver A",
                    "2026-12-10",
                    "2026-12-10T06:00:00-08:00",
                    "2026-12-10T06:15:00-08:00",
                    "2026-12-10T14:15:00-08:00",
                    "2026-12-10T14:30:00-08:00",
                    "06:40",
                    "08:30",
                    "00:30",
                    "00:05",
                    "1.25%",
                    "Yes",
                    "",
                    "",
                    "",
                ]
            ],
        ),
    )
    prop_untracked = await resolve_import_proposal_in_session(
        db_session,
        (csv2_untracked_upload, csv3_upload),
        auth_context=_MGR,
        selected_window=_REPORTING_WINDOW,
    )
    rec_untracked = reconcile_import_proposal(prop_untracked)
    assert rec_untracked.red_count == 0
    assert rec_untracked.yellow_count > 0
    assert rec_untracked.accepted_shifts_in_window[0].speed_tracked_seconds is None
    assert (
        rec_untracked.driver_safety_by_key[driver_key].provenance
        is SpeedingProvenance.UNAVAILABLE
    )
    assert rec_untracked.driver_safety_by_key[driver_key].pooled_speeding_pct is None
    assert rec_untracked.hub_safety.provenance is SpeedingProvenance.UNAVAILABLE
    assert rec_untracked.hub_safety.pooled_speeding_pct is None
    assert any(
        i.severity is PreviewSeverity.YELLOW
        and i.code == "MISSING_SPEED_TRACKED_DENOMINATOR_UNAVAILABLE"
        for i in rec_untracked.issues
    )

    # Case C: CSV 2 missing tracked duration + reconciled CSV 1 with explicit window ->
    # Yellow bridged (`VALIDATED_CSV1_BRIDGE`), still no fabricated shift denominator.
    prop_bridged = await resolve_import_proposal_in_session(
        db_session,
        (csv1_upload, csv2_untracked_upload),
        auth_context=_MGR,
        selected_window=_REPORTING_WINDOW,
    )
    rec_bridged = reconcile_import_proposal(prop_bridged)
    assert rec_bridged.red_count == 0
    assert rec_bridged.yellow_count > 0
    assert rec_bridged.accepted_shifts_in_window[0].speed_tracked_seconds is None
    assert (
        rec_bridged.driver_safety_by_key[driver_key].provenance
        is SpeedingProvenance.VALIDATED_CSV1_BRIDGE
    )
    assert rec_bridged.driver_safety_by_key[driver_key].pooled_speeding_pct == Decimal(
        "1.25"
    )
    assert any(
        i.severity is PreviewSeverity.YELLOW
        and i.code == "MISSING_SPEED_TRACKED_DENOMINATOR_BRIDGED"
        for i in rec_bridged.issues
    )

    # Case D: Missing explicit reporting window with CSV 1 + untracked CSV 2 ->
    # Summary validation and CSV 1 speed bridging are withheld.
    prop_no_win = await resolve_import_proposal_in_session(
        db_session,
        (csv1_upload, csv2_untracked_upload),
        auth_context=_MGR,
        selected_window=None,
    )
    rec_no_win = reconcile_import_proposal(prop_no_win)
    assert rec_no_win.red_count == 0
    assert rec_no_win.yellow_count > 0
    assert (
        rec_no_win.driver_safety_by_key[driver_key].provenance
        is SpeedingProvenance.UNAVAILABLE
    )
    assert any(
        i.severity is PreviewSeverity.YELLOW
        and i.code == "SUMMARY_REPORTING_WINDOW_MISSING"
        for i in rec_no_win.issues
    )


@pytest.mark.parametrize(
    ("kind", "target_header", "mode"),
    [
        (CsvFileKind.DRIVER_SUMMARY, "Total shifts worked", "drop"),
        (CsvFileKind.DRIVER_SUMMARY, "Total drive time (HH:MM)", "corrupt"),
        (CsvFileKind.SHIFT_RECORDS, "Shift date (PT, date shift began)", "drop"),
        (CsvFileKind.SHIFT_RECORDS, "Total driving duration (HH:MM)", "corrupt"),
        (CsvFileKind.HUB_SUMMARY, "Basis / note", "drop"),
        (CsvFileKind.HUB_SUMMARY, "Value", "corrupt"),
    ],
)
def test_corrupting_or_dropping_required_header_fails_with_red_line_1(
    kind: CsvFileKind,
    target_header: str,
    mode: str,
) -> None:
    """Negative falsification: dropping/corrupting any required header causes RED line-1 failure."""
    headers = list(_extract_prompt_headers()[kind])
    assert target_header in headers

    if mode == "drop":
        mutated_headers = [h for h in headers if h != target_header]
    else:
        mutated_headers = [
            "Corrupted Required Column" if h == target_header else h for h in headers
        ]

    res = parse_samsara_csv_file(
        RawCsvUpload(f"broken_{kind.value}.csv", _encode_csv(mutated_headers, []))
    )
    assert res.has_red_issues
    line1_red = [
        issue
        for issue in res.issues
        if issue.severity is PreviewSeverity.RED and issue.physical_row == 1
    ]
    assert line1_red, f"Expected RED issue on line 1, got: {res.issues}"
    assert any(
        issue.code in {"MISSING_REQUIRED_HEADER", "UNRECOGNIZED_FILE_SIGNATURE"}
        for issue in line1_red
    )
