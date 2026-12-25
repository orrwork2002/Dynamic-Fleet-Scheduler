"""Unit & UI regression tests for Control Panel stacking, clamping, continuity & RBAC (Task 18)."""

from __future__ import annotations

from copy import deepcopy
from datetime import date
from typing import Any, Self

import pandas as pd
import pytest

from src import schedule_manager as sm
from src.auth import AuthContext
from src.models import (
    CycleDateConfig,
    DriverProfile,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
)
from src.ui import control_panel_tab as cp_mod


class _DummyCtx:
    """No-op context manager standing in for Streamlit columns/containers."""

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> bool:
        return False


class _FakeSessionState(dict[str, Any]):
    """Dict with attribute access mirroring `st.session_state`."""

    def __getattr__(self, key: str) -> Any:
        try:
            return self[key]
        except KeyError as exc:
            raise AttributeError(key) from exc

    def __setattr__(self, key: str, value: Any) -> None:
        self[key] = value


class _FakeColumnConfig:
    @staticmethod
    def SelectboxColumn(label: str, **kwargs: Any) -> dict[str, Any]:
        return {"type": "selectbox", "label": label, **kwargs}

    @staticmethod
    def NumberColumn(label: str, **kwargs: Any) -> dict[str, Any]:
        return {"type": "number", "label": label, **kwargs}

    @staticmethod
    def CheckboxColumn(label: str, **kwargs: Any) -> dict[str, Any]:
        return {"type": "checkbox", "label": label, **kwargs}


class _FakeStreamlit:
    """Minimal Streamlit stub scoped strictly to a single test via monkeypatch."""

    column_config = _FakeColumnConfig

    def __init__(
        self,
        session_state: _FakeSessionState,
        *,
        picked_start_date: date | None = None,
        button_clicks: dict[str, bool] | None = None,
        edited_drivers_override: pd.DataFrame | None = None,
    ) -> None:
        self.session_state = session_state
        self.picked_start_date = picked_start_date
        self.button_clicks = button_clicks or {}
        self.edited_drivers_override = edited_drivers_override
        self.errors: list[str] = []
        self.warnings: list[str] = []
        self.successes: list[str] = []
        self.infos: list[str] = []
        self.rerun_count = 0
        self.data_editor_calls: dict[str, dict[str, Any]] = {}
        self.button_calls: list[dict[str, Any]] = []

    def info(self, msg: str, **_kwargs: Any) -> None:
        self.infos.append(msg)

    def warning(self, msg: str, **_kwargs: Any) -> None:
        self.warnings.append(msg)

    def error(self, msg: str, **_kwargs: Any) -> None:
        self.errors.append(msg)

    def success(self, msg: str, **_kwargs: Any) -> None:
        self.successes.append(msg)

    def subheader(self, _msg: str, **_kwargs: Any) -> None:
        pass

    def caption(self, _msg: str, **_kwargs: Any) -> None:
        pass

    def columns(self, spec: Any) -> list[_DummyCtx]:
        count = spec if isinstance(spec, int) else len(spec)
        return [_DummyCtx() for _ in range(count)]

    def date_input(self, _label: str, value: date, **_kwargs: Any) -> date:
        return self.picked_start_date if self.picked_start_date is not None else value

    def number_input(self, _label: str, value: int = 0, **_kwargs: Any) -> int:
        return int(value)

    def data_editor(self, df: pd.DataFrame, **kwargs: Any) -> pd.DataFrame:
        key = str(kwargs.get("key", ""))
        self.data_editor_calls[key] = {
            "df": df.copy(),
            "column_config": kwargs.get("column_config", {}),
            "disabled": kwargs.get("disabled", []),
        }
        if key == "cp_drivers_editor" and self.edited_drivers_override is not None:
            return self.edited_drivers_override.copy()
        return df.copy()

    def button(self, label: str, **kwargs: Any) -> bool:
        disabled = bool(kwargs.get("disabled", False))
        self.button_calls.append({"label": label, "disabled": disabled})
        if disabled:
            return False
        for pattern, clicked in self.button_clicks.items():
            if pattern in label:
                return clicked
        return False

    def rerun(self) -> None:
        self.rerun_count += 1


def _build_fixture_state(
    week1_start: date = date(2026, 10, 25),
) -> tuple[_FakeSessionState, ScheduleResult]:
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
            avail_days_per_wk=3,
            min_wkly=2,
            max_wkly=3,
            target_2wk=6,
            target_w1=3,
            target_w2=3,
            available_weekdays=[0, 1, 2],
            two_person_qualified=True,
        ),
        DriverProfile(
            name="Bob",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=5,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            available_weekdays=[0, 1, 2, 3, 4],
            two_person_qualified=False,
        ),
    ]
    res = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.1,
        fleet=fleet,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        driver_profiles=drivers,
        assignments=[],
        grid_lookup={},
        driver_lookup={
            ("Alice", 0): ("Morning", "101"),
            ("Alice", 1): ("CALLED OUT (Morning)", "101"),
            ("Alice", 2): ("CALLED OUT: Alice", "101"),
            ("Alice", 7): ("Morning", "101"),
            ("Bob", 0): ("Afternoon", "102"),
        },
        config=SolverConfig(),
    )
    state = _FakeSessionState(
        schedule_result=res,
        cycle_dates=cd,
        fleet=fleet,
        drivers=drivers,
        system_params=SystemConstraintParams(),
        config=SolverConfig(),
    )
    return state, res


@pytest.mark.parametrize(
    ("role_name", "auth_ctx"),
    [
        ("unauthenticated", AuthContext.unauthenticated()),
        (
            "driver_no_pin",
            AuthContext.driver(
                passcode_version=1, driver_name="Alice", driver_pin_verified=False
            ),
        ),
        (
            "driver_with_pin",
            AuthContext.driver(
                passcode_version=1,
                driver_name="Alice",
                driver_pin_verified=True,
                driver_pin_version=1,
            ),
        ),
    ],
)
def test_control_panel_denied_for_non_managers(
    monkeypatch: pytest.MonkeyPatch,
    role_name: str,
    auth_ctx: AuthContext,
) -> None:
    """Unauthenticated and Driver sessions must be blocked from rendering or mutating Control Panel."""
    state, _ = _build_fixture_state()
    fake_st = _FakeStreamlit(state)
    monkeypatch.setattr(cp_mod, "st", fake_st)
    monkeypatch.setattr(cp_mod, "get_current_auth_context", lambda: auth_ctx)

    cards_called = 0

    def _forbid_card(**_kwargs: Any) -> None:
        nonlocal cards_called
        cards_called += 1

    monkeypatch.setattr(cp_mod, "_render_published_blocks_manager_card", _forbid_card)
    monkeypatch.setattr(
        cp_mod, "_render_driver_roster_add_remove_email_manager", _forbid_card
    )

    cp_mod._render_control_panel_tab()

    assert len(fake_st.errors) == 1, f"Expected error for {role_name}"
    assert "Manager access required" in fake_st.errors[0]
    assert cards_called == 0
    assert fake_st.data_editor_calls == {}


def test_control_panel_manager_allowed_excludes_called_out_and_dedupes_email_map(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dispatch Manager can render Control Panel; called-out entries are excluded and email map is read once."""
    state, _ = _build_fixture_state()
    fake_st = _FakeStreamlit(state)
    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)

    monkeypatch.setattr(cp_mod, "st", fake_st)
    monkeypatch.setattr(cp_mod, "get_current_auth_context", lambda: mgr_ctx)
    monkeypatch.setattr(
        cp_mod, "_render_published_blocks_manager_card", lambda **_k: None
    )
    monkeypatch.setattr(
        cp_mod, "_render_driver_roster_add_remove_email_manager", lambda **_k: None
    )

    email_map_calls = 0

    def _fake_email_map() -> dict[str, str]:
        nonlocal email_map_calls
        email_map_calls += 1
        return {"Alice": "alice@example.com", "Bob": "bob@example.com"}

    monkeypatch.setattr(cp_mod, "_get_driver_email_map", _fake_email_map)

    cp_mod._render_control_panel_tab()

    assert fake_st.errors == []
    assert email_map_calls == 1

    drv_editor = fake_st.data_editor_calls["cp_drivers_editor"]
    shift_col = drv_editor["column_config"]["Shift Type"]
    assert shift_col["type"] == "selectbox"
    assert shift_col["options"] == ["Morning", "Afternoon"]
    assert shift_col["required"] is True

    df = drv_editor["df"]
    alice_row = df[df["Driver Name"] == "Alice"].iloc[0]
    # Day 0 worked, Day 1 & 2 called out (excluded), Day 7 worked -> W1=1, W2=1, Total=2
    assert int(alice_row["W1 Actual"]) == 1
    assert int(alice_row["W2 Actual"]) == 1
    assert int(alice_row["Total Actual"]) == 2


def test_clamp_weekly_bounds_unit() -> None:
    """Clamping enforces 0 <= min_wkly <= max_wkly <= available_days_count."""
    assert cp_mod._clamp_weekly_bounds(5, 7, 3) == (3, 3)
    assert cp_mod._clamp_weekly_bounds(4, 2, 5) == (2, 2)
    assert cp_mod._clamp_weekly_bounds(-1, 4, 5) == (0, 4)
    assert cp_mod._clamp_weekly_bounds(2, 5, 0) == (0, 0)


def test_control_panel_save_clamps_bounds_and_saves_id5_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Clicking Save clamps min_wkly/max_wkly to available weekdays and performs exactly 1 id=5 DB write."""
    state, _ = _build_fixture_state()
    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)

    edited_drivers_df = pd.DataFrame(
        [
            {
                "Driver Name": "Alice",
                "Email Address": "alice.new@example.com",
                "Shift Type": "Morning",
                "Status": "Active",
                "2-Person Qualified 👥": True,
                "Priority Boost ⭐": False,
                "Last 30d Shifts": 10,
                "Avail Days/Wk": 3,
                "Available Weekdays": "Sun, Mon, Tue",
                "Min Wkly": 6,  # Exceeds 3 available days
                "Max Wkly": 7,  # Exceeds 3 available days
                "2-Wk Target": 6,
                "W1 Target": 3,
                "W2 Target": 3,
            },
            {
                "Driver Name": "Bob",
                "Email Address": "bob@example.com",
                "Shift Type": "Afternoon",
                "Status": "Active",
                "2-Person Qualified 👥": False,
                "Priority Boost ⭐": False,
                "Last 30d Shifts": 12,
                "Avail Days/Wk": 5,
                "Available Weekdays": "Sun, Mon, Tue, Wed, Thu",
                "Min Wkly": 6,  # Exceeds Max Wkly (4)
                "Max Wkly": 4,
                "2-Wk Target": 8,
                "W1 Target": 4,
                "W2 Target": 4,
            },
        ]
    )

    fake_st = _FakeStreamlit(
        state,
        button_clicks={"Save Control Panel Changes": True},
        edited_drivers_override=edited_drivers_df,
    )
    monkeypatch.setattr(cp_mod, "st", fake_st)
    monkeypatch.setattr(cp_mod, "get_current_auth_context", lambda: mgr_ctx)
    monkeypatch.setattr(
        cp_mod, "_render_published_blocks_manager_card", lambda **_k: None
    )
    monkeypatch.setattr(
        cp_mod, "_render_driver_roster_add_remove_email_manager", lambda **_k: None
    )
    monkeypatch.setattr(
        cp_mod,
        "_get_driver_email_map",
        lambda: {"Alice": "alice@example.com", "Bob": "bob@example.com"},
    )

    id5_save_calls: list[dict[str, Any]] = []

    async def _fake_save_settings(**kwargs: Any) -> None:
        id5_save_calls.append(kwargs)

    def _fake_run_async(coro: Any) -> Any:
        import asyncio

        return asyncio.run(coro)

    persist_calls: list[dict[str, Any]] = []

    def _fake_persist(**kwargs: Any) -> None:
        persist_calls.append(kwargs)

    monkeypatch.setattr(
        cp_mod, "_save_email_settings_and_log_to_db", _fake_save_settings
    )
    monkeypatch.setattr(cp_mod, "run_async", _fake_run_async)
    monkeypatch.setattr(cp_mod, "_persist_and_sync_state", _fake_persist)

    cp_mod._render_control_panel_tab()

    assert fake_st.errors == []
    assert len(id5_save_calls) == 1
    assert id5_save_calls[0]["auth_context"] == mgr_ctx
    assert id5_save_calls[0]["custom_emails"]["Alice"] == "alice.new@example.com"
    assert id5_save_calls[0]["vehicle_crew_sizes"] == {"101": 1, "102": 2}
    assert id5_save_calls[0]["driver_two_person_qualified"] == {
        "Alice": True,
        "Bob": False,
    }

    assert len(persist_calls) == 1
    assert persist_calls[0]["auth_context"] == mgr_ctx
    saved_drivers = {d.name: d for d in persist_calls[0]["driver_updates"]}
    assert saved_drivers["Alice"].min_wkly == 3
    assert saved_drivers["Alice"].max_wkly == 3
    assert saved_drivers["Bob"].min_wkly == 4
    assert saved_drivers["Bob"].max_wkly == 4


