"""Test Harness 5: Server-Side RBAC, Atomic History/Schedule Writes, Reset Scoping & Attendance."""

from __future__ import annotations

import json
import os
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
import streamlit as st
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

import src.attendance_service as att_mod
import src.database as db_mod
import src.history_store as hs_mod
import src.schedule_manager as sm_mod
from src.auth import AuthContext, AuthorizationError
from src.database import (
    ARCHIVE_SNAPSHOTS_META_ID,
    DRAFT_SANDBOX_META_ID,
    EMAIL_SETTINGS_META_ID,
    PAYLOAD_JSON_KEY,
    PRIMARY_ACTIVE_META_ID,
    STACKED_BLOCKS_META_ID,
    ActiveScheduleMetadataORM,
    AssignmentRecordORM,
    HistoricalCycleRecordORM,
    TardinessRecordORM,
)
from src.default_data import (
    build_control_panel_baseline_result,
    get_default_drivers,
    get_default_fleet,
)
from src.history_store import (
    _update_historical_record_counts_in_db,
    archive_current_schedule,
    load_schedule_history,
    reset_persistent_app_state,
    save_history_records,
    save_persistent_app_state,
)
from src.models import (
    SEAT_2_SUFFIX,
    AssignmentRecord,
    CycleDateConfig,
    DriverProfile,
    HistoricalCycleRecord,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
)
from src.serialization import _serialize_schedule_result
from src.swap_routes import CallOutRecordResponse
from tests.conftest import AttrDict

_MGR_CTX = AuthContext.manager("fleet.manager@example.com")
_DRV_CTX = AuthContext.driver(
    passcode_version=1,
    driver_name="Alex",
    driver_pin_verified=True,
    driver_pin_version=1,
)
_UNAUTH_CTX = AuthContext.unauthenticated()


def _make_baseline_bundle(
    week1_start: date = date(2026, 10, 25),
) -> tuple[
    list[VehicleSpec],
    list[DriverProfile],
    SystemConstraintParams,
    CycleDateConfig,
    SolverConfig,
    ScheduleResult,
]:
    fleet = get_default_fleet()
    drivers = get_default_drivers()
    sys_params = SystemConstraintParams()
    cycle_dates = CycleDateConfig(week1_start=week1_start)
    config = SolverConfig()
    res = build_control_panel_baseline_result(
        fleet, drivers, sys_params, cycle_dates, config
    )
    return fleet, drivers, sys_params, cycle_dates, config, res


# ==============================================================================
# 1. HISTORY STORE: RBAC MATRIX, RESET SCOPING, ILIKE SAFETY & ARCHIVE REFUSALS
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
async def test_history_store_writes_and_resets_role_matrix(
    role_label: str,
    ctx: AuthContext,
    expected_allowed: bool,
    async_db_session: AsyncSession,
) -> None:
    """Allowed + denied role checks across all privileged `src/history_store.py` mutations."""
    fleet, drivers, sys_params, cycle_dates, config, res = _make_baseline_bundle()

    # Seed one historical record under manager context so update/reset targets exist
    seeded_rec = await archive_current_schedule(
        res,
        cycle_label="Seed Cycle Oct 25",
        session=async_db_session,
        auth_context=_MGR_CTX,
    )
    await async_db_session.commit()

    if expected_allowed:
        await save_persistent_app_state(
            fleet,
            drivers,
            sys_params,
            cycle_dates,
            config,
            res,
            session=async_db_session,
            auth_context=ctx,
        )
        archived = await archive_current_schedule(
            res,
            cycle_label="Manager Cycle Nov 8",
            session=async_db_session,
            auth_context=ctx,
        )
        updated = await _update_historical_record_counts_in_db(
            seeded_rec.record_id,
            {"Alex": 9},
            {"Alex": 8},
            "Adjusted by manager",
            session=async_db_session,
            auth_context=ctx,
        )
        assert updated.driver_shift_counts["Alex"] == 9
        await save_history_records(
            [archived, updated], session=async_db_session, auth_context=ctx
        )
        await reset_persistent_app_state(session=async_db_session, auth_context=ctx)
    else:
        with pytest.raises(AuthorizationError):
            await save_persistent_app_state(
                fleet,
                drivers,
                sys_params,
                cycle_dates,
                config,
                res,
                session=async_db_session,
                auth_context=ctx,
            )
        with pytest.raises(AuthorizationError):
            await archive_current_schedule(
                res,
                cycle_label="Unauthorized Cycle",
                session=async_db_session,
                auth_context=ctx,
            )
        with pytest.raises(AuthorizationError):
            await _update_historical_record_counts_in_db(
                seeded_rec.record_id,
                {"Alex": 0},
                {"Alex": 8},
                "Tampered",
                session=async_db_session,
                auth_context=ctx,
            )
        with pytest.raises(AuthorizationError):
            await save_history_records([], session=async_db_session, auth_context=ctx)
        with pytest.raises(AuthorizationError):
            await reset_persistent_app_state(session=async_db_session, auth_context=ctx)


@pytest.mark.asyncio
async def test_factory_reset_preserves_metadata_rows_2_through_5_and_respects_caller_session(
    async_db_session: AsyncSession,
) -> None:
    """Verifies `reset_persistent_app_state` deletes only `id=1`, preserves `id=2..5`, and flushes without committing."""
    fleet, drivers, sys_params, cycle_dates, config, res = _make_baseline_bundle()
    await save_persistent_app_state(
        fleet,
        drivers,
        sys_params,
        cycle_dates,
        config,
        res,
        session=async_db_session,
        auth_context=_MGR_CTX,
    )
    for row_id, label in (
        (DRAFT_SANDBOX_META_ID, "DRAFT"),
        (STACKED_BLOCKS_META_ID, "STACKED"),
        (ARCHIVE_SNAPSHOTS_META_ID, "ARCHIVE"),
        (EMAIL_SETTINGS_META_ID, "SETTINGS"),
    ):
        async_db_session.add(
            ActiveScheduleMetadataORM(
                id=row_id,
                status=label,
                grid_lookup_serialized={
                    PAYLOAD_JSON_KEY: json.dumps({"marker": label})
                },
                driver_lookup_serialized={},
                saved_at=datetime.now(UTC),
            )
        )
    await async_db_session.commit()

    with patch.object(
        async_db_session, "commit", wraps=async_db_session.commit
    ) as spy_commit:
        await reset_persistent_app_state(
            session=async_db_session, auth_context=_MGR_CTX
        )
        assert spy_commit.await_count == 0

    await async_db_session.commit()

    assert (
        await async_db_session.get(ActiveScheduleMetadataORM, PRIMARY_ACTIVE_META_ID)
        is None
    )
    for preserved_id in (
        DRAFT_SANDBOX_META_ID,
        STACKED_BLOCKS_META_ID,
        ARCHIVE_SNAPSHOTS_META_ID,
        EMAIL_SETTINGS_META_ID,
    ):
        assert (
            await async_db_session.get(ActiveScheduleMetadataORM, preserved_id)
            is not None
        )


