"""End-to-end regression tests proving removing a driver from the active roster preserves
current schedules, stacked blocks, historic schedules, archives, mid-cycle frozen days,
locked Seat-2 slots, individual views, and Excel exports, while revoking the removed driver's
personal Driver PIN and keeping Driver View dropdowns strictly isolated to the active roster."""

from __future__ import annotations

import io
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import date
from typing import Any
from unittest.mock import patch

import openpyxl
import pytest
import streamlit as st
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import StaticPool

import src.attendance_service as att_mod
import src.history_store as hs_mod
import src.schedule_manager as sm_mod
import src.state_persistence as sp_mod
import src.swap_routes as sr_mod
import src.ui.draft_sandbox_tab as ds_mod
from src.auth import (
    AuthContext,
    AuthorizationError,
    authenticate_driver_pin,
    register_driver_pin,
    verify_session_driver_pin_current,
)
from src.auth_store import (
    CLEARED_DRIVER_PIN_HASH,
    DriverPinORM,
    ensure_app_passcode_seeded,
    set_driver_pin_if_unset,
    verify_driver_pin,
)
from src.database import (
    AssignmentRecordORM,
    Base,
    DriverProfileORM,
)
from src.default_data import (
    build_control_panel_baseline_result,
    get_default_drivers,
    get_default_fleet,
)
from src.email_service import _find_eligible_drivers_for_open_shift
from src.excel_exporter import _export_schedule_to_excel_crew_aware
from src.excel_importer import import_schedule_from_excel
from src.history_store import (
    archive_current_schedule,
    load_schedule_history,
    run_async,
    save_persistent_app_state,
)
from src.models import (
    OPEN_SHIFT_LABEL,
    SEAT_2_SUFFIX,
    CycleDateConfig,
    DriverProfile,
    HistoricalCycleRecord,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    _format_called_out_cell,
    _set_driver_qualified_attr,
    _set_vehicle_crew_size_attr,
)
from src.schedule_manager import _reconcile_driver_profiles_with_active_roster
from src.serialization import (
    _deserialize_schedule_result,
    _reconstruct_schedule_from_history_record,
    _serialize_schedule_result,
)
from src.solver import FleetScheduleSolver
from src.ui.individual_schedule import (
    _build_individual_dataframe,
    _render_driver_calendar_weeks_html,
    _resolve_driver_profile_for_view,
)
from tests.conftest import AttrDict

_MGR_CTX = AuthContext.manager("fleet.manager@example.com", passcode_version=1)


async def _create_fk_sqlite_engine() -> AsyncEngine:
    """Creates an in-memory SQLite async engine with `PRAGMA foreign_keys=ON`."""
    eng = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)

    @event.listens_for(eng.sync_engine, "connect")
    def _set_sqlite_fk_pragma(dbapi_conn: Any, _connection_record: Any) -> None:
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return eng


def _rename_drivers_in_result(
    res: ScheduleResult,
    renames: dict[str, str],
) -> tuple[ScheduleResult, list[DriverProfile]]:
    """Returns a deep copy of `res` and its drivers with driver names mapped by `renames`."""
    out = deepcopy(res)
    for d in out.driver_profiles:
        if d.name in renames:
            d.name = renames[d.name]
    for a in out.assignments:
        if a.driver in renames:
            a.driver = renames[a.driver]
    out.grid_lookup = {
        slot: renames.get(occ, occ) for slot, occ in out.grid_lookup.items()
    }
    out.driver_lookup = {
        (renames.get(drv, drv), day_i): val
        for (drv, day_i), val in out.driver_lookup.items()
    }
    return out, deepcopy(out.driver_profiles)


