"""Unit tests for the pure published-block window, coverage, and temporal badge contract."""

from __future__ import annotations

import ast
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pytest

from src.models import (
    CycleDateConfig,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
)
from src.schedule_block_windows import (
    BlockCoverageSummary,
    BlockOverlapPair,
    analyze_published_block_coverage,
    classify_block_role_badge,
    extract_cycle_dates_from_raw_stacked_blocks,
    find_overlapping_block_windows,
    format_primary_overlap_error,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_minimal_result(
    week1_start: date, cycle_length_days: int = 14
) -> ScheduleResult:
    """Builds a minimal valid `ScheduleResult` for coverage contract testing."""
    cd = CycleDateConfig(week1_start=week1_start, cycle_length_days=cycle_length_days)
    return ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.01,
        assignments=[],
        grid_lookup={},
        driver_lookup={},
        fleet=[],
        driver_profiles=[],
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        config=SolverConfig(),
    )


def _make_published_block(
    week1_start: date,
    *,
    is_primary: bool = False,
    cycle_length_days: int = 14,
) -> tuple[str, str, ScheduleResult, bool]:
    res = _make_minimal_result(week1_start, cycle_length_days=cycle_length_days)
    return (
        week1_start.isoformat(),
        f"Cycle: {res.cycle_dates.window_summary}",
        res,
        is_primary,
    )


class TestModulePurity:
    def test_zero_streamlit_or_sqlalchemy_imports(self) -> None:
        module_path = REPO_ROOT / "src" / "schedule_block_windows.py"
        tree = ast.parse(module_path.read_text(encoding="utf-8"))
        imported_roots: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported_roots.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_roots.add(node.module.split(".")[0])
        assert "streamlit" not in imported_roots
        assert "sqlalchemy" not in imported_roots


class TestFindOverlappingBlockWindows:
    def test_empty_existing_returns_empty(self) -> None:
        cand = CycleDateConfig(week1_start=date(2026, 12, 6))
        assert find_overlapping_block_windows(cand, []) == []

    def test_adjacent_non_overlapping_windows_return_empty(self) -> None:
        # Nov 22 – Dec 5, Dec 6 – Dec 19, Dec 20 – Jan 2
        prev_win = CycleDateConfig(week1_start=date(2026, 11, 22))
        cand = CycleDateConfig(week1_start=date(2026, 12, 6))
        next_win = CycleDateConfig(week1_start=date(2026, 12, 20))
        assert find_overlapping_block_windows(cand, [prev_win, next_win]) == []

    def test_single_day_boundary_touch_counts_as_overlap(self) -> None:
        # Nov 22 – Dec 5 vs Dec 5 – Dec 18 (Dec 5 shared)
        existing = [CycleDateConfig(week1_start=date(2026, 11, 22))]
        cand = CycleDateConfig(week1_start=date(2026, 12, 5))
        conflicts = find_overlapping_block_windows(cand, existing)
        assert conflicts == existing

    def test_partial_and_multiple_overlaps_sorted_chronologically(self) -> None:
        late = CycleDateConfig(week1_start=date(2026, 12, 18))
        early = CycleDateConfig(week1_start=date(2026, 11, 29))
        disjoint = CycleDateConfig(week1_start=date(2026, 10, 25))
        cand = CycleDateConfig(week1_start=date(2026, 12, 10))  # Dec 10 – Dec 23
        conflicts = find_overlapping_block_windows(cand, [late, disjoint, early])
        assert conflicts == [early, late]

    def test_allow_exact_start_skips_matching_window_only(self) -> None:
        same_start = CycleDateConfig(week1_start=date(2026, 12, 10))
        partial = CycleDateConfig(week1_start=date(2026, 12, 9))
        cand = CycleDateConfig(week1_start=date(2026, 12, 10))
        assert find_overlapping_block_windows(
            cand,
            [same_start, partial],
            allow_exact_start=date(2026, 12, 10),
        ) == [partial]
        assert (
            find_overlapping_block_windows(
                cand,
                [same_start],
                allow_exact_start=date(2026, 12, 10),
            )
            == []
        )


