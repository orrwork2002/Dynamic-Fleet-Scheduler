"""Unit and role-enforcement tests for Draft Sandbox (Task 16) and Master Board UI."""

from __future__ import annotations

from copy import deepcopy
from datetime import date
from typing import Any, Self
from unittest.mock import MagicMock

import pandas as pd
import pytest
import streamlit as st

from src.auth import (
    SESSION_DRIVER_NAME_KEY,
    SESSION_DRIVER_PIN_VERSION_KEY,
    SESSION_MANAGER_EMAIL_KEY,
    SESSION_PASSCODE_VERIFIED_KEY,
    SESSION_PASSCODE_VERSION_KEY,
    AuthContext,
    AuthorizationError,
)
from src.mid_cycle_freeze import resolve_fleet_grounding_for_mid_cycle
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
from src.ui.draft_sandbox_tab import (
    AUTO_GROUNDING_OPTION,
    FULL_CYCLE_GROUNDING_OPTION,
    _build_draft_driver_editor_column_config,
    _build_grounding_day_options,
    _clear_staged_draft_pto,
    _default_grounding_day_label,
    _get_draft_pto_widget_key,
    _get_single_slot_occupant_key,
    _get_single_slot_shift_key,
    _infer_default_mid_cycle_cutoff,
    _initialize_new_draft_result,
    _record_staged_draft_pto,
    _render_draft_sandbox_tab,
    _resolve_driver_unavailable_days_for_save,
    _sync_staged_draft_pto,
    _validate_draft_two_slot_swap,
)
from src.ui.master_board import (
    _build_master_dataframe,
    _cell_matches_driver,
    _format_callout_cell_label,
    _render_visual_master_board_html,
)


def _make_driver(
    name: str,
    *,
    shift_type: str = "Morning",
    unavailable_days: list[int] | None = None,
    two_person_qualified: bool = False,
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
        unavailable_days=list(unavailable_days or []),
        two_person_qualified=two_person_qualified,
    )


def _make_sample_schedule(
    *,
    week1_start: date = date(2026, 6, 7),
    crew_730: int = 1,
    crew_731: int = 2,
) -> ScheduleResult:
    cd = CycleDateConfig(week1_start=week1_start, cycle_length_days=14)
    fleet = [
        VehicleSpec(
            vehicle_id="101", status="Active", shifts_per_day=2, crew_size=crew_730
        ),
        VehicleSpec(
            vehicle_id="102", status="Active", shifts_per_day=2, crew_size=crew_731
        ),
    ]
    drivers = [
        _make_driver(
            "Al", shift_type="Morning", unavailable_days=[1], two_person_qualified=True
        ),
        _make_driver(
            "Alex",
            shift_type="Morning",
            unavailable_days=[3],
            two_person_qualified=True,
        ),
        _make_driver(
            "Bob",
            shift_type="Afternoon",
            unavailable_days=[],
            two_person_qualified=True,
        ),
    ]
    grid_lookup: dict[tuple[int, str, str], str] = {
        (0, "101", "Morning"): "CALLED OUT: Al",
        (0, "101", "Afternoon"): "Bob",
        (0, "102", "Morning"): "Alex",
        (0, "102", f"Morning{SEAT_2_SUFFIX}"): "CALLED OUT: Bob",
        (0, "102", "Afternoon"): OPEN_SHIFT_LABEL,
        (0, "102", f"Afternoon{SEAT_2_SUFFIX}"): OPEN_SHIFT_LABEL,
        (1, "101", "Morning"): "Alex",
        (1, "102", "Morning"): "Bob",
    }
    driver_lookup: dict[tuple[str, int], tuple[str, str]] = {
        ("Al", 0): ("CALLED OUT (Morning)", "101"),
        ("Bob", 0): ("Afternoon", "101"),
        ("Alex", 0): ("Morning", "102"),
        ("Alex", 1): ("Morning", "101"),
        ("Bob", 1): ("Morning", "102"),
    }
    return ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.1,
        fleet=fleet,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        driver_profiles=drivers,
        assignments=[],
        grid_lookup=grid_lookup,
        driver_lookup=driver_lookup,
        config=SolverConfig(),
    )


class _AttrDict(dict[str, Any]):
    """Minimal dict subclass supporting attribute access like `st.session_state`."""

    def __getattr__(self, key: str) -> Any:
        try:
            return self[key]
        except KeyError as exc:
            raise AttributeError(key) from exc

    def __setattr__(self, key: str, value: Any) -> None:
        self[key] = value


@pytest.fixture
def isolated_session_state(monkeypatch: pytest.MonkeyPatch) -> _AttrDict:
    """Provides a clean, isolated dict patched onto `st.session_state` for each test."""
    fake_state = _AttrDict()
    monkeypatch.setattr(st, "session_state", fake_state)
    return fake_state


# ---------------------------------------------------------------------------
# Multi-driver staged PTO & entity-scoped widget key tests
# ---------------------------------------------------------------------------


def test_staged_draft_pto_preserves_edits_across_driver_switches() -> None:
    session_state: dict[str, Any] = {}
    drivers = [
        _make_driver("Alice", unavailable_days=[1]),
        _make_driver("Bob", unavailable_days=[4]),
        _make_driver("Cara", unavailable_days=[9]),
    ]
    token = "2026-06-07|2026-06-01T00:00:00+00:00"

    staged = _sync_staged_draft_pto(session_state, token, drivers)
    assert staged == {"Alice": [1], "Bob": [4], "Cara": [9]}

    # Manager edits Alice's PTO, then switches to Bob and edits Bob's PTO
    _record_staged_draft_pto(session_state, "Alice", [5, 2, 2])
    _record_staged_draft_pto(session_state, "Bob", [7, 8])

    # Re-syncing within the same draft context must keep Alice's and Bob's staged edits
    staged_after_switch = _sync_staged_draft_pto(session_state, token, drivers)
    assert staged_after_switch["Alice"] == [2, 5]
    assert staged_after_switch["Bob"] == [7, 8]
    assert staged_after_switch["Cara"] == [9]

    # Saving resolves every driver's staged edits (not just the currently selected driver)
    valid_days = set(range(14))
    assert _resolve_driver_unavailable_days_for_save(
        "Alice", [1], staged_after_switch, valid_days
    ) == [2, 5]
    assert _resolve_driver_unavailable_days_for_save(
        "Bob", [4], staged_after_switch, valid_days
    ) == [7, 8]
    assert _resolve_driver_unavailable_days_for_save(
        "Cara", [9], staged_after_switch, valid_days
    ) == [9]

    # Loading a new draft context resets the staged map to the new draft's persisted PTO
    new_token = "2026-06-21|2026-06-08T00:00:00+00:00"
    staged_new = _sync_staged_draft_pto(session_state, new_token, drivers)
    assert staged_new == {"Alice": [1], "Bob": [4], "Cara": [9]}

    _clear_staged_draft_pto(session_state)
    assert session_state == {}


def test_entity_scoped_widget_keys_are_distinct() -> None:
    k_alice = _get_draft_pto_widget_key("2026-06-07", "Alice M")
    k_bob = _get_draft_pto_widget_key("2026-06-07", "Bob K")
    k_alice_next = _get_draft_pto_widget_key("2026-06-21", "Alice M")
    assert len({k_alice, k_bob, k_alice_next}) == 3

    s_730 = _get_single_slot_shift_key("2026-06-07", "101")
    s_731 = _get_single_slot_shift_key("2026-06-07", "102")
    assert s_730 != s_731

    occ_s1 = _get_single_slot_occupant_key("2026-06-07", 2, "102", "Morning")
    occ_s2 = _get_single_slot_occupant_key(
        "2026-06-07", 2, "102", f"Morning{SEAT_2_SUFFIX}"
    )
    occ_d3 = _get_single_slot_occupant_key("2026-06-07", 3, "102", "Morning")
    assert len({occ_s1, occ_s2, occ_d3}) == 3


# ---------------------------------------------------------------------------
# Shift dropdown, Full-Cycle Day 0 grounding, cutoff date & Quick 2-Slot Swap
# ---------------------------------------------------------------------------


def test_draft_driver_editor_shift_column_uses_morning_afternoon_selectbox() -> None:
    col_cfg = _build_draft_driver_editor_column_config()
    assert "Shift" in col_cfg
    shift_cfg = col_cfg["Shift"]
    type_cfg = shift_cfg.get("type_config", {})
    assert type_cfg.get("type") == "selectbox"
    assert type_cfg.get("options") == ["Morning", "Afternoon"]
    assert shift_cfg.get("required") is True


def test_full_cycle_day0_grounding_option_replaces_hardcoded_label() -> None:
    cd = CycleDateConfig(week1_start=date(2026, 6, 7), cycle_length_days=14)
    opts = _build_grounding_day_options(cd)
    assert opts[0] == AUTO_GROUNDING_OPTION
    assert opts[1] == FULL_CYCLE_GROUNDING_OPTION
    assert all("Sun 25th" not in opt for opt in opts)

    v_active = VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2)
    v_full_grounded = VehicleSpec(
        vehicle_id="102", status="Grounded", shifts_per_day=2, grounded_from_day_idx=0
    )
    v_mid_grounded = VehicleSpec(
        vehicle_id="107", status="Grounded", shifts_per_day=2, grounded_from_day_idx=5
    )
    v_no_idx = VehicleSpec(
        vehicle_id="103",
        status="Grounded",
        shifts_per_day=2,
        grounded_from_day_idx=None,
    )

    assert (
        _default_grounding_day_label(v_active, cd, freeze_cutoff=0)
        == AUTO_GROUNDING_OPTION
    )
    assert (
        _default_grounding_day_label(v_full_grounded, cd, freeze_cutoff=3)
        == FULL_CYCLE_GROUNDING_OPTION
    )
    assert _default_grounding_day_label(v_mid_grounded, cd, freeze_cutoff=3).startswith(
        "Day 5 ("
    )
    assert (
        _default_grounding_day_label(v_no_idx, cd, freeze_cutoff=0)
        == FULL_CYCLE_GROUNDING_OPTION
    )

    # Selecting "Full Cycle (Day 0)" overrides a prior mid-week grounding cleanly
    edited_df = pd.DataFrame(
        [
            {
                "Vehicle ID": "107",
                "Status": "Grounded",
                "Grounded From Day": FULL_CYCLE_GROUNDING_OPTION,
                "Crew Size (1 or 2)": 1,
                "Shifts/Day": 2,
            }
        ]
    )
    resolved = resolve_fleet_grounding_for_mid_cycle(
        edited_fleet_df=edited_df,
        old_fleet=[v_mid_grounded],
        freeze_cutoff=3,
        lock_source=None,
    )
    assert resolved[0].status == "Grounded"
    assert resolved[0].grounded_from_day_idx is None
    assert resolved[0].is_active_on_day(0) is False
    assert resolved[0].is_active_on_day(5) is False


def test_infer_default_mid_cycle_cutoff_uses_pacific_date() -> None:
    cd = CycleDateConfig(week1_start=date(2026, 6, 7), cycle_length_days=14)
    assert _infer_default_mid_cycle_cutoff(cd, today=date(2026, 6, 7)) == 0
    assert _infer_default_mid_cycle_cutoff(cd, today=date(2026, 6, 12)) == 5
    assert _infer_default_mid_cycle_cutoff(cd, today=date(2026, 6, 25)) == 0


def test_quick_two_slot_swap_blocks_same_day_double_booking() -> None:
    grid: dict[tuple[int, str, str], str] = {
        (0, "101", "Morning"): "Alice",
        (0, "102", "Morning"): "Bob",
        (1, "101", "Morning"): "Bob",
        (1, "102", "Afternoon"): "Cara",
        (2, "101", "Morning"): OPEN_SHIFT_LABEL,
    }
    # Same slot rejected
    assert (
        _validate_draft_two_slot_swap(
            grid, (0, "101", "Morning"), (0, "101", "Morning")
        )
        is not None
    )

    # Swapping Day 0 (Alice) with Day 1 (Cara) is valid (neither works the other's day)
    assert (
        _validate_draft_two_slot_swap(
            grid, (0, "101", "Morning"), (1, "102", "Afternoon")
        )
        is None
    )

    # Swapping Day 0 (Alice) with Day 1 (Bob) would put Bob on Day 0 twice -> BLOCKED
    err_bob = _validate_draft_two_slot_swap(
        grid, (0, "101", "Morning"), (1, "101", "Morning")
    )
    assert err_bob is not None
    assert "double-booking" in err_bob.lower()

    # Swapping Day 0 (Bob) with Day 1 (Cara) would put Bob on Day 1 twice -> BLOCKED
    err_bob_dest = _validate_draft_two_slot_swap(
        grid, (0, "102", "Morning"), (1, "102", "Afternoon")
    )
    assert err_bob_dest is not None
    assert "double-booking" in err_bob_dest.lower()

    # Swapping Day 0 (Alice) with Day 2 (OPEN) is valid
    assert (
        _validate_draft_two_slot_swap(
            grid, (0, "101", "Morning"), (2, "101", "Morning")
        )
        is None
    )

    # Same-day swap between Alice and Bob is valid (no double-booking)
    assert (
        _validate_draft_two_slot_swap(
            grid, (0, "101", "Morning"), (0, "102", "Morning")
        )
        is None
    )


# ---------------------------------------------------------------------------
# Master Board exact-match highlighting & D-003 call-out redaction
# ---------------------------------------------------------------------------


def test_master_board_cell_matches_driver_uses_exact_equality() -> None:
    assert _cell_matches_driver("Al", "al") is True
    assert _cell_matches_driver("👥 Al + Bob", "al") is True
    assert _cell_matches_driver("👥 Bob + Al", "al") is True
    # Substring false positives must NOT match
    assert _cell_matches_driver("Alex", "al") is False
    assert _cell_matches_driver("👥 Alex + Bob", "al") is False
    assert _cell_matches_driver("Samuel", "sam") is False
    assert _cell_matches_driver("🚨 CALLED OUT (Al)", "al") is False
    assert _cell_matches_driver("★ OPEN SHIFT", "open") is False


