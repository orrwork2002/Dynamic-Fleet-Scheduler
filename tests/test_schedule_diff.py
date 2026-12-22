"""Unit and role-enforcement tests for pure schedule diffing (Task 17) and Draft comparison UI."""

from __future__ import annotations

import ast
from datetime import date
from pathlib import Path
from typing import Any, Self

import pytest
import streamlit as st

from src.auth import (
    SESSION_DRIVER_NAME_KEY,
    SESSION_DRIVER_PIN_VERSION_KEY,
    SESSION_MANAGER_EMAIL_KEY,
    SESSION_PASSCODE_VERIFIED_KEY,
    SESSION_PASSCODE_VERSION_KEY,
)
from src.models import (
    OPEN_SHIFT_LABEL,
    SEAT_2_SUFFIX,
    CycleDateConfig,
    DriverProfile,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
)
from src.schedule_diff import (
    ScheduleDiffReport,
    classify_slot_change,
    compute_driver_schedule_comparison,
    compute_schedule_diff,
)
from src.ui.draft_sandbox_tab import (
    _build_diff_table_dataframe,
    _build_driver_comparison_dataframe,
    _build_driver_delta_dataframe,
    _render_draft_comparison_section,
    _render_driver_comparison_cards_html,
)


def _make_driver(
    name: str, shift_type: str = "Morning", two_person_qualified: bool = True
) -> DriverProfile:
    return DriverProfile(
        name=name,
        shift_type=shift_type,
        status="Active",
        avail_days_per_wk=7,
        min_wkly=3,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
        preferred_vehicles=["101"],
        available_weekdays=[0, 1, 2, 3, 4, 5, 6],
        unavailable_days=[],
        two_person_qualified=two_person_qualified,
    )


def _build_pair_of_schedules() -> tuple[ScheduleResult, ScheduleResult]:
    """Builds a `(reference_result, draft_result)` pair exercising every diff category and Seat 2."""
    cd = CycleDateConfig(week1_start=date(2026, 6, 7), cycle_length_days=2)
    drivers = [
        _make_driver("Alice", "Morning"),
        _make_driver("Bob", "Morning"),
        _make_driver("Cara", "Afternoon"),
        _make_driver("Dan", "Afternoon"),
    ]
    ref_fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1),
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=2),
    ]
    draft_fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1),
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=2),
    ]

    ref_grid: dict[tuple[int, str, str], str] = {
        # Day 0
        (0, "101", "Morning"): "Alice",  # unchanged
        (0, "101", "Afternoon"): "Cara",  # reassigned -> Dan
        (0, "102", "Morning"): "Bob",  # removed -> OPEN
        (
            0,
            "102",
            f"Morning{SEAT_2_SUFFIX}",
        ): OPEN_SHIFT_LABEL,  # added -> Alice (Seat 2)
        (0, "102", "Afternoon"): "Dan",  # grounded -> GROUNDED
        (
            0,
            "102",
            f"Afternoon{SEAT_2_SUFFIX}",
        ): "Cara",  # called_out -> CALLED OUT: Cara
        # Day 1
        (1, "101", "Morning"): "GROUNDED",  # opened -> OPEN
        (1, "101", "Afternoon"): OPEN_SHIFT_LABEL,  # unchanged (OPEN)
        (1, "102", "Morning"): "Alice",  # unchanged
        (1, "102", f"Morning{SEAT_2_SUFFIX}"): "Bob",  # reassigned -> Dan (Seat 2)
        (1, "102", "Afternoon"): OPEN_SHIFT_LABEL,  # unchanged
        (1, "102", f"Afternoon{SEAT_2_SUFFIX}"): OPEN_SHIFT_LABEL,  # unchanged
    }
    ref_driver_lookup: dict[tuple[str, int], tuple[str, str]] = {
        ("Alice", 0): ("Morning", "101"),
        ("Cara", 0): ("Afternoon", "101"),
        ("Bob", 0): ("Morning", "102"),
        ("Dan", 0): ("Afternoon", "102"),
        ("Alice", 1): ("Morning", "102"),
        ("Bob", 1): (f"Morning{SEAT_2_SUFFIX}", "102"),
    }

    draft_grid: dict[tuple[int, str, str], str] = {
        # Day 0
        (0, "101", "Morning"): "Alice",  # unchanged
        (0, "101", "Afternoon"): "Dan",  # reassigned
        (0, "102", "Morning"): OPEN_SHIFT_LABEL,  # removed
        (0, "102", f"Morning{SEAT_2_SUFFIX}"): "Alice",  # added (Seat 2)
        (0, "102", "Afternoon"): "GROUNDED",  # grounded
        (
            0,
            "102",
            f"Afternoon{SEAT_2_SUFFIX}",
        ): "CALLED OUT: Cara",  # called_out (Seat 2)
        # Day 1
        (1, "101", "Morning"): OPEN_SHIFT_LABEL,  # opened
        (1, "101", "Afternoon"): OPEN_SHIFT_LABEL,  # unchanged
        (1, "102", "Morning"): "Alice",  # unchanged
        (1, "102", f"Morning{SEAT_2_SUFFIX}"): "Dan",  # reassigned (Seat 2)
        (1, "102", "Afternoon"): OPEN_SHIFT_LABEL,  # unchanged
        (1, "102", f"Afternoon{SEAT_2_SUFFIX}"): OPEN_SHIFT_LABEL,  # unchanged
    }
    draft_driver_lookup: dict[tuple[str, int], tuple[str, str]] = {
        ("Alice", 0): ("Morning", "101"),
        ("Dan", 0): ("Afternoon", "101"),
        ("Cara", 0): ("CALLED OUT (Afternoon)", "102"),  # excluded from worked count
        ("Alice", 1): ("Morning", "102"),
        ("Dan", 1): (f"Morning{SEAT_2_SUFFIX}", "102"),
    }

    ref_res = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.1,
        fleet=ref_fleet,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        driver_profiles=drivers,
        assignments=[],
        grid_lookup=ref_grid,
        driver_lookup=ref_driver_lookup,
        config=SolverConfig(),
    )
    draft_res = ScheduleResult(
        status="DRAFT — OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.1,
        fleet=draft_fleet,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        driver_profiles=drivers,
        assignments=[],
        grid_lookup=draft_grid,
        driver_lookup=draft_driver_lookup,
        config=SolverConfig(),
    )
    return ref_res, draft_res


