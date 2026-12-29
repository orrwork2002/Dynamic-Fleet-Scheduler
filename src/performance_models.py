"""Frozen, pure-Python domain contracts for Driver Performance Scorecards (`D-014`).

This module defines the immutable cross-track value types shared across CSV ingestion
(`src/samsara_csv.py`), deterministic metric computation (`src/performance_engine.py`),
persistence/services (`src/performance_store.py`, `src/performance_service.py`),
ranking integration (`src/ranking_engine.py`, `src/ranking_store.py`), employee print
export (`src/scorecard_export.py`), and Streamlit views (`src/ui/`).

Zero `streamlit`, zero `sqlalchemy`/DB imports, and zero side effects.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any, TypeVar

_E = TypeVar("_E", bound=StrEnum)
_T = TypeVar("_T")

# ==============================================================================
# 0. INTERNAL VALIDATION & COERCION HELPERS
# ==============================================================================


def _require_non_empty_str(value: str, field_name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a str, got {type(value).__name__}")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} must be non-empty")
    return cleaned


def _optional_clean_str(value: str | None, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(
            f"{field_name} must be a str or None, got {type(value).__name__}"
        )
    cleaned = value.strip()
    return cleaned or None


def _require_int(
    value: int,
    field_name: str,
    *,
    min_value: int | None = None,
    max_value: int | None = None,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field_name} must be an int, got {type(value).__name__}")
    if min_value is not None and value < min_value:
        raise ValueError(f"{field_name} must be >= {min_value}, got {value}")
    if max_value is not None and value > max_value:
        raise ValueError(f"{field_name} must be <= {max_value}, got {value}")
    return value


def _optional_int(
    value: int | None,
    field_name: str,
    *,
    min_value: int | None = None,
    max_value: int | None = None,
) -> int | None:
    if value is None:
        return None
    return _require_int(value, field_name, min_value=min_value, max_value=max_value)


def _require_finite_float(
    value: float,
    field_name: str,
    *,
    min_value: float | None = None,
    max_value: float | None = None,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(
            f"{field_name} must be a finite float, got {type(value).__name__}"
        )
    coerced = float(value)
    if not math.isfinite(coerced):
        raise ValueError(f"{field_name} must be finite, got {value!r}")
    if min_value is not None and coerced < min_value:
        raise ValueError(f"{field_name} must be >= {min_value}, got {coerced}")
    if max_value is not None and coerced > max_value:
        raise ValueError(f"{field_name} must be <= {max_value}, got {coerced}")
    return coerced


def _optional_finite_float(
    value: float | None,
    field_name: str,
    *,
    min_value: float | None = None,
    max_value: float | None = None,
) -> float | None:
    if value is None:
        return None
    return _require_finite_float(
        value, field_name, min_value=min_value, max_value=max_value
    )


def _require_finite_decimal(
    value: Decimal | int | str,
    field_name: str,
    *,
    min_value: Decimal | None = None,
    max_value: Decimal | None = None,
) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (Decimal, int, str)):
        raise TypeError(
            f"{field_name} must be a Decimal, int, or str, got {type(value).__name__}"
        )
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(
            f"{field_name} must be a valid Decimal, got {value!r}"
        ) from exc
    if not dec.is_finite():
        raise ValueError(f"{field_name} must be finite, got {value!r}")
    if min_value is not None and dec < min_value:
        raise ValueError(f"{field_name} must be >= {min_value}, got {dec}")
    if max_value is not None and dec > max_value:
        raise ValueError(f"{field_name} must be <= {max_value}, got {dec}")
    return dec


def _optional_finite_decimal(
    value: Decimal | int | str | None,
    field_name: str,
    *,
    min_value: Decimal | None = None,
    max_value: Decimal | None = None,
) -> Decimal | None:
    if value is None:
        return None
    return _require_finite_decimal(
        value, field_name, min_value=min_value, max_value=max_value
    )


def _require_date(value: date, field_name: str) -> date:
    if not isinstance(value, date) or isinstance(value, datetime):
        raise TypeError(
            f"{field_name} must be a datetime.date (not datetime), got {type(value).__name__}"
        )
    return value


def _optional_date(value: date | None, field_name: str) -> date | None:
    if value is None:
        return None
    return _require_date(value, field_name)


def _require_utc_datetime(value: datetime, field_name: str) -> datetime:
    if not isinstance(value, datetime):
        raise TypeError(
            f"{field_name} must be a timezone-aware datetime, got {type(value).__name__}"
        )
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(
            f"{field_name} must be timezone-aware (naive datetime rejected)"
        )
    return value.astimezone(UTC)


def _optional_utc_datetime(value: datetime | None, field_name: str) -> datetime | None:
    if value is None:
        return None
    return _require_utc_datetime(value, field_name)


def _require_naive_time(value: time, field_name: str) -> time:
    if not isinstance(value, time):
        raise TypeError(
            f"{field_name} must be a datetime.time, got {type(value).__name__}"
        )
    if value.tzinfo is not None:
        raise ValueError(f"{field_name} must be a naive local PT time without tzinfo")
    return value


def _require_bool(value: bool, field_name: str) -> bool:
    if not isinstance(value, bool):
        raise TypeError(f"{field_name} must be a bool, got {type(value).__name__}")
    return value


def _require_enum(value: _E, enum_cls: type[_E], field_name: str) -> _E:
    if not isinstance(value, enum_cls):
        raise TypeError(
            f"{field_name} must be a {enum_cls.__name__}, got {type(value).__name__}"
        )
    return value


def _optional_enum(value: _E | None, enum_cls: type[_E], field_name: str) -> _E | None:
    if value is None:
        return None
    return _require_enum(value, enum_cls, field_name)


def _require_typed_tuple(
    value: tuple[_T, ...], item_type: type[_T], field_name: str
) -> tuple[_T, ...]:
    if not isinstance(value, tuple):
        raise TypeError(
            f"{field_name} must be a tuple of {item_type.__name__}, got {type(value).__name__}"
        )
    for idx, item in enumerate(value):
        if not isinstance(item, item_type):
            raise TypeError(
                f"{field_name}[{idx}] must be {item_type.__name__}, got {type(item).__name__}"
            )
    return value


def _require_mapping(value: Mapping[str, Any], field_name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise TypeError(f"{field_name} must be a Mapping, got {type(value).__name__}")
    return value


def _optional_mapping(
    value: Mapping[str, Any] | None, field_name: str
) -> Mapping[str, Any] | None:
    if value is None:
        return None
    return _require_mapping(value, field_name)


# ==============================================================================
# 1. CANONICAL DRIVER IDENTITY
# ==============================================================================


class DriverIdentityKind(StrEnum):
    """Distinguishes active/roster scheduler drivers from archived performance-only drivers."""

    SCHEDULER = "scheduler"
    ARCHIVED = "archived"


@dataclass(frozen=True)
class CanonicalDriverIdentity:
    """Immutable, namespaced driver identity decoupled from replaceable `driver_profiles` rows."""

    kind: DriverIdentityKind
    canonical_key: str
    display_label: str
    scheduler_driver_name: str | None = None
    archived_driver_id: int | None = None
    external_samsara_id: str | None = None

    def __post_init__(self) -> None:
        kind = _require_enum(self.kind, DriverIdentityKind, "kind")
        key = _require_non_empty_str(self.canonical_key, "canonical_key")
        label = _require_non_empty_str(self.display_label, "display_label")
        sched_name = _optional_clean_str(
            self.scheduler_driver_name, "scheduler_driver_name"
        )
        arch_id = _optional_int(
            self.archived_driver_id, "archived_driver_id", min_value=1
        )
        ext_id = _optional_clean_str(self.external_samsara_id, "external_samsara_id")

        if kind is DriverIdentityKind.SCHEDULER:
            if not key.startswith("scheduler:") or len(key) <= len("scheduler:"):
                raise ValueError(
                    "SCHEDULER canonical_key must be namespaced as 'scheduler:<key>'"
                )
            if sched_name is None:
                raise ValueError(
                    "scheduler_driver_name is required when kind is SCHEDULER"
                )
            if arch_id is not None:
                raise ValueError(
                    "archived_driver_id must be None when kind is SCHEDULER"
                )
        else:
            if not key.startswith("archived:") or len(key) <= len("archived:"):
                raise ValueError(
                    "ARCHIVED canonical_key must be namespaced as 'archived:<id>'"
                )
            if arch_id is None:
                raise ValueError("archived_driver_id is required when kind is ARCHIVED")
            if sched_name is not None:
                raise ValueError(
                    "scheduler_driver_name must be None when kind is ARCHIVED"
                )

        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "canonical_key", key)
        object.__setattr__(self, "display_label", label)
        object.__setattr__(self, "scheduler_driver_name", sched_name)
        object.__setattr__(self, "archived_driver_id", arch_id)
        object.__setattr__(self, "external_samsara_id", ext_id)

    @classmethod
    def for_scheduler(
        cls,
        driver_name: str,
        *,
        external_samsara_id: str | None = None,
    ) -> CanonicalDriverIdentity:
        """Constructs a canonical scheduler-roster driver identity."""
        clean = _require_non_empty_str(driver_name, "driver_name")
        return cls(
            kind=DriverIdentityKind.SCHEDULER,
            canonical_key=f"scheduler:{clean.lower()}",
            display_label=clean,
            scheduler_driver_name=clean,
            archived_driver_id=None,
            external_samsara_id=external_samsara_id,
        )

    @classmethod
    def for_archived(
        cls,
        archived_driver_id: int,
        display_label: str,
        *,
        external_samsara_id: str | None = None,
    ) -> CanonicalDriverIdentity:
        """Constructs a canonical archived performance-only driver identity."""
        arch_id = _require_int(archived_driver_id, "archived_driver_id", min_value=1)
        clean_label = _require_non_empty_str(display_label, "display_label")
        return cls(
            kind=DriverIdentityKind.ARCHIVED,
            canonical_key=f"archived:{arch_id}",
            display_label=clean_label,
            scheduler_driver_name=None,
            archived_driver_id=arch_id,
            external_samsara_id=external_samsara_id,
        )


# ==============================================================================
# 2. POLICY & DATE WINDOW
# ==============================================================================


@dataclass(frozen=True)
class DateWindow:
    """Inclusive Pacific Time (`America/Los_Angeles`) date window (`start_date <= end_date`)."""

    start_date: date
    end_date: date

    def __post_init__(self) -> None:
        start = _require_date(self.start_date, "start_date")
        end = _require_date(self.end_date, "end_date")
        if start > end:
            raise ValueError(
                f"start_date ({start.isoformat()}) must be <= end_date ({end.isoformat()})"
            )
        object.__setattr__(self, "start_date", start)
        object.__setattr__(self, "end_date", end)

    @property
    def num_days(self) -> int:
        """Inclusive number of PT calendar days in this window."""
        return (self.end_date - self.start_date).days + 1

    def contains(self, shift_date: date) -> bool:
        """Returns True if `shift_date` falls within `[start_date, end_date]` inclusive."""
        checked = _require_date(shift_date, "shift_date")
        return self.start_date <= checked <= self.end_date


@dataclass(frozen=True)
class PerformancePolicyConfig:
    """Persisted scorecard & ranking policy configuration (`D-014c/d/e/f`)."""

    use_scorecard_ranking_inputs: bool = False
    driving_target_minutes: int = 390
    min_performance_shifts: int = 5
    morning_shift_start_time: time = time(6, 0)
    afternoon_shift_start_time: time = time(14, 30)
    shift_midpoint_cutoff_time: time = time(12, 0)
    short_shift_display_minutes: int = 360
    scorecard_drive_weight: Decimal = Decimal(50)
    scorecard_on_time_weight: Decimal = Decimal(30)
    scorecard_speed_weight: Decimal = Decimal(20)
    scorecard_target_weight: Decimal = Decimal(0)
    scorecard_incomplete_weight: Decimal = Decimal(0)

    def __post_init__(self) -> None:
        use_sc = _require_bool(
            self.use_scorecard_ranking_inputs, "use_scorecard_ranking_inputs"
        )
        target_min = _require_int(
            self.driving_target_minutes, "driving_target_minutes", min_value=1
        )
        min_shifts = _require_int(
            self.min_performance_shifts, "min_performance_shifts", min_value=1
        )
        short_min = _require_int(
            self.short_shift_display_minutes, "short_shift_display_minutes", min_value=1
        )

        morning_t = _require_naive_time(
            self.morning_shift_start_time, "morning_shift_start_time"
        )
        midpoint_t = _require_naive_time(
            self.shift_midpoint_cutoff_time, "shift_midpoint_cutoff_time"
        )
        afternoon_t = _require_naive_time(
            self.afternoon_shift_start_time, "afternoon_shift_start_time"
        )
        if not (morning_t < midpoint_t < afternoon_t):
            raise ValueError(
                "Shift clocks must satisfy strict ordering "
                f"morning ({morning_t}) < midpoint ({midpoint_t}) < afternoon ({afternoon_t})"
            )

        w_drive = _require_finite_decimal(
            self.scorecard_drive_weight,
            "scorecard_drive_weight",
            min_value=Decimal(0),
        )
        w_on_time = _require_finite_decimal(
            self.scorecard_on_time_weight,
            "scorecard_on_time_weight",
            min_value=Decimal(0),
        )
        w_speed = _require_finite_decimal(
            self.scorecard_speed_weight,
            "scorecard_speed_weight",
            min_value=Decimal(0),
        )
        w_target = _require_finite_decimal(
            self.scorecard_target_weight,
            "scorecard_target_weight",
            min_value=Decimal(0),
        )
        w_incomplete = _require_finite_decimal(
            self.scorecard_incomplete_weight,
            "scorecard_incomplete_weight",
            min_value=Decimal(0),
        )

        object.__setattr__(self, "use_scorecard_ranking_inputs", use_sc)
        object.__setattr__(self, "driving_target_minutes", target_min)
        object.__setattr__(self, "min_performance_shifts", min_shifts)
        object.__setattr__(self, "morning_shift_start_time", morning_t)
        object.__setattr__(self, "afternoon_shift_start_time", afternoon_t)
        object.__setattr__(self, "shift_midpoint_cutoff_time", midpoint_t)
        object.__setattr__(self, "short_shift_display_minutes", short_min)
        object.__setattr__(self, "scorecard_drive_weight", w_drive)
        object.__setattr__(self, "scorecard_on_time_weight", w_on_time)
        object.__setattr__(self, "scorecard_speed_weight", w_speed)
        object.__setattr__(self, "scorecard_target_weight", w_target)
        object.__setattr__(self, "scorecard_incomplete_weight", w_incomplete)

    @property
    def driving_target_seconds(self) -> int:
        return self.driving_target_minutes * 60

    @property
    def short_shift_display_seconds(self) -> int:
        return self.short_shift_display_minutes * 60


# ==============================================================================
# 3. SHIFTS & QUALITY CODES
# ==============================================================================


class ShiftQualityCode(StrEnum):
    """Structured telemetry/parsing quality flags for Samsara shift records."""

    DUTY_LOG_INCOMPLETE = "duty_log_incomplete"
    MISSING_SPEED_TRACKED_DENOMINATOR = "missing_speed_tracked_denominator"
    AMBIGUOUS_LOCAL_TIME = "ambiguous_local_time"
    NONEXISTENT_LOCAL_TIME = "nonexistent_local_time"
    OVERNIGHT_RESOLVED = "overnight_resolved"


def _validate_shift_core_fields(
    *,
    driver_identity: CanonicalDriverIdentity,
    shift_date: date,
    driving_seconds: int,
    break_seconds: int,
    speeding_seconds: int,
    on_duty_seconds: int | None,
    speed_tracked_seconds: int | None,
    on_duty_start_utc: datetime | None,
    first_drive_departure_utc: datetime | None,
    last_drive_return_utc: datetime | None,
    off_duty_utc: datetime | None,
    duty_record_incomplete: bool,
    quality_codes: tuple[ShiftQualityCode, ...],
    samsara_shift_id: str | None,
    displayed_speeding_pct: Decimal | None,
    data_notes_sanitized: str | None,
) -> dict[str, Any]:
    if not isinstance(driver_identity, CanonicalDriverIdentity):
        raise TypeError(
            f"driver_identity must be CanonicalDriverIdentity, got {type(driver_identity).__name__}"
        )
    s_date = _require_date(shift_date, "shift_date")
    drive_s = _require_int(driving_seconds, "driving_seconds", min_value=0)
    break_s = _require_int(break_seconds, "break_seconds", min_value=0)
    speed_s = _require_int(speeding_seconds, "speeding_seconds", min_value=0)
    duty_s = _optional_int(on_duty_seconds, "on_duty_seconds", min_value=0)
    tracked_s = _optional_int(
        speed_tracked_seconds, "speed_tracked_seconds", min_value=0
    )
    if tracked_s is not None and speed_s > tracked_s:
        raise ValueError(
            f"speeding_seconds ({speed_s}) cannot exceed speed_tracked_seconds ({tracked_s})"
        )

    on_duty_dt = _optional_utc_datetime(on_duty_start_utc, "on_duty_start_utc")
    dep_dt = _optional_utc_datetime(
        first_drive_departure_utc, "first_drive_departure_utc"
    )
    ret_dt = _optional_utc_datetime(last_drive_return_utc, "last_drive_return_utc")
    off_duty_dt = _optional_utc_datetime(off_duty_utc, "off_duty_utc")

    if on_duty_dt is not None and off_duty_dt is not None and off_duty_dt < on_duty_dt:
        raise ValueError(
            f"off_duty_utc ({off_duty_dt.isoformat()}) cannot precede "
            f"on_duty_start_utc ({on_duty_dt.isoformat()})"
        )
    if dep_dt is not None and ret_dt is not None and ret_dt < dep_dt:
        raise ValueError(
            f"last_drive_return_utc ({ret_dt.isoformat()}) cannot precede "
            f"first_drive_departure_utc ({dep_dt.isoformat()})"
        )

    duty_inc = _require_bool(duty_record_incomplete, "duty_record_incomplete")
    q_codes = _require_typed_tuple(quality_codes, ShiftQualityCode, "quality_codes")
    shift_ext_id = _optional_clean_str(samsara_shift_id, "samsara_shift_id")
    disp_pct = _optional_finite_decimal(
        displayed_speeding_pct,
        "displayed_speeding_pct",
        min_value=Decimal(0),
        max_value=Decimal(100),
    )
    notes = _optional_clean_str(data_notes_sanitized, "data_notes_sanitized")

    return {
        "driver_identity": driver_identity,
        "shift_date": s_date,
        "driving_seconds": drive_s,
        "break_seconds": break_s,
        "speeding_seconds": speed_s,
        "on_duty_seconds": duty_s,
        "speed_tracked_seconds": tracked_s,
        "on_duty_start_utc": on_duty_dt,
        "first_drive_departure_utc": dep_dt,
        "last_drive_return_utc": ret_dt,
        "off_duty_utc": off_duty_dt,
        "duty_record_incomplete": duty_inc,
        "quality_codes": q_codes,
        "samsara_shift_id": shift_ext_id,
        "displayed_speeding_pct": disp_pct,
        "data_notes_sanitized": notes,
    }


@dataclass(frozen=True)
class SamsaraShiftInput:
    """Validated shift-level telemetry input (CSV 2 authoritative source, pre-persistence)."""

    driver_identity: CanonicalDriverIdentity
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
    samsara_shift_id: str | None = None
    natural_shift_key: str | None = None
    displayed_speeding_pct: Decimal | None = None
    data_notes_sanitized: str | None = None

    def __post_init__(self) -> None:
        validated = _validate_shift_core_fields(
            driver_identity=self.driver_identity,
            shift_date=self.shift_date,
            driving_seconds=self.driving_seconds,
            break_seconds=self.break_seconds,
            speeding_seconds=self.speeding_seconds,
            on_duty_seconds=self.on_duty_seconds,
            speed_tracked_seconds=self.speed_tracked_seconds,
            on_duty_start_utc=self.on_duty_start_utc,
            first_drive_departure_utc=self.first_drive_departure_utc,
            last_drive_return_utc=self.last_drive_return_utc,
            off_duty_utc=self.off_duty_utc,
            duty_record_incomplete=self.duty_record_incomplete,
            quality_codes=self.quality_codes,
            samsara_shift_id=self.samsara_shift_id,
            displayed_speeding_pct=self.displayed_speeding_pct,
            data_notes_sanitized=self.data_notes_sanitized,
        )
        nat_key = _optional_clean_str(self.natural_shift_key, "natural_shift_key")
        for attr, val in validated.items():
            object.__setattr__(self, attr, val)
        object.__setattr__(self, "natural_shift_key", nat_key)


@dataclass(frozen=True)
class SamsaraShiftRecordDTO:
    """Persisted Samsara shift record with batch provenance and optimistic-lock version."""

    driver_identity: CanonicalDriverIdentity
    shift_date: date
    driving_seconds: int
    break_seconds: int
    speeding_seconds: int
    natural_shift_key: str
    on_duty_seconds: int | None = None
    speed_tracked_seconds: int | None = None
    on_duty_start_utc: datetime | None = None
    first_drive_departure_utc: datetime | None = None
    last_drive_return_utc: datetime | None = None
    off_duty_utc: datetime | None = None
    duty_record_incomplete: bool = False
    quality_codes: tuple[ShiftQualityCode, ...] = ()
    samsara_shift_id: str | None = None
    shift_record_id: int | None = None
    source_import_batch_id: int | None = None
    last_updated_batch_id: int | None = None
    version: int = 1
    displayed_speeding_pct: Decimal | None = None
    data_notes_sanitized: str | None = None

    def __post_init__(self) -> None:
        validated = _validate_shift_core_fields(
            driver_identity=self.driver_identity,
            shift_date=self.shift_date,
            driving_seconds=self.driving_seconds,
            break_seconds=self.break_seconds,
            speeding_seconds=self.speeding_seconds,
            on_duty_seconds=self.on_duty_seconds,
            speed_tracked_seconds=self.speed_tracked_seconds,
            on_duty_start_utc=self.on_duty_start_utc,
            first_drive_departure_utc=self.first_drive_departure_utc,
            last_drive_return_utc=self.last_drive_return_utc,
            off_duty_utc=self.off_duty_utc,
            duty_record_incomplete=self.duty_record_incomplete,
            quality_codes=self.quality_codes,
            samsara_shift_id=self.samsara_shift_id,
            displayed_speeding_pct=self.displayed_speeding_pct,
            data_notes_sanitized=self.data_notes_sanitized,
        )
        nat_key = _require_non_empty_str(self.natural_shift_key, "natural_shift_key")
        rec_id = _optional_int(self.shift_record_id, "shift_record_id", min_value=1)
        src_batch = _optional_int(
            self.source_import_batch_id, "source_import_batch_id", min_value=1
        )
        upd_batch = _optional_int(
            self.last_updated_batch_id, "last_updated_batch_id", min_value=1
        )
        ver = _require_int(self.version, "version", min_value=1)

        for attr, val in validated.items():
            object.__setattr__(self, attr, val)
        object.__setattr__(self, "natural_shift_key", nat_key)
        object.__setattr__(self, "shift_record_id", rec_id)
        object.__setattr__(self, "source_import_batch_id", src_batch)
        object.__setattr__(self, "last_updated_batch_id", upd_batch)
        object.__setattr__(self, "version", ver)


# ==============================================================================
# 4. CSV 1 & CSV 3 SUMMARIES
# ==============================================================================


class CsvFileKind(StrEnum):
    """Supported Samsara CSV export types detected strictly by header signature."""

    DRIVER_SUMMARY = "driver_summary"
    SHIFT_RECORDS = "shift_records"
    HUB_SUMMARY = "hub_summary"


class SummaryValidationResult(StrEnum):
    """Reconciliation status for CSV 1 / CSV 3 summary rows."""

    VALIDATED = "validated"
    MISMATCHED = "mismatched"
    UNVALIDATED = "unvalidated"
    SKIPPED = "skipped"


@dataclass(frozen=True)
class SamsaraDriverSummaryDTO:
    """Normalized CSV 1 per-driver summary row with explicit window and reconciliation status."""

    source_identity_key: str
    source_driver_name: str
    driver_status: str
    reporting_window: DateWindow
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
    resolved_identity: CanonicalDriverIdentity | None = None
    validation_result: SummaryValidationResult = SummaryValidationResult.UNVALIDATED
    covered_row_fingerprint: str | None = None
    source_batch_id: int | None = None
    external_samsara_id: str | None = None
    data_notes_sanitized: str | None = None

    def __post_init__(self) -> None:
        src_key = _require_non_empty_str(
            self.source_identity_key, "source_identity_key"
        )
        src_name = _require_non_empty_str(self.source_driver_name, "source_driver_name")
        status = _require_non_empty_str(self.driver_status, "driver_status")
        if not isinstance(self.reporting_window, DateWindow):
            raise TypeError(
                f"reporting_window must be DateWindow, got {type(self.reporting_window).__name__}"
            )
        total_shifts = _require_int(
            self.total_shifts_worked, "total_shifts_worked", min_value=0
        )
        total_drive = _require_int(
            self.total_drive_seconds, "total_drive_seconds", min_value=0
        )
        avg_drive = _optional_int(
            self.avg_drive_seconds, "avg_drive_seconds", min_value=0
        )
        avg_duty = _optional_int(
            self.avg_on_duty_seconds, "avg_on_duty_seconds", min_value=0
        )
        avg_brk = _optional_int(
            self.avg_break_seconds, "avg_break_seconds", min_value=0
        )
        tot_spd = _optional_int(
            self.total_speeding_seconds, "total_speeding_seconds", min_value=0
        )
        pooled_pct = _optional_finite_decimal(
            self.pooled_speeding_pct,
            "pooled_speeding_pct",
            min_value=Decimal(0),
            max_value=Decimal(100),
        )
        precision = _require_int(
            self.pooled_speeding_precision,
            "pooled_speeding_precision",
            min_value=0,
            max_value=6,
        )
        gte_6h = _optional_int(self.shifts_gte_6h, "shifts_gte_6h", min_value=0)
        pct_630 = _optional_finite_decimal(
            self.pct_meeting_6h30_target,
            "pct_meeting_6h30_target",
            min_value=Decimal(0),
            max_value=Decimal(100),
        )
        lt_6h = _optional_int(self.shifts_lt_6h, "shifts_lt_6h", min_value=0)
        lt_4h = _optional_int(self.shifts_lt_4h, "shifts_lt_4h", min_value=0)
        if self.resolved_identity is not None and not isinstance(
            self.resolved_identity, CanonicalDriverIdentity
        ):
            raise TypeError("resolved_identity must be CanonicalDriverIdentity or None")
        val_res = _require_enum(
            self.validation_result, SummaryValidationResult, "validation_result"
        )
        fp = _optional_clean_str(
            self.covered_row_fingerprint, "covered_row_fingerprint"
        )
        batch_id = _optional_int(self.source_batch_id, "source_batch_id", min_value=1)
        ext_id = _optional_clean_str(self.external_samsara_id, "external_samsara_id")
        notes = _optional_clean_str(self.data_notes_sanitized, "data_notes_sanitized")

        object.__setattr__(self, "source_identity_key", src_key)
        object.__setattr__(self, "source_driver_name", src_name)
        object.__setattr__(self, "driver_status", status)
        object.__setattr__(self, "total_shifts_worked", total_shifts)
        object.__setattr__(self, "total_drive_seconds", total_drive)
        object.__setattr__(self, "avg_drive_seconds", avg_drive)
        object.__setattr__(self, "avg_on_duty_seconds", avg_duty)
        object.__setattr__(self, "avg_break_seconds", avg_brk)
        object.__setattr__(self, "total_speeding_seconds", tot_spd)
        object.__setattr__(self, "pooled_speeding_pct", pooled_pct)
        object.__setattr__(self, "pooled_speeding_precision", precision)
        object.__setattr__(self, "shifts_gte_6h", gte_6h)
        object.__setattr__(self, "pct_meeting_6h30_target", pct_630)
        object.__setattr__(self, "shifts_lt_6h", lt_6h)
        object.__setattr__(self, "shifts_lt_4h", lt_4h)
        object.__setattr__(self, "validation_result", val_res)
        object.__setattr__(self, "covered_row_fingerprint", fp)
        object.__setattr__(self, "source_batch_id", batch_id)
        object.__setattr__(self, "external_samsara_id", ext_id)
        object.__setattr__(self, "data_notes_sanitized", notes)


@dataclass(frozen=True)
class SamsaraHubSummaryDTO:
    """Normalized CSV 3 hub summary metric row."""

    metric_name: str
    value_text: str
    unit: str = ""
    basis_note: str = ""
    numeric_value: Decimal | None = None
    duration_seconds: int | None = None
    validation_result: SummaryValidationResult = SummaryValidationResult.UNVALIDATED
    validation_delta: Decimal | None = None
    source_batch_id: int | None = None

    def __post_init__(self) -> None:
        m_name = _require_non_empty_str(self.metric_name, "metric_name")
        v_text = _require_non_empty_str(self.value_text, "value_text")
        if not isinstance(self.unit, str):
            raise TypeError(f"unit must be str, got {type(self.unit).__name__}")
        if not isinstance(self.basis_note, str):
            raise TypeError(
                f"basis_note must be str, got {type(self.basis_note).__name__}"
            )
        num_val = _optional_finite_decimal(self.numeric_value, "numeric_value")
        dur_s = _optional_int(self.duration_seconds, "duration_seconds", min_value=0)
        val_res = _require_enum(
            self.validation_result, SummaryValidationResult, "validation_result"
        )
        delta = _optional_finite_decimal(self.validation_delta, "validation_delta")
        batch_id = _optional_int(self.source_batch_id, "source_batch_id", min_value=1)

        object.__setattr__(self, "metric_name", m_name)
        object.__setattr__(self, "value_text", v_text)
        object.__setattr__(self, "unit", self.unit.strip())
        object.__setattr__(self, "basis_note", self.basis_note.strip())
        object.__setattr__(self, "numeric_value", num_val)
        object.__setattr__(self, "duration_seconds", dur_s)
        object.__setattr__(self, "validation_result", val_res)
        object.__setattr__(self, "validation_delta", delta)
        object.__setattr__(self, "source_batch_id", batch_id)


# ==============================================================================
# 5. THREE-TIER PREVIEW & IDENTITY MATCHING (`D-014h`)
# ==============================================================================


class PreviewSeverity(StrEnum):
    """Three-tier import preview severity: RED blocks, YELLOW requires ack, GREEN_BLUE automatic."""

    RED = "red"
    YELLOW = "yellow"
    GREEN_BLUE = "green_blue"

    @property
    def rank(self) -> int:
        if self is PreviewSeverity.RED:
            return 3
        if self is PreviewSeverity.YELLOW:
            return 2
        return 1


class IdentityResolutionAction(StrEnum):
    """Explicit manager decision for an unmatched or archived Samsara driver."""

    MAP = "map"
    ARCHIVE = "archive"
    SKIP = "skip"


class ShiftDiffOperation(StrEnum):
    """Classification of a shift row during import preview."""

    INSERT = "insert"
    UPDATE = "update"
    UNCHANGED = "unchanged"
    SKIPPED = "skipped"


@dataclass(frozen=True)
class PreviewIssue:
    """Structured preview diagnostic for Red / Yellow / Green-Blue contract."""

    issue_id: str
    severity: PreviewSeverity
    code: str
    filename: str
    reason: str
    physical_row: int | None = None
    field_name: str | None = None
    driver_or_shift_alias: str | None = None
    remedy: str | None = None
    expected_value: str | None = None
    computed_value: str | None = None
    delta_value: str | None = None
    unit: str | None = None
    source: CsvFileKind | None = None

    def __post_init__(self) -> None:
        i_id = _require_non_empty_str(self.issue_id, "issue_id")
        sev = _require_enum(self.severity, PreviewSeverity, "severity")
        code = _require_non_empty_str(self.code, "code")
        fname = _require_non_empty_str(self.filename, "filename")
        reason = _require_non_empty_str(self.reason, "reason")
        phys_row = _optional_int(self.physical_row, "physical_row", min_value=1)
        f_name = _optional_clean_str(self.field_name, "field_name")
        alias = _optional_clean_str(self.driver_or_shift_alias, "driver_or_shift_alias")
        remedy = _optional_clean_str(self.remedy, "remedy")
        exp = _optional_clean_str(self.expected_value, "expected_value")
        comp = _optional_clean_str(self.computed_value, "computed_value")
        delta = _optional_clean_str(self.delta_value, "delta_value")
        unit = _optional_clean_str(self.unit, "unit")
        src = _optional_enum(self.source, CsvFileKind, "source")

        object.__setattr__(self, "issue_id", i_id)
        object.__setattr__(self, "severity", sev)
        object.__setattr__(self, "code", code)
        object.__setattr__(self, "filename", fname)
        object.__setattr__(self, "reason", reason)
        object.__setattr__(self, "physical_row", phys_row)
        object.__setattr__(self, "field_name", f_name)
        object.__setattr__(self, "driver_or_shift_alias", alias)
        object.__setattr__(self, "remedy", remedy)
        object.__setattr__(self, "expected_value", exp)
        object.__setattr__(self, "computed_value", comp)
        object.__setattr__(self, "delta_value", delta)
        object.__setattr__(self, "unit", unit)
        object.__setattr__(self, "source", src)


@dataclass(frozen=True)
class IdentityCandidate:
    """Deterministic identity-matching candidate emitted by the CSV matcher."""

    source_identity_key: str
    source_driver_name: str
    external_samsara_id: str | None = None
    source_driver_status: str | None = None
    shift_count: int = 0
    suggested_identity: CanonicalDriverIdentity | None = None
    candidate_identities: tuple[CanonicalDriverIdentity, ...] = ()
    is_ambiguous: bool = False
    default_action: IdentityResolutionAction | None = None
    reason: str = ""

    def __post_init__(self) -> None:
        src_key = _require_non_empty_str(
            self.source_identity_key, "source_identity_key"
        )
        src_name = _require_non_empty_str(self.source_driver_name, "source_driver_name")
        ext_id = _optional_clean_str(self.external_samsara_id, "external_samsara_id")
        status = _optional_clean_str(self.source_driver_status, "source_driver_status")
        shifts = _require_int(self.shift_count, "shift_count", min_value=0)
        if self.suggested_identity is not None and not isinstance(
            self.suggested_identity, CanonicalDriverIdentity
        ):
            raise TypeError(
                "suggested_identity must be CanonicalDriverIdentity or None"
            )
        cands = _require_typed_tuple(
            self.candidate_identities, CanonicalDriverIdentity, "candidate_identities"
        )
        amb = _require_bool(self.is_ambiguous, "is_ambiguous")
        def_act = _optional_enum(
            self.default_action, IdentityResolutionAction, "default_action"
        )
        if not isinstance(self.reason, str):
            raise TypeError(f"reason must be str, got {type(self.reason).__name__}")

        object.__setattr__(self, "source_identity_key", src_key)
        object.__setattr__(self, "source_driver_name", src_name)
        object.__setattr__(self, "external_samsara_id", ext_id)
        object.__setattr__(self, "source_driver_status", status)
        object.__setattr__(self, "shift_count", shifts)
        object.__setattr__(self, "candidate_identities", cands)
        object.__setattr__(self, "is_ambiguous", amb)
        object.__setattr__(self, "default_action", def_act)
        object.__setattr__(self, "reason", self.reason.strip())


@dataclass(frozen=True)
class IdentityDecision:
    """Explicit manager decision binding a source identity key to Map, Archive, or Skip."""

    source_identity_key: str
    action: IdentityResolutionAction
    target_scheduler_driver_name: str | None = None
    archived_display_label: str | None = None
    archived_driver_id: int | None = None
    external_samsara_id: str | None = None

    def __post_init__(self) -> None:
        src_key = _require_non_empty_str(
            self.source_identity_key, "source_identity_key"
        )
        act = _require_enum(self.action, IdentityResolutionAction, "action")
        target_name = _optional_clean_str(
            self.target_scheduler_driver_name, "target_scheduler_driver_name"
        )
        arch_label = _optional_clean_str(
            self.archived_display_label, "archived_display_label"
        )
        arch_id = _optional_int(
            self.archived_driver_id, "archived_driver_id", min_value=1
        )
        ext_id = _optional_clean_str(self.external_samsara_id, "external_samsara_id")

        if act is IdentityResolutionAction.MAP and target_name is None:
            raise ValueError(
                "target_scheduler_driver_name is required when action is MAP"
            )
        if (
            act is IdentityResolutionAction.ARCHIVE
            and arch_id is None
            and arch_label is None
        ):
            raise ValueError(
                "archived_driver_id or archived_display_label is required when action is ARCHIVE"
            )

        object.__setattr__(self, "source_identity_key", src_key)
        object.__setattr__(self, "action", act)
        object.__setattr__(self, "target_scheduler_driver_name", target_name)
        object.__setattr__(self, "archived_display_label", arch_label)
        object.__setattr__(self, "archived_driver_id", arch_id)
        object.__setattr__(self, "external_samsara_id", ext_id)


@dataclass(frozen=True)
class ShiftDiffRecord:
    """Before/after shift difference shown in import preview and persisted in shift revisions."""

    logical_shift_key: str
    operation: ShiftDiffOperation
    shift_date: date
    driver_identity: CanonicalDriverIdentity | None = None
    before: SamsaraShiftRecordDTO | None = None
    after: SamsaraShiftInput | None = None
    changed_fields: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        key = _require_non_empty_str(self.logical_shift_key, "logical_shift_key")
        op = _require_enum(self.operation, ShiftDiffOperation, "operation")
        s_date = _require_date(self.shift_date, "shift_date")
        if self.driver_identity is not None and not isinstance(
            self.driver_identity, CanonicalDriverIdentity
        ):
            raise TypeError("driver_identity must be CanonicalDriverIdentity or None")
        if self.before is not None and not isinstance(
            self.before, SamsaraShiftRecordDTO
        ):
            raise TypeError("before must be SamsaraShiftRecordDTO or None")
        if self.after is not None and not isinstance(self.after, SamsaraShiftInput):
            raise TypeError("after must be SamsaraShiftInput or None")
        changed = _require_typed_tuple(self.changed_fields, str, "changed_fields")

        if op is ShiftDiffOperation.UPDATE and (
            self.before is None or self.after is None
        ):
            raise ValueError("UPDATE diff requires both before and after records")
        if op is ShiftDiffOperation.INSERT and self.after is None:
            raise ValueError("INSERT diff requires an after record")

        object.__setattr__(self, "logical_shift_key", key)
        object.__setattr__(self, "operation", op)
        object.__setattr__(self, "shift_date", s_date)
        object.__setattr__(self, "changed_fields", changed)


@dataclass(frozen=True)
class DriverValidationStatus:
    """Per-driver summary reconciliation result and CSV 1 speed-bridge eligibility."""

    source_identity_key: str
    driver_label: str
    validation_result: SummaryValidationResult
    resolved_identity: CanonicalDriverIdentity | None = None
    speed_bridge_eligible: bool = False
    reasons: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        src_key = _require_non_empty_str(
            self.source_identity_key, "source_identity_key"
        )
        label = _require_non_empty_str(self.driver_label, "driver_label")
        val_res = _require_enum(
            self.validation_result, SummaryValidationResult, "validation_result"
        )
        if self.resolved_identity is not None and not isinstance(
            self.resolved_identity, CanonicalDriverIdentity
        ):
            raise TypeError("resolved_identity must be CanonicalDriverIdentity or None")
        bridge = _require_bool(self.speed_bridge_eligible, "speed_bridge_eligible")
        if bridge and val_res is not SummaryValidationResult.VALIDATED:
            raise ValueError(
                "speed_bridge_eligible can only be True when validation_result is VALIDATED"
            )
        reasons = _require_typed_tuple(self.reasons, str, "reasons")

        object.__setattr__(self, "source_identity_key", src_key)
        object.__setattr__(self, "driver_label", label)
        object.__setattr__(self, "validation_result", val_res)
        object.__setattr__(self, "speed_bridge_eligible", bridge)
        object.__setattr__(self, "reasons", reasons)


@dataclass(frozen=True)
class RankingImpactEntry:
    """Predicted before/after rank and score movement for one driver during preview."""

    driver_name: str
    shift_type: str
    mode: str
    before_rank: int | None = None
    after_rank: int | None = None
    before_score: float | None = None
    after_score: float | None = None
    before_tier: int | None = None
    after_tier: int | None = None

    def __post_init__(self) -> None:
        d_name = _require_non_empty_str(self.driver_name, "driver_name")
        s_type = _require_non_empty_str(self.shift_type, "shift_type")
        mode = _require_non_empty_str(self.mode, "mode")
        if mode not in ("legacy", "scorecard"):
            raise ValueError(f"mode must be 'legacy' or 'scorecard', got {mode!r}")
        b_rank = _optional_int(self.before_rank, "before_rank", min_value=1)
        a_rank = _optional_int(self.after_rank, "after_rank", min_value=1)
        b_score = _optional_finite_float(
            self.before_score, "before_score", min_value=0.0, max_value=100.0
        )
        a_score = _optional_finite_float(
            self.after_score, "after_score", min_value=0.0, max_value=100.0
        )
        b_tier = _optional_int(
            self.before_tier, "before_tier", min_value=1, max_value=2
        )
        a_tier = _optional_int(self.after_tier, "after_tier", min_value=1, max_value=2)

        object.__setattr__(self, "driver_name", d_name)
        object.__setattr__(self, "shift_type", s_type)
        object.__setattr__(self, "mode", mode)
        object.__setattr__(self, "before_rank", b_rank)
        object.__setattr__(self, "after_rank", a_rank)
        object.__setattr__(self, "before_score", b_score)
        object.__setattr__(self, "after_score", a_score)
        object.__setattr__(self, "before_tier", b_tier)
        object.__setattr__(self, "after_tier", a_tier)


@dataclass(frozen=True)
class ImportPreviewResult:
    """Server-computed, actor-bound three-tier preview result (`D-014h`)."""

    issues: tuple[PreviewIssue, ...]
    red_count: int
    yellow_count: int
    green_blue_count: int
    highest_severity: PreviewSeverity | None
    shift_diffs: tuple[ShiftDiffRecord, ...]
    identity_candidates: tuple[IdentityCandidate, ...]
    ranking_impact: tuple[RankingImpactEntry, ...]
    driver_validations: tuple[DriverValidationStatus, ...]
    hub_summaries: tuple[SamsaraHubSummaryDTO, ...]
    covered_window: DateWindow | None
    preview_fingerprint: str
    source_digest: str
    actor: str
    rule_version: str
    file_kinds_present: tuple[CsvFileKind, ...] = ()

    def __post_init__(self) -> None:
        issues = _require_typed_tuple(self.issues, PreviewIssue, "issues")
        red_c = _require_int(self.red_count, "red_count", min_value=0)
        yellow_c = _require_int(self.yellow_count, "yellow_count", min_value=0)
        gb_c = _require_int(self.green_blue_count, "green_blue_count", min_value=0)
        high_sev = _optional_enum(
            self.highest_severity, PreviewSeverity, "highest_severity"
        )

        actual_red = sum(1 for i in issues if i.severity is PreviewSeverity.RED)
        actual_yellow = sum(1 for i in issues if i.severity is PreviewSeverity.YELLOW)
        actual_gb = sum(1 for i in issues if i.severity is PreviewSeverity.GREEN_BLUE)
        if (red_c, yellow_c, gb_c) != (actual_red, actual_yellow, actual_gb):
            raise ValueError(
                "Issue tier counts must match issues tuple: "
                f"expected ({actual_red}, {actual_yellow}, {actual_gb}), "
                f"got ({red_c}, {yellow_c}, {gb_c})"
            )
        expected_highest: PreviewSeverity | None = None
        if actual_red > 0:
            expected_highest = PreviewSeverity.RED
        elif actual_yellow > 0:
            expected_highest = PreviewSeverity.YELLOW
        elif actual_gb > 0:
            expected_highest = PreviewSeverity.GREEN_BLUE
        if high_sev is not expected_highest:
            raise ValueError(
                f"highest_severity must be {expected_highest!r}, got {high_sev!r}"
            )

        diffs = _require_typed_tuple(self.shift_diffs, ShiftDiffRecord, "shift_diffs")
        cands = _require_typed_tuple(
            self.identity_candidates, IdentityCandidate, "identity_candidates"
        )
        impacts = _require_typed_tuple(
            self.ranking_impact, RankingImpactEntry, "ranking_impact"
        )
        validations = _require_typed_tuple(
            self.driver_validations, DriverValidationStatus, "driver_validations"
        )
        hub_sums = _require_typed_tuple(
            self.hub_summaries, SamsaraHubSummaryDTO, "hub_summaries"
        )
        if self.covered_window is not None and not isinstance(
            self.covered_window, DateWindow
        ):
            raise TypeError("covered_window must be DateWindow or None")
        fp = _require_non_empty_str(self.preview_fingerprint, "preview_fingerprint")
        digest = _require_non_empty_str(self.source_digest, "source_digest")
        actor = _require_non_empty_str(self.actor, "actor")
        rule_v = _require_non_empty_str(self.rule_version, "rule_version")
        f_kinds = _require_typed_tuple(
            self.file_kinds_present, CsvFileKind, "file_kinds_present"
        )

        object.__setattr__(self, "issues", issues)
        object.__setattr__(self, "red_count", red_c)
        object.__setattr__(self, "yellow_count", yellow_c)
        object.__setattr__(self, "green_blue_count", gb_c)
        object.__setattr__(self, "highest_severity", high_sev)
        object.__setattr__(self, "shift_diffs", diffs)
        object.__setattr__(self, "identity_candidates", cands)
        object.__setattr__(self, "ranking_impact", impacts)
        object.__setattr__(self, "driver_validations", validations)
        object.__setattr__(self, "hub_summaries", hub_sums)
        object.__setattr__(self, "preview_fingerprint", fp)
        object.__setattr__(self, "source_digest", digest)
        object.__setattr__(self, "actor", actor)
        object.__setattr__(self, "rule_version", rule_v)
        object.__setattr__(self, "file_kinds_present", f_kinds)

    @property
    def is_blocked(self) -> bool:
        return self.red_count > 0

    @property
    def requires_yellow_ack(self) -> bool:
        return self.red_count == 0 and self.yellow_count > 0

    @property
    def yellow_issue_ids(self) -> tuple[str, ...]:
        return tuple(
            i.issue_id for i in self.issues if i.severity is PreviewSeverity.YELLOW
        )


# ==============================================================================
# 6. EXCEPTIONS, VERIFIED ATTENDANCE & CANCELLATIONS (`D-014e/g`)
# ==============================================================================


class PerformanceExceptionCategory(StrEnum):
    """Canonical 12 categories for manual performance & operational exceptions."""

    TARDINESS = "tardiness"
    ABSENCE = "absence"
    LATE_CANCELLATION = "late_cancellation"
    EARLY_DEPARTURE = "early_departure"
    INCOMPLETE_SHIFT = "incomplete_shift"
    VEHICLE_FAILURE = "vehicle_failure"
    WEATHER_INTERRUPTION = "weather_interruption"
    MANDATORY_MEETING = "mandatory_meeting"
    TRAINING = "training"
    MANAGEMENT_DIRECTED = "management_directed"
    SAFETY_FATIGUE_RETURN = "safety_fatigue_return"
    OTHER = "other"


OPERATIONAL_EXCUSED_DEFAULT_CATEGORIES: frozenset[PerformanceExceptionCategory] = (
    frozenset(
        {
            PerformanceExceptionCategory.VEHICLE_FAILURE,
            PerformanceExceptionCategory.WEATHER_INTERRUPTION,
            PerformanceExceptionCategory.MANDATORY_MEETING,
            PerformanceExceptionCategory.TRAINING,
            PerformanceExceptionCategory.MANAGEMENT_DIRECTED,
            PerformanceExceptionCategory.SAFETY_FATIGUE_RETURN,
        }
    )
)


@dataclass(frozen=True)
class ExceptionExclusionFlags:
    """Five independent per-metric exclusion flags (never infers speeding forgiveness)."""

    exclude_from_attendance: bool = False
    exclude_from_punctuality: bool = False
    exclude_from_drive_time: bool = False
    exclude_from_target_rate: bool = False
    exclude_from_incomplete_rate: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "exclude_from_attendance",
            _require_bool(self.exclude_from_attendance, "exclude_from_attendance"),
        )
        object.__setattr__(
            self,
            "exclude_from_punctuality",
            _require_bool(self.exclude_from_punctuality, "exclude_from_punctuality"),
        )
        object.__setattr__(
            self,
            "exclude_from_drive_time",
            _require_bool(self.exclude_from_drive_time, "exclude_from_drive_time"),
        )
        object.__setattr__(
            self,
            "exclude_from_target_rate",
            _require_bool(self.exclude_from_target_rate, "exclude_from_target_rate"),
        )
        object.__setattr__(
            self,
            "exclude_from_incomplete_rate",
            _require_bool(
                self.exclude_from_incomplete_rate, "exclude_from_incomplete_rate"
            ),
        )

    @classmethod
    def default_for_category(
        cls, category: PerformanceExceptionCategory
    ) -> ExceptionExclusionFlags:
        """Returns safety & fairness defaults for the given exception category (`D-014g`)."""
        cat = _require_enum(category, PerformanceExceptionCategory, "category")
        if cat in OPERATIONAL_EXCUSED_DEFAULT_CATEGORIES:
            return cls(
                exclude_from_attendance=True,
                exclude_from_punctuality=False,
                exclude_from_drive_time=True,
                exclude_from_target_rate=True,
                exclude_from_incomplete_rate=True,
            )
        return cls()

    @classmethod
    def default_is_excused(cls, category: PerformanceExceptionCategory) -> bool:
        """Returns True for the six operational interruption categories."""
        cat = _require_enum(category, PerformanceExceptionCategory, "category")
        return cat in OPERATIONAL_EXCUSED_DEFAULT_CATEGORIES


@dataclass(frozen=True)
class PerformanceExceptionDTO:
    """Manual performance/operational exception with independent exclusion flags."""

    driver_identity: CanonicalDriverIdentity
    shift_date: date
    category: PerformanceExceptionCategory
    is_excused: bool
    exclusion_flags: ExceptionExclusionFlags
    exception_id: int | None = None
    scheduled_vehicle_id: str | None = None
    scheduled_shift_key: str | None = None
    linked_shift_record_id: int | None = None
    linked_logical_shift_key: str | None = None
    occurred_at_utc: datetime | None = None
    duration_minutes: int | None = None
    custom_reason: str | None = None
    notes: str | None = None
    is_active: bool = True
    version: int = 1
    created_by: str = "manager"
    updated_by: str = "manager"
    created_at_utc: datetime | None = None
    updated_at_utc: datetime | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.driver_identity, CanonicalDriverIdentity):
            raise TypeError("driver_identity must be CanonicalDriverIdentity")
        s_date = _require_date(self.shift_date, "shift_date")
        cat = _require_enum(self.category, PerformanceExceptionCategory, "category")
        excused = _require_bool(self.is_excused, "is_excused")
        if not isinstance(self.exclusion_flags, ExceptionExclusionFlags):
            raise TypeError("exclusion_flags must be ExceptionExclusionFlags")
        exc_id = _optional_int(self.exception_id, "exception_id", min_value=1)
        veh = _optional_clean_str(self.scheduled_vehicle_id, "scheduled_vehicle_id")
        s_key = _optional_clean_str(self.scheduled_shift_key, "scheduled_shift_key")
        link_id = _optional_int(
            self.linked_shift_record_id, "linked_shift_record_id", min_value=1
        )
        link_key = _optional_clean_str(
            self.linked_logical_shift_key, "linked_logical_shift_key"
        )
        occ_dt = _optional_utc_datetime(self.occurred_at_utc, "occurred_at_utc")
        dur_min = _optional_int(self.duration_minutes, "duration_minutes", min_value=0)
        c_reason = _optional_clean_str(self.custom_reason, "custom_reason")
        if cat is PerformanceExceptionCategory.OTHER and c_reason is None:
            raise ValueError(
                "custom_reason is required when category is PerformanceExceptionCategory.OTHER"
            )
        notes = _optional_clean_str(self.notes, "notes")
        active = _require_bool(self.is_active, "is_active")
        ver = _require_int(self.version, "version", min_value=1)
        c_by = _require_non_empty_str(self.created_by, "created_by")
        u_by = _require_non_empty_str(self.updated_by, "updated_by")
        c_at = _optional_utc_datetime(self.created_at_utc, "created_at_utc")
        u_at = _optional_utc_datetime(self.updated_at_utc, "updated_at_utc")

        object.__setattr__(self, "shift_date", s_date)
        object.__setattr__(self, "category", cat)
        object.__setattr__(self, "is_excused", excused)
        object.__setattr__(self, "exception_id", exc_id)
        object.__setattr__(self, "scheduled_vehicle_id", veh)
        object.__setattr__(self, "scheduled_shift_key", s_key)
        object.__setattr__(self, "linked_shift_record_id", link_id)
        object.__setattr__(self, "linked_logical_shift_key", link_key)
        object.__setattr__(self, "occurred_at_utc", occ_dt)
        object.__setattr__(self, "duration_minutes", dur_min)
        object.__setattr__(self, "custom_reason", c_reason)
        object.__setattr__(self, "notes", notes)
        object.__setattr__(self, "is_active", active)
        object.__setattr__(self, "version", ver)
        object.__setattr__(self, "created_by", c_by)
        object.__setattr__(self, "updated_by", u_by)
        object.__setattr__(self, "created_at_utc", c_at)
        object.__setattr__(self, "updated_at_utc", u_at)


VALID_EXCEPTION_AUDIT_ACTIONS: frozenset[str] = frozenset(
    {"create", "update", "reclassify", "soft_delete", "restore"}
)


@dataclass(frozen=True)
class PerformanceExceptionAuditDTO:
    """Append-only audit record for a performance exception lifecycle event."""

    exception_id: int
    actor: str
    action: str
    created_at_utc: datetime
    audit_id: int | None = None
    before_payload: Mapping[str, Any] | None = None
    after_payload: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        exc_id = _require_int(self.exception_id, "exception_id", min_value=1)
        actor = _require_non_empty_str(self.actor, "actor")
        action = _require_non_empty_str(self.action, "action")
        if action not in VALID_EXCEPTION_AUDIT_ACTIONS:
            raise ValueError(
                f"action must be one of {sorted(VALID_EXCEPTION_AUDIT_ACTIONS)}, got {action!r}"
            )
        created = _require_utc_datetime(self.created_at_utc, "created_at_utc")
        a_id = _optional_int(self.audit_id, "audit_id", min_value=1)
        before = _optional_mapping(self.before_payload, "before_payload")
        after = _optional_mapping(self.after_payload, "after_payload")

        object.__setattr__(self, "exception_id", exc_id)
        object.__setattr__(self, "actor", actor)
        object.__setattr__(self, "action", action)
        object.__setattr__(self, "created_at_utc", created)
        object.__setattr__(self, "audit_id", a_id)
        object.__setattr__(self, "before_payload", before)
        object.__setattr__(self, "after_payload", after)


VALID_VERIFIED_ATTENDANCE_KINDS: frozenset[str] = frozenset({"callout", "tardiness"})


@dataclass(frozen=True)
class VerifiedAttendanceEventDTO:
    """Verified call-out or tardiness ledger event from authoritative attendance tables."""

    event_kind: str
    driver_identity: CanonicalDriverIdentity
    shift_date: date
    is_excused: bool
    incident_category: str
    record_id: int | None = None
    scheduled_vehicle_id: str | None = None
    scheduled_shift_key: str | None = None
    scheduled_start_utc: datetime | None = None
    actual_arrival_utc: datetime | None = None
    cancelled_at_utc: datetime | None = None
    minutes_late: int | None = None
    notice_minutes: int | None = None
    notes: str | None = None

    def __post_init__(self) -> None:
        kind = _require_non_empty_str(self.event_kind, "event_kind")
        if kind not in VALID_VERIFIED_ATTENDANCE_KINDS:
            raise ValueError(
                f"event_kind must be one of {sorted(VALID_VERIFIED_ATTENDANCE_KINDS)}, got {kind!r}"
            )
        if not isinstance(self.driver_identity, CanonicalDriverIdentity):
            raise TypeError("driver_identity must be CanonicalDriverIdentity")
        s_date = _require_date(self.shift_date, "shift_date")
        excused = _require_bool(self.is_excused, "is_excused")
        cat = _require_non_empty_str(self.incident_category, "incident_category")
        rec_id = _optional_int(self.record_id, "record_id", min_value=1)
        veh = _optional_clean_str(self.scheduled_vehicle_id, "scheduled_vehicle_id")
        s_key = _optional_clean_str(self.scheduled_shift_key, "scheduled_shift_key")
        sched_dt = _optional_utc_datetime(
            self.scheduled_start_utc, "scheduled_start_utc"
        )
        arr_dt = _optional_utc_datetime(self.actual_arrival_utc, "actual_arrival_utc")
        can_dt = _optional_utc_datetime(self.cancelled_at_utc, "cancelled_at_utc")
        min_late = _optional_int(self.minutes_late, "minutes_late", min_value=0)
        notice_min = _optional_int(self.notice_minutes, "notice_minutes", min_value=0)
        notes = _optional_clean_str(self.notes, "notes")

        object.__setattr__(self, "event_kind", kind)
        object.__setattr__(self, "shift_date", s_date)
        object.__setattr__(self, "is_excused", excused)
        object.__setattr__(self, "incident_category", cat)
        object.__setattr__(self, "record_id", rec_id)
        object.__setattr__(self, "scheduled_vehicle_id", veh)
        object.__setattr__(self, "scheduled_shift_key", s_key)
        object.__setattr__(self, "scheduled_start_utc", sched_dt)
        object.__setattr__(self, "actual_arrival_utc", arr_dt)
        object.__setattr__(self, "cancelled_at_utc", can_dt)
        object.__setattr__(self, "minutes_late", min_late)
        object.__setattr__(self, "notice_minutes", notice_min)
        object.__setattr__(self, "notes", notes)


VALID_CANCELLATION_SOURCE_KINDS: frozenset[str] = frozenset(
    {
        "callout",
        "time_off_request",
        "giveaway_request",
        "late_cancellation_exception",
    }
)


@dataclass(frozen=True)
class CancellationEventDTO:
    """Chronological cancellation/request history entry (requests are never counted as absences)."""

    source_kind: str
    driver_identity: CanonicalDriverIdentity
    shift_date: date
    status: str
    is_proven_absence: bool
    is_excused: bool | None = None
    notice_minutes: int | None = None
    cancelled_at_utc: datetime | None = None
    reason_summary: str | None = None
    source_record_id: int | None = None

    def __post_init__(self) -> None:
        kind = _require_non_empty_str(self.source_kind, "source_kind")
        if kind not in VALID_CANCELLATION_SOURCE_KINDS:
            raise ValueError(
                f"source_kind must be one of {sorted(VALID_CANCELLATION_SOURCE_KINDS)}, got {kind!r}"
            )
        if not isinstance(self.driver_identity, CanonicalDriverIdentity):
            raise TypeError("driver_identity must be CanonicalDriverIdentity")
        s_date = _require_date(self.shift_date, "shift_date")
        status = _require_non_empty_str(self.status, "status")
        proven = _require_bool(self.is_proven_absence, "is_proven_absence")
        if kind in ("time_off_request", "giveaway_request") and proven:
            raise ValueError(
                "time_off_request and giveaway_request cannot have is_proven_absence=True"
            )
        excused = (
            None
            if self.is_excused is None
            else _require_bool(self.is_excused, "is_excused")
        )
        notice_min = _optional_int(self.notice_minutes, "notice_minutes", min_value=0)
        can_dt = _optional_utc_datetime(self.cancelled_at_utc, "cancelled_at_utc")
        reason = _optional_clean_str(self.reason_summary, "reason_summary")
        rec_id = _optional_int(self.source_record_id, "source_record_id", min_value=1)

        object.__setattr__(self, "source_kind", kind)
        object.__setattr__(self, "shift_date", s_date)
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "is_proven_absence", proven)
        object.__setattr__(self, "is_excused", excused)
        object.__setattr__(self, "notice_minutes", notice_min)
        object.__setattr__(self, "cancelled_at_utc", can_dt)
        object.__setattr__(self, "reason_summary", reason)
        object.__setattr__(self, "source_record_id", rec_id)


# ==============================================================================
# 7. COACHING & IMMUTABLE SNAPSHOTS (`D-014i`)
# ==============================================================================


class CoachingStatus(StrEnum):
    """Allowed completion statuses for driver 1-on-1 coaching records."""

    OPEN = "Open"
    IN_PROGRESS = "In Progress"
    COMPLETED = "Completed"


@dataclass(frozen=True)
class DriverCoachingRecordDTO:
    """Dated 1-on-1 coaching record with separate employee-facing objectives and confidential notes."""

    driver_identity: CanonicalDriverIdentity
    coaching_date: date
    agreed_objectives: str
    manager_notes: str = ""
    follow_up_date: date | None = None
    status: CoachingStatus = CoachingStatus.OPEN
    coaching_id: int | None = None
    attached_review_snapshot_id: int | None = None
    version: int = 1
    created_by: str = "manager"
    updated_by: str = "manager"
    created_at_utc: datetime | None = None
    updated_at_utc: datetime | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.driver_identity, CanonicalDriverIdentity):
            raise TypeError("driver_identity must be CanonicalDriverIdentity")
        c_date = _require_date(self.coaching_date, "coaching_date")
        objectives = _require_non_empty_str(self.agreed_objectives, "agreed_objectives")
        if not isinstance(self.manager_notes, str):
            raise TypeError(
                f"manager_notes must be str, got {type(self.manager_notes).__name__}"
            )
        f_date = _optional_date(self.follow_up_date, "follow_up_date")
        if f_date is not None and f_date < c_date:
            raise ValueError(
                f"follow_up_date ({f_date.isoformat()}) cannot precede "
                f"coaching_date ({c_date.isoformat()})"
            )
        status = _require_enum(self.status, CoachingStatus, "status")
        c_id = _optional_int(self.coaching_id, "coaching_id", min_value=1)
        rev_id = _optional_int(
            self.attached_review_snapshot_id, "attached_review_snapshot_id", min_value=1
        )
        ver = _require_int(self.version, "version", min_value=1)
        c_by = _require_non_empty_str(self.created_by, "created_by")
        u_by = _require_non_empty_str(self.updated_by, "updated_by")
        c_at = _optional_utc_datetime(self.created_at_utc, "created_at_utc")
        u_at = _optional_utc_datetime(self.updated_at_utc, "updated_at_utc")

        object.__setattr__(self, "coaching_date", c_date)
        object.__setattr__(self, "agreed_objectives", objectives)
        object.__setattr__(self, "manager_notes", self.manager_notes.strip())
        object.__setattr__(self, "follow_up_date", f_date)
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "coaching_id", c_id)
        object.__setattr__(self, "attached_review_snapshot_id", rev_id)
        object.__setattr__(self, "version", ver)
        object.__setattr__(self, "created_by", c_by)
        object.__setattr__(self, "updated_by", u_by)
        object.__setattr__(self, "created_at_utc", c_at)
        object.__setattr__(self, "updated_at_utc", u_at)


@dataclass(frozen=True)
class PerformanceReviewSnapshotDTO:
    """Immutable point-in-time driver scorecard review snapshot (`D-014i`)."""

    driver_identity: CanonicalDriverIdentity
    as_of_utc: datetime
    window: DateWindow
    actor: str
    kpi_payload: Mapping[str, Any]
    eligibility_payload: Mapping[str, Any]
    source_batch_ids: tuple[int, ...] = ()
    snapshot_id: int | None = None
    coaching_record_id: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.driver_identity, CanonicalDriverIdentity):
            raise TypeError("driver_identity must be CanonicalDriverIdentity")
        as_of = _require_utc_datetime(self.as_of_utc, "as_of_utc")
        if not isinstance(self.window, DateWindow):
            raise TypeError("window must be DateWindow")
        actor = _require_non_empty_str(self.actor, "actor")
        kpi = _require_mapping(self.kpi_payload, "kpi_payload")
        elig = _require_mapping(self.eligibility_payload, "eligibility_payload")
        batches = _require_typed_tuple(self.source_batch_ids, int, "source_batch_ids")
        for b_id in batches:
            _require_int(b_id, "source_batch_ids item", min_value=1)
        s_id = _optional_int(self.snapshot_id, "snapshot_id", min_value=1)
        c_id = _optional_int(self.coaching_record_id, "coaching_record_id", min_value=1)

        object.__setattr__(self, "as_of_utc", as_of)
        object.__setattr__(self, "actor", actor)
        object.__setattr__(self, "kpi_payload", kpi)
        object.__setattr__(self, "eligibility_payload", elig)
        object.__setattr__(self, "source_batch_ids", batches)
        object.__setattr__(self, "snapshot_id", s_id)
        object.__setattr__(self, "coaching_record_id", c_id)


@dataclass(frozen=True)
class RankingDriverSnapshotEntryDTO:
    """Immutable per-driver entry inside a persisted `RankingSnapshotDTO`."""

    driver_name: str
    shift_type: str
    tier: int
    in_grace_period: bool
    computed_shift_rank: int
    final_shift_rank: int
    performance_score: float
    attendance_reliability_pct: float
    eff_min_wkly: int
    eff_max_wkly: int
    hard_min_wkly: int
    metric_contributions: tuple[Mapping[str, Any], ...] = ()
    skipped_metrics: tuple[str, ...] = ()
    is_insufficient_data: bool = False

    def __post_init__(self) -> None:
        d_name = _require_non_empty_str(self.driver_name, "driver_name")
        s_type = _require_non_empty_str(self.shift_type, "shift_type")
        tier = _require_int(self.tier, "tier", min_value=1, max_value=2)
        grace = _require_bool(self.in_grace_period, "in_grace_period")
        c_rank = _require_int(
            self.computed_shift_rank, "computed_shift_rank", min_value=1
        )
        f_rank = _require_int(self.final_shift_rank, "final_shift_rank", min_value=1)
        perf = _require_finite_float(
            self.performance_score, "performance_score", min_value=0.0, max_value=100.0
        )
        rel = _require_finite_float(
            self.attendance_reliability_pct,
            "attendance_reliability_pct",
            min_value=0.0,
            max_value=100.0,
        )
        e_min = _require_int(self.eff_min_wkly, "eff_min_wkly", min_value=0)
        e_max = _require_int(self.eff_max_wkly, "eff_max_wkly", min_value=0)
        h_min = _require_int(self.hard_min_wkly, "hard_min_wkly", min_value=0)
        if e_min > e_max:
            raise ValueError(
                f"eff_min_wkly ({e_min}) cannot exceed eff_max_wkly ({e_max})"
            )
        if not isinstance(self.metric_contributions, tuple):
            raise TypeError("metric_contributions must be a tuple of Mapping")
        for idx, item in enumerate(self.metric_contributions):
            _require_mapping(item, f"metric_contributions[{idx}]")
        skipped = _require_typed_tuple(self.skipped_metrics, str, "skipped_metrics")
        insuff = _require_bool(self.is_insufficient_data, "is_insufficient_data")

        object.__setattr__(self, "driver_name", d_name)
        object.__setattr__(self, "shift_type", s_type)
        object.__setattr__(self, "tier", tier)
        object.__setattr__(self, "in_grace_period", grace)
        object.__setattr__(self, "computed_shift_rank", c_rank)
        object.__setattr__(self, "final_shift_rank", f_rank)
        object.__setattr__(self, "performance_score", perf)
        object.__setattr__(self, "attendance_reliability_pct", rel)
        object.__setattr__(self, "eff_min_wkly", e_min)
        object.__setattr__(self, "eff_max_wkly", e_max)
        object.__setattr__(self, "hard_min_wkly", h_min)
        object.__setattr__(self, "skipped_metrics", skipped)
        object.__setattr__(self, "is_insufficient_data", insuff)


@dataclass(frozen=True)
class RankingSnapshotDTO:
    """Immutable fleet ranking snapshot emitted on every committed import or config mutation."""

    event_id: str
    cause: str
    actor: str
    created_at_utc: datetime
    window: DateWindow
    mode: str
    policy_payload: Mapping[str, Any]
    weights_payload: Mapping[str, Any]
    input_summary_payload: Mapping[str, Any]
    driver_entries: tuple[RankingDriverSnapshotEntryDTO, ...]
    snapshot_id: int | None = None
    source_import_batch_id: int | None = None

    def __post_init__(self) -> None:
        ev_id = _require_non_empty_str(self.event_id, "event_id")
        cause = _require_non_empty_str(self.cause, "cause")
        actor = _require_non_empty_str(self.actor, "actor")
        created = _require_utc_datetime(self.created_at_utc, "created_at_utc")
        if not isinstance(self.window, DateWindow):
            raise TypeError("window must be DateWindow")
        mode = _require_non_empty_str(self.mode, "mode")
        if mode not in ("legacy", "scorecard"):
            raise ValueError(f"mode must be 'legacy' or 'scorecard', got {mode!r}")
        pol = _require_mapping(self.policy_payload, "policy_payload")
        wts = _require_mapping(self.weights_payload, "weights_payload")
        inp = _require_mapping(self.input_summary_payload, "input_summary_payload")
        entries = _require_typed_tuple(
            self.driver_entries, RankingDriverSnapshotEntryDTO, "driver_entries"
        )
        s_id = _optional_int(self.snapshot_id, "snapshot_id", min_value=1)
        b_id = _optional_int(
            self.source_import_batch_id, "source_import_batch_id", min_value=1
        )

        object.__setattr__(self, "event_id", ev_id)
        object.__setattr__(self, "cause", cause)
        object.__setattr__(self, "actor", actor)
        object.__setattr__(self, "created_at_utc", created)
        object.__setattr__(self, "mode", mode)
        object.__setattr__(self, "policy_payload", pol)
        object.__setattr__(self, "weights_payload", wts)
        object.__setattr__(self, "input_summary_payload", inp)
        object.__setattr__(self, "driver_entries", entries)
        object.__setattr__(self, "snapshot_id", s_id)
        object.__setattr__(self, "source_import_batch_id", b_id)


# ==============================================================================
# 8. METRICS, COVERAGE & PROJECTIONS (`D-014c/d/e/f`)
# ==============================================================================


class SpeedingProvenance(StrEnum):
    """Three-tier provenance rule for pooled speeding percentage (`D-014d`)."""

    EXACT_SHIFT = "exact_shift"
    VALIDATED_CSV1_BRIDGE = "validated_csv1_bridge"
    UNAVAILABLE = "unavailable"


class MetricSkipReason(StrEnum):
    """Explicit reason why a Stage 2 scorecard metric was excluded for a driver."""

    INSUFFICIENT_SAMPLE = "insufficient_sample"
    UNAVAILABLE = "unavailable"
    ZERO_WEIGHT = "zero_weight"
    INSUFFICIENT_COMPARATIVE_PEERS = "insufficient_comparative_peers"


@dataclass(frozen=True)
class MetricValueWithEligibility:
    """Single metric observation carrying raw, adjusted, credited values and eligibility provenance."""

    metric_key: str
    raw_value: float | None = None
    adjusted_value: float | None = None
    credited_value: float | None = None
    eligible_n: int = 0
    raw_n: int = 0
    is_eligible: bool = False
    provenance: str | None = None
    skipped_reason: MetricSkipReason | None = None
    source_batch_id: int | None = None
    applied_exception_reasons: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        m_key = _require_non_empty_str(self.metric_key, "metric_key")
        raw_v = _optional_finite_float(self.raw_value, "raw_value")
        adj_v = _optional_finite_float(self.adjusted_value, "adjusted_value")
        cred_v = _optional_finite_float(self.credited_value, "credited_value")
        e_n = _require_int(self.eligible_n, "eligible_n", min_value=0)
        r_n = _require_int(self.raw_n, "raw_n", min_value=0)
        elig = _require_bool(self.is_eligible, "is_eligible")
        prov = _optional_clean_str(self.provenance, "provenance")
        skip = _optional_enum(self.skipped_reason, MetricSkipReason, "skipped_reason")
        b_id = _optional_int(self.source_batch_id, "source_batch_id", min_value=1)
        reasons = _require_typed_tuple(
            self.applied_exception_reasons, str, "applied_exception_reasons"
        )

        object.__setattr__(self, "metric_key", m_key)
        object.__setattr__(self, "raw_value", raw_v)
        object.__setattr__(self, "adjusted_value", adj_v)
        object.__setattr__(self, "credited_value", cred_v)
        object.__setattr__(self, "eligible_n", e_n)
        object.__setattr__(self, "raw_n", r_n)
        object.__setattr__(self, "is_eligible", elig)
        object.__setattr__(self, "provenance", prov)
        object.__setattr__(self, "skipped_reason", skip)
        object.__setattr__(self, "source_batch_id", b_id)
        object.__setattr__(self, "applied_exception_reasons", reasons)


@dataclass(frozen=True)
class PeriodDeltaDTO:
    """Period-over-period comparison delta for one metric."""

    metric_key: str
    current_value: float | None = None
    previous_value: float | None = None
    delta_value: float | None = None
    unit: str = ""

    def __post_init__(self) -> None:
        m_key = _require_non_empty_str(self.metric_key, "metric_key")
        cur = _optional_finite_float(self.current_value, "current_value")
        prev = _optional_finite_float(self.previous_value, "previous_value")
        delta = _optional_finite_float(self.delta_value, "delta_value")
        if not isinstance(self.unit, str):
            raise TypeError(f"unit must be str, got {type(self.unit).__name__}")
        object.__setattr__(self, "metric_key", m_key)
        object.__setattr__(self, "current_value", cur)
        object.__setattr__(self, "previous_value", prev)
        object.__setattr__(self, "delta_value", delta)
        object.__setattr__(self, "unit", self.unit.strip())


@dataclass(frozen=True)
class DataCoverageDTO:
    """Data freshness and completeness metadata for a window."""

    window: DateWindow
    latest_shift_date: date | None = None
    days_with_data: int = 0
    total_shifts: int = 0
    complete_duty_shifts: int = 0
    incomplete_duty_shifts: int = 0
    speed_tracked_shifts: int = 0
    is_stale: bool = False
    is_incomplete: bool = False
    warning_messages: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.window, DateWindow):
            raise TypeError("window must be DateWindow")
        latest = _optional_date(self.latest_shift_date, "latest_shift_date")
        days = _require_int(self.days_with_data, "days_with_data", min_value=0)
        tot = _require_int(self.total_shifts, "total_shifts", min_value=0)
        comp = _require_int(
            self.complete_duty_shifts, "complete_duty_shifts", min_value=0
        )
        inc = _require_int(
            self.incomplete_duty_shifts, "incomplete_duty_shifts", min_value=0
        )
        spd = _require_int(
            self.speed_tracked_shifts, "speed_tracked_shifts", min_value=0
        )
        if comp + inc > tot:
            raise ValueError(
                f"complete_duty_shifts ({comp}) + incomplete_duty_shifts ({inc}) "
                f"cannot exceed total_shifts ({tot})"
            )
        if spd > tot:
            raise ValueError(
                f"speed_tracked_shifts ({spd}) cannot exceed total_shifts ({tot})"
            )
        stale = _require_bool(self.is_stale, "is_stale")
        incomp_flag = _require_bool(self.is_incomplete, "is_incomplete")
        warns = _require_typed_tuple(self.warning_messages, str, "warning_messages")

        object.__setattr__(self, "latest_shift_date", latest)
        object.__setattr__(self, "days_with_data", days)
        object.__setattr__(self, "total_shifts", tot)
        object.__setattr__(self, "complete_duty_shifts", comp)
        object.__setattr__(self, "incomplete_duty_shifts", inc)
        object.__setattr__(self, "speed_tracked_shifts", spd)
        object.__setattr__(self, "is_stale", stale)
        object.__setattr__(self, "is_incomplete", incomp_flag)
        object.__setattr__(self, "warning_messages", warns)


@dataclass(frozen=True)
class DepartureDelaySummaryDTO:
    """First-drive-segment departure delay summary (productivity indicator only, never ranks)."""

    qualifying_n: int = 0
    excluded_secondary_or_outlier_n: int = 0
    avg_delay_minutes: float | None = None
    total_delay_seconds: int = 0

    def __post_init__(self) -> None:
        q_n = _require_int(self.qualifying_n, "qualifying_n", min_value=0)
        ex_n = _require_int(
            self.excluded_secondary_or_outlier_n,
            "excluded_secondary_or_outlier_n",
            min_value=0,
        )
        avg_m = _optional_finite_float(self.avg_delay_minutes, "avg_delay_minutes")
        tot_s = _require_int(self.total_delay_seconds, "total_delay_seconds")

        object.__setattr__(self, "qualifying_n", q_n)
        object.__setattr__(self, "excluded_secondary_or_outlier_n", ex_n)
        object.__setattr__(self, "avg_delay_minutes", avg_m)
        object.__setattr__(self, "total_delay_seconds", tot_s)


@dataclass(frozen=True)
class DriverProductivitySummaryDTO:
    """Raw, adjusted, and target-capped productivity metrics for one driver."""

    total_shifts: int
    raw_total_driving_seconds: int
    raw_avg_driving_seconds: float | None
    adjusted_eligible_drive_n: int
    adjusted_total_driving_seconds: int
    adjusted_avg_driving_seconds: float | None
    credited_avg_driving_seconds: float | None
    credited_drive_score_pct: float | None
    duty_eligible_n: int
    duty_incomplete_n: int
    total_on_duty_seconds: int
    avg_on_duty_seconds: float | None
    break_n: int
    total_break_seconds: int
    avg_break_seconds: float | None
    shifts_gte_6h: int = 0
    shifts_gte_target: int = 0
    shifts_gte_6h30_fixed: int = 0
    shifts_gte_7h: int = 0
    shifts_lt_6h: int = 0
    shifts_lt_4h: int = 0
    shifts_lt_short_threshold: int = 0
    driving_target_minutes: int = 390
    short_shift_threshold_minutes: int = 360
    raw_target_attainment_pct: float | None = None
    adjusted_target_attainment_pct: float | None = None
    adjusted_target_eligible_n: int = 0
    raw_short_shift_rate_pct: float | None = None
    adjusted_short_shift_rate_pct: float | None = None
    adjusted_short_eligible_n: int = 0
    departure_delay: DepartureDelaySummaryDTO = field(
        default_factory=DepartureDelaySummaryDTO
    )
    applied_exception_reasons: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        tot_s = _require_int(self.total_shifts, "total_shifts", min_value=0)
        raw_tot_d = _require_int(
            self.raw_total_driving_seconds, "raw_total_driving_seconds", min_value=0
        )
        raw_avg_d = _optional_finite_float(
            self.raw_avg_driving_seconds, "raw_avg_driving_seconds", min_value=0.0
        )
        adj_n = _require_int(
            self.adjusted_eligible_drive_n, "adjusted_eligible_drive_n", min_value=0
        )
        adj_tot_d = _require_int(
            self.adjusted_total_driving_seconds,
            "adjusted_total_driving_seconds",
            min_value=0,
        )
        adj_avg_d = _optional_finite_float(
            self.adjusted_avg_driving_seconds,
            "adjusted_avg_driving_seconds",
            min_value=0.0,
        )
        cred_avg_d = _optional_finite_float(
            self.credited_avg_driving_seconds,
            "credited_avg_driving_seconds",
            min_value=0.0,
        )
        cred_pct = _optional_finite_float(
            self.credited_drive_score_pct,
            "credited_drive_score_pct",
            min_value=0.0,
            max_value=100.0,
        )
        duty_n = _require_int(self.duty_eligible_n, "duty_eligible_n", min_value=0)
        duty_inc = _require_int(
            self.duty_incomplete_n, "duty_incomplete_n", min_value=0
        )
        tot_duty = _require_int(
            self.total_on_duty_seconds, "total_on_duty_seconds", min_value=0
        )
        avg_duty = _optional_finite_float(
            self.avg_on_duty_seconds, "avg_on_duty_seconds", min_value=0.0
        )
        brk_n = _require_int(self.break_n, "break_n", min_value=0)
        tot_brk = _require_int(
            self.total_break_seconds, "total_break_seconds", min_value=0
        )
        avg_brk = _optional_finite_float(
            self.avg_break_seconds, "avg_break_seconds", min_value=0.0
        )

        for count_attr in (
            "shifts_gte_6h",
            "shifts_gte_target",
            "shifts_gte_6h30_fixed",
            "shifts_gte_7h",
            "shifts_lt_6h",
            "shifts_lt_4h",
            "shifts_lt_short_threshold",
            "adjusted_target_eligible_n",
            "adjusted_short_eligible_n",
        ):
            object.__setattr__(
                self,
                count_attr,
                _require_int(getattr(self, count_attr), count_attr, min_value=0),
            )

        t_min = _require_int(
            self.driving_target_minutes, "driving_target_minutes", min_value=1
        )
        s_min = _require_int(
            self.short_shift_threshold_minutes,
            "short_shift_threshold_minutes",
            min_value=1,
        )

        for pct_attr in (
            "raw_target_attainment_pct",
            "adjusted_target_attainment_pct",
            "raw_short_shift_rate_pct",
            "adjusted_short_shift_rate_pct",
        ):
            object.__setattr__(
                self,
                pct_attr,
                _optional_finite_float(
                    getattr(self, pct_attr), pct_attr, min_value=0.0, max_value=100.0
                ),
            )

        if not isinstance(self.departure_delay, DepartureDelaySummaryDTO):
            raise TypeError("departure_delay must be DepartureDelaySummaryDTO")
        reasons = _require_typed_tuple(
            self.applied_exception_reasons, str, "applied_exception_reasons"
        )

        object.__setattr__(self, "total_shifts", tot_s)
        object.__setattr__(self, "raw_total_driving_seconds", raw_tot_d)
        object.__setattr__(self, "raw_avg_driving_seconds", raw_avg_d)
        object.__setattr__(self, "adjusted_eligible_drive_n", adj_n)
        object.__setattr__(self, "adjusted_total_driving_seconds", adj_tot_d)
        object.__setattr__(self, "adjusted_avg_driving_seconds", adj_avg_d)
        object.__setattr__(self, "credited_avg_driving_seconds", cred_avg_d)
        object.__setattr__(self, "credited_drive_score_pct", cred_pct)
        object.__setattr__(self, "duty_eligible_n", duty_n)
        object.__setattr__(self, "duty_incomplete_n", duty_inc)
        object.__setattr__(self, "total_on_duty_seconds", tot_duty)
        object.__setattr__(self, "avg_on_duty_seconds", avg_duty)
        object.__setattr__(self, "break_n", brk_n)
        object.__setattr__(self, "total_break_seconds", tot_brk)
        object.__setattr__(self, "avg_break_seconds", avg_brk)
        object.__setattr__(self, "driving_target_minutes", t_min)
        object.__setattr__(self, "short_shift_threshold_minutes", s_min)
        object.__setattr__(self, "applied_exception_reasons", reasons)


@dataclass(frozen=True)
class DriverAttendanceSummaryDTO:
    """Attendance, punctuality, and tardiness duration metrics for one driver."""

    total_scheduled_shifts: int = 0
    effective_scheduled_shifts: int = 0
    unexcused_absences: int = 0
    excused_absences: int = 0
    unexcused_tardies: int = 0
    excused_tardies: int = 0
    verified_worked_opportunities: int = 0
    on_time_pct: float | None = None
    attendance_reliability_pct: float | None = None
    total_minutes_late: int = 0
    known_tardy_minutes_n: int = 0
    avg_minutes_late: float | None = None
    cancellation_count: int = 0
    applied_exception_reasons: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for attr in (
            "total_scheduled_shifts",
            "effective_scheduled_shifts",
            "unexcused_absences",
            "excused_absences",
            "unexcused_tardies",
            "excused_tardies",
            "verified_worked_opportunities",
            "total_minutes_late",
            "known_tardy_minutes_n",
            "cancellation_count",
        ):
            object.__setattr__(
                self, attr, _require_int(getattr(self, attr), attr, min_value=0)
            )
        ot = _optional_finite_float(
            self.on_time_pct, "on_time_pct", min_value=0.0, max_value=100.0
        )
        rel = _optional_finite_float(
            self.attendance_reliability_pct,
            "attendance_reliability_pct",
            min_value=0.0,
            max_value=100.0,
        )
        avg_late = _optional_finite_float(
            self.avg_minutes_late, "avg_minutes_late", min_value=0.0
        )
        reasons = _require_typed_tuple(
            self.applied_exception_reasons, str, "applied_exception_reasons"
        )
        object.__setattr__(self, "on_time_pct", ot)
        object.__setattr__(self, "attendance_reliability_pct", rel)
        object.__setattr__(self, "avg_minutes_late", avg_late)
        object.__setattr__(self, "applied_exception_reasons", reasons)


@dataclass(frozen=True)
class DriverSafetySummaryDTO:
    """Pooled speeding safety summary with explicit three-tier provenance (`D-014d`)."""

    total_speeding_seconds: int = 0
    total_speed_tracked_seconds: int | None = None
    pooled_speeding_pct: float | None = None
    provenance: SpeedingProvenance = SpeedingProvenance.UNAVAILABLE
    eligible_n: int = 0
    source_batch_id: int | None = None
    bridge_precision: int | None = None
    approx_vs_total_drive_pct: float | None = None

    def __post_init__(self) -> None:
        spd_s = _require_int(
            self.total_speeding_seconds, "total_speeding_seconds", min_value=0
        )
        trk_s = _optional_int(
            self.total_speed_tracked_seconds,
            "total_speed_tracked_seconds",
            min_value=0,
        )
        pct = _optional_finite_float(
            self.pooled_speeding_pct,
            "pooled_speeding_pct",
            min_value=0.0,
            max_value=100.0,
        )
        prov = _require_enum(self.provenance, SpeedingProvenance, "provenance")
        e_n = _require_int(self.eligible_n, "eligible_n", min_value=0)
        b_id = _optional_int(self.source_batch_id, "source_batch_id", min_value=1)
        prec = _optional_int(
            self.bridge_precision, "bridge_precision", min_value=0, max_value=6
        )
        approx = _optional_finite_float(
            self.approx_vs_total_drive_pct,
            "approx_vs_total_drive_pct",
            min_value=0.0,
            max_value=100.0,
        )

        if prov is SpeedingProvenance.UNAVAILABLE and pct is not None:
            raise ValueError(
                "pooled_speeding_pct must be None when provenance is UNAVAILABLE"
            )
        if prov is SpeedingProvenance.EXACT_SHIFT and (
            trk_s is None or trk_s <= 0 or pct is None
        ):
            raise ValueError(
                "EXACT_SHIFT provenance requires positive total_speed_tracked_seconds and pooled_speeding_pct"
            )
        if prov is SpeedingProvenance.VALIDATED_CSV1_BRIDGE and pct is None:
            raise ValueError(
                "VALIDATED_CSV1_BRIDGE provenance requires pooled_speeding_pct"
            )

        object.__setattr__(self, "total_speeding_seconds", spd_s)
        object.__setattr__(self, "total_speed_tracked_seconds", trk_s)
        object.__setattr__(self, "pooled_speeding_pct", pct)
        object.__setattr__(self, "provenance", prov)
        object.__setattr__(self, "eligible_n", e_n)
        object.__setattr__(self, "source_batch_id", b_id)
        object.__setattr__(self, "bridge_precision", prec)
        object.__setattr__(self, "approx_vs_total_drive_pct", approx)


@dataclass(frozen=True)
class DriverScorecardProjection:
    """Complete Manager-only scorecard projection for a single driver over a date window."""

    driver_identity: CanonicalDriverIdentity
    shift_type: str | None
    is_active_roster: bool
    window: DateWindow
    productivity: DriverProductivitySummaryDTO
    attendance: DriverAttendanceSummaryDTO
    safety: DriverSafetySummaryDTO
    coverage: DataCoverageDTO
    metrics: tuple[MetricValueWithEligibility, ...] = ()
    period_deltas: tuple[PeriodDeltaDTO, ...] = ()
    shifts: tuple[SamsaraShiftRecordDTO, ...] = ()
    exceptions: tuple[PerformanceExceptionDTO, ...] = ()
    cancellations: tuple[CancellationEventDTO, ...] = ()
    coaching_records: tuple[DriverCoachingRecordDTO, ...] = ()
    review_snapshots: tuple[PerformanceReviewSnapshotDTO, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.driver_identity, CanonicalDriverIdentity):
            raise TypeError("driver_identity must be CanonicalDriverIdentity")
        s_type = _optional_clean_str(self.shift_type, "shift_type")
        active = _require_bool(self.is_active_roster, "is_active_roster")
        if not isinstance(self.window, DateWindow):
            raise TypeError("window must be DateWindow")
        if not isinstance(self.productivity, DriverProductivitySummaryDTO):
            raise TypeError("productivity must be DriverProductivitySummaryDTO")
        if not isinstance(self.attendance, DriverAttendanceSummaryDTO):
            raise TypeError("attendance must be DriverAttendanceSummaryDTO")
        if not isinstance(self.safety, DriverSafetySummaryDTO):
            raise TypeError("safety must be DriverSafetySummaryDTO")
        if not isinstance(self.coverage, DataCoverageDTO):
            raise TypeError("coverage must be DataCoverageDTO")

        object.__setattr__(self, "shift_type", s_type)
        object.__setattr__(self, "is_active_roster", active)
        object.__setattr__(
            self,
            "metrics",
            _require_typed_tuple(self.metrics, MetricValueWithEligibility, "metrics"),
        )
        object.__setattr__(
            self,
            "period_deltas",
            _require_typed_tuple(self.period_deltas, PeriodDeltaDTO, "period_deltas"),
        )
        object.__setattr__(
            self,
            "shifts",
            _require_typed_tuple(self.shifts, SamsaraShiftRecordDTO, "shifts"),
        )
        object.__setattr__(
            self,
            "exceptions",
            _require_typed_tuple(
                self.exceptions, PerformanceExceptionDTO, "exceptions"
            ),
        )
        object.__setattr__(
            self,
            "cancellations",
            _require_typed_tuple(
                self.cancellations, CancellationEventDTO, "cancellations"
            ),
        )
        object.__setattr__(
            self,
            "coaching_records",
            _require_typed_tuple(
                self.coaching_records, DriverCoachingRecordDTO, "coaching_records"
            ),
        )
        object.__setattr__(
            self,
            "review_snapshots",
            _require_typed_tuple(
                self.review_snapshots, PerformanceReviewSnapshotDTO, "review_snapshots"
            ),
        )


@dataclass(frozen=True)
class HubOverviewRowDTO:
    """Single driver comparison row in the Manager Hub Overview table."""

    driver_identity: CanonicalDriverIdentity
    shift_type: str | None
    is_active_roster: bool
    total_shifts: int
    raw_avg_driving_seconds: float | None
    adjusted_avg_driving_seconds: float | None
    credited_drive_score_pct: float | None
    avg_on_duty_seconds: float | None
    duty_eligible_n: int
    avg_break_seconds: float | None
    pooled_speeding_pct: float | None
    speeding_provenance: SpeedingProvenance
    on_time_pct: float | None
    attendance_reliability_pct: float | None
    target_attainment_pct: float | None
    short_shift_count: int = 0
    exception_count: int = 0
    period_deltas: tuple[PeriodDeltaDTO, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.driver_identity, CanonicalDriverIdentity):
            raise TypeError("driver_identity must be CanonicalDriverIdentity")
        object.__setattr__(
            self, "shift_type", _optional_clean_str(self.shift_type, "shift_type")
        )
        object.__setattr__(
            self,
            "is_active_roster",
            _require_bool(self.is_active_roster, "is_active_roster"),
        )
        object.__setattr__(
            self,
            "total_shifts",
            _require_int(self.total_shifts, "total_shifts", min_value=0),
        )
        object.__setattr__(
            self,
            "raw_avg_driving_seconds",
            _optional_finite_float(
                self.raw_avg_driving_seconds, "raw_avg_driving_seconds", min_value=0.0
            ),
        )
        object.__setattr__(
            self,
            "adjusted_avg_driving_seconds",
            _optional_finite_float(
                self.adjusted_avg_driving_seconds,
                "adjusted_avg_driving_seconds",
                min_value=0.0,
            ),
        )
        object.__setattr__(
            self,
            "credited_drive_score_pct",
            _optional_finite_float(
                self.credited_drive_score_pct,
                "credited_drive_score_pct",
                min_value=0.0,
                max_value=100.0,
            ),
        )
        object.__setattr__(
            self,
            "avg_on_duty_seconds",
            _optional_finite_float(
                self.avg_on_duty_seconds, "avg_on_duty_seconds", min_value=0.0
            ),
        )
        object.__setattr__(
            self,
            "duty_eligible_n",
            _require_int(self.duty_eligible_n, "duty_eligible_n", min_value=0),
        )
        object.__setattr__(
            self,
            "avg_break_seconds",
            _optional_finite_float(
                self.avg_break_seconds, "avg_break_seconds", min_value=0.0
            ),
        )
        object.__setattr__(
            self,
            "pooled_speeding_pct",
            _optional_finite_float(
                self.pooled_speeding_pct,
                "pooled_speeding_pct",
                min_value=0.0,
                max_value=100.0,
            ),
        )
        object.__setattr__(
            self,
            "speeding_provenance",
            _require_enum(
                self.speeding_provenance, SpeedingProvenance, "speeding_provenance"
            ),
        )
        object.__setattr__(
            self,
            "on_time_pct",
            _optional_finite_float(
                self.on_time_pct, "on_time_pct", min_value=0.0, max_value=100.0
            ),
        )
        object.__setattr__(
            self,
            "attendance_reliability_pct",
            _optional_finite_float(
                self.attendance_reliability_pct,
                "attendance_reliability_pct",
                min_value=0.0,
                max_value=100.0,
            ),
        )
        object.__setattr__(
            self,
            "target_attainment_pct",
            _optional_finite_float(
                self.target_attainment_pct,
                "target_attainment_pct",
                min_value=0.0,
                max_value=100.0,
            ),
        )
        object.__setattr__(
            self,
            "short_shift_count",
            _require_int(self.short_shift_count, "short_shift_count", min_value=0),
        )
        object.__setattr__(
            self,
            "exception_count",
            _require_int(self.exception_count, "exception_count", min_value=0),
        )
        object.__setattr__(
            self,
            "period_deltas",
            _require_typed_tuple(self.period_deltas, PeriodDeltaDTO, "period_deltas"),
        )


@dataclass(frozen=True)
class HubOverviewProjection:
    """Fleet-wide Manager Hub Overview totals, averages, coverage, and per-driver rows."""

    window: DateWindow
    rows: tuple[HubOverviewRowDTO, ...]
    coverage: DataCoverageDTO
    total_active_drivers_with_activity: int
    total_archived_drivers_with_activity: int
    total_shifts: int
    hub_total_driving_seconds: int
    hub_avg_driving_seconds: float | None
    hub_duty_eligible_n: int
    hub_avg_on_duty_seconds: float | None
    hub_avg_break_seconds: float | None
    hub_total_speeding_seconds: int
    hub_total_speed_tracked_seconds: int | None
    hub_pooled_speeding_pct: float | None
    hub_speeding_provenance: SpeedingProvenance
    hub_shifts_gte_6h: int = 0
    hub_shifts_gte_target: int = 0
    hub_shifts_gte_6h30_fixed: int = 0
    hub_shifts_gte_7h: int = 0
    hub_shifts_lt_6h: int = 0
    hub_shifts_lt_4h: int = 0
    period_deltas: tuple[PeriodDeltaDTO, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.window, DateWindow):
            raise TypeError("window must be DateWindow")
        object.__setattr__(
            self, "rows", _require_typed_tuple(self.rows, HubOverviewRowDTO, "rows")
        )
        if not isinstance(self.coverage, DataCoverageDTO):
            raise TypeError("coverage must be DataCoverageDTO")
        for attr in (
            "total_active_drivers_with_activity",
            "total_archived_drivers_with_activity",
            "total_shifts",
            "hub_total_driving_seconds",
            "hub_duty_eligible_n",
            "hub_total_speeding_seconds",
            "hub_shifts_gte_6h",
            "hub_shifts_gte_target",
            "hub_shifts_gte_6h30_fixed",
            "hub_shifts_gte_7h",
            "hub_shifts_lt_6h",
            "hub_shifts_lt_4h",
        ):
            object.__setattr__(
                self, attr, _require_int(getattr(self, attr), attr, min_value=0)
            )
        object.__setattr__(
            self,
            "hub_avg_driving_seconds",
            _optional_finite_float(
                self.hub_avg_driving_seconds, "hub_avg_driving_seconds", min_value=0.0
            ),
        )
        object.__setattr__(
            self,
            "hub_avg_on_duty_seconds",
            _optional_finite_float(
                self.hub_avg_on_duty_seconds, "hub_avg_on_duty_seconds", min_value=0.0
            ),
        )
        object.__setattr__(
            self,
            "hub_avg_break_seconds",
            _optional_finite_float(
                self.hub_avg_break_seconds, "hub_avg_break_seconds", min_value=0.0
            ),
        )
        object.__setattr__(
            self,
            "hub_total_speed_tracked_seconds",
            _optional_int(
                self.hub_total_speed_tracked_seconds,
                "hub_total_speed_tracked_seconds",
                min_value=0,
            ),
        )
        object.__setattr__(
            self,
            "hub_pooled_speeding_pct",
            _optional_finite_float(
                self.hub_pooled_speeding_pct,
                "hub_pooled_speeding_pct",
                min_value=0.0,
                max_value=100.0,
            ),
        )
        object.__setattr__(
            self,
            "hub_speeding_provenance",
            _require_enum(
                self.hub_speeding_provenance,
                SpeedingProvenance,
                "hub_speeding_provenance",
            ),
        )
        object.__setattr__(
            self,
            "period_deltas",
            _require_typed_tuple(self.period_deltas, PeriodDeltaDTO, "period_deltas"),
        )


@dataclass(frozen=True)
class ScorecardMetricInputsDTO:
    """Pure Stage 2 scorecard metric inputs handed from `performance_engine` to `ranking_engine`."""

    driver_name: str
    credited_drive_score: MetricValueWithEligibility
    on_time_pct: MetricValueWithEligibility
    pooled_speeding_pct: MetricValueWithEligibility
    target_attainment_pct: MetricValueWithEligibility
    short_shift_rate_pct: MetricValueWithEligibility

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "driver_name", _require_non_empty_str(self.driver_name, "driver_name")
        )
        for attr in (
            "credited_drive_score",
            "on_time_pct",
            "pooled_speeding_pct",
            "target_attainment_pct",
            "short_shift_rate_pct",
        ):
            val = getattr(self, attr)
            if not isinstance(val, MetricValueWithEligibility):
                raise TypeError(f"{attr} must be MetricValueWithEligibility")


# ==============================================================================
# 9. EMPLOYEE-FACING PRINTABLE 1-ON-1 SCORECARD ALLOWLIST (`D-014i`)
# ==============================================================================


@dataclass(frozen=True)
class EmployeePrintAttendanceDTO:
    """Redacted attendance & punctuality summary for one employee's 1-on-1 printout."""

    scheduled_shifts: int
    unexcused_absences: int
    excused_absences: int
    unexcused_tardies: int
    excused_tardies: int
    on_time_pct: float | None = None
    total_minutes_late: int = 0
    avg_minutes_late: float | None = None

    def __post_init__(self) -> None:
        for attr in (
            "scheduled_shifts",
            "unexcused_absences",
            "excused_absences",
            "unexcused_tardies",
            "excused_tardies",
            "total_minutes_late",
        ):
            object.__setattr__(
                self, attr, _require_int(getattr(self, attr), attr, min_value=0)
            )
        object.__setattr__(
            self,
            "on_time_pct",
            _optional_finite_float(
                self.on_time_pct, "on_time_pct", min_value=0.0, max_value=100.0
            ),
        )
        object.__setattr__(
            self,
            "avg_minutes_late",
            _optional_finite_float(
                self.avg_minutes_late, "avg_minutes_late", min_value=0.0
            ),
        )


