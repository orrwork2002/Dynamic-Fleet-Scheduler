"""Schema & Constraint Tests for Wave 2 / Task 5 Driver Performance Scorecard ORM Expansion."""

from __future__ import annotations

import ast
from datetime import UTC, date, datetime, time
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.schema import CreateIndex, CreateTable

import src.database as db_mod
from src.database import (
    ARCHIVE_SNAPSHOT_META_ID,
    DRAFT_SANDBOX_META_ID,
    EMAIL_SETTINGS_META_ID,
    PRIMARY_ACTIVE_META_ID,
    STACKED_BLOCKS_META_ID,
    Base,
    CallOutRecordORM,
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
    TardinessRecordORM,
)
from tests.conftest import REPO_ROOT

PERFORMANCE_TABLES: tuple[str, ...] = (
    "samsara_import_batches",
    "performance_archived_drivers",
    "samsara_driver_mappings",
    "samsara_shift_records",
    "samsara_shift_revisions",
    "samsara_driver_summaries",
    "samsara_hub_summaries",
    "performance_exceptions",
    "performance_exception_audit_logs",
    "driver_coaching_records",
    "performance_review_snapshots",
    "ranking_snapshots",
)


def _make_batch(
    *,
    status: str = "committed",
    window_start: date = date(2026, 12, 9),
    window_end: date = date(2026, 12, 22),
    digest: str = "sha256:batch-digest-001",
    preview_digest: str = "sha256:preview-001",
    actor: str = "fleet.manager@example.com",
) -> SamsaraImportBatchORM:
    return SamsaraImportBatchORM(
        status=status,
        window_start_date=window_start,
        window_end_date=window_end,
        source_basenames_json=["shifts.csv", "drivers.csv", "hub.csv"],
        file_sha256_hashes_json={"shifts.csv": "abc123"},
        content_set_digest=digest,
        reconciliation_json={"status": "validated"},
        inserted_shift_count=10,
        updated_shift_count=0,
        unchanged_shift_count=0,
        skipped_shift_count=0,
        preview_digest=preview_digest,
        yellow_acknowledgements_json={},
        actor=actor,
        committed_at=datetime(2026, 12, 23, 18, 0, tzinfo=UTC)
        if status == "committed"
        else None,
    )


def test_performance_orm_metadata_naming_fk_invariants_and_dialect_compilation() -> (
    None
):
    """Verifies named pk/fk/uq/ck/ix objects, zero driver_profiles FKs, zero CASCADE FKs, and PG+SQLite DDL."""
    # Singleton metadata IDs remain unchanged
    assert PRIMARY_ACTIVE_META_ID == 1
    assert DRAFT_SANDBOX_META_ID == 2
    assert STACKED_BLOCKS_META_ID == 3
    assert ARCHIVE_SNAPSHOT_META_ID == 4
    assert EMAIL_SETTINGS_META_ID == 5

    # All 12 new tables registered in Base.metadata
    for table_name in PERFORMANCE_TABLES:
        assert table_name in Base.metadata.tables

    seen_names: set[str] = set()
    pg_dialect = postgresql.dialect()
    sqlite_dialect = sqlite.dialect()

    for table_name in PERFORMANCE_TABLES:
        tbl = Base.metadata.tables[table_name]
        assert tbl.primary_key.name == f"pk_{table_name}"
        assert len(tbl.primary_key.columns) == 1
        assert next(iter(tbl.primary_key.columns)).name == "id"

        for constraint in tbl.constraints:
            assert constraint.name, f"Unnamed constraint on {table_name}: {constraint}"
            assert len(constraint.name) <= 63, (
                f"PostgreSQL identifier > 63 chars: {constraint.name}"
            )
            assert constraint.name not in seen_names, (
                f"Duplicate constraint name: {constraint.name}"
            )
            seen_names.add(constraint.name)

        for fk in tbl.foreign_keys:
            assert fk.constraint is not None and fk.constraint.name is not None
            assert fk.constraint.name.startswith("fk_")
            assert fk.column.table.name != "driver_profiles", (
                f"Forbidden FK to driver_profiles on {table_name}"
            )
            assert (fk.ondelete or "").upper() != "CASCADE", (
                f"Forbidden CASCADE FK on {table_name}: {fk}"
            )

        for idx in tbl.indexes:
            assert idx.name, f"Unnamed index on {table_name}"
            assert idx.name.startswith(("ix_", "uq_"))
            assert len(idx.name) <= 63, f"Index name > 63 chars: {idx.name}"
            assert idx.name not in seen_names, f"Duplicate index name: {idx.name}"
            seen_names.add(idx.name)
            pg_idx_sql = str(CreateIndex(idx).compile(dialect=pg_dialect))
            sq_idx_sql = str(CreateIndex(idx).compile(dialect=sqlite_dialect))
            assert idx.name in pg_idx_sql
            assert idx.name in sq_idx_sql

        pg_ddl = str(CreateTable(tbl).compile(dialect=pg_dialect))
        sq_ddl = str(CreateTable(tbl).compile(dialect=sqlite_dialect))
        assert f"CONSTRAINT pk_{table_name}" in pg_ddl
        assert f"CONSTRAINT pk_{table_name}" in sq_ddl

    # samsara_shift_revisions must carry NO FK to samsara_shift_records so rollback can delete inserted rows
    rev_tbl = Base.metadata.tables["samsara_shift_revisions"]
    assert not any(
        fk.column.table.name == "samsara_shift_records" for fk in rev_tbl.foreign_keys
    )

    # Altered existing tables compile cleanly for PG and SQLite with all check names <= 63 chars
    for altered in ("ranking_policy_configs", "call_out_records", "tardiness_records"):
        tbl = Base.metadata.tables[altered]
        for con in tbl.constraints:
            if con.name:
                assert len(con.name) <= 63, f"Constraint name > 63 chars: {con.name}"
        str(CreateTable(tbl).compile(dialect=pg_dialect))
        str(CreateTable(tbl).compile(dialect=sqlite_dialect))

    # Layer boundary: src/database.py must not import streamlit at module top level or performance services
    db_src = (Path(REPO_ROOT) / "src" / "database.py").read_text(encoding="utf-8")
    tree = ast.parse(db_src)
    top_level_imports: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                top_level_imports.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            top_level_imports.add(node.module)
    assert "streamlit" not in top_level_imports
    assert "src.performance_models" not in top_level_imports
    assert "src.performance_service" not in top_level_imports
    assert "src.ui" not in top_level_imports
    # Confirm exact one legacy streamlit import inside _resolve_neon_database_url
    all_st_imports = [
        n
        for n in ast.walk(tree)
        if (isinstance(n, ast.Import) and any(a.name == "streamlit" for a in n.names))
        or (isinstance(n, ast.ImportFrom) and n.module == "streamlit")
    ]
    assert len(all_st_imports) == 1


