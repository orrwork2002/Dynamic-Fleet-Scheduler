"""Unit tests for pure Python `src/ranking_engine.py` (A2, A3, D-013)."""

from __future__ import annotations

import ast
from datetime import UTC, time
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pytest

from src.models import DriverProfile
from src.performance_models import PerformancePolicyConfig
from src.ranking_engine import (
    BUILTIN_METRIC_ATTENDANCE_RELIABILITY,
    BUILTIN_METRIC_AVAIL_DAYS,
    BUILTIN_METRIC_ON_TIME,
    DIRECTION_HIGHER_IS_BETTER,
    DIRECTION_LOWER_IS_BETTER,
    NEUTRAL_NORMALIZED_SCORE,
    NORM_MODE_FLEET_MINMAX,
    NORM_MODE_PERCENT_0_100,
    TIER1_THRESHOLD_PRESETS,
    DriverAttendanceSummary,
    DriverRankingSnapshot,
    DriverRankOverride,
    RankingMetricSpec,
    RankingPolicyConfig,
    compute_effective_weekly_bounds,
    compute_reliability_metrics,
    evaluate_driver_rankings,
    export_ranking_stats_csv,
    format_metric_contribution_summary,
    get_default_builtin_metrics,
    get_default_ranking_metrics,
    normalize_metric_values,
    parse_ranking_stats_csv,
    resolve_shift_ranks,
    sanitize_csv_text_cell,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_driver(
    name: str,
    *,
    shift_type: str = "Morning",
    min_wkly: int = 3,
    max_wkly: int = 5,
    hard_min_wkly: int = 2,
    avail_days: int = 5,
    is_fill_in: bool = False,
) -> DriverProfile:
    return DriverProfile(
        name=name,
        shift_type=shift_type,
        status="Active",
        avail_days_per_wk=avail_days,
        min_wkly=min_wkly,
        max_wkly=max_wkly,
        target_2wk=min_wkly + max_wkly,
        target_w1=min_wkly,
        target_w2=max_wkly,
        available_weekdays=list(range(avail_days)),
        is_fill_in=is_fill_in,
        hard_min_wkly=hard_min_wkly,
    )


def test_ranking_engine_has_zero_streamlit_or_db_imports() -> None:
    """Enforces pure-module boundary: zero `streamlit` or `sqlalchemy` imports in `src/ranking_engine.py`."""
    source = (REPO_ROOT / "src" / "ranking_engine.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported_roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_roots.add(node.module.split(".")[0])
    assert "streamlit" not in imported_roots
    assert "sqlalchemy" not in imported_roots
    assert "src.database" not in source


def test_policy_and_metric_spec_validation_and_defaults() -> None:
    """Verifies `RankingPolicyConfig`, `RankingMetricSpec`, and default built-in metrics."""
    policy = RankingPolicyConfig()
    assert policy.enabled is True
    assert policy.tier1_reliability_threshold == 95.0
    assert policy.tier2_floor_reliability_pct == 70.0
    assert policy.tardy_weight == 0.5
    assert policy.lookback_days == 60
    assert policy.min_scheduled_shifts_for_tier2 == 5
    assert TIER1_THRESHOLD_PRESETS == (100.0, 95.0, 90.0)

    builtins = get_default_builtin_metrics()
    assert [m.metric_key for m in builtins] == [
        BUILTIN_METRIC_ATTENDANCE_RELIABILITY,
        BUILTIN_METRIC_ON_TIME,
        BUILTIN_METRIC_AVAIL_DAYS,
    ]
    assert all(m.is_builtin for m in builtins)

    with pytest.raises(ValueError, match="strictly less"):
        RankingPolicyConfig(
            tier1_reliability_threshold=90.0, tier2_floor_reliability_pct=90.0
        )
    with pytest.raises(ValueError, match="tardy_weight"):
        RankingPolicyConfig(tardy_weight=-0.1)
    with pytest.raises(ValueError, match="finite"):
        RankingPolicyConfig(tier1_reliability_threshold=float("nan"))

    with pytest.raises(ValueError, match="direction"):
        RankingMetricSpec(metric_key="m1", display_name="M1", direction="sideways")
    with pytest.raises(ValueError, match="normalization_mode"):
        RankingMetricSpec(
            metric_key="m1", display_name="M1", normalization_mode="zscore"
        )
    with pytest.raises(ValueError, match="weight"):
        RankingMetricSpec(metric_key="m1", display_name="M1", weight=-1.0)


def test_excused_denominator_reliability_and_tardy_weight_math() -> None:
    """Verifies excused call-outs exclude from both numerator and denominator, and excused tardies carry zero penalty."""
    # 10 total scheduled, 2 excused call-outs => effective_scheduled = 8
    # 1 unexcused call-out + 2 unexcused tardies (weight 0.5 => 1.0) => 2.0 penalties / 8 => 75.0%
    # Excused tardies (3) are ignored.
    summary = DriverAttendanceSummary(
        driver_name="Alex",
        total_scheduled_shifts=10,
        unexcused_callouts=1,
        excused_callouts=2,
        unexcused_tardies=2,
        excused_tardies=3,
    )
    rel_pct, on_time_pct, eff_sched = compute_reliability_metrics(
        summary, tardy_weight=0.5
    )
    assert eff_sched == 8
    assert rel_pct == 75.0
    # Worked effective = 8 - 1 = 7; 2 unexcused tardies => 100 * (1 - 2/7) = 71.43%
    assert on_time_pct == 71.43

    # All scheduled shifts excused => effective_scheduled = 0 => 100% reliability & on-time
    all_excused = DriverAttendanceSummary(
        driver_name="Taylor",
        total_scheduled_shifts=4,
        excused_callouts=4,
        excused_tardies=2,
    )
    assert compute_reliability_metrics(all_excused) == (100.0, 100.0, 0)


@pytest.mark.parametrize("threshold", [100.0, 95.0, 90.0])
def test_two_tier_bounds_presets_grace_period_and_linear_scaling(
    threshold: float,
) -> None:
    """Verifies Tier 1 preservation, grace period, and Tier 2 linear scaling down to `hard_min_wkly`."""
    policy = RankingPolicyConfig(
        tier1_reliability_threshold=threshold,
        tier2_floor_reliability_pct=70.0,
        min_scheduled_shifts_for_tier2=5,
    )

    # At threshold => Tier 1, bounds untouched
    tier, in_grace, eff_min, eff_max = compute_effective_weekly_bounds(
        base_min_wkly=3,
        base_max_wkly=5,
        hard_min_wkly=2,
        reliability_pct=threshold,
        effective_scheduled_shifts=10,
        policy=policy,
    )
    assert (tier, in_grace, eff_min, eff_max) == (1, False, 3, 5)

    # Below threshold but inside grace period (< 5 effective scheduled) => Tier 1 protected
    tier, in_grace, eff_min, eff_max = compute_effective_weekly_bounds(
        base_min_wkly=3,
        base_max_wkly=5,
        hard_min_wkly=2,
        reliability_pct=60.0,
        effective_scheduled_shifts=4,
        policy=policy,
    )
    assert (tier, in_grace, eff_min, eff_max) == (1, True, 3, 5)

    # At or below Tier 2 floor (70%) => both eff_min and eff_max collapse to hard_min_wkly
    tier, in_grace, eff_min, eff_max = compute_effective_weekly_bounds(
        base_min_wkly=3,
        base_max_wkly=5,
        hard_min_wkly=2,
        reliability_pct=65.0,
        effective_scheduled_shifts=10,
        policy=policy,
    )
    assert (tier, in_grace, eff_min, eff_max) == (2, False, 2, 2)

    # Midpoint between 70% and threshold => linear scaling strictly within [hard_min, base_max]
    midpoint = (70.0 + threshold) / 2.0
    tier, in_grace, eff_min, eff_max = compute_effective_weekly_bounds(
        base_min_wkly=3,
        base_max_wkly=5,
        hard_min_wkly=1,
        reliability_pct=midpoint,
        effective_scheduled_shifts=10,
        policy=policy,
    )
    assert tier == 2
    assert in_grace is False
    assert (eff_min, eff_max) == (2, 3)

    # Fill-In driver (min_wkly=0, hard_min_wkly=0, max_wkly=5) scales safely
    tier, in_grace, eff_min, eff_max = compute_effective_weekly_bounds(
        base_min_wkly=0,
        base_max_wkly=5,
        hard_min_wkly=0,
        reliability_pct=70.0,
        effective_scheduled_shifts=10,
        policy=policy,
    )
    assert (tier, in_grace, eff_min, eff_max) == (2, False, 0, 0)


def test_hybrid_normalization_zero_spread_median_imputation_and_nan_rejection() -> None:
    """Verifies `percent_0_100` vs `fleet_minmax`, direction, zero-spread `50.0`, median imputation, and NaN rejection."""
    # fleet_minmax lower_is_better with missing value imputed to fleet median (20.0)
    spec_lower = RankingMetricSpec(
        metric_key="complaints",
        display_name="Complaints",
        weight=20.0,
        direction=DIRECTION_LOWER_IS_BETTER,
        normalization_mode=NORM_MODE_FLEET_MINMAX,
    )
    imputed, scores = normalize_metric_values(
        spec_lower, {"A": 0.0, "B": 20.0, "C": 40.0, "D": None}
    )
    assert imputed["D"] == 20.0
    assert scores == {"A": 100.0, "B": 50.0, "C": 0.0, "D": 50.0}

    # Zero-spread fleet_minmax returns neutral 50.0
    spec_zero = RankingMetricSpec(
        metric_key="tenure",
        display_name="Tenure",
        weight=10.0,
        direction=DIRECTION_HIGHER_IS_BETTER,
        normalization_mode=NORM_MODE_FLEET_MINMAX,
    )
    _, zero_scores = normalize_metric_values(spec_zero, {"A": 3.0, "B": 3.0, "C": None})
    assert zero_scores == {
        "A": NEUTRAL_NORMALIZED_SCORE,
        "B": NEUTRAL_NORMALIZED_SCORE,
        "C": NEUTRAL_NORMALIZED_SCORE,
    }

    # All missing values return neutral 50.0
    _, missing_scores = normalize_metric_values(spec_zero, {"A": None, "B": None})
    assert missing_scores == {
        "A": NEUTRAL_NORMALIZED_SCORE,
        "B": NEUTRAL_NORMALIZED_SCORE,
    }

    # percent_0_100 with lower_is_better
    spec_pct = RankingMetricSpec(
        metric_key="defect_rate",
        display_name="Defect Rate %",
        weight=10.0,
        direction=DIRECTION_LOWER_IS_BETTER,
        normalization_mode=NORM_MODE_PERCENT_0_100,
    )
    _, pct_scores = normalize_metric_values(spec_pct, {"A": 5.0, "B": 120.0})
    assert pct_scores == {"A": 95.0, "B": 0.0}

    # NaN / Inf rejected
    with pytest.raises(ValueError, match="finite"):
        normalize_metric_values(spec_zero, {"A": float("nan")})
    with pytest.raises(ValueError, match="finite"):
        normalize_metric_values(spec_zero, {"A": float("inf")})


def test_per_shift_ranking_manual_override_collision_and_tier2_isolation() -> None:
    """Verifies per-shift ranking (`Morning` #1..N, `Afternoon` #1..M) and `D-013c` override pin collisions without altering Tier 2 bounds."""
    drivers = [
        _make_driver("Alex", shift_type="Morning", avail_days=6),
        _make_driver("Taylor", shift_type="Morning", avail_days=5),
        _make_driver("Jordan", shift_type="Morning", avail_days=4, hard_min_wkly=1),
        _make_driver("Morgan", shift_type="Afternoon", avail_days=6),
        _make_driver("Chris", shift_type="Afternoon", avail_days=4),
    ]
    attendance = {
        "Alex": DriverAttendanceSummary("Alex", total_scheduled_shifts=10),
        "Taylor": DriverAttendanceSummary("Taylor", total_scheduled_shifts=10),
        "Jordan": DriverAttendanceSummary(
            "Jordan", total_scheduled_shifts=10, unexcused_callouts=3
        ),  # 70% => Tier 2
        "Morgan": DriverAttendanceSummary("Morgan", total_scheduled_shifts=10),
        "Chris": DriverAttendanceSummary(
            "Chris", total_scheduled_shifts=10, unexcused_callouts=1
        ),
    }
    # Pin BOTH Taylor and Jordan (Tier 2!) to rank #1 on Morning
    overrides = [
        DriverRankOverride("Taylor", manual_rank=1, override_reason="Lead trainer"),
        DriverRankOverride(
            "Jordan", manual_rank=1, override_reason="Temporary route lead"
        ),
    ]
    snapshots: dict[str, DriverRankingSnapshot] = evaluate_driver_rankings(
        drivers,
        attendance_by_driver=attendance,
        overrides=overrides,
    )

    # Morning ranks are unique & contiguous 1..3; Taylor had better computed rank than Jordan so Taylor gets #1, Jordan gets #2, Alex gets #3
    assert snapshots["Alex"].computed_shift_rank == 1
    assert snapshots["Taylor"].computed_shift_rank == 2
    assert snapshots["Jordan"].computed_shift_rank == 3

    assert snapshots["Taylor"].final_shift_rank == 1
    assert snapshots["Jordan"].final_shift_rank == 2
    assert snapshots["Alex"].final_shift_rank == 3

    # D-013c: Manual pin NEVER alters Jordan's Tier 2 status or scaled weekly bounds!
    assert snapshots["Jordan"].tier == 2
    assert snapshots["Jordan"].eff_min_wkly == 1
    assert snapshots["Jordan"].eff_max_wkly == 1
    assert snapshots["Jordan"].is_manually_overridden is True
    assert snapshots["Jordan"].override_reason == "Temporary route lead"

    # Afternoon ranks are independent 1..2
    assert snapshots["Morgan"].final_shift_rank == 1
    assert snapshots["Chris"].final_shift_rank == 2

    # Pin collision at the tail of a 3-driver shift resolves deterministically without losing slots
    tail_collision = resolve_shift_ranks(
        ["A", "B", "C"],
        {
            "a": DriverRankOverride("A", manual_rank=3, override_reason="Pin tail 1"),
            "b": DriverRankOverride("B", manual_rank=3, override_reason="Pin tail 2"),
        },
    )
    assert tail_collision == {"C": 1, "B": 2, "A": 3}


def test_zero_total_weight_falls_back_to_neutral_score() -> None:
    """Verifies zero total weights produce neutral `50.0` composite score without ZeroDivisionError."""
    drivers = [_make_driver("Alex"), _make_driver("Taylor")]
    zero_metrics = [
        RankingMetricSpec(
            metric_key=BUILTIN_METRIC_ATTENDANCE_RELIABILITY,
            display_name="Reliability",
            weight=0.0,
            is_builtin=True,
        )
    ]
    snaps = evaluate_driver_rankings(drivers, metrics=zero_metrics)
    assert snaps["Alex"].composite_score == NEUTRAL_NORMALIZED_SCORE
    assert snaps["Taylor"].composite_score == NEUTRAL_NORMALIZED_SCORE


def test_csv_parse_and_export_bom_nan_rejection_and_formula_escaping() -> None:
    """Verifies UTF-8 BOM parsing, NaN/Inf/malformed rejection, and formula-injection escaping on export."""
    # UTF-8 BOM bytes with blank cell (missing) and negative valid number
    raw_bytes = "\ufeffdriver_name,safety_score,delta_metric\nAlex,95.5,-1.5\nTaylor,,2.0\n".encode(
        "utf-8"
    )
    parsed = parse_ranking_stats_csv(
        raw_bytes, allowed_metric_keys={"safety_score", "delta_metric"}
    )
    assert parsed.row_count == 2
    assert parsed.metric_keys == ("safety_score", "delta_metric")
    assert parsed.values == {
        ("Alex", "safety_score"): 95.5,
        ("Alex", "delta_metric"): -1.5,
        ("Taylor", "delta_metric"): 2.0,
    }

    # Reject NaN, Inf, non-numeric, unknown metric, duplicate driver, malformed row
    with pytest.raises(ValueError, match="Non-finite"):
        parse_ranking_stats_csv("driver_name,safety_score\nAlex,NaN\n")
    with pytest.raises(ValueError, match="Non-finite"):
        parse_ranking_stats_csv("driver_name,safety_score\nAlex,inf\n")
    with pytest.raises(ValueError, match="Invalid numeric"):
        parse_ranking_stats_csv("driver_name,safety_score\nAlex,abc\n")
    with pytest.raises(ValueError, match="unknown metric"):
        parse_ranking_stats_csv(
            "driver_name,bad_col\nAlex,10\n", allowed_metric_keys={"safety_score"}
        )
    with pytest.raises(ValueError, match="Duplicate driver_name"):
        parse_ranking_stats_csv("driver_name,safety_score\nAlex,10\nalex,20\n")
    with pytest.raises(ValueError, match="expected 2"):
        parse_ranking_stats_csv("driver_name,safety_score\nAlex,10,extra\n")

    # Formula-injection escaping on text cells while keeping negative numeric cells intact
    assert sanitize_csv_text_cell("=CMD|' /C calc'!A0").startswith("'=")
    assert sanitize_csv_text_cell("+SUM(A1)").startswith("'+")
    assert sanitize_csv_text_cell("-1+1").startswith("'-")
    assert sanitize_csv_text_cell("@import").startswith("'@")
    assert sanitize_csv_text_cell("\tTab").startswith("'\t")
    for ws_formula in (
        " =SUM(1,1)",
        "   +cmd|' /C calc'!A0",
        " -2+3",
        " @SUM(A1:A2)",
        "\n=1+1",
        "\u00a0=1+1",
    ):
        assert sanitize_csv_text_cell(ws_formula) == f"'{ws_formula}"
    assert sanitize_csv_text_cell("  Alex") == "  Alex"

    custom_metric = RankingMetricSpec(
        metric_key="delta_metric",
        display_name="Delta",
        weight=10.0,
        is_builtin=False,
    )
    evil_driver = _make_driver("=EvilDriver")
    csv_out = export_ranking_stats_csv(
        [evil_driver],
        [custom_metric],
        custom_values={("=EvilDriver", "delta_metric"): -2.5},
    )
    lines = csv_out.strip().splitlines()
    assert lines[0] == "driver_name,delta_metric"
    assert lines[1] == "'=EvilDriver,-2.5"


def test_default_hierarchical_metrics_and_no_hardcoded_custom_keys_in_ranking_logic() -> (
    None
):
    """Verifies default 50/30/20 weights, disabled availability, and zero hardcoded custom keys in scoring logic."""
    defaults = get_default_ranking_metrics()
    by_key = {m.metric_key: m for m in defaults}

    assert set(by_key.keys()) == {
        "shifts_finished_early",
        BUILTIN_METRIC_ON_TIME,
        "speed_percentage",
        BUILTIN_METRIC_AVAIL_DAYS,
        BUILTIN_METRIC_ATTENDANCE_RELIABILITY,
    }
    assert by_key["shifts_finished_early"].weight == 50.0
    assert by_key["shifts_finished_early"].direction == DIRECTION_LOWER_IS_BETTER
    assert by_key["shifts_finished_early"].normalization_mode == NORM_MODE_PERCENT_0_100
    assert by_key["shifts_finished_early"].is_active is True
    assert by_key["shifts_finished_early"].is_builtin is False

    assert by_key[BUILTIN_METRIC_ON_TIME].weight == 30.0
    assert by_key[BUILTIN_METRIC_ON_TIME].direction == DIRECTION_HIGHER_IS_BETTER
    assert by_key[BUILTIN_METRIC_ON_TIME].normalization_mode == NORM_MODE_PERCENT_0_100
    assert by_key[BUILTIN_METRIC_ON_TIME].is_active is True
    assert by_key[BUILTIN_METRIC_ON_TIME].is_builtin is True

    assert by_key["speed_percentage"].weight == 20.0
    assert by_key["speed_percentage"].direction == DIRECTION_LOWER_IS_BETTER
    assert by_key["speed_percentage"].normalization_mode == NORM_MODE_FLEET_MINMAX
    assert by_key["speed_percentage"].is_active is True
    assert by_key["speed_percentage"].is_builtin is False

    assert by_key[BUILTIN_METRIC_AVAIL_DAYS].is_active is False
    assert by_key[BUILTIN_METRIC_AVAIL_DAYS].weight == 0.0
    assert by_key[BUILTIN_METRIC_ATTENDANCE_RELIABILITY].is_active is False
    assert by_key[BUILTIN_METRIC_ATTENDANCE_RELIABILITY].weight == 0.0

    # Ranking evaluation & normalization functions must never hardcode custom metric keys
    source = (REPO_ROOT / "src" / "ranking_engine.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in (
            "evaluate_driver_rankings",
            "normalize_metric_values",
            "compute_reliability_metrics",
            "compute_effective_weekly_bounds",
        ):
            literals = {
                child.value
                for child in ast.walk(node)
                if isinstance(child, ast.Constant) and isinstance(child.value, str)
            }
            assert "shifts_finished_early" not in literals
            assert "speed_percentage" not in literals

    # evaluate_driver_rankings(metrics=None) uses the default 50/30/20 metrics out of the box
    default_snaps = evaluate_driver_rankings(
        [_make_driver("Fast"), _make_driver("Slow")],
        custom_values={
            ("Fast", "shifts_finished_early"): 5.0,
            ("Slow", "shifts_finished_early"): 40.0,
            ("Fast", "speed_percentage"): 0.5,
            ("Slow", "speed_percentage"): 4.5,
        },
    )
    assert default_snaps["Fast"].performance_score == 97.5
    assert default_snaps["Slow"].performance_score == 60.0


def test_hierarchical_tier1_always_outranks_tier2_under_automated_ranking() -> None:
    """Tier 1 (including grace period) strictly outranks Tier 2 even when Tier 2 has a 100.0 Performance Score."""
    drivers = [
        _make_driver("Tier1Weak", avail_days=4),
        _make_driver("Tier1GraceWeak", avail_days=4),
        _make_driver("Tier2Star", avail_days=7),
    ]
    attendance = {
        "Tier1Weak": DriverAttendanceSummary(
            "Tier1Weak", total_scheduled_shifts=20, unexcused_callouts=1
        ),  # 95% -> Tier 1
        "Tier1GraceWeak": DriverAttendanceSummary(
            "Tier1GraceWeak", total_scheduled_shifts=4, unexcused_callouts=2
        ),  # 50% but <5 shifts -> Tier 1 (Grace)
        "Tier2Star": DriverAttendanceSummary(
            "Tier2Star", total_scheduled_shifts=20, unexcused_callouts=2
        ),  # 90% -> Tier 2
    }
    custom_values = {
        ("Tier1Weak", "shifts_finished_early"): 90.0,  # poor productivity -> norm 10
        ("Tier1Weak", "speed_percentage"): 10.0,  # worst speeding -> norm 0
        ("Tier1GraceWeak", "shifts_finished_early"): 95.0,  # norm 5
        ("Tier1GraceWeak", "speed_percentage"): 10.0,  # norm 0
        ("Tier2Star", "shifts_finished_early"): 0.0,  # perfect -> norm 100
        ("Tier2Star", "speed_percentage"): 0.0,  # perfect -> norm 100
    }
    snaps = evaluate_driver_rankings(
        drivers,
        metrics=get_default_ranking_metrics(),
        attendance_by_driver=attendance,
        custom_values=custom_values,
    )

    assert snaps["Tier1Weak"].tier == 1
    assert snaps["Tier1GraceWeak"].tier == 1
    assert snaps["Tier1GraceWeak"].in_grace_period is True
    assert snaps["Tier2Star"].tier == 2
    assert snaps["Tier2Star"].performance_score == 100.0
    assert snaps["Tier1Weak"].performance_score < snaps["Tier2Star"].performance_score
    assert (
        snaps["Tier1GraceWeak"].performance_score < snaps["Tier2Star"].performance_score
    )

    # Automated ranking strictly places BOTH Tier 1 drivers above Tier 2
    assert snaps["Tier1Weak"].final_shift_rank == 1
    assert snaps["Tier1GraceWeak"].final_shift_rank == 2
    assert snaps["Tier2Star"].final_shift_rank == 3

    # Manual override can still override automated tier ordering without changing Tier 2 bounds
    overridden = evaluate_driver_rankings(
        drivers,
        metrics=get_default_ranking_metrics(),
        attendance_by_driver=attendance,
        custom_values=custom_values,
        overrides=[
            DriverRankOverride("Tier2Star", manual_rank=1, override_reason="Route lead")
        ],
    )
    assert overridden["Tier2Star"].final_shift_rank == 1
    assert overridden["Tier2Star"].computed_shift_rank == 3
    assert overridden["Tier2Star"].tier == 2
    assert overridden["Tier2Star"].eff_max_wkly < overridden["Tier2Star"].base_max_wkly


def test_95pct_superior_performer_outranks_100pct_inferior_performer_within_tier1() -> (
    None
):
    """Within Tier 1, a 95% attendance driver with higher Performance Score strictly outranks a 100% attendance driver."""
    drivers = [
        _make_driver("HighPerf95", avail_days=4),
        _make_driver("LowPerf100", avail_days=7),
    ]
    attendance = {
        "HighPerf95": DriverAttendanceSummary(
            "HighPerf95", total_scheduled_shifts=20, unexcused_callouts=1
        ),  # 95.0% -> Tier 1
        "LowPerf100": DriverAttendanceSummary(
            "LowPerf100", total_scheduled_shifts=20, unexcused_callouts=0
        ),  # 100.0% -> Tier 1
    }
    custom_values = {
        ("HighPerf95", "shifts_finished_early"): 5.0,  # norm 95
        ("HighPerf95", "speed_percentage"): 0.5,  # norm 100
        ("LowPerf100", "shifts_finished_early"): 35.0,  # norm 65
        ("LowPerf100", "speed_percentage"): 4.5,  # norm 0
    }
    snaps = evaluate_driver_rankings(
        drivers,
        metrics=get_default_ranking_metrics(),
        attendance_by_driver=attendance,
        custom_values=custom_values,
    )

    assert snaps["HighPerf95"].tier == 1
    assert snaps["LowPerf100"].tier == 1
    assert snaps["HighPerf95"].attendance_reliability_pct == 95.0
    assert snaps["LowPerf100"].attendance_reliability_pct == 100.0
    # HighPerf95: 0.5*95 + 0.3*100 + 0.2*100 = 97.5
    # LowPerf100: 0.5*65 + 0.3*100 + 0.2*0   = 62.5
    assert snaps["HighPerf95"].performance_score == 97.5
    assert snaps["LowPerf100"].performance_score == 62.5
    assert snaps["HighPerf95"].final_shift_rank == 1
    assert snaps["LowPerf100"].final_shift_rank == 2
    # Weighted contribution points sum cleanly to Performance Score
    for snap in snaps.values():
        assert round(
            sum(c.weighted_points for c in snap.metric_contributions), 2
        ) == round(snap.performance_score, 2)
        assert format_metric_contribution_summary(snap) != "—"


def test_within_tier_attendance_changes_do_not_affect_performance_score_and_break_ties() -> (
    None
):
    """Attendance changes within a tier leave Performance Score invariant (even with legacy attendance weight), while breaking exact ties."""
    drivers = [
        _make_driver("Alpha", avail_days=5),
        _make_driver("Beta", avail_days=7),
    ]
    custom_values = {
        ("Alpha", "shifts_finished_early"): 10.0,
        ("Beta", "shifts_finished_early"): 10.0,
        ("Alpha", "speed_percentage"): 2.0,
        ("Beta", "speed_percentage"): 2.0,
    }
    # Even if an existing legacy DB still has attendance_reliability_pct active with weight=50,
    # it MUST be excluded from Performance Score!
    legacy_weighted_metrics = [
        RankingMetricSpec(
            metric_key=BUILTIN_METRIC_ATTENDANCE_RELIABILITY,
            display_name="Attendance Reliability %",
            weight=50.0,
            direction=DIRECTION_HIGHER_IS_BETTER,
            normalization_mode=NORM_MODE_PERCENT_0_100,
            is_builtin=True,
            is_active=True,
            display_order=1,
        ),
        *get_default_ranking_metrics()[:-1],
    ]

    att_run1 = {
        "Alpha": DriverAttendanceSummary("Alpha", total_scheduled_shifts=20),  # 100%
        "Beta": DriverAttendanceSummary(
            "Beta", total_scheduled_shifts=20, unexcused_callouts=1
        ),  # 95%
    }
    att_run2 = {
        "Alpha": DriverAttendanceSummary(
            "Alpha", total_scheduled_shifts=20, unexcused_callouts=1
        ),  # 95%
        "Beta": DriverAttendanceSummary("Beta", total_scheduled_shifts=20),  # 100%
    }

    for metric_set in (get_default_ranking_metrics(), legacy_weighted_metrics):
        snaps1 = evaluate_driver_rankings(
            drivers,
            metrics=metric_set,
            attendance_by_driver=att_run1,
            custom_values=custom_values,
        )
        snaps2 = evaluate_driver_rankings(
            drivers,
            metrics=metric_set,
            attendance_by_driver=att_run2,
            custom_values=custom_values,
        )

        # Performance Score is invariant to within-tier attendance changes
        assert snaps1["Alpha"].performance_score == snaps2["Alpha"].performance_score
        assert snaps1["Beta"].performance_score == snaps2["Beta"].performance_score
        assert snaps1["Alpha"].performance_score == snaps1["Beta"].performance_score

        # Attendance reliability acts strictly as tie-breaker #3 on identical Performance Score
        assert snaps1["Alpha"].final_shift_rank == 1
        assert snaps1["Beta"].final_shift_rank == 2
        assert snaps2["Beta"].final_shift_rank == 1
        assert snaps2["Alpha"].final_shift_rank == 2

        # Attendance metric contribution is tagged excluded_tier_gate with 0 weighted points
        att_contrib = next(
            c
            for c in snaps1["Alpha"].metric_contributions
            if c.metric_key == BUILTIN_METRIC_ATTENDANCE_RELIABILITY
        )
        assert att_contrib.status == "excluded_tier_gate"
        assert att_contrib.weighted_points == 0.0
        assert att_contrib.effective_weight_share == 0.0


def test_speeding_normalization_rewards_lower_percentages_and_edge_cases() -> None:
    """Verifies lower speeding percentages score higher and edge cases (missing, single sample, identical, disabled, custom) behave safely."""
    drivers = [
        _make_driver("Smooth", avail_days=4),
        _make_driver("Moderate", avail_days=5),
        _make_driver("Fast", avail_days=7),
        _make_driver("Unmeasured", avail_days=6),
    ]
    metrics = get_default_ranking_metrics()
    # Tie shifts_finished_early and on_time_pct across all drivers so speeding decides order
    custom_values = {
        ("Smooth", "shifts_finished_early"): 10.0,
        ("Moderate", "shifts_finished_early"): 10.0,
        ("Fast", "shifts_finished_early"): 10.0,
        ("Unmeasured", "shifts_finished_early"): 10.0,
        ("Smooth", "speed_percentage"): 0.5,
        ("Moderate", "speed_percentage"): 2.5,
        ("Fast", "speed_percentage"): 4.5,
        # Unmeasured omitted -> imputed to median 2.5 -> norm 50.0
    }
    snaps = evaluate_driver_rankings(
        drivers, metrics=metrics, custom_values=custom_values
    )
    assert snaps["Smooth"].normalized_metric_scores["speed_percentage"] == 100.0
    assert snaps["Moderate"].normalized_metric_scores["speed_percentage"] == 50.0
    assert snaps["Unmeasured"].normalized_metric_scores["speed_percentage"] == 50.0
    assert snaps["Fast"].normalized_metric_scores["speed_percentage"] == 0.0
    assert (
        snaps["Smooth"].performance_score
        > snaps["Moderate"].performance_score
        == snaps["Unmeasured"].performance_score
        > snaps["Fast"].performance_score
    )
    assert snaps["Smooth"].final_shift_rank == 1
    assert snaps["Fast"].final_shift_rank == 4
    unm_spd = next(
        c
        for c in snaps["Unmeasured"].metric_contributions
        if c.metric_key == "speed_percentage"
    )
    assert unm_spd.was_imputed is True
    assert unm_spd.status == "imputed"

    # Insufficient samples (<2 observed values for fleet_minmax) -> skipped cleanly, no distortion
    single_sample = evaluate_driver_rankings(
        drivers,
        metrics=metrics,
        custom_values={("Smooth", "speed_percentage"): 1.0},
    )
    spd_single = next(
        c
        for c in single_sample["Smooth"].metric_contributions
        if c.metric_key == "speed_percentage"
    )
    sfe_nodata = next(
        c
        for c in single_sample["Smooth"].metric_contributions
        if c.metric_key == "shifts_finished_early"
    )
    assert spd_single.status == "insufficient_samples"
    assert spd_single.effective_weight_share == 0.0
    assert sfe_nodata.status == "no_data"
    assert sfe_nodata.effective_weight_share == 0.0
    # Only on_time_pct (100% for all) has usable data -> re-normalized to 100.0
    assert single_sample["Smooth"].performance_score == 100.0

    # Arbitrary custom metric works identically without hardcoding
    custom_only = [
        RankingMetricSpec(
            metric_key="idle_minutes_avg",
            display_name="Avg Idle Minutes",
            weight=100.0,
            direction=DIRECTION_LOWER_IS_BETTER,
            normalization_mode=NORM_MODE_FLEET_MINMAX,
            is_builtin=False,
            is_active=True,
        )
    ]
    custom_snaps = evaluate_driver_rankings(
        drivers[:3],
        metrics=custom_only,
        custom_values={
            ("Smooth", "idle_minutes_avg"): 5.0,
            ("Moderate", "idle_minutes_avg"): 15.0,
            ("Fast", "idle_minutes_avg"): 25.0,
        },
    )
    assert custom_snaps["Smooth"].performance_score == 100.0
    assert custom_snaps["Moderate"].performance_score == 50.0
    assert custom_snaps["Fast"].performance_score == 0.0


def test_hierarchical_ranking_is_deterministic_across_input_permutations() -> None:
    """Shuffling drivers, metrics, custom values, attendance, and overrides produces identical snapshots."""
    base_drivers = [
        _make_driver("Zoe", shift_type="Morning"),
        _make_driver("Aaron", shift_type="Morning"),
        _make_driver("Maya", shift_type="Morning"),
        _make_driver("Liam", shift_type="Morning"),
        _make_driver("Noah", shift_type="Afternoon"),
        _make_driver("Emma", shift_type="Afternoon"),
    ]
    base_attendance = {
        "Zoe": DriverAttendanceSummary("Zoe", total_scheduled_shifts=20),
        "Aaron": DriverAttendanceSummary(
            "Aaron", total_scheduled_shifts=20, unexcused_callouts=1
        ),
        "Maya": DriverAttendanceSummary(
            "Maya", total_scheduled_shifts=20, unexcused_callouts=2
        ),
        "Liam": DriverAttendanceSummary(
            "Liam", total_scheduled_shifts=20, unexcused_callouts=1
        ),
        "Noah": DriverAttendanceSummary("Noah", total_scheduled_shifts=10),
        "Emma": DriverAttendanceSummary(
            "Emma", total_scheduled_shifts=10, unexcused_callouts=2
        ),
    }
    base_values = {
        ("Zoe", "shifts_finished_early"): 15.0,
        ("Aaron", "shifts_finished_early"): 10.0,
        ("Maya", "shifts_finished_early"): 0.0,
        ("Liam", "shifts_finished_early"): 10.0,
        ("Zoe", "speed_percentage"): 2.0,
        ("Aaron", "speed_percentage"): 1.0,
        ("Maya", "speed_percentage"): 0.5,
        ("Liam", "speed_percentage"): 1.0,
    }
    base_overrides = [
        DriverRankOverride("Maya", manual_rank=2, override_reason="Trainer"),
    ]
    base_metrics = get_default_ranking_metrics()

    ref = evaluate_driver_rankings(
        base_drivers,
        metrics=base_metrics,
        attendance_by_driver=base_attendance,
        custom_values=base_values,
        overrides=base_overrides,
    )
    rev = evaluate_driver_rankings(
        list(reversed(base_drivers)),
        metrics=list(reversed(base_metrics)),
        attendance_by_driver=dict(reversed(list(base_attendance.items()))),
        custom_values=dict(reversed(list(base_values.items()))),
        overrides=list(reversed(base_overrides)),
    )
    assert ref == rev


def test_inactive_drivers_excluded_from_fleet_minmax_medians_and_shift_ranks() -> None:
    """Inactive roster drivers never distort fleet_minmax/medians, steal Tier 1 Grace ranks, or populate skipped metric matrices."""
    active_1 = _make_driver("Active1", shift_type="Morning")
    active_2 = _make_driver("Active2", shift_type="Morning")
    active_t2 = _make_driver("ActiveT2", shift_type="Morning")
    inactive_outlier = DriverProfile(
        name="InactiveSpeeder",
        shift_type="Morning",
        status="Inactive",
        avail_days_per_wk=5,
        min_wkly=3,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
        available_weekdays=[1, 2, 3, 4, 5],
        hard_min_wkly=2,
    )
    attendance = {
        "Active1": DriverAttendanceSummary("Active1", total_scheduled_shifts=20),
        "Active2": DriverAttendanceSummary(
            "Active2", total_scheduled_shifts=20, unexcused_callouts=1
        ),
        "ActiveT2": DriverAttendanceSummary(
            "ActiveT2", total_scheduled_shifts=20, unexcused_callouts=2
        ),
    }
    custom_values = {
        ("Active1", "shifts_finished_early"): 15.0,
        ("Active2", "shifts_finished_early"): 10.0,
        ("ActiveT2", "shifts_finished_early"): 5.0,
        ("Active1", "speed_percentage"): 0.5,
        ("Active2", "speed_percentage"): 3.0,
        ("ActiveT2", "speed_percentage"): 0.5,
        ("InactiveSpeeder", "speed_percentage"): 25.0,
    }
    metrics = get_default_ranking_metrics()

    without_inactive = evaluate_driver_rankings(
        [active_1, active_2, active_t2],
        metrics=metrics,
        attendance_by_driver=attendance,
        custom_values=custom_values,
    )
    with_inactive = evaluate_driver_rankings(
        [active_1, active_2, active_t2, inactive_outlier],
        metrics=metrics,
        attendance_by_driver=attendance,
        custom_values=custom_values,
    )

    assert "InactiveSpeeder" not in with_inactive
    assert with_inactive == without_inactive
    assert with_inactive["Active1"].final_shift_rank == 1
    assert with_inactive["Active2"].final_shift_rank == 2
    assert with_inactive["ActiveT2"].final_shift_rank == 3
    assert with_inactive["Active2"].normalized_metric_scores["speed_percentage"] == 0.0

    # An Inactive driver's stored value must NOT satisfy fleet_minmax's >=2 sample rule
    single_active_speed = evaluate_driver_rankings(
        [active_1, active_2, inactive_outlier],
        metrics=metrics,
        attendance_by_driver=attendance,
        custom_values={
            ("Active1", "speed_percentage"): 1.0,
            ("InactiveSpeeder", "speed_percentage"): 25.0,
        },
    )
    spd_contrib = next(
        c
        for c in single_active_speed["Active1"].metric_contributions
        if c.metric_key == "speed_percentage"
    )
    assert spd_contrib.status == "insufficient_samples"
    # Skipped metrics must not fabricate synthetic 50.0 entries in raw/normalized dicts
    assert "speed_percentage" not in single_active_speed["Active1"].raw_metric_values
    assert (
        "speed_percentage"
        not in single_active_speed["Active1"].normalized_metric_scores
    )
    assert (
        "shifts_finished_early" not in single_active_speed["Active1"].raw_metric_values
    )
    assert (
        "shifts_finished_early"
        not in single_active_speed["Active1"].normalized_metric_scores
    )

    # All-inactive roster returns empty snapshots cleanly
    assert evaluate_driver_rankings([inactive_outlier], metrics=metrics) == {}


def test_alias_driver_names_resolve_attendance_custom_stats_overrides_and_csv_export() -> (
    None
):
    """Roster drivers with DRIVER_NAME_ALIASES names match attendance, custom stats, overrides, and CSV exports."""
    alias_drv = _make_driver("Avry", shift_type="Morning")
    peer_drv = _make_driver("Bob", shift_type="Morning")
    metrics = get_default_ranking_metrics()

    snaps = evaluate_driver_rankings(
        [alias_drv, peer_drv],
        metrics=metrics,
        attendance_by_driver={
            "Avry": DriverAttendanceSummary(
                "Avry", total_scheduled_shifts=20, unexcused_callouts=4
            ),  # 80% -> Tier 2
            "Bob": DriverAttendanceSummary("Bob", total_scheduled_shifts=20),
        },
        custom_values={
            ("Avry", "shifts_finished_early"): 80.0,
            ("Bob", "shifts_finished_early"): 10.0,
            ("Avery", "speed_percentage"): 4.0,
            ("Bob", "speed_percentage"): 1.0,
        },
        overrides=[
            DriverRankOverride("Avry", manual_rank=1, override_reason="Alias pin")
        ],
    )

    avry = snaps["Avry"]
    assert avry.tier == 2
    assert avry.effective_scheduled_shifts == 20
    assert avry.attendance_reliability_pct == 80.0
    assert avry.raw_metric_values["shifts_finished_early"] == 80.0
    assert avry.raw_metric_values["speed_percentage"] == 4.0
    assert avry.is_manually_overridden is True
    assert avry.final_shift_rank == 1
    assert avry.override_reason == "Alias pin"

    # CSV export also resolves canonical alias custom values
    csv_out = export_ranking_stats_csv(
        [alias_drv],
        metrics,
        custom_values={("Avery", "shifts_finished_early"): 80.0},
    )
    assert "Avry,80," in csv_out


def test_legacy_9f24a9c_golden_characterization_oracle() -> None:
    """Task 1 golden oracle freezing legacy `9f24a9c` 50/30/20 defaults, imputation, zero-spread, tiers, pins, and active-only membership."""
    # 1. Default 50/30/20 metrics, available_days_per_wk=0.0 inactive, attendance_reliability_pct excluded
    default_metrics = get_default_ranking_metrics()
    assert [
        (
            m.metric_key,
            m.weight,
            m.direction,
            m.normalization_mode,
            m.is_builtin,
            m.is_active,
        )
        for m in default_metrics
    ] == [
        (
            "shifts_finished_early",
            50.0,
            DIRECTION_LOWER_IS_BETTER,
            NORM_MODE_PERCENT_0_100,
            False,
            True,
        ),
        (
            BUILTIN_METRIC_ON_TIME,
            30.0,
            DIRECTION_HIGHER_IS_BETTER,
            NORM_MODE_PERCENT_0_100,
            True,
            True,
        ),
        (
            "speed_percentage",
            20.0,
            DIRECTION_LOWER_IS_BETTER,
            NORM_MODE_FLEET_MINMAX,
            False,
            True,
        ),
        (
            BUILTIN_METRIC_AVAIL_DAYS,
            0.0,
            DIRECTION_HIGHER_IS_BETTER,
            NORM_MODE_FLEET_MINMAX,
            True,
            False,
        ),
        (
            BUILTIN_METRIC_ATTENDANCE_RELIABILITY,
            0.0,
            DIRECTION_HIGHER_IS_BETTER,
            NORM_MODE_PERCENT_0_100,
            True,
            False,
        ),
    ]

    # 2. Multi-driver golden fixture: active AM/PM + inactive outlier + Tier 1 / Grace / Tier 2 + median imputation + pin
    drivers = [
        _make_driver(
            "Alice", shift_type="Morning", min_wkly=3, max_wkly=5, hard_min_wkly=2
        ),
        _make_driver(
            "Bob", shift_type="Morning", min_wkly=3, max_wkly=5, hard_min_wkly=2
        ),
        _make_driver(
            "Cara", shift_type="Morning", min_wkly=3, max_wkly=5, hard_min_wkly=2
        ),
        _make_driver(
            "Dana", shift_type="Morning", min_wkly=3, max_wkly=5, hard_min_wkly=1
        ),
        _make_driver(
            "Evan", shift_type="Afternoon", min_wkly=3, max_wkly=5, hard_min_wkly=2
        ),
        DriverProfile(
            name="GhostInactive",
            shift_type="Morning",
            status="Inactive",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            available_weekdays=[0, 1, 2, 3, 4, 5, 6],
            hard_min_wkly=2,
        ),
    ]
    attendance = {
        "Alice": DriverAttendanceSummary(
            "Alice",
            total_scheduled_shifts=20,
            unexcused_callouts=0,
            unexcused_tardies=0,
        ),  # 100% rel, 100% on-time -> Tier 1
        "Bob": DriverAttendanceSummary(
            "Bob", total_scheduled_shifts=20, unexcused_callouts=1, unexcused_tardies=0
        ),  # 95% rel, 100% on-time -> Tier 1
        "Cara": DriverAttendanceSummary(
            "Cara", total_scheduled_shifts=4, unexcused_callouts=2, unexcused_tardies=0
        ),  # 50% rel, <5 eff shifts -> Tier 1 Grace
        "Dana": DriverAttendanceSummary(
            "Dana", total_scheduled_shifts=20, unexcused_callouts=3, unexcused_tardies=2
        ),  # (3 + 1)/20 = 20% penalty -> 80% rel -> Tier 2; worked=17, 2 tardies -> 88.24% on-time
        "Evan": DriverAttendanceSummary(
            "Evan", total_scheduled_shifts=10, unexcused_callouts=0, unexcused_tardies=1
        ),  # 95% rel, 90% on-time -> Tier 1
    }
    # Bob & Cara missing custom values -> imputed to active fleet medians (early median=10.0, speed median=2.0)
    custom_values = {
        ("Alice", "shifts_finished_early"): 10.0,
        ("Dana", "shifts_finished_early"): 0.0,
        ("Evan", "shifts_finished_early"): 20.0,
        ("Alice", "speed_percentage"): 2.0,
        ("Dana", "speed_percentage"): 0.0,
        ("Evan", "speed_percentage"): 4.0,
        ("GhostInactive", "shifts_finished_early"): 99.0,
        ("GhostInactive", "speed_percentage"): 99.0,
    }
    # Pin Tier 2 Dana to #1 on Morning: must pin final_shift_rank ONLY without altering tier or Tier 2 bounds
    overrides = [
        DriverRankOverride("Dana", manual_rank=1, override_reason="Golden pin check")
    ]

    snaps = evaluate_driver_rankings(
        drivers,
        metrics=default_metrics,
        attendance_by_driver=attendance,
        custom_values=custom_values,
        overrides=overrides,
    )

    assert set(snaps.keys()) == {"Alice", "Bob", "Cara", "Dana", "Evan"}
    assert "GhostInactive" not in snaps

    # Golden oracle: (tier, in_grace, eff_min, eff_max, rel_pct, on_time_pct, score, computed_rank, final_rank)
    golden_oracle: dict[
        str, tuple[int, bool, int, int, float, float, float, int, int]
    ] = {
        "Alice": (1, False, 3, 5, 100.0, 100.0, 85.0, 1, 2),
        "Bob": (1, False, 3, 5, 95.0, 100.0, 85.0, 2, 3),
        "Cara": (1, True, 3, 5, 50.0, 100.0, 85.0, 3, 4),
        "Dana": (2, False, 2, 3, 80.0, 88.24, 96.472, 4, 1),
        "Evan": (1, False, 3, 5, 95.0, 90.0, 67.0, 1, 1),
    }
    observed = {
        name: (
            s.tier,
            s.in_grace_period,
            s.eff_min_wkly,
            s.eff_max_wkly,
            s.attendance_reliability_pct,
            s.on_time_pct,
            s.composite_score,
            s.computed_shift_rank,
            s.final_shift_rank,
        )
        for name, s in snaps.items()
    }
    assert observed == golden_oracle

    # Verify median imputation provenance on Bob (missing both custom metrics)
    bob_contribs = {c.metric_key: c for c in snaps["Bob"].metric_contributions}
    assert bob_contribs["shifts_finished_early"].was_imputed is True
    assert bob_contribs["shifts_finished_early"].imputed_value == 10.0
    assert bob_contribs["shifts_finished_early"].status == "imputed"
    assert bob_contribs["speed_percentage"].was_imputed is True
    assert bob_contribs["speed_percentage"].imputed_value == 2.0
    assert bob_contribs["speed_percentage"].status == "imputed"
    assert (
        bob_contribs[BUILTIN_METRIC_ATTENDANCE_RELIABILITY].status
        == "excluded_tier_gate"
    )
    assert bob_contribs[BUILTIN_METRIC_AVAIL_DAYS].status == "disabled"

    # 3. Zero-spread fleet_minmax produces neutral 50.0 with status="zero_spread"
    zero_spread_snaps = evaluate_driver_rankings(
        drivers[:2],
        metrics=default_metrics,
        attendance_by_driver=attendance,
        custom_values={
            ("Alice", "shifts_finished_early"): 10.0,
            ("Bob", "shifts_finished_early"): 10.0,
            ("Alice", "speed_percentage"): 2.5,
            ("Bob", "speed_percentage"): 2.5,
        },
    )
    assert (
        zero_spread_snaps["Alice"].normalized_metric_scores["speed_percentage"] == 50.0
    )
    assert zero_spread_snaps["Bob"].normalized_metric_scores["speed_percentage"] == 50.0
    alice_zs = next(
        c
        for c in zero_spread_snaps["Alice"].metric_contributions
        if c.metric_key == "speed_percentage"
    )
    assert alice_zs.status == "zero_spread"


def test_ranking_policy_d014_defaults_and_to_performance_policy() -> None:
    """Verifies all 12 D-014 fields default accurately and convert cleanly to `PerformancePolicyConfig`."""
    policy = RankingPolicyConfig()
    assert policy.use_scorecard_ranking_inputs is False
    assert policy.driving_target_minutes == 390
    assert policy.min_performance_shifts == 5
    assert policy.morning_shift_start_time == time(6, 0)
    assert policy.afternoon_shift_start_time == time(14, 30)
    assert policy.shift_midpoint_cutoff_time == time(12, 0)
    assert policy.short_shift_display_minutes == 360
    assert policy.scorecard_drive_weight == Decimal(50)
    assert policy.scorecard_on_time_weight == Decimal(30)
    assert policy.scorecard_speed_weight == Decimal(20)
    assert policy.scorecard_target_weight == Decimal(0)
    assert policy.scorecard_incomplete_weight == Decimal(0)
    assert policy.to_performance_policy() == PerformancePolicyConfig()

    custom = RankingPolicyConfig(
        use_scorecard_ranking_inputs=True,
        driving_target_minutes=405,
        min_performance_shifts=7,
        morning_shift_start_time=time(5, 30),
        shift_midpoint_cutoff_time=time(11, 45),
        afternoon_shift_start_time=time(15, 0),
        short_shift_display_minutes=345,
        scorecard_drive_weight=Decimal("45.25"),
        scorecard_on_time_weight=cast(Any, 25.5),
        scorecard_speed_weight=Decimal("19.2500"),
        scorecard_target_weight=Decimal("5.5"),
        scorecard_incomplete_weight=Decimal("4.5"),
    )
    assert custom.scorecard_on_time_weight == Decimal("25.5")
    assert custom.to_performance_policy() == PerformancePolicyConfig(
        use_scorecard_ranking_inputs=True,
        driving_target_minutes=405,
        min_performance_shifts=7,
        morning_shift_start_time=time(5, 30),
        afternoon_shift_start_time=time(15, 0),
        shift_midpoint_cutoff_time=time(11, 45),
        short_shift_display_minutes=345,
        scorecard_drive_weight=Decimal("45.25"),
        scorecard_on_time_weight=Decimal("25.5"),
        scorecard_speed_weight=Decimal("19.2500"),
        scorecard_target_weight=Decimal("5.5"),
        scorecard_incomplete_weight=Decimal("4.5"),
    )


def test_ranking_policy_d014_validation_rejects_invalid_values() -> None:
    """Verifies strict validation of all 12 D-014 fields matching DB CheckConstraints and Numeric(7,4)."""
    # Clock ordering & naive-time enforcement
    with pytest.raises(ValueError, match="strict ordering"):
        RankingPolicyConfig(
            morning_shift_start_time=time(12, 0),
            shift_midpoint_cutoff_time=time(12, 0),
            afternoon_shift_start_time=time(14, 30),
        )
    with pytest.raises(ValueError, match="strict ordering"):
        RankingPolicyConfig(
            morning_shift_start_time=time(6, 0),
            shift_midpoint_cutoff_time=time(15, 0),
            afternoon_shift_start_time=time(14, 30),
        )
    with pytest.raises(ValueError, match="naive"):
        RankingPolicyConfig(morning_shift_start_time=time(6, 0, tzinfo=UTC))

    # Positive integer checks & strict bool rejection
    with pytest.raises(ValueError, match="driving_target_minutes"):
        RankingPolicyConfig(driving_target_minutes=0)
    with pytest.raises(ValueError, match="min_performance_shifts"):
        RankingPolicyConfig(min_performance_shifts=0)
    with pytest.raises(ValueError, match="short_shift_display_minutes"):
        RankingPolicyConfig(short_shift_display_minutes=-10)
    with pytest.raises(TypeError, match="bool"):
        RankingPolicyConfig(use_scorecard_ranking_inputs=cast(Any, 1))
    with pytest.raises(TypeError, match="int"):
        RankingPolicyConfig(driving_target_minutes=cast(Any, True))
    with pytest.raises(TypeError, match="int"):
        RankingPolicyConfig(min_performance_shifts=cast(Any, False))
    with pytest.raises(TypeError, match="int"):
        RankingPolicyConfig(short_shift_display_minutes=cast(Any, True))

    # Scorecard weight bounds, finiteness, scale, and bool rejection
    with pytest.raises(ValueError, match="scorecard_drive_weight"):
        RankingPolicyConfig(scorecard_drive_weight=Decimal("-0.0001"))
    with pytest.raises(ValueError, match="scorecard_on_time_weight"):
        RankingPolicyConfig(scorecard_on_time_weight=Decimal("NaN"))
    with pytest.raises(ValueError, match="scorecard_speed_weight"):
        RankingPolicyConfig(scorecard_speed_weight=Decimal("Infinity"))
    with pytest.raises(ValueError, match="scorecard_target_weight"):
        RankingPolicyConfig(scorecard_target_weight=cast(Any, float("nan")))
    with pytest.raises(ValueError, match="scorecard_incomplete_weight"):
        RankingPolicyConfig(scorecard_incomplete_weight=Decimal("1000.0000"))
    with pytest.raises(ValueError, match="scorecard_drive_weight"):
        RankingPolicyConfig(scorecard_drive_weight=Decimal("12.34567"))
    with pytest.raises(TypeError, match="scorecard_drive_weight"):
        RankingPolicyConfig(scorecard_drive_weight=cast(Any, True))