# ---------------------------------------------------------------------------
# Pure module & diff algorithm tests
# ---------------------------------------------------------------------------


def test_schedule_diff_module_has_zero_streamlit_imports() -> None:
    module_path = Path(__file__).resolve().parents[1] / "src" / "schedule_diff.py"
    tree = ast.parse(module_path.read_text(encoding="utf-8"))
    imported_modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_modules.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_modules.add(node.module.split(".")[0])
    assert "streamlit" not in imported_modules


@pytest.mark.parametrize(
    ("ref_val", "draft_val", "expected"),
    [
        ("Alice", "Alice", "unchanged"),
        (OPEN_SHIFT_LABEL, "UNASSIGNED", "unchanged"),
        ("GROUNDED", "GROUNDED", "unchanged"),
        ("Alice", "Bob", "reassigned"),
        (OPEN_SHIFT_LABEL, "Alice", "added"),
        ("GROUNDED", "Alice", "added"),
        ("CALLED OUT: Bob", "Alice", "added"),
        ("Alice", OPEN_SHIFT_LABEL, "removed"),
        ("Alice", "GROUNDED", "grounded"),
        (OPEN_SHIFT_LABEL, "GROUNDED", "grounded"),
        ("Alice", "CALLED OUT: Alice", "called_out"),
        ("GROUNDED", OPEN_SHIFT_LABEL, "opened"),
        ("CALLED OUT: Bob", OPEN_SHIFT_LABEL, "opened"),
    ],
)
def test_classify_slot_change_variants(
    ref_val: str, draft_val: str, expected: str
) -> None:
    assert classify_slot_change(ref_val, draft_val) == expected


