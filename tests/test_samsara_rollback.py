"""Async SQLite integration & unit tests for read-only Samsara batch reversal safety (Row 27a).

Exercises `src/samsara_reversal.py` against real async SQLite tables and real
`src/samsara_preview.py`, `src/samsara_import_service.py`, and
`src/samsara_import_store.py` collaborators (zero mocked local `src/` collaborators):
- Zero `streamlit` imports and strict `27a` read-only surface gate.
- Fail-closed `AuthorizationError` BEFORE ANY SQL (`None` + ambient manager, unauth,
  Driver without PIN, Driver with PIN, non-`AuthContext`).
- Invalid `batch_id` (`0`, `-1`, `True`, `False`, `"1"`, `1.5`, `None`) rejected BEFORE ANY SQL.
- Missing batch (`BatchReversalNotFoundError`), `status='preview'` rejection
  (`BatchReversalError`), and `status='rolled_back'` idempotent plan.
- Direct A -> B conflict (`expected_version=1`, `current_version=2`, `blocking_batch_id=B`,
  `recommended_safe_order == (B, A)`) while B is safely reversible (`can_reverse=True`).
- 3-batch chains: direct `A -> B -> C` on S1 AND transitive `A -> S1 <- B, B -> S2 <- C`
  computing `recommended_safe_order == (C, B, A)`, plus diamond & rolled-back intermediate.
- Disjoint Batch A + Batch B returning `can_reverse=True` with zero false conflicts.
- Out-of-band after-image drift without version bump, out-of-band deleted row,
  corrupt/missing `before_json` on update revisions, and Decimal round-trip parity.
- Zero DB write SQL and bounded non-N+1 query count verified via SQL tracing.
"""

from __future__ import annotations

import ast
import csv
import io
from collections.abc import AsyncGenerator, Mapping
from dataclasses import FrozenInstanceError, fields, is_dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pytest
import pytest_asyncio
import streamlit as st
from sqlalchemy import delete, event, func, select, text, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from src import performance_service, samsara_reversal
from src.auth import SESSION_MANAGER_EMAIL_KEY, AuthContext, AuthorizationError
from src.database import (
    ActiveScheduleMetadataORM,
    AssignmentRecordORM,
    Base,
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
    SystemConstraintParamsORM,
    VehicleSpecORM,
)
from src.performance_models import (
    CanonicalDriverIdentity,
    DateWindow,
    ExceptionExclusionFlags,
    IdentityDecision,
    IdentityResolutionAction,
    PerformanceExceptionCategory,
    SpeedingProvenance,
)
from src.ranking_history_store import (
    CAUSE_SAMSARA_IMPORT,
    CAUSE_SAMSARA_REVERSAL,
    MAX_EVENT_ID_LEN,
    list_ranking_snapshots,
)
from src.ranking_store import compute_live_ranking_snapshots_db
from src.samsara_csv import RawCsvUpload
from src.samsara_import_service import (
    SamsaraImportAcknowledgement,
    SamsaraImportCommitResult,
    commit_samsara_import,
    get_samsara_import_cache_epoch,
)
from src.samsara_import_store import (
    ImportBatchStatus,
    serialize_shift_record_snapshot,
)
from src.samsara_preview import build_samsara_import_preview_in_session
from src.samsara_reversal import (
    BatchReversalConflictError,
    BatchReversalError,
    BatchReversalNotFoundError,
    BatchReversalPlan,
    BatchReversalResult,
    ReversalConflictItem,
    evaluate_batch_reversal_safety,
    evaluate_batch_reversal_safety_in_session,
    reverse_samsara_import_batch,
    reverse_samsara_import_batch_in_session,
)
from tests.conftest import AttrDict

REPO_ROOT = Path(__file__).resolve().parent.parent
REVERSAL_PATH = REPO_ROOT / "src" / "samsara_reversal.py"

_MGR_A = AuthContext.manager("fleet.manager@example.com")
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


def _assert_zero_write_sql(statements: list[str]) -> None:
    writes = [
        stmt
        for stmt in statements
        if stmt.lstrip().upper().startswith(_WRITE_SQL_PREFIXES)
    ]
    assert writes == [], f"Unexpected write SQL during read-only 27a check: {writes}"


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


async def _commit_shifts(
    session_factory: async_sessionmaker[AsyncSession],
    rows: list[list[str]],
    *,
    filename: str = "shifts.csv",
    auth_context: AuthContext = _MGR_A,
    selected_window: DateWindow = _WINDOW,
) -> SamsaraImportCommitResult:
    """Pre-reviews and commits a real Samsara CSV 2 upload through `commit_samsara_import`."""
    uploads = [
        RawCsvUpload(
            filename=filename,
            content=_make_csv_bytes(_CSV2_HEADERS, rows),
        )
    ]
    async with session_factory() as session:
        bundle = await build_samsara_import_preview_in_session(
            session,
            uploads,
            auth_context=auth_context,
            selected_window=selected_window,
            as_of_date=_AS_OF,
        )
    preview = bundle.preview
    assert preview.red_count == 0, f"Unexpected RED preview issues: {preview.issues}"
    ack = SamsaraImportAcknowledgement(
        reviewed_preview_fingerprint=preview.preview_fingerprint,
        explicitly_acknowledged=preview.yellow_count > 0,
        acknowledged_yellow_issue_ids=preview.yellow_issue_ids,
    )
    res = await commit_samsara_import(
        uploads,
        acknowledgement=ack,
        auth_context=auth_context,
        selected_window=selected_window,
        as_of_date=_AS_OF,
        session_factory=session_factory,
    )
    assert res.committed is True
    assert res.batch_id is not None
    return res


def _attach_sql_tracer(engine: AsyncEngine) -> tuple[list[str], Any]:
    statements: list[str] = []

    def _on_sql(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _params: Any,
        _ctx: Any,
        _executemany: bool,
    ) -> None:
        statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", _on_sql)
    return statements, _on_sql


def _detach_sql_tracer(engine: AsyncEngine, listener: Any) -> None:
    event.remove(engine.sync_engine, "before_cursor_execute", listener)


# ==============================================================================
# 1. STATIC ARCHITECTURE, DTO INVARIANTS & 27a READ-ONLY GATE
# ==============================================================================


def test_samsara_reversal_has_zero_streamlit_imports() -> None:
    """Verifies `src/samsara_reversal.py` never imports `streamlit`."""
    tree = ast.parse(REVERSAL_PATH.read_text(encoding="utf-8"))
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


def test_samsara_reversal_public_surface_contract() -> None:
    """Verifies Task 27 public export contract on `src.samsara_reversal`."""
    public_names = set(samsara_reversal.__all__)
    expected_public = {
        "BatchReversalConflictError",
        "BatchReversalError",
        "BatchReversalNotFoundError",
        "BatchReversalPlan",
        "BatchReversalResult",
        "ReversalConflictItem",
        "evaluate_batch_reversal_safety",
        "evaluate_batch_reversal_safety_in_session",
        "reverse_samsara_import_batch",
        "reverse_samsara_import_batch_in_session",
    }
    assert public_names == expected_public


def test_reversal_dtos_and_errors_are_frozen_and_validated() -> None:
    """Verifies immutability, inheritance, and defensive invariants on reversal DTOs & errors."""
    conflict = ReversalConflictItem(
        logical_shift_key="samsara:SH-1",
        shift_record_id=10,
        operation="insert",
        expected_version=1,
        current_version=2,
        blocking_batch_id=2,
        reason="Updated by later batch.",
    )
    with pytest.raises(FrozenInstanceError):
        cast(Any, conflict).expected_version = 99

    plan = BatchReversalPlan(
        batch_id=1,
        batch_status="committed",
        is_already_rolled_back=False,
        can_reverse=False,
        revisions_to_delete_count=1,
        revisions_to_restore_count=0,
        affected_logical_shift_keys=("samsara:SH-1",),
        conflicts=(conflict,),
        blocking_batch_ids=(2,),
        recommended_safe_order=(2, 1),
    )
    with pytest.raises(FrozenInstanceError):
        cast(Any, plan).can_reverse = True

    not_found = BatchReversalNotFoundError("missing", batch_id=42)
    assert isinstance(not_found, BatchReversalError)
    assert isinstance(not_found, ValueError)
    assert not_found.batch_id == 42

    conflict_err = BatchReversalConflictError("blocked", plan=plan)
    assert isinstance(conflict_err, BatchReversalError)
    assert isinstance(conflict_err, ValueError)
    assert conflict_err.plan is plan

    with pytest.raises(TypeError):
        BatchReversalConflictError("bad", plan=cast(Any, {"batch_id": 1}))

    with pytest.raises(ValueError):
        BatchReversalPlan(
            batch_id=1,
            batch_status="rolled_back",
            is_already_rolled_back=True,
            can_reverse=True,
            revisions_to_delete_count=0,
            revisions_to_restore_count=0,
            affected_logical_shift_keys=(),
        )

    with pytest.raises(ValueError):
        BatchReversalPlan(
            batch_id=1,
            batch_status="committed",
            is_already_rolled_back=False,
            can_reverse=True,
            revisions_to_delete_count=1,
            revisions_to_restore_count=0,
            affected_logical_shift_keys=("samsara:SH-1",),
            conflicts=(conflict,),
        )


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
        cast(Any, "fleet.manager@example.com"),
    ],
)
async def test_evaluate_safety_denies_unauthorized_callers_before_any_sql(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    bad_auth: AuthContext | None,
) -> None:
    """Unauthorized callers (including `None` with ambient manager) fail closed with 0 SQL."""
    await _seed_base_db(session_factory)
    ambient_state = AttrDict({SESSION_MANAGER_EMAIL_KEY: "fleet.manager@example.com"})
    monkeypatch.setattr(st, "session_state", ambient_state)

    statements, listener = _attach_sql_tracer(db_engine)
    try:
        async with session_factory() as session:
            with pytest.raises(AuthorizationError):
                await evaluate_batch_reversal_safety_in_session(
                    session,
                    1,
                    auth_context=bad_auth,
                )
        assert statements == [], (
            f"Expected 0 SQL on denied in-session call, got: {statements}"
        )

        with pytest.raises(AuthorizationError):
            await evaluate_batch_reversal_safety(
                1,
                auth_context=bad_auth,
                session_factory=session_factory,
            )
        assert statements == [], (
            f"Expected 0 SQL on denied standalone call, got: {statements}"
        )
    finally:
        _detach_sql_tracer(db_engine, listener)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_batch_id", [0, -1, -99, True, False, "1", 1.5, None])
async def test_evaluate_safety_rejects_invalid_batch_id_before_any_sql(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    bad_batch_id: Any,
) -> None:
    """Invalid `batch_id` values are rejected with ValueError BEFORE any SQL executes."""
    await _seed_base_db(session_factory)
    statements, listener = _attach_sql_tracer(db_engine)
    try:
        async with session_factory() as session:
            with pytest.raises(ValueError):
                await evaluate_batch_reversal_safety_in_session(
                    session,
                    bad_batch_id,
                    auth_context=_MGR_A,
                )
        assert statements == [], (
            f"Expected 0 SQL on invalid batch_id, got: {statements}"
        )

        with pytest.raises(ValueError):
            await evaluate_batch_reversal_safety(
                bad_batch_id,
                auth_context=_MGR_A,
                session_factory=session_factory,
            )
        assert statements == [], (
            f"Expected 0 SQL on invalid standalone batch_id, got: {statements}"
        )
    finally:
        _detach_sql_tracer(db_engine, listener)


# ==============================================================================
# 3. MISSING, PREVIEW, AND ALREADY ROLLED-BACK BATCHES
# ==============================================================================