def test_control_panel_stack_preserves_original_week1_start_and_attaches_preceding_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Stacking from Control Panel must preserve the selected `week1_start` (no +14d shift on collision),
    refuse windows overlapping the live Primary Active cycle (which the backend would otherwise
    activate as a replacement primary), and attach the immediately preceding published block.
    """
    existing_start = date(2026, 10, 25)
    next_start = date(2026, 11, 8)
    state, prev_res = _build_fixture_state(week1_start=existing_start)
    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)

    # Case 1: Selected start equals the Primary Active cycle start -> refused (no shift, no overwrite)
    fake_st = _FakeStreamlit(
        state,
        picked_start_date=existing_start,
        button_clicks={"Solve & Stack on Top of Current Schedule": True},
    )
    monkeypatch.setattr(cp_mod, "st", fake_st)
    monkeypatch.setattr(cp_mod, "get_current_auth_context", lambda: mgr_ctx)
    monkeypatch.setattr(
        cp_mod, "_render_published_blocks_manager_card", lambda **_k: None
    )
    monkeypatch.setattr(
        cp_mod, "_render_driver_roster_add_remove_email_manager", lambda **_k: None
    )
    monkeypatch.setattr(cp_mod, "_get_driver_email_map", dict)
    monkeypatch.setattr(
        cp_mod,
        "_get_published_schedule_blocks",
        lambda: [(existing_start.isoformat(), "Cycle: Oct 25 - Nov 7", prev_res, True)],
    )

    async def _noop_save_settings(**_kwargs: Any) -> None:
        return None

    def _fake_run_async(coro: Any) -> Any:
        import asyncio

        return asyncio.run(coro)

    monkeypatch.setattr(
        cp_mod, "_save_email_settings_and_log_to_db", _noop_save_settings
    )
    monkeypatch.setattr(cp_mod, "run_async", _fake_run_async)

    solver_inits: list[dict[str, Any]] = []

    class _FakeSolver:
        def __init__(self, **kwargs: Any) -> None:
            solver_inits.append(kwargs)
            self._cd = kwargs["cycle_dates"]

        def solve(self, anchor_to_reference: bool = False) -> ScheduleResult:
            return ScheduleResult(
                status="OPTIMAL",
                objective_value=0.0,
                solve_time_seconds=0.05,
                fleet=state.fleet,
                system_params=state.system_params,
                cycle_dates=self._cd,
                driver_profiles=state.drivers,
                assignments=[],
                grid_lookup={},
                driver_lookup={},
                config=state.config,
            )

    stacked_calls: list[dict[str, Any]] = []

    def _fake_stack(res: ScheduleResult, **kwargs: Any) -> ScheduleResult:
        stacked_calls.append({"res": res, **kwargs})
        return res

    monkeypatch.setattr(cp_mod, "FleetScheduleSolver", _FakeSolver)
    monkeypatch.setattr(cp_mod, "_add_or_update_stacked_schedule_block", _fake_stack)

    cp_mod._render_control_panel_tab()

    assert len(fake_st.errors) == 1
    assert "overlaps the live Primary Active cycle" in fake_st.errors[0]
    assert "Nov 08, 2026" in fake_st.errors[0]
    assert solver_inits == []
    assert stacked_calls == []

    # Case 2: Selected start is immediately after existing block -> preceding_published_block attached
    solver_inits.clear()
    stacked_calls.clear()
    fake_st_next = _FakeStreamlit(
        state,
        picked_start_date=next_start,
        button_clicks={"Solve & Stack on Top of Current Schedule": True},
    )
    monkeypatch.setattr(cp_mod, "st", fake_st_next)

    cp_mod._render_control_panel_tab()

    assert fake_st_next.errors == []
    assert len(solver_inits) == 1
    assert solver_inits[0]["cycle_dates"].week1_start == next_start
    assert solver_inits[0]["preceding_published_block"] is prev_res
    assert len(stacked_calls) == 1
    assert stacked_calls[0]["res"].cycle_dates.week1_start == next_start
    assert stacked_calls[0]["auth_context"] == mgr_ctx

    # Case 3: Selected start equals an existing *stacked* block start -> updated in place (no +14d shift)
    _, stacked_res = _build_fixture_state(week1_start=next_start)
    monkeypatch.setattr(
        cp_mod,
        "_get_published_schedule_blocks",
        lambda: [
            (existing_start.isoformat(), "Cycle: Oct 25 - Nov 7", prev_res, True),
            (next_start.isoformat(), "Cycle: Nov 8 - Nov 21", stacked_res, False),
        ],
    )
    solver_inits.clear()
    stacked_calls.clear()
    fake_st_restack = _FakeStreamlit(
        state,
        picked_start_date=next_start,
        button_clicks={"Solve & Stack on Top of Current Schedule": True},
    )
    monkeypatch.setattr(cp_mod, "st", fake_st_restack)

    cp_mod._render_control_panel_tab()

    assert fake_st_restack.errors == []
    assert len(stacked_calls) == 1
    assert stacked_calls[0]["res"].cycle_dates.week1_start == next_start

    # Case 4: Selected window partially overlaps an existing stacked block -> refused
    solver_inits.clear()
    stacked_calls.clear()
    fake_st_partial = _FakeStreamlit(
        state,
        picked_start_date=date(2026, 11, 15),
        button_clicks={"Solve & Stack on Top of Current Schedule": True},
    )
    monkeypatch.setattr(cp_mod, "st", fake_st_partial)

    cp_mod._render_control_panel_tab()

    assert len(fake_st_partial.errors) == 1
    assert "partially overlaps the stacked block" in fake_st_partial.errors[0]
    assert "Nov 22, 2026" in fake_st_partial.errors[0]
    assert solver_inits == []
    assert stacked_calls == []


def test_control_panel_delegates_stack_conflict_to_schedule_manager_and_catches_value_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 37: Control Panel reuses `schedule_manager._find_stack_window_conflict` and catches ValueError."""
    assert cp_mod._find_stack_window_conflict is sm._find_stack_window_conflict

    existing_start = date(2026, 10, 25)
    next_start = date(2026, 11, 8)
    state, prev_res = _build_fixture_state(week1_start=existing_start)
    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)

    fake_st = _FakeStreamlit(
        state,
        picked_start_date=next_start,
        button_clicks={"Solve & Stack on Top of Current Schedule": True},
    )
    monkeypatch.setattr(cp_mod, "st", fake_st)
    monkeypatch.setattr(cp_mod, "get_current_auth_context", lambda: mgr_ctx)
    monkeypatch.setattr(
        cp_mod, "_render_published_blocks_manager_card", lambda **_kw: None
    )
    monkeypatch.setattr(
        cp_mod, "_render_driver_roster_add_remove_email_manager", lambda **_kw: None
    )
    monkeypatch.setattr(
        cp_mod, "_get_driver_email_map", lambda: {"Al": "al@example.com"}
    )

    async def _noop_save_settings(**_kw: Any) -> None:
        return None

    async def _empty_snaps(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(
        cp_mod, "_save_email_settings_and_log_to_db", _noop_save_settings
    )
    monkeypatch.setattr(
        cp_mod, "_load_live_ranking_snapshots_for_solve_async", _empty_snaps
    )
    monkeypatch.setattr(
        cp_mod, "run_async", lambda coro: __import__("asyncio").run(coro)
    )
    monkeypatch.setattr(
        cp_mod,
        "_get_published_schedule_blocks",
        lambda: [(existing_start.isoformat(), "Primary", prev_res, True)],
    )

    class _FakeSolver:
        def __init__(self, **kwargs: Any) -> None:
            self._cd = kwargs["cycle_dates"]

        def solve(self, anchor_to_reference: bool = False) -> ScheduleResult:
            out = deepcopy(prev_res)
            out.cycle_dates = self._cd
            return out

    monkeypatch.setattr(cp_mod, "FleetScheduleSolver", _FakeSolver)
    overlap_err = "Backend stack-overlap refusal from schedule_manager."
    monkeypatch.setattr(
        cp_mod,
        "_add_or_update_stacked_schedule_block",
        lambda *_a, **_kw: (_ for _ in ()).throw(ValueError(overlap_err)),
    )

    cp_mod._render_control_panel_tab()

    assert fake_st.errors == [overlap_err]
    assert fake_st.rerun_count == 0


def test_control_panel_disables_buttons_when_db_degraded_and_preserves_state_on_save_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 43: Control Panel disables write/solve buttons when degraded and mutates state only post-commit."""
    state, _ = _build_fixture_state()
    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    monkeypatch.setattr(cp_mod, "get_current_auth_context", lambda: mgr_ctx)
    monkeypatch.setattr(
        cp_mod, "_render_published_blocks_manager_card", lambda **_k: None
    )
    monkeypatch.setattr(
        cp_mod, "_render_driver_roster_add_remove_email_manager", lambda **_k: None
    )
    monkeypatch.setattr(
        cp_mod, "_get_driver_email_map", lambda: {"Alice": "alice@example.com"}
    )

    # Case 1: db_read_error=True disables all 4 write/solve buttons
    state["db_read_error"] = True
    fake_st_deg = _FakeStreamlit(state)
    monkeypatch.setattr(cp_mod, "st", fake_st_deg)
    cp_mod._render_control_panel_tab()

    assert any("degraded" in w.lower() for w in fake_st_deg.warnings)
    assert len(fake_st_deg.button_calls) == 4
    assert all(b["disabled"] is True for b in fake_st_deg.button_calls)

    # Case 2: DB save failure leaves custom_driver_emails / crew / qualified session_state untouched
    state["db_read_error"] = False
    state["custom_driver_emails"] = {"Alice": "original@example.com"}
    state["vehicle_crew_sizes"] = {"101": 99}
    state["driver_two_person_qualified"] = {"Alice": False}

    fake_st_err = _FakeStreamlit(
        state,
        button_clicks={"Save Control Panel Changes": True},
    )
    monkeypatch.setattr(cp_mod, "st", fake_st_err)

    async def _fail_settings(**_kw: Any) -> None:
        raise RuntimeError("neon write failed")

    monkeypatch.setattr(cp_mod, "_save_email_settings_and_log_to_db", _fail_settings)
    monkeypatch.setattr(
        cp_mod, "run_async", lambda coro: __import__("asyncio").run(coro)
    )
    cp_mod._render_control_panel_tab()

    assert len(fake_st_err.errors) == 1
    assert state["custom_driver_emails"] == {"Alice": "original@example.com"}
    assert state["vehicle_crew_sizes"] == {"101": 99}
    assert state["driver_two_person_qualified"] == {"Alice": False}


@pytest.mark.asyncio
async def test_reconcile_and_activate_primary_never_resurrects_removed_or_drops_new_drivers(
    async_db_engine: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Verifies `_reconcile_driver_profiles_with_active_roster`, `_activate_schedule_result_as_primary`,
    and `archive_current_schedule`:
    1. Promoting a stale stacked block never resurrects a removed driver into `driver_profiles`
       and never drops a newly added active driver, while keeping the removed driver's shifts
       intact in `assignment_records` and `grid_lookup`.
    2. Restoring an archived schedule with `preserve_active_roster_profiles=True` preserves
       active roster rules (`priority_boost`, `two_person_qualified`) without resurrecting removed drivers.
    3. Archiving a schedule containing a removed driver still records their worked shift count.
    """
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock

    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from src.database import AssignmentRecordORM, DriverProfileORM
    from src.history_store import archive_current_schedule
    from src.models import AssignmentRecord

    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    cd_cur = CycleDateConfig(week1_start=date(2026, 10, 25), cycle_length_days=14)
    cd_stk = CycleDateConfig(week1_start=date(2026, 11, 8), cycle_length_days=14)
    fleet = [
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=1)
    ]

    alice_active = DriverProfile(
        name="Alice",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=5,
        min_wkly=3,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
        priority_boost=True,
        two_person_qualified=True,
    )
    new_driver = DriverProfile(
        name="NewHire",
        shift_type="Afternoon",
        status="Active",
        avail_days_per_wk=5,
        min_wkly=3,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
        two_person_qualified=False,
    )
    removed_driver = DriverProfile(
        name="RemovedFormer",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=5,
        min_wkly=3,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
    )

    # Stale stacked block was built before RemovedFormer left and before NewHire joined,
    # and has a different target_2wk=10 for Alice.
    alice_stale = deepcopy(alice_active)
    alice_stale.target_2wk = 10
    alice_stale.priority_boost = False
    stale_stacked_res = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.1,
        fleet=fleet,
        system_params=SystemConstraintParams(total_driver_headcount=2),
        cycle_dates=cd_stk,
        driver_profiles=[alice_stale, removed_driver],
        assignments=[
            AssignmentRecord(
                day_idx=0,
                week_num=1,
                day_label="Sun 8th",
                calendar_date="2026-11-08",
                vehicle="102",
                shift="Morning",
                driver="RemovedFormer",
            ),
            AssignmentRecord(
                day_idx=1,
                week_num=1,
                day_label="Mon 9th",
                calendar_date="2026-11-09",
                vehicle="102",
                shift="Morning",
                driver="Alice",
            ),
        ],
        grid_lookup={
            (0, "102", "Morning"): "RemovedFormer",
            (1, "102", "Morning"): "Alice",
        },
        driver_lookup={
            ("RemovedFormer", 0): ("Morning", "102"),
            ("Alice", 1): ("Morning", "102"),
        },
        config=SolverConfig(),
    )

    active_roster = [alice_active, new_driver]

    # 1. Unit-check reconcile in both modes
    reconciled_promote = sm._reconcile_driver_profiles_with_active_roster(
        stale_stacked_res, active_roster, preserve_active_roster_profiles=False
    )
    assert [d.name for d in reconciled_promote] == ["Alice", "NewHire"]
    assert (
        reconciled_promote[0].target_2wk == 10
    )  # Keeps stacked block override for active driver

    reconciled_restore = sm._reconcile_driver_profiles_with_active_roster(
        stale_stacked_res, active_roster, preserve_active_roster_profiles=True
    )
    assert [d.name for d in reconciled_restore] == ["Alice", "NewHire"]
    assert (
        reconciled_restore[0].target_2wk == 8
    )  # Preserves current active roster rules
    assert reconciled_restore[0].priority_boost is True

    # 2. Full DB activation persists RemovedFormer's shift without resurrecting them
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    @asynccontextmanager
    async def _db_ctx():
        async with session_factory() as sess:
            yield sess

    state = _FakeSessionState(
        drivers=active_roster,
        fleet=fleet,
        schedule_result=ScheduleResult(
            status="OPTIMAL",
            objective_value=0.0,
            solve_time_seconds=0.1,
            fleet=fleet,
            system_params=SystemConstraintParams(total_driver_headcount=2),
            cycle_dates=cd_cur,
            driver_profiles=active_roster,
            assignments=[],
            grid_lookup={(0, "102", "Morning"): "RemovedFormer"},
            driver_lookup={("RemovedFormer", 0): ("Morning", "102")},
            config=SolverConfig(),
        ),
    )

    captured_coros: list[Any] = []
    monkeypatch.setattr(sm, "st", _FakeStreamlit(state))
    monkeypatch.setattr(sm, "init_db", AsyncMock())
    monkeypatch.setattr(sm, "get_db_session", _db_ctx)
    monkeypatch.setattr(sm, "run_async", lambda coro: captured_coros.append(coro) or {})
    monkeypatch.setattr(sm, "_refresh_session_cache_from_db", lambda **_kw: None)

    sm._activate_schedule_result_as_primary(
        stale_stacked_res,
        archive_outgoing=False,
        remove_from_stacked_if_present=False,
        preserve_active_roster_profiles=True,
        auth_context=mgr_ctx,
    )
    assert len(captured_coros) == 1
    await captured_coros[0]

    async with session_factory() as verify_sess:
        db_driver_names = {
            r.name
            for r in (await verify_sess.execute(select(DriverProfileORM)))
            .scalars()
            .all()
        }
        assert db_driver_names == {"Alice", "NewHire"}
        assert "RemovedFormer" not in db_driver_names

        db_assign_drivers = {
            r.driver
            for r in (await verify_sess.execute(select(AssignmentRecordORM)))
            .scalars()
            .all()
        }
        assert db_assign_drivers == {"RemovedFormer", "Alice"}

        # 3. Archiving a schedule where RemovedFormer is absent from driver_profiles still counts their shift
        archived = await archive_current_schedule(
            state.schedule_result,
            cycle_label="Cycle Post-Removal Stats",
            session=verify_sess,
            auth_context=mgr_ctx,
        )
        assert archived.driver_shift_counts["RemovedFormer"] == 1


