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
    assert att.effective_scheduled_shifts == 5
    assert att.verified_worked_opportunities == 4
    assert att.on_time_pct == pytest.approx(100.0)
    assert att.attendance_reliability_pct == pytest.approx(90.0)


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
    # exclude_from_attendance=True AND exclude_from_punctuality=True -> worked/tardy
    # slot preserves effective_scheduled=5 while excluding punctuality denom to 4,
    # yielding on_time_pct == 100.0% and attendance_reliability_pct == 100.0%.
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
    assert att_ce1.effective_scheduled_shifts == 5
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


@pytest.mark.parametrize("use_explicit_slot", [True, False])
@pytest.mark.parametrize(
    (
        "exc_att",
        "exc_punc",
        "expected_eff_sched",
        "expected_vwo",
        "expected_rel",
        "expected_ot",
        "expect_reason",
    ),
    [
        # (F, F): Baseline — tardy counts in both reliability (90.0%) and on-time (80.0%).
        (False, False, 5, 5, 90.0, 80.0, False),
        # (T, F): Attendance-only — removes tardy reliability penalty (100.0%) WITHOUT
        # shrinking effective_scheduled or vwo and WITHOUT altering on_time_pct (80.0%).
        (True, False, 5, 5, 100.0, 80.0, True),
        # (F, T): Punctuality-only — removes tardy from on_time_pct (100.0%, vwo=4) WITHOUT
        # altering attendance_reliability_pct (stays 90.0%) or effective_scheduled (stays 5).
        (False, True, 5, 4, 90.0, 100.0, True),
        # (T, T): Both — removes tardy from both (rel=100.0%, ot=100.0%) while keeping
        # effective_scheduled=5 (worked/tardy slot, not an absence) and vwo=4.
        (True, True, 5, 4, 100.0, 100.0, True),
    ],
)
def test_rem06_orthogonal_2x2_matrix_on_unexcused_tardy_slot(
    use_explicit_slot: bool,
    exc_att: bool,
    exc_punc: bool,
    expected_eff_sched: int,
    expected_vwo: int,
    expected_rel: float,
    expected_ot: float,
    expect_reason: bool,
) -> None:
    """High #2 (REM-06): Full 2x2 orthogonal flag matrix on an unexcused tardy slot."""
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
        record_id=101,
    )
    exc = PerformanceExceptionDTO(
        exception_id=201,
        driver_identity=drv,
        shift_date=date(2026, 12, 10),
        category=PerformanceExceptionCategory.WEATHER_INTERRUPTION,
        is_excused=True,
        scheduled_vehicle_id="V1" if use_explicit_slot else None,
        scheduled_shift_key="AM" if use_explicit_slot else None,
        exclusion_flags=ExceptionExclusionFlags(
            exclude_from_attendance=exc_att,
            exclude_from_punctuality=exc_punc,
        ),
    )
    att = reduce_attendance(
        drv,
        total_scheduled_shifts=5,
        attendance_events=[tardy],
        exceptions=[exc],
        window=WINDOW_CUR,
    )
    assert att.total_scheduled_shifts == 5
    assert att.unexcused_tardies == 1
    assert att.excused_tardies == 0
    assert att.effective_scheduled_shifts == expected_eff_sched
    assert att.verified_worked_opportunities == expected_vwo
    assert att.attendance_reliability_pct == pytest.approx(expected_rel)
    assert att.on_time_pct == pytest.approx(expected_ot)
    expected_reasons = (
        ("2026-12-10 [weather_interruption] (excused)",) if expect_reason else ()
    )
    assert att.applied_exception_reasons == expected_reasons

    # Secondary orthogonality check with an unrelated unexcused call-out on Dec 11:
    # proves (T, T) keeps effective_scheduled=5 so rel == 80.0% (same as (T, F)),
    # rather than wrongly shrinking effective_scheduled to 4 and lowering rel to 75.0%!
    other_day_co = VerifiedAttendanceEventDTO(
        event_kind="callout",
        driver_identity=drv,
        shift_date=date(2026, 12, 11),
        is_excused=False,
        incident_category="unexcused_callout",
        scheduled_vehicle_id="V1",
        scheduled_shift_key="AM",
        record_id=102,
    )
    att_with_co = reduce_attendance(
        drv,
        total_scheduled_shifts=5,
        attendance_events=[tardy, other_day_co],
        exceptions=[exc],
        window=WINDOW_CUR,
    )
    assert att_with_co.effective_scheduled_shifts == 5
    assert att_with_co.verified_worked_opportunities == (3 if exc_punc else 4)
    assert att_with_co.attendance_reliability_pct == pytest.approx(
        80.0 if exc_att else 70.0
    )
    assert att_with_co.on_time_pct == pytest.approx(100.0 if exc_punc else 75.0)


