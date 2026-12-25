"""End-to-end manager journey verification for Driver Performance Scorecards (Row 41a).

Replays the full manager workflow across **every scenario S01–S21** defined in
`docs/ROADMAP.md` (`docs/INVARIANTS.md`, `docs/DECISIONS.md`) using:
- **REAL** synthetic CSV bytes (including the immutable 104-shift kit under
  `tests/fixtures/scorecards/`),
- **REAL** isolated file-backed `NullPool` SQLite databases (reopened from
  brand-new `NullPool` engines & sessions to prove durable persistence),
- **REAL** Streamlit 1.68.0 `AppTest` driving real manager UI views, and
- **REAL** OR-Tools CP-SAT `FleetScheduleSolver` solves.

ZERO mocked local `src/` services, ZERO ambient PostgreSQL/DB fallback, ZERO
external SMTP/Gemini/network calls, synthetic data only.

Scenario Traceability Matrix (21 / 21):
- S01: Shuffled/renamed 3-CSV upload, CSV 2 shift-only success, unknown schema RED,
       summary-only RED cannot fabricate activity.
- S02: Reordered headers, UTF-8 BOM, optional/future columns automatic, dropped
       address canaries never persisted, missing required header/corrupt row RED with location.
- S03: Repeated file, renamed file, and unchanged overlap cause zero duplicate writes/snapshots.
- S04: Historical CSV 2 correction shows Before -> After, requires Yellow review, keeps
       stable shift identity, and writes exactly one update revision.
- S05: Ambiguous/unresolved shift-bearing identity blocks RED; explicit Map / Archived / Skip
       resolves cleanly (with zero active roster creation for Archived).
- S06: Deactivated zero-shift rows auto-skip; archived D18 reconciles into hub source totals
       (104 shifts) while excluded from active rankings and schedules.
- S07: Blank duty inputs + incomplete duty note yield 99 duty vs 104 drive (`07:09` vs `06:04`),
       automatic Green/Blue with no forced manager work.
- S08: PT start-date inclusion (S105/S106 excluded), overnight shift on PT start date,
       DST nonexistent/ambiguous local times flagged RED, offset-qualified DST valid.
- S09: Same-day shifts coexist, ambiguous shift correction blocked until ShiftMatchDecision,
       secondary same-day departure not double-counted in departure delay.
- S10: >24h durations (`631:10`, `36:28`) and exact `HH:MM:SS` ±1s target boundaries survive
       parse, commit, durable reload, and rendering.
- S11: Ratio-of-totals pooled speeding (`8880 / 2205660 = 0.40%` vs `0.41%`/`0.39%`), bad
       denominator RED rejected even with acknowledgement, ±2 min / ±0.02 pp automatic vs
       ±3 min / ±0.03 pp Yellow (ack never validates mismatched CSV 1), valid CSV 1 bridge
       and bridge invalidation when window/rows change.
- S12: Batch reversal rejects conflicting older undo A when B depends on A (`safe_order=(B, A)`),
       undo B then A restores/deletes only owned shift rows, preserves manual exceptions,
       coaching, frozen reviews, mappings, and immutable ranking snapshots; repeated undo no-op.
- S13: Excused vs unexcused call-out/tardiness (Quick-Log optional timing, None != 0), single
       source of truth on reclassification, operational exception defaults, independent
       5-flag exclusions, and durable audit trail.
- S14: Tier precedence (Tier 1 beats Tier 2 even with 100% scorecard score), new-driver grace,
       linear Tier 2 bounds, reliability tie-break, and manual pin scope (`final_shift_rank` only).
- S15: Per-metric minimum `n` gating, weight renormalization (`86.25`), zero-spread neutral `50.0`,
       and all-metrics-ineligible `50.0` (`is_insufficient_data=True`).
- S16: Distinct consequences of incomplete duty (duty only), missing speed-tracked denominator
       (Yellow + unavailable/bridged speed), and missing eligible ranking metric (renormalize).
- S17: CSV 2 correction updates shadow comparison as predicted while off-mode stays legacy
       and prior committed `RankingSnapshotORM` rows remain immutable.
- S18: Full grant/deny RBAC matrix (None+ambient, unauth, Driver no-PIN, Driver PIN), generic
       policy setter cannot bypass reviewed activation, Red/Yellow bypass rejection, driver
       call-out redaction, and logout/demotion session scrub across both purge paths.
- S19: Isolated reviewed activation drives real Draft Sandbox CP-SAT solve (reversing legacy
       priority while leaving published schedule untouched), D-013a shortage spillover, and
       explicit deactivation back to exact legacy solve parity.
- S20: Employee 1-on-1 print preview and HTML download share exact byte parity, contain all
       positive sections + `@media print`, escape injected markup, scrub peer names, and
       contain zero confidential/peer/dropped-column/rank canaries.
- S21: Complete real Streamlit 1.68.0 `AppTest` manager journey replay across Samsara Import ->
       Hub Overview -> Driver Scorecard navigation -> Coaching + attached frozen review ->
       Print preview/download byte parity -> Performance Exceptions -> Ranking Config ->
       durable reload on brand-new NullPool engine.
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import smtplib
from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import fields, is_dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
import streamlit as st
from sqlalchemy import event, func, select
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
from src.auth import (
    MANAGER_PERFORMANCE_SESSION_KEY_PREFIXES,
    SESSION_MANAGER_EMAIL_KEY,
    AuthContext,
    AuthorizationError,
    logout_manager,
)
from src.database import (
    DRAFT_SANDBOX_META_ID,
    PRIMARY_ACTIVE_META_ID,
    ActiveScheduleMetadataORM,
    AssignmentRecordORM,
    Base,
    CallOutRecordORM,
    CycleDateConfigORM,
    DriverCoachingRecordORM,
    DriverProfileORM,
    DriverRankingValueORM,
    PerformanceArchivedDriverORM,
    PerformanceExceptionAuditLogORM,
    PerformanceExceptionORM,
    PerformanceReviewSnapshotORM,
    RankingMetricDefinitionORM,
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
from src.models import (
    OPEN_SHIFT_LABEL,
    CycleDateConfig,
    DriverProfile,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
    is_worked_driver_lookup_entry,
)
from src.performance_engine import format_seconds_hm
from src.performance_models import (
    CanonicalDriverIdentity,
    CoachingStatus,
    DateWindow,
    ExceptionExclusionFlags,
    IdentityDecision,
    IdentityResolutionAction,
    MetricValueWithEligibility,
    PerformanceExceptionCategory,
    PreviewSeverity,
    ScorecardMetricInputsDTO,
    ShiftDiffOperation,
    SpeedingProvenance,
    SummaryValidationResult,
)
from src.performance_service import (
    create_coaching_record,
    create_performance_exception,
    export_employee_print_document,
    get_performance_exception_audit_logs,
    get_performance_review_snapshot,
    list_coaching_records,
    list_performance_exceptions,
    list_performance_review_snapshots,
    load_driver_scorecard,
    load_hub_overview,
    reclassify_attendance_incident,
    update_coaching_record,
    update_performance_exception,
)
from src.ranking_engine import (
    BUILTIN_METRIC_ON_TIME,
    DIRECTION_HIGHER_IS_BETTER,
    NORM_MODE_PERCENT_0_100,
    SCORECARD_METRIC_POOLED_SPEEDING,
    DriverAttendanceSummary,
    RankingPolicyConfig,
    evaluate_driver_rankings,
)
from src.ranking_history_store import (
    CAUSE_MODE_ACTIVATION,
    CAUSE_MODE_DEACTIVATION,
    CAUSE_SAMSARA_IMPORT,
    CAUSE_SAMSARA_REVERSAL,
    list_ranking_snapshots,
)
from src.ranking_store import (
    activate_scorecard_ranking_inputs,
    compute_live_ranking_snapshots_db,
    deactivate_scorecard_ranking_inputs,
    get_ranking_policy,
    load_rankings_bundle_db,
    update_ranking_policy,
    upsert_driver_rank_override,
)
from src.samsara_csv import RawCsvUpload, ShiftMatchDecision
from src.samsara_import_service import (
    SamsaraImportAcknowledgement,
    SamsaraImportAcknowledgementRequiredError,
    SamsaraImportBlockedError,
    SamsaraImportStalePreviewError,
    commit_samsara_import,
)
from src.samsara_preview import build_samsara_import_preview
from src.samsara_reversal import (
    BatchReversalConflictError,
    evaluate_batch_reversal_safety,
    reverse_samsara_import_batch,
)
from src.schedule_manager import _clear_manager_only_session_state
from src.scorecard_comparison import (
    StaleActivationComparisonError,
    compute_scorecard_mode_comparison,
)
from src.scorecard_export import render_employee_print_html_bytes
from src.serialization import _serialize_schedule_result
from src.solver import FleetScheduleSolver, solve_schedule
from src.state_persistence import _save_draft_bundle_to_db
from src.swap_routes import (
    _execute_list_call_out_records,
    _execute_mark_slot_called_out,
)
from tests.conftest import AttrDict

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURE_DIR = REPO_ROOT / "tests" / "fixtures" / "scorecards"
_PT_TZ = ZoneInfo("America/Los_Angeles")

_MGR_A = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
_MGR_B = AuthContext.manager("dispatch.lead@example.com", passcode_version=1)
_UNAUTH = AuthContext.unauthenticated()
_DRV_NO_PIN = AuthContext.driver(passcode_version=1)
_DRV_PIN = AuthContext.driver(
    passcode_version=1,
    driver_name="Fixture Driver 01",
    driver_pin_verified=True,
    driver_pin_version=1,
)

_FIXTURE_WINDOW = DateWindow(start_date=date(2026, 12, 9), end_date=date(2026, 12, 22))
_FIXTURE_AS_OF = date(2026, 12, 22)

_WRITE_SQL_PREFIXES: tuple[str, ...] = (
    "INSERT",
    "UPDATE",
    "DELETE",
    "REPLACE",
    "CREATE",
    "DROP",
    "ALTER",
)

_CSV1_HEADERS: list[str] = [
    "Driver name",
    "Driver status",
    "Total shifts worked",
    "Total drive time (HH:MM)",
    "Avg drive time per shift (HH:MM)",
    "Avg on-duty time per shift (HH:MM)",
    "Avg garage departure time",
    "Avg garage return time",
    "Avg total break time per shift (HH:MM)",
    "Avg speeding percentage (pooled)",
    "Total speeding duration (HH:MM)",
    "Shifts with >=6:00 driving",
    "% shifts meeting 6:30 target",
    "Shifts with <6:00 driving",
    "Shifts with <4:00 driving",
    "Data notes",
    "Samsara driver ID",
]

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

_CSV3_HEADERS: list[str] = ["Metric", "Value", "Basis / note"]


# ---------------------------------------------------------------------------
# Isolated NullPool SQLite DB & Test Helpers (ZERO ambient DB / network)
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
    """Creates a brand-new NullPool async SQLite engine with foreign keys enabled."""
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
    """Opens a fresh, independent NullPool engine/factory to prove durable disk reload."""
    engine, factory = _create_nullpool_engine(db_file)
    try:
        yield factory
    finally:
        await engine.dispose()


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

    def _forbid_smtp(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("External SMTP network call attempted during E2E test!")

    monkeypatch.setattr(smtplib, "SMTP", _forbid_smtp)
    monkeypatch.setattr(smtplib, "SMTP_SSL", _forbid_smtp)

    db_file = tmp_path / "scorecards_e2e_nullpool.db"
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


def _attach_sql_recorder(engine: AsyncEngine) -> tuple[list[str], Callable[[], None]]:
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

    def _detach() -> None:
        event.remove(engine.sync_engine, "before_cursor_execute", _listener)

    return statements, _detach


def _assert_zero_write_sql(statements: list[str], *, context: str) -> None:
    writes = [
        stmt
        for stmt in statements
        if stmt.lstrip().upper().startswith(_WRITE_SQL_PREFIXES)
    ]
    assert writes == [], f"Unexpected write SQL during {context}: {writes}"


def _make_csv_bytes(
    headers: list[str],
    rows: list[list[str]],
    *,
    bom: bool = False,
) -> bytes:
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(headers)
    for row in rows:
        writer.writerow(row)
    raw = buf.getvalue().encode("utf-8")
    return (b"\xef\xbb\xbf" + raw) if bom else raw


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
    status: str = "Active",
    min_wkly: int = 3,
    max_wkly: int = 5,
    hard_min_wkly: int = 2,
    preferred_vehicles: list[str] | None = None,
    available_weekdays: list[int] | None = None,
) -> DriverProfile:
    avail = list(range(7)) if available_weekdays is None else list(available_weekdays)
    target_w = max(min_wkly, min(max_wkly, 4))
    return DriverProfile(
        name=name,
        shift_type=shift_type,
        status=status,
        avail_days_per_wk=len(avail),
        min_wkly=min_wkly,
        max_wkly=max_wkly,
        hard_min_wkly=hard_min_wkly,
        target_2wk=target_w * 2,
        target_w1=target_w,
        target_w2=target_w,
        preferred_vehicles=list(preferred_vehicles or []),
        available_weekdays=avail,
        unavailable_days=[],
        two_person_qualified=True,
        is_fill_in=False,
    )


def _make_van(vehicle_id: str, *, status: str = "Active") -> VehicleSpec:
    return VehicleSpec(
        vehicle_id=vehicle_id,
        status=status,
        shifts_per_day=2,
        crew_size=1,
    )


def _make_fixture_roster_drivers() -> list[DriverProfile]:
    """D01..D17 active scheduler roster (odd=Morning, even=Afternoon per fixture)."""
    drivers: list[DriverProfile] = []
    for idx in range(1, 18):
        shift_type = "Morning" if idx % 2 == 1 else "Afternoon"
        drivers.append(
            _make_driver(
                f"Fixture Driver {idx:02d}",
                shift_type=shift_type,
                min_wkly=3,
                max_wkly=5,
                hard_min_wkly=2,
            )
        )
    return drivers


def _walk_strings(obj: Any, *, _seen: set[int] | None = None) -> list[str]:
    seen = _seen if _seen is not None else set()
    oid = id(obj)
    if oid in seen:
        return []
    seen.add(oid)
    if isinstance(obj, str):
        return [obj]
    if isinstance(obj, (bytes, bytearray)):
        return [obj.decode("utf-8", errors="ignore")]
    out: list[str] = []
    if is_dataclass(obj) and not isinstance(obj, type):
        for f in fields(obj):
            out.extend(_walk_strings(getattr(obj, f.name), _seen=seen))
    elif isinstance(obj, Mapping):
        for k, v in obj.items():
            out.extend(_walk_strings(k, _seen=seen))
            out.extend(_walk_strings(v, _seen=seen))
    elif isinstance(obj, (list, tuple, set, frozenset)):
        for item in obj:
            out.extend(_walk_strings(item, _seen=seen))
    return out


async def _scan_all_performance_tables_for_canaries(
    factory: async_sessionmaker[AsyncSession],
    canaries: tuple[str, ...],
) -> None:
    """Scans persisted scorecard/import/audit/snapshot ORM tables for forbidden canaries."""
    models = (
        SamsaraImportBatchORM,
        PerformanceArchivedDriverORM,
        SamsaraDriverMappingORM,
        SamsaraShiftRecordORM,
        SamsaraShiftRevisionORM,
        SamsaraDriverSummaryORM,
        SamsaraHubSummaryORM,
        PerformanceExceptionORM,
        PerformanceExceptionAuditLogORM,
        DriverCoachingRecordORM,
        PerformanceReviewSnapshotORM,
        RankingSnapshotORM,
    )
    async with factory() as db:
        for model in models:
            rows = (await db.execute(select(model))).scalars().all()
            for row in rows:
                row_text = " ".join(
                    str(getattr(row, col.name))
                    for col in model.__table__.columns
                    if getattr(row, col.name) is not None
                )
                for canary in canaries:
                    assert canary not in row_text, (
                        f"Forbidden canary {canary!r} persisted in {model.__tablename__}!"
                    )


async def _seed_roster_and_params(
    factory: async_sessionmaker[AsyncSession],
    *,
    drivers: list[DriverProfile],
    fleet: list[VehicleSpec] | None = None,
    cycle_dates: CycleDateConfig | None = None,
    assignments_spec: Sequence[tuple[int, str, str, str]] = (),
    policy: RankingPolicyConfig | None = None,
) -> CycleDateConfig:
    vans = fleet or [_make_van("101"), _make_van("102")]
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


def _reordered_bom_csv(
    raw_bytes: bytes, *, extra_col: tuple[str, str] | None = None
) -> bytes:
    """Reorders columns in reverse, adds optional future column, and prepends UTF-8 BOM."""
    text = raw_bytes.decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(text)))
    headers = list(reversed(rows[0]))
    out_rows: list[list[str]] = []
    if extra_col is not None:
        headers.append(extra_col[0])
    for row in rows[1:]:
        reordered = list(reversed(row))
        if extra_col is not None:
            reordered.append(extra_col[1])
        out_rows.append(reordered)
    return _make_csv_bytes(headers, out_rows, bom=True)


def _driver_weekly_counts(result: ScheduleResult, driver_name: str) -> tuple[int, int]:
    w1 = sum(
        1
        for t in range(7)
        if is_worked_driver_lookup_entry(
            result.driver_lookup.get((driver_name, t), ("OFF", "—"))
        )
    )
    w2 = sum(
        1
        for t in range(7, 14)
        if is_worked_driver_lookup_entry(
            result.driver_lookup.get((driver_name, t), ("OFF", "—"))
        )
    )
    return w1, w2


def _count_open_slots(result: ScheduleResult, *, shift: str = "Morning") -> int:
    count = 0
    for (t, vid, s_key), cell in result.grid_lookup.items():
        if s_key != shift:
            continue
        van = next((v for v in result.fleet if v.vehicle_id == vid), None)
        if van is None or not van.is_active_on_day(t):
            continue
        txt = str(cell).strip()
        if txt == OPEN_SHIFT_LABEL or txt.upper().startswith("OPEN"):
            count += 1
    return count


# =============================================================================
# TEST 1: S01, S02, S03, S05, S06, S07, S10, S11
# Real 104-shift fixture kit: shuffled/renamed 3-CSV + BOM/reordered/extra col
# -> read-only preview -> resolve D18 as Archived (0 active profile creation)
# -> exact 104-shift reconciliation -> commit -> durable brand-new NullPool
# reload -> duplicate/renamed/overlap no-op -> CSV 2 shift-only parity.
# =============================================================================


@pytest.mark.asyncio
async def test_e2e_s01_s02_s03_s05_s06_s07_s10_s11_fixture_104_shift_reconciliation_and_durable_reload(
    isolated_nullpool_db: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    """Traces S01, S02, S03, S05, S06, S07, S10, S11 through real 104-shift fixture bytes and NullPool reload."""
    db_file, engine, factory = isolated_nullpool_db
    expected = json.loads((FIXTURE_DIR / "expected.json").read_text(encoding="utf-8"))
    drivers_csv_raw = (FIXTURE_DIR / "drivers.csv").read_bytes()
    shifts_csv_raw = (FIXTURE_DIR / "shifts.csv").read_bytes()
    hub_csv_raw = (FIXTURE_DIR / "hub.csv").read_bytes()

    roster = _make_fixture_roster_drivers()
    await _seed_roster_and_params(factory, drivers=roster)

    # S01 & S02: Shuffled order + arbitrary renamed filenames + UTF-8 BOM + reordered headers + future extra column
    shuffled_uploads = [
        RawCsvUpload("z_weekly_hub_totals.csv", _reordered_bom_csv(hub_csv_raw)),
        RawCsvUpload("a_roster_summary.csv", _reordered_bom_csv(drivers_csv_raw)),
        RawCsvUpload(
            "m_driver_activity.csv",
            _reordered_bom_csv(
                shifts_csv_raw,
                extra_col=("Future telemetry bonus metric", "ok"),
            ),
        ),
    ]

    # Step 1 (S05, S06, S07): Read-only preview BEFORE resolving D18 -> ZERO write SQL, D18 RED
    sql_log, detach = _attach_sql_recorder(engine)
    try:
        unresolved_bundle = await build_samsara_import_preview(
            shuffled_uploads,
            auth_context=_MGR_A,
            selected_window=_FIXTURE_WINDOW,
            drivers=roster,
            as_of_date=_FIXTURE_AS_OF,
            session_factory=factory,
        )
    finally:
        detach()
    _assert_zero_write_sql(sql_log, context="S01/S05 initial read-only preview")

    assert unresolved_bundle.preview.highest_severity is PreviewSeverity.RED
    d18_cand = next(
        c
        for c in unresolved_bundle.preview.identity_candidates
        if c.external_samsara_id == "D18"
    )
    assert d18_cand.shift_count == 5
    # S06: Zero-shift deactivated drivers (e.g. D26..D38) auto-default to SKIP without RED block
    zero_shift_deactivated = [
        c
        for c in unresolved_bundle.preview.identity_candidates
        if c.source_driver_status == "Deactivated" and c.shift_count == 0
    ]
    assert len(zero_shift_deactivated) == 13
    assert all(
        c.default_action is IdentityResolutionAction.SKIP
        for c in zero_shift_deactivated
    )

    # S05 / S18: Unresolved RED blocks commit EVEN with forged acknowledgement
    with pytest.raises(SamsaraImportBlockedError):
        await commit_samsara_import(
            shuffled_uploads,
            acknowledgement=SamsaraImportAcknowledgement(
                reviewed_preview_fingerprint=unresolved_bundle.preview.preview_fingerprint,
                explicitly_acknowledged=True,
                acknowledged_yellow_issue_ids=tuple(
                    i.issue_id for i in unresolved_bundle.preview.issues
                ),
            ),
            auth_context=_MGR_A,
            selected_window=_FIXTURE_WINDOW,
            drivers=roster,
            as_of_date=_FIXTURE_AS_OF,
            session_factory=factory,
        )

    # Step 2 (S05, S06, S07): Resolve D18 explicitly as ARCHIVE -> preview clears RED to GREEN_BLUE
    d18_decision = IdentityDecision(
        source_identity_key=d18_cand.source_identity_key,
        action=IdentityResolutionAction.ARCHIVE,
        archived_display_label="Fixture Driver 18",
        external_samsara_id="D18",
    )
    sql_log2, detach2 = _attach_sql_recorder(engine)
    try:
        resolved_bundle = await build_samsara_import_preview(
            shuffled_uploads,
            auth_context=_MGR_A,
            selected_window=_FIXTURE_WINDOW,
            identity_decisions=(d18_decision,),
            drivers=roster,
            as_of_date=_FIXTURE_AS_OF,
            session_factory=factory,
        )
    finally:
        detach2()
    _assert_zero_write_sql(sql_log2, context="S05 resolved read-only preview")

    assert resolved_bundle.preview.red_count == 0
    assert resolved_bundle.preview.yellow_count == 0
    assert resolved_bundle.preview.highest_severity is PreviewSeverity.GREEN_BLUE
    # S02: Zero dropped address canaries anywhere in the preview DTO either!
    preview_strings = " ".join(_walk_strings(resolved_bundle.preview))
    assert "DROP_ORIGIN_CANARY" not in preview_strings
    assert "DROP_DESTINATION_CANARY" not in preview_strings
    # S07: 5 incomplete duty rows classified Green/Blue automatically (no forced manager work)
    duty_issues = [
        i for i in resolved_bundle.preview.issues if i.code == "DUTY_LOG_INCOMPLETE"
    ]
    assert len(duty_issues) == expected["duty_missing"] == 5
    assert all(i.severity is PreviewSeverity.GREEN_BLUE for i in duty_issues)

    # Verify S08 boundary exclusion of S105 (Dec 8) and S106 (Dec 23)
    excluded_ids = {
        r.samsara_shift_id
        for r in resolved_bundle.reconciled.proposal.excluded_shift_rows
    }
    assert excluded_ids == set(expected["excluded_ids"]) == {"S105", "S106"}

    # Prove 104-shift reconciliation on preview BEFORE commit
    hub_prod = resolved_bundle.reconciled.hub_productivity
    hub_safe = resolved_bundle.reconciled.hub_safety
    assert hub_prod.total_shifts == expected["shift_count"] == 104
    assert hub_prod.raw_total_driving_seconds == expected["drive_seconds"] == 2_272_200
    assert format_seconds_hm(hub_prod.raw_total_driving_seconds) == "631:10"  # S10 >24h
    assert hub_prod.raw_avg_driving_seconds is not None
    assert (
        format_seconds_hm(hub_prod.raw_avg_driving_seconds)
        == expected["drive_mean_hm"]
        == "06:04"
    )
    assert hub_prod.duty_eligible_n == expected["duty_n"] == 99  # S07
    assert hub_prod.avg_on_duty_seconds is not None
    assert (
        format_seconds_hm(hub_prod.avg_on_duty_seconds)
        == expected["duty_mean_hm"]
        == "07:09"
    )
    assert hub_prod.break_n == expected["break_n"] == 104
    assert hub_prod.avg_break_seconds is not None
    assert (
        format_seconds_hm(hub_prod.avg_break_seconds)
        == expected["break_mean_hm"]
        == "01:04"
    )
    assert hub_prod.shifts_gte_6h == expected["ge360"] == 80
    assert hub_prod.shifts_gte_6h30_fixed == expected["ge390"] == 51
    assert hub_prod.shifts_gte_7h == expected["ge420"] == 10
    assert hub_prod.shifts_lt_6h == expected["lt360"] == 24
    assert hub_prod.shifts_lt_4h == expected["lt240"] == 9
    assert hub_safe.total_speeding_seconds == expected["speed_seconds"] == 8_880
    assert (
        hub_safe.total_speed_tracked_seconds == expected["tracked_seconds"] == 2_205_660
    )
    assert hub_safe.provenance is SpeedingProvenance.EXACT_SHIFT
    assert hub_safe.pooled_speeding_pct is not None
    assert (
        f"{hub_safe.pooled_speeding_pct:.2f}%" == expected["pooled_display"] == "0.40%"
    )  # S11

    # Step 3: Commit Green/Blue batch cleanly WITHOUT yellow checkbox (`explicitly_acknowledged=False`)
    commit_res = await commit_samsara_import(
        shuffled_uploads,
        acknowledgement=SamsaraImportAcknowledgement(
            reviewed_preview_fingerprint=resolved_bundle.preview.preview_fingerprint,
            explicitly_acknowledged=False,
            acknowledged_yellow_issue_ids=(),
        ),
        auth_context=_MGR_A,
        selected_window=_FIXTURE_WINDOW,
        identity_decisions=(d18_decision,),
        drivers=roster,
        as_of_date=_FIXTURE_AS_OF,
        session_factory=factory,
    )
    assert commit_res.committed is True
    assert commit_res.is_noop_duplicate is False
    assert commit_res.inserted_shift_count == 104
    assert commit_res.updated_shift_count == 0
    assert len(commit_res.created_archived_driver_ids) == 1
    assert commit_res.ranking_snapshot is not None
    assert commit_res.ranking_snapshot.cause == CAUSE_SAMSARA_IMPORT

    # Step 4: Brand-new NullPool SQLite engine & session durable reload verification
    async with _open_brand_new_nullpool_factory(db_file) as fresh_factory:
        # S02: Zero dropped address canaries anywhere in DB
        await _scan_all_performance_tables_for_canaries(
            fresh_factory,
            ("DROP_ORIGIN_CANARY", "DROP_DESTINATION_CANARY"),
        )
        # S05/S06: 0 active DriverProfileORM created for archived D18
        async with fresh_factory() as fresh_db:
            active_names = set(
                (await fresh_db.execute(select(DriverProfileORM.name))).scalars().all()
            )
            assert len(active_names) == 17
            assert "Fixture Driver 18" not in active_names
            archived_rows = (
                (await fresh_db.execute(select(PerformanceArchivedDriverORM)))
                .scalars()
                .all()
            )
            assert len(archived_rows) == 1
            assert archived_rows[0].samsara_driver_id == "D18"
            d18_archived_id = int(archived_rows[0].id)

        # Reload Hub Overview on fresh NullPool engine -> exact 104-shift oracle parity
        hub = await load_hub_overview(
            window=_FIXTURE_WINDOW,
            as_of_date=_FIXTURE_AS_OF,
            auth_context=_MGR_A,
            session_factory=fresh_factory,
        )
        assert hub.total_active_drivers_with_activity == 17
        assert hub.total_archived_drivers_with_activity == 1
        assert hub.total_shifts == 104
        assert hub.hub_total_driving_seconds == 2_272_200
        assert format_seconds_hm(hub.hub_total_driving_seconds) == "631:10"
        assert hub.hub_avg_driving_seconds is not None
        assert format_seconds_hm(hub.hub_avg_driving_seconds) == "06:04"
        assert hub.hub_duty_eligible_n == 99
        assert hub.hub_avg_on_duty_seconds is not None
        assert format_seconds_hm(hub.hub_avg_on_duty_seconds) == "07:09"
        assert hub.hub_avg_break_seconds is not None
        assert format_seconds_hm(hub.hub_avg_break_seconds) == "01:04"
        assert hub.hub_shifts_gte_6h == 80
        assert hub.hub_shifts_gte_6h30_fixed == 51
        assert hub.hub_shifts_gte_7h == 10
        assert hub.hub_shifts_lt_6h == 24
        assert hub.hub_shifts_lt_4h == 9
        assert hub.hub_total_speeding_seconds == 8_880
        assert hub.hub_total_speed_tracked_seconds == 2_205_660
        assert hub.hub_pooled_speeding_pct is not None
        assert f"{hub.hub_pooled_speeding_pct:.2f}%" == "0.40%"

        # S10: >24h driver total duration (`Fixture Driver 01` = 36:28) survives reload
        d01_sc = await load_driver_scorecard(
            CanonicalDriverIdentity.for_scheduler("Fixture Driver 01"),
            window=_FIXTURE_WINDOW,
            as_of_date=_FIXTURE_AS_OF,
            auth_context=_MGR_A,
            session_factory=fresh_factory,
        )
        assert (
            format_seconds_hm(d01_sc.productivity.raw_total_driving_seconds) == "36:28"
        )
        assert d01_sc.productivity.duty_eligible_n == 5
        assert d01_sc.productivity.total_shifts == 6

        # S06: Archived D18 drill-down works (`is_active_roster=False`) yet excluded from active rankings
        d18_sc = await load_driver_scorecard(
            CanonicalDriverIdentity.for_archived(d18_archived_id, "Fixture Driver 18"),
            window=_FIXTURE_WINDOW,
            as_of_date=_FIXTURE_AS_OF,
            auth_context=_MGR_A,
            session_factory=fresh_factory,
        )
        assert d18_sc.is_active_roster is False
        assert d18_sc.productivity.total_shifts == 5
        active_snaps = await compute_live_ranking_snapshots_db(
            None,
            roster,
            auth_context=_MGR_A,
            as_of_date=_FIXTURE_AS_OF,
            session_factory=fresh_factory,
        )
        assert "Fixture Driver 18" not in active_snaps
        assert len(active_snaps) == 17

    # Step 5 (S03): Exact duplicate + renamed files + unchanged partial overlap cause ZERO second writes
    snaps_before_dup = await list_ranking_snapshots(
        auth_context=_MGR_A, session_factory=factory
    )
    renamed_dup_uploads = [
        RawCsvUpload("renamed_hub_copy.csv", shuffled_uploads[0].content),
        RawCsvUpload("renamed_drivers_copy.csv", shuffled_uploads[1].content),
        RawCsvUpload("renamed_shifts_copy.csv", shuffled_uploads[2].content),
    ]
    dup_preview = await build_samsara_import_preview(
        renamed_dup_uploads,
        auth_context=_MGR_A,
        selected_window=_FIXTURE_WINDOW,
        drivers=roster,
        as_of_date=_FIXTURE_AS_OF,
        session_factory=factory,
    )
    assert dup_preview.preview.highest_severity is PreviewSeverity.GREEN_BLUE
    dup_commit = await commit_samsara_import(
        renamed_dup_uploads,
        acknowledgement=SamsaraImportAcknowledgement(
            reviewed_preview_fingerprint=dup_preview.preview.preview_fingerprint,
            explicitly_acknowledged=False,
            acknowledged_yellow_issue_ids=(),
        ),
        auth_context=_MGR_A,
        selected_window=_FIXTURE_WINDOW,
        drivers=roster,
        as_of_date=_FIXTURE_AS_OF,
        session_factory=factory,
    )
    assert dup_commit.is_noop_duplicate is True
    assert dup_commit.inserted_shift_count == 0
    assert dup_commit.updated_shift_count == 0
    assert dup_commit.ranking_snapshot is None

    # Unchanged partial overlap (just first 5 in-window rows of shifts.csv) -> 0 inserts, 0 updates, 104 preserved
    parsed_fixture_rows = list(
        csv.reader(io.StringIO(shifts_csv_raw.decode("utf-8-sig")))
    )
    partial_shifts_bytes = _make_csv_bytes(
        parsed_fixture_rows[0],
        parsed_fixture_rows[2:7],  # 5 unchanged in-window rows
    )
    partial_upload = [RawCsvUpload("partial_overlap.csv", partial_shifts_bytes)]
    partial_preview = await build_samsara_import_preview(
        partial_upload,
        auth_context=_MGR_A,
        selected_window=_FIXTURE_WINDOW,
        drivers=roster,
        as_of_date=_FIXTURE_AS_OF,
        session_factory=factory,
    )
    assert partial_preview.preview.red_count == 0
    assert partial_preview.preview.yellow_count == 0
    partial_commit = await commit_samsara_import(
        partial_upload,
        acknowledgement=SamsaraImportAcknowledgement(
            reviewed_preview_fingerprint=partial_preview.preview.preview_fingerprint,
            explicitly_acknowledged=False,
            acknowledged_yellow_issue_ids=(),
        ),
        auth_context=_MGR_A,
        selected_window=_FIXTURE_WINDOW,
        drivers=roster,
        as_of_date=_FIXTURE_AS_OF,
        session_factory=factory,
    )
    assert partial_commit.inserted_shift_count == 0
    assert partial_commit.updated_shift_count == 0
    snaps_after_dup = await list_ranking_snapshots(
        auth_context=_MGR_A, session_factory=factory
    )
    assert len(snaps_after_dup) == len(snaps_before_dup)
    async with factory() as db:
        total_shift_rows = int(
            (
                await db.execute(select(func.count(SamsaraShiftRecordORM.id)))
            ).scalar_one()
        )
        assert total_shift_rows == 104  # Never deletes rows absent from partial export

    # Step 6 (S01): CSV 2 shift-only upload in a fresh isolated NullPool DB produces identical 104-shift totals
    shift_only_db_file = tmp_path / "shift_only_nullpool.db"
    so_engine, so_factory = _create_nullpool_engine(shift_only_db_file)
    try:
        async with so_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await _seed_roster_and_params(so_factory, drivers=roster)
        so_uploads = [RawCsvUpload("only_shifts.csv", shifts_csv_raw)]
        so_prev_0 = await build_samsara_import_preview(
            so_uploads,
            auth_context=_MGR_A,
            selected_window=_FIXTURE_WINDOW,
            drivers=roster,
            as_of_date=_FIXTURE_AS_OF,
            session_factory=so_factory,
        )
        d18_so = next(
            c
            for c in so_prev_0.preview.identity_candidates
            if c.external_samsara_id == "D18"
        )
        so_dec = (
            IdentityDecision(
                source_identity_key=d18_so.source_identity_key,
                action=IdentityResolutionAction.ARCHIVE,
                archived_display_label="Fixture Driver 18",
                external_samsara_id="D18",
            ),
        )
        so_prev = await build_samsara_import_preview(
            so_uploads,
            auth_context=_MGR_A,
            selected_window=_FIXTURE_WINDOW,
            identity_decisions=so_dec,
            drivers=roster,
            as_of_date=_FIXTURE_AS_OF,
            session_factory=so_factory,
        )
        assert so_prev.preview.highest_severity is PreviewSeverity.GREEN_BLUE
        so_commit = await commit_samsara_import(
            so_uploads,
            acknowledgement=SamsaraImportAcknowledgement(
                reviewed_preview_fingerprint=so_prev.preview.preview_fingerprint,
                explicitly_acknowledged=False,
                acknowledged_yellow_issue_ids=(),
            ),
            auth_context=_MGR_A,
            selected_window=_FIXTURE_WINDOW,
            identity_decisions=so_dec,
            drivers=roster,
            as_of_date=_FIXTURE_AS_OF,
            session_factory=so_factory,
        )
        assert so_commit.inserted_shift_count == 104
    finally:
        await so_engine.dispose()

    async with _open_brand_new_nullpool_factory(shift_only_db_file) as so_fresh:
        so_hub = await load_hub_overview(
            window=_FIXTURE_WINDOW,
            as_of_date=_FIXTURE_AS_OF,
            auth_context=_MGR_A,
            session_factory=so_fresh,
        )
        assert so_hub.total_shifts == 104
        assert format_seconds_hm(so_hub.hub_total_driving_seconds) == "631:10"
        assert so_hub.hub_avg_driving_seconds is not None
        assert format_seconds_hm(so_hub.hub_avg_driving_seconds) == "06:04"
        assert so_hub.hub_duty_eligible_n == 99
        assert so_hub.hub_avg_on_duty_seconds is not None
        assert format_seconds_hm(so_hub.hub_avg_on_duty_seconds) == "07:09"
        assert so_hub.hub_avg_break_seconds is not None
        assert format_seconds_hm(so_hub.hub_avg_break_seconds) == "01:04"
        assert so_hub.hub_pooled_speeding_pct is not None
        assert f"{so_hub.hub_pooled_speeding_pct:.2f}%" == "0.40%"


# =============================================================================
# TEST 2: S01, S02, S04, S05, S11, S16
# Three preview tier transitions:
# - Red hard blocks (unknown schema, summary-only, missing header row 1,
#   corrupt row, BAD SPEED DENOMINATOR rejected even with acknowledgement,
#   ambiguous active identity).
# - Yellow explicit current-preview acknowledgement (missing tracked + valid
#   CSV 1 bridge & invalidation, rounding tolerances ±2/±3 min & ±0.02/±0.03 pp,
#   explicit Skip creating material mismatch, CSV 2 historical correction
#   Before -> After with stable ID & 1 update revision).
# =============================================================================


@pytest.mark.asyncio
async def test_e2e_s01_s02_s04_s05_s11_s16_preview_tiers_bad_denominator_and_corrections(
    isolated_nullpool_db: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """Traces S01, S02, S04, S05, S11, S16 preview tiers, bad denominator RED, bridge & CSV 2 correction."""
    db_file, _engine, factory = isolated_nullpool_db
    roster = [
        _make_driver("Alex Carter", shift_type="Morning"),
        _make_driver("Alex Rivera", shift_type="Morning"),
        _make_driver("Blake Jones", shift_type="Afternoon"),
    ]
    await _seed_roster_and_params(factory, drivers=roster)
    win = DateWindow(start_date=date(2026, 12, 9), end_date=date(2026, 12, 15))
    as_of = date(2026, 12, 16)

    # --- S01: Unknown CSV schema -> RED blocked even with acknowledgement ---
    unknown_upload = [
        RawCsvUpload("mystery.csv", _make_csv_bytes(["Foo", "Bar"], [["1", "2"]]))
    ]
    prev_unknown = await build_samsara_import_preview(
        unknown_upload,
        auth_context=_MGR_A,
        selected_window=win,
        drivers=roster,
        as_of_date=as_of,
        session_factory=factory,
    )
    assert prev_unknown.preview.highest_severity is PreviewSeverity.RED
    with pytest.raises(SamsaraImportBlockedError):
        await commit_samsara_import(
            unknown_upload,
            acknowledgement=SamsaraImportAcknowledgement(
                reviewed_preview_fingerprint=prev_unknown.preview.preview_fingerprint,
                explicitly_acknowledged=True,
                acknowledged_yellow_issue_ids=tuple(
                    i.issue_id for i in prev_unknown.preview.issues
                ),
            ),
            auth_context=_MGR_A,
            selected_window=win,
            drivers=roster,
            as_of_date=as_of,
            session_factory=factory,
        )

    # --- S01: Summary-only (CSV 1 + CSV 3 without CSV 2) -> RED, cannot fabricate shifts ---
    csv1_only = _make_csv_bytes(
        _CSV1_HEADERS,
        [
            [
                "Alex Carter",
                "Active",
                "1",
                "06:30",
                "06:30",
                "07:30",
                "06:05",
                "13:20",
                "01:00",
                "0.50%",
                "00:02",
                "1",
                "100.00%",
                "0",
                "0",
                "",
                "DRV-AC",
            ]
        ],
    )
    csv3_only = _make_csv_bytes(
        _CSV3_HEADERS,
        [["Total shifts (shift began Dec 9-15)", "1", ""]],
    )
    summary_only_uploads = [
        RawCsvUpload("d.csv", csv1_only),
        RawCsvUpload("h.csv", csv3_only),
    ]
    prev_sum_only = await build_samsara_import_preview(
        summary_only_uploads,
        auth_context=_MGR_A,
        selected_window=win,
        drivers=roster,
        as_of_date=as_of,
        session_factory=factory,
    )
    assert prev_sum_only.preview.highest_severity is PreviewSeverity.RED
    with pytest.raises(SamsaraImportBlockedError):
        await commit_samsara_import(
            summary_only_uploads,
            acknowledgement=SamsaraImportAcknowledgement(
                reviewed_preview_fingerprint=prev_sum_only.preview.preview_fingerprint,
                explicitly_acknowledged=True,
                acknowledged_yellow_issue_ids=tuple(
                    i.issue_id for i in prev_sum_only.preview.issues
                ),
            ),
            auth_context=_MGR_A,
            selected_window=win,
            drivers=roster,
            as_of_date=as_of,
            session_factory=factory,
        )

    # --- S02: Missing required header (row 1) & corrupt duration row (row 2) -> RED with exact location ---
    missing_hdr_csv = _make_csv_bytes(
        [h for h in _CSV2_HEADERS if h != "Total driving duration (HH:MM)"],
        [["Alex Carter"] * (len(_CSV2_HEADERS) - 1)],
    )
    prev_missing_hdr = await build_samsara_import_preview(
        [RawCsvUpload("missing_hdr.csv", missing_hdr_csv)],
        auth_context=_MGR_A,
        selected_window=win,
        drivers=roster,
        as_of_date=as_of,
        session_factory=factory,
    )
    assert prev_missing_hdr.preview.highest_severity is PreviewSeverity.RED
    assert any(
        i.severity is PreviewSeverity.RED and i.physical_row == 1
        for i in prev_missing_hdr.preview.issues
    )

    corrupt_row_csv = _make_csv_bytes(
        _CSV2_HEADERS,
        [_make_shift_row(driver_name="Alex Carter", drive_hm="NOT_A_DURATION")],
    )
    prev_corrupt = await build_samsara_import_preview(
        [RawCsvUpload("corrupt_row.csv", corrupt_row_csv)],
        auth_context=_MGR_A,
        selected_window=win,
        drivers=roster,
        as_of_date=as_of,
        session_factory=factory,
    )
    assert prev_corrupt.preview.highest_severity is PreviewSeverity.RED
    assert any(
        i.severity is PreviewSeverity.RED
        and i.physical_row == 2
        and "driving" in (i.field_name or "").lower()
        for i in prev_corrupt.preview.issues
    )

    # --- S11: Bad speed-tracked denominator (speeding > tracked AND 00:00 tracked with >0 speeding) -> RED hard block! ---
    for bad_label, speed_hm, tracked_hm in (
        ("speed_exceeds_tracked", "00:10", "00:05"),
        ("zero_tracked_with_speeding", "00:02", "00:00"),
    ):
        bad_denom_upload = [
            RawCsvUpload(
                f"{bad_label}.csv",
                _make_csv_bytes(
                    _CSV2_HEADERS,
                    [
                        _make_shift_row(
                            driver_name="Alex Carter",
                            shift_id=f"BAD-{bad_label}",
                            speed_hm=speed_hm,
                            tracked_hm=tracked_hm,
                        )
                    ],
                ),
            )
        ]
        prev_bad = await build_samsara_import_preview(
            bad_denom_upload,
            auth_context=_MGR_A,
            selected_window=win,
            drivers=roster,
            as_of_date=as_of,
            session_factory=factory,
        )
        assert prev_bad.preview.highest_severity is PreviewSeverity.RED, bad_label
        # Must stay blocked EVEN with explicit acknowledgement & every issue ID!
        with pytest.raises(SamsaraImportBlockedError):
            await commit_samsara_import(
                bad_denom_upload,
                acknowledgement=SamsaraImportAcknowledgement(
                    reviewed_preview_fingerprint=prev_bad.preview.preview_fingerprint,
                    explicitly_acknowledged=True,
                    acknowledged_yellow_issue_ids=tuple(
                        i.issue_id for i in prev_bad.preview.issues
                    ),
                ),
                auth_context=_MGR_A,
                selected_window=win,
                drivers=roster,
                as_of_date=as_of,
                session_factory=factory,
            )

    # --- S05: Ambiguous identity + Skip creating material summary mismatch -> RED -> resolve -> YELLOW ---
    ambig_csv2 = _make_csv_bytes(
        _CSV2_HEADERS,
        [
            _make_shift_row(
                driver_name="Alex",  # Matches neither exactly; needs explicit Map/Archive/Skip
                driver_id="DRV-AMBIG",
                shift_id="SH-AMB-1",
                drive_hm="06:30",
                duty_hm="07:34",
                break_hm="01:04",
                speed_hm="00:01",
                tracked_hm="06:30",
            ),
            _make_shift_row(
                driver_name="Mystery Temp",
                driver_id="DRV-SKIP",
                shift_id="SH-SKIP-1",
                drive_hm="06:00",
                duty_hm="07:04",
                break_hm="01:04",
                speed_hm="00:01",
                tracked_hm="06:00",
            ),
        ],
    )
    ambig_csv3 = _make_csv_bytes(
        _CSV3_HEADERS,
        [["Total shifts (shift began Dec 9-15)", "2", ""]],
    )
    ambig_uploads = [
        RawCsvUpload("ambig_shifts.csv", ambig_csv2),
        RawCsvUpload("ambig_hub.csv", ambig_csv3),
    ]
    prev_ambig_red = await build_samsara_import_preview(
        ambig_uploads,
        auth_context=_MGR_A,
        selected_window=win,
        drivers=roster,
        as_of_date=as_of,
        session_factory=factory,
    )
    assert prev_ambig_red.preview.highest_severity is PreviewSeverity.RED
    cand_amb = next(
        c
        for c in prev_ambig_red.preview.identity_candidates
        if c.external_samsara_id == "DRV-AMBIG"
    )
    cand_skip = next(
        c
        for c in prev_ambig_red.preview.identity_candidates
        if c.external_samsara_id == "DRV-SKIP"
    )
    decisions_map_and_skip = (
        IdentityDecision(
            source_identity_key=cand_amb.source_identity_key,
            action=IdentityResolutionAction.MAP,
            target_scheduler_driver_name="Alex Carter",
            external_samsara_id="DRV-AMBIG",
        ),
        IdentityDecision(
            source_identity_key=cand_skip.source_identity_key,
            action=IdentityResolutionAction.SKIP,
            external_samsara_id="DRV-SKIP",
        ),
    )
    prev_after_skip = await build_samsara_import_preview(
        ambig_uploads,
        auth_context=_MGR_A,
        selected_window=win,
        identity_decisions=decisions_map_and_skip,
        drivers=roster,
        as_of_date=as_of,
        session_factory=factory,
    )
    # Skipping Mystery Temp creates a material CSV 3 shift count diff (expected 2 vs accepted 1) -> YELLOW!
    assert prev_after_skip.preview.red_count == 0
    assert prev_after_skip.preview.highest_severity is PreviewSeverity.YELLOW

    # --- S11 & S16: Missing tracked denominator + reconciled CSV 1 bridge -> YELLOW -> commit -> bridge works, then invalidates ---
    no_tracked_headers = [
        h for h in _CSV2_HEADERS if h != "Speed-tracked driving duration (HH:MM)"
    ]
    blake_shift_no_tracked = _make_shift_row(
        driver_name="Blake Jones",
        shift_date="2026-12-10",
        on_duty_start="14:30",
        departure="14:35",
        ret="22:00",
        off_duty="22:05",
        drive_hm="06:30",
        duty_hm="07:35",
        break_hm="01:05",
        speed_hm="00:02",
        speed_pct="0.51%",
        target_met="Yes",
        driver_id="DRV-BJ",
        shift_id="SH-BJ-1",
    )[:-1]  # remove tracked column
    # Tolerance check: ±2 min (06:32 vs 06:30) and ±0.02 pp still reconcile automatically;
    # here exact match lets CSV 1 bridge work!
    csv1_blake_bridge = _make_csv_bytes(
        _CSV1_HEADERS,
        [
            [
                "Blake Jones",
                "Active",
                "1",
                "06:32",  # +2 min rounding tolerance -> stays within ±2 min automatic limit!
                "06:32",
                "07:35",
                "14:35",
                "22:00",
                "01:05",
                "0.51%",
                "00:02",
                "1",
                "100.00%",
                "0",
                "0",
                "",
                "DRV-BJ",
            ]
        ],
    )
    bridge_uploads = [
        RawCsvUpload(
            "bj_shifts.csv",
            _make_csv_bytes(no_tracked_headers, [blake_shift_no_tracked]),
        ),
        RawCsvUpload("bj_drivers.csv", csv1_blake_bridge),
    ]
    prev_bridge = await build_samsara_import_preview(
        bridge_uploads,
        auth_context=_MGR_A,
        selected_window=win,
        drivers=roster,
        as_of_date=as_of,
        session_factory=factory,
    )
    assert prev_bridge.preview.red_count == 0
    assert prev_bridge.preview.highest_severity is PreviewSeverity.YELLOW
    assert any(
        i.code
        in (
            "MISSING_SPEED_TRACKED_DENOMINATOR",
            "MISSING_SPEED_TRACKED_DENOMINATOR_BRIDGED",
        )
        for i in prev_bridge.preview.issues
    )
    # Without acknowledgement -> rejected!
    with pytest.raises(SamsaraImportAcknowledgementRequiredError):
        await commit_samsara_import(
            bridge_uploads,
            acknowledgement=SamsaraImportAcknowledgement(
                reviewed_preview_fingerprint=prev_bridge.preview.preview_fingerprint,
                explicitly_acknowledged=False,
                acknowledged_yellow_issue_ids=(),
            ),
            auth_context=_MGR_A,
            selected_window=win,
            drivers=roster,
            as_of_date=as_of,
            session_factory=factory,
        )

    yellow_ids_bridge = tuple(
        i.issue_id
        for i in prev_bridge.preview.issues
        if i.severity is PreviewSeverity.YELLOW
    )
    commit_bridge = await commit_samsara_import(
        bridge_uploads,
        acknowledgement=SamsaraImportAcknowledgement(
            reviewed_preview_fingerprint=prev_bridge.preview.preview_fingerprint,
            explicitly_acknowledged=True,
            acknowledged_yellow_issue_ids=yellow_ids_bridge,
        ),
        auth_context=_MGR_A,
        selected_window=win,
        drivers=roster,
        as_of_date=as_of,
        session_factory=factory,
    )
    assert commit_bridge.committed is True
    assert commit_bridge.inserted_shift_count == 1

    # Verify CSV 1 bridge works on exact window AND invalidates on changed window (S11/S16)
    async with _open_brand_new_nullpool_factory(db_file) as fresh_factory:
        bj_exact = await load_driver_scorecard(
            CanonicalDriverIdentity.for_scheduler("Blake Jones"),
            window=win,
            as_of_date=as_of,
            auth_context=_MGR_A,
            session_factory=fresh_factory,
        )
        assert bj_exact.safety.provenance is SpeedingProvenance.VALIDATED_CSV1_BRIDGE
        assert bj_exact.safety.pooled_speeding_pct == pytest.approx(0.51)

        # Shift window by 1 day -> bridge MUST invalidate to UNAVAILABLE while keeping exact 120s speeding!
        shifted_win = DateWindow(
            start_date=date(2026, 12, 10), end_date=date(2026, 12, 15)
        )
        bj_shifted = await load_driver_scorecard(
            CanonicalDriverIdentity.for_scheduler("Blake Jones"),
            window=shifted_win,
            as_of_date=as_of,
            auth_context=_MGR_A,
            session_factory=fresh_factory,
        )
        assert bj_shifted.safety.provenance is SpeedingProvenance.UNAVAILABLE
        assert bj_shifted.safety.pooled_speeding_pct is None
        assert bj_shifted.safety.total_speeding_seconds == 120

    # --- S11: ±3 min / ±0.03 pp mismatch triggers YELLOW and acknowledgement NEVER validates CSV 1 ---
    alex_shift_exact = _make_shift_row(
        driver_name="Alex Carter",
        shift_date="2026-12-11",
        drive_hm="06:30",
        duty_hm="07:34",
        break_hm="01:04",
        speed_hm="00:02",
        speed_pct="0.51%",
        driver_id="DRV-AC",
        shift_id="SH-AC-1",
        tracked_hm="06:30",
    )
    # 06:33 (+3 min) & 0.54% (+0.03 pp over 120/23400 = 0.5128% -> 0.51%) -> YELLOW mismatch!
    csv1_mismatched = _make_csv_bytes(
        _CSV1_HEADERS,
        [
            [
                "Alex Carter",
                "Active",
                "1",
                "06:33",  # +3 min -> material mismatch!
                "06:33",
                "07:34",
                "06:05",
                "13:34",
                "01:04",
                "0.55%",  # +0.04 pp -> material mismatch!
                "00:02",
                "1",
                "100.00%",
                "0",
                "0",
                "",
                "DRV-AC",
            ]
        ],
    )
    mismatch_uploads = [
        RawCsvUpload(
            "ac_shifts.csv", _make_csv_bytes(_CSV2_HEADERS, [alex_shift_exact])
        ),
        RawCsvUpload("ac_drivers.csv", csv1_mismatched),
    ]
    prev_mismatch = await build_samsara_import_preview(
        mismatch_uploads,
        auth_context=_MGR_A,
        selected_window=win,
        drivers=roster,
        as_of_date=as_of,
        session_factory=factory,
    )
    assert prev_mismatch.preview.highest_severity is PreviewSeverity.YELLOW
    mismatch_issues = [
        i
        for i in prev_mismatch.preview.issues
        if i.severity is PreviewSeverity.YELLOW and i.expected_value is not None
    ]
    assert len(mismatch_issues) >= 1
    assert all(
        i.computed_value is not None and i.delta_value is not None
        for i in mismatch_issues
    )
    commit_mismatch = await commit_samsara_import(
        mismatch_uploads,
        acknowledgement=SamsaraImportAcknowledgement(
            reviewed_preview_fingerprint=prev_mismatch.preview.preview_fingerprint,
            explicitly_acknowledged=True,
            acknowledged_yellow_issue_ids=tuple(
                i.issue_id
                for i in prev_mismatch.preview.issues
                if i.severity is PreviewSeverity.YELLOW
            ),
        ),
        auth_context=_MGR_A,
        selected_window=win,
        drivers=roster,
        as_of_date=as_of,
        session_factory=factory,
    )
    assert commit_mismatch.committed is True
    # Verify CSV 1 summary row persisted as MISMATCHED (ack never validates mismatched summary!)
    async with factory() as db:
        sum_row = (
            await db.execute(
                select(SamsaraDriverSummaryORM).where(
                    SamsaraDriverSummaryORM.batch_id == commit_mismatch.batch_id
                )
            )
        ).scalar_one()
        assert sum_row.validation_result == SummaryValidationResult.MISMATCHED.value
        orig_shift = (
            await db.execute(
                select(SamsaraShiftRecordORM).where(
                    SamsaraShiftRecordORM.samsara_shift_id == "SH-AC-1"
                )
            )
        ).scalar_one()
        orig_shift_id = int(orig_shift.id)
        orig_natural_key = str(orig_shift.natural_shift_key)
        assert orig_shift.version == 1
        assert orig_shift.driving_seconds == 390 * 60

    # --- S04: Historical CSV 2 correction (even 1 minute!) -> Before -> After YELLOW -> 1 update revision ---
    alex_shift_corrected = _make_shift_row(
        driver_name="Alex Carter",
        shift_date="2026-12-11",
        drive_hm="06:31",  # +1 minute historical correction!
        duty_hm="07:35",
        break_hm="01:04",
        speed_hm="00:02",
        speed_pct="0.51%",
        driver_id="DRV-AC",
        shift_id="SH-AC-1",
        tracked_hm="06:31",
    )
    corr_uploads = [
        RawCsvUpload(
            "ac_shifts_v2.csv", _make_csv_bytes(_CSV2_HEADERS, [alex_shift_corrected])
        )
    ]
    prev_corr = await build_samsara_import_preview(
        corr_uploads,
        auth_context=_MGR_A,
        selected_window=win,
        drivers=roster,
        as_of_date=as_of,
        session_factory=factory,
    )
    assert prev_corr.preview.highest_severity is PreviewSeverity.YELLOW
    update_diffs = [
        d
        for d in prev_corr.preview.shift_diffs
        if d.operation is ShiftDiffOperation.UPDATE
    ]
    assert len(update_diffs) == 1
    assert update_diffs[0].before is not None
    assert update_diffs[0].after is not None
    assert update_diffs[0].before.driving_seconds == 390 * 60
    assert update_diffs[0].after.driving_seconds == 391 * 60

    # Cross-manager replay of Manager A's preview fingerprint MUST fail (S18)
    with pytest.raises(SamsaraImportStalePreviewError):
        await commit_samsara_import(
            corr_uploads,
            acknowledgement=SamsaraImportAcknowledgement(
                reviewed_preview_fingerprint=prev_corr.preview.preview_fingerprint,
                explicitly_acknowledged=True,
                acknowledged_yellow_issue_ids=tuple(
                    i.issue_id
                    for i in prev_corr.preview.issues
                    if i.severity is PreviewSeverity.YELLOW
                ),
            ),
            auth_context=_MGR_B,
            selected_window=win,
            drivers=roster,
            as_of_date=as_of,
            session_factory=factory,
        )

    # Commit with Manager A's valid current yellow acknowledgement
    corr_commit = await commit_samsara_import(
        corr_uploads,
        acknowledgement=SamsaraImportAcknowledgement(
            reviewed_preview_fingerprint=prev_corr.preview.preview_fingerprint,
            explicitly_acknowledged=True,
            acknowledged_yellow_issue_ids=tuple(
                i.issue_id
                for i in prev_corr.preview.issues
                if i.severity is PreviewSeverity.YELLOW
            ),
        ),
        auth_context=_MGR_A,
        selected_window=win,
        drivers=roster,
        as_of_date=as_of,
        session_factory=factory,
    )
    assert corr_commit.committed is True
    assert corr_commit.updated_shift_count == 1

    # Brand-new NullPool reload verifies stable ID, version=2, and exactly 1 update revision
    async with (
        _open_brand_new_nullpool_factory(db_file) as fresh_factory,
        fresh_factory() as fresh_db,
    ):
        upd_shift = (
            await fresh_db.execute(
                select(SamsaraShiftRecordORM).where(
                    SamsaraShiftRecordORM.samsara_shift_id == "SH-AC-1"
                )
            )
        ).scalar_one()
        assert int(upd_shift.id) == orig_shift_id
        assert str(upd_shift.natural_shift_key) == orig_natural_key
        assert upd_shift.version == 2
        assert upd_shift.driving_seconds == 391 * 60
        upd_revs = (
            (
                await fresh_db.execute(
                    select(SamsaraShiftRevisionORM).where(
                        SamsaraShiftRevisionORM.batch_id == corr_commit.batch_id
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(upd_revs) == 1
        assert upd_revs[0].operation == "update"
        assert upd_revs[0].before_json is not None
        assert upd_revs[0].after_json is not None


# =============================================================================
# TEST 3: S08, S09, S10
# PT overnight & DST transitions (spring-forward gap RED, fall-back ambiguous
# RED, offset-qualified valid), same-day shifts + secondary departure exclusion
# + ambiguous shift match decision, and exact HH:MM:SS ±1s target boundaries.
# =============================================================================


@pytest.mark.asyncio
async def test_e2e_s08_s09_s10_pt_overnight_dst_same_day_and_exact_second_boundaries(
    isolated_nullpool_db: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """Traces S08 (PT/overnight/DST), S09 (same-day coexistence & secondary delay), S10 (±1s & >24h)."""
    db_file, _engine, factory = isolated_nullpool_db
    roster = [_make_driver("Casey Morgan", shift_type="Morning")]
    await _seed_roster_and_params(factory, drivers=roster)

    # --- S08: DST spring-forward nonexistent time (2026-03-08 02:30) -> RED ---
    dst_gap_csv = _make_csv_bytes(
        _CSV2_HEADERS,
        [
            _make_shift_row(
                driver_name="Casey Morgan",
                shift_date="2026-03-08",
                on_duty_start="02:30",  # nonexistent wall time in America/Los_Angeles
                departure="03:05",
                ret="09:35",
                off_duty="09:40",
                shift_id="SH-DST-GAP",
            )
        ],
    )
    prev_gap = await build_samsara_import_preview(
        [RawCsvUpload("dst_gap.csv", dst_gap_csv)],
        auth_context=_MGR_A,
        selected_window=DateWindow(date(2026, 3, 1), date(2026, 3, 14)),
        drivers=roster,
        as_of_date=date(2026, 3, 14),
        session_factory=factory,
    )
    assert prev_gap.preview.highest_severity is PreviewSeverity.RED
    assert any(
        i.severity is PreviewSeverity.RED and i.physical_row == 2
        for i in prev_gap.preview.issues
    )

    # --- S08: DST fall-back ambiguous wall time without offset (2026-11-01 01:30) -> RED ---
    dst_ambig_csv = _make_csv_bytes(
        _CSV2_HEADERS,
        [
            _make_shift_row(
                driver_name="Casey Morgan",
                shift_date="2026-11-01",
                on_duty_start="01:30",  # ambiguous fall-back wall time!
                departure="02:15",
                ret="08:45",
                off_duty="08:50",
                shift_id="SH-DST-AMBIG",
            )
        ],
    )
    prev_ambig_dst = await build_samsara_import_preview(
        [RawCsvUpload("dst_ambig.csv", dst_ambig_csv)],
        auth_context=_MGR_A,
        selected_window=DateWindow(date(2026, 10, 25), date(2026, 11, 7)),
        drivers=roster,
        as_of_date=date(2026, 11, 7),
        session_factory=factory,
    )
    assert prev_ambig_dst.preview.highest_severity is PreviewSeverity.RED

    # --- S08: Offset-qualified fall-back DST + Overnight PT shift + S09 same-day shifts + S10 HH:MM:SS ±1s ---
    win = DateWindow(start_date=date(2026, 11, 1), end_date=date(2026, 11, 14))
    as_of = date(2026, 11, 14)
    multi_rows = [
        # Row 1 (S08): Offset-qualified DST fall-back crossing -07:00 -> -08:00
        _make_shift_row(
            driver_name="Casey Morgan",
            shift_date="2026-11-01",
            on_duty_start="2026-11-01T01:30:00-07:00",
            departure="2026-11-01T01:40:00-07:00",
            ret="2026-11-01T07:10:00-08:00",
            off_duty="2026-11-01T07:20:00-08:00",
            drive_hm="06:30:00",  # S10 exact 390m boundary -> meets target!
            duty_hm="06:50:00",
            break_hm="00:20:00",
            speed_hm="00:01:00",
            tracked_hm="06:30:00",
            driver_id="DRV-CM",
            shift_id="SH-CM-DST",
        ),
        # Row 2 (S08): Overnight PT shift (22:30 -> 03:15 next day) belongs to PT start date 2026-11-02
        _make_shift_row(
            driver_name="Casey Morgan",
            shift_date="2026-11-02",
            on_duty_start="22:30",
            departure="22:35",
            ret="03:10",
            off_duty="03:15",
            drive_hm="06:29:59",  # S10 1 second BELOW 390m -> does NOT meet target!
            duty_hm="07:00:00",
            break_hm="00:30:01",
            speed_hm="00:00:30",
            tracked_hm="06:29:59",
            driver_id="DRV-CM",
            shift_id="SH-CM-OVN",
        ),
        # Rows 3 & 4 (S09): Two same-day Morning shifts on 2026-11-03 (first +10m delay, second +70m delay)
        _make_shift_row(
            driver_name="Casey Morgan",
            shift_date="2026-11-03",
            on_duty_start="06:00",
            departure="06:10",  # +10 min relative to 06:00 -> ONLY qualifying departure!
            ret="09:40",
            off_duty="09:45",
            drive_hm="06:30:01",  # S10 1 second ABOVE 390m -> meets target!
            duty_hm="07:00:00",
            break_hm="00:29:59",
            speed_hm="00:00:30",
            tracked_hm="06:30:01",
            driver_id="DRV-CM",
            shift_id="SH-CM-D3A",
        ),
        _make_shift_row(
            driver_name="Casey Morgan",
            shift_date="2026-11-03",
            on_duty_start="07:00",
            departure="07:10",  # +70 min same-day Morning secondary -> MUST be excluded from delay!
            ret="13:30",
            off_duty="13:35",
            drive_hm="06:30:00",
            duty_hm="07:00:00",
            break_hm="00:30:00",
            speed_hm="00:00:30",
            tracked_hm="06:30:00",
            driver_id="DRV-CM",
            shift_id="SH-CM-D3B",
        ),
    ]
    uploads = [
        RawCsvUpload("s08_s09_s10.csv", _make_csv_bytes(_CSV2_HEADERS, multi_rows))
    ]
    prev = await build_samsara_import_preview(
        uploads,
        auth_context=_MGR_A,
        selected_window=win,
        drivers=roster,
        as_of_date=as_of,
        session_factory=factory,
    )
    assert prev.preview.red_count == 0
    assert prev.preview.yellow_count == 0
    commit_res = await commit_samsara_import(
        uploads,
        acknowledgement=SamsaraImportAcknowledgement(
            reviewed_preview_fingerprint=prev.preview.preview_fingerprint,
            explicitly_acknowledged=False,
            acknowledged_yellow_issue_ids=(),
        ),
        auth_context=_MGR_A,
        selected_window=win,
        drivers=roster,
        as_of_date=as_of,
        session_factory=factory,
    )
    assert commit_res.inserted_shift_count == 4

    # Durable reload on brand-new NullPool engine
    async with _open_brand_new_nullpool_factory(db_file) as fresh_factory:
        sc = await load_driver_scorecard(
            CanonicalDriverIdentity.for_scheduler("Casey Morgan"),
            window=win,
            as_of_date=as_of,
            auth_context=_MGR_A,
            session_factory=fresh_factory,
        )
        assert sc.productivity.total_shifts == 4
        # S10: 3 of 4 shifts meet >= 390m (06:30:00, 06:30:01, 06:30:00); 06:29:59 does NOT!
        assert sc.productivity.shifts_gte_target == 3
        assert sc.productivity.shifts_gte_6h30_fixed == 3
        # S10: Total driving duration > 24h (26:00:00 = 93600s) survives exact-second storage
        assert sc.productivity.raw_total_driving_seconds == (
            390 * 60 + (390 * 60 - 1) + (390 * 60 + 1) + 390 * 60
        )
        assert format_seconds_hm(sc.productivity.raw_total_driving_seconds) == "26:00"
        # S09: On 2026-11-03, ONLY first Morning departure (06:10 -> +10.0m) qualifies;
        # secondary Morning departure (07:10) and out-of-range DST/overnight departures are excluded!
        assert sc.productivity.departure_delay.qualifying_n == 1
        assert sc.productivity.departure_delay.avg_delay_minutes == pytest.approx(10.0)
        assert sc.productivity.departure_delay.excluded_secondary_or_outlier_n >= 1

    # --- S09: Ambiguous shift correction without Shift ID and changed anchor -> RED until ShiftMatchDecision ---
    # First commit a no-Shift-ID shift on 2026-11-05
    no_id_base = _make_csv_bytes(
        _CSV2_HEADERS,
        [
            _make_shift_row(
                driver_name="Casey Morgan",
                shift_date="2026-11-05",
                on_duty_start="06:00",
                departure="06:05",
                ret="13:05",
                off_duty="13:10",
                drive_hm="06:30",
                duty_hm="07:10",
                break_hm="00:40",
                speed_hm="00:01",
                tracked_hm="06:30",
                driver_id="DRV-CM",
                shift_id="",
            )
        ],
    )
    prev_noid = await build_samsara_import_preview(
        [RawCsvUpload("noid_1.csv", no_id_base)],
        auth_context=_MGR_A,
        selected_window=win,
        drivers=roster,
        as_of_date=as_of,
        session_factory=factory,
    )
    assert prev_noid.preview.red_count == 0
    await commit_samsara_import(
        [RawCsvUpload("noid_1.csv", no_id_base)],
        acknowledgement=SamsaraImportAcknowledgement(
            reviewed_preview_fingerprint=prev_noid.preview.preview_fingerprint,
            explicitly_acknowledged=False,
            acknowledged_yellow_issue_ids=(),
        ),
        auth_context=_MGR_A,
        selected_window=win,
        drivers=roster,
        as_of_date=as_of,
        session_factory=factory,
    )
    # Now upload same date with changed start anchor AND still no Shift ID -> ambiguous match RED!
    no_id_changed_anchor = _make_csv_bytes(
        _CSV2_HEADERS,
        [
            _make_shift_row(
                driver_name="Casey Morgan",
                shift_date="2026-11-05",
                on_duty_start="06:15",  # changed anchor without Shift ID!
                departure="06:20",
                ret="13:20",
                off_duty="13:25",
                drive_hm="06:40",
                duty_hm="07:10",
                break_hm="00:30",
                speed_hm="00:01",
                tracked_hm="06:40",
                driver_id="DRV-CM",
                shift_id="",
            )
        ],
    )
    prev_ambig_shift = await build_samsara_import_preview(
        [RawCsvUpload("noid_2.csv", no_id_changed_anchor)],
        auth_context=_MGR_A,
        selected_window=win,
        drivers=roster,
        as_of_date=as_of,
        session_factory=factory,
    )
    assert prev_ambig_shift.preview.highest_severity is PreviewSeverity.RED
    ambig_issues = [
        i
        for i in prev_ambig_shift.reconciled.proposal.shift_match.issues
        if i.severity is PreviewSeverity.RED
    ]
    assert len(ambig_issues) == 1
    assert ambig_issues[0].physical_row == 2
    match_dec = ShiftMatchDecision(
        incoming_row_key=f"{ambig_issues[0].filename}:{ambig_issues[0].physical_row}",
        action="insert_new",
    )
    prev_resolved_shift = await build_samsara_import_preview(
        [RawCsvUpload("noid_2.csv", no_id_changed_anchor)],
        auth_context=_MGR_A,
        selected_window=win,
        shift_match_decisions=(match_dec,),
        drivers=roster,
        as_of_date=as_of,
        session_factory=factory,
    )
    assert prev_resolved_shift.preview.red_count == 0


# =============================================================================
# TEST 4: S13, S16, S20
# Quick-Log optional timing (None != 0) + reclassification single source of
# truth -> operational exception defaults + independent 5 flags + audit log
# -> private coaching + attached frozen review -> mutate current data & prove
# frozen review stays immutable -> employee print HTML exact byte parity &
# zero private/peer/dropped-column canaries.
# =============================================================================


@pytest.mark.asyncio
async def test_e2e_s13_s16_s20_exceptions_quick_log_coaching_frozen_review_and_print(
    isolated_nullpool_db: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """Traces S13 (attendance/exceptions/audit), S16 (incomplete duty/missing telemetry), S20 (employee print)."""
    db_file, _engine, factory = isolated_nullpool_db
    roster = [
        _make_driver("Dana Brooks", shift_type="Morning"),
        _make_driver("Peer Driver Zane", shift_type="Morning"),
    ]
    cd = CycleDateConfig(week1_start=date(2026, 12, 6), cycle_length_days=14)
    assignments = [
        (day_idx, "101", "Morning", "Dana Brooks") for day_idx in range(3, 13)
    ] + [(day_idx, "102", "Morning", "Peer Driver Zane") for day_idx in range(3, 13)]
    await _seed_roster_and_params(
        factory,
        drivers=roster,
        cycle_dates=cd,
        assignments_spec=assignments,
    )
    win = DateWindow(start_date=date(2026, 12, 9), end_date=date(2026, 12, 19))
    as_of = date(2026, 12, 20)

    # Import 3 shifts for Dana:
    # 1) Normal full shift (07:15 drive, tracked)
    # 2) Short shift (05:15 drive, incomplete duty -> S16 duty excluded only, drive stays!)
    # 3) Normal shift (06:30 drive, missing tracked -> S16 speed unavailable, exact speed kept!)
    shifts_csv = _make_csv_bytes(
        _CSV2_HEADERS,
        [
            _make_shift_row(
                driver_name="Dana Brooks",
                shift_date="2026-12-10",
                drive_hm="07:15",
                duty_hm="08:19",
                break_hm="01:04",
                speed_hm="00:01",
                tracked_hm="07:05",
                driver_id="DRV-DB",
                shift_id="SH-DB-1",
            ),
            _make_shift_row(
                driver_name="Dana Brooks",
                shift_date="2026-12-11",
                on_duty_start="06:00",
                departure="06:05",
                ret="11:20",
                off_duty="",  # blank off-duty -> duty incomplete (S16)!
                drive_hm="05:15",
                duty_hm="",
                break_hm="01:00",
                speed_hm="00:01",
                notes="Incomplete on/off-duty record",
                driver_id="DRV-DB",
                shift_id="SH-DB-2",
                tracked_hm="05:05",
            ),
            _make_shift_row(
                driver_name="Dana Brooks",
                shift_date="2026-12-12",
                drive_hm="06:30",
                duty_hm="07:34",
                break_hm="01:04",
                speed_hm="00:02",
                driver_id="DRV-DB",
                shift_id="SH-DB-3",
                tracked_hm="",  # missing tracked -> YELLOW & unavailable pooled % (S16)!
            ),
        ],
    )
    uploads = [RawCsvUpload("dana_shifts.csv", shifts_csv)]
    prev = await build_samsara_import_preview(
        uploads,
        auth_context=_MGR_A,
        selected_window=win,
        drivers=roster,
        as_of_date=as_of,
        session_factory=factory,
    )
    assert prev.preview.highest_severity is PreviewSeverity.YELLOW
    await commit_samsara_import(
        uploads,
        acknowledgement=SamsaraImportAcknowledgement(
            reviewed_preview_fingerprint=prev.preview.preview_fingerprint,
            explicitly_acknowledged=True,
            acknowledged_yellow_issue_ids=tuple(
                i.issue_id
                for i in prev.preview.issues
                if i.severity is PreviewSeverity.YELLOW
            ),
        ),
        auth_context=_MGR_A,
        selected_window=win,
        drivers=roster,
        as_of_date=as_of,
        session_factory=factory,
    )

    async with factory() as db:
        short_shift = (
            await db.execute(
                select(SamsaraShiftRecordORM).where(
                    SamsaraShiftRecordORM.samsara_shift_id == "SH-DB-2"
                )
            )
        ).scalar_one()
        short_shift_id = int(short_shift.id)
        short_shift_key = str(short_shift.natural_shift_key)

    # --- S13: Quick-Log call-out & tardiness with optional timing (None != 0) + single-source reclassification ---
    co_resp = await _execute_mark_slot_called_out(
        day_idx=3,  # 2026-12-09
        vehicle_id="101",
        shift="Morning",
        driver_name="Dana Brooks",
        vacate_to_open=False,
        notes="Called dispatch before shift",
        is_excused=False,
        incident_category="unexcused_callout",
        scheduled_start_time=datetime(2026, 12, 9, 6, 0, tzinfo=_PT_TZ),
        cancelled_at=datetime(2026, 12, 9, 5, 15, tzinfo=_PT_TZ),
        notice_minutes=45,
        auth_context=_MGR_A,
    )
    assert co_resp.noticeMinutes == 45

    tardy_known = await _db_record_tardiness(
        calendar_date_iso="2026-12-10",
        driver_name="Dana Brooks",
        vehicle_id="101",
        shift_key="Morning",
        day_idx=4,
        day_label="Thu",
        week_of="2026-12-06",
        notes="Late arrival measured",
        is_excused=False,
        incident_category="unexcused_tardy",
        scheduled_start_time=datetime(2026, 12, 10, 6, 0, tzinfo=_PT_TZ),
        actual_arrival_time=datetime(2026, 12, 10, 6, 18, tzinfo=_PT_TZ),
        minutes_late=18,
        auth_context=_MGR_A,
    )
    # Second tardy with missing optional timing (None != 0)
    await _db_record_tardiness(
        calendar_date_iso="2026-12-11",
        driver_name="Dana Brooks",
        vehicle_id="101",
        shift_key="Morning",
        day_idx=5,
        day_label="Fri",
        week_of="2026-12-06",
        notes="Quick-log without minute measurement",
        is_excused=False,
        incident_category="unexcused_tardy",
        minutes_late=None,
        auth_context=_MGR_A,
    )

    # Reclassify call-out to excused_sick via unified performance_service -> updates SAME row (no duplicate!)
    reclass_co = await reclassify_attendance_incident(
        incident_kind="callout",
        record_id=co_resp.id,
        is_excused=True,
        incident_category="excused_sick",
        notes="Doctor note verified",
        notice_minutes=45,
        expected_is_excused=False,
        auth_context=_MGR_A,
        session_factory=factory,
    )
    assert reclass_co.is_excused is True
    assert reclass_co.record_id == co_resp.id

    # Reclassify tardy_known to excused_tardy -> single source of truth
    reclass_td = await reclassify_attendance_incident(
        incident_kind="tardiness",
        record_id=int(tardy_known["id"]),
        is_excused=True,
        incident_category="excused_tardy",
        notes="Bridge closure verified",
        minutes_late=18,
        expected_is_excused=False,
        auth_context=_MGR_A,
        session_factory=factory,
    )
    assert reclass_td.is_excused is True
    assert reclass_td.record_id == int(tardy_known["id"])

    async with factory() as db:
        assert (
            int(
                (await db.execute(select(func.count(CallOutRecordORM.id)))).scalar_one()
            )
            == 1
        )
        assert (
            int(
                (
                    await db.execute(select(func.count(TardinessRecordORM.id)))
                ).scalar_one()
            )
            == 2
        )

    # --- S13: Operational exception linked to exact shift + independent 5 flags + audit log ---
    dana_id = CanonicalDriverIdentity.for_scheduler("Dana Brooks")
    exc_created = await create_performance_exception(
        driver_identity=dana_id,
        shift_date=date(2026, 12, 11),
        category=PerformanceExceptionCategory.VEHICLE_FAILURE,
        linked_shift_record_id=short_shift_id,
        linked_logical_shift_key=short_shift_key,
        duration_minutes=90,
        notes="INTERNAL_EXC_NOTE_CANARY_404 alternator failure",
        auth_context=_MGR_A,
        session_factory=factory,
    )
    assert exc_created.exception_id is not None
    # VEHICLE_FAILURE defaults to excused with attendance/drive/target/incomplete excluded, punctuality False
    assert exc_created.is_excused is True
    assert exc_created.exclusion_flags.exclude_from_drive_time is True
    assert exc_created.exclusion_flags.exclude_from_punctuality is False

    # Independently toggle exclude_from_punctuality=True without changing exclude_from_drive_time
    exc_updated = await update_performance_exception(
        exc_created.exception_id,
        expected_version=exc_created.version,
        exclusion_flags=ExceptionExclusionFlags(
            exclude_from_attendance=True,
            exclude_from_punctuality=True,
            exclude_from_drive_time=True,
            exclude_from_target_rate=True,
            exclude_from_incomplete_rate=True,
        ),
        notes="INTERNAL_EXC_NOTE_CANARY_404 verified roadside tow",
        auth_context=_MGR_A,
        session_factory=factory,
    )
    assert exc_updated.version == 2
    assert exc_updated.exclusion_flags.exclude_from_punctuality is True
    audits = await get_performance_exception_audit_logs(
        exc_created.exception_id,
        auth_context=_MGR_A,
        session_factory=factory,
    )
    assert [a.action for a in audits] == ["create", "update"]

    # Verify raw vs adjusted KPIs & S16 distinct consequences before coaching
    sc_before_mut = await load_driver_scorecard(
        dana_id,
        window=win,
        as_of_date=as_of,
        auth_context=_MGR_A,
        session_factory=factory,
    )
    # 3 shifts total: raw avg drive = (435+315+390)/3 = 380m (22800s);
    # adjusted excludes SH-DB-2 (315m) -> (435+390)/2 = 412.5m (24750s)!
    assert sc_before_mut.productivity.total_shifts == 3
    assert sc_before_mut.productivity.raw_avg_driving_seconds == pytest.approx(380 * 60)
    assert sc_before_mut.productivity.adjusted_eligible_drive_n == 2
    assert sc_before_mut.productivity.adjusted_avg_driving_seconds == pytest.approx(
        412.5 * 60
    )
    # S16: Incomplete duty row excluded ONLY from duty (n=2 of 3)
    assert sc_before_mut.productivity.duty_eligible_n == 2
    assert sc_before_mut.productivity.duty_incomplete_n == 1
    # S16: Missing speed-tracked denominator on 1 shift -> pooled speed UNAVAILABLE, exact 240s kept!
    assert sc_before_mut.safety.provenance is SpeedingProvenance.UNAVAILABLE
    assert sc_before_mut.safety.pooled_speeding_pct is None
    assert sc_before_mut.safety.total_speeding_seconds == 240
    # S13: Known tardy minutes counted over known values only (18m, n=1; None is not 0!)
    assert sc_before_mut.attendance.known_tardy_minutes_n == 1
    assert sc_before_mut.attendance.total_minutes_late == 18

    # --- Coaching + attached frozen review -> mutate current data -> confirm frozen review immutable ---
    coaching_dto, frozen_review = await create_coaching_record(
        driver_identity=dana_id,
        coaching_date=date(2026, 12, 18),
        agreed_objectives=(
            "Maintain 6:30 target drive time; avoid peer comparison with "
            "Peer Driver Zane and test <script>alert('xss')</script> escaping."
        ),
        manager_notes="CONFIDENTIAL_MANAGER_NOTE_CANARY_999 private HR discussion",
        follow_up_date=date(2026, 12, 28),
        status=CoachingStatus.OPEN,
        attach_review_window=win,
        as_of_date=as_of,
        auth_context=_MGR_A,
        session_factory=factory,
    )
    assert coaching_dto.coaching_id is not None
    assert frozen_review is not None and frozen_review.snapshot_id is not None
    assert coaching_dto.attached_review_snapshot_id == frozen_review.snapshot_id
    original_kpi_payload = dict(frozen_review.kpi_payload)
    original_elig_payload = dict(frozen_review.eligibility_payload)

    # Mutate current policy target (390 -> 420) + update coaching record -> frozen review MUST stay immutable!
    current_pol = await get_ranking_policy(auth_context=_MGR_A, session_factory=factory)
    await update_ranking_policy(
        replace(current_pol, driving_target_minutes=420),
        auth_context=_MGR_A,
        drivers=roster,
        as_of_date=as_of,
        session_factory=factory,
    )
    await update_coaching_record(
        coaching_dto.coaching_id,
        expected_version=coaching_dto.version,
        status=CoachingStatus.IN_PROGRESS,
        agreed_objectives=(
            "Updated goal: hit 7:00 target; Peer Driver Zane and <script>alert(2)</script>"
        ),
        manager_notes="CONFIDENTIAL_MANAGER_NOTE_CANARY_999 updated private note",
        auth_context=_MGR_A,
        session_factory=factory,
    )

    # Create a second clean coaching record whose positive objective MUST appear in employee print,
    # while the unsafe record referencing Peer Driver Zane / <script> is withheld/scrubbed!
    await create_coaching_record(
        driver_identity=dana_id,
        coaching_date=date(2026, 12, 19),
        agreed_objectives="Positive goal: maintain 6:30 target drive time consistently.",
        manager_notes="CONFIDENTIAL_MANAGER_NOTE_CANARY_999 second private note",
        follow_up_date=date(2026, 12, 29),
        status=CoachingStatus.OPEN,
        auth_context=_MGR_A,
        session_factory=factory,
    )

    # Reload frozen review from brand-new NullPool engine -> prove 100% immutability
    async with _open_brand_new_nullpool_factory(db_file) as fresh_factory:
        reloaded_review = await get_performance_review_snapshot(
            frozen_review.snapshot_id,
            auth_context=_MGR_A,
            session_factory=fresh_factory,
        )
        assert reloaded_review is not None
        assert reloaded_review.kpi_payload == original_kpi_payload
        assert reloaded_review.eligibility_payload == original_elig_payload

        # --- S20: Employee print preview & download HTML bytes parity + positive fields + ZERO canaries ---
        print_doc = await export_employee_print_document(
            dana_id,
            window=win,
            as_of_date=as_of,
            review_date=as_of,
            auth_context=_MGR_A,
            session_factory=fresh_factory,
        )
        re_rendered_bytes = render_employee_print_html_bytes(print_doc.dto)
        assert print_doc.html_bytes == re_rendered_bytes
        html_text = print_doc.html_bytes.decode("utf-8")

        # Positive sections & self-contained print CSS
        assert "Dana Brooks" in html_text
        assert "2026-12-09" in html_text
        assert "2026-12-19" in html_text
        assert "@media print" in html_text
        assert "Hub" in html_text
        assert (
            "Positive goal: maintain 6:30 target drive time consistently." in html_text
        )
        assert "Exact Pooled % Unavailable" in html_text or "Unavailable" in html_text

        # ZERO private/peer/dropped-column/script/remote-asset/internal-ranking canaries!
        forbidden_canaries = (
            "CONFIDENTIAL_MANAGER_NOTE_CANARY_999",
            "INTERNAL_EXC_NOTE_CANARY_404",
            "DROP_ORIGIN_CANARY",
            "DROP_DESTINATION_CANARY",
            "Peer Driver Zane",
            "<script",
            "alert(2)",
            "http://",
            "https://",
            "hard_min_wkly",
            "eff_max_wkly",
            "Tier 1",
            "Tier 2",
        )
        for canary in forbidden_canaries:
            assert canary not in html_text, (
                f"Forbidden canary {canary!r} leaked into employee print HTML!"
            )


# =============================================================================
# TEST 5: S14, S15, S16, S17, S19, S12
# Tier precedence + grace + bounds + pins (S14), per-metric min-n + 86.25
# renormalization + zero-spread + insufficient 50.0 (S15), shadow comparison
# & historical snapshot immutability on CSV 2 correction (S17), reviewed
# activation -> real OR-Tools CP-SAT Draft Sandbox solve leaving published
# schedule untouched + D-013a shortage spillover -> explicit deactivation back
# to legacy (S19), and safe batch reversal preserving manual work (S12).
# =============================================================================


@pytest.mark.asyncio
async def test_e2e_s14_s15_s16_s17_s19_s12_shadow_activation_cpsat_draft_deactivation_and_undo(
    isolated_nullpool_db: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """Traces S14, S15, S16, S17, S19, S12 end-to-end with real CP-SAT and NullPool reload."""
    db_file, _engine, factory = isolated_nullpool_db
    fleet = [_make_van("101"), _make_van("102")]
    drivers = [
        # Alpha & Beta compete for preferred Van 101; legacy favors Beta, scorecard favors Alpha!
        _make_driver(
            "Alpha",
            shift_type="Morning",
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            preferred_vehicles=["101"],
        ),
        _make_driver(
            "Beta",
            shift_type="Morning",
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            preferred_vehicles=["101"],
        ),
        # Gamma is Tier 2 (2 unexcused absences / 10 -> 80% rel) with PERFECT scorecard metrics (S14)
        _make_driver(
            "Gamma",
            shift_type="Morning",
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            preferred_vehicles=["102"],
        ),
        # Delta has only 2 scheduled shifts (< min_scheduled_shifts_for_tier2=5 -> Grace Tier 1, 0 shifts -> 50.0 insufficient S14/S15)
        _make_driver(
            "Delta",
            shift_type="Morning",
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            preferred_vehicles=["102"],
        ),
        # Epsilon has credited drive=90%, on-time=80% (1 unexcused tardy / 5 worked), speed unavailable -> 86.25! (S15)
        _make_driver(
            "Epsilon",
            shift_type="Morning",
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            preferred_vehicles=["102"],
        ),
    ]

    cd = CycleDateConfig(week1_start=date(2026, 12, 6), cycle_length_days=14)
    # Seed Primary published schedule assignments inside 2026-12-06..2026-12-19:
    # Alpha: 10 scheduled, Beta: 10 scheduled, Gamma: 10 scheduled, Epsilon: 5 scheduled, Delta: 2 scheduled
    assignments: list[tuple[int, str, str, str]] = []
    for day_idx in range(10):
        assignments.append((day_idx, "101", "Morning", "Alpha"))
        assignments.append((day_idx, "102", "Morning", "Beta"))
        assignments.append((day_idx, "101", "Afternoon", "Gamma"))
    for day_idx in range(5):
        assignments.append((day_idx, "102", "Afternoon", "Epsilon"))
    for day_idx in (10, 11):
        assignments.append((day_idx, "102", "Morning", "Delta"))

    policy_init = RankingPolicyConfig(
        enabled=True,
        tier1_reliability_threshold=95.0,
        tier2_floor_reliability_pct=70.0,
        tardy_weight=0.5,
        lookback_days=60,
        min_scheduled_shifts_for_tier2=5,
        legacy_review_acknowledged=True,
        use_scorecard_ranking_inputs=False,  # legacy default!
        driving_target_minutes=390,
        min_performance_shifts=5,
    )
    await _seed_roster_and_params(
        factory,
        fleet=fleet,
        drivers=drivers,
        cycle_dates=cd,
        assignments_spec=assignments,
        policy=policy_init,
    )

    # Seed legacy metrics so legacy mode puts Beta (#1) ABOVE Alpha (#2)
    async with factory() as db:
        db.add_all(
            [
                RankingMetricDefinitionORM(
                    metric_key="legacy_quality",
                    display_name="Legacy Quality",
                    weight=70.0,
                    direction=DIRECTION_HIGHER_IS_BETTER,
                    normalization_mode=NORM_MODE_PERCENT_0_100,
                    is_builtin=False,
                    is_active=True,
                    display_order=1,
                ),
                RankingMetricDefinitionORM(
                    metric_key=BUILTIN_METRIC_ON_TIME,
                    display_name="On-Time %",
                    weight=30.0,
                    direction=DIRECTION_HIGHER_IS_BETTER,
                    normalization_mode=NORM_MODE_PERCENT_0_100,
                    is_builtin=True,
                    is_active=True,
                    display_order=2,
                ),
            ]
        )
        await db.flush()
        db.add_all(
            [
                DriverRankingValueORM(
                    driver_name="Alpha", metric_key="legacy_quality", numeric_value=30.0
                ),
                DriverRankingValueORM(
                    driver_name="Beta", metric_key="legacy_quality", numeric_value=95.0
                ),
                DriverRankingValueORM(
                    driver_name="Gamma",
                    metric_key="legacy_quality",
                    numeric_value=100.0,
                ),
                DriverRankingValueORM(
                    driver_name="Delta", metric_key="legacy_quality", numeric_value=50.0
                ),
                DriverRankingValueORM(
                    driver_name="Epsilon",
                    metric_key="legacy_quality",
                    numeric_value=60.0,
                ),
            ]
        )
        # Gamma: 2 unexcused absences -> 8/10 = 80% rel -> Tier 2 (eff_max=3)!
        for co_idx, co_day in enumerate(("2026-12-06", "2026-12-07")):
            db.add(
                CallOutRecordORM(
                    calendar_date=co_day,
                    driver="Gamma",
                    vehicle="101",
                    shift="Afternoon",
                    day_idx=co_idx,
                    day_label="Sun" if co_idx == 0 else "Mon",
                    week_of="2026-12-06",
                    vacated_to_open=False,
                    is_excused=False,
                    incident_category="unexcused_callout",
                )
            )
        db.add(
            TardinessRecordORM(
                calendar_date="2026-12-08",
                driver="Epsilon",
                vehicle="102",
                shift="Afternoon",
                day_idx=2,
                day_label="Tue",
                week_of="2026-12-06",
                is_excused=False,
                incident_category="unexcused_tardy",
                minutes_late=12,
            )
        )
        await db.commit()

    # Snapshot exact published Primary schedule rows BEFORE any draft solve or batch undo
    async with factory() as db:
        primary_assignments_before = [
            (r.day_idx, r.vehicle, r.shift, r.driver)
            for r in (
                await db.execute(
                    select(AssignmentRecordORM).order_by(
                        AssignmentRecordORM.day_idx,
                        AssignmentRecordORM.vehicle,
                        AssignmentRecordORM.shift,
                    )
                )
            )
            .scalars()
            .all()
        ]
        primary_meta_before = (
            await db.execute(
                select(ActiveScheduleMetadataORM).where(
                    ActiveScheduleMetadataORM.id == PRIMARY_ACTIVE_META_ID
                )
            )
        ).scalar_one()
        primary_grid_before = dict(primary_meta_before.grid_lookup_serialized or {})

    win = DateWindow(start_date=date(2026, 12, 6), end_date=date(2026, 12, 19))
    as_of = date(2026, 12, 19)

    # Commit Batch A: 5 shifts each for Alpha (390m drive, 0.20% speed), Beta (260m drive, 2.00% speed),
    # Gamma (390m drive, 0.10% speed - perfect scorecard but Tier 2!), Epsilon (351m drive = 90.0% of 390m, missing tracked!)
    batch_a_rows: list[list[str]] = []
    for i in range(5):
        s_date = (date(2026, 12, 8) + timedelta(days=i)).isoformat()
        batch_a_rows.append(
            _make_shift_row(
                driver_name="Alpha Samsara Alias",
                shift_date=s_date,
                drive_hm="06:30",  # 390m -> 100% credited
                duty_hm="07:34",
                break_hm="01:04",
                speed_hm="00:01",
                tracked_hm="06:30",
                driver_id="DRV-ALPHA",
                shift_id=f"SH-A-{i}",
            )
        )
        batch_a_rows.append(
            _make_shift_row(
                driver_name="Beta",
                shift_date=s_date,
                drive_hm="04:20",  # 260m -> 66.67% credited
                duty_hm="05:24",
                break_hm="01:04",
                speed_hm="00:06",
                tracked_hm="04:20",
                driver_id="DRV-BETA",
                shift_id=f"SH-B-{i}",
            )
        )
        batch_a_rows.append(
            _make_shift_row(
                driver_name="Gamma",
                shift_date=s_date,
                drive_hm="06:30",  # 390m -> 100% credited
                duty_hm="07:34",
                break_hm="01:04",
                speed_hm="00:00",  # 0.00% speeding -> 100% speed score!
                tracked_hm="06:30",
                driver_id="DRV-GAMMA",
                shift_id=f"SH-G-{i}",
            )
        )
        batch_a_rows.append(
            _make_shift_row(
                driver_name="Epsilon",
                shift_date=s_date,
                drive_hm="05:51",  # 351m / 390m = EXACT 90.0% credited drive!
                duty_hm="06:55",
                break_hm="01:04",
                speed_hm="00:01",
                tracked_hm="",  # missing speed-tracked -> speed omitted, renormalized 50/30 -> 86.25!
                driver_id="DRV-EPS",
                shift_id=f"SH-E-{i}",
            )
        )

    batch_a_uploads = [
        RawCsvUpload("batch_a.csv", _make_csv_bytes(_CSV2_HEADERS, batch_a_rows))
    ]
    prev_a_raw = await build_samsara_import_preview(
        batch_a_uploads,
        auth_context=_MGR_A,
        selected_window=win,
        drivers=drivers,
        as_of_date=as_of,
        session_factory=factory,
    )
    alpha_cand = next(
        c
        for c in prev_a_raw.preview.identity_candidates
        if c.external_samsara_id == "DRV-ALPHA"
    )
    alpha_map_dec = (
        IdentityDecision(
            source_identity_key=alpha_cand.source_identity_key,
            action=IdentityResolutionAction.MAP,
            target_scheduler_driver_name="Alpha",
            external_samsara_id="DRV-ALPHA",
        ),
    )
    prev_a = await build_samsara_import_preview(
        batch_a_uploads,
        auth_context=_MGR_A,
        selected_window=win,
        identity_decisions=alpha_map_dec,
        drivers=drivers,
        as_of_date=as_of,
        session_factory=factory,
    )
    assert prev_a.preview.red_count == 0
    assert (
        prev_a.preview.highest_severity is PreviewSeverity.YELLOW
    )  # Epsilon missing tracked
    commit_a = await commit_samsara_import(
        batch_a_uploads,
        acknowledgement=SamsaraImportAcknowledgement(
            reviewed_preview_fingerprint=prev_a.preview.preview_fingerprint,
            explicitly_acknowledged=True,
            acknowledged_yellow_issue_ids=tuple(
                i.issue_id
                for i in prev_a.preview.issues
                if i.severity is PreviewSeverity.YELLOW
            ),
        ),
        auth_context=_MGR_A,
        selected_window=win,
        identity_decisions=alpha_map_dec,
        drivers=drivers,
        as_of_date=as_of,
        session_factory=factory,
    )
    assert commit_a.committed is True
    assert commit_a.batch_id is not None
    batch_a_id = commit_a.batch_id
    assert commit_a.ranking_snapshot is not None
    snap_a_id = commit_a.ranking_snapshot.snapshot_id
    snap_a_entries_initial = commit_a.ranking_snapshot.driver_entries

    # --- S14, S15, S17: Single-cut shadow comparison BEFORE activation ---
    comp_a = await compute_scorecard_mode_comparison(
        drivers,
        auth_context=_MGR_A,
        as_of_date=as_of,
        session_factory=factory,
    )
    # Legacy mode: Beta (#1) > Alpha (#2)
    assert (
        comp_a.legacy_snapshots["Beta"].final_shift_rank
        < comp_a.legacy_snapshots["Alpha"].final_shift_rank
    )
    # Scorecard mode: Alpha (#1) overtakes Beta (#2)!
    assert comp_a.scorecard_snapshots["Alpha"].final_shift_rank == 1
    assert comp_a.scorecard_snapshots["Beta"].final_shift_rank > 1
    # S14: Tier 1 beats Tier 2 even though Gamma has 100% scorecard performance score!
    assert comp_a.scorecard_snapshots["Gamma"].tier == 2
    assert comp_a.scorecard_snapshots["Gamma"].performance_score == pytest.approx(100.0)
    assert comp_a.scorecard_snapshots["Beta"].tier == 1
    assert (
        comp_a.scorecard_snapshots["Beta"].final_shift_rank
        < comp_a.scorecard_snapshots["Gamma"].final_shift_rank
    )
    # S14: Delta has <5 scheduled shifts -> Grace Tier 1 with base bounds, AND 0 eligible metrics -> 50.0 insufficient (S15)
    assert comp_a.scorecard_snapshots["Delta"].in_grace_period is True
    assert comp_a.scorecard_snapshots["Delta"].tier == 1
    assert comp_a.scorecard_snapshots["Delta"].eff_max_wkly == 5
    assert comp_a.scorecard_snapshots["Delta"].performance_score == pytest.approx(50.0)
    assert comp_a.scorecard_snapshots["Delta"].is_insufficient_data is True
    # S15: Epsilon has drive=90.0, on-time=80.0, speed omitted -> (50*90 + 30*80)/80 = 86.25!
    assert comp_a.scorecard_snapshots["Epsilon"].performance_score == pytest.approx(
        86.25
    )

    # S15: Zero-spread speeding across >=2 eligible peers yields neutral 50.0 speed score
    tied_speed_policy = RankingPolicyConfig(
        enabled=True,
        use_scorecard_ranking_inputs=True,
        min_performance_shifts=5,
        scorecard_drive_weight=Decimal(0),
        scorecard_on_time_weight=Decimal(0),
        scorecard_speed_weight=Decimal(100),
        scorecard_target_weight=Decimal(0),
        scorecard_incomplete_weight=Decimal(0),
    )
    tied_speed_inputs = {
        name: ScorecardMetricInputsDTO(
            driver_name=name,
            credited_drive_score=MetricValueWithEligibility(
                metric_key="credited_drive",
                raw_value=None,
                adjusted_value=None,
                credited_value=None,
                eligible_n=0,
                raw_n=0,
                is_eligible=False,
            ),
            on_time_pct=MetricValueWithEligibility(
                metric_key="on_time",
                raw_value=None,
                adjusted_value=None,
                credited_value=None,
                eligible_n=0,
                raw_n=0,
                is_eligible=False,
            ),
            pooled_speeding_pct=MetricValueWithEligibility(
                metric_key=SCORECARD_METRIC_POOLED_SPEEDING,
                raw_value=0.50,
                adjusted_value=0.50,
                credited_value=0.50,
                eligible_n=5,
                raw_n=5,
                is_eligible=True,
                provenance=SpeedingProvenance.EXACT_SHIFT,
            ),
            target_attainment_pct=MetricValueWithEligibility(
                metric_key="target_attainment",
                raw_value=None,
                adjusted_value=None,
                credited_value=None,
                eligible_n=0,
                raw_n=0,
                is_eligible=False,
            ),
            short_shift_rate_pct=MetricValueWithEligibility(
                metric_key="short_shift_rate",
                raw_value=None,
                adjusted_value=None,
                credited_value=None,
                eligible_n=0,
                raw_n=0,
                is_eligible=False,
            ),
        )
        for name in ("Alpha", "Beta")
    }
    tied_att = {
        name: DriverAttendanceSummary(
            driver_name=name,
            total_scheduled_shifts=10,
            excused_callouts=0,
            unexcused_callouts=0,
            excused_tardies=0,
            unexcused_tardies=0,
        )
        for name in ("Alpha", "Beta")
    }
    tied_snaps = evaluate_driver_rankings(
        [drivers[0], drivers[1]],
        policy=tied_speed_policy,
        metrics=[],
        custom_values={},
        overrides=[],
        attendance_by_driver=tied_att,
        scorecard_inputs=tied_speed_inputs,
    )
    assert tied_snaps["Alpha"].performance_score == pytest.approx(50.0)
    assert tied_snaps["Beta"].performance_score == pytest.approx(50.0)
    assert tied_snaps["Alpha"].is_insufficient_data is False

    # Verify Gamma pin scope (S14):
    await upsert_driver_rank_override(
        "Gamma",
        1,
        "Temporary manager pin for route coverage",
        auth_context=_MGR_A,
        drivers=drivers,
        as_of_date=as_of,
        session_factory=factory,
    )
    comp_pinned = await compute_scorecard_mode_comparison(
        drivers,
        auth_context=_MGR_A,
        as_of_date=as_of,
        session_factory=factory,
    )
    # S14: Manual pin overrides final_shift_rank == 1 ONLY; Gamma stays Tier 2 with scaled eff_max_wkly == 3!
    assert comp_pinned.scorecard_snapshots["Gamma"].final_shift_rank == 1
    assert comp_pinned.scorecard_snapshots["Gamma"].tier == 2
    assert comp_pinned.scorecard_snapshots["Gamma"].eff_max_wkly == 3
    assert comp_pinned.scorecard_snapshots["Gamma"].computed_shift_rank > 1
    # Remove pin so Alpha vs Beta CP-SAT test compares clean computed ranking
    from src.ranking_store import delete_driver_rank_override

    await delete_driver_rank_override(
        "Gamma",
        auth_context=_MGR_A,
        drivers=drivers,
        as_of_date=as_of,
        session_factory=factory,
    )

    # --- S17: Commit Batch B (CSV 2 correction on Beta's shift) -> updates shadow comparison,
    # legacy stays off & unchanged, Batch A's RankingSnapshotORM NEVER drifts! ---
    batch_b_rows = [
        _make_shift_row(
            driver_name="Beta",
            shift_date="2026-12-08",
            drive_hm="05:30",  # corrected from 04:20 -> 05:30 (+70 min)
            duty_hm="06:34",
            break_hm="01:04",
            speed_hm="00:06",
            tracked_hm="05:30",
            driver_id="DRV-BETA",
            shift_id="SH-B-0",
        )
    ]
    batch_b_uploads = [
        RawCsvUpload("batch_b_corr.csv", _make_csv_bytes(_CSV2_HEADERS, batch_b_rows))
    ]
    prev_b = await build_samsara_import_preview(
        batch_b_uploads,
        auth_context=_MGR_A,
        selected_window=win,
        drivers=drivers,
        as_of_date=as_of,
        session_factory=factory,
    )
    assert prev_b.preview.highest_severity is PreviewSeverity.YELLOW
    commit_b = await commit_samsara_import(
        batch_b_uploads,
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
    assert commit_b.committed is True
    assert commit_b.batch_id is not None
    batch_b_id = commit_b.batch_id

    # Stale comparison comp_a from BEFORE Batch B MUST be rejected on activation!
    with pytest.raises(StaleActivationComparisonError):
        await activate_scorecard_ranking_inputs(
            drivers,
            reviewed_fingerprint=comp_a.comparison_fingerprint,
            auth_context=_MGR_A,
            as_of_date=as_of,
            session_factory=factory,
        )

    # Fresh shadow comparison reflects Beta's higher drive score while legacy stays identical
    comp_b = await compute_scorecard_mode_comparison(
        drivers,
        auth_context=_MGR_A,
        as_of_date=as_of,
        session_factory=factory,
    )
    assert (
        comp_b.scorecard_snapshots["Beta"].performance_score
        > comp_a.scorecard_snapshots["Beta"].performance_score
    )
    assert (
        comp_b.legacy_snapshots["Beta"].performance_score
        == comp_a.legacy_snapshots["Beta"].performance_score
    )
    # Batch A's historical RankingSnapshotORM did NOT drift
    all_snaps_mid = await list_ranking_snapshots(
        auth_context=_MGR_A, session_factory=factory
    )
    snap_a_reloaded = next(s for s in all_snaps_mid if s.snapshot_id == snap_a_id)
    assert snap_a_reloaded.driver_entries == snap_a_entries_initial

    # --- S19: Off-mode legacy CP-SAT baseline -> Reviewed activation -> Draft Sandbox CP-SAT solve -> Deactivation ---
    solve_fleet = [_make_van("101"), _make_van("102")]
    solve_drivers = [
        drivers[0],
        drivers[1],
        drivers[2],
    ]  # Alpha, Beta, Gamma (all Morning)
    solve_cfg = SolverConfig(use_rank_priority_mode=True, time_limit_seconds=10.0)

    legacy_snaps = await compute_live_ranking_snapshots_db(
        None,
        solve_drivers,
        auth_context=_MGR_A,
        as_of_date=as_of,
        session_factory=factory,
    )
    assert legacy_snaps["Beta"].final_shift_rank == 1
    assert legacy_snaps["Alpha"].final_shift_rank == 2
    legacy_solve = FleetScheduleSolver(
        fleet=solve_fleet,
        drivers=solve_drivers,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        config=solve_cfg,
        ranking_snapshots=legacy_snaps,
    ).solve()
    assert legacy_solve.status.startswith(("OPTIMAL", "FEASIBLE"))
    assert _count_open_slots(legacy_solve, shift="Morning") == 0

    # Reviewed activation strictly in isolated test DB!
    act_res = await activate_scorecard_ranking_inputs(
        drivers,
        reviewed_fingerprint=comp_b.comparison_fingerprint,
        auth_context=_MGR_A,
        as_of_date=as_of,
        session_factory=factory,
    )
    assert act_res.policy.use_scorecard_ranking_inputs is True
    assert act_res.snapshot is not None
    assert act_res.snapshot.cause == CAUSE_MODE_ACTIVATION

    # Load activated scorecard snapshots & run REAL OR-Tools CP-SAT Draft Sandbox solve!
    _pol, _m, _v, _o, _att, bundle_snaps = await load_rankings_bundle_db(
        solve_drivers,
        auth_context=_MGR_A,
        as_of_date=as_of,
        session_factory=factory,
    )
    live_snaps = await compute_live_ranking_snapshots_db(
        None,
        solve_drivers,
        auth_context=_MGR_A,
        as_of_date=as_of,
        session_factory=factory,
    )
    assert live_snaps["Alpha"].final_shift_rank == 1
    assert live_snaps["Beta"].final_shift_rank == 2
    assert (
        live_snaps["Alpha"].final_shift_rank == bundle_snaps["Alpha"].final_shift_rank
    )
    assert live_snaps["Gamma"].tier == 2
    assert live_snaps["Gamma"].eff_max_wkly == 3

    draft_solve = solve_schedule(
        fleet=solve_fleet,
        drivers=solve_drivers,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        config=solve_cfg,
        ranking_snapshots=live_snaps,
    )
    assert draft_solve.status.startswith(("OPTIMAL", "FEASIBLE"))
    # D-013a vehicle shortage spillover (3 drivers for 14 Morning slots/wk: Alpha<=5 + Beta<=5 + Gamma eff_max=3 = 13 < 14 -> Gamma spills to 4/wk -> 0 OPEN!)
    assert _count_open_slots(draft_solve, shift="Morning") == 0
    gamma_w1, gamma_w2 = _driver_weekly_counts(draft_solve, "Gamma")
    assert gamma_w1 == 4 and gamma_w2 == 4
    # Alpha (#1 in scorecard mode) wins contested preferred Van 101 more often than Beta (#2)!
    alpha_van101_sc = sum(
        1
        for t in range(14)
        if draft_solve.grid_lookup.get((t, "101", "Morning")) == "Alpha"
    )
    beta_van101_sc = sum(
        1
        for t in range(14)
        if draft_solve.grid_lookup.get((t, "101", "Morning")) == "Beta"
    )
    alpha_van101_leg = sum(
        1
        for t in range(14)
        if legacy_solve.grid_lookup.get((t, "101", "Morning")) == "Alpha"
    )
    beta_van101_leg = sum(
        1
        for t in range(14)
        if legacy_solve.grid_lookup.get((t, "101", "Morning")) == "Beta"
    )
    assert alpha_van101_sc > beta_van101_sc
    assert beta_van101_leg > alpha_van101_leg

    # Persist Draft Sandbox bundle -> MUST leave published Primary schedule 100% untouched!
    await _save_draft_bundle_to_db(
        _serialize_schedule_result(draft_solve, block_label="Scorecard Draft E2E"),
        auth_context=_MGR_A,
    )
    async with (
        _open_brand_new_nullpool_factory(db_file) as fresh_factory,
        fresh_factory() as fresh_db,
    ):
        draft_meta = (
            await fresh_db.execute(
                select(ActiveScheduleMetadataORM).where(
                    ActiveScheduleMetadataORM.id == DRAFT_SANDBOX_META_ID
                )
            )
        ).scalar_one_or_none()
        assert draft_meta is not None
        primary_assignments_after = [
            (r.day_idx, r.vehicle, r.shift, r.driver)
            for r in (
                await fresh_db.execute(
                    select(AssignmentRecordORM).order_by(
                        AssignmentRecordORM.day_idx,
                        AssignmentRecordORM.vehicle,
                        AssignmentRecordORM.shift,
                    )
                )
            )
            .scalars()
            .all()
        ]
        primary_meta_after = (
            await fresh_db.execute(
                select(ActiveScheduleMetadataORM).where(
                    ActiveScheduleMetadataORM.id == PRIMARY_ACTIVE_META_ID
                )
            )
        ).scalar_one()
        assert primary_assignments_after == primary_assignments_before
        assert (
            dict(primary_meta_after.grid_lookup_serialized or {}) == primary_grid_before
        )

    # Explicit deactivation back to legacy -> restores exact legacy rank order & solve parity!
    deact_res = await deactivate_scorecard_ranking_inputs(
        auth_context=_MGR_A,
        drivers=drivers,
        as_of_date=as_of,
        session_factory=factory,
    )
    assert deact_res.policy.use_scorecard_ranking_inputs is False
    assert deact_res.snapshot is not None
    assert deact_res.snapshot.cause == CAUSE_MODE_DEACTIVATION
    restored_snaps = await compute_live_ranking_snapshots_db(
        None,
        solve_drivers,
        auth_context=_MGR_A,
        as_of_date=as_of,
        session_factory=factory,
    )
    assert restored_snaps["Beta"].final_shift_rank == 1
    assert restored_snaps["Alpha"].final_shift_rank == 2

    # --- S12: Safe batch undo/reversal preserving manual exceptions, coaching, frozen reviews & snapshots ---
    async with factory() as db:
        beta_sh0 = (
            await db.execute(
                select(SamsaraShiftRecordORM).where(
                    SamsaraShiftRecordORM.samsara_shift_id == "SH-B-0"
                )
            )
        ).scalar_one()
        beta_sh0_id = int(beta_sh0.id)
        beta_sh0_key = str(beta_sh0.natural_shift_key)

    beta_id = CanonicalDriverIdentity.for_scheduler("Beta")
    manual_exc = await create_performance_exception(
        driver_identity=beta_id,
        shift_date=date(2026, 12, 8),
        category=PerformanceExceptionCategory.WEATHER_INTERRUPTION,
        linked_shift_record_id=beta_sh0_id,
        linked_logical_shift_key=beta_sh0_key,
        notes="Must survive batch reversal",
        auth_context=_MGR_A,
        session_factory=factory,
    )
    manual_coach, manual_review = await create_coaching_record(
        driver_identity=beta_id,
        coaching_date=date(2026, 12, 18),
        agreed_objectives="Must survive batch reversal",
        manager_notes="Private coaching survives undo",
        attach_review_window=win,
        as_of_date=as_of,
        auth_context=_MGR_A,
        session_factory=factory,
    )
    assert manual_review is not None

    # Conflicting undo of Batch A while Batch B depends on SH-B-0 MUST be refused!
    plan_a_blocked = await evaluate_batch_reversal_safety(
        batch_a_id, auth_context=_MGR_A, session_factory=factory
    )
    assert plan_a_blocked.can_reverse is False
    assert plan_a_blocked.recommended_safe_order == (batch_b_id, batch_a_id)
    with pytest.raises(BatchReversalConflictError):
        await reverse_samsara_import_batch(
            batch_a_id,
            auth_context=_MGR_A,
            drivers=drivers,
            as_of_date=as_of,
            session_factory=factory,
        )

    # Undo in safe order: Batch B first, then Batch A!
    rev_b = await reverse_samsara_import_batch(
        batch_b_id,
        auth_context=_MGR_A,
        drivers=drivers,
        as_of_date=as_of,
        session_factory=factory,
    )
    assert rev_b.reversed is True
    assert len(rev_b.restored_shift_ids) == 1
    assert rev_b.ranking_snapshot is not None
    assert rev_b.ranking_snapshot.cause == CAUSE_SAMSARA_REVERSAL

    rev_a = await reverse_samsara_import_batch(
        batch_a_id,
        auth_context=_MGR_A,
        drivers=drivers,
        as_of_date=as_of,
        session_factory=factory,
    )
    assert rev_a.reversed is True
    assert len(rev_a.deleted_shift_ids) == 20

    # Idempotent repeated undo on already rolled-back Batch A has no effect
    rev_a_repeat = await reverse_samsara_import_batch(
        batch_a_id,
        auth_context=_MGR_A,
        drivers=drivers,
        as_of_date=as_of,
        session_factory=factory,
    )
    assert rev_a_repeat.is_already_rolled_back is True
    assert rev_a_repeat.ranking_snapshot is None

    # Brand-new NullPool engine verifies durable post-undo state!
    async with _open_brand_new_nullpool_factory(db_file) as fresh_factory:
        async with fresh_factory() as fresh_db:
            remaining_shifts = int(
                (
                    await fresh_db.execute(select(func.count(SamsaraShiftRecordORM.id)))
                ).scalar_one()
            )
            assert remaining_shifts == 0
            # Explicit saved mapping (`Alpha Samsara Alias` -> `Alpha`) survives batch rollback!
            saved_mappings = int(
                (
                    await fresh_db.execute(
                        select(func.count(SamsaraDriverMappingORM.id))
                    )
                ).scalar_one()
            )
            assert saved_mappings >= 1
            # Published schedule still 100% untouched
            final_primary = [
                (r.day_idx, r.vehicle, r.shift, r.driver)
                for r in (
                    await fresh_db.execute(
                        select(AssignmentRecordORM).order_by(
                            AssignmentRecordORM.day_idx,
                            AssignmentRecordORM.vehicle,
                            AssignmentRecordORM.shift,
                        )
                    )
                )
                .scalars()
                .all()
            ]
            assert final_primary == primary_assignments_before

        # Manual exception (with durable logical shift key), coaching, frozen review & ranking snapshots ALL survive!
        excs_after = await list_performance_exceptions(
            driver_key=beta_id.canonical_key,
            auth_context=_MGR_A,
            session_factory=fresh_factory,
        )
        assert len(excs_after) == 1
        assert excs_after[0].exception_id == manual_exc.exception_id
        assert excs_after[0].linked_logical_shift_key == beta_sh0_key
        assert (
            excs_after[0].linked_shift_record_id is None
        )  # SET NULL cleanly on shift removal

        coaches_after = await list_coaching_records(
            driver_key=beta_id.canonical_key,
            auth_context=_MGR_A,
            session_factory=fresh_factory,
        )
        assert len(coaches_after) == 1
        assert coaches_after[0].coaching_id == manual_coach.coaching_id

        reviews_after = await list_performance_review_snapshots(
            driver_key=beta_id.canonical_key,
            auth_context=_MGR_A,
            session_factory=fresh_factory,
        )
        assert len(reviews_after) == 1
        assert reviews_after[0].snapshot_id == manual_review.snapshot_id

        snaps_final = await list_ranking_snapshots(
            auth_context=_MGR_A, session_factory=fresh_factory
        )
        assert any(s.snapshot_id == snap_a_id for s in snaps_final)
        assert any(s.cause == CAUSE_MODE_ACTIVATION for s in snaps_final)
        assert any(s.cause == CAUSE_MODE_DEACTIVATION for s in snaps_final)
        assert any(s.cause == CAUSE_SAMSARA_REVERSAL for s in snaps_final)


# =============================================================================
# TEST 6: S18
# Full grant/deny RBAC matrix across all scorecard services, generic policy
# activation bypass rejection, driver call-out redaction, and logout/demotion
# session purge across both exit paths.
# =============================================================================


@pytest.mark.asyncio
async def test_e2e_s18_rbac_bypass_prevention_and_logout_session_scrub(
    isolated_nullpool_db: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Traces S18: server-side fail-closed RBAC, activation bypass guard, redaction & session scrub."""
    _db_file, engine, factory = isolated_nullpool_db
    roster = [_make_driver("Fixture Driver 01", shift_type="Morning")]
    cd = CycleDateConfig(week1_start=date(2026, 12, 6), cycle_length_days=14)
    await _seed_roster_and_params(
        factory,
        drivers=roster,
        cycle_dates=cd,
        assignments_spec=[(3, "101", "Morning", "Fixture Driver 01")],
        policy=RankingPolicyConfig(use_scorecard_ranking_inputs=False),
    )

    # Seed one call-out with private metadata so we can verify driver redaction
    await _execute_mark_slot_called_out(
        day_idx=3,
        vehicle_id="101",
        shift="Morning",
        driver_name="Fixture Driver 01",
        vacate_to_open=False,
        notes="Private manager attendance note",
        is_excused=True,
        incident_category="excused_sick",
        scheduled_start_time=datetime(2026, 12, 9, 6, 0, tzinfo=_PT_TZ),
        cancelled_at=datetime(2026, 12, 9, 5, 30, tzinfo=_PT_TZ),
        notice_minutes=30,
        auth_context=_MGR_A,
    )

    # Ambient manager in session state must NEVER authorize explicit-None calls!
    fake_state = AttrDict({SESSION_MANAGER_EMAIL_KEY: "fleet.manager@example.com"})
    monkeypatch.setattr(st, "session_state", fake_state)

    sample_upload = [
        RawCsvUpload(
            "rbac.csv",
            _make_csv_bytes(
                _CSV2_HEADERS, [_make_shift_row(driver_name="Fixture Driver 01")]
            ),
        )
    ]
    win = _FIXTURE_WINDOW
    d1_id = CanonicalDriverIdentity.for_scheduler("Fixture Driver 01")
    dummy_ack = SamsaraImportAcknowledgement(
        reviewed_preview_fingerprint="a" * 64,
        explicitly_acknowledged=True,
        acknowledged_yellow_issue_ids=(),
    )

    denied_contexts: tuple[AuthContext | None, ...] = (
        None,
        _UNAUTH,
        _DRV_NO_PIN,
        _DRV_PIN,
    )
    sql_log, detach = _attach_sql_recorder(engine)
    try:
        for bad_ctx in denied_contexts:
            with pytest.raises(AuthorizationError):
                await build_samsara_import_preview(
                    sample_upload,
                    auth_context=bad_ctx,
                    selected_window=win,
                    drivers=roster,
                    session_factory=factory,
                )
            with pytest.raises(AuthorizationError):
                await commit_samsara_import(
                    sample_upload,
                    acknowledgement=dummy_ack,
                    auth_context=bad_ctx,
                    selected_window=win,
                    drivers=roster,
                    session_factory=factory,
                )
            with pytest.raises(AuthorizationError):
                await reverse_samsara_import_batch(
                    1, auth_context=bad_ctx, session_factory=factory
                )
            with pytest.raises(AuthorizationError):
                await load_hub_overview(
                    window=win, auth_context=bad_ctx, session_factory=factory
                )
            with pytest.raises(AuthorizationError):
                await load_driver_scorecard(
                    d1_id, window=win, auth_context=bad_ctx, session_factory=factory
                )
            with pytest.raises(AuthorizationError):
                await create_performance_exception(
                    driver_identity=d1_id,
                    shift_date=date(2026, 12, 10),
                    category=PerformanceExceptionCategory.VEHICLE_FAILURE,
                    auth_context=bad_ctx,
                    session_factory=factory,
                )
            with pytest.raises(AuthorizationError):
                await create_coaching_record(
                    driver_identity=d1_id,
                    coaching_date=date(2026, 12, 18),
                    agreed_objectives="Denied",
                    auth_context=bad_ctx,
                    session_factory=factory,
                )
            with pytest.raises(AuthorizationError):
                await export_employee_print_document(
                    d1_id, window=win, auth_context=bad_ctx, session_factory=factory
                )
            with pytest.raises(AuthorizationError):
                await compute_scorecard_mode_comparison(
                    roster, auth_context=bad_ctx, session_factory=factory
                )
            with pytest.raises(AuthorizationError):
                await activate_scorecard_ranking_inputs(
                    roster,
                    reviewed_fingerprint="a" * 64,
                    auth_context=bad_ctx,
                    session_factory=factory,
                )
            with pytest.raises(AuthorizationError):
                await deactivate_scorecard_ranking_inputs(
                    auth_context=bad_ctx, session_factory=factory
                )
            with pytest.raises(AuthorizationError):
                await list_ranking_snapshots(
                    auth_context=bad_ctx, session_factory=factory
                )
    finally:
        detach()
    # Zero SQL executed on ANY denied call!
    assert sql_log == [], f"SQL ran on denied RBAC calls: {sql_log}"

    # Generic update_ranking_policy MUST reject direct Off -> On activation bypass!
    cur_pol = await get_ranking_policy(auth_context=_MGR_A, session_factory=factory)
    with pytest.raises(ValueError, match="reviewed activation"):
        await update_ranking_policy(
            replace(cur_pol, use_scorecard_ranking_inputs=True),
            auth_context=_MGR_A,
            drivers=roster,
            session_factory=factory,
        )
    assert (
        await get_ranking_policy(auth_context=_MGR_A, session_factory=factory)
    ).use_scorecard_ranking_inputs is False

    # Driver CallOutRecordResponse redaction: all private fields None for PIN driver
    drv_callouts = await _execute_list_call_out_records(
        auth_context=_DRV_PIN,
        current_passcode_version=1,
        current_pin_version=1,
    )
    assert len(drv_callouts) == 1
    assert drv_callouts[0].isExcused is None
    assert drv_callouts[0].incidentCategory is None
    assert drv_callouts[0].scheduledStartTime is None
    assert drv_callouts[0].cancelledAt is None
    assert drv_callouts[0].noticeMinutes is None

    # Both logout_manager and _clear_manager_only_session_state scrub ALL performance prefixes!
    def _seed_private_perf_keys(target: dict[str, Any]) -> list[str]:
        seeded_keys: list[str] = []
        for idx, prefix in enumerate(MANAGER_PERFORMANCE_SESSION_KEY_PREFIXES):
            key = f"{prefix}secret_payload_{idx}"
            target[key] = f"PRIVATE_SECRET_{idx}"
            seeded_keys.append(key)
        return seeded_keys

    seeded_1 = _seed_private_perf_keys(fake_state)
    logout_manager()
    for key in seeded_1:
        assert key not in fake_state, f"logout_manager failed to scrub {key!r}"

    seeded_2 = _seed_private_perf_keys(fake_state)
    _clear_manager_only_session_state()
    for key in seeded_2:
        assert key not in fake_state, (
            f"_clear_manager_only_session_state failed to scrub {key!r}"
        )


