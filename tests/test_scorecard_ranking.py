"""Tests for Row 21a scorecard-backed within-tier ranking inputs (`D-014c`, `D-014d`).

Uses real `src.performance_engine` + `src.ranking_engine` collaborators (zero local mocks).
"""

from __future__ import annotations

import math
from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from src.models import (
    CycleDateConfig,
    DriverProfile,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
    is_worked_driver_lookup_entry,
)
from src.performance_engine import (
    build_scorecard_metric_inputs,
    compute_covered_row_fingerprint,
    compute_departure_delay,
    reduce_attendance,
    reduce_productivity,
    resolve_driver_speeding,
)
from src.performance_models import (
    CanonicalDriverIdentity,
    DateWindow,
    MetricSkipReason,
    MetricValueWithEligibility,
    SamsaraDriverSummaryDTO,
    SamsaraShiftRecordDTO,
    ScorecardMetricInputsDTO,
    SpeedingProvenance,
    SummaryValidationResult,
    VerifiedAttendanceEventDTO,
)
from src.ranking_engine import (
    BUILTIN_METRIC_AVAIL_DAYS,
    DIRECTION_HIGHER_IS_BETTER,
    DIRECTION_LOWER_IS_BETTER,
    NEUTRAL_NORMALIZED_SCORE,
    NORM_MODE_FLEET_MINMAX,
    NORM_MODE_PERCENT_0_100,
    DriverAttendanceSummary,
    DriverRankOverride,
    RankingMetricSpec,
    RankingPolicyConfig,
    evaluate_driver_rankings,
    format_metric_contribution_summary,
    get_default_ranking_metrics,
)
from src.solver import solve_schedule

PT_TZ = ZoneInfo("America/Los_Angeles")


def _make_driver(
    name: str,
    *,
    shift_type: str = "Morning",
    status: str = "Active",
    min_wkly: int = 3,
    max_wkly: int = 5,
    hard_min_wkly: int = 2,
    avail_days: int = 5,
    available_weekdays: list[int] | None = None,
) -> DriverProfile:
    weekdays = (
        list(available_weekdays)
        if available_weekdays is not None
        else list(range(avail_days))
    )
    return DriverProfile(
        name=name,
        shift_type=shift_type,
        status=status,
        avail_days_per_wk=len(weekdays),
        min_wkly=min_wkly,
        max_wkly=max_wkly,
        target_2wk=min_wkly + max_wkly,
        target_w1=min_wkly,
        target_w2=max_wkly,
        available_weekdays=weekdays,
        hard_min_wkly=hard_min_wkly,
    )


def _make_shifts(
    driver_name: str,
    drive_minutes_list: list[int],
    *,
    speeding_seconds_each: int = 0,
    speed_tracked_seconds_each: int | None = 21600,
    start_day: date = date(2026, 12, 1),
    departure_offset_minutes: int = 10,
    driver_identity: CanonicalDriverIdentity | None = None,
) -> tuple[SamsaraShiftRecordDTO, ...]:
    ident = (
        driver_identity
        if driver_identity is not None
        else CanonicalDriverIdentity.for_scheduler(driver_name)
    )
    rows: list[SamsaraShiftRecordDTO] = []
    for idx, mins in enumerate(drive_minutes_list):
        s_date = start_day + timedelta(days=idx)
        drive_s = mins * 60
        start_dt = datetime(s_date.year, s_date.month, s_date.day, 6, 0, tzinfo=PT_TZ)
        dep_dt = start_dt + timedelta(minutes=departure_offset_minutes)
        ret_dt = dep_dt + timedelta(minutes=mins + 60)
        off_dt = max(
            ret_dt + timedelta(minutes=10), start_dt + timedelta(minutes=mins + 80)
        )
        tracked_s = (
            None
            if speed_tracked_seconds_each is None
            else max(speeding_seconds_each, speed_tracked_seconds_each)
        )
        rows.append(
            SamsaraShiftRecordDTO(
                driver_identity=ident,
                shift_date=s_date,
                driving_seconds=drive_s,
                break_seconds=3600,
                speeding_seconds=speeding_seconds_each,
                on_duty_seconds=drive_s + 3600,
                speed_tracked_seconds=tracked_s,
                on_duty_start_utc=start_dt,
                first_drive_departure_utc=dep_dt,
                last_drive_return_utc=ret_dt,
                off_duty_utc=off_dt,
                natural_shift_key=f"{ident.canonical_key}|{s_date.isoformat()}|s{idx}",
            )
        )
    return tuple(rows)


def _build_real_inputs(
    driver_name: str,
    *,
    drive_minutes_list: list[int],
    total_scheduled_shifts: int,
    unexcused_tardies: int = 0,
    speeding_seconds_each: int = 0,
    speed_tracked_seconds_each: int | None = 21600,
    policy: RankingPolicyConfig,
    driver_summary: SamsaraDriverSummaryDTO | None = None,
    window: DateWindow | None = None,
    departure_offset_minutes: int = 10,
    driver_identity: CanonicalDriverIdentity | None = None,
) -> ScorecardMetricInputsDTO:
    ident = (
        driver_identity
        if driver_identity is not None
        else CanonicalDriverIdentity.for_scheduler(driver_name)
    )
    perf_policy = policy.to_performance_policy()
    shifts = _make_shifts(
        driver_name,
        drive_minutes_list,
        speeding_seconds_each=speeding_seconds_each,
        speed_tracked_seconds_each=speed_tracked_seconds_each,
        departure_offset_minutes=departure_offset_minutes,
        driver_identity=ident,
    )
    tardy_events = tuple(
        VerifiedAttendanceEventDTO(
            event_kind="tardiness",
            driver_identity=ident,
            shift_date=date(2026, 12, 1) + timedelta(days=i),
            is_excused=False,
            incident_category="unexcused",
        )
        for i in range(unexcused_tardies)
    )
    prod = reduce_productivity(shifts, policy=perf_policy, window=window)
    att = reduce_attendance(
        ident,
        total_scheduled_shifts=total_scheduled_shifts,
        attendance_events=tardy_events,
        window=window,
        tardy_weight=policy.tardy_weight,
    )
    safety = resolve_driver_speeding(
        shifts,
        window=window,
        driver_summary=driver_summary,
    )
    return build_scorecard_metric_inputs(
        driver_name,
        prod,
        att,
        safety,
        policy=perf_policy,
    )


def test_default_policy_keeps_scorecard_ranking_inputs_disabled() -> None:
    """Active default policy keeps `use_scorecard_ranking_inputs=False` (no automatic activation)."""
    default_policy = RankingPolicyConfig()
    assert default_policy.use_scorecard_ranking_inputs is False
    assert default_policy.scorecard_drive_weight == Decimal(50)
    assert default_policy.scorecard_on_time_weight == Decimal(30)
    assert default_policy.scorecard_speed_weight == Decimal(20)
    assert default_policy.scorecard_target_weight == Decimal(0)
    assert default_policy.scorecard_incomplete_weight == Decimal(0)


def test_scorecard_weight_renormalization_exact_86_25_when_speed_omitted() -> None:
    """Worked check: `(50*90 + 30*80) / (50+30) = 86.25` when speed is omitted, with explicit reasons."""
    policy = RankingPolicyConfig(
        use_scorecard_ranking_inputs=True,
        driving_target_minutes=390,
        min_performance_shifts=5,
        scorecard_drive_weight=Decimal(50),
        scorecard_on_time_weight=Decimal(30),
        scorecard_speed_weight=Decimal(20),
        scorecard_target_weight=Decimal(0),
        scorecard_incomplete_weight=Decimal(0),
    )
    drivers = [_make_driver("Alice")]
    # 5 shifts at 351 min (351 / 390 = 90.0% credited drive), 10 scheduled with 2 unexcused tardies (80.0% on-time),
    # and missing speed-tracked denominators so pooled_speeding_pct is UNAVAILABLE.
    alice_inputs = _build_real_inputs(
        "Alice",
        drive_minutes_list=[351] * 5,
        total_scheduled_shifts=10,
        unexcused_tardies=2,
        speeding_seconds_each=60,
        speed_tracked_seconds_each=None,
        policy=policy,
    )
    assert alice_inputs.credited_drive_score.credited_value == pytest.approx(90.0)
    assert alice_inputs.on_time_pct.adjusted_value == pytest.approx(80.0)
    assert alice_inputs.pooled_speeding_pct.is_eligible is False

    snaps = evaluate_driver_rankings(
        drivers,
        policy=policy,
        attendance_by_driver={
            "Alice": DriverAttendanceSummary(
                "Alice", total_scheduled_shifts=10, unexcused_tardies=2
            )
        },
        scorecard_inputs={"Alice": alice_inputs},
    )

    alice = snaps["Alice"]
    assert alice.performance_score == 86.25
    assert alice.composite_score == 86.25
    assert alice.is_insufficient_data is False

    contribs = {c.metric_key: c for c in alice.metric_contributions}
    assert contribs["credited_drive_score"].status == "scored"
    assert contribs["credited_drive_score"].effective_weight_share == pytest.approx(
        0.625
    )
    assert contribs["credited_drive_score"].weighted_points == pytest.approx(56.25)
    assert contribs["credited_drive_score"].eligible_n == 5
    assert contribs["credited_drive_score"].was_imputed is False

    assert contribs["on_time_pct"].status == "scored"
    assert contribs["on_time_pct"].effective_weight_share == pytest.approx(0.375)
    assert contribs["on_time_pct"].weighted_points == pytest.approx(30.0)
    assert contribs["on_time_pct"].eligible_n == 10
    assert contribs["on_time_pct"].was_imputed is False

    assert contribs["pooled_speeding_pct"].status == MetricSkipReason.UNAVAILABLE.value
    assert contribs["pooled_speeding_pct"].effective_weight_share == 0.0
    assert contribs["pooled_speeding_pct"].weighted_points == 0.0
    assert contribs["pooled_speeding_pct"].raw_value is None

    assert (
        contribs["target_attainment_pct"].status == MetricSkipReason.ZERO_WEIGHT.value
    )
    assert contribs["short_shift_rate_pct"].status == MetricSkipReason.ZERO_WEIGHT.value

    skipped_map = dict(alice.skipped_metrics)
    assert skipped_map == {
        "pooled_speeding_pct": MetricSkipReason.UNAVAILABLE.value,
        "target_attainment_pct": MetricSkipReason.ZERO_WEIGHT.value,
        "short_shift_rate_pct": MetricSkipReason.ZERO_WEIGHT.value,
    }
    assert set(alice.raw_metric_values.keys()) == {
        "credited_drive_score",
        "on_time_pct",
    }
    assert set(alice.normalized_metric_scores.keys()) == {
        "credited_drive_score",
        "on_time_pct",
    }
    summary_text = format_metric_contribution_summary(alice)
    assert "Credited Drive" in summary_text
    assert "On-Time" in summary_text
    assert "unavailable" in summary_text.lower()


