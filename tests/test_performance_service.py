"""Async SQLite integration, query-count, background-thread, and RBAC tests for Task 17."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from collections.abc import AsyncGenerator
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
import streamlit as st
from sqlalchemy import event, func, select, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from src.auth import SESSION_MANAGER_EMAIL_KEY, AuthContext, AuthorizationError
from src.database import (
    ARCHIVE_SNAPSHOTS_META_ID,
    PAYLOAD_JSON_KEY,
    PRIMARY_ACTIVE_META_ID,
    STACKED_BLOCKS_META_ID,
    ActiveScheduleMetadataORM,
    AssignmentRecordORM,
    Base,
    CallOutRecordORM,
    CycleDateConfigORM,
    DriverProfileORM,
    HistoricalCycleRecordORM,
    HistoricalDriverStatORM,
    HistoricalGridCellORM,
    PerformanceArchivedDriverORM,
    RankingPolicyConfigORM,
    SamsaraDriverMappingORM,
    SamsaraDriverSummaryORM,
    SamsaraHubSummaryORM,
    SamsaraImportBatchORM,
    SamsaraShiftRecordORM,
    SwapRequest,
    TardinessRecordORM,
    VehicleSpecORM,
)
from src.models import DriverProfile, _format_called_out_cell
from src.performance_engine import (
    build_hub_overview,
    build_scorecard_metric_inputs,
    classify_driver_shift_type,
    compute_covered_row_fingerprint,
    compute_daily_trend_points,
    reduce_attendance,
    reduce_productivity,
    resolve_driver_speeding,
)
from src.performance_models import (
    CanonicalDriverIdentity,
    DateWindow,
    PerformanceExceptionCategory,
    SamsaraShiftRecordDTO,
    SpeedingProvenance,
    SummaryValidationResult,
)
from src.performance_service import (
    create_coaching_record,
    create_performance_exception,
    list_import_batches,
    list_unified_incidents_and_exceptions,
    load_daily_trend_points,
    load_driver_scorecard,
    load_hub_overview,
    save_performance_review_snapshot,
)
from src.performance_store import (
    get_performance_policy_in_session,
    list_import_batches_in_session,
    list_unified_incidents_in_session,
    load_performance_data_bundle_in_session,
    load_scorecard_ranking_inputs_in_session,
)
from tests.conftest import AttrDict

_MGR = AuthContext.manager("fleet.manager@example.com")
_UNAUTH = AuthContext.unauthenticated()
_DRV_NO_PIN = AuthContext.driver(passcode_version=1)
_DRV_PIN = AuthContext.driver(
    passcode_version=1,
    driver_name="Alex",
    driver_pin_verified=True,
    driver_pin_version=1,
)
_WINDOW = DateWindow(date(2026, 12, 9), date(2026, 12, 22))


def _make_driver(name: str, shift_type: str = "Morning") -> DriverProfile:
    return DriverProfile(
        name=name,
        shift_type=shift_type,
        status="Active",
        avail_days_per_wk=5,
        min_wkly=3,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
        hard_min_wkly=2,
    )


def _enable_sqlite_fks(engine: AsyncEngine) -> None:
    @event.listens_for(engine.sync_engine, "connect")
    def _on_connect(dbapi_connection: Any, _conn_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


@pytest_asyncio.fixture
async def sqlite_env(
    tmp_path: Path,
) -> AsyncGenerator[tuple[AsyncEngine, async_sessionmaker[AsyncSession], str], None]:
    db_file = tmp_path / "perf_service_test.db"
    url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    engine = create_async_engine(url)
    _enable_sqlite_fks(engine)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(
        bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )
    try:
        yield engine, factory, url
    finally:
        await engine.dispose()


class _ForbiddenSessionState:
    """Raises AssertionError if ANY attribute/key access happens on st.session_state."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"Forbidden st.session_state.{name} read on worker thread")

    def __getitem__(self, key: str) -> Any:
        raise AssertionError(
            f"Forbidden st.session_state[{key!r}] read on worker thread"
        )

    def __contains__(self, key: object) -> bool:
        raise AssertionError(f"Forbidden {key!r} in st.session_state on worker thread")

    def get(self, key: str, default: Any = None) -> Any:
        raise AssertionError(
            f"Forbidden st.session_state.get({key!r}) on worker thread"
        )


async def _seed_rich_dataset(
    factory: async_sessionmaker[AsyncSession],
) -> tuple[int, int]:
    """Seeds active/stacked/archived schedule blocks, shifts, summaries, attendance, swaps, and archived driver."""
    async with factory() as db:
        db.add(VehicleSpecORM(vehicle_id="V1", status="Active", shifts_per_day=2))
        # Active roster: Alex (Morning) and Blair (Afternoon)
        db.add_all(
            [
                DriverProfileORM(
                    name="Alex",
                    shift_type="Morning",
                    min_wkly=3,
                    max_wkly=5,
                    hard_min_wkly=2,
                ),
                DriverProfileORM(
                    name="Blair",
                    shift_type="Afternoon",
                    min_wkly=3,
                    max_wkly=5,
                    hard_min_wkly=2,
                ),
            ]
        )

        # Archived performance-only driver (NOT in active driver_profiles)
        arch = PerformanceArchivedDriverORM(
            display_label="Dana Former",
            normalized_label="dana former",
            samsara_driver_id="SAM-D18",
            created_by="fleet.manager@example.com",
        )
        db.add(arch)
        await db.flush()
        arch_id = int(arch.id)

        db.add_all(
            [
                SamsaraDriverMappingORM(
                    source_key="name:alex",
                    source_label="Alex",
                    scheduler_driver_name="Alex",
                    actor="fleet.manager@example.com",
                ),
                SamsaraDriverMappingORM(
                    source_key="id:SAM-D18",
                    source_label="Dana Former",
                    samsara_driver_id="SAM-D18",
                    archived_driver_id=arch_id,
                    actor="fleet.manager@example.com",
                ),
            ]
        )

        # Committed batch + rolled-back batch (rolled-back summary MUST be ignored!)
        committed_batch = SamsaraImportBatchORM(
            status="committed",
            window_start_date=date(2026, 12, 9),
            window_end_date=date(2026, 12, 22),
            source_basenames_json=["shifts.csv", "drivers.csv", "hub.csv"],
            file_sha256_hashes_json={"shifts.csv": "sha-1"},
            content_set_digest="digest-committed-1",
            preview_digest="preview-committed-1",
            inserted_shift_count=4,
            actor="fleet.manager@example.com",
            committed_at=datetime(2026, 12, 23, 18, 0, tzinfo=UTC),
        )
        rolled_back_batch = SamsaraImportBatchORM(
            status="rolled_back",
            window_start_date=date(2026, 12, 9),
            window_end_date=date(2026, 12, 22),
            source_basenames_json=["shifts_bad.csv"],
            file_sha256_hashes_json={"shifts_bad.csv": "sha-bad"},
            content_set_digest="digest-rolled-back-1",
            preview_digest="preview-rolled-back-1",
            actor="fleet.manager@example.com",
            rolled_back_at=datetime(2026, 12, 23, 19, 0, tzinfo=UTC),
            rolled_back_by="fleet.manager@example.com",
        )
        db.add_all([committed_batch, rolled_back_batch])
        await db.flush()
        batch_id = int(committed_batch.id)

        # Shifts:
        # - Alex: 2 current shifts (435m and 315m) + 1 previous-period shift (390m)
        # - Blair: 1 current shift missing speed_tracked_seconds (to test CSV 1 bridge)
        # - Dana Former (archived): 1 afternoon shift (PT 14:40 -> Afternoon)
        alex_s1 = SamsaraShiftRecordORM(
            canonical_driver_key="scheduler:alex",
            shift_date=date(2026, 12, 10),
            on_duty_start_at=datetime(2026, 12, 10, 14, 0, tzinfo=UTC),  # 06:00 PST
            first_drive_departure_at=datetime(2026, 12, 10, 14, 15, tzinfo=UTC),
            driving_seconds=435 * 60,
            break_seconds=3600,
            speeding_seconds=60,
            on_duty_seconds=499 * 60,
            speed_tracked_seconds=25000,
            natural_shift_key="alex|2026-12-10|1",
            source_import_batch_id=batch_id,
            last_updated_batch_id=batch_id,
        )
        alex_s2 = SamsaraShiftRecordORM(
            canonical_driver_key="scheduler:alex",
            shift_date=date(2026, 12, 11),
            on_duty_start_at=datetime(2026, 12, 11, 14, 0, tzinfo=UTC),
            first_drive_departure_at=datetime(2026, 12, 11, 14, 5, tzinfo=UTC),
            driving_seconds=315 * 60,
            break_seconds=3600,
            speeding_seconds=40,
            on_duty_seconds=379 * 60,
            speed_tracked_seconds=15000,
            natural_shift_key="alex|2026-12-11|1",
            source_import_batch_id=batch_id,
            last_updated_batch_id=batch_id,
        )
        alex_prev = SamsaraShiftRecordORM(
            canonical_driver_key="scheduler:alex",
            shift_date=date(2026, 12, 1),  # in previous window Nov 25..Dec 8
            on_duty_start_at=datetime(2026, 12, 1, 14, 0, tzinfo=UTC),
            driving_seconds=390 * 60,
            break_seconds=3600,
            speeding_seconds=20,
            on_duty_seconds=450 * 60,
            speed_tracked_seconds=20000,
            natural_shift_key="alex|2026-12-01|1",
            source_import_batch_id=batch_id,
            last_updated_batch_id=batch_id,
        )
        blair_s1 = SamsaraShiftRecordORM(
            canonical_driver_key="scheduler:blair",
            shift_date=date(2026, 12, 12),
            on_duty_start_at=datetime(2026, 12, 12, 22, 30, tzinfo=UTC),  # 14:30 PST
            driving_seconds=390 * 60,
            break_seconds=3600,
            speeding_seconds=90,
            on_duty_seconds=450 * 60,
            speed_tracked_seconds=None,  # triggers validated CSV 1 bridge!
            natural_shift_key="blair|2026-12-12|1",
            source_import_batch_id=batch_id,
            last_updated_batch_id=batch_id,
        )
        dana_s1 = SamsaraShiftRecordORM(
            canonical_driver_key=f"archived:{arch_id}",
            shift_date=date(2026, 12, 14),
            on_duty_start_at=datetime(
                2026, 12, 14, 22, 40, tzinfo=UTC
            ),  # 14:40 PST -> Afternoon
            driving_seconds=400 * 60,
            break_seconds=3600,
            speeding_seconds=0,
            on_duty_seconds=460 * 60,
            speed_tracked_seconds=24000,
            natural_shift_key="dana|2026-12-14|1",
            source_import_batch_id=batch_id,
            last_updated_batch_id=batch_id,
        )
        db.add_all([alex_s1, alex_s2, alex_prev, blair_s1, dana_s1])
        await db.flush()
        alex_s2_id = int(alex_s2.id)

        # Validated CSV 1 bridge for Blair from committed batch, plus bogus summary from rolled_back batch
        blair_dto_for_fp = SamsaraShiftRecordDTO(
            shift_record_id=int(blair_s1.id),
            driver_identity=CanonicalDriverIdentity.for_scheduler("Blair"),
            shift_date=date(2026, 12, 12),
            driving_seconds=390 * 60,
            break_seconds=3600,
            speeding_seconds=90,
            on_duty_seconds=450 * 60,
            speed_tracked_seconds=None,
            natural_shift_key="blair|2026-12-12|1",
            version=1,
        )
        blair_fp = compute_covered_row_fingerprint([blair_dto_for_fp], _WINDOW)
        db.add_all(
            [
                SamsaraDriverSummaryORM(
                    batch_id=batch_id,
                    source_identity_key="name:blair",
                    source_driver_name="Blair",
                    resolved_driver_key="scheduler:blair",
                    driver_status="Active",
                    window_start_date=_WINDOW.start_date,
                    window_end_date=_WINDOW.end_date,
                    total_shifts_worked=1,
                    total_drive_seconds=390 * 60,
                    total_speeding_seconds=90,
                    pooled_speeding_pct=Decimal("0.42"),
                    speeding_pct_precision=2,
                    validation_result="validated",
                    covered_row_fingerprint=blair_fp,
                ),
                SamsaraDriverSummaryORM(
                    batch_id=int(rolled_back_batch.id),
                    source_identity_key="name:blair",
                    source_driver_name="Blair",
                    resolved_driver_key="scheduler:blair",
                    driver_status="Active",
                    window_start_date=_WINDOW.start_date,
                    window_end_date=_WINDOW.end_date,
                    total_shifts_worked=1,
                    total_drive_seconds=390 * 60,
                    total_speeding_seconds=90,
                    pooled_speeding_pct=Decimal(
                        "9.99"
                    ),  # rolled-back batch MUST be ignored!
                    speeding_pct_precision=2,
                    validation_result="validated",
                    covered_row_fingerprint=blair_fp,
                ),
                SamsaraHubSummaryORM(
                    batch_id=batch_id,
                    metric_name="Total Shifts",
                    value_text="4",
                    numeric_value=Decimal(4),
                    unit="shifts",
                    validation_delta_json={
                        "validation_result": "validated",
                        "validation_delta": "0",
                    },
                ),
            ]
        )

        # Schedule blocks spanning ALL 4 storage paths for Alex in Dec 9..22:
        # 1. Primary AssignmentRecordORM: Dec 10 Morning (slot #1)
        # 2. Primary ActiveScheduleMetadataORM(1) grid-only: Dec 11 Morning (slot #2) + Dec 12 Morning Called Out (slot #3)
        # 3. Stacked block (id=3): Dec 15 Morning (slot #4)
        # 4. Archived snapshot (id=4) with nested archive_map["snapshots"]: Dec 17 Morning (slot #5)
        # 5. HistoricalCycleRecordORM (not in id=4): Dec 19 Morning (slot #6)
        db.add(
            CycleDateConfigORM(
                id=1, week1_start=date(2026, 12, 9), cycle_length_days=14
            )
        )
        db.add(
            AssignmentRecordORM(
                day_idx=1,
                week_num=1,
                day_label="Thu 10th",
                calendar_date="2026-12-10",
                vehicle="V1",
                shift="Morning",
                driver="Alex",
            )
        )
        db.add(
            ActiveScheduleMetadataORM(
                id=PRIMARY_ACTIVE_META_ID,
                status="OPTIMAL",
                grid_lookup_serialized={
                    "1|V1|Morning": "Alex",  # duplicate of AssignmentRecordORM -> counted ONCE
                    "2|V1|Morning": "Alex",  # Dec 11
                    "3|V1|Morning": _format_called_out_cell(
                        "Alex"
                    ),  # Dec 12 grid call-out
                },
                driver_lookup_serialized={},
            )
        )
        db.add(
            ActiveScheduleMetadataORM(
                id=STACKED_BLOCKS_META_ID,
                status="STACKED_BLOCKS (1)",
                grid_lookup_serialized={
                    PAYLOAD_JSON_KEY: json.dumps(
                        {
                            "blocks": [
                                {
                                    "block_id": "2026-12-14",
                                    "cycle_dates": {
                                        "week1_start": "2026-12-14",
                                        "cycle_length_days": 7,
                                    },
                                    "grid_lookup_serialized": {
                                        "1|V2|Morning": "Alex",  # Dec 15
                                    },
                                }
                            ]
                        }
                    )
                },
                driver_lookup_serialized={},
            )
        )
        db.add(
            ActiveScheduleMetadataORM(
                id=ARCHIVE_SNAPSHOTS_META_ID,
                status="ARCHIVE_SNAPSHOTS",
                grid_lookup_serialized={
                    PAYLOAD_JSON_KEY: json.dumps(
                        {
                            "snapshots": {
                                "arch-rec-1": {
                                    "cycle_dates": {
                                        "week1_start": "2026-12-16",
                                        "cycle_length_days": 7,
                                    },
                                    "grid_lookup_serialized": {
                                        "1|V3|Morning": "Alex",  # Dec 17
                                    },
                                }
                            }
                        }
                    )
                },
                driver_lookup_serialized={},
            )
        )
        # HistoricalCycleRecordORM: one already in id=4 (skipped) and one fallback (Dec 19)
        db.add_all(
            [
                HistoricalCycleRecordORM(
                    record_id="arch-rec-1",
                    cycle_label="Cycle 2026-12-16",
                    saved_at="2026-12-20T00:00:00",
                    grid_cell_rows=[
                        HistoricalGridCellORM(
                            record_id="arch-rec-1",
                            day_idx=2,
                            vehicle_id="V3",
                            shift="Morning",
                            assigned_value="Alex",  # skipped because arch-rec-1 is in id=4
                        )
                    ],
                ),
                HistoricalCycleRecordORM(
                    record_id="hist-only-2",
                    cycle_label="2026-12-18 to 2026-12-24",
                    saved_at="2026-12-24T00:00:00",
                    grid_cell_rows=[
                        HistoricalGridCellORM(
                            record_id="hist-only-2",
                            day_idx=1,
                            vehicle_id="V4",
                            shift="Morning",
                            assigned_value="Alex",  # Dec 19
                        )
                    ],
                ),
            ]
        )

        # Duplicate date-level attendance rows for Alex:
        # - Dec 12 Morning call-out: older unexcused on V1, NEWER excused_sick on V2 -> latest wins!
        # - Dec 15 Morning tardiness: older unexcused (10m) on V1, NEWER excused_tardy (0m) on V2 -> latest wins!
        # - Dec 17 Morning tardiness: unexcused (14m)
        db.add_all(
            [
                CallOutRecordORM(
                    week_of="2026-12-09",
                    day_idx=3,
                    day_label="Sat 12th",
                    calendar_date="2026-12-12",
                    vehicle="V1",
                    shift="Morning",
                    driver="Alex",
                    vacated_to_open=False,
                    is_excused=False,
                    incident_category="unexcused_callout",
                    created_at=datetime(2026, 12, 12, 13, 0, tzinfo=UTC),
                ),
                CallOutRecordORM(
                    week_of="2026-12-09",
                    day_idx=3,
                    day_label="Sat 12th",
                    calendar_date="2026-12-12",
                    vehicle="V2",
                    shift="Morning",
                    driver="Alex",
                    vacated_to_open=True,
                    is_excused=True,
                    incident_category="excused_sick",
                    notice_minutes=120,
                    created_at=datetime(2026, 12, 12, 15, 0, tzinfo=UTC),
                ),
                TardinessRecordORM(
                    week_of="2026-12-09",
                    day_idx=6,
                    day_label="Tue 15th",
                    calendar_date="2026-12-15",
                    vehicle="V1",
                    shift="Morning",
                    driver="Alex",
                    is_excused=False,
                    incident_category="unexcused_tardy",
                    minutes_late=10,
                    created_at=datetime(2026, 12, 15, 14, 15, tzinfo=UTC),
                ),
                TardinessRecordORM(
                    week_of="2026-12-09",
                    day_idx=6,
                    day_label="Tue 15th",
                    calendar_date="2026-12-15",
                    vehicle="V2",
                    shift="Morning",
                    driver="Alex",
                    is_excused=True,
                    incident_category="excused_tardy",
                    minutes_late=0,
                    created_at=datetime(2026, 12, 15, 16, 0, tzinfo=UTC),
                ),
                TardinessRecordORM(
                    week_of="2026-12-09",
                    day_idx=8,
                    day_label="Thu 17th",
                    calendar_date="2026-12-17",
                    vehicle="V3",
                    shift="Morning",
                    driver="Alex",
                    is_excused=False,
                    incident_category="unexcused_tardy",
                    minutes_late=14,
                    created_at=datetime(2026, 12, 17, 14, 20, tzinfo=UTC),
                ),
            ]
        )

        # Swap requests: 1 time_off + 1 giveaway for Alex (must NEVER count as proven absences!)
        db.add_all(
            [
                SwapRequest(
                    id="sw-pto-1",
                    submittedAt="2026-12-09",
                    weekOf="2026-12-09",
                    driver1="Alex",
                    driver2="TIME OFF (PTO)",
                    driver1DayIdx=4,  # Dec 13
                    driver1Shift="Morning",
                    openShiftRequestMode="swap",
                    request_kind="time_off",
                    pto_day_indices=[4],
                    status="Pending",
                ),
                SwapRequest(
                    id="sw-give-1",
                    submittedAt="2026-12-09",
                    weekOf="2026-12-09",
                    driver1="Alex",
                    driver2="Blair",
                    driver1DayIdx=9,  # Dec 18
                    driver1Shift="Morning",
                    openShiftRequestMode="giveaway",
                    request_kind="giveaway",
                    status="Approved",
                ),
            ]
        )
        await db.commit()

    return arch_id, alex_s2_id


