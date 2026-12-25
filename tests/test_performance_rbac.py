"""Task 39a: Comprehensive server-side RBAC authorization matrix across all privileged surfaces.

Exercises EVERY privileged store, service, import/preview/reversal, ranking/comparison,
attendance/board, and performance navigation entry point directly against an isolated
in-memory async SQLite database and real `src/` modules (zero mocked local `src/`
collaborators, zero ambient DB fallback, synthetic data only).

Role contexts parameterized on every surface:
1. `absent_none` — `auth_context=None` WITH a populated Manager `st.session_state`
   (proves fail-closed enforcement with zero implicit UI session fallback).
2. `unauthenticated` — `AuthContext.unauthenticated()`.
3. `passcode_driver` — `AuthContext.driver(passcode_version=1)`.
4. `pin_verified_driver` — `AuthContext.driver(passcode_version=1, driver_name="Alice", ...)`.
5. `revoked_manager` — manager authenticated then removed from `DESIGNATED_MANAGER_EMAILS`
   (resolved via `get_current_auth_context` -> denied; plus direct `verify_allowlist=True`).
6. `downgraded_manager_to_driver` — manager authenticated alongside passcode then demoted
   via `logout_manager()` -> direct calls fail closed.
7. `authorized_manager` — positive control proving the EXACT same entry points succeed.

Strict proofs on every denied call:
- Raises `AuthorizationError` (or returns safe denied sentinel on UI render wrappers).
- Executes ZERO SQL statements (`before_cursor_execute` SQL counter == 0).
- Leaves EVERY table row count across `Base.metadata.sorted_tables` unchanged.
- Leaves `get_samsara_import_cache_epoch()` unchanged.
"""

from __future__ import annotations

import csv
import io
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any
from unittest.mock import patch

import pytest
import streamlit as st
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

import src.attendance_service as att_mod
import src.board_actions as board_mod
import src.performance_service as perf_svc
import src.performance_store as perf_store
import src.ranking_history_store as rank_hist
import src.ranking_store as rank_store
import src.samsara_import_service as sam_svc
import src.samsara_import_store as sam_store
import src.samsara_preview as sam_prev
import src.samsara_reversal as sam_rev
import src.schedule_ledger_store as ledger_store
import src.scorecard_comparison as sc_cmp
import src.swap_routes as swap_mod
import src.ui.performance_tab as perf_tab
from src.auth import (
    MANAGER_PERFORMANCE_SESSION_KEYS,
    MANAGER_RANKING_SESSION_KEYS,
    SESSION_MANAGER_EMAIL_KEY,
    SESSION_PASSCODE_VERIFIED_KEY,
    SESSION_PASSCODE_VERSION_KEY,
    AuthContext,
    AuthorizationError,
    authenticate_manager,
    get_current_auth_context,
    logout_manager,
    require_explicit_manager,
)
from src.auth_store import ensure_app_passcode_seeded, set_driver_pin_if_unset
from src.database import (
    DRAFT_SANDBOX_META_ID,
    PAYLOAD_JSON_KEY,
    ActiveScheduleMetadataORM,
    Base,
    SamsaraShiftRevisionORM,
)
from src.history_store import save_persistent_app_state
from src.models import (
    CycleDateConfig,
    DriverProfile,
    ScheduleResult,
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
)
from src.ranking_engine import RankingMetricSpec, RankingPolicyConfig
from src.ranking_history_store import CAUSE_POLICY_UPDATE
from src.samsara_csv import RawCsvUpload
from src.samsara_import_service import (
    SamsaraImportAcknowledgement,
    get_samsara_import_cache_epoch,
)
from src.serialization import _serialize_schedule_result
from tests.conftest import AttrDict

_MGR_EMAIL = "fleet.manager@example.com"
_MGR_EMAIL_ALT = "dispatch.lead@example.com"
_REVOKED_MGR_EMAIL = "revoked.manager@example.com"
_MGR_PIN = "556677"

_WINDOW = DateWindow(start_date=date(2026, 12, 9), end_date=date(2026, 12, 22))
_AS_OF = date(2026, 12, 22)
_CYCLE_START = date(2026, 12, 9)

_DENIED_ROLE_LABELS: tuple[str, ...] = (
    "absent_none",
    "unauthenticated",
    "passcode_driver",
    "pin_verified_driver",
    "revoked_manager",
    "downgraded_manager_to_driver",
)

_ALL_ROLE_LABELS: tuple[str, ...] = (
    *_DENIED_ROLE_LABELS,
    "authorized_manager",
)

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


def _make_csv2_upload(
    *,
    driver_name: str = "Alice",
    shift_date: str = "2026-12-10",
    driver_id: str = "DRV-SYNTH-1",
    shift_id: str = "SH-SYNTH-1001",
    filename: str = "shift_records_batch.csv",
) -> RawCsvUpload:
    """Builds a minimal valid synthetic CSV 2 upload (zero real PII)."""
    row = [
        driver_name,
        shift_date,
        f"{shift_date}T06:00:00-08:00",
        f"{shift_date}T06:10:00-08:00",
        f"{shift_date}T12:40:00-08:00",
        f"{shift_date}T13:34:00-08:00",
        "06:30",
        "07:34",
        "01:04",
        "00:02",
        "0.51%",
        "Yes",
        "100 Synthetic Way",
        "200 Synthetic Ave",
        "",
        driver_id,
        shift_id,
        "06:30",
    ]
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(_CSV2_HEADERS)
    writer.writerow(row)
    return RawCsvUpload(filename=filename, content=buf.getvalue().encode("utf-8"))


def _make_synthetic_schedule() -> tuple[
    list[VehicleSpec],
    list[DriverProfile],
    SystemConstraintParams,
    CycleDateConfig,
    SolverConfig,
    ScheduleResult,
]:
    """Creates a small, fully synthetic 2-vehicle / 4-driver schedule."""
    fleet = [
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=1),
        VehicleSpec(vehicle_id="103", status="Active", shifts_per_day=2, crew_size=1),
    ]
    drivers = [
        DriverProfile(
            name="Alice",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
        ),
        DriverProfile(
            name="Bob",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
        ),
        DriverProfile(
            name="Casey",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
        ),
        DriverProfile(
            name="Dana",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
        ),
    ]
    sys_params = SystemConstraintParams()
    cycle_dates = CycleDateConfig(week1_start=_CYCLE_START, cycle_length_days=14)
    config = SolverConfig()
    grid_lookup: dict[tuple[int, str, str], str] = {
        (0, "102", "Morning"): "Alice",
        (0, "103", "Morning"): "Bob",
        (0, "102", "Afternoon"): "Casey",
        (0, "103", "Afternoon"): "Dana",
        (1, "102", "Morning"): "Alice",
        (1, "103", "Morning"): "Bob",
        (1, "102", "Afternoon"): "Casey",
        (1, "103", "Afternoon"): "OPEN SHIFT",
        (2, "102", "Morning"): "Alice",
        (2, "103", "Morning"): "Bob",
        (2, "102", "Afternoon"): "Casey",
        (2, "103", "Afternoon"): "Dana",
    }
    driver_lookup: dict[tuple[str, int], tuple[str, str]] = {
        ("Alice", 0): ("Morning", "102"),
        ("Bob", 0): ("Morning", "103"),
        ("Casey", 0): ("Afternoon", "102"),
        ("Dana", 0): ("Afternoon", "103"),
        ("Alice", 1): ("Morning", "102"),
        ("Bob", 1): ("Morning", "103"),
        ("Casey", 1): ("Afternoon", "102"),
        ("Alice", 2): ("Morning", "102"),
        ("Bob", 2): ("Morning", "103"),
        ("Casey", 2): ("Afternoon", "102"),
        ("Dana", 2): ("Afternoon", "103"),
    }
    res = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.01,
        fleet=fleet,
        system_params=sys_params,
        cycle_dates=cycle_dates,
        driver_profiles=drivers,
        assignments=[],
        grid_lookup=grid_lookup,
        driver_lookup=driver_lookup,
        config=config,
    )
    return fleet, drivers, sys_params, cycle_dates, config, res


