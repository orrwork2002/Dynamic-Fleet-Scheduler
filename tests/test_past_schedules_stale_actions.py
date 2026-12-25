"""Regression tests proving Past Schedules action keys prevent bidirectional stale-action rerun races.

Inspects and executes real `src/ui/past_schedules_tab.py`, `src/schedule_manager.py`,
`src/state_persistence.py`, and real async SQLite (`PRAGMA foreign_keys=ON`) via `AppTest`.
Proves BOTH directions for `btn_activate_past_<id>`, `btn_stack_past_<id>`, and
`btn_draft_past_<id>`:
1. Switching `hist_archive_record_select` from Record A (`Nov 8–21`) to Record B (`Nov 22–Dec 5`)
   with a queued stale click on A's scoped button executes against NEITHER A NOR B.
2. Selecting Record B and clicking B's scoped button targets strictly Record B and NEVER
   Record A (even with lingering session state referencing Record A).
"""

from __future__ import annotations

import asyncio
import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from streamlit.testing.v1 import AppTest

from src.database import (
    ARCHIVE_SNAPSHOTS_META_ID,
    DRAFT_SANDBOX_META_ID,
    EMAIL_SETTINGS_META_ID,
    PAYLOAD_JSON_KEY,
    PRIMARY_ACTIVE_META_ID,
    STACKED_BLOCKS_META_ID,
    ActiveScheduleMetadataORM,
    AssignmentRecordORM,
    Base,
    CycleDateConfigORM,
    DriverProfileORM,
    HistoricalCycleRecordORM,
    SolverConfigORM,
    SystemConstraintParamsORM,
    VehicleSpecORM,
)
from src.models import (
    CycleDateConfig,
    DriverProfile,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
)
from src.serialization import _serialize_schedule_result

_REC_A_ID = "hist_rec_a_nov08"
_REC_B_ID = "hist_rec_b_nov22"
_PRIMARY_START = date(2026, 12, 6)
_REC_A_START = date(2026, 11, 8)
_REC_B_START = date(2026, 11, 22)
_INITIAL_DRAFT_START = date(2026, 12, 20)


def _enable_sqlite_fks(engine: AsyncEngine) -> None:
    @event.listens_for(engine.sync_engine, "connect")
    def _on_connect(dbapi_connection: Any, _conn_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


def _make_roster_and_fleet() -> tuple[
    list[VehicleSpec],
    list[DriverProfile],
    SystemConstraintParams,
    SolverConfig,
]:
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1)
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
            preferred_vehicles=["101"],
            available_weekdays=[0, 1, 2, 3, 4, 5, 6],
            unavailable_days=[],
            two_person_qualified=False,
        ),
        DriverProfile(
            name="Blake",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            preferred_vehicles=["101"],
            available_weekdays=[0, 1, 2, 3, 4, 5, 6],
            unavailable_days=[],
            two_person_qualified=True,
        ),
    ]
    sys_params = SystemConstraintParams(
        total_driver_headcount=2,
        morning_drivers_headcount=1,
        afternoon_drivers_headcount=1,
    )
    config = SolverConfig()
    return fleet, drivers, sys_params, config


def _build_snapshot_payload(
    week1_start: date,
    *,
    driver_name: str,
    shift_name: str,
    day_idx: int,
    block_label: str,
    notes: str,
) -> tuple[ScheduleResult, dict[str, Any]]:
    fleet, drivers, sys_params, config = _make_roster_and_fleet()
    cd = CycleDateConfig(week1_start=week1_start, cycle_length_days=14)
    res = ScheduleResult(
        status="OPTIMAL",
        objective_value=10.0,
        solve_time_seconds=0.1,
        assignments=[],
        grid_lookup={(day_idx, "101", shift_name): driver_name},
        driver_lookup={(driver_name, day_idx): (shift_name, "101")},
        fleet=fleet,
        driver_profiles=drivers,
        system_params=sys_params,
        cycle_dates=cd,
        config=config,
    )
    payload = _serialize_schedule_result(res, block_label=block_label, notes=notes)
    return res, payload


