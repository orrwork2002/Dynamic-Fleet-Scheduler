from __future__ import annotations

from datetime import date
from typing import Any, Self
from unittest.mock import MagicMock

import pytest
import streamlit as st
from sqlalchemy.exc import OperationalError

import app as app_module
import src.auth as auth_mod
import src.schedule_manager as sm_mod
from src.auth import (
    SESSION_DRIVER_NAME_KEY,
    SESSION_DRIVER_PIN_VERSION_KEY,
    SESSION_MANAGER_EMAIL_KEY,
    SESSION_PASSCODE_VERIFIED_KEY,
    SESSION_PASSCODE_VERSION_KEY,
    AuthContext,
    AuthorizationError,
    get_current_auth_context,
)
from src.auth_store import DriverPinStatus
from src.models import (
    CycleDateConfig,
    DriverProfile,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
)
from src.ui import individual_schedule as indiv_mod
from src.ui import master_board as master_mod
from src.ui import sidebar as sidebar_mod


class _AttrDict(dict[str, Any]):
    """Minimal dict subclass supporting attribute access like Streamlit's session_state."""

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


@pytest.fixture(autouse=True)
def _isolated_streamlit_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provides a clean, isolated dict for `st.session_state` per test."""
    fake_state = _AttrDict()
    monkeypatch.setattr(st, "session_state", fake_state)
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "mgr@example.com")
    monkeypatch.setenv("MANAGER_PIN", "987654")
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")


def _make_sample_schedule(
    *,
    week1_start: date = date(2026, 6, 7),  # Sunday
    grid_lookup: dict[tuple[int, str, str], str] | None = None,
    driver_lookup: dict[tuple[str, int], tuple[str, str]] | None = None,
    drivers: list[DriverProfile] | None = None,
    fleet: list[VehicleSpec] | None = None,
) -> ScheduleResult:
    cd = CycleDateConfig(week1_start=week1_start, cycle_length_days=14)
    veh_list = fleet or [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1),
        VehicleSpec(vehicle_id="107", status="Active", shifts_per_day=2, crew_size=2),
    ]
    drv_list = drivers or [
        DriverProfile(
            name="Alice",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            available_weekdays=[0, 1, 2, 3, 4, 5, 6],
            unavailable_days=[],
            two_person_qualified=False,
        ),
        DriverProfile(
            name="Bob",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            available_weekdays=[0, 1, 2, 3, 4, 5, 6],
            unavailable_days=[],
            two_person_qualified=True,
        ),
        DriverProfile(
            name="Cara",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=1,
            min_wkly=0,
            max_wkly=1,
            target_2wk=2,
            target_w1=1,
            target_w2=1,
            available_weekdays=[3],  # Wednesday only
            unavailable_days=[],
            two_person_qualified=False,
        ),
    ]
    return ScheduleResult(
        status="OPTIMAL",
        objective_value=10.0,
        solve_time_seconds=0.1,
        assignments=[],
        grid_lookup=grid_lookup or {},
        driver_lookup=driver_lookup or {},
        fleet=veh_list,
        driver_profiles=drv_list,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        config=SolverConfig(),
    )


class _DummyCtx:
    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> bool:
        return False


def _install_fake_streamlit_widgets(
    monkeypatch: pytest.MonkeyPatch,
    *,
    button_clicks: dict[str, bool] | None = None,
    checkbox_values: dict[str, bool] | None = None,
) -> dict[str, list[Any]]:
    """Patches Streamlit UI primitives to record calls without needing a running server."""
    recorded: dict[str, list[Any]] = {
        "errors": [],
        "warnings": [],
        "successes": [],
        "infos": [],
        "buttons": [],
        "forms": [],
        "download_buttons": [],
        "markdown": [],
    }
    clicks = button_clicks or {}
    checks = checkbox_values or {}

    monkeypatch.setattr(st, "set_page_config", lambda **_kw: None)
    monkeypatch.setattr(st, "title", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "header", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "subheader", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "caption", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "divider", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "write", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "sidebar", _DummyCtx())
    monkeypatch.setattr(st, "expander", lambda *_a, **_kw: _DummyCtx())

    def _fake_form(key: str, **kw: Any) -> _DummyCtx:
        recorded["forms"].append(
            {"key": key, "clear_on_submit": bool(kw.get("clear_on_submit", False))}
        )
        return _DummyCtx()

    def _fake_form_submit_button(label: str = "Submit", **kw: Any) -> bool:
        disabled = bool(kw.get("disabled", False))
        recorded["buttons"].append(
            {"label": label, "disabled": disabled, "key": kw.get("key")}
        )
        key = str(kw.get("key") or label)
        return bool(clicks.get(key, False) or clicks.get(label, False)) and not disabled

    monkeypatch.setattr(st, "form", _fake_form)
    monkeypatch.setattr(st, "form_submit_button", _fake_form_submit_button)
    monkeypatch.setattr(st, "text_input", lambda *_a, **_kw: "")
    monkeypatch.setattr(st, "file_uploader", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "slider", lambda _l, _mn, _mx, val, *_a, **_kw: val)
    monkeypatch.setattr(st, "radio", lambda _l, options, **_kw: options[0])
    monkeypatch.setattr(
        st, "selectbox", lambda _l, options, index=0, **_kw: options[index]
    )
    monkeypatch.setattr(
        st,
        "columns",
        lambda spec: [
            _DummyCtx() for _ in (range(spec) if isinstance(spec, int) else spec)
        ],
    )
    monkeypatch.setattr(st, "tabs", lambda labels: [_DummyCtx() for _ in labels])
    monkeypatch.setattr(
        st, "error", lambda msg, **_kw: recorded["errors"].append(str(msg))
    )
    monkeypatch.setattr(
        st, "warning", lambda msg, **_kw: recorded["warnings"].append(str(msg))
    )
    monkeypatch.setattr(
        st, "success", lambda msg, **_kw: recorded["successes"].append(str(msg))
    )
    monkeypatch.setattr(
        st, "info", lambda msg, **_kw: recorded["infos"].append(str(msg))
    )
    monkeypatch.setattr(
        st, "markdown", lambda msg, **_kw: recorded["markdown"].append(str(msg))
    )

    def _fake_checkbox(label: str, value: bool = False, **kw: Any) -> bool:
        key = str(kw.get("key") or label)
        if key in checks:
            return checks[key]
        return bool(value)

    def _fake_button(label: str, **kw: Any) -> bool:
        recorded["buttons"].append(
            {
                "label": label,
                "disabled": bool(kw.get("disabled", False)),
                "key": kw.get("key"),
            }
        )
        key = str(kw.get("key") or label)
        return bool(clicks.get(key, False)) and not bool(kw.get("disabled", False))

    def _fake_download_button(label: str, **kw: Any) -> bool:
        recorded["download_buttons"].append(
            {"label": label, "file_name": kw.get("file_name")}
        )
        return False

    monkeypatch.setattr(st, "checkbox", _fake_checkbox)
    monkeypatch.setattr(st, "button", _fake_button)
    monkeypatch.setattr(st, "download_button", _fake_download_button)
    return recorded


# ---------------------------------------------------------------------------
# Entry Gate & Role Tests (app.py)
# ---------------------------------------------------------------------------


def test_unauthenticated_blocked_before_hydration_banner_and_sidebar(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake_streamlit_widgets(monkeypatch)
    init_mock = MagicMock()
    banner_mock = MagicMock()
    sidebar_mock = MagicMock()
    master_mock = MagicMock()

    monkeypatch.setattr(app_module, "_init_session_state", init_mock)
    monkeypatch.setattr(app_module, "_render_top_hub_banner", banner_mock)
    monkeypatch.setattr(app_module, "render_sidebar", sidebar_mock)
    monkeypatch.setattr(app_module, "_render_master_schedule_section", master_mock)

    app_module.main()

    init_mock.assert_not_called()
    banner_mock.assert_not_called()
    sidebar_mock.assert_not_called()
    master_mock.assert_not_called()


def test_driver_with_stale_passcode_version_kicked_out_before_banner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded = _install_fake_streamlit_widgets(monkeypatch)
    st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    st.session_state[SESSION_PASSCODE_VERSION_KEY] = 1

    async def _fake_verify_stale(
        *_a: Any, session_state: Any = None, **_kw: Any
    ) -> AuthContext:
        assert type(session_state) is dict
        session_state[SESSION_PASSCODE_VERIFIED_KEY] = False
        session_state.pop(SESSION_PASSCODE_VERSION_KEY, None)
        raise AuthorizationError(
            "The shared app passcode was rotated. Please re-enter the current passcode."
        )

    init_mock = MagicMock()
    banner_mock = MagicMock()
    sidebar_mock = MagicMock()

    monkeypatch.setattr(
        app_module, "verify_session_passcode_current", _fake_verify_stale
    )
    monkeypatch.setattr(app_module, "_init_session_state", init_mock)
    monkeypatch.setattr(app_module, "_render_top_hub_banner", banner_mock)
    monkeypatch.setattr(app_module, "render_sidebar", sidebar_mock)

    app_module.main()

    assert st.session_state.get(SESSION_PASSCODE_VERIFIED_KEY) is False
    assert any("rotated" in w.lower() for w in recorded["warnings"])
    init_mock.assert_not_called()
    banner_mock.assert_not_called()
    sidebar_mock.assert_not_called()


def test_transient_db_error_at_gate_does_not_pin_hydrated_session_read_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A DB blip during the per-click passcode-version check must fail closed (gate shown) without
    setting `db_read_error`: `_init_session_state` skips reloading once `initialized_from_disk`
    is True, so a gate-set flag would keep the session read-only after connectivity recovers.
    """
    recorded = _install_fake_streamlit_widgets(monkeypatch)
    st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    st.session_state[SESSION_PASSCODE_VERSION_KEY] = 2
    st.session_state["initialized_from_disk"] = True
    st.session_state["db_read_error"] = False
    sample = _make_sample_schedule()
    st.session_state["schedule_result"] = sample

    db_up = {"value": False}

    async def _flaky_verify(*_a: Any, **_kw: Any) -> AuthContext:
        if not db_up["value"]:
            raise OperationalError("SELECT 1", {}, RuntimeError("connection dropped"))
        return AuthContext.driver(passcode_version=2)

    # Mirrors `_init_session_state`: no reload (and no flag reset) once initialized_from_disk is True.
    init_mock = MagicMock()
    sidebar_mock = MagicMock()
    monkeypatch.setattr(app_module, "verify_session_passcode_current", _flaky_verify)
    monkeypatch.setattr(app_module, "_init_session_state", init_mock)
    monkeypatch.setattr(app_module, "_inject_custom_ui_styles", MagicMock())
    monkeypatch.setattr(app_module, "_render_top_hub_banner", MagicMock())
    monkeypatch.setattr(app_module, "render_sidebar", sidebar_mock)
    monkeypatch.setattr(app_module, "_get_published_schedule_blocks", list)
    monkeypatch.setattr(app_module, "_render_master_schedule_section", MagicMock())
    monkeypatch.setattr(
        app_module, "_render_individual_driver_schedule_view", MagicMock()
    )
    monkeypatch.setattr(app_module, "_render_shift_swap_portal_tab", MagicMock())

    app_module.main()

    assert any("connectivity" in w.lower() for w in recorded["warnings"])
    init_mock.assert_not_called()
    sidebar_mock.assert_not_called()
    assert st.session_state.get("db_read_error") is False

    db_up["value"] = True
    recorded["errors"].clear()
    app_module.main()

    init_mock.assert_called_once()
    sidebar_mock.assert_called_once()
    assert st.session_state.get("db_read_error") is False
    assert not any("Database Degraded" in e for e in recorded["errors"])


