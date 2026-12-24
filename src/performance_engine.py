"""Pure, deterministic Driver Performance Scorecard calculation engine (`D-014c`–`D-014g`).

This module performs integer-second reductions over frozen DTOs from
`src/performance_models.py`. It has ZERO `streamlit`, ZERO `sqlalchemy`/DB,
and ZERO `src.samsara_csv` imports.
"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import ROUND_HALF_UP, Decimal

from src.performance_models import (
    DateWindow,
    DepartureDelaySummaryDTO,
    DriverProductivitySummaryDTO,
    PerformanceExceptionCategory,
    PerformanceExceptionDTO,
    PerformancePolicyConfig,
    SamsaraShiftRecordDTO,
    ShiftQualityCode,
)

# Fixed duration thresholds in integer seconds (`D-014e`).
SECONDS_4H: int = 4 * 3600  # 14,400 s
SECONDS_6H: int = 6 * 3600  # 21,600 s
SECONDS_6H30_FIXED: int = 390 * 60  # 23,400 s (fixed CSV export comparator)
SECONDS_7H: int = 7 * 3600  # 25,200 s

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


__all__ = [
    "SECONDS_4H",
    "SECONDS_6H",
    "SECONDS_6H30_FIXED",
    "SECONDS_7H",
    "filter_shifts_in_window",
    "format_exception_reason",
    "format_seconds_hm",
    "is_duty_record_incomplete",
    "match_exceptions_to_shift",
    "reduce_productivity",
    "round_half_up_minutes",
    "round_half_up_pct",
]