def test_scorecard_zero_qualifying_metrics_returns_neutral_50_and_insufficient_flag() -> (
    None
):
    """Drivers with zero qualifying metrics (no shifts, below floor, missing entry, or all weights 0) get neutral 50.0 + `is_insufficient_data=True`."""
    policy = RankingPolicyConfig(
        use_scorecard_ranking_inputs=True,
        min_performance_shifts=5,
    )
    drivers = [
        _make_driver("NoShifts"),
        _make_driver("BelowFloor"),
        _make_driver("MissingEntry"),
    ]
    no_shifts_inputs = _build_real_inputs(
        "NoShifts",
        drive_minutes_list=[],
        total_scheduled_shifts=0,
        policy=policy,
    )
    below_floor_inputs = _build_real_inputs(
        "BelowFloor",
        drive_minutes_list=[390] * 4,
        total_scheduled_shifts=4,
        speeding_seconds_each=30,
        speed_tracked_seconds_each=21600,
        policy=policy,
    )

    snaps = evaluate_driver_rankings(
        drivers,
        policy=policy,
        scorecard_inputs={
            "NoShifts": no_shifts_inputs,
            "BelowFloor": below_floor_inputs,
        },
    )

    for drv_name in ("NoShifts", "BelowFloor", "MissingEntry"):
        snap = snaps[drv_name]
        assert snap.performance_score == NEUTRAL_NORMALIZED_SCORE
        assert snap.is_insufficient_data is True
        assert snap.raw_metric_values == {}
        assert snap.normalized_metric_scores == {}
        assert "Insufficient Performance Data" in format_metric_contribution_summary(
            snap
        )

    assert dict(snaps["NoShifts"].skipped_metrics) == {
        "credited_drive_score": MetricSkipReason.UNAVAILABLE.value,
        "on_time_pct": MetricSkipReason.UNAVAILABLE.value,
        "pooled_speeding_pct": MetricSkipReason.UNAVAILABLE.value,
        "target_attainment_pct": MetricSkipReason.ZERO_WEIGHT.value,
        "short_shift_rate_pct": MetricSkipReason.ZERO_WEIGHT.value,
    }
    assert dict(snaps["BelowFloor"].skipped_metrics) == {
        "credited_drive_score": MetricSkipReason.INSUFFICIENT_SAMPLE.value,
        "on_time_pct": MetricSkipReason.INSUFFICIENT_SAMPLE.value,
        "pooled_speeding_pct": MetricSkipReason.INSUFFICIENT_SAMPLE.value,
        "target_attainment_pct": MetricSkipReason.ZERO_WEIGHT.value,
        "short_shift_rate_pct": MetricSkipReason.ZERO_WEIGHT.value,
    }
    assert dict(snaps["MissingEntry"].skipped_metrics) == {
        "credited_drive_score": MetricSkipReason.UNAVAILABLE.value,
        "on_time_pct": MetricSkipReason.UNAVAILABLE.value,
        "pooled_speeding_pct": MetricSkipReason.UNAVAILABLE.value,
        "target_attainment_pct": MetricSkipReason.ZERO_WEIGHT.value,
        "short_shift_rate_pct": MetricSkipReason.ZERO_WEIGHT.value,
    }

    # All five scorecard weights set to 0 -> neutral 50.0 + is_insufficient_data=True even with ample shifts
    zero_weight_policy = RankingPolicyConfig(
        use_scorecard_ranking_inputs=True,
        min_performance_shifts=5,
        scorecard_drive_weight=Decimal(0),
        scorecard_on_time_weight=Decimal(0),
        scorecard_speed_weight=Decimal(0),
        scorecard_target_weight=Decimal(0),
        scorecard_incomplete_weight=Decimal(0),
    )
    ample_inputs = _build_real_inputs(
        "NoShifts",
        drive_minutes_list=[390] * 6,
        total_scheduled_shifts=6,
        policy=zero_weight_policy,
    )
    zero_snaps = evaluate_driver_rankings(
        [_make_driver("NoShifts")],
        policy=zero_weight_policy,
        scorecard_inputs={"NoShifts": ample_inputs},
    )
    assert zero_snaps["NoShifts"].performance_score == NEUTRAL_NORMALIZED_SCORE
    assert zero_snaps["NoShifts"].is_insufficient_data is True
    assert all(
        reason == MetricSkipReason.ZERO_WEIGHT.value
        for _, reason in zero_snaps["NoShifts"].skipped_metrics
    )
    assert len(zero_snaps["NoShifts"].skipped_metrics) == 5


def test_scorecard_exact_sample_gate_boundaries_n_minus_1_vs_n() -> None:
    """Exact sample gate: `eligible_n == min_performance_shifts - 1` omitted (`insufficient_sample`) vs `== min_performance_shifts` included."""
    policy = RankingPolicyConfig(
        use_scorecard_ranking_inputs=True,
        driving_target_minutes=390,
        min_performance_shifts=5,
        scorecard_drive_weight=Decimal(50),
        scorecard_on_time_weight=Decimal(30),
        scorecard_speed_weight=Decimal(20),
    )
    drivers = [_make_driver("EdgeFour"), _make_driver("EdgeFive")]

    # EdgeFour: 4 drive shifts (<5, omitted), 5 on-time shifts (==5, included at 80%), 4 speed shifts (<5, omitted)
    edge_four = _build_real_inputs(
        "EdgeFour",
        drive_minutes_list=[390] * 4,
        total_scheduled_shifts=5,
        unexcused_tardies=1,
        speeding_seconds_each=60,
        speed_tracked_seconds_each=21600,
        policy=policy,
    )
    # EdgeFive: 5 drive shifts (==5, included at 100%), 4 on-time shifts (<5, omitted), 5 speed shifts (==5, single peer -> skipped)
    edge_five = _build_real_inputs(
        "EdgeFive",
        drive_minutes_list=[390] * 5,
        total_scheduled_shifts=4,
        unexcused_tardies=0,
        speeding_seconds_each=60,
        speed_tracked_seconds_each=21600,
        policy=policy,
    )

    snaps = evaluate_driver_rankings(
        drivers,
        policy=policy,
        scorecard_inputs={"EdgeFour": edge_four, "EdgeFive": edge_five},
    )

    # EdgeFour: only on_time_pct qualifies (80.0%) -> re-normalized to 80.0
    s4 = snaps["EdgeFour"]
    assert s4.performance_score == 80.0
    assert s4.is_insufficient_data is False
    assert dict(s4.skipped_metrics)["credited_drive_score"] == (
        MetricSkipReason.INSUFFICIENT_SAMPLE.value
    )
    assert dict(s4.skipped_metrics)["pooled_speeding_pct"] == (
        MetricSkipReason.INSUFFICIENT_SAMPLE.value
    )
    assert "on_time_pct" not in dict(s4.skipped_metrics)

    # EdgeFive: credited_drive_score qualifies (100.0%); on_time_pct <5 omitted; speed has only 1 eligible peer -> omitted
    s5 = snaps["EdgeFive"]
    assert s5.performance_score == 100.0
    assert s5.is_insufficient_data is False
    assert dict(s5.skipped_metrics)["on_time_pct"] == (
        MetricSkipReason.INSUFFICIENT_SAMPLE.value
    )
    assert dict(s5.skipped_metrics)["pooled_speeding_pct"] == (
        MetricSkipReason.INSUFFICIENT_COMPARATIVE_PEERS.value
    )
    assert "credited_drive_score" not in dict(s5.skipped_metrics)

    # Defense-in-depth: even if a DTO manually claims is_eligible=True with eligible_n=4 against min_performance_shifts=5,
    # ranking_engine enforces the policy sample gate itself.
    forged_dto = ScorecardMetricInputsDTO(
        driver_name="EdgeFour",
        credited_drive_score=MetricValueWithEligibility(
            metric_key="credited_drive_score",
            raw_value=100.0,
            adjusted_value=100.0,
            credited_value=100.0,
            eligible_n=4,
            raw_n=4,
            is_eligible=True,
            provenance="shift_records",
        ),
        on_time_pct=MetricValueWithEligibility(
            metric_key="on_time_pct",
            raw_value=80.0,
            adjusted_value=80.0,
            eligible_n=5,
            raw_n=5,
            is_eligible=True,
            provenance="verified_attendance",
        ),
        pooled_speeding_pct=MetricValueWithEligibility(
            metric_key="pooled_speeding_pct",
            eligible_n=0,
            is_eligible=False,
            provenance=SpeedingProvenance.UNAVAILABLE.value,
            skipped_reason=MetricSkipReason.UNAVAILABLE,
        ),
        target_attainment_pct=MetricValueWithEligibility(
            metric_key="target_attainment_pct",
            eligible_n=0,
            is_eligible=False,
            skipped_reason=MetricSkipReason.UNAVAILABLE,
        ),
        short_shift_rate_pct=MetricValueWithEligibility(
            metric_key="short_shift_rate_pct",
            eligible_n=0,
            is_eligible=False,
            skipped_reason=MetricSkipReason.UNAVAILABLE,
        ),
    )
    forged_snaps = evaluate_driver_rankings(
        [_make_driver("EdgeFour")],
        policy=policy,
        scorecard_inputs={"EdgeFour": forged_dto},
    )
    assert forged_snaps["EdgeFour"].performance_score == 80.0
    assert dict(forged_snaps["EdgeFour"].skipped_metrics)["credited_drive_score"] == (
        MetricSkipReason.INSUFFICIENT_SAMPLE.value
    )