@pytest.mark.asyncio
async def test_single_read_model_blocks_duplicates_exceptions_requests_and_archives(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession], str],
) -> None:
    """Verifies active/stacked/archived blocks, duplicate tie-breaks, requests vs absences, and archive isolation."""
    _, factory, _ = sqlite_env
    arch_id, alex_s2_id = await _seed_rich_dataset(factory)

    # Excuse Alex's short 315m shift (Dec 11) via linked performance exception
    await create_performance_exception(
        driver_identity=CanonicalDriverIdentity.for_scheduler("Alex"),
        shift_date=date(2026, 12, 11),
        category=PerformanceExceptionCategory.VEHICLE_FAILURE,
        linked_shift_record_id=alex_s2_id,
        notes="Tow required",
        auth_context=_MGR,
        session_factory=factory,
    )

    # 1. Hub Overview projection
    overview = await load_hub_overview(
        window=_WINDOW,
        as_of_date=date(2026, 12, 22),
        auth_context=_MGR,
        session_factory=factory,
    )
    assert overview.total_active_drivers_with_activity == 2  # Alex, Blair
    assert overview.total_archived_drivers_with_activity == 1  # Dana Former
    assert overview.total_shifts == 4
    by_key = {row.driver_identity.canonical_key: row for row in overview.rows}
    assert set(by_key.keys()) == {
        "scheduler:alex",
        "scheduler:blair",
        f"archived:{arch_id}",
    }
    assert by_key["scheduler:alex"].is_active_roster is True
    assert by_key["scheduler:alex"].shift_type == "Morning"
    assert by_key["scheduler:blair"].is_active_roster is True
    assert by_key["scheduler:blair"].shift_type == "Afternoon"
    assert (
        by_key["scheduler:blair"].speeding_provenance
        is SpeedingProvenance.VALIDATED_CSV1_BRIDGE
    )
    assert by_key["scheduler:blair"].pooled_speeding_pct == pytest.approx(0.42)
    assert by_key[f"archived:{arch_id}"].is_active_roster is False
    assert by_key[f"archived:{arch_id}"].shift_type == "Afternoon"

    # Shift-type filter keeps active roster by shift_type and archived by noon cutoff
    afternoon_only = await load_hub_overview(
        window=_WINDOW,
        shift_type_filter="Afternoon",
        as_of_date=date(2026, 12, 22),
        auth_context=_MGR,
        session_factory=factory,
    )
    assert {r.driver_identity.canonical_key for r in afternoon_only.rows} == {
        "scheduler:blair",
        f"archived:{arch_id}",
    }

    # 2. Driver Scorecard projection for Alex
    scorecard = await load_driver_scorecard(
        "scheduler:alex",
        window=_WINDOW,
        as_of_date=date(2026, 12, 22),
        auth_context=_MGR,
        session_factory=factory,
    )
    assert scorecard.is_active_roster is True
    # 6 distinct scheduled slots across active + primary meta + stacked + archived(id=4) + historical!
    assert scorecard.attendance.total_scheduled_shifts == 6
    # Latest tie-break won on Dec 12 callout (excused_sick) and Dec 15 tardy (excused_tardy); Dec 17 unexcused tardy.
    assert scorecard.attendance.excused_absences == 1
    assert scorecard.attendance.unexcused_absences == 0
    assert scorecard.attendance.excused_tardies == 1
    assert scorecard.attendance.unexcused_tardies == 1
    assert (
        scorecard.attendance.known_tardy_minutes_n == 2
    )  # 0m (excused) + 14m (unexcused)
    assert scorecard.attendance.avg_minutes_late == pytest.approx(7.0)
    # Linked vehicle_failure exception excludes Dec 11 from drive time & attendance
    assert scorecard.productivity.total_shifts == 2
    assert scorecard.productivity.adjusted_eligible_drive_n == 1
    assert scorecard.productivity.adjusted_avg_driving_seconds == pytest.approx(
        435 * 60
    )
    # Requests (time_off + giveaway) appear in cancellation history with is_proven_absence=False
    kinds = {c.source_kind for c in scorecard.cancellations}
    assert kinds == {"callout", "time_off_request", "giveaway_request"}
    for req in scorecard.cancellations:
        if req.source_kind in ("time_off_request", "giveaway_request"):
            assert req.is_proven_absence is False

    # 3. Unified incidents & import batches & daily trends
    unified = await list_unified_incidents_and_exceptions(
        window=_WINDOW, auth_context=_MGR, session_factory=factory
    )
    assert {u.source_kind for u in unified} == {
        "callout",
        "tardiness",
        "performance_exception",
    }
    # Canonical per-slot resolution: Alex's Dec 12 call-out (excused winner) and
    # Dec 15 / Dec 17 tardies each appear once with their effective classification.
    alex_unified_co = [
        u
        for u in unified
        if u.source_kind == "callout"
        and u.driver_identity.canonical_key == "scheduler:alex"
    ]
    alex_unified_td = [
        u
        for u in unified
        if u.source_kind == "tardiness"
        and u.driver_identity.canonical_key == "scheduler:alex"
    ]
    assert len(alex_unified_co) == 1
    assert alex_unified_co[0].shift_date == date(2026, 12, 12)
    assert alex_unified_co[0].is_excused is True
    assert len(alex_unified_td) == 2
    assert {(u.shift_date, u.is_excused) for u in alex_unified_td} == {
        (date(2026, 12, 15), True),
        (date(2026, 12, 17), False),
    }
    batches = await list_import_batches(auth_context=_MGR, session_factory=factory)
    assert len(batches) == 2
    committed_only = await list_import_batches(
        status="committed", auth_context=_MGR, session_factory=factory
    )
    assert len(committed_only) == 1
    assert committed_only[0].status == "committed"

    trends = await load_daily_trend_points(
        window=_WINDOW, auth_context=_MGR, session_factory=factory
    )
    assert len(trends) == 4

    # 4. Wave 5 same-session ranking input adapter excludes archived drivers and stays read-only
    active_profiles = [
        _make_driver("Alex", "Morning"),
        _make_driver("Blair", "Afternoon"),
    ]
    async with factory() as db:
        policy, ranking_inputs = await load_scorecard_ranking_inputs_in_session(
            db,
            drivers=active_profiles,
            auth_context=_MGR,
            as_of_date=date(2026, 12, 22),
            lookback_days=14,
        )
        assert policy.driving_target_minutes == 390
        assert set(ranking_inputs.keys()) == {"Alex", "Blair"}
        assert ranking_inputs["Alex"].credited_drive_score.eligible_n == 1
        assert (
            ranking_inputs["Blair"].pooled_speeding_pct.provenance
            == "validated_csv1_bridge"
        )
        # Read-only guarantee: ranking_policy_configs was NOT seeded!
        policy_cnt = (
            await db.execute(select(func.count(RankingPolicyConfigORM.id)))
        ).scalar_one()
        assert policy_cnt == 0


@pytest.mark.asyncio
async def test_empty_window_is_read_only_and_handles_zero_data(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession], str],
) -> None:
    """Empty date windows return clean zero projections without mutating/seeding DB."""
    _, factory, _ = sqlite_env
    empty_win = DateWindow(date(2025, 1, 1), date(2025, 1, 14))

    overview = await load_hub_overview(
        window=empty_win,
        as_of_date=date(2025, 1, 14),
        auth_context=_MGR,
        session_factory=factory,
    )
    assert overview.total_shifts == 0
    assert overview.rows == ()
    assert overview.coverage.is_stale is True
    assert overview.coverage.is_incomplete is True

    scorecard = await load_driver_scorecard(
        "scheduler:alex",
        window=empty_win,
        as_of_date=date(2025, 1, 14),
        auth_context=_MGR,
        session_factory=factory,
    )
    assert scorecard.productivity.total_shifts == 0
    assert scorecard.attendance.total_scheduled_shifts == 0
    assert scorecard.safety.provenance is SpeedingProvenance.UNAVAILABLE

    async with factory() as db:
        policy_cnt = (
            await db.execute(select(func.count(RankingPolicyConfigORM.id)))
        ).scalar_one()
        assert policy_cnt == 0


