"""Unit & UI regression tests for Availability Rules & Call-Out Stats tabs (Task 19)."""

from __future__ import annotations

import asyncio
from datetime import date
from typing import Any, Self

import pandas as pd
import pytest

from src.auth import AuthContext
from src.models import (
    CycleDateConfig,
    DriverProfile,
    HistoricalCycleRecord,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
)
from src.ui import availability_rules_tab as rules_mod
from src.ui import callout_stats_tab as stats_mod
from src.ui import components as components_mod
from src.ui import draft_sandbox_tab as draft_mod
from src.ui import individual_schedule as indiv_mod
from src.ui import master_board as master_mod
from src.ui import past_schedules_tab as past_mod


class _DummyCtx:
    """No-op context manager standing in for Streamlit columns/containers/expanders."""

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
        selectbox_values: dict[str, Any] | None = None,
        radio_values: dict[str, Any] | None = None,
        multiselect_values: dict[str, list[str]] | None = None,
        text_input_values: dict[str, str] | None = None,
        date_input_values: dict[str, date] | None = None,
        checkbox_values: dict[str, bool] | None = None,
        button_clicks: dict[str, bool] | None = None,
    ) -> None:
        self.session_state = session_state
        self.selectbox_values = selectbox_values or {}
        self.radio_values = radio_values or {}
        self.multiselect_values = multiselect_values or {}
        self.text_input_values = text_input_values or {}
        self.date_input_values = date_input_values or {}
        self.button_clicks = button_clicks or {}
        self.errors: list[str] = []
        self.warnings: list[str] = []
        self.successes: list[str] = []
        self.infos: list[str] = []
        self.captions: list[str] = []
        self.markdown_calls: list[str] = []
        self.expander_calls: list[dict[str, Any]] = []
        self.dataframe_calls: list[pd.DataFrame] = []
        self.rerun_count = 0
        self.data_editor_calls: dict[str, dict[str, Any]] = {}
        self.selectbox_calls: list[dict[str, Any]] = []
        self.multiselect_calls: list[dict[str, Any]] = []
        self.checkbox_calls: list[dict[str, Any]] = []
        self.date_input_calls: list[dict[str, Any]] = []
        self.button_calls: list[dict[str, Any]] = []
        self.checkbox_values: dict[str, bool] = dict(checkbox_values or {})

    def subheader(self, _msg: str, **_kwargs: Any) -> None:
        pass

    def markdown(self, msg: str, **_kwargs: Any) -> None:
        self.markdown_calls.append(msg)

    def caption(self, msg: str, **_kwargs: Any) -> None:
        self.captions.append(msg)

    def divider(self) -> None:
        pass

    def file_uploader(self, _label: str, **_kwargs: Any) -> Any:
        return None

    def download_button(self, *_args: Any, **_kwargs: Any) -> bool:
        return False

    def write(self, _msg: Any, **_kwargs: Any) -> None:
        pass

    def info(self, msg: str, **_kwargs: Any) -> None:
        self.infos.append(msg)

    def warning(self, msg: str, **_kwargs: Any) -> None:
        self.warnings.append(msg)

    def error(self, msg: str, **_kwargs: Any) -> None:
        self.errors.append(msg)

    def success(self, msg: str, **_kwargs: Any) -> None:
        self.successes.append(msg)

    def columns(self, spec: Any) -> list[_DummyCtx]:
        count = spec if isinstance(spec, int) else len(spec)
        return [_DummyCtx() for _ in range(count)]

    def container(self, **_kwargs: Any) -> _DummyCtx:
        return _DummyCtx()

    def expander(self, label: str, **kwargs: Any) -> _DummyCtx:
        self.expander_calls.append(
            {"label": label, "expanded": bool(kwargs.get("expanded", False))}
        )
        return _DummyCtx()

    def tabs(self, labels: list[str]) -> list[_DummyCtx]:
        return [_DummyCtx() for _ in labels]

    def selectbox(self, label: str, options: list[Any], **kwargs: Any) -> Any:
        key = str(kwargs.get("key", ""))
        self.selectbox_calls.append(
            {
                "label": label,
                "options": list(options),
                "format_func": kwargs.get("format_func"),
                "index": int(kwargs.get("index", 0)),
                "key": key,
            }
        )
        if key in self.selectbox_values:
            return self.selectbox_values[key]
        idx = int(kwargs.get("index", 0))
        return options[idx]

    def radio(self, _label: str, options: list[Any], **kwargs: Any) -> Any:
        key = str(kwargs.get("key", ""))
        if key in self.radio_values:
            return self.radio_values[key]
        return options[0]

    def multiselect(self, label: str, options: list[str], **kwargs: Any) -> list[str]:
        key = str(kwargs.get("key", ""))
        default = list(kwargs.get("default", []))
        self.multiselect_calls.append(
            {"label": label, "options": list(options), "default": default, "key": key}
        )
        if key in self.multiselect_values:
            return list(self.multiselect_values[key])
        return default

    def date_input(self, label: str, value: date, **kwargs: Any) -> date:
        key = str(kwargs.get("key", ""))
        chosen = self.date_input_values.get(key, value)
        self.date_input_calls.append({"label": label, "value": chosen, "key": key})
        return chosen

    def text_input(self, _label: str, **kwargs: Any) -> str:
        key = str(kwargs.get("key", ""))
        return self.text_input_values.get(key, "")

    def number_input(self, _label: str, **kwargs: Any) -> Any:
        return kwargs.get("value", 0)

    def checkbox(self, label: str, value: bool = False, **kwargs: Any) -> bool:
        key = str(kwargs.get("key", ""))
        eff_val = self.checkbox_values.get(key, bool(value))
        self.checkbox_calls.append(
            {
                "label": label,
                "value": eff_val,
                "disabled": kwargs.get("disabled", False),
                "key": kwargs.get("key"),
            }
        )
        return bool(eff_val)

    def data_editor(self, df: pd.DataFrame, **kwargs: Any) -> pd.DataFrame:
        key = str(kwargs.get("key", ""))
        self.data_editor_calls[key] = {
            "df": df.copy(),
            "column_config": kwargs.get("column_config", {}),
        }
        return df.copy()

    def dataframe(self, df: Any, **_kwargs: Any) -> None:
        if isinstance(df, pd.DataFrame):
            self.dataframe_calls.append(df.copy())

    def bar_chart(self, _df: Any, **_kwargs: Any) -> None:
        pass

    def button(self, label: str, **kwargs: Any) -> bool:
        key = str(kwargs.get("key", ""))
        disabled = bool(kwargs.get("disabled", False))
        self.button_calls.append({"label": label, "key": key, "disabled": disabled})
        if disabled:
            return False
        if key and key in self.button_clicks:
            return self.button_clicks[key]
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
            unavailable_days=[],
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
            unavailable_days=[],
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
        driver_lookup={},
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


# ==============================================================================
# 1. AVAILABILITY RULES TAB — RBAC, SHIFT DROPDOWN & MULTI-DRIVER STAGED PTO
# ==============================================================================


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
def test_availability_rules_denied_for_non_managers(
    monkeypatch: pytest.MonkeyPatch,
    role_name: str,
    auth_ctx: AuthContext,
) -> None:
    """Unauthenticated and Driver roles must be blocked from Availability & Custom Rules."""
    state, _ = _build_fixture_state()
    fake_st = _FakeStreamlit(state)
    monkeypatch.setattr(rules_mod, "st", fake_st)
    monkeypatch.setattr(rules_mod, "get_current_auth_context", lambda: auth_ctx)

    rules_mod._render_availability_rules_tab()

    assert len(fake_st.errors) == 1, f"Expected error for {role_name}"
    assert "Manager access required" in fake_st.errors[0]
    assert fake_st.data_editor_calls == {}


def test_availability_rules_shift_dropdown_and_multi_driver_pto_staging(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Switching drivers in Availability Rules must use driver-scoped multiselect keys,
    preserve staged PTO edits for every edited driver, restore them on switch-back,
    and persist all edited drivers on Save.
    """
    state, res = _build_fixture_state()
    cd = res.cycle_dates
    cycle_scope = cd.week1_start.isoformat()
    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)

    day1_lbl = f"{cd.day_labels[1][2]} ({cd.day_labels[1][3]}) [Day 1]"
    day3_lbl = f"{cd.day_labels[3][2]} ({cd.day_labels[3][3]}) [Day 3]"
    day5_lbl = f"{cd.day_labels[5][2]} ({cd.day_labels[5][3]}) [Day 5]"

    alice_key = rules_mod._pto_multiselect_key(cycle_scope, "Alice")
    bob_key = rules_mod._pto_multiselect_key(cycle_scope, "Bob")
    assert alice_key != bob_key

    monkeypatch.setattr(rules_mod, "get_current_auth_context", lambda: mgr_ctx)
    monkeypatch.setattr(
        rules_mod, "_render_driver_roster_add_remove_email_manager", lambda **_k: None
    )

    # Rerun 1: Edit Alice's PTO to [Day 1, Day 3]
    st_r1 = _FakeStreamlit(
        state,
        selectbox_values={"pto_driver_select": "Alice"},
        multiselect_values={alice_key: [day1_lbl, day3_lbl]},
    )
    monkeypatch.setattr(rules_mod, "st", st_r1)
    rules_mod._render_availability_rules_tab()

    assert st_r1.errors == []
    shift_col = st_r1.data_editor_calls["rules_matrix_editor"]["column_config"]["Shift"]
    assert shift_col["type"] == "selectbox"
    assert shift_col["options"] == ["Morning", "Afternoon"]
    assert shift_col["required"] is True
    assert st_r1.multiselect_calls[-1]["key"] == alice_key
    assert state[rules_mod._PTO_STAGED_MAP_KEY]["Alice"] == [1, 3]

    # Rerun 2: Switch to Bob and edit Bob's PTO to [Day 5]
    st_r2 = _FakeStreamlit(
        state,
        selectbox_values={"pto_driver_select": "Bob"},
        multiselect_values={bob_key: [day5_lbl]},
    )
    monkeypatch.setattr(rules_mod, "st", st_r2)
    rules_mod._render_availability_rules_tab()

    assert st_r2.multiselect_calls[-1]["key"] == bob_key
    assert state[rules_mod._PTO_STAGED_MAP_KEY]["Alice"] == [1, 3]
    assert state[rules_mod._PTO_STAGED_MAP_KEY]["Bob"] == [5]

    # Rerun 3: Switch back to Alice — default must restore Alice's staged [1, 3]
    st_r3 = _FakeStreamlit(
        state,
        selectbox_values={"pto_driver_select": "Alice"},
    )
    monkeypatch.setattr(rules_mod, "st", st_r3)
    rules_mod._render_availability_rules_tab()

    assert st_r3.multiselect_calls[-1]["default"] == [day1_lbl, day3_lbl]

    # Rerun 4: Click Save while viewing Bob — BOTH Alice [1, 3] and Bob [5] must persist
    persist_calls: list[dict[str, Any]] = []

    def _fake_persist(**kwargs: Any) -> None:
        persist_calls.append(kwargs)

    monkeypatch.setattr(rules_mod, "_persist_and_sync_state", _fake_persist)

    st_r4 = _FakeStreamlit(
        state,
        selectbox_values={"pto_driver_select": "Bob"},
        multiselect_values={bob_key: [day5_lbl]},
        button_clicks={"Save Availability & Rules (Persist to Database)": True},
    )
    monkeypatch.setattr(rules_mod, "st", st_r4)
    rules_mod._render_availability_rules_tab()

    assert st_r4.errors == []
    assert len(persist_calls) == 1
    assert persist_calls[0]["auth_context"] == mgr_ctx
    saved_by_name = {d.name: d for d in persist_calls[0]["driver_updates"]}
    assert saved_by_name["Alice"].unavailable_days == [1, 3]
    assert saved_by_name["Bob"].unavailable_days == [5]
    assert rules_mod._PTO_STAGED_MAP_KEY not in state


def test_availability_rules_sanitizes_unexpected_save_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Raw DB/runtime exceptions during save must be sanitized in UI error output."""
    state, _ = _build_fixture_state()
    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)

    st_err = _FakeStreamlit(
        state,
        button_clicks={"Save Availability & Rules (Persist to Database)": True},
    )
    monkeypatch.setattr(rules_mod, "st", st_err)
    monkeypatch.setattr(rules_mod, "get_current_auth_context", lambda: mgr_ctx)
    monkeypatch.setattr(
        rules_mod, "_render_driver_roster_add_remove_email_manager", lambda **_k: None
    )

    def _boom(**_kwargs: Any) -> None:
        raise RuntimeError("postgresql://secret_user:secret_pw@db.neon.tech/prod")

    monkeypatch.setattr(rules_mod, "_persist_and_sync_state", _boom)

    rules_mod._render_availability_rules_tab()

    assert len(st_err.errors) == 1
    assert "secret_pw" not in st_err.errors[0]
    assert "postgresql://" not in st_err.errors[0]


# ==============================================================================
# 2. CALL-OUT STATS TAB — RBAC, INCIDENT-SCOPED KEYS, PACIFIC DATE & NARROW CATCH
# ==============================================================================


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
def test_callout_stats_denied_for_non_managers(
    monkeypatch: pytest.MonkeyPatch,
    role_name: str,
    auth_ctx: AuthContext,
) -> None:
    """Unauthenticated and Driver sessions must be blocked from Call-Out & Reliability Stats."""
    state, _ = _build_fixture_state()
    fake_st = _FakeStreamlit(state)
    monkeypatch.setattr(stats_mod, "st", fake_st)
    monkeypatch.setattr(stats_mod, "get_current_auth_context", lambda: auth_ctx)

    analytics_called = 0

    def _forbid_analytics(**_kwargs: Any) -> list[Any]:
        nonlocal analytics_called
        analytics_called += 1
        return []

    monkeypatch.setattr(
        stats_mod, "_collect_all_schedule_blocks_for_analytics", _forbid_analytics
    )

    stats_mod._render_callout_stats_tab()

    assert len(fake_st.errors) == 1, f"Expected error for {role_name}"
    assert "Manager access required" in fake_st.errors[0]
    assert analytics_called == 0