@pytest.mark.asyncio
async def test_remove_driver_preserves_current_stacked_historic_and_revokes_pin(
    fake_session_state: AttrDict,
) -> None:
    """End-to-end DB + UI-model test with SQLite PRAGMA foreign_keys=ON verifying that removing
    a driver from the active roster atomically revokes their Driver PIN while leaving current
    schedules, stacked blocks, historic schedules (with & without snapshots, plus seeded),
    mid-cycle locked re-solves, archives, and Excel exports completely intact."""
    bg_engine = run_async(_create_fk_sqlite_engine())
    bg_session_factory = async_sessionmaker(
        bind=bg_engine, class_=AsyncSession, expire_on_commit=False
    )

    @asynccontextmanager
    async def _bg_get_db_session():
        async with bg_session_factory() as s:
            yield s

    async def _noop_init_db() -> None:
        return None

    fleet = get_default_fleet()
    drivers = get_default_drivers()
    sys_params = SystemConstraintParams()
    cycle_dates = CycleDateConfig(week1_start=date(2026, 10, 25))
    config = SolverConfig(time_limit_seconds=5.0, num_search_workers=1)
    sched_res = build_control_panel_baseline_result(
        fleet, drivers, sys_params, cycle_dates, config
    )

    target_driver = "Alex"
    expected_cur_slots = {
        slot for slot, occ in sched_res.grid_lookup.items() if occ == target_driver
    }
    assert len(expected_cur_slots) >= 6

    stacked_cd = CycleDateConfig(week1_start=date(2026, 11, 8))
    stacked_res = build_control_panel_baseline_result(
        deepcopy(fleet),
        deepcopy(drivers),
        deepcopy(sys_params),
        stacked_cd,
        deepcopy(config),
    )
    expected_stacked_slots = {
        slot for slot, occ in stacked_res.grid_lookup.items() if occ == target_driver
    }
    assert len(expected_stacked_slots) >= 6

    try:
        with (
            patch.object(st, "session_state", fake_session_state),
            patch.object(sp_mod, "get_db_session", _bg_get_db_session),
            patch.object(sp_mod, "init_db", _noop_init_db),
            patch.object(hs_mod, "get_db_session", _bg_get_db_session),
            patch.object(hs_mod, "init_db", _noop_init_db),
            patch.object(sm_mod, "get_db_session", _bg_get_db_session),
            patch.object(sm_mod, "init_db", _noop_init_db),
            patch.object(sr_mod, "get_db_session", _bg_get_db_session),
            patch.object(sr_mod, "init_db", _noop_init_db),
        ):
            # 1. Persist live state, stacked block, personal Driver PIN for Alex, and two archives
            run_async(
                save_persistent_app_state(
                    fleet=fleet,
                    drivers=drivers,
                    system_params=sys_params,
                    cycle_dates=cycle_dates,
                    config=config,
                    schedule_result=sched_res,
                    auth_context=_MGR_CTX,
                )
            )
            run_async(
                sp_mod._save_stacked_blocks_to_db(
                    [
                        _serialize_schedule_result(
                            stacked_res, block_label="Upcoming Stacked Block"
                        )
                    ],
                    auth_context=_MGR_CTX,
                )
            )

            async def _register_target_pin() -> int:
                async with _bg_get_db_session() as s:
                    await ensure_app_passcode_seeded("removal-pres-gate", session=s)
                    rec = await set_driver_pin_if_unset(
                        target_driver, "8472", session=s
                    )
                    await s.commit()
                    assert rec.pin_version is not None
                    return int(rec.pin_version)

            initial_pin_ver = run_async(_register_target_pin())
            target_driver_ctx = AuthContext.driver(
                passcode_version=1,
                driver_name=target_driver,
                driver_pin_verified=True,
                driver_pin_version=initial_pin_ver,
            )

            # Archive 1: WITH ext snapshot
            arch_snap_cd = CycleDateConfig(week1_start=date(2026, 9, 27))
            arch_snap_res = build_control_panel_baseline_result(
                deepcopy(fleet),
                deepcopy(drivers),
                deepcopy(sys_params),
                arch_snap_cd,
                deepcopy(config),
            )
            rec_with_snap = run_async(
                archive_current_schedule(
                    arch_snap_res,
                    cycle_label=f"Cycle: {arch_snap_cd.window_summary}",
                    notes="Archived with snapshot",
                    auth_context=_MGR_CTX,
                )
            )
            run_async(
                sp_mod._save_archive_snapshot_to_db(
                    rec_with_snap.record_id,
                    arch_snap_res,
                    rec_with_snap.cycle_label,
                    rec_with_snap.notes,
                    auth_context=_MGR_CTX,
                )
            )

            # Archive 2: WITHOUT ext snapshot (only HistoricalCycleRecord + grid cells + call-out)
            arch_nosnap_cd = CycleDateConfig(week1_start=date(2026, 9, 13))
            arch_nosnap_res = build_control_panel_baseline_result(
                deepcopy(fleet),
                deepcopy(drivers),
                deepcopy(sys_params),
                arch_nosnap_cd,
                deepcopy(config),
            )
            target_first_slot = min(
                slot
                for slot, occ in arch_nosnap_res.grid_lookup.items()
                if occ == target_driver
            )
            arch_nosnap_res.grid_lookup[target_first_slot] = _format_called_out_cell(
                target_driver
            )
            rec_no_snap = run_async(
                archive_current_schedule(
                    arch_nosnap_res,
                    cycle_label=f"Cycle: {arch_nosnap_cd.window_summary}",
                    notes="Archived without ext snapshot",
                    auth_context=_MGR_CTX,
                )
            )

            sm_mod._refresh_session_cache_from_db(auth_context=_MGR_CTX)

            # 2. Remove target driver from the active roster (atomic DB + Driver PIN revocation)
            preserved_cnt = run_async(
                sp_mod._remove_driver_from_roster_db(
                    target_driver, auth_context=_MGR_CTX
                )
            )
            assert preserved_cnt == len(expected_cur_slots)

            # 2b. Verify personal Driver PIN was revoked in-tx, active session is rejected,
            #     and removed driver cannot self-register or verify a new PIN
            async def _check_pin_revoked() -> tuple[str | None, int | None]:
                async with _bg_get_db_session() as s:
                    pin_row = await s.get(DriverPinORM, target_driver)
                    with pytest.raises(AuthorizationError, match="active roster"):
                        await verify_session_driver_pin_current(
                            target_driver_ctx, session=s
                        )
                    passcode_ctx = AuthContext.driver(passcode_version=1)
                    with pytest.raises(AuthorizationError, match="active roster"):
                        await set_driver_pin_if_unset(target_driver, "6174", session=s)
                    with pytest.raises(AuthorizationError, match="active roster"):
                        await register_driver_pin(
                            target_driver, "6174", auth_context=passcode_ctx, session=s
                        )
                    with pytest.raises(AuthorizationError, match="active roster"):
                        await verify_driver_pin(target_driver, "8472", session=s)
                    with pytest.raises(AuthorizationError, match="active roster"):
                        await authenticate_driver_pin(
                            target_driver,
                            "8472",
                            auth_context=passcode_ctx,
                            session=s,
                            session_state={},
                        )
                    return (
                        pin_row.pin_hash if pin_row else None,
                        int(pin_row.pin_version) if pin_row else None,
                    )

            revoked_hash, revoked_ver = run_async(_check_pin_revoked())
            assert revoked_hash == CLEARED_DRIVER_PIN_HASH
            assert revoked_ver == initial_pin_ver + 1

            # Simulate full reload from DB
            fake_session_state.clear()
            sm_mod._refresh_session_cache_from_db(auth_context=_MGR_CTX)

            # 3. Active roster no longer contains removed driver
            active_names = {d.name for d in fake_session_state.drivers}
            assert target_driver not in active_names
            assert len(fake_session_state.drivers) == len(drivers) - 1
            assert target_driver not in fake_session_state.custom_driver_emails

            async def _check_db_rows() -> tuple[list[str], list[str]]:
                async with _bg_get_db_session() as s:
                    db_drivers = [
                        r.name
                        for r in (await s.execute(select(DriverProfileORM)))
                        .scalars()
                        .all()
                    ]
                    db_assign_target = [
                        f"{r.day_idx}|{r.vehicle}|{r.shift}"
                        for r in (
                            await s.execute(
                                select(AssignmentRecordORM).where(
                                    AssignmentRecordORM.driver == target_driver
                                )
                            )
                        )
                        .scalars()
                        .all()
                    ]
                    return db_drivers, db_assign_target

            db_drivers, db_assign_target = run_async(_check_db_rows())
            assert target_driver not in db_drivers
            assert len(db_assign_target) == len(expected_cur_slots)

            # 4. Current live schedule STILL has all of target driver's shifts untouched
            cur_res = fake_session_state.schedule_result
            actual_cur_slots = {
                slot
                for slot, occ in cur_res.grid_lookup.items()
                if occ == target_driver
            }
            assert actual_cur_slots == expected_cur_slots
            assert not any(
                cur_res.grid_lookup[s] == OPEN_SHIFT_LABEL for s in expected_cur_slots
            )
            assert sum(
                1 for a in cur_res.assignments if a.driver == target_driver
            ) == len(expected_cur_slots)
            assert sum(
                1
                for t in range(cur_res.cycle_dates.cycle_length_days)
                if cur_res.driver_lookup.get((target_driver, t), ("OFF", "—"))[0]
                != "OFF"
            ) == len(expected_cur_slots)

            # 5. Stacked upcoming block STILL has all shifts untouched
            pub_blocks = sm_mod._get_published_schedule_blocks()
            assert len(pub_blocks) == 2
            reloaded_stacked = pub_blocks[1][2]
            actual_stacked_slots = {
                slot
                for slot, occ in reloaded_stacked.grid_lookup.items()
                if occ == target_driver
            }
            assert actual_stacked_slots == expected_stacked_slots

            # 6. Historic schedules STILL have target driver (with snapshot, without snapshot, AND seeded)
            history_records = run_async(load_schedule_history(auth_context=_MGR_CTX))
            ext_snaps = fake_session_state.archive_snapshots_map

            # 6a. Historic WITH snapshot
            h_with_snap_rec = next(
                r for r in history_records if r.record_id == rec_with_snap.record_id
            )
            reconstructed_with_snap = _reconstruct_schedule_from_history_record(
                h_with_snap_rec,
                ext_snapshots=ext_snaps,
                base_fleet=fake_session_state.fleet,
                base_drivers=fake_session_state.drivers,
                base_sys_params=fake_session_state.system_params,
                base_config=fake_session_state.config,
            )
            assert any(
                d.name == target_driver for d in reconstructed_with_snap.driver_profiles
            )
            assert sum(
                1
                for occ in reconstructed_with_snap.grid_lookup.values()
                if occ == target_driver
            ) == len(expected_cur_slots)

            # 6b. Historic WITHOUT snapshot (grid-backed + CALLED OUT cell)
            h_no_snap_rec = next(
                r for r in history_records if r.record_id == rec_no_snap.record_id
            )
            assert h_no_snap_rec.record_id not in ext_snaps
            reconstructed_no_snap = _reconstruct_schedule_from_history_record(
                h_no_snap_rec,
                ext_snapshots=ext_snaps,
                base_fleet=fake_session_state.fleet,
                base_drivers=fake_session_state.drivers,
                base_sys_params=fake_session_state.system_params,
                base_config=fake_session_state.config,
            )
            target_hist_prof = next(
                (
                    d
                    for d in reconstructed_no_snap.driver_profiles
                    if d.name == target_driver
                ),
                None,
            )
            assert target_hist_prof is not None
            assert target_hist_prof.status == "Inactive"
            assert reconstructed_no_snap.grid_lookup[
                target_first_slot
            ] == _format_called_out_cell(target_driver)
            assert (
                sum(
                    1
                    for occ in reconstructed_no_snap.grid_lookup.values()
                    if occ == target_driver
                )
                == len(expected_cur_slots) - 1
            )

            # 6c. Seeded historic record (empty grid_lookup_serialized)
            seed_rec = next(
                (r for r in history_records if not r.grid_lookup_serialized),
                HistoricalCycleRecord(
                    record_id="cycle-2026-10-11",
                    cycle_label="Cycle: Oct 11, 2026 – Oct 24, 2026",
                    saved_at="2026-10-24 18:00:00",
                    driver_shift_counts={target_driver: 8, "Morgan": 8},
                    driver_targets={target_driver: 8, "Morgan": 8},
                    grid_lookup_serialized={},
                    notes="Seeded cycle",
                ),
            )
            reconstructed_seed = _reconstruct_schedule_from_history_record(
                seed_rec,
                ext_snapshots=ext_snaps,
                base_fleet=fake_session_state.fleet,
                base_drivers=fake_session_state.drivers,
                base_sys_params=fake_session_state.system_params,
                base_config=fake_session_state.config,
            )
            seed_target_prof = next(
                (
                    d
                    for d in reconstructed_seed.driver_profiles
                    if d.name == target_driver
                ),
                None,
            )
            assert seed_target_prof is not None
            assert (
                seed_target_prof.previous_cycle_shifts
                == seed_rec.driver_shift_counts[target_driver]
            )
            assert seed_target_prof.target_2wk == seed_rec.driver_targets[target_driver]
            assert (
                reconstructed_seed.status
                == "ARCHIVED — Summary Only (No Grid Snapshot)"
            )
            assert reconstructed_seed.assignments == []
            assert reconstructed_seed.grid_lookup == {}

            # 7. Archiving the current schedule AFTER removing driver still records their stats
            post_remove_archive = run_async(
                archive_current_schedule(
                    cur_res,
                    cycle_label="Cycle Post-Removal Archive",
                    notes="Archived after Alex left roster",
                    auth_context=_MGR_CTX,
                )
            )
            assert post_remove_archive.driver_shift_counts[target_driver] == len(
                expected_cur_slots
            )

            # 8. Mid-cycle re-solve with locked days preserves Alex on locked days (0..3)
            #    and never schedules Alex on unlocked days (4..13)
            locked_target_slots = {s for s in expected_cur_slots if s[0] < 4}
            solve_cfg = deepcopy(fake_session_state.config)
            solve_cfg.freeze_before_day_idx = 4
            solve_cfg.time_limit_seconds = 5.0
            solve_cfg.num_search_workers = 1
            re_solved = FleetScheduleSolver(
                fleet=deepcopy(fake_session_state.fleet),
                drivers=deepcopy(fake_session_state.drivers),
                system_params=deepcopy(fake_session_state.system_params),
                cycle_dates=deepcopy(fake_session_state.cycle_dates),
                config=solve_cfg,
                previous_result=cur_res,
            ).solve(anchor_to_reference=False)
            assert "OPTIMAL" in re_solved.status or "FEASIBLE" in re_solved.status
            for slot in locked_target_slots:
                assert re_solved.grid_lookup[slot] == target_driver
            assert not any(
                slot[0] >= 4 and occ == target_driver
                for slot, occ in re_solved.grid_lookup.items()
            )

            # 9. Excel export of current schedule includes removed driver's individual sheet
            xlsx_bytes = _export_schedule_to_excel_crew_aware(
                cur_res, auth_context=_MGR_CTX
            )
            wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes))
            assert target_driver in wb.sheetnames
    finally:
        run_async(bg_engine.dispose())