def test_driver_with_current_passcode_renders_driver_tabs_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake_streamlit_widgets(monkeypatch)
    st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    st.session_state[SESSION_PASSCODE_VERSION_KEY] = 2
    sample = _make_sample_schedule()

    async def _fake_verify_ok(*_a: Any, **_kw: Any) -> AuthContext:
        return AuthContext.driver(passcode_version=2)

    init_mock = MagicMock(
        side_effect=lambda: st.session_state.update(
            {"schedule_result": sample, "db_read_error": False}
        )
    )
    banner_mock = MagicMock()
    sidebar_mock = MagicMock()
    master_mock = MagicMock()
    indiv_mock = MagicMock()
    swap_mock = MagicMock()
    cp_mock = MagicMock()

    monkeypatch.setattr(app_module, "verify_session_passcode_current", _fake_verify_ok)
    monkeypatch.setattr(app_module, "_init_session_state", init_mock)
    monkeypatch.setattr(app_module, "_inject_custom_ui_styles", MagicMock())
    monkeypatch.setattr(app_module, "_render_top_hub_banner", banner_mock)
    monkeypatch.setattr(app_module, "render_sidebar", sidebar_mock)
    monkeypatch.setattr(app_module, "_get_published_schedule_blocks", list)
    monkeypatch.setattr(app_module, "_render_master_schedule_section", master_mock)
    monkeypatch.setattr(
        app_module, "_render_individual_driver_schedule_view", indiv_mock
    )
    monkeypatch.setattr(app_module, "_render_shift_swap_portal_tab", swap_mock)
    monkeypatch.setattr(app_module, "_render_control_panel_tab", cp_mock)

    app_module.main()

    init_mock.assert_called_once()
    banner_mock.assert_called_once()
    sidebar_mock.assert_called_once()
    master_mock.assert_called_once()
    indiv_mock.assert_called_once()
    swap_mock.assert_called_once_with(is_manager=False)
    cp_mock.assert_not_called()


def test_manager_renders_manager_tabs_and_surfaces_db_read_error_banner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded = _install_fake_streamlit_widgets(monkeypatch)
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "mgr@example.com"
    sample = _make_sample_schedule()

    def _fake_init_degraded() -> None:
        st.session_state["schedule_result"] = sample
        st.session_state["db_read_error"] = True

    cp_mock = MagicMock()
    draft_mock = MagicMock()
    past_mock = MagicMock()
    swap_mock = MagicMock()
    rankings_mock = MagicMock()

    monkeypatch.setattr(app_module, "_init_session_state", _fake_init_degraded)
    monkeypatch.setattr(app_module, "_inject_custom_ui_styles", MagicMock())
    monkeypatch.setattr(app_module, "_render_top_hub_banner", MagicMock())
    monkeypatch.setattr(app_module, "render_sidebar", MagicMock())
    monkeypatch.setattr(app_module, "_get_published_schedule_blocks", list)
    monkeypatch.setattr(app_module, "_render_control_panel_tab", cp_mock)
    monkeypatch.setattr(app_module, "_render_draft_sandbox_tab", draft_mock)
    monkeypatch.setattr(app_module, "_render_master_schedule_section", MagicMock())
    monkeypatch.setattr(
        app_module, "_render_individual_driver_schedule_view", MagicMock()
    )
    monkeypatch.setattr(app_module, "_render_availability_rules_tab", MagicMock())
    monkeypatch.setattr(app_module, "_render_past_schedules_tab", past_mock)
    monkeypatch.setattr(app_module, "_render_shift_swap_portal_tab", swap_mock)
    monkeypatch.setattr(app_module, "_render_callout_stats_tab", MagicMock())
    monkeypatch.setattr(app_module, "render_performance_tab", rankings_mock)

    app_module.main()

    assert any("Read-Only Mode" in err for err in recorded["errors"])
    cp_mock.assert_called_once()
    draft_mock.assert_called_once()
    past_mock.assert_called_once()
    swap_mock.assert_called_once_with(is_manager=True)
    rankings_mock.assert_called_once()


def test_rankings_tab_never_renders_for_drivers_or_unauthenticated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`📈 Performance & Rankings` must never appear for Drivers or Unauthenticated callers."""
    # Unauthenticated
    _install_fake_streamlit_widgets(monkeypatch)
    seen_tab_labels: list[list[str]] = []
    monkeypatch.setattr(
        st,
        "tabs",
        lambda labels: (
            seen_tab_labels.append(list(labels)) or [_DummyCtx() for _ in labels]
        ),
    )
    rankings_mock = MagicMock()
    monkeypatch.setattr(
        app_module, "render_performance_tab", rankings_mock, raising=False
    )
    app_module.main()
    assert seen_tab_labels == []
    rankings_mock.assert_not_called()

    # Passcode-verified Driver
    _install_fake_streamlit_widgets(monkeypatch)
    seen_tab_labels.clear()
    monkeypatch.setattr(
        st,
        "tabs",
        lambda labels: (
            seen_tab_labels.append(list(labels)) or [_DummyCtx() for _ in labels]
        ),
    )
    st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    st.session_state[SESSION_PASSCODE_VERSION_KEY] = 2
    sample = _make_sample_schedule()

    async def _fake_verify_ok(*_a: Any, **_kw: Any) -> AuthContext:
        return AuthContext.driver(passcode_version=2)

    monkeypatch.setattr(app_module, "verify_session_passcode_current", _fake_verify_ok)
    monkeypatch.setattr(
        app_module,
        "_init_session_state",
        lambda: st.session_state.update(
            {"schedule_result": sample, "db_read_error": False}
        ),
    )
    monkeypatch.setattr(app_module, "_inject_custom_ui_styles", MagicMock())
    monkeypatch.setattr(app_module, "_render_top_hub_banner", MagicMock())
    monkeypatch.setattr(app_module, "render_sidebar", MagicMock())
    monkeypatch.setattr(app_module, "_get_published_schedule_blocks", list)
    monkeypatch.setattr(app_module, "_render_master_schedule_section", MagicMock())
    monkeypatch.setattr(
        app_module, "_render_individual_driver_schedule_view", MagicMock()
    )
    monkeypatch.setattr(app_module, "_render_shift_swap_portal_tab", MagicMock())

    app_module.main()
    assert len(seen_tab_labels) == 1
    assert not any("Rankings" in lbl for lbl in seen_tab_labels[0])
    assert not any("Performance" in lbl for lbl in seen_tab_labels[0])
    rankings_mock.assert_not_called()


def test_36b_driver_and_unauthenticated_purge_planted_perf_nav_target_and_private_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Planted `perf_pending_nav_target` and private manager keys are purged with 0 SQL for unauth and Driver."""
    planted_private: dict[str, Any] = {
        "perf_pending_nav_target": {
            "subview": "Driver Scorecards",
            "driver_key": "scheduler:blake",
            "source": "Tampered",
        },
        "perf_active_subview": "Driver Scorecards",
        "_perf_internal_cache": "secret",
        "perf_overview_search": "Blake",
        "scorecard_driver_key": "scheduler:blake",
        "coaching_manager_notes": "PRIVATE_COACHING_CANARY_36B",
        "samsara_last_preview_meta": {"actor": "mgr@example.com"},
        "perf_exc_custom_reason": "Late return",
        "ranking_policy_config": {"enabled": True},
    }

    # 1. Unauthenticated session with planted keys -> gate blocks & purges all private keys
    _install_fake_streamlit_widgets(monkeypatch)
    st.session_state.update(planted_private)
    perf_mock = MagicMock()
    monkeypatch.setattr(app_module, "render_performance_tab", perf_mock)

    app_module.main()

    perf_mock.assert_not_called()
    for key in planted_private:
        assert key not in st.session_state, f"Unauth leaked {key}"

    # 2. Driver session (already hydrated as non-manager) with planted keys -> 3 tabs & all purged
    _install_fake_streamlit_widgets(monkeypatch)
    seen_tab_labels: list[list[str]] = []
    monkeypatch.setattr(
        st,
        "tabs",
        lambda labels: (
            seen_tab_labels.append(list(labels)) or [_DummyCtx() for _ in labels]
        ),
    )
    st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    st.session_state[SESSION_PASSCODE_VERSION_KEY] = 2
    st.session_state["initialized_from_disk"] = True
    st.session_state["_hydrated_for_manager"] = False
    st.session_state.update(planted_private)
    sample = _make_sample_schedule()

    async def _fake_verify_ok(*_a: Any, **_kw: Any) -> AuthContext:
        return AuthContext.driver(passcode_version=2)

    monkeypatch.setattr(app_module, "verify_session_passcode_current", _fake_verify_ok)
    monkeypatch.setattr(
        app_module,
        "_init_session_state",
        lambda: st.session_state.update(
            {"schedule_result": sample, "db_read_error": False}
        ),
    )
    monkeypatch.setattr(app_module, "_inject_custom_ui_styles", MagicMock())
    monkeypatch.setattr(app_module, "_render_top_hub_banner", MagicMock())
    monkeypatch.setattr(app_module, "render_sidebar", MagicMock())
    monkeypatch.setattr(app_module, "_get_published_schedule_blocks", list)
    monkeypatch.setattr(app_module, "_render_master_schedule_section", MagicMock())
    monkeypatch.setattr(
        app_module, "_render_individual_driver_schedule_view", MagicMock()
    )
    monkeypatch.setattr(app_module, "_render_shift_swap_portal_tab", MagicMock())
    monkeypatch.setattr(app_module, "render_performance_tab", perf_mock)

    app_module.main()

    assert len(seen_tab_labels) == 1
    assert len(seen_tab_labels[0]) == 3
    perf_mock.assert_not_called()
    for key in planted_private:
        assert key not in st.session_state, f"Driver session leaked {key}"


# ---------------------------------------------------------------------------
# Sidebar Auth, Factory Reset Confirmation, Degraded Mode & Download Gate
# ---------------------------------------------------------------------------


def test_sidebar_hides_excel_download_when_unauthenticated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded = _install_fake_streamlit_widgets(monkeypatch)
    sample = _make_sample_schedule()
    st.session_state["cycle_dates"] = sample.cycle_dates
    st.session_state["schedule_result"] = sample
    st.session_state["config"] = sample.config

    export_mock = MagicMock(return_value=b"xlsx")
    monkeypatch.setattr(sidebar_mod, "_cached_export_schedule_excel", export_mock)

    sidebar_mod.render_sidebar(cd=sample.cycle_dates, published_blocks=[])

    export_mock.assert_not_called()
    assert recorded["download_buttons"] == []