@pytest.mark.parametrize(
    (
        "role_label",
        "is_manager",
        "verified_driver",
        "expect_al_visible",
        "expect_bob_visible",
    ),
    [
        ("unauthenticated", False, None, False, False),
        ("driver_no_pin", False, None, False, False),
        ("driver_pin_al", False, "Al", True, False),
        ("driver_pin_bob", False, "Bob", False, True),
        ("manager", True, None, True, True),
    ],
)
def test_master_board_callout_redaction_by_role(
    monkeypatch: pytest.MonkeyPatch,
    role_label: str,
    is_manager: bool,
    verified_driver: str | None,
    expect_al_visible: bool,
    expect_bob_visible: bool,
) -> None:
    res = _make_sample_schedule()

    # 1. Dataframe view
    df = _build_master_dataframe(
        res,
        week_filter=1,
        is_manager=is_manager,
        verified_driver_name=verified_driver,
    )
    day0_am = df[
        (df["Date"] == "2026-06-07") & (df["Shift Window"].str.contains("Morning"))
    ].iloc[0]
    solo_cell = str(day0_am["Van 101"])
    crew2_cell = str(day0_am["👥 Van 102 (2-Crew)"])

    assert "CALLED OUT" in solo_cell
    assert ("Al" in solo_cell) is expect_al_visible
    assert "CALLED OUT" in crew2_cell
    assert ("Bob" in crew2_cell) is expect_bob_visible

    # 2. Visual HTML view
    captured_html: list[str] = []
    monkeypatch.setattr(
        st,
        "markdown",
        lambda body, **kwargs: captured_html.append(str(body)),
    )
    _render_visual_master_board_html(
        res,
        week_filter=1,
        is_manager=is_manager,
        verified_driver_name=verified_driver,
    )
    assert len(captured_html) == 1
    html_out = captured_html[0]
    assert ("CALLED OUT: Al" in html_out) is expect_al_visible
    assert ("CALLED OUT (Bob)" in html_out) is expect_bob_visible
    if not expect_al_visible:
        assert "CALLED OUT: Al" not in html_out
        assert "CALLED OUT (Al)" not in html_out
    if not expect_bob_visible:
        assert "CALLED OUT: Bob" not in html_out
        assert "CALLED OUT (Bob)" not in html_out

    # Direct helper check
    assert _format_callout_cell_label(
        "CALLED OUT: Al",
        is_manager=is_manager,
        verified_driver_name=verified_driver,
        html_single_seat=True,
    ) == ("🚨 CALLED OUT: Al" if expect_al_visible else "🚨 CALLED OUT")


# ---------------------------------------------------------------------------
# Draft Sandbox RBAC: Allowed + Denied tests across all 3 roles
# ---------------------------------------------------------------------------


def test_draft_sandbox_denies_unauthenticated_and_driver_roles(
    isolated_session_state: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "mgr@example.com")
    monkeypatch.setenv("MANAGER_PIN", "654321")

    errors: list[str] = []
    monkeypatch.setattr(st, "error", lambda msg: errors.append(str(msg)))

    # 1. Unauthenticated role -> denied on both UI tab and helper
    _render_draft_sandbox_tab()
    assert len(errors) == 1
    assert "Manager" in errors[0]

    with pytest.raises(AuthorizationError):
        _initialize_new_draft_result(
            "clone_active", auth_context=AuthContext.unauthenticated()
        )

    # 2. Passcode + PIN verified Driver role -> still denied
    isolated_session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    isolated_session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    isolated_session_state[SESSION_DRIVER_NAME_KEY] = "Al"
    isolated_session_state[SESSION_DRIVER_PIN_VERSION_KEY] = 1

    errors.clear()
    _render_draft_sandbox_tab()
    assert len(errors) == 1
    assert "Manager" in errors[0]

    driver_ctx = AuthContext.driver(
        passcode_version=1,
        driver_name="Al",
        driver_pin_verified=True,
        driver_pin_version=1,
    )
    with pytest.raises(AuthorizationError):
        _initialize_new_draft_result("clone_active", auth_context=driver_ctx)


def test_draft_sandbox_allows_authenticated_manager(
    isolated_session_state: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "mgr@example.com")
    monkeypatch.setenv("MANAGER_PIN", "654321")

    res = _make_sample_schedule()
    isolated_session_state[SESSION_MANAGER_EMAIL_KEY] = "mgr@example.com"
    isolated_session_state["schedule_result"] = res
    isolated_session_state["fleet"] = res.fleet
    isolated_session_state["drivers"] = res.driver_profiles
    isolated_session_state["stacked_blocks_raw"] = []

    mgr_ctx = AuthContext.manager("mgr@example.com")
    cloned, lbl, notes = _initialize_new_draft_result(
        "clone_active", auth_context=mgr_ctx
    )
    assert cloned.cycle_dates.week1_start == res.cycle_dates.week1_start
    assert "DRAFT" in cloned.status
    assert lbl.startswith("Draft:")
    assert "Cloned" in notes


def test_draft_sandbox_xlsx_export_uses_bounded_cache_and_invalidates_on_metadata_edit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 36: Draft `.xlsx` export hits bounded cache on rerun and invalidates on metadata/grid edits."""
    from src.ui import draft_sandbox_tab as draft_mod
    from src.ui.sidebar import _compute_schedule_revision_token

    draft_mod._cached_export_draft_schedule_excel.clear()
    export_mock = MagicMock(side_effect=[b"draft-v1", b"draft-v2"])
    monkeypatch.setattr(draft_mod, "_export_schedule_to_excel_crew_aware", export_mock)

    mgr_ctx = AuthContext.manager("mgr@example.com")
    res1 = _make_sample_schedule()
    tok1 = _compute_schedule_revision_token(res1)

    out1 = draft_mod._cached_export_draft_schedule_excel(
        tok1, res1, auth_context=mgr_ctx
    )
    out2 = draft_mod._cached_export_draft_schedule_excel(
        tok1, res1, auth_context=mgr_ctx
    )
    assert out1 == b"draft-v1"
    assert out2 == b"draft-v1"
    assert export_mock.call_count == 1

    # Non-managers are denied even when the draft cache is warm.
    with pytest.raises(AuthorizationError):
        draft_mod._cached_export_draft_schedule_excel(
            tok1, res1, auth_context=AuthContext.driver(passcode_version=1)
        )

    # Editing driver metadata invalidates the revision token and rebuilds once.
    res2 = _make_sample_schedule()
    res2.driver_profiles[0].priority_boost = True
    tok2 = _compute_schedule_revision_token(res2)
    assert tok2 != tok1
    out3 = draft_mod._cached_export_draft_schedule_excel(
        tok2, res2, auth_context=mgr_ctx
    )
    assert out3 == b"draft-v2"
    assert export_mock.call_count == 2


class _DummyDraftCtx:
    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> bool:
        return False


def _install_draft_fake_widgets(
    monkeypatch: pytest.MonkeyPatch,
    *,
    button_clicks: dict[str, bool] | None = None,
) -> dict[str, list[Any]]:
    recorded: dict[str, list[Any]] = {
        "warnings": [],
        "errors": [],
        "buttons": [],
        "infos": [],
    }
    clicks = button_clicks or {}

    monkeypatch.setattr(st, "container", lambda **_kw: _DummyDraftCtx())
    monkeypatch.setattr(
        st,
        "columns",
        lambda spec: [
            _DummyDraftCtx() for _ in (range(spec) if isinstance(spec, int) else spec)
        ],
    )
    monkeypatch.setattr(st, "tabs", lambda labels: [_DummyDraftCtx() for _ in labels])
    monkeypatch.setattr(st, "markdown", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "caption", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "write", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "dataframe", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "download_button", lambda *_a, **_kw: False)
    monkeypatch.setattr(st, "date_input", lambda _l, value=None, **_kw: value)
    monkeypatch.setattr(st, "checkbox", lambda _l, value=False, **_kw: value)
    monkeypatch.setattr(
        st, "slider", lambda _l, _mn, _mx, value=15.0, *_a, **_kw: value
    )
    monkeypatch.setattr(
        st, "selectbox", lambda _l, options, index=0, **_kw: options[index]
    )
    monkeypatch.setattr(
        st, "multiselect", lambda _l, options, default=None, **_kw: list(default or [])
    )
    monkeypatch.setattr(st, "data_editor", lambda df, **_kw: df)
    monkeypatch.setattr(
        st, "warning", lambda msg, **_kw: recorded["warnings"].append(str(msg))
    )
    monkeypatch.setattr(
        st, "error", lambda msg, **_kw: recorded["errors"].append(str(msg))
    )
    monkeypatch.setattr(
        st, "info", lambda msg, **_kw: recorded["infos"].append(str(msg))
    )
    monkeypatch.setattr(st, "success", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "rerun", lambda: None)

    def _fake_button(label: str, **kw: Any) -> bool:
        key = str(kw.get("key") or label)
        disabled = bool(kw.get("disabled", False))
        recorded["buttons"].append({"key": key, "disabled": disabled})
        return bool(clicks.get(key, False)) and not disabled

    monkeypatch.setattr(st, "button", _fake_button)
    return recorded


def test_draft_sandbox_disables_all_write_buttons_when_db_degraded(
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 41: Every Draft Sandbox write/solve button disables cleanly when db_read_error=True."""
    from src.serialization import _serialize_schedule_result
    from src.ui import draft_sandbox_tab as draft_mod

    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "mgr@example.com")
    monkeypatch.setenv("MANAGER_PIN", "654321")
    res = _make_sample_schedule()
    isolated_session_state[SESSION_MANAGER_EMAIL_KEY] = "mgr@example.com"
    isolated_session_state["schedule_result"] = res
    isolated_session_state["fleet"] = res.fleet
    isolated_session_state["drivers"] = res.driver_profiles
    isolated_session_state["stacked_blocks_raw"] = []
    isolated_session_state["draft_payload"] = _serialize_schedule_result(
        res, block_label="Draft"
    )
    isolated_session_state["db_read_error"] = True

    recorded = _install_draft_fake_widgets(monkeypatch)
    monkeypatch.setattr(
        draft_mod, "_render_published_blocks_manager_card", lambda **_kw: None
    )
    monkeypatch.setattr(
        draft_mod, "_render_draft_comparison_section", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        draft_mod, "_render_master_schedule_section", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        draft_mod, "_render_individual_driver_schedule_view", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        draft_mod, "_cached_export_draft_schedule_excel", lambda *_a, **_kw: b"xlsx"
    )

    _render_draft_sandbox_tab(is_manager=True)

    assert any("degraded" in w.lower() for w in recorded["warnings"])
    expected_write_keys = {
        "btn_create_new_draft",
        "btn_clone_active_to_draft",
        "btn_publish_draft_replace",
        "btn_publish_draft_stack",
        "btn_discard_draft",
        "btn_apply_draft_cell",
        "btn_swap_draft_slots",
        "btn_draft_cutoff_today",
        "btn_save_draft_params_only",
        "btn_solve_draft_cp_sat",
    }
    btn_by_key = {b["key"]: b["disabled"] for b in recorded["buttons"]}
    for key in expected_write_keys:
        assert btn_by_key.get(key) is True, (
            f"Expected {key} to be disabled when db_degraded=True"
        )


