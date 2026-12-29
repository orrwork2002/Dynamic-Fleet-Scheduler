"""Async SQLite integration, atomicity, immutability, and RBAC tests for Task 18."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import AsyncGenerator
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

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

import src.performance_service as perf_service_mod
import src.performance_store as perf_store_mod
from src.auth import SESSION_MANAGER_EMAIL_KEY, AuthContext, AuthorizationError
from src.database import (
    Base,
    DriverCoachingRecordORM,
    DriverProfileORM,
    PerformanceArchivedDriverORM,
    PerformanceReviewSnapshotORM,
    RankingPolicyConfigORM,
    SamsaraImportBatchORM,
    SamsaraShiftRecordORM,
    SystemConstraintParamsORM,
)
from src.performance_models import (
    CanonicalDriverIdentity,
    CoachingStatus,
    DateWindow,
    PerformanceExceptionCategory,
)
from src.performance_service import (
    PerformanceConflictError,
    PerformanceNotFoundError,
    create_coaching_record,
    create_performance_exception,
    get_coaching_record,
    get_performance_review_snapshot,
    list_coaching_records,
    list_performance_review_snapshots,
    load_driver_scorecard,
    save_performance_review_snapshot,
    update_coaching_record,
)
from src.performance_store import (
    create_coaching_record_in_session,
    create_review_snapshot_in_session,
    get_coaching_record_in_session,
    get_review_snapshot_in_session,
    list_coaching_records_in_session,
    list_review_snapshots_in_session,
    load_performance_data_bundle_in_session,
    update_coaching_record_in_session,
)
from tests.conftest import AttrDict

_MGR_1 = AuthContext.manager("fleet.manager@example.com")
_MGR_2 = AuthContext.manager("dispatch.lead@example.com")
_UNAUTH = AuthContext.unauthenticated()
_DRV_NO_PIN = AuthContext.driver(passcode_version=1)
_DRV_PIN = AuthContext.driver(
    passcode_version=1,
    driver_name="Alex",
    driver_pin_verified=True,
    driver_pin_version=1,
)
_ALEX = CanonicalDriverIdentity.for_scheduler("Alex")
_WINDOW = DateWindow(date(2026, 12, 9), date(2026, 12, 22))


def _enable_sqlite_fks(engine: AsyncEngine) -> None:
    @event.listens_for(engine.sync_engine, "connect")
    def _on_connect(dbapi_connection: Any, _conn_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


@pytest_asyncio.fixture
async def dual_conn_db(
    tmp_path: Path,
) -> AsyncGenerator[
    tuple[
        AsyncEngine,
        async_sessionmaker[AsyncSession],
        AsyncEngine,
        async_sessionmaker[AsyncSession],
        int,
        int,
    ],
    None,
]:
    """Provides two independent engines/factories over one SQLite file seeded with Alex's shifts."""
    db_file = tmp_path / "perf_reviews_test.db"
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

    async with factory_a() as db:
        db.add(SystemConstraintParamsORM(id=1))
        db.add(
            DriverProfileORM(
                name="Alex",
                shift_type="Morning",
                min_wkly=3,
                max_wkly=5,
                hard_min_wkly=2,
            )
        )
        db.add(RankingPolicyConfigORM(id=1, driving_target_minutes=390))
        batch = SamsaraImportBatchORM(
            status="committed",
            window_start_date=_WINDOW.start_date,
            window_end_date=_WINDOW.end_date,
            source_basenames_json=["shifts.csv"],
            file_sha256_hashes_json={"shifts.csv": "sha-rev"},
            content_set_digest="digest-rev-1",
            preview_digest="preview-rev-1",
            inserted_shift_count=2,
            actor="fleet.manager@example.com",
            committed_at=datetime(2026, 12, 23, 18, 0, tzinfo=UTC),
        )
        db.add(batch)
        await db.flush()
        batch_id = int(batch.id)

        s1 = SamsaraShiftRecordORM(
            canonical_driver_key=_ALEX.canonical_key,
            shift_date=date(2026, 12, 10),
            driving_seconds=435 * 60,
            break_seconds=3600,
            speeding_seconds=60,
            on_duty_seconds=499 * 60,
            speed_tracked_seconds=25000,
            natural_shift_key="alex|2026-12-10|1",
            source_import_batch_id=batch_id,
            last_updated_batch_id=batch_id,
        )
        s2 = SamsaraShiftRecordORM(
            canonical_driver_key=_ALEX.canonical_key,
            shift_date=date(2026, 12, 11),
            driving_seconds=315 * 60,
            break_seconds=3600,
            speeding_seconds=40,
            on_duty_seconds=379 * 60,
            speed_tracked_seconds=15000,
            natural_shift_key="alex|2026-12-11|1",
            source_import_batch_id=batch_id,
            last_updated_batch_id=batch_id,
        )
        db.add_all([s1, s2])
        await db.commit()
        s2_id = int(s2.id)

    try:
        yield engine_a, factory_a, engine_b, factory_b, batch_id, s2_id
    finally:
        await engine_a.dispose()
        await engine_b.dispose()


def test_review_snapshots_expose_no_mutation_endpoints() -> None:
    """Historical `performance_review_snapshots` have strictly zero update/overwrite/delete APIs."""
    for mod in (perf_store_mod, perf_service_mod):
        for name in dir(mod):
            lowered = name.lower()
            if "review_snapshot" in lowered:
                assert not any(
                    verb in lowered
                    for verb in (
                        "update",
                        "edit",
                        "modify",
                        "overwrite",
                        "delete",
                        "mutate",
                    )
                ), f"Forbidden mutable review snapshot API found: {mod.__name__}.{name}"


