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
from sqlalchemy import event, func, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from src import samsara_import_service
from src.auth import SESSION_MANAGER_EMAIL_KEY, AuthContext, AuthorizationError
from src.database import (
    Base,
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
    SystemConstraintParamsORM,
)
from src.performance_models import (
    CanonicalDriverIdentity,
    DateWindow,
    IdentityDecision,
    IdentityResolutionAction,
    PreviewSeverity,
    SpeedingProvenance,
    SummaryValidationResult,
)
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
    SamsaraImportStalePreviewError,
    prepare_guarded_import_commit_in_session,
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


def test_no_public_commit_entrypoint_exposed_before_26d() -> None:
    """Row 26a gate: no public commit route may exist until Row 26d."""
    forbidden_names = (
        "commit_samsara_import",
        "commit_samsara_import_in_session",
        "execute_samsara_import_commit",
        "run_samsara_import_commit",
        "commit_import_batch",
    )
    for name in forbidden_names:
        assert not hasattr(samsara_import_service, name), (
            f"Public commit entrypoint '{name}' must not be exposed in Row 26a."
        )

    exported = set(getattr(samsara_import_service, "__all__", ()))
    public_callables = [
        name
        for name, obj in vars(samsara_import_service).items()
        if not name.startswith("_") and callable(obj) and not isinstance(obj, type)
    ]
    for fn_name in public_callables:
        assert not fn_name.startswith(("commit_", "persist_", "apply_")), (
            f"Unexpected public mutating entrypoint '{fn_name}' in Row 26a."
        )
    assert "prepare_guarded_import_commit_in_session" in exported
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