@pytest.mark.parametrize("use_explicit_slot", [True, False])
@pytest.mark.parametrize(
    (
        "exc_att",
        "exc_punc",
        "expected_eff_sched",
        "expected_vwo",
        "expected_rel",
        "expected_ot",
        "expect_reason",
    ),
    [
        # 5 scheduled, 1 unexcused call-out on Dec 10 + 1 unexcused tardy on Dec 11:
        # Baseline: eff_sched=5, vwo=4, rel=100*(1 - 1.5/5)=70.0%, ot=100*(1 - 1/4)=75.0%.
        (False, False, 5, 4, 70.0, 75.0, False),
        # (T, F): Excuses Dec 10 call-out (eff_sched=4, vwo still 4), rel=100*(1 - 0.5/4)=87.5%, ot=75.0%.
        (True, False, 4, 4, 87.5, 75.0, True),
        # (F, T): Call-out slot is already unworked — MUST NOT double-subtract vwo or change rel/ot!
        (False, True, 5, 4, 70.0, 75.0, True),
        # (T, T): Excuses Dec 10 call-out once (eff_sched=4, vwo=4, rel=87.5%, ot=75.0%), zero double-subtraction.
        (True, True, 4, 4, 87.5, 75.0, True),
    ],
)
def test_rem06_orthogonal_2x2_matrix_on_unexcused_callout_slot(
    use_explicit_slot: bool,
    exc_att: bool,
    exc_punc: bool,
    expected_eff_sched: int,
    expected_vwo: int,
    expected_rel: float,
    expected_ot: float,
    expect_reason: bool,
) -> None:
    """High #2 (REM-06): Full 2x2 orthogonal flag matrix on an unexcused call-out slot (explicit & date-only)."""
    drv = CanonicalDriverIdentity.for_scheduler("Frank")
    unexcused_co = VerifiedAttendanceEventDTO(
        event_kind="callout",
        driver_identity=drv,
        shift_date=date(2026, 12, 10),
        is_excused=False,
        incident_category="unexcused_callout",
        scheduled_vehicle_id="V1",
        scheduled_shift_key="AM",
        record_id=301,
    )
    other_day_tardy = VerifiedAttendanceEventDTO(
        event_kind="tardiness",
        driver_identity=drv,
        shift_date=date(2026, 12, 11),
        is_excused=False,
        incident_category="unexcused_tardy",
        scheduled_vehicle_id="V1",
        scheduled_shift_key="AM",
        minutes_late=10,
        record_id=302,
    )
    exc = PerformanceExceptionDTO(
        exception_id=303,
        driver_identity=drv,
        shift_date=date(2026, 12, 10),
        category=PerformanceExceptionCategory.WEATHER_INTERRUPTION,
        is_excused=True,
        scheduled_vehicle_id="V1" if use_explicit_slot else None,
        scheduled_shift_key="AM" if use_explicit_slot else None,
        exclusion_flags=ExceptionExclusionFlags(
            exclude_from_attendance=exc_att,
            exclude_from_punctuality=exc_punc,
        ),
    )
    att = reduce_attendance(
        drv,
        total_scheduled_shifts=5,
        attendance_events=[unexcused_co, other_day_tardy],
        exceptions=[exc],
        window=WINDOW_CUR,
    )
    assert att.unexcused_absences == 1
    assert att.unexcused_tardies == 1
    assert att.effective_scheduled_shifts == expected_eff_sched
    assert att.verified_worked_opportunities == expected_vwo
    assert att.attendance_reliability_pct == pytest.approx(expected_rel)
    assert att.on_time_pct == pytest.approx(expected_ot)
    expected_reasons = (
        ("2026-12-10 [weather_interruption] (excused)",) if expect_reason else ()
    )
    assert att.applied_exception_reasons == expected_reasons