def test_reconstruct_history_recovers_custom_removed_driver_not_in_defaults() -> None:
    """Verifies a custom driver (not in default_data) who worked Afternoon shifts in a historic
    schedule without an ext snapshot is fully preserved with inferred shift_type='Afternoon'."""
    fleet = get_default_fleet()
    active_drivers = get_default_drivers()
    custom_name = "Devon K"

    grid_ser = {
        "0|102|Afternoon": custom_name,
        "2|102|Afternoon": custom_name,
        "4|102|Afternoon": _format_called_out_cell(custom_name),
        "0|102|Morning": "Morgan",
    }
    rec = HistoricalCycleRecord(
        record_id="cycle-custom-former",
        cycle_label="Cycle: Sep 13, 2026 – Sep 26, 2026",
        saved_at="2026-09-26 18:00:00",
        driver_shift_counts={custom_name: 3, "Morgan": 1},
        driver_targets={custom_name: 6, "Morgan": 8},
        grid_lookup_serialized=grid_ser,
        notes="Custom driver history",
    )

    reconstructed = _reconstruct_schedule_from_history_record(
        rec,
        ext_snapshots={},
        base_fleet=fleet,
        base_drivers=active_drivers,
        base_sys_params=SystemConstraintParams(),
        base_config=SolverConfig(),
    )
    devon_prof = next(
        (d for d in reconstructed.driver_profiles if d.name == custom_name), None
    )
    assert devon_prof is not None
    assert devon_prof.shift_type == "Afternoon"
    assert devon_prof.status == "Inactive"
    assert devon_prof.target_2wk == 6
    assert reconstructed.grid_lookup[(0, "102", "Afternoon")] == custom_name
    assert reconstructed.grid_lookup[(2, "102", "Afternoon")] == custom_name
    assert reconstructed.grid_lookup[
        (4, "102", "Afternoon")
    ] == _format_called_out_cell(custom_name)
    assert reconstructed.driver_lookup[(custom_name, 0)] == ("Afternoon", "102")
    assert reconstructed.driver_lookup[(custom_name, 4)] == (
        "CALLED OUT (Afternoon)",
        "102",
    )