@pytest.mark.asyncio
async def test_history_refuses_deleted_record_updates_archived_overwrite_and_ilike_wildcards(
    async_db_session: AsyncSession,
) -> None:
    """Verifies refusal on deleted/archived history IDs, `func.lower() ==` wildcard safety, and UTC timestamps."""
    assert hs_mod.run_async is db_mod.run_async

    _, _, _, _, _, res = _make_baseline_bundle()
    rec1 = await archive_current_schedule(
        res,
        cycle_label="Cycle Nov 8 – Nov 21",
        notes="Original",
        session=async_db_session,
        auth_context=_MGR_CTX,
    )
    await async_db_session.commit()

    # Timestamp stored in UTC ISO-8601
    parsed_ts = datetime.fromisoformat(rec1.saved_at)
    assert parsed_ts.tzinfo is not None

    # ILIKE wildcard label (`%` and `_`) must NOT match or overwrite "Cycle Nov 8 – Nov 21"
    wildcard_rec = await archive_current_schedule(
        res,
        cycle_label="Cycle %",
        notes="Wildcard label",
        overwrite_matching_label=True,
        session=async_db_session,
        auth_context=_MGR_CTX,
    )
    await async_db_session.commit()
    assert wildcard_rec.record_id != rec1.record_id
    all_hist = await load_schedule_history(
        session=async_db_session, auth_context=_MGR_CTX
    )
    labels = {h.cycle_label for h in all_hist}
    assert "Cycle Nov 8 – Nov 21" in labels
    assert "Cycle %" in labels

    # Refuses overwriting an existing archived cycle when overwrite_matching_label=False
    with pytest.raises(ValueError, match="already exists"):
        await archive_current_schedule(
            res,
            cycle_label="cycle nov 8 – nov 21",
            overwrite_matching_label=False,
            session=async_db_session,
            auth_context=_MGR_CTX,
        )

    # Deleting a record and attempting to update its counts raises LookupError
    row_to_delete = await async_db_session.get(
        HistoricalCycleRecordORM, wildcard_rec.record_id
    )
    assert row_to_delete is not None
    await async_db_session.delete(row_to_delete)
    await async_db_session.commit()

    with pytest.raises(LookupError, match="not found or has been deleted"):
        await _update_historical_record_counts_in_db(
            wildcard_rec.record_id,
            {"Alex": 5},
            {"Alex": 8},
            "Should fail",
            session=async_db_session,
            auth_context=_MGR_CTX,
        )


# ==============================================================================
# 2. SCHEDULE MANAGER: ZERO PIN CACHING, HYDRATION GATE & ATOMIC ACTIVATION
# ==============================================================================


@pytest.mark.parametrize(
    ("role_label", "ctx", "expect_manager_hydrated"),
    [
        ("unauthenticated", _UNAUTH_CTX, False),
        ("driver", _DRV_CTX, False),
        ("manager", _MGR_CTX, True),
    ],
)
def test_schedule_manager_hydration_gates_manager_only_data_and_never_caches_pin(
    role_label: str,
    ctx: AuthContext,
    expect_manager_hydrated: bool,
    fake_session_state: AttrDict,
) -> None:
    """Verifies non-managers never hydrate drafts, emails, SMTP config, archives, or plaintext PINs."""
    fleet, drivers, sys_params, cycle_dates, config, res = _make_baseline_bundle()
    fake_session_state["manager_access_pin"] = "stale-plaintext-pin"
    fake_session_state["custom_driver_emails"] = {"Alex": "preexisting@example.com"}
    fake_session_state["persisted_smtp_config"] = {"host": "smtp.internal.example"}
    fake_session_state["email_dispatch_log"] = [{"subject": "Secret"}]
    fake_session_state["draft_payload"] = {"block_label": "Private Draft"}

    fake_extended = (
        {"block_label": "Private Manager Draft"},
        [{"block_id": "2026-11-08", "cycle_dates": {"week1_start": "2026-11-08"}}],
        {"cycle-1": {"block_label": "Archived"}},
        {
            "custom_driver_emails": {"Alex": "alex@fleet.example"},
            "smtp_config": {"host": "smtp.gmail.com", "password": "leaked-password"},
            "email_dispatch_log": [{"subject": "Dispatch Broadcast"}],
            "vehicle_crew_sizes": {"102": 2},
            "driver_two_person_qualified": {"Alex": True},
        },
    )

    def _run_sync(coro):
        coro.close()
        if coro.__name__ == "_load_extended_state_from_db":
            return fake_extended
        if coro.__name__ == "load_recent_email_dispatch_logs":
            return [
                {
                    "subject": "ORM Dispatch Broadcast",
                    "timestamp": "2026-10-25T10:00:00+00:00",
                }
            ]
        if coro.__name__ == "_execute_list_swaps":
            return []
        raise AssertionError(f"Unexpected coroutine {coro.__name__}")

    with (
        patch.object(st, "session_state", fake_session_state),
        patch.object(st, "secrets", {}),
        patch.dict(
            os.environ,
            {
                "DESIGNATED_MANAGER_EMAILS": "fleet.manager@example.com",
                "MANAGER_PIN": "556677",
            },
            clear=False,
        ),
        patch.object(sm_mod, "run_async", side_effect=_run_sync) as mock_run_async,
        patch.object(
            sm_mod,
            "load_persistent_app_state_sync",
            return_value=(fleet, drivers, sys_params, cycle_dates, config, res),
        ) as mock_load_state,
        patch.object(
            sm_mod,
            "load_schedule_history_sync",
            return_value=[
                HistoricalCycleRecord(
                    record_id="hist-1",
                    cycle_label="Prior",
                    saved_at="2026-10-24T00:00:00+00:00",
                    driver_shift_counts={},
                    driver_targets={},
                    grid_lookup_serialized={},
                )
            ],
        ) as mock_load_hist,
    ):
        sm_mod._init_session_state(auth_context=ctx)

        # Plaintext PIN must NEVER exist in session_state for ANY role
        assert "manager_access_pin" not in fake_session_state

        if expect_manager_hydrated:
            assert fake_session_state.draft_payload == {
                "block_label": "Private Manager Draft"
            }
            assert fake_session_state.custom_driver_emails == {
                "Alex": "alex@fleet.example"
            }
            assert fake_session_state.persisted_smtp_config == {
                "host": "smtp.gmail.com"
            }
            assert "password" not in fake_session_state.persisted_smtp_config
            assert (
                fake_session_state.email_dispatch_log[0]["subject"]
                == "ORM Dispatch Broadcast"
            )
            assert len(fake_session_state.history_records) == 1
            mock_load_hist.assert_called_once()
        else:
            assert fake_session_state.draft_payload is None
            assert fake_session_state.archive_snapshots_map == {}
            assert fake_session_state.history_records == []
            assert "custom_driver_emails" not in fake_session_state
            assert "persisted_smtp_config" not in fake_session_state
            assert "email_dispatch_log" not in fake_session_state
            assert "designated_manager_emails" not in fake_session_state
            mock_load_hist.assert_not_called()
            if ctx.is_unauthenticated:
                mock_load_state.assert_not_called()
                mock_run_async.assert_not_called()
                assert "schedule_result" not in fake_session_state
                assert fake_session_state.initialized_from_disk is False


@pytest.mark.parametrize(
    ("role_label", "ctx"),
    [
        ("unauthenticated", _UNAUTH_CTX),
        ("driver", _DRV_CTX),
    ],
)
def test_schedule_manager_mutations_denied_for_non_managers(
    role_label: str,
    ctx: AuthContext,
    fake_session_state: AttrDict,
) -> None:
    """Verifies Unauthenticated and Driver roles are denied on all schedule_manager mutations."""
    fleet, drivers, _, _, _, res = _make_baseline_bundle()
    fake_session_state.fleet = fleet
    fake_session_state.drivers = drivers
    fake_session_state.schedule_result = res

    with patch.object(st, "session_state", fake_session_state):
        with pytest.raises(AuthorizationError):
            sm_mod._add_or_update_stacked_schedule_block(res, auth_context=ctx)
        with pytest.raises(AuthorizationError):
            sm_mod._remove_stacked_schedule_block("2026-11-08", auth_context=ctx)
        with pytest.raises(AuthorizationError):
            sm_mod._activate_schedule_result_as_primary(res, auth_context=ctx)
        with pytest.raises(AuthorizationError):
            sm_mod._apply_imported_excel_schedule(res, False, "", "", auth_context=ctx)