@pytest.mark.parametrize(
    "with_pin", [False, True], ids=["driver_no_pin", "driver_with_pin"]
)
def test_sidebar_hides_manager_excel_workbook_from_drivers(
    monkeypatch: pytest.MonkeyPatch,
    with_pin: bool,
) -> None:
    """
    The `.xlsx` workbook names called-out drivers and carries every driver's targets, boosts,
    and custom notes, so Drivers (with or without a verified PIN) never receive it.
    """
    recorded = _install_fake_streamlit_widgets(monkeypatch)
    sample = _make_sample_schedule(
        grid_lookup={(0, "101", "Morning"): "CALLED OUT: Alice"},
    )
    st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    st.session_state[SESSION_PASSCODE_VERSION_KEY] = 2
    if with_pin:
        st.session_state[SESSION_DRIVER_NAME_KEY] = "Bob"
        st.session_state[SESSION_DRIVER_PIN_VERSION_KEY] = 1
    st.session_state["cycle_dates"] = sample.cycle_dates
    st.session_state["schedule_result"] = sample
    st.session_state["config"] = sample.config

    export_mock = MagicMock(return_value=b"xlsx")
    monkeypatch.setattr(sidebar_mod, "_cached_export_schedule_excel", export_mock)

    sidebar_mod.render_sidebar(cd=sample.cycle_dates, published_blocks=[])

    export_mock.assert_not_called()
    assert recorded["download_buttons"] == []


def test_sidebar_manager_factory_reset_requires_confirmation_and_degraded_disables_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded = _install_fake_streamlit_widgets(
        monkeypatch,
        checkbox_values={"sidebar_confirm_factory_reset": False},
    )
    sample = _make_sample_schedule()
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "mgr@example.com"
    st.session_state["cycle_dates"] = sample.cycle_dates
    st.session_state["schedule_result"] = sample
    st.session_state["config"] = sample.config
    st.session_state["fleet"] = sample.fleet
    st.session_state["drivers"] = sample.driver_profiles
    st.session_state["db_read_error"] = True

    monkeypatch.setattr(
        sidebar_mod,
        "_cached_export_schedule_excel",
        lambda _tok, _res, **_kw: b"xlsx-bytes",
    )

    sidebar_mod.render_sidebar(cd=sample.cycle_dates, published_blocks=[])

    btn_by_label = {b["label"]: b for b in recorded["buttons"]}
    assert btn_by_label["🔄 Factory Reset"]["disabled"] is True
    assert btn_by_label["🚀 Solve Schedule"]["disabled"] is True
    assert btn_by_label["🔄 Rotate Shared App Passcode"]["disabled"] is True
    assert btn_by_label["🔑 Clear Selected Driver PIN"]["disabled"] is True
    assert btn_by_label["📌 Save Current Schedule to History"]["disabled"] is True
    assert len(recorded["download_buttons"]) == 1


@pytest.mark.parametrize(
    ("published_starts", "expected_preceding_start"),
    [
        # Gap (Dec 20 – Jan 2 unpublished): no block may carry its trailing streak into Jan 3.
        ([date(2026, 12, 6)], None),
        # Contiguous block ending Jan 2 is the only valid preceding block.
        ([date(2026, 12, 6), date(2026, 12, 20)], date(2026, 12, 20)),
    ],
)
def test_sidebar_draft_solve_attaches_only_immediately_preceding_block(
    monkeypatch: pytest.MonkeyPatch,
    published_starts: list[date],
    expected_preceding_start: date | None,
) -> None:
    _install_fake_streamlit_widgets(
        monkeypatch, button_clicks={"🚀 Solve Schedule": True}
    )
    monkeypatch.setattr(
        st,
        "radio",
        lambda _l, options, **kw: (
            "draft" if kw.get("key") == "sidebar_solve_target_radio" else options[0]
        ),
    )
    monkeypatch.setattr(st, "rerun", MagicMock())

    draft_base = _make_sample_schedule(week1_start=date(2027, 1, 3))
    published = [
        (
            start.isoformat(),
            f"Cycle {start}",
            _make_sample_schedule(week1_start=start),
            idx == 0,
        )
        for idx, start in enumerate(published_starts)
    ]
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "mgr@example.com"
    st.session_state["cycle_dates"] = draft_base.cycle_dates
    st.session_state["schedule_result"] = draft_base
    st.session_state["config"] = draft_base.config
    st.session_state["fleet"] = draft_base.fleet
    st.session_state["drivers"] = draft_base.driver_profiles
    st.session_state["draft_payload"] = None
    st.session_state["db_read_error"] = False

    solver_kwargs: list[dict[str, Any]] = []

    class _FakeSolver:
        def __init__(self, **kwargs: Any) -> None:
            solver_kwargs.append(kwargs)

        def solve(self, anchor_to_reference: bool = False) -> ScheduleResult:
            return _make_sample_schedule(week1_start=date(2027, 1, 3))

    monkeypatch.setattr(sidebar_mod, "FleetScheduleSolver", _FakeSolver)
    monkeypatch.setattr(
        sidebar_mod, "_save_draft_bundle_to_db", MagicMock(return_value=None)
    )
    monkeypatch.setattr(
        sidebar_mod,
        "_load_live_ranking_snapshots_for_solve_async",
        lambda *_a, **_kw: None,
    )
    monkeypatch.setattr(sidebar_mod, "run_async", lambda value: value)
    monkeypatch.setattr(sidebar_mod, "_refresh_session_cache_from_db", MagicMock())
    monkeypatch.setattr(
        sidebar_mod,
        "_cached_export_schedule_excel",
        lambda _tok, _res, **_kw: b"xlsx-bytes",
    )

    sidebar_mod.render_sidebar(cd=draft_base.cycle_dates, published_blocks=published)

    assert len(solver_kwargs) == 1
    attached = solver_kwargs[0]["preceding_published_block"]
    if expected_preceding_start is None:
        assert attached is None
    else:
        assert attached is not None
        assert attached.cycle_dates.week1_start == expected_preceding_start


def test_sidebar_revision_token_changes_when_grid_changes() -> None:
    res1 = _make_sample_schedule(grid_lookup={(0, "101", "Morning"): "Alice"})
    res2 = _make_sample_schedule(grid_lookup={(0, "101", "Morning"): "Bob"})
    assert sidebar_mod._compute_schedule_revision_token(
        res1
    ) != sidebar_mod._compute_schedule_revision_token(res2)


@pytest.mark.parametrize("use_rank_mode", [True, False])
def test_sidebar_rank_priority_toggle_wires_draft_snapshots(
    monkeypatch: pytest.MonkeyPatch,
    use_rank_mode: bool,
) -> None:
    """Sidebar Rank-Prioritized toggle updates config and forwards live snapshots only when ON."""
    from src.ranking_engine import evaluate_driver_rankings

    _install_fake_streamlit_widgets(
        monkeypatch,
        button_clicks={"🚀 Solve Schedule": True},
        checkbox_values={"sidebar_use_rank_priority_mode": use_rank_mode},
    )
    monkeypatch.setattr(
        st,
        "radio",
        lambda _l, options, **kw: (
            "draft" if kw.get("key") == "sidebar_solve_target_radio" else options[0]
        ),
    )
    monkeypatch.setattr(st, "rerun", MagicMock())

    draft_base = _make_sample_schedule(week1_start=date(2027, 1, 3))
    expected_snaps = evaluate_driver_rankings(draft_base.driver_profiles)
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "mgr@example.com"
    st.session_state["cycle_dates"] = draft_base.cycle_dates
    st.session_state["schedule_result"] = draft_base
    st.session_state["config"] = draft_base.config
    st.session_state["fleet"] = draft_base.fleet
    st.session_state["drivers"] = draft_base.driver_profiles
    st.session_state["draft_payload"] = None
    st.session_state["db_read_error"] = False

    solver_kwargs: list[dict[str, Any]] = []

    class _FakeSolver:
        def __init__(self, **kwargs: Any) -> None:
            solver_kwargs.append(kwargs)

        def solve(self, anchor_to_reference: bool = False) -> ScheduleResult:
            return _make_sample_schedule(week1_start=date(2027, 1, 3))

    monkeypatch.setattr(sidebar_mod, "FleetScheduleSolver", _FakeSolver)
    monkeypatch.setattr(
        sidebar_mod, "_save_draft_bundle_to_db", MagicMock(return_value=None)
    )
    monkeypatch.setattr(
        sidebar_mod,
        "_load_live_ranking_snapshots_for_solve_async",
        lambda *_a, **_kw: expected_snaps,
        raising=False,
    )
    monkeypatch.setattr(sidebar_mod, "run_async", lambda value: value)
    monkeypatch.setattr(sidebar_mod, "_refresh_session_cache_from_db", MagicMock())
    monkeypatch.setattr(
        sidebar_mod,
        "_cached_export_schedule_excel",
        lambda _tok, _res, **_kw: b"xlsx-bytes",
    )

    sidebar_mod.render_sidebar(cd=draft_base.cycle_dates, published_blocks=[])

    assert len(solver_kwargs) == 1
    assert solver_kwargs[0]["config"].use_rank_priority_mode is use_rank_mode
    if use_rank_mode:
        assert solver_kwargs[0]["ranking_snapshots"] == expected_snaps
    else:
        assert solver_kwargs[0]["ranking_snapshots"] is None


# ---------------------------------------------------------------------------
# Individual Schedule Role Privacy, DB Warning & Pickup Badge Accuracy
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("auth_ctx", "target_driver", "expected"),
    [
        (AuthContext.unauthenticated(), "Alice", False),
        (AuthContext.driver(passcode_version=1), "Alice", False),
        (
            AuthContext.driver(
                passcode_version=1,
                driver_name="Bob",
                driver_pin_verified=True,
                driver_pin_version=1,
            ),
            "Alice",
            False,
        ),
        (
            AuthContext.driver(
                passcode_version=1,
                driver_name="Alice",
                driver_pin_verified=True,
                driver_pin_version=1,
            ),
            "Alice",
            True,
        ),
        (AuthContext.manager("mgr@example.com"), "Alice", True),
    ],
)
def test_individual_schedule_private_details_role_matrix(
    auth_ctx: AuthContext,
    target_driver: str,
    expected: bool,
) -> None:
    assert (
        indiv_mod._can_view_driver_private_details(target_driver, auth_ctx) is expected
    )


def test_individual_schedule_db_error_logs_and_shows_warning_banner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded = _install_fake_streamlit_widgets(monkeypatch)

    async def _boom(*_a: Any, **_kw: Any) -> list[Any]:
        raise OperationalError("SELECT 1", {}, RuntimeError("connection dropped"))

    monkeypatch.setattr(indiv_mod, "_execute_list_call_out_records", _boom)

    result = indiv_mod._get_driver_callouts_by_date(
        "Alice",
        auth_context=AuthContext.manager("mgr@example.com"),
    )

    assert result == {}
    assert any(
        "Unable to load personal call-out records" in w for w in recorded["warnings"]
    )


