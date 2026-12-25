"""Async SQLite integration tests for unified scorecard ranking evaluation loaders (Row 22a)."""

from __future__ import annotations

import ast
import asyncio
import concurrent.futures
import json
import threading
from collections.abc import AsyncGenerator
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
import streamlit as st
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import OperationalError, SQLAlchemyError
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
    ActiveScheduleMetadataORM,
    AssignmentRecordORM,
    Base,
    CallOutRecordORM,
    CycleDateConfigORM,
    DriverCoachingRecordORM,
    DriverProfileORM,
    DriverRankingValueORM,
    DriverRankOverrideORM,
    HistoricalCycleRecordORM,
    HistoricalDriverStatORM,
    HistoricalGridCellORM,
    PerformanceArchivedDriverORM,
    PerformanceExceptionORM,
    PerformanceReviewSnapshotORM,
    RankingMetricDefinitionORM,
    RankingPolicyConfigORM,
    SamsaraDriverMappingORM,
    SamsaraDriverSummaryORM,
    SamsaraImportBatchORM,
    SamsaraShiftRecordORM,
    SwapRequest,
    TardinessRecordORM,
)
from src.models import DriverProfile
from src.performance_engine import compute_covered_row_fingerprint
from src.performance_models import (
    CanonicalDriverIdentity,
    DateWindow,
    PerformanceExceptionCategory,
    SamsaraShiftRecordDTO,
    SpeedingProvenance,
    SummaryValidationResult,
)
from src.performance_store import load_scorecard_ranking_inputs_in_session
from src.ranking_engine import (
    BUILTIN_METRIC_ON_TIME,
    DIRECTION_HIGHER_IS_BETTER,
    NEUTRAL_NORMALIZED_SCORE,
    NORM_MODE_PERCENT_0_100,
    SCORECARD_METRIC_CREDITED_DRIVE,
    SCORECARD_METRIC_ON_TIME,
    SCORECARD_METRIC_POOLED_SPEEDING,
    SCORECARD_METRIC_SHORT_SHIFT_RATE,
    SCORECARD_METRIC_TARGET_ATTAINMENT,
    RankingPolicyConfig,
    evaluate_driver_rankings,
)
from src.ranking_store import (
    _execute_list_driver_rank_overrides,
    _execute_list_driver_ranking_values,
    _execute_list_ranking_metrics,
    _load_db_attendance_summaries,
    compute_live_ranking_snapshots_db,
    load_rankings_bundle_db,
)
from tests.conftest import AttrDict

REPO_ROOT = Path(__file__).resolve().parent.parent
_MGR = AuthContext.manager("fleet.manager@example.com")
_AS_OF = date(2026, 12, 22)
_WINDOW_START = date(2026, 12, 9)
_LOOKBACK_DAYS = 14

_SCORECARD_TABLE_TOKENS: tuple[str, ...] = (
    "samsara_shift_records",
    "samsara_driver_summaries",
    "samsara_hub_summaries",
    "samsara_import_batches",
    "samsara_driver_mappings",
    "performance_archived_drivers",
    "performance_exceptions",
)

_WRITE_SQL_PREFIXES: tuple[str, ...] = (
    "INSERT",
    "UPDATE",
    "DELETE",
    "REPLACE",
    "CREATE",
    "DROP",
    "ALTER",
)


def _make_driver(
    name: str,
    *,
    shift_type: str = "Morning",
    status: str = "Active",
    min_wkly: int = 3,
    max_wkly: int = 5,
    hard_min_wkly: int = 2,
    avail_days: int = 5,
    is_fill_in: bool = False,
) -> DriverProfile:
    return DriverProfile(
        name=name,
        shift_type=shift_type,
        status=status,
        avail_days_per_wk=avail_days,
        min_wkly=min_wkly,
        max_wkly=max_wkly,
        target_2wk=min_wkly + max_wkly,
        target_w1=min_wkly,
        target_w2=max_wkly,
        available_weekdays=list(range(avail_days)),
        is_fill_in=is_fill_in,
        hard_min_wkly=hard_min_wkly,
    )