@pytest.mark.asyncio
async def test_bounded_sql_query_count_has_zero_n_plus_1_fanout(
    tmp_path: Path,
) -> None:
    """Proves SQL query count is constant and bounded as active driver count scales 2 -> 20."""

    async def _measure(num_drivers: int) -> tuple[int, int, int]:
        db_file = tmp_path / f"fanout_{num_drivers}.db"
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_file.as_posix()}")
        _enable_sqlite_fks(engine)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(
            bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
        )
        drivers: list[DriverProfile] = []
        async with factory() as db:
            batch = SamsaraImportBatchORM(
                status="committed",
                window_start_date=_WINDOW.start_date,
                window_end_date=_WINDOW.end_date,
                content_set_digest=f"digest-{num_drivers}",
                preview_digest=f"preview-{num_drivers}",
                actor="fleet.manager@example.com",
                committed_at=datetime(2026, 12, 23, 18, 0, tzinfo=UTC),
            )
            db.add(batch)
            await db.flush()
            for idx in range(num_drivers):
                name = f"Driver{idx:02d}"
                drivers.append(_make_driver(name, "Morning"))
                db.add(
                    DriverProfileORM(
                        name=name,
                        shift_type="Morning",
                        min_wkly=3,
                        max_wkly=5,
                        hard_min_wkly=2,
                    )
                )
                db.add(
                    SamsaraShiftRecordORM(
                        canonical_driver_key=f"scheduler:{name.lower()}",
                        shift_date=date(2026, 12, 10),
                        driving_seconds=390 * 60,
                        break_seconds=3600,
                        speeding_seconds=10,
                        on_duty_seconds=450 * 60,
                        speed_tracked_seconds=23400,
                        natural_shift_key=f"{name.lower()}|2026-12-10|1",
                        source_import_batch_id=int(batch.id),
                        last_updated_batch_id=int(batch.id),
                    )
                )
            await db.commit()

        queries: list[str] = []

        def _before_cursor_execute(
            _conn: Any,
            _cursor: Any,
            statement: str,
            _params: Any,
            _context: Any,
            _executemany: bool,
        ) -> None:
            queries.append(statement)

        event.listen(
            engine.sync_engine, "before_cursor_execute", _before_cursor_execute
        )
        try:
            queries.clear()
            ov = await load_hub_overview(
                window=_WINDOW, auth_context=_MGR, session_factory=factory
            )
            assert len(ov.rows) == num_drivers
            hub_q = len(queries)

            queries.clear()
            sc = await load_driver_scorecard(
                "scheduler:driver00",
                window=_WINDOW,
                auth_context=_MGR,
                session_factory=factory,
            )
            assert sc.productivity.total_shifts == 1
            sc_q = len(queries)

            queries.clear()
            async with factory() as db:
                _, rank_in = await load_scorecard_ranking_inputs_in_session(
                    db,
                    drivers=drivers,
                    auth_context=_MGR,
                    as_of_date=date(2026, 12, 22),
                    lookback_days=14,
                )
            assert len(rank_in) == num_drivers
            rank_q = len(queries)
        finally:
            event.remove(
                engine.sync_engine, "before_cursor_execute", _before_cursor_execute
            )
            await engine.dispose()

        return hub_q, sc_q, rank_q

    hub_2, sc_2, rank_2 = await _measure(2)
    hub_20, sc_20, rank_20 = await _measure(20)

    # Constant query count independent of driver count (zero per-driver N+1!)
    assert hub_2 == hub_20 <= 20
    assert sc_2 == sc_20 <= 22
    assert rank_2 == rank_20 <= 20


@pytest.mark.asyncio
async def test_background_thread_execution_reads_zero_streamlit_session_state(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession], str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Runs all read-model entry points on a true worker thread with forbidden st.session_state."""
    _, factory, db_url = sqlite_env
    await _seed_rich_dataset(factory)

    monkeypatch.setattr(st, "session_state", _ForbiddenSessionState())

    def _run_on_worker_thread() -> tuple[int, int, int, int, int]:
        async def _worker_coro() -> tuple[int, int, int, int, int]:
            worker_engine = create_async_engine(db_url)
            _enable_sqlite_fks(worker_engine)
            worker_factory = async_sessionmaker(
                bind=worker_engine,
                class_=AsyncSession,
                expire_on_commit=False,
                autoflush=False,
            )
            try:
                ov = await load_hub_overview(
                    window=_WINDOW, auth_context=_MGR, session_factory=worker_factory
                )
                sc = await load_driver_scorecard(
                    "scheduler:alex",
                    window=_WINDOW,
                    auth_context=_MGR,
                    session_factory=worker_factory,
                )
                inc = await list_unified_incidents_and_exceptions(
                    window=_WINDOW, auth_context=_MGR, session_factory=worker_factory
                )
                batches = await list_import_batches(
                    auth_context=_MGR, session_factory=worker_factory
                )
                async with worker_factory() as db:
                    _, rank_in = await load_scorecard_ranking_inputs_in_session(
                        db,
                        drivers=[_make_driver("Alex", "Morning")],
                        auth_context=_MGR,
                        as_of_date=date(2026, 12, 22),
                        lookback_days=14,
                    )
                return (
                    ov.total_shifts,
                    sc.productivity.total_shifts,
                    len(inc),
                    len(batches),
                    len(rank_in),
                )
            finally:
                await worker_engine.dispose()

        return asyncio.run(_worker_coro())

    tot_shifts, alex_shifts, inc_cnt, batch_cnt, rank_cnt = await asyncio.to_thread(
        _run_on_worker_thread
    )
    assert tot_shifts == 4
    assert alex_shifts == 2
    assert inc_cnt == 3  # 1 resolved Dec 12 call-out + 2 resolved Dec 15/17 tardies
    assert batch_cnt == 2
    assert rank_cnt == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_ctx",
    [None, _UNAUTH, _DRV_NO_PIN, _DRV_PIN],
    ids=[
        "none_with_ambient_manager",
        "unauthenticated",
        "driver_no_pin",
        "driver_with_pin",
    ],
)
async def test_read_model_rbac_denies_all_non_managers(
    bad_ctx: AuthContext | None,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession], str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every Task 17 store and service read entry point fails closed for non-managers."""
    _, factory, _ = sqlite_env
    monkeypatch.setattr(
        st,
        "session_state",
        AttrDict({SESSION_MANAGER_EMAIL_KEY: "fleet.manager@example.com"}),
    )

    with pytest.raises(AuthorizationError):
        await load_hub_overview(
            window=_WINDOW, auth_context=bad_ctx, session_factory=factory
        )
    with pytest.raises(AuthorizationError):
        await load_driver_scorecard(
            "scheduler:alex",
            window=_WINDOW,
            auth_context=bad_ctx,
            session_factory=factory,
        )
    with pytest.raises(AuthorizationError):
        await list_unified_incidents_and_exceptions(
            window=_WINDOW, auth_context=bad_ctx, session_factory=factory
        )
    with pytest.raises(AuthorizationError):
        await list_import_batches(auth_context=bad_ctx, session_factory=factory)
    with pytest.raises(AuthorizationError):
        await load_daily_trend_points(
            window=_WINDOW, auth_context=bad_ctx, session_factory=factory
        )

    async with factory() as db:
        with pytest.raises(AuthorizationError):
            await get_performance_policy_in_session(db, auth_context=bad_ctx)
        with pytest.raises(AuthorizationError):
            await load_performance_data_bundle_in_session(
                db, window=_WINDOW, auth_context=bad_ctx
            )
        with pytest.raises(AuthorizationError):
            await load_scorecard_ranking_inputs_in_session(
                db,
                drivers=[_make_driver("Alex", "Morning")],
                auth_context=bad_ctx,
            )
        with pytest.raises(AuthorizationError):
            await list_import_batches_in_session(db, auth_context=bad_ctx)
        with pytest.raises(AuthorizationError):
            await list_unified_incidents_in_session(db, auth_context=bad_ctx)


@pytest.mark.asyncio
async def test_unified_incidents_diagnose_malformed_dates_without_leaking_pii(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession], str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """R10: Malformed in-range call-out & tardiness dates log safe diagnostics while keeping valid rows."""
    _, factory, _ = sqlite_env
    canaries = (
        "2026-12-1X",
        "2026-12-1Y",
        "CanaryCalloutDriver",
        "CanaryTardyDriver",
        "CanaryCalloutNoteSecret",
        "CanaryTardyNoteSecret",
        "Alex",
    )

    async with factory() as seed_db:
        seed_db.add(
            DriverProfileORM(
                name="Alex",
                shift_type="Morning",
                min_wkly=3,
                max_wkly=5,
                hard_min_wkly=2,
            )
        )
        good_co = CallOutRecordORM(
            week_of="2026-12-09",
            day_idx=1,
            day_label="Thu 10th",
            calendar_date="2026-12-10",
            vehicle="V1",
            shift="Morning",
            driver="Alex",
            vacated_to_open=False,
            is_excused=False,
            incident_category="unexcused_callout",
            created_at=datetime(2026, 12, 10, 10, 0, tzinfo=UTC),
        )
        bad_co = CallOutRecordORM(
            week_of="2026-12-09",
            day_idx=5,
            day_label="Mon 14th",
            calendar_date="2026-12-1X",
            vehicle="V1",
            shift="Morning",
            driver="CanaryCalloutDriver",
            vacated_to_open=False,
            is_excused=False,
            incident_category="unexcused_callout",
            notes="CanaryCalloutNoteSecret",
            created_at=datetime(2026, 12, 14, 10, 0, tzinfo=UTC),
        )
        good_td = TardinessRecordORM(
            week_of="2026-12-09",
            day_idx=3,
            day_label="Sat 12th",
            calendar_date="2026-12-12",
            vehicle="V1",
            shift="Morning",
            driver="Alex",
            is_excused=False,
            incident_category="unexcused_tardy",
            minutes_late=11,
            created_at=datetime(2026, 12, 12, 14, 11, tzinfo=UTC),
        )
        bad_td = TardinessRecordORM(
            week_of="2026-12-09",
            day_idx=6,
            day_label="Tue 15th",
            calendar_date="2026-12-1Y",
            vehicle="V1",
            shift="Morning",
            driver="CanaryTardyDriver",
            is_excused=False,
            incident_category="unexcused_tardy",
            minutes_late=9,
            notes="CanaryTardyNoteSecret",
            created_at=datetime(2026, 12, 15, 14, 9, tzinfo=UTC),
        )
        seed_db.add_all([good_co, bad_co, good_td, bad_td])
        await seed_db.commit()
        good_co_id = int(good_co.id)
        bad_co_id = int(bad_co.id)
        good_td_id = int(good_td.id)
        bad_td_id = int(bad_td.id)

    exc_dto = await create_performance_exception(
        driver_identity=CanonicalDriverIdentity.for_scheduler("Alex"),
        shift_date=date(2026, 12, 11),
        category=PerformanceExceptionCategory.VEHICLE_FAILURE,
        notes="Valid exception beside malformed rows",
        auth_context=_MGR,
        session_factory=factory,
    )
    assert exc_dto.exception_id is not None
    expected_valid = {
        ("callout", good_co_id, date(2026, 12, 10)),
        ("performance_exception", exc_dto.exception_id, date(2026, 12, 11)),
        ("tardiness", good_td_id, date(2026, 12, 12)),
    }

    # 1. Windowed service read exercises SQL range with in-range bad strings ("2026-12-1X" / "2026-12-1Y")
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        windowed = await list_unified_incidents_and_exceptions(
            window=_WINDOW, auth_context=_MGR, session_factory=factory
        )
    windowed_warns = [rec for rec in caplog.records if rec.levelno == logging.WARNING]
    assert {(u.source_kind, u.record_id, u.shift_date) for u in windowed} == (
        expected_valid
    )
    assert len(windowed_warns) == 2
    assert all(rec.name == "src.schedule_ledger_store" for rec in windowed_warns)
    windowed_msgs = [rec.getMessage() for rec in windowed_warns]
    assert any(
        "event=invalid_callout_date" in m
        and "source_table=call_out_records" in m
        and f"record_id={bad_co_id}" in m
        for m in windowed_msgs
    ), windowed_msgs
    assert any(
        "event=invalid_tardiness_date" in m
        and "source_table=tardiness_records" in m
        and f"record_id={bad_td_id}" in m
        for m in windowed_msgs
    ), windowed_msgs
    for rec in caplog.records:
        msg = rec.getMessage()
        for canary in canaries:
            assert canary not in msg

    # 2. Unwindowed store read also emits the same safe diagnostics & keeps valid rows
    async with factory() as read_db:
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            unwindowed = await list_unified_incidents_in_session(
                read_db, auth_context=_MGR, window=None
            )
        unwindowed_msgs = [
            rec.getMessage() for rec in caplog.records if rec.levelno == logging.WARNING
        ]
        assert {(u.source_kind, u.record_id, u.shift_date) for u in unwindowed} == (
            expected_valid
        )
        assert len(unwindowed_msgs) == 2
        assert any(
            "event=invalid_callout_date" in m
            and "source_table=call_out_records" in m
            and f"record_id={bad_co_id}" in m
            for m in unwindowed_msgs
        ), unwindowed_msgs
        assert any(
            "event=invalid_tardiness_date" in m
            and "source_table=tardiness_records" in m
            and f"record_id={bad_td_id}" in m
            for m in unwindowed_msgs
        ), unwindowed_msgs
        for rec in caplog.records:
            msg = rec.getMessage()
            for canary in canaries:
                assert canary not in msg

        # 3. Single-driver filter skips unrelated drivers' bad rows without emitting their diagnostics
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            alex_only = await list_unified_incidents_in_session(
                read_db,
                auth_context=_MGR,
                window=_WINDOW,
                driver_key="scheduler:alex",
            )
        assert {(u.source_kind, u.record_id, u.shift_date) for u in alex_only} == (
            expected_valid
        )
        assert [r for r in caplog.records if r.levelno == logging.WARNING] == []


