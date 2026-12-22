from __future__ import annotations

import ast
import inspect
from datetime import date
from pathlib import Path
from typing import Any, Self
from unittest.mock import MagicMock

import pytest
import streamlit as st
from sqlalchemy.exc import OperationalError

from src.auth import (
    ROLE_DRIVER,
    ROLE_MANAGER,
    ROLE_UNAUTHENTICATED,
    SESSION_DRIVER_NAME_KEY,
    SESSION_DRIVER_PIN_VERSION_KEY,
    SESSION_MANAGER_EMAIL_KEY,
    SESSION_PASSCODE_VERIFIED_KEY,
    SESSION_PASSCODE_VERSION_KEY,
    AuthContext,
    AuthorizationError,
)
from src.models import (
    CycleDateConfig,
    DriverProfile,
    HistoricalCycleRecord,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
)
from src.ui import components as components_mod
from src.ui import past_schedules_tab as past_mod
from src.ui import sidebar as sidebar_mod


class _AttrDict(dict[str, Any]):
    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    def __setattr__(self, name: str, value: Any) -> None:
        self[name] = value

    def __delattr__(self, name: str) -> None:
        try:
            del self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


class _DummyCtx:
    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> bool:
        return False


@pytest.fixture(autouse=True)
def _isolated_session(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(st, "session_state", _AttrDict())
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "mgr@example.com")
    monkeypatch.setenv("MANAGER_PIN", "987654")
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")
    past_mod._cached_export_past_schedule_excel.clear()
    sidebar_mod._cached_export_schedule_excel.clear()


def _make_schedule(
    *,
    grid_lookup: dict[tuple[int, str, str], str] | None = None,
    driver_lookup: dict[tuple[str, int], tuple[str, str]] | None = None,
    fair_share: int = 10,
) -> ScheduleResult:
    cd = CycleDateConfig(week1_start=date(2026, 6, 7), cycle_length_days=14)
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1),
        VehicleSpec(vehicle_id="107", status="Active", shifts_per_day=2, crew_size=2),
    ]
    drivers = [
        DriverProfile(
            name="Alice",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=5,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            available_weekdays=[1, 2, 3, 4, 5],
            unavailable_days=[],
        ),
    ]
    return ScheduleResult(
        status="OPTIMAL",
        objective_value=5.0,
        solve_time_seconds=0.1,
        assignments=[],
        grid_lookup=grid_lookup
        or {(0, "101", "Morning"): "Alice", (1, "101", "Morning"): "OPEN (Unfilled)"},
        driver_lookup=driver_lookup
        or {
            ("Alice", 0): ("Morning", "101"),
            ("Alice", 1): ("CALLED OUT (Morning)", "101"),
        },
        fleet=fleet,
        driver_profiles=drivers,
        system_params=SystemConstraintParams(fair_share_target_avg=fair_share),
        cycle_dates=cd,
        config=SolverConfig(),
    )


def _install_fake_widgets(
    monkeypatch: pytest.MonkeyPatch,
    *,
    button_clicks: dict[str, bool] | None = None,
) -> dict[str, list[Any]]:
    recorded: dict[str, list[Any]] = {
        "errors": [],
        "infos": [],
        "successes": [],
        "data_editors": [],
        "download_buttons": [],
    }
    clicks = button_clicks or {}

    monkeypatch.setattr(st, "subheader", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "caption", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "markdown", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "divider", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "write", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "container", lambda **_kw: _DummyCtx())
    monkeypatch.setattr(st, "expander", lambda *_a, **_kw: _DummyCtx())
    monkeypatch.setattr(
        st,
        "columns",
        lambda spec: [
            _DummyCtx() for _ in (range(spec) if isinstance(spec, int) else spec)
        ],
    )
    monkeypatch.setattr(st, "tabs", lambda labels: [_DummyCtx() for _ in labels])
    monkeypatch.setattr(st, "selectbox", lambda _l, options, **_kw: options[0])
    monkeypatch.setattr(st, "checkbox", lambda _l, value=False, **_kw: bool(value))
    monkeypatch.setattr(st, "text_input", lambda _l, value="", **_kw: value)
    monkeypatch.setattr(st, "number_input", lambda _l, value=8, **_kw: value)
    monkeypatch.setattr(
        st, "multiselect", lambda _l, options, default=None, **_kw: list(default or [])
    )
    monkeypatch.setattr(st, "file_uploader", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "dataframe", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        st, "error", lambda msg, **_kw: recorded["errors"].append(str(msg))
    )
    monkeypatch.setattr(
        st, "info", lambda msg, **_kw: recorded["infos"].append(str(msg))
    )
    monkeypatch.setattr(
        st, "success", lambda msg, **_kw: recorded["successes"].append(str(msg))
    )

    def _fake_data_editor(df: Any, **_kw: Any) -> Any:
        recorded["data_editors"].append(df)
        return df

    def _fake_button(label: str, **kw: Any) -> bool:
        key = str(kw.get("key") or label)
        return bool(clicks.get(key, False)) and not bool(kw.get("disabled", False))

    def _fake_download_button(label: str, **kw: Any) -> bool:
        recorded["download_buttons"].append({"label": label, "data": kw.get("data")})
        return False

    monkeypatch.setattr(st, "data_editor", _fake_data_editor)
    monkeypatch.setattr(st, "button", _fake_button)
    monkeypatch.setattr(st, "download_button", _fake_download_button)
    return recorded


