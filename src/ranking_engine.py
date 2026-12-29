"""Pure Python hierarchical driver ranking, Two-Tier reliability bounds, and safe CSV I/O.

Attendance reliability determines scheduling priority tiers (Tier 1 before Tier 2) and
breaks exact Performance Score ties, while active performance metrics (excluding
attendance reliability) compute each driver's weighted Performance Score within their tier.

Zero `streamlit` and zero SQLAlchemy/DB imports — safe for headless solver threads,
async background loops, and deterministic unit testing (`D-013`).
"""

from __future__ import annotations

import csv
import io
import math
import statistics
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import time
from decimal import Decimal, InvalidOperation

from src.models import DriverProfile, normalize_driver_name
from src.performance_models import (
    MetricSkipReason,
    MetricValueWithEligibility,
    PerformancePolicyConfig,
    ScorecardMetricInputsDTO,
    SpeedingProvenance,
)

BUILTIN_METRIC_ATTENDANCE_RELIABILITY: str = "attendance_reliability_pct"
BUILTIN_METRIC_ON_TIME: str = "on_time_pct"
BUILTIN_METRIC_AVAIL_DAYS: str = "available_days_per_wk"

SCORECARD_METRIC_CREDITED_DRIVE: str = "credited_drive_score"
SCORECARD_METRIC_ON_TIME: str = BUILTIN_METRIC_ON_TIME
SCORECARD_METRIC_POOLED_SPEEDING: str = "pooled_speeding_pct"
SCORECARD_METRIC_TARGET_ATTAINMENT: str = "target_attainment_pct"
SCORECARD_METRIC_SHORT_SHIFT_RATE: str = "short_shift_rate_pct"

VALID_SCORECARD_SPEEDING_PROVENANCES: frozenset[str] = frozenset(
    {
        SpeedingProvenance.EXACT_SHIFT.value,
        SpeedingProvenance.VALIDATED_CSV1_BRIDGE.value,
    }
)

BUILTIN_METRIC_KEYS: frozenset[str] = frozenset(
    {
        BUILTIN_METRIC_ATTENDANCE_RELIABILITY,
        BUILTIN_METRIC_ON_TIME,
        BUILTIN_METRIC_AVAIL_DAYS,
    }
)

DIRECTION_HIGHER_IS_BETTER: str = "higher_is_better"
DIRECTION_LOWER_IS_BETTER: str = "lower_is_better"
VALID_DIRECTIONS: frozenset[str] = frozenset(
    {DIRECTION_HIGHER_IS_BETTER, DIRECTION_LOWER_IS_BETTER}
)

NORM_MODE_PERCENT_0_100: str = "percent_0_100"
NORM_MODE_FLEET_MINMAX: str = "fleet_minmax"
VALID_NORMALIZATION_MODES: frozenset[str] = frozenset(
    {NORM_MODE_PERCENT_0_100, NORM_MODE_FLEET_MINMAX}
)

TIER1_THRESHOLD_PRESETS: tuple[float, ...] = (100.0, 95.0, 90.0)
NEUTRAL_NORMALIZED_SCORE: float = 50.0
MAX_SCORECARD_WEIGHT: Decimal = Decimal("999.9999")
_SCORECARD_WEIGHT_QUANT: Decimal = Decimal("0.0001")
_FORMULA_MARKER_CHARS: tuple[str, ...] = ("=", "+", "-", "@")
_FORMULA_INJECTION_PREFIXES: tuple[str, ...] = ("=", "+", "-", "@", "\t", "\r", "\n")


def _canonical_driver_key(name: str) -> str:
    """Returns the case-insensitive canonical alias key for driver-name lookups."""
    return normalize_driver_name(name).strip().lower()


def _require_finite_float(value: float, field_name: str) -> float:
    try:
        coerced = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"{field_name} must be a finite number, got {value!r}"
        ) from exc
    if not math.isfinite(coerced):
        raise ValueError(f"{field_name} must be finite, got {value!r}")
    return coerced


def _require_scorecard_weight(value: Decimal | float | str, field_name: str) -> Decimal:
    """Validates a non-negative finite scorecard weight fitting `Numeric(7, 4)`."""
    if isinstance(value, bool):
        raise TypeError(f"{field_name} must be a finite Decimal, got bool")
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{field_name} must be finite, got {value!r}")
        dec = Decimal(str(value))
    elif isinstance(value, Decimal):
        dec = value
    elif isinstance(value, (int, str)):
        try:
            dec = Decimal(str(value).strip())
        except (InvalidOperation, ValueError) as exc:
            raise ValueError(
                f"{field_name} must be a valid Decimal, got {value!r}"
            ) from exc
    else:
        raise TypeError(
            f"{field_name} must be a Decimal, int, float, or str, got {type(value).__name__}"
        )
    if not dec.is_finite():
        raise ValueError(f"{field_name} must be finite, got {value!r}")
    if dec < Decimal(0):
        raise ValueError(f"{field_name} must be >= 0, got {dec}")
    if dec > MAX_SCORECARD_WEIGHT:
        raise ValueError(f"{field_name} must be <= {MAX_SCORECARD_WEIGHT}, got {dec}")
    if dec != dec.quantize(_SCORECARD_WEIGHT_QUANT):
        raise ValueError(f"{field_name} must have at most 4 decimal places, got {dec}")
    return dec