@pytest.mark.asyncio
async def test_hub_summary_malformed_validation_state_warns_safely_without_inventing_verified_data(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession], str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """R11: Invalid persisted hub validation_result emits safe diagnostics and stays UNVALIDATED."""
    _, factory, _ = sqlite_env
    canaries = (
        "BOGUS_CanaryDriverPII_Status",
        "CanaryDriverPII",
        "CanaryHubJsonSecret",
        "CanaryMetricName",
        "CanaryBasisNoteSecret",
        "CanaryBoolSecret",
        "CanaryNonMappingSecret",
        "NonStringVal",
        "EmptyStringVal",
        "NonMappingVal",
    )

    async with factory() as seed_db:
        batch = SamsaraImportBatchORM(
            status="committed",
            window_start_date=_WINDOW.start_date,
            window_end_date=_WINDOW.end_date,
            source_basenames_json=["hub.csv"],
            file_sha256_hashes_json={"hub.csv": "sha-r11"},
            content_set_digest="digest-r11",
            preview_digest="preview-r11",
            actor="fleet.manager@example.com",
            committed_at=datetime(2026, 12, 23, 18, 0, tzinfo=UTC),
        )
        seed_db.add(batch)
        await seed_db.flush()
        batch_id = int(batch.id)

        valid_verified = SamsaraHubSummaryORM(
            batch_id=batch_id,
            metric_name="Total Shifts",
            value_text="12",
            numeric_value=Decimal(12),
            unit="shifts",
            validation_delta_json={
                "validation_result": "validated",
                "validation_delta": "0",
            },
        )
        valid_mismatched = SamsaraHubSummaryORM(
            batch_id=batch_id,
            metric_name="Avg Drive",
            value_text="390",
            numeric_value=Decimal(390),
            unit="minutes",
            validation_delta_json={
                "validation_result": "mismatched",
                "validation_delta": "1.5",
            },
        )
        valid_absent_key = SamsaraHubSummaryORM(
            batch_id=batch_id,
            metric_name="Notes Only",
            value_text="N/A",
            validation_delta_json={"delta_seconds": 0},
        )
        bad_string_row = SamsaraHubSummaryORM(
            batch_id=batch_id,
            metric_name="CanaryMetricName",
            value_text="42",
            numeric_value=Decimal(42),
            basis_note="CanaryBasisNoteSecret",
            validation_delta_json={
                "validation_result": "BOGUS_CanaryDriverPII_Status",
                "notes": "CanaryHubJsonSecret",
            },
        )
        bad_non_string_row = SamsaraHubSummaryORM(
            batch_id=batch_id,
            metric_name="NonStringVal",
            value_text="10",
            validation_delta_json={
                "validation_result": False,
                "secret": "CanaryBoolSecret",
            },
        )
        bad_empty_string_row = SamsaraHubSummaryORM(
            batch_id=batch_id,
            metric_name="EmptyStringVal",
            value_text="5",
            validation_delta_json={"validation_result": "   "},
        )
        bad_non_mapping_row = SamsaraHubSummaryORM(
            batch_id=batch_id,
            metric_name="NonMappingVal",
            value_text="7",
            validation_delta_json={},
        )
        seed_db.add_all(
            [
                valid_verified,
                valid_mismatched,
                valid_absent_key,
                bad_string_row,
                bad_non_string_row,
                bad_empty_string_row,
                bad_non_mapping_row,
            ]
        )
        await seed_db.flush()
        bad_ids = (
            int(bad_string_row.id),
            int(bad_non_string_row.id),
            int(bad_empty_string_row.id),
            int(bad_non_mapping_row.id),
        )
        valid_ids = (
            int(valid_verified.id),
            int(valid_mismatched.id),
            int(valid_absent_key.id),
        )
        await seed_db.execute(
            text(
                "UPDATE samsara_hub_summaries "
                "SET validation_delta_json = :raw_json "
                "WHERE id = :row_id"
            ),
            {
                "raw_json": json.dumps(["CanaryNonMappingSecret"]),
                "row_id": int(bad_non_mapping_row.id),
            },
        )
        await seed_db.commit()

    def _assert_safe_diagnostics(records: list[logging.LogRecord]) -> None:
        warns = [rec for rec in records if rec.levelno == logging.WARNING]
        assert len(warns) == len(bad_ids)
        assert all(rec.name == "src.performance_store" for rec in warns)
        msgs = [rec.getMessage() for rec in warns]
        for bad_id in bad_ids:
            assert any(
                "event=invalid_hub_summary_validation_result" in m
                and "source_table=samsara_hub_summaries" in m
                and f"record_id={bad_id}" in m
                for m in msgs
            ), msgs
        for valid_id in valid_ids:
            assert all(f"record_id={valid_id}" not in m for m in msgs), msgs
        for rec in records:
            msg = rec.getMessage()
            for canary in canaries:
                assert canary not in msg

    # 1. Direct bundle read verifies both DTO projection and safe structured diagnostics
    async with factory() as read_db:
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            bundle = await load_performance_data_bundle_in_session(
                read_db,
                window=_WINDOW,
                auth_context=_MGR,
                as_of_date=date(2026, 12, 22),
                include_previous_window=False,
                include_coaching_and_reviews=False,
                seed_defaults=False,
            )
        _assert_safe_diagnostics(caplog.records)

    by_metric = {h.metric_name: h for h in bundle.hub_summaries}
    assert set(by_metric.keys()) == {
        "Total Shifts",
        "Avg Drive",
        "Notes Only",
        "CanaryMetricName",
        "NonStringVal",
        "EmptyStringVal",
        "NonMappingVal",
    }
    # Valid sibling summaries remain completely unchanged
    assert by_metric["Total Shifts"].validation_result is (
        SummaryValidationResult.VALIDATED
    )
    assert by_metric["Total Shifts"].validation_delta == Decimal(0)
    assert by_metric["Avg Drive"].validation_result is (
        SummaryValidationResult.MISMATCHED
    )
    assert by_metric["Avg Drive"].validation_delta == Decimal("1.5")
    assert by_metric["Notes Only"].validation_result is (
        SummaryValidationResult.UNVALIDATED
    )
    # Malformed rows never invent VALIDATED / verified state
    for bad_metric in (
        "CanaryMetricName",
        "NonStringVal",
        "EmptyStringVal",
        "NonMappingVal",
    ):
        assert by_metric[bad_metric].validation_result is (
            SummaryValidationResult.UNVALIDATED
        )

    # 2. Service-layer hub overview read surfaces the same safe diagnostics cleanly
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        overview = await load_hub_overview(
            window=_WINDOW,
            as_of_date=date(2026, 12, 22),
            auth_context=_MGR,
            session_factory=factory,
        )
    assert overview.total_shifts == 0
    _assert_safe_diagnostics(caplog.records)


def _trace_sql_queries(engine: AsyncEngine) -> tuple[list[str], Any]:
    """Attaches a `before_cursor_execute` SQL collector to `engine` and returns `(queries, listener)`."""
    queries: list[str] = []

    def _before_cursor_execute(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _params: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        queries.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", _before_cursor_execute)
    return queries, _before_cursor_execute


def _count_table_queries(queries: list[str], table_name: str) -> int:
    needle = table_name.lower()
    return sum(1 for stmt in queries if needle in stmt.lower())


@pytest.mark.asyncio
async def test_r13_skips_swap_requests_for_overview_trend_and_ranking_and_retains_for_detail_and_reviews(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession], str],
) -> None:
    """R13: Overview, trend, and ranking emit ZERO `swap_requests` SQL; detail & reviews keep full history."""
    engine, factory, _ = sqlite_env
    await _seed_rich_dataset(factory)

    # Also seed historical_driver_stats so any accidental selectinload would be caught
    async with factory() as db:
        db.add(
            HistoricalDriverStatORM(
                record_id="hist-only-2",
                driver_name="Alex",
                shifts_worked=4,
                target_shifts=8,
            )
        )
        await db.commit()

    queries, listener = _trace_sql_queries(engine)
    active_profiles = [
        _make_driver("Alex", "Morning"),
        _make_driver("Blair", "Afternoon"),
    ]
    try:
        # 1. Hub Overview -> ZERO swap_requests & ZERO historical_driver_stats queries
        queries.clear()
        overview = await load_hub_overview(
            window=_WINDOW,
            as_of_date=date(2026, 12, 22),
            auth_context=_MGR,
            session_factory=factory,
        )
        assert overview.total_shifts == 4
        assert _count_table_queries(queries, "swap_requests") == 0, queries
        assert _count_table_queries(queries, "historical_driver_stats") == 0, queries

        # 2. Daily Trend -> ZERO swap_requests & ZERO historical_driver_stats queries
        queries.clear()
        trends = await load_daily_trend_points(
            window=_WINDOW,
            as_of_date=date(2026, 12, 22),
            auth_context=_MGR,
            session_factory=factory,
        )
        assert len(trends) == 4
        assert _count_table_queries(queries, "swap_requests") == 0, queries
        assert _count_table_queries(queries, "historical_driver_stats") == 0, queries

        # 3. Ranking Inputs -> ZERO swap_requests & ZERO historical_driver_stats queries
        queries.clear()
        async with factory() as db:
            _, ranking_inputs = await load_scorecard_ranking_inputs_in_session(
                db,
                drivers=active_profiles,
                auth_context=_MGR,
                as_of_date=date(2026, 12, 22),
                lookback_days=14,
            )
        assert set(ranking_inputs.keys()) == {"Alex", "Blair"}
        assert _count_table_queries(queries, "swap_requests") == 0, queries
        assert _count_table_queries(queries, "historical_driver_stats") == 0, queries

        # 4. Driver Detail -> MUST still query swap_requests and retain full cancellation history
        queries.clear()
        scorecard = await load_driver_scorecard(
            "scheduler:alex",
            window=_WINDOW,
            as_of_date=date(2026, 12, 22),
            auth_context=_MGR,
            session_factory=factory,
        )
        assert _count_table_queries(queries, "swap_requests") == 1, queries
        assert _count_table_queries(queries, "historical_driver_stats") == 0, queries
        assert {c.source_kind for c in scorecard.cancellations} == {
            "callout",
            "time_off_request",
            "giveaway_request",
        }
        assert scorecard.attendance.cancellation_count == 3

        # 5. Standalone Review Snapshot -> MUST retain full cancellation_count including swap requests
        queries.clear()
        frozen = await save_performance_review_snapshot(
            "scheduler:alex",
            window=_WINDOW,
            as_of_date=date(2026, 12, 22),
            auth_context=_MGR,
            session_factory=factory,
        )
        assert _count_table_queries(queries, "swap_requests") == 1, queries
        assert frozen.kpi_payload["attendance"]["cancellation_count"] == 3

        # 6. Coaching with Attached Review -> MUST retain full cancellation_count including swap requests
        queries.clear()
        _, attached = await create_coaching_record(
            driver_identity="scheduler:alex",
            coaching_date=date(2026, 12, 23),
            agreed_objectives="Maintain consistency",
            attach_review_window=_WINDOW,
            as_of_date=date(2026, 12, 22),
            auth_context=_MGR,
            session_factory=factory,
        )
        assert attached is not None
        assert _count_table_queries(queries, "swap_requests") == 1, queries
        assert attached.kpi_payload["attendance"]["cancellation_count"] == 3
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", listener)