@pytest.mark.asyncio
async def test_coaching_crud_validation_and_optimistic_version_locking(
    dual_conn_db: tuple[
        AsyncEngine,
        async_sessionmaker[AsyncSession],
        AsyncEngine,
        async_sessionmaker[AsyncSession],
        int,
        int,
    ],
) -> None:
    """Tests Manager-only coaching CRUD, follow-up/status validation, and stale version conflicts."""
    _, factory_a, _, factory_b, _, _ = dual_conn_db

    # Reject empty objectives and follow_up_date < coaching_date
    with pytest.raises(ValueError, match="agreed_objectives"):
        await create_coaching_record(
            driver_identity=_ALEX,
            coaching_date=date(2026, 12, 23),
            agreed_objectives="   ",
            auth_context=_MGR_1,
            session_factory=factory_a,
        )
    with pytest.raises(ValueError, match="follow_up_date"):
        await create_coaching_record(
            driver_identity=_ALEX,
            coaching_date=date(2026, 12, 23),
            agreed_objectives="Maintain >= 6:30 drive time",
            follow_up_date=date(2026, 12, 22),
            auth_context=_MGR_1,
            session_factory=factory_a,
        )

    # Create coaching without attached review
    created, attached = await create_coaching_record(
        driver_identity=_ALEX,
        coaching_date=date(2026, 12, 23),
        agreed_objectives="Reduce garage departure lag by 5 minutes",
        manager_notes="CONFIDENTIAL_MGR_CANARY: monitor fatigue pattern",
        follow_up_date=date(2027, 1, 6),
        status=CoachingStatus.OPEN,
        auth_context=_MGR_1,
        session_factory=factory_a,
    )
    assert attached is None
    assert created.coaching_id is not None
    assert created.version == 1
    assert created.status is CoachingStatus.OPEN
    assert created.manager_notes == "CONFIDENTIAL_MGR_CANARY: monitor fatigue pattern"

    # Reopen from second independent DB connection
    reopened = await get_coaching_record(
        created.coaching_id, auth_context=_MGR_2, session_factory=factory_b
    )
    assert reopened is not None
    assert reopened.agreed_objectives == "Reduce garage departure lag by 5 minutes"
    assert reopened.manager_notes == "CONFIDENTIAL_MGR_CANARY: monitor fatigue pattern"

    # Update v1 -> v2 (In Progress)
    v2 = await update_coaching_record(
        created.coaching_id,
        expected_version=1,
        status=CoachingStatus.IN_PROGRESS,
        manager_notes="CONFIDENTIAL_MGR_CANARY: improving after week 1",
        auth_context=_MGR_2,
        session_factory=factory_b,
    )
    assert v2.version == 2
    assert v2.status is CoachingStatus.IN_PROGRESS
    assert v2.updated_by == "dispatch.lead@example.com"

    # Stale update with v1 raises PerformanceConflictError
    with pytest.raises(PerformanceConflictError, match="Stale version"):
        await update_coaching_record(
            created.coaching_id,
            expected_version=1,
            status=CoachingStatus.COMPLETED,
            auth_context=_MGR_1,
            session_factory=factory_a,
        )

    # Valid update v2 -> v3 (Completed, clear follow_up_date)
    v3 = await update_coaching_record(
        created.coaching_id,
        expected_version=2,
        status=CoachingStatus.COMPLETED,
        follow_up_date=None,
        auth_context=_MGR_1,
        session_factory=factory_a,
    )
    assert v3.version == 3
    assert v3.status is CoachingStatus.COMPLETED
    assert v3.follow_up_date is None

    # Unknown coaching_id raises PerformanceNotFoundError
    with pytest.raises(PerformanceNotFoundError):
        await update_coaching_record(
            999999,
            expected_version=1,
            status=CoachingStatus.COMPLETED,
            auth_context=_MGR_1,
            session_factory=factory_a,
        )


@pytest.mark.asyncio
async def test_coaching_with_attached_review_atomicity_and_second_write_failure_rollback(
    dual_conn_db: tuple[
        AsyncEngine,
        async_sessionmaker[AsyncSession],
        AsyncEngine,
        async_sessionmaker[AsyncSession],
        int,
        int,
    ],
) -> None:
    """Failing the second write (review insert) leaves ZERO partial coaching row on reopen."""
    engine_a, factory_a, _, factory_b, batch_id, _ = dual_conn_db

    # 1. Inject real DB failure on the SECOND write (`performance_review_snapshots` insert)
    async with engine_a.begin() as conn:
        await conn.execute(
            text(
                "CREATE TRIGGER trg_fail_review_snapshot_insert "
                "BEFORE INSERT ON performance_review_snapshots "
                "BEGIN "
                "  SELECT RAISE(ABORT, 'simulated review snapshot write failure'); "
                "END;"
            )
        )

    try:
        with pytest.raises(
            IntegrityError, match="simulated review snapshot write failure"
        ):
            await create_coaching_record(
                driver_identity=_ALEX,
                coaching_date=date(2026, 12, 23),
                agreed_objectives="Must roll back completely",
                manager_notes="Must not leak partial coaching row",
                attach_review_window=_WINDOW,
                as_of_date=date(2026, 12, 23),
                auth_context=_MGR_1,
                session_factory=factory_a,
            )
    finally:
        async with engine_a.begin() as conn:
            await conn.execute(
                text("DROP TRIGGER IF EXISTS trg_fail_review_snapshot_insert")
            )

    # Reopen on SECOND independent DB connection -> ZERO partial coaching record!
    async with factory_b() as db:
        coaching_cnt = (
            await db.execute(select(func.count(DriverCoachingRecordORM.id)))
        ).scalar_one()
        review_cnt = (
            await db.execute(select(func.count(PerformanceReviewSnapshotORM.id)))
        ).scalar_one()
        assert coaching_cnt == 0
        assert review_cnt == 0

    # 2. Now succeed cleanly in ONE atomic transaction and verify exact linkage & KPI parity!
    live_scorecard = await load_driver_scorecard(
        _ALEX,
        window=_WINDOW,
        as_of_date=date(2026, 12, 23),
        auth_context=_MGR_1,
        session_factory=factory_a,
    )
    coaching, snapshot = await create_coaching_record(
        driver_identity=_ALEX,
        coaching_date=date(2026, 12, 23),
        agreed_objectives="Hit 6:30 target consistently",
        manager_notes="Private coaching note",
        follow_up_date=date(2027, 1, 7),
        attach_review_window=_WINDOW,
        as_of_date=date(2026, 12, 23),
        auth_context=_MGR_1,
        session_factory=factory_a,
    )
    assert snapshot is not None
    assert coaching.coaching_id is not None
    assert snapshot.snapshot_id is not None
    assert coaching.attached_review_snapshot_id == snapshot.snapshot_id
    assert snapshot.coaching_record_id == coaching.coaching_id
    assert snapshot.source_batch_ids == (batch_id,)
    assert snapshot.kpi_payload["productivity"][
        "raw_avg_driving_seconds"
    ] == pytest.approx(live_scorecard.productivity.raw_avg_driving_seconds)
    assert snapshot.kpi_payload["productivity"][
        "credited_drive_score_pct"
    ] == pytest.approx(live_scorecard.productivity.credited_drive_score_pct)
    assert snapshot.kpi_payload["safety"]["pooled_speeding_pct"] == pytest.approx(
        live_scorecard.safety.pooled_speeding_pct
    )

    # Verify linkage survives reopen from second connection (including via load_driver_scorecard)
    reopened_coaching = await list_coaching_records(
        driver_key=_ALEX.canonical_key, auth_context=_MGR_2, session_factory=factory_b
    )
    assert len(reopened_coaching) == 1
    assert reopened_coaching[0].attached_review_snapshot_id == snapshot.snapshot_id

    reopened_sc = await load_driver_scorecard(
        _ALEX,
        window=_WINDOW,
        as_of_date=date(2026, 12, 23),
        auth_context=_MGR_2,
        session_factory=factory_b,
    )
    assert len(reopened_sc.coaching_records) == 1
    assert len(reopened_sc.review_snapshots) == 1