@dataclass(frozen=True)
class RankingPolicyConfig:
    """Two-Tier attendance reliability, weighted ranking, and scorecard policy (`D-013`, `D-014`)."""

    enabled: bool = True
    tier1_reliability_threshold: float = 95.0
    tier2_floor_reliability_pct: float = 70.0
    tardy_weight: float = 0.5
    lookback_days: int = 60
    min_scheduled_shifts_for_tier2: int = 5
    legacy_review_acknowledged: bool = False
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
        t1 = _require_finite_float(
            self.tier1_reliability_threshold, "tier1_reliability_threshold"
        )
        t2 = _require_finite_float(
            self.tier2_floor_reliability_pct, "tier2_floor_reliability_pct"
        )
        tw = _require_finite_float(self.tardy_weight, "tardy_weight")
        if not (0.0 <= t1 <= 100.0):
            raise ValueError(
                f"tier1_reliability_threshold must be within [0, 100], got {t1}"
            )
        if not (0.0 <= t2 <= 100.0):
            raise ValueError(
                f"tier2_floor_reliability_pct must be within [0, 100], got {t2}"
            )
        if t2 >= t1:
            raise ValueError(
                "tier2_floor_reliability_pct must be strictly less than "
                f"tier1_reliability_threshold ({t2} >= {t1})"
            )
        if tw < 0.0:
            raise ValueError(f"tardy_weight must be >= 0.0, got {tw}")
        if int(self.lookback_days) < 1:
            raise ValueError(f"lookback_days must be >= 1, got {self.lookback_days}")
        if int(self.min_scheduled_shifts_for_tier2) < 0:
            raise ValueError(
                "min_scheduled_shifts_for_tier2 must be >= 0, "
                f"got {self.min_scheduled_shifts_for_tier2}"
            )

        w_drive = _require_scorecard_weight(
            self.scorecard_drive_weight, "scorecard_drive_weight"
        )
        w_on_time = _require_scorecard_weight(
            self.scorecard_on_time_weight, "scorecard_on_time_weight"
        )
        w_speed = _require_scorecard_weight(
            self.scorecard_speed_weight, "scorecard_speed_weight"
        )
        w_target = _require_scorecard_weight(
            self.scorecard_target_weight, "scorecard_target_weight"
        )
        w_incomplete = _require_scorecard_weight(
            self.scorecard_incomplete_weight, "scorecard_incomplete_weight"
        )

        # Reuse canonical D-014 domain validation for all 12 scorecard policy fields.
        perf_policy = PerformancePolicyConfig(
            use_scorecard_ranking_inputs=self.use_scorecard_ranking_inputs,
            driving_target_minutes=self.driving_target_minutes,
            min_performance_shifts=self.min_performance_shifts,
            morning_shift_start_time=self.morning_shift_start_time,
            afternoon_shift_start_time=self.afternoon_shift_start_time,
            shift_midpoint_cutoff_time=self.shift_midpoint_cutoff_time,
            short_shift_display_minutes=self.short_shift_display_minutes,
            scorecard_drive_weight=w_drive,
            scorecard_on_time_weight=w_on_time,
            scorecard_speed_weight=w_speed,
            scorecard_target_weight=w_target,
            scorecard_incomplete_weight=w_incomplete,
        )

        object.__setattr__(self, "enabled", bool(self.enabled))
        object.__setattr__(self, "tier1_reliability_threshold", t1)
        object.__setattr__(self, "tier2_floor_reliability_pct", t2)
        object.__setattr__(self, "tardy_weight", tw)
        object.__setattr__(self, "lookback_days", int(self.lookback_days))
        object.__setattr__(
            self,
            "min_scheduled_shifts_for_tier2",
            int(self.min_scheduled_shifts_for_tier2),
        )
        object.__setattr__(
            self, "legacy_review_acknowledged", bool(self.legacy_review_acknowledged)
        )
        object.__setattr__(
            self,
            "use_scorecard_ranking_inputs",
            perf_policy.use_scorecard_ranking_inputs,
        )
        object.__setattr__(
            self, "driving_target_minutes", perf_policy.driving_target_minutes
        )
        object.__setattr__(
            self, "min_performance_shifts", perf_policy.min_performance_shifts
        )
        object.__setattr__(
            self, "morning_shift_start_time", perf_policy.morning_shift_start_time
        )
        object.__setattr__(
            self, "afternoon_shift_start_time", perf_policy.afternoon_shift_start_time
        )
        object.__setattr__(
            self, "shift_midpoint_cutoff_time", perf_policy.shift_midpoint_cutoff_time
        )
        object.__setattr__(
            self,
            "short_shift_display_minutes",
            perf_policy.short_shift_display_minutes,
        )
        object.__setattr__(
            self, "scorecard_drive_weight", perf_policy.scorecard_drive_weight
        )
        object.__setattr__(
            self, "scorecard_on_time_weight", perf_policy.scorecard_on_time_weight
        )
        object.__setattr__(
            self, "scorecard_speed_weight", perf_policy.scorecard_speed_weight
        )
        object.__setattr__(
            self, "scorecard_target_weight", perf_policy.scorecard_target_weight
        )
        object.__setattr__(
            self,
            "scorecard_incomplete_weight",
            perf_policy.scorecard_incomplete_weight,
        )

    def to_performance_policy(self) -> PerformancePolicyConfig:
        """Projects the 12 D-014 scorecard policy fields into `PerformancePolicyConfig`."""
        return PerformancePolicyConfig(
            use_scorecard_ranking_inputs=self.use_scorecard_ranking_inputs,
            driving_target_minutes=self.driving_target_minutes,
            min_performance_shifts=self.min_performance_shifts,
            morning_shift_start_time=self.morning_shift_start_time,
            afternoon_shift_start_time=self.afternoon_shift_start_time,
            shift_midpoint_cutoff_time=self.shift_midpoint_cutoff_time,
            short_shift_display_minutes=self.short_shift_display_minutes,
            scorecard_drive_weight=self.scorecard_drive_weight,
            scorecard_on_time_weight=self.scorecard_on_time_weight,
            scorecard_speed_weight=self.scorecard_speed_weight,
            scorecard_target_weight=self.scorecard_target_weight,
            scorecard_incomplete_weight=self.scorecard_incomplete_weight,
        )


@dataclass(frozen=True)
class RankingMetricSpec:
    """Definition of a built-in or custom numeric ranking metric."""

    metric_key: str
    display_name: str
    weight: float = 0.0
    direction: str = DIRECTION_HIGHER_IS_BETTER
    normalization_mode: str = NORM_MODE_FLEET_MINMAX
    is_builtin: bool = False
    is_active: bool = True
    display_order: int = 0

    def __post_init__(self) -> None:
        key = self.metric_key.strip()
        name = self.display_name.strip()
        if not key:
            raise ValueError("metric_key must be non-empty")
        if not name:
            raise ValueError("display_name must be non-empty")
        weight_val = _require_finite_float(self.weight, f"weight({key})")
        if weight_val < 0.0:
            raise ValueError(f"weight({key}) must be >= 0.0, got {weight_val}")
        if self.direction not in VALID_DIRECTIONS:
            raise ValueError(
                f"direction({key}) must be one of {sorted(VALID_DIRECTIONS)}, "
                f"got {self.direction!r}"
            )
        if self.normalization_mode not in VALID_NORMALIZATION_MODES:
            raise ValueError(
                f"normalization_mode({key}) must be one of "
                f"{sorted(VALID_NORMALIZATION_MODES)}, got {self.normalization_mode!r}"
            )
        object.__setattr__(self, "metric_key", key)
        object.__setattr__(self, "display_name", name)
        object.__setattr__(self, "weight", weight_val)
        object.__setattr__(self, "is_builtin", bool(self.is_builtin))
        object.__setattr__(self, "is_active", bool(self.is_active))
        object.__setattr__(self, "display_order", int(self.display_order))


@dataclass(frozen=True)
class DriverAttendanceSummary:
    """Lookback attendance counts for a single driver (through hub today, `D-013d`)."""

    driver_name: str
    total_scheduled_shifts: int = 0
    unexcused_callouts: int = 0
    excused_callouts: int = 0
    unexcused_tardies: int = 0
    excused_tardies: int = 0

    def __post_init__(self) -> None:
        for attr in (
            "total_scheduled_shifts",
            "unexcused_callouts",
            "excused_callouts",
            "unexcused_tardies",
            "excused_tardies",
        ):
            val = int(getattr(self, attr))
            if val < 0:
                raise ValueError(f"{attr} must be >= 0, got {val}")
            object.__setattr__(self, attr, val)

    @property
    def effective_scheduled_shifts(self) -> int:
        """Scheduled shifts excluding excused absences (never negative)."""
        return max(0, self.total_scheduled_shifts - self.excused_callouts)


@dataclass(frozen=True)
class DriverRankOverride:
    """Manual per-driver shift rank pin (`D-013c` — pins rank only, not tier/bounds)."""

    driver_name: str
    manual_rank: int
    override_reason: str
    updated_by: str = "manager"

    def __post_init__(self) -> None:
        clean_name = normalize_driver_name(self.driver_name)
        if not clean_name:
            raise ValueError("driver_name must be non-empty")
        rank_val = int(self.manual_rank)
        if rank_val < 1:
            raise ValueError(f"manual_rank must be >= 1, got {rank_val}")
        reason = self.override_reason.strip()
        if not reason:
            raise ValueError("override_reason must be non-empty")
        object.__setattr__(self, "driver_name", clean_name)
        object.__setattr__(self, "manual_rank", rank_val)
        object.__setattr__(self, "override_reason", reason)
        object.__setattr__(self, "updated_by", self.updated_by.strip() or "manager")


@dataclass(frozen=True)
class MetricContribution:
    """Weighted contribution breakdown for one metric on a single driver's Performance Score."""

    metric_key: str
    display_name: str
    direction: str
    normalization_mode: str
    configured_weight: float
    effective_weight_share: float
    raw_value: float | None
    imputed_value: float
    normalized_score: float
    weighted_points: float
    was_imputed: bool = False
    status: str = "scored"
    eligible_n: int | None = None
    provenance: str | None = None


@dataclass(frozen=True)
class DriverRankingSnapshot:
    """Computed hierarchical ranking, reliability tier, and effective weekly bounds for one driver."""

    driver_name: str
    shift_type: str
    is_fill_in: bool
    tier: int
    in_grace_period: bool
    effective_scheduled_shifts: int
    unexcused_callouts: int
    excused_callouts: int
    unexcused_tardies: int
    excused_tardies: int
    attendance_reliability_pct: float
    on_time_pct: float
    available_days_per_wk: int
    composite_score: float
    computed_shift_rank: int
    final_shift_rank: int
    is_manually_overridden: bool
    manual_rank: int | None
    override_reason: str
    base_min_wkly: int
    base_max_wkly: int
    hard_min_wkly: int
    eff_min_wkly: int
    eff_max_wkly: int
    raw_metric_values: dict[str, float] = field(default_factory=dict)
    normalized_metric_scores: dict[str, float] = field(default_factory=dict)
    metric_contributions: tuple[MetricContribution, ...] = ()
    skipped_metrics: tuple[tuple[str, str], ...] = ()
    is_insufficient_data: bool = False

    @property
    def performance_score(self) -> float:
        """Within-tier weighted Performance Score (`0.0..100.0`), excluding attendance reliability."""
        return self.composite_score


