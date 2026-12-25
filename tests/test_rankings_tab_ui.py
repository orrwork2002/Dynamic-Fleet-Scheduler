"""Tests for Manager-only `🏆 Driver Rankings & Priority` UI tab (`src/ui/rankings_tab.py`).

Uses real SQLite (via `async_db_engine`), real `src/ranking_engine.py`, and real
`src/ranking_store.py` collaborators — mocking only Streamlit UI widget boundaries.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Self

import pandas as pd
import pytest
import streamlit as st
from sqlalchemy import event, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from streamlit.testing.v1 import AppTest

from src.auth import (
    AuthContext,
    AuthorizationError,
    logout_manager,
)
from src.database import (
    AssignmentRecordORM,
    CallOutRecordORM,
    CycleDateConfigORM,
    DriverProfileORM,
    RankingMetricDefinitionORM,
    RankingPolicyConfigORM,
    SamsaraImportBatchORM,
    SamsaraShiftRecordORM,
    VehicleSpecORM,
)
from src.models import (
    DriverProfile,
    get_hub_today,
)
from src.ranking_engine import (
    BUILTIN_METRIC_ATTENDANCE_RELIABILITY,
    DIRECTION_HIGHER_IS_BETTER,
    DIRECTION_LOWER_IS_BETTER,
    NORM_MODE_FLEET_MINMAX,
    RankingMetricSpec,
    RankingPolicyConfig,
    evaluate_driver_rankings,
)
from src.ranking_history_store import (
    CAUSE_METRIC_CHANGE,
    CAUSE_MODE_ACTIVATION,
    CAUSE_MODE_DEACTIVATION,
    CAUSE_OVERRIDE_CHANGE,
    CAUSE_POLICY_UPDATE,
    CAUSE_SAMSARA_IMPORT,
    CAUSE_VALUE_CHANGE,
    list_ranking_snapshots,
)
from src.ranking_store import (
    get_ranking_policy,
    list_driver_rank_overrides,
    list_driver_ranking_values,
    list_ranking_metrics,
)
from src.samsara_csv import RawCsvUpload
from src.samsara_import_service import (
    SamsaraImportAcknowledgement,
    commit_samsara_import,
)
from src.samsara_preview import build_samsara_import_preview_in_session
from src.scorecard_comparison import StaleActivationComparisonError
from src.ui import rankings_tab as rt_mod

_REAL_ST_SESSION_STATE: Any = st.session_state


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

    def __exit__(self, *_args: object) -> bool:
        return False


class _FakeColumnConfig:
    @staticmethod
    def SelectboxColumn(label: str, **kwargs: Any) -> dict[str, Any]:
        return {"type": "selectbox", "label": label, **kwargs}

    @staticmethod
    def NumberColumn(label: str, **kwargs: Any) -> dict[str, Any]:
        return {"type": "number", "label": label, **kwargs}


def _make_drivers() -> list[DriverProfile]:
    return [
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
            hard_min_wkly=2,
            available_weekdays=[1, 2, 3, 4, 5],
        ),
        DriverProfile(
            name="Bob",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=5,
            min_wkly=4,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            hard_min_wkly=2,
            available_weekdays=[1, 2, 3, 4, 5],
        ),
        DriverProfile(
            name="Cara",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=3,
            min_wkly=0,
            max_wkly=3,
            target_2wk=0,
            target_w1=0,
            target_w2=0,
            is_fill_in=True,
            hard_min_wkly=0,
            available_weekdays=[1, 2, 3],
        ),
    ]


@pytest.fixture(autouse=True)
def _isolated_session(monkeypatch: pytest.MonkeyPatch) -> _AttrDict:
    state = _AttrDict(drivers=_make_drivers(), db_read_error=False)
    monkeypatch.setattr(st, "session_state", state)
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "mgr@example.com")
    monkeypatch.setenv("MANAGER_PIN", "987654")
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")
    monkeypatch.setattr(rt_mod, "run_async", lambda coro: asyncio.run(coro))
    return state


def _install_fake_widgets(
    monkeypatch: pytest.MonkeyPatch,
    *,
    button_clicks: dict[str, bool] | None = None,
    inputs: dict[str, Any] | None = None,
    uploaded_csv: bytes | None = None,
    edited_overrides: dict[str, pd.DataFrame] | None = None,
) -> dict[str, Any]:
    clicks = button_clicks or {}
    values = inputs or {}
    editors = edited_overrides or {}
    recorded: dict[str, Any] = {
        "errors": [],
        "warnings": [],
        "successes": [],
        "infos": [],
        "buttons": [],
        "dataframes": [],
        "download_buttons": [],
        "data_editors": {},
        "rerun_count": 0,
    }

    monkeypatch.setattr(st, "column_config", _FakeColumnConfig)
    monkeypatch.setattr(st, "subheader", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "caption", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "markdown", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "divider", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "expander", lambda *_a, **_kw: _DummyCtx())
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
        st,
        "rerun",
        lambda: recorded.__setitem__("rerun_count", recorded["rerun_count"] + 1),
    )
    monkeypatch.setattr(
        st, "dataframe", lambda df, **_kw: recorded["dataframes"].append(df.copy())
    )

    def _fake_checkbox(label: str, value: bool = False, **kw: Any) -> bool:
        key = str(kw.get("key") or label)
        if key in values:
            return bool(values[key])
        if key in st.session_state:
            return bool(st.session_state[key])
        return bool(value)

    def _fake_radio(label: str, options: list[Any], index: int = 0, **kw: Any) -> Any:
        key = str(kw.get("key") or label)
        return values[key] if key in values else options[index]

    def _fake_selectbox(
        label: str, options: list[Any], index: int = 0, **kw: Any
    ) -> Any:
        key = str(kw.get("key") or label)
        return values[key] if key in values else options[index]

    def _fake_number_input(label: str, value: Any = 0, **kw: Any) -> Any:
        key = str(kw.get("key") or label)
        return values.get(key, value)

    def _fake_time_input(label: str, value: Any = None, **kw: Any) -> Any:
        key = str(kw.get("key") or label)
        return values.get(key, value)

    def _fake_text_input(label: str, value: str = "", **kw: Any) -> str:
        key = str(kw.get("key") or label)
        return str(values[key]) if key in values else value

    def _fake_button(label: str, **kw: Any) -> bool:
        key = str(kw.get("key") or label)
        disabled = bool(kw.get("disabled", False))
        recorded["buttons"].append({"label": label, "key": key, "disabled": disabled})
        return bool(clicks.get(key, False)) and not disabled

    def _fake_download_button(label: str, **kw: Any) -> bool:
        recorded["download_buttons"].append(
            {"label": label, "data": kw.get("data"), "file_name": kw.get("file_name")}
        )
        return False

    def _fake_data_editor(df: pd.DataFrame, **kw: Any) -> pd.DataFrame:
        key = str(kw.get("key") or "")
        recorded["data_editors"][key] = df.copy()
        return editors[key].copy() if key in editors else df.copy()

    class _FakeUpload:
        name = "stats.csv"

        @staticmethod
        def getvalue() -> bytes:
            assert uploaded_csv is not None
            return uploaded_csv

    monkeypatch.setattr(st, "checkbox", _fake_checkbox)
    monkeypatch.setattr(st, "radio", _fake_radio)
    monkeypatch.setattr(st, "selectbox", _fake_selectbox)
    monkeypatch.setattr(st, "number_input", _fake_number_input)
    monkeypatch.setattr(st, "time_input", _fake_time_input)
    monkeypatch.setattr(st, "text_input", _fake_text_input)
    monkeypatch.setattr(st, "button", _fake_button)
    monkeypatch.setattr(st, "download_button", _fake_download_button)
    monkeypatch.setattr(st, "data_editor", _fake_data_editor)
    monkeypatch.setattr(
        st,
        "file_uploader",
        lambda *_a, **_kw: _FakeUpload() if uploaded_csv is not None else None,
    )
    return recorded


def _make_session_factory(async_db_engine: Any) -> Any:
    return async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )


def _mgr_ctx() -> AuthContext:
    return AuthContext.manager("mgr@example.com", passcode_version=1)


# ---------------------------------------------------------------------------
# 1. Fail-Closed Manager Gate (Allowed + Denied for None / Unauth / Driver)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("label", "auth_ctx"),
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
def test_rankings_tab_actions_fail_closed_for_non_managers(
    async_db_engine: Any,
    label: str,
    auth_ctx: AuthContext | None,
) -> None:
    """Every loader/mutation helper rejects None, Unauthenticated, and Driver with AuthorizationError."""
    sf = _make_session_factory(async_db_engine)
    drivers = _make_drivers()
    metric = RankingMetricSpec(
        metric_key="safety_score", display_name="Safety", weight=10.0
    )

    with pytest.raises(AuthorizationError):
        rt_mod._load_rankings_tab_bundle(
            drivers, auth_context=auth_ctx, session_factory=sf
        )
    with pytest.raises(AuthorizationError):
        rt_mod._save_ranking_policy_action(
            RankingPolicyConfig(), auth_context=auth_ctx, session_factory=sf
        )
    with pytest.raises(AuthorizationError):
        rt_mod._acknowledge_legacy_review_action(
            RankingPolicyConfig(), auth_context=auth_ctx, session_factory=sf
        )
    with pytest.raises(AuthorizationError):
        rt_mod._save_ranking_metrics_action(
            [metric], auth_context=auth_ctx, session_factory=sf
        )
    with pytest.raises(AuthorizationError):
        rt_mod._delete_ranking_metric_action(
            "safety_score", auth_context=auth_ctx, session_factory=sf
        )
    with pytest.raises(AuthorizationError):
        rt_mod._save_driver_matrix_action(
            pd.DataFrame(),
            drivers,
            [metric],
            {},
            auth_context=auth_ctx,
            session_factory=sf,
            persist_drivers=False,
        )
    with pytest.raises(AuthorizationError):
        rt_mod._import_ranking_csv_action(
            "driver_name,safety_score\nAlice,90\n",
            custom_metrics=[metric],
            auth_context=auth_ctx,
            session_factory=sf,
        )
    with pytest.raises(AuthorizationError):
        rt_mod._save_rank_override_action(
            "Alice", 1, f"Denied {label}", auth_context=auth_ctx, session_factory=sf
        )
    with pytest.raises(AuthorizationError):
        rt_mod._clear_rank_override_action(
            "Alice", auth_context=auth_ctx, session_factory=sf
        )


@pytest.mark.parametrize(
    "auth_ctx",
    [
        None,
        AuthContext.unauthenticated(),
        AuthContext.driver(
            passcode_version=1,
            driver_name="Alice",
            driver_pin_verified=True,
            driver_pin_version=1,
        ),
    ],
)
def test_render_rankings_tab_blocks_non_managers_without_rendering_data(
    monkeypatch: pytest.MonkeyPatch,
    async_db_engine: Any,
    auth_ctx: AuthContext | None,
) -> None:
    recorded = _install_fake_widgets(monkeypatch)
    sf = _make_session_factory(async_db_engine)

    rt_mod._render_rankings_tab(auth_context=auth_ctx, session_factory=sf)

    assert len(recorded["errors"]) == 1
    assert "Manager authorization" in recorded["errors"][0]
    assert recorded["dataframes"] == []
    assert recorded["data_editors"] == {}
    assert recorded["download_buttons"] == []


# ---------------------------------------------------------------------------
# 2. DB Degraded Write Lockout
# ---------------------------------------------------------------------------


def test_rankings_tab_degraded_mode_disables_all_writes(
    monkeypatch: pytest.MonkeyPatch,
    async_db_engine: Any,
) -> None:
    st.session_state["db_read_error"] = True
    recorded = _install_fake_widgets(monkeypatch)
    sf = _make_session_factory(async_db_engine)

    rt_mod._render_rankings_tab(auth_context=_mgr_ctx(), session_factory=sf)

    assert any("degraded" in w.lower() for w in recorded["warnings"])
    assert recorded["buttons"]
    assert all(b["disabled"] is True for b in recorded["buttons"])

    # Direct action helpers also refuse writes while degraded.
    with pytest.raises(RuntimeError, match="degraded"):
        rt_mod._save_ranking_policy_action(
            RankingPolicyConfig(), auth_context=_mgr_ctx(), session_factory=sf
        )
    with pytest.raises(RuntimeError, match="degraded"):
        rt_mod._save_rank_override_action(
            "Alice",
            1,
            "Attempt while degraded",
            auth_context=_mgr_ctx(),
            session_factory=sf,
        )


# ---------------------------------------------------------------------------
# 3. Policy Bar, Legacy Banner & Custom Metric CRUD (Built-Ins Protected)
# ---------------------------------------------------------------------------


def test_rankings_tab_legacy_banner_and_policy_persistence(
    monkeypatch: pytest.MonkeyPatch,
    async_db_engine: Any,
) -> None:
    sf = _make_session_factory(async_db_engine)
    mgr = _mgr_ctx()

    # Initial render shows D-013c legacy reclassification banner
    rec_initial = _install_fake_widgets(
        monkeypatch, button_clicks={"ranking_btn_ack_legacy": True}
    )
    rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)
    assert any("Review Legacy Attendance Records" in w for w in rec_initial["warnings"])
    assert rec_initial["rerun_count"] == 1

    # Next render no longer shows banner after persistent acknowledgement
    rec_after_ack = _install_fake_widgets(
        monkeypatch,
        button_clicks={"ranking_btn_save_policy": True},
        inputs={
            "ranking_policy_enabled": True,
            "ranking_tier1_preset": "90%",
            "ranking_tier2_floor": 60.0,
            "ranking_min_grace_shifts": 3,
            "ranking_tardy_weight": 0.75,
            "ranking_lookback_days": 45,
        },
    )
    rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)
    assert not any(
        "Review Legacy Attendance Records" in w for w in rec_after_ack["warnings"]
    )
    assert any(
        "Saved Two-Tier reliability policy" in s for s in rec_after_ack["successes"]
    )

    policy, *_ = rt_mod._load_rankings_tab_bundle(
        _make_drivers(), auth_context=mgr, session_factory=sf
    )
    assert policy.legacy_review_acknowledged is True
    assert policy.tier1_reliability_threshold == 90.0
    assert policy.tier2_floor_reliability_pct == 60.0
    assert policy.min_scheduled_shifts_for_tier2 == 3
    assert policy.tardy_weight == 0.75
    assert policy.lookback_days == 45


def test_rankings_tab_metric_add_update_and_builtin_delete_protection(
    monkeypatch: pytest.MonkeyPatch,
    async_db_engine: Any,
) -> None:
    sf = _make_session_factory(async_db_engine)
    mgr = _mgr_ctx()

    # Add custom metric via UI button
    rec_add = _install_fake_widgets(
        monkeypatch,
        button_clicks={"ranking_btn_add_metric": True},
        inputs={
            "ranking_add_metric_key": "damage_events",
            "ranking_add_metric_name": "Damage Events",
            "ranking_add_metric_weight": 20.0,
            "ranking_add_metric_direction": DIRECTION_LOWER_IS_BETTER,
            "ranking_add_metric_norm": NORM_MODE_FLEET_MINMAX,
        },
    )
    rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)
    assert any("damage_events" in s for s in rec_add["successes"])

    metrics = asyncio.run(list_ranking_metrics(auth_context=mgr, session_factory=sf))
    assert any(m.metric_key == "damage_events" and not m.is_builtin for m in metrics)

    # Built-in metric deletion is strictly rejected
    with pytest.raises(ValueError, match="Built-in"):
        rt_mod._delete_ranking_metric_action(
            BUILTIN_METRIC_ATTENDANCE_RELIABILITY,
            auth_context=mgr,
            session_factory=sf,
        )

    # Delete custom metric works cleanly
    rec_del = _install_fake_widgets(
        monkeypatch,
        button_clicks={"ranking_btn_delete_metric": True},
        inputs={"ranking_delete_metric_select": "damage_events"},
    )
    rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)
    assert any("Deleted custom metric" in s for s in rec_del["successes"])
    metrics_after = asyncio.run(
        list_ranking_metrics(auth_context=mgr, session_factory=sf)
    )
    assert all(m.metric_key != "damage_events" for m in metrics_after)


# ---------------------------------------------------------------------------
# 4. Driver Custom-Stat Matrix, Hard Floor Clamping & Safe CSV I/O
# ---------------------------------------------------------------------------


def test_rankings_tab_matrix_hard_floor_clamping_and_custom_stat_persistence(
    monkeypatch: pytest.MonkeyPatch,
    async_db_engine: Any,
) -> None:
    sf = _make_session_factory(async_db_engine)
    mgr = _mgr_ctx()
    rt_mod._save_ranking_metrics_action(
        [
            RankingMetricSpec(
                metric_key="safety_score",
                display_name="Safety Score",
                weight=30.0,
                direction=DIRECTION_HIGHER_IS_BETTER,
                normalization_mode=NORM_MODE_FLEET_MINMAX,
            )
        ],
        auth_context=mgr,
        session_factory=sf,
    )

    edited_matrix = pd.DataFrame(
        [
            {
                "Driver Name": "Alice",
                "Shift": "Morning",
                "Avail Days": 5,
                "Min Wkly": 3,
                "Max Wkly": 5,
                "Hard Floor": 9,
                "safety_score": 92.5,
            },
            {
                "Driver Name": "Bob",
                "Shift": "Morning",
                "Avail Days": 5,
                "Min Wkly": 4,
                "Max Wkly": 5,
                "Hard Floor": -3,
                "safety_score": 81.0,
            },
            {
                "Driver Name": "Cara",
                "Shift": "Afternoon",
                "Avail Days": 3,
                "Min Wkly": 0,
                "Max Wkly": 3,
                "Hard Floor": 2,
                "safety_score": float("nan"),
            },
        ]
    )
    from sqlalchemy import select

    from src import state_persistence as sp_mod
    from src.database import DriverProfileORM

    monkeypatch.setattr(sp_mod, "run_async", lambda coro: asyncio.run(coro))

    rec = _install_fake_widgets(
        monkeypatch,
        button_clicks={"ranking_btn_save_matrix": True},
        edited_overrides={"ranking_driver_matrix_editor": edited_matrix},
    )
    rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)
    assert rec["errors"] == []

    async def _load_db_floors() -> dict[str, int]:
        async with sf() as db:
            rows = (await db.execute(select(DriverProfileORM))).scalars().all()
            return {r.name: int(r.hard_min_wkly) for r in rows}

    db_floors = asyncio.run(_load_db_floors())
    assert db_floors["Alice"] == 3  # clamped to min_wkly=3
    assert db_floors["Bob"] == 0  # clamped to >= 0
    assert db_floors["Cara"] == 0  # Fill-In min_wkly=0 -> 0

    saved_by_name = {d.name: d for d in st.session_state["drivers"]}
    assert saved_by_name["Alice"].hard_min_wkly == 3
    assert saved_by_name["Bob"].hard_min_wkly == 0
    assert saved_by_name["Cara"].hard_min_wkly == 0

    stored_vals = asyncio.run(
        list_driver_ranking_values(auth_context=mgr, session_factory=sf)
    )
    assert stored_vals[("Alice", "safety_score")] == 92.5
    assert stored_vals[("Bob", "safety_score")] == 81.0
    assert ("Cara", "safety_score") not in stored_vals


def test_rankings_tab_csv_export_import_and_validation_errors(
    monkeypatch: pytest.MonkeyPatch,
    async_db_engine: Any,
) -> None:
    sf = _make_session_factory(async_db_engine)
    mgr = _mgr_ctx()
    rt_mod._save_ranking_metrics_action(
        [
            RankingMetricSpec(
                metric_key="safety_score",
                display_name="Safety Score",
                weight=25.0,
            )
        ],
        auth_context=mgr,
        session_factory=sf,
    )

    # Valid BOM-prefixed CSV import persists values
    valid_csv = "\ufeffdriver_name,safety_score\nAlice,97.5\nBob,84.0\n".encode("utf-8")
    rec_ok = _install_fake_widgets(
        monkeypatch,
        button_clicks={"ranking_btn_import_csv": True},
        uploaded_csv=valid_csv,
    )
    rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)
    assert rec_ok["errors"] == []
    assert any("Imported 2 stat value(s)" in s for s in rec_ok["successes"])
    assert rec_ok["rerun_count"] == 1

    # Re-render after import to confirm exported CSV template contains persisted values
    rec_export = _install_fake_widgets(monkeypatch)
    rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)
    assert len(rec_export["download_buttons"]) == 1
    csv_bytes = rec_export["download_buttons"][0]["data"].decode("utf-8")
    assert "safety_score" in csv_bytes and "97.5" in csv_bytes

    # Invalid CSV (NaN / unknown metric) reports actionable error without crashing
    bad_csv = b"driver_name,safety_score\nAlice,NaN\n"
    rec_bad = _install_fake_widgets(
        monkeypatch,
        button_clicks={"ranking_btn_import_csv": True},
        uploaded_csv=bad_csv,
    )
    rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)
    assert any(
        "CSV import failed" in e and "Non-finite" in e for e in rec_bad["errors"]
    )


# ---------------------------------------------------------------------------
# 5. Live Leaderboards & Manual Rank Overrides (`D-013c`)
# ---------------------------------------------------------------------------


def test_rankings_tab_override_pins_rank_only_and_clears(
    monkeypatch: pytest.MonkeyPatch,
    async_db_engine: Any,
) -> None:
    sf = _make_session_factory(async_db_engine)
    mgr = _mgr_ctx()
    today = get_hub_today()

    # Seed DB schedule + unexcused call-outs so Bob drops to Tier 2
    async def _seed_attendance() -> None:
        async with sf() as db:
            db.add(
                VehicleSpecORM(
                    vehicle_id="101", status="Active", shifts_per_day=2, display_order=0
                )
            )
            db.add(
                CycleDateConfigORM(
                    id=1, week1_start=today - timedelta(days=6), cycle_length_days=14
                )
            )
            await db.flush()
            for i in range(6):
                dt_iso = (today - timedelta(days=i)).isoformat()
                db.add(
                    AssignmentRecordORM(
                        day_idx=i,
                        week_num=1,
                        day_label=f"Day {i}",
                        calendar_date=dt_iso,
                        vehicle="101",
                        shift="Morning",
                        driver="Bob",
                    )
                )
            for i in range(2):
                dt_iso = (today - timedelta(days=i)).isoformat()
                db.add(
                    CallOutRecordORM(
                        week_of=(today - timedelta(days=6)).isoformat(),
                        day_idx=i,
                        day_label=f"Day {i}",
                        calendar_date=dt_iso,
                        vehicle="101",
                        shift="Morning",
                        driver="Bob",
                        is_excused=False,
                        incident_category="unexcused_callout",
                    )
                )
            await db.commit()

    asyncio.run(_seed_attendance())

    # Empty override reason is rejected
    rec_empty = _install_fake_widgets(
        monkeypatch,
        button_clicks={"ranking_btn_save_override": True},
        inputs={
            "ranking_override_driver": "Bob",
            "ranking_override_rank": 1,
            "ranking_override_reason": "   ",
        },
    )
    rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)
    assert any("non-empty override reason" in e.lower() for e in rec_empty["errors"])

    # Valid override pins Bob to #1 WITHOUT altering Bob's Tier 2 bounds (D-013c)
    rec_pin = _install_fake_widgets(
        monkeypatch,
        button_clicks={"ranking_btn_save_override": True},
        inputs={
            "ranking_override_driver": "Bob",
            "ranking_override_rank": 1,
            "ranking_override_reason": "Lead trainer route continuity",
        },
    )
    rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)
    assert rec_pin["errors"] == []

    _, _, _, overrides, _, snaps = rt_mod._load_rankings_tab_bundle(
        _make_drivers(), auth_context=mgr, session_factory=sf
    )
    assert len(overrides) == 1
    bob_snap = snaps["Bob"]
    assert bob_snap.final_shift_rank == 1
    assert bob_snap.is_manually_overridden is True
    assert bob_snap.tier == 2
    assert bob_snap.eff_min_wkly < bob_snap.base_min_wkly

    # Leaderboard renders pinned badge and clear removes override
    rec_clear = _install_fake_widgets(
        monkeypatch,
        button_clicks={"ranking_btn_clear_override": True},
        inputs={"ranking_override_driver": "Bob"},
    )
    rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)
    morning_lb = rec_clear["dataframes"][0]
    assert morning_lb.iloc[0]["Driver"] == "Bob"
    assert "📌 #1: Lead trainer route continuity" in str(morning_lb.iloc[0]["Override"])
    assert (
        asyncio.run(list_driver_rank_overrides(auth_context=mgr, session_factory=sf))
        == []
    )


def test_rankings_tab_widget_keys_purged_on_manager_logout() -> None:
    """All `ranking_*` session keys populated by the tab are purged by `logout_manager()`."""
    st.session_state["ranking_policy_enabled"] = True
    st.session_state["ranking_tier1_preset"] = "95%"
    st.session_state["ranking_override_reason"] = "Confidential trainer note"
    st.session_state["ranking_csv_uploader"] = b"secret"
    st.session_state["authenticated_manager_email"] = "mgr@example.com"

    logout_manager(session_state=st.session_state)

    assert not any(str(k).startswith("ranking_") for k in st.session_state)


def test_leaderboard_df_matches_engine_order() -> None:
    drivers = _make_drivers()
    snaps = evaluate_driver_rankings(drivers)
    am_df = rt_mod._build_shift_leaderboard_df(snaps, "Morning")
    pm_df = rt_mod._build_shift_leaderboard_df(snaps, "Afternoon")
    assert list(am_df["Final Rank"]) == [1, 2]
    assert list(pm_df["Driver"]) == ["Cara"]
    assert "Performance Score" in am_df.columns
    assert "Composite Score" not in am_df.columns
    assert "Weighted Breakdown" in am_df.columns
    assert date.today() is not None


def test_rankings_tab_default_weights_and_contribution_breakdown(
    monkeypatch: pytest.MonkeyPatch,
    async_db_engine: Any,
) -> None:
    """Verifies default 50/30/20 metrics, Performance Score terminology, Role column, and weighted contribution breakdown with no redundant preview/apply widgets."""
    sf = _make_session_factory(async_db_engine)
    mgr = _mgr_ctx()

    rec = _install_fake_widgets(monkeypatch)
    rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)
    assert rec["errors"] == []

    # Metrics editor shows default 50/30/20 weights and Role column distinguishing Tier Gate vs Performance Metric
    metrics_editor_df = rec["data_editors"]["ranking_metrics_editor"]
    assert "Role" in metrics_editor_df.columns
    att_role = metrics_editor_df.loc[
        metrics_editor_df["Metric Key"] == BUILTIN_METRIC_ATTENDANCE_RELIABILITY, "Role"
    ].iloc[0]
    assert "Tier Gate" in str(att_role)
    weights_by_key = dict(
        zip(
            metrics_editor_df["Metric Key"],
            metrics_editor_df["Weight"],
            strict=True,
        )
    )
    assert weights_by_key["shifts_finished_early"] == 50.0
    assert weights_by_key["on_time_pct"] == 30.0
    assert weights_by_key["speed_percentage"] == 20.0
    assert weights_by_key["available_days_per_wk"] == 0.0
    assert weights_by_key[BUILTIN_METRIC_ATTENDANCE_RELIABILITY] == 0.0

    # Leaderboards use Performance Score + Weighted Breakdown; Breakdown table renders cleanly
    am_lb = rec["dataframes"][0]
    assert "Performance Score" in am_lb.columns
    assert "Composite Score" not in am_lb.columns
    assert "Weighted Breakdown" in am_lb.columns

    am_bd = rec["dataframes"][2]
    assert {"Metric", "Weighted Points", "Effective Weight %", "Status"}.issubset(
        am_bd.columns
    )
    assert any("Tier Priority Gate" in str(s) for s in am_bd["Status"])

    # No redundant proposed-preview apply button rendered
    assert all(b["key"] != "ranking_btn_apply_proposed_preset" for b in rec["buttons"])


def test_rankings_tab_bundle_uses_single_session_and_rerun_memo_deduplicates_previews(
    async_db_engine: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verifies `_load_rankings_tab_bundle` opens 1 DB session, `_save_ranking_metrics_action` rolls back atomically, and per-rerun memo avoids repeated preview DB hits without staling solves."""
    from contextlib import asynccontextmanager

    from src.ui import availability_rules_tab as rules_mod
    from src.ui import control_panel_tab as cp_mod
    from src.ui import draft_sandbox_tab as draft_mod

    sf = _make_session_factory(async_db_engine)
    mgr = _mgr_ctx()
    drivers = _make_drivers()
    sessions_opened = 0

    @asynccontextmanager
    async def _counting_sf():
        nonlocal sessions_opened
        sessions_opened += 1
        async with sf() as s:
            yield s

    monkeypatch.setattr(rt_mod, "run_async", lambda coro: asyncio.run(coro))
    st.session_state["db_read_error"] = False

    # 1. Single-session bundle load (1 instead of 5)
    sessions_opened = 0
    _pol, _met, _vals, _ovs, _att, snaps = rt_mod._load_rankings_tab_bundle(
        drivers, auth_context=mgr, session_factory=_counting_sf
    )
    assert sessions_opened == 1
    assert set(snaps.keys()) == {"Alice", "Bob", "Cara"}

    # 2. Atomic multi-metric save rollback when 2nd metric is invalid
    with pytest.raises(ValueError, match="display_name|metric_key"):
        rt_mod._save_ranking_metrics_action(
            [
                RankingMetricSpec("valid_atomic_m", "Valid Atomic", weight=10.0),
                RankingMetricSpec("bad_atomic_m", "y" * 200, weight=5.0),
            ],
            auth_context=mgr,
            session_factory=_counting_sf,
        )
    _pol2, metrics_after, *_ = rt_mod._load_rankings_tab_bundle(
        drivers, auth_context=mgr, session_factory=_counting_sf
    )
    assert all(m.metric_key != "valid_atomic_m" for m in metrics_after)

    # 3. Per-rerun memo shares preview load across all 3 tabs (1 load instead of 3),
    #    while `use_rerun_cache=False` (used by actual solves) always reloads fresh!
    load_calls = 0

    async def _counting_load(drvs: Any, **_kw: Any) -> dict[str, Any]:
        nonlocal load_calls
        load_calls += 1
        return evaluate_driver_rankings(drvs)

    for mod in (cp_mod, rules_mod, draft_mod):
        monkeypatch.setattr(
            mod, "_load_live_ranking_snapshots_for_solve_async", _counting_load
        )
        monkeypatch.setattr(mod, "run_async", lambda coro: asyncio.run(coro))

    st.session_state["_ranking_rerun_memo"] = {}
    try:
        cp_mod._load_ranking_snapshots_safe(
            drivers, auth_context=mgr, db_degraded=False
        )
        rules_mod._load_ranking_snapshots_safe(
            drivers, auth_context=mgr, db_degraded=False
        )
        draft_mod._load_ranking_snapshots_safe(
            drivers, auth_context=mgr, db_degraded=False
        )
        assert load_calls == 1

        # Solve path bypasses memo and always reads fresh
        cp_mod._load_ranking_snapshots_safe(
            drivers, auth_context=mgr, db_degraded=False, use_rerun_cache=False
        )
        assert load_calls == 2
    finally:
        st.session_state.pop("_ranking_rerun_memo", None)


