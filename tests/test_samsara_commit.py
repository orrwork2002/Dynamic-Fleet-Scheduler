"""Async SQLite integration & unit tests for D-008 guarded Samsara import commit entry (Row 26a).

Exercises `src/samsara_import_service.py` against real async SQLite tables and real
`src/samsara_preview.py`, `src/samsara_import_store.py`, `src/ranking_store.py`, and
`src/scorecard_comparison.py` collaborators (zero mocked local `src/` collaborators):
- Fail-closed `AuthorizationError` BEFORE ANY SQL (`None` + ambient manager, unauth,
  Driver without PIN, Driver with PIN).
- Malformed/blank/non-string/bool `reviewed_preview_fingerprint` and DTO validation
  rejected BEFORE ANY SQL.
- Canonical D-008 lock order (`system_constraint_params` queried FIRST with `FOR UPDATE`
  before any preview reads) and zero DB write SQL in `26a`.
- RED-only and mixed RED+YELLOW uploads blocked EVEN with valid fingerprint +
  `explicitly_acknowledged=True` + all issue IDs (`SamsaraImportBlockedError`, 0 writes).
- Stale preview detection across shift edit, policy edit, roster edit, exception edit,
  mapping edit, decision edit, and cross-manager replay (`SamsaraImportStalePreviewError`,
  carrying `fresh_preview`, 0 writes).
- YELLOW explicit acknowledgement enforcement rejecting unchecked, bare-boolean, partial,
  and outdated/forged issue IDs (`SamsaraImportAcknowledgementRequiredError`, 0 writes).
- Valid YELLOW acknowledgement succeeds cleanly while proving a mismatched CSV 1 row
  stays `MISMATCHED` and missing speed denominator stays `UNAVAILABLE`.
- GREEN/BLUE-only upload succeeds cleanly with `explicitly_acknowledged=False` and
  `acknowledged_yellow_issue_ids=()` (no checkbox required).
- Gate test verifying NO public commit entrypoint exists yet on `src.samsara_import_service`.
"""

from __future__ import annotations

import ast
import csv
import io
import json
from collections.abc import AsyncGenerator, Mapping
from dataclasses import fields, is_dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pytest
import pytest_asyncio
import streamlit as st
from sqlalchemy import event, func, select, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from src import performance_service, samsara_import_service, samsara_import_store
from src.auth import SESSION_MANAGER_EMAIL_KEY, AuthContext, AuthorizationError
from src.database import (
    AssignmentRecordORM,
    Base,
    CallOutRecordORM,
    DriverProfileORM,
    PerformanceArchivedDriverORM,
    PerformanceExceptionORM,
    RankingMetricDefinitionORM,
    RankingPolicyConfigORM,
    RankingSnapshotORM,
    SamsaraDriverMappingORM,
    SamsaraDriverSummaryORM,
    SamsaraHubSummaryORM,
    SamsaraImportBatchORM,
    SamsaraShiftRecordORM,
    SamsaraShiftRevisionORM,
    SwapRequest,
    SystemConstraintParamsORM,
    VehicleSpecORM,
)
from src.performance_engine import (
    compute_covered_row_fingerprint,
    format_seconds_hm,
)
from src.performance_models import (
    CanonicalDriverIdentity,
    DateWindow,
    DriverIdentityKind,
    IdentityDecision,
    IdentityResolutionAction,
    PerformanceExceptionCategory,
    PreviewSeverity,
    ShiftDiffOperation,
    SpeedingProvenance,
    SummaryValidationResult,
)
from src.performance_store import _hub_summary_orm_to_dto, _shift_orm_to_dto
from src.ranking_engine import RankingPolicyConfig
from src.ranking_history_store import (
    CAUSE_POLICY_UPDATE,
    CAUSE_SAMSARA_IMPORT,
    MAX_EVENT_ID_LEN,
    list_ranking_snapshots,
)
from src.ranking_store import update_ranking_policy
from src.samsara_csv import (
    RawCsvUpload,
    ShiftMatchDecision,
    compute_natural_shift_key,
)
from src.samsara_import_service import (
    GuardedImportCommitContext,
    SamsaraImportAcknowledgement,
    SamsaraImportAcknowledgementRequiredError,
    SamsaraImportBlockedError,
    SamsaraImportCommitError,
    SamsaraImportCommitResult,
    SamsaraImportStalePreviewError,
    StagedBatchIdentityResult,
    StagedShiftSummaryResult,
    commit_samsara_import,
    commit_samsara_import_in_session,
    get_samsara_import_cache_epoch,
    prepare_guarded_import_commit_in_session,
    stage_import_batch_and_identities_in_session,
    stage_shift_and_summary_writes_in_session,
)
from src.samsara_import_store import (
    FinalizedImportBatchResult,
    finalize_import_batch_in_session,
)
from src.samsara_preview import build_samsara_import_preview_in_session
from tests.conftest import AttrDict

REPO_ROOT = Path(__file__).resolve().parent.parent
SERVICE_PATH = REPO_ROOT / "src" / "samsara_import_service.py"

_MGR_A = AuthContext.manager("fleet.manager@example.com")
_MGR_B = AuthContext.manager("dispatch.lead@example.com")
_VALID_DUMMY_FP = "a" * 64
_WINDOW = DateWindow(start_date=date(2026, 12, 9), end_date=date(2026, 12, 22))
_AS_OF = date(2026, 12, 22)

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
    on_duty_start: str = "2026-12-10T06:00:00-08:00",
    departure: str = "2026-12-10T06:10:00-08:00",
    ret: str = "2026-12-10T12:40:00-08:00",
    off_duty: str = "2026-12-10T13:34:00-08:00",
    drive_hm: str = "06:30",
    duty_hm: str = "07:34",
    break_hm: str = "01:04",
    speed_hm: str = "00:02",
    speed_pct: str = "0.51%",
    target_met: str = "Yes",
    origin_addr: str = "123 DROP_ORIGIN_CANARY Way",
    dest_addr: str = "456 DROP_DESTINATION_CANARY Ave",
    notes: str = "",
    driver_id: str = "DRV-A1",
    shift_id: str = "SH-1001",
    tracked_hm: str = "06:30",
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


def _walk_strings(obj: Any, *, _seen: set[int] | None = None) -> list[str]:
    seen = _seen if _seen is not None else set()
    obj_id = id(obj)
    if obj_id in seen:
        return []
    seen.add(obj_id)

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


async def _table_counts(session: AsyncSession) -> dict[str, int]:
    models = (
        ("driver_profiles", DriverProfileORM),
        ("samsara_driver_mappings", SamsaraDriverMappingORM),
        ("performance_archived_drivers", PerformanceArchivedDriverORM),
        ("samsara_shift_records", SamsaraShiftRecordORM),
        ("samsara_shift_revisions", SamsaraShiftRevisionORM),
        ("samsara_driver_summaries", SamsaraDriverSummaryORM),
        ("samsara_hub_summaries", SamsaraHubSummaryORM),
        ("samsara_import_batches", SamsaraImportBatchORM),
        ("ranking_snapshots", RankingSnapshotORM),
        ("ranking_policy_configs", RankingPolicyConfigORM),
        ("ranking_metric_definitions", RankingMetricDefinitionORM),
        ("performance_exceptions", PerformanceExceptionORM),
    )
    counts: dict[str, int] = {}
    for label, orm_cls in models:
        cnt = await session.scalar(select(func.count()).select_from(orm_cls))
        counts[label] = int(cnt or 0)
    return counts


def _assert_zero_write_sql(statements: list[str]) -> None:
    writes = [
        stmt
        for stmt in statements
        if stmt.lstrip().upper().startswith(_WRITE_SQL_PREFIXES)
    ]
    assert writes == [], f"Unexpected write SQL in Row 26a: {writes}"