def _setup_past_schedules_db(tmp_path: Path, db_name: str) -> str:
    db_file = tmp_path / db_name
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"

    async def _prep() -> None:
        eng = create_async_engine(db_url)
        _enable_sqlite_fks(eng)
        async with eng.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        sf = async_sessionmaker(
            bind=eng, class_=AsyncSession, expire_on_commit=False, autoflush=False
        )
        fleet, drivers, sys_params, config = _make_roster_and_fleet()
        primary_cd = CycleDateConfig(week1_start=_PRIMARY_START, cycle_length_days=14)

        _, rec_a_payload = _build_snapshot_payload(
            _REC_A_START,
            driver_name="Alex",
            shift_name="Morning",
            day_idx=0,
            block_label="Archive A: Nov 8–21",
            notes="Record A Nov 8 notes",
        )
        _, rec_b_payload = _build_snapshot_payload(
            _REC_B_START,
            driver_name="Blake",
            shift_name="Afternoon",
            day_idx=1,
            block_label="Archive B: Nov 22–Dec 5",
            notes="Record B Nov 22 notes",
        )
        _, init_draft_payload = _build_snapshot_payload(
            _INITIAL_DRAFT_START,
            driver_name="Alex",
            shift_name="Morning",
            day_idx=2,
            block_label="Initial Draft Dec 20",
            notes="Initial draft",
        )

        async with sf() as session:
            session.add(SystemConstraintParamsORM.from_domain(sys_params, row_id=1))
            session.add(CycleDateConfigORM.from_domain(primary_cd, row_id=1))
            session.add(SolverConfigORM.from_domain(config, row_id=1))
            session.add(VehicleSpecORM.from_domain(fleet[0], display_order=0))
            for d in drivers:
                session.add(DriverProfileORM.from_domain(d))
            await session.flush()

            session.add(
                AssignmentRecordORM(
                    day_idx=0,
                    week_num=1,
                    day_label="Sun 6th",
                    calendar_date=_PRIMARY_START.isoformat(),
                    vehicle="101",
                    shift="Morning",
                    driver="Alex",
                )
            )
            session.add(
                ActiveScheduleMetadataORM(
                    id=PRIMARY_ACTIVE_META_ID,
                    status="OPTIMAL",
                    objective_value=10.0,
                    solve_time_seconds=0.1,
                    grid_lookup_serialized={"0|101|Morning": "Alex"},
                    driver_lookup_serialized={"Alex|0": ["Morning", "101"]},
                )
            )
            session.add(
                ActiveScheduleMetadataORM(
                    id=DRAFT_SANDBOX_META_ID,
                    status="DRAFT",
                    objective_value=0.0,
                    solve_time_seconds=0.0,
                    grid_lookup_serialized={
                        PAYLOAD_JSON_KEY: json.dumps(init_draft_payload)
                    },
                    driver_lookup_serialized={},
                )
            )
            session.add(
                ActiveScheduleMetadataORM(
                    id=STACKED_BLOCKS_META_ID,
                    status="STACKED",
                    objective_value=0.0,
                    solve_time_seconds=0.0,
                    grid_lookup_serialized={
                        PAYLOAD_JSON_KEY: json.dumps({"blocks": []})
                    },
                    driver_lookup_serialized={},
                )
            )
            session.add(
                ActiveScheduleMetadataORM(
                    id=ARCHIVE_SNAPSHOTS_META_ID,
                    status="ARCHIVES",
                    objective_value=0.0,
                    solve_time_seconds=0.0,
                    grid_lookup_serialized={
                        PAYLOAD_JSON_KEY: json.dumps(
                            {
                                "snapshots": {
                                    _REC_A_ID: rec_a_payload,
                                    _REC_B_ID: rec_b_payload,
                                }
                            }
                        )
                    },
                    driver_lookup_serialized={},
                )
            )
            session.add(
                ActiveScheduleMetadataORM(
                    id=EMAIL_SETTINGS_META_ID,
                    status="SETTINGS",
                    objective_value=0.0,
                    solve_time_seconds=0.0,
                    grid_lookup_serialized={
                        PAYLOAD_JSON_KEY: json.dumps(
                            {
                                "vehicle_crew_sizes": {"101": 1},
                                "driver_two_person_qualified": {
                                    "Alex": False,
                                    "Blake": True,
                                },
                                "driver_fill_in": {"Alex": False, "Blake": False},
                            }
                        )
                    },
                    driver_lookup_serialized={},
                )
            )
            session.add_all(
                [
                    HistoricalCycleRecordORM(
                        record_id=_REC_A_ID,
                        cycle_label="Archive A: Nov 8–21",
                        saved_at="2026-12-07 09:00",
                        driver_shift_counts={"Alex": 1, "Blake": 0},
                        driver_targets={"Alex": 8, "Blake": 8},
                        grid_lookup_serialized=dict(
                            rec_a_payload["grid_lookup_serialized"]
                        ),
                        notes="Record A Nov 8 notes",
                    ),
                    HistoricalCycleRecordORM(
                        record_id=_REC_B_ID,
                        cycle_label="Archive B: Nov 22–Dec 5",
                        saved_at="2026-12-06 09:00",
                        driver_shift_counts={"Alex": 0, "Blake": 1},
                        driver_targets={"Alex": 8, "Blake": 8},
                        grid_lookup_serialized=dict(
                            rec_b_payload["grid_lookup_serialized"]
                        ),
                        notes="Record B Nov 22 notes",
                    ),
                ]
            )
            await session.commit()
        await eng.dispose()

    asyncio.run(_prep())
    return db_url


