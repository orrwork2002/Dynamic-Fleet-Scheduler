"""Unit tests for frozen domain contracts in `src/performance_models.py` (Task 3)."""

from __future__ import annotations

import ast
import dataclasses
import math
import subprocess
import sys
from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pytest

from src.performance_models import (
    OPERATIONAL_EXCUSED_DEFAULT_CATEGORIES,
    CancellationEventDTO,
    CanonicalDriverIdentity,
    CoachingStatus,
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
    EmployeePrintAttendanceDTO,
    EmployeePrintHubAveragesDTO,
    EmployeePrintObjectiveDTO,
    EmployeePrintProductivityDTO,
    EmployeePrintSafetyDTO,
    EmployeePrintScorecardDTO,
    EmployeePrintShiftFactDTO,
    EmployeePrintSignOffDTO,
    ExceptionExclusionFlags,
    HubOverviewProjection,
    HubOverviewRowDTO,
    IdentityCandidate,
    IdentityDecision,
    IdentityResolutionAction,
    ImportPreviewResult,
    MetricSkipReason,
    MetricValueWithEligibility,
    PerformanceExceptionAuditDTO,
    PerformanceExceptionCategory,
    PerformanceExceptionDTO,
    PerformancePolicyConfig,
    PerformanceReviewSnapshotDTO,
    PeriodDeltaDTO,
    PreviewIssue,
    PreviewSeverity,
    RankingDriverSnapshotEntryDTO,
    RankingImpactEntry,
    RankingSnapshotDTO,
    SamsaraDriverSummaryDTO,
    SamsaraHubSummaryDTO,
    SamsaraShiftInput,
    SamsaraShiftRecordDTO,
    ScorecardMetricInputsDTO,
    ShiftDiffOperation,
    ShiftDiffRecord,
    ShiftQualityCode,
    SpeedingProvenance,
    SummaryValidationResult,
    VerifiedAttendanceEventDTO,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
MODELS_PATH = REPO_ROOT / "src" / "performance_models.py"
PT_OFFSET = timezone(timedelta(hours=-8))


# ==============================================================================
# 1. PURE MODULE ISOLATION (ZERO STREAMLIT / ZERO SQLALCHEMY)
# ==============================================================================


def test_zero_streamlit_or_sqlalchemy_imports_ast_and_subprocess() -> None:
    """`src/performance_models.py` must import zero streamlit/sqlalchemy/src modules."""
    source = MODELS_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)
    forbidden_roots = {"streamlit", "sqlalchemy", "alembic", "src"}
    imported_roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_roots.add(node.module.split(".")[0])

    assert imported_roots.isdisjoint(forbidden_roots), (
        f"Forbidden imports found in performance_models.py: {imported_roots & forbidden_roots}"
    )

    # Fresh interpreter check: importing performance_models must not pull streamlit or sqlalchemy into sys.modules
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, src.performance_models; "
                "bad = [m for m in sys.modules if m == 'streamlit' or m.startswith('streamlit.') "
                "or m == 'sqlalchemy' or m.startswith('sqlalchemy.')]; "
                "assert not bad, bad"
            ),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Subprocess isolation failed: {proc.stderr}"


# ==============================================================================
# 2. CANONICAL DRIVER IDENTITY
# ==============================================================================


def test_canonical_driver_identity_scheduler_and_archived() -> None:
    sched = CanonicalDriverIdentity.for_scheduler("Alex", external_samsara_id="SAM-101")
    assert sched.kind is DriverIdentityKind.SCHEDULER
    assert sched.canonical_key == "scheduler:alex"
    assert sched.display_label == "Alex"
    assert sched.scheduler_driver_name == "Alex"
    assert sched.archived_driver_id is None
    assert sched.external_samsara_id == "SAM-101"

    arch = CanonicalDriverIdentity.for_archived(18, "Former Driver D18")
    assert arch.kind is DriverIdentityKind.ARCHIVED
    assert arch.canonical_key == "archived:18"
    assert arch.display_label == "Former Driver D18"
    assert arch.scheduler_driver_name is None
    assert arch.archived_driver_id == 18
    assert arch.external_samsara_id is None

    # Immutability check
    with pytest.raises(dataclasses.FrozenInstanceError):
        cast(Any, sched).display_label = "Mutated"