@dataclass(frozen=True)
class CsvStatsImportResult:
    """Parsed and validated custom driver ranking values from a CSV upload."""

    values: dict[tuple[str, str], float]
    metric_keys: tuple[str, ...]
    driver_names: tuple[str, ...]
    row_count: int


def get_default_builtin_metrics() -> list[RankingMetricSpec]:
    """Returns the 3 protected built-in metric definitions.

    Attendance reliability is kept inactive (`weight=0.0`) because it governs Tier 1/Tier 2
    priority and tie-breaking rather than the weighted Performance Score; availability is
    kept disabled by default; punctuality (`on_time_pct`) defaults to weight 30.
    """
    return [
        RankingMetricSpec(
            metric_key=BUILTIN_METRIC_ATTENDANCE_RELIABILITY,
            display_name="Attendance Reliability % (Tier Gate)",
            weight=0.0,
            direction=DIRECTION_HIGHER_IS_BETTER,
            normalization_mode=NORM_MODE_PERCENT_0_100,
            is_builtin=True,
            is_active=False,
            display_order=5,
        ),
        RankingMetricSpec(
            metric_key=BUILTIN_METRIC_ON_TIME,
            display_name="On-Time Arrival %",
            weight=30.0,
            direction=DIRECTION_HIGHER_IS_BETTER,
            normalization_mode=NORM_MODE_PERCENT_0_100,
            is_builtin=True,
            is_active=True,
            display_order=2,
        ),
        RankingMetricSpec(
            metric_key=BUILTIN_METRIC_AVAIL_DAYS,
            display_name="Available Days / Wk",
            weight=0.0,
            direction=DIRECTION_HIGHER_IS_BETTER,
            normalization_mode=NORM_MODE_FLEET_MINMAX,
            is_builtin=True,
            is_active=False,
            display_order=4,
        ),
    ]


def get_default_ranking_metrics() -> list[RankingMetricSpec]:
    """Returns the default hierarchical 50/30/20 metric configuration.

    Used for default seeding and fallback evaluation; the ranking evaluation logic never
    hardcodes custom metric keys and treats these identically to any manager-configured
    custom metrics.
    """
    return [
        RankingMetricSpec(
            metric_key="shifts_finished_early",
            display_name="Shifts Finished Early %",
            weight=50.0,
            direction=DIRECTION_LOWER_IS_BETTER,
            normalization_mode=NORM_MODE_PERCENT_0_100,
            is_builtin=False,
            is_active=True,
            display_order=1,
        ),
        RankingMetricSpec(
            metric_key=BUILTIN_METRIC_ON_TIME,
            display_name="On-Time Arrival %",
            weight=30.0,
            direction=DIRECTION_HIGHER_IS_BETTER,
            normalization_mode=NORM_MODE_PERCENT_0_100,
            is_builtin=True,
            is_active=True,
            display_order=2,
        ),
        RankingMetricSpec(
            metric_key="speed_percentage",
            display_name="Speeding %",
            weight=20.0,
            direction=DIRECTION_LOWER_IS_BETTER,
            normalization_mode=NORM_MODE_FLEET_MINMAX,
            is_builtin=False,
            is_active=True,
            display_order=3,
        ),
        RankingMetricSpec(
            metric_key=BUILTIN_METRIC_AVAIL_DAYS,
            display_name="Available Days / Wk",
            weight=0.0,
            direction=DIRECTION_HIGHER_IS_BETTER,
            normalization_mode=NORM_MODE_FLEET_MINMAX,
            is_builtin=True,
            is_active=False,
            display_order=4,
        ),
        RankingMetricSpec(
            metric_key=BUILTIN_METRIC_ATTENDANCE_RELIABILITY,
            display_name="Attendance Reliability % (Tier Gate)",
            weight=0.0,
            direction=DIRECTION_HIGHER_IS_BETTER,
            normalization_mode=NORM_MODE_PERCENT_0_100,
            is_builtin=True,
            is_active=False,
            display_order=5,
        ),
    ]


def get_scorecard_ranking_metrics(
    policy: RankingPolicyConfig,
) -> list[RankingMetricSpec]:
    """Returns the 5 D-014c Stage 2 scorecard metric specs governed by `policy` weights."""
    w_drive = float(policy.scorecard_drive_weight)
    w_on_time = float(policy.scorecard_on_time_weight)
    w_speed = float(policy.scorecard_speed_weight)
    w_target = float(policy.scorecard_target_weight)
    w_incomplete = float(policy.scorecard_incomplete_weight)
    return [
        RankingMetricSpec(
            metric_key=SCORECARD_METRIC_CREDITED_DRIVE,
            display_name="Credited Drive Score %",
            weight=w_drive,
            direction=DIRECTION_HIGHER_IS_BETTER,
            normalization_mode=NORM_MODE_PERCENT_0_100,
            is_builtin=False,
            is_active=w_drive > 0.0,
            display_order=1,
        ),
        RankingMetricSpec(
            metric_key=SCORECARD_METRIC_ON_TIME,
            display_name="On-Time Arrival %",
            weight=w_on_time,
            direction=DIRECTION_HIGHER_IS_BETTER,
            normalization_mode=NORM_MODE_PERCENT_0_100,
            is_builtin=True,
            is_active=w_on_time > 0.0,
            display_order=2,
        ),
        RankingMetricSpec(
            metric_key=SCORECARD_METRIC_POOLED_SPEEDING,
            display_name="Verified Pooled Speeding %",
            weight=w_speed,
            direction=DIRECTION_LOWER_IS_BETTER,
            normalization_mode=NORM_MODE_FLEET_MINMAX,
            is_builtin=False,
            is_active=w_speed > 0.0,
            display_order=3,
        ),
        RankingMetricSpec(
            metric_key=SCORECARD_METRIC_TARGET_ATTAINMENT,
            display_name="Driving Target Attainment %",
            weight=w_target,
            direction=DIRECTION_HIGHER_IS_BETTER,
            normalization_mode=NORM_MODE_PERCENT_0_100,
            is_builtin=False,
            is_active=w_target > 0.0,
            display_order=4,
        ),
        RankingMetricSpec(
            metric_key=SCORECARD_METRIC_SHORT_SHIFT_RATE,
            display_name="Short/Incomplete Shift Rate %",
            weight=w_incomplete,
            direction=DIRECTION_LOWER_IS_BETTER,
            normalization_mode=NORM_MODE_PERCENT_0_100,
            is_builtin=False,
            is_active=w_incomplete > 0.0,
            display_order=5,
        ),
    ]


def format_metric_contribution_summary(snap: DriverRankingSnapshot) -> str:
    """Formats a concise human-readable summary of weighted Performance Score contributions."""
    if not snap.metric_contributions:
        return "—"
    scored_parts: list[str] = []
    skipped_labels: list[str] = []
    for contrib in snap.metric_contributions:
        if contrib.status in ("scored", "imputed", "zero_spread"):
            tag_parts: list[str] = []
            if contrib.status == "imputed":
                tag_parts.append("imputed")
            elif contrib.status == "zero_spread":
                tag_parts.append("neutral")
            if contrib.eligible_n is not None:
                tag_parts.append(f"n={contrib.eligible_n}")
            if contrib.provenance == SpeedingProvenance.VALIDATED_CSV1_BRIDGE.value:
                tag_parts.append("CSV 1 bridge")
            tag = f" [{', '.join(tag_parts)}]" if tag_parts else ""
            weight_pct = contrib.effective_weight_share * 100.0
            scored_parts.append(
                f"{contrib.display_name}: {contrib.weighted_points:.1f} "
                f"({contrib.normalized_score:.0f}×{weight_pct:.0f}%{tag})"
            )
        elif contrib.status == "no_data":
            skipped_labels.append(f"{contrib.display_name} [no data]")
        elif contrib.status == "insufficient_samples":
            skipped_labels.append(f"{contrib.display_name} [<2 samples]")
        elif contrib.status == MetricSkipReason.INSUFFICIENT_SAMPLE.value:
            n_suffix = (
                f" (n={contrib.eligible_n})" if contrib.eligible_n is not None else ""
            )
            skipped_labels.append(
                f"{contrib.display_name} [insufficient sample{n_suffix}]"
            )
        elif contrib.status == MetricSkipReason.UNAVAILABLE.value:
            skipped_labels.append(f"{contrib.display_name} [unavailable]")
        elif contrib.status == "unverified_provenance":
            skipped_labels.append(f"{contrib.display_name} [unverified provenance]")
        elif contrib.status == MetricSkipReason.INSUFFICIENT_COMPARATIVE_PEERS.value:
            skipped_labels.append(f"{contrib.display_name} [<2 eligible drivers]")
    if not scored_parts:
        if snap.is_insufficient_data:
            if skipped_labels:
                return (
                    "Neutral 50.0 · Insufficient Performance Data "
                    f"({', '.join(skipped_labels)})"
                )
            return "Neutral 50.0 · Insufficient Performance Data"
        if skipped_labels:
            return f"Neutral 50.0 ({', '.join(skipped_labels)})"
        return "Neutral 50.0 (no active performance metrics)"
    summary = " + ".join(scored_parts)
    if skipped_labels:
        summary = f"{summary} | Skipped: {', '.join(skipped_labels)}"
    return summary