def _inspect_db_state(db_url: str) -> dict[str, Any]:
    """Reads Primary, Stacked, and Draft state from an independent SQLite session."""

    async def _read() -> dict[str, Any]:
        eng = create_async_engine(db_url)
        _enable_sqlite_fks(eng)
        sf = async_sessionmaker(
            bind=eng, class_=AsyncSession, expire_on_commit=False, autoflush=False
        )
        async with sf() as session:
            cd_row = await session.get(CycleDateConfigORM, 1)
            assign_rows = (
                (await session.execute(select(AssignmentRecordORM))).scalars().all()
            )
            draft_row = await session.get(
                ActiveScheduleMetadataORM, DRAFT_SANDBOX_META_ID
            )
            stacked_row = await session.get(
                ActiveScheduleMetadataORM, STACKED_BLOCKS_META_ID
            )
            draft_payload = (
                json.loads(draft_row.grid_lookup_serialized[PAYLOAD_JSON_KEY])
                if draft_row and PAYLOAD_JSON_KEY in draft_row.grid_lookup_serialized
                else {}
            )
            stacked_payload = (
                json.loads(stacked_row.grid_lookup_serialized[PAYLOAD_JSON_KEY])
                if stacked_row
                and PAYLOAD_JSON_KEY in stacked_row.grid_lookup_serialized
                else {}
            )
        await eng.dispose()
        return {
            "primary_week1_start": cd_row.week1_start if cd_row else None,
            "assignments": [(a.calendar_date, a.driver, a.shift) for a in assign_rows],
            "draft_week1_start": (draft_payload.get("cycle_dates") or {}).get(
                "week1_start"
            ),
            "draft_block_label": draft_payload.get("block_label"),
            "stacked_blocks": list(stacked_payload.get("blocks") or []),
        }

    return asyncio.run(_read())


def _run_past_schedules_apptest_script(*, db_url_arg: str) -> None:
    """Real AppTest harness rendering `src/ui/past_schedules_tab.py` backed by async SQLite."""
    import asyncio
    from contextlib import asynccontextmanager

    import streamlit as st
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import (
        AsyncSession,
        async_sessionmaker,
        create_async_engine,
    )

    from src import auth_store as as_mod
    from src import database as db_mod
    from src import email_service as em_mod
    from src import history_store as hs_mod
    from src import schedule_manager as sm_mod
    from src import state_persistence as sp_mod
    from src import swap_routes as sr_mod
    from src.auth import (
        SESSION_MANAGER_EMAIL_KEY,
        SESSION_PASSCODE_VERIFIED_KEY,
        SESSION_PASSCODE_VERSION_KEY,
        AuthContext,
    )
    from src.ui import individual_schedule as indiv_ui
    from src.ui import past_schedules_tab as past_ui

    mgr_ctx = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    st.session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    st.session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "fleet.manager@example.com"
    st.session_state["db_read_error"] = False

    eng = create_async_engine(db_url_arg)

    @event.listens_for(eng.sync_engine, "connect")
    def _on_connect(dbapi_connection: object, _conn_record: object) -> None:
        cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    sf = async_sessionmaker(
        bind=eng, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )

    @asynccontextmanager
    async def _sqlite_session() -> object:
        async with sf() as s:
            yield s

    async def _noop_init() -> None:
        return None

    def _run(coro: object) -> object:
        return asyncio.run(coro)  # type: ignore[arg-type]

    patches = [
        (db_mod, "get_db_session", _sqlite_session),
        (db_mod, "init_db", _noop_init),
        (hs_mod, "get_db_session", _sqlite_session),
        (hs_mod, "init_db", _noop_init),
        (hs_mod, "run_async", _run),
        (sp_mod, "get_db_session", _sqlite_session),
        (sp_mod, "init_db", _noop_init),
        (sp_mod, "run_async", _run),
        (sm_mod, "get_db_session", _sqlite_session),
        (sm_mod, "init_db", _noop_init),
        (sm_mod, "run_async", _run),
        (em_mod, "get_db_session", _sqlite_session),
        (em_mod, "init_db", _noop_init),
        (sr_mod, "get_db_session", _sqlite_session),
        (sr_mod, "init_db", _noop_init),
        (as_mod, "get_db_session", _sqlite_session),
        (as_mod, "init_db", _noop_init),
        (indiv_ui, "run_async", _run),
        (past_ui, "run_async", _run),
    ]
    originals = [(mod, attr, getattr(mod, attr)) for mod, attr, _ in patches]
    for mod, attr, new_val in patches:
        setattr(mod, attr, new_val)

    try:
        if "schedule_result" not in st.session_state:
            sm_mod._refresh_session_cache_from_db(auth_context=mgr_ctx)
        past_ui._render_past_schedules_tab()
    finally:
        for mod, attr, old_val in originals:
            setattr(mod, attr, old_val)
        asyncio.run(eng.dispose())


