"""Pure-Python Samsara CSV detection, bounded parsing, sanitization, and matching (`D-014h`).

Handles multi-file Samsara CSV ingestion (CSV 1 Driver Summary, CSV 2 Individual Shift
Records, CSV 3 Hub Summary) strictly by normalized header signatures, enforcing explicit
resource bounds before expansion and dropping street-address columns at parse time.

Zero `streamlit`, zero `sqlalchemy`/DB, and zero `src.performance_engine` imports.
"""

from __future__ import annotations

import csv
import hashlib
import io
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import PurePosixPath, PureWindowsPath
from zoneinfo import ZoneInfo

from src.models import normalize_driver_name
from src.performance_models import (
    CsvFileKind,
    DateWindow,
    PreviewIssue,
    PreviewSeverity,
    SamsaraDriverSummaryDTO,
    SamsaraHubSummaryDTO,
    ShiftQualityCode,
    SummaryValidationResult,
)
from src.ranking_engine import sanitize_csv_text_cell

HUB_TIMEZONE_NAME: str = "America/Los_Angeles"
HUB_TZ: ZoneInfo = ZoneInfo(HUB_TIMEZONE_NAME)

# Explicit default resource bounds (enforced before expensive expansion).
DEFAULT_MAX_FILES: int = 10
DEFAULT_MAX_BYTES_PER_FILE: int = 5 * 1024 * 1024  # 5 MiB
DEFAULT_MAX_ROWS_PER_FILE: int = 20_000
DEFAULT_MAX_FIELD_LENGTH: int = 2_048

# Duration regex: strict HH:MM or HH:MM:SS (hours may exceed 24, e.g. 631:10).
_DURATION_RE = re.compile(r"^(?P<h>\d+):(?P<m>\d{2})(?::(?P<s>\d{2}))?$")
_INT_RE = re.compile(r"^\d+$")
_PERCENT_RE = re.compile(r"^(?P<num>[+-]?(?:\d+(?:\.\d+)?|\.\d+))\s*%?$")
_WS_RE = re.compile(r"\s+")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


@dataclass(frozen=True)
class CsvImportLimits:
    """Explicit resource limits enforced before expensive CSV parsing/expansion."""

    max_files: int = DEFAULT_MAX_FILES
    max_bytes_per_file: int = DEFAULT_MAX_BYTES_PER_FILE
    max_rows_per_file: int = DEFAULT_MAX_ROWS_PER_FILE
    max_field_length: int = DEFAULT_MAX_FIELD_LENGTH

    def __post_init__(self) -> None:
        for attr in (
            "max_files",
            "max_bytes_per_file",
            "max_rows_per_file",
            "max_field_length",
        ):
            val = getattr(self, attr)
            if isinstance(val, bool) or not isinstance(val, int) or val < 1:
                raise ValueError(f"{attr} must be a positive int, got {val!r}")


@dataclass(frozen=True)
class RawCsvUpload:
    """Untrusted uploaded CSV bytes paired with its original filename."""

    filename: str
    content: bytes

    def __post_init__(self) -> None:
        if not isinstance(self.filename, str):
            raise TypeError(f"filename must be str, got {type(self.filename).__name__}")
        if not isinstance(self.content, (bytes, bytearray)):
            raise TypeError(f"content must be bytes, got {type(self.content).__name__}")
        if isinstance(self.content, bytearray):
            object.__setattr__(self, "content", bytes(self.content))


def normalize_header_name(raw_header: str) -> str:
    """Normalizes a CSV header string for signature matching (trim, collapse spaces, lower)."""
    cleaned = raw_header.lstrip("\ufeff").strip()
    return _WS_RE.sub(" ", cleaned).lower()


def sanitize_upload_filename(raw_filename: str) -> str:
    """Returns a safe basename stripped of path components and control characters."""
    cleaned = _CTRL_RE.sub("", raw_filename or "").strip()
    if not cleaned:
        return "unnamed.csv"
    # Handle both Windows and POSIX path separators safely.
    name = PureWindowsPath(cleaned).name
    name = PurePosixPath(name).name
    name = os.path.basename(name).strip()
    return name or "unnamed.csv"


def _sanitize_text_note(raw: str | None) -> str | None:
    if raw is None:
        return None
    cleaned = _CTRL_RE.sub(" ", raw).strip()
    return cleaned or None


def compute_file_sha256(content: bytes) -> str:
    """Computes lowercase hex SHA-256 over raw file bytes."""
    return hashlib.sha256(content).hexdigest()


def compute_batch_source_digest(file_hashes: Sequence[str]) -> str:
    """Computes a canonical order-independent digest over a set of file SHA-256 hashes."""
    canonical = "|".join(sorted(file_hashes))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _make_issue_id(
    severity: PreviewSeverity,
    code: str,
    filename: str,
    physical_row: int | None = None,
    field_name: str | None = None,
    extra: str = "",
) -> str:
    raw = f"{severity.value}:{code}:{filename}:{physical_row or 0}:{field_name or ''}:{extra}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    return f"{code.lower()}_{digest}"


# ==============================================================================
# HEADER SIGNATURES & ALIAS TABLES (§4.1 + FUTURE OPTIONAL COLUMNS)
# ==============================================================================

# Street-address columns explicitly dropped at parse time (NEVER stored or logged).
DROPPED_ADDRESS_HEADERS: frozenset[str] = frozenset(
    {
        normalize_header_name("First trip departed from (address)"),
        normalize_header_name("Last trip arrived at (address)"),
    }
)

# Canonical field -> accepted normalized header aliases per CSV kind.
_CSV1_REQUIRED_ALIASES: dict[str, tuple[str, ...]] = {
    "driver_name": (normalize_header_name("Driver name"),),
    "driver_status": (normalize_header_name("Driver status"),),
    "total_shifts_worked": (normalize_header_name("Total shifts worked"),),
    "total_drive_time": (
        normalize_header_name("Total drive time (HH:MM)"),
        normalize_header_name("Total drive time (HH:MM:SS)"),
    ),
    "avg_drive_time": (
        normalize_header_name("Avg drive time per shift (HH:MM)"),
        normalize_header_name("Avg drive time per shift (HH:MM:SS)"),
    ),
    "avg_on_duty_time": (
        normalize_header_name("Avg on-duty time per shift (HH:MM)"),
        normalize_header_name("Avg on-duty time per shift (HH:MM:SS)"),
    ),
    "avg_garage_departure_time": (normalize_header_name("Avg garage departure time"),),
    "avg_garage_return_time": (normalize_header_name("Avg garage return time"),),
    "avg_break_time": (
        normalize_header_name("Avg total break time per shift (HH:MM)"),
        normalize_header_name("Avg total break time per shift (HH:MM:SS)"),
    ),
    "avg_speeding_pct_pooled": (
        normalize_header_name("Avg speeding percentage (pooled)"),
    ),
    "total_speeding_duration": (
        normalize_header_name("Total speeding duration (HH:MM)"),
        normalize_header_name("Total speeding duration (HH:MM:SS)"),
    ),
    "shifts_gte_6h": (normalize_header_name("Shifts with >=6:00 driving"),),
    "pct_meeting_6h30_target": (normalize_header_name("% shifts meeting 6:30 target"),),
    "shifts_lt_6h": (normalize_header_name("Shifts with <6:00 driving"),),
    "shifts_lt_4h": (normalize_header_name("Shifts with <4:00 driving"),),
    "data_notes": (normalize_header_name("Data notes"),),
}

_CSV1_OPTIONAL_ALIASES: dict[str, tuple[str, ...]] = {
    "samsara_driver_id": (
        normalize_header_name("Samsara driver ID"),
        normalize_header_name("Driver ID"),
    ),
}

_CSV1_CANONICAL_ORDER: tuple[str, ...] = tuple(_CSV1_REQUIRED_ALIASES.keys())

_CSV2_REQUIRED_ALIASES: dict[str, tuple[str, ...]] = {
    "driver_name": (normalize_header_name("Driver name"),),
    "shift_date": (normalize_header_name("Shift date (PT, date shift began)"),),
    "on_duty_start_time": (normalize_header_name("On-duty start time"),),
    "garage_departure_time": (
        normalize_header_name("Garage departure time (first drive segment start)"),
    ),
    "garage_return_time": (
        normalize_header_name("Garage return time (last drive segment end)"),
    ),
    "off_duty_time": (normalize_header_name("Off-duty time"),),
    "total_driving_duration": (
        normalize_header_name("Total driving duration (HH:MM)"),
        normalize_header_name("Total driving duration (HH:MM:SS)"),
    ),
    "total_on_duty_duration": (
        normalize_header_name("Total on-duty duration (HH:MM)"),
        normalize_header_name("Total on-duty duration (HH:MM:SS)"),
    ),
    "total_break_duration": (
        normalize_header_name("Total break duration (HH:MM)"),
        normalize_header_name("Total break duration (HH:MM:SS)"),
    ),
    "total_speeding_duration": (
        normalize_header_name("Total speeding duration (HH:MM)"),
        normalize_header_name("Total speeding duration (HH:MM:SS)"),
    ),
    "speeding_percentage": (normalize_header_name("Speeding percentage"),),
    "target_6h30_achieved": (normalize_header_name("6h30m driving target achieved"),),
    "data_notes": (normalize_header_name("Data notes"),),
}