class TestExtractCycleDatesFromRawStackedBlocks:
    def test_extracts_all_valid_persisted_shapes_and_sorts(self) -> None:
        raw_blocks: list[dict[str, Any]] = [
            # Standard serialized dict shape
            {
                "block_id": "2026-12-10",
                "cycle_dates": {
                    "week1_start": "2026-12-10",
                    "cycle_length_days": 14,
                },
            },
            # ISO timestamp string in cycle_dates
            {
                "cycle_dates": {
                    "week1_start": "2026-11-22T00:00:00",
                    "cycle_length_days": "14",
                }
            },
            # In-memory CycleDateConfig object
            {"cycle_dates": CycleDateConfig(week1_start=date(2026, 12, 9))},
            # Top-level week1_start as date object
            {"week1_start": date(2026, 10, 25), "cycle_length_days": 14},
            # Top-level week1_start as datetime object
            {"week1_start": datetime(2026, 11, 8, 9, 30)},
            # Fallback to block_id ISO date
            {"block_id": "2027-01-03"},
            # Fallback to day_labels
            {
                "day_labels": [
                    [0, 1, "Sun 17th", "2027-01-17"],
                    [1, 1, "Mon 18th", "2027-01-18"],
                ]
            },
        ]
        extracted = extract_cycle_dates_from_raw_stacked_blocks(raw_blocks)
        assert [cd.week1_start for cd in extracted] == [
            date(2026, 10, 25),
            date(2026, 11, 8),
            date(2026, 11, 22),
            date(2026, 12, 9),
            date(2026, 12, 10),
            date(2027, 1, 3),
            date(2027, 1, 17),
        ]
        assert extracted[-1].cycle_length_days == 2
        assert all(cd.cycle_length_days == 14 for cd in extracted[:-1])

    def test_skips_malformed_entries_without_crashing(self) -> None:
        raw_blocks: list[Any] = [
            {},
            {"block_id": "not-a-date", "cycle_dates": {"week1_start": "bad"}},
            {"cycle_dates": None},
            {"day_labels": []},
            {"day_labels": [["bad"]]},
            "not-a-mapping",
            None,
            {
                "cycle_dates": {
                    "week1_start": "2026-12-06",
                    "cycle_length_days": "invalid",
                }
            },
        ]
        extracted = extract_cycle_dates_from_raw_stacked_blocks(raw_blocks)
        assert extracted == [
            CycleDateConfig(week1_start=date(2026, 12, 6), cycle_length_days=14)
        ]


class TestFormatPrimaryOverlapError:
    def test_includes_action_candidate_conflicts_and_guidance(self) -> None:
        cand = CycleDateConfig(week1_start=date(2026, 12, 9))
        conflict_a = CycleDateConfig(week1_start=date(2026, 12, 10))
        conflict_b = CycleDateConfig(week1_start=date(2026, 12, 20))
        msg = format_primary_overlap_error(
            cand,
            [conflict_b, conflict_a],
            action_label="publish draft as Primary Active",
        )
        assert "publish draft as Primary Active" in msg
        assert cand.window_summary in msg
        assert conflict_a.window_summary in msg
        assert conflict_b.window_summary in msg
        assert "unpublish" in msg.lower() or "remove" in msg.lower()

    def test_empty_conflicts_still_returns_clear_message(self) -> None:
        cand = CycleDateConfig(week1_start=date(2026, 12, 9))
        msg = format_primary_overlap_error(
            cand,
            [],
            action_label="activate schedule as Primary",
        )
        assert "activate schedule as Primary" in msg
        assert cand.window_summary in msg