@pytest.mark.asyncio
async def test_r13_sql_volume_2_vs_20_drivers_and_real_worker_thread(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R13: Constant query count for 2 vs 20 drivers, 0 swap_requests/historical_driver_stats, incl. worker thread."""

    async def _seed_and_measure(
        num_drivers: int,
    ) -> tuple[int, int, int, int, str, list[DriverProfile]]:
        db_file = tmp_path / f"r13_scale_{num_drivers}.db"
        db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
        engine = create_async_engine(db_url)
        _enable_sqlite_fks(engine)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(
            bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
        )
        drivers: list[DriverProfile] = []
        async with factory() as db:
            batch = SamsaraImportBatchORM(
                status="committed",
                window_start_date=_WINDOW.start_date,
                window_end_date=_WINDOW.end_date,
                content_set_digest=f"r13-digest-{num_drivers}",
                preview_digest=f"r13-preview-{num_drivers}",
                actor="fleet.manager@example.com",
                committed_at=datetime(2026, 12, 23, 18, 0, tzinfo=UTC),
            )
            db.add(batch)
            await db.flush()

            hist_rec = HistoricalCycleRecordORM(
                record_id=f"r13-hist-{num_drivers}",
                cycle_label="2026-12-09 to 2026-12-22",
                saved_at="2026-12-23T00:00:00",
            )
            db.add(hist_rec)
            await db.flush()

            for idx in range(num_drivers):
                name = f"Driver{idx:02d}"
                drivers.append(_make_driver(name, "Morning"))
                db.add(
                    DriverProfileORM(
                        name=name,
                        shift_type="Morning",
                        min_wkly=3,
                        max_wkly=5,
                        hard_min_wkly=2,
                    )
                )
                db.add(
                    SamsaraShiftRecordORM(
                        canonical_driver_key=f"scheduler:{name.lower()}",
                        shift_date=date(2026, 12, 10),
                        driving_seconds=390 * 60,
                        break_seconds=3600,
                        speeding_seconds=10,
                        on_duty_seconds=450 * 60,
                        speed_tracked_seconds=23400,
                        natural_shift_key=f"{name.lower()}|2026-12-10|1",
                        source_import_batch_id=int(batch.id),
                        last_updated_batch_id=int(batch.id),
                    )
                )
                db.add(
                    HistoricalDriverStatORM(
                        record_id=hist_rec.record_id,
                        driver_name=name,
                        shifts_worked=4,
                        target_shifts=8,
                    )
                )
                db.add(
                    HistoricalGridCellORM(
                        record_id=hist_rec.record_id,
                        day_idx=1,
                        vehicle_id=f"V{idx + 1}",
                        shift="Morning",
                        assigned_value=name,
                    )
                )
                db.add(
                    SwapRequest(
                        id=f"r13-pto-{num_drivers}-{idx}",
                        submittedAt="2026-12-09",
                        weekOf="2026-12-09",
                        driver1=name,
                        driver2="TIME OFF (PTO)",
                        driver1DayIdx=3,
                        driver1Shift="Morning",
                        openShiftRequestMode="swap",
                        request_kind="time_off",
                        pto_day_indices=[3],
                        status="Pending",
                    )
                )
            await db.commit()

        queries, listener = _trace_sql_queries(engine)
        try:
            queries.clear()
            ov = await load_hub_overview(
                window=_WINDOW,
                as_of_date=date(2026, 12, 22),
                auth_context=_MGR,
                session_factory=factory,
            )
            assert len(ov.rows) == num_drivers
            assert _count_table_queries(queries, "swap_requests") == 0, queries
            assert _count_table_queries(queries, "historical_driver_stats") == 0, (
                queries
            )
            hub_q = len(queries)

            queries.clear()
            tr = await load_daily_trend_points(
                window=_WINDOW,
                as_of_date=date(2026, 12, 22),
                auth_context=_MGR,
                session_factory=factory,
            )
            assert len(tr) == 1
            assert tr[0].total_shifts == num_drivers
            assert _count_table_queries(queries, "swap_requests") == 0, queries
            assert _count_table_queries(queries, "historical_driver_stats") == 0, (
                queries
            )
            trend_q = len(queries)

            queries.clear()
            async with factory() as db:
                _, rank_in = await load_scorecard_ranking_inputs_in_session(
                    db,
                    drivers=drivers,
                    auth_context=_MGR,
                    as_of_date=date(2026, 12, 22),
                    lookback_days=14,
                )
            assert len(rank_in) == num_drivers
            assert _count_table_queries(queries, "swap_requests") == 0, queries
            assert _count_table_queries(queries, "historical_driver_stats") == 0, (
                queries
            )
            rank_q = len(queries)

            queries.clear()
            sc = await load_driver_scorecard(
                "scheduler:driver00",
                window=_WINDOW,
                as_of_date=date(2026, 12, 22),
                auth_context=_MGR,
                session_factory=factory,
            )
            assert sc.productivity.total_shifts == 1
            assert sc.attendance.cancellation_count == 1
            assert _count_table_queries(queries, "swap_requests") == 1, queries
            assert _count_table_queries(queries, "historical_driver_stats") == 0, (
                queries
            )
            sc_q = len(queries)
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", listener)
            await engine.dispose()

        return hub_q, trend_q, rank_q, sc_q, db_url, drivers

    hub_2, trend_2, rank_2, sc_2, _url_2, _drivers_2 = await _seed_and_measure(2)
    hub_20, trend_20, rank_20, sc_20, url_20, drivers_20 = await _seed_and_measure(20)

    # Constant query count independent of driver volume (2 vs 20)
    assert hub_2 == hub_20 <= 19
    assert trend_2 == trend_20 <= 19
    assert rank_2 == rank_20 <= 19
    assert sc_2 == sc_20 <= 22

    # Execute SQL-traced overview, trend, ranking, and scorecard on a real background worker thread
    # with poisoned st.session_state!
    monkeypatch.setattr(st, "session_state", _ForbiddenSessionState())

    def _worker_thread_trace() -> tuple[int, int, int, int]:
        async def _worker_coro() -> tuple[int, int, int, int]:
            w_engine = create_async_engine(url_20)
            _enable_sqlite_fks(w_engine)
            w_factory = async_sessionmaker(
                bind=w_engine,
                class_=AsyncSession,
                expire_on_commit=False,
                autoflush=False,
            )
            w_queries, w_listener = _trace_sql_queries(w_engine)
            try:
                w_queries.clear()
                w_ov = await load_hub_overview(
                    window=_WINDOW,
                    as_of_date=date(2026, 12, 22),
                    auth_context=_MGR,
                    session_factory=w_factory,
                )
                assert len(w_ov.rows) == 20
                assert _count_table_queries(w_queries, "swap_requests") == 0
                assert _count_table_queries(w_queries, "historical_driver_stats") == 0
                w_hub_q = len(w_queries)

                w_queries.clear()
                w_tr = await load_daily_trend_points(
                    window=_WINDOW,
                    as_of_date=date(2026, 12, 22),
                    auth_context=_MGR,
                    session_factory=w_factory,
                )
                assert w_tr[0].total_shifts == 20
                assert _count_table_queries(w_queries, "swap_requests") == 0
                assert _count_table_queries(w_queries, "historical_driver_stats") == 0
                w_trend_q = len(w_queries)

                w_queries.clear()
                async with w_factory() as db:
                    _, w_rank = await load_scorecard_ranking_inputs_in_session(
                        db,
                        drivers=drivers_20,
                        auth_context=_MGR,
                        as_of_date=date(2026, 12, 22),
                        lookback_days=14,
                    )
                assert len(w_rank) == 20
                assert _count_table_queries(w_queries, "swap_requests") == 0
                assert _count_table_queries(w_queries, "historical_driver_stats") == 0
                w_rank_q = len(w_queries)

                w_queries.clear()
                w_sc = await load_driver_scorecard(
                    "scheduler:driver00",
                    window=_WINDOW,
                    as_of_date=date(2026, 12, 22),
                    auth_context=_MGR,
                    session_factory=w_factory,
                )
                assert w_sc.attendance.cancellation_count == 1
                assert _count_table_queries(w_queries, "swap_requests") == 1
                assert _count_table_queries(w_queries, "historical_driver_stats") == 0
                w_sc_q = len(w_queries)
                return w_hub_q, w_trend_q, w_rank_q, w_sc_q
            finally:
                event.remove(w_engine.sync_engine, "before_cursor_execute", w_listener)
                await w_engine.dispose()

        return asyncio.run(_worker_coro())

    w_hub_q, w_trend_q, w_rank_q, w_sc_q = await asyncio.to_thread(_worker_thread_trace)
    assert w_hub_q == hub_20
    assert w_trend_q == trend_20
    assert w_rank_q == rank_20
    assert w_sc_q == sc_20


@pytest.mark.asyncio
async def test_r13_equivalence_with_and_without_swap_cancellations(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession], str],
) -> None:
    """R13: Overview, trend, and ranking outputs are 100% identical with include_swap_cancellations=False vs True."""
    _, factory, _ = sqlite_env
    _, alex_s2_id = await _seed_rich_dataset(factory)

    # Seed additional rich SwapRequest rows (approved & pending time_off + giveaway for multiple drivers)
    async with factory() as db:
        db.add_all(
            [
                SwapRequest(
                    id="sw-pto-blair-1",
                    submittedAt="2026-12-09",
                    weekOf="2026-12-09",
                    driver1="Blair",
                    driver2="TIME OFF (PTO)",
                    driver1DayIdx=5,
                    driver1Shift="Afternoon",
                    openShiftRequestMode="swap",
                    request_kind="time_off",
                    pto_day_indices=[5, 6],
                    status="Approved",
                ),
                SwapRequest(
                    id="sw-give-blair-1",
                    submittedAt="2026-12-10",
                    weekOf="2026-12-09",
                    driver1="Blair",
                    driver2="Alex",
                    driver1DayIdx=7,
                    driver1Shift="Afternoon",
                    openShiftRequestMode="giveaway",
                    request_kind="giveaway",
                    status="Pending",
                ),
            ]
        )
        await db.commit()

    # Add an active exception so adjusted metrics and reasons are also exercised
    await create_performance_exception(
        driver_identity=CanonicalDriverIdentity.for_scheduler("Alex"),
        shift_date=date(2026, 12, 11),
        category=PerformanceExceptionCategory.VEHICLE_FAILURE,
        linked_shift_record_id=alex_s2_id,
        notes="Mechanical breakdown",
        auth_context=_MGR,
        session_factory=factory,
    )

    as_of = date(2026, 12, 22)
    active_profiles = [
        _make_driver("Alex", "Morning"),
        _make_driver("Blair", "Afternoon"),
    ]

    async with factory() as db:
        bundle_with = await load_performance_data_bundle_in_session(
            db,
            window=_WINDOW,
            auth_context=_MGR,
            as_of_date=as_of,
            include_previous_window=True,
            include_coaching_and_reviews=False,
            include_swap_cancellations=True,
            seed_defaults=False,
        )
        bundle_without = await load_performance_data_bundle_in_session(
            db,
            window=_WINDOW,
            auth_context=_MGR,
            as_of_date=as_of,
            include_previous_window=True,
            include_coaching_and_reviews=False,
            include_swap_cancellations=False,
            seed_defaults=False,
        )

        # Confirm rich swap cancellations were actually materialized when True, empty when False,
        # and EVERY other bundle field is 100% identical.
        assert len(bundle_with.swap_cancellations) == 5
        assert {c.source_kind for c in bundle_with.swap_cancellations} == {
            "time_off_request",
            "giveaway_request",
        }
        assert bundle_without.swap_cancellations == ()
        assert replace(bundle_with, swap_cancellations=()) == bundle_without

        # 1. Hub Overview equivalence (unfiltered, Morning, and Afternoon)
        for shift_filter in (None, "Morning", "Afternoon"):
            expected_ov = build_hub_overview(
                window=bundle_with.window,
                shifts=bundle_with.current_shifts,
                exceptions=bundle_with.current_exceptions,
                attendance_events=bundle_with.attendance_events,
                scheduled_counts_by_driver=bundle_with.scheduled_counts_by_driver,
                driver_summaries_by_key=bundle_with.current_driver_summaries,
                previous_shifts=bundle_with.previous_shifts,
                previous_exceptions=bundle_with.previous_exceptions,
                roster_shift_types=bundle_with.roster_shift_types,
                active_driver_keys=bundle_with.active_driver_keys,
                shift_type_filter=shift_filter,
                policy=bundle_with.policy,
                as_of_date=bundle_with.as_of_date,
            )
            actual_ov = await load_hub_overview(
                window=_WINDOW,
                shift_type_filter=shift_filter,
                as_of_date=as_of,
                auth_context=_MGR,
                session_factory=factory,
            )
            assert actual_ov == expected_ov

        # 2. Daily Trend equivalence (unfiltered, driver-filtered, shift-type-filtered)
        expected_all_trends = compute_daily_trend_points(
            bundle_with.current_shifts, bundle_with.window, policy=bundle_with.policy
        )
        actual_all_trends = await load_daily_trend_points(
            window=_WINDOW,
            as_of_date=as_of,
            auth_context=_MGR,
            session_factory=factory,
        )
        assert actual_all_trends == expected_all_trends

        alex_shifts = tuple(
            s
            for s in bundle_with.current_shifts
            if s.driver_identity.canonical_key == "scheduler:alex"
        )
        expected_alex_trends = compute_daily_trend_points(
            alex_shifts, bundle_with.window, policy=bundle_with.policy
        )
        actual_alex_trends = await load_daily_trend_points(
            window=_WINDOW,
            driver_key="scheduler:alex",
            as_of_date=as_of,
            auth_context=_MGR,
            session_factory=factory,
        )
        assert actual_alex_trends == expected_alex_trends

        shifts_by_key: dict[str, list[SamsaraShiftRecordDTO]] = {}
        for s in bundle_with.current_shifts:
            shifts_by_key.setdefault(s.driver_identity.canonical_key, []).append(s)
        pm_keys = {
            k
            for k, drv_shifts in shifts_by_key.items()
            if classify_driver_shift_type(
                drv_shifts[0].driver_identity,
                drv_shifts,
                roster_shift_types=bundle_with.roster_shift_types,
                policy=bundle_with.policy,
            )
            == "Afternoon"
        }
        pm_shifts = tuple(
            s
            for s in bundle_with.current_shifts
            if s.driver_identity.canonical_key in pm_keys
        )
        expected_pm_trends = compute_daily_trend_points(
            pm_shifts, bundle_with.window, policy=bundle_with.policy
        )
        actual_pm_trends = await load_daily_trend_points(
            window=_WINDOW,
            shift_type_filter="Afternoon",
            as_of_date=as_of,
            auth_context=_MGR,
            session_factory=factory,
        )
        assert actual_pm_trends == expected_pm_trends

        # 3. Ranking ScorecardMetricInputsDTO equivalence (with swap_cancellations vs without)
        excs_by_key: dict[str, list[Any]] = {}
        for exc in bundle_with.current_exceptions:
            excs_by_key.setdefault(exc.driver_identity.canonical_key, []).append(exc)

        expected_ranking: dict[str, Any] = {}
        for drv in active_profiles:
            ident = CanonicalDriverIdentity.for_scheduler(drv.name)
            c_key = ident.canonical_key
            d_shifts = shifts_by_key.get(c_key, [])
            d_excs = excs_by_key.get(c_key, [])
            prod = reduce_productivity(
                d_shifts,
                exceptions=d_excs,
                policy=bundle_with.policy,
                window=_WINDOW,
            )
            att_with = reduce_attendance(
                ident,
                total_scheduled_shifts=bundle_with.scheduled_counts_by_driver.get(
                    c_key, 0
                ),
                attendance_events=bundle_with.attendance_events,
                exceptions=d_excs,
                swap_cancellations=bundle_with.swap_cancellations,
                window=_WINDOW,
                tardy_weight=bundle_with.tardy_weight,
            )
            att_without = reduce_attendance(
                ident,
                total_scheduled_shifts=bundle_without.scheduled_counts_by_driver.get(
                    c_key, 0
                ),
                attendance_events=bundle_without.attendance_events,
                exceptions=d_excs,
                swap_cancellations=bundle_without.swap_cancellations,
                window=_WINDOW,
                tardy_weight=bundle_without.tardy_weight,
            )
            # Only cancellation_count differs between att_with and att_without; every
            # attendance/reliability/punctuality metric stays 100% identical.
            assert att_with.cancellation_count > att_without.cancellation_count
            assert replace(att_with, cancellation_count=0) == replace(
                att_without, cancellation_count=0
            )
            safety = resolve_driver_speeding(
                d_shifts,
                window=_WINDOW,
                driver_summary=bundle_with.current_driver_summaries.get(c_key),
            )
            expected_ranking[drv.name] = build_scorecard_metric_inputs(
                drv.name,
                prod,
                att_with,
                safety,
                policy=bundle_with.policy,
            )

        actual_policy, actual_ranking = await load_scorecard_ranking_inputs_in_session(
            db,
            drivers=active_profiles,
            auth_context=_MGR,
            as_of_date=as_of,
            lookback_days=14,
        )
        assert actual_policy == bundle_with.policy
        assert actual_ranking == expected_ranking


def _trace_sql_with_params(
    engine: AsyncEngine,
) -> tuple[list[tuple[str, Any]], Any]:
    """Captures `(statement, parameters)` for every executed SQL statement on `engine`."""
    captured: list[tuple[str, Any]] = []

    def _before_cursor_execute(
        _conn: Any,
        _cursor: Any,
        statement: str,
        parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        captured.append((statement, parameters))

    event.listen(engine.sync_engine, "before_cursor_execute", _before_cursor_execute)
    return captured, _before_cursor_execute


def _fetch_executed_row_ids(
    db_file: Path,
    captured: list[tuple[str, Any]],
    table_name: str,
) -> tuple[int, set[str]]:
    """Replays captured SQL for `table_name` against `db_file` to inspect actual materialized row IDs."""
    needle = table_name.lower()
    matching = [(stmt, params) for stmt, params in captured if needle in stmt.lower()]
    fetched_ids: set[str] = set()
    with sqlite3.connect(db_file) as conn:
        for stmt, params in matching:
            cur = conn.execute(stmt, params if params is not None else ())
            col_names = [desc[0].lower() for desc in (cur.description or ())]
            id_col_idx = col_names.index("id")
            for row in cur.fetchall():
                fetched_ids.add(str(row[id_col_idx]))
    return len(matching), fetched_ids


@pytest.mark.asyncio
async def test_r14_limits_swap_requests_before_materialization_and_warns_safely(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """R14: Single-driver scorecard/review queries filter `swap_requests` in SQL and warn safely on malformed dates."""
    db_file = tmp_path / "r14_swap_filter.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file.as_posix()}")
    _enable_sqlite_fks(engine)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(
        bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )

    canaries = (
        "2026-12-1X",
        "2026-12-1Y",
        "CORRUPT_WEEK",
        "CanarySwapNoteAlex",
        "CanarySwapNoteBlair",
        "CanaryCorruptNote",
        "Alex",
        "Blair",
        "Avery",
        "Avry",
    )

    try:
        async with factory() as db:
            db.add_all(
                [
                    DriverProfileORM(
                        name="Alex",
                        shift_type="Morning",
                        min_wkly=3,
                        max_wkly=5,
                        hard_min_wkly=2,
                    ),
                    DriverProfileORM(
                        name="Blair",
                        shift_type="Afternoon",
                        min_wkly=3,
                        max_wkly=5,
                        hard_min_wkly=2,
                    ),
                    DriverProfileORM(
                        name="Avery",
                        shift_type="Morning",
                        min_wkly=3,
                        max_wkly=5,
                        hard_min_wkly=2,
                    ),
                ]
            )
            arch = PerformanceArchivedDriverORM(
                display_label="Dana Former",
                normalized_label="dana former",
                samsara_driver_id="SAM-ARCH-R14",
                created_by="fleet.manager@example.com",
            )
            db.add(arch)
            await db.flush()
            arch_id = int(arch.id)

            # Seed rich SwapRequest rows covering every R14 edge & exclusion case:
            db.add_all(
                [
                    # --- Relevant rows for Alex (window = 2026-12-09 .. 2026-12-22) ---
                    # 1. Exact start_date edge via 14-day weekOf offset (2026-11-26 + 13 = 2026-12-09)
                    SwapRequest(
                        id="sw-alex-edge-start",
                        submittedAt="2026-11-25",
                        weekOf="2026-11-26",
                        driver1="Alex",
                        driver2="Blair",
                        driver1DayIdx=13,
                        driver1Shift="Morning",
                        openShiftRequestMode="giveaway",
                        request_kind="giveaway",
                        status="Approved",
                    ),
                    # 2. Exact end_date edge (2026-12-22 + 0 = 2026-12-22)
                    SwapRequest(
                        id="sw-alex-edge-end",
                        submittedAt="2026-12-20",
                        weekOf="2026-12-22",
                        driver1="Alex",
                        driver2="TIME OFF (PTO)",
                        driver1DayIdx=0,
                        driver1Shift="Morning",
                        openShiftRequestMode="swap",
                        request_kind="time_off",
                        pto_day_indices=[0],
                        status="Pending",
                    ),
                    # 3. Just outside start_date - 1 (2026-11-25 + 13 = 2026-12-08) -> must NOT appear in cancellations
                    SwapRequest(
                        id="sw-alex-before-start",
                        submittedAt="2026-11-24",
                        weekOf="2026-11-25",
                        driver1="Alex",
                        driver2="Blair",
                        driver1DayIdx=13,
                        driver1Shift="Morning",
                        openShiftRequestMode="giveaway",
                        request_kind="giveaway",
                        status="Approved",
                    ),
                    # 4. Overlapping multi-day PTO spanning start boundary (Dec 7, 8, 9, 10 -> keeps Dec 9, 10)
                    SwapRequest(
                        id="sw-alex-overlap-pto",
                        submittedAt="2026-12-01",
                        weekOf="2026-12-02",
                        driver1="Alex",
                        driver2="TIME OFF (PTO)",
                        driver1DayIdx=5,
                        driver1Shift="Morning",
                        openShiftRequestMode="swap",
                        request_kind="time_off",
                        pto_day_indices=[5, 6, 7, 8],
                        status="Approved",
                    ),
                    # 5. Legacy request_kind=None PTO with empty weekOf falling back to submittedAt (2026-12-11)
                    SwapRequest(
                        id="sw-alex-legacy-pto",
                        submittedAt="2026-12-11T09:00:00Z",
                        weekOf="",
                        driver1="Alex",
                        driver2="TIME OFF (PTO)",
                        driver1DayIdx=0,
                        driver1Shift="Morning",
                        openShiftRequestMode="swap",
                        request_kind=None,
                        status="Pending",
                    ),
                    # 6. Legacy request_kind=None giveaway (openShiftRequestMode='swap', d1DayIdx=3, d2DayIdx=None -> Dec 12)
                    SwapRequest(
                        id="sw-alex-legacy-giveaway",
                        submittedAt="2026-12-09",
                        weekOf="2026-12-09",
                        driver1="Alex",
                        driver2="Blair",
                        driver1DayIdx=3,
                        driver2DayIdx=None,
                        driver1Shift="Morning",
                        openShiftRequestMode="swap",
                        request_kind=None,
                        status="Approved",
                    ),
                    # 7. Reversed time_off (driver1='TIME OFF (PTO)', driver2='Alex') -> Dec 14
                    SwapRequest(
                        id="sw-alex-reversed-pto",
                        submittedAt="2026-12-09",
                        weekOf="2026-12-09",
                        driver1="TIME OFF (PTO)",
                        driver2="Alex",
                        driver2DayIdx=5,
                        openShiftRequestMode="swap",
                        request_kind="time_off",
                        status="Pending",
                    ),
                    # 8. Malformed in-range weekOf for Alex -> MUST emit safe warning without PII
                    SwapRequest(
                        id="sw-alex-bad-week",
                        submittedAt="2026-12-15",
                        weekOf="2026-12-1X",
                        driver1="Alex",
                        driver2="TIME OFF (PTO)",
                        driver1DayIdx=1,
                        openShiftRequestMode="swap",
                        request_kind="time_off",
                        notes="CanarySwapNoteAlex",
                        status="Pending",
                    ),
                    # 9. Malformed non-ISO weekOf with in-range submittedAt -> MUST also warn safely
                    SwapRequest(
                        id="sw-alex-bad-noniso",
                        submittedAt="2026-12-15",
                        weekOf="CORRUPT_WEEK",
                        driver1="Alex",
                        driver2="TIME OFF (PTO)",
                        driver1DayIdx=1,
                        openShiftRequestMode="swap",
                        request_kind="time_off",
                        notes="CanaryCorruptNote",
                        status="Pending",
                    ),
                    # 10. Just outside end_date + 1 via offset (2026-12-22 + 1 = 2026-12-23) -> not in cancellations
                    SwapRequest(
                        id="sw-alex-offset-after-end",
                        submittedAt="2026-12-21",
                        weekOf="2026-12-22",
                        driver1="Alex",
                        driver2="Blair",
                        driver1DayIdx=1,
                        driver1Shift="Morning",
                        openShiftRequestMode="giveaway",
                        request_kind="giveaway",
                        status="Approved",
                    ),
                    # --- Unrelated rows that MUST NEVER be materialized for Alex ---
                    # U1. Other driver's valid PTO in window
                    SwapRequest(
                        id="sw-blair-pto",
                        submittedAt="2026-12-09",
                        weekOf="2026-12-09",
                        driver1="Blair",
                        driver2="TIME OFF (PTO)",
                        driver1DayIdx=2,
                        openShiftRequestMode="swap",
                        request_kind="time_off",
                        pto_day_indices=[2],
                        status="Approved",
                    ),
                    # U2. Other driver's malformed in-range weekOf (must NOT be fetched or logged for Alex)
                    SwapRequest(
                        id="sw-blair-bad-week",
                        submittedAt="2026-12-16",
                        weekOf="2026-12-1Y",
                        driver1="Blair",
                        driver2="TIME OFF (PTO)",
                        driver1DayIdx=1,
                        openShiftRequestMode="swap",
                        request_kind="time_off",
                        notes="CanarySwapNoteBlair",
                        status="Pending",
                    ),
                    # U3. Giveaway direction: Blair giving away TO Alex -> belongs to Blair, NEVER Alex!
                    SwapRequest(
                        id="sw-blair-to-alex-giveaway",
                        submittedAt="2026-12-09",
                        weekOf="2026-12-09",
                        driver1="Blair",
                        driver2="Alex",
                        driver1DayIdx=4,
                        driver2DayIdx=None,
                        driver1Shift="Afternoon",
                        openShiftRequestMode="giveaway",
                        request_kind="giveaway",
                        status="Approved",
                    ),
                    # U4. Alex's 2-way swap (structured) -> not a cancellation
                    SwapRequest(
                        id="sw-alex-2way-swap",
                        submittedAt="2026-12-09",
                        weekOf="2026-12-09",
                        driver1="Alex",
                        driver2="Blair",
                        driver1DayIdx=2,
                        driver2DayIdx=3,
                        openShiftRequestMode="swap",
                        request_kind="swap",
                        status="Approved",
                    ),
                    # U5. Alex's 2-way swap (legacy request_kind=None with both day indices)
                    SwapRequest(
                        id="sw-alex-legacy-2way-swap",
                        submittedAt="2026-12-09",
                        weekOf="2026-12-09",
                        driver1="Alex",
                        driver2="Blair",
                        driver1DayIdx=4,
                        driver2DayIdx=5,
                        openShiftRequestMode="swap",
                        request_kind=None,
                        status="Approved",
                    ),
                    # U6. Alex's open-shift pickup -> not a cancellation
                    SwapRequest(
                        id="sw-alex-pickup",
                        submittedAt="2026-12-09",
                        weekOf="2026-12-09",
                        driver1="Alex",
                        driver2="OPEN SHIFTS",
                        driver2DayIdx=2,
                        openShiftRequestMode="pickup",
                        request_kind="pickup",
                        status="Approved",
                    ),
                    # U7. Alex's far-past PTO (outside conservative cycle offset)
                    SwapRequest(
                        id="sw-alex-far-past",
                        submittedAt="2026-09-01",
                        weekOf="2026-09-01",
                        driver1="Alex",
                        driver2="TIME OFF (PTO)",
                        driver1DayIdx=1,
                        openShiftRequestMode="swap",
                        request_kind="time_off",
                        pto_day_indices=[1],
                        status="Approved",
                    ),
                    # U8. Alex's end_date + 1 PTO (2026-12-23 > end_date)
                    SwapRequest(
                        id="sw-alex-after-end",
                        submittedAt="2026-12-23",
                        weekOf="2026-12-23",
                        driver1="Alex",
                        driver2="TIME OFF (PTO)",
                        driver1DayIdx=0,
                        openShiftRequestMode="swap",
                        request_kind="time_off",
                        pto_day_indices=[0],
                        status="Pending",
                    ),
                    # U9. Legacy non-human OPEN SHIFTS row (request_kind=None, openShiftRequestMode='swap')
                    SwapRequest(
                        id="sw-alex-legacy-open-nonhuman",
                        submittedAt="2026-12-09",
                        weekOf="2026-12-09",
                        driver1="Alex",
                        driver2="OPEN SHIFTS",
                        driver1DayIdx=2,
                        driver2DayIdx=None,
                        openShiftRequestMode="swap",
                        request_kind=None,
                        status="Pending",
                    ),
                    # U10. Malformed non-ISO weekOf from far past (submittedAt outside window) -> never fetched
                    SwapRequest(
                        id="sw-alex-old-corrupt",
                        submittedAt="2025-01-01",
                        weekOf="CORRUPT_OLD",
                        driver1="Alex",
                        driver2="TIME OFF (PTO)",
                        driver1DayIdx=1,
                        openShiftRequestMode="swap",
                        request_kind="time_off",
                        status="Pending",
                    ),
                    # --- Alias row for Avery stored under alias "Avry" ---
                    SwapRequest(
                        id="sw-avry-alias-pto",
                        submittedAt="2026-12-09",
                        weekOf="2026-12-09",
                        driver1="  Avry  ",
                        driver2="TIME OFF (PTO)",
                        driver1DayIdx=6,  # Dec 15
                        openShiftRequestMode="swap",
                        request_kind="time_off",
                        pto_day_indices=[6],
                        status="Approved",
                    ),
                ]
            )
            await db.commit()

        unrelated_for_alex = {
            "sw-blair-pto",
            "sw-blair-bad-week",
            "sw-blair-to-alex-giveaway",
            "sw-alex-2way-swap",
            "sw-alex-legacy-2way-swap",
            "sw-alex-pickup",
            "sw-alex-far-past",
            "sw-alex-after-end",
            "sw-alex-legacy-open-nonhuman",
            "sw-alex-old-corrupt",
            "sw-avry-alias-pto",
        }

        captured, listener = _trace_sql_with_params(engine)
        try:
            # 1. load_driver_scorecard for Alex: verify SQL materialization, edge cases & safe diagnostic
            captured.clear()
            caplog.clear()
            with caplog.at_level(logging.WARNING):
                alex_sc = await load_driver_scorecard(
                    "scheduler:alex",
                    window=_WINDOW,
                    as_of_date=date(2026, 12, 22),
                    auth_context=_MGR,
                    session_factory=factory,
                )

            q_cnt, fetched_ids = _fetch_executed_row_ids(
                db_file, captured, "swap_requests"
            )
            assert q_cnt == 1
            assert fetched_ids.isdisjoint(unrelated_for_alex), (
                f"Fetched unrelated swap_requests rows for Alex: "
                f"{fetched_ids & unrelated_for_alex}"
            )
            assert {
                "sw-alex-edge-start",
                "sw-alex-edge-end",
                "sw-alex-overlap-pto",
                "sw-alex-legacy-pto",
                "sw-alex-legacy-giveaway",
                "sw-alex-reversed-pto",
                "sw-alex-bad-week",
            }.issubset(fetched_ids)

            # Verify exact projected cancellations (7 events: Dec 9 giveaway, Dec 9 & 10 overlap PTO,
            # Dec 11 legacy PTO via submittedAt, Dec 12 legacy giveaway, Dec 14 reversed PTO, Dec 22 PTO)
            expected_alex_events = [
                ("giveaway_request", date(2026, 12, 9)),
                ("time_off_request", date(2026, 12, 9)),
                ("time_off_request", date(2026, 12, 10)),
                ("time_off_request", date(2026, 12, 11)),
                ("giveaway_request", date(2026, 12, 12)),
                ("time_off_request", date(2026, 12, 14)),
                ("time_off_request", date(2026, 12, 22)),
            ]
            actual_alex_events = [
                (c.source_kind, c.shift_date) for c in alex_sc.cancellations
            ]
            assert actual_alex_events == expected_alex_events
            assert alex_sc.attendance.cancellation_count == 7
            assert all(c.is_proven_absence is False for c in alex_sc.cancellations)

            # Safe diagnostic warnings emitted ONLY for Alex's 2 malformed in-range rows, ZERO PII leaked
            warns = [r for r in caplog.records if r.levelno == logging.WARNING]
            assert len(warns) == 2, [r.getMessage() for r in warns]
            warn_msgs = [r.getMessage() for r in warns]
            assert any(
                "event=invalid_swap_request_date" in m
                and "source_table=swap_requests" in m
                and "record_id=sw-alex-bad-week" in m
                for m in warn_msgs
            ), warn_msgs
            assert any(
                "event=invalid_swap_request_date" in m
                and "source_table=swap_requests" in m
                and "record_id=sw-alex-bad-noniso" in m
                for m in warn_msgs
            ), warn_msgs
            for m in warn_msgs:
                assert "sw-blair-bad-week" not in m
                assert "sw-alex-old-corrupt" not in m
                for canary in canaries:
                    assert canary not in m

            # 2. Blair's scorecard gets Blair->Alex giveaway (proving giveaway direction) & Blair's PTO,
            #    and NEVER fetches Alex's rows!
            captured.clear()
            caplog.clear()
            with caplog.at_level(logging.WARNING):
                blair_sc = await load_driver_scorecard(
                    "scheduler:blair",
                    window=_WINDOW,
                    as_of_date=date(2026, 12, 22),
                    auth_context=_MGR,
                    session_factory=factory,
                )
            b_cnt, blair_fetched = _fetch_executed_row_ids(
                db_file, captured, "swap_requests"
            )
            assert b_cnt == 1
            assert blair_fetched == {
                "sw-blair-pto",
                "sw-blair-bad-week",
                "sw-blair-to-alex-giveaway",
            }
            assert [(c.source_kind, c.shift_date) for c in blair_sc.cancellations] == [
                ("time_off_request", date(2026, 12, 11)),
                ("giveaway_request", date(2026, 12, 13)),
            ]
            blair_warns = [r for r in caplog.records if r.levelno == logging.WARNING]
            assert len(blair_warns) == 1
            assert "record_id=sw-blair-bad-week" in blair_warns[0].getMessage()
            for canary in canaries:
                assert canary not in blair_warns[0].getMessage()

            # 3. Alias matching: Avery's scorecard fetches row stored under alias "  Avry  " ONLY
            captured.clear()
            avery_sc = await load_driver_scorecard(
                "scheduler:avery",
                window=_WINDOW,
                as_of_date=date(2026, 12, 22),
                auth_context=_MGR,
                session_factory=factory,
            )
            av_cnt, avery_fetched = _fetch_executed_row_ids(
                db_file, captured, "swap_requests"
            )
            assert av_cnt == 1
            assert avery_fetched == {"sw-avry-alias-pto"}
            assert [(c.source_kind, c.shift_date) for c in avery_sc.cancellations] == [
                ("time_off_request", date(2026, 12, 15))
            ]

            # 4. Archived driver scorecard emits ZERO swap_requests SQL queries
            captured.clear()
            arch_sc = await load_driver_scorecard(
                f"archived:{arch_id}",
                window=_WINDOW,
                as_of_date=date(2026, 12, 22),
                auth_context=_MGR,
                session_factory=factory,
            )
            arch_cnt, arch_fetched = _fetch_executed_row_ids(
                db_file, captured, "swap_requests"
            )
            assert arch_cnt == 0
            assert arch_fetched == set()
            assert arch_sc.cancellations == ()

            # 5. Standalone review snapshot & coaching-attached review ALSO filter SQL per driver
            #    while preserving exact cancellation_count!
            captured.clear()
            frozen = await save_performance_review_snapshot(
                "scheduler:avery",
                window=_WINDOW,
                as_of_date=date(2026, 12, 22),
                auth_context=_MGR,
                session_factory=factory,
            )
            rev_cnt, rev_fetched = _fetch_executed_row_ids(
                db_file, captured, "swap_requests"
            )
            assert rev_cnt == 1
            assert rev_fetched == {"sw-avry-alias-pto"}
            assert frozen.kpi_payload["attendance"]["cancellation_count"] == 1

            captured.clear()
            _, attached = await create_coaching_record(
                driver_identity="scheduler:avery",
                coaching_date=date(2026, 12, 23),
                agreed_objectives="Keep punctual starts",
                attach_review_window=_WINDOW,
                as_of_date=date(2026, 12, 22),
                auth_context=_MGR,
                session_factory=factory,
            )
            assert attached is not None
            att_cnt, att_fetched = _fetch_executed_row_ids(
                db_file, captured, "swap_requests"
            )
            assert att_cnt == 1
            assert att_fetched == {"sw-avry-alias-pto"}
            assert attached.kpi_payload["attendance"]["cancellation_count"] == 1
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", listener)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_r15_scorecard_fetches_only_selected_driver_reviews_and_non_detail_skips_tables(
    tmp_path: Path,
) -> None:
    """R15: `load_driver_scorecard` materializes only the selected driver's coaching/reviews; overview/trend/ranking skip them."""
    db_file = tmp_path / "r15_service_reviews.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file.as_posix()}")
    _enable_sqlite_fks(engine)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(
        bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )

    try:
        arch_id, _ = await _seed_rich_dataset(factory)
        alex_c, alex_r = await create_coaching_record(
            driver_identity="scheduler:alex",
            coaching_date=date(2026, 12, 23),
            agreed_objectives="Alex objective",
            manager_notes="ALEX_PRIVATE_NOTE",
            attach_review_window=_WINDOW,
            as_of_date=date(2026, 12, 22),
            auth_context=_MGR,
            session_factory=factory,
        )
        blair_c, blair_r = await create_coaching_record(
            driver_identity="scheduler:blair",
            coaching_date=date(2026, 12, 23),
            agreed_objectives="Blair objective",
            manager_notes="BLAIR_PRIVATE_NOTE",
            attach_review_window=_WINDOW,
            as_of_date=date(2026, 12, 22),
            auth_context=_MGR,
            session_factory=factory,
        )
        dana_c, dana_r = await create_coaching_record(
            driver_identity=f"archived:{arch_id}",
            coaching_date=date(2026, 12, 23),
            agreed_objectives="Dana archived objective",
            manager_notes="DANA_PRIVATE_NOTE",
            attach_review_window=_WINDOW,
            as_of_date=date(2026, 12, 22),
            auth_context=_MGR,
            session_factory=factory,
        )
        assert alex_c.coaching_id is not None and alex_r is not None
        assert blair_c.coaching_id is not None and blair_r is not None
        assert dana_c.coaching_id is not None and dana_r is not None
        assert (
            alex_r.snapshot_id is not None
            and blair_r.snapshot_id is not None
            and dana_r.snapshot_id is not None
        )

        captured, listener = _trace_sql_with_params(engine)
        try:
            # 1. Overview, trend, and ranking emit ZERO coaching/review queries
            captured.clear()
            await load_hub_overview(
                window=_WINDOW,
                as_of_date=date(2026, 12, 22),
                auth_context=_MGR,
                session_factory=factory,
            )
            assert (
                _fetch_executed_row_ids(db_file, captured, "driver_coaching_records")[0]
                == 0
            )
            assert (
                _fetch_executed_row_ids(
                    db_file, captured, "performance_review_snapshots"
                )[0]
                == 0
            )

            captured.clear()
            await load_daily_trend_points(
                window=_WINDOW,
                as_of_date=date(2026, 12, 22),
                auth_context=_MGR,
                session_factory=factory,
            )
            assert (
                _fetch_executed_row_ids(db_file, captured, "driver_coaching_records")[0]
                == 0
            )
            assert (
                _fetch_executed_row_ids(
                    db_file, captured, "performance_review_snapshots"
                )[0]
                == 0
            )

            captured.clear()
            async with factory() as db:
                await load_scorecard_ranking_inputs_in_session(
                    db,
                    drivers=[
                        _make_driver("Alex", "Morning"),
                        _make_driver("Blair", "Afternoon"),
                    ],
                    auth_context=_MGR,
                    as_of_date=date(2026, 12, 22),
                    lookback_days=14,
                )
            assert (
                _fetch_executed_row_ids(db_file, captured, "driver_coaching_records")[0]
                == 0
            )
            assert (
                _fetch_executed_row_ids(
                    db_file, captured, "performance_review_snapshots"
                )[0]
                == 0
            )

            # 2. load_driver_scorecard for Alex materializes ONLY Alex's coaching & review rows
            captured.clear()
            alex_sc = await load_driver_scorecard(
                "scheduler:alex",
                window=_WINDOW,
                as_of_date=date(2026, 12, 22),
                auth_context=_MGR,
                session_factory=factory,
            )
            c_cnt, c_ids = _fetch_executed_row_ids(
                db_file, captured, "driver_coaching_records"
            )
            r_cnt, r_ids = _fetch_executed_row_ids(
                db_file, captured, "performance_review_snapshots"
            )
            assert c_cnt == 1
            assert r_cnt == 1
            assert c_ids == {str(alex_c.coaching_id)}
            assert r_ids == {str(alex_r.snapshot_id)}
            assert {c.coaching_id for c in alex_sc.coaching_records} == {
                alex_c.coaching_id
            }
            assert {r.snapshot_id for r in alex_sc.review_snapshots} == {
                alex_r.snapshot_id
            }

            # 3. load_driver_scorecard for archived driver Dana materializes ONLY Dana's rows
            captured.clear()
            dana_sc = await load_driver_scorecard(
                f"archived:{arch_id}",
                window=_WINDOW,
                as_of_date=date(2026, 12, 22),
                auth_context=_MGR,
                session_factory=factory,
            )
            dc_cnt, dc_ids = _fetch_executed_row_ids(
                db_file, captured, "driver_coaching_records"
            )
            dr_cnt, dr_ids = _fetch_executed_row_ids(
                db_file, captured, "performance_review_snapshots"
            )
            assert dc_cnt == 1
            assert dr_cnt == 1
            assert dc_ids == {str(dana_c.coaching_id)}
            assert dr_ids == {str(dana_r.snapshot_id)}
            assert {c.coaching_id for c in dana_sc.coaching_records} == {
                dana_c.coaching_id
            }
            assert {r.snapshot_id for r in dana_sc.review_snapshots} == {
                dana_r.snapshot_id
            }
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", listener)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_rem02_inactive_roster_driver_excluded_from_active_keys_and_snapshots(
    async_db_engine: AsyncEngine,
) -> None:
    """REM-02 (44.1-H1): Inactive DriverProfileORM rows must not enter active_keys."""
    from src.ui.performance_overview_view import filter_and_sort_overview_rows

    factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    async with factory() as db:
        db.add_all(
            [
                DriverProfileORM(
                    name="Alice_Active",
                    shift_type="Morning",
                    status="Active",
                    avail_days_per_wk=5,
                    min_wkly=3,
                    max_wkly=5,
                    target_2wk=8,
                    target_w1=4,
                    target_w2=4,
                    hard_min_wkly=2,
                ),
                DriverProfileORM(
                    name="Bob_Inactive",
                    shift_type="Morning",
                    status="Inactive",
                    avail_days_per_wk=5,
                    min_wkly=3,
                    max_wkly=5,
                    target_2wk=8,
                    target_w1=4,
                    target_w2=4,
                    hard_min_wkly=2,
                ),
            ]
        )
        batch = SamsaraImportBatchORM(
            status="committed",
            source_basenames_json=["shifts.csv"],
            file_sha256_hashes_json={"shifts.csv": "abc123"},
            content_set_digest="digest-rem02-1",
            preview_digest="preview-rem02-1",
            inserted_shift_count=1,
            window_start_date=_WINDOW.start_date,
            window_end_date=_WINDOW.end_date,
            actor="fleet.manager@example.com",
            committed_at=datetime(2026, 12, 22, 18, 0, tzinfo=UTC),
        )
        db.add(batch)
        await db.flush()
        db.add_all(
            [
                SamsaraShiftRecordORM(
                    natural_shift_key="scheduler:alice_active|2026-12-10|sid:SH-ALICE-1",
                    samsara_shift_id="SH-ALICE-1",
                    canonical_driver_key="scheduler:alice_active",
                    shift_date=date(2026, 12, 10),
                    on_duty_start_at=datetime(2026, 12, 10, 14, 0, tzinfo=UTC),
                    first_drive_departure_at=datetime(2026, 12, 10, 14, 10, tzinfo=UTC),
                    last_drive_return_at=datetime(2026, 12, 10, 20, 40, tzinfo=UTC),
                    off_duty_at=datetime(2026, 12, 10, 21, 30, tzinfo=UTC),
                    driving_seconds=6 * 3600 + 30 * 60,
                    on_duty_seconds=7 * 3600 + 30 * 60,
                    break_seconds=3600,
                    speeding_seconds=60,
                    speed_tracked_seconds=6 * 3600 + 30 * 60,
                    displayed_speeding_pct=Decimal("0.256"),
                    source_import_batch_id=batch.id,
                    last_updated_batch_id=batch.id,
                ),
                SamsaraShiftRecordORM(
                    natural_shift_key="scheduler:bob_inactive|2026-12-10|sid:SH-BOB-1",
                    samsara_shift_id="SH-BOB-1",
                    canonical_driver_key="scheduler:bob_inactive",
                    shift_date=date(2026, 12, 10),
                    on_duty_start_at=datetime(2026, 12, 10, 14, 0, tzinfo=UTC),
                    first_drive_departure_at=datetime(2026, 12, 10, 14, 10, tzinfo=UTC),
                    last_drive_return_at=datetime(2026, 12, 10, 20, 40, tzinfo=UTC),
                    off_duty_at=datetime(2026, 12, 10, 21, 30, tzinfo=UTC),
                    driving_seconds=6 * 3600 + 30 * 60,
                    on_duty_seconds=7 * 3600 + 30 * 60,
                    break_seconds=3600,
                    speeding_seconds=60,
                    speed_tracked_seconds=6 * 3600 + 30 * 60,
                    displayed_speeding_pct=Decimal("0.256"),
                    source_import_batch_id=batch.id,
                    last_updated_batch_id=batch.id,
                ),
            ]
        )
        await db.commit()

    overview = await load_hub_overview(
        window=_WINDOW,
        as_of_date=date(2026, 12, 22),
        auth_context=_MGR,
        session_factory=factory,
    )
    assert overview.total_active_drivers_with_activity == 1
    assert overview.total_archived_drivers_with_activity == 1
    by_key = {r.driver_identity.canonical_key: r for r in overview.rows}
    assert by_key["scheduler:alice_active"].is_active_roster is True
    assert by_key["scheduler:bob_inactive"].is_active_roster is False

    active_only = filter_and_sort_overview_rows(overview.rows, include_inactive=False)
    assert [r.driver_identity.canonical_key for r in active_only] == [
        "scheduler:alice_active"
    ]

    bob_sc = await load_driver_scorecard(
        "scheduler:bob_inactive",
        window=_WINDOW,
        as_of_date=date(2026, 12, 22),
        auth_context=_MGR,
        session_factory=factory,
    )
    assert bob_sc.is_active_roster is False

    snap = await save_performance_review_snapshot(
        "scheduler:bob_inactive",
        window=_WINDOW,
        as_of_date=date(2026, 12, 22),
        auth_context=_MGR,
        session_factory=factory,
    )
    assert snap.kpi_payload["is_active_roster"] is False