@pytest.mark.asyncio
async def test_ranking_policy_scorecard_defaults_and_constraints(
    async_db_session: AsyncSession,
) -> None:
    """Verifies ORM & SQL server_default parity and CheckConstraints on `ranking_policy_configs`."""
    # 1. SQL server_default path (raw INSERT with only id=1)
    await async_db_session.execute(
        text("INSERT INTO ranking_policy_configs (id) VALUES (1)")
    )
    await async_db_session.commit()

    sql_row = await async_db_session.get(RankingPolicyConfigORM, 1)
    assert sql_row is not None
    assert sql_row.use_scorecard_ranking_inputs is False
    assert sql_row.driving_target_minutes == 390
    assert sql_row.min_performance_shifts == 5
    assert sql_row.morning_shift_start_time == time(6, 0)
    assert sql_row.afternoon_shift_start_time == time(14, 30)
    assert sql_row.shift_midpoint_cutoff_time == time(12, 0)
    assert sql_row.short_shift_display_minutes == 360
    assert sql_row.scorecard_drive_weight == Decimal("50.0000")
    assert sql_row.scorecard_on_time_weight == Decimal("30.0000")
    assert sql_row.scorecard_speed_weight == Decimal("20.0000")
    assert sql_row.scorecard_target_weight == Decimal("0.0000")
    assert sql_row.scorecard_incomplete_weight == Decimal("0.0000")

    # 2. Delete and re-insert via Python ORM default path -> identical values
    await async_db_session.execute(delete(RankingPolicyConfigORM))
    await async_db_session.commit()

    orm_row = RankingPolicyConfigORM(id=1)
    async_db_session.add(orm_row)
    await async_db_session.commit()
    await async_db_session.refresh(orm_row)

    assert orm_row.use_scorecard_ranking_inputs is False
    assert orm_row.driving_target_minutes == 390
    assert orm_row.min_performance_shifts == 5
    assert orm_row.morning_shift_start_time == time(6, 0)
    assert orm_row.afternoon_shift_start_time == time(14, 30)
    assert orm_row.shift_midpoint_cutoff_time == time(12, 0)
    assert orm_row.short_shift_display_minutes == 360
    assert orm_row.scorecard_drive_weight == Decimal("50.0000")
    assert orm_row.scorecard_on_time_weight == Decimal("30.0000")
    assert orm_row.scorecard_speed_weight == Decimal("20.0000")
    assert orm_row.scorecard_target_weight == Decimal("0.0000")
    assert orm_row.scorecard_incomplete_weight == Decimal("0.0000")

    # 3. Valid custom non-defaults persist cleanly
    orm_row.use_scorecard_ranking_inputs = True
    orm_row.driving_target_minutes = 405
    orm_row.min_performance_shifts = 3
    orm_row.morning_shift_start_time = time(5, 30)
    orm_row.shift_midpoint_cutoff_time = time(11, 45)
    orm_row.afternoon_shift_start_time = time(14, 0)
    orm_row.short_shift_display_minutes = 330
    orm_row.scorecard_drive_weight = Decimal("45.2500")
    orm_row.scorecard_on_time_weight = Decimal("25.5000")
    orm_row.scorecard_speed_weight = Decimal("19.2500")
    orm_row.scorecard_target_weight = Decimal("5.0000")
    orm_row.scorecard_incomplete_weight = Decimal("5.0000")
    await async_db_session.commit()

    # 4. Reject invalid rows via real SQLite CHECK enforcement
    invalid_updates = [
        {"driving_target_minutes": 0},
        {"driving_target_minutes": -10},
        {"min_performance_shifts": 0},
        {"short_shift_display_minutes": 0},
        {
            "morning_shift_start_time": time(12, 0),
            "shift_midpoint_cutoff_time": time(12, 0),
            "afternoon_shift_start_time": time(14, 30),
        },
        {
            "morning_shift_start_time": time(13, 0),
            "shift_midpoint_cutoff_time": time(12, 0),
            "afternoon_shift_start_time": time(14, 30),
        },
        {
            "morning_shift_start_time": time(6, 0),
            "shift_midpoint_cutoff_time": time(14, 30),
            "afternoon_shift_start_time": time(14, 30),
        },
        {
            "morning_shift_start_time": time(6, 0),
            "shift_midpoint_cutoff_time": time(15, 0),
            "afternoon_shift_start_time": time(14, 30),
        },
        {"scorecard_drive_weight": Decimal("-0.0001")},
        {"scorecard_on_time_weight": Decimal("-1.0000")},
        {"scorecard_speed_weight": Decimal("-0.5000")},
        {"scorecard_target_weight": Decimal("-0.0100")},
        {"scorecard_incomplete_weight": Decimal("-5.0000")},
    ]
    for patch_vals in invalid_updates:
        async with async_db_session.begin_nested():
            row = await async_db_session.get(RankingPolicyConfigORM, 1)
            assert row is not None
            for attr, val in patch_vals.items():
                setattr(row, attr, val)
            with pytest.raises(IntegrityError):
                await async_db_session.flush()


