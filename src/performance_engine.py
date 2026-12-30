"""Pure, deterministic Driver Performance Scorecard calculation engine (`D-014c`–`D-014g`).

This module performs integer-second reductions over frozen DTOs from
`src/performance_models.py`. It has ZERO `streamlit`, ZERO `sqlalchemy`/DB,
and ZERO `src.samsara_csv` imports.
"""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

from src.performance_models import (
    CancellationEventDTO,
    CanonicalDriverIdentity,
    CsvFileKind,
    DataCoverageDTO,
    DateWindow,
    DepartureDelaySummaryDTO,
    DriverAttendanceSummaryDTO,
    DriverCoachingRecordDTO,
    DriverIdentityKind,
    DriverProductivitySummaryDTO,
    DriverSafetySummaryDTO,
    DriverScorecardProjection,
    DriverValidationStatus,
    HubOverviewProjection,
    HubOverviewRowDTO,
    MetricSkipReason,
    MetricValueWithEligibility,
    PerformanceExceptionCategory,
    PerformanceExceptionDTO,
    PerformancePolicyConfig,
    PerformanceReviewSnapshotDTO,
    PeriodDeltaDTO,
    PreviewIssue,
    PreviewSeverity,
    SamsaraDriverSummaryDTO,
    SamsaraHubSummaryDTO,
    SamsaraShiftRecordDTO,
    ScorecardMetricInputsDTO,
    ShiftQualityCode,
    SpeedingProvenance,
    SummaryValidationResult,
    VerifiedAttendanceEventDTO,
)

# Hub timezone (`America/Los_Angeles`).
PT_TZ = ZoneInfo("America/Los_Angeles")

# Departure delay guard bounds (`D-014f`): [-90, +180] minutes inclusive.
DEPARTURE_DELAY_MIN_SECONDS: int = -90 * 60  # -5,400 s
DEPARTURE_DELAY_MAX_SECONDS: int = 180 * 60  # +10,800 s

DEPARTURE_SEGMENT_LABEL: str = "First drive segment"
RETURN_SEGMENT_LABEL: str = "Last drive segment"

# Fixed duration thresholds in integer seconds (`D-014e`).
SECONDS_4H: int = 4 * 3600  # 14,400 s
SECONDS_6H: int = 6 * 3600  # 21,600 s
SECONDS_6H30_FIXED: int = 390 * 60  # 23,400 s (fixed CSV export comparator)
SECONDS_7H: int = 7 * 3600  # 25,200 s

# Symmetric inclusive reconciliation tolerances (`D-014h` owner addendum).
DURATION_TOLERANCE_MINUTES: int = 2
PERCENT_TOLERANCE_PP: Decimal = Decimal("0.02")

SPEEDING_UNAVAILABLE_LABEL: str = (
    "Exact Pooled % Unavailable (speed-tracked denominator missing)"
)
SPEEDING_EXACT_LABEL: str = "Exact (Shift-Level)"
SPEEDING_BRIDGE_LABEL: str = "Validated Summary (CSV 1)"

_DEFAULT_POLICY = PerformancePolicyConfig()


# ==============================================================================
# 1. DISPLAY & ROUNDING HELPERS (HALF-UP)
# ==============================================================================