def test_canonical_driver_identity_rejects_invalid_combinations() -> None:
    # Wrong namespace prefix
    with pytest.raises(ValueError, match="namespaced"):
        CanonicalDriverIdentity(
            kind=DriverIdentityKind.SCHEDULER,
            canonical_key="archived:1",
            display_label="Alex",
            scheduler_driver_name="Alex",
        )
    # Missing scheduler_driver_name
    with pytest.raises(ValueError, match="scheduler_driver_name"):
        CanonicalDriverIdentity(
            kind=DriverIdentityKind.SCHEDULER,
            canonical_key="scheduler:alex",
            display_label="Alex",
        )
    # Mutual exclusivity violation
    with pytest.raises(ValueError, match="archived_driver_id"):
        CanonicalDriverIdentity(
            kind=DriverIdentityKind.SCHEDULER,
            canonical_key="scheduler:alex",
            display_label="Alex",
            scheduler_driver_name="Alex",
            archived_driver_id=1,
        )
    # Archived missing id
    with pytest.raises(ValueError, match="archived_driver_id"):
        CanonicalDriverIdentity(
            kind=DriverIdentityKind.ARCHIVED,
            canonical_key="archived:1",
            display_label="D18",
        )
    # Non-positive archived id
    with pytest.raises(ValueError, match=">= 1"):
        CanonicalDriverIdentity.for_archived(0, "D18")
    # Untyped kind string
    with pytest.raises(TypeError, match="DriverIdentityKind"):
        CanonicalDriverIdentity(
            kind=cast(Any, "scheduler"),
            canonical_key="scheduler:alex",
            display_label="Alex",
            scheduler_driver_name="Alex",
        )


# ==============================================================================
# 3. DATE WINDOW & POLICY CONFIG
# ==============================================================================


def test_date_window_and_policy_config_valid_and_rejections() -> None:
    win = DateWindow(start_date=date(2026, 12, 9), end_date=date(2026, 12, 22))
    assert win.num_days == 14
    assert win.contains(date(2026, 12, 9)) is True
    assert win.contains(date(2026, 12, 22)) is True
    assert win.contains(date(2026, 12, 8)) is False
    assert win.contains(date(2026, 12, 23)) is False

    # Reversed dates rejected
    with pytest.raises(ValueError, match="start_date"):
        DateWindow(start_date=date(2026, 12, 22), end_date=date(2026, 12, 9))
    # datetime passed as date rejected (preserves PT date vs UTC instant semantics)
    with pytest.raises(TypeError, match="datetime.date"):
        DateWindow(
            start_date=cast(Any, datetime(2026, 12, 9, tzinfo=UTC)),
            end_date=date(2026, 12, 22),
        )

    pol = PerformancePolicyConfig()
    assert pol.use_scorecard_ranking_inputs is False
    assert pol.driving_target_minutes == 390
    assert pol.driving_target_seconds == 23_400
    assert pol.min_performance_shifts == 5
    assert pol.morning_shift_start_time == time(6, 0)
    assert pol.shift_midpoint_cutoff_time == time(12, 0)
    assert pol.afternoon_shift_start_time == time(14, 30)
    assert pol.short_shift_display_minutes == 360
    assert pol.short_shift_display_seconds == 21_600
    assert pol.scorecard_drive_weight == Decimal(50)
    assert pol.scorecard_on_time_weight == Decimal(30)
    assert pol.scorecard_speed_weight == Decimal(20)
    assert pol.scorecard_target_weight == Decimal(0)
    assert pol.scorecard_incomplete_weight == Decimal(0)

    # Unordered clocks rejected
    with pytest.raises(ValueError, match="strict ordering"):
        PerformancePolicyConfig(
            morning_shift_start_time=time(12, 0),
            shift_midpoint_cutoff_time=time(12, 0),
            afternoon_shift_start_time=time(14, 30),
        )
    # Timezone-aware time rejected
    with pytest.raises(ValueError, match="naive local PT time"):
        PerformancePolicyConfig(morning_shift_start_time=time(6, 0, tzinfo=UTC))
    # Non-positive target / min_shifts / short threshold rejected
    with pytest.raises(ValueError, match=">= 1"):
        PerformancePolicyConfig(driving_target_minutes=0)
    with pytest.raises(ValueError, match=">= 1"):
        PerformancePolicyConfig(min_performance_shifts=0)
    with pytest.raises(TypeError, match="int"):
        PerformancePolicyConfig(min_performance_shifts=cast(Any, True))
    # Negative or nonfinite Decimal weights rejected
    with pytest.raises(ValueError, match=">= 0"):
        PerformancePolicyConfig(scorecard_drive_weight=Decimal(-1))
    with pytest.raises(ValueError, match="finite"):
        PerformancePolicyConfig(scorecard_speed_weight=Decimal("NaN"))
    with pytest.raises(ValueError, match="finite"):
        PerformancePolicyConfig(scorecard_on_time_weight=Decimal("Infinity"))