@dataclass(frozen=True)
class EmployeePrintProductivityDTO:
    """Redacted raw & adjusted productivity summary for one employee's 1-on-1 printout."""

    total_shifts: int
    raw_avg_driving_seconds: float | None
    adjusted_avg_driving_seconds: float | None
    avg_on_duty_seconds: float | None
    duty_eligible_n: int
    avg_break_seconds: float | None
    shifts_gte_target: int
    driving_target_minutes: int
    shifts_lt_6h: int
    avg_departure_delay_minutes: float | None = None
    departure_delay_n: int = 0

    def __post_init__(self) -> None:
        for attr in (
            "total_shifts",
            "duty_eligible_n",
            "shifts_gte_target",
            "shifts_lt_6h",
            "departure_delay_n",
        ):
            object.__setattr__(
                self, attr, _require_int(getattr(self, attr), attr, min_value=0)
            )
        object.__setattr__(
            self,
            "driving_target_minutes",
            _require_int(
                self.driving_target_minutes, "driving_target_minutes", min_value=1
            ),
        )
        for attr in (
            "raw_avg_driving_seconds",
            "adjusted_avg_driving_seconds",
            "avg_on_duty_seconds",
            "avg_break_seconds",
        ):
            object.__setattr__(
                self,
                attr,
                _optional_finite_float(getattr(self, attr), attr, min_value=0.0),
            )
        object.__setattr__(
            self,
            "avg_departure_delay_minutes",
            _optional_finite_float(
                self.avg_departure_delay_minutes, "avg_departure_delay_minutes"
            ),
        )