def test_individual_dataframe_masks_callout_for_unverified_driver_and_fixes_non_sunday_weekday() -> (
    None
):
    # 2026-06-03 is a Wednesday (calendar_weekday_idx == 3); Cara is available only on Wednesday (3)
    res = _make_sample_schedule(
        week1_start=date(2026, 6, 3),
        driver_lookup={
            ("Cara", 0): ("CALLED OUT (Afternoon)", "101"),
            ("Cara", 1): ("OFF", "—"),
        },
    )

    unverified_df = indiv_mod._build_individual_dataframe(
        res,
        "Cara",
        driver_callouts_by_date={},
        show_private_details=False,
    )
    assert "CALLED OUT" not in str(unverified_df.iloc[0]["Status"])
    assert unverified_df.iloc[0]["Availability"] == "✅ Available"
    assert unverified_df.iloc[1]["Availability"] == "🚫 Unavailable"

    manager_df = indiv_mod._build_individual_dataframe(
        res,
        "Cara",
        driver_callouts_by_date={},
        show_private_details=True,
    )
    assert "CALLED OUT" in str(manager_df.iloc[0]["Status"])


def test_available_for_pickup_badge_matching_positive_and_negative() -> None:
    # Alice: Morning, NOT 2-person qualified
    # Bob: Morning, 2-person qualified
    # Day 0: zero open slots -> False for both
    # Day 1: Morning solo van 101 OPEN -> True for Alice & Bob
    # Day 2: Afternoon solo van 101 OPEN -> False for Alice & Bob (shift mismatch)
    # Day 3: Morning 2-person van 107 (Seat 2) OPEN -> False for Alice, True for Bob
    # Day 4: Morning solo van 101 OPEN, but Alice is already working -> False for Alice, True for Bob
    res = _make_sample_schedule(
        grid_lookup={
            (1, "101", "Morning"): "OPEN (Unfilled)",
            (2, "101", "Afternoon"): "OPEN (Unfilled)",
            (3, "107", "Morning (Seat 2)"): "OPEN (Unfilled)",
            (4, "101", "Morning"): "OPEN (Unfilled)",
        },
        driver_lookup={
            ("Alice", 4): ("Morning", "107"),
        },
    )
    alice = next(d for d in res.driver_profiles if d.name == "Alice")
    bob = next(d for d in res.driver_profiles if d.name == "Bob")

    assert indiv_mod._has_eligible_open_pickup_slot(res, alice, 0) is False
    assert indiv_mod._has_eligible_open_pickup_slot(res, bob, 0) is False

    assert indiv_mod._has_eligible_open_pickup_slot(res, alice, 1) is True
    assert indiv_mod._has_eligible_open_pickup_slot(res, bob, 1) is True

    assert indiv_mod._has_eligible_open_pickup_slot(res, alice, 2) is False
    assert indiv_mod._has_eligible_open_pickup_slot(res, bob, 2) is False

    assert indiv_mod._has_eligible_open_pickup_slot(res, alice, 3) is False
    assert indiv_mod._has_eligible_open_pickup_slot(res, bob, 3) is True

    assert indiv_mod._has_eligible_open_pickup_slot(res, alice, 4) is False
    assert indiv_mod._has_eligible_open_pickup_slot(res, bob, 4) is True


def test_individual_view_blocks_unauthenticated_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded = _install_fake_streamlit_widgets(monkeypatch)
    sample = _make_sample_schedule()

    indiv_mod._render_individual_driver_schedule_view(sample, driver_name="Alice")

    assert any("passcode" in w.lower() for w in recorded["warnings"])
    assert recorded["markdown"] == []


def test_individual_view_renders_for_pin_verified_driver(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded = _install_fake_streamlit_widgets(monkeypatch)
    st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    st.session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    st.session_state[SESSION_DRIVER_NAME_KEY] = "Alice"
    st.session_state[SESSION_DRIVER_PIN_VERSION_KEY] = 1

    sample = _make_sample_schedule(
        grid_lookup={(0, "101", "Morning"): "Alice"},
        driver_lookup={("Alice", 0): ("Morning", "101")},
    )

    async def _empty_callouts(*_a: Any, **_kw: Any) -> list[Any]:
        return []

    monkeypatch.setattr(indiv_mod, "_execute_list_call_out_records", _empty_callouts)
    monkeypatch.setattr(st, "dataframe", lambda *_a, **_kw: None)

    indiv_mod._render_individual_driver_schedule_view(sample, driver_name="Alice")

    assert any("driver-kpi-ribbon" in m for m in recorded["markdown"])
    assert any("Scheduled Day Off" in m for m in recorded["markdown"])
    assert not any("Available for Pickup" in m for m in recorded["markdown"])


# ---------------------------------------------------------------------------
# Background `_bg_loop` Plain-Dict `session_state` Snapshot & Sync-Back Tests
# ---------------------------------------------------------------------------


def test_app_passcode_gate_passes_plain_dict_snapshot_and_syncs_grant_and_kickout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1) authenticate_app_passcode: plain dict passed, granted keys synced back to st.session_state
    _install_fake_streamlit_widgets(monkeypatch)
    seen_states: list[Any] = []
    rerun_mock = MagicMock()

    monkeypatch.setattr(
        st,
        "text_input",
        lambda _l, **kw: "good-pass" if kw.get("key") == "entry_passcode_input" else "",
    )
    monkeypatch.setattr(
        st, "form_submit_button", lambda label, **_kw: "Enter Scheduler" in label
    )
    monkeypatch.setattr(st, "rerun", rerun_mock)

    async def _fake_auth_passcode(
        candidate: str, *, session_state: Any = None, **_kw: Any
    ) -> tuple[bool, str]:
        seen_states.append(session_state)
        assert candidate == "good-pass"
        assert type(session_state) is dict
        assert session_state is not st.session_state
        session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
        session_state[SESSION_PASSCODE_VERSION_KEY] = 3
        return (True, "")

    monkeypatch.setattr(app_module, "authenticate_app_passcode", _fake_auth_passcode)
    app_module._render_entry_passcode_gate()

    assert len(seen_states) == 1
    assert st.session_state[SESSION_PASSCODE_VERIFIED_KEY] is True
    assert st.session_state[SESSION_PASSCODE_VERSION_KEY] == 3
    rerun_mock.assert_called_once()

    # 2) verify_session_passcode_current: plain dict passed, kickout removals synced back to st.session_state
    st.session_state[SESSION_DRIVER_NAME_KEY] = "Alice"
    st.session_state[SESSION_DRIVER_PIN_VERSION_KEY] = 1
    verify_states: list[Any] = []

    async def _fake_verify_kickout(
        *_a: Any, session_state: Any = None, **_kw: Any
    ) -> AuthContext:
        verify_states.append(session_state)
        assert type(session_state) is dict
        assert session_state is not st.session_state
        assert session_state[SESSION_PASSCODE_VERSION_KEY] == 3
        session_state[SESSION_PASSCODE_VERIFIED_KEY] = False
        session_state.pop(SESSION_PASSCODE_VERSION_KEY, None)
        session_state.pop(SESSION_DRIVER_NAME_KEY, None)
        session_state.pop(SESSION_DRIVER_PIN_VERSION_KEY, None)
        raise AuthorizationError("Passcode rotated.")

    monkeypatch.setattr(
        app_module, "verify_session_passcode_current", _fake_verify_kickout
    )
    monkeypatch.setattr(app_module, "_render_entry_passcode_gate", MagicMock())

    assert app_module._enforce_entry_passcode_gate() is False
    assert len(verify_states) == 1
    assert st.session_state[SESSION_PASSCODE_VERIFIED_KEY] is False
    assert SESSION_PASSCODE_VERSION_KEY not in st.session_state
    assert SESSION_DRIVER_NAME_KEY not in st.session_state
    assert SESSION_DRIVER_PIN_VERSION_KEY not in st.session_state


def _run_main_as_pin_verified_driver(
    monkeypatch: pytest.MonkeyPatch,
    pin_status_lookup: Any,
) -> dict[str, Any]:
    """
    Runs `app.main()` for a passcode-current Driver whose session holds a verified PIN
    (Alice, pin_version=1), with `get_driver_pin_status` replaced by `pin_status_lookup`.
    Returns what the Individual Schedule tab saw when it rendered, plus the recorded widgets.
    """
    recorded = _install_fake_streamlit_widgets(monkeypatch)
    st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    st.session_state[SESSION_PASSCODE_VERSION_KEY] = 2
    st.session_state[SESSION_DRIVER_NAME_KEY] = "Alice"
    st.session_state[SESSION_DRIVER_PIN_VERSION_KEY] = 1
    st.session_state["db_read_error"] = False
    sample = _make_sample_schedule()

    async def _fake_verify_passcode_ok(*_a: Any, **_kw: Any) -> AuthContext:
        return AuthContext.driver(passcode_version=2)

    seen: dict[str, Any] = {"recorded": recorded}

    def _capture_individual_tab(*_a: Any, **_kw: Any) -> None:
        seen["tab_ctx"] = get_current_auth_context()

    monkeypatch.setattr(
        app_module, "verify_session_passcode_current", _fake_verify_passcode_ok
    )
    monkeypatch.setattr(auth_mod, "get_driver_pin_status", pin_status_lookup)
    monkeypatch.setattr(
        app_module,
        "_init_session_state",
        lambda: st.session_state.update({"schedule_result": sample}),
    )
    monkeypatch.setattr(app_module, "_inject_custom_ui_styles", MagicMock())
    monkeypatch.setattr(app_module, "_render_top_hub_banner", MagicMock())
    monkeypatch.setattr(app_module, "render_sidebar", MagicMock())
    monkeypatch.setattr(app_module, "_get_published_schedule_blocks", list)
    monkeypatch.setattr(app_module, "_render_master_schedule_section", MagicMock())
    monkeypatch.setattr(
        app_module, "_render_individual_driver_schedule_view", _capture_individual_tab
    )
    monkeypatch.setattr(app_module, "_render_shift_swap_portal_tab", MagicMock())

    app_module.main()
    return seen


@pytest.mark.parametrize(
    ("label", "db_status", "expect_signed_out"),
    [
        (
            "pin_cleared_by_manager",
            DriverPinStatus(
                driver_name="Alice",
                has_pin=False,
                pin_version=None,
                updated_at=None,
                reset_by="mgr@example.com",
            ),
            True,
        ),
        (
            "pin_replaced_or_re_registered",
            DriverPinStatus(
                driver_name="Alice",
                has_pin=True,
                pin_version=3,
                updated_at=None,
                reset_by=None,
            ),
            True,
        ),
        (
            "pin_unchanged",
            DriverPinStatus(
                driver_name="Alice",
                has_pin=True,
                pin_version=1,
                updated_at=None,
                reset_by=None,
            ),
            False,
        ),
    ],
)
def test_gate_signs_out_driver_pin_session_after_manager_reset(
    monkeypatch: pytest.MonkeyPatch,
    label: str,
    db_status: DriverPinStatus,
    expect_signed_out: bool,
) -> None:
    """
    Every rerun re-checks a PIN-verified Driver's `pin_version` before any tab renders. After a
    Manager reset the stale PIN identity is dropped with a notice, so the tabs already see an
    unverified Driver on that same click; the still-current passcode keeps the shared views open.
    """
    looked_up: list[str] = []

    async def _fake_pin_status(driver_name: str, **_kw: Any) -> DriverPinStatus:
        looked_up.append(driver_name)
        return db_status

    seen = _run_main_as_pin_verified_driver(monkeypatch, _fake_pin_status)
    recorded = seen["recorded"]

    assert looked_up == ["Alice"]
    assert "tab_ctx" in seen, "shared Driver views should still render"
    assert st.session_state[SESSION_PASSCODE_VERIFIED_KEY] is True
    assert st.session_state[SESSION_PASSCODE_VERSION_KEY] == 2
    if expect_signed_out:
        assert seen["tab_ctx"].driver_pin_verified is False
        assert SESSION_DRIVER_NAME_KEY not in st.session_state
        assert SESSION_DRIVER_PIN_VERSION_KEY not in st.session_state
        assert any("reset or updated" in w for w in recorded["warnings"])
    else:
        assert seen["tab_ctx"].driver_pin_verified is True
        assert st.session_state[SESSION_DRIVER_NAME_KEY] == "Alice"
        assert st.session_state[SESSION_DRIVER_PIN_VERSION_KEY] == 1
        assert recorded["warnings"] == []