def test_rankings_matrix_save_atomic_rollback_on_roster_and_metric_failures(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rejecting either the roster floor write or the metric value write rolls back the entire combined save."""
    import sqlite3
    from contextlib import asynccontextmanager, closing

    from sqlalchemy.ext.asyncio import create_async_engine

    from src import database as db_mod
    from src import email_service as email_mod
    from src import history_store as hs_mod
    from src import ranking_store as rs_mod
    from src import schedule_manager as sm_mod
    from src import state_persistence as sp_mod
    from src import swap_routes as sr_mod
    from src.database import Base
    from src.models import (
        CycleDateConfig,
        SolverConfig,
        SystemConstraintParams,
        VehicleSpec,
    )
    from src.ranking_store import bulk_upsert_driver_ranking_values

    db_file = tmp_path / "atomic_matrix.db"
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    engine = create_async_engine(db_url, future=True)
    sf = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    async def _noop_init() -> None:
        return None

    @asynccontextmanager
    async def _db_ctx() -> Any:
        async with sf() as session:
            try:
                yield session
            except Exception:
                await session.rollback()
                raise

    def _query_db(sql_text: str) -> list[tuple[Any, ...]]:
        with closing(sqlite3.connect(db_file, timeout=8)) as conn, conn:
            return conn.execute(sql_text).fetchall()

    def _snapshot_independent_db() -> tuple[
        list[tuple[Any, ...]], list[tuple[Any, ...]]
    ]:
        floors = _query_db(
            "SELECT name, hard_min_wkly FROM driver_profiles ORDER BY name"
        )
        vals = _query_db(
            "SELECT driver_name, metric_key, numeric_value "
            "FROM driver_ranking_values ORDER BY driver_name, metric_key"
        )
        return floors, vals

    mgr = _mgr_ctx()
    drivers = _make_drivers()
    fleet = [VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2)]

    async def _seed() -> None:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with sf() as sess:
            await hs_mod.save_persistent_app_state(
                fleet=fleet,
                drivers=drivers,
                system_params=SystemConstraintParams(),
                cycle_dates=CycleDateConfig(week1_start=date(2026, 10, 25)),
                config=SolverConfig(),
                schedule_result=None,
                session=sess,
                auth_context=mgr,
            )
            await sess.commit()

    asyncio.run(_seed())
    for mod in (db_mod, email_mod, hs_mod, sp_mod, rs_mod, sm_mod, sr_mod):
        if hasattr(mod, "init_db"):
            monkeypatch.setattr(mod, "init_db", _noop_init)
        if hasattr(mod, "get_db_session"):
            monkeypatch.setattr(mod, "get_db_session", _db_ctx)
    monkeypatch.setattr(rt_mod, "run_async", lambda coro: asyncio.run(coro))
    monkeypatch.setattr(sp_mod, "run_async", lambda coro: asyncio.run(coro))
    monkeypatch.setattr(sm_mod, "run_async", lambda coro: asyncio.run(coro))

    st.session_state["fleet"] = fleet
    st.session_state["drivers"] = list(drivers)
    st.session_state["system_params"] = SystemConstraintParams()
    st.session_state["cycle_dates"] = CycleDateConfig(week1_start=date(2026, 10, 25))
    st.session_state["config"] = SolverConfig()
    st.session_state["schedule_result"] = None
    st.session_state["db_read_error"] = False
    st.session_state["passcode_authenticated"] = True
    st.session_state["is_manager_mode"] = True
    st.session_state["manager_email"] = "mgr@example.com"

    try:
        rt_mod._save_ranking_metrics_action(
            [
                RankingMetricSpec(
                    metric_key="audit_score",
                    display_name="Audit Score",
                    weight=20.0,
                    direction=DIRECTION_HIGHER_IS_BETTER,
                    normalization_mode=NORM_MODE_FLEET_MINMAX,
                )
            ],
            auth_context=mgr,
        )
        asyncio.run(
            bulk_upsert_driver_ranking_values(
                {("Bob", "audit_score"): 50.0},
                auth_context=mgr,
            )
        )

        baseline_floors, baseline_vals = _snapshot_independent_db()
        assert baseline_floors == [("Alice", 2), ("Bob", 2), ("Cara", 0)]
        assert baseline_vals == [("Bob", "audit_score", 50.0)]

        edited_df = pd.DataFrame(
            [
                {
                    "Driver Name": "Alice",
                    "Shift": "Morning",
                    "Avail Days": 5,
                    "Min Wkly": 3,
                    "Max Wkly": 5,
                    "Hard Floor": 3,
                    "audit_score": 77.0,
                },
                {
                    "Driver Name": "Bob",
                    "Shift": "Morning",
                    "Avail Days": 5,
                    "Min Wkly": 4,
                    "Max Wkly": 5,
                    "Hard Floor": 2,
                    "audit_score": float("nan"),  # deletes Bob's existing 50.0
                },
                {
                    "Driver Name": "Cara",
                    "Shift": "Afternoon",
                    "Avail Days": 3,
                    "Min Wkly": 0,
                    "Max Wkly": 3,
                    "Hard Floor": 0,
                    "audit_score": float("nan"),
                },
            ]
        )

        # 1. Reject roster write -> custom stat upsert AND deletion must both roll back
        for op in ("INSERT", "UPDATE"):
            _query_db(
                f"CREATE TRIGGER reject_roster_{op} BEFORE {op} ON driver_profiles "
                "WHEN NEW.name='Alice' AND NEW.hard_min_wkly=3 "
                "BEGIN SELECT RAISE(ABORT, 'simulated roster failure'); END"
            )
        rec_roster_fail = _install_fake_widgets(
            monkeypatch,
            button_clicks={"ranking_btn_save_matrix": True},
            edited_overrides={"ranking_driver_matrix_editor": edited_df},
        )
        rt_mod._render_rankings_tab(auth_context=mgr)
        assert any("unable to save" in e.lower() for e in rec_roster_fail["errors"])
        assert _snapshot_independent_db() == (baseline_floors, baseline_vals)
        assert (
            next(
                d.hard_min_wkly
                for d in st.session_state["drivers"]
                if d.name == "Alice"
            )
            == 2
        )

        for op in ("INSERT", "UPDATE"):
            _query_db(f"DROP TRIGGER reject_roster_{op}")

        # 2. Reject metric value write -> Hard Floor roster write AND deletion must roll back
        for op in ("INSERT", "UPDATE"):
            _query_db(
                f"CREATE TRIGGER reject_metric_{op} BEFORE {op} ON driver_ranking_values "
                "WHEN NEW.driver_name='Alice' AND NEW.metric_key='audit_score' "
                "BEGIN SELECT RAISE(ABORT, 'simulated metric failure'); END"
            )
        rec_metric_fail = _install_fake_widgets(
            monkeypatch,
            button_clicks={"ranking_btn_save_matrix": True},
            edited_overrides={"ranking_driver_matrix_editor": edited_df},
        )
        rt_mod._render_rankings_tab(auth_context=mgr)
        assert any("unable to save" in e.lower() for e in rec_metric_fail["errors"])
        assert _snapshot_independent_db() == (baseline_floors, baseline_vals)
        assert (
            next(
                d.hard_min_wkly
                for d in st.session_state["drivers"]
                if d.name == "Alice"
            )
            == 2
        )

        for op in ("INSERT", "UPDATE"):
            _query_db(f"DROP TRIGGER reject_metric_{op}")

        # 3. Successful combined control commits floor + upsert + delete together
        control_df = edited_df.copy()
        control_df.loc[control_df["Driver Name"] == "Alice", "audit_score"] = 85.0
        rec_ok = _install_fake_widgets(
            monkeypatch,
            button_clicks={"ranking_btn_save_matrix": True},
            edited_overrides={"ranking_driver_matrix_editor": control_df},
        )
        rt_mod._render_rankings_tab(auth_context=mgr)
        assert rec_ok["errors"] == []
        assert any("saved" in s.lower() for s in rec_ok["successes"])
        after_floors, after_vals = _snapshot_independent_db()
        assert after_floors == [("Alice", 3), ("Bob", 2), ("Cara", 0)]
        assert after_vals == [("Alice", "audit_score", 85.0)]
        assert (
            next(
                d.hard_min_wkly
                for d in st.session_state["drivers"]
                if d.name == "Alice"
            )
            == 3
        )
    finally:
        asyncio.run(engine.dispose())


def test_rankings_tab_metrics_save_guards_and_alias_matrix_round_trip(
    monkeypatch: pytest.MonkeyPatch,
    async_db_engine: Any,
) -> None:
    """Verifies attendance weight save normalization, null cell guards on metrics save, and alias matrix round-trip."""
    sf = _make_session_factory(async_db_engine)
    mgr = _mgr_ctx()

    rec_init = _install_fake_widgets(monkeypatch)
    rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)
    assert rec_init["errors"] == []

    # 1. Attempting to enable/weight attendance_reliability_pct via editor normalizes to Inactive/0
    #    and persists a one-shot flash notice across st.rerun() (cleared on display and on logout)
    editor_df = rec_init["data_editors"]["ranking_metrics_editor"].copy()
    att_mask = editor_df["Metric Key"] == BUILTIN_METRIC_ATTENDANCE_RELIABILITY
    editor_df.loc[att_mask, "Active"] = True
    editor_df.loc[att_mask, "Weight"] = 50.0
    rec_att = _install_fake_widgets(
        monkeypatch,
        button_clicks={"ranking_btn_save_metrics": True},
        edited_overrides={"ranking_metrics_editor": editor_df},
    )
    rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)
    assert rec_att["errors"] == []
    assert rec_att["rerun_count"] == 1
    assert "Stage 1 Tier Priority" in str(
        st.session_state.get("ranking_metrics_flash_info", "")
    )
    # Next rerun displays the flash notice once above the editor and consumes it
    rec_att_rerun = _install_fake_widgets(monkeypatch)
    rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)
    assert rec_att_rerun["errors"] == []
    assert any("Stage 1 Tier Priority" in msg for msg in rec_att_rerun["infos"])
    assert "ranking_metrics_flash_info" not in st.session_state
    # Subsequent render does not repeat the consumed notice
    rec_att_third = _install_fake_widgets(monkeypatch)
    rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)
    assert not any("Stage 1 Tier Priority" in msg for msg in rec_att_third["infos"])
    # Logout purges any pending flash notice (`ranking_` prefix)
    st.session_state["ranking_metrics_flash_info"] = "pending notice"
    logout_manager(session_state=st.session_state)
    assert "ranking_metrics_flash_info" not in st.session_state
    saved_att = next(
        m
        for m in asyncio.run(
            list_ranking_metrics(
                auth_context=mgr, seed_defaults=False, session_factory=sf
            )
        )
        if m.metric_key == BUILTIN_METRIC_ATTENDANCE_RELIABILITY
    )
    assert saved_att.is_active is False
    assert saved_att.weight == 0.0

    # 2. Null/non-finite Display Name, Weight, or Order in metrics editor surfaces clean error
    #    (never saves "None" or crashes with TypeError/OverflowError)
    bad_editor = editor_df.copy()
    bad_editor["Weight"] = bad_editor["Weight"].astype(object)
    bad_editor.loc[bad_editor["Metric Key"] == "on_time_pct", "Weight"] = None
    rec_bad_w = _install_fake_widgets(
        monkeypatch,
        button_clicks={"ranking_btn_save_metrics": True},
        edited_overrides={"ranking_metrics_editor": bad_editor},
    )
    rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)
    assert any("Weight" in e for e in rec_bad_w["errors"])

    for bad_att_weight in (float("inf"), -5.0):
        bad_att_weight_editor = editor_df.copy()
        bad_att_weight_editor.loc[att_mask, "Weight"] = bad_att_weight
        rec_bad_att_w = _install_fake_widgets(
            monkeypatch,
            button_clicks={"ranking_btn_save_metrics": True},
            edited_overrides={"ranking_metrics_editor": bad_att_weight_editor},
        )
        rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)
        assert any("non-negative finite" in e.lower() for e in rec_bad_att_w["errors"])

    for bad_order in (float("inf"), float("-inf"), 1.5, 10**400):
        bad_order_editor = editor_df.copy()
        bad_order_editor["Order"] = bad_order_editor["Order"].astype(object)
        bad_order_editor.loc[
            bad_order_editor["Metric Key"] == "on_time_pct", "Order"
        ] = bad_order
        rec_bad_order = _install_fake_widgets(
            monkeypatch,
            button_clicks={"ranking_btn_save_metrics": True},
            edited_overrides={"ranking_metrics_editor": bad_order_editor},
        )
        rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)
        assert any(
            "could not save metric definitions" in e.lower()
            for e in rec_bad_order["errors"]
        )

    bad_name_editor = editor_df.copy()
    bad_name_editor.loc[
        bad_name_editor["Metric Key"] == "on_time_pct", "Display Name"
    ] = None
    rec_bad_name = _install_fake_widgets(
        monkeypatch,
        button_clicks={"ranking_btn_save_metrics": True},
        edited_overrides={"ranking_metrics_editor": bad_name_editor},
    )
    rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)
    assert any("display_name" in e for e in rec_bad_name["errors"])

    # 3. Alias driver name resolves stored custom values and Hard Floor edits in driver matrix
    alias_drv = DriverProfile(
        name="Avry",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=5,
        min_wkly=3,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
        hard_min_wkly=2,
        available_weekdays=[1, 2, 3, 4, 5],
    )
    custom_spec = RankingMetricSpec(
        metric_key="shifts_finished_early",
        display_name="Shifts Finished Early %",
        weight=50.0,
        is_builtin=False,
    )
    alias_df = rt_mod._build_driver_matrix_df(
        [alias_drv], [custom_spec], {("Avery", "shifts_finished_early"): 14.0}
    )
    assert alias_df.iloc[0]["shifts_finished_early"] == 14.0
    alias_df.loc[0, "Hard Floor"] = 3
    updated_drvs, _ = rt_mod._save_driver_matrix_action(
        alias_df,
        [alias_drv],
        [custom_spec],
        {("Avery", "shifts_finished_early"): 14.0},
        auth_context=mgr,
        session_factory=sf,
        persist_drivers=False,
    )
    assert updated_drvs[0].hard_min_wkly == 3


def test_rankings_tab_policy_save_and_acknowledge_preserve_all_12_d014_fields_and_legacy_weights(
    monkeypatch: pytest.MonkeyPatch,
    async_db_engine: Any,
) -> None:
    """Verifies UI policy save, legacy acknowledgement, and helper actions preserve all 12 D-014 fields & legacy weights."""
    sf = _make_session_factory(async_db_engine)
    mgr = _mgr_ctx()

    async def _seed_customized_db() -> None:
        async with sf() as db:
            db.add(
                RankingPolicyConfigORM(
                    id=1,
                    enabled=True,
                    tier1_reliability_threshold=95.0,
                    tier2_floor_reliability_pct=70.0,
                    tardy_weight=0.5,
                    lookback_days=60,
                    min_scheduled_shifts_for_tier2=5,
                    legacy_review_acknowledged=False,
                    use_scorecard_ranking_inputs=True,
                    driving_target_minutes=415,
                    min_performance_shifts=8,
                    morning_shift_start_time=time(5, 45),
                    afternoon_shift_start_time=time(15, 15),
                    shift_midpoint_cutoff_time=time(12, 15),
                    short_shift_display_minutes=345,
                    scorecard_drive_weight=Decimal("41.2500"),
                    scorecard_on_time_weight=Decimal("28.7500"),
                    scorecard_speed_weight=Decimal("15.0000"),
                    scorecard_target_weight=Decimal("10.0000"),
                    scorecard_incomplete_weight=Decimal("5.0000"),
                    updated_by="seed.manager@example.com",
                )
            )
            db.add(
                RankingMetricDefinitionORM(
                    metric_key="legacy_ui_metric",
                    display_name="Legacy UI Metric",
                    is_builtin=False,
                    is_active=True,
                    weight=72.5,
                    direction=DIRECTION_HIGHER_IS_BETTER,
                    normalization_mode=NORM_MODE_FLEET_MINMAX,
                    display_order=1,
                )
            )
            await db.commit()

    asyncio.run(_seed_customized_db())

    def _assert_all_12_d014_preserved(
        pol: RankingPolicyConfig, *, expected_use_scorecard: bool = True
    ) -> None:
        assert pol.use_scorecard_ranking_inputs is expected_use_scorecard
        assert pol.driving_target_minutes == 415
        assert pol.min_performance_shifts == 8
        assert pol.morning_shift_start_time == time(5, 45)
        assert pol.afternoon_shift_start_time == time(15, 15)
        assert pol.shift_midpoint_cutoff_time == time(12, 15)
        assert pol.short_shift_display_minutes == 345
        assert pol.scorecard_drive_weight == Decimal("41.2500")
        assert pol.scorecard_on_time_weight == Decimal("28.7500")
        assert pol.scorecard_speed_weight == Decimal("15.0000")
        assert pol.scorecard_target_weight == Decimal("10.0000")
        assert pol.scorecard_incomplete_weight == Decimal("5.0000")

    # 1. Acknowledge Legacy Review via UI button preserves all 12 D-014 fields & legacy weights
    rec_ack = _install_fake_widgets(
        monkeypatch, button_clicks={"ranking_btn_ack_legacy": True}
    )
    rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)
    assert rec_ack["errors"] == []

    after_ack = asyncio.run(
        get_ranking_policy(auth_context=mgr, seed_if_missing=False, session_factory=sf)
    )
    assert after_ack.legacy_review_acknowledged is True
    _assert_all_12_d014_preserved(after_ack)

    # 2. Save unrelated legacy policy fields via UI button preserves all 12 D-014 fields & legacy weights
    rec_save = _install_fake_widgets(
        monkeypatch,
        button_clicks={"ranking_btn_save_policy": True},
        inputs={
            "ranking_policy_enabled": True,
            "ranking_tier1_preset": "90%",
            "ranking_tier2_floor": 65.0,
            "ranking_min_grace_shifts": 4,
            "ranking_tardy_weight": 0.75,
            "ranking_lookback_days": 45,
        },
    )
    rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)
    assert rec_save["errors"] == []
    # Confirm no direct scorecard activation widget is exposed in the UI
    assert not any(
        "scorecard" in str(b.get("key", "")).lower() for b in rec_save["buttons"]
    )

    after_ui_save = asyncio.run(
        get_ranking_policy(auth_context=mgr, seed_if_missing=False, session_factory=sf)
    )
    assert after_ui_save.tier1_reliability_threshold == 90.0
    assert after_ui_save.tier2_floor_reliability_pct == 65.0
    assert after_ui_save.min_scheduled_shifts_for_tier2 == 4
    assert after_ui_save.tardy_weight == 0.75
    assert after_ui_save.lookback_days == 45
    assert after_ui_save.legacy_review_acknowledged is True
    _assert_all_12_d014_preserved(after_ui_save)

    # 3. Direct `_save_ranking_policy_action` preserves all 12 D-014 fields and keeps legacy metrics intact
    rt_mod._save_ranking_policy_action(
        replace(after_ui_save, lookback_days=30),
        auth_context=mgr,
        session_factory=sf,
    )
    after_action_save = asyncio.run(
        get_ranking_policy(auth_context=mgr, seed_if_missing=False, session_factory=sf)
    )
    assert after_action_save.lookback_days == 30
    _assert_all_12_d014_preserved(after_action_save)

    metrics = asyncio.run(
        list_ranking_metrics(auth_context=mgr, seed_defaults=False, session_factory=sf)
    )
    assert [(m.metric_key, m.weight) for m in metrics] == [("legacy_ui_metric", 72.5)]

    # 4. Deactivate to False, then verify direct False -> True activation through UI action is fenced
    rt_mod._save_ranking_policy_action(
        replace(after_action_save, use_scorecard_ranking_inputs=False),
        auth_context=mgr,
        session_factory=sf,
    )
    with pytest.raises(ValueError, match="use_scorecard_ranking_inputs"):
        rt_mod._save_ranking_policy_action(
            replace(after_action_save, use_scorecard_ranking_inputs=True),
            auth_context=mgr,
            session_factory=sf,
        )
    final_pol = asyncio.run(
        get_ranking_policy(auth_context=mgr, seed_if_missing=False, session_factory=sf)
    )
    _assert_all_12_d014_preserved(final_pol, expected_use_scorecard=False)


def test_rankings_tab_preview_render_performs_zero_db_writes_on_empty_db(
    monkeypatch: pytest.MonkeyPatch,
    async_db_engine: Any,
) -> None:
    """Verifies rendering the Rankings tab preview on an empty DB executes zero write SQL and leaves tables empty."""
    sf = _make_session_factory(async_db_engine)
    mgr = _mgr_ctx()
    write_statements: list[str] = []

    def _record_writes(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        head = statement.lstrip().split(None, 1)[0].upper() if statement.strip() else ""
        if head in {"INSERT", "UPDATE", "DELETE", "REPLACE"}:
            write_statements.append(statement)

    event.listen(async_db_engine.sync_engine, "before_cursor_execute", _record_writes)
    try:
        rec = _install_fake_widgets(monkeypatch)
        rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)
        assert rec["errors"] == []
    finally:
        event.remove(
            async_db_engine.sync_engine, "before_cursor_execute", _record_writes
        )

    assert write_statements == []

    async def _verify_empty() -> tuple[Any, list[Any]]:
        async with sf() as check_db:
            pol_row = await check_db.get(RankingPolicyConfigORM, 1)
            metric_rows = (
                (await check_db.execute(select(RankingMetricDefinitionORM)))
                .scalars()
                .all()
            )
            return pol_row, list(metric_rows)

    pol_row, metric_rows = asyncio.run(_verify_empty())
    assert pol_row is None
    assert metric_rows == []


def test_rankings_tab_add_custom_metric_on_empty_db_preserves_default_metrics(
    monkeypatch: pytest.MonkeyPatch,
    async_db_engine: Any,
) -> None:
    """Adding a custom metric on an empty DB seeds the 50/30/20 defaults atomically instead of dropping them."""
    sf = _make_session_factory(async_db_engine)
    mgr = _mgr_ctx()

    rec = _install_fake_widgets(
        monkeypatch,
        button_clicks={"ranking_btn_add_metric": True},
        inputs={
            "ranking_add_metric_key": "customer_csat",
            "ranking_add_metric_name": "Customer CSAT",
            "ranking_add_metric_weight": 10.0,
            "ranking_add_metric_direction": DIRECTION_HIGHER_IS_BETTER,
            "ranking_add_metric_norm": NORM_MODE_FLEET_MINMAX,
        },
    )
    rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)
    assert rec["errors"] == []

    persisted = asyncio.run(
        list_ranking_metrics(auth_context=mgr, seed_defaults=False, session_factory=sf)
    )
    by_key = {m.metric_key: m for m in persisted}
    assert {
        "shifts_finished_early",
        "on_time_pct",
        "speed_percentage",
        "available_days_per_wk",
        BUILTIN_METRIC_ATTENDANCE_RELIABILITY,
        "customer_csat",
    }.issubset(by_key.keys())
    assert by_key["shifts_finished_early"].weight == 50.0
    assert by_key["on_time_pct"].weight == 30.0
    assert by_key["speed_percentage"].weight == 20.0
    assert by_key["available_days_per_wk"].is_active is False
    assert by_key["customer_csat"].weight == 10.0


def test_rankings_tab_untouched_legacy_50_25_25_db_upgrades_on_write_without_preview_write(
    monkeypatch: pytest.MonkeyPatch,
    async_db_engine: Any,
) -> None:
    """Previewing an untouched legacy 50/25/25 DB writes zero SQL; explicit writes upgrade cleanly to 50/30/20."""
    sf = _make_session_factory(async_db_engine)
    mgr = _mgr_ctx()

    async def _seed_untouched_legacy() -> None:
        async with sf() as db:
            db.add_all(
                [
                    RankingMetricDefinitionORM(
                        metric_key=BUILTIN_METRIC_ATTENDANCE_RELIABILITY,
                        display_name="Attendance Reliability %",
                        is_builtin=True,
                        is_active=True,
                        weight=50.0,
                        direction=DIRECTION_HIGHER_IS_BETTER,
                        normalization_mode="percent_0_100",
                        display_order=1,
                    ),
                    RankingMetricDefinitionORM(
                        metric_key="on_time_pct",
                        display_name="On-Time Arrival %",
                        is_builtin=True,
                        is_active=True,
                        weight=25.0,
                        direction=DIRECTION_HIGHER_IS_BETTER,
                        normalization_mode="percent_0_100",
                        display_order=2,
                    ),
                    RankingMetricDefinitionORM(
                        metric_key="available_days_per_wk",
                        display_name="Available Days / Wk",
                        is_builtin=True,
                        is_active=True,
                        weight=25.0,
                        direction=DIRECTION_HIGHER_IS_BETTER,
                        normalization_mode=NORM_MODE_FLEET_MINMAX,
                        display_order=3,
                    ),
                ]
            )
            await db.commit()

    asyncio.run(_seed_untouched_legacy())

    # 1. Preview render performs zero write SQL and leaves the 3 legacy rows untouched
    write_statements: list[str] = []

    def _record_writes(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        head = statement.lstrip().split(None, 1)[0].upper() if statement.strip() else ""
        if head in {"INSERT", "UPDATE", "DELETE", "REPLACE"}:
            write_statements.append(statement)

    event.listen(async_db_engine.sync_engine, "before_cursor_execute", _record_writes)
    try:
        rec_preview = _install_fake_widgets(monkeypatch)
        rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)
        assert rec_preview["errors"] == []
    finally:
        event.remove(
            async_db_engine.sync_engine, "before_cursor_execute", _record_writes
        )
    assert write_statements == []

    # 2. Explicit CSV import for `shifts_finished_early` upgrades legacy 50/25/25 to 50/30/20 and persists values
    _, rendered_metrics, *_ = rt_mod._load_rankings_tab_bundle(
        _make_drivers(), auth_context=mgr, session_factory=sf
    )
    csv_payload = "driver_name,shifts_finished_early\nAlice,8.5\nBob,12.0\n"
    parsed = rt_mod._import_ranking_csv_action(
        csv_payload,
        custom_metrics=rendered_metrics,
        auth_context=mgr,
        session_factory=sf,
    )
    assert parsed.row_count == 2

    persisted_metrics = asyncio.run(
        list_ranking_metrics(auth_context=mgr, seed_defaults=False, session_factory=sf)
    )
    by_key = {m.metric_key: m for m in persisted_metrics}
    assert by_key["shifts_finished_early"].weight == 50.0
    assert by_key["on_time_pct"].weight == 30.0
    assert by_key["speed_percentage"].weight == 20.0
    assert by_key["available_days_per_wk"].weight == 0.0
    assert by_key["available_days_per_wk"].is_active is False

    persisted_vals = asyncio.run(
        list_driver_ranking_values(auth_context=mgr, session_factory=sf)
    )
    assert persisted_vals[("Alice", "shifts_finished_early")] == 8.5
    assert persisted_vals[("Bob", "shifts_finished_early")] == 12.0


def test_rankings_tab_ui_actions_emit_single_snapshot_per_effective_action_and_zero_on_preview(
    monkeypatch: pytest.MonkeyPatch,
    async_db_engine: Any,
) -> None:
    """UI metric/value/CSV/override actions emit 1 immutable snapshot per effective action and 0 on previews or no-ops."""
    sf = _make_session_factory(async_db_engine)
    mgr = _mgr_ctx()
    drivers = _make_drivers()

    async def _seed_drivers() -> None:
        async with sf() as db:
            for idx, drv in enumerate(drivers):
                db.add(DriverProfileORM.from_domain(drv, roster_order=idx))
            await db.commit()

    asyncio.run(_seed_drivers())

    # 1. Preview render emits 0 snapshots
    rec_preview = _install_fake_widgets(monkeypatch)
    rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)
    assert rec_preview["errors"] == []
    assert (
        asyncio.run(list_ranking_snapshots(auth_context=mgr, session_factory=sf)) == []
    )

    # 2. Add custom metric via UI action (seeds defaults + inserts metric in one tx) -> 1 snapshot
    safety_metric = RankingMetricSpec(
        metric_key="safety_ui",
        display_name="Safety UI",
        weight=15.0,
        direction=DIRECTION_HIGHER_IS_BETTER,
        normalization_mode="percent_0_100",
        display_order=6,
    )
    rt_mod._save_ranking_metrics_action(
        [safety_metric], auth_context=mgr, session_factory=sf
    )
    snaps = asyncio.run(list_ranking_snapshots(auth_context=mgr, session_factory=sf))
    assert len(snaps) == 1
    assert snaps[0].cause == CAUSE_METRIC_CHANGE
    assert {e.driver_name for e in snaps[0].driver_entries} == {"Alice", "Bob", "Cara"}

    # Repeat identical save -> 0 new snapshots
    rt_mod._save_ranking_metrics_action(
        [safety_metric], auth_context=mgr, session_factory=sf
    )
    assert (
        len(asyncio.run(list_ranking_snapshots(auth_context=mgr, session_factory=sf)))
        == 1
    )

    # 3. Edit metric weight -> 1 new snapshot (total 2)
    edited_metric = replace(safety_metric, weight=25.0)
    rt_mod._save_ranking_metrics_action(
        [edited_metric], auth_context=mgr, session_factory=sf
    )
    snaps = asyncio.run(list_ranking_snapshots(auth_context=mgr, session_factory=sf))
    assert len(snaps) == 2
    assert snaps[0].cause == CAUSE_METRIC_CHANGE

    # 4. Save driver matrix values -> 1 new snapshot (total 3)
    matrix_df = rt_mod._build_driver_matrix_df(drivers, [edited_metric], {})
    matrix_df.loc[matrix_df["Driver Name"] == "Alice", "safety_ui"] = 92.0
    matrix_df.loc[matrix_df["Driver Name"] == "Bob", "safety_ui"] = 84.0
    rt_mod._save_driver_matrix_action(
        matrix_df,
        drivers,
        [edited_metric],
        {},
        auth_context=mgr,
        session_factory=sf,
        persist_drivers=False,
    )
    snaps = asyncio.run(list_ranking_snapshots(auth_context=mgr, session_factory=sf))
    assert len(snaps) == 3
    assert snaps[0].cause == CAUSE_VALUE_CHANGE

    # 5. CSV import -> 1 new snapshot (total 4)
    rt_mod._import_ranking_csv_action(
        "driver_name,safety_ui\nAlice,95.0\nCara,88.0\n",
        custom_metrics=[edited_metric],
        auth_context=mgr,
        session_factory=sf,
    )
    snaps = asyncio.run(list_ranking_snapshots(auth_context=mgr, session_factory=sf))
    assert len(snaps) == 4
    assert snaps[0].cause == CAUSE_VALUE_CHANGE

    # 6. Manual rank override save & clear -> 1 snapshot each (totals 5 & 6)
    rt_mod._save_rank_override_action(
        "Bob", 1, "UI lead pin", auth_context=mgr, session_factory=sf
    )
    snaps = asyncio.run(list_ranking_snapshots(auth_context=mgr, session_factory=sf))
    assert len(snaps) == 5
    assert snaps[0].cause == CAUSE_OVERRIDE_CHANGE

    assert (
        rt_mod._clear_rank_override_action("Bob", auth_context=mgr, session_factory=sf)
        is True
    )
    snaps = asyncio.run(list_ranking_snapshots(auth_context=mgr, session_factory=sf))
    assert len(snaps) == 6
    assert snaps[0].cause == CAUSE_OVERRIDE_CHANGE

    # 7. Delete custom metric -> 1 new snapshot (total 7)
    assert (
        rt_mod._delete_ranking_metric_action(
            "safety_ui", auth_context=mgr, session_factory=sf
        )
        is True
    )
    snaps = asyncio.run(list_ranking_snapshots(auth_context=mgr, session_factory=sf))
    assert len(snaps) == 7
    assert snaps[0].cause == CAUSE_METRIC_CHANGE

    # 8. Subsequent preview render writes 0 additional snapshots
    rec_after = _install_fake_widgets(monkeypatch)
    rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)
    assert rec_after["errors"] == []
    assert (
        len(asyncio.run(list_ranking_snapshots(auth_context=mgr, session_factory=sf)))
        == 7
    )


# ---------------------------------------------------------------------------
# 6. Row 35a — Performance Scorecard Settings (11 D-014 Controls, Save & Reset)
# ---------------------------------------------------------------------------


def test_rankings_tab_scorecard_settings_save_persists_all_11_d014_fields_and_preserves_legacy_state(
    monkeypatch: pytest.MonkeyPatch,
    async_db_engine: Any,
) -> None:
    """Saving all 11 D-014 scorecard settings persists exact values, appends 1 snapshot (0 on no-op), clears memo, and preserves legacy data."""
    sf = _make_session_factory(async_db_engine)
    mgr = _mgr_ctx()
    drivers = _make_drivers()
    drivers[0].hard_min_wkly = 3
    st.session_state["drivers"] = list(drivers)

    async def _seed_all() -> None:
        async with sf() as db:
            for idx, drv in enumerate(drivers):
                db.add(DriverProfileORM.from_domain(drv, roster_order=idx))
            db.add(
                RankingPolicyConfigORM(
                    id=1,
                    enabled=True,
                    tier1_reliability_threshold=90.0,
                    tier2_floor_reliability_pct=65.0,
                    tardy_weight=0.75,
                    lookback_days=45,
                    min_scheduled_shifts_for_tier2=4,
                    legacy_review_acknowledged=True,
                    use_scorecard_ranking_inputs=True,
                    updated_by="seed.mgr@example.com",
                )
            )
            db.add(
                RankingMetricDefinitionORM(
                    metric_key="safety_legacy",
                    display_name="Safety Legacy",
                    is_builtin=False,
                    is_active=True,
                    weight=33.0,
                    direction=DIRECTION_HIGHER_IS_BETTER,
                    normalization_mode=NORM_MODE_FLEET_MINMAX,
                    display_order=1,
                )
            )
            await db.commit()

    asyncio.run(_seed_all())
    rt_mod._save_driver_matrix_action(
        pd.DataFrame(
            [
                {
                    "Driver Name": "Alice",
                    "Shift": "Morning",
                    "Avail Days": 5,
                    "Min Wkly": 3,
                    "Max Wkly": 5,
                    "Hard Floor": 3,
                    "safety_legacy": 88.0,
                }
            ]
        ),
        drivers,
        [
            RankingMetricSpec(
                metric_key="safety_legacy",
                display_name="Safety Legacy",
                weight=33.0,
                is_builtin=False,
            )
        ],
        {},
        auth_context=mgr,
        session_factory=sf,
        persist_drivers=False,
    )
    rt_mod._save_rank_override_action(
        "Bob", 1, "Preserve manual pin", auth_context=mgr, session_factory=sf
    )
    snaps_before = asyncio.run(
        list_ranking_snapshots(auth_context=mgr, session_factory=sf)
    )
    baseline_snap_count = len(snaps_before)

    st.session_state["_ranking_rerun_memo"] = {"stale_key": "stale_val"}
    custom_inputs: dict[str, Any] = {
        "ranking_perf_morning_start": time(5, 30),
        "ranking_perf_midpoint_cutoff": time(11, 45),
        "ranking_perf_afternoon_start": time(15, 0),
        "ranking_perf_min_shifts": 7,
        "ranking_perf_driving_target": 420,
        "ranking_perf_short_shift_min": 340,
        "ranking_perf_drive_weight": 42.5,
        "ranking_perf_on_time_weight": 27.25,
        "ranking_perf_speed_weight": 15.125,
        "ranking_perf_target_weight": 10.0,
        "ranking_perf_incomplete_weight": 5.125,
    }
    rec = _install_fake_widgets(
        monkeypatch,
        button_clicks={"ranking_btn_save_perf_settings": True},
        inputs=custom_inputs,
    )
    rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)

    assert rec["errors"] == []
    assert any("scorecard settings" in s.lower() for s in rec["successes"])
    assert rec["rerun_count"] == 1
    assert st.session_state["_ranking_rerun_memo"] == {}

    # Confirm no direct use_scorecard_ranking_inputs toggle/activation button exists
    assert not any(
        "use_scorecard" in str(b.get("key", "")).lower()
        or "activate" in str(b.get("key", "")).lower()
        for b in rec["buttons"]
    )

    # Reload from fresh DB session and verify all 11 D-014 fields + all legacy fields/data
    reloaded = asyncio.run(
        get_ranking_policy(auth_context=mgr, seed_if_missing=False, session_factory=sf)
    )
    assert reloaded.morning_shift_start_time == time(5, 30)
    assert reloaded.shift_midpoint_cutoff_time == time(11, 45)
    assert reloaded.afternoon_shift_start_time == time(15, 0)
    assert reloaded.min_performance_shifts == 7
    assert reloaded.driving_target_minutes == 420
    assert reloaded.short_shift_display_minutes == 340
    assert reloaded.scorecard_drive_weight == Decimal("42.5")
    assert reloaded.scorecard_on_time_weight == Decimal("27.25")
    assert reloaded.scorecard_speed_weight == Decimal("15.125")
    assert reloaded.scorecard_target_weight == Decimal("10.0")
    assert reloaded.scorecard_incomplete_weight == Decimal("5.125")

    # Legacy fields & mode preserved
    assert reloaded.enabled is True
    assert reloaded.tier1_reliability_threshold == 90.0
    assert reloaded.tier2_floor_reliability_pct == 65.0
    assert reloaded.tardy_weight == 0.75
    assert reloaded.lookback_days == 45
    assert reloaded.min_scheduled_shifts_for_tier2 == 4
    assert reloaded.legacy_review_acknowledged is True
    assert reloaded.use_scorecard_ranking_inputs is True

    # Legacy metrics, values, overrides, and hard floors untouched
    metrics = asyncio.run(
        list_ranking_metrics(auth_context=mgr, seed_defaults=False, session_factory=sf)
    )
    assert any(m.metric_key == "safety_legacy" and m.weight == 33.0 for m in metrics)
    vals = asyncio.run(list_driver_ranking_values(auth_context=mgr, session_factory=sf))
    assert vals[("Alice", "safety_legacy")] == 88.0
    overrides = asyncio.run(
        list_driver_rank_overrides(auth_context=mgr, session_factory=sf)
    )
    assert len(overrides) == 1 and overrides[0].driver_name == "Bob"

    async def _alice_floor() -> int:
        async with sf() as db:
            row = (
                (
                    await db.execute(
                        select(DriverProfileORM).where(DriverProfileORM.name == "Alice")
                    )
                )
                .scalars()
                .first()
            )
            assert row is not None
            return int(row.hard_min_wkly)

    assert asyncio.run(_alice_floor()) == 3

    # Exactly 1 immutable snapshot appended
    snaps_after = asyncio.run(
        list_ranking_snapshots(auth_context=mgr, session_factory=sf)
    )
    assert len(snaps_after) == baseline_snap_count + 1
    assert snaps_after[0].cause == CAUSE_POLICY_UPDATE

    # No-op save appends 0 additional snapshots
    rec_noop = _install_fake_widgets(
        monkeypatch,
        button_clicks={"ranking_btn_save_perf_settings": True},
        inputs=custom_inputs,
    )
    rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)
    assert rec_noop["errors"] == []
    snaps_noop = asyncio.run(
        list_ranking_snapshots(auth_context=mgr, session_factory=sf)
    )
    assert len(snaps_noop) == baseline_snap_count + 1


def test_rankings_tab_unrelated_legacy_saves_preserve_all_11_scorecard_settings(
    monkeypatch: pytest.MonkeyPatch,
    async_db_engine: Any,
) -> None:
    """Editing legacy policy, custom values, or overrides preserves all 11 non-default D-014 settings."""
    sf = _make_session_factory(async_db_engine)
    mgr = _mgr_ctx()
    drivers = _make_drivers()

    rt_mod._save_scorecard_policy_action(
        RankingPolicyConfig(),
        morning_shift_start_time=time(5, 15),
        shift_midpoint_cutoff_time=time(11, 30),
        afternoon_shift_start_time=time(15, 45),
        min_performance_shifts=9,
        driving_target_minutes=405,
        short_shift_display_minutes=330,
        scorecard_drive_weight=Decimal("44.0000"),
        scorecard_on_time_weight=Decimal("26.0000"),
        scorecard_speed_weight=Decimal("18.0000"),
        scorecard_target_weight=Decimal("7.5000"),
        scorecard_incomplete_weight=Decimal("4.5000"),
        auth_context=mgr,
        session_factory=sf,
    )

    # 1. Save unrelated legacy policy fields via UI
    rec_pol = _install_fake_widgets(
        monkeypatch,
        button_clicks={"ranking_btn_save_policy": True},
        inputs={
            "ranking_policy_enabled": True,
            "ranking_tier1_preset": "100%",
            "ranking_tier2_floor": 75.0,
            "ranking_min_grace_shifts": 6,
            "ranking_tardy_weight": 0.25,
            "ranking_lookback_days": 30,
        },
    )
    rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)
    assert rec_pol["errors"] == []

    # 2. Save custom metric + driver value + manual rank override
    custom_spec = RankingMetricSpec(
        metric_key="extra_kpi", display_name="Extra KPI", weight=12.0, is_builtin=False
    )
    rt_mod._save_ranking_metrics_action(
        [custom_spec], auth_context=mgr, session_factory=sf
    )
    rt_mod._save_driver_matrix_action(
        pd.DataFrame(
            [
                {
                    "Driver Name": "Alice",
                    "Shift": "Morning",
                    "Avail Days": 5,
                    "Min Wkly": 3,
                    "Max Wkly": 5,
                    "Hard Floor": 2,
                    "extra_kpi": 91.0,
                }
            ]
        ),
        drivers,
        [custom_spec],
        {},
        auth_context=mgr,
        session_factory=sf,
        persist_drivers=False,
    )
    rt_mod._save_rank_override_action(
        "Alice", 1, "Unrelated override", auth_context=mgr, session_factory=sf
    )

    reloaded = asyncio.run(
        get_ranking_policy(auth_context=mgr, seed_if_missing=False, session_factory=sf)
    )
    assert reloaded.tier1_reliability_threshold == 100.0
    assert reloaded.lookback_days == 30
    assert reloaded.morning_shift_start_time == time(5, 15)
    assert reloaded.shift_midpoint_cutoff_time == time(11, 30)
    assert reloaded.afternoon_shift_start_time == time(15, 45)
    assert reloaded.min_performance_shifts == 9
    assert reloaded.driving_target_minutes == 405
    assert reloaded.short_shift_display_minutes == 330
    assert reloaded.scorecard_drive_weight == Decimal("44.0000")
    assert reloaded.scorecard_on_time_weight == Decimal("26.0000")
    assert reloaded.scorecard_speed_weight == Decimal("18.0000")
    assert reloaded.scorecard_target_weight == Decimal("7.5000")
    assert reloaded.scorecard_incomplete_weight == Decimal("4.5000")


def test_rankings_tab_reset_scorecard_defaults_resets_only_11_d014_fields_and_preserves_legacy_and_mode(
    monkeypatch: pytest.MonkeyPatch,
    async_db_engine: Any,
) -> None:
    """Resetting scorecard defaults resets ONLY the 11 D-014 fields while preserving legacy config, overrides, metrics, floors, and mode."""
    sf = _make_session_factory(async_db_engine)
    mgr = _mgr_ctx()
    drivers = _make_drivers()
    drivers[0].hard_min_wkly = 3
    st.session_state["drivers"] = list(drivers)

    async def _seed_custom_all() -> None:
        async with sf() as db:
            for idx, drv in enumerate(drivers):
                db.add(DriverProfileORM.from_domain(drv, roster_order=idx))
            db.add(
                RankingPolicyConfigORM(
                    id=1,
                    enabled=False,
                    tier1_reliability_threshold=90.0,
                    tier2_floor_reliability_pct=55.0,
                    tardy_weight=1.25,
                    lookback_days=90,
                    min_scheduled_shifts_for_tier2=8,
                    legacy_review_acknowledged=True,
                    use_scorecard_ranking_inputs=True,
                    driving_target_minutes=450,
                    min_performance_shifts=10,
                    morning_shift_start_time=time(5, 0),
                    afternoon_shift_start_time=time(16, 0),
                    shift_midpoint_cutoff_time=time(11, 0),
                    short_shift_display_minutes=300,
                    scorecard_drive_weight=Decimal("35.0000"),
                    scorecard_on_time_weight=Decimal("25.0000"),
                    scorecard_speed_weight=Decimal("15.0000"),
                    scorecard_target_weight=Decimal("15.0000"),
                    scorecard_incomplete_weight=Decimal("10.0000"),
                    updated_by="seed.mgr@example.com",
                )
            )
            db.add(
                RankingMetricDefinitionORM(
                    metric_key="custom_legacy_metric",
                    display_name="Custom Legacy Metric",
                    is_builtin=False,
                    is_active=True,
                    weight=60.0,
                    direction=DIRECTION_HIGHER_IS_BETTER,
                    normalization_mode=NORM_MODE_FLEET_MINMAX,
                    display_order=1,
                )
            )
            await db.commit()

    asyncio.run(_seed_custom_all())
    rt_mod._save_driver_matrix_action(
        pd.DataFrame(
            [
                {
                    "Driver Name": "Alice",
                    "Shift": "Morning",
                    "Avail Days": 5,
                    "Min Wkly": 3,
                    "Max Wkly": 5,
                    "Hard Floor": 3,
                    "custom_legacy_metric": 99.0,
                }
            ]
        ),
        drivers,
        [
            RankingMetricSpec(
                metric_key="custom_legacy_metric",
                display_name="Custom Legacy Metric",
                weight=60.0,
                is_builtin=False,
            )
        ],
        {},
        auth_context=mgr,
        session_factory=sf,
        persist_drivers=False,
    )
    rt_mod._save_rank_override_action(
        "Bob", 1, "Keep after reset", auth_context=mgr, session_factory=sf
    )
    baseline_snaps = len(
        asyncio.run(list_ranking_snapshots(auth_context=mgr, session_factory=sf))
    )

    st.session_state["_ranking_rerun_memo"] = {"stale": True}
    st.session_state["ranking_perf_driving_target"] = 450
    st.session_state["ranking_perf_drive_weight"] = 35.0

    rec_reset = _install_fake_widgets(
        monkeypatch,
        button_clicks={"ranking_btn_reset_perf_defaults": True},
    )
    rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)

    assert rec_reset["errors"] == []
    assert any("default" in s.lower() for s in rec_reset["successes"])
    assert rec_reset["rerun_count"] == 1
    assert st.session_state["_ranking_rerun_memo"] == {}
    # Pre-widget reset flag deferred widget cleanup to the next rerun (never mutating post-instantiation)
    assert st.session_state.get("ranking_perf_reset_pending") is True
    assert st.session_state.get("ranking_perf_driving_target") == 450

    # Reload from fresh DB session -> ONLY the 11 D-014 fields reset to RankingPolicyConfig() defaults
    reloaded = asyncio.run(
        get_ranking_policy(auth_context=mgr, seed_if_missing=False, session_factory=sf)
    )
    assert reloaded.driving_target_minutes == 390
    assert reloaded.min_performance_shifts == 5
    assert reloaded.morning_shift_start_time == time(6, 0)
    assert reloaded.shift_midpoint_cutoff_time == time(12, 0)
    assert reloaded.afternoon_shift_start_time == time(14, 30)
    assert reloaded.short_shift_display_minutes == 360
    assert reloaded.scorecard_drive_weight == Decimal(50)
    assert reloaded.scorecard_on_time_weight == Decimal(30)
    assert reloaded.scorecard_speed_weight == Decimal(20)
    assert reloaded.scorecard_target_weight == Decimal(0)
    assert reloaded.scorecard_incomplete_weight == Decimal(0)

    # All legacy policy fields & use_scorecard_ranking_inputs preserved 100%
    assert reloaded.enabled is False
    assert reloaded.tier1_reliability_threshold == 90.0
    assert reloaded.tier2_floor_reliability_pct == 55.0
    assert reloaded.tardy_weight == 1.25
    assert reloaded.lookback_days == 90
    assert reloaded.min_scheduled_shifts_for_tier2 == 8
    assert reloaded.legacy_review_acknowledged is True
    assert reloaded.use_scorecard_ranking_inputs is True

    # Legacy custom metrics, values, overrides, and hard floors preserved 100%
    metrics = asyncio.run(
        list_ranking_metrics(auth_context=mgr, seed_defaults=False, session_factory=sf)
    )
    assert any(
        m.metric_key == "custom_legacy_metric" and m.weight == 60.0 for m in metrics
    )
    vals = asyncio.run(list_driver_ranking_values(auth_context=mgr, session_factory=sf))
    assert vals[("Alice", "custom_legacy_metric")] == 99.0
    overrides = asyncio.run(
        list_driver_rank_overrides(auth_context=mgr, session_factory=sf)
    )
    assert len(overrides) == 1 and overrides[0].driver_name == "Bob"

    snaps_after_reset = asyncio.run(
        list_ranking_snapshots(auth_context=mgr, session_factory=sf)
    )
    assert len(snaps_after_reset) == baseline_snaps + 1
    assert snaps_after_reset[0].cause == CAUSE_POLICY_UPDATE

    # Simulated rerun consumes the pre-widget flag and clears stale widget keys before instantiation
    rec_rerun = _install_fake_widgets(monkeypatch)
    rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)
    assert rec_rerun["errors"] == []
    assert "ranking_perf_reset_pending" not in st.session_state
    assert "ranking_perf_driving_target" not in st.session_state
    assert "ranking_perf_drive_weight" not in st.session_state

    # Second reset is a no-op -> 0 additional snapshots
    rec_noop_reset = _install_fake_widgets(
        monkeypatch,
        button_clicks={"ranking_btn_reset_perf_defaults": True},
    )
    rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)
    assert rec_noop_reset["errors"] == []
    assert (
        len(asyncio.run(list_ranking_snapshots(auth_context=mgr, session_factory=sf)))
        == baseline_snaps + 1
    )


def test_rankings_tab_scorecard_settings_invalid_inputs_degraded_and_sanitized_db_error_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
    async_db_engine: Any,
) -> None:
    """Invalid inputs, degraded mode, and DB failures fail closed with 0 writes, 0 snapshots, intact memo, and no secret leaks."""
    sf = _make_session_factory(async_db_engine)
    mgr = _mgr_ctx()

    write_statements: list[str] = []

    def _record_writes(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        head = statement.lstrip().split(None, 1)[0].upper() if statement.strip() else ""
        if head in {"INSERT", "UPDATE", "DELETE", "REPLACE"}:
            write_statements.append(statement)

    invalid_cases: list[dict[str, Any]] = [
        {
            "ranking_perf_morning_start": time(12, 0),
            "ranking_perf_midpoint_cutoff": time(12, 0),
            "ranking_perf_afternoon_start": time(14, 30),
        },
        {
            "ranking_perf_morning_start": time(6, 0),
            "ranking_perf_midpoint_cutoff": time(15, 0),
            "ranking_perf_afternoon_start": time(14, 30),
        },
        {"ranking_perf_driving_target": 0},
        {"ranking_perf_min_shifts": 0},
        {"ranking_perf_short_shift_min": -5},
        {"ranking_perf_drive_weight": -1.0},
        {"ranking_perf_speed_weight": 1000.0},
        {"ranking_perf_on_time_weight": 12.12345},
        {"ranking_perf_target_weight": float("nan")},
    ]

    event.listen(async_db_engine.sync_engine, "before_cursor_execute", _record_writes)
    try:
        for bad_inputs in invalid_cases:
            st.session_state["_ranking_rerun_memo"] = {"keep": "cached"}
            rec_bad = _install_fake_widgets(
                monkeypatch,
                button_clicks={"ranking_btn_save_perf_settings": True},
                inputs=bad_inputs,
            )
            rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)
            assert rec_bad["errors"], f"Expected validation error for {bad_inputs!r}"
            assert rec_bad["rerun_count"] == 0
            assert st.session_state["_ranking_rerun_memo"] == {"keep": "cached"}

        # Degraded DB blocks both UI buttons and direct actions with 0 writes and intact memo
        st.session_state["db_read_error"] = True
        st.session_state["_ranking_rerun_memo"] = {"keep": "degraded"}
        rec_deg = _install_fake_widgets(
            monkeypatch,
            button_clicks={
                "ranking_btn_save_perf_settings": True,
                "ranking_btn_reset_perf_defaults": True,
            },
        )
        rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)
        perf_buttons = {
            b["key"]: b["disabled"]
            for b in rec_deg["buttons"]
            if b["key"]
            in ("ranking_btn_save_perf_settings", "ranking_btn_reset_perf_defaults")
        }
        assert perf_buttons == {
            "ranking_btn_save_perf_settings": True,
            "ranking_btn_reset_perf_defaults": True,
        }
        with pytest.raises(RuntimeError, match="degraded"):
            rt_mod._save_scorecard_policy_action(
                RankingPolicyConfig(),
                morning_shift_start_time=time(5, 30),
                shift_midpoint_cutoff_time=time(12, 0),
                afternoon_shift_start_time=time(14, 30),
                min_performance_shifts=5,
                driving_target_minutes=400,
                short_shift_display_minutes=360,
                scorecard_drive_weight=Decimal(50),
                scorecard_on_time_weight=Decimal(30),
                scorecard_speed_weight=Decimal(20),
                scorecard_target_weight=Decimal(0),
                scorecard_incomplete_weight=Decimal(0),
                auth_context=mgr,
                session_factory=sf,
            )
        with pytest.raises(RuntimeError, match="degraded"):
            rt_mod._reset_scorecard_policy_defaults_action(
                RankingPolicyConfig(),
                auth_context=mgr,
                session_factory=sf,
            )
        assert st.session_state["_ranking_rerun_memo"] == {"keep": "degraded"}
    finally:
        event.remove(
            async_db_engine.sync_engine, "before_cursor_execute", _record_writes
        )
        st.session_state["db_read_error"] = False

    assert write_statements == []
    assert (
        asyncio.run(list_ranking_snapshots(auth_context=mgr, session_factory=sf)) == []
    )

    # DB failure at the session boundary on Save/Reset sanitizes errors (never leaks DSN) and preserves memo
    from contextlib import asynccontextmanager

    secret_dsn = "postgresql://admin:s3cr3tPass@db.internal:5432/prod"
    session_calls = 0

    @asynccontextmanager
    async def _fail_on_write_sf() -> Any:
        nonlocal session_calls
        session_calls += 1
        if session_calls % 2 == 0:
            raise OperationalError(
                "UPDATE ranking_policy_configs",
                {},
                Exception(f"connection failed to {secret_dsn}"),
            )
        async with sf() as real_session:
            yield real_session

    st.session_state["_ranking_rerun_memo"] = {"keep": "on_db_fail"}

    rec_fail_save = _install_fake_widgets(
        monkeypatch,
        button_clicks={"ranking_btn_save_perf_settings": True},
        inputs={"ranking_perf_driving_target": 405},
    )
    rt_mod._render_rankings_tab(auth_context=mgr, session_factory=_fail_on_write_sf)
    assert rec_fail_save["errors"]
    assert all(
        "s3cr3tPass" not in e and "postgresql://" not in e
        for e in rec_fail_save["errors"]
    )
    assert st.session_state["_ranking_rerun_memo"] == {"keep": "on_db_fail"}

    rec_fail_reset = _install_fake_widgets(
        monkeypatch,
        button_clicks={"ranking_btn_reset_perf_defaults": True},
    )
    rt_mod._render_rankings_tab(auth_context=mgr, session_factory=_fail_on_write_sf)
    assert rec_fail_reset["errors"]
    assert all(
        "s3cr3tPass" not in e and "postgresql://" not in e
        for e in rec_fail_reset["errors"]
    )
    assert "ranking_perf_reset_pending" not in st.session_state
    assert st.session_state["_ranking_rerun_memo"] == {"keep": "on_db_fail"}


@pytest.mark.parametrize(
    "auth_ctx",
    [
        None,
        AuthContext.unauthenticated(),
        AuthContext.driver(passcode_version=1),
        AuthContext.driver(
            passcode_version=1,
            driver_name="Alice",
            driver_pin_verified=True,
            driver_pin_version=1,
        ),
    ],
)
def test_rankings_tab_scorecard_actions_fail_closed_rbac_and_logout_purge(
    async_db_engine: Any,
    auth_ctx: AuthContext | None,
) -> None:
    """Scorecard save/reset helpers fail closed for non-managers and logout purges all `ranking_perf_*` keys."""
    sf = _make_session_factory(async_db_engine)
    with pytest.raises(AuthorizationError):
        rt_mod._save_scorecard_policy_action(
            RankingPolicyConfig(),
            morning_shift_start_time=time(5, 30),
            shift_midpoint_cutoff_time=time(12, 0),
            afternoon_shift_start_time=time(14, 30),
            min_performance_shifts=5,
            driving_target_minutes=400,
            short_shift_display_minutes=360,
            scorecard_drive_weight=Decimal(50),
            scorecard_on_time_weight=Decimal(30),
            scorecard_speed_weight=Decimal(20),
            scorecard_target_weight=Decimal(0),
            scorecard_incomplete_weight=Decimal(0),
            auth_context=auth_ctx,
            session_factory=sf,
        )
    with pytest.raises(AuthorizationError):
        rt_mod._reset_scorecard_policy_defaults_action(
            RankingPolicyConfig(),
            auth_context=auth_ctx,
            session_factory=sf,
        )

    for key in (
        "ranking_perf_morning_start",
        "ranking_perf_midpoint_cutoff",
        "ranking_perf_afternoon_start",
        "ranking_perf_min_shifts",
        "ranking_perf_driving_target",
        "ranking_perf_short_shift_min",
        "ranking_perf_drive_weight",
        "ranking_perf_on_time_weight",
        "ranking_perf_speed_weight",
        "ranking_perf_target_weight",
        "ranking_perf_incomplete_weight",
        "ranking_perf_reset_pending",
    ):
        st.session_state[key] = "sensitive"
    st.session_state["authenticated_manager_email"] = "mgr@example.com"
    logout_manager(session_state=st.session_state)
    assert not any(str(k).startswith("ranking_perf_") for k in st.session_state)


def test_rankings_tab_real_streamlit_apptest_pre_widget_reset_safety(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Real Streamlit AppTest verifies saving and resetting scorecard defaults clears widgets before instantiation without StreamlitWidgetAlreadyInstantiatedError."""
    from sqlalchemy.ext.asyncio import create_async_engine

    from src.database import Base

    # Restore real Streamlit SessionStateProxy (undoes autouse _isolated_session patch)
    monkeypatch.setattr(st, "session_state", _REAL_ST_SESSION_STATE)

    db_file = tmp_path / "apptest_scorecard_reset.db"
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"

    async def _seed_sqlite() -> None:
        engine = create_async_engine(db_url, future=True)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            sf = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
            async with sf() as db:
                for idx, drv in enumerate(_make_drivers()):
                    db.add(DriverProfileORM.from_domain(drv, roster_order=idx))
                db.add(
                    RankingPolicyConfigORM(
                        id=1,
                        enabled=True,
                        tier1_reliability_threshold=90.0,
                        tier2_floor_reliability_pct=65.0,
                        tardy_weight=0.75,
                        lookback_days=45,
                        min_scheduled_shifts_for_tier2=4,
                        legacy_review_acknowledged=True,
                        use_scorecard_ranking_inputs=True,
                        driving_target_minutes=430,
                        min_performance_shifts=9,
                        morning_shift_start_time=time(5, 15),
                        afternoon_shift_start_time=time(15, 30),
                        shift_midpoint_cutoff_time=time(11, 30),
                        short_shift_display_minutes=330,
                        scorecard_drive_weight=Decimal("40.0000"),
                        scorecard_on_time_weight=Decimal("35.0000"),
                        scorecard_speed_weight=Decimal("15.0000"),
                        scorecard_target_weight=Decimal("5.0000"),
                        scorecard_incomplete_weight=Decimal("5.0000"),
                        updated_by="seed.mgr@example.com",
                    )
                )
                await db.commit()
        finally:
            await engine.dispose()

    asyncio.run(_seed_sqlite())

    script = f"""
import asyncio
import streamlit as st
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from src.auth import AuthContext
from src.models import DriverProfile
from src.ui import rankings_tab as rt_mod

engine = create_async_engine({db_url!r}, future=True)
sf = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
rt_mod.run_async = lambda coro: asyncio.run(coro)

st.session_state["db_read_error"] = False
st.session_state["drivers"] = [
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
        hard_min_wkly=2,
        available_weekdays=[1, 2, 3, 4, 5],
    )
]
rt_mod._render_rankings_tab(
    auth_context=AuthContext.manager("mgr@example.com", passcode_version=1),
    session_factory=sf,
)
asyncio.run(engine.dispose())
"""

    at = AppTest.from_string(script, default_timeout=15)
    at.run()
    assert not at.exception
    assert not at.error
    assert at.time_input(key="ranking_perf_morning_start").value == time(5, 15)
    assert at.time_input(key="ranking_perf_midpoint_cutoff").value == time(11, 30)
    assert at.time_input(key="ranking_perf_afternoon_start").value == time(15, 30)
    assert at.number_input(key="ranking_perf_min_shifts").value == 9
    assert at.number_input(key="ranking_perf_driving_target").value == 430
    assert at.number_input(key="ranking_perf_short_shift_min").value == 330
    assert at.number_input(key="ranking_perf_drive_weight").value == 40.0

    # Edit a widget in real Streamlit and click Save Scorecard Settings
    at.number_input(key="ranking_perf_driving_target").set_value(445)
    at.button(key="ranking_btn_save_perf_settings").click().run()
    assert not at.exception
    assert not at.error
    assert at.number_input(key="ranking_perf_driving_target").value == 445

    # Click Reset Scorecard Defaults in real Streamlit — must NOT hit StreamlitWidgetAlreadyInstantiatedError
    at.button(key="ranking_btn_reset_perf_defaults").click().run()
    assert not at.exception
    assert not at.error
    assert at.time_input(key="ranking_perf_morning_start").value == time(6, 0)
    assert at.time_input(key="ranking_perf_midpoint_cutoff").value == time(12, 0)
    assert at.time_input(key="ranking_perf_afternoon_start").value == time(14, 30)
    assert at.number_input(key="ranking_perf_min_shifts").value == 5
    assert at.number_input(key="ranking_perf_driving_target").value == 390
    assert at.number_input(key="ranking_perf_short_shift_min").value == 360
    assert at.number_input(key="ranking_perf_drive_weight").value == 50.0
    assert at.number_input(key="ranking_perf_on_time_weight").value == 30.0
    assert at.number_input(key="ranking_perf_speed_weight").value == 20.0
    assert at.number_input(key="ranking_perf_target_weight").value == 0.0
    assert at.number_input(key="ranking_perf_incomplete_weight").value == 0.0
    # Legacy reliability controls still reflect preserved legacy policy
    assert at.number_input(key="ranking_lookback_days").value == 45
    assert at.radio(key="ranking_tier1_preset").value == "90%"


# ---------------------------------------------------------------------------
# 7. Row 35b — Shadow Comparison, Reviewed Mode Switch & Snapshot History
# ---------------------------------------------------------------------------

_CSV2_SHIFT_HEADERS: list[str] = [
    "Driver name",
    "Shift date (PT, date shift began)",
    "On-duty start time",
    "Garage departure time (first drive segment start)",
    "Garage return time (last drive segment end)",
    "Off-duty time",
    "Total driving duration (HH:MM)",
    "Total on-duty duration (HH:MM)",
    "Total break duration (HH:MM)",
    "Total speeding duration (HH:MM)",
    "Speeding percentage",
    "6h30m driving target achieved",
    "First trip departed from (address)",
    "Last trip arrived at (address)",
    "Data notes",
    "Samsara driver ID",
    "Shift ID",
    "Speed-tracked driving duration (HH:MM)",
]


def _build_csv2_upload_bytes(
    *,
    driver_name: str,
    shift_date: date,
    shift_id: str,
    drive_hm: str = "06:30",
    speed_hm: str = "00:01",
    speed_pct: str = "0.26%",
) -> bytes:
    import csv
    import io

    day_str = shift_date.isoformat()
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(_CSV2_SHIFT_HEADERS)
    writer.writerow(
        [
            driver_name,
            day_str,
            f"{day_str}T06:00:00-08:00",
            f"{day_str}T06:10:00-08:00",
            f"{day_str}T12:40:00-08:00",
            f"{day_str}T13:30:00-08:00",
            drive_hm,
            "07:30",
            "01:00",
            speed_hm,
            speed_pct,
            "Yes",
            "100 Origin Canary Rd",
            "200 Dest Canary Ave",
            "",
            f"DRV-{driver_name.upper()}",
            shift_id,
            drive_hm,
        ]
    )
    return buf.getvalue().encode("utf-8")


async def _commit_real_shift_csv(
    sf: Any,
    *,
    drivers: list[DriverProfile],
    auth_context: AuthContext,
    driver_name: str,
    shift_date: date,
    shift_id: str,
) -> Any:
    upload = RawCsvUpload(
        filename=f"{shift_id.lower()}.csv",
        content=_build_csv2_upload_bytes(
            driver_name=driver_name, shift_date=shift_date, shift_id=shift_id
        ),
    )
    async with sf() as preview_db:
        bundle = await build_samsara_import_preview_in_session(
            preview_db,
            [upload],
            auth_context=auth_context,
            drivers=drivers,
        )
    yellow_ids = tuple(
        i.issue_id for i in bundle.preview.issues if i.severity.value == "yellow"
    )
    ack = SamsaraImportAcknowledgement(
        reviewed_preview_fingerprint=bundle.preview.preview_fingerprint,
        explicitly_acknowledged=bool(yellow_ids),
        acknowledged_yellow_issue_ids=yellow_ids,
    )
    return await commit_samsara_import(
        [upload],
        acknowledgement=ack,
        auth_context=auth_context,
        drivers=drivers,
        session_factory=sf,
    )


async def _seed_mode_comparison_db(
    sf: Any,
    *,
    use_scorecard_ranking_inputs: bool = False,
    driving_target_minutes: int = 390,
    min_performance_shifts: int = 3,
) -> list[DriverProfile]:
    """Seeds realistic DB where Legacy ranks Bob #1 / Alice #2, while Scorecard inverts to Alice #1 / Bob #2 and Cara has insufficient data."""
    drivers = _make_drivers()
    today = get_hub_today()
    async with sf() as db:
        for idx, drv in enumerate(drivers):
            db.add(DriverProfileORM.from_domain(drv, roster_order=idx))
        db.add_all(
            [
                VehicleSpecORM(
                    vehicle_id="101", status="Active", shifts_per_day=2, display_order=0
                ),
                VehicleSpecORM(
                    vehicle_id="102", status="Active", shifts_per_day=2, display_order=1
                ),
            ]
        )
        db.add(
            CycleDateConfigORM(
                id=1, week1_start=today - timedelta(days=10), cycle_length_days=14
            )
        )
        db.add(
            RankingPolicyConfigORM(
                id=1,
                enabled=True,
                tier1_reliability_threshold=95.0,
                tier2_floor_reliability_pct=70.0,
                tardy_weight=0.5,
                lookback_days=60,
                min_scheduled_shifts_for_tier2=5,
                legacy_review_acknowledged=True,
                use_scorecard_ranking_inputs=use_scorecard_ranking_inputs,
                driving_target_minutes=driving_target_minutes,
                min_performance_shifts=min_performance_shifts,
                morning_shift_start_time=time(6, 0),
                afternoon_shift_start_time=time(14, 30),
                shift_midpoint_cutoff_time=time(12, 0),
                short_shift_display_minutes=360,
                scorecard_drive_weight=Decimal("50.0000"),
                scorecard_on_time_weight=Decimal("30.0000"),
                scorecard_speed_weight=Decimal("20.0000"),
                scorecard_target_weight=Decimal("0.0000"),
                scorecard_incomplete_weight=Decimal("0.0000"),
                updated_by="seed.mgr@example.com",
            )
        )
        db.add_all(
            [
                RankingMetricDefinitionORM(
                    metric_key=BUILTIN_METRIC_ATTENDANCE_RELIABILITY,
                    display_name="Attendance Reliability %",
                    is_builtin=True,
                    is_active=False,
                    weight=0.0,
                    direction=DIRECTION_HIGHER_IS_BETTER,
                    normalization_mode="percent_0_100",
                    display_order=1,
                ),
                RankingMetricDefinitionORM(
                    metric_key="on_time_pct",
                    display_name="On-Time Arrival %",
                    is_builtin=True,
                    is_active=True,
                    weight=30.0,
                    direction=DIRECTION_HIGHER_IS_BETTER,
                    normalization_mode="percent_0_100",
                    display_order=2,
                ),
                RankingMetricDefinitionORM(
                    metric_key="legacy_quality",
                    display_name="Legacy Quality",
                    is_builtin=False,
                    is_active=True,
                    weight=70.0,
                    direction=DIRECTION_HIGHER_IS_BETTER,
                    normalization_mode="percent_0_100",
                    display_order=3,
                ),
            ]
        )
        await db.flush()
        # Schedule 5 Morning shifts each for Alice & Bob (both 100% reliable -> Tier 1)
        for day_offset in range(1, 6):
            dt_iso = (today - timedelta(days=day_offset)).isoformat()
            for drv_name, veh_id in (("Alice", "101"), ("Bob", "102")):
                db.add(
                    AssignmentRecordORM(
                        day_idx=day_offset,
                        week_num=1,
                        day_label=f"Day {day_offset}",
                        calendar_date=dt_iso,
                        vehicle=veh_id,
                        shift="Morning",
                        driver=drv_name,
                    )
                )
        # Committed Samsara batch + shifts: Alice drives full 390m with minimal speeding; Bob drives 240m with high speeding
        seed_batch = SamsaraImportBatchORM(
            status="committed",
            window_start_date=today - timedelta(days=10),
            window_end_date=today,
            source_basenames_json=["seed_shifts.csv"],
            file_sha256_hashes_json={"seed_shifts.csv": "a" * 64},
            content_set_digest="b" * 64,
            preview_digest="c" * 64,
            inserted_shift_count=8,
            updated_shift_count=0,
            unchanged_shift_count=0,
            skipped_shift_count=0,
            actor="seed.mgr@example.com",
            created_at=datetime.now(UTC),
        )
        db.add(seed_batch)
        await db.flush()
        for i in range(1, 5):
            s_date = today - timedelta(days=i)
            db.add(
                SamsaraShiftRecordORM(
                    canonical_driver_key="scheduler:alice",
                    shift_date=s_date,
                    natural_shift_key=f"scheduler:alice:{s_date.isoformat()}:am",
                    driving_seconds=390 * 60,
                    on_duty_seconds=450 * 60,
                    break_seconds=60 * 60,
                    speeding_seconds=30,
                    speed_tracked_seconds=390 * 60,
                    duty_record_incomplete=False,
                    quality_codes_json=[],
                    source_import_batch_id=seed_batch.id,
                    last_updated_batch_id=seed_batch.id,
                    version=1,
                )
            )
            db.add(
                SamsaraShiftRecordORM(
                    canonical_driver_key="scheduler:bob",
                    shift_date=s_date,
                    natural_shift_key=f"scheduler:bob:{s_date.isoformat()}:am",
                    driving_seconds=240 * 60,
                    on_duty_seconds=300 * 60,
                    break_seconds=60 * 60,
                    speeding_seconds=600,
                    speed_tracked_seconds=240 * 60,
                    duty_record_incomplete=False,
                    quality_codes_json=[],
                    source_import_batch_id=seed_batch.id,
                    last_updated_batch_id=seed_batch.id,
                    version=1,
                )
            )
        await db.commit()

    # Legacy custom values favor Bob (95) over Alice (20)
    from src.ranking_store import bulk_upsert_driver_ranking_values

    await bulk_upsert_driver_ranking_values(
        {("Alice", "legacy_quality"): 20.0, ("Bob", "legacy_quality"): 95.0},
        auth_context=_mgr_ctx(),
        session_factory=sf,
    )
    return drivers


def test_rankings_tab_shadow_comparison_is_read_only_and_displays_deltas_and_skips(
    monkeypatch: pytest.MonkeyPatch,
    async_db_engine: Any,
) -> None:
    """Shadow comparison renders both modes with exact rank/score deltas and skipped reasons using zero DB writes."""
    sf = _make_session_factory(async_db_engine)
    mgr = _mgr_ctx()
    drivers = asyncio.run(_seed_mode_comparison_db(sf))
    st.session_state["drivers"] = list(drivers)

    snaps_before = len(
        asyncio.run(list_ranking_snapshots(auth_context=mgr, session_factory=sf))
    )
    write_statements: list[str] = []

    def _record_writes(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        head = statement.lstrip().split(None, 1)[0].upper() if statement.strip() else ""
        if head in {"INSERT", "UPDATE", "DELETE", "REPLACE"}:
            write_statements.append(statement)

    event.listen(async_db_engine.sync_engine, "before_cursor_execute", _record_writes)
    try:
        rec = _install_fake_widgets(monkeypatch)
        rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)
    finally:
        event.remove(
            async_db_engine.sync_engine, "before_cursor_execute", _record_writes
        )

    assert rec["errors"] == []
    assert write_statements == []
    assert (
        len(asyncio.run(list_ranking_snapshots(auth_context=mgr, session_factory=sf)))
        == snaps_before
    )

    comp_dfs = [
        df
        for df in rec["dataframes"]
        if {"Legacy Rank", "Scorecard Rank", "Rank Delta", "Skipped Metrics"}.issubset(
            df.columns
        )
    ]
    assert len(comp_dfs) == 1
    comp_df = comp_dfs[0]
    alice_row = comp_df.loc[comp_df["Driver"] == "Alice"].iloc[0]
    bob_row = comp_df.loc[comp_df["Driver"] == "Bob"].iloc[0]
    cara_row = comp_df.loc[comp_df["Driver"] == "Cara"].iloc[0]
    assert int(alice_row["Legacy Rank"]) == 2
    assert int(alice_row["Scorecard Rank"]) == 1
    assert str(alice_row["Rank Delta"]) == "+1"
    assert int(bob_row["Legacy Rank"]) == 1
    assert int(bob_row["Scorecard Rank"]) == 2
    assert str(bob_row["Rank Delta"]) == "-1"
    assert str(cara_row["Skipped Metrics"]) != "—"

    # Reviewer-bound fingerprint stored and activation button starts disabled until consent checked
    fp = st.session_state.get("ranking_perf_activate_fp")
    assert isinstance(fp, str) and len(fp) == 64
    act_btn = next(
        b for b in rec["buttons"] if b["key"] == "ranking_btn_activate_perf_mode"
    )
    assert act_btn["disabled"] is True


def test_rankings_tab_reviewed_activation_and_explicit_deactivation_round_trip_and_history(
    monkeypatch: pytest.MonkeyPatch,
    async_db_engine: Any,
) -> None:
    """Reviewed off->on activation and explicit on->off deactivation emit immutable snapshots, preserve D-014 settings, clear memo, and show read-only history."""
    sf = _make_session_factory(async_db_engine)
    mgr = _mgr_ctx()
    drivers = asyncio.run(
        _seed_mode_comparison_db(
            sf,
            use_scorecard_ranking_inputs=False,
            driving_target_minutes=415,
            min_performance_shifts=3,
        )
    )
    st.session_state["drivers"] = list(drivers)

    # 1. Initial review render captures fingerprint
    rec_review = _install_fake_widgets(monkeypatch)
    rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)
    assert rec_review["errors"] == []

    # 2. Check consent and activate scorecard mode
    st.session_state["_ranking_rerun_memo"] = {"cached": "legacy_preview"}
    rec_act = _install_fake_widgets(
        monkeypatch,
        button_clicks={"ranking_btn_activate_perf_mode": True},
        inputs={"ranking_perf_activate_ack": True},
    )
    rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)
    assert rec_act["errors"] == []
    assert any("activated" in s.lower() for s in rec_act["successes"])
    assert rec_act["rerun_count"] == 1
    assert st.session_state["_ranking_rerun_memo"] == {}
    assert st.session_state.get("ranking_perf_activate_ack_reset_pending") is True

    after_act = asyncio.run(
        get_ranking_policy(auth_context=mgr, seed_if_missing=False, session_factory=sf)
    )
    assert after_act.use_scorecard_ranking_inputs is True
    assert after_act.driving_target_minutes == 415
    assert after_act.min_performance_shifts == 3

    # 3. Return to legacy mode explicitly
    st.session_state["_ranking_rerun_memo"] = {"cached": "scorecard_preview"}
    rec_deact = _install_fake_widgets(
        monkeypatch,
        button_clicks={"ranking_btn_return_legacy_mode": True},
    )
    rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)
    assert rec_deact["errors"] == []
    assert any("legacy" in s.lower() for s in rec_deact["successes"])
    assert rec_deact["rerun_count"] == 1
    assert st.session_state["_ranking_rerun_memo"] == {}
    assert not any(
        b["key"] == "ranking_btn_activate_perf_mode" for b in rec_deact["buttons"]
    )

    after_deact = asyncio.run(
        get_ranking_policy(auth_context=mgr, seed_if_missing=False, session_factory=sf)
    )
    assert after_deact.use_scorecard_ranking_inputs is False
    assert after_deact.driving_target_minutes == 415
    assert after_deact.min_performance_shifts == 3

    # 4. Reload tab and verify Immutable Ranking Snapshot History displays activation & deactivation read-only
    rec_hist = _install_fake_widgets(monkeypatch)
    rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)
    assert rec_hist["errors"] == []
    hist_dfs = [
        df
        for df in rec_hist["dataframes"]
        if {
            "Event ID",
            "Cause",
            "Actor",
            "Created (UTC)",
            "Ranking Mode",
            "Window",
            "Import Batch ID",
            "Drivers",
        }.issubset(df.columns)
    ]
    assert len(hist_dfs) == 1
    hist_df = hist_dfs[0]
    causes = list(hist_df["Cause"])
    assert CAUSE_MODE_DEACTIVATION in causes
    assert CAUSE_MODE_ACTIVATION in causes
    assert causes.index(CAUSE_MODE_DEACTIVATION) < causes.index(CAUSE_MODE_ACTIVATION)
    # Strictly read-only: no history data_editor or delete/edit buttons
    assert not any("history" in k.lower() for k in rec_hist["data_editors"])
    assert not any(
        "delete_snapshot" in b["key"].lower() or "edit_snapshot" in b["key"].lower()
        for b in rec_hist["buttons"]
    )