# ---------------------------------------------------------------------------
# Revision-Keyed Cache Hit & Invalidation Tests
# ---------------------------------------------------------------------------


def test_past_schedule_excel_export_cache_hit_and_invalidation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    export_mock = MagicMock(side_effect=[b"xlsx-v1", b"xlsx-v2"])
    monkeypatch.setattr(past_mod, "_export_schedule_to_excel_crew_aware", export_mock)

    mgr_ctx = AuthContext(role=ROLE_MANAGER, manager_email="mgr@example.com")
    res_v1 = _make_schedule(grid_lookup={(0, "101", "Morning"): "Alice"})
    tok_v1 = past_mod._compute_past_schedule_revision_token("rec-1", res_v1)

    first = past_mod._cached_export_past_schedule_excel(
        tok_v1, res_v1, auth_context=mgr_ctx
    )
    second = past_mod._cached_export_past_schedule_excel(
        tok_v1, res_v1, auth_context=mgr_ctx
    )
    assert first == b"xlsx-v1"
    assert second == b"xlsx-v1"
    assert export_mock.call_count == 1

    # Even with a warm cache, non-manager callers are rejected before reading cached bytes.
    for denied_ctx in (
        AuthContext(role=ROLE_UNAUTHENTICATED),
        AuthContext(role=ROLE_DRIVER, passcode_verified=True, passcode_version=1),
    ):
        with pytest.raises(AuthorizationError):
            past_mod._cached_export_past_schedule_excel(
                tok_v1, res_v1, auth_context=denied_ctx
            )

    res_v2 = _make_schedule(grid_lookup={(0, "101", "Morning"): "Bob"})
    tok_v2 = past_mod._compute_past_schedule_revision_token("rec-1", res_v2)
    assert tok_v2 != tok_v1

    third = past_mod._cached_export_past_schedule_excel(
        tok_v2, res_v2, auth_context=mgr_ctx
    )
    assert third == b"xlsx-v2"
    assert export_mock.call_count == 2


def test_sidebar_and_past_schedule_revision_tokens_invalidate_on_metadata_and_driver_lookup_edits() -> (
    None
):
    """Task 36: Editing driver_lookup, driver metadata, or system_params changes revision tokens."""
    base = _make_schedule(fair_share=10)
    base_sidebar_tok = sidebar_mod._compute_schedule_revision_token(base)
    base_past_tok = past_mod._compute_past_schedule_revision_token("rec-1", base)

    # 1. driver_lookup change (same grid_lookup)
    dl_changed = _make_schedule(
        grid_lookup=dict(base.grid_lookup),
        driver_lookup={("Alice", 0): ("Morning", "101"), ("Alice", 1): ("OFF", "—")},
        fair_share=10,
    )
    assert sidebar_mod._compute_schedule_revision_token(dl_changed) != base_sidebar_tok
    assert (
        past_mod._compute_past_schedule_revision_token("rec-1", dl_changed)
        != base_past_tok
    )

    # 2. DriverProfile metadata change (custom_notes / priority_boost / unavailable_days)
    meta_changed = _make_schedule(fair_share=10)
    meta_changed.driver_profiles[0].custom_notes = "Needs Monday off"
    assert (
        sidebar_mod._compute_schedule_revision_token(meta_changed) != base_sidebar_tok
    )
    assert (
        past_mod._compute_past_schedule_revision_token("rec-1", meta_changed)
        != base_past_tok
    )

    # 3. SystemConstraintParams change (fair_share_target_avg)
    sys_changed = _make_schedule(fair_share=12)
    assert sidebar_mod._compute_schedule_revision_token(sys_changed) != base_sidebar_tok
    assert (
        past_mod._compute_past_schedule_revision_token("rec-1", sys_changed)
        != base_past_tok
    )