class TestAnalyzePublishedBlockCoverage:
    def test_overlap_and_gap_example_exact_contract(self) -> None:
        # Nov 22–Dec 5, Dec 9–22, Dec 10–23
        blocks = [
            _make_published_block(date(2026, 12, 10), is_primary=False),
            _make_published_block(date(2026, 11, 22), is_primary=True),
            _make_published_block(date(2026, 12, 9), is_primary=False),
        ]
        summary = analyze_published_block_coverage(blocks)
        assert isinstance(summary, BlockCoverageSummary)
        assert summary.block_count == 3
        assert summary.distinct_days == 29
        assert summary.overlap_days == 13
        assert summary.gap_days == 3
        assert summary.gap_ranges == ((date(2026, 12, 6), date(2026, 12, 8)),)
        assert summary.is_contiguous is False
        assert summary.coverage_label == "29 Distinct Days"
        assert summary.short_status_suffix == " · 13 Overlap, 3 Gap Days"
        assert len(summary.overlapping_pairs) == 1
        pair = summary.overlapping_pairs[0]
        assert isinstance(pair, BlockOverlapPair)
        assert pair.first_summary == "Dec 09, 2026 – Dec 22, 2026"
        assert pair.second_summary == "Dec 10, 2026 – Dec 23, 2026"
        assert pair.overlap_start == date(2026, 12, 10)
        assert pair.overlap_end == date(2026, 12, 22)
        assert pair.overlap_days == 13
        assert summary.warning_message is not None
        assert "Dec 09, 2026 – Dec 22, 2026" in summary.warning_message
        assert "Dec 10, 2026 – Dec 23, 2026" in summary.warning_message
        assert "Dec 06, 2026" in summary.warning_message
        assert summary.driver_notice is not None
        notice_low = summary.driver_notice.lower()
        assert "overlap" in notice_low
        # Role-safe: must not leak manager-only internals
        for forbidden in ("draft", "sandbox", "unpublish", "manager", "pin", "ranking"):
            assert forbidden not in notice_low

    def test_contiguous_three_blocks_six_weeks(self) -> None:
        blocks = [
            _make_published_block(date(2026, 11, 22), is_primary=True),
            _make_published_block(date(2026, 12, 6), is_primary=False),
            _make_published_block(date(2026, 12, 20), is_primary=False),
        ]
        summary = analyze_published_block_coverage(blocks)
        assert summary.block_count == 3
        assert summary.distinct_days == 42
        assert summary.overlap_days == 0
        assert summary.overlapping_pairs == ()
        assert summary.gap_days == 0
        assert summary.gap_ranges == ()
        assert summary.is_contiguous is True
        assert summary.coverage_label == "6 Weeks"
        assert summary.short_status_suffix == ""
        assert summary.warning_message is None
        assert summary.driver_notice is None

    def test_single_block_and_zero_blocks(self) -> None:
        empty = analyze_published_block_coverage([])
        assert empty.block_count == 0
        assert empty.distinct_days == 0
        assert empty.overlap_days == 0
        assert empty.gap_days == 0
        assert empty.is_contiguous is True
        assert empty.coverage_label == "0 Weeks"
        assert empty.short_status_suffix == ""
        assert empty.warning_message is None
        assert empty.driver_notice is None

        single = analyze_published_block_coverage(
            [_make_published_block(date(2026, 11, 22), is_primary=True)]
        )
        assert single.block_count == 1
        assert single.distinct_days == 14
        assert single.overlap_days == 0
        assert single.gap_days == 0
        assert single.is_contiguous is True
        assert single.coverage_label == "2 Weeks"
        assert single.short_status_suffix == ""
        assert single.warning_message is None
        assert single.driver_notice is None

    def test_gaps_only_sets_warning_but_no_driver_notice(self) -> None:
        blocks = [
            _make_published_block(date(2026, 11, 22), is_primary=True),  # Nov 22–Dec 5
            _make_published_block(date(2026, 12, 9), is_primary=False),  # Dec 9–Dec 22
        ]
        summary = analyze_published_block_coverage(blocks)
        assert summary.block_count == 2
        assert summary.distinct_days == 28
        assert summary.overlap_days == 0
        assert summary.overlapping_pairs == ()
        assert summary.gap_days == 3
        assert summary.gap_ranges == ((date(2026, 12, 6), date(2026, 12, 8)),)
        assert summary.is_contiguous is False
        assert summary.coverage_label == "28 Distinct Days"
        assert summary.short_status_suffix == " · 3 Gap Days"
        assert summary.warning_message is not None
        assert "gap" in summary.warning_message.lower()
        assert summary.driver_notice is None

    def test_overlap_only_no_gaps_and_singular_day_grammar(self) -> None:
        # 1-day overlap: Nov 22–Dec 5 and Dec 5–Dec 18
        blocks = [
            _make_published_block(date(2026, 11, 22), is_primary=True),
            _make_published_block(date(2026, 12, 5), is_primary=False),
        ]
        summary = analyze_published_block_coverage(blocks)
        assert summary.distinct_days == 27
        assert summary.overlap_days == 1
        assert summary.gap_days == 0
        assert summary.is_contiguous is False
        assert summary.coverage_label == "27 Distinct Days"
        assert summary.short_status_suffix == " · 1 Overlap Day"
        assert summary.warning_message is not None
        assert summary.driver_notice is not None

        # 1-day gap: Nov 22–Dec 5 and Dec 7–Dec 20
        gap1 = analyze_published_block_coverage(
            [
                _make_published_block(date(2026, 11, 22), is_primary=True),
                _make_published_block(date(2026, 12, 7), is_primary=False),
            ]
        )
        assert gap1.gap_days == 1
        assert gap1.gap_ranges == ((date(2026, 12, 6), date(2026, 12, 6)),)
        assert gap1.short_status_suffix == " · 1 Gap Day"
        assert gap1.driver_notice is None

    def test_three_way_overlap_counts_distinct_overlapping_calendar_days(self) -> None:
        blocks = [
            _make_published_block(date(2026, 12, 1), is_primary=True),
            _make_published_block(date(2026, 12, 2), is_primary=False),
            _make_published_block(date(2026, 12, 3), is_primary=False),
        ]
        summary = analyze_published_block_coverage(blocks)
        # Span is Dec 1..Dec 16 (16 distinct days).
        # Dec 2..Dec 15 are covered by >=2 blocks (14 distinct overlap days).
        assert summary.distinct_days == 16
        assert summary.overlap_days == 14
        assert summary.gap_days == 0
        assert len(summary.overlapping_pairs) == 3


