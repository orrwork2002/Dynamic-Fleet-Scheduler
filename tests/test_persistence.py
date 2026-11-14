"""Test Harness 3: Database Engine, Background Event Loop, Session Lifecycle & State Persistence."""

from __future__ import annotations

import asyncio
import threading
from unittest.mock import AsyncMock, MagicMock, patch

from packaging.requirements import Requirement
from packaging.version import Version
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
import streamlit as st

import src.database as db_mod
from src.database import (
    Base,
    get_background_event_loop,
    init_db,
)
from src.default_data import (
    build_control_panel_baseline_result,
    get_default_drivers,
    get_default_fleet,
)
import src.history_store as hs_mod
from src.history_store import (
    apply_historical_priority_boosts,
    archive_current_schedule,
    load_persistent_app_state,
    load_schedule_history,
    run_async,
    save_persistent_app_state,
)
from src.models import CycleDateConfig, SolverConfig, SystemConstraintParams
import src.schedule_manager as sm_mod
from tests.conftest import REPO_ROOT, AttrDict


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
    empty_state = await load_persistent_app_state(session=async_db_session)
    assert empty_state is None

    # 2. Prepare customized fleet, drivers, and baseline schedule result
    fleet = get_default_fleet()
    drivers = get_default_drivers()
    for d in drivers:
        if d.name == "Alex":
            d.unavailable_days = [1, 5]
            d.preferred_vehicles = ["731", "745"]

    sys_params = SystemConstraintParams()
    cycle_dates = CycleDateConfig()
    config = SolverConfig(freeze_before_day_idx=2)
    sched_res = build_control_panel_baseline_result(fleet, drivers, sys_params, cycle_dates, config)

    with patch.object(
        async_db_session, "commit", wraps=async_db_session.commit
    ) as spy_commit, patch.object(
        async_db_session, "flush", wraps=async_db_session.flush
    ) as spy_flush:
        await save_persistent_app_state(
            fleet=fleet,
            drivers=drivers,
            system_params=sys_params,
            cycle_dates=cycle_dates,
            config=config,
            schedule_result=sched_res,
            session=async_db_session,
        )
        # When an external session is provided, save_persistent_app_state must flush, NOT commit prematurely
        assert spy_flush.await_count >= 1
        assert spy_commit.await_count == 0

    await async_db_session.commit()

    loaded = await load_persistent_app_state(session=async_db_session)
    assert loaded is not None
    l_fleet, l_drivers, l_sys, l_dates, l_cfg, l_res = loaded
    assert len(l_fleet) == len(fleet)
    assert len(l_drivers) == len(drivers)
    assert l_cfg.freeze_before_day_idx == 2
    alex = next(d for d in l_drivers if d.name == "Alex")
    assert alex.unavailable_days == [1, 5]
    assert alex.preferred_vehicles == ["731", "745"]
    assert l_res.status == sched_res.status


@pytest.mark.asyncio
async def test_load_persistent_app_state_and_init_session_state_read_error_safety(
    fake_session_state: AttrDict,
) -> None:
    """Verifies read errors raise in `load_persistent_app_state` and never trigger destructive DB overwrites in `_init_session_state`."""
    broken_session = MagicMock()
    broken_session.execute = AsyncMock(side_effect=ConnectionError("Neon DB unreachable"))

    with pytest.raises(ConnectionError):
        await load_persistent_app_state(session=broken_session)

    assert await load_persistent_app_state(session=broken_session, raise_on_error=False) is None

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
        sm_mod._init_session_state()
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
        )
        # External session passed -> must not commit prematurely
        assert spy_commit.await_count == 0
        assert rec.cycle_label == "Cycle Nov 8 – Nov 21, 2026"

    await async_db_session.commit()

    history = await load_schedule_history(session=async_db_session)
    assert len(history) >= 2  # Seed record + newly archived record
    assert any(h.cycle_label == "Cycle Nov 8 – Nov 21, 2026" for h in history)

    seed_rec = next(h for h in history if h.record_id == "cycle-2026-10-11")
    boosted_drivers = apply_historical_priority_boosts(get_default_drivers(), seed_rec, all_records=history)
    casey = next(d for d in boosted_drivers if d.name == "Casey")
    assert casey.priority_boost is True


def test_requirements_txt_manifest_integrity() -> None:
    """Verifies `requirements.txt` contains no duplicate packages and specifies valid PyPI version floors."""
    req_lines = [
        line.strip()
        for line in (REPO_ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    parsed = [Requirement(line) for line in req_lines]
    names = [r.name.lower() for r in parsed]
    assert len(names) == len(set(names))
    assert names.count("pydantic") == 1

    req_map = {r.name.lower(): r for r in parsed}
    sa_ver = Version(list(req_map["sqlalchemy"].specifier)[0].version)
    assert Version("2.0.0") <= sa_ver < Version("2.1.0")
    asyncpg_ver = Version(list(req_map["asyncpg"].specifier)[0].version)
    assert Version("0.27.0") <= asyncpg_ver <= Version("0.30.0")
    greenlet_ver = Version(list(req_map["greenlet"].specifier)[0].version)
    assert Version("3.0.0") <= greenlet_ver <= Version("3.1.1")