def test_sidebar_revision_token_invalidates_on_hard_min_wkly_and_rank_mode() -> None:
    """Changing `hard_min_wkly` or `use_rank_priority_mode` must bust sidebar cache key."""
    base = _make_schedule()
    base_tok = sidebar_mod._compute_schedule_revision_token(base)

    hard_changed = _make_schedule()
    hard_changed.driver_profiles[0].hard_min_wkly = 1
    assert sidebar_mod._compute_schedule_revision_token(hard_changed) != base_tok

    mode_changed = _make_schedule()
    mode_changed.config.use_rank_priority_mode = False
    assert sidebar_mod._compute_schedule_revision_token(mode_changed) != base_tok


# ---------------------------------------------------------------------------
# Manager-Only Role Enforcement (Allowed + Denied per Role)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "role",
    ["unauthenticated", "driver_no_pin", "driver_with_pin"],
)
def test_past_schedules_and_components_denied_for_non_managers(
    monkeypatch: pytest.MonkeyPatch,
    role: str,
) -> None:
    recorded = _install_fake_widgets(monkeypatch)
    if role in ("driver_no_pin", "driver_with_pin"):
        st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
        st.session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    if role == "driver_with_pin":
        st.session_state[SESSION_DRIVER_NAME_KEY] = "Alice"
        st.session_state[SESSION_DRIVER_PIN_VERSION_KEY] = 1

    past_mod._render_past_schedules_tab(res=_make_schedule())
    components_mod._render_driver_roster_add_remove_email_manager("test")
    components_mod._render_published_blocks_manager_card("test")

    assert len(recorded["errors"]) == 3
    assert all("Manager authorization" in err for err in recorded["errors"])