@pytest.mark.asyncio
async def test_activate_schedule_result_as_primary_single_transaction_and_seat2_persistence(
    async_db_engine: AsyncEngine,
    fake_session_state: AttrDict,
) -> None:
    """Verifies manager activation runs in 1 atomic transaction with Seat 2 persisted and zero duplicate wipes."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    commit_count = 0

    @asynccontextmanager
    async def _tracked_db_session():
        nonlocal commit_count
        async with session_factory() as session:
            orig_commit = session.commit

            async def _counted_commit() -> None:
                nonlocal commit_count
                commit_count += 1
                await orig_commit()

            session.commit = _counted_commit  # type: ignore[method-assign]
            yield session

    fleet, drivers, sys_params, _cd_old, cfg, outgoing_res = _make_baseline_bundle(
        date(2026, 10, 25)
    )
    target_cd = CycleDateConfig(week1_start=date(2026, 11, 8))
    target_res = build_control_panel_baseline_result(
        fleet, drivers, sys_params, target_cd, cfg
    )
    # Add an explicit 2-crew Afternoon (Seat 2) assignment to confirm single-pass Seat 2 persistence
    seat2_shift = f"Afternoon{SEAT_2_SUFFIX}"
    target_res.assignments.append(
        AssignmentRecord(
            day_idx=0,
            week_num=1,
            day_label="Sun 8th",
            calendar_date="2026-11-08",
            vehicle="102",
            shift=seat2_shift,
            driver="Dana",
        )
    )
    target_res.grid_lookup[(0, "102", seat2_shift)] = "Dana"

    # Seed stacked blocks (`id=3`) containing the target block to confirm atomic pruning
    async with session_factory() as seed_sess:
        seed_sess.add(
            ActiveScheduleMetadataORM(
                id=STACKED_BLOCKS_META_ID,
                status="STACKED_BLOCKS (1)",
                grid_lookup_serialized={
                    PAYLOAD_JSON_KEY: json.dumps(
                        {
                            "blocks": [
                                _serialize_schedule_result(
                                    target_res, block_label="Next"
                                )
                            ]
                        }
                    )
                },
                driver_lookup_serialized={},
                saved_at=datetime.now(UTC),
            )
        )
        await seed_sess.commit()

    fake_session_state.schedule_result = outgoing_res
    fake_session_state.fleet = fleet
    fake_session_state.drivers = drivers

    captured_coro: list[object] = []

    def _capture_coro(coro):
        captured_coro.append(coro)

    with (
        patch.object(st, "session_state", fake_session_state),
        patch.object(sm_mod, "init_db", AsyncMock()),
        patch.object(sm_mod, "get_db_session", _tracked_db_session),
        patch.object(sm_mod, "run_async", side_effect=_capture_coro),
        patch.object(sm_mod, "_refresh_session_cache_from_db") as mock_refresh,
    ):
        sm_mod._activate_schedule_result_as_primary(
            target_res,
            archive_outgoing=True,
            outgoing_label="Outgoing Oct 25",
            remove_from_stacked_if_present=True,
            auth_context=_MGR_CTX,
        )
        assert len(captured_coro) == 1
        await captured_coro[0]  # type: ignore[misc]
        mock_refresh.assert_called_once()

    # Entire activation (archive + snapshot + crew meta + primary assignments + stacked prune) in 1 commit
    assert commit_count == 1

    async with session_factory() as verify_sess:
        assign_rows = (
            (await verify_sess.execute(select(AssignmentRecordORM))).scalars().all()
        )
        assert any(r.shift == seat2_shift and r.driver == "Dana" for r in assign_rows)

        meta1 = await verify_sess.get(ActiveScheduleMetadataORM, PRIMARY_ACTIVE_META_ID)
        assert meta1 is not None
        assert meta1.saved_at is not None

        meta3 = await verify_sess.get(ActiveScheduleMetadataORM, STACKED_BLOCKS_META_ID)
        assert meta3 is not None
        stk_payload = json.loads(meta3.grid_lookup_serialized[PAYLOAD_JSON_KEY])
        assert stk_payload["blocks"] == []

        hist_rows = (
            (await verify_sess.execute(select(HistoricalCycleRecordORM)))
            .scalars()
            .all()
        )
        assert any(h.cycle_label == "Outgoing Oct 25" for h in hist_rows)


# ==============================================================================
# 3. ATTENDANCE SERVICE: RBAC MATRIX, MULTI-SHIFT DAYS, FORMER DRIVERS & TIMEZONE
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
async def test_attendance_service_role_matrix(
    role_label: str,
    ctx: AuthContext,
    expected_allowed: bool,
    async_db_session: AsyncSession,
    fake_session_state: AttrDict,
) -> None:
    """Allowed + denied role checks across tardiness CRUD and rolling 60-day analytics."""
    fleet, drivers, _, _, _, res = _make_baseline_bundle()
    fake_session_state.fleet = fleet
    fake_session_state.drivers = drivers
    fake_session_state.schedule_result = res
    fake_session_state.stacked_blocks_raw = []
    fake_session_state.history_records = []
    fake_session_state.archive_snapshots_map = {}

    if expected_allowed:
        created = await att_mod._db_record_tardiness(
            "2026-10-25",
            "Alex",
            "102",
            "Morning",
            day_idx=0,
            notes="10 min late",
            session=async_db_session,
            auth_context=ctx,
        )
        assert created["driver"] == "Alex"
        listed = await att_mod._db_list_tardiness_records(
            session=async_db_session, auth_context=ctx
        )
        assert len(listed) == 1
        await att_mod._db_delete_tardiness_record(
            "2026-10-25",
            "Alex",
            "102",
            "Morning",
            session=async_db_session,
            auth_context=ctx,
        )
        assert (
            await att_mod._db_list_tardiness_records(
                session=async_db_session, auth_context=ctx
            )
            == []
        )

        with patch.object(st, "session_state", fake_session_state):
            blocks = att_mod._collect_all_schedule_blocks_for_analytics(
                auth_context=ctx
            )
            assert len(blocks) == 1
            att_mod._get_driver_scheduled_dates_list("Alex", blocks, auth_context=ctx)
            att_mod._find_driver_shift_on_date(
                "Alex", "2026-10-25", blocks, auth_context=ctx
            )
    else:
        with pytest.raises(AuthorizationError):
            await att_mod._db_record_tardiness(
                "2026-10-25",
                "Alex",
                "102",
                "Morning",
                session=async_db_session,
                auth_context=ctx,
            )
        with pytest.raises(AuthorizationError):
            await att_mod._db_list_tardiness_records(
                session=async_db_session, auth_context=ctx
            )
        with pytest.raises(AuthorizationError):
            await att_mod._db_delete_tardiness_record(
                "2026-10-25",
                "Alex",
                "102",
                "Morning",
                session=async_db_session,
                auth_context=ctx,
            )
        with patch.object(st, "session_state", fake_session_state):
            with pytest.raises(AuthorizationError):
                att_mod._collect_all_schedule_blocks_for_analytics(auth_context=ctx)
            with pytest.raises(AuthorizationError):
                att_mod._compute_rolling_callout_metrics(auth_context=ctx)
            with pytest.raises(AuthorizationError):
                att_mod._find_driver_shift_on_date(
                    "Alex", "2026-10-25", [], auth_context=ctx
                )
            with pytest.raises(AuthorizationError):
                att_mod._get_driver_scheduled_dates_list("Alex", [], auth_context=ctx)


@pytest.mark.asyncio
async def test_attendance_multi_shift_same_day_former_drivers_and_pacific_utc_timestamps(
    async_db_session: AsyncSession,
    fake_session_state: AttrDict,
) -> None:
    """
    Verifies:
    1. Multi-shift same-day assignments (Morning + Afternoon) are keyed by `(date, driver, shift)`.
    2. Former drivers removed from the current roster are still counted in fleet totals & `driver_rows`.
    3. Rolling cutoffs use `America/Los_Angeles` date while DB writes use UTC `TIMESTAMPTZ`.
    """
    # Simulate 2026-10-26 03:00 UTC -> still 2026-10-25 20:00 in America/Los_Angeles
    fixed_pacific_today = date(2026, 10, 25)
    cycle_dates = CycleDateConfig(week1_start=fixed_pacific_today, cycle_length_days=14)
    fleet = [VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2)]
    active_driver = DriverProfile(
        name="Alex",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=7,
        min_wkly=3,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
    )
    primary_res = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.1,
        fleet=fleet,
        system_params=SystemConstraintParams(),
        cycle_dates=cycle_dates,
        driver_profiles=[active_driver],
        assignments=[],
        grid_lookup={
            # Alex works BOTH Morning AND Afternoon on 2026-10-25 (Day 0)
            (0, "102", "Morning"): "Alex",
            (0, "102", "Afternoon"): "Alex",
            # Future day 1 (2026-10-26) must be excluded when include_future_cycle_days=False
            (1, "102", "Morning"): "Alex",
        },
        driver_lookup={},
        config=SolverConfig(),
    )

    # DB tardiness write uses UTC timestamp
    await att_mod._db_record_tardiness(
        "2026-10-25",
        "Alex",
        "102",
        "Afternoon",
        day_idx=0,
        notes="Late for PM double",
        session=async_db_session,
        auth_context=_MGR_CTX,
    )
    await async_db_session.commit()
    tardy_row = (
        (await async_db_session.execute(select(TardinessRecordORM))).scalars().first()
    )
    assert tardy_row is not None
    assert tardy_row.created_at is not None

    # Former driver "Samira" (no longer in primary_res.driver_profiles) had a call-out 5 days earlier
    former_callout_date = (fixed_pacific_today - timedelta(days=5)).isoformat()
    fake_db_callouts = [
        CallOutRecordResponse(
            id=1,
            weekOf="2026-10-25",
            dayIdx=0,
            dayLabel="Sun 25th",
            calendarDate="2026-10-25",
            vehicle="102",
            shift="Morning",
            driver="Alex",
            vacatedToOpen=True,
            notes="AM sick",
            createdAt="2026-10-25 06:00:00",
        ),
        CallOutRecordResponse(
            id=2,
            weekOf="2026-10-11",
            dayIdx=9,
            dayLabel="Tue 20th",
            calendarDate=former_callout_date,
            vehicle="102",
            shift="Afternoon",
            driver="Samira",
            vacatedToOpen=True,
            notes="Former driver callout",
            createdAt="2026-10-20 13:00:00",
        ),
    ]
    fake_db_tardies = [
        {
            "id": 10,
            "weekOf": "2026-10-25",
            "dayIdx": 0,
            "dayLabel": "Sun 25th",
            "calendarDate": "2026-10-25",
            "vehicle": "102",
            "shift": "Afternoon",
            "driver": "Alex",
            "notes": "Late for PM double",
            "createdAt": "2026-10-25 14:00:00",
        }
    ]

    fake_session_state.fleet = fleet
    fake_session_state.drivers = [active_driver]
    fake_session_state.schedule_result = primary_res
    fake_session_state.stacked_blocks_raw = []
    fake_session_state.history_records = []
    fake_session_state.archive_snapshots_map = {}

    def _run_sync(coro):
        # Each coroutine must carry the Manager's context: on the real background DB thread
        # st.session_state is empty, so an implicit session read refuses the Manager.
        assert coro.cr_frame.f_locals.get("auth_context") == _MGR_CTX, coro.__name__
        coro.close()
        if coro.__name__ == "_execute_list_call_out_records":
            return fake_db_callouts
        if coro.__name__ == "_db_list_tardiness_records":
            return fake_db_tardies
        raise AssertionError(f"Unexpected coroutine {coro.__name__}")

    with (
        patch.object(st, "session_state", fake_session_state),
        patch.object(att_mod, "_pacific_today", return_value=fixed_pacific_today),
        patch.object(att_mod, "run_async", side_effect=_run_sync),
    ):
        blocks = att_mod._collect_all_schedule_blocks_for_analytics(
            auth_context=_MGR_CTX
        )
        alex_sched = att_mod._get_driver_scheduled_dates_list(
            "Alex", blocks, auth_context=_MGR_CTX
        )
        day0_shifts = {
            item["base_shift"]
            for item in alex_sched
            if item["calendar_date"] == "2026-10-25"
        }
        assert day0_shifts == {"Morning", "Afternoon"}

        metrics = att_mod._compute_rolling_callout_metrics(
            window_days=60,
            include_future_cycle_days=False,
            auth_context=_MGR_CTX,
        )

    assert metrics["end_cutoff"] == "2026-10-25"
    # Alex (2 shifts: AM + PM on 2026-10-25) + Samira (1 former shift on 2026-10-20) = 3 total
    assert metrics["fleet_scheduled"] == 3
    assert metrics["fleet_callouts"] == 2
    assert metrics["fleet_tardies"] == 1
    assert metrics["morning_scheduled"] == 1
    assert metrics["morning_callouts"] == 1
    assert metrics["afternoon_scheduled"] == 2
    assert metrics["afternoon_callouts"] == 1
    assert metrics["afternoon_tardies"] == 1

    rows_by_driver = {r["Driver"]: r for r in metrics["driver_rows"]}
    assert rows_by_driver["Alex"]["Scheduled Shifts"] == 2
    assert rows_by_driver["Alex"]["Call-Outs"] == 1
    assert rows_by_driver["Alex"]["Tardies"] == 1
    assert "Samira" in rows_by_driver
    assert "(Former)" in rows_by_driver["Samira"]["Shift Window"]
    assert rows_by_driver["Samira"]["Call-Outs"] == 1


# ==============================================================================
# 4. TASK 26: ROLE-TRANSITION HYDRATION, CENTRALIZED OVERLAP GUARD & EXCEL UPSERT
# ==============================================================================


def test_role_transition_driver_to_manager_hydrates_and_lock_purges(
    fake_session_state: AttrDict,
) -> None:
    """
    Verifies `H4`: starting as a Driver (`initialized_from_disk=True`, `_hydrated_for_manager=False`),
    unlocking Manager Mode immediately hydrates drafts/history/email logs, and locking back to
    Driver immediately purges all manager-only state.
    """
    fleet, drivers, sys_params, cycle_dates, config, res = _make_baseline_bundle()
    fake_extended_drv = (
        None,
        [],
        {},
        {"vehicle_crew_sizes": {"102": 1}, "driver_two_person_qualified": {}},
    )
    fake_extended_mgr = (
        {"block_label": "Manager Sandbox Draft"},
        [],
        {"rec-1": {"block_label": "Archived"}},
        {
            "custom_driver_emails": {"Alex": "alex@fleet.example"},
            "smtp_config": {"host": "smtp.gmail.com", "port": 587},
            "vehicle_crew_sizes": {"102": 1},
            "driver_two_person_qualified": {},
        },
    )

    def _run_sync(coro):
        ctx_arg = coro.cr_frame.f_locals.get("auth_context")
        name = coro.__name__
        coro.close()
        if name == "_load_extended_state_from_db":
            return (
                fake_extended_mgr
                if (ctx_arg and ctx_arg.is_manager)
                else fake_extended_drv
            )
        if name == "load_recent_email_dispatch_logs":
            return [
                {"subject": "Dispatch Alert", "timestamp": "2026-10-25T10:00:00+00:00"}
            ]
        if name == "_execute_list_swaps":
            return []
        raise AssertionError(f"Unexpected coroutine {name}")

    with (
        patch.object(st, "session_state", fake_session_state),
        patch.object(st, "secrets", {}),
        patch.dict(
            os.environ,
            {
                "DESIGNATED_MANAGER_EMAILS": "fleet.manager@example.com",
                "MANAGER_PIN": "556677",
            },
            clear=False,
        ),
        patch.object(sm_mod, "run_async", side_effect=_run_sync),
        patch.object(
            sm_mod,
            "load_persistent_app_state_sync",
            return_value=(fleet, drivers, sys_params, cycle_dates, config, res),
        ),
        patch.object(
            sm_mod,
            "load_schedule_history_sync",
            return_value=[
                HistoricalCycleRecord(
                    record_id="hist-1",
                    cycle_label="Prior",
                    saved_at="2026-10-24T00:00:00+00:00",
                    driver_shift_counts={},
                    driver_targets={},
                    grid_lookup_serialized={},
                )
            ],
        ),
    ):
        # 1. Start as Driver -> initialized_from_disk=True, manager datasets absent
        sm_mod._init_session_state(auth_context=_DRV_CTX)
        assert fake_session_state.initialized_from_disk is True
        assert fake_session_state._hydrated_for_manager is False
        assert fake_session_state.draft_payload is None
        assert fake_session_state.history_records == []
        assert "email_dispatch_log" not in fake_session_state

        # 2. Unlock Manager Mode while initialized_from_disk is already True -> hydrates immediately
        sm_mod._init_session_state(auth_context=_MGR_CTX)
        assert fake_session_state._hydrated_for_manager is True
        assert fake_session_state.draft_payload == {
            "block_label": "Manager Sandbox Draft"
        }
        assert fake_session_state.email_dispatch_log[0]["subject"] == "Dispatch Alert"
        assert len(fake_session_state.history_records) == 1

        # 3. Lock back to Driver -> purges manager-only datasets immediately
        sm_mod._init_session_state(auth_context=_DRV_CTX)
        assert fake_session_state._hydrated_for_manager is False
        assert fake_session_state.draft_payload is None
        assert fake_session_state.history_records == []
        assert "custom_driver_emails" not in fake_session_state
        assert "email_dispatch_log" not in fake_session_state
        assert "persisted_smtp_config" not in fake_session_state


def test_centralized_stack_overlap_guard_refuses_primary_and_partial_overlap(
    fake_session_state: AttrDict,
) -> None:
    """
    Verifies `B5` / `HANDOFF follow-up 3`: `_add_or_update_stacked_schedule_block` enforces
    `_find_stack_window_conflict` centrally and raises `ValueError` on primary overlap or
    partial overlap with an existing stacked block.
    """
    fleet, drivers, sys_params, _, cfg, primary_res = _make_baseline_bundle(
        date(2026, 10, 25)
    )
    stacked_cd = CycleDateConfig(week1_start=date(2026, 11, 8))
    stacked_res = build_control_panel_baseline_result(
        fleet, drivers, sys_params, stacked_cd, cfg
    )
    stacked_raw = _serialize_schedule_result(
        stacked_res, block_label="Cycle: Nov 08 – Nov 21"
    )

    fake_session_state.update(
        fleet=fleet,
        drivers=drivers,
        schedule_result=primary_res,
        stacked_blocks_raw=[stacked_raw],
    )

    with (
        patch.object(st, "session_state", fake_session_state),
        patch.object(sm_mod, "_activate_schedule_result_as_primary") as mock_activate,
    ):
        # 1. Exact primary date match -> refused with ValueError (never silently replaces primary)
        with pytest.raises(ValueError, match="overlaps the live Primary Active"):
            sm_mod._add_or_update_stacked_schedule_block(
                primary_res, auth_context=_MGR_CTX
            )
        mock_activate.assert_not_called()

        # 2. Partial overlap with primary (Nov 1 – Nov 14) -> refused
        partial_primary_res = build_control_panel_baseline_result(
            fleet,
            drivers,
            sys_params,
            CycleDateConfig(week1_start=date(2026, 11, 1)),
            cfg,
        )
        with pytest.raises(ValueError, match="overlaps the live Primary Active"):
            sm_mod._add_or_update_stacked_schedule_block(
                partial_primary_res, auth_context=_MGR_CTX
            )

        # 3. Partial overlap with stacked block (Nov 15 – Nov 28) -> refused
        partial_stacked_res = build_control_panel_baseline_result(
            fleet,
            drivers,
            sys_params,
            CycleDateConfig(week1_start=date(2026, 11, 15)),
            cfg,
        )
        with pytest.raises(ValueError, match="partially overlaps the stacked"):
            sm_mod._add_or_update_stacked_schedule_block(
                partial_stacked_res, auth_context=_MGR_CTX
            )


@pytest.mark.asyncio
async def test_apply_imported_excel_schedule_upserts_new_2crew_vehicle_and_driver(
    async_db_engine: AsyncEngine,
    fake_session_state: AttrDict,
) -> None:
    """
    Verifies `M4`: `_apply_imported_excel_schedule` preserves imported `crew_size=2` and
    `two_person_qualified=True` (without overwriting from stale session state) and upserts
    brand-new vehicles and drivers cleanly under `PRAGMA foreign_keys=ON`.
    """
    from src.database import DriverProfileORM, VehicleSpecORM

    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    @asynccontextmanager
    async def _db_ctx():
        async with session_factory() as sess:
            yield sess

    fleet = [
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=1),
        VehicleSpec(vehicle_id="999", status="Active", shifts_per_day=2, crew_size=2),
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
            name="NewCrewDriver",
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
    ]
    sys_params = SystemConstraintParams()
    cd = CycleDateConfig(week1_start=date(2026, 11, 8))
    cfg = SolverConfig()
    seat2_shift = f"Morning{SEAT_2_SUFFIX}"
    imported_res = ScheduleResult(
        status="IMPORTED",
        objective_value=0.0,
        solve_time_seconds=0.0,
        fleet=fleet,
        system_params=sys_params,
        cycle_dates=cd,
        driver_profiles=drivers,
        assignments=[],
        grid_lookup={
            (0, "999", "Morning"): "Alex",
            (0, "999", seat2_shift): "NewCrewDriver",
        },
        driver_lookup={},
        config=cfg,
    )

    # Deliberately poison session_state with stale 1-crew / unqualified values to verify
    # `_apply_imported_excel_schedule` honors `result=imported_res` instead of stale session state.
    fake_session_state.update(
        vehicle_crew_sizes={"999": 1},
        driver_two_person_qualified={"NewCrewDriver": False},
    )

    captured: list[object] = []

    def _capture_coro(coro):
        captured.append(coro)

    with (
        patch.object(st, "session_state", fake_session_state),
        patch.object(sm_mod, "init_db", AsyncMock()),
        patch.object(sm_mod, "get_db_session", _db_ctx),
        patch.object(sm_mod, "run_async", side_effect=_capture_coro),
        patch.object(sm_mod, "_refresh_session_cache_from_db"),
    ):
        sm_mod._apply_imported_excel_schedule(
            imported_res,
            also_archive_and_sync_history=True,
            archive_label="Imported 2-Crew Cycle",
            archive_notes="New van 999 + NewCrewDriver",
            auth_context=_MGR_CTX,
        )
        assert len(captured) == 1
        await captured[0]  # type: ignore[misc]

    async with session_factory() as verify_sess:
        v999 = await verify_sess.get(VehicleSpecORM, "999")
        d_new = await verify_sess.get(DriverProfileORM, "NewCrewDriver")
        assert v999 is not None
        assert d_new is not None
        assigns = (
            (await verify_sess.execute(select(AssignmentRecordORM))).scalars().all()
        )
        assert {(a.vehicle, a.shift, a.driver) for a in assigns} == {
            ("999", "Morning", "Alex"),
            ("999", seat2_shift, "NewCrewDriver"),
        }
        meta5 = await verify_sess.get(ActiveScheduleMetadataORM, EMAIL_SETTINGS_META_ID)
        assert meta5 is not None
        decoded5 = json.loads(meta5.grid_lookup_serialized[PAYLOAD_JSON_KEY])
        assert decoded5["vehicle_crew_sizes"]["999"] == 2
        assert decoded5["driver_two_person_qualified"]["NewCrewDriver"] is True


@pytest.mark.parametrize(
    ("role_label", "ctx", "expected_allowed"),
    [
        ("unauthenticated", _UNAUTH_CTX, False),
        ("driver", _DRV_CTX, False),
        ("manager", _MGR_CTX, True),
    ],
)
@pytest.mark.asyncio
async def test_remove_driver_role_enforcement_and_pin_session_revocation(
    role_label: str,
    ctx: AuthContext,
    expected_allowed: bool,
    async_db_session: AsyncSession,
) -> None:
    """
    Verifies `_remove_driver_from_roster_db` enforces Dispatch Manager RBAC (denied for
    Unauthenticated & Driver, allowed for Manager), preserves shifts on removal, and
    immediately revokes the removed driver's verified PIN session.
    """
    import src.state_persistence as sp_mod
    from src.auth import (
        authenticate_driver_pin,
        register_driver_pin,
        verify_session_driver_pin_current,
    )
    from src.auth_store import (
        ensure_app_passcode_seeded,
        set_driver_pin_if_unset,
        verify_driver_pin,
    )
    from src.database import DriverPinORM, DriverProfileORM

    fleet, drivers, sys_params, cycle_dates, config, res = _make_baseline_bundle()
    await ensure_app_passcode_seeded("role-removal-gate", session=async_db_session)
    await save_persistent_app_state(
        fleet,
        drivers,
        sys_params,
        cycle_dates,
        config,
        res,
        session=async_db_session,
        auth_context=_MGR_CTX,
    )
    target_driver = drivers[0].name
    pin_status = await set_driver_pin_if_unset(
        target_driver, "7391", session=async_db_session
    )
    assert pin_status.pin_version == 1
    await async_db_session.commit()

    expected_shifts = len(
        (
            await async_db_session.execute(
                select(AssignmentRecordORM).where(
                    AssignmentRecordORM.driver == target_driver
                )
            )
        )
        .scalars()
        .all()
    )
    assert expected_shifts >= 1

    target_driver_ctx = AuthContext.driver(
        passcode_version=1,
        driver_name=target_driver,
        driver_pin_verified=True,
        driver_pin_version=1,
    )

    if not expected_allowed:
        with pytest.raises(AuthorizationError):
            await sp_mod._remove_driver_from_roster_db(
                target_driver,
                session=async_db_session,
                auth_context=ctx,
            )
        # Roster, assignments, and PIN session must remain untouched
        assert await async_db_session.get(DriverProfileORM, target_driver) is not None
        checked_ctx = await verify_session_driver_pin_current(
            target_driver_ctx, session=async_db_session
        )
        assert checked_ctx.driver_pin_verified is True
        assert checked_ctx.driver_pin_version == 1
    else:
        preserved = await sp_mod._remove_driver_from_roster_db(
            target_driver,
            session=async_db_session,
            auth_context=ctx,
        )
        await async_db_session.commit()
        assert preserved == expected_shifts
        assert await async_db_session.get(DriverProfileORM, target_driver) is None
        remaining_assigns = (
            (
                await async_db_session.execute(
                    select(AssignmentRecordORM).where(
                        AssignmentRecordORM.driver == target_driver
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(remaining_assigns) == expected_shifts
        with pytest.raises(AuthorizationError, match="active roster"):
            await verify_session_driver_pin_current(
                target_driver_ctx, session=async_db_session
            )
        # Removed driver (or coworker with shared passcode) must NOT self-register or verify a PIN
        passcode_only_ctx = AuthContext.driver(passcode_version=1)
        with pytest.raises(AuthorizationError, match="active roster"):
            await set_driver_pin_if_unset(
                target_driver, "6174", session=async_db_session
            )
        with pytest.raises(AuthorizationError, match="active roster"):
            await register_driver_pin(
                target_driver,
                "6174",
                auth_context=passcode_only_ctx,
                session=async_db_session,
            )
        with pytest.raises(AuthorizationError, match="active roster"):
            await verify_driver_pin(target_driver, "7391", session=async_db_session)
        with pytest.raises(AuthorizationError, match="active roster"):
            await authenticate_driver_pin(
                target_driver,
                "7391",
                auth_context=passcode_only_ctx,
                session=async_db_session,
            )
        # PIN row stays cleared at version 2; meanwhile another active driver is still allowed to register
        pin_row = await async_db_session.get(DriverPinORM, target_driver)
        assert pin_row is not None and int(pin_row.pin_version) == 2
        other_active = drivers[1].name
        other_reg = await register_driver_pin(
            other_active,
            "6174",
            auth_context=passcode_only_ctx,
            session=async_db_session,
        )
        assert other_reg.has_pin is True and other_reg.pin_version == 1


@pytest.mark.parametrize(
    ("role_label", "ctx", "expected_manager_allowed"),
    [
        ("none", None, False),
        ("unauthenticated", _UNAUTH_CTX, False),
        ("driver", _DRV_CTX, False),
        ("manager", _MGR_CTX, True),
    ],
)
@pytest.mark.asyncio
async def test_callout_excused_mutations_and_driver_redaction_role_matrix(
    role_label: str,
    ctx: AuthContext | None,
    expected_manager_allowed: bool,
    async_db_engine: AsyncEngine,
    fake_session_state: AttrDict,
) -> None:
    """
    Verifies Task 5 RBAC & `D-003` redaction across `None`, Unauthenticated, Driver, and Manager:
    - `_execute_mark_slot_called_out` and `_execute_update_call_out_excused` fail closed on `None`
      and deny Unauthenticated/Driver even if `st.session_state` holds Manager flags.
    - `_execute_list_call_out_records` denies Unauthenticated, returns only PIN-verified Driver's
      own records with `isExcused=None` & `incidentCategory=None`, and returns full fields to Manager.
    """
    import src.swap_routes as sr_mod
    from src.auth_store import ensure_app_passcode_seeded, set_driver_pin_if_unset

    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    @asynccontextmanager
    async def _db_ctx():
        async with session_factory() as sess:
            yield sess

    fleet, drivers, sys_params, cycle_dates, config, res = _make_baseline_bundle()
    async with session_factory() as seed_sess:
        await ensure_app_passcode_seeded("callout-rbac-gate", session=seed_sess)
        await save_persistent_app_state(
            fleet,
            drivers,
            sys_params,
            cycle_dates,
            config,
            res,
            session=seed_sess,
            auth_context=_MGR_CTX,
        )
        await set_driver_pin_if_unset("Alex", "7391", session=seed_sess)
        await seed_sess.commit()

    # Poison session_state with manager flags to prove fail-closed when auth_context is None
    fake_session_state["is_manager_mode"] = True
    fake_session_state["manager_email"] = "fleet.manager@example.com"
    fake_session_state["passcode_authenticated"] = True

    with (
        patch.object(st, "session_state", fake_session_state),
        patch.object(sr_mod, "init_db", AsyncMock()),
        patch.object(sr_mod, "get_db_session", _db_ctx),
    ):
        # Manager seeds one excused call-out for Alex and one unexcused call-out for Taylor
        alex_co = await sr_mod._execute_mark_slot_called_out(
            1,
            "102",
            "Morning",
            "Alex",
            is_excused=True,
            incident_category="excused_sick",
            notes="Medical note",
            auth_context=_MGR_CTX,
        )
        await sr_mod._execute_mark_slot_called_out(
            2,
            "103",
            "Morning",
            "Taylor",
            is_excused=False,
            incident_category="unexcused_callout",
            notes="Overslept",
            auth_context=_MGR_CTX,
        )

        if expected_manager_allowed:
            updated = await sr_mod._execute_update_call_out_excused(
                alex_co.id,
                is_excused=True,
                incident_category="excused_pto",
                auth_context=ctx,
            )
            assert updated.isExcused is True
            assert updated.incidentCategory == "excused_pto"

            mgr_records = await sr_mod._execute_list_call_out_records(auth_context=ctx)
            assert len(mgr_records) == 2
            by_drv = {r.driver: r for r in mgr_records}
            assert by_drv["Alex"].isExcused is True
            assert by_drv["Alex"].incidentCategory == "excused_pto"
            assert by_drv["Taylor"].isExcused is False
            assert by_drv["Taylor"].incidentCategory == "unexcused_callout"
        else:
            with pytest.raises(AuthorizationError):
                await sr_mod._execute_mark_slot_called_out(
                    3,
                    "102",
                    "Morning",
                    "Alex",
                    is_excused=True,
                    incident_category="excused_sick",
                    auth_context=ctx,
                )
            with pytest.raises(AuthorizationError):
                await sr_mod._execute_update_call_out_excused(
                    alex_co.id,
                    is_excused=False,
                    auth_context=ctx,
                )

            if role_label == "unauthenticated":
                with pytest.raises(AuthorizationError):
                    await sr_mod._execute_list_call_out_records(auth_context=ctx)
            elif role_label == "driver":
                drv_records = await sr_mod._execute_list_call_out_records(
                    auth_context=ctx
                )
                assert len(drv_records) == 1
                assert drv_records[0].driver == "Alex"
                assert drv_records[0].isExcused is None
                assert drv_records[0].incidentCategory is None
                assert drv_records[0].scheduledStartTime is None
                assert drv_records[0].cancelledAt is None
                assert drv_records[0].noticeMinutes is None


@pytest.mark.asyncio
async def test_callout_cancellation_details_redacted_for_non_managers_and_excluded_from_open_shift_broadcast(
    async_db_engine: AsyncEngine,
    fake_session_state: AttrDict,
) -> None:
    """
    Task 14 (`D-003`/`D-014b`):
    - Manager sees full `scheduledStartTime`, `cancelledAt`, `noticeMinutes`, `isExcused`, `incidentCategory`.
    - PIN-verified Driver sees own record with ALL five private fields set to `None`.
    - Passcode-only Driver (without PIN) sees `[]`; Unauthenticated raises `AuthorizationError`.
    - Open-shift broadcast email after a vacated call-out NEVER includes timing/cancellation/excusal fields.
    """
    import src.email_service as email_mod
    import src.swap_routes as sr_mod
    from src.auth_store import ensure_app_passcode_seeded, set_driver_pin_if_unset

    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    @asynccontextmanager
    async def _db_ctx():
        async with session_factory() as sess:
            yield sess

    fleet, drivers, sys_params, cycle_dates, config, res = _make_baseline_bundle()
    async with session_factory() as seed_sess:
        await ensure_app_passcode_seeded("callout-redaction-gate", session=seed_sess)
        await save_persistent_app_state(
            fleet,
            drivers,
            sys_params,
            cycle_dates,
            config,
            res,
            session=seed_sess,
            auth_context=_MGR_CTX,
        )
        await set_driver_pin_if_unset("Alex", "7391", session=seed_sess)
        await seed_sess.commit()

    sched_utc = datetime(2026, 10, 26, 13, 0, tzinfo=UTC)
    canc_utc = datetime(2026, 10, 26, 12, 17, tzinfo=UTC)
    drv_no_pin_ctx = AuthContext.driver(passcode_version=1)

    with (
        patch.object(st, "session_state", fake_session_state),
        patch.object(sr_mod, "init_db", AsyncMock()),
        patch.object(sr_mod, "get_db_session", _db_ctx),
    ):
        created = await sr_mod._execute_mark_slot_called_out(
            1,
            "102",
            "Morning",
            "Alex",
            vacate_to_open=True,
            is_excused=True,
            incident_category="excused_sick",
            notes="Confidential medical timing note",
            scheduled_start_time=sched_utc,
            cancelled_at=canc_utc,
            notice_minutes=43,
            auth_context=_MGR_CTX,
        )
        assert created.scheduledStartTime == sched_utc
        assert created.cancelledAt == canc_utc
        assert created.noticeMinutes == 43

        # Manager sees all five private fields
        mgr_rows = await sr_mod._execute_list_call_out_records(auth_context=_MGR_CTX)
        assert len(mgr_rows) == 1
        assert mgr_rows[0].isExcused is True
        assert mgr_rows[0].incidentCategory == "excused_sick"
        assert mgr_rows[0].scheduledStartTime == sched_utc
        assert mgr_rows[0].cancelledAt == canc_utc
        assert mgr_rows[0].noticeMinutes == 43

        # Driver WITH own PIN: own record returned, ALL five private fields strictly None!
        drv_pin_rows = await sr_mod._execute_list_call_out_records(
            auth_context=_DRV_CTX
        )
        assert len(drv_pin_rows) == 1
        assert drv_pin_rows[0].driver == "Alex"
        assert drv_pin_rows[0].isExcused is None
        assert drv_pin_rows[0].incidentCategory is None
        assert drv_pin_rows[0].scheduledStartTime is None
        assert drv_pin_rows[0].cancelledAt is None
        assert drv_pin_rows[0].noticeMinutes is None
        assert drv_pin_rows[0].notes == ""

        # Driver WITHOUT PIN: zero call-out records returned
        assert (
            await sr_mod._execute_list_call_out_records(auth_context=drv_no_pin_ctx)
            == []
        )

        # Unauthenticated: AuthorizationError
        with pytest.raises(AuthorizationError):
            await sr_mod._execute_list_call_out_records(auth_context=_UNAUTH_CTX)

    # Open-shift broadcast email must NEVER leak timing, notice_minutes, cancelled_at, or excusal details
    captured_emails: list[dict[str, object]] = []

    def _capture_send(
        recipients: list[str],
        subject: str,
        body: str,
        category: str = "Alert",
        **_kwargs: object,
    ) -> dict[str, object]:
        captured_emails.append(
            {"recipients": recipients, "subject": subject, "body": body}
        )
        return {
            "sent": False,
            "mode": "prepared",
            "recipients": recipients,
            "error": None,
        }

    with patch.object(
        email_mod, "_send_hub_email_notification", side_effect=_capture_send
    ):
        email_mod._notify_eligible_drivers_of_open_shift(
            res,
            day_idx=1,
            vehicle_id="102",
            raw_shift="Morning",
            reason_context="Driver Called Out — Shift Vacated to OPEN",
            today=res.cycle_dates.week1_start,
            auth_context=_MGR_CTX,
            active_roster=drivers,
            driver_email_map={
                d.name: f"{d.name.lower()}@fleet.example" for d in drivers
            },
            update_session_state=False,
        )

    assert len(captured_emails) == 1
    combined_mail = f"{captured_emails[0]['subject']}\n{captured_emails[0]['body']}"
    for forbidden in (
        "excused_sick",
        "isExcused",
        "notice_minutes",
        "noticeMinutes",
        "43",
        "12:17",
        "cancelled_at",
        "scheduled_start_time",
        "Confidential medical timing note",
    ):
        assert forbidden not in combined_mail


# ==============================================================================
# 5. TASK 39a: REVOKED / DOWNGRADED / ABSENT MANAGER ROLE TRANSITION BOUNDARIES
# ==============================================================================


@pytest.mark.parametrize(
    "transition_kind",
    [
        "absent_none_with_mgr_session",
        "revoked_manager_allowlist",
        "downgraded_manager_to_driver",
        "authorized_manager",
    ],
)
@pytest.mark.asyncio
async def test_role_enforcement_revoked_downgraded_and_absent_context_zero_sql(
    transition_kind: str,
    async_db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Task 39a additive verification on `tests/test_role_enforcement.py`:
    Exercises absent (`None` with populated Manager `st.session_state`), revoked-allowlist,
    and post-`logout_manager()` downgraded contexts against `attendance_service`,
    `swap_routes`, `history_store`, and `board_actions` with a `before_cursor_execute`
    SQL counter and full-schema row-count assertions.
    """
    from sqlalchemy import event, func

    import src.board_actions as board_mod
    import src.swap_routes as sr_mod
    from src.auth import (
        SESSION_MANAGER_EMAIL_KEY,
        SESSION_PASSCODE_VERIFIED_KEY,
        SESSION_PASSCODE_VERSION_KEY,
        authenticate_manager,
        get_current_auth_context,
        logout_manager,
    )
    from src.auth_store import ensure_app_passcode_seeded
    from src.database import Base
    from src.samsara_import_service import get_samsara_import_cache_epoch

    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    @asynccontextmanager
    async def _db_ctx():
        async with session_factory() as sess:
            yield sess

    async def _noop_init() -> None:
        return None

    fleet, drivers, sys_params, cycle_dates, config, res = _make_baseline_bundle()
    async with session_factory() as seed_sess:
        await ensure_app_passcode_seeded("role-39a-pass", session=seed_sess)
        await save_persistent_app_state(
            fleet,
            drivers,
            sys_params,
            cycle_dates,
            config,
            res,
            session=seed_sess,
            auth_context=_MGR_CTX,
        )
        tardy = await att_mod._db_record_tardiness(
            "2026-10-25",
            "Alex",
            "102",
            "Morning",
            day_idx=0,
            notes="Seed 39a tardy",
            scheduled_start_time=datetime(2026, 10, 25, 13, 0, tzinfo=UTC),
            actual_arrival_time=datetime(2026, 10, 25, 13, 10, tzinfo=UTC),
            minutes_late=10,
            session=seed_sess,
            auth_context=_MGR_CTX,
        )
        callout = await sr_mod._execute_update_call_out_excused(
            None,
            is_excused=False,
            incident_category="unexcused_callout",
            notes="Seed 39a callout",
            scheduled_start_time=datetime(2026, 10, 26, 13, 0, tzinfo=UTC),
            cancelled_at=datetime(2026, 10, 26, 12, 30, tzinfo=UTC),
            notice_minutes=30,
            calendar_date="2026-10-26",
            driver_name="Alex",
            vehicle_id="102",
            shift="Morning",
            day_idx=1,
            day_label="Mon 26th",
            week_of="2026-10-25",
            session=seed_sess,
            auth_context=_MGR_CTX,
        )
        await seed_sess.commit()

    monkeypatch.setenv(
        "DESIGNATED_MANAGER_EMAILS",
        "fleet.manager@example.com,dispatch.lead@example.com",
    )
    monkeypatch.setenv("MANAGER_PIN", "556677")
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")

    state = AttrDict()
    expected_allowed = False
    ctx: AuthContext | None

    if transition_kind == "absent_none_with_mgr_session":
        state[SESSION_MANAGER_EMAIL_KEY] = "fleet.manager@example.com"
        state[SESSION_PASSCODE_VERIFIED_KEY] = True
        state[SESSION_PASSCODE_VERSION_KEY] = 1
        monkeypatch.setattr(st, "session_state", state)
        assert get_current_auth_context(session_state=state).is_manager is True
        ctx = None
    elif transition_kind == "revoked_manager_allowlist":
        ok, _ = authenticate_manager(
            "fleet.manager@example.com", "556677", session_state=state
        )
        assert ok is True
        monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "dispatch.lead@example.com")
        monkeypatch.setattr(st, "session_state", state)
        ctx = get_current_auth_context(session_state=state)
        assert ctx.is_manager is False
    elif transition_kind == "downgraded_manager_to_driver":
        state[SESSION_PASSCODE_VERIFIED_KEY] = True
        state[SESSION_PASSCODE_VERSION_KEY] = 1
        ok, _ = authenticate_manager(
            "fleet.manager@example.com", "556677", session_state=state
        )
        assert ok is True
        logout_manager(session_state=state)
        monkeypatch.setattr(st, "session_state", state)
        ctx = get_current_auth_context(session_state=state)
        assert ctx.is_driver is True and ctx.is_manager is False
    else:
        monkeypatch.setattr(st, "session_state", state)
        ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
        expected_allowed = True

    sql_log: list[str] = []
    counting = True

    def _on_exec(_conn, _cur, stmt, _params, _ctx, _many) -> None:
        if counting:
            sql_log.append(stmt)

    async def _table_counts() -> dict[str, int]:
        nonlocal counting
        counting = False
        try:
            out: dict[str, int] = {}
            async with session_factory() as snap_db:
                for tbl in Base.metadata.sorted_tables:
                    val = await snap_db.scalar(select(func.count()).select_from(tbl))
                    out[tbl.name] = int(val or 0)
            return out
        finally:
            counting = True

    event.listen(async_db_engine.sync_engine, "before_cursor_execute", _on_exec)
    try:
        with (
            patch.object(sr_mod, "init_db", _noop_init),
            patch.object(sr_mod, "get_db_session", _db_ctx),
        ):
            async with session_factory() as db:
                if not expected_allowed:
                    for coro_factory in (
                        lambda: att_mod._db_record_tardiness(
                            "2026-10-27",
                            "Alex",
                            "102",
                            "Morning",
                            minutes_late=8,
                            session=db,
                            auth_context=ctx,
                        ),
                        lambda: att_mod.update_tardiness_excused(
                            int(tardy["id"]),
                            is_excused=True,
                            minutes_late=0,
                            session=db,
                            auth_context=ctx,
                        ),
                        lambda: att_mod._db_list_incidents_for_date(
                            "2026-10-25",
                            session=db,
                            auth_context=ctx,
                        ),
                        lambda: sr_mod._execute_mark_slot_called_out(
                            2,
                            "102",
                            "Morning",
                            "Alex",
                            notice_minutes=20,
                            auth_context=ctx,
                        ),
                        lambda: sr_mod.update_call_out_excused(
                            int(callout.id),
                            is_excused=True,
                            incident_category="excused_sick",
                            notice_minutes=30,
                            session=db,
                            auth_context=ctx,
                        ),
                        lambda: board_mod.get_draft_schedule_version(
                            auth_context=ctx, session=db
                        ),
                    ):
                        before_counts = await _table_counts()
                        before_epoch = get_samsara_import_cache_epoch()
                        sql_log.clear()
                        with pytest.raises(AuthorizationError):
                            await coro_factory()
                        assert sql_log == []
                        assert get_samsara_import_cache_epoch() == before_epoch
                        assert await _table_counts() == before_counts

                    if transition_kind != "absent_none_with_mgr_session":
                        before_counts = await _table_counts()
                        sql_log.clear()
                        with pytest.raises(AuthorizationError):
                            await archive_current_schedule(
                                res,
                                cycle_label="Revoked Archive Attempt",
                                session=db,
                                auth_context=ctx,
                            )
                        assert sql_log == []
                        assert await _table_counts() == before_counts
                else:
                    recl_td = await att_mod.update_tardiness_excused(
                        int(tardy["id"]),
                        is_excused=True,
                        incident_category="excused_tardy",
                        minutes_late=0,
                        session=db,
                        auth_context=ctx,
                    )
                    assert recl_td["isExcused"] is True
                    assert recl_td["minutesLate"] == 0
                    recl_co = await sr_mod.update_call_out_excused(
                        int(callout.id),
                        is_excused=True,
                        incident_category="excused_sick",
                        notice_minutes=30,
                        session=db,
                        auth_context=ctx,
                    )
                    assert recl_co.isExcused is True
                    assert recl_co.noticeMinutes == 30
                    co_rows, td_rows = await att_mod._db_list_incidents_for_date(
                        "2026-10-25", session=db, auth_context=ctx
                    )
                    assert isinstance(co_rows, list) and len(td_rows) == 1
                    archived = await archive_current_schedule(
                        res,
                        cycle_label="Authorized 39a Cycle",
                        session=db,
                        auth_context=ctx,
                    )
                    assert archived.cycle_label == "Authorized 39a Cycle"
                    await db.commit()
    finally:
        if event.contains(
            async_db_engine.sync_engine, "before_cursor_execute", _on_exec
        ):
            event.remove(async_db_engine.sync_engine, "before_cursor_execute", _on_exec)
