"""Test Harness 3: Database Engine, Background Event Loop, Session Lifecycle & State Persistence."""

from __future__ import annotations

import asyncio
import threading
import tomllib
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import streamlit as st
from packaging.requirements import Requirement
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

import src.database as db_mod
import src.schedule_manager as sm_mod
from src.auth import AuthContext, AuthorizationError
from src.database import (
    PRIMARY_ACTIVE_META_ID,
    ActiveScheduleMetadataORM,
    HistoricalCycleRecordORM,
    get_background_event_loop,
    init_db,
)
from src.default_data import (
    build_control_panel_baseline_result,
    get_default_drivers,
    get_default_fleet,
)
from src.history_store import (
    apply_historical_priority_boosts,
    archive_current_schedule,
    load_persistent_app_state,
    load_schedule_history,
    run_async,
    save_persistent_app_state,
)
from src.models import CycleDateConfig, SolverConfig, SystemConstraintParams
from tests.conftest import REPO_ROOT, AttrDict

_UNAUTH_CTX = AuthContext.unauthenticated()
_DRV_CTX = AuthContext.driver(
    passcode_version=1,
    driver_name="Alex",
    driver_pin_verified=True,
    driver_pin_version=1,
)
_MGR_CTX = AuthContext.manager("fleet.manager@example.com")


@pytest.mark.asyncio
async def test_init_db_executes_once_for_default_engine_and_runs_for_custom_engine(
    async_db_engine: AsyncEngine,
) -> None:
    """Verifies `init_db` guards default engine DDL with `_db_initialized` while allowing custom `target_engine`."""
    mock_conn = MagicMock()
    mock_conn.run_sync = AsyncMock()
    mock_ctx = MagicMock()
    mock_ctx.__aenter__ = AsyncMock(return_value=mock_conn)
    mock_ctx.__aexit__ = AsyncMock(return_value=None)

    fake_default_engine = MagicMock()
    fake_default_engine.begin.return_value = mock_ctx

    orig_flag = db_mod._db_initialized
    try:
        db_mod._db_initialized = False
        with patch.object(db_mod, "engine", fake_default_engine):
            await init_db()
            await init_db()
            await init_db()
            assert mock_conn.run_sync.await_count == 1
            assert db_mod._db_initialized is True

            # Custom target_engine still runs create_all when passed explicitly
            await init_db(target_engine=async_db_engine)
    finally:
        db_mod._db_initialized = orig_flag


def test_background_event_loop_and_run_async_single_loop_invariant() -> None:
    """Verifies `run_async` executes all coroutines on a single persistent background event loop thread."""
    loop1 = get_background_event_loop()
    loop2 = get_background_event_loop()
    assert loop1 is loop2
    assert loop1.is_running()

    async def _probe_loop_and_thread() -> tuple[int, int]:
        await asyncio.sleep(0.005)
        return id(asyncio.get_running_loop()), threading.get_ident()

    r1 = run_async(_probe_loop_and_thread())
    r2 = run_async(_probe_loop_and_thread())
    assert r1 == r2
    assert r1[0] == id(loop1)
    assert r1[1] != threading.get_ident()


@pytest.mark.asyncio
async def test_save_and_load_persistent_app_state_round_trip_and_session_boundaries(
    async_db_session: AsyncSession,
) -> None:
    """Verifies `save_persistent_app_state` and `load_persistent_app_state` round-trip and caller-owned session `flush()` discipline."""
    # 1. Empty database returns None without raising
    empty_state = await load_persistent_app_state(
        session=async_db_session, auth_context=_DRV_CTX
    )
    assert empty_state is None

    # 2. Prepare customized fleet, drivers, and baseline schedule result
    fleet = get_default_fleet()
    drivers = get_default_drivers()
    for d in drivers:
        if d.name == "Alex":
            d.unavailable_days = [1, 5]
            d.preferred_vehicles = ["102", "103"]

    sys_params = SystemConstraintParams()
    cycle_dates = CycleDateConfig()
    config = SolverConfig(freeze_before_day_idx=2)
    sched_res = build_control_panel_baseline_result(
        fleet, drivers, sys_params, cycle_dates, config
    )

    with (
        patch.object(
            async_db_session, "commit", wraps=async_db_session.commit
        ) as spy_commit,
        patch.object(
            async_db_session, "flush", wraps=async_db_session.flush
        ) as spy_flush,
    ):
        await save_persistent_app_state(
            fleet=fleet,
            drivers=drivers,
            system_params=sys_params,
            cycle_dates=cycle_dates,
            config=config,
            schedule_result=sched_res,
            session=async_db_session,
            auth_context=AuthContext.manager("fleet.manager@example.com"),
        )
        # When an external session is provided, save_persistent_app_state must flush, NOT commit prematurely
        assert spy_flush.await_count >= 1
        assert spy_commit.await_count == 0

    await async_db_session.commit()

    loaded = await load_persistent_app_state(
        session=async_db_session, auth_context=_DRV_CTX
    )
    assert loaded is not None
    l_fleet, l_drivers, _l_sys, _l_dates, l_cfg, l_res = loaded
    assert len(l_fleet) == len(fleet)
    assert len(l_drivers) == len(drivers)
    assert l_cfg.freeze_before_day_idx == 2
    alex = next(d for d in l_drivers if d.name == "Alex")
    assert alex.unavailable_days == [1, 5]
    assert alex.preferred_vehicles == ["102", "103"]
    assert l_res.status == sched_res.status