# ==============================================================================
# 4. SHIFTS: UTC vs PT DATE, UNKNOWN None vs 0, IMPOSSIBLE INTERVALS
# ==============================================================================


def test_shift_input_and_record_unknown_vs_zero_and_utc_normalization() -> None:
    ident = CanonicalDriverIdentity.for_scheduler("Alex")
    # PT-aware datetimes normalize to UTC while PT shift_date remains 2026-12-09
    dep_pt = datetime(2026, 12, 9, 6, 5, tzinfo=PT_OFFSET)
    ret_pt = datetime(2026, 12, 9, 14, 30, tzinfo=PT_OFFSET)

    # Unknown on_duty_seconds=None vs known 0
    shift_unknown = SamsaraShiftInput(
        driver_identity=ident,
        shift_date=date(2026, 12, 9),
        driving_seconds=22_500,
        break_seconds=3_600,
        speeding_seconds=0,
        on_duty_seconds=None,
        speed_tracked_seconds=None,
        first_drive_departure_utc=dep_pt,
        last_drive_return_utc=ret_pt,
        duty_record_incomplete=True,
        quality_codes=(
            ShiftQualityCode.DUTY_LOG_INCOMPLETE,
            ShiftQualityCode.MISSING_SPEED_TRACKED_DENOMINATOR,
        ),
    )
    assert shift_unknown.on_duty_seconds is None
    assert shift_unknown.speed_tracked_seconds is None
    assert shift_unknown.first_drive_departure_utc is not None
    assert shift_unknown.first_drive_departure_utc.tzinfo is UTC
    assert shift_unknown.first_drive_departure_utc.hour == 14  # 06:05 PST == 14:05 UTC

    shift_zero = SamsaraShiftRecordDTO(
        driver_identity=ident,
        shift_date=date(2026, 12, 9),
        driving_seconds=0,
        break_seconds=0,
        speeding_seconds=0,
        on_duty_seconds=0,
        speed_tracked_seconds=0,
        natural_shift_key="scheduler:alex|2026-12-09|1",
        shift_record_id=10,
        source_import_batch_id=1,
        last_updated_batch_id=1,
        version=1,
    )
    assert shift_zero.on_duty_seconds == 0
    assert shift_zero.speed_tracked_seconds == 0
    assert shift_zero.on_duty_seconds is not None


def test_shift_rejects_naive_datetimes_negative_durations_and_impossible_intervals() -> (
    None
):
    ident = CanonicalDriverIdentity.for_scheduler("Alex")

    # Naive datetime rejected
    with pytest.raises(ValueError, match="timezone-aware"):
        SamsaraShiftInput(
            driver_identity=ident,
            shift_date=date(2026, 12, 9),
            driving_seconds=100,
            break_seconds=0,
            speeding_seconds=0,
            on_duty_start_utc=datetime(2026, 12, 9, 6, 0),
        )

    # off_duty < on_duty rejected
    with pytest.raises(ValueError, match="off_duty_utc"):
        SamsaraShiftInput(
            driver_identity=ident,
            shift_date=date(2026, 12, 9),
            driving_seconds=100,
            break_seconds=0,
            speeding_seconds=0,
            on_duty_start_utc=datetime(2026, 12, 9, 15, 0, tzinfo=UTC),
            off_duty_utc=datetime(2026, 12, 9, 14, 0, tzinfo=UTC),
        )

    # last_drive_return < first_drive_departure rejected
    with pytest.raises(ValueError, match="last_drive_return_utc"):
        SamsaraShiftInput(
            driver_identity=ident,
            shift_date=date(2026, 12, 9),
            driving_seconds=100,
            break_seconds=0,
            speeding_seconds=0,
            first_drive_departure_utc=datetime(2026, 12, 9, 15, 0, tzinfo=UTC),
            last_drive_return_utc=datetime(2026, 12, 9, 14, 59, tzinfo=UTC),
        )

    # Negative durations rejected
    for bad_kw in (
        {"driving_seconds": -1},
        {"break_seconds": -5},
        {"speeding_seconds": -1},
        {"on_duty_seconds": -60},
        {"speed_tracked_seconds": -1},
    ):
        kwargs: dict[str, Any] = {
            "driver_identity": ident,
            "shift_date": date(2026, 12, 9),
            "driving_seconds": 60,
            "break_seconds": 0,
            "speeding_seconds": 0,
        }
        kwargs.update(bad_kw)
        with pytest.raises(ValueError, match=">= 0"):
            SamsaraShiftInput(**kwargs)

    # Impossible speeding > tracked rejected
    with pytest.raises(ValueError, match="cannot exceed speed_tracked_seconds"):
        SamsaraShiftInput(
            driver_identity=ident,
            shift_date=date(2026, 12, 9),
            driving_seconds=3600,
            break_seconds=0,
            speeding_seconds=120,
            speed_tracked_seconds=60,
        )

    # Bool passed as int rejected
    with pytest.raises(TypeError, match="int"):
        SamsaraShiftInput(
            driver_identity=ident,
            shift_date=date(2026, 12, 9),
            driving_seconds=cast(Any, True),
            break_seconds=0,
            speeding_seconds=0,
        )

    # Untyped quality code rejected
    with pytest.raises(TypeError, match="ShiftQualityCode"):
        SamsaraShiftInput(
            driver_identity=ident,
            shift_date=date(2026, 12, 9),
            driving_seconds=60,
            break_seconds=0,
            speeding_seconds=0,
            quality_codes=cast(Any, ("duty_log_incomplete",)),
        )