def test_rankings_tab_manager_change_and_new_samsara_import_invalidate_activation_consent(
    monkeypatch: pytest.MonkeyPatch,
    async_db_engine: Any,
) -> None:
    """Manager change and new Samsara import both reject stale consent with 0 mode switch, reset consent, preserve memo, and display fresh comparison."""
    from contextlib import asynccontextmanager

    sf = _make_session_factory(async_db_engine)
    mgr_a = AuthContext.manager("mgr.a@example.com", passcode_version=1)
    mgr_b = AuthContext.manager("mgr.b@example.com", passcode_version=1)
    drivers = asyncio.run(_seed_mode_comparison_db(sf))
    st.session_state["drivers"] = list(drivers)

    # 1. Manager A previews -> fingerprint bound to mgr_a
    comp_a = rt_mod._load_scorecard_comparison_action(
        drivers, auth_context=mgr_a, session_factory=sf
    )
    assert comp_a is not None

    # Manager B attempting activation with Manager A's fingerprint is rejected (0 writes, memo intact)
    st.session_state["_ranking_rerun_memo"] = {"keep": "mgr_b_stale"}
    with pytest.raises(StaleActivationComparisonError) as exc_info:
        rt_mod._activate_scorecard_mode_action(
            drivers,
            reviewed_fingerprint=comp_a.comparison_fingerprint,
            auth_context=mgr_b,
            session_factory=sf,
        )
    assert exc_info.value.fresh_comparison.reviewer_actor == "mgr.b@example.com"
    assert st.session_state["_ranking_rerun_memo"] == {"keep": "mgr_b_stale"}
    assert (
        asyncio.run(
            get_ranking_policy(
                auth_context=mgr_b, seed_if_missing=False, session_factory=sf
            )
        ).use_scorecard_ranking_inputs
        is False
    )

    # UI render as Manager B while session carries Manager A's fingerprint & checked consent resets consent pre-widget
    st.session_state["ranking_perf_activate_fp"] = comp_a.comparison_fingerprint
    st.session_state["ranking_perf_activate_ack"] = True
    rec_mgr_b = _install_fake_widgets(monkeypatch)
    rt_mod._render_rankings_tab(auth_context=mgr_b, session_factory=sf)
    assert rec_mgr_b["errors"] == []
    assert any("changed" in w.lower() for w in rec_mgr_b["warnings"])
    assert "ranking_perf_activate_ack" not in st.session_state
    assert st.session_state["ranking_perf_activate_fp"] != comp_a.comparison_fingerprint
    act_btn_b = next(
        b for b in rec_mgr_b["buttons"] if b["key"] == "ranking_btn_activate_perf_mode"
    )
    assert act_btn_b["disabled"] is True

    # 2. Manager A previews -> real commit_samsara_import commits new shift -> stale fingerprint rejected
    comp_before_import = rt_mod._load_scorecard_comparison_action(
        drivers, auth_context=mgr_a, session_factory=sf
    )
    assert comp_before_import is not None
    shift_date_1 = get_hub_today() - timedelta(days=7)
    commit_res_1 = asyncio.run(
        _commit_real_shift_csv(
            sf,
            drivers=drivers,
            auth_context=mgr_a,
            driver_name="Alice",
            shift_date=shift_date_1,
            shift_id="SH-35B-001",
        )
    )
    assert commit_res_1.committed is True

    st.session_state["_ranking_rerun_memo"] = {"keep": "import_stale"}
    with pytest.raises(StaleActivationComparisonError) as import_exc:
        rt_mod._activate_scorecard_mode_action(
            drivers,
            reviewed_fingerprint=comp_before_import.comparison_fingerprint,
            auth_context=mgr_a,
            session_factory=sf,
        )
    assert (
        import_exc.value.fresh_comparison.comparison_fingerprint
        != comp_before_import.comparison_fingerprint
    )
    assert st.session_state["_ranking_rerun_memo"] == {"keep": "import_stale"}
    assert (
        asyncio.run(
            get_ranking_policy(
                auth_context=mgr_a, seed_if_missing=False, session_factory=sf
            )
        ).use_scorecard_ranking_inputs
        is False
    )

    # 3. Mid-click race inside _render_rankings_tab: second real Samsara import commits between comparison read & activation write
    st.session_state["ranking_perf_activate_fp"] = (
        import_exc.value.fresh_comparison.comparison_fingerprint
    )
    st.session_state["ranking_perf_activate_ack"] = True
    st.session_state["_ranking_rerun_memo"] = {"keep": "race_stale"}
    session_open_count = 0
    raced_import_done = False

    @asynccontextmanager
    async def _racing_sf() -> Any:
        nonlocal session_open_count, raced_import_done
        session_open_count += 1
        # Session 1 = bundle load, Session 2 = comparison read, Session 3 = activation write
        if session_open_count == 3 and not raced_import_done:
            raced_import_done = True
            await _commit_real_shift_csv(
                sf,
                drivers=drivers,
                auth_context=mgr_a,
                driver_name="Bob",
                shift_date=get_hub_today() - timedelta(days=8),
                shift_id="SH-35B-002",
            )
        async with sf() as real_sess:
            yield real_sess

    rec_race = _install_fake_widgets(
        monkeypatch,
        button_clicks={"ranking_btn_activate_perf_mode": True},
        inputs={"ranking_perf_activate_ack": True},
    )
    rt_mod._render_rankings_tab(auth_context=mgr_a, session_factory=_racing_sf)
    assert rec_race["errors"] == []
    assert any("stale" in w.lower() for w in rec_race["warnings"])
    assert st.session_state.get("ranking_perf_activate_ack_reset_pending") is True
    assert st.session_state["_ranking_rerun_memo"] == {"keep": "race_stale"}
    # Both initial comparison AND fresh_comparison after stale error were rendered
    comp_tables = [
        df
        for df in rec_race["dataframes"]
        if {"Legacy Rank", "Scorecard Rank", "Rank Delta"}.issubset(df.columns)
    ]
    assert len(comp_tables) >= 2
    assert (
        asyncio.run(
            get_ranking_policy(
                auth_context=mgr_a, seed_if_missing=False, session_factory=sf
            )
        ).use_scorecard_ranking_inputs
        is False
    )

    # Snapshot history table includes the committed samsara_import snapshot with batch ID
    rec_hist = _install_fake_widgets(monkeypatch)
    rt_mod._render_rankings_tab(auth_context=mgr_a, session_factory=sf)
    hist_df = next(
        df
        for df in rec_hist["dataframes"]
        if {"Event ID", "Cause", "Import Batch ID"}.issubset(df.columns)
    )
    import_rows = hist_df.loc[hist_df["Cause"] == CAUSE_SAMSARA_IMPORT]
    assert not import_rows.empty
    assert str(import_rows.iloc[0]["Import Batch ID"]) != "—"