_CSV2_OPTIONAL_ALIASES: dict[str, tuple[str, ...]] = {
    "dropped_origin_address": (
        normalize_header_name("First trip departed from (address)"),
    ),
    "dropped_destination_address": (
        normalize_header_name("Last trip arrived at (address)"),
    ),
    "samsara_driver_id": (
        normalize_header_name("Samsara driver ID"),
        normalize_header_name("Driver ID"),
    ),
    "samsara_shift_id": (
        normalize_header_name("Shift ID"),
        normalize_header_name("Samsara shift ID"),
    ),
    "speed_tracked_duration": (
        normalize_header_name("Speed-tracked driving duration (HH:MM)"),
        normalize_header_name("Speed-tracked driving duration (HH:MM:SS)"),
        normalize_header_name("Applicable driving duration for speeding % (HH:MM)"),
        normalize_header_name("Applicable driving duration for speeding % (HH:MM:SS)"),
    ),
}

_CSV2_CANONICAL_ORDER: tuple[str, ...] = (
    "driver_name",
    "shift_date",
    "on_duty_start_time",
    "garage_departure_time",
    "garage_return_time",
    "off_duty_time",
    "total_driving_duration",
    "total_on_duty_duration",
    "total_break_duration",
    "total_speeding_duration",
    "speeding_percentage",
    "target_6h30_achieved",
    "dropped_origin_address",
    "dropped_destination_address",
    "data_notes",
)

_CSV3_REQUIRED_ALIASES: dict[str, tuple[str, ...]] = {
    "metric": (normalize_header_name("Metric"),),
    "value": (normalize_header_name("Value"),),
    "basis_note": (normalize_header_name("Basis / note"),),
}

_CSV3_OPTIONAL_ALIASES: dict[str, tuple[str, ...]] = {}
_CSV3_CANONICAL_ORDER: tuple[str, ...] = ("metric", "value", "basis_note")

_SCHEMA_SPECS: dict[
    CsvFileKind,
    tuple[
        dict[str, tuple[str, ...]],
        dict[str, tuple[str, ...]],
        tuple[str, ...],
    ],
] = {
    CsvFileKind.DRIVER_SUMMARY: (
        _CSV1_REQUIRED_ALIASES,
        _CSV1_OPTIONAL_ALIASES,
        _CSV1_CANONICAL_ORDER,
    ),
    CsvFileKind.SHIFT_RECORDS: (
        _CSV2_REQUIRED_ALIASES,
        _CSV2_OPTIONAL_ALIASES,
        _CSV2_CANONICAL_ORDER,
    ),
    CsvFileKind.HUB_SUMMARY: (
        _CSV3_REQUIRED_ALIASES,
        _CSV3_OPTIONAL_ALIASES,
        _CSV3_CANONICAL_ORDER,
    ),
}

_REQUIRED_DISPLAY_NAMES: dict[CsvFileKind, dict[str, str]] = {
    CsvFileKind.DRIVER_SUMMARY: {
        "driver_name": "Driver name",
        "driver_status": "Driver status",
        "total_shifts_worked": "Total shifts worked",
        "total_drive_time": "Total drive time (HH:MM)",
        "avg_drive_time": "Avg drive time per shift (HH:MM)",
        "avg_on_duty_time": "Avg on-duty time per shift (HH:MM)",
        "avg_garage_departure_time": "Avg garage departure time",
        "avg_garage_return_time": "Avg garage return time",
        "avg_break_time": "Avg total break time per shift (HH:MM)",
        "avg_speeding_pct_pooled": "Avg speeding percentage (pooled)",
        "total_speeding_duration": "Total speeding duration (HH:MM)",
        "shifts_gte_6h": "Shifts with >=6:00 driving",
        "pct_meeting_6h30_target": "% shifts meeting 6:30 target",
        "shifts_lt_6h": "Shifts with <6:00 driving",
        "shifts_lt_4h": "Shifts with <4:00 driving",
        "data_notes": "Data notes",
    },
    CsvFileKind.SHIFT_RECORDS: {
        "driver_name": "Driver name",
        "shift_date": "Shift date (PT, date shift began)",
        "on_duty_start_time": "On-duty start time",
        "garage_departure_time": "Garage departure time (first drive segment start)",
        "garage_return_time": "Garage return time (last drive segment end)",
        "off_duty_time": "Off-duty time",
        "total_driving_duration": "Total driving duration (HH:MM)",
        "total_on_duty_duration": "Total on-duty duration (HH:MM)",
        "total_break_duration": "Total break duration (HH:MM)",
        "total_speeding_duration": "Total speeding duration (HH:MM)",
        "speeding_percentage": "Speeding percentage",
        "target_6h30_achieved": "6h30m driving target achieved",
        "data_notes": "Data notes",
    },
    CsvFileKind.HUB_SUMMARY: {
        "metric": "Metric",
        "value": "Value",
        "basis_note": "Basis / note",
    },
}


# ==============================================================================
# PARSED INTERMEDIATE & RESULT TYPES
# ==============================================================================


@dataclass(frozen=True)
class ParsedDriverSummaryRow:
    """Parsed CSV 1 driver summary row (before window binding or identity matching)."""

    physical_row: int
    source_filename: str
    source_driver_name: str
    driver_status: str
    total_shifts_worked: int
    total_drive_seconds: int
    avg_drive_seconds: int | None = None
    avg_on_duty_seconds: int | None = None
    avg_break_seconds: int | None = None
    total_speeding_seconds: int | None = None
    pooled_speeding_pct: Decimal | None = None
    pooled_speeding_precision: int = 2
    shifts_gte_6h: int | None = None
    pct_meeting_6h30_target: Decimal | None = None
    shifts_lt_6h: int | None = None
    shifts_lt_4h: int | None = None
    external_samsara_id: str | None = None
    data_notes_sanitized: str | None = None

    @property
    def source_identity_key(self) -> str:
        if self.external_samsara_id:
            return f"id:{self.external_samsara_id}"
        norm = normalize_driver_name(self.source_driver_name).strip().lower()
        return f"name:{norm}"

    def to_dto(
        self,
        reporting_window: DateWindow,
        *,
        source_batch_id: int | None = None,
    ) -> SamsaraDriverSummaryDTO:
        """Converts to a window-bound `SamsaraDriverSummaryDTO`."""
        return SamsaraDriverSummaryDTO(
            source_identity_key=self.source_identity_key,
            source_driver_name=self.source_driver_name,
            driver_status=self.driver_status,
            reporting_window=reporting_window,
            total_shifts_worked=self.total_shifts_worked,
            total_drive_seconds=self.total_drive_seconds,
            avg_drive_seconds=self.avg_drive_seconds,
            avg_on_duty_seconds=self.avg_on_duty_seconds,
            avg_break_seconds=self.avg_break_seconds,
            total_speeding_seconds=self.total_speeding_seconds,
            pooled_speeding_pct=self.pooled_speeding_pct,
            pooled_speeding_precision=self.pooled_speeding_precision,
            shifts_gte_6h=self.shifts_gte_6h,
            pct_meeting_6h30_target=self.pct_meeting_6h30_target,
            shifts_lt_6h=self.shifts_lt_6h,
            shifts_lt_4h=self.shifts_lt_4h,
            resolved_identity=None,
            validation_result=SummaryValidationResult.UNVALIDATED,
            covered_row_fingerprint=None,
            source_batch_id=source_batch_id,
            external_samsara_id=self.external_samsara_id,
            data_notes_sanitized=self.data_notes_sanitized,
        )


@dataclass(frozen=True)
class ParsedShiftRow:
    """Parsed CSV 2 shift row (address columns stripped; pre-identity resolution)."""

    physical_row: int
    source_filename: str
    source_driver_name: str
    shift_date: date
    driving_seconds: int
    break_seconds: int
    speeding_seconds: int
    on_duty_seconds: int | None = None
    speed_tracked_seconds: int | None = None
    on_duty_start_utc: datetime | None = None
    first_drive_departure_utc: datetime | None = None
    last_drive_return_utc: datetime | None = None
    off_duty_utc: datetime | None = None
    duty_record_incomplete: bool = False
    quality_codes: tuple[ShiftQualityCode, ...] = ()
    external_samsara_id: str | None = None
    samsara_shift_id: str | None = None
    displayed_speeding_pct: Decimal | None = None
    displayed_speeding_precision: int | None = None
    target_6h30_achieved: bool | None = None
    data_notes_sanitized: str | None = None

    @property
    def source_identity_key(self) -> str:
        if self.external_samsara_id:
            return f"id:{self.external_samsara_id}"
        norm = normalize_driver_name(self.source_driver_name).strip().lower()
        return f"name:{norm}"