@pytest.mark.parametrize(
    "action_prefix",
    ["btn_activate_past", "btn_stack_past", "btn_draft_past"],
)
def test_past_schedules_stale_click_on_record_a_while_switching_to_record_b_executes_neither(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    action_prefix: str,
) -> None:
    """
    Direction 1: Switching `hist_archive_record_select` from Record A (Nov 8–21) to
    Record B (Nov 22–Dec 5) with a queued stale click on Record A's scoped button
    executes against NEITHER Record A NOR Record B.
    """
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "fleet.manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "987654")
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")

    db_url = _setup_past_schedules_db(tmp_path, f"past_stale_d1_{action_prefix}.db")
    at = AppTest.from_function(
        _run_past_schedules_apptest_script,
        kwargs={"db_url_arg": db_url},
    )
    at.session_state["hist_archive_record_select"] = 0
    at.run(timeout=20)
    assert list(at.exception) == []
    assert at.button(key=f"{action_prefix}_{_REC_A_ID}") is not None

    # Simultaneous stale click on Record A's button + switch selectbox to Record B (index 1)
    at.button(key=f"{action_prefix}_{_REC_A_ID}").click()
    at.selectbox(key="hist_archive_record_select").set_value(1)
    at.run(timeout=20)
    assert list(at.exception) == []
    assert list(at.success) == []
    assert at.button(key=f"{action_prefix}_{_REC_B_ID}") is not None

    db_state = _inspect_db_state(db_url)
    assert db_state["primary_week1_start"] == _PRIMARY_START
    assert db_state["stacked_blocks"] == []
    assert db_state["draft_week1_start"] == _INITIAL_DRAFT_START.isoformat()


@pytest.mark.parametrize(
    "action_prefix",
    ["btn_activate_past", "btn_stack_past", "btn_draft_past"],
)
def test_past_schedules_clicking_record_b_targets_strictly_record_b_even_with_lingering_a_state(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    action_prefix: str,
) -> None:
    """
    Direction 2: Selecting Record B (Nov 22–Dec 5) and clicking Record B's scoped button
    targets strictly Record B and NEVER Record A (Nov 8–21), even when session_state
    contains lingering keys referencing Record A.
    """
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "fleet.manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "987654")
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")

    db_url = _setup_past_schedules_db(tmp_path, f"past_stale_d2_{action_prefix}.db")
    at = AppTest.from_function(
        _run_past_schedules_apptest_script,
        kwargs={"db_url_arg": db_url},
    )
    # Seed lingering state from Record A while selecting Record B (index 1)
    at.session_state["hist_archive_record_select"] = 1
    at.session_state[f"hist_auto_arch_{_REC_A_ID}"] = False
    at.session_state[f"past_indiv_drv_{_REC_A_ID}"] = "Alex"
    at.session_state[f"past_view_{_REC_A_ID}_master_hl_driver"] = "Alex"
    at.run(timeout=20)
    assert list(at.exception) == []
    assert list(at.error) == []
    initial_db = _inspect_db_state(db_url)
    assert initial_db["primary_week1_start"] == _PRIMARY_START
    assert initial_db["stacked_blocks"] == []
    assert initial_db["draft_week1_start"] == _INITIAL_DRAFT_START.isoformat()

    # Click Record B's scoped action button (`st.rerun()` clears transient `st.success`,
    # so verify zero errors and strict Record B DB state via independent session)
    at.button(key=f"{action_prefix}_{_REC_B_ID}").click().run(timeout=20)
    assert list(at.exception) == []
    assert list(at.error) == []

    after_db = _inspect_db_state(db_url)
    if action_prefix == "btn_activate_past":
        assert after_db["primary_week1_start"] == _REC_B_START
        assert after_db["assignments"] == [("2026-11-23", "Blake", "Afternoon")]
    elif action_prefix == "btn_stack_past":
        assert after_db["primary_week1_start"] == _PRIMARY_START
        assert len(after_db["stacked_blocks"]) == 1
        blk = after_db["stacked_blocks"][0]
        assert blk["cycle_dates"]["week1_start"] == _REC_B_START.isoformat()
        assert blk["block_label"] == "Cycle: Nov 22, 2026 – Dec 05, 2026"
        assert blk["notes"] == "Record B Nov 22 notes"
    else:
        assert after_db["primary_week1_start"] == _PRIMARY_START
        assert after_db["draft_week1_start"] == _REC_B_START.isoformat()
        assert after_db["draft_block_label"] == "Draft from Archive B: Nov 22–Dec 5"