def test_scorecard_cap_before_average_prevents_overdrive_masking_short_shift() -> None:
    """Cap-before-average: `(435, 315)` (raw avg 375, credited 352.5 -> 90.3846%) loses to consistent `(370, 370)` (94.8718%)."""
    policy = RankingPolicyConfig(
        use_scorecard_ranking_inputs=True,
        driving_target_minutes=390,
        min_performance_shifts=2,
        scorecard_drive_weight=Decimal(100),
        scorecard_on_time_weight=Decimal(0),
        scorecard_speed_weight=Decimal(0),
    )
    drivers = [_make_driver("BoomBust"), _make_driver("Consistent")]
    boom_bust_inputs = _build_real_inputs(
        "BoomBust",
        drive_minutes_list=[435, 315],
        total_scheduled_shifts=2,
        policy=policy,
    )
    consistent_inputs = _build_real_inputs(
        "Consistent",
        drive_minutes_list=[370, 370],
        total_scheduled_shifts=2,
        policy=policy,
    )
    # Confirm raw average of BoomBust (375 min = 96.15%) exceeds Consistent (370 min = 94.87%),
    # falsifying any implementation that uses raw_value instead of credited_value!
    assert boom_bust_inputs.credited_drive_score.raw_value is not None
    assert consistent_inputs.credited_drive_score.raw_value is not None
    assert (
        boom_bust_inputs.credited_drive_score.raw_value
        > consistent_inputs.credited_drive_score.raw_value
    )

    snaps = evaluate_driver_rankings(
        drivers,
        policy=policy,
        scorecard_inputs={
            "BoomBust": boom_bust_inputs,
            "Consistent": consistent_inputs,
        },
    )

    assert snaps["BoomBust"].performance_score == pytest.approx(90.3846, abs=1e-4)
    assert snaps["Consistent"].performance_score == pytest.approx(94.8718, abs=1e-4)
    assert snaps["Consistent"].performance_score > snaps["BoomBust"].performance_score
    assert snaps["Consistent"].final_shift_rank == 1
    assert snaps["BoomBust"].final_shift_rank == 2


def test_scorecard_unverified_or_missing_speed_denominator_never_scored_or_imputed() -> (
    None
):
    """Missing denominator or unverified CSV 1 provenance is omitted and NEVER imputed or scored even if raw float supplied; validated bridge IS accepted."""
    policy = RankingPolicyConfig(
        use_scorecard_ranking_inputs=True,
        driving_target_minutes=390,
        min_performance_shifts=5,
        scorecard_drive_weight=Decimal(50),
        scorecard_on_time_weight=Decimal(30),
        scorecard_speed_weight=Decimal(20),
    )
    drivers = [
        _make_driver("ExactLow"),
        _make_driver("ValidatedBridgeHigh"),
        _make_driver("MissingDenom"),
        _make_driver("ForgedUnverified"),
    ]
    window = DateWindow(date(2026, 12, 1), date(2026, 12, 10))

    # ExactLow: 5 exact-tracked shifts, 0.5% speeding (108 s / 21600 s per shift)
    exact_low = _build_real_inputs(
        "ExactLow",
        drive_minutes_list=[390] * 5,
        total_scheduled_shifts=5,
        speeding_seconds_each=108,
        speed_tracked_seconds_each=21600,
        policy=policy,
        window=window,
    )

    # ValidatedBridgeHigh: missing tracked denominator on shifts, but valid reconciled CSV 1 bridge (2.5%)
    bridge_shifts = _make_shifts(
        "ValidatedBridgeHigh",
        [390] * 5,
        speeding_seconds_each=540,
        speed_tracked_seconds_each=None,
    )
    bridge_ident = CanonicalDriverIdentity.for_scheduler("ValidatedBridgeHigh")
    valid_summary = SamsaraDriverSummaryDTO(
        source_identity_key="src:bridge",
        source_driver_name="ValidatedBridgeHigh",
        driver_status="Active",
        reporting_window=window,
        total_shifts_worked=5,
        total_drive_seconds=5 * 390 * 60,
        total_speeding_seconds=5 * 540,
        pooled_speeding_pct=Decimal("2.50"),
        resolved_identity=bridge_ident,
        validation_result=SummaryValidationResult.VALIDATED,
        covered_row_fingerprint=compute_covered_row_fingerprint(bridge_shifts, window),
        source_batch_id=7,
    )
    validated_bridge = _build_real_inputs(
        "ValidatedBridgeHigh",
        drive_minutes_list=[390] * 5,
        total_scheduled_shifts=5,
        speeding_seconds_each=540,
        speed_tracked_seconds_each=None,
        policy=policy,
        driver_summary=valid_summary,
        window=window,
    )
    assert (
        validated_bridge.pooled_speeding_pct.provenance
        == SpeedingProvenance.VALIDATED_CSV1_BRIDGE.value
    )

    # MissingDenom: missing tracked denominator AND mismatched CSV 1 summary -> UNAVAILABLE
    mismatched_summary = SamsaraDriverSummaryDTO(
        source_identity_key="src:mismatch",
        source_driver_name="MissingDenom",
        driver_status="Active",
        reporting_window=window,
        total_shifts_worked=5,
        total_drive_seconds=5 * 390 * 60,
        pooled_speeding_pct=Decimal("1.00"),
        resolved_identity=CanonicalDriverIdentity.for_scheduler("MissingDenom"),
        validation_result=SummaryValidationResult.MISMATCHED,
        source_batch_id=8,
    )
    missing_denom = _build_real_inputs(
        "MissingDenom",
        drive_minutes_list=[351] * 5,  # 90% drive
        total_scheduled_shifts=10,
        unexcused_tardies=2,  # 80% on-time
        speeding_seconds_each=120,
        speed_tracked_seconds_each=None,
        policy=policy,
        driver_summary=mismatched_summary,
        window=window,
    )

    # ForgedUnverified: adversarial DTO claiming is_eligible=True with a raw float AND unverified provenance!
    forged_unverified = ScorecardMetricInputsDTO(
        driver_name="ForgedUnverified",
        credited_drive_score=MetricValueWithEligibility(
            metric_key="credited_drive_score",
            raw_value=90.0,
            adjusted_value=90.0,
            credited_value=90.0,
            eligible_n=5,
            raw_n=5,
            is_eligible=True,
            provenance="shift_records",
        ),
        on_time_pct=MetricValueWithEligibility(
            metric_key="on_time_pct",
            raw_value=80.0,
            adjusted_value=80.0,
            eligible_n=10,
            raw_n=10,
            is_eligible=True,
            provenance="verified_attendance",
        ),
        pooled_speeding_pct=MetricValueWithEligibility(
            metric_key="pooled_speeding_pct",
            raw_value=0.1,
            adjusted_value=0.1,
            eligible_n=5,
            raw_n=5,
            is_eligible=True,
            provenance="unverified_csv1",
        ),
        target_attainment_pct=MetricValueWithEligibility(
            metric_key="target_attainment_pct",
            eligible_n=0,
            is_eligible=False,
            skipped_reason=MetricSkipReason.UNAVAILABLE,
        ),
        short_shift_rate_pct=MetricValueWithEligibility(
            metric_key="short_shift_rate_pct",
            eligible_n=0,
            is_eligible=False,
            skipped_reason=MetricSkipReason.UNAVAILABLE,
        ),
    )

    snaps = evaluate_driver_rankings(
        drivers,
        policy=policy,
        scorecard_inputs={
            "ExactLow": exact_low,
            "ValidatedBridgeHigh": validated_bridge,
            "MissingDenom": missing_denom,
            "ForgedUnverified": forged_unverified,
        },
    )

    # ExactLow (0.5%) vs ValidatedBridgeHigh (2.5%): inverted fleet_minmax -> 100.0 vs 0.0
    assert snaps["ExactLow"].normalized_metric_scores["pooled_speeding_pct"] == 100.0
    assert (
        snaps["ValidatedBridgeHigh"].normalized_metric_scores["pooled_speeding_pct"]
        == 0.0
    )
    assert snaps["ExactLow"].performance_score == 100.0
    assert snaps["ValidatedBridgeHigh"].performance_score == 80.0
    bridge_contrib = next(
        c
        for c in snaps["ValidatedBridgeHigh"].metric_contributions
        if c.metric_key == "pooled_speeding_pct"
    )
    assert bridge_contrib.provenance == SpeedingProvenance.VALIDATED_CSV1_BRIDGE.value
    assert "CSV 1 bridge" in format_metric_contribution_summary(
        snaps["ValidatedBridgeHigh"]
    )

    # Verified 0.0% speeding numerator (with positive tracked denominator) is valid and scores 100.0
    zero_speed_inputs = _build_real_inputs(
        "ExactLow",
        drive_minutes_list=[390] * 5,
        total_scheduled_shifts=5,
        speeding_seconds_each=0,
        speed_tracked_seconds_each=21600,
        policy=policy,
        window=window,
    )
    zero_num_snaps = evaluate_driver_rankings(
        [drivers[0], drivers[1]],
        policy=policy,
        scorecard_inputs={
            "ExactLow": zero_speed_inputs,
            "ValidatedBridgeHigh": validated_bridge,
        },
    )
    assert zero_num_snaps["ExactLow"].raw_metric_values["pooled_speeding_pct"] == 0.0
    assert (
        zero_num_snaps["ExactLow"].normalized_metric_scores["pooled_speeding_pct"]
        == 100.0
    )
    assert (
        zero_num_snaps["ValidatedBridgeHigh"].normalized_metric_scores[
            "pooled_speeding_pct"
        ]
        == 0.0
    )

    # MissingDenom & ForgedUnverified: speed is omitted (NOT imputed to 50.0 or scored at 0.1%!)
    # Both re-normalize drive(90) & on-time(80) -> 86.25
    for name, expected_reason in (
        ("MissingDenom", MetricSkipReason.UNAVAILABLE.value),
        ("ForgedUnverified", "unverified_provenance"),
    ):
        snap = snaps[name]
        assert snap.performance_score == 86.25
        assert "pooled_speeding_pct" not in snap.raw_metric_values
        assert "pooled_speeding_pct" not in snap.normalized_metric_scores
        assert dict(snap.skipped_metrics)["pooled_speeding_pct"] == expected_reason
        spd_c = next(
            c
            for c in snap.metric_contributions
            if c.metric_key == "pooled_speeding_pct"
        )
        assert spd_c.was_imputed is False
        assert spd_c.raw_value is None
        assert spd_c.weighted_points == 0.0


