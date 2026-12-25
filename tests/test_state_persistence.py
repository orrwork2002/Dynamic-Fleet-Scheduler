"""Test Harness 7: Non-Blocking CP-SAT Persistence, Atomic Transactions, RBAC & Stacked Block Dates."""

from __future__ import annotations

import asyncio
import json
import threading
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
import streamlit as st
from ortools.sat.python import cp_model
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

import src.schedule_manager as sm_mod
import src.state_persistence as sp_mod
from src.auth import AuthContext, AuthorizationError
from src.auth_store import (
    CLEARED_DRIVER_PIN_HASH,
    get_driver_pin_status,
    set_driver_pin_if_unset,
    verify_driver_pin,
)
from src.database import (
    ARCHIVE_SNAPSHOTS_META_ID,
    DRAFT_SANDBOX_META_ID,
    EMAIL_SETTINGS_META_ID,
    PAYLOAD_JSON_KEY,
    PRIMARY_ACTIVE_META_ID,
    STACKED_BLOCKS_META_ID,
    ActiveScheduleMetadataORM,
    AssignmentRecordORM,
    CycleDateConfigORM,
    DriverPinORM,
    DriverProfileORM,
    HistoricalCycleRecordORM,
    SystemConstraintParamsORM,
    VehicleSpecORM,
)
from src.default_data import (
    build_control_panel_baseline_result,
    get_default_drivers,
    get_default_fleet,
)
from src.models import (
    OPEN_SHIFT_LABEL,
    AssignmentRecord,
    CycleDateConfig,
    DriverProfile,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
)
from src.serialization import _serialize_schedule_result
from tests.conftest import AttrDict, install_thread_isolated_session_state

_MGR_CTX = AuthContext.manager("fleet.manager@example.com")
_DRV_CTX = AuthContext.driver(
    passcode_version=1,
    driver_name="Alex",
    driver_pin_verified=True,
    driver_pin_version=1,
)
_UNAUTH_CTX = AuthContext.unauthenticated()


def _make_small_bundle(
    week1_start: date = date(2026, 10, 25),
    cycle_length_days: int = 14,
) -> tuple[
    list[VehicleSpec],
    list[DriverProfile],
    SystemConstraintParams,
    CycleDateConfig,
    SolverConfig,
    ScheduleResult,
]:
    fleet = [
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=1),
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=2),
    ]
    drivers = [
        DriverProfile(
            name="Alex",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            two_person_qualified=True,
        ),
        DriverProfile(
            name="Taylor",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            two_person_qualified=False,
        ),
    ]
    sys_params = SystemConstraintParams(
        total_driver_headcount=2,
        morning_drivers_headcount=1,
        afternoon_drivers_headcount=1,
    )
    cycle_dates = CycleDateConfig(
        week1_start=week1_start, cycle_length_days=cycle_length_days
    )
    config = SolverConfig()
    res = ScheduleResult(
        status="OPTIMAL",
        objective_value=10.0,
        solve_time_seconds=0.1,
        fleet=fleet,
        system_params=sys_params,
        cycle_dates=cycle_dates,
        driver_profiles=drivers,
        assignments=[
            AssignmentRecord(
                day_idx=3,
                week_num=1,
                day_label="Wed 28th",
                calendar_date=(week1_start + timedelta(days=3)).isoformat(),
                vehicle="102",
                shift="Morning",
                driver="Alex",
            )
        ],
        grid_lookup={(3, "102", "Morning"): "Alex"},
        driver_lookup={("Alex", 3): ("Morning", "102")},
        config=config,
    )
    return fleet, drivers, sys_params, cycle_dates, config, res


# ==============================================================================
# 1. ROLE-BASED ACCESS CONTROL MATRIX (UNAUTHENTICATED, DRIVER, DISPATCH MANAGER)
# ==============================================================================


@pytest.mark.parametrize(
    ("role_label", "ctx", "expected_allowed"),
    [
        ("unauthenticated", _UNAUTH_CTX, False),
        ("driver", _DRV_CTX, False),
        ("manager", _MGR_CTX, True),
    ],
)
@pytest.mark.asyncio
async def test_state_persistence_mutations_role_matrix(
    role_label: str,
    ctx: AuthContext,
    expected_allowed: bool,
    async_db_engine: AsyncEngine,
    fake_session_state: AttrDict,
) -> None:
    """Allowed + denied role checks for all privileged `src/state_persistence.py` writes."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    @asynccontextmanager
    async def _db_ctx():
        async with session_factory() as sess:
            yield sess

    fleet, drivers, sys_params, cycle_dates, config, res = _make_small_bundle()
    new_drv = DriverProfile(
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

    async with session_factory() as seed_sess:
        seed_sess.add(SystemConstraintParamsORM.from_domain(sys_params, row_id=1))
        seed_sess.add(CycleDateConfigORM.from_domain(cycle_dates, row_id=1))
        seed_sess.add(VehicleSpecORM.from_domain(fleet[0], display_order=0))
        await seed_sess.flush()
        seed_sess.add(
            HistoricalCycleRecordORM(
                record_id="hist-allow-1",
                cycle_label="Seed Cycle",
                saved_at=datetime.now(UTC).isoformat(),
                driver_shift_counts={},
                driver_targets={},
                grid_lookup_serialized={},
                notes="",
            )
        )
        await seed_sess.commit()

    fake_session_state.update(
        fleet=fleet,
        drivers=drivers,
        system_params=sys_params,
        cycle_dates=cycle_dates,
        config=config,
        schedule_result=res,
        custom_driver_emails={"Alex": "alex@example.com"},
        persisted_smtp_config={},
        email_dispatch_log=[],
    )

    with (
        patch.object(st, "session_state", fake_session_state),
        patch.object(sp_mod, "init_db", AsyncMock()),
        patch.object(sp_mod, "get_db_session", _db_ctx),
    ):
        if expected_allowed:
            await sp_mod._save_email_settings_and_log_to_db(
                custom_emails={"Alex": "alex@fleet.example"},
                auth_context=ctx,
            )
            await sp_mod._save_draft_bundle_to_db(
                {"block_label": "Draft A"}, auth_context=ctx
            )
            await sp_mod._save_stacked_blocks_to_db([], auth_context=ctx)
            await sp_mod._save_archive_snapshot_to_db(
                "hist-allow-1", res, "Seed Cycle", "Snapshot", auth_context=ctx
            )
            await sp_mod._add_new_driver_to_roster_db(
                new_drv, "jordan@fleet.example", auth_context=ctx
            )
            vacated = await sp_mod._remove_driver_from_roster_db(
                "Jordan", auth_context=ctx
            )
            assert vacated == 0
            await sp_mod._persist_and_sync_state_async(
                re_solve=False,
                anchor_ref=False,
                target_fleet=fleet,
                target_drivers=drivers,
                target_sys_params=sys_params,
                target_cycle_dates=cycle_dates,
                target_config=config,
                updated_crew_sizes={"102": 1, "101": 2},
                updated_driver_qual={"Alex": True, "Taylor": False},
                auth_context=ctx,
            )
        else:
            with pytest.raises(AuthorizationError):
                await sp_mod._save_email_settings_and_log_to_db(
                    custom_emails={"Alex": "tampered@example.com"}, auth_context=ctx
                )
            with pytest.raises(AuthorizationError):
                await sp_mod._save_draft_bundle_to_db(
                    {"block_label": "Tampered"}, auth_context=ctx
                )
            with pytest.raises(AuthorizationError):
                await sp_mod._save_stacked_blocks_to_db([], auth_context=ctx)
            with pytest.raises(AuthorizationError):
                await sp_mod._save_archive_snapshot_to_db(
                    "hist-allow-1", res, "Tampered", "", auth_context=ctx
                )
            with pytest.raises(AuthorizationError):
                await sp_mod._add_new_driver_to_roster_db(
                    new_drv, "j@example.com", auth_context=ctx
                )
            with pytest.raises(AuthorizationError):
                await sp_mod._remove_driver_from_roster_db("Alex", auth_context=ctx)
            with pytest.raises(AuthorizationError):
                sp_mod._persist_and_sync_state(re_solve=False, auth_context=ctx)
            with pytest.raises(AuthorizationError):
                await sp_mod._persist_and_sync_state_async(
                    re_solve=False,
                    anchor_ref=False,
                    target_fleet=fleet,
                    target_drivers=drivers,
                    target_sys_params=sys_params,
                    target_cycle_dates=cycle_dates,
                    target_config=config,
                    updated_crew_sizes={"102": 1},
                    updated_driver_qual={"Alex": True},
                    auth_context=ctx,
                )


# ==============================================================================
# 2. CP-SAT OFF EVENT LOOP & OUTSIDE OPEN DB TRANSACTION + SINGLE ATOMIC COMMIT
# ==============================================================================


@pytest.mark.asyncio
async def test_persist_and_sync_runs_cpsat_off_loop_outside_db_session_and_commits_once(
    async_db_engine: AsyncEngine,
    fake_session_state: AttrDict,
) -> None:
    """
    Verifies `_persist_and_sync_state_async(re_solve=True)`:
    1. Executes `FleetScheduleSolver.solve()` in a worker thread (`asyncio.to_thread`).
    2. Holds ZERO open DB sessions while `solver.solve()` executes.
    3. Consolidates all ORM + crew/email settings (`id=5`) + active schedule writes into 1 commit.
    """
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    active_sessions = 0
    commit_count = 0
    solve_observations: list[dict[str, object]] = []
    loop_thread_id = threading.get_ident()

    @asynccontextmanager
    async def _tracked_db_session():
        nonlocal active_sessions, commit_count
        active_sessions += 1
        try:
            async with session_factory() as sess:
                orig_commit = sess.commit

                async def _counted_commit() -> None:
                    nonlocal commit_count
                    commit_count += 1
                    await orig_commit()

                sess.commit = _counted_commit  # type: ignore[method-assign]
                yield sess
        finally:
            active_sessions -= 1

    fleet, drivers, sys_params, cycle_dates, config, expected_res = _make_small_bundle()
    fake_session_state.update(
        custom_driver_emails={"Alex": "alex@example.com"},
        persisted_smtp_config={},
        email_dispatch_log=[],
    )

    def _fake_solve(self, anchor_to_reference: bool = False) -> ScheduleResult:
        solve_observations.append(
            {
                "active_sessions": active_sessions,
                "thread_id": threading.get_ident(),
                "anchor": anchor_to_reference,
            }
        )
        return expected_res

    with (
        patch.object(st, "session_state", fake_session_state),
        patch.object(sp_mod, "init_db", AsyncMock()),
        patch.object(sp_mod, "get_db_session", _tracked_db_session),
        patch.object(sp_mod.FleetScheduleSolver, "solve", _fake_solve),
    ):
        result = await sp_mod._persist_and_sync_state_async(
            re_solve=True,
            anchor_ref=True,
            target_fleet=fleet,
            target_drivers=drivers,
            target_sys_params=sys_params,
            target_cycle_dates=cycle_dates,
            target_config=config,
            updated_crew_sizes={"102": 1, "101": 2},
            updated_driver_qual={"Alex": True, "Taylor": False},
            auth_context=_MGR_CTX,
        )

    assert result is expected_res
    assert len(solve_observations) == 1
    assert solve_observations[0]["active_sessions"] == 0
    assert solve_observations[0]["thread_id"] != loop_thread_id
    assert solve_observations[0]["anchor"] is True
    assert commit_count == 1

    async with session_factory() as verify_sess:
        meta1 = await verify_sess.get(ActiveScheduleMetadataORM, PRIMARY_ACTIVE_META_ID)
        meta5 = await verify_sess.get(ActiveScheduleMetadataORM, EMAIL_SETTINGS_META_ID)
        assigns = (
            (await verify_sess.execute(select(AssignmentRecordORM))).scalars().all()
        )
        assert meta1 is not None
        assert meta5 is not None
        assert len(assigns) == 1
        assert assigns[0].driver == "Alex"
        decoded5 = json.loads(meta5.grid_lookup_serialized[PAYLOAD_JSON_KEY])
        assert decoded5["vehicle_crew_sizes"] == {"102": 1, "101": 2}


# ==============================================================================
# 3. ATOMIC ROLLBACK ON FAILURE & STALE / DELETED TARGET REFUSALS
# ==============================================================================


@pytest.mark.asyncio
async def test_add_driver_rolls_back_atomically_if_settings_upsert_fails(
    async_db_engine: AsyncEngine,
    fake_session_state: AttrDict,
) -> None:
    """Verifies mid-transaction failure in `_add_new_driver_to_roster_db` leaves zero partial DB state."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    @asynccontextmanager
    async def _db_ctx():
        async with session_factory() as sess:
            yield sess

    async with session_factory() as seed_sess:
        seed_sess.add(
            SystemConstraintParamsORM.from_domain(
                SystemConstraintParams(
                    total_driver_headcount=0, morning_drivers_headcount=0
                ),
                row_id=1,
            )
        )
        seed_sess.add(
            CycleDateConfigORM(
                id=1, week1_start=date(2026, 10, 25), cycle_length_days=14
            )
        )
        await seed_sess.commit()

    new_drv = DriverProfile(
        name="RollbackDriver",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=5,
        min_wkly=3,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
    )

    with (
        patch.object(st, "session_state", fake_session_state),
        patch.object(sp_mod, "init_db", AsyncMock()),
        patch.object(sp_mod, "get_db_session", _db_ctx),
        patch.object(
            sp_mod,
            "_upsert_email_settings_in_session",
            AsyncMock(side_effect=RuntimeError("simulated DB failure on id=5")),
        ),
        pytest.raises(RuntimeError, match="simulated DB failure"),
    ):
        await sp_mod._add_new_driver_to_roster_db(
            new_drv, "rb@example.com", auth_context=_MGR_CTX
        )

    async with session_factory() as verify_sess:
        assert await verify_sess.get(DriverProfileORM, "RollbackDriver") is None
        sp_row = await verify_sess.get(SystemConstraintParamsORM, 1)
        assert sp_row is not None
        assert sp_row.total_driver_headcount == 0