def test_compute_schedule_diff_cells_seat2_and_driver_deltas() -> None:
    ref_res, draft_res = _build_pair_of_schedules()
    report = compute_schedule_diff(draft_res, ref_res)

    assert report.same_cycle_dates is True
    assert report.summary.total_slots == 12
    assert report.summary.unchanged_count == 5
    assert report.summary.changed_count == 7
    assert report.summary.reassigned_count == 2
    assert report.summary.added_count == 1
    assert report.summary.removed_count == 1
    assert report.summary.grounded_count == 1
    assert report.summary.called_out_count == 1
    assert report.summary.opened_count == 1

    # Verify Seat 2 diffs were captured explicitly
    by_key = {(sd.day_idx, sd.vehicle_id, sd.shift_key): sd for sd in report.slot_diffs}
    assert by_key[(0, "102", f"Morning{SEAT_2_SUFFIX}")].kind == "added"
    assert by_key[(0, "102", f"Afternoon{SEAT_2_SUFFIX}")].kind == "called_out"
    assert by_key[(1, "102", f"Morning{SEAT_2_SUFFIX}")].kind == "reassigned"
    assert by_key[(1, "102", f"Morning{SEAT_2_SUFFIX}")].reference_value == "Bob"
    assert by_key[(1, "102", f"Morning{SEAT_2_SUFFIX}")].draft_value == "Dan"

    # Verify per-driver shift-count deltas (called-out Cara shift is NOT counted as worked)
    delta_by_driver = {d.driver_name: d for d in report.driver_deltas}
    assert delta_by_driver["Alice"].reference_shifts == 2
    assert delta_by_driver["Alice"].draft_shifts == 2
    assert delta_by_driver["Alice"].delta == 0

    assert delta_by_driver["Bob"].reference_shifts == 2
    assert delta_by_driver["Bob"].draft_shifts == 0
    assert delta_by_driver["Bob"].delta == -2

    assert delta_by_driver["Cara"].reference_shifts == 1
    assert delta_by_driver["Cara"].draft_shifts == 0
    assert delta_by_driver["Cara"].delta == -1

    assert delta_by_driver["Dan"].reference_shifts == 1
    assert delta_by_driver["Dan"].draft_shifts == 2
    assert delta_by_driver["Dan"].delta == +1

    # Verify UI table helpers
    changed_df = _build_diff_table_dataframe(report, changed_only=True)
    all_df = _build_diff_table_dataframe(report, changed_only=False)
    assert len(changed_df) == 7
    assert len(all_df) == 12

    delta_df = _build_driver_delta_dataframe(report)
    assert delta_df["Driver"].iloc[0] == "Bob"  # largest |delta| = 2 first
    assert delta_df["Delta"].iloc[0] == "-2"


# ---------------------------------------------------------------------------
# Manager-only access control for Draft comparison UI
# ---------------------------------------------------------------------------


class _DummyCtx:
    """Minimal context manager mimicking `st.columns` / `st.container` in unit tests."""

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def metric(self, *args: Any, **kwargs: Any) -> None:
        return None


def test_draft_comparison_view_denies_unauthenticated_and_driver_roles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "mgr@example.com")
    monkeypatch.setenv("MANAGER_PIN", "654321")

    fake_state: dict[str, Any] = {}
    monkeypatch.setattr(st, "session_state", fake_state)
    errors: list[str] = []
    monkeypatch.setattr(st, "error", lambda msg: errors.append(str(msg)))

    ref_res, draft_res = _build_pair_of_schedules()
    refs = [("Primary Active", ref_res)]

    # 1. Unauthenticated -> denied
    assert _render_draft_comparison_section(draft_res, refs) is None
    assert len(errors) == 1
    assert "Manager" in errors[0]

    # 2. Driver (passcode + PIN verified) -> denied even if is_manager=True is passed
    fake_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    fake_state[SESSION_PASSCODE_VERSION_KEY] = 1
    fake_state[SESSION_DRIVER_NAME_KEY] = "Alice"
    fake_state[SESSION_DRIVER_PIN_VERSION_KEY] = 1

    errors.clear()
    assert _render_draft_comparison_section(draft_res, refs, is_manager=True) is None
    assert len(errors) == 1
    assert "Manager" in errors[0]