def test_past_schedules_allowed_for_manager_uses_fair_share_benchmark_and_caches_export(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded = _install_fake_widgets(monkeypatch)
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "mgr@example.com"

    # fair_share_target_avg = 10; Alice worked 8 shifts (meets target_2wk=8, but < fair_share=10 with 5 avail days!)
    sched = _make_schedule(fair_share=10)
    rec = HistoricalCycleRecord(
        record_id="rec-100",
        cycle_label="Cycle: Jun 7 - Jun 20",
        saved_at="2026-06-21T00:00:00+00:00",
        driver_shift_counts={"Alice": 8},
        driver_targets={"Alice": 8},
        grid_lookup_serialized={},
        notes="Completed",
    )
    st.session_state["schedule_result"] = sched
    st.session_state["cycle_dates"] = sched.cycle_dates
    st.session_state["fleet"] = sched.fleet
    st.session_state["drivers"] = sched.driver_profiles
    st.session_state["system_params"] = sched.system_params
    st.session_state["config"] = sched.config
    st.session_state["history_records"] = [rec]
    st.session_state["archive_snapshots_map"] = {}

    monkeypatch.setattr(
        past_mod, "_reconstruct_schedule_from_history_record", lambda *_a, **_kw: sched
    )
    monkeypatch.setattr(
        past_mod,
        "_export_schedule_to_excel_crew_aware",
        lambda _r, **_kw: b"cached-xlsx",
    )
    monkeypatch.setattr(past_mod, "_render_master_schedule_section", MagicMock())
    monkeypatch.setattr(
        past_mod, "_render_individual_driver_schedule_view", MagicMock()
    )

    past_mod._render_past_schedules_tab(res=sched, cd=sched.cycle_dates)

    assert recorded["errors"] == []
    assert len(recorded["download_buttons"]) == 1
    assert recorded["download_buttons"][0]["data"] == b"cached-xlsx"
    assert len(recorded["data_editors"]) == 1
    boost_df = recorded["data_editors"][0]
    assert "Boost Priority" in str(boost_df.iloc[0]["Recommended Next-Cycle Action"])


# ---------------------------------------------------------------------------
# Import Graph Hygiene, Backwards Compatibility & Sanitized Error Banners
# ---------------------------------------------------------------------------


def test_components_has_zero_circular_ui_imports_and_preserves_signatures() -> None:
    src_path = Path(components_mod.__file__)
    tree = ast.parse(src_path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("src.ui"), (
                f"Circular UI import found: {node.module}"
            )
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("src.ui"), (
                    f"Circular UI import found: {alias.name}"
                )

    roster_sig = inspect.signature(
        components_mod._render_driver_roster_add_remove_email_manager
    )
    blocks_sig = inspect.signature(components_mod._render_published_blocks_manager_card)
    assert list(roster_sig.parameters.keys()) == ["key_suffix"]
    assert list(blocks_sig.parameters.keys()) == ["key_suffix"]


def test_past_schedules_tab_has_no_unsafe_allow_html() -> None:
    src_text = Path(past_mod.__file__).read_text(encoding="utf-8")
    assert "unsafe_allow_html" not in src_text


def test_components_sanitizes_db_exception_and_never_leaks_connection_string(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    recorded = _install_fake_widgets(
        monkeypatch,
        button_clicks={"btn_save_email_dir_test": True},
    )
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "mgr@example.com"
    sched = _make_schedule()
    st.session_state["drivers"] = sched.driver_profiles

    async def _db_boom(*_a: Any, **_kw: Any) -> None:
        raise OperationalError(
            "SELECT 1",
            {},
            RuntimeError(
                "postgresql://secret_user:secret_pass@ep-prod.neon.tech/db failed"
            ),
        )

    monkeypatch.setattr(
        components_mod, "_get_driver_email_map", lambda: {"Alice": "alice@example.com"}
    )
    monkeypatch.setattr(components_mod, "_save_email_settings_and_log_to_db", _db_boom)

    with caplog.at_level("ERROR"):
        components_mod._render_driver_roster_add_remove_email_manager("test")

    assert len(recorded["errors"]) == 1
    assert "secret_pass" not in recorded["errors"][0]
    assert "postgresql://" not in recorded["errors"][0]
    assert "database error" in recorded["errors"][0].lower()
    assert any(
        "Failed to save driver email directory" in r.message for r in caplog.records
    )


def test_past_schedules_both_stack_buttons_catch_overlap_value_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 37: Both Past Schedules 'Stack on Top' buttons surface ValueError without crashing or rerunning."""
    sched = _make_schedule()
    rec = HistoricalCycleRecord(
        record_id="rec-overlap",
        cycle_label="Cycle: Jun 07, 2026 – Jun 20, 2026",
        saved_at="2026-06-21T00:00:00+00:00",
        driver_shift_counts={"Alice": 8},
        driver_targets={"Alice": 8},
        grid_lookup_serialized={},
        notes="Overlap test",
    )
    overlap_msg = "The selected window overlaps the live Primary Active cycle."

    def _setup_state() -> None:
        st.session_state[SESSION_MANAGER_EMAIL_KEY] = "mgr@example.com"
        st.session_state["schedule_result"] = sched
        st.session_state["cycle_dates"] = sched.cycle_dates
        st.session_state["fleet"] = sched.fleet
        st.session_state["drivers"] = sched.driver_profiles
        st.session_state["system_params"] = sched.system_params
        st.session_state["config"] = sched.config
        st.session_state["history_records"] = [rec]
        st.session_state["archive_snapshots_map"] = {}
        st.session_state["db_read_error"] = False

    # Button 1: Stack archived cycle on top
    _setup_state()
    rec1 = _install_fake_widgets(
        monkeypatch, button_clicks={"btn_stack_past_rec-overlap": True}
    )
    rerun1 = MagicMock()
    monkeypatch.setattr(st, "rerun", rerun1)
    monkeypatch.setattr(
        past_mod, "_reconstruct_schedule_from_history_record", lambda *_a, **_kw: sched
    )
    monkeypatch.setattr(
        past_mod, "_export_schedule_to_excel_crew_aware", lambda _r, **_kw: b"xlsx"
    )
    monkeypatch.setattr(past_mod, "_render_master_schedule_section", MagicMock())
    monkeypatch.setattr(
        past_mod, "_render_individual_driver_schedule_view", MagicMock()
    )
    monkeypatch.setattr(
        past_mod,
        "_add_or_update_stacked_schedule_block",
        MagicMock(side_effect=ValueError(overlap_msg)),
    )

    past_mod._render_past_schedules_tab(res=sched, cd=sched.cycle_dates)
    assert overlap_msg in rec1["errors"]
    rerun1.assert_not_called()

    # Button 2: Stack imported Excel on top
    _setup_state()
    rec2 = _install_fake_widgets(
        monkeypatch, button_clicks={"btn_stack_hist_xlsx": True}
    )
    rerun2 = MagicMock()
    monkeypatch.setattr(st, "rerun", rerun2)

    class _FakeUpload:
        name = "edited.xlsx"

        @staticmethod
        def getvalue() -> bytes:
            return b"fake-xlsx"

    monkeypatch.setattr(st, "file_uploader", lambda *_a, **_kw: _FakeUpload())
    monkeypatch.setattr(
        past_mod, "import_schedule_from_excel", lambda *_a, **_kw: sched
    )
    monkeypatch.setattr(
        past_mod, "_reconstruct_schedule_from_history_record", lambda *_a, **_kw: sched
    )
    monkeypatch.setattr(
        past_mod, "_export_schedule_to_excel_crew_aware", lambda _r, **_kw: b"xlsx"
    )
    monkeypatch.setattr(past_mod, "_render_master_schedule_section", MagicMock())
    monkeypatch.setattr(
        past_mod, "_render_individual_driver_schedule_view", MagicMock()
    )
    monkeypatch.setattr(
        past_mod,
        "_add_or_update_stacked_schedule_block",
        MagicMock(side_effect=ValueError(overlap_msg)),
    )

    past_mod._render_past_schedules_tab(res=sched, cd=sched.cycle_dates)
    assert overlap_msg in rec2["errors"]
    rerun2.assert_not_called()


def test_components_and_draft_reuse_canonical_next_block_helper_and_gate_session_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 38: components/draft reuse `build_next_block_schedule_for_stack` and DB error leaves session_state intact."""
    from src import schedule_manager as sm
    from src.ui import draft_sandbox_tab as draft_mod

    assert (
        components_mod.build_next_block_schedule_for_stack
        is sm.build_next_block_schedule_for_stack
    )
    assert (
        draft_mod.build_next_block_schedule_for_stack
        is sm.build_next_block_schedule_for_stack
    )
    assert not hasattr(components_mod, "_build_next_block_schedule_for_stack")

    # Failed DB save in components.py must leave st.session_state["custom_driver_emails"] untouched.
    recorded = _install_fake_widgets(
        monkeypatch,
        button_clicks={"btn_save_email_dir_test": True},
    )
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "mgr@example.com"
    sched = _make_schedule()
    st.session_state["drivers"] = sched.driver_profiles
    original_emails = {"Alice": "original@example.com"}
    st.session_state["custom_driver_emails"] = dict(original_emails)

    def _edited_df(df: Any, **_kw: Any) -> Any:
        out = df.copy()
        out.loc[0, "Email Address"] = "mutated@example.com"
        return out

    async def _db_fail(*_a: Any, **_kw: Any) -> None:
        raise OperationalError("UPDATE", {}, RuntimeError("db unavailable"))

    monkeypatch.setattr(st, "data_editor", _edited_df)
    monkeypatch.setattr(
        components_mod, "_get_driver_email_map", lambda: dict(original_emails)
    )
    monkeypatch.setattr(components_mod, "_save_email_settings_and_log_to_db", _db_fail)

    components_mod._render_driver_roster_add_remove_email_manager("test")

    assert len(recorded["errors"]) == 1
    assert st.session_state["custom_driver_emails"] == original_emails