@dataclass(frozen=True)
class EmployeePrintSafetyDTO:
    """Redacted safety & speeding summary with provenance badge text."""

    total_speeding_seconds: int
    pooled_speeding_pct: float | None
    provenance_label: str

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "total_speeding_seconds",
            _require_int(
                self.total_speeding_seconds, "total_speeding_seconds", min_value=0
            ),
        )
        object.__setattr__(
            self,
            "pooled_speeding_pct",
            _optional_finite_float(
                self.pooled_speeding_pct,
                "pooled_speeding_pct",
                min_value=0.0,
                max_value=100.0,
            ),
        )
        object.__setattr__(
            self,
            "provenance_label",
            _require_non_empty_str(self.provenance_label, "provenance_label"),
        )


@dataclass(frozen=True)
class EmployeePrintShiftFactDTO:
    """Single chronological shift fact row on the employee printout (no addresses/internal IDs)."""

    shift_date: date
    driving_seconds: int
    on_duty_seconds: int | None
    break_seconds: int
    speeding_seconds: int
    duty_record_incomplete: bool = False
    status_label: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "shift_date", _require_date(self.shift_date, "shift_date")
        )
        object.__setattr__(
            self,
            "driving_seconds",
            _require_int(self.driving_seconds, "driving_seconds", min_value=0),
        )
        object.__setattr__(
            self,
            "on_duty_seconds",
            _optional_int(self.on_duty_seconds, "on_duty_seconds", min_value=0),
        )
        object.__setattr__(
            self,
            "break_seconds",
            _require_int(self.break_seconds, "break_seconds", min_value=0),
        )
        object.__setattr__(
            self,
            "speeding_seconds",
            _require_int(self.speeding_seconds, "speeding_seconds", min_value=0),
        )
        object.__setattr__(
            self,
            "duty_record_incomplete",
            _require_bool(self.duty_record_incomplete, "duty_record_incomplete"),
        )
        if not isinstance(self.status_label, str):
            raise TypeError("status_label must be str")
        object.__setattr__(self, "status_label", self.status_label.strip())


