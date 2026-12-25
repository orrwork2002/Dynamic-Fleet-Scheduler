"""Tests for Driver tap-to-pickup and Manager live-edit review dialogs (`src/ui/board_dialogs.py`)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any, Self
from unittest.mock import MagicMock

import pytest
import streamlit as st
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.auth import (
    SESSION_DRIVER_NAME_KEY,
    SESSION_DRIVER_PIN_VERSION_KEY,
    SESSION_MANAGER_EMAIL_KEY,
    SESSION_PASSCODE_VERIFIED_KEY,
    SESSION_PASSCODE_VERSION_KEY,
    AuthContext,
    AuthorizationError,
)
from src.board_actions import (
    BoardConflictError,
    BoardEditAction,
    BoardSlotRef,
    get_live_schedule_version_token,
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
from src.models import (
    OPEN_SHIFT_LABEL,
    CycleDateConfig,
    DriverProfile,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
)
from src.ui.board_dialogs import (
    BOARD_FLASH_NOTICE_KEY,
    PENDING_LIVE_EDIT_KEY,
    PENDING_PICKUP_EVENT_KEY,
    _notify_affected_drivers_of_live_edits,
    _render_live_edit_review_body,
    _render_open_shift_pickup_body,
    _resolve_active_roster_names,
    board_flash_notice_key,
    live_edit_review_dialog,
    open_shift_pickup_dialog,
)
from src.ui.swap_portal_tab import SWAP_SUBMIT_RATE_LIMIT_KEY


class _AttrDict(dict[str, Any]):
    def __getattr__(self, key: str) -> Any:
        try:
            return self[key]
        except KeyError as exc:
            raise AttributeError(key) from exc

    def __setattr__(self, key: str, value: Any) -> None:
        self[key] = value


@pytest.fixture
def isolated_session_state(monkeypatch: pytest.MonkeyPatch) -> _AttrDict:
    fake_state = _AttrDict()
    monkeypatch.setattr(st, "session_state", fake_state)
    return fake_state


def _make_driver(
    name: str,
    *,
    shift_type: str = "Morning",
    status: str = "Active",
    unavailable_days: list[int] | None = None,
    two_person_qualified: bool = True,
) -> DriverProfile:
    return DriverProfile(
        name=name,
        shift_type=shift_type,
        status=status,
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


def _make_schedule() -> ScheduleResult:
    cd = CycleDateConfig(week1_start=date(2026, 7, 5), cycle_length_days=14)
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1),
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=2),
    ]
    drivers = [
        _make_driver("Alice", shift_type="Morning", two_person_qualified=True),
        _make_driver("Bob", shift_type="Afternoon", two_person_qualified=False),
        _make_driver("FormerDan", shift_type="Morning", status="Inactive"),
    ]
    grid_lookup: dict[tuple[int, str, str], str] = {
        (0, "101", "Morning"): "Alice",
        (0, "101", "Afternoon"): OPEN_SHIFT_LABEL,
        (0, "102", "Morning"): OPEN_SHIFT_LABEL,
        (0, "102", "Morning (Seat 2)"): OPEN_SHIFT_LABEL,
        (0, "102", "Afternoon"): "Bob",
        (0, "102", "Afternoon (Seat 2)"): OPEN_SHIFT_LABEL,
        (1, "101", "Morning"): OPEN_SHIFT_LABEL,
        (1, "101", "Afternoon"): "Bob",
    }
    driver_lookup: dict[tuple[str, int], tuple[str, str]] = {
        ("Alice", 0): ("Morning", "101"),
        ("Bob", 0): ("Afternoon", "102"),
        ("Bob", 1): ("Afternoon", "101"),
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


class _DummyCtx:
    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def _patch_basic_streamlit_ui(
    monkeypatch: pytest.MonkeyPatch,
    *,
    button_clicks: dict[str, bool] | None = None,
    selectbox_value: str | None = None,
    checkbox_value: bool = False,
    text_input_value: str = "",
    text_input_values: dict[str, str] | None = None,
) -> dict[str, list[str]]:
    captured: dict[str, list[str]] = {
        "error": [],
        "warning": [],
        "info": [],
        "success": [],
        "rerun": [],
    }
    clicks = button_clicks or {}
    ti_map = text_input_values or {}

    monkeypatch.setattr(st, "markdown", lambda *a, **kw: None)
    monkeypatch.setattr(st, "caption", lambda *a, **kw: None)
    monkeypatch.setattr(st, "divider", lambda *a, **kw: None)
    monkeypatch.setattr(st, "dataframe", lambda *a, **kw: None)
    monkeypatch.setattr(st, "expander", lambda *a, **kw: _DummyCtx())
    monkeypatch.setattr(
        st, "error", lambda msg, *a, **kw: captured["error"].append(str(msg))
    )
    monkeypatch.setattr(
        st, "warning", lambda msg, *a, **kw: captured["warning"].append(str(msg))
    )
    monkeypatch.setattr(
        st, "info", lambda msg, *a, **kw: captured["info"].append(str(msg))
    )
    monkeypatch.setattr(
        st, "success", lambda msg, *a, **kw: captured["success"].append(str(msg))
    )
    monkeypatch.setattr(st, "rerun", lambda: captured["rerun"].append("rerun"))
    monkeypatch.setattr(
        st,
        "columns",
        lambda spec, **kw: [
            _DummyCtx() for _ in range(spec if isinstance(spec, int) else len(spec))
        ],
    )
    monkeypatch.setattr(
        st,
        "text_input",
        lambda *a, **kw: (
            ti_map.get(str(kw.get("key", "")), "")
            if text_input_values is not None
            else text_input_value
        ),
    )
    monkeypatch.setattr(st, "checkbox", lambda *a, **kw: checkbox_value)
    monkeypatch.setattr(
        st,
        "selectbox",
        lambda label, options, **kw: (
            selectbox_value
            if selectbox_value is not None and selectbox_value in options
            else options[0]
        ),
    )

    def _fake_button(label: str, **kw: Any) -> bool:
        if kw.get("disabled"):
            return False
        key = str(kw.get("key", ""))
        if key and key in clicks:
            return bool(clicks[key])
        return bool(clicks.get(label, False))

    monkeypatch.setattr(st, "button", _fake_button)
    return captured


def test_dialog_wrappers_are_callable() -> None:
    assert callable(open_shift_pickup_dialog)
    assert callable(live_edit_review_dialog)


def test_resolve_active_roster_names_excludes_inactive_drivers() -> None:
    res = _make_schedule()
    names = _resolve_active_roster_names(res)
    assert names == ["Alice", "Bob"]
    assert "FormerDan" not in names


def test_pickup_dialog_blocks_unauthenticated_session(
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    res = _make_schedule()
    captured = _patch_basic_streamlit_ui(monkeypatch)
    pin_gate_mock = MagicMock()
    monkeypatch.setattr("src.ui.board_dialogs._render_driver_pin_gate", pin_gate_mock)

    _render_open_shift_pickup_body(
        res,
        BoardSlotRef(day_idx=1, vehicle_id="101", shift_key="Morning"),
        key_prefix="test_unauth",
    )

    assert captured["error"]
    assert "passcode" in captured["error"][0].lower()
    pin_gate_mock.assert_not_called()


def test_pickup_dialog_prompts_driver_selector_and_pin_gate_when_unverified(
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    res = _make_schedule()
    isolated_session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    isolated_session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    isolated_session_state[PENDING_PICKUP_EVENT_KEY] = {
        "slot": BoardSlotRef(day_idx=1, vehicle_id="101", shift_key="Morning"),
        "awaiting_pin": True,
    }

    captured = _patch_basic_streamlit_ui(monkeypatch, selectbox_value="Alice")
    pin_gate_mock = MagicMock()
    monkeypatch.setattr("src.ui.board_dialogs._render_driver_pin_gate", pin_gate_mock)

    _render_open_shift_pickup_body(
        res,
        BoardSlotRef(day_idx=1, vehicle_id="101", shift_key="Morning"),
        key_prefix="test_unverified",
        today=date(2026, 7, 5),
    )

    pin_gate_mock.assert_called_once()
    args, kwargs = pin_gate_mock.call_args
    assert args[0] == "Alice"
    assert kwargs["db_degraded"] is False
    assert not captured["error"]
    # Pending pickup state is retained while inside the unverified PIN gate
    assert PENDING_PICKUP_EVENT_KEY in isolated_session_state


def test_pickup_dialog_blocks_on_rate_limit(
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    res = _make_schedule()
    isolated_session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    isolated_session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    isolated_session_state[SESSION_DRIVER_NAME_KEY] = "Alice"
    isolated_session_state[SESSION_DRIVER_PIN_VERSION_KEY] = 1
    isolated_session_state[SWAP_SUBMIT_RATE_LIMIT_KEY] = []

    captured = _patch_basic_streamlit_ui(
        monkeypatch,
        button_clicks={"test_rl_pickup_submit_btn": True},
    )
    monkeypatch.setattr(
        "src.ui.board_dialogs._check_swap_submission_rate_limit",
        lambda **kw: (False, "Submission rate limit reached (5 requests per 60s)."),
    )
    submit_spy = MagicMock()
    monkeypatch.setattr("src.ui.board_dialogs.submit_open_shift_pickup_db", submit_spy)

    _render_open_shift_pickup_body(
        res,
        BoardSlotRef(day_idx=1, vehicle_id="101", shift_key="Morning"),
        key_prefix="test_rl",
        today=date(2026, 7, 5),
    )

    assert any("rate limit" in msg.lower() for msg in captured["error"])
    submit_spy.assert_not_called()


def test_pickup_dialog_blocks_when_db_degraded(
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    res = _make_schedule()
    isolated_session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    isolated_session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    isolated_session_state[SESSION_DRIVER_NAME_KEY] = "Alice"
    isolated_session_state[SESSION_DRIVER_PIN_VERSION_KEY] = 1
    isolated_session_state["db_read_error"] = True

    captured = _patch_basic_streamlit_ui(monkeypatch)
    _render_open_shift_pickup_body(
        res,
        BoardSlotRef(day_idx=1, vehicle_id="101", shift_key="Morning"),
        key_prefix="test_db_err",
    )

    assert any(
        "read-only" in msg.lower() or "degraded" in msg.lower()
        for msg in captured["error"]
    )


def test_pickup_dialog_rejects_past_date_before_driver_pin_gate(
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 3: Past-date open shift displays past-date error immediately BEFORE Driver PIN gate."""
    res = _make_schedule()
    isolated_session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    isolated_session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    isolated_session_state[PENDING_PICKUP_EVENT_KEY] = {
        "slot": BoardSlotRef(day_idx=1, vehicle_id="101", shift_key="Morning"),
        "awaiting_pin": True,
    }

    captured = _patch_basic_streamlit_ui(monkeypatch, selectbox_value="Alice")
    pin_gate_mock = MagicMock()
    monkeypatch.setattr("src.ui.board_dialogs._render_driver_pin_gate", pin_gate_mock)

    # Day 1 is 2026-07-06; today=2026-07-07 makes it a past-date shift
    _render_open_shift_pickup_body(
        res,
        BoardSlotRef(day_idx=1, vehicle_id="101", shift_key="Morning"),
        key_prefix="test_past_date",
        today=date(2026, 7, 7),
    )

    assert any("past" in msg.lower() for msg in captured["error"])
    pin_gate_mock.assert_not_called()
    assert PENDING_PICKUP_EVENT_KEY not in isolated_session_state