def compute_reliability_metrics(
    summary: DriverAttendanceSummary,
    tardy_weight: float = 0.5,
) -> tuple[float, float, int]:
    """Computes `(attendance_reliability_pct, on_time_pct, effective_scheduled_shifts)`.

    Excused call-outs are excluded from BOTH the reliability penalty numerator AND the
    `effective_scheduled` denominator. Excused tardies incur zero penalty.
    """
    tw = _require_finite_float(tardy_weight, "tardy_weight")
    if tw < 0.0:
        raise ValueError(f"tardy_weight must be >= 0.0, got {tw}")

    effective_scheduled = summary.effective_scheduled_shifts
    if effective_scheduled == 0:
        return 100.0, 100.0, 0

    weighted_penalties = float(summary.unexcused_callouts) + tw * float(
        summary.unexcused_tardies
    )
    reliability_pct = max(
        0.0, min(100.0, 100.0 * (1.0 - weighted_penalties / float(effective_scheduled)))
    )

    worked_effective = max(0, effective_scheduled - summary.unexcused_callouts)
    if worked_effective == 0:
        on_time_pct = 100.0 if summary.unexcused_tardies == 0 else 0.0
    else:
        on_time_pct = max(
            0.0,
            min(
                100.0,
                100.0
                * (1.0 - float(summary.unexcused_tardies) / float(worked_effective)),
            ),
        )

    return round(reliability_pct, 2), round(on_time_pct, 2), effective_scheduled


def compute_effective_weekly_bounds(
    *,
    base_min_wkly: int,
    base_max_wkly: int,
    hard_min_wkly: int,
    reliability_pct: float,
    effective_scheduled_shifts: int,
    policy: RankingPolicyConfig,
) -> tuple[int, bool, int, int]:
    """Computes `(tier, in_grace_period, eff_min_wkly, eff_max_wkly)` for one driver.

    - Tier 1 (`in_grace_period` or `reliability_pct >= tier1_reliability_threshold`):
      leaves `eff_min_wkly = base_min_wkly` and `eff_max_wkly = base_max_wkly` untouched.
    - Tier 2 (`reliability_pct < tier1_reliability_threshold` outside grace):
      linearly scales both `eff_min_wkly` and `eff_max_wkly` down toward `hard_min_wkly`
      across `[tier2_floor_reliability_pct, tier1_reliability_threshold]`, always
      preserving `hard_min_wkly <= eff_min_wkly <= eff_max_wkly <= base_max_wkly`.
    """
    base_min = max(0, int(base_min_wkly))
    base_max = max(base_min, int(base_max_wkly))
    hard_min = max(0, min(int(hard_min_wkly), base_min))
    rel = _require_finite_float(reliability_pct, "reliability_pct")
    eff_sched = max(0, int(effective_scheduled_shifts))

    in_grace = eff_sched < policy.min_scheduled_shifts_for_tier2
    if in_grace or rel >= policy.tier1_reliability_threshold:
        return 1, in_grace, base_min, base_max

    span = policy.tier1_reliability_threshold - policy.tier2_floor_reliability_pct
    clamped_rel = max(
        policy.tier2_floor_reliability_pct,
        min(policy.tier1_reliability_threshold, rel),
    )
    alpha = (clamped_rel - policy.tier2_floor_reliability_pct) / span

    eff_min = round(hard_min + alpha * (base_min - hard_min))
    eff_max = round(hard_min + alpha * (base_max - hard_min))

    eff_min = max(hard_min, min(base_min, eff_min))
    eff_max = max(eff_min, min(base_max, eff_max))
    return 2, False, eff_min, eff_max


def normalize_metric_values(
    spec: RankingMetricSpec,
    raw_by_driver: Mapping[str, float | None],
) -> tuple[dict[str, float], dict[str, float]]:
    """Normalizes one metric across the fleet into `[0.0, 100.0]`.

    Returns `(imputed_raw_values, normalized_scores)`:
    - Rejects `NaN`/`Inf` inputs with `ValueError`.
    - Imputes missing (`None`) values with the fleet median; if all values are missing,
      returns neutral `50.0` for every driver.
    - `percent_0_100`: clamps raw to `[0, 100]` (inverts if `lower_is_better`).
    - `fleet_minmax`: linear min-max across fleet; zero-spread returns neutral `50.0`.
    """
    present: list[float] = []
    validated: dict[str, float | None] = {}
    for drv_name, raw_val in raw_by_driver.items():
        if raw_val is None:
            validated[drv_name] = None
        else:
            clean_val = _require_finite_float(raw_val, f"{spec.metric_key}[{drv_name}]")
            validated[drv_name] = clean_val
            present.append(clean_val)

    if not present:
        return (
            {drv: NEUTRAL_NORMALIZED_SCORE for drv in validated},
            {drv: NEUTRAL_NORMALIZED_SCORE for drv in validated},
        )

    median_val = float(statistics.median(present))
    imputed: dict[str, float] = {
        drv: (val if val is not None else median_val) for drv, val in validated.items()
    }

    normalized: dict[str, float] = {}
    if spec.normalization_mode == NORM_MODE_PERCENT_0_100:
        for drv, val in imputed.items():
            clamped = max(0.0, min(100.0, val))
            score = (
                100.0 - clamped
                if spec.direction == DIRECTION_LOWER_IS_BETTER
                else clamped
            )
            normalized[drv] = round(score, 4)
        return imputed, normalized

    # fleet_minmax
    lo = min(imputed.values())
    hi = max(imputed.values())
    if math.isclose(hi, lo, rel_tol=0.0, abs_tol=1e-12):
        for drv in imputed:
            normalized[drv] = NEUTRAL_NORMALIZED_SCORE
        return imputed, normalized

    spread = hi - lo
    for drv, val in imputed.items():
        scaled = 100.0 * (val - lo) / spread
        score = (
            100.0 - scaled if spec.direction == DIRECTION_LOWER_IS_BETTER else scaled
        )
        normalized[drv] = round(max(0.0, min(100.0, score)), 4)
    return imputed, normalized


def resolve_shift_ranks(
    ordered_driver_names: list[str],
    overrides_by_lower_name: Mapping[str, DriverRankOverride],
) -> dict[str, int]:
    """Resolves final contiguous unique shift ranks `1..K` with deterministic collision handling.

    `ordered_driver_names` is pre-sorted by computed rank (`#1..K`). Manual pins are
    clamped into `1..K`, ordered by `(clamped_pin, computed_rank, name.lower())`, and
    placed into their target slot or the nearest open slot (scanning right first, then
    left) before remaining unpinned drivers fill leftover slots in computed order.
    """
    k = len(ordered_driver_names)
    if k == 0:
        return {}

    computed_rank_map = {name: idx + 1 for idx, name in enumerate(ordered_driver_names)}
    slots: list[str | None] = [None] * k

    pinned: list[tuple[int, int, str, str]] = []
    unpinned: list[str] = []
    for name in ordered_driver_names:
        override = overrides_by_lower_name.get(
            _canonical_driver_key(name)
        ) or overrides_by_lower_name.get(name.strip().lower())
        if override is not None:
            clamped_pin = max(1, min(k, int(override.manual_rank)))
            pinned.append((clamped_pin, computed_rank_map[name], name.lower(), name))
        else:
            unpinned.append(name)

    pinned.sort(key=lambda item: (item[0], item[1], item[2]))
    for clamped_pin, _, _, drv_name in pinned:
        target_idx = clamped_pin - 1
        placed = False
        for idx in range(target_idx, k):
            if slots[idx] is None:
                slots[idx] = drv_name
                placed = True
                break
        if not placed:
            for idx in range(target_idx - 1, -1, -1):
                if slots[idx] is None:
                    slots[idx] = drv_name
                    break

    unpinned_iter = iter(unpinned)
    for idx in range(k):
        if slots[idx] is None:
            slots[idx] = next(unpinned_iter)

    return {
        drv_name: idx + 1 for idx, drv_name in enumerate(slots) if drv_name is not None
    }