def test_draft_sandbox_catches_db_write_exceptions_with_sanitized_banner(
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 41: DB write failures in Draft Sandbox render sanitized st.error without crashing."""
    from src.serialization import _serialize_schedule_result
    from src.ui import draft_sandbox_tab as draft_mod

    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "mgr@example.com")
    monkeypatch.setenv("MANAGER_PIN", "654321")
    res = _make_sample_schedule()
    isolated_session_state[SESSION_MANAGER_EMAIL_KEY] = "mgr@example.com"
    isolated_session_state["schedule_result"] = res
    isolated_session_state["fleet"] = res.fleet
    isolated_session_state["drivers"] = res.driver_profiles
    isolated_session_state["stacked_blocks_raw"] = []
    isolated_session_state["draft_payload"] = _serialize_schedule_result(
        res, block_label="Draft"
    )

    recorded = _install_draft_fake_widgets(
        monkeypatch, button_clicks={"btn_discard_draft": True}
    )
    monkeypatch.setattr(
        draft_mod, "_render_published_blocks_manager_card", lambda **_kw: None
    )
    monkeypatch.setattr(
        draft_mod, "_render_draft_comparison_section", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        draft_mod, "_render_master_schedule_section", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        draft_mod, "_render_individual_driver_schedule_view", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        draft_mod, "_cached_export_draft_schedule_excel", lambda *_a, **_kw: b"xlsx"
    )

    async def _boom(*_a: Any, **_kw: Any) -> None:
        raise RuntimeError("secret-db-dsn-details")

    monkeypatch.setattr(draft_mod, "_save_draft_bundle_to_db", _boom)
    _render_draft_sandbox_tab(is_manager=True)

    assert any("unable to discard the draft" in e.lower() for e in recorded["errors"])
    assert not any("secret-db-dsn-details" in e for e in recorded["errors"])


def test_draft_pto_widget_keys_cleared_and_min_max_weekly_clamped() -> None:
    """Task 42: Clearing or switching draft context pops stale PTO widget keys; min_wkly <= max_wkly."""
    from src.ui.draft_sandbox_tab import _clamp_weekly_shift_bounds

    drivers = [_make_driver("Alice", unavailable_days=[2])]
    state: dict[str, Any] = {
        "draft_pto_days_multiselect_2026_06_07_alice": ["Mon (2026-06-08) [Day 1]"],
        "unrelated_key": "keep",
    }

    # Switching to a new draft context clears stale PTO widget keys
    _sync_staged_draft_pto(state, "2026-06-21|v2", drivers)
    assert "draft_pto_days_multiselect_2026_06_07_alice" not in state
    assert state["unrelated_key"] == "keep"

    # Explicit clear (discard/re-clone/save) also clears stale PTO widget keys
    state["draft_pto_days_multiselect_2026_06_21_alice"] = ["Tue (2026-06-23) [Day 2]"]
    _clear_staged_draft_pto(state)
    assert "draft_pto_days_multiselect_2026_06_21_alice" not in state
    assert state == {"unrelated_key": "keep"}

    # Weekly clamping enforces 0 <= min_wkly <= max_wkly <= avail_days
    assert _clamp_weekly_shift_bounds(5, 3, 7) == (3, 3)
    assert _clamp_weekly_shift_bounds(4, 6, 3) == (3, 3)
    assert _clamp_weekly_shift_bounds(-2, 4, 5) == (0, 4)
    assert _clamp_weekly_shift_bounds(2, -1, 5) == (0, 0)


def test_draft_sandbox_fill_in_column_save_scorecard_and_publish_stack_sync(
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 12: Draft Sandbox exposes Fill-In 🔄 editor column, scorecard indicator, draft save, and Publish & Stack id=5 sync."""
    import asyncio
    from datetime import timedelta

    from src.serialization import _serialize_schedule_result
    from src.ui import draft_sandbox_tab as draft_mod

    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "mgr@example.com")
    monkeypatch.setenv("MANAGER_PIN", "654321")

    primary_res = _make_sample_schedule()
    draft_res = _make_sample_schedule()
    draft_res.cycle_dates = CycleDateConfig(
        week1_start=primary_res.cycle_dates.week1_start + timedelta(days=14),
        cycle_length_days=14,
    )
    draft_res.driver_profiles[0].is_fill_in = True

    col_cfg = draft_mod._build_draft_driver_editor_column_config()
    assert "Fill-In 🔄" in col_cfg

    isolated_session_state[SESSION_MANAGER_EMAIL_KEY] = "mgr@example.com"
    isolated_session_state["schedule_result"] = primary_res
    isolated_session_state["fleet"] = primary_res.fleet
    isolated_session_state["drivers"] = primary_res.driver_profiles
    isolated_session_state["stacked_blocks_raw"] = []
    isolated_session_state["driver_fill_in"] = {
        d.name: False for d in primary_res.driver_profiles
    }
    isolated_session_state["draft_payload"] = _serialize_schedule_result(
        draft_res, block_label="Draft Fill-In"
    )

    # 1. Save Draft Parameters with driver[1] toggled to Fill-In 🔄 = True
    _install_draft_fake_widgets(
        monkeypatch, button_clicks={"btn_save_draft_params_only": True}
    )
    captured_editors: dict[str, pd.DataFrame] = {}
    captured_dataframes: list[pd.DataFrame] = []

    def _fake_data_editor(df: pd.DataFrame, **kw: Any) -> pd.DataFrame:
        key = str(kw.get("key", ""))
        captured_editors[key] = df.copy()
        out = df.copy()
        if key == "draft_drivers_editor":
            out.loc[
                out["Driver Name"] == draft_res.driver_profiles[1].name, "Fill-In 🔄"
            ] = True
        return out

    monkeypatch.setattr(st, "data_editor", _fake_data_editor)
    monkeypatch.setattr(
        st,
        "dataframe",
        lambda df, **_kw: (
            captured_dataframes.append(df.copy())
            if isinstance(df, pd.DataFrame)
            else None
        ),
    )
    monkeypatch.setattr(
        draft_mod, "_render_published_blocks_manager_card", lambda **_kw: None
    )
    monkeypatch.setattr(
        draft_mod, "_render_draft_comparison_section", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        draft_mod, "_render_master_schedule_section", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        draft_mod, "_render_individual_driver_schedule_view", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        draft_mod, "_cached_export_draft_schedule_excel", lambda *_a, **_kw: b"xlsx"
    )
    monkeypatch.setattr(draft_mod, "_refresh_session_cache_from_db", lambda **_kw: None)
    monkeypatch.setattr(draft_mod, "run_async", lambda coro: asyncio.run(coro))

    saved_draft_payloads: list[dict[str, Any]] = []

    async def _fake_save_draft(payload: dict[str, Any] | None, **_kw: Any) -> None:
        if payload is not None:
            saved_draft_payloads.append(payload)

    monkeypatch.setattr(draft_mod, "_save_draft_bundle_to_db", _fake_save_draft)

    _render_draft_sandbox_tab(is_manager=True)

    assert "Fill-In 🔄" in captured_editors["draft_drivers_editor"].columns
    scorecard_dfs = [df for df in captured_dataframes if "Fill-In" in df.columns]
    assert scorecard_dfs
    assert "🔄 Yes" in set(scorecard_dfs[-1]["Fill-In"])
    assert saved_draft_payloads
    assert (
        saved_draft_payloads[0]["driver_fill_in"][draft_res.driver_profiles[0].name]
        is True
    )
    assert (
        saved_draft_payloads[0]["driver_fill_in"][draft_res.driver_profiles[1].name]
        is True
    )

    # 2. Publish & Stack passes `driver_fill_in` atomically into `_add_or_update_stacked_schedule_block`
    _install_draft_fake_widgets(
        monkeypatch, button_clicks={"btn_publish_draft_stack": True}
    )
    captured_stack_kwargs: list[dict[str, Any]] = []

    def _fake_stack_block(res: ScheduleResult, **kw: Any) -> ScheduleResult:
        captured_stack_kwargs.append(kw)
        return res

    monkeypatch.setattr(
        draft_mod, "_add_or_update_stacked_schedule_block", _fake_stack_block
    )

    _render_draft_sandbox_tab(is_manager=True)

    assert captured_stack_kwargs
    passed_fill_in = captured_stack_kwargs[0]["driver_fill_in"]
    assert passed_fill_in[draft_res.driver_profiles[0].name] is True
    assert passed_fill_in[draft_res.driver_profiles[1].name] is False


