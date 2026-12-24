"""Pure, deterministic Driver Performance Scorecard calculation engine (`D-014c`–`D-014g`).

This module performs integer-second reductions over frozen DTOs from
`src/performance_models.py`. It has ZERO `streamlit`, ZERO `sqlalchemy`/DB,
and ZERO `src.samsara_csv` imports.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass, replace
from decimal import ROUND_HALF_UP, Decimal

from src.performance_models import (
    CsvFileKind,
    DateWindow,
    DepartureDelaySummaryDTO,
    DriverProductivitySummaryDTO,
    DriverSafetySummaryDTO,
    DriverValidationStatus,
    PerformanceExceptionCategory,
    PerformanceExceptionDTO,
    PerformancePolicyConfig,
    PreviewIssue,
    PreviewSeverity,
    SamsaraDriverSummaryDTO,
    SamsaraHubSummaryDTO,
    SamsaraShiftRecordDTO,
    ShiftQualityCode,
    SpeedingProvenance,
    SummaryValidationResult,
)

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
    hasher.update(f"{window.start_date.isoformat()}..{window.end_date.isoformat()}\n".encode())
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

    if eligible_n > 0 and all(s.speed_tracked_seconds is not None for s in filtered_shifts):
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


def _normalize_hub_metric_key(metric_name: str) -> str:
    """Normalizes a CSV 3 hub summary metric label for deterministic matching."""
    cleaned = "".join(
        ch if ch.isalnum() else " " for ch in metric_name.strip().lower()
    )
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
        elif norm in ("drivers with activity", "active drivers with activity"):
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
        elif norm in ("shifts 6 00", "shifts gte 6h", "shifts with 6 00 driving"):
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
        elif norm in (
            "shifts meeting 6 30 target",
            "shifts 6 30",
            "shifts gte 6h30",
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
        elif norm in (
            "shifts meeting 7 00 target",
            "shifts 7 00",
            "shifts gte 7h",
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
        elif norm in ("shifts 6 00 driving", "shifts lt 6h", "shifts under 6 00"):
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
        elif norm in ("shifts lt 4h", "shifts under 4 00"):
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
        elif norm in ("avg driving duration", "avg drive time", "avg drive time per shift") and (
            row.duration_seconds is not None
        ):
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


__all__ = [
    "DURATION_TOLERANCE_MINUTES",
    "PERCENT_TOLERANCE_PP",
    "SECONDS_4H",
    "SECONDS_6H",
    "SECONDS_6H30_FIXED",
    "SECONDS_7H",
    "SPEEDING_BRIDGE_LABEL",
    "SPEEDING_EXACT_LABEL",
    "SPEEDING_UNAVAILABLE_LABEL",
    "DriverSummaryComparisonResult",
    "HubSummaryComparisonResult",
    "compare_driver_summary",
    "compare_hub_summaries",
    "compute_covered_row_fingerprint",
    "filter_shifts_in_window",
    "format_exception_reason",
    "format_seconds_hm",
    "format_speeding_provenance_label",
    "is_duty_record_incomplete",
    "match_exceptions_to_shift",
    "reduce_productivity",
    "resolve_driver_speeding",
    "resolve_hub_speeding",
    "round_half_up_minutes",
    "round_half_up_pct",
]
