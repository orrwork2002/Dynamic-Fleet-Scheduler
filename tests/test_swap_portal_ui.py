from __future__ import annotations

import ast
from datetime import date
from pathlib import Path
from typing import Any, Self
from unittest.mock import MagicMock

import pytest
import streamlit as st
from google.genai import errors as genai_errors

from src.auth import (
    SESSION_DRIVER_NAME_KEY,
    SESSION_DRIVER_PIN_VERSION_KEY,
    SESSION_MANAGER_EMAIL_KEY,
    SESSION_PASSCODE_VERIFIED_KEY,
    SESSION_PASSCODE_VERSION_KEY,
    AuthContext,
)
from src.gemini_swap_assistant import ParsedSwapIntent
from src.models import (
    CycleDateConfig,
    DriverProfile,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
)
from src.swap_routes import SwapRequestResponse
from src.ui import swap_portal_tab as portal_mod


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
    monkeypatch.setenv("GEMINI_SWAP_ENABLED", "false")


def _make_schedule() -> ScheduleResult:
    cd = CycleDateConfig(week1_start=date(2026, 6, 7), cycle_length_days=14)
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1)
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
            available_weekdays=[0, 1, 2, 3, 4, 5, 6],
            unavailable_days=[],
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
        ),
    ]
    return ScheduleResult(
        status="OPTIMAL",
        objective_value=1.0,
        solve_time_seconds=0.1,
        assignments=[],
        grid_lookup={
            (0, "101", "Morning"): "Alice",
            (1, "101", "Morning"): "Bob",
            (2, "101", "Morning"): "OPEN (Unfilled)",
        },
        driver_lookup={
            ("Alice", 0): ("Morning", "101"),
            ("Bob", 1): ("Morning", "101"),
        },
        fleet=fleet,
        driver_profiles=drivers,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        config=SolverConfig(),
    )


def _install_fake_widgets(
    monkeypatch: pytest.MonkeyPatch,
    *,
    selectbox_overrides: dict[str, Any] | None = None,
    button_clicks: dict[str, bool] | None = None,
    text_inputs: dict[str, str] | None = None,
) -> dict[str, list[Any]]:
    recorded: dict[str, list[Any]] = {
        "warnings": [],
        "errors": [],
        "infos": [],
        "successes": [],
        "captions": [],
        "markdown": [],
        "text_inputs": [],
        "selectboxes": [],
        "multiselects": [],
        "radios": [],
        "buttons": [],
        "forms": [],
        "dataframes": [],
        "expanders": [],
    }
    sb_overrides = selectbox_overrides or {}
    btn_clicks = button_clicks or {}
    txt_overrides = text_inputs or {}

    monkeypatch.setattr(st, "container", lambda **_kw: _DummyCtx())
    monkeypatch.setattr(st, "spinner", lambda *_a, **_kw: _DummyCtx())
    monkeypatch.setattr(
        st,
        "columns",
        lambda spec: [
            _DummyCtx() for _ in (range(spec) if isinstance(spec, int) else spec)
        ],
    )
    monkeypatch.setattr(st, "tabs", lambda labels: [_DummyCtx() for _ in labels])
    monkeypatch.setattr(st, "write", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "code", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "number_input", lambda _l, value=587, **_kw: value)

    def _fake_radio(label: str, options: list[Any], **kw: Any) -> Any:
        fmt = kw.get("format_func")
        formatted = (
            [fmt(opt) for opt in options]
            if callable(fmt)
            else [str(opt) for opt in options]
        )
        recorded["radios"].append(
            {
                "label": label,
                "key": kw.get("key"),
                "options": list(options),
                "formatted": formatted,
            }
        )
        key = str(kw.get("key") or label)
        if key in sb_overrides:
            return sb_overrides[key]
        return options[int(kw.get("index", 0))]

    def _fake_multiselect(
        label: str, options: list[Any], default: Any = None, **kw: Any
    ) -> list[Any]:
        rec_default = list(default or [])
        recorded["multiselects"].append(
            {
                "label": label,
                "key": kw.get("key"),
                "options": list(options),
                "default": rec_default,
            }
        )
        key = str(kw.get("key") or label)
        if key in sb_overrides:
            return list(sb_overrides[key])
        return rec_default

    monkeypatch.setattr(st, "radio", _fake_radio)
    monkeypatch.setattr(st, "multiselect", _fake_multiselect)
    monkeypatch.setattr(
        st, "warning", lambda msg, **_kw: recorded["warnings"].append(str(msg))
    )
    monkeypatch.setattr(
        st, "error", lambda msg, **_kw: recorded["errors"].append(str(msg))
    )
    monkeypatch.setattr(
        st, "info", lambda msg, **_kw: recorded["infos"].append(str(msg))
    )
    monkeypatch.setattr(
        st, "success", lambda msg, **_kw: recorded["successes"].append(str(msg))
    )
    monkeypatch.setattr(
        st, "caption", lambda msg, **_kw: recorded["captions"].append(str(msg))
    )
    monkeypatch.setattr(
        st, "markdown", lambda msg, **_kw: recorded["markdown"].append(str(msg))
    )
    monkeypatch.setattr(
        st, "dataframe", lambda df, **_kw: recorded["dataframes"].append(df)
    )

    def _fake_form(key: str, clear_on_submit: bool = False, **_kw: Any) -> _DummyCtx:
        recorded["forms"].append({"key": key, "clear_on_submit": bool(clear_on_submit)})
        return _DummyCtx()

    def _fake_expander(label: str, **_kw: Any) -> _DummyCtx:
        recorded["expanders"].append(label)
        return _DummyCtx()

    def _fake_text_input(label: str, value: str = "", **kw: Any) -> str:
        key = str(kw.get("key") or label)
        out = txt_overrides.get(key, value)
        recorded["text_inputs"].append(
            {"label": label, "value": out, "key": kw.get("key")}
        )
        return out

    def _fake_selectbox(label: str, options: list[Any], **kw: Any) -> Any:
        key = str(kw.get("key") or label)
        fmt = kw.get("format_func")
        formatted = (
            [fmt(opt) for opt in options]
            if callable(fmt)
            else [str(opt) for opt in options]
        )
        default_idx = int(kw.get("index", 0))
        recorded["selectboxes"].append(
            {
                "label": label,
                "key": key,
                "options": list(options),
                "formatted": formatted,
                "index": default_idx,
            }
        )
        if key in sb_overrides:
            return sb_overrides[key]
        return options[default_idx]

    def _fake_button(label: str, **kw: Any) -> bool:
        key = str(kw.get("key") or label)
        disabled = bool(kw.get("disabled", False))
        recorded["buttons"].append(
            {"label": label, "disabled": disabled, "key": kw.get("key")}
        )
        return bool(btn_clicks.get(key, False)) and not disabled

    monkeypatch.setattr(st, "form", _fake_form)
    monkeypatch.setattr(st, "form_submit_button", _fake_button)
    monkeypatch.setattr(st, "expander", _fake_expander)
    monkeypatch.setattr(st, "text_input", _fake_text_input)
    monkeypatch.setattr(st, "selectbox", _fake_selectbox)
    monkeypatch.setattr(st, "button", _fake_button)
    return recorded


def _sample_swap_response(driver1: str, notes: str) -> SwapRequestResponse:
    return SwapRequestResponse(
        id="SWP-001",
        weekOf="2026-06-07",
        driver1=driver1,
        driver2="TIME OFF / PTO",
        driver1DayIdx=0,
        driver1Day="Sun 7th (W1)",
        driver1Shift="Morning Shift",
        driver1Vehicle="101",
        driver2DayIdx=None,
        driver2Day="Time Off",
        driver2Shift="PTO",
        driver2Vehicle="",
        openShiftRequestMode="time_off",
        notes=notes,
        status="Pending",
        submittedAt="2026-06-01",
    )


# ---------------------------------------------------------------------------
# Role Enforcement, Driver PIN & Privacy Redaction Tests
# ---------------------------------------------------------------------------


def test_unauthenticated_blocked_from_swap_portal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded = _install_fake_widgets(monkeypatch)
    list_mock = MagicMock()
    monkeypatch.setattr(portal_mod, "_execute_list_swaps", list_mock)

    sched = _make_schedule()
    st.session_state["schedule_result"] = sched
    blocks = [(sched.cycle_dates.week1_start.isoformat(), "Cycle", sched, True)]
    portal_mod._render_shift_swap_portal_tab(
        result=sched, is_manager=True, published_blocks=blocks
    )

    assert any("passcode" in w.lower() for w in recorded["warnings"])
    list_mock.assert_not_called()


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
def test_can_submit_for_driver_role_matrix(
    auth_ctx: AuthContext,
    target_driver: str,
    expected: bool,
) -> None:
    assert portal_mod._can_submit_for_driver(target_driver, auth_ctx) is expected


def test_driver_notes_redacted_for_other_drivers_and_visible_to_owner_and_manager() -> (
    None
):
    req = _sample_swap_response("Alice", "Private medical appointment")

    unauth = AuthContext.unauthenticated()
    drv_no_pin = AuthContext.driver(passcode_version=1)
    drv_bob = AuthContext.driver(
        passcode_version=1,
        driver_name="Bob",
        driver_pin_verified=True,
        driver_pin_version=1,
    )
    drv_alice = AuthContext.driver(
        passcode_version=1,
        driver_name="Alice",
        driver_pin_verified=True,
        driver_pin_version=1,
    )
    mgr = AuthContext.manager("mgr@example.com")

    assert portal_mod._redact_swap_notes_for_viewer(req, unauth) == ""
    assert portal_mod._redact_swap_notes_for_viewer(req, drv_no_pin) == ""
    assert portal_mod._redact_swap_notes_for_viewer(req, drv_bob) == ""
    assert (
        portal_mod._redact_swap_notes_for_viewer(req, drv_alice)
        == "Private medical appointment"
    )
    assert (
        portal_mod._redact_swap_notes_for_viewer(req, mgr)
        == "Private medical appointment"
    )


def test_driver_without_pin_cannot_submit_and_never_sees_manager_smtp_even_if_flag_passed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded = _install_fake_widgets(monkeypatch)
    st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    st.session_state[SESSION_PASSCODE_VERSION_KEY] = 1

    async def _list_swaps(*_a: Any, **_kw: Any) -> list[SwapRequestResponse]:
        return [_sample_swap_response("Bob", "Secret PTO reason")]

    pin_gate_mock = MagicMock()
    monkeypatch.setattr(portal_mod, "_execute_list_swaps", _list_swaps)
    monkeypatch.setattr(portal_mod, "_render_driver_pin_gate", pin_gate_mock)

    # Even if caller mistakenly passes is_manager=True, non-manager AuthContext denies Manager UI
    sched = _make_schedule()
    st.session_state["schedule_result"] = sched
    blocks = [(sched.cycle_dates.week1_start.isoformat(), "Cycle", sched, True)]
    portal_mod._render_shift_swap_portal_tab(
        result=sched, is_manager=True, published_blocks=blocks
    )

    pin_gate_mock.assert_called_once()
    submit_btns = [
        b for b in recorded["buttons"] if b["key"] == "btn_submit_swap_request"
    ]
    assert submit_btns and submit_btns[0]["disabled"] is True
    assert not any(ti["key"] == "ui_smtp_pw" for ti in recorded["text_inputs"])


# ---------------------------------------------------------------------------
# SMTP Secret Non-Leak, AI Feature Flag, Stale Indices, Keys & URL Validation
# ---------------------------------------------------------------------------


def test_manager_smtp_password_input_never_prefills_secret_and_shows_configured_badge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded = _install_fake_widgets(monkeypatch)
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "mgr@example.com"

    async def _list_swaps(*_a: Any, **_kw: Any) -> list[SwapRequestResponse]:
        return []

    monkeypatch.setattr(portal_mod, "_execute_list_swaps", _list_swaps)
    monkeypatch.setattr(
        portal_mod,
        "_get_smtp_configuration",
        lambda: {
            "host": "smtp.gmail.com",
            "port": 587,
            "user": "dispatch@example.com",
            "password": "super-secret-app-password",
            "from_email": "dispatch@example.com",
        },
    )

    sched = _make_schedule()
    st.session_state["schedule_result"] = sched
    blocks = [(sched.cycle_dates.week1_start.isoformat(), "Cycle", sched, True)]
    portal_mod._render_shift_swap_portal_tab(
        result=sched, is_manager=True, published_blocks=blocks
    )

    pw_inputs = [ti for ti in recorded["text_inputs"] if ti["key"] == "ui_smtp_pw"]
    assert len(pw_inputs) == 1
    assert pw_inputs[0]["value"] == ""
    assert any("Configured" in c for c in recorded["captions"])
    assert not any(
        "super-secret-app-password" in str(ti["value"])
        for ti in recorded["text_inputs"]
    )


def test_ai_box_hidden_when_gemini_swap_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded = _install_fake_widgets(monkeypatch)
    monkeypatch.setenv("GEMINI_SWAP_ENABLED", "false")
    key_mock = MagicMock(return_value="fake-key")
    monkeypatch.setattr(portal_mod, "get_gemini_api_key", key_mock)

    portal_mod._render_ai_swap_assistant_box(
        selected_d1="Alice",
        teammate_names=["Bob"],
        scoped_blocks_with_idx=[],
        blocks_list=[],
        open_slots_all=[],
    )

    assert recorded["expanders"] == []
    key_mock.assert_not_called()


def test_ai_box_guards_stale_out_of_range_slot_index(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded = _install_fake_widgets(monkeypatch)
    monkeypatch.setenv("GEMINI_SWAP_ENABLED", "true")
    monkeypatch.setattr(portal_mod, "get_gemini_api_key", lambda: "fake-key")

    st.session_state["ai_swap_proposal"] = {
        "driver": "Alice",
        "parsed": ParsedSwapIntent(
            action_type="give_shift",
            source_slot_idx=99,
            target_driver="Bob",
            summary="Give stale slot",
        ),
        "driver_slots": [],
        "available_days": [],
        "teammate_slots": [],
        "open_slots": [],
    }

    portal_mod._render_ai_swap_assistant_box(
        selected_d1="Alice",
        teammate_names=["Bob"],
        scoped_blocks_with_idx=[],
        blocks_list=[],
        open_slots_all=[],
    )

    assert "ai_swap_proposal" not in st.session_state
    assert any("stale shift slot" in w.lower() for w in recorded["warnings"])


def test_entity_scoped_slot_and_blast_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded = _install_fake_widgets(
        monkeypatch,
        selectbox_overrides={
            "swap_portal_driver1_select": "Alice",
            "swap_portal_driver2_select": "Bob",
        },
    )
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "mgr@example.com"

    async def _list_swaps(*_a: Any, **_kw: Any) -> list[SwapRequestResponse]:
        return []

    monkeypatch.setattr(portal_mod, "_execute_list_swaps", _list_swaps)
    monkeypatch.setattr(
        portal_mod,
        "_get_smtp_configuration",
        lambda: {
            "host": "smtp.gmail.com",
            "port": 587,
            "user": "",
            "password": "",
            "from_email": "",
        },
    )

    sched = _make_schedule()
    st.session_state["schedule_result"] = sched
    blocks = [(sched.cycle_dates.week1_start.isoformat(), "Cycle", sched, True)]
    portal_mod._render_shift_swap_portal_tab(
        result=sched, is_manager=True, published_blocks=blocks
    )

    sb_keys = [sb["key"] for sb in recorded["selectboxes"]]
    assert any(
        k.startswith("swap_form_d1_slot_idx_") and "Alice" in k and "Bob" in k
        for k in sb_keys
    )
    assert any(k.startswith("email_blast_slot_select_2026-06-07") for k in sb_keys)


def test_rate_limit_blocks_after_threshold() -> None:
    for i in range(5):
        ok, _ = portal_mod._check_swap_submission_rate_limit(now=100.0 + i)
        assert ok is True
        portal_mod._record_swap_submission(now=100.0 + i)

    blocked, msg = portal_mod._check_swap_submission_rate_limit(now=110.0)
    assert blocked is False
    assert "rate limit" in msg.lower()


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://mail.google.com/mail/?view=cm", True),
        ("http://example.com/path", True),
        ("mailto:dispatch@example.com?subject=Test", True),
        ("javascript:alert(1)", False),
        ("data:text/html,<script>alert(1)</script>", False),
        ("https://example.com/a\r\nb", False),
        ("", False),
    ],
)
def test_external_url_scheme_validation(url: str, expected: bool) -> None:
    assert portal_mod._is_safe_external_url(url) is expected