@pytest.mark.parametrize(
    (
        "use_explicit_slot",
        "exc_att",
        "exc_punc",
        "expected_eff_sched",
        "expected_vwo",
        "expected_rel",
        "expected_ot",
        "expect_reason",
    ),
    [
        # Date-only worked-shift operational exclusion (linked_shift_record_id=105 on Dec 11,
        # unexcused tardy on Dec 10): never shrinks effective_scheduled or vwo in any flag combo.
        (False, False, False, 5, 5, 90.0, 80.0, False),
        (False, True, False, 5, 5, 90.0, 80.0, True),
        (False, False, True, 5, 5, 90.0, 80.0, True),
        (False, True, True, 5, 5, 90.0, 80.0, True),
        # Explicit-slot worked-shift operational exclusion (V1 AM on Dec 11 + linked_shift_record_id=105):
        # exclude_from_attendance NEVER shrinks effective_scheduled (worked shift), while explicit
        # exclude_from_punctuality excludes that worked slot from vwo only (5 -> 4).
        (True, False, False, 5, 5, 90.0, 80.0, False),
        (True, True, False, 5, 5, 90.0, 80.0, True),
        (True, False, True, 5, 4, 90.0, 75.0, True),
        (True, True, True, 5, 4, 90.0, 75.0, True),
    ],
)
def test_rem06_orthogonal_2x2_matrix_on_worked_shift_operational_exclusion(
    use_explicit_slot: bool,
    exc_att: bool,
    exc_punc: bool,
    expected_eff_sched: int,
    expected_vwo: int,
    expected_rel: float,
    expected_ot: float,
    expect_reason: bool,
) -> None:
    """High #2 (REM-06): Full 2x2 orthogonal flag matrix on a worked-shift operational exclusion (CE2)."""
    drv = CanonicalDriverIdentity.for_scheduler("Frank")
    other_day_tardy = VerifiedAttendanceEventDTO(
        event_kind="tardiness",
        driver_identity=drv,
        shift_date=date(2026, 12, 10),
        is_excused=False,
        incident_category="unexcused_tardy",
        scheduled_vehicle_id="V1",
        scheduled_shift_key="AM",
        minutes_late=12,
        record_id=401,
    )
    exc_worked = PerformanceExceptionDTO(
        exception_id=402,
        driver_identity=drv,
        shift_date=date(2026, 12, 11),
        category=PerformanceExceptionCategory.VEHICLE_FAILURE,
        is_excused=True,
        scheduled_vehicle_id="V1" if use_explicit_slot else None,
        scheduled_shift_key="AM" if use_explicit_slot else None,
        linked_shift_record_id=105,
        linked_logical_shift_key="scheduler:frank|sid:SH-105",
        exclusion_flags=ExceptionExclusionFlags(
            exclude_from_attendance=exc_att,
            exclude_from_punctuality=exc_punc,
            exclude_from_drive_time=True,
            exclude_from_target_rate=True,
            exclude_from_incomplete_rate=True,
        ),
    )
    att = reduce_attendance(
        drv,
        total_scheduled_shifts=5,
        attendance_events=[other_day_tardy],
        exceptions=[exc_worked],
        window=WINDOW_CUR,
    )
    assert att.effective_scheduled_shifts == expected_eff_sched
    assert att.verified_worked_opportunities == expected_vwo
    assert att.attendance_reliability_pct == pytest.approx(expected_rel)
    assert att.on_time_pct == pytest.approx(expected_ot)
    expected_reasons = (
        ("2026-12-11 [vehicle_failure] (excused)",) if expect_reason else ()
    )
    assert att.applied_exception_reasons == expected_reasons