@pytest.mark.asyncio
async def test_callout_and_tardiness_additive_columns_and_checks(
    async_db_session: AsyncSession,
) -> None:
    """Verifies nullable timestamp/minute columns, zero vs null semantics, and non-negative checks."""
    sched_dt = datetime(2026, 12, 10, 14, 0, tzinfo=UTC)
    cancel_dt = datetime(2026, 12, 10, 13, 15, tzinfo=UTC)
    arrival_dt = datetime(2026, 12, 10, 14, 12, tzinfo=UTC)

    co_null = CallOutRecordORM(
        week_of="2026-12-06",
        day_idx=4,
        day_label="Thu 10th",
        calendar_date="2026-12-10",
        vehicle="101",
        shift="Morning",
        driver="Alex",
    )
    co_zero = CallOutRecordORM(
        week_of="2026-12-06",
        day_idx=4,
        day_label="Thu 10th",
        calendar_date="2026-12-10",
        vehicle="102",
        shift="Morning",
        driver="Jordan",
        scheduled_start_time=sched_dt,
        cancelled_at=sched_dt,
        notice_minutes=0,
    )
    co_pos = CallOutRecordORM(
        week_of="2026-12-06",
        day_idx=4,
        day_label="Thu 10th",
        calendar_date="2026-12-10",
        vehicle="103",
        shift="Morning",
        driver="Taylor",
        scheduled_start_time=sched_dt,
        cancelled_at=cancel_dt,
        notice_minutes=45,
        is_excused=True,
        incident_category="excused_sick",
    )
    td_null = TardinessRecordORM(
        week_of="2026-12-06",
        day_idx=4,
        day_label="Thu 10th",
        calendar_date="2026-12-10",
        vehicle="101",
        shift="Morning",
        driver="Alex",
    )
    td_zero = TardinessRecordORM(
        week_of="2026-12-06",
        day_idx=4,
        day_label="Thu 10th",
        calendar_date="2026-12-10",
        vehicle="102",
        shift="Morning",
        driver="Jordan",
        scheduled_start_time=sched_dt,
        actual_arrival_time=sched_dt,
        minutes_late=0,
    )
    td_pos = TardinessRecordORM(
        week_of="2026-12-06",
        day_idx=4,
        day_label="Thu 10th",
        calendar_date="2026-12-10",
        vehicle="103",
        shift="Morning",
        driver="Taylor",
        scheduled_start_time=sched_dt,
        actual_arrival_time=arrival_dt,
        minutes_late=12,
        is_excused=True,
        incident_category="excused_tardy",
    )
    async_db_session.add_all([co_null, co_zero, co_pos, td_null, td_zero, td_pos])
    await async_db_session.commit()

    assert co_null.notice_minutes is None
    assert co_zero.notice_minutes == 0
    assert co_pos.notice_minutes == 45
    assert td_null.minutes_late is None
    assert td_zero.minutes_late == 0
    assert td_pos.minutes_late == 12

    # Negative notice_minutes rejected
    async with async_db_session.begin_nested():
        async_db_session.add(
            CallOutRecordORM(
                week_of="2026-12-06",
                day_idx=5,
                day_label="Fri 11th",
                calendar_date="2026-12-11",
                vehicle="101",
                shift="Morning",
                driver="Alex",
                notice_minutes=-1,
            )
        )
        with pytest.raises(IntegrityError):
            await async_db_session.flush()

    # Negative minutes_late rejected
    async with async_db_session.begin_nested():
        async_db_session.add(
            TardinessRecordORM(
                week_of="2026-12-06",
                day_idx=5,
                day_label="Fri 11th",
                calendar_date="2026-12-11",
                vehicle="101",
                shift="Morning",
                driver="Alex",
                minutes_late=-1,
            )
        )
        with pytest.raises(IntegrityError):
            await async_db_session.flush()

    # Existing excused/category parity checks still enforced
    async with async_db_session.begin_nested():
        async_db_session.add(
            CallOutRecordORM(
                week_of="2026-12-06",
                day_idx=6,
                day_label="Sat 12th",
                calendar_date="2026-12-12",
                vehicle="101",
                shift="Morning",
                driver="Alex",
                is_excused=True,
                incident_category="unexcused_callout",
                notice_minutes=10,
            )
        )
        with pytest.raises(IntegrityError):
            await async_db_session.flush()

    async with async_db_session.begin_nested():
        async_db_session.add(
            TardinessRecordORM(
                week_of="2026-12-06",
                day_idx=6,
                day_label="Sat 12th",
                calendar_date="2026-12-12",
                vehicle="101",
                shift="Morning",
                driver="Alex",
                is_excused=True,
                incident_category="unexcused_tardy",
                minutes_late=10,
            )
        )
        with pytest.raises(IntegrityError):
            await async_db_session.flush()


@pytest.mark.asyncio
async def test_import_batches_archived_drivers_and_mappings_constraints(
    async_db_session: AsyncSession,
) -> None:
    """Verifies partial unique committed batch digest, archived driver rules, and XOR driver mappings."""
    # Multiple preview batches with identical digest & window are allowed
    p1 = _make_batch(status="preview", digest="sha256:dup-digest")
    p2 = _make_batch(status="preview", digest="sha256:dup-digest")
    c1 = _make_batch(status="committed", digest="sha256:dup-digest")
    async_db_session.add_all([p1, p2, c1])
    await async_db_session.commit()

    # Duplicate active committed batch with same digest + window must fail
    async with async_db_session.begin_nested():
        async_db_session.add(
            _make_batch(status="committed", digest="sha256:dup-digest")
        )
        with pytest.raises(IntegrityError):
            await async_db_session.flush()

    # Rolling back c1 permits a fresh committed batch with the same digest + window
    c1.status = "rolled_back"
    c1.rolled_back_at = datetime(2026, 12, 24, 1, 0, tzinfo=UTC)
    c1.rolled_back_by = "fleet.manager@example.com"
    await async_db_session.commit()

    c2 = _make_batch(status="committed", digest="sha256:dup-digest")
    async_db_session.add(c2)
    await async_db_session.commit()
    assert c2.id is not None and c2.id != c1.id

    # Batch CheckConstraints: invalid status, reversed dates, negative counts, version=0
    for bad_batch in (
        _make_batch(status="pending", digest="sha256:b1"),
        _make_batch(
            status="preview",
            window_start=date(2026, 12, 23),
            window_end=date(2026, 12, 22),
            digest="sha256:b2",
        ),
    ):
        async with async_db_session.begin_nested():
            async_db_session.add(bad_batch)
            with pytest.raises(IntegrityError):
                await async_db_session.flush()

    async with async_db_session.begin_nested():
        bad_cnt = _make_batch(status="preview", digest="sha256:b3")
        bad_cnt.inserted_shift_count = -1
        async_db_session.add(bad_cnt)
        with pytest.raises(IntegrityError):
            await async_db_session.flush()

    async with async_db_session.begin_nested():
        bad_ver = _make_batch(status="preview", digest="sha256:b4")
        bad_ver.version = 0
        async_db_session.add(bad_ver)
        with pytest.raises(IntegrityError):
            await async_db_session.flush()

    # Archived drivers: duplicate normalized_label allowed; duplicate non-null samsara_driver_id rejected
    arch1 = PerformanceArchivedDriverORM(
        display_label="Pat Former",
        normalized_label="pat former",
        samsara_driver_id=None,
        created_by="fleet.manager@example.com",
    )
    arch2 = PerformanceArchivedDriverORM(
        display_label="Pat Former",
        normalized_label="pat former",
        samsara_driver_id=None,
        created_by="fleet.manager@example.com",
    )
    arch3 = PerformanceArchivedDriverORM(
        display_label="Sam Archived",
        normalized_label="sam archived",
        samsara_driver_id="sam-ext-018",
        created_by="fleet.manager@example.com",
    )
    async_db_session.add_all([arch1, arch2, arch3])
    await async_db_session.commit()

    async with async_db_session.begin_nested():
        async_db_session.add(
            PerformanceArchivedDriverORM(
                display_label="Sam Dup",
                normalized_label="sam dup",
                samsara_driver_id="sam-ext-018",
                created_by="fleet.manager@example.com",
            )
        )
        with pytest.raises(IntegrityError):
            await async_db_session.flush()

    async with async_db_session.begin_nested():
        async_db_session.add(
            PerformanceArchivedDriverORM(
                display_label="   ",
                normalized_label="valid",
                created_by="fleet.manager@example.com",
            )
        )
        with pytest.raises(IntegrityError):
            await async_db_session.flush()

    # SamsaraDriverMappingORM: exactly one of scheduler_driver_name vs archived_driver_id
    map_sched = SamsaraDriverMappingORM(
        source_key="id:sam-ext-001",
        source_label="Alex S.",
        samsara_driver_id="sam-ext-001",
        scheduler_driver_name="Alex",
        archived_driver_id=None,
        actor="fleet.manager@example.com",
    )
    map_arch = SamsaraDriverMappingORM(
        source_key="id:sam-ext-018",
        source_label="Sam Archived",
        samsara_driver_id="sam-ext-018",
        scheduler_driver_name=None,
        archived_driver_id=arch3.id,
        actor="fleet.manager@example.com",
    )
    async_db_session.add_all([map_sched, map_arch])
    await async_db_session.commit()
    assert map_sched.version == 1

    # Duplicate source_key rejected
    async with async_db_session.begin_nested():
        async_db_session.add(
            SamsaraDriverMappingORM(
                source_key="id:sam-ext-001",
                source_label="Alex Dup",
                scheduler_driver_name="Alex",
                actor="fleet.manager@example.com",
            )
        )
        with pytest.raises(IntegrityError):
            await async_db_session.flush()

    # Both targets set, neither set, blank scheduler name, or invalid archived FK -> all rejected
    for bad_map in (
        SamsaraDriverMappingORM(
            source_key="name:both",
            source_label="Both",
            scheduler_driver_name="Alex",
            archived_driver_id=arch3.id,
            actor="fleet.manager@example.com",
        ),
        SamsaraDriverMappingORM(
            source_key="name:neither",
            source_label="Neither",
            scheduler_driver_name=None,
            archived_driver_id=None,
            actor="fleet.manager@example.com",
        ),
        SamsaraDriverMappingORM(
            source_key="name:blank",
            source_label="Blank",
            scheduler_driver_name="   ",
            archived_driver_id=None,
            actor="fleet.manager@example.com",
        ),
        SamsaraDriverMappingORM(
            source_key="name:bad-fk",
            source_label="BadFK",
            scheduler_driver_name=None,
            archived_driver_id=999999,
            actor="fleet.manager@example.com",
        ),
    ):
        async with async_db_session.begin_nested():
            async_db_session.add(bad_map)
            with pytest.raises(IntegrityError):
                await async_db_session.flush()

    # RESTRICT blocks deleting referenced archived driver
    async with async_db_session.begin_nested():
        with pytest.raises(IntegrityError):
            await async_db_session.execute(
                delete(PerformanceArchivedDriverORM).where(
                    PerformanceArchivedDriverORM.id == arch3.id
                )
            )