def test_individual_schedule_view_resolves_former_driver_profile_accurately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verifies individual schedule helpers resolve a removed driver's own profile instead of
    silently falling back to `driver_profiles[0]`."""
    fleet = get_default_fleet()
    full_drivers = get_default_drivers()
    res = build_control_panel_baseline_result(
        fleet, full_drivers, SystemConstraintParams(), CycleDateConfig(), SolverConfig()
    )
    res.driver_profiles = [d for d in res.driver_profiles if d.name != "Alex"]

    resolved_prof = _resolve_driver_profile_for_view(res, "Alex")
    assert resolved_prof.name == "Alex"
    assert resolved_prof.status == "Inactive"

    df = _build_individual_dataframe(
        res,
        "Alex",
        driver_callouts_by_date={},
        auth_context=_MGR_CTX,
    )
    on_shift_rows = df[df["Status"].str.contains("ON SHIFT")]
    assert len(on_shift_rows) >= 6

    captured_md: list[str] = []
    monkeypatch.setattr(
        st, "markdown", lambda body, **_k: captured_md.append(str(body))
    )
    w1_cnt, w2_cnt, _ = _render_driver_calendar_weeks_html(
        res,
        "Alex",
        driver_callouts_by_date={},
        auth_context=_MGR_CTX,
    )
    assert (
        len(captured_md) == 2
    )  # 2 week sections (each wrapping week header + card grid)
    assert all("cal-week-title" in s and "cal-grid-7" in s for s in captured_md)
    assert w1_cnt + w2_cnt == len(on_shift_rows)


@pytest.mark.asyncio
async def test_adversarial_activate_promote_restore_draft_readd_and_manager_actions(
    fake_session_state: AttrDict,
) -> None:
    """Adversarial end-to-end audit covering:
    1. Promoting a stale stacked block never resurrects removed drivers or drops newly added drivers.
    2. Restoring a historic schedule never resurrects removed drivers, drops new drivers, or clobbers active rules.
    3. Cloning a live schedule with a removed driver into Draft Sandbox does not pollute draft_res.driver_profiles.
    4. Manager Call-Out and Mark-Open actions work cleanly on a removed driver's preserved shifts.
    5. Rolling call-out metrics include the removed driver's shifts & call-outs.
    6. Re-adding the previously removed driver mid-cycle preserves their existing shifts.
    """
    bg_engine = run_async(_create_fk_sqlite_engine())
    bg_session_factory = async_sessionmaker(
        bind=bg_engine, class_=AsyncSession, expire_on_commit=False
    )

    @asynccontextmanager
    async def _bg_get_db_session():
        async with bg_session_factory() as s:
            yield s

    async def _noop_init_db() -> None:
        return None

    fleet = get_default_fleet()
    orig_drivers = get_default_drivers()
    sys_params = SystemConstraintParams()
    cur_cd = CycleDateConfig(week1_start=date(2026, 10, 25))
    config = SolverConfig(time_limit_seconds=5.0, num_search_workers=1)
    cur_res = build_control_panel_baseline_result(
        fleet, orig_drivers, sys_params, cur_cd, config
    )

    stacked_cd = CycleDateConfig(week1_start=date(2026, 11, 8))
    stacked_res = build_control_panel_baseline_result(
        deepcopy(fleet),
        deepcopy(orig_drivers),
        deepcopy(sys_params),
        stacked_cd,
        deepcopy(config),
    )
    alex_stacked_slots = {
        slot for slot, occ in stacked_res.grid_lookup.items() if occ == "Alex"
    }
    assert len(alex_stacked_slots) >= 6

    try:
        with (
            patch.object(st, "session_state", fake_session_state),
            patch.object(sp_mod, "get_db_session", _bg_get_db_session),
            patch.object(sp_mod, "init_db", _noop_init_db),
            patch.object(hs_mod, "get_db_session", _bg_get_db_session),
            patch.object(hs_mod, "init_db", _noop_init_db),
            patch.object(sm_mod, "get_db_session", _bg_get_db_session),
            patch.object(sm_mod, "init_db", _noop_init_db),
            patch.object(sr_mod, "get_db_session", _bg_get_db_session),
            patch.object(sr_mod, "init_db", _noop_init_db),
            patch.object(att_mod, "get_db_session", _bg_get_db_session),
            patch.object(att_mod, "init_db", _noop_init_db),
        ):
            run_async(
                save_persistent_app_state(
                    fleet=fleet,
                    drivers=orig_drivers,
                    system_params=sys_params,
                    cycle_dates=cur_cd,
                    config=config,
                    schedule_result=cur_res,
                    auth_context=_MGR_CTX,
                )
            )
            run_async(
                sp_mod._save_stacked_blocks_to_db(
                    [
                        _serialize_schedule_result(
                            stacked_res, block_label="Stale Stacked"
                        )
                    ],
                    auth_context=_MGR_CTX,
                )
            )
            sm_mod._refresh_session_cache_from_db(auth_context=_MGR_CTX)

            # Remove Alex and add brand-new 2-person-qualified driver "Devon K"
            run_async(
                sp_mod._remove_driver_from_roster_db("Alex", auth_context=_MGR_CTX)
            )
            new_devon = _set_driver_qualified_attr(
                DriverProfile(
                    name="Devon K",
                    shift_type="Morning",
                    status="Active",
                    avail_days_per_wk=7,
                    min_wkly=3,
                    max_wkly=5,
                    target_2wk=8,
                    target_w1=4,
                    target_w2=4,
                    preferred_vehicles=["102"],
                    available_weekdays=[0, 1, 2, 3, 4, 5, 6],
                    unavailable_days=[],
                ),
                True,
            )
            run_async(
                sp_mod._add_new_driver_to_roster_db(
                    new_devon, "devon.k@example.com", auth_context=_MGR_CTX
                )
            )
            sm_mod._refresh_session_cache_from_db(auth_context=_MGR_CTX)

            # 1. Cloning active schedule into Draft Sandbox must NOT inject Alex into draft driver_profiles
            cloned_draft, lbl, notes = ds_mod._initialize_new_draft_result(
                "clone_active", auth_context=_MGR_CTX
            )
            draft_payload = _serialize_schedule_result(
                cloned_draft, block_label=lbl, notes=notes
            )
            deserialized_draft = _deserialize_schedule_result(
                draft_payload,
                fallback_fleet=fake_session_state.fleet,
                fallback_drivers=fake_session_state.drivers,
            )
            assert all(d.name != "Alex" for d in deserialized_draft.driver_profiles)
            assert any(occ == "Alex" for occ in deserialized_draft.grid_lookup.values())

            # 2. Promoting stale stacked block must NOT resurrect Alex OR delete Devon K,
            #    while preserving Alex's shifts on the promoted block
            stale_blk = sm_mod._get_published_schedule_blocks()[1][2]
            sm_mod._activate_schedule_result_as_primary(
                stale_blk,
                archive_outgoing=True,
                outgoing_notes="Auto-archived before promoting stale stacked block",
                remove_from_stacked_if_present=True,
                preserve_active_roster_profiles=False,
                auth_context=_MGR_CTX,
            )
            fake_session_state.clear()
            sm_mod._refresh_session_cache_from_db(auth_context=_MGR_CTX)

            roster_after_promote = {d.name for d in fake_session_state.drivers}
            assert "Alex" not in roster_after_promote
            assert "Devon K" in roster_after_promote
            devon_after = next(
                d for d in fake_session_state.drivers if d.name == "Devon K"
            )
            assert devon_after.two_person_qualified is True
            assert fake_session_state.system_params.total_driver_headcount == len(
                roster_after_promote
            )

            promoted_grid = fake_session_state.schedule_result.grid_lookup
            assert {
                slot for slot, occ in promoted_grid.items() if occ == "Alex"
            } == alex_stacked_slots

            # 3. Restoring archived Oct 25 cycle with preserve_active_roster_profiles=True
            #    must NOT resurrect Alex or drop Devon K or clobber active rules
            for d in fake_session_state.drivers:
                if d.name == "Morgan":
                    d.priority_boost = True
            sp_mod._persist_and_sync_state(
                driver_updates=list(fake_session_state.drivers),
                auth_context=_MGR_CTX,
            )

            hist_recs = run_async(load_schedule_history(auth_context=_MGR_CTX))
            oct_rec = next(r for r in hist_recs if "Oct 25" in r.cycle_label)
            restored_past = _reconstruct_schedule_from_history_record(
                oct_rec,
                ext_snapshots=fake_session_state.archive_snapshots_map,
                base_fleet=fake_session_state.fleet,
                base_drivers=fake_session_state.drivers,
                base_sys_params=fake_session_state.system_params,
                base_config=fake_session_state.config,
            )
            assert any(d.name == "Alex" for d in restored_past.driver_profiles)

            sm_mod._activate_schedule_result_as_primary(
                restored_past,
                archive_outgoing=False,
                preserve_active_roster_profiles=True,
                auth_context=_MGR_CTX,
            )
            fake_session_state.clear()
            sm_mod._refresh_session_cache_from_db(auth_context=_MGR_CTX)

            roster_after_restore = {d.name for d in fake_session_state.drivers}
            assert "Alex" not in roster_after_restore
            assert "Devon K" in roster_after_restore
            morgan_after = next(
                d for d in fake_session_state.drivers if d.name == "Morgan"
            )
            assert morgan_after.priority_boost is True
            assert any(
                occ == "Alex"
                for occ in fake_session_state.schedule_result.grid_lookup.values()
            )

            # 4. Manager marks one of Alex's preserved shifts CALLED OUT and another OPEN
            alex_live_slots = sorted(
                slot
                for slot, occ in fake_session_state.schedule_result.grid_lookup.items()
                if occ == "Alex"
            )
            co_day, co_veh, co_shf = alex_live_slots[0]
            open_day, open_veh, open_shf = alex_live_slots[1]

            run_async(
                sr_mod._execute_mark_slot_called_out(
                    day_idx=co_day,
                    vehicle_id=co_veh,
                    shift=co_shf,
                    driver_name="Alex",
                    block_week_of=cur_cd.week1_start.isoformat(),
                    vacate_to_open=False,
                    notes="Sick call-out after removal",
                    auth_context=_MGR_CTX,
                )
            )
            run_async(
                sr_mod._execute_mark_slot_open(
                    day_idx=open_day,
                    vehicle_id=open_veh,
                    shift=open_shf,
                    block_week_of=cur_cd.week1_start.isoformat(),
                    auth_context=_MGR_CTX,
                )
            )
            fake_session_state.clear()
            sm_mod._refresh_session_cache_from_db(auth_context=_MGR_CTX)

            refreshed_grid = fake_session_state.schedule_result.grid_lookup
            assert refreshed_grid[(co_day, co_veh, co_shf)] == _format_called_out_cell(
                "Alex"
            )
            assert refreshed_grid[(open_day, open_veh, open_shf)] == OPEN_SHIFT_LABEL
            assert refreshed_grid[alex_live_slots[2]] == "Alex"

            # 5. Rolling call-out metrics include removed driver Alex and their call-out
            with patch.object(
                att_mod, "_pacific_today", return_value=date(2026, 11, 10)
            ):
                metrics = att_mod._compute_rolling_callout_metrics(
                    window_days=60,
                    include_future_cycle_days=True,
                    auth_context=_MGR_CTX,
                )
            alex_row = next(
                (r for r in metrics["driver_rows"] if r["Driver"] == "Alex"), None
            )
            assert alex_row is not None
            assert alex_row["Call-Outs"] == 1
            assert alex_row["Scheduled Shifts"] >= len(alex_live_slots) - 1

            # 6. Re-adding Alex mid-cycle preserves their remaining shifts on the current schedule
            readded_alex = next(d for d in get_default_drivers() if d.name == "Alex")
            run_async(
                sp_mod._add_new_driver_to_roster_db(
                    readded_alex, "alex@example.com", auth_context=_MGR_CTX
                )
            )
            fake_session_state.clear()
            sm_mod._refresh_session_cache_from_db(auth_context=_MGR_CTX)

            assert any(d.name == "Alex" for d in fake_session_state.drivers)
            assert (
                fake_session_state.schedule_result.grid_lookup[alex_live_slots[2]]
                == "Alex"
            )
            assert fake_session_state.schedule_result.grid_lookup[
                (co_day, co_veh, co_shf)
            ] == _format_called_out_cell("Alex")
    finally:
        run_async(bg_engine.dispose())


def test_adversarial_open_shift_email_excludes_removed_driver_on_stale_stacked_block(
    fake_session_state: AttrDict,
) -> None:
    """Verifies `_find_eligible_drivers_for_open_shift` never emails a removed driver even if
    an older stacked block's serialized `driver_profiles` still lists them as Active."""
    fleet = get_default_fleet()
    full_drivers = get_default_drivers()
    stacked_res = build_control_panel_baseline_result(
        fleet,
        full_drivers,
        SystemConstraintParams(),
        CycleDateConfig(week1_start=date(2026, 11, 8)),
        SolverConfig(),
    )
    for k, v in list(stacked_res.grid_lookup.items()):
        if k[0] == 0 and v == "Alex":
            stacked_res.grid_lookup[k] = OPEN_SHIFT_LABEL
    stacked_res.driver_lookup[("Alex", 0)] = ("OFF", "—")

    active_without_alex = [d for d in full_drivers if d.name != "Alex"]

    eligible_explicit = _find_eligible_drivers_for_open_shift(
        stacked_res,
        day_idx=0,
        raw_shift="Morning",
        match_shift_type_only=True,
        vehicle_id="102",
        active_roster=active_without_alex,
    )
    assert "Alex" not in {d.name for d, _, _ in eligible_explicit}

    fake_session_state["drivers"] = active_without_alex
    with patch.object(st, "session_state", fake_session_state):
        eligible_fallback = _find_eligible_drivers_for_open_shift(
            stacked_res,
            day_idx=0,
            raw_shift="Morning",
            match_shift_type_only=True,
            vehicle_id="102",
        )
    assert "Alex" not in {d.name for d, _, _ in eligible_fallback}


