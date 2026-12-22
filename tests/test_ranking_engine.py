"""Unit tests for pure Python `src/ranking_engine.py` (A2, A3, D-013)."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from src.models import DriverProfile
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
    get_default_builtin_metrics,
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