def test_past_schedules_summary_only_archive_renders_notice_and_disables_actions(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Summary-only archives (no fleet/grid snapshot) must display a clear info notice
    and disable `btn_activate_past_<id>`, `btn_stack_past_<id>`, and `btn_draft_past_<id>`,
    while full-snapshot archives keep those buttons enabled.
    """
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "fleet.manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "987654")
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")

    summary_rec_id = "hist_rec_summary_oct11"
    db_url = _setup_past_schedules_db(tmp_path, "past_summary_only.db")

    async def _add_summary_record() -> None:
        eng = create_async_engine(db_url)
        _enable_sqlite_fks(eng)
        sf = async_sessionmaker(
            bind=eng, class_=AsyncSession, expire_on_commit=False, autoflush=False
        )
        async with sf() as session:
            session.add(
                HistoricalCycleRecordORM(
                    record_id=summary_rec_id,
                    cycle_label="Prior 2-Week Cycle: Oct 11, 2026 – Oct 24, 2026",
                    saved_at="2026-12-08 09:00",
                    driver_shift_counts={"Alex": 8, "Blake": 6},
                    driver_targets={"Alex": 8, "Blake": 8},
                    grid_lookup_serialized={},
                    notes="Summary-only historical record without grid snapshot",
                )
            )
            await session.commit()
        await eng.dispose()

    asyncio.run(_add_summary_record())

    at = AppTest.from_function(
        _run_past_schedules_apptest_script,
        kwargs={"db_url_arg": db_url},
    )
    # Summary record has latest saved_at ("2026-12-08 09:00"), so it is index 0
    at.session_state["hist_archive_record_select"] = 0
    at.run(timeout=20)
    assert list(at.exception) == []
    assert list(at.error) == []

    info_texts = [str(item.value).lower() for item in at.info]
    assert any(
        "summary" in txt and ("fleet" in txt or "grid" in txt) for txt in info_texts
    ), f"Expected summary-only info notice, got: {info_texts}"

    assert at.button(key=f"btn_activate_past_{summary_rec_id}").disabled is True
    assert at.button(key=f"btn_stack_past_{summary_rec_id}").disabled is True
    assert at.button(key=f"btn_draft_past_{summary_rec_id}").disabled is True
    # Priority Boost controls remain enabled for summary-only records
    assert at.button(key=f"btn_save_hist_counts_{summary_rec_id}").disabled is False
    assert at.button(key=f"btn_auto_boost_{summary_rec_id}").disabled is False

    # Switching to full-snapshot Record A (index 1) re-enables all 3 action buttons
    at.selectbox(key="hist_archive_record_select").set_value(1)
    at.run(timeout=20)
    assert list(at.exception) == []
    assert list(at.error) == []
    assert at.button(key=f"btn_activate_past_{_REC_A_ID}").disabled is False
    assert at.button(key=f"btn_stack_past_{_REC_A_ID}").disabled is False
    assert at.button(key=f"btn_draft_past_{_REC_A_ID}").disabled is False