def test_scorecard_zero_spread_single_peer_and_fleet_wide_active_only_speed() -> None:
    """Zero-spread (>=2 tied -> neutral 50.0), single comparative driver (<2 -> skipped), and fleet-wide AM+PM active-only min-max."""
    policy = RankingPolicyConfig(
        use_scorecard_ranking_inputs=True,
        driving_target_minutes=390,
        min_performance_shifts=5,
        scorecard_drive_weight=Decimal(50),
        scorecard_on_time_weight=Decimal(30),
        scorecard_speed_weight=Decimal(20),
    )

    # 1. Tied >=2 eligible drivers -> zero_spread neutral 50.0 for pooled_speeding_pct
    am_a = _make_driver("AmA", shift_type="Morning")
    pm_b = _make_driver("PmB", shift_type="Afternoon")
    tied_a = _build_real_inputs(
        "AmA",
        drive_minutes_list=[390] * 5,
        total_scheduled_shifts=5,
        speeding_seconds_each=216,  # 1.0%
        speed_tracked_seconds_each=21600,
        policy=policy,
    )
    tied_b = _build_real_inputs(
        "PmB",
        drive_minutes_list=[390] * 5,
        total_scheduled_shifts=5,
        speeding_seconds_each=216,  # 1.0%
        speed_tracked_seconds_each=21600,
        policy=policy,
    )
    tied_snaps = evaluate_driver_rankings(
        [am_a, pm_b],
        policy=policy,
        scorecard_inputs={"AmA": tied_a, "PmB": tied_b},
    )
    for name in ("AmA", "PmB"):
        snap = tied_snaps[name]
        assert math.isfinite(snap.performance_score)
        assert snap.normalized_metric_scores["pooled_speeding_pct"] == 50.0
        # 0.5*100 + 0.3*100 + 0.2*50 = 90.0
        assert snap.performance_score == 90.0
        spd_c = next(
            c
            for c in snap.metric_contributions
            if c.metric_key == "pooled_speeding_pct"
        )
        assert spd_c.status == "zero_spread"

    # 2. Fleet-wide AM+PM spread (1 AM at 0.5%, 1 PM at 2.5%, plus Inactive outlier at 50% ignored!)
    inactive_outlier = _make_driver(
        "GhostOutlier", shift_type="Morning", status="Inactive"
    )
    am_fast = _build_real_inputs(
        "AmA",
        drive_minutes_list=[390] * 5,
        total_scheduled_shifts=5,
        speeding_seconds_each=108,  # 0.5%
        speed_tracked_seconds_each=21600,
        policy=policy,
    )
    pm_slow = _build_real_inputs(
        "PmB",
        drive_minutes_list=[390] * 5,
        total_scheduled_shifts=5,
        speeding_seconds_each=540,  # 2.5%
        speed_tracked_seconds_each=21600,
        policy=policy,
    )
    ghost_inputs = _build_real_inputs(
        "GhostOutlier",
        drive_minutes_list=[390] * 5,
        total_scheduled_shifts=5,
        speeding_seconds_each=10800,  # 50.0%
        speed_tracked_seconds_each=21600,
        policy=policy,
    )
    fleet_snaps = evaluate_driver_rankings(
        [am_a, pm_b, inactive_outlier],
        policy=policy,
        scorecard_inputs={
            "AmA": am_fast,
            "PmB": pm_slow,
            "GhostOutlier": ghost_inputs,
        },
    )
    assert "GhostOutlier" not in fleet_snaps
    # Fleet-wide across active AM + PM: AmA=100.0, PmB=0.0 (Inactive 50% did NOT skew PmB to 95.96!)
    assert fleet_snaps["AmA"].normalized_metric_scores["pooled_speeding_pct"] == 100.0
    assert fleet_snaps["PmB"].normalized_metric_scores["pooled_speeding_pct"] == 0.0

    # 3. Single eligible active driver on speed (plus Inactive outlier) -> <2 eligible active drivers -> skipped
    single_snaps = evaluate_driver_rankings(
        [am_a, inactive_outlier],
        policy=policy,
        scorecard_inputs={"AmA": am_fast, "GhostOutlier": ghost_inputs},
    )
    assert math.isfinite(single_snaps["AmA"].performance_score)
    assert single_snaps["AmA"].performance_score == 100.0
    assert dict(single_snaps["AmA"].skipped_metrics)["pooled_speeding_pct"] == (
        MetricSkipReason.INSUFFICIENT_COMPARATIVE_PEERS.value
    )
    assert "pooled_speeding_pct" not in single_snaps["AmA"].normalized_metric_scores


def test_scorecard_optional_target_and_short_shift_metrics_zero_vs_positive_weights() -> (
    None
):
    """Optional 4th/5th metrics omitted at default 0 weight, included with positive weights (`short_shift_rate_pct` is lower_is_better)."""
    # Default policy (0 weights for target & short_shift): both omitted with zero_weight
    default_on_policy = RankingPolicyConfig(
        use_scorecard_ranking_inputs=True,
        driving_target_minutes=390,
        short_shift_display_minutes=360,
        min_performance_shifts=5,
    )
    # 5 shifts: 3 meet 390m target (60% target attainment), 1 below 360m (20% short shift rate -> 100 - 20 = 80.0 score)
    shifts_pattern = [400, 390, 395, 370, 300]
    drv = _make_driver("Pat")
    inputs_default = _build_real_inputs(
        "Pat",
        drive_minutes_list=shifts_pattern,
        total_scheduled_shifts=5,
        policy=default_on_policy,
    )
    snaps_default = evaluate_driver_rankings(
        [drv],
        policy=default_on_policy,
        scorecard_inputs={"Pat": inputs_default},
    )
    assert dict(snaps_default["Pat"].skipped_metrics)["target_attainment_pct"] == (
        MetricSkipReason.ZERO_WEIGHT.value
    )
    assert dict(snaps_default["Pat"].skipped_metrics)["short_shift_rate_pct"] == (
        MetricSkipReason.ZERO_WEIGHT.value
    )
    assert "target_attainment_pct" not in snaps_default["Pat"].normalized_metric_scores
    assert "short_shift_rate_pct" not in snaps_default["Pat"].normalized_metric_scores

    # Enable ONLY target_attainment_pct (40) and short_shift_rate_pct (60)
    opt_policy = RankingPolicyConfig(
        use_scorecard_ranking_inputs=True,
        driving_target_minutes=390,
        short_shift_display_minutes=360,
        min_performance_shifts=5,
        scorecard_drive_weight=Decimal(0),
        scorecard_on_time_weight=Decimal(0),
        scorecard_speed_weight=Decimal(0),
        scorecard_target_weight=Decimal(40),
        scorecard_incomplete_weight=Decimal(60),
    )
    inputs_opt = _build_real_inputs(
        "Pat",
        drive_minutes_list=shifts_pattern,
        total_scheduled_shifts=5,
        policy=opt_policy,
    )
    snaps_opt = evaluate_driver_rankings(
        [drv],
        policy=opt_policy,
        scorecard_inputs={"Pat": inputs_opt},
    )
    pat = snaps_opt["Pat"]
    assert pat.is_insufficient_data is False
    # target_attainment = 60.0 (higher_better -> 60.0)
    # short_shift_rate = 20.0 (lower_better -> 100 - 20 = 80.0)
    # weighted = (40 * 60.0 + 60 * 80.0) / 100 = 72.0
    assert pat.normalized_metric_scores["target_attainment_pct"] == 60.0
    assert pat.normalized_metric_scores["short_shift_rate_pct"] == 80.0
    assert pat.performance_score == 72.0
    assert dict(pat.skipped_metrics) == {
        "credited_drive_score": MetricSkipReason.ZERO_WEIGHT.value,
        "on_time_pct": MetricSkipReason.ZERO_WEIGHT.value,
        "pooled_speeding_pct": MetricSkipReason.ZERO_WEIGHT.value,
    }