def test_gate_db_error_during_pin_check_locks_personal_details_but_keeps_shared_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    If the PIN-version lookup fails, the PIN identity is dropped (fail-closed for personal data)
    but the Driver keeps the passcode-level views, and `db_read_error` is left alone so a blip
    cannot pin the hydrated session in read-only mode.
    """

    async def _db_down(*_a: Any, **_kw: Any) -> DriverPinStatus:
        raise OperationalError("SELECT 1", {}, RuntimeError("connection dropped"))

    seen = _run_main_as_pin_verified_driver(monkeypatch, _db_down)
    recorded = seen["recorded"]

    assert seen["tab_ctx"].driver_pin_verified is False
    assert SESSION_DRIVER_NAME_KEY not in st.session_state
    assert SESSION_DRIVER_PIN_VERSION_KEY not in st.session_state
    assert st.session_state[SESSION_PASSCODE_VERIFIED_KEY] is True
    assert any(
        "couldn't confirm your driver pin" in w.lower() for w in recorded["warnings"]
    )
    assert st.session_state.get("db_read_error") is False


def test_driver_pin_gate_passes_plain_dict_snapshot_for_verify_and_register(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1) authenticate_driver_pin (existing PIN)
    rec1 = _install_fake_streamlit_widgets(
        monkeypatch,
        button_clicks={"🔓 Verify My Driver PIN": True},
    )
    st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    st.session_state[SESSION_PASSCODE_VERSION_KEY] = 2
    rerun_mock = MagicMock()
    monkeypatch.setattr(st, "rerun", rerun_mock)
    monkeypatch.setattr(st, "text_input", lambda *_a, **_kw: "1234")

    async def _status_has_pin(_name: str) -> DriverPinStatus:
        return DriverPinStatus(
            driver_name="Alice",
            has_pin=True,
            pin_version=1,
            updated_at=None,
            reset_by=None,
        )

    async def _fake_auth_pin(
        name: str, pin: str, *, session_state: Any = None, **_kw: Any
    ) -> tuple[bool, str]:
        assert name == "Alice"
        assert pin == "1234"
        assert type(session_state) is dict
        assert session_state is not st.session_state
        assert session_state[SESSION_PASSCODE_VERSION_KEY] == 2
        session_state[SESSION_DRIVER_NAME_KEY] = "Alice"
        session_state[SESSION_DRIVER_PIN_VERSION_KEY] = 1
        return (True, "")

    monkeypatch.setattr(indiv_mod, "get_driver_pin_status", _status_has_pin)
    monkeypatch.setattr(indiv_mod, "authenticate_driver_pin", _fake_auth_pin)

    indiv_mod._render_driver_pin_gate("Alice", key_prefix="indiv")

    assert st.session_state[SESSION_DRIVER_NAME_KEY] == "Alice"
    assert st.session_state[SESSION_DRIVER_PIN_VERSION_KEY] == 1
    assert {"key": "indiv_drv_pin_verify_form_Alice", "clear_on_submit": True} in rec1[
        "forms"
    ]
    rerun_mock.assert_called_once()

    # 2) register_driver_pin (first-time setup)
    st.session_state.pop(SESSION_DRIVER_NAME_KEY, None)
    st.session_state.pop(SESSION_DRIVER_PIN_VERSION_KEY, None)
    rec2 = _install_fake_streamlit_widgets(
        monkeypatch,
        button_clicks={"🛡️ Register My Driver PIN": True},
    )
    rerun_mock2 = MagicMock()
    monkeypatch.setattr(st, "rerun", rerun_mock2)
    monkeypatch.setattr(st, "text_input", lambda *_a, **_kw: "5678")

    async def _status_no_pin(_name: str) -> DriverPinStatus:
        return DriverPinStatus(
            driver_name="Bob",
            has_pin=False,
            pin_version=None,
            updated_at=None,
            reset_by=None,
        )

    async def _fake_reg_pin(
        name: str, pin: str, *, session_state: Any = None, **_kw: Any
    ) -> DriverPinStatus:
        assert name == "Bob"
        assert pin == "5678"
        assert type(session_state) is dict
        assert session_state is not st.session_state
        assert session_state[SESSION_PASSCODE_VERSION_KEY] == 2
        session_state[SESSION_DRIVER_NAME_KEY] = "Bob"
        session_state[SESSION_DRIVER_PIN_VERSION_KEY] = 1
        return DriverPinStatus(
            driver_name="Bob",
            has_pin=True,
            pin_version=1,
            updated_at=None,
            reset_by=None,
        )

    monkeypatch.setattr(indiv_mod, "get_driver_pin_status", _status_no_pin)
    monkeypatch.setattr(indiv_mod, "register_driver_pin", _fake_reg_pin)

    indiv_mod._render_driver_pin_gate("Bob", key_prefix="indiv")

    assert st.session_state[SESSION_DRIVER_NAME_KEY] == "Bob"
    assert st.session_state[SESSION_DRIVER_PIN_VERSION_KEY] == 1
    assert {"key": "indiv_drv_pin_setup_form_Bob", "clear_on_submit": True} in rec2[
        "forms"
    ]
    rerun_mock2.assert_called_once()


def test_app_and_individual_schedule_reuse_canonical_auth_snapshot_helpers() -> None:
    """Task 33: `app.py` and `individual_schedule.py` share `src.auth` snapshot/sync helpers."""
    for mod in (app_module, indiv_mod):
        assert mod.snapshot_auth_session_state is auth_mod.snapshot_auth_session_state
        assert mod.sync_auth_session_state is auth_mod.sync_auth_session_state
        assert not hasattr(mod, "_AUTH_SESSION_KEYS")
        assert not hasattr(mod, "_snapshot_auth_session_state")
        assert not hasattr(mod, "_sync_auth_session_state")


def test_sidebar_auth_forms_clear_on_submit_and_unlock_hydrates_manager_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 34: Sidebar auth forms clear on submit and Manager unlock immediately hydrates DB cache."""
    sample = _make_sample_schedule()
    st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    st.session_state[SESSION_PASSCODE_VERSION_KEY] = 2
    st.session_state["cycle_dates"] = sample.cycle_dates
    st.session_state["schedule_result"] = sample
    st.session_state["config"] = sample.config
    st.session_state["fleet"] = sample.fleet
    st.session_state["drivers"] = sample.driver_profiles

    recorded = _install_fake_streamlit_widgets(
        monkeypatch,
        button_clicks={"🔓 Unlock Manager Mode": True},
    )
    inputs = {
        "mgr_login_email_input": "mgr@example.com",
        "mgr_login_pin_input": "987654",
    }
    monkeypatch.setattr(
        st, "text_input", lambda _l, **kw: inputs.get(str(kw.get("key")), "")
    )
    hydrate_calls: list[AuthContext | None] = []
    monkeypatch.setattr(
        sidebar_mod,
        "_refresh_session_cache_from_db",
        lambda *, auth_context=None: hydrate_calls.append(auth_context),
    )
    rerun_mock = MagicMock()
    monkeypatch.setattr(st, "rerun", rerun_mock)

    sidebar_mod.render_sidebar(cd=sample.cycle_dates, published_blocks=[])

    assert {"key": "sidebar_manager_login_form", "clear_on_submit": True} in recorded[
        "forms"
    ]
    assert len(hydrate_calls) == 1
    assert hydrate_calls[0] is not None
    assert hydrate_calls[0].is_manager is True
    assert hydrate_calls[0].manager_email == "mgr@example.com"
    rerun_mock.assert_called_once()

    # Now in Manager Mode, confirm the passcode rotation form also uses clear_on_submit=True.
    recorded_mgr = _install_fake_streamlit_widgets(monkeypatch)
    monkeypatch.setattr(
        sidebar_mod,
        "_cached_export_schedule_excel",
        lambda _tok, _res, **_kw: b"xlsx-bytes",
    )
    sidebar_mod.render_sidebar(cd=sample.cycle_dates, published_blocks=[])
    assert {
        "key": "sidebar_rotate_passcode_form",
        "clear_on_submit": True,
    } in recorded_mgr["forms"]


def test_sidebar_freeze_dropdown_save_error_shows_sanitized_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 34: Mid-cycle freeze dropdown DB failures show a sanitized st.error instead of crashing."""
    recorded = _install_fake_streamlit_widgets(monkeypatch)
    sample = _make_sample_schedule()
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "mgr@example.com"
    st.session_state["cycle_dates"] = sample.cycle_dates
    st.session_state["schedule_result"] = sample
    st.session_state["config"] = sample.config
    st.session_state["fleet"] = sample.fleet
    st.session_state["drivers"] = sample.driver_profiles
    st.session_state["db_read_error"] = False

    monkeypatch.setattr(
        st,
        "selectbox",
        lambda label, options, index=0, **_kw: (
            options[1]
            if "Effective Date" in label and len(options) > 1
            else options[index]
        ),
    )
    monkeypatch.setattr(
        sidebar_mod,
        "_persist_and_sync_state",
        MagicMock(
            side_effect=OperationalError("UPDATE", {}, RuntimeError("db offline"))
        ),
    )
    monkeypatch.setattr(
        sidebar_mod,
        "_cached_export_schedule_excel",
        lambda _tok, _res, **_kw: b"xlsx-bytes",
    )

    sidebar_mod.render_sidebar(cd=sample.cycle_dates, published_blocks=[])

    assert any(
        "Unable to save the effective freeze date" in err for err in recorded["errors"]
    )


def test_individual_schedule_masks_called_out_codriver_for_drivers_and_shows_for_managers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 35: 2-crew called-out partner names are masked in cards/table for non-Managers."""
    sample = _make_sample_schedule(
        grid_lookup={
            (0, "107", "Morning"): "Bob",
            (0, "107", "Morning (Seat 2)"): "CALLED OUT: Alice",
        },
        driver_lookup={
            ("Bob", 0): ("Morning", "107"),
            ("Alice", 0): ("CALLED OUT (Morning)", "107"),
        },
    )

    # Driver (even with PIN verified for self) must not see Alice's name on Bob's partner slot.
    driver_ctx = AuthContext.driver(
        passcode_version=1,
        driver_name="Bob",
        driver_pin_verified=True,
        driver_pin_version=1,
    )
    recorded_driver = _install_fake_streamlit_widgets(monkeypatch)
    df_driver = indiv_mod._build_individual_dataframe(
        sample,
        "Bob",
        driver_callouts_by_date={},
        show_private_details=True,
        auth_context=driver_ctx,
    )
    indiv_mod._render_driver_calendar_weeks_html(
        sample,
        "Bob",
        driver_callouts_by_date={},
        show_private_details=True,
        auth_context=driver_ctx,
    )
    day0_veh_driver = str(df_driver.iloc[0]["Assigned Vehicle"])
    cards_driver = "\n".join(recorded_driver["markdown"])
    assert "Alice" not in day0_veh_driver
    assert "CALLED OUT" in day0_veh_driver
    assert "Alice" not in cards_driver
    assert "CALLED OUT" in cards_driver

    # Dispatch Manager sees full partner attribution in both table and cards.
    mgr_ctx = AuthContext.manager("mgr@example.com")
    recorded_mgr = _install_fake_streamlit_widgets(monkeypatch)
    df_mgr = indiv_mod._build_individual_dataframe(
        sample,
        "Bob",
        driver_callouts_by_date={},
        show_private_details=True,
        auth_context=mgr_ctx,
    )
    indiv_mod._render_driver_calendar_weeks_html(
        sample,
        "Bob",
        driver_callouts_by_date={},
        show_private_details=True,
        auth_context=mgr_ctx,
    )
    day0_veh_mgr = str(df_mgr.iloc[0]["Assigned Vehicle"])
    cards_mgr = "\n".join(recorded_mgr["markdown"])
    assert "Alice" in day0_veh_mgr
    assert "Alice" in cards_mgr


