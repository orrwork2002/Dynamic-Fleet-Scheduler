"""Tests for Row 19a — Guarded Employee 1-on-1 Scorecard Allowlist Projection (`D-014i`).

Uses real SQLite + real `src/performance_service.py` and pure `src/scorecard_export.py`
with zero mocked local `src/` collaborators.
"""

from __future__ import annotations

import ast
import dataclasses
import re
from collections.abc import AsyncGenerator
from datetime import UTC, date, datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
import streamlit as st
from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from src.auth import SESSION_MANAGER_EMAIL_KEY, AuthContext, AuthorizationError
from src.database import (
    PRIMARY_ACTIVE_META_ID,
    ActiveScheduleMetadataORM,
    AssignmentRecordORM,
    Base,
    CallOutRecordORM,
    CycleDateConfigORM,
    DriverProfileORM,
    DriverRankingValueORM,
    DriverRankOverrideORM,
    PerformanceArchivedDriverORM,
    RankingMetricDefinitionORM,
    RankingPolicyConfigORM,
    SamsaraDriverMappingORM,
    SamsaraImportBatchORM,
    SamsaraShiftRecordORM,
    SystemConstraintParamsORM,
    TardinessRecordORM,
    VehicleSpecORM,
)
from src.performance_models import (
    CanonicalDriverIdentity,
    CoachingStatus,
    DataCoverageDTO,
    DateWindow,
    DriverAttendanceSummaryDTO,
    DriverProductivitySummaryDTO,
    DriverSafetySummaryDTO,
    DriverScorecardProjection,
    EmployeePrintAttendanceDTO,
    EmployeePrintHubAveragesDTO,
    EmployeePrintObjectiveDTO,
    EmployeePrintProductivityDTO,
    EmployeePrintSafetyDTO,
    EmployeePrintScorecardDTO,
    EmployeePrintShiftFactDTO,
    EmployeePrintSignOffDTO,
    ExceptionExclusionFlags,
    PerformanceExceptionCategory,
    SpeedingProvenance,
)
from src.performance_service import (
    build_employee_print_projection,
    create_coaching_record,
    create_performance_exception,
    export_employee_print_document,
)
from src.scorecard_export import (
    DEFAULT_REVIEWER_LABEL,
    REDACTED_OTHER_EMPLOYEE_TEXT,
    REDACTED_UNSAFE_CONTENT_TEXT,
    EmployeePrintDocument,
    build_employee_print_dto,
    build_employee_print_filename,
    format_employee_speeding_provenance,
    render_employee_print_html,
    render_employee_print_html_bytes,
    scrub_employee_free_text,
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
_ALEX = CanonicalDriverIdentity.for_scheduler("Alex")
_JORDAN = CanonicalDriverIdentity.for_scheduler("Jordan")
_WINDOW = DateWindow(date(2026, 12, 9), date(2026, 12, 22))
_AS_OF = date(2026, 12, 23)


def _enable_sqlite_fks(engine: AsyncEngine) -> None:
    @event.listens_for(engine.sync_engine, "connect")
    def _on_connect(dbapi_connection: Any, _conn_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


def _flatten_dto_values(obj: Any) -> list[str]:
    """Recursively extracts every field name and scalar string representation from a DTO."""
    tokens: list[str] = []
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        for f in dataclasses.fields(obj):
            tokens.append(f.name)
            tokens.extend(_flatten_dto_values(getattr(obj, f.name)))
    elif isinstance(obj, dict):
        for k, v in obj.items():
            tokens.extend(_flatten_dto_values(k))
            tokens.extend(_flatten_dto_values(v))
    elif isinstance(obj, (list, tuple, set, frozenset)):
        for item in obj:
            tokens.extend(_flatten_dto_values(item))
    elif obj is not None:
        tokens.append(str(obj))
    return tokens


@pytest_asyncio.fixture
async def seeded_print_db(
    tmp_path: Path,
) -> AsyncGenerator[tuple[AsyncEngine, async_sessionmaker[AsyncSession]], None]:
    """Real SQLite DB seeded with Alex, Jordan, an archived driver, and private canaries."""
    db_file = tmp_path / "scorecard_export_test.db"
    url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    engine = create_async_engine(url)
    _enable_sqlite_fks(engine)

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    factory = async_sessionmaker(
        bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )

    async with factory() as db:
        db.add(SystemConstraintParamsORM(id=1))
        db.add_all(
            [
                VehicleSpecORM(vehicle_id="101", status="Active", shifts_per_day=2),
                VehicleSpecORM(vehicle_id="102", status="Active", shifts_per_day=2),
            ]
        )
        db.add(
            RankingPolicyConfigORM(
                id=1,
                driving_target_minutes=390,
                min_performance_shifts=5,
                short_shift_display_minutes=360,
            )
        )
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
                    name="Jordan",
                    shift_type="Afternoon",
                    min_wkly=3,
                    max_wkly=5,
                    hard_min_wkly=2,
                ),
            ]
        )

        # Manager-only ranking overrides & values with private canaries.
        db.add(
            RankingMetricDefinitionORM(
                metric_key="CANARY_HARD_FLOOR_METRIC",
                display_name="CANARY_HARD_FLOOR",
                is_builtin=False,
                is_active=True,
                weight=10.0,
                direction="higher_is_better",
                normalization_mode="fleet_minmax",
                display_order=10,
            )
        )
        await db.flush()
        db.add(
            DriverRankingValueORM(
                driver_name="Alex",
                metric_key="CANARY_HARD_FLOOR_METRIC",
                numeric_value=99.5,
                updated_by="fleet.manager@example.com",
                updated_at=datetime(2026, 12, 20, 12, 0, tzinfo=UTC),
            )
        )
        db.add(
            DriverRankOverrideORM(
                driver_name="Alex",
                manual_rank=1,
                override_reason="CANARY_RANK_TIER_OVERRIDE",
                updated_by="fleet.manager@example.com",
                updated_at=datetime(2026, 12, 20, 12, 0, tzinfo=UTC),
            )
        )

        # Archived driver & mapping alias canaries (other employees).
        archived = PerformanceArchivedDriverORM(
            display_label="CANARY_OTHER_DRIVER_NAME",
            normalized_label="canary_other_driver_name",
            samsara_driver_id="CANARY_OTHER_EXT_ID",
            created_by="fleet.manager@example.com",
            created_at=datetime(2026, 12, 10, 12, 0, tzinfo=UTC),
            updated_at=datetime(2026, 12, 10, 12, 0, tzinfo=UTC),
        )
        db.add(archived)
        await db.flush()

        db.add(
            SamsaraDriverMappingORM(
                source_key="name:canary_other_alias",
                source_label="CANARY_OTHER_ALIAS",
                samsara_driver_id="CANARY_JORDAN_EXT_ID",
                scheduler_driver_name="Jordan",
                archived_driver_id=None,
                actor="fleet.manager@example.com",
                created_at=datetime(2026, 12, 10, 12, 0, tzinfo=UTC),
                updated_at=datetime(2026, 12, 10, 12, 0, tzinfo=UTC),
            )
        )

        # Active schedule metadata + 4 scheduled shifts for Alex in [2026-12-09, 2026-12-22].
        db.add(
            CycleDateConfigORM(
                id=1, week1_start=date(2026, 12, 9), cycle_length_days=14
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
        for day_idx, cal_iso, lbl in (
            (0, "2026-12-09", "Wed 12/09"),
            (1, "2026-12-10", "Thu 12/10"),
            (2, "2026-12-11", "Fri 12/11"),
            (3, "2026-12-12", "Sat 12/12"),
            (4, "2026-12-13", "Sun 12/13"),
        ):
            db.add(
                AssignmentRecordORM(
                    day_idx=day_idx,
                    week_num=1,
                    day_label=lbl,
                    calendar_date=cal_iso,
                    vehicle="101",
                    shift="Morning",
                    driver="Alex",
                )
            )
            db.add(
                AssignmentRecordORM(
                    day_idx=day_idx,
                    week_num=1,
                    day_label=lbl,
                    calendar_date=cal_iso,
                    vehicle="102",
                    shift="Afternoon",
                    driver="Jordan",
                )
            )

        # Verified attendance: 1 unexcused call-out, 1 excused call-out, 1 unexcused tardy (12 min).
        db.add_all(
            [
                CallOutRecordORM(
                    driver="Alex",
                    calendar_date="2026-12-10",
                    day_idx=1,
                    day_label="Thu 12/10",
                    vehicle="101",
                    shift="Morning",
                    week_of="2026-12-09",
                    vacated_to_open=False,
                    is_excused=False,
                    incident_category="unexcused_callout",
                    notes="CANARY_MGR_NOTE_CALLOUT",
                    created_at=datetime(2026, 12, 10, 14, 0, tzinfo=UTC),
                ),
                CallOutRecordORM(
                    driver="Alex",
                    calendar_date="2026-12-11",
                    day_idx=2,
                    day_label="Fri 12/11",
                    vehicle="101",
                    shift="Morning",
                    week_of="2026-12-09",
                    vacated_to_open=False,
                    is_excused=True,
                    incident_category="excused_sick",
                    notes="CANARY_MGR_NOTE_EXCUSED_CO",
                    created_at=datetime(2026, 12, 11, 14, 0, tzinfo=UTC),
                ),
                TardinessRecordORM(
                    week_of="2026-12-09",
                    day_idx=0,
                    day_label="Wed 12/09",
                    driver="Alex",
                    calendar_date="2026-12-09",
                    vehicle="101",
                    shift="Morning",
                    is_excused=False,
                    incident_category="unexcused_tardy",
                    minutes_late=12,
                    notes="CANARY_MGR_NOTE_TARDY",
                    created_at=datetime(2026, 12, 9, 14, 12, tzinfo=UTC),
                ),
            ]
        )

        # Committed Samsara import batch & shifts for Alex and Jordan.
        batch = SamsaraImportBatchORM(
            status="committed",
            window_start_date=_WINDOW.start_date,
            window_end_date=_WINDOW.end_date,
            source_basenames_json=["shifts.csv"],
            file_sha256_hashes_json={"shifts.csv": "sha-print-19a"},
            content_set_digest="digest-print-19a",
            preview_digest="preview-print-19a",
            inserted_shift_count=3,
            actor="fleet.manager@example.com",
            committed_at=datetime(2026, 12, 23, 18, 0, tzinfo=UTC),
        )
        db.add(batch)
        await db.flush()
        batch_id = int(batch.id)

        # Alex shift 1 (Dec 9): 420m drive, complete duty, 60s speeding / 25,000s tracked.
        alex_s1 = SamsaraShiftRecordORM(
            canonical_driver_key=_ALEX.canonical_key,
            shift_date=date(2026, 12, 9),
            driving_seconds=420 * 60,
            break_seconds=3600,
            speeding_seconds=60,
            on_duty_seconds=480 * 60,
            speed_tracked_seconds=25000,
            on_duty_start_at=datetime(2026, 12, 9, 14, 0, tzinfo=UTC),
            first_drive_departure_at=datetime(2026, 12, 9, 14, 10, tzinfo=UTC),
            last_drive_return_at=datetime(2026, 12, 9, 21, 50, tzinfo=UTC),
            off_duty_at=datetime(2026, 12, 9, 22, 0, tzinfo=UTC),
            duty_record_incomplete=False,
            quality_codes_json=[],
            natural_shift_key="alex|2026-12-09|1",
            source_import_batch_id=batch_id,
            last_updated_batch_id=batch_id,
            data_notes_sanitized="CANARY_ADDRESS 742 Evergreen Terrace",
        )
        # Alex shift 2 (Dec 12): 300m drive (<6h), incomplete duty, 40s speeding / 15,000s tracked.
        alex_s2 = SamsaraShiftRecordORM(
            canonical_driver_key=_ALEX.canonical_key,
            shift_date=date(2026, 12, 12),
            driving_seconds=300 * 60,
            break_seconds=1800,
            speeding_seconds=40,
            on_duty_seconds=None,
            speed_tracked_seconds=15000,
            duty_record_incomplete=True,
            quality_codes_json=["duty_log_incomplete"],
            natural_shift_key="alex|2026-12-12|1",
            source_import_batch_id=batch_id,
            last_updated_batch_id=batch_id,
            data_notes_sanitized="CANARY_ADDRESS 999 Private Way",
        )
        # Jordan shift (Dec 9): 360m drive, 420m duty, 100s speeding / 20,000s tracked
        # (ensures anonymized hub averages differ from Alex's individual averages).
        jordan_s1 = SamsaraShiftRecordORM(
            canonical_driver_key=_JORDAN.canonical_key,
            shift_date=date(2026, 12, 9),
            driving_seconds=360 * 60,
            break_seconds=2700,
            speeding_seconds=100,
            on_duty_seconds=420 * 60,
            speed_tracked_seconds=20000,
            duty_record_incomplete=False,
            quality_codes_json=[],
            natural_shift_key="jordan|2026-12-09|1",
            source_import_batch_id=batch_id,
            last_updated_batch_id=batch_id,
        )
        db.add_all([alex_s1, alex_s2, jordan_s1])
        await db.flush()
        alex_s1_id = int(alex_s1.id)
        alex_s2_id = int(alex_s2.id)
        await db.commit()

    # Seed exceptions and coaching records through real performance_service entrypoints.
    await create_performance_exception(
        driver_identity=_ALEX,
        shift_date=date(2026, 12, 12),
        category=PerformanceExceptionCategory.VEHICLE_FAILURE,
        linked_shift_record_id=alex_s2_id,
        linked_logical_shift_key="alex|2026-12-12|1",
        notes="CANARY_MGR_NOTE_VEHICLE_EXC",
        auth_context=_MGR,
        session_factory=factory,
    )
    await create_performance_exception(
        driver_identity=_ALEX,
        shift_date=date(2026, 12, 9),
        category=PerformanceExceptionCategory.OTHER,
        is_excused=False,
        exclusion_flags=ExceptionExclusionFlags(),
        linked_shift_record_id=alex_s1_id,
        linked_logical_shift_key="alex|2026-12-09|1",
        custom_reason="CANARY_RAW_REASON_INTERNAL",
        notes="CANARY_MGR_NOTE_OTHER_EXC",
        auth_context=_MGR,
        session_factory=factory,
    )

    for c_date, objectives, notes, follow_up, status in (
        (
            date(2026, 12, 15),
            "Alex will maintain pre-trip inspection routine and target 6h30m drive time.",
            "CANARY_MGR_NOTE_CONFIDENTIAL_1",
            date(2026, 12, 29),
            CoachingStatus.OPEN,
        ),
        (
            date(2026, 12, 16),
            "Coordinate morning handoff directly with Jordan.",
            "CANARY_MGR_NOTE_CONFIDENTIAL_2",
            date(2026, 12, 30),
            CoachingStatus.IN_PROGRESS,
        ),
        (
            date(2026, 12, 17),
            "Review route notes left by CANARY_OTHER_DRIVER_NAME.",
            "CANARY_MGR_NOTE_CONFIDENTIAL_3",
            None,
            CoachingStatus.OPEN,
        ),
        (
            date(2026, 12, 18),
            "Match break cadence used by CANARY_OTHER_ALIAS.",
            "CANARY_MGR_NOTE_CONFIDENTIAL_4",
            None,
            CoachingStatus.COMPLETED,
        ),
        (
            date(2026, 12, 19),
            "Send update to dispatch@example.com using postgresql://u:p@h/db",
            "CANARY_MGR_NOTE_CONFIDENTIAL_5",
            None,
            CoachingStatus.OPEN,
        ),
    ):
        await create_coaching_record(
            driver_identity=_ALEX,
            coaching_date=c_date,
            agreed_objectives=objectives,
            manager_notes=notes,
            follow_up_date=follow_up,
            status=status,
            auth_context=_MGR,
            session_factory=factory,
        )

    yield engine, factory
    await engine.dispose()


def _collect_imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                modules.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module.split(".")[0])
    return modules


def test_scorecard_export_has_zero_streamlit_or_sqlalchemy_imports() -> None:
    """AST purity check: `src/scorecard_export.py` must import zero streamlit/sqlalchemy."""
    repo_root = Path(__file__).resolve().parent.parent
    export_imports = _collect_imported_modules(
        repo_root / "src" / "scorecard_export.py"
    )
    assert "streamlit" not in export_imports
    assert "sqlalchemy" not in export_imports

    service_imports = _collect_imported_modules(
        repo_root / "src" / "performance_service.py"
    )
    assert "streamlit" not in service_imports


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("auth_ctx", "ambient_manager"),
    [
        (None, True),
        (_UNAUTH, False),
        (_DRV_NO_PIN, False),
        (_DRV_PIN, False),
    ],
)
async def test_build_employee_print_projection_denies_non_managers_before_any_sql(
    seeded_print_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    monkeypatch: pytest.MonkeyPatch,
    auth_ctx: AuthContext | None,
    ambient_manager: bool,
) -> None:
    """Every non-manager role (including None with ambient manager session) fails before SQL."""
    engine, factory = seeded_print_db
    if ambient_manager:
        monkeypatch.setattr(
            st,
            "session_state",
            AttrDict({SESSION_MANAGER_EMAIL_KEY: "fleet.manager@example.com"}),
        )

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

    event.listen(engine.sync_engine, "before_cursor_execute", _track_sql)
    try:
        with pytest.raises(AuthorizationError):
            await build_employee_print_projection(
                "scheduler:alex",
                window=_WINDOW,
                as_of_date=_AS_OF,
                auth_context=auth_ctx,
                session_factory=factory,
            )
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", _track_sql)

    assert executed_sql == []