def _capture_sql(engine: AsyncEngine) -> tuple[list[str], Any]:
    statements: list[str] = []

    def _listener(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _params: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", _listener)
    return statements, _listener


def _assert_no_write_sql(statements: list[str]) -> None:
    writes = [
        stmt
        for stmt in statements
        if stmt.lstrip().upper().startswith(_WRITE_SQL_PREFIXES)
    ]
    assert writes == [], f"Unexpected write SQL during read-only load: {writes}"


def _assert_no_scorecard_table_sql(statements: list[str]) -> None:
    touched = [
        stmt
        for stmt in statements
        if any(tok in stmt.lower() for tok in _SCORECARD_TABLE_TOKENS)
    ]
    assert touched == [], (
        f"Unexpected scorecard/Samsara table SQL when scorecard mode is OFF: {touched}"
    )


@pytest_asyncio.fixture
async def sqlite_env(
    tmp_path: Path,
) -> AsyncGenerator[tuple[AsyncEngine, async_sessionmaker[AsyncSession]], None]:
    db_file = tmp_path / "scorecard_solve_inputs.sqlite"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        yield engine, factory
    finally:
        await engine.dispose()


async def _seed_rich_scorecard_db(
    factory: async_sessionmaker[AsyncSession],
    *,
    use_scorecard_ranking_inputs: bool,
    driving_target_minutes: int = 360,
    min_performance_shifts: int = 2,
    short_shift_display_minutes: int = 300,
    lookback_days: int = _LOOKBACK_DAYS,
    tardy_weight: float = 0.25,
    scorecard_drive_weight: Decimal = Decimal("40.0000"),
    scorecard_on_time_weight: Decimal = Decimal("25.0000"),
    scorecard_speed_weight: Decimal = Decimal("20.0000"),
    scorecard_target_weight: Decimal = Decimal("10.0000"),
    scorecard_incomplete_weight: Decimal = Decimal("5.0000"),
) -> list[DriverProfile]:
    """Seeds active, inactive, and archived drivers with schedule, attendance, Samsara, CSV 1 bridge, exceptions, and legacy metrics."""
    drivers = [
        _make_driver("Alex", shift_type="Morning", status="Active"),
        _make_driver("Blair", shift_type="Morning", status="Active"),
        _make_driver("Casey", shift_type="Afternoon", status="Active"),
        _make_driver("Devon", shift_type="Morning", status="Inactive"),
    ]
    now_utc = datetime(2026, 12, 22, 18, 0, tzinfo=UTC)

    async with factory() as db:
        # 1. Policy row
        db.add(
            RankingPolicyConfigORM(
                id=1,
                enabled=True,
                tier1_reliability_threshold=95.0,
                tier2_floor_reliability_pct=70.0,
                tardy_weight=tardy_weight,
                lookback_days=lookback_days,
                min_scheduled_shifts_for_tier2=5,
                legacy_review_acknowledged=True,
                use_scorecard_ranking_inputs=use_scorecard_ranking_inputs,
                driving_target_minutes=driving_target_minutes,
                min_performance_shifts=min_performance_shifts,
                morning_shift_start_time=time(5, 45),
                afternoon_shift_start_time=time(14, 45),
                shift_midpoint_cutoff_time=time(11, 45),
                short_shift_display_minutes=short_shift_display_minutes,
                scorecard_drive_weight=scorecard_drive_weight,
                scorecard_on_time_weight=scorecard_on_time_weight,
                scorecard_speed_weight=scorecard_speed_weight,
                scorecard_target_weight=scorecard_target_weight,
                scorecard_incomplete_weight=scorecard_incomplete_weight,
                updated_by="fleet.manager@example.com",
                updated_at=now_utc,
            )
        )

        # 2. Legacy custom metrics & values (intentionally inverted vs scorecard metrics!)
        db.add_all(
            [
                RankingMetricDefinitionORM(
                    metric_key="legacy_quality",
                    display_name="Legacy Quality",
                    is_builtin=False,
                    is_active=True,
                    weight=70.0,
                    direction=DIRECTION_HIGHER_IS_BETTER,
                    normalization_mode=NORM_MODE_PERCENT_0_100,
                    display_order=1,
                ),
                RankingMetricDefinitionORM(
                    metric_key=BUILTIN_METRIC_ON_TIME,
                    display_name="On-Time Arrival %",
                    is_builtin=True,
                    is_active=True,
                    weight=30.0,
                    direction=DIRECTION_HIGHER_IS_BETTER,
                    normalization_mode=NORM_MODE_PERCENT_0_100,
                    display_order=2,
                ),
            ]
        )
        await db.flush()
        db.add_all(
            [
                # In legacy mode, Blair beats Alex heavily (95 vs 20); in scorecard mode Alex beats Blair!
                DriverRankingValueORM(
                    driver_name="Alex",
                    metric_key="legacy_quality",
                    numeric_value=20.0,
                    updated_by="fleet.manager@example.com",
                    updated_at=now_utc,
                ),
                DriverRankingValueORM(
                    driver_name="Blair",
                    metric_key="legacy_quality",
                    numeric_value=95.0,
                    updated_by="fleet.manager@example.com",
                    updated_at=now_utc,
                ),
                DriverRankingValueORM(
                    driver_name="Casey",
                    metric_key="legacy_quality",
                    numeric_value=60.0,
                    updated_by="fleet.manager@example.com",
                    updated_at=now_utc,
                ),
            ]
        )

        # 3. Manual pin on Casey (Afternoon #1) to verify overrides apply identically
        db.add(
            DriverRankOverrideORM(
                driver_name="Casey",
                manual_rank=1,
                override_reason="Afternoon lead pin",
                updated_by="fleet.manager@example.com",
                updated_at=now_utc,
            )
        )

        # 4. Roster & Archived performance-only driver
        for drv in drivers:
            db.add(DriverProfileORM(name=drv.name, shift_type=drv.shift_type))
        archived = PerformanceArchivedDriverORM(
            display_label="Former Driver",
            normalized_label="former driver",
            samsara_driver_id="EXT-ARCH-99",
            created_by="fleet.manager@example.com",
            created_at=now_utc,
        )
        db.add(archived)
        await db.flush()
        arch_key = f"archived:{archived.id}"

        # 5. Primary active schedule block (2026-12-09 .. 2026-12-22) with 6 scheduled shifts per driver
        db.add(
            CycleDateConfigORM(
                id=1,
                week1_start=_WINDOW_START,
                cycle_length_days=_LOOKBACK_DAYS,
            )
        )
        db.add(
            ActiveScheduleMetadataORM(
                id=PRIMARY_ACTIVE_META_ID,
                status="OPTIMAL",
                grid_lookup_serialized={},
                driver_lookup_serialized={},
            )
        )
        for day_idx in range(6):
            cal_iso = (_WINDOW_START + timedelta(days=day_idx)).isoformat()
            week_num = 1 if day_idx < 7 else 2
            day_label = f"Day {day_idx + 1}"
            db.add(
                AssignmentRecordORM(
                    day_idx=day_idx,
                    week_num=week_num,
                    day_label=day_label,
                    calendar_date=cal_iso,
                    vehicle="V1",
                    shift="Morning",
                    driver="Alex",
                )
            )
            db.add(
                AssignmentRecordORM(
                    day_idx=day_idx,
                    week_num=week_num,
                    day_label=day_label,
                    calendar_date=cal_iso,
                    vehicle="V2",
                    shift="Morning",
                    driver="Blair",
                )
            )
            db.add(
                AssignmentRecordORM(
                    day_idx=day_idx,
                    week_num=week_num,
                    day_label=day_label,
                    calendar_date=cal_iso,
                    vehicle="V3",
                    shift="Afternoon",
                    driver="Casey",
                )
            )
            db.add(
                AssignmentRecordORM(
                    day_idx=day_idx,
                    week_num=week_num,
                    day_label=day_label,
                    calendar_date=cal_iso,
                    vehicle="V4",
                    shift="Morning",
                    driver="Devon",
                )
            )

        # 6. Verified attendance: Blair has 1 unexcused tardy & 1 excused callout; Alex has 1 tardy excused via PerformanceException
        db.add_all(
            [
                CallOutRecordORM(
                    week_of=_WINDOW_START.isoformat(),
                    day_idx=1,
                    day_label="Day 2",
                    driver="Blair",
                    calendar_date=(_WINDOW_START + timedelta(days=1)).isoformat(),
                    vehicle="V2",
                    shift="Morning",
                    notes="Medical note",
                    is_excused=True,
                    incident_category="excused_sick",
                    created_at=now_utc,
                ),
                TardinessRecordORM(
                    week_of=_WINDOW_START.isoformat(),
                    day_idx=2,
                    day_label="Day 3",
                    driver="Blair",
                    calendar_date=(_WINDOW_START + timedelta(days=2)).isoformat(),
                    vehicle="V2",
                    shift="Morning",
                    notes="Traffic",
                    is_excused=False,
                    incident_category="unexcused_tardy",
                    minutes_late=12,
                    created_at=now_utc,
                ),
                TardinessRecordORM(
                    week_of=_WINDOW_START.isoformat(),
                    day_idx=3,
                    day_label="Day 4",
                    driver="Alex",
                    calendar_date=(_WINDOW_START + timedelta(days=3)).isoformat(),
                    vehicle="V1",
                    shift="Morning",
                    notes="Gate delay",
                    is_excused=False,
                    incident_category="unexcused_tardy",
                    minutes_late=6,
                    created_at=now_utc,
                ),
            ]
        )

        # 7. Committed Samsara import batch
        batch = SamsaraImportBatchORM(
            status="committed",
            window_start_date=_WINDOW_START,
            window_end_date=_AS_OF,
            source_basenames_json=["summary.csv", "shifts.csv"],
            file_sha256_hashes_json={
                "summary.csv": "sha-summary-22a",
                "shifts.csv": "sha-shifts-22a",
            },
            content_set_digest="digest-22a-001",
            preview_digest="preview-22a-001",
            inserted_shift_count=9,
            updated_shift_count=0,
            unchanged_shift_count=0,
            skipped_shift_count=0,
            actor="fleet.manager@example.com",
            created_at=now_utc,
            committed_at=now_utc,
            version=1,
        )
        db.add(batch)
        await db.flush()

        # 8. Samsara shifts:
        # - Alex: 3 shifts (380m, 360m, and 180m excluded via PerformanceException) with exact speeding (0.20%)
        # - Blair: 2 shifts (330m, 270m — short shift under 300m) with missing speed_tracked_seconds -> CSV 1 bridge (2.50%)
        # - Casey: 2 shifts (360m, 370m) with exact speeding (1.00%)
        # - Devon (Inactive): 2 extreme outlier shifts (0.00% / 99.00%) — must NEVER enter active fleet_minmax!
        # - Archived Former Driver: 2 extreme outlier shifts (99.00% speeding) — must NEVER enter active fleet_minmax!
        alex_exc_shift = SamsaraShiftRecordORM(
            canonical_driver_key="scheduler:alex",
            shift_date=date(2026, 12, 13),
            driving_seconds=180 * 60,
            break_seconds=30 * 60,
            speeding_seconds=0,
            on_duty_seconds=240 * 60,
            speed_tracked_seconds=180 * 60,
            duty_record_incomplete=False,
            quality_codes_json=[],
            samsara_shift_id="SH-ALEX-3",
            natural_shift_key="nat:alex:2026-12-13:1",
            source_import_batch_id=batch.id,
            last_updated_batch_id=batch.id,
            version=1,
        )
        blair_s1 = SamsaraShiftRecordORM(
            canonical_driver_key="scheduler:blair",
            shift_date=date(2026, 12, 10),
            driving_seconds=330 * 60,
            break_seconds=30 * 60,
            speeding_seconds=0,
            on_duty_seconds=420 * 60,
            speed_tracked_seconds=None,
            duty_record_incomplete=False,
            quality_codes_json=[],
            samsara_shift_id="SH-BLAIR-1",
            natural_shift_key="nat:blair:2026-12-10:1",
            source_import_batch_id=batch.id,
            last_updated_batch_id=batch.id,
            version=1,
        )
        blair_s2 = SamsaraShiftRecordORM(
            canonical_driver_key="scheduler:blair",
            shift_date=date(2026, 12, 12),
            driving_seconds=270 * 60,
            break_seconds=30 * 60,
            speeding_seconds=0,
            on_duty_seconds=360 * 60,
            speed_tracked_seconds=None,
            duty_record_incomplete=False,
            quality_codes_json=[],
            samsara_shift_id="SH-BLAIR-2",
            natural_shift_key="nat:blair:2026-12-12:1",
            source_import_batch_id=batch.id,
            last_updated_batch_id=batch.id,
            version=1,
        )
        shift_rows = [
            SamsaraShiftRecordORM(
                canonical_driver_key="scheduler:alex",
                shift_date=date(2026, 12, 10),
                driving_seconds=380 * 60,
                break_seconds=30 * 60,
                speeding_seconds=45,
                on_duty_seconds=450 * 60,
                speed_tracked_seconds=22500,
                duty_record_incomplete=False,
                quality_codes_json=[],
                samsara_shift_id="SH-ALEX-1",
                natural_shift_key="nat:alex:2026-12-10:1",
                source_import_batch_id=batch.id,
                last_updated_batch_id=batch.id,
                version=1,
            ),
            SamsaraShiftRecordORM(
                canonical_driver_key="scheduler:alex",
                shift_date=date(2026, 12, 11),
                driving_seconds=360 * 60,
                break_seconds=30 * 60,
                speeding_seconds=45,
                on_duty_seconds=430 * 60,
                speed_tracked_seconds=22500,
                duty_record_incomplete=False,
                quality_codes_json=[],
                samsara_shift_id="SH-ALEX-2",
                natural_shift_key="nat:alex:2026-12-11:1",
                source_import_batch_id=batch.id,
                last_updated_batch_id=batch.id,
                version=1,
            ),
            alex_exc_shift,
            blair_s1,
            blair_s2,
            SamsaraShiftRecordORM(
                canonical_driver_key="scheduler:casey",
                shift_date=date(2026, 12, 10),
                driving_seconds=360 * 60,
                break_seconds=30 * 60,
                speeding_seconds=200,
                on_duty_seconds=440 * 60,
                speed_tracked_seconds=20000,
                duty_record_incomplete=False,
                quality_codes_json=[],
                samsara_shift_id="SH-CASEY-1",
                natural_shift_key="nat:casey:2026-12-10:1",
                source_import_batch_id=batch.id,
                last_updated_batch_id=batch.id,
                version=1,
            ),
            SamsaraShiftRecordORM(
                canonical_driver_key="scheduler:casey",
                shift_date=date(2026, 12, 11),
                driving_seconds=370 * 60,
                break_seconds=30 * 60,
                speeding_seconds=200,
                on_duty_seconds=450 * 60,
                speed_tracked_seconds=20000,
                duty_record_incomplete=False,
                quality_codes_json=[],
                samsara_shift_id="SH-CASEY-2",
                natural_shift_key="nat:casey:2026-12-11:1",
                source_import_batch_id=batch.id,
                last_updated_batch_id=batch.id,
                version=1,
            ),
            SamsaraShiftRecordORM(
                canonical_driver_key="scheduler:devon",
                shift_date=date(2026, 12, 10),
                driving_seconds=420 * 60,
                break_seconds=30 * 60,
                speeding_seconds=19800,
                on_duty_seconds=480 * 60,
                speed_tracked_seconds=20000,
                duty_record_incomplete=False,
                quality_codes_json=[],
                samsara_shift_id="SH-DEVON-1",
                natural_shift_key="nat:devon:2026-12-10:1",
                source_import_batch_id=batch.id,
                last_updated_batch_id=batch.id,
                version=1,
            ),
            SamsaraShiftRecordORM(
                canonical_driver_key="scheduler:devon",
                shift_date=date(2026, 12, 11),
                driving_seconds=420 * 60,
                break_seconds=30 * 60,
                speeding_seconds=19800,
                on_duty_seconds=480 * 60,
                speed_tracked_seconds=20000,
                duty_record_incomplete=False,
                quality_codes_json=[],
                samsara_shift_id="SH-DEVON-2",
                natural_shift_key="nat:devon:2026-12-11:1",
                source_import_batch_id=batch.id,
                last_updated_batch_id=batch.id,
                version=1,
            ),
            SamsaraShiftRecordORM(
                canonical_driver_key=arch_key,
                shift_date=date(2026, 12, 10),
                driving_seconds=400 * 60,
                break_seconds=30 * 60,
                speeding_seconds=19800,
                on_duty_seconds=460 * 60,
                speed_tracked_seconds=20000,
                duty_record_incomplete=False,
                quality_codes_json=[],
                samsara_shift_id="SH-ARCH-1",
                natural_shift_key="nat:arch:2026-12-10:1",
                source_import_batch_id=batch.id,
                last_updated_batch_id=batch.id,
                version=1,
            ),
            SamsaraShiftRecordORM(
                canonical_driver_key=arch_key,
                shift_date=date(2026, 12, 11),
                driving_seconds=400 * 60,
                break_seconds=30 * 60,
                speeding_seconds=19800,
                on_duty_seconds=460 * 60,
                speed_tracked_seconds=20000,
                duty_record_incomplete=False,
                quality_codes_json=[],
                samsara_shift_id="SH-ARCH-2",
                natural_shift_key="nat:arch:2026-12-11:1",
                source_import_batch_id=batch.id,
                last_updated_batch_id=batch.id,
                version=1,
            ),
        ]
        db.add_all(shift_rows)
        await db.flush()

        # 9. Validated CSV 1 driver summary bridge for Blair covering exact window [_WINDOW_START, _AS_OF]
        blair_ident = CanonicalDriverIdentity.for_scheduler("Blair")
        blair_dtos = [
            SamsaraShiftRecordDTO(
                shift_record_id=int(blair_s1.id),
                driver_identity=blair_ident,
                shift_date=blair_s1.shift_date,
                driving_seconds=int(blair_s1.driving_seconds),
                break_seconds=int(blair_s1.break_seconds),
                speeding_seconds=int(blair_s1.speeding_seconds),
                on_duty_seconds=int(blair_s1.on_duty_seconds or 0),
                speed_tracked_seconds=None,
                natural_shift_key=blair_s1.natural_shift_key,
                samsara_shift_id=blair_s1.samsara_shift_id,
                source_import_batch_id=int(batch.id),
                last_updated_batch_id=int(batch.id),
            ),
            SamsaraShiftRecordDTO(
                shift_record_id=int(blair_s2.id),
                driver_identity=blair_ident,
                shift_date=blair_s2.shift_date,
                driving_seconds=int(blair_s2.driving_seconds),
                break_seconds=int(blair_s2.break_seconds),
                speeding_seconds=int(blair_s2.speeding_seconds),
                on_duty_seconds=int(blair_s2.on_duty_seconds or 0),
                speed_tracked_seconds=None,
                natural_shift_key=blair_s2.natural_shift_key,
                samsara_shift_id=blair_s2.samsara_shift_id,
                source_import_batch_id=int(batch.id),
                last_updated_batch_id=int(batch.id),
            ),
        ]
        blair_fp = compute_covered_row_fingerprint(
            blair_dtos, DateWindow(_WINDOW_START, _AS_OF)
        )
        db.add(
            SamsaraDriverSummaryORM(
                batch_id=batch.id,
                source_identity_key="blair",
                source_driver_name="Blair",
                resolved_driver_key="scheduler:blair",
                driver_status="Active",
                window_start_date=_WINDOW_START,
                window_end_date=_AS_OF,
                total_shifts_worked=2,
                total_drive_seconds=600 * 60,
                avg_drive_seconds=300 * 60,
                avg_on_duty_seconds=390 * 60,
                avg_break_seconds=30 * 60,
                total_speeding_seconds=None,
                pooled_speeding_pct=Decimal("2.50"),
                speeding_pct_precision=2,
                shifts_gte_6h=0,
                pct_meeting_6h30_target=Decimal("0.00"),
                shifts_lt_6h=2,
                shifts_lt_4h=0,
                validation_result=SummaryValidationResult.VALIDATED.value,
                covered_row_fingerprint=blair_fp,
                raw_summary_json={},
            )
        )

        # 10. Active performance exceptions for Alex:
        # - Exclude short 180m shift from drive/target/incomplete (vehicle failure)
        # - Exclude Alex's gate-delay tardy from punctuality (management directed)
        db.add_all(
            [
                PerformanceExceptionORM(
                    canonical_driver_key="scheduler:alex",
                    shift_date=date(2026, 12, 13),
                    samsara_shift_record_id=alex_exc_shift.id,
                    logical_shift_key=alex_exc_shift.natural_shift_key,
                    category=PerformanceExceptionCategory.VEHICLE_FAILURE.value,
                    notes="Vehicle failure",
                    is_excused=True,
                    exclude_from_attendance=True,
                    exclude_from_punctuality=False,
                    exclude_from_drive_time=True,
                    exclude_from_target_rate=True,
                    exclude_from_incomplete_rate=True,
                    is_active=True,
                    version=1,
                    created_by="fleet.manager@example.com",
                    updated_by="fleet.manager@example.com",
                    created_at=now_utc,
                    updated_at=now_utc,
                ),
                PerformanceExceptionORM(
                    canonical_driver_key="scheduler:alex",
                    shift_date=_WINDOW_START + timedelta(days=3),
                    schedule_calendar_date=(
                        _WINDOW_START + timedelta(days=3)
                    ).isoformat(),
                    schedule_vehicle="V1",
                    schedule_shift_key="Morning",
                    category=PerformanceExceptionCategory.MANAGEMENT_DIRECTED.value,
                    notes="Gate delay excused",
                    is_excused=True,
                    exclude_from_attendance=False,
                    exclude_from_punctuality=True,
                    exclude_from_drive_time=False,
                    exclude_from_target_rate=False,
                    exclude_from_incomplete_rate=False,
                    is_active=True,
                    version=1,
                    created_by="fleet.manager@example.com",
                    updated_by="fleet.manager@example.com",
                    created_at=now_utc,
                    updated_at=now_utc,
                ),
            ]
        )

        await db.commit()
    return drivers


def test_layer_boundaries_no_streamlit_or_reverse_imports() -> None:
    """Enforces zero streamlit/session_state/run_async in ranking_store & performance_store, and zero reverse imports."""
    for rel_path in ("src/ranking_store.py", "src/performance_store.py"):
        source = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported_modules: set[str] = set()
        attr_names: set[str] = set()
        ident_names: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported_modules.add(alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_modules.add(node.module)
                for alias in node.names:
                    ident_names.add(alias.name)
            elif isinstance(node, ast.Attribute):
                attr_names.add(node.attr)
            elif isinstance(node, ast.Name):
                ident_names.add(node.id)

        imported_roots = {m.split(".")[0] for m in imported_modules}
        assert "streamlit" not in imported_roots, f"streamlit imported in {rel_path}"
        assert "session_state" not in attr_names, f"session_state used in {rel_path}"
        assert "run_async" not in ident_names, f"run_async used in {rel_path}"
        assert "run_async" not in attr_names, f"run_async attr used in {rel_path}"

        if rel_path == "src/performance_store.py":
            ranking_imports = [
                m
                for m in imported_modules
                if "ranking_" in m or m.endswith((".ranking_store", ".ranking_engine"))
            ]
            assert ranking_imports == [], (
                f"Reverse ranking import forbidden in performance_store.py: {ranking_imports}"
            )


@pytest.mark.asyncio
async def test_scorecard_mode_on_bundle_and_live_exact_parity_with_custom_policy_exceptions_and_bridge(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """Both loaders evaluate identical scorecard snapshots with custom policy, exceptions, CSV 1 bridge, and active-only filtering."""
    engine, factory = sqlite_env
    drivers = await _seed_rich_scorecard_db(factory, use_scorecard_ranking_inputs=True)

    statements, listener = _capture_sql(engine)
    try:
        statements.clear()
        (
            bundle_policy,
            bundle_metrics,
            bundle_custom,
            bundle_overrides,
            bundle_attendance,
            bundle_snaps,
        ) = await load_rankings_bundle_db(
            drivers,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            seed_defaults=False,
            session_factory=factory,
        )
        _assert_no_write_sql(statements)

        statements.clear()
        live_snaps = await compute_live_ranking_snapshots_db(
            None,
            drivers,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            session_factory=factory,
        )
        _assert_no_write_sql(statements)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", listener)

    # 1. Exact snapshot parity between bundle loader and live solver loader
    assert bundle_snaps == live_snaps
    assert set(bundle_snaps.keys()) == {"Alex", "Blair", "Casey"}
    assert "Devon" not in bundle_snaps
    assert "Former Driver" not in bundle_snaps

    # 2. Scorecard inputs actually evaluated (Alex beats Blair despite inverted legacy_quality values!)
    alex = bundle_snaps["Alex"]
    blair = bundle_snaps["Blair"]
    casey = bundle_snaps["Casey"]

    assert alex.is_insufficient_data is False
    assert blair.is_insufficient_data is False
    assert casey.is_insufficient_data is False

    # Alex's 180m shift was excluded by Vehicle Breakdown exception -> 2 shifts of 380m (capped to 360m) & 360m => 100.0% credited drive!
    assert alex.raw_metric_values[SCORECARD_METRIC_CREDITED_DRIVE] == pytest.approx(
        100.0, abs=1e-4
    )
    assert alex.raw_metric_values[SCORECARD_METRIC_TARGET_ATTAINMENT] == pytest.approx(
        100.0, abs=1e-4
    )
    assert alex.raw_metric_values[SCORECARD_METRIC_SHORT_SHIFT_RATE] == pytest.approx(
        0.0, abs=1e-4
    )
    # Alex's tardy was excluded from punctuality by Dispatch Hold exception => 100.0% on-time in Stage 2!
    assert alex.raw_metric_values[SCORECARD_METRIC_ON_TIME] == pytest.approx(
        100.0, abs=1e-4
    )

    # Blair: 330m & 270m vs target 360m => credited avg = 300/360 = 83.3333%; 1/2 shifts < 300m => 50% short shift rate
    assert blair.raw_metric_values[SCORECARD_METRIC_CREDITED_DRIVE] == pytest.approx(
        83.3333, abs=1e-3
    )
    assert blair.raw_metric_values[SCORECARD_METRIC_SHORT_SHIFT_RATE] == pytest.approx(
        50.0, abs=1e-4
    )
    # Blair's speeding comes from validated CSV 1 bridge (2.50%); Alex is 0.20% (exact); Casey is 1.00% (exact)
    blair_speed_contrib = next(
        c
        for c in blair.metric_contributions
        if c.metric_key == SCORECARD_METRIC_POOLED_SPEEDING
    )
    assert (
        blair_speed_contrib.provenance == SpeedingProvenance.VALIDATED_CSV1_BRIDGE.value
    )
    assert blair_speed_contrib.raw_value == pytest.approx(2.5, abs=1e-4)
    # Active-only fleet_minmax bounds are [0.20%, 2.50%] (NOT skewed by inactive Devon / archived 99%!)
    assert alex.normalized_metric_scores[
        SCORECARD_METRIC_POOLED_SPEEDING
    ] == pytest.approx(100.0, abs=1e-4)
    assert blair.normalized_metric_scores[
        SCORECARD_METRIC_POOLED_SPEEDING
    ] == pytest.approx(0.0, abs=1e-4)
    assert alex.composite_score > blair.composite_score
    assert alex.final_shift_rank == 1
    assert blair.final_shift_rank == 2
    assert casey.is_manually_overridden is True
    assert casey.final_shift_rank == 1

    # 3. Direct same-session adapter + caller-owned AsyncSession calls match BOTH loaders identically
    async with factory() as db:
        _, _, _, _, _, same_sess_bundle_snaps = await load_rankings_bundle_db(
            drivers,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            seed_defaults=False,
            session=db,
        )
        same_sess_live_snaps = await compute_live_ranking_snapshots_db(
            db,
            drivers,
            auth_context=_MGR,
            as_of_date=_AS_OF,
        )
        _, direct_inputs = await load_scorecard_ranking_inputs_in_session(
            db,
            drivers=drivers,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            lookback_days=bundle_policy.lookback_days,
            policy_override=bundle_policy.to_performance_policy(),
            tardy_weight_override=bundle_policy.tardy_weight,
        )
    assert same_sess_bundle_snaps == same_sess_live_snaps == bundle_snaps == live_snaps
    assert set(direct_inputs.keys()) == {"Alex", "Blair", "Casey"}
    direct_snaps = evaluate_driver_rankings(
        drivers,
        policy=bundle_policy,
        metrics=bundle_metrics,
        attendance_by_driver=bundle_attendance,
        custom_values=bundle_custom,
        overrides=bundle_overrides,
        scorecard_inputs=direct_inputs,
    )
    assert direct_snaps == bundle_snaps == live_snaps


@pytest.mark.asyncio
async def test_scorecard_mode_off_preserves_legacy_parity_and_zero_samsara_queries(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """When scorecard mode is OFF with rich Samsara rows present, both loaders match legacy exactly with ZERO Samsara SQL."""
    engine, factory = sqlite_env
    drivers = await _seed_rich_scorecard_db(factory, use_scorecard_ranking_inputs=False)

    statements, listener = _capture_sql(engine)
    try:
        statements.clear()
        (
            bundle_policy,
            bundle_metrics,
            bundle_custom,
            bundle_overrides,
            bundle_attendance,
            bundle_snaps,
        ) = await load_rankings_bundle_db(
            drivers,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            seed_defaults=False,
            session_factory=factory,
        )
        _assert_no_write_sql(statements)
        _assert_no_scorecard_table_sql(statements)

        statements.clear()
        live_snaps = await compute_live_ranking_snapshots_db(
            None,
            drivers,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            session_factory=factory,
        )
        _assert_no_write_sql(statements)
        _assert_no_scorecard_table_sql(statements)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", listener)

    assert bundle_policy.use_scorecard_ranking_inputs is False
    assert bundle_snaps == live_snaps

    direct_legacy = evaluate_driver_rankings(
        drivers,
        policy=bundle_policy,
        metrics=bundle_metrics,
        attendance_by_driver=bundle_attendance,
        custom_values=bundle_custom,
        overrides=bundle_overrides,
        scorecard_inputs=None,
    )
    assert direct_legacy == bundle_snaps == live_snaps
    # In legacy mode, Blair beats Alex (legacy_quality 95 vs 20)
    assert bundle_snaps["Blair"].composite_score > bundle_snaps["Alex"].composite_score
    assert "legacy_quality" in bundle_snaps["Alex"].raw_metric_values
    assert SCORECARD_METRIC_CREDITED_DRIVE not in bundle_snaps["Alex"].raw_metric_values


@pytest.mark.asyncio
async def test_empty_unseeded_db_read_only_defaults_parity_and_zero_writes(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """On a fresh unseeded DB, both loaders return identical read-only defaults with zero writes and zero Samsara SQL."""
    engine, factory = sqlite_env
    drivers = [
        _make_driver("Alex", shift_type="Morning"),
        _make_driver("Blair", shift_type="Morning"),
    ]

    statements, listener = _capture_sql(engine)
    try:
        statements.clear()
        bundle_policy, _, _, _, _, bundle_snaps = await load_rankings_bundle_db(
            drivers,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            seed_defaults=False,
            session_factory=factory,
        )
        _assert_no_write_sql(statements)
        _assert_no_scorecard_table_sql(statements)

        statements.clear()
        live_snaps = await compute_live_ranking_snapshots_db(
            None,
            drivers,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            session_factory=factory,
        )
        _assert_no_write_sql(statements)
        _assert_no_scorecard_table_sql(statements)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", listener)

    assert bundle_policy == RankingPolicyConfig()
    assert bundle_policy.use_scorecard_ranking_inputs is False
    assert bundle_snaps == live_snaps
    assert set(bundle_snaps.keys()) == {"Alex", "Blair"}

    async with factory() as db:
        policy_count = (
            await db.execute(select(func.count(RankingPolicyConfigORM.id)))
        ).scalar_one()
        metric_count = (
            await db.execute(select(func.count(RankingMetricDefinitionORM.metric_key)))
        ).scalar_one()
    assert policy_count == 0
    assert metric_count == 0


@pytest.mark.asyncio
async def test_live_loader_explicit_policy_override_propagates_to_scorecard_adapter(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """Explicit `policy_override` on `compute_live_ranking_snapshots_db` flows into `load_scorecard_ranking_inputs_in_session` without mutating DB."""
    engine, factory = sqlite_env
    # Persisted DB row is OFF with driving_target_minutes=390, min_performance_shifts=5
    drivers = await _seed_rich_scorecard_db(
        factory,
        use_scorecard_ranking_inputs=False,
        driving_target_minutes=390,
        min_performance_shifts=5,
        short_shift_display_minutes=360,
        lookback_days=60,
        tardy_weight=0.5,
    )

    override_low_target = RankingPolicyConfig(
        use_scorecard_ranking_inputs=True,
        driving_target_minutes=330,
        min_performance_shifts=1,
        short_shift_display_minutes=300,
        lookback_days=_LOOKBACK_DAYS,
        tardy_weight=0.25,
        scorecard_drive_weight=Decimal("50.0000"),
        scorecard_on_time_weight=Decimal("20.0000"),
        scorecard_speed_weight=Decimal("15.0000"),
        scorecard_target_weight=Decimal("10.0000"),
        scorecard_incomplete_weight=Decimal("5.0000"),
    )
    override_high_min_shifts = replace(
        override_low_target,
        driving_target_minutes=450,
        min_performance_shifts=10,
    )

    statements, listener = _capture_sql(engine)
    try:
        statements.clear()
        snaps_low = await compute_live_ranking_snapshots_db(
            None,
            drivers,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            policy_override=override_low_target,
            session_factory=factory,
        )
        _assert_no_write_sql(statements)

        statements.clear()
        snaps_high_gate = await compute_live_ranking_snapshots_db(
            None,
            drivers,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            policy_override=override_high_min_shifts,
            session_factory=factory,
        )
        _assert_no_write_sql(statements)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", listener)

    # Compare both overrides against direct adapter + evaluate_driver_rankings
    for override_cfg, actual_snaps in (
        (override_low_target, snaps_low),
        (override_high_min_shifts, snaps_high_gate),
    ):
        async with factory() as db:
            metrics = await _execute_list_ranking_metrics(
                db, auth_context=_MGR, seed_defaults=False
            )
            custom_values = await _execute_list_driver_ranking_values(
                db, auth_context=_MGR
            )
            overrides = await _execute_list_driver_rank_overrides(db, auth_context=_MGR)
            attendance = await _load_db_attendance_summaries(
                db,
                lookback_days=override_cfg.lookback_days,
                as_of_date=_AS_OF,
                auth_context=_MGR,
            )
            _, sc_inputs = await load_scorecard_ranking_inputs_in_session(
                db,
                drivers=drivers,
                auth_context=_MGR,
                as_of_date=_AS_OF,
                lookback_days=override_cfg.lookback_days,
                policy_override=override_cfg.to_performance_policy(),
                tardy_weight_override=override_cfg.tardy_weight,
            )
        expected_snaps = evaluate_driver_rankings(
            drivers,
            policy=override_cfg,
            metrics=metrics,
            attendance_by_driver=attendance,
            custom_values=custom_values,
            overrides=overrides,
            scorecard_inputs=sc_inputs,
        )
        assert actual_snaps == expected_snaps

    # Verify policy_override genuinely changed evaluation outcomes:
    # - With driving_target_minutes=330 & min_performance_shifts=1, Blair's 330m & 270m => 300/330 = 90.9091%
    assert snaps_low["Blair"].raw_metric_values[
        SCORECARD_METRIC_CREDITED_DRIVE
    ] == pytest.approx(90.9091, abs=1e-3)
    assert snaps_low["Blair"].is_insufficient_data is False

    # - With min_performance_shifts=10, all drivers fail sample gate => neutral 50.0 & is_insufficient_data=True
    for drv_name in ("Alex", "Blair", "Casey"):
        assert snaps_high_gate[drv_name].is_insufficient_data is True
        assert snaps_high_gate[drv_name].composite_score == NEUTRAL_NORMALIZED_SCORE

    # Persisted DB row remains untouched (use_scorecard_ranking_inputs=False, driving_target_minutes=390)
    async with factory() as db:
        row = await db.get(RankingPolicyConfigORM, 1)
        assert row is not None
        assert row.use_scorecard_ranking_inputs is False
        assert row.driving_target_minutes == 390
        assert row.min_performance_shifts == 5


@pytest.mark.asyncio
async def test_single_effective_as_of_resolution_prevents_midnight_date_split(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When `as_of_date=None`, `get_hub_today()` is resolved ONCE per session for both Stage 1 attendance and Stage 2 scorecards."""
    _, factory = sqlite_env
    drivers = await _seed_rich_scorecard_db(factory, use_scorecard_ranking_inputs=True)

    baseline_live = await compute_live_ranking_snapshots_db(
        None,
        drivers,
        auth_context=_MGR,
        as_of_date=_AS_OF,
        session_factory=factory,
    )

    def _forbid_perf_store_clock() -> date:
        raise AssertionError(
            "performance_store.get_hub_today must not be called when as_of_date is passed"
        )

    monkeypatch.setattr("src.performance_store.get_hub_today", _forbid_perf_store_clock)

    # 1. Bundle loader with rolling clock: 1st call returns _AS_OF, 2nd call would return next day
    bundle_calls: list[int] = []

    def _rolling_bundle_clock() -> date:
        bundle_calls.append(1)
        return _AS_OF if len(bundle_calls) == 1 else (_AS_OF + timedelta(days=1))

    monkeypatch.setattr("src.ranking_store.get_hub_today", _rolling_bundle_clock)
    _, _, _, _, _, bundle_snaps = await load_rankings_bundle_db(
        drivers,
        auth_context=_MGR,
        as_of_date=None,
        seed_defaults=False,
        session_factory=factory,
    )
    assert len(bundle_calls) == 1
    assert bundle_snaps == baseline_live
    assert bundle_snaps["Alex"].is_insufficient_data is False

    # 2. Live loader with rolling clock: also resolves get_hub_today() exactly once
    live_calls: list[int] = []

    def _rolling_live_clock() -> date:
        live_calls.append(1)
        return _AS_OF if len(live_calls) == 1 else (_AS_OF + timedelta(days=1))

    monkeypatch.setattr("src.ranking_store.get_hub_today", _rolling_live_clock)
    live_snaps = await compute_live_ranking_snapshots_db(
        None,
        drivers,
        auth_context=_MGR,
        as_of_date=None,
        session_factory=factory,
    )
    assert len(live_calls) == 1
    assert live_snaps == baseline_live
    assert live_snaps["Alex"].is_insufficient_data is False


@pytest.mark.asyncio
async def test_scorecard_ranking_adapter_filters_inactive_drivers_and_short_circuits_when_none_active(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """`load_scorecard_ranking_inputs_in_session` strictly excludes inactive DriverProfiles and executes zero Samsara SQL when no active drivers exist."""
    engine, factory = sqlite_env
    drivers = await _seed_rich_scorecard_db(factory, use_scorecard_ranking_inputs=True)
    inactive_only = [d for d in drivers if d.status != "Active"]
    assert len(inactive_only) == 1

    # 1. Mixed roster returns only active drivers
    async with factory() as db:
        _, mixed_inputs = await load_scorecard_ranking_inputs_in_session(
            db,
            drivers=drivers,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            lookback_days=_LOOKBACK_DAYS,
        )
    assert set(mixed_inputs.keys()) == {"Alex", "Blair", "Casey"}
    assert "Devon" not in mixed_inputs

    # 2. Inactive-only roster short-circuits with empty dict and zero Samsara SQL
    statements, listener = _capture_sql(engine)
    try:
        statements.clear()
        async with factory() as db:
            _, empty_inputs = await load_scorecard_ranking_inputs_in_session(
                db,
                drivers=inactive_only,
                auth_context=_MGR,
                as_of_date=_AS_OF,
                lookback_days=_LOOKBACK_DAYS,
                policy_override=RankingPolicyConfig(
                    use_scorecard_ranking_inputs=True
                ).to_performance_policy(),
                tardy_weight_override=0.25,
            )
        _assert_no_write_sql(statements)
        _assert_no_scorecard_table_sql(statements)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", listener)

    assert empty_inputs == {}


@pytest.mark.asyncio
async def test_scorecard_alias_driver_name_resolves_stage1_and_stage2_identically(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """An active DriverProfile using an alias name (e.g. 'Avry' -> 'Avery') resolves Stage 1 and Stage 2 scorecard data identically."""
    _, factory = sqlite_env
    now_utc = datetime(2026, 12, 22, 18, 0, tzinfo=UTC)

    async with factory() as db:
        db.add(
            RankingPolicyConfigORM(
                id=1,
                enabled=True,
                lookback_days=_LOOKBACK_DAYS,
                tardy_weight=0.5,
                use_scorecard_ranking_inputs=True,
                driving_target_minutes=360,
                min_performance_shifts=2,
                short_shift_display_minutes=300,
                scorecard_drive_weight=Decimal("50.0000"),
                scorecard_on_time_weight=Decimal("30.0000"),
                scorecard_speed_weight=Decimal("20.0000"),
                scorecard_target_weight=Decimal("0.0000"),
                scorecard_incomplete_weight=Decimal("0.0000"),
                updated_by="fleet.manager@example.com",
                updated_at=now_utc,
            )
        )
        db.add_all(
            [
                DriverProfileORM(name="Avery", shift_type="Morning"),
                DriverProfileORM(name="Blair", shift_type="Morning"),
            ]
        )
        db.add(
            CycleDateConfigORM(
                id=1,
                week1_start=_WINDOW_START,
                cycle_length_days=_LOOKBACK_DAYS,
            )
        )
        db.add(
            ActiveScheduleMetadataORM(
                id=PRIMARY_ACTIVE_META_ID,
                status="OPTIMAL",
                grid_lookup_serialized={},
                driver_lookup_serialized={},
            )
        )
        for day_idx in range(5):
            cal_iso = (_WINDOW_START + timedelta(days=day_idx)).isoformat()
            db.add(
                AssignmentRecordORM(
                    day_idx=day_idx,
                    week_num=1,
                    day_label=f"Day {day_idx + 1}",
                    calendar_date=cal_iso,
                    vehicle="V1",
                    shift="Morning",
                    driver="Avery",
                )
            )
            db.add(
                AssignmentRecordORM(
                    day_idx=day_idx,
                    week_num=1,
                    day_label=f"Day {day_idx + 1}",
                    calendar_date=cal_iso,
                    vehicle="V2",
                    shift="Morning",
                    driver="Blair",
                )
            )
        batch = SamsaraImportBatchORM(
            status="committed",
            window_start_date=_WINDOW_START,
            window_end_date=_AS_OF,
            source_basenames_json=["summary.csv", "shifts.csv"],
            file_sha256_hashes_json={
                "summary.csv": "sha-alias-summary",
                "shifts.csv": "sha-alias-shifts",
            },
            content_set_digest="digest-alias-22a",
            preview_digest="preview-alias-22a",
            inserted_shift_count=4,
            actor="fleet.manager@example.com",
            created_at=now_utc,
            committed_at=now_utc,
            version=1,
        )
        db.add(batch)
        await db.flush()

        avery_s1 = SamsaraShiftRecordORM(
            canonical_driver_key="scheduler:avery",
            shift_date=date(2026, 12, 10),
            driving_seconds=360 * 60,
            break_seconds=30 * 60,
            speeding_seconds=0,
            on_duty_seconds=420 * 60,
            speed_tracked_seconds=None,
            natural_shift_key="nat:avery:2026-12-10:1",
            source_import_batch_id=batch.id,
            last_updated_batch_id=batch.id,
            version=1,
        )
        avery_s2 = SamsaraShiftRecordORM(
            canonical_driver_key="scheduler:avery",
            shift_date=date(2026, 12, 11),
            driving_seconds=360 * 60,
            break_seconds=30 * 60,
            speeding_seconds=0,
            on_duty_seconds=420 * 60,
            speed_tracked_seconds=None,
            natural_shift_key="nat:avery:2026-12-11:1",
            source_import_batch_id=batch.id,
            last_updated_batch_id=batch.id,
            version=1,
        )
        avery_exc_shift = SamsaraShiftRecordORM(
            canonical_driver_key="scheduler:avery",
            shift_date=date(2026, 12, 12),
            driving_seconds=120 * 60,
            break_seconds=30 * 60,
            speeding_seconds=0,
            on_duty_seconds=180 * 60,
            speed_tracked_seconds=None,
            natural_shift_key="nat:avery:2026-12-12:1",
            source_import_batch_id=batch.id,
            last_updated_batch_id=batch.id,
            version=1,
        )
        blair_s1 = SamsaraShiftRecordORM(
            canonical_driver_key="scheduler:blair",
            shift_date=date(2026, 12, 10),
            driving_seconds=300 * 60,
            break_seconds=30 * 60,
            speeding_seconds=200,
            on_duty_seconds=360 * 60,
            speed_tracked_seconds=20000,
            natural_shift_key="nat:blair:2026-12-10:1",
            source_import_batch_id=batch.id,
            last_updated_batch_id=batch.id,
            version=1,
        )
        blair_s2 = SamsaraShiftRecordORM(
            canonical_driver_key="scheduler:blair",
            shift_date=date(2026, 12, 11),
            driving_seconds=300 * 60,
            break_seconds=30 * 60,
            speeding_seconds=200,
            on_duty_seconds=360 * 60,
            speed_tracked_seconds=20000,
            natural_shift_key="nat:blair:2026-12-11:1",
            source_import_batch_id=batch.id,
            last_updated_batch_id=batch.id,
            version=1,
        )
        db.add_all([avery_s1, avery_s2, avery_exc_shift, blair_s1, blair_s2])
        await db.flush()

        avery_ident = CanonicalDriverIdentity.for_scheduler("Avery")
        avery_fp = compute_covered_row_fingerprint(
            [
                SamsaraShiftRecordDTO(
                    shift_record_id=int(row.id),
                    driver_identity=avery_ident,
                    shift_date=row.shift_date,
                    driving_seconds=int(row.driving_seconds),
                    break_seconds=int(row.break_seconds),
                    speeding_seconds=int(row.speeding_seconds),
                    on_duty_seconds=int(row.on_duty_seconds or 0),
                    speed_tracked_seconds=None,
                    natural_shift_key=row.natural_shift_key,
                    source_import_batch_id=int(batch.id),
                    last_updated_batch_id=int(batch.id),
                )
                for row in (avery_s1, avery_s2, avery_exc_shift)
            ],
            DateWindow(_WINDOW_START, _AS_OF),
        )
        db.add(
            SamsaraDriverSummaryORM(
                batch_id=batch.id,
                source_identity_key="avery",
                source_driver_name="Avery",
                resolved_driver_key="scheduler:avery",
                driver_status="Active",
                window_start_date=_WINDOW_START,
                window_end_date=_AS_OF,
                total_shifts_worked=3,
                total_drive_seconds=840 * 60,
                pooled_speeding_pct=Decimal("0.20"),
                speeding_pct_precision=2,
                validation_result=SummaryValidationResult.VALIDATED.value,
                covered_row_fingerprint=avery_fp,
                raw_summary_json={},
            )
        )
        db.add(
            PerformanceExceptionORM(
                canonical_driver_key="scheduler:avery",
                shift_date=date(2026, 12, 12),
                samsara_shift_record_id=avery_exc_shift.id,
                logical_shift_key=avery_exc_shift.natural_shift_key,
                category=PerformanceExceptionCategory.VEHICLE_FAILURE.value,
                notes="Excluded short shift",
                is_excused=True,
                exclude_from_drive_time=True,
                exclude_from_target_rate=True,
                exclude_from_incomplete_rate=True,
                is_active=True,
                version=1,
                created_by="fleet.manager@example.com",
                updated_by="fleet.manager@example.com",
                created_at=now_utc,
                updated_at=now_utc,
            )
        )
        await db.commit()

    alias_drivers = [
        _make_driver("Avry", shift_type="Morning"),
        _make_driver("Blair", shift_type="Morning"),
    ]
    _, _, _, _, _, bundle_snaps = await load_rankings_bundle_db(
        alias_drivers,
        auth_context=_MGR,
        as_of_date=_AS_OF,
        seed_defaults=False,
        session_factory=factory,
    )
    live_snaps = await compute_live_ranking_snapshots_db(
        None,
        alias_drivers,
        auth_context=_MGR,
        as_of_date=_AS_OF,
        session_factory=factory,
    )

    assert bundle_snaps == live_snaps
    assert set(bundle_snaps.keys()) == {"Avry", "Blair"}
    avry = bundle_snaps["Avry"]
    assert avry.effective_scheduled_shifts == 5
    assert avry.is_insufficient_data is False
    assert avry.raw_metric_values[SCORECARD_METRIC_CREDITED_DRIVE] == pytest.approx(
        100.0, abs=1e-4
    )
    assert avry.raw_metric_values[SCORECARD_METRIC_ON_TIME] == pytest.approx(
        100.0, abs=1e-4
    )
    assert avry.raw_metric_values[SCORECARD_METRIC_POOLED_SPEEDING] == pytest.approx(
        0.2, abs=1e-4
    )
    avry_speed_contrib = next(
        c
        for c in avry.metric_contributions
        if c.metric_key == SCORECARD_METRIC_POOLED_SPEEDING
    )
    assert (
        avry_speed_contrib.provenance == SpeedingProvenance.VALIDATED_CSV1_BRIDGE.value
    )
    assert avry.composite_score > bundle_snaps["Blair"].composite_score
    assert avry.final_shift_rank == 1


# ==============================================================================
# ROW 22b: WORKER THREAD, FAIL-CLOSED RBAC, REAL DB FAILURE & O(1) SQL VOLUME
# ==============================================================================


class _ForbiddenSessionState:
    """Raises AssertionError if ANY attribute or key access touches `st.session_state`."""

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


@pytest.mark.asyncio
async def test_background_worker_thread_executes_both_loaders_without_streamlit_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both scorecard-enabled loaders run cleanly inside a real background `threading.Thread` with forbidden `st.session_state`."""
    db_file = tmp_path / "bg_worker_scorecard.sqlite"
    url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    main_engine = create_async_engine(url, future=True)
    async with main_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    main_factory = async_sessionmaker(
        main_engine, class_=AsyncSession, expire_on_commit=False
    )

    try:
        drivers = await _seed_rich_scorecard_db(
            main_factory, use_scorecard_ranking_inputs=True
        )
        _, _, _, _, _, baseline_bundle_snaps = await load_rankings_bundle_db(
            drivers,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            seed_defaults=False,
            session_factory=main_factory,
        )
        baseline_live_snaps = await compute_live_ranking_snapshots_db(
            None,
            drivers,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            session_factory=main_factory,
        )
        assert baseline_bundle_snaps == baseline_live_snaps
        assert baseline_live_snaps["Alex"].is_insufficient_data is False
    finally:
        await main_engine.dispose()

    main_tid = threading.get_ident()

    async def _worker_coro() -> dict[str, Any]:
        worker_engine = create_async_engine(url, future=True)
        worker_factory = async_sessionmaker(
            worker_engine, class_=AsyncSession, expire_on_commit=False
        )
        statements, listener = _capture_sql(worker_engine)
        try:
            statements.clear()
            _, _, _, _, _, w_bundle_snaps = await load_rankings_bundle_db(
                drivers,
                auth_context=_MGR,
                as_of_date=_AS_OF,
                seed_defaults=False,
                session_factory=worker_factory,
            )
            _assert_no_write_sql(statements)

            statements.clear()
            w_live_snaps = await compute_live_ranking_snapshots_db(
                None,
                drivers,
                auth_context=_MGR,
                as_of_date=_AS_OF,
                session_factory=worker_factory,
            )
            _assert_no_write_sql(statements)

            statements.clear()
            async with worker_factory() as w_db:
                w_sess_live_snaps = await compute_live_ranking_snapshots_db(
                    w_db,
                    drivers,
                    auth_context=_MGR,
                    as_of_date=_AS_OF,
                )
            _assert_no_write_sql(statements)

            return {
                "thread_id": threading.get_ident(),
                "bundle_snaps": w_bundle_snaps,
                "live_snaps": w_live_snaps,
                "sess_live_snaps": w_sess_live_snaps,
            }
        finally:
            event.remove(worker_engine.sync_engine, "before_cursor_execute", listener)
            await worker_engine.dispose()

    monkeypatch.setattr(st, "session_state", _ForbiddenSessionState())
    with concurrent.futures.ThreadPoolExecutor(
        max_workers=1, thread_name_prefix="scorecard-bg-worker"
    ) as pool:
        result_box = pool.submit(asyncio.run, _worker_coro()).result(timeout=30.0)

    assert result_box["thread_id"] != main_tid
    assert result_box["bundle_snaps"] == baseline_bundle_snaps
    assert result_box["live_snaps"] == baseline_live_snaps
    assert result_box["sess_live_snaps"] == baseline_live_snaps


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("role_label", "denied_ctx"),
    [
        ("none_with_ambient_manager", None),
        ("unauthenticated", AuthContext.unauthenticated()),
        ("driver_no_pin", AuthContext.driver(passcode_version=1)),
        (
            "driver_pin_verified",
            AuthContext.driver(
                passcode_version=1,
                driver_name="Alex",
                driver_pin_verified=True,
                driver_pin_version=1,
            ),
        ),
    ],
)
async def test_fail_closed_auth_context_denies_all_scorecard_loaders_before_any_sql(
    role_label: str,
    denied_ctx: AuthContext | None,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    fake_session_state: AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing or non-manager `auth_context` raises `AuthorizationError` with 0 SQL statements even when ambient manager `st.session_state` exists."""
    engine, factory = sqlite_env
    drivers = await _seed_rich_scorecard_db(factory, use_scorecard_ranking_inputs=True)

    # Plant ambient manager credentials in st.session_state & env to prove fail-closed enforcement
    fake_session_state[SESSION_MANAGER_EMAIL_KEY] = "fleet.manager@example.com"
    monkeypatch.setattr(st, "session_state", fake_session_state)
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "fleet.manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "909090")

    statements, listener = _capture_sql(engine)
    try:
        statements.clear()
        with pytest.raises(AuthorizationError):
            await compute_live_ranking_snapshots_db(
                None,
                drivers,
                auth_context=denied_ctx,
                as_of_date=_AS_OF,
                session_factory=factory,
            )
        assert statements == [], f"[{role_label}] live(factory) ran SQL: {statements}"

        with pytest.raises(AuthorizationError):
            await load_rankings_bundle_db(
                drivers,
                auth_context=denied_ctx,
                as_of_date=_AS_OF,
                seed_defaults=False,
                session_factory=factory,
            )
        assert statements == [], f"[{role_label}] bundle(factory) ran SQL: {statements}"

        async with factory() as db:
            statements.clear()
            with pytest.raises(AuthorizationError):
                await compute_live_ranking_snapshots_db(
                    db,
                    drivers,
                    auth_context=denied_ctx,
                    as_of_date=_AS_OF,
                )
            assert statements == [], (
                f"[{role_label}] live(session) ran SQL: {statements}"
            )

            with pytest.raises(AuthorizationError):
                await load_rankings_bundle_db(
                    drivers,
                    auth_context=denied_ctx,
                    as_of_date=_AS_OF,
                    seed_defaults=False,
                    session=db,
                )
            assert statements == [], (
                f"[{role_label}] bundle(session) ran SQL: {statements}"
            )

            with pytest.raises(AuthorizationError):
                await load_scorecard_ranking_inputs_in_session(
                    db,
                    drivers=drivers,
                    auth_context=denied_ctx,
                    as_of_date=_AS_OF,
                    lookback_days=_LOOKBACK_DAYS,
                )
            assert statements == [], f"[{role_label}] adapter ran SQL: {statements}"
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", listener)


@pytest.mark.asyncio
async def test_real_db_failure_raises_without_stale_fallback_or_legacy_degradation(
    tmp_path: Path,
) -> None:
    """After a valid scorecard read, real SQLite table failures raise explicitly across all loaders — never returning stale snapshots, empty dicts, or legacy fallback."""
    # Case A: Stage 2 Samsara table failure after healthy read
    db_a = tmp_path / "fail_stage2.sqlite"
    engine_a = create_async_engine(
        f"sqlite+aiosqlite:///{db_a.as_posix()}", future=True
    )
    async with engine_a.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory_a = async_sessionmaker(
        engine_a, class_=AsyncSession, expire_on_commit=False
    )

    try:
        drivers = await _seed_rich_scorecard_db(
            factory_a, use_scorecard_ranking_inputs=True
        )

        # Warm valid reads first so any hypothetical cache would be populated
        _, _, _, _, _, warm_bundle = await load_rankings_bundle_db(
            drivers,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            seed_defaults=False,
            session_factory=factory_a,
        )
        warm_live = await compute_live_ranking_snapshots_db(
            None,
            drivers,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            session_factory=factory_a,
        )
        assert warm_bundle == warm_live
        assert warm_live["Alex"].is_insufficient_data is False

        # Drop `samsara_shift_records` on the live SQLite DB to trigger a genuine Stage 2 DB error
        async with engine_a.begin() as conn:
            await conn.execute(text("PRAGMA foreign_keys=OFF"))
            await conn.execute(text("DROP TABLE samsara_shift_records"))

        with pytest.raises((OperationalError, SQLAlchemyError)):
            await compute_live_ranking_snapshots_db(
                None,
                drivers,
                auth_context=_MGR,
                as_of_date=_AS_OF,
                session_factory=factory_a,
            )

        with pytest.raises((OperationalError, SQLAlchemyError)):
            await load_rankings_bundle_db(
                drivers,
                auth_context=_MGR,
                as_of_date=_AS_OF,
                seed_defaults=False,
                session_factory=factory_a,
            )

        async with factory_a() as db:
            with pytest.raises((OperationalError, SQLAlchemyError)):
                await load_scorecard_ranking_inputs_in_session(
                    db,
                    drivers=drivers,
                    auth_context=_MGR,
                    as_of_date=_AS_OF,
                    lookback_days=_LOOKBACK_DAYS,
                )
    finally:
        await engine_a.dispose()

    # Case B: Stage 1 policy table failure after healthy read (must NOT fall back to default policy!)
    db_b = tmp_path / "fail_stage1.sqlite"
    engine_b = create_async_engine(
        f"sqlite+aiosqlite:///{db_b.as_posix()}", future=True
    )
    async with engine_b.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory_b = async_sessionmaker(
        engine_b, class_=AsyncSession, expire_on_commit=False
    )

    try:
        drivers_b = await _seed_rich_scorecard_db(
            factory_b, use_scorecard_ranking_inputs=True
        )
        warm_b = await compute_live_ranking_snapshots_db(
            None,
            drivers_b,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            session_factory=factory_b,
        )
        assert warm_b["Alex"].is_insufficient_data is False

        async with engine_b.begin() as conn:
            await conn.execute(text("PRAGMA foreign_keys=OFF"))
            await conn.execute(text("DROP TABLE ranking_policy_configs"))

        with pytest.raises((OperationalError, SQLAlchemyError)):
            await compute_live_ranking_snapshots_db(
                None,
                drivers_b,
                auth_context=_MGR,
                as_of_date=_AS_OF,
                session_factory=factory_b,
            )

        with pytest.raises((OperationalError, SQLAlchemyError)):
            await load_rankings_bundle_db(
                drivers_b,
                auth_context=_MGR,
                as_of_date=_AS_OF,
                seed_defaults=False,
                session_factory=factory_b,
            )
    finally:
        await engine_b.dispose()


@pytest.mark.asyncio
async def test_constant_o1_sql_count_zero_writes_and_zero_per_driver_queries_with_archived_history(
    tmp_path: Path,
) -> None:
    """Scorecard ON reads execute zero writes, zero `swap_requests`/`historical_driver_stats` SQL, and identical O(1) query count for 2+1 vs 18+6 cohorts."""

    async def _measure_cohort(
        tag: str, num_active: int, num_archived: int
    ) -> tuple[int, int]:
        db_file = tmp_path / f"cohort_{tag}.sqlite"
        engine = create_async_engine(
            f"sqlite+aiosqlite:///{db_file.as_posix()}", future=True
        )
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(
            engine, class_=AsyncSession, expire_on_commit=False
        )

        now_utc = datetime(2026, 12, 22, 18, 0, tzinfo=UTC)
        active_drivers: list[DriverProfile] = []
        for idx in range(num_active):
            shift_type = "Morning" if idx % 2 == 0 else "Afternoon"
            active_drivers.append(
                _make_driver(
                    f"Driver{idx:02d}",
                    shift_type=shift_type,
                    status="Active",
                )
            )
        inactive_driver = _make_driver(
            "InactiveZ", shift_type="Morning", status="Inactive"
        )
        all_roster_profiles = [*active_drivers, inactive_driver]

        try:
            async with factory() as db:
                db.add(
                    RankingPolicyConfigORM(
                        id=1,
                        enabled=True,
                        lookback_days=_LOOKBACK_DAYS,
                        tardy_weight=0.5,
                        use_scorecard_ranking_inputs=True,
                        driving_target_minutes=360,
                        min_performance_shifts=2,
                        short_shift_display_minutes=300,
                        scorecard_drive_weight=Decimal("50.0000"),
                        scorecard_on_time_weight=Decimal("30.0000"),
                        scorecard_speed_weight=Decimal("20.0000"),
                        scorecard_target_weight=Decimal("0.0000"),
                        scorecard_incomplete_weight=Decimal("0.0000"),
                        updated_by="fleet.manager@example.com",
                        updated_at=now_utc,
                    )
                )
                db.add(
                    RankingMetricDefinitionORM(
                        metric_key=BUILTIN_METRIC_ON_TIME,
                        display_name="On-Time Arrival %",
                        is_builtin=True,
                        is_active=True,
                        weight=30.0,
                        direction=DIRECTION_HIGHER_IS_BETTER,
                        normalization_mode=NORM_MODE_PERCENT_0_100,
                        display_order=1,
                    )
                )
                db.add(
                    CycleDateConfigORM(
                        id=1,
                        week1_start=_WINDOW_START,
                        cycle_length_days=_LOOKBACK_DAYS,
                    )
                )
                db.add(
                    ActiveScheduleMetadataORM(
                        id=PRIMARY_ACTIVE_META_ID,
                        status="OPTIMAL",
                        grid_lookup_serialized={},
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
                                        "arch-cycle-1": {
                                            "cycle_dates": {
                                                "week1_start": "2026-12-16",
                                                "cycle_length_days": 7,
                                            },
                                            "grid_lookup_serialized": {
                                                f"1|V{idx + 1}|Morning": drv.name
                                                for idx, drv in enumerate(
                                                    active_drivers
                                                )
                                            },
                                        }
                                    }
                                }
                            )
                        },
                        driver_lookup_serialized={},
                    )
                )

                # Historical cycles + historical_driver_stats (stats table MUST NOT be queried!)
                hist_stats = [
                    HistoricalDriverStatORM(
                        record_id="hist-fallback-1",
                        driver_name=drv.name,
                        shifts_worked=6,
                        target_shifts=8,
                    )
                    for drv in active_drivers
                ]
                hist_cells = [
                    HistoricalGridCellORM(
                        record_id="hist-fallback-1",
                        day_idx=1,
                        vehicle_id=f"H{idx + 1}",
                        shift=drv.shift_type,
                        assigned_value=drv.name,
                    )
                    for idx, drv in enumerate(active_drivers)
                ]
                db.add(
                    HistoricalCycleRecordORM(
                        record_id="hist-fallback-1",
                        cycle_label="2026-12-18 to 2026-12-24",
                        saved_at="2026-12-24T00:00:00",
                        driver_stat_rows=hist_stats,
                        grid_cell_rows=hist_cells,
                    )
                )

                batch = SamsaraImportBatchORM(
                    status="committed",
                    window_start_date=_WINDOW_START,
                    window_end_date=_AS_OF,
                    source_basenames_json=["summary.csv", "shifts.csv"],
                    file_sha256_hashes_json={
                        "summary.csv": f"sha-sum-{tag}",
                        "shifts.csv": f"sha-shf-{tag}",
                    },
                    content_set_digest=f"digest-cohort-{tag}",
                    preview_digest=f"preview-cohort-{tag}",
                    inserted_shift_count=(num_active + num_archived) * 2,
                    actor="fleet.manager@example.com",
                    created_at=now_utc,
                    committed_at=now_utc,
                    version=1,
                )
                db.add(batch)
                await db.flush()

                # Active roster profiles, assignments, attendance, swaps, shifts, summaries, exceptions, coaching/reviews
                for idx, drv in enumerate(active_drivers):
                    db.add(DriverProfileORM(name=drv.name, shift_type=drv.shift_type))
                    veh = f"V{(idx % 7) + 1}"
                    for d_i in range(4):
                        cal_iso = (_WINDOW_START + timedelta(days=d_i)).isoformat()
                        db.add(
                            AssignmentRecordORM(
                                day_idx=d_i,
                                week_num=1,
                                day_label=f"Day {d_i + 1}",
                                calendar_date=cal_iso,
                                vehicle=f"V{idx + 1}",
                                shift=drv.shift_type,
                                driver=drv.name,
                            )
                        )
                    db.add(
                        TardinessRecordORM(
                            week_of=_WINDOW_START.isoformat(),
                            day_idx=1,
                            day_label="Day 2",
                            calendar_date=(
                                _WINDOW_START + timedelta(days=1)
                            ).isoformat(),
                            vehicle=f"V{idx + 1}",
                            shift=drv.shift_type,
                            driver=drv.name,
                            is_excused=False,
                            incident_category="unexcused_tardy",
                            minutes_late=5 + idx,
                            notes="Late arrival",
                            created_at=now_utc,
                        )
                    )
                    db.add(
                        SwapRequest(
                            id=f"sw-{tag}-{idx}",
                            submittedAt=_WINDOW_START.isoformat(),
                            weekOf=_WINDOW_START.isoformat(),
                            driver1=drv.name,
                            driver2="TIME OFF (PTO)",
                            driver1DayIdx=2,
                            driver1Shift=drv.shift_type,
                            openShiftRequestMode="swap",
                            request_kind="time_off",
                            pto_day_indices=[2],
                            status="Approved",
                        )
                    )
                    db.add(
                        SamsaraDriverMappingORM(
                            source_key=f"name:{drv.name.lower()}",
                            source_label=drv.name,
                            scheduler_driver_name=drv.name,
                            actor="fleet.manager@example.com",
                        )
                    )
                    sh1 = SamsaraShiftRecordORM(
                        canonical_driver_key=f"scheduler:{drv.name.lower()}",
                        shift_date=date(2026, 12, 10),
                        driving_seconds=(330 + (idx % 5) * 15) * 60,
                        break_seconds=30 * 60,
                        speeding_seconds=40 + idx * 10,
                        on_duty_seconds=420 * 60,
                        speed_tracked_seconds=20000,
                        natural_shift_key=f"nat:{drv.name.lower()}:2026-12-10:1",
                        source_import_batch_id=batch.id,
                        last_updated_batch_id=batch.id,
                        version=1,
                    )
                    sh2 = SamsaraShiftRecordORM(
                        canonical_driver_key=f"scheduler:{drv.name.lower()}",
                        shift_date=date(2026, 12, 11),
                        driving_seconds=(340 + (idx % 4) * 10) * 60,
                        break_seconds=30 * 60,
                        speeding_seconds=30 + idx * 10,
                        on_duty_seconds=420 * 60,
                        speed_tracked_seconds=20000,
                        natural_shift_key=f"nat:{drv.name.lower()}:2026-12-11:1",
                        source_import_batch_id=batch.id,
                        last_updated_batch_id=batch.id,
                        version=1,
                    )
                    db.add_all([sh1, sh2])
                    db.add(
                        SamsaraDriverSummaryORM(
                            batch_id=batch.id,
                            source_identity_key=f"name:{drv.name.lower()}",
                            source_driver_name=drv.name,
                            resolved_driver_key=f"scheduler:{drv.name.lower()}",
                            driver_status="Active",
                            window_start_date=_WINDOW_START,
                            window_end_date=_AS_OF,
                            total_shifts_worked=2,
                            total_drive_seconds=670 * 60,
                            pooled_speeding_pct=Decimal("0.35"),
                            speeding_pct_precision=2,
                            validation_result=SummaryValidationResult.VALIDATED.value,
                            covered_row_fingerprint=f"fp-{tag}-{idx}",
                            raw_summary_json={},
                        )
                    )
                    db.add(
                        PerformanceExceptionORM(
                            canonical_driver_key=f"scheduler:{drv.name.lower()}",
                            shift_date=date(2026, 12, 13),
                            schedule_calendar_date="2026-12-13",
                            schedule_vehicle=veh,
                            schedule_shift_key=drv.shift_type,
                            category=PerformanceExceptionCategory.MANAGEMENT_DIRECTED.value,
                            notes="Operational hold",
                            is_excused=True,
                            exclude_from_drive_time=True,
                            is_active=True,
                            version=1,
                            created_by="fleet.manager@example.com",
                            updated_by="fleet.manager@example.com",
                            created_at=now_utc,
                            updated_at=now_utc,
                        )
                    )
                    db.add(
                        DriverCoachingRecordORM(
                            canonical_driver_key=f"scheduler:{drv.name.lower()}",
                            coaching_date=date(2026, 12, 15),
                            agreed_objectives="Maintain target drive time",
                            manager_notes="Private coaching note",
                            completion_status="Open",
                            created_by="fleet.manager@example.com",
                            updated_by="fleet.manager@example.com",
                            created_at=now_utc,
                            updated_at=now_utc,
                            version=1,
                        )
                    )
                    db.add(
                        PerformanceReviewSnapshotORM(
                            canonical_driver_key=f"scheduler:{drv.name.lower()}",
                            as_of_date=_AS_OF,
                            window_start_date=_WINDOW_START,
                            window_end_date=_AS_OF,
                            actor="fleet.manager@example.com",
                            snapshot_payload_json={"kpi_payload": {}},
                            created_at=now_utc,
                        )
                    )

                # Archived drivers with Samsara shifts and mappings (must NEVER add per-driver SQL or appear in rankings!)
                for a_idx in range(num_archived):
                    arch = PerformanceArchivedDriverORM(
                        display_label=f"Archived {a_idx:02d}",
                        normalized_label=f"archived {a_idx:02d}",
                        samsara_driver_id=f"ARCH-{tag}-{a_idx:02d}",
                        created_by="fleet.manager@example.com",
                        created_at=now_utc,
                    )
                    db.add(arch)
                    await db.flush()
                    arch_key = f"archived:{arch.id}"
                    db.add(
                        SamsaraDriverMappingORM(
                            source_key=f"id:ARCH-{tag}-{a_idx:02d}",
                            source_label=arch.display_label,
                            samsara_driver_id=arch.samsara_driver_id,
                            archived_driver_id=arch.id,
                            actor="fleet.manager@example.com",
                        )
                    )
                    db.add_all(
                        [
                            SamsaraShiftRecordORM(
                                canonical_driver_key=arch_key,
                                shift_date=date(2026, 12, 10),
                                driving_seconds=400 * 60,
                                break_seconds=30 * 60,
                                speeding_seconds=19000,
                                on_duty_seconds=460 * 60,
                                speed_tracked_seconds=20000,
                                natural_shift_key=f"nat:arch{a_idx}:2026-12-10:1",
                                source_import_batch_id=batch.id,
                                last_updated_batch_id=batch.id,
                                version=1,
                            ),
                            SamsaraShiftRecordORM(
                                canonical_driver_key=arch_key,
                                shift_date=date(2026, 12, 11),
                                driving_seconds=400 * 60,
                                break_seconds=30 * 60,
                                speeding_seconds=19000,
                                on_duty_seconds=460 * 60,
                                speed_tracked_seconds=20000,
                                natural_shift_key=f"nat:arch{a_idx}:2026-12-11:1",
                                source_import_batch_id=batch.id,
                                last_updated_batch_id=batch.id,
                                version=1,
                            ),
                        ]
                    )

                db.add(
                    DriverRankOverrideORM(
                        driver_name="Driver00",
                        manual_rank=1,
                        override_reason="Lead pin",
                        updated_by="fleet.manager@example.com",
                        updated_at=now_utc,
                    )
                )
                await db.commit()

            statements, listener = _capture_sql(engine)
            try:
                # 1. Measure load_rankings_bundle_db
                statements.clear()
                _, _, _, _, _, bundle_snaps = await load_rankings_bundle_db(
                    all_roster_profiles,
                    auth_context=_MGR,
                    as_of_date=_AS_OF,
                    seed_defaults=False,
                    session_factory=factory,
                )
                bundle_sql = list(statements)

                # 2. Measure compute_live_ranking_snapshots_db
                statements.clear()
                live_snaps = await compute_live_ranking_snapshots_db(
                    None,
                    all_roster_profiles,
                    auth_context=_MGR,
                    as_of_date=_AS_OF,
                    session_factory=factory,
                )
                live_sql = list(statements)
            finally:
                event.remove(engine.sync_engine, "before_cursor_execute", listener)

            assert bundle_snaps == live_snaps
            assert len(bundle_snaps) == num_active
            assert "InactiveZ" not in bundle_snaps
            for drv in active_drivers:
                assert bundle_snaps[drv.name].is_insufficient_data is False

            for label, sql_list in (("bundle", bundle_sql), ("live", live_sql)):
                _assert_no_write_sql(sql_list)
                for forbidden_tbl in (
                    "swap_requests",
                    "historical_driver_stats",
                    "driver_coaching_records",
                    "performance_review_snapshots",
                ):
                    hits = [s for s in sql_list if forbidden_tbl in s.lower()]
                    assert hits == [], (
                        f"[{tag}/{label}] Unexpected query to {forbidden_tbl}: {hits}"
                    )

            return len(bundle_sql), len(live_sql)
        finally:
            await engine.dispose()

    small_bundle_q, small_live_q = await _measure_cohort(
        "small_2_1", num_active=2, num_archived=1
    )
    large_bundle_q, large_live_q = await _measure_cohort(
        "large_18_6", num_active=18, num_archived=6
    )

    # Strictly O(1) constant SQL count independent of active or archived driver volume!
    assert small_bundle_q == large_bundle_q
    assert small_live_q == large_live_q
    assert small_bundle_q == small_live_q
    assert large_live_q <= 30


@pytest.mark.asyncio
async def test_rem06_ce2_worked_shift_vehicle_failure_default_flags_preserves_on_time_and_rank(
    tmp_path: Path,
) -> None:
    """REM-06 (44.3-H2 CE2): Real create_performance_exception(VEHICLE_FAILURE) keeps Alex Rank #1."""
    from src.database import SystemConstraintParamsORM
    from src.performance_service import (
        create_performance_exception,
        load_driver_scorecard,
    )

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'rem06_ce2.db'}"
    engine = create_async_engine(db_url, future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(
        bind=engine, class_=AsyncSession, expire_on_commit=False
    )

    try:
        drivers = [
            _make_driver("Alex", shift_type="Morning"),
            _make_driver("Blair", shift_type="Morning"),
        ]
        now_utc = datetime(2026, 12, 22, 18, 0, tzinfo=UTC)
        async with factory() as db:
            db.add(SystemConstraintParamsORM(id=1))
            db.add(
                RankingPolicyConfigORM(
                    id=1,
                    enabled=True,
                    lookback_days=14,
                    use_scorecard_ranking_inputs=True,
                    updated_by="fleet.manager@example.com",
                    updated_at=now_utc,
                )
            )
            db.add(
                CycleDateConfigORM(
                    id=1, week1_start=_WINDOW_START, cycle_length_days=14
                )
            )
            for idx, drv in enumerate(drivers):
                db.add(
                    DriverProfileORM(
                        name=drv.name,
                        shift_type=drv.shift_type,
                        status="Active",
                        roster_order=idx,
                    )
                )
            batch = SamsaraImportBatchORM(
                status="committed",
                window_start_date=_WINDOW_START,
                window_end_date=_AS_OF,
                source_basenames_json=["shifts.csv"],
                file_sha256_hashes_json={"shifts.csv": "sha-ce2"},
                content_set_digest="digest-ce2",
                preview_digest="preview-ce2",
                inserted_shift_count=12,
                actor="fleet.manager@example.com",
                committed_at=now_utc,
            )
            db.add(batch)
            await db.flush()

            alex_short_shift: SamsaraShiftRecordORM | None = None
            for day_off in range(6):
                s_date = _WINDOW_START + timedelta(days=day_off)
                cal_iso = s_date.isoformat()
                for v_id, drv_name in (("V1", "Alex"), ("V2", "Blair")):
                    db.add(
                        AssignmentRecordORM(
                            day_idx=day_off,
                            week_num=1 if day_off < 7 else 2,
                            day_label=f"Day {day_off + 1}",
                            calendar_date=cal_iso,
                            vehicle=v_id,
                            shift="Morning",
                            driver=drv_name,
                        )
                    )
                # Alex: 5 shifts at 6:30 + Day 5 (day_off=4) short 2:00 shift (vehicle failure)
                alex_drive_s = 120 * 60 if day_off == 4 else 390 * 60
                alex_row = SamsaraShiftRecordORM(
                    canonical_driver_key="scheduler:alex",
                    shift_date=s_date,
                    driving_seconds=alex_drive_s,
                    break_seconds=30 * 60,
                    speeding_seconds=0,
                    on_duty_seconds=alex_drive_s + 30 * 60,
                    speed_tracked_seconds=alex_drive_s,
                    duty_record_incomplete=False,
                    quality_codes_json=[],
                    samsara_shift_id=f"SH-ALEX-{day_off}",
                    natural_shift_key=f"scheduler:alex|sid:SH-ALEX-{day_off}",
                    source_import_batch_id=batch.id,
                    last_updated_batch_id=batch.id,
                    version=1,
                )
                # Blair: 6 shifts at 6:20 with 1 tardy too
                blair_row = SamsaraShiftRecordORM(
                    canonical_driver_key="scheduler:blair",
                    shift_date=s_date,
                    driving_seconds=380 * 60,
                    break_seconds=30 * 60,
                    speeding_seconds=0,
                    on_duty_seconds=410 * 60,
                    speed_tracked_seconds=380 * 60,
                    duty_record_incomplete=False,
                    quality_codes_json=[],
                    samsara_shift_id=f"SH-BLAIR-{day_off}",
                    natural_shift_key=f"scheduler:blair|sid:SH-BLAIR-{day_off}",
                    source_import_batch_id=batch.id,
                    last_updated_batch_id=batch.id,
                    version=1,
                )
                db.add_all([alex_row, blair_row])
                if day_off == 4:
                    alex_short_shift = alex_row

            # Both Alex and Blair have 1 prior unexcused tardy on Day 1
            for v_id, drv_name in (("V1", "Alex"), ("V2", "Blair")):
                db.add(
                    TardinessRecordORM(
                        week_of=_WINDOW_START.isoformat(),
                        day_idx=0,
                        day_label="Day 1",
                        calendar_date=_WINDOW_START.isoformat(),
                        vehicle=v_id,
                        shift="Morning",
                        driver=drv_name,
                        is_excused=False,
                        incident_category="unexcused_tardy",
                        minutes_late=10,
                        created_at=now_utc,
                    )
                )
            await db.flush()
            assert alex_short_shift is not None
            alex_short_id = int(alex_short_shift.id)
            alex_short_key = str(alex_short_shift.natural_shift_key)
            await db.commit()

        # Excuse Alex's Day 5 short worked shift via real service with default VEHICLE_FAILURE flags
        exc_dto = await create_performance_exception(
            driver_identity="scheduler:alex",
            shift_date=_WINDOW_START + timedelta(days=4),
            category=PerformanceExceptionCategory.VEHICLE_FAILURE,
            linked_shift_record_id=alex_short_id,
            linked_logical_shift_key=alex_short_key,
            notes="Mid-route alternator failure",
            auth_context=_MGR,
            session_factory=factory,
        )
        assert exc_dto.exclusion_flags.exclude_from_attendance is True

        alex_sc = await load_driver_scorecard(
            "scheduler:alex",
            window=DateWindow(_WINDOW_START, _AS_OF),
            as_of_date=_AS_OF,
            auth_context=_MGR,
            session_factory=factory,
        )
        assert alex_sc.attendance.verified_worked_opportunities == 6
        assert alex_sc.attendance.on_time_pct == pytest.approx(
            100.0 * (5.0 / 6.0), abs=0.01
        )

        snaps = await compute_live_ranking_snapshots_db(
            None,
            drivers,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            session_factory=factory,
        )
        assert snaps["Alex"].final_shift_rank == 1
        assert snaps["Blair"].final_shift_rank == 2
    finally:
        await engine.dispose()