def test_master_board_blocks_unauthenticated_and_clamps_driver_manager_escalation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 35: Master Board rejects unauthenticated callers and prevents Driver escalation."""
    sample = _make_sample_schedule(
        grid_lookup={(0, "101", "Morning"): "CALLED OUT: Alice"},
    )

    # Unauthenticated visitor is blocked before rendering any table/HTML.
    recorded_unauth = _install_fake_streamlit_widgets(monkeypatch)
    master_mod._render_master_schedule_section(res=sample, is_manager=True)
    assert any(
        "passcode verification is required" in w.lower()
        for w in recorded_unauth["warnings"]
    )
    assert recorded_unauth["markdown"] == []

    # Passcode-verified Driver cannot escalate even if caller passes is_manager=True.
    st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    st.session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    recorded_drv = _install_fake_streamlit_widgets(monkeypatch)
    master_mod._render_master_schedule_section(
        res=sample,
        is_manager=True,
        verified_driver_name="Alice",
    )
    rendered_html = "\n".join(recorded_drv["markdown"])
    assert "CALLED OUT" in rendered_html
    assert "Alice" not in rendered_html


# ---------------------------------------------------------------------------
# Task 1: Driver Auto-Refresh on Newer DB saved_at & Sidebar Refresh Button
# ---------------------------------------------------------------------------


def test_driver_init_session_auto_refreshes_on_newer_token_and_tolerates_db_blip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Verifies `_init_session_state` for an already-hydrated Driver session:
    1. Does NOT refresh when DB version token matches `_published_schedule_sync_token`.
    2. Re-hydrates and sets one-shot notice when DB version token advances.
    3. Keeps cached schedule without crashing or setting `db_read_error` on transient DB failure.
    """
    st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    st.session_state[SESSION_PASSCODE_VERSION_KEY] = 2
    st.session_state["initialized_from_disk"] = True
    st.session_state["_hydrated_for_manager"] = False
    st.session_state["db_read_error"] = False
    st.session_state["_published_schedule_sync_token"] = "2026-11-01T10:00:00+00:00|"

    token_state: dict[str, Any] = {"token": "2026-11-01T10:00:00+00:00|", "fail": False}

    async def _fake_probe(*_a: Any, **_kw: Any) -> str | None:
        if token_state["fail"]:
            raise OperationalError("SELECT 1", {}, RuntimeError("transient blip"))
        return token_state["token"]

    refresh_calls: list[dict[str, Any]] = []

    def _fake_refresh(
        *,
        auth_context: AuthContext | None = None,
        published_version_token: str | None = None,
        raise_on_primary_error: bool = False,
    ) -> None:
        refresh_calls.append(
            {
                "auth_context": auth_context,
                "token": published_version_token,
                "raise_on_primary_error": raise_on_primary_error,
            }
        )
        st.session_state["_published_schedule_sync_token"] = published_version_token

    monkeypatch.setattr(sm_mod, "get_published_schedule_version_token", _fake_probe)
    monkeypatch.setattr(sm_mod, "_refresh_session_cache_from_db", _fake_refresh)

    # 1. Same token -> no refresh, no notice
    sm_mod._init_session_state()
    assert refresh_calls == []
    assert "_schedule_auto_refreshed_notice" not in st.session_state

    # 2. Newer token -> refreshes once and sets one-shot notice
    token_state["token"] = "2026-11-01T10:05:00+00:00|"
    sm_mod._init_session_state()
    assert len(refresh_calls) == 1
    assert refresh_calls[0]["token"] == "2026-11-01T10:05:00+00:00|"
    assert refresh_calls[0]["raise_on_primary_error"] is True
    assert (
        st.session_state["_published_schedule_sync_token"]
        == "2026-11-01T10:05:00+00:00|"
    )
    assert st.session_state.get("_schedule_auto_refreshed_notice")

    # 3. Transient DB error -> no crash, no extra refresh, db_read_error remains False
    token_state["fail"] = True
    sm_mod._init_session_state()
    assert len(refresh_calls) == 1
    assert st.session_state["db_read_error"] is False


def test_logout_manager_clears_published_schedule_sync_token() -> None:
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "mgr@example.com"
    st.session_state["_published_schedule_sync_token"] = "2026-11-01T10:00:00+00:00|"
    st.session_state["_schedule_auto_refreshed_notice"] = "Updated"

    auth_mod.logout_manager()

    assert "_published_schedule_sync_token" not in st.session_state
    assert "_schedule_auto_refreshed_notice" not in st.session_state


def test_sidebar_driver_refresh_button_refreshes_and_handles_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sample = _make_sample_schedule()
    st.session_state["cycle_dates"] = sample.cycle_dates
    st.session_state["schedule_result"] = sample
    st.session_state["config"] = sample.config

    # Unauthenticated visitor does not see the Refresh Schedule button
    recorded_unauth = _install_fake_streamlit_widgets(monkeypatch)
    sidebar_mod.render_sidebar(cd=sample.cycle_dates, published_blocks=[])
    assert not any(
        b["key"] == "sidebar_driver_refresh_schedule"
        for b in recorded_unauth["buttons"]
    )

    # Authenticated Driver clicking Refresh Schedule re-hydrates and triggers st.rerun()
    st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    st.session_state[SESSION_PASSCODE_VERSION_KEY] = 2
    st.session_state["db_read_error"] = True
    recorded_ok = _install_fake_streamlit_widgets(
        monkeypatch,
        button_clicks={"sidebar_driver_refresh_schedule": True},
    )
    rerun_mock = MagicMock()
    refresh_mock = MagicMock()
    monkeypatch.setattr(st, "rerun", rerun_mock)
    monkeypatch.setattr(sidebar_mod, "_refresh_session_cache_from_db", refresh_mock)

    sidebar_mod.render_sidebar(cd=sample.cycle_dates, published_blocks=[])

    assert any(
        b["key"] == "sidebar_driver_refresh_schedule" for b in recorded_ok["buttons"]
    )
    refresh_mock.assert_called_once()
    rerun_mock.assert_called_once()
    assert st.session_state["db_read_error"] is False
    assert st.session_state.get("_schedule_auto_refreshed_notice")

    # Transient DB failure during Refresh shows st.error without crashing or rerunning
    recorded_err = _install_fake_streamlit_widgets(
        monkeypatch,
        button_clicks={"sidebar_driver_refresh_schedule": True},
    )
    rerun_err = MagicMock()
    monkeypatch.setattr(st, "rerun", rerun_err)
    monkeypatch.setattr(
        sidebar_mod,
        "_refresh_session_cache_from_db",
        MagicMock(
            side_effect=OperationalError("SELECT 1", {}, RuntimeError("db down"))
        ),
    )

    sidebar_mod.render_sidebar(cd=sample.cycle_dates, published_blocks=[])

    assert any("unable to refresh" in err.lower() for err in recorded_err["errors"])
    rerun_err.assert_not_called()

    # AuthorizationError (subclass of PermissionError/OSError) surfaces its auth message directly
    recorded_auth_err = _install_fake_streamlit_widgets(
        monkeypatch,
        button_clicks={"sidebar_driver_refresh_schedule": True},
    )
    rerun_auth = MagicMock()
    monkeypatch.setattr(st, "rerun", rerun_auth)
    monkeypatch.setattr(
        sidebar_mod,
        "_refresh_session_cache_from_db",
        MagicMock(side_effect=AuthorizationError("Passcode rotated; please re-enter.")),
    )

    sidebar_mod.render_sidebar(cd=sample.cycle_dates, published_blocks=[])

    assert any("passcode rotated" in err.lower() for err in recorded_auth_err["errors"])
    assert not any(
        "unable to refresh" in err.lower() for err in recorded_auth_err["errors"]
    )
    rerun_auth.assert_not_called()


def test_app_main_displays_one_shot_auto_refresh_notice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded = _install_fake_streamlit_widgets(monkeypatch)
    st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    st.session_state[SESSION_PASSCODE_VERSION_KEY] = 2
    st.session_state["_schedule_auto_refreshed_notice"] = (
        "🔄 Schedule updated automatically with the latest published changes."
    )
    sample = _make_sample_schedule()

    async def _fake_verify_ok(*_a: Any, **_kw: Any) -> AuthContext:
        return AuthContext.driver(passcode_version=2)

    monkeypatch.setattr(app_module, "verify_session_passcode_current", _fake_verify_ok)
    monkeypatch.setattr(
        app_module,
        "_init_session_state",
        lambda: st.session_state.update(
            {"schedule_result": sample, "db_read_error": False}
        ),
    )
    monkeypatch.setattr(app_module, "_inject_custom_ui_styles", MagicMock())
    monkeypatch.setattr(app_module, "_render_top_hub_banner", MagicMock())
    monkeypatch.setattr(app_module, "render_sidebar", MagicMock())
    monkeypatch.setattr(app_module, "_get_published_schedule_blocks", list)
    monkeypatch.setattr(app_module, "_render_master_schedule_section", MagicMock())
    monkeypatch.setattr(
        app_module, "_render_individual_driver_schedule_view", MagicMock()
    )
    monkeypatch.setattr(app_module, "_render_shift_swap_portal_tab", MagicMock())

    app_module.main()
    assert len(recorded["infos"]) == 1
    assert "updated automatically" in recorded["infos"][0].lower()
    assert "_schedule_auto_refreshed_notice" not in st.session_state

    # Second rerun does not repeat the one-shot notice
    app_module.main()
    assert len(recorded["infos"]) == 1