@dataclass(frozen=True)
class EmployeePrintObjectiveDTO:
    """Employee-facing agreed objective & follow-up date (strictly excludes `manager_notes`)."""

    coaching_date: date
    agreed_objectives: str
    status: CoachingStatus
    follow_up_date: date | None = None

    def __post_init__(self) -> None:
        c_date = _require_date(self.coaching_date, "coaching_date")
        f_date = _optional_date(self.follow_up_date, "follow_up_date")
        if f_date is not None and f_date < c_date:
            raise ValueError("follow_up_date cannot precede coaching_date")
        object.__setattr__(self, "coaching_date", c_date)
        object.__setattr__(
            self,
            "agreed_objectives",
            _require_non_empty_str(self.agreed_objectives, "agreed_objectives"),
        )
        object.__setattr__(
            self, "status", _require_enum(self.status, CoachingStatus, "status")
        )
        object.__setattr__(self, "follow_up_date", f_date)


@dataclass(frozen=True)
class EmployeePrintHubAveragesDTO:
    """Anonymized fleet/hub averages for 1-on-1 context (zero other-employee identities)."""

    hub_avg_driving_seconds: float | None = None
    hub_avg_on_duty_seconds: float | None = None
    hub_avg_break_seconds: float | None = None
    hub_pooled_speeding_pct: float | None = None

    def __post_init__(self) -> None:
        for attr in (
            "hub_avg_driving_seconds",
            "hub_avg_on_duty_seconds",
            "hub_avg_break_seconds",
        ):
            object.__setattr__(
                self,
                attr,
                _optional_finite_float(getattr(self, attr), attr, min_value=0.0),
            )
        object.__setattr__(
            self,
            "hub_pooled_speeding_pct",
            _optional_finite_float(
                self.hub_pooled_speeding_pct,
                "hub_pooled_speeding_pct",
                min_value=0.0,
                max_value=100.0,
            ),
        )