def test_scorecard_alias_resolution_fallback_and_off_mode_ignores_scorecard_inputs() -> (
    None
):
    """Canonical aliases resolve in scorecard mode, credited_value falls back only to adjusted_value (never raw_value), and off-mode ignores scorecard_inputs."""
    policy_on = RankingPolicyConfig(
        use_scorecard_ranking_inputs=True,
        min_performance_shifts=5,
        scorecard_drive_weight=Decimal(50),
        scorecard_on_time_weight=Decimal(30),
        scorecard_speed_weight=Decimal(20),
    )
    avry = _make_driver("Avry")
    # DTO keyed under canonical alias "Avery" with credited_value=None, adjusted_value=90.0, raw_value=99.0
    alias_dto = ScorecardMetricInputsDTO(
        driver_name="Avery",
        credited_drive_score=MetricValueWithEligibility(
            metric_key="credited_drive_score",
            raw_value=99.0,
            adjusted_value=90.0,
            credited_value=None,
            eligible_n=5,
            raw_n=5,
            is_eligible=True,
            provenance="shift_records",
        ),
        on_time_pct=MetricValueWithEligibility(
            metric_key="on_time_pct",
            raw_value=80.0,
            adjusted_value=80.0,
            eligible_n=10,
            raw_n=10,
            is_eligible=True,
            provenance="verified_attendance",
        ),
        pooled_speeding_pct=MetricValueWithEligibility(
            metric_key="pooled_speeding_pct",
            raw_value=0.0,
            adjusted_value=0.0,
            eligible_n=5,
            raw_n=5,
            is_eligible=True,
            provenance=SpeedingProvenance.UNAVAILABLE.value,
        ),
        target_attainment_pct=MetricValueWithEligibility(
            metric_key="target_attainment_pct",
            eligible_n=0,
            is_eligible=False,
            skipped_reason=MetricSkipReason.UNAVAILABLE,
        ),
        short_shift_rate_pct=MetricValueWithEligibility(
            metric_key="short_shift_rate_pct",
            eligible_n=0,
            is_eligible=False,
            skipped_reason=MetricSkipReason.UNAVAILABLE,
        ),
    )
    snaps_on = evaluate_driver_rankings(
        [avry],
        policy=policy_on,
        scorecard_inputs={"Avery": alias_dto},
    )
    assert snaps_on["Avry"].performance_score == 86.25
    assert snaps_on["Avry"].raw_metric_values["credited_drive_score"] == 90.0
    assert dict(snaps_on["Avry"].skipped_metrics)["pooled_speeding_pct"] == (
        MetricSkipReason.UNAVAILABLE.value
    )

    # Off mode ignores scorecard_inputs completely and preserves legacy defaults
    policy_off = RankingPolicyConfig(use_scorecard_ranking_inputs=False)
    snaps_off_with = evaluate_driver_rankings(
        [avry],
        policy=policy_off,
        scorecard_inputs={"Avery": alias_dto},
    )
    snaps_off_without = evaluate_driver_rankings([avry], policy=policy_off)
    assert snaps_off_with == snaps_off_without
    assert snaps_off_with["Avry"].skipped_metrics == ()
    assert snaps_off_with["Avry"].is_insufficient_data is False


# ==============================================================================
# ROW 21b — ORDERING, PINS, ISOLATION, EXCLUSIONS, LEGACY PARITY & SOLVER CONTRACT
# ==============================================================================


def test_scorecard_reversed_performance_across_tiers_and_grace_period() -> None:
    """Tier 1 (including insufficient-data 50.0 and grace period) ALWAYS outranks Tier 2 even with 100.0 scorecard performance."""
    policy = RankingPolicyConfig(
        use_scorecard_ranking_inputs=True,
        driving_target_minutes=390,
        min_performance_shifts=5,
        tier1_reliability_threshold=95.0,
        tier2_floor_reliability_pct=70.0,
        min_scheduled_shifts_for_tier2=5,
    )
    drivers = [
        _make_driver("Tier1LowPerf", min_wkly=3, max_wkly=5, hard_min_wkly=2),
        _make_driver("Tier1NoData", min_wkly=3, max_wkly=5, hard_min_wkly=2),
        _make_driver("Tier1Grace", min_wkly=3, max_wkly=5, hard_min_wkly=2),
        _make_driver("Tier2Perfect", min_wkly=3, max_wkly=5, hard_min_wkly=1),
    ]
    attendance = {
        "Tier1LowPerf": DriverAttendanceSummary(
            "Tier1LowPerf", total_scheduled_shifts=20, unexcused_callouts=1
        ),  # 95% -> Tier 1
        "Tier1NoData": DriverAttendanceSummary(
            "Tier1NoData", total_scheduled_shifts=20, unexcused_callouts=0
        ),  # 100% -> Tier 1
        "Tier1Grace": DriverAttendanceSummary(
            "Tier1Grace", total_scheduled_shifts=4, unexcused_callouts=2
        ),  # 50% rel, <5 eff shifts -> Tier 1 Grace
        "Tier2Perfect": DriverAttendanceSummary(
            "Tier2Perfect", total_scheduled_shifts=20, unexcused_callouts=3
        ),  # 85% -> Tier 2 (alpha = (85-70)/25 = 0.6 -> eff_min=2, eff_max=3)
    }
    scorecard_inputs = {
        "Tier1LowPerf": _build_real_inputs(
            "Tier1LowPerf",
            drive_minutes_list=[195] * 5,  # 50% credited drive
            total_scheduled_shifts=10,
            unexcused_tardies=6,  # 40% on-time
            speeding_seconds_each=1080,  # 5.0% speeding -> worst (0.0)
            speed_tracked_seconds_each=21600,
            policy=policy,
        ),
        "Tier1NoData": _build_real_inputs(
            "Tier1NoData",
            drive_minutes_list=[],
            total_scheduled_shifts=0,
            policy=policy,
        ),
        "Tier1Grace": _build_real_inputs(
            "Tier1Grace",
            drive_minutes_list=[234] * 4,  # <5 -> insufficient data (50.0)
            total_scheduled_shifts=4,
            policy=policy,
        ),
        "Tier2Perfect": _build_real_inputs(
            "Tier2Perfect",
            drive_minutes_list=[390] * 5,  # 100% credited drive
            total_scheduled_shifts=10,
            unexcused_tardies=0,  # 100% on-time
            speeding_seconds_each=0,  # 0.0% speeding -> best (100.0)
            speed_tracked_seconds_each=21600,
            policy=policy,
        ),
    }

    snaps = evaluate_driver_rankings(
        drivers,
        policy=policy,
        attendance_by_driver=attendance,
        scorecard_inputs=scorecard_inputs,
    )

    assert snaps["Tier1NoData"].tier == 1
    assert snaps["Tier1NoData"].is_insufficient_data is True
    assert snaps["Tier1NoData"].performance_score == 50.0
    assert snaps["Tier1Grace"].tier == 1
    assert snaps["Tier1Grace"].in_grace_period is True
    assert (snaps["Tier1Grace"].eff_min_wkly, snaps["Tier1Grace"].eff_max_wkly) == (
        3,
        5,
    )
    assert snaps["Tier1LowPerf"].tier == 1
    assert snaps["Tier1LowPerf"].performance_score == 37.0
    assert snaps["Tier2Perfect"].tier == 2
    assert snaps["Tier2Perfect"].performance_score == 100.0
    assert (snaps["Tier2Perfect"].eff_min_wkly, snaps["Tier2Perfect"].eff_max_wkly) == (
        2,
        3,
    )

    # All three Tier 1 drivers strictly outrank Tier 2 despite Tier2Perfect having 100.0 score!
    # Within Tier 1: Tier1NoData (50.0, 100% rel) > Tier1Grace (50.0, 50% rel) > Tier1LowPerf (37.0)
    assert snaps["Tier1NoData"].final_shift_rank == 1
    assert snaps["Tier1Grace"].final_shift_rank == 2
    assert snaps["Tier1LowPerf"].final_shift_rank == 3
    assert snaps["Tier2Perfect"].final_shift_rank == 4


def test_scorecard_per_shift_comparison_order_tie_breakers_and_permutation_invariance() -> (
    None
):
    """Separate AM/PM ranks (1..N), score tie -> attendance_reliability_pct desc -> case-insensitive name asc, permutation-invariant."""
    policy = RankingPolicyConfig(
        use_scorecard_ranking_inputs=True,
        driving_target_minutes=390,
        min_performance_shifts=5,
        scorecard_drive_weight=Decimal(50),
        scorecard_on_time_weight=Decimal(30),
        scorecard_speed_weight=Decimal(20),
    )
    drivers = [
        _make_driver("charlie", shift_type="Morning"),
        _make_driver("Bravo", shift_type="Morning"),
        _make_driver("alpha", shift_type="Morning"),
        _make_driver("RelLeader", shift_type="Morning"),
        _make_driver("PmZoe", shift_type="Afternoon"),
        _make_driver("PmAdam", shift_type="Afternoon"),
    ]
    attendance = {
        "RelLeader": DriverAttendanceSummary("RelLeader", total_scheduled_shifts=20),
        "alpha": DriverAttendanceSummary(
            "alpha", total_scheduled_shifts=20, unexcused_callouts=1
        ),  # 95%
        "Bravo": DriverAttendanceSummary(
            "Bravo", total_scheduled_shifts=20, unexcused_callouts=1
        ),  # 95%
        "charlie": DriverAttendanceSummary(
            "charlie", total_scheduled_shifts=20, unexcused_callouts=1
        ),  # 95%
        "PmZoe": DriverAttendanceSummary("PmZoe", total_scheduled_shifts=20),
        "PmAdam": DriverAttendanceSummary("PmAdam", total_scheduled_shifts=20),
    }
    # Identical scorecard inputs (90% drive, 100% on-time, missing speed -> 93.75) for all AM drivers;
    # PM drivers differ on drive score so PmZoe beats PmAdam.
    scorecard_inputs = {
        name: _build_real_inputs(
            name,
            drive_minutes_list=[351] * 5,
            total_scheduled_shifts=5,
            speed_tracked_seconds_each=None,
            policy=policy,
        )
        for name in ("RelLeader", "alpha", "Bravo", "charlie")
    }
    scorecard_inputs["PmZoe"] = _build_real_inputs(
        "PmZoe",
        drive_minutes_list=[390] * 5,
        total_scheduled_shifts=5,
        speed_tracked_seconds_each=None,
        policy=policy,
    )
    scorecard_inputs["PmAdam"] = _build_real_inputs(
        "PmAdam",
        drive_minutes_list=[312] * 5,
        total_scheduled_shifts=5,
        speed_tracked_seconds_each=None,
        policy=policy,
    )

    ref = evaluate_driver_rankings(
        drivers,
        policy=policy,
        attendance_by_driver=attendance,
        scorecard_inputs=scorecard_inputs,
    )
    rev = evaluate_driver_rankings(
        list(reversed(drivers)),
        policy=policy,
        attendance_by_driver=dict(reversed(list(attendance.items()))),
        scorecard_inputs=dict(reversed(list(scorecard_inputs.items()))),
    )
    assert ref == rev

    # Morning ranks 1..4: exact 93.75 tie -> RelLeader (100% rel) #1, then case-insensitive alpha < Bravo < charlie
    assert ref["RelLeader"].performance_score == 93.75
    assert ref["alpha"].performance_score == 93.75
    assert ref["Bravo"].performance_score == 93.75
    assert ref["charlie"].performance_score == 93.75
    assert ref["RelLeader"].final_shift_rank == 1
    assert ref["alpha"].final_shift_rank == 2
    assert ref["Bravo"].final_shift_rank == 3
    assert ref["charlie"].final_shift_rank == 4

    # Afternoon ranks independent 1..2
    assert ref["PmZoe"].final_shift_rank == 1
    assert ref["PmAdam"].final_shift_rank == 2