@pytest.mark.asyncio
async def test_rem03_unified_incidents_per_slot_resolution_grid_callout_and_superseded_edit(
    async_db_engine: AsyncEngine,
) -> None:
    """REM-03 (44.1-H2): Unified incidents match canonical per-slot resolution + grid call-outs."""
    from src.performance_service import reclassify_attendance_incident
    from src.swap_routes import update_call_out_excused

    factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    win = DateWindow(date(2026, 12, 1), date(2026, 12, 14))
    async with factory() as db:
        db.add(
            DriverProfileORM(
                name="Alex",
                shift_type="Morning",
                status="Active",
                avail_days_per_wk=5,
                min_wkly=3,
                max_wkly=5,
                target_2wk=8,
                target_w1=4,
                target_w2=4,
                hard_min_wkly=2,
            )
        )
        # Two same-day/same-shift call-outs on 2026-12-01:
        # Row 1 (V1 Morning, unexcused @ 11:00Z) superseded by Row 2 (V2 Morning, excused @ 14:00Z).
        co_old = CallOutRecordORM(
            week_of="2026-12-01",
            day_idx=0,
            day_label="Tue 1st",
            calendar_date="2026-12-01",
            vehicle="V1",
            shift="Morning",
            driver="Alex",
            is_excused=False,
            incident_category="unexcused_callout",
            notes="Initial unexcused row",
            created_at=datetime(2026, 12, 1, 11, 0, tzinfo=UTC),
        )
        co_win = CallOutRecordORM(
            week_of="2026-12-01",
            day_idx=0,
            day_label="Tue 1st",
            calendar_date="2026-12-01",
            vehicle="V2",
            shift="Morning",
            driver="Alex",
            is_excused=True,
            incident_category="excused_sick",
            notes="Later excused row",
            created_at=datetime(2026, 12, 1, 14, 0, tzinfo=UTC),
        )
        # Grid-only "CALLED OUT: Alex" slot on 2026-12-02 in ActiveScheduleMetadataORM(1)
        db.add(
            CycleDateConfigORM(
                id=1, week1_start=date(2026, 12, 1), cycle_length_days=14
            )
        )
        db.add(
            ActiveScheduleMetadataORM(
                id=PRIMARY_ACTIVE_META_ID,
                status="OPTIMAL",
                grid_lookup_serialized={
                    "1|V1|Morning": _format_called_out_cell("Alex"),
                },
                driver_lookup_serialized={},
            )
        )
        db.add_all([co_old, co_win])
        await db.commit()
        co_old_id = int(co_old.id)
        co_win_id = int(co_win.id)

    unified = await list_unified_incidents_and_exceptions(
        window=win, auth_context=_MGR, session_factory=factory
    )
    scorecard = await load_driver_scorecard(
        "scheduler:alex",
        window=win,
        as_of_date=date(2026, 12, 14),
        auth_context=_MGR,
        session_factory=factory,
    )

    co_items = [u for u in unified if u.source_kind == "callout"]
    dec01_items = [u for u in co_items if u.shift_date == date(2026, 12, 1)]
    dec02_items = [u for u in co_items if u.shift_date == date(2026, 12, 2)]

    # Exactly 1 effective call-out on Dec 1 (excused winner) matching scorecard.attendance
    assert len(dec01_items) == 1
    assert dec01_items[0].record_id == co_win_id
    assert dec01_items[0].is_excused is True
    assert scorecard.attendance.excused_absences == 1

    # Exactly 1 grid-only call-out on Dec 2 (record_id=None, unexcused)
    assert len(dec02_items) == 1
    assert dec02_items[0].record_id is None
    assert dec02_items[0].is_excused is False
    assert dec02_items[0].scheduled_vehicle_id == "V1"
    assert dec02_items[0].scheduled_shift_key == "Morning"
    assert scorecard.attendance.unexcused_absences == 1

    # Reclassifying the grid-only call-out materializes it as Excused
    reclass_dto = await reclassify_attendance_incident(
        incident_kind="callout",
        is_excused=True,
        record_id=None,
        incident_category="excused_other",
        calendar_date="2026-12-02",
        driver_name="Alex",
        vehicle_id="V1",
        shift_key="Morning",
        auth_context=_MGR,
        session_factory=factory,
    )
    assert reclass_dto.is_excused is True

    # Editing the superseded Dec 1 row must NOT flip Dec 1 back to Unexcused
    async with factory() as db:
        await update_call_out_excused(
            co_old_id,
            is_excused=False,
            incident_category="unexcused_callout",
            notes="Edited superseded note",
            session=db,
            auth_context=_MGR,
        )
        await db.commit()

    unified_after = await list_unified_incidents_and_exceptions(
        window=win, auth_context=_MGR, session_factory=factory
    )
    dec01_after = [
        u
        for u in unified_after
        if u.source_kind == "callout" and u.shift_date == date(2026, 12, 1)
    ]
    assert len(dec01_after) == 1
    assert dec01_after[0].is_excused is True
    scorecard_after = await load_driver_scorecard(
        "scheduler:alex",
        window=win,
        as_of_date=date(2026, 12, 14),
        auth_context=_MGR,
        session_factory=factory,
    )
    assert scorecard_after.attendance.excused_absences == 2
    assert scorecard_after.attendance.unexcused_absences == 0