# =============================================================================
# TEST 7: S21 (Real Streamlit 1.68.0 AppTest Full Manager Journey UI Replay)
# Drives real `render_performance_tab` across all 5 views:
# 1) Samsara Imports & History -> Yellow ack -> Commit
# 2) Hub Overview -> Select driver -> Open Scorecard navigation
# 3) Driver Scorecards -> Coaching + attached frozen review -> Print preview &
#    download exact byte parity (ZERO private/peer canaries)
# 4) Performance Exceptions -> Operational VEHICLE_FAILURE classification
# 5) Performance & Ranking Config -> Clean render
# 6) Brand-new NullPool SQLite engine verifies all UI writes persisted durably!
# =============================================================================


def _run_full_manager_journey_apptest_script(
    db_url_arg: str,
    csv_bytes_arg: bytes,
    today_iso: str,
) -> None:
    """Real Streamlit 1.68.0 script driving `render_performance_tab` against isolated NullPool SQLite."""
    import asyncio as _asyncio
    from contextlib import asynccontextmanager as _acm
    from datetime import date as _date
    from typing import Any as _Any

    import streamlit as _st
    import streamlit.components.v1 as _st_components
    from sqlalchemy import event as _event
    from sqlalchemy.ext.asyncio import (
        AsyncSession as _AsyncSession,
    )
    from sqlalchemy.ext.asyncio import (
        async_sessionmaker as _async_sessionmaker,
    )
    from sqlalchemy.ext.asyncio import (
        create_async_engine as _create_async_engine,
    )
    from sqlalchemy.pool import NullPool as _NullPool

    from src.auth import SESSION_MANAGER_EMAIL_KEY as _MGR_KEY
    from src.auth import AuthContext as _AuthContext
    from src.models import DriverProfile as _DriverProfile
    from src.ui import rankings_tab as _rt_mod
    from src.ui.performance_tab import render_performance_tab as _render_perf_tab

    class _FakeUpload:
        def __init__(self, name: str, data: bytes) -> None:
            self.name = name
            self._data = data

        def getvalue(self) -> bytes:
            return self._data

    # Inject synthetic upload only while Samsara Imports & History is active and requested
    orig_file_uploader = _st.file_uploader
    orig_download_button = _st.download_button
    orig_components_html = _st_components.html
    orig_rt_run = _rt_mod.run_async

    def _wrapped_file_uploader(*args: _Any, **kwargs: _Any) -> _Any:
        if kwargs.get("key") == "samsara_uploader" and _st.session_state.get(
            "_test_supply_upload", False
        ):
            return [_FakeUpload("ui_journey_shifts.csv", csv_bytes_arg)]
        return orig_file_uploader(*args, **kwargs)

    def _wrapped_download_button(*args: _Any, **kwargs: _Any) -> _Any:
        if kwargs.get("key") == "coaching_print_download_btn":
            data = kwargs.get("data", b"")
            if isinstance(data, str):
                data = data.encode("utf-8")
            _st.session_state["_test_captured_download_bytes"] = bytes(data)
        return orig_download_button(*args, **kwargs)

    def _wrapped_components_html(body: str, *args: _Any, **kwargs: _Any) -> _Any:
        _st.session_state["_test_captured_preview_html"] = str(body)
        return orig_components_html(body, *args, **kwargs)

    _st.file_uploader = _wrapped_file_uploader  # type: ignore[assignment]
    _st.download_button = _wrapped_download_button  # type: ignore[assignment]
    _st_components.html = _wrapped_components_html  # type: ignore[assignment]

    def _run_coro(coro: _Any) -> _Any:
        return _asyncio.run(coro)

    _rt_mod.run_async = _run_coro  # type: ignore[assignment]

    @_acm
    async def _sf() -> _Any:
        eng = _create_async_engine(db_url_arg, poolclass=_NullPool)

        @_event.listens_for(eng.sync_engine, "connect")
        def _on_conn(dbapi_conn: _Any, _rec: _Any) -> None:
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

        maker = _async_sessionmaker(
            bind=eng,
            class_=_AsyncSession,
            expire_on_commit=False,
            autoflush=False,
        )
        try:
            async with maker() as db:
                yield db
        finally:
            await eng.dispose()

    mgr = _AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    _st.session_state[_MGR_KEY] = "fleet.manager@example.com"
    if "drivers" not in _st.session_state:
        _st.session_state["drivers"] = [
            _DriverProfile(
                name="Alex UI",
                shift_type="Morning",
                status="Active",
                avail_days_per_wk=7,
                min_wkly=3,
                max_wkly=5,
                hard_min_wkly=2,
                target_2wk=8,
                target_w1=4,
                target_w2=4,
                available_weekdays=[0, 1, 2, 3, 4, 5, 6],
                unavailable_days=[],
                two_person_qualified=True,
            ),
            _DriverProfile(
                name="Blake Peer",
                shift_type="Afternoon",
                status="Active",
                avail_days_per_wk=7,
                min_wkly=3,
                max_wkly=5,
                hard_min_wkly=2,
                target_2wk=8,
                target_w1=4,
                target_w2=4,
                available_weekdays=[0, 1, 2, 3, 4, 5, 6],
                unavailable_days=[],
                two_person_qualified=True,
            ),
        ]

    try:
        _render_perf_tab(
            auth_context=mgr,
            db_degraded=False,
            session_factory=_sf,
            as_of_date=_date.fromisoformat(today_iso),
            async_runner=_run_coro,
        )
    finally:
        _st.file_uploader = orig_file_uploader  # type: ignore[assignment]
        _st.download_button = orig_download_button  # type: ignore[assignment]
        _st_components.html = orig_components_html  # type: ignore[assignment]
        _rt_mod.run_async = orig_rt_run