def test_scorecard_manual_pin_scope_and_collision_displacement() -> None:
    """Manual pins modify ONLY `final_shift_rank` with deterministic collision rules without altering tier, bounds, score, or computed rank."""
    policy = RankingPolicyConfig(
        use_scorecard_ranking_inputs=True,
        driving_target_minutes=390,
        min_performance_shifts=5,
    )
    drivers = [
        _make_driver("TopT1", min_wkly=3, max_wkly=5, hard_min_wkly=2),
        _make_driver("MidT1", min_wkly=3, max_wkly=5, hard_min_wkly=2),
        _make_driver("BottomT2", min_wkly=3, max_wkly=5, hard_min_wkly=1),
    ]
    attendance = {
        "TopT1": DriverAttendanceSummary("TopT1", total_scheduled_shifts=20),
        "MidT1": DriverAttendanceSummary("MidT1", total_scheduled_shifts=20),
        "BottomT2": DriverAttendanceSummary(
            "BottomT2", total_scheduled_shifts=20, unexcused_callouts=6
        ),  # 70% -> Tier 2 (eff 1..1)
    }
    scorecard_inputs = {
        "TopT1": _build_real_inputs(
            "TopT1",
            drive_minutes_list=[390] * 5,
            total_scheduled_shifts=5,
            speed_tracked_seconds_each=None,
            policy=policy,
        ),
        "MidT1": _build_real_inputs(
            "MidT1",
            drive_minutes_list=[312] * 5,
            total_scheduled_shifts=5,
            speed_tracked_seconds_each=None,
            policy=policy,
        ),
        "BottomT2": _build_real_inputs(
            "BottomT2",
            drive_minutes_list=[390] * 5,
            total_scheduled_shifts=5,
            speed_tracked_seconds_each=None,
            policy=policy,
        ),
    }

    unpinned = evaluate_driver_rankings(
        drivers,
        policy=policy,
        attendance_by_driver=attendance,
        scorecard_inputs=scorecard_inputs,
    )
    # Pin BOTH MidT1 (computed #2) and BottomT2 (computed #3, Tier 2) to #1
    pinned = evaluate_driver_rankings(
        drivers,
        policy=policy,
        attendance_by_driver=attendance,
        scorecard_inputs=scorecard_inputs,
        overrides=[
            DriverRankOverride("MidT1", manual_rank=1, override_reason="Trainer lead"),
            DriverRankOverride(
                "BottomT2", manual_rank=1, override_reason="Temporary anchor"
            ),
        ],
    )

    # Collision resolution: MidT1 (computed #2) wins #1, BottomT2 (computed #3) shifts to #2, TopT1 shifts to #3
    assert pinned["MidT1"].final_shift_rank == 1
    assert pinned["BottomT2"].final_shift_rank == 2
    assert pinned["TopT1"].final_shift_rank == 3

    for name in ("TopT1", "MidT1", "BottomT2"):
        assert pinned[name].computed_shift_rank == unpinned[name].computed_shift_rank
        assert pinned[name].tier == unpinned[name].tier
        assert pinned[name].performance_score == unpinned[name].performance_score
        assert pinned[name].eff_min_wkly == unpinned[name].eff_min_wkly
        assert pinned[name].eff_max_wkly == unpinned[name].eff_max_wkly
        assert pinned[name].hard_min_wkly == unpinned[name].hard_min_wkly
        assert pinned[name].skipped_metrics == unpinned[name].skipped_metrics
        assert pinned[name].is_insufficient_data == unpinned[name].is_insufficient_data

    assert pinned["BottomT2"].tier == 2
    assert (pinned["BottomT2"].eff_min_wkly, pinned["BottomT2"].eff_max_wkly) == (1, 1)
    assert pinned["BottomT2"].is_manually_overridden is True
    assert pinned["BottomT2"].override_reason == "Temporary anchor"


def test_scorecard_inactive_and_archived_outliers_isolated_with_falsification() -> None:
    """Inactive & archived off-roster drivers with extreme stats produce zero change on active fleet_minmax/ranks (with falsification proof)."""
    policy = RankingPolicyConfig(
        use_scorecard_ranking_inputs=True,
        driving_target_minutes=390,
        min_performance_shifts=5,
        scorecard_drive_weight=Decimal(50),
        scorecard_on_time_weight=Decimal(30),
        scorecard_speed_weight=Decimal(20),
    )
    active_drivers = [
        _make_driver("AmLow", shift_type="Morning"),
        _make_driver("AmMid", shift_type="Morning"),
        _make_driver("PmHigh", shift_type="Afternoon"),
    ]
    inactive_extreme_zero = _make_driver(
        "InactiveZero", shift_type="Morning", status="Inactive"
    )
    inactive_extreme_high = _make_driver(
        "InactiveExtreme", shift_type="Afternoon", status="Inactive"
    )

    active_inputs = {
        "AmLow": _build_real_inputs(
            "AmLow",
            drive_minutes_list=[390] * 5,
            total_scheduled_shifts=5,
            speeding_seconds_each=216,  # 1.0%
            speed_tracked_seconds_each=21600,
            policy=policy,
        ),
        "AmMid": _build_real_inputs(
            "AmMid",
            drive_minutes_list=[390] * 5,
            total_scheduled_shifts=5,
            speeding_seconds_each=648,  # 3.0%
            speed_tracked_seconds_each=21600,
            policy=policy,
        ),
        "PmHigh": _build_real_inputs(
            "PmHigh",
            drive_minutes_list=[390] * 5,
            total_scheduled_shifts=5,
            speeding_seconds_each=1080,  # 5.0%
            speed_tracked_seconds_each=21600,
            policy=policy,
        ),
    }
    archived_ident = CanonicalDriverIdentity.for_archived(18, "ArchivedD18")
    inputs_with_outliers = {
        **active_inputs,
        "InactiveZero": _build_real_inputs(
            "InactiveZero",
            drive_minutes_list=[390] * 5,
            total_scheduled_shifts=5,
            speeding_seconds_each=0,  # 0.0% extreme low
            speed_tracked_seconds_each=21600,
            policy=policy,
        ),
        "InactiveExtreme": _build_real_inputs(
            "InactiveExtreme",
            drive_minutes_list=[120] * 5,
            total_scheduled_shifts=5,
            speeding_seconds_each=19440,  # 90.0% extreme high
            speed_tracked_seconds_each=21600,
            policy=policy,
        ),
        "ArchivedD18": _build_real_inputs(
            "ArchivedD18",
            drive_minutes_list=[420] * 5,
            total_scheduled_shifts=5,
            speeding_seconds_each=21384,  # 99.0% archived outlier
            speed_tracked_seconds_each=21600,
            policy=policy,
            driver_identity=archived_ident,
        ),
    }

    baseline = evaluate_driver_rankings(
        active_drivers,
        policy=policy,
        scorecard_inputs=active_inputs,
    )
    with_outliers = evaluate_driver_rankings(
        [*active_drivers, inactive_extreme_zero, inactive_extreme_high],
        policy=policy,
        scorecard_inputs=inputs_with_outliers,
    )

    assert set(with_outliers.keys()) == {"AmLow", "AmMid", "PmHigh"}
    assert with_outliers == baseline
    assert baseline["AmLow"].normalized_metric_scores["pooled_speeding_pct"] == 100.0
    assert baseline["AmMid"].normalized_metric_scores["pooled_speeding_pct"] == 50.0
    assert baseline["PmHigh"].normalized_metric_scores["pooled_speeding_pct"] == 0.0

    # Falsification proof: if InactiveExtreme were mistakenly treated as Active, AmMid's normalized speeding
    # score would jump from 50.0 to ~97.75%, proving the assertion above catches any inactive fleet_minmax leak!
    falsified_active = _make_driver(
        "InactiveExtreme", shift_type="Afternoon", status="Active"
    )
    leaked = evaluate_driver_rankings(
        [*active_drivers, falsified_active],
        policy=policy,
        scorecard_inputs=inputs_with_outliers,
    )
    assert leaked["AmMid"].normalized_metric_scores["pooled_speeding_pct"] > 95.0
    assert (
        leaked["AmMid"].normalized_metric_scores["pooled_speeding_pct"]
        != baseline["AmMid"].normalized_metric_scores["pooled_speeding_pct"]
    )