class _RbacAuditHarness:
    """Tracks SQL statement counts via `before_cursor_execute` and full-schema row counts."""

    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine
        self.session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
            bind=engine, class_=AsyncSession, expire_on_commit=False
        )
        self.sql_statements: list[str] = []
        self._counting_enabled: bool = True
        event.listen(
            engine.sync_engine, "before_cursor_execute", self._on_cursor_execute
        )

    def _on_cursor_execute(
        self,
        _conn: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        if self._counting_enabled:
            self.sql_statements.append(statement)

    def detach(self) -> None:
        if event.contains(
            self.engine.sync_engine, "before_cursor_execute", self._on_cursor_execute
        ):
            event.remove(
                self.engine.sync_engine,
                "before_cursor_execute",
                self._on_cursor_execute,
            )

    def reset_sql_counter(self) -> None:
        self.sql_statements.clear()

    async def snapshot_all_table_counts(self) -> dict[str, int]:
        """Returns exact row counts for EVERY table in `Base.metadata.sorted_tables`."""
        prev = self._counting_enabled
        self._counting_enabled = False
        try:
            counts: dict[str, int] = {}
            async with self.session_factory() as db:
                for table in Base.metadata.sorted_tables:
                    cnt = await db.scalar(select(func.count()).select_from(table))
                    counts[table.name] = int(cnt or 0)
            return counts
        finally:
            self._counting_enabled = prev

    async def assert_denied_async(
        self,
        op: Callable[[], Awaitable[Any]],
        *,
        label: str,
        allow_auth_version_select: bool = False,
    ) -> None:
        """Proves an async entry point fails closed with 0 SQL (or auth-version read only),
        0 mutations, and unchanged epoch."""
        before_counts = await self.snapshot_all_table_counts()
        before_epoch = get_samsara_import_cache_epoch()
        self.reset_sql_counter()
        with pytest.raises(AuthorizationError):
            await op()
        if allow_auth_version_select:
            # `build_board_payload_verified` performs live read-only auth-version
            # verification against `app_security_settings` and (for PIN-verified drivers)
            # `driver_pins` / active `driver_profiles` before rejecting `manager_edit`.
            allowed_auth_tables = (
                "app_security_settings",
                "driver_pins",
                "driver_profiles",
                "driver_unavailable_days",
                "driver_preferred_vehicles",
                "driver_available_weekdays",
            )
            non_auth_sql = [
                stmt
                for stmt in self.sql_statements
                if not (
                    stmt.lstrip().upper().startswith("SELECT")
                    and any(tbl in stmt for tbl in allowed_auth_tables)
                )
            ]
            assert non_auth_sql == [], (
                f"{label}: expected only read-only auth-verification SELECTs "
                f"on denied call, executed: {non_auth_sql[:3]}"
            )
        else:
            assert self.sql_statements == [], (
                f"{label}: expected 0 SQL statements on denied call, executed "
                f"{len(self.sql_statements)}: {self.sql_statements[:3]}"
            )
        assert get_samsara_import_cache_epoch() == before_epoch, (
            f"{label}: samsara import cache epoch changed on denied call"
        )
        after_counts = await self.snapshot_all_table_counts()
        assert after_counts == before_counts, (
            f"{label}: DB table counts mutated on denied call: "
            f"before={before_counts}, after={after_counts}"
        )

    async def assert_denied_sync(
        self,
        op: Callable[[], Any],
        *,
        label: str,
    ) -> None:
        """Proves a sync entry point fails closed with 0 SQL, 0 mutations, and unchanged epoch."""
        before_counts = await self.snapshot_all_table_counts()
        before_epoch = get_samsara_import_cache_epoch()
        self.reset_sql_counter()
        with pytest.raises(AuthorizationError):
            op()
        assert self.sql_statements == [], (
            f"{label}: expected 0 SQL statements on denied call, executed "
            f"{len(self.sql_statements)}"
        )
        assert get_samsara_import_cache_epoch() == before_epoch
        after_counts = await self.snapshot_all_table_counts()
        assert after_counts == before_counts


@dataclass
class _SeededRbacState:
    harness: _RbacAuditHarness
    drivers: list[DriverProfile]
    schedule_result: ScheduleResult
    alice_key: str
    bob_key: str
    exception_id: int
    coaching_id: int
    review_snapshot_id: int
    committed_batch_id: int
    ranking_snapshot_id: int
    ranking_snapshot_event_id: str
    callout_id: int
    tardiness_id: int
    draft_saved_at: datetime
    live_version_token: str | None


async def _seed_rbac_database(engine: AsyncEngine) -> _SeededRbacState:
    """Seeds an isolated SQLite DB using ONLY real `src/` modules under Manager auth."""
    harness = _RbacAuditHarness(engine)
    mgr_ctx = AuthContext.manager(_MGR_EMAIL, passcode_version=1)
    fleet, drivers, sys_params, cycle_dates, config, res = _make_synthetic_schedule()
    alice_ident = CanonicalDriverIdentity.for_scheduler("Alice")
    bob_ident = CanonicalDriverIdentity.for_scheduler("Bob")

    async with harness.session_factory() as db:
        await ensure_app_passcode_seeded("synth-gate-pass", session=db)
        await save_persistent_app_state(
            fleet,
            drivers,
            sys_params,
            cycle_dates,
            config,
            res,
            session=db,
            auth_context=mgr_ctx,
        )
        await set_driver_pin_if_unset("Alice", "4821", session=db)

        # Seed Draft Sandbox (`id=2`) for board_actions tests
        import json

        draft_saved_at = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
        db.add(
            ActiveScheduleMetadataORM(
                id=DRAFT_SANDBOX_META_ID,
                status="DRAFT: Synthetic Sandbox",
                grid_lookup_serialized={
                    PAYLOAD_JSON_KEY: json.dumps(
                        _serialize_schedule_result(res, block_label="Synthetic Draft")
                    )
                },
                driver_lookup_serialized={},
                saved_at=draft_saved_at,
            )
        )

        # Seed default ranking policy, metrics, custom value, override, and initial snapshot
        await rank_store.seed_default_ranking_metrics(auth_context=mgr_ctx, session=db)
        await rank_store.upsert_ranking_metric(
            RankingMetricSpec(
                metric_key="synth_score",
                display_name="Synthetic Score",
                weight=0.2,
                direction="higher_is_better",
                is_active=True,
                is_builtin=False,
            ),
            auth_context=mgr_ctx,
            drivers=drivers,
            as_of_date=_AS_OF,
            session=db,
        )
        await rank_store.upsert_driver_ranking_value(
            "Alice",
            "synth_score",
            92.5,
            auth_context=mgr_ctx,
            drivers=drivers,
            as_of_date=_AS_OF,
            session=db,
        )
        await rank_store.upsert_driver_rank_override(
            "Alice",
            1,
            "Synthetic lead benchmark",
            auth_context=mgr_ctx,
            drivers=drivers,
            as_of_date=_AS_OF,
            session=db,
        )
        snap = await rank_hist.append_ranking_snapshot_in_session(
            db,
            cause=CAUSE_POLICY_UPDATE,
            auth_context=mgr_ctx,
            drivers=drivers,
            as_of_date=_AS_OF,
            event_id="seed-rbac-snap-001",
        )

        # Seed Performance Exception, Coaching Record, Review Snapshot
        exc_dto = await perf_store.create_performance_exception_in_session(
            db,
            driver_identity=alice_ident,
            shift_date=date(2026, 12, 10),
            category=PerformanceExceptionCategory.VEHICLE_FAILURE,
            notes="Seed synthetic mechanical check",
            auth_context=mgr_ctx,
        )
        coach_dto = await perf_store.create_coaching_record_in_session(
            db,
            driver_identity=alice_ident,
            coaching_date=date(2026, 12, 11),
            agreed_objectives="Maintain target route cadence",
            manager_notes="Synthetic seed note",
            auth_context=mgr_ctx,
        )
        review_dto = await perf_store.create_review_snapshot_in_session(
            db,
            driver_identity=alice_ident,
            as_of_date=_AS_OF,
            window=_WINDOW,
            kpi_payload={"drive_time_avg_seconds": 23400},
            eligibility_payload={"tier": 1},
            coaching_record_id=coach_dto.coaching_id,
            auth_context=mgr_ctx,
        )

        # Seed Tardiness + Call-Out rows with optional timing details
        tardy = await att_mod._db_record_tardiness(
            "2026-12-10",
            "Alice",
            "102",
            "Morning",
            day_idx=1,
            day_label="Thu 10th",
            week_of=_CYCLE_START.isoformat(),
            notes="Seed tardy",
            is_excused=False,
            scheduled_start_time=datetime(2026, 12, 10, 14, 0, tzinfo=UTC),
            actual_arrival_time=datetime(2026, 12, 10, 14, 12, tzinfo=UTC),
            minutes_late=12,
            session=db,
            auth_context=mgr_ctx,
        )
        callout = await swap_mod._execute_update_call_out_excused(
            None,
            is_excused=False,
            incident_category="unexcused_callout",
            notes="Seed callout",
            scheduled_start_time=datetime(2026, 12, 11, 14, 0, tzinfo=UTC),
            cancelled_at=datetime(2026, 12, 11, 13, 15, tzinfo=UTC),
            notice_minutes=45,
            calendar_date="2026-12-11",
            driver_name="Bob",
            vehicle_id="103",
            shift="Morning",
            day_idx=2,
            day_label="Fri 11th",
            week_of=_CYCLE_START.isoformat(),
            session=db,
            auth_context=mgr_ctx,
        )
        live_token = await board_mod.get_live_schedule_version_token(
            auth_context=mgr_ctx, session=db
        )
        await db.commit()

    # Commit one real Samsara import batch via real preview + commit service
    seed_upload = _make_csv2_upload(
        driver_name="Alice",
        shift_date="2026-12-10",
        driver_id="DRV-ALICE-01",
        shift_id="SH-SEED-001",
        filename="seed_batch.csv",
    )
    seed_preview = await sam_prev.build_samsara_import_preview(
        [seed_upload],
        auth_context=mgr_ctx,
        selected_window=_WINDOW,
        drivers=drivers,
        as_of_date=_AS_OF,
        session_factory=harness.session_factory,
    )
    seed_ack = SamsaraImportAcknowledgement(
        reviewed_preview_fingerprint=seed_preview.preview.preview_fingerprint,
        explicitly_acknowledged=bool(seed_preview.preview.yellow_count > 0),
        acknowledged_yellow_issue_ids=seed_preview.preview.yellow_issue_ids,
    )
    seed_commit = await sam_svc.commit_samsara_import(
        [seed_upload],
        acknowledgement=seed_ack,
        auth_context=mgr_ctx,
        selected_window=_WINDOW,
        drivers=drivers,
        as_of_date=_AS_OF,
        session_factory=harness.session_factory,
    )
    assert seed_commit.batch_id is not None

    assert exc_dto.exception_id is not None
    assert coach_dto.coaching_id is not None
    assert review_dto.snapshot_id is not None
    assert snap.snapshot_id is not None

    return _SeededRbacState(
        harness=harness,
        drivers=drivers,
        schedule_result=res,
        alice_key=alice_ident.canonical_key,
        bob_key=bob_ident.canonical_key,
        exception_id=exc_dto.exception_id,
        coaching_id=coach_dto.coaching_id,
        review_snapshot_id=review_dto.snapshot_id,
        committed_batch_id=seed_commit.batch_id,
        ranking_snapshot_id=snap.snapshot_id,
        ranking_snapshot_event_id=snap.event_id,
        callout_id=int(callout.id),
        tardiness_id=int(tardy["id"]),
        draft_saved_at=draft_saved_at,
        live_version_token=live_token,
    )


def _resolve_role_context(
    role_label: str,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[AuthContext | None, bool, AttrDict]:
    """Constructs one of the 7 parameterized role contexts plus a Streamlit session_state.

    For `absent_none`, deliberately populates `st.session_state` with valid Manager
    credentials AND sets valid Manager env vars so every fail-closed check proves it
    NEVER inherits ambient UI session state when `auth_context is None`.
    """
    monkeypatch.setenv(
        "DESIGNATED_MANAGER_EMAILS",
        f"{_MGR_EMAIL},{_MGR_EMAIL_ALT}",
    )
    monkeypatch.setenv("MANAGER_PIN", _MGR_PIN)
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")

    session_state = AttrDict()

    if role_label == "absent_none":
        session_state[SESSION_MANAGER_EMAIL_KEY] = _MGR_EMAIL
        session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
        session_state[SESSION_PASSCODE_VERSION_KEY] = 1
        session_state["is_manager_mode"] = True
        session_state["performance_overview_cache"] = {"canary": True}
        monkeypatch.setattr(st, "session_state", session_state)
        assert get_current_auth_context(session_state=session_state).is_manager is True
        return None, False, session_state

    if role_label == "unauthenticated":
        monkeypatch.setattr(st, "session_state", session_state)
        return AuthContext.unauthenticated(), False, session_state

    if role_label == "passcode_driver":
        session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
        session_state[SESSION_PASSCODE_VERSION_KEY] = 1
        monkeypatch.setattr(st, "session_state", session_state)
        return AuthContext.driver(passcode_version=1), False, session_state

    if role_label == "pin_verified_driver":
        session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
        session_state[SESSION_PASSCODE_VERSION_KEY] = 1
        monkeypatch.setattr(st, "session_state", session_state)
        return (
            AuthContext.driver(
                passcode_version=1,
                driver_name="Alice",
                driver_pin_verified=True,
                driver_pin_version=1,
            ),
            False,
            session_state,
        )

    if role_label == "revoked_manager":
        # Authenticate while email is allowlisted, then revoke from DESIGNATED_MANAGER_EMAILS
        monkeypatch.setenv(
            "DESIGNATED_MANAGER_EMAILS",
            f"{_MGR_EMAIL},{_REVOKED_MGR_EMAIL}",
        )
        ok, _ = authenticate_manager(
            _REVOKED_MGR_EMAIL, _MGR_PIN, session_state=session_state
        )
        assert ok is True
        assert get_current_auth_context(session_state=session_state).is_manager is True

        # Revoke manager email from allowlist -> live auth resolution MUST deny
        monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", _MGR_EMAIL_ALT)
        monkeypatch.setattr(st, "session_state", session_state)
        revoked_ctx = get_current_auth_context(session_state=session_state)
        assert revoked_ctx.is_manager is False
        return revoked_ctx, False, session_state

    if role_label == "downgraded_manager_to_driver":
        session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
        session_state[SESSION_PASSCODE_VERSION_KEY] = 1
        ok, _ = authenticate_manager(_MGR_EMAIL, _MGR_PIN, session_state=session_state)
        assert ok is True
        assert get_current_auth_context(session_state=session_state).is_manager is True

        # Downgrade Manager -> Driver via logout_manager()
        logout_manager(session_state=session_state)
        monkeypatch.setattr(st, "session_state", session_state)
        demoted_ctx = get_current_auth_context(session_state=session_state)
        assert demoted_ctx.is_driver is True
        assert demoted_ctx.is_manager is False
        return demoted_ctx, False, session_state

    if role_label == "authorized_manager":
        session_state[SESSION_MANAGER_EMAIL_KEY] = _MGR_EMAIL
        session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
        session_state[SESSION_PASSCODE_VERSION_KEY] = 1
        monkeypatch.setattr(st, "session_state", session_state)
        return (
            AuthContext.manager(_MGR_EMAIL, passcode_version=1),
            True,
            session_state,
        )

    raise AssertionError(f"Unknown role_label: {role_label!r}")


# ==============================================================================
# 0. REVOKED MANAGER ALLOWLIST & DOWNGRADE TRANSITION PROOFS
# ==============================================================================


def test_require_explicit_manager_revoked_allowlist_and_stale_passcode_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verifies `require_explicit_manager` denies absent, non-AuthContext, revoked allowlist,
    missing PIN, invalid allowlist, and stale passcode_version while allowing valid Manager."""
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", f"{_MGR_EMAIL},{_MGR_EMAIL_ALT}")
    monkeypatch.setenv("MANAGER_PIN", _MGR_PIN)
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")

    valid_mgr = AuthContext.manager(_MGR_EMAIL, passcode_version=2)
    revoked_mgr = AuthContext.manager(_REVOKED_MGR_EMAIL, passcode_version=2)

    # Positive control
    resolved = require_explicit_manager(
        valid_mgr, current_passcode_version=2, verify_allowlist=True
    )
    assert resolved == valid_mgr

    # Absent or non-AuthContext forged objects fail closed
    for bad_ctx in (
        None,
        {"role": "manager", "manager_email": _MGR_EMAIL},
        "manager",
        True,
    ):
        with pytest.raises(AuthorizationError):
            require_explicit_manager(bad_ctx)  # type: ignore[arg-type]

    # Revoked manager email removed from DESIGNATED_MANAGER_EMAILS fails verify_allowlist
    with pytest.raises(AuthorizationError, match="no longer authorized"):
        require_explicit_manager(revoked_mgr, verify_allowlist=True)

    # Stale or missing passcode_version fails when current_passcode_version is enforced
    with pytest.raises(AuthorizationError, match="expired or been revoked"):
        require_explicit_manager(valid_mgr, current_passcode_version=3)
    with pytest.raises(AuthorizationError, match="expired or been revoked"):
        require_explicit_manager(
            AuthContext.manager(_MGR_EMAIL, passcode_version=None),
            current_passcode_version=2,
        )

    # Invalid / empty allowlist or missing MANAGER_PIN fails closed
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "   ,  ")
    with pytest.raises(AuthorizationError):
        require_explicit_manager(valid_mgr, verify_allowlist=True)

    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", _MGR_EMAIL)
    monkeypatch.delenv("MANAGER_PIN", raising=False)
    with pytest.raises(AuthorizationError):
        require_explicit_manager(valid_mgr, verify_allowlist=True)


def test_logout_manager_downgrade_purges_all_performance_and_ranking_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verifies Manager -> Driver downgrade purges all performance, Samsara, scorecard,
    coaching, exception, and ranking session keys and revokes manager AuthContext."""
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", _MGR_EMAIL)
    monkeypatch.setenv("MANAGER_PIN", _MGR_PIN)
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")

    state = AttrDict()
    state[SESSION_PASSCODE_VERIFIED_KEY] = True
    state[SESSION_PASSCODE_VERSION_KEY] = 1
    ok, _ = authenticate_manager(_MGR_EMAIL, _MGR_PIN, session_state=state)
    assert ok is True

    # Populate canonical + dynamic performance & ranking keys
    for key in MANAGER_PERFORMANCE_SESSION_KEYS:
        state[key] = f"canary-{key}"
    for key in MANAGER_RANKING_SESSION_KEYS:
        state[key] = f"canary-{key}"
    dynamic_keys = (
        "perf_pending_nav_target",
        "perf_active_subview",
        "samsara_batch_detail_99",
        "scorecard_selected_window_mode",
        "coaching_edit_row_1",
        "ranking_shadow_preview_fp",
        "_iboard_attendance_tardy_minutes",
        "quick_log_selected_driver",
    )
    for key in dynamic_keys:
        state[key] = f"dynamic-canary-{key}"

    logout_manager(session_state=state)

    ctx_after = get_current_auth_context(session_state=state)
    assert ctx_after.is_driver is True
    assert ctx_after.is_manager is False

    for key in (
        *MANAGER_PERFORMANCE_SESSION_KEYS,
        *MANAGER_RANKING_SESSION_KEYS,
        *dynamic_keys,
    ):
        assert key not in state, f"Leaked manager key after logout_manager(): {key}"


# ==============================================================================
# 1. GROUP 1: performance_store.py & schedule_ledger_store.py
# ==============================================================================


@pytest.mark.parametrize("role_label", _ALL_ROLE_LABELS)
@pytest.mark.asyncio
async def test_group1_performance_store_and_schedule_ledger_store_rbac_matrix(
    role_label: str,
    async_db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercises all 21 privileged read/write entry points in `src/performance_store.py`
    and `src/schedule_ledger_store.py` across all 7 role contexts."""
    state = await _seed_rbac_database(async_db_engine)
    ctx, expected_allowed, _ = _resolve_role_context(role_label, monkeypatch)
    harness = state.harness

    try:
        async with harness.session_factory() as db:
            if not expected_allowed:
                denied_ops: list[tuple[str, Callable[[], Awaitable[Any]]]] = [
                    (
                        "load_schedule_slots_in_session",
                        lambda: ledger_store.load_schedule_slots_in_session(
                            db,
                            start_date=_WINDOW.start_date,
                            end_date=_WINDOW.end_date,
                            auth_context=ctx,
                        ),
                    ),
                    (
                        "load_schedule_and_attendance_in_session",
                        lambda: ledger_store.load_schedule_and_attendance_in_session(
                            db,
                            start_date=_WINDOW.start_date,
                            end_date=_WINDOW.end_date,
                            auth_context=ctx,
                        ),
                    ),
                    (
                        "get_performance_policy_in_session",
                        lambda: perf_store.get_performance_policy_in_session(
                            db, auth_context=ctx, seed_defaults=True
                        ),
                    ),
                    (
                        "load_performance_data_bundle_in_session",
                        lambda: perf_store.load_performance_data_bundle_in_session(
                            db, window=_WINDOW, auth_context=ctx, as_of_date=_AS_OF
                        ),
                    ),
                    (
                        "load_scorecard_ranking_inputs_in_session",
                        lambda: perf_store.load_scorecard_ranking_inputs_in_session(
                            db,
                            drivers=state.drivers,
                            auth_context=ctx,
                            as_of_date=_AS_OF,
                        ),
                    ),
                    (
                        "list_import_batches_in_session",
                        lambda: perf_store.list_import_batches_in_session(
                            db, auth_context=ctx
                        ),
                    ),
                    (
                        "list_unified_incidents_in_session",
                        lambda: perf_store.list_unified_incidents_in_session(
                            db, auth_context=ctx, window=_WINDOW
                        ),
                    ),
                    (
                        "create_performance_exception_in_session",
                        lambda: perf_store.create_performance_exception_in_session(
                            db,
                            driver_identity=state.alice_key,
                            shift_date=date(2026, 12, 12),
                            category=PerformanceExceptionCategory.VEHICLE_FAILURE,
                            notes="Unauthorized attempt",
                            auth_context=ctx,
                        ),
                    ),
                    (
                        "append_exception_audit_log_in_session",
                        lambda: perf_store.append_exception_audit_log_in_session(
                            db,
                            exception_id=state.exception_id,
                            action="update",
                            before_payload={"notes": "old"},
                            after_payload={"notes": "tampered"},
                            auth_context=ctx,
                        ),
                    ),
                    (
                        "get_performance_exception_in_session",
                        lambda: perf_store.get_performance_exception_in_session(
                            db, state.exception_id, auth_context=ctx
                        ),
                    ),
                    (
                        "list_performance_exceptions_in_session",
                        lambda: perf_store.list_performance_exceptions_in_session(
                            db, auth_context=ctx, window=_WINDOW
                        ),
                    ),
                    (
                        "list_exception_audit_logs_in_session",
                        lambda: perf_store.list_exception_audit_logs_in_session(
                            db, state.exception_id, auth_context=ctx
                        ),
                    ),
                    (
                        "update_performance_exception_in_session",
                        lambda: perf_store.update_performance_exception_in_session(
                            db,
                            state.exception_id,
                            expected_version=1,
                            notes="Unauthorized edit",
                            auth_context=ctx,
                        ),
                    ),
                    (
                        "soft_delete_performance_exception_in_session",
                        lambda: perf_store.soft_delete_performance_exception_in_session(
                            db,
                            state.exception_id,
                            expected_version=1,
                            notes="Unauthorized delete",
                            auth_context=ctx,
                        ),
                    ),
                    (
                        "create_coaching_record_in_session",
                        lambda: perf_store.create_coaching_record_in_session(
                            db,
                            driver_identity=state.alice_key,
                            coaching_date=date(2026, 12, 12),
                            agreed_objectives="Unauthorized coaching",
                            auth_context=ctx,
                        ),
                    ),
                    (
                        "get_coaching_record_in_session",
                        lambda: perf_store.get_coaching_record_in_session(
                            db, state.coaching_id, auth_context=ctx
                        ),
                    ),
                    (
                        "list_coaching_records_in_session",
                        lambda: perf_store.list_coaching_records_in_session(
                            db, auth_context=ctx
                        ),
                    ),
                    (
                        "update_coaching_record_in_session",
                        lambda: perf_store.update_coaching_record_in_session(
                            db,
                            state.coaching_id,
                            expected_version=1,
                            status=CoachingStatus.COMPLETED,
                            auth_context=ctx,
                        ),
                    ),
                    (
                        "create_review_snapshot_in_session",
                        lambda: perf_store.create_review_snapshot_in_session(
                            db,
                            driver_identity=state.alice_key,
                            as_of_date=_AS_OF,
                            window=_WINDOW,
                            kpi_payload={"drive": 1},
                            eligibility_payload={"tier": 1},
                            auth_context=ctx,
                        ),
                    ),
                    (
                        "get_review_snapshot_in_session",
                        lambda: perf_store.get_review_snapshot_in_session(
                            db, state.review_snapshot_id, auth_context=ctx
                        ),
                    ),
                    (
                        "list_review_snapshots_in_session",
                        lambda: perf_store.list_review_snapshots_in_session(
                            db, auth_context=ctx
                        ),
                    ),
                ]
                for op_name, op_fn in denied_ops:
                    await harness.assert_denied_async(
                        op_fn, label=f"[{role_label}] {op_name}"
                    )
            else:
                # Positive control: every single entry point succeeds under Manager auth
                slots_snap = await ledger_store.load_schedule_slots_in_session(
                    db,
                    start_date=_WINDOW.start_date,
                    end_date=_WINDOW.end_date,
                    auth_context=ctx,
                )
                assert len(slots_snap.scheduled_slots) >= 1

                ledger_snap = (
                    await ledger_store.load_schedule_and_attendance_in_session(
                        db,
                        start_date=_WINDOW.start_date,
                        end_date=_WINDOW.end_date,
                        auth_context=ctx,
                    )
                )
                assert len(ledger_snap.callout_events_by_slot) >= 1
                assert len(ledger_snap.tardiness_events_by_slot) >= 1

                policy = await perf_store.get_performance_policy_in_session(
                    db, auth_context=ctx
                )
                assert policy.driving_target_seconds > 0

                bundle = await perf_store.load_performance_data_bundle_in_session(
                    db, window=_WINDOW, auth_context=ctx, as_of_date=_AS_OF
                )
                assert len(bundle.current_shifts) >= 1

                (
                    _sc_pol,
                    sc_inputs,
                ) = await perf_store.load_scorecard_ranking_inputs_in_session(
                    db, drivers=state.drivers, auth_context=ctx, as_of_date=_AS_OF
                )
                assert "Alice" in sc_inputs

                batches = await perf_store.list_import_batches_in_session(
                    db, auth_context=ctx
                )
                assert any(b.batch_id == state.committed_batch_id for b in batches)

                unified = await perf_store.list_unified_incidents_in_session(
                    db, auth_context=ctx, window=_WINDOW
                )
                assert len(unified) >= 1

                created_exc = await perf_store.create_performance_exception_in_session(
                    db,
                    driver_identity=state.bob_key,
                    shift_date=date(2026, 12, 12),
                    category=PerformanceExceptionCategory.WEATHER_INTERRUPTION,
                    notes="Authorized create",
                    auth_context=ctx,
                )
                assert created_exc.exception_id is not None
                audit_row = await perf_store.append_exception_audit_log_in_session(
                    db,
                    exception_id=created_exc.exception_id,
                    action="update",
                    before_payload={"notes": "Authorized create"},
                    after_payload={"notes": "Authorized audit"},
                    auth_context=ctx,
                )
                assert audit_row.audit_id is not None
                fetched_exc = await perf_store.get_performance_exception_in_session(
                    db, created_exc.exception_id, auth_context=ctx
                )
                assert fetched_exc is not None
                listed_exc = await perf_store.list_performance_exceptions_in_session(
                    db, auth_context=ctx, window=_WINDOW
                )
                assert len(listed_exc) >= 2
                audits = await perf_store.list_exception_audit_logs_in_session(
                    db, created_exc.exception_id, auth_context=ctx
                )
                assert len(audits) >= 2
                updated_exc = await perf_store.update_performance_exception_in_session(
                    db,
                    created_exc.exception_id,
                    expected_version=1,
                    notes="Authorized edit",
                    auth_context=ctx,
                )
                assert updated_exc.version == 2
                deleted_exc = (
                    await perf_store.soft_delete_performance_exception_in_session(
                        db,
                        created_exc.exception_id,
                        expected_version=2,
                        notes="Authorized remove",
                        auth_context=ctx,
                    )
                )
                assert deleted_exc.is_active is False

                created_coach = await perf_store.create_coaching_record_in_session(
                    db,
                    driver_identity=state.bob_key,
                    coaching_date=date(2026, 12, 13),
                    agreed_objectives="Authorized objective",
                    auth_context=ctx,
                )
                assert created_coach.coaching_id is not None
                fetched_coach = await perf_store.get_coaching_record_in_session(
                    db, created_coach.coaching_id, auth_context=ctx
                )
                assert fetched_coach is not None
                listed_coach = await perf_store.list_coaching_records_in_session(
                    db, auth_context=ctx
                )
                assert len(listed_coach) >= 2
                updated_coach = await perf_store.update_coaching_record_in_session(
                    db,
                    created_coach.coaching_id,
                    expected_version=1,
                    status=CoachingStatus.COMPLETED,
                    auth_context=ctx,
                )
                assert updated_coach.status is CoachingStatus.COMPLETED

                created_rev = await perf_store.create_review_snapshot_in_session(
                    db,
                    driver_identity=state.bob_key,
                    as_of_date=_AS_OF,
                    window=_WINDOW,
                    kpi_payload={"drive_time_avg_seconds": 22000},
                    eligibility_payload={"tier": 1},
                    auth_context=ctx,
                )
                assert created_rev.snapshot_id is not None
                fetched_rev = await perf_store.get_review_snapshot_in_session(
                    db, created_rev.snapshot_id, auth_context=ctx
                )
                assert fetched_rev is not None
                listed_rev = await perf_store.list_review_snapshots_in_session(
                    db, auth_context=ctx
                )
                assert len(listed_rev) >= 2
                await db.commit()
    finally:
        harness.detach()


# ==============================================================================
# 2. GROUP 2: performance_service.py (ALL 22 PUBLIC ENTRY POINTS)
# ==============================================================================


@pytest.mark.parametrize("role_label", _ALL_ROLE_LABELS)
@pytest.mark.asyncio
async def test_group2_performance_service_rbac_matrix(
    role_label: str,
    async_db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercises all 22 public entry points in `src/performance_service.py` across all 7 roles."""
    state = await _seed_rbac_database(async_db_engine)
    ctx, expected_allowed, _ = _resolve_role_context(role_label, monkeypatch)
    harness = state.harness
    sf = harness.session_factory

    try:
        if not expected_allowed:
            denied_ops: list[tuple[str, Callable[[], Awaitable[Any]]]] = [
                (
                    "load_hub_overview",
                    lambda: perf_svc.load_hub_overview(
                        window=_WINDOW,
                        as_of_date=_AS_OF,
                        auth_context=ctx,
                        session_factory=sf,
                    ),
                ),
                (
                    "load_daily_trend_points",
                    lambda: perf_svc.load_daily_trend_points(
                        window=_WINDOW,
                        as_of_date=_AS_OF,
                        auth_context=ctx,
                        session_factory=sf,
                    ),
                ),
                (
                    "load_driver_scorecard",
                    lambda: perf_svc.load_driver_scorecard(
                        state.alice_key,
                        window=_WINDOW,
                        as_of_date=_AS_OF,
                        auth_context=ctx,
                        session_factory=sf,
                    ),
                ),
                (
                    "list_unified_incidents_and_exceptions",
                    lambda: perf_svc.list_unified_incidents_and_exceptions(
                        window=_WINDOW,
                        auth_context=ctx,
                        session_factory=sf,
                    ),
                ),
                (
                    "list_import_batches",
                    lambda: perf_svc.list_import_batches(
                        auth_context=ctx, session_factory=sf
                    ),
                ),
                (
                    "create_performance_exception",
                    lambda: perf_svc.create_performance_exception(
                        driver_identity=state.alice_key,
                        shift_date=date(2026, 12, 12),
                        category=PerformanceExceptionCategory.VEHICLE_FAILURE,
                        auth_context=ctx,
                        session_factory=sf,
                    ),
                ),
                (
                    "get_performance_exception",
                    lambda: perf_svc.get_performance_exception(
                        state.exception_id, auth_context=ctx, session_factory=sf
                    ),
                ),
                (
                    "list_performance_exceptions",
                    lambda: perf_svc.list_performance_exceptions(
                        window=_WINDOW, auth_context=ctx, session_factory=sf
                    ),
                ),
                (
                    "get_performance_exception_audit_logs",
                    lambda: perf_svc.get_performance_exception_audit_logs(
                        state.exception_id, auth_context=ctx, session_factory=sf
                    ),
                ),
                (
                    "update_performance_exception",
                    lambda: perf_svc.update_performance_exception(
                        state.exception_id,
                        expected_version=1,
                        notes="Denied edit",
                        auth_context=ctx,
                        session_factory=sf,
                    ),
                ),
                (
                    "reclassify_performance_exception",
                    lambda: perf_svc.reclassify_performance_exception(
                        state.exception_id,
                        expected_version=1,
                        category=PerformanceExceptionCategory.MANAGEMENT_DIRECTED,
                        auth_context=ctx,
                        session_factory=sf,
                    ),
                ),
                (
                    "soft_delete_performance_exception",
                    lambda: perf_svc.soft_delete_performance_exception(
                        state.exception_id,
                        expected_version=1,
                        auth_context=ctx,
                        session_factory=sf,
                    ),
                ),
                (
                    "reclassify_attendance_incident[callout]",
                    lambda: perf_svc.reclassify_attendance_incident(
                        incident_kind="callout",
                        record_id=state.callout_id,
                        is_excused=True,
                        incident_category="excused_sick",
                        notice_minutes=60,
                        auth_context=ctx,
                        session_factory=sf,
                    ),
                ),
                (
                    "reclassify_attendance_incident[tardiness]",
                    lambda: perf_svc.reclassify_attendance_incident(
                        incident_kind="tardiness",
                        record_id=state.tardiness_id,
                        is_excused=True,
                        incident_category="excused_tardy",
                        minutes_late=5,
                        auth_context=ctx,
                        session_factory=sf,
                    ),
                ),
                (
                    "create_coaching_record",
                    lambda: perf_svc.create_coaching_record(
                        driver_identity=state.alice_key,
                        coaching_date=date(2026, 12, 14),
                        agreed_objectives="Denied coaching",
                        auth_context=ctx,
                        session_factory=sf,
                    ),
                ),
                (
                    "get_coaching_record",
                    lambda: perf_svc.get_coaching_record(
                        state.coaching_id, auth_context=ctx, session_factory=sf
                    ),
                ),
                (
                    "list_coaching_records",
                    lambda: perf_svc.list_coaching_records(
                        auth_context=ctx, session_factory=sf
                    ),
                ),
                (
                    "update_coaching_record",
                    lambda: perf_svc.update_coaching_record(
                        state.coaching_id,
                        expected_version=1,
                        status=CoachingStatus.COMPLETED,
                        auth_context=ctx,
                        session_factory=sf,
                    ),
                ),
                (
                    "save_performance_review_snapshot",
                    lambda: perf_svc.save_performance_review_snapshot(
                        state.alice_key,
                        window=_WINDOW,
                        as_of_date=_AS_OF,
                        auth_context=ctx,
                        session_factory=sf,
                    ),
                ),
                (
                    "get_performance_review_snapshot",
                    lambda: perf_svc.get_performance_review_snapshot(
                        state.review_snapshot_id, auth_context=ctx, session_factory=sf
                    ),
                ),
                (
                    "list_performance_review_snapshots",
                    lambda: perf_svc.list_performance_review_snapshots(
                        auth_context=ctx, session_factory=sf
                    ),
                ),
                (
                    "build_employee_print_projection",
                    lambda: perf_svc.build_employee_print_projection(
                        state.alice_key,
                        window=_WINDOW,
                        as_of_date=_AS_OF,
                        auth_context=ctx,
                        session_factory=sf,
                    ),
                ),
                (
                    "export_employee_print_document",
                    lambda: perf_svc.export_employee_print_document(
                        state.alice_key,
                        window=_WINDOW,
                        as_of_date=_AS_OF,
                        auth_context=ctx,
                        session_factory=sf,
                    ),
                ),
            ]
            for op_name, op_fn in denied_ops:
                await harness.assert_denied_async(
                    op_fn, label=f"[{role_label}] {op_name}"
                )
        else:
            overview = await perf_svc.load_hub_overview(
                window=_WINDOW, as_of_date=_AS_OF, auth_context=ctx, session_factory=sf
            )
            assert overview.total_shifts >= 1

            trends = await perf_svc.load_daily_trend_points(
                window=_WINDOW, as_of_date=_AS_OF, auth_context=ctx, session_factory=sf
            )
            assert len(trends) >= 1

            sc = await perf_svc.load_driver_scorecard(
                state.alice_key,
                window=_WINDOW,
                as_of_date=_AS_OF,
                auth_context=ctx,
                session_factory=sf,
            )
            assert sc.driver_identity.canonical_key == state.alice_key

            unified = await perf_svc.list_unified_incidents_and_exceptions(
                window=_WINDOW, auth_context=ctx, session_factory=sf
            )
            assert len(unified) >= 1

            batches = await perf_svc.list_import_batches(
                auth_context=ctx, session_factory=sf
            )
            assert len(batches) >= 1

            exc = await perf_svc.create_performance_exception(
                driver_identity=state.alice_key,
                shift_date=date(2026, 12, 14),
                category=PerformanceExceptionCategory.VEHICLE_FAILURE,
                notes="Service create",
                auth_context=ctx,
                session_factory=sf,
            )
            assert exc.exception_id is not None
            assert (
                await perf_svc.get_performance_exception(
                    exc.exception_id, auth_context=ctx, session_factory=sf
                )
                is not None
            )
            assert (
                len(
                    await perf_svc.list_performance_exceptions(
                        window=_WINDOW, auth_context=ctx, session_factory=sf
                    )
                )
                >= 2
            )
            assert (
                len(
                    await perf_svc.get_performance_exception_audit_logs(
                        exc.exception_id, auth_context=ctx, session_factory=sf
                    )
                )
                >= 1
            )
            exc_v2 = await perf_svc.update_performance_exception(
                exc.exception_id,
                expected_version=1,
                notes="Service update",
                auth_context=ctx,
                session_factory=sf,
            )
            assert exc_v2.version == 2
            exc_v3 = await perf_svc.reclassify_performance_exception(
                exc.exception_id,
                expected_version=2,
                category=PerformanceExceptionCategory.MANAGEMENT_DIRECTED,
                apply_category_defaults=True,
                auth_context=ctx,
                session_factory=sf,
            )
            assert exc_v3.version == 3
            exc_v4 = await perf_svc.soft_delete_performance_exception(
                exc.exception_id,
                expected_version=3,
                notes="Service soft delete",
                auth_context=ctx,
                session_factory=sf,
            )
            assert exc_v4.is_active is False

            recl_co = await perf_svc.reclassify_attendance_incident(
                incident_kind="callout",
                record_id=state.callout_id,
                is_excused=True,
                incident_category="excused_sick",
                notice_minutes=45,
                auth_context=ctx,
                session_factory=sf,
            )
            assert recl_co.is_excused is True

            recl_td = await perf_svc.reclassify_attendance_incident(
                incident_kind="tardiness",
                record_id=state.tardiness_id,
                is_excused=True,
                incident_category="excused_tardy",
                minutes_late=12,
                auth_context=ctx,
                session_factory=sf,
            )
            assert recl_td.is_excused is True

            coach, _attached_rev = await perf_svc.create_coaching_record(
                driver_identity=state.alice_key,
                coaching_date=date(2026, 12, 15),
                agreed_objectives="Service objective",
                auth_context=ctx,
                session_factory=sf,
            )
            assert coach.coaching_id is not None
            assert (
                await perf_svc.get_coaching_record(
                    coach.coaching_id, auth_context=ctx, session_factory=sf
                )
                is not None
            )
            assert (
                len(
                    await perf_svc.list_coaching_records(
                        auth_context=ctx, session_factory=sf
                    )
                )
                >= 2
            )
            coach_v2 = await perf_svc.update_coaching_record(
                coach.coaching_id,
                expected_version=1,
                status=CoachingStatus.COMPLETED,
                auth_context=ctx,
                session_factory=sf,
            )
            assert coach_v2.status is CoachingStatus.COMPLETED

            rev_snap = await perf_svc.save_performance_review_snapshot(
                state.alice_key,
                window=_WINDOW,
                as_of_date=_AS_OF,
                coaching_record_id=coach.coaching_id,
                auth_context=ctx,
                session_factory=sf,
            )
            assert rev_snap.snapshot_id is not None
            assert (
                await perf_svc.get_performance_review_snapshot(
                    rev_snap.snapshot_id, auth_context=ctx, session_factory=sf
                )
                is not None
            )
            assert (
                len(
                    await perf_svc.list_performance_review_snapshots(
                        auth_context=ctx, session_factory=sf
                    )
                )
                >= 2
            )

            print_dto = await perf_svc.build_employee_print_projection(
                state.alice_key,
                window=_WINDOW,
                as_of_date=_AS_OF,
                auth_context=ctx,
                session_factory=sf,
            )
            assert print_dto.employee_name == "Alice"

            print_doc = await perf_svc.export_employee_print_document(
                state.alice_key,
                window=_WINDOW,
                as_of_date=_AS_OF,
                auth_context=ctx,
                session_factory=sf,
            )
            assert print_doc.filename.endswith(".html")
            assert b"Alice" in print_doc.html_bytes
    finally:
        harness.detach()


# ==============================================================================
# 3. GROUP 3: samsara_preview, samsara_import_store, samsara_import_service,
#             samsara_reversal (ALL 26 PRIVILEGED ENTRY POINTS)
# ==============================================================================


@pytest.mark.parametrize("role_label", _ALL_ROLE_LABELS)
@pytest.mark.asyncio
async def test_group3_samsara_import_preview_commit_reversal_rbac_matrix(
    role_label: str,
    async_db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercises all 26 privileged entry points across `src/samsara_preview.py`,
    `src/samsara_import_store.py`, `src/samsara_import_service.py`, and
    `src/samsara_reversal.py` across all 7 role contexts."""
    state = await _seed_rbac_database(async_db_engine)
    harness = state.harness
    sf = harness.session_factory

    # Pre-build valid manager-owned artifacts for low-level staged/commit helpers
    mgr_ctx = AuthContext.manager(_MGR_EMAIL, passcode_version=1)
    new_upload = _make_csv2_upload(
        driver_name="Bob",
        shift_date="2026-12-11",
        driver_id="DRV-BOB-02",
        shift_id="SH-NEW-002",
        filename="bob_batch.csv",
    )
    mgr_preview = await sam_prev.build_samsara_import_preview(
        [new_upload],
        auth_context=mgr_ctx,
        selected_window=_WINDOW,
        drivers=state.drivers,
        as_of_date=_AS_OF,
        session_factory=sf,
    )
    mgr_ack = SamsaraImportAcknowledgement(
        reviewed_preview_fingerprint=mgr_preview.preview.preview_fingerprint,
        explicitly_acknowledged=bool(mgr_preview.preview.yellow_count > 0),
        acknowledged_yellow_issue_ids=mgr_preview.preview.yellow_issue_ids,
    )
    async with sf() as prep_db:
        mgr_guarded_ctx = await sam_svc.prepare_guarded_import_commit_in_session(
            prep_db,
            [new_upload],
            acknowledgement=mgr_ack,
            auth_context=mgr_ctx,
            selected_window=_WINDOW,
            drivers=state.drivers,
            as_of_date=_AS_OF,
        )
        mgr_identity_plan = await sam_store.plan_identity_decision_writes_in_session(
            prep_db,
            decisions=(),
            auth_context=mgr_ctx,
        )
        seed_revisions = list(
            (
                await prep_db.execute(
                    select(SamsaraShiftRevisionORM).where(
                        SamsaraShiftRevisionORM.batch_id == state.committed_batch_id
                    )
                )
            )
            .scalars()
            .all()
        )
        await prep_db.rollback()

    ctx, expected_allowed, _ = _resolve_role_context(role_label, monkeypatch)

    try:
        if not expected_allowed:
            async with sf() as db:
                dummy_staged = sam_svc.StagedBatchIdentityResult(
                    guarded_context=mgr_guarded_ctx,
                    is_noop_duplicate=False,
                    batch_id=state.committed_batch_id,
                    existing_committed_batch_id=None,
                    effective_window=_WINDOW,
                    resolved_identities_by_source_key={},
                    provisional_to_real_identity_map={},
                )
                denied_ops: list[tuple[str, Callable[[], Awaitable[Any]]]] = [
                    # samsara_preview (6)
                    (
                        "resolve_import_proposal_in_session",
                        lambda: sam_prev.resolve_import_proposal_in_session(
                            db, [new_upload], auth_context=ctx, selected_window=_WINDOW
                        ),
                    ),
                    (
                        "resolve_import_proposal",
                        lambda: sam_prev.resolve_import_proposal(
                            [new_upload],
                            auth_context=ctx,
                            selected_window=_WINDOW,
                            session_factory=sf,
                        ),
                    ),
                    (
                        "resolve_and_reconcile_import_proposal_in_session",
                        lambda: (
                            sam_prev.resolve_and_reconcile_import_proposal_in_session(
                                db,
                                [new_upload],
                                auth_context=ctx,
                                selected_window=_WINDOW,
                            )
                        ),
                    ),
                    (
                        "resolve_and_reconcile_import_proposal",
                        lambda: sam_prev.resolve_and_reconcile_import_proposal(
                            [new_upload],
                            auth_context=ctx,
                            selected_window=_WINDOW,
                            session_factory=sf,
                        ),
                    ),
                    (
                        "build_samsara_import_preview_in_session",
                        lambda: sam_prev.build_samsara_import_preview_in_session(
                            db,
                            [new_upload],
                            auth_context=ctx,
                            selected_window=_WINDOW,
                            drivers=state.drivers,
                            as_of_date=_AS_OF,
                        ),
                    ),
                    (
                        "build_samsara_import_preview",
                        lambda: sam_prev.build_samsara_import_preview(
                            [new_upload],
                            auth_context=ctx,
                            selected_window=_WINDOW,
                            drivers=state.drivers,
                            as_of_date=_AS_OF,
                            session_factory=sf,
                        ),
                    ),
                    # samsara_import_store (11)
                    (
                        "load_import_reference_state_in_session",
                        lambda: sam_store.load_import_reference_state_in_session(
                            db, auth_context=ctx
                        ),
                    ),
                    (
                        "load_import_reference_state",
                        lambda: sam_store.load_import_reference_state(
                            auth_context=ctx, session_factory=sf
                        ),
                    ),
                    (
                        "find_active_committed_batch_by_digest_in_session",
                        lambda: (
                            sam_store.find_active_committed_batch_by_digest_in_session(
                                db,
                                content_set_digest="a" * 64,
                                window=_WINDOW,
                                auth_context=ctx,
                            )
                        ),
                    ),
                    (
                        "plan_identity_decision_writes_in_session",
                        lambda: sam_store.plan_identity_decision_writes_in_session(
                            db,
                            decisions=(
                                IdentityDecision(
                                    source_identity_key="id:DRV-NEW-9",
                                    action=IdentityResolutionAction.SKIP,
                                ),
                            ),
                            auth_context=ctx,
                        ),
                    ),
                    (
                        "stage_import_batch_row_in_session",
                        lambda: sam_store.stage_import_batch_row_in_session(
                            db,
                            window=_WINDOW,
                            source_basenames=["bob_batch.csv"],
                            file_sha256_hashes={"bob_batch.csv": "b" * 64},
                            content_set_digest="c" * 64,
                            reconciliation_payload={},
                            inserted_shift_count=1,
                            updated_shift_count=0,
                            unchanged_shift_count=0,
                            skipped_shift_count=0,
                            preview_digest="d" * 64,
                            auth_context=ctx,
                        ),
                    ),
                    (
                        "stage_identity_write_plan_in_session",
                        lambda: sam_store.stage_identity_write_plan_in_session(
                            db, mgr_identity_plan, auth_context=ctx
                        ),
                    ),
                    (
                        "stage_shift_records_and_revisions_in_session",
                        lambda: sam_store.stage_shift_records_and_revisions_in_session(
                            db,
                            batch_id=state.committed_batch_id,
                            shift_diffs=(),
                            auth_context=ctx,
                        ),
                    ),
                    (
                        "stage_import_summaries_in_session",
                        lambda: sam_store.stage_import_summaries_in_session(
                            db,
                            batch_id=state.committed_batch_id,
                            driver_summaries=(),
                            hub_summaries=(),
                            auth_context=ctx,
                        ),
                    ),
                    (
                        "finalize_import_batch_in_session",
                        lambda: sam_store.finalize_import_batch_in_session(
                            db,
                            batch_id=state.committed_batch_id,
                            committed_at_utc=datetime.now(UTC),
                            auth_context=ctx,
                        ),
                    ),
                    (
                        "apply_batch_shift_reversals_in_session",
                        lambda: sam_store.apply_batch_shift_reversals_in_session(
                            db,
                            batch_id=state.committed_batch_id,
                            revisions=seed_revisions,
                            auth_context=ctx,
                        ),
                    ),
                    (
                        "mark_import_batch_rolled_back_in_session",
                        lambda: sam_store.mark_import_batch_rolled_back_in_session(
                            db,
                            batch_id=state.committed_batch_id,
                            rolled_back_at_utc=datetime.now(UTC),
                            auth_context=ctx,
                        ),
                    ),
                    # samsara_import_service (5)
                    (
                        "prepare_guarded_import_commit_in_session",
                        lambda: sam_svc.prepare_guarded_import_commit_in_session(
                            db,
                            [new_upload],
                            acknowledgement=mgr_ack,
                            auth_context=ctx,
                            selected_window=_WINDOW,
                            drivers=state.drivers,
                            as_of_date=_AS_OF,
                        ),
                    ),
                    (
                        "stage_import_batch_and_identities_in_session",
                        lambda: sam_svc.stage_import_batch_and_identities_in_session(
                            db, mgr_guarded_ctx, auth_context=ctx
                        ),
                    ),
                    (
                        "stage_shift_and_summary_writes_in_session",
                        lambda: sam_svc.stage_shift_and_summary_writes_in_session(
                            db, mgr_guarded_ctx, dummy_staged, auth_context=ctx
                        ),
                    ),
                    (
                        "commit_samsara_import_in_session",
                        lambda: sam_svc.commit_samsara_import_in_session(
                            db,
                            [new_upload],
                            acknowledgement=mgr_ack,
                            auth_context=ctx,
                            selected_window=_WINDOW,
                            drivers=state.drivers,
                            as_of_date=_AS_OF,
                        ),
                    ),
                    (
                        "commit_samsara_import",
                        lambda: sam_svc.commit_samsara_import(
                            [new_upload],
                            acknowledgement=mgr_ack,
                            auth_context=ctx,
                            selected_window=_WINDOW,
                            drivers=state.drivers,
                            as_of_date=_AS_OF,
                            session_factory=sf,
                        ),
                    ),
                    # samsara_reversal (4)
                    (
                        "evaluate_batch_reversal_safety_in_session",
                        lambda: sam_rev.evaluate_batch_reversal_safety_in_session(
                            db, state.committed_batch_id, auth_context=ctx
                        ),
                    ),
                    (
                        "evaluate_batch_reversal_safety",
                        lambda: sam_rev.evaluate_batch_reversal_safety(
                            state.committed_batch_id,
                            auth_context=ctx,
                            session_factory=sf,
                        ),
                    ),
                    (
                        "reverse_samsara_import_batch_in_session",
                        lambda: sam_rev.reverse_samsara_import_batch_in_session(
                            db,
                            state.committed_batch_id,
                            auth_context=ctx,
                            drivers=state.drivers,
                            as_of_date=_AS_OF,
                        ),
                    ),
                    (
                        "reverse_samsara_import_batch",
                        lambda: sam_rev.reverse_samsara_import_batch(
                            state.committed_batch_id,
                            auth_context=ctx,
                            drivers=state.drivers,
                            as_of_date=_AS_OF,
                            session_factory=sf,
                        ),
                    ),
                ]
                for op_name, op_fn in denied_ops:
                    await harness.assert_denied_async(
                        op_fn, label=f"[{role_label}] {op_name}"
                    )
        else:
            # Positive control: every preview, store, commit, and reversal entry succeeds
            prop = await sam_prev.resolve_import_proposal(
                [new_upload],
                auth_context=ctx,
                selected_window=_WINDOW,
                session_factory=sf,
            )
            assert prop.shift_match.insert_count == 1
            rec = await sam_prev.resolve_and_reconcile_import_proposal(
                [new_upload],
                auth_context=ctx,
                selected_window=_WINDOW,
                session_factory=sf,
            )
            assert rec.red_count == 0
            ref_state = await sam_store.load_import_reference_state(
                auth_context=ctx, session_factory=sf
            )
            assert len(ref_state.committed_batches) >= 1

            # In-session staged pipeline (rolled back after verifying each step)
            async with sf() as stage_db:
                prop_s = await sam_prev.resolve_import_proposal_in_session(
                    stage_db, [new_upload], auth_context=ctx, selected_window=_WINDOW
                )
                assert prop_s.shift_match.insert_count == 1
                rec_s = await sam_prev.resolve_and_reconcile_import_proposal_in_session(
                    stage_db, [new_upload], auth_context=ctx, selected_window=_WINDOW
                )
                assert rec_s.red_count == 0
                prev_s = await sam_prev.build_samsara_import_preview_in_session(
                    stage_db,
                    [new_upload],
                    auth_context=ctx,
                    selected_window=_WINDOW,
                    drivers=state.drivers,
                    as_of_date=_AS_OF,
                )
                assert prev_s.preview.preview_fingerprint
                assert (
                    await sam_store.find_active_committed_batch_by_digest_in_session(
                        stage_db,
                        content_set_digest=prop_s.source_digest,
                        window=_WINDOW,
                        auth_context=ctx,
                    )
                    is None
                )
                plan_s = await sam_store.plan_identity_decision_writes_in_session(
                    stage_db, decisions=(), auth_context=ctx
                )
                await sam_store.stage_identity_write_plan_in_session(
                    stage_db, plan_s, auth_context=ctx
                )
                guarded_s = await sam_svc.prepare_guarded_import_commit_in_session(
                    stage_db,
                    [new_upload],
                    acknowledgement=SamsaraImportAcknowledgement(
                        reviewed_preview_fingerprint=prev_s.preview.preview_fingerprint,
                        explicitly_acknowledged=bool(prev_s.preview.yellow_count > 0),
                        acknowledged_yellow_issue_ids=prev_s.preview.yellow_issue_ids,
                    ),
                    auth_context=ctx,
                    selected_window=_WINDOW,
                    drivers=state.drivers,
                    as_of_date=_AS_OF,
                )
                staged_b = await sam_svc.stage_import_batch_and_identities_in_session(
                    stage_db, guarded_s, auth_context=ctx
                )
                assert staged_b.batch_id is not None
                staged_sh = await sam_svc.stage_shift_and_summary_writes_in_session(
                    stage_db, guarded_s, staged_b, auth_context=ctx
                )
                assert staged_sh.inserted_shift_count == 1
                await sam_store.finalize_import_batch_in_session(
                    stage_db,
                    batch_id=staged_b.batch_id,
                    committed_at_utc=datetime.now(UTC),
                    auth_context=ctx,
                )
                rev_plan_s = await sam_rev.evaluate_batch_reversal_safety_in_session(
                    stage_db, staged_b.batch_id, auth_context=ctx
                )
                assert rev_plan_s.can_reverse is True
                rev_res_s = await sam_rev.reverse_samsara_import_batch_in_session(
                    stage_db,
                    staged_b.batch_id,
                    auth_context=ctx,
                    drivers=state.drivers,
                    as_of_date=_AS_OF,
                )
                assert rev_res_s.batch_id == staged_b.batch_id
                await stage_db.rollback()

            # Standalone commit_samsara_import + evaluate_batch_reversal_safety + reverse_samsara_import_batch
            epoch_before = get_samsara_import_cache_epoch()
            committed = await sam_svc.commit_samsara_import(
                [new_upload],
                acknowledgement=mgr_ack,
                auth_context=ctx,
                selected_window=_WINDOW,
                drivers=state.drivers,
                as_of_date=_AS_OF,
                session_factory=sf,
            )
            assert committed.batch_id is not None
            assert get_samsara_import_cache_epoch() == epoch_before + 1

            plan = await sam_rev.evaluate_batch_reversal_safety(
                committed.batch_id, auth_context=ctx, session_factory=sf
            )
            assert plan.can_reverse is True

            reversed_res = await sam_rev.reverse_samsara_import_batch(
                committed.batch_id,
                auth_context=ctx,
                drivers=state.drivers,
                as_of_date=_AS_OF,
                session_factory=sf,
            )
            assert reversed_res.batch_id == committed.batch_id
            assert get_samsara_import_cache_epoch() == epoch_before + 2
    finally:
        harness.detach()


# ==============================================================================
# 4. GROUP 4: ranking_store, ranking_history_store, scorecard_comparison
# ==============================================================================


@pytest.mark.parametrize("role_label", _ALL_ROLE_LABELS)
@pytest.mark.asyncio
async def test_group4_ranking_and_scorecard_comparison_rbac_matrix(
    role_label: str,
    async_db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercises all 31 privileged entry points in `src/ranking_store.py`,
    `src/ranking_history_store.py`, and `src/scorecard_comparison.py` across all 7 roles."""
    state = await _seed_rbac_database(async_db_engine)
    harness = state.harness
    sf = harness.session_factory

    mgr_ctx = AuthContext.manager(_MGR_EMAIL, passcode_version=1)
    mgr_cmp = await sc_cmp.compute_scorecard_mode_comparison(
        state.drivers,
        auth_context=mgr_ctx,
        as_of_date=_AS_OF,
        session_factory=sf,
    )
    reviewed_fp = mgr_cmp.comparison_fingerprint
    new_metric = RankingMetricSpec(
        metric_key="rbac_metric",
        display_name="RBAC Metric",
        weight=0.1,
        direction="higher_is_better",
        is_active=True,
        is_builtin=False,
    )
    updated_policy = RankingPolicyConfig(lookback_days=30, tardy_weight=0.5)

    ctx, expected_allowed, _ = _resolve_role_context(role_label, monkeypatch)

    try:
        if not expected_allowed:
            async with sf() as db:
                denied_ops: list[tuple[str, Callable[[], Awaitable[Any]]]] = [
                    # ranking_store (22)
                    (
                        "get_ranking_policy",
                        lambda: rank_store.get_ranking_policy(
                            auth_context=ctx, session_factory=sf
                        ),
                    ),
                    (
                        "update_ranking_policy",
                        lambda: rank_store.update_ranking_policy(
                            updated_policy,
                            auth_context=ctx,
                            drivers=state.drivers,
                            as_of_date=_AS_OF,
                            session_factory=sf,
                        ),
                    ),
                    (
                        "acknowledge_legacy_review",
                        lambda: rank_store.acknowledge_legacy_review(
                            auth_context=ctx,
                            drivers=state.drivers,
                            as_of_date=_AS_OF,
                            session_factory=sf,
                        ),
                    ),
                    (
                        "activate_scorecard_ranking_inputs",
                        lambda: rank_store.activate_scorecard_ranking_inputs(
                            state.drivers,
                            reviewed_fingerprint=reviewed_fp,
                            auth_context=ctx,
                            as_of_date=_AS_OF,
                            session_factory=sf,
                        ),
                    ),
                    (
                        "deactivate_scorecard_ranking_inputs",
                        lambda: rank_store.deactivate_scorecard_ranking_inputs(
                            auth_context=ctx,
                            drivers=state.drivers,
                            as_of_date=_AS_OF,
                            session_factory=sf,
                        ),
                    ),
                    (
                        "seed_default_ranking_metrics",
                        lambda: rank_store.seed_default_ranking_metrics(
                            auth_context=ctx, session_factory=sf
                        ),
                    ),
                    (
                        "list_ranking_metrics",
                        lambda: rank_store.list_ranking_metrics(
                            auth_context=ctx, session_factory=sf
                        ),
                    ),
                    (
                        "upsert_ranking_metric",
                        lambda: rank_store.upsert_ranking_metric(
                            new_metric,
                            auth_context=ctx,
                            drivers=state.drivers,
                            as_of_date=_AS_OF,
                            session_factory=sf,
                        ),
                    ),
                    (
                        "bulk_upsert_ranking_metrics",
                        lambda: rank_store.bulk_upsert_ranking_metrics(
                            [new_metric],
                            auth_context=ctx,
                            drivers=state.drivers,
                            as_of_date=_AS_OF,
                            session_factory=sf,
                        ),
                    ),
                    (
                        "delete_ranking_metric",
                        lambda: rank_store.delete_ranking_metric(
                            "synth_score",
                            auth_context=ctx,
                            drivers=state.drivers,
                            as_of_date=_AS_OF,
                            session_factory=sf,
                        ),
                    ),
                    (
                        "list_driver_ranking_values",
                        lambda: rank_store.list_driver_ranking_values(
                            auth_context=ctx, session_factory=sf
                        ),
                    ),
                    (
                        "upsert_driver_ranking_value",
                        lambda: rank_store.upsert_driver_ranking_value(
                            "Bob",
                            "synth_score",
                            88.0,
                            auth_context=ctx,
                            drivers=state.drivers,
                            as_of_date=_AS_OF,
                            session_factory=sf,
                        ),
                    ),
                    (
                        "bulk_upsert_driver_ranking_values",
                        lambda: rank_store.bulk_upsert_driver_ranking_values(
                            {("Bob", "synth_score"): 88.0},
                            auth_context=ctx,
                            drivers=state.drivers,
                            as_of_date=_AS_OF,
                            session_factory=sf,
                        ),
                    ),
                    (
                        "delete_driver_ranking_value",
                        lambda: rank_store.delete_driver_ranking_value(
                            "Alice",
                            "synth_score",
                            auth_context=ctx,
                            drivers=state.drivers,
                            as_of_date=_AS_OF,
                            session_factory=sf,
                        ),
                    ),
                    (
                        "apply_driver_ranking_value_changes",
                        lambda: rank_store.apply_driver_ranking_value_changes(
                            {("Bob", "synth_score"): 88.0},
                            [("Alice", "synth_score")],
                            auth_context=ctx,
                            drivers=state.drivers,
                            as_of_date=_AS_OF,
                            session_factory=sf,
                        ),
                    ),
                    (
                        "list_driver_rank_overrides",
                        lambda: rank_store.list_driver_rank_overrides(
                            auth_context=ctx, session_factory=sf
                        ),
                    ),
                    (
                        "upsert_driver_rank_override",
                        lambda: rank_store.upsert_driver_rank_override(
                            "Bob",
                            2,
                            "Denied override",
                            auth_context=ctx,
                            drivers=state.drivers,
                            as_of_date=_AS_OF,
                            session_factory=sf,
                        ),
                    ),
                    (
                        "delete_driver_rank_override",
                        lambda: rank_store.delete_driver_rank_override(
                            "Alice",
                            auth_context=ctx,
                            drivers=state.drivers,
                            as_of_date=_AS_OF,
                            session_factory=sf,
                        ),
                    ),
                    (
                        "load_db_attendance_summaries",
                        lambda: rank_store.load_db_attendance_summaries(
                            lookback_days=60,
                            as_of_date=_AS_OF,
                            auth_context=ctx,
                            session_factory=sf,
                        ),
                    ),
                    (
                        "load_ranking_inputs_in_session",
                        lambda: rank_store.load_ranking_inputs_in_session(
                            db,
                            state.drivers,
                            auth_context=ctx,
                            as_of_date=_AS_OF,
                        ),
                    ),
                    (
                        "compute_live_ranking_snapshots_db",
                        lambda: rank_store.compute_live_ranking_snapshots_db(
                            None,
                            state.drivers,
                            auth_context=ctx,
                            as_of_date=_AS_OF,
                            session_factory=sf,
                        ),
                    ),
                    (
                        "load_rankings_bundle_db",
                        lambda: rank_store.load_rankings_bundle_db(
                            state.drivers,
                            auth_context=ctx,
                            as_of_date=_AS_OF,
                            session_factory=sf,
                        ),
                    ),
                    # ranking_history_store (5)
                    (
                        "append_ranking_snapshot_in_session",
                        lambda: rank_hist.append_ranking_snapshot_in_session(
                            db,
                            cause=CAUSE_POLICY_UPDATE,
                            auth_context=ctx,
                            drivers=state.drivers,
                            as_of_date=_AS_OF,
                            event_id="denied-snap-001",
                        ),
                    ),
                    (
                        "list_ranking_snapshots_in_session",
                        lambda: rank_hist.list_ranking_snapshots_in_session(
                            db, auth_context=ctx
                        ),
                    ),
                    (
                        "list_ranking_snapshots",
                        lambda: rank_hist.list_ranking_snapshots(
                            auth_context=ctx, session_factory=sf
                        ),
                    ),
                    (
                        "get_ranking_snapshot_in_session",
                        lambda: rank_hist.get_ranking_snapshot_in_session(
                            db,
                            auth_context=ctx,
                            snapshot_id=state.ranking_snapshot_id,
                        ),
                    ),
                    (
                        "get_ranking_snapshot",
                        lambda: rank_hist.get_ranking_snapshot(
                            auth_context=ctx,
                            event_id=state.ranking_snapshot_event_id,
                            session_factory=sf,
                        ),
                    ),
                    # scorecard_comparison (4)
                    (
                        "compute_scorecard_mode_comparison_in_session",
                        lambda: sc_cmp.compute_scorecard_mode_comparison_in_session(
                            db,
                            state.drivers,
                            auth_context=ctx,
                            as_of_date=_AS_OF,
                        ),
                    ),
                    (
                        "compute_scorecard_mode_comparison",
                        lambda: sc_cmp.compute_scorecard_mode_comparison(
                            state.drivers,
                            auth_context=ctx,
                            as_of_date=_AS_OF,
                            session_factory=sf,
                        ),
                    ),
                    (
                        "verify_activation_comparison_in_session",
                        lambda: sc_cmp.verify_activation_comparison_in_session(
                            db,
                            state.drivers,
                            reviewed_fingerprint=reviewed_fp,
                            auth_context=ctx,
                            as_of_date=_AS_OF,
                        ),
                    ),
                    (
                        "verify_activation_comparison",
                        lambda: sc_cmp.verify_activation_comparison(
                            state.drivers,
                            reviewed_fingerprint=reviewed_fp,
                            auth_context=ctx,
                            as_of_date=_AS_OF,
                            session_factory=sf,
                        ),
                    ),
                ]
                for op_name, op_fn in denied_ops:
                    await harness.assert_denied_async(
                        op_fn, label=f"[{role_label}] {op_name}"
                    )
        else:
            # Positive control: every ranking & scorecard comparison entrypoint succeeds
            pol = await rank_store.get_ranking_policy(
                auth_context=ctx, session_factory=sf
            )
            assert pol.lookback_days > 0

            (
                _b_pol,
                _b_met,
                _b_val,
                _b_ov,
                _b_att,
                b_snaps,
            ) = await rank_store.load_rankings_bundle_db(
                state.drivers,
                auth_context=ctx,
                as_of_date=_AS_OF,
                session_factory=sf,
            )
            assert "Alice" in b_snaps

            live_snaps = await rank_store.compute_live_ranking_snapshots_db(
                None,
                state.drivers,
                auth_context=ctx,
                as_of_date=_AS_OF,
                session_factory=sf,
            )
            assert "Alice" in live_snaps

            att_sums = await rank_store.load_db_attendance_summaries(
                lookback_days=60,
                as_of_date=_AS_OF,
                auth_context=ctx,
                session_factory=sf,
            )
            assert isinstance(att_sums, dict)

            await rank_store.seed_default_ranking_metrics(
                auth_context=ctx, session_factory=sf
            )
            metrics = await rank_store.list_ranking_metrics(
                auth_context=ctx, session_factory=sf
            )
            assert len(metrics) >= 1

            await rank_store.upsert_ranking_metric(
                new_metric,
                auth_context=ctx,
                drivers=state.drivers,
                as_of_date=_AS_OF,
                session_factory=sf,
            )
            await rank_store.bulk_upsert_ranking_metrics(
                [new_metric],
                auth_context=ctx,
                drivers=state.drivers,
                as_of_date=_AS_OF,
                session_factory=sf,
            )
            await rank_store.upsert_driver_ranking_value(
                "Bob",
                "rbac_metric",
                75.0,
                auth_context=ctx,
                drivers=state.drivers,
                as_of_date=_AS_OF,
                session_factory=sf,
            )
            await rank_store.bulk_upsert_driver_ranking_values(
                {("Casey", "rbac_metric"): 80.0},
                auth_context=ctx,
                drivers=state.drivers,
                as_of_date=_AS_OF,
                session_factory=sf,
            )
            vals = await rank_store.list_driver_ranking_values(
                auth_context=ctx, session_factory=sf
            )
            assert ("Bob", "rbac_metric") in vals
            await rank_store.apply_driver_ranking_value_changes(
                {("Bob", "rbac_metric"): 79.0},
                [("Casey", "rbac_metric")],
                auth_context=ctx,
                drivers=state.drivers,
                as_of_date=_AS_OF,
                session_factory=sf,
            )
            await rank_store.delete_driver_ranking_value(
                "Bob",
                "rbac_metric",
                auth_context=ctx,
                drivers=state.drivers,
                as_of_date=_AS_OF,
                session_factory=sf,
            )
            await rank_store.delete_ranking_metric(
                "rbac_metric",
                auth_context=ctx,
                drivers=state.drivers,
                as_of_date=_AS_OF,
                session_factory=sf,
            )

            await rank_store.upsert_driver_rank_override(
                "Bob",
                2,
                "Authorized override",
                auth_context=ctx,
                drivers=state.drivers,
                as_of_date=_AS_OF,
                session_factory=sf,
            )
            overrides = await rank_store.list_driver_rank_overrides(
                auth_context=ctx, session_factory=sf
            )
            assert any(o.driver_name == "Bob" for o in overrides)
            await rank_store.delete_driver_rank_override(
                "Bob",
                auth_context=ctx,
                drivers=state.drivers,
                as_of_date=_AS_OF,
                session_factory=sf,
            )

            await rank_store.update_ranking_policy(
                updated_policy,
                auth_context=ctx,
                drivers=state.drivers,
                as_of_date=_AS_OF,
                session_factory=sf,
            )
            acked = await rank_store.acknowledge_legacy_review(
                auth_context=ctx,
                drivers=state.drivers,
                as_of_date=_AS_OF,
                session_factory=sf,
            )
            assert acked.legacy_review_acknowledged is True

            # Fresh comparison -> verify consent -> activate -> deactivate
            fresh_cmp = await sc_cmp.compute_scorecard_mode_comparison(
                state.drivers,
                auth_context=ctx,
                as_of_date=_AS_OF,
                session_factory=sf,
            )
            verified_cmp = await sc_cmp.verify_activation_comparison(
                state.drivers,
                reviewed_fingerprint=fresh_cmp.comparison_fingerprint,
                auth_context=ctx,
                as_of_date=_AS_OF,
                session_factory=sf,
            )
            assert (
                verified_cmp.comparison_fingerprint == fresh_cmp.comparison_fingerprint
            )

            activated = await rank_store.activate_scorecard_ranking_inputs(
                state.drivers,
                reviewed_fingerprint=fresh_cmp.comparison_fingerprint,
                auth_context=ctx,
                as_of_date=_AS_OF,
                session_factory=sf,
            )
            assert activated.policy.use_scorecard_ranking_inputs is True

            deactivated = await rank_store.deactivate_scorecard_ranking_inputs(
                auth_context=ctx,
                drivers=state.drivers,
                as_of_date=_AS_OF,
                session_factory=sf,
            )
            assert deactivated.policy.use_scorecard_ranking_inputs is False

            # History store reads + in-session append
            async with sf() as hist_db:
                inputs = await rank_store.load_ranking_inputs_in_session(
                    hist_db, state.drivers, auth_context=ctx, as_of_date=_AS_OF
                )
                assert inputs.policy.lookback_days == 30
                cmp_s = await sc_cmp.compute_scorecard_mode_comparison_in_session(
                    hist_db, state.drivers, auth_context=ctx, as_of_date=_AS_OF
                )
                await sc_cmp.verify_activation_comparison_in_session(
                    hist_db,
                    state.drivers,
                    reviewed_fingerprint=cmp_s.comparison_fingerprint,
                    auth_context=ctx,
                    as_of_date=_AS_OF,
                )
                appended = await rank_hist.append_ranking_snapshot_in_session(
                    hist_db,
                    cause=CAUSE_POLICY_UPDATE,
                    auth_context=ctx,
                    drivers=state.drivers,
                    as_of_date=_AS_OF,
                    event_id="mgr-positive-snap-001",
                )
                assert appended.snapshot_id is not None
                listed_s = await rank_hist.list_ranking_snapshots_in_session(
                    hist_db, auth_context=ctx
                )
                assert any(s.event_id == "mgr-positive-snap-001" for s in listed_s)
                got_s = await rank_hist.get_ranking_snapshot_in_session(
                    hist_db, auth_context=ctx, snapshot_id=appended.snapshot_id
                )
                assert got_s is not None
                await hist_db.commit()

            listed = await rank_hist.list_ranking_snapshots(
                auth_context=ctx, session_factory=sf
            )
            assert len(listed) >= 2
            got = await rank_hist.get_ranking_snapshot(
                auth_context=ctx,
                event_id="mgr-positive-snap-001",
                session_factory=sf,
            )
            assert got is not None
    finally:
        harness.detach()


# ==============================================================================
# 5. GROUP 5: attendance_service, board_actions, swap_routes timing &
#             ui/performance_tab
# ==============================================================================


@pytest.mark.parametrize("role_label", _ALL_ROLE_LABELS)
@pytest.mark.asyncio
async def test_group5_attendance_board_actions_and_performance_tab_rbac_matrix(
    role_label: str,
    async_db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercises Quick-Log attendance mutations/reclassifications with optional timing
    fields, board_actions manager/Quick-Log boundaries, and performance_tab navigation
    & UI guards across all 7 role contexts."""
    state = await _seed_rbac_database(async_db_engine)
    ctx, expected_allowed, session_state = _resolve_role_context(
        role_label, monkeypatch
    )
    harness = state.harness
    sf = harness.session_factory

    @asynccontextmanager
    async def _isolated_db_ctx():
        async with sf() as s:
            yield s

    async def _noop_init_db() -> None:
        return None

    blocks = [("Primary", state.schedule_result, True)]
    draft_edit = board_mod.BoardEditAction(
        kind="assign",
        target=board_mod.BoardSlotRef(
            day_idx=1, vehicle_id="103", shift_key="Afternoon"
        ),
        driver="Dana",
    )

    try:
        with (
            patch.object(swap_mod, "init_db", _noop_init_db),
            patch.object(swap_mod, "get_db_session", _isolated_db_ctx),
        ):
            async with sf() as db:
                if not expected_allowed:
                    denied_async_ops: list[tuple[str, Callable[[], Awaitable[Any]]]] = [
                        (
                            "_db_record_tardiness[with_timing]",
                            lambda: att_mod._db_record_tardiness(
                                "2026-12-12",
                                "Alice",
                                "102",
                                "Morning",
                                day_idx=3,
                                notes="Denied tardy",
                                scheduled_start_time=datetime(
                                    2026, 12, 12, 14, 0, tzinfo=UTC
                                ),
                                actual_arrival_time=datetime(
                                    2026, 12, 12, 14, 15, tzinfo=UTC
                                ),
                                minutes_late=15,
                                session=db,
                                auth_context=ctx,
                            ),
                        ),
                        (
                            "_db_list_incidents_for_date",
                            lambda: att_mod._db_list_incidents_for_date(
                                "2026-12-10", session=db, auth_context=ctx
                            ),
                        ),
                        (
                            "_db_update_tardiness_excused[with_timing]",
                            lambda: att_mod._db_update_tardiness_excused(
                                state.tardiness_id,
                                is_excused=True,
                                incident_category="excused_tardy",
                                minutes_late=12,
                                session=db,
                                auth_context=ctx,
                            ),
                        ),
                        (
                            "update_tardiness_excused[with_timing]",
                            lambda: att_mod.update_tardiness_excused(
                                state.tardiness_id,
                                is_excused=True,
                                incident_category="excused_tardy",
                                minutes_late=12,
                                session=db,
                                auth_context=ctx,
                            ),
                        ),
                        (
                            "_execute_mark_slot_called_out[with_timing]",
                            lambda: swap_mod._execute_mark_slot_called_out(
                                2,
                                "102",
                                "Morning",
                                "Alice",
                                notes="Denied callout",
                                scheduled_start_time=datetime(
                                    2026, 12, 11, 14, 0, tzinfo=UTC
                                ),
                                cancelled_at=datetime(2026, 12, 11, 13, 30, tzinfo=UTC),
                                notice_minutes=30,
                                auth_context=ctx,
                            ),
                        ),
                        (
                            "update_call_out_excused[with_timing]",
                            lambda: swap_mod.update_call_out_excused(
                                state.callout_id,
                                is_excused=True,
                                incident_category="excused_sick",
                                notice_minutes=45,
                                session=db,
                                auth_context=ctx,
                            ),
                        ),
                        (
                            "get_draft_schedule_version",
                            lambda: board_mod.get_draft_schedule_version(
                                auth_context=ctx, session=db
                            ),
                        ),
                        (
                            "commit_draft_board_edits_db",
                            lambda: board_mod.commit_draft_board_edits_db(
                                [draft_edit],
                                auth_context=ctx,
                                expected_saved_at=state.draft_saved_at,
                                session=db,
                            ),
                        ),
                        (
                            "commit_live_board_edits_db",
                            lambda: board_mod.commit_live_board_edits_db(
                                [draft_edit],
                                auth_context=ctx,
                                expected_version_token=state.live_version_token,
                                session=db,
                            ),
                        ),
                    ]
                    # Legacy require_manager helpers also deny explicit non-manager /
                    # revoked / downgraded contexts with 0 SQL & 0 mutations
                    if role_label != "absent_none":
                        denied_async_ops.extend(
                            [
                                (
                                    "_db_list_tardiness_records",
                                    lambda: att_mod._db_list_tardiness_records(
                                        session=db, auth_context=ctx
                                    ),
                                ),
                                (
                                    "_db_delete_tardiness_record",
                                    lambda: att_mod._db_delete_tardiness_record(
                                        "2026-12-10",
                                        "Alice",
                                        "102",
                                        "Morning",
                                        session=db,
                                        auth_context=ctx,
                                    ),
                                ),
                            ]
                        )

                    for op_name, op_fn in denied_async_ops:
                        await harness.assert_denied_async(
                            op_fn, label=f"[{role_label}] {op_name}"
                        )

                    # `build_board_payload_verified` explicitly verifies passcode_version
                    # against `app_security_settings` (read-only auth lookup) before
                    # rejecting `manager_edit`; zero domain reads and zero mutations occur.
                    await harness.assert_denied_async(
                        lambda: board_mod.build_board_payload_verified(
                            state.schedule_result,
                            auth_context=ctx,
                            board_mode="manager_edit",
                            edit_target="live",
                            allow_quick_log_attendance=True,
                            session=db,
                        ),
                        label=f"[{role_label}] build_board_payload_verified[manager_edit]",
                        allow_auth_version_select=(role_label != "absent_none"),
                    )

                    # Synchronous fail-closed checks
                    await harness.assert_denied_sync(
                        lambda: att_mod.list_scheduled_shifts_for_date(
                            "2026-12-10", blocks, auth_context=ctx
                        ),
                        label=f"[{role_label}] list_scheduled_shifts_for_date",
                    )
                    await harness.assert_denied_sync(
                        lambda: board_mod.build_board_payload(
                            state.schedule_result,
                            auth_context=ctx,
                            board_mode="manager_edit",
                            edit_target="live",
                            allow_quick_log_attendance=True,
                        ),
                        label=f"[{role_label}] build_board_payload[manager_edit]",
                    )

                    # Driver read_only board MUST NEVER enable Quick-Log attendance
                    if ctx is not None and ctx.is_driver:
                        drv_payload = board_mod.build_board_payload(
                            state.schedule_result,
                            auth_context=ctx,
                            board_mode="read_only",
                            allow_quick_log_attendance=True,
                        )
                        assert drv_payload["canQuickLogAttendance"] is False
                    else:
                        await harness.assert_denied_sync(
                            lambda: board_mod.build_board_payload(
                                state.schedule_result,
                                auth_context=ctx,
                                board_mode="read_only",
                                allow_quick_log_attendance=True,
                            ),
                            label=f"[{role_label}] build_board_payload[read_only]",
                        )

                    # Performance tab navigation & UI render guards fail closed
                    nav_state: dict[str, Any] = {}
                    await harness.assert_denied_sync(
                        lambda: perf_tab.request_performance_navigation(
                            nav_state,
                            subview=perf_tab.SUBVIEW_DRIVER_SCORECARDS,
                            driver_key=state.alice_key,
                            window=_WINDOW,
                            source="rbac-test",
                            auth_context=ctx,
                        ),
                        label=f"[{role_label}] request_performance_navigation",
                    )
                    assert perf_tab.PERF_PENDING_NAV_TARGET_KEY not in nav_state

                    harness.reset_sql_counter()
                    errors_emitted: list[str] = []
                    session_state[perf_tab.PERF_PENDING_NAV_TARGET_KEY] = {
                        "subview": perf_tab.SUBVIEW_HUB_OVERVIEW
                    }
                    with patch.object(
                        st,
                        "error",
                        side_effect=lambda msg: errors_emitted.append(str(msg)),
                    ):
                        assert (
                            perf_tab.render_manager_scorecard_shortcut_button(
                                "Alice",
                                source="rbac-test",
                                button_key="btn_rbac_sc",
                                auth_context=ctx,
                            )
                            is False
                        )
                        assert (
                            perf_tab.render_manager_performance_exceptions_shortcut_button(
                                source="rbac-test",
                                button_key="btn_rbac_exc",
                                auth_context=ctx,
                            )
                            is False
                        )
                        assert (
                            perf_tab.render_manager_callout_stats_return_cue(
                                auth_context=ctx
                            )
                            is False
                        )
                        tab_res = perf_tab.render_performance_tab(
                            auth_context=ctx,
                            session_factory=sf,
                            as_of_date=_AS_OF,
                        )
                        assert tab_res is None
                    assert perf_tab.PERF_PENDING_NAV_TARGET_KEY not in session_state
                    assert len(errors_emitted) == 1
                    assert harness.sql_statements == []
                else:
                    # Positive control: every attendance, board, and performance_tab surface succeeds
                    rec_td = await att_mod._db_record_tardiness(
                        "2026-12-12",
                        "Alice",
                        "102",
                        "Morning",
                        day_idx=3,
                        notes="Authorized tardy",
                        scheduled_start_time=datetime(2026, 12, 12, 14, 0, tzinfo=UTC),
                        actual_arrival_time=datetime(2026, 12, 12, 14, 15, tzinfo=UTC),
                        minutes_late=15,
                        session=db,
                        auth_context=ctx,
                    )
                    assert rec_td["minutesLate"] == 15

                    co_list, td_list = await att_mod._db_list_incidents_for_date(
                        "2026-12-12", session=db, auth_context=ctx
                    )
                    assert isinstance(co_list, list) and len(td_list) == 1

                    upd_td = await att_mod.update_tardiness_excused(
                        int(rec_td["id"]),
                        is_excused=True,
                        incident_category="excused_tardy",
                        minutes_late=0,
                        session=db,
                        auth_context=ctx,
                    )
                    assert upd_td["isExcused"] is True
                    assert upd_td["minutesLate"] == 0

                    all_td = await att_mod._db_list_tardiness_records(
                        session=db, auth_context=ctx
                    )
                    assert len(all_td) >= 2
                    await att_mod._db_delete_tardiness_record(
                        "2026-12-12",
                        "Alice",
                        "102",
                        "Morning",
                        session=db,
                        auth_context=ctx,
                    )

                    roster_sheet = att_mod.list_scheduled_shifts_for_date(
                        "2026-12-10", blocks, auth_context=ctx
                    )
                    assert len(roster_sheet) >= 1

                    upd_co = await swap_mod.update_call_out_excused(
                        state.callout_id,
                        is_excused=True,
                        incident_category="excused_sick",
                        notice_minutes=45,
                        session=db,
                        auth_context=ctx,
                    )
                    assert upd_co.isExcused is True
                    assert upd_co.noticeMinutes == 45

                    # Board actions positive control
                    mgr_payload = board_mod.build_board_payload(
                        state.schedule_result,
                        auth_context=ctx,
                        board_mode="manager_edit",
                        edit_target="live",
                        allow_quick_log_attendance=True,
                    )
                    assert mgr_payload["canQuickLogAttendance"] is True
                    mgr_verified = await board_mod.build_board_payload_verified(
                        state.schedule_result,
                        auth_context=ctx,
                        board_mode="manager_edit",
                        edit_target="live",
                        allow_quick_log_attendance=True,
                        session=db,
                    )
                    assert mgr_verified["canQuickLogAttendance"] is True

                    draft_ver = await board_mod.get_draft_schedule_version(
                        auth_context=ctx, session=db
                    )
                    assert draft_ver is not None
                    draft_commit = await board_mod.commit_draft_board_edits_db(
                        [draft_edit],
                        auth_context=ctx,
                        expected_saved_at=draft_ver,
                        session=db,
                    )
                    assert draft_commit.saved_at is not None

                    live_commit = await board_mod.commit_live_board_edits_db(
                        [draft_edit],
                        auth_context=ctx,
                        expected_version_token=state.live_version_token,
                        session=db,
                    )
                    assert live_commit.version_token is not None
                    await db.commit()

                    # Call-out mark with optional timing via isolated DB session
                    marked_co = await swap_mod._execute_mark_slot_called_out(
                        2,
                        "102",
                        "Morning",
                        "Alice",
                        notes="Authorized callout",
                        scheduled_start_time=datetime(2026, 12, 11, 14, 0, tzinfo=UTC),
                        cancelled_at=datetime(2026, 12, 11, 13, 30, tzinfo=UTC),
                        notice_minutes=30,
                        auth_context=ctx,
                    )
                    assert marked_co.noticeMinutes == 30

                    # Performance navigation positive control
                    nav_state_ok: dict[str, Any] = {}
                    nav_target = perf_tab.request_performance_navigation(
                        nav_state_ok,
                        subview=perf_tab.SUBVIEW_DRIVER_SCORECARDS,
                        driver_key=state.alice_key,
                        window=_WINDOW,
                        source="rbac-positive",
                        auth_context=ctx,
                    )
                    assert nav_target.driver_key == state.alice_key
                    assert (
                        nav_state_ok[perf_tab.PERF_PENDING_NAV_TARGET_KEY]["subview"]
                        == perf_tab.SUBVIEW_DRIVER_SCORECARDS
                    )
    finally:
        harness.detach()
