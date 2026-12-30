"""Unit tests for Task 10: Pure raw, adjusted, and credited productivity reduction."""

from __future__ import annotations

import ast
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from src.performance_engine import (
    SECONDS_4H,
    SECONDS_6H,
    SECONDS_6H30_FIXED,
    SECONDS_7H,
    classify_pt_shift_half_day,
    format_seconds_hm,
    reduce_productivity,
)
from src.performance_models import (
    CanonicalDriverIdentity,
    DateWindow,
    ExceptionExclusionFlags,
    PerformanceExceptionCategory,
    PerformanceExceptionDTO,
    PerformancePolicyConfig,
    SamsaraShiftRecordDTO,
    ShiftQualityCode,
)


def _driver(name: str = "Alice") -> CanonicalDriverIdentity:
    return CanonicalDriverIdentity.for_scheduler(name)


def _make_shift(
    *,
    driver: CanonicalDriverIdentity | None = None,
    shift_date: date = date(2026, 12, 10),
    driving_seconds: int = 23_400,
    on_duty_seconds: int | None = 27_240,
    break_seconds: int = 3_840,
    speeding_seconds: int = 60,
    speed_tracked_seconds: int | None = 22_000,
    duty_record_incomplete: bool = False,
    quality_codes: tuple[ShiftQualityCode, ...] = (),
    natural_shift_key: str = "shift-1",
    shift_record_id: int | None = None,
) -> SamsaraShiftRecordDTO:
    return SamsaraShiftRecordDTO(
        driver_identity=driver or _driver(),
        shift_date=shift_date,
        driving_seconds=driving_seconds,
        on_duty_seconds=on_duty_seconds,
        break_seconds=break_seconds,
        speeding_seconds=speeding_seconds,
        speed_tracked_seconds=speed_tracked_seconds,
        duty_record_incomplete=duty_record_incomplete,
        quality_codes=quality_codes,
        natural_shift_key=natural_shift_key,
        shift_record_id=shift_record_id,
    )