@pytest.mark.asyncio
async def test_build_employee_print_projection_allowlist_and_zero_canary_leaks(
    seeded_print_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """Valid manager receives ONLY permitted fields with zero private/other-driver canaries."""
    engine, factory = seeded_print_db

    write_sql: list[str] = []

    def _track_writes(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _params: Any,
        _context: Any,
        _executemany: Any,
    ) -> None:
        upper = statement.lstrip().upper()
        if upper.startswith(("INSERT", "UPDATE", "DELETE")):
            write_sql.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", _track_writes)
    try:
        dto = await build_employee_print_projection(
            "scheduler:alex",
            window=_WINDOW,
            as_of_date=_AS_OF,
            auth_context=_MGR,
            session_factory=factory,
        )
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", _track_writes)

    assert isinstance(dto, EmployeePrintScorecardDTO)
    assert write_sql == [], (
        f"Read-only projection must execute zero writes: {write_sql}"
    )

    # 1. Recursive canary scan across the ENTIRE projected DTO.
    serialized_blob = "\n".join(_flatten_dto_values(dto))
    serialized_lower = serialized_blob.lower()
    forbidden_canaries = (
        "canary_mgr_note",
        "canary_other_driver_name",
        "canary_other_ext_id",
        "canary_other_alias",
        "canary_jordan_ext_id",
        "jordan",
        "canary_rank_tier",
        "canary_hard_floor",
        "canary_raw_reason",
        "canary_address",
        "742 evergreen",
        "999 private",
        "dispatch@example.com",
        "fleet.manager@example.com",
        "postgresql://",
    )
    for canary in forbidden_canaries:
        assert canary not in serialized_lower, (
            f"Private/other-employee canary {canary!r} leaked into EmployeePrintScorecardDTO!"
        )

    # 2. Positive verification of all required employee-facing sections.
    assert dto.employee_name == "Alex"
    assert dto.window == _WINDOW

    # Attendance & punctuality (5 scheduled - 1 unexcused abs - 1 excused abs = 3 worked;
    # worked-shift VEHICLE_FAILURE does not shrink verified_worked_opportunities (`REM-06`); 1 tardy -> 66.67%)
    assert dto.attendance.scheduled_shifts == 5
    assert dto.attendance.unexcused_absences == 1
    assert dto.attendance.excused_absences == 1
    assert dto.attendance.unexcused_tardies == 1
    assert dto.attendance.excused_tardies == 0
    assert dto.attendance.total_minutes_late == 12
    assert dto.attendance.avg_minutes_late == pytest.approx(12.0)
    assert dto.attendance.on_time_pct == pytest.approx(100.0 * (2.0 / 3.0))

    # Raw & adjusted productivity (Dec 12 short shift excluded by excused vehicle failure)
    assert dto.productivity.total_shifts == 2
    assert dto.productivity.raw_avg_driving_seconds == pytest.approx(360.0 * 60.0)
    assert dto.productivity.adjusted_avg_driving_seconds == pytest.approx(420.0 * 60.0)
    assert dto.productivity.duty_eligible_n == 1
    assert dto.productivity.avg_on_duty_seconds == pytest.approx(480.0 * 60.0)
    assert dto.productivity.avg_break_seconds == pytest.approx(2700.0)
    assert dto.productivity.shifts_gte_target == 1
    assert dto.productivity.driving_target_minutes == 390
    assert dto.productivity.shifts_lt_6h == 1
    assert dto.productivity.departure_delay_n == 1
    assert dto.productivity.avg_departure_delay_minutes == pytest.approx(10.0)

    # Safety with provenance (no internal batch ID)
    assert dto.safety.total_speeding_seconds == 100
    assert dto.safety.pooled_speeding_pct == pytest.approx(0.25)
    assert dto.safety.provenance_label == "Exact (Shift-Level)"

    # Chronological shift facts (employee-safe labels only)
    assert len(dto.shift_facts) == 2
    assert [s.shift_date for s in dto.shift_facts] == [
        date(2026, 12, 9),
        date(2026, 12, 12),
    ]
    assert dto.shift_facts[0].driving_seconds == 420 * 60
    assert dto.shift_facts[0].on_duty_seconds == 480 * 60
    assert dto.shift_facts[0].duty_record_incomplete is False
    assert "Schedule Adjustment (Unexcused)" in dto.shift_facts[0].status_label

    assert dto.shift_facts[1].driving_seconds == 300 * 60
    assert dto.shift_facts[1].on_duty_seconds is None
    assert dto.shift_facts[1].duty_record_incomplete is True
    assert "Duty log incomplete" in dto.shift_facts[1].status_label
    assert "Vehicle Issue (Excused)" in dto.shift_facts[1].status_label

    # Agreed coaching objectives: safe text preserved, unsafe references redacted
    assert len(dto.agreed_objectives) == 5
    by_date = {obj.coaching_date: obj for obj in dto.agreed_objectives}
    assert (
        by_date[date(2026, 12, 15)].agreed_objectives
        == "Alex will maintain pre-trip inspection routine and target 6h30m drive time."
    )
    assert by_date[date(2026, 12, 15)].follow_up_date == date(2026, 12, 29)
    assert by_date[date(2026, 12, 15)].status is CoachingStatus.OPEN

    assert by_date[date(2026, 12, 16)].agreed_objectives == REDACTED_OTHER_EMPLOYEE_TEXT
    assert by_date[date(2026, 12, 16)].follow_up_date == date(2026, 12, 30)
    assert by_date[date(2026, 12, 16)].status is CoachingStatus.IN_PROGRESS

    assert by_date[date(2026, 12, 17)].agreed_objectives == REDACTED_OTHER_EMPLOYEE_TEXT
    assert by_date[date(2026, 12, 18)].agreed_objectives == REDACTED_OTHER_EMPLOYEE_TEXT
    assert by_date[date(2026, 12, 18)].status is CoachingStatus.COMPLETED
    assert by_date[date(2026, 12, 19)].agreed_objectives == REDACTED_UNSAFE_CONTENT_TEXT

    # Anonymized hub averages (3 fleet shifts: Alex 420m + Alex 300m + Jordan 360m -> 360m avg;
    # duty: Alex 480m + Jordan 420m -> 450m avg; speeding: 200s / 60,000s = 0.3333...%)
    assert dto.hub_averages.hub_avg_driving_seconds == pytest.approx(360.0 * 60.0)
    assert dto.hub_averages.hub_avg_on_duty_seconds == pytest.approx(450.0 * 60.0)
    assert dto.hub_averages.hub_avg_break_seconds == pytest.approx(2700.0)
    assert dto.hub_averages.hub_pooled_speeding_pct == pytest.approx(
        100.0 * 200.0 / 60000.0
    )

    # Sign-off block
    assert dto.sign_off.review_date == _AS_OF
    assert dto.sign_off.reviewer_label == DEFAULT_REVIEWER_LABEL
    assert dto.sign_off.include_employee_signature_line is True
    assert dto.sign_off.include_manager_signature_line is True


def test_scrub_employee_free_text_whole_word_and_self_name_preservation() -> None:
    """Whole-word matching avoids false positives ('Sam' vs 'sample') and keeps self-name."""
    # Does not match substring inside unrelated word.
    assert (
        scrub_employee_free_text(
            "Complete sample pre-trip checklist.",
            other_employee_identifiers=("Sam", "Jordan"),
            selected_employee_identifiers=("Alex",),
        )
        == "Complete sample pre-trip checklist."
    )
    # Preserves selected employee's own name even if passed in other list.
    assert (
        scrub_employee_free_text(
            "Alex completed all morning checks.",
            other_employee_identifiers=("Alex", "Jordan"),
            selected_employee_identifiers=("Alex",),
        )
        == "Alex completed all morning checks."
    )
    # Catches case-insensitive whole-word match with punctuation.
    assert (
        scrub_employee_free_text(
            "Ask sam's relief driver before leaving.",
            other_employee_identifiers=("Sam",),
            selected_employee_identifiers=("Alex",),
        )
        == REDACTED_OTHER_EMPLOYEE_TEXT
    )
    # Multi-word name: first-name reference, double whitespace, and underscore boundaries.
    assert (
        scrub_employee_free_text(
            "Coordinate with Jordan on route handoff.",
            other_employee_identifiers=("Jordan Smith",),
            selected_employee_identifiers=("Alex Rivera",),
        )
        == REDACTED_OTHER_EMPLOYEE_TEXT
    )
    assert (
        scrub_employee_free_text(
            "Compare against Jordan  Smith.",
            other_employee_identifiers=("Jordan Smith",),
            selected_employee_identifiers=("Alex Rivera",),
        )
        == REDACTED_OTHER_EMPLOYEE_TEXT
    )
    assert (
        scrub_employee_free_text(
            "Compare with driver_jordan_smith metrics.",
            other_employee_identifiers=("Jordan Smith",),
            selected_employee_identifiers=("Alex Rivera",),
        )
        == REDACTED_OTHER_EMPLOYEE_TEXT
    )
    # Shared surname with selected employee is preserved while other first name is scrubbed.
    assert (
        scrub_employee_free_text(
            "Alex Rivera met all morning targets.",
            other_employee_identifiers=("Jordan Rivera",),
            selected_employee_identifiers=("Alex Rivera",),
        )
        == "Alex Rivera met all morning targets."
    )
    assert (
        scrub_employee_free_text(
            "Coordinate with Jordan on morning handoff.",
            other_employee_identifiers=("Jordan Rivera",),
            selected_employee_identifiers=("Alex Rivera",),
        )
        == REDACTED_OTHER_EMPLOYEE_TEXT
    )
    # Namespaced keys (`archived:1`, `scheduler:jordan`) must not redact common words
    # ("scheduler", "archived"), while still redacting the full canonical keys.
    assert (
        scrub_employee_free_text(
            "Check scheduler availability for next week.",
            other_employee_identifiers=("archived:1", "scheduler:jordan"),
            selected_employee_identifiers=("Alex",),
        )
        == "Check scheduler availability for next week."
    )
    assert (
        scrub_employee_free_text(
            "Review archived shift records from last cycle.",
            other_employee_identifiers=("archived:1", "scheduler:jordan"),
            selected_employee_identifiers=("Alex",),
        )
        == "Review archived shift records from last cycle."
    )
    assert (
        scrub_employee_free_text(
            "See archived:1 for prior route notes.",
            other_employee_identifiers=("archived:1", "scheduler:jordan"),
            selected_employee_identifiers=("Alex",),
        )
        == REDACTED_OTHER_EMPLOYEE_TEXT
    )


@pytest.mark.asyncio
async def test_build_employee_print_projection_scrubs_former_schedule_exception_and_canonical_keys(
    seeded_print_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """Regression: former driver in schedule/exceptions & canonical keys are scrubbed."""
    _engine, factory = seeded_print_db

    # Add an off-roster former driver in AssignmentRecordORM + another in PerformanceExceptionORM.
    async with factory() as db:
        db.add(
            AssignmentRecordORM(
                day_idx=5,
                week_num=1,
                day_label="Mon 12/14",
                calendar_date="2026-12-14",
                vehicle="102",
                shift="Afternoon",
                driver="FormerDriverBob",
            )
        )
        await db.commit()

    await create_performance_exception(
        driver_identity=CanonicalDriverIdentity.for_scheduler("ExceptionOnlyPat"),
        shift_date=date(2026, 12, 15),
        category=PerformanceExceptionCategory.VEHICLE_FAILURE,
        auth_context=_MGR,
        session_factory=factory,
    )

    for c_date, objectives in (
        (date(2026, 12, 20), "Ask FormerDriverBob about route 101."),
        (date(2026, 12, 21), "Check ExceptionOnlyPat coverage notes."),
        (date(2026, 12, 22), "Check archived:1 and scheduler:jordan notes."),
    ):
        await create_coaching_record(
            driver_identity=_ALEX,
            coaching_date=c_date,
            agreed_objectives=objectives,
            manager_notes="CANARY_MGR_NOTE_REG",
            auth_context=_MGR,
            session_factory=factory,
        )

    dto = await build_employee_print_projection(
        "scheduler:alex",
        window=_WINDOW,
        as_of_date=_AS_OF,
        auth_context=_MGR,
        session_factory=factory,
    )

    serialized_lower = "\n".join(_flatten_dto_values(dto)).lower()
    for leaked in (
        "formerdriverbob",
        "exceptiononlypat",
        "archived:1",
        "scheduler:jordan",
    ):
        assert leaked not in serialized_lower, f"{leaked!r} leaked into print DTO!"

    by_date = {obj.coaching_date: obj for obj in dto.agreed_objectives}
    assert by_date[date(2026, 12, 20)].agreed_objectives == REDACTED_OTHER_EMPLOYEE_TEXT
    assert by_date[date(2026, 12, 21)].agreed_objectives == REDACTED_OTHER_EMPLOYEE_TEXT
    assert by_date[date(2026, 12, 22)].agreed_objectives == REDACTED_OTHER_EMPLOYEE_TEXT


def test_speeding_provenance_labels_and_reviewer_label_scrubbing() -> None:
    """All three SpeedingProvenance labels are employee-safe; unsafe reviewer_label falls back."""
    assert format_employee_speeding_provenance(SpeedingProvenance.EXACT_SHIFT) == (
        "Exact (Shift-Level)"
    )
    assert format_employee_speeding_provenance(
        SpeedingProvenance.VALIDATED_CSV1_BRIDGE
    ) == ("Validated Summary (CSV 1)")
    assert format_employee_speeding_provenance(SpeedingProvenance.UNAVAILABLE) == (
        "Exact Pooled % Unavailable (speed-tracked denominator missing)"
    )

    scorecard = DriverScorecardProjection(
        driver_identity=_ALEX,
        shift_type="Morning",
        is_active_roster=True,
        window=_WINDOW,
        productivity=DriverProductivitySummaryDTO(
            total_shifts=0,
            raw_total_driving_seconds=0,
            raw_avg_driving_seconds=None,
            adjusted_eligible_drive_n=0,
            adjusted_total_driving_seconds=0,
            adjusted_avg_driving_seconds=None,
            credited_avg_driving_seconds=None,
            credited_drive_score_pct=None,
            duty_eligible_n=0,
            duty_incomplete_n=0,
            total_on_duty_seconds=0,
            avg_on_duty_seconds=None,
            break_n=0,
            total_break_seconds=0,
            avg_break_seconds=None,
        ),
        attendance=DriverAttendanceSummaryDTO(),
        safety=DriverSafetySummaryDTO(
            total_speeding_seconds=120,
            pooled_speeding_pct=0.42,
            provenance=SpeedingProvenance.VALIDATED_CSV1_BRIDGE,
            source_batch_id=77,
        ),
        coverage=DataCoverageDTO(window=_WINDOW),
    )

    dto = build_employee_print_dto(
        scorecard,
        hub_averages=EmployeePrintHubAveragesDTO(hub_avg_driving_seconds=21600.0),
        other_employee_identifiers=("Jordan",),
        reviewer_label="fleet.manager@example.com",
    )
    assert dto.safety.provenance_label == "Validated Summary (CSV 1)"
    assert "77" not in dto.safety.provenance_label
    assert dto.sign_off.reviewer_label == DEFAULT_REVIEWER_LABEL
    assert dto.sign_off.review_date == _WINDOW.end_date


# ==============================================================================
# ROW 19b — SAFE SELF-CONTAINED HTML RENDERING & SERVICE EXPORT TESTS
# ==============================================================================


class _HtmlSecurityAuditParser(HTMLParser):
    """Collects all parsed tags, attributes, and text nodes for strict XSS/remote-fetch audit."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tags: list[str] = []
        self.attrs: list[tuple[str, str, str]] = []
        self.text_chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        self.tags.append(t)
        for name, val in attrs:
            self.attrs.append((t, name.lower(), val or ""))

    def handle_data(self, data: str) -> None:
        self.text_chunks.append(data)


def _assert_html_is_self_contained_and_safe(html_text: str) -> _HtmlSecurityAuditParser:
    parser = _HtmlSecurityAuditParser()
    parser.feed(html_text)
    parser.close()

    forbidden_tags = {"script", "iframe", "object", "embed", "link", "base", "applet"}
    found_forbidden = forbidden_tags.intersection(parser.tags)
    assert not found_forbidden, f"Forbidden HTML tags present: {found_forbidden}"

    for tag, attr_name, attr_val in parser.attrs:
        assert not attr_name.startswith("on"), (
            f"Forbidden event-handler attribute {attr_name!r} on <{tag}>"
        )
        if tag == "meta" and attr_name == "http-equiv":
            assert attr_val.strip().lower() != "refresh", "Forbidden meta refresh"
        attr_lower = attr_val.lower()
        for bad_proto in ("http://", "https://", "javascript:", "data:", "//"):
            assert bad_proto not in attr_lower, (
                f"Forbidden URL/protocol {bad_proto!r} in attribute {attr_name!r}={attr_val!r}"
            )

    raw_lower = html_text.lower()
    for bad_token in (
        "<script",
        "<iframe",
        "<object",
        "<embed",
        "<link",
        "<base",
        "http://",
        "https://",
        "ftp://",
        "ws://",
        "wss://",
        "file://",
        "javascript:",
        "vbscript:",
        "data:text/",
        "data:image/",
        "data:;base64",
        "@import",
        "url(",
    ):
        assert bad_token not in raw_lower, (
            f"Forbidden active/remote token {bad_token!r} found in rendered HTML"
        )
    return parser


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("auth_ctx", "ambient_manager"),
    [
        (None, True),
        (_UNAUTH, False),
        (_DRV_NO_PIN, False),
        (_DRV_PIN, False),
    ],
)
async def test_export_employee_print_document_denies_non_managers_before_any_sql(
    seeded_print_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    monkeypatch: pytest.MonkeyPatch,
    auth_ctx: AuthContext | None,
    ambient_manager: bool,
) -> None:
    """Every non-manager role fails closed on `export_employee_print_document` before SQL."""
    engine, factory = seeded_print_db
    if ambient_manager:
        monkeypatch.setattr(
            st,
            "session_state",
            AttrDict({SESSION_MANAGER_EMAIL_KEY: "fleet.manager@example.com"}),
        )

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

    event.listen(engine.sync_engine, "before_cursor_execute", _track_sql)
    try:
        with pytest.raises(AuthorizationError):
            await export_employee_print_document(
                "scheduler:alex",
                window=_WINDOW,
                as_of_date=_AS_OF,
                auth_context=auth_ctx,
                session_factory=factory,
            )
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", _track_sql)

    assert executed_sql == []


@pytest.mark.asyncio
async def test_export_employee_print_document_parity_positive_sections_and_zero_canaries(
    seeded_print_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """Preview and download return byte-identical self-contained HTML with zero canary leaks."""
    engine, factory = seeded_print_db

    write_sql: list[str] = []

    def _track_writes(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _params: Any,
        _context: Any,
        _executemany: Any,
    ) -> None:
        upper = statement.lstrip().upper()
        if upper.startswith(("INSERT", "UPDATE", "DELETE")):
            write_sql.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", _track_writes)
    try:
        preview_doc = await export_employee_print_document(
            "scheduler:alex",
            window=_WINDOW,
            as_of_date=_AS_OF,
            auth_context=_MGR,
            session_factory=factory,
        )
        download_doc = await export_employee_print_document(
            "scheduler:alex",
            window=_WINDOW,
            as_of_date=_AS_OF,
            auth_context=_MGR,
            session_factory=factory,
        )
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", _track_writes)

    assert write_sql == []
    assert isinstance(preview_doc, EmployeePrintDocument)
    assert isinstance(download_doc, EmployeePrintDocument)

    # Exact byte-for-byte identity across preview & download paths and UTF-8 text view.
    assert preview_doc.html_bytes == download_doc.html_bytes
    assert preview_doc.html_text.encode("utf-8") == preview_doc.html_bytes
    assert preview_doc.html_bytes == render_employee_print_html_bytes(preview_doc.dto)
    assert preview_doc.filename == "scorecard_alex_2026-12-09_to_2026-12-22.html"

    html_text = preview_doc.html_text
    assert html_text.startswith("<!DOCTYPE html>")
    assert "@media print" in html_text

    # Strict HTMLParser DOM/attribute & zero-remote-fetch security audit.
    _assert_html_is_self_contained_and_safe(html_text)

    # Full raw-HTML byte/text scan (case-insensitive) for ZERO private/other-employee canaries.
    html_lower = html_text.lower()
    for canary in (
        "canary_mgr_note",
        "canary_other_driver_name",
        "canary_other_ext_id",
        "canary_other_alias",
        "canary_jordan_ext_id",
        "jordan",
        "canary_rank_tier",
        "canary_hard_floor",
        "canary_raw_reason",
        "canary_address",
        "742 evergreen",
        "999 private",
        "dispatch@example.com",
        "fleet.manager@example.com",
        "postgresql://",
        "archived:1",
        "scheduler:alex",
        "scheduler:jordan",
    ):
        assert canary not in html_lower, (
            f"Private/other-employee canary {canary!r} leaked into rendered print HTML!"
        )

    # Positive verification of all 7 required employee-facing sections.
    assert "Alex" in html_text
    assert "2026-12-09" in html_text and "2026-12-22" in html_text
    assert "Attendance &amp; Punctuality" in html_text
    assert "66.7%" in html_text  # on-time % (2/3 worked opportunities)
    assert "12 min" in html_text  # total / avg minutes late
    assert "Productivity" in html_text
    assert "06:00" in html_text  # raw avg driving (360m)
    assert "07:00" in html_text  # adjusted avg driving (420m)
    assert "Safety &amp; Speeding" in html_text
    assert "0.25%" in html_text
    assert "Exact (Shift-Level)" in html_text
    assert "Chronological Shift Facts" in html_text
    assert "Vehicle Issue (Excused)" in html_text
    assert "Duty log incomplete" in html_text
    assert "Agreed Coaching Objectives" in html_text
    assert (
        "Alex will maintain pre-trip inspection routine and target 6h30m drive time."
        in html_text
    )
    assert "2026-12-29" in html_text
    assert "Anonymized Hub Averages" in html_text
    assert "07:30" in html_text  # hub avg on-duty (450m)
    assert "1-on-1 Sign-Off" in html_text
    assert "2026-12-23" in html_text
    assert "Dispatch Manager" in html_text
    assert "Employee Signature" in html_text
    assert "Manager Signature" in html_text


def test_render_employee_print_html_escapes_xss_redacts_urls_and_sanitizes_filename() -> (
    None
):
    """Active XSS/URL payloads in manual DTO fields are escaped/redacted; filename is path-safe."""
    hostile_dto = EmployeePrintScorecardDTO(
        employee_name='../../Alex <script>alert(1)</script> " onmouseover="alert(1)',
        window=_WINDOW,
        attendance=EmployeePrintAttendanceDTO(
            scheduled_shifts=2,
            unexcused_absences=0,
            excused_absences=0,
            unexcused_tardies=0,
            excused_tardies=0,
            on_time_pct=100.0,
        ),
        productivity=EmployeePrintProductivityDTO(
            total_shifts=1,
            raw_avg_driving_seconds=23400.0,
            adjusted_avg_driving_seconds=23400.0,
            avg_on_duty_seconds=27000.0,
            duty_eligible_n=1,
            avg_break_seconds=1800.0,
            shifts_gte_target=1,
            driving_target_minutes=390,
            shifts_lt_6h=0,
        ),
        safety=EmployeePrintSafetyDTO(
            total_speeding_seconds=0,
            pooled_speeding_pct=0.0,
            provenance_label="Exact (Shift-Level)",
        ),
        shift_facts=(
            EmployeePrintShiftFactDTO(
                shift_date=date(2026, 12, 10),
                driving_seconds=23400,
                on_duty_seconds=27000,
                break_seconds=1800,
                speeding_seconds=0,
                status_label='<img src=x onerror="alert(1)"> https://evil.example/leak',
            ),
        ),
        agreed_objectives=(
            EmployeePrintObjectiveDTO(
                coaching_date=date(2026, 12, 15),
                agreed_objectives='<script>alert("xss")</script> Focus on pre-trip checks.',
                status=CoachingStatus.OPEN,
                follow_up_date=date(2026, 12, 29),
            ),
            EmployeePrintObjectiveDTO(
                coaching_date=date(2026, 12, 16),
                agreed_objectives="Visit https://evil.example/leak or javascript:alert(1)",
                status=CoachingStatus.IN_PROGRESS,
            ),
            EmployeePrintObjectiveDTO(
                coaching_date=date(2026, 12, 17),
                agreed_objectives="Email secret@example.com with postgresql://u:p@h/db",
                status=CoachingStatus.OPEN,
            ),
            EmployeePrintObjectiveDTO(
                coaching_date=date(2026, 12, 18),
                agreed_objectives="Review the data: shift lengths improved.",
                status=CoachingStatus.OPEN,
            ),
            EmployeePrintObjectiveDTO(
                coaching_date=date(2026, 12, 19),
                agreed_objectives="Payload data:text/html,<script>alert(1)</script>",
                status=CoachingStatus.OPEN,
            ),
            EmployeePrintObjectiveDTO(
                coaching_date=date(2026, 12, 20),
                agreed_objectives="Download ftp://files.example.com/a or vbscript:msgbox(1)",
                status=CoachingStatus.OPEN,
            ),
        ),
        hub_averages=EmployeePrintHubAveragesDTO(
            hub_avg_driving_seconds=22800.0,
            hub_avg_on_duty_seconds=26400.0,
            hub_avg_break_seconds=1800.0,
            hub_pooled_speeding_pct=0.35,
        ),
        sign_off=EmployeePrintSignOffDTO(
            review_date=date(2026, 12, 23),
            reviewer_label='<script>evil()</script> " onclick="steal()',
        ),
    )

    rendered = render_employee_print_html(hostile_dto)
    _assert_html_is_self_contained_and_safe(rendered)

    # Escaped XSS text is inert (no raw <script> or unescaped event attributes).
    assert "&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;" in rendered
    assert "Review the data: shift lengths improved." in rendered
    assert "evil.example" not in rendered.lower()
    assert "files.example.com" not in rendered.lower()
    assert "secret@example.com" not in rendered.lower()
    assert REDACTED_UNSAFE_CONTENT_TEXT in rendered

    # Path traversal and special chars stripped from download filename.
    filename = build_employee_print_filename(hostile_dto)
    assert filename.endswith("_2026-12-09_to_2026-12-22.html")
    assert "/" not in filename
    assert "\\" not in filename
    assert ".." not in filename
    assert re.fullmatch(r"[a-z0-9_.-]+\.html", filename) is not None


@pytest.mark.asyncio
async def test_rem07_print_scrubs_off_window_departed_driver_and_driver_qualified_db_url(
    seeded_print_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """REM-07 (44.4-H1 & 44.4-M1): Off-window departed driver names and +driver DB URLs are redacted."""
    from src.database import SamsaraImportBatchORM, SamsaraShiftRecordORM
    from src.performance_service import export_employee_print_document

    _engine, factory = seeded_print_db

    # 1. Direct secret scrub check for SQLAlchemy driver-qualified DB URLs (44.4-M1)
    dsn = "postgresql+asyncpg://postgres:SuperSecret99@localhost:5432/fleet_db"
    assert scrub_employee_free_text(f"Check {dsn} logs") == REDACTED_UNSAFE_CONTENT_TEXT
    assert (
        scrub_employee_free_text("mysql+pymysql://root:pw@127.0.0.1:3306/app")
        == REDACTED_UNSAFE_CONTENT_TEXT
    )

    # 2. Seed departed active driver 'Marcus Vance' strictly OUTSIDE _WINDOW (Dec 4),
    # NOT in driver_profiles.
    async with factory() as db:
        old_batch = SamsaraImportBatchORM(
            status="committed",
            window_start_date=date(2026, 12, 1),
            window_end_date=date(2026, 12, 7),
            source_basenames_json=["old_shifts.csv"],
            file_sha256_hashes_json={"old_shifts.csv": "sha-old-marcus"},
            content_set_digest="digest-old-marcus",
            preview_digest="preview-old-marcus",
            inserted_shift_count=1,
            actor="fleet.manager@example.com",
            committed_at=datetime(2026, 12, 8, 12, 0, tzinfo=UTC),
        )
        db.add(old_batch)
        await db.flush()
        db.add(
            SamsaraShiftRecordORM(
                natural_shift_key="scheduler:marcus vance|2026-12-04|sid:SH-MV-1",
                samsara_shift_id="SH-MV-1",
                canonical_driver_key="scheduler:marcus vance",
                shift_date=date(2026, 12, 4),
                driving_seconds=6 * 3600,
                on_duty_seconds=7 * 3600,
                break_seconds=3600,
                speeding_seconds=0,
                speed_tracked_seconds=6 * 3600,
                source_import_batch_id=old_batch.id,
                last_updated_batch_id=old_batch.id,
            )
        )
        await db.commit()

    await create_coaching_record(
        driver_identity=_ALEX,
        coaching_date=date(2026, 12, 20),
        agreed_objectives=(
            "Match Marcus Vance (scheduler:marcus vance) pacing on morning runs."
        ),
        manager_notes="CANARY_MGR_NOTE_REM07",
        auth_context=_MGR,
        session_factory=factory,
    )
    await create_coaching_record(
        driver_identity=_ALEX,
        coaching_date=date(2026, 12, 21),
        agreed_objectives=f"Ignore broken URL {dsn} in export.",
        manager_notes="CANARY_MGR_NOTE_REM07_DSN",
        auth_context=_MGR,
        session_factory=factory,
    )

    doc = await export_employee_print_document(
        "scheduler:alex",
        window=_WINDOW,
        as_of_date=_AS_OF,
        auth_context=_MGR,
        session_factory=factory,
    )
    dto_text = "\n".join(_flatten_dto_values(doc.dto)).lower()
    html_text = doc.html_bytes.decode("utf-8").lower()
    for text_surface in (dto_text, html_text):
        assert "marcus" not in text_surface
        assert "vance" not in text_surface
        assert "supersecret99" not in text_surface
        assert "postgresql+asyncpg" not in text_surface

    # 3. Fail-closed manager RBAC on load_all_historical_driver_identifiers_in_session
    from src.performance_store import load_all_historical_driver_identifiers_in_session

    async with factory() as db:
        for denied_ctx in (
            None,
            AuthContext.unauthenticated(),
            AuthContext.driver(passcode_version=1),
        ):
            with pytest.raises(AuthorizationError):
                await load_all_historical_driver_identifiers_in_session(
                    db, auth_context=denied_ctx
                )
        allowed_ids = await load_all_historical_driver_identifiers_in_session(
            db, auth_context=_MGR
        )
        assert "scheduler:marcus vance" in allowed_ids


@pytest.mark.asyncio
async def test_rem07_non_human_swap_sentinels_and_synthetic_slots_do_not_poison_print_scrubbing(
    seeded_print_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """High #1 (REM-07): SwapRequest sentinels & synthetic slots must not redact normal coaching text."""
    from src.database import SwapRequest
    from src.models import (
        GIVE_SHIFT_PARTNER_KEY,
        OPEN_SHIFTS_KEY,
        TIME_OFF_PARTNER_KEY,
        _format_called_out_cell,
    )
    from src.performance_service import _collect_other_employee_identifiers
    from src.performance_store import (
        load_all_historical_driver_identifiers_in_session,
        load_performance_data_bundle_in_session,
    )

    _engine, factory = seeded_print_db

    # Seed SwapRequest rows covering every non-human partner sentinel + a departed human peer,
    # plus synthetic slot statuses in assignment_records (including a called-out departed peer).
    async with factory() as db:
        db.add_all(
            [
                SwapRequest(
                    id="sw-sentinel-pto",
                    submittedAt="2026-12-09",
                    weekOf="2026-12-09",
                    driver1="Alex",
                    driver2=TIME_OFF_PARTNER_KEY,
                    driver1DayIdx=1,
                    driver1Shift="Morning",
                    openShiftRequestMode="swap",
                    request_kind="time_off",
                    status="Pending",
                ),
                SwapRequest(
                    id="sw-sentinel-open",
                    submittedAt="2026-12-09",
                    weekOf="2026-12-09",
                    driver1="Alex",
                    driver2=OPEN_SHIFTS_KEY,
                    driver2DayIdx=2,
                    driver2Shift="Morning",
                    openShiftRequestMode="pickup",
                    request_kind="pickup",
                    status="Pending",
                ),
                SwapRequest(
                    id="sw-sentinel-give",
                    submittedAt="2026-12-09",
                    weekOf="2026-12-09",
                    driver1="Alex",
                    driver2=GIVE_SHIFT_PARTNER_KEY,
                    driver1DayIdx=2,
                    driver1Shift="Morning",
                    openShiftRequestMode="giveaway",
                    status="Pending",
                ),
                SwapRequest(
                    id="sw-sentinel-legacy-pto",
                    submittedAt="2026-12-09",
                    weekOf="2026-12-09",
                    driver1="Alex",
                    driver2="PTO",
                    driver1DayIdx=3,
                    driver1Shift="Morning",
                    openShiftRequestMode="swap",
                    status="Pending",
                ),
                SwapRequest(
                    id="sw-sentinel-day-off",
                    submittedAt="2026-12-09",
                    weekOf="2026-12-09",
                    driver1="Alex",
                    driver2="DAY OFF",
                    driver1DayIdx=3,
                    driver1Shift="Morning",
                    openShiftRequestMode="swap",
                    status="Pending",
                ),
                SwapRequest(
                    id="sw-sentinel-days-off",
                    submittedAt="2026-12-09",
                    weekOf="2026-12-09",
                    driver1="Alex",
                    driver2="DAYS OFF",
                    driver1DayIdx=3,
                    driver1Shift="Morning",
                    openShiftRequestMode="swap",
                    status="Pending",
                ),
                SwapRequest(
                    id="sw-sentinel-drop",
                    submittedAt="2026-12-09",
                    weekOf="2026-12-09",
                    driver1="Alex",
                    driver2="DROP SHIFT",
                    driver1DayIdx=3,
                    driver1Shift="Morning",
                    openShiftRequestMode="swap",
                    status="Pending",
                ),
                SwapRequest(
                    id="sw-sentinel-callout",
                    submittedAt="2026-12-09",
                    weekOf="2026-12-09",
                    driver1="Alex",
                    driver2="CALL OUT",
                    driver1DayIdx=3,
                    driver1Shift="Morning",
                    openShiftRequestMode="swap",
                    status="Pending",
                ),
                SwapRequest(
                    id="sw-sentinel-unavail",
                    submittedAt="2026-12-09",
                    weekOf="2026-12-09",
                    driver1="Alex",
                    driver2="UNAVAILABLE",
                    driver1DayIdx=3,
                    driver1Shift="Morning",
                    openShiftRequestMode="swap",
                    status="Pending",
                ),
                SwapRequest(
                    id="sw-departed-peer",
                    submittedAt="2026-11-15",
                    weekOf="2026-11-15",
                    driver1="Alex",
                    driver2="Elena Gomez",
                    driver1DayIdx=1,
                    driver1Shift="Morning",
                    openShiftRequestMode="swap",
                    status="Approved",
                ),
                AssignmentRecordORM(
                    day_idx=5,
                    week_num=1,
                    day_label="Mon 12/14",
                    calendar_date="2026-12-14",
                    vehicle="101",
                    shift="Morning",
                    driver="OPEN (Unfilled)",
                ),
                AssignmentRecordORM(
                    day_idx=6,
                    week_num=1,
                    day_label="Tue 12/15",
                    calendar_date="2026-12-15",
                    vehicle="101",
                    shift="Morning",
                    driver="GROUNDED",
                ),
                AssignmentRecordORM(
                    day_idx=7,
                    week_num=2,
                    day_label="Wed 12/16",
                    calendar_date="2026-12-16",
                    vehicle="101",
                    shift="Morning",
                    driver=_format_called_out_cell("Marcus Vance"),
                ),
            ]
        )
        await db.commit()

    # Add an excused Incomplete Shift exception on Alex's Dec 9 shift so
    # "Incomplete Shift (Excused)" appears in shift_facts.status_label.
    await create_performance_exception(
        driver_identity=_ALEX,
        shift_date=date(2026, 12, 9),
        category=PerformanceExceptionCategory.INCOMPLETE_SHIFT,
        is_excused=True,
        exclusion_flags=ExceptionExclusionFlags(),
        notes="CANARY_MGR_NOTE_INCOMPLETE",
        auth_context=_MGR,
        session_factory=factory,
    )

    ordinary_objectives = (
        (date(2026, 12, 20), "Keep average drive time above 6:30."),
        (date(2026, 12, 21), "Maintain on-time morning departures."),
        (date(2026, 12, 22), "Complete all 5 scheduled shifts per week."),
        (date(2026, 12, 23), "Review safety checklist before signing off."),
    )
    for c_dt, obj_text in ordinary_objectives:
        await create_coaching_record(
            driver_identity=_ALEX,
            coaching_date=c_dt,
            agreed_objectives=obj_text,
            manager_notes="CANARY_MGR_NOTE_ORDINARY",
            auth_context=_MGR,
            session_factory=factory,
        )

    # Departed peers referenced in coaching objectives must still be scrubbed.
    await create_coaching_record(
        driver_identity=_ALEX,
        coaching_date=date(2026, 12, 24),
        agreed_objectives="Coordinate morning handoff with Elena Gomez.",
        manager_notes="CANARY_MGR_NOTE_ELENA",
        auth_context=_MGR,
        session_factory=factory,
    )
    await create_coaching_record(
        driver_identity=_ALEX,
        coaching_date=date(2026, 12, 25),
        agreed_objectives="Compare break pacing with Marcus Vance.",
        manager_notes="CANARY_MGR_NOTE_MARCUS",
        auth_context=_MGR,
        session_factory=factory,
    )

    # 1. Verify store-level historical identifier loader excludes non-human sentinels
    #    while preserving real departed peers.
    async with factory() as db:
        hist_ids = await load_all_historical_driver_identifiers_in_session(
            db, auth_context=_MGR
        )
        hist_upper = {item.upper() for item in hist_ids}
        for sentinel in (
            OPEN_SHIFTS_KEY,
            TIME_OFF_PARTNER_KEY,
            GIVE_SHIFT_PARTNER_KEY,
            "PTO",
            "DAY OFF",
            "DAYS OFF",
            "DROP SHIFT",
            "CALL OUT",
            "UNAVAILABLE",
            "OPEN (UNFILLED)",
            "GROUNDED",
            "CALLED OUT: MARCUS VANCE",
        ):
            assert sentinel.upper() not in hist_upper, (
                f"Non-human sentinel {sentinel!r} leaked into historical identifiers"
            )
        assert "Elena Gomez" in hist_ids
        assert "Marcus Vance" in hist_ids

        # 2. Defense-in-depth negative control on `_collect_other_employee_identifiers`
        #    when sentinel tokens are passed directly via `extra_historical_identifiers`.
        bundle = await load_performance_data_bundle_in_session(
            db,
            window=_WINDOW,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            include_previous_window=False,
            include_coaching_and_reviews=False,
            include_swap_cancellations=False,
            seed_defaults=False,
        )
        collected = _collect_other_employee_identifiers(
            bundle,
            selected_key=_ALEX.canonical_key,
            extra_historical_identifiers=(
                OPEN_SHIFTS_KEY,
                TIME_OFF_PARTNER_KEY,
                GIVE_SHIFT_PARTNER_KEY,
                "PTO",
                "DAY OFF",
                "DAYS OFF",
                "DROP SHIFT",
                "CALL OUT",
                "UNAVAILABLE",
                "GROUNDED",
                "OPEN (Unfilled)",
                "scheduler:open shifts",
                "scheduler:drop shift",
                "CALLED OUT: Marcus Vance",
                "Elena Gomez",
            ),
        )
        collected_upper = {tok.upper() for tok in collected}
        for sentinel in (
            OPEN_SHIFTS_KEY,
            TIME_OFF_PARTNER_KEY,
            GIVE_SHIFT_PARTNER_KEY,
            "PTO",
            "DAY OFF",
            "DAYS OFF",
            "DROP SHIFT",
            "CALL OUT",
            "UNAVAILABLE",
            "GROUNDED",
            "OPEN (UNFILLED)",
            "SCHEDULER:OPEN SHIFTS",
            "SCHEDULER:DROP SHIFT",
            "CALLED OUT: MARCUS VANCE",
        ):
            assert sentinel.upper() not in collected_upper
        assert "Elena Gomez" in collected
        assert "Marcus Vance" in collected

    # 3. End-to-end export check: ordinary objectives and shift status labels survive intact,
    #    while departed peer names are scrubbed from both DTO and HTML.
    doc = await export_employee_print_document(
        "scheduler:alex",
        window=_WINDOW,
        as_of_date=_AS_OF,
        auth_context=_MGR,
        session_factory=factory,
    )
    html_text = doc.html_bytes.decode("utf-8")
    obj_by_date = {
        o.coaching_date: o.agreed_objectives for o in doc.dto.agreed_objectives
    }
    for c_dt, expected_text in ordinary_objectives:
        assert obj_by_date[c_dt] == expected_text
        assert expected_text in html_text

    # Shift status label "Incomplete Shift (Excused)" survives intact
    dec09_fact = next(
        f for f in doc.dto.shift_facts if f.shift_date == date(2026, 12, 9)
    )
    assert "Incomplete Shift (Excused)" in dec09_fact.status_label
    assert "Incomplete Shift (Excused)" in html_text

    # Departed peers remain scrubbed
    assert obj_by_date[date(2026, 12, 24)] == REDACTED_OTHER_EMPLOYEE_TEXT
    assert obj_by_date[date(2026, 12, 25)] == REDACTED_OTHER_EMPLOYEE_TEXT
    dto_lower = "\n".join(_flatten_dto_values(doc.dto)).lower()
    for leaked in ("elena", "gomez", "marcus", "vance"):
        assert leaked not in dto_lower
        assert leaked not in html_text.lower()


@pytest.mark.asyncio
async def test_rem07_sentinel_boundary_preserves_human_surnames_and_filters_all_sentinels(
    seeded_print_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """High #1 edge cases: human surnames like 'Openshaw'/'Openheimer'/'Offutt' must still be
    scrubbed while 'UNFILLED', 'DAY(S) OFF', lowercase star labels, and empty prefixes are filtered."""
    from src.database import SwapRequest
    from src.models import (
        GIVE_SHIFT_PARTNER_KEY,
        OPEN_SHIFTS_KEY,
        TIME_OFF_PARTNER_KEY,
        _format_called_out_cell,
    )
    from src.performance_store import is_non_human_driver_identifier

    for sentinel in (
        OPEN_SHIFTS_KEY,
        OPEN_SHIFTS_KEY.lower(),
        TIME_OFF_PARTNER_KEY,
        TIME_OFF_PARTNER_KEY.lower(),
        GIVE_SHIFT_PARTNER_KEY,
        GIVE_SHIFT_PARTNER_KEY.lower(),
        "PTO",
        "pto",
        "DAY OFF",
        "DAYS OFF",
        "DAY(S) OFF",
        "day(s) off",
        "DROP SHIFT",
        "CALL OUT",
        "OPEN",
        "open",
        "OPEN (Unfilled)",
        "OFF",
        "off",
        "CALLED OUT",
        "called out",
        "CALLED OUT (Excused)",
        "UNASSIGNED",
        "unassigned",
        "UNFILLED",
        "unfilled",
        "GROUNDED",
        "grounded",
        "UNAVAILABLE",
        "unavailable",
        "★ OPEN SHIFT",
        "★ open shift",
        "★ OPEN SEAT",
        "★ open seat",
        "scheduler:OPEN SHIFTS",
        "scheduler:TIME OFF (PTO)",
        "scheduler:UNFILLED",
        "scheduler:DAY(S) OFF",
        "scheduler:",
        "scheduler:   ",
        "archived:",
        "archived:   ",
        "",
        "   ",
        None,
    ):
        assert is_non_human_driver_identifier(sentinel) is True, (
            f"Expected sentinel {sentinel!r} to be filtered"
        )

    for human in (
        "Openshaw",
        "openshaw",
        "Openshaw, Alice",
        "Openheimer",
        "Sam Openheimer",
        "Opal Open",
        "Offutt",
        "Pat Off",
        "Tim Offerman",
        "Elena Gomez",
        "Marcus Vance",
        "archived:42",
        "scheduler:openshaw",
        "scheduler:elena gomez",
        "Day Lewis",
        "Ptolemy Grant",
        "Callum Out",
    ):
        assert is_non_human_driver_identifier(human) is False, (
            f"Human identifier {human!r} must not be treated as a non-human sentinel"
        )

    _engine, factory = seeded_print_db
    async with factory() as db:
        db.add_all(
            [
                SwapRequest(
                    id="sw-sentinel-days-paren",
                    submittedAt="2026-12-09",
                    weekOf="2026-12-09",
                    driver1="Alex",
                    driver2="DAY(S) OFF",
                    driver1DayIdx=1,
                    driver1Shift="Morning",
                    openShiftRequestMode="swap",
                    status="Pending",
                ),
                SwapRequest(
                    id="sw-sentinel-unfilled",
                    submittedAt="2026-12-09",
                    weekOf="2026-12-09",
                    driver1="Alex",
                    driver2="UNFILLED",
                    driver1DayIdx=2,
                    driver1Shift="Morning",
                    openShiftRequestMode="swap",
                    status="Pending",
                ),
                SwapRequest(
                    id="sw-human-openshaw",
                    submittedAt="2026-11-20",
                    weekOf="2026-11-20",
                    driver1="Alex",
                    driver2="Openshaw",
                    driver1DayIdx=1,
                    driver1Shift="Morning",
                    openShiftRequestMode="swap",
                    status="Approved",
                ),
                AssignmentRecordORM(
                    day_idx=8,
                    week_num=2,
                    day_label="Thu 12/17",
                    calendar_date="2026-12-17",
                    vehicle="102",
                    shift="Morning",
                    driver=_format_called_out_cell("Openheimer"),
                ),
            ]
        )
        await db.commit()

    await create_coaching_record(
        driver_identity=_ALEX,
        coaching_date=date(2026, 12, 26),
        agreed_objectives="Report unfilled route handoffs and day(s) off early.",
        manager_notes="CANARY_MGR_NOTE_SAFE",
        auth_context=_MGR,
        session_factory=factory,
    )
    await create_coaching_record(
        driver_identity=_ALEX,
        coaching_date=date(2026, 12, 27),
        agreed_objectives="Coordinate afternoon relief with Openshaw.",
        manager_notes="CANARY_MGR_NOTE_OPENSHAW",
        auth_context=_MGR,
        session_factory=factory,
    )
    await create_coaching_record(
        driver_identity=_ALEX,
        coaching_date=date(2026, 12, 28),
        agreed_objectives="Review dispatch notes with Openheimer.",
        manager_notes="CANARY_MGR_NOTE_OPENHEIMER",
        auth_context=_MGR,
        session_factory=factory,
    )

    doc = await export_employee_print_document(
        "scheduler:alex",
        window=_WINDOW,
        as_of_date=_AS_OF,
        auth_context=_MGR,
        session_factory=factory,
    )
    html_text = doc.html_bytes.decode("utf-8")
    obj_by_date = {
        o.coaching_date: o.agreed_objectives for o in doc.dto.agreed_objectives
    }
    assert (
        obj_by_date[date(2026, 12, 26)]
        == "Report unfilled route handoffs and day(s) off early."
    )
    assert obj_by_date[date(2026, 12, 27)] == REDACTED_OTHER_EMPLOYEE_TEXT
    assert obj_by_date[date(2026, 12, 28)] == REDACTED_OTHER_EMPLOYEE_TEXT
    assert "openshaw" not in html_text.lower()
    assert "openheimer" not in html_text.lower()