def test_fill_in_ui_save_wiring_across_control_panel_availability_and_add_driver(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 12: Verifies Fill-In toggle & save wiring in Control Panel, Availability Rules, and Add Driver."""
    import asyncio

    from src.ui import availability_rules_tab as rules_mod
    from src.ui import components as comp_mod

    mgr_ctx = AuthContext.manager("mgr@example.com")
    state, _ = _build_fixture_state()
    state["driver_fill_in"] = {"Alice": False, "Bob": False}

    # 1. Control Panel: toggle Alice -> Fill-In 🔄 = True and save
    cp_rows = pd.DataFrame(
        [
            {
                "Driver Name": "Alice",
                "Email Address": "alice@example.com",
                "Shift Type": "Morning",
                "Status": "Active",
                "2-Person Qualified 👥": False,
                "Fill-In 🔄": True,
                "Priority Boost ⭐": False,
                "Last 30d Shifts": 16,
                "Avail Days/Wk": 7,
                "Available Weekdays": "Sun, Mon, Tue, Wed, Thu, Fri, Sat",
                "Min Wkly": 0,
                "Max Wkly": 5,
                "2-Wk Target": 0,
                "W1 Target": 0,
                "W2 Target": 0,
                "W1 Actual": 0,
                "W2 Actual": 0,
                "Total Actual": 0,
                "Variance": 0,
                "Allocation Status": "✅ Priority Met",
            },
            {
                "Driver Name": "Bob",
                "Email Address": "bob@example.com",
                "Shift Type": "Afternoon",
                "Status": "Active",
                "2-Person Qualified 👥": False,
                "Fill-In 🔄": False,
                "Priority Boost ⭐": False,
                "Last 30d Shifts": 16,
                "Avail Days/Wk": 7,
                "Available Weekdays": "Sun, Mon, Tue, Wed, Thu, Fri, Sat",
                "Min Wkly": 3,
                "Max Wkly": 5,
                "2-Wk Target": 8,
                "W1 Target": 4,
                "W2 Target": 4,
                "W1 Actual": 0,
                "W2 Actual": 0,
                "Total Actual": 0,
                "Variance": -8,
                "Allocation Status": "⚠️ Variance (-8)",
            },
        ]
    )
    fake_cp_st = _FakeStreamlit(
        state,
        button_clicks={"Save Control Panel Changes": True},
        edited_drivers_override=cp_rows,
    )
    saved_email_calls: list[dict[str, Any]] = []
    persisted_cp_drivers: list[DriverProfile] = []

    async def _fake_save_email(**kwargs: Any) -> dict[str, Any]:
        saved_email_calls.append(kwargs)
        return kwargs

    def _fake_persist_cp(**kwargs: Any) -> None:
        persisted_cp_drivers.extend(kwargs.get("driver_updates") or [])

    monkeypatch.setattr(cp_mod, "st", fake_cp_st)
    monkeypatch.setattr(cp_mod, "get_current_auth_context", lambda: mgr_ctx)
    monkeypatch.setattr(
        cp_mod, "_render_published_blocks_manager_card", lambda **_k: None
    )
    monkeypatch.setattr(
        cp_mod, "_render_driver_roster_add_remove_email_manager", lambda **_k: None
    )
    monkeypatch.setattr(
        cp_mod,
        "_get_driver_email_map",
        lambda: {"Alice": "alice@example.com", "Bob": "bob@example.com"},
    )
    monkeypatch.setattr(cp_mod, "_save_email_settings_and_log_to_db", _fake_save_email)
    monkeypatch.setattr(cp_mod, "_persist_and_sync_state", _fake_persist_cp)
    monkeypatch.setattr(cp_mod, "run_async", lambda coro: asyncio.run(coro))

    cp_mod._render_control_panel_tab()

    assert (
        "Fill-In 🔄" in fake_cp_st.data_editor_calls["cp_drivers_editor"]["df"].columns
    )
    assert (
        "Fill-In 🔄"
        in fake_cp_st.data_editor_calls["cp_drivers_editor"]["column_config"]
    )
    assert saved_email_calls and saved_email_calls[0]["driver_fill_in"] == {
        "Alice": True,
        "Bob": False,
    }
    assert state["driver_fill_in"] == {"Alice": True, "Bob": False}
    assert {d.name: d.is_fill_in for d in persisted_cp_drivers} == {
        "Alice": True,
        "Bob": False,
    }

    # 2. Availability Rules: toggle Bob -> Fill-In 🔄 = True and save
    class _RulesFakeSt(_FakeStreamlit):
        def markdown(self, *_a: Any, **_k: Any) -> None:
            pass

        def selectbox(self, _label: str, options: list[Any], **_k: Any) -> Any:
            return options[0]

        def multiselect(
            self,
            _label: str,
            options: list[Any],
            default: list[Any] | None = None,
            **_k: Any,
        ) -> list[Any]:
            return list(default or [])

        def data_editor(self, df: pd.DataFrame, **kwargs: Any) -> pd.DataFrame:
            out = super().data_editor(df, **kwargs)
            if kwargs.get("key") == "rules_matrix_editor":
                out = out.copy()
                out.loc[out["Driver Name"] == "Bob", "Fill-In 🔄"] = True
            return out

    rules_state, _ = _build_fixture_state()
    fake_rules_st = _RulesFakeSt(
        rules_state,
        button_clicks={"Save Availability & Rules (Persist to Database)": True},
    )
    persisted_rules_drivers: list[DriverProfile] = []

    monkeypatch.setattr(rules_mod, "st", fake_rules_st)
    monkeypatch.setattr(rules_mod, "get_current_auth_context", lambda: mgr_ctx)
    monkeypatch.setattr(
        rules_mod, "_render_driver_roster_add_remove_email_manager", lambda **_k: None
    )
    monkeypatch.setattr(
        rules_mod,
        "_persist_and_sync_state",
        lambda **kw: persisted_rules_drivers.extend(kw.get("driver_updates") or []),
    )

    rules_mod._render_availability_rules_tab()
    assert (
        "Fill-In 🔄"
        in fake_rules_st.data_editor_calls["rules_matrix_editor"]["df"].columns
    )
    assert {d.name: d.is_fill_in for d in persisted_rules_drivers} == {
        "Alice": False,
        "Bob": True,
    }

    # 3. Add Driver panel: checking Fill-In Driver 🔄 sets targets/min_wkly/boost to 0/False & is_fill_in=True
    class _AddDriverFakeSt(_FakeStreamlit):
        def expander(self, *_a: Any, **_k: Any) -> _DummyCtx:
            return _DummyCtx()

        def tabs(self, labels: list[str]) -> list[_DummyCtx]:
            return [_DummyCtx() for _ in labels]

        def write(self, *_a: Any, **_k: Any) -> None:
            pass

        def text_input(self, _label: str, key: str = "", **_k: Any) -> str:
            if "add_drv_name_" in key:
                return "Riley Fill"
            return ""

        def selectbox(self, _label: str, options: list[Any], **_k: Any) -> Any:
            return options[0]

        def checkbox(
            self, _label: str, value: bool = False, key: str = "", **_k: Any
        ) -> bool:
            if "add_drv_fill_in_" in key or "add_drv_boost_" in key:
                return True
            return value

        def multiselect(
            self,
            _label: str,
            options: list[Any],
            default: list[Any] | None = None,
            **_k: Any,
        ) -> list[Any]:
            return list(default or [])

    add_state, _ = _build_fixture_state()
    fake_add_st = _AddDriverFakeSt(
        add_state,
        button_clicks={"Add Driver to Roster & Persist to PostgreSQL": True},
    )
    added_profiles: list[DriverProfile] = []

    async def _fake_add_driver(
        prof: DriverProfile, _email: str, **_kw: Any
    ) -> dict[str, Any]:
        added_profiles.append(prof)
        return {}

    monkeypatch.setattr(comp_mod, "st", fake_add_st)
    monkeypatch.setattr(comp_mod, "get_current_auth_context", lambda: mgr_ctx)
    monkeypatch.setattr(comp_mod, "_get_driver_email_map", dict)
    monkeypatch.setattr(comp_mod, "_add_new_driver_to_roster_db", _fake_add_driver)
    monkeypatch.setattr(comp_mod, "_refresh_session_cache_from_db", lambda **_k: None)
    monkeypatch.setattr(comp_mod, "run_async", lambda coro: asyncio.run(coro))

    comp_mod._render_driver_roster_add_remove_email_manager(key_suffix="fill_test")
    assert len(added_profiles) == 1
    new_fill = added_profiles[0]
    assert new_fill.name == "Riley Fill"
    assert new_fill.is_fill_in is True
    assert new_fill.target_2wk == 0
    assert new_fill.target_w1 == 0
    assert new_fill.target_w2 == 0
    assert new_fill.min_wkly == 0
    assert new_fill.priority_boost is False


@pytest.mark.asyncio
async def test_activate_schedule_reconciles_against_authoritative_db_roster_and_locks_first(
    async_db_engine: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Task 22 (H5): `_execute_atomic_activation` acquires `SystemConstraintParamsORM(1)`
    `FOR UPDATE` BEFORE reading `driver_profiles` and reconciles against the authoritative
    DB roster (ignoring stale `st.session_state["drivers"]`) on both stacked-block promotion
    and past-schedule restore, falling back to the session snapshot only when DB is empty.
    """
    import json
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock

    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from src.database import (
        EMAIL_SETTINGS_META_ID,
        PAYLOAD_JSON_KEY,
        ActiveScheduleMetadataORM,
        DriverProfileORM,
    )
    from src.history_store import save_persistent_app_state
    from src.state_persistence import _save_email_settings_and_log_to_db

    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    mgr_ctx = AuthContext.manager("lead@example.com")
    fleet = [VehicleSpec(vehicle_id="801", status="Active", shifts_per_day=2)]
    alex = DriverProfile(
        name="Alex",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=5,
        min_wkly=3,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
    )
    jordan = DriverProfile(
        name="Jordan",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=5,
        min_wkly=3,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
    )
    morgan = DriverProfile(
        name="Morgan",
        shift_type="Afternoon",
        status="Active",
        avail_days_per_wk=5,
        min_wkly=0,
        max_wkly=5,
        target_2wk=0,
        target_w1=0,
        target_w2=0,
        two_person_qualified=True,
        is_fill_in=True,
    )

    def _make_res(
        week1_start: date, res_drivers: list[DriverProfile]
    ) -> ScheduleResult:
        cd = CycleDateConfig(week1_start=week1_start, cycle_length_days=14)
        return ScheduleResult(
            status="OPTIMAL",
            objective_value=1.0,
            solve_time_seconds=0.05,
            fleet=deepcopy(fleet),
            system_params=SystemConstraintParams(
                total_driver_headcount=len(res_drivers)
            ),
            cycle_dates=cd,
            driver_profiles=deepcopy(res_drivers),
            assignments=[],
            grid_lookup={(0, "801", "Morning"): "Alex"},
            driver_lookup={("Alex", 0): ("Morning", "801")},
            config=SolverConfig(),
        )

    # DB has authoritative roster: Jordan + newly added Morgan (Alex was removed by Manager A)
    live_res = _make_res(date(2026, 10, 25), [jordan, morgan])
    async with session_factory() as seed_sess:
        await save_persistent_app_state(
            fleet=fleet,
            drivers=[jordan, morgan],
            system_params=SystemConstraintParams(total_driver_headcount=2),
            cycle_dates=live_res.cycle_dates,
            config=SolverConfig(),
            schedule_result=live_res,
            session=seed_sess,
            auth_context=mgr_ctx,
        )
        await _save_email_settings_and_log_to_db(
            driver_two_person_qualified={"Jordan": False, "Morgan": True},
            driver_fill_in={"Jordan": False, "Morgan": True},
            session=seed_sess,
            auth_context=mgr_ctx,
        )
        await seed_sess.commit()

    # Manager B's stale session still lists [Alex, Jordan] and has no Morgan
    stale_state = _FakeSessionState(
        schedule_result=live_res,
        fleet=deepcopy(fleet),
        drivers=[deepcopy(alex), deepcopy(jordan)],
    )
    sql_events: list[str] = []

    @asynccontextmanager
    async def _spied_db_ctx():
        async with session_factory() as sess:
            orig_execute = sess.execute

            async def _wrapped_execute(
                statement: Any, *args: Any, **kwargs: Any
            ) -> Any:
                compiled_upper = str(
                    statement.compile(compile_kwargs={"literal_binds": True})
                ).upper()
                is_for_update = getattr(statement, "_for_update_arg", None) is not None
                if is_for_update and "SYSTEM_CONSTRAINT_PARAMS" in compiled_upper:
                    sql_events.append("LOCK:system_constraint_params(1)")
                elif (
                    not is_for_update
                    and compiled_upper.startswith("SELECT")
                    and "FROM DRIVER_PROFILES" in compiled_upper
                ):
                    sql_events.append("SELECT:driver_profiles")
                return await orig_execute(statement, *args, **kwargs)

            sess.execute = _wrapped_execute  # type: ignore[method-assign]
            yield sess

    pending_coros: list[Any] = []
    monkeypatch.setattr(sm, "st", _FakeStreamlit(stale_state))
    monkeypatch.setattr(sm, "init_db", AsyncMock())
    monkeypatch.setattr(sm, "get_db_session", _spied_db_ctx)
    monkeypatch.setattr(sm, "run_async", lambda coro: pending_coros.append(coro))
    monkeypatch.setattr(sm, "_refresh_session_cache_from_db", lambda **_k: None)

    # 1. Promote a stale stacked block containing [Alex, Jordan] (preserve_active_roster_profiles=False)
    stacked_target = _make_res(date(2026, 11, 8), [alex, jordan])
    sm._activate_schedule_result_as_primary(
        stacked_target,
        archive_outgoing=False,
        remove_from_stacked_if_present=False,
        preserve_active_roster_profiles=False,
        auth_context=mgr_ctx,
    )
    assert len(pending_coros) == 1
    await pending_coros.pop()

    # SystemConstraintParamsORM(1) FOR UPDATE must precede SELECT FROM driver_profiles
    lock_idx = sql_events.index("LOCK:system_constraint_params(1)")
    select_idx = sql_events.index("SELECT:driver_profiles")
    assert lock_idx < select_idx

    async with session_factory() as verify_sess:
        db_names = [
            r.name
            for r in (
                await verify_sess.execute(
                    select(DriverProfileORM).order_by(DriverProfileORM.name)
                )
            )
            .scalars()
            .all()
        ]
        assert db_names == ["Jordan", "Morgan"]
        meta5 = await verify_sess.get(ActiveScheduleMetadataORM, EMAIL_SETTINGS_META_ID)
        assert meta5 is not None
        decoded5 = json.loads(meta5.grid_lookup_serialized[PAYLOAD_JSON_KEY])
        assert "Alex" not in decoded5["driver_fill_in"]
        assert decoded5["driver_fill_in"]["Morgan"] is True
        assert decoded5["driver_two_person_qualified"]["Morgan"] is True

    # 2. Restore a past schedule from the same stale session (preserve_active_roster_profiles=True)
    past_target = _make_res(date(2026, 10, 11), [alex, jordan])
    sm._activate_schedule_result_as_primary(
        past_target,
        archive_outgoing=False,
        remove_from_stacked_if_present=False,
        preserve_active_roster_profiles=True,
        auth_context=mgr_ctx,
    )
    assert len(pending_coros) == 1
    await pending_coros.pop()

    async with session_factory() as verify_sess2:
        db_names2 = [
            r.name
            for r in (
                await verify_sess2.execute(
                    select(DriverProfileORM).order_by(DriverProfileORM.name)
                )
            )
            .scalars()
            .all()
        ]
        assert db_names2 == ["Jordan", "Morgan"]


@pytest.mark.parametrize(
    ("is_fill_in", "selected_weekdays", "expected_min", "expected_hard"),
    [
        (True, ["Sun", "Mon", "Tue", "Wed", "Thu"], 0, 0),
        (False, ["Sun"], 1, 1),
        (False, ["Sun", "Mon", "Tue", "Wed", "Thu"], 3, 2),
    ],
)
def test_add_driver_sets_clamped_hard_min_wkly(
    monkeypatch: pytest.MonkeyPatch,
    is_fill_in: bool,
    selected_weekdays: list[str],
    expected_min: int,
    expected_hard: int,
) -> None:
    """Add Driver in `components.py` clamps `hard_min_wkly` to `[0, min_wkly]`."""
    from src.ui import components as comp_mod

    state, _ = _build_fixture_state()
    state["db_read_error"] = False
    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    added_profiles: list[DriverProfile] = []

    class _AddDriverSt(_FakeStreamlit):
        def expander(self, *_a: Any, **_kw: Any) -> _DummyCtx:
            return _DummyCtx()

        def tabs(self, labels: list[str]) -> list[_DummyCtx]:
            return [_DummyCtx() for _ in labels]

        def text_input(self, _label: str, value: str = "", **kw: Any) -> str:
            if kw.get("key") == "add_drv_name_t14":
                return "New Driver"
            return value

        def selectbox(self, _label: str, options: list[Any], **_kw: Any) -> Any:
            return options[0]

        def checkbox(self, _label: str, value: bool = False, **kw: Any) -> bool:
            if kw.get("key") == "add_drv_fill_in_t14":
                return is_fill_in
            return value

        def multiselect(
            self, _label: str, options: list[Any], default: Any = None, **kw: Any
        ) -> list[Any]:
            if kw.get("key") == "add_drv_wkdays_t14":
                return list(selected_weekdays)
            return list(default or [])

        def dataframe(self, *_a: Any, **_kw: Any) -> None:
            return None

        def write(self, *_a: Any, **_kw: Any) -> None:
            return None

    fake_st = _AddDriverSt(
        state, button_clicks={"Add Driver to Roster & Persist to PostgreSQL": True}
    )

    async def _capture_add(prof: DriverProfile, _email: str, **_kw: Any) -> None:
        added_profiles.append(prof)

    monkeypatch.setattr(comp_mod, "st", fake_st)
    monkeypatch.setattr(comp_mod, "get_current_auth_context", lambda: mgr_ctx)
    monkeypatch.setattr(comp_mod, "_add_new_driver_to_roster_db", _capture_add)
    monkeypatch.setattr(comp_mod, "_get_driver_email_map", dict)
    monkeypatch.setattr(
        comp_mod, "run_async", lambda coro: __import__("asyncio").run(coro)
    )
    monkeypatch.setattr(comp_mod, "_refresh_session_cache_from_db", lambda **_kw: None)

    comp_mod._render_driver_roster_add_remove_email_manager("t14")

    assert fake_st.errors == []
    assert len(added_profiles) == 1
    assert added_profiles[0].min_wkly == expected_min
    assert added_profiles[0].hard_min_wkly == expected_hard
    assert 0 <= added_profiles[0].hard_min_wkly <= added_profiles[0].min_wkly


def _make_sample_ranking_snapshots() -> dict[str, Any]:
    from src.ranking_engine import DriverRankingSnapshot

    return {
        "Alice": DriverRankingSnapshot(
            driver_name="Alice",
            shift_type="Morning",
            is_fill_in=False,
            tier=1,
            in_grace_period=False,
            effective_scheduled_shifts=10,
            unexcused_callouts=0,
            excused_callouts=1,
            unexcused_tardies=0,
            excused_tardies=0,
            attendance_reliability_pct=100.0,
            on_time_pct=100.0,
            available_days_per_wk=3,
            composite_score=95.0,
            computed_shift_rank=1,
            final_shift_rank=1,
            is_manually_overridden=True,
            manual_rank=1,
            override_reason="Senior lead",
            base_min_wkly=2,
            base_max_wkly=3,
            hard_min_wkly=1,
            eff_min_wkly=2,
            eff_max_wkly=3,
        ),
        "Bob": DriverRankingSnapshot(
            driver_name="Bob",
            shift_type="Afternoon",
            is_fill_in=False,
            tier=2,
            in_grace_period=False,
            effective_scheduled_shifts=10,
            unexcused_callouts=1,
            excused_callouts=0,
            unexcused_tardies=0,
            excused_tardies=0,
            attendance_reliability_pct=90.0,
            on_time_pct=100.0,
            available_days_per_wk=5,
            composite_score=80.0,
            computed_shift_rank=1,
            final_shift_rank=1,
            is_manually_overridden=False,
            manual_rank=None,
            override_reason="",
            base_min_wkly=3,
            base_max_wkly=5,
            hard_min_wkly=1,
            eff_min_wkly=2,
            eff_max_wkly=4,
        ),
    }


def test_control_panel_hard_floor_save_clamping_and_rank_preview_columns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 16: Control Panel exposes editable Hard Floor (clamped <= min_wkly) and read-only rank preview columns."""
    import asyncio

    state, _ = _build_fixture_state()
    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    snapshots = _make_sample_ranking_snapshots()

    async def _fake_load_snaps(*_a: Any, **_kw: Any) -> dict[str, Any]:
        return snapshots

    edited_df = pd.DataFrame(
        [
            {
                "Driver Name": "Alice",
                "Email Address": "alice@example.com",
                "Shift Type": "Morning",
                "Status": "Active",
                "2-Person Qualified 👥": True,
                "Fill-In 🔄": False,
                "Priority Boost ⭐": False,
                "Last 30d Shifts": 10,
                "Avail Days/Wk": 3,
                "Available Weekdays": "Sun, Mon, Tue",
                "Hard Floor": 5,  # Exceeds min_wkly (3) -> clamped to 3
                "Min Wkly": 3,
                "Max Wkly": 3,
                "2-Wk Target": 6,
                "W1 Target": 3,
                "W2 Target": 3,
            },
            {
                "Driver Name": "Bob",
                "Email Address": "bob@example.com",
                "Shift Type": "Afternoon",
                "Status": "Active",
                "2-Person Qualified 👥": False,
                "Fill-In 🔄": False,
                "Priority Boost ⭐": False,
                "Last 30d Shifts": 12,
                "Avail Days/Wk": 5,
                "Available Weekdays": "Sun, Mon, Tue, Wed, Thu",
                "Hard Floor": 1,  # Valid <= min_wkly (4)
                "Min Wkly": 4,
                "Max Wkly": 5,
                "2-Wk Target": 8,
                "W1 Target": 4,
                "W2 Target": 4,
            },
        ]
    )

    fake_st = _FakeStreamlit(
        state,
        button_clicks={"Save Control Panel Changes": True},
        edited_drivers_override=edited_df,
    )
    persist_calls: list[dict[str, Any]] = []

    async def _noop_save_settings(**_kw: Any) -> None:
        return None

    monkeypatch.setattr(cp_mod, "st", fake_st)
    monkeypatch.setattr(cp_mod, "get_current_auth_context", lambda: mgr_ctx)
    monkeypatch.setattr(
        cp_mod, "_render_published_blocks_manager_card", lambda **_k: None
    )
    monkeypatch.setattr(
        cp_mod, "_render_driver_roster_add_remove_email_manager", lambda **_k: None
    )
    monkeypatch.setattr(cp_mod, "_get_driver_email_map", dict)
    monkeypatch.setattr(
        cp_mod, "_save_email_settings_and_log_to_db", _noop_save_settings
    )
    monkeypatch.setattr(
        cp_mod, "_load_live_ranking_snapshots_for_solve_async", _fake_load_snaps
    )
    monkeypatch.setattr(cp_mod, "run_async", lambda coro: asyncio.run(coro))
    monkeypatch.setattr(
        cp_mod, "_persist_and_sync_state", lambda **kw: persist_calls.append(kw)
    )

    cp_mod._render_control_panel_tab()

    assert fake_st.errors == []
    editor_call = fake_st.data_editor_calls["cp_drivers_editor"]
    rendered_df = editor_call["df"]
    disabled_cols = set(editor_call["disabled"])

    assert "Hard Floor" in rendered_df.columns
    assert "Hard Floor" not in disabled_cols
    for ro_col in ("Shift Rank", "Tier", "Performance Score", "Eff Min–Max"):
        assert ro_col in rendered_df.columns
        assert ro_col in disabled_cols

    alice_row = rendered_df[rendered_df["Driver Name"] == "Alice"].iloc[0]
    bob_row = rendered_df[rendered_df["Driver Name"] == "Bob"].iloc[0]
    assert "#1" in str(alice_row["Shift Rank"])
    assert "Tier 1" in str(alice_row["Tier"])
    assert str(alice_row["Performance Score"]) == "95.0"
    assert str(alice_row["Eff Min–Max"]) == "2–3"
    assert "Tier 2" in str(bob_row["Tier"])
    assert str(bob_row["Performance Score"]) == "80.0"
    assert str(bob_row["Eff Min–Max"]) == "2–4"

    assert len(persist_calls) == 1
    saved_drivers = {d.name: d for d in persist_calls[0]["driver_updates"]}
    assert saved_drivers["Alice"].hard_min_wkly == 3
    assert saved_drivers["Bob"].hard_min_wkly == 1


def test_control_panel_forwards_ranking_snapshots_to_stack_and_draft_solves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 16: Both Control Panel stack & draft solves forward ranking_snapshots respecting D-013c."""
    import asyncio

    existing_start = date(2026, 10, 25)
    next_start = date(2026, 11, 8)
    state, prev_res = _build_fixture_state(week1_start=existing_start)
    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    snapshots = _make_sample_ranking_snapshots()
    loader_calls: list[bool] = []
    loader_return: dict[str, Any] | None = snapshots

    async def _fake_load_snaps(*_a: Any, **_kw: Any) -> dict[str, Any] | None:
        loader_calls.append(True)
        return loader_return

    solver_inits: list[dict[str, Any]] = []

    class _CaptureSolver:
        def __init__(self, **kwargs: Any) -> None:
            solver_inits.append(kwargs)
            self._cd = kwargs["cycle_dates"]

        def solve(self, anchor_to_reference: bool = False) -> ScheduleResult:
            return ScheduleResult(
                status="OPTIMAL",
                objective_value=0.0,
                solve_time_seconds=0.01,
                fleet=state.fleet,
                system_params=state.system_params,
                cycle_dates=self._cd,
                driver_profiles=state.drivers,
                assignments=[],
                grid_lookup={},
                driver_lookup={},
                config=state.config,
            )

    async def _noop_async(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(cp_mod, "get_current_auth_context", lambda: mgr_ctx)
    monkeypatch.setattr(
        cp_mod, "_render_published_blocks_manager_card", lambda **_k: None
    )
    monkeypatch.setattr(
        cp_mod, "_render_driver_roster_add_remove_email_manager", lambda **_k: None
    )
    monkeypatch.setattr(cp_mod, "_get_driver_email_map", dict)
    monkeypatch.setattr(
        cp_mod,
        "_get_published_schedule_blocks",
        lambda: [(existing_start.isoformat(), "Primary", prev_res, True)],
    )
    monkeypatch.setattr(cp_mod, "_save_email_settings_and_log_to_db", _noop_async)
    monkeypatch.setattr(cp_mod, "_save_draft_bundle_to_db", _noop_async)
    monkeypatch.setattr(cp_mod, "_refresh_session_cache_from_db", lambda **_k: None)
    monkeypatch.setattr(
        cp_mod, "_load_live_ranking_snapshots_for_solve_async", _fake_load_snaps
    )
    monkeypatch.setattr(cp_mod, "run_async", lambda coro: asyncio.run(coro))
    monkeypatch.setattr(cp_mod, "FleetScheduleSolver", _CaptureSolver)
    monkeypatch.setattr(
        cp_mod, "_add_or_update_stacked_schedule_block", lambda res, **_kw: res
    )

    # 1. Stack solve with use_rank_priority_mode=True & policy enabled -> forwards snapshots
    state["config"] = SolverConfig(use_rank_priority_mode=True)
    loader_return = snapshots
    solver_inits.clear()
    st_stack_on = _FakeStreamlit(
        state,
        picked_start_date=next_start,
        button_clicks={"Solve & Stack on Top of Current Schedule": True},
    )
    monkeypatch.setattr(cp_mod, "st", st_stack_on)
    cp_mod._render_control_panel_tab()
    assert st_stack_on.errors == []
    assert len(solver_inits) == 1
    assert solver_inits[0]["ranking_snapshots"] == snapshots

    # 2. Draft solve with use_rank_priority_mode=True & policy enabled -> forwards snapshots
    solver_inits.clear()
    st_draft_on = _FakeStreamlit(
        state,
        picked_start_date=next_start,
        button_clicks={"Solve into Draft Sandbox (Private)": True},
    )
    monkeypatch.setattr(cp_mod, "st", st_draft_on)
    cp_mod._render_control_panel_tab()
    assert st_draft_on.errors == []
    assert len(solver_inits) == 1
    assert solver_inits[0]["ranking_snapshots"] == snapshots

    # 3. Draft solve with policy disabled (loader returns None per D-013c) -> passes None
    loader_return = None
    solver_inits.clear()
    st_draft_pol_off = _FakeStreamlit(
        state,
        picked_start_date=next_start,
        button_clicks={"Solve into Draft Sandbox (Private)": True},
    )
    monkeypatch.setattr(cp_mod, "st", st_draft_pol_off)
    cp_mod._render_control_panel_tab()
    assert len(solver_inits) == 1
    assert solver_inits[0]["ranking_snapshots"] is None

    # 4. Stack solve with use_rank_priority_mode=False -> passes None without using snapshots
    state["config"] = SolverConfig(use_rank_priority_mode=False)
    loader_return = snapshots
    solver_inits.clear()
    st_stack_off = _FakeStreamlit(
        state,
        picked_start_date=next_start,
        button_clicks={"Solve & Stack on Top of Current Schedule": True},
    )
    monkeypatch.setattr(cp_mod, "st", st_stack_off)
    cp_mod._render_control_panel_tab()
    assert len(solver_inits) == 1
    assert solver_inits[0]["ranking_snapshots"] is None


# ==============================================================================
# TASK 10: TRANSACTIONAL OVERLAP GUARDS IN `src/schedule_manager.py`
# ==============================================================================


def _make_task10_schedule_result(
    week1_start: date,
    *,
    status: str = "OPTIMAL",
    driver_name: str = "Alice",
    vehicle_id: str = "101",
    cycle_length_days: int = 14,
) -> ScheduleResult:
    """Builds a minimal self-consistent `ScheduleResult` for Task 10 SQLite tests."""
    from src.models import AssignmentRecord

    cd = CycleDateConfig(week1_start=week1_start, cycle_length_days=cycle_length_days)
    fleet = [
        VehicleSpec(
            vehicle_id=vehicle_id, status="Active", shifts_per_day=2, crew_size=1
        )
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
            available_weekdays=[0, 1, 2, 3, 4],
            two_person_qualified=True,
        ),
        DriverProfile(
            name="Bob",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=5,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            available_weekdays=[0, 1, 2, 3, 4],
            two_person_qualified=False,
        ),
    ]
    day0_lbl = cd.day_labels[0][2]
    day0_iso = week1_start.isoformat()
    return ScheduleResult(
        status=status,
        objective_value=1.0,
        solve_time_seconds=0.05,
        fleet=fleet,
        system_params=SystemConstraintParams(total_driver_headcount=len(drivers)),
        cycle_dates=cd,
        driver_profiles=drivers,
        assignments=[
            AssignmentRecord(
                day_idx=0,
                week_num=1,
                day_label=day0_lbl,
                calendar_date=day0_iso,
                vehicle=vehicle_id,
                shift="Morning",
                driver=driver_name,
            )
        ],
        grid_lookup={(0, vehicle_id, "Morning"): driver_name},
        driver_lookup={(driver_name, 0): ("Morning", vehicle_id)},
        config=SolverConfig(),
    )


async def _snapshot_overlap_guard_db(session_factory: Any) -> dict[str, Any]:
    """Captures authoritative DB state on an independent session to verify 0 mutations."""
    import json

    from sqlalchemy import select

    from src.database import (
        ARCHIVE_SNAPSHOTS_META_ID,
        EMAIL_SETTINGS_META_ID,
        PAYLOAD_JSON_KEY,
        PRIMARY_ACTIVE_META_ID,
        STACKED_BLOCKS_META_ID,
        ActiveScheduleMetadataORM,
        AssignmentRecordORM,
        CycleDateConfigORM,
        HistoricalCycleRecordORM,
    )

    async with session_factory() as sess:
        cd_row = await sess.get(CycleDateConfigORM, 1)
        cd_snap = (
            (cd_row.week1_start.isoformat(), int(cd_row.cycle_length_days))
            if cd_row is not None
            else None
        )
        assigns = [
            (int(r.day_idx), r.calendar_date, r.vehicle, r.shift, r.driver)
            for r in (
                await sess.execute(
                    select(AssignmentRecordORM).order_by(
                        AssignmentRecordORM.day_idx,
                        AssignmentRecordORM.vehicle,
                        AssignmentRecordORM.shift,
                    )
                )
            )
            .scalars()
            .all()
        ]
        meta1 = await sess.get(ActiveScheduleMetadataORM, PRIMARY_ACTIVE_META_ID)
        meta1_snap = (
            (meta1.status, dict(meta1.grid_lookup_serialized or {}))
            if meta1 is not None
            else None
        )
        meta3 = await sess.get(ActiveScheduleMetadataORM, STACKED_BLOCKS_META_ID)
        stacked_snap: list[tuple[str, str]] = []
        if meta3 is not None and PAYLOAD_JSON_KEY in (
            meta3.grid_lookup_serialized or {}
        ):
            raw_blocks = json.loads(meta3.grid_lookup_serialized[PAYLOAD_JSON_KEY]).get(
                "blocks", []
            )
            stacked_snap = [
                (
                    str(
                        b.get("block_id")
                        or (b.get("cycle_dates") or {}).get("week1_start", "")
                    ),
                    str(b.get("status", "")),
                )
                for b in raw_blocks
            ]
        meta4 = await sess.get(ActiveScheduleMetadataORM, ARCHIVE_SNAPSHOTS_META_ID)
        meta4_snap = (
            dict(meta4.grid_lookup_serialized or {}) if meta4 is not None else None
        )
        meta5 = await sess.get(ActiveScheduleMetadataORM, EMAIL_SETTINGS_META_ID)
        meta5_snap = (
            dict(meta5.grid_lookup_serialized or {}) if meta5 is not None else None
        )
        hist_labels = [
            r.cycle_label
            for r in (
                await sess.execute(
                    select(HistoricalCycleRecordORM).order_by(
                        HistoricalCycleRecordORM.record_id
                    )
                )
            )
            .scalars()
            .all()
        ]
        return {
            "cycle_dates": cd_snap,
            "assignments": assigns,
            "meta1": meta1_snap,
            "stacked": stacked_snap,
            "meta4": meta4_snap,
            "meta5": meta5_snap,
            "history": hist_labels,
        }


async def _seed_primary_and_stacked_blocks(
    session_factory: Any,
    primary_res: ScheduleResult,
    stacked_results: list[ScheduleResult],
    mgr_ctx: AuthContext,
) -> list[dict[str, Any]]:
    """Seeds Primary (`save_persistent_app_state`) and `Meta(3)` stacked blocks in SQLite."""
    import json
    from datetime import UTC, datetime

    from src.database import (
        PAYLOAD_JSON_KEY,
        STACKED_BLOCKS_META_ID,
        ActiveScheduleMetadataORM,
    )
    from src.history_store import save_persistent_app_state
    from src.serialization import _serialize_schedule_result

    serialized_blocks = [
        _serialize_schedule_result(
            blk, block_label=f"Cycle: {blk.cycle_dates.window_summary}"
        )
        for blk in stacked_results
    ]
    async with session_factory() as seed_sess:
        await save_persistent_app_state(
            fleet=primary_res.fleet,
            drivers=primary_res.driver_profiles,
            system_params=primary_res.system_params,
            cycle_dates=primary_res.cycle_dates,
            config=primary_res.config,
            schedule_result=primary_res,
            session=seed_sess,
            auth_context=mgr_ctx,
        )
        existing_m3 = await seed_sess.get(
            ActiveScheduleMetadataORM, STACKED_BLOCKS_META_ID
        )
        encoded = {PAYLOAD_JSON_KEY: json.dumps({"blocks": serialized_blocks})}
        if existing_m3 is not None:
            existing_m3.status = f"STACKED_BLOCKS ({len(serialized_blocks)})"
            existing_m3.grid_lookup_serialized = encoded
            existing_m3.saved_at = datetime.now(UTC)
        else:
            seed_sess.add(
                ActiveScheduleMetadataORM(
                    id=STACKED_BLOCKS_META_ID,
                    status=f"STACKED_BLOCKS ({len(serialized_blocks)})",
                    grid_lookup_serialized=encoded,
                    driver_lookup_serialized={},
                    saved_at=datetime.now(UTC),
                )
            )
        await seed_sess.commit()
    return serialized_blocks


def _make_lock_spying_db_ctx(session_factory: Any, lock_events: list[str]) -> Any:
    """Returns a `get_db_session` replacement that records D-008 `FOR UPDATE` lock order."""
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _spied_ctx():
        async with session_factory() as sess:
            orig_execute = sess.execute

            async def _wrapped_execute(
                statement: Any, *args: Any, **kwargs: Any
            ) -> Any:
                is_for_update = getattr(statement, "_for_update_arg", None) is not None
                if is_for_update:
                    compiled = str(
                        statement.compile(compile_kwargs={"literal_binds": True})
                    ).upper()
                    if "SYSTEM_CONSTRAINT_PARAMS" in compiled:
                        lock_events.append("LOCK:system_constraint_params(1)")
                    elif "ACTIVE_SCHEDULE_METADATA" in compiled:
                        for row_id in (1, 2, 3, 4, 5):
                            if f"ID = {row_id}" in compiled:
                                lock_events.append(f"LOCK:meta({row_id})")
                                break
                    elif "CYCLE_DATE_CONFIGS" in compiled:
                        lock_events.append("LOCK:cycle_date_configs(1)")
                return await orig_execute(statement, *args, **kwargs)

            sess.execute = _wrapped_execute  # type: ignore[method-assign]
            yield sess

    return _spied_ctx


@pytest.mark.asyncio
async def test_draft_primary_publish_overlap_rejected_with_zero_db_mutations(
    async_db_engine: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Draft Primary publish overlapping a live stacked block is rejected with 0 DB mutations in D-008 order."""
    from unittest.mock import AsyncMock

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    primary_res = _make_task10_schedule_result(
        date(2026, 10, 25), status="LIVE_PRIMARY"
    )
    stacked_res = _make_task10_schedule_result(date(2026, 11, 8), status="LIVE_STACKED")
    raw_stacked = await _seed_primary_and_stacked_blocks(
        session_factory, primary_res, [stacked_res], mgr_ctx
    )
    before = await _snapshot_overlap_guard_db(session_factory)

    state = _FakeSessionState(
        schedule_result=primary_res,
        fleet=primary_res.fleet,
        drivers=primary_res.driver_profiles,
        stacked_blocks_raw=raw_stacked,
    )
    lock_events: list[str] = []
    pending_coros: list[Any] = []

    monkeypatch.setattr(sm, "st", _FakeStreamlit(state))
    monkeypatch.setattr(sm, "init_db", AsyncMock())
    monkeypatch.setattr(
        sm, "get_db_session", _make_lock_spying_db_ctx(session_factory, lock_events)
    )
    monkeypatch.setattr(sm, "run_async", lambda coro: pending_coros.append(coro) or {})
    monkeypatch.setattr(sm, "_refresh_session_cache_from_db", lambda **_kw: None)

    overlapping_draft = _make_task10_schedule_result(
        date(2026, 11, 1), status="DRAFT_OVERLAP", driver_name="Bob"
    )
    sm._activate_schedule_result_as_primary(
        overlapping_draft,
        archive_outgoing=True,
        outgoing_label="Outgoing Primary",
        auth_context=mgr_ctx,
    )
    assert len(pending_coros) == 1
    with pytest.raises(ValueError, match="overlaps published stacked block"):
        await pending_coros.pop()

    after = await _snapshot_overlap_guard_db(session_factory)
    assert after == before
    assert lock_events[:3] == [
        "LOCK:system_constraint_params(1)",
        "LOCK:meta(1)",
        "LOCK:meta(3)",
    ]


@pytest.mark.asyncio
async def test_past_schedule_restore_overlap_rejected_with_zero_db_mutations(
    async_db_engine: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Past schedule restore overlapping a live stacked block (partial or exact without removal) is rejected with 0 DB mutations."""
    from unittest.mock import AsyncMock

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    primary_res = _make_task10_schedule_result(
        date(2026, 10, 25), status="LIVE_PRIMARY"
    )
    stacked_res = _make_task10_schedule_result(date(2026, 11, 8), status="LIVE_STACKED")
    raw_stacked = await _seed_primary_and_stacked_blocks(
        session_factory, primary_res, [stacked_res], mgr_ctx
    )
    before = await _snapshot_overlap_guard_db(session_factory)

    state = _FakeSessionState(
        schedule_result=primary_res,
        fleet=primary_res.fleet,
        drivers=primary_res.driver_profiles,
        stacked_blocks_raw=raw_stacked,
    )
    lock_events: list[str] = []
    pending_coros: list[Any] = []
    monkeypatch.setattr(sm, "st", _FakeStreamlit(state))
    monkeypatch.setattr(sm, "init_db", AsyncMock())
    monkeypatch.setattr(
        sm, "get_db_session", _make_lock_spying_db_ctx(session_factory, lock_events)
    )
    monkeypatch.setattr(sm, "run_async", lambda coro: pending_coros.append(coro) or {})
    monkeypatch.setattr(sm, "_refresh_session_cache_from_db", lambda **_kw: None)

    # 1. Partial overlap with stacked block Nov 08 - Nov 21
    partial_past = _make_task10_schedule_result(
        date(2026, 11, 15), status="RESTORED_PARTIAL", driver_name="Bob"
    )
    sm._activate_schedule_result_as_primary(
        partial_past,
        archive_outgoing=True,
        preserve_active_roster_profiles=True,
        auth_context=mgr_ctx,
    )
    assert len(pending_coros) == 1
    with pytest.raises(ValueError, match="overlaps published stacked block"):
        await pending_coros.pop()
    assert await _snapshot_overlap_guard_db(session_factory) == before

    # 2. Exact-start overlap when remove_from_stacked_if_present=False
    exact_past = _make_task10_schedule_result(
        date(2026, 11, 8), status="RESTORED_EXACT", driver_name="Bob"
    )
    sm._activate_schedule_result_as_primary(
        exact_past,
        archive_outgoing=True,
        remove_from_stacked_if_present=False,
        preserve_active_roster_profiles=True,
        auth_context=mgr_ctx,
    )
    assert len(pending_coros) == 1
    with pytest.raises(ValueError, match="overlaps published stacked block"):
        await pending_coros.pop()
    assert await _snapshot_overlap_guard_db(session_factory) == before


@pytest.mark.asyncio
async def test_stacked_promotion_rejects_overlap_with_other_stacked_and_allows_clean_promotion(
    async_db_engine: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Promoting a stacked block rejects when it overlaps ANOTHER remaining stacked block (0 DB mutations),
    and succeeds cleanly when non-overlapping with remaining stacked blocks (atomically pruning itself).
    """
    from unittest.mock import AsyncMock

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    primary_res = _make_task10_schedule_result(
        date(2026, 10, 25), status="LIVE_PRIMARY"
    )
    stk_b1 = _make_task10_schedule_result(
        date(2026, 11, 8), status="STACKED_B1", driver_name="Bob"
    )
    stk_b2_overlap = _make_task10_schedule_result(
        date(2026, 11, 15), status="STACKED_B2_OVERLAP"
    )

    # Case A: Legacy DB has two overlapping stacked blocks B1 (Nov 08-21) & B2 (Nov 15-28)
    raw_overlap = await _seed_primary_and_stacked_blocks(
        session_factory, primary_res, [stk_b1, stk_b2_overlap], mgr_ctx
    )
    before_overlap = await _snapshot_overlap_guard_db(session_factory)

    state = _FakeSessionState(
        schedule_result=primary_res,
        fleet=primary_res.fleet,
        drivers=primary_res.driver_profiles,
        stacked_blocks_raw=raw_overlap,
    )
    lock_events: list[str] = []
    pending_coros: list[Any] = []
    monkeypatch.setattr(sm, "st", _FakeStreamlit(state))
    monkeypatch.setattr(sm, "init_db", AsyncMock())
    monkeypatch.setattr(
        sm, "get_db_session", _make_lock_spying_db_ctx(session_factory, lock_events)
    )
    monkeypatch.setattr(sm, "run_async", lambda coro: pending_coros.append(coro) or {})
    monkeypatch.setattr(sm, "_refresh_session_cache_from_db", lambda **_kw: None)

    sm._activate_schedule_result_as_primary(
        stk_b1,
        archive_outgoing=True,
        outgoing_label="Outgoing Before Conflict",
        remove_from_stacked_if_present=True,
        preserve_active_roster_profiles=False,
        auth_context=mgr_ctx,
    )
    assert len(pending_coros) == 1
    with pytest.raises(ValueError, match="Nov 15, 2026"):
        await pending_coros.pop()
    assert await _snapshot_overlap_guard_db(session_factory) == before_overlap

    # Case B: Non-overlapping stacked blocks B1 (Nov 08-21) & B3 (Nov 22-Dec 05) -> clean promotion
    stk_b3_clean = _make_task10_schedule_result(
        date(2026, 11, 22), status="STACKED_B3_CLEAN"
    )
    raw_clean = await _seed_primary_and_stacked_blocks(
        session_factory, primary_res, [stk_b1, stk_b3_clean], mgr_ctx
    )
    state["stacked_blocks_raw"] = raw_clean
    lock_events.clear()

    sm._activate_schedule_result_as_primary(
        stk_b1,
        archive_outgoing=True,
        outgoing_label="Archived Oct 25 Primary",
        remove_from_stacked_if_present=True,
        preserve_active_roster_profiles=False,
        auth_context=mgr_ctx,
    )
    assert len(pending_coros) == 1
    await pending_coros.pop()

    after_clean = await _snapshot_overlap_guard_db(session_factory)
    assert after_clean["cycle_dates"] == ("2026-11-08", 14)
    assert after_clean["stacked"] == [("2026-11-22", "STACKED_B3_CLEAN")]
    assert "Archived Oct 25 Primary" in after_clean["history"]


@pytest.mark.asyncio
async def test_excel_import_overlap_rejected_with_zero_db_mutations(
    async_db_engine: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Excel import overlapping a live stacked block (partial or exact) is rejected with 0 DB mutations in D-008 order."""
    from unittest.mock import AsyncMock

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    primary_res = _make_task10_schedule_result(
        date(2026, 10, 25), status="LIVE_PRIMARY"
    )
    stacked_res = _make_task10_schedule_result(date(2026, 11, 8), status="LIVE_STACKED")
    raw_stacked = await _seed_primary_and_stacked_blocks(
        session_factory, primary_res, [stacked_res], mgr_ctx
    )
    before = await _snapshot_overlap_guard_db(session_factory)

    state = _FakeSessionState(
        schedule_result=primary_res,
        fleet=primary_res.fleet,
        drivers=primary_res.driver_profiles,
        stacked_blocks_raw=raw_stacked,
    )
    lock_events: list[str] = []
    pending_coros: list[Any] = []
    monkeypatch.setattr(sm, "st", _FakeStreamlit(state))
    monkeypatch.setattr(sm, "init_db", AsyncMock())
    monkeypatch.setattr(
        sm, "get_db_session", _make_lock_spying_db_ctx(session_factory, lock_events)
    )
    monkeypatch.setattr(sm, "run_async", lambda coro: pending_coros.append(coro))
    monkeypatch.setattr(sm, "_refresh_session_cache_from_db", lambda **_kw: None)

    # 1. Partial overlap import -> rejected with 0 DB mutations
    partial_import = _make_task10_schedule_result(
        date(2026, 11, 15), status="IMPORTED_PARTIAL", driver_name="Bob"
    )
    sm._apply_imported_excel_schedule(
        partial_import,
        also_archive_and_sync_history=True,
        archive_label="Should Not Archive",
        archive_notes="Overlap test",
        auth_context=mgr_ctx,
    )
    assert len(pending_coros) == 1
    with pytest.raises(ValueError, match="overlaps published stacked block"):
        await pending_coros.pop()
    assert await _snapshot_overlap_guard_db(session_factory) == before
    assert lock_events[:3] == [
        "LOCK:system_constraint_params(1)",
        "LOCK:meta(1)",
        "LOCK:meta(3)",
    ]

    # 2. Exact-start overlap import -> rejected (Excel import does not prune stacked blocks)
    exact_import = _make_task10_schedule_result(
        date(2026, 11, 8), status="IMPORTED_EXACT", driver_name="Bob"
    )
    sm._apply_imported_excel_schedule(
        exact_import,
        also_archive_and_sync_history=False,
        archive_label="",
        archive_notes="",
        auth_context=mgr_ctx,
    )
    assert len(pending_coros) == 1
    with pytest.raises(ValueError, match="overlaps published stacked block"):
        await pending_coros.pop()
    assert await _snapshot_overlap_guard_db(session_factory) == before

    # 3. Non-overlapping import (Oct 11 - Oct 24) -> succeeds cleanly
    clean_import = _make_task10_schedule_result(
        date(2026, 10, 11), status="IMPORTED_CLEAN", driver_name="Bob"
    )
    sm._apply_imported_excel_schedule(
        clean_import,
        also_archive_and_sync_history=False,
        archive_label="",
        archive_notes="",
        auth_context=mgr_ctx,
    )
    assert len(pending_coros) == 1
    await pending_coros.pop()
    after_clean = await _snapshot_overlap_guard_db(session_factory)
    assert after_clean["cycle_dates"] == ("2026-10-11", 14)
    assert after_clean["stacked"] == [("2026-11-08", "LIVE_STACKED")]


@pytest.mark.asyncio
async def test_stale_session_concurrent_stack_race_rejected_inside_db_lock(
    async_db_engine: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Concurrent stale-session stack races against live DB Primary (`CycleDateConfigORM(1)`)
    or live DB Stacked (`Meta(3)`) are rejected inside the D-008 DB lock with 0 DB mutations,
    while exact-start in-place stacked replacement succeeds.
    """
    from unittest.mock import AsyncMock

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    primary_oct25 = _make_task10_schedule_result(
        date(2026, 10, 25), status="LIVE_PRIMARY"
    )
    concurrent_stacked_nov15 = _make_task10_schedule_result(
        date(2026, 11, 15), status="CONCURRENT_STACKED"
    )
    await _seed_primary_and_stacked_blocks(
        session_factory, primary_oct25, [concurrent_stacked_nov15], mgr_ctx
    )
    before_stacked_race = await _snapshot_overlap_guard_db(session_factory)

    # Manager B's stale session does NOT know about `concurrent_stacked_nov15`
    stale_state = _FakeSessionState(
        schedule_result=primary_oct25,
        fleet=primary_oct25.fleet,
        drivers=primary_oct25.driver_profiles,
        stacked_blocks_raw=[],
    )
    lock_events: list[str] = []
    pending_coros: list[Any] = []
    monkeypatch.setattr(sm, "st", _FakeStreamlit(stale_state))
    monkeypatch.setattr(sm, "init_db", AsyncMock())
    monkeypatch.setattr(
        sm, "get_db_session", _make_lock_spying_db_ctx(session_factory, lock_events)
    )
    monkeypatch.setattr(sm, "run_async", lambda coro: pending_coros.append(coro) or [])
    monkeypatch.setattr(sm, "_refresh_session_cache_from_db", lambda **_kw: None)

    # Case A: Stale session attempts to stack Nov 08 - Nov 21 -> overlaps live DB stacked Nov 15 - Nov 28
    cand_nov08 = _make_task10_schedule_result(date(2026, 11, 8), status="RACE_STACK")
    sm._add_or_update_stacked_schedule_block(cand_nov08, auth_context=mgr_ctx)
    assert len(pending_coros) == 1
    with pytest.raises(ValueError, match="partially overlaps the stacked block"):
        await pending_coros.pop()
    assert await _snapshot_overlap_guard_db(session_factory) == before_stacked_race
    assert lock_events[:4] == [
        "LOCK:system_constraint_params(1)",
        "LOCK:meta(1)",
        "LOCK:cycle_date_configs(1)",
        "LOCK:meta(3)",
    ]

    # Case B: Live DB Primary moved concurrently to Nov 08 - Nov 21 while stale session still sees Oct 25
    primary_nov08 = _make_task10_schedule_result(
        date(2026, 11, 8), status="CONCURRENT_PRIMARY"
    )
    await _seed_primary_and_stacked_blocks(session_factory, primary_nov08, [], mgr_ctx)
    before_primary_race = await _snapshot_overlap_guard_db(session_factory)
    lock_events.clear()

    sm._add_or_update_stacked_schedule_block(cand_nov08, auth_context=mgr_ctx)
    assert len(pending_coros) == 1
    with pytest.raises(ValueError, match="overlaps the live Primary Active"):
        await pending_coros.pop()
    assert await _snapshot_overlap_guard_db(session_factory) == before_primary_race

    # Case C: Live DB Primary is Oct 25 and Stacked is Nov 08; stale session updates Nov 08 in place
    existing_nov08 = _make_task10_schedule_result(date(2026, 11, 8), status="OLD_STK")
    await _seed_primary_and_stacked_blocks(
        session_factory, primary_oct25, [existing_nov08], mgr_ctx
    )
    updated_nov08 = _make_task10_schedule_result(
        date(2026, 11, 8), status="UPDATED_STK"
    )
    sm._add_or_update_stacked_schedule_block(updated_nov08, auth_context=mgr_ctx)
    assert len(pending_coros) == 1
    await pending_coros.pop()
    after_inplace = await _snapshot_overlap_guard_db(session_factory)
    assert after_inplace["stacked"] == [("2026-11-08", "UPDATED_STK")]


@pytest.mark.parametrize(
    ("role_label", "denied_ctx"),
    [
        ("unauthenticated", AuthContext.unauthenticated()),
        (
            "driver_with_pin",
            AuthContext.driver(
                passcode_version=1,
                driver_name="Alice",
                driver_pin_verified=True,
                driver_pin_version=1,
            ),
        ),
        ("absent_none", None),
    ],
)
@pytest.mark.asyncio
async def test_schedule_manager_write_paths_auth_denied_zero_db_mutations(
    role_label: str,
    denied_ctx: AuthContext | None,
    async_db_engine: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unauthenticated, Driver, and absent non-manager contexts fail closed with 0 DB mutations on all 4 write paths."""
    from unittest.mock import AsyncMock

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from src.auth import AuthorizationError

    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    primary_res = _make_task10_schedule_result(
        date(2026, 10, 25), status="LIVE_PRIMARY"
    )
    stacked_res = _make_task10_schedule_result(date(2026, 11, 8), status="LIVE_STACKED")
    raw_stacked = await _seed_primary_and_stacked_blocks(
        session_factory, primary_res, [stacked_res], mgr_ctx
    )
    before = await _snapshot_overlap_guard_db(session_factory)

    state = _FakeSessionState(
        schedule_result=primary_res,
        fleet=primary_res.fleet,
        drivers=primary_res.driver_profiles,
        stacked_blocks_raw=raw_stacked,
    )
    pending_coros: list[Any] = []
    monkeypatch.setattr(sm, "st", _FakeStreamlit(state))
    monkeypatch.setattr(sm, "init_db", AsyncMock())
    monkeypatch.setattr(
        sm,
        "get_db_session",
        _make_lock_spying_db_ctx(session_factory, []),
    )
    monkeypatch.setattr(sm, "run_async", lambda coro: pending_coros.append(coro))
    monkeypatch.setattr(sm, "_refresh_session_cache_from_db", lambda **_kw: None)
    monkeypatch.setattr(
        "src.auth.get_current_auth_context",
        lambda **_kw: AuthContext.unauthenticated(),
    )

    candidate = _make_task10_schedule_result(date(2026, 11, 22), status="UNAUTHORIZED")
    with pytest.raises(AuthorizationError):
        sm._add_or_update_stacked_schedule_block(candidate, auth_context=denied_ctx)
    with pytest.raises(AuthorizationError):
        sm._activate_schedule_result_as_primary(candidate, auth_context=denied_ctx)
    with pytest.raises(AuthorizationError):
        sm._apply_imported_excel_schedule(
            candidate, False, "", "", auth_context=denied_ctx
        )
    with pytest.raises(AuthorizationError):
        sm._remove_stacked_schedule_block("2026-11-08", auth_context=denied_ctx)

    assert pending_coros == [], f"Unexpected DB coroutine for {role_label}"
    assert await _snapshot_overlap_guard_db(session_factory) == before


@pytest.mark.asyncio
async def test_remove_stacked_schedule_block_always_succeeds_on_overlapping_legacy_db_state(
    async_db_engine: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    CRITICAL GUARDRAIL 2: `_remove_stacked_schedule_block` MUST NEVER be blocked by overlap guards,
    allowing managers to safely unpublish conflicting legacy overlapping blocks and then promote cleanly.
    """
    from unittest.mock import AsyncMock

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    primary_res = _make_task10_schedule_result(
        date(2026, 10, 25), status="LIVE_PRIMARY"
    )
    legacy_overlap_with_primary = _make_task10_schedule_result(
        date(2026, 11, 1), status="LEGACY_OVERLAP"
    )
    stacked_next = _make_task10_schedule_result(
        date(2026, 11, 8), status="STACKED_NEXT", driver_name="Bob"
    )

    # Seed legacy overlapping DB: Primary Oct 25-Nov 7 overlaps stacked Nov 01-14 which overlaps stacked Nov 08-21
    raw_legacy = await _seed_primary_and_stacked_blocks(
        session_factory,
        primary_res,
        [legacy_overlap_with_primary, stacked_next],
        mgr_ctx,
    )
    state = _FakeSessionState(
        schedule_result=primary_res,
        fleet=primary_res.fleet,
        drivers=primary_res.driver_profiles,
        stacked_blocks_raw=raw_legacy,
    )
    pending_coros: list[Any] = []
    monkeypatch.setattr(sm, "st", _FakeStreamlit(state))
    monkeypatch.setattr(sm, "init_db", AsyncMock())
    monkeypatch.setattr(
        sm, "get_db_session", _make_lock_spying_db_ctx(session_factory, [])
    )
    monkeypatch.setattr(sm, "run_async", lambda coro: pending_coros.append(coro) or {})
    monkeypatch.setattr(sm, "_refresh_session_cache_from_db", lambda **_kw: None)

    # Unpublishing the conflicting legacy block MUST always succeed
    sm._remove_stacked_schedule_block("2026-11-01", auth_context=mgr_ctx)
    assert len(pending_coros) == 1
    await pending_coros.pop()

    after_remove = await _snapshot_overlap_guard_db(session_factory)
    assert after_remove["stacked"] == [("2026-11-08", "STACKED_NEXT")]

    # Once the conflicting legacy block is unpublished, promoting Nov 08-21 succeeds cleanly
    sm._activate_schedule_result_as_primary(
        stacked_next,
        archive_outgoing=False,
        remove_from_stacked_if_present=True,
        auth_context=mgr_ctx,
    )
    assert len(pending_coros) == 1
    await pending_coros.pop()

    after_promote = await _snapshot_overlap_guard_db(session_factory)
    assert after_promote["cycle_dates"] == ("2026-11-08", 14)
    assert after_promote["stacked"] == []


@pytest.mark.asyncio
async def test_summary_only_archive_rejected_by_activate_and_stack_with_zero_db_mutations(
    async_db_engine: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Summary-only archives (no fleet/grid snapshot) MUST fail closed with `ValueError`
    in both `_activate_schedule_result_as_primary` and `_add_or_update_stacked_schedule_block`
    BEFORE any DB write or session-state mutation (`vehicle_specs`, `assignment_records`,
    `ActiveScheduleMetadataORM(1, 3, 4, 5)` remain untouched), while fail-closed auth
    still takes precedence for non-managers.
    """
    import json
    from unittest.mock import AsyncMock

    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from src.auth import AuthorizationError
    from src.database import (
        EMAIL_SETTINGS_META_ID,
        PAYLOAD_JSON_KEY,
        ActiveScheduleMetadataORM,
        VehicleSpecORM,
    )
    from src.models import HistoricalCycleRecord
    from src.serialization import _reconstruct_schedule_from_history_record

    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    primary_res = _make_task10_schedule_result(
        date(2026, 10, 25), status="LIVE_PRIMARY"
    )
    stacked_res = _make_task10_schedule_result(date(2026, 11, 8), status="LIVE_STACKED")
    raw_stacked = await _seed_primary_and_stacked_blocks(
        session_factory, primary_res, [stacked_res], mgr_ctx
    )
    async with session_factory() as seed_sess:
        seed_sess.add(
            ActiveScheduleMetadataORM(
                id=EMAIL_SETTINGS_META_ID,
                status="EMAIL_SETTINGS",
                grid_lookup_serialized={
                    PAYLOAD_JSON_KEY: json.dumps(
                        {
                            "vehicle_crew_sizes": {"101": 1},
                            "driver_two_person_qualified": {
                                "Alice": False,
                                "Bob": False,
                            },
                            "driver_fill_in": {"Alice": False, "Bob": False},
                        }
                    )
                },
                driver_lookup_serialized={},
            )
        )
        await seed_sess.commit()

    async def _snapshot_with_vehicles() -> dict[str, Any]:
        base = await _snapshot_overlap_guard_db(session_factory)
        async with session_factory() as sess:
            v_rows = (
                (
                    await sess.execute(
                        select(VehicleSpecORM).order_by(VehicleSpecORM.vehicle_id)
                    )
                )
                .scalars()
                .all()
            )
            base["vehicles"] = [
                (v.vehicle_id, v.status, int(v.shifts_per_day)) for v in v_rows
            ]
        return base

    before = await _snapshot_with_vehicles()
    assert before["vehicles"] == [("101", "Active", 2)]

    summary_rec = HistoricalCycleRecord(
        record_id="cycle-summary-2026-10-11",
        cycle_label="Prior 2-Week Cycle: Oct 11, 2026 – Oct 24, 2026",
        saved_at="2026-10-24T17:30:00+00:00",
        driver_shift_counts={"Alice": 8, "Bob": 6},
        driver_targets={"Alice": 8, "Bob": 8},
        grid_lookup_serialized={},
        notes="Summary-only seeded archive",
    )
    summary_res = _reconstruct_schedule_from_history_record(
        summary_rec,
        ext_snapshots={},
        base_fleet=primary_res.fleet,
        base_drivers=primary_res.driver_profiles,
        base_sys_params=primary_res.system_params,
        base_config=primary_res.config,
    )
    assert summary_res.fleet == []
    assert summary_res.grid_lookup == {}

    state = _FakeSessionState(
        schedule_result=primary_res,
        fleet=primary_res.fleet,
        drivers=primary_res.driver_profiles,
        stacked_blocks_raw=deepcopy(raw_stacked),
        vehicle_crew_sizes={"101": 1},
        driver_two_person_qualified={"Alice": False, "Bob": False},
        driver_fill_in={"Alice": False, "Bob": False},
    )
    pending_coros: list[Any] = []
    monkeypatch.setattr(sm, "st", _FakeStreamlit(state))
    monkeypatch.setattr(sm, "init_db", AsyncMock())
    monkeypatch.setattr(
        sm, "get_db_session", _make_lock_spying_db_ctx(session_factory, [])
    )
    monkeypatch.setattr(sm, "run_async", lambda coro: pending_coros.append(coro))
    monkeypatch.setattr(sm, "_refresh_session_cache_from_db", lambda **_kw: None)

    # 1. Fail-closed auth still precedes ValueError for non-managers
    driver_ctx = AuthContext.driver(passcode_version=1, driver_name="Alice")
    with pytest.raises(AuthorizationError):
        sm._activate_schedule_result_as_primary(summary_res, auth_context=driver_ctx)
    with pytest.raises(AuthorizationError):
        sm._add_or_update_stacked_schedule_block(summary_res, auth_context=driver_ctx)
    assert pending_coros == []

    # 2. Activating summary-only archive (even if caller overwrote status) raises ValueError with 0 DB/session mutations
    activate_copy = deepcopy(summary_res)
    activate_copy.status = f"ACTIVE (Restored from {summary_rec.cycle_label})"
    with pytest.raises(ValueError, match="(?i)summary-only|fleet"):
        sm._activate_schedule_result_as_primary(
            activate_copy,
            archive_outgoing=True,
            preserve_active_roster_profiles=True,
            auth_context=mgr_ctx,
        )
    assert pending_coros == []
    assert state["vehicle_crew_sizes"] == {"101": 1}
    assert state["stacked_blocks_raw"] == raw_stacked
    assert await _snapshot_with_vehicles() == before

    # 3. Stacking summary-only archive (even with driver_fill_in updates and rewritten status) raises ValueError with 0 DB/session mutations
    stack_copy = deepcopy(summary_res)
    stack_copy.status = f"ACTIVE BLOCK ({summary_rec.cycle_label})"
    with pytest.raises(ValueError, match="(?i)summary-only|fleet"):
        sm._add_or_update_stacked_schedule_block(
            stack_copy,
            block_label=summary_rec.cycle_label,
            notes=summary_rec.notes,
            driver_fill_in={"Alice": True},
            auth_context=mgr_ctx,
        )
    assert pending_coros == []
    assert state["driver_fill_in"] == {"Alice": False, "Bob": False}
    assert state["stacked_blocks_raw"] == raw_stacked
    assert await _snapshot_with_vehicles() == before
