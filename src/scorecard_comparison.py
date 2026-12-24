"""Read-only shadow comparison and actor-bound consent verification for scorecard mode (`D-014c/d/h`).

Computes legacy (`use_scorecard_ranking_inputs=False`) and shadow scorecard
(`use_scorecard_ranking_inputs=True`) rankings over ONE single read-only DB session /
data cut (`seed_defaults=False`) with exact per-driver input attribution, reusable
`RankingImpactEntry` builders, and server-computed SHA-256 consent fingerprinting that
invalidates on any manager, policy, roster, attendance, override, metric, shift,
exception, or summary change.

Zero `streamlit` imports and zero DB mutations. Mode activation remains inaccessible
until the atomic consent + ranking history workflow completes (Row `24c`).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from src.auth import AuthContext, format_manager_actor, require_explicit_manager
from src.models import DriverProfile, normalize_driver_name
from src.performance_models import DateWindow, RankingImpactEntry
from src.ranking_engine import (
    DriverAttendanceSummary,
    DriverRankingSnapshot,
    DriverRankOverride,
    MetricContribution,
    RankingMetricSpec,
    RankingPolicyConfig,
    evaluate_driver_rankings,
    format_metric_contribution_summary,
)
from src.ranking_store import (
    ScorecardDataStateSnapshot,
    SessionFactory,
    load_ranking_inputs_in_session,
    run_read_session,
)

__all__ = [
    "SCORECARD_COMPARISON_RULE_VERSION",
    "DriverModeComparisonRow",
    "ScorecardModeComparisonResult",
    "StaleActivationComparisonError",
    "build_ranking_impact_entries",
    "build_scorecard_mode_comparison",
    "compute_scorecard_mode_comparison",
    "compute_scorecard_mode_comparison_in_session",
    "format_driver_comparison_attribution",
    "verify_activation_comparison",
    "verify_activation_comparison_in_session",
]

SCORECARD_COMPARISON_RULE_VERSION: str = "scorecard_comparison.v1"
_VALID_IMPACT_MODES: frozenset[str] = frozenset({"legacy", "scorecard"})
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_WEIGHT_QUANT = Decimal("0.0001")


def _shift_sort_key(shift_type: str) -> tuple[int, str]:
    """Deterministic shift ordering placing Morning before Afternoon."""
    lower = shift_type.strip().lower()
    if lower == "morning":
        return (0, lower)
    if lower == "afternoon":
        return (1, lower)
    return (2, lower)


def _validate_reviewed_fingerprint(reviewed_fingerprint: object) -> str:
    """Validates that `reviewed_fingerprint` is a 64-char lowercase hex SHA-256 string."""
    if not isinstance(reviewed_fingerprint, str):
        raise TypeError(
            "reviewed_fingerprint must be a 64-character lowercase hex SHA-256 string, "
            f"got {type(reviewed_fingerprint).__name__}."
        )
    cleaned = reviewed_fingerprint.strip()
    if not cleaned or not _SHA256_HEX_RE.fullmatch(cleaned):
        raise ValueError(
            "reviewed_fingerprint must be a valid 64-character lowercase hex SHA-256 digest."
        )
    return cleaned


def _serialize_policy(policy: RankingPolicyConfig) -> dict[str, object]:
    """Serializes all 19 `RankingPolicyConfig` fields canonically for hashing."""
    return {
        "enabled": policy.enabled,
        "tier1_reliability_threshold": policy.tier1_reliability_threshold,
        "tier2_floor_reliability_pct": policy.tier2_floor_reliability_pct,
        "tardy_weight": policy.tardy_weight,
        "lookback_days": policy.lookback_days,
        "min_scheduled_shifts_for_tier2": policy.min_scheduled_shifts_for_tier2,
        "legacy_review_acknowledged": policy.legacy_review_acknowledged,
        "use_scorecard_ranking_inputs": policy.use_scorecard_ranking_inputs,
        "driving_target_minutes": policy.driving_target_minutes,
        "min_performance_shifts": policy.min_performance_shifts,
        "morning_shift_start_time": policy.morning_shift_start_time.isoformat(
            timespec="seconds"
        ),
        "afternoon_shift_start_time": policy.afternoon_shift_start_time.isoformat(
            timespec="seconds"
        ),
        "shift_midpoint_cutoff_time": policy.shift_midpoint_cutoff_time.isoformat(
            timespec="seconds"
        ),
        "short_shift_display_minutes": policy.short_shift_display_minutes,
        "scorecard_drive_weight": str(
            policy.scorecard_drive_weight.quantize(_WEIGHT_QUANT)
        ),
        "scorecard_on_time_weight": str(
            policy.scorecard_on_time_weight.quantize(_WEIGHT_QUANT)
        ),
        "scorecard_speed_weight": str(
            policy.scorecard_speed_weight.quantize(_WEIGHT_QUANT)
        ),
        "scorecard_target_weight": str(
            policy.scorecard_target_weight.quantize(_WEIGHT_QUANT)
        ),
        "scorecard_incomplete_weight": str(
            policy.scorecard_incomplete_weight.quantize(_WEIGHT_QUANT)
        ),
    }


def _serialize_metrics(
    metrics: Sequence[RankingMetricSpec],
) -> list[dict[str, object]]:
    ordered = sorted(metrics, key=lambda m: (m.display_order, m.metric_key))
    return [
        {
            "metric_key": m.metric_key,
            "weight": m.weight,
            "direction": m.direction,
            "normalization_mode": m.normalization_mode,
            "is_builtin": m.is_builtin,
            "is_active": m.is_active,
            "display_order": m.display_order,
        }
        for m in ordered
    ]


def _serialize_custom_values(
    custom_values: Mapping[tuple[str, str], float],
) -> list[list[object]]:
    entries: list[tuple[str, str, float]] = [
        (normalize_driver_name(drv).strip().lower(), key.strip(), float(val))
        for (drv, key), val in custom_values.items()
    ]
    entries.sort(key=lambda item: (item[0], item[1]))
    return [[d, k, v] for d, k, v in entries]


def _serialize_overrides(
    overrides: Sequence[DriverRankOverride],
) -> list[dict[str, object]]:
    ordered = sorted(
        overrides,
        key=lambda o: (
            normalize_driver_name(o.driver_name).strip().lower(),
            o.manual_rank,
        ),
    )
    return [
        {
            "driver_key": normalize_driver_name(o.driver_name).strip().lower(),
            "manual_rank": o.manual_rank,
        }
        for o in ordered
    ]


def _serialize_active_roster(
    drivers: Sequence[DriverProfile],
) -> list[dict[str, object]]:
    active = [d for d in drivers if str(d.status or "").strip().lower() == "active"]
    active.sort(
        key=lambda d: (
            normalize_driver_name(d.name).strip().lower(),
            str(d.shift_type or "").strip().lower(),
        )
    )
    return [
        {
            "canonical_name": normalize_driver_name(d.name).strip().lower(),
            "display_name": d.name.strip(),
            "shift_type": str(d.shift_type or "").strip(),
            "status": str(d.status or "").strip().lower(),
            "min_wkly": int(d.min_wkly),
            "max_wkly": int(d.max_wkly),
            "hard_min_wkly": int(d.hard_min_wkly),
            "avail_days_per_wk": int(d.avail_days_per_wk),
            "available_weekdays": sorted(int(day) for day in d.available_weekdays),
            "is_fill_in": bool(d.is_fill_in),
        }
        for d in active
    ]


def _serialize_attendance(
    attendance_by_driver: Mapping[str, DriverAttendanceSummary],
) -> list[dict[str, object]]:
    deduped: dict[str, DriverAttendanceSummary] = {
        normalize_driver_name(summary.driver_name).strip().lower(): summary
        for summary in attendance_by_driver.values()
    }
    return [
        {
            "driver_key": key,
            "total_scheduled_shifts": summary.total_scheduled_shifts,
            "unexcused_callouts": summary.unexcused_callouts,
            "excused_callouts": summary.excused_callouts,
            "unexcused_tardies": summary.unexcused_tardies,
            "excused_tardies": summary.excused_tardies,
        }
        for key, summary in sorted(deduped.items())
    ]


def _serialize_snapshots(
    snapshots: Mapping[str, DriverRankingSnapshot],
) -> list[dict[str, object]]:
    return [
        {
            "driver_name": snap.driver_name,
            "shift_type": snap.shift_type,
            "tier": snap.tier,
            "in_grace_period": snap.in_grace_period,
            "computed_shift_rank": snap.computed_shift_rank,
            "final_shift_rank": snap.final_shift_rank,
            "performance_score": snap.performance_score,
            "attendance_reliability_pct": snap.attendance_reliability_pct,
            "eff_min_wkly": snap.eff_min_wkly,
            "eff_max_wkly": snap.eff_max_wkly,
            "hard_min_wkly": snap.hard_min_wkly,
            "is_manually_overridden": snap.is_manually_overridden,
            "manual_rank": snap.manual_rank,
            "is_insufficient_data": snap.is_insufficient_data,
            "skipped_metrics": [[k, r] for k, r in snap.skipped_metrics],
            "contributions": [
                {
                    "metric_key": c.metric_key,
                    "status": c.status,
                    "configured_weight": c.configured_weight,
                    "effective_weight_share": c.effective_weight_share,
                    "raw_value": c.raw_value,
                    "normalized_score": c.normalized_score,
                    "weighted_points": c.weighted_points,
                    "eligible_n": c.eligible_n,
                    "provenance": c.provenance,
                }
                for c in snap.metric_contributions
            ],
        }
        for _, snap in sorted(snapshots.items(), key=lambda item: item[0].lower())
    ]


def _serialize_impact_entries(
    entries: Sequence[RankingImpactEntry],
) -> list[dict[str, object]]:
    return [
        {
            "driver_name": e.driver_name,
            "shift_type": e.shift_type,
            "mode": e.mode,
            "before_rank": e.before_rank,
            "after_rank": e.after_rank,
            "before_score": e.before_score,
            "after_score": e.after_score,
            "before_tier": e.before_tier,
            "after_tier": e.after_tier,
        }
        for e in entries
    ]


def _compute_comparison_fingerprint(
    *,
    rule_version: str,
    reviewer_actor: str,
    as_of_date: date,
    window: DateWindow,
    current_policy: RankingPolicyConfig,
    proposed_policy: RankingPolicyConfig,
    legacy_snapshots: Mapping[str, DriverRankingSnapshot],
    scorecard_snapshots: Mapping[str, DriverRankingSnapshot],
    impact_entries: Sequence[RankingImpactEntry],
    drivers: Sequence[DriverProfile] = (),
    metrics: Sequence[RankingMetricSpec] = (),
    custom_values: Mapping[tuple[str, str], float] | None = None,
    overrides: Sequence[DriverRankOverride] = (),
    attendance_by_driver: Mapping[str, DriverAttendanceSummary] | None = None,
    scorecard_data_state: ScorecardDataStateSnapshot | None = None,
) -> str:
    """Computes a deterministic SHA-256 hex digest over all activation-relevant state."""
    payload: dict[str, object] = {
        "rule_version": rule_version,
        "reviewer_actor": reviewer_actor,
        "as_of_date": as_of_date.isoformat(),
        "window": {
            "start_date": window.start_date.isoformat(),
            "end_date": window.end_date.isoformat(),
        },
        "current_policy": _serialize_policy(current_policy),
        "proposed_policy": _serialize_policy(proposed_policy),
        "metrics": _serialize_metrics(metrics),
        "custom_values": _serialize_custom_values(custom_values or {}),
        "overrides": _serialize_overrides(overrides),
        "active_roster": _serialize_active_roster(drivers),
        "attendance": _serialize_attendance(attendance_by_driver or {}),
        "scorecard_data_state": {
            "shift_rows": (
                [list(row) for row in scorecard_data_state.shift_rows]
                if scorecard_data_state is not None
                else []
            ),
            "exception_rows": (
                [list(row) for row in scorecard_data_state.exception_rows]
                if scorecard_data_state is not None
                else []
            ),
            "driver_summary_rows": (
                [list(row) for row in scorecard_data_state.driver_summary_rows]
                if scorecard_data_state is not None
                else []
            ),
        },
        "legacy_snapshots": _serialize_snapshots(legacy_snapshots),
        "scorecard_snapshots": _serialize_snapshots(scorecard_snapshots),
        "impact_entries": _serialize_impact_entries(impact_entries),
    }
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class DriverModeComparisonRow:
    """Per-driver side-by-side legacy vs scorecard ranking comparison and attribution.

    Sign conventions:
    - `rank_delta = legacy_final_shift_rank - scorecard_final_shift_rank`
      (positive means moved up toward `#1`, negative means moved down, `0` unchanged).
    - `computed_rank_delta = legacy_computed_shift_rank - scorecard_computed_shift_rank`.
    - `score_delta = round(scorecard_performance_score - legacy_performance_score, 4)`.
    """

    driver_name: str
    shift_type: str
    tier: int
    in_grace_period: bool
    attendance_reliability_pct: float
    eff_min_wkly: int
    eff_max_wkly: int
    hard_min_wkly: int
    is_manually_overridden: bool
    manual_rank: int | None
    legacy_computed_shift_rank: int
    scorecard_computed_shift_rank: int
    computed_rank_delta: int
    legacy_final_shift_rank: int
    scorecard_final_shift_rank: int
    rank_delta: int
    legacy_performance_score: float
    scorecard_performance_score: float
    score_delta: float
    legacy_contributions: tuple[MetricContribution, ...]
    scorecard_contributions: tuple[MetricContribution, ...]
    scorecard_skipped_metrics: tuple[tuple[str, str], ...]
    is_insufficient_data: bool
    legacy_summary: str
    scorecard_summary: str
    attribution_summary: str

    def __post_init__(self) -> None:
        if not self.driver_name.strip():
            raise ValueError("driver_name must be non-empty.")
        if not self.shift_type.strip():
            raise ValueError("shift_type must be non-empty.")
        if self.tier not in (1, 2):
            raise ValueError(f"tier must be 1 or 2, got {self.tier!r}")
        for attr in (
            "legacy_computed_shift_rank",
            "scorecard_computed_shift_rank",
            "legacy_final_shift_rank",
            "scorecard_final_shift_rank",
        ):
            val = getattr(self, attr)
            if isinstance(val, bool) or not isinstance(val, int) or val < 1:
                raise ValueError(f"{attr} must be an int >= 1, got {val!r}")
        if (
            self.computed_rank_delta
            != self.legacy_computed_shift_rank - self.scorecard_computed_shift_rank
        ):
            raise ValueError(
                "computed_rank_delta must match legacy - scorecard computed rank."
            )
        if (
            self.rank_delta
            != self.legacy_final_shift_rank - self.scorecard_final_shift_rank
        ):
            raise ValueError("rank_delta must match legacy - scorecard final rank.")
        for attr in (
            "attendance_reliability_pct",
            "legacy_performance_score",
            "scorecard_performance_score",
        ):
            fval = getattr(self, attr)
            if not math.isfinite(fval) or not (0.0 <= fval <= 100.0):
                raise ValueError(f"{attr} must be finite within [0, 100], got {fval!r}")
        if not math.isfinite(self.score_delta):
            raise ValueError(f"score_delta must be finite, got {self.score_delta!r}")


@dataclass(frozen=True)
class ScorecardModeComparisonResult:
    """Read-only, actor-bound shadow comparison of legacy vs scorecard rankings."""

    as_of_date: date
    window: DateWindow
    current_policy: RankingPolicyConfig
    proposed_policy: RankingPolicyConfig
    legacy_snapshots: dict[str, DriverRankingSnapshot]
    scorecard_snapshots: dict[str, DriverRankingSnapshot]
    driver_rows: tuple[DriverModeComparisonRow, ...]
    impact_entries: tuple[RankingImpactEntry, ...]
    moved_driver_count: int
    insufficient_data_driver_count: int
    reviewer_actor: str
    rule_version: str
    comparison_fingerprint: str

    def __post_init__(self) -> None:
        if not isinstance(self.as_of_date, date) or isinstance(
            self.as_of_date, datetime
        ):
            raise TypeError(
                f"as_of_date must be datetime.date, got {type(self.as_of_date).__name__}"
            )
        if not isinstance(self.window, DateWindow):
            raise TypeError(
                f"window must be DateWindow, got {type(self.window).__name__}"
            )
        if not isinstance(self.current_policy, RankingPolicyConfig):
            raise TypeError("current_policy must be RankingPolicyConfig.")
        if not isinstance(self.proposed_policy, RankingPolicyConfig):
            raise TypeError("proposed_policy must be RankingPolicyConfig.")
        if not self.proposed_policy.use_scorecard_ranking_inputs:
            raise ValueError(
                "proposed_policy must have use_scorecard_ranking_inputs=True."
            )
        if set(self.legacy_snapshots.keys()) != set(self.scorecard_snapshots.keys()):
            raise ValueError(
                "legacy_snapshots and scorecard_snapshots must cover the exact same drivers."
            )
        expected_moved = sum(1 for r in self.driver_rows if r.rank_delta != 0)
        if self.moved_driver_count != expected_moved:
            raise ValueError(
                f"moved_driver_count ({self.moved_driver_count}) does not match "
                f"driver_rows ({expected_moved})."
            )
        expected_insuff = sum(1 for r in self.driver_rows if r.is_insufficient_data)
        if self.insufficient_data_driver_count != expected_insuff:
            raise ValueError(
                f"insufficient_data_driver_count ({self.insufficient_data_driver_count}) "
                f"does not match driver_rows ({expected_insuff})."
            )
        if not isinstance(self.reviewer_actor, str) or not self.reviewer_actor.strip():
            raise ValueError("reviewer_actor must be a non-empty string.")
        if not isinstance(self.rule_version, str) or not self.rule_version.strip():
            raise ValueError("rule_version must be a non-empty string.")
        if not isinstance(
            self.comparison_fingerprint, str
        ) or not _SHA256_HEX_RE.fullmatch(self.comparison_fingerprint):
            raise ValueError(
                "comparison_fingerprint must be a 64-character lowercase hex SHA-256 digest."
            )


class StaleActivationComparisonError(ValueError):
    """Raised when a reviewed activation comparison fingerprint no longer matches current state.

    Carries `fresh_comparison` so callers (Row `24c` and UI) can display the updated
    side-by-side diff immediately and require fresh manager consent.
    """

    def __init__(
        self,
        reason: str,
        *,
        fresh_comparison: ScorecardModeComparisonResult,
    ) -> None:
        if not isinstance(fresh_comparison, ScorecardModeComparisonResult):
            raise TypeError("fresh_comparison must be a ScorecardModeComparisonResult.")
        clean_reason = reason.strip() if isinstance(reason, str) else ""
        if not clean_reason:
            clean_reason = (
                "Reviewed comparison is stale or bound to a different manager; "
                "re-review the refreshed comparison before activating."
            )
        super().__init__(clean_reason)
        self.reason: str = clean_reason
        self.fresh_comparison: ScorecardModeComparisonResult = fresh_comparison


def build_ranking_impact_entries(
    before_snapshots: Mapping[str, DriverRankingSnapshot],
    after_snapshots: Mapping[str, DriverRankingSnapshot],
    *,
    mode: str,
) -> tuple[RankingImpactEntry, ...]:
    """Builds deterministically sorted `RankingImpactEntry` tuples comparing before vs after.

    Reusable across both mode-switch comparison (Row `23a`) and Samsara import preview
    (Row `25c`): handles drivers present in before, after, or both snapshot sets.
    """
    clean_mode = mode.strip() if isinstance(mode, str) else ""
    if clean_mode not in _VALID_IMPACT_MODES:
        raise ValueError(
            f"mode must be one of {sorted(_VALID_IMPACT_MODES)}, got {mode!r}"
        )

    all_drivers = set(before_snapshots.keys()) | set(after_snapshots.keys())
    entries: list[RankingImpactEntry] = []
    for drv_name in all_drivers:
        before = before_snapshots.get(drv_name)
        after = after_snapshots.get(drv_name)
        ref = after if after is not None else before
        assert ref is not None
        entries.append(
            RankingImpactEntry(
                driver_name=ref.driver_name,
                shift_type=ref.shift_type,
                mode=clean_mode,
                before_rank=before.final_shift_rank if before is not None else None,
                after_rank=after.final_shift_rank if after is not None else None,
                before_score=before.performance_score if before is not None else None,
                after_score=after.performance_score if after is not None else None,
                before_tier=before.tier if before is not None else None,
                after_tier=after.tier if after is not None else None,
            )
        )

    entries.sort(
        key=lambda e: (
            _shift_sort_key(e.shift_type),
            e.after_rank if e.after_rank is not None else 10**9,
            e.before_rank if e.before_rank is not None else 10**9,
            e.driver_name.lower(),
        )
    )
    return tuple(entries)


def format_driver_comparison_attribution(
    legacy_snap: DriverRankingSnapshot,
    scorecard_snap: DriverRankingSnapshot,
) -> str:
    """Formats a human-readable explanation of why a driver moved or stayed unchanged."""
    rank_delta = legacy_snap.final_shift_rank - scorecard_snap.final_shift_rank
    comp_delta = legacy_snap.computed_shift_rank - scorecard_snap.computed_shift_rank
    score_delta = round(
        scorecard_snap.performance_score - legacy_snap.performance_score, 4
    )

    if scorecard_snap.is_manually_overridden and scorecard_snap.manual_rank is not None:
        pin = scorecard_snap.manual_rank
        if rank_delta == 0:
            if comp_delta == 0:
                move_text = (
                    f"Unchanged at #{scorecard_snap.final_shift_rank} "
                    f"(manual pin #{pin}; computed #{scorecard_snap.computed_shift_rank})"
                )
            else:
                move_text = (
                    f"Final rank unchanged at #{scorecard_snap.final_shift_rank} "
                    f"(manual pin #{pin}; computed #{legacy_snap.computed_shift_rank} "
                    f"-> #{scorecard_snap.computed_shift_rank})"
                )
        else:
            direction = (
                f"Moved up {rank_delta} spot(s)"
                if rank_delta > 0
                else f"Moved down {-rank_delta} spot(s)"
            )
            move_text = (
                f"{direction} (#{legacy_snap.final_shift_rank} -> "
                f"#{scorecard_snap.final_shift_rank}, manual pin #{pin}; "
                f"computed #{legacy_snap.computed_shift_rank} -> "
                f"#{scorecard_snap.computed_shift_rank})"
            )
    elif rank_delta > 0:
        move_text = (
            f"Moved up {rank_delta} spot(s) "
            f"(#{legacy_snap.final_shift_rank} -> #{scorecard_snap.final_shift_rank})"
        )
    elif rank_delta < 0:
        move_text = (
            f"Moved down {-rank_delta} spot(s) "
            f"(#{legacy_snap.final_shift_rank} -> #{scorecard_snap.final_shift_rank})"
        )
    else:
        move_text = f"Unchanged at #{scorecard_snap.final_shift_rank}"

    legacy_summary = format_metric_contribution_summary(legacy_snap)
    scorecard_summary = format_metric_contribution_summary(scorecard_snap)
    return (
        f"{move_text} — Tier {scorecard_snap.tier} unchanged; "
        f"score {legacy_snap.performance_score:.2f} -> "
        f"{scorecard_snap.performance_score:.2f} ({score_delta:+.2f}). "
        f"Legacy: {legacy_summary} | Scorecard: {scorecard_summary}"
    )


def build_scorecard_mode_comparison(
    *,
    as_of_date: date,
    window: DateWindow,
    current_policy: RankingPolicyConfig,
    proposed_policy: RankingPolicyConfig,
    legacy_snapshots: Mapping[str, DriverRankingSnapshot],
    scorecard_snapshots: Mapping[str, DriverRankingSnapshot],
    reviewer_actor: str = "manager",
    rule_version: str = SCORECARD_COMPARISON_RULE_VERSION,
    comparison_fingerprint: str | None = None,
) -> ScorecardModeComparisonResult:
    """Assembles a typed `ScorecardModeComparisonResult` from legacy & scorecard snapshots."""
    legacy_dict = dict(legacy_snapshots)
    scorecard_dict = dict(scorecard_snapshots)
    if set(legacy_dict.keys()) != set(scorecard_dict.keys()):
        raise ValueError(
            "legacy_snapshots and scorecard_snapshots must contain identical driver keys."
        )

    rows: list[DriverModeComparisonRow] = []
    for drv_name, legacy_snap in legacy_dict.items():
        scorecard_snap = scorecard_dict[drv_name]
        if legacy_snap.tier != scorecard_snap.tier:
            raise ValueError(
                f"Stage 1 tier mismatch for {drv_name!r}: "
                f"legacy={legacy_snap.tier}, scorecard={scorecard_snap.tier}"
            )
        if (
            legacy_snap.eff_min_wkly != scorecard_snap.eff_min_wkly
            or legacy_snap.eff_max_wkly != scorecard_snap.eff_max_wkly
            or legacy_snap.hard_min_wkly != scorecard_snap.hard_min_wkly
        ):
            raise ValueError(
                f"Stage 1 weekly bounds mismatch for {drv_name!r} across ranking modes."
            )

        rank_delta = legacy_snap.final_shift_rank - scorecard_snap.final_shift_rank
        computed_rank_delta = (
            legacy_snap.computed_shift_rank - scorecard_snap.computed_shift_rank
        )
        score_delta = round(
            scorecard_snap.performance_score - legacy_snap.performance_score, 4
        )
        legacy_summary = format_metric_contribution_summary(legacy_snap)
        scorecard_summary = format_metric_contribution_summary(scorecard_snap)
        attribution_summary = format_driver_comparison_attribution(
            legacy_snap, scorecard_snap
        )

        rows.append(
            DriverModeComparisonRow(
                driver_name=scorecard_snap.driver_name,
                shift_type=scorecard_snap.shift_type,
                tier=scorecard_snap.tier,
                in_grace_period=scorecard_snap.in_grace_period,
                attendance_reliability_pct=scorecard_snap.attendance_reliability_pct,
                eff_min_wkly=scorecard_snap.eff_min_wkly,
                eff_max_wkly=scorecard_snap.eff_max_wkly,
                hard_min_wkly=scorecard_snap.hard_min_wkly,
                is_manually_overridden=scorecard_snap.is_manually_overridden,
                manual_rank=scorecard_snap.manual_rank,
                legacy_computed_shift_rank=legacy_snap.computed_shift_rank,
                scorecard_computed_shift_rank=scorecard_snap.computed_shift_rank,
                computed_rank_delta=computed_rank_delta,
                legacy_final_shift_rank=legacy_snap.final_shift_rank,
                scorecard_final_shift_rank=scorecard_snap.final_shift_rank,
                rank_delta=rank_delta,
                legacy_performance_score=legacy_snap.performance_score,
                scorecard_performance_score=scorecard_snap.performance_score,
                score_delta=score_delta,
                legacy_contributions=legacy_snap.metric_contributions,
                scorecard_contributions=scorecard_snap.metric_contributions,
                scorecard_skipped_metrics=scorecard_snap.skipped_metrics,
                is_insufficient_data=scorecard_snap.is_insufficient_data,
                legacy_summary=legacy_summary,
                scorecard_summary=scorecard_summary,
                attribution_summary=attribution_summary,
            )
        )

    rows.sort(
        key=lambda r: (
            _shift_sort_key(r.shift_type),
            r.scorecard_final_shift_rank,
            r.legacy_final_shift_rank,
            r.driver_name.lower(),
        )
    )
    impact_entries = build_ranking_impact_entries(
        legacy_dict, scorecard_dict, mode="scorecard"
    )
    moved_count = sum(1 for r in rows if r.rank_delta != 0)
    insuff_count = sum(1 for r in rows if r.is_insufficient_data)

    resolved_fp = (
        comparison_fingerprint
        if comparison_fingerprint is not None
        else _compute_comparison_fingerprint(
            rule_version=rule_version,
            reviewer_actor=reviewer_actor,
            as_of_date=as_of_date,
            window=window,
            current_policy=current_policy,
            proposed_policy=proposed_policy,
            legacy_snapshots=legacy_dict,
            scorecard_snapshots=scorecard_dict,
            impact_entries=impact_entries,
        )
    )

    return ScorecardModeComparisonResult(
        as_of_date=as_of_date,
        window=window,
        current_policy=current_policy,
        proposed_policy=proposed_policy,
        legacy_snapshots=legacy_dict,
        scorecard_snapshots=scorecard_dict,
        driver_rows=tuple(rows),
        impact_entries=impact_entries,
        moved_driver_count=moved_count,
        insufficient_data_driver_count=insuff_count,
        reviewer_actor=reviewer_actor,
        rule_version=rule_version,
        comparison_fingerprint=resolved_fp,
    )


async def compute_scorecard_mode_comparison_in_session(
    session: AsyncSession,
    drivers: Sequence[DriverProfile],
    *,
    auth_context: AuthContext | None,
    as_of_date: date | None = None,
    policy_override: RankingPolicyConfig | None = None,
) -> ScorecardModeComparisonResult:
    """Evaluates legacy and shadow scorecard rankings over ONE read-only DB session.

    - Enforces `require_explicit_manager(auth_context)` BEFORE ANY SQL.
    - Loads policy, metrics, custom values, overrides, attendance, scorecard inputs,
      AND O(1) row-version state once with `seed_defaults=False` (zero DB writes).
    - Computes a server-side actor-bound SHA-256 `comparison_fingerprint` over all
      activation-relevant inputs.
    - Never persists or activates `proposed_policy`.
    """
    ctx = require_explicit_manager(auth_context)
    reviewer_actor = format_manager_actor(ctx)
    driver_list = list(drivers)

    inputs = await load_ranking_inputs_in_session(
        session,
        driver_list,
        auth_context=ctx,
        as_of_date=as_of_date,
        seed_defaults=False,
        policy_override=policy_override,
        include_scorecard_inputs=True,
        include_scorecard_state=True,
    )

    current_policy = inputs.policy
    legacy_policy = replace(current_policy, use_scorecard_ranking_inputs=False)
    proposed_policy = replace(current_policy, use_scorecard_ranking_inputs=True)

    legacy_snapshots = evaluate_driver_rankings(
        driver_list,
        policy=legacy_policy,
        metrics=inputs.metrics,
        attendance_by_driver=inputs.attendance_by_driver,
        custom_values=inputs.custom_values,
        overrides=inputs.overrides,
        scorecard_inputs=None,
    )
    scorecard_snapshots = evaluate_driver_rankings(
        driver_list,
        policy=proposed_policy,
        metrics=inputs.metrics,
        attendance_by_driver=inputs.attendance_by_driver,
        custom_values=inputs.custom_values,
        overrides=inputs.overrides,
        scorecard_inputs=inputs.scorecard_inputs,
    )
    impact_entries = build_ranking_impact_entries(
        legacy_snapshots, scorecard_snapshots, mode="scorecard"
    )
    fingerprint = _compute_comparison_fingerprint(
        rule_version=SCORECARD_COMPARISON_RULE_VERSION,
        reviewer_actor=reviewer_actor,
        as_of_date=inputs.as_of_date,
        window=inputs.window,
        current_policy=current_policy,
        proposed_policy=proposed_policy,
        legacy_snapshots=legacy_snapshots,
        scorecard_snapshots=scorecard_snapshots,
        impact_entries=impact_entries,
        drivers=driver_list,
        metrics=inputs.metrics,
        custom_values=inputs.custom_values,
        overrides=inputs.overrides,
        attendance_by_driver=inputs.attendance_by_driver,
        scorecard_data_state=inputs.scorecard_data_state,
    )

    return build_scorecard_mode_comparison(
        as_of_date=inputs.as_of_date,
        window=inputs.window,
        current_policy=current_policy,
        proposed_policy=proposed_policy,
        legacy_snapshots=legacy_snapshots,
        scorecard_snapshots=scorecard_snapshots,
        reviewer_actor=reviewer_actor,
        rule_version=SCORECARD_COMPARISON_RULE_VERSION,
        comparison_fingerprint=fingerprint,
    )


async def compute_scorecard_mode_comparison(
    drivers: Sequence[DriverProfile],
    *,
    auth_context: AuthContext | None,
    as_of_date: date | None = None,
    policy_override: RankingPolicyConfig | None = None,
    session: AsyncSession | None = None,
    session_factory: SessionFactory | None = None,
) -> ScorecardModeComparisonResult:
    """Standalone read-only entrypoint for legacy vs shadow scorecard comparison."""
    ctx = require_explicit_manager(auth_context)
    driver_list = list(drivers)

    async def _op(db: AsyncSession) -> ScorecardModeComparisonResult:
        return await compute_scorecard_mode_comparison_in_session(
            db,
            driver_list,
            auth_context=ctx,
            as_of_date=as_of_date,
            policy_override=policy_override,
        )

    return await run_read_session(_op, session=session, session_factory=session_factory)


async def verify_activation_comparison_in_session(
    session: AsyncSession,
    drivers: Sequence[DriverProfile],
    *,
    reviewed_fingerprint: str,
    auth_context: AuthContext | None,
    as_of_date: date | None = None,
    policy_override: RankingPolicyConfig | None = None,
) -> ScorecardModeComparisonResult:
    """Recomputes comparison read-only and verifies `reviewed_fingerprint` matches current state.

    - Enforces `require_explicit_manager(auth_context)` BEFORE ANY SQL.
    - Rejects non-string (including booleans), blank, and malformed digests BEFORE ANY SQL.
    - Never writes to the database or activates scorecard mode.
    - Raises `StaleActivationComparisonError` carrying the fresh comparison on mismatch.
    """
    ctx = require_explicit_manager(auth_context)
    clean_fp = _validate_reviewed_fingerprint(reviewed_fingerprint)

    fresh = await compute_scorecard_mode_comparison_in_session(
        session,
        drivers,
        auth_context=ctx,
        as_of_date=as_of_date,
        policy_override=policy_override,
    )
    if not hmac.compare_digest(clean_fp, fresh.comparison_fingerprint):
        raise StaleActivationComparisonError(
            "Reviewed comparison fingerprint does not match the current manager or "
            "database state; please review the refreshed comparison before activating.",
            fresh_comparison=fresh,
        )
    return fresh


async def verify_activation_comparison(
    drivers: Sequence[DriverProfile],
    *,
    reviewed_fingerprint: str,
    auth_context: AuthContext | None,
    as_of_date: date | None = None,
    policy_override: RankingPolicyConfig | None = None,
    session: AsyncSession | None = None,
    session_factory: SessionFactory | None = None,
) -> ScorecardModeComparisonResult:
    """Standalone read-only consent validator for reviewed activation comparisons."""
    ctx = require_explicit_manager(auth_context)
    clean_fp = _validate_reviewed_fingerprint(reviewed_fingerprint)
    driver_list = list(drivers)

    async def _op(db: AsyncSession) -> ScorecardModeComparisonResult:
        return await verify_activation_comparison_in_session(
            db,
            driver_list,
            reviewed_fingerprint=clean_fp,
            auth_context=ctx,
            as_of_date=as_of_date,
            policy_override=policy_override,
        )

    return await run_read_session(_op, session=session, session_factory=session_factory)