@dataclass(frozen=True)
class EmployeePrintSignOffDTO:
    """1-on-1 review sign-off metadata block."""

    review_date: date
    reviewer_label: str = "Dispatch Manager"
    include_employee_signature_line: bool = True
    include_manager_signature_line: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "review_date", _require_date(self.review_date, "review_date")
        )
        object.__setattr__(
            self,
            "reviewer_label",
            _require_non_empty_str(self.reviewer_label, "reviewer_label"),
        )
        object.__setattr__(
            self,
            "include_employee_signature_line",
            _require_bool(
                self.include_employee_signature_line, "include_employee_signature_line"
            ),
        )
        object.__setattr__(
            self,
            "include_manager_signature_line",
            _require_bool(
                self.include_manager_signature_line, "include_manager_signature_line"
            ),
        )


@dataclass(frozen=True)
class EmployeePrintScorecardDTO:
    """Strict allowlist DTO for ONE employee's printable 1-on-1 scorecard (`D-014i`).

    Structurally excludes: `manager_notes`, raw exception reasons, other employees'
    identities, internal scheduling ranks, reliability tiers, weekly bounds, hard floors,
    and internal database/batch IDs.
    """

    employee_name: str
    window: DateWindow
    attendance: EmployeePrintAttendanceDTO
    productivity: EmployeePrintProductivityDTO
    safety: EmployeePrintSafetyDTO
    shift_facts: tuple[EmployeePrintShiftFactDTO, ...]
    agreed_objectives: tuple[EmployeePrintObjectiveDTO, ...]
    hub_averages: EmployeePrintHubAveragesDTO
    sign_off: EmployeePrintSignOffDTO

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "employee_name",
            _require_non_empty_str(self.employee_name, "employee_name"),
        )
        if not isinstance(self.window, DateWindow):
            raise TypeError("window must be DateWindow")
        if not isinstance(self.attendance, EmployeePrintAttendanceDTO):
            raise TypeError("attendance must be EmployeePrintAttendanceDTO")
        if not isinstance(self.productivity, EmployeePrintProductivityDTO):
            raise TypeError("productivity must be EmployeePrintProductivityDTO")
        if not isinstance(self.safety, EmployeePrintSafetyDTO):
            raise TypeError("safety must be EmployeePrintSafetyDTO")
        object.__setattr__(
            self,
            "shift_facts",
            _require_typed_tuple(
                self.shift_facts, EmployeePrintShiftFactDTO, "shift_facts"
            ),
        )
        object.__setattr__(
            self,
            "agreed_objectives",
            _require_typed_tuple(
                self.agreed_objectives, EmployeePrintObjectiveDTO, "agreed_objectives"
            ),
        )
        if not isinstance(self.hub_averages, EmployeePrintHubAveragesDTO):
            raise TypeError("hub_averages must be EmployeePrintHubAveragesDTO")
        if not isinstance(self.sign_off, EmployeePrintSignOffDTO):
            raise TypeError("sign_off must be EmployeePrintSignOffDTO")