@pytest.mark.asyncio
async def test_stale_version_and_missing_target_refusals(
    async_db_session: AsyncSession,
    fake_session_state: AttrDict,
) -> None:
    """Verifies stale `expected_saved_at` raises `ValueError` and missing/deleted targets raise `LookupError`."""
    _, _, _, _, _, res = _make_small_bundle()

    with patch.object(st, "session_state", fake_session_state):
        # 1. Deleting nonexistent driver raises LookupError
        with pytest.raises(LookupError, match="not found"):
            await sp_mod._remove_driver_from_roster_db(
                "MissingDriver", session=async_db_session, auth_context=_MGR_CTX
            )

        # 2. Saving archive snapshot for deleted/nonexistent HistoricalCycleRecord raises LookupError
        with pytest.raises(LookupError, match="not found or has been deleted"):
            await sp_mod._save_archive_snapshot_to_db(
                "deleted-cycle-id",
                res,
                "Missing",
                "",
                session=async_db_session,
                auth_context=_MGR_CTX,
            )

        # 3. Updating draft with expected_saved_at when row is absent raises LookupError
        with pytest.raises(LookupError, match="not found or has been deleted"):
            await sp_mod._save_draft_bundle_to_db(
                {"block_label": "Draft"},
                session=async_db_session,
                auth_context=_MGR_CTX,
                expected_saved_at=datetime(2026, 10, 25, 12, 0, tzinfo=UTC),
            )

        # 4. Create draft row, then attempt overwrite with stale expected_saved_at -> ValueError
        await sp_mod._save_draft_bundle_to_db(
            {"block_label": "Draft V1"},
            session=async_db_session,
            auth_context=_MGR_CTX,
        )
        await async_db_session.commit()

        draft_row = await async_db_session.get(
            ActiveScheduleMetadataORM, DRAFT_SANDBOX_META_ID
        )
        assert draft_row is not None
        stale_ts = sp_mod._normalize_utc_dt(draft_row.saved_at)
        assert stale_ts is not None
        stale_ts = stale_ts - timedelta(seconds=30)

        with pytest.raises(ValueError, match="Stale metadata version"):
            await sp_mod._save_draft_bundle_to_db(
                {"block_label": "Draft V2"},
                session=async_db_session,
                auth_context=_MGR_CTX,
                expected_saved_at=stale_ts,
            )

        # 5. Matching expected_saved_at succeeds
        await sp_mod._save_draft_bundle_to_db(
            {"block_label": "Draft V2"},
            session=async_db_session,
            auth_context=_MGR_CTX,
            expected_saved_at=draft_row.saved_at,
        )
        await async_db_session.commit()


# ==============================================================================
# 4. RE_SOLVE=FALSE LOOKUP SYNC, DYNAMIC CYCLE LENGTH & UTC TIMESTAMPS
# ==============================================================================


@pytest.mark.asyncio
async def test_resolve_false_rebuilds_driver_lookup_dynamic_cycle_length_and_utc_timestamps(
    async_db_engine: AsyncEngine,
    fake_session_state: AttrDict,
) -> None:
    """
    Verifies:
    1. `re_solve=False` rebuilds `driver_lookup_serialized` when a van is grounded (clearing the
       grounded driver's day to `["OFF", "—"]` while preserving called-out entries on other days).
    2. `_add_new_driver_to_roster_db` honors `CycleDateConfigORM.cycle_length_days` (e.g. 21 days)
       instead of hardcoding `range(14)`.
    3. All timestamp writes use UTC-aware `datetime` values.
    """
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    @asynccontextmanager
    async def _db_ctx():
        async with session_factory() as sess:
            yield sess

    fleet, drivers, sys_params, cycle_dates_21, config, _ = _make_small_bundle(
        week1_start=date(2026, 10, 25), cycle_length_days=21
    )

    # Seed primary metadata with Alex working day 3 on Van 102 and called out on day 2
    async with session_factory() as seed_sess:
        seed_sess.add(SystemConstraintParamsORM.from_domain(sys_params, row_id=1))
        seed_sess.add(CycleDateConfigORM.from_domain(cycle_dates_21, row_id=1))
        for idx, v in enumerate(fleet):
            seed_sess.add(VehicleSpecORM.from_domain(v, display_order=idx))
        await seed_sess.flush()
        for idx, d in enumerate(drivers):
            seed_sess.add(
                DriverProfileORM.from_domain(
                    d, roster_order=idx, valid_vehicle_ids={"102", "101"}
                )
            )
        await seed_sess.flush()
        seed_sess.add(
            AssignmentRecordORM(
                day_idx=3,
                week_num=1,
                day_label="Wed 28th",
                calendar_date="2026-10-28",
                vehicle="102",
                shift="Morning",
                driver="Alex",
            )
        )
        seed_sess.add(
            ActiveScheduleMetadataORM(
                id=PRIMARY_ACTIVE_META_ID,
                status="OPTIMAL",
                objective_value=0.0,
                solve_time_seconds=0.0,
                grid_lookup_serialized={
                    "2|102|Morning": "CALLED OUT: Alex",
                    "3|102|Morning": "Alex",
                },
                driver_lookup_serialized={
                    "Alex|2": ["CALLED OUT (Morning)", "102"],
                    "Alex|3": ["Morning", "102"],
                },
                saved_at=datetime.now(UTC),
            )
        )
        await seed_sess.commit()

    fake_session_state.update(
        custom_driver_emails={"Alex": "alex@example.com"},
        persisted_smtp_config={},
        email_dispatch_log=[],
    )

    # Dynamic 21-day cycle check on _add_new_driver_to_roster_db
    extra_drv = DriverProfile(
        name="Morgan",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=5,
        min_wkly=3,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
    )
    observed_datetimes: list[datetime] = []
    orig_save_meta = sp_mod._save_json_meta_row

    async def _capture_save_meta(*args, **kwargs):
        ts = await orig_save_meta(*args, **kwargs)
        observed_datetimes.append(ts)
        return ts

    with (
        patch.object(st, "session_state", fake_session_state),
        patch.object(sp_mod, "init_db", AsyncMock()),
        patch.object(sp_mod, "get_db_session", _db_ctx),
        patch.object(sp_mod, "_save_json_meta_row", side_effect=_capture_save_meta),
    ):
        await sp_mod._add_new_driver_to_roster_db(
            extra_drv, "morgan@example.com", auth_context=_MGR_CTX
        )

        async with session_factory() as check_sess:
            meta1 = await check_sess.get(
                ActiveScheduleMetadataORM, PRIMARY_ACTIVE_META_ID
            )
            assert meta1 is not None
            assert "Morgan|0" in meta1.driver_lookup_serialized
            assert "Morgan|20" in meta1.driver_lookup_serialized
            assert "Morgan|21" not in meta1.driver_lookup_serialized

        # Now ground Van 102 from day 3 onward with re_solve=False and verify driver_lookup_serialized syncs!
        grounded_fleet = [
            VehicleSpec(
                vehicle_id="102",
                status="Grounded",
                shifts_per_day=2,
                crew_size=1,
                grounded_from_day_idx=3,
            ),
            fleet[1],
        ]
        await sp_mod._persist_and_sync_state_async(
            re_solve=False,
            anchor_ref=False,
            target_fleet=grounded_fleet,
            target_drivers=[*drivers, extra_drv],
            target_sys_params=sys_params,
            target_cycle_dates=cycle_dates_21,
            target_config=config,
            updated_crew_sizes={"102": 1, "101": 2},
            updated_driver_qual={"Alex": True, "Taylor": False, "Morgan": False},
            auth_context=_MGR_CTX,
        )

    assert observed_datetimes and all(ts.tzinfo == UTC for ts in observed_datetimes)

    async with session_factory() as verify_sess:
        meta1 = await verify_sess.get(ActiveScheduleMetadataORM, PRIMARY_ACTIVE_META_ID)
        assert meta1 is not None
        assert meta1.grid_lookup_serialized.get("3|102|Morning") == "GROUNDED"
        assert meta1.driver_lookup_serialized.get("Alex|3") == ["OFF", "—"]
        # Called-out status on day 2 must be preserved during rebuild
        assert meta1.driver_lookup_serialized.get("Alex|2") == [
            "CALLED OUT (Morning)",
            "102",
        ]
        # Dynamic 21-day horizon preserved across rebuild
        assert "Alex|20" in meta1.driver_lookup_serialized
        # Grounded assignment deleted
        assigns = (
            (await verify_sess.execute(select(AssignmentRecordORM))).scalars().all()
        )
        assert assigns == []


# ==============================================================================
# 5. STACKED BLOCK ORIGINAL `week1_start` PRESERVATION & OPT-IN SHIFT
# ==============================================================================


@pytest.mark.asyncio
async def test_stacked_block_preserves_original_week1_start_by_default_and_supports_opt_in_shift(
    async_db_engine: AsyncEngine,
    fake_session_state: AttrDict,
) -> None:
    """
    Verifies `_add_or_update_stacked_schedule_block`:
    1. Preserves original `week1_start` by default when updating an existing stacked block date
       (no silent `+14d` shift).
    2. Preserves original `week1_start` when matching primary date (updates primary cleanly).
    3. Shifts `+cycle_length_days` only when `shift_on_date_collision=True` is explicitly passed.
    """
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    @asynccontextmanager
    async def _db_ctx():
        async with session_factory() as sess:
            yield sess

    fleet = get_default_fleet()
    drivers = get_default_drivers()
    sys_params = SystemConstraintParams()
    cfg = SolverConfig()

    primary_cd = CycleDateConfig(week1_start=date(2026, 10, 25))
    primary_res = build_control_panel_baseline_result(
        fleet, drivers, sys_params, primary_cd, cfg
    )

    stacked_cd = CycleDateConfig(week1_start=date(2026, 11, 8))
    stacked_res_v1 = build_control_panel_baseline_result(
        fleet, drivers, sys_params, stacked_cd, cfg
    )
    stacked_res_v2 = build_control_panel_baseline_result(
        fleet, drivers, sys_params, stacked_cd, cfg
    )
    stacked_res_v2.status = "UPDATED STACKED V2"

    serialized_v1 = _serialize_schedule_result(
        stacked_res_v1, block_label="Cycle: Nov 08 – Nov 21"
    )
    async with session_factory() as seed_sess:
        seed_sess.add(
            ActiveScheduleMetadataORM(
                id=STACKED_BLOCKS_META_ID,
                status="STACKED_BLOCKS (1)",
                grid_lookup_serialized={
                    PAYLOAD_JSON_KEY: json.dumps({"blocks": [serialized_v1]})
                },
                driver_lookup_serialized={},
                saved_at=datetime.now(UTC),
            )
        )
        await seed_sess.commit()

    fake_session_state.update(
        fleet=fleet,
        drivers=drivers,
        schedule_result=primary_res,
        stacked_blocks_raw=[serialized_v1],
    )

    pending_coros: list[object] = []

    def _run_sync_inline(coro):
        pending_coros.append(coro)
        return []

    # Helper to execute _add_or_update_stacked_schedule_block using real DB coroutine execution
    async def _call_stack(block_res: ScheduleResult, **kwargs) -> ScheduleResult:
        pending_coros.clear()
        with (
            patch.object(st, "session_state", fake_session_state),
            patch.object(sm_mod, "init_db", AsyncMock()),
            patch.object(sm_mod, "get_db_session", _db_ctx),
            patch.object(sm_mod, "run_async", side_effect=_run_sync_inline),
            patch.object(sm_mod, "_refresh_session_cache_from_db"),
            patch.object(
                sm_mod, "_activate_schedule_result_as_primary"
            ) as mock_activate,
        ):
            out = sm_mod._add_or_update_stacked_schedule_block(
                block_res, auth_context=_MGR_CTX, **kwargs
            )
            if pending_coros:
                updated_blocks = await pending_coros[0]  # type: ignore[misc]
                fake_session_state.stacked_blocks_raw = updated_blocks
            out._mock_activate_called = mock_activate.called  # type: ignore[attr-defined]
            return out

    # 1. Default call with matching stacked block date (2026-11-08) -> preserves 2026-11-08, updates in place
    out_preserved = await _call_stack(stacked_res_v2, notes="Updated in place")
    assert out_preserved.cycle_dates.week1_start == date(2026, 11, 8)
    assert len(fake_session_state.stacked_blocks_raw) == 1
    assert fake_session_state.stacked_blocks_raw[0]["block_id"] == "2026-11-08"
    assert fake_session_state.stacked_blocks_raw[0]["status"] == "UPDATED STACKED V2"

    # 2. Default call with matching primary date (2026-10-25) -> refused by centralized overlap guard (B5)
    with pytest.raises(ValueError, match="overlaps the live Primary Active"):
        await _call_stack(primary_res)

    # 3. Explicit opt-in `shift_on_date_collision=True` -> shifts 2026-11-08 to 2026-11-22
    out_shifted = await _call_stack(stacked_res_v1, shift_on_date_collision=True)
    assert out_shifted.cycle_dates.week1_start == date(2026, 11, 22)
    block_ids = [b["block_id"] for b in fake_session_state.stacked_blocks_raw]
    assert block_ids == ["2026-11-08", "2026-11-22"]