def round_half_up_minutes(seconds: float) -> int:
    """Rounds a duration in seconds to the nearest integer minute using half-up."""
    dec_minutes = Decimal(str(seconds)) / Decimal(60)
    return int(dec_minutes.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def format_seconds_hm(seconds: float) -> str:
    """Formats a non-negative duration in seconds as `HH:MM` (supports >24h)."""
    total_minutes = round_half_up_minutes(seconds)
    if total_minutes < 0:
        raise ValueError(f"Duration cannot be negative, got {seconds}")
    hours, mins = divmod(total_minutes, 60)
    return f"{hours:02d}:{mins:02d}"


def round_half_up_pct(value: float | Decimal, decimals: int = 2) -> Decimal:
    """Rounds a percentage value to `decimals` places using half-up."""
    if decimals < 0:
        raise ValueError(f"decimals must be >= 0, got {decimals}")
    quant = Decimal(1) if decimals == 0 else Decimal("1." + "0" * decimals)
    dec_val = value if isinstance(value, Decimal) else Decimal(str(value))
    return dec_val.quantize(quant, rounding=ROUND_HALF_UP)


# ==============================================================================
# 2. SHIFT / EXCEPTION MATCHING & DUTY COMPLETENESS
# ==============================================================================


def is_duty_record_incomplete(shift: SamsaraShiftRecordDTO) -> bool:
    """Returns True when a shift's duty observation is incomplete (`D-014e`).

    Incomplete duty records exclude ONLY the on-duty observation; driving,
    break, threshold counts, and speeding observations remain intact.
    """
    return (
        shift.duty_record_incomplete
        or shift.on_duty_seconds is None
        or ShiftQualityCode.DUTY_LOG_INCOMPLETE in shift.quality_codes
    )


def format_exception_reason(exc: PerformanceExceptionDTO) -> str:
    """Formats a concise, deterministic reason label for an applied exception."""
    if exc.category is PerformanceExceptionCategory.OTHER and exc.custom_reason:
        label = exc.custom_reason
    else:
        label = exc.category.value
    status = "excused" if exc.is_excused else "unexcused"
    return f"{exc.shift_date.isoformat()} [{label}] ({status})"


def match_exceptions_to_shift(
    shift: SamsaraShiftRecordDTO,
    exceptions: Sequence[PerformanceExceptionDTO],
) -> tuple[PerformanceExceptionDTO, ...]:
    """Returns all active exceptions matching `shift` in deterministic order.

    Soft-deleted exceptions (`is_active=False`) are ignored.
    Matching priority per exception:
    1. If `linked_shift_record_id` or `linked_logical_shift_key` is set, require
       an exact link match against `shift.shift_record_id` or `shift.natural_shift_key`.
    2. Otherwise fall back to matching `(canonical_key, shift_date)`.
    """
    driver_key = shift.driver_identity.canonical_key
    matched: list[PerformanceExceptionDTO] = []

    for exc in exceptions:
        if not exc.is_active:
            continue
        if exc.driver_identity.canonical_key != driver_key:
            continue

        has_explicit_link = (
            exc.linked_shift_record_id is not None
            or exc.linked_logical_shift_key is not None
        )
        if has_explicit_link:
            id_match = (
                exc.linked_shift_record_id is not None
                and shift.shift_record_id is not None
                and exc.linked_shift_record_id == shift.shift_record_id
            )
            key_match = (
                exc.linked_logical_shift_key is not None
                and exc.linked_logical_shift_key == shift.natural_shift_key
            )
            if id_match or key_match:
                matched.append(exc)
        elif exc.shift_date == shift.shift_date:
            matched.append(exc)

    matched.sort(
        key=lambda e: (
            e.shift_date,
            e.exception_id or 0,
            e.category.value,
            e.custom_reason or "",
        )
    )
    return tuple(matched)


def filter_shifts_in_window(
    shifts: Sequence[SamsaraShiftRecordDTO],
    window: DateWindow | None = None,
) -> tuple[SamsaraShiftRecordDTO, ...]:
    """Filters shifts to `window` (inclusive PT `shift_date`) without mutating records."""
    if window is None:
        return tuple(shifts)
    return tuple(s for s in shifts if window.contains(s.shift_date))


# ==============================================================================
# 3. TASK 10 — RAW, ADJUSTED & TARGET-CAPPED PRODUCTIVITY REDUCTION
# ==============================================================================


def reduce_productivity(
    shifts: Sequence[SamsaraShiftRecordDTO],
    exceptions: Sequence[PerformanceExceptionDTO] = (),
    policy: PerformancePolicyConfig = _DEFAULT_POLICY,
    *,
    window: DateWindow | None = None,
    departure_delay: DepartureDelaySummaryDTO | None = None,
) -> DriverProductivitySummaryDTO:
    """Reduces shifts + exceptions into exact raw, adjusted, and credited metrics.

    - Uses pure integer-second totals and per-metric eligible counts `n`
      (never averages driver averages).
    - Missing/incomplete duty logs exclude ONLY the duty observation.
    - Applies independent exception exclusion flags once per shift (never
      double-excluding a shift when multiple active exceptions match it) while
      preserving ALL applied exception reasons.
    - Computes target-capped driving score per shift before averaging:
      `100 * sum(min(drive_s, target_s)) / (eligible_n * target_s)`.
    """
    filtered_shifts = filter_shifts_in_window(shifts, window)
    total_shifts = len(filtered_shifts)

    target_s = policy.driving_target_seconds
    short_s = policy.short_shift_display_seconds

    raw_total_drive_s = 0
    adj_eligible_drive_n = 0
    adj_total_drive_s = 0
    credited_total_drive_s = 0

    duty_eligible_n = 0
    duty_incomplete_n = 0
    total_on_duty_s = 0

    total_break_s = 0

    shifts_gte_6h = 0
    shifts_gte_target = 0
    shifts_gte_6h30_fixed = 0
    shifts_gte_7h = 0
    shifts_lt_6h = 0
    shifts_lt_4h = 0
    shifts_lt_short_threshold = 0

    adj_target_eligible_n = 0
    adj_target_met_n = 0

    adj_short_eligible_n = 0
    adj_short_hit_n = 0

    applied_reasons: list[str] = []
    seen_reason_keys: set[tuple[int | None, str]] = set()

    for shift in filtered_shifts:
        drive_s = shift.driving_seconds
        raw_total_drive_s += drive_s
        total_break_s += shift.break_seconds

        # Duty observation is independent of driving/break eligibility.
        if is_duty_record_incomplete(shift):
            duty_incomplete_n += 1
        else:
            assert shift.on_duty_seconds is not None
            duty_eligible_n += 1
            total_on_duty_s += shift.on_duty_seconds

        # Fixed and configurable threshold counts (exact integer seconds).
        if drive_s >= SECONDS_6H:
            shifts_gte_6h += 1
        else:
            shifts_lt_6h += 1

        if drive_s >= target_s:
            shifts_gte_target += 1
        if drive_s >= SECONDS_6H30_FIXED:
            shifts_gte_6h30_fixed += 1
        if drive_s >= SECONDS_7H:
            shifts_gte_7h += 1
        if drive_s < SECONDS_4H:
            shifts_lt_4h += 1
        if drive_s < short_s:
            shifts_lt_short_threshold += 1

        # Evaluate active matching exceptions once per shift (independent masks).
        matched_excs = match_exceptions_to_shift(shift, exceptions)
        exc_drive = False
        exc_target = False
        exc_incomplete = False

        for exc in matched_excs:
            flags = exc.exclusion_flags
            affects_productivity = (
                flags.exclude_from_drive_time
                or flags.exclude_from_target_rate
                or flags.exclude_from_incomplete_rate
            )
            if flags.exclude_from_drive_time:
                exc_drive = True
            if flags.exclude_from_target_rate:
                exc_target = True
            if flags.exclude_from_incomplete_rate:
                exc_incomplete = True

            if affects_productivity:
                reason_text = format_exception_reason(exc)
                dedup_key = (exc.exception_id, reason_text)
                if dedup_key not in seen_reason_keys:
                    seen_reason_keys.add(dedup_key)
                    applied_reasons.append(reason_text)

        if not exc_drive:
            adj_eligible_drive_n += 1
            adj_total_drive_s += drive_s
            credited_total_drive_s += min(drive_s, target_s)

        if not exc_target:
            adj_target_eligible_n += 1
            if drive_s >= target_s:
                adj_target_met_n += 1

        if not exc_incomplete:
            adj_short_eligible_n += 1
            if drive_s < short_s:
                adj_short_hit_n += 1

    raw_avg_drive_s = (raw_total_drive_s / total_shifts) if total_shifts > 0 else None
    adj_avg_drive_s = (
        (adj_total_drive_s / adj_eligible_drive_n) if adj_eligible_drive_n > 0 else None
    )
    credited_avg_drive_s = (
        (credited_total_drive_s / adj_eligible_drive_n)
        if adj_eligible_drive_n > 0
        else None
    )
    credited_drive_score_pct = (
        (100.0 * credited_total_drive_s) / (adj_eligible_drive_n * target_s)
        if adj_eligible_drive_n > 0
        else None
    )

    avg_on_duty_s = (total_on_duty_s / duty_eligible_n) if duty_eligible_n > 0 else None
    avg_break_s = (total_break_s / total_shifts) if total_shifts > 0 else None

    raw_target_pct = (
        (100.0 * shifts_gte_target / total_shifts) if total_shifts > 0 else None
    )
    adj_target_pct = (
        (100.0 * adj_target_met_n / adj_target_eligible_n)
        if adj_target_eligible_n > 0
        else None
    )

    raw_short_pct = (
        (100.0 * shifts_lt_short_threshold / total_shifts) if total_shifts > 0 else None
    )
    adj_short_pct = (
        (100.0 * adj_short_hit_n / adj_short_eligible_n)
        if adj_short_eligible_n > 0
        else None
    )

    return DriverProductivitySummaryDTO(
        total_shifts=total_shifts,
        raw_total_driving_seconds=raw_total_drive_s,
        raw_avg_driving_seconds=raw_avg_drive_s,
        adjusted_eligible_drive_n=adj_eligible_drive_n,
        adjusted_total_driving_seconds=adj_total_drive_s,
        adjusted_avg_driving_seconds=adj_avg_drive_s,
        credited_avg_driving_seconds=credited_avg_drive_s,
        credited_drive_score_pct=credited_drive_score_pct,
        duty_eligible_n=duty_eligible_n,
        duty_incomplete_n=duty_incomplete_n,
        total_on_duty_seconds=total_on_duty_s,
        avg_on_duty_seconds=avg_on_duty_s,
        break_n=total_shifts,
        total_break_seconds=total_break_s,
        avg_break_seconds=avg_break_s,
        shifts_gte_6h=shifts_gte_6h,
        shifts_gte_target=shifts_gte_target,
        shifts_gte_6h30_fixed=shifts_gte_6h30_fixed,
        shifts_gte_7h=shifts_gte_7h,
        shifts_lt_6h=shifts_lt_6h,
        shifts_lt_4h=shifts_lt_4h,
        shifts_lt_short_threshold=shifts_lt_short_threshold,
        driving_target_minutes=policy.driving_target_minutes,
        short_shift_threshold_minutes=policy.short_shift_display_minutes,
        raw_target_attainment_pct=raw_target_pct,
        adjusted_target_attainment_pct=adj_target_pct,
        adjusted_target_eligible_n=adj_target_eligible_n,
        raw_short_shift_rate_pct=raw_short_pct,
        adjusted_short_shift_rate_pct=adj_short_pct,
        adjusted_short_eligible_n=adj_short_eligible_n,
        departure_delay=(
            departure_delay
            if departure_delay is not None
            else DepartureDelaySummaryDTO()
        ),
        applied_exception_reasons=tuple(applied_reasons),
    )


# ==============================================================================
# 4. TASK 11 — SPEED PROVENANCE & SUMMARY RECONCILIATION (`D-014d`, `D-014h`)
# ==============================================================================


@dataclass(frozen=True)
class DriverSummaryComparisonResult:
    """Reconciliation result comparing one CSV 1 driver summary against CSV 2 shifts."""

    status: DriverValidationStatus
    issues: tuple[PreviewIssue, ...]
    updated_summary: SamsaraDriverSummaryDTO


@dataclass(frozen=True)
class HubSummaryComparisonResult:
    """Reconciliation result comparing CSV 3 hub summary rows against computed hub totals."""

    hub_summaries: tuple[SamsaraHubSummaryDTO, ...]
    issues: tuple[PreviewIssue, ...]


def compute_covered_row_fingerprint(
    shifts: Sequence[SamsaraShiftRecordDTO],
    window: DateWindow,
) -> str:
    """Computes a deterministic SHA-256 fingerprint over covered shifts in `window`."""
    in_window = filter_shifts_in_window(shifts, window)
    canonical_rows = sorted(
        (
            s.driver_identity.canonical_key,
            s.shift_date.isoformat(),
            s.natural_shift_key,
            str(s.driving_seconds),
            str(s.break_seconds),
            "" if s.on_duty_seconds is None else str(s.on_duty_seconds),
            str(s.speeding_seconds),
            "" if s.speed_tracked_seconds is None else str(s.speed_tracked_seconds),
            str(s.version),
        )
        for s in in_window
    )
    hasher = hashlib.sha256()
    hasher.update(
        f"{window.start_date.isoformat()}..{window.end_date.isoformat()}\n".encode()
    )
    for row in canonical_rows:
        hasher.update(("|".join(row) + "\n").encode())
    return hasher.hexdigest()


def format_speeding_provenance_label(safety: DriverSafetySummaryDTO) -> str:
    """Returns the human-readable provenance badge label for a safety summary."""
    if safety.provenance is SpeedingProvenance.EXACT_SHIFT:
        return SPEEDING_EXACT_LABEL
    if safety.provenance is SpeedingProvenance.VALIDATED_CSV1_BRIDGE:
        if safety.source_batch_id is not None:
            return f"{SPEEDING_BRIDGE_LABEL} (Batch #{safety.source_batch_id})"
        return SPEEDING_BRIDGE_LABEL
    return SPEEDING_UNAVAILABLE_LABEL


def _is_valid_csv1_bridge(
    filtered_shifts: tuple[SamsaraShiftRecordDTO, ...],
    window: DateWindow | None,
    driver_summary: SamsaraDriverSummaryDTO | None,
    total_drive_s: int,
    total_speeding_s: int,
) -> bool:
    """Returns True iff `driver_summary` satisfies every bridge integrity invariant."""
    if driver_summary is None or window is None or not filtered_shifts:
        return False
    if driver_summary.validation_result is not SummaryValidationResult.VALIDATED:
        return False
    if driver_summary.pooled_speeding_pct is None:
        return False
    if driver_summary.reporting_window != window:
        return False
    if driver_summary.resolved_identity is None:
        return False

    expected_key = driver_summary.resolved_identity.canonical_key
    if any(s.driver_identity.canonical_key != expected_key for s in filtered_shifts):
        return False

    # Exact shift count membership check.
    if driver_summary.total_shifts_worked != len(filtered_shifts):
        return False

    # Drive total tolerance check (±2 min symmetric inclusive).
    drive_delta_min = abs(
        round_half_up_minutes(total_drive_s)
        - round_half_up_minutes(driver_summary.total_drive_seconds)
    )
    if drive_delta_min > DURATION_TOLERANCE_MINUTES:
        return False

    # Speeding total tolerance check when present on summary.
    if driver_summary.total_speeding_seconds is not None:
        spd_delta_min = abs(
            round_half_up_minutes(total_speeding_s)
            - round_half_up_minutes(driver_summary.total_speeding_seconds)
        )
        if spd_delta_min > DURATION_TOLERANCE_MINUTES:
            return False

    # Unchanged provenance fingerprint check when recorded on the summary.
    if driver_summary.covered_row_fingerprint is not None:
        current_fp = compute_covered_row_fingerprint(filtered_shifts, window)
        if current_fp != driver_summary.covered_row_fingerprint:
            return False

    return True


def resolve_driver_speeding(
    shifts: Sequence[SamsaraShiftRecordDTO],
    *,
    window: DateWindow | None = None,
    driver_summary: SamsaraDriverSummaryDTO | None = None,
    include_approx_vs_total_drive: bool = False,
) -> DriverSafetySummaryDTO:
    """Resolves three-tier pooled speeding % provenance for one driver (`D-014d`).

    Precedence:
    1. `EXACT_SHIFT`: all shifts in window have non-null `speed_tracked_seconds`
       and `sum(speed_tracked_seconds) > 0`. Valid `0` numerator yields `0.0%`.
    2. `VALIDATED_CSV1_BRIDGE`: shift-level tracked durations missing AND a
       reconciled `VALIDATED` CSV 1 summary matches exact window, identity,
       shift membership, totals, and unchanged provenance fingerprint.
    3. `UNAVAILABLE`: exact total speeding seconds preserved; `pooled_speeding_pct=None`.
    """
    filtered_shifts = filter_shifts_in_window(shifts, window)
    eligible_n = len(filtered_shifts)
    total_speeding_s = sum(s.speeding_seconds for s in filtered_shifts)
    total_drive_s = sum(s.driving_seconds for s in filtered_shifts)

    approx_pct: float | None = None
    if include_approx_vs_total_drive and total_drive_s > 0:
        approx_pct = (100.0 * total_speeding_s) / total_drive_s

    if eligible_n > 0 and all(
        s.speed_tracked_seconds is not None for s in filtered_shifts
    ):
        total_tracked_s = sum(
            s.speed_tracked_seconds
            for s in filtered_shifts
            if s.speed_tracked_seconds is not None
        )
        if total_tracked_s > 0:
            exact_pct = (100.0 * total_speeding_s) / total_tracked_s
            return DriverSafetySummaryDTO(
                total_speeding_seconds=total_speeding_s,
                total_speed_tracked_seconds=total_tracked_s,
                pooled_speeding_pct=exact_pct,
                provenance=SpeedingProvenance.EXACT_SHIFT,
                eligible_n=eligible_n,
                approx_vs_total_drive_pct=approx_pct,
            )

    if _is_valid_csv1_bridge(
        filtered_shifts,
        window,
        driver_summary,
        total_drive_s,
        total_speeding_s,
    ):
        assert driver_summary is not None
        assert driver_summary.pooled_speeding_pct is not None
        return DriverSafetySummaryDTO(
            total_speeding_seconds=total_speeding_s,
            total_speed_tracked_seconds=None,
            pooled_speeding_pct=float(driver_summary.pooled_speeding_pct),
            provenance=SpeedingProvenance.VALIDATED_CSV1_BRIDGE,
            eligible_n=eligible_n,
            source_batch_id=driver_summary.source_batch_id,
            bridge_precision=driver_summary.pooled_speeding_precision,
            approx_vs_total_drive_pct=approx_pct,
        )

    return DriverSafetySummaryDTO(
        total_speeding_seconds=total_speeding_s,
        total_speed_tracked_seconds=None,
        pooled_speeding_pct=None,
        provenance=SpeedingProvenance.UNAVAILABLE,
        eligible_n=eligible_n,
        approx_vs_total_drive_pct=approx_pct,
    )


def resolve_hub_speeding(
    shifts: Sequence[SamsaraShiftRecordDTO],
    *,
    window: DateWindow | None = None,
) -> DriverSafetySummaryDTO:
    """Resolves pooled hub-level speeding % strictly from shift-level totals.

    NEVER averages CSV 1 summaries and NEVER substitutes CSV 3 or total drive time.
    """
    return resolve_driver_speeding(
        shifts,
        window=window,
        driver_summary=None,
        include_approx_vs_total_drive=False,
    )


def _compare_duration_field(
    *,
    issue_prefix: str,
    filename: str,
    source: CsvFileKind,
    field_name: str,
    alias: str | None,
    expected_seconds: int,
    computed_seconds: float | None,
) -> PreviewIssue | None:
    """Compares expected vs computed HH:MM duration under ±2 min inclusive tolerance."""
    if computed_seconds is None:
        return PreviewIssue(
            issue_id=f"{issue_prefix}:{field_name}",
            severity=PreviewSeverity.YELLOW,
            code="summary_duration_mismatch",
            filename=filename,
            field_name=field_name,
            driver_or_shift_alias=alias,
            reason=f"{field_name} could not be computed from shift records",
            expected_value=format_seconds_hm(expected_seconds),
            computed_value="N/A",
            delta_value="N/A",
            unit="min",
            source=source,
        )

    exp_min = round_half_up_minutes(expected_seconds)
    comp_min = round_half_up_minutes(computed_seconds)
    delta_min = comp_min - exp_min
    abs_delta = abs(delta_min)

    if abs_delta == 0:
        return None
    if abs_delta <= DURATION_TOLERANCE_MINUTES:
        return PreviewIssue(
            issue_id=f"{issue_prefix}:{field_name}:drift",
            severity=PreviewSeverity.GREEN_BLUE,
            code="summary_rounding_drift",
            filename=filename,
            field_name=field_name,
            driver_or_shift_alias=alias,
            reason=f"Minor display rounding drift ({delta_min:+d} min within ±{DURATION_TOLERANCE_MINUTES} min tolerance)",
            expected_value=format_seconds_hm(expected_seconds),
            computed_value=format_seconds_hm(computed_seconds),
            delta_value=f"{delta_min:+d}",
            unit="min",
            source=source,
        )
    return PreviewIssue(
        issue_id=f"{issue_prefix}:{field_name}",
        severity=PreviewSeverity.YELLOW,
        code="summary_duration_mismatch",
        filename=filename,
        field_name=field_name,
        driver_or_shift_alias=alias,
        reason=f"Material duration mismatch ({delta_min:+d} min exceeds ±{DURATION_TOLERANCE_MINUTES} min tolerance)",
        expected_value=format_seconds_hm(expected_seconds),
        computed_value=format_seconds_hm(computed_seconds),
        delta_value=f"{delta_min:+d}",
        unit="min",
        source=source,
    )


def _compare_percent_field(
    *,
    issue_prefix: str,
    filename: str,
    source: CsvFileKind,
    field_name: str,
    alias: str | None,
    expected_pct: Decimal,
    computed_pct: float | None,
    precision: int = 2,
) -> PreviewIssue | None:
    """Compares expected vs computed displayed % under ±0.02 pp inclusive tolerance."""
    if computed_pct is None:
        return PreviewIssue(
            issue_id=f"{issue_prefix}:{field_name}",
            severity=PreviewSeverity.YELLOW,
            code="summary_percent_mismatch",
            filename=filename,
            field_name=field_name,
            driver_or_shift_alias=alias,
            reason=f"{field_name} could not be computed from shift records",
            expected_value=f"{expected_pct}%",
            computed_value="N/A",
            delta_value="N/A",
            unit="pp",
            source=source,
        )

    comp_dec = round_half_up_pct(computed_pct, decimals=precision)
    delta_pp = comp_dec - expected_pct
    abs_delta = abs(delta_pp)

    if abs_delta == Decimal(0):
        return None
    if abs_delta <= PERCENT_TOLERANCE_PP:
        return PreviewIssue(
            issue_id=f"{issue_prefix}:{field_name}:drift",
            severity=PreviewSeverity.GREEN_BLUE,
            code="summary_rounding_drift",
            filename=filename,
            field_name=field_name,
            driver_or_shift_alias=alias,
            reason=f"Minor percentage rounding drift ({delta_pp:+} pp within ±{PERCENT_TOLERANCE_PP} pp tolerance)",
            expected_value=f"{expected_pct}%",
            computed_value=f"{comp_dec}%",
            delta_value=f"{delta_pp:+}",
            unit="pp",
            source=source,
        )
    return PreviewIssue(
        issue_id=f"{issue_prefix}:{field_name}",
        severity=PreviewSeverity.YELLOW,
        code="summary_percent_mismatch",
        filename=filename,
        field_name=field_name,
        driver_or_shift_alias=alias,
        reason=f"Material percentage mismatch ({delta_pp:+} pp exceeds ±{PERCENT_TOLERANCE_PP} pp tolerance)",
        expected_value=f"{expected_pct}%",
        computed_value=f"{comp_dec}%",
        delta_value=f"{delta_pp:+}",
        unit="pp",
        source=source,
    )


def _compare_integer_field(
    *,
    issue_prefix: str,
    filename: str,
    source: CsvFileKind,
    field_name: str,
    alias: str | None,
    expected_count: int,
    computed_count: int,
) -> PreviewIssue | None:
    """Compares integer count fields strictly (zero tolerance)."""
    if expected_count == computed_count:
        return None
    delta = computed_count - expected_count
    return PreviewIssue(
        issue_id=f"{issue_prefix}:{field_name}",
        severity=PreviewSeverity.YELLOW,
        code="summary_count_mismatch",
        filename=filename,
        field_name=field_name,
        driver_or_shift_alias=alias,
        reason=f"Exact integer count mismatch ({delta:+d})",
        expected_value=str(expected_count),
        computed_value=str(computed_count),
        delta_value=f"{delta:+d}",
        unit="count",
        source=source,
    )


def compare_driver_summary(
    summary: SamsaraDriverSummaryDTO,
    shifts: Sequence[SamsaraShiftRecordDTO],
    *,
    window: DateWindow,
    filename: str = "drivers.csv",
) -> DriverSummaryComparisonResult:
    """Reconciles a CSV 1 driver summary against authoritative CSV 2 shifts.

    Tolerance rules (`D-014h`):
    - Durations: `<= ±2 min` inclusive -> `GREEN_BLUE`; `>= ±3 min` -> `YELLOW`.
    - Percentages: `<= ±0.02 pp` inclusive -> `GREEN_BLUE`; `>= ±0.03 pp` -> `YELLOW`.
    - Integer counts, identity, and window membership: exact match required;
      any mismatch raises `YELLOW` and invalidates the CSV 1 speed bridge.
    - `% shifts meeting 6:30 target` always compares against the fixed 6:30
      (`23,400 s`) comparator regardless of policy driving target.
    """
    issues: list[PreviewIssue] = []
    prefix = f"csv1:{summary.source_identity_key}"
    alias = summary.source_driver_name

    # Window membership must match exactly.
    if summary.reporting_window != window:
        issues.append(
            PreviewIssue(
                issue_id=f"{prefix}:reporting_window",
                severity=PreviewSeverity.YELLOW,
                code="summary_window_mismatch",
                filename=filename,
                field_name="reporting_window",
                driver_or_shift_alias=alias,
                reason="CSV 1 reporting window does not match active shift window",
                expected_value=(
                    f"{summary.reporting_window.start_date.isoformat()}.."
                    f"{summary.reporting_window.end_date.isoformat()}"
                ),
                computed_value=f"{window.start_date.isoformat()}..{window.end_date.isoformat()}",
                delta_value="window_mismatch",
                unit="window",
                source=CsvFileKind.DRIVER_SUMMARY,
            )
        )

    # Identity must be resolved to reconcile shift membership.
    if summary.resolved_identity is None:
        issues.append(
            PreviewIssue(
                issue_id=f"{prefix}:identity",
                severity=PreviewSeverity.YELLOW,
                code="summary_identity_unresolved",
                filename=filename,
                field_name="driver_name",
                driver_or_shift_alias=alias,
                reason="CSV 1 summary driver identity is unresolved",
                source=CsvFileKind.DRIVER_SUMMARY,
            )
        )
        driver_shifts: tuple[SamsaraShiftRecordDTO, ...] = ()
    else:
        target_key = summary.resolved_identity.canonical_key
        driver_shifts = tuple(
            s
            for s in filter_shifts_in_window(shifts, window)
            if s.driver_identity.canonical_key == target_key
        )

    prod = reduce_productivity(driver_shifts, window=window)
    safety_exact = resolve_driver_speeding(driver_shifts, window=window)

    def _collect(issue: PreviewIssue | None) -> None:
        if issue is not None:
            issues.append(issue)

    # Exact integer shift count.
    _collect(
        _compare_integer_field(
            issue_prefix=prefix,
            filename=filename,
            source=CsvFileKind.DRIVER_SUMMARY,
            field_name="total_shifts_worked",
            alias=alias,
            expected_count=summary.total_shifts_worked,
            computed_count=prod.total_shifts,
        )
    )

    # Durations (±2 min inclusive).
    _collect(
        _compare_duration_field(
            issue_prefix=prefix,
            filename=filename,
            source=CsvFileKind.DRIVER_SUMMARY,
            field_name="total_drive_time",
            alias=alias,
            expected_seconds=summary.total_drive_seconds,
            computed_seconds=float(prod.raw_total_driving_seconds),
        )
    )
    if summary.avg_drive_seconds is not None:
        _collect(
            _compare_duration_field(
                issue_prefix=prefix,
                filename=filename,
                source=CsvFileKind.DRIVER_SUMMARY,
                field_name="avg_drive_time",
                alias=alias,
                expected_seconds=summary.avg_drive_seconds,
                computed_seconds=prod.raw_avg_driving_seconds,
            )
        )
    if summary.avg_on_duty_seconds is not None:
        _collect(
            _compare_duration_field(
                issue_prefix=prefix,
                filename=filename,
                source=CsvFileKind.DRIVER_SUMMARY,
                field_name="avg_on_duty_time",
                alias=alias,
                expected_seconds=summary.avg_on_duty_seconds,
                computed_seconds=prod.avg_on_duty_seconds,
            )
        )
    if summary.avg_break_seconds is not None:
        _collect(
            _compare_duration_field(
                issue_prefix=prefix,
                filename=filename,
                source=CsvFileKind.DRIVER_SUMMARY,
                field_name="avg_break_time",
                alias=alias,
                expected_seconds=summary.avg_break_seconds,
                computed_seconds=prod.avg_break_seconds,
            )
        )
    if summary.total_speeding_seconds is not None:
        _collect(
            _compare_duration_field(
                issue_prefix=prefix,
                filename=filename,
                source=CsvFileKind.DRIVER_SUMMARY,
                field_name="total_speeding_duration",
                alias=alias,
                expected_seconds=summary.total_speeding_seconds,
                computed_seconds=float(safety_exact.total_speeding_seconds),
            )
        )

    # Exact integer threshold counts.
    if summary.shifts_gte_6h is not None:
        _collect(
            _compare_integer_field(
                issue_prefix=prefix,
                filename=filename,
                source=CsvFileKind.DRIVER_SUMMARY,
                field_name="shifts_gte_6h",
                alias=alias,
                expected_count=summary.shifts_gte_6h,
                computed_count=prod.shifts_gte_6h,
            )
        )
    if summary.shifts_lt_6h is not None:
        _collect(
            _compare_integer_field(
                issue_prefix=prefix,
                filename=filename,
                source=CsvFileKind.DRIVER_SUMMARY,
                field_name="shifts_lt_6h",
                alias=alias,
                expected_count=summary.shifts_lt_6h,
                computed_count=prod.shifts_lt_6h,
            )
        )
    if summary.shifts_lt_4h is not None:
        _collect(
            _compare_integer_field(
                issue_prefix=prefix,
                filename=filename,
                source=CsvFileKind.DRIVER_SUMMARY,
                field_name="shifts_lt_4h",
                alias=alias,
                expected_count=summary.shifts_lt_4h,
                computed_count=prod.shifts_lt_4h,
            )
        )

    # Fixed 6:30 target attainment % (±0.02 pp inclusive).
    if summary.pct_meeting_6h30_target is not None:
        fixed_630_pct = (
            (100.0 * prod.shifts_gte_6h30_fixed / prod.total_shifts)
            if prod.total_shifts > 0
            else None
        )
        _collect(
            _compare_percent_field(
                issue_prefix=prefix,
                filename=filename,
                source=CsvFileKind.DRIVER_SUMMARY,
                field_name="pct_meeting_6h30_target",
                alias=alias,
                expected_pct=summary.pct_meeting_6h30_target,
                computed_pct=fixed_630_pct,
                precision=2,
            )
        )

    # Pooled speeding % (±0.02 pp inclusive when shift-level exact speed is available).
    if (
        summary.pooled_speeding_pct is not None
        and safety_exact.provenance is SpeedingProvenance.EXACT_SHIFT
        and safety_exact.pooled_speeding_pct is not None
    ):
        _collect(
            _compare_percent_field(
                issue_prefix=prefix,
                filename=filename,
                source=CsvFileKind.DRIVER_SUMMARY,
                field_name="pooled_speeding_pct",
                alias=alias,
                expected_pct=summary.pooled_speeding_pct,
                computed_pct=safety_exact.pooled_speeding_pct,
                precision=summary.pooled_speeding_precision,
            )
        )

    yellow_issues = [i for i in issues if i.severity is PreviewSeverity.YELLOW]
    if yellow_issues:
        val_result = SummaryValidationResult.MISMATCHED
        fingerprint = None
        bridge_eligible = False
        reasons = tuple(i.reason for i in yellow_issues)
    else:
        val_result = SummaryValidationResult.VALIDATED
        fingerprint = compute_covered_row_fingerprint(driver_shifts, window)
        bridge_eligible = (
            summary.pooled_speeding_pct is not None and prod.total_shifts > 0
        )
        reasons = tuple(i.reason for i in issues)

    updated = replace(
        summary,
        validation_result=val_result,
        covered_row_fingerprint=fingerprint,
    )
    status = DriverValidationStatus(
        source_identity_key=summary.source_identity_key,
        driver_label=summary.source_driver_name,
        validation_result=val_result,
        resolved_identity=summary.resolved_identity,
        speed_bridge_eligible=bridge_eligible,
        reasons=reasons,
    )
    return DriverSummaryComparisonResult(
        status=status,
        issues=tuple(issues),
        updated_summary=updated,
    )


_HUB_UNIT_SUFFIX_RE = re.compile(
    r"\(\s*(?:hh:mm(?::ss)?|shift\s+began[^)]*)\s*\)",
    re.IGNORECASE,
)


def _normalize_hub_metric_key(metric_name: str) -> str:
    """Normalizes a CSV 3 hub summary metric label while preserving comparison operators."""
    text = _HUB_UNIT_SUFFIX_RE.sub(" ", metric_name.strip().lower())
    text = (
        text.replace(">=", " gte ")
        .replace("≥", " gte ")
        .replace("<=", " lte ")
        .replace("≤", " lte ")
        .replace("<", " lt ")
        .replace(">", " gt ")
    )
    cleaned = "".join(ch if ch.isalnum() else " " for ch in text)
    return " ".join(cleaned.split())


def compare_hub_summaries(
    hub_summaries: Sequence[SamsaraHubSummaryDTO],
    shifts: Sequence[SamsaraShiftRecordDTO],
    *,
    window: DateWindow,
    filename: str = "hub.csv",
) -> HubSummaryComparisonResult:
    """Reconciles CSV 3 hub summary rows against authoritative CSV 2 shift totals.

    A material CSV 3 mismatch emits `YELLOW` issues and marks that row `MISMATCHED`,
    never altering CSV 2 shift data or invalidating an independently reconciled
    CSV 1 driver summary.
    """
    filtered = filter_shifts_in_window(shifts, window)
    prod = reduce_productivity(filtered, window=window)
    safety = resolve_hub_speeding(filtered, window=window)
    drivers_with_activity = len({s.driver_identity.canonical_key for s in filtered})

    updated_rows: list[SamsaraHubSummaryDTO] = []
    issues: list[PreviewIssue] = []

    for idx, row in enumerate(hub_summaries):
        norm = _normalize_hub_metric_key(row.metric_name)
        prefix = f"csv3:{idx}:{norm.replace(' ', '_')}"
        issue: PreviewIssue | None = None
        delta_dec: Decimal | None = None
        matched = True

        # Integer count metrics (exact match required).
        if norm in ("total shifts", "total shifts worked", "shifts in window"):
            if row.numeric_value is not None:
                exp_int = int(row.numeric_value)
                issue = _compare_integer_field(
                    issue_prefix=prefix,
                    filename=filename,
                    source=CsvFileKind.HUB_SUMMARY,
                    field_name=row.metric_name,
                    alias="Hub Summary",
                    expected_count=exp_int,
                    computed_count=prod.total_shifts,
                )
                delta_dec = Decimal(prod.total_shifts - exp_int)
            else:
                matched = False
        elif norm in (
            "drivers with activity",
            "active drivers with activity",
            "drivers with at least one shift in window",
        ):
            if row.numeric_value is not None:
                exp_int = int(row.numeric_value)
                issue = _compare_integer_field(
                    issue_prefix=prefix,
                    filename=filename,
                    source=CsvFileKind.HUB_SUMMARY,
                    field_name=row.metric_name,
                    alias="Hub Summary",
                    expected_count=exp_int,
                    computed_count=drivers_with_activity,
                )
                delta_dec = Decimal(drivers_with_activity - exp_int)
            else:
                matched = False
        elif norm in (
            "shifts gte 6 00",
            "shifts gte 6h",
            "shifts with gte 6 00 driving",
        ):
            if row.numeric_value is not None:
                exp_int = int(row.numeric_value)
                issue = _compare_integer_field(
                    issue_prefix=prefix,
                    filename=filename,
                    source=CsvFileKind.HUB_SUMMARY,
                    field_name=row.metric_name,
                    alias="Hub Summary",
                    expected_count=exp_int,
                    computed_count=prod.shifts_gte_6h,
                )
                delta_dec = Decimal(prod.shifts_gte_6h - exp_int)
            else:
                matched = False
        elif norm in (
            "shifts meeting 6 30 target",
            "shifts gte 6 30",
            "shifts gte 6h30",
            "shifts with gte 6 30 driving",
        ):
            if row.numeric_value is not None:
                exp_int = int(row.numeric_value)
                issue = _compare_integer_field(
                    issue_prefix=prefix,
                    filename=filename,
                    source=CsvFileKind.HUB_SUMMARY,
                    field_name=row.metric_name,
                    alias="Hub Summary",
                    expected_count=exp_int,
                    computed_count=prod.shifts_gte_6h30_fixed,
                )
                delta_dec = Decimal(prod.shifts_gte_6h30_fixed - exp_int)
            else:
                matched = False
        elif norm in (
            "shifts meeting 7 00 target",
            "shifts gte 7 00",
            "shifts gte 7h",
            "shifts with gte 7 00 driving",
        ):
            if row.numeric_value is not None:
                exp_int = int(row.numeric_value)
                issue = _compare_integer_field(
                    issue_prefix=prefix,
                    filename=filename,
                    source=CsvFileKind.HUB_SUMMARY,
                    field_name=row.metric_name,
                    alias="Hub Summary",
                    expected_count=exp_int,
                    computed_count=prod.shifts_gte_7h,
                )
                delta_dec = Decimal(prod.shifts_gte_7h - exp_int)
            else:
                matched = False
        elif norm in (
            "shifts lt 6 00",
            "shifts lt 6h",
            "shifts under 6 00",
            "shifts with lt 6 00 driving",
        ):
            if row.numeric_value is not None:
                exp_int = int(row.numeric_value)
                issue = _compare_integer_field(
                    issue_prefix=prefix,
                    filename=filename,
                    source=CsvFileKind.HUB_SUMMARY,
                    field_name=row.metric_name,
                    alias="Hub Summary",
                    expected_count=exp_int,
                    computed_count=prod.shifts_lt_6h,
                )
                delta_dec = Decimal(prod.shifts_lt_6h - exp_int)
            else:
                matched = False
        elif norm in (
            "shifts lt 4 00",
            "shifts lt 4h",
            "shifts under 4 00",
            "shifts with lt 4 00 driving",
        ):
            if row.numeric_value is not None:
                exp_int = int(row.numeric_value)
                issue = _compare_integer_field(
                    issue_prefix=prefix,
                    filename=filename,
                    source=CsvFileKind.HUB_SUMMARY,
                    field_name=row.metric_name,
                    alias="Hub Summary",
                    expected_count=exp_int,
                    computed_count=prod.shifts_lt_4h,
                )
                delta_dec = Decimal(prod.shifts_lt_4h - exp_int)
            else:
                matched = False
        # Duration metrics (±2 min inclusive).
        elif norm in ("total driving duration", "total drive time") and (
            row.duration_seconds is not None
        ):
            issue = _compare_duration_field(
                issue_prefix=prefix,
                filename=filename,
                source=CsvFileKind.HUB_SUMMARY,
                field_name=row.metric_name,
                alias="Hub Summary",
                expected_seconds=row.duration_seconds,
                computed_seconds=float(prod.raw_total_driving_seconds),
            )
            delta_dec = Decimal(
                round_half_up_minutes(prod.raw_total_driving_seconds)
                - round_half_up_minutes(row.duration_seconds)
            )
        elif norm in (
            "avg driving duration",
            "avg drive time",
            "avg drive time per shift",
        ) and (row.duration_seconds is not None):
            issue = _compare_duration_field(
                issue_prefix=prefix,
                filename=filename,
                source=CsvFileKind.HUB_SUMMARY,
                field_name=row.metric_name,
                alias="Hub Summary",
                expected_seconds=row.duration_seconds,
                computed_seconds=prod.raw_avg_driving_seconds,
            )
            if prod.raw_avg_driving_seconds is not None:
                delta_dec = Decimal(
                    round_half_up_minutes(prod.raw_avg_driving_seconds)
                    - round_half_up_minutes(row.duration_seconds)
                )
        elif norm in (
            "avg on duty duration",
            "avg on duty time",
            "avg on duty time per shift",
        ) and (row.duration_seconds is not None):
            issue = _compare_duration_field(
                issue_prefix=prefix,
                filename=filename,
                source=CsvFileKind.HUB_SUMMARY,
                field_name=row.metric_name,
                alias="Hub Summary",
                expected_seconds=row.duration_seconds,
                computed_seconds=prod.avg_on_duty_seconds,
            )
            if prod.avg_on_duty_seconds is not None:
                delta_dec = Decimal(
                    round_half_up_minutes(prod.avg_on_duty_seconds)
                    - round_half_up_minutes(row.duration_seconds)
                )
        elif norm in (
            "avg break duration",
            "avg break time",
            "avg total break time per shift",
        ) and (row.duration_seconds is not None):
            issue = _compare_duration_field(
                issue_prefix=prefix,
                filename=filename,
                source=CsvFileKind.HUB_SUMMARY,
                field_name=row.metric_name,
                alias="Hub Summary",
                expected_seconds=row.duration_seconds,
                computed_seconds=prod.avg_break_seconds,
            )
            if prod.avg_break_seconds is not None:
                delta_dec = Decimal(
                    round_half_up_minutes(prod.avg_break_seconds)
                    - round_half_up_minutes(row.duration_seconds)
                )
        elif norm in ("total speeding duration", "total speeding time") and (
            row.duration_seconds is not None
        ):
            issue = _compare_duration_field(
                issue_prefix=prefix,
                filename=filename,
                source=CsvFileKind.HUB_SUMMARY,
                field_name=row.metric_name,
                alias="Hub Summary",
                expected_seconds=row.duration_seconds,
                computed_seconds=float(safety.total_speeding_seconds),
            )
            delta_dec = Decimal(
                round_half_up_minutes(safety.total_speeding_seconds)
                - round_half_up_minutes(row.duration_seconds)
            )
        elif norm in (
            "speed tracked driving duration",
            "applicable driving duration for speeding",
            "total speed tracked driving duration",
        ) and (row.duration_seconds is not None):
            if (
                safety.provenance is SpeedingProvenance.EXACT_SHIFT
                and safety.total_speed_tracked_seconds is not None
            ):
                issue = _compare_duration_field(
                    issue_prefix=prefix,
                    filename=filename,
                    source=CsvFileKind.HUB_SUMMARY,
                    field_name=row.metric_name,
                    alias="Hub Summary",
                    expected_seconds=row.duration_seconds,
                    computed_seconds=float(safety.total_speed_tracked_seconds),
                )
                delta_dec = Decimal(
                    round_half_up_minutes(safety.total_speed_tracked_seconds)
                    - round_half_up_minutes(row.duration_seconds)
                )
            else:
                matched = False
        # Percentage metrics (±0.02 pp inclusive).
        elif norm in (
            "pooled speeding percentage",
            "avg speeding percentage pooled",
            "hub pooled speeding",
        ) and (row.numeric_value is not None):
            if (
                safety.provenance is SpeedingProvenance.EXACT_SHIFT
                and safety.pooled_speeding_pct is not None
            ):
                issue = _compare_percent_field(
                    issue_prefix=prefix,
                    filename=filename,
                    source=CsvFileKind.HUB_SUMMARY,
                    field_name=row.metric_name,
                    alias="Hub Summary",
                    expected_pct=row.numeric_value,
                    computed_pct=safety.pooled_speeding_pct,
                    precision=2,
                )
                delta_dec = (
                    round_half_up_pct(safety.pooled_speeding_pct, 2) - row.numeric_value
                )
            else:
                matched = False
        else:
            matched = False

        if issue is not None:
            issues.append(issue)

        if not matched:
            updated_rows.append(
                replace(
                    row,
                    validation_result=SummaryValidationResult.UNVALIDATED,
                    validation_delta=None,
                )
            )
        elif issue is not None and issue.severity is PreviewSeverity.YELLOW:
            updated_rows.append(
                replace(
                    row,
                    validation_result=SummaryValidationResult.MISMATCHED,
                    validation_delta=delta_dec,
                )
            )
        else:
            updated_rows.append(
                replace(
                    row,
                    validation_result=SummaryValidationResult.VALIDATED,
                    validation_delta=delta_dec,
                )
            )

    return HubSummaryComparisonResult(
        hub_summaries=tuple(updated_rows),
        issues=tuple(issues),
    )


# ==============================================================================
# 5. TASK 12 — DEPARTURE DELAY, ATTENDANCE, DRILL-DOWNS, PERIODS & HUB OVERVIEW
# ==============================================================================


@dataclass(frozen=True)
class ShiftDrilldownRowDTO:
    """Chronological driver shift drill-down row with exception & delay annotations."""

    shift: SamsaraShiftRecordDTO
    applied_exceptions: tuple[PerformanceExceptionDTO, ...]
    exception_reasons: tuple[str, ...]
    is_short_shift: bool
    needs_reason_prompt: bool
    duty_incomplete: bool
    departure_delay_minutes: float | None = None
    departure_label: str = DEPARTURE_SEGMENT_LABEL
    return_label: str = RETURN_SEGMENT_LABEL


@dataclass(frozen=True)
class DailyTrendPointDTO:
    """Weighted daily hub/driver trend point for one PT calendar date."""

    shift_date: date
    total_shifts: int
    total_driving_seconds: int
    avg_driving_seconds: float | None
    duty_eligible_n: int
    avg_on_duty_seconds: float | None
    total_speeding_seconds: int
    pooled_speeding_pct: float | None
    speeding_provenance: SpeedingProvenance


def classify_pt_shift_half_day(
    on_duty_start_utc: datetime | None,
    first_drive_departure_utc: datetime | None,
    policy: PerformancePolicyConfig = _DEFAULT_POLICY,
) -> str | None:
    """Classifies a shift as `'Morning'` or `'Afternoon'` from its actual PT start vs cutoff."""
    anchor_utc = on_duty_start_utc or first_drive_departure_utc
    if anchor_utc is None:
        return None
    local_time = anchor_utc.astimezone(PT_TZ).time()
    return "Morning" if local_time < policy.shift_midpoint_cutoff_time else "Afternoon"


def _shift_start_pt_class(
    shift: SamsaraShiftRecordDTO,
    policy: PerformancePolicyConfig,
) -> str | None:
    """Classifies a shift as `'Morning'` or `'Afternoon'` from its actual PT start vs cutoff."""
    return classify_pt_shift_half_day(
        shift.on_duty_start_utc,
        shift.first_drive_departure_utc,
        policy,
    )


def evaluate_shift_departure_delays(
    shifts: Sequence[SamsaraShiftRecordDTO],
    policy: PerformancePolicyConfig = _DEFAULT_POLICY,
    *,
    window: DateWindow | None = None,
) -> tuple[dict[str, float | None], DepartureDelaySummaryDTO]:
    """Computes first qualifying departure delay (`D-014f`) per shift and summary.

    Rules:
    - Compare `first_drive_departure_utc` (in PT) against `morning_shift_start_time`
      (`06:00`) or `afternoon_shift_start_time` (`14:30`), classified by the shift's
      actual PT start vs `shift_midpoint_cutoff_time` (`12:00`).
    - Within each `(canonical_driver_key, shift_date, shift_class)`, include ONLY
      the first qualifying departure within `[-90, +180]` minutes inclusive.
    - Secondary same-day segments, missing departures, and outliers (`-91`, `+181`)
      return `None` (`N/A`) and are excluded from the average.
    - Strictly a productivity indicator: NEVER infers tardiness or feeds rankings.
    """
    filtered = filter_shifts_in_window(shifts, window)
    per_shift_delay: dict[str, float | None] = {}
    grouped: dict[tuple[str, date, str], list[SamsaraShiftRecordDTO]] = defaultdict(
        list
    )

    excluded_n = 0
    for shift in filtered:
        per_shift_delay[shift.natural_shift_key] = None
        if shift.first_drive_departure_utc is None:
            excluded_n += 1
            continue
        shift_class = _shift_start_pt_class(shift, policy)
        if shift_class is None:
            excluded_n += 1
            continue
        grouped[
            (shift.driver_identity.canonical_key, shift.shift_date, shift_class)
        ].append(shift)

    qualifying_n = 0
    total_delay_seconds = 0

    for (_driver_key, s_date, shift_class), group_shifts in sorted(grouped.items()):
        group_shifts.sort(
            key=lambda s: (
                s.first_drive_departure_utc or datetime.max.replace(tzinfo=UTC),
                s.natural_shift_key,
            )
        )
        target_time = (
            policy.morning_shift_start_time
            if shift_class == "Morning"
            else policy.afternoon_shift_start_time
        )
        scheduled_pt = datetime.combine(s_date, target_time, tzinfo=PT_TZ)
        found_first = False

        for shift in group_shifts:
            assert shift.first_drive_departure_utc is not None
            if found_first:
                excluded_n += 1
                continue

            scheduled_utc = scheduled_pt.astimezone(UTC)
            delay_sec = round(
                (shift.first_drive_departure_utc - scheduled_utc).total_seconds()
            )
            if DEPARTURE_DELAY_MIN_SECONDS <= delay_sec <= DEPARTURE_DELAY_MAX_SECONDS:
                found_first = True
                qualifying_n += 1
                total_delay_seconds += delay_sec
                per_shift_delay[shift.natural_shift_key] = delay_sec / 60.0
            else:
                excluded_n += 1

    avg_delay_min = (
        (total_delay_seconds / qualifying_n) / 60.0 if qualifying_n > 0 else None
    )
    summary = DepartureDelaySummaryDTO(
        qualifying_n=qualifying_n,
        excluded_secondary_or_outlier_n=excluded_n,
        avg_delay_minutes=avg_delay_min,
        total_delay_seconds=total_delay_seconds,
    )
    return per_shift_delay, summary


def compute_departure_delay(
    shifts: Sequence[SamsaraShiftRecordDTO],
    policy: PerformancePolicyConfig = _DEFAULT_POLICY,
    *,
    window: DateWindow | None = None,
) -> DepartureDelaySummaryDTO:
    """Returns the `DepartureDelaySummaryDTO` for `shifts` in `window` (`D-014f`)."""
    _, summary = evaluate_shift_departure_delays(shifts, policy=policy, window=window)
    return summary


def build_cancellation_history(
    driver_identity: CanonicalDriverIdentity,
    attendance_events: Sequence[VerifiedAttendanceEventDTO] = (),
    swap_cancellations: Sequence[CancellationEventDTO] = (),
    exceptions: Sequence[PerformanceExceptionDTO] = (),
    *,
    window: DateWindow | None = None,
) -> tuple[CancellationEventDTO, ...]:
    """Combines call-outs, swap/PTO requests, and late-cancellation exceptions chronologically.

    Requests (`time_off_request`, `giveaway_request`) NEVER have `is_proven_absence=True`.
    """
    driver_key = driver_identity.canonical_key
    items: list[CancellationEventDTO] = []

    for ev in attendance_events:
        if ev.driver_identity.canonical_key != driver_key:
            continue
        if ev.event_kind != "callout":
            continue
        if window is not None and not window.contains(ev.shift_date):
            continue
        items.append(
            CancellationEventDTO(
                source_kind="callout",
                driver_identity=ev.driver_identity,
                shift_date=ev.shift_date,
                status="excused" if ev.is_excused else "unexcused",
                is_proven_absence=True,
                is_excused=ev.is_excused,
                notice_minutes=ev.notice_minutes,
                cancelled_at_utc=ev.cancelled_at_utc,
                reason_summary=ev.incident_category,
                source_record_id=ev.record_id,
            )
        )

    for req in swap_cancellations:
        if req.driver_identity.canonical_key != driver_key:
            continue
        if window is not None and not window.contains(req.shift_date):
            continue
        items.append(req)

    for exc in exceptions:
        if not exc.is_active:
            continue
        if exc.driver_identity.canonical_key != driver_key:
            continue
        if exc.category is not PerformanceExceptionCategory.LATE_CANCELLATION:
            continue
        if window is not None and not window.contains(exc.shift_date):
            continue
        items.append(
            CancellationEventDTO(
                source_kind="late_cancellation_exception",
                driver_identity=exc.driver_identity,
                shift_date=exc.shift_date,
                status="excused" if exc.is_excused else "unexcused",
                is_proven_absence=False,
                is_excused=exc.is_excused,
                notice_minutes=exc.duration_minutes,
                cancelled_at_utc=exc.occurred_at_utc,
                reason_summary=exc.notes or exc.category.value,
                source_record_id=exc.exception_id,
            )
        )

    items.sort(
        key=lambda c: (
            c.shift_date,
            c.cancelled_at_utc or datetime.min.replace(tzinfo=UTC),
            c.source_kind,
            c.source_record_id or 0,
        )
    )
    return tuple(items)


def reduce_attendance(
    driver_identity: CanonicalDriverIdentity,
    total_scheduled_shifts: int,
    attendance_events: Sequence[VerifiedAttendanceEventDTO] = (),
    exceptions: Sequence[PerformanceExceptionDTO] = (),
    swap_cancellations: Sequence[CancellationEventDTO] = (),
    *,
    window: DateWindow | None = None,
    tardy_weight: float = 0.5,
) -> DriverAttendanceSummaryDTO:
    """Computes verified attendance, punctuality, and tardiness duration metrics.

    - Distinguishes unknown `minutes_late is None` from known `0` minutes late;
      averages tardiness minutes strictly over known values.
    - Respects `exclude_from_attendance` and `exclude_from_punctuality` flags on
      active exceptions without double-excluding the same shift date/key.
    - NEVER counts swap/PTO requests as proven absences.
    """
    driver_key = driver_identity.canonical_key
    filtered_events = [
        ev
        for ev in attendance_events
        if ev.driver_identity.canonical_key == driver_key
        and (window is None or window.contains(ev.shift_date))
    ]

    unexcused_absences = 0
    excused_absences = 0
    unexcused_tardies = 0
    excused_tardies = 0

    total_minutes_late = 0
    known_tardy_minutes_n = 0

    excused_callout_events = [
        ev for ev in filtered_events if ev.event_kind == "callout" and ev.is_excused
    ]
    unexcused_callout_events = [
        ev for ev in filtered_events if ev.event_kind == "callout" and not ev.is_excused
    ]
    excused_tardy_events = [
        ev for ev in filtered_events if ev.event_kind == "tardiness" and ev.is_excused
    ]
    unexcused_tardy_events = [
        ev
        for ev in filtered_events
        if ev.event_kind == "tardiness" and not ev.is_excused
    ]
    callout_slot_keys: set[tuple[date, str | None, str | None]] = {
        (ev.shift_date, ev.scheduled_vehicle_id, ev.scheduled_shift_key)
        for ev in filtered_events
        if ev.event_kind == "callout"
    }

    for ev in filtered_events:
        if ev.event_kind == "callout":
            if ev.is_excused:
                excused_absences += 1
            else:
                unexcused_absences += 1
        elif ev.event_kind == "tardiness":
            if ev.is_excused:
                excused_tardies += 1
            else:
                unexcused_tardies += 1
            if ev.minutes_late is not None:
                known_tardy_minutes_n += 1
                total_minutes_late += ev.minutes_late

    # Operational attendance/punctuality exclusions from active PerformanceExceptionDTOs (`D-014g`).
    # Track attendance-excluded tardies and punctuality-excluded tardies independently so
    # `exclude_from_attendance` and `exclude_from_punctuality` remain strictly orthogonal.
    attendance_excluded_keys: set[tuple[date, str | None, str | None]] = set()
    punctuality_excluded_keys: set[tuple[date, str | None, str | None]] = set()
    excluded_unexcused_callout_indices: set[int] = set()
    excluded_tardy_indices_for_attendance: set[int] = set()
    excluded_tardy_indices_for_punctuality: set[int] = set()
    applied_reasons: list[str] = []
    seen_reason_keys: set[tuple[int | None, str]] = set()

    def _matches_event(
        exc: PerformanceExceptionDTO,
        ev: VerifiedAttendanceEventDTO,
        *,
        allow_date_only: bool,
    ) -> bool:
        if exc.scheduled_vehicle_id is None and exc.scheduled_shift_key is None:
            return allow_date_only and ev.shift_date == exc.shift_date
        ev_key = (ev.shift_date, ev.scheduled_vehicle_id, ev.scheduled_shift_key)
        exc_key_local = (
            exc.shift_date,
            exc.scheduled_vehicle_id,
            exc.scheduled_shift_key,
        )
        return ev_key == exc_key_local

    for exc in exceptions:
        if not exc.is_active:
            continue
        if exc.driver_identity.canonical_key != driver_key:
            continue
        if window is not None and not window.contains(exc.shift_date):
            continue

        exc_key = (exc.shift_date, exc.scheduled_vehicle_id, exc.scheduled_shift_key)
        is_worked_shift_link = (
            exc.linked_shift_record_id is not None
            or exc.linked_logical_shift_key is not None
        )
        has_explicit_slot = (
            exc.scheduled_vehicle_id is not None and exc.scheduled_shift_key is not None
        )
        matched_excused_co = any(
            _matches_event(exc, ev, allow_date_only=not is_worked_shift_link)
            for ev in excused_callout_events
        )
        matched_unexcused_co_idxs = [
            co_idx
            for co_idx, ev in enumerate(unexcused_callout_events)
            if _matches_event(exc, ev, allow_date_only=not is_worked_shift_link)
        ]
        matched_any_co = matched_excused_co or bool(matched_unexcused_co_idxs)

        matched_excused_tardy_for_att = any(
            _matches_event(exc, ev, allow_date_only=not is_worked_shift_link)
            for ev in excused_tardy_events
        )
        matched_unexcused_tardy_idxs_for_att = [
            t_idx
            for t_idx, ev in enumerate(unexcused_tardy_events)
            if _matches_event(exc, ev, allow_date_only=not is_worked_shift_link)
        ]
        matched_any_tardy_for_att = matched_excused_tardy_for_att or bool(
            matched_unexcused_tardy_idxs_for_att
        )
        matched_unexcused_tardy_idxs_for_punc = [
            t_idx
            for t_idx, ev in enumerate(unexcused_tardy_events)
            if _matches_event(exc, ev, allow_date_only=True)
        ]

        affects = (
            exc.exclusion_flags.exclude_from_attendance
            or exc.exclusion_flags.exclude_from_punctuality
        )
        if exc.exclusion_flags.exclude_from_attendance:
            if matched_unexcused_co_idxs:
                excluded_unexcused_callout_indices.update(matched_unexcused_co_idxs)
            elif matched_excused_co:
                # Already excused in the call-out ledger; never double-subtract.
                pass

            if matched_unexcused_tardy_idxs_for_att:
                # Excuse matching unexcused tardy from attendance reliability penalty
                # without shrinking effective_scheduled (worked/tardy slot, not an absence).
                excluded_tardy_indices_for_attendance.update(
                    matched_unexcused_tardy_idxs_for_att
                )

            if (
                not matched_any_co
                and not matched_any_tardy_for_att
                and has_explicit_slot
                and not is_worked_shift_link
            ):
                # Only explicit unworked scheduled slot exclusions reduce effective_scheduled.
                attendance_excluded_keys.add(exc_key)

        if exc.exclusion_flags.exclude_from_punctuality:
            # Evaluate tardy exclusions independently of call-outs on other shifts so a
            # same-day cross-shift call-out never suppresses date-only punctuality matching.
            for t_idx in matched_unexcused_tardy_idxs_for_punc:
                t_ev = unexcused_tardy_events[t_idx]
                t_key = (
                    t_ev.shift_date,
                    t_ev.scheduled_vehicle_id,
                    t_ev.scheduled_shift_key,
                )
                excluded_tardy_indices_for_punctuality.add(t_idx)
                if t_key not in callout_slot_keys:
                    punctuality_excluded_keys.add(t_key)

            if (
                not matched_unexcused_tardy_idxs_for_punc
                and has_explicit_slot
                and exc_key not in callout_slot_keys
            ):
                punctuality_excluded_keys.add(exc_key)

        if affects:
            reason_text = format_exception_reason(exc)
            dedup_key = (exc.exception_id, reason_text)
            if dedup_key not in seen_reason_keys:
                seen_reason_keys.add(dedup_key)
                applied_reasons.append(reason_text)

    # Order-independent deduplication: slots already removed from effective_scheduled
    # (via attendance_excluded_keys or callout_slot_keys) must never be subtracted
    # a second time from verified_worked_opportunities.
    punctuality_excluded_keys -= attendance_excluded_keys
    punctuality_excluded_keys -= callout_slot_keys

    effective_unexcused_absences = max(
        0, unexcused_absences - len(excluded_unexcused_callout_indices)
    )
    effective_scheduled = max(
        0,
        total_scheduled_shifts
        - excused_absences
        - len(excluded_unexcused_callout_indices)
        - len(attendance_excluded_keys),
    )
    verified_worked_opportunities = max(
        0,
        effective_scheduled
        - effective_unexcused_absences
        - len(punctuality_excluded_keys),
    )
    effective_unexcused_tardies_for_attendance = max(
        0, unexcused_tardies - len(excluded_tardy_indices_for_attendance)
    )
    effective_unexcused_tardies_for_on_time = max(
        0, unexcused_tardies - len(excluded_tardy_indices_for_punctuality)
    )

    if verified_worked_opportunities > 0:
        raw_ot = 100.0 * (
            1.0
            - effective_unexcused_tardies_for_on_time / verified_worked_opportunities
        )
        on_time_pct: float | None = max(0.0, min(100.0, raw_ot))
    else:
        on_time_pct = None

    if effective_scheduled > 0:
        raw_rel = 100.0 * (
            1.0
            - (
                effective_unexcused_absences
                + tardy_weight * effective_unexcused_tardies_for_attendance
            )
            / effective_scheduled
        )
        reliability_pct: float | None = max(0.0, min(100.0, raw_rel))
    elif total_scheduled_shifts > 0:
        reliability_pct = 100.0
    else:
        reliability_pct = None

    avg_minutes_late = (
        (total_minutes_late / known_tardy_minutes_n)
        if known_tardy_minutes_n > 0
        else None
    )

    cancellations = build_cancellation_history(
        driver_identity,
        attendance_events=attendance_events,
        swap_cancellations=swap_cancellations,
        exceptions=exceptions,
        window=window,
    )

    return DriverAttendanceSummaryDTO(
        total_scheduled_shifts=total_scheduled_shifts,
        effective_scheduled_shifts=effective_scheduled,
        unexcused_absences=unexcused_absences,
        excused_absences=excused_absences,
        unexcused_tardies=unexcused_tardies,
        excused_tardies=excused_tardies,
        verified_worked_opportunities=verified_worked_opportunities,
        on_time_pct=on_time_pct,
        attendance_reliability_pct=reliability_pct,
        total_minutes_late=total_minutes_late,
        known_tardy_minutes_n=known_tardy_minutes_n,
        avg_minutes_late=avg_minutes_late,
        cancellation_count=len(cancellations),
        applied_exception_reasons=tuple(applied_reasons),
    )


def build_driver_shift_drilldown(
    shifts: Sequence[SamsaraShiftRecordDTO],
    exceptions: Sequence[PerformanceExceptionDTO] = (),
    policy: PerformancePolicyConfig = _DEFAULT_POLICY,
    *,
    window: DateWindow | None = None,
) -> tuple[ShiftDrilldownRowDTO, ...]:
    """Builds chronological shift drill-down rows for one driver's scorecard."""
    filtered = sorted(
        filter_shifts_in_window(shifts, window),
        key=lambda s: (
            s.shift_date,
            s.first_drive_departure_utc or datetime.min.replace(tzinfo=UTC),
            s.natural_shift_key,
        ),
    )
    delay_map, _ = evaluate_shift_departure_delays(
        filtered, policy=policy, window=window
    )
    short_s = policy.short_shift_display_seconds

    rows: list[ShiftDrilldownRowDTO] = []
    for shift in filtered:
        matched = match_exceptions_to_shift(shift, exceptions)
        reasons = tuple(format_exception_reason(e) for e in matched)
        is_short = shift.driving_seconds < short_s
        rows.append(
            ShiftDrilldownRowDTO(
                shift=shift,
                applied_exceptions=matched,
                exception_reasons=reasons,
                is_short_shift=is_short,
                needs_reason_prompt=is_short and len(matched) == 0,
                duty_incomplete=is_duty_record_incomplete(shift),
                departure_delay_minutes=delay_map.get(shift.natural_shift_key),
                departure_label=DEPARTURE_SEGMENT_LABEL,
                return_label=RETURN_SEGMENT_LABEL,
            )
        )
    return tuple(rows)


def get_short_and_explained_shifts(
    drilldown_rows: Sequence[ShiftDrilldownRowDTO],
) -> tuple[ShiftDrilldownRowDTO, ...]:
    """Returns all shifts with a logged exception OR unexplained short shifts (`< threshold`)."""
    return tuple(
        row for row in drilldown_rows if row.applied_exceptions or row.is_short_shift
    )


def previous_period_window(window: DateWindow) -> DateWindow:
    """Returns the equal-length immediately preceding inclusive PT `DateWindow`."""
    prev_end = window.start_date - timedelta(days=1)
    prev_start = prev_end - timedelta(days=window.num_days - 1)
    return DateWindow(start_date=prev_start, end_date=prev_end)


def compute_period_deltas(
    current_metrics: Mapping[str, tuple[float | None, str]],
    previous_metrics: Mapping[str, float | None],
) -> tuple[PeriodDeltaDTO, ...]:
    """Computes `PeriodDeltaDTO` entries (`current - previous`, or `None` if either missing)."""
    deltas: list[PeriodDeltaDTO] = []
    for key, (cur_val, unit) in current_metrics.items():
        prev_val = previous_metrics.get(key)
        delta_val = (
            (cur_val - prev_val)
            if (cur_val is not None and prev_val is not None)
            else None
        )
        deltas.append(
            PeriodDeltaDTO(
                metric_key=key,
                current_value=cur_val,
                previous_value=prev_val,
                delta_value=delta_val,
                unit=unit,
            )
        )
    return tuple(deltas)


def compute_data_coverage(
    shifts: Sequence[SamsaraShiftRecordDTO],
    window: DateWindow,
    *,
    as_of_date: date | None = None,
    stale_threshold_days: int = 3,
) -> DataCoverageDTO:
    """Computes freshness, latest shift date, and incomplete coverage warnings."""
    in_window = filter_shifts_in_window(shifts, window)
    total_shifts = len(in_window)
    dates_present = {s.shift_date for s in in_window}
    latest_date = max(dates_present) if dates_present else None

    incomplete_duty = sum(1 for s in in_window if is_duty_record_incomplete(s))
    complete_duty = total_shifts - incomplete_duty
    speed_tracked = sum(1 for s in in_window if s.speed_tracked_seconds is not None)

    warnings: list[str] = []
    is_stale = False
    is_incomplete = False

    if total_shifts == 0:
        is_stale = True
        is_incomplete = True
        warnings.append("No Samsara shift telemetry recorded in selected window.")
    else:
        ref_date = as_of_date if as_of_date is not None else window.end_date
        if (
            latest_date is not None
            and (ref_date - latest_date).days > stale_threshold_days
        ):
            is_stale = True
            warnings.append(
                f"Data may be stale: latest shift date is {latest_date.isoformat()}."
            )
        if incomplete_duty > 0:
            is_incomplete = True
            warnings.append(
                f"{incomplete_duty} shift(s) have incomplete duty logs (excluded from avg on-duty only)."
            )
        if speed_tracked < total_shifts:
            is_incomplete = True
            missing_spd = total_shifts - speed_tracked
            warnings.append(
                f"{missing_spd} shift(s) are missing speed-tracked driving duration denominators."
            )

    return DataCoverageDTO(
        window=window,
        latest_shift_date=latest_date,
        days_with_data=len(dates_present),
        total_shifts=total_shifts,
        complete_duty_shifts=complete_duty,
        incomplete_duty_shifts=incomplete_duty,
        speed_tracked_shifts=speed_tracked,
        is_stale=is_stale,
        is_incomplete=is_incomplete,
        warning_messages=tuple(warnings),
    )


def classify_driver_shift_type(
    driver_identity: CanonicalDriverIdentity,
    shifts: Sequence[SamsaraShiftRecordDTO],
    roster_shift_types: Mapping[str, str] | None = None,
    policy: PerformancePolicyConfig = _DEFAULT_POLICY,
) -> str | None:
    """Determines `'Morning'` or `'Afternoon'` for active roster and archived drivers (`D-014f`).

    - Active scheduler roster drivers use `roster_shift_types[scheduler_driver_name]`.
    - Archived performance-only drivers (or unlisted drivers) classify by the
      majority of their shifts' actual PT start times vs `shift_midpoint_cutoff_time` (`12:00`).
    """
    roster_map = roster_shift_types or {}
    if (
        driver_identity.kind is DriverIdentityKind.SCHEDULER
        and driver_identity.scheduler_driver_name is not None
        and driver_identity.scheduler_driver_name in roster_map
    ):
        return roster_map[driver_identity.scheduler_driver_name]

    morning_n = 0
    afternoon_n = 0
    driver_key = driver_identity.canonical_key
    for shift in shifts:
        if shift.driver_identity.canonical_key != driver_key:
            continue
        cls = _shift_start_pt_class(shift, policy)
        if cls == "Morning":
            morning_n += 1
        elif cls == "Afternoon":
            afternoon_n += 1

    if morning_n == 0 and afternoon_n == 0:
        return None
    return "Morning" if morning_n >= afternoon_n else "Afternoon"


def compute_daily_trend_points(
    shifts: Sequence[SamsaraShiftRecordDTO],
    window: DateWindow,
    policy: PerformancePolicyConfig = _DEFAULT_POLICY,
) -> tuple[DailyTrendPointDTO, ...]:
    """Computes weighted daily trend points across PT dates in `window` (never averages averages)."""
    by_date: dict[date, list[SamsaraShiftRecordDTO]] = defaultdict(list)
    for s in filter_shifts_in_window(shifts, window):
        by_date[s.shift_date].append(s)

    points: list[DailyTrendPointDTO] = []
    for d in sorted(by_date):
        day_shifts = by_date[d]
        prod = reduce_productivity(day_shifts, policy=policy)
        safety = resolve_hub_speeding(day_shifts)
        points.append(
            DailyTrendPointDTO(
                shift_date=d,
                total_shifts=prod.total_shifts,
                total_driving_seconds=prod.raw_total_driving_seconds,
                avg_driving_seconds=prod.raw_avg_driving_seconds,
                duty_eligible_n=prod.duty_eligible_n,
                avg_on_duty_seconds=prod.avg_on_duty_seconds,
                total_speeding_seconds=safety.total_speeding_seconds,
                pooled_speeding_pct=safety.pooled_speeding_pct,
                speeding_provenance=safety.provenance,
            )
        )
    return tuple(points)


def build_scorecard_metric_inputs(
    driver_name: str,
    productivity: DriverProductivitySummaryDTO,
    attendance: DriverAttendanceSummaryDTO,
    safety: DriverSafetySummaryDTO,
    policy: PerformancePolicyConfig = _DEFAULT_POLICY,
) -> ScorecardMetricInputsDTO:
    """Builds clean Stage 2 `ScorecardMetricInputsDTO` for Wave 5 `ranking_engine`."""
    min_n = policy.min_performance_shifts

    # 1. Credited drive score (capped per shift before averaging)
    drive_n = productivity.adjusted_eligible_drive_n
    drive_val = productivity.credited_drive_score_pct
    if drive_val is None:
        drive_elig = False
        drive_skip: MetricSkipReason | None = MetricSkipReason.UNAVAILABLE
    elif drive_n < min_n:
        drive_elig = False
        drive_skip = MetricSkipReason.INSUFFICIENT_SAMPLE
    else:
        drive_elig = True
        drive_skip = None

    raw_drive_score = (
        (100.0 * productivity.raw_avg_driving_seconds / policy.driving_target_seconds)
        if productivity.raw_avg_driving_seconds is not None
        else None
    )
    credited_drive_metric = MetricValueWithEligibility(
        metric_key="credited_drive_score",
        raw_value=raw_drive_score,
        adjusted_value=drive_val,
        credited_value=drive_val,
        eligible_n=drive_n,
        raw_n=productivity.total_shifts,
        is_eligible=drive_elig,
        provenance="shift_records",
        skipped_reason=drive_skip,
        applied_exception_reasons=productivity.applied_exception_reasons,
    )

    # 2. On-time arrival % (verified attendance ledger only; never inferred from telemetry)
    ot_n = attendance.verified_worked_opportunities
    ot_val = attendance.on_time_pct
    if ot_val is None:
        ot_elig = False
        ot_skip: MetricSkipReason | None = MetricSkipReason.UNAVAILABLE
    elif ot_n < min_n:
        ot_elig = False
        ot_skip = MetricSkipReason.INSUFFICIENT_SAMPLE
    else:
        ot_elig = True
        ot_skip = None

    on_time_metric = MetricValueWithEligibility(
        metric_key="on_time_pct",
        raw_value=ot_val,
        adjusted_value=ot_val,
        eligible_n=ot_n,
        raw_n=attendance.total_scheduled_shifts,
        is_eligible=ot_elig,
        provenance="verified_attendance",
        skipped_reason=ot_skip,
        applied_exception_reasons=attendance.applied_exception_reasons,
    )

    # 3. Verified pooled speeding % (EXACT_SHIFT or VALIDATED_CSV1_BRIDGE only)
    spd_n = safety.eligible_n
    spd_verified = (
        safety.provenance
        in (SpeedingProvenance.EXACT_SHIFT, SpeedingProvenance.VALIDATED_CSV1_BRIDGE)
        and safety.pooled_speeding_pct is not None
    )
    if not spd_verified:
        spd_elig = False
        spd_skip: MetricSkipReason | None = MetricSkipReason.UNAVAILABLE
    elif spd_n < min_n:
        spd_elig = False
        spd_skip = MetricSkipReason.INSUFFICIENT_SAMPLE
    else:
        spd_elig = True
        spd_skip = None

    speed_metric = MetricValueWithEligibility(
        metric_key="pooled_speeding_pct",
        raw_value=safety.pooled_speeding_pct if spd_verified else None,
        adjusted_value=safety.pooled_speeding_pct if spd_verified else None,
        eligible_n=spd_n,
        raw_n=spd_n,
        is_eligible=spd_elig,
        provenance=safety.provenance.value,
        skipped_reason=spd_skip,
        source_batch_id=safety.source_batch_id,
    )

    # 4. Target attainment % (optional, default weight 0)
    tgt_n = productivity.adjusted_target_eligible_n
    tgt_val = productivity.adjusted_target_attainment_pct
    if tgt_val is None:
        tgt_elig = False
        tgt_skip: MetricSkipReason | None = MetricSkipReason.UNAVAILABLE
    elif tgt_n < min_n:
        tgt_elig = False
        tgt_skip = MetricSkipReason.INSUFFICIENT_SAMPLE
    else:
        tgt_elig = True
        tgt_skip = None

    target_metric = MetricValueWithEligibility(
        metric_key="target_attainment_pct",
        raw_value=productivity.raw_target_attainment_pct,
        adjusted_value=tgt_val,
        eligible_n=tgt_n,
        raw_n=productivity.total_shifts,
        is_eligible=tgt_elig,
        provenance="shift_records",
        skipped_reason=tgt_skip,
        applied_exception_reasons=productivity.applied_exception_reasons,
    )

    # 5. Short/incomplete shift rate % (optional, default weight 0)
    short_n = productivity.adjusted_short_eligible_n
    short_val = productivity.adjusted_short_shift_rate_pct
    if short_val is None:
        short_elig = False
        short_skip: MetricSkipReason | None = MetricSkipReason.UNAVAILABLE
    elif short_n < min_n:
        short_elig = False
        short_skip = MetricSkipReason.INSUFFICIENT_SAMPLE
    else:
        short_elig = True
        short_skip = None

    short_metric = MetricValueWithEligibility(
        metric_key="short_shift_rate_pct",
        raw_value=productivity.raw_short_shift_rate_pct,
        adjusted_value=short_val,
        eligible_n=short_n,
        raw_n=productivity.total_shifts,
        is_eligible=short_elig,
        provenance="shift_records",
        skipped_reason=short_skip,
        applied_exception_reasons=productivity.applied_exception_reasons,
    )

    return ScorecardMetricInputsDTO(
        driver_name=driver_name,
        credited_drive_score=credited_drive_metric,
        on_time_pct=on_time_metric,
        pooled_speeding_pct=speed_metric,
        target_attainment_pct=target_metric,
        short_shift_rate_pct=short_metric,
    )


def build_driver_scorecard(
    driver_identity: CanonicalDriverIdentity,
    *,
    window: DateWindow,
    shifts: Sequence[SamsaraShiftRecordDTO],
    exceptions: Sequence[PerformanceExceptionDTO] = (),
    attendance_events: Sequence[VerifiedAttendanceEventDTO] = (),
    swap_cancellations: Sequence[CancellationEventDTO] = (),
    total_scheduled_shifts: int = 0,
    driver_summary: SamsaraDriverSummaryDTO | None = None,
    previous_shifts: Sequence[SamsaraShiftRecordDTO] = (),
    previous_exceptions: Sequence[PerformanceExceptionDTO] = (),
    previous_driver_summary: SamsaraDriverSummaryDTO | None = None,
    roster_shift_types: Mapping[str, str] | None = None,
    is_active_roster: bool = True,
    policy: PerformancePolicyConfig = _DEFAULT_POLICY,
    as_of_date: date | None = None,
    coaching_records: Sequence[DriverCoachingRecordDTO] = (),
    review_snapshots: Sequence[PerformanceReviewSnapshotDTO] = (),
    include_approx_vs_total_drive: bool = True,
) -> DriverScorecardProjection:
    """Assembles a complete `DriverScorecardProjection` for one driver and PT window."""
    driver_key = driver_identity.canonical_key
    driver_shifts = tuple(
        s
        for s in filter_shifts_in_window(shifts, window)
        if s.driver_identity.canonical_key == driver_key
    )
    driver_excs = tuple(
        e
        for e in exceptions
        if e.driver_identity.canonical_key == driver_key
        and window.contains(e.shift_date)
    )

    dep_delay = compute_departure_delay(driver_shifts, policy=policy, window=window)
    productivity = reduce_productivity(
        driver_shifts,
        exceptions=driver_excs,
        policy=policy,
        window=window,
        departure_delay=dep_delay,
    )
    attendance = reduce_attendance(
        driver_identity,
        total_scheduled_shifts=total_scheduled_shifts,
        attendance_events=attendance_events,
        exceptions=driver_excs,
        swap_cancellations=swap_cancellations,
        window=window,
    )
    safety = resolve_driver_speeding(
        driver_shifts,
        window=window,
        driver_summary=driver_summary,
        include_approx_vs_total_drive=include_approx_vs_total_drive,
    )
    coverage = compute_data_coverage(driver_shifts, window, as_of_date=as_of_date)
    cancellations = build_cancellation_history(
        driver_identity,
        attendance_events=attendance_events,
        swap_cancellations=swap_cancellations,
        exceptions=driver_excs,
        window=window,
    )

    shift_type = classify_driver_shift_type(
        driver_identity,
        driver_shifts,
        roster_shift_types=roster_shift_types or {},
        policy=policy,
    )

    prev_window = previous_period_window(window)
    prev_driver_shifts = tuple(
        s
        for s in filter_shifts_in_window(previous_shifts, prev_window)
        if s.driver_identity.canonical_key == driver_key
    )
    prev_prod = reduce_productivity(
        prev_driver_shifts,
        exceptions=previous_exceptions,
        policy=policy,
        window=prev_window,
    )
    prev_safety = resolve_driver_speeding(
        prev_driver_shifts,
        window=prev_window,
        driver_summary=previous_driver_summary,
    )
    deltas = compute_period_deltas(
        current_metrics={
            "avg_driving_seconds": (productivity.adjusted_avg_driving_seconds, "s"),
            "credited_drive_score_pct": (productivity.credited_drive_score_pct, "%"),
            "avg_on_duty_seconds": (productivity.avg_on_duty_seconds, "s"),
            "pooled_speeding_pct": (safety.pooled_speeding_pct, "%"),
        },
        previous_metrics={
            "avg_driving_seconds": prev_prod.adjusted_avg_driving_seconds,
            "credited_drive_score_pct": prev_prod.credited_drive_score_pct,
            "avg_on_duty_seconds": prev_prod.avg_on_duty_seconds,
            "pooled_speeding_pct": prev_safety.pooled_speeding_pct,
        },
    )

    metric_inputs = build_scorecard_metric_inputs(
        driver_identity.display_label,
        productivity,
        attendance,
        safety,
        policy=policy,
    )
    metrics_tuple = (
        metric_inputs.credited_drive_score,
        metric_inputs.on_time_pct,
        metric_inputs.pooled_speeding_pct,
        metric_inputs.target_attainment_pct,
        metric_inputs.short_shift_rate_pct,
    )

    return DriverScorecardProjection(
        driver_identity=driver_identity,
        shift_type=shift_type,
        is_active_roster=is_active_roster,
        window=window,
        productivity=productivity,
        attendance=attendance,
        safety=safety,
        coverage=coverage,
        metrics=metrics_tuple,
        period_deltas=deltas,
        shifts=driver_shifts,
        exceptions=driver_excs,
        cancellations=cancellations,
        coaching_records=tuple(coaching_records),
        review_snapshots=tuple(review_snapshots),
    )


def build_hub_overview(
    *,
    window: DateWindow,
    shifts: Sequence[SamsaraShiftRecordDTO],
    exceptions: Sequence[PerformanceExceptionDTO] = (),
    attendance_events: Sequence[VerifiedAttendanceEventDTO] = (),
    scheduled_counts_by_driver: Mapping[str, int] | None = None,
    driver_summaries_by_key: Mapping[str, SamsaraDriverSummaryDTO] | None = None,
    previous_shifts: Sequence[SamsaraShiftRecordDTO] = (),
    previous_exceptions: Sequence[PerformanceExceptionDTO] = (),
    roster_shift_types: Mapping[str, str] | None = None,
    active_driver_keys: frozenset[str] | None = None,
    shift_type_filter: str | None = None,
    policy: PerformancePolicyConfig = _DEFAULT_POLICY,
    as_of_date: date | None = None,
) -> HubOverviewProjection:
    """Computes fleet-wide Manager Hub Overview with weighted hub totals and period deltas.

    - Active roster drivers filter by `DriverProfile.shift_type` (`roster_shift_types`).
    - Archived performance-only drivers filter by `12:00` PT midpoint cutoff.
    - Hub averages are ALWAYS weighted over pooled integer-second totals (NEVER
      averaging driver averages!).
    """
    roster_map = roster_shift_types or {}
    sched_map = scheduled_counts_by_driver or {}
    summary_map = driver_summaries_by_key or {}

    in_window = filter_shifts_in_window(shifts, window)
    prev_window = previous_period_window(window)
    prev_in_window = filter_shifts_in_window(previous_shifts, prev_window)

    # Group shifts by canonical driver key.
    shifts_by_driver: dict[str, list[SamsaraShiftRecordDTO]] = defaultdict(list)
    identity_by_key: dict[str, CanonicalDriverIdentity] = {}
    for s in in_window:
        key = s.driver_identity.canonical_key
        shifts_by_driver[key].append(s)
        identity_by_key[key] = s.driver_identity

    prev_shifts_by_driver: dict[str, list[SamsaraShiftRecordDTO]] = defaultdict(list)
    prev_identity_by_key: dict[str, CanonicalDriverIdentity] = {}
    for s in prev_in_window:
        p_key = s.driver_identity.canonical_key
        prev_shifts_by_driver[p_key].append(s)
        prev_identity_by_key[p_key] = s.driver_identity

    # Include ALL previous-period drivers matching shift_type_filter (even if absent in current window).
    included_prev_shifts: list[SamsaraShiftRecordDTO] = []
    for p_key, p_shifts in prev_shifts_by_driver.items():
        p_ident = prev_identity_by_key[p_key]
        p_shift_type = classify_driver_shift_type(
            p_ident, p_shifts, roster_shift_types=roster_map, policy=policy
        )
        if shift_type_filter is not None and p_shift_type != shift_type_filter:
            continue
        included_prev_shifts.extend(p_shifts)

    rows: list[HubOverviewRowDTO] = []
    included_shifts: list[SamsaraShiftRecordDTO] = []
    active_with_activity = 0
    archived_with_activity = 0

    for driver_key in sorted(
        identity_by_key, key=lambda k: identity_by_key[k].display_label.lower()
    ):
        ident = identity_by_key[driver_key]
        d_shifts = shifts_by_driver[driver_key]
        s_type = classify_driver_shift_type(
            ident, d_shifts, roster_shift_types=roster_map, policy=policy
        )
        if shift_type_filter is not None and s_type != shift_type_filter:
            continue

        is_active = (
            (driver_key in active_driver_keys)
            if active_driver_keys is not None
            else (ident.kind is DriverIdentityKind.SCHEDULER)
        )
        if is_active:
            active_with_activity += 1
        else:
            archived_with_activity += 1

        included_shifts.extend(d_shifts)
        d_prev_shifts = prev_shifts_by_driver.get(driver_key, [])

        d_excs = tuple(
            e
            for e in exceptions
            if e.is_active
            and e.driver_identity.canonical_key == driver_key
            and window.contains(e.shift_date)
        )
        prod = reduce_productivity(
            d_shifts, exceptions=d_excs, policy=policy, window=window
        )
        safety = resolve_driver_speeding(
            d_shifts,
            window=window,
            driver_summary=summary_map.get(driver_key),
        )
        sched_n = sched_map.get(driver_key, 0)
        att = reduce_attendance(
            ident,
            total_scheduled_shifts=sched_n,
            attendance_events=attendance_events,
            exceptions=d_excs,
            window=window,
        )

        prev_prod = reduce_productivity(
            d_prev_shifts,
            exceptions=previous_exceptions,
            policy=policy,
            window=prev_window,
        )
        prev_safety = resolve_driver_speeding(d_prev_shifts, window=prev_window)
        row_deltas = compute_period_deltas(
            current_metrics={
                "avg_driving_seconds": (prod.adjusted_avg_driving_seconds, "s"),
                "credited_drive_score_pct": (prod.credited_drive_score_pct, "%"),
                "pooled_speeding_pct": (safety.pooled_speeding_pct, "%"),
            },
            previous_metrics={
                "avg_driving_seconds": prev_prod.adjusted_avg_driving_seconds,
                "credited_drive_score_pct": prev_prod.credited_drive_score_pct,
                "pooled_speeding_pct": prev_safety.pooled_speeding_pct,
            },
        )

        rows.append(
            HubOverviewRowDTO(
                driver_identity=ident,
                shift_type=s_type,
                is_active_roster=is_active,
                total_shifts=prod.total_shifts,
                raw_avg_driving_seconds=prod.raw_avg_driving_seconds,
                adjusted_avg_driving_seconds=prod.adjusted_avg_driving_seconds,
                credited_drive_score_pct=prod.credited_drive_score_pct,
                avg_on_duty_seconds=prod.avg_on_duty_seconds,
                duty_eligible_n=prod.duty_eligible_n,
                avg_break_seconds=prod.avg_break_seconds,
                pooled_speeding_pct=safety.pooled_speeding_pct,
                speeding_provenance=safety.provenance,
                on_time_pct=att.on_time_pct,
                attendance_reliability_pct=att.attendance_reliability_pct,
                target_attainment_pct=prod.adjusted_target_attainment_pct,
                short_shift_count=prod.shifts_lt_short_threshold,
                exception_count=len(d_excs),
                period_deltas=row_deltas,
            )
        )

    # Weighted hub totals over pooled integer seconds (NEVER averaging driver averages).
    hub_prod = reduce_productivity(included_shifts, policy=policy, window=window)
    hub_safety = resolve_hub_speeding(included_shifts, window=window)
    coverage = compute_data_coverage(included_shifts, window, as_of_date=as_of_date)

    prev_hub_prod = reduce_productivity(
        included_prev_shifts, policy=policy, window=prev_window
    )
    prev_hub_safety = resolve_hub_speeding(included_prev_shifts, window=prev_window)
    hub_deltas = compute_period_deltas(
        current_metrics={
            "hub_avg_driving_seconds": (hub_prod.raw_avg_driving_seconds, "s"),
            "hub_avg_on_duty_seconds": (hub_prod.avg_on_duty_seconds, "s"),
            "hub_avg_break_seconds": (hub_prod.avg_break_seconds, "s"),
            "hub_pooled_speeding_pct": (hub_safety.pooled_speeding_pct, "%"),
        },
        previous_metrics={
            "hub_avg_driving_seconds": prev_hub_prod.raw_avg_driving_seconds,
            "hub_avg_on_duty_seconds": prev_hub_prod.avg_on_duty_seconds,
            "hub_avg_break_seconds": prev_hub_prod.avg_break_seconds,
            "hub_pooled_speeding_pct": prev_hub_safety.pooled_speeding_pct,
        },
    )

    return HubOverviewProjection(
        window=window,
        rows=tuple(rows),
        coverage=coverage,
        total_active_drivers_with_activity=active_with_activity,
        total_archived_drivers_with_activity=archived_with_activity,
        total_shifts=hub_prod.total_shifts,
        hub_total_driving_seconds=hub_prod.raw_total_driving_seconds,
        hub_avg_driving_seconds=hub_prod.raw_avg_driving_seconds,
        hub_duty_eligible_n=hub_prod.duty_eligible_n,
        hub_avg_on_duty_seconds=hub_prod.avg_on_duty_seconds,
        hub_avg_break_seconds=hub_prod.avg_break_seconds,
        hub_total_speeding_seconds=hub_safety.total_speeding_seconds,
        hub_total_speed_tracked_seconds=hub_safety.total_speed_tracked_seconds,
        hub_pooled_speeding_pct=hub_safety.pooled_speeding_pct,
        hub_speeding_provenance=hub_safety.provenance,
        hub_shifts_gte_6h=hub_prod.shifts_gte_6h,
        hub_shifts_gte_target=hub_prod.shifts_gte_target,
        hub_shifts_gte_6h30_fixed=hub_prod.shifts_gte_6h30_fixed,
        hub_shifts_gte_7h=hub_prod.shifts_gte_7h,
        hub_shifts_lt_6h=hub_prod.shifts_lt_6h,
        hub_shifts_lt_4h=hub_prod.shifts_lt_4h,
        period_deltas=hub_deltas,
    )


__all__ = [
    "DEPARTURE_DELAY_MAX_SECONDS",
    "DEPARTURE_DELAY_MIN_SECONDS",
    "DEPARTURE_SEGMENT_LABEL",
    "DURATION_TOLERANCE_MINUTES",
    "PERCENT_TOLERANCE_PP",
    "PT_TZ",
    "RETURN_SEGMENT_LABEL",
    "SECONDS_4H",
    "SECONDS_6H",
    "SECONDS_6H30_FIXED",
    "SECONDS_7H",
    "SPEEDING_BRIDGE_LABEL",
    "SPEEDING_EXACT_LABEL",
    "SPEEDING_UNAVAILABLE_LABEL",
    "DailyTrendPointDTO",
    "DriverSummaryComparisonResult",
    "HubSummaryComparisonResult",
    "ShiftDrilldownRowDTO",
    "build_cancellation_history",
    "build_driver_scorecard",
    "build_driver_shift_drilldown",
    "build_hub_overview",
    "build_scorecard_metric_inputs",
    "classify_driver_shift_type",
    "classify_pt_shift_half_day",
    "compare_driver_summary",
    "compare_hub_summaries",
    "compute_covered_row_fingerprint",
    "compute_daily_trend_points",
    "compute_data_coverage",
    "compute_departure_delay",
    "compute_period_deltas",
    "evaluate_shift_departure_delays",
    "filter_shifts_in_window",
    "format_exception_reason",
    "format_seconds_hm",
    "format_speeding_provenance_label",
    "get_short_and_explained_shifts",
    "is_duty_record_incomplete",
    "match_exceptions_to_shift",
    "previous_period_window",
    "reduce_attendance",
    "reduce_productivity",
    "resolve_driver_speeding",
    "resolve_hub_speeding",
    "round_half_up_minutes",
    "round_half_up_pct",
]
