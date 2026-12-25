"""Unit tests for Task 12: Attendance, cancellations, departure delay, drill-downs, periods & Hub Overview."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from src.performance_engine import (
    DEPARTURE_SEGMENT_LABEL,
    RETURN_SEGMENT_LABEL,
    build_cancellation_history,
    build_driver_scorecard,
    build_driver_shift_drilldown,
    build_hub_overview,
    build_scorecard_metric_inputs,
    classify_driver_shift_type,
    compute_daily_trend_points,
    compute_data_coverage,
    evaluate_shift_departure_delays,
    get_short_and_explained_shifts,
    previous_period_window,
    reduce_attendance,
)
from src.performance_models import (
    CancellationEventDTO,
    CanonicalDriverIdentity,
    DateWindow,
    ExceptionExclusionFlags,
    MetricSkipReason,
    PerformanceExceptionCategory,
    PerformanceExceptionDTO,
    PerformancePolicyConfig,
    SamsaraShiftRecordDTO,
    SpeedingProvenance,
    VerifiedAttendanceEventDTO,
)

PT = ZoneInfo("America/Los_Angeles")
WINDOW_CUR = DateWindow(start_date=date(2026, 12, 9), end_date=date(2026, 12, 22))


def _pt_to_utc(d: date, hour: int, minute: int) -> datetime:
    return datetime(d.year, d.month, d.day, hour, minute, tzinfo=PT).astimezone(UTC)


def _shift(
    *,
    driver: CanonicalDriverIdentity,
    shift_date: date,
    driving_seconds: int = 23_400,
    on_duty_seconds: int | None = 27_240,
    break_seconds: int = 3_840,
    speeding_seconds: int = 60,
    speed_tracked_seconds: int | None = 22_000,
    on_duty_start_utc: datetime | None = None,
    first_drive_departure_utc: datetime | None = None,
    natural_shift_key: str = "s1",
    shift_record_id: int | None = None,
) -> SamsaraShiftRecordDTO:
    return SamsaraShiftRecordDTO(
        driver_identity=driver,
        shift_date=shift_date,
        driving_seconds=driving_seconds,
        on_duty_seconds=on_duty_seconds,
        break_seconds=break_seconds,
        speeding_seconds=speeding_seconds,
        speed_tracked_seconds=speed_tracked_seconds,
        on_duty_start_utc=on_duty_start_utc,
        first_drive_departure_utc=first_drive_departure_utc,
        natural_shift_key=natural_shift_key,
        shift_record_id=shift_record_id,
    )


def test_departure_delay_bounds_noon_cutoff_and_secondary_segments() -> None:
    """Tests [-90, +180] inclusive, -91/+181 outliers, 12:00 cutoff, and secondary segment exclusion."""
    drv = CanonicalDriverIdentity.for_scheduler("Alice")
    policy = PerformancePolicyConfig()  # AM 06:00, PM 14:30, cutoff 12:00

    # Day 10: Morning exact -90 min (04:30 PT) -> qualifies (-90.0 min)
    s_neg90 = _shift(
        driver=drv,
        shift_date=date(2026, 12, 10),
        first_drive_departure_utc=_pt_to_utc(date(2026, 12, 10), 4, 30),
        natural_shift_key="neg90",
    )
    # Day 10: Secondary morning segment at 06:30 PT -> excluded (N/A)
    s_sec = _shift(
        driver=drv,
        shift_date=date(2026, 12, 10),
        first_drive_departure_utc=_pt_to_utc(date(2026, 12, 10), 6, 30),
        natural_shift_key="sec",
    )
    # Day 11: Morning exact +180 min (09:00 PT) -> qualifies (+180.0 min)
    s_pos180 = _shift(
        driver=drv,
        shift_date=date(2026, 12, 11),
        first_drive_departure_utc=_pt_to_utc(date(2026, 12, 11), 9, 0),
        natural_shift_key="pos180",
    )
    # Day 12: Morning -91 min (04:29 PT) -> outlier (N/A)
    s_neg91 = _shift(
        driver=drv,
        shift_date=date(2026, 12, 12),
        first_drive_departure_utc=_pt_to_utc(date(2026, 12, 12), 4, 29),
        natural_shift_key="neg91",
    )
    # Day 13: Morning +181 min (09:01 PT) -> outlier (N/A)
    s_pos181 = _shift(
        driver=drv,
        shift_date=date(2026, 12, 13),
        first_drive_departure_utc=_pt_to_utc(date(2026, 12, 13), 9, 1),
        natural_shift_key="pos181",
    )
    # Day 14: Exact 12:00 noon PT start -> Afternoon class (vs 14:30 = -150 min -> outlier < -90)
    s_noon = _shift(
        driver=drv,
        shift_date=date(2026, 12, 14),
        first_drive_departure_utc=_pt_to_utc(date(2026, 12, 14), 12, 0),
        natural_shift_key="noon",
    )
    # Day 15: Afternoon 14:45 PT -> qualifies (+15.0 min)
    s_pm = _shift(
        driver=drv,
        shift_date=date(2026, 12, 15),
        first_drive_departure_utc=_pt_to_utc(date(2026, 12, 15), 14, 45),
        natural_shift_key="pm15",
    )
    # Day 16: Missing departure -> N/A
    s_missing = _shift(
        driver=drv,
        shift_date=date(2026, 12, 16),
        first_drive_departure_utc=None,
        natural_shift_key="missing",
    )

    delay_map, summary = evaluate_shift_departure_delays(
        [s_neg90, s_sec, s_pos180, s_neg91, s_pos181, s_noon, s_pm, s_missing],
        policy=policy,
        window=WINDOW_CUR,
    )
    assert delay_map["neg90"] == pytest.approx(-90.0)
    assert delay_map["sec"] is None
    assert delay_map["pos180"] == pytest.approx(180.0)
    assert delay_map["neg91"] is None
    assert delay_map["pos181"] is None
    assert delay_map["noon"] is None
    assert delay_map["pm15"] == pytest.approx(15.0)
    assert delay_map["missing"] is None

    assert summary.qualifying_n == 3
    assert summary.excluded_secondary_or_outlier_n == 5
    # (-90 + 180 + 15) / 3 = 35.0 min
    assert summary.avg_delay_minutes == pytest.approx(35.0)


def test_attendance_unknown_vs_zero_tardy_minutes_and_cancellation_requests() -> None:
    """Distinguishes None vs 0 minutes_late; swap/PTO requests never count as proven absences."""
    drv = CanonicalDriverIdentity.for_scheduler("Bob")
    events = [
        VerifiedAttendanceEventDTO(
            event_kind="callout",
            driver_identity=drv,
            shift_date=date(2026, 12, 10),
            is_excused=False,
            incident_category="unexcused_callout",
            notice_minutes=0,
            record_id=1,
        ),
        VerifiedAttendanceEventDTO(
            event_kind="tardiness",
            driver_identity=drv,
            shift_date=date(2026, 12, 11),
            is_excused=False,
            incident_category="unexcused_tardy",
            minutes_late=None,  # unknown -> excluded from avg minutes late!
            record_id=2,
        ),
        VerifiedAttendanceEventDTO(
            event_kind="tardiness",
            driver_identity=drv,
            shift_date=date(2026, 12, 12),
            is_excused=False,
            incident_category="unexcused_tardy",
            minutes_late=0,  # known 0 -> included in denominator!
            record_id=3,
        ),
        VerifiedAttendanceEventDTO(
            event_kind="tardiness",
            driver_identity=drv,
            shift_date=date(2026, 12, 13),
            is_excused=True,
            incident_category="excused_tardy",
            minutes_late=20,  # known 20 -> included in minutes_late avg, NOT unexcused penalty
            record_id=4,
        ),
    ]
    swap_reqs = [
        CancellationEventDTO(
            source_kind="time_off_request",
            driver_identity=drv,
            shift_date=date(2026, 12, 14),
            status="approved",
            is_proven_absence=False,
            source_record_id=99,
        ),
        CancellationEventDTO(
            source_kind="giveaway_request",
            driver_identity=drv,
            shift_date=date(2026, 12, 15),
            status="pending",
            is_proven_absence=False,
            source_record_id=100,
        ),
    ]
    late_cancel_exc = PerformanceExceptionDTO(
        exception_id=7,
        driver_identity=drv,
        shift_date=date(2026, 12, 16),
        category=PerformanceExceptionCategory.LATE_CANCELLATION,
        is_excused=False,
        exclusion_flags=ExceptionExclusionFlags(),
    )

    att = reduce_attendance(
        drv,
        total_scheduled_shifts=10,
        attendance_events=events,
        exceptions=[late_cancel_exc],
        swap_cancellations=swap_reqs,
        window=WINDOW_CUR,
    )
    assert att.unexcused_absences == 1
    assert att.excused_absences == 0
    assert att.unexcused_tardies == 2
    assert att.excused_tardies == 1
    assert att.effective_scheduled_shifts == 10
    assert att.verified_worked_opportunities == 9
    assert att.on_time_pct == pytest.approx(100.0 * (1.0 - 2 / 9))
    # Known tardy minutes: 0 and 20 -> n=2, total=20, avg=10.0 (None excluded!)
    assert att.known_tardy_minutes_n == 2
    assert att.total_minutes_late == 20
    assert att.avg_minutes_late == pytest.approx(10.0)

    # Cancellations merge callout + 2 swap requests + 1 late_cancellation exception = 4
    history = build_cancellation_history(
        drv,
        attendance_events=events,
        swap_cancellations=swap_reqs,
        exceptions=[late_cancel_exc],
        window=WINDOW_CUR,
    )
    assert len(history) == 4
    assert sum(1 for h in history if h.is_proven_absence) == 1
    assert att.cancellation_count == 4


def test_driver_drilldown_short_shift_prompt_and_segment_labels() -> None:
    """Flags unexplained short shifts for 1-click Add Reason / Excuse and labels drive segments."""
    drv = CanonicalDriverIdentity.for_scheduler("Cara")
    s_short_unexplained = _shift(
        driver=drv,
        shift_date=date(2026, 12, 10),
        driving_seconds=300 * 60,  # < 360m
        natural_shift_key="short-unexp",
        shift_record_id=1,
    )
    s_short_explained = _shift(
        driver=drv,
        shift_date=date(2026, 12, 11),
        driving_seconds=300 * 60,
        natural_shift_key="short-exp",
        shift_record_id=2,
    )
    s_normal = _shift(
        driver=drv,
        shift_date=date(2026, 12, 12),
        driving_seconds=400 * 60,
        natural_shift_key="normal",
        shift_record_id=3,
    )
    exc = PerformanceExceptionDTO(
        exception_id=11,
        driver_identity=drv,
        shift_date=date(2026, 12, 11),
        category=PerformanceExceptionCategory.VEHICLE_FAILURE,
        is_excused=True,
        exclusion_flags=ExceptionExclusionFlags.default_for_category(
            PerformanceExceptionCategory.VEHICLE_FAILURE
        ),
        linked_shift_record_id=2,
    )

    rows = build_driver_shift_drilldown(
        [s_normal, s_short_explained, s_short_unexplained],
        exceptions=[exc],
        window=WINDOW_CUR,
    )
    assert [r.shift.natural_shift_key for r in rows] == [
        "short-unexp",
        "short-exp",
        "normal",
    ]
    assert rows[0].needs_reason_prompt is True
    assert rows[1].needs_reason_prompt is False
    assert rows[2].is_short_shift is False
    assert rows[0].departure_label == DEPARTURE_SEGMENT_LABEL
    assert rows[0].return_label == RETURN_SEGMENT_LABEL

    flagged = get_short_and_explained_shifts(rows)
    assert [r.shift.natural_shift_key for r in flagged] == ["short-unexp", "short-exp"]


def test_hub_overview_weighted_averages_archived_cutoff_and_period_deltas() -> None:
    """Hub overview uses weighted totals (never avg of avgs), filters AM/PM, and computes equal preceding period deltas."""
    active_am = CanonicalDriverIdentity.for_scheduler("Alice")
    archived_pm = CanonicalDriverIdentity.for_archived(18, "D18 Archived")

    # Alice (roster Morning): 1 shift of 6h (21,600s)
    # D18 (archived, 15:00 PT start -> Afternoon): 3 shifts of 8h (28,800s)
    # Weighted hub mean = (21600 + 3 * 28800) / 4 = 27,000s (NOT avg of avgs = 25,200s!)
    cur_shifts = [
        _shift(
            driver=active_am,
            shift_date=date(2026, 12, 10),
            driving_seconds=21_600,
            first_drive_departure_utc=_pt_to_utc(date(2026, 12, 10), 6, 10),
            natural_shift_key="a1",
        ),
        *[
            _shift(
                driver=archived_pm,
                shift_date=date(2026, 12, 10) + timedelta(days=i),
                driving_seconds=28_800,
                first_drive_departure_utc=_pt_to_utc(
                    date(2026, 12, 10) + timedelta(days=i), 15, 0
                ),
                natural_shift_key=f"d18-{i}",
            )
            for i in range(3)
        ],
    ]
    prev_win = previous_period_window(WINDOW_CUR)
    assert prev_win == DateWindow(
        start_date=date(2026, 11, 25), end_date=date(2026, 12, 8)
    )
    prev_shifts = [
        _shift(
            driver=active_am,
            shift_date=date(2026, 12, 1),
            driving_seconds=20_000,
            natural_shift_key="a-prev",
        )
    ]

    roster_types = {"Alice": "Morning"}
    assert (
        classify_driver_shift_type(
            archived_pm, cur_shifts, roster_shift_types=roster_types
        )
        == "Afternoon"
    )

    hub_all = build_hub_overview(
        window=WINDOW_CUR,
        shifts=cur_shifts,
        previous_shifts=prev_shifts,
        roster_shift_types=roster_types,
        as_of_date=date(2026, 12, 22),
    )
    assert hub_all.total_shifts == 4
    assert hub_all.total_active_drivers_with_activity == 1
    assert hub_all.total_archived_drivers_with_activity == 1
    assert hub_all.hub_avg_driving_seconds == pytest.approx(27_000.0)
    assert hub_all.hub_avg_driving_seconds != pytest.approx(25_200.0)
    assert (
        hub_all.coverage.is_stale is True
    )  # latest shift Dec 12 vs as_of Dec 22 (>3 days)

    delta_drive = next(
        d for d in hub_all.period_deltas if d.metric_key == "hub_avg_driving_seconds"
    )
    assert delta_drive.delta_value == pytest.approx(7_000.0)

    # Filter Morning only -> includes Alice, excludes archived_pm
    hub_am = build_hub_overview(
        window=WINDOW_CUR,
        shifts=cur_shifts,
        roster_shift_types=roster_types,
        shift_type_filter="Morning",
    )
    assert hub_am.total_shifts == 1
    assert len(hub_am.rows) == 1
    assert hub_am.rows[0].driver_identity == active_am

    # Daily trend points
    trends = compute_daily_trend_points(cur_shifts, WINDOW_CUR)
    assert len(trends) == 3
    assert trends[0].shift_date == date(2026, 12, 10)
    assert trends[0].total_shifts == 2


def test_scorecard_projection_and_ranking_metric_inputs_sample_gating() -> None:
    """Emits clean ScorecardMetricInputsDTO with per-metric min_performance_shifts gating."""
    drv = CanonicalDriverIdentity.for_scheduler("Dana")
    policy = PerformancePolicyConfig(min_performance_shifts=5)
    # 4 shifts (< min 5) with missing speed_tracked -> drive INSUFFICIENT_SAMPLE, speed UNAVAILABLE
    shifts = [
        _shift(
            driver=drv,
            shift_date=date(2026, 12, 10) + timedelta(days=i),
            driving_seconds=390 * 60,
            speed_tracked_seconds=None,
            natural_shift_key=f"d-{i}",
        )
        for i in range(4)
    ]
    sc = build_driver_scorecard(
        drv,
        window=WINDOW_CUR,
        shifts=shifts,
        total_scheduled_shifts=6,
        policy=policy,
    )
    inputs = build_scorecard_metric_inputs(
        "Dana", sc.productivity, sc.attendance, sc.safety, policy=policy
    )
    assert inputs.credited_drive_score.is_eligible is False
    assert (
        inputs.credited_drive_score.skipped_reason
        is MetricSkipReason.INSUFFICIENT_SAMPLE
    )
    assert inputs.on_time_pct.is_eligible is True
    assert inputs.on_time_pct.eligible_n == 6
    assert inputs.pooled_speeding_pct.is_eligible is False
    assert inputs.pooled_speeding_pct.skipped_reason is MetricSkipReason.UNAVAILABLE
    assert sc.safety.provenance is SpeedingProvenance.UNAVAILABLE

    # Empty coverage check
    empty_cov = compute_data_coverage([], WINDOW_CUR)
    assert empty_cov.total_shifts == 0
    assert empty_cov.is_stale is True
    assert empty_cov.is_incomplete is True


def test_hub_previous_period_includes_drivers_absent_in_current_window() -> None:
    """Drivers who worked in the previous window but not the current window still contribute to prev hub averages."""
    active_cur = CanonicalDriverIdentity.for_scheduler("Alice")
    absent_cur = CanonicalDriverIdentity.for_scheduler("Evan")
    roster_types = {"Alice": "Morning", "Evan": "Morning"}

    cur_shifts = [
        _shift(
            driver=active_cur,
            shift_date=date(2026, 12, 10),
            driving_seconds=24_000,
            natural_shift_key="cur-a1",
        )
    ]
    prev_shifts = [
        _shift(
            driver=active_cur,
            shift_date=date(2026, 12, 1),
            driving_seconds=20_000,
            natural_shift_key="prev-a1",
        ),
        _shift(
            driver=absent_cur,
            shift_date=date(2026, 12, 2),
            driving_seconds=26_000,
            natural_shift_key="prev-e1",
        ),
    ]
    hub = build_hub_overview(
        window=WINDOW_CUR,
        shifts=cur_shifts,
        previous_shifts=prev_shifts,
        roster_shift_types=roster_types,
        shift_type_filter="Morning",
    )
    # Previous hub avg = (20_000 + 26_000) / 2 = 23_000s -> delta = 24_000 - 23_000 = +1_000s
    delta = next(
        d for d in hub.period_deltas if d.metric_key == "hub_avg_driving_seconds"
    )
    assert delta.previous_value == pytest.approx(23_000.0)
    assert delta.delta_value == pytest.approx(1_000.0)


def test_punctuality_exclusion_removes_matching_unexcused_tardy_from_on_time() -> None:
    """An active exclude_from_punctuality exception removes the matching unexcused tardy from on_time_pct."""
    drv = CanonicalDriverIdentity.for_scheduler("Frank")
    tardy = VerifiedAttendanceEventDTO(
        event_kind="tardiness",
        driver_identity=drv,
        shift_date=date(2026, 12, 10),
        is_excused=False,
        incident_category="unexcused_tardy",
        scheduled_vehicle_id="V1",
        scheduled_shift_key="AM",
        minutes_late=15,
        record_id=1,
    )
    exc = PerformanceExceptionDTO(
        exception_id=2,
        driver_identity=drv,
        shift_date=date(2026, 12, 10),
        category=PerformanceExceptionCategory.WEATHER_INTERRUPTION,
        is_excused=True,
        scheduled_vehicle_id="V1",
        scheduled_shift_key="AM",
        exclusion_flags=ExceptionExclusionFlags(exclude_from_punctuality=True),
    )
    att = reduce_attendance(
        drv,
        total_scheduled_shifts=5,
        attendance_events=[tardy],
        exceptions=[exc],
        window=WINDOW_CUR,
    )
    assert att.verified_worked_opportunities == 4
    assert att.on_time_pct == pytest.approx(100.0)


def test_rem06_combined_attendance_and_punctuality_excuses_tardy_and_worked_shift_preserves_denom() -> (
    None
):
    """REM-06 (44.3-H1 & 44.3-H2): CE1, CE2b, and CE2c regression tests."""
    from src.performance_engine import (
        build_scorecard_metric_inputs,
        reduce_productivity,
    )
    from src.performance_models import DriverSafetySummaryDTO, SpeedingProvenance

    drv = CanonicalDriverIdentity.for_scheduler("Frank")

    # CE1: 5 shifts + 1 unexcused tardy + WEATHER_INTERRUPTION with BOTH
    # exclude_from_attendance=True AND exclude_from_punctuality=True -> on_time_pct == 100.0%
    tardy = VerifiedAttendanceEventDTO(
        event_kind="tardiness",
        driver_identity=drv,
        shift_date=date(2026, 12, 10),
        is_excused=False,
        incident_category="unexcused_tardy",
        scheduled_vehicle_id="V1",
        scheduled_shift_key="AM",
        minutes_late=12,
        record_id=10,
    )
    exc_both = PerformanceExceptionDTO(
        exception_id=11,
        driver_identity=drv,
        shift_date=date(2026, 12, 10),
        category=PerformanceExceptionCategory.WEATHER_INTERRUPTION,
        is_excused=True,
        scheduled_vehicle_id="V1",
        scheduled_shift_key="AM",
        exclusion_flags=ExceptionExclusionFlags(
            exclude_from_attendance=True,
            exclude_from_punctuality=True,
        ),
    )
    att_ce1 = reduce_attendance(
        drv,
        total_scheduled_shifts=5,
        attendance_events=[tardy],
        exceptions=[exc_both],
        window=WINDOW_CUR,
    )
    assert att_ce1.effective_scheduled_shifts == 4
    assert att_ce1.verified_worked_opportunities == 4
    assert att_ce1.on_time_pct == pytest.approx(100.0)
    assert att_ce1.attendance_reliability_pct == pytest.approx(100.0)

    # CE2b: 5 punctual shifts + 1 worked-shift VEHICLE_FAILURE default excuse
    # (linked_shift_record_id=105, exclude_from_attendance=True) -> stays eligible (n=5)
    exc_worked = PerformanceExceptionDTO(
        exception_id=12,
        driver_identity=drv,
        shift_date=date(2026, 12, 11),
        category=PerformanceExceptionCategory.VEHICLE_FAILURE,
        is_excused=True,
        linked_shift_record_id=105,
        linked_logical_shift_key="scheduler:frank|sid:SH-105",
        exclusion_flags=ExceptionExclusionFlags.default_for_category(
            PerformanceExceptionCategory.VEHICLE_FAILURE
        ),
    )
    assert exc_worked.exclusion_flags.exclude_from_attendance is True
    att_ce2b = reduce_attendance(
        drv,
        total_scheduled_shifts=5,
        attendance_events=[],
        exceptions=[exc_worked],
        window=WINDOW_CUR,
    )
    assert att_ce2b.effective_scheduled_shifts == 5
    assert att_ce2b.verified_worked_opportunities == 5
    assert att_ce2b.on_time_pct == pytest.approx(100.0)
    prod_dummy = reduce_productivity([], exceptions=[], window=WINDOW_CUR)
    safety_dummy = DriverSafetySummaryDTO(
        total_speeding_seconds=0,
        total_speed_tracked_seconds=None,
        pooled_speeding_pct=None,
        provenance=SpeedingProvenance.UNAVAILABLE,
        eligible_n=0,
    )
    inputs_ce2b = build_scorecard_metric_inputs(
        "Frank",
        productivity=prod_dummy,
        attendance=att_ce2b,
        safety=safety_dummy,
    )
    assert inputs_ce2b.on_time_pct.is_eligible is True
    assert inputs_ce2b.on_time_pct.eligible_n == 5

    # CE2c (i): Excused call-out + date-level exclude_from_attendance -> zero double subtraction
    excused_co = VerifiedAttendanceEventDTO(
        event_kind="callout",
        driver_identity=drv,
        shift_date=date(2026, 12, 12),
        is_excused=True,
        incident_category="excused_sick",
        scheduled_vehicle_id="101",
        scheduled_shift_key="Morning",
        record_id=20,
    )
    exc_date_att = PerformanceExceptionDTO(
        exception_id=21,
        driver_identity=drv,
        shift_date=date(2026, 12, 12),
        category=PerformanceExceptionCategory.WEATHER_INTERRUPTION,
        is_excused=True,
        exclusion_flags=ExceptionExclusionFlags(exclude_from_attendance=True),
    )
    att_ce2c_excused = reduce_attendance(
        drv,
        total_scheduled_shifts=5,
        attendance_events=[excused_co],
        exceptions=[exc_date_att],
        window=WINDOW_CUR,
    )
    assert att_ce2c_excused.effective_scheduled_shifts == 4
    assert att_ce2c_excused.verified_worked_opportunities == 4

    # CE2c (ii): Unexcused call-out + matching exclude_from_attendance -> excused cleanly
    unexcused_co = VerifiedAttendanceEventDTO(
        event_kind="callout",
        driver_identity=drv,
        shift_date=date(2026, 12, 12),
        is_excused=False,
        incident_category="unexcused_callout",
        scheduled_vehicle_id="101",
        scheduled_shift_key="Morning",
        record_id=22,
    )
    att_ce2c_unexcused = reduce_attendance(
        drv,
        total_scheduled_shifts=5,
        attendance_events=[unexcused_co],
        exceptions=[exc_date_att],
        window=WINDOW_CUR,
    )
    assert att_ce2c_unexcused.effective_scheduled_shifts == 4
    assert att_ce2c_unexcused.verified_worked_opportunities == 4
    assert att_ce2c_unexcused.attendance_reliability_pct == pytest.approx(100.0)