def test_adversarial_excel_reimport_does_not_rewrite_removed_alex_a_to_alex_n() -> None:
    """Verifies removing 'Alex A' (while 'Alex N' remains active) never causes Excel re-import
    to silently rewrite 'Alex A' cells to 'Alex N' via first-name fallback, while unknown
    typos like 'Alex X' are rejected."""
    fleet = get_default_fleet()
    base_res = build_control_panel_baseline_result(
        fleet,
        get_default_drivers(),
        SystemConstraintParams(),
        CycleDateConfig(),
        SolverConfig(),
    )
    res, full_drivers = _rename_drivers_in_result(
        base_res, {"Alex": "Alex A", "Chris": "Alex N"}
    )
    alex_a_slots = {slot for slot, occ in res.grid_lookup.items() if occ == "Alex A"}
    alex_n_slots = {slot for slot, occ in res.grid_lookup.items() if occ == "Alex N"}
    assert len(alex_a_slots) >= 6
    assert len(alex_n_slots) >= 6

    xlsx_bytes = _export_schedule_to_excel_crew_aware(res, auth_context=_MGR_CTX)

    active_without_alex_a = [d for d in full_drivers if d.name != "Alex A"]
    imported = import_schedule_from_excel(
        xlsx_bytes,
        base_fleet=deepcopy(fleet),
        base_drivers=active_without_alex_a,
        base_system_params=SystemConstraintParams(),
        base_cycle_dates=CycleDateConfig(),
        base_config=SolverConfig(),
    )

    assert {
        slot for slot, occ in imported.grid_lookup.items() if occ == "Alex A"
    } == alex_a_slots
    assert {
        slot for slot, occ in imported.grid_lookup.items() if occ == "Alex N"
    } == alex_n_slots

    # Unknown typo "Alex X" must raise ValueError instead of silently matching "Alex N"
    wb_typo = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=False)
    ws_master = wb_typo["2-Week Master Schedule"]
    replaced = False
    for r in range(2, ws_master.max_row + 1):
        for c in range(3, ws_master.max_column + 1):
            if str(ws_master.cell(row=r, column=c).value or "").strip() == "Alex A":
                ws_master.cell(row=r, column=c, value="Alex X")
                replaced = True
                break
        if replaced:
            break
    assert replaced
    typo_buf = io.BytesIO()
    wb_typo.save(typo_buf)
    with pytest.raises(ValueError, match="Alex X"):
        import_schedule_from_excel(
            typo_buf.getvalue(),
            base_fleet=deepcopy(fleet),
            base_drivers=active_without_alex_a,
            base_system_params=SystemConstraintParams(),
            base_cycle_dates=CycleDateConfig(),
            base_config=SolverConfig(),
        )


def test_adversarial_mid_cycle_resolve_preserves_removed_driver_on_locked_seat2_after_downgrade() -> (
    None
):
    """Verifies a removed driver on Seat 2 of a 2-crew van on a locked day (t < freeze_cutoff)
    is preserved even if the van is downgraded from 2-crew to 1-crew for unlocked days."""
    fleet = get_default_fleet()
    full_drivers = get_default_drivers()
    for v in fleet:
        _set_vehicle_crew_size_attr(v, 2 if v.vehicle_id == "102" else 1)

    prev_res = build_control_panel_baseline_result(
        deepcopy(fleet),
        deepcopy(full_drivers),
        SystemConstraintParams(),
        CycleDateConfig(),
        SolverConfig(),
    )
    for (t_k, v_k, s_k), occ in list(prev_res.grid_lookup.items()):
        if t_k == 1 and occ == "Alex":
            prev_res.grid_lookup[(t_k, v_k, s_k)] = OPEN_SHIFT_LABEL
    prev_res.grid_lookup[(1, "102", f"Morning{SEAT_2_SUFFIX}")] = "Alex"
    prev_res.driver_lookup[("Alex", 1)] = ("Morning", "102")

    active_drivers = [d for d in full_drivers if d.name != "Alex"]
    downgraded_fleet = deepcopy(fleet)
    for v in downgraded_fleet:
        _set_vehicle_crew_size_attr(v, 1)

    cfg = SolverConfig(
        freeze_before_day_idx=4,
        preserve_existing_schedule=True,
        time_limit_seconds=5.0,
        num_search_workers=1,
    )
    solved = FleetScheduleSolver(
        fleet=downgraded_fleet,
        drivers=active_drivers,
        system_params=SystemConstraintParams(),
        cycle_dates=CycleDateConfig(),
        config=cfg,
        previous_result=prev_res,
    ).solve(anchor_to_reference=False)

    assert "OPTIMAL" in solved.status or "FEASIBLE" in solved.status
    assert solved.grid_lookup.get((1, "102", f"Morning{SEAT_2_SUFFIX}")) == "Alex"
    assert not any(
        slot[0] >= 4 and (SEAT_2_SUFFIX in slot[2] or occ == "Alex")
        for slot, occ in solved.grid_lookup.items()
    )


