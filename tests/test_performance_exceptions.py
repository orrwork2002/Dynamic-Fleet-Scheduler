"""Async SQLite integration & RBAC tests for Task 16 (Exceptions & Immutable Audit Logs)."""

from __future__ import annotations

import ast
from collections.abc import AsyncGenerator
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path

import pytest
import pytest_asyncio
import streamlit as st
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from src.attendance_time import coerce_db_utc_datetime, normalize_aware_utc_datetime
from src.auth import (
    SESSION_MANAGER_EMAIL_KEY,
    AuthContext,
    AuthorizationError,
    format_manager_actor,
)
from src.database import (
    Base,
    CallOutRecordORM,
    DriverProfileORM,
    PerformanceExceptionAuditLogORM,
    PerformanceExceptionORM,
    RankingPolicyConfigORM,
    SamsaraImportBatchORM,
    SamsaraShiftRecordORM,
    SystemConstraintParamsORM,
    TardinessRecordORM,
)
from src.performance_engine import reduce_productivity
from src.performance_models import (
    OPERATIONAL_EXCUSED_DEFAULT_CATEGORIES,
    CanonicalDriverIdentity,
    DateWindow,
    ExceptionExclusionFlags,
    PerformanceExceptionCategory,
    PerformanceExceptionDTO,
    SamsaraShiftRecordDTO,
)
from src.performance_service import (
    PerformanceConflictError,
    PerformanceNotFoundError,
    create_performance_exception,
    get_performance_exception,
    get_performance_exception_audit_logs,
    list_performance_exceptions,
    reclassify_attendance_incident,
    reclassify_performance_exception,
    soft_delete_performance_exception,
    update_performance_exception,
)
from src.performance_store import (
    append_exception_audit_log_in_session,
    create_performance_exception_in_session,
    get_performance_exception_in_session,
    get_performance_policy_in_session,
    list_exception_audit_logs_in_session,
    list_performance_exceptions_in_session,
    soft_delete_performance_exception_in_session,
    update_performance_exception_in_session,
)
from tests.conftest import REPO_ROOT, AttrDict

_MGR_1 = AuthContext.manager("fleet.manager@example.com")
_MGR_2 = AuthContext.manager("dispatch.lead@example.com")
_UNAUTH = AuthContext.unauthenticated()
_DRV_NO_PIN = AuthContext.driver(passcode_version=1)
_DRV_WITH_PIN = AuthContext.driver(
    passcode_version=1,
    driver_name="Alex",
    driver_pin_verified=True,
    driver_pin_version=1,
)
_ALEX = CanonicalDriverIdentity.for_scheduler("Alex")


def _enable_sqlite_fks(engine: AsyncEngine) -> None:
    @event.listens_for(engine.sync_engine, "connect")
    def _on_connect(dbapi_connection: object, _conn_record: object) -> None:
        cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


@pytest_asyncio.fixture
async def file_sqlite_db(
    tmp_path: Path,
) -> AsyncGenerator[
    tuple[
        AsyncEngine,
        async_sessionmaker[AsyncSession],
        AsyncEngine,
        async_sessionmaker[AsyncSession],
    ],
    None,
]:
    """Provides TWO independent async engines/sessionmakers over the same SQLite file."""
    db_file = tmp_path / "perf_exceptions_test.db"
    url = f"sqlite+aiosqlite:///{db_file.as_posix()}"

    engine_a = create_async_engine(url)
    engine_b = create_async_engine(url)
    _enable_sqlite_fks(engine_a)
    _enable_sqlite_fks(engine_b)

    async with engine_a.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    factory_a = async_sessionmaker(
        bind=engine_a, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )
    factory_b = async_sessionmaker(
        bind=engine_b, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )

    async with factory_a() as seed_session:
        seed_session.add(SystemConstraintParamsORM(id=1))
        seed_session.add(
            DriverProfileORM(
                name="Alex",
                shift_type="Morning",
                min_wkly=3,
                max_wkly=5,
                hard_min_wkly=2,
            )
        )
        await seed_session.commit()

    try:
        yield engine_a, factory_a, engine_b, factory_b
    finally:
        await engine_a.dispose()
        await engine_b.dispose()