@dataclass(frozen=True)
class ParsedCsvFileResult:
    """Result of detecting, bounding, and parsing a single uploaded CSV file."""

    filename: str
    sha256: str
    file_kind: CsvFileKind | None
    parsed_driver_summaries: tuple[ParsedDriverSummaryRow, ...] = ()
    driver_summaries: tuple[SamsaraDriverSummaryDTO, ...] = ()
    shift_rows: tuple[ParsedShiftRow, ...] = ()
    hub_summaries: tuple[SamsaraHubSummaryDTO, ...] = ()
    issues: tuple[PreviewIssue, ...] = ()
    row_count: int = 0
    extra_columns: tuple[str, ...] = ()
    was_reordered: bool = False

    @property
    def has_red_issues(self) -> bool:
        return any(i.severity is PreviewSeverity.RED for i in self.issues)


@dataclass(frozen=True)
class ParsedUploadBundle:
    """Aggregated result across 1..N uploaded Samsara CSV files."""

    files: tuple[ParsedCsvFileResult, ...]
    source_digest: str
    issues: tuple[PreviewIssue, ...]
    parsed_driver_summaries: tuple[ParsedDriverSummaryRow, ...]
    driver_summaries: tuple[SamsaraDriverSummaryDTO, ...]
    shift_rows: tuple[ParsedShiftRow, ...]
    hub_summaries: tuple[SamsaraHubSummaryDTO, ...]
    file_kinds_present: tuple[CsvFileKind, ...]

    @property
    def has_red_issues(self) -> bool:
        return any(i.severity is PreviewSeverity.RED for i in self.issues)

    @property
    def red_issues(self) -> tuple[PreviewIssue, ...]:
        return tuple(i for i in self.issues if i.severity is PreviewSeverity.RED)

    @property
    def yellow_issues(self) -> tuple[PreviewIssue, ...]:
        return tuple(i for i in self.issues if i.severity is PreviewSeverity.YELLOW)

    @property
    def green_blue_issues(self) -> tuple[PreviewIssue, ...]:
        return tuple(i for i in self.issues if i.severity is PreviewSeverity.GREEN_BLUE)


# ==============================================================================
# PRIMITIVE PARSERS (DURATIONS, PERCENTAGES, INTEGERS)
# ==============================================================================


def parse_duration_to_seconds(raw_value: str) -> int:
    """Parses strict `HH:MM` or `HH:MM:SS` (including hours > 24) into exact integer seconds.

    Rejects negative durations, minutes/seconds >= 60, trailing junk, or non-numeric inputs.
    """
    text = raw_value.strip()
    match = _DURATION_RE.match(text)
    if not match:
        raise ValueError(
            f"Invalid duration format (expected HH:MM or HH:MM:SS): {raw_value!r}"
        )
    hours = int(match.group("h"))
    minutes = int(match.group("m"))
    seconds = int(match.group("s")) if match.group("s") is not None else 0
    if minutes >= 60 or seconds >= 60:
        raise ValueError(f"Duration minutes/seconds must be < 60: {raw_value!r}")
    return hours * 3600 + minutes * 60 + seconds


def parse_percentage_decimal(raw_value: str) -> tuple[Decimal, int]:
    """Parses a finite percentage string into `(Decimal, declared_precision)`.

    Accepts optional trailing `%`. Rejects NaN/Inf, `< 0`, `> 100`, or non-numeric strings.
    """
    text = raw_value.strip()
    match = _PERCENT_RE.match(text)
    if not match:
        raise ValueError(f"Invalid percentage value: {raw_value!r}")
    num_str = match.group("num")
    try:
        dec = Decimal(num_str)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid percentage decimal: {raw_value!r}") from exc
    if not dec.is_finite():
        raise ValueError(f"Non-finite percentage value: {raw_value!r}")
    if dec < Decimal(0) or dec > Decimal(100):
        raise ValueError(f"Percentage must be between 0 and 100, got {dec}")
    if "." in num_str:
        precision = min(len(num_str.split(".", 1)[1]), 6)
    else:
        precision = 0
    return dec, precision


def _parse_nonneg_int(raw_value: str) -> int:
    text = raw_value.strip()
    if not _INT_RE.match(text):
        raise ValueError(f"Expected non-negative integer, got {raw_value!r}")
    return int(text)


# ==============================================================================
# HEADER DETECTION & STRICT CSV DECODING
# ==============================================================================


def _build_alias_lookup(
    required_aliases: Mapping[str, tuple[str, ...]],
    optional_aliases: Mapping[str, tuple[str, ...]],
) -> dict[str, str]:
    lookup: dict[str, str] = {}
    for canonical, aliases in required_aliases.items():
        for alias in aliases:
            lookup[alias] = canonical
    for canonical, aliases in optional_aliases.items():
        for alias in aliases:
            lookup[alias] = canonical
    return lookup


def detect_csv_kind_from_headers(
    headers: Sequence[str],
) -> tuple[CsvFileKind | None, dict[str, int], tuple[str, ...], tuple[str, ...]]:
    """Detects CSV 1 / CSV 2 / CSV 3 strictly from normalized headers (never filename).

    Returns `(detected_kind, canonical_to_col_idx, missing_required_display_names, extra_headers)`.
    Does not resolve duplicate/conflicting headers; callers validate duplicates separately.
    """
    norm_headers = [normalize_header_name(h) for h in headers]
    norm_set = set(norm_headers)

    best_kind: CsvFileKind | None = None
    best_score: float = 0.0
    best_matched_count: int = 0

    for kind, (req_aliases, opt_aliases, _) in _SCHEMA_SPECS.items():
        req_matched = sum(
            1 for aliases in req_aliases.values() if any(a in norm_set for a in aliases)
        )
        # All required present -> exact match immediately.
        if req_matched == len(req_aliases):
            best_kind = kind
            best_score = 1.0
            best_matched_count = req_matched
            break

        # Partial match heuristic to report missing required headers cleanly.
        ratio = req_matched / len(req_aliases)
        # Require at least 2 matching headers (and distinctive match) to classify
        # a partially broken file rather than treating it as completely unrecognized.
        if req_matched >= 2 and (
            ratio > best_score
            or (ratio == best_score and req_matched > best_matched_count)
        ):
            # Disambiguate CSV 1 vs CSV 2 when only shared headers like
            # "Driver name" + "Data notes" + "Total speeding duration" appear.
            if kind is CsvFileKind.HUB_SUMMARY and req_matched >= 2:
                best_kind = kind
                best_score = ratio
                best_matched_count = req_matched
            elif kind is not CsvFileKind.HUB_SUMMARY:
                opt_matched = sum(
                    1
                    for aliases in opt_aliases.values()
                    if any(a in norm_set for a in aliases)
                )
                if req_matched >= 3 or (req_matched >= 2 and opt_matched >= 1):
                    best_kind = kind
                    best_score = ratio
                    best_matched_count = req_matched

    if best_kind is None:
        return None, {}, (), tuple(headers)

    req_aliases, opt_aliases, _ = _SCHEMA_SPECS[best_kind]
    lookup = _build_alias_lookup(req_aliases, opt_aliases)

    canonical_to_idx: dict[str, int] = {}
    extra_cols: list[str] = []
    for idx, (raw_h, norm_h) in enumerate(zip(headers, norm_headers, strict=True)):
        canonical = lookup.get(norm_h)
        if canonical is not None:
            if canonical not in canonical_to_idx:
                canonical_to_idx[canonical] = idx
        else:
            extra_cols.append(raw_h.strip())

    display_map = _REQUIRED_DISPLAY_NAMES[best_kind]
    missing_req = tuple(
        display_map[canon] for canon in req_aliases if canon not in canonical_to_idx
    )
    return best_kind, canonical_to_idx, missing_req, tuple(extra_cols)


def _iter_csv_records_with_physical_rows(
    decoded_text: str,
) -> list[tuple[int, list[str]]]:
    """Parses CSV text strictly, tracking the 1-indexed physical starting row of each record.

    Raises `csv.Error` on unclosed quotes or malformed CSV syntax.
    """
    records: list[tuple[int, list[str]]] = []
    stream = io.StringIO(decoded_text, newline="")
    reader = csv.reader(stream, dialect="excel", strict=True)

    # Track physical starting line of each CSV record.
    next_start_line = 1
    while True:
        try:
            row = next(reader)
        except StopIteration:
            break
        records.append((next_start_line, row))
        next_start_line = reader.line_num + 1

    return records