__all__ = [
    "OPERATIONAL_EXCUSED_DEFAULT_CATEGORIES",
    "VALID_CANCELLATION_SOURCE_KINDS",
    "VALID_EXCEPTION_AUDIT_ACTIONS",
    "VALID_VERIFIED_ATTENDANCE_KINDS",
    "CancellationEventDTO",
    "CanonicalDriverIdentity",
    "CoachingStatus",
    "CsvFileKind",
    "DataCoverageDTO",
    "DateWindow",
    "DepartureDelaySummaryDTO",
    "DriverAttendanceSummaryDTO",
    "DriverCoachingRecordDTO",
    "DriverIdentityKind",
    "DriverProductivitySummaryDTO",
    "DriverSafetySummaryDTO",
    "DriverScorecardProjection",
    "DriverValidationStatus",
    "EmployeePrintAttendanceDTO",
    "EmployeePrintHubAveragesDTO",
    "EmployeePrintObjectiveDTO",
    "EmployeePrintProductivityDTO",
    "EmployeePrintSafetyDTO",
    "EmployeePrintScorecardDTO",
    "EmployeePrintShiftFactDTO",
    "EmployeePrintSignOffDTO",
    "ExceptionExclusionFlags",
    "HubOverviewProjection",
    "HubOverviewRowDTO",
    "IdentityCandidate",
    "IdentityDecision",
    "IdentityResolutionAction",
    "ImportPreviewResult",
    "MetricSkipReason",
    "MetricValueWithEligibility",
    "PerformanceExceptionAuditDTO",
    "PerformanceExceptionCategory",
    "PerformanceExceptionDTO",
    "PerformancePolicyConfig",
    "PerformanceReviewSnapshotDTO",
    "PeriodDeltaDTO",
    "PreviewIssue",
    "PreviewSeverity",
    "RankingDriverSnapshotEntryDTO",
    "RankingImpactEntry",
    "RankingSnapshotDTO",
    "SamsaraDriverSummaryDTO",
    "SamsaraHubSummaryDTO",
    "SamsaraShiftInput",
    "SamsaraShiftRecordDTO",
    "ScorecardMetricInputsDTO",
    "ShiftDiffOperation",
    "ShiftDiffRecord",
    "ShiftQualityCode",
    "SpeedingProvenance",
    "SummaryValidationResult",
    "VerifiedAttendanceEventDTO",
]