# ==============================================================================
# 5. CSV SUMMARIES & THREE-TIER PREVIEW CONTRACTS
# ==============================================================================


def test_summaries_and_three_tier_preview_validation() -> None:
    ident = CanonicalDriverIdentity.for_scheduler("Alex")
    win = DateWindow(date(2026, 12, 9), date(2026, 12, 22))

    drv_sum = SamsaraDriverSummaryDTO(
        source_identity_key="name:alex",
        source_driver_name="Alex",
        driver_status="Active",
        reporting_window=win,
        total_shifts_worked=6,
        total_drive_seconds=135_000,
        pooled_speeding_pct=Decimal("0.40"),
        pooled_speeding_precision=2,
        resolved_identity=ident,
        validation_result=SummaryValidationResult.VALIDATED,
        covered_row_fingerprint="sha256:abc",
    )
    assert drv_sum.pooled_speeding_pct == Decimal("0.40")

    # Reject nonfinite / out-of-range percentage
    with pytest.raises(ValueError, match="<= 100"):
        SamsaraDriverSummaryDTO(
            source_identity_key="name:alex",
            source_driver_name="Alex",
            driver_status="Active",
            reporting_window=win,
            total_shifts_worked=1,
            total_drive_seconds=3600,
            pooled_speeding_pct=Decimal("101.0"),
        )

    hub_sum = SamsaraHubSummaryDTO(
        metric_name="Total driving duration",
        value_text="631:10",
        unit="seconds",
        duration_seconds=2_272_200,
        validation_result=SummaryValidationResult.VALIDATED,
        validation_delta=Decimal(0),
    )
    assert hub_sum.duration_seconds == 2_272_200

    # DriverValidationStatus rejects bridge=True when not VALIDATED
    with pytest.raises(ValueError, match="VALIDATED"):
        DriverValidationStatus(
            source_identity_key="name:alex",
            driver_label="Alex",
            validation_result=SummaryValidationResult.MISMATCHED,
            speed_bridge_eligible=True,
        )

    # IdentityDecision validation
    dec_map = IdentityDecision(
        source_identity_key="name:alex",
        action=IdentityResolutionAction.MAP,
        target_scheduler_driver_name="Alex",
    )
    assert dec_map.target_scheduler_driver_name == "Alex"
    with pytest.raises(ValueError, match="target_scheduler_driver_name"):
        IdentityDecision(
            source_identity_key="name:alex",
            action=IdentityResolutionAction.MAP,
        )
    with pytest.raises(ValueError, match="archived_driver_id"):
        IdentityDecision(
            source_identity_key="name:d18",
            action=IdentityResolutionAction.ARCHIVE,
        )

    # Three-tier PreviewResult count and highest_severity consistency
    red_issue = PreviewIssue(
        issue_id="iss-1",
        severity=PreviewSeverity.RED,
        code="UNMAPPED_DRIVER",
        filename="shifts.csv",
        physical_row=4,
        field_name="Driver name",
        driver_or_shift_alias="Unknown Driver",
        reason="No mapping selected",
        remedy="Choose Map, Archive, or Skip",
        source=CsvFileKind.SHIFT_RECORDS,
    )
    yellow_issue = PreviewIssue(
        issue_id="iss-2",
        severity=PreviewSeverity.YELLOW,
        code="MISSING_SPEED_TRACKED",
        filename="shifts.csv",
        reason="Missing speed-tracked denominator",
        source=CsvFileKind.SHIFT_RECORDS,
    )
    preview = ImportPreviewResult(
        issues=(red_issue, yellow_issue),
        red_count=1,
        yellow_count=1,
        green_blue_count=0,
        highest_severity=PreviewSeverity.RED,
        shift_diffs=(),
        identity_candidates=(
            IdentityCandidate(
                source_identity_key="name:unknown",
                source_driver_name="Unknown Driver",
                shift_count=2,
            ),
        ),
        ranking_impact=(
            RankingImpactEntry(
                driver_name="Alex",
                shift_type="Morning",
                mode="scorecard",
                before_rank=2,
                after_rank=1,
                before_score=82.5,
                after_score=86.25,
                before_tier=1,
                after_tier=1,
            ),
        ),
        driver_validations=(),
        hub_summaries=(hub_sum,),
        covered_window=win,
        preview_fingerprint="fp-123",
        source_digest="sha256:deadbeef",
        actor="mgr@example.com",
        rule_version="v1",
        file_kinds_present=(CsvFileKind.SHIFT_RECORDS, CsvFileKind.HUB_SUMMARY),
    )
    assert preview.is_blocked is True
    assert preview.requires_yellow_ack is False
    assert preview.yellow_issue_ids == ("iss-2",)
    assert (
        PreviewSeverity.RED.rank
        > PreviewSeverity.YELLOW.rank
        > PreviewSeverity.GREEN_BLUE.rank
    )

    # Mismatched tier counts or highest_severity rejected
    with pytest.raises(ValueError, match="Issue tier counts"):
        ImportPreviewResult(
            issues=(yellow_issue,),
            red_count=0,
            yellow_count=0,
            green_blue_count=0,
            highest_severity=PreviewSeverity.YELLOW,
            shift_diffs=(),
            identity_candidates=(),
            ranking_impact=(),
            driver_validations=(),
            hub_summaries=(),
            covered_window=win,
            preview_fingerprint="fp",
            source_digest="dig",
            actor="mgr@example.com",
            rule_version="v1",
        )
    with pytest.raises(ValueError, match="highest_severity"):
        ImportPreviewResult(
            issues=(yellow_issue,),
            red_count=0,
            yellow_count=1,
            green_blue_count=0,
            highest_severity=PreviewSeverity.GREEN_BLUE,
            shift_diffs=(),
            identity_candidates=(),
            ranking_impact=(),
            driver_validations=(),
            hub_summaries=(),
            covered_window=win,
            preview_fingerprint="fp",
            source_digest="dig",
            actor="mgr@example.com",
            rule_version="v1",
        )

    # ShiftDiffRecord UPDATE requires both before and after
    with pytest.raises(ValueError, match="both before and after"):
        ShiftDiffRecord(
            logical_shift_key="k1",
            operation=ShiftDiffOperation.UPDATE,
            shift_date=date(2026, 12, 9),
        )


