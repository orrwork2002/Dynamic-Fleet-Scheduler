"""Non-mocked Neon Serverless PostgreSQL integration tests (opt-in via RUN_NEON_INTEGRATION_TESTS=1).

All tests execute against the direct (non-`-pooler`) Neon dev branch configured in
`LOCAL_DEV_DATABASE_URL`, isolated inside an ephemeral PostgreSQL schema (`neon_it_<hex>`)
that is created before each test and dropped via `DROP SCHEMA ... CASCADE` on teardown so
shared `public` dev data is never modified or polluted.
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import os
import re
import uuid
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from urllib.parse import urlsplit

import pytest
import pytest_asyncio
import streamlit as st
from alembic.config import Config
from dotenv import dotenv_values
from ortools.sat.python import cp_model
from sqlalchemy import (
    CheckConstraint,
    UniqueConstraint,
    delete,
    event,
    func,
    inspect,
    select,
    text,
)
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

import src.performance_service as performance_service_mod
import src.schedule_manager as schedule_manager_mod
import src.state_persistence as state_persistence_mod
import src.swap_routes as swap_routes_mod
from alembic import command
from src.attendance_service import _db_list_tardiness_records, _db_record_tardiness
from src.auth import (
    AuthContext,
    AuthorizationError,
    authenticate_app_passcode,
    authenticate_driver_pin,
    manager_reset_driver_pin,
    register_driver_pin,
    rotate_shared_app_passcode,
    verify_session_driver_pin_current,
    verify_session_passcode_current,
)
from src.auth_store import (
    CLEARED_DRIVER_PIN_HASH,
    DriverPinAlreadySetError,
    get_driver_pin_status,
)
from src.board_actions import BoardSlotRef, submit_open_shift_pickup_db
from src.database import (
    ARCHIVE_SNAPSHOTS_META_ID,
    DRAFT_SANDBOX_META_ID,
    EMAIL_SETTINGS_META_ID,
    PAYLOAD_JSON_KEY,
    PRIMARY_ACTIVE_META_ID,
    STACKED_BLOCKS_META_ID,
    ActiveScheduleMetadataORM,
    AppSecuritySettingsORM,
    AssignmentRecordORM,
    Base,
    CallOutRecordORM,
    DriverCoachingRecordORM,
    DriverPinORM,
    DriverProfileORM,
    DriverRankingValueORM,
    DriverRankOverrideORM,
    EmailDispatchLogORM,
    HistoricalCycleRecordORM,
    HistoricalGridCellORM,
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
    SwapRequest,
    SystemConstraintParamsORM,
    TardinessRecordORM,
    build_asyncpg_connect_args,
    normalize_database_url,
)
from src.email_service import (
    append_email_dispatch_log,
    load_recent_email_dispatch_logs,
    save_smtp_configuration,
)
from src.excel_exporter import export_schedule_to_excel
from src.history_store import (
    archive_current_schedule,
    load_persistent_app_state,
    load_schedule_history,
    reset_persistent_app_state,
    save_persistent_app_state,
)
from src.models import (
    OPEN_SHIFT_LABEL,
    SEAT_2_SUFFIX,
    AssignmentRecord,
    CycleDateConfig,
    DriverProfile,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
    _get_vehicle_crew_size,
)
from src.performance_models import (
    CanonicalDriverIdentity,
    DateWindow,
    IdentityDecision,
    IdentityResolutionAction,
    PerformanceExceptionCategory,
    ShiftDiffOperation,
)
from src.ranking_engine import RankingPolicyConfig
from src.ranking_history_store import (
    CAUSE_POLICY_UPDATE,
    CAUSE_SAMSARA_IMPORT,
    list_ranking_snapshots,
)
from src.ranking_store import _execute_update_ranking_policy
from src.samsara_csv import RawCsvUpload
from src.samsara_import_service import (
    SamsaraImportAcknowledgement,
    SamsaraImportCommitResult,
    SamsaraImportStalePreviewError,
    commit_samsara_import,
    get_samsara_import_cache_epoch,
)
from src.samsara_preview import build_samsara_import_preview_in_session
from src.schedule_manager import (
    _activate_schedule_result_as_primary,
    _add_or_update_stacked_schedule_block,
)
from src.serialization import _serialize_schedule_result
from src.state_persistence import (
    _add_new_driver_to_roster_db,
    _load_extended_state_from_db,
    _persist_and_sync_state_async,
    _remove_driver_from_roster_db,
    _save_draft_bundle_to_db,
    _save_email_settings_and_log_to_db,
)
from src.swap_routes import (
    SwapConflictError,
    SwapRequestCreatePayload,
    SwapStatusUpdatePayload,
    _execute_swap_status_update,
    _load_roster_drivers_from_db,
    list_swap_requests_db,
    submit_swap_request_db,
    update_swap_status_db,
)
from tests.conftest import REPO_ROOT, AttrDict, install_thread_isolated_session_state

_SCHEMA_NAME_RE = re.compile(r"^neon_it_[0-9a-f]{12}(?:_restore)?$")
_MGR_CTX = AuthContext.manager("fleet.manager@example.com")
_UNAUTH_CTX = AuthContext.unauthenticated()
_PERFORMANCE_TABLES: frozenset[str] = frozenset(
    {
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
    }
)


async def _assert_current_schema(engine: AsyncEngine, expected_schema: str) -> None:
    """Asserts `SELECT current_schema()` equals the isolated non-public ephemeral schema."""
    assert expected_schema != "public"
    assert _SCHEMA_NAME_RE.fullmatch(expected_schema)
    async with engine.connect() as conn:
        active = (await conn.execute(text("SELECT current_schema()"))).scalar_one()
        assert active == expected_schema, (
            f"Expected ephemeral schema {expected_schema!r}, got {active!r}"
        )


def _resolve_direct_neon_dev_url() -> str:
    """
    Resolves `LOCAL_DEV_DATABASE_URL` when `RUN_NEON_INTEGRATION_TESTS=1` is enabled.
    Reads `.env` via `dotenv_values()` without mutating `os.environ` if the variable is not
    already exported, and skips cleanly when opt-in integration testing is disabled.
    """
    if os.getenv("RUN_NEON_INTEGRATION_TESTS", "").strip().lower() not in (
        "1",
        "true",
        "yes",
    ):
        pytest.skip(
            "Set RUN_NEON_INTEGRATION_TESTS=1 and LOCAL_DEV_DATABASE_URL to run Neon integration tests."
        )

    raw_url = os.getenv("LOCAL_DEV_DATABASE_URL", "").strip()
    if not raw_url:
        env_path = REPO_ROOT / ".env"
        if env_path.is_file():
            raw_url = str(
                dotenv_values(env_path).get("LOCAL_DEV_DATABASE_URL") or ""
            ).strip()

    if not raw_url:
        pytest.skip("LOCAL_DEV_DATABASE_URL is not configured.")

    normalized = normalize_database_url(raw_url)
    hostname = (urlsplit(normalized).hostname or "").strip().lower()
    if not hostname or any(
        tok in hostname for tok in ("<", ">", "ep-example", "ep-your-dev-branch")
    ):
        pytest.fail(
            "LOCAL_DEV_DATABASE_URL points to a placeholder host; configure a real Neon dev branch."
        )
    if "-pooler" in hostname:
        pytest.fail(
            "LOCAL_DEV_DATABASE_URL must target a direct (non-'-pooler') Neon dev endpoint for DDL/tests."
        )
    return normalized


def _make_alembic_config(alembic_url: str) -> Config:
    """Builds an Alembic Config targeting `alembic/` with the given database URL."""
    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", alembic_url)
    return cfg


def _build_schema_engine(
    normalized_url: str, schema_name: str | None = None
) -> AsyncEngine:
    """
    Builds a NullPool AsyncEngine with verified Neon TLS and optional isolated `search_path`.
    Uses a SQLAlchemy `connect` listener executing `SET search_path` because Neon's serverless
    proxy ignores `search_path` in the PostgreSQL startup packet (`server_settings`).
    """
    clean_url, connect_args = build_asyncpg_connect_args(normalized_url)
    if schema_name is not None and not _SCHEMA_NAME_RE.fullmatch(schema_name):
        raise ValueError(f"Unsafe ephemeral schema name: {schema_name!r}")

    engine = create_async_engine(
        clean_url,
        poolclass=NullPool,
        connect_args=connect_args,
        echo=False,
    )
    if schema_name is not None:

        @event.listens_for(engine.sync_engine, "connect")
        def _set_isolated_search_path(
            dbapi_connection: Any, _connection_record: Any
        ) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute(f'SET search_path TO "{schema_name}"')
            cursor.close()

    return engine


async def _run_alembic_on_engine(
    engine: AsyncEngine,
    alembic_url: str,
    op_fn: Callable[[Config], None],
) -> None:
    """Executes an Alembic command on a live Neon connection with `lock_timeout` and `statement_timeout`."""
    cfg = _make_alembic_config(alembic_url)
    async with engine.connect() as conn:
        await conn.execute(text("SET lock_timeout = '5s'"))
        await conn.execute(text("SET statement_timeout = '30s'"))
        await conn.commit()

        def _sync_migrate(sync_conn: Connection) -> None:
            cfg.attributes["connection"] = sync_conn
            op_fn(cfg)

        await conn.run_sync(_sync_migrate)
        if conn.in_transaction():
            await conn.commit()


async def _noop_init_db(*_args: object, **_kwargs: object) -> None:
    """No-op replacement for `swap_routes.init_db` when the ephemeral Neon schema is already Alembic-migrated."""


@pytest_asyncio.fixture
async def neon_raw_schema() -> AsyncGenerator[tuple[AsyncEngine, str, str], None]:
    """
    Creates an empty ephemeral PostgreSQL schema on `LOCAL_DEV_DATABASE_URL`, yields
    `(schema_engine, schema_name, normalized_url)`, and drops the schema on teardown.
    """
    normalized_url = _resolve_direct_neon_dev_url()
    schema_name = f"neon_it_{uuid.uuid4().hex[:12]}"
    assert _SCHEMA_NAME_RE.fullmatch(schema_name)

    admin_engine = _build_schema_engine(normalized_url)
    async with admin_engine.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema_name}"'))

    schema_engine = _build_schema_engine(normalized_url, schema_name=schema_name)
    try:
        # Fail closed before yielding if the connection did not bind to the ephemeral schema
        async with schema_engine.connect() as verify_conn:
            active_schema = (
                await verify_conn.execute(text("SELECT current_schema()"))
            ).scalar_one()
            assert active_schema == schema_name, (
                f"Refusing to run integration test: expected schema {schema_name!r}, got {active_schema!r}"
            )
        yield schema_engine, schema_name, normalized_url
    finally:
        await schema_engine.dispose()
        try:
            async with admin_engine.begin() as conn:
                await conn.execute(
                    text(f'DROP SCHEMA IF EXISTS "{schema_name}" CASCADE')
                )
        finally:
            await admin_engine.dispose()


@pytest_asyncio.fixture
async def neon_migrated_factory(
    neon_raw_schema: tuple[AsyncEngine, str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[tuple[async_sessionmaker[AsyncSession], AsyncEngine, str], None]:
    """
    Upgrades the ephemeral Neon schema to Alembic `head` and yields a session factory capable
    of opening multiple independent concurrent PostgreSQL connections.
    """
    schema_engine, schema_name, normalized_url = neon_raw_schema
    await _run_alembic_on_engine(
        schema_engine, normalized_url, lambda cfg: command.upgrade(cfg, "head")
    )

    # Schema is already migrated by Alembic; keep `swap_routes` from touching the default `public` engine.
    monkeypatch.setattr(swap_routes_mod, "init_db", _noop_init_db)

    factory = async_sessionmaker(
        bind=schema_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )
    yield factory, schema_engine, schema_name


def _make_two_person_bundle(
    *,
    long_driver_name: str = "D" * 64,
    week1_start: date = date(2026, 10, 25),
) -> tuple[
    list[VehicleSpec],
    list[DriverProfile],
    SystemConstraintParams,
    CycleDateConfig,
    SolverConfig,
    ScheduleResult,
]:
    """Builds a minimal 2-person crew schedule containing `'Afternoon (Seat 2)'` and a 76-char called-out cell."""
    fleet = [
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=2),
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=1),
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
            two_person_qualified=True,
        ),
        DriverProfile(
            name="Jordan",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            two_person_qualified=True,
        ),
        DriverProfile(
            name=long_driver_name,
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            two_person_qualified=True,
        ),
    ]
    sys_params = SystemConstraintParams(
        total_driver_headcount=3,
        morning_drivers_headcount=1,
        afternoon_drivers_headcount=2,
    )
    cycle_dates = CycleDateConfig(week1_start=week1_start, cycle_length_days=14)
    config = SolverConfig()

    seat2_shift = f"Afternoon{SEAT_2_SUFFIX}"
    day0_lbl, day0_iso = cycle_dates.day_labels[0][2], cycle_dates.day_labels[0][3]
    day1_lbl, day1_iso = cycle_dates.day_labels[1][2], cycle_dates.day_labels[1][3]
    day2_lbl, day2_iso = cycle_dates.day_labels[2][2], cycle_dates.day_labels[2][3]

    assignments = [
        AssignmentRecord(
            day_idx=0,
            week_num=1,
            day_label=day0_lbl,
            calendar_date=day0_iso,
            vehicle="102",
            shift=seat2_shift,
            driver=long_driver_name,
        ),
        AssignmentRecord(
            day_idx=1,
            week_num=1,
            day_label=day1_lbl,
            calendar_date=day1_iso,
            vehicle="102",
            shift="Morning",
            driver="Alex",
        ),
        AssignmentRecord(
            day_idx=2,
            week_num=1,
            day_label=day2_lbl,
            calendar_date=day2_iso,
            vehicle="102",
            shift="Morning",
            driver="Jordan",
        ),
    ]
    grid_lookup: dict[tuple[int, str, str], str] = {
        (0, "102", seat2_shift): long_driver_name,
        (0, "102", "Afternoon"): f"CALLED OUT: {long_driver_name}",
        (1, "102", "Morning"): "Alex",
        (2, "102", "Morning"): "Jordan",
    }
    driver_lookup: dict[tuple[str, int], tuple[str, str]] = {
        (d.name, day_idx): ("OFF", "—")
        for d in drivers
        for day_idx in range(cycle_dates.cycle_length_days)
    }
    driver_lookup[(long_driver_name, 0)] = (seat2_shift, "102")
    driver_lookup[("Alex", 1)] = ("Morning", "102")
    driver_lookup[("Jordan", 2)] = ("Morning", "102")

    res = ScheduleResult(
        status="OPTIMAL",
        objective_value=42.0,
        solve_time_seconds=0.12,
        fleet=fleet,
        system_params=sys_params,
        cycle_dates=cycle_dates,
        driver_profiles=drivers,
        assignments=assignments,
        grid_lookup=grid_lookup,
        driver_lookup=driver_lookup,
        config=config,
    )
    return fleet, drivers, sys_params, cycle_dates, config, res


# ==============================================================================
# 1. ALEMBIC UPGRADE -> DOWNGRADE -> UPGRADE & POSTGRESQL CONSTRAINT VERIFICATION
# ==============================================================================


@pytest.mark.asyncio
async def test_neon_alembic_upgrade_downgrade_upgrade_and_constraints(
    neon_raw_schema: tuple[AsyncEngine, str, str],
) -> None:
    """Verifies real Alembic 0001+0002+0003 upgrade/downgrade/upgrade, column widths, functional index, driver FK drop, JSONB/TIMESTAMPTZ, and CheckConstraints."""
    schema_engine, schema_name, normalized_url = neon_raw_schema

    async def _inspect_pg_schema() -> tuple[
        set[str], dict[tuple[str, str], tuple[str, int | None, str]]
    ]:
        async with schema_engine.connect() as conn:
            tbl_rows = (
                (
                    await conn.execute(
                        text(
                            "SELECT table_name FROM information_schema.tables "
                            "WHERE table_schema = :schema"
                        ),
                        {"schema": schema_name},
                    )
                )
                .scalars()
                .all()
            )
            col_rows = (
                await conn.execute(
                    text(
                        "SELECT table_name, column_name, data_type, character_maximum_length, is_nullable "
                        "FROM information_schema.columns "
                        "WHERE table_schema = :schema"
                    ),
                    {"schema": schema_name},
                )
            ).all()
        cols = {(r[0], r[1]): (str(r[2]), r[3], str(r[4])) for r in col_rows}
        return set(tbl_rows), cols

    async def _inspect_assignment_fks() -> list[tuple[str, str, str, bool]]:
        async with schema_engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT c.conname, a.attname, ref_c.relname, c.convalidated "
                        "FROM pg_constraint c "
                        "JOIN pg_class rel ON rel.oid = c.conrelid "
                        "JOIN pg_namespace n ON n.oid = rel.relnamespace "
                        "JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey) "
                        "JOIN pg_class ref_c ON ref_c.oid = c.confrelid "
                        "WHERE n.nspname = :schema AND rel.relname = 'assignment_records' AND c.contype = 'f'"
                    ),
                    {"schema": schema_name},
                )
            ).all()
        return [(str(r[0]), str(r[1]), str(r[2]), bool(r[3])) for r in rows]

    # 1. Upgrade to head (0001 -> 0002 -> 0003 -> 0004 -> 0005)
    await _run_alembic_on_engine(
        schema_engine, normalized_url, lambda cfg: command.upgrade(cfg, "head")
    )
    tables, cols = await _inspect_pg_schema()
    assert (
        {
            "app_security_settings",
            "driver_pins",
            "email_dispatch_logs",
            "ranking_policy_configs",
            "ranking_metric_definitions",
            "driver_ranking_values",
            "driver_rank_overrides",
            "alembic_version",
        }
        | _PERFORMANCE_TABLES
    ).issubset(tables)
    assert cols[("assignment_records", "shift")][1] == 32
    assert cols[("historical_grid_cells", "shift")][1] == 32
    assert cols[("historical_grid_cells", "assigned_value")][1] == 128
    assert cols[("swap_requests", "pto_day_indices")][0] == "jsonb"
    assert cols[("swap_requests", "vacated_slots")][0] == "jsonb"
    assert cols[("swap_requests", "request_kind")][2] == "YES"
    assert (
        cols[("app_security_settings", "updated_at")][0] == "timestamp with time zone"
    )
    assert ("driver_profiles", "hard_min_wkly") in cols
    assert ("solver_configs", "use_rank_priority_mode") in cols
    assert ("call_out_records", "is_excused") in cols
    assert ("tardiness_records", "incident_category") in cols

    fks_head = await _inspect_assignment_fks()
    assert not any(
        col == "driver" and ref == "driver_profiles" for _, col, ref, _ in fks_head
    )
    assert any(
        col == "vehicle" and ref == "vehicle_specs" for _, col, ref, _ in fks_head
    )

    async with schema_engine.connect() as conn:
        rev_head = (
            await conn.execute(text("SELECT version_num FROM alembic_version"))
        ).scalar_one()
        assert rev_head == "0005_driver_scorecards"
        convalidated = (
            await conn.execute(
                text(
                    "SELECT c.convalidated FROM pg_constraint c "
                    "JOIN pg_namespace n ON n.oid = c.connamespace "
                    "WHERE n.nspname = :schema AND c.conname = 'ck_swap_requests_request_kind'"
                ),
                {"schema": schema_name},
            )
        ).scalar_one()
        assert convalidated is True
        idx_def = (
            await conn.execute(
                text(
                    "SELECT indexdef FROM pg_indexes "
                    "WHERE schemaname = :schema AND tablename = 'driver_pins' "
                    "AND indexname = 'uq_driver_pins_lower_name'"
                ),
                {"schema": schema_name},
            )
        ).scalar_one()
        assert "UNIQUE INDEX" in idx_def.upper()
        assert "lower((driver_name)::text)" in idx_def.lower()

    # Verify Alembic 0002 functional unique index rejects case-variant duplicate driver PINs
    async with schema_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO driver_pins (driver_name, pin_hash, pin_salt, pin_version) "
                "VALUES ('Alex', 'scrypt$a', 'salt-a', 1)"
            )
        )
    with pytest.raises(IntegrityError):
        async with schema_engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO driver_pins (driver_name, pin_hash, pin_salt, pin_version) "
                    "VALUES ('alex', 'scrypt$b', 'salt-b', 1)"
                )
            )

    # 2a. Downgrade -1 cleanly reverses 0005 (drops 12 performance tables & additive columns)
    await _run_alembic_on_engine(
        schema_engine, normalized_url, lambda cfg: command.downgrade(cfg, "-1")
    )
    async with schema_engine.connect() as conn:
        rev_0004 = (
            await conn.execute(text("SELECT version_num FROM alembic_version"))
        ).scalar_one()
        assert rev_0004 == "0004_driver_rankings_and_excused"
    tables_0004, cols_0004 = await _inspect_pg_schema()
    assert _PERFORMANCE_TABLES.isdisjoint(tables_0004)
    assert ("ranking_policy_configs", "use_scorecard_ranking_inputs") not in cols_0004

    # 2b. Downgrade -1 cleanly reverses 0004 (drops 4 ranking tables & additive columns)
    await _run_alembic_on_engine(
        schema_engine, normalized_url, lambda cfg: command.downgrade(cfg, "-1")
    )
    async with schema_engine.connect() as conn:
        rev_0003 = (
            await conn.execute(text("SELECT version_num FROM alembic_version"))
        ).scalar_one()
        assert rev_0003 == "0003_drop_assignment_driver_fk"
    tables_0003, cols_0003 = await _inspect_pg_schema()
    assert {
        "ranking_policy_configs",
        "ranking_metric_definitions",
        "driver_ranking_values",
        "driver_rank_overrides",
    }.isdisjoint(tables_0003)
    assert ("driver_profiles", "hard_min_wkly") not in cols_0003

    # 3. Downgrade -1 cleanly reverses 0003 (restores validated fk_assignment_records_driver)
    await _run_alembic_on_engine(
        schema_engine, normalized_url, lambda cfg: command.downgrade(cfg, "-1")
    )
    async with schema_engine.connect() as conn:
        rev_0002 = (
            await conn.execute(text("SELECT version_num FROM alembic_version"))
        ).scalar_one()
        assert rev_0002 == "0002_driver_pins_lower_unique"
    fks_0002 = await _inspect_assignment_fks()
    assert any(
        name == "fk_assignment_records_driver"
        and col == "driver"
        and ref == "driver_profiles"
        and validated is True
        for name, col, ref, validated in fks_0002
    )

    # 3. Downgrade -1 cleanly reverses 0002 (drops functional index while preserving driver_pins rows)
    await _run_alembic_on_engine(
        schema_engine, normalized_url, lambda cfg: command.downgrade(cfg, "-1")
    )
    async with schema_engine.connect() as conn:
        rev_0001 = (
            await conn.execute(text("SELECT version_num FROM alembic_version"))
        ).scalar_one()
        assert rev_0001 == "0001_neon_hardening_and_auth"
        idx_cnt = (
            await conn.execute(
                text(
                    "SELECT COUNT(*) FROM pg_indexes "
                    "WHERE schemaname = :schema AND indexname = 'uq_driver_pins_lower_name'"
                ),
                {"schema": schema_name},
            )
        ).scalar_one()
        assert idx_cnt == 0
        surviving_pin = (
            await conn.execute(text("SELECT driver_name FROM driver_pins"))
        ).scalar_one()
        assert surviving_pin == "Alex"

    # 4. Downgrade -1 again cleanly reverses 0001 without dropping baseline tables
    await _run_alembic_on_engine(
        schema_engine, normalized_url, lambda cfg: command.downgrade(cfg, "-1")
    )
    tables_down, cols_down = await _inspect_pg_schema()
    assert {"app_security_settings", "driver_pins", "email_dispatch_logs"}.isdisjoint(
        tables_down
    )
    assert cols_down[("assignment_records", "shift")][1] == 16
    assert cols_down[("historical_grid_cells", "shift")][1] == 16
    assert cols_down[("historical_grid_cells", "assigned_value")][1] == 64
    assert ("swap_requests", "request_kind") not in cols_down

    # 5. Seed pre-0001 legacy rows and re-upgrade to head (0001 -> 0002 -> 0003) to confirm lossless migration
    async with schema_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO vehicle_specs (vehicle_id, status, shifts_per_day, display_order) VALUES ('102', 'Active', 2, 0)"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO driver_profiles "
                "(name, shift_type, status, avail_days_per_wk, min_wkly, max_wkly, target_2wk, "
                "target_w1, target_w2, require_consecutive_days, min_weekend_days_off, "
                "max_consecutive_days, priority_boost, previous_cycle_shifts, last_30_days_shifts, "
                "custom_notes, roster_order) "
                "VALUES ('Alex', 'Morning', 'Active', 7, 3, 5, 8, 4, 4, false, 0, 5, false, 0, 8, '', 0)"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO assignment_records "
                "(day_idx, week_num, day_label, calendar_date, vehicle, shift, driver) "
                "VALUES (0, 1, 'Sun 10/25', '2026-10-25', '102', 'Morning', 'Alex')"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO swap_requests "
                "(id, submitted_at, week_of, driver1, driver2, driver1_day, driver1_shift, "
                "driver1_vehicle, driver2_day, driver2_shift, driver2_vehicle, "
                "open_shift_request_mode, notes, status) VALUES "
                "('legacy-pg-1', '2026-10-25', '2026-10-25', 'Alex', 'Jordan', 'Sun 10/25', "
                "'Morning', '102', 'Mon 10/26', 'Morning', '102', 'swap', 'pre-0001 row', 'Pending')"
            )
        )

    await _run_alembic_on_engine(
        schema_engine, normalized_url, lambda cfg: command.upgrade(cfg, "head")
    )
    tables_up, cols_up = await _inspect_pg_schema()
    assert {"app_security_settings", "driver_pins", "email_dispatch_logs"}.issubset(
        tables_up
    )
    assert cols_up[("assignment_records", "shift")][1] == 32
    fks_final = await _inspect_assignment_fks()
    assert not any(
        col == "driver" and ref == "driver_profiles" for _, col, ref, _ in fks_final
    )
    assert any(
        col == "vehicle" and ref == "vehicle_specs" for _, col, ref, _ in fks_final
    )

    async with schema_engine.connect() as conn:
        rev_final = (
            await conn.execute(text("SELECT version_num FROM alembic_version"))
        ).scalar_one()
        assert rev_final == "0005_driver_scorecards"
        idx_rebuilt = (
            await conn.execute(
                text(
                    "SELECT COUNT(*) FROM pg_indexes "
                    "WHERE schemaname = :schema AND indexname = 'uq_driver_pins_lower_name'"
                ),
                {"schema": schema_name},
            )
        ).scalar_one()
        assert idx_rebuilt == 1

    factory = async_sessionmaker(
        bind=schema_engine, class_=AsyncSession, expire_on_commit=False
    )
    async with factory() as session:
        legacy_assign = (
            await session.execute(select(AssignmentRecordORM))
        ).scalar_one()
        legacy_swap = await session.get(SwapRequest, "legacy-pg-1")
        assert (legacy_assign.shift, legacy_assign.driver) == ("Morning", "Alex")
        assert (
            legacy_swap is not None
            and legacy_swap.request_kind is None
            and legacy_swap.notes == "pre-0001 row"
        )

        # Verify PostgreSQL CheckConstraints reject invalid rows
        for invalid_obj in (
            AppSecuritySettingsORM(
                id=2, passcode_hash="x", passcode_salt="s", passcode_version=1
            ),
            EmailDispatchLogORM(
                category="Swap", subject="Bad", recipients=[], delivery_status="bogus"
            ),
            SwapRequest(
                id="bad-kind-pg",
                driver1="Alex",
                driver2="Jordan",
                openShiftRequestMode="swap",
                request_kind="invalid_kind",
                status="Pending",
            ),
        ):
            session.add(invalid_obj)
            with pytest.raises(IntegrityError):
                await session.commit()
            await session.rollback()


# ==============================================================================
# 2. 2-PERSON AFTERNOON SEAT 2 SAVE / LOAD / ARCHIVE & SCOPED FACTORY RESET
# ==============================================================================


@pytest.mark.asyncio
async def test_neon_two_person_seat2_save_archive_and_scoped_reset(
    neon_migrated_factory: tuple[async_sessionmaker[AsyncSession], AsyncEngine, str],
) -> None:
    """Verifies `'Afternoon (Seat 2)'` and 76-char `CALLED OUT` cells persist, archive, and survive scoped reset."""
    factory, _, _ = neon_migrated_factory
    long_driver = "D" * 64
    seat2_shift = f"Afternoon{SEAT_2_SUFFIX}"
    called_out_cell = f"CALLED OUT: {long_driver}"
    fleet, drivers, sys_params, cycle_dates, config, res = _make_two_person_bundle(
        long_driver_name=long_driver
    )

    async with factory() as session:
        await save_persistent_app_state(
            fleet,
            drivers,
            sys_params,
            cycle_dates,
            config,
            res,
            session=session,
            auth_context=_MGR_CTX,
        )
        # Seed Draft (`id=2`), Stacked (`id=3`), and Settings (`id=5`) rows to verify reset scoping
        now_utc = datetime.now(UTC)
        session.add_all(
            [
                ActiveScheduleMetadataORM(
                    id=DRAFT_SANDBOX_META_ID,
                    status="DRAFT",
                    objective_value=0.0,
                    solve_time_seconds=0.0,
                    grid_lookup_serialized={PAYLOAD_JSON_KEY: '{"draft": true}'},
                    driver_lookup_serialized={},
                    saved_at=now_utc,
                ),
                ActiveScheduleMetadataORM(
                    id=STACKED_BLOCKS_META_ID,
                    status="STACKED",
                    objective_value=0.0,
                    solve_time_seconds=0.0,
                    grid_lookup_serialized={PAYLOAD_JSON_KEY: '{"blocks": []}'},
                    driver_lookup_serialized={},
                    saved_at=now_utc,
                ),
                ActiveScheduleMetadataORM(
                    id=EMAIL_SETTINGS_META_ID,
                    status="EMAIL_SETTINGS",
                    objective_value=0.0,
                    solve_time_seconds=0.0,
                    grid_lookup_serialized={
                        PAYLOAD_JSON_KEY: '{"smtp_config": {"host": "smtp.example.com"}}'
                    },
                    driver_lookup_serialized={},
                    saved_at=now_utc,
                ),
            ]
        )
        archived = await archive_current_schedule(
            res,
            cycle_label="Neon Seat 2 Cycle",
            notes="2-crew integration check",
            session=session,
            auth_context=_MGR_CTX,
        )
        await session.commit()

    # Load from a fresh PostgreSQL session and verify zero truncation + read RBAC
    driver_ctx = AuthContext.driver(passcode_version=1)
    async with factory() as session:
        with pytest.raises(AuthorizationError):
            await load_persistent_app_state(
                session=session, raise_on_error=False, auth_context=_UNAUTH_CTX
            )
        loaded = await load_persistent_app_state(
            session=session, auth_context=driver_ctx
        )
        assert loaded is not None
        _, _, _, _, _, loaded_res = loaded
        assert _get_vehicle_crew_size("102", result=loaded_res) == 2
        assert any(
            a.shift == seat2_shift and a.driver == long_driver
            for a in loaded_res.assignments
        )
        assert loaded_res.grid_lookup[(0, "102", seat2_shift)] == long_driver
        assert loaded_res.grid_lookup[(0, "102", "Afternoon")] == called_out_cell

        cells = (
            (
                await session.execute(
                    select(HistoricalGridCellORM).where(
                        HistoricalGridCellORM.record_id == archived.record_id
                    )
                )
            )
            .scalars()
            .all()
        )
        cell_map = {(c.day_idx, c.vehicle_id, c.shift): c.assigned_value for c in cells}
        assert cell_map[(0, "102", seat2_shift)] == long_driver
        assert cell_map[(0, "102", "Afternoon")] == called_out_cell

        # Scoped Factory Reset clears primary state (id=1) while preserving id=2,3,5 and archives
        await reset_persistent_app_state(session=session, auth_context=_MGR_CTX)
        await session.commit()

    async with factory() as session:
        assert (
            await load_persistent_app_state(session=session, auth_context=_MGR_CTX)
            is None
        )
        assert (
            await session.get(ActiveScheduleMetadataORM, PRIMARY_ACTIVE_META_ID) is None
        )
        assert (
            await session.get(ActiveScheduleMetadataORM, DRAFT_SANDBOX_META_ID)
            is not None
        )
        assert (
            await session.get(ActiveScheduleMetadataORM, STACKED_BLOCKS_META_ID)
            is not None
        )
        assert (
            await session.get(ActiveScheduleMetadataORM, EMAIL_SETTINGS_META_ID)
            is not None
        )
        history = await load_schedule_history(session=session, auth_context=_MGR_CTX)
        assert any(rec.record_id == archived.record_id for rec in history)


# ==============================================================================
# 3. PASSCODE ROTATION & IMMEDIATE STALE-SESSION KICKOUT ON REAL POSTGRESQL
# ==============================================================================


@pytest.mark.asyncio
async def test_neon_passcode_rotation_invalidates_driver_session(
    neon_migrated_factory: tuple[async_sessionmaker[AsyncSession], AsyncEngine, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verifies salted scrypt passcode seeding, rotation via FOR UPDATE, and stale Driver session kickout."""
    factory, _, _ = neon_migrated_factory
    monkeypatch.setenv("APP_ACCESS_PASSCODE", "neon-initial-2026")
    driver_state = AttrDict()

    async with factory() as session:
        ok, err = await authenticate_app_passcode(
            "neon-initial-2026", session=session, session_state=driver_state
        )
        assert ok is True and err == ""
        assert driver_state["app_passcode_verified"] is True
        assert driver_state["app_passcode_version"] == 1
        await session.commit()

    # Active Driver session passes check at version 1
    async with factory() as session:
        ctx = await verify_session_passcode_current(
            session=session, session_state=driver_state
        )
        assert ctx.is_driver and ctx.passcode_version == 1

        # Unauthenticated and Driver callers are denied passcode rotation
        with pytest.raises(AuthorizationError):
            await rotate_shared_app_passcode(
                "hijack-9999", auth_context=_UNAUTH_CTX, session=session
            )
        with pytest.raises(AuthorizationError):
            await rotate_shared_app_passcode(
                "hijack-9999", auth_context=ctx, session=session
            )

        # Dispatch Manager rotates shared passcode -> passcode_version increments atomically to 2
        rotated = await rotate_shared_app_passcode(
            "neon-rotated-2026", auth_context=_MGR_CTX, session=session
        )
        assert rotated.passcode_version == 2
        assert rotated.updated_by == "fleet.manager@example.com"
        await session.commit()

    # Open Driver session (holding version 1) is immediately kicked out on next check
    async with factory() as session:
        with pytest.raises(AuthorizationError, match="rotated"):
            await verify_session_passcode_current(
                session=session, session_state=driver_state
            )
        assert driver_state["app_passcode_verified"] is False
        assert "app_passcode_version" not in driver_state

        # Old passcode is rejected; new passcode succeeds at version 2
        bad_ok, _ = await authenticate_app_passcode(
            "neon-initial-2026", session=session, session_state=driver_state
        )
        assert bad_ok is False
        good_ok, _ = await authenticate_app_passcode(
            "neon-rotated-2026", session=session, session_state=driver_state
        )
        assert good_ok is True
        assert driver_state["app_passcode_version"] == 2


