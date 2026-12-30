"""Interrupted-write, two-manager race, rollback, and idempotency replay suite (Row 41b).

Replays multi-manager races and interrupted FIRST, MIDDLE, and LAST writes across every
multi-table scorecard workflow using:
- **REAL** isolated file-backed `NullPool` SQLite DBs reopened on brand-new `NullPool`
  engines after EVERY failure AND EVERY successful retry control,
- **REAL** SQLite `BEFORE INSERT` / `BEFORE UPDATE` triggers to interrupt exact writes
  inside real database transactions,
- **REAL** local `src/` services and real Streamlit 1.68.0 `AppTest` (ZERO mocked local
  `src/` services, ZERO ambient DB/PostgreSQL fallback), and
- Hard-forbidden external network calls (`smtplib.SMTP`, `smtplib.SMTP_SSL`,
  `urllib.request.urlopen`, `http.client.HTTPConnection`, `http.client.HTTPSConnection`).

Coverage matrix (Row 41b):
1. Two-manager (`Manager A` vs `Manager B`) stale consent/decision invalidation &
   optimistic lock conflicts across: Samsara import commit, shadow activation,
   exception update/soft-delete, coaching update, and attendance reclassification
   (plus cross-manager consent replay rejection and successful fresh-control retries).
2. Samsara import commit interrupted at FIRST (`samsara_import_batches`), MIDDLE
   (`samsara_shift_records`, `samsara_shift_revisions`, `samsara_driver_summaries`),
   and LAST (`ranking_snapshots`) writes -> exact full-schema row-count parity and
   unchanged `get_samsara_import_cache_epoch()` on fresh `NullPool` reopen -> drop
   trigger -> durable retry control + idempotent duplicate replay.
3. Samsara batch reversal interrupted at MIDDLE (`samsara_shift_records` UPDATE) and
   LAST (`ranking_snapshots` INSERT) writes -> full rollback on fresh `NullPool` reopen
   -> drop trigger -> durable retry control + idempotent repeated undo preserving manual
   exceptions, coaching, frozen reviews, mappings, and immutable ranking snapshots.
4. Coaching + attached frozen review (`performance_review_snapshots` trigger), exception +
   audit log (`performance_exception_audit_logs` trigger on create & update), and
   reviewed activation / deactivation (`ranking_snapshots` trigger) -> zero orphaned rows
   or partial flips on fresh `NullPool` reopen -> drop trigger -> durable retry controls.
5. Original `swarm_regression.py` behavioral oracles replayed against the `D-014a` 9-tab
   Streamlit 1.68.0 UI (`Performance & Ranking Config` rejected floor-save trigger
   rollback + valid control save; two-session Quick-Log excuse preservation across
   future-date filter toggles).
"""

from __future__ import annotations

import asyncio
import csv
import http.client
import io
import re
import smtplib
import sqlite3
import urllib.request
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager, closing
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool
from streamlit.testing.v1 import AppTest

import src.database as db_mod
from src.attendance_service import _db_record_tardiness
from src.auth import AuthContext
from src.auth_store import ensure_app_passcode_seeded
from src.database import (
    PRIMARY_ACTIVE_META_ID,
    ActiveScheduleMetadataORM,
    AssignmentRecordORM,
    Base,
    CallOutRecordORM,
    CycleDateConfigORM,
    DriverCoachingRecordORM,
    DriverProfileORM,
    PerformanceArchivedDriverORM,
    PerformanceExceptionAuditLogORM,
    PerformanceExceptionORM,
    PerformanceReviewSnapshotORM,
    RankingPolicyConfigORM,
    RankingSnapshotORM,
    SamsaraDriverMappingORM,
    SamsaraDriverSummaryORM,
    SamsaraHubSummaryORM,
    SamsaraImportBatchORM,
    SamsaraShiftRecordORM,
    SamsaraShiftRevisionORM,
    SolverConfigORM,
    SystemConstraintParamsORM,
    TardinessRecordORM,
    VehicleSpecORM,
    reset_engine_cache,
)
from src.default_data import get_default_drivers, get_default_fleet
from src.history_store import save_persistent_app_state
from src.models import (
    CycleDateConfig,
    DriverProfile,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
)
from src.performance_models import (
    CanonicalDriverIdentity,
    CoachingStatus,
    DateWindow,
    IdentityDecision,
    IdentityResolutionAction,
    PerformanceExceptionCategory,
    PreviewSeverity,
)
from src.performance_service import (
    PerformanceConflictError,
    create_coaching_record,
    create_performance_exception,
    get_coaching_record,
    get_performance_exception,
    get_performance_exception_audit_logs,
    list_coaching_records,
    list_performance_exceptions,
    list_performance_review_snapshots,
    reclassify_attendance_incident,
    soft_delete_performance_exception,
    update_coaching_record,
    update_performance_exception,
)
from src.ranking_engine import RankingPolicyConfig
from src.ranking_history_store import (
    CAUSE_MODE_ACTIVATION,
    CAUSE_MODE_DEACTIVATION,
    CAUSE_SAMSARA_IMPORT,
    CAUSE_SAMSARA_REVERSAL,
    list_ranking_snapshots,
)
from src.ranking_store import (
    activate_scorecard_ranking_inputs,
    deactivate_scorecard_ranking_inputs,
    get_ranking_policy,
    update_ranking_policy,
)
from src.samsara_csv import RawCsvUpload
from src.samsara_import_service import (
    SamsaraImportAcknowledgement,
    SamsaraImportStalePreviewError,
    commit_samsara_import,
    get_samsara_import_cache_epoch,
)
from src.samsara_preview import build_samsara_import_preview
from src.samsara_reversal import reverse_samsara_import_batch
from src.scorecard_comparison import (
    StaleActivationComparisonError,
    compute_scorecard_mode_comparison,
)
from src.solver import solve_schedule
from src.swap_routes import _execute_mark_slot_called_out

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURE_DIR = REPO_ROOT / "tests" / "fixtures" / "scorecards"
_PT_TZ = ZoneInfo("America/Los_Angeles")

_MGR_A = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
_MGR_B = AuthContext.manager("dispatch.lead@example.com", passcode_version=1)

_FIXTURE_WINDOW = DateWindow(start_date=date(2026, 12, 9), end_date=date(2026, 12, 22))
_FIXTURE_AS_OF = date(2026, 12, 22)

_CSV2_HEADERS: list[str] = [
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

_TRACKED_TABLES: tuple[tuple[str, Any], ...] = (
    ("samsara_import_batches", SamsaraImportBatchORM),
    ("performance_archived_drivers", PerformanceArchivedDriverORM),
    ("samsara_driver_mappings", SamsaraDriverMappingORM),
    ("samsara_shift_records", SamsaraShiftRecordORM),
    ("samsara_shift_revisions", SamsaraShiftRevisionORM),
    ("samsara_driver_summaries", SamsaraDriverSummaryORM),
    ("samsara_hub_summaries", SamsaraHubSummaryORM),
    ("performance_exceptions", PerformanceExceptionORM),
    ("performance_exception_audit_logs", PerformanceExceptionAuditLogORM),
    ("driver_coaching_records", DriverCoachingRecordORM),
    ("performance_review_snapshots", PerformanceReviewSnapshotORM),
    ("ranking_snapshots", RankingSnapshotORM),
    ("ranking_policy_configs", RankingPolicyConfigORM),
    ("call_out_records", CallOutRecordORM),
    ("tardiness_records", TardinessRecordORM),
)


# ---------------------------------------------------------------------------
# Isolated NullPool SQLite DB & Trigger Helpers (ZERO ambient DB / network)
# ---------------------------------------------------------------------------


def _enable_sqlite_fks(engine: AsyncEngine) -> None:
    @event.listens_for(engine.sync_engine, "connect")
    def _on_connect(dbapi_connection: Any, _connection_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


def _create_nullpool_engine(
    db_file: Path,
) -> tuple[AsyncEngine, async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_file.as_posix()}",
        poolclass=NullPool,
        future=True,
    )
    _enable_sqlite_fks(engine)
    factory = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )
    return engine, factory


@asynccontextmanager
async def _open_brand_new_nullpool_factory(
    db_file: Path,
) -> AsyncGenerator[async_sessionmaker[AsyncSession], None]:
    """Opens a fresh NullPool engine/factory to prove durable disk state on a new connection."""
    engine, factory = _create_nullpool_engine(db_file)
    try:
        yield factory
    finally:
        await engine.dispose()