def _get_scorecard_metric_observation(
    dto: ScorecardMetricInputsDTO | None,
    metric_key: str,
) -> MetricValueWithEligibility | None:
    """Extracts the typed `MetricValueWithEligibility` for one of the 5 D-014c keys."""
    if dto is None:
        return None
    if metric_key == SCORECARD_METRIC_CREDITED_DRIVE:
        return dto.credited_drive_score
    if metric_key == SCORECARD_METRIC_ON_TIME:
        return dto.on_time_pct
    if metric_key == SCORECARD_METRIC_POOLED_SPEEDING:
        return dto.pooled_speeding_pct
    if metric_key == SCORECARD_METRIC_TARGET_ATTAINMENT:
        return dto.target_attainment_pct
    if metric_key == SCORECARD_METRIC_SHORT_SHIFT_RATE:
        return dto.short_shift_rate_pct
    return None


def _check_scorecard_metric_eligibility(
    *,
    drv_name: str,
    spec: RankingMetricSpec,
    metric_obs: MetricValueWithEligibility | None,
    policy: RankingPolicyConfig,
) -> tuple[float | None, str | None, float | None]:
    """Evaluates eligibility for one active driver on one scorecard metric.

    Returns `(eligible_value, skip_reason, safe_observed_value)`.
    - Never accepts unverified/missing speed provenance even if a raw float is supplied.
    - Enforces policy `weight > 0` and `eligible_n >= policy.min_performance_shifts`.
    - Never performs median imputation.
    """
    is_speeding = spec.metric_key == SCORECARD_METRIC_POOLED_SPEEDING
    provenance_verified = (
        metric_obs is not None
        and metric_obs.provenance in VALID_SCORECARD_SPEEDING_PROVENANCES
    )

    candidate_val: float | None = None
    if metric_obs is not None and (not is_speeding or provenance_verified):
        raw_candidate = (
            metric_obs.credited_value
            if (
                spec.metric_key == SCORECARD_METRIC_CREDITED_DRIVE
                and metric_obs.credited_value is not None
            )
            else metric_obs.adjusted_value
        )
        if raw_candidate is not None:
            candidate_val = _require_finite_float(
                raw_candidate, f"{spec.metric_key}[{drv_name}]"
            )

    if spec.weight <= 0.0:
        return None, MetricSkipReason.ZERO_WEIGHT.value, candidate_val

    if metric_obs is None:
        return None, MetricSkipReason.UNAVAILABLE.value, None

    if is_speeding and not provenance_verified:
        if (
            metric_obs.provenance is None
            or metric_obs.provenance == SpeedingProvenance.UNAVAILABLE.value
        ):
            return None, MetricSkipReason.UNAVAILABLE.value, None
        return None, "unverified_provenance", None

    if candidate_val is None:
        reason = (
            metric_obs.skipped_reason.value
            if metric_obs.skipped_reason is not None
            else MetricSkipReason.UNAVAILABLE.value
        )
        return None, reason, None

    if metric_obs.eligible_n < policy.min_performance_shifts:
        return None, MetricSkipReason.INSUFFICIENT_SAMPLE.value, candidate_val

    if not metric_obs.is_eligible or metric_obs.skipped_reason is not None:
        reason = (
            metric_obs.skipped_reason.value
            if metric_obs.skipped_reason is not None
            else MetricSkipReason.UNAVAILABLE.value
        )
        return None, reason, candidate_val

    return candidate_val, None, candidate_val