# ==============================================================================
# 4. DRIVER PIN SELF-SETUP, DUPLICATE REFUSAL, MANAGER RESET & ROSTER SURVIVAL
# ==============================================================================


@pytest.mark.asyncio
async def test_neon_driver_pin_lifecycle_and_manager_reset(
    neon_migrated_factory: tuple[async_sessionmaker[AsyncSession], AsyncEngine, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verifies Driver PIN self-setup, duplicate refusal, Manager reset invalidation, and roster-delete survival."""
    factory, _, _ = neon_migrated_factory
    monkeypatch.setenv("APP_ACCESS_PASSCODE", "neon-pin-gate")
    driver_state = AttrDict()

    async with factory() as session:
        session.add(
            DriverProfileORM(name="Alex", shift_type="Morning", status="Active")
        )
        await session.flush()
        ok, _ = await authenticate_app_passcode(
            "neon-pin-gate", session=session, session_state=driver_state
        )
        assert ok is True

        # Initial self-registration succeeds at pin_version=1
        reg = await register_driver_pin(
            "Alex", "4829", session=session, session_state=driver_state
        )
        assert reg.has_pin is True and reg.pin_version == 1
        await session.commit()

    async with factory() as session:
        # Exact and case-variant duplicate self-registrations are refused (enforced by uq_driver_pins_lower_name)
        with pytest.raises(DriverPinAlreadySetError):
            await register_driver_pin(
                "Alex", "7391", session=session, session_state=driver_state
            )
        with pytest.raises(DriverPinAlreadySetError):
            await register_driver_pin(
                "alex", "8462", session=session, session_state=driver_state
            )

        # Wrong PIN fails; correct PIN verifies; session check passes
        bad_pin, _ = await authenticate_driver_pin(
            "Alex", "0000", session=session, session_state=driver_state
        )
        assert bad_pin is False
        ok_pin, _ = await authenticate_driver_pin(
            "Alex", "4829", session=session, session_state=driver_state
        )
        assert ok_pin is True
        verified_ctx = await verify_session_driver_pin_current(
            session=session, session_state=driver_state
        )
        assert (
            verified_ctx.driver_pin_verified is True
            and verified_ctx.driver_pin_version == 1
        )

        # Unauthenticated and Driver callers are denied Manager PIN reset
        with pytest.raises(AuthorizationError):
            await manager_reset_driver_pin(
                "Alex", auth_context=_UNAUTH_CTX, session=session
            )
        with pytest.raises(AuthorizationError):
            await manager_reset_driver_pin(
                "Alex", auth_context=verified_ctx, session=session
            )

        # Manager clears PIN -> row keeps CLEARED marker & bumps pin_version to 2
        cleared = await manager_reset_driver_pin(
            "Alex", new_pin=None, auth_context=_MGR_CTX, session=session
        )
        assert cleared.has_pin is False
        await session.commit()

    async with factory() as session:
        raw_pin_row = await session.get(DriverPinORM, "Alex")
        assert raw_pin_row is not None
        assert raw_pin_row.pin_hash == CLEARED_DRIVER_PIN_HASH
        assert raw_pin_row.pin_version == 2

        # Previously verified Driver session (pin_version=1) loses PIN identity immediately
        with pytest.raises(AuthorizationError, match="reset"):
            await verify_session_driver_pin_current(
                session=session, session_state=driver_state
            )
        assert "verified_driver_name" not in driver_state

        # Re-registration continues monotonic sequence to pin_version=3 (never repeats 1)
        rereg = await register_driver_pin(
            "Alex", "6174", session=session, session_state=driver_state
        )
        assert rereg.has_pin is True and rereg.pin_version == 3

        # Delete `driver_profiles` row; `driver_pins` survives roster reloads (read-only status)
        # while active-roster PIN registration/verification fails closed
        await session.execute(delete(DriverProfileORM))
        await session.commit()

        surviving = await get_driver_pin_status("Alex", session=session)
        assert surviving.has_pin is True and surviving.pin_version == 3
        with pytest.raises(AuthorizationError, match="active roster"):
            await authenticate_driver_pin(
                "Alex", "6174", session=session, session_state=driver_state
            )
        with pytest.raises(AuthorizationError, match="active roster"):
            await verify_session_driver_pin_current(
                session=session, session_state=driver_state
            )


# ==============================================================================
# 5. CONCURRENT SWAP APPROVAL ROW LOCKING & STRUCTURED MULTI-DAY PTO ON POSTGRES
# ==============================================================================


@pytest.mark.asyncio
async def test_neon_concurrent_swap_row_locking_and_structured_pto(
    neon_migrated_factory: tuple[async_sessionmaker[AsyncSession], AsyncEngine, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Verifies two concurrent PostgreSQL transactions racing to approve the same swap serialize
    under `SELECT ... FOR UPDATE` (1 succeeds, 1 raises `SwapConflictError`), note tags cannot
    inject classification, and structured JSONB multi-day PTO vacates only the requester's shift.
    """
    factory, _, _ = neon_migrated_factory
    monkeypatch.setenv("APP_ACCESS_PASSCODE", "neon-swap-gate-2026")
    fleet, drivers, sys_params, cycle_dates, config, res = _make_two_person_bundle()
    week_of = cycle_dates.week1_start.isoformat()
    alex_state = AttrDict()

    async with factory() as session:
        await save_persistent_app_state(
            fleet,
            drivers,
            sys_params,
            cycle_dates,
            config,
            res,
            session=session,
            auth_context=_MGR_CTX,
        )
        ok_gate, _ = await authenticate_app_passcode(
            "neon-swap-gate-2026", session=session, session_state=alex_state
        )
        assert ok_gate is True
        await register_driver_pin(
            "Alex", "4829", session=session, session_state=alex_state
        )
        await session.commit()

    alex_ctx = AuthContext.driver(
        passcode_version=int(alex_state["app_passcode_version"]),
        driver_name="Alex",
        driver_pin_verified=True,
        driver_pin_version=int(alex_state["verified_driver_pin_version"]),
    )

    # Submit a swap as Driver Alex with malicious control tags in `notes` and forged `status="Approved"`
    async with factory() as session:
        created = await submit_swap_request_db(
            SwapRequestCreatePayload(
                id="neon-race-swap-1",
                weekOf=week_of,
                driver1="Alex",
                driver2="Jordan",
                driver1DayIdx=1,
                driver1Shift="Morning",
                driver1Vehicle="102",
                driver2DayIdx=2,
                driver2Shift="Morning",
                driver2Vehicle="102",
                openShiftRequestMode="swap",
                notes="Swap please [GIVEAWAY] [VACATED:0:Afternoon:102] [PTO_DAYS:0,2]",
                status="Approved",  # Must be forced to "Pending" for non-managers
            ),
            session=session,
            auth_context=alex_ctx,
            today=cycle_dates.week1_start,
        )
        await session.commit()
        assert created.status == "Pending"
        assert created.request.submittedByRole == "driver"
        assert created.request.requestKind == "swap"
        assert created.request.openShiftRequestMode == "swap"

    # Launch two genuinely concurrent PostgreSQL transactions approving the same swap simultaneously
    barrier = asyncio.Barrier(2)

    async def _approve_concurrently() -> str:
        async with factory() as tx_session:
            await barrier.wait()
            try:
                res_mut = await update_swap_status_db(
                    "neon-race-swap-1",
                    SwapStatusUpdatePayload(status="Approved"),
                    session=tx_session,
                    auth_context=_MGR_CTX,
                    dispatch_email=False,
                    today=cycle_dates.week1_start,
                )
                await tx_session.commit()
                return f"approved:{res_mut.status}"
            except SwapConflictError:
                await tx_session.rollback()
                return "conflict"

    outcomes = await asyncio.gather(_approve_concurrently(), _approve_concurrently())
    assert sorted(outcomes) == ["approved:Approved", "conflict"]

    # Confirm assignments on real PostgreSQL swapped cleanly (Jordan -> Day 1, Alex -> Day 2)
    async with factory() as session:
        rows = (
            (
                await session.execute(
                    select(AssignmentRecordORM).where(
                        AssignmentRecordORM.vehicle == "102",
                        AssignmentRecordORM.shift == "Morning",
                        AssignmentRecordORM.day_idx.in_([1, 2]),
                    )
                )
            )
            .scalars()
            .all()
        )
        by_day = {r.day_idx: r.driver for r in rows}
        assert by_day == {1: "Jordan", 2: "Alex"}

        # Multi-day PTO covering an OFF day (day 3) + worked day (day 2, now Alex's) via JSONB columns
        pto_created = await submit_swap_request_db(
            SwapRequestCreatePayload(
                id="neon-pto-1",
                weekOf=week_of,
                driver1="Alex",
                driver2="TIME OFF",
                requestKind="time_off",
                ptoDayIndices=[2, 3],
                vacatedSlots=[{"day_idx": 2, "shift": "Morning", "vehicle": "102"}],
                notes="Personal travel",
            ),
            session=session,
            auth_context=alex_ctx,
            today=cycle_dates.week1_start,
        )
        assert pto_created.request.ptoDayIndices == [2, 3]
        assert pto_created.request.vacatedSlots == [
            {"day_idx": 2, "shift": "Morning", "vehicle": "102"}
        ]

        pto_approved = await update_swap_status_db(
            "neon-pto-1",
            SwapStatusUpdatePayload(status="Approved"),
            session=session,
            auth_context=_MGR_CTX,
            dispatch_email=False,
            today=cycle_dates.week1_start,
        )
        await session.commit()
        assert pto_approved.status == "Approved"

        # Alex's Day 2 shift was vacated while Jordan's Day 1 shift stayed untouched
        remaining = (
            (
                await session.execute(
                    select(AssignmentRecordORM).where(
                        AssignmentRecordORM.vehicle == "102",
                        AssignmentRecordORM.shift == "Morning",
                        AssignmentRecordORM.day_idx.in_([1, 2]),
                    )
                )
            )
            .scalars()
            .all()
        )
        assert {(r.day_idx, r.driver) for r in remaining} == {(1, "Jordan")}


# ==============================================================================
# 6. ALLOWED + DENIED ROLE ENFORCEMENT MATRIX & EMAIL LOG ISOLATION ON POSTGRES
# ==============================================================================


@pytest.mark.asyncio
async def test_neon_role_enforcement_matrix_and_email_log_isolation(
    neon_migrated_factory: tuple[async_sessionmaker[AsyncSession], AsyncEngine, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Verifies allowed + denied RBAC enforcement across Unauthenticated, Driver (passcode-only and
    PIN-verified), and Dispatch Manager against live PostgreSQL, including read/export guards,
    Driver note redaction, tardiness guards, and normalized `EmailDispatchLogORM` round-trips
    without mutating `id=5`.
    """
    factory, _, _ = neon_migrated_factory
    monkeypatch.setattr(st, "session_state", AttrDict())
    monkeypatch.setenv("APP_ACCESS_PASSCODE", "neon-rbac-gate-2026")
    fleet, drivers, sys_params, cycle_dates, config, res = _make_two_person_bundle()
    week_of = cycle_dates.week1_start.isoformat()

    alex_state = AttrDict()
    jordan_state = AttrDict()
    async with factory() as session:
        session.add_all(
            [
                DriverProfileORM(name="Alex", shift_type="Morning", status="Active"),
                DriverProfileORM(
                    name="Jordan", shift_type="Afternoon", status="Active"
                ),
            ]
        )
        await session.flush()
        ok_a, _ = await authenticate_app_passcode(
            "neon-rbac-gate-2026", session=session, session_state=alex_state
        )
        ok_j, _ = await authenticate_app_passcode(
            "neon-rbac-gate-2026", session=session, session_state=jordan_state
        )
        assert ok_a is True and ok_j is True
        await register_driver_pin(
            "Alex", "4829", session=session, session_state=alex_state
        )
        await register_driver_pin(
            "Jordan", "6174", session=session, session_state=jordan_state
        )
        await session.commit()

    driver_passcode_only = AuthContext.driver(passcode_version=1)
    alex_pin_ctx = AuthContext.driver(
        passcode_version=1,
        driver_name="Alex",
        driver_pin_verified=True,
        driver_pin_version=1,
    )
    jordan_pin_ctx = AuthContext.driver(
        passcode_version=1,
        driver_name="Jordan",
        driver_pin_verified=True,
        driver_pin_version=1,
    )

    async with factory() as session:
        # 1. Manager-only schedule/history/read/export guards: Unauthenticated & Driver denied
        for denied_ctx in (_UNAUTH_CTX, driver_passcode_only, alex_pin_ctx):
            with pytest.raises(AuthorizationError):
                await save_persistent_app_state(
                    fleet,
                    drivers,
                    sys_params,
                    cycle_dates,
                    config,
                    res,
                    session=session,
                    auth_context=denied_ctx,
                )
            with pytest.raises(AuthorizationError):
                await archive_current_schedule(
                    res, "Denied", session=session, auth_context=denied_ctx
                )
            with pytest.raises(AuthorizationError):
                await reset_persistent_app_state(
                    session=session, auth_context=denied_ctx
                )
            with pytest.raises(AuthorizationError):
                await load_schedule_history(session=session, auth_context=denied_ctx)
            with pytest.raises(AuthorizationError):
                await _db_record_tardiness(
                    "2026-10-26",
                    "Alex",
                    "102",
                    "Morning",
                    session=session,
                    auth_context=denied_ctx,
                )
            with pytest.raises(AuthorizationError):
                await _db_list_tardiness_records(
                    session=session, auth_context=denied_ctx
                )
            with pytest.raises(AuthorizationError):
                await save_smtp_configuration(
                    {
                        "host": "smtp.example.com",
                        "port": 587,
                        "user": "ops@example.com",
                    },
                    auth_context=denied_ctx,
                    session=session,
                )
            with pytest.raises(AuthorizationError):
                await load_recent_email_dispatch_logs(
                    session=session, auth_context=denied_ctx
                )
            with pytest.raises(AuthorizationError):
                export_schedule_to_excel(res, auth_context=denied_ctx)

        # Denied `load_schedule_history` calls must never trigger the empty-table seed write
        assert (
            len(
                (await session.execute(select(HistoricalCycleRecordORM)))
                .scalars()
                .all()
            )
            == 0
        )

        # Unauthenticated denied on passcode-gated reads even with `raise_on_error=False`
        with pytest.raises(AuthorizationError):
            await load_persistent_app_state(
                session=session, raise_on_error=False, auth_context=_UNAUTH_CTX
            )
        with pytest.raises(AuthorizationError):
            await _load_extended_state_from_db(
                session=session, auth_context=_UNAUTH_CTX
            )

        # Manager allowed on all privileged writes & `.xlsx` export
        await save_persistent_app_state(
            fleet,
            drivers,
            sys_params,
            cycle_dates,
            config,
            res,
            session=session,
            auth_context=_MGR_CTX,
        )
        tardy = await _db_record_tardiness(
            "2026-10-26",
            "Alex",
            "102",
            "Morning",
            notes="10m late",
            session=session,
            auth_context=_MGR_CTX,
        )
        assert tardy["driver"] == "Alex"
        tardy_rows = await _db_list_tardiness_records(
            session=session, auth_context=_MGR_CTX
        )
        assert len(tardy_rows) == 1

        xlsx_bytes = export_schedule_to_excel(res, auth_context=_MGR_CTX)
        assert xlsx_bytes[:2] == b"PK" and len(xlsx_bytes) > 512

        # Seed Draft (`id=2`), Archive Snapshot (`id=4`), and Settings (`id=5`) to verify extended-state RBAC
        await _save_draft_bundle_to_db(
            {"block_label": "Secret Draft", "grid": {"0|102|Morning": "Alex"}},
            session=session,
            auth_context=_MGR_CTX,
        )
        session.add(
            ActiveScheduleMetadataORM(
                id=ARCHIVE_SNAPSHOTS_META_ID,
                status="ARCHIVE_SNAPSHOTS (1)",
                objective_value=0.0,
                solve_time_seconds=0.0,
                grid_lookup_serialized={
                    PAYLOAD_JSON_KEY: '{"snapshots": {"c-1": {"label": "Prior"}}}'
                },
                driver_lookup_serialized={},
                saved_at=datetime.now(UTC),
            )
        )
        await _save_email_settings_and_log_to_db(
            custom_emails={"Alex": "alex.private@example.com"},
            smtp_config={
                "host": "smtp.example.com",
                "port": 587,
                "user": "dispatch@example.com",
                "password": "secret",
            },
            vehicle_crew_sizes={"102": 2, "101": 1},
            driver_two_person_qualified={"Alex": True, "Jordan": True},
            session=session,
            auth_context=_MGR_CTX,
        )
        await session.commit()

        # Extended-state RBAC: Driver sees zero drafts/archives/emails/SMTP, keeps operational crew/grid maps
        d_draft, _d_stacked, d_arch, d_meta = await _load_extended_state_from_db(
            session=session, auth_context=driver_passcode_only
        )
        assert d_draft is None
        assert d_arch == {}
        assert d_meta.get("vehicle_crew_sizes") == {"102": 2, "101": 1}
        assert d_meta.get("driver_two_person_qualified") == {
            "Alex": True,
            "Jordan": True,
        }
        assert "__primary_grid_serialized__" in d_meta
        assert "custom_driver_emails" not in d_meta
        assert "smtp_config" not in d_meta
        assert "email_dispatch_log" not in d_meta

        # Manager sees drafts, archives, and settings (with SMTP password stripped and no email_dispatch_log)
        m_draft, _m_stacked, m_arch, m_meta = await _load_extended_state_from_db(
            session=session, auth_context=_MGR_CTX
        )
        assert m_draft is not None and m_draft["block_label"] == "Secret Draft"
        assert "c-1" in m_arch
        assert m_meta["custom_driver_emails"]["Alex"] == "alex.private@example.com"
        assert "password" not in m_meta["smtp_config"]
        assert "email_dispatch_log" not in m_meta

        # Normalized `EmailDispatchLogORM` round-trip: newest-first ordering without mutating `id=5`
        before_id5 = await session.get(
            ActiveScheduleMetadataORM, EMAIL_SETTINGS_META_ID
        )
        assert before_id5 is not None
        before_id5_payload = dict(before_id5.grid_lookup_serialized or {})

        older_ts = datetime(2026, 10, 25, 10, 0, 0, tzinfo=UTC)
        newer_ts = older_ts + timedelta(minutes=5)
        older_log = await append_email_dispatch_log(
            {
                "created_at": older_ts,
                "category": "Swap",
                "subject": "Older Neon Dispatch",
                "recipients": ["alex@example.com"],
                "delivery_status": "prepared",
                "delivery": "Logged older event",
            },
            session=session,
        )
        newer_log = await append_email_dispatch_log(
            {
                "created_at": newer_ts,
                "category": "Alert",
                "subject": "Newer Neon Dispatch",
                "recipients": ["alex@example.com", "jordan@example.com"],
                "delivery_status": "sent",
                "delivery": "Delivered over TLS",
            },
            session=session,
        )
        await session.commit()
        assert older_log.id is not None and newer_log.id is not None

        recent_logs = await load_recent_email_dispatch_logs(
            limit=10, auth_context=_MGR_CTX, session=session
        )
        assert [entry["subject"] for entry in recent_logs] == [
            "Newer Neon Dispatch",
            "Older Neon Dispatch",
        ]
        assert recent_logs[0]["delivery_status"] == "sent"
        assert isinstance(recent_logs[0]["created_at"], str)
        assert recent_logs[0]["recipients"] == [
            "alex@example.com",
            "jordan@example.com",
        ]

        after_id5 = await session.get(ActiveScheduleMetadataORM, EMAIL_SETTINGS_META_ID)
        assert after_id5 is not None
        assert after_id5.grid_lookup_serialized == before_id5_payload

        # 2. Swap submission & listing RBAC + Driver View privacy redaction
        alex_payload = SwapRequestCreatePayload(
            id="neon-rbac-swap-1",
            weekOf=week_of,
            driver1="Alex",
            driver2="TIME OFF",
            requestKind="time_off",
            ptoDayIndices=[1],
            notes="Confidential medical appointment",
        )
        for denied_submit in (_UNAUTH_CTX, driver_passcode_only, jordan_pin_ctx):
            with pytest.raises(AuthorizationError):
                await submit_swap_request_db(
                    alex_payload, session=session, auth_context=denied_submit
                )

        # Own PIN-verified Driver allowed to submit
        submitted = await submit_swap_request_db(
            alex_payload,
            session=session,
            auth_context=alex_pin_ctx,
            today=cycle_dates.week1_start,
        )
        await session.commit()
        assert submitted.status == "Pending"

        # Listing: Unauthenticated denied; Jordan sees redacted notes; Alex & Manager see full notes
        with pytest.raises(AuthorizationError):
            await list_swap_requests_db(session, auth_context=_UNAUTH_CTX)

        jordan_view = await list_swap_requests_db(session, auth_context=jordan_pin_ctx)
        assert len(jordan_view) == 1 and jordan_view[0].notes == ""

        alex_view = await list_swap_requests_db(session, auth_context=alex_pin_ctx)
        assert (
            len(alex_view) == 1
            and alex_view[0].notes == "Confidential medical appointment"
        )

        mgr_view = await list_swap_requests_db(session, auth_context=_MGR_CTX)
        assert (
            len(mgr_view) == 1
            and mgr_view[0].notes == "Confidential medical appointment"
        )

        # Approval: Unauthenticated & Drivers denied; Manager allowed
        for denied_approve in (
            _UNAUTH_CTX,
            driver_passcode_only,
            alex_pin_ctx,
            jordan_pin_ctx,
        ):
            with pytest.raises(AuthorizationError):
                await update_swap_status_db(
                    "neon-rbac-swap-1",
                    SwapStatusUpdatePayload(status="Declined"),
                    session=session,
                    auth_context=denied_approve,
                    dispatch_email=False,
                )

        declined = await update_swap_status_db(
            "neon-rbac-swap-1",
            SwapStatusUpdatePayload(status="Declined"),
            session=session,
            auth_context=_MGR_CTX,
            dispatch_email=False,
        )
        await session.commit()
        assert declined.status == "Declined"

        # Confirm `HistoricalCycleRecordORM` remains clean when no archive was created in this test
        hist_count = len(
            (await session.execute(select(HistoricalCycleRecordORM))).scalars().all()
        )
        assert hist_count == 0


# ==============================================================================
# 7. CANONICAL LOCK ORDER & CONCURRENT ROSTER/PERSISTENCE SAFETY ON POSTGRES
# ==============================================================================


@pytest.mark.asyncio
async def test_neon_canonical_lock_order_and_concurrent_roster_writes(
    neon_migrated_factory: tuple[async_sessionmaker[AsyncSession], AsyncEngine, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Verifies Wave 6 canonical lock ordering (`SystemConstraintParamsORM(1)` -> `ActiveScheduleMetadataORM(1)`
    -> `ActiveScheduleMetadataORM(5)`) on live PostgreSQL SQL traces and confirms concurrent roster/settings
    transactions complete cleanly without PostgreSQL deadlocks.
    """
    factory, schema_engine, _ = neon_migrated_factory
    fleet, drivers, sys_params, cycle_dates, config, res = _make_two_person_bundle()

    @asynccontextmanager
    async def _ephemeral_db_session() -> AsyncGenerator[AsyncSession, None]:
        async with factory() as sess:
            yield sess

    monkeypatch.setattr(state_persistence_mod, "get_db_session", _ephemeral_db_session)
    monkeypatch.setattr(state_persistence_mod, "init_db", _noop_init_db)

    # Seed initial state + id=5 settings row so FOR UPDATE statements lock real PostgreSQL rows
    async with factory() as session:
        await save_persistent_app_state(
            fleet,
            drivers,
            sys_params,
            cycle_dates,
            config,
            res,
            session=session,
            auth_context=_MGR_CTX,
        )
        await _save_email_settings_and_log_to_db(
            custom_emails={"Alex": "alex@example.com"},
            vehicle_crew_sizes={"102": 2, "101": 1},
            driver_two_person_qualified={"Alex": True, "Jordan": True},
            session=session,
            auth_context=_MGR_CTX,
        )
        await session.commit()

    lock_events: list[str] = []

    def _record_locks(
        _conn: Any,
        _cursor: Any,
        statement: str,
        parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        sql_up = " ".join(statement.upper().split())
        if "FOR UPDATE" not in sql_up and "ON CONFLICT" not in sql_up:
            return
        if "SYSTEM_CONSTRAINT_PARAMS" in sql_up:
            lock_events.append("sys_params:1")
        elif "DRIVER_PROFILES" in sql_up and "FOR UPDATE" in sql_up:
            lock_events.append("driver_profiles")
        elif "ACTIVE_SCHEDULE_METADATA" in sql_up and "FOR UPDATE" in sql_up:
            param_vals = (
                list(parameters.values())
                if isinstance(parameters, dict)
                else list(parameters)
                if isinstance(parameters, (list, tuple))
                else []
            )
            row_id = next((v for v in param_vals if isinstance(v, int)), None)
            lock_events.append(f"meta:{row_id}")
        elif "DRIVER_PINS" in sql_up and "FOR UPDATE" in sql_up:
            lock_events.append("driver_pins")

    event.listen(schema_engine.sync_engine, "before_cursor_execute", _record_locks)
    try:
        # 1. `_add_new_driver_to_roster_db`: sys_params:1 -> driver_profiles -> meta:1 -> meta:5
        lock_events.clear()
        casey = DriverProfile(
            name="Casey",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=5,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            two_person_qualified=True,
        )
        async with factory() as session:
            await _add_new_driver_to_roster_db(
                casey, "casey@example.com", session=session, auth_context=_MGR_CTX
            )
            await session.commit()
        assert lock_events == ["sys_params:1", "driver_profiles", "meta:1", "meta:5"]

        # 2. `_remove_driver_from_roster_db`: sys_params:1 -> driver_profiles -> meta:1 -> meta:5 -> driver_pins
        lock_events.clear()
        async with factory() as session:
            await _remove_driver_from_roster_db(
                "Casey", session=session, auth_context=_MGR_CTX
            )
            await session.commit()
        assert lock_events == [
            "sys_params:1",
            "driver_profiles",
            "meta:1",
            "meta:5",
            "driver_pins",
        ]

        # 3. `_persist_and_sync_state_async(re_solve=False)`: sys_params:1 -> meta:1 -> meta:3 -> meta:5
        lock_events.clear()
        await _persist_and_sync_state_async(
            re_solve=False,
            anchor_ref=False,
            target_fleet=fleet,
            target_drivers=drivers,
            target_sys_params=sys_params,
            target_cycle_dates=cycle_dates,
            target_config=config,
            updated_crew_sizes={"102": 2, "101": 1},
            updated_driver_qual={"Alex": True, "Jordan": True},
            auth_context=_MGR_CTX,
        )
        assert lock_events == ["sys_params:1", "meta:1", "meta:3", "meta:5"]

        # 3b. `_execute_swap_status_update()` Case 2 (primary cycle with stacked mirror):
        # MUST acquire PostgreSQL `FOR UPDATE` on `meta:1` strictly BEFORE `meta:3` (D-008).
        monkeypatch.setattr(swap_routes_mod, "get_db_session", _ephemeral_db_session)
        monkeypatch.setattr(swap_routes_mod, "init_db", _noop_init_db)
        monkeypatch.setattr(
            swap_routes_mod,
            "send_status_notification_email",
            lambda *_a, **_kw: {"sent": False, "recipients": [], "error": None},
        )
        week_of = cycle_dates.week1_start.isoformat()
        mirror_block = _serialize_schedule_result(res, block_label="Primary Mirror")
        async with factory() as session:
            session.add(
                ActiveScheduleMetadataORM(
                    id=STACKED_BLOCKS_META_ID,
                    status="STACKED_BLOCKS (1)",
                    objective_value=0.0,
                    solve_time_seconds=0.0,
                    grid_lookup_serialized={
                        PAYLOAD_JSON_KEY: json.dumps({"blocks": [mirror_block]})
                    },
                    driver_lookup_serialized={},
                    saved_at=datetime.now(UTC),
                )
            )
            await submit_swap_request_db(
                SwapRequestCreatePayload(
                    id="neon-lock-order-swap-1",
                    weekOf=week_of,
                    driver1="Alex",
                    driver2="Jordan",
                    driver1DayIdx=1,
                    driver1Shift="Morning",
                    driver1Vehicle="102",
                    driver2DayIdx=2,
                    driver2Shift="Morning",
                    driver2Vehicle="102",
                    openShiftRequestMode="swap",
                ),
                session=session,
                auth_context=_MGR_CTX,
                today=cycle_dates.week1_start,
            )
            await session.commit()

        lock_events.clear()
        approved_swap = await _execute_swap_status_update(
            "neon-lock-order-swap-1",
            SwapStatusUpdatePayload(status="Approved"),
            auth_context=_MGR_CTX,
            today=cycle_dates.week1_start,
        )
        assert approved_swap.status == "Approved"
        assert approved_swap.scheduleUpdated is True
        assert lock_events[0] == "meta:1"
        assert set(lock_events[1:]) == {"meta:3"}

        lock_events.clear()
        reverted_swap = await _execute_swap_status_update(
            "neon-lock-order-swap-1",
            SwapStatusUpdatePayload(status="Pending"),
            auth_context=_MGR_CTX,
            allow_revert=True,
            today=cycle_dates.week1_start,
        )
        assert reverted_swap.status == "Pending"
        assert reverted_swap.scheduleUpdated is True
        assert lock_events[0] == "meta:1"
        assert set(lock_events[1:]) == {"meta:3"}

        # 3c. `update_swap_status_db()` default `dispatch_email=False` performs zero SMTP I/O
        # inside an open PostgreSQL transaction, and explicit `dispatch_email=True` raises RuntimeError.
        smtp_calls: list[tuple[Any, ...]] = []

        def _fail_if_smtp_called(*args: Any, **_kwargs: Any) -> dict[str, Any]:
            smtp_calls.append(args)
            raise AssertionError(
                "SMTP must not run inside an uncommitted PostgreSQL transaction"
            )

        monkeypatch.setattr(
            swap_routes_mod, "send_status_notification_email", _fail_if_smtp_called
        )
        async with factory() as tx_session:
            mut_res = await update_swap_status_db(
                "neon-lock-order-swap-1",
                SwapStatusUpdatePayload(status="Approved"),
                session=tx_session,
                auth_context=_MGR_CTX,
                today=cycle_dates.week1_start,
            )
            assert mut_res.status == "Approved"
            assert mut_res.emailSent is False
            assert tx_session.in_transaction() is True
            assert smtp_calls == []
            assert (
                await tx_session.execute(select(EmailDispatchLogORM))
            ).scalars().all() == []
            await tx_session.rollback()

        async with factory() as tx_session:
            # Start an explicit transaction via a read, then verify dispatch_email=True is rejected
            assert (
                await tx_session.get(SwapRequest, "neon-lock-order-swap-1") is not None
            )
            assert tx_session.in_transaction() is True
            with pytest.raises(RuntimeError, match="uncommitted caller transaction"):
                await update_swap_status_db(
                    "neon-lock-order-swap-1",
                    SwapStatusUpdatePayload(status="Approved"),
                    session=tx_session,
                    auth_context=_MGR_CTX,
                    dispatch_email=True,
                )
            assert smtp_calls == []
            await tx_session.rollback()
    finally:
        event.remove(schema_engine.sync_engine, "before_cursor_execute", _record_locks)

    # Clear the synthetic Primary Mirror inserted in step 3b while keeping the Meta(3) row
    # present so step 5 still locks real id=3 without tripping the Primary-vs-Stacked overlap guard.
    async with factory() as session:
        stk_meta = await session.get(ActiveScheduleMetadataORM, STACKED_BLOCKS_META_ID)
        assert stk_meta is not None
        stk_meta.status = "STACKED_BLOCKS (0)"
        stk_meta.grid_lookup_serialized = {PAYLOAD_JSON_KEY: json.dumps({"blocks": []})}
        await session.commit()

    # 4. Concurrent PostgreSQL transactions adding distinct drivers serialize with zero deadlock
    barrier = asyncio.Barrier(2)

    async def _add_concurrent_driver(name: str, email: str) -> str:
        drv = DriverProfile(
            name=name,
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=5,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
        )
        async with factory() as tx_session:
            await barrier.wait()
            await _add_new_driver_to_roster_db(
                drv, email, session=tx_session, auth_context=_MGR_CTX
            )
            await tx_session.commit()
        return name

    added = await asyncio.wait_for(
        asyncio.gather(
            _add_concurrent_driver("Taylor", "taylor@example.com"),
            _add_concurrent_driver("Riley", "riley@example.com"),
        ),
        timeout=20.0,
    )
    assert sorted(added) == ["Riley", "Taylor"]

    async with factory() as session:
        roster_names = set(
            (await session.execute(select(DriverProfileORM.name))).scalars().all()
        )
        assert {"Taylor", "Riley"}.issubset(roster_names)
        _, _, _, meta_bundle = await _load_extended_state_from_db(
            session=session, auth_context=_MGR_CTX
        )
        assert meta_bundle["custom_driver_emails"]["Taylor"] == "taylor@example.com"
        assert meta_bundle["custom_driver_emails"]["Riley"] == "riley@example.com"
        pre_race_drivers = await _load_roster_drivers_from_db(session)

    # 5. Concurrent `_remove_driver_from_roster_db("Taylor")` vs. `_persist_and_sync_state_async(re_solve=False)`
    # Both acquire `sys_params:1` before `driver_profiles` -> `meta:1` -> `meta:5` (H3: zero PostgreSQL AB-BA deadlock).
    save_remove_barrier = asyncio.Barrier(2)

    async def _remove_taylor_concurrently() -> str:
        async with factory() as tx_session:
            await save_remove_barrier.wait()
            await _remove_driver_from_roster_db(
                "Taylor", session=tx_session, auth_context=_MGR_CTX
            )
            await tx_session.commit()
        return "removed:Taylor"

    async def _save_state_concurrently() -> str:
        await save_remove_barrier.wait()
        await _persist_and_sync_state_async(
            re_solve=False,
            anchor_ref=False,
            target_fleet=fleet,
            target_drivers=pre_race_drivers,
            target_sys_params=SystemConstraintParams(
                total_driver_headcount=len(pre_race_drivers),
                morning_drivers_headcount=sum(
                    1 for d in pre_race_drivers if d.shift_type == "Morning"
                ),
                afternoon_drivers_headcount=sum(
                    1 for d in pre_race_drivers if d.shift_type == "Afternoon"
                ),
            ),
            target_cycle_dates=cycle_dates,
            target_config=config,
            updated_crew_sizes={"102": 2, "101": 1},
            updated_driver_qual={
                d.name: d.two_person_qualified for d in pre_race_drivers
            },
            auth_context=_MGR_CTX,
        )
        return "saved:state"

    save_remove_outcomes = await asyncio.wait_for(
        asyncio.gather(_remove_taylor_concurrently(), _save_state_concurrently()),
        timeout=20.0,
    )
    assert sorted(save_remove_outcomes) == ["removed:Taylor", "saved:state"]

    # 6. 3-way concurrent race: `_remove_driver_from_roster_db("Riley")` vs. `_add_new_driver_to_roster_db("Morgan")`
    # vs. `register_driver_pin("Riley")` -> canonical lock order prevents deadlocks and closes PIN re-entry (B1 + H3).
    monkeypatch.setenv("APP_ACCESS_PASSCODE", "neon-race-gate-2026")
    riley_state = AttrDict()
    async with factory() as session:
        ok_gate, _ = await authenticate_app_passcode(
            "neon-race-gate-2026", session=session, session_state=riley_state
        )
        assert ok_gate is True
        await session.commit()

    three_way_barrier = asyncio.Barrier(3)

    async def _remove_riley_tx() -> str:
        async with factory() as tx_session:
            await three_way_barrier.wait()
            await _remove_driver_from_roster_db(
                "Riley", session=tx_session, auth_context=_MGR_CTX
            )
            await tx_session.commit()
        return "removed:Riley"

    async def _add_morgan_tx() -> str:
        morgan = DriverProfile(
            name="Morgan",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=5,
            min_wkly=0,
            max_wkly=5,
            target_2wk=0,
            target_w1=0,
            target_w2=0,
            is_fill_in=True,
        )
        async with factory() as tx_session:
            await three_way_barrier.wait()
            await _add_new_driver_to_roster_db(
                morgan, "morgan@example.com", session=tx_session, auth_context=_MGR_CTX
            )
            await tx_session.commit()
        return "added:Morgan"

    async def _register_riley_pin_tx() -> str:
        async with factory() as tx_session:
            await three_way_barrier.wait()
            try:
                await register_driver_pin(
                    "Riley", "7391", session=tx_session, session_state=riley_state
                )
                await tx_session.commit()
                return "pin:registered_before_removal"
            except AuthorizationError:
                await tx_session.rollback()
                return "pin:denied_after_removal"

    three_way_outcomes = await asyncio.wait_for(
        asyncio.gather(_remove_riley_tx(), _add_morgan_tx(), _register_riley_pin_tx()),
        timeout=20.0,
    )
    assert "removed:Riley" in three_way_outcomes
    assert "added:Morgan" in three_way_outcomes
    assert any(o.startswith("pin:") for o in three_way_outcomes)

    async with factory() as session:
        final_names = set(
            (await session.execute(select(DriverProfileORM.name))).scalars().all()
        )
        assert "Morgan" in final_names
        assert "Riley" not in final_names
        _, _, _, post_race_meta = await _load_extended_state_from_db(
            session=session, auth_context=_MGR_CTX
        )
        assert post_race_meta["custom_driver_emails"]["Morgan"] == "morgan@example.com"
        assert "Riley" not in post_race_meta["custom_driver_emails"]

        # Regardless of race order, Riley's PIN is either never created or immediately revoked,
        # and post-removal registration/authentication always fails closed.
        riley_pin_row = await session.get(DriverPinORM, "Riley")
        if riley_pin_row is not None:
            assert riley_pin_row.pin_hash == CLEARED_DRIVER_PIN_HASH
            assert riley_pin_row.pin_version >= 2
        with pytest.raises(AuthorizationError, match="active roster"):
            await register_driver_pin(
                "Riley", "6174", session=session, session_state=riley_state
            )
        with pytest.raises(AuthorizationError, match="active roster"):
            await authenticate_driver_pin(
                "Riley", "7391", session=session, session_state=riley_state
            )


# ==============================================================================
# 8. NON-SOLUTION (`INFEASIBLE`) SOLVE PRESERVES LIVE PRIMARY SCHEDULE ON POSTGRES
# ==============================================================================


@pytest.mark.asyncio
async def test_neon_infeasible_solve_preserves_primary_assignments_and_metadata(
    neon_migrated_factory: tuple[async_sessionmaker[AsyncSession], AsyncEngine, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Verifies a real OR-Tools `INFEASIBLE` solve via `_persist_and_sync_state_async(re_solve=True)`
    preserves live `AssignmentRecordORM` rows and `ActiveScheduleMetadataORM(id=1)` on Neon PostgreSQL
    (`B4` / `D-008`) with zero worker-thread `st.session_state` access.
    """
    factory, _, _ = neon_migrated_factory
    thread_state = install_thread_isolated_session_state(
        monkeypatch, fail_on_foreign_write=True
    )
    fleet, drivers, sys_params, cycle_dates, config, res = _make_two_person_bundle()

    @asynccontextmanager
    async def _ephemeral_db_session() -> AsyncGenerator[AsyncSession, None]:
        async with factory() as sess:
            yield sess

    monkeypatch.setattr(state_persistence_mod, "get_db_session", _ephemeral_db_session)
    monkeypatch.setattr(state_persistence_mod, "init_db", _noop_init_db)

    async with factory() as session:
        await save_persistent_app_state(
            fleet,
            drivers,
            sys_params,
            cycle_dates,
            config,
            res,
            session=session,
            auth_context=_MGR_CTX,
        )
        await session.commit()

        before_meta = await session.get(
            ActiveScheduleMetadataORM, PRIMARY_ACTIVE_META_ID
        )
        assert before_meta is not None and before_meta.status == "OPTIMAL"
        before_grid = dict(before_meta.grid_lookup_serialized or {})
        before_assigns = sorted(
            (r.day_idx, r.vehicle, r.shift, r.driver)
            for r in (await session.execute(select(AssignmentRecordORM)))
            .scalars()
            .all()
        )
        assert len(before_assigns) == 3

    # Simulate external OR-Tools CpSolver returning INFEASIBLE without mocking any local `src/` seam
    monkeypatch.setattr(
        cp_model.CpSolver, "Solve", lambda _self, _model: cp_model.INFEASIBLE
    )

    solved = await _persist_and_sync_state_async(
        re_solve=True,
        anchor_ref=False,
        target_fleet=fleet,
        target_drivers=drivers,
        target_sys_params=sys_params,
        target_cycle_dates=cycle_dates,
        target_config=SolverConfig(time_limit_seconds=5.0, num_search_workers=2),
        updated_crew_sizes={"102": 2, "101": 1},
        updated_driver_qual={d.name: d.two_person_qualified for d in drivers},
        auth_context=_MGR_CTX,
    )
    assert solved is not None
    assert solved.status == "INFEASIBLE"
    assert solved.assignments == []
    assert thread_state.foreign_reads == []
    assert thread_state.foreign_writes == []

    # Live primary assignments and id=1 metadata must remain untouched on Neon PostgreSQL
    async with factory() as session:
        after_meta = await session.get(
            ActiveScheduleMetadataORM, PRIMARY_ACTIVE_META_ID
        )
        assert after_meta is not None
        assert after_meta.status == "OPTIMAL"
        assert after_meta.grid_lookup_serialized == before_grid
        after_assigns = sorted(
            (r.day_idx, r.vehicle, r.shift, r.driver)
            for r in (await session.execute(select(AssignmentRecordORM)))
            .scalars()
            .all()
        )
        assert after_assigns == before_assigns


# ==============================================================================
# 9. STALE VERSION RE-CHECKS, SWAP REVERT SAFETY & WRONG-CYCLE GUARD ON POSTGRES
# ==============================================================================


@pytest.mark.asyncio
async def test_neon_stale_versions_swap_revert_and_wrong_cycle_guard(
    neon_migrated_factory: tuple[async_sessionmaker[AsyncSession], AsyncEngine, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Verifies Wave 6 Task 25/27 live PostgreSQL safeguards:
    1. Fail-closed DB re-checks reject stale `passcode_version` and `pin_version` in `swap_routes`.
    2. Optimistic `expected_saved_at` rejects stale metadata writes on `id=2` and `id=5`.
    3. Swap `Approved -> Pending` revert requires `allow_revert=True`, restores assignments, rejects
       mutated-occupant reverts, and wrong-cycle `weekOf` approvals raise `LookupError`.
    """
    factory, _, _ = neon_migrated_factory
    monkeypatch.setenv("APP_ACCESS_PASSCODE", "neon-stale-v1")
    fleet, drivers, sys_params, cycle_dates, config, res = _make_two_person_bundle()
    week_of = cycle_dates.week1_start.isoformat()
    alex_state = AttrDict()

    async with factory() as session:
        await save_persistent_app_state(
            fleet,
            drivers,
            sys_params,
            cycle_dates,
            config,
            res,
            session=session,
            auth_context=_MGR_CTX,
        )
        ok_gate, _ = await authenticate_app_passcode(
            "neon-stale-v1", session=session, session_state=alex_state
        )
        assert ok_gate is True
        await register_driver_pin(
            "Alex", "4829", session=session, session_state=alex_state
        )
        await session.commit()

    stale_passcode_ctx = AuthContext.driver(
        passcode_version=1,
        driver_name="Alex",
        driver_pin_verified=True,
        driver_pin_version=1,
    )
    probe_payload = SwapRequestCreatePayload(
        id="neon-stale-probe-1",
        weekOf=week_of,
        driver1="Alex",
        driver2="TIME OFF",
        requestKind="time_off",
        ptoDayIndices=[1],
        notes="Version check",
    )

    # 1a. Rotate passcode (v1 -> v2) -> stale Driver ctx rejected by DB re-check even without explicit version args
    async with factory() as session:
        await rotate_shared_app_passcode(
            "neon-stale-v2", auth_context=_MGR_CTX, session=session
        )
        await session.commit()

    async with factory() as session:
        with pytest.raises(AuthorizationError):
            await submit_swap_request_db(
                probe_payload, session=session, auth_context=stale_passcode_ctx
            )
        with pytest.raises(AuthorizationError):
            await list_swap_requests_db(session, auth_context=stale_passcode_ctx)

    # 1b. Reset Alex's PIN (v1 -> v2) -> passcode v2 + stale PIN v1 rejected by DB re-check
    stale_pin_ctx = AuthContext.driver(
        passcode_version=2,
        driver_name="Alex",
        driver_pin_verified=True,
        driver_pin_version=1,
    )
    async with factory() as session:
        await manager_reset_driver_pin(
            "Alex", new_pin="6174", auth_context=_MGR_CTX, session=session
        )
        await session.commit()

    async with factory() as session:
        with pytest.raises(AuthorizationError):
            await submit_swap_request_db(
                probe_payload, session=session, auth_context=stale_pin_ctx
            )
        with pytest.raises(AuthorizationError):
            await list_swap_requests_db(session, auth_context=stale_pin_ctx)

    # Fresh passcode v2 + PIN v2 succeeds
    fresh_alex_ctx = AuthContext.driver(
        passcode_version=2,
        driver_name="Alex",
        driver_pin_verified=True,
        driver_pin_version=2,
    )

    # 2. Stale `expected_saved_at` optimistic concurrency checks on `id=2` (Draft) and `id=5` (Settings)
    async with factory() as session:
        await _save_draft_bundle_to_db(
            {"block_label": "Draft V1"}, session=session, auth_context=_MGR_CTX
        )
        await _save_email_settings_and_log_to_db(
            custom_emails={"Alex": "v1@example.com"},
            session=session,
            auth_context=_MGR_CTX,
        )
        await session.commit()

        draft_v1 = await session.get(ActiveScheduleMetadataORM, DRAFT_SANDBOX_META_ID)
        settings_v1 = await session.get(
            ActiveScheduleMetadataORM, EMAIL_SETTINGS_META_ID
        )
        assert draft_v1 is not None and settings_v1 is not None
        stale_draft_ts = draft_v1.saved_at
        stale_settings_ts = settings_v1.saved_at

    await asyncio.sleep(0.02)
    async with factory() as session:
        await _save_draft_bundle_to_db(
            {"block_label": "Draft V2"},
            session=session,
            auth_context=_MGR_CTX,
            expected_saved_at=stale_draft_ts,
        )
        await _save_email_settings_and_log_to_db(
            custom_emails={"Alex": "v2@example.com"},
            session=session,
            auth_context=_MGR_CTX,
            expected_saved_at=stale_settings_ts,
        )
        await session.commit()

    async with factory() as session:
        with pytest.raises(ValueError, match="Stale metadata version"):
            await _save_draft_bundle_to_db(
                {"block_label": "Stale Overwrite"},
                session=session,
                auth_context=_MGR_CTX,
                expected_saved_at=stale_draft_ts,
            )
        with pytest.raises(ValueError, match="Stale metadata version"):
            await _save_email_settings_and_log_to_db(
                custom_emails={"Alex": "stale@example.com"},
                session=session,
                auth_context=_MGR_CTX,
                expected_saved_at=stale_settings_ts,
            )

    # 3. Swap revert (`allow_revert=True`/`False`), occupant safety & wrong-cycle `weekOf` guard
    async with factory() as session:
        await submit_swap_request_db(
            SwapRequestCreatePayload(
                id="neon-revert-swap-1",
                weekOf=week_of,
                driver1="Alex",
                driver2="Jordan",
                driver1DayIdx=1,
                driver1Shift="Morning",
                driver1Vehicle="102",
                driver2DayIdx=2,
                driver2Shift="Morning",
                driver2Vehicle="102",
                openShiftRequestMode="swap",
                notes="Revert test",
            ),
            session=session,
            auth_context=fresh_alex_ctx,
            today=cycle_dates.week1_start,
        )
        await update_swap_status_db(
            "neon-revert-swap-1",
            SwapStatusUpdatePayload(status="Approved"),
            session=session,
            auth_context=_MGR_CTX,
            dispatch_email=False,
            today=cycle_dates.week1_start,
        )
        await session.commit()

    async with factory() as session:
        # Terminal Approved -> Pending denied unless allow_revert=True
        with pytest.raises(SwapConflictError):
            await update_swap_status_db(
                "neon-revert-swap-1",
                SwapStatusUpdatePayload(status="Pending"),
                session=session,
                auth_context=_MGR_CTX,
                allow_revert=False,
                dispatch_email=False,
                today=cycle_dates.week1_start,
            )

        # Approved -> Pending with allow_revert=True restores original {1: Alex, 2: Jordan}
        reverted = await update_swap_status_db(
            "neon-revert-swap-1",
            SwapStatusUpdatePayload(status="Pending"),
            session=session,
            auth_context=_MGR_CTX,
            allow_revert=True,
            dispatch_email=False,
            today=cycle_dates.week1_start,
        )
        await session.commit()
        assert reverted.status == "Pending"

        rows = (
            (
                await session.execute(
                    select(AssignmentRecordORM).where(
                        AssignmentRecordORM.vehicle == "102",
                        AssignmentRecordORM.shift == "Morning",
                        AssignmentRecordORM.day_idx.in_([1, 2]),
                    )
                )
            )
            .scalars()
            .all()
        )
        assert {r.day_idx: r.driver for r in rows} == {1: "Alex", 2: "Jordan"}

        # Re-approve, then mutate Day 1 occupant so revert must refuse via SwapConflictError
        await update_swap_status_db(
            "neon-revert-swap-1",
            SwapStatusUpdatePayload(status="Approved"),
            session=session,
            auth_context=_MGR_CTX,
            dispatch_email=False,
            today=cycle_dates.week1_start,
        )
        day1_row = (
            await session.execute(
                select(AssignmentRecordORM).where(
                    AssignmentRecordORM.day_idx == 1,
                    AssignmentRecordORM.vehicle == "102",
                    AssignmentRecordORM.shift == "Morning",
                )
            )
        ).scalar_one()
        day1_row.driver = "D" * 64
        await session.commit()

    async with factory() as session:
        with pytest.raises(SwapConflictError):
            await update_swap_status_db(
                "neon-revert-swap-1",
                SwapStatusUpdatePayload(status="Pending"),
                session=session,
                auth_context=_MGR_CTX,
                allow_revert=True,
                dispatch_email=False,
                today=cycle_dates.week1_start,
            )
        await session.rollback()

        # Wrong-cycle weekOf submit fails closed with LookupError (0 rows inserted)
        with pytest.raises(LookupError, match="2026-11-08"):
            await submit_swap_request_db(
                SwapRequestCreatePayload(
                    id="neon-wrong-cycle-1",
                    weekOf="2026-11-08",
                    driver1="Alex",
                    driver2="TIME OFF",
                    requestKind="time_off",
                    ptoDayIndices=[2],
                    vacatedSlots=[{"day_idx": 2, "shift": "Morning", "vehicle": "102"}],
                    notes="Different cycle",
                ),
                session=session,
                auth_context=fresh_alex_ctx,
                today=cycle_dates.week1_start,
            )
        # Pre-existing orphaned wrong-cycle approval also raises LookupError without mutating primary assignments
        session.add(
            SwapRequest(
                id="neon-wrong-cycle-1",
                submittedAt="2026-10-25",
                weekOf="2026-11-08",
                driver1="Alex",
                driver2="TIME OFF",
                request_kind="time_off",
                pto_day_indices=[2],
                vacated_slots=[{"day_idx": 2, "shift": "Morning", "vehicle": "102"}],
                notes="Different cycle",
                status="Pending",
            )
        )
        await session.flush()

        with pytest.raises(LookupError, match="2026-11-08"):
            await update_swap_status_db(
                "neon-wrong-cycle-1",
                SwapStatusUpdatePayload(status="Approved"),
                session=session,
                auth_context=_MGR_CTX,
                dispatch_email=False,
                today=cycle_dates.week1_start,
            )
        await session.rollback()


# ==============================================================================
# 10. ALEMBIC 0003 LEGACY UNNAMED FK DROP & IDEMPOTENCY ON LIVE POSTGRESQL
# ==============================================================================


@pytest.mark.asyncio
async def test_neon_alembic_0003_legacy_unnamed_fk_idempotent_drop_and_downgrade(
    neon_raw_schema: tuple[AsyncEngine, str, str],
) -> None:
    """
    Verifies Alembic `0003_drop_assignment_driver_fk` against live PostgreSQL:
    1. Drops legacy PostgreSQL default-named `assignment_records_driver_fkey` while preserving
       vehicle FK, unique constraint, and driver/day index.
    2. Permits FK-free driver inserts and driver profile deletion while enforcing vehicle FK.
    3. Acts as an idempotent no-op when the driver FK is already absent.
    4. Fails `downgrade -1` validation when orphan rows exist, then restores validated
       `fk_assignment_records_driver` cleanly once orphans are removed.
    """
    schema_engine, schema_name, normalized_url = neon_raw_schema

    async def _driver_fk_names() -> list[str]:
        async with schema_engine.connect() as conn:
            rows = (
                (
                    await conn.execute(
                        text(
                            "SELECT c.conname FROM pg_constraint c "
                            "JOIN pg_class rel ON rel.oid = c.conrelid "
                            "JOIN pg_namespace n ON n.oid = rel.relnamespace "
                            "JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey) "
                            "JOIN pg_class ref_c ON ref_c.oid = c.confrelid "
                            "WHERE n.nspname = :schema AND rel.relname = 'assignment_records' "
                            "AND c.contype = 'f' AND ref_c.relname = 'driver_profiles' AND a.attname = 'driver'"
                        ),
                        {"schema": schema_name},
                    )
                )
                .scalars()
                .all()
            )
        return [str(r) for r in rows]

    # 1. Upgrade to 0002, swap named FK for legacy PG `assignment_records_driver_fkey`
    await _run_alembic_on_engine(
        schema_engine,
        normalized_url,
        lambda cfg: command.upgrade(cfg, "0002_driver_pins_lower_unique"),
    )
    async with schema_engine.begin() as conn:
        await conn.execute(
            text(
                "ALTER TABLE assignment_records DROP CONSTRAINT fk_assignment_records_driver"
            )
        )
        await conn.execute(
            text(
                "ALTER TABLE assignment_records ADD CONSTRAINT assignment_records_driver_fkey "
                "FOREIGN KEY (driver) REFERENCES driver_profiles (name) ON DELETE CASCADE"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO vehicle_specs (vehicle_id, status, shifts_per_day, display_order) VALUES ('102', 'Active', 2, 0)"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO driver_profiles "
                "(name, shift_type, status, avail_days_per_wk, min_wkly, max_wkly, target_2wk, "
                "target_w1, target_w2, require_consecutive_days, min_weekend_days_off, "
                "max_consecutive_days, priority_boost, previous_cycle_shifts, last_30_days_shifts, "
                "custom_notes, roster_order) "
                "VALUES ('Alex', 'Morning', 'Active', 7, 3, 5, 8, 4, 4, false, 0, 5, false, 0, 8, '', 0)"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO assignment_records "
                "(day_idx, week_num, day_label, calendar_date, vehicle, shift, driver) "
                "VALUES (0, 1, 'Sun 10/25', '2026-10-25', '102', 'Morning', 'Alex')"
            )
        )
    assert await _driver_fk_names() == ["assignment_records_driver_fkey"]

    # Before 0003, inserting an assignment for a departed driver fails FK check
    with pytest.raises(IntegrityError):
        async with schema_engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO assignment_records "
                    "(day_idx, week_num, day_label, calendar_date, vehicle, shift, driver) "
                    "VALUES (1, 1, 'Mon 10/26', '2026-10-26', '102', 'Morning', 'Former Driver')"
                )
            )

    # 2. Upgrade to 0003 -> legacy unnamed FK dropped; vehicle FK & unique/index preserved
    await _run_alembic_on_engine(
        schema_engine,
        normalized_url,
        lambda cfg: command.upgrade(cfg, "0003_drop_assignment_driver_fk"),
    )
    assert await _driver_fk_names() == []

    async with schema_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO assignment_records "
                "(day_idx, week_num, day_label, calendar_date, vehicle, shift, driver) "
                "VALUES (1, 1, 'Mon 10/26', '2026-10-26', '102', 'Morning', 'Former Driver')"
            )
        )
        await conn.execute(text("DELETE FROM driver_profiles WHERE name = 'Alex'"))

    async with schema_engine.connect() as conn:
        preserved = (
            await conn.execute(
                text("SELECT day_idx, driver FROM assignment_records ORDER BY day_idx")
            )
        ).all()
        assert preserved == [(0, "Alex"), (1, "Former Driver")]
        idx_exists = (
            await conn.execute(
                text(
                    "SELECT COUNT(*) FROM pg_indexes "
                    "WHERE schemaname = :schema AND tablename = 'assignment_records' "
                    "AND indexname = 'ix_assignment_records_driver_day'"
                ),
                {"schema": schema_name},
            )
        ).scalar_one()
        assert idx_exists == 1

    # Vehicle FK remains enforced
    with pytest.raises(IntegrityError):
        async with schema_engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO assignment_records "
                    "(day_idx, week_num, day_label, calendar_date, vehicle, shift, driver) "
                    "VALUES (2, 1, 'Tue 10/27', '2026-10-27', '999', 'Morning', 'Former Driver')"
                )
            )

    # 3. Idempotent re-run when FK is already absent (stamp 0002 -> upgrade 0003)
    await _run_alembic_on_engine(
        schema_engine,
        normalized_url,
        lambda cfg: command.stamp(cfg, "0002_driver_pins_lower_unique"),
    )
    await _run_alembic_on_engine(
        schema_engine,
        normalized_url,
        lambda cfg: command.upgrade(cfg, "0003_drop_assignment_driver_fk"),
    )
    assert await _driver_fk_names() == []
    async with schema_engine.connect() as conn:
        assert (
            await conn.execute(text("SELECT version_num FROM alembic_version"))
        ).scalar_one() == "0003_drop_assignment_driver_fk"

    # 4. Downgrade -1 fails while orphan rows exist, then succeeds cleanly once orphans are cleared
    with pytest.raises(IntegrityError):
        await _run_alembic_on_engine(
            schema_engine, normalized_url, lambda cfg: command.downgrade(cfg, "-1")
        )

    async with schema_engine.begin() as conn:
        await conn.execute(text("DELETE FROM assignment_records"))

    await _run_alembic_on_engine(
        schema_engine, normalized_url, lambda cfg: command.downgrade(cfg, "-1")
    )
    assert await _driver_fk_names() == ["fk_assignment_records_driver"]

    await _run_alembic_on_engine(
        schema_engine,
        normalized_url,
        lambda cfg: command.upgrade(cfg, "0003_drop_assignment_driver_fk"),
    )
    assert await _driver_fk_names() == []


# ==============================================================================
# 11. DRIVER REMOVAL PRESERVATION & ATOMIC PIN REVOCATION ON LIVE POSTGRESQL
# ==============================================================================


@pytest.mark.asyncio
async def test_neon_driver_removal_preservation_and_pin_revocation(
    neon_migrated_factory: tuple[async_sessionmaker[AsyncSession], AsyncEngine, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Verifies end-to-end Driver Removal Preservation on live PostgreSQL (Alembic 0003):
    1. `_remove_driver_from_roster_db` denies Unauthenticated and Driver callers (`AuthorizationError`).
    2. Removing scheduled drivers (including a 64-char `Afternoon (Seat 2)` driver) deletes their
       `driver_profiles` rows and updates headcounts while keeping `assignment_records` and `Meta(1)` intact.
    3. Revokes the removed driver's `driver_pins` row inside the same transaction (`pin_version` bump +
       `CLEARED_DRIVER_PIN_HASH`), immediately invalidating their session and blocking swap access.
    4. Removes departed drivers from `id=5` settings (`custom_driver_emails`, `driver_two_person_qualified`,
       `driver_fill_in`) while `load_persistent_app_state` reloads preserved shifts cleanly.
    """
    factory, _, _ = neon_migrated_factory
    monkeypatch.setenv("APP_ACCESS_PASSCODE", "neon-removal-gate-2026")
    long_driver = "D" * 64
    seat2_shift = f"Afternoon{SEAT_2_SUFFIX}"
    fleet, drivers, sys_params, cycle_dates, config, res = _make_two_person_bundle(
        long_driver_name=long_driver
    )
    week_of = cycle_dates.week1_start.isoformat()
    alex_state = AttrDict()

    async with factory() as session:
        await save_persistent_app_state(
            fleet,
            drivers,
            sys_params,
            cycle_dates,
            config,
            res,
            session=session,
            auth_context=_MGR_CTX,
        )
        await _save_email_settings_and_log_to_db(
            custom_emails={
                "Alex": "alex@example.com",
                "Jordan": "jordan@example.com",
                long_driver: "long@example.com",
            },
            vehicle_crew_sizes={"102": 2, "101": 1},
            driver_two_person_qualified={
                "Alex": True,
                "Jordan": True,
                long_driver: True,
            },
            driver_fill_in={"Alex": False, "Jordan": False, long_driver: False},
            session=session,
            auth_context=_MGR_CTX,
        )
        ok_gate, _ = await authenticate_app_passcode(
            "neon-removal-gate-2026", session=session, session_state=alex_state
        )
        assert ok_gate is True
        reg = await register_driver_pin(
            "Alex", "4829", session=session, session_state=alex_state
        )
        assert reg.has_pin is True and reg.pin_version == 1
        await session.commit()

        before_meta = await session.get(
            ActiveScheduleMetadataORM, PRIMARY_ACTIVE_META_ID
        )
        assert before_meta is not None
        before_saved_at = before_meta.saved_at

    alex_ctx = AuthContext.driver(
        passcode_version=int(alex_state["app_passcode_version"]),
        driver_name="Alex",
        driver_pin_verified=True,
        driver_pin_version=int(alex_state["verified_driver_pin_version"]),
    )

    # 1. RBAC: Unauthenticated & Driver callers denied removal
    async with factory() as session:
        for denied_ctx in (
            _UNAUTH_CTX,
            AuthContext.driver(passcode_version=1),
            alex_ctx,
        ):
            with pytest.raises(AuthorizationError):
                await _remove_driver_from_roster_db(
                    "Alex", session=session, auth_context=denied_ctx
                )

    # 2. Manager removes Alex & long_driver (both have live assignments, including Afternoon Seat 2)
    await asyncio.sleep(0.02)
    async with factory() as session:
        preserved_alex = await _remove_driver_from_roster_db(
            "Alex", session=session, auth_context=_MGR_CTX
        )
        preserved_long = await _remove_driver_from_roster_db(
            long_driver, session=session, auth_context=_MGR_CTX
        )
        await session.commit()
    assert preserved_alex == 1
    assert preserved_long == 1

    # 3. Verify fresh PostgreSQL session state: roster updated, shifts preserved, PIN revoked, id=5 cleaned
    async with factory() as session:
        remaining_profiles = (
            (await session.execute(select(DriverProfileORM.name))).scalars().all()
        )
        assert list(remaining_profiles) == ["Jordan"]

        sp_row = await session.get(SystemConstraintParamsORM, 1)
        assert sp_row is not None
        assert (
            sp_row.total_driver_headcount,
            sp_row.morning_drivers_headcount,
            sp_row.afternoon_drivers_headcount,
        ) == (1, 0, 1)

        assign_rows = (
            await session.execute(
                select(
                    AssignmentRecordORM.day_idx,
                    AssignmentRecordORM.vehicle,
                    AssignmentRecordORM.shift,
                    AssignmentRecordORM.driver,
                ).order_by(AssignmentRecordORM.day_idx)
            )
        ).all()
        assert assign_rows == [
            (0, "102", seat2_shift, long_driver),
            (1, "102", "Morning", "Alex"),
            (2, "102", "Morning", "Jordan"),
        ]

        after_meta = await session.get(
            ActiveScheduleMetadataORM, PRIMARY_ACTIVE_META_ID
        )
        assert after_meta is not None and before_saved_at is not None
        assert after_meta.saved_at is not None and after_meta.saved_at > before_saved_at

        # PIN row atomically revoked with monotonic version bump
        pin_row = await session.get(DriverPinORM, "Alex")
        assert pin_row is not None
        assert pin_row.pin_hash == CLEARED_DRIVER_PIN_HASH
        assert pin_row.pin_version == 2

        with pytest.raises(AuthorizationError, match="active roster"):
            await verify_session_driver_pin_current(
                session=session, session_state=alex_state
            )
        assert "verified_driver_name" not in alex_state

        # Removed driver cannot self-register a new PIN or verify old PIN
        with pytest.raises(AuthorizationError, match="active roster"):
            await register_driver_pin(
                "Alex", "6174", session=session, session_state=alex_state
            )
        with pytest.raises(AuthorizationError, match="active roster"):
            await authenticate_driver_pin(
                "Alex", "4829", session=session, session_state=alex_state
            )

        # Inactive roster driver (row exists with status="Inactive") is also denied PIN access
        session.add(
            DriverProfileORM(
                name="InactiveSam", shift_type="Morning", status="Inactive"
            )
        )
        await session.flush()
        with pytest.raises(AuthorizationError, match="active roster"):
            await register_driver_pin(
                "InactiveSam", "6174", session=session, session_state=alex_state
            )
        with pytest.raises(AuthorizationError, match="active roster"):
            await authenticate_driver_pin(
                "InactiveSam", "6174", session=session, session_state=alex_state
            )
        await session.execute(
            delete(DriverProfileORM).where(DriverProfileORM.name == "InactiveSam")
        )
        await session.flush()

        with pytest.raises(AuthorizationError):
            await submit_swap_request_db(
                SwapRequestCreatePayload(
                    id="neon-removed-driver-swap",
                    weekOf=week_of,
                    driver1="Alex",
                    driver2="TIME OFF",
                    requestKind="time_off",
                    ptoDayIndices=[1],
                    notes="Revoked session attempt",
                ),
                session=session,
                auth_context=alex_ctx,
            )

        # id=5 cleaned of departed drivers while preserving Jordan
        _, _, _, mgr_meta = await _load_extended_state_from_db(
            session=session, auth_context=_MGR_CTX
        )
        assert set(mgr_meta["custom_driver_emails"].keys()) == {"Jordan"}
        assert set(mgr_meta["driver_two_person_qualified"].keys()) == {"Jordan"}
        assert set(mgr_meta["driver_fill_in"].keys()) == {"Jordan"}

        # Reloading persistent app state keeps all preserved assignments intact
        reloaded = await load_persistent_app_state(
            session=session, auth_context=_MGR_CTX
        )
        assert reloaded is not None
        _, reloaded_drivers, _, _, _, reloaded_res = reloaded
        assert [d.name for d in reloaded_drivers] == ["Jordan"]
        assert {(a.day_idx, a.shift, a.driver) for a in reloaded_res.assignments} == {
            (0, seat2_shift, long_driver),
            (1, "Morning", "Alex"),
            (2, "Morning", "Jordan"),
        }


# ==============================================================================
# 12. FILL-IN PERSISTENCE (`id=5`), RBAC HYDRATION & PASS-2 SOLVER ON POSTGRESQL
# ==============================================================================


@pytest.mark.asyncio
async def test_neon_fill_in_persistence_rbac_and_two_pass_solver(
    neon_migrated_factory: tuple[async_sessionmaker[AsyncSession], AsyncEngine, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Verifies Fill-In Driver support end-to-end on live PostgreSQL:
    1. `_persist_and_sync_state_async(re_solve=True)` runs CP-SAT Pass 1 + Pass 2 against a
       custom non-default fleet (`801`) with zero foreign-thread `st.session_state` access,
       scheduling primary drivers first and filling remaining `OPEN` slots cross-shift with Fill-In drivers.
    2. `driver_fill_in` persists in `ActiveScheduleMetadataORM(id=5)` and is readable by both
       Driver and Manager callers while Driver reads still strip manager-only email/SMTP fields.
    3. `_add_new_driver_to_roster_db`, `_load_roster_drivers_from_db`, and `_remove_driver_from_roster_db`
       persist, hydrate, and clean up `is_fill_in` accurately on PostgreSQL.
    """
    factory, _, _ = neon_migrated_factory
    thread_state = install_thread_isolated_session_state(
        monkeypatch, fail_on_foreign_write=True
    )

    @asynccontextmanager
    async def _ephemeral_db_session() -> AsyncGenerator[AsyncSession, None]:
        async with factory() as sess:
            yield sess

    monkeypatch.setattr(state_persistence_mod, "get_db_session", _ephemeral_db_session)
    monkeypatch.setattr(state_persistence_mod, "init_db", _noop_init_db)

    fleet = [
        VehicleSpec(vehicle_id="801", status="Active", shifts_per_day=2, crew_size=1),
    ]
    reg_driver = DriverProfile(
        name="RegAM",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=7,
        available_weekdays=[0, 1, 2, 3, 4, 5, 6],
        min_wkly=1,
        max_wkly=2,
        target_2wk=2,
        target_w1=2,
        target_w2=0,
        preferred_vehicles=["801"],
        is_fill_in=False,
    )
    fill_driver = DriverProfile(
        name="FillPM",
        shift_type="Afternoon",
        status="Active",
        avail_days_per_wk=7,
        available_weekdays=[0, 1, 2, 3, 4, 5, 6],
        min_wkly=0,
        max_wkly=4,
        target_2wk=0,
        target_w1=0,
        target_w2=0,
        preferred_vehicles=["801"],
        is_fill_in=True,
    )
    drivers = [reg_driver, fill_driver]
    sys_params = SystemConstraintParams(
        total_driver_headcount=2,
        morning_drivers_headcount=1,
        afternoon_drivers_headcount=1,
    )
    cycle_dates = CycleDateConfig(week1_start=date(2026, 11, 1), cycle_length_days=7)
    config = SolverConfig(time_limit_seconds=10.0, num_search_workers=2)

    # Seed id=5 with manager-only SMTP/email data first to verify merge & RBAC stripping
    async with factory() as session:
        await _save_email_settings_and_log_to_db(
            custom_emails={"RegAM": "reg@example.com", "FillPM": "fill@example.com"},
            smtp_config={
                "host": "smtp.example.com",
                "port": 587,
                "user": "dispatch@example.com",
            },
            vehicle_crew_sizes={"801": 1},
            driver_two_person_qualified={"RegAM": False, "FillPM": False},
            driver_fill_in={"RegAM": False, "FillPM": True},
            session=session,
            auth_context=_MGR_CTX,
        )
        await session.commit()

    # 1. Run Pass 1 + Pass 2 CP-SAT solve and persist atomically to Neon PostgreSQL
    solved = await _persist_and_sync_state_async(
        re_solve=True,
        anchor_ref=False,
        target_fleet=fleet,
        target_drivers=drivers,
        target_sys_params=sys_params,
        target_cycle_dates=cycle_dates,
        target_config=config,
        updated_crew_sizes={"801": 1},
        updated_driver_qual={"RegAM": False, "FillPM": False},
        updated_driver_fill_in={"RegAM": False, "FillPM": True},
        auth_context=_MGR_CTX,
    )
    assert solved is not None
    assert solved.status.startswith(("OPTIMAL", "FEASIBLE"))
    assert thread_state.foreign_reads == []
    assert thread_state.foreign_writes == []

    reg_assigns = [a for a in solved.assignments if a.driver == "RegAM"]
    fill_assigns = [a for a in solved.assignments if a.driver == "FillPM"]
    assert len(reg_assigns) == 2
    assert all(a.shift == "Morning" and a.vehicle == "801" for a in reg_assigns)
    assert 1 <= len(fill_assigns) <= 4
    # Fill-In never double-books on the same calendar day
    assert len({a.day_idx for a in fill_assigns}) == len(fill_assigns)

    # 2. Verify PostgreSQL persistence & RBAC hydration of `driver_fill_in`
    driver_ctx = AuthContext.driver(passcode_version=1)
    async with factory() as session:
        persisted_rows = (
            (await session.execute(select(AssignmentRecordORM))).scalars().all()
        )
        assert len(persisted_rows) == len(solved.assignments)
        assert {r.driver for r in persisted_rows} == {"RegAM", "FillPM"}

        _, _, _, drv_meta = await _load_extended_state_from_db(
            session=session, auth_context=driver_ctx
        )
        assert drv_meta["driver_fill_in"] == {"RegAM": False, "FillPM": True}
        assert "custom_driver_emails" not in drv_meta
        assert "smtp_config" not in drv_meta

        _, _, _, mgr_meta = await _load_extended_state_from_db(
            session=session, auth_context=_MGR_CTX
        )
        assert mgr_meta["driver_fill_in"] == {"RegAM": False, "FillPM": True}
        assert mgr_meta["custom_driver_emails"]["FillPM"] == "fill@example.com"

        hydrated = await _load_roster_drivers_from_db(session)
        by_name = {d.name: d for d in hydrated}
        assert by_name["RegAM"].is_fill_in is False
        assert by_name["FillPM"].is_fill_in is True

        # 3. Add a second Fill-In driver -> persists to id=5 and hydrates via `_load_roster_drivers_from_db`
        extra_fill = DriverProfile(
            name="BackupSam",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=5,
            min_wkly=0,
            max_wkly=3,
            target_2wk=0,
            target_w1=0,
            target_w2=0,
            preferred_vehicles=["801"],
            is_fill_in=True,
        )
        await _add_new_driver_to_roster_db(
            extra_fill, "sam@example.com", session=session, auth_context=_MGR_CTX
        )
        await session.commit()

    async with factory() as session:
        hydrated_after_add = {
            d.name: d for d in await _load_roster_drivers_from_db(session)
        }
        assert hydrated_after_add["BackupSam"].is_fill_in is True
        assert hydrated_after_add["BackupSam"].preferred_vehicles == ["801"]

        # Remove BackupSam -> driver_fill_in entry is cleaned up in id=5
        await _remove_driver_from_roster_db(
            "BackupSam", session=session, auth_context=_MGR_CTX
        )
        await session.commit()

    async with factory() as session:
        _, _, _, final_meta = await _load_extended_state_from_db(
            session=session, auth_context=_MGR_CTX
        )
        assert "BackupSam" not in final_meta["driver_fill_in"]
        assert final_meta["driver_fill_in"] == {"RegAM": False, "FillPM": True}


# ==============================================================================
# 13. DB-FIRST ACTIVATION RECONCILIATION & ATOMIC STACKED FILL-IN PUBLISH (H4/H5)
# ==============================================================================


@pytest.mark.asyncio
async def test_neon_db_first_activation_and_stacked_publish_fill_in_sync(
    neon_migrated_factory: tuple[async_sessionmaker[AsyncSession], AsyncEngine, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Verifies Wave 6 `H5` and `H4` end-to-end on live Neon PostgreSQL:
    1. `_activate_schedule_result_as_primary` acquires `SystemConstraintParamsORM(1)` `FOR UPDATE`
       strictly before reading `driver_profiles`, locks metadata rows strictly ascending
       (`id=1 -> id=3 -> id=4 -> id=5`), reconciles against the authoritative DB roster (never
       resurrecting removed drivers or dropping new hires from stale sessions), and preserves
       former-driver assignments without FK errors (Alembic 0003).
    2. Past-schedule restore (`preserve_active_roster_profiles=True`) from the same stale session
       also preserves the authoritative DB roster and `is_fill_in` flags.
    3. `_add_or_update_stacked_schedule_block(driver_fill_in=...)` rejects overlapping windows
       before writing, and on valid publish locks `meta:3 -> meta:5` atomically so both the
       stacked block and updated `driver_fill_in` persist together in PostgreSQL.
    """
    factory, schema_engine, _ = neon_migrated_factory

    @asynccontextmanager
    async def _ephemeral_db_session() -> AsyncGenerator[AsyncSession, None]:
        async with factory() as sess:
            yield sess

    fleet = [
        VehicleSpec(vehicle_id="801", status="Active", shifts_per_day=2, crew_size=2),
    ]
    alex = DriverProfile(
        name="Alex",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=5,
        min_wkly=3,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
        two_person_qualified=True,
        is_fill_in=False,
    )
    jordan = DriverProfile(
        name="Jordan",
        shift_type="Afternoon",
        status="Active",
        avail_days_per_wk=5,
        min_wkly=3,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
        two_person_qualified=True,
        is_fill_in=False,
    )
    morgan = DriverProfile(
        name="Morgan",
        shift_type="Afternoon",
        status="Active",
        avail_days_per_wk=5,
        min_wkly=0,
        max_wkly=5,
        target_2wk=0,
        target_w1=0,
        target_w2=0,
        two_person_qualified=True,
        is_fill_in=True,
    )

    def _build_block(
        week1_start: date,
        res_drivers: list[DriverProfile],
        *,
        shift_driver: str = "Alex",
    ) -> ScheduleResult:
        cd = CycleDateConfig(week1_start=week1_start, cycle_length_days=14)
        day0_lbl, day0_iso = cd.day_labels[0][2], cd.day_labels[0][3]
        day1_lbl, day1_iso = cd.day_labels[1][2], cd.day_labels[1][3]
        assigns = [
            AssignmentRecord(
                day_idx=0,
                week_num=1,
                day_label=day0_lbl,
                calendar_date=day0_iso,
                vehicle="801",
                shift="Morning",
                driver=shift_driver,
            ),
            AssignmentRecord(
                day_idx=1,
                week_num=1,
                day_label=day1_lbl,
                calendar_date=day1_iso,
                vehicle="801",
                shift="Afternoon",
                driver="Jordan",
            ),
        ]
        grid_lk = {
            (0, "801", "Morning"): shift_driver,
            (1, "801", "Afternoon"): "Jordan",
        }
        drv_lk: dict[tuple[str, int], tuple[str, str]] = {
            (d.name, day_idx): ("OFF", "—")
            for d in res_drivers
            for day_idx in range(cd.cycle_length_days)
        }
        drv_lk[(shift_driver, 0)] = ("Morning", "801")
        drv_lk[("Jordan", 1)] = ("Afternoon", "801")
        return ScheduleResult(
            status="OPTIMAL",
            objective_value=10.0,
            solve_time_seconds=0.05,
            fleet=deepcopy(fleet),
            system_params=SystemConstraintParams(
                total_driver_headcount=len(res_drivers),
                morning_drivers_headcount=sum(
                    1 for d in res_drivers if d.shift_type == "Morning"
                ),
                afternoon_drivers_headcount=sum(
                    1 for d in res_drivers if d.shift_type == "Afternoon"
                ),
            ),
            cycle_dates=cd,
            driver_profiles=deepcopy(res_drivers),
            assignments=assigns,
            grid_lookup=grid_lk,
            driver_lookup=drv_lk,
            config=SolverConfig(),
        )

    # DB holds authoritative active roster [Jordan, Morgan] (Alex was removed by Manager A)
    primary_res = _build_block(
        date(2026, 10, 25), [jordan, morgan], shift_driver="Alex"
    )
    stacked_target = _build_block(
        date(2026, 11, 8), [alex, jordan], shift_driver="Alex"
    )
    stacked_serialized = _serialize_schedule_result(
        stacked_target, block_label="Cycle: Nov 08"
    )

    async with factory() as session:
        await save_persistent_app_state(
            fleet=fleet,
            drivers=[jordan, morgan],
            system_params=primary_res.system_params,
            cycle_dates=primary_res.cycle_dates,
            config=primary_res.config,
            schedule_result=primary_res,
            session=session,
            auth_context=_MGR_CTX,
        )
        session.add(
            ActiveScheduleMetadataORM(
                id=STACKED_BLOCKS_META_ID,
                status="STACKED_BLOCKS (1)",
                objective_value=0.0,
                solve_time_seconds=0.0,
                grid_lookup_serialized={
                    PAYLOAD_JSON_KEY: json.dumps({"blocks": [stacked_serialized]})
                },
                driver_lookup_serialized={},
                saved_at=datetime.now(UTC),
            )
        )
        await _save_email_settings_and_log_to_db(
            vehicle_crew_sizes={"801": 2},
            driver_two_person_qualified={"Jordan": True, "Morgan": True},
            driver_fill_in={"Jordan": False, "Morgan": True},
            session=session,
            auth_context=_MGR_CTX,
        )
        await session.commit()

    # Manager B's stale session still lists [Alex, Jordan] and lacks Morgan
    stale_session = AttrDict(
        schedule_result=primary_res,
        fleet=deepcopy(fleet),
        drivers=[deepcopy(alex), deepcopy(jordan)],
        stacked_blocks_raw=[stacked_serialized],
        driver_two_person_qualified={"Alex": True, "Jordan": True},
        driver_fill_in={"Alex": False, "Jordan": False},
    )
    pending_coros: list[Any] = []
    monkeypatch.setattr(st, "session_state", stale_session)
    monkeypatch.setattr(schedule_manager_mod, "get_db_session", _ephemeral_db_session)
    monkeypatch.setattr(schedule_manager_mod, "init_db", _noop_init_db)
    monkeypatch.setattr(
        schedule_manager_mod, "run_async", lambda coro: pending_coros.append(coro)
    )
    monkeypatch.setattr(
        schedule_manager_mod, "_refresh_session_cache_from_db", lambda **_k: None
    )

    sql_trace: list[str] = []

    def _trace_activation_sql(
        _conn: Any,
        _cursor: Any,
        statement: str,
        parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        sql_up = " ".join(statement.upper().split())
        if "SYSTEM_CONSTRAINT_PARAMS" in sql_up and "FOR UPDATE" in sql_up:
            sql_trace.append("lock:sys_params:1")
        elif (
            sql_up.startswith("SELECT")
            and "FROM DRIVER_PROFILES" in sql_up
            and "FOR UPDATE" not in sql_up
        ):
            sql_trace.append("select:driver_profiles")
        elif "ACTIVE_SCHEDULE_METADATA" in sql_up and "FOR UPDATE" in sql_up:
            param_vals = (
                list(parameters.values())
                if isinstance(parameters, dict)
                else list(parameters)
                if isinstance(parameters, (list, tuple))
                else []
            )
            row_id = next((v for v in param_vals if isinstance(v, int)), None)
            if row_id is not None:
                sql_trace.append(f"lock:meta:{row_id}")

    event.listen(
        schema_engine.sync_engine, "before_cursor_execute", _trace_activation_sql
    )
    try:
        # 1. Promote stale stacked block (containing Alex, missing Morgan) with archive + prune
        sql_trace.clear()
        _activate_schedule_result_as_primary(
            stacked_target,
            archive_outgoing=True,
            outgoing_label="Cycle: Oct 25",
            remove_from_stacked_if_present=True,
            preserve_active_roster_profiles=False,
            auth_context=_MGR_CTX,
        )
        assert len(pending_coros) == 1
        await pending_coros.pop()

        assert "lock:sys_params:1" in sql_trace
        assert "select:driver_profiles" in sql_trace
        assert sql_trace.index("lock:sys_params:1") < sql_trace.index(
            "select:driver_profiles"
        )

        meta_locks = [
            int(ev.split(":")[-1]) for ev in sql_trace if ev.startswith("lock:meta:")
        ]
        assert meta_locks == sorted(meta_locks)
        assert list(dict.fromkeys(meta_locks)) == [1, 3, 4, 5]

        async with factory() as session:
            db_names = sorted(
                (await session.execute(select(DriverProfileORM.name))).scalars().all()
            )
            assert db_names == ["Jordan", "Morgan"]

            sp_row = await session.get(SystemConstraintParamsORM, 1)
            assert sp_row is not None
            assert (
                sp_row.total_driver_headcount,
                sp_row.morning_drivers_headcount,
                sp_row.afternoon_drivers_headcount,
            ) == (2, 0, 2)

            # Preserved assignment for removed driver Alex survived activation without FK error
            assign_drivers = {
                (r.day_idx, r.driver)
                for r in (await session.execute(select(AssignmentRecordORM)))
                .scalars()
                .all()
            }
            assert assign_drivers == {(0, "Alex"), (1, "Jordan")}

            (
                _,
                stacked_after,
                arch_after,
                meta_after,
            ) = await _load_extended_state_from_db(
                session=session, auth_context=_MGR_CTX
            )
            assert stacked_after == []
            assert len(arch_after) == 1
            assert "Alex" not in meta_after["driver_fill_in"]
            assert meta_after["driver_fill_in"] == {"Jordan": False, "Morgan": True}
            assert meta_after["driver_two_person_qualified"] == {
                "Jordan": True,
                "Morgan": True,
            }

        # 2. Restore a past schedule from the same stale session (preserve_active_roster_profiles=True)
        past_target = _build_block(
            date(2026, 10, 11), [alex, jordan], shift_driver="Alex"
        )
        sql_trace.clear()
        _activate_schedule_result_as_primary(
            past_target,
            archive_outgoing=False,
            remove_from_stacked_if_present=False,
            preserve_active_roster_profiles=True,
            auth_context=_MGR_CTX,
        )
        assert len(pending_coros) == 1
        await pending_coros.pop()
        assert sql_trace.index("lock:sys_params:1") < sql_trace.index(
            "select:driver_profiles"
        )

        async with factory() as session:
            restored_roster = await _load_roster_drivers_from_db(session)
            assert [
                (d.name, d.is_fill_in)
                for d in sorted(restored_roster, key=lambda x: x.name)
            ] == [
                ("Jordan", False),
                ("Morgan", True),
            ]

        # 3. Atomic stacked-block publish with `driver_fill_in` (`H4`):
        #    - Overlapping window raises ValueError before touching id=3 or id=5
        #    - Valid future block locks `meta:1 -> meta:3 -> meta:5` (D-008) and updates atomically
        stale_session.schedule_result = past_target
        stale_session.stacked_blocks_raw = []

        overlap_block = _build_block(
            date(2026, 10, 11), [jordan, morgan], shift_driver="Jordan"
        )
        sql_trace.clear()
        with pytest.raises(ValueError, match="overlaps the live Primary Active"):
            _add_or_update_stacked_schedule_block(
                overlap_block,
                driver_fill_in={"Jordan": True, "Morgan": False},
                auth_context=_MGR_CTX,
            )
        assert pending_coros == []
        assert sql_trace == []

        future_block = _build_block(
            date(2026, 11, 22), [jordan, morgan], shift_driver="Jordan"
        )
        sql_trace.clear()
        _add_or_update_stacked_schedule_block(
            future_block,
            block_label=f"Cycle: {future_block.cycle_dates.window_summary}",
            driver_fill_in={"Jordan": True, "Morgan": False},
            auth_context=_MGR_CTX,
        )
        assert len(pending_coros) == 1
        await pending_coros.pop()

        stack_meta_locks = [
            int(ev.split(":")[-1]) for ev in sql_trace if ev.startswith("lock:meta:")
        ]
        assert stack_meta_locks == [1, 3, 5]

        async with factory() as session:
            _, stacked_final, _, meta_final = await _load_extended_state_from_db(
                session=session, auth_context=_MGR_CTX
            )
            assert len(stacked_final) == 1
            assert stacked_final[0]["cycle_dates"]["week1_start"] == "2026-11-22"
            assert meta_final["driver_fill_in"] == {"Jordan": True, "Morgan": False}

            hydrated_final = {
                d.name: d for d in await _load_roster_drivers_from_db(session)
            }
            assert hydrated_final["Jordan"].is_fill_in is True
            assert hydrated_final["Morgan"].is_fill_in is False
    finally:
        event.remove(
            schema_engine.sync_engine, "before_cursor_execute", _trace_activation_sql
        )


# ==============================================================================
# 12. ALEMBIC 0004 DRIVER RANKINGS & EXCUSED ATTENDANCE ROUND-TRIP (EPHEMERAL PG)
# ==============================================================================


@pytest.mark.asyncio
async def test_neon_alembic_0004_round_trip_backfill_and_constraints(
    neon_raw_schema: tuple[AsyncEngine, str, str],
) -> None:
    """
    Verifies Alembic `0004_driver_rankings_and_excused` on live PostgreSQL inside an ephemeral schema:
    1. Upgrades `0003 -> 0004` on populated rows including Fill-In (`min_wkly=0`), validating
       `hard_min_wkly <= min_wkly` backfill and `convalidated=True` for all additive CheckConstraints.
    2. Enforces `uq_driver_rank_overrides_lower_name`, boolean parity constraints, and zero FK to
       `driver_profiles.name` (ranking rows survive `delete(DriverProfileORM)`).
    3. Cleanly reverses `0004 -> 0003` via `downgrade -1` and re-applies `0004` via `upgrade head`.
    """
    schema_engine, schema_name, normalized_url = neon_raw_schema

    # 1. Upgrade to 0003 and seed populated pre-0004 rows (including Fill-In min_wkly=0)
    await _run_alembic_on_engine(
        schema_engine,
        normalized_url,
        lambda cfg: command.upgrade(cfg, "0003_drop_assignment_driver_fk"),
    )
    async with schema_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO driver_profiles "
                "(name, shift_type, status, avail_days_per_wk, min_wkly, max_wkly, target_2wk, "
                "target_w1, target_w2, require_consecutive_days, min_weekend_days_off, "
                "max_consecutive_days, priority_boost, previous_cycle_shifts, last_30_days_shifts, "
                "custom_notes, roster_order) VALUES "
                "('Alex', 'Morning', 'Active', 7, 3, 5, 8, 4, 4, false, 0, 5, false, 8, 16, '', 0), "
                "('FillInPat', 'Afternoon', 'Active', 7, 0, 2, 0, 0, 0, false, 0, 5, false, 0, 0, '', 1)"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO solver_configs "
                "(id, time_limit_seconds, num_search_workers, enforce_exact_weekly_targets, "
                "strict_shift_type, freeze_before_day_idx, preserve_existing_schedule, "
                "weight_2wk_variance, weight_weekly_split_variance, weight_priority_boost_bonus, "
                "weight_30d_equity_bonus, weight_preferred_vehicle, weight_vehicle_consistency, "
                "weight_consecutive_days, weight_reference_similarity, weight_day_work_change, "
                "weight_unaffected_vehicle_change) VALUES "
                "(1, 15.0, 4, false, true, 0, true, 1200, 250, 600, 350, 12000, 400, 40, 10, 450, 1400)"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO call_out_records "
                "(week_of, day_idx, day_label, calendar_date, vehicle, shift, driver, vacated_to_open, notes) "
                "VALUES ('2026-10-25', 0, 'Sun 10/25', '2026-10-25', '102', 'Morning', 'Alex', false, 'legacy')"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO tardiness_records "
                "(week_of, day_idx, day_label, calendar_date, vehicle, shift, driver, notes) "
                "VALUES ('2026-10-25', 1, 'Mon 10/26', '2026-10-26', '102', 'Morning', 'Alex', 'late')"
            )
        )

    # 2. Upgrade 0003 -> 0004 (pinned historical revision)
    await _run_alembic_on_engine(
        schema_engine,
        normalized_url,
        lambda cfg: command.upgrade(cfg, "0004_driver_rankings_and_excused"),
    )

    expected_validated_checks = (
        "ck_driver_profiles_hard_min_wkly",
        "ck_solver_configs_tier2_soft_max_non_neg",
        "ck_solver_configs_hard_floor_non_neg",
        "ck_solver_configs_soft_min_non_neg",
        "ck_solver_configs_rank_priority_non_neg",
        "ck_call_out_records_excused_category_parity",
        "ck_tardiness_records_excused_category_parity",
    )
    async with schema_engine.connect() as conn:
        assert (
            await conn.execute(text("SELECT version_num FROM alembic_version"))
        ).scalar_one() == "0004_driver_rankings_and_excused"
        hard_mins = dict(
            (
                await conn.execute(
                    text("SELECT name, hard_min_wkly FROM driver_profiles")
                )
            ).all()
        )
        assert hard_mins == {"Alex": 2, "FillInPat": 0}

        for ck_name in expected_validated_checks:
            validated = (
                await conn.execute(
                    text(
                        "SELECT c.convalidated FROM pg_constraint c "
                        "JOIN pg_namespace n ON n.oid = c.connamespace "
                        "WHERE n.nspname = :schema AND c.conname = :ck_name"
                    ),
                    {"schema": schema_name, "ck_name": ck_name},
                )
            ).scalar_one()
            assert validated is True, f"Constraint {ck_name!r} was not validated"

        idx_def = (
            await conn.execute(
                text(
                    "SELECT indexdef FROM pg_indexes "
                    "WHERE schemaname = :schema AND tablename = 'driver_rank_overrides' "
                    "AND indexname = 'uq_driver_rank_overrides_lower_name'"
                ),
                {"schema": schema_name},
            )
        ).scalar_one()
        assert "UNIQUE INDEX" in idx_def.upper()
        assert "lower((driver_name)::text)" in idx_def.lower()

    # 3. Verify 0004 CRUD, constraint rejection, and survival across delete(DriverProfileORM)
    factory = async_sessionmaker(
        bind=schema_engine, class_=AsyncSession, expire_on_commit=False
    )
    async with factory() as session:
        await session.execute(
            text("INSERT INTO ranking_policy_configs (id) VALUES (1)")
        )
        session.add(
            RankingMetricDefinitionORM(
                metric_key="safety_score",
                display_name="Safety Score",
                weight=25.0,
            )
        )
        await session.flush()
        session.add_all(
            [
                DriverRankingValueORM(
                    driver_name="Alex", metric_key="safety_score", numeric_value=97.0
                ),
                DriverRankOverrideORM(
                    driver_name="Alex", manual_rank=1, override_reason="Lead trainer"
                ),
            ]
        )
        await session.commit()

        # Case-variant override rejected by uq_driver_rank_overrides_lower_name
        session.add(
            DriverRankOverrideORM(
                driver_name="alex", manual_rank=2, override_reason="Duplicate case"
            )
        )
        with pytest.raises(IntegrityError):
            await session.commit()
        await session.rollback()

        # Invalid parity / floor / config rejected by PostgreSQL CheckConstraints at 0004
        for bad_sql in (
            (
                "INSERT INTO call_out_records "
                "(week_of, day_idx, day_label, calendar_date, vehicle, shift, driver, "
                "vacated_to_open, is_excused, incident_category, notes) VALUES "
                "('2026-10-25', 2, 'Tue 10/27', '2026-10-27', '102', 'Morning', 'Alex', "
                "false, true, 'unexcused_callout', '')"
            ),
            (
                "INSERT INTO tardiness_records "
                "(week_of, day_idx, day_label, calendar_date, vehicle, shift, driver, "
                "is_excused, incident_category, notes) VALUES "
                "('2026-10-25', 2, 'Tue 10/27', '2026-10-27', '102', 'Morning', 'Alex', "
                "false, 'excused_tardy', '')"
            ),
        ):
            with pytest.raises(IntegrityError):
                await session.execute(text(bad_sql))
                await session.commit()
            await session.rollback()

        session.add(SolverConfigORM(id=2, weight_rank_priority_bonus=-10))
        with pytest.raises(IntegrityError):
            await session.commit()
        await session.rollback()

        # Roster wipe must preserve driver_ranking_values and driver_rank_overrides
        await session.execute(delete(DriverProfileORM))
        await session.commit()
        assert (
            await session.get(DriverRankingValueORM, ("Alex", "safety_score"))
            is not None
        )
        assert await session.get(DriverRankOverrideORM, "Alex") is not None

        session.add(
            DriverProfileORM(
                name="FillInPat",
                shift_type="Afternoon",
                status="Active",
                min_wkly=0,
                hard_min_wkly=0,
            )
        )
        await session.commit()

    # 4. Downgrade -1 (0004 -> 0003) and re-upgrade to 0004 (pinned historical revision)
    await _run_alembic_on_engine(
        schema_engine, normalized_url, lambda cfg: command.downgrade(cfg, "-1")
    )
    async with schema_engine.connect() as conn:
        assert (
            await conn.execute(text("SELECT version_num FROM alembic_version"))
        ).scalar_one() == "0003_drop_assignment_driver_fk"

    await _run_alembic_on_engine(
        schema_engine,
        normalized_url,
        lambda cfg: command.upgrade(cfg, "0004_driver_rankings_and_excused"),
    )
    async with schema_engine.connect() as conn:
        assert (
            await conn.execute(text("SELECT version_num FROM alembic_version"))
        ).scalar_one() == "0004_driver_rankings_and_excused"
        fill_in_hard = (
            await conn.execute(
                text(
                    "SELECT hard_min_wkly FROM driver_profiles WHERE name = 'FillInPat'"
                )
            )
        ).scalar_one()
        assert fill_in_hard == 0


# ==============================================================================
# 14. ALEMBIC 0005 DRIVER PERFORMANCE SCORECARDS ON LIVE POSTGRESQL (EPHEMERAL)
# ==============================================================================


def test_neon_alembic_0005_url_resolution_guardrails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verifies migration URL resolution prevents `-pooler`/placeholders and respects ALEMBIC_DATABASE_URL / LOCAL_DEV_DATABASE_URL priority."""
    _resolve_direct_neon_dev_url()

    for key in (
        "ALEMBIC_DATABASE_URL",
        "LOCAL_DEV_DATABASE_URL",
        "DATABASE_URL",
        "NEON_DATABASE_URL",
    ):
        monkeypatch.delenv(key, raising=False)

    # Load resolve_migration_url without relying on implicit production fallback
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "_test_alembic_env_guard", REPO_ROOT / "alembic" / "env.py"
    )
    assert spec is not None and spec.loader is not None
    # Verify via alembic CLI config directly (rejects -pooler and placeholders)
    for bad_url, match in (
        (
            "postgresql://u:p@ep-dev-pooler.us-west-2.aws.neon.tech/neondb?sslmode=verify-full",
            "-pooler",
        ),
        (
            "postgresql://u:p@ep-your-dev-branch.us-west-2.aws.neon.tech/neondb?sslmode=verify-full",
            "placeholder",
        ),
    ):
        with pytest.raises(RuntimeError, match=match):
            command.upgrade(_make_alembic_config(bad_url), "head", sql=True)

    # Confirm explicit ALEMBIC_DATABASE_URL takes precedence over LOCAL_DEV_DATABASE_URL
    monkeypatch.setenv(
        "ALEMBIC_DATABASE_URL",
        "postgresql://u:p@ep-alembic-pooler.us-west-2.aws.neon.tech/neondb?sslmode=verify-full",
    )
    monkeypatch.setenv(
        "LOCAL_DEV_DATABASE_URL",
        "postgresql://u:p@ep-direct-dev.us-west-2.aws.neon.tech/neondb?sslmode=verify-full",
    )
    with pytest.raises(RuntimeError, match="-pooler"):
        command.upgrade(_make_alembic_config(""), "head", sql=True)


async def _assert_full_orm_metadata_parity_pg(
    schema_engine: AsyncEngine,
    schema_name: str,
) -> None:
    """Asserts 100% 36-table Base.metadata parity on a live PostgreSQL ephemeral schema."""
    await _assert_current_schema(schema_engine, schema_name)

    def _inspect_sync(sync_conn: Connection) -> None:
        insp = inspect(sync_conn)
        migrated_tables = set(insp.get_table_names(schema=schema_name)) - {
            "alembic_version"
        }
        expected_tables = set(Base.metadata.tables.keys())
        assert len(expected_tables) == 36
        assert migrated_tables == expected_tables

        for tbl_name, orm_table in Base.metadata.tables.items():
            reflected_cols = {
                c["name"]: c for c in insp.get_columns(tbl_name, schema=schema_name)
            }
            orm_col_names = {c.name for c in orm_table.columns}
            assert set(reflected_cols.keys()) == orm_col_names, (
                f"PG column mismatch on {tbl_name!r}: "
                f"migrated={sorted(reflected_cols)} vs orm={sorted(orm_col_names)}"
            )
            for col in orm_table.columns:
                assert bool(reflected_cols[col.name]["nullable"]) is bool(
                    col.nullable
                ), f"PG nullability mismatch on {tbl_name}.{col.name}"

            pk_info = insp.get_pk_constraint(tbl_name, schema=schema_name)
            assert pk_info["constrained_columns"] == [
                c.name for c in orm_table.primary_key.columns
            ]
            if tbl_name in _PERFORMANCE_TABLES:
                assert pk_info["name"] == f"pk_{tbl_name}"

            reflected_uqs = {
                uq["name"]: uq["column_names"]
                for uq in insp.get_unique_constraints(tbl_name, schema=schema_name)
                if uq.get("name")
            }
            for con in orm_table.constraints:
                if isinstance(con, UniqueConstraint) and con.name:
                    assert reflected_uqs.get(con.name) == [c.name for c in con.columns]

            reflected_fks = insp.get_foreign_keys(tbl_name, schema=schema_name)
            if tbl_name in _PERFORMANCE_TABLES:
                assert not any(
                    fk["referred_table"] == "driver_profiles" for fk in reflected_fks
                )
                assert not any(
                    str((fk.get("options") or {}).get("ondelete") or "").upper()
                    == "CASCADE"
                    for fk in reflected_fks
                )

            if tbl_name in _PERFORMANCE_TABLES | {
                "ranking_policy_configs",
                "call_out_records",
                "tardiness_records",
            }:
                expected_cks = {
                    con.name
                    for con in orm_table.constraints
                    if isinstance(con, CheckConstraint) and con.name
                }
                reflected_cks = {
                    ck["name"]
                    for ck in insp.get_check_constraints(tbl_name, schema=schema_name)
                    if ck.get("name")
                }
                assert expected_cks.issubset(reflected_cks), (
                    f"PG missing CheckConstraints on {tbl_name!r}: "
                    f"{sorted(expected_cks - reflected_cks)}"
                )

            reflected_idxs = {
                idx["name"]: idx
                for idx in insp.get_indexes(tbl_name, schema=schema_name)
                if idx.get("name")
            }
            for orm_idx in orm_table.indexes:
                assert orm_idx.name in reflected_idxs, (
                    f"PG missing index {orm_idx.name!r} on {tbl_name!r}"
                )
                assert bool(reflected_idxs[orm_idx.name]["unique"]) is bool(
                    orm_idx.unique
                )

        assert not any(
            fk["referred_table"] == "samsara_shift_records"
            for fk in insp.get_foreign_keys(
                "samsara_shift_revisions", schema=schema_name
            )
        )

    async with schema_engine.connect() as conn:
        await conn.run_sync(_inspect_sync)


@pytest.mark.asyncio
async def test_neon_alembic_0005_round_trip_metadata_constraints_jsonb_partial_indexes_and_roster_survival(
    neon_raw_schema: tuple[AsyncEngine, str, str],
) -> None:
    """
    Verifies Alembic `0005_driver_scorecards` on live PostgreSQL inside an ephemeral `neon_it_<hex>` schema:
    1. Populated `0004 -> 0005` preserves legacy rows and applies exact 0005 defaults.
    2. `lock_timeout='5s'` and `statement_timeout='30s'` are set and all 11 additive CKs are `convalidated=True`.
    3. Full 36-table ORM metadata parity at `0005`, `JSONB`/`TIME`/`NUMERIC`/`TIMESTAMPTZ` round-trips,
       CheckConstraint enforcement, and all 3 partial unique indexes (`WHERE` predicates) work on real PG.
    4. All 12 new tables survive roster reload (`delete(DriverProfileORM)`).
    5. Clean `0005 -> 0004 -> 0005` reversibility preserving 0004 legacy rows, checks, and indexes.
    """
    schema_engine, schema_name, normalized_url = neon_raw_schema
    await _assert_current_schema(schema_engine, schema_name)

    # 1. Upgrade to 0004 and seed populated legacy rows
    await _run_alembic_on_engine(
        schema_engine,
        normalized_url,
        lambda cfg: command.upgrade(cfg, "0004_driver_rankings_and_excused"),
    )
    await _assert_current_schema(schema_engine, schema_name)

    async with schema_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO driver_profiles "
                "(name, shift_type, status, avail_days_per_wk, min_wkly, max_wkly, target_2wk, "
                "target_w1, target_w2, require_consecutive_days, min_weekend_days_off, "
                "max_consecutive_days, priority_boost, previous_cycle_shifts, last_30_days_shifts, "
                "custom_notes, roster_order, hard_min_wkly) VALUES "
                "('Alex', 'Morning', 'Active', 7, 3, 5, 8, 4, 4, false, 0, 5, false, 8, 16, '', 0, 2)"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO ranking_policy_configs "
                "(id, enabled, tier1_reliability_threshold, tier2_floor_reliability_pct, "
                "tardy_weight, lookback_days, min_scheduled_shifts_for_tier2, "
                "legacy_review_acknowledged, updated_by) VALUES "
                "(1, true, 96.0, 72.0, 0.5, 90, 6, true, 'lead@example.com')"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO call_out_records "
                "(week_of, day_idx, day_label, calendar_date, vehicle, shift, driver, "
                "vacated_to_open, is_excused, incident_category, notes) VALUES "
                "('2026-12-06', 0, 'Sun 12/06', '2026-12-06', '102', 'Morning', 'Alex', "
                "false, false, 'unexcused_callout', 'pg legacy callout')"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO tardiness_records "
                "(week_of, day_idx, day_label, calendar_date, vehicle, shift, driver, "
                "is_excused, incident_category, notes) VALUES "
                "('2026-12-06', 1, 'Mon 12/07', '2026-12-07', '102', 'Morning', 'Alex', "
                "false, 'unexcused_tardy', 'pg legacy tardy')"
            )
        )

    # 2. Upgrade 0004 -> 0005 and verify session timeouts were applied by 0005 DDL
    cfg = _make_alembic_config(normalized_url)
    async with schema_engine.connect() as conn:
        active_schema = (
            await conn.execute(text("SELECT current_schema()"))
        ).scalar_one()
        assert active_schema == schema_name

        def _sync_upgrade_0005(sync_conn: Connection) -> None:
            cfg.attributes["connection"] = sync_conn
            command.upgrade(cfg, "head")

        await conn.run_sync(_sync_upgrade_0005)
        if conn.in_transaction():
            await conn.commit()
        lock_to = (await conn.execute(text("SHOW lock_timeout"))).scalar_one()
        stmt_to = (await conn.execute(text("SHOW statement_timeout"))).scalar_one()
        assert lock_to == "5s"
        assert stmt_to == "30s"

    await _assert_full_orm_metadata_parity_pg(schema_engine, schema_name)

    expected_validated_checks = (
        "ck_ranking_policy_driving_target_pos",
        "ck_ranking_policy_min_perf_shifts_pos",
        "ck_ranking_policy_short_shift_display_pos",
        "ck_ranking_policy_shift_clock_order",
        "ck_ranking_policy_sc_drive_w_non_neg",
        "ck_ranking_policy_sc_on_time_w_non_neg",
        "ck_ranking_policy_sc_speed_w_non_neg",
        "ck_ranking_policy_sc_target_w_non_neg",
        "ck_ranking_policy_sc_incomp_w_non_neg",
        "ck_call_out_records_notice_minutes_non_neg",
        "ck_tardiness_records_minutes_late_non_neg",
    )
    async with schema_engine.connect() as conn:
        assert (
            await conn.execute(text("SELECT version_num FROM alembic_version"))
        ).scalar_one() == "0005_driver_scorecards"
        for ck_name in expected_validated_checks:
            validated = (
                await conn.execute(
                    text(
                        "SELECT c.convalidated FROM pg_constraint c "
                        "JOIN pg_namespace n ON n.oid = c.connamespace "
                        "WHERE n.nspname = :schema AND c.conname = :ck_name"
                    ),
                    {"schema": schema_name, "ck_name": ck_name},
                )
            ).scalar_one()
            assert validated is True, f"PG constraint {ck_name!r} was not validated"

        # Verify partial unique index definitions in pg_indexes
        for idx_name, expected_where in (
            ("uq_samsara_import_batches_active_committed", "committed"),
            ("uq_perf_archived_drivers_samsara_id", "is not null"),
            ("uq_samsara_shift_records_samsara_id", "is not null"),
        ):
            idx_def = (
                await conn.execute(
                    text(
                        "SELECT indexdef FROM pg_indexes "
                        "WHERE schemaname = :schema AND indexname = :idx_name"
                    ),
                    {"schema": schema_name, "idx_name": idx_name},
                )
            ).scalar_one()
            assert "UNIQUE INDEX" in idx_def.upper()
            assert "WHERE" in idx_def.upper()
            assert expected_where in idx_def.lower()

        # Verify JSONB column data types in PG information_schema
        jsonb_cols = (
            await conn.execute(
                text(
                    "SELECT table_name, column_name, data_type "
                    "FROM information_schema.columns "
                    "WHERE table_schema = :schema "
                    "AND (table_name, column_name) IN ("
                    "('samsara_import_batches', 'source_basenames_json'), "
                    "('samsara_import_batches', 'reconciliation_json'), "
                    "('samsara_shift_revisions', 'after_json'), "
                    "('performance_review_snapshots', 'snapshot_payload_json'), "
                    "('ranking_snapshots', 'driver_entries_json'))"
                ),
                {"schema": schema_name},
            )
        ).all()
        assert len(jsonb_cols) == 5
        assert all(str(r[2]) == "jsonb" for r in jsonb_cols)

    # 3. Exercise ORM CRUD, JSONB round-trip, CheckConstraints, partial unique indexes & roster reload
    factory = async_sessionmaker(
        bind=schema_engine, class_=AsyncSession, expire_on_commit=False
    )
    async with factory() as session:
        pol = await session.get(RankingPolicyConfigORM, 1)
        assert pol is not None
        assert pol.use_scorecard_ranking_inputs is False
        assert pol.driving_target_minutes == 390
        assert pol.min_performance_shifts == 5
        assert pol.morning_shift_start_time == time(6, 0)
        assert pol.shift_midpoint_cutoff_time == time(12, 0)
        assert pol.afternoon_shift_start_time == time(14, 30)
        assert pol.short_shift_display_minutes == 360
        assert pol.scorecard_drive_weight == Decimal("50.0000")
        assert pol.scorecard_on_time_weight == Decimal("30.0000")
        assert pol.scorecard_speed_weight == Decimal("20.0000")

        # Partial unique index on samsara_import_batches: preview duplicates OK, committed duplicate rejected
        b_prev_1 = SamsaraImportBatchORM(
            status="preview",
            window_start_date=date(2026, 12, 9),
            window_end_date=date(2026, 12, 22),
            source_basenames_json=["shifts.csv", "drivers.csv"],
            file_sha256_hashes_json={"shifts.csv": "h1"},
            content_set_digest="sha256:pg-partial-1",
            reconciliation_json={"delta_s": 0, "ok": True},
            preview_digest="sha256:p1",
            yellow_acknowledgements_json={"issues": ["Y-1"]},
            actor="lead@example.com",
        )
        b_prev_2 = SamsaraImportBatchORM(
            status="preview",
            window_start_date=date(2026, 12, 9),
            window_end_date=date(2026, 12, 22),
            content_set_digest="sha256:pg-partial-1",
            preview_digest="sha256:p2",
            actor="lead@example.com",
        )
        b_comm = SamsaraImportBatchORM(
            status="committed",
            window_start_date=date(2026, 12, 9),
            window_end_date=date(2026, 12, 22),
            source_basenames_json=["shifts.csv", "drivers.csv", "hub.csv"],
            file_sha256_hashes_json={"shifts.csv": "h1", "hub.csv": "h3"},
            content_set_digest="sha256:pg-partial-1",
            reconciliation_json={"matched": 104, "nested": {"rate": 0.4}},
            inserted_shift_count=104,
            preview_digest="sha256:p3",
            yellow_acknowledgements_json={"ack_by": "lead@example.com"},
            actor="lead@example.com",
            committed_at=datetime(2026, 12, 23, 18, 0, tzinfo=UTC),
        )
        session.add_all([b_prev_1, b_prev_2, b_comm])
        await session.commit()
        b_comm_id = b_comm.id

        # Verify JSONB round-trip fidelity
        reloaded_batch = await session.get(SamsaraImportBatchORM, b_comm_id)
        assert reloaded_batch is not None
        assert reloaded_batch.source_basenames_json == [
            "shifts.csv",
            "drivers.csv",
            "hub.csv",
        ]
        assert reloaded_batch.reconciliation_json == {
            "matched": 104,
            "nested": {"rate": 0.4},
        }

        # Duplicate committed batch with same digest + window -> IntegrityError
        session.add(
            SamsaraImportBatchORM(
                status="committed",
                window_start_date=date(2026, 12, 9),
                window_end_date=date(2026, 12, 22),
                content_set_digest="sha256:pg-partial-1",
                preview_digest="sha256:dup",
                actor="lead@example.com",
            )
        )
        with pytest.raises(IntegrityError):
            await session.commit()
        await session.rollback()

        # Partial unique index on performance_archived_drivers: multiple NULLs OK, dup non-null rejected
        arch_null_1 = PerformanceArchivedDriverORM(
            display_label="No ID One",
            normalized_label="no id one",
            samsara_driver_id=None,
            created_by="lead@example.com",
        )
        arch_null_2 = PerformanceArchivedDriverORM(
            display_label="No ID Two",
            normalized_label="no id two",
            samsara_driver_id=None,
            created_by="lead@example.com",
        )
        arch_id = PerformanceArchivedDriverORM(
            display_label="Sam Archived",
            normalized_label="sam archived",
            samsara_driver_id="sam-pg-018",
            created_by="lead@example.com",
        )
        session.add_all([arch_null_1, arch_null_2, arch_id])
        await session.commit()

        session.add(
            PerformanceArchivedDriverORM(
                display_label="Sam Dup",
                normalized_label="sam dup",
                samsara_driver_id="sam-pg-018",
                created_by="lead@example.com",
            )
        )
        with pytest.raises(IntegrityError):
            await session.commit()
        await session.rollback()

        # Partial unique index on samsara_shift_records: multiple NULLs OK, dup non-null rejected
        sh_null_1 = SamsaraShiftRecordORM(
            canonical_driver_key="scheduler:alex",
            shift_date=date(2026, 12, 9),
            driving_seconds=22500,
            speeding_seconds=60,
            speed_tracked_seconds=22000,
            samsara_shift_id=None,
            natural_shift_key="scheduler:alex|2026-12-09|null-1",
            source_import_batch_id=b_comm_id,
            last_updated_batch_id=b_comm_id,
        )
        sh_null_2 = SamsaraShiftRecordORM(
            canonical_driver_key="scheduler:alex",
            shift_date=date(2026, 12, 10),
            driving_seconds=21600,
            samsara_shift_id=None,
            natural_shift_key="scheduler:alex|2026-12-10|null-2",
            source_import_batch_id=b_comm_id,
            last_updated_batch_id=b_comm_id,
        )
        sh_ext = SamsaraShiftRecordORM(
            canonical_driver_key="scheduler:alex",
            shift_date=date(2026, 12, 11),
            driving_seconds=23400,
            samsara_shift_id="shift-pg-101",
            natural_shift_key="scheduler:alex|2026-12-11|ext-1",
            source_import_batch_id=b_comm_id,
            last_updated_batch_id=b_comm_id,
        )
        session.add_all([sh_null_1, sh_null_2, sh_ext])
        await session.commit()
        sh_null_1_id = sh_null_1.id
        sh_null_1_key = sh_null_1.natural_shift_key

        session.add(
            SamsaraShiftRecordORM(
                canonical_driver_key="scheduler:alex",
                shift_date=date(2026, 12, 12),
                driving_seconds=20000,
                samsara_shift_id="shift-pg-101",
                natural_shift_key="scheduler:alex|2026-12-12|ext-dup",
                source_import_batch_id=b_comm_id,
                last_updated_batch_id=b_comm_id,
            )
        )
        with pytest.raises(IntegrityError):
            await session.commit()
        await session.rollback()

        # Seed remaining 0005 tables and verify PG CheckConstraint enforcement
        mapping = SamsaraDriverMappingORM(
            source_key="id:sam-pg-001",
            source_label="Alex S.",
            samsara_driver_id="sam-pg-001",
            scheduler_driver_name="Alex",
            actor="lead@example.com",
        )
        coaching = DriverCoachingRecordORM(
            canonical_driver_key="scheduler:alex",
            coaching_date=date(2026, 12, 20),
            agreed_objectives="Maintain target",
            manager_notes="Private",
            follow_up_date=date(2027, 1, 3),
            completion_status="Open",
            created_by="lead@example.com",
            updated_by="lead@example.com",
        )
        session.add_all([mapping, coaching])
        await session.flush()

        exc = PerformanceExceptionORM(
            canonical_driver_key="scheduler:alex",
            shift_date=date(2026, 12, 9),
            samsara_shift_record_id=sh_null_1_id,
            logical_shift_key=sh_null_1_key,
            duration_minutes=15,
            category="vehicle_failure",
            is_excused=True,
            exclude_from_drive_time=True,
            created_by="lead@example.com",
            updated_by="lead@example.com",
        )
        session.add(exc)
        await session.flush()

        session.add_all(
            [
                SamsaraShiftRevisionORM(
                    batch_id=b_comm_id,
                    logical_shift_key=sh_null_1_key,
                    sequence_no=1,
                    operation="insert",
                    before_json=None,
                    after_json={"driving_seconds": 22500},
                    resulting_version=1,
                ),
                SamsaraDriverSummaryORM(
                    batch_id=b_comm_id,
                    source_identity_key="id:sam-pg-001",
                    source_driver_name="Alex S.",
                    resolved_driver_key="scheduler:alex",
                    driver_status="active",
                    window_start_date=date(2026, 12, 9),
                    window_end_date=date(2026, 12, 22),
                    total_shifts_worked=3,
                    total_drive_seconds=67500,
                    validation_result="validated",
                ),
                SamsaraHubSummaryORM(
                    batch_id=b_comm_id,
                    metric_name="total_driving_time",
                    value_text="18:45",
                    numeric_value=Decimal("67500.0000"),
                    unit="seconds",
                ),
                PerformanceExceptionAuditLogORM(
                    exception_id=exc.id,
                    actor="lead@example.com",
                    action="create",
                    before_json=None,
                    after_json={"category": "vehicle_failure"},
                ),
                PerformanceReviewSnapshotORM(
                    canonical_driver_key="scheduler:alex",
                    as_of_date=date(2026, 12, 22),
                    window_start_date=date(2026, 12, 9),
                    window_end_date=date(2026, 12, 22),
                    actor="lead@example.com",
                    snapshot_payload_json={"kpi": {"drive": 22500}},
                    coaching_record_id=coaching.id,
                ),
                RankingSnapshotORM(
                    event_id="evt-pg-0005-1",
                    cause="samsara_import_commit",
                    import_batch_id=b_comm_id,
                    actor="lead@example.com",
                    window_start_date=date(2026, 12, 9),
                    window_end_date=date(2026, 12, 22),
                    ranking_mode="scorecard",
                    policy_json={"use_scorecard_ranking_inputs": True},
                    weights_json={"drive": 50, "on_time": 30, "speed": 20},
                    input_summary_json={"eligible": 1},
                    driver_entries_json=[{"driver": "Alex", "rank": 1, "score": 90.38}],
                ),
            ]
        )
        await session.commit()

        # Invalid CheckConstraint values rejected by PostgreSQL
        for invalid_obj in (
            CallOutRecordORM(
                week_of="2026-12-06",
                day_idx=2,
                day_label="Tue 12/08",
                calendar_date="2026-12-08",
                vehicle="102",
                shift="Morning",
                driver="Alex",
                notice_minutes=-5,
            ),
            TardinessRecordORM(
                week_of="2026-12-06",
                day_idx=2,
                day_label="Tue 12/08",
                calendar_date="2026-12-08",
                vehicle="102",
                shift="Morning",
                driver="Alex",
                minutes_late=-1,
            ),
            SamsaraShiftRecordORM(
                canonical_driver_key="scheduler:alex",
                shift_date=date(2026, 12, 13),
                driving_seconds=100,
                speeding_seconds=100,
                speed_tracked_seconds=50,
                natural_shift_key="scheduler:alex|2026-12-13|bad-spd",
                source_import_batch_id=b_comm_id,
                last_updated_batch_id=b_comm_id,
            ),
            PerformanceExceptionORM(
                canonical_driver_key="scheduler:alex",
                shift_date=date(2026, 12, 13),
                category="other",
                custom_reason="   ",
                created_by="lead@example.com",
                updated_by="lead@example.com",
            ),
        ):
            session.add(invalid_obj)
            with pytest.raises(IntegrityError):
                await session.commit()
            await session.rollback()

        # Roster reload (`delete(DriverProfileORM)`) preserves all 0005 rows
        await session.execute(delete(DriverProfileORM))
        await session.commit()
        assert (
            await session.execute(select(SamsaraDriverMappingORM))
        ).scalar_one().scheduler_driver_name == "Alex"
        assert (
            len((await session.execute(select(SamsaraShiftRecordORM))).scalars().all())
            == 3
        )
        assert (
            await session.execute(select(RankingSnapshotORM))
        ).scalar_one().event_id == "evt-pg-0005-1"

    # 4. Downgrade -1 (0005 -> 0004) and verify 0004 rows/checks/indexes survive intact
    await _assert_current_schema(schema_engine, schema_name)
    await _run_alembic_on_engine(
        schema_engine, normalized_url, lambda cfg: command.downgrade(cfg, "-1")
    )
    async with schema_engine.connect() as conn:
        assert (
            await conn.execute(text("SELECT version_num FROM alembic_version"))
        ).scalar_one() == "0004_driver_rankings_and_excused"
        pg_tables = set(
            (
                await conn.execute(
                    text(
                        "SELECT table_name FROM information_schema.tables "
                        "WHERE table_schema = :schema"
                    ),
                    {"schema": schema_name},
                )
            )
            .scalars()
            .all()
        )
        assert _PERFORMANCE_TABLES.isdisjoint(pg_tables)
        assert (
            await conn.execute(
                text("SELECT lookback_days FROM ranking_policy_configs WHERE id = 1")
            )
        ).scalar_one() == 90
        assert (
            await conn.execute(
                text("SELECT notes FROM call_out_records WHERE driver = 'Alex'")
            )
        ).scalar_one() == "pg legacy callout"
        assert (
            await conn.execute(
                text("SELECT notes FROM tardiness_records WHERE driver = 'Alex'")
            )
        ).scalar_one() == "pg legacy tardy"

    # 5. Re-upgrade 0004 -> 0005 restores full 36-table parity cleanly
    await _run_alembic_on_engine(
        schema_engine, normalized_url, lambda cfg: command.upgrade(cfg, "head")
    )
    await _assert_full_orm_metadata_parity_pg(schema_engine, schema_name)


@pytest.mark.asyncio
async def test_neon_alembic_0005_precreated_create_all_and_lookalike_rejection(
    neon_raw_schema: tuple[AsyncEngine, str, str],
) -> None:
    """Verifies matching `create_all` precreation succeeds and incompatible lookalike fails fast on live PG."""
    schema_engine, schema_name, normalized_url = neon_raw_schema
    await _assert_current_schema(schema_engine, schema_name)

    # 1. Start at 0004, run Base.metadata.create_all (creating the 12 new tables), then upgrade head
    await _run_alembic_on_engine(
        schema_engine,
        normalized_url,
        lambda cfg: command.upgrade(cfg, "0004_driver_rankings_and_excused"),
    )
    async with schema_engine.begin() as conn:
        await conn.execute(text("INSERT INTO ranking_policy_configs (id) VALUES (1)"))
        await conn.run_sync(Base.metadata.create_all)

    await _run_alembic_on_engine(
        schema_engine, normalized_url, lambda cfg: command.upgrade(cfg, "head")
    )
    await _assert_full_orm_metadata_parity_pg(schema_engine, schema_name)

    # 2. Incompatible lookalike in a fresh ephemeral schema raises RuntimeError
    bad_schema = f"neon_it_{uuid.uuid4().hex[:12]}"
    assert _SCHEMA_NAME_RE.fullmatch(bad_schema)
    admin_engine = _build_schema_engine(normalized_url)
    bad_engine = _build_schema_engine(normalized_url, schema_name=bad_schema)
    try:
        async with admin_engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{bad_schema}"'))
        await _assert_current_schema(bad_engine, bad_schema)
        await _run_alembic_on_engine(
            bad_engine,
            normalized_url,
            lambda cfg: command.upgrade(cfg, "0004_driver_rankings_and_excused"),
        )
        async with bad_engine.begin() as conn:
            await conn.execute(
                text(
                    "CREATE TABLE samsara_import_batches ("
                    "id INTEGER NOT NULL PRIMARY KEY, "
                    "status VARCHAR(24) NOT NULL DEFAULT 'preview')"
                )
            )
        with pytest.raises(RuntimeError, match="samsara_import_batches"):
            await _run_alembic_on_engine(
                bad_engine, normalized_url, lambda cfg: command.upgrade(cfg, "head")
            )
    finally:
        await bad_engine.dispose()
        try:
            async with admin_engine.begin() as conn:
                await conn.execute(
                    text(f'DROP SCHEMA IF EXISTS "{bad_schema}" CASCADE')
                )
        finally:
            await admin_engine.dispose()


@pytest.mark.asyncio
async def test_neon_alembic_0005_logical_backup_and_restore_in_isolated_pg_schemas(
    neon_raw_schema: tuple[AsyncEngine, str, str],
) -> None:
    """
    Actual PostgreSQL logical backup-and-restore proof across two ephemeral non-public schemas:
    1. Populate 0004 + 0005 tables in `neon_it_<hex>`.
    2. Extract full logical row backup across populated tables.
    3. Destructively downgrade primary schema `0005 -> 0004`.
    4. Create `neon_it_<hex>_restore`, assert `SELECT current_schema()` == restore schema,
       restore schema + data + sequences, verify row counts, values (JSONB/Numeric/Time/Timestamptz),
       and live CheckConstraint / partial unique index enforcement, then drop both schemas cleanly.
    """
    primary_engine, primary_schema, normalized_url = neon_raw_schema
    restore_schema = f"{primary_schema}_restore"
    assert _SCHEMA_NAME_RE.fullmatch(restore_schema)

    await _assert_current_schema(primary_engine, primary_schema)
    await _run_alembic_on_engine(
        primary_engine, normalized_url, lambda cfg: command.upgrade(cfg, "head")
    )

    # 1. Populate 0004 + 0005 rows in primary ephemeral schema
    primary_factory = async_sessionmaker(
        bind=primary_engine, class_=AsyncSession, expire_on_commit=False
    )
    async with primary_factory() as session:
        session.add_all(
            [
                DriverProfileORM(name="Alex", shift_type="Morning", status="Active"),
                RankingPolicyConfigORM(
                    id=1,
                    use_scorecard_ranking_inputs=True,
                    driving_target_minutes=405,
                    morning_shift_start_time=time(5, 30),
                    shift_midpoint_cutoff_time=time(11, 45),
                    afternoon_shift_start_time=time(14, 0),
                    scorecard_drive_weight=Decimal("45.2500"),
                    scorecard_on_time_weight=Decimal("34.7500"),
                    scorecard_speed_weight=Decimal("20.0000"),
                ),
                CallOutRecordORM(
                    week_of="2026-12-06",
                    day_idx=0,
                    day_label="Sun 12/06",
                    calendar_date="2026-12-06",
                    vehicle="102",
                    shift="Morning",
                    driver="Alex",
                    scheduled_start_time=datetime(2026, 12, 6, 14, 0, tzinfo=UTC),
                    cancelled_at=datetime(2026, 12, 6, 13, 15, tzinfo=UTC),
                    notice_minutes=45,
                    notes="PG backup callout",
                ),
            ]
        )
        batch = SamsaraImportBatchORM(
            status="committed",
            window_start_date=date(2026, 12, 9),
            window_end_date=date(2026, 12, 22),
            source_basenames_json=["shifts.csv", "drivers.csv"],
            file_sha256_hashes_json={"shifts.csv": "sha-pg-1"},
            content_set_digest="sha256:pg-backup-1",
            reconciliation_json={"matched": 104, "pooled_pct": "0.40"},
            inserted_shift_count=1,
            preview_digest="sha256:pg-prev-1",
            yellow_acknowledgements_json={"ack": True},
            actor="lead@example.com",
            committed_at=datetime(2026, 12, 23, 18, 0, tzinfo=UTC),
        )
        arch = PerformanceArchivedDriverORM(
            display_label="Sam Archived",
            normalized_label="sam archived",
            samsara_driver_id="sam-bkp-18",
            created_by="lead@example.com",
        )
        session.add_all([batch, arch])
        await session.flush()

        shift = SamsaraShiftRecordORM(
            canonical_driver_key="scheduler:alex",
            shift_date=date(2026, 12, 9),
            driving_seconds=23400,
            speeding_seconds=45,
            speed_tracked_seconds=23000,
            displayed_speeding_pct=Decimal("0.196"),
            samsara_shift_id="shift-bkp-1",
            natural_shift_key="scheduler:alex|2026-12-09|bkp",
            source_import_batch_id=batch.id,
            last_updated_batch_id=batch.id,
        )
        session.add(shift)
        await session.flush()

        session.add(
            RankingSnapshotORM(
                event_id="evt-pg-bkp-1",
                cause="samsara_import_commit",
                import_batch_id=batch.id,
                actor="lead@example.com",
                window_start_date=date(2026, 12, 9),
                window_end_date=date(2026, 12, 22),
                ranking_mode="scorecard",
                policy_json={"driving_target_minutes": 405},
                weights_json={"drive": "45.2500"},
                input_summary_json={"shifts": 1},
                driver_entries_json=[{"driver": "Alex", "rank": 1}],
            )
        )
        await session.commit()

    # 2. Extract logical backup in dependency order from primary ephemeral schema
    backup_tables = (
        "driver_profiles",
        "ranking_policy_configs",
        "call_out_records",
        "samsara_import_batches",
        "performance_archived_drivers",
        "samsara_shift_records",
        "ranking_snapshots",
    )
    backup_rows: dict[str, list[dict[str, Any]]] = {}
    async with primary_engine.connect() as conn:
        assert (
            await conn.execute(text("SELECT current_schema()"))
        ).scalar_one() == primary_schema
        for tbl_name in backup_tables:
            tbl = Base.metadata.tables[tbl_name]
            rows = (await conn.execute(select(tbl))).mappings().all()
            backup_rows[tbl_name] = [dict(r) for r in rows]

    assert all(len(backup_rows[t]) == 1 for t in backup_tables)

    # 3. Destructively downgrade primary schema 0005 -> 0004 (proving 0005 data loss on downgrade)
    await _run_alembic_on_engine(
        primary_engine, normalized_url, lambda cfg: command.downgrade(cfg, "-1")
    )
    async with primary_engine.connect() as conn:
        dropped_check = (
            await conn.execute(
                text(
                    "SELECT COUNT(*) FROM information_schema.tables "
                    "WHERE table_schema = :schema AND table_name = 'samsara_shift_records'"
                ),
                {"schema": primary_schema},
            )
        ).scalar_one()
        assert dropped_check == 0

    # 4. Restore into a second isolated non-public ephemeral schema `neon_it_<hex>_restore`
    admin_engine = _build_schema_engine(normalized_url)
    restore_engine = _build_schema_engine(normalized_url, schema_name=restore_schema)
    try:
        async with admin_engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{restore_schema}"'))
        await _assert_current_schema(restore_engine, restore_schema)

        await _run_alembic_on_engine(
            restore_engine, normalized_url, lambda cfg: command.upgrade(cfg, "head")
        )
        await _assert_full_orm_metadata_parity_pg(restore_engine, restore_schema)

        async with restore_engine.begin() as conn:
            assert (
                await conn.execute(text("SELECT current_schema()"))
            ).scalar_one() == restore_schema
            for tbl_name in backup_tables:
                tbl = Base.metadata.tables[tbl_name]
                if backup_rows[tbl_name]:
                    await conn.execute(tbl.insert(), backup_rows[tbl_name])
            # Synchronize identity sequences after explicit-ID restore
            for seq_tbl in (
                "call_out_records",
                "samsara_import_batches",
                "performance_archived_drivers",
                "samsara_shift_records",
                "ranking_snapshots",
            ):
                await conn.execute(
                    text(
                        f"SELECT setval(pg_get_serial_sequence('{seq_tbl}', 'id'), "
                        f"COALESCE((SELECT MAX(id) FROM {seq_tbl}), 1), true)"
                    )
                )

        # Verify restored row counts, exact values, and active PG constraints/partial unique indexes
        restore_factory = async_sessionmaker(
            bind=restore_engine, class_=AsyncSession, expire_on_commit=False
        )
        async with restore_factory() as session:
            pol = await session.get(RankingPolicyConfigORM, 1)
            assert pol is not None
            assert pol.use_scorecard_ranking_inputs is True
            assert pol.driving_target_minutes == 405
            assert pol.morning_shift_start_time == time(5, 30)
            assert pol.scorecard_drive_weight == Decimal("45.2500")

            co = (await session.execute(select(CallOutRecordORM))).scalar_one()
            assert co.notice_minutes == 45
            assert co.notes == "PG backup callout"

            restored_batch = (
                await session.execute(select(SamsaraImportBatchORM))
            ).scalar_one()
            assert restored_batch.reconciliation_json == {
                "matched": 104,
                "pooled_pct": "0.40",
            }

            restored_shift = (
                await session.execute(select(SamsaraShiftRecordORM))
            ).scalar_one()
            assert restored_shift.driving_seconds == 23400
            assert restored_shift.displayed_speeding_pct == Decimal("0.196")
            assert restored_shift.samsara_shift_id == "shift-bkp-1"

            restored_snap = (
                await session.execute(select(RankingSnapshotORM))
            ).scalar_one()
            assert restored_snap.event_id == "evt-pg-bkp-1"
            assert restored_snap.driver_entries_json == [{"driver": "Alex", "rank": 1}]

            # Constraints & partial unique indexes remain enforced after restore
            session.add(
                SamsaraImportBatchORM(
                    status="committed",
                    window_start_date=date(2026, 12, 9),
                    window_end_date=date(2026, 12, 22),
                    content_set_digest="sha256:pg-backup-1",
                    preview_digest="sha256:dup-after-restore",
                    actor="lead@example.com",
                )
            )
            with pytest.raises(IntegrityError):
                await session.commit()
            await session.rollback()
    finally:
        await restore_engine.dispose()
        try:
            async with admin_engine.begin() as conn:
                await conn.execute(
                    text(f'DROP SCHEMA IF EXISTS "{restore_schema}" CASCADE')
                )
        finally:
            await admin_engine.dispose()


# ==============================================================================
# 15. ROW 26e — CONCURRENT SAMSARA IMPORT RACES ON LIVE POSTGRESQL (EPHEMERAL)
# ==============================================================================

_PG_SAMSARA_WINDOW = DateWindow(
    start_date=date(2026, 12, 9), end_date=date(2026, 12, 22)
)
_PG_SAMSARA_AS_OF = date(2026, 12, 22)

_PG_CSV1_HEADERS: list[str] = [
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

_PG_CSV2_HEADERS: list[str] = [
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


def _make_pg_csv_bytes(headers: list[str], rows: list[list[str]]) -> bytes:
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(headers)
    for row in rows:
        writer.writerow(row)
    return buf.getvalue().encode("utf-8")


async def _seed_pg_samsara_roster(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    async with factory() as session:
        session.add(SystemConstraintParamsORM(id=1))
        session.add(RankingPolicyConfigORM(id=1))
        session.add_all(
            [
                DriverProfileORM(
                    name="Avery",
                    shift_type="Morning",
                    status="Active",
                    roster_order=0,
                ),
                DriverProfileORM(
                    name="Jordan",
                    shift_type="Afternoon",
                    status="Active",
                    roster_order=1,
                ),
            ]
        )
        await session.commit()


def _build_pg_samsara_uploads() -> tuple[
    list[RawCsvUpload], tuple[IdentityDecision, ...]
]:
    csv2 = RawCsvUpload(
        "pg_shifts.csv",
        _make_pg_csv_bytes(
            _PG_CSV2_HEADERS,
            [
                [
                    "Avery",
                    "2026-12-10",
                    "2026-12-10T06:00:00-08:00",
                    "2026-12-10T06:10:00-08:00",
                    "2026-12-10T12:40:00-08:00",
                    "2026-12-10T13:34:00-08:00",
                    "06:30",
                    "07:34",
                    "01:04",
                    "00:02",
                    "0.51%",
                    "Yes",
                    "100 DROP_ORIGIN_CANARY Way",
                    "200 DROP_DESTINATION_CANARY Ave",
                    "",
                    "DRV-PG-A1",
                    "SH-PG-1001",
                    "06:30",
                ],
                [
                    "Jordan",
                    "2026-12-11",
                    "2026-12-11T14:30:00-08:00",
                    "2026-12-11T14:40:00-08:00",
                    "2026-12-11T21:10:00-08:00",
                    "2026-12-11T22:04:00-08:00",
                    "06:30",
                    "07:34",
                    "01:04",
                    "00:01",
                    "0.26%",
                    "Yes",
                    "100 DROP_ORIGIN_CANARY Way",
                    "200 DROP_DESTINATION_CANARY Ave",
                    "",
                    "DRV-PG-J1",
                    "SH-PG-1002",
                    "06:30",
                ],
                [
                    "Retired PG Driver",
                    "2026-12-12",
                    "2026-12-12T06:00:00-08:00",
                    "2026-12-12T06:10:00-08:00",
                    "2026-12-12T12:40:00-08:00",
                    "2026-12-12T13:34:00-08:00",
                    "06:30",
                    "07:34",
                    "01:04",
                    "00:00",
                    "0.00%",
                    "Yes",
                    "100 DROP_ORIGIN_CANARY Way",
                    "200 DROP_DESTINATION_CANARY Ave",
                    "",
                    "DRV-PG-ARCH",
                    "SH-PG-1003",
                    "06:30",
                ],
            ],
        ),
    )
    csv1 = RawCsvUpload(
        "pg_drivers.csv",
        _make_pg_csv_bytes(
            _PG_CSV1_HEADERS,
            [
                [
                    "Avery",
                    "Active",
                    "1",
                    "06:30",
                    "06:30",
                    "07:34",
                    "06:10",
                    "12:40",
                    "01:04",
                    "0.51%",
                    "00:02",
                    "1",
                    "100.00%",
                    "0",
                    "0",
                    "",
                    "DRV-PG-A1",
                ],
                [
                    "Jordan",
                    "Active",
                    "1",
                    "06:30",
                    "06:30",
                    "07:34",
                    "14:40",
                    "21:10",
                    "01:04",
                    "0.26%",
                    "00:01",
                    "1",
                    "100.00%",
                    "0",
                    "0",
                    "",
                    "DRV-PG-J1",
                ],
            ],
        ),
    )
    decisions = (
        IdentityDecision(
            source_identity_key="id:DRV-PG-ARCH",
            action=IdentityResolutionAction.ARCHIVE,
            archived_display_label="Retired PG Driver",
            external_samsara_id="DRV-PG-ARCH",
        ),
    )
    return [csv1, csv2], decisions


@pytest.mark.asyncio
async def test_neon_samsara_concurrent_identical_commits_single_durable_winner(
    neon_migrated_factory: tuple[async_sessionmaker[AsyncSession], AsyncEngine, str],
) -> None:
    """Race 1 (live PG): two concurrent identical commits produce 1 durable winner & clean stale loser."""
    factory, schema_engine, schema_name = neon_migrated_factory
    await _assert_current_schema(schema_engine, schema_name)
    await _seed_pg_samsara_roster(factory)

    uploads, decisions = _build_pg_samsara_uploads()

    # Build valid previews on two independent PostgreSQL sessions
    async with factory() as s1:
        p1 = await build_samsara_import_preview_in_session(
            s1,
            uploads,
            auth_context=_MGR_CTX,
            selected_window=_PG_SAMSARA_WINDOW,
            identity_decisions=decisions,
            as_of_date=_PG_SAMSARA_AS_OF,
        )
    async with factory() as s2:
        p2 = await build_samsara_import_preview_in_session(
            s2,
            uploads,
            auth_context=_MGR_CTX,
            selected_window=_PG_SAMSARA_WINDOW,
            identity_decisions=decisions,
            as_of_date=_PG_SAMSARA_AS_OF,
        )
    assert p1.preview.red_count == 0
    assert p1.preview.preview_fingerprint == p2.preview.preview_fingerprint

    ack1 = SamsaraImportAcknowledgement(
        reviewed_preview_fingerprint=p1.preview.preview_fingerprint,
        explicitly_acknowledged=p1.preview.yellow_count > 0,
        acknowledged_yellow_issue_ids=(
            p1.preview.yellow_issue_ids if p1.preview.yellow_count > 0 else ()
        ),
    )
    ack2 = SamsaraImportAcknowledgement(
        reviewed_preview_fingerprint=p2.preview.preview_fingerprint,
        explicitly_acknowledged=p2.preview.yellow_count > 0,
        acknowledged_yellow_issue_ids=(
            p2.preview.yellow_issue_ids if p2.preview.yellow_count > 0 else ()
        ),
    )

    epoch_before = get_samsara_import_cache_epoch()

    async def _run_commit(
        ack: SamsaraImportAcknowledgement,
    ) -> SamsaraImportCommitResult:
        return await commit_samsara_import(
            uploads,
            acknowledgement=ack,
            auth_context=_MGR_CTX,
            selected_window=_PG_SAMSARA_WINDOW,
            identity_decisions=decisions,
            as_of_date=_PG_SAMSARA_AS_OF,
            session_factory=factory,
        )

    outcomes = await asyncio.gather(
        _run_commit(ack1),
        _run_commit(ack2),
        return_exceptions=True,
    )

    winners = [
        o
        for o in outcomes
        if isinstance(o, SamsaraImportCommitResult) and o.committed is True
    ]
    stale_errors = [
        o for o in outcomes if isinstance(o, SamsaraImportStalePreviewError)
    ]
    noop_results = [
        o
        for o in outcomes
        if isinstance(o, SamsaraImportCommitResult) and o.is_noop_duplicate is True
    ]
    unexpected = [
        o
        for o in outcomes
        if o not in winners and o not in stale_errors and o not in noop_results
    ]
    assert unexpected == [], f"Unexpected PG race outcome(s): {unexpected!r}"
    assert len(winners) == 1
    assert len(stale_errors) + len(noop_results) == 1
    assert get_samsara_import_cache_epoch() == epoch_before + 1

    winner = winners[0]
    assert winner.batch_id is not None
    assert winner.batch_status == "committed"
    assert winner.inserted_shift_count == 3
    assert len(winner.revision_ids) == 3
    assert len(winner.driver_summary_ids) == 2
    assert len(winner.created_archived_driver_ids) == 1
    assert winner.ranking_snapshot is not None
    assert winner.ranking_snapshot.cause == CAUSE_SAMSARA_IMPORT
    assert winner.ranking_snapshot.source_import_batch_id == winner.batch_id

    # If loser got SamsaraImportStalePreviewError, verify fresh_preview and clean idempotent no-op retry
    if stale_errors:
        fresh = stale_errors[0].fresh_preview
        assert fresh.red_count == 0
        assert not any(
            d.operation in (ShiftDiffOperation.INSERT, ShiftDiffOperation.UPDATE)
            for d in fresh.shift_diffs
        )
        retry_noop = await commit_samsara_import(
            uploads,
            acknowledgement=SamsaraImportAcknowledgement(
                reviewed_preview_fingerprint=fresh.preview_fingerprint,
                explicitly_acknowledged=fresh.yellow_count > 0,
                acknowledged_yellow_issue_ids=(
                    fresh.yellow_issue_ids if fresh.yellow_count > 0 else ()
                ),
            ),
            auth_context=_MGR_CTX,
            selected_window=_PG_SAMSARA_WINDOW,
            identity_decisions=decisions,
            as_of_date=_PG_SAMSARA_AS_OF,
            session_factory=factory,
        )
        assert retry_noop.committed is False
        assert retry_noop.is_noop_duplicate is True
        assert retry_noop.existing_committed_batch_id == winner.batch_id
        assert retry_noop.ranking_snapshot is None
        assert get_samsara_import_cache_epoch() == epoch_before + 1

    # Verify durable PG JSONB, TIMESTAMPTZ, Numeric, and partial unique index on a brand-new PG session
    async with factory() as v_sess:
        assert (
            int(
                (
                    await v_sess.scalar(
                        select(func.count()).select_from(SamsaraImportBatchORM)
                    )
                )
                or 0
            )
            == 1
        )
        assert (
            int(
                (
                    await v_sess.scalar(
                        select(func.count()).select_from(PerformanceArchivedDriverORM)
                    )
                )
                or 0
            )
            == 1
        )
        assert (
            int(
                (
                    await v_sess.scalar(
                        select(func.count()).select_from(SamsaraDriverMappingORM)
                    )
                )
                or 0
            )
            == 1
        )
        assert (
            int(
                (
                    await v_sess.scalar(
                        select(func.count()).select_from(SamsaraShiftRecordORM)
                    )
                )
                or 0
            )
            == 3
        )
        assert (
            int(
                (
                    await v_sess.scalar(
                        select(func.count()).select_from(SamsaraShiftRevisionORM)
                    )
                )
                or 0
            )
            == 3
        )
        assert (
            int(
                (
                    await v_sess.scalar(
                        select(func.count()).select_from(SamsaraDriverSummaryORM)
                    )
                )
                or 0
            )
            == 2
        )
        assert (
            int(
                (
                    await v_sess.scalar(
                        select(func.count()).select_from(RankingSnapshotORM)
                    )
                )
                or 0
            )
            == 1
        )

        batch_row = await v_sess.get(SamsaraImportBatchORM, winner.batch_id)
        assert batch_row is not None
        assert batch_row.status == "committed"
        assert batch_row.committed_at is not None
        assert batch_row.committed_at.tzinfo is not None
        assert isinstance(batch_row.reconciliation_json, dict)
        assert isinstance(batch_row.yellow_acknowledgements_json, dict)
        assert batch_row.source_basenames_json == ["pg_drivers.csv", "pg_shifts.csv"]

        avery_shift = (
            await v_sess.execute(
                select(SamsaraShiftRecordORM).where(
                    SamsaraShiftRecordORM.samsara_shift_id == "SH-PG-1001"
                )
            )
        ).scalar_one()
        assert avery_shift.on_duty_start_at is not None
        assert avery_shift.on_duty_start_at.tzinfo is not None
        assert avery_shift.displayed_speeding_pct == Decimal("0.51")

        avery_sum = (
            await v_sess.execute(
                select(SamsaraDriverSummaryORM).where(
                    SamsaraDriverSummaryORM.source_identity_key == "id:DRV-PG-A1"
                )
            )
        ).scalar_one()
        assert avery_sum.pooled_speeding_pct == Decimal("0.51")
        assert avery_sum.validation_result == "validated"

        # Verify PG uq_samsara_import_batches_active_committed rejects duplicate committed digest+window
        v_sess.add(
            SamsaraImportBatchORM(
                status="committed",
                window_start_date=_PG_SAMSARA_WINDOW.start_date,
                window_end_date=_PG_SAMSARA_WINDOW.end_date,
                content_set_digest=batch_row.content_set_digest,
                preview_digest="e" * 64,
                actor="fleet.manager@example.com",
            )
        )
        with pytest.raises(IntegrityError):
            await v_sess.commit()
        await v_sess.rollback()


@pytest.mark.asyncio
async def test_neon_samsara_concurrent_input_mutation_deterministic_stale_and_retry(
    neon_migrated_factory: tuple[async_sessionmaker[AsyncSession], AsyncEngine, str],
) -> None:
    """Race 2A (live PG): D-008 lock barrier forces policy edit first -> blocked import fails stale, retry commits."""
    factory, schema_engine, schema_name = neon_migrated_factory
    await _assert_current_schema(schema_engine, schema_name)
    await _seed_pg_samsara_roster(factory)

    uploads, decisions = _build_pg_samsara_uploads()
    async with factory() as s0:
        p0 = await build_samsara_import_preview_in_session(
            s0,
            uploads,
            auth_context=_MGR_CTX,
            selected_window=_PG_SAMSARA_WINDOW,
            identity_decisions=decisions,
            as_of_date=_PG_SAMSARA_AS_OF,
        )
    assert p0.preview.red_count == 0
    ack0 = SamsaraImportAcknowledgement(
        reviewed_preview_fingerprint=p0.preview.preview_fingerprint,
        explicitly_acknowledged=p0.preview.yellow_count > 0,
        acknowledged_yellow_issue_ids=(
            p0.preview.yellow_issue_ids if p0.preview.yellow_count > 0 else ()
        ),
    )

    lock_acquired = asyncio.Event()
    epoch_before = get_samsara_import_cache_epoch()

    async def _policy_mutator_holds_d008_lock() -> None:
        async with factory() as mut_sess:
            await mut_sess.execute(
                select(SystemConstraintParamsORM)
                .where(SystemConstraintParamsORM.id == 1)
                .with_for_update()
            )
            lock_acquired.set()
            # Hold D-008 lock briefly so the racing import truly blocks on PG FOR UPDATE
            await asyncio.sleep(0.15)
            await _execute_update_ranking_policy(
                mut_sess,
                RankingPolicyConfig(driving_target_minutes=405),
                auth_context=_MGR_CTX,
                as_of_date=_PG_SAMSARA_AS_OF,
            )
            await mut_sess.commit()

    async def _import_racer() -> SamsaraImportCommitResult:
        await lock_acquired.wait()
        return await commit_samsara_import(
            uploads,
            acknowledgement=ack0,
            auth_context=_MGR_CTX,
            selected_window=_PG_SAMSARA_WINDOW,
            identity_decisions=decisions,
            as_of_date=_PG_SAMSARA_AS_OF,
            session_factory=factory,
        )

    mut_outcome, import_outcome = await asyncio.gather(
        _policy_mutator_holds_d008_lock(),
        _import_racer(),
        return_exceptions=True,
    )
    assert mut_outcome is None
    assert isinstance(import_outcome, SamsaraImportStalePreviewError), (
        f"Expected SamsaraImportStalePreviewError after policy edit, got: {import_outcome!r}"
    )
    assert get_samsara_import_cache_epoch() == epoch_before

    # Verify 0 import rows/import snapshots exist on PG while policy update + its snapshot are durable
    async with factory() as v_sess:
        pol = await v_sess.get(RankingPolicyConfigORM, 1)
        assert pol is not None
        assert pol.driving_target_minutes == 405
        assert (
            int(
                (
                    await v_sess.scalar(
                        select(func.count()).select_from(SamsaraImportBatchORM)
                    )
                )
                or 0
            )
            == 0
        )
        assert (
            int(
                (
                    await v_sess.scalar(
                        select(func.count()).select_from(SamsaraShiftRecordORM)
                    )
                )
                or 0
            )
            == 0
        )
        snaps_before_retry = await list_ranking_snapshots(
            auth_context=_MGR_CTX, session_factory=factory
        )
        assert [s.cause for s in snaps_before_retry] == [CAUSE_POLICY_UPDATE]

    # Retry with refreshed preview fingerprint -> succeeds durably
    fresh = import_outcome.fresh_preview
    retry_res = await commit_samsara_import(
        uploads,
        acknowledgement=SamsaraImportAcknowledgement(
            reviewed_preview_fingerprint=fresh.preview_fingerprint,
            explicitly_acknowledged=fresh.yellow_count > 0,
            acknowledged_yellow_issue_ids=(
                fresh.yellow_issue_ids if fresh.yellow_count > 0 else ()
            ),
        ),
        auth_context=_MGR_CTX,
        selected_window=_PG_SAMSARA_WINDOW,
        identity_decisions=decisions,
        as_of_date=_PG_SAMSARA_AS_OF,
        session_factory=factory,
    )
    assert retry_res.committed is True
    assert retry_res.batch_id is not None
    assert retry_res.inserted_shift_count == 3
    assert get_samsara_import_cache_epoch() == epoch_before + 1

    snaps_after_retry = await list_ranking_snapshots(
        auth_context=_MGR_CTX, session_factory=factory
    )
    assert {s.cause for s in snaps_after_retry} == {
        CAUSE_POLICY_UPDATE,
        CAUSE_SAMSARA_IMPORT,
    }


@pytest.mark.asyncio
async def test_neon_samsara_free_race_import_vs_exception_mutation_no_deadlock(
    neon_migrated_factory: tuple[async_sessionmaker[AsyncSession], AsyncEngine, str],
) -> None:
    """Race 2B (live PG): free asyncio.gather race of import commit vs exception write never deadlocks or loses updates."""
    factory, schema_engine, schema_name = neon_migrated_factory
    await _assert_current_schema(schema_engine, schema_name)
    await _seed_pg_samsara_roster(factory)

    uploads, decisions = _build_pg_samsara_uploads()
    async with factory() as s0:
        p0 = await build_samsara_import_preview_in_session(
            s0,
            uploads,
            auth_context=_MGR_CTX,
            selected_window=_PG_SAMSARA_WINDOW,
            identity_decisions=decisions,
            as_of_date=_PG_SAMSARA_AS_OF,
        )
    ack0 = SamsaraImportAcknowledgement(
        reviewed_preview_fingerprint=p0.preview.preview_fingerprint,
        explicitly_acknowledged=p0.preview.yellow_count > 0,
        acknowledged_yellow_issue_ids=(
            p0.preview.yellow_issue_ids if p0.preview.yellow_count > 0 else ()
        ),
    )

    import_outcome, exc_outcome = await asyncio.gather(
        commit_samsara_import(
            uploads,
            acknowledgement=ack0,
            auth_context=_MGR_CTX,
            selected_window=_PG_SAMSARA_WINDOW,
            identity_decisions=decisions,
            as_of_date=_PG_SAMSARA_AS_OF,
            session_factory=factory,
        ),
        performance_service_mod.create_performance_exception(
            driver_identity=CanonicalDriverIdentity.for_scheduler("Avery"),
            shift_date=date(2026, 12, 10),
            category=PerformanceExceptionCategory.VEHICLE_FAILURE,
            auth_context=_MGR_CTX,
            session_factory=factory,
        ),
        return_exceptions=True,
    )

    # Exception write MUST always succeed without deadlock or lost update
    assert not isinstance(exc_outcome, BaseException), (
        f"Exception write failed during PG race: {exc_outcome!r}"
    )

    if isinstance(import_outcome, SamsaraImportStalePreviewError):
        # Exception won first -> import wrote 0 rows; re-preview/retry commits cleanly
        async with factory() as check_sess:
            assert (
                int(
                    (
                        await check_sess.scalar(
                            select(func.count()).select_from(SamsaraImportBatchORM)
                        )
                    )
                    or 0
                )
                == 0
            )
        fresh = import_outcome.fresh_preview
        final_import = await commit_samsara_import(
            uploads,
            acknowledgement=SamsaraImportAcknowledgement(
                reviewed_preview_fingerprint=fresh.preview_fingerprint,
                explicitly_acknowledged=fresh.yellow_count > 0,
                acknowledged_yellow_issue_ids=(
                    fresh.yellow_issue_ids if fresh.yellow_count > 0 else ()
                ),
            ),
            auth_context=_MGR_CTX,
            selected_window=_PG_SAMSARA_WINDOW,
            identity_decisions=decisions,
            as_of_date=_PG_SAMSARA_AS_OF,
            session_factory=factory,
        )
        assert final_import.committed is True
    else:
        assert isinstance(import_outcome, SamsaraImportCommitResult), (
            f"Unexpected PG race import outcome: {import_outcome!r}"
        )
        assert import_outcome.committed is True

    # Final durable PG state in BOTH race orders: 1 batch, 3 shifts, 1 snapshot, 1 exception + 1 audit row
    async with factory() as v_sess:
        assert (
            int(
                (
                    await v_sess.scalar(
                        select(func.count()).select_from(SamsaraImportBatchORM)
                    )
                )
                or 0
            )
            == 1
        )
        assert (
            int(
                (
                    await v_sess.scalar(
                        select(func.count()).select_from(SamsaraShiftRecordORM)
                    )
                )
                or 0
            )
            == 3
        )
        assert (
            int(
                (
                    await v_sess.scalar(
                        select(func.count()).select_from(RankingSnapshotORM)
                    )
                )
                or 0
            )
            == 1
        )
        assert (
            int(
                (
                    await v_sess.scalar(
                        select(func.count()).select_from(PerformanceExceptionORM)
                    )
                )
                or 0
            )
            == 1
        )
        assert (
            int(
                (
                    await v_sess.scalar(
                        select(func.count()).select_from(
                            PerformanceExceptionAuditLogORM
                        )
                    )
                )
                or 0
            )
            == 1
        )


# ==============================================================================
# TASK 5: POSTGRESQL TWO-SESSION SWAP CONCURRENCY RACES (`swap_concurrency`)
# ==============================================================================


@pytest.mark.asyncio
async def test_neon_swap_concurrency_duplicate_pending_submits(
    neon_migrated_factory: tuple[async_sessionmaker[AsyncSession], AsyncEngine, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two PG sessions racing to submit identical Pending swaps serialize on Meta(1)->Meta(3): 1 succeeds, 1 raises SwapConflictError."""
    factory, schema_engine, schema_name = neon_migrated_factory
    await _assert_current_schema(schema_engine, schema_name)
    monkeypatch.setenv("APP_ACCESS_PASSCODE", "neon-conc-dup-2026")
    fleet, drivers, sys_params, cycle_dates, config, res = _make_two_person_bundle()
    week_of = cycle_dates.week1_start.isoformat()
    alex_state = AttrDict()

    async with factory() as session:
        await save_persistent_app_state(
            fleet,
            drivers,
            sys_params,
            cycle_dates,
            config,
            res,
            session=session,
            auth_context=_MGR_CTX,
        )
        ok_gate, _ = await authenticate_app_passcode(
            "neon-conc-dup-2026", session=session, session_state=alex_state
        )
        assert ok_gate is True
        await register_driver_pin(
            "Alex", "4829", session=session, session_state=alex_state
        )
        await session.commit()

    alex_ctx = AuthContext.driver(
        passcode_version=int(alex_state["app_passcode_version"]),
        driver_name="Alex",
        driver_pin_verified=True,
        driver_pin_version=int(alex_state["verified_driver_pin_version"]),
    )
    payload = SwapRequestCreatePayload(
        weekOf=week_of,
        driver1="Alex",
        driver2="Jordan",
        driver1DayIdx=1,
        driver1Shift="Morning",
        driver1Vehicle="102",
        driver2DayIdx=2,
        driver2Shift="Morning",
        driver2Vehicle="102",
        openShiftRequestMode="swap",
        notes="Concurrent duplicate submit race",
    )

    barrier = asyncio.Barrier(2)

    async def _submit_race() -> str:
        async with factory() as tx_sess:
            await barrier.wait()
            try:
                out = await submit_swap_request_db(
                    payload,
                    tx_sess,
                    auth_context=alex_ctx,
                    today=cycle_dates.week1_start,
                )
                await tx_sess.commit()
                return f"ok:{out.id}"
            except SwapConflictError:
                await tx_sess.rollback()
                return "conflict"

    outcomes = await asyncio.gather(_submit_race(), _submit_race())
    ok_outcomes = [o for o in outcomes if o.startswith("ok:")]
    conflict_outcomes = [o for o in outcomes if o == "conflict"]
    assert len(ok_outcomes) == 1
    assert len(conflict_outcomes) == 1

    async with factory() as v_sess:
        rows = (await v_sess.execute(select(SwapRequest))).scalars().all()
        assert len(rows) == 1
        assert rows[0].status == "Pending"


@pytest.mark.asyncio
async def test_neon_swap_concurrency_conflicting_pickups_and_swaps_approve_vs_approve(
    neon_migrated_factory: tuple[async_sessionmaker[AsyncSession], AsyncEngine, str],
) -> None:
    """Two PG sessions racing to approve competing Pending pickups for the same OPEN slot: strictly 1 succeeds, 1 raises SwapConflictError."""
    factory, schema_engine, schema_name = neon_migrated_factory
    await _assert_current_schema(schema_engine, schema_name)
    fleet, drivers, sys_params, cycle_dates, config, res = _make_two_person_bundle()
    week_of = cycle_dates.week1_start.isoformat()
    # Add an OPEN slot on Day 5 Van 101 Morning
    res.grid_lookup[(5, "101", "Morning")] = "OPEN SHIFT"

    async with factory() as session:
        await save_persistent_app_state(
            fleet,
            drivers,
            sys_params,
            cycle_dates,
            config,
            res,
            session=session,
            auth_context=_MGR_CTX,
        )
        p_alex = await submit_swap_request_db(
            SwapRequestCreatePayload(
                id="neon-race-pick-alex",
                weekOf=week_of,
                driver1="Alex",
                driver2="OPEN SHIFTS",
                driver2DayIdx=5,
                driver2Shift="Morning",
                driver2Vehicle="101",
            ),
            session,
            auth_context=_MGR_CTX,
            today=cycle_dates.week1_start,
        )
        p_jordan = await submit_swap_request_db(
            SwapRequestCreatePayload(
                id="neon-race-pick-jordan",
                weekOf=week_of,
                driver1="Jordan",
                driver2="OPEN SHIFTS",
                driver2DayIdx=5,
                driver2Shift="Morning",
                driver2Vehicle="101",
            ),
            session,
            auth_context=_MGR_CTX,
            today=cycle_dates.week1_start,
        )
        await session.commit()

    barrier = asyncio.Barrier(2)

    async def _approve_race(swap_id: str) -> str:
        async with factory() as tx_sess:
            await barrier.wait()
            try:
                out = await update_swap_status_db(
                    swap_id,
                    SwapStatusUpdatePayload(status="Approved"),
                    tx_sess,
                    auth_context=_MGR_CTX,
                    dispatch_email=False,
                    today=cycle_dates.week1_start,
                )
                await tx_sess.commit()
                return f"approved:{out.id}"
            except SwapConflictError:
                await tx_sess.rollback()
                return f"conflict:{swap_id}"

    outcomes = await asyncio.gather(
        _approve_race(p_alex.id),
        _approve_race(p_jordan.id),
    )
    approved = [o for o in outcomes if o.startswith("approved:")]
    conflicts = [o for o in outcomes if o.startswith("conflict:")]
    assert len(approved) == 1
    assert len(conflicts) == 1

    async with factory() as v_sess:
        winner_assign = (
            await v_sess.execute(
                select(AssignmentRecordORM).where(
                    AssignmentRecordORM.day_idx == 5,
                    AssignmentRecordORM.vehicle == "101",
                    AssignmentRecordORM.shift == "Morning",
                )
            )
        ).scalar_one()
        expected_winner = "Alex" if approved[0].endswith(p_alex.id) else "Jordan"
        assert winner_assign.driver == expected_winner
        swaps = {
            r.id: r.status
            for r in (await v_sess.execute(select(SwapRequest))).scalars().all()
        }
        assert sorted(swaps.values()) == ["Approved", "Pending"]


@pytest.mark.asyncio
async def test_neon_swap_concurrency_approve_vs_submit_revalidation_no_deadlock(
    neon_migrated_factory: tuple[async_sessionmaker[AsyncSession], AsyncEngine, str],
) -> None:
    """Two PG sessions racing Approve(SWP-112 moving Alex Day 1 -> Jordan) vs Submit(new giveaway of Alex Day 1) never deadlock."""
    factory, schema_engine, schema_name = neon_migrated_factory
    await _assert_current_schema(schema_engine, schema_name)
    fleet, drivers, sys_params, cycle_dates, config, res = _make_two_person_bundle()
    week_of = cycle_dates.week1_start.isoformat()

    async with factory() as session:
        await save_persistent_app_state(
            fleet,
            drivers,
            sys_params,
            cycle_dates,
            config,
            res,
            session=session,
            auth_context=_MGR_CTX,
        )
        swp112 = await submit_swap_request_db(
            SwapRequestCreatePayload(
                id="SWP-112",
                weekOf=week_of,
                driver1="Alex",
                driver2="Jordan",
                driver1DayIdx=1,
                driver1Shift="Morning",
                driver1Vehicle="102",
                openShiftRequestMode="giveaway",
            ),
            session,
            auth_context=_MGR_CTX,
            today=cycle_dates.week1_start,
        )
        await session.commit()

    barrier = asyncio.Barrier(2)

    async def _approve_112() -> str:
        async with factory() as tx_sess:
            await barrier.wait()
            out = await update_swap_status_db(
                swp112.id,
                SwapStatusUpdatePayload(status="Approved"),
                tx_sess,
                auth_context=_MGR_CTX,
                dispatch_email=False,
                today=cycle_dates.week1_start,
            )
            await tx_sess.commit()
            return f"approved:{out.id}"

    async def _submit_competing() -> str:
        async with factory() as tx_sess:
            await barrier.wait()
            try:
                out = await submit_swap_request_db(
                    SwapRequestCreatePayload(
                        id="SWP-113",
                        weekOf=week_of,
                        driver1="Alex",
                        driver2="D" * 64,
                        driver1DayIdx=1,
                        driver1Shift="Morning",
                        driver1Vehicle="102",
                        openShiftRequestMode="giveaway",
                    ),
                    tx_sess,
                    auth_context=_MGR_CTX,
                    today=cycle_dates.week1_start,
                )
                await tx_sess.commit()
                return f"submitted:{out.id}"
            except SwapConflictError:
                await tx_sess.rollback()
                return "submit_conflict"

    approve_out, submit_out = await asyncio.gather(_approve_112(), _submit_competing())
    assert approve_out == "approved:SWP-112"
    assert submit_out in ("submit_conflict", "submitted:SWP-113")

    async with factory() as v_sess:
        slot = (
            await v_sess.execute(
                select(AssignmentRecordORM).where(
                    AssignmentRecordORM.day_idx == 1,
                    AssignmentRecordORM.vehicle == "102",
                    AssignmentRecordORM.shift == "Morning",
                )
            )
        ).scalar_one()
        assert slot.driver == "Jordan"

        if submit_out == "submitted:SWP-113":
            # If Submit won the lock first, approving SWP-113 now MUST fail closed with SwapConflictError
            with pytest.raises(SwapConflictError, match="occupied by 'Jordan'"):
                await update_swap_status_db(
                    "SWP-113",
                    SwapStatusUpdatePayload(status="Approved"),
                    v_sess,
                    auth_context=_MGR_CTX,
                    dispatch_email=False,
                    today=cycle_dates.week1_start,
                )
            await v_sess.rollback()
        else:
            assert await v_sess.get(SwapRequest, "SWP-113") is None


@pytest.mark.asyncio
async def test_neon_open_shift_pickup_vs_swap_status_update_no_deadlock(
    neon_migrated_factory: tuple[async_sessionmaker[AsyncSession], AsyncEngine, str],
) -> None:
    """Two PG sessions racing update_swap_status_db(Approve SWP-P1) vs submit_open_shift_pickup_db(same slot) never deadlock."""
    factory, schema_engine, schema_name = neon_migrated_factory
    await _assert_current_schema(schema_engine, schema_name)
    fleet, drivers, sys_params, cycle_dates, config, res = _make_two_person_bundle()
    week_of = cycle_dates.week1_start.isoformat()
    res.grid_lookup[(3, "102", "Morning")] = OPEN_SHIFT_LABEL

    async with factory() as session:
        await save_persistent_app_state(
            fleet,
            drivers,
            sys_params,
            cycle_dates,
            config,
            res,
            session=session,
            auth_context=_MGR_CTX,
        )
        swp_p1 = await submit_swap_request_db(
            SwapRequestCreatePayload(
                id="SWP-P1",
                weekOf=week_of,
                driver1="Alex",
                driver2="OPEN SHIFTS",
                driver2DayIdx=3,
                driver2Shift="Morning",
                driver2Vehicle="102",
                openShiftRequestMode="pickup",
                requestKind="pickup",
            ),
            session,
            auth_context=_MGR_CTX,
            today=cycle_dates.week1_start,
        )
        await session.commit()

    barrier = asyncio.Barrier(2)
    target_slot = BoardSlotRef(day_idx=3, vehicle_id="102", shift_key="Morning")

    async def _approve_pickup() -> str:
        async with factory() as tx_sess:
            await barrier.wait()
            out = await update_swap_status_db(
                swp_p1.id,
                SwapStatusUpdatePayload(status="Approved"),
                tx_sess,
                auth_context=_MGR_CTX,
                dispatch_email=False,
                today=cycle_dates.week1_start,
            )
            await tx_sess.commit()
            return f"approved:{out.id}"

    async def _submit_competing_pickup() -> str:
        async with factory() as tx_sess:
            await barrier.wait()
            try:
                out = await submit_open_shift_pickup_db(
                    res,
                    target_slot,
                    driver_name="Alex",
                    notes="Competing tap during approval",
                    auth_context=_MGR_CTX,
                    today=cycle_dates.week1_start,
                    session=tx_sess,
                )
                await tx_sess.commit()
                return f"submitted:{out.id}"
            except SwapConflictError:
                await tx_sess.rollback()
                return "pickup_conflict"

    approve_out, pickup_out = await asyncio.gather(
        _approve_pickup(), _submit_competing_pickup()
    )
    assert approve_out == "approved:SWP-P1"
    assert pickup_out == "pickup_conflict"

    async with factory() as v_sess:
        slot_row = (
            await v_sess.execute(
                select(AssignmentRecordORM).where(
                    AssignmentRecordORM.day_idx == 3,
                    AssignmentRecordORM.vehicle == "102",
                    AssignmentRecordORM.shift == "Morning",
                )
            )
        ).scalar_one()
        assert slot_row.driver == "Alex"

        all_swaps = (await v_sess.execute(select(SwapRequest))).scalars().all()
        assert len(all_swaps) == 1
        assert all_swaps[0].id == "SWP-P1"
        assert all_swaps[0].status == "Approved"