@pytest.mark.asyncio
async def test_remove_driver_preserves_shifts_revokes_pin_and_updates_settings_in_single_transaction(
    async_db_engine: AsyncEngine,
    fake_session_state: AttrDict,
) -> None:
    """
    Verifies `_remove_driver_from_roster_db` removes the driver from `driver_profiles`,
    preserves live assignments/grid/driver_lookup intact, bumps `driver_pins.pin_version`
    with `CLEARED_DRIVER_PIN_HASH`, and removes `id=5` email/qual entries in 1 commit.
    """
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    commit_count = 0

    @asynccontextmanager
    async def _tracked_db_ctx():
        nonlocal commit_count
        async with session_factory() as sess:
            orig_commit = sess.commit

            async def _counted_commit() -> None:
                nonlocal commit_count
                commit_count += 1
                await orig_commit()

            sess.commit = _counted_commit  # type: ignore[method-assign]
            yield sess

    fleet, drivers, sys_params, cycle_dates, _, _ = _make_small_bundle()
    async with session_factory() as seed_sess:
        seed_sess.add(SystemConstraintParamsORM.from_domain(sys_params, row_id=1))
        seed_sess.add(CycleDateConfigORM.from_domain(cycle_dates, row_id=1))
        seed_sess.add(VehicleSpecORM.from_domain(fleet[0], display_order=0))
        await seed_sess.flush()
        seed_sess.add(
            DriverProfileORM.from_domain(
                drivers[0], roster_order=0, valid_vehicle_ids={"102"}
            )
        )
        await seed_sess.flush()
        await set_driver_pin_if_unset("Alex", "4829", session=seed_sess)
        seed_sess.add(
            AssignmentRecordORM(
                day_idx=3,
                week_num=1,
                day_label="Wed 28th",
                calendar_date="2026-10-28",
                vehicle="102",
                shift="Morning",
                driver="Alex",
            )
        )
        seed_sess.add(
            ActiveScheduleMetadataORM(
                id=PRIMARY_ACTIVE_META_ID,
                status="OPTIMAL",
                grid_lookup_serialized={"3|102|Morning": "Alex"},
                driver_lookup_serialized={"Alex|3": ["Morning", "102"]},
                saved_at=datetime.now(UTC),
            )
        )
        seed_sess.add(
            ActiveScheduleMetadataORM(
                id=EMAIL_SETTINGS_META_ID,
                status="SETTINGS",
                grid_lookup_serialized={
                    PAYLOAD_JSON_KEY: json.dumps(
                        {
                            "custom_driver_emails": {"Alex": "alex@example.com"},
                            "smtp_config": {},
                            "email_dispatch_log": [],
                            "vehicle_crew_sizes": {"102": 1},
                            "driver_two_person_qualified": {"Alex": True},
                        }
                    )
                },
                driver_lookup_serialized={},
                saved_at=datetime.now(UTC),
            )
        )
        await seed_sess.commit()

    with (
        patch.object(st, "session_state", fake_session_state),
        patch.object(sp_mod, "init_db", AsyncMock()),
        patch.object(sp_mod, "get_db_session", _tracked_db_ctx),
    ):
        preserved = await sp_mod._remove_driver_from_roster_db(
            "Alex", auth_context=_MGR_CTX
        )

    assert preserved == 1
    assert commit_count == 1
    # Async DB coroutine must not mutate st.session_state directly
    assert "custom_driver_emails" not in fake_session_state
    assert "driver_two_person_qualified" not in fake_session_state

    async with session_factory() as verify_sess:
        # Driver removed from active roster, headcounts updated
        assert await verify_sess.get(DriverProfileORM, "Alex") is None
        sp_row = await verify_sess.get(SystemConstraintParamsORM, 1)
        assert sp_row is not None
        assert sp_row.total_driver_headcount == 0

        # Existing shifts & metadata preserved intact
        assigns = (
            (
                await verify_sess.execute(
                    select(AssignmentRecordORM).where(
                        AssignmentRecordORM.driver == "Alex"
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(assigns) == 1
        meta1 = await verify_sess.get(ActiveScheduleMetadataORM, PRIMARY_ACTIVE_META_ID)
        assert meta1 is not None
        assert meta1.grid_lookup_serialized.get("3|102|Morning") == "Alex"
        assert meta1.grid_lookup_serialized.get("3|102|Morning") != OPEN_SHIFT_LABEL
        assert meta1.driver_lookup_serialized.get("Alex|3") == ["Morning", "102"]

        # Personal PIN cleared & pin_version monotonically bumped (1 -> 2)
        pin_row = await verify_sess.get(DriverPinORM, "Alex")
        assert pin_row is not None
        assert pin_row.pin_hash == CLEARED_DRIVER_PIN_HASH
        assert int(pin_row.pin_version) == 2
        assert pin_row.reset_by == _MGR_CTX.manager_email
        with pytest.raises(AuthorizationError, match="active roster"):
            await verify_driver_pin("Alex", "4829", session=verify_sess)
        pin_status = await get_driver_pin_status("Alex", session=verify_sess)
        assert pin_status.has_pin is False
        assert pin_status.pin_version is None

        # Removed from id=5 settings
        meta5 = await verify_sess.get(ActiveScheduleMetadataORM, EMAIL_SETTINGS_META_ID)
        assert meta5 is not None
        decoded5 = json.loads(meta5.grid_lookup_serialized[PAYLOAD_JSON_KEY])
        assert "Alex" not in decoded5["custom_driver_emails"]
        assert "Alex" not in decoded5["driver_two_person_qualified"]
        assert "email_dispatch_log" not in decoded5


@pytest.mark.asyncio
async def test_remove_driver_rolls_back_pin_revocation_on_failure_and_roster_loader_filters_removed(
    async_db_engine: AsyncEngine,
) -> None:
    """
    Verifies mid-transaction failure in `_remove_driver_from_roster_db` rolls back PIN
    revocation atomically, and `_load_roster_drivers_from_db` returns only active DB drivers.
    """
    from src.swap_routes import _load_roster_drivers_from_db

    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    @asynccontextmanager
    async def _db_ctx():
        async with session_factory() as sess:
            yield sess

    fleet, drivers, sys_params, cycle_dates, _, _ = _make_small_bundle()
    async with session_factory() as seed_sess:
        seed_sess.add(SystemConstraintParamsORM.from_domain(sys_params, row_id=1))
        seed_sess.add(CycleDateConfigORM.from_domain(cycle_dates, row_id=1))
        for idx, v in enumerate(fleet):
            seed_sess.add(VehicleSpecORM.from_domain(v, display_order=idx))
        await seed_sess.flush()
        for idx, d in enumerate(drivers):
            seed_sess.add(
                DriverProfileORM.from_domain(
                    d, roster_order=idx, valid_vehicle_ids={"102", "101"}
                )
            )
        await seed_sess.flush()
        await set_driver_pin_if_unset("Alex", "4829", session=seed_sess)
        seed_sess.add(
            ActiveScheduleMetadataORM(
                id=EMAIL_SETTINGS_META_ID,
                status="SETTINGS",
                grid_lookup_serialized={
                    PAYLOAD_JSON_KEY: json.dumps(
                        {"driver_two_person_qualified": {"Alex": True, "Taylor": False}}
                    )
                },
                driver_lookup_serialized={},
                saved_at=datetime.now(UTC),
            )
        )
        await seed_sess.commit()

    with (
        patch.object(sp_mod, "init_db", AsyncMock()),
        patch.object(sp_mod, "get_db_session", _db_ctx),
        patch.object(
            sp_mod,
            "_upsert_email_settings_in_session",
            AsyncMock(side_effect=RuntimeError("simulated id=5 failure")),
        ),
        pytest.raises(RuntimeError, match="simulated id=5 failure"),
    ):
        await sp_mod._remove_driver_from_roster_db("Alex", auth_context=_MGR_CTX)

    # Also verify a failure during PIN revocation rolls back DriverProfileORM + id=5 atomically
    with (
        patch.object(sp_mod, "init_db", AsyncMock()),
        patch.object(sp_mod, "get_db_session", _db_ctx),
        patch.object(
            sp_mod,
            "clear_driver_pin_in_session",
            AsyncMock(side_effect=RuntimeError("simulated pin clear failure")),
        ),
        pytest.raises(RuntimeError, match="simulated pin clear failure"),
    ):
        await sp_mod._remove_driver_from_roster_db("Alex", auth_context=_MGR_CTX)

    # Atomic rollback: Alex and their PIN version=1 must remain intact
    async with session_factory() as check_sess:
        assert await check_sess.get(DriverProfileORM, "Alex") is not None
        ok, ver = await verify_driver_pin("Alex", "4829", session=check_sess)
        assert (ok, ver) == (True, 1)

        loaded_before = await _load_roster_drivers_from_db(check_sess)
        assert [(d.name, d.two_person_qualified) for d in loaded_before] == [
            ("Alex", True),
            ("Taylor", False),
        ]

    # Now perform a real removal and confirm _load_roster_drivers_from_db excludes Alex
    with (
        patch.object(sp_mod, "init_db", AsyncMock()),
        patch.object(sp_mod, "get_db_session", _db_ctx),
    ):
        await sp_mod._remove_driver_from_roster_db("Alex", auth_context=_MGR_CTX)

    async with session_factory() as after_sess:
        loaded_after = await _load_roster_drivers_from_db(after_sess)
        assert [d.name for d in loaded_after] == ["Taylor"]


# ==============================================================================
# 6. TASK 25: NON-SOLUTION GUARD, EXTENDED-STATE RBAC, LOCK ORDER & THREAD SAFETY
# ==============================================================================


@pytest.mark.parametrize(
    ("cp_status", "expected_status"),
    [
        (cp_model.INFEASIBLE, "INFEASIBLE"),
        (cp_model.UNKNOWN, "TIMEOUT"),
        (cp_model.MODEL_INVALID, "MODEL_INVALID"),
    ],
)
@pytest.mark.asyncio
async def test_persist_and_sync_preserves_live_schedule_on_real_infeasible_and_timeout_solve(
    cp_status: int,
    expected_status: str,
    async_db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Unmocked local-seam CP-SAT test (`B4` / `D-008`): runs real `FleetScheduleSolver.solve()`
    via `_persist_and_sync_state_async(re_solve=True)` (patching only external `cp_model.CpSolver.Solve`
    to return `INFEASIBLE`/`UNKNOWN`/`MODEL_INVALID`) and verifies live `AssignmentRecordORM` rows
    and `ActiveScheduleMetadataORM(id=1)` remain completely untouched.
    """
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    @asynccontextmanager
    async def _db_ctx():
        async with session_factory() as sess:
            yield sess

    fleet, drivers, sys_params, cycle_dates, config, live_res = _make_small_bundle()
    original_saved_at = datetime(2026, 10, 25, 10, 0, tzinfo=UTC)

    async with session_factory() as seed_sess:
        seed_sess.add(SystemConstraintParamsORM.from_domain(sys_params, row_id=1))
        seed_sess.add(CycleDateConfigORM.from_domain(cycle_dates, row_id=1))
        for idx, v in enumerate(fleet):
            seed_sess.add(VehicleSpecORM.from_domain(v, display_order=idx))
        await seed_sess.flush()
        for idx, d in enumerate(drivers):
            seed_sess.add(
                DriverProfileORM.from_domain(
                    d, roster_order=idx, valid_vehicle_ids={"102", "101"}
                )
            )
        await seed_sess.flush()
        seed_sess.add(AssignmentRecordORM.from_domain(live_res.assignments[0]))
        seed_sess.add(
            ActiveScheduleMetadataORM(
                id=PRIMARY_ACTIVE_META_ID,
                status="OPTIMAL",
                objective_value=10.0,
                solve_time_seconds=0.1,
                grid_lookup_serialized={"3|102|Morning": "Alex"},
                driver_lookup_serialized={"Alex|3": ["Morning", "102"]},
                saved_at=original_saved_at,
            )
        )
        await seed_sess.commit()

    # Patch only the external OR-Tools C++ solver boundary so the full local seam
    # (`_persist_and_sync_state_async` -> `FleetScheduleSolver.solve()` -> DB tx) runs unmocked.
    monkeypatch.setattr(cp_model.CpSolver, "Solve", lambda self, model: cp_status)

    with (
        patch.object(sp_mod, "init_db", AsyncMock()),
        patch.object(sp_mod, "get_db_session", _db_ctx),
    ):
        failed_res = await sp_mod._persist_and_sync_state_async(
            re_solve=True,
            anchor_ref=False,
            target_fleet=fleet,
            target_drivers=drivers,
            target_sys_params=sys_params,
            target_cycle_dates=cycle_dates,
            target_config=config,
            updated_crew_sizes={"102": 1, "101": 2},
            updated_driver_qual={"Alex": True, "Taylor": False},
            auth_context=_MGR_CTX,
        )

    assert failed_res is not None
    assert failed_res.status == expected_status
    assert failed_res.assignments == []

    # Verify live AssignmentRecordORM and ActiveScheduleMetadataORM(id=1) were NOT wiped
    async with session_factory() as verify_sess:
        assigns = (
            (await verify_sess.execute(select(AssignmentRecordORM))).scalars().all()
        )
        assert len(assigns) == 1
        assert assigns[0].driver == "Alex"
        assert assigns[0].vehicle == "102"
        meta1 = await verify_sess.get(ActiveScheduleMetadataORM, PRIMARY_ACTIVE_META_ID)
        assert meta1 is not None
        assert meta1.status == "OPTIMAL"
        assert meta1.grid_lookup_serialized == {"3|102|Morning": "Alex"}
        assert meta1.driver_lookup_serialized == {"Alex|3": ["Morning", "102"]}


@pytest.mark.parametrize(
    ("role_label", "ctx", "expect_allowed", "expect_manager"),
    [
        ("unauthenticated", _UNAUTH_CTX, False, False),
        ("driver", _DRV_CTX, True, False),
        ("manager", _MGR_CTX, True, True),
    ],
)
@pytest.mark.asyncio
async def test_load_extended_state_from_db_enforces_3_role_rbac_and_redaction(
    role_label: str,
    ctx: AuthContext,
    expect_allowed: bool,
    expect_manager: bool,
    async_db_session: AsyncSession,
) -> None:
    """
    Verifies `_load_extended_state_from_db` enforces `require_passcode`, skips `id=2`/`id=4`
    for Drivers, and strips manager-only `id=5` fields (`custom_driver_emails`, `smtp_config`,
    `email_dispatch_log`) while keeping operational crew/qualification maps.
    """
    now_utc = datetime.now(UTC)
    async_db_session.add_all(
        [
            ActiveScheduleMetadataORM(
                id=PRIMARY_ACTIVE_META_ID,
                status="OPTIMAL",
                grid_lookup_serialized={"0|102|Morning": "Alex"},
                driver_lookup_serialized={"Alex|0": ["Morning", "102"]},
                saved_at=now_utc,
            ),
            ActiveScheduleMetadataORM(
                id=DRAFT_SANDBOX_META_ID,
                status="DRAFT",
                grid_lookup_serialized={
                    PAYLOAD_JSON_KEY: json.dumps({"block_label": "Private Draft"})
                },
                driver_lookup_serialized={},
                saved_at=now_utc,
            ),
            ActiveScheduleMetadataORM(
                id=STACKED_BLOCKS_META_ID,
                status="STACKED_BLOCKS (1)",
                grid_lookup_serialized={
                    PAYLOAD_JSON_KEY: json.dumps(
                        {"blocks": [{"block_id": "2026-11-08"}]}
                    )
                },
                driver_lookup_serialized={},
                saved_at=now_utc,
            ),
            ActiveScheduleMetadataORM(
                id=ARCHIVE_SNAPSHOTS_META_ID,
                status="ARCHIVE_SNAPSHOTS (1)",
                grid_lookup_serialized={
                    PAYLOAD_JSON_KEY: json.dumps(
                        {"snapshots": {"rec-1": {"block_label": "Archived Cycle"}}}
                    )
                },
                driver_lookup_serialized={},
                saved_at=now_utc,
            ),
            ActiveScheduleMetadataORM(
                id=EMAIL_SETTINGS_META_ID,
                status="SETTINGS",
                grid_lookup_serialized={
                    PAYLOAD_JSON_KEY: json.dumps(
                        {
                            "custom_driver_emails": {"Alex": "alex@private.example"},
                            "smtp_config": {
                                "host": "smtp.internal.example",
                                "port": 587,
                                "password": "secret-must-be-stripped",
                            },
                            "email_dispatch_log": [{"subject": "Internal Broadcast"}],
                            "vehicle_crew_sizes": {"101": 2, "102": 1},
                            "driver_two_person_qualified": {"Alex": True},
                        }
                    )
                },
                driver_lookup_serialized={},
                saved_at=now_utc,
            ),
        ]
    )
    await async_db_session.commit()

    if not expect_allowed:
        with pytest.raises(AuthorizationError):
            await sp_mod._load_extended_state_from_db(
                auth_context=ctx, session=async_db_session
            )
        return

    loaded_meta_ids: list[int] = []
    orig_load_meta = sp_mod._load_json_meta_row

    async def _spy_load_meta(sess, row_id: int, *, for_update: bool = False):
        loaded_meta_ids.append(row_id)
        return await orig_load_meta(sess, row_id, for_update=for_update)

    with patch.object(sp_mod, "_load_json_meta_row", side_effect=_spy_load_meta):
        (
            draft_data,
            stacked_list,
            archive_map,
            email_bundle,
        ) = await sp_mod._load_extended_state_from_db(
            auth_context=ctx, session=async_db_session
        )

    assert stacked_list == [{"block_id": "2026-11-08"}]
    assert email_bundle["vehicle_crew_sizes"] == {"101": 2, "102": 1}
    assert email_bundle["driver_two_person_qualified"] == {"Alex": True}
    assert email_bundle["__primary_grid_serialized__"] == {"0|102|Morning": "Alex"}
    expected_version_token = await sp_mod.get_published_schedule_version_token(
        auth_context=ctx, session=async_db_session
    )
    assert (
        email_bundle["__published_schedule_version_token__"] == expected_version_token
    )

    if expect_manager:
        assert draft_data == {"block_label": "Private Draft"}
        assert archive_map == {"rec-1": {"block_label": "Archived Cycle"}}
        assert email_bundle["custom_driver_emails"] == {"Alex": "alex@private.example"}
        assert email_bundle["smtp_config"] == {
            "host": "smtp.internal.example",
            "port": 587,
        }
        assert "password" not in email_bundle["smtp_config"]
        assert DRAFT_SANDBOX_META_ID in loaded_meta_ids
        assert ARCHIVE_SNAPSHOTS_META_ID in loaded_meta_ids
    else:
        assert draft_data is None, f"{role_label} must not hydrate draft_data"
        assert archive_map == {}, f"{role_label} must not hydrate archive_map"
        assert DRAFT_SANDBOX_META_ID not in loaded_meta_ids
        assert ARCHIVE_SNAPSHOTS_META_ID not in loaded_meta_ids
        assert "custom_driver_emails" not in email_bundle
        assert "smtp_config" not in email_bundle
        assert "email_dispatch_log" not in email_bundle


@pytest.mark.asyncio
async def test_state_persistence_async_ops_zero_foreign_session_state_access(
    async_db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Runs async persistence coroutines off the owning Streamlit script thread using
    `ThreadAwareSessionState` (`fail_on_foreign_write=True`) and asserts ZERO foreign
    reads or writes to `st.session_state` and zero `email_dispatch_log` persistence in `id=5`.
    """
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    @asynccontextmanager
    async def _db_ctx():
        async with session_factory() as sess:
            yield sess

    # Seed baseline rows
    fleet, drivers, sys_params, cycle_dates, config, _ = _make_small_bundle()
    async with session_factory() as seed_sess:
        seed_sess.add(SystemConstraintParamsORM.from_domain(sys_params, row_id=1))
        seed_sess.add(CycleDateConfigORM.from_domain(cycle_dates, row_id=1))
        for idx, v in enumerate(fleet):
            seed_sess.add(VehicleSpecORM.from_domain(v, display_order=idx))
        await seed_sess.flush()
        for idx, d in enumerate(drivers):
            seed_sess.add(
                DriverProfileORM.from_domain(
                    d, roster_order=idx, valid_vehicle_ids={"102", "101"}
                )
            )
        await seed_sess.commit()

    # Install thread-isolated session state owned by a DIFFERENT thread ID so current asyncio
    # execution simulates `_bg_loop` where `st.session_state` is foreign!
    isolated = install_thread_isolated_session_state(
        monkeypatch,
        initial={"custom_driver_emails": {"Owner": "owner@example.com"}},
        fail_on_foreign_write=True,
    )
    object.__setattr__(isolated, "_owner_thread_id", threading.get_ident() + 999_999)

    new_drv = DriverProfile(
        name="ThreadSafeDriver",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=5,
        min_wkly=3,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
        two_person_qualified=True,
    )

    with (
        patch.object(sp_mod, "init_db", AsyncMock()),
        patch.object(sp_mod, "get_db_session", _db_ctx),
    ):
        saved_settings = await sp_mod._save_email_settings_and_log_to_db(
            custom_emails={"Alex": "alex@fleet.example"},
            smtp_config={"host": "smtp.gmail.com", "port": 587, "password": "secret"},
            auth_context=_MGR_CTX,
        )
        assert "password" not in saved_settings["smtp_config"]
        assert "email_dispatch_log" not in saved_settings

        saved_add = await sp_mod._add_new_driver_to_roster_db(
            new_drv, "ts@fleet.example", auth_context=_MGR_CTX
        )
        assert (
            saved_add["custom_driver_emails"]["ThreadSafeDriver"] == "ts@fleet.example"
        )
        assert saved_add["driver_two_person_qualified"]["ThreadSafeDriver"] is True

        vacated = await sp_mod._remove_driver_from_roster_db(
            "ThreadSafeDriver", auth_context=_MGR_CTX
        )
        assert vacated == 0

        await sp_mod._persist_and_sync_state_async(
            re_solve=False,
            anchor_ref=False,
            target_fleet=fleet,
            target_drivers=drivers,
            target_sys_params=sys_params,
            target_cycle_dates=cycle_dates,
            target_config=config,
            updated_crew_sizes={"102": 1, "101": 2},
            updated_driver_qual={"Alex": True, "Taylor": False},
            auth_context=_MGR_CTX,
        )

    assert isolated.foreign_reads == []
    assert isolated.foreign_writes == []

    async with session_factory() as verify_sess:
        meta5 = await verify_sess.get(ActiveScheduleMetadataORM, EMAIL_SETTINGS_META_ID)
        assert meta5 is not None
        decoded5 = json.loads(meta5.grid_lookup_serialized[PAYLOAD_JSON_KEY])
        assert "email_dispatch_log" not in decoded5


@pytest.mark.asyncio
async def test_canonical_lock_order_and_single_id5_lock_across_persistence_transactions(
    async_db_engine: AsyncEngine,
) -> None:
    """
    Verifies `D-008` canonical `SELECT ... FOR UPDATE` lock order:
    `SystemConstraintParamsORM(1)` first, then `ActiveScheduleMetadataORM` strictly ascending
    (`1 -> 2 -> 3 -> 4 -> 5`), and verifies `id=5` is locked at most once per roster mutation.
    """
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    fleet, drivers, sys_params, cycle_dates, config, live_res = _make_small_bundle()
    async with session_factory() as seed_sess:
        seed_sess.add(SystemConstraintParamsORM.from_domain(sys_params, row_id=1))
        seed_sess.add(CycleDateConfigORM.from_domain(cycle_dates, row_id=1))
        for idx, v in enumerate(fleet):
            seed_sess.add(VehicleSpecORM.from_domain(v, display_order=idx))
        await seed_sess.flush()
        for idx, d in enumerate(drivers):
            seed_sess.add(
                DriverProfileORM.from_domain(
                    d, roster_order=idx, valid_vehicle_ids={"102", "101"}
                )
            )
        await seed_sess.flush()
        seed_sess.add(
            ActiveScheduleMetadataORM(
                id=PRIMARY_ACTIVE_META_ID,
                status="OPTIMAL",
                grid_lookup_serialized={"3|102|Morning": "Alex"},
                driver_lookup_serialized={"Alex|3": ["Morning", "102"]},
                saved_at=datetime.now(UTC),
            )
        )
        await seed_sess.commit()

    def _record_lock_events(tx_locks: list[tuple[str, int | None]]):
        @asynccontextmanager
        async def _spied_db_ctx():
            async with session_factory() as sess:
                orig_execute = sess.execute

                async def _wrapped_execute(statement, *args, **kwargs):
                    if getattr(statement, "_for_update_arg", None) is not None:
                        compiled_str = str(
                            statement.compile(compile_kwargs={"literal_binds": True})
                        )
                        upper_sql = compiled_str.upper()
                        if "SYSTEM_CONSTRAINT_PARAMS" in upper_sql:
                            tx_locks.append(("system_constraint_params", 1))
                        elif "DRIVER_PROFILES" in upper_sql:
                            tx_locks.append(("driver_profiles", None))
                        elif "DRIVER_PINS" in upper_sql:
                            tx_locks.append(("driver_pins", None))
                        elif "ACTIVE_SCHEDULE_METADATA" in upper_sql:
                            meta_id: int | None = None
                            for candidate in (1, 2, 3, 4, 5):
                                if (
                                    f".ID = {candidate}" in upper_sql
                                    or f"ID = {candidate}" in upper_sql
                                ):
                                    meta_id = candidate
                                    break
                            tx_locks.append(("active_schedule_metadata", meta_id))
                    return await orig_execute(statement, *args, **kwargs)

                sess.execute = _wrapped_execute  # type: ignore[method-assign]
                yield sess

        return _spied_db_ctx

    # 1. _persist_and_sync_state_async: D-008 canonical order
    #    SystemConstraintParams(1) -> Meta(1) -> Meta(3) -> Meta(5)
    persist_locks: list[tuple[str, int | None]] = []
    with (
        patch.object(sp_mod, "init_db", AsyncMock()),
        patch.object(sp_mod, "get_db_session", _record_lock_events(persist_locks)),
    ):
        await sp_mod._persist_and_sync_state_async(
            re_solve=False,
            anchor_ref=False,
            target_fleet=fleet,
            target_drivers=drivers,
            target_sys_params=sys_params,
            target_cycle_dates=cycle_dates,
            target_config=config,
            updated_crew_sizes={"102": 1, "101": 2},
            updated_driver_qual={"Alex": True, "Taylor": False},
            auth_context=_MGR_CTX,
        )
    assert persist_locks == [
        ("system_constraint_params", 1),
        ("active_schedule_metadata", 1),
        ("active_schedule_metadata", 3),
        ("active_schedule_metadata", 5),
    ]

    # 2. _add_new_driver_to_roster_db:
    #    SystemConstraintParams(1) -> DriverProfileORM -> Meta(1) -> Meta(5) (once!)
    add_locks: list[tuple[str, int | None]] = []
    new_drv = DriverProfile(
        name="LockOrderDriver",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=5,
        min_wkly=3,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
    )
    with (
        patch.object(sp_mod, "init_db", AsyncMock()),
        patch.object(sp_mod, "get_db_session", _record_lock_events(add_locks)),
    ):
        await sp_mod._add_new_driver_to_roster_db(
            new_drv, "lock@fleet.example", auth_context=_MGR_CTX
        )
    assert add_locks == [
        ("system_constraint_params", 1),
        ("driver_profiles", None),
        ("active_schedule_metadata", 1),
        ("active_schedule_metadata", 5),
    ]

    # 3. _remove_driver_from_roster_db:
    #    SystemConstraintParams(1) -> DriverProfileORM -> Meta(1) -> Meta(5) -> DriverPinORM
    rem_locks: list[tuple[str, int | None]] = []
    with (
        patch.object(sp_mod, "init_db", AsyncMock()),
        patch.object(sp_mod, "get_db_session", _record_lock_events(rem_locks)),
    ):
        await sp_mod._remove_driver_from_roster_db(
            "LockOrderDriver", auth_context=_MGR_CTX
        )
    assert rem_locks == [
        ("system_constraint_params", 1),
        ("driver_profiles", None),
        ("active_schedule_metadata", 1),
        ("active_schedule_metadata", 5),
        ("driver_pins", None),
    ]
    # Suppress unused variable warning for live_res
    assert live_res.status == "OPTIMAL"
    assert asyncio is not None


@pytest.mark.parametrize(
    ("ctx", "expected_allowed"),
    [
        (_UNAUTH_CTX, False),
        (_DRV_CTX, True),
        (_MGR_CTX, True),
    ],
    ids=["unauthenticated", "driver", "manager"],
)
@pytest.mark.asyncio
async def test_published_schedule_version_token_rbac_and_saved_at_tracking(
    ctx: AuthContext,
    expected_allowed: bool,
    async_db_session: AsyncSession,
) -> None:
    """
    Verifies `get_published_schedule_version_token`:
    1. Rejects unauthenticated callers and allows Drivers & Dispatch Managers.
    2. Returns `None` when neither `id=1` nor `id=3` exists.
    3. Changes whenever `id=1` (Primary Active) or `id=3` (Stacked Blocks) `saved_at` advances,
       and ignores manager-only metadata rows (`id=2` Draft, `id=5` Settings).
    """
    if not expected_allowed:
        with pytest.raises(AuthorizationError):
            await sp_mod.get_published_schedule_version_token(
                auth_context=ctx,
                session=async_db_session,
            )
        return

    assert (
        await sp_mod.get_published_schedule_version_token(
            auth_context=ctx,
            session=async_db_session,
        )
        is None
    )

    t1 = datetime(2026, 11, 1, 10, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 11, 1, 10, 5, 0, tzinfo=UTC)
    t3 = datetime(2026, 11, 1, 10, 10, 0, tzinfo=UTC)

    primary_row = ActiveScheduleMetadataORM(
        id=PRIMARY_ACTIVE_META_ID,
        status="OPTIMAL",
        grid_lookup_serialized={},
        driver_lookup_serialized={},
        saved_at=t1,
    )
    async_db_session.add(primary_row)
    await async_db_session.commit()

    tok_initial = await sp_mod.get_published_schedule_version_token(
        auth_context=ctx,
        session=async_db_session,
    )
    assert tok_initial == f"{t1.isoformat()}|"

    # Writing Draft (id=2) or Settings (id=5) must not change the published version token
    async_db_session.add(
        ActiveScheduleMetadataORM(
            id=DRAFT_SANDBOX_META_ID,
            status="DRAFT",
            grid_lookup_serialized={},
            driver_lookup_serialized={},
            saved_at=t2,
        )
    )
    async_db_session.add(
        ActiveScheduleMetadataORM(
            id=EMAIL_SETTINGS_META_ID,
            status="SETTINGS",
            grid_lookup_serialized={},
            driver_lookup_serialized={},
            saved_at=t2,
        )
    )
    await async_db_session.commit()

    tok_after_draft = await sp_mod.get_published_schedule_version_token(
        auth_context=ctx,
        session=async_db_session,
    )
    assert tok_after_draft == tok_initial

    # Updating Primary Active (id=1) advances the token
    primary_row.saved_at = t2
    await async_db_session.commit()
    tok_after_primary = await sp_mod.get_published_schedule_version_token(
        auth_context=ctx,
        session=async_db_session,
    )
    assert tok_after_primary == f"{t2.isoformat()}|"
    assert tok_after_primary != tok_initial

    # Adding/updating Stacked Blocks (id=3) also advances the token
    async_db_session.add(
        ActiveScheduleMetadataORM(
            id=STACKED_BLOCKS_META_ID,
            status="STACKED_BLOCKS (1)",
            grid_lookup_serialized={},
            driver_lookup_serialized={},
            saved_at=t3,
        )
    )
    await async_db_session.commit()
    tok_after_stacked = await sp_mod.get_published_schedule_version_token(
        auth_context=ctx,
        session=async_db_session,
    )
    assert tok_after_stacked == f"{t2.isoformat()}|{t3.isoformat()}"
    assert tok_after_stacked != tok_after_primary


@pytest.mark.asyncio
async def test_driver_fill_in_id5_persistence_hydration_and_rbac(
    async_db_engine: AsyncEngine,
    async_db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verifies `driver_fill_in` persists in `id=5`, hydrates via `_load_roster_drivers_from_db`, clears on removal, and respects Driver vs. Manager RBAC."""
    from src.swap_routes import _load_roster_drivers_from_db

    # 1. Non-managers cannot write `driver_fill_in` into `id=5`
    with pytest.raises(AuthorizationError):
        await sp_mod._save_email_settings_and_log_to_db(
            driver_fill_in={"Alex": True},
            session=async_db_session,
            auth_context=_DRV_CTX,
        )
    with pytest.raises(AuthorizationError):
        await sp_mod._save_email_settings_and_log_to_db(
            driver_fill_in={"Alex": True},
            session=async_db_session,
            auth_context=_UNAUTH_CTX,
        )

    # 2. Seed initial roster + settings via `_persist_and_sync_state_async` (canonical lock order)
    fleet, drivers, sys_params, cyc_dates, cfg, sched_res = _make_small_bundle()
    drivers[1].is_fill_in = True

    session_factory = async_sessionmaker(
        async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    @asynccontextmanager
    async def _fake_get_db_session():
        async with session_factory() as s:
            yield s

    monkeypatch.setattr(sp_mod, "get_db_session", _fake_get_db_session)
    monkeypatch.setattr(sp_mod, "init_db", AsyncMock())

    await sp_mod._persist_and_sync_state_async(
        re_solve=False,
        anchor_ref=False,
        target_fleet=fleet,
        target_drivers=drivers,
        target_sys_params=sys_params,
        target_cycle_dates=cyc_dates,
        target_config=cfg,
        updated_crew_sizes={"102": 1, "101": 2},
        updated_driver_qual={"Alex": True, "Taylor": False},
        updated_driver_fill_in={"Alex": False, "Taylor": True},
        previous_result=sched_res,
        auth_context=_MGR_CTX,
    )

    # 3. Both Manager and Driver reads receive `driver_fill_in`, while Driver reads strip emails/SMTP
    async with session_factory() as verify_sess:
        _, _, _, mgr_bundle = await sp_mod._load_extended_state_from_db(
            auth_context=_MGR_CTX,
            session=verify_sess,
        )
        _, _, _, drv_bundle = await sp_mod._load_extended_state_from_db(
            auth_context=_DRV_CTX,
            session=verify_sess,
        )
        assert mgr_bundle["driver_fill_in"] == {"Alex": False, "Taylor": True}
        assert drv_bundle["driver_fill_in"] == {"Alex": False, "Taylor": True}
        assert "custom_driver_emails" not in drv_bundle
        assert "smtp_config" not in drv_bundle

        hydrated = await _load_roster_drivers_from_db(verify_sess)
        assert {d.name: d.is_fill_in for d in hydrated} == {
            "Alex": False,
            "Taylor": True,
        }

    # 4. Adding a new Fill-In driver writes `driver_fill_in` atomically; removing clears them from `id=5`
    new_fill = DriverProfile(
        name="Morgan",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=7,
        min_wkly=0,
        max_wkly=5,
        target_2wk=0,
        target_w1=0,
        target_w2=0,
        is_fill_in=True,
    )
    saved_after_add = await sp_mod._add_new_driver_to_roster_db(
        new_fill,
        "morgan@example.com",
        auth_context=_MGR_CTX,
    )
    assert saved_after_add["driver_fill_in"]["Morgan"] is True

    async with session_factory() as after_add_sess:
        hydrated_add = await _load_roster_drivers_from_db(after_add_sess)
        assert {d.name: d.is_fill_in for d in hydrated_add}["Morgan"] is True

    await sp_mod._remove_driver_from_roster_db("Morgan", auth_context=_MGR_CTX)
    async with session_factory() as after_rem_sess:
        _, _, _, bundle_after_rem = await sp_mod._load_extended_state_from_db(
            auth_context=_MGR_CTX,
            session=after_rem_sess,
        )
        assert "Morgan" not in bundle_after_rem["driver_fill_in"]
        assert bundle_after_rem["driver_fill_in"]["Taylor"] is True


@pytest.mark.asyncio
async def test_load_extended_state_and_refresh_hydrate_manager_only_draft_saved_at(
    async_db_session: AsyncSession,
    fake_session_state: AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Task 14: `_load_extended_state_from_db` emits manager-only `__draft_schedule_saved_at__`
    and `_refresh_session_cache_from_db` / `_clear_manager_only_session_state` keep
    `st.session_state._draft_schedule_saved_at` synced and isolated from Drivers.
    """
    draft_ts = datetime(2026, 7, 5, 14, 30, 0, tzinfo=UTC)
    primary_ts = datetime(2026, 7, 5, 12, 0, 0, tzinfo=UTC)
    async_db_session.add_all(
        [
            ActiveScheduleMetadataORM(
                id=PRIMARY_ACTIVE_META_ID,
                status="OPTIMAL",
                grid_lookup_serialized={"0|102|Morning": "Alex"},
                driver_lookup_serialized={"Alex|0": ["Morning", "102"]},
                saved_at=primary_ts,
            ),
            ActiveScheduleMetadataORM(
                id=DRAFT_SANDBOX_META_ID,
                status="DRAFT",
                grid_lookup_serialized={
                    PAYLOAD_JSON_KEY: json.dumps({"block_label": "Private Draft"})
                },
                driver_lookup_serialized={},
                saved_at=draft_ts,
            ),
        ]
    )
    await async_db_session.commit()

    # Unauthenticated is denied
    with pytest.raises(AuthorizationError):
        await sp_mod._load_extended_state_from_db(
            auth_context=_UNAUTH_CTX,
            session=async_db_session,
        )

    # Driver never receives draft payload or draft timestamp token
    drv_draft, _, _, drv_bundle = await sp_mod._load_extended_state_from_db(
        auth_context=_DRV_CTX,
        session=async_db_session,
    )
    assert drv_draft is None
    assert "__draft_schedule_saved_at__" not in drv_bundle

    # Manager receives draft payload paired with UTC ISO `__draft_schedule_saved_at__`
    mgr_draft, _, _, mgr_bundle = await sp_mod._load_extended_state_from_db(
        auth_context=_MGR_CTX,
        session=async_db_session,
    )
    assert mgr_draft == {"block_label": "Private Draft"}
    assert mgr_bundle.get("__draft_schedule_saved_at__") == draft_ts.isoformat()


def test_refresh_session_cache_hydrates_and_clears_draft_saved_at(
    fake_session_state: AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 14: `_refresh_session_cache_from_db` and `_clear_manager_only_session_state` manage `_draft_schedule_saved_at`."""
    draft_ts = datetime(2026, 7, 5, 14, 30, 0, tzinfo=UTC)
    primary_ts = datetime(2026, 7, 5, 12, 0, 0, tzinfo=UTC)
    monkeypatch.setattr(st, "session_state", fake_session_state)

    async def _fake_load_ext(*, auth_context: AuthContext | None = None):
        return (
            {"block_label": "Private Draft"},
            [],
            {},
            {
                "__draft_schedule_saved_at__": draft_ts.isoformat(),
                "__published_schedule_version_token__": f"{primary_ts.isoformat()}|",
            },
        )

    async def _fake_email_logs(*_args, **_kwargs):
        return []

    async def _fake_list_swaps(*_args, **_kwargs):
        return []

    monkeypatch.setattr(sm_mod, "_load_extended_state_from_db", _fake_load_ext)
    monkeypatch.setattr(sm_mod, "load_recent_email_dispatch_logs", _fake_email_logs)
    monkeypatch.setattr(sm_mod, "load_persistent_app_state_sync", lambda **_kw: None)
    monkeypatch.setattr(sm_mod, "load_schedule_history_sync", lambda **_kw: [])
    monkeypatch.setattr(sm_mod, "_execute_list_swaps", _fake_list_swaps)
    monkeypatch.setattr(sm_mod, "run_async", asyncio.run)

    sm_mod._refresh_session_cache_from_db(auth_context=_MGR_CTX)
    assert fake_session_state.get("_draft_schedule_saved_at") == draft_ts.isoformat()

    # Manager-only purge clears `_draft_schedule_saved_at`
    sm_mod._clear_manager_only_session_state()
    assert "_draft_schedule_saved_at" not in fake_session_state

    # Hydrating when no draft exists in DB clears any stale `_draft_schedule_saved_at`
    fake_session_state["_draft_schedule_saved_at"] = draft_ts.isoformat()

    async def _fake_load_ext_no_draft(*, auth_context: AuthContext | None = None):
        return (
            None,
            [],
            {},
            {"__published_schedule_version_token__": f"{primary_ts.isoformat()}|"},
        )

    monkeypatch.setattr(sm_mod, "_load_extended_state_from_db", _fake_load_ext_no_draft)
    sm_mod._refresh_session_cache_from_db(auth_context=_MGR_CTX)
    assert "_draft_schedule_saved_at" not in fake_session_state


# ==============================================================================
# 10. TASK 9: HARD_MIN_WKLY / RANK CONFIG UPSERTS & _BG_LOOP LIVE RANKING SOLVES
# ==============================================================================


class _ForbiddenSessionState:
    """Fails immediately if `_bg_loop` persistence/solve code touches `st.session_state`."""

    def get(self, *_args, **_kwargs):
        raise AssertionError("Must not read st.session_state on _bg_loop")

    def __getitem__(self, _key):
        raise AssertionError("Must not index st.session_state on _bg_loop")

    def __contains__(self, _key):
        raise AssertionError("Must not inspect st.session_state on _bg_loop")


@pytest.mark.asyncio
async def test_persist_and_sync_upserts_hard_min_wkly_and_solver_rank_config(
    async_db_engine: AsyncEngine,
) -> None:
    """Task 9: `ON CONFLICT DO UPDATE` upserts persist `hard_min_wkly` and all 5 `SolverConfig` rank fields without dropping them."""
    from src.database import SolverConfigORM

    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    @asynccontextmanager
    async def _db_ctx():
        async with session_factory() as sess:
            yield sess

    fleet, drivers, sys_params, cycle_dates, _, _ = _make_small_bundle()
    drivers[0].hard_min_wkly = 1
    drivers[1].min_wkly = 0
    drivers[1].hard_min_wkly = 0
    drivers[1].is_fill_in = True
    cfg1 = SolverConfig(
        use_rank_priority_mode=False,
        weight_tier2_soft_max_excess=195000,
        weight_hard_floor_shortfall=88000,
        weight_soft_min_shortfall=39000,
        weight_rank_priority_bonus=4800,
    )

    with (
        patch.object(sp_mod, "init_db", AsyncMock()),
        patch.object(sp_mod, "get_db_session", _db_ctx),
    ):
        await sp_mod._persist_and_sync_state_async(
            re_solve=False,
            anchor_ref=False,
            target_fleet=fleet,
            target_drivers=drivers,
            target_sys_params=sys_params,
            target_cycle_dates=cycle_dates,
            target_config=cfg1,
            updated_crew_sizes={"102": 1, "101": 2},
            updated_driver_qual={"Alex": True, "Taylor": False},
            updated_driver_fill_in={"Alex": False, "Taylor": True},
            auth_context=_MGR_CTX,
        )

    async with session_factory() as check1:
        cfg_row1 = await check1.get(SolverConfigORM, 1)
        assert cfg_row1 is not None
        assert cfg_row1.use_rank_priority_mode is False
        assert cfg_row1.weight_tier2_soft_max_excess == 195000
        assert cfg_row1.weight_hard_floor_shortfall == 88000
        assert cfg_row1.weight_soft_min_shortfall == 39000
        assert cfg_row1.weight_rank_priority_bonus == 4800
        alex1 = await check1.get(DriverProfileORM, "Alex")
        taylor1 = await check1.get(DriverProfileORM, "Taylor")
        assert alex1 is not None and alex1.hard_min_wkly == 1
        assert taylor1 is not None and taylor1.hard_min_wkly == 0

    # Second upsert exercises the ON CONFLICT DO UPDATE branch
    drivers[0].hard_min_wkly = 3
    cfg2 = SolverConfig(
        use_rank_priority_mode=True,
        weight_tier2_soft_max_excess=205000,
        weight_hard_floor_shortfall=92000,
        weight_soft_min_shortfall=41000,
        weight_rank_priority_bonus=5100,
    )
    with (
        patch.object(sp_mod, "init_db", AsyncMock()),
        patch.object(sp_mod, "get_db_session", _db_ctx),
    ):
        await sp_mod._persist_and_sync_state_async(
            re_solve=False,
            anchor_ref=False,
            target_fleet=fleet,
            target_drivers=drivers,
            target_sys_params=sys_params,
            target_cycle_dates=cycle_dates,
            target_config=cfg2,
            updated_crew_sizes={"102": 1, "101": 2},
            updated_driver_qual={"Alex": True, "Taylor": False},
            updated_driver_fill_in={"Alex": False, "Taylor": True},
            auth_context=_MGR_CTX,
        )

    async with session_factory() as check2:
        cfg_row2 = await check2.get(SolverConfigORM, 1)
        assert cfg_row2 is not None
        assert cfg_row2.use_rank_priority_mode is True
        assert cfg_row2.weight_tier2_soft_max_excess == 205000
        assert cfg_row2.weight_hard_floor_shortfall == 92000
        assert cfg_row2.weight_soft_min_shortfall == 41000
        assert cfg_row2.weight_rank_priority_bonus == 5100
        alex2 = await check2.get(DriverProfileORM, "Alex")
        assert alex2 is not None and alex2.hard_min_wkly == 3


@pytest.mark.asyncio
async def test_persist_and_sync_re_solve_loads_live_db_rankings_without_session_state(
    async_db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 9: `_persist_and_sync_state_async(re_solve=True)` loads live DB rankings off `_bg_loop` with zero `st.session_state` access and obeys `D-013c`."""
    from src.database import CallOutRecordORM
    from src.models import get_hub_today
    from src.ranking_engine import RankingPolicyConfig
    from src.ranking_store import update_ranking_policy

    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    @asynccontextmanager
    async def _db_ctx():
        async with session_factory() as sess:
            yield sess

    hub_today = get_hub_today()
    past_start = hub_today - timedelta(days=20)
    next_start = hub_today + timedelta(days=1)

    fleet = [
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=1)
    ]
    drivers = [
        DriverProfile(
            name="Alex",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=2,
            max_wkly=5,
            hard_min_wkly=1,
            target_2wk=7,
            target_w1=4,
            target_w2=3,
        ),
        DriverProfile(
            name="Morgan",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=2,
            max_wkly=5,
            hard_min_wkly=1,
            target_2wk=7,
            target_w1=3,
            target_w2=4,
        ),
    ]
    sys_params = SystemConstraintParams(
        total_driver_headcount=2,
        morning_drivers_headcount=2,
        afternoon_drivers_headcount=0,
    )
    cycle_dates = CycleDateConfig(week1_start=next_start, cycle_length_days=14)

    # Seed historical attendance in the last 60 days: Alex 10 scheduled + 2 unexcused call-outs
    # (80% reliability -> Tier 2 floor eff_max=1); Morgan 10 scheduled + 0 call-outs (100% -> Tier 1).
    hist_grid: dict[str, str] = {}
    for d_i in range(10):
        hist_grid[f"{d_i}|102|Morning"] = "Alex"
        hist_grid[f"{d_i}|103|Morning"] = "Morgan"
    async with session_factory() as seed_sess:
        seed_sess.add(
            HistoricalCycleRecordORM(
                record_id="hist-rank-bg-1",
                cycle_label=f"Cycle: {past_start.isoformat()}",
                saved_at=datetime.now(UTC).isoformat(),
                driver_shift_counts={"Alex": 10, "Morgan": 10},
                driver_targets={"Alex": 7, "Morgan": 7},
                grid_lookup_serialized=hist_grid,
                notes="",
            )
        )
        for co_idx in (1, 2):
            co_dt = past_start + timedelta(days=co_idx)
            seed_sess.add(
                CallOutRecordORM(
                    week_of=past_start.isoformat(),
                    day_idx=co_idx,
                    day_label=co_dt.strftime("%a %d"),
                    calendar_date=co_dt.isoformat(),
                    shift="Morning",
                    vehicle="102",
                    driver="Alex",
                    vacated_to_open=False,
                    is_excused=False,
                    incident_category="unexcused_callout",
                    notes="Unexcused absence",
                )
            )
        await seed_sess.commit()

    # Role enforcement: Unauthenticated and Driver must be denied before touching rankings/solver
    for denied_ctx in (_UNAUTH_CTX, _DRV_CTX):
        with pytest.raises(AuthorizationError):
            await sp_mod._persist_and_sync_state_async(
                re_solve=True,
                anchor_ref=False,
                target_fleet=fleet,
                target_drivers=drivers,
                target_sys_params=sys_params,
                target_cycle_dates=cycle_dates,
                target_config=SolverConfig(
                    use_rank_priority_mode=True,
                    time_limit_seconds=5.0,
                    num_search_workers=1,
                ),
                updated_crew_sizes={"102": 1},
                updated_driver_qual={"Alex": False, "Morgan": False},
                auth_context=denied_ctx,
            )

    # Manager solve with Rank-Prioritized mode ON and policy.enabled=True (default):
    # Must NOT touch st.session_state on _bg_loop and must favor Tier 1 Morgan (10) over Tier 2 Alex (4).
    monkeypatch.setattr(st, "session_state", _ForbiddenSessionState())
    with (
        patch.object(sp_mod, "init_db", AsyncMock()),
        patch.object(sp_mod, "get_db_session", _db_ctx),
    ):
        rank_res = await sp_mod._persist_and_sync_state_async(
            re_solve=True,
            anchor_ref=False,
            target_fleet=fleet,
            target_drivers=drivers,
            target_sys_params=sys_params,
            target_cycle_dates=cycle_dates,
            target_config=SolverConfig(
                use_rank_priority_mode=True,
                time_limit_seconds=5.0,
                num_search_workers=1,
            ),
            updated_crew_sizes={"102": 1},
            updated_driver_qual={"Alex": False, "Morgan": False},
            auth_context=_MGR_CTX,
        )

    assert rank_res is not None
    assert rank_res.status.startswith(("OPTIMAL", "FEASIBLE"))
    morgan_rank_shifts = sum(1 for a in rank_res.assignments if a.driver == "Morgan")
    alex_rank_shifts = sum(1 for a in rank_res.assignments if a.driver == "Alex")
    assert morgan_rank_shifts == 10
    assert alex_rank_shifts == 4

    # D-013c: Disabling ranking policy in DB falls back to Legacy Fair-Share even when config.use_rank_priority_mode=True
    await update_ranking_policy(
        RankingPolicyConfig(enabled=False),
        auth_context=_MGR_CTX,
        session_factory=session_factory,
    )
    with (
        patch.object(sp_mod, "init_db", AsyncMock()),
        patch.object(sp_mod, "get_db_session", _db_ctx),
    ):
        legacy_res = await sp_mod._persist_and_sync_state_async(
            re_solve=True,
            anchor_ref=False,
            target_fleet=fleet,
            target_drivers=drivers,
            target_sys_params=sys_params,
            target_cycle_dates=cycle_dates,
            target_config=SolverConfig(
                use_rank_priority_mode=True,
                time_limit_seconds=5.0,
                num_search_workers=1,
            ),
            updated_crew_sizes={"102": 1},
            updated_driver_qual={"Alex": False, "Morgan": False},
            auth_context=_MGR_CTX,
        )

    assert legacy_res is not None
    assert legacy_res.status.startswith(("OPTIMAL", "FEASIBLE"))
    morgan_legacy_shifts = sum(
        1 for a in legacy_res.assignments if a.driver == "Morgan"
    )
    alex_legacy_shifts = sum(1 for a in legacy_res.assignments if a.driver == "Alex")
    assert morgan_legacy_shifts == 7
    assert alex_legacy_shifts == 7


def test_build_next_block_schedule_for_stack_wires_db_rankings_and_enforces_rbac(
    tmp_path,
) -> None:
    """Task 9: `build_next_block_schedule_for_stack` enforces Manager RBAC and wires live DB `ranking_snapshots` respecting `D-013c`."""
    from sqlalchemy.ext.asyncio import create_async_engine

    from src.database import Base, CallOutRecordORM
    from src.history_store import run_async
    from src.models import get_hub_today
    from src.ranking_engine import RankingPolicyConfig
    from src.ranking_store import update_ranking_policy

    hub_today = get_hub_today()
    past_start = hub_today - timedelta(days=20)
    next_start = hub_today + timedelta(days=15)

    fleet = [
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=1)
    ]
    drivers = [
        DriverProfile(
            name="Alex",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=2,
            max_wkly=5,
            hard_min_wkly=1,
            target_2wk=7,
            target_w1=4,
            target_w2=3,
        ),
        DriverProfile(
            name="Morgan",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=2,
            max_wkly=5,
            hard_min_wkly=1,
            target_2wk=7,
            target_w1=3,
            target_w2=4,
        ),
    ]
    sys_params = SystemConstraintParams(
        total_driver_headcount=2,
        morning_drivers_headcount=2,
        afternoon_drivers_headcount=0,
    )
    latest_res = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.1,
        fleet=fleet,
        system_params=sys_params,
        cycle_dates=CycleDateConfig(
            week1_start=next_start - timedelta(days=14), cycle_length_days=14
        ),
        driver_profiles=drivers,
        assignments=[],
        grid_lookup={},
        driver_lookup={},
        config=SolverConfig(
            use_rank_priority_mode=True,
            time_limit_seconds=5.0,
            num_search_workers=1,
        ),
    )

    # RBAC: Unauthenticated and Driver are denied
    for denied_ctx in (_UNAUTH_CTX, _DRV_CTX):
        with pytest.raises(AuthorizationError):
            sm_mod.build_next_block_schedule_for_stack(
                latest_res,
                next_start,
                fleet=fleet,
                drivers=drivers,
                system_params=sys_params,
                config=latest_res.config,
                history_records=[],
                published_blocks=[],
                sync_30d_and_boosts=False,
                auth_context=denied_ctx,
            )

    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'stack_rank.db').as_posix()}"
    bg_engine = create_async_engine(db_url, future=True)
    bg_factory = async_sessionmaker(
        bind=bg_engine, class_=AsyncSession, expire_on_commit=False
    )

    @asynccontextmanager
    async def _bg_db_ctx():
        async with bg_factory() as sess:
            yield sess

    async def _seed_db() -> None:
        async with bg_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        hist_grid: dict[str, str] = {}
        for d_i in range(10):
            hist_grid[f"{d_i}|102|Morning"] = "Alex"
            hist_grid[f"{d_i}|103|Morning"] = "Morgan"
        async with bg_factory() as sess:
            sess.add(
                HistoricalCycleRecordORM(
                    record_id="hist-stack-rank-1",
                    cycle_label=f"Cycle: {past_start.isoformat()}",
                    saved_at=datetime.now(UTC).isoformat(),
                    driver_shift_counts={"Alex": 10, "Morgan": 10},
                    driver_targets={"Alex": 7, "Morgan": 7},
                    grid_lookup_serialized=hist_grid,
                    notes="",
                )
            )
            for co_idx in (1, 2):
                co_dt = past_start + timedelta(days=co_idx)
                sess.add(
                    CallOutRecordORM(
                        week_of=past_start.isoformat(),
                        day_idx=co_idx,
                        day_label=co_dt.strftime("%a %d"),
                        calendar_date=co_dt.isoformat(),
                        shift="Morning",
                        vehicle="102",
                        driver="Alex",
                        vacated_to_open=False,
                        is_excused=False,
                        incident_category="unexcused_callout",
                        notes="Unexcused absence",
                    )
                )
            await sess.commit()

    run_async(_seed_db())
    try:
        with (
            patch.object(sm_mod, "init_db", AsyncMock()),
            patch.object(sm_mod, "get_db_session", _bg_db_ctx),
        ):
            rank_stack = sm_mod.build_next_block_schedule_for_stack(
                latest_res,
                next_start,
                fleet=fleet,
                drivers=drivers,
                system_params=sys_params,
                config=SolverConfig(
                    use_rank_priority_mode=True,
                    time_limit_seconds=5.0,
                    num_search_workers=1,
                ),
                history_records=[],
                published_blocks=[],
                sync_30d_and_boosts=False,
                auth_context=_MGR_CTX,
            )
            assert rank_stack.status.startswith(("OPTIMAL", "FEASIBLE"))
            assert sum(1 for a in rank_stack.assignments if a.driver == "Morgan") == 10
            assert sum(1 for a in rank_stack.assignments if a.driver == "Alex") == 4

            # D-013c: policy.enabled=False disables rank priority in stack builder too
            run_async(
                update_ranking_policy(
                    RankingPolicyConfig(enabled=False),
                    auth_context=_MGR_CTX,
                    session_factory=bg_factory,
                )
            )
            legacy_stack = sm_mod.build_next_block_schedule_for_stack(
                latest_res,
                next_start,
                fleet=fleet,
                drivers=drivers,
                system_params=sys_params,
                config=SolverConfig(
                    use_rank_priority_mode=True,
                    time_limit_seconds=5.0,
                    num_search_workers=1,
                ),
                history_records=[],
                published_blocks=[],
                sync_30d_and_boosts=False,
                auth_context=_MGR_CTX,
            )
            assert legacy_stack.status.startswith(("OPTIMAL", "FEASIBLE"))
            assert sum(1 for a in legacy_stack.assignments if a.driver == "Morgan") == 7
            assert sum(1 for a in legacy_stack.assignments if a.driver == "Alex") == 7
    finally:
        run_async(bg_engine.dispose())


# ==============================================================================
# 11. TASK 9: PRIMARY CYCLE-DATE OVERLAP GUARD IN `_persist_and_sync_state_async`
# ==============================================================================


def _make_d008_lock_spied_db_ctx(
    session_factory: async_sessionmaker[AsyncSession],
    lock_events: list[tuple[str, int | None]],
):
    """Returns a `get_db_session` replacement that records D-008 `FOR UPDATE` locks."""

    @asynccontextmanager
    async def _spied_db_ctx():
        async with session_factory() as sess:
            orig_execute = sess.execute

            async def _wrapped_execute(statement, *args, **kwargs):
                if getattr(statement, "_for_update_arg", None) is not None:
                    compiled_str = str(
                        statement.compile(compile_kwargs={"literal_binds": True})
                    ).upper()
                    if "SYSTEM_CONSTRAINT_PARAMS" in compiled_str:
                        lock_events.append(("system_constraint_params", 1))
                    elif "ACTIVE_SCHEDULE_METADATA" in compiled_str:
                        meta_id: int | None = None
                        for cand in (1, 2, 3, 4, 5):
                            if (
                                f".ID = {cand}" in compiled_str
                                or f"ID = {cand}" in compiled_str
                            ):
                                meta_id = cand
                                break
                        lock_events.append(("active_schedule_metadata", meta_id))
                return await orig_execute(statement, *args, **kwargs)

            sess.execute = _wrapped_execute  # type: ignore[method-assign]
            yield sess

    return _spied_db_ctx


@pytest.mark.parametrize("re_solve", [False, True], ids=["save_only", "re_solve"])
@pytest.mark.asyncio
async def test_persist_and_sync_rejects_primary_overlap_with_stacked_block_zero_mutation(
    re_solve: bool,
    async_db_engine: AsyncEngine,
) -> None:
    """
    Task 9 (A1): Attempting to persist a Primary schedule whose `cycle_dates` overlaps
    an existing stacked block in `Meta(3)` fails closed with `ValueError` naming the
    conflicting block(s), locks in strict D-008 order (`SystemConstraintParamsORM(1) ->
    Meta(1) -> Meta(3)`), and leaves ZERO DB mutations verified on an independent session.
    """
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    fleet, drivers, sys_params, primary_cd, config, primary_res = _make_small_bundle(
        week1_start=date(2026, 10, 25), cycle_length_days=14
    )
    stacked_cd = CycleDateConfig(week1_start=date(2026, 11, 8), cycle_length_days=14)
    _, _, _, _, _, stacked_res = _make_small_bundle(
        week1_start=stacked_cd.week1_start, cycle_length_days=14
    )
    stacked_serialized = _serialize_schedule_result(
        stacked_res, block_label=f"Cycle: {stacked_cd.window_summary}"
    )
    original_saved_at = datetime(2026, 10, 25, 9, 0, tzinfo=UTC)

    async with session_factory() as seed_sess:
        seed_sess.add(SystemConstraintParamsORM.from_domain(sys_params, row_id=1))
        seed_sess.add(CycleDateConfigORM.from_domain(primary_cd, row_id=1))
        for idx, v in enumerate(fleet):
            seed_sess.add(VehicleSpecORM.from_domain(v, display_order=idx))
        await seed_sess.flush()
        for idx, d in enumerate(drivers):
            seed_sess.add(
                DriverProfileORM.from_domain(
                    d, roster_order=idx, valid_vehicle_ids={"102", "101"}
                )
            )
        await seed_sess.flush()
        seed_sess.add(AssignmentRecordORM.from_domain(primary_res.assignments[0]))
        seed_sess.add(
            ActiveScheduleMetadataORM(
                id=PRIMARY_ACTIVE_META_ID,
                status="OPTIMAL",
                objective_value=10.0,
                solve_time_seconds=0.1,
                grid_lookup_serialized={"3|102|Morning": "Alex"},
                driver_lookup_serialized={"Alex|3": ["Morning", "102"]},
                saved_at=original_saved_at,
            )
        )
        seed_sess.add(
            ActiveScheduleMetadataORM(
                id=STACKED_BLOCKS_META_ID,
                status="STACKED_BLOCKS (1)",
                objective_value=0.0,
                solve_time_seconds=0.0,
                grid_lookup_serialized={
                    PAYLOAD_JSON_KEY: json.dumps({"blocks": [stacked_serialized]})
                },
                driver_lookup_serialized={},
                saved_at=original_saved_at,
            )
        )
        seed_sess.add(
            ActiveScheduleMetadataORM(
                id=EMAIL_SETTINGS_META_ID,
                status="SETTINGS",
                objective_value=0.0,
                solve_time_seconds=0.0,
                grid_lookup_serialized={
                    PAYLOAD_JSON_KEY: json.dumps(
                        {
                            "custom_driver_emails": {"Alex": "alex@example.com"},
                            "smtp_config": {},
                            "vehicle_crew_sizes": {"102": 1, "101": 2},
                            "driver_two_person_qualified": {
                                "Alex": True,
                                "Taylor": False,
                            },
                            "driver_fill_in": {"Alex": False, "Taylor": False},
                        }
                    )
                },
                driver_lookup_serialized={},
                saved_at=original_saved_at,
            )
        )
        await seed_sess.commit()

    lock_events: list[tuple[str, int | None]] = []
    spied_db_ctx = _make_d008_lock_spied_db_ctx(session_factory, lock_events)

    # Candidate Primary cycle (Nov 01 – Nov 14) overlaps stacked block (Nov 08 – Nov 21) by 7 days
    overlapping_cd = CycleDateConfig(
        week1_start=date(2026, 11, 1), cycle_length_days=14
    )
    mutated_sys_params = SystemConstraintParams(
        total_driver_headcount=99,
        morning_drivers_headcount=50,
        afternoon_drivers_headcount=49,
    )
    mutated_drivers = [
        DriverProfile(
            name="Alex",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=4,
            max_wkly=5,
            target_2wk=9,
            target_w1=5,
            target_w2=4,
            two_person_qualified=True,
        ),
        drivers[1],
    ]
    _, _, _, _, _, fake_solved_res = _make_small_bundle(
        week1_start=overlapping_cd.week1_start, cycle_length_days=14
    )
    fake_solved_res.assignments = [
        AssignmentRecord(
            day_idx=0,
            week_num=1,
            day_label="Sun 01st",
            calendar_date="2026-11-01",
            vehicle="102",
            shift="Morning",
            driver="Taylor",
        )
    ]
    fake_solved_res.grid_lookup = {(0, "102", "Morning"): "Taylor"}
    fake_solved_res.driver_lookup = {("Taylor", 0): ("Morning", "102")}

    with (
        patch.object(sp_mod, "init_db", AsyncMock()),
        patch.object(sp_mod, "get_db_session", spied_db_ctx),
        patch.object(
            sp_mod.FleetScheduleSolver,
            "solve",
            lambda self, anchor_to_reference=False: fake_solved_res,
        ),
        pytest.raises(ValueError) as exc_info,
    ):
        await sp_mod._persist_and_sync_state_async(
            re_solve=re_solve,
            anchor_ref=False,
            target_fleet=fleet,
            target_drivers=mutated_drivers,
            target_sys_params=mutated_sys_params,
            target_cycle_dates=overlapping_cd,
            target_config=config,
            updated_crew_sizes={"102": 2, "101": 1},
            updated_driver_qual={"Alex": False, "Taylor": True},
            auth_context=_MGR_CTX,
        )

    err_msg = str(exc_info.value)
    assert overlapping_cd.window_summary in err_msg
    assert stacked_cd.window_summary in err_msg
    assert "7 days" in err_msg

    # D-008 canonical ascending lock order up to Meta(3), failing closed before Meta(5)
    assert lock_events == [
        ("system_constraint_params", 1),
        ("active_schedule_metadata", 1),
        ("active_schedule_metadata", 3),
    ]

    # Verify ZERO DB mutations on an independent session
    async with session_factory() as verify_sess:
        cd_row = await verify_sess.get(CycleDateConfigORM, 1)
        assert cd_row is not None
        assert cd_row.week1_start == date(2026, 10, 25)

        sp_row = await verify_sess.get(SystemConstraintParamsORM, 1)
        assert sp_row is not None
        assert sp_row.total_driver_headcount == 2

        alex_row = await verify_sess.get(DriverProfileORM, "Alex")
        assert alex_row is not None
        assert alex_row.min_wkly == 3

        assigns = (
            (await verify_sess.execute(select(AssignmentRecordORM))).scalars().all()
        )
        assert len(assigns) == 1
        assert assigns[0].day_idx == 3
        assert assigns[0].driver == "Alex"
        assert assigns[0].vehicle == "102"

        meta1 = await verify_sess.get(ActiveScheduleMetadataORM, PRIMARY_ACTIVE_META_ID)
        assert meta1 is not None
        assert meta1.status == "OPTIMAL"
        assert meta1.grid_lookup_serialized == {"3|102|Morning": "Alex"}
        assert meta1.driver_lookup_serialized == {"Alex|3": ["Morning", "102"]}
        assert sp_mod._normalize_utc_dt(meta1.saved_at) == original_saved_at

        meta3 = await verify_sess.get(ActiveScheduleMetadataORM, STACKED_BLOCKS_META_ID)
        assert meta3 is not None
        decoded3 = json.loads(meta3.grid_lookup_serialized[PAYLOAD_JSON_KEY])
        assert len(decoded3["blocks"]) == 1
        assert decoded3["blocks"][0]["block_id"] == "2026-11-08"

        meta5 = await verify_sess.get(ActiveScheduleMetadataORM, EMAIL_SETTINGS_META_ID)
        assert meta5 is not None
        decoded5 = json.loads(meta5.grid_lookup_serialized[PAYLOAD_JSON_KEY])
        assert decoded5["vehicle_crew_sizes"] == {"102": 1, "101": 2}
        assert decoded5["driver_two_person_qualified"] == {
            "Alex": True,
            "Taylor": False,
        }


@pytest.mark.asyncio
async def test_persist_and_sync_names_multiple_overlapping_stacked_blocks_and_allows_non_overlapping(
    async_db_engine: AsyncEngine,
) -> None:
    """
    Task 9 (A1): Verifies `_persist_and_sync_state_async`:
    1. Names ALL conflicting stacked blocks when a candidate Primary window overlaps multiple
       stacked blocks in `Meta(3)`, with zero DB mutations.
    2. Succeeds cleanly (preserving D-008 lock order `SystemConstraintParamsORM(1) -> Meta(1) ->
       Meta(3) -> Meta(5)`) when the candidate Primary window does not overlap any stacked block.
    """
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    fleet, drivers, sys_params, initial_cd, config, _ = _make_small_bundle(
        week1_start=date(2026, 9, 27), cycle_length_days=14
    )
    stk_a_cd = CycleDateConfig(week1_start=date(2026, 10, 11), cycle_length_days=14)
    stk_b_cd = CycleDateConfig(week1_start=date(2026, 11, 1), cycle_length_days=14)
    _, _, _, _, _, stk_a_res = _make_small_bundle(week1_start=stk_a_cd.week1_start)
    _, _, _, _, _, stk_b_res = _make_small_bundle(week1_start=stk_b_cd.week1_start)
    stk_a_ser = _serialize_schedule_result(stk_a_res, block_label="Stacked A")
    stk_b_ser = _serialize_schedule_result(stk_b_res, block_label="Stacked B")

    async with session_factory() as seed_sess:
        seed_sess.add(SystemConstraintParamsORM.from_domain(sys_params, row_id=1))
        seed_sess.add(CycleDateConfigORM.from_domain(initial_cd, row_id=1))
        for idx, v in enumerate(fleet):
            seed_sess.add(VehicleSpecORM.from_domain(v, display_order=idx))
        await seed_sess.flush()
        for idx, d in enumerate(drivers):
            seed_sess.add(
                DriverProfileORM.from_domain(
                    d, roster_order=idx, valid_vehicle_ids={"102", "101"}
                )
            )
        await seed_sess.flush()
        seed_sess.add(
            ActiveScheduleMetadataORM(
                id=PRIMARY_ACTIVE_META_ID,
                status="OPTIMAL",
                grid_lookup_serialized={"3|102|Morning": "Alex"},
                driver_lookup_serialized={"Alex|3": ["Morning", "102"]},
                saved_at=datetime.now(UTC),
            )
        )
        seed_sess.add(
            ActiveScheduleMetadataORM(
                id=STACKED_BLOCKS_META_ID,
                status="STACKED_BLOCKS (2)",
                grid_lookup_serialized={
                    PAYLOAD_JSON_KEY: json.dumps({"blocks": [stk_a_ser, stk_b_ser]})
                },
                driver_lookup_serialized={},
                saved_at=datetime.now(UTC),
            )
        )
        await seed_sess.commit()

    lock_events: list[tuple[str, int | None]] = []
    spied_db_ctx = _make_d008_lock_spied_db_ctx(session_factory, lock_events)

    # 1. Candidate Oct 20 – Nov 02 overlaps BOTH Stacked A (Oct 11 – Oct 24) and Stacked B (Nov 01 – Nov 14)
    multi_overlap_cd = CycleDateConfig(
        week1_start=date(2026, 10, 20), cycle_length_days=14
    )
    with (
        patch.object(sp_mod, "init_db", AsyncMock()),
        patch.object(sp_mod, "get_db_session", spied_db_ctx),
        pytest.raises(ValueError) as exc_info,
    ):
        await sp_mod._persist_and_sync_state_async(
            re_solve=False,
            anchor_ref=False,
            target_fleet=fleet,
            target_drivers=drivers,
            target_sys_params=sys_params,
            target_cycle_dates=multi_overlap_cd,
            target_config=config,
            updated_crew_sizes={"102": 1, "101": 2},
            updated_driver_qual={"Alex": True, "Taylor": False},
            auth_context=_MGR_CTX,
        )

    err_msg = str(exc_info.value)
    assert stk_a_cd.window_summary in err_msg
    assert stk_b_cd.window_summary in err_msg

    async with session_factory() as check_unchanged:
        cd_row = await check_unchanged.get(CycleDateConfigORM, 1)
        assert cd_row is not None
        assert cd_row.week1_start == date(2026, 9, 27)

    # 2. Non-overlapping candidate immediately after Stacked B (Nov 15 – Nov 28) succeeds cleanly
    lock_events.clear()
    non_overlap_cd = CycleDateConfig(
        week1_start=date(2026, 11, 15), cycle_length_days=14
    )
    with (
        patch.object(sp_mod, "init_db", AsyncMock()),
        patch.object(sp_mod, "get_db_session", spied_db_ctx),
    ):
        await sp_mod._persist_and_sync_state_async(
            re_solve=False,
            anchor_ref=False,
            target_fleet=fleet,
            target_drivers=drivers,
            target_sys_params=sys_params,
            target_cycle_dates=non_overlap_cd,
            target_config=config,
            updated_crew_sizes={"102": 1, "101": 2},
            updated_driver_qual={"Alex": True, "Taylor": False},
            auth_context=_MGR_CTX,
        )

    assert lock_events == [
        ("system_constraint_params", 1),
        ("active_schedule_metadata", 1),
        ("active_schedule_metadata", 3),
        ("active_schedule_metadata", 5),
    ]

    async with session_factory() as check_updated:
        cd_row = await check_updated.get(CycleDateConfigORM, 1)
        assert cd_row is not None
        assert cd_row.week1_start == date(2026, 11, 15)
        meta3 = await check_updated.get(
            ActiveScheduleMetadataORM, STACKED_BLOCKS_META_ID
        )
        assert meta3 is not None
        decoded3 = json.loads(meta3.grid_lookup_serialized[PAYLOAD_JSON_KEY])
        assert [b["block_id"] for b in decoded3["blocks"]] == [
            "2026-10-11",
            "2026-11-01",
        ]
