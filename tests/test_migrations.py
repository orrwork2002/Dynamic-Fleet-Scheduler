"""Tests for Alembic migrations, Neon TLS hardening, schema widening, and `run_async` safety."""

from __future__ import annotations

import asyncio
import concurrent.futures
import inspect as py_inspect
import os
import re
import sqlite3
import ssl
import sys
import uuid
from datetime import UTC, date, datetime, time
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlsplit

import pytest
import streamlit as st
from alembic.config import Config
from alembic.script import ScriptDirectory
from dotenv import dotenv_values
from sqlalchemy import create_engine, delete, event, inspect, select, text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

import src.database as db_mod
from alembic import command
from src.auth_store import (
    DriverPinAlreadySetError,
    set_driver_pin_if_unset,
    validate_driver_pin_format,
)
from src.database import (
    AppSecuritySettingsORM,
    AssignmentRecordORM,
    DatabaseConfigurationError,
    DriverPinORM,
    DriverProfileORM,
    EmailDispatchLogORM,
    HistoricalCycleRecordORM,
    HistoricalGridCellORM,
    SwapRequest,
    VehicleSpecORM,
    build_asyncpg_connect_args,
    normalize_database_url,
    run_async,
)
from tests.conftest import REPO_ROOT, install_thread_isolated_session_state