def test_store_and_service_import_boundaries() -> None:
    """Enforces zero `streamlit` imports and strict downward call direction."""
    store_src = (REPO_ROOT / "src" / "performance_store.py").read_text(encoding="utf-8")
    service_src = (REPO_ROOT / "src" / "performance_service.py").read_text(
        encoding="utf-8"
    )

    def _imported_modules(source: str) -> set[str]:
        tree = ast.parse(source)
        mods: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    mods.add(alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module:
                mods.add(node.module)
        return mods

    store_imports = _imported_modules(store_src)
    service_imports = _imported_modules(service_src)

    assert "streamlit" not in store_imports
    assert "streamlit" not in service_imports
    for forbidden in (
        "src.ranking_store",
        "src.ranking_engine",
        "src.performance_service",
        "src.history_store",
        "src.swap_routes",
        "src.attendance_service",
    ):
        assert forbidden not in store_imports, (
            f"performance_store.py must not import {forbidden}"
        )
    assert "src.history_store" not in service_imports


@pytest.mark.asyncio
async def test_all_12_categories_defaults_custom_reason_and_five_independent_flags(
    file_sqlite_db: tuple[
        AsyncEngine,
        async_sessionmaker[AsyncSession],
        AsyncEngine,
        async_sessionmaker[AsyncSession],
    ],
) -> None:
    """Verifies all 12 categories, 6 operational excused defaults, OTHER custom_reason, and 5 flags."""
    _, factory_a, _, factory_b = file_sqlite_db

    # 1. All 12 categories obey operational excused defaults and round-trip from a second connection.
    created_ids: dict[PerformanceExceptionCategory, int] = {}
    for idx, cat in enumerate(PerformanceExceptionCategory):
        custom_reason = (
            "Detour per municipal closure"
            if cat is PerformanceExceptionCategory.OTHER
            else None
        )
        dto = await create_performance_exception(
            driver_identity=_ALEX,
            shift_date=date(2026, 12, 1 + idx),
            category=cat,
            custom_reason=custom_reason,
            notes=f"Category test {cat.value}",
            auth_context=_MGR_1,
            session_factory=factory_a,
        )
        assert dto.exception_id is not None
        created_ids[cat] = dto.exception_id

        expected_excused = cat in OPERATIONAL_EXCUSED_DEFAULT_CATEGORIES
        expected_flags = ExceptionExclusionFlags.default_for_category(cat)
        assert dto.is_excused is expected_excused
        assert dto.exclusion_flags == expected_flags
        assert dto.version == 1
        assert dto.is_active is True

        # Reopen from a SECOND independent DB connection.
        reopened = await get_performance_exception(
            dto.exception_id, auth_context=_MGR_2, session_factory=factory_b
        )
        assert reopened is not None
        assert reopened.category is cat
        assert reopened.is_excused is expected_excused
        assert reopened.exclusion_flags == expected_flags
        assert reopened.custom_reason == custom_reason

    # 2. OTHER without custom_reason (or whitespace-only) is rejected before write.
    for bad_reason in (None, "", "   "):
        with pytest.raises(ValueError, match="custom_reason"):
            await create_performance_exception(
                driver_identity=_ALEX,
                shift_date=date(2026, 12, 20),
                category=PerformanceExceptionCategory.OTHER,
                custom_reason=bad_reason,
                auth_context=_MGR_1,
                session_factory=factory_a,
            )

    # 3. Each of the 5 exclusion flags persists independently without cross-coupling.
    flag_fields = (
        "exclude_from_attendance",
        "exclude_from_punctuality",
        "exclude_from_drive_time",
        "exclude_from_target_rate",
        "exclude_from_incomplete_rate",
    )
    for offset, active_flag in enumerate(flag_fields):
        kwargs = {f: (f == active_flag) for f in flag_fields}
        flags = ExceptionExclusionFlags(**kwargs)
        created = await create_performance_exception(
            driver_identity=_ALEX,
            shift_date=date(2026, 12, 21),
            category=PerformanceExceptionCategory.INCOMPLETE_SHIFT,
            is_excused=True,
            exclusion_flags=flags,
            duration_minutes=15 * offset,
            auth_context=_MGR_1,
            session_factory=factory_a,
        )
        assert created.exception_id is not None
        reopened = await get_performance_exception(
            created.exception_id, auth_context=_MGR_1, session_factory=factory_b
        )
        assert reopened is not None
        assert reopened.exclusion_flags == flags
        for f in flag_fields:
            assert getattr(reopened.exclusion_flags, f) is (f == active_flag)


@pytest.mark.asyncio
async def test_double_exclusion_safety_and_durable_shift_link_survival(
    file_sqlite_db: tuple[
        AsyncEngine,
        async_sessionmaker[AsyncSession],
        AsyncEngine,
        async_sessionmaker[AsyncSession],
    ],
) -> None:
    """Two active exceptions on the same shift exclude it once, keep both reasons, and survive shift deletion."""
    _, factory_a, _, factory_b = file_sqlite_db

    # Seed an import batch and two shifts for Alex.
    async with factory_a() as db:
        batch = SamsaraImportBatchORM(
            status="committed",
            window_start_date=date(2026, 12, 9),
            window_end_date=date(2026, 12, 10),
            source_basenames_json=["shifts.csv"],
            file_sha256_hashes_json={"shifts.csv": "abc"},
            content_set_digest="digest-task16-1",
            preview_digest="preview-task16-1",
            actor="fleet.manager@example.com",
            committed_at=datetime(2026, 12, 11, 12, 0, tzinfo=UTC),
        )
        db.add(batch)
        await db.flush()

        s1 = SamsaraShiftRecordORM(
            canonical_driver_key=_ALEX.canonical_key,
            shift_date=date(2026, 12, 9),
            driving_seconds=435 * 60,
            break_seconds=3600,
            speeding_seconds=0,
            on_duty_seconds=499 * 60,
            speed_tracked_seconds=435 * 60,
            natural_shift_key="alex|2026-12-09|1",
            source_import_batch_id=batch.id,
            last_updated_batch_id=batch.id,
        )
        s2 = SamsaraShiftRecordORM(
            canonical_driver_key=_ALEX.canonical_key,
            shift_date=date(2026, 12, 10),
            driving_seconds=315 * 60,
            break_seconds=3600,
            speeding_seconds=0,
            on_duty_seconds=379 * 60,
            speed_tracked_seconds=315 * 60,
            natural_shift_key="alex|2026-12-10|1",
            source_import_batch_id=batch.id,
            last_updated_batch_id=batch.id,
        )
        db.add_all([s1, s2])
        await db.commit()
        s2_id = int(s2.id)

    # Create TWO overlapping exceptions linked to the short shift (s2).
    exc_a = await create_performance_exception(
        driver_identity=_ALEX,
        shift_date=date(2026, 12, 10),
        category=PerformanceExceptionCategory.VEHICLE_FAILURE,
        linked_shift_record_id=s2_id,
        notes="Flat tire on route",
        auth_context=_MGR_1,
        session_factory=factory_a,
    )
    exc_b = await create_performance_exception(
        driver_identity=_ALEX,
        shift_date=date(2026, 12, 10),
        category=PerformanceExceptionCategory.WEATHER_INTERRUPTION,
        linked_shift_record_id=s2_id,
        notes="Severe ice closure",
        auth_context=_MGR_2,
        session_factory=factory_a,
    )
    assert exc_a.linked_logical_shift_key == "alex|2026-12-10|1"
    assert exc_b.linked_logical_shift_key == "alex|2026-12-10|1"

    # Reopen from second connection and feed directly into pure engine reducer.
    persisted_excs = await list_performance_exceptions(
        driver_key=_ALEX.canonical_key,
        window=DateWindow(date(2026, 12, 9), date(2026, 12, 10)),
        auth_context=_MGR_1,
        session_factory=factory_b,
    )
    assert len(persisted_excs) == 2

    shift_dtos = (
        SamsaraShiftRecordDTO(
            driver_identity=_ALEX,
            shift_date=date(2026, 12, 9),
            driving_seconds=435 * 60,
            break_seconds=3600,
            speeding_seconds=0,
            on_duty_seconds=499 * 60,
            speed_tracked_seconds=435 * 60,
            natural_shift_key="alex|2026-12-09|1",
        ),
        SamsaraShiftRecordDTO(
            driver_identity=_ALEX,
            shift_date=date(2026, 12, 10),
            driving_seconds=315 * 60,
            break_seconds=3600,
            speeding_seconds=0,
            on_duty_seconds=379 * 60,
            speed_tracked_seconds=315 * 60,
            natural_shift_key="alex|2026-12-10|1",
            shift_record_id=s2_id,
        ),
    )
    prod = reduce_productivity(shift_dtos, persisted_excs)
    # s2 is excluded ONCE (not twice): eligible n == 1, adjusted avg == 435 min, credited == 390 min.
    assert prod.total_shifts == 2
    assert prod.adjusted_eligible_drive_n == 1
    assert prod.adjusted_avg_driving_seconds == pytest.approx(435 * 60)
    assert prod.credited_avg_driving_seconds == pytest.approx(390 * 60)
    assert len(prod.applied_exception_reasons) == 2
    assert any("vehicle_failure" in r for r in prod.applied_exception_reasons)
    assert any("weather_interruption" in r for r in prod.applied_exception_reasons)

    # Deleting the shift row (e.g., batch rollback) preserves the exceptions via logical_shift_key.
    async with factory_a() as db:
        s2_orm = await db.get(SamsaraShiftRecordORM, s2_id)
        assert s2_orm is not None
        await db.delete(s2_orm)
        await db.commit()

    assert exc_a.exception_id is not None
    after_del = await get_performance_exception(
        exc_a.exception_id, auth_context=_MGR_1, session_factory=factory_b
    )
    assert after_del is not None
    assert after_del.linked_shift_record_id is None
    assert after_del.linked_logical_shift_key == "alex|2026-12-10|1"


@pytest.mark.asyncio
async def test_optimistic_locking_stale_reclassification_soft_delete_and_audit_trail(
    file_sqlite_db: tuple[
        AsyncEngine,
        async_sessionmaker[AsyncSession],
        AsyncEngine,
        async_sessionmaker[AsyncSession],
    ],
) -> None:
    """Tests version increments, stale conflict rejection, disabled-parent rejection, and audit log."""
    _, factory_a, _, factory_b = file_sqlite_db

    created = await create_performance_exception(
        driver_identity=_ALEX,
        shift_date=date(2026, 12, 12),
        category=PerformanceExceptionCategory.EARLY_DEPARTURE,
        notes="Left early",
        auth_context=_MGR_1,
        session_factory=factory_a,
    )
    assert created.exception_id is not None
    assert created.version == 1
    assert created.is_excused is False

    # Manager 1 updates notes (v1 -> v2).
    v2 = await update_performance_exception(
        created.exception_id,
        expected_version=1,
        notes="Left early — awaiting verification",
        duration_minutes=45,
        auth_context=_MGR_1,
        session_factory=factory_a,
    )
    assert v2.version == 2
    assert v2.duration_minutes == 45

    # Manager 2 holds stale v1 and attempts reclassification -> MUST raise PerformanceConflictError.
    with pytest.raises(PerformanceConflictError, match="Stale version"):
        await reclassify_performance_exception(
            created.exception_id,
            expected_version=1,
            category=PerformanceExceptionCategory.VEHICLE_FAILURE,
            apply_category_defaults=True,
            auth_context=_MGR_2,
            session_factory=factory_b,
        )

    # Manager 2 refreshes to v2 and reclassifies to VEHICLE_FAILURE with operational defaults (v2 -> v3).
    v3 = await reclassify_performance_exception(
        created.exception_id,
        expected_version=2,
        category=PerformanceExceptionCategory.VEHICLE_FAILURE,
        apply_category_defaults=True,
        notes="Confirmed alternator fault",
        auth_context=_MGR_2,
        session_factory=factory_b,
    )
    assert v3.version == 3
    assert v3.category is PerformanceExceptionCategory.VEHICLE_FAILURE
    assert v3.is_excused is True
    assert v3.exclusion_flags == ExceptionExclusionFlags.default_for_category(
        PerformanceExceptionCategory.VEHICLE_FAILURE
    )
    assert v3.updated_by == "dispatch.lead@example.com"

    # Stale soft-delete with v2 rejected.
    with pytest.raises(PerformanceConflictError, match="Stale version"):
        await soft_delete_performance_exception(
            created.exception_id,
            expected_version=2,
            auth_context=_MGR_1,
            session_factory=factory_a,
        )

    # Valid soft-delete with v3 -> v4, is_active=False.
    v4 = await soft_delete_performance_exception(
        created.exception_id,
        expected_version=3,
        notes="Logged in error",
        auth_context=_MGR_1,
        session_factory=factory_a,
    )
    assert v4.version == 4
    assert v4.is_active is False

    # Soft-deleted parent rejects update, reclassify, and second soft-delete.
    with pytest.raises(PerformanceConflictError, match="soft-deleted"):
        await update_performance_exception(
            created.exception_id,
            expected_version=4,
            notes="Should fail",
            auth_context=_MGR_1,
            session_factory=factory_b,
        )
    with pytest.raises(PerformanceConflictError, match="soft-deleted"):
        await reclassify_performance_exception(
            created.exception_id,
            expected_version=4,
            category=PerformanceExceptionCategory.TRAINING,
            auth_context=_MGR_2,
            session_factory=factory_b,
        )
    with pytest.raises(PerformanceConflictError, match="soft-deleted"):
        await soft_delete_performance_exception(
            created.exception_id,
            expected_version=4,
            auth_context=_MGR_1,
            session_factory=factory_b,
        )

    # Active listing excludes soft-deleted exception; include_inactive=True returns it.
    active_list = await list_performance_exceptions(
        driver_key=_ALEX.canonical_key,
        auth_context=_MGR_1,
        session_factory=factory_b,
    )
    assert active_list == ()
    all_list = await list_performance_exceptions(
        driver_key=_ALEX.canonical_key,
        include_inactive=True,
        auth_context=_MGR_1,
        session_factory=factory_b,
    )
    assert len(all_list) == 1
    assert all_list[0].is_active is False

    # Verify full append-only audit trail from the second independent DB connection.
    audits = await get_performance_exception_audit_logs(
        created.exception_id, auth_context=_MGR_2, session_factory=factory_b
    )
    assert [a.action for a in audits] == [
        "create",
        "update",
        "reclassify",
        "soft_delete",
    ]
    assert audits[0].before_payload is None
    assert audits[0].after_payload is not None
    assert audits[0].after_payload["version"] == 1
    assert audits[0].actor == "fleet.manager@example.com"

    assert audits[1].before_payload is not None
    assert audits[1].after_payload is not None
    assert audits[1].before_payload["version"] == 1
    assert audits[1].after_payload["version"] == 2

    assert audits[2].before_payload is not None
    assert audits[2].after_payload is not None
    assert audits[2].before_payload["category"] == "early_departure"
    assert audits[2].after_payload["category"] == "vehicle_failure"
    assert audits[2].after_payload["is_excused"] is True
    assert audits[2].actor == "dispatch.lead@example.com"

    assert audits[3].before_payload is not None
    assert audits[3].after_payload is not None
    assert audits[3].before_payload["is_active"] is True
    assert audits[3].after_payload["is_active"] is False

    # Unknown exception ID raises PerformanceNotFoundError.
    with pytest.raises(PerformanceNotFoundError):
        await update_performance_exception(
            999999,
            expected_version=1,
            notes="missing",
            auth_context=_MGR_1,
            session_factory=factory_a,
        )


@pytest.mark.asyncio
async def test_audit_log_write_failure_rolls_back_entire_transaction(
    file_sqlite_db: tuple[
        AsyncEngine,
        async_sessionmaker[AsyncSession],
        AsyncEngine,
        async_sessionmaker[AsyncSession],
    ],
) -> None:
    """Real SQLite trigger failure on audit insert rolls back parent create and update atomically."""
    engine_a, factory_a, _, factory_b = file_sqlite_db

    # First create one valid exception so we can also test rollback of an update.
    seed_exc = await create_performance_exception(
        driver_identity=_ALEX,
        shift_date=date(2026, 12, 15),
        category=PerformanceExceptionCategory.TRAINING,
        notes="Initial valid exception",
        auth_context=_MGR_1,
        session_factory=factory_a,
    )
    assert seed_exc.exception_id is not None

    # Install a real DB trigger that aborts any subsequent insert into audit logs.
    async with engine_a.begin() as conn:
        await conn.execute(
            text(
                "CREATE TRIGGER trg_fail_perf_exc_audit "
                "BEFORE INSERT ON performance_exception_audit_logs "
                "BEGIN "
                "  SELECT RAISE(ABORT, 'simulated audit log write failure'); "
                "END;"
            )
        )

    try:
        # 1. Create fails on audit insert -> ZERO orphan row committed in performance_exceptions!
        with pytest.raises(IntegrityError, match="simulated audit log write failure"):
            await create_performance_exception(
                driver_identity=_ALEX,
                shift_date=date(2026, 12, 16),
                category=PerformanceExceptionCategory.VEHICLE_FAILURE,
                notes="Must roll back",
                auth_context=_MGR_1,
                session_factory=factory_a,
            )

        # 2. Update fails on audit insert -> version & notes remain unchanged on second connection!
        with pytest.raises(IntegrityError, match="simulated audit log write failure"):
            await update_performance_exception(
                seed_exc.exception_id,
                expected_version=1,
                notes="Must not persist",
                auth_context=_MGR_2,
                session_factory=factory_a,
            )
    finally:
        async with engine_a.begin() as conn:
            await conn.execute(text("DROP TRIGGER IF EXISTS trg_fail_perf_exc_audit"))

    # Inspect from the SECOND independent DB connection.
    all_excs = await list_performance_exceptions(
        include_inactive=True, auth_context=_MGR_1, session_factory=factory_b
    )
    assert len(all_excs) == 1
    assert all_excs[0].exception_id == seed_exc.exception_id
    assert all_excs[0].version == 1
    assert all_excs[0].notes == "Initial valid exception"

    audits = await get_performance_exception_audit_logs(
        seed_exc.exception_id, auth_context=_MGR_1, session_factory=factory_b
    )
    assert len(audits) == 1
    assert audits[0].action == "create"


@pytest.mark.asyncio
async def test_reclassify_attendance_incident_delegates_without_duplicating_ledgers(
    file_sqlite_db: tuple[
        AsyncEngine,
        async_sessionmaker[AsyncSession],
        AsyncEngine,
        async_sessionmaker[AsyncSession],
    ],
) -> None:
    """Reclassifying call-out/tardiness mutates the single owning ledger row with zero duplicates."""
    _, factory_a, _, factory_b = file_sqlite_db

    # Seed one CallOutRecordORM and one TardinessRecordORM.
    async with factory_a() as db:
        co = CallOutRecordORM(
            week_of="2026-12-07",
            day_idx=2,
            day_label="Wed 9th",
            calendar_date="2026-12-09",
            vehicle="V1",
            shift="Morning",
            driver="Alex",
            vacated_to_open=False,
            is_excused=False,
            incident_category="unexcused_callout",
            notes="Original callout",
        )
        td = TardinessRecordORM(
            week_of="2026-12-07",
            day_idx=3,
            day_label="Thu 10th",
            calendar_date="2026-12-10",
            vehicle="V1",
            shift="Morning",
            driver="Alex",
            is_excused=False,
            incident_category="unexcused_tardy",
            minutes_late=12,
            notes="Original tardy",
        )
        db.add_all([co, td])
        await db.commit()
        co_id = int(co.id)
        td_id = int(td.id)

    # Reclassify call-out -> excused_sick via unified service.
    updated_co = await reclassify_attendance_incident(
        incident_kind="callout",
        record_id=co_id,
        is_excused=True,
        incident_category="excused_sick",
        notice_minutes=90,
        notes="Doctor note verified",
        expected_is_excused=False,
        auth_context=_MGR_1,
        session_factory=factory_a,
    )
    assert updated_co.event_kind == "callout"
    assert updated_co.record_id == co_id
    assert updated_co.is_excused is True
    assert updated_co.incident_category == "excused_sick"
    assert updated_co.notice_minutes == 90

    # Stale expected_is_excused=False from another session is rejected with PerformanceConflictError.
    with pytest.raises(PerformanceConflictError):
        await reclassify_attendance_incident(
            incident_kind="callout",
            record_id=co_id,
            is_excused=True,
            incident_category="excused_pto",
            expected_is_excused=False,
            auth_context=_MGR_2,
            session_factory=factory_b,
        )

    # Reclassify tardiness -> excused_tardy via unified service.
    updated_td = await reclassify_attendance_incident(
        incident_kind="tardiness",
        record_id=td_id,
        is_excused=True,
        incident_category="excused_tardy",
        minutes_late=12,
        notes="Traffic incident verified",
        expected_is_excused=False,
        auth_context=_MGR_2,
        session_factory=factory_a,
    )
    assert updated_td.event_kind == "tardiness"
    assert updated_td.record_id == td_id
    assert updated_td.is_excused is True
    assert updated_td.incident_category == "excused_tardy"
    assert updated_td.minutes_late == 12

    # Stale tardiness reclassification rejected.
    with pytest.raises(PerformanceConflictError):
        await reclassify_attendance_incident(
            incident_kind="tardiness",
            record_id=td_id,
            is_excused=True,
            expected_is_excused=False,
            auth_context=_MGR_1,
            session_factory=factory_b,
        )

    # Verify on the second independent DB connection: ONE call-out row, ONE tardiness row, ZERO exception rows!
    async with factory_b() as db:
        co_count = (
            await db.execute(select(func.count(CallOutRecordORM.id)))
        ).scalar_one()
        td_count = (
            await db.execute(select(func.count(TardinessRecordORM.id)))
        ).scalar_one()
        exc_count = (
            await db.execute(select(func.count(PerformanceExceptionORM.id)))
        ).scalar_one()
        assert co_count == 1
        assert td_count == 1
        assert exc_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_ctx",
    [None, _UNAUTH, _DRV_NO_PIN, _DRV_WITH_PIN],
    ids=[
        "none_with_ambient_manager",
        "unauthenticated",
        "driver_no_pin",
        "driver_with_pin",
    ],
)
async def test_rbac_denies_all_non_managers_even_with_ambient_manager_session(
    bad_ctx: AuthContext | None,
    file_sqlite_db: tuple[
        AsyncEngine,
        async_sessionmaker[AsyncSession],
        AsyncEngine,
        async_sessionmaker[AsyncSession],
    ],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every store and service exception entry point fails closed on None/Unauth/Driver."""
    _, factory_a, _, _ = file_sqlite_db

    # Seed ambient manager in st.session_state to prove None STILL fails closed.
    monkeypatch.setattr(
        st,
        "session_state",
        AttrDict({SESSION_MANAGER_EMAIL_KEY: "fleet.manager@example.com"}),
    )

    seeded = await create_performance_exception(
        driver_identity=_ALEX,
        shift_date=date(2026, 12, 18),
        category=PerformanceExceptionCategory.MANDATORY_MEETING,
        auth_context=_MGR_1,
        session_factory=factory_a,
    )
    assert seeded.exception_id is not None

    # Service-layer denials
    with pytest.raises(AuthorizationError):
        await create_performance_exception(
            driver_identity=_ALEX,
            shift_date=date(2026, 12, 19),
            category=PerformanceExceptionCategory.TRAINING,
            auth_context=bad_ctx,
            session_factory=factory_a,
        )
    with pytest.raises(AuthorizationError):
        await get_performance_exception(
            seeded.exception_id, auth_context=bad_ctx, session_factory=factory_a
        )
    with pytest.raises(AuthorizationError):
        await list_performance_exceptions(
            auth_context=bad_ctx, session_factory=factory_a
        )
    with pytest.raises(AuthorizationError):
        await update_performance_exception(
            seeded.exception_id,
            expected_version=1,
            notes="Denied",
            auth_context=bad_ctx,
            session_factory=factory_a,
        )
    with pytest.raises(AuthorizationError):
        await reclassify_performance_exception(
            seeded.exception_id,
            expected_version=1,
            category=PerformanceExceptionCategory.TRAINING,
            auth_context=bad_ctx,
            session_factory=factory_a,
        )
    with pytest.raises(AuthorizationError):
        await soft_delete_performance_exception(
            seeded.exception_id,
            expected_version=1,
            auth_context=bad_ctx,
            session_factory=factory_a,
        )
    with pytest.raises(AuthorizationError):
        await get_performance_exception_audit_logs(
            seeded.exception_id, auth_context=bad_ctx, session_factory=factory_a
        )
    with pytest.raises(AuthorizationError):
        await reclassify_attendance_incident(
            incident_kind="callout",
            record_id=1,
            is_excused=True,
            auth_context=bad_ctx,
            session_factory=factory_a,
        )

    # Store-layer direct denials
    async with factory_a() as db:
        with pytest.raises(AuthorizationError):
            await create_performance_exception_in_session(
                db,
                driver_identity=_ALEX,
                shift_date=date(2026, 12, 19),
                category=PerformanceExceptionCategory.TRAINING,
                auth_context=bad_ctx,
            )
        with pytest.raises(AuthorizationError):
            await get_performance_exception_in_session(
                db, seeded.exception_id, auth_context=bad_ctx
            )
        with pytest.raises(AuthorizationError):
            await list_performance_exceptions_in_session(db, auth_context=bad_ctx)
        with pytest.raises(AuthorizationError):
            await list_exception_audit_logs_in_session(
                db, seeded.exception_id, auth_context=bad_ctx
            )
        with pytest.raises(AuthorizationError):
            await update_performance_exception_in_session(
                db, seeded.exception_id, expected_version=1, auth_context=bad_ctx
            )
        with pytest.raises(AuthorizationError):
            await soft_delete_performance_exception_in_session(
                db, seeded.exception_id, expected_version=1, auth_context=bad_ctx
            )
        with pytest.raises(AuthorizationError):
            await append_exception_audit_log_in_session(
                db,
                exception_id=seeded.exception_id,
                action="update",
                before_payload=None,
                after_payload={"v": 2},
                auth_context=bad_ctx,
            )

    # Verify zero mutations occurred
    still_intact = await get_performance_exception(
        seeded.exception_id, auth_context=_MGR_1, session_factory=factory_a
    )
    assert still_intact is not None
    assert still_intact.version == 1
    assert still_intact.is_active is True
    async with factory_a() as db:
        audit_cnt = (
            await db.execute(select(func.count(PerformanceExceptionAuditLogORM.id)))
        ).scalar_one()
        assert audit_cnt == 1


@pytest.mark.asyncio
async def test_relink_moves_one_exception_to_one_same_day_shift(
    file_sqlite_db: tuple[
        AsyncEngine,
        async_sessionmaker[AsyncSession],
        AsyncEngine,
        async_sessionmaker[AsyncSession],
    ],
) -> None:
    _, writer, _, reader = file_sqlite_db
    day = date(2026, 12, 11)
    shifts: list[SamsaraShiftRecordDTO] = []
    async with writer() as db:
        batch = SamsaraImportBatchORM(
            status="committed",
            window_start_date=day,
            window_end_date=day,
            content_set_digest="relink-same-day",
            preview_digest="reviewed-relink",
            actor="fleet.manager@example.com",
            committed_at=datetime(2026, 12, 12, 12, tzinfo=UTC),
        )
        db.add(batch)
        await db.flush()
        for index, seconds in enumerate((7200, 3600), 1):
            key = f"alex|{day.isoformat()}|{index}"
            row = SamsaraShiftRecordORM(
                canonical_driver_key=_ALEX.canonical_key,
                shift_date=day,
                driving_seconds=seconds,
                natural_shift_key=key,
                source_import_batch_id=batch.id,
                last_updated_batch_id=batch.id,
            )
            db.add(row)
            await db.flush()
            shifts.append(
                SamsaraShiftRecordDTO(
                    driver_identity=_ALEX,
                    shift_date=day,
                    driving_seconds=seconds,
                    break_seconds=0,
                    speeding_seconds=0,
                    natural_shift_key=key,
                    shift_record_id=row.id,
                )
            )
        await db.commit()

    first, second = shifts
    exc = await create_performance_exception(
        driver_identity=_ALEX,
        shift_date=day,
        category=PerformanceExceptionCategory.VEHICLE_FAILURE,
        linked_shift_record_id=first.shift_record_id,
        auth_context=_MGR_1,
        session_factory=writer,
    )
    assert exc.exception_id is not None
    assert exc.linked_logical_shift_key == first.natural_shift_key
    updated = await update_performance_exception(
        exc.exception_id,
        expected_version=exc.version,
        linked_shift_record_id=second.shift_record_id,
        auth_context=_MGR_1,
        session_factory=writer,
    )
    assert updated.version == 2
    assert updated.linked_shift_record_id == second.shift_record_id
    assert updated.linked_logical_shift_key == second.natural_shift_key

    reopened = await get_performance_exception(
        exc.exception_id, auth_context=_MGR_1, session_factory=reader
    )
    assert reopened is not None
    assert reopened.version == 2
    assert reopened.linked_shift_record_id == second.shift_record_id
    result = reduce_productivity(shifts, [reopened])
    assert result.adjusted_eligible_drive_n == 1
    assert result.adjusted_avg_driving_seconds == first.driving_seconds
    assert reopened.linked_logical_shift_key == second.natural_shift_key

    audits = await get_performance_exception_audit_logs(
        exc.exception_id, auth_context=_MGR_1, session_factory=reader
    )
    assert [audit.action for audit in audits] == ["create", "update"]
    assert audits[1].before_payload is not None
    assert audits[1].after_payload is not None
    assert audits[1].before_payload["version"] == 1
    assert audits[1].before_payload["samsara_shift_record_id"] == first.shift_record_id
    assert audits[1].before_payload["logical_shift_key"] == first.natural_shift_key
    assert audits[1].after_payload["version"] == 2
    assert audits[1].after_payload["samsara_shift_record_id"] == second.shift_record_id
    assert audits[1].after_payload["logical_shift_key"] == second.natural_shift_key

    with pytest.raises(PerformanceConflictError, match="Stale version"):
        await update_performance_exception(
            exc.exception_id,
            expected_version=exc.version,
            linked_shift_record_id=first.shift_record_id,
            auth_context=_MGR_2,
            session_factory=writer,
        )

    still_reopened = await get_performance_exception(
        exc.exception_id, auth_context=_MGR_1, session_factory=reader
    )
    assert still_reopened is not None
    assert still_reopened.version == 2
    assert still_reopened.linked_shift_record_id == second.shift_record_id
    assert still_reopened.linked_logical_shift_key == second.natural_shift_key
    audits_after_stale = await get_performance_exception_audit_logs(
        exc.exception_id, auth_context=_MGR_1, session_factory=reader
    )
    assert len(audits_after_stale) == 2


@pytest.mark.asyncio
async def test_shift_link_rejects_conflicting_identities_atomically_on_create_and_update(
    file_sqlite_db: tuple[
        AsyncEngine,
        async_sessionmaker[AsyncSession],
        AsyncEngine,
        async_sessionmaker[AsyncSession],
    ],
) -> None:
    """Rejects contradictory (id, natural_shift_key), wrong driver, missing parent, and stale version."""
    _, writer, _, reader = file_sqlite_db
    day = date(2026, 12, 13)
    k1, k2 = "alex|2026-12-13|1", "alex|2026-12-13|2"
    sam = CanonicalDriverIdentity.for_scheduler("Sam")

    async with writer() as db:
        db.add(
            DriverProfileORM(
                name="Sam",
                shift_type="Morning",
                min_wkly=3,
                max_wkly=5,
                hard_min_wkly=2,
            )
        )
        batch = SamsaraImportBatchORM(
            status="committed",
            window_start_date=day,
            window_end_date=day,
            content_set_digest="r02-explicit-links",
            preview_digest="r02-preview",
            actor="fleet.manager@example.com",
            committed_at=datetime(2026, 12, 14, 12, tzinfo=UTC),
        )
        db.add(batch)
        await db.flush()
        shifts = [
            SamsaraShiftRecordORM(
                canonical_driver_key=drv,
                shift_date=day,
                driving_seconds=secs,
                natural_shift_key=nk,
                source_import_batch_id=batch.id,
                last_updated_batch_id=batch.id,
            )
            for drv, secs, nk in (
                (_ALEX.canonical_key, 7200, k1),
                (_ALEX.canonical_key, 3600, k2),
                (sam.canonical_key, 5400, "sam|2026-12-13|1"),
            )
        ]
        db.add_all(shifts)
        await db.commit()
        a_id, b_id, sam_id = (int(s.id) for s in shifts)

    async def _create(
        sid: int | None = None, skey: str | None = None, notes: str | None = None
    ) -> PerformanceExceptionDTO:
        return await create_performance_exception(
            driver_identity=_ALEX,
            shift_date=day,
            category=PerformanceExceptionCategory.VEHICLE_FAILURE,
            linked_shift_record_id=sid,
            linked_logical_shift_key=skey,
            notes=notes,
            auth_context=_MGR_1,
            session_factory=writer,
        )

    # 1. Create rejections: conflicting pair, blank explicit key, wrong driver, missing shift.
    for sid, skey, exc_cls, msg in (
        (a_id, k2, ValueError, "Conflicting shift link"),
        (a_id, "   ", ValueError, "Conflicting shift link"),
        (sam_id, None, ValueError, "belongs to"),
        (999999, None, PerformanceNotFoundError, "not found"),
    ):
        with pytest.raises(exc_cls, match=msg):
            await _create(sid, skey)

    async with reader() as db:
        exc_cnt = (
            await db.execute(select(func.count(PerformanceExceptionORM.id)))
        ).scalar_one()
        aud_cnt = (
            await db.execute(select(func.count(PerformanceExceptionAuditLogORM.id)))
        ).scalar_one()
        assert exc_cnt == 0 and aud_cnt == 0

    # 2. Consistent explicit pair succeeds on create.
    created = await _create(a_id, k1, notes="Initial")
    assert created.exception_id is not None
    exc_id = created.exception_id

    async def _upd(eid: int, ver: int, **kw: object) -> PerformanceExceptionDTO:
        return await update_performance_exception(
            eid,
            expected_version=ver,
            auth_context=_MGR_1,
            session_factory=writer,
            **kw,  # type: ignore[arg-type]
        )

    # 3. Update rejections (paired with notes edit to verify atomic rollback).
    upd_cases: list[tuple[dict[str, object], type[Exception], str]] = [
        (
            {"linked_shift_record_id": b_id, "linked_logical_shift_key": k1},
            ValueError,
            "Conflicting shift link",
        ),
        (
            {"linked_shift_record_id": b_id, "linked_logical_shift_key": None},
            ValueError,
            "Conflicting shift link",
        ),
        ({"linked_logical_shift_key": k2}, ValueError, "Conflicting shift link"),
        ({"linked_logical_shift_key": None}, ValueError, "Conflicting shift link"),
        ({"linked_shift_record_id": sam_id}, ValueError, "belongs to"),
        ({"linked_shift_record_id": 999999}, PerformanceNotFoundError, "not found"),
    ]
    for upd_kw, exc_cls, msg in upd_cases:
        with pytest.raises(exc_cls, match=msg):
            await _upd(exc_id, 1, notes="Must roll back", **upd_kw)

    with pytest.raises(PerformanceNotFoundError):
        await _upd(999999, 1, linked_shift_record_id=b_id)

    # Direct in-session rejection leaves ORM row unmutated before rollback.
    async with writer() as db:
        with pytest.raises(ValueError, match="Conflicting shift link"):
            await update_performance_exception_in_session(
                db,
                exc_id,
                expected_version=1,
                notes="Dirty",
                linked_logical_shift_key=k2,
                auth_context=_MGR_1,
            )
        in_mem = await db.get(PerformanceExceptionORM, exc_id)
        assert (
            in_mem is not None
            and in_mem.notes == "Initial"
            and in_mem.logical_shift_key == k1
        )
        await db.rollback()

    unchanged = await get_performance_exception(
        exc_id, auth_context=_MGR_2, session_factory=reader
    )
    assert (
        unchanged is not None
        and unchanged.version == 1
        and unchanged.notes == "Initial"
    )
    assert (
        unchanged.linked_shift_record_id == a_id
        and unchanged.linked_logical_shift_key == k1
    )
    assert (
        len(
            await get_performance_exception_audit_logs(
                exc_id, auth_context=_MGR_2, session_factory=reader
            )
        )
        == 1
    )

    # 4. Consistent explicit pair succeeds (v1 -> v2); stale v1 rejected.
    v2 = await _upd(exc_id, 1, linked_shift_record_id=b_id, linked_logical_shift_key=k2)
    assert (
        v2.version == 2
        and v2.linked_shift_record_id == b_id
        and v2.linked_logical_shift_key == k2
    )
    with pytest.raises(PerformanceConflictError, match="Stale version"):
        await _upd(exc_id, 1, linked_shift_record_id=a_id, linked_logical_shift_key=k1)

    # 5. Unlink retains key; re-link + shift deletion (ON DELETE SET NULL) preserves key-only survival.
    unlinked = await _upd(exc_id, 2, linked_shift_record_id=None)
    assert (
        unlinked.linked_shift_record_id is None
        and unlinked.linked_logical_shift_key == k2
    )
    relinked = await _upd(exc_id, 3, linked_shift_record_id=b_id)
    assert relinked.linked_shift_record_id == b_id

    async with writer() as db:
        row_b = await db.get(SamsaraShiftRecordORM, b_id)
        assert row_b is not None
        await db.delete(row_b)
        await db.commit()

    surviving = await get_performance_exception(
        exc_id, auth_context=_MGR_1, session_factory=reader
    )
    assert surviving is not None and surviving.linked_shift_record_id is None
    assert surviving.linked_logical_shift_key == k2
    edited = await _upd(exc_id, surviving.version, notes="Key-only retained")
    assert (
        edited.linked_shift_record_id is None and edited.linked_logical_shift_key == k2
    )


@pytest.mark.asyncio
async def test_reclassify_attendance_incident_by_natural_key_both_types_on_second_session(
    file_sqlite_db: tuple[
        AsyncEngine,
        async_sessionmaker[AsyncSession],
        AsyncEngine,
        async_sessionmaker[AsyncSession],
    ],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Proves natural-key (`record_id=None`) callout & tardiness reclassification without duplicates."""
    _, writer, _, reader = file_sqlite_db

    # Seed one existing CallOutRecordORM and one existing TardinessRecordORM.
    async with writer() as db:
        co = CallOutRecordORM(
            week_of="2026-12-07",
            day_idx=2,
            day_label="Wed 9th",
            calendar_date="2026-12-09",
            vehicle="V1",
            shift="Morning",
            driver="Alex",
            vacated_to_open=False,
            is_excused=False,
            incident_category="unexcused_callout",
            notes="Original natural-key callout",
        )
        td = TardinessRecordORM(
            week_of="2026-12-07",
            day_idx=4,
            day_label="Fri 11th",
            calendar_date="2026-12-11",
            vehicle="V1",
            shift="Morning",
            driver="Alex",
            is_excused=False,
            incident_category="unexcused_tardy",
            minutes_late=14,
            notes="Original natural-key tardy",
        )
        db.add_all([co, td])
        await db.commit()
        co_id, td_id = int(co.id), int(td.id)

    # 1. Existing call-out reclassified by natural key (`record_id=None`, case-insensitive driver).
    sched_co = datetime(2026, 12, 9, 14, 0, tzinfo=UTC)
    canc_co = datetime(2026, 12, 9, 12, 30, tzinfo=UTC)
    updated_co = await reclassify_attendance_incident(
        incident_kind="callout",
        record_id=None,
        is_excused=True,
        incident_category="excused_sick",
        scheduled_start_time=sched_co,
        cancelled_at=canc_co,
        notice_minutes=90,
        notes="Natural-key sick note",
        calendar_date="2026-12-09",
        driver_name="alex",
        vehicle_id="V1",
        shift_key="Morning",
        expected_is_excused=False,
        auth_context=_MGR_1,
        session_factory=writer,
    )
    assert updated_co.event_kind == "callout"
    assert updated_co.record_id == co_id
    assert updated_co.is_excused is True
    assert updated_co.incident_category == "excused_sick"
    assert updated_co.scheduled_start_utc == sched_co
    assert updated_co.cancelled_at_utc == canc_co
    assert updated_co.notice_minutes == 90
    assert updated_co.notes == "Natural-key sick note"

    # Stale expected_is_excused=False on second session raises PerformanceConflictError without mutation.
    with pytest.raises(PerformanceConflictError):
        await reclassify_attendance_incident(
            incident_kind="callout",
            record_id=None,
            is_excused=True,
            incident_category="excused_pto",
            notes="Must not overwrite",
            calendar_date="2026-12-09",
            driver_name="Alex",
            vehicle_id="V1",
            shift_key="Morning",
            expected_is_excused=False,
            auth_context=_MGR_2,
            session_factory=reader,
        )

    # 2. Grid-only call-out materialized once by natural key (`record_id=None`), then updated in-place.
    mat_co = await reclassify_attendance_incident(
        incident_kind="callout",
        record_id=None,
        is_excused=True,
        incident_category="excused_pto",
        notes="Grid-only materialized",
        calendar_date="2026-12-10",
        driver_name="Alex",
        vehicle_id="V2",
        shift_key="Afternoon",
        week_of="2026-12-07",
        day_idx=3,
        day_label="Thu 10th",
        expected_is_excused=False,
        auth_context=_MGR_1,
        session_factory=writer,
    )
    assert mat_co.record_id is not None
    assert mat_co.record_id != co_id
    assert mat_co.is_excused is True
    assert mat_co.incident_category == "excused_pto"

    # Stale conflict on materialized row from second session rejected.
    with pytest.raises(PerformanceConflictError):
        await reclassify_attendance_incident(
            incident_kind="callout",
            record_id=None,
            is_excused=False,
            incident_category="unexcused_callout",
            calendar_date="2026-12-10",
            driver_name="Alex",
            vehicle_id="V2",
            shift_key="Afternoon",
            expected_is_excused=False,
            auth_context=_MGR_2,
            session_factory=reader,
        )

    # Valid follow-up reclassification updates that SAME single materialized row (no duplicate).
    reupdated_mat = await reclassify_attendance_incident(
        incident_kind="callout",
        record_id=None,
        is_excused=False,
        incident_category="unexcused_callout",
        notes="Reclassified unexcused",
        calendar_date="2026-12-10",
        driver_name="alex",
        vehicle_id="V2",
        shift_key="Afternoon",
        expected_is_excused=True,
        auth_context=_MGR_2,
        session_factory=reader,
    )
    assert reupdated_mat.record_id == mat_co.record_id
    assert reupdated_mat.is_excused is False
    assert reupdated_mat.incident_category == "unexcused_callout"

    # 3. Existing tardiness reclassified by natural key (`record_id=None`, case-insensitive driver).
    sched_td = datetime(2026, 12, 11, 14, 0, tzinfo=UTC)
    arr_td = datetime(2026, 12, 11, 14, 14, tzinfo=UTC)
    updated_td = await reclassify_attendance_incident(
        incident_kind="tardiness",
        record_id=None,
        is_excused=True,
        incident_category="excused_tardy",
        scheduled_start_time=sched_td,
        actual_arrival_time=arr_td,
        minutes_late=14,
        notes="Highway accident verified",
        calendar_date="2026-12-11",
        driver_name="ALEX",
        vehicle_id="V1",
        shift_key="Morning",
        expected_is_excused=False,
        auth_context=_MGR_1,
        session_factory=writer,
    )
    assert updated_td.event_kind == "tardiness"
    assert updated_td.record_id == td_id
    assert updated_td.is_excused is True
    assert updated_td.incident_category == "excused_tardy"
    assert updated_td.scheduled_start_utc == sched_td
    assert updated_td.actual_arrival_utc == arr_td
    assert updated_td.minutes_late == 14
    assert updated_td.notes == "Highway accident verified"

    # Stale expected_is_excused=False on second session raises PerformanceConflictError without mutation.
    with pytest.raises(PerformanceConflictError):
        await reclassify_attendance_incident(
            incident_kind="tardiness",
            record_id=None,
            is_excused=False,
            incident_category="unexcused_tardy",
            notes="Must not overwrite tardy",
            calendar_date="2026-12-11",
            driver_name="Alex",
            vehicle_id="V1",
            shift_key="Morning",
            expected_is_excused=False,
            auth_context=_MGR_2,
            session_factory=reader,
        )

    # Missing natural-key tardiness row raises PerformanceNotFoundError.
    with pytest.raises(PerformanceNotFoundError):
        await reclassify_attendance_incident(
            incident_kind="tardiness",
            record_id=None,
            is_excused=True,
            calendar_date="2026-12-25",
            driver_name="Alex",
            vehicle_id="V1",
            shift_key="Morning",
            auth_context=_MGR_1,
            session_factory=writer,
        )

    # 4. RBAC fail-closed on natural-key path even with ambient manager in st.session_state.
    monkeypatch.setattr(
        st,
        "session_state",
        AttrDict({SESSION_MANAGER_EMAIL_KEY: "fleet.manager@example.com"}),
    )
    for bad_ctx in (None, _UNAUTH, _DRV_NO_PIN, _DRV_WITH_PIN):
        with pytest.raises(AuthorizationError):
            await reclassify_attendance_incident(
                incident_kind="callout",
                record_id=None,
                is_excused=False,
                calendar_date="2026-12-09",
                driver_name="Alex",
                vehicle_id="V1",
                shift_key="Morning",
                auth_context=bad_ctx,
                session_factory=writer,
            )
        with pytest.raises(AuthorizationError):
            await reclassify_attendance_incident(
                incident_kind="tardiness",
                record_id=None,
                is_excused=False,
                calendar_date="2026-12-11",
                driver_name="Alex",
                vehicle_id="V1",
                shift_key="Morning",
                auth_context=bad_ctx,
                session_factory=writer,
            )

    # 5. Reopen on second independent connection: single owning ledger row per incident, zero exceptions!
    async with reader() as db:
        co_rows = (
            (await db.execute(select(CallOutRecordORM).order_by(CallOutRecordORM.id)))
            .scalars()
            .all()
        )
        td_rows = (
            (
                await db.execute(
                    select(TardinessRecordORM).order_by(TardinessRecordORM.id)
                )
            )
            .scalars()
            .all()
        )
        exc_count = (
            await db.execute(select(func.count(PerformanceExceptionORM.id)))
        ).scalar_one()

    assert len(co_rows) == 2
    assert co_rows[0].id == co_id
    assert co_rows[0].is_excused is True
    assert co_rows[0].incident_category == "excused_sick"
    assert co_rows[0].notes == "Natural-key sick note"
    assert co_rows[1].id == mat_co.record_id
    assert co_rows[1].is_excused is False
    assert co_rows[1].incident_category == "unexcused_callout"
    assert co_rows[1].notes == "Reclassified unexcused"

    assert len(td_rows) == 1
    assert td_rows[0].id == td_id
    assert td_rows[0].is_excused is True
    assert td_rows[0].incident_category == "excused_tardy"
    assert td_rows[0].notes == "Highway accident verified"

    assert exc_count == 0


@pytest.mark.asyncio
async def test_performance_store_uses_canonical_format_manager_actor_and_preserves_history(
    file_sqlite_db: tuple[
        AsyncEngine,
        async_sessionmaker[AsyncSession],
        AsyncEngine,
        async_sessionmaker[AsyncSession],
    ],
) -> None:
    """R04: `performance_store` imports `src.auth.format_manager_actor` directly and matches `ranking_store` actor history."""
    source = (REPO_ROOT / "src" / "performance_store.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    defined_funcs = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    auth_imports = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "src.auth"
        for alias in node.names
    }
    assert "_actor_from_ctx" not in defined_funcs
    assert "format_manager_actor" in auth_imports

    _, writer, _, reader = file_sqlite_db
    padded_ctx = AuthContext(role="manager", manager_email="  Lead.One@Example.com  ")
    blank_ctx = AuthContext(role="manager", manager_email="   \n  ")
    overlong_email = f"{'p' * 140}@example.com"
    long_ctx = AuthContext.manager(overlong_email)
    expected_long = format_manager_actor(long_ctx)
    assert len(expected_long) == 128

    created = await create_performance_exception(
        driver_identity=_ALEX,
        shift_date=date(2026, 12, 18),
        category=PerformanceExceptionCategory.VEHICLE_FAILURE,
        notes="Padded actor create",
        auth_context=padded_ctx,
        session_factory=writer,
    )
    assert created.exception_id is not None
    assert created.created_by == "Lead.One@Example.com"
    assert created.updated_by == "Lead.One@Example.com"

    updated = await update_performance_exception(
        created.exception_id,
        expected_version=1,
        notes="Blank actor fallback update",
        auth_context=blank_ctx,
        session_factory=writer,
    )
    assert updated.created_by == "Lead.One@Example.com"
    assert updated.updated_by == "manager"

    deleted = await soft_delete_performance_exception(
        created.exception_id,
        expected_version=2,
        notes="Truncated actor soft delete",
        auth_context=long_ctx,
        session_factory=writer,
    )
    assert deleted.created_by == "Lead.One@Example.com"
    assert deleted.updated_by == expected_long

    # Policy seed in performance_store records the exact same canonical bounded actor as ranking_store
    async with writer() as db:
        await get_performance_policy_in_session(
            db, auth_context=long_ctx, seed_defaults=True
        )
        await db.commit()

    # Reopen on second independent connection and verify full actor history
    reopened = await get_performance_exception(
        created.exception_id, auth_context=_MGR_1, session_factory=reader
    )
    assert reopened is not None
    assert reopened.created_by == "Lead.One@Example.com"
    assert reopened.updated_by == expected_long

    audits = await get_performance_exception_audit_logs(
        created.exception_id, auth_context=_MGR_1, session_factory=reader
    )
    assert [(a.action, a.actor) for a in audits] == [
        ("create", "Lead.One@Example.com"),
        ("update", "manager"),
        ("soft_delete", expected_long),
    ]

    async with reader() as db:
        policy_row = await db.get(RankingPolicyConfigORM, 1)
        assert policy_row is not None
        assert policy_row.updated_by == expected_long


@pytest.mark.asyncio
async def test_performance_store_reuses_attendance_time_for_utc_normalization_and_reads(
    file_sqlite_db: tuple[
        AsyncEngine,
        async_sessionmaker[AsyncSession],
        AsyncEngine,
        async_sessionmaker[AsyncSession],
    ],
) -> None:
    """R05: `performance_store` delegates UTC normalization & SQLite read coercion to `src.attendance_time`."""
    source = (REPO_ROOT / "src" / "performance_store.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    defined_funcs = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    imported_from_time = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "src.attendance_time"
        for alias in node.names
    }
    assert "_coerce_db_utc_datetime" not in defined_funcs
    assert "_normalize_aware_utc_datetime" not in defined_funcs
    assert {"coerce_db_utc_datetime", "normalize_aware_utc_datetime"}.issubset(
        imported_from_time
    )

    _, writer, _, reader = file_sqlite_db
    pacific_offset = timezone(timedelta(hours=-8))
    cet_offset = timezone(timedelta(hours=2))

    # Naive occurred_at_utc rejected before write
    with pytest.raises(ValueError, match="occurred_at_utc.*timezone-aware"):
        await create_performance_exception(
            driver_identity=_ALEX,
            shift_date=date(2026, 12, 19),
            category=PerformanceExceptionCategory.VEHICLE_FAILURE,
            occurred_at_utc=datetime(2026, 12, 19, 15, 45),
            auth_context=_MGR_1,
            session_factory=writer,
        )

    # Aware negative offset normalized to UTC and coerced back as UTC from SQLite
    aware_create = datetime(2026, 12, 19, 7, 45, tzinfo=pacific_offset)
    expected_create_utc = normalize_aware_utc_datetime(aware_create, "occurred_at_utc")
    assert expected_create_utc == datetime(2026, 12, 19, 15, 45, tzinfo=UTC)

    created = await create_performance_exception(
        driver_identity=_ALEX,
        shift_date=date(2026, 12, 19),
        category=PerformanceExceptionCategory.VEHICLE_FAILURE,
        occurred_at_utc=aware_create,
        auth_context=_MGR_1,
        session_factory=writer,
    )
    assert created.exception_id is not None
    assert created.occurred_at_utc == expected_create_utc

    reopened = await get_performance_exception(
        created.exception_id, auth_context=_MGR_1, session_factory=reader
    )
    assert reopened is not None
    assert reopened.occurred_at_utc == expected_create_utc
    assert (
        reopened.occurred_at_utc is not None and reopened.occurred_at_utc.tzinfo is UTC
    )
    assert reopened.created_at_utc is not None and reopened.created_at_utc.tzinfo is UTC

    # Update rejects naive datetime and normalizes aware positive offset -> UTC; null clears cleanly
    with pytest.raises(ValueError, match="occurred_at_utc.*timezone-aware"):
        await update_performance_exception(
            created.exception_id,
            expected_version=1,
            occurred_at_utc=datetime(2026, 12, 19, 18, 0),
            auth_context=_MGR_1,
            session_factory=writer,
        )

    aware_update = datetime(2026, 12, 19, 20, 15, tzinfo=cet_offset)
    expected_update_utc = coerce_db_utc_datetime(aware_update)
    assert expected_update_utc == datetime(2026, 12, 19, 18, 15, tzinfo=UTC)

    updated = await update_performance_exception(
        created.exception_id,
        expected_version=1,
        occurred_at_utc=aware_update,
        auth_context=_MGR_1,
        session_factory=writer,
    )
    assert updated.occurred_at_utc == expected_update_utc

    cleared = await update_performance_exception(
        created.exception_id,
        expected_version=2,
        occurred_at_utc=None,
        auth_context=_MGR_1,
        session_factory=writer,
    )
    assert cleared.occurred_at_utc is None


@pytest.mark.asyncio
async def test_future_date_tardiness_exception_rejected_before_db_write(
    file_sqlite_db: tuple[
        AsyncEngine,
        async_sessionmaker[AsyncSession],
        AsyncEngine,
        async_sessionmaker[AsyncSession],
    ],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 2b: Future-dated TARDINESS exceptions raise ValueError with zero DB rows inserted."""
    _, writer, _, reader = file_sqlite_db
    ref_today = date(2026, 12, 25)
    future_date = date(2026, 12, 26)
    past_date = date(2026, 12, 24)

    async def _count_rows() -> tuple[int, int]:
        async with reader() as db:
            exc_cnt = int(
                (
                    await db.execute(select(func.count(PerformanceExceptionORM.id)))
                ).scalar_one()
            )
            audit_cnt = int(
                (
                    await db.execute(
                        select(func.count(PerformanceExceptionAuditLogORM.id))
                    )
                ).scalar_one()
            )
            return exc_cnt, audit_cnt

    # 1. Fail-closed auth still runs before validation/DB work
    with pytest.raises(AuthorizationError):
        await create_performance_exception(
            driver_identity=_ALEX,
            shift_date=future_date,
            category=PerformanceExceptionCategory.TARDINESS,
            today=ref_today,
            auth_context=_UNAUTH,
            session_factory=writer,
        )

    # 2. Service path rejects future TARDINESS with explicit `today`
    with pytest.raises(ValueError, match="future"):
        await create_performance_exception(
            driver_identity=_ALEX,
            shift_date=future_date,
            category=PerformanceExceptionCategory.TARDINESS,
            notes="Should be blocked",
            today=ref_today,
            auth_context=_MGR_1,
            session_factory=writer,
        )

    # 3. Direct store session path also rejects future TARDINESS before DB write
    async with writer() as db:
        with pytest.raises(ValueError, match="future"):
            await create_performance_exception_in_session(
                db,
                driver_identity=_ALEX,
                shift_date=future_date,
                category=PerformanceExceptionCategory.TARDINESS,
                today=ref_today,
                auth_context=_MGR_1,
            )

    # 4. Default `today=None` resolves via `get_hub_today()`
    monkeypatch.setattr("src.performance_store.get_hub_today", lambda: ref_today)
    with pytest.raises(ValueError, match="future"):
        await create_performance_exception(
            driver_identity=_ALEX,
            shift_date=future_date,
            category=PerformanceExceptionCategory.TARDINESS,
            auth_context=_MGR_1,
            session_factory=writer,
        )

    assert await _count_rows() == (0, 0)

    # 5. Same-day and past TARDINESS succeed
    same_day = await create_performance_exception(
        driver_identity=_ALEX,
        shift_date=ref_today,
        category=PerformanceExceptionCategory.TARDINESS,
        notes="Same-day tardy",
        today=ref_today,
        auth_context=_MGR_1,
        session_factory=writer,
    )
    past_day = await create_performance_exception(
        driver_identity=_ALEX,
        shift_date=past_date,
        category=PerformanceExceptionCategory.TARDINESS,
        notes="Past tardy",
        today=ref_today,
        auth_context=_MGR_1,
        session_factory=writer,
    )
    assert same_day.shift_date == ref_today
    assert same_day.category is PerformanceExceptionCategory.TARDINESS
    assert past_day.shift_date == past_date
    assert past_day.category is PerformanceExceptionCategory.TARDINESS

    # 6. Future non-tardiness categories (ABSENCE, OTHER, VEHICLE_FAILURE) succeed
    future_absence = await create_performance_exception(
        driver_identity=_ALEX,
        shift_date=future_date,
        category=PerformanceExceptionCategory.ABSENCE,
        notes="Planned future absence",
        today=ref_today,
        auth_context=_MGR_1,
        session_factory=writer,
    )
    future_other = await create_performance_exception(
        driver_identity=_ALEX,
        shift_date=future_date,
        category=PerformanceExceptionCategory.OTHER,
        custom_reason="Scheduled medical clearance",
        today=ref_today,
        auth_context=_MGR_1,
        session_factory=writer,
    )
    assert future_absence.exception_id is not None
    assert future_absence.shift_date == future_date
    assert future_absence.category is PerformanceExceptionCategory.ABSENCE
    assert future_other.shift_date == future_date
    assert future_other.category is PerformanceExceptionCategory.OTHER

    # 7. Update / reclassify cannot turn a future-dated exception into TARDINESS
    with pytest.raises(ValueError, match="future"):
        await update_performance_exception(
            future_absence.exception_id,
            expected_version=1,
            category=PerformanceExceptionCategory.TARDINESS,
            today=ref_today,
            auth_context=_MGR_1,
            session_factory=writer,
        )
    with pytest.raises(ValueError, match="future"):
        await reclassify_performance_exception(
            future_absence.exception_id,
            expected_version=1,
            category=PerformanceExceptionCategory.TARDINESS,
            today=ref_today,
            auth_context=_MGR_1,
            session_factory=writer,
        )

    reopened = await get_performance_exception(
        future_absence.exception_id, auth_context=_MGR_2, session_factory=reader
    )
    assert reopened is not None
    assert reopened.category is PerformanceExceptionCategory.ABSENCE
    assert reopened.version == 1
    audits = await get_performance_exception_audit_logs(
        future_absence.exception_id, auth_context=_MGR_2, session_factory=reader
    )
    assert [a.action for a in audits] == ["create"]
    assert await _count_rows() == (4, 4)