def test_draft_comparison_view_allows_authenticated_manager(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "mgr@example.com")
    monkeypatch.setenv("MANAGER_PIN", "654321")

    fake_state: dict[str, Any] = {SESSION_MANAGER_EMAIL_KEY: "mgr@example.com"}
    monkeypatch.setattr(st, "session_state", fake_state)

    errors: list[str] = []
    rendered_dfs: list[Any] = []
    monkeypatch.setattr(st, "error", lambda msg: errors.append(str(msg)))
    monkeypatch.setattr(st, "markdown", lambda *args, **kwargs: None)
    monkeypatch.setattr(st, "caption", lambda *args, **kwargs: None)
    monkeypatch.setattr(st, "write", lambda *args, **kwargs: None)
    monkeypatch.setattr(st, "success", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        st,
        "columns",
        lambda spec: [
            _DummyCtx() for _ in range(spec if isinstance(spec, int) else len(spec))
        ],
    )
    monkeypatch.setattr(st, "selectbox", lambda label, options, **kwargs: options[0])
    monkeypatch.setattr(st, "checkbox", lambda label, value=False, **kwargs: value)
    monkeypatch.setattr(
        st, "dataframe", lambda data, **kwargs: rendered_dfs.append(data)
    )

    ref_res, draft_res = _build_pair_of_schedules()
    report = _render_draft_comparison_section(draft_res, [("Primary Active", ref_res)])

    assert errors == []
    assert isinstance(report, ScheduleDiffReport)
    assert report.summary.changed_count == 7
    assert len(rendered_dfs) == 2


# ---------------------------------------------------------------------------
# Task 4: Per-Driver Visual Comparison (Previous / Published vs. Draft)
# ---------------------------------------------------------------------------


def test_compute_driver_schedule_comparison_covers_all_day_change_kinds() -> None:
    """Verifies `compute_driver_schedule_comparison` classifies unchanged, added, removed, changed van/shift, and called_out."""
    ref_res, draft_res = _build_pair_of_schedules()

    # Alice: Day 0 unchanged (Morning 101), Day 1 unchanged (Morning 102)
    alice_cmp = compute_driver_schedule_comparison("Alice", draft_res, ref_res)
    assert alice_cmp.driver_name == "Alice"
    assert alice_cmp.reference_shifts == 2
    assert alice_cmp.draft_shifts == 2
    assert alice_cmp.delta == 0
    assert alice_cmp.changed_days_count == 0
    assert [d.kind for d in alice_cmp.days] == ["unchanged", "unchanged"]

    # Bob: Day 0 removed (Morning 102 -> OFF), Day 1 removed (Morning Seat 2 -> OFF)
    bob_cmp = compute_driver_schedule_comparison("Bob", draft_res, ref_res)
    assert bob_cmp.reference_shifts == 2
    assert bob_cmp.draft_shifts == 0
    assert bob_cmp.delta == -2
    assert bob_cmp.changed_days_count == 2
    assert [d.kind for d in bob_cmp.days] == ["removed", "removed"]

    # Cara: Day 0 called_out (Afternoon 101 -> CALLED OUT (Afternoon) 102), Day 1 unchanged (OFF)
    cara_cmp = compute_driver_schedule_comparison("Cara", draft_res, ref_res)
    assert cara_cmp.reference_shifts == 1
    assert cara_cmp.draft_shifts == 0
    assert cara_cmp.delta == -1
    assert cara_cmp.changed_days_count == 1
    assert [d.kind for d in cara_cmp.days] == ["called_out", "unchanged"]

    # Dan: Day 0 changed_vehicle_or_shift (Afternoon 102 -> Afternoon 101), Day 1 added (OFF -> Morning Seat 2 102)
    dan_cmp = compute_driver_schedule_comparison("Dan", draft_res, ref_res)
    assert dan_cmp.reference_shifts == 1
    assert dan_cmp.draft_shifts == 2
    assert dan_cmp.delta == +1
    assert dan_cmp.changed_days_count == 2
    assert [d.kind for d in dan_cmp.days] == ["changed_vehicle_or_shift", "added"]

    # Verify table & HTML card helpers
    dan_df = _build_driver_comparison_dataframe(dan_cmp)
    assert len(dan_df) == 2
    assert list(dan_df["Change"]) == ["Changed Van / Shift", "Added"]

    cards_html = _render_driver_comparison_cards_html(
        dan_cmp,
        reference_label="Primary <Active>",
        draft_label="Draft",
    )
    assert "Week 1" in cards_html
    assert "Dan" in cards_html
    assert "Primary &lt;Active&gt;" in cards_html
    assert "Primary <Active>" not in cards_html


