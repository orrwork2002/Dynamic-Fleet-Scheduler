"""Tests for interactive Master Board wiring (`src/ui/master_board.py` and `app.py`)."""

from __future__ import annotations

import ast
from datetime import date
from pathlib import Path
from typing import Any, Self
from unittest.mock import MagicMock

import pytest
import streamlit as st

from src.auth import (
    SESSION_DRIVER_NAME_KEY,
    SESSION_DRIVER_PIN_VERSION_KEY,
    SESSION_MANAGER_EMAIL_KEY,
    SESSION_PASSCODE_VERIFIED_KEY,
    SESSION_PASSCODE_VERSION_KEY,
)
from src.board_actions import BoardEditAction, BoardSlotRef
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
    PENDING_LIVE_EDIT_KEY,
    PENDING_PICKUP_EVENT_KEY,
    board_flash_notice_key,
)
from src.ui.interactive_board import (
    InteractiveBoardPickupEvent,
    InteractiveBoardSaveEvent,
)
from src.ui.master_board import _render_master_schedule_section


class _AttrDict(dict[str, Any]):
    def __getattr__(self, key: str) -> Any:
        try:
            return self[key]
        except KeyError as exc:
            raise AttributeError(key) from exc

    def __setattr__(self, key: str, value: Any) -> None:
        self[key] = value


class _DummyCtx:
    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        return None


@pytest.fixture
def isolated_session_state(monkeypatch: pytest.MonkeyPatch) -> _AttrDict:
    fake_state = _AttrDict()
    monkeypatch.setattr(st, "session_state", fake_state)
    return fake_state


def _make_schedule(week1_start: date = date(2026, 7, 5)) -> ScheduleResult:
    cd = CycleDateConfig(week1_start=week1_start, cycle_length_days=14)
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
            preferred_vehicles=["101"],
            available_weekdays=[0, 1, 2, 3, 4, 5, 6],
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
            preferred_vehicles=["102"],
            available_weekdays=[0, 1, 2, 3, 4, 5, 6],
            two_person_qualified=True,
        ),
    ]
    grid_lookup: dict[tuple[int, str, str], str] = {
        (0, "101", "Morning"): "Alice",
        (0, "101", "Afternoon"): OPEN_SHIFT_LABEL,
        (0, "102", "Morning"): "CALLED OUT: Bob",
        (0, "102", "Morning (Seat 2)"): OPEN_SHIFT_LABEL,
        (1, "101", "Morning"): OPEN_SHIFT_LABEL,
    }
    driver_lookup: dict[tuple[str, int], tuple[str, str]] = {
        ("Alice", 0): ("Morning", "101"),
        ("Bob", 0): ("CALLED OUT (Morning)", "102"),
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


def _patch_master_board_st(
    monkeypatch: pytest.MonkeyPatch,
    *,
    toggle_value: bool = False,
) -> dict[str, list[Any]]:
    captured: dict[str, list[Any]] = {
        "markdown": [],
        "warning": [],
        "success": [],
        "info": [],
        "toggle_calls": [],
    }
    monkeypatch.setattr(
        st,
        "columns",
        lambda spec, **kw: [
            _DummyCtx() for _ in range(spec if isinstance(spec, int) else len(spec))
        ],
    )
    monkeypatch.setattr(st, "radio", lambda label, options, **kw: options[0])
    monkeypatch.setattr(st, "selectbox", lambda label, options, **kw: options[0])
    monkeypatch.setattr(
        st, "markdown", lambda body, **kw: captured["markdown"].append(str(body))
    )
    monkeypatch.setattr(
        st, "warning", lambda msg, **kw: captured["warning"].append(str(msg))
    )
    monkeypatch.setattr(
        st, "success", lambda msg, **kw: captured["success"].append(str(msg))
    )
    monkeypatch.setattr(st, "info", lambda msg, **kw: captured["info"].append(str(msg)))
    monkeypatch.setattr(st, "caption", lambda *a, **kw: None)

    def _fake_toggle(label: str, **kw: Any) -> bool:
        captured["toggle_calls"].append(
            {"label": label, "disabled": kw.get("disabled")}
        )
        return False if kw.get("disabled") else toggle_value

    monkeypatch.setattr(st, "toggle", _fake_toggle)
    return captured


def test_app_py_passes_explicit_board_modes_and_past_schedules_defaults_read_only() -> (
    None
):
    """Runtime + AST seam check: app.py imports cleanly and passes driver_pickup & manager_live_edit; past_schedules_tab stays read_only."""
    import app as app_mod

    assert callable(app_mod.main)
    assert app_mod._render_master_schedule_section is _render_master_schedule_section

    app_src = Path("app.py").read_text(encoding="utf-8")
    tree = ast.parse(app_src)
    board_modes_in_app: list[str] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_render_master_schedule_section"
        ):
            for kw in node.keywords:
                if kw.arg == "board_mode" and isinstance(kw.value, ast.Constant):
                    board_modes_in_app.append(str(kw.value.value))

    assert "driver_pickup" in board_modes_in_app
    assert "manager_live_edit" in board_modes_in_app

    past_src = Path("src/ui/past_schedules_tab.py").read_text(encoding="utf-8")
    past_tree = ast.parse(past_src)
    for node in ast.walk(past_tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_render_master_schedule_section"
        ):
            for kw in node.keywords:
                assert kw.arg != "board_mode" or (
                    isinstance(kw.value, ast.Constant) and kw.value.value == "read_only"
                )


def test_default_read_only_mode_does_not_mount_interactive_component_or_toggle(
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "1234")
    isolated_session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    isolated_session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    isolated_session_state[SESSION_MANAGER_EMAIL_KEY] = "manager@example.com"

    captured = _patch_master_board_st(monkeypatch)
    render_spy = MagicMock(return_value=None)
    monkeypatch.setattr("src.ui.master_board.render_interactive_board", render_spy)

    res = _make_schedule()
    _render_master_schedule_section(res, key_prefix="past_ro")

    render_spy.assert_not_called()
    assert captured["toggle_calls"] == []
    assert any("master-dispatch-table" in html for html in captured["markdown"])