def test_adversarial_streamlit_ui_smoke_with_removed_driver_manager_and_driver_view() -> (
    None
):
    """Runs real Streamlit AppTest verifying:
    1. Manager Mode renders Control Panel, Master Board, Individual Schedule, and Past Schedules
       with removed driver 'Alex' preserved and selectable in Manager dropdowns while excluded
       from the Remove Driver selector.
    2. Driver View strictly isolates Master Board highlight & Individual Schedule dropdowns to
       active roster drivers only (zero removed or called-out-only driver leaks)."""
    from streamlit.testing.v1 import AppTest

    mgr_smoke_script = """
import os
from copy import deepcopy
from datetime import date
from unittest.mock import patch
import streamlit as st
from src.auth import (
    SESSION_MANAGER_EMAIL_KEY,
    SESSION_PASSCODE_VERIFIED_KEY,
    SESSION_PASSCODE_VERSION_KEY,
)
from src.default_data import (
    build_control_panel_baseline_result,
    get_default_drivers,
    get_default_fleet,
)
from src.models import (
    CycleDateConfig,
    HistoricalCycleRecord,
    SolverConfig,
    SystemConstraintParams,
)
from src.ui.control_panel_tab import _render_control_panel_tab
from src.ui.individual_schedule import _render_individual_driver_schedule_view
from src.ui.master_board import _render_master_schedule_section
from src.ui.past_schedules_tab import _render_past_schedules_tab

os.environ["DESIGNATED_MANAGER_EMAILS"] = "fleet.manager@example.com"
os.environ["MANAGER_PIN"] = "654321"

fleet = deepcopy(get_default_fleet())
full_drivers = deepcopy(get_default_drivers())
active_drivers = [d for d in full_drivers if d.name != "Alex"]
cd = CycleDateConfig(week1_start=date(2026, 10, 25))
cfg = SolverConfig()
sp = SystemConstraintParams(
    total_driver_headcount=len(active_drivers),
    morning_drivers_headcount=sum(1 for d in active_drivers if d.shift_type == "Morning"),
    afternoon_drivers_headcount=sum(1 for d in active_drivers if d.shift_type == "Afternoon"),
)

cur_res = build_control_panel_baseline_result(fleet, full_drivers, sp, cd, cfg)
cur_res.driver_profiles = active_drivers

hist_rec = HistoricalCycleRecord(
    record_id="cycle-2026-10-11",
    cycle_label="Cycle: Oct 11, 2026 – Oct 24, 2026",
    saved_at="2026-10-24 18:00:00",
    driver_shift_counts={"Alex": 8, "Morgan": 8},
    driver_targets={"Alex": 8, "Morgan": 8},
    grid_lookup_serialized={f"{k[0]}|{k[1]}|{k[2]}": v for k, v in cur_res.grid_lookup.items()},
    notes="Historic cycle before Alex left",
)

st.session_state.fleet = fleet
st.session_state.drivers = active_drivers
st.session_state.system_params = sp
st.session_state.cycle_dates = cd
st.session_state.config = cfg
st.session_state.schedule_result = cur_res
st.session_state.stacked_blocks_raw = []
st.session_state.history_records = [hist_rec]
st.session_state.archive_snapshots_map = {}
st.session_state.custom_driver_emails = {}
st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
st.session_state[SESSION_PASSCODE_VERSION_KEY] = 1
st.session_state[SESSION_MANAGER_EMAIL_KEY] = "fleet.manager@example.com"

with patch("src.ui.individual_schedule._get_driver_callouts_by_date", return_value={}):
    _render_control_panel_tab(cur_res, cd)
    _render_master_schedule_section(cur_res, cd, key_prefix="audit_master")
    _render_individual_driver_schedule_view(
        cur_res,
        driver_name="Alex",
        show_manager_metrics=True,
        key_prefix="audit_indiv",
    )
    _render_past_schedules_tab(cur_res, cd)
"""
    at_mgr = AppTest.from_string(mgr_smoke_script, default_timeout=20)
    at_mgr.run()
    assert not at_mgr.exception, f"Manager Streamlit smoke raised: {at_mgr.exception}"

    hl_box = at_mgr.selectbox(key="audit_master_master_hl_driver")
    assert any("Alex" in str(opt) for opt in hl_box.options)

    past_indiv_box = at_mgr.selectbox(key="past_indiv_drv_cycle-2026-10-11")
    assert "Alex (Former)" in past_indiv_box.options

    rem_box = at_mgr.selectbox(key="rem_drv_select_cp_tab")
    assert "Alex" not in rem_box.options

    all_md = "\n".join(m.value for m in at_mgr.markdown)
    assert "Alex" in all_md

    # Driver View smoke: removed driver 'Alex' and called-out-only 'Charlie' must NOT appear in dropdowns
    drv_smoke_script = """
from copy import deepcopy
from datetime import date
from unittest.mock import patch
import streamlit as st
from src.auth import (
    SESSION_DRIVER_NAME_KEY,
    SESSION_DRIVER_PIN_VERSION_KEY,
    SESSION_PASSCODE_VERIFIED_KEY,
    SESSION_PASSCODE_VERSION_KEY,
)
from src.default_data import (
    build_control_panel_baseline_result,
    get_default_drivers,
    get_default_fleet,
)
from src.models import (
    CycleDateConfig,
    SolverConfig,
    SystemConstraintParams,
)
from src.ui.individual_schedule import _render_individual_driver_schedule_view
from src.ui.master_board import _render_master_schedule_section

fleet = deepcopy(get_default_fleet())
full_drivers = deepcopy(get_default_drivers())
active_drivers = [d for d in full_drivers if d.name != "Alex"]
cd = CycleDateConfig(week1_start=date(2026, 10, 25))
cfg = SolverConfig()
sp = SystemConstraintParams(total_driver_headcount=len(active_drivers))

cur_res = build_control_panel_baseline_result(fleet, full_drivers, sp, cd, cfg)
cur_res.driver_profiles = active_drivers
cur_res.grid_lookup[(0, "102", "Afternoon")] = "CALLED OUT: Charlie"

st.session_state.fleet = fleet
st.session_state.drivers = active_drivers
st.session_state.system_params = sp
st.session_state.cycle_dates = cd
st.session_state.config = cfg
st.session_state.schedule_result = cur_res
st.session_state.stacked_blocks_raw = []
st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
st.session_state[SESSION_PASSCODE_VERSION_KEY] = 1
st.session_state[SESSION_DRIVER_NAME_KEY] = "Avery"
st.session_state[SESSION_DRIVER_PIN_VERSION_KEY] = 1

async def _fake_pin_status(_drv: str):
    from src.auth_store import DriverPinStatus
    return DriverPinStatus(driver_name=_drv, has_pin=False, pin_version=None, updated_at=None, reset_by=None)

with (
    patch("src.ui.individual_schedule._get_driver_callouts_by_date", return_value={}),
    patch("src.ui.individual_schedule.get_driver_pin_status", side_effect=_fake_pin_status),
):
    _render_master_schedule_section(cur_res, cd, key_prefix="drv_master")
    _render_individual_driver_schedule_view(cur_res, key_prefix="drv_indiv")
"""
    at_drv = AppTest.from_string(drv_smoke_script, default_timeout=20)
    at_drv.run()
    assert not at_drv.exception, (
        f"Driver View Streamlit smoke raised: {at_drv.exception}"
    )

    drv_hl_box = at_drv.selectbox(key="drv_master_master_hl_driver")
    assert not any("Alex" in str(opt) for opt in drv_hl_box.options)
    assert not any("Charlie" in str(opt) for opt in drv_hl_box.options)
    assert any("Morgan" in str(opt) for opt in drv_hl_box.options)

    drv_indiv_box = at_drv.selectbox(key="drv_indiv_auto_driver_select")
    assert not any("Alex" in str(opt) for opt in drv_indiv_box.options)
    assert not any("Charlie" in str(opt) for opt in drv_indiv_box.options)
    assert "Morgan" in drv_indiv_box.options