def test_rankings_tab_failed_mutations_trigger_abort_and_degraded_mode_preserve_memo_and_sanitize(
    monkeypatch: pytest.MonkeyPatch,
    async_db_engine: Any,
) -> None:
    """SQLite trigger aborts on ranking_snapshots and db_degraded=True fail closed across activation, deactivation, value, and policy writes with 0 partial writes, sanitized errors, and intact memo."""
    sf = _make_session_factory(async_db_engine)
    mgr = _mgr_ctx()
    drivers = asyncio.run(_seed_mode_comparison_db(sf))
    st.session_state["drivers"] = list(drivers)

    # Install SQLite trigger that aborts any ranking_snapshots insert with a secret DSN payload
    secret_dsn = "postgresql://admin:TopSecret99@db.local:5432/prod"

    async def _set_trigger(enabled: bool) -> None:
        async with async_db_engine.begin() as conn:
            if enabled:
                await conn.execute(
                    text(
                        "CREATE TRIGGER abort_ranking_snap_35b "
                        "BEFORE INSERT ON ranking_snapshots "
                        f"BEGIN SELECT RAISE(ABORT, 'failed {secret_dsn}'); END"
                    )
                )
            else:
                await conn.execute(
                    text("DROP TRIGGER IF EXISTS abort_ranking_snap_35b")
                )

    asyncio.run(_set_trigger(True))
    try:
        # 1. Activation fails cleanly -> rolled back, sanitized error, memo intact
        comp = rt_mod._load_scorecard_comparison_action(
            drivers, auth_context=mgr, session_factory=sf
        )
        assert comp is not None
        st.session_state["ranking_perf_activate_fp"] = comp.comparison_fingerprint
        st.session_state["_ranking_rerun_memo"] = {"keep": "act_fail"}
        rec_act_fail = _install_fake_widgets(
            monkeypatch,
            button_clicks={"ranking_btn_activate_perf_mode": True},
            inputs={"ranking_perf_activate_ack": True},
        )
        rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)
        assert rec_act_fail["errors"]
        assert all(
            "TopSecret99" not in e and "postgresql://" not in e
            for e in rec_act_fail["errors"]
        )
        assert st.session_state["_ranking_rerun_memo"] == {"keep": "act_fail"}
        assert (
            asyncio.run(
                get_ranking_policy(
                    auth_context=mgr, seed_if_missing=False, session_factory=sf
                )
            ).use_scorecard_ranking_inputs
            is False
        )

        # 2. Policy & Scorecard settings save fails cleanly -> rolled back, sanitized, memo intact
        st.session_state["_ranking_rerun_memo"] = {"keep": "pol_fail"}
        rec_pol_fail = _install_fake_widgets(
            monkeypatch,
            button_clicks={"ranking_btn_save_perf_settings": True},
            inputs={"ranking_perf_driving_target": 444},
        )
        rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)
        assert rec_pol_fail["errors"]
        assert all(
            "TopSecret99" not in e and "postgresql://" not in e
            for e in rec_pol_fail["errors"]
        )
        assert st.session_state["_ranking_rerun_memo"] == {"keep": "pol_fail"}
        assert (
            asyncio.run(
                get_ranking_policy(
                    auth_context=mgr, seed_if_missing=False, session_factory=sf
                )
            ).driving_target_minutes
            == 390
        )

        # 3. Custom value save fails cleanly -> rolled back, sanitized, memo intact
        st.session_state["_ranking_rerun_memo"] = {"keep": "val_fail"}
        edited_mat = pd.DataFrame(
            [
                {
                    "Driver Name": "Alice",
                    "Shift": "Morning",
                    "Avail Days": 5,
                    "Min Wkly": 3,
                    "Max Wkly": 5,
                    "Hard Floor": 2,
                    "legacy_quality": 77.0,
                }
            ]
        )
        rec_val_fail = _install_fake_widgets(
            monkeypatch,
            button_clicks={"ranking_btn_save_matrix": True},
            edited_overrides={"ranking_driver_matrix_editor": edited_mat},
        )
        rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)
        assert rec_val_fail["errors"]
        assert all(
            "TopSecret99" not in e and "postgresql://" not in e
            for e in rec_val_fail["errors"]
        )
        assert st.session_state["_ranking_rerun_memo"] == {"keep": "val_fail"}
        vals_after = asyncio.run(
            list_driver_ranking_values(auth_context=mgr, session_factory=sf)
        )
        assert vals_after[("Alice", "legacy_quality")] == 20.0
    finally:
        asyncio.run(_set_trigger(False))

    # Activate cleanly without trigger, then re-enable trigger and verify Deactivation fails cleanly
    comp_ok = rt_mod._load_scorecard_comparison_action(
        drivers, auth_context=mgr, session_factory=sf
    )
    assert comp_ok is not None
    rt_mod._activate_scorecard_mode_action(
        drivers,
        reviewed_fingerprint=comp_ok.comparison_fingerprint,
        auth_context=mgr,
        session_factory=sf,
    )
    asyncio.run(_set_trigger(True))
    try:
        st.session_state["_ranking_rerun_memo"] = {"keep": "deact_fail"}
        rec_deact_fail = _install_fake_widgets(
            monkeypatch,
            button_clicks={"ranking_btn_return_legacy_mode": True},
        )
        rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)
        assert rec_deact_fail["errors"]
        assert all(
            "TopSecret99" not in e and "postgresql://" not in e
            for e in rec_deact_fail["errors"]
        )
        assert st.session_state["_ranking_rerun_memo"] == {"keep": "deact_fail"}
        assert (
            asyncio.run(
                get_ranking_policy(
                    auth_context=mgr, seed_if_missing=False, session_factory=sf
                )
            ).use_scorecard_ranking_inputs
            is True
        )
    finally:
        asyncio.run(_set_trigger(False))

    # 4. db_degraded=True disables mode buttons and refuses direct actions with memo intact
    st.session_state["db_read_error"] = True
    st.session_state["_ranking_rerun_memo"] = {"keep": "degraded_35b"}
    rec_deg = _install_fake_widgets(monkeypatch)
    rt_mod._render_rankings_tab(auth_context=mgr, session_factory=sf)
    assert all(b["disabled"] is True for b in rec_deg["buttons"])
    with pytest.raises(RuntimeError, match="degraded"):
        rt_mod._activate_scorecard_mode_action(
            drivers,
            reviewed_fingerprint=comp_ok.comparison_fingerprint,
            auth_context=mgr,
            session_factory=sf,
        )
    with pytest.raises(RuntimeError, match="degraded"):
        rt_mod._deactivate_scorecard_mode_action(
            drivers, auth_context=mgr, session_factory=sf
        )
    assert st.session_state["_ranking_rerun_memo"] == {"keep": "degraded_35b"}
    st.session_state["db_read_error"] = False