@pytest.mark.asyncio
async def test_load_persistent_app_state_and_init_session_state_read_error_safety(
    fake_session_state: AttrDict,
) -> None:
    """Verifies read errors raise in `load_persistent_app_state` and never trigger destructive DB overwrites in `_init_session_state`."""
    broken_session = MagicMock()
    broken_session.execute = AsyncMock(
        side_effect=ConnectionError("Neon DB unreachable")
    )

    with pytest.raises(ConnectionError):
        await load_persistent_app_state(session=broken_session, auth_context=_DRV_CTX)

    assert (
        await load_persistent_app_state(
            session=broken_session, raise_on_error=False, auth_context=_DRV_CTX
        )
        is None
    )

    # Simulate DB read failure during _init_session_state -> must NOT call save_persistent_app_state_sync
    with (
        patch.object(st, "session_state", fake_session_state),
        patch.object(
            sm_mod,
            "load_persistent_app_state_sync",
            side_effect=RuntimeError("Transient DB timeout"),
        ) as mock_load,
        patch.object(sm_mod, "save_persistent_app_state_sync") as mock_save,
        patch.object(sm_mod, "_refresh_session_cache_from_db") as mock_refresh,
    ):
        sm_mod._init_session_state(auth_context=_DRV_CTX)
        mock_load.assert_called_once()
        mock_save.assert_not_called()
        mock_refresh.assert_not_called()
        assert fake_session_state.get("db_read_error") is True
        assert fake_session_state.get("initialized_from_disk") is False
        assert "schedule_result" in fake_session_state


@pytest.mark.asyncio
async def test_archive_current_schedule_and_fairness_priority_boosts(
    async_db_session: AsyncSession,
) -> None:
    """Verifies `archive_current_schedule`, `load_schedule_history`, and `apply_historical_priority_boosts`."""
    fleet = get_default_fleet()
    drivers = get_default_drivers()
    res = build_control_panel_baseline_result(
        fleet, drivers, SystemConstraintParams(), CycleDateConfig(), SolverConfig()
    )

    with patch.object(
        async_db_session, "commit", wraps=async_db_session.commit
    ) as spy_commit:
        rec = await archive_current_schedule(
            result=res,
            cycle_label="Cycle Nov 8 – Nov 21, 2026",
            notes="Test archive",
            session=async_db_session,
            auth_context=AuthContext.manager("fleet.manager@example.com"),
        )
        # External session passed -> must not commit prematurely
        assert spy_commit.await_count == 0
        assert rec.cycle_label == "Cycle Nov 8 – Nov 21, 2026"

    await async_db_session.commit()

    history = await load_schedule_history(
        session=async_db_session, auth_context=_MGR_CTX
    )
    assert len(history) >= 2  # Seed record + newly archived record
    assert any(h.cycle_label == "Cycle Nov 8 – Nov 21, 2026" for h in history)

    seed_rec = next(h for h in history if h.record_id == "cycle-2026-10-11")
    boosted_drivers = apply_historical_priority_boosts(
        get_default_drivers(), seed_rec, all_records=history
    )
    casey = next(d for d in boosted_drivers if d.name == "Casey")
    assert casey.priority_boost is True


@pytest.mark.parametrize(
    ("role_label", "ctx", "allow_state", "allow_history"),
    [
        ("unauthenticated", _UNAUTH_CTX, False, False),
        ("driver", _DRV_CTX, True, False),
        ("manager", _MGR_CTX, True, True),
    ],
)
@pytest.mark.asyncio
async def test_history_and_state_loads_enforce_3_role_rbac(
    role_label: str,
    ctx: AuthContext,
    allow_state: bool,
    allow_history: bool,
    async_db_session: AsyncSession,
) -> None:
    """
    Verifies `load_persistent_app_state` requires passcode (even with `raise_on_error=False`)
    and `load_schedule_history` requires Manager (preventing unauthenticated seed writes).
    """
    from sqlalchemy import select

    if allow_state:
        assert (
            await load_persistent_app_state(
                session=async_db_session, raise_on_error=False, auth_context=ctx
            )
            is None
        )
    else:
        with pytest.raises(AuthorizationError):
            await load_persistent_app_state(
                session=async_db_session, raise_on_error=False, auth_context=ctx
            )

    if allow_history:
        rows = await load_schedule_history(session=async_db_session, auth_context=ctx)
        assert len(rows) >= 1
    else:
        with pytest.raises(AuthorizationError):
            await load_schedule_history(session=async_db_session, auth_context=ctx)
        # Denied caller must NOT have triggered the empty-table seed write
        seeded = (
            (await async_db_session.execute(select(HistoricalCycleRecordORM)))
            .scalars()
            .all()
        )
        assert seeded == [], f"{role_label} must not trigger archive seeding"