@pytest.mark.asyncio
async def test_rem03_all_history_includes_grid_only_callouts_and_timestamp_parity(
    async_db_engine: AsyncEngine,
) -> None:
    """Medium #4 (REM-03): `window=None` includes grid-only call-outs & all branches populate timestamps."""
    factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    win = DateWindow(date(2026, 12, 1), date(2026, 12, 14))
    co_dec01_ts = datetime(2026, 12, 1, 13, 15, tzinfo=UTC)
    co_dec04_ts = datetime(2026, 12, 4, 15, 30, tzinfo=UTC)
    td_dec02_ts = datetime(2026, 12, 2, 14, 20, tzinfo=UTC)

    async with factory() as db:
        db.add_all(
            [
                DriverProfileORM(
                    name="Alex",
                    shift_type="Morning",
                    status="Active",
                    avail_days_per_wk=5,
                    min_wkly=3,
                    max_wkly=5,
                    target_2wk=8,
                    target_w1=4,
                    target_w2=4,
                    hard_min_wkly=2,
                ),
                DriverProfileORM(
                    name="Blair",
                    shift_type="Afternoon",
                    status="Active",
                    avail_days_per_wk=5,
                    min_wkly=3,
                    max_wkly=5,
                    target_2wk=8,
                    target_w1=4,
                    target_w2=4,
                    hard_min_wkly=2,
                ),
                CycleDateConfigORM(
                    id=1, week1_start=date(2026, 12, 1), cycle_length_days=14
                ),
                ActiveScheduleMetadataORM(
                    id=PRIMARY_ACTIVE_META_ID,
                    status="OPTIMAL",
                    grid_lookup_serialized={
                        # Grid-only call-out inside `win` (2026-12-03)
                        "2|V1|Morning": _format_called_out_cell("Alex"),
                        # Grid-only call-out overridden by excused DB row (2026-12-04)
                        "3|V1|Morning": _format_called_out_cell("Alex"),
                    },
                    driver_lookup_serialized={},
                ),
                ActiveScheduleMetadataORM(
                    id=STACKED_BLOCKS_META_ID,
                    status="STACKED_BLOCKS (1)",
                    grid_lookup_serialized={
                        PAYLOAD_JSON_KEY: json.dumps(
                            {
                                "blocks": [
                                    {
                                        "block_id": "2026-08-03",
                                        "cycle_dates": {
                                            "week1_start": "2026-08-03",
                                            "cycle_length_days": 14,
                                        },
                                        "grid_lookup_serialized": {
                                            # Outside-window grid-only call-outs (2026-08-10)
                                            "7|V2|Morning": _format_called_out_cell(
                                                "Alex"
                                            ),
                                            "7|V3|Afternoon": _format_called_out_cell(
                                                "Blair"
                                            ),
                                        },
                                    }
                                ]
                            }
                        )
                    },
                    driver_lookup_serialized={},
                ),
            ]
        )
        co_dec01 = CallOutRecordORM(
            week_of="2026-12-01",
            day_idx=0,
            day_label="Tue 1st",
            calendar_date="2026-12-01",
            vehicle="V1",
            shift="Morning",
            driver="Alex",
            is_excused=False,
            incident_category="unexcused_callout",
            notes="DB call-out",
            created_at=co_dec01_ts,
        )
        co_dec04 = CallOutRecordORM(
            week_of="2026-12-01",
            day_idx=3,
            day_label="Fri 4th",
            calendar_date="2026-12-04",
            vehicle="V1",
            shift="Morning",
            driver="Alex",
            is_excused=True,
            incident_category="excused_sick",
            notes="Excused override over grid cell",
            created_at=co_dec04_ts,
        )
        td_dec02 = TardinessRecordORM(
            week_of="2026-12-01",
            day_idx=1,
            day_label="Wed 2nd",
            calendar_date="2026-12-02",
            vehicle="V1",
            shift="Morning",
            driver="Alex",
            is_excused=False,
            incident_category="unexcused_tardy",
            minutes_late=11,
            notes="DB tardy",
            created_at=td_dec02_ts,
        )
        db.add_all([co_dec01, co_dec04, td_dec02])
        await db.commit()
        co_dec01_id = int(co_dec01.id)
        co_dec04_id = int(co_dec04.id)
        td_dec02_id = int(td_dec02.id)

    # 1. Fail-closed RBAC on `window=None` before any SQL
    executed_sql: list[str] = []

    def _track_sql(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _params: Any,
        _context: Any,
        _executemany: Any,
    ) -> None:
        executed_sql.append(statement)

    event.listen(async_db_engine.sync_engine, "before_cursor_execute", _track_sql)
    try:
        for denied_ctx in (None, _UNAUTH, _DRV_NO_PIN, _DRV_PIN):
            with pytest.raises(AuthorizationError):
                await list_unified_incidents_and_exceptions(
                    window=None,
                    driver_key=None,
                    auth_context=denied_ctx,
                    session_factory=factory,
                )
    finally:
        event.remove(async_db_engine.sync_engine, "before_cursor_execute", _track_sql)
    assert executed_sql == []

    # 2. Query all 4 branches
    win_unfiltered = await list_unified_incidents_and_exceptions(
        window=win, driver_key=None, auth_context=_MGR, session_factory=factory
    )
    win_alex = await list_unified_incidents_and_exceptions(
        window=win,
        driver_key="scheduler:alex",
        auth_context=_MGR,
        session_factory=factory,
    )
    all_unfiltered = await list_unified_incidents_and_exceptions(
        window=None, driver_key=None, auth_context=_MGR, session_factory=factory
    )
    all_alex = await list_unified_incidents_and_exceptions(
        window=None,
        driver_key="scheduler:alex",
        auth_context=_MGR,
        session_factory=factory,
    )

    # 3. Exact parity between `window`-only branch and `window + driver` branch (including timestamps!)
    assert win_unfiltered == win_alex

    # Verify timestamps populated identically across ALL 4 views
    for label, view in (
        ("win_unfiltered", win_unfiltered),
        ("win_alex", win_alex),
        ("all_unfiltered", all_unfiltered),
        ("all_alex", all_alex),
    ):
        by_key = {
            (u.source_kind, u.driver_identity.canonical_key, u.shift_date): u
            for u in view
        }
        co1 = by_key[("callout", "scheduler:alex", date(2026, 12, 1))]
        assert co1.record_id == co_dec01_id, label
        assert co1.created_at_utc == co_dec01_ts, label
        assert co1.updated_at_utc == co_dec01_ts, label

        co4 = by_key[("callout", "scheduler:alex", date(2026, 12, 4))]
        assert co4.record_id == co_dec04_id, label
        assert co4.is_excused is True, label
        assert co4.created_at_utc == co_dec04_ts, label
        assert co4.updated_at_utc == co_dec04_ts, label

        td2 = by_key[("tardiness", "scheduler:alex", date(2026, 12, 2))]
        assert td2.record_id == td_dec02_id, label
        assert td2.created_at_utc == td_dec02_ts, label
        assert td2.updated_at_utc == td_dec02_ts, label

        # Grid-only Dec 3 call-out present in every view
        co3 = by_key[("callout", "scheduler:alex", date(2026, 12, 3))]
        assert co3.record_id is None, label
        assert co3.is_excused is False, label
        assert co3.scheduled_vehicle_id == "V1", label
        assert co3.scheduled_shift_key == "Morning", label

    # 4. `"All History"` (`window=None`) includes off-window grid-only call-outs too
    all_unfiltered_keys = {
        (u.source_kind, u.driver_identity.canonical_key, u.shift_date)
        for u in all_unfiltered
    }
    assert ("callout", "scheduler:alex", date(2026, 8, 10)) in all_unfiltered_keys
    assert ("callout", "scheduler:blair", date(2026, 8, 10)) in all_unfiltered_keys

    all_alex_keys = {
        (u.source_kind, u.driver_identity.canonical_key, u.shift_date) for u in all_alex
    }
    assert ("callout", "scheduler:alex", date(2026, 8, 10)) in all_alex_keys
    assert ("callout", "scheduler:blair", date(2026, 8, 10)) not in all_alex_keys