@pytest.mark.parametrize(
    "auth_ctx",
    [
        None,
        AuthContext.unauthenticated(),
        AuthContext.driver(passcode_version=1),
        AuthContext.driver(
            passcode_version=1,
            driver_name="Alice",
            driver_pin_verified=True,
            driver_pin_version=1,
        ),
    ],
)
def test_rankings_tab_mode_switch_rbac_zero_sql_and_logout_key_hygiene(
    async_db_engine: Any,
    auth_ctx: AuthContext | None,
) -> None:
    """All 35b loaders & mode-switch actions fail closed before any SQL and logout purges every 35b session key."""
    sf = _make_session_factory(async_db_engine)
    drivers = _make_drivers()
    sql_executed: list[str] = []

    def _record_sql(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        sql_executed.append(statement)

    event.listen(async_db_engine.sync_engine, "before_cursor_execute", _record_sql)
    try:
        with pytest.raises(AuthorizationError):
            rt_mod._load_scorecard_comparison_action(
                drivers, auth_context=auth_ctx, session_factory=sf
            )
        with pytest.raises(AuthorizationError):
            rt_mod._load_ranking_snapshots_action(
                auth_context=auth_ctx, session_factory=sf
            )
        with pytest.raises(AuthorizationError):
            rt_mod._activate_scorecard_mode_action(
                drivers,
                reviewed_fingerprint="a" * 64,
                auth_context=auth_ctx,
                session_factory=sf,
            )
        with pytest.raises(AuthorizationError):
            rt_mod._deactivate_scorecard_mode_action(
                drivers, auth_context=auth_ctx, session_factory=sf
            )
    finally:
        event.remove(async_db_engine.sync_engine, "before_cursor_execute", _record_sql)

    assert sql_executed == []

    for key in (
        "ranking_perf_activate_ack",
        "ranking_perf_activate_fp",
        "ranking_perf_activate_ack_reset_pending",
        "ranking_perf_stale_notice",
    ):
        st.session_state[key] = "private_state"
    st.session_state["authenticated_manager_email"] = "mgr@example.com"
    logout_manager(session_state=st.session_state)
    assert not any(str(k).startswith("ranking_") for k in st.session_state)


def test_rankings_tab_real_streamlit_apptest_mode_switch_consent_stale_reset_and_history(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Real Streamlit 1.68 AppTest exercises consent -> import stale reset -> activate -> deactivate -> history with zero exceptions."""
    from sqlalchemy.ext.asyncio import create_async_engine

    from src.database import Base

    monkeypatch.setattr(st, "session_state", _REAL_ST_SESSION_STATE)

    db_file = tmp_path / "apptest_mode_switch.db"
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"

    async def _setup() -> list[DriverProfile]:
        engine = create_async_engine(db_url, future=True)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            sf = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
            return await _seed_mode_comparison_db(
                sf,
                use_scorecard_ranking_inputs=False,
                driving_target_minutes=410,
                min_performance_shifts=3,
            )
        finally:
            await engine.dispose()

    seeded_drivers = asyncio.run(_setup())

    script = f"""
import asyncio
import streamlit as st
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from src.auth import AuthContext
from src.models import DriverProfile
from src.ui import rankings_tab as rt_mod

engine = create_async_engine({db_url!r}, future=True)
sf = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
rt_mod.run_async = lambda coro: asyncio.run(coro)

st.session_state["db_read_error"] = False
st.session_state["drivers"] = [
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
        hard_min_wkly=2,
        available_weekdays=[1, 2, 3, 4, 5],
    ),
    DriverProfile(
        name="Bob",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=5,
        min_wkly=4,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
        hard_min_wkly=2,
        available_weekdays=[1, 2, 3, 4, 5],
    ),
    DriverProfile(
        name="Cara",
        shift_type="Afternoon",
        status="Active",
        avail_days_per_wk=3,
        min_wkly=0,
        max_wkly=3,
        target_2wk=0,
        target_w1=0,
        target_w2=0,
        is_fill_in=True,
        hard_min_wkly=0,
        available_weekdays=[1, 2, 3],
    ),
]
rt_mod._render_rankings_tab(
    auth_context=AuthContext.manager("mgr@example.com", passcode_version=1),
    session_factory=sf,
)
asyncio.run(engine.dispose())
"""

    async def _read_policy_direct() -> RankingPolicyConfig:
        engine = create_async_engine(db_url, future=True)
        try:
            sf = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
            return await get_ranking_policy(
                auth_context=_mgr_ctx(), seed_if_missing=False, session_factory=sf
            )
        finally:
            await engine.dispose()

    async def _commit_concurrent_import() -> None:
        engine = create_async_engine(db_url, future=True)
        try:
            sf = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
            await _commit_real_shift_csv(
                sf,
                drivers=seeded_drivers,
                auth_context=_mgr_ctx(),
                driver_name="Alice",
                shift_date=get_hub_today() - timedelta(days=9),
                shift_id="SH-APPTEST-1",
            )
        finally:
            await engine.dispose()

    at = AppTest.from_string(script, default_timeout=20)
    at.run()
    assert not at.exception
    assert not at.error
    assert at.checkbox(key="ranking_perf_activate_ack").value is False
    assert at.button(key="ranking_btn_activate_perf_mode").disabled is True

    # Check consent box -> Activate button becomes enabled
    at.checkbox(key="ranking_perf_activate_ack").check().run()
    assert not at.exception
    assert at.checkbox(key="ranking_perf_activate_ack").value is True
    assert at.button(key="ranking_btn_activate_perf_mode").disabled is False

    # Commit a real Samsara import behind the scenes -> next rerun resets consent pre-widget and blocks stale activation
    asyncio.run(_commit_concurrent_import())
    at.button(key="ranking_btn_activate_perf_mode").click().run()
    assert not at.exception
    assert not at.error
    assert at.checkbox(key="ranking_perf_activate_ack").value is False
    assert at.button(key="ranking_btn_activate_perf_mode").disabled is True
    assert any("changed" in str(w.value).lower() for w in at.warning)
    assert asyncio.run(_read_policy_direct()).use_scorecard_ranking_inputs is False

    # Re-confirm consent on refreshed comparison and activate cleanly
    at.checkbox(key="ranking_perf_activate_ack").check().run()
    at.button(key="ranking_btn_activate_perf_mode").click().run()
    assert not at.exception
    assert not at.error
    assert asyncio.run(_read_policy_direct()).use_scorecard_ranking_inputs is True
    assert at.button(key="ranking_btn_return_legacy_mode").disabled is False

    # Return to legacy mode explicitly
    at.button(key="ranking_btn_return_legacy_mode").click().run()
    assert not at.exception
    assert not at.error
    pol_final = asyncio.run(_read_policy_direct())
    assert pol_final.use_scorecard_ranking_inputs is False
    assert pol_final.driving_target_minutes == 410
    assert at.checkbox(key="ranking_perf_activate_ack").value is False

    # Verify immutable snapshot history dataframe rendered with import, activation, and deactivation causes
    hist_frames = [
        df_el.value
        for df_el in at.dataframe
        if {"Event ID", "Cause", "Ranking Mode"}.issubset(df_el.value.columns)
    ]
    assert len(hist_frames) == 1
    causes_seen = set(hist_frames[0]["Cause"])
    assert {
        CAUSE_SAMSARA_IMPORT,
        CAUSE_MODE_ACTIVATION,
        CAUSE_MODE_DEACTIVATION,
    }.issubset(causes_seen)