def _check_unclosed_quotes(decoded_text: str) -> bool:
    """Returns True if the CSV text ends inside an unclosed double-quoted field."""
    in_quotes = False
    i = 0
    n = len(decoded_text)
    while i < n:
        ch = decoded_text[i]
        if ch == '"':
            if in_quotes and i + 1 < n and decoded_text[i + 1] == '"':
                i += 2
                continue
            in_quotes = not in_quotes
        i += 1
    return in_quotes


def _parse_csv1_rows(
    *,
    filename: str,
    records: Sequence[tuple[int, list[str]]],
    col_map: Mapping[str, int],
    expected_col_count: int,
    limits: CsvImportLimits,
    reporting_window: DateWindow | None,
) -> tuple[
    tuple[ParsedDriverSummaryRow, ...],
    tuple[SamsaraDriverSummaryDTO, ...],
    list[PreviewIssue],
]:
    parsed_rows: list[ParsedDriverSummaryRow] = []
    dtos: list[SamsaraDriverSummaryDTO] = []
    issues: list[PreviewIssue] = []

    for phys_row, row in records:
        if not any(cell.strip() for cell in row):
            continue
        if len(row) != expected_col_count:
            issues.append(
                PreviewIssue(
                    issue_id=_make_issue_id(
                        PreviewSeverity.RED,
                        "MALFORMED_ROW_COLUMN_COUNT",
                        filename,
                        phys_row,
                    ),
                    severity=PreviewSeverity.RED,
                    code="MALFORMED_ROW_COLUMN_COUNT",
                    filename=filename,
                    physical_row=phys_row,
                    reason=(
                        f"Row has {len(row)} column(s), expected {expected_col_count}."
                    ),
                    remedy="Check for unescaped commas or broken line breaks in this CSV row.",
                    source=CsvFileKind.DRIVER_SUMMARY,
                )
            )
            continue

        # Enforce max_field_length before parsing values.
        field_too_long = False
        for c_idx, cell in enumerate(row):
            if len(cell) > limits.max_field_length:
                issues.append(
                    PreviewIssue(
                        issue_id=_make_issue_id(
                            PreviewSeverity.RED,
                            "FIELD_LENGTH_LIMIT_EXCEEDED",
                            filename,
                            phys_row,
                            f"col_{c_idx + 1}",
                        ),
                        severity=PreviewSeverity.RED,
                        code="FIELD_LENGTH_LIMIT_EXCEEDED",
                        filename=filename,
                        physical_row=phys_row,
                        field_name=f"column_{c_idx + 1}",
                        reason=(
                            f"Cell length {len(cell)} exceeds max_field_length "
                            f"({limits.max_field_length})."
                        ),
                        remedy="Trim oversized cell content and re-export the CSV.",
                        source=CsvFileKind.DRIVER_SUMMARY,
                    )
                )
                field_too_long = True
                break
        if field_too_long:
            continue

        def _cell(key: str, _row: list[str] = row) -> str:
            idx = col_map.get(key)
            return _row[idx].strip() if idx is not None else ""

        raw_driver = _cell("driver_name")
        if not raw_driver:
            issues.append(
                PreviewIssue(
                    issue_id=_make_issue_id(
                        PreviewSeverity.RED,
                        "MISSING_REQUIRED_VALUE",
                        filename,
                        phys_row,
                        "Driver name",
                    ),
                    severity=PreviewSeverity.RED,
                    code="MISSING_REQUIRED_VALUE",
                    filename=filename,
                    physical_row=phys_row,
                    field_name="Driver name",
                    reason="Driver name is required and cannot be blank.",
                    remedy="Populate the Driver name column for this row.",
                    source=CsvFileKind.DRIVER_SUMMARY,
                )
            )
            continue

        raw_status = _cell("driver_status") or "Active"
        ext_id = _cell("samsara_driver_id") or None
        notes = _sanitize_text_note(_cell("data_notes"))

        row_failed = False

        def _fail(
            field_label: str,
            reason: str,
            _phys_row: int = phys_row,
            _drv: str = raw_driver,
        ) -> None:
            nonlocal row_failed
            row_failed = True
            issues.append(
                PreviewIssue(
                    issue_id=_make_issue_id(
                        PreviewSeverity.RED,
                        "INVALID_FIELD_VALUE",
                        filename,
                        _phys_row,
                        field_label,
                    ),
                    severity=PreviewSeverity.RED,
                    code="INVALID_FIELD_VALUE",
                    filename=filename,
                    physical_row=_phys_row,
                    field_name=field_label,
                    driver_or_shift_alias=_drv,
                    reason=reason,
                    remedy=f"Correct the value in '{field_label}' and re-upload.",
                    source=CsvFileKind.DRIVER_SUMMARY,
                )
            )

        total_shifts = 0
        try:
            total_shifts = _parse_nonneg_int(_cell("total_shifts_worked"))
        except ValueError as exc:
            _fail("Total shifts worked", str(exc))

        total_drive_s = 0
        try:
            total_drive_s = parse_duration_to_seconds(_cell("total_drive_time"))
        except ValueError as exc:
            _fail("Total drive time (HH:MM)", str(exc))

        avg_drive_s: int | None = None
        if _cell("avg_drive_time"):
            try:
                avg_drive_s = parse_duration_to_seconds(_cell("avg_drive_time"))
            except ValueError as exc:
                _fail("Avg drive time per shift (HH:MM)", str(exc))

        avg_duty_s: int | None = None
        if _cell("avg_on_duty_time"):
            try:
                avg_duty_s = parse_duration_to_seconds(_cell("avg_on_duty_time"))
            except ValueError as exc:
                _fail("Avg on-duty time per shift (HH:MM)", str(exc))

        avg_break_s: int | None = None
        if _cell("avg_break_time"):
            try:
                avg_break_s = parse_duration_to_seconds(_cell("avg_break_time"))
            except ValueError as exc:
                _fail("Avg total break time per shift (HH:MM)", str(exc))

        total_speed_s: int | None = None
        if _cell("total_speeding_duration"):
            try:
                total_speed_s = parse_duration_to_seconds(
                    _cell("total_speeding_duration")
                )
            except ValueError as exc:
                _fail("Total speeding duration (HH:MM)", str(exc))

        pooled_pct: Decimal | None = None
        pooled_prec = 2
        if _cell("avg_speeding_pct_pooled"):
            try:
                pooled_pct, pooled_prec = parse_percentage_decimal(
                    _cell("avg_speeding_pct_pooled")
                )
            except ValueError as exc:
                _fail("Avg speeding percentage (pooled)", str(exc))

        shifts_gte_6h: int | None = None
        if _cell("shifts_gte_6h"):
            try:
                shifts_gte_6h = _parse_nonneg_int(_cell("shifts_gte_6h"))
            except ValueError as exc:
                _fail("Shifts with >=6:00 driving", str(exc))

        pct_630: Decimal | None = None
        if _cell("pct_meeting_6h30_target"):
            try:
                pct_630, _ = parse_percentage_decimal(_cell("pct_meeting_6h30_target"))
            except ValueError as exc:
                _fail("% shifts meeting 6:30 target", str(exc))

        shifts_lt_6h: int | None = None
        if _cell("shifts_lt_6h"):
            try:
                shifts_lt_6h = _parse_nonneg_int(_cell("shifts_lt_6h"))
            except ValueError as exc:
                _fail("Shifts with <6:00 driving", str(exc))

        shifts_lt_4h: int | None = None
        if _cell("shifts_lt_4h"):
            try:
                shifts_lt_4h = _parse_nonneg_int(_cell("shifts_lt_4h"))
            except ValueError as exc:
                _fail("Shifts with <4:00 driving", str(exc))

        if row_failed:
            continue

        parsed = ParsedDriverSummaryRow(
            physical_row=phys_row,
            source_filename=filename,
            source_driver_name=raw_driver,
            driver_status=raw_status,
            total_shifts_worked=total_shifts,
            total_drive_seconds=total_drive_s,
            avg_drive_seconds=avg_drive_s,
            avg_on_duty_seconds=avg_duty_s,
            avg_break_seconds=avg_break_s,
            total_speeding_seconds=total_speed_s,
            pooled_speeding_pct=pooled_pct,
            pooled_speeding_precision=pooled_prec,
            shifts_gte_6h=shifts_gte_6h,
            pct_meeting_6h30_target=pct_630,
            shifts_lt_6h=shifts_lt_6h,
            shifts_lt_4h=shifts_lt_4h,
            external_samsara_id=ext_id,
            data_notes_sanitized=notes,
        )
        parsed_rows.append(parsed)
        if reporting_window is not None:
            dtos.append(parsed.to_dto(reporting_window))

    return tuple(parsed_rows), tuple(dtos), issues