def _evaluate_scorecard_stage2(
    driver_list: list[DriverProfile],
    drv_norm_key_by_name: Mapping[str, str],
    active_policy: RankingPolicyConfig,
    scorecard_inputs: Mapping[str, ScorecardMetricInputsDTO] | None,
) -> tuple[
    dict[str, dict[str, float]],
    dict[str, dict[str, float]],
    dict[str, float],
    dict[str, tuple[MetricContribution, ...]],
    dict[str, tuple[tuple[str, str], ...]],
    dict[str, bool],
]:
    """Evaluates Stage 2 within-tier scorecard metrics with per-driver weight re-normalization.

    - Uses ONLY active drivers (`driver_list`); inactive/archived entries never enter
      `fleet_minmax` or scoring.
    - Reuses `normalize_metric_values` over eligible active drivers only (zero imputation).
    - `pooled_speeding_pct` uses fleet-wide `fleet_minmax` before shift sorting: `< 2`
      eligible active drivers skip with `insufficient_comparative_peers`; `>= 2` tied
      yields neutral `50.0` (`zero_spread`).
    - Zero qualifying metrics for a driver yields neutral `50.0` and
      `is_insufficient_data=True`.
    """
    scorecard_specs = get_scorecard_ranking_metrics(active_policy)
    scorecard_lookup: dict[str, ScorecardMetricInputsDTO] = {}
    if scorecard_inputs:
        for raw_key, dto in scorecard_inputs.items():
            scorecard_lookup[_canonical_driver_key(raw_key)] = dto
            scorecard_lookup[_canonical_driver_key(dto.driver_name)] = dto

    obs_by_metric_driver: dict[tuple[str, str], MetricValueWithEligibility | None] = {}
    safe_raw_by_metric_driver: dict[tuple[str, str], float | None] = {}
    skip_reason_by_metric_driver: dict[tuple[str, str], str | None] = {}
    norm_by_metric: dict[str, dict[str, float]] = {}
    metric_scored_status: dict[str, str] = {}

    for spec in scorecard_specs:
        eligible_raw_for_metric: dict[str, float] = {}
        for drv in driver_list:
            drv_dto = scorecard_lookup.get(drv_norm_key_by_name[drv.name])
            metric_obs = _get_scorecard_metric_observation(drv_dto, spec.metric_key)
            obs_by_metric_driver[(spec.metric_key, drv.name)] = metric_obs
            elig_val, skip_reason, safe_raw = _check_scorecard_metric_eligibility(
                drv_name=drv.name,
                spec=spec,
                metric_obs=metric_obs,
                policy=active_policy,
            )
            safe_raw_by_metric_driver[(spec.metric_key, drv.name)] = safe_raw
            skip_reason_by_metric_driver[(spec.metric_key, drv.name)] = skip_reason
            if elig_val is not None:
                eligible_raw_for_metric[drv.name] = elig_val

        if not eligible_raw_for_metric:
            norm_by_metric[spec.metric_key] = {}
            metric_scored_status[spec.metric_key] = MetricSkipReason.UNAVAILABLE.value
            continue

        if (
            spec.normalization_mode == NORM_MODE_FLEET_MINMAX
            and len(eligible_raw_for_metric) < 2
        ):
            for drv_name in eligible_raw_for_metric:
                skip_reason_by_metric_driver[(spec.metric_key, drv_name)] = (
                    MetricSkipReason.INSUFFICIENT_COMPARATIVE_PEERS.value
                )
            norm_by_metric[spec.metric_key] = {}
            metric_scored_status[spec.metric_key] = (
                MetricSkipReason.INSUFFICIENT_COMPARATIVE_PEERS.value
            )
            continue

        _, normalized = normalize_metric_values(spec, eligible_raw_for_metric)
        norm_by_metric[spec.metric_key] = normalized
        if spec.normalization_mode == NORM_MODE_FLEET_MINMAX and math.isclose(
            max(eligible_raw_for_metric.values()),
            min(eligible_raw_for_metric.values()),
            rel_tol=0.0,
            abs_tol=1e-12,
        ):
            metric_scored_status[spec.metric_key] = "zero_spread"
        else:
            metric_scored_status[spec.metric_key] = "scored"

    raw_matrix: dict[str, dict[str, float]] = {drv.name: {} for drv in driver_list}
    norm_matrix: dict[str, dict[str, float]] = {drv.name: {} for drv in driver_list}
    performance_by_driver: dict[str, float] = {}
    contributions_by_driver: dict[str, tuple[MetricContribution, ...]] = {}
    skipped_by_driver: dict[str, tuple[tuple[str, str], ...]] = {}
    insufficient_by_driver: dict[str, bool] = {}

    for drv in driver_list:
        included_specs: list[tuple[RankingMetricSpec, float, float]] = []
        for spec in scorecard_specs:
            skip_reason = skip_reason_by_metric_driver[(spec.metric_key, drv.name)]
            if skip_reason is None and drv.name in norm_by_metric[spec.metric_key]:
                raw_val = safe_raw_by_metric_driver[(spec.metric_key, drv.name)]
                assert raw_val is not None
                norm_val = norm_by_metric[spec.metric_key][drv.name]
                included_specs.append((spec, raw_val, norm_val))

        drv_total_weight = sum(spec.weight for spec, _, _ in included_specs)
        if not included_specs or drv_total_weight <= 0.0:
            performance_by_driver[drv.name] = NEUTRAL_NORMALIZED_SCORE
            insufficient_by_driver[drv.name] = True
        else:
            weighted_sum = sum(
                norm_val * spec.weight for spec, _, norm_val in included_specs
            )
            performance_by_driver[drv.name] = round(
                max(0.0, min(100.0, weighted_sum / drv_total_weight)), 4
            )
            insufficient_by_driver[drv.name] = False

        included_map = {
            spec.metric_key: (raw_val, norm_val)
            for spec, raw_val, norm_val in included_specs
        }
        drv_contribs: list[MetricContribution] = []
        drv_skipped: list[tuple[str, str]] = []

        for spec in scorecard_specs:
            metric_obs = obs_by_metric_driver[(spec.metric_key, drv.name)]
            elig_n = metric_obs.eligible_n if metric_obs is not None else 0
            provenance = metric_obs.provenance if metric_obs is not None else None

            if spec.metric_key in included_map and drv_total_weight > 0.0:
                raw_val, norm_val = included_map[spec.metric_key]
                raw_matrix[drv.name][spec.metric_key] = raw_val
                norm_matrix[drv.name][spec.metric_key] = norm_val
                share = spec.weight / drv_total_weight
                pts = round(norm_val * share, 4)
                drv_contribs.append(
                    MetricContribution(
                        metric_key=spec.metric_key,
                        display_name=spec.display_name,
                        direction=spec.direction,
                        normalization_mode=spec.normalization_mode,
                        configured_weight=spec.weight,
                        effective_weight_share=round(share, 6),
                        raw_value=raw_val,
                        imputed_value=raw_val,
                        normalized_score=norm_val,
                        weighted_points=pts,
                        was_imputed=False,
                        status=metric_scored_status[spec.metric_key],
                        eligible_n=elig_n,
                        provenance=provenance,
                    )
                )
            else:
                reason = (
                    skip_reason_by_metric_driver[(spec.metric_key, drv.name)]
                    or MetricSkipReason.UNAVAILABLE.value
                )
                drv_skipped.append((spec.metric_key, reason))
                drv_contribs.append(
                    MetricContribution(
                        metric_key=spec.metric_key,
                        display_name=spec.display_name,
                        direction=spec.direction,
                        normalization_mode=spec.normalization_mode,
                        configured_weight=spec.weight,
                        effective_weight_share=0.0,
                        raw_value=safe_raw_by_metric_driver[
                            (spec.metric_key, drv.name)
                        ],
                        imputed_value=0.0,
                        normalized_score=0.0,
                        weighted_points=0.0,
                        was_imputed=False,
                        status=reason,
                        eligible_n=elig_n,
                        provenance=provenance,
                    )
                )

        contributions_by_driver[drv.name] = tuple(drv_contribs)
        skipped_by_driver[drv.name] = tuple(drv_skipped)

    return (
        raw_matrix,
        norm_matrix,
        performance_by_driver,
        contributions_by_driver,
        skipped_by_driver,
        insufficient_by_driver,
    )