def test_refresh_session_cache_sync_token_and_auth_error_propagation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Verifies:
    1. `_refresh_session_cache_from_db` records `__published_schedule_version_token__` into
       `st.session_state._published_schedule_sync_token` on a full reload.
    2. When `load_persistent_app_state_sync` fails, `_published_schedule_sync_token` is NOT
       advanced (and `raise_on_primary_error=True` re-raises instead of returning silently).
    3. `AuthorizationError` propagates out of `_init_session_state` rather than being masked
       under `OSError`.
    """
    sample = _make_sample_schedule()
    driver_ctx = AuthContext.driver(passcode_version=2)
    token_v1 = "2026-11-01T10:00:00+00:00|"
    token_v2 = "2026-11-01T10:05:00+00:00|"

    async def _fake_load_ext(
        *_a: Any, **_kw: Any
    ) -> tuple[Any, list[Any], dict[str, Any], dict[str, Any]]:
        return (None, [], {}, {"__published_schedule_version_token__": token_v1})

    async def _fake_swaps(*_a: Any, **_kw: Any) -> list[Any]:
        return []

    monkeypatch.setattr(sm_mod, "_load_extended_state_from_db", _fake_load_ext)
    monkeypatch.setattr(sm_mod, "_execute_list_swaps", _fake_swaps)
    monkeypatch.setattr(
        sm_mod,
        "load_persistent_app_state_sync",
        lambda **_kw: (
            sample.fleet,
            sample.driver_profiles,
            sample.system_params,
            sample.cycle_dates,
            sample.config,
            sample,
        ),
    )

    sm_mod._refresh_session_cache_from_db(auth_context=driver_ctx)
    assert st.session_state["_published_schedule_sync_token"] == token_v1

    # Partial failure during primary reload must NOT advance token to token_v2
    monkeypatch.setattr(
        sm_mod,
        "load_persistent_app_state_sync",
        MagicMock(
            side_effect=OperationalError("SELECT 1", {}, RuntimeError("primary blip"))
        ),
    )
    sm_mod._refresh_session_cache_from_db(
        auth_context=driver_ctx,
        published_version_token=token_v2,
    )
    assert st.session_state["_published_schedule_sync_token"] == token_v1

    # With raise_on_primary_error=True, the primary DB error propagates
    with pytest.raises(OperationalError):
        sm_mod._refresh_session_cache_from_db(
            auth_context=driver_ctx,
            published_version_token=token_v2,
            raise_on_primary_error=True,
        )
    assert st.session_state["_published_schedule_sync_token"] == token_v1

    # AuthorizationError inside auto-refresh probe or refresh must propagate (not swallowed by OSError)
    st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    st.session_state[SESSION_PASSCODE_VERSION_KEY] = 2
    st.session_state["initialized_from_disk"] = True
    st.session_state["_hydrated_for_manager"] = False

    async def _token_v2_probe(*_a: Any, **_kw: Any) -> str | None:
        return token_v2

    monkeypatch.setattr(sm_mod, "get_published_schedule_version_token", _token_v2_probe)
    monkeypatch.setattr(
        sm_mod,
        "_refresh_session_cache_from_db",
        MagicMock(side_effect=AuthorizationError("Passcode rotated.")),
    )
    with pytest.raises(AuthorizationError, match="Passcode rotated"):
        sm_mod._init_session_state()


def test_individual_schedule_fill_in_badge_on_demand_kpi_and_pin_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 13: Fill-In drivers show `• 🔄 Fill-In` and `(Fill-In • On-Demand)` without negative target deficits, exclude called-out days, and keep Driver PIN gating intact."""
    res = _make_sample_schedule(
        driver_lookup={
            ("Alice", 0): ("Morning", "101"),
            ("Alice", 1): ("CALLED OUT (Morning)", "101"),
            ("Bob", 0): ("Morning", "101"),
        }
    )
    # Mark Alice as Fill-In with 0 target; keep Bob as regular driver with target_2wk=8
    res.driver_profiles[0].is_fill_in = True
    res.driver_profiles[0].target_2wk = 0
    res.driver_profiles[0].target_w1 = 0
    res.driver_profiles[0].target_w2 = 0

    st.session_state["drivers"] = res.driver_profiles
    st.session_state["driver_fill_in"] = {"Alice": True, "Bob": False}

    # 1. Unverified Driver View for Fill-In driver Alice:
    #    - Shows Fill-In badge & `1 Shifts` + `(Fill-In • On-Demand)` (called-out Day 1 NOT counted!)
    #    - Zero "vs Target" deficit
    #    - PIN gate IS invoked and personal callout details are NOT fetched/rendered
    driver_unverified_ctx = AuthContext.driver(passcode_version=1)
    recorded_drv = _install_fake_streamlit_widgets(monkeypatch)
    markdown_drv: list[str] = []
    pin_gate_calls: list[str] = []
    callout_fetch_calls: list[str] = []

    monkeypatch.setattr(
        st, "markdown", lambda body, **_kw: markdown_drv.append(str(body))
    )
    monkeypatch.setattr(st, "expander", lambda *_a, **_kw: _DummyCtx())
    monkeypatch.setattr(st, "dataframe", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "download_button", lambda *_a, **_kw: False)
    monkeypatch.setattr(
        indiv_mod, "get_current_auth_context", lambda: driver_unverified_ctx
    )
    monkeypatch.setattr(
        indiv_mod,
        "_render_driver_pin_gate",
        lambda drv_name, **_kw: pin_gate_calls.append(drv_name),
    )
    monkeypatch.setattr(
        indiv_mod,
        "_get_driver_callouts_by_date",
        lambda drv_name, **_kw: callout_fetch_calls.append(drv_name) or {},
    )

    indiv_mod._render_individual_driver_schedule_view(
        res,
        driver_name="Alice",
        show_manager_metrics=False,
        key_prefix="fill_drv_test",
    )

    ribbon_html_drv = "\n".join(markdown_drv)
    assert pin_gate_calls == ["Alice"]
    assert callout_fetch_calls == []
    assert "• 🔄 Fill-In" in ribbon_html_drv
    assert ">1 Shifts<" in ribbon_html_drv
    assert "B1: 1 Shifts (Fill-In • On-Demand)" in ribbon_html_drv
    assert "vs Target" not in ribbon_html_drv
    assert "CALLED OUT" not in ribbon_html_drv
    assert not recorded_drv["errors"]

    # 2. Manager Mode for Fill-In driver Alice keeps badge & on-demand KPI + skips PIN gate
    mgr_ctx = AuthContext.manager("mgr@example.com")
    markdown_mgr: list[str] = []
    pin_gate_calls.clear()
    callout_fetch_calls.clear()
    monkeypatch.setattr(
        st, "markdown", lambda body, **_kw: markdown_mgr.append(str(body))
    )
    monkeypatch.setattr(indiv_mod, "get_current_auth_context", lambda: mgr_ctx)

    indiv_mod._render_individual_driver_schedule_view(
        res,
        driver_name="Alice",
        show_manager_metrics=True,
        key_prefix="fill_mgr_test",
    )
    ribbon_html_mgr = "\n".join(markdown_mgr)
    assert pin_gate_calls == []
    assert callout_fetch_calls == ["Alice"]
    assert "• 🔄 Fill-In" in ribbon_html_mgr
    assert ">1 Shifts<" in ribbon_html_mgr
    assert "(Fill-In • On-Demand)" in ribbon_html_mgr
    assert "vs Target" not in ribbon_html_mgr
    assert "CALLED OUT" in ribbon_html_mgr

    # 3. Regular driver Bob still shows target ratio & `vs Target` (no Fill-In badge)
    markdown_reg: list[str] = []
    monkeypatch.setattr(
        st, "markdown", lambda body, **_kw: markdown_reg.append(str(body))
    )
    indiv_mod._render_individual_driver_schedule_view(
        res,
        driver_name="Bob",
        show_manager_metrics=False,
        key_prefix="reg_drv_test",
    )
    ribbon_html_reg = "\n".join(markdown_reg)
    assert "🔄 Fill-In" not in ribbon_html_reg
    assert "1 / 8 Shifts" in ribbon_html_reg
    assert "-7 vs Target" in ribbon_html_reg