def _parse_csv3_rows(
    *,
    filename: str,
    records: Sequence[tuple[int, list[str]]],
    col_map: Mapping[str, int],
    expected_col_count: int,
    limits: CsvImportLimits,
) -> tuple[tuple[SamsaraHubSummaryDTO, ...], list[PreviewIssue]]:
    summaries: list[SamsaraHubSummaryDTO] = []
    issues: list[PreviewIssue] = []

    for phys_row, row in records:
        if not any(cell.strip() for cell in row):
            continue
        if len(row) != expected_col_count:
            issues.append(
                PreviewIssue(
                    issue_id=_make_issue_id(
                        PreviewSeverity.RED,
                        "MALFORMED_ROW_COLUMN_COUNT",
                        filename,
                        phys_row,
                    ),
                    severity=PreviewSeverity.RED,
                    code="MALFORMED_ROW_COLUMN_COUNT",
                    filename=filename,
                    physical_row=phys_row,
                    reason=(
                        f"Row has {len(row)} column(s), expected {expected_col_count}."
                    ),
                    remedy="Check for unescaped commas or broken line breaks in this CSV row.",
                    source=CsvFileKind.HUB_SUMMARY,
                )
            )
            continue

        field_too_long = False
        for c_idx, cell in enumerate(row):
            if len(cell) > limits.max_field_length:
                issues.append(
                    PreviewIssue(
                        issue_id=_make_issue_id(
                            PreviewSeverity.RED,
                            "FIELD_LENGTH_LIMIT_EXCEEDED",
                            filename,
                            phys_row,
                            f"col_{c_idx + 1}",
                        ),
                        severity=PreviewSeverity.RED,
                        code="FIELD_LENGTH_LIMIT_EXCEEDED",
                        filename=filename,
                        physical_row=phys_row,
                        field_name=f"column_{c_idx + 1}",
                        reason=(
                            f"Cell length {len(cell)} exceeds max_field_length "
                            f"({limits.max_field_length})."
                        ),
                        remedy="Trim oversized cell content and re-export the CSV.",
                        source=CsvFileKind.HUB_SUMMARY,
                    )
                )
                field_too_long = True
                break
        if field_too_long:
            continue

        metric_name = row[col_map["metric"]].strip()
        value_text = row[col_map["value"]].strip()
        basis_note = _sanitize_text_note(row[col_map["basis_note"]]) or ""

        if not metric_name:
            issues.append(
                PreviewIssue(
                    issue_id=_make_issue_id(
                        PreviewSeverity.RED,
                        "MISSING_REQUIRED_VALUE",
                        filename,
                        phys_row,
                        "Metric",
                    ),
                    severity=PreviewSeverity.RED,
                    code="MISSING_REQUIRED_VALUE",
                    filename=filename,
                    physical_row=phys_row,
                    field_name="Metric",
                    reason="Metric name cannot be blank.",
                    remedy="Populate the Metric column for this row.",
                    source=CsvFileKind.HUB_SUMMARY,
                )
            )
            continue

        if not value_text:
            issues.append(
                PreviewIssue(
                    issue_id=_make_issue_id(
                        PreviewSeverity.RED,
                        "MISSING_REQUIRED_VALUE",
                        filename,
                        phys_row,
                        "Value",
                    ),
                    severity=PreviewSeverity.RED,
                    code="MISSING_REQUIRED_VALUE",
                    filename=filename,
                    physical_row=phys_row,
                    field_name="Value",
                    driver_or_shift_alias=metric_name,
                    reason="Metric value cannot be blank.",
                    remedy="Populate the Value column for this row.",
                    source=CsvFileKind.HUB_SUMMARY,
                )
            )
            continue

        # Parse typed value + unit according to metric hint or value format.
        lower_metric = metric_name.lower()
        unit = ""
        numeric_value: Decimal | None = None
        duration_seconds: int | None = None

        if "(hh:mm" in lower_metric or ":" in value_text:
            try:
                duration_seconds = parse_duration_to_seconds(value_text)
                unit = "seconds"
            except ValueError as exc:
                issues.append(
                    PreviewIssue(
                        issue_id=_make_issue_id(
                            PreviewSeverity.RED,
                            "INVALID_FIELD_VALUE",
                            filename,
                            phys_row,
                            "Value",
                        ),
                        severity=PreviewSeverity.RED,
                        code="INVALID_FIELD_VALUE",
                        filename=filename,
                        physical_row=phys_row,
                        field_name="Value",
                        driver_or_shift_alias=metric_name,
                        reason=str(exc),
                        remedy="Use HH:MM or HH:MM:SS duration format.",
                        source=CsvFileKind.HUB_SUMMARY,
                    )
                )
                continue
        elif (
            value_text.endswith("%")
            or "percentage" in lower_metric
            or "%" in lower_metric
        ):
            try:
                numeric_value, _ = parse_percentage_decimal(value_text)
                unit = "percent"
            except ValueError as exc:
                issues.append(
                    PreviewIssue(
                        issue_id=_make_issue_id(
                            PreviewSeverity.RED,
                            "INVALID_FIELD_VALUE",
                            filename,
                            phys_row,
                            "Value",
                        ),
                        severity=PreviewSeverity.RED,
                        code="INVALID_FIELD_VALUE",
                        filename=filename,
                        physical_row=phys_row,
                        field_name="Value",
                        driver_or_shift_alias=metric_name,
                        reason=str(exc),
                        remedy="Provide a finite percentage between 0% and 100%.",
                        source=CsvFileKind.HUB_SUMMARY,
                    )
                )
                continue
        else:
            try:
                dec = Decimal(value_text)
                if not dec.is_finite():
                    raise ValueError(f"Non-finite numeric value: {value_text!r}")
                numeric_value = dec
                unit = "count"
            except (InvalidOperation, ValueError) as exc:
                issues.append(
                    PreviewIssue(
                        issue_id=_make_issue_id(
                            PreviewSeverity.RED,
                            "INVALID_FIELD_VALUE",
                            filename,
                            phys_row,
                            "Value",
                        ),
                        severity=PreviewSeverity.RED,
                        code="INVALID_FIELD_VALUE",
                        filename=filename,
                        physical_row=phys_row,
                        field_name="Value",
                        driver_or_shift_alias=metric_name,
                        reason=f"Invalid hub summary value: {exc}",
                        remedy="Provide a valid count, percentage, or HH:MM duration.",
                        source=CsvFileKind.HUB_SUMMARY,
                    )
                )
                continue

        summaries.append(
            SamsaraHubSummaryDTO(
                metric_name=metric_name,
                value_text=value_text,
                unit=unit,
                basis_note=basis_note,
                numeric_value=numeric_value,
                duration_seconds=duration_seconds,
                validation_result=SummaryValidationResult.UNVALIDATED,
            )
        )

    return tuple(summaries), issues