@pytest_asyncio.fixture
async def db_engine() -> AsyncGenerator[AsyncEngine, None]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture
def session_factory(db_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(db_engine, expire_on_commit=False)


async def _seed_base_db(session_factory: async_sessionmaker[AsyncSession]) -> None:
    async with session_factory() as session:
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


# ==============================================================================
# 1. STATIC ARCHITECTURE & 26d GATE GUARDS
# ==============================================================================


def test_samsara_import_service_has_zero_streamlit_imports() -> None:
    """Verifies `src/samsara_import_service.py` never imports `streamlit`."""
    tree = ast.parse(SERVICE_PATH.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("streamlit"), (
                    f"Forbidden streamlit import: {alias.name}"
                )
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not mod.startswith("streamlit"), (
                f"Forbidden streamlit import-from: {mod}"
            )


def test_public_commit_entrypoints_exposed_in_26d() -> None:
    """Row 26d gate opened: atomic commit APIs and cache epoch counter are exported."""
    service_exported = set(getattr(samsara_import_service, "__all__", ()))
    for name in (
        "SamsaraImportCommitResult",
        "commit_samsara_import",
        "commit_samsara_import_in_session",
        "get_samsara_import_cache_epoch",
        "prepare_guarded_import_commit_in_session",
        "stage_import_batch_and_identities_in_session",
        "stage_shift_and_summary_writes_in_session",
    ):
        assert hasattr(samsara_import_service, name), (
            f"Expected Row 26d symbol '{name}' on src.samsara_import_service."
        )
        assert name in service_exported, (
            f"Expected Row 26d symbol '{name}' in samsara_import_service.__all__."
        )

    store_exported = set(getattr(samsara_import_store, "__all__", ()))
    for name in (
        "FinalizedImportBatchResult",
        "finalize_import_batch_in_session",
    ):
        assert hasattr(samsara_import_store, name), (
            f"Expected Row 26d symbol '{name}' on src.samsara_import_store."
        )
        assert name in store_exported, (
            f"Expected Row 26d symbol '{name}' in samsara_import_store.__all__."
        )

    assert issubclass(SamsaraImportBlockedError, SamsaraImportCommitError)
    assert issubclass(SamsaraImportStalePreviewError, SamsaraImportCommitError)
    assert issubclass(
        SamsaraImportAcknowledgementRequiredError, SamsaraImportCommitError
    )
    assert issubclass(SamsaraImportCommitError, ValueError)


# ==============================================================================
# 2. FAIL-CLOSED RBAC & INPUT VALIDATION BEFORE ANY SQL
# ==============================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_auth",
    [
        None,
        AuthContext.unauthenticated(),
        AuthContext.driver(passcode_version=1),
        AuthContext.driver(
            passcode_version=1,
            driver_name="Avery",
            driver_pin_verified=True,
            driver_pin_version=1,
        ),
    ],
)
async def test_prepare_guarded_import_commit_denies_unauthorized_before_any_sql(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    bad_auth: AuthContext | None,
) -> None:
    """Fail-closed RBAC rejects None+ambient manager, unauth, and Drivers BEFORE ANY SQL."""
    await _seed_base_db(session_factory)
    # Seed ambient manager session state to prove None auth_context NEVER falls back to UI state.
    fake_state = AttrDict({SESSION_MANAGER_EMAIL_KEY: "fleet.manager@example.com"})
    monkeypatch.setattr(st, "session_state", fake_state)

    upload = RawCsvUpload(
        "shifts.csv",
        _make_csv_bytes(_CSV2_HEADERS, [_make_shift_row(driver_name="Avery")]),
    )
    ack = SamsaraImportAcknowledgement(reviewed_preview_fingerprint=_VALID_DUMMY_FP)

    executed_sql: list[str] = []

    def _on_sql(
        _conn: Any, _cursor: Any, statement: str, *_args: Any, **_kwargs: Any
    ) -> None:
        executed_sql.append(statement)

    event.listen(db_engine.sync_engine, "before_cursor_execute", _on_sql)
    try:
        async with session_factory() as session:
            with pytest.raises(AuthorizationError):
                await prepare_guarded_import_commit_in_session(
                    session,
                    [upload],
                    acknowledgement=ack,
                    auth_context=bad_auth,
                    selected_window=_WINDOW,
                    as_of_date=_AS_OF,
                )
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", _on_sql)

    assert executed_sql == [], (
        f"Expected 0 SQL on unauthorized call, got: {executed_sql}"
    )


def test_acknowledgement_dto_rejects_malformed_fingerprints_and_types() -> None:
    """Strictly validates reviewed_preview_fingerprint, explicitly_acknowledged, and issue IDs."""
    for bad_fp_type in (None, True, False, 12345, ["a" * 64], b"a" * 64):
        with pytest.raises(TypeError):
            SamsaraImportAcknowledgement(
                reviewed_preview_fingerprint=cast(Any, bad_fp_type)
            )

    for bad_fp_val in (
        "",
        "   ",
        "not-a-hex-digest",
        "A" * 64,
        "a" * 63,
        "a" * 65,
        "g" * 64,
    ):
        with pytest.raises(ValueError):
            SamsaraImportAcknowledgement(reviewed_preview_fingerprint=bad_fp_val)

    for bad_bool in (1, 0, "true", None):
        with pytest.raises(TypeError):
            SamsaraImportAcknowledgement(
                reviewed_preview_fingerprint=_VALID_DUMMY_FP,
                explicitly_acknowledged=cast(Any, bad_bool),
            )

    for bad_ids_type in ("issue_1", ["issue_1"], {"issue_1"}, True, 123):
        with pytest.raises(TypeError):
            SamsaraImportAcknowledgement(
                reviewed_preview_fingerprint=_VALID_DUMMY_FP,
                acknowledged_yellow_issue_ids=cast(Any, bad_ids_type),
            )

    with pytest.raises(TypeError):
        SamsaraImportAcknowledgement(
            reviewed_preview_fingerprint=_VALID_DUMMY_FP,
            acknowledged_yellow_issue_ids=cast(Any, (123,)),
        )

    for bad_id_val in ("", "   "):
        with pytest.raises(ValueError):
            SamsaraImportAcknowledgement(
                reviewed_preview_fingerprint=_VALID_DUMMY_FP,
                acknowledged_yellow_issue_ids=(bad_id_val,),
            )


@pytest.mark.asyncio
async def test_prepare_guarded_import_commit_rejects_invalid_ack_before_any_sql(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Malformed/non-DTO or bypassed-init acknowledgement objects fail BEFORE ANY SQL."""
    await _seed_base_db(session_factory)
    upload = RawCsvUpload(
        "shifts.csv",
        _make_csv_bytes(_CSV2_HEADERS, [_make_shift_row(driver_name="Avery")]),
    )

    forged_bool_fp = object.__new__(SamsaraImportAcknowledgement)
    object.__setattr__(forged_bool_fp, "reviewed_preview_fingerprint", True)
    object.__setattr__(forged_bool_fp, "explicitly_acknowledged", False)
    object.__setattr__(forged_bool_fp, "acknowledged_yellow_issue_ids", ())

    forged_blank_fp = object.__new__(SamsaraImportAcknowledgement)
    object.__setattr__(forged_blank_fp, "reviewed_preview_fingerprint", "   ")
    object.__setattr__(forged_blank_fp, "explicitly_acknowledged", False)
    object.__setattr__(forged_blank_fp, "acknowledged_yellow_issue_ids", ())

    executed_sql: list[str] = []

    def _on_sql(
        _conn: Any, _cursor: Any, statement: str, *_args: Any, **_kwargs: Any
    ) -> None:
        executed_sql.append(statement)

    event.listen(db_engine.sync_engine, "before_cursor_execute", _on_sql)
    try:
        async with session_factory() as session:
            for bad_ack, expected_exc in (
                (None, TypeError),
                (True, TypeError),
                ({"reviewed_preview_fingerprint": _VALID_DUMMY_FP}, TypeError),
                (forged_bool_fp, TypeError),
                (forged_blank_fp, ValueError),
            ):
                with pytest.raises(expected_exc):
                    await prepare_guarded_import_commit_in_session(
                        session,
                        [upload],
                        acknowledgement=cast(Any, bad_ack),
                        auth_context=_MGR_A,
                        selected_window=_WINDOW,
                        as_of_date=_AS_OF,
                    )
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", _on_sql)

    assert executed_sql == [], (
        f"Expected 0 SQL on malformed acknowledgement, got: {executed_sql}"
    )


# ==============================================================================
# 3. D-008 LOCK ORDER & ZERO WRITES
# ==============================================================================


@pytest.mark.asyncio
async def test_prepare_guarded_import_commit_acquires_d008_lock_before_preview_reads(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Verifies D-008 outer lock (`system_constraint_params`) runs FIRST before preview reads."""
    await _seed_base_db(session_factory)
    upload = RawCsvUpload(
        "shifts.csv",
        _make_csv_bytes(_CSV2_HEADERS, [_make_shift_row(driver_name="Avery")]),
    )

    async with session_factory() as session:
        before_counts = await _table_counts(session)
        preview_bundle = await build_samsara_import_preview_in_session(
            session,
            [upload],
            auth_context=_MGR_A,
            selected_window=_WINDOW,
            as_of_date=_AS_OF,
        )
        assert preview_bundle.preview.red_count == 0
        assert preview_bundle.preview.yellow_count == 0

    # Confirm the canonical D-008 statement compiles with FOR UPDATE on PostgreSQL.
    pg_sql = str(
        select(SystemConstraintParamsORM)
        .where(SystemConstraintParamsORM.id == 1)
        .with_for_update()
        .compile(dialect=postgresql.dialect())
    )
    assert "FOR UPDATE" in pg_sql.upper()

    executed_sql: list[str] = []

    def _on_sql(
        _conn: Any, _cursor: Any, statement: str, *_args: Any, **_kwargs: Any
    ) -> None:
        executed_sql.append(statement)

    event.listen(db_engine.sync_engine, "before_cursor_execute", _on_sql)
    try:
        async with session_factory() as session:
            guarded = await prepare_guarded_import_commit_in_session(
                session,
                [upload],
                acknowledgement=SamsaraImportAcknowledgement(
                    reviewed_preview_fingerprint=preview_bundle.preview.preview_fingerprint,
                    explicitly_acknowledged=False,
                    acknowledged_yellow_issue_ids=(),
                ),
                auth_context=_MGR_A,
                selected_window=_WINDOW,
                as_of_date=_AS_OF,
            )
            after_counts = await _table_counts(session)
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", _on_sql)

    assert isinstance(guarded, GuardedImportCommitContext)
    assert len(executed_sql) >= 2
    assert "system_constraint_params" in executed_sql[0].lower(), (
        f"Expected D-008 system_constraint_params lock as first SQL, got: {executed_sql[0]}"
    )
    for table_name in (
        "driver_profiles",
        "ranking_policy_configs",
        "samsara_shift_records",
        "samsara_import_batches",
    ):
        later_idxs = [
            i for i, sql in enumerate(executed_sql) if table_name in sql.lower()
        ]
        assert later_idxs, f"Expected preview read on {table_name}"
        assert later_idxs[0] > 0, (
            f"Expected {table_name} read AFTER D-008 lock, got index {later_idxs[0]}"
        )
    _assert_zero_write_sql(executed_sql)
    assert after_counts == before_counts


# ==============================================================================
# 4. RED-ONLY & MIXED RED+YELLOW BLOCKING (EVEN WITH FORGED ACKNOWLEDGEMENT)
# ==============================================================================


@pytest.mark.asyncio
async def test_red_only_upload_blocked_even_with_forged_acknowledgement_and_zero_writes(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """RED-only upload raises SamsaraImportBlockedError even with matching FP + all IDs forged."""
    await _seed_base_db(session_factory)
    red_upload = RawCsvUpload(
        "shifts.csv",
        _make_csv_bytes(
            _CSV2_HEADERS,
            [
                _make_shift_row(
                    driver_name="Unknown Ghost Driver",
                    driver_id="DRV-GHOST",
                    shift_id="SH-RED-1",
                )
            ],
        ),
    )

    async with session_factory() as session:
        before_counts = await _table_counts(session)
        preview_bundle = await build_samsara_import_preview_in_session(
            session,
            [red_upload],
            auth_context=_MGR_A,
            selected_window=_WINDOW,
            as_of_date=_AS_OF,
        )
        assert preview_bundle.preview.red_count >= 1
        assert preview_bundle.preview.yellow_count == 0
        all_issue_ids = tuple(i.issue_id for i in preview_bundle.preview.issues)

    executed_sql: list[str] = []

    def _on_sql(
        _conn: Any, _cursor: Any, statement: str, *_args: Any, **_kwargs: Any
    ) -> None:
        executed_sql.append(statement)

    event.listen(db_engine.sync_engine, "before_cursor_execute", _on_sql)
    try:
        async with session_factory() as session:
            with pytest.raises(SamsaraImportBlockedError) as exc_info:
                await prepare_guarded_import_commit_in_session(
                    session,
                    [red_upload],
                    acknowledgement=SamsaraImportAcknowledgement(
                        reviewed_preview_fingerprint=preview_bundle.preview.preview_fingerprint,
                        explicitly_acknowledged=True,
                        acknowledged_yellow_issue_ids=all_issue_ids,
                    ),
                    auth_context=_MGR_A,
                    selected_window=_WINDOW,
                    as_of_date=_AS_OF,
                )
            after_counts = await _table_counts(session)
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", _on_sql)

    assert exc_info.value.fresh_preview.red_count == preview_bundle.preview.red_count
    assert exc_info.value.fresh_preview.highest_severity is PreviewSeverity.RED
    _assert_zero_write_sql(executed_sql)
    assert after_counts == before_counts


@pytest.mark.asyncio
async def test_mixed_red_and_yellow_upload_blocked_even_with_all_issue_ids(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Mixed RED + YELLOW upload stays strictly blocked (highest severity RED wins)."""
    await _seed_base_db(session_factory)
    mixed_upload = RawCsvUpload(
        "shifts.csv",
        _make_csv_bytes(
            _CSV2_HEADERS,
            [
                # RED: unresolved shift-bearing driver
                _make_shift_row(
                    driver_name="Unknown Ghost Driver",
                    driver_id="DRV-GHOST",
                    shift_id="SH-MIX-RED",
                ),
                # YELLOW: resolved active driver missing speed-tracked denominator
                _make_shift_row(
                    driver_name="Avery",
                    driver_id="DRV-AVERY",
                    shift_id="SH-MIX-YEL",
                    tracked_hm="",
                ),
            ],
        ),
    )

    async with session_factory() as session:
        before_counts = await _table_counts(session)
        preview_bundle = await build_samsara_import_preview_in_session(
            session,
            [mixed_upload],
            auth_context=_MGR_A,
            selected_window=_WINDOW,
            as_of_date=_AS_OF,
        )
        assert preview_bundle.preview.red_count >= 1
        assert preview_bundle.preview.yellow_count >= 1
        assert preview_bundle.preview.highest_severity is PreviewSeverity.RED
        all_ids = tuple(i.issue_id for i in preview_bundle.preview.issues)

    executed_sql: list[str] = []

    def _on_sql(
        _conn: Any, _cursor: Any, statement: str, *_args: Any, **_kwargs: Any
    ) -> None:
        executed_sql.append(statement)

    event.listen(db_engine.sync_engine, "before_cursor_execute", _on_sql)
    try:
        async with session_factory() as session:
            with pytest.raises(SamsaraImportBlockedError) as exc_info:
                await prepare_guarded_import_commit_in_session(
                    session,
                    [mixed_upload],
                    acknowledgement=SamsaraImportAcknowledgement(
                        reviewed_preview_fingerprint=preview_bundle.preview.preview_fingerprint,
                        explicitly_acknowledged=True,
                        acknowledged_yellow_issue_ids=all_ids,
                    ),
                    auth_context=_MGR_A,
                    selected_window=_WINDOW,
                    as_of_date=_AS_OF,
                )
            after_counts = await _table_counts(session)
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", _on_sql)

    assert exc_info.value.fresh_preview.red_count >= 1
    assert exc_info.value.fresh_preview.yellow_count >= 1
    _assert_zero_write_sql(executed_sql)
    assert after_counts == before_counts


# ==============================================================================
# 5. STALE PREVIEW DETECTION ACROSS ALL D-014h INPUTS & CROSS-MANAGER REPLAY
# ==============================================================================


@pytest.mark.asyncio
async def test_stale_preview_rejected_on_every_mutation_and_cross_manager_replay(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Shift, policy, roster, exception, mapping, decision edits & cross-manager replay all fail stale."""
    await _seed_base_db(session_factory)
    ident_avery = CanonicalDriverIdentity.for_scheduler("Avery")

    async with session_factory() as session:
        seed_batch = SamsaraImportBatchORM(
            status="committed",
            window_start_date=_WINDOW.start_date,
            window_end_date=_WINDOW.end_date,
            source_basenames_json=["seed.csv"],
            file_sha256_hashes_json={"seed.csv": "b" * 64},
            content_set_digest="c" * 64,
            reconciliation_json={},
            preview_digest="d" * 64,
            yellow_acknowledgements_json={},
            actor="fleet.manager@example.com",
            committed_at=datetime(2026, 12, 15, 12, 0, tzinfo=UTC),
        )
        session.add(seed_batch)
        await session.flush()

        seed_shift = SamsaraShiftRecordORM(
            canonical_driver_key=ident_avery.canonical_key,
            shift_date=date(2026, 12, 9),
            driving_seconds=23400,
            break_seconds=3600,
            speeding_seconds=60,
            on_duty_seconds=27000,
            speed_tracked_seconds=23400,
            natural_shift_key=compute_natural_shift_key(
                driver_identity=ident_avery,
                shift_date=date(2026, 12, 9),
                on_duty_start_utc=datetime(2026, 12, 9, 14, 0, tzinfo=UTC),
                first_drive_departure_utc=datetime(2026, 12, 9, 14, 10, tzinfo=UTC),
                last_drive_return_utc=datetime(2026, 12, 9, 20, 40, tzinfo=UTC),
                off_duty_utc=datetime(2026, 12, 9, 21, 30, tzinfo=UTC),
                samsara_shift_id="SH-SEED-1",
            ),
            samsara_shift_id="SH-SEED-1",
            source_import_batch_id=seed_batch.id,
            last_updated_batch_id=seed_batch.id,
            version=1,
        )
        session.add(seed_shift)

        seed_mapping = SamsaraDriverMappingORM(
            source_key="id:DRV-AVERY",
            source_label="Avery",
            samsara_driver_id="DRV-AVERY",
            scheduler_driver_name="Avery",
            archived_driver_id=None,
            actor="fleet.manager@example.com",
            version=1,
        )
        session.add(seed_mapping)
        await session.commit()
        seed_shift_id = int(seed_shift.id)
        seed_mapping_id = int(seed_mapping.id)

    upload = RawCsvUpload(
        "shifts.csv",
        _make_csv_bytes(
            _CSV2_HEADERS,
            [
                _make_shift_row(
                    driver_name="Avery",
                    shift_date="2026-12-10",
                    driver_id="DRV-AVERY",
                    shift_id="SH-NEW-10",
                ),
                _make_shift_row(
                    driver_name="Mystery Driver",
                    shift_date="2026-12-11",
                    on_duty_start="2026-12-11T06:00:00-08:00",
                    departure="2026-12-11T06:10:00-08:00",
                    ret="2026-12-11T12:40:00-08:00",
                    off_duty="2026-12-11T13:34:00-08:00",
                    driver_id="DRV-MYST",
                    shift_id="SH-MYST-11",
                ),
            ],
        ),
    )
    base_decisions = (
        IdentityDecision(
            source_identity_key="id:DRV-MYST",
            action=IdentityResolutionAction.ARCHIVE,
            archived_display_label="Mystery Driver",
            external_samsara_id="DRV-MYST",
        ),
    )

    async def _preview_fp(
        *,
        auth: AuthContext = _MGR_A,
        decisions: tuple[IdentityDecision, ...] = base_decisions,
    ) -> str:
        async with session_factory() as session:
            bundle = await build_samsara_import_preview_in_session(
                session,
                [upload],
                auth_context=auth,
                selected_window=_WINDOW,
                identity_decisions=decisions,
                as_of_date=_AS_OF,
            )
            assert bundle.preview.red_count == 0
            return bundle.preview.preview_fingerprint

    async def _assert_stale(
        stale_fp: str,
        *,
        auth: AuthContext = _MGR_A,
        decisions: tuple[IdentityDecision, ...] = base_decisions,
        match_decisions: tuple[ShiftMatchDecision, ...] = (),
    ) -> str:
        executed_sql: list[str] = []

        def _on_sql(
            _conn: Any, _cursor: Any, statement: str, *_args: Any, **_kwargs: Any
        ) -> None:
            executed_sql.append(statement)

        event.listen(db_engine.sync_engine, "before_cursor_execute", _on_sql)
        try:
            async with session_factory() as session:
                before_counts = await _table_counts(session)
                with pytest.raises(SamsaraImportStalePreviewError) as exc_info:
                    await prepare_guarded_import_commit_in_session(
                        session,
                        [upload],
                        acknowledgement=SamsaraImportAcknowledgement(
                            reviewed_preview_fingerprint=stale_fp,
                            explicitly_acknowledged=True,
                        ),
                        auth_context=auth,
                        selected_window=_WINDOW,
                        identity_decisions=decisions,
                        shift_match_decisions=match_decisions,
                        as_of_date=_AS_OF,
                    )
                after_counts = await _table_counts(session)
        finally:
            event.remove(db_engine.sync_engine, "before_cursor_execute", _on_sql)

        fresh = exc_info.value.fresh_preview
        assert fresh.preview_fingerprint != stale_fp
        assert fresh.actor == (auth.manager_email or "")
        _assert_zero_write_sql(executed_sql)
        assert after_counts == before_counts
        return fresh.preview_fingerprint

    # 1. Cross-manager replay (Manager B replays Manager A's valid fingerprint)
    fp_a = await _preview_fp(auth=_MGR_A)
    await _assert_stale(fp_a, auth=_MGR_B)

    # 2a. Decision edit (identity decision changed from ARCHIVE to SKIP with old FP)
    skip_decisions = (
        IdentityDecision(
            source_identity_key="id:DRV-MYST",
            action=IdentityResolutionAction.SKIP,
        ),
    )
    await _assert_stale(fp_a, decisions=skip_decisions)

    # 2b. ShiftMatchDecision edit with old FP
    await _assert_stale(
        fp_a,
        match_decisions=(
            ShiftMatchDecision(incoming_row_key="shifts.csv:2", action="insert_new"),
        ),
    )

    # 3. Shift edit (concurrent DB version bump on SamsaraShiftRecordORM)
    async with session_factory() as session:
        sh = await session.get(SamsaraShiftRecordORM, seed_shift_id)
        assert sh is not None
        sh.version = 2
        await session.commit()
    fp_after_shift = await _assert_stale(fp_a)

    # 4. Policy edit (driving_target_minutes changed)
    async with session_factory() as session:
        pol = await session.get(RankingPolicyConfigORM, 1)
        assert pol is not None
        pol.driving_target_minutes = 400
        await session.commit()
    fp_after_policy = await _assert_stale(fp_after_shift)

    # 5. Roster edit (Jordan shift_type changed)
    async with session_factory() as session:
        drv = await session.get(DriverProfileORM, "Jordan")
        assert drv is not None
        drv.shift_type = "Morning"
        await session.commit()
    fp_after_roster = await _assert_stale(fp_after_policy)

    # 6. Exception edit (new operational exception inserted)
    async with session_factory() as session:
        session.add(
            PerformanceExceptionORM(
                canonical_driver_key=ident_avery.canonical_key,
                shift_date=date(2026, 12, 10),
                category="vehicle_failure",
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
            )
        )
        await session.commit()
    fp_after_exc = await _assert_stale(fp_after_roster)

    # 7. Mapping edit (SamsaraDriverMappingORM version bumped)
    async with session_factory() as session:
        mp = await session.get(SamsaraDriverMappingORM, seed_mapping_id)
        assert mp is not None
        mp.version = 2
        await session.commit()
    await _assert_stale(fp_after_exc)


# ==============================================================================
# 6. YELLOW EXPLICIT ACKNOWLEDGEMENT & MISMATCHED CSV 1 / MISSING DENOMINATOR
# ==============================================================================


def _build_yellow_mismatched_and_missing_tracked_uploads() -> tuple[
    RawCsvUpload, RawCsvUpload
]:
    """Builds CSV 1 + CSV 2 uploads with BOTH a mismatched CSV 1 row AND missing tracked speed."""
    csv2 = RawCsvUpload(
        "shifts.csv",
        _make_csv_bytes(
            _CSV2_HEADERS,
            [
                _make_shift_row(
                    driver_name="Avery",
                    shift_date="2026-12-10",
                    drive_hm="06:30",
                    speed_hm="00:02",
                    driver_id="DRV-AVERY",
                    shift_id="SH-YEL-1",
                    tracked_hm="",  # Missing speed-tracked denominator -> YELLOW
                ),
            ],
        ),
    )
    # Intentionally mismatched CSV 1 summary (total drive 08:00 vs actual 06:30 -> material YELLOW)
    csv1 = RawCsvUpload(
        "drivers.csv",
        _make_csv_bytes(
            _CSV1_HEADERS,
            [
                [
                    "Avery",
                    "Active",
                    "1",
                    "08:00",
                    "08:00",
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
                    "DRV-AVERY",
                ]
            ],
        ),
    )
    return csv1, csv2


@pytest.mark.asyncio
async def test_yellow_upload_rejects_missing_bare_bool_partial_or_stale_ids(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """YELLOW upload rejects unchecked, bare True, partial, extra, or stale yellow IDs (0 writes)."""
    await _seed_base_db(session_factory)
    csv1, csv2 = _build_yellow_mismatched_and_missing_tracked_uploads()

    async with session_factory() as session:
        before_counts = await _table_counts(session)
        preview_bundle = await build_samsara_import_preview_in_session(
            session,
            [csv1, csv2],
            auth_context=_MGR_A,
            selected_window=_WINDOW,
            as_of_date=_AS_OF,
        )
        assert preview_bundle.preview.red_count == 0
        assert preview_bundle.preview.yellow_count >= 2
        fp = preview_bundle.preview.preview_fingerprint
        exact_yellow_ids = preview_bundle.preview.yellow_issue_ids

    rejected_acks = (
        # Unchecked, empty
        SamsaraImportAcknowledgement(
            reviewed_preview_fingerprint=fp,
            explicitly_acknowledged=False,
            acknowledged_yellow_issue_ids=(),
        ),
        # Unchecked even with exact IDs
        SamsaraImportAcknowledgement(
            reviewed_preview_fingerprint=fp,
            explicitly_acknowledged=False,
            acknowledged_yellow_issue_ids=exact_yellow_ids,
        ),
        # Bare boolean True with empty IDs
        SamsaraImportAcknowledgement(
            reviewed_preview_fingerprint=fp,
            explicitly_acknowledged=True,
            acknowledged_yellow_issue_ids=(),
        ),
        # Partial subset of yellow IDs
        SamsaraImportAcknowledgement(
            reviewed_preview_fingerprint=fp,
            explicitly_acknowledged=True,
            acknowledged_yellow_issue_ids=(exact_yellow_ids[0],),
        ),
        # Extra/outdated ID alongside exact IDs
        SamsaraImportAcknowledgement(
            reviewed_preview_fingerprint=fp,
            explicitly_acknowledged=True,
            acknowledged_yellow_issue_ids=(*exact_yellow_ids, "stale_yellow_999999"),
        ),
        # Wrong IDs of same cardinality
        SamsaraImportAcknowledgement(
            reviewed_preview_fingerprint=fp,
            explicitly_acknowledged=True,
            acknowledged_yellow_issue_ids=tuple(
                f"stale_id_{idx}" for idx in range(len(exact_yellow_ids))
            ),
        ),
    )

    executed_sql: list[str] = []

    def _on_sql(
        _conn: Any, _cursor: Any, statement: str, *_args: Any, **_kwargs: Any
    ) -> None:
        executed_sql.append(statement)

    event.listen(db_engine.sync_engine, "before_cursor_execute", _on_sql)
    try:
        async with session_factory() as session:
            for bad_ack in rejected_acks:
                with pytest.raises(
                    SamsaraImportAcknowledgementRequiredError
                ) as exc_info:
                    await prepare_guarded_import_commit_in_session(
                        session,
                        [csv1, csv2],
                        acknowledgement=bad_ack,
                        auth_context=_MGR_A,
                        selected_window=_WINDOW,
                        as_of_date=_AS_OF,
                    )
                assert exc_info.value.required_yellow_issue_ids == exact_yellow_ids
                assert exc_info.value.fresh_preview.preview_fingerprint == fp
            after_counts = await _table_counts(session)
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", _on_sql)

    _assert_zero_write_sql(executed_sql)
    assert after_counts == before_counts


@pytest.mark.asyncio
async def test_yellow_upload_valid_ack_succeeds_and_never_validates_mismatched_csv1_or_speed(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Exact yellow ack succeeds cleanly, emits sanitized ack record, and keeps CSV1 MISMATCHED & speed UNAVAILABLE."""
    await _seed_base_db(session_factory)
    csv1, csv2 = _build_yellow_mismatched_and_missing_tracked_uploads()

    async with session_factory() as session:
        before_counts = await _table_counts(session)
        preview_bundle = await build_samsara_import_preview_in_session(
            session,
            [csv1, csv2],
            auth_context=_MGR_A,
            selected_window=_WINDOW,
            as_of_date=_AS_OF,
        )
        fp = preview_bundle.preview.preview_fingerprint
        exact_yellow_ids = preview_bundle.preview.yellow_issue_ids
        assert preview_bundle.preview.red_count == 0
        assert len(exact_yellow_ids) >= 2

    executed_sql: list[str] = []

    def _on_sql(
        _conn: Any, _cursor: Any, statement: str, *_args: Any, **_kwargs: Any
    ) -> None:
        executed_sql.append(statement)

    event.listen(db_engine.sync_engine, "before_cursor_execute", _on_sql)
    try:
        async with session_factory() as session:
            # Submit in reversed order to verify order-independent exact set equality.
            guarded = await prepare_guarded_import_commit_in_session(
                session,
                [csv1, csv2],
                acknowledgement=SamsaraImportAcknowledgement(
                    reviewed_preview_fingerprint=fp,
                    explicitly_acknowledged=True,
                    acknowledged_yellow_issue_ids=tuple(reversed(exact_yellow_ids)),
                ),
                auth_context=_MGR_A,
                selected_window=_WINDOW,
                as_of_date=_AS_OF,
            )
            after_counts = await _table_counts(session)
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", _on_sql)

    _assert_zero_write_sql(executed_sql)
    assert after_counts == before_counts

    assert guarded.actor == "fleet.manager@example.com"
    assert guarded.acknowledged_yellow_issue_ids == exact_yellow_ids
    assert guarded.checked_at_utc.tzinfo is not None

    ack_record = guarded.yellow_acknowledgement_record
    assert ack_record is not None
    assert ack_record["actor"] == "fleet.manager@example.com"
    assert ack_record["reviewed_digest"] == fp
    assert tuple(cast(Any, ack_record["acknowledged_issue_ids"])) == exact_yellow_ids
    parsed_ts = datetime.fromisoformat(str(ack_record["timestamp"]))
    assert parsed_ts.tzinfo is not None
    # Verify JSON-serializable and free of address canaries.
    serialized = json.dumps(dict(ack_record))
    assert "DROP_ORIGIN_CANARY" not in serialized
    assert "DROP_DESTINATION_CANARY" not in serialized

    all_ctx_strings = "\n".join(_walk_strings(guarded))
    assert "DROP_ORIGIN_CANARY" not in all_ctx_strings
    assert "DROP_DESTINATION_CANARY" not in all_ctx_strings

    # D-014h invariant: acknowledgement NEVER validates mismatched CSV 1 or grants speed denominator!
    avery_key = CanonicalDriverIdentity.for_scheduler("Avery").canonical_key
    avery_validations = [
        v
        for v in guarded.preview_bundle.preview.driver_validations
        if v.resolved_identity is not None
        and v.resolved_identity.canonical_key == avery_key
    ]
    assert len(avery_validations) == 1
    assert avery_validations[0].validation_result is SummaryValidationResult.MISMATCHED
    assert avery_validations[0].speed_bridge_eligible is False

    avery_summaries = [
        s
        for s in guarded.preview_bundle.reconciled.driver_summaries
        if s.resolved_identity is not None
        and s.resolved_identity.canonical_key == avery_key
    ]
    assert len(avery_summaries) == 1
    assert avery_summaries[0].validation_result is SummaryValidationResult.MISMATCHED

    avery_safety = guarded.preview_bundle.reconciled.driver_safety_by_key[avery_key]
    assert avery_safety.provenance is SpeedingProvenance.UNAVAILABLE
    assert avery_safety.pooled_speeding_pct is None


@pytest.mark.asyncio
async def test_mixed_transition_red_to_yellow_to_stale_to_valid_ack(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Drives RED -> resolve ARCHIVE -> YELLOW blocked -> stale on policy edit -> fresh valid ack."""
    await _seed_base_db(session_factory)
    upload = RawCsvUpload(
        "shifts.csv",
        _make_csv_bytes(
            _CSV2_HEADERS,
            [
                # RED unresolved shift-bearing driver
                _make_shift_row(
                    driver_name="Retired Driver 18",
                    driver_id="D18",
                    shift_id="SH-TR-18",
                ),
                # YELLOW missing speed-tracked denominator
                _make_shift_row(
                    driver_name="Avery",
                    driver_id="DRV-AVERY",
                    shift_id="SH-TR-AV",
                    tracked_hm="",
                ),
            ],
        ),
    )

    # 1. Mixed upload starts RED -> blocked even with forged acknowledgement
    async with session_factory() as session:
        p1 = await build_samsara_import_preview_in_session(
            session,
            [upload],
            auth_context=_MGR_A,
            selected_window=_WINDOW,
            as_of_date=_AS_OF,
        )
        assert p1.preview.highest_severity is PreviewSeverity.RED
        with pytest.raises(SamsaraImportBlockedError):
            await prepare_guarded_import_commit_in_session(
                session,
                [upload],
                acknowledgement=SamsaraImportAcknowledgement(
                    reviewed_preview_fingerprint=p1.preview.preview_fingerprint,
                    explicitly_acknowledged=True,
                    acknowledged_yellow_issue_ids=tuple(
                        i.issue_id for i in p1.preview.issues
                    ),
                ),
                auth_context=_MGR_A,
                selected_window=_WINDOW,
                as_of_date=_AS_OF,
            )

    # 2. Choose ARCHIVE for D18 -> remaining YELLOW still blocked without ack
    archive_d18 = (
        IdentityDecision(
            source_identity_key="id:D18",
            action=IdentityResolutionAction.ARCHIVE,
            archived_display_label="Retired Driver 18",
            external_samsara_id="D18",
        ),
    )
    async with session_factory() as session:
        p2 = await build_samsara_import_preview_in_session(
            session,
            [upload],
            auth_context=_MGR_A,
            selected_window=_WINDOW,
            identity_decisions=archive_d18,
            as_of_date=_AS_OF,
        )
        assert p2.preview.red_count == 0
        assert p2.preview.yellow_count >= 1
        with pytest.raises(SamsaraImportAcknowledgementRequiredError):
            await prepare_guarded_import_commit_in_session(
                session,
                [upload],
                acknowledgement=SamsaraImportAcknowledgement(
                    reviewed_preview_fingerprint=p2.preview.preview_fingerprint,
                    explicitly_acknowledged=False,
                    acknowledged_yellow_issue_ids=(),
                ),
                auth_context=_MGR_A,
                selected_window=_WINDOW,
                identity_decisions=archive_d18,
                as_of_date=_AS_OF,
            )

    # 3. Concurrent policy mutation invalidates p2 confirmation
    async with session_factory() as session:
        pol = await session.get(RankingPolicyConfigORM, 1)
        assert pol is not None
        pol.scorecard_drive_weight = Decimal(55)
        await session.commit()

    async with session_factory() as session:
        with pytest.raises(SamsaraImportStalePreviewError) as stale_exc:
            await prepare_guarded_import_commit_in_session(
                session,
                [upload],
                acknowledgement=SamsaraImportAcknowledgement(
                    reviewed_preview_fingerprint=p2.preview.preview_fingerprint,
                    explicitly_acknowledged=True,
                    acknowledged_yellow_issue_ids=p2.preview.yellow_issue_ids,
                ),
                auth_context=_MGR_A,
                selected_window=_WINDOW,
                identity_decisions=archive_d18,
                as_of_date=_AS_OF,
            )
        fresh = stale_exc.value.fresh_preview

        # 4. Re-submit with refreshed preview fingerprint + exact yellow IDs -> succeeds!
        guarded = await prepare_guarded_import_commit_in_session(
            session,
            [upload],
            acknowledgement=SamsaraImportAcknowledgement(
                reviewed_preview_fingerprint=fresh.preview_fingerprint,
                explicitly_acknowledged=True,
                acknowledged_yellow_issue_ids=fresh.yellow_issue_ids,
            ),
            auth_context=_MGR_A,
            selected_window=_WINDOW,
            identity_decisions=archive_d18,
            as_of_date=_AS_OF,
        )
        assert guarded.acknowledged_yellow_issue_ids == fresh.yellow_issue_ids
        assert guarded.yellow_acknowledgement_record is not None
        assert (
            guarded.yellow_acknowledgement_record["reviewed_digest"]
            == fresh.preview_fingerprint
        )


# ==============================================================================
# 7. GREEN / BLUE-ONLY UPLOAD CLEAN PASS (NO CHECKBOX REQUIRED)
# ==============================================================================


@pytest.mark.asyncio
async def test_green_blue_only_upload_succeeds_without_checkbox_and_zero_writes(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """GREEN/BLUE-only upload (incl. blank duty log) passes with explicitly_acknowledged=False."""
    await _seed_base_db(session_factory)
    # Blank duty fields produce GREEN_BLUE DUTY_LOG_INCOMPLETE, zero RED and zero YELLOW.
    green_blue_upload = RawCsvUpload(
        "shifts.csv",
        _make_csv_bytes(
            _CSV2_HEADERS,
            [
                _make_shift_row(
                    driver_name="Avery",
                    on_duty_start="",
                    off_duty="",
                    duty_hm="",
                    notes="Incomplete duty log",
                    driver_id="DRV-AVERY",
                    shift_id="SH-GB-1",
                    tracked_hm="06:30",
                )
            ],
        ),
    )

    async with session_factory() as session:
        before_counts = await _table_counts(session)
        preview_bundle = await build_samsara_import_preview_in_session(
            session,
            [green_blue_upload],
            auth_context=_MGR_A,
            selected_window=_WINDOW,
            as_of_date=_AS_OF,
        )
        assert preview_bundle.preview.red_count == 0
        assert preview_bundle.preview.yellow_count == 0
        assert preview_bundle.preview.green_blue_count >= 1
        assert preview_bundle.preview.highest_severity is PreviewSeverity.GREEN_BLUE
        fp = preview_bundle.preview.preview_fingerprint

    executed_sql: list[str] = []

    def _on_sql(
        _conn: Any, _cursor: Any, statement: str, *_args: Any, **_kwargs: Any
    ) -> None:
        executed_sql.append(statement)

    event.listen(db_engine.sync_engine, "before_cursor_execute", _on_sql)
    try:
        async with session_factory() as session:
            guarded = await prepare_guarded_import_commit_in_session(
                session,
                [green_blue_upload],
                acknowledgement=SamsaraImportAcknowledgement(
                    reviewed_preview_fingerprint=fp,
                    explicitly_acknowledged=False,
                    acknowledged_yellow_issue_ids=(),
                ),
                auth_context=_MGR_A,
                selected_window=_WINDOW,
                as_of_date=_AS_OF,
            )

            # Forged non-empty yellow issue IDs on a GREEN-only preview must still be rejected.
            with pytest.raises(SamsaraImportAcknowledgementRequiredError) as exc_info:
                await prepare_guarded_import_commit_in_session(
                    session,
                    [green_blue_upload],
                    acknowledgement=SamsaraImportAcknowledgement(
                        reviewed_preview_fingerprint=fp,
                        explicitly_acknowledged=True,
                        acknowledged_yellow_issue_ids=("forged_yellow_id",),
                    ),
                    auth_context=_MGR_A,
                    selected_window=_WINDOW,
                    as_of_date=_AS_OF,
                )
            assert exc_info.value.required_yellow_issue_ids == ()
            after_counts = await _table_counts(session)
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", _on_sql)

    _assert_zero_write_sql(executed_sql)
    assert after_counts == before_counts
    assert guarded.actor == "fleet.manager@example.com"
    assert guarded.acknowledged_yellow_issue_ids == ()
    assert guarded.yellow_acknowledgement_record is None
    assert guarded.has_yellow_acknowledgement is False
    assert guarded.preview_bundle.preview.preview_fingerprint == fp


@pytest.mark.asyncio
async def test_pure_zero_issue_green_upload_and_context_invariants(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Zero-issue upload passes cleanly and GuardedImportCommitContext rejects invalid state."""
    await _seed_base_db(session_factory)
    clean_upload = RawCsvUpload(
        "shifts.csv",
        _make_csv_bytes(_CSV2_HEADERS, [_make_shift_row(driver_name="Avery")]),
    )
    red_upload = RawCsvUpload(
        "shifts.csv",
        _make_csv_bytes(
            _CSV2_HEADERS,
            [_make_shift_row(driver_name="Unknown Ghost", driver_id="GHOST1")],
        ),
    )

    async with session_factory() as session:
        clean_bundle = await build_samsara_import_preview_in_session(
            session,
            [clean_upload],
            auth_context=_MGR_A,
            selected_window=_WINDOW,
            as_of_date=_AS_OF,
        )
        assert clean_bundle.preview.red_count == 0
        assert clean_bundle.preview.yellow_count == 0
        assert clean_bundle.preview.green_blue_count == 0
        assert clean_bundle.preview.highest_severity is None

        guarded = await prepare_guarded_import_commit_in_session(
            session,
            [clean_upload],
            acknowledgement=SamsaraImportAcknowledgement(
                reviewed_preview_fingerprint=clean_bundle.preview.preview_fingerprint,
            ),
            auth_context=_MGR_A,
            selected_window=_WINDOW,
            as_of_date=_AS_OF,
        )
        assert guarded.acknowledged_yellow_issue_ids == ()
        assert guarded.yellow_acknowledgement_record is None
        assert guarded.preview == clean_bundle.preview
        assert guarded.is_noop is False

        red_bundle = await build_samsara_import_preview_in_session(
            session,
            [red_upload],
            auth_context=_MGR_A,
            selected_window=_WINDOW,
            as_of_date=_AS_OF,
        )
        assert red_bundle.preview.red_count > 0

    now_utc = datetime.now(UTC)
    with pytest.raises(ValueError, match="RED-blocked"):
        GuardedImportCommitContext(
            actor="fleet.manager@example.com",
            preview_bundle=red_bundle,
            acknowledged_yellow_issue_ids=(),
            yellow_acknowledgement_record=None,
            checked_at_utc=now_utc,
        )

    with pytest.raises(ValueError, match="timezone-aware"):
        GuardedImportCommitContext(
            actor="fleet.manager@example.com",
            preview_bundle=clean_bundle,
            acknowledged_yellow_issue_ids=(),
            yellow_acknowledgement_record=None,
            checked_at_utc=datetime(2026, 12, 22, 12, 0),
        )

    with pytest.raises(ValueError, match="must be None"):
        GuardedImportCommitContext(
            actor="fleet.manager@example.com",
            preview_bundle=clean_bundle,
            acknowledged_yellow_issue_ids=(),
            yellow_acknowledgement_record={"actor": "fleet.manager@example.com"},
            checked_at_utc=now_utc,
        )


# ==============================================================================
# 8. ROW 26b — BATCH & IDENTITY STAGING INSIDE CALLER TRANSACTION
# ==============================================================================


async def _prepare_valid_guarded_ctx(
    session: AsyncSession,
    uploads: list[RawCsvUpload],
    *,
    auth: AuthContext = _MGR_A,
    selected_window: DateWindow | None = _WINDOW,
    identity_decisions: tuple[IdentityDecision, ...] = (),
    as_of_date: date = _AS_OF,
) -> GuardedImportCommitContext:
    bundle = await build_samsara_import_preview_in_session(
        session,
        uploads,
        auth_context=auth,
        selected_window=selected_window,
        identity_decisions=identity_decisions,
        as_of_date=as_of_date,
    )
    assert bundle.preview.red_count == 0
    has_yellow = bundle.preview.yellow_count > 0
    return await prepare_guarded_import_commit_in_session(
        session,
        uploads,
        acknowledgement=SamsaraImportAcknowledgement(
            reviewed_preview_fingerprint=bundle.preview.preview_fingerprint,
            explicitly_acknowledged=has_yellow,
            acknowledged_yellow_issue_ids=bundle.preview.yellow_issue_ids
            if has_yellow
            else (),
        ),
        auth_context=auth,
        selected_window=selected_window,
        identity_decisions=identity_decisions,
        as_of_date=as_of_date,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_auth",
    [
        None,
        AuthContext.unauthenticated(),
        AuthContext.driver(passcode_version=1),
        AuthContext.driver(
            passcode_version=1,
            driver_name="Avery",
            driver_pin_verified=True,
            driver_pin_version=1,
        ),
    ],
)
async def test_stage_batch_and_identities_denies_unauthorized_before_any_sql(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    bad_auth: AuthContext | None,
) -> None:
    """Row 26b fail-closed RBAC denies None+ambient mgr, unauth, and Drivers BEFORE ANY SQL."""
    await _seed_base_db(session_factory)
    fake_state = AttrDict({SESSION_MANAGER_EMAIL_KEY: "fleet.manager@example.com"})
    monkeypatch.setattr(st, "session_state", fake_state)

    upload = RawCsvUpload(
        "shifts.csv",
        _make_csv_bytes(_CSV2_HEADERS, [_make_shift_row(driver_name="Avery")]),
    )
    async with session_factory() as session:
        guarded = await _prepare_valid_guarded_ctx(session, [upload])

    executed_sql: list[str] = []

    def _on_sql(
        _conn: Any, _cursor: Any, statement: str, *_args: Any, **_kwargs: Any
    ) -> None:
        executed_sql.append(statement)

    event.listen(db_engine.sync_engine, "before_cursor_execute", _on_sql)
    try:
        async with session_factory() as session:
            with pytest.raises(AuthorizationError):
                await stage_import_batch_and_identities_in_session(
                    session,
                    guarded,
                    auth_context=bad_auth,
                )
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", _on_sql)

    assert executed_sql == [], (
        f"Expected 0 SQL on unauthorized 26b call, got: {executed_sql}"
    )


@pytest.mark.asyncio
async def test_stage_batch_sanitizes_filenames_and_strips_canaries_and_notes(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Stages preview batch with stripped path-traversal filenames and zero address/note canaries."""
    await _seed_base_db(session_factory)
    dirty_upload = RawCsvUpload(
        r"..\..\secret\C:\Users\ops\2026\shifts_week1.csv",
        _make_csv_bytes(
            _CSV2_HEADERS,
            [
                _make_shift_row(
                    driver_name="Avery",
                    origin_addr="999 DROP_ORIGIN_CANARY Blvd",
                    dest_addr="888 DROP_DESTINATION_CANARY St",
                    notes="CANARY_MGR_NOTE confidential free text",
                )
            ],
        ),
    )

    async with session_factory() as session:
        guarded = await _prepare_valid_guarded_ctx(session, [dirty_upload])
        staged = await stage_import_batch_and_identities_in_session(
            session,
            guarded,
            auth_context=_MGR_A,
        )
        assert isinstance(staged, StagedBatchIdentityResult)
        assert staged.is_noop_duplicate is False
        assert staged.batch_id is not None
        assert staged.existing_committed_batch_id is None
        assert staged.staged_basenames == ("shifts_week1.csv",)

        batch_row = await session.get(SamsaraImportBatchORM, staged.batch_id)
        assert batch_row is not None
        assert batch_row.status == "preview"
        assert batch_row.committed_at is None
        assert batch_row.window_start_date == _WINDOW.start_date
        assert batch_row.window_end_date == _WINDOW.end_date
        assert batch_row.source_basenames_json == ["shifts_week1.csv"]
        assert list(batch_row.file_sha256_hashes_json.keys()) == ["shifts_week1.csv"]
        assert batch_row.content_set_digest == guarded.preview.source_digest
        assert batch_row.preview_digest == guarded.preview.preview_fingerprint
        assert batch_row.inserted_shift_count == 1
        assert batch_row.updated_shift_count == 0
        assert batch_row.unchanged_shift_count == 0
        assert batch_row.skipped_shift_count == 0
        assert batch_row.actor == "fleet.manager@example.com"

        dumped = json.dumps(
            {
                "basenames": batch_row.source_basenames_json,
                "hashes": batch_row.file_sha256_hashes_json,
                "reconciliation": batch_row.reconciliation_json,
                "yellow_acks": batch_row.yellow_acknowledgements_json,
                "actor": batch_row.actor,
            }
        )
        for forbidden in (
            "DROP_ORIGIN_CANARY",
            "DROP_DESTINATION_CANARY",
            "CANARY_MGR_NOTE",
            "..",
            "Users",
        ):
            assert forbidden not in dumped

        # No shift/revision/summary rows written in Row 26b
        counts = await _table_counts(session)
        assert counts["samsara_shift_records"] == 0
        assert counts["samsara_shift_revisions"] == 0
        assert counts["samsara_driver_summaries"] == 0
        assert counts["samsara_hub_summaries"] == 0
        assert counts["ranking_snapshots"] == 0


@pytest.mark.asyncio
async def test_stage_archive_choice_resolves_provisional_id_reuses_and_zero_active_enrollment(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """ARCHIVE creates/reuses archived driver + mapping, maps provisional->real ID, never touches driver_profiles."""
    await _seed_base_db(session_factory)
    upload = RawCsvUpload(
        "shifts.csv",
        _make_csv_bytes(
            _CSV2_HEADERS,
            [
                _make_shift_row(
                    driver_name="Fixture Driver 18",
                    driver_id="D18",
                    shift_id="SH-D18-1",
                )
            ],
        ),
    )
    archive_decision = (
        IdentityDecision(
            source_identity_key="id:D18",
            action=IdentityResolutionAction.ARCHIVE,
            archived_display_label="Fixture Driver 18",
            external_samsara_id="D18",
        ),
    )

    # First import: creates new PerformanceArchivedDriverORM + SamsaraDriverMappingORM
    async with session_factory() as session:
        before_profiles = list(
            (
                await session.execute(
                    select(DriverProfileORM.name, DriverProfileORM.status)
                )
            ).all()
        )
        guarded = await _prepare_valid_guarded_ctx(
            session, [upload], identity_decisions=archive_decision
        )
        prov_ident = (
            guarded.reconciled.proposal.provisional_archived_identities_by_source_key[
                "id:D18"
            ]
        )
        staged = await stage_import_batch_and_identities_in_session(
            session, guarded, auth_context=_MGR_A
        )
        assert staged.is_noop_duplicate is False
        assert staged.batch_id is not None
        assert len(staged.created_archived_driver_ids) == 1
        assert staged.reused_archived_driver_ids == ()
        assert len(staged.upserted_mapping_ids) == 1

        real_arch_id = staged.created_archived_driver_ids[0]
        real_ident = staged.resolved_identities_by_source_key["id:D18"]
        assert real_ident.kind is DriverIdentityKind.ARCHIVED
        assert real_ident.archived_driver_id == real_arch_id
        assert real_ident.canonical_key == f"archived:{real_arch_id}"
        assert (
            staged.provisional_to_real_identity_map[prov_ident.canonical_key]
            == real_ident
        )

        arch_row = await session.get(PerformanceArchivedDriverORM, real_arch_id)
        assert arch_row is not None
        assert arch_row.display_label == "Fixture Driver 18"
        assert arch_row.normalized_label == "fixture driver 18"
        assert arch_row.samsara_driver_id == "D18"
        assert arch_row.created_by == "fleet.manager@example.com"

        map_row = await session.get(
            SamsaraDriverMappingORM, staged.upserted_mapping_ids[0]
        )
        assert map_row is not None
        assert map_row.source_key == "id:D18"
        assert map_row.scheduler_driver_name is None
        assert map_row.archived_driver_id == real_arch_id
        assert map_row.version == 1

        # Zero active enrollment: driver_profiles strictly identical
        after_profiles = list(
            (
                await session.execute(
                    select(DriverProfileORM.name, DriverProfileORM.status)
                )
            ).all()
        )
        assert after_profiles == before_profiles
        await session.commit()

    # Second import with a second shift for D18: reuses existing archived driver (no duplicate!)
    upload2 = RawCsvUpload(
        "shifts_w2.csv",
        _make_csv_bytes(
            _CSV2_HEADERS,
            [
                _make_shift_row(
                    driver_name="Fixture Driver 18",
                    shift_date="2026-12-11",
                    on_duty_start="2026-12-11T06:00:00-08:00",
                    departure="2026-12-11T06:10:00-08:00",
                    ret="2026-12-11T12:40:00-08:00",
                    off_duty="2026-12-11T13:34:00-08:00",
                    driver_id="D18",
                    shift_id="SH-D18-2",
                )
            ],
        ),
    )
    async with session_factory() as session:
        guarded2 = await _prepare_valid_guarded_ctx(
            session, [upload2], identity_decisions=archive_decision
        )
        staged2 = await stage_import_batch_and_identities_in_session(
            session, guarded2, auth_context=_MGR_A
        )
        assert staged2.created_archived_driver_ids == ()
        assert staged2.reused_archived_driver_ids == (real_arch_id,)
        assert (
            staged2.resolved_identities_by_source_key["id:D18"].archived_driver_id
            == real_arch_id
        )
        total_arch = await session.scalar(
            select(func.count()).select_from(PerformanceArchivedDriverORM)
        )
        assert int(total_arch or 0) == 1


@pytest.mark.asyncio
async def test_stage_archive_never_merges_distinct_samsara_ids_or_idless_same_name(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Same-name archived drivers with distinct IDs or ID-less entries never silently merge."""
    await _seed_base_db(session_factory)
    async with session_factory() as session:
        idless_seed = PerformanceArchivedDriverORM(
            display_label="John Smith",
            normalized_label="john smith",
            samsara_driver_id=None,
            created_by="fleet.manager@example.com",
        )
        session.add(idless_seed)
        await session.commit()
        idless_seed_id = int(idless_seed.id)

    # Counterexample A: two distinct Samsara IDs ("D-200" and "D-300") both named "John Smith"
    # must NEVER merge onto the pre-existing ID-less "John Smith" or onto each other.
    upload_a = RawCsvUpload(
        "shifts_john_ids.csv",
        _make_csv_bytes(
            _CSV2_HEADERS,
            [
                _make_shift_row(
                    driver_name="John Smith",
                    driver_id="D-200",
                    shift_id="SH-JS-200",
                ),
                _make_shift_row(
                    driver_name="John Smith",
                    driver_id="D-300",
                    shift_id="SH-JS-300",
                ),
            ],
        ),
    )
    decisions_a = (
        IdentityDecision(
            source_identity_key="id:D-200",
            action=IdentityResolutionAction.ARCHIVE,
            archived_display_label="John Smith",
            external_samsara_id="D-200",
        ),
        IdentityDecision(
            source_identity_key="id:D-300",
            action=IdentityResolutionAction.ARCHIVE,
            archived_display_label="John Smith",
            external_samsara_id="D-300",
        ),
    )
    async with session_factory() as session:
        guarded_a = await _prepare_valid_guarded_ctx(
            session, [upload_a], identity_decisions=decisions_a
        )
        staged_a = await stage_import_batch_and_identities_in_session(
            session, guarded_a, auth_context=_MGR_A
        )
        id_200 = staged_a.resolved_identities_by_source_key[
            "id:D-200"
        ].archived_driver_id
        id_300 = staged_a.resolved_identities_by_source_key[
            "id:D-300"
        ].archived_driver_id
        assert id_200 is not None
        assert id_300 is not None
        assert len({idless_seed_id, id_200, id_300}) == 3
        assert staged_a.reused_archived_driver_ids == ()
        await session.commit()

    # Counterexample B (unambiguous single ID-less reuse): archiving ID-less "John Smith"
    # alongside existing ID-bearing D-200/D-300 reuses the single ID-less row cleanly.
    upload_idless = RawCsvUpload(
        "shifts_john_idless.csv",
        _make_csv_bytes(
            _CSV2_HEADERS,
            [
                _make_shift_row(
                    driver_name="John Smith",
                    driver_id="",
                    shift_id="SH-JS-IDLESS",
                )
            ],
        ),
    )
    decision_idless = (
        IdentityDecision(
            source_identity_key="name:john smith",
            action=IdentityResolutionAction.ARCHIVE,
            archived_display_label="John Smith",
        ),
    )
    async with session_factory() as session:
        guarded_b = await _prepare_valid_guarded_ctx(
            session, [upload_idless], identity_decisions=decision_idless
        )
        staged_b = await stage_import_batch_and_identities_in_session(
            session, guarded_b, auth_context=_MGR_A
        )
        assert (
            staged_b.resolved_identities_by_source_key[
                "name:john smith"
            ].archived_driver_id
            == idless_seed_id
        )
        assert staged_b.reused_archived_driver_ids == (idless_seed_id,)
        assert staged_b.created_archived_driver_ids == ()
        await session.commit()

    # Same-batch isolation: ID-bearing "Jane Doe" (id:D-400) + ID-less "Jane Doe" in ONE batch
    # must create two separate PerformanceArchivedDriverORM rows (never merge ID-less onto D-400).
    upload_same_batch = RawCsvUpload(
        "shifts_jane_same_batch.csv",
        _make_csv_bytes(
            _CSV2_HEADERS,
            [
                _make_shift_row(
                    driver_name="Jane Doe",
                    driver_id="D-400",
                    shift_id="SH-JD-400",
                ),
                _make_shift_row(
                    driver_name="Jane Doe",
                    driver_id="",
                    shift_id="SH-JD-IDLESS",
                ),
            ],
        ),
    )
    decisions_same_batch = (
        IdentityDecision(
            source_identity_key="id:D-400",
            action=IdentityResolutionAction.ARCHIVE,
            archived_display_label="Jane Doe",
            external_samsara_id="D-400",
        ),
        IdentityDecision(
            source_identity_key="name:jane doe",
            action=IdentityResolutionAction.ARCHIVE,
            archived_display_label="Jane Doe",
        ),
    )
    async with session_factory() as session:
        guarded_c = await _prepare_valid_guarded_ctx(
            session, [upload_same_batch], identity_decisions=decisions_same_batch
        )
        staged_c = await stage_import_batch_and_identities_in_session(
            session, guarded_c, auth_context=_MGR_A
        )
        jane_id_400 = staged_c.resolved_identities_by_source_key[
            "id:D-400"
        ].archived_driver_id
        jane_idless = staged_c.resolved_identities_by_source_key[
            "name:jane doe"
        ].archived_driver_id
        assert jane_id_400 is not None
        assert jane_idless is not None
        assert jane_id_400 != jane_idless
        assert len(staged_c.created_archived_driver_ids) == 2
        await session.commit()

    # Counterexample B2: two ID-bearing same-name rows ("Bob Vance" D-500, D-600) and NO ID-less row;
    # archiving ID-less "Bob Vance" creates a distinct archived row instead of merging onto D-500.
    async with session_factory() as session:
        b1 = PerformanceArchivedDriverORM(
            display_label="Bob Vance",
            normalized_label="bob vance",
            samsara_driver_id="D-500",
            created_by="fleet.manager@example.com",
        )
        b2 = PerformanceArchivedDriverORM(
            display_label="Bob Vance",
            normalized_label="bob vance",
            samsara_driver_id="D-600",
            created_by="fleet.manager@example.com",
        )
        session.add_all([b1, b2])
        await session.commit()
        b1_id, b2_id = int(b1.id), int(b2.id)

    upload_bob = RawCsvUpload(
        "shifts_bob_idless.csv",
        _make_csv_bytes(
            _CSV2_HEADERS,
            [
                _make_shift_row(
                    driver_name="Bob Vance", driver_id="", shift_id="SH-BV-1"
                )
            ],
        ),
    )
    decision_bob = (
        IdentityDecision(
            source_identity_key="name:bob vance",
            action=IdentityResolutionAction.ARCHIVE,
            archived_display_label="Bob Vance",
        ),
    )
    async with session_factory() as session:
        guarded_d = await _prepare_valid_guarded_ctx(
            session, [upload_bob], identity_decisions=decision_bob
        )
        staged_d = await stage_import_batch_and_identities_in_session(
            session, guarded_d, auth_context=_MGR_A
        )
        bob_idless_id = staged_d.resolved_identities_by_source_key[
            "name:bob vance"
        ].archived_driver_id
        assert bob_idless_id is not None
        assert bob_idless_id not in {b1_id, b2_id}
        assert staged_d.reused_archived_driver_ids == ()
        assert staged_d.created_archived_driver_ids == (bob_idless_id,)


@pytest.mark.asyncio
async def test_stage_map_and_skip_choices_and_inactive_target_rejection(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """MAP creates/updates mapping with version bump, rejects inactive/missing target; SKIP writes 0."""
    await _seed_base_db(session_factory)
    async with session_factory() as session:
        session.add(
            DriverProfileORM(
                name="Inactive Sam",
                shift_type="Morning",
                status="Inactive",
                roster_order=99,
            )
        )
        await session.commit()

    upload = RawCsvUpload(
        "shifts.csv",
        _make_csv_bytes(
            _CSV2_HEADERS,
            [
                _make_shift_row(
                    driver_name="Avery Alias",
                    driver_id="DRV-ALIAS",
                    shift_id="SH-MAP-1",
                ),
                _make_shift_row(
                    driver_name="Skipped Ghost",
                    driver_id="DRV-SKIP",
                    shift_id="SH-SKIP-1",
                ),
            ],
        ),
    )
    decisions_map_avery = (
        IdentityDecision(
            source_identity_key="id:DRV-ALIAS",
            action=IdentityResolutionAction.MAP,
            target_scheduler_driver_name="  avery  ",
            external_samsara_id="DRV-ALIAS",
        ),
        IdentityDecision(
            source_identity_key="id:DRV-SKIP",
            action=IdentityResolutionAction.SKIP,
        ),
    )

    # 1. MAP to Avery + SKIP Ghost
    async with session_factory() as session:
        before_profiles = list(
            (
                await session.execute(
                    select(DriverProfileORM.name, DriverProfileORM.status)
                )
            ).all()
        )
        guarded = await _prepare_valid_guarded_ctx(
            session, [upload], identity_decisions=decisions_map_avery
        )
        staged = await stage_import_batch_and_identities_in_session(
            session, guarded, auth_context=_MGR_A
        )
        assert staged.is_noop_duplicate is False
        assert staged.created_archived_driver_ids == ()
        assert len(staged.upserted_mapping_ids) == 1
        assert "id:DRV-SKIP" not in staged.resolved_identities_by_source_key
        assert (
            staged.resolved_identities_by_source_key[
                "id:DRV-ALIAS"
            ].scheduler_driver_name
            == "Avery"
        )

        mp = await session.get(SamsaraDriverMappingORM, staged.upserted_mapping_ids[0])
        assert mp is not None
        assert mp.source_key == "id:DRV-ALIAS"
        assert mp.scheduler_driver_name == "Avery"
        assert mp.archived_driver_id is None
        assert mp.version == 1

        # Zero rows for SKIP, zero active enrollment
        total_arch = await session.scalar(
            select(func.count()).select_from(PerformanceArchivedDriverORM)
        )
        assert int(total_arch or 0) == 0
        after_profiles = list(
            (
                await session.execute(
                    select(DriverProfileORM.name, DriverProfileORM.status)
                )
            ).all()
        )
        assert after_profiles == before_profiles
        await session.commit()

    # 2. Re-MAP DRV-ALIAS from Avery to Jordan -> bumps mapping version to 2
    decisions_map_jordan = (
        IdentityDecision(
            source_identity_key="id:DRV-ALIAS",
            action=IdentityResolutionAction.MAP,
            target_scheduler_driver_name="Jordan",
            external_samsara_id="DRV-ALIAS",
        ),
        IdentityDecision(
            source_identity_key="id:DRV-SKIP",
            action=IdentityResolutionAction.SKIP,
        ),
    )
    async with session_factory() as session:
        guarded2 = await _prepare_valid_guarded_ctx(
            session, [upload], identity_decisions=decisions_map_jordan
        )
        staged2 = await stage_import_batch_and_identities_in_session(
            session, guarded2, auth_context=_MGR_A
        )
        mp2 = await session.get(
            SamsaraDriverMappingORM, staged2.upserted_mapping_ids[0]
        )
        assert mp2 is not None
        assert mp2.scheduler_driver_name == "Jordan"
        assert mp2.archived_driver_id is None
        assert mp2.version == 2
        await session.commit()

    # 3. Fail-closed if a MAP target became Inactive before staging
    async with session_factory() as session:
        guarded_pre = await _prepare_valid_guarded_ctx(
            session, [upload], identity_decisions=decisions_map_jordan
        )
        jordan_row = await session.get(DriverProfileORM, "Jordan")
        assert jordan_row is not None
        jordan_row.status = "Inactive"
        await session.flush()

        with pytest.raises(ValueError, match="Active"):
            await stage_import_batch_and_identities_in_session(
                session, guarded_pre, auth_context=_MGR_A
            )
        await session.rollback()


@pytest.mark.asyncio
async def test_stage_duplicate_committed_digest_is_noop_but_wider_window_stages(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Renamed duplicate committed digest returns is_noop_duplicate=True (0 writes); wider window stages."""
    await _seed_base_db(session_factory)
    csv_bytes = _make_csv_bytes(
        _CSV2_HEADERS,
        [
            _make_shift_row(
                driver_name="Avery", shift_date="2026-12-10", shift_id="SH-DUP-1"
            ),
            _make_shift_row(
                driver_name="Avery",
                shift_date="2026-12-18",
                on_duty_start="2026-12-18T06:00:00-08:00",
                departure="2026-12-18T06:10:00-08:00",
                ret="2026-12-18T12:40:00-08:00",
                off_duty="2026-12-18T13:34:00-08:00",
                shift_id="SH-DUP-2",
            ),
        ],
    )
    narrow_win = DateWindow(start_date=date(2026, 12, 9), end_date=date(2026, 12, 15))
    wider_win = DateWindow(start_date=date(2026, 12, 9), end_date=date(2026, 12, 22))
    orig_upload = RawCsvUpload("original.csv", csv_bytes)
    renamed_upload = RawCsvUpload("completely_renamed_export.csv", csv_bytes)

    # Seed an already-committed batch matching (content_set_digest, narrow_win)
    async with session_factory() as session:
        guarded_seed = await _prepare_valid_guarded_ctx(
            session, [orig_upload], selected_window=narrow_win
        )
        committed_batch = SamsaraImportBatchORM(
            status="committed",
            window_start_date=narrow_win.start_date,
            window_end_date=narrow_win.end_date,
            source_basenames_json=["original.csv"],
            file_sha256_hashes_json={
                "original.csv": guarded_seed.reconciled.proposal.parsed_bundle.files[
                    0
                ].sha256
            },
            content_set_digest=guarded_seed.preview.source_digest,
            reconciliation_json={},
            preview_digest=guarded_seed.preview.preview_fingerprint,
            yellow_acknowledgements_json={},
            actor="fleet.manager@example.com",
            committed_at=datetime(2026, 12, 16, 12, 0, tzinfo=UTC),
        )
        session.add(committed_batch)
        await session.commit()
        existing_batch_id = int(committed_batch.id)

    # 1. Re-uploading same bytes with RENAMED filename under SAME narrow_win -> no-op duplicate (0 writes)
    async with session_factory() as session:
        before_counts = await _table_counts(session)
        guarded_dup = await _prepare_valid_guarded_ctx(
            session, [renamed_upload], selected_window=narrow_win
        )
        staged_dup = await stage_import_batch_and_identities_in_session(
            session, guarded_dup, auth_context=_MGR_A
        )
        after_counts = await _table_counts(session)
        assert staged_dup.is_noop_duplicate is True
        assert staged_dup.batch_id is None
        assert staged_dup.existing_committed_batch_id == existing_batch_id
        assert after_counts == before_counts

    # 2. Same bytes under WIDER window -> NOT a duplicate, stages normally!
    async with session_factory() as session:
        guarded_wide = await _prepare_valid_guarded_ctx(
            session, [renamed_upload], selected_window=wider_win
        )
        staged_wide = await stage_import_batch_and_identities_in_session(
            session, guarded_wide, auth_context=_MGR_A
        )
        assert staged_wide.is_noop_duplicate is False
        assert staged_wide.batch_id is not None
        assert staged_wide.batch_id != existing_batch_id
        assert staged_wide.existing_committed_batch_id is None
        assert staged_wide.effective_window == wider_win

    # 3. All-unchanged upload (different file digest, shift already persisted identically) -> no-op
    ident_avery = CanonicalDriverIdentity.for_scheduler("Avery")
    async with session_factory() as session:
        existing_shift = SamsaraShiftRecordORM(
            canonical_driver_key=ident_avery.canonical_key,
            shift_date=date(2026, 12, 10),
            on_duty_start_at=datetime(2026, 12, 10, 14, 0, tzinfo=UTC),
            first_drive_departure_at=datetime(2026, 12, 10, 14, 10, tzinfo=UTC),
            last_drive_return_at=datetime(2026, 12, 10, 20, 40, tzinfo=UTC),
            off_duty_at=datetime(2026, 12, 10, 21, 34, tzinfo=UTC),
            driving_seconds=23400,
            break_seconds=3840,
            speeding_seconds=120,
            on_duty_seconds=27240,
            speed_tracked_seconds=23400,
            displayed_speeding_pct=Decimal("0.51"),
            duty_record_incomplete=False,
            quality_codes_json=[],
            samsara_shift_id="SH-DUP-1",
            natural_shift_key=compute_natural_shift_key(
                driver_identity=ident_avery,
                shift_date=date(2026, 12, 10),
                on_duty_start_utc=datetime(2026, 12, 10, 14, 0, tzinfo=UTC),
                first_drive_departure_utc=datetime(2026, 12, 10, 14, 10, tzinfo=UTC),
                last_drive_return_utc=datetime(2026, 12, 10, 20, 40, tzinfo=UTC),
                off_duty_utc=datetime(2026, 12, 10, 21, 34, tzinfo=UTC),
                samsara_shift_id="SH-DUP-1",
            ),
            source_import_batch_id=existing_batch_id,
            last_updated_batch_id=existing_batch_id,
            version=1,
        )
        session.add(existing_shift)
        await session.commit()

    single_unchanged = RawCsvUpload(
        "single_unchanged.csv",
        _make_csv_bytes(
            _CSV2_HEADERS,
            [
                _make_shift_row(
                    driver_name="Avery", shift_date="2026-12-10", shift_id="SH-DUP-1"
                )
            ],
        ),
    )
    async with session_factory() as session:
        before_counts = await _table_counts(session)
        guarded_noop = await _prepare_valid_guarded_ctx(
            session, [single_unchanged], selected_window=wider_win
        )
        assert guarded_noop.is_noop is True
        # Cross-actor mismatch rejected before writes
        with pytest.raises(ValueError, match="actor"):
            await stage_import_batch_and_identities_in_session(
                session, guarded_noop, auth_context=_MGR_B
            )
        staged_noop = await stage_import_batch_and_identities_in_session(
            session, guarded_noop, auth_context=_MGR_A
        )
        after_counts = await _table_counts(session)
        assert staged_noop.is_noop_duplicate is True
        assert staged_noop.batch_id is None
        assert staged_noop.existing_committed_batch_id is None
        assert after_counts == before_counts


@pytest.mark.asyncio
async def test_stage_first_write_and_mapping_write_failures_rollback_on_fresh_connection(
    tmp_path: Path,
) -> None:
    """Trigger aborts on batch insert AND mapping insert leave 0 durable rows on a brand-new connection."""
    db_file = tmp_path / "test_26b_rollback.db"
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"

    engine = create_async_engine(db_url, future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sf = async_sessionmaker(engine, expire_on_commit=False)
    await _seed_base_db(sf)

    upload = RawCsvUpload(
        "shifts.csv",
        _make_csv_bytes(
            _CSV2_HEADERS,
            [
                _make_shift_row(
                    driver_name="Archived Fail Driver",
                    driver_id="D-FAIL",
                    shift_id="SH-FAIL-1",
                )
            ],
        ),
    )
    archive_dec = (
        IdentityDecision(
            source_identity_key="id:D-FAIL",
            action=IdentityResolutionAction.ARCHIVE,
            archived_display_label="Archived Fail Driver",
            external_samsara_id="D-FAIL",
        ),
    )

    try:
        # Case A: BEFORE INSERT ON samsara_import_batches aborts on the very first write
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "CREATE TRIGGER trg_abort_batch_insert "
                    "BEFORE INSERT ON samsara_import_batches "
                    "BEGIN SELECT RAISE(ABORT, 'injected batch insert failure'); END;"
                )
            )
        async with sf() as session:
            guarded = await _prepare_valid_guarded_ctx(
                session, [upload], identity_decisions=archive_dec
            )
            with pytest.raises((IntegrityError, OperationalError)):
                await stage_import_batch_and_identities_in_session(
                    session, guarded, auth_context=_MGR_A
                )
            await session.rollback()

        async with engine.begin() as conn:
            await conn.execute(text("DROP TRIGGER trg_abort_batch_insert"))

        # Verify on a BRAND-NEW independent SQLite engine/connection: 0 batches/archives/mappings
        verify_engine_a = create_async_engine(db_url, future=True)
        try:
            verify_sf_a = async_sessionmaker(verify_engine_a, expire_on_commit=False)
            async with verify_sf_a() as v_sess:
                counts_a = await _table_counts(v_sess)
                assert counts_a["samsara_import_batches"] == 0
                assert counts_a["performance_archived_drivers"] == 0
                assert counts_a["samsara_driver_mappings"] == 0
                assert counts_a["driver_profiles"] == 2
        finally:
            await verify_engine_a.dispose()

        # Case B: BEFORE INSERT ON samsara_driver_mappings aborts AFTER batch + archived driver flush
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "CREATE TRIGGER trg_abort_mapping_insert "
                    "BEFORE INSERT ON samsara_driver_mappings "
                    "BEGIN SELECT RAISE(ABORT, 'injected mapping insert failure'); END;"
                )
            )
        async with sf() as session:
            guarded_b = await _prepare_valid_guarded_ctx(
                session, [upload], identity_decisions=archive_dec
            )
            with pytest.raises((IntegrityError, OperationalError)):
                await stage_import_batch_and_identities_in_session(
                    session, guarded_b, auth_context=_MGR_A
                )
            await session.rollback()

        async with engine.begin() as conn:
            await conn.execute(text("DROP TRIGGER trg_abort_mapping_insert"))

        verify_engine_b = create_async_engine(db_url, future=True)
        try:
            verify_sf_b = async_sessionmaker(verify_engine_b, expire_on_commit=False)
            async with verify_sf_b() as v_sess:
                counts_b = await _table_counts(v_sess)
                assert counts_b["samsara_import_batches"] == 0
                assert counts_b["performance_archived_drivers"] == 0
                assert counts_b["samsara_driver_mappings"] == 0
                assert counts_b["driver_profiles"] == 2
        finally:
            await verify_engine_b.dispose()

        # Case C: Successful stage followed by caller rollback leaves 0 rows (proves NO self-commit!)
        async with sf() as session:
            guarded_c = await _prepare_valid_guarded_ctx(
                session, [upload], identity_decisions=archive_dec
            )
            staged_c = await stage_import_batch_and_identities_in_session(
                session, guarded_c, auth_context=_MGR_A
            )
            assert staged_c.batch_id is not None
            assert len(staged_c.created_archived_driver_ids) == 1
            assert len(staged_c.upserted_mapping_ids) == 1
            await session.rollback()

        verify_engine_c = create_async_engine(db_url, future=True)
        try:
            verify_sf_c = async_sessionmaker(verify_engine_c, expire_on_commit=False)
            async with verify_sf_c() as v_sess:
                counts_c = await _table_counts(v_sess)
                assert counts_c["samsara_import_batches"] == 0
                assert counts_c["performance_archived_drivers"] == 0
                assert counts_c["samsara_driver_mappings"] == 0
                assert counts_c["driver_profiles"] == 2
        finally:
            await verify_engine_c.dispose()
    finally:
        await engine.dispose()


# ==============================================================================
# 9. ROW 26c — SHIFT RECORDS, REVISIONS & SUMMARY PROVENANCE (FLUSH ONLY)
# ==============================================================================

_FIXTURE_DIR = REPO_ROOT / "tests" / "fixtures" / "scorecards"
_ACTIVE_FIXTURE_NAMES: tuple[str, ...] = tuple(
    f"Fixture Driver {i:02d}" for i in range(1, 18)
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_auth",
    [
        None,
        AuthContext.unauthenticated(),
        AuthContext.driver(passcode_version=1),
        AuthContext.driver(
            passcode_version=1,
            driver_name="Avery",
            driver_pin_verified=True,
            driver_pin_version=1,
        ),
    ],
)
async def test_stage_shifts_and_summaries_denies_unauthorized_before_any_sql(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    bad_auth: AuthContext | None,
) -> None:
    """Row 26c fail-closed RBAC denies None+ambient mgr, unauth, and Drivers BEFORE ANY SQL."""
    await _seed_base_db(session_factory)
    fake_state = AttrDict({SESSION_MANAGER_EMAIL_KEY: "fleet.manager@example.com"})
    monkeypatch.setattr(st, "session_state", fake_state)

    upload = RawCsvUpload(
        "shifts.csv",
        _make_csv_bytes(_CSV2_HEADERS, [_make_shift_row(driver_name="Avery")]),
    )
    async with session_factory() as session:
        guarded = await _prepare_valid_guarded_ctx(session, [upload])
        staged_batch = await stage_import_batch_and_identities_in_session(
            session, guarded, auth_context=_MGR_A
        )
        await session.commit()

    executed_sql: list[str] = []

    def _on_sql(
        _conn: Any, _cursor: Any, statement: str, *_args: Any, **_kwargs: Any
    ) -> None:
        executed_sql.append(statement)

    event.listen(db_engine.sync_engine, "before_cursor_execute", _on_sql)
    try:
        async with session_factory() as session:
            with pytest.raises(AuthorizationError):
                await stage_shift_and_summary_writes_in_session(
                    session,
                    guarded,
                    staged_batch,
                    auth_context=bad_auth,
                )
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", _on_sql)

    assert executed_sql == [], (
        f"Expected 0 SQL on unauthorized 26c call, got: {executed_sql}"
    )


@pytest.mark.asyncio
async def test_stage_shifts_and_summaries_noop_duplicate_executes_zero_sql(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """When staged_batch.is_noop_duplicate is True, Row 26c executes 0 SQL and returns empty counts."""
    await _seed_base_db(session_factory)
    upload = RawCsvUpload(
        "shifts.csv",
        _make_csv_bytes(_CSV2_HEADERS, [_make_shift_row(driver_name="Avery")]),
    )
    async with session_factory() as session:
        guarded = await _prepare_valid_guarded_ctx(session, [upload])
        # Mark matching committed batch so 26b returns is_noop_duplicate=True
        session.add(
            SamsaraImportBatchORM(
                status="committed",
                window_start_date=_WINDOW.start_date,
                window_end_date=_WINDOW.end_date,
                source_basenames_json=["shifts.csv"],
                file_sha256_hashes_json={
                    "shifts.csv": guarded.reconciled.proposal.parsed_bundle.files[
                        0
                    ].sha256
                },
                content_set_digest=guarded.preview.source_digest,
                reconciliation_json={},
                preview_digest=guarded.preview.preview_fingerprint,
                yellow_acknowledgements_json={},
                actor="fleet.manager@example.com",
                committed_at=datetime(2026, 12, 16, 12, 0, tzinfo=UTC),
            )
        )
        await session.commit()

    async with session_factory() as session:
        guarded_dup = await _prepare_valid_guarded_ctx(session, [upload])
        staged_dup = await stage_import_batch_and_identities_in_session(
            session, guarded_dup, auth_context=_MGR_A
        )
        assert staged_dup.is_noop_duplicate is True

        executed_sql: list[str] = []

        def _on_sql(
            _conn: Any, _cursor: Any, statement: str, *_args: Any, **_kwargs: Any
        ) -> None:
            executed_sql.append(statement)

        event.listen(db_engine.sync_engine, "before_cursor_execute", _on_sql)
        try:
            res = await stage_shift_and_summary_writes_in_session(
                session, guarded_dup, staged_dup, auth_context=_MGR_A
            )
        finally:
            event.remove(db_engine.sync_engine, "before_cursor_execute", _on_sql)

    assert executed_sql == []
    assert res.is_noop_duplicate is True
    assert res.batch_id is None
    assert res.inserted_shift_ids == ()
    assert res.updated_shift_ids == ()
    assert res.revision_ids == ()
    assert res.driver_summary_ids == ()
    assert res.hub_summary_ids == ()


@pytest.mark.asyncio
async def test_stage_full_104_shift_fixture_with_real_archived_d18_and_zero_canaries(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """104-shift kit fixture stages 104 shifts, 104 insert revisions, 38 CSV1 + CSV3 rows, zero provisional/canaries."""
    async with session_factory() as session:
        session.add(SystemConstraintParamsORM(id=1))
        session.add(RankingPolicyConfigORM(id=1))
        for idx, name in enumerate(_ACTIVE_FIXTURE_NAMES):
            session.add(
                DriverProfileORM(
                    name=name,
                    shift_type="Morning" if idx % 2 == 0 else "Afternoon",
                    status="Active",
                    roster_order=idx,
                )
            )
        await session.commit()

    uploads = [
        RawCsvUpload("drivers.csv", (_FIXTURE_DIR / "drivers.csv").read_bytes()),
        RawCsvUpload("shifts.csv", (_FIXTURE_DIR / "shifts.csv").read_bytes()),
        RawCsvUpload("hub.csv", (_FIXTURE_DIR / "hub.csv").read_bytes()),
    ]
    archive_d18 = (
        IdentityDecision(
            source_identity_key="id:D18",
            action=IdentityResolutionAction.ARCHIVE,
            archived_display_label="Fixture Driver 18",
            external_samsara_id="D18",
        ),
    )

    async with session_factory() as session:
        guarded = await _prepare_valid_guarded_ctx(
            session,
            uploads,
            selected_window=_WINDOW,
            identity_decisions=archive_d18,
            as_of_date=_AS_OF,
        )
        staged_batch = await stage_import_batch_and_identities_in_session(
            session, guarded, auth_context=_MGR_A
        )
        assert staged_batch.batch_id is not None
        assert len(staged_batch.created_archived_driver_ids) == 1
        real_d18_id = staged_batch.created_archived_driver_ids[0]
        real_d18_key = f"archived:{real_d18_id}"

        staged_shifts = await stage_shift_and_summary_writes_in_session(
            session, guarded, staged_batch, auth_context=_MGR_A
        )
        assert isinstance(staged_shifts, StagedShiftSummaryResult)
        assert staged_shifts.is_noop_duplicate is False
        assert staged_shifts.batch_id == staged_batch.batch_id
        assert staged_shifts.inserted_shift_count == 104
        assert staged_shifts.updated_shift_count == 0
        assert len(staged_shifts.inserted_shift_ids) == 104
        assert len(staged_shifts.revision_ids) == 104
        assert len(staged_shifts.driver_summary_ids) == 38
        assert len(staged_shifts.hub_summary_ids) >= 1

        shift_rows = (
            (await session.execute(select(SamsaraShiftRecordORM))).scalars().all()
        )
        rev_rows = (
            (await session.execute(select(SamsaraShiftRevisionORM))).scalars().all()
        )
        drv_sum_rows = (
            (await session.execute(select(SamsaraDriverSummaryORM))).scalars().all()
        )
        hub_sum_rows = (
            (await session.execute(select(SamsaraHubSummaryORM))).scalars().all()
        )
        assert len(shift_rows) == 104
        assert len(rev_rows) == 104
        assert len(drv_sum_rows) == 38

        # Verify D18 shifts use REAL archived:<id> key (never provisional)
        d18_shifts = [s for s in shift_rows if s.canonical_driver_key == real_d18_key]
        assert len(d18_shifts) > 0
        for s in shift_rows:
            assert "provisional" not in s.canonical_driver_key.lower()
            assert "provisional" not in s.natural_shift_key.lower()
            assert s.source_import_batch_id == staged_batch.batch_id
            assert s.last_updated_batch_id == staged_batch.batch_id
            assert s.version == 1

        # Verify all 104 revisions have operation="insert", before_json=None, full after_json
        for r in rev_rows:
            assert r.batch_id == staged_batch.batch_id
            assert r.operation == "insert"
            assert r.before_json is None
            assert r.resulting_version == 1
            assert "provisional" not in r.logical_shift_key.lower()
            assert isinstance(r.after_json, dict)
            assert r.after_json["version"] == 1
            assert r.after_json["source_import_batch_id"] == staged_batch.batch_id
            assert r.after_json["last_updated_batch_id"] == staged_batch.batch_id
            assert "provisional" not in json.dumps(r.after_json).lower()

        # Verify D18 CSV 1 summary persisted with real resolved_driver_key and matching covered_row_fingerprint
        d18_sum = next(s for s in drv_sum_rows if s.source_identity_key == "id:D18")
        assert d18_sum.resolved_driver_key == real_d18_key
        assert d18_sum.validation_result == "validated"
        d18_dtos = [
            _shift_orm_to_dto(
                s,
                archived_labels={real_d18_id: ("Fixture Driver 18", "D18")},
                scheduler_display_names={},
            )
            for s in d18_shifts
        ]
        assert d18_sum.covered_row_fingerprint == compute_covered_row_fingerprint(
            d18_dtos, _WINDOW
        )

        # Verify CSV 3 hub summaries round-trip cleanly via performance_store reader
        for h_row in hub_sum_rows:
            dto = _hub_summary_orm_to_dto(h_row)
            assert dto.metric_name == h_row.metric_name

        # Zero address canaries & zero "provisional" anywhere in persisted shift/rev/summary rows
        all_persisted_blob = json.dumps(
            {
                "shifts": [
                    (
                        s.canonical_driver_key,
                        s.natural_shift_key,
                        s.data_notes_sanitized,
                        s.quality_codes_json,
                    )
                    for s in shift_rows
                ],
                "revs": [
                    (r.logical_shift_key, r.before_json, r.after_json) for r in rev_rows
                ],
                "drv_sums": [
                    (
                        d.source_identity_key,
                        d.resolved_driver_key,
                        d.raw_summary_json,
                    )
                    for d in drv_sum_rows
                ],
                "hub_sums": [
                    (h.metric_name, h.value_text, h.basis_note, h.validation_delta_json)
                    for h in hub_sum_rows
                ],
            }
        )
        assert "DROP_ORIGIN_CANARY" not in all_persisted_blob
        assert "DROP_DESTINATION_CANARY" not in all_persisted_blob
        assert "provisional" not in all_persisted_blob.lower()

        # Zero active roster enrollment
        roster_cnt = await session.scalar(
            select(func.count()).select_from(DriverProfileORM)
        )
        assert int(roster_cnt or 0) == 17


@pytest.mark.asyncio
async def test_stage_historical_update_preserves_unchanged_overlap_and_exception_links(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Update modifies shift A in-place with before/after revision, keeps B & C untouched and exception linked."""
    await _seed_base_db(session_factory)

    # Batch 1: insert shifts A (Dec 10), B (Dec 11), C (Dec 12) for Avery
    batch1_upload = RawCsvUpload(
        "batch1.csv",
        _make_csv_bytes(
            _CSV2_HEADERS,
            [
                _make_shift_row(
                    driver_name="Avery",
                    shift_date="2026-12-10",
                    drive_hm="06:30",
                    shift_id="SH-A",
                ),
                _make_shift_row(
                    driver_name="Avery",
                    shift_date="2026-12-11",
                    on_duty_start="2026-12-11T06:00:00-08:00",
                    departure="2026-12-11T06:10:00-08:00",
                    ret="2026-12-11T12:40:00-08:00",
                    off_duty="2026-12-11T13:34:00-08:00",
                    drive_hm="06:30",
                    shift_id="SH-B",
                ),
                _make_shift_row(
                    driver_name="Avery",
                    shift_date="2026-12-12",
                    on_duty_start="2026-12-12T06:00:00-08:00",
                    departure="2026-12-12T06:10:00-08:00",
                    ret="2026-12-12T12:40:00-08:00",
                    off_duty="2026-12-12T13:34:00-08:00",
                    drive_hm="06:30",
                    shift_id="SH-C",
                ),
            ],
        ),
    )

    async with session_factory() as session:
        g1 = await _prepare_valid_guarded_ctx(session, [batch1_upload])
        b1 = await stage_import_batch_and_identities_in_session(
            session, g1, auth_context=_MGR_A
        )
        assert b1.batch_id is not None
        s1 = await stage_shift_and_summary_writes_in_session(
            session, g1, b1, auth_context=_MGR_A
        )
        assert s1.inserted_shift_count == 3

        # Mark Batch 1 committed and attach a manual PerformanceExceptionORM to shift A
        b1_orm = await session.get(SamsaraImportBatchORM, b1.batch_id)
        assert b1_orm is not None
        b1_orm.status = "committed"
        b1_orm.committed_at = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)

        shift_a = (
            (
                await session.execute(
                    select(SamsaraShiftRecordORM).where(
                        SamsaraShiftRecordORM.samsara_shift_id == "SH-A"
                    )
                )
            )
            .scalars()
            .one()
        )
        shift_b = (
            (
                await session.execute(
                    select(SamsaraShiftRecordORM).where(
                        SamsaraShiftRecordORM.samsara_shift_id == "SH-B"
                    )
                )
            )
            .scalars()
            .one()
        )
        shift_c = (
            (
                await session.execute(
                    select(SamsaraShiftRecordORM).where(
                        SamsaraShiftRecordORM.samsara_shift_id == "SH-C"
                    )
                )
            )
            .scalars()
            .one()
        )
        shift_a_id = int(shift_a.id)
        shift_a_key = shift_a.natural_shift_key
        shift_b_id = int(shift_b.id)
        shift_c_id = int(shift_c.id)
        batch1_id = b1.batch_id

        exc = PerformanceExceptionORM(
            canonical_driver_key=shift_a.canonical_driver_key,
            shift_date=date(2026, 12, 10),
            samsara_shift_record_id=shift_a_id,
            logical_shift_key=shift_a_key,
            category="vehicle_failure",
            notes="Van breakdown confirmed by dispatch",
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
        )
        session.add(exc)
        await session.commit()
        exc_id = int(exc.id)

    # Batch 2: 1-minute edit on shift A (06:30 -> 06:29), B unchanged, C omitted
    batch2_upload = RawCsvUpload(
        "batch2.csv",
        _make_csv_bytes(
            _CSV2_HEADERS,
            [
                _make_shift_row(
                    driver_name="Avery",
                    shift_date="2026-12-10",
                    drive_hm="06:29",
                    shift_id="SH-A",
                ),
                _make_shift_row(
                    driver_name="Avery",
                    shift_date="2026-12-11",
                    on_duty_start="2026-12-11T06:00:00-08:00",
                    departure="2026-12-11T06:10:00-08:00",
                    ret="2026-12-11T12:40:00-08:00",
                    off_duty="2026-12-11T13:34:00-08:00",
                    drive_hm="06:30",
                    shift_id="SH-B",
                ),
            ],
        ),
    )

    async with session_factory() as session:
        g2 = await _prepare_valid_guarded_ctx(session, [batch2_upload])
        assert g2.preview.yellow_count >= 1
        b2 = await stage_import_batch_and_identities_in_session(
            session, g2, auth_context=_MGR_A
        )
        assert b2.batch_id is not None
        s2 = await stage_shift_and_summary_writes_in_session(
            session, g2, b2, auth_context=_MGR_A
        )
        assert s2.inserted_shift_count == 0
        assert s2.updated_shift_count == 1
        assert s2.unchanged_shift_count == 1
        assert s2.updated_shift_ids == (shift_a_id,)
        assert len(s2.revision_ids) == 1

        # Verify shift A updated in-place preserving id and original source_import_batch_id
        a_after = await session.get(SamsaraShiftRecordORM, shift_a_id)
        assert a_after is not None
        assert a_after.driving_seconds == 6 * 3600 + 29 * 60
        assert a_after.version == 2
        assert a_after.source_import_batch_id == batch1_id
        assert a_after.last_updated_batch_id == b2.batch_id
        assert a_after.natural_shift_key == shift_a_key

        # Verify update revision carries complete before_json & after_json
        rev = await session.get(SamsaraShiftRevisionORM, s2.revision_ids[0])
        assert rev is not None
        assert rev.batch_id == b2.batch_id
        assert rev.logical_shift_key == shift_a_key
        assert rev.operation == "update"
        assert rev.resulting_version == 2
        assert rev.before_json is not None
        assert rev.before_json["id"] == shift_a_id
        assert rev.before_json["version"] == 1
        assert rev.before_json["driving_seconds"] == 6 * 3600 + 30 * 60
        assert rev.before_json["source_import_batch_id"] == batch1_id
        assert rev.before_json["last_updated_batch_id"] == batch1_id
        assert rev.after_json["version"] == 2
        assert rev.after_json["driving_seconds"] == 6 * 3600 + 29 * 60
        assert rev.after_json["source_import_batch_id"] == batch1_id
        assert rev.after_json["last_updated_batch_id"] == b2.batch_id

        # Verify shift B untouched (version=1, last_updated_batch_id=batch1_id) and shift C NOT deleted
        b_after = await session.get(SamsaraShiftRecordORM, shift_b_id)
        c_after = await session.get(SamsaraShiftRecordORM, shift_c_id)
        assert b_after is not None
        assert b_after.version == 1
        assert b_after.last_updated_batch_id == batch1_id
        assert c_after is not None
        assert c_after.version == 1
        assert c_after.last_updated_batch_id == batch1_id

        # Verify PerformanceExceptionORM link, notes, and exclusion flags stay 100% intact
        exc_after = await session.get(PerformanceExceptionORM, exc_id)
        assert exc_after is not None
        assert exc_after.samsara_shift_record_id == shift_a_id
        assert exc_after.logical_shift_key == shift_a_key
        assert exc_after.notes == "Van breakdown confirmed by dispatch"
        assert exc_after.exclude_from_drive_time is True
        assert exc_after.is_excused is True


@pytest.mark.asyncio
async def test_stage_yellow_mismatched_csv1_persists_mismatched_and_version_drift_fails(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Yellow ack persists mismatched CSV1 as 'mismatched' (never laundered); version drift fails closed."""
    await _seed_base_db(session_factory)
    csv1, csv2 = _build_yellow_mismatched_and_missing_tracked_uploads()

    async with session_factory() as session:
        guarded = await _prepare_valid_guarded_ctx(session, [csv1, csv2])
        assert guarded.has_yellow_acknowledgement is True
        staged_batch = await stage_import_batch_and_identities_in_session(
            session, guarded, auth_context=_MGR_A
        )
        staged_shifts = await stage_shift_and_summary_writes_in_session(
            session, guarded, staged_batch, auth_context=_MGR_A
        )
        assert len(staged_shifts.driver_summary_ids) == 1
        ds = await session.get(
            SamsaraDriverSummaryORM, staged_shifts.driver_summary_ids[0]
        )
        assert ds is not None
        assert ds.validation_result == "mismatched"
        assert ds.covered_row_fingerprint is None

        # Commit shift to test optimistic version drift on a subsequent update
        b_orm = await session.get(SamsaraImportBatchORM, staged_batch.batch_id)
        assert b_orm is not None
        b_orm.status = "committed"
        b_orm.committed_at = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
        shift_id = staged_shifts.inserted_shift_ids[0]
        await session.commit()

    # Prepare an update to the persisted shift, then bump its DB version before 26c runs
    updated_csv2 = RawCsvUpload(
        "shifts_v2.csv",
        _make_csv_bytes(
            _CSV2_HEADERS,
            [
                _make_shift_row(
                    driver_name="Avery",
                    shift_date="2026-12-10",
                    drive_hm="06:35",
                    driver_id="DRV-AVERY",
                    shift_id="SH-YEL-1",
                    tracked_hm="06:35",
                )
            ],
        ),
    )
    async with session_factory() as session:
        guarded_upd = await _prepare_valid_guarded_ctx(session, [updated_csv2])
        staged_upd_batch = await stage_import_batch_and_identities_in_session(
            session, guarded_upd, auth_context=_MGR_A
        )
        shift_orm = await session.get(SamsaraShiftRecordORM, shift_id)
        assert shift_orm is not None
        shift_orm.version = 99
        await session.flush()

        with pytest.raises(ValueError, match="version"):
            await stage_shift_and_summary_writes_in_session(
                session, guarded_upd, staged_upd_batch, auth_context=_MGR_A
            )
        await session.rollback()


@pytest.mark.asyncio
async def test_stage_middle_write_trigger_failures_rollback_on_fresh_connection(
    tmp_path: Path,
) -> None:
    """Revision & summary trigger aborts plus caller rollback leave 0 partial rows on a brand-new connection."""
    db_file = tmp_path / "test_26c_rollback.db"
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"

    engine = create_async_engine(db_url, future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sf = async_sessionmaker(engine, expire_on_commit=False)
    await _seed_base_db(sf)

    # Seed Batch 1 with one pre-existing shift so Batch 2 performs BOTH an update and an insert
    seed_upload = RawCsvUpload(
        "seed.csv",
        _make_csv_bytes(
            _CSV2_HEADERS,
            [_make_shift_row(driver_name="Avery", drive_hm="06:30", shift_id="SH-PRE")],
        ),
    )
    async with sf() as session:
        g_seed = await _prepare_valid_guarded_ctx(session, [seed_upload])
        b_seed = await stage_import_batch_and_identities_in_session(
            session, g_seed, auth_context=_MGR_A
        )
        s_seed = await stage_shift_and_summary_writes_in_session(
            session, g_seed, b_seed, auth_context=_MGR_A
        )
        b_orm = await session.get(SamsaraImportBatchORM, b_seed.batch_id)
        assert b_orm is not None
        b_orm.status = "committed"
        b_orm.committed_at = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
        pre_shift_id = s_seed.inserted_shift_ids[0]
        await session.commit()

    batch2_csv2 = RawCsvUpload(
        "batch2_shifts.csv",
        _make_csv_bytes(
            _CSV2_HEADERS,
            [
                _make_shift_row(
                    driver_name="Avery", drive_hm="06:25", shift_id="SH-PRE"
                ),
                _make_shift_row(
                    driver_name="Archived Mid Driver",
                    shift_date="2026-12-11",
                    on_duty_start="2026-12-11T06:00:00-08:00",
                    departure="2026-12-11T06:10:00-08:00",
                    ret="2026-12-11T12:40:00-08:00",
                    off_duty="2026-12-11T13:34:00-08:00",
                    driver_id="D-MID",
                    shift_id="SH-MID-NEW",
                ),
            ],
        ),
    )
    batch2_csv1 = RawCsvUpload(
        "batch2_drivers.csv",
        _make_csv_bytes(
            _CSV1_HEADERS,
            [
                [
                    "Avery",
                    "Active",
                    "1",
                    "06:25",
                    "06:25",
                    "07:34",
                    "06:10",
                    "12:40",
                    "01:04",
                    "0.51%",
                    "00:02",
                    "1",
                    "0.00%",
                    "0",
                    "0",
                    "",
                    "DRV-A1",
                ]
            ],
        ),
    )
    arch_mid = (
        IdentityDecision(
            source_identity_key="id:D-MID",
            action=IdentityResolutionAction.ARCHIVE,
            archived_display_label="Archived Mid Driver",
            external_samsara_id="D-MID",
        ),
    )

    async def _assert_fresh_baseline() -> None:
        v_engine = create_async_engine(db_url, future=True)
        try:
            v_sf = async_sessionmaker(v_engine, expire_on_commit=False)
            async with v_sf() as v_sess:
                counts = await _table_counts(v_sess)
                assert counts["samsara_import_batches"] == 1
                assert counts["performance_archived_drivers"] == 0
                assert counts["samsara_driver_mappings"] == 0
                assert counts["samsara_shift_records"] == 1
                assert counts["samsara_shift_revisions"] == 1
                assert counts["samsara_driver_summaries"] == 0
                assert counts["samsara_hub_summaries"] == 0
                pre = await v_sess.get(SamsaraShiftRecordORM, pre_shift_id)
                assert pre is not None
                assert pre.version == 1
                assert pre.driving_seconds == 6 * 3600 + 30 * 60
        finally:
            await v_engine.dispose()

    try:
        # Case A: BEFORE INSERT ON samsara_shift_revisions aborts AFTER batch/archive/mapping/shifts flushed
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "CREATE TRIGGER trg_abort_rev_insert "
                    "BEFORE INSERT ON samsara_shift_revisions "
                    "BEGIN SELECT RAISE(ABORT, 'injected revision failure'); END;"
                )
            )
        async with sf() as session:
            g_a = await _prepare_valid_guarded_ctx(
                session, [batch2_csv1, batch2_csv2], identity_decisions=arch_mid
            )
            b_a = await stage_import_batch_and_identities_in_session(
                session, g_a, auth_context=_MGR_A
            )
            with pytest.raises((IntegrityError, OperationalError)):
                await stage_shift_and_summary_writes_in_session(
                    session, g_a, b_a, auth_context=_MGR_A
                )
            await session.rollback()
        async with engine.begin() as conn:
            await conn.execute(text("DROP TRIGGER trg_abort_rev_insert"))
        await _assert_fresh_baseline()

        # Case B: BEFORE INSERT ON samsara_driver_summaries aborts AFTER shifts + revisions flushed
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "CREATE TRIGGER trg_abort_drv_sum_insert "
                    "BEFORE INSERT ON samsara_driver_summaries "
                    "BEGIN SELECT RAISE(ABORT, 'injected driver summary failure'); END;"
                )
            )
        async with sf() as session:
            g_b = await _prepare_valid_guarded_ctx(
                session, [batch2_csv1, batch2_csv2], identity_decisions=arch_mid
            )
            b_b = await stage_import_batch_and_identities_in_session(
                session, g_b, auth_context=_MGR_A
            )
            with pytest.raises((IntegrityError, OperationalError)):
                await stage_shift_and_summary_writes_in_session(
                    session, g_b, b_b, auth_context=_MGR_A
                )
            await session.rollback()
        async with engine.begin() as conn:
            await conn.execute(text("DROP TRIGGER trg_abort_drv_sum_insert"))
        await _assert_fresh_baseline()

        # Case C: Full clean 26a->26b->26c followed by caller rollback leaves baseline intact (NO self-commit!)
        async with sf() as session:
            g_c = await _prepare_valid_guarded_ctx(
                session, [batch2_csv1, batch2_csv2], identity_decisions=arch_mid
            )
            b_c = await stage_import_batch_and_identities_in_session(
                session, g_c, auth_context=_MGR_A
            )
            s_c = await stage_shift_and_summary_writes_in_session(
                session, g_c, b_c, auth_context=_MGR_A
            )
            assert s_c.inserted_shift_count == 1
            assert s_c.updated_shift_count == 1
            assert len(s_c.revision_ids) == 2
            assert len(s_c.driver_summary_ids) == 1
            await session.rollback()
        await _assert_fresh_baseline()
    finally:
        await engine.dispose()


# ==============================================================================
# 10. ROW 26d — ATOMIC IMPORT COMMIT, SNAPSHOT, ROLLBACK, RETRY & CACHE EPOCH
# ==============================================================================


async def _build_valid_ack_for_uploads(
    session_factory: async_sessionmaker[AsyncSession],
    uploads: list[RawCsvUpload],
    *,
    auth: AuthContext = _MGR_A,
    selected_window: DateWindow | None = _WINDOW,
    identity_decisions: tuple[IdentityDecision, ...] = (),
    as_of_date: date = _AS_OF,
) -> tuple[Any, SamsaraImportAcknowledgement]:
    async with session_factory() as session:
        bundle = await build_samsara_import_preview_in_session(
            session,
            uploads,
            auth_context=auth,
            selected_window=selected_window,
            identity_decisions=identity_decisions,
            as_of_date=as_of_date,
        )
    has_yellow = bundle.preview.yellow_count > 0
    ack = SamsaraImportAcknowledgement(
        reviewed_preview_fingerprint=bundle.preview.preview_fingerprint,
        explicitly_acknowledged=has_yellow,
        acknowledged_yellow_issue_ids=(
            bundle.preview.yellow_issue_ids if has_yellow else ()
        ),
    )
    return bundle, ack


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_auth",
    [
        None,
        AuthContext.unauthenticated(),
        AuthContext.driver(passcode_version=1),
        AuthContext.driver(
            passcode_version=1,
            driver_name="Avery",
            driver_pin_verified=True,
            driver_pin_version=1,
        ),
    ],
)
async def test_commit_samsara_import_denies_unauthorized_before_any_sql(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    bad_auth: AuthContext | None,
) -> None:
    """Row 26d commit entrypoints & finalizer deny unauthorized callers BEFORE ANY SQL."""
    await _seed_base_db(session_factory)
    fake_state = AttrDict({SESSION_MANAGER_EMAIL_KEY: "fleet.manager@example.com"})
    monkeypatch.setattr(st, "session_state", fake_state)

    upload = RawCsvUpload(
        "shifts.csv",
        _make_csv_bytes(_CSV2_HEADERS, [_make_shift_row(driver_name="Avery")]),
    )
    ack = SamsaraImportAcknowledgement(reviewed_preview_fingerprint=_VALID_DUMMY_FP)
    epoch_before = get_samsara_import_cache_epoch()
    cb_calls: list[Any] = []

    executed_sql: list[str] = []

    def _on_sql(
        _conn: Any, _cursor: Any, statement: str, *_args: Any, **_kwargs: Any
    ) -> None:
        executed_sql.append(statement)

    event.listen(db_engine.sync_engine, "before_cursor_execute", _on_sql)
    try:
        with pytest.raises(AuthorizationError):
            await commit_samsara_import(
                [upload],
                acknowledgement=ack,
                auth_context=bad_auth,
                selected_window=_WINDOW,
                as_of_date=_AS_OF,
                session_factory=session_factory,
                on_commit_success=cb_calls.append,
            )

        async with session_factory() as session:
            with pytest.raises(AuthorizationError):
                await commit_samsara_import_in_session(
                    session,
                    [upload],
                    acknowledgement=ack,
                    auth_context=bad_auth,
                    selected_window=_WINDOW,
                    as_of_date=_AS_OF,
                )
            with pytest.raises(AuthorizationError):
                await finalize_import_batch_in_session(
                    session,
                    batch_id=1,
                    committed_at_utc=datetime.now(UTC),
                    auth_context=bad_auth,
                )
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", _on_sql)

    assert executed_sql == [], (
        f"Expected 0 SQL on unauthorized 26d call: {executed_sql}"
    )
    assert get_samsara_import_cache_epoch() == epoch_before
    assert cb_calls == []


@pytest.mark.asyncio
async def test_commit_samsara_import_rejects_malformed_inputs_before_any_sql(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Invalid acknowledgement, callback, as_of_date, or event_id fail BEFORE ANY SQL."""
    await _seed_base_db(session_factory)
    upload = RawCsvUpload(
        "shifts.csv",
        _make_csv_bytes(_CSV2_HEADERS, [_make_shift_row(driver_name="Avery")]),
    )
    ack = SamsaraImportAcknowledgement(reviewed_preview_fingerprint=_VALID_DUMMY_FP)
    epoch_before = get_samsara_import_cache_epoch()

    executed_sql: list[str] = []

    def _on_sql(
        _conn: Any, _cursor: Any, statement: str, *_args: Any, **_kwargs: Any
    ) -> None:
        executed_sql.append(statement)

    event.listen(db_engine.sync_engine, "before_cursor_execute", _on_sql)
    try:
        with pytest.raises(TypeError):
            await commit_samsara_import(
                [upload],
                acknowledgement=cast(Any, None),
                auth_context=_MGR_A,
                session_factory=session_factory,
            )
        with pytest.raises(TypeError):
            await commit_samsara_import(
                [upload],
                acknowledgement=ack,
                auth_context=_MGR_A,
                on_commit_success=cast(Any, "not-callable"),
                session_factory=session_factory,
            )
        with pytest.raises(TypeError):
            await commit_samsara_import(
                [upload],
                acknowledgement=ack,
                auth_context=_MGR_A,
                as_of_date=cast(Any, datetime.now(UTC)),
                session_factory=session_factory,
            )
        with pytest.raises(TypeError):
            await commit_samsara_import(
                [upload],
                acknowledgement=ack,
                auth_context=_MGR_A,
                snapshot_event_id=cast(Any, 123),
                session_factory=session_factory,
            )
        for bad_event_id in ("", "   ", "e" * (MAX_EVENT_ID_LEN + 1)):
            with pytest.raises(ValueError, match="snapshot_event_id"):
                await commit_samsara_import(
                    [upload],
                    acknowledgement=ack,
                    auth_context=_MGR_A,
                    snapshot_event_id=bad_event_id,
                    session_factory=session_factory,
                )
        async with session_factory() as session:
            for bad_event_id in ("", "   ", "e" * (MAX_EVENT_ID_LEN + 1)):
                with pytest.raises(ValueError, match="snapshot_event_id"):
                    await commit_samsara_import_in_session(
                        session,
                        [upload],
                        acknowledgement=ack,
                        auth_context=_MGR_A,
                        snapshot_event_id=bad_event_id,
                    )
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", _on_sql)

    assert executed_sql == []
    assert get_samsara_import_cache_epoch() == epoch_before


@pytest.mark.asyncio
async def test_finalize_import_batch_validation_and_unique_committed_index_guard(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """finalize_import_batch_in_session validates state & enforces uq_samsara_import_batches_active_committed."""
    await _seed_base_db(session_factory)
    async with session_factory() as session:
        # Nonexistent batch & naive timestamp fail closed
        with pytest.raises(ValueError, match="timezone-aware"):
            await finalize_import_batch_in_session(
                session,
                batch_id=1,
                committed_at_utc=datetime(2026, 12, 22, 12, 0),
                auth_context=_MGR_A,
            )
        with pytest.raises(ValueError, match="not found"):
            await finalize_import_batch_in_session(
                session,
                batch_id=99999,
                committed_at_utc=datetime.now(UTC),
                auth_context=_MGR_A,
            )

        # Two preview batches with identical (content_set_digest, window)
        digest = "f" * 64
        b1 = SamsaraImportBatchORM(
            status="preview",
            window_start_date=_WINDOW.start_date,
            window_end_date=_WINDOW.end_date,
            source_basenames_json=["a.csv"],
            file_sha256_hashes_json={"a.csv": "e" * 64},
            content_set_digest=digest,
            reconciliation_json={},
            preview_digest="d" * 64,
            yellow_acknowledgements_json={},
            actor="fleet.manager@example.com",
        )
        b2 = SamsaraImportBatchORM(
            status="preview",
            window_start_date=_WINDOW.start_date,
            window_end_date=_WINDOW.end_date,
            source_basenames_json=["b.csv"],
            file_sha256_hashes_json={"b.csv": "e" * 64},
            content_set_digest=digest,
            reconciliation_json={},
            preview_digest="d" * 64,
            yellow_acknowledgements_json={},
            actor="fleet.manager@example.com",
        )
        session.add_all([b1, b2])
        await session.flush()

        fin1 = await finalize_import_batch_in_session(
            session,
            batch_id=int(b1.id),
            committed_at_utc=datetime.now(UTC),
            auth_context=_MGR_A,
        )
        assert isinstance(fin1, FinalizedImportBatchResult)
        assert fin1.status == "committed"

        # Finalizing an already-committed batch fails status check
        with pytest.raises(ValueError, match="expected 'preview'"):
            await finalize_import_batch_in_session(
                session,
                batch_id=int(b1.id),
                committed_at_utc=datetime.now(UTC),
                auth_context=_MGR_A,
            )

        # Finalizing second preview batch with same (digest, window) hits DB unique index
        with pytest.raises(IntegrityError):
            await finalize_import_batch_in_session(
                session,
                batch_id=int(b2.id),
                committed_at_utc=datetime.now(UTC),
                auth_context=_MGR_A,
            )
        await session.rollback()


@pytest.mark.asyncio
async def test_commit_full_104_shift_kit_fixture_end_to_end_and_independent_session_oracle(
    tmp_path: Path,
) -> None:
    """Full 104-shift kit fixture commits atomically, updates cache epoch once, and matches oracle on new session."""
    db_file = tmp_path / "test_26d_104_fixture.db"
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"

    engine = create_async_engine(db_url, future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sf = async_sessionmaker(engine, expire_on_commit=False)

    async with sf() as session:
        session.add(SystemConstraintParamsORM(id=1))
        session.add(RankingPolicyConfigORM(id=1))
        for idx, name in enumerate(_ACTIVE_FIXTURE_NAMES):
            session.add(
                DriverProfileORM(
                    name=name,
                    shift_type="Morning" if idx % 2 == 0 else "Afternoon",
                    status="Active",
                    roster_order=idx,
                )
            )
        await session.commit()

    uploads = [
        RawCsvUpload("drivers.csv", (_FIXTURE_DIR / "drivers.csv").read_bytes()),
        RawCsvUpload("shifts.csv", (_FIXTURE_DIR / "shifts.csv").read_bytes()),
        RawCsvUpload("hub.csv", (_FIXTURE_DIR / "hub.csv").read_bytes()),
    ]
    archive_d18 = (
        IdentityDecision(
            source_identity_key="id:D18",
            action=IdentityResolutionAction.ARCHIVE,
            archived_display_label="Fixture Driver 18",
            external_samsara_id="D18",
        ),
    )

    try:
        bundle, ack = await _build_valid_ack_for_uploads(
            sf,
            uploads,
            selected_window=_WINDOW,
            identity_decisions=archive_d18,
            as_of_date=_AS_OF,
        )
        assert bundle.preview.red_count == 0

        epoch_before = get_samsara_import_cache_epoch()
        cb_results: list[SamsaraImportCommitResult] = []
        cb_epochs: list[int] = []

        def _on_success(res: SamsaraImportCommitResult) -> None:
            cb_results.append(res)
            cb_epochs.append(get_samsara_import_cache_epoch())

        commit_res = await commit_samsara_import(
            uploads,
            acknowledgement=ack,
            auth_context=_MGR_A,
            selected_window=_WINDOW,
            identity_decisions=archive_d18,
            as_of_date=_AS_OF,
            session_factory=sf,
            on_commit_success=_on_success,
        )

        assert isinstance(commit_res, SamsaraImportCommitResult)
        assert commit_res.committed is True
        assert commit_res.is_noop_duplicate is False
        assert commit_res.batch_id is not None
        assert commit_res.batch_status == "committed"
        assert commit_res.committed_at_utc is not None
        assert commit_res.committed_at_utc.tzinfo is not None
        assert commit_res.inserted_shift_count == 104
        assert commit_res.updated_shift_count == 0
        assert len(commit_res.inserted_shift_ids) == 104
        assert len(commit_res.revision_ids) == 104
        assert len(commit_res.driver_summary_ids) == 38
        assert len(commit_res.hub_summary_ids) >= 1
        assert len(commit_res.created_archived_driver_ids) == 1
        assert commit_res.ranking_snapshot is not None
        assert commit_res.ranking_snapshot.cause == CAUSE_SAMSARA_IMPORT
        assert commit_res.ranking_snapshot.source_import_batch_id == commit_res.batch_id
        assert commit_res.ranking_snapshot.mode == "legacy"
        # D18 is archived and must NEVER appear in active ranking snapshot entries
        snap_names = {e.driver_name for e in commit_res.ranking_snapshot.driver_entries}
        assert len(snap_names) == 17
        assert "Fixture Driver 18" not in snap_names

        epoch_after = get_samsara_import_cache_epoch()
        assert epoch_after == epoch_before + 1
        assert commit_res.cache_epoch == epoch_after
        assert len(cb_results) == 1
        assert cb_results[0] == commit_res
        assert cb_epochs == [epoch_after]
    finally:
        await engine.dispose()

    # Brand-new independent SQLite engine & session verification + 104-shift oracle check
    fresh_engine = create_async_engine(db_url, future=True)
    try:
        fresh_sf = async_sessionmaker(fresh_engine, expire_on_commit=False)
        async with fresh_sf() as v_sess:
            counts = await _table_counts(v_sess)
            assert counts["driver_profiles"] == 17
            assert counts["performance_archived_drivers"] == 1
            assert counts["samsara_driver_mappings"] == 1
            assert counts["samsara_import_batches"] == 1
            assert counts["samsara_shift_records"] == 104
            assert counts["samsara_shift_revisions"] == 104
            assert counts["samsara_driver_summaries"] == 38
            assert counts["samsara_hub_summaries"] >= 1
            assert counts["ranking_snapshots"] == 1

            batch_row = await v_sess.get(SamsaraImportBatchORM, commit_res.batch_id)
            assert batch_row is not None
            assert batch_row.status == "committed"
            assert batch_row.committed_at is not None
            assert batch_row.inserted_shift_count == 104
            assert batch_row.updated_shift_count == 0

        overview = await performance_service.load_hub_overview(
            window=_WINDOW,
            as_of_date=_AS_OF,
            auth_context=_MGR_A,
            session_factory=fresh_sf,
        )
        assert overview.total_shifts == 104
        assert overview.total_active_drivers_with_activity == 17
        assert overview.total_archived_drivers_with_activity == 1
        assert overview.hub_total_driving_seconds == 2_272_200
        assert overview.hub_avg_driving_seconds is not None
        assert format_seconds_hm(round(overview.hub_avg_driving_seconds)) == "06:04"
        assert overview.hub_duty_eligible_n == 99
        assert overview.hub_avg_on_duty_seconds is not None
        assert format_seconds_hm(round(overview.hub_avg_on_duty_seconds)) == "07:09"
        assert overview.hub_avg_break_seconds is not None
        assert format_seconds_hm(round(overview.hub_avg_break_seconds)) == "01:04"
        assert overview.hub_total_speeding_seconds == 8_880
        assert overview.hub_total_speed_tracked_seconds == 2_205_660
        assert overview.hub_pooled_speeding_pct is not None
        assert f"{overview.hub_pooled_speeding_pct:.2f}%" == "0.40%"
        assert overview.hub_speeding_provenance is SpeedingProvenance.EXACT_SHIFT
        assert overview.hub_shifts_gte_6h == 80
        assert overview.hub_shifts_gte_6h30_fixed == 51
        assert overview.hub_shifts_gte_7h == 10
        assert overview.hub_shifts_lt_6h == 24
        assert overview.hub_shifts_lt_4h == 9

        snaps = await list_ranking_snapshots(
            auth_context=_MGR_A,
            session_factory=fresh_sf,
        )
        assert len(snaps) == 1
        assert snaps[0].cause == CAUSE_SAMSARA_IMPORT
        assert snaps[0].source_import_batch_id == commit_res.batch_id
        snap_blob = json.dumps(
            {
                "input_summary": snaps[0].input_summary_payload,
                "policy": snaps[0].policy_payload,
                "weights": snaps[0].weights_payload,
            }
        )
        assert "DROP_ORIGIN_CANARY" not in snap_blob
        assert "DROP_DESTINATION_CANARY" not in snap_blob
    finally:
        await fresh_engine.dispose()


@pytest.mark.asyncio
async def test_commit_safe_green_only_without_checkbox_and_epoch_increment(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Green/blue-only upload commits cleanly without checkbox, empty yellow_acks, 1 snapshot, epoch +1."""
    await _seed_base_db(session_factory)
    green_blue_upload = RawCsvUpload(
        "shifts_gb.csv",
        _make_csv_bytes(
            _CSV2_HEADERS,
            [
                _make_shift_row(
                    driver_name="Avery",
                    on_duty_start="",
                    off_duty="",
                    duty_hm="",
                    notes="Incomplete duty log",
                    driver_id="DRV-AVERY",
                    shift_id="SH-26D-GB-1",
                    tracked_hm="06:30",
                )
            ],
        ),
    )

    async with session_factory() as session:
        preview_bundle = await build_samsara_import_preview_in_session(
            session,
            [green_blue_upload],
            auth_context=_MGR_A,
            selected_window=_WINDOW,
            as_of_date=_AS_OF,
        )
        assert preview_bundle.preview.red_count == 0
        assert preview_bundle.preview.yellow_count == 0
        assert preview_bundle.preview.green_blue_count >= 1

    epoch_before = get_samsara_import_cache_epoch()
    cb_calls: list[SamsaraImportCommitResult] = []
    res = await commit_samsara_import(
        [green_blue_upload],
        acknowledgement=SamsaraImportAcknowledgement(
            reviewed_preview_fingerprint=preview_bundle.preview.preview_fingerprint,
            explicitly_acknowledged=False,
            acknowledged_yellow_issue_ids=(),
        ),
        auth_context=_MGR_A,
        selected_window=_WINDOW,
        as_of_date=_AS_OF,
        session_factory=session_factory,
        on_commit_success=cb_calls.append,
    )

    assert res.committed is True
    assert res.is_noop_duplicate is False
    assert res.batch_id is not None
    assert res.batch_status == "committed"
    assert res.yellow_acknowledgement_record is None
    assert res.acknowledged_yellow_issue_ids == ()
    assert res.ranking_snapshot is not None
    assert res.ranking_snapshot.cause == CAUSE_SAMSARA_IMPORT
    assert res.ranking_snapshot.source_import_batch_id == res.batch_id
    assert get_samsara_import_cache_epoch() == epoch_before + 1
    assert res.cache_epoch == epoch_before + 1
    assert len(cb_calls) == 1

    async with session_factory() as session:
        batch_row = await session.get(SamsaraImportBatchORM, res.batch_id)
        assert batch_row is not None
        assert batch_row.status == "committed"
        assert batch_row.committed_at is not None
        assert batch_row.yellow_acknowledgements_json == {}


@pytest.mark.asyncio
async def test_commit_yellow_acknowledged_persists_ack_and_preserves_mismatched_and_unavailable(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Yellow-acked commit records ack metadata, appends 1 snapshot, keeps CSV1 mismatched & speed UNAVAILABLE."""
    await _seed_base_db(session_factory)
    csv1, csv2 = _build_yellow_mismatched_and_missing_tracked_uploads()
    bundle, ack = await _build_valid_ack_for_uploads(session_factory, [csv1, csv2])
    assert bundle.preview.yellow_count >= 2
    assert ack.explicitly_acknowledged is True

    epoch_before = get_samsara_import_cache_epoch()
    res = await commit_samsara_import(
        [csv1, csv2],
        acknowledgement=ack,
        auth_context=_MGR_A,
        selected_window=_WINDOW,
        as_of_date=_AS_OF,
        session_factory=session_factory,
    )

    assert res.committed is True
    assert res.batch_id is not None
    assert res.yellow_acknowledgement_record is not None
    assert res.acknowledged_yellow_issue_ids == bundle.preview.yellow_issue_ids
    assert res.ranking_snapshot is not None
    assert res.ranking_snapshot.cause == CAUSE_SAMSARA_IMPORT
    assert res.ranking_snapshot.source_import_batch_id == res.batch_id
    assert get_samsara_import_cache_epoch() == epoch_before + 1

    async with session_factory() as session:
        batch_row = await session.get(SamsaraImportBatchORM, res.batch_id)
        assert batch_row is not None
        assert batch_row.status == "committed"
        assert batch_row.committed_at is not None
        acks_json = batch_row.yellow_acknowledgements_json
        assert acks_json["actor"] == "fleet.manager@example.com"
        assert datetime.fromisoformat(str(acks_json["timestamp"])).tzinfo is not None
        assert acks_json["reviewed_digest"] == bundle.preview.preview_fingerprint
        assert (
            tuple(acks_json["acknowledged_issue_ids"])
            == bundle.preview.yellow_issue_ids
        )

        ds = await session.get(SamsaraDriverSummaryORM, res.driver_summary_ids[0])
        assert ds is not None
        assert ds.validation_result == "mismatched"
        assert ds.covered_row_fingerprint is None

    # Reload via real performance_service -> Avery's speed MUST remain UNAVAILABLE
    scorecard = await performance_service.load_driver_scorecard(
        CanonicalDriverIdentity.for_scheduler("Avery"),
        window=_WINDOW,
        as_of_date=_AS_OF,
        auth_context=_MGR_A,
        session_factory=session_factory,
    )
    assert scorecard.safety.provenance is SpeedingProvenance.UNAVAILABLE
    assert scorecard.safety.pooled_speeding_pct is None


@pytest.mark.asyncio
async def test_commit_failing_last_write_trigger_rolls_back_atomically_and_clean_retry_succeeds(
    tmp_path: Path,
) -> None:
    """BEFORE INSERT ON ranking_snapshots trigger aborts entire commit -> 0 rows on fresh conn, clean retry succeeds."""
    db_file = tmp_path / "test_26d_trigger_rollback.db"
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"

    engine = create_async_engine(db_url, future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sf = async_sessionmaker(engine, expire_on_commit=False)
    await _seed_base_db(sf)

    csv2_upload = RawCsvUpload(
        "retry_shifts.csv",
        _make_csv_bytes(
            _CSV2_HEADERS,
            [
                _make_shift_row(driver_name="Avery", shift_id="SH-RETRY-AV"),
                _make_shift_row(
                    driver_name="Retired Retry Driver",
                    shift_date="2026-12-11",
                    on_duty_start="2026-12-11T06:00:00-08:00",
                    departure="2026-12-11T06:10:00-08:00",
                    ret="2026-12-11T12:40:00-08:00",
                    off_duty="2026-12-11T13:34:00-08:00",
                    driver_id="D-RETRY",
                    shift_id="SH-RETRY-ARC",
                ),
            ],
        ),
    )
    csv1_upload = RawCsvUpload(
        "retry_drivers.csv",
        _make_csv_bytes(
            _CSV1_HEADERS,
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
                    "DRV-A1",
                ]
            ],
        ),
    )
    arch_dec = (
        IdentityDecision(
            source_identity_key="id:D-RETRY",
            action=IdentityResolutionAction.ARCHIVE,
            archived_display_label="Retired Retry Driver",
            external_samsara_id="D-RETRY",
        ),
    )

    try:
        _bundle, ack = await _build_valid_ack_for_uploads(
            sf,
            [csv1_upload, csv2_upload],
            identity_decisions=arch_dec,
        )

        # Install BEFORE INSERT trigger on ranking_snapshots (the final write in the transaction)
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "CREATE TRIGGER trg_abort_ranking_snapshot_insert "
                    "BEFORE INSERT ON ranking_snapshots "
                    "BEGIN SELECT RAISE(ABORT, 'injected final snapshot failure'); END;"
                )
            )

        epoch_before = get_samsara_import_cache_epoch()
        cb_calls: list[SamsaraImportCommitResult] = []

        with pytest.raises((IntegrityError, OperationalError)):
            await commit_samsara_import(
                [csv1_upload, csv2_upload],
                acknowledgement=ack,
                auth_context=_MGR_A,
                selected_window=_WINDOW,
                identity_decisions=arch_dec,
                as_of_date=_AS_OF,
                session_factory=sf,
                on_commit_success=cb_calls.append,
            )

        # Cache epoch & callback MUST remain unchanged on rollback
        assert get_samsara_import_cache_epoch() == epoch_before
        assert cb_calls == []

        # Brand-new independent SQLite connection sees 0 partial writes across ALL tables
        verify_engine_1 = create_async_engine(db_url, future=True)
        try:
            v_sf_1 = async_sessionmaker(verify_engine_1, expire_on_commit=False)
            async with v_sf_1() as v_sess:
                counts = await _table_counts(v_sess)
                assert counts["samsara_import_batches"] == 0
                assert counts["performance_archived_drivers"] == 0
                assert counts["samsara_driver_mappings"] == 0
                assert counts["samsara_shift_records"] == 0
                assert counts["samsara_shift_revisions"] == 0
                assert counts["samsara_driver_summaries"] == 0
                assert counts["samsara_hub_summaries"] == 0
                assert counts["ranking_snapshots"] == 0
        finally:
            await verify_engine_1.dispose()

        # Drop trigger and retry with the EXACT SAME preview acknowledgement
        async with engine.begin() as conn:
            await conn.execute(text("DROP TRIGGER trg_abort_ranking_snapshot_insert"))

        retry_res = await commit_samsara_import(
            [csv1_upload, csv2_upload],
            acknowledgement=ack,
            auth_context=_MGR_A,
            selected_window=_WINDOW,
            identity_decisions=arch_dec,
            as_of_date=_AS_OF,
            session_factory=sf,
            on_commit_success=cb_calls.append,
        )

        assert retry_res.committed is True
        assert retry_res.is_noop_duplicate is False
        assert retry_res.batch_id is not None
        assert retry_res.batch_status == "committed"
        assert retry_res.inserted_shift_count == 2
        assert len(retry_res.revision_ids) == 2
        assert len(retry_res.driver_summary_ids) == 1
        assert len(retry_res.created_archived_driver_ids) == 1
        assert retry_res.ranking_snapshot is not None
        assert retry_res.ranking_snapshot.source_import_batch_id == retry_res.batch_id
        assert get_samsara_import_cache_epoch() == epoch_before + 1
        assert len(cb_calls) == 1

        # Confirm durable persistence on brand-new independent SQLite connection
        verify_engine_2 = create_async_engine(db_url, future=True)
        try:
            v_sf_2 = async_sessionmaker(verify_engine_2, expire_on_commit=False)
            async with v_sf_2() as v_sess:
                counts = await _table_counts(v_sess)
                assert counts["samsara_import_batches"] == 1
                assert counts["performance_archived_drivers"] == 1
                assert counts["samsara_driver_mappings"] == 1
                assert counts["samsara_shift_records"] == 2
                assert counts["samsara_shift_revisions"] == 2
                assert counts["samsara_driver_summaries"] == 1
                assert counts["ranking_snapshots"] == 1
        finally:
            await verify_engine_2.dispose()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_commit_repeat_and_renamed_duplicate_is_idempotent_noop_and_no_epoch_bump(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Re-submitting identical (even renamed) or all-unchanged upload writes 0 rows/snapshots & keeps epoch."""
    await _seed_base_db(session_factory)
    raw_bytes = _make_csv_bytes(
        _CSV2_HEADERS,
        [
            _make_shift_row(driver_name="Avery", shift_id="SH-IDEMP-1"),
            _make_shift_row(
                driver_name="Jordan",
                shift_date="2026-12-11",
                on_duty_start="2026-12-11T06:00:00-08:00",
                departure="2026-12-11T06:10:00-08:00",
                ret="2026-12-11T12:40:00-08:00",
                off_duty="2026-12-11T13:34:00-08:00",
                driver_id="DRV-J1",
                shift_id="SH-IDEMP-2",
            ),
        ],
    )
    orig_upload = RawCsvUpload("week_export.csv", raw_bytes)
    renamed_upload = RawCsvUpload("renamed_copy_of_week_export.csv", raw_bytes)

    _b1, ack1 = await _build_valid_ack_for_uploads(session_factory, [orig_upload])
    epoch_0 = get_samsara_import_cache_epoch()
    cb_calls: list[SamsaraImportCommitResult] = []

    res1 = await commit_samsara_import(
        [orig_upload],
        acknowledgement=ack1,
        auth_context=_MGR_A,
        selected_window=_WINDOW,
        as_of_date=_AS_OF,
        session_factory=session_factory,
        on_commit_success=cb_calls.append,
    )
    assert res1.committed is True
    assert res1.batch_id is not None
    assert get_samsara_import_cache_epoch() == epoch_0 + 1
    assert len(cb_calls) == 1

    async with session_factory() as session:
        counts_after_first = await _table_counts(session)

    # 1. Repeat with RENAMED filename -> exact duplicate no-op
    _b2, ack2 = await _build_valid_ack_for_uploads(session_factory, [renamed_upload])
    res2 = await commit_samsara_import(
        [renamed_upload],
        acknowledgement=ack2,
        auth_context=_MGR_A,
        selected_window=_WINDOW,
        as_of_date=_AS_OF,
        session_factory=session_factory,
        on_commit_success=cb_calls.append,
    )
    assert res2.committed is False
    assert res2.is_noop_duplicate is True
    assert res2.batch_id is None
    assert res2.existing_committed_batch_id == res1.batch_id
    assert res2.ranking_snapshot is None
    assert get_samsara_import_cache_epoch() == epoch_0 + 1
    assert res2.cache_epoch == epoch_0 + 1
    assert len(cb_calls) == 1

    # 2. All-unchanged subset upload (different content digest, 0 inserts, 0 updates) -> no-op
    subset_upload = RawCsvUpload(
        "subset.csv",
        _make_csv_bytes(
            _CSV2_HEADERS,
            [_make_shift_row(driver_name="Avery", shift_id="SH-IDEMP-1")],
        ),
    )
    _b3, ack3 = await _build_valid_ack_for_uploads(session_factory, [subset_upload])
    res3 = await commit_samsara_import(
        [subset_upload],
        acknowledgement=ack3,
        auth_context=_MGR_A,
        selected_window=_WINDOW,
        as_of_date=_AS_OF,
        session_factory=session_factory,
        on_commit_success=cb_calls.append,
    )
    assert res3.committed is False
    assert res3.is_noop_duplicate is True
    assert res3.batch_id is None
    assert res3.existing_committed_batch_id is None
    assert res3.ranking_snapshot is None
    assert get_samsara_import_cache_epoch() == epoch_0 + 1
    assert len(cb_calls) == 1

    async with session_factory() as session:
        assert await _table_counts(session) == counts_after_first


@pytest.mark.asyncio
async def test_commit_rejected_red_unacked_yellow_and_stale_write_zero_and_keep_epoch(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """RED, unacked YELLOW, and stale preview rejections through commit_samsara_import write 0 rows & keep epoch."""
    await _seed_base_db(session_factory)
    async with session_factory() as session:
        baseline_counts = await _table_counts(session)

    epoch_before = get_samsara_import_cache_epoch()
    cb_calls: list[SamsaraImportCommitResult] = []

    # 1. RED upload rejected even with forged ack
    red_upload = RawCsvUpload(
        "red.csv",
        _make_csv_bytes(
            _CSV2_HEADERS,
            [_make_shift_row(driver_name="Unknown Red Ghost", driver_id="RED-1")],
        ),
    )
    async with session_factory() as session:
        red_bundle = await build_samsara_import_preview_in_session(
            session,
            [red_upload],
            auth_context=_MGR_A,
            selected_window=_WINDOW,
            as_of_date=_AS_OF,
        )
    with pytest.raises(SamsaraImportBlockedError):
        await commit_samsara_import(
            [red_upload],
            acknowledgement=SamsaraImportAcknowledgement(
                reviewed_preview_fingerprint=red_bundle.preview.preview_fingerprint,
                explicitly_acknowledged=True,
                acknowledged_yellow_issue_ids=tuple(
                    i.issue_id for i in red_bundle.preview.issues
                ),
            ),
            auth_context=_MGR_A,
            selected_window=_WINDOW,
            as_of_date=_AS_OF,
            session_factory=session_factory,
            on_commit_success=cb_calls.append,
        )

    # 2. Unacknowledged YELLOW upload rejected
    csv1_y, csv2_y = _build_yellow_mismatched_and_missing_tracked_uploads()
    async with session_factory() as session:
        yel_bundle = await build_samsara_import_preview_in_session(
            session,
            [csv1_y, csv2_y],
            auth_context=_MGR_A,
            selected_window=_WINDOW,
            as_of_date=_AS_OF,
        )
    with pytest.raises(SamsaraImportAcknowledgementRequiredError):
        await commit_samsara_import(
            [csv1_y, csv2_y],
            acknowledgement=SamsaraImportAcknowledgement(
                reviewed_preview_fingerprint=yel_bundle.preview.preview_fingerprint,
                explicitly_acknowledged=False,
                acknowledged_yellow_issue_ids=(),
            ),
            auth_context=_MGR_A,
            selected_window=_WINDOW,
            as_of_date=_AS_OF,
            session_factory=session_factory,
            on_commit_success=cb_calls.append,
        )

    # 3. Stale preview (cross-manager replay) rejected
    clean_upload = RawCsvUpload(
        "clean.csv",
        _make_csv_bytes(_CSV2_HEADERS, [_make_shift_row(driver_name="Avery")]),
    )
    _cb, clean_ack_a = await _build_valid_ack_for_uploads(
        session_factory, [clean_upload], auth=_MGR_A
    )
    with pytest.raises(SamsaraImportStalePreviewError):
        await commit_samsara_import(
            [clean_upload],
            acknowledgement=clean_ack_a,
            auth_context=_MGR_B,
            selected_window=_WINDOW,
            as_of_date=_AS_OF,
            session_factory=session_factory,
            on_commit_success=cb_calls.append,
        )

    assert get_samsara_import_cache_epoch() == epoch_before
    assert cb_calls == []
    async with session_factory() as session:
        assert await _table_counts(session) == baseline_counts


@pytest.mark.asyncio
async def test_commit_in_session_flushes_without_self_commit_and_scorecard_snapshot_sees_flushed_shifts(
    tmp_path: Path,
) -> None:
    """commit_samsara_import_in_session never self-commits, and its ranking snapshot sees newly flushed shifts."""
    db_file = tmp_path / "test_26d_in_session.db"
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"

    engine = create_async_engine(db_url, future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sf = async_sessionmaker(engine, expire_on_commit=False)

    async with sf() as session:
        session.add(SystemConstraintParamsORM(id=1))
        session.add(
            RankingPolicyConfigORM(
                id=1,
                use_scorecard_ranking_inputs=True,
                min_performance_shifts=1,
            )
        )
        session.add(
            DriverProfileORM(
                name="Avery",
                shift_type="Morning",
                status="Active",
                roster_order=0,
            )
        )
        await session.commit()

    upload = RawCsvUpload(
        "scorecard_shift.csv",
        _make_csv_bytes(_CSV2_HEADERS, [_make_shift_row(driver_name="Avery")]),
    )

    try:
        _b, ack = await _build_valid_ack_for_uploads(sf, [upload])
        epoch_before = get_samsara_import_cache_epoch()

        # Call commit_samsara_import_in_session, verify snapshot sees Avery's new shift, then ROLLBACK
        async with sf() as session:
            in_sess_res = await commit_samsara_import_in_session(
                session,
                [upload],
                acknowledgement=ack,
                auth_context=_MGR_A,
                selected_window=_WINDOW,
                as_of_date=_AS_OF,
            )
            assert in_sess_res.committed is False
            assert in_sess_res.is_noop_duplicate is False
            assert in_sess_res.batch_status == "committed"
            assert in_sess_res.cache_epoch is None
            assert in_sess_res.ranking_snapshot is not None
            assert in_sess_res.ranking_snapshot.mode == "scorecard"
            assert (
                in_sess_res.ranking_snapshot.input_summary_payload[
                    "scorecard_driver_count"
                ]
                >= 1
            )
            avery_entry = next(
                e
                for e in in_sess_res.ranking_snapshot.driver_entries
                if e.driver_name == "Avery"
            )
            assert avery_entry.is_insufficient_data is False
            await session.rollback()

        assert get_samsara_import_cache_epoch() == epoch_before

        # Independent connection confirms caller rollback wiped everything (no self-commit!)
        v_engine = create_async_engine(db_url, future=True)
        try:
            v_sf = async_sessionmaker(v_engine, expire_on_commit=False)
            async with v_sf() as v_sess:
                counts = await _table_counts(v_sess)
                assert counts["samsara_import_batches"] == 0
                assert counts["samsara_shift_records"] == 0
                assert counts["samsara_shift_revisions"] == 0
                assert counts["ranking_snapshots"] == 0
        finally:
            await v_engine.dispose()
    finally:
        await engine.dispose()


# ==============================================================================
# 11. ROW 26e — TWO-SESSION RACE & CONCURRENT MUTATION STALE HANDLING (SQLITE)
# ==============================================================================


@pytest.mark.asyncio
async def test_two_independent_previews_commit_race_single_winner_and_stale_loser_noop_retry(
    tmp_path: Path,
) -> None:
    """Two independent sessions preview the same upload; #1 wins durably, #2 fails stale then no-op retries."""
    db_file = tmp_path / "test_26e_two_sessions.db"
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"

    engine = create_async_engine(db_url, future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sf = async_sessionmaker(engine, expire_on_commit=False)
    await _seed_base_db(sf)

    upload = RawCsvUpload(
        "weekly_shifts.csv",
        _make_csv_bytes(
            _CSV2_HEADERS,
            [
                _make_shift_row(driver_name="Avery", shift_id="SH-26E-1"),
                _make_shift_row(
                    driver_name="Jordan",
                    shift_date="2026-12-11",
                    on_duty_start="2026-12-11T06:00:00-08:00",
                    departure="2026-12-11T06:10:00-08:00",
                    ret="2026-12-11T12:40:00-08:00",
                    off_duty="2026-12-11T13:34:00-08:00",
                    driver_id="DRV-J1",
                    shift_id="SH-26E-2",
                ),
            ],
        ),
    )

    try:
        # Two independent sessions build valid previews before either commits
        _b1, ack1 = await _build_valid_ack_for_uploads(sf, [upload], auth=_MGR_A)
        _b2, ack2 = await _build_valid_ack_for_uploads(sf, [upload], auth=_MGR_B)

        epoch_0 = get_samsara_import_cache_epoch()
        cb_calls: list[SamsaraImportCommitResult] = []

        # Commit #1 wins durably
        winner = await commit_samsara_import(
            [upload],
            acknowledgement=ack1,
            auth_context=_MGR_A,
            selected_window=_WINDOW,
            as_of_date=_AS_OF,
            session_factory=sf,
            on_commit_success=cb_calls.append,
        )
        assert winner.committed is True
        assert winner.is_noop_duplicate is False
        assert winner.batch_id is not None
        assert winner.inserted_shift_count == 2
        assert winner.ranking_snapshot is not None
        assert get_samsara_import_cache_epoch() == epoch_0 + 1
        assert len(cb_calls) == 1

        # Commit #2 with pre-commit fingerprint is rejected cleanly as stale
        with pytest.raises(SamsaraImportStalePreviewError) as stale_exc:
            await commit_samsara_import(
                [upload],
                acknowledgement=ack2,
                auth_context=_MGR_B,
                selected_window=_WINDOW,
                as_of_date=_AS_OF,
                session_factory=sf,
                on_commit_success=cb_calls.append,
            )
        fresh = stale_exc.value.fresh_preview
        assert fresh.red_count == 0
        assert not any(
            d.operation in (ShiftDiffOperation.INSERT, ShiftDiffOperation.UPDATE)
            for d in fresh.shift_diffs
        )
        assert get_samsara_import_cache_epoch() == epoch_0 + 1
        assert len(cb_calls) == 1

        # Re-submitting Commit #2 with fresh preview fingerprint is an idempotent no-op
        noop_res = await commit_samsara_import(
            [upload],
            acknowledgement=SamsaraImportAcknowledgement(
                reviewed_preview_fingerprint=fresh.preview_fingerprint,
                explicitly_acknowledged=fresh.yellow_count > 0,
                acknowledged_yellow_issue_ids=(
                    fresh.yellow_issue_ids if fresh.yellow_count > 0 else ()
                ),
            ),
            auth_context=_MGR_B,
            selected_window=_WINDOW,
            as_of_date=_AS_OF,
            session_factory=sf,
            on_commit_success=cb_calls.append,
        )
        assert noop_res.committed is False
        assert noop_res.is_noop_duplicate is True
        assert noop_res.batch_id is None
        assert noop_res.existing_committed_batch_id == winner.batch_id
        assert noop_res.ranking_snapshot is None
        assert get_samsara_import_cache_epoch() == epoch_0 + 1
        assert len(cb_calls) == 1

        # Verify durable single-winner state on a brand-new independent connection
        v_engine = create_async_engine(db_url, future=True)
        try:
            v_sf = async_sessionmaker(v_engine, expire_on_commit=False)
            async with v_sf() as v_sess:
                counts = await _table_counts(v_sess)
                assert counts["samsara_import_batches"] == 1
                assert counts["samsara_shift_records"] == 2
                assert counts["samsara_shift_revisions"] == 2
                assert counts["ranking_snapshots"] == 1
        finally:
            await v_engine.dispose()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_concurrent_policy_and_exception_mutations_invalidate_preview_zero_writes_then_retry_succeeds(
    tmp_path: Path,
) -> None:
    """Interleaved policy and exception mutations reject stale import with 0 writes; fresh retry commits cleanly."""
    db_file = tmp_path / "test_26e_concurrent_mutations.db"
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"

    engine = create_async_engine(db_url, future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sf = async_sessionmaker(engine, expire_on_commit=False)
    await _seed_base_db(sf)

    upload = RawCsvUpload(
        "mut_race_shifts.csv",
        _make_csv_bytes(
            _CSV2_HEADERS, [_make_shift_row(driver_name="Avery", shift_id="SH-26E-MUT")]
        ),
    )

    try:
        # 1. Session 1 previews upload; Session 2 mutates ranking policy via real service
        _b1, ack1 = await _build_valid_ack_for_uploads(sf, [upload], auth=_MGR_A)
        epoch_0 = get_samsara_import_cache_epoch()
        cb_calls: list[SamsaraImportCommitResult] = []

        await update_ranking_policy(
            RankingPolicyConfig(driving_target_minutes=405),
            auth_context=_MGR_B,
            as_of_date=_AS_OF,
            session_factory=sf,
        )

        # Session 1 commit fails stale -> 0 import rows, 0 import snapshots, epoch unchanged
        with pytest.raises(SamsaraImportStalePreviewError) as stale_pol:
            await commit_samsara_import(
                [upload],
                acknowledgement=ack1,
                auth_context=_MGR_A,
                selected_window=_WINDOW,
                as_of_date=_AS_OF,
                session_factory=sf,
                on_commit_success=cb_calls.append,
            )
        assert get_samsara_import_cache_epoch() == epoch_0
        assert cb_calls == []

        async with sf() as check_sess:
            counts_after_pol = await _table_counts(check_sess)
            assert counts_after_pol["samsara_import_batches"] == 0
            assert counts_after_pol["samsara_shift_records"] == 0
            assert counts_after_pol["samsara_shift_revisions"] == 0
            assert counts_after_pol["ranking_snapshots"] == 1  # policy_update only

        # 2. Take refreshed fingerprint, then Session 2 adds a real performance exception
        fresh_after_pol = stale_pol.value.fresh_preview
        ack2 = SamsaraImportAcknowledgement(
            reviewed_preview_fingerprint=fresh_after_pol.preview_fingerprint,
            explicitly_acknowledged=fresh_after_pol.yellow_count > 0,
            acknowledged_yellow_issue_ids=(
                fresh_after_pol.yellow_issue_ids
                if fresh_after_pol.yellow_count > 0
                else ()
            ),
        )
        await performance_service.create_performance_exception(
            driver_identity=CanonicalDriverIdentity.for_scheduler("Avery"),
            shift_date=date(2026, 12, 10),
            category=PerformanceExceptionCategory.VEHICLE_FAILURE,
            auth_context=_MGR_B,
            session_factory=sf,
        )

        # Session 1 commit fails stale again -> still 0 import rows/snapshots, epoch unchanged
        with pytest.raises(SamsaraImportStalePreviewError) as stale_exc:
            await commit_samsara_import(
                [upload],
                acknowledgement=ack2,
                auth_context=_MGR_A,
                selected_window=_WINDOW,
                as_of_date=_AS_OF,
                session_factory=sf,
                on_commit_success=cb_calls.append,
            )
        assert get_samsara_import_cache_epoch() == epoch_0
        assert cb_calls == []

        # 3. Retry with latest fresh preview fingerprint -> commits durably!
        fresh_after_exc = stale_exc.value.fresh_preview
        ack3 = SamsaraImportAcknowledgement(
            reviewed_preview_fingerprint=fresh_after_exc.preview_fingerprint,
            explicitly_acknowledged=fresh_after_exc.yellow_count > 0,
            acknowledged_yellow_issue_ids=(
                fresh_after_exc.yellow_issue_ids
                if fresh_after_exc.yellow_count > 0
                else ()
            ),
        )
        res = await commit_samsara_import(
            [upload],
            acknowledgement=ack3,
            auth_context=_MGR_A,
            selected_window=_WINDOW,
            as_of_date=_AS_OF,
            session_factory=sf,
            on_commit_success=cb_calls.append,
        )
        assert res.committed is True
        assert res.batch_id is not None
        assert res.inserted_shift_count == 1
        assert res.ranking_snapshot is not None
        assert res.ranking_snapshot.cause == CAUSE_SAMSARA_IMPORT
        assert get_samsara_import_cache_epoch() == epoch_0 + 1
        assert len(cb_calls) == 1

        # Verify on brand-new independent connection that policy, exception, and import all coexist
        v_engine = create_async_engine(db_url, future=True)
        try:
            v_sf = async_sessionmaker(v_engine, expire_on_commit=False)
            async with v_sf() as v_sess:
                counts = await _table_counts(v_sess)
                assert counts["samsara_import_batches"] == 1
                assert counts["samsara_shift_records"] == 1
                assert counts["samsara_shift_revisions"] == 1
                assert counts["performance_exceptions"] == 1
                assert counts["ranking_snapshots"] == 2
                pol = await v_sess.get(RankingPolicyConfigORM, 1)
                assert pol is not None
                assert pol.driving_target_minutes == 405
            snaps = await list_ranking_snapshots(
                auth_context=_MGR_A, session_factory=v_sf
            )
            assert {s.cause for s in snaps} == {
                CAUSE_POLICY_UPDATE,
                CAUSE_SAMSARA_IMPORT,
            }
        finally:
            await v_engine.dispose()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_rem02_multi_csv1_summary_for_same_driver_matches_preview_and_commit_ranks(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """REM-02 (44.2-H4): Multiple CSV 1 rows mapped to one driver withhold bridge in both preview and commit."""
    from src.performance_store import load_performance_data_bundle_in_session
    from src.ranking_store import load_rankings_bundle_db

    await _seed_base_db(session_factory)
    async with session_factory() as session:
        pol = await session.get(RankingPolicyConfigORM, 1)
        assert pol is not None
        pol.use_scorecard_ranking_inputs = True
        session.add(
            DriverProfileORM(
                name="Blake",
                shift_type="Morning",
                status="Active",
                roster_order=2,
            )
        )
        await session.commit()

    # Avery has 5 shifts WITHOUT Speed-tracked driving duration (so speeding can ONLY come
    # from a validated CSV 1 bridge) and shorter drive (6:00).
    # Blake has 5 shifts WITH Speed-tracked driving duration (2.0% speeding) and longer drive (6:30).
    # Two CSV 1 rows (id:D-OLD mismatched + id:D-NEW validated with 0.05% speeding) both map
    # to active Avery. Preview withholds Avery's bridge (len(s_rows) != 1), so committed
    # RankingSnapshot and load_rankings_bundle_db must also withhold it.
    shift_rows: list[list[str]] = []
    for day_offset in range(5):
        day_str = f"2026-12-{10 + day_offset:02d}"
        shift_rows.append(
            _make_shift_row(
                driver_name="Avery",
                shift_date=day_str,
                on_duty_start=f"{day_str}T06:00:00-08:00",
                departure=f"{day_str}T06:10:00-08:00",
                ret=f"{day_str}T12:10:00-08:00",
                off_duty=f"{day_str}T13:10:00-08:00",
                drive_hm="06:00",
                duty_hm="07:10",
                break_hm="01:00",
                speed_hm="00:00",
                speed_pct="0.00%",
                target_met="No",
                driver_id="D-NEW",
                shift_id=f"SH-AVERY-{day_offset}",
                tracked_hm="",
            )
        )
        shift_rows.append(
            _make_shift_row(
                driver_name="Blake",
                shift_date=day_str,
                on_duty_start=f"{day_str}T06:00:00-08:00",
                departure=f"{day_str}T06:10:00-08:00",
                ret=f"{day_str}T12:40:00-08:00",
                off_duty=f"{day_str}T13:40:00-08:00",
                drive_hm="06:30",
                duty_hm="07:40",
                break_hm="01:00",
                speed_hm="00:08",
                speed_pct="2.05%",
                target_met="Yes",
                driver_id="D-BLAKE",
                shift_id=f"SH-BLAKE-{day_offset}",
                tracked_hm="06:30",
            )
        )

    csv1_rows = [
        # Mismatched old Samsara profile for Avery
        [
            "Avery Legacy",
            "Active",
            "9",
            "54:00",
            "06:00",
            "07:10",
            "06:10",
            "12:10",
            "01:00",
            "0.05%",
            "00:01",
            "9",
            "0.0%",
            "0",
            "0",
            "",
            "D-OLD",
        ],
        # Validated new Samsara profile for Avery (matches the 5 shifts in CSV 2)
        [
            "Avery",
            "Active",
            "5",
            "30:00",
            "06:00",
            "07:10",
            "06:10",
            "12:10",
            "01:00",
            "0.05%",
            "00:00",
            "5",
            "0.0%",
            "0",
            "0",
            "",
            "D-NEW",
        ],
    ]

    uploads = [
        RawCsvUpload("driver_summary.csv", _make_csv_bytes(_CSV1_HEADERS, csv1_rows)),
        RawCsvUpload("shifts.csv", _make_csv_bytes(_CSV2_HEADERS, shift_rows)),
    ]
    decisions = (
        IdentityDecision(
            source_identity_key="id:D-OLD",
            action=IdentityResolutionAction.MAP,
            target_scheduler_driver_name="Avery",
        ),
        IdentityDecision(
            source_identity_key="id:D-NEW",
            action=IdentityResolutionAction.MAP,
            target_scheduler_driver_name="Avery",
        ),
        IdentityDecision(
            source_identity_key="id:D-BLAKE",
            action=IdentityResolutionAction.MAP,
            target_scheduler_driver_name="Blake",
        ),
    )

    async with session_factory() as session:
        preview_bundle = await build_samsara_import_preview_in_session(
            session,
            uploads,
            identity_decisions=decisions,
            selected_window=_WINDOW,
            as_of_date=_AS_OF,
            auth_context=_MGR_A,
        )
    preview = preview_bundle.preview
    assert preview.red_count == 0
    assert preview_bundle.after_scorecard_snapshots

    ack = SamsaraImportAcknowledgement(
        reviewed_preview_fingerprint=preview.preview_fingerprint,
        explicitly_acknowledged=preview.yellow_count > 0,
        acknowledged_yellow_issue_ids=(
            preview.yellow_issue_ids if preview.yellow_count > 0 else ()
        ),
    )
    commit_res = await commit_samsara_import(
        uploads,
        acknowledgement=ack,
        identity_decisions=decisions,
        selected_window=_WINDOW,
        as_of_date=_AS_OF,
        auth_context=_MGR_A,
        session_factory=session_factory,
    )
    assert commit_res.committed is True
    assert commit_res.ranking_snapshot is not None
    assert commit_res.ranking_snapshot.cause == CAUSE_SAMSARA_IMPORT

    # Committed bundle must withhold Avery's multi-row CSV 1 summary identically to Preview
    async with session_factory() as session:
        bundle = await load_performance_data_bundle_in_session(
            session,
            window=_WINDOW,
            auth_context=_MGR_A,
            as_of_date=_AS_OF,
            include_previous_window=False,
            include_coaching_and_reviews=False,
            seed_defaults=False,
        )
    assert "scheduler:avery" not in bundle.current_driver_summaries

    preview_by_drv = {
        s.driver_name: (s.final_shift_rank, round(s.performance_score, 4))
        for s in preview_bundle.after_scorecard_snapshots.values()
    }
    snap_by_drv = {
        e.driver_name: (
            e.final_shift_rank,
            round(float(e.performance_score), 4),
        )
        for e in commit_res.ranking_snapshot.driver_entries
    }
    assert snap_by_drv == preview_by_drv

    from src.models import DriverProfile

    active_drivers = [
        DriverProfile(
            name="Avery",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=5,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            hard_min_wkly=2,
        ),
        DriverProfile(
            name="Blake",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=5,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            hard_min_wkly=2,
        ),
        DriverProfile(
            name="Jordan",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=5,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            hard_min_wkly=2,
        ),
    ]
    _, _, _, _, _, live_snapshots = await load_rankings_bundle_db(
        active_drivers,
        auth_context=_MGR_A,
        as_of_date=_AS_OF,
        session_factory=session_factory,
    )
    live_by_drv = {
        s.driver_name: (s.final_shift_rank, round(s.performance_score, 4))
        for s in live_snapshots.values()
    }
    assert live_by_drv == preview_by_drv


# ==============================================================================
# D-015 — CROSS-CHECK COMMIT REVALIDATION & BATCH RECEIPT COUNTS (WAVE 1 / TASK 2)
# ==============================================================================


@pytest.mark.asyncio
async def test_crosscheck_commit_enforces_yellow_ack_and_persists_sanitized_counts(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Unacknowledged cross-check previews fail; acknowledged commits save PII-free counts."""
    await _seed_base_db(session_factory)
    async with session_factory() as session:
        session.add(
            VehicleSpecORM(
                vehicle_id="VAN-1",
                status="Active",
                shifts_per_day=2,
                display_order=0,
            )
        )
        await session.flush()
        # Avery has a Call-Out on 2026-12-10 with a private note -> Check 1 (1)
        session.add(
            CallOutRecordORM(
                week_of="2026-12-07",
                day_idx=3,
                day_label="Thu 10th",
                calendar_date="2026-12-10",
                vehicle="VAN-1",
                shift="Morning",
                driver="Avery",
                vacated_to_open=False,
                is_excused=False,
                incident_category="unexcused_callout",
                notes="PRIVATE_CALLOUT_NOTE_CANARY",
            )
        )
        # Jordan has 2 past scheduled shifts missing Samsara -> Check 2 (2)
        session.add_all(
            [
                AssignmentRecordORM(
                    day_idx=3,
                    week_num=1,
                    day_label="Thu 10th",
                    calendar_date="2026-12-10",
                    vehicle="VAN-1",
                    shift="Afternoon",
                    driver="Jordan",
                ),
                AssignmentRecordORM(
                    day_idx=4,
                    week_num=1,
                    day_label="Fri 11th",
                    calendar_date="2026-12-11",
                    vehicle="VAN-1",
                    shift="Afternoon",
                    driver="Jordan",
                ),
            ]
        )
        await session.commit()

    csv2 = _make_csv_bytes(
        _CSV2_HEADERS,
        [
            _make_shift_row(
                driver_name="Avery",
                shift_date="2026-12-10",
                driver_id="DRV-A1",
                shift_id="SH-CC-COMMIT-1",
            )
        ],
    )
    uploads = [RawCsvUpload("cc_commit.csv", csv2)]
    window = DateWindow(start_date=date(2026, 12, 10), end_date=date(2026, 12, 11))

    async with session_factory() as session:
        preview_bundle = await build_samsara_import_preview_in_session(
            session,
            uploads,
            auth_context=_MGR_A,
            selected_window=window,
            as_of_date=_AS_OF,
        )
    preview = preview_bundle.preview
    assert preview.red_count == 0
    assert preview.yellow_count == 3

    # 1. Unacknowledged commit must fail with SamsaraImportAcknowledgementRequiredError
    async with session_factory() as session:
        with pytest.raises(SamsaraImportAcknowledgementRequiredError):
            await commit_samsara_import_in_session(
                session,
                uploads,
                acknowledgement=SamsaraImportAcknowledgement(
                    reviewed_preview_fingerprint=preview.preview_fingerprint,
                    explicitly_acknowledged=False,
                    acknowledged_yellow_issue_ids=(),
                ),
                auth_context=_MGR_A,
                selected_window=window,
                as_of_date=_AS_OF,
            )

    # 2. Partial Yellow IDs (missing one cross-check warning) must also fail
    async with session_factory() as session:
        with pytest.raises(SamsaraImportAcknowledgementRequiredError):
            await commit_samsara_import_in_session(
                session,
                uploads,
                acknowledgement=SamsaraImportAcknowledgement(
                    reviewed_preview_fingerprint=preview.preview_fingerprint,
                    explicitly_acknowledged=True,
                    acknowledged_yellow_issue_ids=preview.yellow_issue_ids[:-1],
                ),
                auth_context=_MGR_A,
                selected_window=window,
                as_of_date=_AS_OF,
            )

    # 3. Full explicit acknowledgement commits atomically & saves sanitized counts
    commit_res = await commit_samsara_import(
        uploads,
        acknowledgement=SamsaraImportAcknowledgement(
            reviewed_preview_fingerprint=preview.preview_fingerprint,
            explicitly_acknowledged=True,
            acknowledged_yellow_issue_ids=preview.yellow_issue_ids,
        ),
        auth_context=_MGR_A,
        selected_window=window,
        as_of_date=_AS_OF,
        session_factory=session_factory,
    )
    assert commit_res.committed is True
    assert commit_res.batch_id is not None

    async with session_factory() as session:
        batch_row = await session.get(SamsaraImportBatchORM, commit_res.batch_id)
        assert batch_row is not None
        rec_json = dict(batch_row.reconciliation_json)

    assert rec_json.get("schedule_cross_check_counts") == {
        "driving_on_absence_count": 1,
        "missing_samsara_count": 2,
    }
    assert "SAMSARA_SHIFT_ON_CALLED_OUT_OR_PTO_DAY" in rec_json.get("issue_codes", [])
    assert "SCHEDULED_SHIFT_MISSING_SAMSARA" in rec_json.get("issue_codes", [])

    # Privacy check: zero driver names, private notes, or street addresses in receipt
    serialized_receipt = json.dumps(rec_json)
    for forbidden in (
        "Avery",
        "Jordan",
        "PRIVATE_CALLOUT_NOTE_CANARY",
        "DROP_ORIGIN_CANARY",
        "DROP_DESTINATION_CANARY",
    ):
        assert forbidden not in serialized_receipt


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation_kind", ["callout", "approved_pto", "schedule_slot"])
async def test_crosscheck_commit_rejects_stale_preview_after_ledger_mutation(
    session_factory: async_sessionmaker[AsyncSession],
    mutation_kind: str,
) -> None:
    """Mutating a call-out, Approved PTO, or schedule slot in-window triggers `SamsaraImportStalePreviewError`."""
    await _seed_base_db(session_factory)
    async with session_factory() as session:
        session.add(
            VehicleSpecORM(
                vehicle_id="VAN-1",
                status="Active",
                shifts_per_day=2,
                display_order=0,
            )
        )
        await session.commit()

    csv2 = _make_csv_bytes(
        _CSV2_HEADERS,
        [
            _make_shift_row(
                driver_name="Avery",
                shift_date="2026-12-10",
                driver_id="DRV-A1",
                shift_id=f"SH-STALE-{mutation_kind}",
            )
        ],
    )
    uploads = [RawCsvUpload(f"stale_{mutation_kind}.csv", csv2)]
    window = DateWindow(start_date=date(2026, 12, 10), end_date=date(2026, 12, 11))

    async with session_factory() as session:
        before_bundle = await build_samsara_import_preview_in_session(
            session,
            uploads,
            auth_context=_MGR_A,
            selected_window=window,
            as_of_date=_AS_OF,
        )
    old_preview = before_bundle.preview
    assert old_preview.red_count == 0
    assert old_preview.yellow_count == 0

    # Mutate covered-window ledger between preview and commit
    async with session_factory() as session:
        if mutation_kind == "callout":
            session.add(
                CallOutRecordORM(
                    week_of="2026-12-07",
                    day_idx=3,
                    day_label="Thu 10th",
                    calendar_date="2026-12-10",
                    vehicle="VAN-1",
                    shift="Morning",
                    driver="Avery",
                    vacated_to_open=False,
                    is_excused=False,
                    incident_category="unexcused_callout",
                )
            )
        elif mutation_kind == "approved_pto":
            session.add(
                SwapRequest(
                    id="stale-pto-approved",
                    submittedAt="2026-12-01",
                    weekOf="2026-12-07",
                    driver1="Avery",
                    driver2="TIME OFF",
                    request_kind="time_off",
                    pto_day_indices=[3],  # 2026-12-10
                    status="Approved",
                )
            )
        else:
            session.add(
                AssignmentRecordORM(
                    day_idx=4,
                    week_num=1,
                    day_label="Fri 11th",
                    calendar_date="2026-12-11",
                    vehicle="VAN-1",
                    shift="Afternoon",
                    driver="Jordan",
                )
            )
        await session.commit()

    with pytest.raises(SamsaraImportStalePreviewError) as exc_info:
        await commit_samsara_import(
            uploads,
            acknowledgement=SamsaraImportAcknowledgement(
                reviewed_preview_fingerprint=old_preview.preview_fingerprint,
                explicitly_acknowledged=False,
                acknowledged_yellow_issue_ids=(),
            ),
            auth_context=_MGR_A,
            selected_window=window,
            as_of_date=_AS_OF,
            session_factory=session_factory,
        )

    fresh = exc_info.value.fresh_preview
    assert fresh.preview_fingerprint != old_preview.preview_fingerprint
    assert fresh.yellow_count >= 1
    async with session_factory() as session:
        counts = await _table_counts(session)
    assert counts["samsara_import_batches"] == 0
    assert counts["samsara_shift_records"] == 0


@pytest.mark.asyncio
async def test_crosscheck_clean_commit_records_zero_counts(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A clean batch with zero cross-check warnings persists explicit zero counters."""
    await _seed_base_db(session_factory)
    csv2 = _make_csv_bytes(
        _CSV2_HEADERS,
        [
            _make_shift_row(
                driver_name="Avery",
                shift_date="2026-12-10",
                driver_id="DRV-A1",
                shift_id="SH-CLEAN-ZERO",
            )
        ],
    )
    uploads = [RawCsvUpload("clean_zero.csv", csv2)]
    window = DateWindow(start_date=date(2026, 12, 10), end_date=date(2026, 12, 10))
    async with session_factory() as session:
        bundle = await build_samsara_import_preview_in_session(
            session,
            uploads,
            auth_context=_MGR_A,
            selected_window=window,
            as_of_date=_AS_OF,
        )
    assert bundle.preview.yellow_count == 0
    res = await commit_samsara_import(
        uploads,
        acknowledgement=SamsaraImportAcknowledgement(
            reviewed_preview_fingerprint=bundle.preview.preview_fingerprint,
            explicitly_acknowledged=False,
            acknowledged_yellow_issue_ids=(),
        ),
        auth_context=_MGR_A,
        selected_window=window,
        as_of_date=_AS_OF,
        session_factory=session_factory,
    )
    assert res.committed is True
    assert res.batch_id is not None
    async with session_factory() as session:
        batch_row = await session.get(SamsaraImportBatchORM, res.batch_id)
        assert batch_row is not None
        assert batch_row.reconciliation_json.get("schedule_cross_check_counts") == {
            "driving_on_absence_count": 0,
            "missing_samsara_count": 0,
        }