# ==============================================================================
# 6. EXCEPTIONS, OPERATIONAL DEFAULTS, ATTENDANCE & CANCELLATIONS
# ==============================================================================


def test_exception_categories_and_operational_defaults() -> None:
    assert len(PerformanceExceptionCategory) == 12
    assert OPERATIONAL_EXCUSED_DEFAULT_CATEGORIES == frozenset(
        {
            PerformanceExceptionCategory.VEHICLE_FAILURE,
            PerformanceExceptionCategory.WEATHER_INTERRUPTION,
            PerformanceExceptionCategory.MANDATORY_MEETING,
            PerformanceExceptionCategory.TRAINING,
            PerformanceExceptionCategory.MANAGEMENT_DIRECTED,
            PerformanceExceptionCategory.SAFETY_FATIGUE_RETURN,
        }
    )

    for cat in PerformanceExceptionCategory:
        flags = ExceptionExclusionFlags.default_for_category(cat)
        if cat in OPERATIONAL_EXCUSED_DEFAULT_CATEGORIES:
            assert ExceptionExclusionFlags.default_is_excused(cat) is True
            assert flags.exclude_from_attendance is True
            assert flags.exclude_from_punctuality is False
            assert flags.exclude_from_drive_time is True
            assert flags.exclude_from_target_rate is True
            assert flags.exclude_from_incomplete_rate is True
        else:
            assert ExceptionExclusionFlags.default_is_excused(cat) is False
            assert flags == ExceptionExclusionFlags()

    ident = CanonicalDriverIdentity.for_scheduler("Alex")
    # OTHER requires custom_reason
    with pytest.raises(ValueError, match="custom_reason"):
        PerformanceExceptionDTO(
            driver_identity=ident,
            shift_date=date(2026, 12, 10),
            category=PerformanceExceptionCategory.OTHER,
            is_excused=False,
            exclusion_flags=ExceptionExclusionFlags(),
        )

    exc = PerformanceExceptionDTO(
        driver_identity=ident,
        shift_date=date(2026, 12, 10),
        category=PerformanceExceptionCategory.VEHICLE_FAILURE,
        is_excused=True,
        exclusion_flags=ExceptionExclusionFlags.default_for_category(
            PerformanceExceptionCategory.VEHICLE_FAILURE
        ),
        duration_minutes=45,
    )
    assert exc.is_excused is True

    audit = PerformanceExceptionAuditDTO(
        exception_id=1,
        actor="mgr@example.com",
        action="create",
        created_at_utc=datetime(2026, 12, 10, 18, 0, tzinfo=UTC),
        before_payload=None,
        after_payload={"category": "vehicle_failure"},
    )
    assert audit.action == "create"

    with pytest.raises(ValueError, match="action"):
        PerformanceExceptionAuditDTO(
            exception_id=1,
            actor="mgr@example.com",
            action="unknown_action",
            created_at_utc=datetime(2026, 12, 10, 18, 0, tzinfo=UTC),
        )

    # Verified attendance & cancellation requests
    att = VerifiedAttendanceEventDTO(
        event_kind="tardiness",
        driver_identity=ident,
        shift_date=date(2026, 12, 10),
        is_excused=False,
        incident_category="Unexcused",
        minutes_late=12,
    )
    assert att.minutes_late == 12
    with pytest.raises(ValueError, match=">= 0"):
        VerifiedAttendanceEventDTO(
            event_kind="tardiness",
            driver_identity=ident,
            shift_date=date(2026, 12, 10),
            is_excused=False,
            incident_category="Unexcused",
            minutes_late=-1,
        )

    # Requests cannot be marked as proven absences
    with pytest.raises(ValueError, match="is_proven_absence"):
        CancellationEventDTO(
            source_kind="time_off_request",
            driver_identity=ident,
            shift_date=date(2026, 12, 11),
            status="Approved",
            is_proven_absence=True,
        )