def _parse_csv2_rows_basic(
    *,
    filename: str,
    records: Sequence[tuple[int, list[str]]],
    col_map: Mapping[str, int],
    expected_col_count: int,
    limits: CsvImportLimits,
) -> tuple[tuple[ParsedShiftRow, ...], list[PreviewIssue]]:
    """Parses CSV 2 rows while strictly dropping street-address columns at parse time.

    Full Pacific timestamp, overnight, DST, and telemetry-gap semantics are expanded
    in Task 8.
    """
    shift_rows: list[ParsedShiftRow] = []
    issues: list[PreviewIssue] = []

    for phys_row, row in records:
        if not any(cell.strip() for cell in row):
            continue
        if len(row) != expected_col_count:
            issues.append(
                PreviewIssue(
                    issue_id=_make_issue_id(
                        PreviewSeverity.RED,
                        "MALFORMED_ROW_COLUMN_COUNT",
                        filename,
                        phys_row,
                    ),
                    severity=PreviewSeverity.RED,
                    code="MALFORMED_ROW_COLUMN_COUNT",
                    filename=filename,
                    physical_row=phys_row,
                    reason=(
                        f"Row has {len(row)} column(s), expected {expected_col_count}."
                    ),
                    remedy="Check for unescaped commas or broken line breaks in this CSV row.",
                    source=CsvFileKind.SHIFT_RECORDS,
                )
            )
            continue

        # Enforce max_field_length on non-dropped columns (and even dropped columns
        # to bound memory/work on untrusted uploads without ever logging their value).
        field_too_long = False
        for c_idx, cell in enumerate(row):
            if len(cell) > limits.max_field_length:
                issues.append(
                    PreviewIssue(
                        issue_id=_make_issue_id(
                            PreviewSeverity.RED,
                            "FIELD_LENGTH_LIMIT_EXCEEDED",
                            filename,
                            phys_row,
                            f"col_{c_idx + 1}",
                        ),
                        severity=PreviewSeverity.RED,
                        code="FIELD_LENGTH_LIMIT_EXCEEDED",
                        filename=filename,
                        physical_row=phys_row,
                        field_name=f"column_{c_idx + 1}",
                        reason=(
                            f"Cell length {len(cell)} exceeds max_field_length "
                            f"({limits.max_field_length})."
                        ),
                        remedy="Trim oversized cell content and re-export the CSV.",
                        source=CsvFileKind.SHIFT_RECORDS,
                    )
                )
                field_too_long = True
                break
        if field_too_long:
            continue

        # Explicitly ignore dropped_origin_address and dropped_destination_address!
        def _cell(key: str, _row: list[str] = row) -> str:
            idx = col_map.get(key)
            return _row[idx].strip() if idx is not None else ""

        raw_driver = _cell("driver_name")
        if not raw_driver:
            issues.append(
                PreviewIssue(
                    issue_id=_make_issue_id(
                        PreviewSeverity.RED,
                        "MISSING_REQUIRED_VALUE",
                        filename,
                        phys_row,
                        "Driver name",
                    ),
                    severity=PreviewSeverity.RED,
                    code="MISSING_REQUIRED_VALUE",
                    filename=filename,
                    physical_row=phys_row,
                    field_name="Driver name",
                    reason="Driver name is required and cannot be blank.",
                    remedy="Populate the Driver name column for this row.",
                    source=CsvFileKind.SHIFT_RECORDS,
                )
            )
            continue

        row_failed = False

        def _fail(
            field_label: str,
            reason: str,
            _phys_row: int = phys_row,
            _drv: str = raw_driver,
        ) -> None:
            nonlocal row_failed
            row_failed = True
            issues.append(
                PreviewIssue(
                    issue_id=_make_issue_id(
                        PreviewSeverity.RED,
                        "INVALID_FIELD_VALUE",
                        filename,
                        _phys_row,
                        field_label,
                    ),
                    severity=PreviewSeverity.RED,
                    code="INVALID_FIELD_VALUE",
                    filename=filename,
                    physical_row=_phys_row,
                    field_name=field_label,
                    driver_or_shift_alias=_drv,
                    reason=reason,
                    remedy=f"Correct the value in '{field_label}' and re-upload.",
                    source=CsvFileKind.SHIFT_RECORDS,
                )
            )

        shift_dt: date | None = None
        try:
            shift_dt = date.fromisoformat(_cell("shift_date"))
        except ValueError:
            _fail(
                "Shift date (PT, date shift began)",
                f"Invalid ISO date: {_cell('shift_date')!r}",
            )

        drive_s = 0
        try:
            drive_s = parse_duration_to_seconds(_cell("total_driving_duration"))
        except ValueError as exc:
            _fail("Total driving duration (HH:MM)", str(exc))

        break_s = 0
        try:
            break_s = parse_duration_to_seconds(_cell("total_break_duration"))
        except ValueError as exc:
            _fail("Total break duration (HH:MM)", str(exc))

        speed_s = 0
        try:
            speed_s = parse_duration_to_seconds(_cell("total_speeding_duration"))
        except ValueError as exc:
            _fail("Total speeding duration (HH:MM)", str(exc))

        on_duty_s: int | None = None
        if _cell("total_on_duty_duration"):
            try:
                on_duty_s = parse_duration_to_seconds(_cell("total_on_duty_duration"))
            except ValueError as exc:
                _fail("Total on-duty duration (HH:MM)", str(exc))

        speed_tracked_s: int | None = None
        if _cell("speed_tracked_duration"):
            try:
                speed_tracked_s = parse_duration_to_seconds(
                    _cell("speed_tracked_duration")
                )
            except ValueError as exc:
                _fail("Speed-tracked driving duration (HH:MM)", str(exc))

        disp_pct: Decimal | None = None
        disp_prec: int | None = None
        if _cell("speeding_percentage"):
            try:
                disp_pct, disp_prec = parse_percentage_decimal(
                    _cell("speeding_percentage")
                )
            except ValueError as exc:
                _fail("Speeding percentage", str(exc))

        if row_failed or shift_dt is None:
            continue

        if speed_tracked_s is not None and speed_s > speed_tracked_s:
            _fail(
                "Total speeding duration (HH:MM)",
                f"Speeding duration ({speed_s}s) exceeds speed-tracked duration ({speed_tracked_s}s).",
            )
            continue

        shift_rows.append(
            ParsedShiftRow(
                physical_row=phys_row,
                source_filename=filename,
                source_driver_name=raw_driver,
                shift_date=shift_dt,
                driving_seconds=drive_s,
                break_seconds=break_s,
                speeding_seconds=speed_s,
                on_duty_seconds=on_duty_s,
                speed_tracked_seconds=speed_tracked_s,
                external_samsara_id=_cell("samsara_driver_id") or None,
                samsara_shift_id=_cell("samsara_shift_id") or None,
                displayed_speeding_pct=disp_pct,
                displayed_speeding_precision=disp_prec,
                data_notes_sanitized=_sanitize_text_note(_cell("data_notes")),
            )
        )

    return tuple(shift_rows), issues