@pytest.mark.asyncio
async def test_archive_excludes_called_out_shifts_and_reload_preserves_called_out_entries(
    async_db_session: AsyncSession,
) -> None:
    """
    Verifies `H11`:
    1. `archive_current_schedule` excludes `"CALLED OUT (Morning)"` from `driver_shift_counts`
       via `is_worked_driver_lookup_entry()`.
    2. `load_persistent_app_state` merges called-out entries from `driver_lookup_serialized`
       even when `AssignmentRecordORM` is non-empty.
    """
    fleet = get_default_fleet()
    drivers = get_default_drivers()
    sys_params = SystemConstraintParams()
    cycle_dates = CycleDateConfig()
    config = SolverConfig()
    res = build_control_panel_baseline_result(
        fleet, drivers, sys_params, cycle_dates, config
    )

    # Set Alex to work day 0 and be called out on day 1; clear all other days for Alex
    alex_days = [t for (d, t) in list(res.driver_lookup.keys()) if d == "Alex"]
    for t in alex_days:
        res.driver_lookup[("Alex", t)] = ("OFF", "—")
    res.driver_lookup[("Alex", 0)] = ("Morning", "102")
    res.driver_lookup[("Alex", 1)] = ("CALLED OUT (Morning)", "102")
    res.grid_lookup[(1, "102", "Morning")] = "CALLED OUT: Alex"
    res.assignments = [
        a for a in res.assignments if not (a.driver == "Alex" and a.day_idx == 1)
    ]

    # 1. Archive must count only 1 worked shift for Alex (excluding called-out day 1)
    rec = await archive_current_schedule(
        result=res,
        cycle_label="Callout Equity Check",
        session=async_db_session,
        auth_context=_MGR_CTX,
    )
    assert rec.driver_shift_counts["Alex"] == 1

    # 2. Save primary state with non-empty assignments + called-out driver_lookup_serialized
    await save_persistent_app_state(
        fleet=fleet,
        drivers=drivers,
        system_params=sys_params,
        cycle_dates=cycle_dates,
        config=config,
        schedule_result=res,
        session=async_db_session,
        auth_context=_MGR_CTX,
    )
    await async_db_session.commit()

    meta1 = await async_db_session.get(
        ActiveScheduleMetadataORM, PRIMARY_ACTIVE_META_ID
    )
    assert meta1 is not None
    assert meta1.driver_lookup_serialized["Alex|1"] == ["CALLED OUT (Morning)", "102"]

    loaded = await load_persistent_app_state(
        session=async_db_session, auth_context=_DRV_CTX
    )
    assert loaded is not None
    _, _, _, _, _, reloaded_res = loaded
    assert len(reloaded_res.assignments) > 0
    assert reloaded_res.driver_lookup[("Alex", 1)] == ("CALLED OUT (Morning)", "102")


def test_requirements_txt_manifest_integrity() -> None:
    """Verifies `requirements.txt` and `pyproject.toml` runtime dependencies have valid syntax, no duplicates, and exact parity."""
    req_lines = [
        line.strip()
        for line in (REPO_ROOT / "requirements.txt")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    req_parsed = [Requirement(line) for line in req_lines]
    req_names = [r.name.lower() for r in req_parsed]
    assert len(req_names) == len(set(req_names))

    pyproject_data = tomllib.loads(
        (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    )
    pyproject_deps = pyproject_data["project"]["dependencies"]
    py_parsed = [Requirement(dep) for dep in pyproject_deps]
    py_names = [r.name.lower() for r in py_parsed]
    assert len(py_names) == len(set(py_names))

    def _normalize(reqs: list[Requirement]) -> dict[str, tuple[tuple[str, ...], str]]:
        return {
            r.name.lower(): (
                tuple(sorted(e.lower() for e in r.extras)),
                str(r.specifier),
            )
            for r in reqs
        }

    assert _normalize(req_parsed) == _normalize(py_parsed)
    assert "pytest" not in req_names
    assert "pyinstaller" not in req_names
    assert "python-dotenv" in req_names
    assert "alembic" in req_names