def test_swap_portal_tab_has_zero_swap_request_orm_imports() -> None:
    src_path = Path(portal_mod.__file__)
    tree = ast.parse(src_path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "src.database":
            imported_names = {alias.name for alias in node.names}
            assert "SwapRequest" not in imported_names
        if isinstance(node, ast.Name):
            assert node.id != "SwapRequest"


def test_pin_verified_driver_can_render_portal_and_submit_button_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded = _install_fake_widgets(
        monkeypatch,
        selectbox_overrides={"swap_portal_driver1_select": "Alice"},
    )
    st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    st.session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    st.session_state[SESSION_DRIVER_NAME_KEY] = "Alice"
    st.session_state[SESSION_DRIVER_PIN_VERSION_KEY] = 1

    async def _list_swaps(*_a: Any, **_kw: Any) -> list[SwapRequestResponse]:
        return []

    monkeypatch.setattr(portal_mod, "_execute_list_swaps", _list_swaps)

    sched = _make_schedule()
    st.session_state["schedule_result"] = sched
    blocks = [(sched.cycle_dates.week1_start.isoformat(), "Cycle", sched, True)]
    portal_mod._render_shift_swap_portal_tab(
        result=sched, is_manager=False, published_blocks=blocks
    )

    submit_btns = [
        b for b in recorded["buttons"] if b["key"] == "btn_submit_swap_request"
    ]
    assert submit_btns and submit_btns[0]["disabled"] is False


def test_ai_box_handles_api_error_and_refuses_cross_block_two_way_swap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Swap Portal AI box catches APIError cleanly and blocks cross-block AI two_way_swap proposals."""
    monkeypatch.setenv("GEMINI_SWAP_ENABLED", "true")
    monkeypatch.setattr(portal_mod, "get_gemini_api_key", lambda: "fake-key")

    # Case 1: APIError raised by parse_driver_swap_request shows sanitized error banner
    recorded_err = _install_fake_widgets(
        monkeypatch,
        button_clicks={"ai_swap_parse_btn_Alice": True},
        text_inputs={"ai_swap_prompt_input_Alice": "I want Saturday off"},
    )
    monkeypatch.setattr(
        portal_mod,
        "parse_driver_swap_request",
        MagicMock(
            side_effect=genai_errors.APIError(
                503, {"error": {"message": "upstream secret details"}}
            )
        ),
    )
    portal_mod._render_ai_swap_assistant_box(
        selected_d1="Alice",
        teammate_names=["Bob"],
        scoped_blocks_with_idx=[],
        blocks_list=[],
        open_slots_all=[],
    )
    assert any(
        "could not parse request with ai" in e.lower() for e in recorded_err["errors"]
    )
    assert not any("upstream secret details" in e for e in recorded_err["errors"])

    # Case 2: Cross-block AI two_way_swap is rejected and cleared before submission
    recorded_xb = _install_fake_widgets(monkeypatch)
    st.session_state["ai_swap_proposal"] = {
        "driver": "Alice",
        "parsed": ParsedSwapIntent(
            action_type="two_way_swap",
            source_slot_idx=0,
            target_driver="Bob",
            target_slot_idx=0,
            summary="Cross-block trade",
        ),
        "driver_slots": [
            {
                "week_of": "2026-06-07",
                "day_idx": 0,
                "day_str": "Sun 7 (W1)",
                "iso_date": "2026-06-07",
                "shift": "Morning",
                "vehicle": "101",
            }
        ],
        "available_days": [],
        "teammate_slots": [
            {
                "driver": "Bob",
                "week_of": "2026-06-21",
                "day_idx": 1,
                "day_str": "Mon 22 (W3)",
                "iso_date": "2026-06-22",
                "shift": "Morning",
                "vehicle": "101",
            }
        ],
        "open_slots": [],
    }
    portal_mod._render_ai_swap_assistant_box(
        selected_d1="Alice",
        teammate_names=["Bob"],
        scoped_blocks_with_idx=[],
        blocks_list=[],
        open_slots_all=[],
    )
    assert "ai_swap_proposal" not in st.session_state
    assert any(
        "same 2-week schedule block" in w.lower() for w in recorded_xb["warnings"]
    )


def test_co_driver_callout_masked_in_driver_dropdowns_and_visible_to_manager(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Driver View dropdowns mask called-out co-driver names; Managers see full attribution."""
    sched = _make_schedule()
    sched.fleet[0].crew_size = 2
    sched.grid_lookup[(0, "101", "Morning")] = "Alice"
    sched.grid_lookup[(0, "101", "Morning (Seat 2)")] = "CALLED OUT: Bob"
    sched.grid_lookup[(2, "101", "Morning")] = "OPEN (Unfilled)"
    sched.grid_lookup[(2, "101", "Morning (Seat 2)")] = "CALLED OUT: Bob"

    masked_slots = portal_mod._get_entity_scheduled_slots(sched, "Alice")
    assert masked_slots
    assert masked_slots[0]["co_driver"] == "🚨 CALLED OUT"
    assert "Bob" not in masked_slots[0]["display"]

    self_slots = portal_mod._get_entity_scheduled_slots(
        sched, "Alice", mask_callout_names=True, verified_driver_name="Bob"
    )
    assert self_slots[0]["co_driver"] == "CALLED OUT: Bob"

    mgr_slots = portal_mod._get_entity_scheduled_slots(
        sched, "Alice", mask_callout_names=False
    )
    assert mgr_slots[0]["co_driver"] == "CALLED OUT: Bob"

    # Full Driver View render must never leak Bob's name in Alice's shift dropdown
    recorded = _install_fake_widgets(
        monkeypatch,
        selectbox_overrides={"swap_portal_driver1_select": "Alice"},
    )
    st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    st.session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    st.session_state[SESSION_DRIVER_NAME_KEY] = "Alice"
    st.session_state[SESSION_DRIVER_PIN_VERSION_KEY] = 1

    async def _list_swaps(*_a: Any, **_kw: Any) -> list[SwapRequestResponse]:
        return []

    monkeypatch.setattr(portal_mod, "_execute_list_swaps", _list_swaps)
    st.session_state["schedule_result"] = sched
    blocks = [(sched.cycle_dates.week1_start.isoformat(), "Cycle", sched, True)]
    portal_mod._render_shift_swap_portal_tab(
        result=sched, is_manager=False, published_blocks=blocks
    )

    d1_sbs = [
        sb
        for sb in recorded["selectboxes"]
        if sb["key"].startswith("swap_form_d1_slot_idx_")
    ]
    assert d1_sbs
    assert any("🚨 CALLED OUT" in lbl for lbl in d1_sbs[0]["formatted"])
    assert not any("Bob" in lbl for lbl in d1_sbs[0]["formatted"])


def test_smtp_form_clears_on_submit_and_only_sets_password_after_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SMTP form uses clear_on_submit=True and mutates smtp_password only after DB commit succeeds."""
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "mgr@example.com"
    sched = _make_schedule()
    st.session_state["schedule_result"] = sched
    blocks = [(sched.cycle_dates.week1_start.isoformat(), "Cycle", sched, True)]

    async def _list_swaps(*_a: Any, **_kw: Any) -> list[SwapRequestResponse]:
        return []

    monkeypatch.setattr(portal_mod, "_execute_list_swaps", _list_swaps)
    monkeypatch.setattr(
        portal_mod,
        "_get_smtp_configuration",
        lambda: {
            "host": "smtp.gmail.com",
            "port": 587,
            "user": "ops@example.com",
            "password": "",
            "from_email": "ops@example.com",
        },
    )

    # Case 1: DB save fails -> smtp_password must NOT be written to session_state
    recorded_fail = _install_fake_widgets(
        monkeypatch,
        button_clicks={"💾 Save SMTP Settings to PostgreSQL": True},
        text_inputs={"ui_smtp_pw": "fresh-app-secret"},
    )

    async def _fail_save(*_a: Any, **_kw: Any) -> dict[str, Any]:
        raise RuntimeError("db unavailable")

    monkeypatch.setattr(portal_mod, "save_smtp_configuration", _fail_save)
    portal_mod._render_shift_swap_portal_tab(
        result=sched, is_manager=True, published_blocks=blocks
    )

    assert {
        "key": "swap_portal_smtp_cfg_form",
        "clear_on_submit": True,
    } in recorded_fail["forms"]
    assert "smtp_password" not in st.session_state
    assert any(
        "unable to save smtp configuration" in e.lower()
        for e in recorded_fail["errors"]
    )

    # Case 2: DB save succeeds -> smtp_password and persisted_smtp_config updated post-commit
    recorded_ok = _install_fake_widgets(
        monkeypatch,
        button_clicks={"💾 Save SMTP Settings to PostgreSQL": True},
        text_inputs={"ui_smtp_pw": "fresh-app-secret"},
    )

    async def _ok_save(cfg: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        return dict(cfg)

    monkeypatch.setattr(portal_mod, "save_smtp_configuration", _ok_save)
    portal_mod._render_shift_swap_portal_tab(
        result=sched, is_manager=True, published_blocks=blocks
    )

    assert st.session_state["smtp_password"] == "fresh-app-secret"
    assert st.session_state["persisted_smtp_config"]["host"] == "smtp.gmail.com"
    assert any(
        "saved smtp configuration" in s.lower() for s in recorded_ok["successes"]
    )


def test_open_shift_blast_passes_email_snapshots_and_sanitizes_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Open shift broadcast passes explicit email/SMTP snapshots and catches errors cleanly."""
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "mgr@example.com"
    st.session_state["custom_driver_emails"] = {"Alice": "alice@example.com"}
    st.session_state["persisted_smtp_config"] = {"host": "smtp.gmail.com", "port": 587}
    st.session_state["smtp_password"] = "ephemeral-secret"
    sched = _make_schedule()
    st.session_state["schedule_result"] = sched
    blocks = [(sched.cycle_dates.week1_start.isoformat(), "Cycle", sched, True)]

    async def _list_swaps(*_a: Any, **_kw: Any) -> list[SwapRequestResponse]:
        return []

    monkeypatch.setattr(portal_mod, "_execute_list_swaps", _list_swaps)
    monkeypatch.setattr(
        portal_mod,
        "_get_smtp_configuration",
        lambda: {
            "host": "smtp.gmail.com",
            "port": 587,
            "user": "ops@example.com",
            "password": "",
            "from_email": "ops@example.com",
        },
    )

    captured_kwargs: dict[str, Any] = {}

    def _failing_blast(*_a: Any, **kw: Any) -> dict[str, Any]:
        captured_kwargs.update(kw)
        raise RuntimeError("raw internal smtp trace")

    monkeypatch.setattr(
        portal_mod, "_notify_eligible_drivers_of_open_shift", _failing_blast
    )
    monkeypatch.setattr(portal_mod, "get_hub_today", lambda: date(2026, 6, 7))
    recorded = _install_fake_widgets(
        monkeypatch,
        button_clicks={"btn_send_open_blast_2026-06-07_0_101_Afternoon": True},
    )
    portal_mod._render_shift_swap_portal_tab(
        result=sched, is_manager=True, published_blocks=blocks
    )

    assert captured_kwargs["custom_driver_emails"] == {"Alice": "alice@example.com"}
    assert captured_kwargs["persisted_smtp_config"] == {
        "host": "smtp.gmail.com",
        "port": 587,
    }
    assert captured_kwargs["ephemeral_smtp_password"] == "ephemeral-secret"
    assert captured_kwargs["auth_context"].is_manager is True
    assert any(
        "could not send open-shift email alert" in e.lower() for e in recorded["errors"]
    )
    assert not any("raw internal smtp trace" in e for e in recorded["errors"])


def test_swap_portal_degraded_db_renders_sanitized_warning_without_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When db_read_error=True, Swap Portal warns cleanly and skips _execute_list_swaps."""
    recorded = _install_fake_widgets(monkeypatch)
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "mgr@example.com"
    st.session_state["db_read_error"] = True
    list_mock = MagicMock(
        side_effect=AssertionError("Should not query swaps while degraded")
    )
    monkeypatch.setattr(portal_mod, "_execute_list_swaps", list_mock)
    monkeypatch.setattr(
        portal_mod,
        "_get_smtp_configuration",
        lambda: {
            "host": "smtp.gmail.com",
            "port": 587,
            "user": "",
            "password": "",
            "from_email": "",
        },
    )

    sched = _make_schedule()
    st.session_state["schedule_result"] = sched
    blocks = [(sched.cycle_dates.week1_start.isoformat(), "Cycle", sched, True)]
    portal_mod._render_shift_swap_portal_tab(
        result=sched, is_manager=True, published_blocks=blocks
    )

    list_mock.assert_not_called()
    assert any("degraded" in w.lower() for w in recorded["warnings"])
    refresh_btns = [
        b for b in recorded["buttons"] if b["key"] == "btn_refresh_swap_queue"
    ]
    assert refresh_btns and refresh_btns[0]["disabled"] is True


def test_swap_portal_reset_pending_gated_to_approved_and_passes_allow_revert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reset Pending is disabled for Pending/Declined requests and passes allow_revert=True for Approved."""
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "mgr@example.com"
    sched = _make_schedule()
    st.session_state["schedule_result"] = sched
    blocks = [(sched.cycle_dates.week1_start.isoformat(), "Cycle", sched, True)]
    monkeypatch.setattr(
        portal_mod,
        "_get_smtp_configuration",
        lambda: {
            "host": "smtp.gmail.com",
            "port": 587,
            "user": "",
            "password": "",
            "from_email": "",
        },
    )

    # Case 1: Pending and Declined requests disable "⏳ Reset Pending"
    for status_val in ("Pending", "Declined"):
        req = _sample_swap_response("Alice", "Note").model_copy(
            update={"status": status_val}
        )

        async def _list_one(
            _req: SwapRequestResponse = req, *_a: Any, **_kw: Any
        ) -> list[SwapRequestResponse]:
            return [_req]

        monkeypatch.setattr(portal_mod, "_execute_list_swaps", _list_one)
        recorded = _install_fake_widgets(monkeypatch)
        portal_mod._render_shift_swap_portal_tab(
            result=sched, is_manager=True, published_blocks=blocks
        )
        pending_btns = [
            b for b in recorded["buttons"] if b["key"] == "btn_pending_swap_req_SWP-001"
        ]
        assert pending_btns and pending_btns[0]["disabled"] is True

    # Case 2: Approved request enables "⏳ Reset Pending" and passes allow_revert=True
    approved_req = _sample_swap_response("Alice", "Note").model_copy(
        update={"status": "Approved"}
    )

    async def _list_approved(*_a: Any, **_kw: Any) -> list[SwapRequestResponse]:
        return [approved_req]

    captured_update: dict[str, Any] = {}

    async def _fake_update(req_id: str, payload: Any, **kw: Any) -> Any:
        captured_update["req_id"] = req_id
        captured_update["status"] = payload.status
        captured_update["allow_revert"] = kw.get("allow_revert")
        return MagicMock(
            id=req_id,
            status="Pending",
            scheduleUpdated=True,
            request=approved_req.model_copy(update={"status": "Pending"}),
        )

    monkeypatch.setattr(portal_mod, "_execute_list_swaps", _list_approved)
    monkeypatch.setattr(portal_mod, "_execute_swap_status_update", _fake_update)
    monkeypatch.setattr(
        portal_mod, "_sync_session_schedule_from_db", lambda **_kw: blocks
    )
    monkeypatch.setattr(st, "rerun", lambda: None)

    recorded_ok = _install_fake_widgets(
        monkeypatch,
        button_clicks={"btn_pending_swap_req_SWP-001": True},
    )
    portal_mod._render_shift_swap_portal_tab(
        result=sched, is_manager=True, published_blocks=blocks
    )

    pending_btns_ok = [
        b for b in recorded_ok["buttons"] if b["key"] == "btn_pending_swap_req_SWP-001"
    ]
    assert pending_btns_ok and pending_btns_ok[0]["disabled"] is False
    assert captured_update == {
        "req_id": "SWP-001",
        "status": "Pending",
        "allow_revert": True,
    }


# ---------------------------------------------------------------------------
# Task 3: Swap Portal Same-Day Pickup, Giveaway & Cross-Day Conflict Lock
# ---------------------------------------------------------------------------


def test_detect_same_day_swap_conflicts_matrix() -> None:
    """Covers pickup, giveaway, cross-day swap double-booking, and allowed same-day move."""
    sched = _make_schedule()
    # Alice works day 0 (Van 101), Bob works day 1 (Van 101), Van 101 is OPEN on day 2.
    # Add a second open slot on day 0 (Afternoon) and Bob also working day 0? No, keep Bob off day 0.
    slot_day0 = {
        "day_idx": 0,
        "day_str": "Sun 7th (W1)",
        "shift": "Morning Shift",
        "vehicle": "101",
    }
    slot_day0_open = {
        "day_idx": 0,
        "day_str": "Sun 7th (W1)",
        "shift": "Afternoon Shift",
        "vehicle": "101",
    }
    slot_day1 = {
        "day_idx": 1,
        "day_str": "Mon 8th (W1)",
        "shift": "Morning Shift",
        "vehicle": "101",
    }
    slot_day2_open = {
        "day_idx": 2,
        "day_str": "Tue 9th (W1)",
        "shift": "Morning Shift",
        "vehicle": "101",
    }

    # 1. Pickup on already-scheduled day -> blocking error guiding to Move One of My Shifts
    pickup_conflicts = portal_mod._detect_same_day_swap_conflicts(
        open_mode="pickup",
        selected_d1="Alice",
        effective_partner=portal_mod.OPEN_SHIFTS_KEY,
        chosen_d1_slot=None,
        chosen_d2_slot=slot_day0_open,
        active_block_res=sched,
    )
    assert len(pickup_conflicts) == 1
    assert "Move One of My Shifts Into Open Slot" in pickup_conflicts[0]
    assert "will reassign" not in pickup_conflicts[0].lower()

    # 2. Pickup on off day -> no conflict
    assert (
        portal_mod._detect_same_day_swap_conflicts(
            open_mode="pickup",
            selected_d1="Alice",
            effective_partner=portal_mod.OPEN_SHIFTS_KEY,
            chosen_d1_slot=None,
            chosen_d2_slot=slot_day2_open,
            active_block_res=sched,
        )
        == []
    )

    # 3. Same-day move-into-open-slot (swap with d1_day == d2_day) -> allowed!
    assert (
        portal_mod._detect_same_day_swap_conflicts(
            open_mode="swap",
            selected_d1="Alice",
            effective_partner=portal_mod.OPEN_SHIFTS_KEY,
            chosen_d1_slot=slot_day0,
            chosen_d2_slot=slot_day0_open,
            active_block_res=sched,
        )
        == []
    )

    # 4. Giveaway where recipient is already working that day -> blocking error
    sched.driver_lookup[("Bob", 0)] = ("Afternoon", "101")
    giveaway_conflicts = portal_mod._detect_same_day_swap_conflicts(
        open_mode="giveaway",
        selected_d1="Alice",
        effective_partner="Bob",
        chosen_d1_slot=slot_day0,
        chosen_d2_slot=None,
        active_block_res=sched,
    )
    assert len(giveaway_conflicts) == 1
    assert "Bob" in giveaway_conflicts[0]
    assert "will reassign" not in giveaway_conflicts[0].lower()

    # 5. Cross-day 2-way swap where both drivers are already working the other's day -> 2 conflicts
    sched.driver_lookup[("Alice", 1)] = ("Afternoon", "101")
    cross_conflicts = portal_mod._detect_same_day_swap_conflicts(
        open_mode="swap",
        selected_d1="Alice",
        effective_partner="Bob",
        chosen_d1_slot=slot_day0,
        chosen_d2_slot=slot_day1,
        active_block_res=sched,
    )
    assert len(cross_conflicts) == 2
    assert any("Alice" in c for c in cross_conflicts)
    assert any("Bob" in c for c in cross_conflicts)


def test_swap_portal_same_day_pickup_disables_submit_while_move_into_open_slot_enables_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Task 3 UI test: Picking an Open Shift on an already-scheduled day under 'pickup' renders
    a blocking `st.error` and disables `btn_submit_swap_request`, while switching to 'swap'
    ('Move One of My Shifts Into Open Slot') on that same day enables submit cleanly.
    """
    st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    st.session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    st.session_state[SESSION_DRIVER_NAME_KEY] = "Alice"
    st.session_state[SESSION_DRIVER_PIN_VERSION_KEY] = 1

    sched = _make_schedule()
    # Add an OPEN slot on Day 0 (same day Alice is already scheduled on Van 101 Morning)
    sched.grid_lookup[(0, "101", "Afternoon")] = "OPEN (Unfilled)"
    st.session_state["schedule_result"] = sched
    blocks = [(sched.cycle_dates.week1_start.isoformat(), "Cycle", sched, True)]

    async def _empty_swaps(*_a: Any, **_kw: Any) -> list[SwapRequestResponse]:
        return []

    monkeypatch.setattr(portal_mod, "_execute_list_swaps", _empty_swaps)

    # 1. Under "pickup" mode selecting the Day 0 open slot -> blocking error + disabled submit
    recorded_pickup = _install_fake_widgets(
        monkeypatch,
        selectbox_overrides={
            "swap_portal_driver1_select": "Alice",
            "swap_portal_driver2_select": portal_mod.OPEN_SHIFTS_KEY,
        },
    )
    monkeypatch.setattr(
        st,
        "radio",
        lambda _l, options, **kw: (
            "pickup" if kw.get("key") == "swap_portal_open_mode_radio" else options[0]
        ),
    )

    portal_mod._render_shift_swap_portal_tab(
        result=sched, is_manager=False, published_blocks=blocks
    )

    assert any(
        "Move One of My Shifts Into Open Slot" in e for e in recorded_pickup["errors"]
    )
    assert not any("will reassign" in w.lower() for w in recorded_pickup["warnings"])
    pickup_btns = [
        b for b in recorded_pickup["buttons"] if b["key"] == "btn_submit_swap_request"
    ]
    assert pickup_btns and pickup_btns[0]["disabled"] is True

    # 2. Switch to "swap" ("Move One of My Shifts Into Open Slot") on Day 0 -> enabled submit!
    recorded_move = _install_fake_widgets(
        monkeypatch,
        selectbox_overrides={
            "swap_portal_driver1_select": "Alice",
            "swap_portal_driver2_select": portal_mod.OPEN_SHIFTS_KEY,
        },
    )
    monkeypatch.setattr(
        st,
        "radio",
        lambda _l, options, **kw: (
            "swap" if kw.get("key") == "swap_portal_open_mode_radio" else options[0]
        ),
    )

    portal_mod._render_shift_swap_portal_tab(
        result=sched, is_manager=False, published_blocks=blocks
    )

    assert not any("Same-Day Conflict" in e for e in recorded_move["errors"])
    move_btns = [
        b for b in recorded_move["buttons"] if b["key"] == "btn_submit_swap_request"
    ]
    assert move_btns and move_btns[0]["disabled"] is False


def test_swap_portal_manager_callout_defaults_block_and_shift_to_hub_today(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 17: Manager Call-Out expander defaults block and scheduled shift selectboxes to `get_hub_today()`."""
    st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    st.session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "mgr@example.com"

    b1 = _make_schedule()  # 2026-06-07 .. 2026-06-20
    b2 = _make_schedule()
    b2.cycle_dates = CycleDateConfig(
        week1_start=date(2026, 6, 21), cycle_length_days=14
    )  # 2026-06-21 .. 2026-07-04
    b2.grid_lookup = {
        (0, "101", "Morning"): "Alice",  # 2026-06-21
        (3, "101", "Morning"): "Alice",  # 2026-06-24 (today!)
        (7, "101", "Morning"): "Alice",  # 2026-06-28
    }
    b2.driver_lookup = {
        ("Alice", 0): ("Morning", "101"),
        ("Alice", 3): ("Morning", "101"),
        ("Alice", 7): ("Morning", "101"),
    }
    st.session_state["schedule_result"] = b1
    blocks = [
        (b1.cycle_dates.week1_start.isoformat(), "Block 1", b1, True),
        (b2.cycle_dates.week1_start.isoformat(), "Block 2", b2, False),
    ]

    async def _empty_swaps(*_a: Any, **_kw: Any) -> list[SwapRequestResponse]:
        return []

    monkeypatch.setattr(portal_mod, "_execute_list_swaps", _empty_swaps)
    monkeypatch.setattr(portal_mod, "get_hub_today", lambda: date(2026, 6, 24))

    recorded = _install_fake_widgets(monkeypatch)
    portal_mod._render_shift_swap_portal_tab(
        result=b1, is_manager=True, published_blocks=blocks
    )

    blk_sb = next(
        s for s in recorded["selectboxes"] if s["key"] == "mgr_callout_block_idx"
    )
    assert blk_sb["index"] == 1  # Block 2 (2026-06-21 .. 2026-07-04)

    slot_sb = next(
        s
        for s in recorded["selectboxes"]
        if s["key"] == "mgr_callout_slot_sel_2026-06-21_Alice"
    )
    assert slot_sb["index"] == 1  # 2026-06-24 shift inside Block 2
    assert "2026-06-24" in slot_sb["formatted"][1]


def test_swap_portal_driver_view_excludes_removed_and_inactive_drivers_from_stacked_block_dropdowns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 24 (H1): Driver View Swap Portal dropdowns & AI Assistant exclude removed/inactive drivers even on stacked blocks."""
    st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    st.session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    st.session_state[SESSION_DRIVER_NAME_KEY] = "Alice"
    st.session_state[SESSION_DRIVER_PIN_VERSION_KEY] = 1
    monkeypatch.setenv("GEMINI_SWAP_ENABLED", "true")
    monkeypatch.setattr(portal_mod, "get_gemini_api_key", lambda: "fake-key")

    b1 = _make_schedule()
    b2 = _make_schedule()
    b2.cycle_dates = CycleDateConfig(
        week1_start=date(2026, 6, 21), cycle_length_days=14
    )
    # Stacked block still retains RemovedAlex (as Active) and InactiveDan in serialized driver_profiles.
    removed_alex = DriverProfile(
        name="RemovedAlex",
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
    )
    inactive_dan = DriverProfile(
        name="InactiveDan",
        shift_type="Morning",
        status="Inactive",
        avail_days_per_wk=7,
        min_wkly=3,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
        available_weekdays=[0, 1, 2, 3, 4, 5, 6],
        unavailable_days=[],
    )
    b2.driver_profiles = [*b2.driver_profiles, removed_alex, inactive_dan]
    b2.grid_lookup[(0, "101", "Afternoon")] = "RemovedAlex"
    b2.driver_lookup[("RemovedAlex", 0)] = ("Afternoon", "101")

    # Authoritative session roster excludes RemovedAlex and marks InactiveDan inactive.
    st.session_state["drivers"] = [*b1.driver_profiles, inactive_dan]
    st.session_state["schedule_result"] = b1
    blocks = [
        (b1.cycle_dates.week1_start.isoformat(), "Block 1", b1, True),
        (b2.cycle_dates.week1_start.isoformat(), "Block 2", b2, False),
    ]

    async def _empty_swaps(*_a: Any, **_kw: Any) -> list[SwapRequestResponse]:
        return []

    monkeypatch.setattr(portal_mod, "_execute_list_swaps", _empty_swaps)
    ai_parse_mock = MagicMock(
        return_value=ParsedSwapIntent(
            action_type="clarify",
            clarification_question="Which day?",
        )
    )
    monkeypatch.setattr(portal_mod, "parse_driver_swap_request", ai_parse_mock)

    recorded = _install_fake_widgets(
        monkeypatch,
        selectbox_overrides={
            "swap_portal_driver1_select": "Alice",
            "swap_portal_driver2_select": portal_mod.GIVE_SHIFT_PARTNER_KEY,
        },
        button_clicks={"ai_swap_parse_btn_Alice": True},
        text_inputs={"ai_swap_prompt_input_Alice": "Give Monday to Bob"},
    )
    monkeypatch.setattr(
        st,
        "radio",
        lambda _l, options, **kw: (
            "1" if kw.get("key") == "swap_portal_target_block_scope" else options[0]
        ),
    )

    portal_mod._render_shift_swap_portal_tab(
        result=b1, is_manager=False, published_blocks=blocks
    )

    d1_sb = next(
        s for s in recorded["selectboxes"] if s["key"] == "swap_portal_driver1_select"
    )
    assert d1_sb["options"] == ["Alice", "Bob"]

    d2_sb = next(
        s for s in recorded["selectboxes"] if s["key"] == "swap_portal_driver2_select"
    )
    assert "RemovedAlex" not in d2_sb["options"]
    assert "InactiveDan" not in d2_sb["options"]
    assert "Bob" in d2_sb["options"]

    give_sb = next(
        s
        for s in recorded["selectboxes"]
        if s["key"] == "swap_portal_giveaway_recipient_select"
    )
    assert give_sb["options"] == ["Bob"]

    ai_parse_mock.assert_called_once()
    assert ai_parse_mock.call_args.kwargs["teammate_names"] == ["Bob"]


def test_swap_portal_dropdowns_fallback_to_active_block_profiles_when_session_drivers_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 24 (H1): Without session `drivers`, Swap Portal falls back to active `driver_profiles` only."""
    st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    st.session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    st.session_state[SESSION_DRIVER_NAME_KEY] = "Alice"
    st.session_state[SESSION_DRIVER_PIN_VERSION_KEY] = 1

    sched = _make_schedule()
    sched.driver_profiles.append(
        DriverProfile(
            name="InactiveDan",
            shift_type="Morning",
            status="Inactive",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            available_weekdays=[0, 1, 2, 3, 4, 5, 6],
            unavailable_days=[],
        )
    )
    st.session_state["schedule_result"] = sched
    blocks = [(sched.cycle_dates.week1_start.isoformat(), "Block 1", sched, True)]

    async def _empty_swaps(*_a: Any, **_kw: Any) -> list[SwapRequestResponse]:
        return []

    monkeypatch.setattr(portal_mod, "_execute_list_swaps", _empty_swaps)
    recorded = _install_fake_widgets(monkeypatch)
    portal_mod._render_shift_swap_portal_tab(
        result=sched, is_manager=False, published_blocks=blocks
    )

    d1_sb = next(
        s for s in recorded["selectboxes"] if s["key"] == "swap_portal_driver1_select"
    )
    assert d1_sb["options"] == ["Alice", "Bob"]


def test_swap_portal_open_slot_grounded_custom_fleet_falls_back_to_block_fleet_never_all_vehicles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 26 (M1): Grounded custom-fleet open-slot vehicle picker falls back to block fleet or ['—'], never ALL_VEHICLES."""
    st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    st.session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "mgr@example.com"

    custom_grounded_fleet = [
        VehicleSpec(vehicle_id="801", status="Grounded", shifts_per_day=2, crew_size=1),
        VehicleSpec(vehicle_id="802", status="Grounded", shifts_per_day=2, crew_size=2),
        VehicleSpec(vehicle_id="803", status="Grounded", shifts_per_day=2, crew_size=1),
    ]
    sched = _make_schedule()
    sched.fleet = custom_grounded_fleet
    sched.grid_lookup = {
        (0, "801", "Morning"): "Alice",
        (1, "801", "Morning"): "Bob",
    }
    sched.driver_lookup = {
        ("Alice", 0): ("Morning", "801"),
        ("Bob", 1): ("Morning", "801"),
    }
    st.session_state["schedule_result"] = sched
    blocks = [(sched.cycle_dates.week1_start.isoformat(), "Custom Block", sched, True)]

    async def _empty_swaps(*_a: Any, **_kw: Any) -> list[SwapRequestResponse]:
        return []

    monkeypatch.setattr(portal_mod, "_execute_list_swaps", _empty_swaps)
    recorded = _install_fake_widgets(
        monkeypatch,
        selectbox_overrides={
            "swap_portal_driver2_select": portal_mod.TIME_OFF_PARTNER_KEY
        },
    )
    portal_mod._render_shift_swap_portal_tab(
        result=sched, is_manager=True, published_blocks=blocks
    )

    vid_sb = next(s for s in recorded["selectboxes"] if s["key"] == "mgr_open_slot_vid")
    assert vid_sb["options"] == ["801", "802", "803"]
    mark_open_btn = next(
        b for b in recorded["buttons"] if b["key"] == "btn_mgr_mark_open"
    )
    assert mark_open_btn["disabled"] is False

    # Empty fleet falls back to ["—"] and disables submission.
    empty_sched = _make_schedule()
    empty_sched.fleet = []
    empty_sched.grid_lookup = {}
    empty_sched.driver_lookup = {}
    st.session_state["schedule_result"] = empty_sched
    empty_blocks = [
        (
            empty_sched.cycle_dates.week1_start.isoformat(),
            "Empty Fleet",
            empty_sched,
            True,
        )
    ]
    recorded_empty = _install_fake_widgets(
        monkeypatch,
        selectbox_overrides={
            "swap_portal_driver2_select": portal_mod.TIME_OFF_PARTNER_KEY
        },
    )
    portal_mod._render_shift_swap_portal_tab(
        result=empty_sched, is_manager=True, published_blocks=empty_blocks
    )
    empty_vid_sb = next(
        s for s in recorded_empty["selectboxes"] if s["key"] == "mgr_open_slot_vid"
    )
    assert empty_vid_sb["options"] == ["—"]
    empty_mark_btn = next(
        b for b in recorded_empty["buttons"] if b["key"] == "btn_mgr_mark_open"
    )
    assert empty_mark_btn["disabled"] is True


# ---------------------------------------------------------------------------
# Task 14: Swap Portal Integrity, Warnings, Queue Honesty & Broadcast Delivery
# ---------------------------------------------------------------------------


def _make_task14_december_blocks() -> tuple[
    list[tuple[str, str, ScheduleResult, bool]],
    ScheduleResult,
    ScheduleResult,
]:
    """Builds Block 2 (Dec 6-19) and Block 3 (Dec 10-23) with D01/D02/Json."""
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1),
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=1),
        VehicleSpec(vehicle_id="731", status="Active", shifts_per_day=2, crew_size=1),
    ]
    d01 = DriverProfile(
        name="D01",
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
    )
    d02 = DriverProfile(
        name="D02",
        shift_type="Afternoon",
        status="Active",
        avail_days_per_wk=5,
        min_wkly=3,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
        available_weekdays=[1, 2, 3, 4, 5],  # Off Sun(0) and Sat(6)
        unavailable_days=[7],  # Also PTO on Sun Dec 13 (day_idx=7 in Block 2)
    )
    json_drv = DriverProfile(
        name="Json",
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
    )
    drivers = [d01, d02, json_drv]

    # Block 2: Sun Dec 6 .. Sat Dec 19 (Fri Dec 11 = day 5, Sun Dec 13 = day 7, Mon Dec 14 = day 8)
    b2_grid: dict[tuple[int, str, str], str] = {
        (d_i, v.vehicle_id, shf): "GROUNDED"
        for d_i in range(14)
        for v in fleet
        for shf in ("Morning", "Afternoon")
    }
    b2_grid[(5, "101", "Morning")] = "D01"  # Fri Dec 11 in Block 2
    b2_grid[(7, "101", "Morning")] = "D01"  # Sun Dec 13 AM in Block 2
    b2_grid[(8, "102", "Morning")] = "OPEN (Unfilled)"  # Mon Dec 14 AM open in Block 2
    b2 = ScheduleResult(
        status="OPTIMAL",
        objective_value=1.0,
        solve_time_seconds=0.1,
        assignments=[],
        grid_lookup=b2_grid,
        driver_lookup={
            ("D01", 5): ("Morning", "101"),
            ("D01", 7): ("Morning", "101"),
        },
        fleet=fleet,
        driver_profiles=drivers,
        system_params=SystemConstraintParams(),
        cycle_dates=CycleDateConfig(
            week1_start=date(2026, 12, 6), cycle_length_days=14
        ),
        config=SolverConfig(),
    )

    # Block 3: Thu Dec 10 .. Wed Dec 23 (Fri Dec 11 = day 1, Sun Dec 13 = day 3)
    # D01 has 0 shifts in Block 3; Json works Van 731 in Block 3; Van 102 is OPEN on Fri Dec 11!
    b3_grid: dict[tuple[int, str, str], str] = {
        (d_i, v.vehicle_id, shf): "GROUNDED"
        for d_i in range(14)
        for v in fleet
        for shf in ("Morning", "Afternoon")
    }
    b3_grid[(1, "102", "Morning")] = "OPEN (Unfilled)"  # Fri Dec 11 in Block 3
    b3_grid[(1, "731", "Morning")] = "Json"  # Json's Van 731 in Block 3
    b3_grid[(3, "731", "Morning")] = "Json"
    b3 = ScheduleResult(
        status="OPTIMAL",
        objective_value=1.0,
        solve_time_seconds=0.1,
        assignments=[],
        grid_lookup=b3_grid,
        driver_lookup={
            ("Json", 1): ("Morning", "731"),
            ("Json", 3): ("Morning", "731"),
        },
        fleet=fleet,
        driver_profiles=drivers,
        system_params=SystemConstraintParams(),
        cycle_dates=CycleDateConfig(
            week1_start=date(2026, 12, 10), cycle_length_days=14
        ),
        config=SolverConfig(),
    )
    blocks = [
        (b2.cycle_dates.week1_start.isoformat(), "Block 2", b2, True),
        (b3.cycle_dates.week1_start.isoformat(), "Block 3", b3, False),
    ]
    return blocks, b2, b3


def test_task14_time_off_any_days_empty_default_and_mode_switch_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """(a) Time-Off Any Day(s) defaults to empty ([]) and isolates widget key by pto_day_filter."""
    st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    st.session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    st.session_state[SESSION_DRIVER_NAME_KEY] = "Alice"
    st.session_state[SESSION_DRIVER_PIN_VERSION_KEY] = 1

    sched = _make_schedule()
    st.session_state["schedule_result"] = sched
    blocks = [(sched.cycle_dates.week1_start.isoformat(), "Cycle", sched, True)]

    async def _empty_swaps(*_a: Any, **_kw: Any) -> list[SwapRequestResponse]:
        return []

    monkeypatch.setattr(portal_mod, "_execute_list_swaps", _empty_swaps)

    rec_all = _install_fake_widgets(
        monkeypatch,
        selectbox_overrides={
            "swap_portal_driver1_select": "Alice",
            "swap_portal_driver2_select": portal_mod.TIME_OFF_PARTNER_KEY,
            "swap_portal_pto_scope_radio": "all_days",
        },
    )
    portal_mod._render_shift_swap_portal_tab(
        result=sched, is_manager=False, published_blocks=blocks
    )

    ms_all = [
        m
        for m in rec_all["multiselects"]
        if str(m["key"]).startswith("swap_form_pto_days_")
    ]
    assert ms_all
    assert ms_all[0]["default"] == []
    assert "all_days" in str(ms_all[0]["key"])
    assert any("No Days Selected Yet" in md for md in rec_all["markdown"])

    rec_sched = _install_fake_widgets(
        monkeypatch,
        selectbox_overrides={
            "swap_portal_driver1_select": "Alice",
            "swap_portal_driver2_select": portal_mod.TIME_OFF_PARTNER_KEY,
            "swap_portal_pto_scope_radio": "scheduled_only",
        },
    )
    portal_mod._render_shift_swap_portal_tab(
        result=sched, is_manager=False, published_blocks=blocks
    )

    ms_sched = [
        m
        for m in rec_sched["multiselects"]
        if str(m["key"]).startswith("swap_form_pto_days_")
    ]
    assert ms_sched
    assert ms_sched[0]["default"] == []
    assert "scheduled_only" in str(ms_sched[0]["key"])
    assert ms_sched[0]["key"] != ms_all[0]["key"]
    assert len(ms_sched[0]["options"]) == 1  # Only Alice's scheduled Day 0


def test_task14_block3_zero_shifts_shows_empty_notice_no_json_van731_fallback_and_disables_submit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """(b) When D01 has 0 shifts in Block 3, no fallback slots (Json Van 731) appear and submit is disabled."""
    st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    st.session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    st.session_state[SESSION_DRIVER_NAME_KEY] = "D01"
    st.session_state[SESSION_DRIVER_PIN_VERSION_KEY] = 1

    blocks, b2, _b3 = _make_task14_december_blocks()
    st.session_state["schedule_result"] = b2
    st.session_state["drivers"] = b2.driver_profiles

    async def _empty_swaps(*_a: Any, **_kw: Any) -> list[SwapRequestResponse]:
        return []

    monkeypatch.setattr(portal_mod, "_execute_list_swaps", _empty_swaps)

    rec = _install_fake_widgets(
        monkeypatch,
        selectbox_overrides={
            "swap_portal_target_block_scope": "1",  # Block 3 only
            "swap_portal_driver1_select": "D01",
            "swap_portal_driver2_select": portal_mod.GIVE_SHIFT_PARTNER_KEY,
            "swap_portal_giveaway_recipient_select": "D02",
        },
    )
    portal_mod._render_shift_swap_portal_tab(
        result=b2, is_manager=False, published_blocks=blocks
    )

    d1_sbs = [
        s
        for s in rec["selectboxes"]
        if str(s["key"]).startswith("swap_form_d1_slot_idx_")
    ]
    assert d1_sbs == []
    assert not any(
        "731" in lbl for sb in rec["selectboxes"] for lbl in sb.get("formatted", [])
    )
    assert any("no scheduled shifts" in info.lower() for info in rec["infos"])
    submit_btn = next(
        b for b in rec["buttons"] if b["key"] == "btn_submit_swap_request"
    )
    assert submit_btn["disabled"] is True


def test_task14_same_slot_trade_conflict_blocked() -> None:
    """(c) Same-slot 2-way trade is rejected by _detect_same_day_swap_conflicts."""
    sched = _make_schedule()
    same_slot = {
        "week_of": "2026-06-07",
        "day_idx": 0,
        "day_str": "Sun 7th (W1)",
        "iso_date": "2026-06-07",
        "shift": "Morning Shift",
        "shift_key": "Morning",
        "vehicle": "101",
    }
    conflicts = portal_mod._detect_same_day_swap_conflicts(
        open_mode="swap",
        selected_d1="Alice",
        effective_partner="Bob",
        chosen_d1_slot=same_slot,
        chosen_d2_slot=dict(same_slot),
        active_block_res=sched,
    )
    assert len(conflicts) == 1
    assert "same-slot" in conflicts[0].lower()


def test_task14_cross_block_dec11_pickup_conflict_single_and_combined_vs_block2_positive_control(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    (d) Fri Dec 11 pickup in Block 3 conflicts with D01's Fri Dec 11 shift in Block 2 in BOTH
    single-block Block 3 AND All Published Weeks Combined; Block 2 Mon Dec 14 pickup succeeds.
    """
    st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    st.session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    st.session_state[SESSION_DRIVER_NAME_KEY] = "D01"
    st.session_state[SESSION_DRIVER_PIN_VERSION_KEY] = 1

    blocks, b2, _b3 = _make_task14_december_blocks()
    st.session_state["schedule_result"] = b2
    st.session_state["drivers"] = b2.driver_profiles

    async def _empty_swaps(*_a: Any, **_kw: Any) -> list[SwapRequestResponse]:
        return []

    monkeypatch.setattr(portal_mod, "_execute_list_swaps", _empty_swaps)
    monkeypatch.setattr(portal_mod, "get_hub_today", lambda: date(2026, 12, 6))

    # 1. Single-block Block 3: only open slot in Block 3 is Fri Dec 11 -> cross-block conflict!
    rec_b3 = _install_fake_widgets(
        monkeypatch,
        selectbox_overrides={
            "swap_portal_target_block_scope": "1",
            "swap_portal_driver1_select": "D01",
            "swap_portal_driver2_select": portal_mod.OPEN_SHIFTS_KEY,
            "swap_portal_open_mode_radio": "pickup",
        },
    )
    portal_mod._render_shift_swap_portal_tab(
        result=b2, is_manager=False, published_blocks=blocks
    )
    assert any("2026-12-11" in e or "Fri 11th" in e for e in rec_b3["errors"])
    btn_b3 = next(b for b in rec_b3["buttons"] if b["key"] == "btn_submit_swap_request")
    assert btn_b3["disabled"] is True

    # 2. All Published Weeks Combined: selecting index 1 (Block 3 Fri Dec 11) -> cross-block conflict!
    rec_all = _install_fake_widgets(
        monkeypatch,
        selectbox_overrides={
            "swap_portal_target_block_scope": "ALL",
            "swap_portal_driver1_select": "D01",
            "swap_portal_driver2_select": portal_mod.OPEN_SHIFTS_KEY,
            "swap_portal_open_mode_radio": "pickup",
            "swap_form_d2_slot_idx_2_2026-12-06_D01_OPEN SHIFTS_pickup": 1,
        },
    )
    portal_mod._render_shift_swap_portal_tab(
        result=b2, is_manager=False, published_blocks=blocks
    )
    assert any("Same-Day Conflict" in e for e in rec_all["errors"])
    btn_all = next(
        b for b in rec_all["buttons"] if b["key"] == "btn_submit_swap_request"
    )
    assert btn_all["disabled"] is True

    # 3. Block 2 intra-block positive control (Mon Dec 14 AM open slot, D01 off everywhere) -> allowed!
    rec_b2_ok = _install_fake_widgets(
        monkeypatch,
        selectbox_overrides={
            "swap_portal_target_block_scope": "0",
            "swap_portal_driver1_select": "D01",
            "swap_portal_driver2_select": portal_mod.OPEN_SHIFTS_KEY,
            "swap_portal_open_mode_radio": "pickup",
        },
    )
    portal_mod._render_shift_swap_portal_tab(
        result=b2, is_manager=False, published_blocks=blocks
    )
    assert not any("Same-Day Conflict" in e for e in rec_b2_ok["errors"])
    btn_b2 = next(
        b for b in rec_b2_ok["buttons"] if b["key"] == "btn_submit_swap_request"
    )
    assert btn_b2["disabled"] is False


def test_task14_giveaway_shift_window_and_availability_warnings_respect_d003_privacy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    (e) D01->D02 Sun Dec 13 AM giveaway shows shift-window + availability/PTO warnings in Manager
    Preview & Queue, while Driver View shows shift-window warning ONLY (zero D02 PTO/avail leak).
    """
    blocks, b2, _b3 = _make_task14_december_blocks()
    st.session_state["schedule_result"] = b2
    st.session_state["drivers"] = b2.driver_profiles
    monkeypatch.setattr(portal_mod, "get_hub_today", lambda: date(2026, 12, 6))
    monkeypatch.setattr(
        portal_mod,
        "_get_smtp_configuration",
        lambda: {
            "host": "smtp.gmail.com",
            "port": 587,
            "user": "",
            "password": "",
            "from_email": "",
        },
    )

    sample_giveaway = SwapRequestResponse(
        id="SWP-200",
        weekOf="2026-12-06",
        driver1="D01",
        driver2="D02",
        driver1DayIdx=7,
        driver1Day="Sun 13th (W2)",
        driver1Shift="Morning Shift",
        driver1Vehicle="101",
        driver2DayIdx=None,
        driver2Day="Covers Sun 13th (W2)",
        driver2Shift="Take Over Morning Shift",
        driver2Vehicle="101",
        openShiftRequestMode="giveaway",
        requestKind="giveaway",
        notes="",
        status="Pending",
        submittedAt="2026-12-06",
    )

    async def _list_giveaway(*_a: Any, **_kw: Any) -> list[SwapRequestResponse]:
        return [sample_giveaway]

    monkeypatch.setattr(portal_mod, "_execute_list_swaps", _list_giveaway)

    # 1. Manager Mode: Preview + Queue show BOTH Shift Window and Availability/PTO warnings for D02
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "mgr@example.com"
    rec_mgr = _install_fake_widgets(
        monkeypatch,
        selectbox_overrides={
            "swap_portal_target_block_scope": "0",
            "swap_portal_driver1_select": "D01",
            "swap_portal_driver2_select": portal_mod.GIVE_SHIFT_PARTNER_KEY,
            "swap_portal_giveaway_recipient_select": "D02",
            "swap_form_d1_slot_idx_2_2026-12-06_D01_D02_giveaway": 1,  # Sun Dec 13 AM
        },
    )
    portal_mod._render_shift_swap_portal_tab(
        result=b2, is_manager=True, published_blocks=blocks
    )
    assert any("shift window" in w.lower() for w in rec_mgr["warnings"])
    assert any(
        ("pto" in w.lower() or "unavailable" in w.lower()) and "D02" in w
        for w in rec_mgr["warnings"]
    )
    # Non-blocking: submit button stays enabled!
    mgr_submit = next(
        b for b in rec_mgr["buttons"] if b["key"] == "btn_submit_swap_request"
    )
    assert mgr_submit["disabled"] is False
    queue_df = rec_mgr["dataframes"][0].data
    assert "Shift Window & Availability" in queue_df.columns
    row_text = str(queue_df.iloc[0]["Shift Window & Availability"])
    assert "Shift Window" in row_text
    assert "PTO" in row_text or "Unavailable" in row_text

    # 2. Driver View (D01 PIN-verified): Shift Window warning shown; D02 private PTO/availability NEVER leaked!
    st.session_state.pop(SESSION_MANAGER_EMAIL_KEY, None)
    st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    st.session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    st.session_state[SESSION_DRIVER_NAME_KEY] = "D01"
    st.session_state[SESSION_DRIVER_PIN_VERSION_KEY] = 1

    rec_drv = _install_fake_widgets(
        monkeypatch,
        selectbox_overrides={
            "swap_portal_target_block_scope": "0",
            "swap_portal_driver1_select": "D01",
            "swap_portal_driver2_select": portal_mod.GIVE_SHIFT_PARTNER_KEY,
            "swap_portal_giveaway_recipient_select": "D02",
            "swap_form_d1_slot_idx_2_2026-12-06_D01_D02_giveaway": 1,  # Sun Dec 13 AM
        },
    )
    portal_mod._render_shift_swap_portal_tab(
        result=b2, is_manager=False, published_blocks=blocks
    )
    assert any("shift window" in w.lower() for w in rec_drv["warnings"])
    assert not any(
        "pto" in w.lower() or "unavailable" in w.lower() or "availability" in w.lower()
        for w in rec_drv["warnings"]
    )
    drv_queue_df = rec_drv["dataframes"][0].data
    assert "Shift Window & Availability" not in drv_queue_df.columns

    # 3. Driver View (D02 PIN-verified for self): DOES see OWN PTO / unavailability warning on pickup!
    st.session_state[SESSION_DRIVER_NAME_KEY] = "D02"
    b2.driver_profiles[1].unavailable_days = [7, 8]  # D02 PTO on Mon Dec 14 (day 8)
    rec_self = _install_fake_widgets(
        monkeypatch,
        selectbox_overrides={
            "swap_portal_target_block_scope": "0",
            "swap_portal_driver1_select": "D02",
            "swap_portal_driver2_select": portal_mod.OPEN_SHIFTS_KEY,
            "swap_portal_open_mode_radio": "pickup",
        },
    )
    portal_mod._render_shift_swap_portal_tab(
        result=b2, is_manager=False, published_blocks=blocks
    )
    assert any("shift window" in w.lower() for w in rec_self["warnings"])
    assert any(
        ("pto" in w.lower() or "unavailable" in w.lower()) and "D02" in w
        for w in rec_self["warnings"]
    )


def test_task14_manager_queue_honesty_archived_past_and_duplicate_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    (f) Archived/past-date SWP-116 and duplicate SWP-113/SWP-112 show honest non-live badges,
    Live Eligibility / Staleness flags, disabled Approve & Apply, and enabled Decline.
    """
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "mgr@example.com"
    blocks, b2, _b3 = _make_task14_december_blocks()
    st.session_state["schedule_result"] = b2
    st.session_state["drivers"] = b2.driver_profiles
    monkeypatch.setattr(portal_mod, "get_hub_today", lambda: date(2026, 12, 12))
    monkeypatch.setattr(
        portal_mod,
        "_get_smtp_configuration",
        lambda: {
            "host": "smtp.gmail.com",
            "port": 587,
            "user": "",
            "password": "",
            "from_email": "",
        },
    )

    swp_116_archived = SwapRequestResponse(
        id="SWP-116",
        weekOf="2026-11-08",  # Not in live blocks!
        driver1="D01",
        driver2="D02",
        driver1DayIdx=0,
        driver1Day="Sun 8th (W1)",
        driver1Shift="Morning Shift",
        driver1Vehicle="101",
        driver2DayIdx=None,
        driver2Day="Covers Sun 8th (W1)",
        driver2Shift="Take Over Morning Shift",
        driver2Vehicle="101",
        openShiftRequestMode="giveaway",
        requestKind="giveaway",
        notes="",
        status="Pending",
        submittedAt="2026-11-05",
    )
    swp_112_approved = SwapRequestResponse(
        id="SWP-112",
        weekOf="2026-12-06",
        driver1="D01",
        driver2="OPEN SHIFTS",
        driver1DayIdx=None,
        driver1Day="Pick Up Only",
        driver1Shift="Extra Shift Pickup",
        driver1Vehicle="",
        driver2DayIdx=8,
        driver2Day="Mon 14th (W2)",
        driver2Shift="Morning Shift",
        driver2Vehicle="102",
        openShiftRequestMode="pickup",
        requestKind="pickup",
        notes="",
        status="Approved",
        submittedAt="2026-12-10",
    )
    swp_113_dup = swp_112_approved.model_copy(
        update={"id": "SWP-113", "status": "Pending", "submittedAt": "2026-12-11"}
    )
    swp_past_live = SwapRequestResponse(
        id="SWP-114",
        weekOf="2026-12-06",
        driver1="D01",
        driver2="D02",
        driver1DayIdx=5,  # Fri Dec 11 < hub_today (Dec 12)
        driver1Day="Fri 11th (W1)",
        driver1Shift="Morning Shift",
        driver1Vehicle="101",
        driver2DayIdx=None,
        driver2Day="Covers Fri 11th (W1)",
        driver2Shift="Take Over Morning Shift",
        driver2Vehicle="101",
        openShiftRequestMode="giveaway",
        requestKind="giveaway",
        notes="",
        status="Pending",
        submittedAt="2026-12-10",
    )

    async def _list_queue(*_a: Any, **_kw: Any) -> list[SwapRequestResponse]:
        return [swp_116_archived, swp_113_dup, swp_112_approved, swp_past_live]

    monkeypatch.setattr(portal_mod, "_execute_list_swaps", _list_queue)

    # Check SWP-116 selected: non-live rows say "— (Archived / Not Live)", Approve disabled, Decline enabled
    rec_116 = _install_fake_widgets(
        monkeypatch,
        selectbox_overrides={"swap_manager_target_id": "SWP-116"},
    )
    portal_mod._render_shift_swap_portal_tab(
        result=b2, is_manager=True, published_blocks=blocks
    )
    qdf = rec_116["dataframes"][0].data
    row_116 = qdf[qdf["ID"] == "SWP-116"].iloc[0]
    assert row_116["2-Person Qualification Check"] == "— (Archived / Not Live)"
    assert row_116["Consecutive Days Check"] == "— (Archived / Not Live)"
    assert "Archived" in str(row_116["Live Eligibility / Staleness"])

    row_113 = qdf[qdf["ID"] == "SWP-113"].iloc[0]
    assert "Duplicate" in str(row_113["Live Eligibility / Staleness"])

    row_114 = qdf[qdf["ID"] == "SWP-114"].iloc[0]
    assert "Past Date" in str(row_114["Live Eligibility / Staleness"])

    approve_116 = next(
        b for b in rec_116["buttons"] if b["key"] == "btn_approve_swap_req_SWP-116"
    )
    decline_116 = next(
        b for b in rec_116["buttons"] if b["key"] == "btn_decline_swap_req_SWP-116"
    )
    assert approve_116["disabled"] is True
    assert decline_116["disabled"] is False

    # Check SWP-113 (duplicate of Approved SWP-112) selected: Approve disabled, Decline enabled
    rec_113 = _install_fake_widgets(
        monkeypatch,
        selectbox_overrides={"swap_manager_target_id": "SWP-113"},
    )
    portal_mod._render_shift_swap_portal_tab(
        result=b2, is_manager=True, published_blocks=blocks
    )
    approve_113 = next(
        b for b in rec_113["buttons"] if b["key"] == "btn_approve_swap_req_SWP-113"
    )
    decline_113 = next(
        b for b in rec_113["buttons"] if b["key"] == "btn_decline_swap_req_SWP-113"
    )
    assert approve_113["disabled"] is True
    assert decline_113["disabled"] is False


def test_task14_bidirectional_request_id_scoped_decision_key_rerun_races(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    (g) Bidirectional rerun-race test: stale click on A's decision key while B is selected acts on
    neither A nor B; fresh click on B's key acts strictly on B (and vice versa for B stale / A fresh).
    """
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "mgr@example.com"
    blocks, b2, _b3 = _make_task14_december_blocks()
    st.session_state["schedule_result"] = b2
    st.session_state["drivers"] = b2.driver_profiles
    monkeypatch.setattr(portal_mod, "get_hub_today", lambda: date(2026, 12, 6))
    monkeypatch.setattr(
        portal_mod,
        "_get_smtp_configuration",
        lambda: {
            "host": "smtp.gmail.com",
            "port": 587,
            "user": "",
            "password": "",
            "from_email": "",
        },
    )

    req_a = SwapRequestResponse(
        id="SWP-A",
        weekOf="2026-12-06",
        driver1="D01",
        driver2="OPEN SHIFTS",
        driver1DayIdx=None,
        driver1Day="Pick Up Only",
        driver1Shift="Extra Shift Pickup",
        driver1Vehicle="",
        driver2DayIdx=8,
        driver2Day="Mon 14th (W2)",
        driver2Shift="Morning Shift",
        driver2Vehicle="102",
        openShiftRequestMode="pickup",
        requestKind="pickup",
        notes="",
        status="Pending",
        submittedAt="2026-12-06",
    )
    req_b = SwapRequestResponse(
        id="SWP-B",
        weekOf="2026-12-06",
        driver1="D01",
        driver2="D02",
        driver1DayIdx=7,
        driver1Day="Sun 13th (W2)",
        driver1Shift="Morning Shift",
        driver1Vehicle="101",
        driver2DayIdx=None,
        driver2Day="Covers Sun 13th (W2)",
        driver2Shift="Take Over Morning Shift",
        driver2Vehicle="101",
        openShiftRequestMode="giveaway",
        requestKind="giveaway",
        notes="",
        status="Pending",
        submittedAt="2026-12-06",
    )

    async def _list_ab(*_a: Any, **_kw: Any) -> list[SwapRequestResponse]:
        return [req_a, req_b]

    acted_calls: list[tuple[str, str]] = []

    async def _fake_update(req_id: str, payload: Any, **_kw: Any) -> Any:
        acted_calls.append((req_id, payload.status))
        return MagicMock(
            id=req_id,
            status=payload.status,
            scheduleUpdated=True,
            request=(req_a if req_id == "SWP-A" else req_b).model_copy(
                update={"status": payload.status}
            ),
        )

    monkeypatch.setattr(portal_mod, "_execute_list_swaps", _list_ab)
    monkeypatch.setattr(portal_mod, "_execute_swap_status_update", _fake_update)
    monkeypatch.setattr(
        portal_mod, "_sync_session_schedule_from_db", lambda **_kw: blocks
    )
    monkeypatch.setattr(st, "rerun", lambda: None)

    # 1. Stale click on SWP-A while SWP-B is selected -> acts on NEITHER A nor B
    _install_fake_widgets(
        monkeypatch,
        selectbox_overrides={"swap_manager_target_id": "SWP-B"},
        button_clicks={"btn_approve_swap_req_SWP-A": True},
    )
    portal_mod._render_shift_swap_portal_tab(
        result=b2, is_manager=True, published_blocks=blocks
    )
    assert acted_calls == []

    # 2. Fresh click on SWP-B while SWP-B is selected -> acts strictly on SWP-B
    _install_fake_widgets(
        monkeypatch,
        selectbox_overrides={"swap_manager_target_id": "SWP-B"},
        button_clicks={"btn_approve_swap_req_SWP-B": True},
    )
    portal_mod._render_shift_swap_portal_tab(
        result=b2, is_manager=True, published_blocks=blocks
    )
    assert acted_calls == [("SWP-B", "Approved")]

    # 3. Reverse direction: stale click on SWP-B while SWP-A is selected -> acts on NEITHER
    acted_calls.clear()
    _install_fake_widgets(
        monkeypatch,
        selectbox_overrides={"swap_manager_target_id": "SWP-A"},
        button_clicks={"btn_decline_swap_req_SWP-B": True},
    )
    portal_mod._render_shift_swap_portal_tab(
        result=b2, is_manager=True, published_blocks=blocks
    )
    assert acted_calls == []

    # 4. Fresh click on SWP-A while SWP-A is selected -> acts strictly on SWP-A
    _install_fake_widgets(
        monkeypatch,
        selectbox_overrides={"swap_manager_target_id": "SWP-A"},
        button_clicks={"btn_decline_swap_req_SWP-A": True},
    )
    portal_mod._render_shift_swap_portal_tab(
        result=b2, is_manager=True, published_blocks=blocks
    )
    assert acted_calls == [("SWP-A", "Declined")]


def test_task14_email_blast_past_date_guard_and_delivery_status_feedback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    (h) Past-date open-shift broadcast disables button + warns; error/skipped delivery_status
    renders st.error/st.warning instead of false st.success.
    """
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "mgr@example.com"
    blocks, b2, _b3 = _make_task14_december_blocks()
    st.session_state["schedule_result"] = b2
    st.session_state["drivers"] = b2.driver_profiles

    async def _empty_swaps(*_a: Any, **_kw: Any) -> list[SwapRequestResponse]:
        return []

    monkeypatch.setattr(portal_mod, "_execute_list_swaps", _empty_swaps)
    monkeypatch.setattr(
        portal_mod,
        "_get_smtp_configuration",
        lambda: {
            "host": "smtp.gmail.com",
            "port": 587,
            "user": "ops@example.com",
            "password": "",
            "from_email": "ops@example.com",
        },
    )

    # 1. Past-date open slot (Mon Dec 14 < hub_today Dec 25) -> warning + disabled button
    monkeypatch.setattr(portal_mod, "get_hub_today", lambda: date(2026, 12, 25))
    rec_past = _install_fake_widgets(monkeypatch)
    portal_mod._render_shift_swap_portal_tab(
        result=b2, is_manager=True, published_blocks=blocks
    )
    blast_past_btn = next(
        b
        for b in rec_past["buttons"]
        if str(b["key"]).startswith("btn_send_open_blast_")
    )
    assert blast_past_btn["disabled"] is True
    assert any("past" in w.lower() for w in rec_past["warnings"])

    # 2. Live/future date + real email_service shape ("error") -> st.error, zero st.success
    monkeypatch.setattr(portal_mod, "get_hub_today", lambda: date(2026, 12, 6))
    monkeypatch.setattr(
        portal_mod,
        "_notify_eligible_drivers_of_open_shift",
        lambda *_a, **_kw: {
            "sent": False,
            "mode": "error",
            "error": "SMTP auth rejected",
            "recipients": ["d01@example.com"],
            "eligible_drivers": ["D01"],
            "log_entry": {"delivery_status": "error"},
        },
    )
    rec_err = _install_fake_widgets(
        monkeypatch,
        button_clicks={"btn_send_open_blast_2026-12-06_8_102_Morning": True},
    )
    portal_mod._render_shift_swap_portal_tab(
        result=b2, is_manager=True, published_blocks=blocks
    )
    assert any("smtp auth rejected" in e.lower() for e in rec_err["errors"])
    assert rec_err["successes"] == []

    # 3. Live/future date + real email_service shape ("skipped") -> st.warning, zero st.error/st.success
    monkeypatch.setattr(
        portal_mod,
        "_notify_eligible_drivers_of_open_shift",
        lambda *_a, **_kw: {
            "sent": False,
            "mode": "skipped",
            "error": "No recipients",
            "recipients": [],
            "eligible_drivers": [],
            "log_entry": {"delivery_status": "skipped"},
        },
    )
    rec_skip = _install_fake_widgets(
        monkeypatch,
        button_clicks={"btn_send_open_blast_2026-12-06_8_102_Morning": True},
    )
    portal_mod._render_shift_swap_portal_tab(
        result=b2, is_manager=True, published_blocks=blocks
    )
    assert any(
        "no recipients" in w.lower() or "skipped" in w.lower()
        for w in rec_skip["warnings"]
    )
    assert rec_skip["errors"] == []
    assert rec_skip["successes"] == []

    # 4. Live/future date + real email_service shape ("prepared") -> st.info, zero st.error/st.success
    monkeypatch.setattr(
        portal_mod,
        "_notify_eligible_drivers_of_open_shift",
        lambda *_a, **_kw: {
            "sent": False,
            "mode": "prepared",
            "error": "SMTP credentials not configured",
            "recipients": ["d01@example.com"],
            "eligible_drivers": ["D01"],
            "log_entry": {"delivery_status": "prepared"},
        },
    )
    rec_prep = _install_fake_widgets(
        monkeypatch,
        button_clicks={"btn_send_open_blast_2026-12-06_8_102_Morning": True},
    )
    portal_mod._render_shift_swap_portal_tab(
        result=b2, is_manager=True, published_blocks=blocks
    )
    assert any("prepared" in info.lower() for info in rec_prep["infos"])
    assert rec_prep["errors"] == []
    assert rec_prep["successes"] == []

    # 5. Live/future date + real email_service shape ("smtp"/"sent") -> st.success, zero st.error
    monkeypatch.setattr(st, "rerun", lambda: None)
    monkeypatch.setattr(
        portal_mod,
        "_notify_eligible_drivers_of_open_shift",
        lambda *_a, **_kw: {
            "sent": True,
            "mode": "smtp",
            "error": None,
            "recipients": ["d01@example.com"],
            "eligible_drivers": ["D01"],
            "log_entry": {"delivery_status": "sent"},
        },
    )
    rec_sent = _install_fake_widgets(
        monkeypatch,
        button_clicks={"btn_send_open_blast_2026-12-06_8_102_Morning": True},
    )
    portal_mod._render_shift_swap_portal_tab(
        result=b2, is_manager=True, published_blocks=blocks
    )
    assert any(
        "dispatched open shift email alert" in s.lower() for s in rec_sent["successes"]
    )
    assert rec_sent["errors"] == []


# ---------------------------------------------------------------------------
# Track 3: Broadcast Error Isolation (High #2) & 2-Crew Seat Fingerprints (Medium #1)
# ---------------------------------------------------------------------------


def _seed_portal_sqlite_db(
    db_path: Path,
    res: ScheduleResult,
) -> tuple[Any, Any]:
    """Creates an isolated async SQLite DB seeded with a live schedule block."""
    import asyncio

    from sqlalchemy.ext.asyncio import (
        AsyncSession,
        async_sessionmaker,
        create_async_engine,
    )

    from src.database import (
        PRIMARY_ACTIVE_META_ID,
        ActiveScheduleMetadataORM,
        AssignmentRecordORM,
        Base,
        CycleDateConfigORM,
        DriverProfileORM,
        SolverConfigORM,
        SystemConstraintParamsORM,
        VehicleSpecORM,
    )

    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", future=True)
    maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    async def _seed() -> None:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with maker() as db:
            db.add(
                CycleDateConfigORM(
                    id=1,
                    week1_start=res.cycle_dates.week1_start,
                    cycle_length_days=res.cycle_dates.cycle_length_days,
                )
            )
            db.add(SystemConstraintParamsORM(id=1))
            db.add(SolverConfigORM(id=1))
            db.add(
                ActiveScheduleMetadataORM(
                    id=PRIMARY_ACTIVE_META_ID,
                    status=res.status,
                    objective_value=0.0,
                    solve_time_seconds=0.0,
                    grid_lookup_serialized={
                        f"{day_idx}|{veh_id}|{shf_key}": drv
                        for (day_idx, veh_id, shf_key), drv in res.grid_lookup.items()
                    },
                    driver_lookup_serialized={
                        f"{drv}|{day_idx}": [val[0], val[1]]
                        for (drv, day_idx), val in res.driver_lookup.items()
                    },
                )
            )
            for v in res.fleet:
                db.add(VehicleSpecORM.from_domain(v))
            for d in res.driver_profiles:
                db.add(DriverProfileORM.from_domain(d))
            day_map = {d[0]: d for d in res.cycle_dates.day_labels}
            for (day_idx, veh_id, shf_key), drv in res.grid_lookup.items():
                if not drv or drv.upper().startswith(
                    ("OPEN", "GROUNDED", "CALLED OUT")
                ):
                    continue
                _, wk_num, day_lbl, iso_dt = day_map[day_idx]
                db.add(
                    AssignmentRecordORM(
                        day_idx=day_idx,
                        week_num=wk_num,
                        day_label=day_lbl,
                        calendar_date=iso_dt,
                        vehicle=veh_id,
                        shift=shf_key,
                        driver=drv,
                    )
                )
            await db.commit()

    asyncio.run(_seed())
    return engine, maker


def test_swap_portal_past_date_callout_vacate_and_mark_open_isolate_broadcast_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    High #2: Past-date broadcast ValueError and post-commit SMTP/DB errors during
    Call-Out+Vacate and Mark Slot OPEN log and surface a warning while confirming the
    committed DB mutation and calling st.rerun() cleanly.
    """
    import asyncio
    from contextlib import asynccontextmanager

    from sqlalchemy import select
    from sqlalchemy.exc import SQLAlchemyError

    from src import email_service as email_mod
    from src import swap_routes as swap_mod
    from src.database import (
        PRIMARY_ACTIVE_META_ID,
        ActiveScheduleMetadataORM,
        CallOutRecordORM,
    )

    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "mgr@example.com"
    sched = _make_schedule()
    sched.grid_lookup[(0, "101", "Morning")] = "Alice"
    sched.grid_lookup[(1, "101", "Morning")] = "Bob"
    sched.grid_lookup[(2, "101", "Morning")] = "Alice"
    sched.driver_lookup = {
        ("Alice", 0): ("Morning", "101"),
        ("Bob", 1): ("Morning", "101"),
        ("Alice", 2): ("Morning", "101"),
    }
    st.session_state["schedule_result"] = sched
    st.session_state["drivers"] = sched.driver_profiles

    db_file = tmp_path / "swap_portal_broadcast_iso.db"
    engine, maker = _seed_portal_sqlite_db(db_file, sched)

    async def _noop_init() -> None:
        return None

    @asynccontextmanager
    async def _fake_session() -> Any:
        async with maker() as s:
            yield s

    monkeypatch.setattr(swap_mod, "init_db", _noop_init)
    monkeypatch.setattr(swap_mod, "get_db_session", _fake_session)
    monkeypatch.setattr(portal_mod, "run_async", lambda coro: asyncio.run(coro))
    monkeypatch.setattr(
        portal_mod,
        "_get_smtp_configuration",
        lambda: {
            "host": "smtp.gmail.com",
            "port": 587,
            "user": "ops@example.com",
            "password": "",
            "from_email": "ops@example.com",
        },
    )

    async def _empty_swaps(*_a: Any, **_kw: Any) -> list[SwapRequestResponse]:
        return []

    monkeypatch.setattr(portal_mod, "_execute_list_swaps", _empty_swaps)

    def _sync_blocks(**_kw: Any) -> list[tuple[str, str, ScheduleResult, bool]]:
        async def _read_grid() -> dict[tuple[int, str, str], str]:
            async with maker() as s:
                meta = await s.get(ActiveScheduleMetadataORM, PRIMARY_ACTIVE_META_ID)
                assert meta is not None
                out: dict[tuple[int, str, str], str] = {}
                for k, v in (meta.grid_lookup_serialized or {}).items():
                    d_s, veh, shf = k.split("|", 2)
                    out[(int(d_s), veh, shf)] = str(v)
                return out

        sched.grid_lookup = asyncio.run(_read_grid())
        st.session_state["schedule_result"] = sched
        return [(sched.cycle_dates.week1_start.isoformat(), "Cycle", sched, True)]

    monkeypatch.setattr(portal_mod, "_sync_session_schedule_from_db", _sync_blocks)

    rerun_calls: list[int] = []
    monkeypatch.setattr(st, "rerun", lambda: rerun_calls.append(1))

    # Past hub_today (2026-06-15 > 2026-06-07..09) triggers real ValueError in _notify_eligible_drivers_of_open_shift
    monkeypatch.setattr(portal_mod, "get_hub_today", lambda: date(2026, 6, 15))
    monkeypatch.setattr(email_mod, "get_hub_today", lambda: date(2026, 6, 15))

    try:
        blocks = [(sched.cycle_dates.week1_start.isoformat(), "Cycle", sched, True)]

        # 1. Past-date Call-Out + Vacate -> CallOut persisted, slot vacated, warning surfaced, rerun called
        rec_co = _install_fake_widgets(
            monkeypatch,
            selectbox_overrides={
                "mgr_callout_block_idx": 0,
                "mgr_callout_driver_sel": "Alice",
                "mgr_callout_slot_sel_2026-06-07_Alice": 0,
                "mgr_callout_slot_mode": "vacate_open",
            },
            button_clicks={"btn_mgr_record_callout": True},
        )
        portal_mod._render_shift_swap_portal_tab(
            result=sched, is_manager=True, published_blocks=blocks
        )

        async def _verify_co() -> tuple[int, str]:
            async with maker() as s:
                rows = (await s.execute(select(CallOutRecordORM))).scalars().all()
                meta = await s.get(ActiveScheduleMetadataORM, PRIMARY_ACTIVE_META_ID)
                assert meta is not None
                return len(rows), str(meta.grid_lookup_serialized.get("0|101|Morning"))

        co_count, cell_0 = asyncio.run(_verify_co())
        assert co_count == 1
        assert cell_0 == "OPEN (Unfilled)"
        assert rec_co["errors"] == []
        assert any(
            "open-shift" in w.lower() or "email" in w.lower()
            for w in rec_co["warnings"]
        )
        assert any("call-out" in s.lower() for s in rec_co["successes"])
        assert len(rerun_calls) == 1

        # Simulate rerun: flash warning & success appear once and clear from session_state
        rec_co_rerun = _install_fake_widgets(monkeypatch)
        portal_mod._render_shift_swap_portal_tab(
            result=sched, is_manager=True, published_blocks=blocks
        )
        assert any(
            "open-shift" in w.lower() or "email" in w.lower()
            for w in rec_co_rerun["warnings"]
        )
        assert any("call-out" in s.lower() for s in rec_co_rerun["successes"])

        # 2. Past-date Mark Slot as OPEN -> DB vacated, warning surfaced, no error, rerun called
        rec_open = _install_fake_widgets(
            monkeypatch,
            selectbox_overrides={
                "mgr_open_slot_block_idx": 0,
                "mgr_open_slot_day": "Day 1: Mon 8th (W1, 2026-06-08)",
                "mgr_open_slot_vid": "101",
                "mgr_open_slot_shift": "Morning",
            },
            button_clicks={"btn_mgr_mark_open": True},
        )
        portal_mod._render_shift_swap_portal_tab(
            result=sched, is_manager=True, published_blocks=blocks
        )

        async def _verify_cell_1() -> str:
            async with maker() as s:
                meta = await s.get(ActiveScheduleMetadataORM, PRIMARY_ACTIVE_META_ID)
                assert meta is not None
                return str(meta.grid_lookup_serialized.get("1|101|Morning"))

        assert asyncio.run(_verify_cell_1()) == "OPEN (Unfilled)"
        assert rec_open["errors"] == []
        assert any(
            "open-shift" in w.lower() or "email" in w.lower()
            for w in rec_open["warnings"]
        )
        assert any("open" in s.lower() for s in rec_open["successes"])
        assert len(rerun_calls) == 2

        # 3. Future-date SQLAlchemyError / OSError from broadcast on Mark Slot OPEN -> DB vacated, warning surfaced, rerun called
        monkeypatch.setattr(portal_mod, "get_hub_today", lambda: date(2026, 6, 7))
        monkeypatch.setattr(email_mod, "get_hub_today", lambda: date(2026, 6, 7))
        monkeypatch.setattr(
            portal_mod,
            "_notify_eligible_drivers_of_open_shift",
            MagicMock(side_effect=SQLAlchemyError("email log write failed")),
        )
        rec_open_db = _install_fake_widgets(
            monkeypatch,
            selectbox_overrides={
                "mgr_open_slot_block_idx": 0,
                "mgr_open_slot_day": "Day 2: Tue 9th (W1, 2026-06-09)",
                "mgr_open_slot_vid": "101",
                "mgr_open_slot_shift": "Morning",
            },
            button_clicks={"btn_mgr_mark_open": True},
        )
        portal_mod._render_shift_swap_portal_tab(
            result=sched, is_manager=True, published_blocks=blocks
        )

        async def _verify_cell_2() -> str:
            async with maker() as s:
                meta = await s.get(ActiveScheduleMetadataORM, PRIMARY_ACTIVE_META_ID)
                assert meta is not None
                return str(meta.grid_lookup_serialized.get("2|101|Morning"))

        assert asyncio.run(_verify_cell_2()) == "OPEN (Unfilled)"
        assert rec_open_db["errors"] == []
        assert any(
            "open-shift" in w.lower() or "email" in w.lower()
            for w in rec_open_db["warnings"]
        )
        assert any("open" in s.lower() for s in rec_open_db["successes"])
        assert len(rerun_calls) == 3
    finally:
        asyncio.run(engine.dispose())


def test_swap_portal_approve_pto_and_swap_to_open_isolate_broadcast_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    High #2: Approving a PTO request or Swap-into-OPEN request that vacates a past/erroring
    broadcast slot still commits the approval in DB, surfaces a warning, and reruns cleanly.
    """
    import asyncio
    from contextlib import asynccontextmanager

    from src import email_service as email_mod
    from src import swap_routes as swap_mod
    from src.database import SwapRequestORM

    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "mgr@example.com"
    sched = _make_schedule()
    sched.grid_lookup[(0, "101", "Morning")] = "Alice"
    sched.grid_lookup[(1, "101", "Morning")] = "Alice"
    sched.grid_lookup[(2, "101", "Morning")] = "OPEN (Unfilled)"
    sched.grid_lookup[(3, "101", "Morning")] = "Bob"
    sched.driver_lookup = {
        ("Alice", 0): ("Morning", "101"),
        ("Alice", 1): ("Morning", "101"),
        ("Bob", 3): ("Morning", "101"),
    }
    st.session_state["schedule_result"] = sched
    st.session_state["drivers"] = sched.driver_profiles

    db_file = tmp_path / "swap_portal_approve_iso.db"
    engine, maker = _seed_portal_sqlite_db(db_file, sched)

    async def _seed_swaps() -> None:
        async with maker() as s:
            s.add(
                SwapRequestORM(
                    id="SWP-PTO-1",
                    week_of="2026-06-07",
                    driver1="Alice",
                    driver2=portal_mod.TIME_OFF_PARTNER_KEY,
                    driver1Day="Sun 7th (W1), Mon 8th (W1)",
                    driver1DayIdx=0,
                    driver1Shift="Morning",
                    driver1Vehicle="101",
                    driver2Day="Requested Off",
                    driver2DayIdx=1,
                    driver2Shift="Time Off / PTO",
                    driver2Vehicle="",
                    request_kind="time_off",
                    openShiftRequestMode="swap",
                    pto_day_indices=[0, 1],
                    vacated_slots=[
                        {"day_idx": 0, "shift": "Morning", "vehicle": "101"},
                        {"day_idx": 1, "shift": "Morning", "vehicle": "101"},
                    ],
                    notes="[TIME OFF REQUEST] Days: Sun 7th (W1), Mon 8th (W1)",
                    status="Pending",
                    submitted_at="2026-06-06 08:00",
                )
            )
            s.add(
                SwapRequestORM(
                    id="SWP-MOV-1",
                    week_of="2026-06-07",
                    driver1="Bob",
                    driver2=portal_mod.OPEN_SHIFTS_KEY,
                    driver1Day="Wed 10th (W1)",
                    driver1DayIdx=3,
                    driver1Shift="Morning",
                    driver1Vehicle="101",
                    driver2Day="Tue 9th (W1)",
                    driver2DayIdx=2,
                    driver2Shift="Morning",
                    driver2Vehicle="101",
                    request_kind="swap",
                    openShiftRequestMode="swap",
                    notes="",
                    status="Pending",
                    submitted_at="2026-06-06 09:00",
                )
            )
            await s.commit()

    asyncio.run(_seed_swaps())

    async def _noop_init() -> None:
        return None

    @asynccontextmanager
    async def _fake_session() -> Any:
        async with maker() as s:
            yield s

    monkeypatch.setattr(swap_mod, "init_db", _noop_init)
    monkeypatch.setattr(swap_mod, "get_db_session", _fake_session)
    monkeypatch.setattr(portal_mod, "run_async", lambda coro: asyncio.run(coro))
    monkeypatch.setattr(
        portal_mod,
        "_get_smtp_configuration",
        lambda: {
            "host": "smtp.gmail.com",
            "port": 587,
            "user": "ops@example.com",
            "password": "",
            "from_email": "ops@example.com",
        },
    )
    # Keep queue items eligible on hub_today=2026-06-07, while making broadcast fail
    monkeypatch.setattr(portal_mod, "get_hub_today", lambda: date(2026, 6, 7))
    monkeypatch.setattr(email_mod, "get_hub_today", lambda: date(2026, 6, 7))
    monkeypatch.setattr(swap_mod, "get_hub_today", lambda: date(2026, 6, 7))

    broadcast_calls: list[int] = []

    def _boom_broadcast(*_a: Any, **kw: Any) -> dict[str, Any]:
        broadcast_calls.append(int(kw["day_idx"]))
        if int(kw["day_idx"]) == 0:
            raise ValueError("Cannot broadcast open shift alert for past date")
        raise OSError("SMTP relay connection reset")

    monkeypatch.setattr(
        portal_mod, "_notify_eligible_drivers_of_open_shift", _boom_broadcast
    )
    monkeypatch.setattr(
        portal_mod,
        "_sync_session_schedule_from_db",
        lambda **_kw: [
            (sched.cycle_dates.week1_start.isoformat(), "Cycle", sched, True)
        ],
    )
    rerun_calls: list[int] = []
    monkeypatch.setattr(st, "rerun", lambda: rerun_calls.append(1))

    try:
        blocks = [(sched.cycle_dates.week1_start.isoformat(), "Cycle", sched, True)]

        # 1. Approve PTO request (2 vacated shifts -> both fail broadcast independently; approval commits!)
        rec_pto = _install_fake_widgets(
            monkeypatch,
            selectbox_overrides={"swap_manager_target_id": "SWP-PTO-1"},
            button_clicks={"btn_approve_swap_req_SWP-PTO-1": True},
        )
        portal_mod._render_shift_swap_portal_tab(
            result=sched, is_manager=True, published_blocks=blocks
        )
        assert broadcast_calls == [0, 1]
        assert rec_pto["errors"] == []
        assert any(
            "open-shift" in w.lower() or "broadcast" in w.lower()
            for w in rec_pto["warnings"]
        )
        assert any("SWP-PTO-1" in s and "Approved" in s for s in rec_pto["successes"])
        assert len(rerun_calls) == 1

        # 2. Approve Swap-into-OPEN request (vacated driver1 slot broadcast fails -> approval commits!)
        broadcast_calls.clear()
        rec_mov = _install_fake_widgets(
            monkeypatch,
            selectbox_overrides={"swap_manager_target_id": "SWP-MOV-1"},
            button_clicks={"btn_approve_swap_req_SWP-MOV-1": True},
        )
        portal_mod._render_shift_swap_portal_tab(
            result=sched, is_manager=True, published_blocks=blocks
        )
        assert broadcast_calls == [3]
        assert rec_mov["errors"] == []
        assert any(
            "open-shift" in w.lower() or "broadcast" in w.lower()
            for w in rec_mov["warnings"]
        )
        assert any("SWP-MOV-1" in s and "Approved" in s for s in rec_mov["successes"])
        assert len(rerun_calls) == 2

        async def _check_statuses() -> tuple[str, str]:
            async with maker() as s:
                r1 = await s.get(SwapRequestORM, "SWP-PTO-1")
                r2 = await s.get(SwapRequestORM, "SWP-MOV-1")
                assert r1 is not None and r2 is not None
                return r1.status, r2.status

        assert asyncio.run(_check_statuses()) == ("Approved", "Approved")
    finally:
        asyncio.run(engine.dispose())


def test_swap_portal_two_crew_seat_preserving_fingerprints_and_independent_approvals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Medium #1: 2-crew Seat 1 vs Seat 2 requests on the same vehicle/day/shift produce distinct
    fingerprints and remain independently approvable in the Swap Portal UI, while true
    identical-seat duplicates still collide.
    """
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "mgr@example.com"
    cd = CycleDateConfig(week1_start=date(2026, 12, 6), cycle_length_days=14)
    fleet_2c = [
        VehicleSpec(vehicle_id="201", status="Active", shifts_per_day=2, crew_size=2)
    ]
    drivers_2c = [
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
            two_person_qualified=True,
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
    ]
    sched_2c = ScheduleResult(
        status="OPTIMAL",
        objective_value=1.0,
        solve_time_seconds=0.1,
        assignments=[],
        grid_lookup={
            (7, "201", "Morning"): "OPEN (Unfilled)",
            (7, "201", "Morning (Seat 2)"): "OPEN (Unfilled)",
        },
        driver_lookup={},
        fleet=fleet_2c,
        driver_profiles=drivers_2c,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        config=SolverConfig(),
    )
    st.session_state["schedule_result"] = sched_2c
    st.session_state["drivers"] = drivers_2c
    blocks = [(cd.week1_start.isoformat(), "Block 1", sched_2c, True)]
    monkeypatch.setattr(portal_mod, "get_hub_today", lambda: date(2026, 12, 6))
    monkeypatch.setattr(
        portal_mod,
        "_get_smtp_configuration",
        lambda: {
            "host": "smtp.gmail.com",
            "port": 587,
            "user": "",
            "password": "",
            "from_email": "",
        },
    )

    # 1. Direct fingerprint check: same driver picking up Seat 1 vs Seat 2 must NOT collide;
    #    identical-seat variants ("Morning Shift" vs "Morning Shift (Seat 1)") MUST collide.
    req_alice_s1 = SwapRequestResponse(
        id="SWP-FP-1",
        weekOf="2026-12-06",
        driver1="Alice",
        driver2="OPEN SHIFTS",
        driver1DayIdx=None,
        driver1Day="Pick Up Only",
        driver1Shift="Extra Shift Pickup",
        driver1Vehicle="",
        driver2DayIdx=7,
        driver2Day="Sun 13th (W2)",
        driver2Shift="Morning Shift (Seat 1)",
        driver2Vehicle="201",
        openShiftRequestMode="pickup",
        requestKind="pickup",
        notes="",
        status="Pending",
        submittedAt="2026-12-06 08:00",
    )
    req_alice_s2 = req_alice_s1.model_copy(
        update={"id": "SWP-FP-2", "driver2Shift": "Morning Shift (Seat 2)"}
    )
    req_alice_s1_dup = req_alice_s1.model_copy(
        update={
            "id": "SWP-FP-3",
            "driver2Shift": "Morning Shift",
            "submittedAt": "2026-12-06 09:00",
        }
    )
    req_alice_s2_dup = req_alice_s2.model_copy(
        update={
            "id": "SWP-FP-4",
            "driver2Shift": "Morning (Seat 2)",
            "submittedAt": "2026-12-06 09:30",
        }
    )
    assert portal_mod._swap_request_fingerprint(
        req_alice_s1, sched_2c
    ) != portal_mod._swap_request_fingerprint(req_alice_s2, sched_2c)
    assert portal_mod._swap_request_fingerprint(
        req_alice_s1, sched_2c
    ) == portal_mod._swap_request_fingerprint(req_alice_s1_dup, sched_2c)
    assert portal_mod._swap_request_fingerprint(
        req_alice_s2, sched_2c
    ) == portal_mod._swap_request_fingerprint(req_alice_s2_dup, sched_2c)

    # 2. UI queue & independent approval check for Seat 1 vs Seat 2 + identical-seat duplicate collision
    req_s1 = req_alice_s1.model_copy(update={"id": "SWP-SEAT1"})
    req_s2 = req_alice_s2.model_copy(update={"id": "SWP-SEAT2", "driver1": "Bob"})
    # True identical-seat duplicate for Seat 1 (should still collide!)
    req_s1_dup = req_alice_s1_dup.model_copy(update={"id": "SWP-SEAT1-DUP"})

    pending_queue = [req_s1, req_s2, req_s1_dup]

    async def _list_queue(*_a: Any, **_kw: Any) -> list[SwapRequestResponse]:
        return list(pending_queue)

    approved_ids: list[str] = []

    async def _fake_approve(req_id: str, payload: Any, **_kw: Any) -> Any:
        approved_ids.append(req_id)
        for idx, item in enumerate(pending_queue):
            if item.id == req_id:
                pending_queue[idx] = item.model_copy(update={"status": payload.status})
                return MagicMock(
                    id=req_id,
                    status=payload.status,
                    scheduleUpdated=True,
                    request=pending_queue[idx],
                )
        raise AssertionError(f"Unknown req_id {req_id}")

    monkeypatch.setattr(portal_mod, "_execute_list_swaps", _list_queue)
    monkeypatch.setattr(portal_mod, "_execute_swap_status_update", _fake_approve)
    monkeypatch.setattr(
        portal_mod, "_sync_session_schedule_from_db", lambda **_kw: blocks
    )
    monkeypatch.setattr(st, "rerun", lambda: None)

    # Verify queue table & Seat 1 approve button enabled while Seat 1 dup is disabled
    rec_1 = _install_fake_widgets(
        monkeypatch,
        selectbox_overrides={"swap_manager_target_id": "SWP-SEAT1"},
        button_clicks={"btn_approve_swap_req_SWP-SEAT1": True},
    )
    portal_mod._render_shift_swap_portal_tab(
        result=sched_2c, is_manager=True, published_blocks=blocks
    )
    qdf = rec_1["dataframes"][0].data
    assert "Duplicate" not in str(
        qdf[qdf["ID"] == "SWP-SEAT1"].iloc[0]["Live Eligibility / Staleness"]
    )
    assert "Duplicate" not in str(
        qdf[qdf["ID"] == "SWP-SEAT2"].iloc[0]["Live Eligibility / Staleness"]
    )
    assert "Duplicate" in str(
        qdf[qdf["ID"] == "SWP-SEAT1-DUP"].iloc[0]["Live Eligibility / Staleness"]
    )
    btn_s1 = next(
        b for b in rec_1["buttons"] if b["key"] == "btn_approve_swap_req_SWP-SEAT1"
    )
    assert btn_s1["disabled"] is False
    assert approved_ids == ["SWP-SEAT1"]

    # Update live grid for Seat 1 only; Seat 2 remains OPEN and independently approvable
    sched_2c.grid_lookup[(7, "201", "Morning")] = "Alice"
    rec_2 = _install_fake_widgets(
        monkeypatch,
        selectbox_overrides={"swap_manager_target_id": "SWP-SEAT2"},
        button_clicks={"btn_approve_swap_req_SWP-SEAT2": True},
    )
    portal_mod._render_shift_swap_portal_tab(
        result=sched_2c, is_manager=True, published_blocks=blocks
    )
    btn_s2 = next(
        b for b in rec_2["buttons"] if b["key"] == "btn_approve_swap_req_SWP-SEAT2"
    )
    assert btn_s2["disabled"] is False
    assert approved_ids == ["SWP-SEAT1", "SWP-SEAT2"]

    # Identical-seat duplicate remains blocked from approval
    rec_dup = _install_fake_widgets(
        monkeypatch,
        selectbox_overrides={"swap_manager_target_id": "SWP-SEAT1-DUP"},
    )
    portal_mod._render_shift_swap_portal_tab(
        result=sched_2c, is_manager=True, published_blocks=blocks
    )
    btn_dup = next(
        b
        for b in rec_dup["buttons"]
        if b["key"] == "btn_approve_swap_req_SWP-SEAT1-DUP"
    )
    assert btn_dup["disabled"] is True


def test_r8_gap_e_queue_eligibility_blocks_incompatible_pickups_but_allows_voluntary_day_off_and_shift_window(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    R-8 Gap E + Verifier Findings 1 & 3 (real SQLite backing, zero `_execute_list_swaps` mock):
    `_evaluate_queue_request_eligibility` and Manager Swap Portal queue MUST set `can_approve=False`
    (disabling Approve while keeping Decline enabled) for Pending pickups failing:
    - 2-crew qualification (including post-submission revocation on Stacked blocks via live `id=5` map),
    - >6 consecutive working days (within-cycle, `driver2DayIdx=None`, AND cross-cycle via `archive_snapshots_map`),
    - approved PTO/blackout (even when queue filter is set to `"Pending"`, hiding Approved rows from display),
    - CALLED OUT cell, grounded van, stale Seat-2, or same-day conflict;
    while keeping voluntary Saturday-off + opposite shift-window pickups AND pickups separated from
    an unrelated >6-day streak elsewhere in the cycle approvable (`can_approve=True`).
    """
    import asyncio
    from contextlib import asynccontextmanager

    from src import swap_routes as swap_mod
    from src.database import SwapRequestORM
    from src.serialization import _serialize_schedule_result

    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "mgr@example.com"
    cd = CycleDateConfig(week1_start=date(2026, 12, 6), cycle_length_days=14)
    cd_arch = CycleDateConfig(week1_start=date(2026, 11, 22), cycle_length_days=14)
    cd_stk = CycleDateConfig(week1_start=date(2026, 12, 20), cycle_length_days=14)
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1),
        VehicleSpec(vehicle_id="201", status="Active", shifts_per_day=2, crew_size=2),
        VehicleSpec(
            vehicle_id="301",
            status="Grounded",
            shifts_per_day=2,
            crew_size=1,
            grounded_from_day_idx=5,
        ),
    ]
    drivers = [
        DriverProfile(
            name="Alice",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=6,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            available_weekdays=[0, 1, 2, 3, 4, 5],  # Saturday (wkday=6) normally OFF
            unavailable_days=[4],  # Specific-date blackout on Thu Dec 10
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
    ]
    # Primary:
    # - Bob works days 0..5 (6 consecutive days) -> day 6 pickup makes 7d streak;
    #   day 12 is isolated after rest days 7..11.
    # - Cara worked archived Nov 22 trailing days 9..13 (Dec 1..5 = 5 days) + Primary day 0 (Dec 6) ->
    #   day 1 (Dec 7) pickup makes 7d cross-cycle streak!
    sched = ScheduleResult(
        status="OPTIMAL",
        objective_value=1.0,
        solve_time_seconds=0.1,
        assignments=[],
        grid_lookup={
            (0, "101", "Morning"): "Bob",
            (1, "101", "Morning"): "Bob",
            (2, "101", "Morning"): "Bob",
            (3, "101", "Morning"): "Bob",
            (4, "101", "Morning"): "Bob",
            (5, "101", "Morning"): "Bob",
            (0, "101", "Afternoon"): "Cara",
            (1, "101", "Afternoon"): "OPEN (Unfilled)",
            (4, "101", "Afternoon"): "OPEN (Unfilled)",
            (5, "101", "Afternoon"): "OPEN (Unfilled)",
            (5, "301", "Morning"): "OPEN (Unfilled)",
            (6, "101", "Afternoon"): "OPEN (Unfilled)",
            (6, "201", "Morning"): "OPEN (Unfilled)",
            (6, "201", "Morning (Seat 2)"): "OPEN (Unfilled)",
            (7, "101", "Morning"): "CALLED OUT: Bob",
            (8, "101", "Morning"): "OPEN (Unfilled)",
            (12, "101", "Morning"): "OPEN (Unfilled)",
        },
        driver_lookup={
            **{("Bob", d): ("Morning", "101") for d in range(6)},
            ("Cara", 0): ("Afternoon", "101"),
        },
        fleet=fleet,
        driver_profiles=drivers,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        config=SolverConfig(),
    )
    # Archived cycle (Nov 22 - Dec 5): Cara worked trailing days 9..13 (5 days)
    arch_res = ScheduleResult(
        status="OPTIMAL",
        objective_value=1.0,
        solve_time_seconds=0.1,
        assignments=[],
        grid_lookup={(d, "101", "Morning"): "Cara" for d in range(9, 14)},
        driver_lookup={("Cara", d): ("Morning", "101") for d in range(9, 14)},
        fleet=fleet[:1],
        driver_profiles=drivers,
        system_params=SystemConstraintParams(),
        cycle_dates=cd_arch,
        config=SolverConfig(),
    )
    # Stacked cycle (Dec 20): serialized driver_profiles STILL has Bob.two_person_qualified=True,
    # while live st.session_state["driver_two_person_qualified"] revokes Bob -> False!
    stk_res = ScheduleResult(
        status="OPTIMAL",
        objective_value=1.0,
        solve_time_seconds=0.1,
        assignments=[],
        grid_lookup={
            (2, "201", "Morning"): "OPEN (Unfilled)",
            (2, "201", "Morning (Seat 2)"): "OPEN (Unfilled)",
        },
        driver_lookup={},
        fleet=fleet,
        driver_profiles=drivers,
        system_params=SystemConstraintParams(),
        cycle_dates=cd_stk,
        config=SolverConfig(),
    )

    st.session_state["schedule_result"] = sched
    st.session_state["drivers"] = drivers
    st.session_state["archive_snapshots_map"] = {
        "cycle-2026-11-22": _serialize_schedule_result(arch_res, block_label="Nov 22")
    }
    st.session_state["driver_two_person_qualified"] = {
        "Alice": False,
        "Bob": False,  # Revoked post-submission!
        "Cara": False,
    }
    blocks = [
        (cd.week1_start.isoformat(), "Block 1", sched, True),
        (cd_stk.week1_start.isoformat(), "Block 2", stk_res, False),
    ]
    hub_today = date(2026, 12, 6)

    def _mk_pickup(
        req_id: str,
        driver: str,
        day_idx: int | None,
        veh: str,
        shift: str = "Morning",
        *,
        week_of: str = "2026-12-06",
        day_text: str | None = None,
    ) -> SwapRequestResponse:
        return SwapRequestResponse(
            id=req_id,
            weekOf=week_of,
            driver1=driver,
            driver2="OPEN SHIFTS",
            driver1DayIdx=None,
            driver1Day="Pick Up Only",
            driver1Shift="Extra Shift Pickup",
            driver1Vehicle="",
            driver2DayIdx=day_idx,
            driver2Day=day_text if day_text is not None else f"Day {day_idx}",
            driver2Shift=shift,
            driver2Vehicle=veh,
            openShiftRequestMode="pickup",
            requestKind="pickup",
            notes="",
            status="Pending",
            submittedAt="2026-12-06",
        )

    approved_pto_day5 = SwapRequestResponse(
        id="SWP-PTO-ALICE-D5",
        weekOf="2026-12-06",
        driver1="Alice",
        driver2="TIME OFF / PTO",
        driver1DayIdx=5,
        driver1Day="Fri 11th (W1)",
        driver1Shift="Time Off",
        driver1Vehicle="",
        driver2DayIdx=5,
        driver2Day="PTO",
        driver2Shift="PTO",
        driver2Vehicle="",
        openShiftRequestMode="swap",
        requestKind="time_off",
        ptoDayIndices=[5],
        vacatedSlots=[],
        notes="",
        status="Approved",
        submittedAt="2026-12-06",
    )

    req_unqual = _mk_pickup("SWP-Q-UNQUAL", "Alice", 6, "201", "Morning")
    req_stk_revoked = _mk_pickup(
        "SWP-Q-STK-REVOKED", "Bob", 2, "201", "Morning", week_of="2026-12-20"
    )
    req_7day = _mk_pickup("SWP-Q-7DAY", "Bob", 6, "101", "Afternoon")
    req_7day_no_idx = _mk_pickup(
        "SWP-Q-7DAY-TXT",
        "Bob",
        None,
        "101",
        "Afternoon",
        day_text="Sat 12th (W1, 2026-12-12)",
    )
    req_arch_7day = _mk_pickup("SWP-Q-ARCH-7DAY", "Cara", 1, "101", "Afternoon")
    req_pto_unavail = _mk_pickup("SWP-Q-PTO-UNAVAIL", "Alice", 4, "101", "Afternoon")
    req_pto_req = _mk_pickup("SWP-Q-PTO-REQ", "Alice", 5, "101", "Afternoon")
    req_callout = _mk_pickup("SWP-Q-CO", "Alice", 7, "101", "Morning")
    req_grounded = _mk_pickup("SWP-Q-GRD", "Alice", 5, "301", "Morning")
    req_stale_s2 = _mk_pickup("SWP-Q-S2", "Bob", 8, "101", "Morning (Seat 2)")
    # Voluntary Saturday off + opposite shift window (Morning driver -> Afternoon open shift): ALLOWED!
    req_voluntary_sat = _mk_pickup("SWP-Q-VOL-SAT", "Alice", 6, "101", "Afternoon")

    all_reqs = [
        approved_pto_day5,
        req_unqual,
        req_stk_revoked,
        req_7day,
        req_7day_no_idx,
        req_arch_7day,
        req_pto_unavail,
        req_pto_req,
        req_callout,
        req_grounded,
        req_stale_s2,
        req_voluntary_sat,
    ]

    # 1. Direct `_evaluate_queue_request_eligibility` checks (including archive 7d, revoked stacked 2-crew,
    #    driver2DayIdx=None text pickup, and unrelated >6d streak non-false-blocking!)
    for bad_q in (req_unqual, req_stk_revoked):
        is_live, can_app, summary = portal_mod._evaluate_queue_request_eligibility(
            bad_q, all_reqs, blocks, hub_today=hub_today
        )
        assert is_live is True
        assert can_app is False
        assert "2-Person" in summary or "Qualified" in summary

    for bad_streak in (req_7day, req_7day_no_idx, req_arch_7day):
        is_live, can_app, summary = portal_mod._evaluate_queue_request_eligibility(
            bad_streak, all_reqs, blocks, hub_today=hub_today
        )
        assert is_live is True
        assert can_app is False
        assert "Consecutive" in summary or "7d" in summary

    for pto_r in (req_pto_unavail, req_pto_req):
        is_live, can_app, summary = portal_mod._evaluate_queue_request_eligibility(
            pto_r, all_reqs, blocks, hub_today=hub_today
        )
        assert is_live is True
        assert can_app is False
        assert "PTO" in summary or "Blackout" in summary

    for bad_slot_r in (req_callout, req_grounded, req_stale_s2):
        is_live, can_app, _summary = portal_mod._evaluate_queue_request_eligibility(
            bad_slot_r, all_reqs, blocks, hub_today=hub_today
        )
        assert is_live is True
        assert can_app is False

    # Unrelated pre-existing 7d streak elsewhere in cycle (days 0..6) MUST NOT false-block day 12 pickup!
    sched_unrel = ScheduleResult(
        status="OPTIMAL",
        objective_value=1.0,
        solve_time_seconds=0.1,
        assignments=[],
        grid_lookup={
            **{(d, "101", "Morning"): "Bob" for d in range(7)},
            (12, "101", "Morning"): "OPEN (Unfilled)",
        },
        driver_lookup={("Bob", d): ("Morning", "101") for d in range(7)},
        fleet=fleet,
        driver_profiles=drivers,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        config=SolverConfig(),
    )
    req_unrel_ok = _mk_pickup("SWP-Q-UNREL-OK", "Bob", 12, "101", "Morning")
    is_live, can_app, summary = portal_mod._evaluate_queue_request_eligibility(
        req_unrel_ok,
        [req_unrel_ok],
        [(cd.week1_start.isoformat(), "Block 1", sched_unrel, True)],
        hub_today=hub_today,
    )
    assert is_live is True
    assert can_app is True
    assert "Eligible" in summary

    # Positive control: Voluntary Saturday off + Afternoon shift window stays approvable!
    is_live, can_app, summary = portal_mod._evaluate_queue_request_eligibility(
        req_voluntary_sat, all_reqs, blocks, hub_today=hub_today
    )
    assert is_live is True
    assert can_app is True
    assert "Eligible" in summary

    # 2. Full Manager UI render backed by REAL SQLite (ZERO `_execute_list_swaps` mock!)
    #    with `swap_queue_status_filter="Pending"` proving Approved PTO rows are NOT blinded by UI filter!
    db_file = tmp_path / "swap_portal_gap_e.db"
    engine, maker = _seed_portal_sqlite_db(db_file, sched)

    async def _seed_queue_rows() -> None:
        async with maker() as s:
            for item in all_reqs:
                s.add(
                    SwapRequestORM(
                        id=item.id,
                        week_of=item.weekOf,
                        driver1=item.driver1,
                        driver2=item.driver2,
                        driver1Day=item.driver1Day,
                        driver1DayIdx=item.driver1DayIdx,
                        driver1Shift=item.driver1Shift,
                        driver1Vehicle=item.driver1Vehicle,
                        driver2Day=item.driver2Day,
                        driver2DayIdx=item.driver2DayIdx,
                        driver2Shift=item.driver2Shift,
                        driver2Vehicle=item.driver2Vehicle,
                        openShiftRequestMode=item.openShiftRequestMode,
                        request_kind=item.requestKind,
                        pto_day_indices=item.ptoDayIndices,
                        vacated_slots=item.vacatedSlots,
                        notes=item.notes,
                        status=item.status,
                        submitted_at=item.submittedAt,
                    )
                )
            await s.commit()

    asyncio.run(_seed_queue_rows())

    async def _noop_init() -> None:
        return None

    @asynccontextmanager
    async def _fake_session() -> Any:
        async with maker() as s:
            yield s

    monkeypatch.setattr(swap_mod, "init_db", _noop_init)
    monkeypatch.setattr(swap_mod, "get_db_session", _fake_session)
    monkeypatch.setattr(portal_mod, "run_async", lambda coro: asyncio.run(coro))
    monkeypatch.setattr(portal_mod, "get_hub_today", lambda: hub_today)
    monkeypatch.setattr(
        portal_mod,
        "_get_smtp_configuration",
        lambda: {
            "host": "smtp.gmail.com",
            "port": 587,
            "user": "",
            "password": "",
            "from_email": "",
        },
    )

    try:
        # Filter queue to "Pending" ONLY: SWP-PTO-ALICE-D5 (Approved) is hidden from table,
        # yet SWP-Q-PTO-REQ MUST still have Approve disabled!
        for target_id in ("SWP-Q-PTO-REQ", "SWP-Q-ARCH-7DAY", "SWP-Q-STK-REVOKED"):
            rec_blk = _install_fake_widgets(
                monkeypatch,
                selectbox_overrides={
                    "swap_queue_status_filter": "Pending",
                    "swap_manager_target_id": target_id,
                },
            )
            portal_mod._render_shift_swap_portal_tab(
                result=sched, is_manager=True, published_blocks=blocks
            )
            qdf = rec_blk["dataframes"][0].data
            assert "SWP-PTO-ALICE-D5" not in set(qdf["ID"])
            btn_app = next(
                b
                for b in rec_blk["buttons"]
                if b["key"] == f"btn_approve_swap_req_{target_id}"
            )
            btn_dec = next(
                b
                for b in rec_blk["buttons"]
                if b["key"] == f"btn_decline_swap_req_{target_id}"
            )
            assert btn_app["disabled"] is True
            assert btn_dec["disabled"] is False

        # Voluntary Saturday off + Afternoon shift window stays ENABLED under "Pending" filter!
        rec_vol = _install_fake_widgets(
            monkeypatch,
            selectbox_overrides={
                "swap_queue_status_filter": "Pending",
                "swap_manager_target_id": "SWP-Q-VOL-SAT",
            },
        )
        portal_mod._render_shift_swap_portal_tab(
            result=sched, is_manager=True, published_blocks=blocks
        )
        btn_app_vol = next(
            b
            for b in rec_vol["buttons"]
            if b["key"] == "btn_approve_swap_req_SWP-Q-VOL-SAT"
        )
        assert btn_app_vol["disabled"] is False
        assert any("Shift Window" in w for w in rec_vol["warnings"])
        assert any("Availability" in w for w in rec_vol["warnings"])
    finally:
        asyncio.run(engine.dispose())


def test_medium2_collect_adjacent_archive_blocks_skips_corrupt_snapshot_with_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Medium #2: Corrupt adjacent archive snapshots in `ARCHIVE_SNAPSHOTS_META_ID`
    must log a warning and be skipped cleanly instead of crashing Swap Portal queue
    rendering, while valid adjacent snapshots are still returned.
    """
    from src.serialization import _serialize_schedule_result

    target_res = _make_schedule()
    target_res.cycle_dates = CycleDateConfig(
        week1_start=date(2026, 10, 25), cycle_length_days=14
    )
    valid_prev_res = _make_schedule()
    valid_prev_res.cycle_dates = CycleDateConfig(
        week1_start=date(2026, 10, 11), cycle_length_days=14
    )
    valid_snap = _serialize_schedule_result(valid_prev_res)
    corrupt_snap = {
        "cycle_dates": {"week1_start": "2026-11-08", "cycle_length_days": 14},
        "system_params": {"max_shifts_per_driver_day": "corrupt_non_int"},
    }
    archive_map = {
        "2026-10-11": valid_snap,
        "2026-11-08": corrupt_snap,
    }

    with caplog.at_level("WARNING", logger=portal_mod.__name__):
        out = portal_mod._collect_adjacent_archive_blocks_for_streak(
            target_res=target_res,
            blocks_list=[("2026-10-25", "Live", target_res, True)],
            archive_snapshots_map=archive_map,
        )

    returned_ids = [blk_id for blk_id, _lbl, _res, _is_cur in out]
    assert "2026-10-11" in returned_ids
    assert "2026-11-08" not in returned_ids
    assert any("2026-11-08" in rec.getMessage() for rec in caplog.records)
