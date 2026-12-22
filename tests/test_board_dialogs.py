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
) -> dict[str, list[str]]:
    captured: dict[str, list[str]] = {
        "error": [],
        "warning": [],
        "info": [],
        "success": [],
        "rerun": [],
    }
    clicks = button_clicks or {}

    monkeypatch.setattr(st, "markdown", lambda *a, **kw: None)
    monkeypatch.setattr(st, "caption", lambda *a, **kw: None)
    monkeypatch.setattr(st, "divider", lambda *a, **kw: None)
    monkeypatch.setattr(st, "dataframe", lambda *a, **kw: None)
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
    monkeypatch.setattr(st, "text_input", lambda *a, **kw: text_input_value)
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

    captured_ui = _patch_basic_streamlit_ui(
        monkeypatch,
        button_clicks={"_iboard_attendance_ql_co_submit_btn": True},
        selectbox_value="Excused — Sick / Medical",
        checkbox_value=True,
        text_input_value="Doctor note: flu fever",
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
        text_input_value="Highway accident detour",
    )
    monkeypatch.setattr(
        st,
        "radio",
        lambda label, options, **kw: (
            "Excused Tardy" if "Excused Tardy" in options else options[0]
        ),
    )
    monkeypatch.setattr(st, "number_input", lambda *a, **kw: 15)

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
        assert "15 min late" in rows[0].notes
        assert "Highway accident detour" in rows[0].notes
        assert captured_ui["rerun"] == ["rerun"]
        assert "Alice" in isolated_session_state[board_flash_notice_key("mgr_live")]
    finally:
        loop.run_until_complete(engine.dispose())
        loop.close()