def parse_samsara_csv_file(
    upload: RawCsvUpload,
    *,
    limits: CsvImportLimits | None = None,
    reporting_window: DateWindow | None = None,
) -> ParsedCsvFileResult:
    """Detects, bounds, validates, and parses a single Samsara CSV upload."""
    eff_limits = limits or CsvImportLimits()
    filename = sanitize_upload_filename(upload.filename)
    sha256 = compute_file_sha256(upload.content)
    issues: list[PreviewIssue] = []

    # 1. Enforce max_bytes_per_file BEFORE decoding or CSV expansion.
    if len(upload.content) > eff_limits.max_bytes_per_file:
        issues.append(
            PreviewIssue(
                issue_id=_make_issue_id(
                    PreviewSeverity.RED,
                    "FILE_SIZE_LIMIT_EXCEEDED",
                    filename,
                    1,
                ),
                severity=PreviewSeverity.RED,
                code="FILE_SIZE_LIMIT_EXCEEDED",
                filename=filename,
                physical_row=1,
                reason=(
                    f"File size ({len(upload.content)} bytes) exceeds "
                    f"limit ({eff_limits.max_bytes_per_file} bytes)."
                ),
                remedy="Split the export into smaller date ranges and re-upload.",
            )
        )
        return ParsedCsvFileResult(
            filename=filename,
            sha256=sha256,
            file_kind=None,
            issues=tuple(issues),
        )

    # 2. Strict UTF-8 / UTF-8 BOM decoding and NUL-byte rejection.
    if b"\x00" in upload.content:
        issues.append(
            PreviewIssue(
                issue_id=_make_issue_id(
                    PreviewSeverity.RED, "MALFORMED_UTF8", filename, 1
                ),
                severity=PreviewSeverity.RED,
                code="MALFORMED_UTF8",
                filename=filename,
                physical_row=1,
                reason="File contains invalid NUL bytes.",
                remedy="Re-export as standard UTF-8 CSV.",
            )
        )
        return ParsedCsvFileResult(
            filename=filename,
            sha256=sha256,
            file_kind=None,
            issues=tuple(issues),
        )

    try:
        decoded = upload.content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        issues.append(
            PreviewIssue(
                issue_id=_make_issue_id(
                    PreviewSeverity.RED, "MALFORMED_UTF8", filename, 1
                ),
                severity=PreviewSeverity.RED,
                code="MALFORMED_UTF8",
                filename=filename,
                physical_row=1,
                reason=f"File is not valid UTF-8: {exc.reason}.",
                remedy="Re-save or re-export the file using UTF-8 encoding.",
            )
        )
        return ParsedCsvFileResult(
            filename=filename,
            sha256=sha256,
            file_kind=None,
            issues=tuple(issues),
        )

    if not decoded.strip():
        issues.append(
            PreviewIssue(
                issue_id=_make_issue_id(
                    PreviewSeverity.RED, "EMPTY_CSV_FILE", filename, 1
                ),
                severity=PreviewSeverity.RED,
                code="EMPTY_CSV_FILE",
                filename=filename,
                physical_row=1,
                reason="Uploaded CSV file is empty.",
                remedy="Upload a non-empty Samsara CSV export.",
            )
        )
        return ParsedCsvFileResult(
            filename=filename,
            sha256=sha256,
            file_kind=None,
            issues=tuple(issues),
        )

    # 3. Check for unclosed quotes before parsing records.
    if _check_unclosed_quotes(decoded):
        issues.append(
            PreviewIssue(
                issue_id=_make_issue_id(
                    PreviewSeverity.RED, "MALFORMED_CSV_QUOTES", filename, 1
                ),
                severity=PreviewSeverity.RED,
                code="MALFORMED_CSV_QUOTES",
                filename=filename,
                physical_row=1,
                reason="CSV contains an unclosed quoted field.",
                remedy="Fix malformed quotes or re-export the CSV from Samsara.",
            )
        )
        return ParsedCsvFileResult(
            filename=filename,
            sha256=sha256,
            file_kind=None,
            issues=tuple(issues),
        )

    try:
        records = _iter_csv_records_with_physical_rows(decoded)
    except csv.Error as exc:
        issues.append(
            PreviewIssue(
                issue_id=_make_issue_id(
                    PreviewSeverity.RED, "MALFORMED_CSV_SYNTAX", filename, 1
                ),
                severity=PreviewSeverity.RED,
                code="MALFORMED_CSV_SYNTAX",
                filename=filename,
                physical_row=1,
                reason=f"Malformed CSV syntax: {exc}",
                remedy="Re-export the CSV with valid RFC 4180 quoting.",
            )
        )
        return ParsedCsvFileResult(
            filename=filename,
            sha256=sha256,
            file_kind=None,
            issues=tuple(issues),
        )

    if not records:
        issues.append(
            PreviewIssue(
                issue_id=_make_issue_id(
                    PreviewSeverity.RED, "EMPTY_CSV_FILE", filename, 1
                ),
                severity=PreviewSeverity.RED,
                code="EMPTY_CSV_FILE",
                filename=filename,
                physical_row=1,
                reason="Uploaded CSV file has no header row.",
                remedy="Upload a valid Samsara CSV export with headers.",
            )
        )
        return ParsedCsvFileResult(
            filename=filename,
            sha256=sha256,
            file_kind=None,
            issues=tuple(issues),
        )

    header_phys_row, raw_headers = records[0]
    data_records = records[1:]

    # 4. Enforce max_rows_per_file BEFORE row expansion (count non-blank data rows).
    non_blank_data_rows = sum(
        1 for _, r in data_records if any(cell.strip() for cell in r)
    )
    if non_blank_data_rows > eff_limits.max_rows_per_file:
        issues.append(
            PreviewIssue(
                issue_id=_make_issue_id(
                    PreviewSeverity.RED, "ROW_LIMIT_EXCEEDED", filename, 1
                ),
                severity=PreviewSeverity.RED,
                code="ROW_LIMIT_EXCEEDED",
                filename=filename,
                physical_row=1,
                reason=(
                    f"CSV contains {non_blank_data_rows} data rows, exceeding "
                    f"max_rows_per_file ({eff_limits.max_rows_per_file})."
                ),
                remedy="Split the export into smaller date ranges and re-upload.",
            )
        )
        return ParsedCsvFileResult(
            filename=filename,
            sha256=sha256,
            file_kind=None,
            issues=tuple(issues),
            row_count=non_blank_data_rows,
        )

    # 5. Enforce max_field_length on header cells.
    for h_idx, h_cell in enumerate(raw_headers):
        if len(h_cell) > eff_limits.max_field_length:
            issues.append(
                PreviewIssue(
                    issue_id=_make_issue_id(
                        PreviewSeverity.RED,
                        "FIELD_LENGTH_LIMIT_EXCEEDED",
                        filename,
                        header_phys_row,
                        f"header_{h_idx + 1}",
                    ),
                    severity=PreviewSeverity.RED,
                    code="FIELD_LENGTH_LIMIT_EXCEEDED",
                    filename=filename,
                    physical_row=header_phys_row,
                    field_name=f"header_{h_idx + 1}",
                    reason=(
                        f"Header length {len(h_cell)} exceeds max_field_length "
                        f"({eff_limits.max_field_length})."
                    ),
                    remedy="Fix malformed header row and re-upload.",
                )
            )
            return ParsedCsvFileResult(
                filename=filename,
                sha256=sha256,
                file_kind=None,
                issues=tuple(issues),
            )

    # 6. Check for duplicate normalized headers (line 1).
    seen_norm_headers: dict[str, str] = {}
    for raw_h in raw_headers:
        norm_h = normalize_header_name(raw_h)
        if not norm_h:
            issues.append(
                PreviewIssue(
                    issue_id=_make_issue_id(
                        PreviewSeverity.RED,
                        "EMPTY_HEADER_COLUMN",
                        filename,
                        header_phys_row,
                    ),
                    severity=PreviewSeverity.RED,
                    code="EMPTY_HEADER_COLUMN",
                    filename=filename,
                    physical_row=header_phys_row,
                    field_name="(blank)",
                    reason="Header row contains an empty column name.",
                    remedy="Remove blank header columns and re-upload.",
                )
            )
            continue
        if norm_h in seen_norm_headers:
            issues.append(
                PreviewIssue(
                    issue_id=_make_issue_id(
                        PreviewSeverity.RED,
                        "DUPLICATE_OR_CONFLICTING_HEADER",
                        filename,
                        header_phys_row,
                        raw_h.strip(),
                    ),
                    severity=PreviewSeverity.RED,
                    code="DUPLICATE_OR_CONFLICTING_HEADER",
                    filename=filename,
                    physical_row=header_phys_row,
                    field_name=raw_h.strip(),
                    reason=(
                        f"Duplicate normalized header '{raw_h.strip()}' conflicts "
                        f"with '{seen_norm_headers[norm_h]}'."
                    ),
                    remedy="Remove duplicate columns so each header appears once.",
                )
            )
        else:
            seen_norm_headers[norm_h] = raw_h.strip()

    # 7. Detect CSV kind strictly by normalized headers.
    file_kind, col_map, missing_req, extra_cols = detect_csv_kind_from_headers(
        raw_headers
    )
    if file_kind is None:
        issues.append(
            PreviewIssue(
                issue_id=_make_issue_id(
                    PreviewSeverity.RED,
                    "UNRECOGNIZED_FILE_SIGNATURE",
                    filename,
                    header_phys_row,
                ),
                severity=PreviewSeverity.RED,
                code="UNRECOGNIZED_FILE_SIGNATURE",
                filename=filename,
                physical_row=header_phys_row,
                reason=(
                    "File headers do not match any supported Samsara CSV schema "
                    "(Driver Summary, Individual Shift Records, or Hub Summary)."
                ),
                remedy="Export using the standardized Samsara AI export prompt.",
            )
        )
        return ParsedCsvFileResult(
            filename=filename,
            sha256=sha256,
            file_kind=None,
            issues=tuple(issues),
            row_count=non_blank_data_rows,
        )

    # Check for conflicting aliases mapping to the same canonical field (e.g. "Driver ID" + "Samsara driver ID").
    req_aliases, opt_aliases, canonical_order = _SCHEMA_SPECS[file_kind]
    alias_lookup = _build_alias_lookup(req_aliases, opt_aliases)
    seen_canonical: dict[str, str] = {}
    for raw_h in raw_headers:
        norm_h = normalize_header_name(raw_h)
        canon = alias_lookup.get(norm_h)
        if canon is None:
            continue
        if (
            canon in seen_canonical
            and seen_canonical[canon].lower() != raw_h.strip().lower()
        ):
            issues.append(
                PreviewIssue(
                    issue_id=_make_issue_id(
                        PreviewSeverity.RED,
                        "DUPLICATE_OR_CONFLICTING_HEADER",
                        filename,
                        header_phys_row,
                        raw_h.strip(),
                    ),
                    severity=PreviewSeverity.RED,
                    code="DUPLICATE_OR_CONFLICTING_HEADER",
                    filename=filename,
                    physical_row=header_phys_row,
                    field_name=raw_h.strip(),
                    reason=(
                        f"Conflicting alias header '{raw_h.strip()}' maps to the same "
                        f"field as '{seen_canonical[canon]}'."
                    ),
                    remedy="Keep only one column for this field and re-upload.",
                    source=file_kind,
                )
            )
        else:
            seen_canonical[canon] = raw_h.strip()

    for missing_col in missing_req:
        issues.append(
            PreviewIssue(
                issue_id=_make_issue_id(
                    PreviewSeverity.RED,
                    "MISSING_REQUIRED_HEADER",
                    filename,
                    header_phys_row,
                    missing_col,
                ),
                severity=PreviewSeverity.RED,
                code="MISSING_REQUIRED_HEADER",
                filename=filename,
                physical_row=header_phys_row,
                field_name=missing_col,
                reason=f"Missing required header column '{missing_col}'.",
                remedy=f"Include '{missing_col}' in the CSV export and re-upload.",
                source=file_kind,
            )
        )

    # If any header-level RED errors exist, stop before row parsing (no partial file success).
    if any(i.severity is PreviewSeverity.RED for i in issues):
        return ParsedCsvFileResult(
            filename=filename,
            sha256=sha256,
            file_kind=file_kind,
            issues=tuple(issues),
            row_count=non_blank_data_rows,
            extra_columns=extra_cols,
        )

    # Green/Blue automatic notices for extra unknown columns and reordered columns.
    if extra_cols:
        issues.append(
            PreviewIssue(
                issue_id=_make_issue_id(
                    PreviewSeverity.GREEN_BLUE,
                    "EXTRA_OPTIONAL_COLUMNS",
                    filename,
                    header_phys_row,
                    ",".join(extra_cols),
                ),
                severity=PreviewSeverity.GREEN_BLUE,
                code="EXTRA_OPTIONAL_COLUMNS",
                filename=filename,
                physical_row=header_phys_row,
                reason=(
                    f"Ignored {len(extra_cols)} extra unrecognized column(s) automatically: "
                    f"{', '.join(extra_cols)}."
                ),
                source=file_kind,
            )
        )

    present_canonical = [
        alias_lookup[normalize_header_name(h)]
        for h in raw_headers
        if normalize_header_name(h) in alias_lookup
        and alias_lookup[normalize_header_name(h)] in canonical_order
    ]
    expected_present_order = [c for c in canonical_order if c in set(present_canonical)]
    was_reordered = present_canonical != expected_present_order
    if was_reordered:
        issues.append(
            PreviewIssue(
                issue_id=_make_issue_id(
                    PreviewSeverity.GREEN_BLUE,
                    "REORDERED_COLUMNS",
                    filename,
                    header_phys_row,
                ),
                severity=PreviewSeverity.GREEN_BLUE,
                code="REORDERED_COLUMNS",
                filename=filename,
                physical_row=header_phys_row,
                reason="Reordered columns matched automatically by header signature.",
                source=file_kind,
            )
        )

    # 8. Parse data rows by detected file kind.
    expected_col_count = len(raw_headers)
    if file_kind is CsvFileKind.DRIVER_SUMMARY:
        parsed_c1, dtos_c1, row_issues = _parse_csv1_rows(
            filename=filename,
            records=data_records,
            col_map=col_map,
            expected_col_count=expected_col_count,
            limits=eff_limits,
            reporting_window=reporting_window,
        )
        issues.extend(row_issues)
        return ParsedCsvFileResult(
            filename=filename,
            sha256=sha256,
            file_kind=file_kind,
            parsed_driver_summaries=parsed_c1,
            driver_summaries=dtos_c1,
            issues=tuple(issues),
            row_count=non_blank_data_rows,
            extra_columns=extra_cols,
            was_reordered=was_reordered,
        )

    if file_kind is CsvFileKind.HUB_SUMMARY:
        hub_sums, row_issues = _parse_csv3_rows(
            filename=filename,
            records=data_records,
            col_map=col_map,
            expected_col_count=expected_col_count,
            limits=eff_limits,
        )
        issues.extend(row_issues)
        return ParsedCsvFileResult(
            filename=filename,
            sha256=sha256,
            file_kind=file_kind,
            hub_summaries=hub_sums,
            issues=tuple(issues),
            row_count=non_blank_data_rows,
            extra_columns=extra_cols,
            was_reordered=was_reordered,
        )

    shift_rows, row_issues = _parse_csv2_rows_basic(
        filename=filename,
        records=data_records,
        col_map=col_map,
        expected_col_count=expected_col_count,
        limits=eff_limits,
    )
    issues.extend(row_issues)
    return ParsedCsvFileResult(
        filename=filename,
        sha256=sha256,
        file_kind=file_kind,
        shift_rows=shift_rows,
        issues=tuple(issues),
        row_count=non_blank_data_rows,
        extra_columns=extra_cols,
        was_reordered=was_reordered,
    )