def test_live_edit_review_denies_driver_and_unauthenticated(
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    res = _make_schedule()
    edits = (
        BoardEditAction(
            kind="move",
            source=BoardSlotRef(day_idx=0, vehicle_id="101", shift_key="Morning"),
            target=BoardSlotRef(day_idx=1, vehicle_id="101", shift_key="Morning"),
        ),
    )

    # Unauthenticated
    captured_unauth = _patch_basic_streamlit_ui(monkeypatch)
    _render_live_edit_review_body(
        res,
        edits,
        block_id=res.cycle_dates.week1_start.isoformat(),
        expected_version_token="tok-1",
        key_prefix="test_mgr_unauth",
    )
    assert captured_unauth["error"]

    # Driver (passcode + PIN, not manager)
    isolated_session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    isolated_session_state[SESSION_DRIVER_NAME_KEY] = "Alice"
    isolated_session_state[SESSION_DRIVER_PIN_VERSION_KEY] = 1
    captured_drv = _patch_basic_streamlit_ui(monkeypatch)
    _render_live_edit_review_body(
        res,
        edits,
        block_id=res.cycle_dates.week1_start.isoformat(),
        expected_version_token="tok-1",
        key_prefix="test_mgr_drv",
    )
    assert any("manager" in msg.lower() for msg in captured_drv["error"])


def test_live_edit_review_surfaces_conflict_and_allows_reload(
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 16 (High #1 / High #4): Live-edit conflict persists across reruns so clicking Reload on pass 2 syncs DB."""
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "1234")
    res = _make_schedule()
    isolated_session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    isolated_session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    isolated_session_state[SESSION_MANAGER_EMAIL_KEY] = "manager@example.com"
    isolated_session_state[PENDING_LIVE_EDIT_KEY] = {
        "block_id": res.cycle_dates.week1_start.isoformat()
    }

    edits = (
        BoardEditAction(
            kind="move",
            source=BoardSlotRef(day_idx=0, vehicle_id="101", shift_key="Morning"),
            target=BoardSlotRef(day_idx=1, vehicle_id="101", shift_key="Morning"),
        ),
    )

    async def _raise_conflict(*args: Any, **kwargs: Any) -> Any:
        raise BoardConflictError("Live schedule changed in another session.")

    sync_spy = MagicMock()
    monkeypatch.setattr(
        "src.ui.board_dialogs.commit_live_board_edits_db", _raise_conflict
    )
    monkeypatch.setattr("src.ui.board_dialogs._sync_session_schedule_from_db", sync_spy)

    # Pass 1: Manager clicks Confirm -> BoardConflictError persisted, reload button rendered (not clicked yet)
    captured_p1 = _patch_basic_streamlit_ui(
        monkeypatch,
        button_clicks={"test_conflict_live_confirm_btn": True},
    )
    _render_live_edit_review_body(
        res,
        edits,
        block_id=res.cycle_dates.week1_start.isoformat(),
        expected_version_token="stale-token",
        key_prefix="test_conflict",
    )
    assert any("conflict" in msg.lower() for msg in captured_p1["error"])
    sync_spy.assert_not_called()
    assert captured_p1["rerun"] == []

    # Pass 2: Manager clicks Reload Latest Schedule (Confirm is False on this rerun)
    captured_p2 = _patch_basic_streamlit_ui(
        monkeypatch,
        button_clicks={"test_conflict_live_reload_btn": True},
    )
    _render_live_edit_review_body(
        res,
        edits,
        block_id=res.cycle_dates.week1_start.isoformat(),
        expected_version_token="stale-token",
        key_prefix="test_conflict",
    )
    sync_spy.assert_called_once()
    assert PENDING_LIVE_EDIT_KEY not in isolated_session_state
    assert captured_p2["rerun"] == ["rerun"]

    # Pass 3: Subsequent open has cleared conflict banner
    captured_p3 = _patch_basic_streamlit_ui(monkeypatch)
    _render_live_edit_review_body(
        res,
        edits,
        block_id=res.cycle_dates.week1_start.isoformat(),
        expected_version_token="fresh-token",
        key_prefix="test_conflict",
    )
    assert not captured_p3["error"]


@pytest.mark.parametrize(
    "exc_cls",
    [
        BoardConflictError,
        pytest.param("SwapConflictError", id="swap_conflict"),
    ],
)
def test_pickup_dialog_surfaces_conflict_and_reloads_on_second_rerun(
    exc_cls: Any,
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 16 (High #1 / High #4): Driver pickup conflict persists across reruns so clicking Reload on pass 2 syncs DB."""
    from src.swap_routes import SwapConflictError

    err_type = SwapConflictError if exc_cls == "SwapConflictError" else exc_cls
    res = _make_schedule()
    isolated_session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    isolated_session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    isolated_session_state[SESSION_DRIVER_NAME_KEY] = "Alice"
    isolated_session_state[SESSION_DRIVER_PIN_VERSION_KEY] = 1
    isolated_session_state[PENDING_PICKUP_EVENT_KEY] = {"slot": "1|101|Morning"}

    async def _raise_conflict(*args: Any, **kwargs: Any) -> Any:
        raise err_type("Shift is no longer open.")

    sync_spy = MagicMock()
    monkeypatch.setattr(
        "src.ui.board_dialogs.submit_open_shift_pickup_db", _raise_conflict
    )
    monkeypatch.setattr("src.ui.board_dialogs._sync_session_schedule_from_db", sync_spy)
    monkeypatch.setattr(
        "src.ui.board_dialogs._check_swap_submission_rate_limit",
        lambda **kw: (True, ""),
    )

    slot = BoardSlotRef(day_idx=1, vehicle_id="101", shift_key="Morning")

    # Pass 1: Driver clicks Submit -> conflict persisted, Reload button rendered (not clicked yet)
    captured_p1 = _patch_basic_streamlit_ui(
        monkeypatch,
        button_clicks={"test_pconflict_pickup_submit_btn": True},
    )
    _render_open_shift_pickup_body(
        res,
        slot,
        key_prefix="test_pconflict",
        today=date(2026, 7, 5),
    )
    assert any("no longer open" in msg.lower() for msg in captured_p1["error"])
    sync_spy.assert_not_called()
    assert captured_p1["rerun"] == []

    # Pass 2: Driver clicks Reload Latest Schedule (Submit is False on this rerun)
    captured_p2 = _patch_basic_streamlit_ui(
        monkeypatch,
        button_clicks={"test_pconflict_pickup_reload_conflict_btn": True},
    )
    _render_open_shift_pickup_body(
        res,
        slot,
        key_prefix="test_pconflict",
        today=date(2026, 7, 5),
    )
    sync_spy.assert_called_once()
    assert PENDING_PICKUP_EVENT_KEY not in isolated_session_state
    assert captured_p2["rerun"] == ["rerun"]

    # Pass 3: Conflict banner is cleared after reload
    captured_p3 = _patch_basic_streamlit_ui(monkeypatch)
    _render_open_shift_pickup_body(
        res,
        slot,
        key_prefix="test_pconflict",
        today=date(2026, 7, 5),
    )
    assert not captured_p3["error"]


def test_notify_affected_drivers_enforces_manager_rbac_and_sends_emails(
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    res = _make_schedule()
    driver_ctx = AuthContext.driver(
        passcode_version=1,
        driver_name="Alice",
        driver_pin_verified=True,
        driver_pin_version=1,
    )
    mgr_ctx = AuthContext.manager("manager@example.com", passcode_version=1)

    from src.board_actions import apply_board_edits

    applied = apply_board_edits(
        res,
        [
            BoardEditAction(
                kind="move",
                source=BoardSlotRef(day_idx=0, vehicle_id="101", shift_key="Morning"),
                target=BoardSlotRef(day_idx=1, vehicle_id="101", shift_key="Morning"),
            )
        ],
    )

    with pytest.raises(AuthorizationError):
        _notify_affected_drivers_of_live_edits(
            applied.updated_result,
            applied.diff_report,
            applied.affected_drivers,
            auth_context=driver_ctx,
        )

    sent_calls: list[dict[str, Any]] = []

    def _fake_send(
        recipients: list[str],
        subject: str,
        body: str,
        category: str = "Alert",
        **kw: Any,
    ) -> dict[str, Any]:
        sent_calls.append(
            {
                "recipients": recipients,
                "subject": subject,
                "body": body,
                "category": category,
            }
        )
        return {
            "sent": True,
            "mode": "smtp",
            "recipients": recipients,
            "error": None,
            "gmail_url": "https://mail.google.com/mail/?view=cm",
            "mailto_url": "mailto:alice@example.com",
            "log_entry": {
                "delivery_status": "sent",
                "error_summary": None,
                "recipients": recipients,
            },
        }

    monkeypatch.setattr("src.ui.board_dialogs._send_hub_email_notification", _fake_send)
    monkeypatch.setattr(
        "src.ui.board_dialogs._get_driver_email_map",
        lambda **kw: {"Alice": "alice@example.com", "Bob": "bob@example.com"},
    )

    outcome = _notify_affected_drivers_of_live_edits(
        applied.updated_result,
        applied.diff_report,
        applied.affected_drivers,
        auth_context=mgr_ctx,
    )
    assert outcome["sent"] is True
    assert outcome["mode"] == "smtp"
    assert outcome["log_entry"]["delivery_status"] == "sent"
    assert len(sent_calls) == 1
    assert sent_calls[0]["recipients"] == ["alice@example.com"]
    assert "Van 101" in sent_calls[0]["body"]


def test_live_edit_review_commits_real_db_and_sends_optional_email(
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "1234")
    res = _make_schedule()
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    session_factory = async_sessionmaker(
        engine, expire_on_commit=False, class_=AsyncSession
    )

    async def _seed() -> str | None:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with session_factory() as db_sess:
            now_utc = datetime.now(UTC)
            sys_orm = SystemConstraintParamsORM.from_domain(res.system_params, row_id=1)
            sys_orm.updated_at = now_utc
            db_sess.add(sys_orm)
            cd_orm = CycleDateConfigORM.from_domain(res.cycle_dates, row_id=1)
            cd_orm.updated_at = now_utc
            db_sess.add(cd_orm)
            cfg_orm = SolverConfigORM.from_domain(res.config, row_id=1)
            cfg_orm.updated_at = now_utc
            db_sess.add(cfg_orm)
            valid_vids = {v.vehicle_id for v in res.fleet}
            for idx, v in enumerate(res.fleet):
                db_sess.add(VehicleSpecORM.from_domain(v, display_order=idx))
            for idx, d in enumerate(res.driver_profiles):
                if d.status.strip().lower() != "active":
                    continue
                db_sess.add(
                    DriverProfileORM.from_domain(
                        d, roster_order=idx, valid_vehicle_ids=valid_vids
                    )
                )
            await db_sess.flush()
            for a_rec in res.assignments:
                db_sess.add(AssignmentRecordORM.from_domain(a_rec))
            db_sess.add(
                ActiveScheduleMetadataORM(
                    id=PRIMARY_ACTIVE_META_ID,
                    status=res.status,
                    objective_value=float(res.objective_value),
                    solve_time_seconds=float(res.solve_time_seconds),
                    grid_lookup_serialized={
                        f"{k[0]}|{k[1]}|{k[2]}": v for k, v in res.grid_lookup.items()
                    },
                    driver_lookup_serialized={
                        f"{k[0]}|{k[1]}": [v[0], v[1]]
                        for k, v in res.driver_lookup.items()
                    },
                    saved_at=now_utc,
                )
            )
            await db_sess.commit()
            return await get_live_schedule_version_token(
                auth_context=AuthContext.manager(
                    "manager@example.com", passcode_version=1
                ),
                session=db_sess,
            )

    loop = asyncio.new_event_loop()
    try:
        ver_token = loop.run_until_complete(_seed())

        # Wire real commit_live_board_edits_db against our in-memory SQLite session
        from src.board_actions import commit_live_board_edits_db as _real_commit

        async def _commit_in_mem(*args: Any, **kwargs: Any) -> Any:
            async with session_factory() as tx_sess:
                out = await _real_commit(*args, session=tx_sess, **kwargs)
                await tx_sess.commit()
                return out

        isolated_session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
        isolated_session_state[SESSION_PASSCODE_VERSION_KEY] = 1
        isolated_session_state[SESSION_MANAGER_EMAIL_KEY] = "manager@example.com"
        isolated_session_state[PENDING_LIVE_EDIT_KEY] = {
            "block_id": res.cycle_dates.week1_start.isoformat()
        }

        captured = _patch_basic_streamlit_ui(
            monkeypatch,
            button_clicks={"test_ok_live_confirm_btn": True},
            checkbox_value=True,
        )
        email_spy = MagicMock(
            return_value={
                "sent": True,
                "mode": "smtp",
                "recipients": ["alice@example.com"],
                "error": None,
                "gmail_url": "https://mail.google.com/mail/?view=cm",
                "mailto_url": "mailto:alice@example.com",
                "log_entry": {
                    "delivery_status": "sent",
                    "error_summary": None,
                    "recipients": ["alice@example.com"],
                },
                "notified_drivers": ["Alice"],
            }
        )
        sync_spy = MagicMock()
        monkeypatch.setattr(
            "src.ui.board_dialogs.commit_live_board_edits_db", _commit_in_mem
        )
        monkeypatch.setattr(
            "src.ui.board_dialogs._notify_affected_drivers_of_live_edits", email_spy
        )
        monkeypatch.setattr(
            "src.ui.board_dialogs._sync_session_schedule_from_db", sync_spy
        )
        monkeypatch.setattr("src.ui.board_dialogs.run_async", loop.run_until_complete)

        edits = (
            BoardEditAction(
                kind="move",
                source=BoardSlotRef(day_idx=0, vehicle_id="101", shift_key="Morning"),
                target=BoardSlotRef(day_idx=1, vehicle_id="101", shift_key="Morning"),
            ),
        )

        _render_live_edit_review_body(
            res,
            edits,
            block_id=res.cycle_dates.week1_start.isoformat(),
            expected_version_token=ver_token,
            key_prefix="test_ok",
        )

        assert not captured["error"]
        email_spy.assert_called_once()
        sync_spy.assert_called_once()
        assert PENDING_LIVE_EDIT_KEY not in isolated_session_state
        flash_key = board_flash_notice_key("test_ok")
        assert flash_key in isolated_session_state
        assert "`sent`" in isolated_session_state[flash_key]
        assert BOARD_FLASH_NOTICE_KEY not in isolated_session_state
        assert captured["rerun"] == ["rerun"]
    finally:
        loop.run_until_complete(engine.dispose())
        loop.close()


def test_pickup_dialog_verified_driver_submits_pending_request_and_notifies_managers(
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verified Driver tapping an OPEN shift submits a Pending SwapRequest and notifies managers."""
    import asyncio

    from src.auth import register_driver_pin, rotate_shared_app_passcode
    from src.board_actions import submit_open_shift_pickup_db as _real_submit

    res = _make_schedule()
    mgr_ctx = AuthContext.manager("manager@example.com", passcode_version=1)
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    session_factory = async_sessionmaker(
        engine, expire_on_commit=False, class_=AsyncSession
    )

    async def _seed() -> int:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with session_factory() as db_sess:
            passcode_rec = await rotate_shared_app_passcode(
                "9999", auth_context=mgr_ctx, session=db_sess
            )
            passcode_ver = passcode_rec.passcode_version
            now_utc = datetime.now(UTC)
            sys_orm = SystemConstraintParamsORM.from_domain(res.system_params, row_id=1)
            sys_orm.updated_at = now_utc
            db_sess.add(sys_orm)
            cd_orm = CycleDateConfigORM.from_domain(res.cycle_dates, row_id=1)
            cd_orm.updated_at = now_utc
            db_sess.add(cd_orm)
            cfg_orm = SolverConfigORM.from_domain(res.config, row_id=1)
            cfg_orm.updated_at = now_utc
            db_sess.add(cfg_orm)
            valid_vids = {v.vehicle_id for v in res.fleet}
            for idx, v in enumerate(res.fleet):
                db_sess.add(VehicleSpecORM.from_domain(v, display_order=idx))
            for idx, d in enumerate(res.driver_profiles):
                if d.status.strip().lower() != "active":
                    continue
                db_sess.add(
                    DriverProfileORM.from_domain(
                        d, roster_order=idx, valid_vehicle_ids=valid_vids
                    )
                )
            await db_sess.flush()
            await register_driver_pin(
                "Alice",
                "4829",
                auth_context=AuthContext.driver(passcode_version=passcode_ver),
                session=db_sess,
            )
            db_sess.add(
                ActiveScheduleMetadataORM(
                    id=PRIMARY_ACTIVE_META_ID,
                    status=res.status,
                    objective_value=float(res.objective_value),
                    solve_time_seconds=float(res.solve_time_seconds),
                    grid_lookup_serialized={
                        f"{k[0]}|{k[1]}|{k[2]}": v for k, v in res.grid_lookup.items()
                    },
                    driver_lookup_serialized={
                        f"{k[0]}|{k[1]}": [v[0], v[1]]
                        for k, v in res.driver_lookup.items()
                    },
                    saved_at=now_utc,
                )
            )
            await db_sess.commit()
            return passcode_ver

    loop = asyncio.new_event_loop()
    try:
        passcode_ver = loop.run_until_complete(_seed())

        async def _submit_in_mem(*args: Any, **kwargs: Any) -> Any:
            async with session_factory() as tx_sess:
                out = await _real_submit(*args, session=tx_sess, **kwargs)
                await tx_sess.commit()
                return out

        isolated_session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
        isolated_session_state[SESSION_PASSCODE_VERSION_KEY] = passcode_ver
        isolated_session_state[SESSION_DRIVER_NAME_KEY] = "Alice"
        isolated_session_state[SESSION_DRIVER_PIN_VERSION_KEY] = 1
        isolated_session_state[PENDING_PICKUP_EVENT_KEY] = {"slot": "1|101|Morning"}

        captured = _patch_basic_streamlit_ui(
            monkeypatch,
            button_clicks={"test_drv_ok_pickup_submit_btn": True},
            text_input_value="Happy to cover!",
        )
        notify_spy = MagicMock(
            return_value={
                "sent": True,
                "mode": "smtp",
                "recipients": ["manager@example.com"],
                "error": None,
                "log_entry": {"delivery_status": "sent", "error_summary": None},
            }
        )
        monkeypatch.setattr(
            "src.ui.board_dialogs.submit_open_shift_pickup_db", _submit_in_mem
        )
        monkeypatch.setattr(
            "src.ui.board_dialogs._notify_on_new_driver_request", notify_spy
        )
        monkeypatch.setattr("src.ui.board_dialogs.run_async", loop.run_until_complete)

        _render_open_shift_pickup_body(
            res,
            BoardSlotRef(day_idx=1, vehicle_id="101", shift_key="Morning"),
            key_prefix="test_drv_ok",
            today=date(2026, 7, 5),
        )

        assert not captured["error"]
        notify_spy.assert_called_once()
        assert len(isolated_session_state.get(SWAP_SUBMIT_RATE_LIMIT_KEY, [])) == 1
        assert PENDING_PICKUP_EVENT_KEY not in isolated_session_state
        assert board_flash_notice_key("test_drv_ok") in isolated_session_state
        assert BOARD_FLASH_NOTICE_KEY not in isolated_session_state
        assert captured["rerun"] == ["rerun"]
    finally:
        loop.run_until_complete(engine.dispose())
        loop.close()


@pytest.mark.parametrize(
    ("email_outcome", "expected_status", "expected_error_snippet"),
    [
        (
            {
                "sent": True,
                "mode": "smtp",
                "recipients": ["alice@example.com"],
                "error": None,
                "log_entry": {"delivery_status": "sent", "error_summary": None},
            },
            "`sent`",
            None,
        ),
        (
            {
                "sent": False,
                "mode": "prepared",
                "recipients": ["alice@example.com"],
                "error": "SMTP credentials not configured",
                "log_entry": {
                    "delivery_status": "prepared",
                    "error_summary": "SMTP credentials not configured",
                },
            },
            "`prepared`",
            None,
        ),
        (
            {
                "sent": False,
                "mode": "error",
                "recipients": ["alice@example.com"],
                "error": "SMTP authentication failed",
                "log_entry": {
                    "delivery_status": "error",
                    "error_summary": "SMTP authentication failed",
                },
            },
            "`error`",
            "SMTP authentication failed",
        ),
    ],
    ids=["smtp_sent", "prepared", "smtp_error"],
)
def test_live_edit_review_parses_real_email_delivery_status(
    email_outcome: dict[str, Any],
    expected_status: str,
    expected_error_snippet: str | None,
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 18 (Medium #1 / High #4): Reads `log_entry.delivery_status`/`mode` and surfaces `error` on failure."""
    from src.board_actions import BoardCommitResult, apply_board_edits

    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "1234")
    isolated_session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    isolated_session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    isolated_session_state[SESSION_MANAGER_EMAIL_KEY] = "manager@example.com"

    res = _make_schedule()
    edit = BoardEditAction(
        kind="move",
        source=BoardSlotRef(day_idx=0, vehicle_id="101", shift_key="Morning"),
        target=BoardSlotRef(day_idx=1, vehicle_id="101", shift_key="Morning"),
    )
    applied = apply_board_edits(res, [edit])
    commit_out = BoardCommitResult(
        updated_result=applied.updated_result,
        diff_report=applied.diff_report,
        affected_drivers=applied.affected_drivers,
        warnings=applied.warnings,
        saved_at=datetime(2026, 7, 5, 12, 0, tzinfo=UTC),
        version_token="tok-2",
    )

    async def _fake_commit(*_a: Any, **_kw: Any) -> BoardCommitResult:
        return commit_out

    _patch_basic_streamlit_ui(
        monkeypatch,
        button_clicks={"test_email_live_confirm_btn": True},
        checkbox_value=True,
    )
    monkeypatch.setattr("src.ui.board_dialogs.commit_live_board_edits_db", _fake_commit)
    monkeypatch.setattr(
        "src.ui.board_dialogs.run_async",
        lambda coro: (coro.close(), commit_out)[1],
    )
    monkeypatch.setattr(
        "src.ui.board_dialogs._send_hub_email_notification",
        lambda **_kw: dict(email_outcome),
    )
    monkeypatch.setattr(
        "src.ui.board_dialogs._get_driver_email_map",
        lambda **_kw: {"Alice": "alice@example.com"},
    )
    monkeypatch.setattr(
        "src.ui.board_dialogs._sync_session_schedule_from_db", lambda **_kw: None
    )

    _render_live_edit_review_body(
        res,
        (edit,),
        block_id=res.cycle_dates.week1_start.isoformat(),
        expected_version_token="tok-1",
        key_prefix="test_email",
        flash_notice_target="mgr_master",
    )

    notice = isolated_session_state[board_flash_notice_key("mgr_master")]
    assert expected_status in notice
    if expected_error_snippet is not None:
        assert expected_error_snippet in notice


def test_attendance_quick_log_dialog_rbac_denies_none_unauth_and_driver(
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A9: `attendance_quick_log_dialog` fails closed for None, Unauthenticated, and Driver roles."""
    import src.ui.board_dialogs as bd_mod
    from src.ui.interactive_board import InteractiveBoardAttendanceEvent

    render_body = getattr(bd_mod, "_render_attendance_quick_log_body", None)
    assert render_body is not None, "_render_attendance_quick_log_body must exist"
    dialog_fn = getattr(bd_mod, "attendance_quick_log_dialog", None)
    assert callable(dialog_fn), "attendance_quick_log_dialog must be callable"

    res = _make_schedule()
    ev = InteractiveBoardAttendanceEvent(
        event_id=501,
        block_id=res.cycle_dates.week1_start.isoformat(),
        action="callout",
        slot=BoardSlotRef(day_idx=0, vehicle_id="101", shift_key="Morning"),
        driver_name="Alice",
        iso_date="2026-07-05",
        shift="Morning",
    )

    # 1. Explicit auth_context=None fails closed even if session_state has manager email
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "1234")
    isolated_session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    isolated_session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    isolated_session_state[SESSION_MANAGER_EMAIL_KEY] = "manager@example.com"
    captured_none = _patch_basic_streamlit_ui(monkeypatch)
    render_body(res, ev, key_prefix="ql_none", auth_context=None)
    assert captured_none["error"]

    # 2. Unauthenticated session fails closed
    isolated_session_state.clear()
    captured_unauth = _patch_basic_streamlit_ui(monkeypatch)
    render_body(res, ev, key_prefix="ql_unauth")
    assert captured_unauth["error"]

    # 3. Driver session fails closed
    isolated_session_state.clear()
    isolated_session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    isolated_session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    isolated_session_state[SESSION_DRIVER_NAME_KEY] = "Alice"
    isolated_session_state[SESSION_DRIVER_PIN_VERSION_KEY] = 1
    captured_drv = _patch_basic_streamlit_ui(monkeypatch)
    render_body(res, ev, key_prefix="ql_drv")
    assert captured_drv["error"]


def test_attendance_quick_log_callout_persists_excused_and_sends_redacted_email(
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A6/A9/D-003: Excused call-out persists via real DB and broadcasts strictly redacted open-shift email."""
    import asyncio
    from contextlib import asynccontextmanager

    from sqlalchemy import select

    import src.email_service as email_mod
    import src.swap_routes as swap_mod
    import src.ui.board_dialogs as bd_mod
    from src.database import CallOutRecordORM
    from src.ui.interactive_board import InteractiveBoardAttendanceEvent

    render_body = getattr(bd_mod, "_render_attendance_quick_log_body", None)
    assert render_body is not None, "_render_attendance_quick_log_body must exist"

    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "1234")
    isolated_session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    isolated_session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    isolated_session_state[SESSION_MANAGER_EMAIL_KEY] = "manager@example.com"

    res = _make_schedule()
    # Add a Morning off-duty eligible driver so broadcast email has a real recipient
    res.driver_profiles.append(
        _make_driver("Cara", shift_type="Morning", two_person_qualified=True)
    )
    ev = InteractiveBoardAttendanceEvent(
        event_id=502,
        block_id=res.cycle_dates.week1_start.isoformat(),
        action="callout",
        slot=BoardSlotRef(day_idx=0, vehicle_id="101", shift_key="Morning"),
        driver_name="Alice",
        iso_date="2026-07-05",
        shift="Morning",
    )

    # Real in-memory SQLite DB seeded with CycleDateConfigORM and ActiveScheduleMetadataORM
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    session_factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False
    )

    async def _seed_db() -> None:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with session_factory() as s:
            s.add(
                CycleDateConfigORM(
                    id=1,
                    week1_start=res.cycle_dates.week1_start,
                    cycle_length_days=14,
                )
            )
            s.add(SystemConstraintParamsORM(id=1))
            s.add(SolverConfigORM(id=1))
            for v in res.fleet:
                s.add(VehicleSpecORM.from_domain(v))
            for d in res.driver_profiles:
                s.add(DriverProfileORM.from_domain(d))
            s.add(
                ActiveScheduleMetadataORM(
                    id=PRIMARY_ACTIVE_META_ID,
                    status="OPTIMAL",
                    objective_value=0.0,
                    solve_time_seconds=0.1,
                    grid_lookup_serialized={
                        f"{d_i}|{v_i}|{s_k}": val
                        for (d_i, v_i, s_k), val in res.grid_lookup.items()
                    },
                    driver_lookup_serialized={
                        f"{drv}|{d_i}": list(val)
                        for (drv, d_i), val in res.driver_lookup.items()
                    },
                )
            )
            await s.commit()

    loop = asyncio.new_event_loop()
    loop.run_until_complete(_seed_db())

    @asynccontextmanager
    async def _test_db_session():
        async with session_factory() as s:
            try:
                yield s
                await s.commit()
            except Exception:
                await s.rollback()
                raise

    async def _noop_init() -> None:
        return None

    monkeypatch.setattr(swap_mod, "init_db", _noop_init)
    monkeypatch.setattr(swap_mod, "get_db_session", _test_db_session)
    monkeypatch.setattr(bd_mod, "run_async", lambda coro: loop.run_until_complete(coro))
    monkeypatch.setattr(bd_mod, "_sync_session_schedule_from_db", lambda **_kw: None)

    sent_emails: list[dict[str, Any]] = []

    def _capture_smtp(
        *, recipients: list[str], subject: str, body: str, **kw: Any
    ) -> dict[str, Any]:
        sent_emails.append({"recipients": recipients, "subject": subject, "body": body})
        return {
            "sent": True,
            "mode": "sent",
            "recipients": recipients,
            "log_entry": {"delivery_status": "sent"},
        }

    # Mock only external SMTP delivery; keep real _notify_eligible_drivers_of_open_shift
    monkeypatch.setattr(email_mod, "_send_hub_email_notification", _capture_smtp)
    monkeypatch.setattr("src.models.get_hub_today", lambda: date(2026, 7, 5))
    monkeypatch.setattr(
        email_mod, "get_hub_today", lambda: date(2026, 7, 5), raising=False
    )

    captured_ui = _patch_basic_streamlit_ui(
        monkeypatch,
        button_clicks={"_iboard_attendance_ql_co_submit_btn": True},
        selectbox_value="Excused — Sick / Medical",
        checkbox_value=True,
        text_input_values={
            "_iboard_attendance_ql_co_notes": "Doctor note: flu fever",
        },
    )
    monkeypatch.setattr(
        st,
        "radio",
        lambda label, options, **kw: (
            "Excused — Sick / Medical"
            if "Excused — Sick / Medical" in options
            else options[0]
        ),
    )

    try:
        render_body(
            res,
            ev,
            key_prefix="ql_co",
            flash_notice_target="mgr_live",
        )

        async def _verify_db() -> list[CallOutRecordORM]:
            async with session_factory() as s:
                return list((await s.execute(select(CallOutRecordORM))).scalars().all())

        rows = loop.run_until_complete(_verify_db())
        assert len(rows) == 1
        assert rows[0].driver == "Alice"
        assert rows[0].is_excused is True
        assert rows[0].incident_category == "excused_sick"
        assert rows[0].vacated_to_open is True
        assert "Doctor note" in rows[0].notes

        # D-003 / Audit Coverage #7: Broadcast email MUST use redacted context, zero medical/excused/driver leaks
        assert len(sent_emails) == 1
        email_blob = f"{sent_emails[0]['subject']}\n{sent_emails[0]['body']}"
        assert "Open Shift Coverage Needed" in email_blob
        assert "Alice" not in email_blob
        assert "Doctor note" not in email_blob
        assert "flu" not in email_blob.lower()
        assert "sick" not in email_blob.lower()
        assert "excused" not in email_blob.lower()

        assert captured_ui["rerun"] == ["rerun"]
        notice = isolated_session_state[board_flash_notice_key("mgr_live")]
        assert "Alice" in notice
    finally:
        loop.run_until_complete(engine.dispose())
        loop.close()


def test_attendance_quick_log_tardy_persists_excused_and_minutes_late(
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A6: Tardy quick-log persists excused tardy + minutes late via real `attendance_service` DB."""
    import asyncio
    from contextlib import asynccontextmanager

    from sqlalchemy import select

    import src.attendance_service as att_mod
    import src.ui.board_dialogs as bd_mod
    from src.database import TardinessRecordORM
    from src.ui.interactive_board import InteractiveBoardAttendanceEvent

    render_body = getattr(bd_mod, "_render_attendance_quick_log_body", None)
    assert render_body is not None, "_render_attendance_quick_log_body must exist"

    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "1234")
    isolated_session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    isolated_session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    isolated_session_state[SESSION_MANAGER_EMAIL_KEY] = "manager@example.com"

    res = _make_schedule()
    ev = InteractiveBoardAttendanceEvent(
        event_id=503,
        block_id=res.cycle_dates.week1_start.isoformat(),
        action="tardy",
        slot=BoardSlotRef(day_idx=0, vehicle_id="101", shift_key="Morning"),
        driver_name="Alice",
        iso_date="2026-07-05",
        shift="Morning",
    )

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    session_factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False
    )

    async def _seed_db() -> None:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with session_factory() as s:
            s.add(
                CycleDateConfigORM(
                    id=1,
                    week1_start=res.cycle_dates.week1_start,
                    cycle_length_days=14,
                )
            )
            await s.commit()

    loop = asyncio.new_event_loop()
    loop.run_until_complete(_seed_db())

    @asynccontextmanager
    async def _test_db_session():
        async with session_factory() as s:
            try:
                yield s
                await s.commit()
            except Exception:
                await s.rollback()
                raise

    async def _noop_init() -> None:
        return None

    monkeypatch.setattr(att_mod, "init_db", _noop_init)
    monkeypatch.setattr(att_mod, "get_db_session", _test_db_session)
    monkeypatch.setattr(bd_mod, "run_async", lambda coro: loop.run_until_complete(coro))

    captured_ui = _patch_basic_streamlit_ui(
        monkeypatch,
        button_clicks={"_iboard_attendance_ql_td_submit_btn": True},
        text_input_values={
            "_iboard_attendance_ql_td_notes": "Highway accident detour",
            "_iboard_attendance_ql_td_mins_late": "15",
        },
    )
    monkeypatch.setattr(
        st,
        "radio",
        lambda label, options, **kw: (
            "Excused Tardy" if "Excused Tardy" in options else options[0]
        ),
    )

    try:
        render_body(
            res,
            ev,
            key_prefix="ql_td",
            flash_notice_target="mgr_live",
        )

        async def _verify_db() -> list[TardinessRecordORM]:
            async with session_factory() as s:
                return list(
                    (await s.execute(select(TardinessRecordORM))).scalars().all()
                )

        rows = loop.run_until_complete(_verify_db())
        assert len(rows) == 1
        assert rows[0].driver == "Alice"
        assert rows[0].is_excused is True
        assert rows[0].incident_category == "excused_tardy"
        assert rows[0].minutes_late == 15
        assert "15 min late" in rows[0].notes
        assert "Highway accident detour" in rows[0].notes
        assert captured_ui["rerun"] == ["rerun"]
        assert "Alice" in isolated_session_state[board_flash_notice_key("mgr_live")]
    finally:
        loop.run_until_complete(engine.dispose())
        loop.close()


# ==============================================================================
# ROW 38b — LIVE BOARD QUICK-LOG OPTIONAL TIMING & SAFETY INVARIANTS (APPTEST)
# ==============================================================================


def _setup_38b_sqlite_db(tmp_path: Any, name: str) -> str:
    """Creates an isolated file-backed SQLite DB with real schedule rows for Row 38b AppTest."""
    import asyncio

    from sqlalchemy import event

    res = _make_schedule()
    db_file = tmp_path / name
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"

    async def _prep() -> None:
        eng = create_async_engine(db_url)

        @event.listens_for(eng.sync_engine, "connect")
        def _on_connect(dbapi_connection: object, _conn_record: object) -> None:
            cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        async with eng.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        sf = async_sessionmaker(bind=eng, class_=AsyncSession, expire_on_commit=False)
        async with sf() as s:
            s.add(
                CycleDateConfigORM(
                    id=1,
                    week1_start=res.cycle_dates.week1_start,
                    cycle_length_days=res.cycle_dates.cycle_length_days,
                )
            )
            s.add(
                ActiveScheduleMetadataORM(
                    id=PRIMARY_ACTIVE_META_ID,
                    status="OPTIMAL",
                    objective_value=0.0,
                    solve_time_seconds=0.1,
                )
            )
            s.add(SolverConfigORM(id=1))
            s.add(SystemConstraintParamsORM(id=1))
            for idx, v in enumerate(res.fleet):
                s.add(
                    VehicleSpecORM(
                        vehicle_id=v.vehicle_id,
                        status=v.status,
                        shifts_per_day=v.shifts_per_day,
                        display_order=idx,
                    )
                )
            for d in res.driver_profiles:
                s.add(
                    DriverProfileORM(
                        name=d.name,
                        shift_type=d.shift_type,
                        status=d.status,
                        avail_days_per_wk=d.avail_days_per_wk,
                        min_wkly=d.min_wkly,
                        max_wkly=d.max_wkly,
                        target_2wk=d.target_2wk,
                        target_w1=d.target_w1,
                        target_w2=d.target_w2,
                        hard_min_wkly=2,
                    )
                )
            await s.flush()
            for (d_idx, veh, shf), drv in res.grid_lookup.items():
                _, wk_num, day_lbl, iso_dt = res.cycle_dates.day_labels[d_idx]
                s.add(
                    AssignmentRecordORM(
                        day_idx=d_idx,
                        week_num=wk_num,
                        day_label=day_lbl,
                        calendar_date=iso_dt,
                        vehicle=veh,
                        shift=shf,
                        driver=drv,
                    )
                )
            await s.commit()
        await eng.dispose()

    asyncio.run(_prep())
    return db_url


def _run_38b_quick_log_apptest_script(
    *,
    db_url_arg: str,
    action: str,
    driver_name: str,
    day_idx: int,
    vehicle_id: str,
    shift_key: str,
    iso_date: str,
    board_mode: str = "manager_live_edit",
    has_staged_edits: bool = False,
    db_degraded: bool = False,
    key_prefix: str = "ql38b",
) -> None:
    """Real Streamlit AppTest harness invoking `_render_attendance_quick_log_body` against SQLite."""
    import asyncio
    from contextlib import asynccontextmanager
    from datetime import date

    import streamlit as st
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import (
        AsyncSession,
        async_sessionmaker,
        create_async_engine,
    )

    from src import attendance_service as att_mod
    from src import database as db_mod
    from src import email_service as em_mod
    from src import models as models_mod
    from src import swap_routes as sr_mod
    from src.auth import (
        SESSION_MANAGER_EMAIL_KEY,
        SESSION_PASSCODE_VERIFIED_KEY,
        SESSION_PASSCODE_VERSION_KEY,
        AuthContext,
    )
    from src.board_actions import BoardSlotRef
    from src.models import (
        OPEN_SHIFT_LABEL,
        CycleDateConfig,
        DriverProfile,
        ScheduleResult,
        SolverConfig,
        SystemConstraintParams,
        VehicleSpec,
    )
    from src.ui import board_dialogs as bd_mod
    from src.ui.interactive_board import InteractiveBoardAttendanceEvent

    cd = CycleDateConfig(week1_start=date(2026, 7, 5), cycle_length_days=14)
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1),
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=2),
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
            two_person_qualified=True,
        ),
        DriverProfile(
            name="Bob",
            shift_type="Afternoon",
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
    grid_lookup = {
        (0, "101", "Morning"): "Alice",
        (0, "101", "Afternoon"): OPEN_SHIFT_LABEL,
        (0, "102", "Afternoon"): "Bob",
        (1, "101", "Afternoon"): "Bob",
    }
    res = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.1,
        fleet=fleet,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        driver_profiles=drivers,
        assignments=[],
        grid_lookup=grid_lookup,
        driver_lookup={},
        config=SolverConfig(),
    )

    mgr = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    st.session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "fleet.manager@example.com"
    st.session_state["db_read_error"] = db_degraded
    st.session_state["schedule_result"] = res
    st.session_state["drivers"] = drivers
    if "_captured_broadcasts" not in st.session_state:
        st.session_state["_captured_broadcasts"] = []

    engine = create_async_engine(db_url_arg)

    @event.listens_for(engine.sync_engine, "connect")
    def _on_connect(dbapi_connection: object, _conn_record: object) -> None:
        cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    maker = async_sessionmaker(
        bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )

    @asynccontextmanager
    async def _local_session():  # type: ignore[no-untyped-def]
        async with maker() as s:
            yield s

    async def _noop_init() -> None:
        return None

    def _run_sync(coro):  # type: ignore[no-untyped-def]
        return asyncio.run(coro)

    def _capture_email(
        *,
        recipients: list[str],
        subject: str,
        body: str,
        category: str = "",
        **_kwargs: object,
    ) -> dict[str, object]:
        st.session_state["_captured_broadcasts"].append(
            {
                "recipients": list(recipients),
                "subject": subject,
                "body": body,
                "category": category,
            }
        )
        return {"mode": "captured", "log_entry": {"delivery_status": "sent"}}

    orig_db_sess = db_mod.get_db_session
    orig_att_sess = att_mod.get_db_session
    orig_sr_sess = sr_mod.get_db_session
    orig_db_init = db_mod.init_db
    orig_att_init = att_mod.init_db
    orig_sr_init = sr_mod.init_db
    orig_bd_run = bd_mod.run_async
    orig_sync = bd_mod._sync_session_schedule_from_db
    orig_send = em_mod._send_hub_email_notification
    orig_email_map = em_mod._get_driver_email_map
    orig_models_today = models_mod.get_hub_today
    _has_em_today = hasattr(em_mod, "get_hub_today")
    orig_em_today = getattr(em_mod, "get_hub_today", None)

    db_mod.get_db_session = _local_session  # type: ignore[assignment]
    att_mod.get_db_session = _local_session  # type: ignore[assignment]
    sr_mod.get_db_session = _local_session  # type: ignore[assignment]
    db_mod.init_db = _noop_init  # type: ignore[assignment]
    att_mod.init_db = _noop_init  # type: ignore[assignment]
    sr_mod.init_db = _noop_init  # type: ignore[assignment]
    bd_mod.run_async = _run_sync  # type: ignore[assignment]
    bd_mod._sync_session_schedule_from_db = lambda **_k: None  # type: ignore[assignment]
    em_mod._send_hub_email_notification = _capture_email  # type: ignore[assignment]
    em_mod._get_driver_email_map = lambda **_k: {  # type: ignore[assignment]
        "Alice": "alice@example.com",
        "Bob": "bob@example.com",
    }
    models_mod.get_hub_today = lambda: date(2026, 7, 5)  # type: ignore[assignment]
    if _has_em_today:
        em_mod.get_hub_today = lambda: date(2026, 7, 5)  # type: ignore[attr-defined]

    ev = InteractiveBoardAttendanceEvent(
        event_id=901,
        block_id=cd.week1_start.isoformat(),
        action=action,  # type: ignore[arg-type]
        slot=BoardSlotRef(day_idx=day_idx, vehicle_id=vehicle_id, shift_key=shift_key),
        driver_name=driver_name,
        iso_date=iso_date,
        shift=shift_key,  # type: ignore[arg-type]
    )

    try:
        bd_mod._render_attendance_quick_log_body(
            res,
            ev,
            key_prefix=key_prefix,
            flash_notice_target="mgr_live",
            auth_context=mgr,
            board_mode=board_mode,
            has_staged_edits=has_staged_edits,
        )
    finally:
        db_mod.get_db_session = orig_db_sess
        att_mod.get_db_session = orig_att_sess
        sr_mod.get_db_session = orig_sr_sess
        db_mod.init_db = orig_db_init
        att_mod.init_db = orig_att_init
        sr_mod.init_db = orig_sr_init
        bd_mod.run_async = orig_bd_run
        bd_mod._sync_session_schedule_from_db = orig_sync
        em_mod._send_hub_email_notification = orig_send
        em_mod._get_driver_email_map = orig_email_map
        models_mod.get_hub_today = orig_models_today
        if _has_em_today:
            em_mod.get_hub_today = orig_em_today  # type: ignore[attr-defined]
        asyncio.run(engine.dispose())


def test_38b_live_quicklog_callout_optional_notice_none_zero_populated_and_invalid_apptest(
    tmp_path: Any,
) -> None:
    """Row 38b: Live Board Quick-Log Call-Out supports blank (None), explicit 0, populated, retain/vacate + redacted broadcast, and rejects invalid timing."""
    import asyncio

    from sqlalchemy import select
    from streamlit.testing.v1 import AppTest

    from src.attendance_time import coerce_db_utc_datetime
    from src.database import CallOutRecordORM

    db_url = _setup_38b_sqlite_db(tmp_path, "38b_callout.db")

    # 1. Invalid inputs ("-5", bare clock "15") rejected with st.error, zero DB write
    at_bad = AppTest.from_function(
        _run_38b_quick_log_apptest_script,
        kwargs={
            "db_url_arg": db_url,
            "action": "callout",
            "driver_name": "Alice",
            "day_idx": 0,
            "vehicle_id": "101",
            "shift_key": "Morning",
            "iso_date": "2026-07-05",
            "key_prefix": "qlco_bad",
        },
        default_timeout=30,
    )
    at_bad.run()
    assert not at_bad.exception
    at_bad.text_input(key="_iboard_attendance_qlco_bad_notice_min").set_value("-5")
    at_bad.button(key="_iboard_attendance_qlco_bad_submit_btn").click()
    at_bad.run()
    assert not at_bad.exception
    assert len(at_bad.error) >= 1

    at_bad.text_input(key="_iboard_attendance_qlco_bad_notice_min").set_value("")
    at_bad.text_input(key="_iboard_attendance_qlco_bad_sched_start").set_value("15")
    at_bad.button(key="_iboard_attendance_qlco_bad_submit_btn").click()
    at_bad.run()
    assert not at_bad.exception
    assert len(at_bad.error) >= 1

    # 2. Blank notice_minutes -> None, Retain shift (vacate=False)
    at_bad.text_input(key="_iboard_attendance_qlco_bad_sched_start").set_value("")
    at_bad.button(key="_iboard_attendance_qlco_bad_submit_btn").click()
    at_bad.run()
    assert not at_bad.exception
    assert len(at_bad.error) == 0

    # 3. Explicit "0" notice_minutes + Vacate + Redacted Broadcast (zero private canary leak)
    at_zero = AppTest.from_function(
        _run_38b_quick_log_apptest_script,
        kwargs={
            "db_url_arg": db_url,
            "action": "callout",
            "driver_name": "Bob",
            "day_idx": 0,
            "vehicle_id": "102",
            "shift_key": "Afternoon",
            "iso_date": "2026-07-05",
            "key_prefix": "qlco_zero",
        },
        default_timeout=30,
    )
    at_zero.run()
    assert not at_zero.exception
    at_zero.checkbox(key="_iboard_attendance_qlco_zero_vacate_chk").set_value(True)
    at_zero.run()
    at_zero.checkbox(key="_iboard_attendance_qlco_zero_broadcast_chk").set_value(True)
    at_zero.text_input(key="_iboard_attendance_qlco_zero_notes").set_value(
        "CANARY_PRIV_38B medical note"
    )
    at_zero.text_input(key="_iboard_attendance_qlco_zero_notice_min").set_value("0")
    at_zero.button(key="_iboard_attendance_qlco_zero_submit_btn").click()
    at_zero.run()
    assert not at_zero.exception
    assert len(at_zero.error) == 0

    broadcasts = at_zero.session_state["_captured_broadcasts"]
    assert len(broadcasts) == 1
    blob = f"{broadcasts[0]['subject']}\n{broadcasts[0]['body']}"
    assert "Open Shift Coverage Needed" in blob
    assert "CANARY_PRIV_38B" not in blob
    assert "Bob" not in blob

    # 4. Populated notice_minutes="45" + scheduled_start="14:00" (PDT -> 21:00 UTC)
    at_pos = AppTest.from_function(
        _run_38b_quick_log_apptest_script,
        kwargs={
            "db_url_arg": db_url,
            "action": "callout",
            "driver_name": "Bob",
            "day_idx": 1,
            "vehicle_id": "101",
            "shift_key": "Afternoon",
            "iso_date": "2026-07-06",
            "key_prefix": "qlco_pos",
        },
        default_timeout=30,
    )
    at_pos.run()
    assert not at_pos.exception
    at_pos.text_input(key="_iboard_attendance_qlco_pos_notice_min").set_value("45")
    at_pos.text_input(key="_iboard_attendance_qlco_pos_sched_start").set_value("14:00")
    at_pos.button(key="_iboard_attendance_qlco_pos_submit_btn").click()
    at_pos.run()
    assert not at_pos.exception
    assert len(at_pos.error) == 0

    async def _load() -> list[CallOutRecordORM]:
        eng = create_async_engine(db_url)
        sf = async_sessionmaker(bind=eng, class_=AsyncSession, expire_on_commit=False)
        try:
            async with sf() as s:
                return list((await s.execute(select(CallOutRecordORM))).scalars().all())
        finally:
            await eng.dispose()

    saved = asyncio.run(_load())
    assert len(saved) == 3
    by_key = {(r.calendar_date, r.driver): r for r in saved}
    assert by_key[("2026-07-05", "Alice")].notice_minutes is None
    assert by_key[("2026-07-05", "Alice")].vacated_to_open is False
    assert by_key[("2026-07-05", "Bob")].notice_minutes == 0
    assert by_key[("2026-07-05", "Bob")].notice_minutes is not None
    assert by_key[("2026-07-05", "Bob")].vacated_to_open is True
    assert by_key[("2026-07-06", "Bob")].notice_minutes == 45
    assert coerce_db_utc_datetime(
        by_key[("2026-07-06", "Bob")].scheduled_start_time
    ) == datetime(2026, 7, 6, 21, 0, tzinfo=UTC)


def test_38b_live_quicklog_tardiness_optional_timing_none_zero_populated_and_invalid_apptest(
    tmp_path: Any,
) -> None:
    """Row 38b: Live Board Quick-Log Tardy supports blank (None), explicit 0, populated start/arrival/minutes_late, and rejects invalid/bare/inconsistent inputs."""
    import asyncio

    from sqlalchemy import select
    from streamlit.testing.v1 import AppTest

    from src.attendance_time import coerce_db_utc_datetime
    from src.database import TardinessRecordORM

    db_url = _setup_38b_sqlite_db(tmp_path, "38b_tardy.db")

    # 1. Invalid inputs ("25:99", bare "15", negative "-3", inconsistent 06:00/06:15/5) rejected
    at1 = AppTest.from_function(
        _run_38b_quick_log_apptest_script,
        kwargs={
            "db_url_arg": db_url,
            "action": "tardy",
            "driver_name": "Alice",
            "day_idx": 0,
            "vehicle_id": "101",
            "shift_key": "Morning",
            "iso_date": "2026-07-05",
            "key_prefix": "qltd_1",
        },
        default_timeout=30,
    )
    at1.run()
    assert not at1.exception

    at1.text_input(key="_iboard_attendance_qltd_1_sched_start").set_value("15")
    at1.button(key="_iboard_attendance_qltd_1_submit_btn").click()
    at1.run()
    assert not at1.exception
    assert len(at1.error) >= 1

    at1.text_input(key="_iboard_attendance_qltd_1_sched_start").set_value("06:00")
    at1.text_input(key="_iboard_attendance_qltd_1_actual_arrival").set_value("06:15")
    at1.text_input(key="_iboard_attendance_qltd_1_mins_late").set_value("5")
    at1.button(key="_iboard_attendance_qltd_1_submit_btn").click()
    at1.run()
    assert not at1.exception
    assert len(at1.error) >= 1

    # 2. All blank -> (None, None, None) (never forced 10!)
    at1.text_input(key="_iboard_attendance_qltd_1_sched_start").set_value("")
    at1.text_input(key="_iboard_attendance_qltd_1_actual_arrival").set_value("")
    at1.text_input(key="_iboard_attendance_qltd_1_mins_late").set_value("")
    at1.button(key="_iboard_attendance_qltd_1_submit_btn").click()
    at1.run()
    assert not at1.exception
    assert len(at1.error) == 0

    # 3. Explicit "0" -> minutes_late == 0 (NOT None!)
    at2 = AppTest.from_function(
        _run_38b_quick_log_apptest_script,
        kwargs={
            "db_url_arg": db_url,
            "action": "tardy",
            "driver_name": "Bob",
            "day_idx": 0,
            "vehicle_id": "102",
            "shift_key": "Afternoon",
            "iso_date": "2026-07-05",
            "key_prefix": "qltd_2",
        },
        default_timeout=30,
    )
    at2.run()
    at2.text_input(key="_iboard_attendance_qltd_2_mins_late").set_value("0")
    at2.button(key="_iboard_attendance_qltd_2_submit_btn").click()
    at2.run()
    assert not at2.exception
    assert len(at2.error) == 0

    # 4. Populated 14:00 / 14:15 / 15 on 2026-07-06 (PDT -> 21:00 UTC / 21:15 UTC)
    at3 = AppTest.from_function(
        _run_38b_quick_log_apptest_script,
        kwargs={
            "db_url_arg": db_url,
            "action": "tardy",
            "driver_name": "Bob",
            "day_idx": 1,
            "vehicle_id": "101",
            "shift_key": "Afternoon",
            "iso_date": "2026-07-06",
            "key_prefix": "qltd_3",
        },
        default_timeout=30,
    )
    at3.run()
    at3.text_input(key="_iboard_attendance_qltd_3_sched_start").set_value("14:00")
    at3.text_input(key="_iboard_attendance_qltd_3_actual_arrival").set_value("14:15")
    at3.text_input(key="_iboard_attendance_qltd_3_mins_late").set_value("15")
    at3.button(key="_iboard_attendance_qltd_3_submit_btn").click()
    at3.run()
    assert not at3.exception
    assert len(at3.error) == 0

    async def _load() -> list[TardinessRecordORM]:
        eng = create_async_engine(db_url)
        sf = async_sessionmaker(bind=eng, class_=AsyncSession, expire_on_commit=False)
        try:
            async with sf() as s:
                return list(
                    (await s.execute(select(TardinessRecordORM))).scalars().all()
                )
        finally:
            await eng.dispose()

    saved = asyncio.run(_load())
    assert len(saved) == 3
    by_key = {(r.calendar_date, r.driver): r for r in saved}

    alice_row = by_key[("2026-07-05", "Alice")]
    assert alice_row.scheduled_start_time is None
    assert alice_row.actual_arrival_time is None
    assert alice_row.minutes_late is None

    bob_d0 = by_key[("2026-07-05", "Bob")]
    assert bob_d0.scheduled_start_time is None
    assert bob_d0.actual_arrival_time is None
    assert bob_d0.minutes_late == 0
    assert bob_d0.minutes_late is not None

    bob_d1 = by_key[("2026-07-06", "Bob")]
    assert coerce_db_utc_datetime(bob_d1.scheduled_start_time) == datetime(
        2026, 7, 6, 21, 0, tzinfo=UTC
    )
    assert coerce_db_utc_datetime(bob_d1.actual_arrival_time) == datetime(
        2026, 7, 6, 21, 15, tzinfo=UTC
    )
    assert bob_d1.minutes_late == 15


def test_38b_live_quicklog_rejects_staged_edits_draft_past_and_degraded_db_apptest(
    tmp_path: Any,
) -> None:
    """Row 38b: Quick-Log rejects staged edits, Draft mode, Past Schedule mode, and degraded DB with zero DB writes."""
    import asyncio

    from sqlalchemy import select
    from streamlit.testing.v1 import AppTest

    from src.database import CallOutRecordORM, TardinessRecordORM
    from src.ui.interactive_board import parse_board_component_event

    db_url = _setup_38b_sqlite_db(tmp_path, "38b_reject.db")

    # Component event gate rejects attendance actions in Draft and Past Schedule (allow_quick_log_attendance=False)
    raw_att = {
        "event_id": 1,
        "event_type": "attendance_action",
        "block_id": "2026-07-05",
        "action": "callout",
        "slot": {"day_idx": 0, "vehicle_id": "101", "shift_key": "Morning"},
        "driver_name": "Alice",
        "iso_date": "2026-07-05",
        "shift": "Morning",
    }
    assert (
        parse_board_component_event(
            raw_att,
            expected_mode="manager_edit",
            expected_block_id="2026-07-05",
            allow_quick_log_attendance=False,
        )
        is None
    )
    assert (
        parse_board_component_event(
            raw_att,
            expected_mode="read_only",
            expected_block_id="2026-07-05",
            allow_quick_log_attendance=False,
        )
        is None
    )

    for case_name, overrides in [
        ("staged", {"has_staged_edits": True}),
        ("draft", {"board_mode": "manager_draft"}),
        ("past", {"board_mode": "past_schedule"}),
        ("degraded", {"db_degraded": True}),
    ]:
        at = AppTest.from_function(
            _run_38b_quick_log_apptest_script,
            kwargs={
                "db_url_arg": db_url,
                "action": "callout",
                "driver_name": "Alice",
                "day_idx": 0,
                "vehicle_id": "101",
                "shift_key": "Morning",
                "iso_date": "2026-07-05",
                "key_prefix": f"qlrej_{case_name}",
                **overrides,
            },
            default_timeout=30,
        )
        at.run()
        assert not at.exception
        assert len(at.error) >= 1, f"Expected rejection error for {case_name}"
        assert len(at.button) == 0, f"Submit button must not render for {case_name}"

    async def _count_rows() -> tuple[int, int]:
        eng = create_async_engine(db_url)
        sf = async_sessionmaker(bind=eng, class_=AsyncSession, expire_on_commit=False)
        try:
            async with sf() as s:
                cos = list((await s.execute(select(CallOutRecordORM))).scalars().all())
                tds = list(
                    (await s.execute(select(TardinessRecordORM))).scalars().all()
                )
                return len(cos), len(tds)
        finally:
            await eng.dispose()

    assert asyncio.run(_count_rows()) == (0, 0)


def test_38b_live_quicklog_second_manager_race_conflict_apptest(
    tmp_path: Any,
) -> None:
    """Row 38b: Second-manager concurrent Quick-Log surfaces AttendanceConflictError cleanly with zero duplicate rows."""
    import asyncio

    from sqlalchemy import select
    from streamlit.testing.v1 import AppTest

    from src.database import CallOutRecordORM, TardinessRecordORM

    db_url = _setup_38b_sqlite_db(tmp_path, "38b_race.db")

    # Manager 1 logs Call-Out on Alice Day 0
    at_m1 = AppTest.from_function(
        _run_38b_quick_log_apptest_script,
        kwargs={
            "db_url_arg": db_url,
            "action": "callout",
            "driver_name": "Alice",
            "day_idx": 0,
            "vehicle_id": "101",
            "shift_key": "Morning",
            "iso_date": "2026-07-05",
            "key_prefix": "qlrace_m1",
        },
        default_timeout=30,
    )
    at_m1.run()
    at_m1.text_input(key="_iboard_attendance_qlrace_m1_notice_min").set_value("0")
    at_m1.button(key="_iboard_attendance_qlrace_m1_submit_btn").click()
    at_m1.run()
    assert not at_m1.exception
    assert len(at_m1.error) == 0

    # Manager 2 attempts stale duplicate Call-Out on Alice Day 0 -> conflict error, 1 row in DB
    at_m2 = AppTest.from_function(
        _run_38b_quick_log_apptest_script,
        kwargs={
            "db_url_arg": db_url,
            "action": "callout",
            "driver_name": "Alice",
            "day_idx": 0,
            "vehicle_id": "101",
            "shift_key": "Morning",
            "iso_date": "2026-07-05",
            "key_prefix": "qlrace_m2",
        },
        default_timeout=30,
    )
    at_m2.run()
    at_m2.button(key="_iboard_attendance_qlrace_m2_submit_btn").click()
    at_m2.run()
    assert not at_m2.exception
    assert len(at_m2.error) >= 1

    # Same conflict race for Tardy
    at_td1 = AppTest.from_function(
        _run_38b_quick_log_apptest_script,
        kwargs={
            "db_url_arg": db_url,
            "action": "tardy",
            "driver_name": "Bob",
            "day_idx": 0,
            "vehicle_id": "102",
            "shift_key": "Afternoon",
            "iso_date": "2026-07-05",
            "key_prefix": "qlrace_td1",
        },
        default_timeout=30,
    )
    at_td1.run()
    at_td1.button(key="_iboard_attendance_qlrace_td1_submit_btn").click()
    at_td1.run()
    assert not at_td1.exception
    assert len(at_td1.error) == 0

    at_td2 = AppTest.from_function(
        _run_38b_quick_log_apptest_script,
        kwargs={
            "db_url_arg": db_url,
            "action": "tardy",
            "driver_name": "Bob",
            "day_idx": 0,
            "vehicle_id": "102",
            "shift_key": "Afternoon",
            "iso_date": "2026-07-05",
            "key_prefix": "qlrace_td2",
        },
        default_timeout=30,
    )
    at_td2.run()
    at_td2.button(key="_iboard_attendance_qlrace_td2_submit_btn").click()
    at_td2.run()
    assert not at_td2.exception
    assert len(at_td2.error) >= 1

    async def _count_rows() -> tuple[int, int]:
        eng = create_async_engine(db_url)
        sf = async_sessionmaker(bind=eng, class_=AsyncSession, expire_on_commit=False)
        try:
            async with sf() as s:
                cos = list((await s.execute(select(CallOutRecordORM))).scalars().all())
                tds = list(
                    (await s.execute(select(TardinessRecordORM))).scalars().all()
                )
                return len(cos), len(tds)
        finally:
            await eng.dispose()

    assert asyncio.run(_count_rows()) == (1, 1)


def test_task4_quicklog_immediate_inline_timing_warnings_and_zero_db_writes_apptest(
    tmp_path: Any,
) -> None:
    """Task 4 (A7): Call-Out and Tardy Quick-Log render immediate st.warning on 99:99 / -5 before submit, keep submit enabled, and write 0 DB rows on submit."""
    import asyncio

    from sqlalchemy import select
    from streamlit.testing.v1 import AppTest

    from src.database import CallOutRecordORM, TardinessRecordORM

    db_url = _setup_38b_sqlite_db(tmp_path, "task4_inline_timing.db")

    # 1. Call-Out Quick-Log: invalid "-5" notice and "99:99" scheduled start
    at_co = AppTest.from_function(
        _run_38b_quick_log_apptest_script,
        kwargs={
            "db_url_arg": db_url,
            "action": "callout",
            "driver_name": "Alice",
            "day_idx": 0,
            "vehicle_id": "101",
            "shift_key": "Morning",
            "iso_date": "2026-07-05",
            "key_prefix": "ql_inline_co",
        },
        default_timeout=30,
    )
    at_co.run()
    assert not at_co.exception
    assert len(at_co.warning) == 0

    at_co.text_input(key="_iboard_attendance_ql_inline_co_notice_min").set_value("-5")
    at_co.text_input(key="_iboard_attendance_ql_inline_co_sched_start").set_value(
        "99:99"
    )
    at_co.run()
    assert not at_co.exception
    # Immediate inline warnings BEFORE clicking submit
    assert len(at_co.warning) >= 2
    assert any("notice" in w.value.lower() for w in at_co.warning)
    assert any("scheduled start" in w.value.lower() for w in at_co.warning)
    # Submit button stays enabled
    assert not at_co.button(key="_iboard_attendance_ql_inline_co_submit_btn").disabled

    # Clicking submit still triggers save-time error gate and writes 0 DB rows
    at_co.button(key="_iboard_attendance_ql_inline_co_submit_btn").click()
    at_co.run()
    assert not at_co.exception
    assert len(at_co.error) >= 1

    # 2. Tardy Quick-Log: invalid "99:99" sched start, "25:99" arrival, "-5" minutes late
    at_td = AppTest.from_function(
        _run_38b_quick_log_apptest_script,
        kwargs={
            "db_url_arg": db_url,
            "action": "tardy",
            "driver_name": "Bob",
            "day_idx": 0,
            "vehicle_id": "102",
            "shift_key": "Afternoon",
            "iso_date": "2026-07-05",
            "key_prefix": "ql_inline_td",
        },
        default_timeout=30,
    )
    at_td.run()
    assert not at_td.exception
    assert len(at_td.warning) == 0

    at_td.text_input(key="_iboard_attendance_ql_inline_td_sched_start").set_value(
        "99:99"
    )
    at_td.text_input(key="_iboard_attendance_ql_inline_td_actual_arrival").set_value(
        "25:99"
    )
    at_td.text_input(key="_iboard_attendance_ql_inline_td_mins_late").set_value("-5")
    at_td.run()
    assert not at_td.exception
    # Immediate inline warnings BEFORE clicking submit
    assert len(at_td.warning) >= 3
    assert any("scheduled start" in w.value.lower() for w in at_td.warning)
    assert any("actual arrival" in w.value.lower() for w in at_td.warning)
    assert any("minutes late" in w.value.lower() for w in at_td.warning)
    # Submit button stays enabled
    assert not at_td.button(key="_iboard_attendance_ql_inline_td_submit_btn").disabled

    # Clicking submit still triggers save-time error gate and writes 0 DB rows
    at_td.button(key="_iboard_attendance_ql_inline_td_submit_btn").click()
    at_td.run()
    assert not at_td.exception
    assert len(at_td.error) >= 1

    async def _count_rows() -> tuple[int, int]:
        eng = create_async_engine(db_url)
        sf = async_sessionmaker(bind=eng, class_=AsyncSession, expire_on_commit=False)
        try:
            async with sf() as s:
                cos = list((await s.execute(select(CallOutRecordORM))).scalars().all())
                tds = list(
                    (await s.execute(select(TardinessRecordORM))).scalars().all()
                )
                return len(cos), len(tds)
        finally:
            await eng.dispose()

    assert asyncio.run(_count_rows()) == (0, 0)