def test_callout_stats_manager_incident_scoped_keys_and_pacific_date(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Manager view passes `auth_context`, uses `get_hub_today()` for calendar picker default,
    and namespaces the restore checkbox key per incident so switching incidents never collides.
    """
    state, res = _build_fixture_state()
    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    pacific_dt = date(2026, 11, 2)

    ev_tardy = {
        "incident_type": "Tardy",
        "calendar_date": "2026-10-26",
        "day_idx": 1,
        "day_label": "Mon 26th",
        "week_of": "2026-10-25",
        "driver": "Alice",
        "vehicle": "101",
        "shift_key": "Morning",
        "SlotAction": "Internal Stat Only",
        "notes": "Arrived late",
    }
    ev_callout = {
        "incident_type": "Call-Out",
        "calendar_date": "2026-10-27",
        "day_idx": 2,
        "day_label": "Tue 27th",
        "week_of": "2026-10-25",
        "driver": "Bob",
        "vehicle": "101",
        "shift_key": "Afternoon",
        "SlotAction": "Marked CALLED OUT",
        "notes": "Sick",
    }

    fake_metrics = {
        "window_days": 60,
        "start_cutoff": "2026-09-03",
        "end_cutoff": "2026-11-07",
        "fleet_co_pct": 5.0,
        "fleet_callouts": 1,
        "fleet_scheduled": 20,
        "fleet_td_pct": 5.3,
        "fleet_tardies": 1,
        "fleet_worked": 19,
        "fleet_ontime_pct": 94.7,
        "fleet_rel_pct": 95.0,
        "morning_callouts": 0,
        "morning_tardies": 1,
        "afternoon_callouts": 1,
        "afternoon_tardies": 0,
        "driver_rows": [
            {
                "Driver": "Alice",
                "Call-Outs": 0,
                "Call-Out %": 0.0,
                "Tardies": 1,
                "Tardy %": 10.0,
                "Attendance Reliability %": 100.0,
                "On-Time %": 90.0,
            }
        ],
        "combined_events": [ev_tardy, ev_callout],
    }

    auth_seen: list[AuthContext | None] = []

    def _fake_collect(*, auth_context: AuthContext | None = None) -> list[Any]:
        auth_seen.append(auth_context)
        return [("Cycle", res, True)]

    def _fake_metrics(
        *,
        window_days: int = 60,
        include_future_cycle_days: bool = True,
        today: date | None = None,
        auth_context: AuthContext | None = None,
    ) -> dict[str, Any]:
        assert today == pacific_dt
        auth_seen.append(auth_context)
        return fake_metrics

    monkeypatch.setattr(stats_mod, "get_current_auth_context", lambda: mgr_ctx)
    monkeypatch.setattr(stats_mod, "get_hub_today", lambda: pacific_dt)
    monkeypatch.setattr(
        stats_mod, "_collect_all_schedule_blocks_for_analytics", _fake_collect
    )
    monkeypatch.setattr(
        stats_mod, "_get_driver_scheduled_dates_list", lambda *_a, **_k: []
    )
    monkeypatch.setattr(stats_mod, "_find_driver_shift_on_date", lambda *_a, **_k: None)
    monkeypatch.setattr(stats_mod, "_compute_rolling_callout_metrics", _fake_metrics)

    # Render selecting incident 0 (Tardy)
    st_0 = _FakeStreamlit(
        state,
        radio_values={"stats_log_date_mode": "calendar_picker"},
        selectbox_values={"callout_stats_revert_select": 0},
    )
    monkeypatch.setattr(stats_mod, "st", st_0)
    stats_mod._render_callout_stats_tab()

    assert st_0.errors == []
    assert st_0.date_input_calls[0]["value"] == pacific_dt
    restore_cb_0 = next(
        c for c in st_0.checkbox_calls if "Restore Driver" in c["label"]
    )

    # Render selecting incident 1 (Call-Out) and clicking Remove Incident
    cleared_calls: list[dict[str, Any]] = []

    async def _fake_clear(**kwargs: Any) -> None:
        cleared_calls.append(kwargs)

    monkeypatch.setattr(stats_mod, "_execute_clear_call_out_record", _fake_clear)
    monkeypatch.setattr(stats_mod, "run_async", lambda coro: asyncio.run(coro))
    monkeypatch.setattr(stats_mod, "_refresh_session_cache_from_db", lambda **_k: None)

    st_1 = _FakeStreamlit(
        state,
        radio_values={"stats_log_date_mode": "calendar_picker"},
        selectbox_values={"callout_stats_revert_select": 1},
        button_clicks={"btn_revert_callout_record": True},
    )
    monkeypatch.setattr(stats_mod, "st", st_1)
    stats_mod._render_callout_stats_tab()

    restore_cb_1 = next(
        c for c in st_1.checkbox_calls if "Restore Driver" in c["label"]
    )

    assert restore_cb_0["key"] == stats_mod._incident_restore_checkbox_key(ev_tardy)
    assert restore_cb_1["key"] == stats_mod._incident_restore_checkbox_key(ev_callout)
    assert restore_cb_0["key"] != restore_cb_1["key"]
    assert restore_cb_0["disabled"] is True
    assert restore_cb_1["disabled"] is False
    assert all(ctx == mgr_ctx for ctx in auth_seen)
    assert len(cleared_calls) == 1
    assert cleared_calls[0]["auth_context"] == mgr_ctx


def test_style_driver_callout_dataframe_narrow_exception_handling() -> None:
    """
    `_style_driver_callout_dataframe` tolerates non-numeric strings (`ValueError`/`TypeError`)
    but does not swallow unrelated runtime errors.
    """
    df = pd.DataFrame(
        [
            {
                "Driver": "Alice",
                "Call-Outs": 0,
                "Call-Out %": 0.0,
                "Tardies": "N/A",
                "Tardy %": 5.0,
                "Attendance Reliability %": 96.0,
                "On-Time %": 90.0,
            }
        ]
    )
    styler = stats_mod._style_driver_callout_dataframe(df)
    html_out = styler.to_html()
    assert "Alice" in html_out

    class _BoomFloat:
        def __float__(self) -> float:
            raise RuntimeError("unexpected conversion failure")

    bad_df = pd.DataFrame(
        [
            {
                "Driver": "Bob",
                "Call-Outs": _BoomFloat(),
                "Call-Out %": 0.0,
                "Tardies": 0,
                "Tardy %": 0.0,
                "Attendance Reliability %": 100.0,
                "On-Time %": 100.0,
            }
        ]
    )
    with pytest.raises(RuntimeError, match="unexpected conversion failure"):
        stats_mod._style_driver_callout_dataframe(bad_df).to_html()


def test_availability_rules_clears_stale_pto_multiselect_keys_on_save_and_cycle_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 42: Stale rules_pto_multiselect_* widget keys are cleared on Save and cycle reload."""
    state, res = _build_fixture_state()
    cycle_scope = res.cycle_dates.week1_start.isoformat()
    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    alice_key = rules_mod._pto_multiselect_key(cycle_scope, "Alice")
    state[alice_key] = ["Mon (2026-10-26) [Day 1]"]
    state["keep_other_key"] = True

    monkeypatch.setattr(rules_mod, "get_current_auth_context", lambda: mgr_ctx)
    monkeypatch.setattr(
        rules_mod, "_render_driver_roster_add_remove_email_manager", lambda **_k: None
    )
    monkeypatch.setattr(rules_mod, "_persist_and_sync_state", lambda **_k: None)

    st_save = _FakeStreamlit(
        state,
        button_clicks={"Save Availability & Rules (Persist to Database)": True},
    )
    monkeypatch.setattr(rules_mod, "st", st_save)
    rules_mod._render_availability_rules_tab()

    assert alice_key not in state
    assert state["keep_other_key"] is True

    # Cycle change also clears stale multiselect keys from prior cycle
    state[rules_mod._pto_multiselect_key("2026-10-25", "Bob")] = [
        "Tue (2026-10-27) [Day 2]"
    ]
    rules_mod._get_staged_pto_map("2026-11-08")
    assert rules_mod._pto_multiselect_key("2026-10-25", "Bob") not in state


def test_availability_rules_disables_write_buttons_when_db_degraded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 43: Availability Rules disables save/solve buttons when db_read_error=True."""
    state, _ = _build_fixture_state()
    state["db_read_error"] = True
    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)

    st_deg = _FakeStreamlit(state)
    monkeypatch.setattr(rules_mod, "st", st_deg)
    monkeypatch.setattr(rules_mod, "get_current_auth_context", lambda: mgr_ctx)
    monkeypatch.setattr(
        rules_mod, "_render_driver_roster_add_remove_email_manager", lambda **_k: None
    )

    rules_mod._render_availability_rules_tab()

    assert any("degraded" in w.lower() for w in st_deg.warnings)
    assert len(st_deg.button_calls) == 2
    assert all(b["disabled"] is True for b in st_deg.button_calls)


def test_callout_stats_blocks_unmatched_calendar_callout_but_allows_tardy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 44: Unmatched calendar dates block Call-Out (no Day-0 corruption) while allowing Tardy."""
    state, _ = _build_fixture_state()
    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    monkeypatch.setattr(stats_mod, "get_current_auth_context", lambda: mgr_ctx)
    monkeypatch.setattr(
        stats_mod, "_collect_all_schedule_blocks_for_analytics", lambda **_k: []
    )
    monkeypatch.setattr(
        stats_mod, "_get_driver_scheduled_dates_list", lambda *_a, **_k: []
    )
    monkeypatch.setattr(stats_mod, "_find_driver_shift_on_date", lambda *_a, **_k: None)
    monkeypatch.setattr(stats_mod, "get_hub_today", lambda: date(2026, 10, 29))
    empty_metrics = {
        "window_days": 60,
        "start_cutoff": "2026-09-01",
        "end_cutoff": "2026-10-29",
        "fleet_co_pct": 0.0,
        "fleet_callouts": 0,
        "fleet_scheduled": 0,
        "fleet_td_pct": 0.0,
        "fleet_tardies": 0,
        "fleet_worked": 0,
        "fleet_ontime_pct": 100.0,
        "fleet_rel_pct": 100.0,
        "morning_callouts": 0,
        "morning_tardies": 0,
        "afternoon_callouts": 0,
        "afternoon_tardies": 0,
        "driver_rows": [],
        "combined_events": [],
    }
    monkeypatch.setattr(
        stats_mod, "_compute_rolling_callout_metrics", lambda **_k: empty_metrics
    )

    # Case 1: Unmatched calendar Call-Out is blocked & button disabled
    callout_called = False

    async def _forbid_callout(**_kw: Any) -> Any:
        nonlocal callout_called
        callout_called = True
        raise AssertionError(
            "Must not call _execute_mark_slot_called_out on unscheduled date"
        )

    monkeypatch.setattr(stats_mod, "_execute_mark_slot_called_out", _forbid_callout)
    st_co = _FakeStreamlit(
        state,
        radio_values={
            "stats_log_date_mode": "calendar_picker",
            "stats_log_incident_mode": "callout_keep",
        },
        button_clicks={"btn_stats_submit_incident": True},
    )
    monkeypatch.setattr(stats_mod, "st", st_co)
    stats_mod._render_callout_stats_tab()

    assert callout_called is False
    submit_btns = [
        b for b in st_co.button_calls if b["key"] == "btn_stats_submit_incident"
    ]
    assert submit_btns and submit_btns[0]["disabled"] is True
    assert any("no live scheduled shift" in w.lower() for w in st_co.warnings)

    # Case 2: Unmatched calendar Tardy is still allowed
    tardy_calls: list[dict[str, Any]] = []

    async def _fake_tardy(**kw: Any) -> dict[str, Any]:
        tardy_calls.append(kw)
        return {"calendarDate": kw["calendar_date_iso"], "notes": kw["notes"]}

    monkeypatch.setattr(stats_mod, "_db_record_tardiness", _fake_tardy)
    monkeypatch.setattr(stats_mod, "run_async", lambda coro: asyncio.run(coro))
    st_td = _FakeStreamlit(
        state,
        radio_values={
            "stats_log_date_mode": "calendar_picker",
            "stats_log_incident_mode": "tardy",
        },
        button_clicks={"btn_stats_submit_incident": True},
    )
    monkeypatch.setattr(stats_mod, "st", st_td)
    stats_mod._render_callout_stats_tab()

    assert len(tardy_calls) == 1
    assert tardy_calls[0]["calendar_date_iso"] == "2026-10-29"
    td_btns = [b for b in st_td.button_calls if b["key"] == "btn_stats_submit_incident"]
    assert td_btns and td_btns[0]["disabled"] is False


def test_callout_stats_degraded_db_renders_cleanly_with_writes_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 44: When db_read_error=True, Call-Out Stats skips DB reads and disables writes."""
    state, _ = _build_fixture_state()
    state["db_read_error"] = True
    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    monkeypatch.setattr(stats_mod, "get_current_auth_context", lambda: mgr_ctx)
    monkeypatch.setattr(
        stats_mod,
        "_collect_all_schedule_blocks_for_analytics",
        lambda **_k: (_ for _ in ()).throw(
            AssertionError("Must not query DB while degraded")
        ),
    )
    monkeypatch.setattr(
        stats_mod,
        "_compute_rolling_callout_metrics",
        lambda **_k: (_ for _ in ()).throw(
            AssertionError("Must not compute DB metrics while degraded")
        ),
    )
    monkeypatch.setattr(
        stats_mod, "_get_driver_scheduled_dates_list", lambda *_a, **_k: []
    )
    monkeypatch.setattr(stats_mod, "_find_driver_shift_on_date", lambda *_a, **_k: None)
    monkeypatch.setattr(stats_mod, "get_hub_today", lambda: date(2026, 10, 29))

    st_deg = _FakeStreamlit(state)
    monkeypatch.setattr(stats_mod, "st", st_deg)
    stats_mod._render_callout_stats_tab()

    assert any("degraded" in w.lower() for w in st_deg.warnings)
    submit_btns = [
        b for b in st_deg.button_calls if b["key"] == "btn_stats_submit_incident"
    ]
    assert submit_btns and submit_btns[0]["disabled"] is True


def test_add_driver_uses_env_default_email_domain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 2: Adding a driver without an email uses `DEFAULT_DRIVER_EMAIL_DOMAIN` (default `example.com`)."""
    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    monkeypatch.setattr(components_mod, "get_current_auth_context", lambda: mgr_ctx)
    monkeypatch.setattr(components_mod, "_get_driver_email_map", dict)
    monkeypatch.setattr(
        components_mod, "_refresh_session_cache_from_db", lambda **_k: None
    )
    monkeypatch.setattr(components_mod, "run_async", lambda coro: asyncio.run(coro))

    captured: list[tuple[DriverProfile, str]] = []

    async def _fake_add(prof: DriverProfile, email: str, **_kw: Any) -> None:
        captured.append((prof, email))

    monkeypatch.setattr(components_mod, "_add_new_driver_to_roster_db", _fake_add)

    # Case 1: Unset env var falls back to example.com
    monkeypatch.delenv("DEFAULT_DRIVER_EMAIL_DOMAIN", raising=False)
    state_default, _ = _build_fixture_state()
    st_default = _FakeStreamlit(
        state_default,
        text_input_values={"add_drv_name_t2": "Alex M", "add_drv_email_t2": ""},
        button_clicks={"btn_submit_add_drv_t2": True},
    )
    monkeypatch.setattr(components_mod, "st", st_default)
    components_mod._render_driver_roster_add_remove_email_manager("t2")
    assert len(captured) == 1
    assert captured[0][1] == "alexm@example.com"

    # Case 2: Env override takes effect when email input is blank
    monkeypatch.setenv("DEFAULT_DRIVER_EMAIL_DOMAIN", "custom-hub.org")
    state_env, _ = _build_fixture_state()
    st_env = _FakeStreamlit(
        state_env,
        text_input_values={"add_drv_name_t2b": "Jordan R", "add_drv_email_t2b": "  "},
        button_clicks={"btn_submit_add_drv_t2b": True},
    )
    monkeypatch.setattr(components_mod, "st", st_env)
    components_mod._render_driver_roster_add_remove_email_manager("t2b")
    assert len(captured) == 2
    assert captured[1][1] == "jordanr@custom-hub.org"

    # Case 3: Explicit email overrides fallback domain
    state_explicit, _ = _build_fixture_state()
    st_explicit = _FakeStreamlit(
        state_explicit,
        text_input_values={
            "add_drv_name_t2c": "Casey",
            "add_drv_email_t2c": "casey.personal@external.net",
        },
        button_clicks={"btn_submit_add_drv_t2c": True},
    )
    monkeypatch.setattr(components_mod, "st", st_explicit)
    components_mod._render_driver_roster_add_remove_email_manager("t2c")
    assert len(captured) == 3
    assert captured[2][1] == "casey.personal@external.net"


def test_custom_fleet_preferred_vehicles_preserved_across_rules_add_driver_and_callout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 3: Non-default fleet IDs ('801'/'802') are preserved in Availability Rules, Add Driver, and Call-Out Stats."""
    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    custom_fleet = [
        VehicleSpec(vehicle_id="801", status="Grounded", shifts_per_day=2, crew_size=1),
        VehicleSpec(vehicle_id="802", status="Active", shifts_per_day=2, crew_size=1),
    ]
    state, res = _build_fixture_state()
    res.fleet = list(custom_fleet)
    state.fleet = list(custom_fleet)
    state.drivers[0].preferred_vehicles = ["802", "801"]

    # 1. Availability Rules save preserves live custom fleet IDs and drops invalid IDs
    persisted: dict[str, Any] = {}

    def _fake_persist(
        *,
        fleet_updates: list[VehicleSpec] | None = None,
        driver_updates: list[DriverProfile] | None = None,
        **_kw: Any,
    ) -> None:
        persisted["fleet"] = fleet_updates
        persisted["drivers"] = driver_updates

    class _RulesSt(_FakeStreamlit):
        def data_editor(self, df: pd.DataFrame, **kwargs: Any) -> pd.DataFrame:
            out = super().data_editor(df, **kwargs)
            if kwargs.get("key") == "driver_rules_editor_tab":
                out.loc[out["Driver Name"] == "Alice", "Preferred Vehicles"] = (
                    "802, 801, 999"
                )
            return out

    st_rules = _RulesSt(
        state,
        button_clicks={"Save Availability & Rules (Persist to Database)": True},
    )
    monkeypatch.setattr(rules_mod, "st", st_rules)
    monkeypatch.setattr(rules_mod, "get_current_auth_context", lambda: mgr_ctx)
    monkeypatch.setattr(
        rules_mod,
        "_render_driver_roster_add_remove_email_manager",
        lambda *_a, **_k: None,
    )
    monkeypatch.setattr(rules_mod, "_persist_and_sync_state", _fake_persist)

    rules_mod._render_availability_rules_tab()
    assert "drivers" in persisted
    alice_saved = next(d for d in persisted["drivers"] if d.name == "Alice")
    assert alice_saved.preferred_vehicles == ["802", "801"]

    # 2. Add Driver panel populates options from live fleet and defaults to first active van ('802')
    added_profiles: list[DriverProfile] = []

    async def _fake_add(prof: DriverProfile, _email: str, **_kw: Any) -> None:
        added_profiles.append(prof)

    st_add = _FakeStreamlit(
        state,
        text_input_values={
            "add_drv_name_t3": "Sam K",
            "add_drv_email_t3": "samk@example.com",
        },
        button_clicks={"btn_submit_add_drv_t3": True},
    )
    monkeypatch.setattr(components_mod, "st", st_add)
    monkeypatch.setattr(components_mod, "get_current_auth_context", lambda: mgr_ctx)
    monkeypatch.setattr(components_mod, "_get_driver_email_map", dict)
    monkeypatch.setattr(
        components_mod, "_refresh_session_cache_from_db", lambda **_k: None
    )
    monkeypatch.setattr(components_mod, "run_async", lambda coro: asyncio.run(coro))
    monkeypatch.setattr(components_mod, "_add_new_driver_to_roster_db", _fake_add)

    components_mod._render_driver_roster_add_remove_email_manager("t3")
    pref_call = next(
        c for c in st_add.multiselect_calls if c["key"] == "add_drv_prefs_t3"
    )
    assert pref_call["options"] == ["801", "802"]
    assert pref_call["default"] == ["802"]
    assert len(added_profiles) == 1
    assert added_profiles[0].preferred_vehicles == ["802"]

    # 3. Call-Out Stats manual date entry defaults to live active van ('802'), not hardcoded '102'
    tardy_calls: list[dict[str, Any]] = []

    async def _fake_tardy(**kw: Any) -> dict[str, Any]:
        tardy_calls.append(kw)
        return {"calendarDate": kw["calendar_date_iso"], "notes": kw["notes"]}

    empty_metrics = {
        "window_days": 60,
        "start_cutoff": "2026-09-01",
        "end_cutoff": "2026-10-29",
        "fleet_co_pct": 0.0,
        "fleet_callouts": 0,
        "fleet_scheduled": 0,
        "fleet_td_pct": 0.0,
        "fleet_tardies": 0,
        "fleet_worked": 0,
        "fleet_ontime_pct": 100.0,
        "fleet_rel_pct": 100.0,
        "morning_callouts": 0,
        "morning_tardies": 0,
        "afternoon_callouts": 0,
        "afternoon_tardies": 0,
        "driver_rows": [],
        "combined_events": [],
    }
    st_stats = _FakeStreamlit(
        state,
        radio_values={
            "stats_log_date_mode": "calendar_picker",
            "stats_log_incident_mode": "tardy",
        },
        button_clicks={"btn_stats_submit_incident": True},
    )
    monkeypatch.setattr(stats_mod, "st", st_stats)
    monkeypatch.setattr(stats_mod, "get_current_auth_context", lambda: mgr_ctx)
    monkeypatch.setattr(
        stats_mod,
        "_collect_all_schedule_blocks_for_analytics",
        lambda **_k: [("Primary", res, True)],
    )
    monkeypatch.setattr(
        stats_mod, "_compute_rolling_callout_metrics", lambda **_k: empty_metrics
    )
    monkeypatch.setattr(
        stats_mod, "_get_driver_scheduled_dates_list", lambda *_a, **_k: []
    )
    monkeypatch.setattr(stats_mod, "_find_driver_shift_on_date", lambda *_a, **_k: None)
    monkeypatch.setattr(stats_mod, "get_hub_today", lambda: date(2026, 10, 29))
    monkeypatch.setattr(stats_mod, "_db_record_tardiness", _fake_tardy)
    monkeypatch.setattr(stats_mod, "run_async", lambda coro: asyncio.run(coro))

    stats_mod._render_callout_stats_tab()
    assert len(tardy_calls) == 1
    assert tardy_calls[0]["vehicle_id"] == "802"


# ==============================================================================
# 3. TASK 8 — REMOVED-DRIVER UI PRIVACY, ARCHIVED PROFILE RESOLUTION & DB DEGRADED
# ==============================================================================


def test_driver_view_dropdowns_isolate_active_roster_while_manager_sees_former_drivers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Task 8: Driver View dropdowns (Individual Schedule & Master Board highlight) must
    strictly list active roster drivers only (zero removed or called-out-only driver leaks),
    while Manager Mode includes preserved former drivers and resolves their archived profile.
    """
    state, res = _build_fixture_state()
    res.grid_lookup[(0, "101", "Morning")] = "Alice"
    res.grid_lookup[(0, "101", "Afternoon")] = "Azren"
    res.grid_lookup[(1, "101", "Afternoon")] = "Azren"
    res.grid_lookup[(2, "101", "Morning")] = "CALLED OUT: Charlie"
    res.driver_lookup[("Alice", 0)] = ("Morning", "101")
    res.driver_lookup[("Azren", 0)] = ("Afternoon", "101")
    res.driver_lookup[("Azren", 1)] = ("Afternoon", "101")
    res.driver_lookup[("Charlie", 2)] = ("CALLED OUT (Morning)", "101")

    # Archived profile resolution must never silently fall back to result.driver_profiles[0]
    azren_prof = indiv_mod._resolve_driver_profile_for_view(res, "Azren")
    assert azren_prof.name == "Azren"
    assert azren_prof.status == "Inactive"
    assert azren_prof.shift_type == "Afternoon"

    # 1. Driver View (passcode-authenticated driver, non-manager)
    driver_ctx = AuthContext.driver(
        passcode_version=1,
        driver_name="Alice",
        driver_pin_verified=True,
        driver_pin_version=1,
    )
    st_drv = _FakeStreamlit(state)
    monkeypatch.setattr(indiv_mod, "st", st_drv)
    monkeypatch.setattr(indiv_mod, "get_current_auth_context", lambda: driver_ctx)
    monkeypatch.setattr(indiv_mod, "_get_driver_callouts_by_date", lambda *_a, **_k: {})
    monkeypatch.setattr(master_mod, "st", st_drv)
    monkeypatch.setattr(master_mod, "get_current_auth_context", lambda: driver_ctx)

    indiv_mod._render_individual_driver_schedule_view(res, key_prefix="t8_drv")
    drv_indiv_box = next(
        c for c in st_drv.selectbox_calls if c["key"] == "t8_drv_auto_driver_select"
    )
    assert drv_indiv_box["options"] == ["Alice", "Bob"]
    assert "Azren" not in drv_indiv_box["options"]
    assert "Charlie" not in drv_indiv_box["options"]

    master_mod._render_master_schedule_section(
        res, res.cycle_dates, key_prefix="t8_drv_m"
    )
    drv_hl_box = next(
        c for c in st_drv.selectbox_calls if c["key"] == "t8_drv_m_master_hl_driver"
    )
    assert drv_hl_box["options"] == ["ALL", "Alice", "Bob"]
    assert "Azren" not in drv_hl_box["options"]
    assert "Charlie" not in drv_hl_box["options"]

    # 2. Manager Mode includes preserved former drivers with "(Former)" formatting
    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    st_mgr = _FakeStreamlit(
        state, selectbox_values={"t8_mgr_auto_driver_select": "Azren"}
    )
    monkeypatch.setattr(indiv_mod, "st", st_mgr)
    monkeypatch.setattr(indiv_mod, "get_current_auth_context", lambda: mgr_ctx)
    monkeypatch.setattr(master_mod, "st", st_mgr)
    monkeypatch.setattr(master_mod, "get_current_auth_context", lambda: mgr_ctx)

    indiv_mod._render_individual_driver_schedule_view(res, key_prefix="t8_mgr")
    mgr_indiv_box = next(
        c for c in st_mgr.selectbox_calls if c["key"] == "t8_mgr_auto_driver_select"
    )
    assert set(mgr_indiv_box["options"]) == {"Alice", "Azren", "Bob", "Charlie"}
    fmt_fn = mgr_indiv_box["format_func"]
    assert callable(fmt_fn)
    assert fmt_fn("Alice") == "Alice"
    assert fmt_fn("Azren") == "Azren (Former)"

    master_mod._render_master_schedule_section(
        res, res.cycle_dates, key_prefix="t8_mgr_m"
    )
    mgr_hl_box = next(
        c for c in st_mgr.selectbox_calls if c["key"] == "t8_mgr_m_master_hl_driver"
    )
    assert "Azren" in mgr_hl_box["options"]
    assert "Charlie" in mgr_hl_box["options"]


def test_remove_driver_panel_preserves_shifts_copy_and_respects_db_degraded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 8: Remove Driver panel states shifts are preserved + PIN revoked and disables under db_degraded."""
    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    monkeypatch.setattr(components_mod, "get_current_auth_context", lambda: mgr_ctx)
    monkeypatch.setattr(components_mod, "_get_driver_email_map", dict)
    monkeypatch.setattr(
        components_mod, "_refresh_session_cache_from_db", lambda **_k: None
    )
    monkeypatch.setattr(components_mod, "run_async", lambda coro: asyncio.run(coro))

    removed_calls: list[str] = []

    async def _fake_remove(name: str, **_kw: Any) -> int:
        removed_calls.append(name)
        return 6

    monkeypatch.setattr(components_mod, "_remove_driver_from_roster_db", _fake_remove)

    # Normal healthy DB: confirmed click calls backend and announces preserved shifts + PIN revocation
    state_ok, _ = _build_fixture_state()
    st_ok = _FakeStreamlit(
        state_ok,
        selectbox_values={"rem_drv_select_t8": "Bob"},
        button_clicks={"btn_rem_drv_t8": True},
    )
    st_ok.checkbox_values["rem_drv_confirm_t8"] = True
    monkeypatch.setattr(components_mod, "st", st_ok)
    components_mod._render_driver_roster_add_remove_email_manager("t8")

    assert removed_calls == ["Bob"]
    assert any(
        "remain intact" in s.lower() and "pin" in s.lower() for s in st_ok.successes
    )
    assert not any("open (unfilled)" in c.lower() for c in st_ok.captions)
    assert any("intact" in c.lower() and "pin" in c.lower() for c in st_ok.captions)

    # Degraded DB: Remove Driver button stays disabled even when confirmation box is checked
    state_deg, _ = _build_fixture_state()
    state_deg["db_read_error"] = True
    st_deg = _FakeStreamlit(
        state_deg,
        selectbox_values={"rem_drv_select_t8d": "Bob"},
        button_clicks={"btn_rem_drv_t8d": True},
    )
    st_deg.checkbox_values["rem_drv_confirm_t8d"] = True
    monkeypatch.setattr(components_mod, "st", st_deg)
    components_mod._render_driver_roster_add_remove_email_manager("t8d")

    rem_btn = next(b for b in st_deg.button_calls if b["key"] == "btn_rem_drv_t8d")
    assert rem_btn["disabled"] is True
    assert len(removed_calls) == 1


def test_past_schedules_restore_preserves_active_roster_and_labels_former(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 8: Restoring a Past Schedule passes `preserve_active_roster_profiles=True` and labels former drivers."""
    state, res = _build_fixture_state()
    cd = res.cycle_dates
    hist_rec = HistoricalCycleRecord(
        record_id="hist-t8",
        cycle_label="Cycle: Oct 11 – Oct 24",
        saved_at="2026-10-24 18:00:00",
        driver_shift_counts={"Alice": 8, "Bob": 8, "Azren": 6},
        driver_targets={"Alice": 8, "Bob": 8, "Azren": 8},
        grid_lookup_serialized={"0|101|Morning": "Alice", "0|101|Afternoon": "Azren"},
        notes="Before Azren left",
    )
    state["history_records"] = [hist_rec]
    state["archive_snapshots_map"] = {}

    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    activate_calls: list[dict[str, Any]] = []

    def _fake_activate(result: ScheduleResult, **kwargs: Any) -> None:
        activate_calls.append({"result": result, **kwargs})

    st_past = _FakeStreamlit(state, button_clicks={"btn_activate_past_hist-t8": True})
    monkeypatch.setattr(past_mod, "st", st_past)
    monkeypatch.setattr(past_mod, "get_current_auth_context", lambda: mgr_ctx)
    monkeypatch.setattr(
        past_mod, "_cached_export_past_schedule_excel", lambda *_a, **_k: b"xlsx"
    )
    monkeypatch.setattr(
        past_mod, "_activate_schedule_result_as_primary", _fake_activate
    )
    monkeypatch.setattr(
        past_mod, "_render_master_schedule_section", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        past_mod, "_render_individual_driver_schedule_view", lambda *_a, **_k: None
    )

    past_mod._render_past_schedules_tab(res, cd)

    assert len(activate_calls) == 1
    assert activate_calls[0]["preserve_active_roster_profiles"] is True
    past_box = next(
        c for c in st_past.selectbox_calls if c["key"] == "past_indiv_drv_hist-t8"
    )
    assert "Azren" in past_box["options"]
    fmt_fn = past_box["format_func"]
    assert callable(fmt_fn)
    assert fmt_fn("Azren") == "Azren (Former)"
    assert fmt_fn("Alice") == "Alice"


def test_draft_sandbox_clone_reconciles_active_roster_dropping_removed_driver(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 8: Cloning into Draft Sandbox reconciles `driver_profiles` to active roster while keeping grid cells."""
    state, res = _build_fixture_state()
    removed_azren = DriverProfile(
        name="Azren",
        shift_type="Afternoon",
        status="Active",
        avail_days_per_wk=5,
        min_wkly=3,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
        available_weekdays=[0, 1, 2, 3, 4],
        unavailable_days=[],
    )
    new_riley = DriverProfile(
        name="Riley",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=5,
        min_wkly=3,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
        available_weekdays=[0, 1, 2, 3, 4],
        unavailable_days=[],
    )
    # Primary schedule still has stale driver_profiles including Azren, while session roster has Riley and not Azren
    res.driver_profiles = [*list(state.drivers), removed_azren]
    res.grid_lookup[(0, "101", "Afternoon")] = "Azren"
    state.drivers = [*list(state.drivers), new_riley]

    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    monkeypatch.setattr(draft_mod, "st", _FakeStreamlit(state))
    monkeypatch.setattr(
        draft_mod,
        "_get_published_schedule_blocks",
        lambda: [(res.cycle_dates.week1_start.isoformat(), "Primary", res, True)],
    )

    cloned, _, _ = draft_mod._initialize_new_draft_result(
        "clone_active", auth_context=mgr_ctx
    )
    cloned_names = {d.name for d in cloned.driver_profiles}
    assert "Azren" not in cloned_names
    assert {"Alice", "Bob", "Riley"} == cloned_names
    assert cloned.grid_lookup[(0, "101", "Afternoon")] == "Azren"


def test_callout_stats_defaults_scheduled_shift_and_date_picker_to_hub_today(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 17: Call-Out Stats defaults scheduled-shift selectbox and calendar picker to `get_hub_today()`."""
    state, res = _build_fixture_state()
    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    empty_metrics = {
        "window_days": 60,
        "start_cutoff": "2026-09-01",
        "end_cutoff": "2026-11-07",
        "fleet_co_pct": 0.0,
        "fleet_callouts": 0,
        "fleet_scheduled": 0,
        "fleet_td_pct": 0.0,
        "fleet_tardies": 0,
        "fleet_worked": 0,
        "fleet_ontime_pct": 100.0,
        "fleet_rel_pct": 100.0,
        "morning_callouts": 0,
        "morning_tardies": 0,
        "afternoon_callouts": 0,
        "afternoon_tardies": 0,
        "driver_rows": [],
        "combined_events": [],
    }
    sched_entries = [
        {
            "calendar_date": "2026-11-05",
            "day_idx": 11,
            "day_label": "Thu 5th",
            "week_of": "2026-10-25",
            "vehicle": "101",
            "shift_key": "Morning",
            "base_shift": "Morning",
            "source_label": "Primary",
            "is_live": True,
            "status_tag": "🟢 Scheduled",
            "block_res": res,
        },
        {
            "calendar_date": "2026-10-29",
            "day_idx": 4,
            "day_label": "Thu 29th",
            "week_of": "2026-10-25",
            "vehicle": "101",
            "shift_key": "Morning",
            "base_shift": "Morning",
            "source_label": "Primary",
            "is_live": True,
            "status_tag": "🟢 Scheduled",
            "block_res": res,
        },
        {
            "calendar_date": "2026-10-26",
            "day_idx": 1,
            "day_label": "Mon 26th",
            "week_of": "2026-10-25",
            "vehicle": "101",
            "shift_key": "Morning",
            "base_shift": "Morning",
            "source_label": "Primary",
            "is_live": True,
            "status_tag": "🟢 Scheduled",
            "block_res": res,
        },
    ]

    monkeypatch.setattr(stats_mod, "get_current_auth_context", lambda: mgr_ctx)
    monkeypatch.setattr(
        stats_mod,
        "_collect_all_schedule_blocks_for_analytics",
        lambda **_k: [("Primary", res, True)],
    )
    monkeypatch.setattr(
        stats_mod, "_compute_rolling_callout_metrics", lambda **_k: empty_metrics
    )
    monkeypatch.setattr(
        stats_mod, "_get_driver_scheduled_dates_list", lambda *_a, **_k: sched_entries
    )
    monkeypatch.setattr(stats_mod, "_find_driver_shift_on_date", lambda *_a, **_k: None)

    # Exact hub_today match picks index 1 (2026-10-29) rather than index 0
    monkeypatch.setattr(stats_mod, "get_hub_today", lambda: date(2026, 10, 29))
    st_exact = _FakeStreamlit(
        state, radio_values={"stats_log_date_mode": "scheduled_list"}
    )
    monkeypatch.setattr(stats_mod, "st", st_exact)
    stats_mod._render_callout_stats_tab()
    sched_sel = next(
        c for c in st_exact.selectbox_calls if c["key"] == "stats_sched_date_sel_Alice"
    )
    assert sched_sel["index"] == 1

    # Closest fallback when hub_today is 2026-10-27 picks index 2 (2026-10-26, 1 day away)
    monkeypatch.setattr(stats_mod, "get_hub_today", lambda: date(2026, 10, 27))
    st_closest = _FakeStreamlit(
        state, radio_values={"stats_log_date_mode": "scheduled_list"}
    )
    monkeypatch.setattr(stats_mod, "st", st_closest)
    stats_mod._render_callout_stats_tab()
    sched_sel_closest = next(
        c
        for c in st_closest.selectbox_calls
        if c["key"] == "stats_sched_date_sel_Alice"
    )
    assert sched_sel_closest["index"] == 2

    # Calendar picker mode defaults to get_hub_today()
    st_cal = _FakeStreamlit(
        state, radio_values={"stats_log_date_mode": "calendar_picker"}
    )
    monkeypatch.setattr(stats_mod, "st", st_cal)
    stats_mod._render_callout_stats_tab()
    assert st_cal.date_input_calls[0]["value"] == date(2026, 10, 27)


def test_callout_stats_open_shift_notify_passes_active_roster(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 27 (M2): Call-Out Stats passes explicit `active_roster` when notifying open-shift coverage."""
    state, res = _build_fixture_state()
    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    empty_metrics = {
        "window_days": 60,
        "start_cutoff": "2026-09-01",
        "end_cutoff": "2026-10-29",
        "fleet_co_pct": 0.0,
        "fleet_callouts": 0,
        "fleet_scheduled": 0,
        "fleet_td_pct": 0.0,
        "fleet_tardies": 0,
        "fleet_worked": 0,
        "fleet_ontime_pct": 100.0,
        "fleet_rel_pct": 100.0,
        "morning_callouts": 0,
        "morning_tardies": 0,
        "afternoon_callouts": 0,
        "afternoon_tardies": 0,
        "driver_rows": [],
        "combined_events": [],
    }
    sched_entries = [
        {
            "calendar_date": "2026-10-29",
            "day_idx": 4,
            "day_label": "Thu 29th",
            "week_of": "2026-10-25",
            "vehicle": "101",
            "shift_key": "Morning",
            "base_shift": "Morning",
            "source_label": "Primary",
            "is_live": True,
            "status_tag": "🟢 Scheduled",
            "block_res": res,
        },
    ]

    async def _fake_callout(**kw: Any) -> Any:
        return type(
            "CalloutRec",
            (),
            {"calendarDate": "2026-10-29", "notes": kw.get("notes", "")},
        )()

    notify_calls: list[dict[str, Any]] = []

    def _fake_notify(*args: Any, **kwargs: Any) -> dict[str, Any]:
        notify_calls.append({"args": args, "kwargs": kwargs})
        return {"eligible_drivers": [], "recipients": []}

    st_stats = _FakeStreamlit(
        state,
        radio_values={
            "stats_log_date_mode": "scheduled_list",
            "stats_log_incident_mode": "callout_vacate",
        },
        button_clicks={"btn_stats_submit_incident": True},
    )
    monkeypatch.setattr(stats_mod, "st", st_stats)
    monkeypatch.setattr(stats_mod, "get_current_auth_context", lambda: mgr_ctx)
    monkeypatch.setattr(
        stats_mod,
        "_collect_all_schedule_blocks_for_analytics",
        lambda **_k: [("Primary", res, True)],
    )
    monkeypatch.setattr(
        stats_mod, "_compute_rolling_callout_metrics", lambda **_k: empty_metrics
    )
    monkeypatch.setattr(
        stats_mod, "_get_driver_scheduled_dates_list", lambda *_a, **_k: sched_entries
    )
    monkeypatch.setattr(stats_mod, "_find_driver_shift_on_date", lambda *_a, **_k: None)
    monkeypatch.setattr(stats_mod, "get_hub_today", lambda: date(2026, 10, 29))
    monkeypatch.setattr(stats_mod, "_execute_mark_slot_called_out", _fake_callout)
    monkeypatch.setattr(
        stats_mod, "_notify_eligible_drivers_of_open_shift", _fake_notify
    )
    monkeypatch.setattr(
        stats_mod,
        "_get_published_schedule_blocks",
        lambda: [("2026-10-25", "Primary", res, True)],
    )
    monkeypatch.setattr(stats_mod, "_refresh_session_cache_from_db", lambda **_k: None)
    monkeypatch.setattr(stats_mod, "run_async", lambda coro: asyncio.run(coro))

    stats_mod._render_callout_stats_tab()
    assert len(notify_calls) == 1
    assert notify_calls[0]["kwargs"]["active_roster"] == list(state["drivers"])


def _seed_sqlite_schedule_db(
    db_path: Any,
    res: ScheduleResult,
) -> tuple[Any, Any]:
    """Creates a file-backed async SQLite engine with schema and live schedule rows."""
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


def test_callout_stats_daily_quick_log_excused_callout_redacted_email_and_tardy(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 15: Daily Quick-Log persists excused call-out (redacted email) & excused tardy to real SQLite."""
    from contextlib import asynccontextmanager

    from sqlalchemy import select

    from src import attendance_service as att_mod
    from src import swap_routes as swap_mod
    from src.database import CallOutRecordORM, TardinessRecordORM

    state, res = _build_fixture_state(week1_start=date(2026, 10, 25))
    # Ensure Alice & Bob are scheduled on 2026-10-29 (day_idx=4)
    res.grid_lookup[(4, "101", "Morning")] = "Alice"
    res.grid_lookup[(4, "101", "Afternoon")] = "Bob"

    db_file = tmp_path / "qlog.db"
    engine, maker = _seed_sqlite_schedule_db(db_file, res)

    async def _noop_init() -> None:
        return None

    @asynccontextmanager
    async def _fake_session() -> Any:
        async with maker() as s:
            yield s

    monkeypatch.setattr(swap_mod, "init_db", _noop_init)
    monkeypatch.setattr(swap_mod, "get_db_session", _fake_session)
    monkeypatch.setattr(att_mod, "init_db", _noop_init)
    monkeypatch.setattr(att_mod, "get_db_session", _fake_session)

    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    monkeypatch.setattr(stats_mod, "get_current_auth_context", lambda: mgr_ctx)
    monkeypatch.setattr(stats_mod, "get_hub_today", lambda: date(2026, 10, 29))
    monkeypatch.setattr(att_mod, "get_hub_today", lambda: date(2026, 10, 29))
    monkeypatch.setattr(stats_mod, "run_async", lambda coro: asyncio.run(coro))
    monkeypatch.setattr(att_mod, "run_async", lambda coro: asyncio.run(coro))
    monkeypatch.setattr(stats_mod, "_refresh_session_cache_from_db", lambda **_k: None)
    monkeypatch.setattr(
        stats_mod,
        "_get_published_schedule_blocks",
        lambda: [("2026-10-25", "Primary", res, True)],
    )
    monkeypatch.setattr(
        att_mod,
        "_get_published_schedule_blocks",
        lambda: [("2026-10-25", "Primary", res, True)],
    )
    monkeypatch.setattr(stats_mod, "st", _FakeStreamlit(state))
    monkeypatch.setattr(att_mod, "st", _FakeStreamlit(state))

    notify_calls: list[dict[str, Any]] = []

    def _fake_notify(*args: Any, **kwargs: Any) -> dict[str, Any]:
        notify_calls.append({"args": args, "kwargs": kwargs})
        return {"eligible_drivers": [], "recipients": []}

    monkeypatch.setattr(
        stats_mod, "_notify_eligible_drivers_of_open_shift", _fake_notify
    )

    alice_row_key = "2026-10-29_Alice_101_Morning"
    bob_row_key = "2026-10-29_Bob_101_Afternoon"

    # Step 1: Log Excused Sick Call-Out (vacate to open) for Alice via Daily Quick-Log
    st_co = _FakeStreamlit(
        state,
        date_input_values={"stats_daily_quick_log_date": date(2026, 10, 29)},
        selectbox_values={f"qlog_class_{alice_row_key}": "Excused — Sick / Medical"},
        checkbox_values={f"qlog_vacate_{alice_row_key}": True},
        button_clicks={f"btn_qlog_callout_{alice_row_key}": True},
    )
    monkeypatch.setattr(stats_mod, "st", st_co)
    monkeypatch.setattr(att_mod, "st", st_co)
    stats_mod._render_callout_stats_tab()

    assert st_co.errors == []
    assert len(notify_calls) == 1
    reason_ctx = str(notify_calls[0]["kwargs"]["reason_context"])
    assert reason_ctx == "Open Shift Coverage Needed"
    assert "alice" not in reason_ctx.lower()
    assert "sick" not in reason_ctx.lower()
    assert "excused" not in reason_ctx.lower()
    assert notify_calls[0]["kwargs"]["active_roster"] == list(state["drivers"])

    # Step 2: Log Excused Tardy for Bob via Daily Quick-Log
    st_td = _FakeStreamlit(
        state,
        date_input_values={"stats_daily_quick_log_date": date(2026, 10, 29)},
        selectbox_values={
            f"qlog_class_{bob_row_key}": "Excused — PTO / Approved Leave"
        },
        button_clicks={f"btn_qlog_tardy_{bob_row_key}": True},
    )
    monkeypatch.setattr(stats_mod, "st", st_td)
    monkeypatch.setattr(att_mod, "st", st_td)
    stats_mod._render_callout_stats_tab()
    assert st_td.errors == []

    async def _verify_rows() -> tuple[list[Any], list[Any]]:
        async with maker() as s:
            cos = (await s.execute(select(CallOutRecordORM))).scalars().all()
            tds = (await s.execute(select(TardinessRecordORM))).scalars().all()
            return list(cos), list(tds)

    try:
        cos, tds = asyncio.run(_verify_rows())
    finally:
        asyncio.run(engine.dispose())

    assert len(cos) == 1
    assert cos[0].driver == "Alice"
    assert cos[0].is_excused is True
    assert cos[0].incident_category == "excused_sick"
    assert cos[0].vacated_to_open is True

    assert len(tds) == 1
    assert tds[0].driver == "Bob"
    assert tds[0].is_excused is True
    assert tds[0].incident_category == "excused_tardy"


def test_callout_stats_adhoc_expander_excused_category_and_redacted_broadcast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 15: Ad-hoc single-driver form lives in an expander, offers excused categories, and redacts email."""
    state, res = _build_fixture_state()
    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    sched_entries = [
        {
            "calendar_date": "2026-10-29",
            "day_idx": 4,
            "day_label": "Thu 29th",
            "week_of": "2026-10-25",
            "vehicle": "101",
            "shift_key": "Morning",
            "base_shift": "Morning",
            "source_label": "Primary",
            "is_live": True,
            "status_tag": "🟢 Scheduled",
            "block_res": res,
        },
    ]
    empty_metrics = {
        "window_days": 60,
        "start_cutoff": "2026-09-01",
        "end_cutoff": "2026-10-29",
        "fleet_co_pct": 0.0,
        "fleet_callouts": 0,
        "fleet_unexcused_callouts": 0,
        "fleet_excused_callouts": 0,
        "fleet_scheduled": 10,
        "fleet_effective_scheduled": 10,
        "fleet_td_pct": 0.0,
        "fleet_tardies": 0,
        "fleet_unexcused_tardies": 0,
        "fleet_excused_tardies": 0,
        "fleet_worked": 10,
        "fleet_ontime_pct": 100.0,
        "fleet_rel_pct": 100.0,
        "morning_callouts": 0,
        "morning_tardies": 0,
        "afternoon_callouts": 0,
        "afternoon_tardies": 0,
        "driver_rows": [],
        "callout_events": [],
        "tardy_events": [],
        "combined_events": [],
    }
    captured_co: list[dict[str, Any]] = []
    notify_calls: list[dict[str, Any]] = []

    async def _fake_callout(**kw: Any) -> Any:
        captured_co.append(kw)
        return type(
            "CalloutRec",
            (),
            {"calendarDate": "2026-10-29", "notes": kw.get("notes", "")},
        )()

    def _fake_notify(*_a: Any, **kw: Any) -> dict[str, Any]:
        notify_calls.append(kw)
        return {"eligible_drivers": [], "recipients": []}

    st_stats = _FakeStreamlit(
        state,
        radio_values={
            "stats_log_date_mode": "scheduled_list",
            "stats_log_incident_mode": "callout_vacate",
        },
        selectbox_values={
            "stats_log_callout_category": "Excused — PTO / Approved Leave"
        },
        button_clicks={"btn_stats_submit_incident": True},
    )
    monkeypatch.setattr(stats_mod, "st", st_stats)
    monkeypatch.setattr(stats_mod, "get_current_auth_context", lambda: mgr_ctx)
    monkeypatch.setattr(
        stats_mod,
        "_collect_all_schedule_blocks_for_analytics",
        lambda **_k: [("Primary", res, True)],
    )
    monkeypatch.setattr(
        stats_mod, "_compute_rolling_callout_metrics", lambda **_k: empty_metrics
    )
    monkeypatch.setattr(
        stats_mod, "_get_driver_scheduled_dates_list", lambda *_a, **_k: sched_entries
    )
    monkeypatch.setattr(stats_mod, "_find_driver_shift_on_date", lambda *_a, **_k: None)
    monkeypatch.setattr(stats_mod, "get_hub_today", lambda: date(2026, 10, 29))
    monkeypatch.setattr(stats_mod, "_execute_mark_slot_called_out", _fake_callout)
    monkeypatch.setattr(
        stats_mod, "_notify_eligible_drivers_of_open_shift", _fake_notify
    )
    monkeypatch.setattr(
        stats_mod,
        "_get_published_schedule_blocks",
        lambda: [("2026-10-25", "Primary", res, True)],
    )
    monkeypatch.setattr(stats_mod, "_refresh_session_cache_from_db", lambda **_k: None)
    monkeypatch.setattr(stats_mod, "run_async", lambda coro: asyncio.run(coro))

    stats_mod._render_callout_stats_tab()

    assert any("ad-hoc" in e["label"].lower() for e in st_stats.expander_calls)
    assert len(captured_co) == 1
    assert captured_co[0]["is_excused"] is True
    assert captured_co[0]["incident_category"] == "excused_pto"
    assert len(notify_calls) == 1
    assert notify_calls[0]["reason_context"] == "Open Shift Coverage Needed"
    assert "alice" not in notify_calls[0]["reason_context"].lower()
    assert "pto" not in notify_calls[0]["reason_context"].lower()


def test_callout_stats_one_click_excused_toggle_grid_only_upsert_and_tardy(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 15: 1-click toggle upserts grid-only call-out (`id=None`) and toggles tardy excused status in SQLite."""
    from contextlib import asynccontextmanager

    from sqlalchemy import select

    from src import attendance_service as att_mod
    from src import swap_routes as swap_mod
    from src.database import CallOutRecordORM, TardinessRecordORM
    from src.models import _format_called_out_cell

    state, res = _build_fixture_state(week1_start=date(2026, 10, 25))
    # Grid-only call-out for Alice (no DB row in CallOutRecordORM yet!)
    res.grid_lookup[(1, "101", "Morning")] = _format_called_out_cell("Alice")
    res.grid_lookup[(2, "101", "Afternoon")] = "Bob"

    db_file = tmp_path / "toggle.db"
    engine, maker = _seed_sqlite_schedule_db(db_file, res)

    async def _noop_init() -> None:
        return None

    @asynccontextmanager
    async def _fake_session() -> Any:
        async with maker() as s:
            yield s

    monkeypatch.setattr(swap_mod, "init_db", _noop_init)
    monkeypatch.setattr(swap_mod, "get_db_session", _fake_session)
    monkeypatch.setattr(att_mod, "init_db", _noop_init)
    monkeypatch.setattr(att_mod, "get_db_session", _fake_session)

    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    # Seed one unexcused tardy for Bob on 2026-10-27
    asyncio.run(
        att_mod._db_record_tardiness(
            calendar_date_iso="2026-10-27",
            driver_name="Bob",
            vehicle_id="101",
            shift_key="Afternoon",
            day_idx=2,
            day_label="Tue 27th",
            week_of="2026-10-25",
            notes="5 mins late",
            is_excused=False,
            auth_context=mgr_ctx,
        )
    )

    monkeypatch.setattr(stats_mod, "get_current_auth_context", lambda: mgr_ctx)
    monkeypatch.setattr(stats_mod, "get_hub_today", lambda: date(2026, 10, 29))
    monkeypatch.setattr(att_mod, "get_hub_today", lambda: date(2026, 10, 29))
    monkeypatch.setattr(stats_mod, "run_async", lambda coro: asyncio.run(coro))
    monkeypatch.setattr(att_mod, "run_async", lambda coro: asyncio.run(coro))
    monkeypatch.setattr(stats_mod, "_refresh_session_cache_from_db", lambda **_k: None)
    monkeypatch.setattr(
        stats_mod,
        "_get_published_schedule_blocks",
        lambda: [("2026-10-25", "Primary", res, True)],
    )
    monkeypatch.setattr(
        att_mod,
        "_get_published_schedule_blocks",
        lambda: [("2026-10-25", "Primary", res, True)],
    )

    # First render to discover combined_events indices
    st_probe = _FakeStreamlit(state)
    monkeypatch.setattr(stats_mod, "st", st_probe)
    monkeypatch.setattr(att_mod, "st", st_probe)
    stats_mod._render_callout_stats_tab()
    reclass_sel = next(
        c
        for c in st_probe.selectbox_calls
        if c["key"] == "callout_stats_reclassify_select"
    )
    fmt = reclass_sel["format_func"]
    co_idx = next(i for i in reclass_sel["options"] if "Alice" in fmt(i))
    td_idx = next(i for i in reclass_sel["options"] if "Bob" in fmt(i))

    # Step 1: Mark grid-only call-out (Alice, id=None) as Excused PTO
    st_co_exc = _FakeStreamlit(
        state,
        selectbox_values={
            "callout_stats_reclassify_select": co_idx,
            "callout_stats_reclassify_cat": "Excused — PTO / Approved Leave",
        },
        button_clicks={"btn_reclassify_excused_toggle": True},
    )
    monkeypatch.setattr(stats_mod, "st", st_co_exc)
    monkeypatch.setattr(att_mod, "st", st_co_exc)
    stats_mod._render_callout_stats_tab()
    assert st_co_exc.errors == []

    # Step 2: Mark Bob's tardy as Excused
    st_td_exc = _FakeStreamlit(
        state,
        selectbox_values={"callout_stats_reclassify_select": td_idx},
        button_clicks={"btn_reclassify_excused_toggle": True},
    )
    monkeypatch.setattr(stats_mod, "st", st_td_exc)
    monkeypatch.setattr(att_mod, "st", st_td_exc)
    stats_mod._render_callout_stats_tab()
    assert st_td_exc.errors == []

    async def _verify_rows() -> tuple[list[Any], list[Any]]:
        async with maker() as s:
            cos = (await s.execute(select(CallOutRecordORM))).scalars().all()
            tds = (await s.execute(select(TardinessRecordORM))).scalars().all()
            return list(cos), list(tds)

    try:
        cos, tds = asyncio.run(_verify_rows())
    finally:
        asyncio.run(engine.dispose())

    assert len(cos) == 1
    assert cos[0].driver == "Alice"
    assert cos[0].is_excused is True
    assert cos[0].incident_category == "excused_pto"

    assert len(tds) == 1
    assert tds[0].driver == "Bob"
    assert tds[0].is_excused is True
    assert tds[0].incident_category == "excused_tardy"


def test_callout_stats_unexcused_vs_excused_kpis_display(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 15: KPI ribbon clearly distinguishes Unexcused vs. Excused counts."""
    state, res = _build_fixture_state()
    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    metrics_with_excused = {
        "window_days": 60,
        "start_cutoff": "2026-09-01",
        "end_cutoff": "2026-10-29",
        "fleet_co_pct": 10.0,
        "fleet_callouts": 3,
        "fleet_unexcused_callouts": 1,
        "fleet_excused_callouts": 2,
        "fleet_scheduled": 12,
        "fleet_effective_scheduled": 10,
        "fleet_td_pct": 11.1,
        "fleet_tardies": 2,
        "fleet_unexcused_tardies": 1,
        "fleet_excused_tardies": 1,
        "fleet_worked": 9,
        "fleet_ontime_pct": 88.9,
        "fleet_rel_pct": 90.0,
        "morning_callouts": 2,
        "morning_tardies": 1,
        "afternoon_callouts": 1,
        "afternoon_tardies": 1,
        "driver_rows": [],
        "callout_events": [],
        "tardy_events": [],
        "combined_events": [],
    }
    st_kpi = _FakeStreamlit(state)
    monkeypatch.setattr(stats_mod, "st", st_kpi)
    monkeypatch.setattr(stats_mod, "get_current_auth_context", lambda: mgr_ctx)
    monkeypatch.setattr(
        stats_mod,
        "_collect_all_schedule_blocks_for_analytics",
        lambda **_k: [("Primary", res, True)],
    )
    monkeypatch.setattr(
        stats_mod, "_compute_rolling_callout_metrics", lambda **_k: metrics_with_excused
    )
    monkeypatch.setattr(
        stats_mod, "_get_driver_scheduled_dates_list", lambda *_a, **_k: []
    )
    monkeypatch.setattr(stats_mod, "_find_driver_shift_on_date", lambda *_a, **_k: None)
    monkeypatch.setattr(stats_mod, "get_hub_today", lambda: date(2026, 10, 29))

    stats_mod._render_callout_stats_tab()
    kpi_html = "\n".join(st_kpi.markdown_calls)
    assert "1 Unexcused" in kpi_html
    assert "2 Excused" in kpi_html
    assert "1 Excused" in kpi_html


def test_availability_rules_hard_floor_clamping_and_rank_preview_columns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 16: Availability Rules exposes editable Hard Floor (clamped <= min_wkly) and read-only rank previews."""
    from src.ranking_engine import DriverRankingSnapshot

    state, _ = _build_fixture_state()
    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    snapshots = {
        "Alice": DriverRankingSnapshot(
            driver_name="Alice",
            shift_type="Morning",
            is_fill_in=False,
            tier=1,
            in_grace_period=False,
            effective_scheduled_shifts=8,
            unexcused_callouts=0,
            excused_callouts=0,
            unexcused_tardies=0,
            excused_tardies=0,
            attendance_reliability_pct=100.0,
            on_time_pct=100.0,
            available_days_per_wk=5,
            composite_score=96.0,
            computed_shift_rank=1,
            final_shift_rank=1,
            is_manually_overridden=False,
            manual_rank=None,
            override_reason="",
            base_min_wkly=3,
            base_max_wkly=5,
            hard_min_wkly=2,
            eff_min_wkly=3,
            eff_max_wkly=5,
        ),
    }

    async def _fake_load_snaps(*_a: Any, **_kw: Any) -> dict[str, Any]:
        return snapshots

    class _OverrideRulesSt(_FakeStreamlit):
        def data_editor(self, df: pd.DataFrame, **kwargs: Any) -> pd.DataFrame:
            key = str(kwargs.get("key", ""))
            self.data_editor_calls[key] = {
                "df": df.copy(),
                "column_config": kwargs.get("column_config", {}),
                "disabled": list(kwargs.get("disabled", [])),
            }
            out = df.copy()
            if key == "rules_matrix_editor" and "Hard Floor" in out.columns:
                out.loc[out["Driver Name"] == "Alice", "Hard Floor"] = 9
                out.loc[out["Driver Name"] == "Bob", "Hard Floor"] = 1
            return out

    persist_calls: list[dict[str, Any]] = []
    st_rules = _OverrideRulesSt(
        state,
        button_clicks={"Save Availability & Rules (Persist to Database)": True},
    )
    monkeypatch.setattr(rules_mod, "st", st_rules)
    monkeypatch.setattr(rules_mod, "get_current_auth_context", lambda: mgr_ctx)
    monkeypatch.setattr(
        rules_mod, "_render_driver_roster_add_remove_email_manager", lambda **_k: None
    )
    monkeypatch.setattr(
        rules_mod, "_load_live_ranking_snapshots_for_solve_async", _fake_load_snaps
    )
    monkeypatch.setattr(rules_mod, "run_async", lambda coro: asyncio.run(coro))
    monkeypatch.setattr(
        rules_mod, "_persist_and_sync_state", lambda **kw: persist_calls.append(kw)
    )

    rules_mod._render_availability_rules_tab()

    assert st_rules.errors == []
    ed_call = st_rules.data_editor_calls["rules_matrix_editor"]
    rendered_df = ed_call["df"]
    disabled_cols = set(ed_call["disabled"])

    assert "Hard Floor" in rendered_df.columns
    assert "Hard Floor" not in disabled_cols
    for ro_col in ("Shift Rank", "Tier", "Performance Score", "Eff Min–Max"):
        assert ro_col in rendered_df.columns
        assert ro_col in disabled_cols

    alice_row = rendered_df[rendered_df["Driver Name"] == "Alice"].iloc[0]
    assert "#1" in str(alice_row["Shift Rank"])
    assert "Tier 1" in str(alice_row["Tier"])
    assert str(alice_row["Performance Score"]) == "96.0"
    assert str(alice_row["Eff Min–Max"]) == "3–5"

    assert len(persist_calls) == 1
    saved_map = {d.name: d for d in persist_calls[0]["driver_updates"]}
    assert saved_map["Alice"].hard_min_wkly == saved_map["Alice"].min_wkly
    assert saved_map["Bob"].hard_min_wkly == 1


def test_availability_rules_degrades_gracefully_when_rankings_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 16: Availability Rules renders cleanly with '—' previews if ranking snapshots fail to load."""
    from src.database import DatabaseConfigurationError

    state, _ = _build_fixture_state()
    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)

    async def _fail_load(*_a: Any, **_kw: Any) -> dict[str, Any]:
        raise DatabaseConfigurationError("ranking DB offline")

    class _RecordingSt(_FakeStreamlit):
        def data_editor(self, df: pd.DataFrame, **kwargs: Any) -> pd.DataFrame:
            key = str(kwargs.get("key", ""))
            self.data_editor_calls[key] = {
                "df": df.copy(),
                "column_config": kwargs.get("column_config", {}),
                "disabled": list(kwargs.get("disabled", [])),
            }
            return df.copy()

    st_rules = _RecordingSt(state)
    monkeypatch.setattr(rules_mod, "st", st_rules)
    monkeypatch.setattr(rules_mod, "get_current_auth_context", lambda: mgr_ctx)
    monkeypatch.setattr(
        rules_mod, "_render_driver_roster_add_remove_email_manager", lambda **_k: None
    )
    monkeypatch.setattr(
        rules_mod, "_load_live_ranking_snapshots_for_solve_async", _fail_load
    )
    monkeypatch.setattr(rules_mod, "run_async", lambda coro: asyncio.run(coro))

    rules_mod._render_availability_rules_tab()
    assert st_rules.errors == []
    rendered_df = st_rules.data_editor_calls["rules_matrix_editor"]["df"]
    assert all(str(v) == "—" for v in rendered_df["Shift Rank"])
    assert all(str(v) == "—" for v in rendered_df["Tier"])
    assert all(str(v) == "—" for v in rendered_df["Performance Score"])
    assert all(str(v) == "—" for v in rendered_df["Eff Min–Max"])


def test_callout_stats_daily_quick_log_email_failure_does_not_mask_saved_callout(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When open-shift broadcast email raises after DB commit, call-out stays saved, session cache still refreshes, and UI warns without reporting a save failure."""
    from contextlib import asynccontextmanager

    from sqlalchemy import select

    from src import attendance_service as att_mod
    from src import swap_routes as swap_mod
    from src.database import CallOutRecordORM

    state, res = _build_fixture_state(week1_start=date(2026, 10, 25))
    res.grid_lookup[(4, "101", "Morning")] = "Alice"

    db_file = tmp_path / "qlog_email_fail.db"
    engine, maker = _seed_sqlite_schedule_db(db_file, res)

    async def _noop_init() -> None:
        return None

    @asynccontextmanager
    async def _fake_session() -> Any:
        async with maker() as s:
            yield s

    refresh_calls: list[dict[str, Any]] = []
    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    monkeypatch.setattr(swap_mod, "init_db", _noop_init)
    monkeypatch.setattr(swap_mod, "get_db_session", _fake_session)
    monkeypatch.setattr(att_mod, "init_db", _noop_init)
    monkeypatch.setattr(att_mod, "get_db_session", _fake_session)
    monkeypatch.setattr(stats_mod, "get_current_auth_context", lambda: mgr_ctx)
    monkeypatch.setattr(stats_mod, "get_hub_today", lambda: date(2026, 10, 29))
    monkeypatch.setattr(att_mod, "get_hub_today", lambda: date(2026, 10, 29))
    monkeypatch.setattr(stats_mod, "run_async", lambda coro: asyncio.run(coro))
    monkeypatch.setattr(att_mod, "run_async", lambda coro: asyncio.run(coro))
    monkeypatch.setattr(
        stats_mod,
        "_refresh_session_cache_from_db",
        lambda **kw: refresh_calls.append(kw),
    )
    monkeypatch.setattr(
        stats_mod,
        "_get_published_schedule_blocks",
        lambda: [("2026-10-25", "Primary", res, True)],
    )
    monkeypatch.setattr(
        att_mod,
        "_get_published_schedule_blocks",
        lambda: [("2026-10-25", "Primary", res, True)],
    )

    def _boom_notify(*_a: Any, **_kw: Any) -> dict[str, Any]:
        raise OSError("SMTP relay unreachable")

    monkeypatch.setattr(
        stats_mod, "_notify_eligible_drivers_of_open_shift", _boom_notify
    )

    alice_row_key = "2026-10-29_Alice_101_Morning"
    st_co = _FakeStreamlit(
        state,
        date_input_values={"stats_daily_quick_log_date": date(2026, 10, 29)},
        selectbox_values={f"qlog_class_{alice_row_key}": "Excused — Sick / Medical"},
        checkbox_values={f"qlog_vacate_{alice_row_key}": True},
        button_clicks={f"btn_qlog_callout_{alice_row_key}": True},
    )
    monkeypatch.setattr(stats_mod, "st", st_co)
    monkeypatch.setattr(att_mod, "st", st_co)

    try:
        stats_mod._render_callout_stats_tab()

        async def _count_rows() -> int:
            async with maker() as s:
                return len((await s.execute(select(CallOutRecordORM))).scalars().all())

        assert asyncio.run(_count_rows()) == 1
        assert len(refresh_calls) == 1
        assert st_co.errors == []
        assert any("logged" in msg.lower() for msg in st_co.successes)
        assert any("email" in msg.lower() for msg in st_co.warnings)
    finally:
        asyncio.run(engine.dispose())


def test_daily_quick_log_independent_of_analytics_filter_and_blocks_overwrite(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Daily Quick-Log reads the selected date independently of analytics filters, displays stored classifications, blocks stale repeat overwrites across sessions, and allows deliberate reclassification."""
    from contextlib import asynccontextmanager

    from sqlalchemy import select

    from src import attendance_service as att_mod
    from src import swap_routes as swap_mod
    from src.database import CallOutRecordORM, TardinessRecordORM

    # Hub today = 2026-10-29; future date = 2026-10-30 (day_idx=5); past date = 2026-09-10 (>30d old)
    state, res = _build_fixture_state(week1_start=date(2026, 10, 25))
    res.grid_lookup[(5, "101", "Morning")] = "Alice"  # retained future call-out
    res.grid_lookup[(5, "101", "Afternoon")] = "Bob"  # vacated future call-out
    res.grid_lookup[(3, "101", "Morning")] = "Alice"  # non-future tardy (2026-10-28)

    db_file = tmp_path / "qlog_guard.db"
    engine, maker = _seed_sqlite_schedule_db(db_file, res)

    async def _noop_init() -> None:
        return None

    @asynccontextmanager
    async def _fake_session() -> Any:
        async with maker() as s:
            yield s

    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    monkeypatch.setattr(swap_mod, "init_db", _noop_init)
    monkeypatch.setattr(swap_mod, "get_db_session", _fake_session)
    monkeypatch.setattr(att_mod, "init_db", _noop_init)
    monkeypatch.setattr(att_mod, "get_db_session", _fake_session)
    monkeypatch.setattr(stats_mod, "get_current_auth_context", lambda: mgr_ctx)
    monkeypatch.setattr(stats_mod, "get_hub_today", lambda: date(2026, 10, 29))
    monkeypatch.setattr(att_mod, "get_hub_today", lambda: date(2026, 10, 29))
    monkeypatch.setattr(stats_mod, "run_async", lambda coro: asyncio.run(coro))
    monkeypatch.setattr(att_mod, "run_async", lambda coro: asyncio.run(coro))
    monkeypatch.setattr(stats_mod, "_refresh_session_cache_from_db", lambda **_k: None)
    monkeypatch.setattr(
        stats_mod, "_notify_eligible_drivers_of_open_shift", lambda *_a, **_k: {}
    )
    monkeypatch.setattr(
        stats_mod,
        "_get_published_schedule_blocks",
        lambda: [("2026-10-25", "Primary", res, True)],
    )
    monkeypatch.setattr(
        att_mod,
        "_get_published_schedule_blocks",
        lambda: [("2026-10-25", "Primary", res, True)],
    )

    alice_future_key = "2026-10-30_Alice_101_Morning"
    bob_future_key = "2026-10-30_Bob_101_Afternoon"
    alice_tardy_key = "2026-10-28_Alice_101_Morning"

    try:
        # 1. Log future retained excused call-out (Alice), future vacated excused call-out (Bob),
        #    future excused tardy (Alice), and an older past excused call-out (>30d ago)
        st_s1 = _FakeStreamlit(
            state,
            date_input_values={"stats_daily_quick_log_date": date(2026, 10, 30)},
            checkbox_values={
                "callout_stats_include_future": True,
                f"qlog_vacate_{alice_future_key}": False,
            },
            selectbox_values={
                f"qlog_class_{alice_future_key}": "Excused — Sick / Medical",
            },
            button_clicks={f"btn_qlog_callout_{alice_future_key}": True},
        )
        monkeypatch.setattr(stats_mod, "st", st_s1)
        monkeypatch.setattr(att_mod, "st", st_s1)
        stats_mod._render_callout_stats_tab()
        assert st_s1.errors == []

        # Simulate grid update after retained call-out (Alice stays on grid as [CALLED OUT: Alice])
        from src.models import OPEN_SHIFT_LABEL, _format_called_out_cell

        res.grid_lookup[(5, "101", "Morning")] = _format_called_out_cell("Alice")

        st_s2 = _FakeStreamlit(
            state,
            date_input_values={"stats_daily_quick_log_date": date(2026, 10, 30)},
            checkbox_values={
                "callout_stats_include_future": True,
                f"qlog_vacate_{bob_future_key}": True,
            },
            selectbox_values={
                f"qlog_class_{bob_future_key}": "Excused — PTO / Approved Leave",
            },
            button_clicks={f"btn_qlog_callout_{bob_future_key}": True},
        )
        monkeypatch.setattr(stats_mod, "st", st_s2)
        monkeypatch.setattr(att_mod, "st", st_s2)
        stats_mod._render_callout_stats_tab()
        assert st_s2.errors == []
        res.grid_lookup[(5, "101", "Afternoon")] = OPEN_SHIFT_LABEL

        st_td = _FakeStreamlit(
            state,
            date_input_values={"stats_daily_quick_log_date": date(2026, 10, 28)},
            checkbox_values={"callout_stats_include_future": True},
            selectbox_values={
                f"qlog_class_{alice_tardy_key}": "Excused — Other Approved",
            },
            button_clicks={f"btn_qlog_tardy_{alice_tardy_key}": True},
        )
        monkeypatch.setattr(stats_mod, "st", st_td)
        monkeypatch.setattr(att_mod, "st", st_td)
        stats_mod._render_callout_stats_tab()
        assert st_td.errors == []

        # Seed a past (>30 days old) excused call-out on 2026-09-10
        async def _seed_old_past() -> None:
            async with maker() as s:
                s.add(
                    CallOutRecordORM(
                        week_of="2026-09-06",
                        day_idx=4,
                        day_label="Thu 10th",
                        calendar_date="2026-09-10",
                        vehicle="101",
                        shift="Morning",
                        driver="Alice",
                        vacated_to_open=True,
                        is_excused=True,
                        incident_category="excused_sick",
                        notes="Old medical",
                    )
                )
                await s.commit()

        asyncio.run(_seed_old_past())

        # 2. Fresh manager session with `include_future=False` inspects 2026-10-30:
        #    BOTH retained Alice AND vacated Bob must show *Excused Absence*,
        #    default selectbox must reflect stored category, and Call-Out button must be disabled!
        st_fresh_off = _FakeStreamlit(
            _FakeSessionState(dict(state)),
            date_input_values={"stats_daily_quick_log_date": date(2026, 10, 30)},
            checkbox_values={"callout_stats_include_future": False},
        )
        monkeypatch.setattr(stats_mod, "st", st_fresh_off)
        monkeypatch.setattr(att_mod, "st", st_fresh_off)
        stats_mod._render_callout_stats_tab()

        alice_md = next(
            m for m in st_fresh_off.markdown_calls if m.startswith("**Alice**")
        )
        bob_md = next(m for m in st_fresh_off.markdown_calls if m.startswith("**Bob**"))
        assert alice_md.endswith("*Excused Absence*")
        assert bob_md.endswith("*Excused Absence*")

        alice_sel = next(
            c
            for c in st_fresh_off.selectbox_calls
            if c["key"] == f"qlog_class_{alice_future_key}"
        )
        assert alice_sel["options"][alice_sel["index"]] == "Excused — Sick / Medical"
        bob_sel = next(
            c
            for c in st_fresh_off.selectbox_calls
            if c["key"] == f"qlog_class_{bob_future_key}"
        )
        assert bob_sel["options"][bob_sel["index"]] == "Excused — PTO / Approved Leave"

        alice_btn = next(
            b
            for b in st_fresh_off.button_calls
            if b["key"] == f"btn_qlog_callout_{alice_future_key}"
        )
        bob_btn = next(
            b
            for b in st_fresh_off.button_calls
            if b["key"] == f"btn_qlog_callout_{bob_future_key}"
        )
        assert alice_btn["disabled"] is True
        assert bob_btn["disabled"] is True

        # 3. Logged tardy with `include_future=False` still shows *Excused Tardy* and disables Tardy button
        st_tardy_off = _FakeStreamlit(
            _FakeSessionState(dict(state)),
            date_input_values={"stats_daily_quick_log_date": date(2026, 10, 28)},
            checkbox_values={"callout_stats_include_future": False},
        )
        monkeypatch.setattr(stats_mod, "st", st_tardy_off)
        monkeypatch.setattr(att_mod, "st", st_tardy_off)
        stats_mod._render_callout_stats_tab()
        tardy_md = next(
            m for m in st_tardy_off.markdown_calls if m.startswith("**Alice**")
        )
        assert tardy_md.endswith("*Excused Tardy*")
        tardy_btn = next(
            b
            for b in st_tardy_off.button_calls
            if b["key"] == f"btn_qlog_tardy_{alice_tardy_key}"
        )
        assert tardy_btn["disabled"] is True

        # 4. Past date (>30d ago) with window_days=30 still shows *Excused Absence*
        st_past = _FakeStreamlit(
            _FakeSessionState(dict(state)),
            date_input_values={"stats_daily_quick_log_date": date(2026, 9, 10)},
            selectbox_values={"callout_stats_window_days": 30},
            checkbox_values={"callout_stats_include_future": False},
        )
        monkeypatch.setattr(stats_mod, "st", st_past)
        monkeypatch.setattr(att_mod, "st", st_past)
        stats_mod._render_callout_stats_tab()
        past_md = next(m for m in st_past.markdown_calls if m.startswith("**Alice**"))
        assert past_md.endswith("*Excused Absence*")

        # 5. Stale concurrent session race: even if a second session saw empty state before
        #    submitting Unexcused, the write path rejects the stale repeat submit and keeps
        #    Alice's Excused — Sick / Medical record untouched!
        async def _stale_empty_loader(
            *_a: Any, **_kw: Any
        ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
            return ([], [])

        with monkeypatch.context() as mp_stale:
            res.grid_lookup[(5, "101", "Morning")] = "Alice"
            mp_stale.setattr(
                stats_mod, "_db_list_incidents_for_date", _stale_empty_loader
            )
            st_stale = _FakeStreamlit(
                _FakeSessionState(dict(state)),
                date_input_values={"stats_daily_quick_log_date": date(2026, 10, 30)},
                checkbox_values={"callout_stats_include_future": False},
                selectbox_values={f"qlog_class_{alice_future_key}": "Unexcused"},
                button_clicks={f"btn_qlog_callout_{alice_future_key}": True},
            )
            mp_stale.setattr(stats_mod, "st", st_stale)
            mp_stale.setattr(att_mod, "st", st_stale)
            stats_mod._render_callout_stats_tab()
            assert st_stale.errors == []
            assert any("already logged" in w.lower() for w in st_stale.warnings)
            res.grid_lookup[(5, "101", "Morning")] = _format_called_out_cell("Alice")

        # 6. Intentional reclassification works even while `include_future=False`
        reclass_sel = next(
            c
            for c in st_fresh_off.selectbox_calls
            if c["key"] == "callout_stats_reclassify_select"
        )
        fmt = reclass_sel["format_func"]
        alice_rc_idx = next(
            i
            for i in reclass_sel["options"]
            if "2026-10-30" in fmt(i) and "Alice" in fmt(i)
        )
        st_reclass = _FakeStreamlit(
            _FakeSessionState(dict(state)),
            date_input_values={"stats_daily_quick_log_date": date(2026, 10, 30)},
            checkbox_values={"callout_stats_include_future": False},
            selectbox_values={"callout_stats_reclassify_select": alice_rc_idx},
            button_clicks={"btn_reclassify_excused_toggle": True},
        )
        monkeypatch.setattr(stats_mod, "st", st_reclass)
        monkeypatch.setattr(att_mod, "st", st_reclass)
        stats_mod._render_callout_stats_tab()
        assert st_reclass.errors == []

        async def _verify_final() -> tuple[list[Any], list[Any]]:
            async with maker() as s:
                cos = (
                    (
                        await s.execute(
                            select(CallOutRecordORM).order_by(
                                CallOutRecordORM.calendar_date
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                tds = (await s.execute(select(TardinessRecordORM))).scalars().all()
                return list(cos), list(tds)

        cos, tds = asyncio.run(_verify_final())
        alice_co = next(
            c for c in cos if c.calendar_date == "2026-10-30" and c.driver == "Alice"
        )
        bob_co = next(
            c for c in cos if c.calendar_date == "2026-10-30" and c.driver == "Bob"
        )
        assert alice_co.is_excused is False
        assert alice_co.incident_category == "unexcused_callout"
        assert bob_co.is_excused is True
        assert bob_co.incident_category == "excused_pto"
        assert len(tds) == 1
        assert tds[0].is_excused is True
    finally:
        asyncio.run(engine.dispose())


def test_daily_quick_log_sheet_exposes_verified_tardy_and_callout_timing_details_across_filters(
    tmp_path: Any,
) -> None:
    """Task 15: Daily Quick-Log sheet preserves optional tardy arrival/minutes and call-out notice details across past/future dates and latest-timestamp conflict resolution."""
    from datetime import UTC, datetime

    from src import attendance_service as att_mod

    _, res = _build_fixture_state(week1_start=date(2026, 10, 25))
    res.grid_lookup[(1, "101", "Morning")] = "Alice"
    res.grid_lookup[(1, "101", "Afternoon")] = "Bob"

    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    sched_utc = datetime(2026, 10, 26, 13, 0, tzinfo=UTC)
    arr_utc = datetime(2026, 10, 26, 13, 14, tzinfo=UTC)
    canc_utc = datetime(2026, 10, 26, 20, 30, tzinfo=UTC)
    pm_sched_utc = datetime(2026, 10, 26, 21, 30, tzinfo=UTC)

    db_file = tmp_path / "qlog_tardy_details.db"
    engine, maker = _seed_sqlite_schedule_db(db_file, res)

    async def _seed_and_load() -> list[dict[str, Any]]:
        async with maker() as s:
            await att_mod._db_record_tardiness(
                "2026-10-26",
                "Alice",
                "101",
                "Morning",
                day_idx=1,
                scheduled_start_time=sched_utc,
                actual_arrival_time=arr_utc,
                session=s,
                auth_context=mgr_ctx,
            )
            from src.database import CallOutRecordORM

            s.add(
                CallOutRecordORM(
                    week_of="2026-10-25",
                    day_idx=1,
                    day_label="Mon 26th",
                    calendar_date="2026-10-26",
                    vehicle="101",
                    shift="Afternoon",
                    driver="Bob",
                    vacated_to_open=True,
                    is_excused=True,
                    incident_category="excused_sick",
                    scheduled_start_time=pm_sched_utc,
                    cancelled_at=canc_utc,
                    notice_minutes=60,
                    notes="Called 1h early",
                )
            )
            await s.commit()

        async with maker() as s_read:
            co_day, td_day = await att_mod._db_list_incidents_for_date(
                "2026-10-26", session=s_read, auth_context=mgr_ctx
            )
            return att_mod.list_scheduled_shifts_for_date(
                "2026-10-26",
                [("Primary", res, True)],
                callout_events=co_day,
                tardy_events=td_day,
                auth_context=mgr_ctx,
            )

    try:
        rows = asyncio.run(_seed_and_load())
    finally:
        asyncio.run(engine.dispose())

    by_driver = {r["driver"]: r for r in rows}
    assert by_driver["Alice"]["status"] == "Tardy"
    assert by_driver["Alice"]["tardy_scheduled_start_time"] == sched_utc
    assert by_driver["Alice"]["tardy_actual_arrival_time"] == arr_utc
    assert by_driver["Alice"]["tardy_minutes_late"] == 14

    assert by_driver["Bob"]["status"] == "Excused Absence"
    assert by_driver["Bob"]["callout_scheduled_start_time"] == pm_sched_utc
    assert by_driver["Bob"]["callout_cancelled_at"] == canc_utc
    assert by_driver["Bob"]["callout_notice_minutes"] == 60


# ==============================================================================
# ROW 38a — RECIPROCAL NAVIGATION & QUICK-LOG OPTIONAL TIMING FIELDS (APPTEST)
# ==============================================================================


def _setup_38a_sqlite_db(
    tmp_path: Any,
    name: str,
    *,
    week1_start: date = date(2026, 10, 25),
) -> tuple[str, ScheduleResult]:
    """Creates an isolated file-backed SQLite DB with real schedule rows for Row 38a AppTest."""
    _, res = _build_fixture_state(week1_start=week1_start)
    # 2026-10-26 (day_idx=1, Mon), 2026-10-27 (day_idx=2, Tue), 2026-10-28 (day_idx=3, Wed)
    res.grid_lookup[(1, "101", "Morning")] = "Alice"
    res.grid_lookup[(1, "101", "Afternoon")] = "Bob"
    res.grid_lookup[(2, "101", "Morning")] = "Alice"
    res.grid_lookup[(2, "101", "Afternoon")] = "Bob"
    res.grid_lookup[(3, "101", "Morning")] = "Alice"
    res.grid_lookup[(3, "101", "Afternoon")] = "Bob"

    db_file = tmp_path / name
    engine, _maker = _seed_sqlite_schedule_db(db_file, res)
    asyncio.run(engine.dispose())
    return f"sqlite+aiosqlite:///{db_file.as_posix()}", res


def _run_38a_callout_and_perf_apptest_script(
    *,
    db_url_arg: str,
    today_iso: str,
    render_callout_tab: bool = True,
    render_perf_tab: bool = True,
    as_driver: bool = False,
) -> None:
    """Real Streamlit AppTest harness for Call-Out & Reliability Stats <-> Performance & Rankings."""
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
    from src import history_store as hs_mod
    from src import schedule_manager as sm_mod
    from src import swap_routes as sr_mod
    from src.auth import (
        SESSION_MANAGER_EMAIL_KEY,
        SESSION_PASSCODE_VERIFIED_KEY,
        SESSION_PASSCODE_VERSION_KEY,
        AuthContext,
    )
    from src.models import (
        CycleDateConfig,
        DriverProfile,
        ScheduleResult,
        SolverConfig,
        SystemConstraintParams,
        VehicleSpec,
    )
    from src.ui import callout_stats_tab as stats_ui
    from src.ui.performance_tab import render_performance_tab

    today_dt = date.fromisoformat(today_iso)
    w1_start = date(2026, 10, 25)
    cd = CycleDateConfig(week1_start=w1_start, cycle_length_days=14)
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1)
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
            unavailable_days=[],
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
            unavailable_days=[],
        ),
    ]
    grid_lookup: dict[tuple[int, str, str], str] = {
        (1, "101", "Morning"): "Alice",
        (1, "101", "Afternoon"): "Bob",
        (2, "101", "Morning"): "Alice",
        (2, "101", "Afternoon"): "Bob",
        (3, "101", "Morning"): "Alice",
        (3, "101", "Afternoon"): "Bob",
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

    if as_driver:
        auth_ctx = AuthContext.driver(
            passcode_version=1,
            driver_name="Alice",
            driver_pin_verified=True,
            driver_pin_version=1,
        )
        st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
        st.session_state[SESSION_PASSCODE_VERSION_KEY] = 1
        st.session_state.pop(SESSION_MANAGER_EMAIL_KEY, None)
    else:
        auth_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
        st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
        st.session_state[SESSION_PASSCODE_VERSION_KEY] = 1
        st.session_state[SESSION_MANAGER_EMAIL_KEY] = "fleet.manager@example.com"

    if "schedule_result" not in st.session_state:
        st.session_state["schedule_result"] = res
        st.session_state["cycle_dates"] = cd
        st.session_state["fleet"] = fleet
        st.session_state["drivers"] = drivers
        st.session_state["system_params"] = SystemConstraintParams()
        st.session_state["config"] = SolverConfig()
        st.session_state["db_read_error"] = False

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

    orig_db_sess = db_mod.get_db_session
    orig_att_sess = att_mod.get_db_session
    orig_sr_sess = sr_mod.get_db_session
    orig_db_init = db_mod.init_db
    orig_att_init = att_mod.init_db
    orig_sr_init = sr_mod.init_db
    orig_att_run = att_mod.run_async
    orig_stats_run = stats_ui.run_async
    orig_hs_run = hs_mod.run_async
    orig_stats_today = stats_ui.get_hub_today
    orig_att_today = att_mod.get_hub_today
    orig_sm_pub = sm_mod._get_published_schedule_blocks
    orig_stats_pub = stats_ui._get_published_schedule_blocks
    orig_stats_refresh = stats_ui._refresh_session_cache_from_db
    orig_stats_auth = stats_ui.get_current_auth_context

    def _run_sync(coro):  # type: ignore[no-untyped-def]
        return asyncio.run(coro)

    db_mod.get_db_session = _local_session  # type: ignore[assignment]
    att_mod.get_db_session = _local_session  # type: ignore[assignment]
    sr_mod.get_db_session = _local_session  # type: ignore[assignment]
    db_mod.init_db = _noop_init  # type: ignore[assignment]
    att_mod.init_db = _noop_init  # type: ignore[assignment]
    sr_mod.init_db = _noop_init  # type: ignore[assignment]
    att_mod.run_async = _run_sync  # type: ignore[assignment]
    stats_ui.run_async = _run_sync  # type: ignore[assignment]
    hs_mod.run_async = _run_sync  # type: ignore[assignment]
    stats_ui.get_hub_today = lambda: today_dt  # type: ignore[assignment]
    att_mod.get_hub_today = lambda: today_dt  # type: ignore[assignment]
    sm_mod._get_published_schedule_blocks = lambda: [("Primary", res, True)]  # type: ignore[assignment]
    stats_ui._get_published_schedule_blocks = lambda: [("Primary", res, True)]  # type: ignore[assignment]
    stats_ui._refresh_session_cache_from_db = lambda **_k: None  # type: ignore[assignment]
    stats_ui.get_current_auth_context = lambda: auth_ctx  # type: ignore[assignment]

    try:
        if render_callout_tab:
            stats_ui._render_callout_stats_tab()
        if render_perf_tab:
            render_performance_tab(
                auth_context=auth_ctx,
                db_degraded=False,
                session_factory=maker,
                as_of_date=today_dt,
                async_runner=_run_sync,
            )
    finally:
        db_mod.get_db_session = orig_db_sess
        att_mod.get_db_session = orig_att_sess
        sr_mod.get_db_session = orig_sr_sess
        db_mod.init_db = orig_db_init
        att_mod.init_db = orig_att_init
        sr_mod.init_db = orig_sr_init
        att_mod.run_async = orig_att_run
        stats_ui.run_async = orig_stats_run
        hs_mod.run_async = orig_hs_run
        stats_ui.get_hub_today = orig_stats_today
        att_mod.get_hub_today = orig_att_today
        sm_mod._get_published_schedule_blocks = orig_sm_pub
        stats_ui._get_published_schedule_blocks = orig_stats_pub
        stats_ui._refresh_session_cache_from_db = orig_stats_refresh
        stats_ui.get_current_auth_context = orig_stats_auth
        asyncio.run(engine.dispose())


def test_38a_reciprocal_navigation_callout_stats_and_performance_tab_apptest(
    tmp_path: Any,
) -> None:
    """Row 38a: Reciprocal Manager-only navigation works both ways via real Streamlit AppTest."""
    from streamlit.testing.v1 import AppTest

    from src.ui import performance_tab as perf_tab_mod

    db_url, _ = _setup_38a_sqlite_db(tmp_path, "38a_nav.db")

    # 1. Manager clicks Scorecard shortcut for Bob from Call-Out & Reliability Stats -> Tab 9
    at = AppTest.from_function(
        _run_38a_callout_and_perf_apptest_script,
        kwargs={
            "db_url_arg": db_url,
            "today_iso": "2026-10-26",
            "render_callout_tab": True,
            "render_perf_tab": True,
            "as_driver": False,
        },
        default_timeout=30,
    )
    at.run()
    assert not at.exception

    at.selectbox(key="callout_stats_scorecard_driver_select").select("Bob").run()
    assert not at.exception
    at.button(key="callout_stats_open_scorecard_btn_scheduler:bob").click()
    at.run()
    assert not at.exception
    assert (
        at.session_state[perf_tab_mod.PERF_ACTIVE_SUBVIEW_KEY]
        == perf_tab_mod.SUBVIEW_DRIVER_SCORECARDS
    )
    assert at.session_state["scorecard_driver_key"] == "scheduler:bob"
    assert at.session_state["scorecard_active_driver_key"] == "scheduler:bob"
    assert any(perf_tab_mod.PERFORMANCE_TAB_LABEL in s.value for s in at.success), (
        "Expected Tab 9 success cue after queuing scorecard navigation"
    )
    assert any(perf_tab_mod.CALLOUT_STATS_TAB_LABEL in c.value for c in at.caption), (
        "Expected reciprocal cue back to Call-Out & Reliability Stats in Driver Scorecards"
    )

    # 2. Manager clicks Performance Exceptions shortcut from Call-Out & Reliability Stats -> Tab 9
    at.button(key="callout_stats_open_exceptions_btn").click()
    at.run()
    assert not at.exception
    assert (
        at.session_state[perf_tab_mod.PERF_ACTIVE_SUBVIEW_KEY]
        == perf_tab_mod.SUBVIEW_PERFORMANCE_EXCEPTIONS
    )
    assert any(perf_tab_mod.CALLOUT_STATS_TAB_LABEL in c.value for c in at.caption), (
        "Expected reciprocal cue back to Call-Out & Reliability Stats in Performance Exceptions"
    )


@pytest.mark.parametrize(
    ("role_name", "auth_ctx"),
    [
        ("none", None),
        ("unauthenticated", AuthContext.unauthenticated()),
        ("driver_no_pin", AuthContext.driver(passcode_version=1)),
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
def test_38a_reciprocal_navigation_strictly_fail_closed_for_non_managers(
    monkeypatch: pytest.MonkeyPatch,
    role_name: str,
    auth_ctx: AuthContext | None,
) -> None:
    """Row 38a: Reciprocal navigation helpers & cues are strictly Manager-only and fail-closed."""
    from src.ui import performance_tab as perf_tab_mod

    state = _FakeSessionState()
    fake_st = _FakeStreamlit(state)
    monkeypatch.setattr(perf_tab_mod, "st", fake_st)

    assert (
        perf_tab_mod.render_manager_performance_exceptions_shortcut_button(
            source=perf_tab_mod.CALLOUT_STATS_TAB_LABEL,
            button_key=f"exc_btn_{role_name}",
            auth_context=auth_ctx,
        )
        is False
    )
    assert (
        perf_tab_mod.render_manager_callout_stats_return_cue(auth_context=auth_ctx)
        is False
    )
    assert fake_st.button_calls == []
    assert fake_st.captions == []
    assert perf_tab_mod.PERF_PENDING_NAV_TARGET_KEY not in state


def test_38a_reciprocal_navigation_denied_for_driver_apptest(
    tmp_path: Any,
) -> None:
    """Row 38a: Real AppTest confirms Driver role sees error and zero reciprocal cue on Tab 8/9."""
    from streamlit.testing.v1 import AppTest

    from src.ui import performance_tab as perf_tab_mod

    db_url, _ = _setup_38a_sqlite_db(tmp_path, "38a_nav_denied.db")
    at = AppTest.from_function(
        _run_38a_callout_and_perf_apptest_script,
        kwargs={
            "db_url_arg": db_url,
            "today_iso": "2026-10-26",
            "render_callout_tab": True,
            "render_perf_tab": True,
            "as_driver": True,
        },
        default_timeout=30,
    )
    at.run()
    assert not at.exception
    assert len(at.error) >= 2
    assert not any(perf_tab_mod.CALLOUT_STATS_TAB_LABEL in c.value for c in at.caption)
    assert perf_tab_mod.PERF_PENDING_NAV_TARGET_KEY not in at.session_state


def test_38a_quicklog_callout_optional_notice_minutes_none_zero_positive_and_invalid_apptest(
    tmp_path: Any,
) -> None:
    """Row 38a: Quick-Log Call-Out persists notice_minutes as None (blank), 0 (explicit zero), and 45, and rejects malformed input cleanly."""
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import (
        AsyncSession,
        async_sessionmaker,
        create_async_engine,
    )
    from streamlit.testing.v1 import AppTest

    from src.database import CallOutRecordORM

    db_url, _ = _setup_38a_sqlite_db(tmp_path, "38a_callout_timing.db")

    # 1. Invalid notice_minutes ("-5" and "abc") rejected with friendly st.error, zero DB write
    at = AppTest.from_function(
        _run_38a_callout_and_perf_apptest_script,
        kwargs={
            "db_url_arg": db_url,
            "today_iso": "2026-10-26",
            "render_callout_tab": True,
            "render_perf_tab": False,
            "as_driver": False,
        },
        default_timeout=30,
    )
    at.run()
    assert not at.exception

    alice_d1_key = "2026-10-26_Alice_101_Morning"
    bob_d1_key = "2026-10-26_Bob_101_Afternoon"

    at.text_input(key=f"qlog_notice_min_{alice_d1_key}").set_value("-5")
    at.button(key=f"btn_qlog_callout_{alice_d1_key}").click()
    at.run()
    assert not at.exception
    assert len(at.error) >= 1

    at.text_input(key=f"qlog_notice_min_{alice_d1_key}").set_value("abc")
    at.button(key=f"btn_qlog_callout_{alice_d1_key}").click()
    at.run()
    assert not at.exception
    assert len(at.error) >= 1

    # 2. Blank notice_minutes -> persisted as None (does not slow down 1-click quick-log)
    at.text_input(key=f"qlog_notice_min_{alice_d1_key}").set_value("")
    at.button(key=f"btn_qlog_callout_{alice_d1_key}").click()
    at.run()
    assert not at.exception
    assert len(at.error) == 0

    # 3. Explicit "0" -> persisted as 0 (NOT None!)
    at.text_input(key=f"qlog_notice_min_{bob_d1_key}").set_value("0")
    at.button(key=f"btn_qlog_callout_{bob_d1_key}").click()
    at.run()
    assert not at.exception
    assert len(at.error) == 0

    # 4. Positive "45" on 2026-10-27 -> persisted as 45
    at2 = AppTest.from_function(
        _run_38a_callout_and_perf_apptest_script,
        kwargs={
            "db_url_arg": db_url,
            "today_iso": "2026-10-27",
            "render_callout_tab": True,
            "render_perf_tab": False,
            "as_driver": False,
        },
        default_timeout=30,
    )
    at2.run()
    assert not at2.exception
    alice_d2_key = "2026-10-27_Alice_101_Morning"
    at2.text_input(key=f"qlog_notice_min_{alice_d2_key}").set_value("45")
    at2.button(key=f"btn_qlog_callout_{alice_d2_key}").click()
    at2.run()
    assert not at2.exception
    assert len(at2.error) == 0

    async def _load_callouts() -> list[CallOutRecordORM]:
        eng = create_async_engine(db_url)
        sf = async_sessionmaker(bind=eng, class_=AsyncSession, expire_on_commit=False)
        try:
            async with sf() as s:
                rows = (
                    (
                        await s.execute(
                            select(CallOutRecordORM).order_by(
                                CallOutRecordORM.calendar_date,
                                CallOutRecordORM.driver,
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                return list(rows)
        finally:
            await eng.dispose()

    saved = asyncio.run(_load_callouts())
    assert len(saved) == 3
    by_key = {(r.calendar_date, r.driver): r for r in saved}
    assert by_key[("2026-10-26", "Alice")].notice_minutes is None
    assert by_key[("2026-10-26", "Bob")].notice_minutes == 0
    assert by_key[("2026-10-26", "Bob")].notice_minutes is not None
    assert by_key[("2026-10-27", "Alice")].notice_minutes == 45


def test_38a_quicklog_tardiness_optional_timing_none_zero_populated_and_invalid_apptest(
    tmp_path: Any,
) -> None:
    """Row 38a: Quick-Log Tardiness persists omitted (None), explicit 0, and populated start/arrival/minutes_late, and rejects invalid input cleanly."""
    from datetime import UTC, datetime

    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import (
        AsyncSession,
        async_sessionmaker,
        create_async_engine,
    )
    from streamlit.testing.v1 import AppTest

    from src.attendance_time import coerce_db_utc_datetime
    from src.database import TardinessRecordORM

    db_url, _ = _setup_38a_sqlite_db(tmp_path, "38a_tardy_timing.db")

    at = AppTest.from_function(
        _run_38a_callout_and_perf_apptest_script,
        kwargs={
            "db_url_arg": db_url,
            "today_iso": "2026-10-26",
            "render_callout_tab": True,
            "render_perf_tab": False,
            "as_driver": False,
        },
        default_timeout=30,
    )
    at.run()
    assert not at.exception

    alice_d1_key = "2026-10-26_Alice_101_Morning"
    bob_d1_key = "2026-10-26_Bob_101_Afternoon"

    # 1. Malformed clock time ("25:99", bare number "15") and inconsistent minutes rejected cleanly with zero DB write
    at.text_input(key=f"qlog_sched_start_{alice_d1_key}").set_value("25:99")
    at.button(key=f"btn_qlog_tardy_{alice_d1_key}").click()
    at.run()
    assert not at.exception
    assert len(at.error) >= 1

    at.text_input(key=f"qlog_sched_start_{alice_d1_key}").set_value("15")
    at.button(key=f"btn_qlog_tardy_{alice_d1_key}").click()
    at.run()
    assert not at.exception
    assert len(at.error) >= 1

    at.text_input(key=f"qlog_sched_start_{alice_d1_key}").set_value("06:00")
    at.text_input(key=f"qlog_actual_arrival_{alice_d1_key}").set_value("06:15")
    at.text_input(key=f"qlog_minutes_late_{alice_d1_key}").set_value("5")
    at.button(key=f"btn_qlog_tardy_{alice_d1_key}").click()
    at.run()
    assert not at.exception
    assert len(at.error) >= 1

    # 2. All optional fields omitted (blank) -> persisted as (None, None, None)
    at.text_input(key=f"qlog_sched_start_{alice_d1_key}").set_value("")
    at.text_input(key=f"qlog_actual_arrival_{alice_d1_key}").set_value("")
    at.text_input(key=f"qlog_minutes_late_{alice_d1_key}").set_value("")
    at.button(key=f"btn_qlog_tardy_{alice_d1_key}").click()
    at.run()
    assert not at.exception
    assert len(at.error) == 0

    # 3. Explicit "0" for minutes_late -> persisted as 0 (NOT None!)
    at.text_input(key=f"qlog_minutes_late_{bob_d1_key}").set_value("0")
    at.button(key=f"btn_qlog_tardy_{bob_d1_key}").click()
    at.run()
    assert not at.exception
    assert len(at.error) == 0

    # 4. Populated start/arrival/minutes on 2026-10-27 (PDT = UTC-7 -> 06:00 PT = 13:00 UTC)
    at2 = AppTest.from_function(
        _run_38a_callout_and_perf_apptest_script,
        kwargs={
            "db_url_arg": db_url,
            "today_iso": "2026-10-27",
            "render_callout_tab": True,
            "render_perf_tab": False,
            "as_driver": False,
        },
        default_timeout=30,
    )
    at2.run()
    assert not at2.exception
    alice_d2_key = "2026-10-27_Alice_101_Morning"
    at2.text_input(key=f"qlog_sched_start_{alice_d2_key}").set_value("06:00")
    at2.text_input(key=f"qlog_actual_arrival_{alice_d2_key}").set_value("06:15")
    at2.text_input(key=f"qlog_minutes_late_{alice_d2_key}").set_value("15")
    at2.button(key=f"btn_qlog_tardy_{alice_d2_key}").click()
    at2.run()
    assert not at2.exception
    assert len(at2.error) == 0

    async def _load_tardies() -> list[TardinessRecordORM]:
        eng = create_async_engine(db_url)
        sf = async_sessionmaker(bind=eng, class_=AsyncSession, expire_on_commit=False)
        try:
            async with sf() as s:
                rows = (
                    (
                        await s.execute(
                            select(TardinessRecordORM).order_by(
                                TardinessRecordORM.calendar_date,
                                TardinessRecordORM.driver,
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                return list(rows)
        finally:
            await eng.dispose()

    saved = asyncio.run(_load_tardies())
    assert len(saved) == 3
    by_key = {(r.calendar_date, r.driver): r for r in saved}

    alice_d1 = by_key[("2026-10-26", "Alice")]
    assert alice_d1.scheduled_start_time is None
    assert alice_d1.actual_arrival_time is None
    assert alice_d1.minutes_late is None

    bob_d1 = by_key[("2026-10-26", "Bob")]
    assert bob_d1.scheduled_start_time is None
    assert bob_d1.actual_arrival_time is None
    assert bob_d1.minutes_late == 0
    assert bob_d1.minutes_late is not None

    alice_d2 = by_key[("2026-10-27", "Alice")]
    assert coerce_db_utc_datetime(alice_d2.scheduled_start_time) == datetime(
        2026, 10, 27, 13, 0, tzinfo=UTC
    )
    assert coerce_db_utc_datetime(alice_d2.actual_arrival_time) == datetime(
        2026, 10, 27, 13, 15, tzinfo=UTC
    )
    assert alice_d2.minutes_late == 15

    # 5. Re-render Call-Out & Reliability Stats after durable writes -> analytics & ledger intact
    at3 = AppTest.from_function(
        _run_38a_callout_and_perf_apptest_script,
        kwargs={
            "db_url_arg": db_url,
            "today_iso": "2026-10-27",
            "render_callout_tab": True,
            "render_perf_tab": False,
            "as_driver": False,
        },
        default_timeout=30,
    )
    at3.run()
    assert not at3.exception
    assert len(at3.dataframe) >= 2


def test_38b_callout_stats_vacate_retain_race_reclassification_and_redacted_broadcast_apptest(
    tmp_path: Any,
) -> None:
    """Row 38b: Call-Out Stats preserves Vacate vs Retain, redacted broadcast (canary-free), and 1-Click Reclassification (single row, timing preserved)."""
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import (
        AsyncSession,
        async_sessionmaker,
        create_async_engine,
    )
    from streamlit.testing.v1 import AppTest

    from src.database import CallOutRecordORM

    db_url, _ = _setup_38a_sqlite_db(tmp_path, "38b_stats_safe.db")

    # 1. Log Call-Out for Alice (Vacate=True, notice_minutes="0") and Bob (Retain vacate=False, notice_minutes="30")
    at = AppTest.from_function(
        _run_38a_callout_and_perf_apptest_script,
        kwargs={
            "db_url_arg": db_url,
            "today_iso": "2026-10-26",
            "render_callout_tab": True,
            "render_perf_tab": False,
            "as_driver": False,
        },
        default_timeout=30,
    )
    at.run()
    assert not at.exception

    alice_key = "2026-10-26_Alice_101_Morning"
    bob_key = "2026-10-26_Bob_101_Afternoon"

    at.checkbox(key=f"qlog_vacate_{alice_key}").set_value(True)
    at.text_input(key=f"qlog_notice_min_{alice_key}").set_value("0")
    at.button(key=f"btn_qlog_callout_{alice_key}").click()
    at.run()
    assert not at.exception
    assert len(at.error) == 0

    at.checkbox(key=f"qlog_vacate_{bob_key}").set_value(False)
    at.text_input(key=f"qlog_notice_min_{bob_key}").set_value("30")
    at.button(key=f"btn_qlog_callout_{bob_key}").click()
    at.run()
    assert not at.exception
    assert len(at.error) == 0

    # 2. 1-Click Reclassify the first incident to Excused — single DB row updated, notice_minutes preserved
    at.button(key="btn_reclassify_excused_toggle").click()
    at.run()
    assert not at.exception
    assert len(at.error) == 0

    async def _load_callouts() -> list[CallOutRecordORM]:
        eng = create_async_engine(db_url)
        sf = async_sessionmaker(bind=eng, class_=AsyncSession, expire_on_commit=False)
        try:
            async with sf() as s:
                return list((await s.execute(select(CallOutRecordORM))).scalars().all())
        finally:
            await eng.dispose()

    saved = asyncio.run(_load_callouts())
    assert len(saved) == 2
    by_drv = {r.driver: r for r in saved}
    assert by_drv["Alice"].vacated_to_open is True
    assert by_drv["Alice"].notice_minutes == 0
    assert by_drv["Bob"].vacated_to_open is False
    assert by_drv["Bob"].notice_minutes == 30
    assert any(r.is_excused is True for r in saved)


def test_rem08_compute_rolling_callout_metrics_explicit_today_is_clock_invariant(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """REM-08 (44.5-B1): Explicit `today` anchors rolling lookback independently of wall-clock date."""
    from contextlib import asynccontextmanager

    from src import attendance_service as att_mod
    from src import swap_routes as swap_mod
    from src.models import _format_called_out_cell

    state, res = _build_fixture_state(week1_start=date(2026, 10, 25))
    res.grid_lookup[(1, "101", "Morning")] = _format_called_out_cell("Alice")
    db_file = tmp_path / "rem08_clock.db"
    engine, maker = _seed_sqlite_schedule_db(db_file, res)

    async def _noop_init() -> None:
        return None

    @asynccontextmanager
    async def _fake_session() -> Any:
        async with maker() as s:
            yield s

    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    monkeypatch.setattr(swap_mod, "init_db", _noop_init)
    monkeypatch.setattr(swap_mod, "get_db_session", _fake_session)
    monkeypatch.setattr(att_mod, "init_db", _noop_init)
    monkeypatch.setattr(att_mod, "get_db_session", _fake_session)
    monkeypatch.setattr(att_mod, "run_async", lambda coro: asyncio.run(coro))
    monkeypatch.setattr(
        att_mod,
        "_get_published_schedule_blocks",
        lambda: [("2026-10-25", "Primary", res, True)],
    )
    monkeypatch.setattr(att_mod, "st", _FakeStreamlit(state))
    # Simulate a wall-clock date years in the future (>60 days past 2026-10-26)
    monkeypatch.setattr(att_mod, "_pacific_today", lambda: date(2030, 1, 1))

    try:
        metrics = att_mod._compute_rolling_callout_metrics(
            window_days=60,
            include_future_cycle_days=False,
            today=date(2026, 10, 29),
            auth_context=mgr_ctx,
        )
        assert any(
            ev.get("driver") == "Alice" and ev.get("calendar_date") == "2026-10-26"
            for ev in metrics["callout_events"]
        )
        assert metrics["attendance_summaries"]["Alice"].unexcused_callouts == 1
    finally:
        asyncio.run(engine.dispose())


# ==============================================================================
# TASK 2 — DYNAMIC WINDOW INTRO, SCOPED KEY, INLINE TIMING & FUTURE TARDY GUARD
# ==============================================================================


def test_callout_stats_dynamic_rolling_window_intro_caption_apptest(
    tmp_path: Any,
) -> None:
    """Issue 4 / A5: Intro caption updates dynamically across 30/60/90-day lookback selections."""
    from streamlit.testing.v1 import AppTest

    db_url, _ = _setup_38a_sqlite_db(tmp_path, "task2_window_intro.db")
    at = AppTest.from_function(
        _run_38a_callout_and_perf_apptest_script,
        kwargs={
            "db_url_arg": db_url,
            "today_iso": "2026-10-26",
            "render_callout_tab": True,
            "render_perf_tab": False,
            "as_driver": False,
        },
        default_timeout=30,
    )
    at.run()
    assert not at.exception
    assert any("rolling **60-day window**" in c.value for c in at.caption)

    at.selectbox(key="callout_stats_window_days").select(30).run()
    assert not at.exception
    assert any("rolling **30-day window**" in c.value for c in at.caption)
    assert not any("rolling **60-day window**" in c.value for c in at.caption)

    at.selectbox(key="callout_stats_window_days").select(90).run()
    assert not at.exception
    assert any("rolling **90-day window**" in c.value for c in at.caption)
    assert not any("rolling **30-day window**" in c.value for c in at.caption)

    at.selectbox(key="callout_stats_window_days").select(60).run()
    assert not at.exception
    assert any("rolling **60-day window**" in c.value for c in at.caption)


def test_callout_stats_bidirectional_driver_scoped_scorecard_key_rerun_race_apptest(
    tmp_path: Any,
) -> None:
    """Issue 3 / A4: Switching A -> B (and B -> A) scopes button key so stale clicks act on neither A nor B."""
    from streamlit.testing.v1 import AppTest

    from src.ui import performance_tab as perf_tab_mod

    db_url, _ = _setup_38a_sqlite_db(tmp_path, "task2_scoped_key_race.db")
    at = AppTest.from_function(
        _run_38a_callout_and_perf_apptest_script,
        kwargs={
            "db_url_arg": db_url,
            "today_iso": "2026-10-26",
            "render_callout_tab": True,
            "render_perf_tab": True,
            "as_driver": False,
        },
        default_timeout=30,
    )
    at.run()
    assert not at.exception
    assert (
        at.session_state[perf_tab_mod.PERF_ACTIVE_SUBVIEW_KEY]
        == perf_tab_mod.SUBVIEW_HUB_OVERVIEW
    )

    # 1. A -> B rerun race: select Bob AND click stale Alice button in same pre-rerun batch
    at.selectbox(key="callout_stats_scorecard_driver_select").select("Bob")
    at.button(key="callout_stats_open_scorecard_btn_scheduler:alice").click()
    at.run()
    assert not at.exception
    assert perf_tab_mod.PERF_PENDING_NAV_TARGET_KEY not in at.session_state
    assert (
        at.session_state[perf_tab_mod.PERF_ACTIVE_SUBVIEW_KEY]
        == perf_tab_mod.SUBVIEW_HUB_OVERVIEW
    )
    assert "scorecard_driver_key" not in at.session_state
    assert "scorecard_active_driver_key" not in at.session_state

    # Fresh click on Bob's scoped button targets strictly Bob
    at.button(key="callout_stats_open_scorecard_btn_scheduler:bob").click()
    at.run()
    assert not at.exception
    assert (
        at.session_state[perf_tab_mod.PERF_ACTIVE_SUBVIEW_KEY]
        == perf_tab_mod.SUBVIEW_DRIVER_SCORECARDS
    )
    assert at.session_state["scorecard_driver_key"] == "scheduler:bob"
    assert at.session_state["scorecard_active_driver_key"] == "scheduler:bob"

    # Switch Tab 9 away from Driver Scorecards via Exceptions shortcut before reverse race
    at.button(key="callout_stats_open_exceptions_btn").click()
    at.run()
    assert not at.exception
    assert (
        at.session_state[perf_tab_mod.PERF_ACTIVE_SUBVIEW_KEY]
        == perf_tab_mod.SUBVIEW_PERFORMANCE_EXCEPTIONS
    )

    # 2. B -> A rerun race: select Alice AND click stale Bob button in same pre-rerun batch
    at.selectbox(key="callout_stats_scorecard_driver_select").select("Alice")
    at.button(key="callout_stats_open_scorecard_btn_scheduler:bob").click()
    at.run()
    assert not at.exception
    assert perf_tab_mod.PERF_PENDING_NAV_TARGET_KEY not in at.session_state
    assert (
        at.session_state[perf_tab_mod.PERF_ACTIVE_SUBVIEW_KEY]
        == perf_tab_mod.SUBVIEW_PERFORMANCE_EXCEPTIONS
    )
    assert at.session_state.get("scorecard_active_driver_key") != "scheduler:alice"

    # Fresh click on Alice's scoped button targets strictly Alice
    at.button(key="callout_stats_open_scorecard_btn_scheduler:alice").click()
    at.run()
    assert not at.exception
    assert (
        at.session_state[perf_tab_mod.PERF_ACTIVE_SUBVIEW_KEY]
        == perf_tab_mod.SUBVIEW_DRIVER_SCORECARDS
    )
    assert at.session_state["scorecard_driver_key"] == "scheduler:alice"
    assert at.session_state["scorecard_active_driver_key"] == "scheduler:alice"


def test_callout_stats_immediate_inline_timing_validation_quicklog_and_adhoc_apptest(
    tmp_path: Any,
) -> None:
    """Issue 6a / A7: Invalid 99:99 and -5 show immediate inline st.warning while keeping buttons enabled and blocking DB writes on submit."""
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import (
        AsyncSession,
        async_sessionmaker,
        create_async_engine,
    )
    from streamlit.testing.v1 import AppTest

    from src.database import CallOutRecordORM, TardinessRecordORM

    db_url, _ = _setup_38a_sqlite_db(tmp_path, "task2_inline_timing.db")
    at = AppTest.from_function(
        _run_38a_callout_and_perf_apptest_script,
        kwargs={
            "db_url_arg": db_url,
            "today_iso": "2026-10-26",
            "render_callout_tab": True,
            "render_perf_tab": False,
            "as_driver": False,
        },
        default_timeout=30,
    )
    at.run()
    assert not at.exception

    alice_d1_key = "2026-10-26_Alice_101_Morning"

    # 1. Daily Quick-Log immediate inline warnings for 99:99 and -5 without clicking submit
    at.text_input(key=f"qlog_sched_start_{alice_d1_key}").set_value("99:99")
    at.text_input(key=f"qlog_notice_min_{alice_d1_key}").set_value("-5")
    at.run()
    assert not at.exception
    assert any("Scheduled Start" in w.value and "HH:MM" in w.value for w in at.warning)
    assert any("Call-Out Notice" in w.value and ">= 0" in w.value for w in at.warning)
    assert at.button(key=f"btn_qlog_callout_{alice_d1_key}").disabled is False
    assert at.button(key=f"btn_qlog_tardy_{alice_d1_key}").disabled is False

    # Submitting Quick-Log Call-Out blocks DB write with st.error
    at.button(key=f"btn_qlog_callout_{alice_d1_key}").click()
    at.run()
    assert not at.exception
    assert len(at.error) >= 1

    # Clear Call-Out notice, set Minutes Late = -5 alongside 99:99 -> immediate warning + Tardy submit blocked
    at.text_input(key=f"qlog_notice_min_{alice_d1_key}").set_value("")
    at.text_input(key=f"qlog_minutes_late_{alice_d1_key}").set_value("-5")
    at.run()
    assert not at.exception
    assert any("Minutes Late" in w.value and ">= 0" in w.value for w in at.warning)
    assert any("Scheduled Start" in w.value and "HH:MM" in w.value for w in at.warning)
    at.button(key=f"btn_qlog_tardy_{alice_d1_key}").click()
    at.run()
    assert not at.exception
    assert len(at.error) >= 1

    # Reset Quick-Log inputs so Ad-Hoc section is isolated
    at.text_input(key=f"qlog_sched_start_{alice_d1_key}").set_value("")
    at.text_input(key=f"qlog_minutes_late_{alice_d1_key}").set_value("")
    at.run()

    # 2. Ad-Hoc Optional Timing (Tardy mode): 99:99 and -5 show immediate inline st.warning
    at.radio(key="stats_log_incident_mode").set_value("tardy").run()
    at.text_input(key="stats_log_sched_start_input").set_value("99:99")
    at.text_input(key="stats_log_minutes_late_input").set_value("-5")
    at.run()
    assert not at.exception
    assert any("Scheduled Start" in w.value and "HH:MM" in w.value for w in at.warning)
    assert any("Minutes Late" in w.value and ">= 0" in w.value for w in at.warning)
    assert at.button(key="btn_stats_submit_incident").disabled is False

    at.button(key="btn_stats_submit_incident").click()
    at.run()
    assert not at.exception
    assert len(at.error) >= 1

    # 3. Ad-Hoc Optional Timing (Call-Out mode): -5 notice and 99:99 start show immediate inline warning
    at.text_input(key="stats_log_minutes_late_input").set_value("")
    at.radio(key="stats_log_incident_mode").set_value("callout_keep").run()
    at.text_input(key="stats_log_notice_minutes_input").set_value("-5")
    at.text_input(key="stats_log_sched_start_input").set_value("99:99")
    at.run()
    assert not at.exception
    assert any("Notice Given" in w.value and ">= 0" in w.value for w in at.warning)
    assert any("Scheduled Start" in w.value and "HH:MM" in w.value for w in at.warning)
    assert at.button(key="btn_stats_submit_incident").disabled is False

    at.button(key="btn_stats_submit_incident").click()
    at.run()
    assert not at.exception
    assert len(at.error) >= 1

    async def _count_rows() -> tuple[int, int]:
        eng = create_async_engine(db_url)
        sf = async_sessionmaker(bind=eng, class_=AsyncSession, expire_on_commit=False)
        try:
            async with sf() as s:
                cos = (await s.execute(select(CallOutRecordORM))).scalars().all()
                tds = (await s.execute(select(TardinessRecordORM))).scalars().all()
                return (len(cos), len(tds))
        finally:
            await eng.dispose()

    co_cnt, td_cnt = asyncio.run(_count_rows())
    assert co_cnt == 0
    assert td_cnt == 0


def test_future_date_tardiness_rejected_server_side_and_ui_while_future_callout_allowed(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A7: Server-side `_db_record_tardiness` rejects future dates (`ValueError`, 0 DB writes), UI disables future tardy with warning, and future call-outs succeed."""
    from contextlib import asynccontextmanager

    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import (
        AsyncSession,
        async_sessionmaker,
        create_async_engine,
    )
    from streamlit.testing.v1 import AppTest

    from src import attendance_service as att_mod
    from src.database import CallOutRecordORM, TardinessRecordORM

    # 1. Server-side async DB guard (explicit `today` and default `today=None` via `get_hub_today`)
    _, res = _build_fixture_state(week1_start=date(2026, 10, 25))
    db_file = tmp_path / "task2_future_server.db"
    engine, maker = _seed_sqlite_schedule_db(db_file, res)
    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)

    async def _noop_init() -> None:
        return None

    @asynccontextmanager
    async def _fake_session() -> Any:
        async with maker() as s:
            yield s

    monkeypatch.setattr(att_mod, "init_db", _noop_init)
    monkeypatch.setattr(att_mod, "get_db_session", _fake_session)
    monkeypatch.setattr(att_mod, "get_hub_today", lambda: date(2026, 10, 26))

    async def _verify_server_guard() -> None:
        with pytest.raises(ValueError, match="future"):
            await att_mod._db_record_tardiness(
                calendar_date_iso="2026-10-27",
                driver_name="Alice",
                vehicle_id="101",
                shift_key="Morning",
                day_idx=2,
                today=date(2026, 10, 26),
                auth_context=mgr_ctx,
            )
        with pytest.raises(ValueError, match="future"):
            await att_mod._db_record_tardiness(
                calendar_date_iso="2026-10-28",
                driver_name="Alice",
                vehicle_id="101",
                shift_key="Morning",
                day_idx=3,
                auth_context=mgr_ctx,
            )
        # Same-day tardy succeeds
        saved_today = await att_mod._db_record_tardiness(
            calendar_date_iso="2026-10-26",
            driver_name="Alice",
            vehicle_id="101",
            shift_key="Morning",
            day_idx=1,
            auth_context=mgr_ctx,
        )
        assert saved_today["calendarDate"] == "2026-10-26"

        async with maker() as s:
            rows = (await s.execute(select(TardinessRecordORM))).scalars().all()
            assert len(rows) == 1
            assert rows[0].calendar_date == "2026-10-26"

    try:
        asyncio.run(_verify_server_guard())
    finally:
        asyncio.run(engine.dispose())

    # 2. UI AppTest: Quick-Log and Ad-Hoc warn + disable Tardy on future date while Call-Out succeeds
    db_url, _ = _setup_38a_sqlite_db(tmp_path, "task2_future_ui.db")
    at = AppTest.from_function(
        _run_38a_callout_and_perf_apptest_script,
        kwargs={
            "db_url_arg": db_url,
            "today_iso": "2026-10-26",
            "render_callout_tab": True,
            "render_perf_tab": False,
            "as_driver": False,
        },
        default_timeout=30,
    )
    at.run()
    assert not at.exception

    # Daily Quick-Log future date 2026-10-28 (> 2026-10-26)
    at.date_input(key="stats_daily_quick_log_date").set_value(date(2026, 10, 28)).run()
    assert not at.exception
    assert any(
        "future" in w.value.lower() and "tardi" in w.value.lower() for w in at.warning
    )
    assert at.button(key="btn_qlog_tardy_2026-10-28_Alice_101_Morning").disabled is True
    assert (
        at.button(key="btn_qlog_callout_2026-10-28_Alice_101_Morning").disabled is False
    )

    # Future Call-Out in Daily Quick-Log still succeeds
    at.button(key="btn_qlog_callout_2026-10-28_Alice_101_Morning").click()
    at.run()
    assert not at.exception
    assert len(at.error) == 0

    # Ad-Hoc future date 2026-10-28 in Tardy mode -> warning + disabled submit
    at.selectbox(key="stats_log_driver_select").select("Bob").run()
    at.radio(key="stats_log_date_mode").set_value("calendar_picker").run()
    at.date_input(key="stats_cal_date_picker_Bob").set_value(date(2026, 10, 28)).run()
    at.radio(key="stats_log_incident_mode").set_value("tardy").run()
    assert not at.exception
    assert any(
        "future" in w.value.lower() and "tardi" in w.value.lower() for w in at.warning
    )
    assert at.button(key="btn_stats_submit_incident").disabled is True

    # Switching Ad-Hoc to Call-Out mode on future date 2026-10-28 enables submit and succeeds
    at.radio(key="stats_log_incident_mode").set_value("callout_keep").run()
    assert at.button(key="btn_stats_submit_incident").disabled is False
    at.button(key="btn_stats_submit_incident").click()
    at.run()
    assert not at.exception
    assert len(at.error) == 0

    async def _load_counts() -> tuple[list[CallOutRecordORM], list[TardinessRecordORM]]:
        eng = create_async_engine(db_url)
        sf = async_sessionmaker(bind=eng, class_=AsyncSession, expire_on_commit=False)
        try:
            async with sf() as s:
                cos = list((await s.execute(select(CallOutRecordORM))).scalars().all())
                tds = list(
                    (await s.execute(select(TardinessRecordORM))).scalars().all()
                )
                return (cos, tds)
        finally:
            await eng.dispose()

    saved_cos, saved_tds = asyncio.run(_load_counts())
    assert len(saved_tds) == 0
    assert {(c.calendar_date, c.driver) for c in saved_cos} == {
        ("2026-10-28", "Alice"),
        ("2026-10-28", "Bob"),
    }


def test_daily_quick_log_overlapping_blocks_displays_source_block_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Overlapping published blocks on the same date surface subtle `row['source_label']` tags on Daily Quick-Log rows."""
    state1, res1 = _build_fixture_state(week1_start=date(2026, 10, 25))
    res1.grid_lookup[(1, "101", "Morning")] = "Alice"  # 2026-10-26

    _, res2 = _build_fixture_state(week1_start=date(2026, 10, 26))
    res2.grid_lookup[(0, "102", "Afternoon")] = "Bob"  # 2026-10-26

    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    empty_metrics = {
        "window_days": 60,
        "start_cutoff": "2026-09-01",
        "end_cutoff": "2026-10-29",
        "fleet_co_pct": 0.0,
        "fleet_callouts": 0,
        "fleet_scheduled": 2,
        "fleet_td_pct": 0.0,
        "fleet_tardies": 0,
        "fleet_worked": 2,
        "fleet_ontime_pct": 100.0,
        "fleet_rel_pct": 100.0,
        "morning_callouts": 0,
        "morning_tardies": 0,
        "afternoon_callouts": 0,
        "afternoon_tardies": 0,
        "driver_rows": [],
        "combined_events": [],
    }

    monkeypatch.setattr(stats_mod, "get_current_auth_context", lambda: mgr_ctx)
    monkeypatch.setattr(stats_mod, "get_hub_today", lambda: date(2026, 10, 26))
    monkeypatch.setattr(
        stats_mod, "_compute_rolling_callout_metrics", lambda **_k: empty_metrics
    )
    monkeypatch.setattr(
        stats_mod,
        "_db_list_incidents_for_date",
        lambda *_a, **_k: ([], []),
    )
    monkeypatch.setattr(stats_mod, "run_async", lambda val: val)
    monkeypatch.setattr(
        stats_mod, "_get_driver_scheduled_dates_list", lambda *_a, **_k: []
    )
    monkeypatch.setattr(stats_mod, "_find_driver_shift_on_date", lambda *_a, **_k: None)

    # 1. Single published block on 2026-10-26 -> no source_label clutter
    monkeypatch.setattr(
        stats_mod,
        "_collect_all_schedule_blocks_for_analytics",
        lambda **_k: [("Block Alpha", res1, True)],
    )
    st_single = _FakeStreamlit(
        state1,
        date_input_values={"stats_daily_quick_log_date": date(2026, 10, 26)},
    )
    monkeypatch.setattr(stats_mod, "st", st_single)
    stats_mod._render_callout_stats_tab()
    assert not any("Block Alpha" in m for m in st_single.markdown_calls)

    # 2. Two overlapping published blocks on 2026-10-26 -> both source_label tags surfaced
    monkeypatch.setattr(
        stats_mod,
        "_collect_all_schedule_blocks_for_analytics",
        lambda **_k: [("Block Alpha", res1, True), ("Block Beta", res2, True)],
    )
    st_overlap = _FakeStreamlit(
        state1,
        date_input_values={"stats_daily_quick_log_date": date(2026, 10, 26)},
    )
    monkeypatch.setattr(stats_mod, "st", st_overlap)
    stats_mod._render_callout_stats_tab()
    alice_md = next(m for m in st_overlap.markdown_calls if m.startswith("**Alice**"))
    bob_md = next(m for m in st_overlap.markdown_calls if m.startswith("**Bob**"))
    assert "Block Alpha" in alice_md
    assert "Block Beta" in bob_md


def test_f02_availability_rules_failed_resolve_surfaces_error_and_preserves_staged_pto(
    async_db_engine: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 1 (F-02 / A1): Clicking 'Save Availability & Rules + Re-Solve Schedule'
    when CP-SAT returns a non-solution status (`INFEASIBLE`) via real SQLite persistence
    must display `st.error`, keep staged PTO (`_PTO_STAGED_MAP_KEY`), and NOT show
    `st.success` or call `st.rerun()`.
    """
    from contextlib import asynccontextmanager

    from ortools.sat.python import cp_model
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    import src.state_persistence as sp_mod

    factory = async_sessionmaker(
        async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    @asynccontextmanager
    async def _db_ctx() -> Any:
        async with factory() as sess:
            yield sess

    async def _noop_init() -> None:
        return None

    state, _ = _build_fixture_state()
    state["config"] = SolverConfig(time_limit_seconds=2.0, use_rank_priority_mode=False)
    staged_pto = {"Alice": [2, 3]}
    state[rules_mod._PTO_STAGED_CYCLE_KEY] = state[
        "cycle_dates"
    ].week1_start.isoformat()
    state[rules_mod._PTO_STAGED_MAP_KEY] = dict(staged_pto)
    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)

    st_rules = _FakeStreamlit(
        state,
        button_clicks={"Save Availability & Rules + Re-Solve Schedule": True},
    )
    reruns: list[bool] = []
    st_rules.rerun = lambda: reruns.append(True)  # type: ignore[method-assign]

    monkeypatch.setattr(rules_mod, "st", st_rules)
    monkeypatch.setattr(sp_mod, "st", st_rules)
    monkeypatch.setattr(rules_mod, "get_current_auth_context", lambda: mgr_ctx)
    monkeypatch.setattr(
        rules_mod, "_render_driver_roster_add_remove_email_manager", lambda **_k: None
    )
    monkeypatch.setattr(sp_mod, "get_db_session", _db_ctx)
    monkeypatch.setattr(sp_mod, "init_db", _noop_init)
    monkeypatch.setattr(sp_mod, "run_async", lambda coro: asyncio.run(coro))
    monkeypatch.setattr(
        cp_model.CpSolver, "Solve", lambda _self, _model: cp_model.INFEASIBLE
    )

    rules_mod._render_availability_rules_tab()

    assert any("INFEASIBLE" in msg for msg in st_rules.errors)
    assert st_rules.successes == []
    assert reruns == []
    assert state.get(rules_mod._PTO_STAGED_MAP_KEY) == staged_pto