def parse_samsara_uploads(
    uploads: Sequence[RawCsvUpload],
    *,
    limits: CsvImportLimits | None = None,
    reporting_window: DateWindow | None = None,
) -> ParsedUploadBundle:
    """Enforces file-count limits and parses 1..N uploaded Samsara CSV files."""
    eff_limits = limits or CsvImportLimits()
    all_issues: list[PreviewIssue] = []

    if not uploads:
        all_issues.append(
            PreviewIssue(
                issue_id=_make_issue_id(
                    PreviewSeverity.RED, "NO_FILES_UPLOADED", "(batch)", 1
                ),
                severity=PreviewSeverity.RED,
                code="NO_FILES_UPLOADED",
                filename="(batch)",
                physical_row=1,
                reason="At least one Samsara CSV file must be uploaded.",
                remedy="Upload one or more Samsara CSV exports.",
            )
        )
        return ParsedUploadBundle(
            files=(),
            source_digest=compute_batch_source_digest(()),
            issues=tuple(all_issues),
            parsed_driver_summaries=(),
            driver_summaries=(),
            shift_rows=(),
            hub_summaries=(),
            file_kinds_present=(),
        )

    if len(uploads) > eff_limits.max_files:
        all_issues.append(
            PreviewIssue(
                issue_id=_make_issue_id(
                    PreviewSeverity.RED, "FILE_COUNT_LIMIT_EXCEEDED", "(batch)", 1
                ),
                severity=PreviewSeverity.RED,
                code="FILE_COUNT_LIMIT_EXCEEDED",
                filename="(batch)",
                physical_row=1,
                reason=(
                    f"Uploaded {len(uploads)} files, exceeding max_files "
                    f"({eff_limits.max_files})."
                ),
                remedy=f"Upload at most {eff_limits.max_files} CSV files per batch.",
            )
        )
        return ParsedUploadBundle(
            files=(),
            source_digest=compute_batch_source_digest(()),
            issues=tuple(all_issues),
            parsed_driver_summaries=(),
            driver_summaries=(),
            shift_rows=(),
            hub_summaries=(),
            file_kinds_present=(),
        )

    parsed_files: list[ParsedCsvFileResult] = []
    all_parsed_c1: list[ParsedDriverSummaryRow] = []
    all_dtos_c1: list[SamsaraDriverSummaryDTO] = []
    all_shifts: list[ParsedShiftRow] = []
    all_hub: list[SamsaraHubSummaryDTO] = []
    kinds_present: list[CsvFileKind] = []

    for upload in uploads:
        res = parse_samsara_csv_file(
            upload, limits=eff_limits, reporting_window=reporting_window
        )
        parsed_files.append(res)
        all_issues.extend(res.issues)
        all_parsed_c1.extend(res.parsed_driver_summaries)
        all_dtos_c1.extend(res.driver_summaries)
        all_shifts.extend(res.shift_rows)
        all_hub.extend(res.hub_summaries)
        if res.file_kind is not None and res.file_kind not in kinds_present:
            kinds_present.append(res.file_kind)

    source_digest = compute_batch_source_digest([f.sha256 for f in parsed_files])
    return ParsedUploadBundle(
        files=tuple(parsed_files),
        source_digest=source_digest,
        issues=tuple(all_issues),
        parsed_driver_summaries=tuple(all_parsed_c1),
        driver_summaries=tuple(all_dtos_c1),
        shift_rows=tuple(all_shifts),
        hub_summaries=tuple(all_hub),
        file_kinds_present=tuple(kinds_present),
    )


# ==============================================================================
# SAFE CSV EXPORT HELPER (FORMULA INJECTION NEUTRALIZATION)
# ==============================================================================


def export_safe_csv(
    headers: Sequence[str],
    rows: Iterable[Sequence[object]],
    *,
    numeric_columns: frozenset[int] = frozenset(),
) -> str:
    """Exports tabular data to CSV, neutralizing formula-injection prefixes on text cells.

    Reuses `sanitize_csv_text_cell` from `src.ranking_engine` (which also catches
    leading-whitespace formula prefixes like `' =SUM(A1)'`). Numeric columns specified
    in `numeric_columns` preserve valid numeric values cleanly.
    """
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow([sanitize_csv_text_cell(h) for h in headers])
    for row in rows:
        out_row: list[str] = []
        for idx, cell in enumerate(row):
            if cell is None:
                out_row.append("")
            elif (
                idx in numeric_columns
                and isinstance(cell, (int, float, Decimal))
                and not isinstance(cell, bool)
            ):
                out_row.append(str(cell))
            else:
                out_row.append(sanitize_csv_text_cell(cell))
        writer.writerow(out_row)
    return buf.getvalue()


__all__ = [
    "DEFAULT_MAX_BYTES_PER_FILE",
    "DEFAULT_MAX_FIELD_LENGTH",
    "DEFAULT_MAX_FILES",
    "DEFAULT_MAX_ROWS_PER_FILE",
    "DROPPED_ADDRESS_HEADERS",
    "HUB_TIMEZONE_NAME",
    "HUB_TZ",
    "CsvImportLimits",
    "ParsedCsvFileResult",
    "ParsedDriverSummaryRow",
    "ParsedShiftRow",
    "ParsedUploadBundle",
    "RawCsvUpload",
    "compute_batch_source_digest",
    "compute_file_sha256",
    "detect_csv_kind_from_headers",
    "export_safe_csv",
    "normalize_header_name",
    "parse_duration_to_seconds",
    "parse_percentage_decimal",
    "parse_samsara_csv_file",
    "parse_samsara_uploads",
    "sanitize_upload_filename",
]