@pytest.mark.asyncio
async def test_standalone_review_snapshot_stays_frozen_after_shift_policy_and_coaching_edits(
    dual_conn_db: tuple[
        AsyncEngine,
        async_sessionmaker[AsyncSession],
        AsyncEngine,
        async_sessionmaker[AsyncSession],
        int,
        int,
    ],
) -> None:
    """Old saved review returns EXACT frozen KPIs after shift corrections, policy changes, and coaching edits."""
    _, factory_a, _, factory_b, batch_id, s2_id = dual_conn_db

    # Create standalone 1-click review snapshot (375m raw avg, 352.5m credited, 90.3846% score, target 390m)
    frozen = await save_performance_review_snapshot(
        _ALEX,
        window=_WINDOW,
        as_of_date=date(2026, 12, 23),
        auth_context=_MGR_1,
        session_factory=factory_a,
    )
    assert frozen.snapshot_id is not None
    assert frozen.coaching_record_id is None
    assert frozen.source_batch_ids == (batch_id,)
    assert frozen.kpi_payload["policy"]["driving_target_minutes"] == 390
    assert frozen.kpi_payload["productivity"][
        "raw_avg_driving_seconds"
    ] == pytest.approx(375 * 60)
    assert frozen.kpi_payload["productivity"][
        "credited_drive_score_pct"
    ] == pytest.approx(90.38461538461539)
    assert frozen.kpi_payload["safety"]["pooled_speeding_pct"] == pytest.approx(0.25)
    assert frozen.eligibility_payload["credited_drive_score"]["eligible_n"] == 2
    assert frozen.eligibility_payload["credited_drive_score"]["is_eligible"] is False

    # Also save a coaching record attached to a second review, then edit the coaching record
    coaching, attached_snap = await create_coaching_record(
        driver_identity=_ALEX,
        coaching_date=date(2026, 12, 23),
        agreed_objectives="Original objective",
        manager_notes="Original private note",
        attach_review_window=_WINDOW,
        as_of_date=date(2026, 12, 23),
        auth_context=_MGR_1,
        session_factory=factory_a,
    )
    assert coaching.coaching_id is not None
    assert attached_snap is not None
    assert attached_snap.snapshot_id is not None

    # NOW MUTATE EVERYTHING UNDERNEATH:
    # 1. Correct shift s2 driving time (315m -> 420m) and speeding (40s -> 400s)
    # 2. Change policy driving_target_minutes (390 -> 420) and min_performance_shifts (5 -> 2)
    async with factory_a() as db:
        s2_orm = await db.get(SamsaraShiftRecordORM, s2_id)
        assert s2_orm is not None
        s2_orm.driving_seconds = 420 * 60
        s2_orm.speeding_seconds = 400
        s2_orm.version = 2

        pol_orm = await db.get(RankingPolicyConfigORM, 1)
        assert pol_orm is not None
        pol_orm.driving_target_minutes = 420
        pol_orm.min_performance_shifts = 2
        await db.commit()

    # 3. Add a vehicle_failure exception on s2
    await create_performance_exception(
        driver_identity=_ALEX,
        shift_date=date(2026, 12, 11),
        category=PerformanceExceptionCategory.VEHICLE_FAILURE,
        linked_shift_record_id=s2_id,
        auth_context=_MGR_1,
        session_factory=factory_a,
    )

    # 4. Edit coaching objectives & status
    await update_coaching_record(
        coaching.coaching_id,
        expected_version=1,
        agreed_objectives="Completely revised objective",
        status=CoachingStatus.COMPLETED,
        auth_context=_MGR_2,
        session_factory=factory_a,
    )

    # Confirm LIVE scorecard reflects the new mutated state
    new_live = await load_driver_scorecard(
        _ALEX,
        window=_WINDOW,
        as_of_date=date(2026, 12, 23),
        auth_context=_MGR_1,
        session_factory=factory_b,
    )
    assert new_live.productivity.driving_target_minutes == 420
    assert new_live.productivity.raw_avg_driving_seconds == pytest.approx(427.5 * 60)
    assert new_live.productivity.adjusted_eligible_drive_n == 1
    assert new_live.safety.pooled_speeding_pct == pytest.approx(1.15)

    # Reload BOTH historical reviews from the second connection -> EXACT frozen KPIs unchanged!
    reloaded_standalone = await get_performance_review_snapshot(
        frozen.snapshot_id, auth_context=_MGR_2, session_factory=factory_b
    )
    assert reloaded_standalone is not None
    assert reloaded_standalone.kpi_payload == frozen.kpi_payload
    assert reloaded_standalone.eligibility_payload == frozen.eligibility_payload
    assert reloaded_standalone.source_batch_ids == (batch_id,)

    reloaded_attached = await get_performance_review_snapshot(
        attached_snap.snapshot_id, auth_context=_MGR_2, session_factory=factory_b
    )
    assert reloaded_attached is not None
    assert reloaded_attached.kpi_payload == attached_snap.kpi_payload
    assert reloaded_attached.eligibility_payload == attached_snap.eligibility_payload

    all_reviews = await list_performance_review_snapshots(
        driver_key=_ALEX.canonical_key, auth_context=_MGR_1, session_factory=factory_b
    )
    assert len(all_reviews) == 2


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
async def test_coaching_and_review_rbac_denies_all_non_managers(
    bad_ctx: AuthContext | None,
    dual_conn_db: tuple[
        AsyncEngine,
        async_sessionmaker[AsyncSession],
        AsyncEngine,
        async_sessionmaker[AsyncSession],
        int,
        int,
    ],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every coaching and review snapshot entry point fails closed on None/Unauth/Driver."""
    _, factory_a, _, _, _, _ = dual_conn_db
    monkeypatch.setattr(
        st,
        "session_state",
        AttrDict({SESSION_MANAGER_EMAIL_KEY: "fleet.manager@example.com"}),
    )

    seeded_c, seeded_r = await create_coaching_record(
        driver_identity=_ALEX,
        coaching_date=date(2026, 12, 23),
        agreed_objectives="Goal 1",
        manager_notes="Secret note",
        attach_review_window=_WINDOW,
        as_of_date=date(2026, 12, 23),
        auth_context=_MGR_1,
        session_factory=factory_a,
    )
    assert seeded_c.coaching_id is not None
    assert seeded_r is not None and seeded_r.snapshot_id is not None

    # Service-layer denials
    with pytest.raises(AuthorizationError):
        await create_coaching_record(
            driver_identity=_ALEX,
            coaching_date=date(2026, 12, 24),
            agreed_objectives="Denied",
            auth_context=bad_ctx,
            session_factory=factory_a,
        )
    with pytest.raises(AuthorizationError):
        await update_coaching_record(
            seeded_c.coaching_id,
            expected_version=1,
            status=CoachingStatus.COMPLETED,
            auth_context=bad_ctx,
            session_factory=factory_a,
        )
    with pytest.raises(AuthorizationError):
        await get_coaching_record(
            seeded_c.coaching_id, auth_context=bad_ctx, session_factory=factory_a
        )
    with pytest.raises(AuthorizationError):
        await list_coaching_records(auth_context=bad_ctx, session_factory=factory_a)
    with pytest.raises(AuthorizationError):
        await save_performance_review_snapshot(
            _ALEX, window=_WINDOW, auth_context=bad_ctx, session_factory=factory_a
        )
    with pytest.raises(AuthorizationError):
        await get_performance_review_snapshot(
            seeded_r.snapshot_id, auth_context=bad_ctx, session_factory=factory_a
        )
    with pytest.raises(AuthorizationError):
        await list_performance_review_snapshots(
            auth_context=bad_ctx, session_factory=factory_a
        )

    # Store-layer direct denials
    async with factory_a() as db:
        with pytest.raises(AuthorizationError):
            await create_coaching_record_in_session(
                db,
                driver_identity=_ALEX,
                coaching_date=date(2026, 12, 24),
                agreed_objectives="Denied",
                auth_context=bad_ctx,
            )
        with pytest.raises(AuthorizationError):
            await get_coaching_record_in_session(
                db, seeded_c.coaching_id, auth_context=bad_ctx
            )
        with pytest.raises(AuthorizationError):
            await list_coaching_records_in_session(db, auth_context=bad_ctx)
        with pytest.raises(AuthorizationError):
            await update_coaching_record_in_session(
                db, seeded_c.coaching_id, expected_version=1, auth_context=bad_ctx
            )
        with pytest.raises(AuthorizationError):
            await create_review_snapshot_in_session(
                db,
                driver_identity=_ALEX,
                as_of_date=date(2026, 12, 23),
                window=_WINDOW,
                kpi_payload={},
                eligibility_payload={},
                auth_context=bad_ctx,
            )
        with pytest.raises(AuthorizationError):
            await get_review_snapshot_in_session(
                db, seeded_r.snapshot_id, auth_context=bad_ctx
            )
        with pytest.raises(AuthorizationError):
            await list_review_snapshots_in_session(db, auth_context=bad_ctx)


@pytest.mark.asyncio
async def test_review_snapshot_malformed_timestamp_warns_safely_and_preserves_immutable_row(
    dual_conn_db: tuple[
        AsyncEngine,
        async_sessionmaker[AsyncSession],
        AsyncEngine,
        async_sessionmaker[AsyncSession],
        int,
        int,
    ],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """R12: Malformed frozen review timestamps emit safe diagnostics, apply fallback, and keep history immutable."""
    _, factory_a, _, factory_b, batch_id, s2_id = dual_conn_db
    canaries = (
        "NOT-A-DATE-CanaryReviewPII",
        "CanaryReviewPII",
        "CanaryDriverNameSecret",
        "2026-12-23T18:00:00",
        "20261223",
        "BAD_CANARY_MIDNIGHT",
        "Alex",
    )

    # 1. Create legitimate frozen snapshots (standalone + attached to coaching)
    valid_snap = await save_performance_review_snapshot(
        _ALEX,
        window=_WINDOW,
        as_of_date=date(2026, 12, 23),
        auth_context=_MGR_1,
        session_factory=factory_a,
    )
    assert valid_snap.snapshot_id is not None
    coaching, attached_snap = await create_coaching_record(
        driver_identity=_ALEX,
        coaching_date=date(2026, 12, 23),
        agreed_objectives="Initial review objective",
        manager_notes="Private coaching note",
        attach_review_window=_WINDOW,
        as_of_date=date(2026, 12, 23),
        auth_context=_MGR_1,
        session_factory=factory_a,
    )
    assert coaching.coaching_id is not None
    assert attached_snap is not None and attached_snap.snapshot_id is not None

    # 2. Seed persisted snapshots with malformed `as_of_utc` values plus one legitimately absent key
    fallback_created_at = datetime(2026, 12, 23, 17, 45, tzinfo=UTC)
    base_payload: dict[str, Any] = {
        "driver_display_label": "CanaryDriverNameSecret",
        "source_batch_ids": [batch_id],
        "kpi_payload": dict(valid_snap.kpi_payload),
        "eligibility_payload": dict(valid_snap.eligibility_payload),
    }
    async with factory_a() as seed_db:
        bad_str_orm = PerformanceReviewSnapshotORM(
            canonical_driver_key=_ALEX.canonical_key,
            as_of_date=date(2026, 12, 23),
            window_start_date=_WINDOW.start_date,
            window_end_date=_WINDOW.end_date,
            actor="fleet.manager@example.com",
            snapshot_payload_json={
                **base_payload,
                "as_of_utc": "NOT-A-DATE-CanaryReviewPII",
            },
            created_at=fallback_created_at,
        )
        bad_naive_orm = PerformanceReviewSnapshotORM(
            canonical_driver_key=_ALEX.canonical_key,
            as_of_date=date(2026, 12, 23),
            window_start_date=_WINDOW.start_date,
            window_end_date=_WINDOW.end_date,
            actor="fleet.manager@example.com",
            snapshot_payload_json={
                **base_payload,
                "as_of_utc": "2026-12-23T18:00:00",
            },
            created_at=fallback_created_at,
        )
        bad_blank_orm = PerformanceReviewSnapshotORM(
            canonical_driver_key=_ALEX.canonical_key,
            as_of_date=date(2026, 12, 23),
            window_start_date=_WINDOW.start_date,
            window_end_date=_WINDOW.end_date,
            actor="fleet.manager@example.com",
            snapshot_payload_json={
                **base_payload,
                "as_of_utc": "   ",
            },
            created_at=fallback_created_at,
        )
        bad_non_str_orm = PerformanceReviewSnapshotORM(
            canonical_driver_key=_ALEX.canonical_key,
            as_of_date=date(2026, 12, 23),
            window_start_date=_WINDOW.start_date,
            window_end_date=_WINDOW.end_date,
            actor="fleet.manager@example.com",
            snapshot_payload_json={
                **base_payload,
                "as_of_utc": 20261223,
            },
            created_at=fallback_created_at,
        )
        absent_key_orm = PerformanceReviewSnapshotORM(
            canonical_driver_key=_ALEX.canonical_key,
            as_of_date=date(2026, 12, 23),
            window_start_date=_WINDOW.start_date,
            window_end_date=_WINDOW.end_date,
            actor="fleet.manager@example.com",
            snapshot_payload_json=dict(base_payload),
            created_at=fallback_created_at,
        )
        seed_db.add_all(
            [
                bad_str_orm,
                bad_naive_orm,
                bad_blank_orm,
                bad_non_str_orm,
                absent_key_orm,
            ]
        )
        await seed_db.commit()
        bad_ids = (
            int(bad_str_orm.id),
            int(bad_naive_orm.id),
            int(bad_blank_orm.id),
            int(bad_non_str_orm.id),
        )
        absent_id = int(absent_key_orm.id)
        valid_ids = (valid_snap.snapshot_id, attached_snap.snapshot_id, absent_id)

    async def _raw_payload_rows() -> dict[int, str]:
        async with factory_b() as raw_db:
            rows = (
                await raw_db.execute(
                    text(
                        "SELECT id, snapshot_payload_json "
                        "FROM performance_review_snapshots ORDER BY id ASC"
                    )
                )
            ).all()
            return {int(r[0]): str(r[1]) for r in rows}

    raw_before = await _raw_payload_rows()

    def _assert_safe_timestamp_diagnostics(records: list[logging.LogRecord]) -> None:
        warns = [rec for rec in records if rec.levelno == logging.WARNING]
        assert len(warns) == len(bad_ids)
        assert all(rec.name == "src.performance_store" for rec in warns)
        msgs = [rec.getMessage() for rec in warns]
        for bad_id in bad_ids:
            assert any(
                "event=invalid_review_snapshot_timestamp" in m
                and "source_table=performance_review_snapshots" in m
                and f"record_id={bad_id}" in m
                for m in msgs
            ), msgs
        for valid_id in valid_ids:
            assert all(f"record_id={valid_id}" not in m for m in msgs), msgs
        for rec in records:
            msg = rec.getMessage()
            for canary in canaries:
                assert canary not in msg

    # 3. Read all snapshots on second connection: safe diagnostics, documented fallback, zero mutation
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        listed = await list_performance_review_snapshots(
            driver_key=_ALEX.canonical_key,
            auth_context=_MGR_2,
            session_factory=factory_b,
        )
    _assert_safe_timestamp_diagnostics(caplog.records)
    by_id = {snap.snapshot_id: snap for snap in listed}
    for bad_id in bad_ids:
        assert by_id[bad_id].as_of_utc == fallback_created_at
        assert by_id[bad_id].kpi_payload == valid_snap.kpi_payload
        assert by_id[bad_id].eligibility_payload == valid_snap.eligibility_payload
    assert by_id[absent_id].as_of_utc == fallback_created_at
    assert by_id[valid_snap.snapshot_id].as_of_utc == valid_snap.as_of_utc

    # Saved DB rows stay byte-for-byte unchanged on reload
    assert await _raw_payload_rows() == raw_before

    # Also verify second-tier fallback (`as_of_date` midnight UTC when `created_at` is absent)
    midnight_row = PerformanceReviewSnapshotORM(
        id=777,
        canonical_driver_key=_ALEX.canonical_key,
        as_of_date=date(2026, 12, 23),
        window_start_date=_WINDOW.start_date,
        window_end_date=_WINDOW.end_date,
        actor="fleet.manager@example.com",
        snapshot_payload_json={**base_payload, "as_of_utc": "BAD_CANARY_MIDNIGHT"},
        created_at=None,  # type: ignore[arg-type]
    )
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        midnight_dto = perf_store_mod._review_snapshot_orm_to_dto(
            midnight_row,
            archived_labels={},
            scheduler_display_names={"alex": "Alex"},
        )
    assert midnight_dto.as_of_utc == datetime(2026, 12, 23, 0, 0, tzinfo=UTC)
    assert len(caplog.records) == 1
    assert "event=invalid_review_snapshot_timestamp" in caplog.records[0].getMessage()
    assert "source_table=performance_review_snapshots" in caplog.records[0].getMessage()
    assert "record_id=777" in caplog.records[0].getMessage()
    for canary in canaries:
        assert canary not in caplog.records[0].getMessage()

    # 4. Mutate shifts, policy, exceptions, and coaching record -> frozen review history stays immutable!
    async with factory_a() as mut_db:
        s2_orm = await mut_db.get(SamsaraShiftRecordORM, s2_id)
        assert s2_orm is not None
        s2_orm.driving_seconds = 420 * 60
        s2_orm.speeding_seconds = 400
        s2_orm.version = 2

        pol_orm = await mut_db.get(RankingPolicyConfigORM, 1)
        assert pol_orm is not None
        pol_orm.driving_target_minutes = 420
        pol_orm.min_performance_shifts = 2
        await mut_db.commit()

    await create_performance_exception(
        driver_identity=_ALEX,
        shift_date=date(2026, 12, 11),
        category=PerformanceExceptionCategory.VEHICLE_FAILURE,
        linked_shift_record_id=s2_id,
        auth_context=_MGR_1,
        session_factory=factory_a,
    )
    await update_coaching_record(
        coaching.coaching_id,
        expected_version=1,
        agreed_objectives="Revised objective after review",
        status=CoachingStatus.COMPLETED,
        auth_context=_MGR_2,
        session_factory=factory_a,
    )

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        reloaded_bad = await get_performance_review_snapshot(
            bad_ids[0], auth_context=_MGR_2, session_factory=factory_b
        )
    assert reloaded_bad is not None
    assert reloaded_bad.as_of_utc == fallback_created_at
    assert reloaded_bad.kpi_payload == valid_snap.kpi_payload
    assert reloaded_bad.eligibility_payload == valid_snap.eligibility_payload
    assert len(caplog.records) == 1
    assert f"record_id={bad_ids[0]}" in caplog.records[0].getMessage()
    for canary in canaries:
        assert canary not in caplog.records[0].getMessage()
    assert await _raw_payload_rows() == raw_before


def _capture_sql_statements(
    engine: AsyncEngine,
) -> tuple[list[tuple[str, Any]], Any]:
    """Captures `(statement, parameters)` for every SQL statement executed on `engine`."""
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


def _replay_fetched_int_ids(
    db_file: Path,
    captured: list[tuple[str, Any]],
    table_name: str,
) -> tuple[int, set[int]]:
    """Replays captured SQL for `table_name` against `db_file` to inspect actual fetched row IDs."""
    needle = table_name.lower()
    matching = [
        (stmt, params)
        for stmt, params in captured
        if needle in stmt.lower() and stmt.lstrip().upper().startswith("SELECT")
    ]
    fetched_ids: set[int] = set()
    with sqlite3.connect(db_file) as conn:
        for stmt, params in matching:
            cur = conn.execute(stmt, params if params is not None else ())
            col_names = [desc[0].lower() for desc in (cur.description or ())]
            id_col = col_names.index("id")
            for row in cur.fetchall():
                fetched_ids.add(int(row[id_col]))
    return len(matching), fetched_ids


@pytest.mark.asyncio
async def test_r15_loads_only_selected_employee_coaching_and_reviews_and_keeps_atomicity(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """R15: Coaching & review queries filter by canonical_driver_key in SQL, keep full history & atomicity."""
    db_file = tmp_path / "r15_reviews_isolation.db"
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

    try:
        async with factory_a() as db:
            db.add(SystemConstraintParamsORM(id=1))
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
            arch = PerformanceArchivedDriverORM(
                display_label="Dana Former",
                normalized_label="dana former",
                samsara_driver_id="SAM-ARCH-R15",
                created_by="fleet.manager@example.com",
            )
            db.add(arch)
            await db.flush()
            arch_id = int(arch.id)
            dana_ident = CanonicalDriverIdentity.for_archived(
                arch_id, "Dana Former", external_samsara_id="SAM-ARCH-R15"
            )
            await db.commit()

        blair_ident = CanonicalDriverIdentity.for_scheduler("Blair")
        prior_window = DateWindow(date(2026, 11, 25), date(2026, 12, 8))

        # Seed multiple coaching & review records for Alex (active), Blair (active), and Dana (archived)
        alex_c1, alex_r1 = await create_coaching_record(
            driver_identity=_ALEX,
            coaching_date=date(2026, 12, 10),
            agreed_objectives="Alex objective 1",
            manager_notes="ALEX_PRIVATE_NOTE_1",
            attach_review_window=prior_window,
            as_of_date=date(2026, 12, 10),
            auth_context=_MGR_1,
            session_factory=factory_a,
        )
        alex_c2, _ = await create_coaching_record(
            driver_identity=_ALEX,
            coaching_date=date(2026, 12, 23),
            agreed_objectives="Alex objective 2",
            manager_notes="ALEX_PRIVATE_NOTE_2",
            auth_context=_MGR_1,
            session_factory=factory_a,
        )
        alex_r2 = await save_performance_review_snapshot(
            _ALEX,
            window=_WINDOW,
            as_of_date=date(2026, 12, 23),
            auth_context=_MGR_1,
            session_factory=factory_a,
        )
        assert alex_c1.coaching_id is not None and alex_c2.coaching_id is not None
        assert alex_r1 is not None and alex_r1.snapshot_id is not None
        assert alex_r2.snapshot_id is not None

        blair_c1, blair_r1 = await create_coaching_record(
            driver_identity=blair_ident,
            coaching_date=date(2026, 12, 12),
            agreed_objectives="Blair private objective",
            manager_notes="BLAIR_SECRET_CANARY_NOTE",
            attach_review_window=_WINDOW,
            as_of_date=date(2026, 12, 12),
            auth_context=_MGR_1,
            session_factory=factory_a,
        )
        assert blair_c1.coaching_id is not None
        assert blair_r1 is not None and blair_r1.snapshot_id is not None

        # Also seed a malformed-timestamp review for Blair: loading Alex must NEVER fetch or warn on it!
        async with factory_a() as db:
            blair_bad_rev = PerformanceReviewSnapshotORM(
                canonical_driver_key=blair_ident.canonical_key,
                as_of_date=date(2026, 12, 14),
                window_start_date=_WINDOW.start_date,
                window_end_date=_WINDOW.end_date,
                actor="fleet.manager@example.com",
                snapshot_payload_json={
                    "as_of_utc": "BLAIR_BAD_TS_CANARY",
                    "kpi_payload": {},
                    "eligibility_payload": {},
                },
                created_at=datetime(2026, 12, 14, 12, 0, tzinfo=UTC),
            )
            db.add(blair_bad_rev)
            await db.commit()
            blair_bad_rev_id = int(blair_bad_rev.id)

        dana_c1, dana_r1 = await create_coaching_record(
            driver_identity=dana_ident,
            coaching_date=date(2026, 12, 15),
            agreed_objectives="Dana archived objective",
            manager_notes="DANA_SECRET_CANARY_NOTE",
            attach_review_window=_WINDOW,
            as_of_date=date(2026, 12, 15),
            auth_context=_MGR_1,
            session_factory=factory_a,
        )
        assert dana_c1.coaching_id is not None
        assert dana_r1 is not None and dana_r1.snapshot_id is not None

        alex_c_ids = {alex_c1.coaching_id, alex_c2.coaching_id}
        alex_r_ids = {alex_r1.snapshot_id, alex_r2.snapshot_id}
        blair_c_ids = {blair_c1.coaching_id}
        blair_r_ids = {blair_r1.snapshot_id, blair_bad_rev_id}
        dana_c_ids = {dana_c1.coaching_id}
        dana_r_ids = {dana_r1.snapshot_id}

        captured, listener = _capture_sql_statements(engine_b)
        try:
            # 1. load_driver_scorecard for Alex fetches ONLY Alex's coaching & review rows
            captured.clear()
            caplog.clear()
            with caplog.at_level(logging.WARNING):
                alex_sc = await load_driver_scorecard(
                    _ALEX,
                    window=_WINDOW,
                    as_of_date=date(2026, 12, 23),
                    auth_context=_MGR_2,
                    session_factory=factory_b,
                )
            c_q, fetched_c = _replay_fetched_int_ids(
                db_file, captured, "driver_coaching_records"
            )
            r_q, fetched_r = _replay_fetched_int_ids(
                db_file, captured, "performance_review_snapshots"
            )
            assert c_q == 1
            assert r_q == 1
            assert fetched_c == alex_c_ids
            assert fetched_r == alex_r_ids
            assert fetched_c.isdisjoint(blair_c_ids | dana_c_ids)
            assert fetched_r.isdisjoint(blair_r_ids | dana_r_ids)
            # Full history for Alex (including prior-window review + attached link) preserved!
            assert {c.coaching_id for c in alex_sc.coaching_records} == alex_c_ids
            assert {r.snapshot_id for r in alex_sc.review_snapshots} == alex_r_ids
            c1_loaded = next(
                c
                for c in alex_sc.coaching_records
                if c.coaching_id == alex_c1.coaching_id
            )
            assert c1_loaded.attached_review_snapshot_id == alex_r1.snapshot_id
            # Blair's malformed review was never fetched, so zero timestamp warnings fired!
            assert [r for r in caplog.records if r.levelno == logging.WARNING] == []

            # 2. load_driver_scorecard for Archived driver Dana fetches ONLY Dana's rows
            captured.clear()
            dana_sc = await load_driver_scorecard(
                f"archived:{arch_id}",
                window=_WINDOW,
                as_of_date=date(2026, 12, 23),
                auth_context=_MGR_2,
                session_factory=factory_b,
            )
            dc_q, dana_fetched_c = _replay_fetched_int_ids(
                db_file, captured, "driver_coaching_records"
            )
            dr_q, dana_fetched_r = _replay_fetched_int_ids(
                db_file, captured, "performance_review_snapshots"
            )
            assert dc_q == 1
            assert dr_q == 1
            assert dana_fetched_c == dana_c_ids
            assert dana_fetched_r == dana_r_ids
            assert {c.coaching_id for c in dana_sc.coaching_records} == dana_c_ids
            assert {r.snapshot_id for r in dana_sc.review_snapshots} == dana_r_ids
            assert (
                dana_sc.coaching_records[0].attached_review_snapshot_id
                == dana_r1.snapshot_id
            )

            # 3. Direct list helpers also constrain in SQL (including mixed-case canonicalization)
            captured.clear()
            listed_c = await list_coaching_records(
                driver_key="scheduler:Alex",
                auth_context=_MGR_2,
                session_factory=factory_b,
            )
            _, listed_c_ids = _replay_fetched_int_ids(
                db_file, captured, "driver_coaching_records"
            )
            assert listed_c_ids == alex_c_ids
            assert {c.coaching_id for c in listed_c} == alex_c_ids

            captured.clear()
            listed_r = await list_performance_review_snapshots(
                driver_key="scheduler:Alex",
                auth_context=_MGR_2,
                session_factory=factory_b,
            )
            _, listed_r_ids = _replay_fetched_int_ids(
                db_file, captured, "performance_review_snapshots"
            )
            assert listed_r_ids == alex_r_ids
            assert {r.snapshot_id for r in listed_r} == alex_r_ids

            # 4. Attached review atomicity: injected failure on review insert rolls back coaching row
            async with engine_a.begin() as conn:
                await conn.execute(
                    text(
                        "CREATE TRIGGER trg_r15_fail_attached_review "
                        "BEFORE INSERT ON performance_review_snapshots "
                        "BEGIN "
                        "  SELECT RAISE(ABORT, 'r15 simulated review insert failure'); "
                        "END;"
                    )
                )
            try:
                with pytest.raises(
                    IntegrityError, match="r15 simulated review insert failure"
                ):
                    await create_coaching_record(
                        driver_identity=_ALEX,
                        coaching_date=date(2026, 12, 24),
                        agreed_objectives="Must roll back cleanly",
                        attach_review_window=_WINDOW,
                        as_of_date=date(2026, 12, 24),
                        auth_context=_MGR_1,
                        session_factory=factory_a,
                    )
            finally:
                async with engine_a.begin() as conn:
                    await conn.execute(
                        text("DROP TRIGGER IF EXISTS trg_r15_fail_attached_review")
                    )

            # Reopen on second connection: Alex's coaching & review sets remain unchanged
            reopened_sc = await load_driver_scorecard(
                _ALEX,
                window=_WINDOW,
                as_of_date=date(2026, 12, 24),
                auth_context=_MGR_2,
                session_factory=factory_b,
            )
            assert {c.coaching_id for c in reopened_sc.coaching_records} == alex_c_ids
            assert {r.snapshot_id for r in reopened_sc.review_snapshots} == alex_r_ids
        finally:
            event.remove(engine_b.sync_engine, "before_cursor_execute", listener)
    finally:
        await engine_a.dispose()
        await engine_b.dispose()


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
async def test_r15_denied_review_and_scorecard_reads_fail_before_any_sql(
    bad_ctx: AuthContext | None,
    dual_conn_db: tuple[
        AsyncEngine,
        async_sessionmaker[AsyncSession],
        AsyncEngine,
        async_sessionmaker[AsyncSession],
        int,
        int,
    ],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R15: Every denied coaching, review, and scorecard read rejects BEFORE executing any SQL."""
    engine_a, factory_a, _, _, _, _ = dual_conn_db
    monkeypatch.setattr(
        st,
        "session_state",
        AttrDict({SESSION_MANAGER_EMAIL_KEY: "fleet.manager@example.com"}),
    )

    seeded_c, seeded_r = await create_coaching_record(
        driver_identity=_ALEX,
        coaching_date=date(2026, 12, 23),
        agreed_objectives="Goal 1",
        attach_review_window=_WINDOW,
        as_of_date=date(2026, 12, 23),
        auth_context=_MGR_1,
        session_factory=factory_a,
    )
    assert seeded_c.coaching_id is not None
    assert seeded_r is not None and seeded_r.snapshot_id is not None

    captured, listener = _capture_sql_statements(engine_a)
    try:
        captured.clear()
        with pytest.raises(AuthorizationError):
            await load_driver_scorecard(
                _ALEX,
                window=_WINDOW,
                auth_context=bad_ctx,
                session_factory=factory_a,
            )
        with pytest.raises(AuthorizationError):
            await list_coaching_records(
                driver_key=_ALEX.canonical_key,
                auth_context=bad_ctx,
                session_factory=factory_a,
            )
        with pytest.raises(AuthorizationError):
            await get_coaching_record(
                seeded_c.coaching_id,
                auth_context=bad_ctx,
                session_factory=factory_a,
            )
        with pytest.raises(AuthorizationError):
            await list_performance_review_snapshots(
                driver_key=_ALEX.canonical_key,
                auth_context=bad_ctx,
                session_factory=factory_a,
            )
        with pytest.raises(AuthorizationError):
            await get_performance_review_snapshot(
                seeded_r.snapshot_id,
                auth_context=bad_ctx,
                session_factory=factory_a,
            )
        with pytest.raises(AuthorizationError):
            await save_performance_review_snapshot(
                _ALEX,
                window=_WINDOW,
                auth_context=bad_ctx,
                session_factory=factory_a,
            )

        async with factory_a() as db:
            with pytest.raises(AuthorizationError):
                await load_performance_data_bundle_in_session(
                    db,
                    window=_WINDOW,
                    auth_context=bad_ctx,
                )
            with pytest.raises(AuthorizationError):
                await list_coaching_records_in_session(
                    db, driver_key=_ALEX.canonical_key, auth_context=bad_ctx
                )
            with pytest.raises(AuthorizationError):
                await list_review_snapshots_in_session(
                    db, driver_key=_ALEX.canonical_key, auth_context=bad_ctx
                )

        assert captured == [], f"Denied reads unexpectedly executed SQL: {captured}"
    finally:
        event.remove(engine_a.sync_engine, "before_cursor_execute", listener)