def test_individual_schedule_unverified_driver_pin_redacts_callout_on_today_highlight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 16: Current-week/today highlights render while unverified Driver PIN still hides own and co-driver call-outs."""
    today_d0 = date(2026, 6, 7)
    res = _make_sample_schedule(
        week1_start=today_d0,
        driver_lookup={
            ("Alice", 0): ("CALLED OUT (Morning)", "101"),
            ("Alice", 1): ("Morning", "102"),
            ("Bob", 1): ("CALLED OUT (Morning)", "102"),
        },
        grid_lookup={
            (0, "101", "Morning"): "CALLED OUT: Alice",
            (1, "102", "Morning"): "Alice",
            (1, "102", "Morning (Seat 2)"): "CALLED OUT: Bob",
        },
    )
    res.fleet[1].crew_size = 2

    driver_unverified_ctx = AuthContext.driver(passcode_version=1)
    recorded = _install_fake_streamlit_widgets(monkeypatch)
    markdown_unverified: list[str] = []
    captured_dfs: list[Any] = []
    pin_gate_calls: list[str] = []

    monkeypatch.setattr(
        st, "markdown", lambda body, **_kw: markdown_unverified.append(str(body))
    )
    monkeypatch.setattr(st, "expander", lambda *_a, **_kw: _DummyCtx())
    monkeypatch.setattr(
        st, "dataframe", lambda styler, **_kw: captured_dfs.append(styler)
    )
    monkeypatch.setattr(st, "download_button", lambda *_a, **_kw: False)
    monkeypatch.setattr(
        indiv_mod, "get_current_auth_context", lambda: driver_unverified_ctx
    )
    monkeypatch.setattr(
        indiv_mod,
        "_render_driver_pin_gate",
        lambda drv_name, **_kw: pin_gate_calls.append(drv_name),
    )

    indiv_mod._render_individual_driver_schedule_view(
        res,
        driver_name="Alice",
        show_manager_metrics=False,
        key_prefix="today_pin_unverified",
        today=today_d0,
    )

    html_unverified = "\n".join(markdown_unverified)
    assert pin_gate_calls == ["Alice"]
    assert "cal-week-section cal-week-current" in html_unverified
    assert "cal-card-today" in html_unverified
    assert "cal-today-pill'>TODAY</span>" in html_unverified
    # Own call-out on today AND co-driver Bob's call-out name on Day 1 remain masked
    assert "🚨 CALLED OUT (Scheduled)" not in html_unverified
    assert "🚨 CALLED OUT" not in html_unverified.replace("Partner: 🚨 CALLED OUT", "")
    assert "Bob" not in html_unverified
    assert "Regular Off / PTO" not in html_unverified
    assert not recorded["errors"]

    # Verified Driver PIN for Alice unlocks Alice's own call-out on today while keeping Bob masked
    driver_verified_ctx = AuthContext.driver(
        passcode_version=1,
        driver_name="Alice",
        driver_pin_verified=True,
        driver_pin_version=1,
    )
    markdown_verified: list[str] = []
    pin_gate_calls.clear()
    monkeypatch.setattr(
        st, "markdown", lambda body, **_kw: markdown_verified.append(str(body))
    )
    monkeypatch.setattr(
        indiv_mod, "get_current_auth_context", lambda: driver_verified_ctx
    )
    monkeypatch.setattr(
        indiv_mod, "_get_driver_callouts_by_date", lambda *_a, **_kw: {}
    )

    indiv_mod._render_individual_driver_schedule_view(
        res,
        driver_name="Alice",
        show_manager_metrics=False,
        key_prefix="today_pin_verified",
        today=today_d0,
    )
    html_verified = "\n".join(markdown_verified)
    assert pin_gate_calls == []
    assert "cal-week-section cal-week-current" in html_verified
    assert "cal-card-today" in html_verified
    assert "🚨 CALLED OUT" in html_verified
    assert "Bob" not in html_verified


def test_role_demotion_scrubs_seeded_performance_uploader_download_and_navigation_state() -> (
    None
):
    """Task 4 (D-014b): Demoting a manager session to Driver scrubs uploader bytes, print bytes, previews, and deep-link navigation."""
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "mgr@example.com"
    st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    st.session_state[SESSION_PASSCODE_VERSION_KEY] = 2

    seeded_private: dict[str, Any] = {
        "samsara_uploader_raw_bytes": b"Driver name,Shift date\nAlice,2026-12-09\n",
        "scorecard_print_html_bytes": b"<html>Alice 1-on-1</html>",
        "perf_nav_target_driver": "Alice",
        "_perf_nav_target_subview": "Driver Scorecards",
        "coaching_notes_draft": "Private manager note",
        "perf_exc_custom_reason": "Route detour",
        "ranking_policy_config": {"enabled": True},
    }
    st.session_state.update(seeded_private)

    # Demote to Driver: clear manager email and invoke schedule_manager demotion scrub
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = None
    sm_mod._clear_manager_only_session_state()

    ctx = get_current_auth_context()
    assert ctx.is_driver is True
    assert ctx.is_manager is False
    for key in seeded_private:
        assert key not in st.session_state, (
            f"Private performance key {key!r} leaked after manager-to-driver demotion"
        )


# ---------------------------------------------------------------------------
# Task 39b: Real Streamlit AppTest Retained-Session Scan After BOTH Exit Paths
# ---------------------------------------------------------------------------


def _run_39b_sidebar_exit_apptest_script(
    *,
    exit_mode: str,
    seed_canaries: dict[str, object],
) -> None:
    """Runs real `render_sidebar()` inside Streamlit 1.68.0 `AppTest` for exit-path testing."""
    import os
    from datetime import date

    import streamlit as st

    import src.schedule_manager as sm_mod_local
    from src.auth import (
        SESSION_MANAGER_EMAIL_KEY,
        SESSION_PASSCODE_VERIFIED_KEY,
        SESSION_PASSCODE_VERSION_KEY,
        get_current_auth_context,
    )
    from src.models import (
        CycleDateConfig,
        DriverProfile,
        ScheduleResult,
        SolverConfig,
        SystemConstraintParams,
        VehicleSpec,
    )
    from src.ui import sidebar as sidebar_mod_local

    # Configure synthetic Manager env (zero real credentials)
    os.environ["DEV_DEMO_AUTH"] = "false"
    os.environ["MANAGER_PIN"] = "987654"
    if exit_mode in (
        "implicit_revoke_to_driver",
        "implicit_revoke_to_unauth",
    ) and st.session_state.get("_39b_seeded_once"):
        os.environ["DESIGNATED_MANAGER_EMAILS"] = "other.manager@example.com"
    else:
        os.environ["DESIGNATED_MANAGER_EMAILS"] = "mgr@example.com"

    if not st.session_state.get("_39b_seeded_once"):
        cd = CycleDateConfig(week1_start=date(2026, 12, 9), cycle_length_days=14)
        fleet = [
            VehicleSpec(
                vehicle_id="102", status="Active", shifts_per_day=2, crew_size=1
            )
        ]
        drivers = [
            DriverProfile(
                name="Alice",
                shift_type="Morning",
                status="Active",
                avail_days_per_wk=7,
                min_wkly=3,
                max_wkly=5,
                target_2wk=8,
                target_w1=4,
                target_w2=4,
            )
        ]
        res = ScheduleResult(
            status="OPTIMAL",
            objective_value=0.0,
            solve_time_seconds=0.01,
            assignments=[],
            grid_lookup={(0, "102", "Morning"): "Alice"},
            driver_lookup={("Alice", 0): ("Morning", "102")},
            fleet=fleet,
            driver_profiles=drivers,
            system_params=SystemConstraintParams(),
            cycle_dates=cd,
            config=SolverConfig(),
        )
        st.session_state["cycle_dates"] = cd
        st.session_state["schedule_result"] = res
        st.session_state["config"] = res.config
        st.session_state["fleet"] = fleet
        st.session_state["drivers"] = drivers
        st.session_state["db_read_error"] = False
        st.session_state[SESSION_MANAGER_EMAIL_KEY] = "mgr@example.com"
        if exit_mode != "implicit_revoke_to_unauth":
            st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
            st.session_state[SESSION_PASSCODE_VERSION_KEY] = 1
        st.session_state.update(seed_canaries)
        st.session_state["_39b_seeded_once"] = True

    ctx = get_current_auth_context()
    # Mirrors `app.main()` implicit role-transition scrub before rendering sidebar/views
    if not ctx.is_manager:
        sm_mod_local._clear_manager_only_session_state()

    if ctx.has_app_access:
        sidebar_mod_local.render_sidebar(
            cd=st.session_state["cycle_dates"],
            published_blocks=[
                (
                    st.session_state["cycle_dates"].week1_start.isoformat(),
                    "Primary",
                    st.session_state["schedule_result"],
                    True,
                )
            ],
        )
        st.caption(f"ACTIVE_ROLE:{ctx.role}:MGR={ctx.is_manager}:DRV={ctx.is_driver}")
    else:
        st.warning("ENTRY_GATE_LOCKED")


def _scan_apptest_session_state_for_canaries(
    session_state_proxy: Any,
    canaries: tuple[str, ...],
) -> list[str]:
    """Recursively scans every key/value in an `AppTest.session_state` snapshot."""
    raw_items: dict[str, Any] = dict(session_state_proxy._state.filtered_state)

    hits: list[str] = []

    def _walk(val: Any, path: str) -> None:
        if isinstance(val, (bytes, bytearray)):
            text = bytes(val).decode("utf-8", errors="replace")
        elif isinstance(val, str):
            text = val
        elif isinstance(val, dict):
            for k, v in val.items():
                _walk(str(k), f"{path}.<key>")
                _walk(v, f"{path}[{k!r}]")
            return
        elif isinstance(val, (list, tuple, set)):
            for i, item in enumerate(val):
                _walk(item, f"{path}[{i}]")
            return
        else:
            text = str(val)
        low = text.lower()
        for canary in canaries:
            if canary.lower() in low:
                hits.append(f"{canary!r} at {path}")

    _walk(raw_items, "$")
    return hits


@pytest.mark.parametrize(
    "exit_mode",
    [
        "explicit_sidebar_lock",
        "implicit_revoke_to_driver",
        "implicit_revoke_to_unauth",
    ],
)
def test_39b_apptest_real_sidebar_both_exit_paths_zero_retained_canaries(
    exit_mode: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 39b: Real Streamlit 1.68.0 `AppTest` with real `render_sidebar()` proves BOTH
    explicit Manager Lock button click AND implicit Manager -> Driver / Unauthenticated
    reruns scrub 100% of seeded private canaries while keeping Driver Mode functional."""
    from streamlit.testing.v1 import AppTest

    canaries = (
        "DROP_ORIGIN_CANARY_39B",
        "DROP_DEST_CANARY_39B",
        "COACH_PRIV_CANARY_39B",
        "EXC_NOTE_CANARY_39B",
        "RANK_OVR_CANARY_39B",
        "CALLOUT_PRIV_CANARY_39B",
        "TARDY_PRIV_CANARY_39B",
        "SMTP_SECRET_CANARY_39B",
        "PEER_ZELDA_CANARY_39B",
    )
    seed_canaries: dict[str, Any] = {
        "performance_overview_cache": {"peer": "PEER_ZELDA_CANARY_39B"},
        "samsara_uploaded_files": [
            {"raw": b"DROP_ORIGIN_CANARY_39B,DROP_DEST_CANARY_39B"}
        ],
        "scorecard_print_html_bytes": b"<html>COACH_PRIV_CANARY_39B</html>",
        "coaching_form_state": {"notes": "COACH_PRIV_CANARY_39B"},
        "perf_exc_form_state": {"notes": "EXC_NOTE_CANARY_39B"},
        "perf_pending_nav_target": {"driver_key": "scheduler:PEER_ZELDA_CANARY_39B"},
        "ranking_snapshots": [{"override": "RANK_OVR_CANARY_39B"}],
        "_iboard_attendance_39b_notes": "CALLOUT_PRIV_CANARY_39B",
        "quick_log_39b_tardy": "TARDY_PRIV_CANARY_39B",
        "persisted_smtp_config": {"password": "SMTP_SECRET_CANARY_39B"},
        "smtp_password": "SMTP_SECRET_CANARY_39B",
        "draft_payload": {"notes": "EXC_NOTE_CANARY_39B"},
        "archive_snapshots_map": {"r1": {"notes": "COACH_PRIV_CANARY_39B"}},
        "history_records": [{"notes": "RANK_OVR_CANARY_39B"}],
        "swap_requests": [{"notes": "PEER_ZELDA_CANARY_39B"}],
    }

    # Restore real Streamlit SessionStateProxy (undoes autouse _isolated_streamlit_session patch)
    from streamlit.runtime.state.session_state_proxy import SessionStateProxy

    monkeypatch.setattr(st, "session_state", SessionStateProxy())

    at = AppTest.from_function(
        _run_39b_sidebar_exit_apptest_script,
        kwargs={"exit_mode": exit_mode, "seed_canaries": seed_canaries},
        default_timeout=30,
    )
    # Initial run: authenticated as Manager with all private canaries present
    at.run()
    assert not at.exception
    assert any("ACTIVE_ROLE:manager:MGR=True" in c.value for c in at.caption)
    assert len(
        _scan_apptest_session_state_for_canaries(at.session_state, canaries)
    ) >= len(canaries)

    if exit_mode == "explicit_sidebar_lock":
        lock_buttons = [
            b for b in at.sidebar.button if "Lock Manager Mode" in str(b.label)
        ]
        assert len(lock_buttons) == 1
        lock_buttons[0].click()
        at.run()
        assert not at.exception
        assert any(
            "ACTIVE_ROLE:driver:MGR=False:DRV=True" in c.value for c in at.caption
        )
        # Driver sidebar must render cleanly without Manager Lock or Manager Excel download
        assert not any("Lock Manager Mode" in str(b.label) for b in at.sidebar.button)
    elif exit_mode == "implicit_revoke_to_driver":
        at.run()
        assert not at.exception
        assert any(
            "ACTIVE_ROLE:driver:MGR=False:DRV=True" in c.value for c in at.caption
        )
    else:
        at.run()
        assert not at.exception
        assert any("ENTRY_GATE_LOCKED" in w.value for w in at.warning)

    leaked = _scan_apptest_session_state_for_canaries(at.session_state, canaries)
    assert leaked == [], (
        f"[{exit_mode}] Leaked canaries in AppTest session_state: {leaked}"
    )