def test_driver_pickup_mode_renders_redacted_payload_and_opens_pickup_dialog(
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    isolated_session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    isolated_session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    isolated_session_state[SESSION_DRIVER_NAME_KEY] = "Alice"
    isolated_session_state[SESSION_DRIVER_PIN_VERSION_KEY] = 1
    isolated_session_state[board_flash_notice_key("drv_live")] = (
        "Submitted Pending pickup!"
    )

    captured = _patch_master_board_st(monkeypatch)
    res = _make_schedule()
    slot = BoardSlotRef(day_idx=1, vehicle_id="101", shift_key="Morning")
    pickup_event = InteractiveBoardPickupEvent(
        event_id=7,
        block_id=res.cycle_dates.week1_start.isoformat(),
        slot=slot,
    )

    seen_payloads: list[dict[str, Any]] = []

    def _fake_render(payload: dict[str, Any], **kw: Any) -> Any:
        seen_payloads.append(payload)
        return pickup_event

    dialog_spy = MagicMock()
    monkeypatch.setattr("src.ui.master_board.render_interactive_board", _fake_render)
    monkeypatch.setattr("src.ui.master_board.open_shift_pickup_dialog", dialog_spy)

    _render_master_schedule_section(
        res,
        key_prefix="drv_live",
        board_mode="driver_pickup",
    )

    assert len(seen_payloads) == 1
    payload = seen_payloads[0]
    assert payload["boardMode"] == "driver_pickup"
    assert "isManager" not in payload
    # D-003: Bob's call-out name must be masked in Driver payload
    assert "CALLED OUT: Bob" not in str(payload)
    assert captured["success"] == ["Submitted Pending pickup!"]
    dialog_spy.assert_called_once()
    assert dialog_spy.call_args.args[1] == slot
    assert PENDING_PICKUP_EVENT_KEY not in isolated_session_state


def test_driver_cannot_escalate_to_manager_live_edit_mode(
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    isolated_session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    isolated_session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    isolated_session_state[SESSION_DRIVER_NAME_KEY] = "Alice"
    isolated_session_state[SESSION_DRIVER_PIN_VERSION_KEY] = 1

    captured = _patch_master_board_st(monkeypatch, toggle_value=True)
    render_spy = MagicMock(return_value=None)
    monkeypatch.setattr("src.ui.master_board.render_interactive_board", render_spy)

    res = _make_schedule()
    _render_master_schedule_section(
        res,
        key_prefix="drv_escalate",
        board_mode="manager_live_edit",
    )

    # Driver must never get manager edit toggle or manager_edit component
    assert captured["toggle_calls"] == []
    render_spy.assert_not_called()


def test_manager_live_edit_supports_stacked_blocks_and_opens_review_dialog(
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "1234")
    isolated_session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    isolated_session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    isolated_session_state[SESSION_MANAGER_EMAIL_KEY] = "manager@example.com"
    isolated_session_state["_published_schedule_sync_token"] = "ver-token-99"

    captured = _patch_master_board_st(monkeypatch, toggle_value=True)
    res_primary = _make_schedule(date(2026, 7, 5))
    res_stacked = _make_schedule(date(2026, 7, 19))
    blocks = [
        (
            res_primary.cycle_dates.week1_start.isoformat(),
            "Primary",
            res_primary,
            True,
        ),
        (
            res_stacked.cycle_dates.week1_start.isoformat(),
            "Stacked",
            res_stacked,
            False,
        ),
    ]

    stacked_edit = BoardEditAction(
        kind="move",
        source=BoardSlotRef(day_idx=0, vehicle_id="101", shift_key="Morning"),
        target=BoardSlotRef(day_idx=1, vehicle_id="101", shift_key="Morning"),
    )
    save_event = InteractiveBoardSaveEvent(
        event_id=12,
        block_id=res_stacked.cycle_dates.week1_start.isoformat(),
        version_token="ver-token-99",
        edits=(stacked_edit,),
    )

    seen_block_ids: list[str] = []
    seen_edit_targets: list[str | None] = []

    def _fake_render(payload: dict[str, Any], **kw: Any) -> Any:
        seen_block_ids.append(str(payload["blockId"]))
        seen_edit_targets.append(payload.get("editTarget"))
        if payload["blockId"] == res_stacked.cycle_dates.week1_start.isoformat():
            return save_event
        return None

    async def _fake_ver_token(*args: Any, **kwargs: Any) -> str:
        return "ver-token-99"

    dialog_spy = MagicMock()
    monkeypatch.setattr("src.ui.master_board.render_interactive_board", _fake_render)
    monkeypatch.setattr("src.ui.master_board.live_edit_review_dialog", dialog_spy)
    monkeypatch.setattr(
        "src.ui.master_board.get_live_schedule_version_token", _fake_ver_token
    )

    def _fake_run_async(coro: Any) -> str:
        coro.close()
        return "ver-token-99"

    monkeypatch.setattr("src.ui.master_board.run_async", _fake_run_async)

    _render_master_schedule_section(
        res_primary,
        published_blocks=blocks,
        key_prefix="mgr_live_stacked",
        board_mode="manager_live_edit",
    )

    assert len(captured["toggle_calls"]) == 1
    assert captured["toggle_calls"][0]["disabled"] is False
    assert seen_block_ids == [
        res_primary.cycle_dates.week1_start.isoformat(),
        res_stacked.cycle_dates.week1_start.isoformat(),
    ]
    assert seen_edit_targets == ["live", "live"]
    dialog_spy.assert_called_once()
    assert (
        dialog_spy.call_args.kwargs["block_id"]
        == res_stacked.cycle_dates.week1_start.isoformat()
    )
    assert PENDING_LIVE_EDIT_KEY not in isolated_session_state


def test_db_read_error_locks_out_live_edit_toggle_and_driver_pickup_dialog(
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "1234")
    isolated_session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    isolated_session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    isolated_session_state[SESSION_MANAGER_EMAIL_KEY] = "manager@example.com"
    isolated_session_state["db_read_error"] = True

    captured = _patch_master_board_st(monkeypatch, toggle_value=True)
    render_spy = MagicMock(return_value=None)
    monkeypatch.setattr("src.ui.master_board.render_interactive_board", render_spy)

    res = _make_schedule()
    _render_master_schedule_section(
        res,
        key_prefix="mgr_degraded",
        board_mode="manager_live_edit",
    )

    assert len(captured["toggle_calls"]) == 1
    assert captured["toggle_calls"][0]["disabled"] is True
    render_spy.assert_not_called()


def test_live_edit_toggle_on_auto_syncs_stale_session_with_notice_before_editing(
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Task 15 (Blocking #2): Toggling Edit Live Schedule ON when PostgreSQL advanced past
    `_published_schedule_sync_token` auto-syncs session state from DB with a refresh notice
    before mounting `manager_edit` on the updated snapshot.
    """
    import asyncio
    from datetime import UTC, datetime, timedelta

    from sqlalchemy.ext.asyncio import (
        AsyncSession,
        async_sessionmaker,
        create_async_engine,
    )

    from src.auth import AuthContext
    from src.board_actions import (
        BoardEditAction,
        BoardSlotRef,
        commit_live_board_edits_db,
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
    from src.models import AssignmentRecord

    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "1234")
    isolated_session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    isolated_session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    isolated_session_state[SESSION_MANAGER_EMAIL_KEY] = "manager@example.com"

    res_v1 = _make_schedule()
    res_v1.assignments = [
        AssignmentRecord(
            day_idx=0,
            week_num=1,
            day_label=res_v1.cycle_dates.day_labels[0][2],
            calendar_date=res_v1.cycle_dates.week1_start.isoformat(),
            vehicle="101",
            shift="Morning",
            driver="Alice",
        )
    ]
    mgr_ctx = AuthContext.manager("manager@example.com", passcode_version=1)
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    session_factory = async_sessionmaker(
        engine, expire_on_commit=False, class_=AsyncSession
    )

    async def _seed_and_advance_live() -> tuple[str, str, ScheduleResult]:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        t1 = datetime(2026, 7, 5, 10, 0, 0, tzinfo=UTC)
        async with session_factory() as db_sess:
            valid_vids = {v.vehicle_id for v in res_v1.fleet}
            db_sess.add(
                SystemConstraintParamsORM.from_domain(res_v1.system_params, row_id=1)
            )
            db_sess.add(CycleDateConfigORM.from_domain(res_v1.cycle_dates, row_id=1))
            db_sess.add(SolverConfigORM.from_domain(res_v1.config, row_id=1))
            for idx, v in enumerate(res_v1.fleet):
                db_sess.add(VehicleSpecORM.from_domain(v, display_order=idx))
            for idx, d in enumerate(res_v1.driver_profiles):
                db_sess.add(
                    DriverProfileORM.from_domain(
                        d, roster_order=idx, valid_vehicle_ids=valid_vids
                    )
                )
            for a_rec in res_v1.assignments:
                db_sess.add(AssignmentRecordORM.from_domain(a_rec))
            db_sess.add(
                ActiveScheduleMetadataORM(
                    id=PRIMARY_ACTIVE_META_ID,
                    status="OPTIMAL",
                    objective_value=0.0,
                    solve_time_seconds=0.1,
                    grid_lookup_serialized={
                        f"{k[0]}|{k[1]}|{k[2]}": v
                        for k, v in res_v1.grid_lookup.items()
                    },
                    driver_lookup_serialized={
                        f"{k[0]}|{k[1]}": [v[0], v[1]]
                        for k, v in res_v1.driver_lookup.items()
                    },
                    saved_at=t1,
                )
            )
            await db_sess.commit()
            v1_tok = await get_live_schedule_version_token(
                auth_context=mgr_ctx, session=db_sess
            )
            assert v1_tok is not None

        # Manager B concurrently moves Alice day 0 -> day 1 in PostgreSQL (V1 -> V2)
        async with session_factory() as sess_b:
            commit_out = await commit_live_board_edits_db(
                [
                    BoardEditAction(
                        kind="move",
                        source=BoardSlotRef(
                            day_idx=0, vehicle_id="101", shift_key="Morning"
                        ),
                        target=BoardSlotRef(
                            day_idx=1, vehicle_id="101", shift_key="Morning"
                        ),
                    )
                ],
                auth_context=mgr_ctx,
                expected_version_token=v1_tok,
                session=sess_b,
            )
            row = await sess_b.get(ActiveScheduleMetadataORM, PRIMARY_ACTIVE_META_ID)
            assert row is not None
            row.saved_at = t1 + timedelta(seconds=45)
            await sess_b.commit()
            v2_tok = await get_live_schedule_version_token(
                auth_context=mgr_ctx, session=sess_b
            )
            assert v2_tok is not None and v2_tok != v1_tok
            return v1_tok, v2_tok, commit_out.updated_result

    loop = asyncio.new_event_loop()
    try:
        v1_token, v2_token, res_v2 = loop.run_until_complete(_seed_and_advance_live())
        isolated_session_state["schedule_result"] = res_v1
        isolated_session_state["_published_schedule_sync_token"] = v1_token

        captured = _patch_master_board_st(monkeypatch, toggle_value=True)
        rerun_spy = MagicMock()
        monkeypatch.setattr(st, "rerun", rerun_spy)

        async def _probe_in_mem(*args: Any, **kwargs: Any) -> str | None:
            async with session_factory() as read_sess:
                return await get_live_schedule_version_token(
                    *args, session=read_sess, **kwargs
                )

        refresh_calls: list[str | None] = []

        def _sync_from_db(
            *,
            auth_context: Any = None,
            published_version_token: str | None = None,
            raise_on_primary_error: bool = False,
        ) -> None:
            _ = (auth_context, raise_on_primary_error)
            refresh_calls.append(published_version_token)
            isolated_session_state["schedule_result"] = res_v2
            isolated_session_state["_published_schedule_sync_token"] = (
                published_version_token or v2_token
            )

        seen_payloads: list[dict[str, Any]] = []

        def _fake_render(payload: dict[str, Any], **_kw: Any) -> Any:
            seen_payloads.append(payload)
            return None

        monkeypatch.setattr(
            "src.ui.master_board.get_live_schedule_version_token", _probe_in_mem
        )
        monkeypatch.setattr("src.ui.master_board.run_async", loop.run_until_complete)
        monkeypatch.setattr(
            "src.ui.master_board.render_interactive_board", _fake_render
        )
        monkeypatch.setattr(
            "src.ui.master_board._refresh_session_cache_from_db",
            _sync_from_db,
            raising=False,
        )

        # Pass 1: Toggle OFF -> ON while stale (V1 vs DB V2) triggers DB sync + rerun without mounting stale V1
        _render_master_schedule_section(
            res_v1,
            key_prefix="mgr_stale_toggle",
            board_mode="manager_live_edit",
        )
        assert refresh_calls == [v2_token]
        assert seen_payloads == []
        assert isolated_session_state["_published_schedule_sync_token"] == v2_token
        rerun_spy.assert_called_once()

        # Pass 2: Rerun mounts manager_edit on the synced V2 schedule with refresh notice
        _render_master_schedule_section(
            isolated_session_state["schedule_result"],
            key_prefix="mgr_stale_toggle",
            board_mode="manager_live_edit",
        )
        assert any(
            "sync" in msg.lower() or "updated" in msg.lower()
            for msg in captured["info"]
        )
        assert len(seen_payloads) == 1
        assert seen_payloads[0]["boardMode"] == "manager_edit"
        assert seen_payloads[0]["versionToken"] == v2_token
    finally:
        loop.run_until_complete(engine.dispose())
        loop.close()


def test_live_edit_concurrent_db_change_after_toggle_on_raises_real_db_conflict(
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Task 15 (Blocking #2 / High #4): Once Edit Live Schedule is ON at snapshot V1, a
    concurrent DB update (V1 -> V2) must NEVER stamp stale V1 with V2 on rerun; submitting
    edits forwards expected_version_token=V1 and real `commit_live_board_edits_db` raises
    `BoardConflictError` with zero partial writes.
    """
    import asyncio
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import (
        AsyncSession,
        async_sessionmaker,
        create_async_engine,
    )

    from src.auth import AuthContext
    from src.board_actions import (
        BoardConflictError,
        BoardEditAction,
        BoardSlotRef,
        commit_live_board_edits_db,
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
    from src.models import AssignmentRecord

    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "1234")
    isolated_session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    isolated_session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    isolated_session_state[SESSION_MANAGER_EMAIL_KEY] = "manager@example.com"

    res_v1 = _make_schedule()
    res_v1.assignments = [
        AssignmentRecord(
            day_idx=0,
            week_num=1,
            day_label=res_v1.cycle_dates.day_labels[0][2],
            calendar_date=res_v1.cycle_dates.week1_start.isoformat(),
            vehicle="101",
            shift="Morning",
            driver="Alice",
        )
    ]
    mgr_ctx = AuthContext.manager("manager@example.com", passcode_version=1)
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    session_factory = async_sessionmaker(
        engine, expire_on_commit=False, class_=AsyncSession
    )

    async def _seed_live_v1() -> tuple[datetime, str]:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        t1 = datetime(2026, 7, 5, 10, 0, 0, tzinfo=UTC)
        async with session_factory() as db_sess:
            valid_vids = {v.vehicle_id for v in res_v1.fleet}
            db_sess.add(
                SystemConstraintParamsORM.from_domain(res_v1.system_params, row_id=1)
            )
            db_sess.add(CycleDateConfigORM.from_domain(res_v1.cycle_dates, row_id=1))
            db_sess.add(SolverConfigORM.from_domain(res_v1.config, row_id=1))
            for idx, v in enumerate(res_v1.fleet):
                db_sess.add(VehicleSpecORM.from_domain(v, display_order=idx))
            for idx, d in enumerate(res_v1.driver_profiles):
                db_sess.add(
                    DriverProfileORM.from_domain(
                        d, roster_order=idx, valid_vehicle_ids=valid_vids
                    )
                )
            for a_rec in res_v1.assignments:
                db_sess.add(AssignmentRecordORM.from_domain(a_rec))
            db_sess.add(
                ActiveScheduleMetadataORM(
                    id=PRIMARY_ACTIVE_META_ID,
                    status="OPTIMAL",
                    objective_value=0.0,
                    solve_time_seconds=0.1,
                    grid_lookup_serialized={
                        f"{k[0]}|{k[1]}|{k[2]}": v
                        for k, v in res_v1.grid_lookup.items()
                    },
                    driver_lookup_serialized={
                        f"{k[0]}|{k[1]}": [v[0], v[1]]
                        for k, v in res_v1.driver_lookup.items()
                    },
                    saved_at=t1,
                )
            )
            await db_sess.commit()
            v1_tok = await get_live_schedule_version_token(
                auth_context=mgr_ctx, session=db_sess
            )
            assert v1_tok is not None
            return t1, v1_tok

    loop = asyncio.new_event_loop()
    try:
        t1, v1_token = loop.run_until_complete(_seed_live_v1())
        isolated_session_state["schedule_result"] = res_v1
        isolated_session_state["_published_schedule_sync_token"] = v1_token

        _patch_master_board_st(monkeypatch, toggle_value=True)
        rerun_spy = MagicMock()
        monkeypatch.setattr(st, "rerun", rerun_spy)

        async def _probe_in_mem(*args: Any, **kwargs: Any) -> str | None:
            async with session_factory() as read_sess:
                return await get_live_schedule_version_token(
                    *args, session=read_sess, **kwargs
                )

        monkeypatch.setattr(
            "src.ui.master_board.get_live_schedule_version_token", _probe_in_mem
        )
        monkeypatch.setattr("src.ui.master_board.run_async", loop.run_until_complete)

        pass1_payloads: list[dict[str, Any]] = []
        monkeypatch.setattr(
            "src.ui.master_board.render_interactive_board",
            lambda payload, **_kw: pass1_payloads.append(payload) or None,
        )

        # Pass 1: Manager A toggles Edit Live Schedule ON when fresh (DB == V1)
        _render_master_schedule_section(
            res_v1,
            key_prefix="mgr_live_race",
            board_mode="manager_live_edit",
        )
        assert len(pass1_payloads) == 1
        assert pass1_payloads[0]["versionToken"] == v1_token
        rerun_spy.assert_not_called()

        # Concurrent DB update by Manager B advances DB from V1 -> V2
        async def _concurrent_write() -> str:
            async with session_factory() as sess_b:
                await commit_live_board_edits_db(
                    [
                        BoardEditAction(
                            kind="move",
                            source=BoardSlotRef(
                                day_idx=0, vehicle_id="101", shift_key="Morning"
                            ),
                            target=BoardSlotRef(
                                day_idx=1, vehicle_id="101", shift_key="Morning"
                            ),
                        )
                    ],
                    auth_context=mgr_ctx,
                    expected_version_token=v1_token,
                    session=sess_b,
                )
                row = await sess_b.get(
                    ActiveScheduleMetadataORM, PRIMARY_ACTIVE_META_ID
                )
                assert row is not None
                row.saved_at = t1 + timedelta(seconds=60)
                await sess_b.commit()
                v2_tok = await get_live_schedule_version_token(
                    auth_context=mgr_ctx, session=sess_b
                )
                assert v2_tok is not None and v2_tok != v1_token
                return v2_tok

        v2_token = loop.run_until_complete(_concurrent_write())

        # Pass 2: Rerun while edit mode is already ON (e.g. saving staged edits from stale V1)
        pass2_payloads: list[dict[str, Any]] = []
        stale_edit = BoardEditAction(
            kind="open",
            target=BoardSlotRef(day_idx=0, vehicle_id="101", shift_key="Morning"),
        )

        def _emit_save(payload: dict[str, Any], **_kw: Any) -> Any:
            pass2_payloads.append(payload)
            return InteractiveBoardSaveEvent(
                event_id=77,
                block_id=str(payload["blockId"]),
                version_token=payload.get("versionToken"),
                edits=(stale_edit,),
            )

        dialog_calls: list[dict[str, Any]] = []

        def _capture_dialog(*args: Any, **kwargs: Any) -> None:
            dialog_calls.append({"args": args, "kwargs": kwargs})

        monkeypatch.setattr("src.ui.master_board.render_interactive_board", _emit_save)
        monkeypatch.setattr(
            "src.ui.master_board.live_edit_review_dialog", _capture_dialog
        )

        _render_master_schedule_section(
            res_v1,
            key_prefix="mgr_live_race",
            board_mode="manager_live_edit",
        )

        # Must preserve V1 snapshot token (never stamped with V2!)
        assert len(pass2_payloads) == 1
        assert pass2_payloads[0]["versionToken"] == v1_token
        assert len(dialog_calls) == 1
        forwarded_token = dialog_calls[0]["kwargs"]["expected_version_token"]
        assert forwarded_token == v1_token
        assert forwarded_token != v2_token

        # Real DB commit with the forwarded token fails closed with BoardConflictError and zero writes
        async def _attempt_stale_commit_and_verify() -> None:
            async with session_factory() as tx_sess:
                with pytest.raises(BoardConflictError):
                    await commit_live_board_edits_db(
                        [stale_edit],
                        block_id=res_v1.cycle_dates.week1_start.isoformat(),
                        auth_context=mgr_ctx,
                        expected_version_token=forwarded_token,
                        session=tx_sess,
                    )
            async with session_factory() as verify_sess:
                a_rows = (
                    (await verify_sess.execute(select(AssignmentRecordORM)))
                    .scalars()
                    .all()
                )
                assert [(a.day_idx, a.vehicle, a.shift, a.driver) for a in a_rows] == [
                    (1, "101", "Morning", "Alice")
                ]

        loop.run_until_complete(_attempt_stale_commit_and_verify())
    finally:
        loop.run_until_complete(engine.dispose())
        loop.close()


def test_draft_sandbox_never_steals_live_master_board_flash_notice(
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Task 17 (High #2): Rendering Draft Sandbox (`key_prefix="draft_sandbox"`) before Live
    Master Board (`key_prefix="mgr_master"`) must never steal Live Master Board confirmation
    banners, and dialogs opened from `mgr_master` must target `mgr_master` (not `mgr_master_dlg_0`).
    """
    from datetime import UTC, datetime

    from src.board_actions import BoardCommitResult, apply_board_edits
    from src.ui.board_dialogs import _render_live_edit_review_body

    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "1234")
    isolated_session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    isolated_session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    isolated_session_state[SESSION_MANAGER_EMAIL_KEY] = "manager@example.com"
    isolated_session_state["_published_schedule_sync_token"] = "ver-token-1"

    res = _make_schedule()
    edit = BoardEditAction(
        kind="move",
        source=BoardSlotRef(day_idx=0, vehicle_id="101", shift_key="Morning"),
        target=BoardSlotRef(day_idx=1, vehicle_id="101", shift_key="Morning"),
    )

    # 1. Verify _render_master_schedule_section triggers live_edit_review_dialog, then execute the
    #    real dialog body with the exact kwargs forwarded by master_board.py.
    captured_dialog_kwargs: list[dict[str, Any]] = []
    save_event = InteractiveBoardSaveEvent(
        event_id=55,
        block_id=res.cycle_dates.week1_start.isoformat(),
        version_token="ver-token-1",
        edits=(edit,),
    )

    _patch_master_board_st(monkeypatch, toggle_value=True)
    monkeypatch.setattr(
        "src.ui.master_board.render_interactive_board", lambda *_a, **_kw: save_event
    )

    async def _fake_ver_tok(*_a: Any, **_kw: Any) -> str:
        return "ver-token-1"

    monkeypatch.setattr(
        "src.ui.master_board.get_live_schedule_version_token", _fake_ver_tok
    )
    monkeypatch.setattr(
        "src.ui.master_board.run_async",
        lambda coro: (coro.close(), "ver-token-1")[1],
    )
    monkeypatch.setattr(
        "src.ui.master_board.live_edit_review_dialog",
        lambda *_a, **kw: captured_dialog_kwargs.append(kw),
    )

    _render_master_schedule_section(
        res,
        key_prefix="mgr_master",
        board_mode="manager_live_edit",
    )
    assert len(captured_dialog_kwargs) == 1
    dlg_kwargs = captured_dialog_kwargs[0]
    assert dlg_kwargs["key_prefix"] == "mgr_master_dlg_0"
    assert dlg_kwargs["flash_notice_target"] == "mgr_master"

    # 2. Confirm the live edit inside the real dialog body (writes the flash notice).
    applied = apply_board_edits(res, [edit])
    fake_commit_result = BoardCommitResult(
        updated_result=applied.updated_result,
        diff_report=applied.diff_report,
        affected_drivers=applied.affected_drivers,
        warnings=applied.warnings,
        saved_at=datetime(2026, 7, 5, 12, 0, tzinfo=UTC),
        version_token="ver-token-2",
    )

    async def _fake_commit(*_a: Any, **_kw: Any) -> BoardCommitResult:
        return fake_commit_result

    monkeypatch.setattr("src.ui.board_dialogs.commit_live_board_edits_db", _fake_commit)
    monkeypatch.setattr(
        "src.ui.board_dialogs.run_async",
        lambda coro: (coro.close(), fake_commit_result)[1],
    )
    monkeypatch.setattr(
        "src.ui.board_dialogs._sync_session_schedule_from_db", lambda **_kw: None
    )
    monkeypatch.setattr(st, "dataframe", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "checkbox", lambda *_a, **_kw: False)
    monkeypatch.setattr(
        st,
        "button",
        lambda _lbl, **kw: (
            kw.get("key") == f"{dlg_kwargs['key_prefix']}_live_confirm_btn"
        ),
    )
    monkeypatch.setattr(st, "rerun", lambda: None)

    _render_live_edit_review_body(
        res,
        (edit,),
        **dlg_kwargs,
    )

    # 3. Simulate Streamlit rerun executing tab_draft BEFORE tab_master (app.py tab order)
    monkeypatch.setattr(
        "src.ui.master_board.render_interactive_board", lambda *_a, **_kw: None
    )
    captured_draft = _patch_master_board_st(monkeypatch, toggle_value=False)
    _render_master_schedule_section(
        res,
        key_prefix="draft_sandbox",
        board_mode="manager_draft_edit",
        version_token="2026-07-05T10:00:00+00:00",
    )

    captured_live = _patch_master_board_st(monkeypatch, toggle_value=False)
    _render_master_schedule_section(
        res,
        key_prefix="mgr_master",
        board_mode="manager_live_edit",
    )

    assert captured_draft["success"] == []
    assert len(captured_live["success"]) == 1
    assert "live schedule change" in str(captured_live["success"][0]).lower()


def test_dismissing_live_edit_dialog_via_escape_does_not_reopen_on_unrelated_rerun(
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Task 19 (High #3): Dismissing `live_edit_review_dialog` via `×`/Escape (without clicking
    Cancel) must never leave `PENDING_LIVE_EDIT_KEY` stuck or reopen the modal on unrelated reruns.
    """
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "1234")
    isolated_session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    isolated_session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    isolated_session_state[SESSION_MANAGER_EMAIL_KEY] = "manager@example.com"
    isolated_session_state["_published_schedule_sync_token"] = "ver-token-1"

    res = _make_schedule()
    edit = BoardEditAction(
        kind="move",
        source=BoardSlotRef(day_idx=0, vehicle_id="101", shift_key="Morning"),
        target=BoardSlotRef(day_idx=1, vehicle_id="101", shift_key="Morning"),
    )
    save_event = InteractiveBoardSaveEvent(
        event_id=81,
        block_id=res.cycle_dates.week1_start.isoformat(),
        version_token="ver-token-1",
        edits=(edit,),
    )

    _patch_master_board_st(monkeypatch, toggle_value=True)
    dialog_spy = MagicMock()
    monkeypatch.setattr("src.ui.master_board.live_edit_review_dialog", dialog_spy)
    monkeypatch.setattr(
        "src.ui.master_board.run_async",
        lambda coro: (coro.close(), "ver-token-1")[1],
    )

    # Pass 1: Fresh save event opens live_edit_review_dialog once
    monkeypatch.setattr(
        "src.ui.master_board.render_interactive_board", lambda *_a, **_kw: save_event
    )
    _render_master_schedule_section(
        res,
        key_prefix="mgr_escape",
        board_mode="manager_live_edit",
    )
    assert dialog_spy.call_count == 1
    assert PENDING_LIVE_EDIT_KEY not in isolated_session_state

    # Pass 2: Manager dismissed via ×/Escape and clicks unrelated widget (component returns None)
    dialog_spy.reset_mock()
    monkeypatch.setattr(
        "src.ui.master_board.render_interactive_board", lambda *_a, **_kw: None
    )
    _render_master_schedule_section(
        res,
        key_prefix="mgr_escape",
        board_mode="manager_live_edit",
    )
    dialog_spy.assert_not_called()


def test_pickup_dialog_dismissal_and_pin_unlock_resume_lifecycle(
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Task 19 (High #3): Verified Drivers never retain `PENDING_PICKUP_EVENT_KEY` after open;
    unverified Drivers retain it only while inside the PIN gate so PIN unlock resumes the
    modal once, while `×`/Escape dismissal (before or after unlock) never reopens on rerun.
    """
    res = _make_schedule()
    slot = BoardSlotRef(day_idx=1, vehicle_id="101", shift_key="Morning")
    pickup_event = InteractiveBoardPickupEvent(
        event_id=91,
        block_id=res.cycle_dates.week1_start.isoformat(),
        slot=slot,
    )

    _patch_master_board_st(monkeypatch)
    dialog_spy = MagicMock()
    monkeypatch.setattr("src.ui.master_board.open_shift_pickup_dialog", dialog_spy)

    # Part A: Verified Driver taps open shift -> opens once, does not stick, never reopens on rerun
    isolated_session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    isolated_session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    isolated_session_state[SESSION_DRIVER_NAME_KEY] = "Alice"
    isolated_session_state[SESSION_DRIVER_PIN_VERSION_KEY] = 1

    monkeypatch.setattr(
        "src.ui.master_board.render_interactive_board", lambda *_a, **_kw: pickup_event
    )
    _render_master_schedule_section(
        res, key_prefix="drv_escape_a", board_mode="driver_pickup"
    )
    assert dialog_spy.call_count == 1
    assert PENDING_PICKUP_EVENT_KEY not in isolated_session_state

    dialog_spy.reset_mock()
    monkeypatch.setattr(
        "src.ui.master_board.render_interactive_board", lambda *_a, **_kw: None
    )
    _render_master_schedule_section(
        res, key_prefix="drv_escape_a", board_mode="driver_pickup"
    )
    dialog_spy.assert_not_called()

    # Part B: Unverified Driver taps open shift -> PIN gate persists pending -> PIN unlock resumes once -> rerun stays closed
    isolated_session_state.pop(SESSION_DRIVER_NAME_KEY, None)
    isolated_session_state.pop(SESSION_DRIVER_PIN_VERSION_KEY, None)
    dialog_spy.reset_mock()
    monkeypatch.setattr(
        "src.ui.master_board.render_interactive_board", lambda *_a, **_kw: pickup_event
    )
    _render_master_schedule_section(
        res, key_prefix="drv_escape_b", board_mode="driver_pickup"
    )
    assert dialog_spy.call_count == 1
    assert PENDING_PICKUP_EVENT_KEY in isolated_session_state

    # Driver unlocks PIN and Streamlit reruns (component deduplicates event_id -> returns None)
    isolated_session_state[SESSION_DRIVER_NAME_KEY] = "Alice"
    isolated_session_state[SESSION_DRIVER_PIN_VERSION_KEY] = 1
    dialog_spy.reset_mock()
    monkeypatch.setattr(
        "src.ui.master_board.render_interactive_board", lambda *_a, **_kw: None
    )
    _render_master_schedule_section(
        res, key_prefix="drv_escape_b", board_mode="driver_pickup"
    )
    assert dialog_spy.call_count == 1
    assert dialog_spy.call_args.args[1] == slot
    assert PENDING_PICKUP_EVENT_KEY not in isolated_session_state

    # Driver dismisses resumed modal with ×/Escape and triggers unrelated rerun -> stays closed
    dialog_spy.reset_mock()
    _render_master_schedule_section(
        res, key_prefix="drv_escape_b", board_mode="driver_pickup"
    )
    dialog_spy.assert_not_called()

    # Part C: Unverified Driver dismisses PIN gate with ×/Escape without unlocking PIN -> stays closed
    isolated_session_state.pop(SESSION_DRIVER_NAME_KEY, None)
    isolated_session_state.pop(SESSION_DRIVER_PIN_VERSION_KEY, None)
    dialog_spy.reset_mock()
    monkeypatch.setattr(
        "src.ui.master_board.render_interactive_board", lambda *_a, **_kw: pickup_event
    )
    _render_master_schedule_section(
        res, key_prefix="drv_escape_c", board_mode="driver_pickup"
    )
    assert dialog_spy.call_count == 1

    dialog_spy.reset_mock()
    monkeypatch.setattr(
        "src.ui.master_board.render_interactive_board", lambda *_a, **_kw: None
    )
    _render_master_schedule_section(
        res, key_prefix="drv_escape_c", board_mode="driver_pickup"
    )
    dialog_spy.assert_not_called()
    assert PENDING_PICKUP_EVENT_KEY not in isolated_session_state


def test_stacked_blocks_enforce_single_dialog_and_prefer_fresh_block2_event(
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Task 19 (High #3): With multiple stacked blocks rendered, a stale pending modal on Block 1
    plus a fresh event on Block 2 must invoke `@st.dialog` strictly ONCE (for Block 2), preventing
    `StreamlitAPIException: Only one dialog is allowed to be opened at the same time`.
    """
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "1234")
    res_b1 = _make_schedule(date(2026, 7, 5))
    res_b2 = _make_schedule(date(2026, 7, 19))
    b1_id = res_b1.cycle_dates.week1_start.isoformat()
    b2_id = res_b2.cycle_dates.week1_start.isoformat()
    blocks = [
        (b1_id, "Primary", res_b1, True),
        (b2_id, "Stacked", res_b2, False),
    ]

    # 1. Manager Live Edit: stale PENDING_LIVE_EDIT_KEY on Block 1 + fresh save on Block 2
    isolated_session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    isolated_session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    isolated_session_state[SESSION_MANAGER_EMAIL_KEY] = "manager@example.com"
    isolated_session_state["_published_schedule_sync_token"] = "ver-token-1"
    b1_edit = BoardEditAction(
        kind="open",
        target=BoardSlotRef(day_idx=0, vehicle_id="101", shift_key="Morning"),
    )
    b2_edit = BoardEditAction(
        kind="move",
        source=BoardSlotRef(day_idx=0, vehicle_id="101", shift_key="Morning"),
        target=BoardSlotRef(day_idx=1, vehicle_id="101", shift_key="Morning"),
    )
    isolated_session_state[PENDING_LIVE_EDIT_KEY] = {
        "block_id": b1_id,
        "edits": (b1_edit,),
        "version_token": "ver-token-1",
    }
    b2_save_event = InteractiveBoardSaveEvent(
        event_id=101,
        block_id=b2_id,
        version_token="ver-token-1",
        edits=(b2_edit,),
    )

    _patch_master_board_st(monkeypatch, toggle_value=True)
    live_dialog_spy = MagicMock()
    monkeypatch.setattr("src.ui.master_board.live_edit_review_dialog", live_dialog_spy)
    monkeypatch.setattr(
        "src.ui.master_board.run_async",
        lambda coro: (coro.close(), "ver-token-1")[1],
    )
    monkeypatch.setattr(
        "src.ui.master_board.render_interactive_board",
        lambda payload, **_kw: b2_save_event if payload["blockId"] == b2_id else None,
    )

    _render_master_schedule_section(
        res_b1,
        published_blocks=blocks,
        key_prefix="mgr_stacked_guard",
        board_mode="manager_live_edit",
    )
    assert live_dialog_spy.call_count == 1
    assert live_dialog_spy.call_args.kwargs["block_id"] == b2_id
    assert PENDING_LIVE_EDIT_KEY not in isolated_session_state

    # 2. Driver Pickup: stale PENDING_PICKUP_EVENT_KEY on Block 1 + fresh pickup tap on Block 2
    isolated_session_state.pop(SESSION_MANAGER_EMAIL_KEY, None)
    isolated_session_state[SESSION_DRIVER_NAME_KEY] = "Alice"
    isolated_session_state[SESSION_DRIVER_PIN_VERSION_KEY] = 1
    b1_slot = BoardSlotRef(day_idx=0, vehicle_id="101", shift_key="Afternoon")
    b2_slot = BoardSlotRef(day_idx=1, vehicle_id="101", shift_key="Morning")
    isolated_session_state[PENDING_PICKUP_EVENT_KEY] = {
        "block_id": b1_id,
        "slot": b1_slot,
        "awaiting_pin": True,
    }
    b2_pickup_event = InteractiveBoardPickupEvent(
        event_id=102,
        block_id=b2_id,
        slot=b2_slot,
    )

    pickup_dialog_spy = MagicMock()
    monkeypatch.setattr(
        "src.ui.master_board.open_shift_pickup_dialog", pickup_dialog_spy
    )
    monkeypatch.setattr(
        "src.ui.master_board.render_interactive_board",
        lambda payload, **_kw: b2_pickup_event if payload["blockId"] == b2_id else None,
    )

    _render_master_schedule_section(
        res_b1,
        published_blocks=blocks,
        key_prefix="drv_stacked_guard",
        board_mode="driver_pickup",
    )
    assert pickup_dialog_spy.call_count == 1
    assert pickup_dialog_spy.call_args.args[1] == b2_slot
    assert PENDING_PICKUP_EVENT_KEY not in isolated_session_state


def test_master_board_emits_explicit_edit_target_for_draft_and_live(
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 21: master_board passes editTarget='draft' for Draft Sandbox and 'live' for Live Edit."""
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "1234")
    isolated_session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    isolated_session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    isolated_session_state[SESSION_MANAGER_EMAIL_KEY] = "manager@example.com"
    isolated_session_state["_published_schedule_sync_token"] = "ver-token-1"

    res = _make_schedule(date(2026, 7, 5))
    _patch_master_board_st(monkeypatch, toggle_value=True)
    monkeypatch.setattr(
        "src.ui.master_board.run_async",
        lambda coro: (coro.close(), "ver-token-1")[1],
    )

    captured_targets: list[tuple[str, str | None, bool]] = []

    def _capture_render(payload: dict[str, Any], **kw: Any) -> None:
        captured_targets.append(
            (
                str(payload.get("boardMode")),
                payload.get("editTarget"),
                bool(payload.get("isPrimary")),
            )
        )

    monkeypatch.setattr("src.ui.master_board.render_interactive_board", _capture_render)

    _render_master_schedule_section(
        res,
        key_prefix="draft_target_check",
        is_manager=True,
        board_mode="manager_draft_edit",
        version_token="draft-tok-1",
    )
    _render_master_schedule_section(
        res,
        key_prefix="live_target_check",
        is_manager=True,
        board_mode="manager_live_edit",
    )

    assert captured_targets == [
        ("manager_edit", "draft", True),
        ("manager_edit", "live", True),
    ]


def test_manager_live_edit_off_renders_interactive_board_with_quick_log_and_dispatches_dialog(
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A6: Manager Live Master Board with Edit Mode OFF mounts `read_only` with `canQuickLogAttendance=True`."""
    import src.ui.master_board as mb_mod
    from src.ui.interactive_board import InteractiveBoardAttendanceEvent

    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "1234")
    isolated_session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    isolated_session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    isolated_session_state[SESSION_MANAGER_EMAIL_KEY] = "manager@example.com"

    res = _make_schedule(date(2026, 7, 5))
    att_event = InteractiveBoardAttendanceEvent(
        event_id=701,
        block_id=res.cycle_dates.week1_start.isoformat(),
        action="callout",
        slot=BoardSlotRef(day_idx=0, vehicle_id="101", shift_key="Morning"),
        driver_name="Alice",
        iso_date="2026-07-05",
        shift="Morning",
    )

    _patch_master_board_st(monkeypatch, toggle_value=False)
    seen_payloads: list[dict[str, Any]] = []

    def _fake_render(payload: dict[str, Any], **_kw: Any) -> Any:
        seen_payloads.append(payload)
        return att_event

    dialog_spy = MagicMock()
    monkeypatch.setattr(mb_mod, "render_interactive_board", _fake_render)
    assert hasattr(mb_mod, "attendance_quick_log_dialog"), (
        "master_board must import attendance_quick_log_dialog"
    )
    monkeypatch.setattr(mb_mod, "attendance_quick_log_dialog", dialog_spy)

    _render_master_schedule_section(
        res,
        key_prefix="mgr_live_ro",
        board_mode="manager_live_edit",
    )

    assert len(seen_payloads) == 1
    assert seen_payloads[0]["boardMode"] == "read_only"
    assert seen_payloads[0]["canQuickLogAttendance"] is True
    dialog_spy.assert_called_once()
    assert dialog_spy.call_args.args[1] == att_event


def test_stacked_live_blocks_single_dialog_guard_for_attendance_and_past_stays_readonly(
    isolated_session_state: _AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A6/A9: Stacked Live blocks enforce single-dialog guard; Draft/Driver/Past keep `canQuickLogAttendance=False`."""
    import src.ui.master_board as mb_mod
    from src.ui.interactive_board import InteractiveBoardAttendanceEvent

    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "1234")
    isolated_session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    isolated_session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    isolated_session_state[SESSION_MANAGER_EMAIL_KEY] = "manager@example.com"

    res_b1 = _make_schedule(date(2026, 7, 5))
    res_b2 = _make_schedule(date(2026, 7, 19))
    b1_id = res_b1.cycle_dates.week1_start.isoformat()
    b2_id = res_b2.cycle_dates.week1_start.isoformat()
    blocks = [(b1_id, "Primary", res_b1, True), (b2_id, "Stacked", res_b2, False)]

    ev1 = InteractiveBoardAttendanceEvent(
        event_id=801,
        block_id=b1_id,
        action="callout",
        slot=BoardSlotRef(day_idx=0, vehicle_id="101", shift_key="Morning"),
        driver_name="Alice",
        iso_date="2026-07-05",
        shift="Morning",
    )
    ev2 = InteractiveBoardAttendanceEvent(
        event_id=802,
        block_id=b2_id,
        action="tardy",
        slot=BoardSlotRef(day_idx=0, vehicle_id="101", shift_key="Morning"),
        driver_name="Alice",
        iso_date="2026-07-19",
        shift="Morning",
    )

    _patch_master_board_st(monkeypatch, toggle_value=False)
    seen_flags: list[tuple[str, bool]] = []

    def _fake_render(payload: dict[str, Any], **_kw: Any) -> Any:
        seen_flags.append(
            (str(payload["blockId"]), bool(payload.get("canQuickLogAttendance")))
        )
        return ev1 if payload["blockId"] == b1_id else ev2

    dialog_spy = MagicMock()
    monkeypatch.setattr(mb_mod, "render_interactive_board", _fake_render)
    assert hasattr(mb_mod, "attendance_quick_log_dialog"), (
        "master_board must import attendance_quick_log_dialog"
    )
    monkeypatch.setattr(mb_mod, "attendance_quick_log_dialog", dialog_spy)

    _render_master_schedule_section(
        res_b1,
        published_blocks=blocks,
        key_prefix="mgr_stacked_att",
        board_mode="manager_live_edit",
    )

    assert seen_flags == [(b1_id, True), (b2_id, True)]
    # Single-dialog guard: at most one dialog per Streamlit rerun even if two blocks emitted events
    assert dialog_spy.call_count == 1

    # Draft Sandbox must NEVER enable canQuickLogAttendance
    draft_flags: list[bool] = []
    monkeypatch.setattr(
        mb_mod,
        "render_interactive_board",
        lambda payload, **_kw: (
            draft_flags.append(bool(payload.get("canQuickLogAttendance"))),
            None,
        )[1],
    )
    _render_master_schedule_section(
        res_b1,
        key_prefix="mgr_draft_no_ql",
        board_mode="manager_draft_edit",
        version_token="draft-tok-1",
    )
    assert draft_flags == [False]

    # Past Schedules (default read_only) never mounts interactive component
    past_spy = MagicMock(return_value=None)
    monkeypatch.setattr(mb_mod, "render_interactive_board", past_spy)
    _render_master_schedule_section(res_b1, key_prefix="past_no_ql")
    past_spy.assert_not_called()