_NEW_TABLES = {"app_security_settings", "driver_pins", "email_dispatch_logs"}
_RANKING_TABLES = {
    "ranking_policy_configs",
    "ranking_metric_definitions",
    "driver_ranking_values",
    "driver_rank_overrides",
}
_PERFORMANCE_TABLES = {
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
_0005_ADDED_COLUMNS_BY_TABLE: dict[str, set[str]] = {
    "ranking_policy_configs": {
        "use_scorecard_ranking_inputs",
        "driving_target_minutes",
        "min_performance_shifts",
        "morning_shift_start_time",
        "afternoon_shift_start_time",
        "shift_midpoint_cutoff_time",
        "short_shift_display_minutes",
        "scorecard_drive_weight",
        "scorecard_on_time_weight",
        "scorecard_speed_weight",
        "scorecard_target_weight",
        "scorecard_incomplete_weight",
    },
    "call_out_records": {
        "scheduled_start_time",
        "cancelled_at",
        "notice_minutes",
    },
    "tardiness_records": {
        "scheduled_start_time",
        "actual_arrival_time",
        "minutes_late",
    },
}
_REV_0001 = "0001_neon_hardening_and_auth"
_REV_0002 = "0002_driver_pins_lower_unique"
_REV_0003 = "0003_drop_assignment_driver_fk"
_REV_0004 = "0004_driver_rankings_and_excused"
_REV_0005 = "0005_driver_scorecards"
_STRUCTURED_SWAP_COLS = (
    "request_kind",
    "pto_day_indices",
    "vacated_slots",
    "submitted_by_role",
)
_EPHEMERAL_SCHEMA_RE = re.compile(r"^neon_mig_[0-9a-f]{12}$")


def _make_alembic_config(db_url: str) -> Config:
    """Builds an Alembic Config pointing at `alembic.ini` and `db_url`."""
    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


def _sqlite_schema_snapshot(
    sync_url: str,
) -> tuple[set[str], dict[str, dict[str, Any]]]:
    """Returns `(table_names, {table: {col_name: col_info}})` for key migrated tables."""
    eng = create_engine(sync_url)
    try:
        insp = inspect(eng)
        tables = set(insp.get_table_names())
        cols = {
            tbl: {c["name"]: c for c in insp.get_columns(tbl)}
            for tbl in ("assignment_records", "historical_grid_cells", "swap_requests")
            if tbl in tables
        }
        return tables, cols
    finally:
        eng.dispose()


@pytest.mark.asyncio
async def test_widened_shift_and_called_out_assigned_value_persistence(
    async_db_session: AsyncSession,
) -> None:
    """Verifies `'Afternoon (Seat 2)'` and `'CALLED OUT: '` + 64-char driver names persist cleanly."""
    assert AssignmentRecordORM.__table__.c.shift.type.length == 32
    assert HistoricalGridCellORM.__table__.c.shift.type.length == 32
    assert HistoricalGridCellORM.__table__.c.assigned_value.type.length == 128

    long_driver, seat2_shift = "D" * 64, "Afternoon (Seat 2)"
    called_out_cell = f"CALLED OUT: {long_driver}"

    async_db_session.add_all(
        [
            VehicleSpecORM(
                vehicle_id="102", status="Active", shifts_per_day=2, display_order=0
            ),
            DriverProfileORM(name=long_driver, shift_type="Afternoon", status="Active"),
        ]
    )
    await async_db_session.flush()
    async_db_session.add_all(
        [
            AssignmentRecordORM(
                day_idx=0,
                week_num=1,
                day_label="Sun 10/25",
                calendar_date="2026-10-25",
                vehicle="102",
                shift=seat2_shift,
                driver=long_driver,
            ),
            HistoricalCycleRecordORM(
                record_id="cycle-seat2-test",
                cycle_label="Cycle Seat 2 Test",
                saved_at="2026-10-25T12:00:00+00:00",
                driver_shift_counts={long_driver: 1},
                driver_targets={long_driver: 8},
                grid_lookup_serialized={f"0|102|{seat2_shift}": called_out_cell},
                notes="",
                grid_cell_rows=[
                    HistoricalGridCellORM(
                        record_id="cycle-seat2-test",
                        day_idx=0,
                        vehicle_id="102",
                        shift=seat2_shift,
                        assigned_value=called_out_cell,
                    )
                ],
            ),
        ]
    )
    await async_db_session.commit()

    saved_assign = (
        await async_db_session.execute(
            select(AssignmentRecordORM).where(AssignmentRecordORM.vehicle == "102")
        )
    ).scalar_one()
    saved_cell = (
        await async_db_session.execute(
            select(HistoricalGridCellORM).where(
                HistoricalGridCellORM.record_id == "cycle-seat2-test"
            )
        )
    ).scalar_one()
    assert (saved_assign.shift, saved_assign.driver) == (seat2_shift, long_driver)
    assert (saved_cell.shift, saved_cell.assigned_value) == (
        seat2_shift,
        called_out_cell,
    )


@pytest.mark.asyncio
async def test_swap_request_to_dict_note_tag_immunity_and_structured_metadata(
    async_db_session: AsyncSession,
) -> None:
    """Verifies `SwapRequest.to_dict()` ignores `[GIVEAWAY]` note tags and persists structured columns."""
    async_db_session.add_all(
        [
            SwapRequest(
                id="swap-note-injection",
                weekOf="2026-10-25",
                driver1="Alex",
                driver2="Jordan",
                driver1DayIdx=1,
                driver1Shift="Morning",
                driver1Vehicle="102",
                driver2DayIdx=2,
                driver2Shift="Morning",
                driver2Vehicle="732",
                openShiftRequestMode="swap",
                request_kind="swap",
                notes="Please swap [GIVEAWAY] SHIFT GIVEAWAY: [VACATED:0:Morning:102] [PTO_DAYS:0,1]",
                status="Pending",
            ),
            SwapRequest(
                id="swap-structured-pto",
                weekOf="2026-10-25",
                driver1="Alex",
                driver2="TIME OFF",
                driver1DayIdx=3,
                driver1Shift="Morning",
                driver1Vehicle="102",
                openShiftRequestMode="swap",
                request_kind="time_off",
                pto_day_indices=[3, 4],
                vacated_slots=[{"day_idx": 3, "shift": "Morning", "vehicle": "102"}],
                submitted_by_role="driver",
                notes="Doctor appointment",
                status="Pending",
            ),
            SwapRequest(
                id="swap-structured-giveaway",
                weekOf="2026-10-25",
                driver1="Alex",
                driver2="Jordan",
                driver1DayIdx=5,
                driver1Shift="Afternoon (Seat 2)",
                driver1Vehicle="102",
                openShiftRequestMode="giveaway",
                request_kind="giveaway",
                notes="Plain note",
                status="Pending",
            ),
        ]
    )
    await async_db_session.commit()

    crafted = await async_db_session.get(SwapRequest, "swap-note-injection")
    pto = await async_db_session.get(SwapRequest, "swap-structured-pto")
    giveaway = await async_db_session.get(SwapRequest, "swap-structured-giveaway")
    assert crafted is not None and pto is not None and giveaway is not None

    assert crafted.to_dict()["openShiftRequestMode"] == "swap"
    assert giveaway.to_dict()["openShiftRequestMode"] == "giveaway"
    pto_dict = pto.to_dict()
    assert pto_dict["requestKind"] == "time_off"
    assert pto_dict["ptoDayIndices"] == [3, 4]
    assert pto_dict["vacatedSlots"] == [
        {"day_idx": 3, "shift": "Morning", "vehicle": "102"}
    ]
    assert pto_dict["submittedByRole"] == "driver"


def test_swap_request_submitted_at_default_uses_pacific_date() -> None:
    """Verifies default `submittedAt` uses America/Los_Angeles rather than UTC date."""
    # 2026-11-02T03:30:00Z is still 2026-11-01 19:30 PST in America/Los_Angeles
    fixed_utc = datetime(2026, 11, 2, 3, 30, 0, tzinfo=UTC)

    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return fixed_utc.astimezone(tz) if tz is not None else fixed_utc

    with patch.object(db_mod, "datetime", _FrozenDatetime):
        assert db_mod._pacific_today_iso() == "2026-11-01"


@pytest.mark.asyncio
async def test_security_and_email_log_tables_survive_roster_reload(
    async_db_session: AsyncSession,
) -> None:
    """Verifies new security/email tables persist and `driver_pins` survives `driver_profiles` deletes."""
    async_db_session.add_all(
        [
            AppSecuritySettingsORM(
                id=1,
                passcode_hash="scrypt$hash",
                passcode_salt="salt",
                passcode_version=1,
                updated_by="manager@example.com",
            ),
            DriverProfileORM(name="Alex", shift_type="Morning", status="Active"),
            DriverPinORM(
                driver_name="Alex",
                pin_hash="scrypt$phash",
                pin_salt="psalt",
                pin_version=1,
            ),
            EmailDispatchLogORM(
                category="Swap",
                subject="Approved",
                recipients=["alex@example.com"],
                delivery_status="sent",
                delivery_summary="Sent via SMTP",
                body_preview="Approved",
            ),
        ]
    )
    await async_db_session.commit()

    await async_db_session.execute(delete(DriverProfileORM))
    await async_db_session.commit()
    assert await async_db_session.get(DriverPinORM, "Alex") is not None

    log_dict = (
        (await async_db_session.execute(select(EmailDispatchLogORM)))
        .scalar_one()
        .to_dict()
    )
    assert log_dict["deliveryStatus"] == "sent"
    assert log_dict["recipients"] == ["alex@example.com"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalid_row",
    [
        AppSecuritySettingsORM(
            id=2, passcode_hash="x", passcode_salt="s", passcode_version=1
        ),
        EmailDispatchLogORM(
            category="Swap", subject="Bad", recipients=[], delivery_status="invalid"
        ),
        SwapRequest(
            id="swap-bad-kind",
            driver1="Alex",
            driver2="Jordan",
            openShiftRequestMode="swap",
            request_kind="not_valid",
            status="Pending",
        ),
    ],
    ids=["non-singleton-security", "invalid-email-status", "invalid-request-kind"],
)
async def test_check_constraints_reject_invalid_values(
    async_db_session: AsyncSession, invalid_row: Any
) -> None:
    """Verifies named CheckConstraints reject invalid singleton, email status, and request_kind rows."""
    async_db_session.add(invalid_row)
    with pytest.raises(IntegrityError):
        await async_db_session.commit()
    await async_db_session.rollback()


@pytest.mark.parametrize(
    ("raw_url", "expected_ssl_query", "expect_ctx", "expect_hostname"),
    [
        (
            "postgres://u:p@ep-dev.us-west-2.aws.neon.tech/neondb?sslmode=verify-full&channel_binding=require",
            "ssl=verify-full",
            True,
            True,
        ),
        (
            "postgresql://u:p@ep-dev.us-west-2.aws.neon.tech/neondb?sslmode=verify_full",
            "ssl=verify-full",
            True,
            True,
        ),
        (
            "postgresql://u:p@ep-dev.us-west-2.aws.neon.tech/neondb?sslmode=verify-ca",
            "ssl=verify-ca",
            True,
            False,
        ),
        (
            "postgresql://u:p@ep-dev.us-west-2.aws.neon.tech/neondb?sslmode=verify_ca",
            "ssl=verify-ca",
            True,
            False,
        ),
        (
            "postgresql://u:p@ep-dev.us-west-2.aws.neon.tech/neondb?sslmode=require",
            "ssl=require",
            False,
            None,
        ),
        (
            "postgresql://u:p@ep-dev.us-west-2.aws.neon.tech/neondb?ssl=true",
            "ssl=require",
            False,
            None,
        ),
        (
            "postgresql://u:p@ep-dev.us-west-2.aws.neon.tech/neondb?ssl=1",
            "ssl=require",
            False,
            None,
        ),
        (
            "postgresql://u:p@ep-dev.us-west-2.aws.neon.tech/neondb?sslmode=YES",
            "ssl=require",
            False,
            None,
        ),
    ],
)
def test_tls_url_normalization_and_connect_args(
    raw_url: str,
    expected_ssl_query: str,
    expect_ctx: bool,
    expect_hostname: bool | None,
) -> None:
    """Verifies `verify-full`/`verify-ca`, underscore normalization, and truthy TLS mappings."""
    normalized = normalize_database_url(raw_url)
    assert normalized.startswith("postgresql+asyncpg://")
    assert expected_ssl_query in normalized
    assert "channel_binding" not in normalized

    clean_url, args = build_asyncpg_connect_args(normalized)
    assert "ssl=" not in clean_url
    assert args["statement_cache_size"] == 0 and args["command_timeout"] == 30
    if expect_ctx:
        assert isinstance(args["ssl"], ssl.SSLContext)
        assert args["ssl"].verify_mode == ssl.CERT_REQUIRED
        assert args["ssl"].check_hostname is expect_hostname
    else:
        assert args["ssl"] == "require"


@pytest.mark.parametrize(
    "bad_url",
    [
        "postgresql://u:p@ep-dev.us-west-2.aws.neon.tech/neondb?sslmode=strict",
        "postgresql://u:p@ep-dev.us-west-2.aws.neon.tech/neondb?ssl=bogus",
        "postgresql://u:p@ep-dev.us-west-2.aws.neon.tech/neondb?ssl=false",
        "postgresql://u:p@ep-dev.us-west-2.aws.neon.tech/neondb?ssl=",
        "postgresql://u:p@ep-dev.us-west-2.aws.neon.tech/neondb?sslmode=",
    ],
)
def test_unrecognized_ssl_params_fail_closed(bad_url: str) -> None:
    """Verifies unknown or blank `ssl`/`sslmode` values raise `DatabaseConfigurationError`."""
    with pytest.raises(
        DatabaseConfigurationError, match="Unrecognized PostgreSQL ssl/sslmode"
    ):
        normalize_database_url(bad_url)
    with pytest.raises(
        DatabaseConfigurationError, match="Unrecognized PostgreSQL ssl/sslmode"
    ):
        build_asyncpg_connect_args(bad_url)


def test_engine_lock_reentrancy_prevents_self_deadlock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verifies `get_session_factory()` cannot self-deadlock after `reset_engine_cache()`."""
    monkeypatch.setenv("LOCAL_DEV_DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    db_mod.reset_engine_cache()

    def _worker() -> bool:
        with db_mod._engine_lock:
            factory = db_mod.get_session_factory()
            assert factory is not None
            # Resetting engine while holding _engine_lock and re-calling must remain re-entrant
            db_mod.reset_engine_cache()
            factory2 = db_mod.get_session_factory()
            assert factory2 is not None
            assert factory2 is not factory
        return True

    try:
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        future = executor.submit(_worker)
        try:
            assert future.result(timeout=2.0) is True
        except concurrent.futures.TimeoutError:
            pytest.fail("get_session_factory() deadlocked on _engine_lock")
        finally:
            executor.shutdown(wait=False)
    finally:
        db_mod.reset_engine_cache()


def test_missing_database_url_fails_loudly_and_lazy_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verifies missing DB URL raises `DatabaseConfigurationError` and `get_async_db` is removed."""
    assert not hasattr(db_mod, "get_async_db")
    for key in ("LOCAL_DEV_DATABASE_URL", "DATABASE_URL", "NEON_DATABASE_URL"):
        monkeypatch.delenv(key, raising=False)

    fake_st = ModuleType("streamlit")
    fake_st.secrets = {}  # type: ignore[attr-defined]
    with (
        patch.dict(sys.modules, {"streamlit": fake_st}),
        pytest.raises(DatabaseConfigurationError, match="LOCAL_DEV_DATABASE_URL"),
    ):
        db_mod._resolve_neon_database_url()

    db_mod.reset_engine_cache()
    assert db_mod.engine is None


def test_run_async_timeout_and_reentrancy_guard() -> None:
    """Verifies `run_async()` rejects re-entrant calls on `_bg_loop` and enforces bounded timeouts."""

    async def _reentrant() -> None:
        run_async(asyncio.sleep(0))

    with pytest.raises(RuntimeError, match="re-entrantly"):
        run_async(_reentrant(), timeout=2.0)

    with pytest.raises(TimeoutError, match="timed out"):
        run_async(asyncio.sleep(5.0), timeout=0.05)

    coro = asyncio.sleep(0)
    with pytest.raises(ValueError, match="positive"):
        run_async(coro, timeout=0.0)
    assert py_inspect.getcoroutinestate(coro) == py_inspect.CORO_CLOSED

    coro_neg = asyncio.sleep(0)
    with pytest.raises(ValueError, match="positive"):
        run_async(coro_neg, timeout=-1.5)
    assert py_inspect.getcoroutinestate(coro_neg) == py_inspect.CORO_CLOSED


@pytest.mark.asyncio
async def test_driver_pins_case_insensitive_unique_index_and_ascii_pin_validation(
    async_db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    """Verifies `uq_driver_pins_lower_name` rejects case variants, `set_driver_pin_if_unset` translates races, and PINs require ASCII digits."""
    # ASCII-only 4-6 digit validation
    assert validate_driver_pin_format("0482") == "0482"
    assert validate_driver_pin_format("940725") == "940725"
    for bad_pin in (
        "\u0661\u0662\u0663\u0664",
        "\u0967\u0968\u0969\u096a",
        "123",
        "1234567",
        "12a4",
    ):
        with pytest.raises(ValueError, match="4 to 6 digits"):
            validate_driver_pin_format(bad_pin)

    # ORM-level functional unique index rejects case-variant duplicates directly
    async_db_session.add_all(
        [
            DriverProfileORM(name="Alex", shift_type="Morning", status="Active"),
            DriverPinORM(
                driver_name="Alex", pin_hash="scrypt$h1", pin_salt="s1", pin_version=1
            ),
        ]
    )
    await async_db_session.commit()
    async_db_session.add(
        DriverPinORM(
            driver_name="alex", pin_hash="scrypt$h2", pin_salt="s2", pin_version=1
        )
    )
    with pytest.raises(IntegrityError):
        await async_db_session.commit()
    await async_db_session.rollback()

    # Service-level call rejects case-variant duplicate cleanly
    with pytest.raises(DriverPinAlreadySetError):
        await set_driver_pin_if_unset("ALEX", "7391", session=async_db_session)

    # Simulated concurrent race: two connections insert case variants where the second hits IntegrityError
    race_db = tmp_path / "pin_race.db"
    race_engine = create_async_engine(f"sqlite+aiosqlite:///{race_db.as_posix()}")
    try:
        async with race_engine.begin() as conn:
            await conn.run_sync(db_mod.Base.metadata.create_all)

        async with AsyncSession(race_engine, expire_on_commit=False) as s1:
            s1.add(
                DriverProfileORM(name="Jordan", shift_type="Morning", status="Active")
            )
            await s1.flush()
            await set_driver_pin_if_unset("Jordan", "4829", session=s1)
            await s1.commit()

        # Bypass initial SELECT check to prove DB IntegrityError translates to DriverPinAlreadySetError
        async with AsyncSession(race_engine, expire_on_commit=False) as s2:
            real_execute = s2.execute

            async def _miss_first_select(
                statement: Any, *args: Any, **kwargs: Any
            ) -> Any:
                if "SELECT" in str(statement).upper() and "driver_pins" in str(
                    statement
                ):

                    class _EmptyScalars:
                        def first(self) -> None:
                            return None

                    class _EmptyResult:
                        def scalars(self) -> _EmptyScalars:
                            return _EmptyScalars()

                    return _EmptyResult()
                return await real_execute(statement, *args, **kwargs)

            with (
                patch.object(s2, "execute", side_effect=_miss_first_select),
                pytest.raises(DriverPinAlreadySetError),
            ):
                await set_driver_pin_if_unset("jordan", "6174", session=s2)
    finally:
        await race_engine.dispose()


def test_thread_isolated_session_state_hides_owner_keys_on_bg_loop_and_to_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verifies `ThreadAwareSessionState` gives `_bg_loop` and `asyncio.to_thread` empty session state."""
    state = install_thread_isolated_session_state(
        monkeypatch,
        {
            "authenticated_manager_email": "lead@example.com",
            "custom_driver_emails": {"Alex": "a@b.co"},
        },
    )
    assert st.session_state["authenticated_manager_email"] == "lead@example.com"

    async def _probe_worker_threads() -> tuple[Any, Any]:
        bg_seen = st.session_state.get("authenticated_manager_email")
        st.session_state["bg_leaked_write"] = "should-not-touch-owner"
        to_thread_seen = await asyncio.to_thread(
            lambda: st.session_state.get("custom_driver_emails")
        )
        return bg_seen, to_thread_seen

    bg_seen, to_thread_seen = run_async(_probe_worker_threads(), timeout=5.0)
    assert bg_seen is None
    assert to_thread_seen is None
    assert "bg_leaked_write" not in state
    assert state["authenticated_manager_email"] == "lead@example.com"
    assert len(state.foreign_reads) >= 2
    assert any(key == "bg_leaked_write" for _, key in state.foreign_writes)


@pytest.mark.parametrize(
    ("bad_url", "match"),
    [
        (
            "postgresql+asyncpg://u:p@ep-dev-pooler.us-west-2.aws.neon.tech/neondb?ssl=verify-full",
            "-pooler",
        ),
        (
            "postgresql+asyncpg://u:p@<ep-dev-host>.us-west-2.aws.neon.tech/neondb?ssl=verify-full",
            "placeholder",
        ),
        (
            "postgresql+asyncpg://u:p@ep-your-dev-branch.us-west-2.aws.neon.tech/neondb?ssl=verify-full",
            "placeholder",
        ),
    ],
)
def test_alembic_env_rejects_disallowed_hosts(bad_url: str, match: str) -> None:
    """Verifies `alembic/env.py` refuses `-pooler` endpoints and template placeholder hosts."""
    with pytest.raises(RuntimeError, match=match):
        command.upgrade(_make_alembic_config(bad_url), "head")


def test_alembic_env_does_not_mutate_os_environ_from_dotenv(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verifies executing `alembic/env.py` reads `.env` via `dotenv_values()` without mutating `os.environ`."""
    for key in (
        "ALEMBIC_DATABASE_URL",
        "LOCAL_DEV_DATABASE_URL",
        "DATABASE_URL",
        "NEON_DATABASE_URL",
        "ALEMBIC_ENV_TEST_SENTINEL",
    ):
        monkeypatch.delenv(key, raising=False)
    before_env = dict(os.environ)

    orig_is_file = Path.is_file

    def _fake_is_file(self: Path) -> bool:
        if self == REPO_ROOT / ".env":
            return True
        return orig_is_file(self)

    monkeypatch.setattr(Path, "is_file", _fake_is_file)
    monkeypatch.setattr(
        "dotenv.dotenv_values",
        lambda _path: {
            "LOCAL_DEV_DATABASE_URL": (
                "postgresql://u:p@ep-from-dotenv.us-west-2.aws.neon.tech/neondb?sslmode=verify-full"
            ),
            "ALEMBIC_ENV_TEST_SENTINEL": "must-not-leak",
        },
    )

    cfg = _make_alembic_config("")
    command.upgrade(cfg, "head", sql=True)
    sql_out = capsys.readouterr().out

    assert "CREATE UNIQUE INDEX uq_driver_pins_lower_name" in sql_out
    assert "LOCAL_DEV_DATABASE_URL" not in os.environ
    assert "ALEMBIC_ENV_TEST_SENTINEL" not in os.environ
    assert dict(os.environ) == before_env


def test_alembic_offline_sql_emits_postgres_expand_ddl(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verifies offline SQL rendering emits 0001 + 0002 + 0003 DDL including timeouts and FK drop."""
    cfg = _make_alembic_config(
        "postgresql://u:p@ep-dev-direct.us-west-2.aws.neon.tech/neondb?sslmode=verify-full"
    )
    command.upgrade(cfg, "head", sql=True)
    sql_out = capsys.readouterr().out
    for expected in (
        "ALTER TABLE assignment_records ALTER COLUMN shift TYPE VARCHAR(32)",
        "ALTER TABLE historical_grid_cells ALTER COLUMN shift TYPE VARCHAR(32)",
        "ALTER TABLE historical_grid_cells ALTER COLUMN assigned_value TYPE VARCHAR(128)",
        "CREATE TABLE app_security_settings",
        "CREATE TABLE driver_pins",
        "CREATE TABLE email_dispatch_logs",
        "NOT VALID",
        "VALIDATE CONSTRAINT ck_swap_requests_request_kind",
        "SET lock_timeout = '5s'",
        "SET statement_timeout = '30s'",
        "CREATE UNIQUE INDEX uq_driver_pins_lower_name ON driver_pins (lower(driver_name))",
        "pg_constraint",
        "DROP CONSTRAINT IF EXISTS",
        "0003_drop_assignment_driver_fk",
        "CREATE TABLE ranking_policy_configs",
        "CREATE TABLE ranking_metric_definitions",
        "CREATE TABLE driver_ranking_values",
        "CREATE TABLE driver_rank_overrides",
        "CREATE UNIQUE INDEX uq_driver_rank_overrides_lower_name ON driver_rank_overrides (lower(driver_name))",
        _REV_0004,
    ):
        assert expected in sql_out


def test_alembic_0004_offline_postgres_upgrade_and_downgrade_sql(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verifies Alembic `0004` offline PostgreSQL SQL emits timeouts, backfill, NOT VALID + VALIDATE, 4 ranking tables (zero driver_profiles FK), lower index, and PG-safe boolean parity."""
    cfg = _make_alembic_config(
        "postgresql://u:p@ep-dev-direct.us-west-2.aws.neon.tech/neondb?sslmode=verify-full"
    )
    command.upgrade(cfg, f"{_REV_0003}:{_REV_0004}", sql=True)
    upgrade_sql = capsys.readouterr().out
    for expected in (
        "SET lock_timeout = '5s'",
        "SET statement_timeout = '30s'",
        "ALTER TABLE driver_profiles ADD COLUMN hard_min_wkly INTEGER DEFAULT 2 NOT NULL",
        "UPDATE driver_profiles",
        "hard_min_wkly",
        "ADD CONSTRAINT ck_driver_profiles_hard_min_wkly",
        "VALIDATE CONSTRAINT ck_driver_profiles_hard_min_wkly",
        "ADD COLUMN use_rank_priority_mode BOOLEAN DEFAULT true NOT NULL",
        "ADD COLUMN weight_tier2_soft_max_excess INTEGER DEFAULT 180000 NOT NULL",
        "ADD COLUMN weight_hard_floor_shortfall INTEGER DEFAULT 80000 NOT NULL",
        "ADD COLUMN weight_soft_min_shortfall INTEGER DEFAULT 35000 NOT NULL",
        "ADD COLUMN weight_rank_priority_bonus INTEGER DEFAULT 4000 NOT NULL",
        "VALIDATE CONSTRAINT ck_solver_configs_tier2_soft_max_non_neg",
        "VALIDATE CONSTRAINT ck_solver_configs_hard_floor_non_neg",
        "VALIDATE CONSTRAINT ck_solver_configs_soft_min_non_neg",
        "VALIDATE CONSTRAINT ck_solver_configs_rank_priority_non_neg",
        "ADD COLUMN is_excused BOOLEAN DEFAULT false NOT NULL",
        "ADD COLUMN incident_category VARCHAR(32) DEFAULT 'unexcused_callout' NOT NULL",
        "is_excused = false AND incident_category = 'unexcused_callout'",
        "is_excused = true AND incident_category IN ('excused_sick', 'excused_pto', 'excused_other')",
        "VALIDATE CONSTRAINT ck_call_out_records_excused_category_parity",
        "ADD COLUMN incident_category VARCHAR(32) DEFAULT 'unexcused_tardy' NOT NULL",
        "is_excused = false AND incident_category = 'unexcused_tardy'",
        "is_excused = true AND incident_category = 'excused_tardy'",
        "VALIDATE CONSTRAINT ck_tardiness_records_excused_category_parity",
        "NOT VALID",
        "CREATE TABLE ranking_policy_configs",
        "CREATE TABLE ranking_metric_definitions",
        "CREATE TABLE driver_ranking_values",
        "CREATE TABLE driver_rank_overrides",
        "FOREIGN KEY(metric_key) REFERENCES ranking_metric_definitions (metric_key) ON DELETE CASCADE",
        "CREATE UNIQUE INDEX uq_driver_rank_overrides_lower_name ON driver_rank_overrides (lower(driver_name))",
        "ix_ranking_metric_defs_order",
        "ix_driver_ranking_values_driver_name",
        "ix_driver_ranking_values_metric_key",
    ):
        assert expected in upgrade_sql

    # Deltas-only & zero cascading FK to driver_profiles
    assert "REFERENCES driver_profiles" not in upgrade_sql
    assert "CREATE TABLE driver_profiles" not in upgrade_sql
    assert "CREATE TABLE solver_configs" not in upgrade_sql

    # Verify hard_min_wkly backfill runs BEFORE validating ck_driver_profiles_hard_min_wkly
    assert upgrade_sql.index("UPDATE driver_profiles") < upgrade_sql.index(
        "ADD CONSTRAINT ck_driver_profiles_hard_min_wkly"
    )

    command.downgrade(cfg, f"{_REV_0004}:{_REV_0003}", sql=True)
    downgrade_sql = capsys.readouterr().out
    for expected in (
        "SET lock_timeout = '5s'",
        "SET statement_timeout = '30s'",
        "DROP INDEX uq_driver_rank_overrides_lower_name",
        "DROP TABLE driver_rank_overrides",
        "DROP TABLE driver_ranking_values",
        "DROP TABLE ranking_metric_definitions",
        "DROP TABLE ranking_policy_configs",
        "DROP CONSTRAINT ck_tardiness_records_excused_category_parity",
        "DROP CONSTRAINT ck_call_out_records_excused_category_parity",
        "DROP CONSTRAINT ck_solver_configs_rank_priority_non_neg",
        "DROP CONSTRAINT ck_driver_profiles_hard_min_wkly",
        "DROP COLUMN hard_min_wkly",
    ):
        assert expected in downgrade_sql


def test_alembic_0003_offline_postgres_upgrade_and_downgrade_sql(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verifies Alembic `0003` offline PostgreSQL SQL emits timeouts, schema-scoped FK drop, and NOT VALID restore."""
    cfg = _make_alembic_config(
        "postgresql://u:p@ep-dev-direct.us-west-2.aws.neon.tech/neondb?sslmode=verify-full"
    )
    command.upgrade(
        cfg, "0002_driver_pins_lower_unique:0003_drop_assignment_driver_fk", sql=True
    )
    upgrade_sql = capsys.readouterr().out
    for expected in (
        "SET lock_timeout = '5s'",
        "SET statement_timeout = '30s'",
        "current_schema()",
        "to_regclass",
        "a.attname = 'driver'",
        "DROP CONSTRAINT IF EXISTS",
    ):
        assert expected in upgrade_sql

    command.downgrade(
        cfg, "0003_drop_assignment_driver_fk:0002_driver_pins_lower_unique", sql=True
    )
    downgrade_sql = capsys.readouterr().out
    for expected in (
        "SET lock_timeout = '5s'",
        "SET statement_timeout = '30s'",
        "fk_assignment_records_driver",
        "NOT VALID",
        "VALIDATE CONSTRAINT",
    ):
        assert expected in downgrade_sql


def _sqlite_assignment_fks(sync_url: str) -> list[dict[str, Any]]:
    """Returns reflected SQLite foreign key descriptors for `assignment_records`."""
    eng = create_engine(sync_url)
    try:
        return list(inspect(eng).get_foreign_keys("assignment_records"))
    finally:
        eng.dispose()


def _create_sqlite_engine_with_fk_enforcement(sync_url: str) -> Any:
    """Creates a sync SQLite engine with `PRAGMA foreign_keys=ON` on every connection."""
    eng = create_engine(sync_url)

    @event.listens_for(eng, "connect")
    def _enable_fk(dbapi_connection: Any, _connection_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    return eng


def test_alembic_upgrade_downgrade_upgrade_round_trip_and_row_preservation_sqlite(
    tmp_path: Path,
) -> None:
    """Verifies Alembic `0001` + `0002` + `0003` + `0004` upgrade, downgrade, row preservation, indexes, and FK drop."""
    db_file = tmp_path / "alembic_roundtrip.db"
    sync_url = f"sqlite:///{db_file.as_posix()}"
    cfg = _make_alembic_config(f"sqlite+aiosqlite:///{db_file.as_posix()}")

    # 1. Upgrade to head (0005) and verify expanded schema, ranking + performance tables, functional unique index, and dropped driver FK
    command.upgrade(cfg, "head")
    tables, cols = _sqlite_schema_snapshot(sync_url)
    assert (
        _NEW_TABLES
        | _RANKING_TABLES
        | _PERFORMANCE_TABLES
        | {
            "assignment_records",
            "historical_grid_cells",
            "swap_requests",
            "alembic_version",
        }
    ).issubset(tables)
    assert cols["assignment_records"]["shift"]["type"].length == 32
    assert cols["historical_grid_cells"]["shift"]["type"].length == 32
    assert cols["historical_grid_cells"]["assigned_value"]["type"].length == 128
    assert all(
        cols["swap_requests"][c]["nullable"] is True for c in _STRUCTURED_SWAP_COLS
    )

    fks_at_head = _sqlite_assignment_fks(sync_url)
    assert not any(fk["referred_table"] == "driver_profiles" for fk in fks_at_head)
    assert any(fk["referred_table"] == "vehicle_specs" for fk in fks_at_head)

    def _sqlite_driver_pin_indexes(engine: Any) -> set[str]:
        with engine.connect() as conn:
            rows = (
                conn.execute(
                    text(
                        "SELECT name FROM sqlite_master "
                        "WHERE type = 'index' AND tbl_name = 'driver_pins'"
                    )
                )
                .scalars()
                .all()
            )
        return {str(name) for name in rows}

    eng = create_engine(sync_url)
    try:
        assert "uq_driver_pins_lower_name" in _sqlite_driver_pin_indexes(eng)
        with eng.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO driver_pins (driver_name, pin_hash, pin_salt, pin_version) "
                    "VALUES ('Alex', 'scrypt$a', 's1', 1)"
                )
            )
        with pytest.raises(IntegrityError), eng.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO driver_pins (driver_name, pin_hash, pin_salt, pin_version) "
                    "VALUES ('alex', 'scrypt$b', 's2', 1)"
                )
            )
    finally:
        eng.dispose()

    # 2a. Downgrade -1 reverses 0005 only (drops 12 performance tables, preserves 0004 ranking tables and driver_pins)
    command.downgrade(cfg, "-1")
    tables_0004, _ = _sqlite_schema_snapshot(sync_url)
    assert _PERFORMANCE_TABLES.isdisjoint(tables_0004)
    assert _RANKING_TABLES.issubset(tables_0004)

    # 2b. Downgrade -1 reverses 0004 only (drops 4 ranking tables, preserves 0003 FK drop and driver_pins)
    command.downgrade(cfg, "-1")
    tables_0003, _ = _sqlite_schema_snapshot(sync_url)
    assert _RANKING_TABLES.isdisjoint(tables_0003)
    assert not any(
        fk["referred_table"] == "driver_profiles"
        for fk in _sqlite_assignment_fks(sync_url)
    )

    # 3. Downgrade -1 reverses 0003 only (restores driver FK, keeps 0002 index and driver_pins)
    command.downgrade(cfg, "-1")
    fks_at_0002 = _sqlite_assignment_fks(sync_url)
    assert any(
        fk["referred_table"] == "driver_profiles"
        and fk["constrained_columns"] == ["driver"]
        for fk in fks_at_0002
    )
    assert any(fk["referred_table"] == "vehicle_specs" for fk in fks_at_0002)

    # 4. Downgrade -1 reverses 0002 only (drops uq_driver_pins_lower_name, preserves driver_pins)
    command.downgrade(cfg, "-1")
    eng = create_engine(sync_url)
    try:
        assert "uq_driver_pins_lower_name" not in _sqlite_driver_pin_indexes(eng)
        with eng.connect() as conn:
            assert (
                conn.execute(text("SELECT driver_name FROM driver_pins")).scalar_one()
                == "Alex"
            )
    finally:
        eng.dispose()

    # 5. Downgrade -1 again reverses 0001 cleanly without dropping legacy tables
    command.downgrade(cfg, "-1")
    tables, cols = _sqlite_schema_snapshot(sync_url)
    assert _NEW_TABLES.isdisjoint(tables)
    assert cols["assignment_records"]["shift"]["type"].length == 16
    assert cols["historical_grid_cells"]["shift"]["type"].length == 16
    assert cols["historical_grid_cells"]["assigned_value"]["type"].length == 64
    assert all(c not in cols["swap_requests"] for c in _STRUCTURED_SWAP_COLS)

    # 6. Seed legacy pre-0001 rows, re-upgrade to head (0004), and confirm data, index, FK drop, and ranking tables survive
    eng = create_engine(sync_url)
    try:
        with eng.begin() as conn:
            conn.execute(
                text("INSERT INTO vehicle_specs VALUES ('102', 'Active', 2, 0)")
            )
            conn.execute(
                text(
                    "INSERT INTO driver_profiles VALUES "
                    "('Alex','Morning','Active',7,3,5,8,4,4,0,0,5,0,8,16,'',0)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO assignment_records "
                    "(day_idx, week_num, day_label, calendar_date, vehicle, shift, driver) "
                    "VALUES (0, 1, 'Sun 10/25', '2026-10-25', '102', 'Morning', 'Alex')"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO swap_requests "
                    "(id, submitted_at, week_of, driver1, driver2, driver1_day, driver1_shift, "
                    "driver1_vehicle, driver2_day, driver2_shift, driver2_vehicle, "
                    "open_shift_request_mode, notes, status) VALUES "
                    "('legacy-1','2026-10-25','2026-10-25','Alex','Jordan','Sun 10/25','Morning',"
                    "'102','Mon 10/26','Morning','732','swap','legacy row','Pending')"
                )
            )
    finally:
        eng.dispose()

    command.upgrade(cfg, "head")
    tables, cols = _sqlite_schema_snapshot(sync_url)
    assert (_NEW_TABLES | _RANKING_TABLES | _PERFORMANCE_TABLES).issubset(
        tables
    ) and cols["assignment_records"]["shift"]["type"].length == 32
    fks_reupgraded = _sqlite_assignment_fks(sync_url)
    assert not any(fk["referred_table"] == "driver_profiles" for fk in fks_reupgraded)
    assert any(fk["referred_table"] == "vehicle_specs" for fk in fks_reupgraded)
    eng = create_engine(sync_url)
    try:
        assert "uq_driver_pins_lower_name" in _sqlite_driver_pin_indexes(eng)
        with eng.connect() as conn:
            assert conn.execute(
                text("SELECT shift, driver FROM assignment_records")
            ).one() == ("Morning", "Alex")
            assert conn.execute(
                text("SELECT id, request_kind, notes FROM swap_requests")
            ).one() == ("legacy-1", None, "legacy row")
    finally:
        eng.dispose()


def test_alembic_0003_drops_named_and_unnamed_driver_fk_and_is_idempotent_sqlite(
    tmp_path: Path,
) -> None:
    """
    Verifies Alembic `0003`:
    1. Drops named `fk_assignment_records_driver` from `0002` while preserving `vehicle` FK,
       unique constraint, and index; permits FK-free driver inserts and driver deletion under `PRAGMA foreign_keys=ON`.
    2. Drops legacy unnamed `assignment_records.driver -> driver_profiles.name` FKs cleanly.
    3. Acts as a safe no-op when the driver FK was already dropped before `0003`.
    4. Cleanly restores the FK on `downgrade -1` and re-drops it on `upgrade head`.
    """
    # --- Case 1: Named FK from 0001 -> 0002 ---
    named_db = tmp_path / "named_fk.db"
    named_sync = f"sqlite:///{named_db.as_posix()}"
    named_cfg = _make_alembic_config(f"sqlite+aiosqlite:///{named_db.as_posix()}")

    command.upgrade(named_cfg, "0002_driver_pins_lower_unique")
    assert any(
        fk["referred_table"] == "driver_profiles"
        and fk["name"] == "fk_assignment_records_driver"
        for fk in _sqlite_assignment_fks(named_sync)
    )

    eng = _create_sqlite_engine_with_fk_enforcement(named_sync)
    try:
        with eng.begin() as conn:
            conn.execute(
                text("INSERT INTO vehicle_specs VALUES ('102', 'Active', 2, 0)")
            )
            conn.execute(
                text(
                    "INSERT INTO driver_profiles VALUES "
                    "('Alex','Morning','Active',7,3,5,8,4,4,0,0,5,0,8,16,'',0)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO assignment_records "
                    "(day_idx, week_num, day_label, calendar_date, vehicle, shift, driver) "
                    "VALUES (0, 1, 'Sun 10/25', '2026-10-25', '102', 'Morning', 'Alex')"
                )
            )
        # Before 0003, orphan driver insert is rejected by the driver FK
        with pytest.raises(IntegrityError), eng.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO assignment_records "
                    "(day_idx, week_num, day_label, calendar_date, vehicle, shift, driver) "
                    "VALUES (1, 1, 'Mon 10/26', '2026-10-26', '102', 'Morning', 'Former Driver')"
                )
            )
    finally:
        eng.dispose()

    # Upgrade to 0003
    command.upgrade(named_cfg, _REV_0003)
    fks_after = _sqlite_assignment_fks(named_sync)
    assert not any(fk["referred_table"] == "driver_profiles" for fk in fks_after)
    assert any(fk["referred_table"] == "vehicle_specs" for fk in fks_after)

    eng = _create_sqlite_engine_with_fk_enforcement(named_sync)
    try:
        insp = inspect(eng)
        idx_names = {idx["name"] for idx in insp.get_indexes("assignment_records")}
        uq_names = {
            uq["name"] for uq in insp.get_unique_constraints("assignment_records")
        }
        assert "ix_assignment_records_driver_day" in idx_names
        assert "uq_assignment_day_vehicle_shift" in uq_names

        # After 0003, FK-free driver insert succeeds AND deleting Alex preserves Alex's shift
        with eng.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO assignment_records "
                    "(day_idx, week_num, day_label, calendar_date, vehicle, shift, driver) "
                    "VALUES (1, 1, 'Mon 10/26', '2026-10-26', '102', 'Morning', 'Former Driver')"
                )
            )
            conn.execute(text("DELETE FROM driver_profiles WHERE name = 'Alex'"))

        with eng.connect() as conn:
            rows = conn.execute(
                text("SELECT day_idx, driver FROM assignment_records ORDER BY day_idx")
            ).all()
        assert rows == [(0, "Alex"), (1, "Former Driver")]

        # Vehicle FK is still enforced under PRAGMA foreign_keys=ON
        with pytest.raises(IntegrityError), eng.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO assignment_records "
                    "(day_idx, week_num, day_label, calendar_date, vehicle, shift, driver) "
                    "VALUES (2, 1, 'Tue 10/27', '2026-10-27', '999', 'Morning', 'Former Driver')"
                )
            )

        # Clean up orphan rows so downgrade -1 can cleanly restore the driver FK
        with eng.begin() as conn:
            conn.execute(text("DELETE FROM assignment_records"))
            conn.execute(
                text(
                    "INSERT INTO driver_profiles VALUES "
                    "('Alex','Morning','Active',7,3,5,8,4,4,0,0,5,0,8,16,'',0)"
                )
            )
    finally:
        eng.dispose()

    # Downgrade -1 restores driver FK and re-enforces orphan rejection; re-upgrade drops it again
    command.downgrade(named_cfg, "-1")
    assert any(
        fk["referred_table"] == "driver_profiles"
        and fk["name"] == "fk_assignment_records_driver"
        for fk in _sqlite_assignment_fks(named_sync)
    )
    eng = _create_sqlite_engine_with_fk_enforcement(named_sync)
    try:
        with pytest.raises(IntegrityError), eng.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO assignment_records "
                    "(day_idx, week_num, day_label, calendar_date, vehicle, shift, driver) "
                    "VALUES (3, 1, 'Wed 10/28', '2026-10-28', '102', 'Morning', 'Ghost Driver')"
                )
            )
    finally:
        eng.dispose()

    command.upgrade(named_cfg, _REV_0003)
    assert not any(
        fk["referred_table"] == "driver_profiles"
        for fk in _sqlite_assignment_fks(named_sync)
    )

    # --- Case 2: Legacy unnamed FK (pre-Alembic Base.metadata.create_all) ---
    unnamed_db = tmp_path / "unnamed_fk.db"
    unnamed_sync = f"sqlite:///{unnamed_db.as_posix()}"
    unnamed_cfg = _make_alembic_config(f"sqlite+aiosqlite:///{unnamed_db.as_posix()}")

    eng = create_engine(unnamed_sync)
    try:
        with eng.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE vehicle_specs ("
                    "vehicle_id VARCHAR(16) NOT NULL PRIMARY KEY, "
                    "status VARCHAR(16) NOT NULL, "
                    "shifts_per_day INTEGER NOT NULL, "
                    "display_order INTEGER NOT NULL)"
                )
            )
            conn.execute(
                text(
                    "CREATE TABLE driver_profiles ("
                    "name VARCHAR(64) NOT NULL PRIMARY KEY)"
                )
            )
            conn.execute(
                text(
                    "CREATE TABLE assignment_records ("
                    "id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, "
                    "day_idx INTEGER NOT NULL, "
                    "week_num INTEGER NOT NULL, "
                    "day_label VARCHAR(32) NOT NULL, "
                    "calendar_date VARCHAR(16) NOT NULL, "
                    "vehicle VARCHAR(16) NOT NULL REFERENCES vehicle_specs (vehicle_id) ON DELETE CASCADE, "
                    "shift VARCHAR(32) NOT NULL, "
                    "driver VARCHAR(64) NOT NULL REFERENCES driver_profiles (name) ON DELETE CASCADE, "
                    "CONSTRAINT uq_assignment_day_vehicle_shift UNIQUE (day_idx, vehicle, shift))"
                )
            )
            conn.execute(
                text(
                    "CREATE INDEX ix_assignment_records_driver_day ON assignment_records (driver, day_idx)"
                )
            )
            conn.execute(
                text("INSERT INTO vehicle_specs VALUES ('102', 'Active', 2, 0)")
            )
            conn.execute(text("INSERT INTO driver_profiles VALUES ('Alex')"))
            conn.execute(
                text(
                    "INSERT INTO assignment_records "
                    "(day_idx, week_num, day_label, calendar_date, vehicle, shift, driver) "
                    "VALUES (0, 1, 'Sun 10/25', '2026-10-25', '102', 'Morning', 'Alex')"
                )
            )
    finally:
        eng.dispose()

    unnamed_fks_before = _sqlite_assignment_fks(unnamed_sync)
    assert any(
        fk["referred_table"] == "driver_profiles" and fk["name"] is None
        for fk in unnamed_fks_before
    )

    command.stamp(unnamed_cfg, "0002_driver_pins_lower_unique")
    command.upgrade(unnamed_cfg, _REV_0003)

    unnamed_fks_after = _sqlite_assignment_fks(unnamed_sync)
    assert not any(
        fk["referred_table"] == "driver_profiles" for fk in unnamed_fks_after
    )
    assert any(fk["referred_table"] == "vehicle_specs" for fk in unnamed_fks_after)
    eng = create_engine(unnamed_sync)
    try:
        with eng.connect() as conn:
            assert (
                conn.execute(text("SELECT driver FROM assignment_records")).scalar_one()
                == "Alex"
            )
            assert (
                conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar_one()
                == "0003_drop_assignment_driver_fk"
            )
    finally:
        eng.dispose()

    # --- Case 3: Idempotent no-op when driver FK is already absent ---
    noop_db = tmp_path / "already_dropped_fk.db"
    noop_sync = f"sqlite:///{noop_db.as_posix()}"
    noop_cfg = _make_alembic_config(f"sqlite+aiosqlite:///{noop_db.as_posix()}")

    eng = create_engine(noop_sync)
    try:
        db_mod.Base.metadata.create_all(eng)
    finally:
        eng.dispose()

    assert not any(
        fk["referred_table"] == "driver_profiles"
        for fk in _sqlite_assignment_fks(noop_sync)
    )
    command.stamp(noop_cfg, "0002_driver_pins_lower_unique")
    command.upgrade(noop_cfg, _REV_0003)
    assert not any(
        fk["referred_table"] == "driver_profiles"
        for fk in _sqlite_assignment_fks(noop_sync)
    )
    eng = create_engine(noop_sync)
    try:
        with eng.connect() as conn:
            assert (
                conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar_one()
                == "0003_drop_assignment_driver_fk"
            )
    finally:
        eng.dispose()


@pytest.mark.asyncio
async def test_orm_assignment_record_driver_fk_removed_and_init_db_zero_runtime_ddl(
    async_db_session: AsyncSession,
) -> None:
    """
    Verifies `AssignmentRecordORM.driver` has no FK to `driver_profiles.name`, supports
    FK-free inserts and driver deletion preservation under `PRAGMA foreign_keys=ON`,
    and `init_db()` runs zero runtime DDL (no `_drop_legacy_assignment_driver_fk`).
    """
    fk_targets = {
        fk.target_fullname for fk in AssignmentRecordORM.__table__.foreign_keys
    }
    assert "vehicle_specs.vehicle_id" in fk_targets
    assert "driver_profiles.name" not in fk_targets
    assert not hasattr(db_mod, "_drop_legacy_assignment_driver_fk")

    # 1. Insert assignment for a driver absent from driver_profiles + verify delete preservation
    async_db_session.add_all(
        [
            VehicleSpecORM(
                vehicle_id="102", status="Active", shifts_per_day=2, display_order=0
            ),
            DriverProfileORM(
                name="Active Driver", shift_type="Morning", status="Active"
            ),
        ]
    )
    await async_db_session.flush()
    async_db_session.add_all(
        [
            AssignmentRecordORM(
                day_idx=0,
                week_num=1,
                day_label="Sun 10/25",
                calendar_date="2026-10-25",
                vehicle="102",
                shift="Morning",
                driver="Departed Driver",
            ),
            AssignmentRecordORM(
                day_idx=1,
                week_num=1,
                day_label="Mon 10/26",
                calendar_date="2026-10-26",
                vehicle="102",
                shift="Morning",
                driver="Active Driver",
            ),
        ]
    )
    await async_db_session.commit()

    await async_db_session.execute(
        delete(DriverProfileORM).where(DriverProfileORM.name == "Active Driver")
    )
    await async_db_session.commit()

    remaining = (
        (
            await async_db_session.execute(
                select(AssignmentRecordORM.driver).order_by(AssignmentRecordORM.day_idx)
            )
        )
        .scalars()
        .all()
    )
    assert list(remaining) == ["Departed Driver", "Active Driver"]

    # 2. init_db() must only run Base.metadata.create_all and execute zero runtime DDL on PostgreSQL
    mock_conn = MagicMock()
    mock_conn.dialect.name = "postgresql"
    mock_conn.run_sync = AsyncMock()
    mock_conn.execute = AsyncMock()
    mock_ctx = MagicMock()
    mock_ctx.__aenter__ = AsyncMock(return_value=mock_conn)
    mock_ctx.__aexit__ = AsyncMock(return_value=None)
    fake_pg_engine = MagicMock()
    fake_pg_engine.begin.return_value = mock_ctx

    await db_mod.init_db(target_engine=fake_pg_engine)
    mock_conn.run_sync.assert_awaited_once_with(db_mod.Base.metadata.create_all)
    mock_conn.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_alembic_0002_round_trip_against_neon_dev_ephemeral_schema() -> None:
    """Opt-in Neon PostgreSQL test verifying Alembic `0002` upgrade/downgrade/upgrade inside an ephemeral schema."""
    if os.getenv("RUN_NEON_INTEGRATION_TESTS", "").strip().lower() not in (
        "1",
        "true",
        "yes",
    ):
        pytest.skip(
            "Set RUN_NEON_INTEGRATION_TESTS=1 and LOCAL_DEV_DATABASE_URL to run Neon migration tests."
        )

    raw_url = os.getenv("LOCAL_DEV_DATABASE_URL", "").strip()
    if not raw_url:
        env_path = REPO_ROOT / ".env"
        if env_path.is_file():
            raw_url = str(
                dotenv_values(env_path).get("LOCAL_DEV_DATABASE_URL") or ""
            ).strip()
    if not raw_url:
        pytest.skip("LOCAL_DEV_DATABASE_URL is not set.")

    normalized_url = normalize_database_url(raw_url)
    hostname = (urlsplit(normalized_url).hostname or "").strip().lower()
    if not hostname or any(
        tok in hostname for tok in ("<", ">", "ep-example", "ep-your-dev-branch")
    ):
        pytest.fail("LOCAL_DEV_DATABASE_URL points to a placeholder host.")
    if "-pooler" in hostname:
        pytest.fail(
            "LOCAL_DEV_DATABASE_URL must target a direct (non-'-pooler') Neon endpoint."
        )

    schema_name = f"neon_mig_{uuid.uuid4().hex[:12]}"
    assert _EPHEMERAL_SCHEMA_RE.fullmatch(schema_name)

    clean_url, connect_args = build_asyncpg_connect_args(normalized_url)
    admin_engine = create_async_engine(
        clean_url, poolclass=NullPool, connect_args=connect_args
    )
    async with admin_engine.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema_name}"'))

    schema_engine = create_async_engine(
        clean_url, poolclass=NullPool, connect_args=connect_args
    )

    @event.listens_for(schema_engine.sync_engine, "connect")
    def _bind_schema(dbapi_connection: Any, _connection_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute(f'SET search_path TO "{schema_name}"')
        cursor.close()

    async def _run_alembic(op_fn: Any) -> None:
        cfg = _make_alembic_config(normalized_url)
        async with schema_engine.connect() as conn:
            active_schema = (
                await conn.execute(text("SELECT current_schema()"))
            ).scalar_one()
            assert active_schema == schema_name, (
                f"Expected ephemeral schema {schema_name!r}, got {active_schema!r}"
            )
            await conn.execute(text("SET lock_timeout = '5s'"))
            await conn.execute(text("SET statement_timeout = '30s'"))
            await conn.commit()

            def _sync_migrate(sync_conn: Connection) -> None:
                cfg.attributes["connection"] = sync_conn
                op_fn(cfg)

            await conn.run_sync(_sync_migrate)
            if conn.in_transaction():
                await conn.commit()

    try:
        # 1. Upgrade to 0002 (0001 -> 0002) and verify functional unique index + collision rejection
        await _run_alembic(
            lambda cfg: command.upgrade(cfg, "0002_driver_pins_lower_unique")
        )
        async with schema_engine.connect() as conn:
            rev = (
                await conn.execute(text("SELECT version_num FROM alembic_version"))
            ).scalar_one()
            assert rev == "0002_driver_pins_lower_unique"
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

        async with schema_engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO driver_pins (driver_name, pin_hash, pin_salt, pin_version) "
                    "VALUES ('Alex', 'scrypt$pg1', 'salt1', 1)"
                )
            )
        with pytest.raises(IntegrityError):
            async with schema_engine.begin() as conn:
                await conn.execute(
                    text(
                        "INSERT INTO driver_pins (driver_name, pin_hash, pin_salt, pin_version) "
                        "VALUES ('alex', 'scrypt$pg2', 'salt2', 1)"
                    )
                )

        # 2. Downgrade -1 (0002 -> 0001) drops uq_driver_pins_lower_name while keeping driver_pins row
        await _run_alembic(lambda cfg: command.downgrade(cfg, "-1"))
        async with schema_engine.connect() as conn:
            rev = (
                await conn.execute(text("SELECT version_num FROM alembic_version"))
            ).scalar_one()
            assert rev == "0001_neon_hardening_and_auth"
            idx_count = (
                await conn.execute(
                    text(
                        "SELECT COUNT(*) FROM pg_indexes "
                        "WHERE schemaname = :schema AND indexname = 'uq_driver_pins_lower_name'"
                    ),
                    {"schema": schema_name},
                )
            ).scalar_one()
            assert idx_count == 0
            existing_name = (
                await conn.execute(text("SELECT driver_name FROM driver_pins"))
            ).scalar_one()
            assert existing_name == "Alex"

        # 3. Re-upgrade to 0002 (0001 -> 0002) restores uq_driver_pins_lower_name
        await _run_alembic(
            lambda cfg: command.upgrade(cfg, "0002_driver_pins_lower_unique")
        )
        async with schema_engine.connect() as conn:
            rev = (
                await conn.execute(text("SELECT version_num FROM alembic_version"))
            ).scalar_one()
            assert rev == "0002_driver_pins_lower_unique"
            idx_count = (
                await conn.execute(
                    text(
                        "SELECT COUNT(*) FROM pg_indexes "
                        "WHERE schemaname = :schema AND indexname = 'uq_driver_pins_lower_name'"
                    ),
                    {"schema": schema_name},
                )
            ).scalar_one()
            assert idx_count == 1
    finally:
        await schema_engine.dispose()
        try:
            async with admin_engine.begin() as conn:
                await conn.execute(
                    text(f'DROP SCHEMA IF EXISTS "{schema_name}" CASCADE')
                )
        finally:
            await admin_engine.dispose()


def test_alembic_0004_upgrade_downgrade_upgrade_backfill_survival_and_metadata_parity_sqlite(
    tmp_path: Path,
) -> None:
    """
    Verifies Alembic `0004` on SQLite starting from `0003` with populated rows:
    1. Fill-In (`min_wkly=0`) and part-time (`min_wkly=1`) drivers backfill `hard_min_wkly <= min_wkly`.
    2. `solver_configs`, `call_out_records`, and `tardiness_records` receive defaults & parity checks.
    3. All 4 ranking tables exist with zero FK to `driver_profiles.name`, `uq_driver_rank_overrides_lower_name`
       rejects case-variant duplicates, and ranking rows survive `delete(DriverProfileORM)`.
    4. Migrated schema matches `Base.metadata` (tables, columns, nullability, FKs, indexes).
    5. `downgrade -1` cleanly reverts to `0003` preserving pre-existing rows, and `upgrade head`
       re-applies `0004` cleanly with backfill intact.
    """
    db_file = tmp_path / "alembic_0004_roundtrip.db"
    sync_url = f"sqlite:///{db_file.as_posix()}"
    async_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    cfg = _make_alembic_config(async_url)

    # 1. Start from 0003 and seed populated pre-0004 rows including Fill-In (min_wkly=0)
    command.upgrade(cfg, _REV_0003)
    eng = _create_sqlite_engine_with_fk_enforcement(sync_url)
    try:
        with eng.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO driver_profiles "
                    "(name, shift_type, status, avail_days_per_wk, min_wkly, max_wkly, target_2wk, "
                    "target_w1, target_w2, require_consecutive_days, min_weekend_days_off, "
                    "max_consecutive_days, priority_boost, previous_cycle_shifts, "
                    "last_30_days_shifts, custom_notes, roster_order) VALUES "
                    "('Alex', 'Morning', 'Active', 7, 3, 5, 8, 4, 4, 0, 0, 5, 0, 8, 16, '', 0), "
                    "('PartTime', 'Morning', 'Active', 3, 1, 2, 2, 1, 1, 0, 0, 5, 0, 2, 4, '', 1), "
                    "('FillInPat', 'Afternoon', 'Active', 7, 0, 2, 0, 0, 0, 0, 0, 5, 0, 0, 0, '', 2)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO solver_configs "
                    "(id, time_limit_seconds, num_search_workers, enforce_exact_weekly_targets, "
                    "strict_shift_type, freeze_before_day_idx, preserve_existing_schedule, "
                    "weight_2wk_variance, weight_weekly_split_variance, weight_priority_boost_bonus, "
                    "weight_30d_equity_bonus, weight_preferred_vehicle, weight_vehicle_consistency, "
                    "weight_consecutive_days, weight_reference_similarity, weight_day_work_change, "
                    "weight_unaffected_vehicle_change) VALUES "
                    "(1, 15.0, 4, 0, 1, 0, 1, 1200, 250, 600, 350, 12000, 400, 40, 10, 450, 1400)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO call_out_records "
                    "(week_of, day_idx, day_label, calendar_date, vehicle, shift, driver, "
                    "vacated_to_open, notes) VALUES "
                    "('2026-10-25', 0, 'Sun 10/25', '2026-10-25', '102', 'Morning', 'Alex', 0, 'legacy')"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO tardiness_records "
                    "(week_of, day_idx, day_label, calendar_date, vehicle, shift, driver, notes) VALUES "
                    "('2026-10-25', 1, 'Mon 10/26', '2026-10-26', '102', 'Morning', 'Alex', 'late 10m')"
                )
            )
    finally:
        eng.dispose()

    # 2. Upgrade 0003 -> 0004 (pinned historical revision)
    command.upgrade(cfg, _REV_0004)

    eng = _create_sqlite_engine_with_fk_enforcement(sync_url)
    try:
        insp = inspect(eng)
        migrated_tables = set(insp.get_table_names())
        assert _RANKING_TABLES.issubset(migrated_tables)

        # Verify 0004 migrated schema matches all 0004-era ORM tables & columns with matching nullability
        expected_0004_tables = (
            set(db_mod.Base.metadata.tables.keys()) - _PERFORMANCE_TABLES
        )
        assert expected_0004_tables == (migrated_tables - {"alembic_version"})
        for tbl_name in expected_0004_tables:
            orm_table = db_mod.Base.metadata.tables[tbl_name]
            reflected_cols = {c["name"]: c for c in insp.get_columns(tbl_name)}
            excluded_0005_cols = _0005_ADDED_COLUMNS_BY_TABLE.get(tbl_name, set())
            orm_col_names = {c.name for c in orm_table.columns} - excluded_0005_cols
            assert set(reflected_cols.keys()) == orm_col_names, (
                f"Column mismatch on table {tbl_name!r}: "
                f"migrated={sorted(reflected_cols)} vs orm={sorted(orm_col_names)}"
            )
            for col in orm_table.columns:
                if col.name in excluded_0005_cols:
                    continue
                assert bool(reflected_cols[col.name]["nullable"]) is bool(
                    col.nullable
                ), f"Nullability mismatch on {tbl_name}.{col.name}"

        # Zero FK to driver_profiles on any new ranking table; metric FK cascades on driver_ranking_values
        for ranking_tbl in _RANKING_TABLES:
            fks = insp.get_foreign_keys(ranking_tbl)
            assert not any(fk["referred_table"] == "driver_profiles" for fk in fks)
        drv_val_fks = insp.get_foreign_keys("driver_ranking_values")
        assert any(
            fk["referred_table"] == "ranking_metric_definitions"
            and fk["constrained_columns"] == ["metric_key"]
            and (fk.get("options") or {}).get("ondelete", "").upper() == "CASCADE"
            for fk in drv_val_fks
        )

        # Verify indexes on new ranking tables
        assert "ix_ranking_metric_defs_order" in {
            idx["name"] for idx in insp.get_indexes("ranking_metric_definitions")
        }
        assert {
            "ix_driver_ranking_values_driver_name",
            "ix_driver_ranking_values_metric_key",
        }.issubset({idx["name"] for idx in insp.get_indexes("driver_ranking_values")})

        with eng.connect() as conn:
            assert (
                conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar_one()
                == _REV_0004
            )
            idx_names = set(
                conn.execute(
                    text(
                        "SELECT name FROM sqlite_master "
                        "WHERE type = 'index' AND tbl_name = 'driver_rank_overrides'"
                    )
                )
                .scalars()
                .all()
            )
            assert "uq_driver_rank_overrides_lower_name" in idx_names

            # Verify hard_min_wkly backfill on populated rows including Fill-In (min_wkly=0 -> hard_min_wkly=0)
            hard_mins = dict(
                conn.execute(
                    text("SELECT name, hard_min_wkly FROM driver_profiles")
                ).all()
            )
            assert hard_mins == {"Alex": 2, "PartTime": 1, "FillInPat": 0}

            # Verify solver_configs, call_out_records, tardiness_records defaults on existing rows
            cfg_row = conn.execute(
                text(
                    "SELECT use_rank_priority_mode, weight_tier2_soft_max_excess, "
                    "weight_hard_floor_shortfall, weight_soft_min_shortfall, "
                    "weight_rank_priority_bonus FROM solver_configs WHERE id = 1"
                )
            ).one()
            assert tuple(cfg_row) == (1, 180000, 80000, 35000, 4000)

            co_row = conn.execute(
                text("SELECT is_excused, incident_category FROM call_out_records")
            ).one()
            assert tuple(co_row) == (0, "unexcused_callout")

            tr_row = conn.execute(
                text("SELECT is_excused, incident_category FROM tardiness_records")
            ).one()
            assert tuple(tr_row) == (0, "unexcused_tardy")

        # Verify CheckConstraints & case-insensitive unique index enforcement
        for bad_sql in (
            "UPDATE driver_profiles SET hard_min_wkly = 2 WHERE name = 'FillInPat'",
            "UPDATE solver_configs SET weight_rank_priority_bonus = -1 WHERE id = 1",
            "UPDATE call_out_records SET is_excused = true, incident_category = 'unexcused_callout'",
            "UPDATE tardiness_records SET is_excused = true, incident_category = 'unexcused_tardy'",
            "INSERT INTO ranking_policy_configs (id) VALUES (2)",
            "INSERT INTO ranking_policy_configs (id, tier1_reliability_threshold, tier2_floor_reliability_pct) VALUES (1, 80.0, 85.0)",
            "INSERT INTO ranking_metric_definitions (metric_key, display_name, direction) VALUES ('m1', 'M1', 'sideways')",
            "INSERT INTO driver_rank_overrides (driver_name, manual_rank, override_reason) VALUES ('Alex', 0, 'bad rank')",
            "INSERT INTO driver_rank_overrides (driver_name, manual_rank, override_reason) VALUES ('Alex', 1, '   ')",
        ):
            with pytest.raises(IntegrityError), eng.begin() as conn:
                conn.execute(text(bad_sql))

        # Insert valid ranking rows and verify case-insensitive override uniqueness
        with eng.begin() as conn:
            conn.execute(text("INSERT INTO ranking_policy_configs (id) VALUES (1)"))
            conn.execute(
                text(
                    "INSERT INTO ranking_metric_definitions (metric_key, display_name, weight) "
                    "VALUES ('safety_score', 'Safety Score', 25.0), ('temp_metric', 'Temp', 10.0)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO driver_ranking_values (driver_name, metric_key, numeric_value) "
                    "VALUES ('Alex', 'safety_score', 98.5), ('Alex', 'temp_metric', 50.0)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO driver_rank_overrides (driver_name, manual_rank, override_reason) "
                    "VALUES ('Alex', 1, 'Lead trainer')"
                )
            )

        with pytest.raises(IntegrityError), eng.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO driver_rank_overrides (driver_name, manual_rank, override_reason) "
                    "VALUES ('alex', 2, 'Case collision')"
                )
            )

        # Deleting a custom metric cascades to driver_ranking_values
        with eng.begin() as conn:
            conn.execute(
                text(
                    "DELETE FROM ranking_metric_definitions WHERE metric_key = 'temp_metric'"
                )
            )
        with eng.connect() as conn:
            remaining_metrics = (
                conn.execute(
                    text(
                        "SELECT metric_key FROM driver_ranking_values WHERE driver_name = 'Alex'"
                    )
                )
                .scalars()
                .all()
            )
            assert remaining_metrics == ["safety_score"]
    finally:
        eng.dispose()

    # 3. Verify ranking rows survive ORM `delete(DriverProfileORM)` under PRAGMA foreign_keys=ON
    async def _verify_orm_delete_and_reseed() -> None:
        async_eng = create_async_engine(async_url)

        @event.listens_for(async_eng.sync_engine, "connect")
        def _enable_async_fk(dbapi_connection: Any, _connection_record: Any) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        try:
            async with AsyncSession(async_eng, expire_on_commit=False) as session:
                await session.execute(delete(DriverProfileORM))
                await session.commit()

                surviving_val = (
                    await session.execute(
                        select(db_mod.DriverRankingValueORM).where(
                            db_mod.DriverRankingValueORM.driver_name == "Alex"
                        )
                    )
                ).scalar_one()
                surviving_override = await session.get(
                    db_mod.DriverRankOverrideORM, "Alex"
                )
                assert surviving_val.numeric_value == pytest.approx(98.5)
                assert surviving_override is not None
                assert surviving_override.manual_rank == 1

                # Re-seed drivers including Fill-In before downgrade so post-downgrade -> re-upgrade proves backfill again
                session.add_all(
                    [
                        DriverProfileORM(
                            name="Alex",
                            shift_type="Morning",
                            status="Active",
                            min_wkly=3,
                            hard_min_wkly=2,
                        ),
                        DriverProfileORM(
                            name="FillInPat",
                            shift_type="Afternoon",
                            status="Active",
                            min_wkly=0,
                            hard_min_wkly=0,
                        ),
                    ]
                )
                await session.commit()
        finally:
            await async_eng.dispose()

    asyncio.run(_verify_orm_delete_and_reseed())

    # 4. Downgrade -1 (0004 -> 0003) cleanly drops ranking tables & additive columns while preserving rows
    command.downgrade(cfg, "-1")
    eng = _create_sqlite_engine_with_fk_enforcement(sync_url)
    try:
        insp = inspect(eng)
        assert _RANKING_TABLES.isdisjoint(set(insp.get_table_names()))
        assert "hard_min_wkly" not in {
            c["name"] for c in insp.get_columns("driver_profiles")
        }
        assert "use_rank_priority_mode" not in {
            c["name"] for c in insp.get_columns("solver_configs")
        }
        assert "is_excused" not in {
            c["name"] for c in insp.get_columns("call_out_records")
        }
        assert "is_excused" not in {
            c["name"] for c in insp.get_columns("tardiness_records")
        }
        with eng.connect() as conn:
            assert (
                conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar_one()
                == _REV_0003
            )
            assert sorted(
                conn.execute(text("SELECT name FROM driver_profiles")).scalars().all()
            ) == ["Alex", "FillInPat"]
            assert (
                conn.execute(text("SELECT driver FROM call_out_records")).scalar_one()
                == "Alex"
            )
            assert (
                conn.execute(text("SELECT driver FROM tardiness_records")).scalar_one()
                == "Alex"
            )
    finally:
        eng.dispose()

    # 5. Re-upgrade 0003 -> 0004 (pinned historical revision) cleanly restores tables, constraints, and Fill-In backfill
    command.upgrade(cfg, _REV_0004)
    eng = _create_sqlite_engine_with_fk_enforcement(sync_url)
    try:
        insp = inspect(eng)
        assert _RANKING_TABLES.issubset(set(insp.get_table_names()))
        with eng.connect() as conn:
            assert (
                conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar_one()
                == _REV_0004
            )
            hard_mins_after = dict(
                conn.execute(
                    text("SELECT name, hard_min_wkly FROM driver_profiles")
                ).all()
            )
            assert hard_mins_after == {"Alex": 2, "FillInPat": 0}
    finally:
        eng.dispose()


def test_alembic_0004_succeeds_after_init_db_precreated_ranking_tables_sqlite(
    tmp_path: Path,
) -> None:
    """Running app startup (`Base.metadata.create_all`) before `alembic upgrade head` must not fail 0004."""
    db_file = tmp_path / "alembic_0004_after_create_all.db"
    sync_url = f"sqlite:///{db_file.as_posix()}"
    async_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    cfg = _make_alembic_config(async_url)

    # 1. Start at 0003 with populated rows
    command.upgrade(cfg, _REV_0003)
    eng = _create_sqlite_engine_with_fk_enforcement(sync_url)
    try:
        with eng.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO driver_profiles "
                    "(name, shift_type, status, avail_days_per_wk, min_wkly, max_wkly, target_2wk, "
                    "target_w1, target_w2, require_consecutive_days, min_weekend_days_off, "
                    "max_consecutive_days, priority_boost, previous_cycle_shifts, "
                    "last_30_days_shifts, custom_notes, roster_order) VALUES "
                    "('Alex', 'Morning', 'Active', 7, 3, 5, 8, 4, 4, 0, 0, 5, 0, 8, 16, '', 0), "
                    "('FillInPat', 'Afternoon', 'Active', 7, 0, 2, 0, 0, 0, 0, 0, 5, 0, 0, 0, '', 1)"
                )
            )
        # 2. Simulate running `streamlit run app.py` (`init_db()` -> `Base.metadata.create_all`)
        #    BEFORE running `alembic upgrade head`: creates the 4 ranking tables while leaving
        #    `driver_profiles.hard_min_wkly` and `call_out_records.is_excused` absent.
        db_mod.Base.metadata.create_all(eng)
        insp_before = inspect(eng)
        assert _RANKING_TABLES.issubset(set(insp_before.get_table_names()))
        assert "hard_min_wkly" not in {
            c["name"] for c in insp_before.get_columns("driver_profiles")
        }
    finally:
        eng.dispose()

    # 3. `alembic upgrade 0004` must succeed cleanly and finish all 0004 columns/backfills/indexes
    command.upgrade(cfg, _REV_0004)
    eng = _create_sqlite_engine_with_fk_enforcement(sync_url)
    try:
        insp_after = inspect(eng)
        assert _RANKING_TABLES.issubset(set(insp_after.get_table_names()))
        assert "hard_min_wkly" in {
            c["name"] for c in insp_after.get_columns("driver_profiles")
        }
        assert "is_excused" in {
            c["name"] for c in insp_after.get_columns("call_out_records")
        }
        assert "is_excused" in {
            c["name"] for c in insp_after.get_columns("tardiness_records")
        }
        with eng.connect() as conn:
            assert (
                conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar_one()
                == _REV_0004
            )
            hard_mins = dict(
                conn.execute(
                    text("SELECT name, hard_min_wkly FROM driver_profiles")
                ).all()
            )
            assert hard_mins == {"Alex": 2, "FillInPat": 0}
    finally:
        eng.dispose()


def test_alembic_0004_fails_fast_on_incompatible_preexisting_ranking_table_sqlite(
    tmp_path: Path,
) -> None:
    """Migration 0004 must reject a pre-existing prototype ranking table missing required columns."""
    db_file = tmp_path / "alembic_0004_incompatible_proto.db"
    sync_url = f"sqlite:///{db_file.as_posix()}"
    async_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    cfg = _make_alembic_config(async_url)

    command.upgrade(cfg, _REV_0003)
    eng = _create_sqlite_engine_with_fk_enforcement(sync_url)
    try:
        with eng.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE ranking_policy_configs ("
                    "id INTEGER NOT NULL PRIMARY KEY, "
                    "enabled BOOLEAN NOT NULL DEFAULT true)"
                )
            )
    finally:
        eng.dispose()

    with pytest.raises(RuntimeError, match="tier1_reliability_threshold"):
        command.upgrade(cfg, _REV_0004)


def _assert_full_orm_metadata_parity_sqlite(sync_url: str) -> None:
    """Asserts 100% Base.metadata parity (36 tables, columns, nullability, PK/UQ/FK/CK/indexes) on SQLite."""
    eng = _create_sqlite_engine_with_fk_enforcement(sync_url)
    try:
        insp = inspect(eng)
        migrated_tables = set(insp.get_table_names()) - {"alembic_version"}
        expected_orm_tables = set(db_mod.Base.metadata.tables.keys())
        assert len(expected_orm_tables) == 36
        assert migrated_tables == expected_orm_tables

        for tbl_name, orm_table in db_mod.Base.metadata.tables.items():
            reflected_cols = {c["name"]: c for c in insp.get_columns(tbl_name)}
            orm_col_names = {c.name for c in orm_table.columns}
            assert set(reflected_cols.keys()) == orm_col_names, (
                f"Column mismatch on {tbl_name!r}: "
                f"migrated={sorted(reflected_cols)} vs orm={sorted(orm_col_names)}"
            )
            for col in orm_table.columns:
                assert bool(reflected_cols[col.name]["nullable"]) is bool(
                    col.nullable
                ), f"Nullability mismatch on {tbl_name}.{col.name}"

            # PK columns match on every table; PK name matches on all 12 new performance tables
            pk_info = insp.get_pk_constraint(tbl_name)
            expected_pk_cols = [c.name for c in orm_table.primary_key.columns]
            assert pk_info["constrained_columns"] == expected_pk_cols, (
                f"PK column mismatch on {tbl_name!r}"
            )
            if tbl_name in _PERFORMANCE_TABLES:
                assert pk_info["name"] == f"pk_{tbl_name}", (
                    f"PK name mismatch on {tbl_name!r}: {pk_info}"
                )

            # Unique constraints match
            expected_uqs = {
                con.name: [c.name for c in con.columns]
                for con in orm_table.constraints
                if isinstance(con, db_mod.UniqueConstraint) and con.name
            }
            reflected_uqs = {
                uq["name"]: uq["column_names"]
                for uq in insp.get_unique_constraints(tbl_name)
                if uq.get("name")
            }
            for uq_name, uq_cols in expected_uqs.items():
                assert reflected_uqs.get(uq_name) == uq_cols, (
                    f"UniqueConstraint mismatch on {tbl_name!r}.{uq_name}: {reflected_uqs}"
                )

            # Foreign keys match
            reflected_fks = insp.get_foreign_keys(tbl_name)
            expected_fks = [
                (
                    fk.constraint.name if fk.constraint is not None else None,
                    [fk.parent.name],
                    fk.column.table.name,
                    [fk.column.name],
                    (fk.ondelete or "").upper(),
                )
                for fk in orm_table.foreign_keys
            ]
            actual_fk_tuples = [
                (
                    fk.get("name"),
                    list(fk["constrained_columns"]),
                    fk["referred_table"],
                    list(fk["referred_columns"]),
                    str((fk.get("options") or {}).get("ondelete") or "").upper(),
                )
                for fk in reflected_fks
            ]
            for (
                exp_name,
                exp_cols,
                exp_ref_tbl,
                exp_ref_cols,
                exp_ondelete,
            ) in expected_fks:
                assert any(
                    a_cols == exp_cols
                    and a_ref_tbl == exp_ref_tbl
                    and a_ref_cols == exp_ref_cols
                    and a_ondelete == exp_ondelete
                    and (tbl_name not in _PERFORMANCE_TABLES or a_name == exp_name)
                    for a_name, a_cols, a_ref_tbl, a_ref_cols, a_ondelete in actual_fk_tuples
                ), (
                    f"Missing FK on {tbl_name!r}: {(exp_name, exp_cols, exp_ref_tbl, exp_ondelete)} in {actual_fk_tuples}"
                )

            if tbl_name in _PERFORMANCE_TABLES:
                assert not any(
                    fk["referred_table"] == "driver_profiles" for fk in reflected_fks
                ), f"Forbidden FK to driver_profiles on {tbl_name!r}"
                assert not any(
                    str((fk.get("options") or {}).get("ondelete") or "").upper()
                    == "CASCADE"
                    for fk in reflected_fks
                ), f"Forbidden CASCADE FK on {tbl_name!r}"

            # CheckConstraints match by name on all performance + altered tables
            if tbl_name in _PERFORMANCE_TABLES | {
                "ranking_policy_configs",
                "call_out_records",
                "tardiness_records",
            }:
                expected_cks = {
                    con.name
                    for con in orm_table.constraints
                    if isinstance(con, db_mod.CheckConstraint) and con.name
                }
                reflected_cks = {
                    ck["name"]
                    for ck in insp.get_check_constraints(tbl_name)
                    if ck.get("name")
                }
                assert expected_cks.issubset(reflected_cks), (
                    f"Missing CheckConstraints on {tbl_name!r}: "
                    f"{sorted(expected_cks - reflected_cks)}"
                )

            # Indexes (including partial unique indexes) match
            expected_idxs = {idx.name: idx for idx in orm_table.indexes if idx.name}
            reflected_idxs = {
                idx["name"]: idx
                for idx in insp.get_indexes(tbl_name)
                if idx.get("name")
            }
            with eng.connect() as conn:
                raw_idx_sql = {
                    str(r[0]): str(r[1] or "")
                    for r in conn.execute(
                        text(
                            "SELECT name, sql FROM sqlite_master "
                            "WHERE type = 'index' AND tbl_name = :tbl"
                        ),
                        {"tbl": tbl_name},
                    ).all()
                }
            for idx_name, orm_idx in expected_idxs.items():
                assert idx_name in raw_idx_sql, (
                    f"Missing index {idx_name!r} on {tbl_name!r}"
                )
                if idx_name in reflected_idxs:
                    ref_idx = reflected_idxs[idx_name]
                    assert bool(ref_idx["unique"]) is bool(orm_idx.unique), (
                        f"Index uniqueness mismatch on {tbl_name!r}.{idx_name}"
                    )
                sqlite_where = orm_idx.dialect_options["sqlite"].get("where")
                if sqlite_where is not None:
                    assert "WHERE" in raw_idx_sql[idx_name].upper(), (
                        f"Expected partial WHERE index on {tbl_name!r}.{idx_name}: {raw_idx_sql[idx_name]}"
                    )

        # samsara_shift_revisions must carry NO FK to samsara_shift_records
        rev_fks = insp.get_foreign_keys("samsara_shift_revisions")
        assert not any(
            fk["referred_table"] == "samsara_shift_records" for fk in rev_fks
        )
    finally:
        eng.dispose()


def test_alembic_0005_single_head_and_linear_chain() -> None:
    """Verifies a single Alembic head (`0005_driver_scorecards`, <= 32 chars) and linear 0001..0005 graph."""
    cfg = _make_alembic_config("sqlite+aiosqlite:///:memory:")
    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    assert heads == [_REV_0005]
    assert len(_REV_0005) <= 32

    revs_oldest_first = [
        rev.revision for rev in reversed(list(script.walk_revisions("base", "heads")))
    ]
    assert revs_oldest_first == [
        _REV_0001,
        _REV_0002,
        _REV_0003,
        _REV_0004,
        _REV_0005,
    ]


def test_alembic_0005_clean_install_and_full_orm_metadata_parity_sqlite(
    tmp_path: Path,
) -> None:
    """Verifies clean install (`upgrade head`) reaches `0005_driver_scorecards` with full 36-table ORM parity."""
    db_file = tmp_path / "alembic_0005_clean.db"
    sync_url = f"sqlite:///{db_file.as_posix()}"
    cfg = _make_alembic_config(f"sqlite+aiosqlite:///{db_file.as_posix()}")

    command.upgrade(cfg, "head")
    eng = _create_sqlite_engine_with_fk_enforcement(sync_url)
    try:
        with eng.connect() as conn:
            assert (
                conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar_one()
                == _REV_0005
            )
    finally:
        eng.dispose()

    _assert_full_orm_metadata_parity_sqlite(sync_url)


def test_alembic_0005_populated_upgrade_downgrade_upgrade_and_roster_reload_sqlite(
    tmp_path: Path,
) -> None:
    """
    Verifies populated `0004 -> 0005 -> 0004 -> 0005` on SQLite:
    1. Legacy 0004 rows (`ranking_policy_configs`, `call_out_records`, `tardiness_records`,
       `driver_profiles`, `driver_ranking_values`, `driver_rank_overrides`) survive with exact 0005 defaults.
    2. Full 36-table `Base.metadata` parity, CheckConstraints, and partial unique indexes enforce cleanly.
    3. All 12 new tables survive roster reload (`delete(DriverProfileORM)`) under `PRAGMA foreign_keys=ON`.
    4. `downgrade -1` (`0005 -> 0004`) drops ONLY 0005 objects while leaving 0004 tables, rows, checks, and indexes intact.
    5. Re-upgrade (`0004 -> 0005`) restores full parity and legacy rows cleanly.
    """
    db_file = tmp_path / "alembic_0005_roundtrip.db"
    sync_url = f"sqlite:///{db_file.as_posix()}"
    async_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    cfg = _make_alembic_config(async_url)

    # 1. Start at 0004 and seed populated legacy rows
    command.upgrade(cfg, _REV_0004)
    eng = _create_sqlite_engine_with_fk_enforcement(sync_url)
    try:
        with eng.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO driver_profiles "
                    "(name, shift_type, status, avail_days_per_wk, min_wkly, max_wkly, target_2wk, "
                    "target_w1, target_w2, require_consecutive_days, min_weekend_days_off, "
                    "max_consecutive_days, priority_boost, previous_cycle_shifts, "
                    "last_30_days_shifts, custom_notes, roster_order, hard_min_wkly) VALUES "
                    "('Alex', 'Morning', 'Active', 7, 3, 5, 8, 4, 4, 0, 0, 5, 0, 8, 16, '', 0, 2)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO ranking_policy_configs "
                    "(id, enabled, tier1_reliability_threshold, tier2_floor_reliability_pct, "
                    "tardy_weight, lookback_days, min_scheduled_shifts_for_tier2, "
                    "legacy_review_acknowledged, updated_by) VALUES "
                    "(1, 1, 96.0, 72.0, 0.5, 90, 6, 1, 'lead@example.com')"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO ranking_metric_definitions (metric_key, display_name, weight) "
                    "VALUES ('safety_score', 'Safety Score', 50.0)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO driver_ranking_values (driver_name, metric_key, numeric_value) "
                    "VALUES ('Alex', 'safety_score', 94.5)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO driver_rank_overrides (driver_name, manual_rank, override_reason) "
                    "VALUES ('Alex', 1, 'Lead mentor')"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO call_out_records "
                    "(week_of, day_idx, day_label, calendar_date, vehicle, shift, driver, "
                    "vacated_to_open, is_excused, incident_category, notes) VALUES "
                    "('2026-12-06', 0, 'Sun 12/06', '2026-12-06', '102', 'Morning', 'Alex', "
                    "0, 0, 'unexcused_callout', 'legacy callout')"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO tardiness_records "
                    "(week_of, day_idx, day_label, calendar_date, vehicle, shift, driver, "
                    "is_excused, incident_category, notes) VALUES "
                    "('2026-12-06', 1, 'Mon 12/07', '2026-12-07', '102', 'Morning', 'Alex', "
                    "0, 'unexcused_tardy', 'legacy tardy')"
                )
            )
    finally:
        eng.dispose()

    # 2. Upgrade 0004 -> 0005 (head)
    command.upgrade(cfg, "head")
    _assert_full_orm_metadata_parity_sqlite(sync_url)

    eng = _create_sqlite_engine_with_fk_enforcement(sync_url)
    try:
        with eng.connect() as conn:
            assert (
                conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar_one()
                == _REV_0005
            )
            pol = conn.execute(
                text(
                    "SELECT tier1_reliability_threshold, lookback_days, updated_by, "
                    "use_scorecard_ranking_inputs, driving_target_minutes, min_performance_shifts, "
                    "morning_shift_start_time, afternoon_shift_start_time, shift_midpoint_cutoff_time, "
                    "short_shift_display_minutes, scorecard_drive_weight, scorecard_on_time_weight, "
                    "scorecard_speed_weight, scorecard_target_weight, scorecard_incomplete_weight "
                    "FROM ranking_policy_configs WHERE id = 1"
                )
            ).one()
            assert pol[0] == pytest.approx(96.0)
            assert pol[1] == 90
            assert pol[2] == "lead@example.com"
            assert bool(pol[3]) is False
            assert pol[4] == 390
            assert pol[5] == 5
            assert str(pol[6]).startswith("06:00:00")
            assert str(pol[7]).startswith("14:30:00")
            assert str(pol[8]).startswith("12:00:00")
            assert pol[9] == 360
            assert Decimal(str(pol[10])) == Decimal("50.0000")
            assert Decimal(str(pol[11])) == Decimal("30.0000")
            assert Decimal(str(pol[12])) == Decimal("20.0000")
            assert Decimal(str(pol[13])) == Decimal("0.0000")
            assert Decimal(str(pol[14])) == Decimal("0.0000")

            co = conn.execute(
                text(
                    "SELECT notes, scheduled_start_time, cancelled_at, notice_minutes "
                    "FROM call_out_records WHERE driver = 'Alex'"
                )
            ).one()
            assert co == ("legacy callout", None, None, None)

            tr = conn.execute(
                text(
                    "SELECT notes, scheduled_start_time, actual_arrival_time, minutes_late "
                    "FROM tardiness_records WHERE driver = 'Alex'"
                )
            ).one()
            assert tr == ("legacy tardy", None, None, None)

        # Verify 0005 CheckConstraints reject invalid rows on altered tables
        for bad_sql in (
            "UPDATE ranking_policy_configs SET driving_target_minutes = 0 WHERE id = 1",
            "UPDATE ranking_policy_configs SET min_performance_shifts = 0 WHERE id = 1",
            "UPDATE ranking_policy_configs SET short_shift_display_minutes = 0 WHERE id = 1",
            "UPDATE ranking_policy_configs SET morning_shift_start_time = '12:00:00', shift_midpoint_cutoff_time = '12:00:00' WHERE id = 1",
            "UPDATE ranking_policy_configs SET scorecard_drive_weight = -1 WHERE id = 1",
            "UPDATE call_out_records SET notice_minutes = -1 WHERE driver = 'Alex'",
            "UPDATE tardiness_records SET minutes_late = -1 WHERE driver = 'Alex'",
            "UPDATE call_out_records SET is_excused = true, incident_category = 'unexcused_callout' WHERE driver = 'Alex'",
            "UPDATE tardiness_records SET is_excused = true, incident_category = 'unexcused_tardy' WHERE driver = 'Alex'",
        ):
            with pytest.raises(IntegrityError), eng.begin() as conn:
                conn.execute(text(bad_sql))
    finally:
        eng.dispose()

    # 3. Populate all 12 new tables via ORM, test partial unique indexes & roster reload survival
    async def _seed_0005_and_verify_roster_reload() -> None:
        async_eng = create_async_engine(async_url)

        @event.listens_for(async_eng.sync_engine, "connect")
        def _enable_fk(dbapi_connection: Any, _connection_record: Any) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        try:
            async with AsyncSession(async_eng, expire_on_commit=False) as session:
                batch = db_mod.SamsaraImportBatchORM(
                    status="committed",
                    window_start_date=date(2026, 12, 9),
                    window_end_date=date(2026, 12, 22),
                    source_basenames_json=["shifts.csv", "drivers.csv", "hub.csv"],
                    file_sha256_hashes_json={"shifts.csv": "abc"},
                    content_set_digest="sha256:mig-0005-batch",
                    reconciliation_json={"status": "validated"},
                    inserted_shift_count=1,
                    preview_digest="sha256:mig-0005-prev",
                    yellow_acknowledgements_json={},
                    actor="lead@example.com",
                    committed_at=datetime(2026, 12, 23, 18, 0, tzinfo=UTC),
                )
                preview_same_digest = db_mod.SamsaraImportBatchORM(
                    status="preview",
                    window_start_date=date(2026, 12, 9),
                    window_end_date=date(2026, 12, 22),
                    content_set_digest="sha256:mig-0005-batch",
                    preview_digest="sha256:mig-0005-prev-2",
                    actor="lead@example.com",
                )
                arch = db_mod.PerformanceArchivedDriverORM(
                    display_label="Sam Archived",
                    normalized_label="sam archived",
                    samsara_driver_id="sam-ext-18",
                    created_by="lead@example.com",
                )
                session.add_all([batch, preview_same_digest, arch])
                await session.flush()

                mapping = db_mod.SamsaraDriverMappingORM(
                    source_key="id:sam-ext-01",
                    source_label="Alex S.",
                    samsara_driver_id="sam-ext-01",
                    scheduler_driver_name="Alex",
                    actor="lead@example.com",
                )
                shift = db_mod.SamsaraShiftRecordORM(
                    canonical_driver_key="scheduler:alex",
                    shift_date=date(2026, 12, 9),
                    driving_seconds=22500,
                    break_seconds=1800,
                    speeding_seconds=60,
                    on_duty_seconds=26100,
                    speed_tracked_seconds=22000,
                    samsara_shift_id="shift-ext-1",
                    natural_shift_key="scheduler:alex|2026-12-09|1",
                    source_import_batch_id=batch.id,
                    last_updated_batch_id=batch.id,
                )
                coaching = db_mod.DriverCoachingRecordORM(
                    canonical_driver_key="scheduler:alex",
                    coaching_date=date(2026, 12, 20),
                    agreed_objectives="Maintain 6h30 target",
                    manager_notes="Internal note",
                    follow_up_date=date(2027, 1, 3),
                    completion_status="Open",
                    created_by="lead@example.com",
                    updated_by="lead@example.com",
                )
                session.add_all([mapping, shift, coaching])
                await session.flush()

                exc = db_mod.PerformanceExceptionORM(
                    canonical_driver_key="scheduler:alex",
                    shift_date=date(2026, 12, 9),
                    samsara_shift_record_id=shift.id,
                    logical_shift_key=shift.natural_shift_key,
                    duration_minutes=20,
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
                        db_mod.SamsaraShiftRevisionORM(
                            batch_id=batch.id,
                            logical_shift_key=shift.natural_shift_key,
                            sequence_no=1,
                            operation="insert",
                            before_json=None,
                            after_json={"driving_seconds": 22500},
                            resulting_version=1,
                        ),
                        db_mod.SamsaraDriverSummaryORM(
                            batch_id=batch.id,
                            source_identity_key="id:sam-ext-01",
                            source_driver_name="Alex S.",
                            resolved_driver_key="scheduler:alex",
                            driver_status="active",
                            window_start_date=date(2026, 12, 9),
                            window_end_date=date(2026, 12, 22),
                            total_shifts_worked=1,
                            total_drive_seconds=22500,
                            validation_result="validated",
                        ),
                        db_mod.SamsaraHubSummaryORM(
                            batch_id=batch.id,
                            metric_name="total_driving_time",
                            value_text="06:15",
                            numeric_value=Decimal("22500.0000"),
                            unit="seconds",
                        ),
                        db_mod.PerformanceExceptionAuditLogORM(
                            exception_id=exc.id,
                            actor="lead@example.com",
                            action="create",
                            before_json=None,
                            after_json={"category": "vehicle_failure"},
                        ),
                        db_mod.PerformanceReviewSnapshotORM(
                            canonical_driver_key="scheduler:alex",
                            as_of_date=date(2026, 12, 22),
                            window_start_date=date(2026, 12, 9),
                            window_end_date=date(2026, 12, 22),
                            actor="lead@example.com",
                            snapshot_payload_json={"drive_mean_s": 22500},
                            coaching_record_id=coaching.id,
                        ),
                        db_mod.RankingSnapshotORM(
                            event_id="evt-mig-0005-1",
                            cause="samsara_import_commit",
                            import_batch_id=batch.id,
                            actor="lead@example.com",
                            window_start_date=date(2026, 12, 9),
                            window_end_date=date(2026, 12, 22),
                            ranking_mode="legacy",
                            policy_json={"use_scorecard_ranking_inputs": False},
                            weights_json={"drive": 50},
                            input_summary_json={"drivers": 1},
                            driver_entries_json=[{"driver": "Alex", "rank": 1}],
                        ),
                    ]
                )
                await session.commit()

                # Duplicate committed batch rejected by partial unique index
                async with session.begin_nested():
                    session.add(
                        db_mod.SamsaraImportBatchORM(
                            status="committed",
                            window_start_date=date(2026, 12, 9),
                            window_end_date=date(2026, 12, 22),
                            content_set_digest="sha256:mig-0005-batch",
                            preview_digest="sha256:dup",
                            actor="lead@example.com",
                        )
                    )
                    with pytest.raises(IntegrityError):
                        await session.flush()

                # Roster reload wipe must preserve ALL 12 new performance tables
                await session.execute(delete(DriverProfileORM))
                await session.commit()
                assert (
                    await session.execute(select(db_mod.SamsaraShiftRecordORM))
                ).scalar_one().natural_shift_key == shift.natural_shift_key
                assert (
                    await session.execute(select(db_mod.SamsaraDriverMappingORM))
                ).scalar_one().scheduler_driver_name == "Alex"
                assert (
                    await session.execute(select(db_mod.RankingSnapshotORM))
                ).scalar_one().event_id == "evt-mig-0005-1"

                # Restore Alex in roster before downgrade
                session.add(
                    DriverProfileORM(
                        name="Alex",
                        shift_type="Morning",
                        status="Active",
                        min_wkly=3,
                        hard_min_wkly=2,
                    )
                )
                await session.commit()
        finally:
            await async_eng.dispose()

    asyncio.run(_seed_0005_and_verify_roster_reload())

    # 4. Downgrade -1 (0005 -> 0004): drops ONLY 0005 additions; 0004 tables, rows, checks, and indexes stay intact
    command.downgrade(cfg, "-1")
    eng = _create_sqlite_engine_with_fk_enforcement(sync_url)
    try:
        insp = inspect(eng)
        tables_after_down = set(insp.get_table_names())
        assert _PERFORMANCE_TABLES.isdisjoint(tables_after_down)
        assert _RANKING_TABLES.issubset(tables_after_down)

        for tbl_name, removed_cols in _0005_ADDED_COLUMNS_BY_TABLE.items():
            actual_cols = {c["name"] for c in insp.get_columns(tbl_name)}
            assert removed_cols.isdisjoint(actual_cols), (
                f"0005 columns remained on {tbl_name!r} after downgrade: "
                f"{sorted(removed_cols & actual_cols)}"
            )

        with eng.connect() as conn:
            assert (
                conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar_one()
                == _REV_0004
            )
            assert conn.execute(
                text(
                    "SELECT tier1_reliability_threshold, lookback_days, updated_by "
                    "FROM ranking_policy_configs WHERE id = 1"
                )
            ).one() == (96.0, 90, "lead@example.com")
            assert (
                conn.execute(
                    text("SELECT notes FROM call_out_records WHERE driver = 'Alex'")
                ).scalar_one()
                == "legacy callout"
            )
            assert (
                conn.execute(
                    text("SELECT notes FROM tardiness_records WHERE driver = 'Alex'")
                ).scalar_one()
                == "legacy tardy"
            )
            assert conn.execute(
                text(
                    "SELECT numeric_value FROM driver_ranking_values WHERE driver_name = 'Alex'"
                )
            ).scalar_one() == pytest.approx(94.5)
            assert (
                conn.execute(
                    text(
                        "SELECT manual_rank FROM driver_rank_overrides WHERE driver_name = 'Alex'"
                    )
                ).scalar_one()
                == 1
            )
            # 0004 unique index still present
            override_idxs = set(
                conn.execute(
                    text(
                        "SELECT name FROM sqlite_master "
                        "WHERE type = 'index' AND tbl_name = 'driver_rank_overrides'"
                    )
                )
                .scalars()
                .all()
            )
            assert "uq_driver_rank_overrides_lower_name" in override_idxs

        # 0004 CheckConstraints still enforce after downgrade
        for bad_0004_sql in (
            "UPDATE call_out_records SET is_excused = true, incident_category = 'unexcused_callout'",
            "UPDATE tardiness_records SET is_excused = true, incident_category = 'unexcused_tardy'",
            "UPDATE ranking_policy_configs SET lookback_days = 0 WHERE id = 1",
        ):
            with pytest.raises(IntegrityError), eng.begin() as conn:
                conn.execute(text(bad_0004_sql))
    finally:
        eng.dispose()

    # 5. Re-upgrade 0004 -> 0005 restores full parity & legacy rows cleanly
    command.upgrade(cfg, "head")
    _assert_full_orm_metadata_parity_sqlite(sync_url)
    eng = _create_sqlite_engine_with_fk_enforcement(sync_url)
    try:
        with eng.connect() as conn:
            assert (
                conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar_one()
                == _REV_0005
            )
            assert (
                conn.execute(
                    text(
                        "SELECT driving_target_minutes FROM ranking_policy_configs WHERE id = 1"
                    )
                ).scalar_one()
                == 390
            )
    finally:
        eng.dispose()


def test_alembic_0005_precreated_create_all_idempotency_and_lookalike_rejection_sqlite(
    tmp_path: Path,
) -> None:
    """
    Verifies 0005 online pre-created object handling:
    1. Matching `Base.metadata.create_all` precreation on a 0004 DB upgrades cleanly to 0005 with full parity.
    2. Incompatible pre-created lookalike table, nullability, missing constraint, wrong index, or
       incompatible pre-created additive column fails fast with a clear `RuntimeError`.
    """
    # --- Case 1: Matching Base.metadata.create_all precreation ---
    ok_db = tmp_path / "alembic_0005_create_all.db"
    ok_sync = f"sqlite:///{ok_db.as_posix()}"
    ok_cfg = _make_alembic_config(f"sqlite+aiosqlite:///{ok_db.as_posix()}")

    command.upgrade(ok_cfg, _REV_0004)
    eng = _create_sqlite_engine_with_fk_enforcement(ok_sync)
    try:
        with eng.begin() as conn:
            conn.execute(text("INSERT INTO ranking_policy_configs (id) VALUES (1)"))
        db_mod.Base.metadata.create_all(eng)
        insp_before = inspect(eng)
        assert _PERFORMANCE_TABLES.issubset(set(insp_before.get_table_names()))
        assert "use_scorecard_ranking_inputs" not in {
            c["name"] for c in insp_before.get_columns("ranking_policy_configs")
        }
    finally:
        eng.dispose()

    command.upgrade(ok_cfg, "head")
    _assert_full_orm_metadata_parity_sqlite(ok_sync)

    # --- Case 2: Lookalike table missing columns ---
    missing_col_db = tmp_path / "alembic_0005_missing_col.db"
    missing_sync = f"sqlite:///{missing_col_db.as_posix()}"
    missing_cfg = _make_alembic_config(
        f"sqlite+aiosqlite:///{missing_col_db.as_posix()}"
    )
    command.upgrade(missing_cfg, _REV_0004)
    eng = _create_sqlite_engine_with_fk_enforcement(missing_sync)
    try:
        with eng.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE samsara_import_batches ("
                    "id INTEGER NOT NULL PRIMARY KEY, "
                    "status VARCHAR(24) NOT NULL DEFAULT 'preview')"
                )
            )
    finally:
        eng.dispose()
    with pytest.raises(RuntimeError, match="samsara_import_batches"):
        command.upgrade(missing_cfg, "head")

    # --- Case 3: Lookalike table with wrong nullability ---
    bad_null_db = tmp_path / "alembic_0005_bad_null.db"
    bad_null_sync = f"sqlite:///{bad_null_db.as_posix()}"
    bad_null_cfg = _make_alembic_config(f"sqlite+aiosqlite:///{bad_null_db.as_posix()}")
    command.upgrade(bad_null_cfg, _REV_0004)
    eng = _create_sqlite_engine_with_fk_enforcement(bad_null_sync)
    try:
        with eng.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE performance_archived_drivers ("
                    "id INTEGER NOT NULL, "
                    "display_label VARCHAR(128) NULL, "
                    "normalized_label VARCHAR(128) NOT NULL, "
                    "samsara_driver_id VARCHAR(128), "
                    "created_by VARCHAR(128) NOT NULL, "
                    "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
                    "updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
                    "CONSTRAINT pk_performance_archived_drivers PRIMARY KEY (id), "
                    "CONSTRAINT ck_perf_archived_drivers_label_non_empty CHECK (length(trim(display_label)) > 0), "
                    "CONSTRAINT ck_perf_archived_drivers_norm_non_empty CHECK (length(trim(normalized_label)) > 0))"
                )
            )
    finally:
        eng.dispose()
    with pytest.raises(RuntimeError, match="display_label"):
        command.upgrade(bad_null_cfg, "head")

    # --- Case 4: Lookalike table missing CheckConstraint ---
    missing_ck_db = tmp_path / "alembic_0005_missing_ck.db"
    missing_ck_sync = f"sqlite:///{missing_ck_db.as_posix()}"
    missing_ck_cfg = _make_alembic_config(
        f"sqlite+aiosqlite:///{missing_ck_db.as_posix()}"
    )
    command.upgrade(missing_ck_cfg, _REV_0004)
    eng = _create_sqlite_engine_with_fk_enforcement(missing_ck_sync)
    try:
        with eng.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE performance_archived_drivers ("
                    "id INTEGER NOT NULL, "
                    "display_label VARCHAR(128) NOT NULL, "
                    "normalized_label VARCHAR(128) NOT NULL, "
                    "samsara_driver_id VARCHAR(128), "
                    "created_by VARCHAR(128) NOT NULL, "
                    "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
                    "updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
                    "CONSTRAINT pk_performance_archived_drivers PRIMARY KEY (id))"
                )
            )
    finally:
        eng.dispose()
    with pytest.raises(RuntimeError, match="ck_perf_archived_drivers_label_non_empty"):
        command.upgrade(missing_ck_cfg, "head")

    # --- Case 5: Lookalike non-unique index colliding with partial unique index ---
    bad_idx_db = tmp_path / "alembic_0005_bad_idx.db"
    bad_idx_sync = f"sqlite:///{bad_idx_db.as_posix()}"
    bad_idx_cfg = _make_alembic_config(f"sqlite+aiosqlite:///{bad_idx_db.as_posix()}")
    command.upgrade(bad_idx_cfg, _REV_0004)
    eng = _create_sqlite_engine_with_fk_enforcement(bad_idx_sync)
    try:
        db_mod.Base.metadata.create_all(eng)
        with eng.begin() as conn:
            conn.execute(text("DROP INDEX uq_perf_archived_drivers_samsara_id"))
            conn.execute(
                text(
                    "CREATE INDEX uq_perf_archived_drivers_samsara_id "
                    "ON performance_archived_drivers (samsara_driver_id)"
                )
            )
    finally:
        eng.dispose()
    with pytest.raises(RuntimeError, match="uq_perf_archived_drivers_samsara_id"):
        command.upgrade(bad_idx_cfg, "head")

    # --- Case 6: Incompatible pre-created additive column on existing table ---
    bad_col_db = tmp_path / "alembic_0005_bad_existing_col.db"
    bad_col_sync = f"sqlite:///{bad_col_db.as_posix()}"
    bad_col_cfg = _make_alembic_config(f"sqlite+aiosqlite:///{bad_col_db.as_posix()}")
    command.upgrade(bad_col_cfg, _REV_0004)
    eng = _create_sqlite_engine_with_fk_enforcement(bad_col_sync)
    try:
        with eng.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE call_out_records ADD COLUMN notice_minutes INTEGER NOT NULL DEFAULT 0"
                )
            )
    finally:
        eng.dispose()
    with pytest.raises(RuntimeError, match="notice_minutes"):
        command.upgrade(bad_col_cfg, "head")


def test_alembic_0005_offline_postgres_upgrade_and_downgrade_sql(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verifies deterministic offline PG `--sql` for 0005 upgrade and downgrade."""
    cfg = _make_alembic_config(
        "postgresql://u:p@ep-dev-direct.us-west-2.aws.neon.tech/neondb?sslmode=verify-full"
    )
    command.upgrade(cfg, f"{_REV_0004}:{_REV_0005}", sql=True)
    upgrade_sql_1 = capsys.readouterr().out
    command.upgrade(cfg, f"{_REV_0004}:{_REV_0005}", sql=True)
    upgrade_sql_2 = capsys.readouterr().out
    assert upgrade_sql_1 == upgrade_sql_2

    for expected in (
        "SET lock_timeout = '5s'",
        "SET statement_timeout = '30s'",
        "ADD COLUMN use_scorecard_ranking_inputs BOOLEAN DEFAULT false NOT NULL",
        "ADD COLUMN driving_target_minutes INTEGER DEFAULT 390 NOT NULL",
        "ADD COLUMN min_performance_shifts INTEGER DEFAULT 5 NOT NULL",
        "ADD COLUMN morning_shift_start_time TIME WITHOUT TIME ZONE DEFAULT '06:00:00' NOT NULL",
        "ADD COLUMN afternoon_shift_start_time TIME WITHOUT TIME ZONE DEFAULT '14:30:00' NOT NULL",
        "ADD COLUMN shift_midpoint_cutoff_time TIME WITHOUT TIME ZONE DEFAULT '12:00:00' NOT NULL",
        "ADD COLUMN short_shift_display_minutes INTEGER DEFAULT 360 NOT NULL",
        "ADD COLUMN scorecard_drive_weight NUMERIC(7, 4) DEFAULT 50.0000 NOT NULL",
        "ADD COLUMN scorecard_on_time_weight NUMERIC(7, 4) DEFAULT 30.0000 NOT NULL",
        "ADD COLUMN scorecard_speed_weight NUMERIC(7, 4) DEFAULT 20.0000 NOT NULL",
        "ADD COLUMN scorecard_target_weight NUMERIC(7, 4) DEFAULT 0.0000 NOT NULL",
        "ADD COLUMN scorecard_incomplete_weight NUMERIC(7, 4) DEFAULT 0.0000 NOT NULL",
        "NOT VALID",
        "VALIDATE CONSTRAINT ck_ranking_policy_driving_target_pos",
        "VALIDATE CONSTRAINT ck_ranking_policy_min_perf_shifts_pos",
        "VALIDATE CONSTRAINT ck_ranking_policy_short_shift_display_pos",
        "VALIDATE CONSTRAINT ck_ranking_policy_shift_clock_order",
        "VALIDATE CONSTRAINT ck_ranking_policy_sc_drive_w_non_neg",
        "VALIDATE CONSTRAINT ck_ranking_policy_sc_on_time_w_non_neg",
        "VALIDATE CONSTRAINT ck_ranking_policy_sc_speed_w_non_neg",
        "VALIDATE CONSTRAINT ck_ranking_policy_sc_target_w_non_neg",
        "VALIDATE CONSTRAINT ck_ranking_policy_sc_incomp_w_non_neg",
        "VALIDATE CONSTRAINT ck_call_out_records_notice_minutes_non_neg",
        "VALIDATE CONSTRAINT ck_tardiness_records_minutes_late_non_neg",
        "CREATE TABLE samsara_import_batches",
        "CREATE TABLE performance_archived_drivers",
        "CREATE TABLE samsara_driver_mappings",
        "CREATE TABLE samsara_shift_records",
        "CREATE TABLE samsara_shift_revisions",
        "CREATE TABLE samsara_driver_summaries",
        "CREATE TABLE samsara_hub_summaries",
        "CREATE TABLE performance_exceptions",
        "CREATE TABLE performance_exception_audit_logs",
        "CREATE TABLE driver_coaching_records",
        "CREATE TABLE performance_review_snapshots",
        "CREATE TABLE ranking_snapshots",
        "JSONB",
        "CREATE UNIQUE INDEX uq_samsara_import_batches_active_committed",
        "WHERE status = 'committed'",
        "CREATE UNIQUE INDEX uq_perf_archived_drivers_samsara_id",
        "WHERE samsara_driver_id IS NOT NULL",
        "CREATE UNIQUE INDEX uq_samsara_shift_records_samsara_id",
        "WHERE samsara_shift_id IS NOT NULL",
        _REV_0005,
    ):
        assert expected in upgrade_sql_1, f"Missing expected SQL token: {expected!r}"

    # Deltas-only & invariants
    assert "DROP TABLE" not in upgrade_sql_1
    assert "CREATE TABLE ranking_policy_configs" not in upgrade_sql_1
    assert "CREATE TABLE call_out_records" not in upgrade_sql_1
    assert "CREATE TABLE tardiness_records" not in upgrade_sql_1
    assert "REFERENCES driver_profiles" not in upgrade_sql_1
    assert "ON DELETE CASCADE" not in upgrade_sql_1

    command.downgrade(cfg, f"{_REV_0005}:{_REV_0004}", sql=True)
    downgrade_sql_1 = capsys.readouterr().out
    command.downgrade(cfg, f"{_REV_0005}:{_REV_0004}", sql=True)
    downgrade_sql_2 = capsys.readouterr().out
    assert downgrade_sql_1 == downgrade_sql_2

    for expected in (
        "SET lock_timeout = '5s'",
        "SET statement_timeout = '30s'",
        "DROP TABLE ranking_snapshots",
        "DROP TABLE performance_review_snapshots",
        "DROP TABLE driver_coaching_records",
        "DROP TABLE performance_exception_audit_logs",
        "DROP TABLE performance_exceptions",
        "DROP TABLE samsara_hub_summaries",
        "DROP TABLE samsara_driver_summaries",
        "DROP TABLE samsara_shift_revisions",
        "DROP TABLE samsara_shift_records",
        "DROP TABLE samsara_driver_mappings",
        "DROP TABLE performance_archived_drivers",
        "DROP TABLE samsara_import_batches",
        "DROP CONSTRAINT ck_tardiness_records_minutes_late_non_neg",
        "DROP CONSTRAINT ck_call_out_records_notice_minutes_non_neg",
        "DROP CONSTRAINT ck_ranking_policy_driving_target_pos",
        "DROP COLUMN use_scorecard_ranking_inputs",
        _REV_0004,
    ):
        assert expected in downgrade_sql_1, (
            f"Missing expected downgrade SQL: {expected!r}"
        )

    # Verify dependency-reversed drop ordering (children before parents)
    assert downgrade_sql_1.index(
        "DROP TABLE ranking_snapshots"
    ) < downgrade_sql_1.index("DROP TABLE samsara_import_batches")
    assert downgrade_sql_1.index(
        "DROP TABLE performance_exception_audit_logs"
    ) < downgrade_sql_1.index("DROP TABLE performance_exceptions")
    assert downgrade_sql_1.index(
        "DROP TABLE performance_exceptions"
    ) < downgrade_sql_1.index("DROP TABLE samsara_shift_records")
    assert downgrade_sql_1.index(
        "DROP TABLE samsara_shift_records"
    ) < downgrade_sql_1.index("DROP TABLE samsara_import_batches")
    assert downgrade_sql_1.index(
        "DROP TABLE samsara_driver_mappings"
    ) < downgrade_sql_1.index("DROP TABLE performance_archived_drivers")
    assert downgrade_sql_1.index(
        "DROP TABLE performance_review_snapshots"
    ) < downgrade_sql_1.index("DROP TABLE driver_coaching_records")

    # Never drops untouched 0004 tables
    for preserved_tbl in _RANKING_TABLES | {
        "driver_profiles",
        "call_out_records",
        "tardiness_records",
    }:
        assert f"DROP TABLE {preserved_tbl}" not in downgrade_sql_1


def test_alembic_0005_sqlite_backup_and_restore_proof(tmp_path: Path) -> None:
    """
    Actual database backup & restore proof on SQLite:
    1. Populate 0004 + 0005 state.
    2. Take a real `sqlite3.Connection.backup()` copy.
    3. Destructively downgrade live DB `0005 -> 0004` (confirming 0005 data is dropped).
    4. Restore from backup into a fresh DB and verify revision, row counts, values, and constraints.
    """
    live_db = tmp_path / "live_0005.db"
    backup_db = tmp_path / "backup_0005.db"
    restored_db = tmp_path / "restored_0005.db"

    live_sync = f"sqlite:///{live_db.as_posix()}"
    live_async = f"sqlite+aiosqlite:///{live_db.as_posix()}"
    live_cfg = _make_alembic_config(live_async)

    command.upgrade(live_cfg, "head")

    async def _populate(url: str) -> None:
        eng = create_async_engine(url)
        try:
            async with AsyncSession(eng, expire_on_commit=False) as session:
                session.add_all(
                    [
                        DriverProfileORM(
                            name="Alex", shift_type="Morning", status="Active"
                        ),
                        db_mod.RankingPolicyConfigORM(
                            id=1,
                            use_scorecard_ranking_inputs=True,
                            driving_target_minutes=405,
                            morning_shift_start_time=time(5, 30),
                            shift_midpoint_cutoff_time=time(11, 45),
                            afternoon_shift_start_time=time(14, 0),
                            scorecard_drive_weight=Decimal("45.0000"),
                            scorecard_on_time_weight=Decimal("35.0000"),
                            scorecard_speed_weight=Decimal("20.0000"),
                        ),
                        db_mod.CallOutRecordORM(
                            week_of="2026-12-06",
                            day_idx=0,
                            day_label="Sun 12/06",
                            calendar_date="2026-12-06",
                            vehicle="102",
                            shift="Morning",
                            driver="Alex",
                            notice_minutes=45,
                            notes="Backup test callout",
                        ),
                    ]
                )
                batch = db_mod.SamsaraImportBatchORM(
                    status="committed",
                    window_start_date=date(2026, 12, 9),
                    window_end_date=date(2026, 12, 22),
                    source_basenames_json=["shifts.csv"],
                    file_sha256_hashes_json={"shifts.csv": "deadbeef"},
                    content_set_digest="sha256:backup-proof",
                    reconciliation_json={"matched": 1},
                    inserted_shift_count=1,
                    preview_digest="sha256:backup-prev",
                    yellow_acknowledgements_json={"ack": True},
                    actor="lead@example.com",
                    committed_at=datetime(2026, 12, 23, 18, 0, tzinfo=UTC),
                )
                session.add(batch)
                await session.flush()
                session.add(
                    db_mod.SamsaraShiftRecordORM(
                        canonical_driver_key="scheduler:alex",
                        shift_date=date(2026, 12, 9),
                        driving_seconds=23400,
                        speeding_seconds=30,
                        speed_tracked_seconds=23000,
                        samsara_shift_id="backup-shift-1",
                        natural_shift_key="scheduler:alex|2026-12-09|backup",
                        source_import_batch_id=batch.id,
                        last_updated_batch_id=batch.id,
                    )
                )
                await session.commit()
        finally:
            await eng.dispose()

    asyncio.run(_populate(live_async))

    # 2. Take a real SQLite binary backup via sqlite3.Connection.backup()
    src_conn = sqlite3.connect(live_db)
    bkp_conn = sqlite3.connect(backup_db)
    try:
        src_conn.backup(bkp_conn)
    finally:
        bkp_conn.close()
        src_conn.close()

    # 3. Simulate destructive downgrade on live DB
    command.downgrade(live_cfg, _REV_0004)
    eng = _create_sqlite_engine_with_fk_enforcement(live_sync)
    try:
        assert "samsara_shift_records" not in set(inspect(eng).get_table_names())
    finally:
        eng.dispose()

    # 4. Restore backup into a brand-new DB file and verify full state + constraint enforcement
    bkp_read = sqlite3.connect(backup_db)
    dst_conn = sqlite3.connect(restored_db)
    try:
        bkp_read.backup(dst_conn)
    finally:
        dst_conn.close()
        bkp_read.close()

    restored_sync = f"sqlite:///{restored_db.as_posix()}"
    _assert_full_orm_metadata_parity_sqlite(restored_sync)

    eng = _create_sqlite_engine_with_fk_enforcement(restored_sync)
    try:
        with eng.connect() as conn:
            assert (
                conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar_one()
                == _REV_0005
            )
            assert conn.execute(
                text(
                    "SELECT use_scorecard_ranking_inputs, driving_target_minutes "
                    "FROM ranking_policy_configs WHERE id = 1"
                )
            ).one() == (1, 405)
            assert (
                conn.execute(
                    text(
                        "SELECT notice_minutes FROM call_out_records WHERE driver = 'Alex'"
                    )
                ).scalar_one()
                == 45
            )
            assert conn.execute(
                text(
                    "SELECT canonical_driver_key, driving_seconds, samsara_shift_id "
                    "FROM samsara_shift_records"
                )
            ).one() == ("scheduler:alex", 23400, "backup-shift-1")

        # Constraints & partial unique indexes still enforce in restored DB
        with pytest.raises(IntegrityError), eng.begin() as conn:
            conn.execute(
                text(
                    "UPDATE call_out_records SET notice_minutes = -5 WHERE driver = 'Alex'"
                )
            )
        with pytest.raises(IntegrityError), eng.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO samsara_import_batches "
                    "(status, window_start_date, window_end_date, content_set_digest, preview_digest, actor) "
                    "VALUES ('committed', '2026-12-09', '2026-12-22', 'sha256:backup-proof', 'dup', 'lead@example.com')"
                )
            )
    finally:
        eng.dispose()
