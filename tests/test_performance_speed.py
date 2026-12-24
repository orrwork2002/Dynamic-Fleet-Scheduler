"""Unit tests for Task 11: Speed provenance, CSV 1 bridge, and summary reconciliation."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest

from src.performance_engine import (
    SPEEDING_UNAVAILABLE_LABEL,
    compare_driver_summary,
    compare_hub_summaries,
    compute_covered_row_fingerprint,
    format_speeding_provenance_label,
    resolve_driver_speeding,
    resolve_hub_speeding,
    round_half_up_pct,
)
from src.performance_models import (
    CanonicalDriverIdentity,
    DateWindow,
    PreviewSeverity,
    SamsaraDriverSummaryDTO,
    SamsaraHubSummaryDTO,
    SamsaraShiftRecordDTO,
    SpeedingProvenance,
    SummaryValidationResult,
)

WINDOW_14D = DateWindow(start_date=date(2026, 12, 9), end_date=date(2026, 12, 22))


def _driver(name: str = "Alice") -> CanonicalDriverIdentity:
    return CanonicalDriverIdentity.for_scheduler(name)


def _shift(
    *,
    driver: CanonicalDriverIdentity | None = None,
    shift_date: date = date(2026, 12, 10),
    driving_seconds: int = 23_400,
    on_duty_seconds: int | None = 27_240,
    break_seconds: int = 3_840,
    speeding_seconds: int = 60,
    speed_tracked_seconds: int | None = 22_000,
    natural_shift_key: str = "s1",
    version: int = 1,
) -> SamsaraShiftRecordDTO:
    return SamsaraShiftRecordDTO(
        driver_identity=driver or _driver(),
        shift_date=shift_date,
        driving_seconds=driving_seconds,
        on_duty_seconds=on_duty_seconds,
        break_seconds=break_seconds,
        speeding_seconds=speeding_seconds,
        speed_tracked_seconds=speed_tracked_seconds,
        natural_shift_key=natural_shift_key,
        version=version,
    )


def test_exact_pooled_speed_040_vs_wrong_041_and_wrong_039() -> None:
    """Proves exact pooled 8,880 / 2,205,660 = 0.40260058...% (0.40%) vs 0.41% mean and 0.39% drive."""
    # Totals match the canonical 104-shift oracle:
    # total_drive = 2,272,200 s, total_speeding = 8,880 s, total_tracked = 2,205,660 s.
    # Unequal tracked denominators yield mean of shift % = 0.4076% -> 0.41% != pooled 0.40%.
    s1 = _shift(
        shift_date=date(2026, 12, 10),
        driving_seconds=900_000,
        speeding_seconds=3_680,
        speed_tracked_seconds=855_660,  # 0.430077%
        natural_shift_key="p1",
    )
    s2 = _shift(
        shift_date=date(2026, 12, 11),
        driving_seconds=1_372_200,
        speeding_seconds=5_200,
        speed_tracked_seconds=1_350_000,  # 0.385185%
        natural_shift_key="p2",
    )
    res = resolve_hub_speeding([s1, s2], window=WINDOW_14D)
    assert res.provenance is SpeedingProvenance.EXACT_SHIFT
    assert res.total_speeding_seconds == 8_880
    assert res.total_speed_tracked_seconds == 2_205_660
    assert res.pooled_speeding_pct == pytest.approx(8_880 / 2_205_660 * 100.0)
    assert round_half_up_pct(res.pooled_speeding_pct or 0.0, 2) == Decimal("0.40")

    # Verify falsification 1: mean of shift percentages gives 0.41%, NOT 0.40%
    wrong_mean_pct = round_half_up_pct(
        ((3_680 / 855_660 * 100.0) + (5_200 / 1_350_000 * 100.0)) / 2.0, 2
    )
    assert wrong_mean_pct == Decimal("0.41")
    assert wrong_mean_pct != Decimal("0.40")

    # Verify falsification 2: total drive denominator gives 0.39%, NOT 0.40%
    wrong_drive_pct = round_half_up_pct(8_880 / 2_272_200 * 100.0, 2)
    assert wrong_drive_pct == Decimal("0.39")
    assert wrong_drive_pct != Decimal("0.40")


def test_exact_zero_numerator_with_positive_denominator() -> None:
    """Valid 0 speeding seconds with positive tracked denominator produces exact 0.0%."""
    s1 = _shift(
        speeding_seconds=0, speed_tracked_seconds=20_000, natural_shift_key="z1"
    )
    res = resolve_driver_speeding([s1], window=WINDOW_14D)
    assert res.provenance is SpeedingProvenance.EXACT_SHIFT
    assert res.total_speeding_seconds == 0
    assert res.total_speed_tracked_seconds == 20_000
    assert res.pooled_speeding_pct == 0.0


def test_exact_first_precedence_over_csv1_bridge() -> None:
    """When shift-level tracked durations are complete, EXACT_SHIFT always beats CSV 1 bridge."""
    drv = _driver("Alice")
    s1 = _shift(
        driver=drv,
        driving_seconds=20_000,
        speeding_seconds=100,
        speed_tracked_seconds=20_000,
        natural_shift_key="e1",
    )
    fp = compute_covered_row_fingerprint([s1], WINDOW_14D)
    summary = SamsaraDriverSummaryDTO(
        source_identity_key="name:alice",
        source_driver_name="Alice",
        driver_status="Active",
        reporting_window=WINDOW_14D,
        total_shifts_worked=1,
        total_drive_seconds=20_000,
        total_speeding_seconds=100,
        pooled_speeding_pct=Decimal("0.51"),
        resolved_identity=drv,
        validation_result=SummaryValidationResult.VALIDATED,
        covered_row_fingerprint=fp,
        source_batch_id=7,
    )
    res = resolve_driver_speeding([s1], window=WINDOW_14D, driver_summary=summary)
    assert res.provenance is SpeedingProvenance.EXACT_SHIFT
    assert res.pooled_speeding_pct == pytest.approx(0.5)


def test_validated_csv1_bridge_and_invalidation_cases() -> None:
    """Tests valid CSV 1 bridge and invalidation on window, row count, total, and fingerprint drift."""
    drv = _driver("Bob")
    s1 = _shift(
        driver=drv,
        shift_date=date(2026, 12, 10),
        driving_seconds=21_600,
        speeding_seconds=120,
        speed_tracked_seconds=None,
        natural_shift_key="b1",
    )
    s2 = _shift(
        driver=drv,
        shift_date=date(2026, 12, 11),
        driving_seconds=21_600,
        speeding_seconds=60,
        speed_tracked_seconds=None,
        natural_shift_key="b2",
    )
    fp = compute_covered_row_fingerprint([s1, s2], WINDOW_14D)
    valid_summary = SamsaraDriverSummaryDTO(
        source_identity_key="name:bob",
        source_driver_name="Bob",
        driver_status="Active",
        reporting_window=WINDOW_14D,
        total_shifts_worked=2,
        total_drive_seconds=43_200,
        total_speeding_seconds=180,
        pooled_speeding_pct=Decimal("0.42"),
        pooled_speeding_precision=2,
        resolved_identity=drv,
        validation_result=SummaryValidationResult.VALIDATED,
        covered_row_fingerprint=fp,
        source_batch_id=12,
    )

    # 1. Valid bridge
    bridged = resolve_driver_speeding(
        [s1, s2], window=WINDOW_14D, driver_summary=valid_summary
    )
    assert bridged.provenance is SpeedingProvenance.VALIDATED_CSV1_BRIDGE
    assert bridged.pooled_speeding_pct == pytest.approx(0.42)
    assert bridged.source_batch_id == 12
    assert "Validated Summary (CSV 1)" in format_speeding_provenance_label(bridged)
    assert "Batch #12" in format_speeding_provenance_label(bridged)

    # 2. Invalidated when window changes by 1 day
    shifted_window = DateWindow(
        start_date=date(2026, 12, 9), end_date=date(2026, 12, 21)
    )
    inv_window = resolve_driver_speeding(
        [s1, s2], window=shifted_window, driver_summary=valid_summary
    )
    assert inv_window.provenance is SpeedingProvenance.UNAVAILABLE
    assert inv_window.pooled_speeding_pct is None
    assert format_speeding_provenance_label(inv_window) == SPEEDING_UNAVAILABLE_LABEL

    # 3. Invalidated when one row is removed
    inv_row = resolve_driver_speeding(
        [s1], window=WINDOW_14D, driver_summary=valid_summary
    )
    assert inv_row.provenance is SpeedingProvenance.UNAVAILABLE

    # 4. Invalidated when a shift is modified (version or total changed -> fingerprint mismatch)
    s2_edited = _shift(
        driver=drv,
        shift_date=date(2026, 12, 11),
        driving_seconds=21_600,
        speeding_seconds=60,
        speed_tracked_seconds=None,
        natural_shift_key="b2",
        version=2,
    )
    inv_fp = resolve_driver_speeding(
        [s1, s2_edited], window=WINDOW_14D, driver_summary=valid_summary
    )
    assert inv_fp.provenance is SpeedingProvenance.UNAVAILABLE

    # 5. Invalidated when summary is MISMATCHED
    bad_summary = SamsaraDriverSummaryDTO(
        source_identity_key="name:bob",
        source_driver_name="Bob",
        driver_status="Active",
        reporting_window=WINDOW_14D,
        total_shifts_worked=2,
        total_drive_seconds=43_200,
        total_speeding_seconds=180,
        pooled_speeding_pct=Decimal("0.42"),
        resolved_identity=drv,
        validation_result=SummaryValidationResult.MISMATCHED,
        covered_row_fingerprint=fp,
    )
    inv_status = resolve_driver_speeding(
        [s1, s2], window=WINDOW_14D, driver_summary=bad_summary
    )
    assert inv_status.provenance is SpeedingProvenance.UNAVAILABLE


def test_partial_speed_tracked_coverage_is_unavailable_with_optional_approx() -> None:
    """Partial tracked coverage (1 of 2 shifts missing) is UNAVAILABLE; optional approx stays separate."""
    drv = _driver("Cara")
    s1 = _shift(
        driver=drv,
        driving_seconds=20_000,
        speeding_seconds=100,
        speed_tracked_seconds=20_000,
        natural_shift_key="c1",
    )
    s2 = _shift(
        driver=drv,
        driving_seconds=20_000,
        speeding_seconds=100,
        speed_tracked_seconds=None,
        natural_shift_key="c2",
    )
    res = resolve_driver_speeding(
        [s1, s2], window=WINDOW_14D, include_approx_vs_total_drive=True
    )
    assert res.provenance is SpeedingProvenance.UNAVAILABLE
    assert res.pooled_speeding_pct is None
    assert res.total_speeding_seconds == 200
    assert res.approx_vs_total_drive_pct == pytest.approx(200 / 40_000 * 100.0)


@pytest.mark.parametrize(
    ("delta_min", "expected_severity", "expected_val"),
    [
        (-3, PreviewSeverity.YELLOW, SummaryValidationResult.MISMATCHED),
        (-2, PreviewSeverity.GREEN_BLUE, SummaryValidationResult.VALIDATED),
        (-1, PreviewSeverity.GREEN_BLUE, SummaryValidationResult.VALIDATED),
        (0, None, SummaryValidationResult.VALIDATED),
        (1, PreviewSeverity.GREEN_BLUE, SummaryValidationResult.VALIDATED),
        (2, PreviewSeverity.GREEN_BLUE, SummaryValidationResult.VALIDATED),
        (3, PreviewSeverity.YELLOW, SummaryValidationResult.MISMATCHED),
    ],
)
def test_duration_reconciliation_tolerance_boundaries(
    delta_min: int,
    expected_severity: PreviewSeverity | None,
    expected_val: SummaryValidationResult,
) -> None:
    """Symmetric inclusive ±2 min automatic (GREEN_BLUE), ±3 min material (YELLOW)."""
    drv = _driver("Dana")
    s1 = _shift(
        driver=drv,
        driving_seconds=390 * 60,
        speeding_seconds=60,
        speed_tracked_seconds=None,
        natural_shift_key="d1",
    )
    summary = SamsaraDriverSummaryDTO(
        source_identity_key="name:dana",
        source_driver_name="Dana",
        driver_status="Active",
        reporting_window=WINDOW_14D,
        total_shifts_worked=1,
        total_drive_seconds=(390 - delta_min) * 60,
        pooled_speeding_pct=Decimal("0.25"),
        resolved_identity=drv,
    )
    comp = compare_driver_summary(summary, [s1], window=WINDOW_14D)
    assert comp.status.validation_result is expected_val
    assert comp.status.speed_bridge_eligible is (
        expected_val is SummaryValidationResult.VALIDATED
    )
    if expected_severity is None:
        assert comp.issues == ()
    else:
        assert any(i.severity is expected_severity for i in comp.issues)
        if expected_severity is PreviewSeverity.YELLOW:
            yellow = next(
                i for i in comp.issues if i.severity is PreviewSeverity.YELLOW
            )
            assert yellow.expected_value is not None
            assert yellow.computed_value is not None
            assert yellow.delta_value == f"{delta_min:+d}"
            assert yellow.unit == "min"


@pytest.mark.parametrize(
    ("delta_pp", "expected_severity", "expected_val"),
    [
        (Decimal("-0.03"), PreviewSeverity.YELLOW, SummaryValidationResult.MISMATCHED),
        (
            Decimal("-0.02"),
            PreviewSeverity.GREEN_BLUE,
            SummaryValidationResult.VALIDATED,
        ),
        (
            Decimal("-0.01"),
            PreviewSeverity.GREEN_BLUE,
            SummaryValidationResult.VALIDATED,
        ),
        (Decimal("0.00"), None, SummaryValidationResult.VALIDATED),
        (
            Decimal("0.01"),
            PreviewSeverity.GREEN_BLUE,
            SummaryValidationResult.VALIDATED,
        ),
        (
            Decimal("0.02"),
            PreviewSeverity.GREEN_BLUE,
            SummaryValidationResult.VALIDATED,
        ),
        (Decimal("0.03"), PreviewSeverity.YELLOW, SummaryValidationResult.MISMATCHED),
    ],
)
def test_percentage_reconciliation_tolerance_boundaries(
    delta_pp: Decimal,
    expected_severity: PreviewSeverity | None,
    expected_val: SummaryValidationResult,
) -> None:
    """Symmetric inclusive ±0.02 pp automatic (GREEN_BLUE), ±0.03 pp material (YELLOW)."""
    drv = _driver("Evan")
    # Exact pooled speeding = 100 / 20_000 * 100 = 0.50%
    s1 = _shift(
        driver=drv,
        driving_seconds=20_000,
        speeding_seconds=100,
        speed_tracked_seconds=20_000,
        natural_shift_key="e1",
    )
    summary = SamsaraDriverSummaryDTO(
        source_identity_key="name:evan",
        source_driver_name="Evan",
        driver_status="Active",
        reporting_window=WINDOW_14D,
        total_shifts_worked=1,
        total_drive_seconds=20_000,
        pooled_speeding_pct=Decimal("0.50") - delta_pp,
        resolved_identity=drv,
    )
    comp = compare_driver_summary(summary, [s1], window=WINDOW_14D)
    assert comp.status.validation_result is expected_val
    if expected_severity is None:
        assert comp.issues == ()
    else:
        assert any(i.severity is expected_severity for i in comp.issues)


def test_integer_count_mismatch_invalidates_bridge_and_csv3_isolation() -> None:
    """Any integer count mismatch raises YELLOW & invalidates bridge; CSV 3 mismatch never alters CSV 1."""
    drv = _driver("Frank")
    shifts = [
        _shift(
            driver=drv,
            shift_date=date(2026, 12, 9) + timedelta(days=i),
            driving_seconds=390 * 60,
            speeding_seconds=60,
            speed_tracked_seconds=23_400,
            natural_shift_key=f"f{i}",
        )
        for i in range(2)
    ]
    bad_count_summary = SamsaraDriverSummaryDTO(
        source_identity_key="name:frank",
        source_driver_name="Frank",
        driver_status="Active",
        reporting_window=WINDOW_14D,
        total_shifts_worked=3,  # Expected 3 vs computed 2 -> exact int mismatch!
        total_drive_seconds=780 * 60,
        pooled_speeding_pct=Decimal("0.26"),
        resolved_identity=drv,
    )
    comp = compare_driver_summary(bad_count_summary, shifts, window=WINDOW_14D)
    assert comp.status.validation_result is SummaryValidationResult.MISMATCHED
    assert comp.status.speed_bridge_eligible is False
    assert any(i.code == "summary_count_mismatch" for i in comp.issues)

    # CSV 3 hub comparison with one valid row and one material mismatch
    hub_rows = [
        SamsaraHubSummaryDTO(
            metric_name="Total shifts",
            value_text="2",
            numeric_value=Decimal(2),
        ),
        SamsaraHubSummaryDTO(
            metric_name="Total drive time",
            value_text="13:05",  # +5 min mismatch vs 13:00 (780m) -> YELLOW
            duration_seconds=785 * 60,
        ),
    ]
    hub_comp = compare_hub_summaries(hub_rows, shifts, window=WINDOW_14D)
    assert (
        hub_comp.hub_summaries[0].validation_result is SummaryValidationResult.VALIDATED
    )
    assert (
        hub_comp.hub_summaries[1].validation_result
        is SummaryValidationResult.MISMATCHED
    )
    assert any(i.severity is PreviewSeverity.YELLOW for i in hub_comp.issues)


def test_hub_summary_canonical_labels_preserve_operators_and_unit_suffixes() -> None:
    """Reconciles canonical hub.csv labels including >=6:00 vs <6:00, (HH:MM), and speed-tracked duration."""
    drv = _driver("Grace")
    # 1 shift >= 7:00 (420m) and 1 shift < 4:00 (210m): total drive 630m (10:30), avg 315m (05:15)
    shifts = [
        _shift(
            driver=drv,
            shift_date=date(2026, 12, 10),
            driving_seconds=420 * 60,
            on_duty_seconds=480 * 60,
            break_seconds=60 * 60,
            speeding_seconds=60,
            speed_tracked_seconds=24_000,
            natural_shift_key="g1",
        ),
        _shift(
            driver=drv,
            shift_date=date(2026, 12, 11),
            driving_seconds=210 * 60,
            on_duty_seconds=270 * 60,
            break_seconds=60 * 60,
            speeding_seconds=60,
            speed_tracked_seconds=12_000,
            natural_shift_key="g2",
        ),
    ]
    # Total speeding = 120s (00:02), total tracked = 36,000s (10:00), pooled = 0.33%
    hub_rows = [
        SamsaraHubSummaryDTO(
            metric_name="Drivers with at least one shift in window",
            value_text="1",
            numeric_value=Decimal(1),
        ),
        SamsaraHubSummaryDTO(
            metric_name="Total shifts (shift began Dec 9-22)",
            value_text="2",
            numeric_value=Decimal(2),
        ),
        SamsaraHubSummaryDTO(
            metric_name="Total drive time (HH:MM)",
            value_text="10:30",
            duration_seconds=630 * 60,
        ),
        SamsaraHubSummaryDTO(
            metric_name="Avg drive time per shift (HH:MM)",
            value_text="05:15",
            duration_seconds=315 * 60,
        ),
        SamsaraHubSummaryDTO(
            metric_name="Avg on-duty time per shift (HH:MM)",
            value_text="06:15",
            duration_seconds=375 * 60,
        ),
        SamsaraHubSummaryDTO(
            metric_name="Avg total break time per shift (HH:MM)",
            value_text="01:00",
            duration_seconds=60 * 60,
        ),
        SamsaraHubSummaryDTO(
            metric_name="Shifts with >=6:00 driving",
            value_text="1",
            numeric_value=Decimal(1),
        ),
        SamsaraHubSummaryDTO(
            metric_name="Shifts with >=6:30 driving",
            value_text="1",
            numeric_value=Decimal(1),
        ),
        SamsaraHubSummaryDTO(
            metric_name="Shifts with >=7:00 driving",
            value_text="1",
            numeric_value=Decimal(1),
        ),
        SamsaraHubSummaryDTO(
            metric_name="Shifts with <6:00 driving",
            value_text="1",
            numeric_value=Decimal(1),
        ),
        SamsaraHubSummaryDTO(
            metric_name="Shifts with <4:00 driving",
            value_text="1",
            numeric_value=Decimal(1),
        ),
        SamsaraHubSummaryDTO(
            metric_name="Total speeding duration (HH:MM)",
            value_text="00:02",
            duration_seconds=120,
        ),
        SamsaraHubSummaryDTO(
            metric_name="Speed-tracked driving duration (HH:MM)",
            value_text="10:00",
            duration_seconds=36_000,
        ),
        SamsaraHubSummaryDTO(
            metric_name="Avg speeding percentage (pooled)",
            value_text="0.33%",
            numeric_value=Decimal("0.33"),
        ),
    ]
    comp = compare_hub_summaries(hub_rows, shifts, window=WINDOW_14D)
    assert comp.issues == ()
    assert all(
        r.validation_result is SummaryValidationResult.VALIDATED
        for r in comp.hub_summaries
    )

    # Verify >=6:00 and <6:00 do NOT collide when counts differ (2 >=6h and 0 <6h)
    two_long = [
        shifts[0],
        _shift(
            driver=drv,
            shift_date=date(2026, 12, 12),
            driving_seconds=400 * 60,
            natural_shift_key="g3",
        ),
    ]
    dist_rows = [
        SamsaraHubSummaryDTO(
            metric_name="Shifts with >=6:00 driving",
            value_text="2",
            numeric_value=Decimal(2),
        ),
        SamsaraHubSummaryDTO(
            metric_name="Shifts with <6:00 driving",
            value_text="0",
            numeric_value=Decimal(0),
        ),
    ]
    dist_comp = compare_hub_summaries(dist_rows, two_long, window=WINDOW_14D)
    assert dist_comp.issues == ()
    assert all(
        r.validation_result is SummaryValidationResult.VALIDATED
        for r in dist_comp.hub_summaries
    )