def test_publish_and_stack_persists_driver_fill_in_atomically_and_refreshes_session_drivers(
    isolated_session_state: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Task 23 (H4): `_add_or_update_stacked_schedule_block` with `driver_fill_in` locks
    `id=3 -> id=5` in one single transaction BEFORE `_refresh_session_cache_from_db`, so
    `st.session_state.drivers` reflects updated `is_fill_in` flags immediately; on overlap
    conflict (`ValueError`), neither `id=3` nor `id=5` is mutated.
    """
    import json
    from contextlib import asynccontextmanager

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    import src.history_store as hs_mod
    import src.schedule_manager as sm_mod
    import src.state_persistence as sp_mod
    import src.swap_routes as sr_mod
    from src.database import (
        EMAIL_SETTINGS_META_ID,
        PAYLOAD_JSON_KEY,
        STACKED_BLOCKS_META_ID,
        ActiveScheduleMetadataORM,
    )
    from src.default_data import (
        build_control_panel_baseline_result,
        get_default_drivers,
        get_default_fleet,
    )
    from src.history_store import save_persistent_app_state
    from tests.test_driver_removal_preservation import _create_fk_sqlite_engine

    mgr_ctx = AuthContext.manager("mgr@example.com")
    lock_events: list[int] = []
    commit_count = 0

    fleet = get_default_fleet()
    drivers = get_default_drivers()
    target_name = drivers[0].name
    sys_params = SystemConstraintParams()
    primary_cd = CycleDateConfig(week1_start=date(2026, 6, 7), cycle_length_days=14)
    next_cd = CycleDateConfig(week1_start=date(2026, 6, 21), cycle_length_days=14)
    overlap_cd = CycleDateConfig(week1_start=date(2026, 6, 14), cycle_length_days=14)
    cfg = SolverConfig()
    primary_res = build_control_panel_baseline_result(
        fleet, drivers, sys_params, primary_cd, cfg
    )
    next_draft_res = build_control_panel_baseline_result(
        deepcopy(fleet), deepcopy(drivers), sys_params, next_cd, cfg
    )
    next_draft_res.driver_profiles[0].is_fill_in = True
    overlap_draft_res = build_control_panel_baseline_result(
        deepcopy(fleet), deepcopy(drivers), sys_params, overlap_cd, cfg
    )
    overlap_draft_res.driver_profiles[1].is_fill_in = True

    bg_engine = hs_mod.run_async(_create_fk_sqlite_engine())
    bg_factory = async_sessionmaker(
        bind=bg_engine, class_=AsyncSession, expire_on_commit=False
    )

    @asynccontextmanager
    async def _bg_tracked_db_ctx():
        nonlocal commit_count
        async with bg_factory() as sess:
            orig_execute = sess.execute
            orig_commit = sess.commit

            async def _wrapped_execute(
                statement: Any, *args: Any, **kwargs: Any
            ) -> Any:
                if getattr(statement, "_for_update_arg", None) is not None:
                    compiled_upper = str(
                        statement.compile(compile_kwargs={"literal_binds": True})
                    ).upper()
                    if "ACTIVE_SCHEDULE_METADATA" in compiled_upper:
                        for candidate in (1, 2, 3, 4, 5):
                            if (
                                f".ID = {candidate}" in compiled_upper
                                or f"ID = {candidate}" in compiled_upper
                            ):
                                lock_events.append(candidate)
                                break
                return await orig_execute(statement, *args, **kwargs)

            async def _counted_commit() -> None:
                nonlocal commit_count
                commit_count += 1
                await orig_commit()

            sess.execute = _wrapped_execute  # type: ignore[method-assign]
            sess.commit = _counted_commit  # type: ignore[method-assign]
            yield sess

    async def _noop_init() -> None:
        return None

    try:
        for mod in (sm_mod, sp_mod, hs_mod, sr_mod):
            monkeypatch.setattr(mod, "get_db_session", _bg_tracked_db_ctx)
            monkeypatch.setattr(mod, "init_db", _noop_init)
        monkeypatch.setattr(st, "session_state", isolated_session_state)

        hs_mod.run_async(
            save_persistent_app_state(
                fleet=fleet,
                drivers=drivers,
                system_params=sys_params,
                cycle_dates=primary_cd,
                config=cfg,
                schedule_result=primary_res,
                auth_context=mgr_ctx,
            )
        )
        hs_mod.run_async(
            sp_mod._save_email_settings_and_log_to_db(
                driver_fill_in={d.name: False for d in drivers},
                auth_context=mgr_ctx,
            )
        )
        sm_mod._refresh_session_cache_from_db(auth_context=mgr_ctx)
        assert (
            next(
                d for d in isolated_session_state.drivers if d.name == target_name
            ).is_fill_in
            is False
        )

        # 1. Valid Publish & Stack: 1 commit, canonical id=1 -> id=3 -> id=5 lock order (D-008), immediate session driver refresh
        lock_events.clear()
        commit_count = 0
        fill_map = {d.name: (d.name == target_name) for d in drivers}
        sm_mod._add_or_update_stacked_schedule_block(
            next_draft_res,
            block_label="Next Stacked Block",
            driver_fill_in=fill_map,
            auth_context=mgr_ctx,
        )
        assert commit_count == 1
        assert lock_events == sorted(lock_events)
        assert lock_events[0] == 1 and lock_events[-1] == 5
        assert set(lock_events) == {1, 3, 5}
        # `st.session_state.drivers` and `schedule_result.driver_profiles` immediately reflect `is_fill_in=True`
        assert (
            next(
                d for d in isolated_session_state.drivers if d.name == target_name
            ).is_fill_in
            is True
        )
        assert (
            next(
                d
                for d in isolated_session_state.schedule_result.driver_profiles
                if d.name == target_name
            ).is_fill_in
            is True
        )
        assert isolated_session_state["driver_fill_in"][target_name] is True

        # 2. Overlapping window fails BEFORE any DB write to id=3 or id=5
        lock_events.clear()
        commit_count = 0
        overlap_fill_map = {d.name: (d.name == drivers[1].name) for d in drivers}
        with pytest.raises(ValueError, match="overlap"):
            sm_mod._add_or_update_stacked_schedule_block(
                overlap_draft_res,
                block_label="Overlapping Block",
                driver_fill_in=overlap_fill_map,
                auth_context=mgr_ctx,
            )
        assert commit_count == 0
        assert lock_events == []

        async def _verify_db_unchanged() -> tuple[int, dict[str, bool]]:
            async with bg_factory() as s:
                m3 = await s.get(ActiveScheduleMetadataORM, STACKED_BLOCKS_META_ID)
                m5 = await s.get(ActiveScheduleMetadataORM, EMAIL_SETTINGS_META_ID)
                assert m3 is not None and m5 is not None
                blocks = json.loads(m3.grid_lookup_serialized[PAYLOAD_JSON_KEY])[
                    "blocks"
                ]
                fill_in_db = json.loads(m5.grid_lookup_serialized[PAYLOAD_JSON_KEY])[
                    "driver_fill_in"
                ]
                return len(blocks), fill_in_db

        blk_count, db_fill = hs_mod.run_async(_verify_db_unchanged())
        assert blk_count == 1
        assert db_fill[target_name] is True
        assert db_fill[drivers[1].name] is False
    finally:
        hs_mod.run_async(bg_engine.dispose())


def test_master_board_driver_redaction_preserved_on_today_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ensures today's row highlight on Master Board never leaks other drivers' call-out names in Driver View."""
    res = _make_sample_schedule()
    today_on_callout_day = date(
        2026, 6, 7
    )  # Day 0 where Al (solo) and Bob (2-crew) are called out

    # Unverified Driver View: today's row is highlighted, both call-outs masked
    df_drv = _build_master_dataframe(
        res,
        week_filter=1,
        today=today_on_callout_day,
        is_manager=False,
        verified_driver_name="",
    )
    day0_am = df_drv[
        (df_drv["Date"] == "2026-06-07")
        & (df_drv["Shift Window"].str.contains("Morning"))
    ].iloc[0]
    assert str(day0_am["Day"]).startswith("🟢 TODAY •")
    assert str(day0_am["Van 101"]) == "🚨 CALLED OUT"
    assert "Al" not in str(day0_am["Van 101"])
    assert "Bob" not in str(day0_am["👥 Van 102 (2-Crew)"])

    captured_html: list[str] = []
    monkeypatch.setattr(
        st, "markdown", lambda body, **_kw: captured_html.append(str(body))
    )
    _render_visual_master_board_html(
        res,
        week_filter=1,
        today=today_on_callout_day,
        is_manager=False,
        verified_driver_name="Al",
    )
    assert len(captured_html) == 1
    html_out = captured_html[0]
    assert "today-row today-row-am" in html_out
    assert "today-pill'>TODAY</span>" in html_out
    # PIN-verified Al sees own call-out on today's row, while Bob remains masked
    assert "CALLED OUT: Al" in html_out
    assert "CALLED OUT (Bob)" not in html_out


def test_draft_board_save_event_denies_non_manager_and_degraded_db(
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Draft drag-and-drop save rejects non-managers and locks out while `db_read_error` is active."""
    from src.board_actions import BoardEditAction, BoardSlotRef
    from src.ui.draft_sandbox_tab import _handle_draft_board_save_event
    from src.ui.interactive_board import InteractiveBoardSaveEvent

    errors: list[str] = []
    monkeypatch.setattr(st, "error", lambda msg, **kw: errors.append(str(msg)))

    event = InteractiveBoardSaveEvent(
        event_id=1,
        block_id="2026-06-07",
        version_token=None,
        edits=(
            BoardEditAction(
                kind="move",
                source=BoardSlotRef(day_idx=1, vehicle_id="101", shift_key="Morning"),
                target=BoardSlotRef(day_idx=0, vehicle_id="102", shift_key="Afternoon"),
            ),
        ),
    )

    drv_ctx = AuthContext.driver(
        passcode_version=1,
        driver_name="Al",
        driver_pin_verified=True,
        driver_pin_version=1,
    )
    assert (
        _handle_draft_board_save_event(
            event, auth_context=drv_ctx, expected_saved_at=None
        )
        is False
    )
    assert any("manager" in msg.lower() for msg in errors)

    errors.clear()
    isolated_session_state["db_read_error"] = True
    mgr_ctx = AuthContext.manager("manager@example.com", passcode_version=1)
    assert (
        _handle_draft_board_save_event(
            event, auth_context=mgr_ctx, expected_saved_at=None
        )
        is False
    )
    assert any(
        "read-only" in msg.lower() or "degraded" in msg.lower() for msg in errors
    )


def test_draft_board_save_event_commits_real_db_clears_xlsx_cache_and_reruns(
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Atomic draft drag-and-drop commit updates DB id=2, clears Excel cache, refreshes session, and reruns."""
    import asyncio

    from sqlalchemy.ext.asyncio import (
        AsyncSession,
        async_sessionmaker,
        create_async_engine,
    )

    from src.board_actions import (
        BoardEditAction,
        BoardSlotRef,
        get_draft_schedule_version,
    )
    from src.board_actions import commit_draft_board_edits_db as _real_commit_draft
    from src.database import (
        DRAFT_SANDBOX_META_ID,
        ActiveScheduleMetadataORM,
        Base,
        DriverProfileORM,
        VehicleSpecORM,
    )
    from src.serialization import _serialize_schedule_result
    from src.state_persistence import _decode_meta_payload, _save_draft_bundle_to_db
    from src.ui.board_dialogs import BOARD_FLASH_NOTICE_KEY, board_flash_notice_key
    from src.ui.draft_sandbox_tab import _handle_draft_board_save_event
    from src.ui.interactive_board import InteractiveBoardSaveEvent

    res = _make_sample_schedule()
    mgr_ctx = AuthContext.manager("manager@example.com", passcode_version=1)
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    session_factory = async_sessionmaker(
        engine, expire_on_commit=False, class_=AsyncSession
    )

    async def _seed_draft() -> Any:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with session_factory() as db_sess:
            valid_vids = {v.vehicle_id for v in res.fleet}
            for idx, v in enumerate(res.fleet):
                db_sess.add(VehicleSpecORM.from_domain(v, display_order=idx))
            for idx, d in enumerate(res.driver_profiles):
                db_sess.add(
                    DriverProfileORM.from_domain(
                        d, roster_order=idx, valid_vehicle_ids=valid_vids
                    )
                )
            await db_sess.flush()
            payload = _serialize_schedule_result(res, block_label="Draft Cycle")
            await _save_draft_bundle_to_db(
                payload, auth_context=mgr_ctx, session=db_sess
            )
            await db_sess.commit()
            return await get_draft_schedule_version(
                auth_context=mgr_ctx, session=db_sess
            )

    loop = asyncio.new_event_loop()
    try:
        draft_saved_at = loop.run_until_complete(_seed_draft())

        async def _commit_in_mem(*args: Any, **kwargs: Any) -> Any:
            async with session_factory() as tx_sess:
                out = await _real_commit_draft(*args, session=tx_sess, **kwargs)
                await tx_sess.commit()
                return out

        clear_spy = MagicMock()
        refresh_spy = MagicMock()
        rerun_spy = MagicMock()
        errors: list[str] = []

        monkeypatch.setattr(
            "src.ui.draft_sandbox_tab.commit_draft_board_edits_db", _commit_in_mem
        )
        monkeypatch.setattr(
            "src.ui.draft_sandbox_tab.run_async", loop.run_until_complete
        )
        monkeypatch.setattr(
            "src.ui.draft_sandbox_tab._cached_export_draft_schedule_excel",
            MagicMock(clear=clear_spy),
        )
        monkeypatch.setattr(
            "src.ui.draft_sandbox_tab._refresh_session_cache_from_db", refresh_spy
        )
        monkeypatch.setattr(st, "rerun", rerun_spy)
        monkeypatch.setattr(st, "error", lambda msg, **kw: errors.append(str(msg)))

        event = InteractiveBoardSaveEvent(
            event_id=3,
            block_id=res.cycle_dates.week1_start.isoformat(),
            version_token=draft_saved_at.isoformat(),
            edits=(
                BoardEditAction(
                    kind="move",
                    source=BoardSlotRef(
                        day_idx=1, vehicle_id="101", shift_key="Morning"
                    ),
                    target=BoardSlotRef(
                        day_idx=2, vehicle_id="101", shift_key="Morning"
                    ),
                ),
            ),
        )

        ok = _handle_draft_board_save_event(
            event,
            auth_context=mgr_ctx,
            expected_saved_at=draft_saved_at,
        )
        assert ok is True
        assert not errors
        clear_spy.assert_called_once()
        refresh_spy.assert_called_once()
        rerun_spy.assert_called_once()
        assert board_flash_notice_key("draft_sandbox") in isolated_session_state
        assert BOARD_FLASH_NOTICE_KEY not in isolated_session_state

        async def _check_db() -> dict[str, Any]:
            async with session_factory() as s:
                row = await s.get(ActiveScheduleMetadataORM, DRAFT_SANDBOX_META_ID)
                decoded = _decode_meta_payload(row)
                assert decoded is not None
                return decoded

        decoded_after = loop.run_until_complete(_check_db())
        assert decoded_after["grid_lookup_serialized"]["2|101|Morning"] == "Alex"
        assert (
            decoded_after["grid_lookup_serialized"]["1|101|Morning"] == OPEN_SHIFT_LABEL
        )
    finally:
        loop.run_until_complete(engine.dispose())
        loop.close()


def test_draft_board_save_event_surfaces_conflict_and_reloads_without_overwriting(
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Task 16 (High #1 / High #4): Two-pass Streamlit rerun test through `_render_draft_sandbox_tab`
    and real `render_interactive_board` `event_id` deduplication. Pass 1 catches a real-DB
    `BoardConflictError` with zero overwrites; Pass 2 deduplicates the component event yet still
    renders and triggers `"🔄 Reload Latest Draft"`, refreshing session state and clearing the banner.
    """
    import asyncio
    from datetime import timedelta

    from sqlalchemy.ext.asyncio import (
        AsyncSession,
        async_sessionmaker,
        create_async_engine,
    )

    from src.board_actions import (
        BoardEditAction,
        BoardSlotRef,
        get_draft_schedule_version,
    )
    from src.board_actions import commit_draft_board_edits_db as _real_commit_draft
    from src.database import (
        DRAFT_SANDBOX_META_ID,
        ActiveScheduleMetadataORM,
        Base,
        DriverProfileORM,
        VehicleSpecORM,
    )
    from src.serialization import _serialize_schedule_result
    from src.state_persistence import (
        _decode_meta_payload,
        _load_extended_state_from_db,
        _save_draft_bundle_to_db,
    )
    from src.ui import draft_sandbox_tab as draft_mod

    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "mgr@example.com")
    monkeypatch.setenv("MANAGER_PIN", "654321")

    res = _make_sample_schedule()
    mgr_ctx = AuthContext.manager("mgr@example.com", passcode_version=1)
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    session_factory = async_sessionmaker(
        engine, expire_on_commit=False, class_=AsyncSession
    )

    async def _seed_and_advance() -> tuple[dict[str, Any], str, dict[str, Any], str]:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with session_factory() as db_sess:
            valid_vids = {v.vehicle_id for v in res.fleet}
            for idx, v in enumerate(res.fleet):
                db_sess.add(VehicleSpecORM.from_domain(v, display_order=idx))
            for idx, d in enumerate(res.driver_profiles):
                db_sess.add(
                    DriverProfileORM.from_domain(
                        d, roster_order=idx, valid_vehicle_ids=valid_vids
                    )
                )
            await db_sess.flush()
            payload = _serialize_schedule_result(res, block_label="Draft Cycle")
            await _save_draft_bundle_to_db(
                payload, auth_context=mgr_ctx, session=db_sess
            )
            await db_sess.commit()

        async with session_factory() as sess_a:
            t1_draft, _, _, t1_bundle = await _load_extended_state_from_db(
                auth_context=mgr_ctx, session=sess_a
            )
            t1_ver = await get_draft_schedule_version(
                auth_context=mgr_ctx, session=sess_a
            )
            assert t1_draft is not None and t1_ver is not None

        async with session_factory() as sess_b:
            await _real_commit_draft(
                [
                    BoardEditAction(
                        kind="move",
                        source=BoardSlotRef(
                            day_idx=1, vehicle_id="101", shift_key="Morning"
                        ),
                        target=BoardSlotRef(
                            day_idx=2, vehicle_id="101", shift_key="Morning"
                        ),
                    )
                ],
                auth_context=mgr_ctx,
                expected_saved_at=t1_ver,
                session=sess_b,
            )
            row = await sess_b.get(ActiveScheduleMetadataORM, DRAFT_SANDBOX_META_ID)
            assert row is not None
            row.saved_at = t1_ver + timedelta(seconds=30)
            await sess_b.commit()

        async with session_factory() as sess_c:
            t2_draft, _, _, t2_bundle = await _load_extended_state_from_db(
                auth_context=mgr_ctx, session=sess_c
            )
            assert t2_draft is not None
            return (
                t1_draft,
                str(t1_bundle["__draft_schedule_saved_at__"]),
                t2_draft,
                str(t2_bundle["__draft_schedule_saved_at__"]),
            )

    loop = asyncio.new_event_loop()
    try:
        t1_draft, t1_token, t2_draft, t2_token = loop.run_until_complete(
            _seed_and_advance()
        )
        assert t1_token != t2_token

        isolated_session_state[SESSION_MANAGER_EMAIL_KEY] = "mgr@example.com"
        isolated_session_state["schedule_result"] = res
        isolated_session_state["fleet"] = res.fleet
        isolated_session_state["drivers"] = res.driver_profiles
        isolated_session_state["stacked_blocks_raw"] = []
        isolated_session_state["draft_payload"] = t1_draft
        isolated_session_state["_draft_schedule_saved_at"] = t1_token
        isolated_session_state["db_read_error"] = False

        recorded = _install_draft_fake_widgets(monkeypatch)
        rerun_spy = MagicMock()
        monkeypatch.setattr(st, "rerun", rerun_spy)
        monkeypatch.setattr(st, "expander", lambda *_a, **_kw: _DummyDraftCtx())
        monkeypatch.setattr(st, "radio", lambda _l, options, **_kw: options[0])
        monkeypatch.setattr(
            draft_mod, "_render_published_blocks_manager_card", lambda **_kw: None
        )
        monkeypatch.setattr(
            draft_mod, "_render_draft_comparison_section", lambda *_a, **_kw: None
        )
        monkeypatch.setattr(
            draft_mod,
            "_render_individual_driver_schedule_view",
            lambda *_a, **_kw: None,
        )
        monkeypatch.setattr(
            draft_mod, "_cached_export_draft_schedule_excel", lambda *_a, **_kw: b"xlsx"
        )

        async def _commit_in_mem(*args: Any, **kwargs: Any) -> Any:
            async with session_factory() as tx_sess:
                out = await _real_commit_draft(*args, session=tx_sess, **kwargs)
                await tx_sess.commit()
                return out

        refresh_calls: list[str] = []

        def _fake_refresh() -> None:
            refresh_calls.append("refreshed")
            isolated_session_state["draft_payload"] = t2_draft
            isolated_session_state["_draft_schedule_saved_at"] = t2_token

        monkeypatch.setattr(draft_mod, "commit_draft_board_edits_db", _commit_in_mem)
        monkeypatch.setattr(draft_mod, "_refresh_session_cache_from_db", _fake_refresh)
        monkeypatch.setattr(draft_mod, "run_async", loop.run_until_complete)

        # Stub only the low-level Streamlit iframe bridge so real `render_interactive_board`
        # deduplicates `event_id=42` on Pass 2 just like real Streamlit reruns.
        raw_save_event = {
            "event_id": 42,
            "type": "save_edits",
            "block_id": res.cycle_dates.week1_start.isoformat(),
            "version_token": t1_token,
            "edits": [
                {
                    "kind": "open",
                    "target": {
                        "day_idx": 1,
                        "vehicle_id": "101",
                        "shift_key": "Morning",
                    },
                }
            ],
        }
        monkeypatch.setattr(
            "src.ui.interactive_board.get_interactive_board_component",
            lambda **kw: lambda **call_kw: raw_save_event,
        )

        # Pass 1: Stale draft save triggers real BoardConflictError -> conflict banner + reload button rendered
        _render_draft_sandbox_tab(is_manager=True)
        assert any("conflict" in msg.lower() for msg in recorded["errors"])
        assert any(
            btn["key"] == "draft_board_conflict_reload_btn"
            for btn in recorded["buttons"]
        )
        assert refresh_calls == []
        rerun_spy.assert_not_called()

        # Pass 2: Manager clicks Reload Latest Draft -> render_interactive_board deduplicates event_id=42,
        # yet top-level conflict banner still renders the button, reloads DB, and reruns.
        recorded_p2 = _install_draft_fake_widgets(
            monkeypatch,
            button_clicks={"draft_board_conflict_reload_btn": True},
        )
        monkeypatch.setattr(st, "rerun", rerun_spy)
        monkeypatch.setattr(st, "expander", lambda *_a, **_kw: _DummyDraftCtx())
        monkeypatch.setattr(st, "radio", lambda _l, options, **_kw: options[0])
        _render_draft_sandbox_tab(is_manager=True)
        assert any("conflict" in msg.lower() for msg in recorded_p2["errors"])
        assert refresh_calls == ["refreshed"]
        assert isolated_session_state["_draft_schedule_saved_at"] == t2_token
        rerun_spy.assert_called_once()

        # Pass 3: After reload rerun, conflict banner is gone and DB still holds Manager B's T2 write
        recorded_p3 = _install_draft_fake_widgets(monkeypatch)
        monkeypatch.setattr(st, "rerun", rerun_spy)
        monkeypatch.setattr(st, "expander", lambda *_a, **_kw: _DummyDraftCtx())
        monkeypatch.setattr(st, "radio", lambda _l, options, **_kw: options[0])
        _render_draft_sandbox_tab(is_manager=True)
        assert not recorded_p3["errors"]

        async def _verify_t2_intact() -> dict[str, Any]:
            async with session_factory() as verify_sess:
                row = await verify_sess.get(
                    ActiveScheduleMetadataORM, DRAFT_SANDBOX_META_ID
                )
                decoded = _decode_meta_payload(row)
                assert decoded is not None
                return decoded

        decoded_after = loop.run_until_complete(_verify_t2_intact())
        assert decoded_after["grid_lookup_serialized"]["2|101|Morning"] == "Alex"
        assert (
            decoded_after["grid_lookup_serialized"]["1|101|Morning"] == OPEN_SHIFT_LABEL
        )
    finally:
        loop.run_until_complete(engine.dispose())
        loop.close()


def test_draft_sandbox_tab_wires_manager_draft_edit_and_legacy_expander() -> None:
    """Static seam check: draft_sandbox_tab passes manager_draft_edit and wraps legacy editor in expander."""
    import ast
    from pathlib import Path

    src_text = Path("src/ui/draft_sandbox_tab.py").read_text(encoding="utf-8")
    tree = ast.parse(src_text)
    found_draft_mode = False
    found_legacy_expander = False
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_render_master_schedule_section"
        ):
            for kw in node.keywords:
                if (
                    kw.arg == "board_mode"
                    and isinstance(kw.value, ast.Constant)
                    and kw.value.value == "manager_draft_edit"
                ):
                    found_draft_mode = True
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "expander"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and "Legacy" in str(node.args[0].value)
        ):
            found_legacy_expander = True

    assert found_draft_mode is True
    assert found_legacy_expander is True


def test_draft_board_save_event_prefers_event_version_token_and_fails_closed(
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 14: `_handle_draft_board_save_event` prefers `event.version_token` over `expected_saved_at` and fails closed on missing/malformed tokens."""
    from datetime import UTC, datetime

    from src.board_actions import BoardEditAction, BoardSlotRef
    from src.ui.draft_sandbox_tab import (
        _handle_draft_board_save_event,
        _render_draft_board_conflict_banner,
    )
    from src.ui.interactive_board import InteractiveBoardSaveEvent

    t1 = datetime(2026, 7, 5, 10, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 7, 5, 11, 0, 0, tzinfo=UTC)
    mgr_ctx = AuthContext.manager("manager@example.com", passcode_version=1)
    edit = BoardEditAction(
        kind="open",
        target=BoardSlotRef(day_idx=1, vehicle_id="101", shift_key="Morning"),
    )

    seen_expected: list[datetime | None] = []
    errors: list[str] = []

    async def _capture_commit(*args: Any, **kwargs: Any) -> Any:
        seen_expected.append(kwargs.get("expected_saved_at"))
        from src.board_actions import BoardConflictError

        raise BoardConflictError("Draft schedule was modified in another session.")

    def _run_coro(coro: Any) -> Any:
        import asyncio

        return asyncio.run(coro)

    monkeypatch.setattr(
        "src.ui.draft_sandbox_tab.commit_draft_board_edits_db", _capture_commit
    )
    monkeypatch.setattr("src.ui.draft_sandbox_tab.run_async", _run_coro)
    monkeypatch.setattr(st, "error", lambda msg, **kw: errors.append(str(msg)))
    monkeypatch.setattr(st, "button", lambda *a, **kw: False)

    # 1. Prefers event.version_token (T1) even when expected_saved_at is newer (T2)
    ev_stale = InteractiveBoardSaveEvent(
        event_id=11,
        block_id="2026-06-07",
        version_token=t1.isoformat(),
        edits=(edit,),
    )
    assert (
        _handle_draft_board_save_event(
            ev_stale, auth_context=mgr_ctx, expected_saved_at=t2
        )
        is False
    )
    assert seen_expected == [t1]

    # 2. Malformed event.version_token fails closed without invoking commit
    seen_expected.clear()
    errors.clear()
    ev_bad = InteractiveBoardSaveEvent(
        event_id=12,
        block_id="2026-06-07",
        version_token="not-an-iso-timestamp",
        edits=(edit,),
    )
    assert (
        _handle_draft_board_save_event(
            ev_bad, auth_context=mgr_ctx, expected_saved_at=t2
        )
        is False
    )
    _render_draft_board_conflict_banner(current_token=t2.isoformat())
    assert seen_expected == []
    assert any("conflict" in msg.lower() or "token" in msg.lower() for msg in errors)

    # 3. Missing both event.version_token and expected_saved_at fails closed without invoking commit
    seen_expected.clear()
    errors.clear()
    ev_missing = InteractiveBoardSaveEvent(
        event_id=13,
        block_id="2026-06-07",
        version_token=None,
        edits=(edit,),
    )
    assert (
        _handle_draft_board_save_event(
            ev_missing, auth_context=mgr_ctx, expected_saved_at=None
        )
        is False
    )
    _render_draft_board_conflict_banner(current_token=None)
    assert seen_expected == []
    assert any("conflict" in msg.lower() or "token" in msg.lower() for msg in errors)


def test_draft_sandbox_tab_rejects_concurrent_draft_write_with_real_db_conflict(
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Task 14 (Blocking #1 / High #4): Full tab-to-DB real-seam test verifying that when
    Manager B concurrently saves Draft `id=2` (`T1 -> T2`), Manager A's stale `T1` tab
    still binds `versionToken=T1` and fails closed with `BoardConflictError` and zero writes.
    """
    import asyncio
    from datetime import timedelta

    from sqlalchemy.ext.asyncio import (
        AsyncSession,
        async_sessionmaker,
        create_async_engine,
    )

    from src.board_actions import (
        BoardEditAction,
        BoardSlotRef,
        get_draft_schedule_version,
    )
    from src.board_actions import commit_draft_board_edits_db as _real_commit_draft
    from src.database import (
        DRAFT_SANDBOX_META_ID,
        ActiveScheduleMetadataORM,
        Base,
        DriverProfileORM,
        VehicleSpecORM,
    )
    from src.serialization import _serialize_schedule_result
    from src.state_persistence import (
        _decode_meta_payload,
        _load_extended_state_from_db,
        _save_draft_bundle_to_db,
    )
    from src.ui import draft_sandbox_tab as draft_mod
    from src.ui.interactive_board import InteractiveBoardSaveEvent

    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "mgr@example.com")
    monkeypatch.setenv("MANAGER_PIN", "654321")

    res = _make_sample_schedule()
    mgr_ctx = AuthContext.manager("mgr@example.com", passcode_version=1)
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    session_factory = async_sessionmaker(
        engine, expire_on_commit=False, class_=AsyncSession
    )

    async def _seed_and_concurrent_update() -> tuple[
        dict[str, Any], str | None, Any, Any
    ]:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with session_factory() as db_sess:
            valid_vids = {v.vehicle_id for v in res.fleet}
            for idx, v in enumerate(res.fleet):
                db_sess.add(VehicleSpecORM.from_domain(v, display_order=idx))
            for idx, d in enumerate(res.driver_profiles):
                db_sess.add(
                    DriverProfileORM.from_domain(
                        d, roster_order=idx, valid_vehicle_ids=valid_vids
                    )
                )
            await db_sess.flush()
            payload = _serialize_schedule_result(res, block_label="Draft Cycle")
            await _save_draft_bundle_to_db(
                payload, auth_context=mgr_ctx, session=db_sess
            )
            await db_sess.commit()

        # Manager A hydrates snapshot T1 from DB
        async with session_factory() as sess_a:
            t1_draft, _, _, t1_bundle = await _load_extended_state_from_db(
                auth_context=mgr_ctx, session=sess_a
            )
            t1_ver = await get_draft_schedule_version(
                auth_context=mgr_ctx, session=sess_a
            )
            assert t1_draft is not None
            assert t1_ver is not None

        # Manager B concurrently modifies Draft id=2 -> T2 (moves Alex day 1 -> day 2)
        async with session_factory() as sess_b:
            await _real_commit_draft(
                [
                    BoardEditAction(
                        kind="move",
                        source=BoardSlotRef(
                            day_idx=1, vehicle_id="101", shift_key="Morning"
                        ),
                        target=BoardSlotRef(
                            day_idx=2, vehicle_id="101", shift_key="Morning"
                        ),
                    )
                ],
                auth_context=mgr_ctx,
                expected_saved_at=t1_ver,
                session=sess_b,
            )
            row = await sess_b.get(ActiveScheduleMetadataORM, DRAFT_SANDBOX_META_ID)
            assert row is not None
            row.saved_at = t1_ver + timedelta(seconds=30)
            await sess_b.commit()
            t2_ver = await get_draft_schedule_version(
                auth_context=mgr_ctx, session=sess_b
            )
            assert t2_ver is not None and t2_ver != t1_ver

        return t1_draft, t1_bundle.get("__draft_schedule_saved_at__"), t1_ver, t2_ver

    loop = asyncio.new_event_loop()
    try:
        t1_draft, t1_hydrated_token, t1_ver, t2_ver = loop.run_until_complete(
            _seed_and_concurrent_update()
        )
        assert t1_hydrated_token == t1_ver.isoformat()

        isolated_session_state[SESSION_MANAGER_EMAIL_KEY] = "mgr@example.com"
        isolated_session_state["schedule_result"] = res
        isolated_session_state["fleet"] = res.fleet
        isolated_session_state["drivers"] = res.driver_profiles
        isolated_session_state["stacked_blocks_raw"] = []
        isolated_session_state["draft_payload"] = t1_draft
        isolated_session_state["_draft_schedule_saved_at"] = t1_hydrated_token
        isolated_session_state["db_read_error"] = False

        recorded = _install_draft_fake_widgets(monkeypatch)
        monkeypatch.setattr(st, "expander", lambda *_a, **_kw: _DummyDraftCtx())
        monkeypatch.setattr(st, "radio", lambda _l, options, **_kw: options[0])
        monkeypatch.setattr(
            draft_mod, "_render_published_blocks_manager_card", lambda **_kw: None
        )
        monkeypatch.setattr(
            draft_mod, "_render_draft_comparison_section", lambda *_a, **_kw: None
        )
        monkeypatch.setattr(
            draft_mod,
            "_render_individual_driver_schedule_view",
            lambda *_a, **_kw: None,
        )
        monkeypatch.setattr(
            draft_mod, "_cached_export_draft_schedule_excel", lambda *_a, **_kw: b"xlsx"
        )

        async def _commit_in_mem(*args: Any, **kwargs: Any) -> Any:
            async with session_factory() as tx_sess:
                out = await _real_commit_draft(*args, session=tx_sess, **kwargs)
                await tx_sess.commit()
                return out

        async def _probe_in_mem(*args: Any, **kwargs: Any) -> Any:
            async with session_factory() as read_sess:
                return await get_draft_schedule_version(
                    *args, session=read_sess, **kwargs
                )

        monkeypatch.setattr(draft_mod, "commit_draft_board_edits_db", _commit_in_mem)
        if hasattr(draft_mod, "get_draft_schedule_version"):
            monkeypatch.setattr(draft_mod, "get_draft_schedule_version", _probe_in_mem)
        monkeypatch.setattr(draft_mod, "run_async", loop.run_until_complete)

        captured_payloads: list[dict[str, Any]] = []

        def _fake_render_board(payload: dict[str, Any], **_kw: Any) -> Any:
            captured_payloads.append(payload)
            return InteractiveBoardSaveEvent(
                event_id=99,
                block_id=str(payload["blockId"]),
                version_token=payload.get("versionToken"),
                edits=(
                    BoardEditAction(
                        kind="open",
                        target=BoardSlotRef(
                            day_idx=1, vehicle_id="101", shift_key="Morning"
                        ),
                    ),
                ),
            )

        monkeypatch.setattr(
            "src.ui.master_board.render_interactive_board", _fake_render_board
        )

        _render_draft_sandbox_tab(is_manager=True)

        assert len(captured_payloads) == 1
        assert captured_payloads[0]["versionToken"] == t1_ver.isoformat()
        assert any("conflict" in msg.lower() for msg in recorded["errors"])

        # Verify Manager B's T2 write is completely untouched in PostgreSQL (zero partial writes)
        async def _verify_db_untouched() -> tuple[dict[str, Any], Any]:
            async with session_factory() as verify_sess:
                row = await verify_sess.get(
                    ActiveScheduleMetadataORM, DRAFT_SANDBOX_META_ID
                )
                decoded = _decode_meta_payload(row)
                ver = await get_draft_schedule_version(
                    auth_context=mgr_ctx, session=verify_sess
                )
                assert decoded is not None
                return decoded, ver

        decoded_after, ver_after = loop.run_until_complete(_verify_db_untouched())
        assert ver_after == t2_ver
        assert decoded_after["grid_lookup_serialized"]["2|101|Morning"] == "Alex"
        assert (
            decoded_after["grid_lookup_serialized"]["1|101|Morning"] == OPEN_SHIFT_LABEL
        )
    finally:
        loop.run_until_complete(engine.dispose())
        loop.close()


# ---------------------------------------------------------------------------
# Task 17: Draft Sandbox Hard Floor, Rank Previews & A/B Solve Toggle
# ---------------------------------------------------------------------------


def test_draft_sandbox_hard_floor_save_clamping_and_rank_preview_columns(
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 17: Draft Sandbox exposes editable Hard Floor (clamped <= min_wkly, never reset to 2) and read-only rank preview columns with graceful '—' fallback."""
    import asyncio
    from contextlib import asynccontextmanager

    from sqlalchemy.ext.asyncio import (
        AsyncSession,
        async_sessionmaker,
        create_async_engine,
    )

    import src.schedule_manager as sm_mod
    from src.database import (
        Base,
        DriverProfileORM,
        VehicleSpecORM,
    )
    from src.ranking_store import (
        get_ranking_policy,
        upsert_driver_rank_override,
    )
    from src.serialization import (
        _deserialize_schedule_result,
        _serialize_schedule_result,
    )
    from src.ui import draft_sandbox_tab as draft_mod

    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "mgr@example.com")
    monkeypatch.setenv("MANAGER_PIN", "654321")

    col_cfg = _build_draft_driver_editor_column_config()
    assert "Hard Floor" in col_cfg

    mgr_ctx = AuthContext.manager("mgr@example.com", passcode_version=1)
    primary_res = _make_sample_schedule()
    draft_res = _make_sample_schedule()
    draft_res.driver_profiles[1].hard_min_wkly = 1  # Non-default must survive

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    session_factory = async_sessionmaker(
        engine, expire_on_commit=False, class_=AsyncSession
    )

    @asynccontextmanager
    async def _db_ctx():
        async with session_factory() as sess:
            yield sess

    async def _noop_init() -> None:
        return None

    async def _seed_db() -> None:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with session_factory() as sess:
            valid_vids = {v.vehicle_id for v in draft_res.fleet}
            for idx, v in enumerate(draft_res.fleet):
                sess.add(VehicleSpecORM.from_domain(v, display_order=idx))
            for idx, d in enumerate(draft_res.driver_profiles):
                sess.add(
                    DriverProfileORM.from_domain(
                        d, roster_order=idx, valid_vehicle_ids=valid_vids
                    )
                )
            await sess.flush()
            await get_ranking_policy(
                auth_context=mgr_ctx, session=sess, seed_if_missing=True
            )
            await upsert_driver_rank_override(
                "Al",
                1,
                "Senior lead",
                auth_context=mgr_ctx,
                session=sess,
            )
            await sess.commit()

    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(_seed_db())
        monkeypatch.setattr(sm_mod, "get_db_session", _db_ctx)
        monkeypatch.setattr(sm_mod, "init_db", _noop_init)
        monkeypatch.setattr(draft_mod, "run_async", loop.run_until_complete)

        isolated_session_state[SESSION_MANAGER_EMAIL_KEY] = "mgr@example.com"
        isolated_session_state["schedule_result"] = primary_res
        isolated_session_state["fleet"] = draft_res.fleet
        isolated_session_state["drivers"] = draft_res.driver_profiles
        isolated_session_state["stacked_blocks_raw"] = []
        isolated_session_state["draft_payload"] = _serialize_schedule_result(
            draft_res, block_label="Draft Rank Preview"
        )
        isolated_session_state["db_read_error"] = False

        _install_draft_fake_widgets(
            monkeypatch, button_clicks={"btn_save_draft_params_only": True}
        )
        captured_editors: dict[str, tuple[pd.DataFrame, list[str]]] = {}

        def _fake_editor(df: pd.DataFrame, **kw: Any) -> pd.DataFrame:
            key = str(kw.get("key", ""))
            disabled_cols = list(kw.get("disabled") or [])
            captured_editors[key] = (df.copy(), disabled_cols)
            out = df.copy()
            if key == "draft_drivers_editor":
                out.loc[out["Driver Name"] == "Al", "Hard Floor"] = (
                    5  # > min_wkly (3) -> 3
                )
                out.loc[out["Driver Name"] == "Alex", "Hard Floor"] = (
                    1  # preserved as 1
                )
                out.loc[out["Driver Name"] == "Bob", "Hard Floor"] = -2  # < 0 -> 0
            return out

        monkeypatch.setattr(st, "data_editor", _fake_editor)
        monkeypatch.setattr(
            draft_mod, "_render_published_blocks_manager_card", lambda **_kw: None
        )
        monkeypatch.setattr(
            draft_mod, "_render_draft_comparison_section", lambda *_a, **_kw: None
        )
        monkeypatch.setattr(
            draft_mod, "_render_master_schedule_section", lambda *_a, **_kw: None
        )
        monkeypatch.setattr(
            draft_mod,
            "_render_individual_driver_schedule_view",
            lambda *_a, **_kw: None,
        )
        monkeypatch.setattr(
            draft_mod, "_cached_export_draft_schedule_excel", lambda *_a, **_kw: b"xlsx"
        )
        monkeypatch.setattr(
            draft_mod, "_refresh_session_cache_from_db", lambda **_kw: None
        )

        saved_payloads: list[dict[str, Any]] = []

        async def _capture_save(payload: dict[str, Any] | None, **_kw: Any) -> None:
            if payload is not None:
                saved_payloads.append(payload)

        monkeypatch.setattr(draft_mod, "_save_draft_bundle_to_db", _capture_save)

        _render_draft_sandbox_tab(is_manager=True)

        assert "draft_drivers_editor" in captured_editors
        drv_df, disabled_cols = captured_editors["draft_drivers_editor"]
        for col in (
            "Shift Rank",
            "Tier",
            "Performance Score",
            "Eff Min–Max",
            "Hard Floor",
        ):
            assert col in drv_df.columns
        for ro_col in ("Shift Rank", "Tier", "Performance Score", "Eff Min–Max"):
            assert ro_col in disabled_cols
        assert "Hard Floor" not in disabled_cols

        al_row = drv_df[drv_df["Driver Name"] == "Al"].iloc[0]
        assert str(al_row["Shift Rank"]).startswith("#1")
        assert "📌" in str(al_row["Shift Rank"])
        assert str(al_row["Tier"]).startswith("Tier ")
        assert "–" in str(al_row["Eff Min–Max"])

        assert len(saved_payloads) == 1
        saved_res = _deserialize_schedule_result(saved_payloads[0])
        hard_by_name = {d.name: d.hard_min_wkly for d in saved_res.driver_profiles}
        assert hard_by_name["Al"] == 3
        assert hard_by_name["Alex"] == 1
        assert hard_by_name["Bob"] == 0

        # Graceful degradation when DB is degraded -> preview columns show "—"
        isolated_session_state["db_read_error"] = True
        captured_editors.clear()
        _install_draft_fake_widgets(monkeypatch)
        monkeypatch.setattr(st, "data_editor", _fake_editor)
        _render_draft_sandbox_tab(is_manager=True)
        degraded_df, _ = captured_editors["draft_drivers_editor"]
        assert set(degraded_df["Shift Rank"]) == {"—"}
        assert set(degraded_df["Tier"]) == {"—"}
        assert set(degraded_df["Performance Score"]) == {"—"}
        assert set(degraded_df["Eff Min–Max"]) == {"—"}
    finally:
        loop.run_until_complete(engine.dispose())
        loop.close()


def test_draft_sandbox_rank_priority_ab_solve_toggle_and_policy_precedence(
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 17: Draft Rank-Prioritized toggle passes live DB ranking_snapshots when ON (respecting D-013c policy.enabled) and None when OFF."""
    import asyncio
    from contextlib import asynccontextmanager

    from sqlalchemy.ext.asyncio import (
        AsyncSession,
        async_sessionmaker,
        create_async_engine,
    )

    import src.schedule_manager as sm_mod
    from src.database import (
        Base,
        DriverProfileORM,
        VehicleSpecORM,
    )
    from src.ranking_store import (
        get_ranking_policy,
        update_ranking_policy,
        upsert_driver_rank_override,
    )
    from src.serialization import (
        _deserialize_schedule_result,
        _serialize_schedule_result,
    )
    from src.solver import FleetScheduleSolver as RealFleetScheduleSolver
    from src.ui import draft_sandbox_tab as draft_mod

    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "mgr@example.com")
    monkeypatch.setenv("MANAGER_PIN", "654321")

    mgr_ctx = AuthContext.manager("mgr@example.com", passcode_version=1)
    primary_res = _make_sample_schedule()
    draft_res = _make_sample_schedule()
    draft_res.driver_profiles[
        1
    ].hard_min_wkly = 1  # Non-default preserved across solves
    draft_res.config.time_limit_seconds = 3.0

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    session_factory = async_sessionmaker(
        engine, expire_on_commit=False, class_=AsyncSession
    )

    @asynccontextmanager
    async def _db_ctx():
        async with session_factory() as sess:
            yield sess

    async def _noop_init() -> None:
        return None

    async def _seed_db() -> None:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with session_factory() as sess:
            valid_vids = {v.vehicle_id for v in draft_res.fleet}
            for idx, v in enumerate(draft_res.fleet):
                sess.add(VehicleSpecORM.from_domain(v, display_order=idx))
            for idx, d in enumerate(draft_res.driver_profiles):
                sess.add(
                    DriverProfileORM.from_domain(
                        d, roster_order=idx, valid_vehicle_ids=valid_vids
                    )
                )
            await sess.flush()
            await get_ranking_policy(
                auth_context=mgr_ctx, session=sess, seed_if_missing=True
            )
            await upsert_driver_rank_override(
                "Al",
                1,
                "Senior lead",
                auth_context=mgr_ctx,
                session=sess,
            )
            await sess.commit()

    async def _set_policy_enabled(enabled: bool) -> None:
        from dataclasses import replace

        async with session_factory() as sess:
            cur = await get_ranking_policy(
                auth_context=mgr_ctx, session=sess, seed_if_missing=True
            )
            await update_ranking_policy(
                replace(cur, enabled=enabled), auth_context=mgr_ctx, session=sess
            )
            await sess.commit()

    solver_calls: list[dict[str, Any]] = []

    class _SpyRealSolver(RealFleetScheduleSolver):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            solver_calls.append(
                {
                    "ranking_snapshots": kwargs.get("ranking_snapshots"),
                    "use_rank_priority_mode": kwargs["config"].use_rank_priority_mode,
                    "hard_mins": {d.name: d.hard_min_wkly for d in kwargs["drivers"]},
                }
            )
            super().__init__(*args, **kwargs)

    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(_seed_db())
        monkeypatch.setattr(sm_mod, "get_db_session", _db_ctx)
        monkeypatch.setattr(sm_mod, "init_db", _noop_init)
        monkeypatch.setattr(draft_mod, "run_async", loop.run_until_complete)
        monkeypatch.setattr(draft_mod, "FleetScheduleSolver", _SpyRealSolver)

        isolated_session_state[SESSION_MANAGER_EMAIL_KEY] = "mgr@example.com"
        isolated_session_state["schedule_result"] = primary_res
        isolated_session_state["fleet"] = draft_res.fleet
        isolated_session_state["drivers"] = draft_res.driver_profiles
        isolated_session_state["stacked_blocks_raw"] = []
        isolated_session_state["draft_payload"] = _serialize_schedule_result(
            draft_res, block_label="Draft A/B"
        )
        isolated_session_state["db_read_error"] = False

        monkeypatch.setattr(
            draft_mod, "_render_published_blocks_manager_card", lambda **_kw: None
        )
        monkeypatch.setattr(
            draft_mod, "_render_draft_comparison_section", lambda *_a, **_kw: None
        )
        monkeypatch.setattr(
            draft_mod, "_render_master_schedule_section", lambda *_a, **_kw: None
        )
        monkeypatch.setattr(
            draft_mod,
            "_render_individual_driver_schedule_view",
            lambda *_a, **_kw: None,
        )
        monkeypatch.setattr(
            draft_mod, "_cached_export_draft_schedule_excel", lambda *_a, **_kw: b"xlsx"
        )
        monkeypatch.setattr(
            draft_mod, "_refresh_session_cache_from_db", lambda **_kw: None
        )

        saved_payloads: list[dict[str, Any]] = []

        async def _capture_save(payload: dict[str, Any] | None, **_kw: Any) -> None:
            if payload is not None:
                saved_payloads.append(payload)

        monkeypatch.setattr(draft_mod, "_save_draft_bundle_to_db", _capture_save)

        def _run_solve_with_toggle(*, rank_toggle: bool) -> dict[str, Any]:
            solver_calls.clear()
            saved_payloads.clear()
            seen_checkbox_keys: list[str] = []
            _install_draft_fake_widgets(
                monkeypatch, button_clicks={"btn_solve_draft_cp_sat": True}
            )

            def _fake_checkbox(_label: str, value: bool = False, **kw: Any) -> bool:
                k = str(kw.get("key") or "")
                seen_checkbox_keys.append(k)
                if k == "draft_use_rank_priority_chk":
                    return rank_toggle
                return value

            monkeypatch.setattr(st, "checkbox", _fake_checkbox)
            _render_draft_sandbox_tab(is_manager=True)
            assert "draft_use_rank_priority_chk" in seen_checkbox_keys
            assert len(solver_calls) == 1
            assert len(saved_payloads) == 1
            return {
                "call": solver_calls[0],
                "saved_res": _deserialize_schedule_result(saved_payloads[0]),
            }

        # 1. Toggle ON + policy.enabled=True -> live snapshots passed to real solver
        res_on = _run_solve_with_toggle(rank_toggle=True)
        assert res_on["call"]["use_rank_priority_mode"] is True
        assert res_on["call"]["ranking_snapshots"] is not None
        assert "Al" in res_on["call"]["ranking_snapshots"]
        assert res_on["call"]["ranking_snapshots"]["Al"].final_shift_rank == 1
        assert res_on["call"]["hard_mins"]["Alex"] == 1
        assert res_on["saved_res"].config.use_rank_priority_mode is True

        # 2. Toggle OFF + policy.enabled=True -> None passed (Legacy A/B mode)
        res_off = _run_solve_with_toggle(rank_toggle=False)
        assert res_off["call"]["use_rank_priority_mode"] is False
        assert res_off["call"]["ranking_snapshots"] is None
        assert res_off["call"]["hard_mins"]["Alex"] == 1
        assert res_off["saved_res"].config.use_rank_priority_mode is False

        # 3. Toggle ON + policy.enabled=False -> D-013c returns None (policy gates solve)
        loop.run_until_complete(_set_policy_enabled(False))
        res_pol_off = _run_solve_with_toggle(rank_toggle=True)
        assert res_pol_off["call"]["use_rank_priority_mode"] is True
        assert res_pol_off["call"]["ranking_snapshots"] is None
        assert res_pol_off["call"]["hard_mins"]["Alex"] == 1
    finally:
        loop.run_until_complete(engine.dispose())
        loop.close()


def test_draft_sandbox_preview_passes_cycle_dates_for_non_sunday_mid_cycle_freeze(
    monkeypatch: pytest.MonkeyPatch,
    isolated_session_state: Any,
) -> None:
    """Draft Sandbox scaled target preview must pass `cycle_dates` so non-Sunday mid-cycle freezes match the actual CP-SAT solver."""
    import pandas as pd

    from src.auth import SESSION_MANAGER_EMAIL_KEY
    from src.ranking_engine import evaluate_driver_rankings
    from src.serialization import _serialize_schedule_result
    from src.ui import draft_sandbox_tab as draft_mod

    cd_wed = CycleDateConfig(week1_start=date(2026, 10, 28), cycle_length_days=14)
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1)
    ]
    drivers = [
        DriverProfile(
            name="WkDrv",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=3,
            min_wkly=2,
            max_wkly=4,
            hard_min_wkly=2,
            target_2wk=6,
            target_w1=3,
            target_w2=3,
            available_weekdays=[3, 4, 5],
        ),
        DriverProfile(
            name="AllDrv",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=2,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            available_weekdays=[0, 1, 2, 3, 4, 5, 6],
        ),
        DriverProfile(
            name="PM1",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            available_weekdays=[0, 1, 2, 3, 4, 5, 6],
        ),
        DriverProfile(
            name="PM2",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            available_weekdays=[0, 1, 2, 3, 4, 5, 6],
        ),
    ]
    draft_res = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.1,
        fleet=fleet,
        system_params=SystemConstraintParams(),
        cycle_dates=cd_wed,
        driver_profiles=drivers,
        assignments=[],
        grid_lookup={
            (0, "101", "Morning"): "AllDrv",
            (1, "101", "Morning"): "AllDrv",
            (2, "101", "Morning"): "AllDrv",
        },
        driver_lookup={
            ("AllDrv", 0): ("Morning", "101"),
            ("AllDrv", 1): ("Morning", "101"),
            ("AllDrv", 2): ("Morning", "101"),
        },
        config=SolverConfig(freeze_before_day_idx=3, use_rank_priority_mode=True),
    )

    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "mgr@example.com")
    monkeypatch.setenv("MANAGER_PIN", "654321")
    isolated_session_state[SESSION_MANAGER_EMAIL_KEY] = "mgr@example.com"
    isolated_session_state["schedule_result"] = draft_res
    isolated_session_state["fleet"] = fleet
    isolated_session_state["drivers"] = drivers
    isolated_session_state["stacked_blocks_raw"] = []
    isolated_session_state["draft_payload"] = _serialize_schedule_result(
        draft_res, block_label="Wed Freeze Draft"
    )
    isolated_session_state["db_read_error"] = False

    captured_editors: dict[str, pd.DataFrame] = {}
    _install_draft_fake_widgets(monkeypatch)

    def _capture_editor(data: Any, **kw: Any) -> pd.DataFrame:
        df = data if isinstance(data, pd.DataFrame) else pd.DataFrame(data)
        k = str(kw.get("key") or "")
        if k:
            captured_editors[k] = df.copy()
        return df

    monkeypatch.setattr(st, "data_editor", _capture_editor)
    monkeypatch.setattr(
        draft_mod,
        "_load_ranking_snapshots_safe",
        lambda drvs, **_kw: evaluate_driver_rankings(drvs),
    )
    monkeypatch.setattr(
        draft_mod, "_render_published_blocks_manager_card", lambda **_kw: None
    )
    monkeypatch.setattr(
        draft_mod, "_render_draft_comparison_section", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        draft_mod, "_render_master_schedule_section", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        draft_mod, "_render_individual_driver_schedule_view", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        draft_mod, "_cached_export_draft_schedule_excel", lambda *_a, **_kw: b"xlsx"
    )

    _render_draft_sandbox_tab(is_manager=True)

    drv_df = captured_editors["draft_drivers_editor"]
    wk_row = drv_df.loc[drv_df["Driver Name"] == "WkDrv"].iloc[0]
    assert int(wk_row["Scaled 2-Wk Target"]) == 2


def test_consistency_shadow_comparison_ui_rbac_and_zero_publish_controls(
    monkeypatch: pytest.MonkeyPatch,
    isolated_session_state: Any,
) -> None:
    """Verifies Draft Sandbox shadow comparison enforces Manager RBAC and exposes zero publish buttons."""
    from src.ranking_engine import evaluate_driver_rankings
    from src.ui import draft_sandbox_tab as draft_mod

    cd = CycleDateConfig(week1_start=date(2026, 11, 8))
    fleet = [VehicleSpec(vehicle_id="101", status="Active", crew_size=1)]
    drivers = [
        _make_driver("Al", shift_type="Morning"),
        _make_driver("Alex", shift_type="Morning"),
        _make_driver("Bob", shift_type="Afternoon"),
        _make_driver("Carl", shift_type="Afternoon"),
    ]
    draft_res = ScheduleResult(
        status="DRAFT — OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.1,
        fleet=fleet,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        driver_profiles=drivers,
        assignments=[],
        grid_lookup={},
        driver_lookup={},
        config=SolverConfig(time_limit_seconds=2.0, use_rank_priority_mode=True),
    )

    monkeypatch.delenv("SCHEDULE_CONSISTENCY_ENABLED", raising=False)
    rendered_buttons: list[str] = []
    rendered_dfs: list[pd.DataFrame] = []
    _install_draft_fake_widgets(monkeypatch)
    monkeypatch.setattr(
        st,
        "button",
        lambda label, *, key=None, **_kw: (
            rendered_buttons.append(str(label))
            or (key == "draft_consistency_run_shadow_btn")
        ),
    )
    monkeypatch.setattr(st, "metric", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        st,
        "dataframe",
        lambda data, **_kw: rendered_dfs.append(
            data if isinstance(data, pd.DataFrame) else pd.DataFrame(data)
        ),
    )
    monkeypatch.setattr(
        draft_mod,
        "_load_ranking_snapshots_safe",
        lambda drvs, **_kw: evaluate_driver_rankings(drvs),
    )

    # 1. Non-manager (Driver) cannot render or invoke shadow comparison
    draft_mod._render_consistency_shadow_comparison_section(
        draft_res=draft_res,
        published_blocks=[],
        lock_source_res=None,
        auth_context=AuthContext.driver(passcode_version=1, driver_name="Al"),
        db_degraded=False,
    )
    assert rendered_buttons == []
    assert "draft_consistency_shadow_result" not in isolated_session_state

    # 2. Manager can execute isolated-memory shadow comparison with ZERO publish/save buttons
    draft_mod._render_consistency_shadow_comparison_section(
        draft_res=draft_res,
        published_blocks=[],
        lock_source_res=None,
        auth_context=AuthContext.manager("mgr@example.com"),
        db_degraded=False,
    )
    assert len(rendered_buttons) == 1
    assert "Shadow Comparison" in rendered_buttons[0]
    assert not any(
        tok in lbl.lower()
        for lbl in rendered_buttons
        for tok in ("publish", "promote", "stack", "activate", "save")
    )
    assert "draft_consistency_shadow_result" in isolated_session_state
    assert len(rendered_dfs) >= 1


def test_f03_initialize_new_draft_rejects_failed_immediate_solve(
    async_db_engine: Any,
    monkeypatch: pytest.MonkeyPatch,
    isolated_session_state: Any,
) -> None:
    """Task 2 (F-03 / A1): `_initialize_new_draft_result(mode='next_block', solve_immediately=True)`
    running through real SQLite `async_db_engine` (zero `src/` service mocks) must raise
    `ValueError` on non-solution status (`RANKING_UNAVAILABLE` / `INFEASIBLE`), preserving
    any existing `ActiveScheduleMetadataORM(id=2)` draft payload, while keeping
    `solve_immediately=False` and `mode='clone_active'` intact.
    """
    import asyncio
    from contextlib import asynccontextmanager

    from ortools.sat.python import cp_model
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    import src.schedule_manager as sm_mod
    import src.state_persistence as sp_mod
    import src.ui.draft_sandbox_tab as draft_mod
    from src.database import (
        DRAFT_SANDBOX_META_ID,
        ActiveScheduleMetadataORM,
    )
    from src.schedule_consistency import STATUS_RANKING_UNAVAILABLE

    factory = async_sessionmaker(
        async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    @asynccontextmanager
    async def _db_ctx() -> Any:
        async with factory() as sess:
            yield sess

    async def _noop_init() -> None:
        return None

    existing_draft_marker = {"preserved_draft": "VALID_EXISTING_DRAFT"}

    from sqlalchemy import text

    async def _seed_db() -> None:
        async with factory() as sess:
            sess.add(
                ActiveScheduleMetadataORM(
                    id=DRAFT_SANDBOX_META_ID,
                    status="DRAFT — OPTIMAL",
                    objective_value=5.0,
                    solve_time_seconds=0.1,
                    grid_lookup_serialized=dict(existing_draft_marker),
                    driver_lookup_serialized={},
                )
            )
            await sess.execute(text("DROP TABLE ranking_policy_configs"))
            await sess.commit()

    asyncio.run(_seed_db())

    fleet = [VehicleSpec("101", "Active", 2)]
    drivers = [
        DriverProfile(
            name="Al",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=5,
            min_wkly=4,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            available_weekdays=[0, 1, 2, 3, 4],
        ),
        DriverProfile(
            name="Bo",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=5,
            min_wkly=4,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            available_weekdays=[0, 1, 2, 3, 4],
        ),
    ]
    c1_cd = CycleDateConfig(week1_start=date(2026, 11, 8))
    prim_res = ScheduleResult(
        status="OPTIMAL",
        objective_value=1.0,
        solve_time_seconds=0.1,
        fleet=fleet,
        system_params=SystemConstraintParams(),
        cycle_dates=c1_cd,
        driver_profiles=drivers,
        assignments=[],
        grid_lookup={(0, "101", "Morning"): "Al", (0, "101", "Afternoon"): "Bo"},
        driver_lookup={("Al", 0): ("Morning", "101"), ("Bo", 0): ("Afternoon", "101")},
        config=SolverConfig(
            time_limit_seconds=2.0,
            use_rank_priority_mode=True,
            enable_schedule_consistency=True,
        ),
    )
    isolated_session_state["schedule_result"] = prim_res
    isolated_session_state["fleet"] = fleet
    isolated_session_state["drivers"] = drivers
    isolated_session_state["system_params"] = SystemConstraintParams()
    isolated_session_state["cycle_dates"] = c1_cd
    isolated_session_state["config"] = prim_res.config
    isolated_session_state["stacked_blocks"] = []

    mgr_ctx = AuthContext.manager("mgr@example.com")
    monkeypatch.setenv("SCHEDULE_CONSISTENCY_ENABLED", "true")
    monkeypatch.setattr(sm_mod, "get_db_session", _db_ctx)
    monkeypatch.setattr(sm_mod, "init_db", _noop_init)
    monkeypatch.setattr(sm_mod, "run_async", lambda coro: asyncio.run(coro))
    monkeypatch.setattr(sp_mod, "get_db_session", _db_ctx)
    monkeypatch.setattr(sp_mod, "init_db", _noop_init)
    monkeypatch.setattr(sp_mod, "run_async", lambda coro: asyncio.run(coro))

    # 1. Real SQLite DB ranking load failure -> RANKING_UNAVAILABLE -> ValueError; id=2 draft preserved
    with pytest.raises(ValueError, match=STATUS_RANKING_UNAVAILABLE):
        draft_mod._initialize_new_draft_result(
            mode="next_block",
            custom_start_date=date(2026, 11, 22),
            solve_immediately=True,
            auth_context=mgr_ctx,
        )

    async def _read_draft_row() -> ActiveScheduleMetadataORM | None:
        async with factory() as sess:
            return await sess.get(ActiveScheduleMetadataORM, DRAFT_SANDBOX_META_ID)

    draft_after_rank_fail = asyncio.run(_read_draft_row())
    assert draft_after_rank_fail is not None
    assert draft_after_rank_fail.grid_lookup_serialized == existing_draft_marker

    # 2. CP-SAT INFEASIBLE -> ValueError; id=2 draft still preserved
    prim_res.config = SolverConfig(
        time_limit_seconds=2.0,
        use_rank_priority_mode=False,
        enable_schedule_consistency=False,
    )
    isolated_session_state["config"] = prim_res.config
    monkeypatch.setattr(
        cp_model.CpSolver, "Solve", lambda _self, _model: cp_model.INFEASIBLE
    )
    with pytest.raises(ValueError, match="INFEASIBLE"):
        draft_mod._initialize_new_draft_result(
            mode="next_block",
            custom_start_date=date(2026, 11, 22),
            solve_immediately=True,
            auth_context=mgr_ctx,
        )
    draft_after_infeas = asyncio.run(_read_draft_row())
    assert draft_after_infeas is not None
    assert draft_after_infeas.grid_lookup_serialized == existing_draft_marker

    # 3. solve_immediately=False and mode="clone_active" still work cleanly
    baseline_draft, _, _ = draft_mod._initialize_new_draft_result(
        mode="next_block",
        custom_start_date=date(2026, 11, 22),
        solve_immediately=False,
        auth_context=mgr_ctx,
    )
    assert baseline_draft.status == "DRAFT (Baseline — Click Solve to Optimize)"

    cloned_draft, _, _ = draft_mod._initialize_new_draft_result(
        mode="clone_active",
        auth_context=mgr_ctx,
    )
    assert cloned_draft.status.startswith("DRAFT (Cloned from")


def test_f12_shadow_ui_abort_banners_and_stale_revision_invalidation(
    monkeypatch: pytest.MonkeyPatch,
    isolated_session_state: Any,
) -> None:
    """Task 12 (F-12 / R-6 / A6): Shadow UI enforces Manager RBAC, displays explicit
    abort banners with protection_violations (0 metrics, 0 dataframes) on non-solution
    statuses, invalidates cached shadow results on any Draft edit or ranking error,
    surfaces R-9/F-25 raw-grid diagnostics on valid runs, and exposes zero publish controls.
    """
    from src.ranking_engine import evaluate_driver_rankings
    from src.schedule_consistency import (
        STATUS_CONSISTENCY_ABORTED,
        STATUS_RANKING_UNAVAILABLE,
        ConsistencyComparisonMetrics,
        ConsistencySolveDiagnostics,
        CoverageSnapshot,
    )
    from src.schedule_manager import RankingLoadResult
    from src.solver import ConsistencyShadowComparisonBundle
    from src.ui import draft_sandbox_tab as draft_mod

    cd = CycleDateConfig(week1_start=date(2026, 11, 8))
    fleet = [VehicleSpec(vehicle_id="101", status="Active", crew_size=1)]
    drivers = [
        _make_driver("Al", shift_type="Morning"),
        _make_driver("Alex", shift_type="Morning"),
        _make_driver("Bob", shift_type="Afternoon"),
        _make_driver("Carl", shift_type="Afternoon"),
    ]

    def _make_draft() -> ScheduleResult:
        return ScheduleResult(
            status="DRAFT — OPTIMAL",
            objective_value=0.0,
            solve_time_seconds=0.1,
            fleet=deepcopy(fleet),
            system_params=SystemConstraintParams(),
            cycle_dates=cd,
            driver_profiles=deepcopy(drivers),
            assignments=[],
            grid_lookup={(0, "101", "Morning"): "Al"},
            driver_lookup={("Al", 0): ("Morning", "101")},
            config=SolverConfig(
                time_limit_seconds=2.0,
                use_rank_priority_mode=True,
                preserve_existing_schedule=False,
                enforce_exact_weekly_targets=False,
                strict_shift_type=True,
            ),
        )

    def _make_bundle(
        *,
        baseline_status: str = "OPTIMAL",
        proposed_status: str = "OPTIMAL",
        protection_violations: tuple[str, ...] = (),
        fallback_reason: str = "",
        pref_flag: bool = False,
        consec_flag: bool = False,
        no_gaps_viols: tuple[str, ...] = (),
        wknd_shortfalls: tuple[str, ...] = (),
    ) -> ConsistencyShadowComparisonBundle:
        draft_base = _make_draft()
        base_res = deepcopy(draft_base)
        base_res.status = baseline_status
        prop_res = deepcopy(draft_base)
        prop_res.status = proposed_status
        cov_empty = CoverageSnapshot(
            total_active_seats=4,
            total_filled_seats=4,
            total_open_seats=0,
            open_by_date={},
            open_by_date_shift={},
            open_by_shift={"Morning": 0, "Afternoon": 0},
            open_2crew_total=0,
            open_2crew_by_date_shift={},
            max_open_on_single_date=0,
            max_open_on_single_date_shift=0,
            vacant_dates_count=0,
        )
        metrics = ConsistencyComparisonMetrics(
            coverage_baseline=cov_empty,
            coverage_proposed=cov_empty,
            open_delta_total=0,
            date_shift_coverage_regressions=(),
            weekend_rest_slack_baseline=0,
            weekend_rest_slack_proposed=0,
            allocation_diffs=(),
            ranking_audit_baseline=None,
            ranking_audit_proposed=None,
            same_weekday_shift_retention_baseline_pct=50.0,
            same_weekday_shift_retention_proposed_pct=80.0,
            intra_cycle_retention_baseline_pct=50.0,
            intra_cycle_retention_proposed_pct=80.0,
            whole_week_retention_baseline_pct=40.0,
            whole_week_retention_proposed_pct=75.0,
            avoidable_changes_baseline=4,
            avoidable_changes_proposed=1,
            unavoidable_changes_lower_bound=1,
            top_half_churn_baseline_pct=20.0,
            bottom_half_churn_baseline_pct=30.0,
            top_half_churn_proposed_pct=5.0,
            bottom_half_churn_proposed_pct=10.0,
            coaching_day_availability_baseline_pct=60.0,
            coaching_day_availability_proposed_pct=90.0,
            preferred_vehicle_rate_baseline_pct=80.0,
            preferred_vehicle_rate_proposed_pct=76.0 if pref_flag else 80.0,
            consecutive_day_pref_rate_baseline_pct=90.0,
            consecutive_day_pref_rate_proposed_pct=85.0 if consec_flag else 90.0,
            personal_consec_exceedances_baseline=0,
            personal_consec_exceedances_proposed=0,
            runtime_baseline_seconds=0.2,
            runtime_proposed_seconds=0.3,
            status_baseline=baseline_status,
            status_proposed=proposed_status,
            fallback_triggered=bool(fallback_reason),
            fallback_reason=fallback_reason,
            driver_rows=(),
            preferred_vehicle_delta_pct=-4.0 if pref_flag else 0.0,
            preferred_vehicle_2pt_threshold_flag=pref_flag,
            consecutive_day_delta_pct=-5.0 if consec_flag else 0.0,
            consecutive_day_3pt_threshold_flag=consec_flag,
            no_gaps_block_violations_baseline=0,
            no_gaps_block_violations_proposed=len(no_gaps_viols),
            no_gaps_block_violations=no_gaps_viols,
            weekend_unlocked_shortfalls_baseline=0,
            weekend_unlocked_shortfalls_proposed=len(wknd_shortfalls),
            weekend_unlocked_shortfalls=wknd_shortfalls,
            weekend_historical_locked_shortfalls=0,
        )
        diag = ConsistencySolveDiagnostics(
            consistency_enabled=True,
            kill_switched=False,
            rank_mode_active=True,
            fallback_triggered=bool(fallback_reason),
            fallback_reason=fallback_reason,
            protection_violations=protection_violations,
        )
        return ConsistencyShadowComparisonBundle(
            baseline_result=base_res,
            proposed_result=prop_res,
            metrics=metrics,
            diagnostics=diag,
        )

    def _setup_widgets(
        click_run: bool,
    ) -> tuple[dict[str, list[Any]], list[str], list[pd.DataFrame]]:
        rec = _install_draft_fake_widgets(
            monkeypatch,
            button_clicks={"draft_consistency_run_shadow_btn": click_run},
        )
        metrics_rendered: list[str] = []
        dfs_rendered: list[pd.DataFrame] = []
        monkeypatch.setattr(
            st, "metric", lambda label, *_a, **_kw: metrics_rendered.append(str(label))
        )
        monkeypatch.setattr(
            st,
            "dataframe",
            lambda data, **_kw: dfs_rendered.append(
                data if isinstance(data, pd.DataFrame) else pd.DataFrame(data)
            ),
        )
        return rec, metrics_rendered, dfs_rendered

    mgr_ctx = AuthContext.manager("mgr@example.com")
    drv_ctx = AuthContext.driver(passcode_version=1, driver_name="Al")
    draft_res = _make_draft()

    # 1. Driver denied — zero widgets, zero session writes
    rec, m_list, df_list = _setup_widgets(click_run=True)
    draft_mod._render_consistency_shadow_comparison_section(
        draft_res=draft_res,
        published_blocks=[],
        lock_source_res=None,
        auth_context=drv_ctx,
        db_degraded=False,
    )
    assert rec["buttons"] == []
    assert m_list == []
    assert df_list == []
    assert "draft_consistency_shadow_result" not in isolated_session_state

    # 2. Manager: proposed_result = RANKING_UNAVAILABLE -> explicit st.error with violations, 0 metrics, 0 dfs
    monkeypatch.setattr(
        draft_mod,
        "_load_ranking_snapshots_safe",
        lambda drvs, **_kw: evaluate_driver_rankings(drvs),
    )
    monkeypatch.setattr(
        draft_mod,
        "run_consistency_shadow_comparison",
        lambda **_kw: _make_bundle(
            proposed_status=STATUS_RANKING_UNAVAILABLE,
            protection_violations=("Missing ranking snapshot for Al",),
            fallback_reason="ranking_validation_failed",
        ),
    )
    rec, m_list, df_list = _setup_widgets(click_run=True)
    draft_mod._render_consistency_shadow_comparison_section(
        draft_res=draft_res,
        published_blocks=[],
        lock_source_res=None,
        auth_context=mgr_ctx,
        db_degraded=False,
    )
    assert m_list == []
    assert df_list == []
    assert any(
        STATUS_RANKING_UNAVAILABLE in e and "Missing ranking snapshot for Al" in e
        for e in rec["errors"]
    )

    # 3. Manager: proposed_result = CONSISTENCY_ABORTED -> explicit st.error with protection_violations, 0 metrics, 0 dfs
    monkeypatch.setattr(
        draft_mod,
        "run_consistency_shadow_comparison",
        lambda **_kw: _make_bundle(
            proposed_status=STATUS_CONSISTENCY_ABORTED,
            protection_violations=("Dual ranking failure: baseline & 3A unverified",),
            fallback_reason="dual_ranking_failure",
        ),
    )
    rec, m_list, df_list = _setup_widgets(click_run=True)
    draft_mod._render_consistency_shadow_comparison_section(
        draft_res=draft_res,
        published_blocks=[],
        lock_source_res=None,
        auth_context=mgr_ctx,
        db_degraded=False,
    )
    assert m_list == []
    assert df_list == []
    assert any(
        STATUS_CONSISTENCY_ABORTED in e
        and "Dual ranking failure: baseline & 3A unverified" in e
        for e in rec["errors"]
    )

    # 4. Manager: baseline_result = INFEASIBLE -> explicit st.error, 0 metrics, 0 dfs
    monkeypatch.setattr(
        draft_mod,
        "run_consistency_shadow_comparison",
        lambda **_kw: _make_bundle(
            baseline_status="INFEASIBLE",
            proposed_status="OPTIMAL",
            fallback_reason="baseline_infeasible",
        ),
    )
    rec, m_list, df_list = _setup_widgets(click_run=True)
    draft_mod._render_consistency_shadow_comparison_section(
        draft_res=draft_res,
        published_blocks=[],
        lock_source_res=None,
        auth_context=mgr_ctx,
        db_degraded=False,
    )
    assert m_list == []
    assert df_list == []
    assert any("INFEASIBLE" in e for e in rec["errors"])

    # 5. Valid run with R-9/F-25 diagnostics -> renders metrics, dataframe, diagnostic warnings, zero publish buttons
    monkeypatch.setattr(
        draft_mod,
        "run_consistency_shadow_comparison",
        lambda **_kw: _make_bundle(
            baseline_status="OPTIMAL",
            proposed_status="OPTIMAL",
            pref_flag=True,
            consec_flag=True,
            no_gaps_viols=("Al:W1:2 blocks",),
            wknd_shortfalls=("Bob:W2:shortfall=1",),
        ),
    )
    rec, m_list, df_list = _setup_widgets(click_run=True)
    draft_mod._render_consistency_shadow_comparison_section(
        draft_res=draft_res,
        published_blocks=[],
        lock_source_res=None,
        auth_context=mgr_ctx,
        db_degraded=False,
    )
    assert len(m_list) == 4
    assert len(df_list) >= 1
    assert rec["errors"] == []
    assert not any(
        tok in str(b["key"]).lower()
        for b in rec["buttons"]
        for tok in ("publish", "promote", "stack", "activate", "save")
    )
    combined_warnings = " ".join(rec["warnings"]).lower()
    assert "preferred vehicle" in combined_warnings
    assert "consecutive" in combined_warnings
    assert "no-gaps" in combined_warnings or "no gaps" in combined_warnings
    assert "weekend" in combined_warnings
    assert "draft_consistency_shadow_result" in isolated_session_state

    # 6. Pre-solve ranking load error clears any previously cached shadow result
    monkeypatch.setattr(
        draft_mod,
        "_load_ranking_snapshots_safe",
        lambda _drvs, **_kw: RankingLoadResult(
            policy_enabled=None,
            snapshots=None,
            error="DB connection refused",
        ),
    )
    rec, m_list, df_list = _setup_widgets(click_run=True)
    draft_mod._render_consistency_shadow_comparison_section(
        draft_res=draft_res,
        published_blocks=[],
        lock_source_res=None,
        auth_context=mgr_ctx,
        db_degraded=False,
    )
    assert "draft_consistency_shadow_result" not in isolated_session_state
    assert m_list == []
    assert df_list == []
    assert any(STATUS_RANKING_UNAVAILABLE in e for e in rec["errors"])

    # 7. Re-populate valid cache, then verify every Draft mutation invalidates it
    monkeypatch.setattr(
        draft_mod,
        "_load_ranking_snapshots_safe",
        lambda drvs, **_kw: evaluate_driver_rankings(drvs),
    )
    mutations: list[tuple[str, Any]] = [
        (
            "fleet",
            lambda r: r.fleet.append(
                VehicleSpec(vehicle_id="102", status="Active", crew_size=1)
            ),
        ),
        ("driver_pto", lambda r: r.driver_profiles[0].unavailable_days.append(3)),
        (
            "driver_fill_in",
            lambda r: setattr(
                r.driver_profiles[0],
                "is_fill_in",
                not bool(r.driver_profiles[0].is_fill_in),
            ),
        ),
        (
            "assignment",
            lambda r: r.grid_lookup.__setitem__((1, "101", "Morning"), "Alex"),
        ),
        (
            "config_time_limit",
            lambda r: setattr(r.config, "time_limit_seconds", 12.0),
        ),
        (
            "config_strict_shift",
            lambda r: setattr(r.config, "strict_shift_type", False),
        ),
    ]
    for label, mutate in mutations:
        fresh_draft = _make_draft()
        rec, m_list, df_list = _setup_widgets(click_run=True)
        draft_mod._render_consistency_shadow_comparison_section(
            draft_res=fresh_draft,
            published_blocks=[],
            lock_source_res=None,
            auth_context=mgr_ctx,
            db_degraded=False,
        )
        assert "draft_consistency_shadow_result" in isolated_session_state, label
        assert len(m_list) == 4, label

        # Now mutate Draft and re-render without clicking Run -> stale cache must clear!
        mutate(fresh_draft)
        _rec2, m_list2, df_list2 = _setup_widgets(click_run=False)
        draft_mod._render_consistency_shadow_comparison_section(
            draft_res=fresh_draft,
            published_blocks=[],
            lock_source_res=None,
            auth_context=mgr_ctx,
            db_degraded=False,
        )
        assert "draft_consistency_shadow_result" not in isolated_session_state, (
            f"Expected stale shadow cache cleared after mutation '{label}'"
        )
        assert m_list2 == [], label
        assert df_list2 == [], label