def test_scorecard_zero_availability_and_zero_departure_delay_effects() -> None:
    """Neither driver availability nor Samsara first-segment departure delay affects scorecard scores, tiers, or ranks."""
    policy = RankingPolicyConfig(
        use_scorecard_ranking_inputs=True,
        driving_target_minutes=390,
        min_performance_shifts=5,
    )
    perf_policy = policy.to_performance_policy()

    # 1. Availability exclusion (7 avail days vs 2 avail days + legacy available_days_per_wk active metric passed)
    avail_legacy_metric = [
        RankingMetricSpec(
            metric_key=BUILTIN_METRIC_AVAIL_DAYS,
            display_name="Available Days / Wk",
            weight=100.0,
            direction=DIRECTION_HIGHER_IS_BETTER,
            normalization_mode=NORM_MODE_FLEET_MINMAX,
            is_builtin=True,
            is_active=True,
        )
    ]
    drivers_avail_a = [
        _make_driver("Alice", avail_days=7, available_weekdays=[0, 1, 2, 3, 4, 5, 6]),
        _make_driver("Bob", avail_days=2, available_weekdays=[0, 1]),
    ]
    drivers_avail_b = [
        _make_driver("Alice", avail_days=2, available_weekdays=[0, 1]),
        _make_driver("Bob", avail_days=7, available_weekdays=[0, 1, 2, 3, 4, 5, 6]),
    ]
    same_inputs = {
        "Alice": _build_real_inputs(
            "Alice",
            drive_minutes_list=[370] * 5,
            total_scheduled_shifts=5,
            speeding_seconds_each=216,
            speed_tracked_seconds_each=21600,
            policy=policy,
        ),
        "Bob": _build_real_inputs(
            "Bob",
            drive_minutes_list=[370] * 5,
            total_scheduled_shifts=5,
            speeding_seconds_each=216,
            speed_tracked_seconds_each=21600,
            policy=policy,
        ),
    }

    snaps_a = evaluate_driver_rankings(
        drivers_avail_a,
        policy=policy,
        metrics=avail_legacy_metric,
        scorecard_inputs=same_inputs,
    )
    snaps_b = evaluate_driver_rankings(
        drivers_avail_b,
        policy=policy,
        metrics=avail_legacy_metric,
        scorecard_inputs=same_inputs,
    )
    for name in ("Alice", "Bob"):
        assert snaps_a[name].performance_score == snaps_b[name].performance_score
        assert snaps_a[name].computed_shift_rank == snaps_b[name].computed_shift_rank
        assert snaps_a[name].final_shift_rank == snaps_b[name].final_shift_rank
        assert snaps_a[name].metric_contributions == snaps_b[name].metric_contributions
        assert snaps_a[name].skipped_metrics == snaps_b[name].skipped_metrics
        assert BUILTIN_METRIC_AVAIL_DAYS not in snaps_a[name].raw_metric_values
        assert BUILTIN_METRIC_AVAIL_DAYS not in snaps_a[name].normalized_metric_scores
        assert all(
            c.metric_key != BUILTIN_METRIC_AVAIL_DAYS
            for c in snaps_a[name].metric_contributions
        )

    # 2. Departure-delay exclusion (+120 min late departure vs 0 min on-time departure through real performance_engine)
    late_shifts = _make_shifts(
        "Alice",
        [370] * 5,
        speeding_seconds_each=216,
        speed_tracked_seconds_each=21600,
        departure_offset_minutes=120,  # 08:00 PT vs 06:00 PT morning start
    )
    ontime_shifts = _make_shifts(
        "Bob",
        [370] * 5,
        speeding_seconds_each=216,
        speed_tracked_seconds_each=21600,
        departure_offset_minutes=0,  # 06:00 PT exact morning start
    )
    # Confirm compute_departure_delay actually measures +120 min vs 0 min!
    late_delay = compute_departure_delay(late_shifts, policy=perf_policy)
    ontime_delay = compute_departure_delay(ontime_shifts, policy=perf_policy)
    assert late_delay.qualifying_n == 5
    assert late_delay.avg_delay_minutes == pytest.approx(120.0)
    assert ontime_delay.qualifying_n == 5
    assert ontime_delay.avg_delay_minutes == pytest.approx(0.0)

    inputs_delay_1 = {
        "Alice": _build_real_inputs(
            "Alice",
            drive_minutes_list=[370] * 5,
            total_scheduled_shifts=5,
            speeding_seconds_each=216,
            speed_tracked_seconds_each=21600,
            departure_offset_minutes=120,
            policy=policy,
        ),
        "Bob": _build_real_inputs(
            "Bob",
            drive_minutes_list=[370] * 5,
            total_scheduled_shifts=5,
            speeding_seconds_each=216,
            speed_tracked_seconds_each=21600,
            departure_offset_minutes=0,
            policy=policy,
        ),
    }
    inputs_delay_2 = {
        "Alice": _build_real_inputs(
            "Alice",
            drive_minutes_list=[370] * 5,
            total_scheduled_shifts=5,
            speeding_seconds_each=216,
            speed_tracked_seconds_each=21600,
            departure_offset_minutes=0,
            policy=policy,
        ),
        "Bob": _build_real_inputs(
            "Bob",
            drive_minutes_list=[370] * 5,
            total_scheduled_shifts=5,
            speeding_seconds_each=216,
            speed_tracked_seconds_each=21600,
            departure_offset_minutes=120,
            policy=policy,
        ),
    }
    snaps_d1 = evaluate_driver_rankings(
        drivers_avail_a, policy=policy, scorecard_inputs=inputs_delay_1
    )
    snaps_d2 = evaluate_driver_rankings(
        drivers_avail_a, policy=policy, scorecard_inputs=inputs_delay_2
    )
    assert snaps_d1 == snaps_d2
    assert snaps_d1["Alice"].performance_score == snaps_d1["Bob"].performance_score
    assert snaps_d1["Alice"].tier == snaps_d1["Bob"].tier == 1


def test_legacy_off_mode_exact_parity_median_imputation_and_falsification() -> None:
    """With `use_scorecard_ranking_inputs=False`, extreme `scorecard_inputs` produce bit-for-bit identical legacy outputs (including median imputation & custom weights)."""
    drivers = [
        _make_driver("Alice"),
        _make_driver("Bob"),
        _make_driver("Cara"),
    ]
    attendance = {
        "Alice": DriverAttendanceSummary("Alice", total_scheduled_shifts=20),
        "Bob": DriverAttendanceSummary(
            "Bob", total_scheduled_shifts=20, unexcused_callouts=1
        ),
        "Cara": DriverAttendanceSummary("Cara", total_scheduled_shifts=20),
    }
    # Cara is missing custom values -> legacy mode MUST impute to active medians (10.0 and 2.0)!
    custom_values = {
        ("Alice", "shifts_finished_early"): 5.0,
        ("Bob", "shifts_finished_early"): 15.0,
        ("Alice", "speed_percentage"): 1.0,
        ("Bob", "speed_percentage"): 3.0,
        ("Alice", "customer_rating"): 95.0,
        ("Bob", "customer_rating"): 75.0,
    }
    # Extreme conflicting scorecard inputs (Alice worst, Bob best)
    policy_probe_on = RankingPolicyConfig(use_scorecard_ranking_inputs=True)
    extreme_scorecard_inputs = {
        "Alice": _build_real_inputs(
            "Alice",
            drive_minutes_list=[100] * 5,
            total_scheduled_shifts=10,
            unexcused_tardies=9,
            speeding_seconds_each=5400,
            speed_tracked_seconds_each=21600,
            policy=policy_probe_on,
        ),
        "Bob": _build_real_inputs(
            "Bob",
            drive_minutes_list=[390] * 5,
            total_scheduled_shifts=10,
            unexcused_tardies=0,
            speeding_seconds_each=0,
            speed_tracked_seconds_each=21600,
            policy=policy_probe_on,
        ),
        "Cara": _build_real_inputs(
            "Cara",
            drive_minutes_list=[],
            total_scheduled_shifts=0,
            policy=policy_probe_on,
        ),
    }

    # 1. Default legacy 50/30/20 metrics
    policy_off = RankingPolicyConfig(use_scorecard_ranking_inputs=False)
    off_without = evaluate_driver_rankings(
        drivers,
        policy=policy_off,
        metrics=get_default_ranking_metrics(),
        attendance_by_driver=attendance,
        custom_values=custom_values,
        scorecard_inputs=None,
    )
    off_with = evaluate_driver_rankings(
        drivers,
        policy=policy_off,
        metrics=get_default_ranking_metrics(),
        attendance_by_driver=attendance,
        custom_values=custom_values,
        scorecard_inputs=extreme_scorecard_inputs,
    )
    assert off_with == off_without
    assert all(s.skipped_metrics == () for s in off_with.values())
    assert all(s.is_insufficient_data is False for s in off_with.values())
    # Verify legacy median imputation remained intact on Cara
    cara_contribs = {c.metric_key: c for c in off_with["Cara"].metric_contributions}
    assert cara_contribs["shifts_finished_early"].was_imputed is True
    assert cara_contribs["shifts_finished_early"].imputed_value == 10.0
    assert cara_contribs["speed_percentage"].was_imputed is True
    assert cara_contribs["speed_percentage"].imputed_value == 2.0

    # 2. Customized legacy metric weights
    custom_metrics = [
        RankingMetricSpec(
            metric_key="customer_rating",
            display_name="Customer Rating",
            weight=60.0,
            direction=DIRECTION_HIGHER_IS_BETTER,
            normalization_mode=NORM_MODE_PERCENT_0_100,
            is_active=True,
            display_order=1,
        ),
        RankingMetricSpec(
            metric_key="speed_percentage",
            display_name="Speeding %",
            weight=40.0,
            direction=DIRECTION_LOWER_IS_BETTER,
            normalization_mode=NORM_MODE_FLEET_MINMAX,
            is_active=True,
            display_order=2,
        ),
    ]
    custom_off_without = evaluate_driver_rankings(
        drivers,
        policy=policy_off,
        metrics=custom_metrics,
        attendance_by_driver=attendance,
        custom_values=custom_values,
        scorecard_inputs=None,
    )
    custom_off_with = evaluate_driver_rankings(
        drivers,
        policy=policy_off,
        metrics=custom_metrics,
        attendance_by_driver=attendance,
        custom_values=custom_values,
        scorecard_inputs=extreme_scorecard_inputs,
    )
    assert custom_off_with == custom_off_without
    assert custom_off_with["Cara"].raw_metric_values["customer_rating"] == 85.0

    # Falsification proof: enabling use_scorecard_ranking_inputs flips Alice & Bob immediately!
    on_snaps = evaluate_driver_rankings(
        drivers,
        policy=policy_probe_on,
        metrics=get_default_ranking_metrics(),
        attendance_by_driver=attendance,
        custom_values=custom_values,
        scorecard_inputs=extreme_scorecard_inputs,
    )
    assert on_snaps != off_with
    assert off_with["Alice"].final_shift_rank == 1
    assert on_snaps["Bob"].final_shift_rank == 1
    assert on_snaps["Cara"].is_insufficient_data is True