# ==============================================================================
# 7. COACHING, SNAPSHOTS, METRICS & PROJECTIONS
# ==============================================================================


def test_coaching_snapshots_and_projections() -> None:
    ident = CanonicalDriverIdentity.for_scheduler("Alex")
    win = DateWindow(date(2026, 12, 9), date(2026, 12, 22))
    now_utc = datetime(2026, 12, 23, 18, 0, tzinfo=UTC)

    coaching = DriverCoachingRecordDTO(
        driver_identity=ident,
        coaching_date=date(2026, 12, 22),
        agreed_objectives="Maintain consistent morning departures",
        manager_notes="CONFIDENTIAL_CANARY_NOTE",
        follow_up_date=date(2026, 12, 29),
        status=CoachingStatus.IN_PROGRESS,
    )
    assert coaching.status is CoachingStatus.IN_PROGRESS

    with pytest.raises(ValueError, match="follow_up_date"):
        DriverCoachingRecordDTO(
            driver_identity=ident,
            coaching_date=date(2026, 12, 22),
            agreed_objectives="Goal",
            follow_up_date=date(2026, 12, 21),
        )
    with pytest.raises(TypeError, match="CoachingStatus"):
        DriverCoachingRecordDTO(
            driver_identity=ident,
            coaching_date=date(2026, 12, 22),
            agreed_objectives="Goal",
            status=cast(Any, "Closed"),
        )

    rev_snap = PerformanceReviewSnapshotDTO(
        driver_identity=ident,
        as_of_utc=now_utc,
        window=win,
        actor="mgr@example.com",
        kpi_payload={"avg_drive_s": 21_840},
        eligibility_payload={"drive_n": 10},
        source_batch_ids=(1,),
    )
    assert rev_snap.source_batch_ids == (1,)

    rank_entry = RankingDriverSnapshotEntryDTO(
        driver_name="Alex",
        shift_type="Morning",
        tier=1,
        in_grace_period=False,
        computed_shift_rank=1,
        final_shift_rank=1,
        performance_score=86.25,
        attendance_reliability_pct=98.0,
        eff_min_wkly=3,
        eff_max_wkly=5,
        hard_min_wkly=2,
    )
    rank_snap = RankingSnapshotDTO(
        event_id="evt-001",
        cause="samsara_import_commit",
        actor="mgr@example.com",
        created_at_utc=now_utc,
        window=win,
        mode="scorecard",
        policy_payload={"driving_target_minutes": 390},
        weights_payload={"drive": "50"},
        input_summary_payload={"shifts": 104},
        driver_entries=(rank_entry,),
        source_import_batch_id=1,
    )
    assert len(rank_snap.driver_entries) == 1

    # Nonfinite float rejected in MetricValueWithEligibility
    with pytest.raises(ValueError, match="finite"):
        MetricValueWithEligibility(metric_key="credited_drive", raw_value=math.nan)

    # Safety provenance invariants
    with pytest.raises(ValueError, match="must be None"):
        DriverSafetySummaryDTO(
            total_speeding_seconds=100,
            pooled_speeding_pct=0.40,
            provenance=SpeedingProvenance.UNAVAILABLE,
        )
    with pytest.raises(ValueError, match="positive total_speed_tracked_seconds"):
        DriverSafetySummaryDTO(
            total_speeding_seconds=0,
            total_speed_tracked_seconds=0,
            pooled_speeding_pct=0.0,
            provenance=SpeedingProvenance.EXACT_SHIFT,
        )

    safety_exact = DriverSafetySummaryDTO(
        total_speeding_seconds=8_880,
        total_speed_tracked_seconds=2_205_660,
        pooled_speeding_pct=0.4026,
        provenance=SpeedingProvenance.EXACT_SHIFT,
        eligible_n=104,
    )
    prod = DriverProductivitySummaryDTO(
        total_shifts=10,
        raw_total_driving_seconds=225_000,
        raw_avg_driving_seconds=22_500.0,
        adjusted_eligible_drive_n=10,
        adjusted_total_driving_seconds=225_000,
        adjusted_avg_driving_seconds=22_500.0,
        credited_avg_driving_seconds=22_500.0,
        credited_drive_score_pct=96.15,
        duty_eligible_n=9,
        duty_incomplete_n=1,
        total_on_duty_seconds=230_000,
        avg_on_duty_seconds=25_555.5,
        break_n=10,
        total_break_seconds=36_000,
        avg_break_seconds=3_600.0,
        departure_delay=DepartureDelaySummaryDTO(
            qualifying_n=9, excluded_secondary_or_outlier_n=1, avg_delay_minutes=4.5
        ),
    )
    cov = DataCoverageDTO(
        window=win,
        latest_shift_date=date(2026, 12, 22),
        days_with_data=10,
        total_shifts=10,
        complete_duty_shifts=9,
        incomplete_duty_shifts=1,
        speed_tracked_shifts=10,
    )
    scorecard = DriverScorecardProjection(
        driver_identity=ident,
        shift_type="Morning",
        is_active_roster=True,
        window=win,
        productivity=prod,
        attendance=DriverAttendanceSummaryDTO(
            total_scheduled_shifts=10, on_time_pct=90.0
        ),
        safety=safety_exact,
        coverage=cov,
        period_deltas=(
            PeriodDeltaDTO(
                metric_key="avg_drive",
                current_value=22500.0,
                previous_value=22000.0,
                delta_value=500.0,
                unit="seconds",
            ),
        ),
    )
    assert scorecard.productivity.duty_eligible_n == 9

    hub_row = HubOverviewRowDTO(
        driver_identity=ident,
        shift_type="Morning",
        is_active_roster=True,
        total_shifts=10,
        raw_avg_driving_seconds=22_500.0,
        adjusted_avg_driving_seconds=22_500.0,
        credited_drive_score_pct=96.15,
        avg_on_duty_seconds=25_555.5,
        duty_eligible_n=9,
        avg_break_seconds=3_600.0,
        pooled_speeding_pct=0.4026,
        speeding_provenance=SpeedingProvenance.EXACT_SHIFT,
        on_time_pct=90.0,
        attendance_reliability_pct=100.0,
        target_attainment_pct=80.0,
    )
    hub_proj = HubOverviewProjection(
        window=win,
        rows=(hub_row,),
        coverage=cov,
        total_active_drivers_with_activity=1,
        total_archived_drivers_with_activity=0,
        total_shifts=10,
        hub_total_driving_seconds=225_000,
        hub_avg_driving_seconds=22_500.0,
        hub_duty_eligible_n=9,
        hub_avg_on_duty_seconds=25_555.5,
        hub_avg_break_seconds=3_600.0,
        hub_total_speeding_seconds=8_880,
        hub_total_speed_tracked_seconds=2_205_660,
        hub_pooled_speeding_pct=0.4026,
        hub_speeding_provenance=SpeedingProvenance.EXACT_SHIFT,
    )
    assert len(hub_proj.rows) == 1

    rank_in = ScorecardMetricInputsDTO(
        driver_name="Alex",
        credited_drive_score=MetricValueWithEligibility(
            "credited_drive",
            adjusted_value=90.38,
            eligible_n=6,
            raw_n=6,
            is_eligible=True,
        ),
        on_time_pct=MetricValueWithEligibility(
            "on_time_pct", adjusted_value=95.0, eligible_n=6, raw_n=6, is_eligible=True
        ),
        pooled_speeding_pct=MetricValueWithEligibility(
            "pooled_speeding_pct",
            is_eligible=False,
            skipped_reason=MetricSkipReason.UNAVAILABLE,
        ),
        target_attainment_pct=MetricValueWithEligibility(
            "target_attainment_pct",
            is_eligible=False,
            skipped_reason=MetricSkipReason.ZERO_WEIGHT,
        ),
        short_shift_rate_pct=MetricValueWithEligibility(
            "short_shift_rate_pct",
            is_eligible=False,
            skipped_reason=MetricSkipReason.ZERO_WEIGHT,
        ),
    )
    assert rank_in.pooled_speeding_pct.skipped_reason is MetricSkipReason.UNAVAILABLE