def evaluate_driver_rankings(
    drivers: Iterable[DriverProfile],
    *,
    policy: RankingPolicyConfig | None = None,
    metrics: Iterable[RankingMetricSpec] | None = None,
    attendance_by_driver: Mapping[str, DriverAttendanceSummary] | None = None,
    custom_values: Mapping[tuple[str, str], float] | None = None,
    overrides: Iterable[DriverRankOverride] | None = None,
    scorecard_inputs: Mapping[str, ScorecardMetricInputsDTO] | None = None,
) -> dict[str, DriverRankingSnapshot]:
    """Evaluates hierarchical Two-Tier driver rankings and within-tier Performance Scores.

    - Primary priority is determined by attendance reliability tier (`Tier 1` before `Tier 2`,
      preserving grace period, Tier 2 linear scaling, and Hard Floors).
    - Within each tier, active performance metrics (strictly excluding
      `attendance_reliability_pct`) are normalized fleet-wide (`percent_0_100` /
      `fleet_minmax`) and combined into a `0..100` Performance Score.
    - Per-shift automated ranking sorts by:
      1. Attendance tier ascending (`1` before `2`)
      2. Performance score descending
      3. Attendance reliability descending
      4. Driver name ascending (case-insensitive deterministic tie-breaker)
    - Inactive drivers (`status != "Active"`) are excluded so deactivated roster rows never
      skew fleet-wide `fleet_minmax` bounds/medians or occupy Tier 1 Grace shift ranks.
    - Manual rank overrides pin `final_shift_rank` ONLY (`D-013c`) without altering `tier`,
      `eff_min_wkly`, or `eff_max_wkly`.
    """
    active_policy = policy if policy is not None else RankingPolicyConfig()
    metric_list = (
        list(metrics) if metrics is not None else get_default_ranking_metrics()
    )
    metric_list.sort(key=lambda m: (m.display_order, m.metric_key))

    driver_list = [
        drv for drv in drivers if str(drv.status or "").strip().lower() == "active"
    ]
    if not driver_list:
        return {}

    drv_norm_key_by_name: dict[str, str] = {
        drv.name: _canonical_driver_key(drv.name) for drv in driver_list
    }

    att_lookup: dict[str, DriverAttendanceSummary] = {}
    if attendance_by_driver:
        for key_name, summary in attendance_by_driver.items():
            att_lookup[_canonical_driver_key(key_name)] = summary
            att_lookup[_canonical_driver_key(summary.driver_name)] = summary

    custom_lookup: dict[tuple[str, str], float] = {}
    if custom_values:
        for (raw_drv, raw_metric), raw_val in custom_values.items():
            norm_drv = _canonical_driver_key(raw_drv)
            clean_metric = raw_metric.strip()
            custom_lookup[(norm_drv, clean_metric)] = _require_finite_float(
                raw_val, f"{clean_metric}[{raw_drv}]"
            )

    override_lookup: dict[str, DriverRankOverride] = {}
    if overrides:
        for ov in overrides:
            override_lookup[_canonical_driver_key(ov.driver_name)] = ov

    # 1. Per-driver attendance reliability & Two-Tier weekly bounds
    reliability_by_driver: dict[str, tuple[float, float, int]] = {}
    summary_by_driver: dict[str, DriverAttendanceSummary] = {}
    bounds_by_driver: dict[str, tuple[int, bool, int, int]] = {}
    avail_days_by_driver: dict[str, int] = {}

    for drv in driver_list:
        drv_norm_key = drv_norm_key_by_name[drv.name]
        summary = att_lookup.get(
            drv_norm_key, DriverAttendanceSummary(driver_name=drv.name)
        )
        summary_by_driver[drv.name] = summary
        rel_pct, on_time_pct, eff_sched = compute_reliability_metrics(
            summary, tardy_weight=active_policy.tardy_weight
        )
        reliability_by_driver[drv.name] = (rel_pct, on_time_pct, eff_sched)
        bounds_by_driver[drv.name] = compute_effective_weekly_bounds(
            base_min_wkly=drv.min_wkly,
            base_max_wkly=drv.max_wkly,
            hard_min_wkly=drv.hard_min_wkly,
            reliability_pct=rel_pct,
            effective_scheduled_shifts=eff_sched,
            policy=active_policy,
        )
        avail_days = (
            len(drv.available_weekdays)
            if drv.available_weekdays
            else max(0, int(drv.avail_days_per_wk))
        )
        avail_days_by_driver[drv.name] = avail_days

    # 2. Within-tier Stage 2 performance evaluation (branch ONLY at scorecard input selection)
    skipped_by_driver: dict[str, tuple[tuple[str, str], ...]] = {
        drv.name: () for drv in driver_list
    }
    insufficient_by_driver: dict[str, bool] = {drv.name: False for drv in driver_list}

    if active_policy.use_scorecard_ranking_inputs:
        (
            raw_matrix,
            norm_matrix,
            performance_by_driver,
            contributions_by_driver,
            skipped_by_driver,
            insufficient_by_driver,
        ) = _evaluate_scorecard_stage2(
            driver_list=driver_list,
            drv_norm_key_by_name=drv_norm_key_by_name,
            active_policy=active_policy,
            scorecard_inputs=scorecard_inputs,
        )
    else:
        # Legacy Stage 2: fleet-wide hybrid normalization for active performance metrics.
        # Attendance reliability is unconditionally excluded from Performance Score because it
        # already governs Tier 1/Tier 2 primary priority and tie-breaker #3.
        raw_matrix = {drv.name: {} for drv in driver_list}
        norm_matrix = {drv.name: {} for drv in driver_list}
        raw_observed_by_metric: dict[str, dict[str, float | None]] = {}
        imputed_by_metric: dict[str, dict[str, float]] = {}
        norm_by_metric: dict[str, dict[str, float]] = {}
        metric_status_by_key: dict[str, str] = {}
        scored_metrics: list[RankingMetricSpec] = []

        for spec in metric_list:
            per_driver_raw: dict[str, float | None] = {}
            for drv in driver_list:
                rel_pct, on_time_pct, _ = reliability_by_driver[drv.name]
                if spec.metric_key == BUILTIN_METRIC_ATTENDANCE_RELIABILITY:
                    per_driver_raw[drv.name] = rel_pct
                elif spec.metric_key == BUILTIN_METRIC_ON_TIME:
                    per_driver_raw[drv.name] = on_time_pct
                elif spec.metric_key == BUILTIN_METRIC_AVAIL_DAYS:
                    per_driver_raw[drv.name] = float(avail_days_by_driver[drv.name])
                else:
                    per_driver_raw[drv.name] = custom_lookup.get(
                        (drv_norm_key_by_name[drv.name], spec.metric_key)
                    )
            raw_observed_by_metric[spec.metric_key] = per_driver_raw

            if spec.metric_key == BUILTIN_METRIC_ATTENDANCE_RELIABILITY:
                metric_status_by_key[spec.metric_key] = "excluded_tier_gate"
                imputed_by_metric[spec.metric_key] = {
                    drv.name: reliability_by_driver[drv.name][0] for drv in driver_list
                }
                norm_by_metric[spec.metric_key] = {
                    drv.name: reliability_by_driver[drv.name][0] for drv in driver_list
                }
                continue

            if not spec.is_active or spec.weight <= 0.0:
                metric_status_by_key[spec.metric_key] = "disabled"
                disabled_imputed: dict[str, float] = {}
                for drv in driver_list:
                    obs_val = per_driver_raw[drv.name]
                    disabled_imputed[drv.name] = (
                        float(obs_val)
                        if obs_val is not None
                        else NEUTRAL_NORMALIZED_SCORE
                    )
                imputed_by_metric[spec.metric_key] = disabled_imputed
                norm_by_metric[spec.metric_key] = {drv.name: 0.0 for drv in driver_list}
                continue

            present_count = sum(1 for val in per_driver_raw.values() if val is not None)
            imputed, normalized = normalize_metric_values(spec, per_driver_raw)
            imputed_by_metric[spec.metric_key] = imputed
            norm_by_metric[spec.metric_key] = normalized

            if present_count == 0:
                metric_status_by_key[spec.metric_key] = "no_data"
                continue

            if spec.normalization_mode == NORM_MODE_FLEET_MINMAX and present_count < 2:
                # Need at least 2 observed drivers to establish a fleet min-max spread.
                metric_status_by_key[spec.metric_key] = "insufficient_samples"
                continue

            for drv in driver_list:
                raw_matrix[drv.name][spec.metric_key] = imputed[drv.name]
                norm_matrix[drv.name][spec.metric_key] = normalized[drv.name]

            if spec.normalization_mode == NORM_MODE_FLEET_MINMAX and math.isclose(
                max(imputed.values()),
                min(imputed.values()),
                rel_tol=0.0,
                abs_tol=1e-12,
            ):
                metric_status_by_key[spec.metric_key] = "zero_spread"
            else:
                metric_status_by_key[spec.metric_key] = "scored"
            scored_metrics.append(spec)

        # 3. Weighted Performance Score & per-metric contribution breakdown per driver
        total_weight = sum(m.weight for m in scored_metrics)
        scored_keys = {m.metric_key for m in scored_metrics}
        performance_by_driver = {}
        contributions_by_driver = {}

        for drv in driver_list:
            if total_weight <= 0.0:
                performance_by_driver[drv.name] = NEUTRAL_NORMALIZED_SCORE
            else:
                weighted_sum = sum(
                    norm_matrix[drv.name][m.metric_key] * m.weight
                    for m in scored_metrics
                )
                performance_by_driver[drv.name] = round(
                    max(0.0, min(100.0, weighted_sum / total_weight)), 4
                )

            drv_contribs: list[MetricContribution] = []
            for spec in metric_list:
                m_status = metric_status_by_key[spec.metric_key]
                obs_raw_val: float | None = raw_observed_by_metric[spec.metric_key][
                    drv.name
                ]
                imp_val = imputed_by_metric[spec.metric_key][drv.name]
                norm_val = norm_by_metric[spec.metric_key][drv.name]
                if spec.metric_key in scored_keys and total_weight > 0.0:
                    share = spec.weight / total_weight
                    pts = round(norm_val * share, 4)
                    was_imp = obs_raw_val is None
                    drv_status = (
                        "imputed" if (m_status == "scored" and was_imp) else m_status
                    )
                    drv_contribs.append(
                        MetricContribution(
                            metric_key=spec.metric_key,
                            display_name=spec.display_name,
                            direction=spec.direction,
                            normalization_mode=spec.normalization_mode,
                            configured_weight=spec.weight,
                            effective_weight_share=round(share, 6),
                            raw_value=obs_raw_val,
                            imputed_value=imp_val,
                            normalized_score=norm_val,
                            weighted_points=pts,
                            was_imputed=was_imp,
                            status=drv_status,
                        )
                    )
                else:
                    drv_contribs.append(
                        MetricContribution(
                            metric_key=spec.metric_key,
                            display_name=spec.display_name,
                            direction=spec.direction,
                            normalization_mode=spec.normalization_mode,
                            configured_weight=spec.weight,
                            effective_weight_share=0.0,
                            raw_value=obs_raw_val,
                            imputed_value=imp_val,
                            normalized_score=norm_val,
                            weighted_points=0.0,
                            was_imputed=False,
                            status=m_status,
                        )
                    )
            contributions_by_driver[drv.name] = tuple(drv_contribs)

    # 4. Per-shift hierarchical ranking & deterministic manual override resolution
    by_shift: dict[str, list[DriverProfile]] = {}
    for drv in driver_list:
        by_shift.setdefault(drv.shift_type, []).append(drv)

    computed_ranks: dict[str, int] = {}
    final_ranks: dict[str, int] = {}
    for shift_drivers in by_shift.values():
        shift_drivers.sort(
            key=lambda d: (
                bounds_by_driver[d.name][
                    0
                ],  # 1. Attendance tier ascending (1 before 2)
                -performance_by_driver[d.name],  # 2. Performance score descending
                -reliability_by_driver[d.name][
                    0
                ],  # 3. Attendance reliability descending
                d.name.lower(),  # 4. Existing deterministic tie-breaker
            )
        )
        ordered_names = [d.name for d in shift_drivers]
        for idx, drv_name in enumerate(ordered_names, start=1):
            computed_ranks[drv_name] = idx
        resolved = resolve_shift_ranks(ordered_names, override_lookup)
        final_ranks.update(resolved)

    # 5. Assemble immutable snapshots
    snapshots: dict[str, DriverRankingSnapshot] = {}
    for drv in driver_list:
        summary = summary_by_driver[drv.name]
        rel_pct, on_time_pct, eff_sched = reliability_by_driver[drv.name]
        tier, in_grace, eff_min, eff_max = bounds_by_driver[drv.name]
        drv_override = override_lookup.get(drv_norm_key_by_name[drv.name])
        snapshots[drv.name] = DriverRankingSnapshot(
            driver_name=drv.name,
            shift_type=drv.shift_type,
            is_fill_in=bool(drv.is_fill_in),
            tier=tier,
            in_grace_period=in_grace,
            effective_scheduled_shifts=eff_sched,
            unexcused_callouts=summary.unexcused_callouts,
            excused_callouts=summary.excused_callouts,
            unexcused_tardies=summary.unexcused_tardies,
            excused_tardies=summary.excused_tardies,
            attendance_reliability_pct=rel_pct,
            on_time_pct=on_time_pct,
            available_days_per_wk=avail_days_by_driver[drv.name],
            composite_score=performance_by_driver[drv.name],
            computed_shift_rank=computed_ranks[drv.name],
            final_shift_rank=final_ranks[drv.name],
            is_manually_overridden=drv_override is not None,
            manual_rank=drv_override.manual_rank if drv_override is not None else None,
            override_reason=(
                drv_override.override_reason if drv_override is not None else ""
            ),
            base_min_wkly=int(drv.min_wkly),
            base_max_wkly=int(drv.max_wkly),
            hard_min_wkly=int(drv.hard_min_wkly),
            eff_min_wkly=eff_min,
            eff_max_wkly=eff_max,
            raw_metric_values=dict(raw_matrix[drv.name]),
            normalized_metric_scores=dict(norm_matrix[drv.name]),
            metric_contributions=contributions_by_driver[drv.name],
            skipped_metrics=skipped_by_driver[drv.name],
            is_insufficient_data=insufficient_by_driver[drv.name],
        )
    return snapshots