def _forbid_external_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hard-forbids outbound SMTP and HTTP/HTTPS network calls during replay tests."""

    def _deny_smtp(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("External SMTP call attempted during Row 41b test!")

    def _deny_http(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("External HTTP/HTTPS call attempted during Row 41b test!")

    monkeypatch.setattr(smtplib, "SMTP", _deny_smtp)
    monkeypatch.setattr(smtplib, "SMTP_SSL", _deny_smtp)
    monkeypatch.setattr(urllib.request, "urlopen", _deny_http)
    monkeypatch.setattr(http.client.HTTPConnection, "connect", _deny_http)
    monkeypatch.setattr(http.client.HTTPSConnection, "connect", _deny_http)


@pytest_asyncio.fixture
async def isolated_nullpool_db(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]], None]:
    """Binds `src.database` to an isolated NullPool SQLite file with zero ambient fallback."""
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("LOCAL_DEV_DATABASE_URL", raising=False)
    monkeypatch.setenv(
        "DESIGNATED_MANAGER_EMAILS",
        "fleet.manager@example.com,dispatch.lead@example.com",
    )
    monkeypatch.setenv("MANAGER_PIN", "987654")
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")
    monkeypatch.setenv("GEMINI_SWAP_ENABLED", "false")
    _forbid_external_network(monkeypatch)

    db_file = tmp_path / "scorecards_failures_nullpool.db"
    engine, factory = _create_nullpool_engine(db_file)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    reset_engine_cache()
    db_mod.engine = engine
    db_mod._session_factory = factory
    db_mod._session_factory_engine = engine
    db_mod._db_initialized = True
    try:
        yield db_file, engine, factory
    finally:
        reset_engine_cache()
        await engine.dispose()


async def _snapshot_table_counts(db_file: Path) -> dict[str, int]:
    """Reads exact row counts across every tracked table from a brand-new NullPool engine."""
    async with (
        _open_brand_new_nullpool_factory(db_file) as fresh_factory,
        fresh_factory() as db,
    ):
        counts: dict[str, int] = {}
        for label, orm_cls in _TRACKED_TABLES:
            counts[label] = int(
                (await db.execute(select(func.count(orm_cls.id)))).scalar_one()
            )
        return counts


async def _install_abort_trigger(
    db_file: Path,
    *,
    trigger_name: str,
    table_name: str,
    operation: str = "INSERT",
    message: str = "simulated interrupted write",
) -> None:
    """Installs a real SQLite BEFORE INSERT/UPDATE abort trigger on the isolated DB file."""
    async with (
        _open_brand_new_nullpool_factory(db_file) as fresh_factory,
        fresh_factory() as db,
    ):
        await db.execute(
            text(
                f"CREATE TRIGGER {trigger_name} "
                f"BEFORE {operation} ON {table_name} "
                f"BEGIN SELECT RAISE(ABORT, '{message}'); END;"
            )
        )
        await db.commit()


async def _drop_trigger(db_file: Path, trigger_name: str) -> None:
    async with (
        _open_brand_new_nullpool_factory(db_file) as fresh_factory,
        fresh_factory() as db,
    ):
        await db.execute(text(f"DROP TRIGGER IF EXISTS {trigger_name};"))
        await db.commit()


def _make_csv_bytes(headers: list[str], rows: list[list[str]]) -> bytes:
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(headers)
    for row in rows:
        writer.writerow(row)
    return buf.getvalue().encode("utf-8")


def _make_shift_row(
    *,
    driver_name: str,
    shift_date: str = "2026-12-10",
    on_duty_start: str = "06:00",
    departure: str = "06:05",
    ret: str = "13:34",
    off_duty: str = "13:39",
    drive_hm: str = "06:35",
    duty_hm: str = "07:39",
    break_hm: str = "01:04",
    speed_hm: str = "00:01",
    speed_pct: str = "0.26%",
    target_met: str = "Yes",
    origin_addr: str = "100 DROP_ORIGIN_CANARY St",
    dest_addr: str = "200 DROP_DESTINATION_CANARY Ave",
    notes: str = "",
    driver_id: str = "DRV-01",
    shift_id: str = "SH-001",
    tracked_hm: str = "06:25",
) -> list[str]:
    return [
        driver_name,
        shift_date,
        on_duty_start,
        departure,
        ret,
        off_duty,
        drive_hm,
        duty_hm,
        break_hm,
        speed_hm,
        speed_pct,
        target_met,
        origin_addr,
        dest_addr,
        notes,
        driver_id,
        shift_id,
        tracked_hm,
    ]


def _make_driver(
    name: str,
    *,
    shift_type: str = "Morning",
    min_wkly: int = 3,
    max_wkly: int = 5,
    hard_min_wkly: int = 2,
) -> DriverProfile:
    return DriverProfile(
        name=name,
        shift_type=shift_type,
        status="Active",
        avail_days_per_wk=7,
        min_wkly=min_wkly,
        max_wkly=max_wkly,
        hard_min_wkly=hard_min_wkly,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
        preferred_vehicles=[],
        available_weekdays=[0, 1, 2, 3, 4, 5, 6],
        unavailable_days=[],
        two_person_qualified=True,
        is_fill_in=False,
    )


def _make_fixture_roster_drivers() -> list[DriverProfile]:
    return [
        _make_driver(
            f"Fixture Driver {idx:02d}",
            shift_type="Morning" if idx % 2 == 1 else "Afternoon",
        )
        for idx in range(1, 18)
    ]


async def _seed_roster_and_schedule(
    factory: async_sessionmaker[AsyncSession],
    *,
    drivers: Sequence[DriverProfile],
    cycle_dates: CycleDateConfig | None = None,
    assignments_spec: Sequence[tuple[int, str, str, str]] = (),
    policy: RankingPolicyConfig | None = None,
) -> CycleDateConfig:
    vans = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1),
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=1),
    ]
    cd = cycle_dates or CycleDateConfig(
        week1_start=date(2026, 12, 6), cycle_length_days=14
    )
    day_meta = {t: (wk, lbl, iso) for t, wk, lbl, iso in cd.day_labels}
    valid_vids = {v.vehicle_id for v in vans}

    async with factory() as db:
        db.add(
            SystemConstraintParamsORM.from_domain(SystemConstraintParams(), row_id=1)
        )
        db.add(CycleDateConfigORM.from_domain(cd, row_id=1))
        db.add(
            SolverConfigORM.from_domain(
                SolverConfig(use_rank_priority_mode=True, time_limit_seconds=10.0),
                row_id=1,
            )
        )
        for idx, van in enumerate(vans):
            db.add(VehicleSpecORM.from_domain(van, display_order=idx))
        await db.flush()
        for idx, drv in enumerate(drivers):
            db.add(
                DriverProfileORM.from_domain(
                    drv, roster_order=idx, valid_vehicle_ids=valid_vids
                )
            )
        if policy is not None:
            db.add(
                RankingPolicyConfigORM(
                    id=1,
                    enabled=policy.enabled,
                    tier1_reliability_threshold=policy.tier1_reliability_threshold,
                    tier2_floor_reliability_pct=policy.tier2_floor_reliability_pct,
                    tardy_weight=policy.tardy_weight,
                    lookback_days=policy.lookback_days,
                    min_scheduled_shifts_for_tier2=policy.min_scheduled_shifts_for_tier2,
                    legacy_review_acknowledged=policy.legacy_review_acknowledged,
                    use_scorecard_ranking_inputs=policy.use_scorecard_ranking_inputs,
                    driving_target_minutes=policy.driving_target_minutes,
                    min_performance_shifts=policy.min_performance_shifts,
                    morning_shift_start_time=policy.morning_shift_start_time,
                    afternoon_shift_start_time=policy.afternoon_shift_start_time,
                    shift_midpoint_cutoff_time=policy.shift_midpoint_cutoff_time,
                    short_shift_display_minutes=policy.short_shift_display_minutes,
                    scorecard_drive_weight=policy.scorecard_drive_weight,
                    scorecard_on_time_weight=policy.scorecard_on_time_weight,
                    scorecard_speed_weight=policy.scorecard_speed_weight,
                    scorecard_target_weight=policy.scorecard_target_weight,
                    scorecard_incomplete_weight=policy.scorecard_incomplete_weight,
                )
            )
        if assignments_spec:
            grid_ser: dict[str, str] = {}
            drv_ser: dict[str, list[str]] = {}
            for day_idx, vid, s_key, drv_name in assignments_spec:
                wk_num, day_lbl, iso_dt = day_meta[day_idx]
                db.add(
                    AssignmentRecordORM(
                        day_idx=day_idx,
                        week_num=wk_num,
                        day_label=day_lbl,
                        calendar_date=iso_dt,
                        vehicle=vid,
                        shift=s_key,
                        driver=drv_name,
                    )
                )
                grid_ser[f"{day_idx}|{vid}|{s_key}"] = drv_name
                drv_ser[f"{drv_name}|{day_idx}"] = [s_key, vid]
            db.add(
                ActiveScheduleMetadataORM(
                    id=PRIMARY_ACTIVE_META_ID,
                    status="OPTIMAL",
                    objective_value=0.0,
                    solve_time_seconds=0.1,
                    grid_lookup_serialized=grid_ser,
                    driver_lookup_serialized=drv_ser,
                    saved_at=datetime(2026, 12, 22, 18, 0, tzinfo=UTC),
                )
            )
        await db.commit()
    return cd


# =============================================================================
# TEST 1: Second Manager (Manager B) & Stale Consent / Version Conflicts
# =============================================================================


@pytest.mark.asyncio
async def test_41b_two_manager_stale_consent_and_version_conflicts_across_all_workflows(
    isolated_nullpool_db: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """Proves Manager B races invalidate Manager A's stale consent/versions with 0 partial writes."""
    db_file, _engine, factory = isolated_nullpool_db
    drivers = [
        _make_driver("Alpha", shift_type="Morning"),
        _make_driver("Beta", shift_type="Morning"),
    ]
    cd = CycleDateConfig(week1_start=date(2026, 12, 6), cycle_length_days=14)
    assignments = [(day_idx, "101", "Morning", "Alpha") for day_idx in range(6)] + [
        (day_idx, "102", "Morning", "Beta") for day_idx in range(6)
    ]
    await _seed_roster_and_schedule(
        factory,
        drivers=drivers,
        cycle_dates=cd,
        assignments_spec=assignments,
        policy=RankingPolicyConfig(
            enabled=True,
            legacy_review_acknowledged=True,
            use_scorecard_ranking_inputs=False,
            driving_target_minutes=390,
            min_performance_shifts=3,
        ),
    )

    win = DateWindow(start_date=date(2026, 12, 6), end_date=date(2026, 12, 19))
    as_of = date(2026, 12, 19)

    # 1. Import preview stale consent + cross-manager replay rejection
    upload_a = [
        RawCsvUpload(
            "mgr_a_import.csv",
            _make_csv_bytes(
                _CSV2_HEADERS,
                [
                    _make_shift_row(
                        driver_name="Alpha",
                        shift_date=f"2026-12-{10 + i:02d}",
                        driver_id="DRV-A",
                        shift_id=f"SH-A-{i}",
                    )
                    for i in range(3)
                ],
            ),
        )
    ]
    prev_a = await build_samsara_import_preview(
        upload_a,
        auth_context=_MGR_A,
        selected_window=win,
        drivers=drivers,
        as_of_date=as_of,
        session_factory=factory,
    )
    assert prev_a.preview.red_count == 0
    # Under D-015, Alpha (4 unworked past days 12/06-12/09) and Beta (6 past days
    # 12/06-12/11) inside 12/06-12/19 trigger 10 SCHEDULED_SHIFT_MISSING_SAMSARA warnings.
    assert prev_a.preview.yellow_count == 10
    assert {i.code for i in prev_a.preview.issues} == {
        "SCHEDULED_SHIFT_MISSING_SAMSARA"
    }

    # Cross-manager replay: Manager B attempts to commit Manager A's preview fingerprint -> rejected!
    epoch_before = get_samsara_import_cache_epoch()
    counts_before_replay = await _snapshot_table_counts(db_file)
    with pytest.raises(SamsaraImportStalePreviewError):
        await commit_samsara_import(
            upload_a,
            acknowledgement=SamsaraImportAcknowledgement(
                reviewed_preview_fingerprint=prev_a.preview.preview_fingerprint,
                explicitly_acknowledged=True,
                acknowledged_yellow_issue_ids=prev_a.preview.yellow_issue_ids,
            ),
            auth_context=_MGR_B,
            selected_window=win,
            drivers=drivers,
            as_of_date=as_of,
            session_factory=factory,
        )
    assert get_samsara_import_cache_epoch() == epoch_before
    assert await _snapshot_table_counts(db_file) == counts_before_replay

    # Manager B concurrently updates ranking policy -> invalidates Manager A's preview!
    cur_pol = await get_ranking_policy(auth_context=_MGR_B, session_factory=factory)
    await update_ranking_policy(
        replace(cur_pol, driving_target_minutes=395),
        auth_context=_MGR_B,
        drivers=drivers,
        as_of_date=as_of,
        session_factory=factory,
    )
    counts_before_stale_import = await _snapshot_table_counts(db_file)
    epoch_before_stale_import = get_samsara_import_cache_epoch()
    with pytest.raises(SamsaraImportStalePreviewError) as exc_info:
        await commit_samsara_import(
            upload_a,
            acknowledgement=SamsaraImportAcknowledgement(
                reviewed_preview_fingerprint=prev_a.preview.preview_fingerprint,
                explicitly_acknowledged=True,
                acknowledged_yellow_issue_ids=prev_a.preview.yellow_issue_ids,
            ),
            auth_context=_MGR_A,
            selected_window=win,
            drivers=drivers,
            as_of_date=as_of,
            session_factory=factory,
        )
    assert exc_info.value.fresh_preview is not None
    assert get_samsara_import_cache_epoch() == epoch_before_stale_import
    assert await _snapshot_table_counts(db_file) == counts_before_stale_import

    # Control retry with fresh preview succeeds durably on brand-new NullPool reopen!
    fresh_prev_a = await build_samsara_import_preview(
        upload_a,
        auth_context=_MGR_A,
        selected_window=win,
        drivers=drivers,
        as_of_date=as_of,
        session_factory=factory,
    )
    commit_ok = await commit_samsara_import(
        upload_a,
        acknowledgement=SamsaraImportAcknowledgement(
            reviewed_preview_fingerprint=fresh_prev_a.preview.preview_fingerprint,
            explicitly_acknowledged=True,
            acknowledged_yellow_issue_ids=fresh_prev_a.preview.yellow_issue_ids,
        ),
        auth_context=_MGR_A,
        selected_window=win,
        drivers=drivers,
        as_of_date=as_of,
        session_factory=factory,
    )
    assert commit_ok.committed is True
    assert get_samsara_import_cache_epoch() == epoch_before_stale_import + 1
    assert (await _snapshot_table_counts(db_file))["samsara_shift_records"] == 3

    # 2. Shadow activation stale consent + cross-manager replay rejection
    comp_a = await compute_scorecard_mode_comparison(
        drivers,
        auth_context=_MGR_A,
        as_of_date=as_of,
        session_factory=factory,
    )
    # Manager B replays Manager A's comparison fingerprint -> rejected!
    counts_before_act = await _snapshot_table_counts(db_file)
    with pytest.raises(StaleActivationComparisonError):
        await activate_scorecard_ranking_inputs(
            drivers,
            reviewed_fingerprint=comp_a.comparison_fingerprint,
            auth_context=_MGR_B,
            as_of_date=as_of,
            session_factory=factory,
        )
    assert await _snapshot_table_counts(db_file) == counts_before_act

    # Manager B creates an exception on Alpha -> invalidates Manager A's shadow comparison!
    alpha_id = CanonicalDriverIdentity.for_scheduler("Alpha")
    exc_b = await create_performance_exception(
        driver_identity=alpha_id,
        shift_date=date(2026, 12, 10),
        category=PerformanceExceptionCategory.VEHICLE_FAILURE,
        notes="Manager B created exception",
        auth_context=_MGR_B,
        session_factory=factory,
    )
    assert exc_b.exception_id is not None
    counts_after_exc_b = await _snapshot_table_counts(db_file)
    with pytest.raises(StaleActivationComparisonError):
        await activate_scorecard_ranking_inputs(
            drivers,
            reviewed_fingerprint=comp_a.comparison_fingerprint,
            auth_context=_MGR_A,
            as_of_date=as_of,
            session_factory=factory,
        )
    assert await _snapshot_table_counts(db_file) == counts_after_exc_b
    async with _open_brand_new_nullpool_factory(db_file) as fresh_factory:
        pol_check = await get_ranking_policy(
            auth_context=_MGR_A, session_factory=fresh_factory
        )
        assert pol_check.use_scorecard_ranking_inputs is False

    # Control retry with fresh comparison activates durably!
    comp_a_fresh = await compute_scorecard_mode_comparison(
        drivers,
        auth_context=_MGR_A,
        as_of_date=as_of,
        session_factory=factory,
    )
    act_ok = await activate_scorecard_ranking_inputs(
        drivers,
        reviewed_fingerprint=comp_a_fresh.comparison_fingerprint,
        auth_context=_MGR_A,
        as_of_date=as_of,
        session_factory=factory,
    )
    assert act_ok.policy.use_scorecard_ranking_inputs is True
    async with _open_brand_new_nullpool_factory(db_file) as fresh_factory:
        assert (
            await get_ranking_policy(auth_context=_MGR_A, session_factory=fresh_factory)
        ).use_scorecard_ranking_inputs is True

    # 3. Exception optimistic lock conflict (Manager B updates v1->v2; Manager A stale update & soft-delete fail!)
    exc_v2 = await update_performance_exception(
        exc_b.exception_id,
        expected_version=1,
        notes="Manager B edited to v2",
        auth_context=_MGR_B,
        session_factory=factory,
    )
    assert exc_v2.version == 2
    counts_exc_v2 = await _snapshot_table_counts(db_file)

    with pytest.raises(PerformanceConflictError):
        await update_performance_exception(
            exc_b.exception_id,
            expected_version=1,
            notes="Manager A stale overwrite",
            auth_context=_MGR_A,
            session_factory=factory,
        )
    with pytest.raises(PerformanceConflictError):
        await soft_delete_performance_exception(
            exc_b.exception_id,
            expected_version=1,
            notes="Manager A stale delete",
            auth_context=_MGR_A,
            session_factory=factory,
        )
    assert await _snapshot_table_counts(db_file) == counts_exc_v2
    async with _open_brand_new_nullpool_factory(db_file) as fresh_factory:
        reloaded_exc = await get_performance_exception(
            exc_b.exception_id, auth_context=_MGR_A, session_factory=fresh_factory
        )
        assert reloaded_exc is not None
        assert reloaded_exc.version == 2
        assert reloaded_exc.notes == "Manager B edited to v2"

    # Control retry with current version=2 succeeds cleanly
    exc_v3 = await update_performance_exception(
        exc_b.exception_id,
        expected_version=2,
        notes="Manager A fresh v3 update",
        auth_context=_MGR_A,
        session_factory=factory,
    )
    assert exc_v3.version == 3

    # 4. Coaching optimistic lock conflict (Manager B updates v1->v2; Manager A stale v1 fails!)
    coach_v1, _ = await create_coaching_record(
        driver_identity=alpha_id,
        coaching_date=date(2026, 12, 18),
        agreed_objectives="Initial objective",
        manager_notes="Private note v1",
        status=CoachingStatus.OPEN,
        auth_context=_MGR_A,
        session_factory=factory,
    )
    assert coach_v1.coaching_id is not None
    coach_v2 = await update_coaching_record(
        coach_v1.coaching_id,
        expected_version=1,
        status=CoachingStatus.IN_PROGRESS,
        agreed_objectives="Manager B updated objective",
        auth_context=_MGR_B,
        session_factory=factory,
    )
    assert coach_v2.version == 2
    counts_coach_v2 = await _snapshot_table_counts(db_file)
    with pytest.raises(PerformanceConflictError):
        await update_coaching_record(
            coach_v1.coaching_id,
            expected_version=1,
            agreed_objectives="Manager A stale objective",
            auth_context=_MGR_A,
            session_factory=factory,
        )
    assert await _snapshot_table_counts(db_file) == counts_coach_v2
    async with _open_brand_new_nullpool_factory(db_file) as fresh_factory:
        reloaded_coach = await get_coaching_record(
            coach_v1.coaching_id, auth_context=_MGR_A, session_factory=fresh_factory
        )
        assert reloaded_coach is not None
        assert reloaded_coach.version == 2
        assert reloaded_coach.agreed_objectives == "Manager B updated objective"

    # Control retry with version=2 succeeds cleanly
    coach_v3 = await update_coaching_record(
        coach_v1.coaching_id,
        expected_version=2,
        status=CoachingStatus.COMPLETED,
        agreed_objectives="Manager A completed objective",
        auth_context=_MGR_A,
        session_factory=factory,
    )
    assert coach_v3.version == 3

    # 5. Attendance reclassification two-session race (Manager B reclassifies -> Manager A stale expected_is_excused fails!)
    co_resp = await _execute_mark_slot_called_out(
        day_idx=0,
        vehicle_id="101",
        shift="Morning",
        driver_name="Alpha",
        vacate_to_open=False,
        is_excused=False,
        incident_category="unexcused_callout",
        auth_context=_MGR_A,
    )
    td_row = await _db_record_tardiness(
        calendar_date_iso="2026-12-07",
        driver_name="Alpha",
        vehicle_id="101",
        shift_key="Morning",
        day_idx=1,
        day_label="Mon",
        week_of="2026-12-06",
        is_excused=False,
        incident_category="unexcused_tardy",
        minutes_late=15,
        auth_context=_MGR_A,
    )
    # Manager B reclassifies both to excused
    await reclassify_attendance_incident(
        incident_kind="callout",
        record_id=co_resp.id,
        is_excused=True,
        incident_category="excused_sick",
        expected_is_excused=False,
        auth_context=_MGR_B,
        session_factory=factory,
    )
    await reclassify_attendance_incident(
        incident_kind="tardiness",
        record_id=int(td_row["id"]),
        is_excused=True,
        incident_category="excused_tardy",
        expected_is_excused=False,
        auth_context=_MGR_B,
        session_factory=factory,
    )

    # Manager A submits stale reclassification expecting is_excused=False -> PerformanceConflictError!
    with pytest.raises(PerformanceConflictError):
        await reclassify_attendance_incident(
            incident_kind="callout",
            record_id=co_resp.id,
            is_excused=True,
            incident_category="excused_pto",
            expected_is_excused=False,
            auth_context=_MGR_A,
            session_factory=factory,
        )
    with pytest.raises(PerformanceConflictError):
        await reclassify_attendance_incident(
            incident_kind="tardiness",
            record_id=int(td_row["id"]),
            is_excused=False,
            incident_category="unexcused_tardy",
            expected_is_excused=False,
            auth_context=_MGR_A,
            session_factory=factory,
        )
    # Brand-new NullPool reopen confirms Manager B's classifications stayed intact!
    async with (
        _open_brand_new_nullpool_factory(db_file) as fresh_factory,
        fresh_factory() as fresh_db,
    ):
        co_orm = (
            await fresh_db.execute(
                select(CallOutRecordORM).where(CallOutRecordORM.id == co_resp.id)
            )
        ).scalar_one()
        td_orm = (
            await fresh_db.execute(
                select(TardinessRecordORM).where(
                    TardinessRecordORM.id == int(td_row["id"])
                )
            )
        ).scalar_one()
        assert co_orm.is_excused is True and co_orm.incident_category == "excused_sick"
        assert td_orm.is_excused is True and td_orm.incident_category == "excused_tardy"