@pytest.mark.asyncio
async def test_shift_records_revisions_and_summaries_constraints(
    async_db_session: AsyncSession,
) -> None:
    """Verifies shift records, revisions (no FK to shifts), driver summaries, and hub summaries."""
    batch = _make_batch(digest="sha256:shifts-batch")
    async_db_session.add(batch)
    await async_db_session.commit()

    # Valid shift records (multiple NULL samsara_shift_id allowed; zero tracked + zero speeding allowed)
    s1 = SamsaraShiftRecordORM(
        canonical_driver_key="scheduler:alex",
        shift_date=date(2026, 12, 9),
        on_duty_start_at=datetime(2026, 12, 9, 14, 0, tzinfo=UTC),
        first_drive_departure_at=datetime(2026, 12, 9, 14, 15, tzinfo=UTC),
        last_drive_return_at=datetime(2026, 12, 9, 21, 0, tzinfo=UTC),
        off_duty_at=datetime(2026, 12, 9, 21, 30, tzinfo=UTC),
        driving_seconds=22500,
        break_seconds=1800,
        speeding_seconds=120,
        on_duty_seconds=27000,
        speed_tracked_seconds=22000,
        displayed_speeding_pct=Decimal("0.550"),
        duty_record_incomplete=False,
        quality_codes_json=[],
        samsara_shift_id="shift-ext-101",
        natural_shift_key="scheduler:alex|2026-12-09|14:00:00Z",
        source_import_batch_id=batch.id,
        last_updated_batch_id=batch.id,
    )
    s2 = SamsaraShiftRecordORM(
        canonical_driver_key="scheduler:alex",
        shift_date=date(2026, 12, 10),
        driving_seconds=18000,
        break_seconds=0,
        speeding_seconds=0,
        on_duty_seconds=None,
        speed_tracked_seconds=0,
        duty_record_incomplete=True,
        quality_codes_json=["duty_log_incomplete"],
        samsara_shift_id=None,
        natural_shift_key="scheduler:alex|2026-12-10|seg1",
        source_import_batch_id=batch.id,
        last_updated_batch_id=batch.id,
    )
    s3 = SamsaraShiftRecordORM(
        canonical_driver_key="scheduler:taylor",
        shift_date=date(2026, 12, 10),
        driving_seconds=21600,
        break_seconds=900,
        speeding_seconds=60,
        on_duty_seconds=None,
        speed_tracked_seconds=None,
        duty_record_incomplete=True,
        quality_codes_json=[
            "duty_log_incomplete",
            "missing_speed_tracked_denominator",
        ],
        samsara_shift_id=None,
        natural_shift_key="scheduler:taylor|2026-12-10|seg1",
        source_import_batch_id=batch.id,
        last_updated_batch_id=batch.id,
    )
    async_db_session.add_all([s1, s2, s3])
    await async_db_session.commit()

    # Invalid shift records rejected
    bad_shifts = [
        # Duplicate natural_shift_key
        SamsaraShiftRecordORM(
            canonical_driver_key="scheduler:alex",
            shift_date=date(2026, 12, 9),
            driving_seconds=100,
            natural_shift_key="scheduler:alex|2026-12-09|14:00:00Z",
            source_import_batch_id=batch.id,
            last_updated_batch_id=batch.id,
        ),
        # Duplicate non-null samsara_shift_id
        SamsaraShiftRecordORM(
            canonical_driver_key="scheduler:alex",
            shift_date=date(2026, 12, 11),
            driving_seconds=100,
            samsara_shift_id="shift-ext-101",
            natural_shift_key="scheduler:alex|2026-12-11|dup-ext",
            source_import_batch_id=batch.id,
            last_updated_batch_id=batch.id,
        ),
        # Negative driving_seconds
        SamsaraShiftRecordORM(
            canonical_driver_key="scheduler:alex",
            shift_date=date(2026, 12, 11),
            driving_seconds=-1,
            natural_shift_key="scheduler:alex|2026-12-11|neg-drv",
            source_import_batch_id=batch.id,
            last_updated_batch_id=batch.id,
        ),
        # Negative break_seconds
        SamsaraShiftRecordORM(
            canonical_driver_key="scheduler:alex",
            shift_date=date(2026, 12, 11),
            driving_seconds=100,
            break_seconds=-5,
            natural_shift_key="scheduler:alex|2026-12-11|neg-brk",
            source_import_batch_id=batch.id,
            last_updated_batch_id=batch.id,
        ),
        # Negative speeding_seconds
        SamsaraShiftRecordORM(
            canonical_driver_key="scheduler:alex",
            shift_date=date(2026, 12, 11),
            driving_seconds=100,
            speeding_seconds=-1,
            natural_shift_key="scheduler:alex|2026-12-11|neg-spd",
            source_import_batch_id=batch.id,
            last_updated_batch_id=batch.id,
        ),
        # Negative on_duty_seconds
        SamsaraShiftRecordORM(
            canonical_driver_key="scheduler:alex",
            shift_date=date(2026, 12, 11),
            driving_seconds=100,
            on_duty_seconds=-1,
            natural_shift_key="scheduler:alex|2026-12-11|neg-duty",
            source_import_batch_id=batch.id,
            last_updated_batch_id=batch.id,
        ),
        # Negative speed_tracked_seconds
        SamsaraShiftRecordORM(
            canonical_driver_key="scheduler:alex",
            shift_date=date(2026, 12, 11),
            driving_seconds=100,
            speed_tracked_seconds=-1,
            natural_shift_key="scheduler:alex|2026-12-11|neg-trk",
            source_import_batch_id=batch.id,
            last_updated_batch_id=batch.id,
        ),
        # speeding_seconds > speed_tracked_seconds
        SamsaraShiftRecordORM(
            canonical_driver_key="scheduler:alex",
            shift_date=date(2026, 12, 11),
            driving_seconds=100,
            speeding_seconds=51,
            speed_tracked_seconds=50,
            natural_shift_key="scheduler:alex|2026-12-11|spd-gt-trk",
            source_import_batch_id=batch.id,
            last_updated_batch_id=batch.id,
        ),
        # displayed_speeding_pct > 100
        SamsaraShiftRecordORM(
            canonical_driver_key="scheduler:alex",
            shift_date=date(2026, 12, 11),
            driving_seconds=100,
            displayed_speeding_pct=Decimal("100.001"),
            natural_shift_key="scheduler:alex|2026-12-11|pct-gt-100",
            source_import_batch_id=batch.id,
            last_updated_batch_id=batch.id,
        ),
        # version < 1
        SamsaraShiftRecordORM(
            canonical_driver_key="scheduler:alex",
            shift_date=date(2026, 12, 11),
            driving_seconds=100,
            version=0,
            natural_shift_key="scheduler:alex|2026-12-11|ver-0",
            source_import_batch_id=batch.id,
            last_updated_batch_id=batch.id,
        ),
    ]
    for bad_shift in bad_shifts:
        async with async_db_session.begin_nested():
            async_db_session.add(bad_shift)
            with pytest.raises(IntegrityError):
                await async_db_session.flush()

    # Revisions: insert + update allowed; deleting s3 leaves revision untouched
    rev_ins = SamsaraShiftRevisionORM(
        batch_id=batch.id,
        logical_shift_key=s3.natural_shift_key,
        sequence_no=1,
        operation="insert",
        before_json=None,
        after_json={"driving_seconds": 21600, "version": 1},
        resulting_version=1,
    )
    rev_upd = SamsaraShiftRevisionORM(
        batch_id=batch.id,
        logical_shift_key=s3.natural_shift_key,
        sequence_no=2,
        operation="update",
        before_json={"driving_seconds": 21600, "version": 1},
        after_json={"driving_seconds": 22000, "version": 2},
        resulting_version=2,
    )
    async_db_session.add_all([rev_ins, rev_upd])
    await async_db_session.commit()

    # Delete s3 -> revision rows must remain intact (no FK blocking rollback)
    await async_db_session.execute(
        delete(SamsaraShiftRecordORM).where(SamsaraShiftRecordORM.id == s3.id)
    )
    await async_db_session.commit()
    surviving_revs = (
        (
            await async_db_session.execute(
                select(SamsaraShiftRevisionORM).where(
                    SamsaraShiftRevisionORM.logical_shift_key == s3.natural_shift_key
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(surviving_revs) == 2

    # Invalid revisions rejected (dup tuple, bad operation, seq=0)
    for bad_rev in (
        SamsaraShiftRevisionORM(
            batch_id=batch.id,
            logical_shift_key=s3.natural_shift_key,
            sequence_no=1,
            operation="insert",
            after_json={"v": 1},
            resulting_version=1,
        ),
        SamsaraShiftRevisionORM(
            batch_id=batch.id,
            logical_shift_key="other-key",
            sequence_no=1,
            operation="delete",
            after_json={"v": 1},
            resulting_version=1,
        ),
        SamsaraShiftRevisionORM(
            batch_id=batch.id,
            logical_shift_key="other-key",
            sequence_no=0,
            operation="insert",
            after_json={"v": 1},
            resulting_version=1,
        ),
    ):
        async with async_db_session.begin_nested():
            async_db_session.add(bad_rev)
            with pytest.raises(IntegrityError):
                await async_db_session.flush()

    # Driver summary valid + invalid
    drv_sum = SamsaraDriverSummaryORM(
        batch_id=batch.id,
        source_identity_key="id:sam-ext-001",
        source_driver_name="Alex",
        resolved_driver_key="scheduler:alex",
        driver_status="Active",
        window_start_date=date(2026, 12, 9),
        window_end_date=date(2026, 12, 22),
        total_shifts_worked=6,
        total_drive_seconds=135000,
        avg_drive_seconds=22500,
        avg_on_duty_seconds=26000,
        avg_break_seconds=1800,
        total_speeding_seconds=400,
        pooled_speeding_pct=Decimal("0.4000"),
        speeding_pct_precision=2,
        shifts_gte_6h=5,
        pct_meeting_6h30_target=Decimal("50.000"),
        shifts_lt_6h=1,
        shifts_lt_4h=0,
        validation_result="validated",
        covered_row_fingerprint="sha256:rows-alex",
        raw_summary_json={"shifts": 6},
    )
    async_db_session.add(drv_sum)
    await async_db_session.commit()

    for bad_sum in (
        # Duplicate (batch_id, source_identity_key)
        SamsaraDriverSummaryORM(
            batch_id=batch.id,
            source_identity_key="id:sam-ext-001",
            source_driver_name="Alex",
            driver_status="Active",
            window_start_date=date(2026, 12, 9),
            window_end_date=date(2026, 12, 22),
        ),
        # Reversed window
        SamsaraDriverSummaryORM(
            batch_id=batch.id,
            source_identity_key="id:sam-ext-002",
            source_driver_name="Taylor",
            driver_status="Active",
            window_start_date=date(2026, 12, 23),
            window_end_date=date(2026, 12, 22),
        ),
        # Invalid validation_result
        SamsaraDriverSummaryORM(
            batch_id=batch.id,
            source_identity_key="id:sam-ext-003",
            source_driver_name="Jordan",
            driver_status="Active",
            window_start_date=date(2026, 12, 9),
            window_end_date=date(2026, 12, 22),
            validation_result="approved",
        ),
        # Precision > 6
        SamsaraDriverSummaryORM(
            batch_id=batch.id,
            source_identity_key="id:sam-ext-004",
            source_driver_name="Casey",
            driver_status="Active",
            window_start_date=date(2026, 12, 9),
            window_end_date=date(2026, 12, 22),
            speeding_pct_precision=7,
        ),
        # Negative total_drive_seconds
        SamsaraDriverSummaryORM(
            batch_id=batch.id,
            source_identity_key="id:sam-ext-005",
            source_driver_name="Casey",
            driver_status="Active",
            window_start_date=date(2026, 12, 9),
            window_end_date=date(2026, 12, 22),
            total_drive_seconds=-10,
        ),
    ):
        async with async_db_session.begin_nested():
            async_db_session.add(bad_sum)
            with pytest.raises(IntegrityError):
                await async_db_session.flush()

    # Hub summary valid + invalid
    hub_sum = SamsaraHubSummaryORM(
        batch_id=batch.id,
        metric_name="Total Driving Time",
        value_text="631:10",
        numeric_value=Decimal("2272200.0000"),
        unit="seconds",
        basis_note="104 shifts",
        validation_delta_json={"delta_seconds": 0},
    )
    async_db_session.add(hub_sum)
    await async_db_session.commit()

    for bad_hub in (
        SamsaraHubSummaryORM(
            batch_id=batch.id,
            metric_name="Total Driving Time",
            value_text="631:10",
        ),
        SamsaraHubSummaryORM(
            batch_id=batch.id,
            metric_name="   ",
            value_text="0",
        ),
    ):
        async with async_db_session.begin_nested():
            async_db_session.add(bad_hub)
            with pytest.raises(IntegrityError):
                await async_db_session.flush()

    # Deleting batch referenced by shifts/revisions/summaries blocked by RESTRICT
    async with async_db_session.begin_nested():
        with pytest.raises(IntegrityError):
            await async_db_session.execute(
                delete(SamsaraImportBatchORM).where(
                    SamsaraImportBatchORM.id == batch.id
                )
            )


@pytest.mark.asyncio
async def test_performance_exceptions_audit_logs_and_delete_semantics(
    async_db_session: AsyncSession,
) -> None:
    """Verifies all 12 categories, audit log RESTRICT, and SET NULL on shift delete."""
    batch = _make_batch(digest="sha256:exc-batch")
    async_db_session.add(batch)
    await async_db_session.commit()

    shift = SamsaraShiftRecordORM(
        canonical_driver_key="scheduler:alex",
        shift_date=date(2026, 12, 12),
        driving_seconds=12600,
        natural_shift_key="scheduler:alex|2026-12-12|shift-1",
        source_import_batch_id=batch.id,
        last_updated_batch_id=batch.id,
    )
    async_db_session.add(shift)
    await async_db_session.commit()

    all_categories = (
        "tardiness",
        "absence",
        "late_cancellation",
        "early_departure",
        "incomplete_shift",
        "vehicle_failure",
        "weather_interruption",
        "mandatory_meeting",
        "training",
        "management_directed",
        "safety_fatigue_return",
        "other",
    )
    created_exceptions: list[PerformanceExceptionORM] = []
    for idx, cat in enumerate(all_categories):
        exc_row = PerformanceExceptionORM(
            canonical_driver_key="scheduler:alex",
            shift_date=date(2026, 12, 12),
            schedule_calendar_date="2026-12-12",
            schedule_vehicle="102",
            schedule_shift_key="Morning",
            samsara_shift_record_id=shift.id if idx == 0 else None,
            logical_shift_key=shift.natural_shift_key if idx == 0 else None,
            occurred_at=datetime(2026, 12, 12, 15, 0, tzinfo=UTC),
            duration_minutes=0 if idx == 0 else 15,
            category=cat,
            custom_reason="Road closure detour" if cat == "other" else None,
            notes=f"Note for {cat}",
            is_excused=(cat == "vehicle_failure"),
            exclude_from_drive_time=(cat == "vehicle_failure"),
            created_by="fleet.manager@example.com",
            updated_by="fleet.manager@example.com",
        )
        created_exceptions.append(exc_row)
    async_db_session.add_all(created_exceptions)
    await async_db_session.commit()

    linked_exc = created_exceptions[0]
    assert linked_exc.samsara_shift_record_id == shift.id
    assert linked_exc.logical_shift_key == shift.natural_shift_key
    assert linked_exc.is_active is True
    assert linked_exc.version == 1
    assert linked_exc.exclude_from_attendance is False
    assert linked_exc.exclude_from_punctuality is False
    assert linked_exc.exclude_from_drive_time is False
    assert linked_exc.exclude_from_target_rate is False
    assert linked_exc.exclude_from_incomplete_rate is False

    # Append audit log entries for all 5 allowed actions
    for act in ("create", "update", "reclassify", "soft_delete", "restore"):
        async_db_session.add(
            PerformanceExceptionAuditLogORM(
                exception_id=linked_exc.id,
                actor="fleet.manager@example.com",
                action=act,
                before_json=None if act == "create" else {"version": 1},
                after_json={"action": act, "version": 2},
            )
        )
    await async_db_session.commit()

    # Invalid category, 'other' without custom_reason, negative duration, invalid audit action -> rejected
    for bad_exc in (
        PerformanceExceptionORM(
            canonical_driver_key="scheduler:alex",
            shift_date=date(2026, 12, 12),
            category="unknown_reason",
            created_by="fleet.manager@example.com",
            updated_by="fleet.manager@example.com",
        ),
        PerformanceExceptionORM(
            canonical_driver_key="scheduler:alex",
            shift_date=date(2026, 12, 12),
            category="other",
            custom_reason=None,
            created_by="fleet.manager@example.com",
            updated_by="fleet.manager@example.com",
        ),
        PerformanceExceptionORM(
            canonical_driver_key="scheduler:alex",
            shift_date=date(2026, 12, 12),
            category="other",
            custom_reason="   ",
            created_by="fleet.manager@example.com",
            updated_by="fleet.manager@example.com",
        ),
        PerformanceExceptionORM(
            canonical_driver_key="scheduler:alex",
            shift_date=date(2026, 12, 12),
            category="tardiness",
            duration_minutes=-5,
            created_by="fleet.manager@example.com",
            updated_by="fleet.manager@example.com",
        ),
        PerformanceExceptionORM(
            canonical_driver_key="scheduler:alex",
            shift_date=date(2026, 12, 12),
            category="tardiness",
            version=0,
            created_by="fleet.manager@example.com",
            updated_by="fleet.manager@example.com",
        ),
    ):
        async with async_db_session.begin_nested():
            async_db_session.add(bad_exc)
            with pytest.raises(IntegrityError):
                await async_db_session.flush()

    async with async_db_session.begin_nested():
        async_db_session.add(
            PerformanceExceptionAuditLogORM(
                exception_id=linked_exc.id,
                actor="fleet.manager@example.com",
                action="hard_purge",
                after_json={},
            )
        )
        with pytest.raises(IntegrityError):
            await async_db_session.flush()

    # Deleting the linked samsara_shift_records row sets samsara_shift_record_id to NULL
    # while preserving the exception, its durable logical_shift_key, and all audit logs!
    linked_exc_id = linked_exc.id
    shift_natural_key = shift.natural_shift_key
    await async_db_session.execute(
        delete(SamsaraShiftRecordORM).where(SamsaraShiftRecordORM.id == shift.id)
    )
    await async_db_session.commit()
    async_db_session.expire_all()

    reloaded_exc = await async_db_session.get(PerformanceExceptionORM, linked_exc_id)
    assert reloaded_exc is not None
    assert reloaded_exc.samsara_shift_record_id is None
    assert reloaded_exc.logical_shift_key == shift_natural_key
    audit_rows = (
        (
            await async_db_session.execute(
                select(PerformanceExceptionAuditLogORM).where(
                    PerformanceExceptionAuditLogORM.exception_id == linked_exc_id
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(audit_rows) == 5

    # RESTRICT blocks hard-deleting an audited exception
    async with async_db_session.begin_nested():
        with pytest.raises(IntegrityError):
            await async_db_session.execute(
                delete(PerformanceExceptionORM).where(
                    PerformanceExceptionORM.id == linked_exc_id
                )
            )

    # Soft-delete succeeds while preserving audit history
    soft_target = await async_db_session.get(PerformanceExceptionORM, linked_exc_id)
    assert soft_target is not None
    soft_target.is_active = False
    soft_target.version += 1
    await async_db_session.commit()
    assert soft_target.is_active is False
    assert soft_target.version == 2


@pytest.mark.asyncio
async def test_coaching_review_and_ranking_snapshots_constraints(
    async_db_session: AsyncSession,
) -> None:
    """Verifies coaching records, review snapshots (SET NULL on coaching delete), and ranking snapshots."""
    for status in ("Open", "In Progress", "Completed"):
        rec = DriverCoachingRecordORM(
            canonical_driver_key="scheduler:alex",
            coaching_date=date(2026, 12, 23),
            agreed_objectives=f"Objective ({status})",
            manager_notes="Confidential notes",
            follow_up_date=date(2027, 1, 6),
            completion_status=status,
            created_by="fleet.manager@example.com",
            updated_by="fleet.manager@example.com",
        )
        async_db_session.add(rec)
    await async_db_session.commit()

    coaching = (
        (await async_db_session.execute(select(DriverCoachingRecordORM)))
        .scalars()
        .first()
    )
    assert coaching is not None
    assert coaching.version == 1

    # Invalid coaching rows rejected
    for bad_coach in (
        DriverCoachingRecordORM(
            canonical_driver_key="scheduler:alex",
            coaching_date=date(2026, 12, 23),
            agreed_objectives="   ",
            created_by="fleet.manager@example.com",
            updated_by="fleet.manager@example.com",
        ),
        DriverCoachingRecordORM(
            canonical_driver_key="scheduler:alex",
            coaching_date=date(2026, 12, 23),
            agreed_objectives="Improve departure",
            follow_up_date=date(2026, 12, 22),
            created_by="fleet.manager@example.com",
            updated_by="fleet.manager@example.com",
        ),
        DriverCoachingRecordORM(
            canonical_driver_key="scheduler:alex",
            coaching_date=date(2026, 12, 23),
            agreed_objectives="Improve departure",
            completion_status="Cancelled",
            created_by="fleet.manager@example.com",
            updated_by="fleet.manager@example.com",
        ),
        DriverCoachingRecordORM(
            canonical_driver_key="scheduler:alex",
            coaching_date=date(2026, 12, 23),
            agreed_objectives="Improve departure",
            version=0,
            created_by="fleet.manager@example.com",
            updated_by="fleet.manager@example.com",
        ),
    ):
        async with async_db_session.begin_nested():
            async_db_session.add(bad_coach)
            with pytest.raises(IntegrityError):
                await async_db_session.flush()

    # PerformanceReviewSnapshotORM linked to coaching record; deleting coaching sets FK NULL
    rev_snap = PerformanceReviewSnapshotORM(
        canonical_driver_key="scheduler:alex",
        as_of_date=date(2026, 12, 23),
        window_start_date=date(2026, 12, 9),
        window_end_date=date(2026, 12, 22),
        actor="fleet.manager@example.com",
        snapshot_payload_json={"avg_drive_seconds": 22500},
        coaching_record_id=coaching.id,
    )
    async_db_session.add(rev_snap)
    await async_db_session.commit()

    async with async_db_session.begin_nested():
        async_db_session.add(
            PerformanceReviewSnapshotORM(
                canonical_driver_key="scheduler:alex",
                as_of_date=date(2026, 12, 23),
                window_start_date=date(2026, 12, 23),
                window_end_date=date(2026, 12, 22),
                actor="fleet.manager@example.com",
                snapshot_payload_json={},
            )
        )
        with pytest.raises(IntegrityError):
            await async_db_session.flush()

    rev_snap_id = rev_snap.id
    await async_db_session.execute(
        delete(DriverCoachingRecordORM).where(DriverCoachingRecordORM.id == coaching.id)
    )
    await async_db_session.commit()
    async_db_session.expire_all()

    reloaded_snap = await async_db_session.get(
        PerformanceReviewSnapshotORM, rev_snap_id
    )
    assert reloaded_snap is not None
    assert reloaded_snap.coaching_record_id is None
    assert reloaded_snap.snapshot_payload_json == {"avg_drive_seconds": 22500}

    # RankingSnapshotORM: valid modes, duplicate event_id, bad mode, reversed window, SET NULL on batch delete
    preview_batch = _make_batch(status="preview", digest="sha256:snap-batch")
    async_db_session.add(preview_batch)
    await async_db_session.commit()

    rank_snap = RankingSnapshotORM(
        event_id="evt-rank-001",
        cause="samsara_import_commit",
        import_batch_id=preview_batch.id,
        actor="fleet.manager@example.com",
        window_start_date=date(2026, 10, 25),
        window_end_date=date(2026, 12, 23),
        ranking_mode="scorecard",
        policy_json={"use_scorecard_ranking_inputs": True},
        weights_json={"drive": 50, "on_time": 30, "speed": 20},
        input_summary_json={"active_drivers": 17},
        driver_entries_json=[{"driver_name": "Alex", "final_shift_rank": 1}],
    )
    async_db_session.add(rank_snap)
    await async_db_session.commit()

    for bad_rank in (
        RankingSnapshotORM(
            event_id="evt-rank-001",
            cause="config_update",
            actor="fleet.manager@example.com",
            window_start_date=date(2026, 10, 25),
            window_end_date=date(2026, 12, 23),
            ranking_mode="legacy",
            policy_json={},
            weights_json={},
            input_summary_json={},
            driver_entries_json=[],
        ),
        RankingSnapshotORM(
            event_id="evt-rank-002",
            cause="config_update",
            actor="fleet.manager@example.com",
            window_start_date=date(2026, 12, 24),
            window_end_date=date(2026, 12, 23),
            ranking_mode="legacy",
            policy_json={},
            weights_json={},
            input_summary_json={},
            driver_entries_json=[],
        ),
        RankingSnapshotORM(
            event_id="evt-rank-003",
            cause="config_update",
            actor="fleet.manager@example.com",
            window_start_date=date(2026, 10, 25),
            window_end_date=date(2026, 12, 23),
            ranking_mode="experimental",
            policy_json={},
            weights_json={},
            input_summary_json={},
            driver_entries_json=[],
        ),
    ):
        async with async_db_session.begin_nested():
            async_db_session.add(bad_rank)
            with pytest.raises(IntegrityError):
                await async_db_session.flush()

    rank_snap_id = rank_snap.id
    await async_db_session.execute(
        delete(SamsaraImportBatchORM).where(
            SamsaraImportBatchORM.id == preview_batch.id
        )
    )
    await async_db_session.commit()
    async_db_session.expire_all()

    reloaded_rank = await async_db_session.get(RankingSnapshotORM, rank_snap_id)
    assert reloaded_rank is not None
    assert reloaded_rank.import_batch_id is None


@pytest.mark.asyncio
async def test_all_12_performance_tables_survive_driver_profile_deletion(
    async_db_session: AsyncSession,
) -> None:
    """Proves wiping `driver_profiles` leaves ALL 12 performance tables 100% intact."""
    async_db_session.add(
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
    batch = _make_batch(digest="sha256:roster-survival")
    arch = PerformanceArchivedDriverORM(
        display_label="Former Driver 18",
        normalized_label="former driver 18",
        samsara_driver_id="ext-d18",
        created_by="fleet.manager@example.com",
    )
    async_db_session.add_all([batch, arch])
    await async_db_session.flush()

    mapping = SamsaraDriverMappingORM(
        source_key="id:ext-alex",
        source_label="Alex",
        samsara_driver_id="ext-alex",
        scheduler_driver_name="Alex",
        actor="fleet.manager@example.com",
    )
    shift = SamsaraShiftRecordORM(
        canonical_driver_key="scheduler:alex",
        shift_date=date(2026, 12, 9),
        driving_seconds=22500,
        natural_shift_key="scheduler:alex|2026-12-09|survive",
        source_import_batch_id=batch.id,
        last_updated_batch_id=batch.id,
    )
    async_db_session.add_all([mapping, shift])
    await async_db_session.flush()

    revision = SamsaraShiftRevisionORM(
        batch_id=batch.id,
        logical_shift_key=shift.natural_shift_key,
        sequence_no=1,
        operation="insert",
        after_json={"driving_seconds": 22500},
        resulting_version=1,
    )
    drv_summary = SamsaraDriverSummaryORM(
        batch_id=batch.id,
        source_identity_key="id:ext-alex",
        source_driver_name="Alex",
        resolved_driver_key="scheduler:alex",
        driver_status="Active",
        window_start_date=date(2026, 12, 9),
        window_end_date=date(2026, 12, 22),
        total_shifts_worked=1,
        total_drive_seconds=22500,
        validation_result="validated",
    )
    hub_summary = SamsaraHubSummaryORM(
        batch_id=batch.id,
        metric_name="Total Shifts",
        value_text="104",
        numeric_value=Decimal("104.0000"),
    )
    exc = PerformanceExceptionORM(
        canonical_driver_key="scheduler:alex",
        shift_date=date(2026, 12, 9),
        samsara_shift_record_id=shift.id,
        logical_shift_key=shift.natural_shift_key,
        category="vehicle_failure",
        is_excused=True,
        exclude_from_drive_time=True,
        created_by="fleet.manager@example.com",
        updated_by="fleet.manager@example.com",
    )
    coaching = DriverCoachingRecordORM(
        canonical_driver_key="scheduler:alex",
        coaching_date=date(2026, 12, 23),
        agreed_objectives="Maintain 6h30 average",
        created_by="fleet.manager@example.com",
        updated_by="fleet.manager@example.com",
    )
    async_db_session.add_all([revision, drv_summary, hub_summary, exc, coaching])
    await async_db_session.flush()

    audit = PerformanceExceptionAuditLogORM(
        exception_id=exc.id,
        actor="fleet.manager@example.com",
        action="create",
        after_json={"category": "vehicle_failure"},
    )
    review = PerformanceReviewSnapshotORM(
        canonical_driver_key="scheduler:alex",
        as_of_date=date(2026, 12, 23),
        window_start_date=date(2026, 12, 9),
        window_end_date=date(2026, 12, 22),
        actor="fleet.manager@example.com",
        snapshot_payload_json={"shifts": 1},
        coaching_record_id=coaching.id,
    )
    rank_snap = RankingSnapshotORM(
        event_id="evt-survive-001",
        cause="samsara_import_commit",
        import_batch_id=batch.id,
        actor="fleet.manager@example.com",
        window_start_date=date(2026, 12, 9),
        window_end_date=date(2026, 12, 22),
        ranking_mode="legacy",
        policy_json={},
        weights_json={},
        input_summary_json={},
        driver_entries_json=[],
    )
    async_db_session.add_all([audit, review, rank_snap])
    await async_db_session.commit()

    # Wipe driver_profiles completely
    await async_db_session.execute(delete(DriverProfileORM))
    await async_db_session.commit()

    # Assert every single one of the 12 tables kept its exact row count
    orm_classes = (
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
    for orm_cls in orm_classes:
        rows = (await async_db_session.execute(select(orm_cls))).scalars().all()
        assert len(rows) == 1, f"{orm_cls.__tablename__} lost rows after roster wipe"

    # Confirm Base.metadata has zero driver_profiles references on all 12 new tables
    for tbl_name in PERFORMANCE_TABLES:
        assert not any(
            fk.column.table.name == "driver_profiles"
            for fk in db_mod.Base.metadata.tables[tbl_name].foreign_keys
        )