def test_excel_export_reimport_preserves_alex_a_and_alex_n_after_removal_and_scans_all_cp_rows() -> (
    None
):
    """Removing 'Alex A' (leaving 'Alex N' as the only active 'Alex') must NOT cause
    Excel export to strip initials into ambiguous 'Alex' cells, and round-trip re-import
    must preserve every 'Alex A' and 'Alex N' shift accurately while still scanning
    all active Control_Panel driver rows even when multiple former drivers are present."""
    fleet = get_default_fleet()
    cd = CycleDateConfig(week1_start=date(2026, 10, 25), cycle_length_days=14)
    sp = SystemConstraintParams()
    cfg = SolverConfig()

    raw_base = build_control_panel_baseline_result(
        fleet, get_default_drivers(), sp, cd, cfg
    )
    base_res, full_drivers = _rename_drivers_in_result(
        raw_base, {"Alex": "Alex A", "Chris": "Alex N"}
    )
    removed_names = {"Alex A", "Taylor", "Jordan"}
    active_drivers = [d for d in full_drivers if d.name not in removed_names]
    res_after_removal = deepcopy(base_res)
    res_after_removal.driver_profiles = deepcopy(active_drivers)

    orig_alex_a_slots = {
        slot for slot, occ in res_after_removal.grid_lookup.items() if occ == "Alex A"
    }
    orig_alex_n_slots = {
        slot for slot, occ in res_after_removal.grid_lookup.items() if occ == "Alex N"
    }
    assert orig_alex_a_slots
    assert orig_alex_n_slots

    xlsx_bytes = _export_schedule_to_excel_crew_aware(
        res_after_removal, auth_context=_MGR_CTX
    )

    wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=False)
    ws_master = wb["2-Week Master Schedule"]
    exported_vals = {
        str(ws_master.cell(row=r, column=c).value).strip()
        for r in range(2, ws_master.max_row + 1)
        for c in range(3, ws_master.max_column + 1)
        if ws_master.cell(row=r, column=c).value is not None
    }
    assert "Alex A" in exported_vals
    assert "Alex N" in exported_vals
    assert "Alex" not in exported_vals

    ws_cp = wb["Control_Panel"]
    last_active_row = None
    last_active_name = None
    for r in range(17, ws_cp.max_row + 1):
        val = str(ws_cp.cell(row=r, column=1).value or "").strip()
        if val.lower().startswith("total scheduled shifts"):
            break
        if val and val not in removed_names:
            last_active_row = r
            last_active_name = val
    assert last_active_row is not None and last_active_name is not None
    ws_cp.cell(row=last_active_row, column=7, value=10)
    buf = io.BytesIO()
    wb.save(buf)

    reimported = import_schedule_from_excel(
        buf.getvalue(),
        base_fleet=fleet,
        base_drivers=deepcopy(active_drivers),
        base_system_params=sp,
        base_cycle_dates=cd,
        base_config=cfg,
    )

    assert {
        slot for slot, occ in reimported.grid_lookup.items() if occ == "Alex A"
    } == orig_alex_a_slots
    assert {
        slot for slot, occ in reimported.grid_lookup.items() if occ == "Alex N"
    } == orig_alex_n_slots
    assert removed_names.isdisjoint({d.name for d in reimported.driver_profiles})
    last_prof = next(
        d for d in reimported.driver_profiles if d.name == last_active_name
    )
    assert last_prof.target_2wk == 10


def test_draft_roster_reconciliation_prevents_removed_driver_rescheduling_while_preserving_locked_shifts() -> (
    None
):
    """When a Draft was serialized BEFORE a driver was removed and a new driver was added,
    reconciling against the active roster drops the removed driver from `driver_profiles`,
    keeps the new hire, and preserves the removed driver's locked shifts (< freeze_cutoff)."""
    fleet = get_default_fleet()
    full_drivers = get_default_drivers()
    cd = CycleDateConfig(week1_start=date(2026, 10, 25), cycle_length_days=14)
    sp = SystemConstraintParams()
    cfg = SolverConfig(
        time_limit_seconds=5.0,
        freeze_before_day_idx=3,
        preserve_existing_schedule=True,
        num_search_workers=1,
    )

    stale_draft = build_control_panel_baseline_result(fleet, full_drivers, sp, cd, cfg)
    locked_alex_slots = {
        slot
        for slot, occ in stale_draft.grid_lookup.items()
        if occ == "Alex" and slot[0] < 3
    }
    assert locked_alex_slots

    active_roster = [d for d in deepcopy(full_drivers) if d.name != "Alex"]
    devon = DriverProfile(
        name="Devon K",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=7,
        min_wkly=3,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
        preferred_vehicles=["102"],
        available_weekdays=[0, 1, 2, 3, 4, 5, 6],
        unavailable_days=[],
    )
    active_roster.append(devon)

    stale_draft.driver_profiles = _reconcile_driver_profiles_with_active_roster(
        stale_draft,
        active_roster,
        preserve_active_roster_profiles=False,
    )
    reconciled_names = {d.name for d in stale_draft.driver_profiles}
    assert "Alex" not in reconciled_names
    assert "Devon K" in reconciled_names

    solved_draft = FleetScheduleSolver(
        fleet=stale_draft.fleet,
        drivers=stale_draft.driver_profiles,
        system_params=stale_draft.system_params,
        cycle_dates=cd,
        config=cfg,
        previous_result=stale_draft,
    ).solve(anchor_to_reference=False)

    for slot in locked_alex_slots:
        assert solved_draft.grid_lookup.get(slot) == "Alex"
    assert not [
        slot
        for slot, occ in solved_draft.grid_lookup.items()
        if occ == "Alex" and slot[0] >= 3
    ]