# =============================================================================
# TEST 2: Samsara Import Interrupted FIRST / MIDDLE / LAST Writes + Retry Control
# =============================================================================


@pytest.mark.asyncio
async def test_41b_samsara_import_interrupted_first_middle_last_writes_and_retry_control(
    isolated_nullpool_db: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """Aborts real 104-shift fixture import at FIRST, MIDDLE, and LAST tables; proves exact rollback & clean retry."""
    db_file, _engine, factory = isolated_nullpool_db
    roster = _make_fixture_roster_drivers()
    await _seed_roster_and_schedule(factory, drivers=roster)

    uploads = [
        RawCsvUpload("drivers.csv", (FIXTURE_DIR / "drivers.csv").read_bytes()),
        RawCsvUpload("shifts.csv", (FIXTURE_DIR / "shifts.csv").read_bytes()),
        RawCsvUpload("hub.csv", (FIXTURE_DIR / "hub.csv").read_bytes()),
    ]
    prev_0 = await build_samsara_import_preview(
        uploads,
        auth_context=_MGR_A,
        selected_window=_FIXTURE_WINDOW,
        drivers=roster,
        as_of_date=_FIXTURE_AS_OF,
        session_factory=factory,
    )
    d18_cand = next(
        c for c in prev_0.preview.identity_candidates if c.external_samsara_id == "D18"
    )
    d18_dec = (
        IdentityDecision(
            source_identity_key=d18_cand.source_identity_key,
            action=IdentityResolutionAction.ARCHIVE,
            archived_display_label="Fixture Driver 18",
            external_samsara_id="D18",
        ),
    )
    prev_ok = await build_samsara_import_preview(
        uploads,
        auth_context=_MGR_A,
        selected_window=_FIXTURE_WINDOW,
        identity_decisions=d18_dec,
        drivers=roster,
        as_of_date=_FIXTURE_AS_OF,
        session_factory=factory,
    )
    assert prev_ok.preview.highest_severity is PreviewSeverity.GREEN_BLUE
    ack = SamsaraImportAcknowledgement(
        reviewed_preview_fingerprint=prev_ok.preview.preview_fingerprint,
        explicitly_acknowledged=False,
        acknowledged_yellow_issue_ids=(),
    )

    baseline_counts = await _snapshot_table_counts(db_file)
    baseline_epoch = get_samsara_import_cache_epoch()

    # Interrupt FIRST, MIDDLE (shifts, revisions, summaries), and LAST (ranking_snapshots) writes!
    interruption_targets: tuple[tuple[str, str], ...] = (
        ("trg_abort_import_first_batch", "samsara_import_batches"),
        ("trg_abort_import_mid_shifts", "samsara_shift_records"),
        ("trg_abort_import_mid_revs", "samsara_shift_revisions"),
        ("trg_abort_import_mid_sums", "samsara_driver_summaries"),
        ("trg_abort_import_last_snap", "ranking_snapshots"),
    )
    for trg_name, tbl_name in interruption_targets:
        await _install_abort_trigger(
            db_file,
            trigger_name=trg_name,
            table_name=tbl_name,
            operation="INSERT",
            message=f"abort on {tbl_name}",
        )
        try:
            with pytest.raises((IntegrityError, OperationalError)):
                await commit_samsara_import(
                    uploads,
                    acknowledgement=ack,
                    auth_context=_MGR_A,
                    selected_window=_FIXTURE_WINDOW,
                    identity_decisions=d18_dec,
                    drivers=roster,
                    as_of_date=_FIXTURE_AS_OF,
                    session_factory=factory,
                )
        finally:
            await _drop_trigger(db_file, trg_name)

        # Brand-new NullPool reopen proves EXACT full-schema rollback & unchanged cache epoch!
        assert await _snapshot_table_counts(db_file) == baseline_counts, (
            f"Partial writes leaked after aborting {tbl_name}!"
        )
        assert get_samsara_import_cache_epoch() == baseline_epoch

    # Successful retry control after triggers dropped -> commits durably!
    res = await commit_samsara_import(
        uploads,
        acknowledgement=ack,
        auth_context=_MGR_A,
        selected_window=_FIXTURE_WINDOW,
        identity_decisions=d18_dec,
        drivers=roster,
        as_of_date=_FIXTURE_AS_OF,
        session_factory=factory,
    )
    assert res.committed is True
    assert res.inserted_shift_count == 104
    assert res.ranking_snapshot is not None
    assert res.ranking_snapshot.cause == CAUSE_SAMSARA_IMPORT
    assert get_samsara_import_cache_epoch() == baseline_epoch + 1

    post_commit_counts = await _snapshot_table_counts(db_file)
    assert post_commit_counts["samsara_import_batches"] == 1
    assert post_commit_counts["performance_archived_drivers"] == 1
    assert post_commit_counts["samsara_shift_records"] == 104
    assert post_commit_counts["samsara_shift_revisions"] == 104
    assert post_commit_counts["ranking_snapshots"] == 1

    # Idempotency control: repeating the exact committed batch (even renamed) writes NOTHING!
    renamed_uploads = [
        RawCsvUpload("dup_drivers.csv", uploads[0].content),
        RawCsvUpload("dup_shifts.csv", uploads[1].content),
        RawCsvUpload("dup_hub.csv", uploads[2].content),
    ]
    dup_prev = await build_samsara_import_preview(
        renamed_uploads,
        auth_context=_MGR_A,
        selected_window=_FIXTURE_WINDOW,
        drivers=roster,
        as_of_date=_FIXTURE_AS_OF,
        session_factory=factory,
    )
    dup_res = await commit_samsara_import(
        renamed_uploads,
        acknowledgement=SamsaraImportAcknowledgement(
            reviewed_preview_fingerprint=dup_prev.preview.preview_fingerprint,
            explicitly_acknowledged=False,
            acknowledged_yellow_issue_ids=(),
        ),
        auth_context=_MGR_A,
        selected_window=_FIXTURE_WINDOW,
        drivers=roster,
        as_of_date=_FIXTURE_AS_OF,
        session_factory=factory,
    )
    assert dup_res.is_noop_duplicate is True
    assert dup_res.ranking_snapshot is None
    assert await _snapshot_table_counts(db_file) == post_commit_counts


# =============================================================================
# TEST 3: Samsara Reversal Interrupted MIDDLE / LAST Writes + Retry & Idempotency
# =============================================================================


@pytest.mark.asyncio
async def test_41b_samsara_reversal_interrupted_middle_last_writes_retry_and_idempotency(
    isolated_nullpool_db: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """Aborts Batch B & Batch A reversals mid/last-write; proves full rollback, safe retry & idempotency."""
    db_file, _engine, factory = isolated_nullpool_db
    drivers = [_make_driver("Alpha", shift_type="Morning")]
    await _seed_roster_and_schedule(factory, drivers=drivers)
    win = DateWindow(start_date=date(2026, 12, 9), end_date=date(2026, 12, 15))
    as_of = date(2026, 12, 16)

    # Commit Batch A (insert SH-REV-1 @ 06:30) with explicit alias mapping so mapping persists
    upload_a = [
        RawCsvUpload(
            "rev_a.csv",
            _make_csv_bytes(
                _CSV2_HEADERS,
                [
                    _make_shift_row(
                        driver_name="Alpha Alias",
                        shift_date="2026-12-10",
                        drive_hm="06:30",
                        duty_hm="07:34",
                        break_hm="01:04",
                        speed_hm="00:01",
                        tracked_hm="06:30",
                        driver_id="DRV-AL",
                        shift_id="SH-REV-1",
                    )
                ],
            ),
        )
    ]
    prev_a0 = await build_samsara_import_preview(
        upload_a,
        auth_context=_MGR_A,
        selected_window=win,
        drivers=drivers,
        as_of_date=as_of,
        session_factory=factory,
    )
    cand_a = next(
        c
        for c in prev_a0.preview.identity_candidates
        if c.external_samsara_id == "DRV-AL"
    )
    map_dec = (
        IdentityDecision(
            source_identity_key=cand_a.source_identity_key,
            action=IdentityResolutionAction.MAP,
            target_scheduler_driver_name="Alpha",
            external_samsara_id="DRV-AL",
        ),
    )
    prev_a = await build_samsara_import_preview(
        upload_a,
        auth_context=_MGR_A,
        selected_window=win,
        identity_decisions=map_dec,
        drivers=drivers,
        as_of_date=as_of,
        session_factory=factory,
    )
    commit_a = await commit_samsara_import(
        upload_a,
        acknowledgement=SamsaraImportAcknowledgement(
            reviewed_preview_fingerprint=prev_a.preview.preview_fingerprint,
            explicitly_acknowledged=False,
            acknowledged_yellow_issue_ids=(),
        ),
        auth_context=_MGR_A,
        selected_window=win,
        identity_decisions=map_dec,
        drivers=drivers,
        as_of_date=as_of,
        session_factory=factory,
    )
    assert commit_a.batch_id is not None
    batch_a_id = commit_a.batch_id

    # Commit Batch B (update SH-REV-1 @ 06:45 -> version=2)
    upload_b = [
        RawCsvUpload(
            "rev_b.csv",
            _make_csv_bytes(
                _CSV2_HEADERS,
                [
                    _make_shift_row(
                        driver_name="Alpha Alias",
                        shift_date="2026-12-10",
                        drive_hm="06:45",
                        duty_hm="07:49",
                        break_hm="01:04",
                        speed_hm="00:01",
                        tracked_hm="06:45",
                        driver_id="DRV-AL",
                        shift_id="SH-REV-1",
                    )
                ],
            ),
        )
    ]
    prev_b = await build_samsara_import_preview(
        upload_b,
        auth_context=_MGR_A,
        selected_window=win,
        drivers=drivers,
        as_of_date=as_of,
        session_factory=factory,
    )
    commit_b = await commit_samsara_import(
        upload_b,
        acknowledgement=SamsaraImportAcknowledgement(
            reviewed_preview_fingerprint=prev_b.preview.preview_fingerprint,
            explicitly_acknowledged=True,
            acknowledged_yellow_issue_ids=tuple(
                i.issue_id
                for i in prev_b.preview.issues
                if i.severity is PreviewSeverity.YELLOW
            ),
        ),
        auth_context=_MGR_A,
        selected_window=win,
        drivers=drivers,
        as_of_date=as_of,
        session_factory=factory,
    )
    assert commit_b.batch_id is not None
    batch_b_id = commit_b.batch_id

    # Attach manual exception + coaching + frozen review to SH-REV-1
    async with factory() as db:
        sh_row = (
            await db.execute(
                select(SamsaraShiftRecordORM).where(
                    SamsaraShiftRecordORM.samsara_shift_id == "SH-REV-1"
                )
            )
        ).scalar_one()
        sh_id = int(sh_row.id)
        sh_key = str(sh_row.natural_shift_key)

    alpha_id = CanonicalDriverIdentity.for_scheduler("Alpha")
    manual_exc = await create_performance_exception(
        driver_identity=alpha_id,
        shift_date=date(2026, 12, 10),
        category=PerformanceExceptionCategory.VEHICLE_FAILURE,
        linked_shift_record_id=sh_id,
        linked_logical_shift_key=sh_key,
        notes="Survives interrupted & successful reversal",
        auth_context=_MGR_A,
        session_factory=factory,
    )
    manual_coach, manual_rev = await create_coaching_record(
        driver_identity=alpha_id,
        coaching_date=date(2026, 12, 15),
        agreed_objectives="Survives reversal",
        manager_notes="Private note survives reversal",
        attach_review_window=win,
        as_of_date=as_of,
        auth_context=_MGR_A,
        session_factory=factory,
    )
    assert manual_rev is not None

    # Interrupt Batch B reversal at MIDDLE (UPDATE samsara_shift_records) and LAST (INSERT ranking_snapshots)
    counts_pre_rev_b = await _snapshot_table_counts(db_file)
    epoch_pre_rev_b = get_samsara_import_cache_epoch()
    for trg_name, tbl_name, op in (
        ("trg_abort_rev_b_mid_shift", "samsara_shift_records", "UPDATE"),
        ("trg_abort_rev_b_last_snap", "ranking_snapshots", "INSERT"),
    ):
        await _install_abort_trigger(
            db_file,
            trigger_name=trg_name,
            table_name=tbl_name,
            operation=op,
            message=f"abort reversal on {tbl_name}",
        )
        try:
            with pytest.raises((IntegrityError, OperationalError)):
                await reverse_samsara_import_batch(
                    batch_b_id,
                    auth_context=_MGR_A,
                    drivers=drivers,
                    as_of_date=as_of,
                    session_factory=factory,
                )
        finally:
            await _drop_trigger(db_file, trg_name)

        # Brand-new NullPool reopen verifies FULL rollback!
        assert await _snapshot_table_counts(db_file) == counts_pre_rev_b
        assert get_samsara_import_cache_epoch() == epoch_pre_rev_b
        async with (
            _open_brand_new_nullpool_factory(db_file) as fresh_factory,
            fresh_factory() as fresh_db,
        ):
            b_orm = (
                await fresh_db.execute(
                    select(SamsaraImportBatchORM).where(
                        SamsaraImportBatchORM.id == batch_b_id
                    )
                )
            ).scalar_one()
            s_orm = (
                await fresh_db.execute(
                    select(SamsaraShiftRecordORM).where(
                        SamsaraShiftRecordORM.samsara_shift_id == "SH-REV-1"
                    )
                )
            ).scalar_one()
            assert b_orm.status == "committed"
            assert s_orm.version == 2
            assert s_orm.driving_seconds == 405 * 60

    # Drop triggers -> retry Batch B reversal succeeds durably!
    rev_b = await reverse_samsara_import_batch(
        batch_b_id,
        auth_context=_MGR_A,
        drivers=drivers,
        as_of_date=as_of,
        session_factory=factory,
    )
    assert rev_b.reversed is True
    assert rev_b.ranking_snapshot is not None
    assert rev_b.ranking_snapshot.cause == CAUSE_SAMSARA_REVERSAL
    assert get_samsara_import_cache_epoch() == epoch_pre_rev_b + 1

    # Interrupt Batch A reversal at LAST write (ranking_snapshots INSERT) -> full rollback!
    counts_pre_rev_a = await _snapshot_table_counts(db_file)
    epoch_pre_rev_a = get_samsara_import_cache_epoch()
    await _install_abort_trigger(
        db_file,
        trigger_name="trg_abort_rev_a_last_snap",
        table_name="ranking_snapshots",
        operation="INSERT",
        message="abort batch A reversal snapshot",
    )
    try:
        with pytest.raises((IntegrityError, OperationalError)):
            await reverse_samsara_import_batch(
                batch_a_id,
                auth_context=_MGR_A,
                drivers=drivers,
                as_of_date=as_of,
                session_factory=factory,
            )
    finally:
        await _drop_trigger(db_file, "trg_abort_rev_a_last_snap")

    assert await _snapshot_table_counts(db_file) == counts_pre_rev_a
    assert get_samsara_import_cache_epoch() == epoch_pre_rev_a

    # Drop trigger -> retry Batch A reversal succeeds durably + idempotent repeat undo!
    rev_a = await reverse_samsara_import_batch(
        batch_a_id,
        auth_context=_MGR_A,
        drivers=drivers,
        as_of_date=as_of,
        session_factory=factory,
    )
    assert rev_a.reversed is True
    assert len(rev_a.deleted_shift_ids) == 1
    assert get_samsara_import_cache_epoch() == epoch_pre_rev_a + 1

    counts_post_rev_a = await _snapshot_table_counts(db_file)
    rev_a_repeat = await reverse_samsara_import_batch(
        batch_a_id,
        auth_context=_MGR_A,
        drivers=drivers,
        as_of_date=as_of,
        session_factory=factory,
    )
    assert rev_a_repeat.is_already_rolled_back is True
    assert rev_a_repeat.ranking_snapshot is None
    assert await _snapshot_table_counts(db_file) == counts_post_rev_a

    # Brand-new NullPool reopen verifies manual edits, mappings & immutable snapshots survived!
    async with _open_brand_new_nullpool_factory(db_file) as fresh_factory:
        excs = await list_performance_exceptions(
            driver_key=alpha_id.canonical_key,
            auth_context=_MGR_A,
            session_factory=fresh_factory,
        )
        assert len(excs) == 1
        assert excs[0].exception_id == manual_exc.exception_id
        assert excs[0].linked_logical_shift_key == sh_key
        assert excs[0].linked_shift_record_id is None
        coaches = await list_coaching_records(
            driver_key=alpha_id.canonical_key,
            auth_context=_MGR_A,
            session_factory=fresh_factory,
        )
        assert len(coaches) == 1 and coaches[0].coaching_id == manual_coach.coaching_id
        revs = await list_performance_review_snapshots(
            driver_key=alpha_id.canonical_key,
            auth_context=_MGR_A,
            session_factory=fresh_factory,
        )
        assert len(revs) == 1 and revs[0].snapshot_id == manual_rev.snapshot_id
        assert counts_post_rev_a["samsara_driver_mappings"] == 1
        assert counts_post_rev_a["samsara_shift_records"] == 0
        snaps = await list_ranking_snapshots(
            auth_context=_MGR_A, session_factory=fresh_factory
        )
        assert len(snaps) == 4  # 2 imports + 2 reversals


# =============================================================================
# TEST 4: Coaching + Review, Exception + Audit, Activation / Deactivation Aborts
# =============================================================================


@pytest.mark.asyncio
async def test_41b_coaching_attached_review_exception_audit_and_activation_interrupted_writes(
    isolated_nullpool_db: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """Proves atomic rollback on second-write triggers for coaching, exceptions, and mode switches."""
    db_file, _engine, factory = isolated_nullpool_db
    drivers = [_make_driver("Alpha", shift_type="Morning")]
    await _seed_roster_and_schedule(
        factory,
        drivers=drivers,
        policy=RankingPolicyConfig(
            enabled=True,
            legacy_review_acknowledged=True,
            use_scorecard_ranking_inputs=False,
        ),
    )
    alpha_id = CanonicalDriverIdentity.for_scheduler("Alpha")
    win = DateWindow(start_date=date(2026, 12, 9), end_date=date(2026, 12, 22))
    as_of = date(2026, 12, 22)

    # --- 1. Coaching + attached frozen review: abort on performance_review_snapshots INSERT ---
    counts_pre_coach = await _snapshot_table_counts(db_file)
    await _install_abort_trigger(
        db_file,
        trigger_name="trg_abort_review_snap",
        table_name="performance_review_snapshots",
        operation="INSERT",
        message="abort attached frozen review",
    )
    try:
        with pytest.raises((IntegrityError, OperationalError)):
            await create_coaching_record(
                driver_identity=alpha_id,
                coaching_date=date(2026, 12, 18),
                agreed_objectives="Must NOT leave orphaned coaching row",
                manager_notes="Private note",
                attach_review_window=win,
                as_of_date=as_of,
                auth_context=_MGR_A,
                session_factory=factory,
            )
    finally:
        await _drop_trigger(db_file, "trg_abort_review_snap")

    # Brand-new NullPool reopen proves 0 orphaned driver_coaching_records!
    assert await _snapshot_table_counts(db_file) == counts_pre_coach

    # Drop trigger -> retry control creates coaching + attached review atomically!
    coach_ok, rev_ok = await create_coaching_record(
        driver_identity=alpha_id,
        coaching_date=date(2026, 12, 18),
        agreed_objectives="Durable coaching with attached review",
        manager_notes="Private note",
        attach_review_window=win,
        as_of_date=as_of,
        auth_context=_MGR_A,
        session_factory=factory,
    )
    assert coach_ok.coaching_id is not None
    assert rev_ok is not None and rev_ok.snapshot_id is not None
    assert coach_ok.attached_review_snapshot_id == rev_ok.snapshot_id
    post_coach_counts = await _snapshot_table_counts(db_file)
    assert post_coach_counts["driver_coaching_records"] == 1
    assert post_coach_counts["performance_review_snapshots"] == 1

    # --- 2. Exception + audit log: abort on performance_exception_audit_logs INSERT (create & update) ---
    await _install_abort_trigger(
        db_file,
        trigger_name="trg_abort_exc_audit_create",
        table_name="performance_exception_audit_logs",
        operation="INSERT",
        message="abort exception audit create",
    )
    try:
        with pytest.raises((IntegrityError, OperationalError)):
            await create_performance_exception(
                driver_identity=alpha_id,
                shift_date=date(2026, 12, 12),
                category=PerformanceExceptionCategory.VEHICLE_FAILURE,
                notes="Must NOT leave orphaned exception",
                auth_context=_MGR_A,
                session_factory=factory,
            )
    finally:
        await _drop_trigger(db_file, "trg_abort_exc_audit_create")

    assert await _snapshot_table_counts(db_file) == post_coach_counts

    # Retry create succeeds cleanly
    exc_ok = await create_performance_exception(
        driver_identity=alpha_id,
        shift_date=date(2026, 12, 12),
        category=PerformanceExceptionCategory.VEHICLE_FAILURE,
        notes="Original durable note",
        auth_context=_MGR_A,
        session_factory=factory,
    )
    assert exc_ok.exception_id is not None
    counts_after_exc_create = await _snapshot_table_counts(db_file)

    # Abort update's audit log insert -> exception stays at version=1 with original note!
    await _install_abort_trigger(
        db_file,
        trigger_name="trg_abort_exc_audit_update",
        table_name="performance_exception_audit_logs",
        operation="INSERT",
        message="abort exception audit update",
    )
    try:
        with pytest.raises((IntegrityError, OperationalError)):
            await update_performance_exception(
                exc_ok.exception_id,
                expected_version=1,
                notes="Uncommitted mutated note",
                auth_context=_MGR_A,
                session_factory=factory,
            )
    finally:
        await _drop_trigger(db_file, "trg_abort_exc_audit_update")

    assert await _snapshot_table_counts(db_file) == counts_after_exc_create
    async with _open_brand_new_nullpool_factory(db_file) as fresh_factory:
        unchanged_exc = await get_performance_exception(
            exc_ok.exception_id, auth_context=_MGR_A, session_factory=fresh_factory
        )
        assert unchanged_exc is not None
        assert unchanged_exc.version == 1
        assert unchanged_exc.notes == "Original durable note"

    # Retry update succeeds cleanly with 2 audit rows
    exc_v2 = await update_performance_exception(
        exc_ok.exception_id,
        expected_version=1,
        notes="Durable v2 note",
        auth_context=_MGR_A,
        session_factory=factory,
    )
    assert exc_v2.version == 2
    async with _open_brand_new_nullpool_factory(db_file) as fresh_factory:
        audits = await get_performance_exception_audit_logs(
            exc_ok.exception_id, auth_context=_MGR_A, session_factory=fresh_factory
        )
        assert [a.action for a in audits] == ["create", "update"]

    # --- 3. Reviewed activation & deactivation: abort on ranking_snapshots INSERT ---
    comp = await compute_scorecard_mode_comparison(
        drivers, auth_context=_MGR_A, as_of_date=as_of, session_factory=factory
    )
    counts_pre_act = await _snapshot_table_counts(db_file)
    await _install_abort_trigger(
        db_file,
        trigger_name="trg_abort_act_snap",
        table_name="ranking_snapshots",
        operation="INSERT",
        message="abort activation snapshot",
    )
    try:
        with pytest.raises((IntegrityError, OperationalError)):
            await activate_scorecard_ranking_inputs(
                drivers,
                reviewed_fingerprint=comp.comparison_fingerprint,
                auth_context=_MGR_A,
                as_of_date=as_of,
                session_factory=factory,
            )
    finally:
        await _drop_trigger(db_file, "trg_abort_act_snap")

    assert await _snapshot_table_counts(db_file) == counts_pre_act
    async with _open_brand_new_nullpool_factory(db_file) as fresh_factory:
        assert (
            await get_ranking_policy(auth_context=_MGR_A, session_factory=fresh_factory)
        ).use_scorecard_ranking_inputs is False

    # Retry activation succeeds durably
    act_ok = await activate_scorecard_ranking_inputs(
        drivers,
        reviewed_fingerprint=comp.comparison_fingerprint,
        auth_context=_MGR_A,
        as_of_date=as_of,
        session_factory=factory,
    )
    assert act_ok.policy.use_scorecard_ranking_inputs is True
    assert act_ok.snapshot is not None
    assert act_ok.snapshot.cause == CAUSE_MODE_ACTIVATION

    # Now abort deactivation on ranking_snapshots INSERT -> stays True!
    counts_pre_deact = await _snapshot_table_counts(db_file)
    await _install_abort_trigger(
        db_file,
        trigger_name="trg_abort_deact_snap",
        table_name="ranking_snapshots",
        operation="INSERT",
        message="abort deactivation snapshot",
    )
    try:
        with pytest.raises((IntegrityError, OperationalError)):
            await deactivate_scorecard_ranking_inputs(
                auth_context=_MGR_A,
                drivers=drivers,
                as_of_date=as_of,
                session_factory=factory,
            )
    finally:
        await _drop_trigger(db_file, "trg_abort_deact_snap")

    assert await _snapshot_table_counts(db_file) == counts_pre_deact
    async with _open_brand_new_nullpool_factory(db_file) as fresh_factory:
        assert (
            await get_ranking_policy(auth_context=_MGR_A, session_factory=fresh_factory)
        ).use_scorecard_ranking_inputs is True

    # Retry deactivation succeeds durably!
    deact_ok = await deactivate_scorecard_ranking_inputs(
        auth_context=_MGR_A,
        drivers=drivers,
        as_of_date=as_of,
        session_factory=factory,
    )
    assert deact_ok.policy.use_scorecard_ranking_inputs is False
    assert deact_ok.snapshot is not None
    assert deact_ok.snapshot.cause == CAUSE_MODE_DEACTIVATION
    async with _open_brand_new_nullpool_factory(db_file) as fresh_factory:
        assert (
            await get_ranking_policy(auth_context=_MGR_A, session_factory=fresh_factory)
        ).use_scorecard_ranking_inputs is False


# =============================================================================
# TEST 5: Original swarm_regression.py Behavioral Oracles on D-014a 9-Tab App
# =============================================================================


def test_41b_original_swarm_regression_oracles_matrix_rollback_and_two_session_quick_log(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Replays both original `swarm_regression.py` oracles against real `app.py` (D-014a 9-tab UI).

    Note: The external `swarm_regression.py` regression script checks
    `ranking_add_metric_key` directly on login before switching Tab 9's `perf_active_subview`
    radio from `"Hub Overview"` to `"Performance & Ranking Config"`. This test preserves both
    original behavioral oracles verbatim after navigating to `"Performance & Ranking Config"`:
    1. Matrix floor-save abort trigger -> explicit error, zero partial custom-metric write,
       followed by drop-trigger valid control save `(3, 85.0)`.
    2. Two-session Quick-Log `excused_sick` preservation across `callout_stats_include_future`
       toggles and a fresh session default resubmission check.
    """
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "fleet.manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "909090")
    monkeypatch.setenv("APP_ACCESS_PASSCODE", "fleet-demo")
    monkeypatch.setenv("GEMINI_SWAP_ENABLED", "false")
    _forbid_external_network(monkeypatch)

    db_file = tmp_path / "swarm_oracle_d014a.db"
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    monkeypatch.setenv("LOCAL_DEV_DATABASE_URL", db_url)

    today = date.today()
    dates = CycleDateConfig(
        week1_start=today - timedelta(days=(today.weekday() + 1) % 7),
        cycle_length_days=14,
    )
    params = SystemConstraintParams()
    cfg = SolverConfig(
        time_limit_seconds=4.0, num_search_workers=4, use_rank_priority_mode=False
    )
    drivers, fleet = get_default_drivers(), get_default_fleet()
    schedule = solve_schedule(
        drivers=drivers,
        fleet=fleet,
        system_params=params,
        cycle_dates=dates,
        config=cfg,
    )
    assert schedule.assignments

    ctx = AuthContext(
        role="manager",
        passcode_verified=True,
        manager_email="fleet.manager@example.com",
    )

    async def _seed_app_db() -> None:
        eng, fac = _create_nullpool_engine(db_file)
        try:
            async with eng.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            async with fac() as session:
                await ensure_app_passcode_seeded("fleet-demo", session=session)
                await update_ranking_policy(
                    RankingPolicyConfig(enabled=True, legacy_review_acknowledged=False),
                    session=session,
                    auth_context=ctx,
                )
                await save_persistent_app_state(
                    fleet=fleet,
                    drivers=drivers,
                    system_params=params,
                    cycle_dates=dates,
                    config=cfg,
                    schedule_result=schedule,
                    session=session,
                    auth_context=ctx,
                )
                await session.commit()
        finally:
            await eng.dispose()

    reset_engine_cache()
    asyncio.run(_seed_app_db())

    def _sql(query: str, *parameters: Any) -> list[tuple[Any, ...]]:
        with closing(sqlite3.connect(db_file, timeout=8)) as conn, conn:
            return conn.execute(query, parameters).fetchall()

    def _login_to_ranking_config() -> AppTest:
        app = AppTest.from_file(str(REPO_ROOT / "app.py"), default_timeout=60).run()
        assert list(app.exception) == []
        app.text_input(key="entry_mgr_email_input").set_value(
            "fleet.manager@example.com"
        )
        app.text_input(key="entry_mgr_pin_input").set_value("909090")
        next(b for b in app.button if "Unlock Manager Mode" in b.label).click().run()
        assert list(app.exception) == []
        assert any(t.label == "📈 Performance & Rankings" for t in app.tabs)
        app.radio(key="perf_active_subview").set_value(
            "Performance & Ranking Config"
        ).run()
        assert list(app.exception) == []
        return app

    try:
        # --- Oracle 1: Rejected floor save rolls back custom metric + valid control succeeds ---
        app = _login_to_ranking_config()
        app.text_input(key="ranking_add_metric_key").input("audit_score")
        app.text_input(key="ranking_add_metric_name").input("Audit Score")
        app.button(key="ranking_btn_add_metric").click().run()
        assert list(app.exception) == []

        def _matrix() -> list[tuple[Any, ...]]:
            return _sql(
                "SELECT hard_min_wkly, (SELECT numeric_value FROM driver_ranking_values "
                "WHERE driver_name='Alex' AND metric_key='audit_score') "
                "FROM driver_profiles WHERE name='Alex'"
            )

        def _save_matrix(target_app: AppTest, score: int) -> None:
            df = next(
                v.value
                for v in target_app.dataframe
                if v.key == "ranking_driver_matrix_editor"
            )
            assert "audit_score" in df.columns
            row = df["Driver Name"].tolist().index("Alex")
            target_app.session_state["ranking_driver_matrix_editor"] = {
                "edited_rows": {row: {"Hard Floor": 3, "audit_score": score}},
                "added_rows": [],
                "deleted_rows": [],
            }
            target_app.button(key="ranking_btn_save_matrix").click().run()
            assert list(target_app.exception) == []

        baseline = _matrix()
        assert baseline == [(2, None)]
        for op in ("INSERT", "UPDATE"):
            _sql(
                f"CREATE TRIGGER reject_floor_{op} BEFORE {op} ON driver_profiles "
                "WHEN NEW.name='Alex' AND NEW.hard_min_wkly=3 "
                "BEGIN SELECT RAISE(ABORT, 'simulated roster failure'); END"
            )
        try:
            _save_matrix(app, 77)
            failed = _matrix()
            assert failed == baseline, f"Partial matrix write leaked: {failed}"
            err_msgs = [
                x.value for x in app.error if "same-day conflict" not in x.value.lower()
            ]
            assert bool(err_msgs), "Expected explicit error after rejected floor save"
        finally:
            for op in ("INSERT", "UPDATE"):
                _sql(f"DROP TRIGGER IF EXISTS reject_floor_{op}")

        control = _login_to_ranking_config()
        _save_matrix(control, 85)
        control.run()
        assert list(control.exception) == []
        assert _matrix() == [(3, 85.0)]

        # --- Oracle 2: Two-session Quick-Log excuse preservation across future-date filter ---
        raw_qdate = control.date_input(key="stats_daily_quick_log_date").value
        assert isinstance(raw_qdate, date)
        qdate = raw_qdate + timedelta(days=1)
        control.date_input(key="stats_daily_quick_log_date").set_value(qdate)
        control.checkbox(key="callout_stats_include_future").check().run()
        assert list(control.exception) == []
        select_widget = next(
            v for v in control.selectbox if str(v.key).startswith("qlog_class_")
        )
        key_suffix = str(select_widget.key).removeprefix("qlog_class_")
        _, who, van, shift = key_suffix.split("_", 3)

        def _incident() -> list[tuple[Any, ...]]:
            return _sql(
                "SELECT id, is_excused, incident_category FROM call_out_records "
                "WHERE calendar_date=? AND driver=? AND vehicle=? AND shift=?",
                qdate.isoformat(),
                who,
                van,
                shift,
            )

        def _badge(target_app: AppTest) -> str:
            assert list(target_app.exception) == []
            row_md = next(
                v.value
                for v in target_app.markdown
                if v.value.startswith(f"**{who}**")
                and f"Van {van} " in v.value
                and shift in v.value
            )
            return re.findall(r" \*([^*]+)\*$", row_md)[-1]

        assert not _incident()
        select_widget.select_index(1)  # excused_sick
        control.button(key="btn_qlog_callout_" + key_suffix).click().run()
        original = _incident()
        visible = _badge(control)
        assert len(original) == 1
        assert original[0][1:] == (1, "excused_sick")
        assert visible == "Excused Absence"

        control.checkbox(key="callout_stats_include_future").uncheck().run()
        filtered = _badge(control)
        assert _incident() == original
        control.checkbox(key="callout_stats_include_future").check().run()
        restored = _badge(control)
        assert restored == visible == filtered

        fresh = _login_to_ranking_config()
        fresh.date_input(key="stats_daily_quick_log_date").set_value(qdate)
        fresh.checkbox(key="callout_stats_include_future").uncheck().run()
        new_badge = _badge(fresh)
        assert new_badge == visible
        buttons = [
            b
            for b in fresh.button
            if b.key == "btn_qlog_callout_" + key_suffix and not b.disabled
        ]
        if buttons:
            buttons[0].click().run()
            assert list(fresh.exception) == []
        assert _incident() == original
    finally:
        reset_engine_cache()