def test_draft_comparison_per_driver_ui_renders_cards_and_table_for_manager_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "mgr@example.com")
    monkeypatch.setenv("MANAGER_PIN", "654321")

    fake_state: dict[str, Any] = {SESSION_MANAGER_EMAIL_KEY: "mgr@example.com"}
    monkeypatch.setattr(st, "session_state", fake_state)

    rendered_dfs: list[Any] = []
    rendered_markdown: list[str] = []
    monkeypatch.setattr(st, "error", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        st,
        "markdown",
        lambda msg, **kwargs: rendered_markdown.append(str(msg)),
    )
    monkeypatch.setattr(st, "caption", lambda *args, **kwargs: None)
    monkeypatch.setattr(st, "write", lambda *args, **kwargs: None)
    monkeypatch.setattr(st, "success", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        st,
        "columns",
        lambda spec: [
            _DummyCtx() for _ in range(spec if isinstance(spec, int) else len(spec))
        ],
    )
    monkeypatch.setattr(
        st,
        "selectbox",
        lambda _label, options, **kwargs: (
            "Dan"
            if kwargs.get("key") == "draft_diff_driver_compare_select"
            else options[0]
        ),
    )
    monkeypatch.setattr(st, "checkbox", lambda label, value=False, **kwargs: value)
    monkeypatch.setattr(
        st, "dataframe", lambda data, **kwargs: rendered_dfs.append(data)
    )

    ref_res, draft_res = _build_pair_of_schedules()
    report = _render_draft_comparison_section(draft_res, [("Primary Active", ref_res)])

    assert isinstance(report, ScheduleDiffReport)
    # 2 standard comparison tables + 1 selected-driver 14-day comparison table
    assert len(rendered_dfs) == 3
    assert any("Week 1" in md and "Dan" in md for md in rendered_markdown)


def test_compute_driver_schedule_comparison_called_out_to_off_is_unchanged() -> None:
    """A driver who called out in Reference and is OFF in Draft is not mislabeled as Changed Van/Shift."""
    ref_res, draft_res = _build_pair_of_schedules()
    ref_res.driver_lookup[("Cara", 0)] = ("CALLED OUT (Afternoon)", "101")
    draft_res.driver_lookup.pop(("Cara", 0), None)

    cara_cmp = compute_driver_schedule_comparison("Cara", draft_res, ref_res)
    assert cara_cmp.reference_shifts == 0
    assert cara_cmp.draft_shifts == 0
    assert cara_cmp.delta == 0
    assert cara_cmp.days[0].kind == "unchanged"
    assert cara_cmp.days[0].reference_shift == "CALLED OUT (Afternoon)"
    assert cara_cmp.days[0].draft_shift == "OFF"
    cara_df = _build_driver_comparison_dataframe(cara_cmp)
    assert cara_df["Change"].iloc[0] == "Unchanged"


# ---------------------------------------------------------------------------
# Task 18: High-Contrast Worked vs. OFF Cards, Strikethrough & Legend
# ---------------------------------------------------------------------------


def test_driver_comparison_cards_distinguish_worked_off_removed_and_legend() -> None:
    """Task 18: Cards distinguish solid-blue Worked (Same) from dashed slate OFF, strike through Removed, and render a 6-item legend."""
    ref_res, draft_res = _build_pair_of_schedules()

    alice_html = _render_driver_comparison_cards_html(
        compute_driver_schedule_comparison("Alice", draft_res, ref_res),
        reference_label="Primary Active",
        draft_label="Draft",
    )
    # Compact visual legend includes all 6 statuses
    for legend_label in (
        "Worked (Same)",
        "OFF",
        "Added",
        "Removed",
        "Changed",
        "Called Out",
    ):
        assert legend_label in alice_html
    # Worked (Same) uses solid blue styling
    assert "border:1px solid #3b82f6" in alice_html
    assert "rgba(59, 130, 246" in alice_html

    # Bob: Removed shifts apply strikethrough styling on Prev shift text
    bob_html = _render_driver_comparison_cards_html(
        compute_driver_schedule_comparison("Bob", draft_res, ref_res),
        reference_label="Primary Active",
        draft_label="Draft",
    )
    assert "border:1px solid #f43f5e" in bob_html
    assert "line-through" in bob_html
    assert "Morning • Van 102" in bob_html

    # Cara: Day 0 Called Out (#ef4444), Day 1 OFF (dashed muted slate)
    cara_html = _render_driver_comparison_cards_html(
        compute_driver_schedule_comparison("Cara", draft_res, ref_res),
        reference_label="Primary Active",
        draft_label="Draft",
    )
    assert "border:1px solid #ef4444" in cara_html
    assert "1px dashed" in cara_html
    assert "#94a3b8" in cara_html

    # Dan: Changed (#f59e0b) and Added (#10b981)
    dan_html = _render_driver_comparison_cards_html(
        compute_driver_schedule_comparison("Dan", draft_res, ref_res),
        reference_label="Primary Active",
        draft_label="Draft",
    )
    assert "border:1px solid #f59e0b" in dan_html
    assert "border:1px solid #10b981" in dan_html