@pytest.mark.asyncio
async def test_missing_preview_and_already_rolled_back_batches(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Verifies missing -> NotFound, preview -> BatchReversalError, rolled_back -> clean plan."""
    await _seed_base_db(session_factory)

    # Seed a preview batch directly
    async with session_factory() as session:
        preview_batch = SamsaraImportBatchORM(
            status=ImportBatchStatus.PREVIEW.value,
            window_start_date=_WINDOW.start_date,
            window_end_date=_WINDOW.end_date,
            content_set_digest="1" * 64,
            preview_digest="2" * 64,
            actor="fleet.manager@example.com",
        )
        session.add(preview_batch)
        await session.commit()
        preview_batch_id = int(preview_batch.id)

    # Commit a real batch, then mark it rolled_back to simulate post-rollback state
    commit_res = await _commit_shifts(
        session_factory,
        [_make_shift_row(driver_name="Avery", shift_id="SH-RB-1")],
    )
    assert commit_res.batch_id is not None
    rolled_back_id = commit_res.batch_id
    async with session_factory() as session:
        await session.execute(
            update(SamsaraImportBatchORM)
            .where(SamsaraImportBatchORM.id == rolled_back_id)
            .values(
                status=ImportBatchStatus.ROLLED_BACK.value,
                rolled_back_at=datetime.now(UTC),
                rolled_back_by="fleet.manager@example.com",
            )
        )
        await session.commit()

    statements, listener = _attach_sql_tracer(db_engine)
    try:
        with pytest.raises(BatchReversalNotFoundError) as nf_exc:
            await evaluate_batch_reversal_safety(
                99999,
                auth_context=_MGR_A,
                session_factory=session_factory,
            )
        assert nf_exc.value.batch_id == 99999

        with pytest.raises(BatchReversalError) as pv_exc:
            await evaluate_batch_reversal_safety(
                preview_batch_id,
                auth_context=_MGR_A,
                session_factory=session_factory,
            )
        assert not isinstance(pv_exc.value, BatchReversalNotFoundError)
        assert "preview" in str(pv_exc.value).lower()

        rb_plan = await evaluate_batch_reversal_safety(
            rolled_back_id,
            auth_context=_MGR_A,
            session_factory=session_factory,
        )
        assert rb_plan.batch_id == rolled_back_id
        assert rb_plan.batch_status == ImportBatchStatus.ROLLED_BACK.value
        assert rb_plan.is_already_rolled_back is True
        assert rb_plan.can_reverse is False
        assert rb_plan.revisions_to_delete_count == 0
        assert rb_plan.revisions_to_restore_count == 0
        assert rb_plan.affected_logical_shift_keys == ()
        assert rb_plan.conflicts == ()
        assert rb_plan.blocking_batch_ids == ()
        assert rb_plan.recommended_safe_order == ()

        _assert_zero_write_sql(statements)
    finally:
        _detach_sql_tracer(db_engine, listener)


# ==============================================================================
# 4. SAFE SINGLE BATCH & DISJOINT BATCHES (ZERO FALSE CONFLICTS)
# ==============================================================================


@pytest.mark.asyncio
async def test_disjoint_batches_have_zero_false_conflicts_and_zero_writes(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Batch A (S1) and disjoint Batch B (S2) are both safely reversible with 0 conflicts."""
    await _seed_base_db(session_factory)

    res_a = await _commit_shifts(
        session_factory,
        [
            _make_shift_row(
                driver_name="Avery",
                driver_id="DRV-A1",
                shift_id="SH-A1",
                shift_date="2026-12-10",
                speed_pct="0.51%",
            ),
            _make_shift_row(
                driver_name="Avery",
                driver_id="DRV-A1",
                shift_id="SH-A2",
                shift_date="2026-12-11",
                on_duty_start="2026-12-11T06:00:00-08:00",
                departure="2026-12-11T06:10:00-08:00",
                ret="2026-12-11T12:40:00-08:00",
                off_duty="2026-12-11T13:34:00-08:00",
                speed_pct="0.00%",
            ),
        ],
        filename="batch_a.csv",
    )
    res_b = await _commit_shifts(
        session_factory,
        [
            _make_shift_row(
                driver_name="Jordan",
                driver_id="DRV-J1",
                shift_id="SH-B1",
                shift_date="2026-12-12",
                on_duty_start="2026-12-12T14:30:00-08:00",
                departure="2026-12-12T14:40:00-08:00",
                ret="2026-12-12T21:10:00-08:00",
                off_duty="2026-12-12T22:04:00-08:00",
                speed_pct="1.25%",
            ),
        ],
        filename="batch_b.csv",
    )
    assert res_a.batch_id is not None and res_b.batch_id is not None

    statements, listener = _attach_sql_tracer(db_engine)
    try:
        plan_a = await evaluate_batch_reversal_safety(
            res_a.batch_id,
            auth_context=_MGR_A,
            session_factory=session_factory,
        )
        assert plan_a.batch_id == res_a.batch_id
        assert plan_a.batch_status == "committed"
        assert plan_a.is_already_rolled_back is False
        assert plan_a.can_reverse is True
        assert plan_a.revisions_to_delete_count == 2
        assert plan_a.revisions_to_restore_count == 0
        assert len(plan_a.affected_logical_shift_keys) == 2
        assert plan_a.conflicts == ()
        assert plan_a.blocking_batch_ids == ()
        assert plan_a.recommended_safe_order == (res_a.batch_id,)

        plan_b = await evaluate_batch_reversal_safety(
            res_b.batch_id,
            auth_context=_MGR_A,
            session_factory=session_factory,
        )
        assert plan_b.can_reverse is True
        assert plan_b.revisions_to_delete_count == 1
        assert plan_b.revisions_to_restore_count == 0
        assert plan_b.conflicts == ()
        assert plan_b.recommended_safe_order == (res_b.batch_id,)

        # Also exercise standalone wrapper with an explicit caller-owned `session=`
        async with session_factory() as existing_session:
            plan_b_via_session = await evaluate_batch_reversal_safety(
                res_b.batch_id,
                auth_context=_MGR_A,
                session=existing_session,
            )
        assert plan_b_via_session == plan_b

        _assert_zero_write_sql(statements)
    finally:
        _detach_sql_tracer(db_engine, listener)


# ==============================================================================
# 5. A THEN B CONFLICT & SAFE ORDER
# ==============================================================================


@pytest.mark.asyncio
async def test_a_then_b_conflict_blocks_a_with_safe_order_and_allows_b(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Batch A inserts S1+S2; Batch B updates S1 (v1->v2): A blocked with (B, A), B allowed."""
    await _seed_base_db(session_factory)

    res_a = await _commit_shifts(
        session_factory,
        [
            _make_shift_row(
                driver_name="Avery",
                driver_id="DRV-A1",
                shift_id="SH-S1",
                shift_date="2026-12-10",
                drive_hm="06:30",
            ),
            _make_shift_row(
                driver_name="Jordan",
                driver_id="DRV-J1",
                shift_id="SH-S2",
                shift_date="2026-12-11",
                on_duty_start="2026-12-11T14:30:00-08:00",
                departure="2026-12-11T14:40:00-08:00",
                ret="2026-12-11T21:10:00-08:00",
                off_duty="2026-12-11T22:04:00-08:00",
                drive_hm="06:30",
            ),
        ],
        filename="batch_a.csv",
    )
    res_b = await _commit_shifts(
        session_factory,
        [
            _make_shift_row(
                driver_name="Avery",
                driver_id="DRV-A1",
                shift_id="SH-S1",
                shift_date="2026-12-10",
                drive_hm="06:20",
            ),
        ],
        filename="batch_b.csv",
    )
    assert res_a.batch_id is not None and res_b.batch_id is not None
    batch_a = res_a.batch_id
    batch_b = res_b.batch_id

    async with session_factory() as session:
        s1_row = (
            (
                await session.execute(
                    select(SamsaraShiftRecordORM).where(
                        SamsaraShiftRecordORM.samsara_shift_id == "SH-S1"
                    )
                )
            )
            .scalars()
            .one()
        )
        s1_id = int(s1_row.id)
        s1_key = str(s1_row.natural_shift_key)

    statements, listener = _attach_sql_tracer(db_engine)
    try:
        plan_a = await evaluate_batch_reversal_safety(
            batch_a,
            auth_context=_MGR_A,
            session_factory=session_factory,
        )
        assert plan_a.batch_id == batch_a
        assert plan_a.batch_status == "committed"
        assert plan_a.is_already_rolled_back is False
        assert plan_a.can_reverse is False
        assert plan_a.revisions_to_delete_count == 2
        assert plan_a.revisions_to_restore_count == 0
        assert len(plan_a.conflicts) == 1

        c0 = plan_a.conflicts[0]
        assert c0.logical_shift_key == s1_key
        assert c0.shift_record_id == s1_id
        assert c0.operation == "insert"
        assert c0.expected_version == 1
        assert c0.current_version == 2
        assert c0.blocking_batch_id == batch_b
        assert c0.reason.strip() != ""

        assert plan_a.blocking_batch_ids == (batch_b,)
        assert plan_a.recommended_safe_order == (batch_b, batch_a)

        # Verify zero PII/address canaries leak into plan or conflict reasons
        all_plan_text = " ".join(_walk_strings(plan_a))
        assert "DROP_ORIGIN_CANARY" not in all_plan_text
        assert "DROP_DESTINATION_CANARY" not in all_plan_text

        # Latest batch B must be safely reversible
        plan_b = await evaluate_batch_reversal_safety(
            batch_b,
            auth_context=_MGR_A,
            session_factory=session_factory,
        )
        assert plan_b.batch_id == batch_b
        assert plan_b.can_reverse is True
        assert plan_b.is_already_rolled_back is False
        assert plan_b.revisions_to_restore_count == 1
        assert plan_b.revisions_to_delete_count == 0
        assert plan_b.affected_logical_shift_keys == (s1_key,)
        assert plan_b.conflicts == ()
        assert plan_b.blocking_batch_ids == ()
        assert plan_b.recommended_safe_order == (batch_b,)

        _assert_zero_write_sql(statements)
    finally:
        _detach_sql_tracer(db_engine, listener)


# ==============================================================================
# 6. 3-BATCH CHAINS (DIRECT, TRANSITIVE, DIAMOND & ROLLED-BACK INTERMEDIATE)
# ==============================================================================


@pytest.mark.asyncio
async def test_three_batch_direct_chain_a_b_c_on_same_shift(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Direct 3-batch chain A -> B -> C all modifying S1 yields safe order (C, B, A)."""
    await _seed_base_db(session_factory)

    res_a = await _commit_shifts(
        session_factory,
        [_make_shift_row(driver_name="Avery", shift_id="SH-CHAIN-1", drive_hm="06:30")],
        filename="a.csv",
    )
    res_b = await _commit_shifts(
        session_factory,
        [_make_shift_row(driver_name="Avery", shift_id="SH-CHAIN-1", drive_hm="06:25")],
        filename="b.csv",
    )
    res_c = await _commit_shifts(
        session_factory,
        [_make_shift_row(driver_name="Avery", shift_id="SH-CHAIN-1", drive_hm="06:20")],
        filename="c.csv",
    )
    assert res_a.batch_id and res_b.batch_id and res_c.batch_id
    a_id, b_id, c_id = res_a.batch_id, res_b.batch_id, res_c.batch_id

    statements, listener = _attach_sql_tracer(db_engine)
    try:
        plan_a = await evaluate_batch_reversal_safety(
            a_id, auth_context=_MGR_A, session_factory=session_factory
        )
        assert plan_a.can_reverse is False
        assert len(plan_a.conflicts) == 1
        assert plan_a.conflicts[0].expected_version == 1
        assert plan_a.conflicts[0].current_version == 3
        assert plan_a.conflicts[0].blocking_batch_id == c_id
        assert plan_a.blocking_batch_ids == (c_id, b_id)
        assert plan_a.recommended_safe_order == (c_id, b_id, a_id)

        plan_b = await evaluate_batch_reversal_safety(
            b_id, auth_context=_MGR_A, session_factory=session_factory
        )
        assert plan_b.can_reverse is False
        assert plan_b.blocking_batch_ids == (c_id,)
        assert plan_b.recommended_safe_order == (c_id, b_id)

        plan_c = await evaluate_batch_reversal_safety(
            c_id, auth_context=_MGR_A, session_factory=session_factory
        )
        assert plan_c.can_reverse is True
        assert plan_c.revisions_to_restore_count == 1
        assert plan_c.recommended_safe_order == (c_id,)

        _assert_zero_write_sql(statements)
    finally:
        _detach_sql_tracer(db_engine, listener)


@pytest.mark.asyncio
async def test_three_batch_transitive_chain_a_s1_b_s2_c(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Transitive conflict (A->S1<-B and B->S2<-C, where C never touches S1) yields (C, B, A)."""
    await _seed_base_db(session_factory)

    # Batch A: inserts S1 (v1)
    res_a = await _commit_shifts(
        session_factory,
        [
            _make_shift_row(
                driver_name="Avery",
                driver_id="DRV-A1",
                shift_id="SH-TR-1",
                shift_date="2026-12-10",
                drive_hm="06:30",
            )
        ],
        filename="tr_a.csv",
    )
    # Batch B: updates S1 (v1->v2) AND inserts S2 (v1)
    res_b = await _commit_shifts(
        session_factory,
        [
            _make_shift_row(
                driver_name="Avery",
                driver_id="DRV-A1",
                shift_id="SH-TR-1",
                shift_date="2026-12-10",
                drive_hm="06:22",
            ),
            _make_shift_row(
                driver_name="Jordan",
                driver_id="DRV-J1",
                shift_id="SH-TR-2",
                shift_date="2026-12-11",
                on_duty_start="2026-12-11T14:30:00-08:00",
                departure="2026-12-11T14:40:00-08:00",
                ret="2026-12-11T21:10:00-08:00",
                off_duty="2026-12-11T22:04:00-08:00",
                drive_hm="06:30",
            ),
        ],
        filename="tr_b.csv",
    )
    # Batch C: updates S2 (v1->v2) ONLY (never touches S1!)
    res_c = await _commit_shifts(
        session_factory,
        [
            _make_shift_row(
                driver_name="Jordan",
                driver_id="DRV-J1",
                shift_id="SH-TR-2",
                shift_date="2026-12-11",
                on_duty_start="2026-12-11T14:30:00-08:00",
                departure="2026-12-11T14:40:00-08:00",
                ret="2026-12-11T21:10:00-08:00",
                off_duty="2026-12-11T22:04:00-08:00",
                drive_hm="06:15",
            ),
        ],
        filename="tr_c.csv",
    )
    assert res_a.batch_id and res_b.batch_id and res_c.batch_id
    a_id, b_id, c_id = res_a.batch_id, res_b.batch_id, res_c.batch_id

    statements, listener = _attach_sql_tracer(db_engine)
    try:
        plan_a = await evaluate_batch_reversal_safety(
            a_id, auth_context=_MGR_A, session_factory=session_factory
        )
        assert plan_a.can_reverse is False
        assert len(plan_a.conflicts) == 1
        assert plan_a.conflicts[0].expected_version == 1
        assert plan_a.conflicts[0].current_version == 2
        assert plan_a.conflicts[0].blocking_batch_id == b_id
        assert plan_a.blocking_batch_ids == (c_id, b_id)
        assert plan_a.recommended_safe_order == (c_id, b_id, a_id)

        plan_b = await evaluate_batch_reversal_safety(
            b_id, auth_context=_MGR_A, session_factory=session_factory
        )
        assert plan_b.can_reverse is False
        assert len(plan_b.conflicts) == 1
        assert plan_b.conflicts[0].blocking_batch_id == c_id
        assert plan_b.blocking_batch_ids == (c_id,)
        assert plan_b.recommended_safe_order == (c_id, b_id)

        plan_c = await evaluate_batch_reversal_safety(
            c_id, auth_context=_MGR_A, session_factory=session_factory
        )
        assert plan_c.can_reverse is True
        assert plan_c.recommended_safe_order == (c_id,)

        _assert_zero_write_sql(statements)
    finally:
        _detach_sql_tracer(db_engine, listener)


@pytest.mark.asyncio
async def test_diamond_dependency_and_rolled_back_intermediate_exclusion(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Verifies diamond dependencies order newest first and rolled-back batches are ignored."""
    await _seed_base_db(session_factory)

    # Batch A inserts S1 and S2
    res_a = await _commit_shifts(
        session_factory,
        [
            _make_shift_row(
                driver_name="Avery",
                driver_id="DRV-A1",
                shift_id="SH-D1",
                shift_date="2026-12-10",
                drive_hm="06:30",
            ),
            _make_shift_row(
                driver_name="Jordan",
                driver_id="DRV-J1",
                shift_id="SH-D2",
                shift_date="2026-12-11",
                on_duty_start="2026-12-11T14:30:00-08:00",
                departure="2026-12-11T14:40:00-08:00",
                ret="2026-12-11T21:10:00-08:00",
                off_duty="2026-12-11T22:04:00-08:00",
                drive_hm="06:30",
            ),
        ],
        filename="d_a.csv",
    )
    # Batch B updates S1; Batch C updates S2
    res_b = await _commit_shifts(
        session_factory,
        [
            _make_shift_row(
                driver_name="Avery",
                driver_id="DRV-A1",
                shift_id="SH-D1",
                shift_date="2026-12-10",
                drive_hm="06:24",
            ),
        ],
        filename="d_b.csv",
    )
    res_c = await _commit_shifts(
        session_factory,
        [
            _make_shift_row(
                driver_name="Jordan",
                driver_id="DRV-J1",
                shift_id="SH-D2",
                shift_date="2026-12-11",
                on_duty_start="2026-12-11T14:30:00-08:00",
                departure="2026-12-11T14:40:00-08:00",
                ret="2026-12-11T21:10:00-08:00",
                off_duty="2026-12-11T22:04:00-08:00",
                drive_hm="06:18",
            ),
        ],
        filename="d_c.csv",
    )
    assert res_a.batch_id and res_b.batch_id and res_c.batch_id
    a_id, b_id, c_id = res_a.batch_id, res_b.batch_id, res_c.batch_id

    statements, listener = _attach_sql_tracer(db_engine)
    try:
        plan_a = await evaluate_batch_reversal_safety(
            a_id, auth_context=_MGR_A, session_factory=session_factory
        )
        assert plan_a.can_reverse is False
        assert len(plan_a.conflicts) == 2
        assert plan_a.blocking_batch_ids == (c_id, b_id)
        assert plan_a.recommended_safe_order == (c_id, b_id, a_id)
        _assert_zero_write_sql(statements)
    finally:
        _detach_sql_tracer(db_engine, listener)

    # Simulate Batch B already rolled back (S1 restored to A's v1, B status='rolled_back')
    async with session_factory() as session:
        rev_b = (
            (
                await session.execute(
                    select(SamsaraShiftRevisionORM).where(
                        SamsaraShiftRevisionORM.batch_id == b_id
                    )
                )
            )
            .scalars()
            .one()
        )
        assert rev_b.before_json is not None
        s1_row = (
            (
                await session.execute(
                    select(SamsaraShiftRecordORM).where(
                        SamsaraShiftRecordORM.samsara_shift_id == "SH-D1"
                    )
                )
            )
            .scalars()
            .one()
        )
        s1_row.driving_seconds = int(rev_b.before_json["driving_seconds"])
        s1_row.last_updated_batch_id = a_id
        s1_row.version = 1
        await session.execute(
            update(SamsaraImportBatchORM)
            .where(SamsaraImportBatchORM.id == b_id)
            .values(status=ImportBatchStatus.ROLLED_BACK.value)
        )
        await session.commit()

    statements2, listener2 = _attach_sql_tracer(db_engine)
    try:
        plan_a_after_b_rb = await evaluate_batch_reversal_safety(
            a_id, auth_context=_MGR_A, session_factory=session_factory
        )
        assert plan_a_after_b_rb.can_reverse is False
        assert len(plan_a_after_b_rb.conflicts) == 1
        assert plan_a_after_b_rb.conflicts[0].blocking_batch_id == c_id
        assert b_id not in plan_a_after_b_rb.blocking_batch_ids
        assert plan_a_after_b_rb.blocking_batch_ids == (c_id,)
        assert plan_a_after_b_rb.recommended_safe_order == (c_id, a_id)
        _assert_zero_write_sql(statements2)
    finally:
        _detach_sql_tracer(db_engine, listener2)


# ==============================================================================
# 7. OUT-OF-BAND DRIFT, DELETED ROW, CORRUPT BEFORE_JSON & DECIMAL PARITY
# ==============================================================================


@pytest.mark.asyncio
async def test_out_of_band_column_drift_without_version_bump_causes_conflict(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Mutating a shift column directly without bumping `version` triggers a snapshot conflict."""
    await _seed_base_db(session_factory)
    res_a = await _commit_shifts(
        session_factory,
        [_make_shift_row(driver_name="Avery", shift_id="SH-DRIFT-1", drive_hm="06:30")],
    )
    assert res_a.batch_id is not None

    # Modify driving_seconds out-of-band WITHOUT bumping version or last_updated_batch_id
    async with session_factory() as session:
        await session.execute(
            update(SamsaraShiftRecordORM)
            .where(SamsaraShiftRecordORM.samsara_shift_id == "SH-DRIFT-1")
            .values(driving_seconds=12345)
        )
        await session.commit()

    statements, listener = _attach_sql_tracer(db_engine)
    try:
        plan = await evaluate_batch_reversal_safety(
            res_a.batch_id, auth_context=_MGR_A, session_factory=session_factory
        )
        assert plan.can_reverse is False
        assert len(plan.conflicts) == 1
        c = plan.conflicts[0]
        assert c.expected_version == 1
        assert c.current_version == 1
        assert c.blocking_batch_id is None
        assert c.shift_record_id is not None
        assert "after-image" in c.reason.lower() or "snapshot" in c.reason.lower()
        assert plan.blocking_batch_ids == ()
        assert plan.recommended_safe_order == ()
        _assert_zero_write_sql(statements)
    finally:
        _detach_sql_tracer(db_engine, listener)


@pytest.mark.asyncio
async def test_out_of_band_deleted_shift_row_causes_conflict(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Deleting a shift row out-of-band causes an explicit conflict with `current_version=None`."""
    await _seed_base_db(session_factory)
    res_a = await _commit_shifts(
        session_factory,
        [_make_shift_row(driver_name="Avery", shift_id="SH-DEL-1")],
    )
    assert res_a.batch_id is not None

    async with session_factory() as session:
        await session.execute(
            delete(SamsaraShiftRecordORM).where(
                SamsaraShiftRecordORM.samsara_shift_id == "SH-DEL-1"
            )
        )
        await session.commit()

    statements, listener = _attach_sql_tracer(db_engine)
    try:
        plan = await evaluate_batch_reversal_safety(
            res_a.batch_id, auth_context=_MGR_A, session_factory=session_factory
        )
        assert plan.can_reverse is False
        assert len(plan.conflicts) == 1
        c = plan.conflicts[0]
        assert c.shift_record_id is None
        assert c.expected_version == 1
        assert c.current_version is None
        assert c.blocking_batch_id is None
        assert "missing" in c.reason.lower() or "deleted" in c.reason.lower()
        assert plan.blocking_batch_ids == ()
        assert plan.recommended_safe_order == ()
        _assert_zero_write_sql(statements)
    finally:
        _detach_sql_tracer(db_engine, listener)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_before_json", [None, {}, {"id": 1}])
async def test_update_revision_with_invalid_before_json_is_rejected(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    bad_before_json: Any,
) -> None:
    """An `update` revision lacking a valid `before_json` cannot be safely reversed."""
    await _seed_base_db(session_factory)
    await _commit_shifts(
        session_factory,
        [_make_shift_row(driver_name="Avery", shift_id="SH-BADB-1", drive_hm="06:30")],
        filename="a.csv",
    )
    res_b = await _commit_shifts(
        session_factory,
        [_make_shift_row(driver_name="Avery", shift_id="SH-BADB-1", drive_hm="06:20")],
        filename="b.csv",
    )
    assert res_b.batch_id is not None

    async with session_factory() as session:
        await session.execute(
            update(SamsaraShiftRevisionORM)
            .where(SamsaraShiftRevisionORM.batch_id == res_b.batch_id)
            .values(before_json=bad_before_json)
        )
        await session.commit()

    statements, listener = _attach_sql_tracer(db_engine)
    try:
        plan = await evaluate_batch_reversal_safety(
            res_b.batch_id, auth_context=_MGR_A, session_factory=session_factory
        )
        assert plan.can_reverse is False
        assert len(plan.conflicts) == 1
        c = plan.conflicts[0]
        assert c.operation == "update"
        assert c.blocking_batch_id is None
        assert "before" in c.reason.lower()
        assert plan.recommended_safe_order == ()
        _assert_zero_write_sql(statements)
    finally:
        _detach_sql_tracer(db_engine, listener)


@pytest.mark.asyncio
async def test_decimal_round_trip_parity_and_decimal_drift_detection(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Scale-normalized `displayed_speeding_pct` matches on reload, while true change conflicts."""
    await _seed_base_db(session_factory)
    res_a = await _commit_shifts(
        session_factory,
        [_make_shift_row(driver_name="Avery", shift_id="SH-DEC-1", speed_pct="0.51%")],
    )
    assert res_a.batch_id is not None

    # Verify serialize_shift_record_snapshot is idempotent across DB reload
    async with session_factory() as session:
        row = (
            (
                await session.execute(
                    select(SamsaraShiftRecordORM).where(
                        SamsaraShiftRecordORM.samsara_shift_id == "SH-DEC-1"
                    )
                )
            )
            .scalars()
            .one()
        )
        rev = (
            (
                await session.execute(
                    select(SamsaraShiftRevisionORM).where(
                        SamsaraShiftRevisionORM.batch_id == res_a.batch_id
                    )
                )
            )
            .scalars()
            .one()
        )
        assert serialize_shift_record_snapshot(row) == rev.after_json

    # Simulate a legacy revision whose after_json stored trailing zeros ("0.510")
    async with session_factory() as session:
        rev = (
            (
                await session.execute(
                    select(SamsaraShiftRevisionORM).where(
                        SamsaraShiftRevisionORM.batch_id == res_a.batch_id
                    )
                )
            )
            .scalars()
            .one()
        )
        legacy_after = dict(rev.after_json)
        legacy_after["displayed_speeding_pct"] = "0.510"
        rev.after_json = legacy_after
        await session.commit()

    plan_ok = await evaluate_batch_reversal_safety(
        res_a.batch_id, auth_context=_MGR_A, session_factory=session_factory
    )
    assert plan_ok.can_reverse is True

    # Now actually mutate displayed_speeding_pct out-of-band (0.51 -> 0.52)
    async with session_factory() as session:
        await session.execute(
            update(SamsaraShiftRecordORM)
            .where(SamsaraShiftRecordORM.samsara_shift_id == "SH-DEC-1")
            .values(displayed_speeding_pct=Decimal("0.52"))
        )
        await session.commit()

    statements, listener = _attach_sql_tracer(db_engine)
    try:
        plan_drift = await evaluate_batch_reversal_safety(
            res_a.batch_id, auth_context=_MGR_A, session_factory=session_factory
        )
        assert plan_drift.can_reverse is False
        assert len(plan_drift.conflicts) == 1
        assert plan_drift.conflicts[0].blocking_batch_id is None
        _assert_zero_write_sql(statements)
    finally:
        _detach_sql_tracer(db_engine, listener)


# ==============================================================================
# 8. BOUNDED QUERY VOLUME (NO N+1) & ZERO-REVISION BATCH
# ==============================================================================


@pytest.mark.asyncio
async def test_query_volume_is_bounded_for_many_shifts_and_zero_revision_batch(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Evaluating a 14-shift batch executes O(1) bounded SELECTs (no per-shift N+1 queries)."""
    await _seed_base_db(session_factory)

    rows = [
        _make_shift_row(
            driver_name="Avery",
            driver_id="DRV-A1",
            shift_id=f"SH-BULK-{day:02d}",
            shift_date=f"2026-12-{day:02d}",
            on_duty_start=f"2026-12-{day:02d}T06:00:00-08:00",
            departure=f"2026-12-{day:02d}T06:10:00-08:00",
            ret=f"2026-12-{day:02d}T12:40:00-08:00",
            off_duty=f"2026-12-{day:02d}T13:34:00-08:00",
        )
        for day in range(9, 23)
    ]
    res = await _commit_shifts(session_factory, rows)
    assert res.batch_id is not None

    # Seed a zero-revision committed batch (e.g., identity-only batch)
    async with session_factory() as session:
        empty_batch = SamsaraImportBatchORM(
            status=ImportBatchStatus.COMMITTED.value,
            window_start_date=_WINDOW.start_date,
            window_end_date=_WINDOW.end_date,
            content_set_digest="9" * 64,
            preview_digest="8" * 64,
            actor="fleet.manager@example.com",
            committed_at=datetime.now(UTC),
        )
        session.add(empty_batch)
        await session.commit()
        empty_batch_id = int(empty_batch.id)

    statements, listener = _attach_sql_tracer(db_engine)
    try:
        plan = await evaluate_batch_reversal_safety(
            res.batch_id, auth_context=_MGR_A, session_factory=session_factory
        )
        assert plan.can_reverse is True
        assert plan.revisions_to_delete_count == 14
        assert plan.revisions_to_restore_count == 0
        # 1 batch SELECT + 1 revisions SELECT + 1 batched shifts SELECT = 3 SELECTs (bounded!)
        select_count = sum(
            1 for stmt in statements if stmt.lstrip().upper().startswith("SELECT")
        )
        assert select_count <= 4, (
            f"Expected O(1) bounded queries, got {select_count}: {statements}"
        )
        _assert_zero_write_sql(statements)

        empty_plan = await evaluate_batch_reversal_safety(
            empty_batch_id, auth_context=_MGR_A, session_factory=session_factory
        )
        assert empty_plan.can_reverse is True
        assert empty_plan.revisions_to_delete_count == 0
        assert empty_plan.revisions_to_restore_count == 0
        assert empty_plan.affected_logical_shift_keys == ()
        assert empty_plan.recommended_safe_order == (empty_batch_id,)
        _assert_zero_write_sql(statements)
    finally:
        _detach_sql_tracer(db_engine, listener)


# ==============================================================================
# 9. ROW 27b — FAIL-CLOSED RBAC & INPUT VALIDATION BEFORE ANY SQL
# ==============================================================================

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

_CSV3_HEADERS: list[str] = [
    "Metric",
    "Value",
    "Unit",
    "Basis / note",
]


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
        cast(Any, "fleet.manager@example.com"),
    ],
)
async def test_reverse_batch_denies_unauthorized_callers_before_any_sql(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    bad_auth: AuthContext | None,
) -> None:
    """Unauthorized reversal calls (including None+ambient manager) fail closed with 0 SQL."""
    await _seed_base_db(session_factory)
    ambient_state = AttrDict({SESSION_MANAGER_EMAIL_KEY: "fleet.manager@example.com"})
    monkeypatch.setattr(st, "session_state", ambient_state)

    epoch_before = get_samsara_import_cache_epoch()
    hook_calls: list[BatchReversalResult] = []
    statements, listener = _attach_sql_tracer(db_engine)
    try:
        async with session_factory() as session:
            with pytest.raises(AuthorizationError):
                await reverse_samsara_import_batch_in_session(
                    session,
                    1,
                    auth_context=bad_auth,
                )
        assert statements == [], (
            f"Expected 0 SQL on denied in-session call: {statements}"
        )

        with pytest.raises(AuthorizationError):
            await reverse_samsara_import_batch(
                1,
                auth_context=bad_auth,
                session_factory=session_factory,
                on_reversal_success=hook_calls.append,
            )
        assert statements == [], (
            f"Expected 0 SQL on denied standalone call: {statements}"
        )
        assert get_samsara_import_cache_epoch() == epoch_before
        assert hook_calls == []
    finally:
        _detach_sql_tracer(db_engine, listener)


@pytest.mark.asyncio
async def test_reverse_batch_rejects_malformed_inputs_before_any_sql(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Invalid batch_id, snapshot_event_id, as_of_date, and callback fail BEFORE SQL."""
    await _seed_base_db(session_factory)
    epoch_before = get_samsara_import_cache_epoch()
    statements, listener = _attach_sql_tracer(db_engine)
    try:
        for bad_id in (0, -1, True, False, "1", None):
            with pytest.raises(ValueError):
                await reverse_samsara_import_batch(
                    cast(Any, bad_id),
                    auth_context=_MGR_A,
                    session_factory=session_factory,
                )
            async with session_factory() as session:
                with pytest.raises(ValueError):
                    await reverse_samsara_import_batch_in_session(
                        session,
                        cast(Any, bad_id),
                        auth_context=_MGR_A,
                    )

        for bad_event_id, expected_exc in (
            ("", ValueError),
            ("   ", ValueError),
            ("x" * (MAX_EVENT_ID_LEN + 1), ValueError),
            (123, TypeError),
        ):
            with pytest.raises(expected_exc):
                await reverse_samsara_import_batch(
                    1,
                    auth_context=_MGR_A,
                    snapshot_event_id=cast(Any, bad_event_id),
                    session_factory=session_factory,
                )

        with pytest.raises(TypeError):
            await reverse_samsara_import_batch(
                1,
                auth_context=_MGR_A,
                as_of_date=cast(Any, datetime(2026, 12, 22, 12, 0, tzinfo=UTC)),
                session_factory=session_factory,
            )

        with pytest.raises(TypeError):
            await reverse_samsara_import_batch(
                1,
                auth_context=_MGR_A,
                on_reversal_success=cast(Any, "not_callable"),
                session_factory=session_factory,
            )

        assert statements == [], f"Expected 0 SQL on malformed inputs: {statements}"
        assert get_samsara_import_cache_epoch() == epoch_before
    finally:
        _detach_sql_tracer(db_engine, listener)


# ==============================================================================
# 10. ROW 27b — FULL LIFECYCLE: CONFLICT A -> UNDO B -> UNDO A -> REPEAT -> RE-IMPORT
# ==============================================================================


async def _commit_uploads(
    session_factory: async_sessionmaker[AsyncSession],
    uploads: list[RawCsvUpload],
    *,
    identity_decisions: tuple[IdentityDecision, ...] = (),
    auth_context: AuthContext = _MGR_A,
    selected_window: DateWindow = _WINDOW,
) -> SamsaraImportCommitResult:
    async with session_factory() as session:
        bundle = await build_samsara_import_preview_in_session(
            session,
            uploads,
            auth_context=auth_context,
            selected_window=selected_window,
            identity_decisions=identity_decisions,
            as_of_date=_AS_OF,
        )
    preview = bundle.preview
    assert preview.red_count == 0, f"Unexpected RED preview issues: {preview.issues}"
    ack = SamsaraImportAcknowledgement(
        reviewed_preview_fingerprint=preview.preview_fingerprint,
        explicitly_acknowledged=preview.yellow_count > 0,
        acknowledged_yellow_issue_ids=preview.yellow_issue_ids,
    )
    res = await commit_samsara_import(
        uploads,
        acknowledgement=ack,
        auth_context=auth_context,
        selected_window=selected_window,
        identity_decisions=identity_decisions,
        as_of_date=_AS_OF,
        session_factory=session_factory,
    )
    assert res.committed is True
    assert res.batch_id is not None
    return res


@pytest.mark.asyncio
async def test_conflict_reject_a_then_undo_b_then_undo_a_preserves_non_owned_data(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Full end-to-end reversal proof: reject A, undo B, undo A, repeat A, re-import A."""
    await _seed_base_db(session_factory)

    # Enable scorecard ranking inputs with min_performance_shifts=1 and seed a published schedule
    async with session_factory() as session:
        policy_row = await session.get(RankingPolicyConfigORM, 1)
        assert policy_row is not None
        policy_row.use_scorecard_ranking_inputs = True
        policy_row.min_performance_shifts = 1
        session.add(
            VehicleSpecORM(
                vehicle_id="VAN-1",
                status="Active",
                shifts_per_day=2,
                display_order=0,
            )
        )
        session.add(
            AssignmentRecordORM(
                day_idx=0,
                week_num=1,
                day_label="Wed 12/09",
                calendar_date="2026-12-09",
                vehicle="VAN-1",
                shift="Morning",
                driver="Avery",
            )
        )
        session.add(
            ActiveScheduleMetadataORM(
                id=1,
                status="OPTIMAL",
                objective_value=100.0,
                solve_time_seconds=0.5,
                grid_lookup_serialized={"0|VAN-1|Morning": "Avery"},
                driver_lookup_serialized={"Avery": ["0|VAN-1|Morning"]},
            )
        )
        await session.commit()

    async with session_factory() as session:
        active_drivers = [
            row.to_domain()
            for row in (
                await session.execute(
                    select(DriverProfileORM).order_by(
                        DriverProfileORM.roster_order.asc()
                    )
                )
            )
            .scalars()
            .all()
        ]
    pre_a_rankings = await compute_live_ranking_snapshots_db(
        None,
        active_drivers,
        as_of_date=_AS_OF,
        auth_context=_MGR_A,
        session_factory=session_factory,
    )

    # Batch A: CSV 1 (validated summary for Avery w/ bridgeable speed %) + CSV 2 (Avery missing tracked, Jordan tracked, Archived D18) + CSV 3 hub summary
    csv1_a = _make_csv_bytes(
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
                "100.0%",
                "0",
                "0",
                "",
                "DRV-A1",
            ]
        ],
    )
    csv2_a = _make_csv_bytes(
        _CSV2_HEADERS,
        [
            _make_shift_row(
                driver_name="Avery",
                driver_id="DRV-A1",
                shift_id="SH-LIFE-1",
                shift_date="2026-12-10",
                drive_hm="06:30",
                speed_hm="00:02",
                speed_pct="0.51%",
                tracked_hm="",  # missing tracked -> bridges via validated CSV 1!
            ),
            _make_shift_row(
                driver_name="Jordan",
                driver_id="DRV-J1",
                shift_id="SH-LIFE-2",
                shift_date="2026-12-11",
                on_duty_start="2026-12-11T14:30:00-08:00",
                departure="2026-12-11T14:40:00-08:00",
                ret="2026-12-11T21:10:00-08:00",
                off_duty="2026-12-11T22:04:00-08:00",
                drive_hm="06:30",
                tracked_hm="06:30",
            ),
            _make_shift_row(
                driver_name="Former Driver D18",
                driver_id="DRV-D18",
                shift_id="SH-LIFE-D18",
                shift_date="2026-12-12",
                on_duty_start="2026-12-12T06:00:00-08:00",
                departure="2026-12-12T06:10:00-08:00",
                ret="2026-12-12T12:40:00-08:00",
                off_duty="2026-12-12T13:34:00-08:00",
                drive_hm="06:30",
                tracked_hm="06:30",
            ),
        ],
    )
    csv3_a = _make_csv_bytes(
        _CSV3_HEADERS,
        [
            ["Total shifts worked", "3", "shifts", "CSV 2 total"],
            ["Total drive time", "19:30", "HH:MM", "CSV 2 total"],
        ],
    )
    uploads_a = [
        RawCsvUpload(filename="drivers_a.csv", content=csv1_a),
        RawCsvUpload(filename="shifts_a.csv", content=csv2_a),
        RawCsvUpload(filename="hub_a.csv", content=csv3_a),
    ]
    d18_decision = IdentityDecision(
        source_identity_key="id:DRV-D18",
        action=IdentityResolutionAction.ARCHIVE,
        archived_display_label="Former Driver D18",
        external_samsara_id="DRV-D18",
    )
    res_a = await _commit_uploads(
        session_factory,
        uploads_a,
        identity_decisions=(d18_decision,),
    )
    assert res_a.batch_id is not None
    batch_a = res_a.batch_id

    # Verify Avery's CSV 1 speed bridge is active after Batch A
    avery_card_post_a = await performance_service.load_driver_scorecard(
        CanonicalDriverIdentity.for_scheduler("Avery"),
        window=_WINDOW,
        as_of_date=_AS_OF,
        auth_context=_MGR_A,
        session_factory=session_factory,
    )
    assert (
        avery_card_post_a.safety.provenance is SpeedingProvenance.VALIDATED_CSV1_BRIDGE
    )

    # Fetch S1 & S2 IDs and keys
    async with session_factory() as session:
        s1_row = (
            (
                await session.execute(
                    select(SamsaraShiftRecordORM).where(
                        SamsaraShiftRecordORM.samsara_shift_id == "SH-LIFE-1"
                    )
                )
            )
            .scalars()
            .one()
        )
        s2_row = (
            (
                await session.execute(
                    select(SamsaraShiftRecordORM).where(
                        SamsaraShiftRecordORM.samsara_shift_id == "SH-LIFE-2"
                    )
                )
            )
            .scalars()
            .one()
        )
        s1_id, s1_key = int(s1_row.id), str(s1_row.natural_shift_key)
        s2_id, s2_key = int(s2_row.id), str(s2_row.natural_shift_key)
        s1_post_a_snapshot = serialize_shift_record_snapshot(s1_row)

    # Attach PerformanceExceptionORM (+ audit logs) to S1 & S2, plus Coaching + Review Snapshot
    # Keep exclude_from_attendance=False & exclude_from_drive_time=False on S1 so S1's
    # drive duration visibly moves live scorecard rankings on Batch B and recovers on Undo B/A.
    exc_s1 = await performance_service.create_performance_exception(
        driver_identity=CanonicalDriverIdentity.for_scheduler("Avery"),
        shift_date=date(2026, 12, 10),
        category=PerformanceExceptionCategory.VEHICLE_FAILURE,
        exclusion_flags=ExceptionExclusionFlags(exclude_from_incomplete_rate=True),
        linked_shift_record_id=s1_id,
        linked_logical_shift_key=s1_key,
        notes="Van alternator warning on S1",
        auth_context=_MGR_A,
        session_factory=session_factory,
    )
    exc_s2 = await performance_service.create_performance_exception(
        driver_identity=CanonicalDriverIdentity.for_scheduler("Jordan"),
        shift_date=date(2026, 12, 11),
        category=PerformanceExceptionCategory.WEATHER_INTERRUPTION,
        exclusion_flags=ExceptionExclusionFlags(exclude_from_incomplete_rate=True),
        linked_shift_record_id=s2_id,
        linked_logical_shift_key=s2_key,
        notes="Heavy fog delay on S2",
        auth_context=_MGR_A,
        session_factory=session_factory,
    )
    coaching_dto, attached_review = await performance_service.create_coaching_record(
        driver_identity=CanonicalDriverIdentity.for_scheduler("Avery"),
        coaching_date=date(2026, 12, 15),
        agreed_objectives="Maintain pre-trip inspection cadence",
        manager_notes="Confidential coaching note",
        attach_review_window=_WINDOW,
        as_of_date=_AS_OF,
        auth_context=_MGR_A,
        session_factory=session_factory,
    )
    assert attached_review is not None

    post_a_rankings = await compute_live_ranking_snapshots_db(
        None,
        active_drivers,
        as_of_date=_AS_OF,
        auth_context=_MGR_A,
        session_factory=session_factory,
    )

    # Commit Batch B modifying S1 (06:30 -> 04:00, version 1 -> 2)
    res_b = await _commit_shifts(
        session_factory,
        [
            _make_shift_row(
                driver_name="Avery",
                driver_id="DRV-A1",
                shift_id="SH-LIFE-1",
                shift_date="2026-12-10",
                drive_hm="04:00",
                speed_hm="00:02",
                speed_pct="0.83%",
                tracked_hm="04:00",
            )
        ],
        filename="shifts_b.csv",
    )
    assert res_b.batch_id is not None
    batch_b = res_b.batch_id

    # Prove Batch B visibly shifted Avery's live scorecard score (non-vacuous recovery check)
    post_b_rankings = await compute_live_ranking_snapshots_db(
        None,
        active_drivers,
        as_of_date=_AS_OF,
        auth_context=_MGR_A,
        session_factory=session_factory,
    )
    assert (
        post_b_rankings["Avery"].performance_score
        < post_a_rankings["Avery"].performance_score
    )

    # Step 1: Conflicting reverse(A) MUST fail with BatchReversalConflictError, 0 writes, 0 epoch bump
    epoch_before_conflict = get_samsara_import_cache_epoch()
    hook_calls: list[BatchReversalResult] = []
    statements, listener = _attach_sql_tracer(db_engine)
    try:
        with pytest.raises(BatchReversalConflictError) as conflict_exc:
            await reverse_samsara_import_batch(
                batch_a,
                auth_context=_MGR_A,
                as_of_date=_AS_OF,
                session_factory=session_factory,
                on_reversal_success=hook_calls.append,
            )
        assert conflict_exc.value.plan.recommended_safe_order == (batch_b, batch_a)
        assert conflict_exc.value.plan.blocking_batch_ids == (batch_b,)
        _assert_zero_write_sql(statements)
        assert get_samsara_import_cache_epoch() == epoch_before_conflict
        assert hook_calls == []
    finally:
        _detach_sql_tracer(db_engine, listener)

    # Step 2: Reverse Batch B -> restores S1 to Batch A values, keeps exception FK intact, recovers rankings
    rev_b_res = await reverse_samsara_import_batch(
        batch_b,
        auth_context=_MGR_A,
        as_of_date=_AS_OF,
        session_factory=session_factory,
        on_reversal_success=hook_calls.append,
    )
    assert rev_b_res.reversed is True
    assert rev_b_res.committed is True
    assert rev_b_res.is_already_rolled_back is False
    assert rev_b_res.batch_id == batch_b
    assert rev_b_res.batch_status == ImportBatchStatus.ROLLED_BACK.value
    assert rev_b_res.restored_shift_ids == (s1_id,)
    assert rev_b_res.deleted_shift_ids == ()
    assert rev_b_res.unlinked_exception_count == 0
    assert rev_b_res.ranking_snapshot is not None
    assert rev_b_res.ranking_snapshot.cause == CAUSE_SAMSARA_REVERSAL
    assert rev_b_res.ranking_snapshot.source_import_batch_id == batch_b
    assert rev_b_res.cache_epoch == epoch_before_conflict + 1
    assert get_samsara_import_cache_epoch() == epoch_before_conflict + 1
    assert len(hook_calls) == 1 and hook_calls[0] == rev_b_res

    async with session_factory() as session:
        s1_after_b_undo = (
            (
                await session.execute(
                    select(SamsaraShiftRecordORM).where(
                        SamsaraShiftRecordORM.id == s1_id
                    )
                )
            )
            .scalars()
            .one()
        )
        assert serialize_shift_record_snapshot(s1_after_b_undo) == s1_post_a_snapshot
        assert s1_after_b_undo.version == 1
        assert s1_after_b_undo.last_updated_batch_id == batch_a
        assert s1_after_b_undo.source_import_batch_id == batch_a

        b_orm = await session.get(SamsaraImportBatchORM, batch_b)
        assert b_orm is not None
        assert b_orm.status == ImportBatchStatus.ROLLED_BACK.value
        assert b_orm.rolled_back_by == "fleet.manager@example.com"
        assert b_orm.rolled_back_at is not None
        assert b_orm.version == 2

        exc_s1_row = await session.get(PerformanceExceptionORM, exc_s1.exception_id)
        assert exc_s1_row is not None
        assert exc_s1_row.samsara_shift_record_id == s1_id
        assert exc_s1_row.logical_shift_key == s1_key

    rankings_after_b_undo = await compute_live_ranking_snapshots_db(
        None,
        active_drivers,
        as_of_date=_AS_OF,
        auth_context=_MGR_A,
        session_factory=session_factory,
    )
    for drv_name, post_a_snap in post_a_rankings.items():
        rec_snap = rankings_after_b_undo[drv_name]
        assert rec_snap.final_shift_rank == post_a_snap.final_shift_rank
        assert rec_snap.performance_score == pytest.approx(
            post_a_snap.performance_score
        )

    # Step 3: Reverse Batch A -> deletes S1, S2, D18 shift; preserves ALL non-owned records & schedule
    epoch_before_a_undo = get_samsara_import_cache_epoch()
    rev_a_res = await reverse_samsara_import_batch(
        batch_a,
        auth_context=_MGR_A,
        as_of_date=_AS_OF,
        session_factory=session_factory,
        on_reversal_success=hook_calls.append,
    )
    assert rev_a_res.reversed is True
    assert rev_a_res.committed is True
    assert rev_a_res.is_already_rolled_back is False
    assert rev_a_res.batch_status == ImportBatchStatus.ROLLED_BACK.value
    assert len(rev_a_res.deleted_shift_ids) == 3
    assert set(rev_a_res.deleted_shift_ids) >= {s1_id, s2_id}
    assert rev_a_res.restored_shift_ids == ()
    assert rev_a_res.unlinked_exception_count == 2
    assert rev_a_res.ranking_snapshot is not None
    assert rev_a_res.ranking_snapshot.cause == CAUSE_SAMSARA_REVERSAL
    assert rev_a_res.ranking_snapshot.source_import_batch_id == batch_a
    assert rev_a_res.cache_epoch == epoch_before_a_undo + 1
    assert len(hook_calls) == 2

    async with session_factory() as session:
        # Owned shift rows removed
        remaining_shifts = await session.scalar(
            select(func.count()).select_from(SamsaraShiftRecordORM)
        )
        assert int(remaining_shifts or 0) == 0

        # Performance exceptions preserved with logical_shift_key + notes + flags; FK nulled
        e1 = await session.get(PerformanceExceptionORM, exc_s1.exception_id)
        e2 = await session.get(PerformanceExceptionORM, exc_s2.exception_id)
        assert e1 is not None and e2 is not None
        assert e1.samsara_shift_record_id is None
        assert e1.logical_shift_key == s1_key
        assert e1.notes == "Van alternator warning on S1"
        assert e1.exclude_from_incomplete_rate is True
        assert e2.samsara_shift_record_id is None
        assert e2.logical_shift_key == s2_key
        assert e2.notes == "Heavy fog delay on S2"
        assert e2.exclude_from_incomplete_rate is True

        # Exception audit logs, mappings, archived drivers, coaching, reviews, revisions, snapshots preserved!
        assert (
            int(
                (
                    await session.scalar(
                        select(func.count()).select_from(
                            PerformanceExceptionAuditLogORM
                        )
                    )
                )
                or 0
            )
            == 2
        )
        assert (
            int(
                (
                    await session.scalar(
                        select(func.count()).select_from(SamsaraDriverMappingORM)
                    )
                )
                or 0
            )
            >= 1
        )
        assert (
            int(
                (
                    await session.scalar(
                        select(func.count()).select_from(PerformanceArchivedDriverORM)
                    )
                )
                or 0
            )
            == 1
        )
        assert (
            await session.get(DriverCoachingRecordORM, coaching_dto.coaching_id)
            is not None
        )
        assert (
            await session.get(PerformanceReviewSnapshotORM, attached_review.snapshot_id)
            is not None
        )
        assert (
            int(
                (
                    await session.scalar(
                        select(func.count()).select_from(SamsaraShiftRevisionORM)
                    )
                )
                or 0
            )
            == 4
        )  # 3 inserts in A + 1 update in B
        # Rolled-back batch summaries remain as audit rows in DB (excluded by live views)
        assert (
            int(
                (
                    await session.scalar(
                        select(func.count())
                        .select_from(SamsaraDriverSummaryORM)
                        .where(SamsaraDriverSummaryORM.batch_id == batch_a)
                    )
                )
                or 0
            )
            == 1
        )
        assert (
            int(
                (
                    await session.scalar(
                        select(func.count())
                        .select_from(SamsaraHubSummaryORM)
                        .where(SamsaraHubSummaryORM.batch_id == batch_a)
                    )
                )
                or 0
            )
            == 2
        )
        # Published schedule untouched byte-for-byte
        sched_rows = (
            (await session.execute(select(AssignmentRecordORM))).scalars().all()
        )
        assert len(sched_rows) == 1
        assert sched_rows[0].driver == "Avery"
        assert sched_rows[0].vehicle == "VAN-1"
        meta = await session.get(ActiveScheduleMetadataORM, 1)
        assert meta is not None
        assert meta.grid_lookup_serialized == {"0|VAN-1|Morning": "Avery"}
        assert meta.driver_lookup_serialized == {"Avery": ["0|VAN-1|Morning"]}

    # Verify all 4 snapshots exist (2 imports + 2 reversals)
    all_snaps = await list_ranking_snapshots(
        auth_context=_MGR_A, session_factory=session_factory
    )
    causes = [s.cause for s in all_snaps]
    assert causes.count(CAUSE_SAMSARA_IMPORT) == 2
    assert causes.count(CAUSE_SAMSARA_REVERSAL) == 2

    # Verify performance_service excludes rolled-back Batch A summaries (bridge invalidated!)
    hub_after_undo = await performance_service.load_hub_overview(
        window=_WINDOW,
        as_of_date=_AS_OF,
        auth_context=_MGR_A,
        session_factory=session_factory,
    )
    assert hub_after_undo.total_shifts == 0
    assert hub_after_undo.hub_total_driving_seconds == 0
    assert hub_after_undo.hub_speeding_provenance is SpeedingProvenance.UNAVAILABLE
    avery_card_after_undo = await performance_service.load_driver_scorecard(
        CanonicalDriverIdentity.for_scheduler("Avery"),
        window=_WINDOW,
        as_of_date=_AS_OF,
        auth_context=_MGR_A,
        session_factory=session_factory,
    )
    assert avery_card_after_undo.safety.provenance is SpeedingProvenance.UNAVAILABLE

    # Live rankings recover to pre-A state
    rankings_after_a_undo = await compute_live_ranking_snapshots_db(
        None,
        active_drivers,
        as_of_date=_AS_OF,
        auth_context=_MGR_A,
        session_factory=session_factory,
    )
    for drv_name, pre_snap in pre_a_rankings.items():
        rec_snap = rankings_after_a_undo[drv_name]
        assert rec_snap.final_shift_rank == pre_snap.final_shift_rank
        assert rec_snap.performance_score == pytest.approx(pre_snap.performance_score)

    # Step 4: Idempotent repeat undo A -> reversed=False, is_already_rolled_back=True, 0 writes, 0 snapshots, 0 epoch bump
    epoch_before_repeat = get_samsara_import_cache_epoch()
    snap_count_before_repeat = len(all_snaps)
    statements_rep, listener_rep = _attach_sql_tracer(db_engine)
    try:
        repeat_res = await reverse_samsara_import_batch(
            batch_a,
            auth_context=_MGR_A,
            as_of_date=_AS_OF,
            session_factory=session_factory,
            on_reversal_success=hook_calls.append,
        )
        assert repeat_res.reversed is False
        assert repeat_res.committed is False
        assert repeat_res.is_already_rolled_back is True
        assert repeat_res.ranking_snapshot is None
        assert repeat_res.cache_epoch == epoch_before_repeat
        assert get_samsara_import_cache_epoch() == epoch_before_repeat
        assert len(hook_calls) == 2
        _assert_zero_write_sql(statements_rep)
    finally:
        _detach_sql_tracer(db_engine, listener_rep)

    snaps_after_repeat = await list_ranking_snapshots(
        auth_context=_MGR_A, session_factory=session_factory
    )
    assert len(snaps_after_repeat) == snap_count_before_repeat

    # Step 5: Clean re-import of Batch A's exact bytes succeeds after rollback!
    reimport_res = await _commit_uploads(
        session_factory,
        uploads_a,
        identity_decisions=(),  # saved D18 mapping was preserved through rollback!
    )
    assert reimport_res.committed is True
    assert reimport_res.is_noop_duplicate is False
    assert reimport_res.batch_id is not None
    assert reimport_res.batch_id != batch_a
    assert reimport_res.inserted_shift_count == 3


# ==============================================================================
# 11. ROW 27b — INJECTED MIDWAY & LAST-WRITE FAILURE + INDEPENDENT CONNECTION + RETRY
# ==============================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("trigger_name", "trigger_sql"),
    [
        (
            "trg_abort_shift_delete",
            """
            CREATE TRIGGER trg_abort_shift_delete
            BEFORE DELETE ON samsara_shift_records
            BEGIN
                SELECT RAISE(ABORT, 'injected_midway_delete_failure');
            END;
            """,
        ),
        (
            "trg_abort_snapshot_insert",
            """
            CREATE TRIGGER trg_abort_snapshot_insert
            BEFORE INSERT ON ranking_snapshots
            WHEN NEW.cause = 'samsara_reversal'
            BEGIN
                SELECT RAISE(ABORT, 'injected_last_write_snapshot_failure');
            END;
            """,
        ),
    ],
)
async def test_injected_midway_and_last_write_failure_rolls_back_and_retries_cleanly(
    tmp_path: Path,
    trigger_name: str,
    trigger_sql: str,
) -> None:
    """Midway DELETE abort & last-write snapshot abort roll back atomically on a new connection and retry cleanly."""
    db_path = tmp_path / f"{trigger_name}.db"
    db_url = f"sqlite+aiosqlite:///{db_path.as_posix()}"

    engine = create_async_engine(db_url, future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sf = async_sessionmaker(engine, expire_on_commit=False)

    try:
        await _seed_base_db(sf)
        res_a = await _commit_shifts(
            sf,
            [
                _make_shift_row(driver_name="Avery", shift_id="SH-FAIL-1"),
                _make_shift_row(
                    driver_name="Jordan",
                    driver_id="DRV-J1",
                    shift_id="SH-FAIL-2",
                    shift_date="2026-12-11",
                    on_duty_start="2026-12-11T14:30:00-08:00",
                    departure="2026-12-11T14:40:00-08:00",
                    ret="2026-12-11T21:10:00-08:00",
                    off_duty="2026-12-11T22:04:00-08:00",
                ),
            ],
        )
        assert res_a.batch_id is not None
        batch_a = res_a.batch_id

        async with sf() as session:
            s1 = (
                (
                    await session.execute(
                        select(SamsaraShiftRecordORM).where(
                            SamsaraShiftRecordORM.samsara_shift_id == "SH-FAIL-1"
                        )
                    )
                )
                .scalars()
                .one()
            )
            s1_id, s1_key = int(s1.id), str(s1.natural_shift_key)

        exc_dto = await performance_service.create_performance_exception(
            driver_identity=CanonicalDriverIdentity.for_scheduler("Avery"),
            shift_date=date(2026, 12, 10),
            category=PerformanceExceptionCategory.VEHICLE_FAILURE,
            linked_shift_record_id=s1_id,
            linked_logical_shift_key=s1_key,
            notes="Must stay linked after aborted reversal",
            auth_context=_MGR_A,
            session_factory=sf,
        )

        # Install real SQLite trigger aborting either midway DELETE or final snapshot INSERT
        async with engine.begin() as conn:
            await conn.execute(text(trigger_sql))

        epoch_before = get_samsara_import_cache_epoch()
        hook_calls: list[BatchReversalResult] = []
        with pytest.raises((IntegrityError, OperationalError)):
            await reverse_samsara_import_batch(
                batch_a,
                auth_context=_MGR_A,
                as_of_date=_AS_OF,
                session_factory=sf,
                on_reversal_success=hook_calls.append,
            )

        assert get_samsara_import_cache_epoch() == epoch_before
        assert hook_calls == []

        # Verify on a BRAND-NEW INDEPENDENT SQLite engine/connection that NOTHING changed!
        verify_engine = create_async_engine(db_url, future=True)
        verify_sf = async_sessionmaker(verify_engine, expire_on_commit=False)
        try:
            async with verify_sf() as vs:
                batch_row = await vs.get(SamsaraImportBatchORM, batch_a)
                assert batch_row is not None
                assert batch_row.status == ImportBatchStatus.COMMITTED.value
                assert batch_row.rolled_back_at is None
                assert batch_row.rolled_back_by is None
                assert batch_row.version == 1

                shift_cnt = await vs.scalar(
                    select(func.count()).select_from(SamsaraShiftRecordORM)
                )
                assert int(shift_cnt or 0) == 2

                exc_row = await vs.get(PerformanceExceptionORM, exc_dto.exception_id)
                assert exc_row is not None
                assert exc_row.samsara_shift_record_id == s1_id
                assert exc_row.logical_shift_key == s1_key

                rev_snap_cnt = await vs.scalar(
                    select(func.count())
                    .select_from(RankingSnapshotORM)
                    .where(RankingSnapshotORM.cause == CAUSE_SAMSARA_REVERSAL)
                )
                assert int(rev_snap_cnt or 0) == 0
        finally:
            await verify_engine.dispose()

        # Drop trigger and retry -> MUST succeed cleanly!
        async with engine.begin() as conn:
            await conn.execute(text(f"DROP TRIGGER {trigger_name}"))

        retry_res = await reverse_samsara_import_batch(
            batch_a,
            auth_context=_MGR_A,
            as_of_date=_AS_OF,
            session_factory=sf,
            on_reversal_success=hook_calls.append,
        )
        assert retry_res.reversed is True
        assert retry_res.committed is True
        assert retry_res.batch_status == ImportBatchStatus.ROLLED_BACK.value
        assert len(retry_res.deleted_shift_ids) == 2
        assert retry_res.unlinked_exception_count == 1
        assert retry_res.ranking_snapshot is not None
        assert retry_res.ranking_snapshot.cause == CAUSE_SAMSARA_REVERSAL
        assert get_samsara_import_cache_epoch() == epoch_before + 1
        assert len(hook_calls) == 1

        # Confirm durable success on brand-new independent connection
        verify_engine2 = create_async_engine(db_url, future=True)
        verify_sf2 = async_sessionmaker(verify_engine2, expire_on_commit=False)
        try:
            async with verify_sf2() as vs2:
                batch_row2 = await vs2.get(SamsaraImportBatchORM, batch_a)
                assert batch_row2 is not None
                assert batch_row2.status == ImportBatchStatus.ROLLED_BACK.value
                assert (
                    int(
                        (
                            await vs2.scalar(
                                select(func.count()).select_from(SamsaraShiftRecordORM)
                            )
                        )
                        or 0
                    )
                    == 0
                )
                exc_row2 = await vs2.get(PerformanceExceptionORM, exc_dto.exception_id)
                assert exc_row2 is not None
                assert exc_row2.samsara_shift_record_id is None
                assert exc_row2.logical_shift_key == s1_key
                rev_snap_cnt2 = await vs2.scalar(
                    select(func.count())
                    .select_from(RankingSnapshotORM)
                    .where(RankingSnapshotORM.cause == CAUSE_SAMSARA_REVERSAL)
                )
                assert int(rev_snap_cnt2 or 0) == 1
        finally:
            await verify_engine2.dispose()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_reverse_in_session_never_self_commits_and_honors_caller_rollback(
    tmp_path: Path,
) -> None:
    """`reverse_samsara_import_batch_in_session` flushes only; caller rollback leaves DB untouched."""
    db_path = tmp_path / "caller_rollback.db"
    db_url = f"sqlite+aiosqlite:///{db_path.as_posix()}"

    engine = create_async_engine(db_url, future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sf = async_sessionmaker(engine, expire_on_commit=False)

    try:
        await _seed_base_db(sf)
        res_a = await _commit_shifts(
            sf,
            [_make_shift_row(driver_name="Avery", shift_id="SH-NOCO-1")],
        )
        assert res_a.batch_id is not None
        batch_a = res_a.batch_id
        epoch_before = get_samsara_import_cache_epoch()

        async with sf() as session:
            in_sess_res = await reverse_samsara_import_batch_in_session(
                session,
                batch_a,
                auth_context=_MGR_A,
                as_of_date=_AS_OF,
            )
            assert in_sess_res.reversed is True
            assert in_sess_res.committed is False
            assert in_sess_res.cache_epoch is None
            assert in_sess_res.ranking_snapshot is not None
            await session.rollback()

        assert get_samsara_import_cache_epoch() == epoch_before

        verify_engine = create_async_engine(db_url, future=True)
        verify_sf = async_sessionmaker(verify_engine, expire_on_commit=False)
        try:
            async with verify_sf() as vs:
                batch_row = await vs.get(SamsaraImportBatchORM, batch_a)
                assert batch_row is not None
                assert batch_row.status == ImportBatchStatus.COMMITTED.value
                assert (
                    int(
                        (
                            await vs.scalar(
                                select(func.count()).select_from(SamsaraShiftRecordORM)
                            )
                        )
                        or 0
                    )
                    == 1
                )
                assert (
                    int(
                        (
                            await vs.scalar(
                                select(func.count())
                                .select_from(RankingSnapshotORM)
                                .where(
                                    RankingSnapshotORM.cause == CAUSE_SAMSARA_REVERSAL
                                )
                            )
                        )
                        or 0
                    )
                    == 0
                )
        finally:
            await verify_engine.dispose()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_rem04_displayed_speeding_pct_quantized_for_undo_and_noop_idempotency(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """REM-04 (44.2-H3): 4-decimal displayed_speeding_pct quantizes to Numeric(6, 3) for Undo & re-upload parity."""
    await _seed_base_db(session_factory)
    upload = RawCsvUpload(
        "shifts_4dec.csv",
        _make_csv_bytes(
            _CSV2_HEADERS,
            [
                _make_shift_row(
                    driver_name="Avery",
                    shift_id="SH-4DEC-1",
                    speed_pct="0.4032%",
                )
            ],
        ),
    )
    commit_res = await _commit_uploads(session_factory, [upload])
    assert commit_res.committed is True
    assert commit_res.batch_id is not None

    async with session_factory() as session:
        shift_row = (
            await session.execute(
                select(SamsaraShiftRecordORM).where(
                    SamsaraShiftRecordORM.samsara_shift_id == "SH-4DEC-1"
                )
            )
        ).scalar_one()
        rev_row = (
            await session.execute(
                select(SamsaraShiftRevisionORM).where(
                    SamsaraShiftRevisionORM.batch_id == commit_res.batch_id
                )
            )
        ).scalar_one()

    assert shift_row.displayed_speeding_pct == Decimal("0.403")
    assert rev_row.after_json is not None
    assert rev_row.after_json["displayed_speeding_pct"] == "0.403"

    # Simulate PostgreSQL NUMERIC(6, 3) storage exactness and verify Undo safety has 0 drift
    plan = await evaluate_batch_reversal_safety(
        commit_res.batch_id,
        auth_context=_MGR_A,
        session_factory=session_factory,
    )
    assert plan.can_reverse is True
    assert plan.conflicts == ()

    # Re-uploading exact same CSV 2 file produces GREEN_BLUE UNCHANGED no-op duplicate
    async with session_factory() as session:
        repreview = await build_samsara_import_preview_in_session(
            session,
            [upload],
            selected_window=_WINDOW,
            as_of_date=_AS_OF,
            auth_context=_MGR_A,
        )
    assert repreview.preview.red_count == 0
    assert repreview.preview.yellow_count == 0
    assert repreview.reconciled.proposal.is_noop is True
    assert repreview.reconciled.proposal.shift_match.unchanged_count == 1


@pytest.mark.asyncio
async def test_rem05_reversal_guards_cleared_samsara_shift_id_reused_by_later_batch(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """REM-05 (44.2-H2 Probe 4b): Reversing a batch that cleared SH-100 is blocked when Batch C reused SH-100."""
    from src.samsara_csv import ShiftMatchDecision

    await _seed_base_db(session_factory)

    # Batch A: Insert Avery with samsara_shift_id='SH-100'
    res_a = await _commit_shifts(
        session_factory,
        [_make_shift_row(driver_name="Avery", shift_id="SH-100")],
    )
    assert res_a.committed is True and res_a.batch_id is not None
    batch_a = res_a.batch_id

    async with session_factory() as session:
        alice_row = (
            await session.execute(
                select(SamsaraShiftRecordORM).where(
                    SamsaraShiftRecordORM.samsara_shift_id == "SH-100"
                )
            )
        ).scalar_one()
        alice_lkey = str(alice_row.natural_shift_key)

    # Batch B: Update Avery clearing samsara_shift_id to None via match_existing
    upload_b = RawCsvUpload(
        "shifts_b.csv",
        _make_csv_bytes(
            _CSV2_HEADERS,
            [_make_shift_row(driver_name="Avery", shift_id="")],
        ),
    )
    dec_b = (
        ShiftMatchDecision(
            incoming_row_key="shifts_b.csv:2",
            action="match_existing",
            target_logical_shift_key=alice_lkey,
        ),
    )
    async with session_factory() as session:
        prev_b = await build_samsara_import_preview_in_session(
            session,
            [upload_b],
            shift_match_decisions=dec_b,
            selected_window=_WINDOW,
            as_of_date=_AS_OF,
            auth_context=_MGR_A,
        )
    assert prev_b.preview.red_count == 0
    ack_b = SamsaraImportAcknowledgement(
        reviewed_preview_fingerprint=prev_b.preview.preview_fingerprint,
        explicitly_acknowledged=prev_b.preview.yellow_count > 0,
        acknowledged_yellow_issue_ids=(
            prev_b.preview.yellow_issue_ids if prev_b.preview.yellow_count > 0 else ()
        ),
    )
    res_b = await commit_samsara_import(
        [upload_b],
        acknowledgement=ack_b,
        shift_match_decisions=dec_b,
        selected_window=_WINDOW,
        as_of_date=_AS_OF,
        auth_context=_MGR_A,
        session_factory=session_factory,
    )
    assert res_b.committed is True and res_b.batch_id is not None
    batch_b = res_b.batch_id

    # Batch C: Insert Jordan reusing samsara_shift_id='SH-100'
    res_c = await _commit_shifts(
        session_factory,
        [_make_shift_row(driver_name="Jordan", driver_id="DRV-J1", shift_id="SH-100")],
    )
    assert res_c.committed is True and res_c.batch_id is not None
    batch_c = res_c.batch_id

    # Evaluating Batch B reversal must detect Batch C's reuse of SH-100 and refuse cleanly
    plan_b = await evaluate_batch_reversal_safety(
        batch_b,
        auth_context=_MGR_A,
        session_factory=session_factory,
    )
    assert plan_b.can_reverse is False
    assert plan_b.blocking_batch_ids == (batch_c,)
    assert plan_b.recommended_safe_order == (batch_c, batch_b)
    assert len(plan_b.conflicts) == 1
    assert plan_b.conflicts[0].blocking_batch_id == batch_c

    # Reversing in recommended order (Batch C then Batch B) succeeds cleanly!
    rev_c = await reverse_samsara_import_batch(
        batch_c, auth_context=_MGR_A, as_of_date=_AS_OF, session_factory=session_factory
    )
    assert rev_c.reversed is True

    rev_b = await reverse_samsara_import_batch(
        batch_b, auth_context=_MGR_A, as_of_date=_AS_OF, session_factory=session_factory
    )
    assert rev_b.reversed is True
    async with session_factory() as session:
        restored = (
            await session.execute(
                select(SamsaraShiftRecordORM).where(
                    SamsaraShiftRecordORM.natural_shift_key == alice_lkey
                )
            )
        ).scalar_one()
        assert restored.samsara_shift_id == "SH-100"
        assert restored.last_updated_batch_id == batch_a


# ==============================================================================
# REM-05 (High #4) — FULL REUSED-SID HOLDER CHAIN IN `recommended_safe_order`
# ==============================================================================


async def _commit_shifts_with_decisions(
    session_factory: async_sessionmaker[AsyncSession],
    rows: list[list[str]],
    *,
    filename: str,
    decisions: tuple[Any, ...] = (),
) -> int:
    """Pre-reviews and commits a CSV 2 upload with explicit `ShiftMatchDecision`s."""
    upload = RawCsvUpload(filename, _make_csv_bytes(_CSV2_HEADERS, rows))
    async with session_factory() as session:
        prev = await build_samsara_import_preview_in_session(
            session,
            [upload],
            shift_match_decisions=decisions,
            selected_window=_WINDOW,
            as_of_date=_AS_OF,
            auth_context=_MGR_A,
        )
    assert prev.preview.red_count == 0, f"Unexpected RED: {prev.preview.issues}"
    ack = SamsaraImportAcknowledgement(
        reviewed_preview_fingerprint=prev.preview.preview_fingerprint,
        explicitly_acknowledged=prev.preview.yellow_count > 0,
        acknowledged_yellow_issue_ids=prev.preview.yellow_issue_ids,
    )
    res = await commit_samsara_import(
        [upload],
        acknowledgement=ack,
        shift_match_decisions=decisions,
        selected_window=_WINDOW,
        as_of_date=_AS_OF,
        auth_context=_MGR_A,
        session_factory=session_factory,
    )
    assert res.committed is True and res.batch_id is not None
    return res.batch_id


async def _load_shift_by_sid(
    session_factory: async_sessionmaker[AsyncSession], sid: str
) -> SamsaraShiftRecordORM:
    async with session_factory() as session:
        return (
            await session.execute(
                select(SamsaraShiftRecordORM).where(
                    SamsaraShiftRecordORM.samsara_shift_id == sid
                )
            )
        ).scalar_one()


async def _commit_rem05_a_and_b(
    session_factory: async_sessionmaker[AsyncSession],
) -> tuple[int, int, str]:
    """Batch A inserts Avery with SH-100; Batch B clears Avery's SH-100 (match_existing)."""
    from src.samsara_csv import ShiftMatchDecision

    batch_a = await _commit_shifts_with_decisions(
        session_factory,
        [_make_shift_row(driver_name="Avery", shift_id="SH-100")],
        filename="shifts_a.csv",
    )
    avery_lkey = str(
        (await _load_shift_by_sid(session_factory, "SH-100")).natural_shift_key
    )
    batch_b = await _commit_shifts_with_decisions(
        session_factory,
        [_make_shift_row(driver_name="Avery", shift_id="")],
        filename="shifts_b.csv",
        decisions=(
            ShiftMatchDecision(
                incoming_row_key="shifts_b.csv:2",
                action="match_existing",
                target_logical_shift_key=avery_lkey,
            ),
        ),
    )
    return batch_a, batch_b, avery_lkey


async def _execute_safe_order_and_assert_avery_restored(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    safe_order: tuple[int, ...],
    batch_a: int,
    avery_lkey: str,
) -> None:
    """Executes `reverse_samsara_import_batch` in `safe_order`; every step MUST succeed."""
    for b_id in safe_order:
        rev = await reverse_samsara_import_batch(
            b_id,
            auth_context=_MGR_A,
            as_of_date=_AS_OF,
            session_factory=session_factory,
        )
        assert rev.reversed is True, f"Reversal of batch {b_id} did not succeed"
        assert rev.committed is True

    async with session_factory() as session:
        restored = (
            await session.execute(
                select(SamsaraShiftRecordORM).where(
                    SamsaraShiftRecordORM.natural_shift_key == avery_lkey
                )
            )
        ).scalar_one()
        assert restored.samsara_shift_id == "SH-100"
        assert restored.last_updated_batch_id == batch_a
        holders = (
            (
                await session.execute(
                    select(SamsaraShiftRecordORM).where(
                        SamsaraShiftRecordORM.samsara_shift_id == "SH-100"
                    )
                )
            )
            .scalars()
            .all()
        )
        assert [str(h.natural_shift_key) for h in holders] == [avery_lkey]
        statuses = {
            int(row.id): str(row.status)
            for row in (
                (
                    await session.execute(
                        select(SamsaraImportBatchORM).where(
                            SamsaraImportBatchORM.id.in_(safe_order)
                        )
                    )
                )
                .scalars()
                .all()
            )
        }
    assert statuses == dict.fromkeys(safe_order, ImportBatchStatus.ROLLED_BACK.value)


@pytest.mark.asyncio
async def test_rem05_safe_order_includes_batch_that_introduced_reused_sid_before_later_update(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A(insert SH-100) -> B(clear) -> C(insert Jordan SH-100) -> D(update Jordan keeping SH-100).

    Reversing B requires reversing BOTH D and C first: safe order `(D, C, B)`.
    """
    await _seed_base_db(session_factory)
    batch_a, batch_b, avery_lkey = await _commit_rem05_a_and_b(session_factory)

    batch_c = await _commit_shifts_with_decisions(
        session_factory,
        [_make_shift_row(driver_name="Jordan", driver_id="DRV-J1", shift_id="SH-100")],
        filename="shifts_c.csv",
    )
    batch_d = await _commit_shifts_with_decisions(
        session_factory,
        [
            _make_shift_row(
                driver_name="Jordan",
                driver_id="DRV-J1",
                shift_id="SH-100",
                drive_hm="05:45",
                tracked_hm="05:45",
                speed_pct="0.58%",
                target_met="No",
            )
        ],
        filename="shifts_d.csv",
    )
    jordan_row = await _load_shift_by_sid(session_factory, "SH-100")
    assert int(jordan_row.last_updated_batch_id) == batch_d
    assert int(jordan_row.source_import_batch_id) == batch_c

    plan_b = await evaluate_batch_reversal_safety(
        batch_b, auth_context=_MGR_A, session_factory=session_factory
    )
    assert plan_b.can_reverse is False
    assert batch_a not in plan_b.blocking_batch_ids
    assert plan_b.blocking_batch_ids == (batch_d, batch_c)
    assert plan_b.recommended_safe_order == (batch_d, batch_c, batch_b)
    assert len(plan_b.conflicts) == 1
    assert plan_b.conflicts[0].blocking_batch_id == batch_d

    # Intermediate batch C alone is NOT reversible until D is reversed.
    plan_c = await evaluate_batch_reversal_safety(
        batch_c, auth_context=_MGR_A, session_factory=session_factory
    )
    assert plan_c.can_reverse is False
    assert plan_c.recommended_safe_order == (batch_d, batch_c)

    await _execute_safe_order_and_assert_avery_restored(
        session_factory,
        safe_order=plan_b.recommended_safe_order,
        batch_a=batch_a,
        avery_lkey=avery_lkey,
    )


@pytest.mark.asyncio
async def test_rem05_safe_order_five_batch_chain_with_downstream_update_on_other_shift(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """D also inserts Avery's SH-200 shift that E later updates -> safe order `(E, D, C, B)`."""
    await _seed_base_db(session_factory)
    batch_a, batch_b, avery_lkey = await _commit_rem05_a_and_b(session_factory)

    batch_c = await _commit_shifts_with_decisions(
        session_factory,
        [_make_shift_row(driver_name="Jordan", driver_id="DRV-J1", shift_id="SH-100")],
        filename="shifts_c.csv",
    )
    avery_sh200_kwargs: dict[str, str] = {
        "driver_name": "Avery",
        "shift_id": "SH-200",
        "shift_date": "2026-12-11",
        "on_duty_start": "2026-12-11T06:00:00-08:00",
        "departure": "2026-12-11T06:10:00-08:00",
        "ret": "2026-12-11T12:40:00-08:00",
        "off_duty": "2026-12-11T13:34:00-08:00",
    }
    batch_d = await _commit_shifts_with_decisions(
        session_factory,
        [
            _make_shift_row(
                driver_name="Jordan",
                driver_id="DRV-J1",
                shift_id="SH-100",
                drive_hm="05:45",
                tracked_hm="05:45",
                speed_pct="0.58%",
                target_met="No",
            ),
            _make_shift_row(**avery_sh200_kwargs),
        ],
        filename="shifts_d.csv",
    )
    batch_e = await _commit_shifts_with_decisions(
        session_factory,
        [
            _make_shift_row(
                **avery_sh200_kwargs,
                drive_hm="05:45",
                tracked_hm="05:45",
                speed_pct="0.58%",
                target_met="No",
            )
        ],
        filename="shifts_e.csv",
    )
    sh200_row = await _load_shift_by_sid(session_factory, "SH-200")
    assert int(sh200_row.source_import_batch_id) == batch_d
    assert int(sh200_row.last_updated_batch_id) == batch_e

    plan_b = await evaluate_batch_reversal_safety(
        batch_b, auth_context=_MGR_A, session_factory=session_factory
    )
    assert plan_b.can_reverse is False
    assert batch_a not in plan_b.recommended_safe_order
    assert plan_b.blocking_batch_ids == (batch_e, batch_d, batch_c)
    assert plan_b.recommended_safe_order == (batch_e, batch_d, batch_c, batch_b)

    await _execute_safe_order_and_assert_avery_restored(
        session_factory,
        safe_order=plan_b.recommended_safe_order,
        batch_a=batch_a,
        avery_lkey=avery_lkey,
    )
    async with session_factory() as session:
        remaining_sh200 = (
            (
                await session.execute(
                    select(SamsaraShiftRecordORM).where(
                        SamsaraShiftRecordORM.samsara_shift_id == "SH-200"
                    )
                )
            )
            .scalars()
            .all()
        )
    assert remaining_sh200 == []


@pytest.mark.asyncio
async def test_rem05_safe_order_stops_at_update_that_attached_sid_to_older_shift(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """C attaches SH-100 via `update` onto Jordan's ID-less shift created by A0.

    The chain walk MUST stop at C (`before_json["samsara_shift_id"] != "SH-100"`), so
    A0 is NEVER dragged into the blocker chain: safe order `(D, C, B)`.
    """
    from src.samsara_csv import ShiftMatchDecision

    await _seed_base_db(session_factory)
    jordan_dec12_kwargs: dict[str, str] = {
        "driver_name": "Jordan",
        "driver_id": "DRV-J1",
        "shift_date": "2026-12-12",
        "on_duty_start": "2026-12-12T06:00:00-08:00",
        "departure": "2026-12-12T06:10:00-08:00",
        "ret": "2026-12-12T12:40:00-08:00",
        "off_duty": "2026-12-12T13:34:00-08:00",
    }
    batch_a0 = await _commit_shifts_with_decisions(
        session_factory,
        [_make_shift_row(**jordan_dec12_kwargs, shift_id="")],
        filename="shifts_a0.csv",
    )
    async with session_factory() as session:
        jordan_a0_row = (
            await session.execute(
                select(SamsaraShiftRecordORM).where(
                    SamsaraShiftRecordORM.source_import_batch_id == batch_a0
                )
            )
        ).scalar_one()
        jordan_lkey = str(jordan_a0_row.natural_shift_key)
        assert jordan_a0_row.samsara_shift_id is None

    batch_a, batch_b, avery_lkey = await _commit_rem05_a_and_b(session_factory)

    batch_c = await _commit_shifts_with_decisions(
        session_factory,
        [_make_shift_row(**jordan_dec12_kwargs, shift_id="SH-100")],
        filename="shifts_c.csv",
        decisions=(
            ShiftMatchDecision(
                incoming_row_key="shifts_c.csv:2",
                action="match_existing",
                target_logical_shift_key=jordan_lkey,
            ),
        ),
    )
    batch_d = await _commit_shifts_with_decisions(
        session_factory,
        [
            _make_shift_row(
                **jordan_dec12_kwargs,
                shift_id="SH-100",
                drive_hm="05:45",
                tracked_hm="05:45",
                speed_pct="0.58%",
                target_met="No",
            )
        ],
        filename="shifts_d.csv",
    )
    jordan_row = await _load_shift_by_sid(session_factory, "SH-100")
    assert str(jordan_row.natural_shift_key) == jordan_lkey
    assert int(jordan_row.source_import_batch_id) == batch_a0
    assert int(jordan_row.last_updated_batch_id) == batch_d

    plan_b = await evaluate_batch_reversal_safety(
        batch_b, auth_context=_MGR_A, session_factory=session_factory
    )
    assert plan_b.can_reverse is False
    assert batch_a0 not in plan_b.blocking_batch_ids
    assert batch_a0 not in plan_b.recommended_safe_order
    assert plan_b.blocking_batch_ids == (batch_d, batch_c)
    assert plan_b.recommended_safe_order == (batch_d, batch_c, batch_b)

    await _execute_safe_order_and_assert_avery_restored(
        session_factory,
        safe_order=plan_b.recommended_safe_order,
        batch_a=batch_a,
        avery_lkey=avery_lkey,
    )
    # Jordan's A0 shift survives intact (ID-less, owned by A0) after reversing D & C.
    async with session_factory() as session:
        jordan_after = (
            await session.execute(
                select(SamsaraShiftRecordORM).where(
                    SamsaraShiftRecordORM.natural_shift_key == jordan_lkey
                )
            )
        ).scalar_one()
        a0_status = (
            await session.execute(
                select(SamsaraImportBatchORM.status).where(
                    SamsaraImportBatchORM.id == batch_a0
                )
            )
        ).scalar_one()
    assert jordan_after.samsara_shift_id is None
    assert int(jordan_after.last_updated_batch_id) == batch_a0
    assert str(a0_status) == ImportBatchStatus.COMMITTED.value


def test_rem05_sid_holder_introduction_chain_handles_missing_before_json_safely() -> (
    None
):
    """Pure chain-walk unit: insert/None/non-mapping/blank before-images stop safely."""
    chain_fn = samsara_reversal._sid_holder_introduction_chain
    ts = datetime(2026, 12, 20, tzinfo=UTC)

    # D(update keeps SH-100) -> C(update, before_json=None) -> A0(insert) => stops at C.
    revs: list[tuple[int, datetime | None, int, str, object]] = [
        (40, ts, 3, "update", {"samsara_shift_id": "SH-100"}),
        (30, ts, 2, "update", None),
        (10, ts, 1, "insert", None),
    ]
    assert chain_fn(
        revs, holder_sid="SH-100", holder_version=3, target_batch_id=20
    ) == [
        (40, ts),
        (30, ts),
    ]

    # Non-mapping / blank / whitespace before-image SIDs are treated as "different".
    bad_befores: tuple[object, ...] = ("SH-100", [], {"samsara_shift_id": "  "}, {})
    for bad_before in bad_befores:
        revs_bad: list[tuple[int, datetime | None, int, str, object]] = [
            (40, ts, 2, "update", bad_before),
            (10, ts, 1, "insert", None),
        ]
        assert chain_fn(
            revs_bad, holder_sid="SH-100", holder_version=2, target_batch_id=20
        ) == [(40, ts)]

    # Whitespace-padded matching SID continues to the introducing insert.
    revs_pad: list[tuple[int, datetime | None, int, str, object]] = [
        (40, ts, 2, "update", {"samsara_shift_id": " SH-100 "}),
        (30, ts, 1, "insert", None),
    ]
    assert chain_fn(
        revs_pad, holder_sid="SH-100", holder_version=2, target_batch_id=20
    ) == [(40, ts), (30, ts)]

    # Revisions above the live holder version are ignored; the target batch halts the walk.
    revs_target: list[tuple[int, datetime | None, int, str, object]] = [
        (50, ts, 4, "update", {"samsara_shift_id": "SH-100"}),
        (40, ts, 3, "update", {"samsara_shift_id": "SH-100"}),
        (20, ts, 2, "update", {"samsara_shift_id": "SH-100"}),
        (10, ts, 1, "insert", None),
    ]
    assert chain_fn(
        revs_target, holder_sid="SH-100", holder_version=3, target_batch_id=20
    ) == [(40, ts)]
    assert chain_fn((), holder_sid="SH-100", holder_version=1, target_batch_id=20) == []


@pytest.mark.asyncio
async def test_rem05_bfs_expands_from_intermediate_holder_batch_c_and_transitive_sid_chain(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Proves two multi-hop dependency invariants:
    1. Forward BFS expands from EVERY batch in the reused-SID holder chain (including C,
       not just `last_updated_batch_id` D), so a batch E modifying another shift touched
       by C is included before C.
    2. When an intermediate batch C in the BFS wave ALSO cleared another `samsara_shift_id`
       (SH-200) later reused by D, BFS resolves D's holder chain before C so executing
       `recommended_safe_order` succeeds end-to-end.
    """
    from src.samsara_csv import ShiftMatchDecision

    await _seed_base_db(session_factory)
    async with session_factory() as session:
        session.add_all(
            [
                DriverProfileORM(
                    name="Blake", shift_type="Morning", status="Active", roster_order=2
                ),
                DriverProfileORM(
                    name="Casey",
                    shift_type="Afternoon",
                    status="Active",
                    roster_order=3,
                ),
            ]
        )
        await session.commit()

    def _drow(
        driver_name: str,
        driver_id: str,
        shift_id: str,
        shift_date: str,
        *,
        drive_hm: str = "06:30",
        tracked_hm: str = "06:30",
        speed_pct: str = "0.51%",
        target_met: str = "Yes",
    ) -> list[str]:
        return _make_shift_row(
            driver_name=driver_name,
            driver_id=driver_id,
            shift_id=shift_id,
            shift_date=shift_date,
            on_duty_start=f"{shift_date}T06:00:00-08:00",
            departure=f"{shift_date}T06:10:00-08:00",
            ret=f"{shift_date}T12:40:00-08:00",
            off_duty=f"{shift_date}T13:34:00-08:00",
            drive_hm=drive_hm,
            tracked_hm=tracked_hm,
            speed_pct=speed_pct,
            target_met=target_met,
        )

    # A inserts Avery(SH-100) and Blake(SH-200).
    batch_a = await _commit_shifts_with_decisions(
        session_factory,
        [
            _drow("Avery", "DRV-A1", "SH-100", "2026-12-10"),
            _drow("Blake", "DRV-B1", "SH-200", "2026-12-11"),
        ],
        filename="shifts_a.csv",
    )
    avery_lkey = str(
        (await _load_shift_by_sid(session_factory, "SH-100")).natural_shift_key
    )
    blake_lkey = str(
        (await _load_shift_by_sid(session_factory, "SH-200")).natural_shift_key
    )
    # B clears Avery's SH-100.
    batch_b = await _commit_shifts_with_decisions(
        session_factory,
        [_drow("Avery", "DRV-A1", "", "2026-12-10")],
        filename="shifts_b.csv",
        decisions=(ShiftMatchDecision("shifts_b.csv:2", "match_existing", avery_lkey),),
    )
    # C inserts Jordan(SH-100) AND clears Blake's SH-200.
    batch_c = await _commit_shifts_with_decisions(
        session_factory,
        [
            _drow("Jordan", "DRV-J1", "SH-100", "2026-12-12"),
            _drow("Blake", "DRV-B1", "", "2026-12-11"),
        ],
        filename="shifts_c.csv",
        decisions=(ShiftMatchDecision("shifts_c.csv:3", "match_existing", blake_lkey),),
    )
    # D updates Jordan(SH-100) drive time; E inserts Casey(SH-200); F updates Casey(SH-200).
    batch_d = await _commit_shifts_with_decisions(
        session_factory,
        [
            _drow(
                "Jordan",
                "DRV-J1",
                "SH-100",
                "2026-12-12",
                drive_hm="05:45",
                tracked_hm="05:45",
                speed_pct="0.58%",
                target_met="No",
            )
        ],
        filename="shifts_d.csv",
    )
    batch_e = await _commit_shifts_with_decisions(
        session_factory,
        [_drow("Casey", "DRV-C1", "SH-200", "2026-12-13")],
        filename="shifts_e.csv",
    )
    batch_f = await _commit_shifts_with_decisions(
        session_factory,
        [
            _drow(
                "Casey",
                "DRV-C1",
                "SH-200",
                "2026-12-13",
                drive_hm="05:40",
                tracked_hm="05:40",
                speed_pct="0.59%",
                target_met="No",
            )
        ],
        filename="shifts_f.csv",
    )

    plan_b = await evaluate_batch_reversal_safety(
        batch_b, auth_context=_MGR_A, session_factory=session_factory
    )
    assert plan_b.can_reverse is False
    assert set(plan_b.blocking_batch_ids) == {batch_f, batch_e, batch_d, batch_c}
    order = plan_b.recommended_safe_order
    assert order[-2:] == (batch_c, batch_b)
    assert order.index(batch_f) < order.index(batch_e) < order.index(batch_c)
    assert order.index(batch_d) < order.index(batch_c)

    await _execute_safe_order_and_assert_avery_restored(
        session_factory,
        safe_order=order,
        batch_a=batch_a,
        avery_lkey=avery_lkey,
    )
    blake_restored = await _load_shift_by_sid(session_factory, "SH-200")
    assert str(blake_restored.natural_shift_key) == blake_lkey
    assert int(blake_restored.last_updated_batch_id) == batch_a


@pytest.mark.asyncio
async def test_rem05_same_shift_version_mismatch_and_reused_sid_includes_full_chain(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """When batch B clears Avery's SH-100, C->D reuse SH-100 on Jordan, AND E later updates
    Avery's drive time (keeping SID=None), `evaluate_batch_reversal_safety(B)` must include
    ALL of E, D, and C so executing `recommended_safe_order` succeeds cleanly."""
    from src.samsara_csv import ShiftMatchDecision

    await _seed_base_db(session_factory)
    batch_a, batch_b, avery_lkey = await _commit_rem05_a_and_b(session_factory)

    batch_c = await _commit_shifts_with_decisions(
        session_factory,
        [
            _make_shift_row(
                driver_name="Jordan",
                driver_id="DRV-J1",
                shift_date="2026-12-12",
                on_duty_start="2026-12-12T06:00:00-08:00",
                departure="2026-12-12T06:10:00-08:00",
                ret="2026-12-12T12:40:00-08:00",
                off_duty="2026-12-12T13:34:00-08:00",
                shift_id="SH-100",
            )
        ],
        filename="shifts_c.csv",
    )
    batch_d = await _commit_shifts_with_decisions(
        session_factory,
        [
            _make_shift_row(
                driver_name="Jordan",
                driver_id="DRV-J1",
                shift_date="2026-12-12",
                on_duty_start="2026-12-12T06:00:00-08:00",
                departure="2026-12-12T06:10:00-08:00",
                ret="2026-12-12T12:40:00-08:00",
                off_duty="2026-12-12T13:34:00-08:00",
                shift_id="SH-100",
                drive_hm="05:45",
                tracked_hm="05:45",
                speed_pct="0.58%",
                target_met="No",
            )
        ],
        filename="shifts_d.csv",
    )
    batch_e = await _commit_shifts_with_decisions(
        session_factory,
        [
            _make_shift_row(
                driver_name="Avery",
                driver_id="DRV-A1",
                shift_date="2026-12-10",
                shift_id="",
                drive_hm="05:40",
                tracked_hm="05:40",
                speed_pct="0.59%",
                target_met="No",
            )
        ],
        filename="shifts_e.csv",
        decisions=(ShiftMatchDecision("shifts_e.csv:2", "match_existing", avery_lkey),),
    )

    plan_b = await evaluate_batch_reversal_safety(
        batch_b, auth_context=_MGR_A, session_factory=session_factory
    )
    assert plan_b.can_reverse is False
    assert set(plan_b.blocking_batch_ids) == {batch_e, batch_d, batch_c}
    order = plan_b.recommended_safe_order
    assert order[-1] == batch_b
    assert order.index(batch_d) < order.index(batch_c)

    await _execute_safe_order_and_assert_avery_restored(
        session_factory,
        safe_order=order,
        batch_a=batch_a,
        avery_lkey=avery_lkey,
    )