@pytest.mark.asyncio
async def test_load_persistent_app_state_restores_former_driver_called_out_and_off_days(
    fake_session_state: AttrDict,
) -> None:
    """Calling `load_persistent_app_state()` directly from DB after removing a driver who has
    both worked shifts and a `CALLED OUT:` cell restores worked shifts, the `CALLED OUT`
    driver_lookup entry, and initialized OFF days for that former driver."""
    bg_engine = run_async(_create_fk_sqlite_engine())
    bg_session_factory = async_sessionmaker(
        bind=bg_engine, class_=AsyncSession, expire_on_commit=False
    )

    @asynccontextmanager
    async def _bg_get_db_session():
        async with bg_session_factory() as s:
            yield s

    async def _noop_init_db() -> None:
        return None

    fleet = get_default_fleet()
    drivers = get_default_drivers()
    sp = SystemConstraintParams()
    cd = CycleDateConfig(week1_start=date(2026, 10, 25), cycle_length_days=14)
    cfg = SolverConfig()
    baseline = build_control_panel_baseline_result(fleet, drivers, sp, cd, cfg)

    alex_slots = sorted(
        [
            (int(a.day_idx), a.vehicle, a.shift)
            for a in baseline.assignments
            if a.driver == "Alex"
        ]
    )
    assert len(alex_slots) >= 2
    callout_day, callout_veh, callout_shf = alex_slots[0]
    worked_day, worked_veh, worked_shf = alex_slots[1]

    try:
        with (
            patch.object(st, "session_state", fake_session_state),
            patch.object(hs_mod, "get_db_session", _bg_get_db_session),
            patch.object(hs_mod, "init_db", _noop_init_db),
            patch.object(sp_mod, "get_db_session", _bg_get_db_session),
            patch.object(sp_mod, "init_db", _noop_init_db),
            patch.object(sr_mod, "get_db_session", _bg_get_db_session),
            patch.object(sr_mod, "init_db", _noop_init_db),
        ):
            fake_session_state.fleet = fleet
            fake_session_state.drivers = drivers
            fake_session_state.system_params = sp
            fake_session_state.cycle_dates = cd
            fake_session_state.config = cfg
            fake_session_state.schedule_result = baseline
            fake_session_state.custom_driver_emails = {}
            fake_session_state.driver_two_person_qualified = {}
            fake_session_state.vehicle_crew_sizes = {v.vehicle_id: 1 for v in fleet}

            run_async(
                save_persistent_app_state(
                    fleet, drivers, sp, cd, cfg, baseline, auth_context=_MGR_CTX
                )
            )
            run_async(
                sp_mod._remove_driver_from_roster_db("Alex", auth_context=_MGR_CTX)
            )
            run_async(
                sr_mod._execute_mark_slot_called_out(
                    day_idx=callout_day,
                    vehicle_id=callout_veh,
                    shift=callout_shf,
                    driver_name="Alex",
                    block_week_of=cd.week1_start.isoformat(),
                    vacate_to_open=False,
                    notes="Sick call-out after removal",
                    auth_context=_MGR_CTX,
                )
            )

            loaded = run_async(hs_mod.load_persistent_app_state(auth_context=_MGR_CTX))
            assert loaded is not None
            _, loaded_drivers, _, _, _, loaded_res = loaded

            assert "Alex" not in {d.name for d in loaded_drivers}
            assert (
                loaded_res.grid_lookup[(worked_day, worked_veh, worked_shf)] == "Alex"
            )
            assert loaded_res.driver_lookup[("Alex", worked_day)] == (
                worked_shf,
                worked_veh,
            )
            assert (
                loaded_res.grid_lookup[(callout_day, callout_veh, callout_shf)]
                == "CALLED OUT: Alex"
            )
            assert loaded_res.driver_lookup[("Alex", callout_day)][0].startswith(
                "CALLED OUT ("
            )
            assert loaded_res.driver_lookup[("Alex", callout_day)][1] == callout_veh
            for d_i in range(cd.cycle_length_days):
                assert ("Alex", d_i) in loaded_res.driver_lookup
    finally:
        run_async(bg_engine.dispose())


@pytest.mark.asyncio
async def test_stale_session_activation_never_resurrects_removed_driver_or_drops_new_hire(
    fake_session_state: AttrDict,
) -> None:
    """
    Task 22 (H5): If Manager A removes `"Alex"` and adds `"Devon K"` while Manager B's open
    session still holds the stale pre-removal `st.session_state["drivers"]`, promoting a
    stale stacked block from Manager B reconciles against authoritative PostgreSQL
    `driver_profiles` — never resurrecting `"Alex"` or dropping `"Devon K"`, while preserving
    `"Alex"`'s scheduled shifts on the promoted block.
    """
    bg_engine = run_async(_create_fk_sqlite_engine())
    bg_session_factory = async_sessionmaker(
        bind=bg_engine, class_=AsyncSession, expire_on_commit=False
    )

    @asynccontextmanager
    async def _bg_get_db_session():
        async with bg_session_factory() as s:
            yield s

    async def _noop_init_db() -> None:
        return None

    fleet = get_default_fleet()
    orig_drivers = get_default_drivers()
    sys_params = SystemConstraintParams()
    cur_cd = CycleDateConfig(week1_start=date(2026, 10, 25))
    stacked_cd = CycleDateConfig(week1_start=date(2026, 11, 8))
    config = SolverConfig(time_limit_seconds=5.0, num_search_workers=1)
    cur_res = build_control_panel_baseline_result(
        fleet, orig_drivers, sys_params, cur_cd, config
    )
    stacked_res = build_control_panel_baseline_result(
        deepcopy(fleet),
        deepcopy(orig_drivers),
        deepcopy(sys_params),
        stacked_cd,
        deepcopy(config),
    )
    alex_stacked_slots = {
        slot for slot, occ in stacked_res.grid_lookup.items() if occ == "Alex"
    }
    assert len(alex_stacked_slots) >= 6

    try:
        with (
            patch.object(st, "session_state", fake_session_state),
            patch.object(sp_mod, "get_db_session", _bg_get_db_session),
            patch.object(sp_mod, "init_db", _noop_init_db),
            patch.object(hs_mod, "get_db_session", _bg_get_db_session),
            patch.object(hs_mod, "init_db", _noop_init_db),
            patch.object(sm_mod, "get_db_session", _bg_get_db_session),
            patch.object(sm_mod, "init_db", _noop_init_db),
            patch.object(sr_mod, "get_db_session", _bg_get_db_session),
            patch.object(sr_mod, "init_db", _noop_init_db),
        ):
            run_async(
                save_persistent_app_state(
                    fleet=fleet,
                    drivers=orig_drivers,
                    system_params=sys_params,
                    cycle_dates=cur_cd,
                    config=config,
                    schedule_result=cur_res,
                    auth_context=_MGR_CTX,
                )
            )
            run_async(
                sp_mod._save_stacked_blocks_to_db(
                    [
                        _serialize_schedule_result(
                            stacked_res, block_label="Stale Stacked"
                        )
                    ],
                    auth_context=_MGR_CTX,
                )
            )
            sm_mod._refresh_session_cache_from_db(auth_context=_MGR_CTX)

            # Capture Manager B's stale session snapshot BEFORE Manager A mutates the roster
            stale_drivers_snapshot = deepcopy(fake_session_state.drivers)
            stale_primary_snapshot = deepcopy(fake_session_state.schedule_result)

            # Manager A removes Alex and adds Devon K in DB
            run_async(
                sp_mod._remove_driver_from_roster_db("Alex", auth_context=_MGR_CTX)
            )
            new_devon = _set_driver_qualified_attr(
                DriverProfile(
                    name="Devon K",
                    shift_type="Morning",
                    status="Active",
                    avail_days_per_wk=7,
                    min_wkly=3,
                    max_wkly=5,
                    target_2wk=8,
                    target_w1=4,
                    target_w2=4,
                    preferred_vehicles=["102"],
                    available_weekdays=[0, 1, 2, 3, 4, 5, 6],
                    unavailable_days=[],
                    is_fill_in=True,
                ),
                True,
            )
            run_async(
                sp_mod._add_new_driver_to_roster_db(
                    new_devon, "devon.k@example.com", auth_context=_MGR_CTX
                )
            )

            # Manager B promotes the stale stacked block WITHOUT having refreshed session_state
            fake_session_state.drivers = stale_drivers_snapshot
            fake_session_state.schedule_result = stale_primary_snapshot
            sm_mod._activate_schedule_result_as_primary(
                stacked_res,
                archive_outgoing=True,
                remove_from_stacked_if_present=True,
                preserve_active_roster_profiles=False,
                auth_context=_MGR_CTX,
            )

            # Verify DB and refreshed session state never resurrected Alex or dropped Devon K
            roster_names = {d.name for d in fake_session_state.drivers}
            assert "Alex" not in roster_names
            assert "Devon K" in roster_names
            devon_after = next(
                d for d in fake_session_state.drivers if d.name == "Devon K"
            )
            assert devon_after.two_person_qualified is True
            assert devon_after.is_fill_in is True
            assert {
                slot
                for slot, occ in fake_session_state.schedule_result.grid_lookup.items()
                if occ == "Alex"
            } == alex_stacked_slots
    finally:
        run_async(bg_engine.dispose())
