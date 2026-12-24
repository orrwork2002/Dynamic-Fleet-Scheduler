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
from sqlalchemy import delete, event, select, update
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from src import samsara_reversal
from src.auth import SESSION_MANAGER_EMAIL_KEY, AuthContext, AuthorizationError
from src.database import (
    Base,
    DriverProfileORM,
    RankingPolicyConfigORM,
    SamsaraImportBatchORM,
    SamsaraShiftRecordORM,
    SamsaraShiftRevisionORM,
    SystemConstraintParamsORM,
)
from src.performance_models import DateWindow
from src.samsara_csv import RawCsvUpload
from src.samsara_import_service import (
    SamsaraImportAcknowledgement,
    SamsaraImportCommitResult,
    commit_samsara_import,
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
    ReversalConflictItem,
    evaluate_batch_reversal_safety,
    evaluate_batch_reversal_safety_in_session,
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


def test_samsara_reversal_27a_exposes_only_read_only_surface() -> None:
    """Verifies Row 27a exposes no batch-reversal mutation entry points yet."""
    public_names = set(samsara_reversal.__all__)
    expected_public = {
        "BatchReversalConflictError",
        "BatchReversalError",
        "BatchReversalNotFoundError",
        "BatchReversalPlan",
        "ReversalConflictItem",
        "evaluate_batch_reversal_safety",
        "evaluate_batch_reversal_safety_in_session",
    }
    assert public_names == expected_public
    for attr in dir(samsara_reversal):
        low = attr.lower()
        assert not low.startswith(("reverse_", "rollback_", "execute_reversal")), (
            f"Unexpected mutation entrypoint in Row 27a: {attr}"
        )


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