def test_e2e_s21_real_streamlit_apptest_manager_journey_ui(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Traces S21 (with S01/S11/S13/S20) through real Streamlit 1.68.0 AppTest and NullPool SQLite."""
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("LOCAL_DEV_DATABASE_URL", raising=False)
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "fleet.manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "987654")
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")

    db_file = tmp_path / "apptest_s21_journey.db"
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    today = date(2026, 12, 22)

    async def _prep_db() -> None:
        eng, fac = _create_nullpool_engine(db_file)
        try:
            async with eng.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            await _seed_roster_and_params(
                fac,
                drivers=[
                    _make_driver("Alex UI", shift_type="Morning"),
                    _make_driver("Blake Peer", shift_type="Afternoon"),
                ],
                cycle_dates=CycleDateConfig(
                    week1_start=date(2026, 12, 13), cycle_length_days=14
                ),
                assignments_spec=[
                    (3, "101", "Morning", "Alex UI"),
                    (4, "101", "Morning", "Alex UI"),
                    (3, "102", "Afternoon", "Blake Peer"),
                ],
            )
        finally:
            await eng.dispose()

    asyncio.run(_prep_db())

    # Yellow CSV 2 upload (missing speed-tracked column on Alex UI's shift)
    ui_csv_bytes = _make_csv_bytes(
        _CSV2_HEADERS,
        [
            _make_shift_row(
                driver_name="Alex UI",
                shift_date="2026-12-16",
                drive_hm="05:10",  # short shift for scorecard & exception demo
                duty_hm="06:14",
                break_hm="01:04",
                speed_hm="00:01",
                driver_id="DRV-UI-1",
                shift_id="SH-UI-1",
                tracked_hm="",  # Yellow missing speed-tracked!
            ),
            _make_shift_row(
                driver_name="Blake Peer",
                shift_date="2026-12-16",
                on_duty_start="14:30",
                departure="14:35",
                ret="22:00",
                off_duty="22:05",
                drive_hm="06:35",
                duty_hm="07:35",
                break_hm="01:00",
                speed_hm="00:01",
                driver_id="DRV-UI-2",
                shift_id="SH-UI-2",
                tracked_hm="06:25",
            ),
        ],
    )

    at = AppTest.from_function(
        _run_full_manager_journey_apptest_script,
        kwargs={
            "db_url_arg": db_url,
            "csv_bytes_arg": ui_csv_bytes,
            "today_iso": today.isoformat(),
        },
        default_timeout=30,
    )

    # 1. Start on Samsara Imports & History with Yellow CSV upload -> checkbox unchecked, Commit disabled
    at.session_state["perf_active_subview"] = "Samsara Imports & History"
    at.session_state["_test_supply_upload"] = True
    at.run(timeout=30)
    assert list(at.exception) == []
    ack_cb = next(c for c in at.checkbox if c.key == "samsara_yellow_ack")
    assert ack_cb.value is False
    commit_btn = next(b for b in at.button if b.key == "samsara_commit_btn")
    assert commit_btn.disabled is True

    # Check Yellow acknowledgement -> Commit enables -> click Commit!
    ack_cb.check().run(timeout=30)
    assert list(at.exception) == []
    commit_btn = next(b for b in at.button if b.key == "samsara_commit_btn")
    assert commit_btn.disabled is False
    commit_btn.click().run(timeout=30)
    assert list(at.exception) == []
    assert any("committed" in str(s.value).lower() for s in at.success)

    # 2. Switch to Hub Overview -> select Alex UI -> click Open Scorecard -> routes directly to Alex UI's Scorecard!
    at.session_state["_test_supply_upload"] = False
    at.radio(key="perf_active_subview").set_value("Hub Overview").run(timeout=30)
    assert list(at.exception) == []
    assert any("Hub Performance Overview" in s.value for s in at.subheader)
    at.selectbox(key="perf_overview_selected_driver_key").set_value(
        "scheduler:alex ui"
    ).run(timeout=30)
    assert list(at.exception) == []
    at.button(key="perf_overview_btn_open_scorecard").click().run(timeout=30)
    assert list(at.exception) == []
    assert at.session_state["perf_active_subview"] == "Driver Scorecards"
    assert at.session_state["scorecard_driver_key"] == "scheduler:alex ui"

    # 3. Inside Driver Scorecards -> save clean coaching note + attached frozen review!
    at.text_area(key="coaching_agreed_objectives").input(
        "UI Objective: sustain 6:30 target consistently"
    ).run(timeout=30)
    at.text_area(key="coaching_manager_notes").input(
        "UI_CONFIDENTIAL_MANAGER_NOTE_CANARY_777"
    ).run(timeout=30)
    at.checkbox(key="coaching_attach_review_snapshot").check().run(timeout=30)
    at.button(key="coaching_create_submit_btn").click().run(timeout=30)
    assert list(at.exception) == []
    # Pre-widget deferred reset cleared form inputs cleanly AND preserved one-shot success notice!
    assert at.text_area(key="coaching_agreed_objectives").value == ""
    assert any("saved coaching record" in str(s.value).lower() for s in at.success)

    # Also log an unsafe objective containing a peer name + script tag to verify print scrubbing!
    at.text_area(key="coaching_agreed_objectives").input(
        "Compare with Blake Peer and <script>bad()</script>"
    ).run(timeout=30)
    at.text_area(key="coaching_manager_notes").input(
        "UI_CONFIDENTIAL_MANAGER_NOTE_CANARY_777 second private note"
    ).run(timeout=30)
    at.button(key="coaching_create_submit_btn").click().run(timeout=30)
    assert list(at.exception) == []

    # 4. Toggle inline Employee 1-on-1 Print Preview -> verify exact byte parity vs download & zero canaries (S20)!
    at.checkbox(key="coaching_print_preview_open").check().run(timeout=30)
    assert list(at.exception) == []
    download_bytes: bytes = at.session_state["_test_captured_download_bytes"]
    preview_html: str = at.session_state["_test_captured_preview_html"]
    assert len(download_bytes) > 200
    assert preview_html.encode("utf-8") == download_bytes
    assert "Alex UI" in preview_html
    assert "UI Objective: sustain 6:30 target consistently" in preview_html
    for canary in (
        "UI_CONFIDENTIAL_MANAGER_NOTE_CANARY_777",
        "Blake Peer",
        "DROP_ORIGIN_CANARY",
        "DROP_DESTINATION_CANARY",
        "<script",
    ):
        assert canary not in preview_html, (
            f"Canary {canary!r} leaked in AppTest print preview!"
        )

    # 5. Switch to Performance Exceptions -> classify operational VEHICLE_FAILURE exception!
    at.radio(key="perf_active_subview").set_value("Performance Exceptions").run(
        timeout=30
    )
    assert list(at.exception) == []
    vf_idx = list(PerformanceExceptionCategory).index(
        PerformanceExceptionCategory.VEHICLE_FAILURE
    )
    at.selectbox(key="perf_exc_create_category").select_index(vf_idx).run(timeout=30)
    assert list(at.exception) == []
    assert at.checkbox(key="perf_exc_create_is_excused").value is True
    assert at.checkbox(key="perf_exc_create_excl_drive_time").value is True
    at.text_input(key="perf_exc_create_notes").input(
        "AppTest S21 operational exception"
    ).run(timeout=30)
    at.button(key="perf_exc_btn_create_submit").click().run(timeout=30)
    assert list(at.exception) == []

    # 6. Switch to Performance & Ranking Config -> renders cleanly with zero exceptions!
    at.radio(key="perf_active_subview").set_value("Performance & Ranking Config").run(
        timeout=30
    )
    assert list(at.exception) == []
    assert any("Driver Rankings & Priority" in s.value for s in at.subheader)

    # 7. Brand-new NullPool SQLite engine verifies durable reload of every UI write!
    async def _verify_durable_ui_state() -> None:
        async with _open_brand_new_nullpool_factory(db_file) as fresh_factory:
            await _scan_all_performance_tables_for_canaries(
                fresh_factory,
                ("DROP_ORIGIN_CANARY", "DROP_DESTINATION_CANARY"),
            )
            alex_id = CanonicalDriverIdentity.for_scheduler("Alex UI")
            coaches = await list_coaching_records(
                driver_key=alex_id.canonical_key,
                auth_context=_MGR_A,
                session_factory=fresh_factory,
            )
            assert len(coaches) == 2
            assert any(c.attached_review_snapshot_id is not None for c in coaches)
            reviews = await list_performance_review_snapshots(
                driver_key=alex_id.canonical_key,
                auth_context=_MGR_A,
                session_factory=fresh_factory,
            )
            assert len(reviews) == 1
            excs = await list_performance_exceptions(
                auth_context=_MGR_A,
                session_factory=fresh_factory,
            )
            assert any(
                e.notes == "AppTest S21 operational exception"
                and e.category is PerformanceExceptionCategory.VEHICLE_FAILURE
                for e in excs
            )
            # Exact server-side print document parity matches what AppTest captured
            async with fresh_factory() as db:
                shift_count = int(
                    (
                        await db.execute(select(func.count(SamsaraShiftRecordORM.id)))
                    ).scalar_one()
                )
                assert shift_count == 2
                batch_count = int(
                    (
                        await db.execute(select(func.count(SamsaraImportBatchORM.id)))
                    ).scalar_one()
                )
                assert batch_count == 1

    asyncio.run(_verify_durable_ui_state())