def test_rem06_worked_shift_link_same_day_tardy_does_not_leak_without_explicit_slot() -> (
    None
):
    """Date-only worked-shift link (T,F) must NOT wipe a same-day tardy's reliability penalty,
    whereas an explicit-slot worked-shift link on the tardy's exact slot DOES excuse it."""
    drv = CanonicalDriverIdentity.for_scheduler("Frank")
    same_day_tardy = VerifiedAttendanceEventDTO(
        event_kind="tardiness",
        driver_identity=drv,
        shift_date=date(2026, 12, 11),
        is_excused=False,
        incident_category="unexcused_tardy",
        scheduled_vehicle_id="V1",
        scheduled_shift_key="AM",
        minutes_late=12,
        record_id=451,
    )

    # 1. Default VEHICLE_FAILURE worked-shift link with NO scheduled slot (driver_scorecard_view.py:589 path):
    #    must NOT leak across slots to wipe same-day tardy attendance reliability penalty.
    exc_worked_no_slot = PerformanceExceptionDTO(
        exception_id=452,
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
    att_no_slot = reduce_attendance(
        drv,
        total_scheduled_shifts=5,
        attendance_events=[same_day_tardy],
        exceptions=[exc_worked_no_slot],
        window=WINDOW_CUR,
    )
    assert att_no_slot.effective_scheduled_shifts == 5
    assert att_no_slot.verified_worked_opportunities == 5
    assert att_no_slot.attendance_reliability_pct == pytest.approx(90.0)
    assert att_no_slot.on_time_pct == pytest.approx(80.0)
    assert att_no_slot.applied_exception_reasons == (
        "2026-12-11 [vehicle_failure] (excused)",
    )

    # 2. Explicit-slot worked-shift link on the exact tardy slot (V1, AM) with (T, F):
    #    excuses the tardy's attendance reliability penalty without shrinking denominators or touching on_time_pct.
    exc_worked_explicit = PerformanceExceptionDTO(
        exception_id=453,
        driver_identity=drv,
        shift_date=date(2026, 12, 11),
        category=PerformanceExceptionCategory.VEHICLE_FAILURE,
        is_excused=True,
        scheduled_vehicle_id="V1",
        scheduled_shift_key="AM",
        linked_shift_record_id=105,
        linked_logical_shift_key="scheduler:frank|sid:SH-105",
        exclusion_flags=ExceptionExclusionFlags.default_for_category(
            PerformanceExceptionCategory.VEHICLE_FAILURE
        ),
    )
    att_explicit = reduce_attendance(
        drv,
        total_scheduled_shifts=5,
        attendance_events=[same_day_tardy],
        exceptions=[exc_worked_explicit],
        window=WINDOW_CUR,
    )
    assert att_explicit.effective_scheduled_shifts == 5
    assert att_explicit.verified_worked_opportunities == 5
    assert att_explicit.attendance_reliability_pct == pytest.approx(100.0)
    assert att_explicit.on_time_pct == pytest.approx(80.0)
    assert att_explicit.applied_exception_reasons == (
        "2026-12-11 [vehicle_failure] (excused)",
    )

    # 3. Date-only attendance events (scheduled_vehicle_id=None, scheduled_shift_key=None):
    #    a date-only worked-shift link MUST still obey allow_date_only=False and NEVER
    #    match (date, None, None) == (date, None, None) to wipe a tardy or call-out.
    noslot_tardy = VerifiedAttendanceEventDTO(
        event_kind="tardiness",
        driver_identity=drv,
        shift_date=date(2026, 12, 11),
        is_excused=False,
        incident_category="unexcused_tardy",
        minutes_late=12,
        record_id=454,
    )
    att_noslot_tardy = reduce_attendance(
        drv,
        total_scheduled_shifts=5,
        attendance_events=[noslot_tardy],
        exceptions=[exc_worked_no_slot],
        window=WINDOW_CUR,
    )
    assert att_noslot_tardy.effective_scheduled_shifts == 5
    assert att_noslot_tardy.verified_worked_opportunities == 5
    assert att_noslot_tardy.attendance_reliability_pct == pytest.approx(90.0)
    assert att_noslot_tardy.on_time_pct == pytest.approx(80.0)

    noslot_callout = VerifiedAttendanceEventDTO(
        event_kind="callout",
        driver_identity=drv,
        shift_date=date(2026, 12, 11),
        is_excused=False,
        incident_category="unexcused_callout",
        record_id=455,
    )
    att_noslot_co = reduce_attendance(
        drv,
        total_scheduled_shifts=5,
        attendance_events=[noslot_callout],
        exceptions=[exc_worked_no_slot],
        window=WINDOW_CUR,
    )
    assert att_noslot_co.effective_scheduled_shifts == 5
    assert att_noslot_co.verified_worked_opportunities == 4
    assert att_noslot_co.attendance_reliability_pct == pytest.approx(80.0)
    assert att_noslot_co.on_time_pct == pytest.approx(100.0)


@pytest.mark.parametrize(
    (
        "exc_att",
        "exc_punc",
        "expected_eff_sched",
        "expected_vwo",
        "expected_rel",
        "expected_ot",
        "expect_reason",
    ),
    [
        # 5 scheduled: Dec 10 AM tardy (V1, AM) + Dec 10 PM call-out (V2, PM) + 3 clean shifts.
        # (F, F): eff_sched=5, vwo=4, rel=100*(1 - 1.5/5)=70.0%, ot=100*(1 - 1/4)=75.0%.
        (False, False, 5, 4, 70.0, 75.0, False),
        # (T, F): Excuses PM call-out & AM tardy from attendance (eff_sched=4, rel=100.0%),
        # while AM tardy remains unexcluded for punctuality (vwo=4, ot=75.0%).
        (True, False, 4, 4, 100.0, 75.0, True),
        # (F, T): PM call-out stays counted (eff_sched=5, rel=70.0%), while AM tardy IS excluded
        # from punctuality (vwo=3, ot=100.0%) — never suppressed by PM call-out!
        (False, True, 5, 3, 70.0, 100.0, True),
        # (T, T): Excuses both cleanly with strict orthogonality (eff_sched=4, vwo=3, rel=100%, ot=100%).
        (True, True, 4, 3, 100.0, 100.0, True),
    ],
)
def test_rem06_same_day_cross_shift_date_only_punctuality_not_suppressed_by_callout(
    exc_att: bool,
    exc_punc: bool,
    expected_eff_sched: int,
    expected_vwo: int,
    expected_rel: float,
    expected_ot: float,
    expect_reason: bool,
) -> None:
    """High #2 (REM-06): Same-day PM call-out never suppresses date-only AM tardy punctuality exclusion."""
    drv = CanonicalDriverIdentity.for_scheduler("Frank")
    am_tardy = VerifiedAttendanceEventDTO(
        event_kind="tardiness",
        driver_identity=drv,
        shift_date=date(2026, 12, 10),
        is_excused=False,
        incident_category="unexcused_tardy",
        scheduled_vehicle_id="V1",
        scheduled_shift_key="AM",
        minutes_late=15,
        record_id=501,
    )
    pm_callout = VerifiedAttendanceEventDTO(
        event_kind="callout",
        driver_identity=drv,
        shift_date=date(2026, 12, 10),
        is_excused=False,
        incident_category="unexcused_callout",
        scheduled_vehicle_id="V2",
        scheduled_shift_key="PM",
        record_id=502,
    )
    date_only_exc = PerformanceExceptionDTO(
        exception_id=503,
        driver_identity=drv,
        shift_date=date(2026, 12, 10),
        category=PerformanceExceptionCategory.WEATHER_INTERRUPTION,
        is_excused=True,
        exclusion_flags=ExceptionExclusionFlags(
            exclude_from_attendance=exc_att,
            exclude_from_punctuality=exc_punc,
        ),
    )
    att = reduce_attendance(
        drv,
        total_scheduled_shifts=5,
        attendance_events=[am_tardy, pm_callout],
        exceptions=[date_only_exc],
        window=WINDOW_CUR,
    )
    assert att.effective_scheduled_shifts == expected_eff_sched
    assert att.verified_worked_opportunities == expected_vwo
    assert att.attendance_reliability_pct == pytest.approx(expected_rel)
    assert att.on_time_pct == pytest.approx(expected_ot)
    expected_reasons = (
        ("2026-12-10 [weather_interruption] (excused)",) if expect_reason else ()
    )
    assert att.applied_exception_reasons == expected_reasons


def test_rem06_same_slot_callout_dedup_and_order_independence() -> None:
    """Exact same-slot call-out exclusion never double-subtracts vwo; multi-exception order is invariant."""
    drv = CanonicalDriverIdentity.for_scheduler("Frank")
    am_tardy = VerifiedAttendanceEventDTO(
        event_kind="tardiness",
        driver_identity=drv,
        shift_date=date(2026, 12, 10),
        is_excused=False,
        incident_category="unexcused_tardy",
        scheduled_vehicle_id="V1",
        scheduled_shift_key="AM",
        minutes_late=15,
        record_id=601,
    )
    pm_callout = VerifiedAttendanceEventDTO(
        event_kind="callout",
        driver_identity=drv,
        shift_date=date(2026, 12, 10),
        is_excused=False,
        incident_category="unexcused_callout",
        scheduled_vehicle_id="V2",
        scheduled_shift_key="PM",
        record_id=602,
    )

    # Explicit exception on the PM call-out slot (V2, PM) with exclude_from_punctuality=True
    # must NOT touch the AM tardy (V1, AM) and must NOT double-subtract vwo.
    pm_only_punc = PerformanceExceptionDTO(
        exception_id=603,
        driver_identity=drv,
        shift_date=date(2026, 12, 10),
        category=PerformanceExceptionCategory.WEATHER_INTERRUPTION,
        is_excused=True,
        scheduled_vehicle_id="V2",
        scheduled_shift_key="PM",
        exclusion_flags=ExceptionExclusionFlags(exclude_from_punctuality=True),
    )
    att_pm_punc = reduce_attendance(
        drv,
        total_scheduled_shifts=5,
        attendance_events=[am_tardy, pm_callout],
        exceptions=[pm_only_punc],
        window=WINDOW_CUR,
    )
    assert att_pm_punc.effective_scheduled_shifts == 5
    assert att_pm_punc.verified_worked_opportunities == 4
    assert att_pm_punc.attendance_reliability_pct == pytest.approx(70.0)
    assert att_pm_punc.on_time_pct == pytest.approx(75.0)

    # Deduplication: explicit-slot AND date-only punctuality exceptions matching the same
    # AM tardy must subtract that tardy slot from vwo only ONCE (4, not 3).
    exc_explicit = PerformanceExceptionDTO(
        exception_id=604,
        driver_identity=drv,
        shift_date=date(2026, 12, 10),
        category=PerformanceExceptionCategory.WEATHER_INTERRUPTION,
        is_excused=True,
        scheduled_vehicle_id="V1",
        scheduled_shift_key="AM",
        exclusion_flags=ExceptionExclusionFlags(exclude_from_punctuality=True),
    )
    exc_date_only = PerformanceExceptionDTO(
        exception_id=605,
        driver_identity=drv,
        shift_date=date(2026, 12, 10),
        category=PerformanceExceptionCategory.MANAGEMENT_DIRECTED,
        is_excused=True,
        exclusion_flags=ExceptionExclusionFlags(exclude_from_punctuality=True),
    )
    att_dedup = reduce_attendance(
        drv,
        total_scheduled_shifts=5,
        attendance_events=[am_tardy],
        exceptions=[exc_explicit, exc_date_only],
        window=WINDOW_CUR,
    )
    assert att_dedup.effective_scheduled_shifts == 5
    assert att_dedup.verified_worked_opportunities == 4
    assert att_dedup.on_time_pct == pytest.approx(100.0)
    assert att_dedup.attendance_reliability_pct == pytest.approx(90.0)

    # Order independence: two separate exceptions on an explicit unworked slot (no call-out/tardy)
    # splitting (T, F) and (F, T) must yield identical denominators in either order.
    exc_slot_att = PerformanceExceptionDTO(
        exception_id=606,
        driver_identity=drv,
        shift_date=date(2026, 12, 12),
        category=PerformanceExceptionCategory.WEATHER_INTERRUPTION,
        is_excused=True,
        scheduled_vehicle_id="V3",
        scheduled_shift_key="AM",
        exclusion_flags=ExceptionExclusionFlags(exclude_from_attendance=True),
    )
    exc_slot_punc = PerformanceExceptionDTO(
        exception_id=607,
        driver_identity=drv,
        shift_date=date(2026, 12, 12),
        category=PerformanceExceptionCategory.MANAGEMENT_DIRECTED,
        is_excused=True,
        scheduled_vehicle_id="V3",
        scheduled_shift_key="AM",
        exclusion_flags=ExceptionExclusionFlags(exclude_from_punctuality=True),
    )
    att_order_a = reduce_attendance(
        drv,
        total_scheduled_shifts=5,
        attendance_events=[],
        exceptions=[exc_slot_att, exc_slot_punc],
        window=WINDOW_CUR,
    )
    att_order_b = reduce_attendance(
        drv,
        total_scheduled_shifts=5,
        attendance_events=[],
        exceptions=[exc_slot_punc, exc_slot_att],
        window=WINDOW_CUR,
    )
    assert att_order_a.effective_scheduled_shifts == 4
    assert att_order_a.verified_worked_opportunities == 4
    assert att_order_b.effective_scheduled_shifts == 4
    assert att_order_b.verified_worked_opportunities == 4


def test_rem06_negative_controls_unexcused_and_non_matching_leave_metrics_untouched() -> (
    None
):
    """Negative controls: unexcused, inactive, out-of-window, other-driver, or non-matching date/shift exceptions leave all metrics untouched."""
    drv = CanonicalDriverIdentity.for_scheduler("Frank")
    other_drv = CanonicalDriverIdentity.for_scheduler("Grace")
    tardy = VerifiedAttendanceEventDTO(
        event_kind="tardiness",
        driver_identity=drv,
        shift_date=date(2026, 12, 10),
        is_excused=False,
        incident_category="unexcused_tardy",
        scheduled_vehicle_id="V1",
        scheduled_shift_key="AM",
        minutes_late=15,
        record_id=701,
    )
    callout = VerifiedAttendanceEventDTO(
        event_kind="callout",
        driver_identity=drv,
        shift_date=date(2026, 12, 11),
        is_excused=False,
        incident_category="unexcused_callout",
        scheduled_vehicle_id="V1",
        scheduled_shift_key="AM",
        record_id=702,
    )

    baseline = reduce_attendance(
        drv,
        total_scheduled_shifts=5,
        attendance_events=[tardy, callout],
        exceptions=[],
        window=WINDOW_CUR,
    )
    assert baseline.effective_scheduled_shifts == 5
    assert baseline.verified_worked_opportunities == 4
    assert baseline.attendance_reliability_pct == pytest.approx(70.0)
    assert baseline.on_time_pct == pytest.approx(75.0)
    assert baseline.applied_exception_reasons == ()

    negative_exceptions = [
        # 1. Unexcused exception on the exact tardy slot (all exclusion flags False)
        PerformanceExceptionDTO(
            exception_id=710,
            driver_identity=drv,
            shift_date=date(2026, 12, 10),
            category=PerformanceExceptionCategory.TARDINESS,
            is_excused=False,
            scheduled_vehicle_id="V1",
            scheduled_shift_key="AM",
            exclusion_flags=ExceptionExclusionFlags.default_for_category(
                PerformanceExceptionCategory.TARDINESS
            ),
        ),
        # 2. Soft-deleted (inactive) exception on the exact tardy slot with both flags True
        PerformanceExceptionDTO(
            exception_id=711,
            driver_identity=drv,
            shift_date=date(2026, 12, 10),
            category=PerformanceExceptionCategory.WEATHER_INTERRUPTION,
            is_excused=True,
            is_active=False,
            scheduled_vehicle_id="V1",
            scheduled_shift_key="AM",
            exclusion_flags=ExceptionExclusionFlags(
                exclude_from_attendance=True,
                exclude_from_punctuality=True,
            ),
        ),
        # 3. Out-of-window date exception
        PerformanceExceptionDTO(
            exception_id=712,
            driver_identity=drv,
            shift_date=date(2026, 12, 1),
            category=PerformanceExceptionCategory.WEATHER_INTERRUPTION,
            is_excused=True,
            scheduled_vehicle_id="V1",
            scheduled_shift_key="AM",
            exclusion_flags=ExceptionExclusionFlags(
                exclude_from_attendance=True,
                exclude_from_punctuality=True,
            ),
        ),
        # 4. Different driver on the exact same date & slot
        PerformanceExceptionDTO(
            exception_id=713,
            driver_identity=other_drv,
            shift_date=date(2026, 12, 10),
            category=PerformanceExceptionCategory.WEATHER_INTERRUPTION,
            is_excused=True,
            scheduled_vehicle_id="V1",
            scheduled_shift_key="AM",
            exclusion_flags=ExceptionExclusionFlags(
                exclude_from_attendance=True,
                exclude_from_punctuality=True,
            ),
        ),
        # 5. Non-matching date (date-only exception on Dec 15, no events on Dec 15)
        PerformanceExceptionDTO(
            exception_id=714,
            driver_identity=drv,
            shift_date=date(2026, 12, 15),
            category=PerformanceExceptionCategory.WEATHER_INTERRUPTION,
            is_excused=True,
            exclusion_flags=ExceptionExclusionFlags(
                exclude_from_attendance=True,
                exclude_from_punctuality=True,
            ),
        ),
        # 6. Non-matching shift on the tardy date (worked-shift link on V2 PM, attendance-only)
        PerformanceExceptionDTO(
            exception_id=715,
            driver_identity=drv,
            shift_date=date(2026, 12, 10),
            category=PerformanceExceptionCategory.VEHICLE_FAILURE,
            is_excused=True,
            scheduled_vehicle_id="V2",
            scheduled_shift_key="PM",
            linked_shift_record_id=999,
            exclusion_flags=ExceptionExclusionFlags(
                exclude_from_attendance=True,
                exclude_from_punctuality=False,
            ),
        ),
    ]

    for exc in negative_exceptions:
        res = reduce_attendance(
            drv,
            total_scheduled_shifts=5,
            attendance_events=[tardy, callout],
            exceptions=[exc],
            window=WINDOW_CUR,
        )
        assert res.total_scheduled_shifts == baseline.total_scheduled_shifts
        assert res.effective_scheduled_shifts == baseline.effective_scheduled_shifts
        assert res.unexcused_absences == baseline.unexcused_absences
        assert res.excused_absences == baseline.excused_absences
        assert res.unexcused_tardies == baseline.unexcused_tardies
        assert res.excused_tardies == baseline.excused_tardies
        assert (
            res.verified_worked_opportunities == baseline.verified_worked_opportunities
        )
        assert res.attendance_reliability_pct == pytest.approx(
            baseline.attendance_reliability_pct
        )
        assert res.on_time_pct == pytest.approx(baseline.on_time_pct)
        if exc.exception_id in (710, 711, 712, 713):
            assert res == baseline, (
                f"Exception {exc.exception_id} unexpectedly mutated baseline"
            )


def test_rem06_reverse_cross_shift_same_slot_multi_tardy_and_excused_events() -> None:
    """Locks orthogonal 2x2 semantics across reverse AM-callout/PM-tardy, same-slot co+tardy,
    multi-tardy same-day date-only, and excused tardy/callout events."""
    drv = CanonicalDriverIdentity.for_scheduler("Frank")

    # 1. Reverse cross-shift: AM call-out (V1, AM) + PM tardy (V2, PM) + date-only 2x2
    am_co = VerifiedAttendanceEventDTO(
        event_kind="callout",
        driver_identity=drv,
        shift_date=date(2026, 12, 10),
        is_excused=False,
        incident_category="unexcused_callout",
        scheduled_vehicle_id="V1",
        scheduled_shift_key="AM",
        record_id=801,
    )
    pm_tardy = VerifiedAttendanceEventDTO(
        event_kind="tardiness",
        driver_identity=drv,
        shift_date=date(2026, 12, 10),
        is_excused=False,
        incident_category="unexcused_tardy",
        scheduled_vehicle_id="V2",
        scheduled_shift_key="PM",
        minutes_late=10,
        record_id=802,
    )
    for exc_att, exc_punc, exp_eff, exp_vwo, exp_rel, exp_ot in [
        (False, False, 5, 4, 70.0, 75.0),
        (True, False, 4, 4, 100.0, 75.0),
        (False, True, 5, 3, 70.0, 100.0),
        (True, True, 4, 3, 100.0, 100.0),
    ]:
        exc = PerformanceExceptionDTO(
            exception_id=803,
            driver_identity=drv,
            shift_date=date(2026, 12, 10),
            category=PerformanceExceptionCategory.WEATHER_INTERRUPTION,
            is_excused=True,
            exclusion_flags=ExceptionExclusionFlags(
                exclude_from_attendance=exc_att,
                exclude_from_punctuality=exc_punc,
            ),
        )
        att = reduce_attendance(
            drv,
            total_scheduled_shifts=5,
            attendance_events=[am_co, pm_tardy],
            exceptions=[exc],
            window=WINDOW_CUR,
        )
        assert att.effective_scheduled_shifts == exp_eff
        assert att.verified_worked_opportunities == exp_vwo
        assert att.attendance_reliability_pct == pytest.approx(exp_rel)
        assert att.on_time_pct == pytest.approx(exp_ot)

    # 2. Same-slot call-out + tardy on (V1, AM): punctuality exclusion never double-subtracts vwo
    same_slot_tardy = VerifiedAttendanceEventDTO(
        event_kind="tardiness",
        driver_identity=drv,
        shift_date=date(2026, 12, 10),
        is_excused=False,
        incident_category="unexcused_tardy",
        scheduled_vehicle_id="V1",
        scheduled_shift_key="AM",
        minutes_late=10,
        record_id=804,
    )
    for exc_att, exc_punc, exp_eff, exp_vwo, exp_rel, exp_ot in [
        (False, False, 5, 4, 70.0, 75.0),
        (True, False, 4, 4, 100.0, 75.0),
        (False, True, 5, 4, 70.0, 100.0),
        (True, True, 4, 4, 100.0, 100.0),
    ]:
        exc = PerformanceExceptionDTO(
            exception_id=805,
            driver_identity=drv,
            shift_date=date(2026, 12, 10),
            category=PerformanceExceptionCategory.WEATHER_INTERRUPTION,
            is_excused=True,
            scheduled_vehicle_id="V1",
            scheduled_shift_key="AM",
            exclusion_flags=ExceptionExclusionFlags(
                exclude_from_attendance=exc_att,
                exclude_from_punctuality=exc_punc,
            ),
        )
        att = reduce_attendance(
            drv,
            total_scheduled_shifts=5,
            attendance_events=[am_co, same_slot_tardy],
            exceptions=[exc],
            window=WINDOW_CUR,
        )
        assert att.effective_scheduled_shifts == exp_eff
        assert att.verified_worked_opportunities == exp_vwo
        assert att.attendance_reliability_pct == pytest.approx(exp_rel)
        assert att.on_time_pct == pytest.approx(exp_ot)

    # 3. Multiple unexcused tardies on same date with date-only (F, T): removes both slots from vwo (5 -> 3)
    att_multi = reduce_attendance(
        drv,
        total_scheduled_shifts=5,
        attendance_events=[same_slot_tardy, pm_tardy],
        exceptions=[
            PerformanceExceptionDTO(
                exception_id=806,
                driver_identity=drv,
                shift_date=date(2026, 12, 10),
                category=PerformanceExceptionCategory.WEATHER_INTERRUPTION,
                is_excused=True,
                exclusion_flags=ExceptionExclusionFlags(exclude_from_punctuality=True),
            )
        ],
        window=WINDOW_CUR,
    )
    assert att_multi.effective_scheduled_shifts == 5
    assert att_multi.verified_worked_opportunities == 3
    assert att_multi.attendance_reliability_pct == pytest.approx(80.0)
    assert att_multi.on_time_pct == pytest.approx(100.0)

    # 4. Excused tardy + explicit (T, F) preserves effective_scheduled=5;
    #    excused call-out + explicit (T, T) never double-subtracts effective_scheduled or vwo.
    excused_tardy = VerifiedAttendanceEventDTO(
        event_kind="tardiness",
        driver_identity=drv,
        shift_date=date(2026, 12, 10),
        is_excused=True,
        incident_category="excused_tardy",
        scheduled_vehicle_id="V1",
        scheduled_shift_key="AM",
        minutes_late=8,
        record_id=807,
    )
    other_day_tardy = VerifiedAttendanceEventDTO(
        event_kind="tardiness",
        driver_identity=drv,
        shift_date=date(2026, 12, 11),
        is_excused=False,
        incident_category="unexcused_tardy",
        scheduled_vehicle_id="V1",
        scheduled_shift_key="AM",
        minutes_late=12,
        record_id=808,
    )
    att_excused_tardy = reduce_attendance(
        drv,
        total_scheduled_shifts=5,
        attendance_events=[excused_tardy, other_day_tardy],
        exceptions=[
            PerformanceExceptionDTO(
                exception_id=809,
                driver_identity=drv,
                shift_date=date(2026, 12, 10),
                category=PerformanceExceptionCategory.WEATHER_INTERRUPTION,
                is_excused=True,
                scheduled_vehicle_id="V1",
                scheduled_shift_key="AM",
                exclusion_flags=ExceptionExclusionFlags(exclude_from_attendance=True),
            )
        ],
        window=WINDOW_CUR,
    )
    assert att_excused_tardy.effective_scheduled_shifts == 5
    assert att_excused_tardy.verified_worked_opportunities == 5
    assert att_excused_tardy.attendance_reliability_pct == pytest.approx(90.0)
    assert att_excused_tardy.on_time_pct == pytest.approx(80.0)

    excused_co = VerifiedAttendanceEventDTO(
        event_kind="callout",
        driver_identity=drv,
        shift_date=date(2026, 12, 10),
        is_excused=True,
        incident_category="excused_sick",
        scheduled_vehicle_id="V1",
        scheduled_shift_key="AM",
        record_id=810,
    )
    att_excused_co = reduce_attendance(
        drv,
        total_scheduled_shifts=5,
        attendance_events=[excused_co, other_day_tardy],
        exceptions=[
            PerformanceExceptionDTO(
                exception_id=811,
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
        ],
        window=WINDOW_CUR,
    )
    assert att_excused_co.effective_scheduled_shifts == 4
    assert att_excused_co.verified_worked_opportunities == 4
    assert att_excused_co.attendance_reliability_pct == pytest.approx(87.5)
    assert att_excused_co.on_time_pct == pytest.approx(75.0)