# ==============================================================================
# 8. EMPLOYEE PRINT ALLOWLIST DTO (`D-014i`)
# ==============================================================================


def test_employee_print_scorecard_dto_strict_allowlist() -> None:
    """Print DTO and all nested sub-DTOs must structurally exclude private/ranking/internal fields."""
    print_dto_classes = (
        EmployeePrintScorecardDTO,
        EmployeePrintAttendanceDTO,
        EmployeePrintProductivityDTO,
        EmployeePrintSafetyDTO,
        EmployeePrintShiftFactDTO,
        EmployeePrintObjectiveDTO,
        EmployeePrintHubAveragesDTO,
        EmployeePrintSignOffDTO,
    )
    forbidden_field_names = {
        "manager_notes",
        "notes",
        "raw_reason",
        "custom_reason",
        "override_reason",
        "tier",
        "rank",
        "computed_shift_rank",
        "final_shift_rank",
        "performance_score",
        "eff_min_wkly",
        "eff_max_wkly",
        "hard_min_wkly",
        "other_drivers",
        "shift_record_id",
        "source_import_batch_id",
        "last_updated_batch_id",
        "batch_id",
        "archived_driver_id",
        "external_samsara_id",
        "canonical_key",
    }
    for cls in print_dto_classes:
        field_names = {f.name for f in dataclasses.fields(cls)}
        overlap = field_names & forbidden_field_names
        assert not overlap, f"{cls.__name__} exposes forbidden print fields: {overlap}"

    # Valid end-to-end construction
    win = DateWindow(date(2026, 12, 9), date(2026, 12, 22))
    dto = EmployeePrintScorecardDTO(
        employee_name="Alex",
        window=win,
        attendance=EmployeePrintAttendanceDTO(
            scheduled_shifts=10,
            unexcused_absences=0,
            excused_absences=1,
            unexcused_tardies=1,
            excused_tardies=0,
            on_time_pct=88.9,
            total_minutes_late=10,
            avg_minutes_late=10.0,
        ),
        productivity=EmployeePrintProductivityDTO(
            total_shifts=9,
            raw_avg_driving_seconds=22_000.0,
            adjusted_avg_driving_seconds=23_400.0,
            avg_on_duty_seconds=25_800.0,
            duty_eligible_n=8,
            avg_break_seconds=3_600.0,
            shifts_gte_target=6,
            driving_target_minutes=390,
            shifts_lt_6h=1,
            avg_departure_delay_minutes=3.5,
            departure_delay_n=8,
        ),
        safety=EmployeePrintSafetyDTO(
            total_speeding_seconds=120,
            pooled_speeding_pct=0.25,
            provenance_label="Exact (Shift-Level)",
        ),
        shift_facts=(
            EmployeePrintShiftFactDTO(
                shift_date=date(2026, 12, 9),
                driving_seconds=23_700,
                on_duty_seconds=None,
                break_seconds=3_600,
                speeding_seconds=0,
                duty_record_incomplete=True,
                status_label="Duty log incomplete",
            ),
        ),
        agreed_objectives=(
            EmployeePrintObjectiveDTO(
                coaching_date=date(2026, 12, 22),
                agreed_objectives="Target 6:30+ drive time on morning runs",
                status=CoachingStatus.OPEN,
                follow_up_date=date(2026, 12, 29),
            ),
        ),
        hub_averages=EmployeePrintHubAveragesDTO(
            hub_avg_driving_seconds=21_840.0,
            hub_avg_on_duty_seconds=25_740.0,
            hub_avg_break_seconds=3_840.0,
            hub_pooled_speeding_pct=0.40,
        ),
        sign_off=EmployeePrintSignOffDTO(review_date=date(2026, 12, 23)),
    )
    assert dto.employee_name == "Alex"
    assert dto.shift_facts[0].on_duty_seconds is None