def sanitize_csv_text_cell(value: object) -> str:
    """Escapes CSV formula-injection prefixes (including whitespace-prefixed formulas) without altering numeric cells."""
    text_val = "" if value is None else str(value)
    if text_val.startswith(_FORMULA_INJECTION_PREFIXES) or text_val.lstrip().startswith(
        _FORMULA_MARKER_CHARS
    ):
        return f"'{text_val}"
    return text_val


def parse_ranking_stats_csv(
    raw_csv: str | bytes,
    *,
    allowed_metric_keys: Iterable[str] | None = None,
) -> CsvStatsImportResult:
    """Parses a driver custom-stats CSV safely (UTF-8 BOM, finite floats, duplicate checks).

    Expected format: header containing `driver_name` plus one or more custom metric key
    columns. Blank numeric cells are skipped (imputed via fleet median at evaluation time).
    Raises `ValueError` on malformed headers, unknown metric keys, duplicate drivers, or
    non-finite (`NaN`/`Inf`) / non-numeric values.
    """
    if isinstance(raw_csv, bytes):
        try:
            decoded = raw_csv.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise ValueError(f"CSV must be valid UTF-8 text: {exc}") from exc
    else:
        decoded = raw_csv.lstrip("\ufeff")

    if not decoded.strip():
        raise ValueError("CSV content is empty")

    reader = csv.reader(io.StringIO(decoded))
    try:
        raw_header = next(reader)
    except StopIteration as exc:
        raise ValueError("CSV is missing a header row") from exc

    headers = [h.strip() for h in raw_header]
    if any(not h for h in headers):
        raise ValueError("CSV header contains an empty column name")

    lower_headers = [h.lower() for h in headers]
    if len(set(lower_headers)) != len(lower_headers):
        raise ValueError("CSV header contains duplicate column names")
    if "driver_name" not in lower_headers:
        raise ValueError("CSV header must include a 'driver_name' column")

    drv_col_idx = lower_headers.index("driver_name")
    metric_cols: list[tuple[int, str]] = [
        (idx, col) for idx, col in enumerate(headers) if idx != drv_col_idx
    ]
    if not metric_cols:
        raise ValueError("CSV must include at least one metric column")

    allowed_set = (
        {k.strip() for k in allowed_metric_keys}
        if allowed_metric_keys is not None
        else None
    )
    if allowed_set is not None:
        unknown = [col for _, col in metric_cols if col not in allowed_set]
        if unknown:
            raise ValueError(
                f"CSV contains unknown metric column(s): {', '.join(unknown)}"
            )

    values: dict[tuple[str, str], float] = {}
    seen_drivers: set[str] = set()
    ordered_drivers: list[str] = []
    row_count = 0

    for line_num, row in enumerate(reader, start=2):
        if not any(cell.strip() for cell in row):
            continue
        if len(row) != len(headers):
            raise ValueError(
                f"Row {line_num} has {len(row)} column(s), expected {len(headers)}"
            )
        raw_drv = row[drv_col_idx].strip()
        if raw_drv.startswith("'") and len(raw_drv) > 1:
            raw_drv = raw_drv[1:].strip()
        drv_name = normalize_driver_name(raw_drv)
        if not drv_name:
            raise ValueError(f"Row {line_num} is missing driver_name")
        drv_key = drv_name.lower()
        if drv_key in seen_drivers:
            raise ValueError(f"Duplicate driver_name {drv_name!r} at row {line_num}")
        seen_drivers.add(drv_key)
        ordered_drivers.append(drv_name)
        row_count += 1

        for col_idx, metric_key in metric_cols:
            cell = row[col_idx].strip()
            if not cell:
                continue
            try:
                parsed = float(cell)
            except ValueError as exc:
                raise ValueError(
                    f"Invalid numeric value {cell!r} for driver {drv_name!r}, "
                    f"metric {metric_key!r} at row {line_num}"
                ) from exc
            if not math.isfinite(parsed):
                raise ValueError(
                    f"Non-finite numeric value {cell!r} for driver {drv_name!r}, "
                    f"metric {metric_key!r} at row {line_num}"
                )
            values[(drv_name, metric_key)] = parsed

    if row_count == 0:
        raise ValueError("CSV contains no driver data rows")

    return CsvStatsImportResult(
        values=values,
        metric_keys=tuple(col for _, col in metric_cols),
        driver_names=tuple(ordered_drivers),
        row_count=row_count,
    )


def export_ranking_stats_csv(
    drivers: Iterable[DriverProfile],
    custom_metrics: Iterable[RankingMetricSpec],
    custom_values: Mapping[tuple[str, str], float] | None = None,
) -> str:
    """Exports driver custom ranking stats to CSV with formula-injection escaping on text cells.

    Numeric cells are formatted cleanly (preserving valid negative numbers such as `-1.5`),
    while text cells (`driver_name`, headers) escape leading `=`, `+`, `-`, `@`, `\\t`, `\\r`.
    """
    metric_list = [
        m
        for m in sorted(custom_metrics, key=lambda x: (x.display_order, x.metric_key))
        if not m.is_builtin
    ]
    val_lookup: dict[tuple[str, str], float] = {}
    if custom_values:
        for (raw_drv, raw_metric), raw_val in custom_values.items():
            val_lookup[(_canonical_driver_key(raw_drv), raw_metric.strip())] = (
                _require_finite_float(raw_val, f"{raw_metric}[{raw_drv}]")
            )

    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(
        ["driver_name", *(sanitize_csv_text_cell(m.metric_key) for m in metric_list)]
    )
    for drv in drivers:
        drv_norm_key = _canonical_driver_key(drv.name)
        row: list[str] = [sanitize_csv_text_cell(drv.name)]
        for metric in metric_list:
            val = val_lookup.get((drv_norm_key, metric.metric_key))
            row.append("" if val is None else f"{val:g}")
        writer.writerow(row)
    return buf.getvalue()