class TestClassifyBlockRoleBadge:
    @pytest.mark.parametrize(
        ("week1_start", "is_primary", "today", "expected"),
        [
            # Dec 25, 2026 scenario: past stacked blocks must NOT say "Stacked Upcoming Cycle"
            (
                date(2026, 11, 22),
                False,
                date(2026, 12, 25),
                "Stacked Past Cycle",
            ),
            (
                date(2026, 12, 10),
                False,
                date(2026, 12, 25),
                "Stacked Past Cycle",
            ),
            # Active stacked (start <= today <= end), including exact boundaries
            (
                date(2026, 12, 25),
                False,
                date(2026, 12, 25),
                "Stacked Active Cycle",
            ),
            (
                date(2026, 12, 12),
                False,
                date(2026, 12, 25),
                "Stacked Active Cycle",
            ),
            # Upcoming stacked (start > today)
            (
                date(2026, 12, 26),
                False,
                date(2026, 12, 25),
                "Stacked Upcoming Cycle",
            ),
            # Primary Past, Active, Upcoming
            (
                date(2026, 11, 22),
                True,
                date(2026, 12, 25),
                "Primary Past Cycle",
            ),
            (
                date(2026, 12, 20),
                True,
                date(2026, 12, 25),
                "Primary Active Cycle",
            ),
            (
                date(2026, 12, 26),
                True,
                date(2026, 12, 25),
                "Primary Upcoming Cycle",
            ),
        ],
    )
    def test_primary_and_stacked_temporal_badges(
        self,
        week1_start: date,
        is_primary: bool,
        today: date,
        expected: str,
    ) -> None:
        cd = CycleDateConfig(week1_start=week1_start, cycle_length_days=14)
        badge = classify_block_role_badge(cd, is_primary=is_primary, today=today)
        assert badge == expected

    def test_defaults_today_to_get_hub_today(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import src.schedule_block_windows as sbw

        monkeypatch.setattr(sbw, "get_hub_today", lambda: date(2026, 12, 25))
        past_cd = CycleDateConfig(week1_start=date(2026, 12, 10))
        upcoming_cd = CycleDateConfig(week1_start=date(2026, 12, 27))
        assert (
            classify_block_role_badge(past_cd, is_primary=False) == "Stacked Past Cycle"
        )
        assert (
            classify_block_role_badge(upcoming_cd, is_primary=True)
            == "Primary Upcoming Cycle"
        )