def test_driver_comparison_table_row_styles_distinguish_worked_off_and_removed() -> (
    None
):
    """Task 18: Table row styler distinguishes Worked (Same) blue vs OFF dashed slate and strikes through Removed."""
    from src.ui.draft_sandbox_tab import _style_driver_comparison_row

    ref_res, draft_res = _build_pair_of_schedules()

    # Alice: both days unchanged & worked -> solid blue
    alice_df = _build_driver_comparison_dataframe(
        compute_driver_schedule_comparison("Alice", draft_res, ref_res)
    )
    assert alice_df["Change"].iloc[0] == "Unchanged"
    alice_styles = _style_driver_comparison_row(alice_df.iloc[0])
    assert any("rgba(59, 130, 246" in s for s in alice_styles)
    assert any("#3b82f6" in s for s in alice_styles)
    assert not any("dashed" in s for s in alice_styles)

    # Cara Day 1: unchanged & OFF -> dashed muted slate (NOT blue)
    cara_df = _build_driver_comparison_dataframe(
        compute_driver_schedule_comparison("Cara", draft_res, ref_res)
    )
    assert cara_df["Change"].iloc[1] == "Unchanged"
    off_styles = _style_driver_comparison_row(cara_df.iloc[1])
    assert any("dashed" in s for s in off_styles)
    assert any("#94a3b8" in s for s in off_styles)
    assert not any("rgba(59, 130, 246" in s for s in off_styles)

    # Cara Day 0: Called Out -> red
    co_styles = _style_driver_comparison_row(cara_df.iloc[0])
    assert any("rgba(239, 68, 68" in s for s in co_styles)

    # Bob Day 0: Removed -> rose red + strikethrough on Previous / Published column
    bob_df = _build_driver_comparison_dataframe(
        compute_driver_schedule_comparison("Bob", draft_res, ref_res)
    )
    prev_col_idx = list(bob_df.columns).index("Previous / Published")
    removed_styles = _style_driver_comparison_row(bob_df.iloc[0])
    assert any("rgba(244, 63, 94" in s for s in removed_styles)
    assert "line-through" in removed_styles[prev_col_idx]

    # Dan Day 0: Changed Van / Shift -> amber; Day 1: Added -> green
    dan_df = _build_driver_comparison_dataframe(
        compute_driver_schedule_comparison("Dan", draft_res, ref_res)
    )
    chg_styles = _style_driver_comparison_row(dan_df.iloc[0])
    add_styles = _style_driver_comparison_row(dan_df.iloc[1])
    assert any("rgba(245, 158, 11" in s for s in chg_styles)
    assert any("rgba(16, 185, 129" in s for s in add_styles)

    # Backwards-compat: CALLED OUT -> OFF ("Unchanged") styles as OFF dashed slate, not Worked
    ref_res.driver_lookup[("Cara", 0)] = ("CALLED OUT (Afternoon)", "101")
    draft_res.driver_lookup.pop(("Cara", 0), None)
    co_off_df = _build_driver_comparison_dataframe(
        compute_driver_schedule_comparison("Cara", draft_res, ref_res)
    )
    assert co_off_df["Change"].iloc[0] == "Unchanged"
    co_off_styles = _style_driver_comparison_row(co_off_df.iloc[0])
    assert any("dashed" in s for s in co_off_styles)
    assert not any("rgba(59, 130, 246" in s for s in co_off_styles)