def test_engine_has_zero_forbidden_imports() -> None:
    """Engine must have ZERO streamlit, sqlalchemy, or src.samsara_csv imports."""
    source = Path("src/performance_engine.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported_modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_modules.add(node.module)

    for forbidden in ("streamlit", "sqlalchemy", "src.samsara_csv", "src.database"):
        assert not any(
            m == forbidden or m.startswith(f"{forbidden}.") for m in imported_modules
        ), f"Forbidden import detected: {forbidden}"


def test_canonical_104_99_fixture_arithmetic() -> None:
    """Reproduces the exact 104-shift / 99-duty canonical oracle distribution."""
    # Exact distribution from canonical oracle:
    # {210: 9, 314: 15, 370: 1, 375: 27, 380: 1, 395: 41, 420: 10} = 104 shifts.
    # 5 missing duty rows have drive minutes [210, 375, 375, 380, 395].
    # Complete duty = drive + 64 min; break = 64 min per shift.
    drive_minutes_list: list[int] = (
        [210] * 9
        + [314] * 15
        + [370] * 1
        + [375] * 27
        + [380] * 1
        + [395] * 41
        + [420] * 10
    )
    assert len(drive_minutes_list) == 104

    missing_duty_targets = [210, 375, 375, 380, 395]
    shifts: list[SamsaraShiftRecordDTO] = []
    base_date = date(2026, 12, 9)

    for idx, drive_min in enumerate(drive_minutes_list):
        is_missing_duty = False
        if drive_min in missing_duty_targets:
            missing_duty_targets.remove(drive_min)
            is_missing_duty = True

        shifts.append(
            _make_shift(
                driver=_driver(f"D{(idx % 18) + 1:02d}"),
                shift_date=base_date + timedelta(days=idx % 14),
                driving_seconds=drive_min * 60,
                on_duty_seconds=None if is_missing_duty else (drive_min + 64) * 60,
                break_seconds=64 * 60,
                duty_record_incomplete=is_missing_duty,
                quality_codes=(
                    (ShiftQualityCode.DUTY_LOG_INCOMPLETE,) if is_missing_duty else ()
                ),
                natural_shift_key=f"S{idx + 1:03d}",
                shift_record_id=idx + 1,
            )
        )

    # Add 2 out-of-window boundary shifts (Dec 8 and Dec 23) to verify inclusive PT filtering.
    shifts.append(
        _make_shift(
            shift_date=date(2026, 12, 8),
            driving_seconds=300 * 60,
            natural_shift_key="S105",
            shift_record_id=105,
        )
    )
    shifts.append(
        _make_shift(
            shift_date=date(2026, 12, 23),
            driving_seconds=300 * 60,
            natural_shift_key="S106",
            shift_record_id=106,
        )
    )

    window = DateWindow(start_date=date(2026, 12, 9), end_date=date(2026, 12, 22))
    res = reduce_productivity(shifts, window=window)

    assert res.total_shifts == 104
    assert res.raw_total_driving_seconds == 2_272_200
    assert format_seconds_hm(res.raw_total_driving_seconds) == "631:10"
    assert res.raw_avg_driving_seconds is not None
    assert format_seconds_hm(res.raw_avg_driving_seconds) == "06:04"

    # Duty: n=99 (5 incomplete excluded from duty ONLY, not drive/break!)
    assert res.duty_eligible_n == 99
    assert res.duty_incomplete_n == 5
    assert res.total_on_duty_seconds == 2_548_260
    assert res.avg_on_duty_seconds is not None
    assert format_seconds_hm(res.avg_on_duty_seconds) == "07:09"

    # Break: n=104
    assert res.break_n == 104
    assert res.total_break_seconds == 399_360
    assert res.avg_break_seconds is not None
    assert format_seconds_hm(res.avg_break_seconds) == "01:04"

    # Fixed thresholds
    assert res.shifts_gte_6h == 80
    assert res.shifts_gte_target == 51
    assert res.shifts_gte_6h30_fixed == 51
    assert res.shifts_gte_7h == 10
    assert res.shifts_lt_6h == 24
    assert res.shifts_lt_4h == 9
    assert res.raw_target_attainment_pct == pytest.approx(51 / 104 * 100.0)


def test_credited_drive_worked_example_and_excusal_reversal() -> None:
    """Worked example: (435m, 315m) at target 390m, then excuse 315m, then reverse."""
    drv = _driver("Alice")
    s1 = _make_shift(
        driver=drv,
        shift_date=date(2026, 12, 10),
        driving_seconds=435 * 60,
        natural_shift_key="k1",
        shift_record_id=1,
    )
    s2 = _make_shift(
        driver=drv,
        shift_date=date(2026, 12, 11),
        driving_seconds=315 * 60,
        natural_shift_key="k2",
        shift_record_id=2,
    )
    policy = PerformancePolicyConfig(driving_target_minutes=390)

    # 1. No exceptions: raw mean 375.0m, credited mean 352.5m, score 90.384615...%
    base = reduce_productivity([s1, s2], policy=policy)
    assert base.raw_avg_driving_seconds == pytest.approx(375.0 * 60)
    assert base.adjusted_avg_driving_seconds == pytest.approx(375.0 * 60)
    assert base.credited_avg_driving_seconds == pytest.approx(352.5 * 60)
    assert base.credited_drive_score_pct == pytest.approx(
        100.0 * (390 + 315) / (2 * 390)
    )
    assert round(base.credited_drive_score_pct or 0.0, 4) == 90.3846

    # 2. Excuse the 315m shift (vehicle failure)
    exc = PerformanceExceptionDTO(
        exception_id=10,
        driver_identity=drv,
        shift_date=date(2026, 12, 11),
        category=PerformanceExceptionCategory.VEHICLE_FAILURE,
        is_excused=True,
        exclusion_flags=ExceptionExclusionFlags.default_for_category(
            PerformanceExceptionCategory.VEHICLE_FAILURE
        ),
        linked_shift_record_id=2,
        is_active=True,
    )
    adj = reduce_productivity([s1, s2], exceptions=[exc], policy=policy)
    assert adj.raw_avg_driving_seconds == pytest.approx(375.0 * 60)
    assert adj.adjusted_eligible_drive_n == 1
    assert adj.adjusted_avg_driving_seconds == pytest.approx(435.0 * 60)
    assert adj.credited_avg_driving_seconds == pytest.approx(390.0 * 60)
    assert adj.credited_drive_score_pct == pytest.approx(100.0)
    assert len(adj.applied_exception_reasons) == 1
    assert "vehicle_failure" in adj.applied_exception_reasons[0]

    # 3. Excusal reversal (soft-deleted is_active=False) restores exact raw values
    reversed_exc = PerformanceExceptionDTO(
        exception_id=10,
        driver_identity=drv,
        shift_date=date(2026, 12, 11),
        category=PerformanceExceptionCategory.VEHICLE_FAILURE,
        is_excused=True,
        exclusion_flags=ExceptionExclusionFlags.default_for_category(
            PerformanceExceptionCategory.VEHICLE_FAILURE
        ),
        linked_shift_record_id=2,
        is_active=False,
    )
    rev = reduce_productivity([s1, s2], exceptions=[reversed_exc], policy=policy)
    assert rev.adjusted_eligible_drive_n == 2
    assert rev.adjusted_avg_driving_seconds == pytest.approx(375.0 * 60)
    assert rev.credited_drive_score_pct == pytest.approx(
        100.0 * (390 + 315) / (2 * 390)
    )
    assert rev.applied_exception_reasons == ()


def test_two_reasons_on_one_shift_no_double_exclusion() -> None:
    """Two active exceptions on the same shift exclude it ONCE while preserving BOTH reasons."""
    drv = _driver("Bob")
    s1 = _make_shift(
        driver=drv,
        shift_date=date(2026, 12, 10),
        driving_seconds=400 * 60,
        natural_shift_key="b1",
        shift_record_id=101,
    )
    s2 = _make_shift(
        driver=drv,
        shift_date=date(2026, 12, 11),
        driving_seconds=200 * 60,
        natural_shift_key="b2",
        shift_record_id=102,
    )
    e1 = PerformanceExceptionDTO(
        exception_id=1,
        driver_identity=drv,
        shift_date=date(2026, 12, 11),
        category=PerformanceExceptionCategory.VEHICLE_FAILURE,
        is_excused=True,
        exclusion_flags=ExceptionExclusionFlags(
            exclude_from_drive_time=True,
            exclude_from_target_rate=True,
            exclude_from_incomplete_rate=True,
        ),
        linked_shift_record_id=102,
    )
    e2 = PerformanceExceptionDTO(
        exception_id=2,
        driver_identity=drv,
        shift_date=date(2026, 12, 11),
        category=PerformanceExceptionCategory.WEATHER_INTERRUPTION,
        is_excused=True,
        exclusion_flags=ExceptionExclusionFlags(
            exclude_from_drive_time=True,
            exclude_from_target_rate=False,
            exclude_from_incomplete_rate=False,
        ),
        linked_logical_shift_key="b2",
    )

    res = reduce_productivity([s1, s2], exceptions=[e1, e2])
    assert res.total_shifts == 2
    assert res.adjusted_eligible_drive_n == 1  # Not 0! Never double-excluded.
    assert res.adjusted_target_eligible_n == 1
    assert res.adjusted_short_eligible_n == 1
    assert len(res.applied_exception_reasons) == 2
    joined = " | ".join(res.applied_exception_reasons)
    assert "vehicle_failure" in joined
    assert "weather_interruption" in joined


def test_independent_five_exclusion_flags() -> None:
    """Setting only exclude_from_target_rate excludes target rate without affecting drive or short rate."""
    drv = _driver("Cara")
    s1 = _make_shift(
        driver=drv,
        shift_date=date(2026, 12, 10),
        driving_seconds=300 * 60,  # short (<360) and misses target (390)
        natural_shift_key="c1",
        shift_record_id=201,
    )
    s2 = _make_shift(
        driver=drv,
        shift_date=date(2026, 12, 11),
        driving_seconds=400 * 60,  # meets target
        natural_shift_key="c2",
        shift_record_id=202,
    )
    exc = PerformanceExceptionDTO(
        exception_id=50,
        driver_identity=drv,
        shift_date=date(2026, 12, 10),
        category=PerformanceExceptionCategory.OTHER,
        custom_reason="Route reroute",
        is_excused=True,
        exclusion_flags=ExceptionExclusionFlags(
            exclude_from_attendance=False,
            exclude_from_punctuality=False,
            exclude_from_drive_time=False,
            exclude_from_target_rate=True,
            exclude_from_incomplete_rate=False,
        ),
        linked_shift_record_id=201,
    )

    res = reduce_productivity([s1, s2], exceptions=[exc])
    # Drive time NOT excluded (n=2)
    assert res.adjusted_eligible_drive_n == 2
    assert res.adjusted_avg_driving_seconds == pytest.approx(350 * 60)
    # Target rate IS excluded for s1 (n=1, 100%)
    assert res.adjusted_target_eligible_n == 1
    assert res.adjusted_target_attainment_pct == pytest.approx(100.0)
    assert res.raw_target_attainment_pct == pytest.approx(50.0)
    # Short shift rate NOT excluded (n=2, 50%)
    assert res.adjusted_short_eligible_n == 2
    assert res.adjusted_short_shift_rate_pct == pytest.approx(50.0)
    assert any("Route reroute" in r for r in res.applied_exception_reasons)


def test_exact_plus_minus_one_second_threshold_boundaries() -> None:
    """Tests ±1 second boundaries for 4:00, 6:00, 6:30, 7:00, and custom short threshold."""
    drv = _driver("Boundary")
    durations = [
        SECONDS_4H - 1,  # 14399: <4h, <6h
        SECONDS_4H,  # 14400: not <4h, <6h
        SECONDS_6H - 1,  # 21599: <6h
        SECONDS_6H,  # 21600: >=6h
        SECONDS_6H30_FIXED - 1,  # 23399: >=6h, not >=6:30
        SECONDS_6H30_FIXED,  # 23400: >=6h, >=6:30
        SECONDS_7H - 1,  # 25199: >=6:30, not >=7h
        SECONDS_7H,  # 25200: >=7h
    ]
    shifts = [
        _make_shift(
            driver=drv,
            shift_date=date(2026, 12, 9) + timedelta(days=i),
            driving_seconds=d,
            natural_shift_key=f"b-{i}",
        )
        for i, d in enumerate(durations)
    ]

    policy = PerformancePolicyConfig(
        driving_target_minutes=390,
        short_shift_display_minutes=300,  # 18,000s -> only 14399 & 14400 are < 300m
    )
    res = reduce_productivity(shifts, policy=policy)
    assert res.total_shifts == 8
    assert res.shifts_lt_4h == 1
    assert res.shifts_lt_6h == 3
    assert res.shifts_gte_6h == 5
    assert res.shifts_gte_6h30_fixed == 3
    assert res.shifts_gte_target == 3
    assert res.shifts_gte_7h == 1
    assert res.shifts_lt_short_threshold == 2


def test_changed_target_preserves_fixed_6h30_comparator_and_immutable_shifts() -> None:
    """Changing policy target recomputes target counts/score without mutating shifts or 6:30 comparator."""
    drv = _driver("Dana")
    shifts = [
        _make_shift(driver=drv, driving_seconds=360 * 60, natural_shift_key="d1"),
        _make_shift(driver=drv, driving_seconds=390 * 60, natural_shift_key="d2"),
        _make_shift(driver=drv, driving_seconds=420 * 60, natural_shift_key="d3"),
    ]
    res_390 = reduce_productivity(
        shifts, policy=PerformancePolicyConfig(driving_target_minutes=390)
    )
    res_420 = reduce_productivity(
        shifts, policy=PerformancePolicyConfig(driving_target_minutes=420)
    )

    assert res_390.shifts_gte_target == 2
    assert res_390.shifts_gte_6h30_fixed == 2

    # At target=420m, only 1 shift meets target, while fixed 6:30 comparator stays 2!
    assert res_420.shifts_gte_target == 1
    assert res_420.shifts_gte_6h30_fixed == 2
    assert res_420.driving_target_minutes == 420
    assert shifts[0].driving_seconds == 360 * 60


def test_zero_shift_empty_window_returns_safe_nones() -> None:
    """Empty shift sequence or non-overlapping window produces zero counts and None averages."""
    res = reduce_productivity(
        [],
        window=DateWindow(start_date=date(2026, 12, 9), end_date=date(2026, 12, 22)),
    )
    assert res.total_shifts == 0
    assert res.raw_total_driving_seconds == 0
    assert res.raw_avg_driving_seconds is None
    assert res.adjusted_eligible_drive_n == 0
    assert res.adjusted_avg_driving_seconds is None
    assert res.credited_avg_driving_seconds is None
    assert res.credited_drive_score_pct is None
    assert res.duty_eligible_n == 0
    assert res.avg_on_duty_seconds is None
    assert res.avg_break_seconds is None
    assert res.raw_target_attainment_pct is None
    assert res.adjusted_target_attainment_pct is None
    assert res.raw_short_shift_rate_pct is None
    assert res.adjusted_short_shift_rate_pct is None


def test_classify_pt_shift_half_day_boundary_fallback_and_none() -> None:
    """`classify_pt_shift_half_day` enforces strict `<` midpoint cutoff in PT with departure fallback."""
    pt_tz = ZoneInfo("America/Los_Angeles")
    morning_utc = datetime(2026, 12, 10, 11, 59, tzinfo=pt_tz).astimezone(UTC)
    noon_utc = datetime(2026, 12, 10, 12, 0, tzinfo=pt_tz).astimezone(UTC)
    afternoon_utc = datetime(2026, 12, 10, 14, 30, tzinfo=pt_tz).astimezone(UTC)

    assert classify_pt_shift_half_day(morning_utc, afternoon_utc) == "Morning"
    assert classify_pt_shift_half_day(noon_utc, None) == "Afternoon"
    assert classify_pt_shift_half_day(None, morning_utc) == "Morning"
    assert classify_pt_shift_half_day(None, afternoon_utc) == "Afternoon"
    assert classify_pt_shift_half_day(None, None) is None

    custom_policy = PerformancePolicyConfig(shift_midpoint_cutoff_time=time(13, 0))
    assert classify_pt_shift_half_day(noon_utc, None, custom_policy) == "Morning"