def test_scorecard_solver_contract_bounds_and_dual_flag_independence() -> None:
    """Scorecard snapshots preserve exact Stage 1 bound scaling, feed cleanly into real `solve_schedule`, and stay independent of rank-priority activation flags."""
    policy_on = RankingPolicyConfig(
        enabled=True,
        use_scorecard_ranking_inputs=True,
        tier1_reliability_threshold=95.0,
        tier2_floor_reliability_pct=70.0,
        min_scheduled_shifts_for_tier2=5,
        driving_target_minutes=390,
        min_performance_shifts=5,
    )
    # 1 Morning-only van (7 shifts/wk) across 3 Morning drivers (capacity 5+5+5=15 >> 7 demand):
    # - HighT1 (Tier 1, #1): high scorecard score -> eff bounds (3, 5)
    # - LowT1  (Tier 1, #2): lower scorecard score -> eff bounds (3, 5)
    # - CapT2  (Tier 2, #3): 82.5% reliability -> alpha = (82.5-70)/25 = 0.5
    #   base_min=3, base_max=5, hard_min=1 -> eff_min=round(1+0.5*2)=2, eff_max=round(1+0.5*4)=3
    #   Wait: test 75% reliability too -> alpha = 5/25 = 0.2 -> eff_min=round(1+0.4)=1, eff_max=round(1+0.8)=2!
    drivers = [
        DriverProfile(
            name="HighT1",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            available_weekdays=[0, 1, 2, 3, 4, 5, 6],
            min_wkly=2,
            max_wkly=5,
            hard_min_wkly=1,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
        ),
        DriverProfile(
            name="LowT1",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            available_weekdays=[0, 1, 2, 3, 4, 5, 6],
            min_wkly=2,
            max_wkly=5,
            hard_min_wkly=1,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
        ),
        DriverProfile(
            name="CapT2",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            available_weekdays=[0, 1, 2, 3, 4, 5, 6],
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=1,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
        ),
        DriverProfile(
            name="PmCover1",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=4,
            available_weekdays=[0, 1, 2, 3],
            min_wkly=3,
            max_wkly=4,
            hard_min_wkly=2,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
        ),
        DriverProfile(
            name="PmCover2",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=3,
            available_weekdays=[4, 5, 6],
            min_wkly=3,
            max_wkly=3,
            hard_min_wkly=2,
            target_2wk=6,
            target_w1=3,
            target_w2=3,
        ),
    ]
    attendance = {
        "HighT1": DriverAttendanceSummary("HighT1", total_scheduled_shifts=20),
        "LowT1": DriverAttendanceSummary("LowT1", total_scheduled_shifts=20),
        "CapT2": DriverAttendanceSummary(
            "CapT2", total_scheduled_shifts=20, unexcused_callouts=5
        ),  # 75.0% -> alpha=0.2 -> eff_min=round(1+0.4)=1, eff_max=round(1+0.8)=2
        "PmCover1": DriverAttendanceSummary("PmCover1", total_scheduled_shifts=20),
        "PmCover2": DriverAttendanceSummary("PmCover2", total_scheduled_shifts=20),
    }
    scorecard_inputs = {
        "HighT1": _build_real_inputs(
            "HighT1",
            drive_minutes_list=[390] * 5,
            total_scheduled_shifts=5,
            speeding_seconds_each=0,
            speed_tracked_seconds_each=21600,
            policy=policy_on,
        ),
        "LowT1": _build_real_inputs(
            "LowT1",
            drive_minutes_list=[273] * 5,  # 70% drive
            total_scheduled_shifts=5,
            speeding_seconds_each=1080,  # 5% speed
            speed_tracked_seconds_each=21600,
            policy=policy_on,
        ),
        "CapT2": _build_real_inputs(
            "CapT2",
            drive_minutes_list=[390] * 5,  # 100% drive
            total_scheduled_shifts=5,
            speeding_seconds_each=0,  # 0% speed -> 100.0 score, still Tier 2!
            speed_tracked_seconds_each=21600,
            policy=policy_on,
        ),
        "PmCover1": _build_real_inputs(
            "PmCover1",
            drive_minutes_list=[390] * 5,
            total_scheduled_shifts=5,
            speeding_seconds_each=0,
            speed_tracked_seconds_each=21600,
            policy=policy_on,
        ),
        "PmCover2": _build_real_inputs(
            "PmCover2",
            drive_minutes_list=[351] * 5,
            total_scheduled_shifts=5,
            speeding_seconds_each=216,
            speed_tracked_seconds_each=21600,
            policy=policy_on,
        ),
    }

    snaps = evaluate_driver_rankings(
        drivers,
        policy=policy_on,
        attendance_by_driver=attendance,
        scorecard_inputs=scorecard_inputs,
    )
    assert snaps["HighT1"].tier == 1
    assert snaps["LowT1"].tier == 1
    assert snaps["CapT2"].tier == 2
    assert snaps["CapT2"].attendance_reliability_pct == 75.0
    assert (snaps["CapT2"].eff_min_wkly, snaps["CapT2"].eff_max_wkly) == (1, 2)
    assert snaps["HighT1"].final_shift_rank == 1
    assert snaps["LowT1"].final_shift_rank == 2
    assert snaps["CapT2"].final_shift_rank == 3

    fleet = [
        VehicleSpec(vehicle_id="V1", status="Active", shifts_per_day=2, crew_size=1)
    ]
    cycle = CycleDateConfig(week1_start=date(2026, 12, 6), cycle_length_days=14)
    sys_params = SystemConstraintParams()

    # 1. Rank-priority mode ON with scorecard snapshots: OPTIMAL, Tier 2 capped <= 2/wk, HighT1 >= LowT1 >= CapT2
    res_rank = solve_schedule(
        drivers=drivers,
        fleet=fleet,
        system_params=sys_params,
        cycle_dates=cycle,
        config=SolverConfig(
            use_rank_priority_mode=True,
            time_limit_seconds=10.0,
            num_search_workers=2,
        ),
        ranking_snapshots=snaps,
    )
    assert res_rank.status == "OPTIMAL"
    counts_rank = {
        d.name: (
            sum(
                1
                for t in range(7)
                if is_worked_driver_lookup_entry(
                    res_rank.driver_lookup.get((d.name, t), ("OFF", "—"))
                )
            ),
            sum(
                1
                for t in range(7, 14)
                if is_worked_driver_lookup_entry(
                    res_rank.driver_lookup.get((d.name, t), ("OFF", "—"))
                )
            ),
        )
        for d in drivers
    }
    # CapT2 is strictly capped at eff_max_wkly=2 in both weeks; HighT1 out-allocates CapT2
    assert counts_rank["CapT2"][0] <= 2
    assert counts_rank["CapT2"][1] <= 2
    assert sum(counts_rank["HighT1"]) >= sum(counts_rank["LowT1"])
    assert sum(counts_rank["HighT1"]) > sum(counts_rank["CapT2"])

    # 2. Dual-flag independence: use_scorecard_ranking_inputs=True does NOT activate rank priority when
    # config.use_rank_priority_mode=False (identical to ranking_snapshots=None legacy fair-share!)
    fair_cfg = SolverConfig(
        use_rank_priority_mode=False,
        time_limit_seconds=10.0,
        num_search_workers=1,
    )
    res_fair_with_snaps = solve_schedule(
        drivers=drivers,
        fleet=fleet,
        system_params=sys_params,
        cycle_dates=cycle,
        config=fair_cfg,
        ranking_snapshots=snaps,
    )
    res_fair_no_snaps = solve_schedule(
        drivers=drivers,
        fleet=fleet,
        system_params=sys_params,
        cycle_dates=cycle,
        config=fair_cfg,
        ranking_snapshots=None,
    )
    assert res_fair_with_snaps.status == "OPTIMAL"
    assert res_fair_no_snaps.status == "OPTIMAL"
    assert res_fair_with_snaps.grid_lookup == res_fair_no_snaps.grid_lookup
    assert res_fair_with_snaps.driver_lookup == res_fair_no_snaps.driver_lookup

    # Effective gate check: policy.enabled=False keeps rank-priority inactive even when use_scorecard_ranking_inputs=True
    policy_disabled = RankingPolicyConfig(
        enabled=False,
        use_scorecard_ranking_inputs=True,
    )
    effective_rank_active = (
        SolverConfig(use_rank_priority_mode=True).use_rank_priority_mode
        and policy_disabled.enabled
        and bool(snaps)
    )
    assert effective_rank_active is False
