"""Async SQLite integration & unit tests for read-only Samsara import proposals (Row 25a).

Exercises `src/samsara_import_store.py` and `src/samsara_preview.py` against real async
SQLite tables and the unchanged 104-shift kit fixtures (`tests/fixtures/scorecards/`),
with zero mocked local `src/` collaborators:
- Fail-closed `AuthorizationError` BEFORE ANY SQL (`None` + ambient manager, unauth,
  Driver without PIN, Driver with PIN).
- Zero DB write SQL (`INSERT`/`UPDATE`/`DELETE`/`REPLACE`) and zero default seeding
  across every proposal scenario.
- Full 3-file kit fixture (104 Dec 9-22 shifts, D01-D17 mapped, D18 archived, 20 zero-shift
  rows defaulted to SKIP, `DROP_ORIGIN_CANARY` & `DROP_DESTINATION_CANARY` absent).
- Shift-only CSV 2 uploads and summary-only uploads (never fabricate shift rows).
- Ambiguous identities, saved mappings, inactive driver non-promotion, explicit
  `IdentityDecision` (`MAP`, `ARCHIVE`, `SKIP`) and `ShiftMatchDecision` overrides.
- Renamed / shuffled re-uploads matched strictly by content SHA-256 and headers.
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
from typing import Any

import pytest
import pytest_asyncio
import streamlit as st
from sqlalchemy import event, func, select, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from src import performance_store
from src.auth import SESSION_MANAGER_EMAIL_KEY, AuthContext, AuthorizationError
from src.database import (
    ActiveScheduleMetadataORM,
    AssignmentRecordORM,
    Base,
    CallOutRecordORM,
    CycleDateConfigORM,
    DriverCoachingRecordORM,
    DriverProfileORM,
    PerformanceArchivedDriverORM,
    PerformanceExceptionORM,
    RankingMetricDefinitionORM,
    RankingPolicyConfigORM,
    RankingSnapshotORM,
    SamsaraDriverMappingORM,
    SamsaraImportBatchORM,
    SamsaraShiftRecordORM,
    SwapRequest,
    TardinessRecordORM,
    VehicleSpecORM,
)
from src.performance_engine import format_seconds_hm, round_half_up_pct
from src.performance_models import (
    CanonicalDriverIdentity,
    CsvFileKind,
    DateWindow,
    DriverIdentityKind,
    IdentityDecision,
    IdentityResolutionAction,
    ImportPreviewResult,
    MetricSkipReason,
    PreviewSeverity,
    ShiftDiffOperation,
    SpeedingProvenance,
    SummaryValidationResult,
)
from src.ranking_engine import SCORECARD_METRIC_POOLED_SPEEDING
from src.samsara_csv import (
    CsvImportLimits,
    RawCsvUpload,
    ShiftMatchDecision,
    compute_batch_source_digest,
    compute_file_sha256,
    compute_natural_shift_key,
)
from src.samsara_import_store import (
    ImportReferenceState,
    load_import_reference_state,
    load_import_reference_state_in_session,
)
from src.samsara_preview import (
    SAMSARA_PREVIEW_RULE_VERSION,
    ImportProposal,
    ReconciledImportProposal,
    SamsaraImportPreviewBundle,
    build_samsara_import_preview,
    build_samsara_import_preview_in_session,
    reconcile_import_proposal,
    resolve_and_reconcile_import_proposal,
    resolve_and_reconcile_import_proposal_in_session,
    resolve_import_proposal,
    resolve_import_proposal_in_session,
)
from tests.conftest import AttrDict

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURE_DIR = REPO_ROOT / "tests" / "fixtures" / "scorecards"
DRIVERS_CSV = FIXTURE_DIR / "drivers.csv"
SHIFTS_CSV = FIXTURE_DIR / "shifts.csv"
HUB_CSV = FIXTURE_DIR / "hub.csv"
EXPECTED_JSON = FIXTURE_DIR / "expected.json"

FIXTURE_WINDOW = DateWindow(start_date=date(2026, 12, 9), end_date=date(2026, 12, 22))
ACTIVE_FIXTURE_NAMES: tuple[str, ...] = tuple(
    f"Fixture Driver {i:02d}" for i in range(1, 18)
)
CANARY_TOKENS: tuple[str, ...] = ("DROP_ORIGIN_CANARY", "DROP_DESTINATION_CANARY")

_MGR = AuthContext.manager("fleet.manager@example.com")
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


def _load_fixture_uploads() -> tuple[RawCsvUpload, RawCsvUpload, RawCsvUpload]:
    return (
        RawCsvUpload("drivers.csv", DRIVERS_CSV.read_bytes()),
        RawCsvUpload("shifts.csv", SHIFTS_CSV.read_bytes()),
        RawCsvUpload("hub.csv", HUB_CSV.read_bytes()),
    )


def _walk_strings(obj: Any, *, _seen: set[int] | None = None) -> list[str]:
    """Recursively collects all string values from nested dataclasses, mappings, and collections."""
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
        ("samsara_import_batches", SamsaraImportBatchORM),
        ("ranking_snapshots", RankingSnapshotORM),
        ("ranking_policy_configs", RankingPolicyConfigORM),
        ("ranking_metric_definitions", RankingMetricDefinitionORM),
    )
    counts: dict[str, int] = {}
    for label, orm_cls in models:
        cnt = await session.scalar(select(func.count()).select_from(orm_cls))
        counts[label] = int(cnt or 0)
    return counts


async def _seed_fixture_roster(
    session: AsyncSession,
    *,
    include_inactive: bool = False,
    seed_archived_d18: bool = False,
) -> int | None:
    for idx, name in enumerate(ACTIVE_FIXTURE_NAMES):
        session.add(
            DriverProfileORM(
                name=name,
                shift_type="Morning" if idx % 2 == 0 else "Afternoon",
                status="Active",
                roster_order=idx,
            )
        )
    if include_inactive:
        session.add(
            DriverProfileORM(
                name="Inactive Roster Driver",
                shift_type="Morning",
                status="Inactive",
                roster_order=99,
            )
        )
    archived_id: int | None = None
    if seed_archived_d18:
        arch = PerformanceArchivedDriverORM(
            display_label="Fixture Driver 18",
            normalized_label="fixture driver 18",
            samsara_driver_id="D18",
            created_by="fleet.manager@example.com",
        )
        session.add(arch)
        await session.flush()
        archived_id = int(arch.id)
    await session.flush()
    return archived_id


@pytest_asyncio.fixture
async def db_engine() -> AsyncGenerator[AsyncEngine, None]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with engine.begin() as conn:
        await conn.execute(text("PRAGMA foreign_keys=ON"))
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def session_factory(
    db_engine: AsyncEngine,
) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(db_engine, expire_on_commit=False)


def _attach_sql_recorder(
    engine: AsyncEngine,
) -> tuple[list[str], Any]:
    statements: list[str] = []

    def _before_cursor_execute(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: Any,
    ) -> None:
        statements.append(statement.strip())

    event.listen(engine.sync_engine, "before_cursor_execute", _before_cursor_execute)
    return statements, _before_cursor_execute


def _assert_no_write_sql(statements: list[str]) -> None:
    write_stmts = [
        s for s in statements if s.lstrip().upper().startswith(_WRITE_SQL_PREFIXES)
    ]
    assert not write_stmts, f"Unexpected write SQL during read-only op: {write_stmts}"


# ==============================================================================
# 1. MODULE BOUNDARY & STATIC HYGIENE
# ==============================================================================


def test_modules_have_no_streamlit_or_disallowed_imports() -> None:
    for rel_path in ("src/samsara_import_store.py", "src/samsara_preview.py"):
        tree = ast.parse((REPO_ROOT / rel_path).read_text(encoding="utf-8"))
        imported_modules: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported_modules.add(alias.name.split(".")[0])
                    imported_modules.add(alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_modules.add(node.module.split(".")[0])
                imported_modules.add(node.module)
        assert "streamlit" not in imported_modules, (
            f"{rel_path} must not import streamlit"
        )
        assert "src.ui" not in imported_modules
        assert "src.performance_service" not in imported_modules
        if rel_path == "src/samsara_import_store.py":
            assert "src.ranking_store" not in imported_modules


# ==============================================================================
# 2. FAIL-CLOSED RBAC BEFORE ANY SQL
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
            driver_name="Fixture Driver 01",
            driver_pin_verified=True,
            driver_pin_version=1,
        ),
    ],
)
async def test_fail_closed_rbac_before_any_sql(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    bad_auth: AuthContext | None,
) -> None:
    # Seed ambient manager in st.session_state to prove None NEVER falls back to UI state.
    fake_state = AttrDict({SESSION_MANAGER_EMAIL_KEY: "fleet.manager@example.com"})
    monkeypatch.setattr(st, "session_state", fake_state, raising=False)

    _, shifts_up, _ = _load_fixture_uploads()
    statements, listener = _attach_sql_recorder(db_engine)
    try:
        async with session_factory() as session:
            statements.clear()
            with pytest.raises(AuthorizationError):
                await load_import_reference_state_in_session(
                    session, auth_context=bad_auth
                )
            assert statements == [], f"SQL executed on denied ref load: {statements}"

            with pytest.raises(AuthorizationError):
                await resolve_import_proposal_in_session(
                    session,
                    [shifts_up],
                    auth_context=bad_auth,
                    selected_window=FIXTURE_WINDOW,
                )
            assert statements == [], f"SQL executed on denied proposal: {statements}"

        with pytest.raises(AuthorizationError):
            await load_import_reference_state(
                auth_context=bad_auth, session_factory=session_factory
            )
        assert statements == [], f"SQL executed on denied standalone ref: {statements}"

        with pytest.raises(AuthorizationError):
            await resolve_import_proposal(
                [shifts_up],
                auth_context=bad_auth,
                selected_window=FIXTURE_WINDOW,
                session_factory=session_factory,
            )
        assert statements == [], (
            f"SQL executed on denied standalone proposal: {statements}"
        )
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", listener)


# ==============================================================================
# 3. READ-ONLY REFERENCE LOADER ACCURACY & VERSION LOOKUPS
# ==============================================================================


@pytest.mark.asyncio
async def test_load_import_reference_state_loads_all_tables_read_only(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        arch_id = await _seed_fixture_roster(
            session, include_inactive=True, seed_archived_d18=True
        )
        assert arch_id is not None

        # Saved mappings (one scheduler target, one archived target)
        session.add(
            SamsaraDriverMappingORM(
                source_key="id:D01_LEGACY",
                source_label="Driver 01 Legacy",
                samsara_driver_id="D01_LEGACY",
                scheduler_driver_name="Fixture Driver 01",
                archived_driver_id=None,
                actor="fleet.manager@example.com",
            )
        )
        session.add(
            SamsaraDriverMappingORM(
                source_key="name:fixture driver 18 old",
                source_label="Fixture Driver 18 Old",
                samsara_driver_id=None,
                scheduler_driver_name=None,
                archived_driver_id=arch_id,
                actor="fleet.manager@example.com",
            )
        )

        # One committed batch, one preview batch, one rolled_back batch
        sha_a = "a" * 64
        sha_b = "b" * 64
        committed_digest = compute_batch_source_digest([sha_a, sha_b])
        rolled_digest = compute_batch_source_digest(["c" * 64])
        preview_digest_val = compute_batch_source_digest(["d" * 64])

        committed_batch = SamsaraImportBatchORM(
            status="committed",
            window_start_date=date(2026, 12, 9),
            window_end_date=date(2026, 12, 22),
            source_basenames_json=["drivers.csv", "shifts.csv"],
            file_sha256_hashes_json={"drivers.csv": sha_a, "shifts.csv": sha_b},
            content_set_digest=committed_digest,
            preview_digest="p" * 64,
            actor="fleet.manager@example.com",
            committed_at=datetime(2026, 12, 23, 10, 0, tzinfo=UTC),
        )
        rolled_batch = SamsaraImportBatchORM(
            status="rolled_back",
            window_start_date=date(2026, 12, 9),
            window_end_date=date(2026, 12, 22),
            source_basenames_json=["old.csv"],
            file_sha256_hashes_json={"old.csv": "c" * 64},
            content_set_digest=rolled_digest,
            preview_digest="q" * 64,
            actor="fleet.manager@example.com",
            rolled_back_at=datetime(2026, 12, 23, 12, 0, tzinfo=UTC),
            rolled_back_by="fleet.manager@example.com",
        )
        preview_batch = SamsaraImportBatchORM(
            status="preview",
            window_start_date=date(2026, 12, 9),
            window_end_date=date(2026, 12, 22),
            source_basenames_json=["draft.csv"],
            file_sha256_hashes_json={"draft.csv": "d" * 64},
            content_set_digest=preview_digest_val,
            preview_digest="r" * 64,
            actor="fleet.manager@example.com",
        )
        session.add_all([committed_batch, rolled_batch, preview_batch])
        await session.flush()

        # Existing shift record with version=3
        ident_d01 = CanonicalDriverIdentity.for_scheduler("Fixture Driver 01")
        nat_key = compute_natural_shift_key(
            driver_identity=ident_d01,
            shift_date=date(2026, 12, 10),
            on_duty_start_utc=datetime(2026, 12, 10, 14, 0, tzinfo=UTC),
            first_drive_departure_utc=datetime(2026, 12, 10, 14, 5, tzinfo=UTC),
            last_drive_return_utc=datetime(2026, 12, 10, 21, 0, tzinfo=UTC),
            off_duty_utc=datetime(2026, 12, 10, 21, 5, tzinfo=UTC),
            samsara_shift_id="S-EXISTING-1",
        )
        shift_row = SamsaraShiftRecordORM(
            canonical_driver_key=ident_d01.canonical_key,
            shift_date=date(2026, 12, 10),
            on_duty_start_at=datetime(2026, 12, 10, 14, 0, tzinfo=UTC),
            first_drive_departure_at=datetime(2026, 12, 10, 14, 5, tzinfo=UTC),
            last_drive_return_at=datetime(2026, 12, 10, 21, 0, tzinfo=UTC),
            off_duty_at=datetime(2026, 12, 10, 21, 5, tzinfo=UTC),
            driving_seconds=22500,
            break_seconds=3840,
            speeding_seconds=60,
            on_duty_seconds=26340,
            speed_tracked_seconds=21900,
            displayed_speeding_pct=Decimal("0.27"),
            samsara_shift_id="S-EXISTING-1",
            natural_shift_key=nat_key,
            source_import_batch_id=int(committed_batch.id),
            last_updated_batch_id=int(committed_batch.id),
            version=3,
        )
        session.add(shift_row)
        await session.commit()
        shift_id = int(shift_row.id)
        committed_batch_id = int(committed_batch.id)

    statements, listener = _attach_sql_recorder(db_engine)
    try:
        ref = await load_import_reference_state(
            auth_context=_MGR, session_factory=session_factory
        )
        _assert_no_write_sql(statements)
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", listener)

    assert isinstance(ref, ImportReferenceState)
    assert ref.active_scheduler_names == ACTIVE_FIXTURE_NAMES
    assert ref.inactive_scheduler_names == ("Inactive Roster Driver",)
    # Inactive driver must NEVER leak into IdentityReferenceData.active_scheduler_names
    id_ref = ref.to_identity_reference_data()
    assert "Inactive Roster Driver" not in id_ref.active_scheduler_names
    assert len(id_ref.active_scheduler_names) == 17
    assert "avry" in id_ref.extra_aliases  # DRIVER_NAME_ALIASES included

    # Saved mappings & archived drivers
    assert len(ref.saved_mappings) == 2
    assert len(ref.archived_drivers) == 1
    assert ref.archived_drivers[0].archived_driver_id == arch_id
    assert ref.archived_drivers[0].external_samsara_id == "D18"

    # Existing shifts + exact version lookups
    assert len(ref.existing_shifts) == 1
    assert ref.get_shift_version(shift_record_id=shift_id) == 3
    assert ref.get_shift_version(natural_shift_key=nat_key) == 3
    assert ref.get_shift_version(samsara_shift_id="S-EXISTING-1") == 3
    assert ref.get_shift_version(samsara_shift_id="NOPE") is None

    # Committed batches only (rolled_back and preview excluded)
    assert len(ref.committed_batches) == 1
    assert ref.committed_batches[0].batch_id == committed_batch_id
    assert committed_digest in ref.committed_content_digests
    assert rolled_digest not in ref.committed_content_digests
    assert preview_digest_val not in ref.committed_content_digests
    assert sha_a in ref.committed_file_sha256_hashes
    assert sha_b in ref.committed_file_sha256_hashes
    assert ("c" * 64) not in ref.committed_file_sha256_hashes


# ==============================================================================
# 4. ALL 3 KIT FIXTURE CSVs + CANARY ABSENCE + ZERO WRITES
# ==============================================================================


@pytest.mark.asyncio
async def test_three_file_kit_fixture_with_explicit_d18_archive_and_zero_writes(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    expected = json.loads(EXPECTED_JSON.read_text(encoding="utf-8"))
    async with session_factory() as session:
        await _seed_fixture_roster(
            session, include_inactive=True, seed_archived_d18=False
        )
        await session.commit()
        counts_before = await _table_counts(session)

    uploads = list(_load_fixture_uploads())

    # 1. Without D18 decision, D18 shift-bearing driver blocks with RED.
    statements, listener = _attach_sql_recorder(db_engine)
    try:
        proposal_unmapped = await resolve_import_proposal(
            uploads,
            auth_context=_MGR,
            selected_window=FIXTURE_WINDOW,
            session_factory=session_factory,
        )
        _assert_no_write_sql(statements)
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", listener)

    assert proposal_unmapped.has_red_issues
    assert any(
        i.code == "UNMAPPED_SHIFT_BEARING_DRIVER"
        and i.driver_or_shift_alias == "Fixture Driver 18"
        for i in proposal_unmapped.red_issues
    )
    assert len(proposal_unmapped.in_window_shift_rows) == expected["shift_count"] == 104
    assert len(proposal_unmapped.excluded_shift_rows) == 2
    assert {r.samsara_shift_id for r in proposal_unmapped.excluded_shift_rows} == set(
        expected["excluded_ids"]
    )

    # 2. Supply explicit ARCHIVE decision for D18 (without DB row!) -> 0 RED, 104 inserts, 0 writes.
    d18_decision = IdentityDecision(
        source_identity_key="id:D18",
        action=IdentityResolutionAction.ARCHIVE,
        archived_display_label="Fixture Driver 18",
        external_samsara_id="D18",
    )
    statements2, listener2 = _attach_sql_recorder(db_engine)
    try:
        proposal = await resolve_import_proposal(
            uploads,
            auth_context=_MGR,
            selected_window=FIXTURE_WINDOW,
            identity_decisions=[d18_decision],
            session_factory=session_factory,
        )
        _assert_no_write_sql(statements2)
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", listener2)

    assert isinstance(proposal, ImportProposal)
    assert not proposal.has_red_issues, f"Unexpected RED issues: {proposal.red_issues}"
    assert set(proposal.file_kinds_present) == {
        CsvFileKind.DRIVER_SUMMARY,
        CsvFileKind.SHIFT_RECORDS,
        CsvFileKind.HUB_SUMMARY,
    }
    assert proposal.covered_window == FIXTURE_WINDOW
    assert proposal.has_explicit_reporting_window is True
    assert proposal.is_summary_only is False
    assert proposal.shift_match.insert_count == 104
    assert proposal.shift_match.update_count == 0
    assert proposal.shift_match.unchanged_count == 0
    assert proposal.shift_match.skipped_count == 0

    # D01-D17 mapped to SCHEDULER; D18 resolved as ARCHIVED (provisional); 20 zero-shift SKIPPED
    for i in range(1, 18):
        ident = proposal.resolved_identities_by_source_key[f"id:D{i:02d}"]
        assert ident.kind is DriverIdentityKind.SCHEDULER
        assert ident.scheduler_driver_name == f"Fixture Driver {i:02d}"

    d18_ident = proposal.resolved_identities_by_source_key["id:D18"]
    assert d18_ident.kind is DriverIdentityKind.ARCHIVED
    assert d18_ident.display_label == "Fixture Driver 18"
    assert "id:D18" in proposal.provisional_archived_identities_by_source_key

    assert len(proposal.identity_classification.skipped_source_keys) == 20
    assert all(
        f"id:D{i:02d}" in proposal.identity_classification.skipped_source_keys
        for i in range(19, 39)
    )
    # Skipped CSV 1 summaries marked SKIPPED; mapped summaries bound to identities
    skipped_summaries = [
        s
        for s in proposal.driver_summaries
        if s.validation_result is SummaryValidationResult.SKIPPED
    ]
    assert len(skipped_summaries) == 20
    assert len(proposal.driver_summaries) == expected["tagged"] == 38
    assert len(proposal.hub_summaries) == 15

    # Zero address canary leakage anywhere in the entire proposal object graph!
    all_strings = "\n".join(_walk_strings(proposal))
    for canary in CANARY_TOKENS:
        assert canary not in all_strings, (
            f"Leaked address canary {canary!r} in proposal!"
        )

    # Verify zero DB rows changed (including archived drivers, roster, mappings, snapshots, seeds)
    async with session_factory() as session:
        counts_after = await _table_counts(session)
    assert counts_after == counts_before
    assert counts_after["performance_archived_drivers"] == 0
    assert counts_after["ranking_snapshots"] == 0
    assert counts_after["ranking_policy_configs"] == 0
    assert counts_after["ranking_metric_definitions"] == 0


@pytest.mark.asyncio
async def test_preseeded_archived_d18_auto_resolves_without_promotion(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        arch_id = await _seed_fixture_roster(session, seed_archived_d18=True)
        await session.commit()

    proposal = await resolve_import_proposal(
        list(_load_fixture_uploads()),
        auth_context=_MGR,
        selected_window=FIXTURE_WINDOW,
        session_factory=session_factory,
    )
    assert not proposal.has_red_issues
    assert proposal.shift_match.insert_count == 104
    d18_ident = proposal.resolved_identities_by_source_key["id:D18"]
    assert d18_ident.kind is DriverIdentityKind.ARCHIVED
    assert d18_ident.archived_driver_id == arch_id
    assert "id:D18" not in proposal.provisional_archived_identities_by_source_key
    assert "Fixture Driver 18" not in proposal.reference_state.active_scheduler_names


# ==============================================================================
# 5. SHIFT-ONLY & SUMMARY-ONLY UPLOADS
# ==============================================================================


@pytest.mark.asyncio
async def test_shift_only_csv2_resolves_cleanly(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        await _seed_fixture_roster(session, seed_archived_d18=True)
        await session.commit()

    _, shifts_up, _ = _load_fixture_uploads()
    statements, listener = _attach_sql_recorder(db_engine)
    try:
        proposal = await resolve_import_proposal(
            [shifts_up],
            auth_context=_MGR,
            selected_window=FIXTURE_WINDOW,
            session_factory=session_factory,
        )
        _assert_no_write_sql(statements)
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", listener)

    assert not proposal.has_red_issues
    assert proposal.file_kinds_present == (CsvFileKind.SHIFT_RECORDS,)
    assert proposal.is_summary_only is False
    assert proposal.driver_summaries == ()
    assert proposal.hub_summaries == ()
    assert proposal.shift_match.insert_count == 104
    assert len(proposal.shift_match.diffs) == 104

    # Without selected_window, all 106 rows are in scope and covered_window spans Dec 8..Dec 23
    proposal_no_win = await resolve_import_proposal(
        [shifts_up],
        auth_context=_MGR,
        selected_window=None,
        session_factory=session_factory,
    )
    assert not proposal_no_win.has_red_issues
    assert proposal_no_win.has_explicit_reporting_window is False
    assert proposal_no_win.covered_window == DateWindow(
        start_date=date(2026, 12, 8), end_date=date(2026, 12, 23)
    )
    assert proposal_no_win.shift_match.insert_count == 106


@pytest.mark.asyncio
async def test_summary_only_flags_missing_csv2_and_fabricates_zero_shifts(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        await _seed_fixture_roster(session, seed_archived_d18=True)
        await session.commit()

    drivers_up, _, hub_up = _load_fixture_uploads()
    statements, listener = _attach_sql_recorder(db_engine)
    try:
        proposal = await resolve_import_proposal(
            [drivers_up, hub_up],
            auth_context=_MGR,
            selected_window=FIXTURE_WINDOW,
            session_factory=session_factory,
        )
        _assert_no_write_sql(statements)
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", listener)

    assert proposal.is_summary_only is True
    assert proposal.has_red_issues is True
    assert any(i.code == "MISSING_SHIFT_RECORDS_CSV" for i in proposal.red_issues)
    assert proposal.in_window_shift_rows == ()
    assert proposal.excluded_shift_rows == ()
    assert proposal.shift_match.diffs == ()
    assert proposal.shift_match.insert_count == 0
    assert proposal.shift_match.update_count == 0

    # Unrecognized file alone should report UNRECOGNIZED_FILE_SIGNATURE without spurious missing-CSV2
    bogus = RawCsvUpload("unknown.csv", b"ColA,ColB\n1,2\n")
    proposal_bogus = await resolve_import_proposal(
        [bogus],
        auth_context=_MGR,
        session_factory=session_factory,
    )
    assert proposal_bogus.is_summary_only is False
    assert any(
        i.code == "UNRECOGNIZED_FILE_SIGNATURE" for i in proposal_bogus.red_issues
    )
    assert not any(
        i.code == "MISSING_SHIFT_RECORDS_CSV" for i in proposal_bogus.red_issues
    )


# ==============================================================================
# 6. AMBIGUOUS IDENTITIES, SAVED MAPPINGS, INACTIVE NON-PROMOTION & DECISIONS
# ==============================================================================


@pytest.mark.asyncio
async def test_ambiguous_collision_inactive_guard_and_identity_decisions(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        session.add_all(
            [
                DriverProfileORM(
                    name="Avery", shift_type="Morning", status="Active", roster_order=0
                ),
                DriverProfileORM(
                    name="Taylor",
                    shift_type="Afternoon",
                    status="Active",
                    roster_order=1,
                ),
                DriverProfileORM(
                    name="Jordan",
                    shift_type="Morning",
                    status="Inactive",
                    roster_order=2,
                ),
            ]
        )
        # Saved mapping maps id:SAVED_T -> Taylor
        session.add(
            SamsaraDriverMappingORM(
                source_key="id:SAVED_T",
                source_label="T. Legacy",
                samsara_driver_id="SAVED_T",
                scheduler_driver_name="Taylor",
                archived_driver_id=None,
                actor="fleet.manager@example.com",
            )
        )
        await session.commit()

    # Upload has:
    # 1) "Avry" (id:A1) and "Avery" (id:A2) -> both normalize to Avery -> DRIVER_IDENTITY_COLLISION!
    # 2) "T. Legacy" (id:SAVED_T) -> auto-resolves to Taylor via saved mapping!
    # 3) "Jordan" (id:J1) -> Inactive in roster -> must NOT auto-map!
    # 4) "Temp Driver" (id:TMP) -> unmatched shift-bearing driver
    csv_bytes = _make_csv_bytes(
        _CSV2_HEADERS,
        [
            [
                "Avry",
                "2026-12-10",
                "06:00",
                "06:05",
                "12:30",
                "12:35",
                "06:25",
                "06:35",
                "00:30",
                "00:01",
                "0.26%",
                "No",
                "DROP_ORIGIN_CANARY",
                "DROP_DESTINATION_CANARY",
                "",
                "A1",
                "S-A1",
                "06:20",
            ],
            [
                "Avery",
                "2026-12-11",
                "06:00",
                "06:05",
                "12:30",
                "12:35",
                "06:25",
                "06:35",
                "00:30",
                "00:01",
                "0.26%",
                "No",
                "DROP_ORIGIN_CANARY",
                "DROP_DESTINATION_CANARY",
                "",
                "A2",
                "S-A2",
                "06:20",
            ],
            [
                "T. Legacy",
                "2026-12-10",
                "14:30",
                "14:35",
                "21:00",
                "21:05",
                "06:25",
                "06:35",
                "00:30",
                "00:01",
                "0.26%",
                "No",
                "DROP_ORIGIN_CANARY",
                "DROP_DESTINATION_CANARY",
                "",
                "SAVED_T",
                "S-T1",
                "06:20",
            ],
            [
                "Jordan",
                "2026-12-10",
                "06:00",
                "06:05",
                "12:30",
                "12:35",
                "06:25",
                "06:35",
                "00:30",
                "00:01",
                "0.26%",
                "No",
                "DROP_ORIGIN_CANARY",
                "DROP_DESTINATION_CANARY",
                "",
                "J1",
                "S-J1",
                "06:20",
            ],
            [
                "Temp Driver",
                "2026-12-10",
                "06:00",
                "06:05",
                "12:30",
                "12:35",
                "06:25",
                "06:35",
                "00:30",
                "00:01",
                "0.26%",
                "No",
                "DROP_ORIGIN_CANARY",
                "DROP_DESTINATION_CANARY",
                "",
                "TMP",
                "S-TMP",
                "06:20",
            ],
        ],
    )
    upload = RawCsvUpload("shifts.csv", csv_bytes)

    # First pass without decisions: collision + unmatched inactive Jordan + unmatched Temp Driver
    p1 = await resolve_import_proposal(
        [upload], auth_context=_MGR, session_factory=session_factory
    )
    assert p1.has_red_issues
    red_codes = {i.code for i in p1.red_issues}
    assert "DRIVER_IDENTITY_COLLISION" in red_codes
    assert "UNMAPPED_SHIFT_BEARING_DRIVER" in red_codes
    assert (
        p1.resolved_identities_by_source_key["id:SAVED_T"].scheduler_driver_name
        == "Taylor"
    )
    assert "id:J1" not in p1.resolved_identities_by_source_key

    # Attempting to MAP Jordan to inactive "Jordan" must fail RED (never promote inactive!)
    p_bad_map = await resolve_import_proposal(
        [upload],
        auth_context=_MGR,
        identity_decisions=[
            IdentityDecision(
                source_identity_key="id:J1",
                action=IdentityResolutionAction.MAP,
                target_scheduler_driver_name="Jordan",
            )
        ],
        session_factory=session_factory,
    )
    assert any(i.code == "INVALID_MAPPING_TARGET" for i in p_bad_map.red_issues)

    # Attempting to ARCHIVE against a nonexistent archived_driver_id must fail RED
    p_bad_arch = await resolve_import_proposal(
        [upload],
        auth_context=_MGR,
        identity_decisions=[
            IdentityDecision(
                source_identity_key="id:J1",
                action=IdentityResolutionAction.ARCHIVE,
                archived_driver_id=99999,
            )
        ],
        session_factory=session_factory,
    )
    assert any(
        i.code == "INVALID_ARCHIVED_DRIVER_TARGET" for i in p_bad_arch.red_issues
    )
    assert "id:J1" not in p_bad_arch.resolved_identities_by_source_key

    # Resolve all explicitly: A1 -> MAP Avery, A2 -> MAP Avery, J1 -> ARCHIVE, TMP -> SKIP
    p_resolved = await resolve_import_proposal(
        [upload],
        auth_context=_MGR,
        identity_decisions=[
            IdentityDecision(
                source_identity_key="id:A1",
                action=IdentityResolutionAction.MAP,
                target_scheduler_driver_name="Avery",
            ),
            IdentityDecision(
                source_identity_key="id:A2",
                action=IdentityResolutionAction.MAP,
                target_scheduler_driver_name="Avery",
            ),
            IdentityDecision(
                source_identity_key="id:J1",
                action=IdentityResolutionAction.ARCHIVE,
                archived_display_label="Jordan (Former)",
                external_samsara_id="J1",
            ),
            IdentityDecision(
                source_identity_key="id:TMP",
                action=IdentityResolutionAction.SKIP,
            ),
        ],
        session_factory=session_factory,
    )
    assert not p_resolved.has_red_issues, f"Unexpected RED: {p_resolved.red_issues}"
    assert p_resolved.shift_match.insert_count == 4
    assert p_resolved.shift_match.skipped_count == 1
    assert (
        p_resolved.resolved_identities_by_source_key["id:J1"].kind
        is DriverIdentityKind.ARCHIVED
    )
    assert "Jordan" not in p_resolved.reference_state.active_scheduler_names
    assert "id:TMP" in p_resolved.identity_classification.skipped_source_keys


# ==============================================================================
# 7. RENAMED FILES & CONTENT SHA-256 DUPLICATE DETECTION
# ==============================================================================


@pytest.mark.asyncio
async def test_renamed_shuffled_files_route_by_headers_and_match_committed_digest(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    drivers_up, shifts_up, hub_up = _load_fixture_uploads()
    sha_d = compute_file_sha256(drivers_up.content)
    sha_s = compute_file_sha256(shifts_up.content)
    sha_h = compute_file_sha256(hub_up.content)
    expected_digest = compute_batch_source_digest([sha_d, sha_s, sha_h])

    # First resolve on clean DB with pre-seeded D18 so we can seed the exact committed shift rows
    async with session_factory() as session:
        await _seed_fixture_roster(session, seed_archived_d18=True)
        await session.commit()

    first_proposal = await resolve_import_proposal(
        [drivers_up, shifts_up, hub_up],
        auth_context=_MGR,
        selected_window=FIXTURE_WINDOW,
        session_factory=session_factory,
    )
    assert first_proposal.source_digest == expected_digest
    assert first_proposal.shift_match.insert_count == 104

    # Seed committed batch + all 104 shift rows in SQLite
    async with session_factory() as session:
        batch = SamsaraImportBatchORM(
            status="committed",
            window_start_date=FIXTURE_WINDOW.start_date,
            window_end_date=FIXTURE_WINDOW.end_date,
            source_basenames_json=["drivers.csv", "shifts.csv", "hub.csv"],
            file_sha256_hashes_json={
                "drivers.csv": sha_d,
                "shifts.csv": sha_s,
                "hub.csv": sha_h,
            },
            content_set_digest=expected_digest,
            inserted_shift_count=104,
            preview_digest="f" * 64,
            actor="fleet.manager@example.com",
            committed_at=datetime(2026, 12, 23, 12, 0, tzinfo=UTC),
        )
        session.add(batch)
        await session.flush()
        committed_batch_id = int(batch.id)

        for diff in first_proposal.shift_match.diffs:
            assert diff.operation is ShiftDiffOperation.INSERT
            assert diff.after is not None
            s_in = diff.after
            assert s_in.natural_shift_key is not None
            session.add(
                SamsaraShiftRecordORM(
                    canonical_driver_key=s_in.driver_identity.canonical_key,
                    shift_date=s_in.shift_date,
                    on_duty_start_at=s_in.on_duty_start_utc,
                    first_drive_departure_at=s_in.first_drive_departure_utc,
                    last_drive_return_at=s_in.last_drive_return_utc,
                    off_duty_at=s_in.off_duty_utc,
                    driving_seconds=s_in.driving_seconds,
                    break_seconds=s_in.break_seconds,
                    speeding_seconds=s_in.speeding_seconds,
                    on_duty_seconds=s_in.on_duty_seconds,
                    speed_tracked_seconds=s_in.speed_tracked_seconds,
                    displayed_speeding_pct=s_in.displayed_speeding_pct,
                    duty_record_incomplete=s_in.duty_record_incomplete,
                    quality_codes_json=[c.value for c in s_in.quality_codes],
                    data_notes_sanitized=s_in.data_notes_sanitized,
                    samsara_shift_id=s_in.samsara_shift_id,
                    natural_shift_key=s_in.natural_shift_key,
                    source_import_batch_id=committed_batch_id,
                    last_updated_batch_id=committed_batch_id,
                    version=1,
                )
            )
        await session.commit()

    # Re-upload the exact same bytes under completely different, shuffled filenames!
    renamed_uploads = [
        RawCsvUpload("totally_different_hub.csv", hub_up.content),
        RawCsvUpload("not_even_called_shifts.csv", shifts_up.content),
        RawCsvUpload("mystery_export_01.csv", drivers_up.content),
    ]
    statements, listener = _attach_sql_recorder(db_engine)
    try:
        reupload_proposal = await resolve_import_proposal(
            renamed_uploads,
            auth_context=_MGR,
            selected_window=FIXTURE_WINDOW,
            session_factory=session_factory,
        )
        _assert_no_write_sql(statements)
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", listener)

    assert not reupload_proposal.has_red_issues
    assert reupload_proposal.source_digest == expected_digest
    assert reupload_proposal.is_exact_committed_duplicate is True
    assert reupload_proposal.matching_committed_batch_ids == (committed_batch_id,)
    assert reupload_proposal.matching_committed_file_batches[sha_s] == (
        committed_batch_id,
    )
    assert reupload_proposal.is_noop is True
    assert reupload_proposal.shift_match.insert_count == 0
    assert reupload_proposal.shift_match.update_count == 0
    assert reupload_proposal.shift_match.unchanged_count == 104
    assert any(
        i.code == "DUPLICATE_COMMITTED_BATCH_DIGEST"
        for i in reupload_proposal.green_blue_issues
    )

    # Also verify a renamed single-file re-upload still detects the committed file SHA-256!
    single_renamed = RawCsvUpload("renamed_only_shifts.csv", shifts_up.content)
    single_proposal = await resolve_import_proposal(
        [single_renamed],
        auth_context=_MGR,
        selected_window=FIXTURE_WINDOW,
        session_factory=session_factory,
    )
    assert not single_proposal.has_red_issues
    assert single_proposal.is_exact_committed_duplicate is False
    assert single_proposal.matching_committed_file_batches[sha_s] == (
        committed_batch_id,
    )
    assert single_proposal.is_noop is True
    assert single_proposal.shift_match.unchanged_count == 104
    assert any(
        i.code == "DUPLICATE_COMMITTED_FILE_DIGEST"
        for i in single_proposal.green_blue_issues
    )

    # Counterexample: same 3 fixture files re-uploaded under a WIDER window (Dec 8..23)
    # after committing Dec 9..22 picks up S105 & S106 -> NOT an exact committed batch duplicate!
    wider_window = DateWindow(start_date=date(2026, 12, 8), end_date=date(2026, 12, 23))
    wider_proposal = await resolve_import_proposal(
        renamed_uploads,
        auth_context=_MGR,
        selected_window=wider_window,
        session_factory=session_factory,
    )
    assert not wider_proposal.has_red_issues
    assert wider_proposal.source_digest == expected_digest
    assert wider_proposal.is_exact_committed_duplicate is False
    assert wider_proposal.matching_committed_batch_ids == ()
    assert wider_proposal.matching_committed_file_batches[sha_s] == (
        committed_batch_id,
    )
    assert wider_proposal.shift_match.insert_count == 2
    assert wider_proposal.shift_match.unchanged_count == 104
    assert wider_proposal.is_noop is False
    assert any(
        i.code == "DUPLICATE_COMMITTED_FILE_DIGEST"
        for i in wider_proposal.green_blue_issues
    )
    assert not any(
        i.code == "DUPLICATE_COMMITTED_BATCH_DIGEST"
        for i in wider_proposal.green_blue_issues
    )

    # Same bytes with selected_window=None -> covered_window is Dec 8..23 (differs from Dec 9..22)
    no_win_proposal = await resolve_import_proposal(
        renamed_uploads,
        auth_context=_MGR,
        selected_window=None,
        session_factory=session_factory,
    )
    assert not no_win_proposal.has_red_issues
    assert no_win_proposal.covered_window == wider_window
    assert no_win_proposal.is_exact_committed_duplicate is False
    assert no_win_proposal.matching_committed_batch_ids == ()
    assert no_win_proposal.shift_match.insert_count == 2
    assert no_win_proposal.shift_match.unchanged_count == 104
    assert no_win_proposal.is_noop is False
    assert any(
        i.code == "DUPLICATE_COMMITTED_FILE_DIGEST"
        for i in no_win_proposal.green_blue_issues
    )
    assert not any(
        i.code == "DUPLICATE_COMMITTED_BATCH_DIGEST"
        for i in no_win_proposal.green_blue_issues
    )


# ==============================================================================
# 8. EXPLICIT SHIFT MATCH DECISIONS (CHANGED ANCHOR -> MATCH OR INSERT NEW)
# ==============================================================================


@pytest.mark.asyncio
async def test_changed_shift_anchor_requires_and_respects_shift_match_decision(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        session.add(
            DriverProfileORM(
                name="Avery", shift_type="Morning", status="Active", roster_order=0
            )
        )
        batch = SamsaraImportBatchORM(
            status="committed",
            window_start_date=date(2026, 12, 10),
            window_end_date=date(2026, 12, 10),
            source_basenames_json=["orig.csv"],
            file_sha256_hashes_json={"orig.csv": "e" * 64},
            content_set_digest=compute_batch_source_digest(["e" * 64]),
            preview_digest="a" * 64,
            actor="fleet.manager@example.com",
            committed_at=datetime(2026, 12, 11, 10, 0, tzinfo=UTC),
        )
        session.add(batch)
        await session.flush()

        ident = CanonicalDriverIdentity.for_scheduler("Avery")
        # Existing ID-less shift starting 06:00 PT (= 14:00 UTC)
        orig_nat_key = compute_natural_shift_key(
            driver_identity=ident,
            shift_date=date(2026, 12, 10),
            on_duty_start_utc=datetime(2026, 12, 10, 14, 0, tzinfo=UTC),
            first_drive_departure_utc=datetime(2026, 12, 10, 14, 5, tzinfo=UTC),
            last_drive_return_utc=datetime(2026, 12, 10, 20, 30, tzinfo=UTC),
            off_duty_utc=datetime(2026, 12, 10, 20, 35, tzinfo=UTC),
            samsara_shift_id=None,
        )
        session.add(
            SamsaraShiftRecordORM(
                canonical_driver_key=ident.canonical_key,
                shift_date=date(2026, 12, 10),
                on_duty_start_at=datetime(2026, 12, 10, 14, 0, tzinfo=UTC),
                first_drive_departure_at=datetime(2026, 12, 10, 14, 5, tzinfo=UTC),
                last_drive_return_at=datetime(2026, 12, 10, 20, 30, tzinfo=UTC),
                off_duty_at=datetime(2026, 12, 10, 20, 35, tzinfo=UTC),
                driving_seconds=22500,
                break_seconds=1800,
                speeding_seconds=60,
                on_duty_seconds=23700,
                speed_tracked_seconds=22000,
                samsara_shift_id=None,
                natural_shift_key=orig_nat_key,
                source_import_batch_id=int(batch.id),
                last_updated_batch_id=int(batch.id),
                version=2,
            )
        )
        await session.commit()

    # Incoming shift overlaps existing (06:15..12:35 PT) with changed start anchor & no Shift ID
    upload = RawCsvUpload(
        "shifts.csv",
        _make_csv_bytes(
            _CSV2_HEADERS,
            [
                [
                    "Avery",
                    "2026-12-10",
                    "06:15",
                    "06:20",
                    "12:30",
                    "12:35",
                    "06:10",
                    "06:20",
                    "00:30",
                    "00:01",
                    "0.27%",
                    "No",
                    "DROP_ORIGIN_CANARY",
                    "DROP_DESTINATION_CANARY",
                    "",
                    "",
                    "",
                    "06:00",
                ]
            ],
        ),
    )

    p_blocked = await resolve_import_proposal(
        [upload], auth_context=_MGR, session_factory=session_factory
    )
    assert p_blocked.has_red_issues
    assert any(
        i.code == "CHANGED_SHIFT_ANCHOR_REQUIRES_DECISION" for i in p_blocked.red_issues
    )

    # Explicit match_existing -> resolves to UPDATE (YELLOW) preserving before.version == 2
    p_update = await resolve_import_proposal(
        [upload],
        auth_context=_MGR,
        shift_match_decisions=[
            ShiftMatchDecision(
                incoming_row_key="shifts.csv:2",
                action="match_existing",
                target_logical_shift_key=orig_nat_key,
            )
        ],
        session_factory=session_factory,
    )
    assert not p_update.has_red_issues
    assert p_update.shift_match.update_count == 1
    assert p_update.shift_match.diffs[0].operation is ShiftDiffOperation.UPDATE
    assert p_update.shift_match.diffs[0].before is not None
    assert p_update.shift_match.diffs[0].before.version == 2
    assert "driving_seconds" in p_update.shift_match.diffs[0].changed_fields
    assert any(i.code == "HISTORICAL_SHIFT_MODIFIED" for i in p_update.yellow_issues)

    # Explicit insert_new -> resolves cleanly to INSERT
    p_insert = await resolve_import_proposal(
        [upload],
        auth_context=_MGR,
        shift_match_decisions=[
            ShiftMatchDecision(
                incoming_row_key="shifts.csv:2",
                action="insert_new",
            )
        ],
        session_factory=session_factory,
    )
    assert not p_insert.has_red_issues
    assert p_insert.shift_match.insert_count == 1
    assert p_insert.shift_match.diffs[0].operation is ShiftDiffOperation.INSERT


# ==============================================================================
# 9. ALIASES, STALE INACTIVE MAPPING, ROLLED-BACK BATCHES & UNBOUND SUMMARIES
# ==============================================================================


@pytest.mark.asyncio
async def test_aliases_stale_inactive_mapping_rolled_back_digest_and_unbound_summaries(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        session.add_all(
            [
                DriverProfileORM(
                    name="Avery", shift_type="Morning", status="Active", roster_order=0
                ),
                DriverProfileORM(
                    name="Jordan",
                    shift_type="Morning",
                    status="Inactive",
                    roster_order=1,
                ),
            ]
        )
        arch = PerformanceArchivedDriverORM(
            display_label="Former Joe",
            normalized_label="former joe",
            samsara_driver_id=None,
            created_by="fleet.manager@example.com",
        )
        session.add(arch)
        await session.flush()
        arch_id = int(arch.id)

        # Saved mapping pointing to an INACTIVE driver (must NOT auto-map!)
        session.add(
            SamsaraDriverMappingORM(
                source_key="id:INACT_J",
                source_label="Jordan Old",
                samsara_driver_id="INACT_J",
                scheduler_driver_name="Jordan",
                archived_driver_id=None,
                actor="fleet.manager@example.com",
            )
        )
        # Saved mapping pointing to an ARCHIVED driver by name (must auto-resolve as ARCHIVED!)
        session.add(
            SamsaraDriverMappingORM(
                source_key="name:joe samsara",
                source_label="Joe Samsara",
                samsara_driver_id=None,
                scheduler_driver_name=None,
                archived_driver_id=arch_id,
                actor="fleet.manager@example.com",
            )
        )
        await session.commit()

    # Upload with DRIVER_NAME_ALIASES ("Avry" -> "Avery"), extra_alias ("Bobby" -> "Avery"),
    # saved archived mapping ("Joe Samsara"), and stale inactive mapping ("Jordan Old").
    csv_bytes = _make_csv_bytes(
        _CSV2_HEADERS,
        [
            [
                "Avry",
                "2026-12-10",
                "06:00",
                "06:05",
                "12:30",
                "12:35",
                "06:25",
                "06:35",
                "00:30",
                "00:01",
                "0.26%",
                "No",
                "DROP_ORIGIN_CANARY",
                "DROP_DESTINATION_CANARY",
                "",
                "AV1",
                "S-AV1",
                "06:20",
            ],
            [
                "Joe Samsara",
                "2026-12-10",
                "14:30",
                "14:35",
                "21:00",
                "21:05",
                "06:25",
                "06:35",
                "00:30",
                "00:01",
                "0.26%",
                "No",
                "DROP_ORIGIN_CANARY",
                "DROP_DESTINATION_CANARY",
                "",
                "",
                "S-JOE1",
                "06:20",
            ],
            [
                "Jordan Old",
                "2026-12-10",
                "06:00",
                "06:05",
                "12:30",
                "12:35",
                "06:25",
                "06:35",
                "00:30",
                "00:01",
                "0.26%",
                "No",
                "DROP_ORIGIN_CANARY",
                "DROP_DESTINATION_CANARY",
                "",
                "INACT_J",
                "S-INACT1",
                "06:20",
            ],
        ],
    )
    file_sha = compute_file_sha256(csv_bytes)
    file_digest = compute_batch_source_digest([file_sha])

    # Seed a ROLLED-BACK batch with this exact digest: must NOT flag as committed duplicate!
    async with session_factory() as session:
        session.add(
            SamsaraImportBatchORM(
                status="rolled_back",
                window_start_date=date(2026, 12, 10),
                window_end_date=date(2026, 12, 10),
                source_basenames_json=["shifts.csv"],
                file_sha256_hashes_json={"shifts.csv": file_sha},
                content_set_digest=file_digest,
                preview_digest="b" * 64,
                actor="fleet.manager@example.com",
                rolled_back_at=datetime(2026, 12, 11, 10, 0, tzinfo=UTC),
                rolled_back_by="fleet.manager@example.com",
            )
        )
        await session.commit()

    async with session_factory() as session:
        proposal = await resolve_import_proposal_in_session(
            session,
            [RawCsvUpload("renamed_alias_test.csv", csv_bytes)],
            auth_context=_MGR,
        )

    assert proposal.is_exact_committed_duplicate is False
    assert proposal.matching_committed_batch_ids == ()
    assert proposal.matching_committed_file_batches == {}
    # "Avry" resolved via DRIVER_NAME_ALIASES -> "Avery"
    assert (
        proposal.resolved_identities_by_source_key["id:AV1"].scheduler_driver_name
        == "Avery"
    )
    # "Joe Samsara" resolved via saved archived mapping -> ARCHIVED
    joe_ident = proposal.resolved_identities_by_source_key["name:joe samsara"]
    assert joe_ident.kind is DriverIdentityKind.ARCHIVED
    assert joe_ident.archived_driver_id == arch_id
    # "Jordan Old" (stale mapping to Inactive driver) must NOT auto-map -> RED!
    assert "id:INACT_J" not in proposal.resolved_identities_by_source_key
    assert any(
        i.code == "UNMAPPED_SHIFT_BEARING_DRIVER"
        and i.driver_or_shift_alias == "Jordan Old"
        for i in proposal.red_issues
    )

    # Without selected_window, CSV 1 driver summaries stay unbound (empty) to withhold bridge
    drivers_up, shifts_up, hub_up = _load_fixture_uploads()
    unbound_proposal = await resolve_import_proposal(
        [drivers_up, shifts_up, hub_up],
        auth_context=_MGR,
        selected_window=None,
        session_factory=session_factory,
    )
    assert unbound_proposal.has_explicit_reporting_window is False
    assert unbound_proposal.driver_summaries == ()
    assert len(unbound_proposal.parsed_bundle.parsed_driver_summaries) == 38

    # Bounded limits passthrough enforces max_files cleanly
    limited = await resolve_import_proposal(
        [drivers_up, shifts_up],
        auth_context=_MGR,
        limits=CsvImportLimits(max_files=1),
        session_factory=session_factory,
    )
    assert any(i.code == "FILE_COUNT_LIMIT_EXCEEDED" for i in limited.red_issues)
    assert limited.matching_committed_batch_ids == ()


# ==============================================================================
# 10. ROW 25b — ACCEPTED-ROW OVERLAY, RECONCILIATION & THREE-TIER CLASSIFICATION
# ==============================================================================


def _strip_csv_column(raw_bytes: bytes, column_name: str) -> bytes:
    rows = list(csv.reader(io.StringIO(raw_bytes.decode("utf-8-sig"), newline="")))
    col_idx = rows[0].index(column_name)
    out = io.StringIO(newline="")
    writer = csv.writer(out, lineterminator="\n")
    for row in rows:
        writer.writerow([cell for i, cell in enumerate(row) if i != col_idx])
    return out.getvalue().encode("utf-8")


def _mutate_csv1_cell(
    raw_bytes: bytes,
    *,
    samsara_driver_id: str,
    column_name: str,
    new_value: str,
) -> bytes:
    rows = list(csv.reader(io.StringIO(raw_bytes.decode("utf-8-sig"), newline="")))
    id_idx = rows[0].index("Samsara driver ID")
    col_idx = rows[0].index(column_name)
    mutated = False
    out = io.StringIO(newline="")
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(rows[0])
    for row in rows[1:]:
        row_copy = list(row)
        if row_copy[id_idx].strip() == samsara_driver_id:
            row_copy[col_idx] = new_value
            mutated = True
        writer.writerow(row_copy)
    assert mutated, f"Driver ID {samsara_driver_id} not found in CSV 1"
    return out.getvalue().encode("utf-8")


def _mutate_csv3_metric(
    raw_bytes: bytes,
    *,
    metric_name: str,
    new_value: str,
) -> bytes:
    rows = list(csv.reader(io.StringIO(raw_bytes.decode("utf-8-sig"), newline="")))
    m_idx = rows[0].index("Metric")
    v_idx = rows[0].index("Value")
    mutated = False
    out = io.StringIO(newline="")
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(rows[0])
    for row in rows[1:]:
        row_copy = list(row)
        if row_copy[m_idx].strip() == metric_name:
            row_copy[v_idx] = new_value
            mutated = True
        writer.writerow(row_copy)
    assert mutated, f"Metric {metric_name!r} not found in CSV 3"
    return out.getvalue().encode("utf-8")


def _mutate_csv2_shift_cell(
    raw_bytes: bytes,
    *,
    shift_id: str,
    column_name: str,
    new_value: str,
) -> bytes:
    rows = list(csv.reader(io.StringIO(raw_bytes.decode("utf-8-sig"), newline="")))
    sid_idx = rows[0].index("Shift ID")
    col_idx = rows[0].index(column_name)
    mutated = False
    out = io.StringIO(newline="")
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(rows[0])
    for row in rows[1:]:
        row_copy = list(row)
        if row_copy[sid_idx].strip() == shift_id:
            row_copy[col_idx] = new_value
            mutated = True
        writer.writerow(row_copy)
    assert mutated, f"Shift ID {shift_id!r} not found in CSV 2"
    return out.getvalue().encode("utf-8")


def _drop_csv2_shift(raw_bytes: bytes, *, shift_id: str) -> bytes:
    rows = list(csv.reader(io.StringIO(raw_bytes.decode("utf-8-sig"), newline="")))
    sid_idx = rows[0].index("Shift ID")
    removed = False
    out = io.StringIO(newline="")
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(rows[0])
    for row in rows[1:]:
        if row[sid_idx].strip() == shift_id:
            removed = True
            continue
        writer.writerow(row)
    assert removed, f"Shift ID {shift_id!r} not found in CSV 2"
    return out.getvalue().encode("utf-8")


def _shift_hm(hm: str, delta_minutes: int) -> str:
    h_str, m_str = hm.split(":")
    total = int(h_str) * 60 + int(m_str) + delta_minutes
    assert total >= 0
    return f"{total // 60:02d}:{total % 60:02d}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_auth",
    [
        None,
        AuthContext.unauthenticated(),
        AuthContext.driver(passcode_version=1),
        AuthContext.driver(
            passcode_version=1,
            driver_name="Fixture Driver 01",
            driver_pin_verified=True,
            driver_pin_version=1,
        ),
    ],
)
async def test_reconcile_fail_closed_rbac_before_any_sql(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    bad_auth: AuthContext | None,
) -> None:
    fake_state = AttrDict({SESSION_MANAGER_EMAIL_KEY: "fleet.manager@example.com"})
    monkeypatch.setattr(st, "session_state", fake_state, raising=False)

    _, shifts_up, _ = _load_fixture_uploads()
    statements, listener = _attach_sql_recorder(db_engine)
    try:
        async with session_factory() as session:
            statements.clear()
            with pytest.raises(AuthorizationError):
                await resolve_and_reconcile_import_proposal_in_session(
                    session,
                    [shifts_up],
                    auth_context=bad_auth,
                    selected_window=FIXTURE_WINDOW,
                )
            assert statements == []

        with pytest.raises(AuthorizationError):
            await resolve_and_reconcile_import_proposal(
                [shifts_up],
                auth_context=bad_auth,
                selected_window=FIXTURE_WINDOW,
                session_factory=session_factory,
            )
        assert statements == []
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", listener)


@pytest.mark.asyncio
async def test_reconcile_full_104_shift_fixture_exact_totals_and_zero_writes(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    expected = json.loads(EXPECTED_JSON.read_text(encoding="utf-8"))
    async with session_factory() as session:
        await _seed_fixture_roster(
            session, include_inactive=True, seed_archived_d18=False
        )
        await session.commit()
        counts_before = await _table_counts(session)

    d18_decision = IdentityDecision(
        source_identity_key="id:D18",
        action=IdentityResolutionAction.ARCHIVE,
        archived_display_label="Fixture Driver 18",
        external_samsara_id="D18",
    )

    statements, listener = _attach_sql_recorder(db_engine)
    try:
        reconciled = await resolve_and_reconcile_import_proposal(
            list(_load_fixture_uploads()),
            auth_context=_MGR,
            selected_window=FIXTURE_WINDOW,
            identity_decisions=[d18_decision],
            session_factory=session_factory,
        )
        _assert_no_write_sql(statements)
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", listener)

    assert isinstance(reconciled, ReconciledImportProposal)
    assert reconciled.red_count == 0
    assert reconciled.yellow_count == 0, (
        f"Unexpected Yellow: {reconciled.yellow_issues}"
    )
    assert reconciled.green_blue_count > 0
    assert reconciled.highest_severity is PreviewSeverity.GREEN_BLUE
    assert reconciled.is_blocked is False
    assert reconciled.requires_yellow_ack is False
    assert len(reconciled.accepted_shifts_in_window) == expected["shift_count"] == 104

    # Exact integer-second reconciliation against independent expected.json oracle
    prod = reconciled.hub_productivity
    assert prod.total_shifts == 104
    assert prod.raw_total_driving_seconds == expected["drive_seconds"] == 2_272_200
    assert prod.raw_avg_driving_seconds is not None
    assert (
        format_seconds_hm(prod.raw_avg_driving_seconds)
        == expected["drive_mean_hm"]
        == "06:04"
    )
    assert prod.duty_eligible_n == expected["duty_n"] == 99
    assert prod.duty_incomplete_n == expected["duty_missing"] == 5
    assert prod.avg_on_duty_seconds is not None
    assert (
        format_seconds_hm(prod.avg_on_duty_seconds)
        == expected["duty_mean_hm"]
        == "07:09"
    )
    assert prod.break_n == expected["break_n"] == 104
    assert prod.avg_break_seconds is not None
    assert (
        format_seconds_hm(prod.avg_break_seconds)
        == expected["break_mean_hm"]
        == "01:04"
    )
    assert prod.shifts_gte_6h == expected["ge360"] == 80
    assert prod.shifts_gte_6h30_fixed == expected["ge390"] == 51
    assert prod.shifts_gte_7h == expected["ge420"] == 10
    assert prod.shifts_lt_6h == expected["lt360"] == 24
    assert prod.shifts_lt_4h == expected["lt240"] == 9

    safety = reconciled.hub_safety
    assert safety.provenance is SpeedingProvenance.EXACT_SHIFT
    assert safety.total_speeding_seconds == expected["speed_seconds"] == 8_880
    assert (
        safety.total_speed_tracked_seconds == expected["tracked_seconds"] == 2_205_660
    )
    assert safety.pooled_speeding_pct is not None
    assert (
        f"{round_half_up_pct(safety.pooled_speeding_pct, 2)}%"
        == expected["pooled_display"]
    )

    # 5 blank-duty shifts flagged GREEN_BLUE (Duty log incomplete), ZERO false Yellow!
    duty_issues = [
        i for i in reconciled.green_blue_issues if i.code == "DUTY_LOG_INCOMPLETE"
    ]
    assert len(duty_issues) == 5

    # 18 active+archived CSV 1 rows VALIDATED (with covered_row_fingerprint), 20 zero-shift SKIPPED
    validated_c1 = [
        v
        for v in reconciled.driver_validations
        if v.validation_result is SummaryValidationResult.VALIDATED
    ]
    skipped_c1 = [
        v
        for v in reconciled.driver_validations
        if v.validation_result is SummaryValidationResult.SKIPPED
    ]
    assert len(validated_c1) == 18
    assert len(skipped_c1) == 20
    assert all(
        s.covered_row_fingerprint is not None
        for s in reconciled.driver_summaries
        if s.validation_result is SummaryValidationResult.VALIDATED
    )

    # 14 computable CSV 3 rows VALIDATED, 1 non-computable metadata row UNVALIDATED
    validated_c3 = [
        h
        for h in reconciled.hub_summaries
        if h.validation_result is SummaryValidationResult.VALIDATED
    ]
    assert len(validated_c3) == 14

    # Zero canary leakage across entire reconciled proposal
    all_text = "\n".join(_walk_strings(reconciled))
    for canary in CANARY_TOKENS:
        assert canary not in all_text

    # Zero DB writes & zero default seeding
    async with session_factory() as session:
        counts_after = await _table_counts(session)
    assert counts_after == counts_before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("delta_min", "expect_yellow"),
    [
        (-3, True),
        (-2, False),
        (-1, False),
        (1, False),
        (2, False),
        (3, True),
    ],
)
async def test_reconcile_duration_tolerance_boundaries_symmetric(
    session_factory: async_sessionmaker[AsyncSession],
    delta_min: int,
    expect_yellow: bool,
) -> None:
    async with session_factory() as session:
        await _seed_fixture_roster(session, seed_archived_d18=True)
        await session.commit()

    drivers_bytes = DRIVERS_CSV.read_bytes()
    shifts_bytes = SHIFTS_CSV.read_bytes()
    hub_bytes = HUB_CSV.read_bytes()

    # D01 exact total drive is 36:28; Hub exact total drive is 631:10
    mut_drivers = _mutate_csv1_cell(
        drivers_bytes,
        samsara_driver_id="D01",
        column_name="Total drive time (HH:MM)",
        new_value=_shift_hm("36:28", delta_min),
    )
    mut_hub = _mutate_csv3_metric(
        hub_bytes,
        metric_name="Total drive time (HH:MM)",
        new_value=_shift_hm("631:10", delta_min),
    )

    reconciled = await resolve_and_reconcile_import_proposal(
        [
            RawCsvUpload("drivers.csv", mut_drivers),
            RawCsvUpload("shifts.csv", shifts_bytes),
            RawCsvUpload("hub.csv", mut_hub),
        ],
        auth_context=_MGR,
        selected_window=FIXTURE_WINDOW,
        session_factory=session_factory,
    )

    assert reconciled.red_count == 0
    d01_status = next(
        v for v in reconciled.driver_validations if v.source_identity_key == "id:D01"
    )
    hub_drive_row = next(
        h
        for h in reconciled.hub_summaries
        if h.metric_name == "Total drive time (HH:MM)"
    )

    if expect_yellow:
        assert reconciled.highest_severity is PreviewSeverity.YELLOW
        assert reconciled.requires_yellow_ack is True
        assert d01_status.validation_result is SummaryValidationResult.MISMATCHED
        assert d01_status.speed_bridge_eligible is False
        assert hub_drive_row.validation_result is SummaryValidationResult.MISMATCHED

        c1_issue = next(
            i
            for i in reconciled.yellow_issues
            if i.source is CsvFileKind.DRIVER_SUMMARY
            and i.driver_or_shift_alias == "Fixture Driver 01"
            and i.field_name == "total_drive_time"
        )
        assert c1_issue.code == "summary_duration_mismatch"
        assert c1_issue.expected_value == _shift_hm("36:28", delta_min)
        assert c1_issue.computed_value == "36:28"
        assert c1_issue.delta_value == f"{-delta_min:+d}"
        assert c1_issue.unit == "min"
        assert c1_issue.physical_row == 2

        c3_issue = next(
            i
            for i in reconciled.yellow_issues
            if i.source is CsvFileKind.HUB_SUMMARY
            and i.field_name == "Total drive time (HH:MM)"
        )
        assert c3_issue.code == "summary_duration_mismatch"
        assert c3_issue.expected_value == _shift_hm("631:10", delta_min)
        assert c3_issue.computed_value == "631:10"
        assert c3_issue.delta_value == f"{-delta_min:+d}"
        assert c3_issue.unit == "min"
    else:
        assert reconciled.yellow_count == 0
        assert reconciled.highest_severity is PreviewSeverity.GREEN_BLUE
        assert d01_status.validation_result is SummaryValidationResult.VALIDATED
        assert d01_status.speed_bridge_eligible is True
        assert hub_drive_row.validation_result is SummaryValidationResult.VALIDATED
        drift_issues = [
            i
            for i in reconciled.green_blue_issues
            if i.code == "summary_rounding_drift"
        ]
        assert any(i.source is CsvFileKind.DRIVER_SUMMARY for i in drift_issues)
        assert any(i.source is CsvFileKind.HUB_SUMMARY for i in drift_issues)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("delta_pp", "expect_yellow"),
    [
        (Decimal("-0.03"), True),
        (Decimal("-0.02"), False),
        (Decimal("-0.01"), False),
        (Decimal("0.01"), False),
        (Decimal("0.02"), False),
        (Decimal("0.03"), True),
    ],
)
async def test_reconcile_percent_tolerance_boundaries_symmetric(
    session_factory: async_sessionmaker[AsyncSession],
    delta_pp: Decimal,
    expect_yellow: bool,
) -> None:
    async with session_factory() as session:
        await _seed_fixture_roster(session, seed_archived_d18=True)
        await session.commit()

    drivers_bytes = DRIVERS_CSV.read_bytes()
    shifts_bytes = SHIFTS_CSV.read_bytes()
    hub_bytes = HUB_CSV.read_bytes()

    # D01 exact pooled speeding is 0.42%; Hub exact pooled speeding is 0.40%
    new_d01_pct = f"{Decimal('0.42') + delta_pp:.2f}%"
    new_hub_pct = f"{Decimal('0.40') + delta_pp:.2f}%"
    mut_drivers = _mutate_csv1_cell(
        drivers_bytes,
        samsara_driver_id="D01",
        column_name="Avg speeding percentage (pooled)",
        new_value=new_d01_pct,
    )
    mut_hub = _mutate_csv3_metric(
        hub_bytes,
        metric_name="Avg speeding percentage (pooled)",
        new_value=new_hub_pct,
    )

    reconciled = await resolve_and_reconcile_import_proposal(
        [
            RawCsvUpload("drivers.csv", mut_drivers),
            RawCsvUpload("shifts.csv", shifts_bytes),
            RawCsvUpload("hub.csv", mut_hub),
        ],
        auth_context=_MGR,
        selected_window=FIXTURE_WINDOW,
        session_factory=session_factory,
    )

    assert reconciled.red_count == 0
    d01_status = next(
        v for v in reconciled.driver_validations if v.source_identity_key == "id:D01"
    )
    hub_spd_row = next(
        h
        for h in reconciled.hub_summaries
        if h.metric_name == "Avg speeding percentage (pooled)"
    )

    if expect_yellow:
        assert reconciled.highest_severity is PreviewSeverity.YELLOW
        assert d01_status.validation_result is SummaryValidationResult.MISMATCHED
        assert d01_status.speed_bridge_eligible is False
        assert hub_spd_row.validation_result is SummaryValidationResult.MISMATCHED
        assert any(
            i.code == "summary_percent_mismatch"
            and i.source is CsvFileKind.DRIVER_SUMMARY
            and i.unit == "pp"
            for i in reconciled.yellow_issues
        )
        assert any(
            i.code == "summary_percent_mismatch"
            and i.source is CsvFileKind.HUB_SUMMARY
            and i.unit == "pp"
            for i in reconciled.yellow_issues
        )
    else:
        assert reconciled.yellow_count == 0
        assert reconciled.highest_severity is PreviewSeverity.GREEN_BLUE
        assert d01_status.validation_result is SummaryValidationResult.VALIDATED
        assert hub_spd_row.validation_result is SummaryValidationResult.VALIDATED
        assert any(
            i.code == "summary_rounding_drift" and i.unit == "pp"
            for i in reconciled.green_blue_issues
        )


@pytest.mark.asyncio
async def test_reconcile_integer_count_mismatch_zero_tolerance_invalidates_bridge(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        await _seed_fixture_roster(session, seed_archived_d18=True)
        await session.commit()

    # Mutate D01 shift count 6 -> 5 (off by 1)
    mut_drivers = _mutate_csv1_cell(
        DRIVERS_CSV.read_bytes(),
        samsara_driver_id="D01",
        column_name="Total shifts worked",
        new_value="5",
    )
    reconciled = await resolve_and_reconcile_import_proposal(
        [
            RawCsvUpload("drivers.csv", mut_drivers),
            RawCsvUpload("shifts.csv", SHIFTS_CSV.read_bytes()),
            RawCsvUpload("hub.csv", HUB_CSV.read_bytes()),
        ],
        auth_context=_MGR,
        selected_window=FIXTURE_WINDOW,
        session_factory=session_factory,
    )
    assert reconciled.red_count == 0
    assert reconciled.highest_severity is PreviewSeverity.YELLOW
    d01_status = next(
        v for v in reconciled.driver_validations if v.source_identity_key == "id:D01"
    )
    assert d01_status.validation_result is SummaryValidationResult.MISMATCHED
    assert d01_status.speed_bridge_eligible is False
    cnt_issue = next(
        i
        for i in reconciled.yellow_issues
        if i.code == "summary_count_mismatch"
        and i.driver_or_shift_alias == "Fixture Driver 01"
    )
    assert cnt_issue.expected_value == "5"
    assert cnt_issue.computed_value == "6"
    assert cnt_issue.delta_value == "+1"
    assert cnt_issue.unit == "count"


@pytest.mark.asyncio
async def test_reconcile_historical_csv2_1min_correction_yellow_before_after_and_partial_overlay(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        session.add_all(
            [
                DriverProfileORM(
                    name="Avery", shift_type="Morning", status="Active", roster_order=0
                ),
                DriverProfileORM(
                    name="Taylor",
                    shift_type="Afternoon",
                    status="Active",
                    roster_order=1,
                ),
            ]
        )
        batch = SamsaraImportBatchORM(
            status="committed",
            window_start_date=date(2026, 12, 10),
            window_end_date=date(2026, 12, 11),
            source_basenames_json=["orig.csv"],
            file_sha256_hashes_json={"orig.csv": "1" * 64},
            content_set_digest=compute_batch_source_digest(["1" * 64]),
            preview_digest="2" * 64,
            actor="fleet.manager@example.com",
            committed_at=datetime(2026, 12, 12, 10, 0, tzinfo=UTC),
        )
        session.add(batch)
        await session.flush()

        ident_a = CanonicalDriverIdentity.for_scheduler("Avery")
        ident_t = CanonicalDriverIdentity.for_scheduler("Taylor")
        # Avery shift S-A1 (driving=06:15 = 22500s) + Taylor untouched shift S-T1 (driving=06:30 = 23400s)
        session.add_all(
            [
                SamsaraShiftRecordORM(
                    canonical_driver_key=ident_a.canonical_key,
                    shift_date=date(2026, 12, 10),
                    on_duty_start_at=datetime(2026, 12, 10, 14, 0, tzinfo=UTC),
                    first_drive_departure_at=datetime(2026, 12, 10, 14, 5, tzinfo=UTC),
                    last_drive_return_at=datetime(2026, 12, 10, 21, 0, tzinfo=UTC),
                    off_duty_at=datetime(2026, 12, 10, 21, 5, tzinfo=UTC),
                    driving_seconds=22500,
                    break_seconds=1800,
                    speeding_seconds=60,
                    on_duty_seconds=24300,
                    speed_tracked_seconds=22000,
                    displayed_speeding_pct=Decimal("0.27"),
                    samsara_shift_id="S-A1",
                    natural_shift_key=f"{ident_a.canonical_key}|sid:S-A1",
                    source_import_batch_id=int(batch.id),
                    last_updated_batch_id=int(batch.id),
                    version=1,
                ),
                SamsaraShiftRecordORM(
                    canonical_driver_key=ident_t.canonical_key,
                    shift_date=date(2026, 12, 11),
                    on_duty_start_at=datetime(2026, 12, 11, 22, 30, tzinfo=UTC),
                    first_drive_departure_at=datetime(2026, 12, 11, 22, 35, tzinfo=UTC),
                    last_drive_return_at=datetime(2026, 12, 12, 5, 30, tzinfo=UTC),
                    off_duty_at=datetime(2026, 12, 12, 5, 35, tzinfo=UTC),
                    driving_seconds=23400,
                    break_seconds=1800,
                    speeding_seconds=60,
                    on_duty_seconds=25200,
                    speed_tracked_seconds=23000,
                    displayed_speeding_pct=Decimal("0.26"),
                    samsara_shift_id="S-T1",
                    natural_shift_key=f"{ident_t.canonical_key}|sid:S-T1",
                    source_import_batch_id=int(batch.id),
                    last_updated_batch_id=int(batch.id),
                    version=1,
                ),
            ]
        )
        await session.commit()

    # Partial upload containing ONLY Avery's S-A1 corrected by +1 minute (06:15 -> 06:16 = 22560s)!
    # Taylor's untouched shift S-T1 is NOT in this file and MUST be preserved in the overlay!
    csv_bytes = _make_csv_bytes(
        _CSV2_HEADERS,
        [
            [
                "Avery",
                "2026-12-10",
                "06:00",
                "06:05",
                "13:00",
                "13:05",
                "06:16",
                "06:45",
                "00:30",
                "00:01",
                "0.27%",
                "No",
                "DROP_ORIGIN_CANARY",
                "DROP_DESTINATION_CANARY",
                "",
                "",
                "S-A1",
                "06:06:40",
            ]
        ],
    )
    win = DateWindow(start_date=date(2026, 12, 10), end_date=date(2026, 12, 11))

    statements, listener = _attach_sql_recorder(db_engine)
    try:
        reconciled = await resolve_and_reconcile_import_proposal(
            [RawCsvUpload("partial_correction.csv", csv_bytes)],
            auth_context=_MGR,
            selected_window=win,
            session_factory=session_factory,
        )
        _assert_no_write_sql(statements)
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", listener)

    assert reconciled.red_count == 0
    assert reconciled.highest_severity is PreviewSeverity.YELLOW
    assert reconciled.requires_yellow_ack is True

    # Overlay has BOTH Avery's corrected shift (22560s) AND Taylor's untouched shift (23400s)
    assert len(reconciled.accepted_shifts_in_window) == 2
    assert reconciled.hub_productivity.raw_total_driving_seconds == 22560 + 23400
    avery_overlay = next(
        s for s in reconciled.accepted_shifts_in_window if s.samsara_shift_id == "S-A1"
    )
    assert avery_overlay.driving_seconds == 22560
    assert avery_overlay.version == 2

    # Yellow HISTORICAL_SHIFT_MODIFIED has explicit Before -> After deltas (0 tolerance!)
    mod_issue = next(
        i for i in reconciled.yellow_issues if i.code == "HISTORICAL_SHIFT_MODIFIED"
    )
    assert "Before -> After" in mod_issue.reason
    assert mod_issue.expected_value is not None
    assert "06:15:00" in mod_issue.expected_value
    assert mod_issue.computed_value is not None
    assert "06:16:00" in mod_issue.computed_value
    assert mod_issue.delta_value is not None
    assert "+60s" in mod_issue.delta_value
    assert mod_issue.unit == "seconds"
    assert mod_issue.source is CsvFileKind.SHIFT_RECORDS


@pytest.mark.asyncio
async def test_reconcile_mixed_red_yellow_green_highest_severity_controls(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        await _seed_fixture_roster(session, seed_archived_d18=False)
        await session.commit()

    # Mix: D18 unmapped (RED) + D01 drive mismatch by +5 min (YELLOW) + 5 blank duty rows (GREEN_BLUE)
    mut_drivers = _mutate_csv1_cell(
        DRIVERS_CSV.read_bytes(),
        samsara_driver_id="D01",
        column_name="Total drive time (HH:MM)",
        new_value=_shift_hm("36:28", 5),
    )
    uploads = [
        RawCsvUpload("drivers.csv", mut_drivers),
        RawCsvUpload("shifts.csv", SHIFTS_CSV.read_bytes()),
        RawCsvUpload("hub.csv", HUB_CSV.read_bytes()),
    ]

    # Step 1: Mixed Red + Yellow + Green/Blue -> RED wins, blocked!
    mixed = await resolve_and_reconcile_import_proposal(
        uploads,
        auth_context=_MGR,
        selected_window=FIXTURE_WINDOW,
        session_factory=session_factory,
    )
    assert mixed.red_count > 0
    assert mixed.yellow_count > 0
    assert mixed.green_blue_count > 0
    assert mixed.highest_severity is PreviewSeverity.RED
    assert mixed.is_blocked is True
    assert mixed.requires_yellow_ack is False

    # Step 2: Resolve RED (archive D18) -> remaining YELLOW now controls!
    after_red_fixed = await resolve_and_reconcile_import_proposal(
        uploads,
        auth_context=_MGR,
        selected_window=FIXTURE_WINDOW,
        identity_decisions=[
            IdentityDecision(
                source_identity_key="id:D18",
                action=IdentityResolutionAction.ARCHIVE,
                archived_display_label="Fixture Driver 18",
                external_samsara_id="D18",
            )
        ],
        session_factory=session_factory,
    )
    assert after_red_fixed.red_count == 0
    assert after_red_fixed.yellow_count > 0
    assert after_red_fixed.highest_severity is PreviewSeverity.YELLOW
    assert after_red_fixed.is_blocked is False
    assert after_red_fixed.requires_yellow_ack is True


@pytest.mark.asyncio
async def test_reconcile_csv1_speed_bridge_usable_still_yellow_and_invalidations(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        await _seed_fixture_roster(session, seed_archived_d18=True)
        await session.commit()

    drivers_bytes = DRIVERS_CSV.read_bytes()
    shifts_no_tracked = _strip_csv_column(
        SHIFTS_CSV.read_bytes(), "Speed-tracked driving duration (HH:MM)"
    )
    hub_bytes = HUB_CSV.read_bytes()

    # 1. Missing speed_tracked_seconds WITH valid CSV 1 -> usable bridge AND Yellow STILL raised!
    bridged = await resolve_and_reconcile_import_proposal(
        [
            RawCsvUpload("drivers.csv", drivers_bytes),
            RawCsvUpload("shifts.csv", shifts_no_tracked),
            RawCsvUpload("hub.csv", hub_bytes),
        ],
        auth_context=_MGR,
        selected_window=FIXTURE_WINDOW,
        session_factory=session_factory,
    )
    assert bridged.red_count == 0
    assert bridged.highest_severity is PreviewSeverity.YELLOW
    assert bridged.requires_yellow_ack is True
    assert bridged.hub_safety.provenance is SpeedingProvenance.UNAVAILABLE

    d01_key = CanonicalDriverIdentity.for_scheduler("Fixture Driver 01").canonical_key
    d01_safety = bridged.driver_safety_by_key[d01_key]
    assert d01_safety.provenance is SpeedingProvenance.VALIDATED_CSV1_BRIDGE
    assert d01_safety.pooled_speeding_pct == pytest.approx(0.42)
    assert any(
        i.code == "MISSING_SPEED_TRACKED_DENOMINATOR_BRIDGED"
        and i.driver_or_shift_alias == "Fixture Driver 01"
        for i in bridged.yellow_issues
    )
    # D01 has a blank-duty shift (S001) that ALSO lacks speed-tracked duration:
    # BOTH GREEN_BLUE DUTY_LOG_INCOMPLETE and YELLOW missing tracked speed are raised!
    assert any(
        i.code == "DUTY_LOG_INCOMPLETE"
        and i.driver_or_shift_alias == "Fixture Driver 01"
        for i in bridged.green_blue_issues
    )

    # 2. Invalidation A: Mutate 1 shift (S001 of D01) drive time by +10 min -> bridge invalidated!
    shifts_mut_drive = _mutate_csv2_shift_cell(
        shifts_no_tracked,
        shift_id="S001",
        column_name="Total driving duration (HH:MM)",
        new_value="06:45",
    )
    inv_mut = await resolve_and_reconcile_import_proposal(
        [
            RawCsvUpload("drivers.csv", drivers_bytes),
            RawCsvUpload("shifts.csv", shifts_mut_drive),
        ],
        auth_context=_MGR,
        selected_window=FIXTURE_WINDOW,
        session_factory=session_factory,
    )
    assert (
        inv_mut.driver_safety_by_key[d01_key].provenance
        is SpeedingProvenance.UNAVAILABLE
    )
    assert inv_mut.driver_safety_by_key[d01_key].pooled_speeding_pct is None
    assert any(
        i.code == "MISSING_SPEED_TRACKED_DENOMINATOR_UNAVAILABLE"
        and i.driver_or_shift_alias == "Fixture Driver 01"
        for i in inv_mut.yellow_issues
    )

    # 3. Invalidation B: Remove 1 shift row (S001 of D01) -> count mismatch -> bridge invalidated!
    shifts_dropped = _drop_csv2_shift(shifts_no_tracked, shift_id="S001")
    inv_drop = await resolve_and_reconcile_import_proposal(
        [
            RawCsvUpload("drivers.csv", drivers_bytes),
            RawCsvUpload("shifts.csv", shifts_dropped),
        ],
        auth_context=_MGR,
        selected_window=FIXTURE_WINDOW,
        session_factory=session_factory,
    )
    assert (
        inv_drop.driver_safety_by_key[d01_key].provenance
        is SpeedingProvenance.UNAVAILABLE
    )

    # 4. Invalidation C: Shift window by 1 day (Dec 10..Dec 22) -> membership mismatch -> bridge invalidated!
    shifted_window = DateWindow(
        start_date=date(2026, 12, 10), end_date=date(2026, 12, 22)
    )
    inv_win = await resolve_and_reconcile_import_proposal(
        [
            RawCsvUpload("drivers.csv", drivers_bytes),
            RawCsvUpload("shifts.csv", shifts_no_tracked),
        ],
        auth_context=_MGR,
        selected_window=shifted_window,
        session_factory=session_factory,
    )
    d02_key = CanonicalDriverIdentity.for_scheduler("Fixture Driver 02").canonical_key
    # D02 had a shift on Dec 9, excluded by shifted window -> count 5 != 6 -> bridge invalidated!
    assert (
        inv_win.driver_safety_by_key[d02_key].provenance
        is SpeedingProvenance.UNAVAILABLE
    )

    # 5. Invalidation D: Omit selected_window (None) -> no explicit window -> bridge withheld!
    inv_no_win = await resolve_and_reconcile_import_proposal(
        [
            RawCsvUpload("drivers.csv", drivers_bytes),
            RawCsvUpload("shifts.csv", shifts_no_tracked),
        ],
        auth_context=_MGR,
        selected_window=None,
        session_factory=session_factory,
    )
    assert (
        inv_no_win.driver_safety_by_key[d01_key].provenance
        is SpeedingProvenance.UNAVAILABLE
    )
    assert any(
        i.code == "SUMMARY_REPORTING_WINDOW_MISSING" for i in inv_no_win.yellow_issues
    )


@pytest.mark.asyncio
async def test_reconcile_csv3_mismatch_preserves_csv2_and_csv1_and_skip_raises_yellow(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        await _seed_fixture_roster(session, seed_archived_d18=True)
        await session.commit()

    # Part A: Material CSV 3 mismatch (Total shifts 104 -> 99) NEVER alters CSV 2 or invalidates CSV 1!
    mut_hub = _mutate_csv3_metric(
        HUB_CSV.read_bytes(),
        metric_name="Total shifts (shift began Dec 9-22)",
        new_value="99",
    )
    csv3_bad = await resolve_and_reconcile_import_proposal(
        [
            RawCsvUpload("drivers.csv", DRIVERS_CSV.read_bytes()),
            RawCsvUpload("shifts.csv", SHIFTS_CSV.read_bytes()),
            RawCsvUpload("hub.csv", mut_hub),
        ],
        auth_context=_MGR,
        selected_window=FIXTURE_WINDOW,
        session_factory=session_factory,
    )
    assert csv3_bad.red_count == 0
    assert csv3_bad.highest_severity is PreviewSeverity.YELLOW
    assert csv3_bad.hub_productivity.total_shifts == 104
    assert csv3_bad.hub_productivity.raw_total_driving_seconds == 2_272_200
    c3_issue = next(
        i for i in csv3_bad.yellow_issues if i.source is CsvFileKind.HUB_SUMMARY
    )
    assert c3_issue.expected_value == "99"
    assert c3_issue.computed_value == "104"
    assert c3_issue.delta_value == "+5"
    assert c3_issue.unit == "count"

    # All 18 CSV 1 driver rows remain independently VALIDATED!
    validated_c1 = [
        v
        for v in csv3_bad.driver_validations
        if v.validation_result is SummaryValidationResult.VALIDATED
    ]
    assert len(validated_c1) == 18
    assert all(v.speed_bridge_eligible for v in validated_c1)

    # Part B: Manager SKIP on shift-bearing D01 creates material CSV 1 & CSV 3 differences -> YELLOW!
    skip_d01 = await resolve_and_reconcile_import_proposal(
        list(_load_fixture_uploads()),
        auth_context=_MGR,
        selected_window=FIXTURE_WINDOW,
        identity_decisions=[
            IdentityDecision(
                source_identity_key="id:D01",
                action=IdentityResolutionAction.SKIP,
            )
        ],
        session_factory=session_factory,
    )
    assert skip_d01.red_count == 0
    assert skip_d01.highest_severity is PreviewSeverity.YELLOW
    assert skip_d01.requires_yellow_ack is True
    assert skip_d01.hub_productivity.total_shifts == 98  # 104 - 6 skipped shifts
    assert any(
        i.code == "SKIPPED_DRIVER_SUMMARY_IMPACT"
        and i.source is CsvFileKind.DRIVER_SUMMARY
        and i.driver_or_shift_alias == "Fixture Driver 01"
        for i in skip_d01.yellow_issues
    )
    assert any(
        i.code == "summary_count_mismatch"
        and i.source is CsvFileKind.HUB_SUMMARY
        and i.delta_value == "-6"
        for i in skip_d01.yellow_issues
    )
    # Pure `reconcile_import_proposal(proposal)` produces identical counts/severity!
    pure_reconciled = reconcile_import_proposal(skip_d01.proposal)
    assert pure_reconciled.yellow_count == skip_d01.yellow_count
    assert pure_reconciled.highest_severity is PreviewSeverity.YELLOW


@pytest.mark.asyncio
async def test_reconcile_verifier_counterexamples_untouched_zero_tracked_and_red_rejected_row(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Pins the 3 counterexamples from #246:
    1. Clean green-only partial upload for Taylor is NOT polluted by untouched Avery's
       pre-existing DB shift that lacks `speed_tracked_seconds`.
    2. Uploading a shift with `speed_tracked_seconds == 0` ("00:00") STILL raises Yellow.
    3. A shift row rejected at shift-matching with RED (changed anchor) AND missing
       `speed_tracked_seconds` preserves its Yellow diagnostic instead of silently dropping it.
    """
    async with session_factory() as session:
        session.add_all(
            [
                DriverProfileORM(
                    name="Avery", shift_type="Morning", status="Active", roster_order=0
                ),
                DriverProfileORM(
                    name="Taylor",
                    shift_type="Afternoon",
                    status="Active",
                    roster_order=1,
                ),
                DriverProfileORM(
                    name="Morgan",
                    shift_type="Morning",
                    status="Active",
                    roster_order=2,
                ),
            ]
        )
        batch = SamsaraImportBatchORM(
            status="committed",
            window_start_date=date(2026, 12, 10),
            window_end_date=date(2026, 12, 11),
            source_basenames_json=["orig.csv"],
            file_sha256_hashes_json={"orig.csv": "9" * 64},
            content_set_digest=compute_batch_source_digest(["9" * 64]),
            preview_digest="8" * 64,
            actor="fleet.manager@example.com",
            committed_at=datetime(2026, 12, 12, 10, 0, tzinfo=UTC),
        )
        session.add(batch)
        await session.flush()

        ident_a = CanonicalDriverIdentity.for_scheduler("Avery")
        ident_m = CanonicalDriverIdentity.for_scheduler("Morgan")
        # Avery has an existing Dec 10 shift with speed_tracked_seconds=None.
        # Morgan has an existing Dec 10 ID-less shift WITH speed_tracked_seconds=22000.
        morgan_nat_key = compute_natural_shift_key(
            driver_identity=ident_m,
            shift_date=date(2026, 12, 10),
            on_duty_start_utc=datetime(2026, 12, 10, 14, 0, tzinfo=UTC),
            first_drive_departure_utc=datetime(2026, 12, 10, 14, 5, tzinfo=UTC),
            last_drive_return_utc=datetime(2026, 12, 10, 20, 30, tzinfo=UTC),
            off_duty_utc=datetime(2026, 12, 10, 20, 35, tzinfo=UTC),
            samsara_shift_id=None,
        )
        session.add_all(
            [
                SamsaraShiftRecordORM(
                    canonical_driver_key=ident_a.canonical_key,
                    shift_date=date(2026, 12, 10),
                    on_duty_start_at=datetime(2026, 12, 10, 14, 0, tzinfo=UTC),
                    first_drive_departure_at=datetime(2026, 12, 10, 14, 5, tzinfo=UTC),
                    last_drive_return_at=datetime(2026, 12, 10, 20, 30, tzinfo=UTC),
                    off_duty_at=datetime(2026, 12, 10, 20, 35, tzinfo=UTC),
                    driving_seconds=22500,
                    break_seconds=1800,
                    speeding_seconds=60,
                    on_duty_seconds=24300,
                    speed_tracked_seconds=None,
                    samsara_shift_id="S-A-UNTRACKED",
                    natural_shift_key=f"{ident_a.canonical_key}|sid:S-A-UNTRACKED",
                    source_import_batch_id=int(batch.id),
                    last_updated_batch_id=int(batch.id),
                    version=1,
                ),
                SamsaraShiftRecordORM(
                    canonical_driver_key=ident_m.canonical_key,
                    shift_date=date(2026, 12, 10),
                    on_duty_start_at=datetime(2026, 12, 10, 14, 0, tzinfo=UTC),
                    first_drive_departure_at=datetime(2026, 12, 10, 14, 5, tzinfo=UTC),
                    last_drive_return_at=datetime(2026, 12, 10, 20, 30, tzinfo=UTC),
                    off_duty_at=datetime(2026, 12, 10, 20, 35, tzinfo=UTC),
                    driving_seconds=22500,
                    break_seconds=1800,
                    speeding_seconds=60,
                    on_duty_seconds=24300,
                    speed_tracked_seconds=22000,
                    samsara_shift_id=None,
                    natural_shift_key=morgan_nat_key,
                    source_import_batch_id=int(batch.id),
                    last_updated_batch_id=int(batch.id),
                    version=1,
                ),
            ]
        )
        await session.commit()

    win = DateWindow(start_date=date(2026, 12, 10), end_date=date(2026, 12, 11))

    # Counterexample 1: Clean green-only upload for Taylor must NOT trigger Yellow for untouched Avery!
    taylor_clean = _make_csv_bytes(
        _CSV2_HEADERS,
        [
            [
                "Taylor",
                "2026-12-11",
                "14:30",
                "14:35",
                "21:00",
                "21:05",
                "06:25",
                "06:35",
                "00:30",
                "00:01",
                "0.26%",
                "No",
                "DROP_ORIGIN_CANARY",
                "DROP_DESTINATION_CANARY",
                "",
                "",
                "S-T-CLEAN",
                "06:20",
            ]
        ],
    )
    res_clean = await resolve_and_reconcile_import_proposal(
        [RawCsvUpload("taylor_clean.csv", taylor_clean)],
        auth_context=_MGR,
        selected_window=win,
        session_factory=session_factory,
    )
    assert res_clean.red_count == 0
    assert res_clean.yellow_count == 0, f"Unexpected Yellow: {res_clean.yellow_issues}"
    assert res_clean.requires_yellow_ack is False
    # Avery's safety provenance is STILL accurately computed in `driver_safety_by_key`!
    assert (
        res_clean.driver_safety_by_key[ident_a.canonical_key].provenance
        is SpeedingProvenance.UNAVAILABLE
    )
    assert (
        res_clean.driver_safety_by_key[
            CanonicalDriverIdentity.for_scheduler("Taylor").canonical_key
        ].provenance
        is SpeedingProvenance.EXACT_SHIFT
    )

    # Counterexample 2: Zero speed_tracked_seconds ("00:00") -> UNAVAILABLE -> MUST raise Yellow!
    taylor_zero_tracked = _make_csv_bytes(
        _CSV2_HEADERS,
        [
            [
                "Taylor",
                "2026-12-11",
                "14:30",
                "14:35",
                "21:00",
                "21:05",
                "06:00",
                "06:35",
                "00:30",
                "00:00",
                "0.00%",
                "No",
                "DROP_ORIGIN_CANARY",
                "DROP_DESTINATION_CANARY",
                "",
                "",
                "S-T-ZERO",
                "00:00",
            ]
        ],
    )
    res_zero = await resolve_and_reconcile_import_proposal(
        [RawCsvUpload("taylor_zero_tracked.csv", taylor_zero_tracked)],
        auth_context=_MGR,
        selected_window=win,
        session_factory=session_factory,
    )
    assert res_zero.red_count == 0
    assert res_zero.highest_severity is PreviewSeverity.YELLOW
    assert res_zero.requires_yellow_ack is True
    assert (
        res_zero.driver_safety_by_key[
            CanonicalDriverIdentity.for_scheduler("Taylor").canonical_key
        ].provenance
        is SpeedingProvenance.UNAVAILABLE
    )
    assert any(
        i.code == "MISSING_SPEED_TRACKED_DENOMINATOR_UNAVAILABLE"
        and i.driver_or_shift_alias == "Taylor"
        for i in res_zero.yellow_issues
    )

    # Counterexample 3: Morgan's overlapping ID-less shift fails shift-matching with RED
    # (changed start anchor) AND has blank Speed-tracked duration -> BOTH RED and YELLOW preserved!
    morgan_red_yellow = _make_csv_bytes(
        _CSV2_HEADERS,
        [
            [
                "Morgan",
                "2026-12-10",
                "06:15",
                "06:20",
                "12:30",
                "12:35",
                "06:10",
                "06:20",
                "00:30",
                "00:01",
                "0.27%",
                "No",
                "DROP_ORIGIN_CANARY",
                "DROP_DESTINATION_CANARY",
                "",
                "",
                "",
                "",
            ]
        ],
    )
    res_red_yellow = await resolve_and_reconcile_import_proposal(
        [RawCsvUpload("morgan_conflict.csv", morgan_red_yellow)],
        auth_context=_MGR,
        selected_window=win,
        session_factory=session_factory,
    )
    assert res_red_yellow.highest_severity is PreviewSeverity.RED
    assert any(
        i.code == "CHANGED_SHIFT_ANCHOR_REQUIRES_DECISION"
        for i in res_red_yellow.red_issues
    )
    assert res_red_yellow.yellow_count > 0
    assert any(
        i.code == "MISSING_SPEED_TRACKED_DENOMINATOR"
        and i.driver_or_shift_alias == "Morgan"
        for i in res_red_yellow.yellow_issues
    )


# ==============================================================================
# 11. ROW 25c — RANKING IMPACT & FULL D-014h PREVIEW FINGERPRINT BINDING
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
            driver_name="Fixture Driver 01",
            driver_pin_verified=True,
            driver_pin_version=1,
        ),
    ],
)
async def test_preview_binding_fail_closed_rbac_before_any_sql(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    bad_auth: AuthContext | None,
) -> None:
    fake_state = AttrDict({SESSION_MANAGER_EMAIL_KEY: "fleet.manager@example.com"})
    monkeypatch.setattr(st, "session_state", fake_state, raising=False)

    _, shifts_up, _ = _load_fixture_uploads()
    statements, listener = _attach_sql_recorder(db_engine)
    try:
        async with session_factory() as session:
            statements.clear()
            with pytest.raises(AuthorizationError):
                await build_samsara_import_preview_in_session(
                    session,
                    [shifts_up],
                    auth_context=bad_auth,
                    selected_window=FIXTURE_WINDOW,
                    as_of_date=date(2026, 12, 22),
                )
            assert statements == []

        with pytest.raises(AuthorizationError):
            await build_samsara_import_preview(
                [shifts_up],
                auth_context=bad_auth,
                selected_window=FIXTURE_WINDOW,
                as_of_date=date(2026, 12, 22),
                session_factory=session_factory,
            )
        assert statements == []
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", listener)


@pytest.mark.asyncio
async def test_preview_before_after_ranking_impact_both_modes_bridge_and_zero_writes(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        await _seed_fixture_roster(
            session, include_inactive=True, seed_archived_d18=True
        )
        # Set 14-day lookback matching Dec 9..Dec 22 so both exact shifts and CSV 1
        # speed bridge can be evaluated over the exact reporting window.
        session.add(
            RankingPolicyConfigORM(
                id=1,
                lookback_days=14,
                min_performance_shifts=5,
                updated_by="fleet.manager@example.com",
            )
        )
        # Seed confidential manager notes across tables to prove ZERO canary leakage!
        d01_ident = CanonicalDriverIdentity.for_scheduler("Fixture Driver 01")
        session.add(
            DriverCoachingRecordORM(
                canonical_driver_key=d01_ident.canonical_key,
                coaching_date=date(2026, 12, 15),
                agreed_objectives="Maintain safe following distance",
                manager_notes="CANARY_MGR_NOTE_COACHING",
                created_by="fleet.manager@example.com",
                updated_by="fleet.manager@example.com",
            )
        )
        session.add(
            PerformanceExceptionORM(
                canonical_driver_key=d01_ident.canonical_key,
                shift_date=date(2026, 12, 12),
                category="vehicle_failure",
                is_excused=True,
                exclude_from_attendance=True,
                exclude_from_punctuality=False,
                exclude_from_drive_time=False,
                exclude_from_target_rate=False,
                exclude_from_incomplete_rate=False,
                notes="CANARY_MGR_NOTE_EXCEPTION",
                is_active=True,
                created_by="fleet.manager@example.com",
                updated_by="fleet.manager@example.com",
            )
        )
        session.add(
            CallOutRecordORM(
                week_of="2026-12-06",
                day_idx=4,
                day_label="Thu 10th",
                calendar_date="2026-12-10",
                vehicle="101",
                shift="Morning",
                driver="Fixture Driver 01",
                vacated_to_open=False,
                is_excused=True,
                incident_category="excused_sick",
                notes="CANARY_MGR_NOTE_CALLOUT",
            )
        )
        await session.commit()
        counts_before = await _table_counts(session)

    uploads = list(_load_fixture_uploads())

    statements, listener = _attach_sql_recorder(db_engine)
    try:
        bundle = await build_samsara_import_preview(
            uploads,
            auth_context=_MGR,
            selected_window=FIXTURE_WINDOW,
            as_of_date=date(2026, 12, 22),
            session_factory=session_factory,
        )
        _assert_no_write_sql(statements)
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", listener)

    assert isinstance(bundle, SamsaraImportPreviewBundle)
    preview = bundle.preview
    assert isinstance(preview, ImportPreviewResult)
    assert preview.red_count == 0
    assert preview.yellow_count == 0
    assert preview.highest_severity is PreviewSeverity.GREEN_BLUE
    assert preview.actor == "fleet.manager@example.com"
    assert preview.rule_version == SAMSARA_PREVIEW_RULE_VERSION
    assert len(preview.preview_fingerprint) == 64
    assert preview.covered_window == FIXTURE_WINDOW
    assert set(preview.file_kinds_present) == {
        CsvFileKind.DRIVER_SUMMARY,
        CsvFileKind.SHIFT_RECORDS,
        CsvFileKind.HUB_SUMMARY,
    }

    # Both modes present; archived D18 and inactive driver strictly excluded from rankings!
    legacy_entries = [e for e in preview.ranking_impact if e.mode == "legacy"]
    scorecard_entries = [e for e in preview.ranking_impact if e.mode == "scorecard"]
    assert len(legacy_entries) == 17
    assert len(scorecard_entries) == 17
    ranked_names = {e.driver_name for e in scorecard_entries}
    assert "Fixture Driver 18" not in ranked_names
    assert "Inactive Roster Driver" not in ranked_names

    # Legacy mode is 100% unchanged by Samsara shifts (before == after)
    for entry in legacy_entries:
        assert entry.before_rank == entry.after_rank
        assert entry.before_score == entry.after_score
        assert entry.before_tier == entry.after_tier

    # Scorecard mode moves from insufficient-data neutral 50.0 (0 shifts before) to real
    # differentiated scores & rank movement after overlaying the 104 shifts!
    assert all(e.before_score == pytest.approx(50.0) for e in scorecard_entries)
    assert any(
        e.after_score is not None and abs(e.after_score - 50.0) > 1.0
        for e in scorecard_entries
    )
    assert any(e.before_rank != e.after_rank for e in scorecard_entries)

    # Zero canary leakage (dropped addresses + confidential manager notes) in ImportPreviewResult!
    preview_strings = "\n".join(_walk_strings(preview))
    for canary in (
        *CANARY_TOKENS,
        "CANARY_MGR_NOTE_COACHING",
        "CANARY_MGR_NOTE_EXCEPTION",
        "CANARY_MGR_NOTE_CALLOUT",
    ):
        assert canary not in preview_strings

    # Zero DB writes & zero ranking_snapshots created during preview!
    async with session_factory() as session:
        counts_after = await _table_counts(session)
    assert counts_after == counts_before
    assert counts_after["ranking_snapshots"] == 0

    # Validated CSV 1 bridge vs mismatched CSV 1 summary in after-import scorecard ranking:
    shifts_no_tracked = _strip_csv_column(
        SHIFTS_CSV.read_bytes(), "Speed-tracked driving duration (HH:MM)"
    )
    bridged_bundle = await build_samsara_import_preview(
        [
            RawCsvUpload("drivers.csv", DRIVERS_CSV.read_bytes()),
            RawCsvUpload("shifts.csv", shifts_no_tracked),
        ],
        auth_context=_MGR,
        selected_window=FIXTURE_WINDOW,
        as_of_date=date(2026, 12, 22),
        session_factory=session_factory,
    )
    d01_bridged_snap = bridged_bundle.after_scorecard_snapshots["Fixture Driver 01"]
    d01_speed_contrib = next(
        c
        for c in d01_bridged_snap.metric_contributions
        if c.metric_key == SCORECARD_METRIC_POOLED_SPEEDING
    )
    assert d01_speed_contrib.status == "scored"
    assert (
        d01_speed_contrib.provenance == SpeedingProvenance.VALIDATED_CSV1_BRIDGE.value
    )

    # Mutate D01 total drive by +10 min -> CSV 1 row MISMATCHED -> NEVER supplies speeding score!
    mut_drivers = _mutate_csv1_cell(
        DRIVERS_CSV.read_bytes(),
        samsara_driver_id="D01",
        column_name="Total drive time (HH:MM)",
        new_value=_shift_hm("36:28", 10),
    )
    mismatched_bundle = await build_samsara_import_preview(
        [
            RawCsvUpload("drivers.csv", mut_drivers),
            RawCsvUpload("shifts.csv", shifts_no_tracked),
        ],
        auth_context=_MGR,
        selected_window=FIXTURE_WINDOW,
        as_of_date=date(2026, 12, 22),
        session_factory=session_factory,
    )
    d01_mismatch_snap = mismatched_bundle.after_scorecard_snapshots["Fixture Driver 01"]
    d01_mismatch_speed = next(
        c
        for c in d01_mismatch_snap.metric_contributions
        if c.metric_key == SCORECARD_METRIC_POOLED_SPEEDING
    )
    assert d01_mismatch_speed.status == MetricSkipReason.UNAVAILABLE.value
    assert d01_mismatch_speed.weighted_points == 0.0
    assert any(
        k == SCORECARD_METRIC_POOLED_SPEEDING
        for k, _ in d01_mismatch_snap.skipped_metrics
    )


@pytest.mark.asyncio
async def test_preview_fingerprint_invalidates_on_every_d014h_input_change(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Proves `preview_fingerprint` changes on EVERY D-014h bound input:
    1) actor, 2) source content, 3) IdentityDecision & ShiftMatchDecision,
    4) SamsaraShiftRecordORM version bump & SamsaraDriverMappingORM version bump,
    5) policy edit, 6) attendance change, 7) roster change,
    8) performance_exceptions add/edit/soft-delete, 9) window & as_of_date, 10) issue set.
    """
    async with session_factory() as session:
        session.add_all(
            [
                DriverProfileORM(
                    name="Avery", shift_type="Morning", status="Active", roster_order=0
                ),
                DriverProfileORM(
                    name="Taylor",
                    shift_type="Afternoon",
                    status="Active",
                    roster_order=1,
                ),
            ]
        )
        session.add(
            RankingPolicyConfigORM(
                id=1,
                lookback_days=14,
                driving_target_minutes=390,
                updated_by="fleet.manager@example.com",
            )
        )
        mapping = SamsaraDriverMappingORM(
            source_key="id:MAP_A",
            source_label="Avery Legacy",
            samsara_driver_id="MAP_A",
            scheduler_driver_name="Avery",
            archived_driver_id=None,
            actor="fleet.manager@example.com",
            version=1,
        )
        batch = SamsaraImportBatchORM(
            status="committed",
            window_start_date=date(2026, 12, 10),
            window_end_date=date(2026, 12, 10),
            source_basenames_json=["seed.csv"],
            file_sha256_hashes_json={"seed.csv": "7" * 64},
            content_set_digest=compute_batch_source_digest(["7" * 64]),
            preview_digest="6" * 64,
            actor="fleet.manager@example.com",
            committed_at=datetime(2026, 12, 11, 10, 0, tzinfo=UTC),
        )
        session.add_all([mapping, batch])
        await session.flush()

        ident_a = CanonicalDriverIdentity.for_scheduler("Avery")
        orig_nat_key = compute_natural_shift_key(
            driver_identity=ident_a,
            shift_date=date(2026, 12, 10),
            on_duty_start_utc=datetime(2026, 12, 10, 14, 0, tzinfo=UTC),
            first_drive_departure_utc=datetime(2026, 12, 10, 14, 5, tzinfo=UTC),
            last_drive_return_utc=datetime(2026, 12, 10, 20, 30, tzinfo=UTC),
            off_duty_utc=datetime(2026, 12, 10, 20, 35, tzinfo=UTC),
            samsara_shift_id=None,
        )
        seed_shift = SamsaraShiftRecordORM(
            canonical_driver_key=ident_a.canonical_key,
            shift_date=date(2026, 12, 10),
            on_duty_start_at=datetime(2026, 12, 10, 14, 0, tzinfo=UTC),
            first_drive_departure_at=datetime(2026, 12, 10, 14, 5, tzinfo=UTC),
            last_drive_return_at=datetime(2026, 12, 10, 20, 30, tzinfo=UTC),
            off_duty_at=datetime(2026, 12, 10, 20, 35, tzinfo=UTC),
            driving_seconds=22500,
            break_seconds=1800,
            speeding_seconds=60,
            on_duty_seconds=24300,
            speed_tracked_seconds=22000,
            samsara_shift_id=None,
            natural_shift_key=orig_nat_key,
            source_import_batch_id=int(batch.id),
            last_updated_batch_id=int(batch.id),
            version=1,
        )
        session.add(seed_shift)
        await session.commit()
        mapping_id = int(mapping.id)
        seed_shift_id = int(seed_shift.id)

    win = DateWindow(start_date=date(2026, 12, 10), end_date=date(2026, 12, 15))
    as_of = date(2026, 12, 15)

    def _base_upload(drive_hm: str = "06:10") -> RawCsvUpload:
        return RawCsvUpload(
            "shifts.csv",
            _make_csv_bytes(
                _CSV2_HEADERS,
                [
                    [
                        "Avery",
                        "2026-12-10",
                        "06:15",
                        "06:20",
                        "12:30",
                        "12:35",
                        drive_hm,
                        "06:20",
                        "00:30",
                        "00:01",
                        "0.27%",
                        "No",
                        "DROP_ORIGIN_CANARY",
                        "DROP_DESTINATION_CANARY",
                        "",
                        "",
                        "",
                        "06:00",
                    ],
                    [
                        "Mystery Driver",
                        "2026-12-12",
                        "14:30",
                        "14:35",
                        "21:00",
                        "21:05",
                        "06:25",
                        "06:35",
                        "00:30",
                        "00:01",
                        "0.26%",
                        "No",
                        "DROP_ORIGIN_CANARY",
                        "DROP_DESTINATION_CANARY",
                        "",
                        "MYST1",
                        "S-MYST1",
                        "06:20",
                    ],
                ],
            ),
        )

    base_id_decisions = [
        IdentityDecision(
            source_identity_key="id:MYST1",
            action=IdentityResolutionAction.MAP,
            target_scheduler_driver_name="Taylor",
        )
    ]
    base_match_decisions = [
        ShiftMatchDecision(
            incoming_row_key="shifts.csv:2",
            action="match_existing",
            target_logical_shift_key=orig_nat_key,
        )
    ]

    async def _fp(
        *,
        auth: AuthContext = _MGR,
        uploads: list[RawCsvUpload] | None = None,
        id_decisions: list[IdentityDecision] | None = None,
        match_decisions: list[ShiftMatchDecision] | None = None,
        window: DateWindow | None = win,
        cur_as_of: date = as_of,
    ) -> str:
        res = await build_samsara_import_preview(
            uploads if uploads is not None else [_base_upload()],
            auth_context=auth,
            selected_window=window,
            identity_decisions=id_decisions
            if id_decisions is not None
            else base_id_decisions,
            shift_match_decisions=match_decisions
            if match_decisions is not None
            else base_match_decisions,
            as_of_date=cur_as_of,
            session_factory=session_factory,
        )
        return res.preview.preview_fingerprint

    fp_base = await _fp()
    # Determinism check: identical state produces identical fingerprint
    assert await _fp() == fp_base

    # 1. Manager actor change
    other_mgr = AuthContext.manager("dispatch.lead@example.com")
    assert await _fp(auth=other_mgr) != fp_base

    # 2. Uploaded source content change
    assert await _fp(uploads=[_base_upload(drive_hm="06:11")]) != fp_base

    # 3. IdentityDecision & ShiftMatchDecision changes
    assert (
        await _fp(
            id_decisions=[
                IdentityDecision(
                    source_identity_key="id:MYST1",
                    action=IdentityResolutionAction.SKIP,
                )
            ]
        )
        != fp_base
    )
    assert (
        await _fp(
            match_decisions=[
                ShiftMatchDecision(
                    incoming_row_key="shifts.csv:2",
                    action="insert_new",
                )
            ]
        )
        != fp_base
    )

    # 9. Window and as_of_date changes
    assert (
        await _fp(
            window=DateWindow(start_date=date(2026, 12, 9), end_date=date(2026, 12, 15))
        )
        != fp_base
    )
    assert await _fp(cur_as_of=date(2026, 12, 16)) != fp_base

    # 10. Preview issue set change (adding a mismatched CSV 3 hub file)
    bad_hub = RawCsvUpload(
        "hub.csv",
        _make_csv_bytes(
            ["Metric", "Value", "Basis / note"],
            [["Total shifts", "99", "wrong total"]],
        ),
    )
    assert await _fp(uploads=[_base_upload(), bad_hub]) != fp_base

    # 4a. Concurrent edit/version bump on SamsaraShiftRecordORM
    async with session_factory() as session:
        sh = await session.get(SamsaraShiftRecordORM, seed_shift_id)
        assert sh is not None
        sh.version = 2
        await session.commit()
    fp_after_shift_ver = await _fp()
    assert fp_after_shift_ver != fp_base

    # 4b. Concurrent edit/version bump on SamsaraDriverMappingORM
    async with session_factory() as session:
        mp = await session.get(SamsaraDriverMappingORM, mapping_id)
        assert mp is not None
        mp.version = 2
        await session.commit()
    fp_after_map_ver = await _fp()
    assert fp_after_map_ver != fp_after_shift_ver

    # 5. Ranking policy edit
    async with session_factory() as session:
        pol = await session.get(RankingPolicyConfigORM, 1)
        assert pol is not None
        pol.driving_target_minutes = 400
        await session.commit()
    fp_after_policy = await _fp()
    assert fp_after_policy != fp_after_map_ver

    # 6. Attendance change (new tardiness record)
    async with session_factory() as session:
        session.add(
            TardinessRecordORM(
                week_of="2026-12-06",
                day_idx=4,
                day_label="Thu 10th",
                calendar_date="2026-12-10",
                vehicle="101",
                shift="Morning",
                driver="Avery",
                is_excused=False,
                incident_category="unexcused_tardy",
                minutes_late=12,
                notes="CANARY_MGR_NOTE_TARDY",
            )
        )
        await session.commit()
    fp_after_att = await _fp()
    assert fp_after_att != fp_after_policy

    # 7. Roster change (shift_type / deactivation)
    async with session_factory() as session:
        drv = await session.get(DriverProfileORM, "Taylor")
        assert drv is not None
        drv.shift_type = "Morning"
        await session.commit()
    fp_after_roster = await _fp()
    assert fp_after_roster != fp_after_att

    # 8a/8b/8c. PerformanceExceptionORM add, edit (version bump), and soft-delete
    async with session_factory() as session:
        exc = PerformanceExceptionORM(
            canonical_driver_key=ident_a.canonical_key,
            shift_date=date(2026, 12, 10),
            category="vehicle_failure",
            is_excused=True,
            exclude_from_attendance=True,
            exclude_from_punctuality=False,
            exclude_from_drive_time=True,
            exclude_from_target_rate=True,
            exclude_from_incomplete_rate=True,
            notes="CANARY_MGR_NOTE_EXC",
            is_active=True,
            version=1,
            created_by="fleet.manager@example.com",
            updated_by="fleet.manager@example.com",
        )
        session.add(exc)
        await session.commit()
        exc_id = int(exc.id)
    fp_after_exc_add = await _fp()
    assert fp_after_exc_add != fp_after_roster

    async with session_factory() as session:
        exc_row = await session.get(PerformanceExceptionORM, exc_id)
        assert exc_row is not None
        exc_row.exclude_from_drive_time = False
        exc_row.version = 2
        await session.commit()
    fp_after_exc_edit = await _fp()
    assert fp_after_exc_edit != fp_after_exc_add

    async with session_factory() as session:
        exc_row = await session.get(PerformanceExceptionORM, exc_id)
        assert exc_row is not None
        exc_row.is_active = False
        exc_row.version = 3
        await session.commit()
    fp_after_exc_soft_delete = await _fp()
    assert fp_after_exc_soft_delete != fp_after_exc_edit


@pytest.mark.asyncio
async def test_rem04_duplicate_csv1_and_csv3_keys_block_conflict_and_deduplicate_exact(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """REM-04 (44.2-H1): Conflicting CSV 1/3 duplicate keys emit RED; exact duplicates deduplicate cleanly."""
    from src.samsara_import_service import (
        SamsaraImportAcknowledgement,
        commit_samsara_import,
    )

    async with session_factory() as session:
        await _seed_fixture_roster(session)
        await session.commit()
    csv1_headers = [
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
    csv3_headers = ["Metric", "Value", "Unit", "Basis / note"]

    c1_row_a = [
        "Fixture Driver 01",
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
        "D01",
    ]
    c1_row_conflict = list(c1_row_a)
    c1_row_conflict[3] = "07:00"  # conflicting Total drive time for same id:D01

    c3_row_a = ["Total Shifts", "1", "count", "1 shift"]
    c3_row_conflict = ["Total Shifts", "9", "count", "conflicting count"]

    # 1. Single-file conflicting CSV 1 -> RED
    async with session_factory() as session:
        prev_c1_single = await build_samsara_import_preview_in_session(
            session,
            [
                RawCsvUpload(
                    "drv.csv",
                    _make_csv_bytes(csv1_headers, [c1_row_a, c1_row_conflict]),
                )
            ],
            selected_window=FIXTURE_WINDOW,
            as_of_date=date(2026, 12, 22),
            auth_context=_MGR,
        )
    assert prev_c1_single.preview.red_count > 0
    assert any(
        i.code == "DUPLICATE_DRIVER_SUMMARY_IN_BATCH"
        and i.severity is PreviewSeverity.RED
        for i in prev_c1_single.preview.issues
    )

    # 2. Two-file conflicting CSV 1 -> RED
    async with session_factory() as session:
        prev_c1_two = await build_samsara_import_preview_in_session(
            session,
            [
                RawCsvUpload("drv_1.csv", _make_csv_bytes(csv1_headers, [c1_row_a])),
                RawCsvUpload(
                    "drv_2.csv", _make_csv_bytes(csv1_headers, [c1_row_conflict])
                ),
            ],
            selected_window=FIXTURE_WINDOW,
            as_of_date=date(2026, 12, 22),
            auth_context=_MGR,
        )
    assert prev_c1_two.preview.red_count > 0
    assert any(
        i.code == "DUPLICATE_DRIVER_SUMMARY_IN_BATCH"
        and i.severity is PreviewSeverity.RED
        for i in prev_c1_two.preview.issues
    )

    # 3. Single-file & two-file conflicting CSV 3 -> RED
    for hub_uploads in (
        [
            RawCsvUpload(
                "hub.csv", _make_csv_bytes(csv3_headers, [c3_row_a, c3_row_conflict])
            )
        ],
        [
            RawCsvUpload("hub_1.csv", _make_csv_bytes(csv3_headers, [c3_row_a])),
            RawCsvUpload("hub_2.csv", _make_csv_bytes(csv3_headers, [c3_row_conflict])),
        ],
    ):
        async with session_factory() as session:
            prev_c3 = await build_samsara_import_preview_in_session(
                session,
                hub_uploads,
                selected_window=FIXTURE_WINDOW,
                as_of_date=date(2026, 12, 22),
                auth_context=_MGR,
            )
        assert prev_c3.preview.red_count > 0
        assert any(
            i.code == "DUPLICATE_HUB_METRIC_IN_BATCH"
            and i.severity is PreviewSeverity.RED
            for i in prev_c3.preview.issues
        )

    # 4. Exact duplicate CSV 1 & CSV 3 rows deduplicate cleanly as GREEN_BLUE and commit without IntegrityError
    def _make_shift_upload(shift_date: str, shift_id: str) -> RawCsvUpload:
        return RawCsvUpload(
            f"shifts_{shift_id}.csv",
            _make_csv_bytes(
                _CSV2_HEADERS,
                [
                    [
                        "Fixture Driver 01",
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
                        "123 DROP_ORIGIN_CANARY Way",
                        "456 DROP_DESTINATION_CANARY Ave",
                        "",
                        "D01",
                        shift_id,
                        "06:30",
                    ]
                ],
            ),
        )

    for label, exact_uploads, expected_code in (
        (
            "csv1",
            [
                _make_shift_upload("2026-12-10", "SH-D01-EXACT-1"),
                RawCsvUpload(
                    "drv_1.csv", _make_csv_bytes(csv1_headers, [c1_row_a, c1_row_a])
                ),
                RawCsvUpload("drv_2.csv", _make_csv_bytes(csv1_headers, [c1_row_a])),
            ],
            "DUPLICATE_DRIVER_SUMMARY_DEDUPLICATED",
        ),
        (
            "csv3",
            [
                _make_shift_upload("2026-12-11", "SH-D01-EXACT-2"),
                RawCsvUpload(
                    "hub_1.csv", _make_csv_bytes(csv3_headers, [c3_row_a, c3_row_a])
                ),
                RawCsvUpload("hub_2.csv", _make_csv_bytes(csv3_headers, [c3_row_a])),
            ],
            "DUPLICATE_HUB_METRIC_DEDUPLICATED",
        ),
    ):
        async with session_factory() as session:
            prev_ok = await build_samsara_import_preview_in_session(
                session,
                exact_uploads,
                selected_window=FIXTURE_WINDOW,
                as_of_date=date(2026, 12, 22),
                auth_context=_MGR,
            )
        assert prev_ok.preview.red_count == 0, f"{label}: {prev_ok.preview.issues}"
        assert any(
            i.severity is PreviewSeverity.GREEN_BLUE and i.code == expected_code
            for i in prev_ok.preview.issues
        )

        ack = SamsaraImportAcknowledgement(
            reviewed_preview_fingerprint=prev_ok.preview.preview_fingerprint,
            explicitly_acknowledged=prev_ok.preview.yellow_count > 0,
            acknowledged_yellow_issue_ids=(
                prev_ok.preview.yellow_issue_ids
                if prev_ok.preview.yellow_count > 0
                else ()
            ),
        )
        commit_res = await commit_samsara_import(
            exact_uploads,
            acknowledgement=ack,
            selected_window=FIXTURE_WINDOW,
            as_of_date=date(2026, 12, 22),
            auth_context=_MGR,
            session_factory=session_factory,
        )
        assert commit_res.committed is True


# ==============================================================================
# REM-02 — PREVIEW vs. POST-COMMIT CSV 1 SUMMARY BRIDGE PARITY (D-014h latest batch)
# ==============================================================================


def _rem02_summary(
    *,
    ident: CanonicalDriverIdentity,
    validation: SummaryValidationResult,
    source_key: str = "id:D01",
    window: DateWindow = FIXTURE_WINDOW,
    batch_id: int | None = None,
    pooled_pct: str = "0.51",
) -> Any:
    from src.performance_models import SamsaraDriverSummaryDTO

    return SamsaraDriverSummaryDTO(
        source_identity_key=source_key,
        source_driver_name="Fixture Driver 01",
        driver_status="Active",
        reporting_window=window,
        total_shifts_worked=1,
        total_drive_seconds=23_400,
        total_speeding_seconds=120,
        pooled_speeding_pct=Decimal(pooled_pct),
        resolved_identity=ident,
        validation_result=validation,
        covered_row_fingerprint=(
            "f" * 64 if validation is SummaryValidationResult.VALIDATED else None
        ),
        source_batch_id=batch_id,
        external_samsara_id="D01" if source_key.startswith("id:") else None,
    )


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("unvalidated", "withheld"),
        ("two_validated_same_driver", "withheld"),
        ("validated_plus_unvalidated", "withheld"),
        ("mismatched", "withheld"),
        ("skipped", "withheld"),
        ("single_validated", "batch2"),
        ("no_rows_for_driver", "batch1"),
        ("other_window_rows_only", "batch1"),
    ],
)
def test_rem02_after_import_bridge_overlay_mirrors_post_commit_latest_batch_rule(
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    expected: str,
) -> None:
    """Batch 2 CSV 1 rows for `c_key` replace or WITHHOLD Batch 1's bridge exactly like
    `performance_store._resolve_latest_batch_summaries` (single VALIDATED row only)."""
    from types import SimpleNamespace

    from src import samsara_preview
    from src.models import DriverProfile
    from src.performance_models import PerformancePolicyConfig

    ident = CanonicalDriverIdentity.for_scheduler("Fixture Driver 01")
    c_key = ident.canonical_key
    other_window = DateWindow(start_date=date(2026, 11, 25), end_date=date(2026, 12, 8))
    batch1 = _rem02_summary(
        ident=ident, validation=SummaryValidationResult.VALIDATED, batch_id=1
    )
    v = SummaryValidationResult
    batch2_rows_by_case: dict[str, list[Any]] = {
        "unvalidated": [_rem02_summary(ident=ident, validation=v.UNVALIDATED)],
        "two_validated_same_driver": [
            _rem02_summary(ident=ident, validation=v.VALIDATED),
            _rem02_summary(
                ident=ident,
                validation=v.VALIDATED,
                source_key="name:fixture driver 01",
            ),
        ],
        "validated_plus_unvalidated": [
            _rem02_summary(ident=ident, validation=v.VALIDATED),
            _rem02_summary(
                ident=ident,
                validation=v.UNVALIDATED,
                source_key="name:fixture driver 01",
            ),
        ],
        "mismatched": [_rem02_summary(ident=ident, validation=v.MISMATCHED)],
        "skipped": [_rem02_summary(ident=ident, validation=v.SKIPPED)],
        "single_validated": [
            _rem02_summary(ident=ident, validation=v.VALIDATED, pooled_pct="0.42")
        ],
        "no_rows_for_driver": [
            _rem02_summary(
                ident=CanonicalDriverIdentity.for_scheduler("Fixture Driver 02"),
                validation=v.VALIDATED,
                source_key="id:D02",
            )
        ],
        "other_window_rows_only": [
            _rem02_summary(ident=ident, validation=v.UNVALIDATED, window=other_window)
        ],
    }
    batch2_rows = batch2_rows_by_case[case]

    captured: dict[str, Any] = {}
    real_resolve = samsara_preview.resolve_driver_speeding

    def _capture(shifts: Any, *, window: DateWindow, driver_summary: Any) -> Any:
        captured["summary"] = driver_summary
        return real_resolve(shifts, window=window, driver_summary=driver_summary)

    monkeypatch.setattr(samsara_preview, "resolve_driver_speeding", _capture)

    driver = DriverProfile(
        name="Fixture Driver 01",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=7,
        min_wkly=3,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
    )
    reconciled = SimpleNamespace(
        accepted_shifts_all=(),
        proposal=SimpleNamespace(has_explicit_reporting_window=True),
        driver_summaries=tuple(batch2_rows),
    )
    perf_bundle = SimpleNamespace(
        current_exceptions=(),
        current_driver_summaries={c_key: batch1},
        scheduled_counts_by_driver={},
        attendance_events=(),
        swap_cancellations=(),
    )
    result = samsara_preview._build_after_import_scorecard_inputs(
        drivers=[driver],
        reconciled=reconciled,  # type: ignore[arg-type]
        perf_bundle=perf_bundle,  # type: ignore[arg-type]
        perf_policy=PerformancePolicyConfig(),
        ranking_window=FIXTURE_WINDOW,
        tardy_weight=1.0,
    )
    assert "Fixture Driver 01" in result
    assert "summary" in captured
    if expected == "withheld":
        assert captured["summary"] is None
    elif expected == "batch2":
        assert captured["summary"] is batch2_rows[0]
    else:
        assert captured["summary"] is batch1


def _rem02_csv1_headers() -> list[str]:
    return [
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


def _rem02_d01_csv1_row(*, driver_id: str = "D01") -> list[str]:
    return [
        "Fixture Driver 01",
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
        driver_id,
    ]


def _rem02_shift_row(
    *, driver_name: str, driver_id: str, shift_date: str, shift_id: str
) -> list[str]:
    return [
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
        "123 DROP_ORIGIN_CANARY Way",
        "456 DROP_DESTINATION_CANARY Ave",
        "",
        driver_id,
        shift_id,
        "",  # missing speed-tracked -> requires the VALIDATED CSV 1 bridge
    ]


async def _rem02_commit(
    session_factory: async_sessionmaker[AsyncSession],
    uploads: list[RawCsvUpload],
) -> SamsaraImportPreviewBundle:
    from src.samsara_import_service import (
        SamsaraImportAcknowledgement,
        commit_samsara_import,
    )

    bundle = await build_samsara_import_preview(
        uploads,
        auth_context=_MGR,
        selected_window=FIXTURE_WINDOW,
        as_of_date=date(2026, 12, 22),
        session_factory=session_factory,
    )
    assert bundle.preview.red_count == 0, bundle.preview.issues
    ack = SamsaraImportAcknowledgement(
        reviewed_preview_fingerprint=bundle.preview.preview_fingerprint,
        explicitly_acknowledged=bundle.preview.yellow_count > 0,
        acknowledged_yellow_issue_ids=bundle.preview.yellow_issue_ids,
    )
    res = await commit_samsara_import(
        uploads,
        acknowledgement=ack,
        selected_window=FIXTURE_WINDOW,
        as_of_date=date(2026, 12, 22),
        auth_context=_MGR,
        session_factory=session_factory,
    )
    assert res.committed is True
    return bundle


def _rem02_preview_d01_is_bridged(
    bundle: SamsaraImportPreviewBundle, *, after: bool = True
) -> bool:
    snaps = (
        bundle.after_scorecard_snapshots if after else bundle.before_scorecard_snapshots
    )
    snap = snaps["Fixture Driver 01"]
    contrib = next(
        c
        for c in snap.metric_contributions
        if c.metric_key == SCORECARD_METRIC_POOLED_SPEEDING
    )
    return contrib.provenance == SpeedingProvenance.VALIDATED_CSV1_BRIDGE.value


async def _rem02_post_commit_d01_is_bridged(
    session_factory: async_sessionmaker[AsyncSession],
) -> bool:
    from src import performance_service

    card = await performance_service.load_driver_scorecard(
        CanonicalDriverIdentity.for_scheduler("Fixture Driver 01"),
        window=FIXTURE_WINDOW,
        as_of_date=date(2026, 12, 22),
        auth_context=_MGR,
        session_factory=session_factory,
    )
    return card.safety.provenance is SpeedingProvenance.VALIDATED_CSV1_BRIDGE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("variant", "expect_bridge"),
    [
        ("mismatched_row", False),
        ("single_validated_row", True),
        ("no_csv1_rows_for_driver", True),
    ],
)
async def test_rem02_preview_after_scorecard_bridge_matches_post_commit_store(
    session_factory: async_sessionmaker[AsyncSession],
    variant: str,
    expect_bridge: bool,
) -> None:
    """End-to-end parity: Batch 2 preview's D01 speeding bridge == post-commit store result."""
    async with session_factory() as session:
        await _seed_fixture_roster(session)
        # min_performance_shifts=1 so D01's single shift yields a scored speeding metric;
        # lookback_days=14 aligns the live ranking window with FIXTURE_WINDOW (12/09-12/22).
        session.add(
            RankingPolicyConfigORM(id=1, min_performance_shifts=1, lookback_days=14)
        )
        await session.commit()

    csv1_headers = _rem02_csv1_headers()
    # Batch 1: VALIDATED CSV 1 for D01 + D01 shift lacking speed-tracked -> bridge active.
    await _rem02_commit(
        session_factory,
        [
            RawCsvUpload(
                "drivers_1.csv",
                _make_csv_bytes(csv1_headers, [_rem02_d01_csv1_row()]),
            ),
            RawCsvUpload(
                "shifts_1.csv",
                _make_csv_bytes(
                    _CSV2_HEADERS,
                    [
                        _rem02_shift_row(
                            driver_name="Fixture Driver 01",
                            driver_id="D01",
                            shift_date="2026-12-10",
                            shift_id="SH-REM02-D01",
                        )
                    ],
                ),
            ),
        ],
    )
    assert await _rem02_post_commit_d01_is_bridged(session_factory) is True

    # Batch 2 never touches D01's shifts (Batch 1's covered fingerprint stays valid);
    # it only inserts a D02 shift plus the variant's CSV 1 rows.
    batch2_uploads = [
        RawCsvUpload(
            "shifts_2.csv",
            _make_csv_bytes(
                _CSV2_HEADERS,
                [
                    _rem02_shift_row(
                        driver_name="Fixture Driver 02",
                        driver_id="D02",
                        shift_date="2026-12-11",
                        shift_id="SH-REM02-D02",
                    )
                ],
            ),
        )
    ]
    if variant == "mismatched_row":
        # D01 total drive +10 min vs. accepted shifts -> MISMATCHED (Yellow) CSV 1 row.
        mismatched = _rem02_d01_csv1_row()
        mismatched[3] = "06:40"
        batch2_uploads.append(
            RawCsvUpload(
                "drivers_2.csv",
                _make_csv_bytes(csv1_headers, [mismatched]),
            )
        )
    elif variant == "single_validated_row":
        batch2_uploads.append(
            RawCsvUpload(
                "drivers_2.csv",
                _make_csv_bytes(csv1_headers, [_rem02_d01_csv1_row()]),
            )
        )

    batch2_bundle = await _rem02_commit(session_factory, batch2_uploads)

    d01_rows = [
        s
        for s in batch2_bundle.reconciled.driver_summaries
        if s.resolved_identity is not None
        and s.resolved_identity.canonical_key
        == CanonicalDriverIdentity.for_scheduler("Fixture Driver 01").canonical_key
    ]
    if variant == "mismatched_row":
        assert len(d01_rows) == 1
        assert d01_rows[0].validation_result is SummaryValidationResult.MISMATCHED
    elif variant == "single_validated_row":
        assert len(d01_rows) == 1
        assert d01_rows[0].validation_result is SummaryValidationResult.VALIDATED
    else:
        assert d01_rows == []

    assert batch2_bundle.ranking_window == FIXTURE_WINDOW
    # Non-vacuous baseline: Batch 1's bridge is live in the preview's BEFORE state.
    assert _rem02_preview_d01_is_bridged(batch2_bundle, after=False) is True
    preview_bridged = _rem02_preview_d01_is_bridged(batch2_bundle)
    post_commit_bridged = await _rem02_post_commit_d01_is_bridged(session_factory)
    assert post_commit_bridged is expect_bridge
    assert preview_bridged is post_commit_bridged


# ==============================================================================
# D-015 — ADVISORY SCHEDULE & CALL-OUT CROSS-CHECK PREVIEW TESTS (WAVE 1 / TASK 1)
# ==============================================================================


def _d015_shift_row(
    *,
    driver_name: str,
    shift_date: str,
    driver_id: str,
    shift_id: str,
    on_duty_start: str = "06:00",
    departure: str = "06:10",
    ret: str = "12:40",
    off_duty: str = "13:34",
    drive_hm: str = "06:30",
    duty_hm: str = "07:34",
    break_hm: str = "01:04",
    speed_hm: str = "00:02",
    speed_pct: str = "0.51%",
    target_met: str = "Yes",
    tracked_hm: str = "06:30",
    origin_addr: str = "100 DROP_ORIGIN_CANARY St",
    dest_addr: str = "200 DROP_DESTINATION_CANARY Blvd",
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
        "",
        driver_id,
        shift_id,
        tracked_hm,
    ]


async def _d015_all_table_counts(session: AsyncSession) -> dict[str, int]:
    base = await _table_counts(session)
    extra_models = (
        ("call_out_records", CallOutRecordORM),
        ("tardiness_records", TardinessRecordORM),
        ("performance_exceptions", PerformanceExceptionORM),
        ("assignment_records", AssignmentRecordORM),
        ("swap_requests", SwapRequest),
    )
    for label, orm_cls in extra_models:
        cnt = await session.scalar(select(func.count()).select_from(orm_cls))
        base[label] = int(cnt or 0)
    return base


@pytest.mark.asyncio
async def test_load_approved_time_off_dates_in_session_rbac_and_filtering(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`load_approved_time_off_dates_in_session` fails closed before SQL and returns only Approved PTO."""
    loader = getattr(performance_store, "load_approved_time_off_dates_in_session", None)
    assert callable(loader), (
        "load_approved_time_off_dates_in_session must be exported on src.performance_store"
    )

    # Ambient manager state must NEVER authorize a non-manager or None caller.
    monkeypatch.setattr(
        st,
        "session_state",
        AttrDict({SESSION_MANAGER_EMAIL_KEY: "fleet.manager@example.com"}),
    )

    window = DateWindow(start_date=date(2026, 12, 8), end_date=date(2026, 12, 14))
    denied_contexts: list[AuthContext | None] = [
        None,
        AuthContext.unauthenticated(),
        AuthContext.driver(passcode_version=1),
        AuthContext.driver(
            passcode_version=1,
            driver_name="Fixture Driver 01",
            driver_pin_verified=True,
            driver_pin_version=1,
        ),
    ]
    for bad_ctx in denied_contexts:
        statements, listener = _attach_sql_recorder(db_engine)
        try:
            async with session_factory() as session:
                with pytest.raises(AuthorizationError):
                    await loader(session, window=window, auth_context=bad_ctx)
            assert statements == [], f"Expected 0 SQL for denied auth {bad_ctx!r}"
        finally:
            event.remove(db_engine.sync_engine, "before_cursor_execute", listener)

    # Seed Approved, Pending, Declined time_off, Approved giveaway, and out-of-window Approved PTO.
    async with session_factory() as session:
        session.add_all(
            [
                SwapRequest(
                    id="pto-approved-multi",
                    submittedAt="2026-12-01",
                    weekOf="2026-12-07",
                    driver1="Fixture Driver 01",
                    driver2="TIME OFF",
                    request_kind="time_off",
                    pto_day_indices=[3, 4],  # 2026-12-10, 2026-12-11
                    notes="PRIVATE_PTO_NOTE_SHOULD_NOT_LEAK",
                    status="Approved",
                ),
                SwapRequest(
                    id="pto-pending",
                    submittedAt="2026-12-01",
                    weekOf="2026-12-07",
                    driver1="Fixture Driver 02",
                    driver2="TIME OFF",
                    request_kind="time_off",
                    pto_day_indices=[4],  # 2026-12-11
                    notes="PENDING_NOTE",
                    status="Pending",
                ),
                SwapRequest(
                    id="pto-declined",
                    submittedAt="2026-12-01",
                    weekOf="2026-12-07",
                    driver1="Fixture Driver 03",
                    driver2="TIME OFF",
                    request_kind="time_off",
                    pto_day_indices=[4],  # 2026-12-11
                    notes="DECLINED_NOTE",
                    status="Declined",
                ),
                SwapRequest(
                    id="giveaway-approved",
                    submittedAt="2026-12-01",
                    weekOf="2026-12-07",
                    driver1="Fixture Driver 04",
                    driver2="Fixture Driver 05",
                    driver1DayIdx=4,
                    request_kind="giveaway",
                    openShiftRequestMode="giveaway",
                    notes="GIVEAWAY_NOTE",
                    status="Approved",
                ),
                SwapRequest(
                    id="pto-out-of-window",
                    submittedAt="2026-12-01",
                    weekOf="2026-12-21",
                    driver1="Fixture Driver 05",
                    driver2="TIME OFF",
                    request_kind="time_off",
                    pto_day_indices=[0],  # 2026-12-21 (outside window)
                    status="Approved",
                ),
            ]
        )
        await session.commit()

    statements, listener = _attach_sql_recorder(db_engine)
    try:
        async with session_factory() as session:
            approved = await loader(
                session,
                window=window,
                auth_context=_MGR,
                scheduler_display_names={
                    "fixture driver 01": "Fixture Driver 01",
                },
            )
        _assert_no_write_sql(statements)
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", listener)

    d01_key = CanonicalDriverIdentity.for_scheduler("Fixture Driver 01").canonical_key
    assert approved == {d01_key: frozenset({date(2026, 12, 10), date(2026, 12, 11)})}
    all_text = " ".join(_walk_strings(approved))
    assert "PRIVATE_PTO_NOTE_SHOULD_NOT_LEAK" not in all_text


@pytest.mark.asyncio
async def test_crosscheck1_driving_on_callout_grid_callout_pto_and_half_day_context(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Check 1 flags DB call-outs (same/opposite half-day, unexcused/excused), grid call-outs, and Approved PTO without DB writes or PII leaks."""
    async with session_factory() as session:
        await _seed_fixture_roster(session)
        # D01: unexcused DB Morning call-out on 2026-12-10 with private medical note
        session.add(
            CallOutRecordORM(
                week_of="2026-12-07",
                day_idx=3,
                day_label="Thu 10th",
                calendar_date="2026-12-10",
                vehicle="VAN-1",
                shift="Morning",
                driver="Fixture Driver 01",
                vacated_to_open=False,
                is_excused=False,
                incident_category="unexcused_callout",
                notes="SECRET_MEDICAL_NOTE_CANARY",
            )
        )
        # D02: excused DB Morning call-out on 2026-12-10 (will drive Afternoon -> opposite half-day)
        session.add(
            CallOutRecordORM(
                week_of="2026-12-07",
                day_idx=3,
                day_label="Thu 10th",
                calendar_date="2026-12-10",
                vehicle="VAN-2",
                shift="Morning",
                driver="Fixture Driver 02",
                vacated_to_open=False,
                is_excused=True,
                incident_category="excused_sick",
                notes="SECRET_EXCUSED_NOTE_CANARY",
            )
        )
        # D03: grid-only CALLED OUT slot on 2026-12-11 (day_idx=4 from week1_start=2026-12-07)
        session.add(
            CycleDateConfigORM(
                id=1,
                week1_start=date(2026, 12, 7),
                cycle_length_days=14,
            )
        )
        session.add(
            ActiveScheduleMetadataORM(
                id=1,
                status="OPTIMAL",
                objective_value=100.0,
                solve_time_seconds=0.5,
                grid_lookup_serialized={
                    "4|VAN-3|Morning": "CALLED OUT: Fixture Driver 03",
                },
                driver_lookup_serialized={},
            )
        )
        # D04: Approved PTO on 2026-12-11 with private note
        session.add(
            SwapRequest(
                id="d04-pto-approved",
                submittedAt="2026-12-01",
                weekOf="2026-12-07",
                driver1="Fixture Driver 04",
                driver2="TIME OFF",
                request_kind="time_off",
                pto_day_indices=[4],  # 2026-12-11
                notes="SECRET_PTO_NOTE_CANARY",
                status="Approved",
            )
        )
        # D05: Pending and Declined PTO on 2026-12-11 (must NOT trigger Check 1)
        session.add_all(
            [
                SwapRequest(
                    id="d05-pto-pending",
                    submittedAt="2026-12-01",
                    weekOf="2026-12-07",
                    driver1="Fixture Driver 05",
                    driver2="TIME OFF",
                    request_kind="time_off",
                    pto_day_indices=[4],
                    status="Pending",
                ),
                SwapRequest(
                    id="d05-pto-declined",
                    submittedAt="2026-12-01",
                    weekOf="2026-12-07",
                    driver1="Fixture Driver 05",
                    driver2="TIME OFF",
                    request_kind="time_off",
                    pto_day_indices=[4],
                    status="Declined",
                ),
            ]
        )
        await session.commit()
        counts_before = await _d015_all_table_counts(session)

    csv2_bytes = _make_csv_bytes(
        _CSV2_HEADERS,
        [
            # D01 drives Morning on 2026-12-10 (same half-day as Morning unexcused call-out)
            _d015_shift_row(
                driver_name="Fixture Driver 01",
                shift_date="2026-12-10",
                driver_id="D01",
                shift_id="SH-CC1-D01",
                on_duty_start="06:00",
                departure="06:10",
                ret="12:40",
                off_duty="13:34",
                drive_hm="06:30",
            ),
            # D02 drives Afternoon on 2026-12-10 (opposite half-day vs Morning excused call-out)
            _d015_shift_row(
                driver_name="Fixture Driver 02",
                shift_date="2026-12-10",
                driver_id="D02",
                shift_id="SH-CC1-D02",
                on_duty_start="14:30",
                departure="14:40",
                ret="21:10",
                off_duty="22:04",
                drive_hm="06:30",
            ),
            # D03 drives Morning on 2026-12-11 (grid-only call-out)
            _d015_shift_row(
                driver_name="Fixture Driver 03",
                shift_date="2026-12-11",
                driver_id="D03",
                shift_id="SH-CC1-D03",
                on_duty_start="06:15",
                departure="06:25",
                ret="12:55",
                off_duty="13:45",
                drive_hm="06:30",
            ),
            # D04 drives Afternoon on 2026-12-11 (Approved PTO)
            _d015_shift_row(
                driver_name="Fixture Driver 04",
                shift_date="2026-12-11",
                driver_id="D04",
                shift_id="SH-CC1-D04",
                on_duty_start="14:30",
                departure="14:40",
                ret="21:10",
                off_duty="22:04",
                drive_hm="06:30",
            ),
            # D05 drives Morning on 2026-12-11 (Pending/Declined PTO -> clean)
            _d015_shift_row(
                driver_name="Fixture Driver 05",
                shift_date="2026-12-11",
                driver_id="D05",
                shift_id="SH-CC1-D05",
                on_duty_start="06:00",
                departure="06:10",
                ret="12:40",
                off_duty="13:34",
                drive_hm="06:30",
            ),
        ],
    )
    uploads = [RawCsvUpload("shifts_cc1.csv", csv2_bytes)]
    window = DateWindow(start_date=date(2026, 12, 10), end_date=date(2026, 12, 11))

    statements, listener = _attach_sql_recorder(db_engine)
    try:
        bundle = await build_samsara_import_preview(
            uploads,
            auth_context=_MGR,
            selected_window=window,
            as_of_date=date(2026, 12, 15),
            session_factory=session_factory,
        )
        _assert_no_write_sql(statements)
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", listener)

    async with session_factory() as session:
        counts_after = await _d015_all_table_counts(session)
    assert counts_after == counts_before

    cc1_issues = [
        i
        for i in bundle.preview.issues
        if i.code == "SAMSARA_SHIFT_ON_CALLED_OUT_OR_PTO_DAY"
    ]
    assert len(cc1_issues) == 4
    assert all(i.severity is PreviewSeverity.YELLOW for i in cc1_issues)
    assert bundle.preview.yellow_count >= 4

    by_driver = {i.driver_or_shift_alias: i for i in cc1_issues}
    assert set(by_driver.keys()) == {
        "Fixture Driver 01",
        "Fixture Driver 02",
        "Fixture Driver 03",
        "Fixture Driver 04",
    }
    assert "Fixture Driver 05" not in by_driver

    # D01: unexcused Morning call-out + Morning shift -> same half-day
    i1 = by_driver["Fixture Driver 01"]
    assert "2026-12-10" in i1.reason
    assert "6h 30m" in i1.reason or "06:30" in i1.reason
    assert "Unexcused" in i1.reason
    assert "Morning" in i1.reason
    assert "same half-day" in i1.reason.lower()

    # D02: excused Morning call-out + Afternoon shift -> opposite half-day
    i2 = by_driver["Fixture Driver 02"]
    assert "2026-12-10" in i2.reason
    assert "Excused" in i2.reason
    assert "Morning" in i2.reason and "Afternoon" in i2.reason
    assert "opposite half-day" in i2.reason.lower()

    # D03: grid-only call-out
    i3 = by_driver["Fixture Driver 03"]
    assert "2026-12-11" in i3.reason
    assert "grid" in i3.reason.lower()

    # D04: Approved PTO
    i4 = by_driver["Fixture Driver 04"]
    assert "2026-12-11" in i4.reason
    assert "approved" in i4.reason.lower() and "pto" in i4.reason.lower()

    # Privacy check: zero notes or street addresses leaked anywhere in preview bundle
    bundle_text = " ".join(_walk_strings(bundle))
    for secret in (
        "SECRET_MEDICAL_NOTE_CANARY",
        "SECRET_EXCUSED_NOTE_CANARY",
        "SECRET_PTO_NOTE_CANARY",
        "DROP_ORIGIN_CANARY",
        "DROP_DESTINATION_CANARY",
    ):
        assert secret not in bundle_text


@pytest.mark.asyncio
async def test_crosscheck1_scoped_to_current_upload_in_window_rows(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Check 1 ignores unrelated prior-batch DB shifts, but flags overlapping unchanged CSV 2 rows."""
    async with session_factory() as session:
        await _seed_fixture_roster(session)
        # Seed a committed historical shift for D01 on 2026-12-09 AND a Call-Out on 2026-12-09.
        batch = SamsaraImportBatchORM(
            window_start_date=date(2026, 12, 8),
            window_end_date=date(2026, 12, 12),
            status="committed",
            source_basenames_json=["prior.csv"],
            file_sha256_hashes_json={"prior.csv": "b" * 64},
            content_set_digest="b" * 64,
            preview_digest="b" * 64,
            actor="fleet.manager@example.com",
            committed_at=datetime(2026, 12, 12, 20, 0, tzinfo=UTC),
            version=1,
        )
        session.add(batch)
        await session.flush()
        d01_ident = CanonicalDriverIdentity.for_scheduler("Fixture Driver 01")
        nat_key = compute_natural_shift_key(
            driver_identity=d01_ident,
            shift_date=date(2026, 12, 9),
            on_duty_start_utc=datetime(2026, 12, 9, 14, 0, tzinfo=UTC),
            first_drive_departure_utc=datetime(2026, 12, 9, 14, 10, tzinfo=UTC),
            last_drive_return_utc=datetime(2026, 12, 9, 20, 40, tzinfo=UTC),
            off_duty_utc=datetime(2026, 12, 9, 21, 34, tzinfo=UTC),
            samsara_shift_id="SH-PRIOR-D01",
        )
        session.add(
            SamsaraShiftRecordORM(
                canonical_driver_key=d01_ident.canonical_key,
                shift_date=date(2026, 12, 9),
                natural_shift_key=nat_key,
                samsara_shift_id="SH-PRIOR-D01",
                on_duty_start_at=datetime(2026, 12, 9, 14, 0, tzinfo=UTC),
                first_drive_departure_at=datetime(2026, 12, 9, 14, 10, tzinfo=UTC),
                last_drive_return_at=datetime(2026, 12, 9, 20, 40, tzinfo=UTC),
                off_duty_at=datetime(2026, 12, 9, 21, 34, tzinfo=UTC),
                driving_seconds=23400,
                on_duty_seconds=27240,
                break_seconds=3840,
                speeding_seconds=120,
                speed_tracked_seconds=23400,
                duty_record_incomplete=False,
                quality_codes_json=[],
                source_import_batch_id=batch.id,
                last_updated_batch_id=batch.id,
                version=1,
            )
        )
        session.add(
            CallOutRecordORM(
                week_of="2026-12-07",
                day_idx=2,
                day_label="Wed 9th",
                calendar_date="2026-12-09",
                vehicle="VAN-1",
                shift="Morning",
                driver="Fixture Driver 01",
                vacated_to_open=False,
                is_excused=False,
                incident_category="unexcused_callout",
            )
        )
        await session.commit()

    window = DateWindow(start_date=date(2026, 12, 8), end_date=date(2026, 12, 12))

    # Upload 1: only Driver 02's shift -> prior-batch D01 DB shift MUST NOT be flagged by Check 1.
    only_d02_csv = _make_csv_bytes(
        _CSV2_HEADERS,
        [
            _d015_shift_row(
                driver_name="Fixture Driver 02",
                shift_date="2026-12-10",
                driver_id="D02",
                shift_id="SH-NEW-D02",
            )
        ],
    )
    bundle_1 = await build_samsara_import_preview(
        [RawCsvUpload("only_d02.csv", only_d02_csv)],
        auth_context=_MGR,
        selected_window=window,
        as_of_date=date(2026, 12, 15),
        session_factory=session_factory,
    )
    cc1_1 = [
        i
        for i in bundle_1.preview.issues
        if i.code == "SAMSARA_SHIFT_ON_CALLED_OUT_OR_PTO_DAY"
    ]
    assert cc1_1 == []

    # Upload 2: re-includes D01's identical 2026-12-09 shift (UNCHANGED vs DB) -> Check 1 FLAGS it.
    overlap_csv = _make_csv_bytes(
        _CSV2_HEADERS,
        [
            _d015_shift_row(
                driver_name="Fixture Driver 01",
                shift_date="2026-12-09",
                driver_id="D01",
                shift_id="SH-PRIOR-D01",
                on_duty_start="06:00",
                departure="06:10",
                ret="12:40",
                off_duty="13:34",
                drive_hm="06:30",
            ),
            _d015_shift_row(
                driver_name="Fixture Driver 02",
                shift_date="2026-12-10",
                driver_id="D02",
                shift_id="SH-NEW-D02",
            ),
        ],
    )
    bundle_2 = await build_samsara_import_preview(
        [RawCsvUpload("overlap.csv", overlap_csv)],
        auth_context=_MGR,
        selected_window=window,
        as_of_date=date(2026, 12, 15),
        session_factory=session_factory,
    )
    cc1_2 = [
        i
        for i in bundle_2.preview.issues
        if i.code == "SAMSARA_SHIFT_ON_CALLED_OUT_OR_PTO_DAY"
    ]
    assert len(cc1_2) == 1
    assert cc1_2[0].driver_or_shift_alias == "Fixture Driver 01"
    assert "2026-12-09" in cc1_2[0].reason


@pytest.mark.asyncio
async def test_crosscheck2_past_scheduled_shift_missing_samsara_and_suppressions(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Check 2 flags past scheduled shifts missing Samsara/Call-Out/Approved PTO and suppresses valid exceptions."""
    async with session_factory() as session:
        await _seed_fixture_roster(session, include_inactive=True)
        session.add_all(
            [
                VehicleSpecORM(
                    vehicle_id=f"VAN-{i}",
                    status="Active",
                    shifts_per_day=2,
                    display_order=i,
                )
                for i in range(1, 10)
            ]
        )
        await session.flush()
        # Seed scheduled shifts across drivers & dates
        session.add_all(
            [
                # D01: past (2026-12-10), no Samsara, no Call-Out, no PTO -> FLAGGED
                AssignmentRecordORM(
                    day_idx=3,
                    week_num=1,
                    day_label="Thu 10th",
                    calendar_date="2026-12-10",
                    vehicle="VAN-1",
                    shift="Morning",
                    driver="Fixture Driver 01",
                ),
                # D02: past (2026-12-10), has logged DB Call-Out -> SUPPRESSED
                AssignmentRecordORM(
                    day_idx=3,
                    week_num=1,
                    day_label="Thu 10th",
                    calendar_date="2026-12-10",
                    vehicle="VAN-2",
                    shift="Morning",
                    driver="Fixture Driver 02",
                ),
                # D03: past (2026-12-10), has Approved PTO -> SUPPRESSED
                AssignmentRecordORM(
                    day_idx=3,
                    week_num=1,
                    day_label="Thu 10th",
                    calendar_date="2026-12-10",
                    vehicle="VAN-3",
                    shift="Morning",
                    driver="Fixture Driver 03",
                ),
                # D04: past (2026-12-10), has already-committed DB shift -> SUPPRESSED
                AssignmentRecordORM(
                    day_idx=3,
                    week_num=1,
                    day_label="Thu 10th",
                    calendar_date="2026-12-10",
                    vehicle="VAN-4",
                    shift="Morning",
                    driver="Fixture Driver 04",
                ),
                # D05: past (2026-12-10), has uploaded accepted shift -> SUPPRESSED
                AssignmentRecordORM(
                    day_idx=3,
                    week_num=1,
                    day_label="Thu 10th",
                    calendar_date="2026-12-10",
                    vehicle="VAN-5",
                    shift="Morning",
                    driver="Fixture Driver 05",
                ),
                # D06: today (2026-12-15 == as_of_date) -> SUPPRESSED
                AssignmentRecordORM(
                    day_idx=8,
                    week_num=2,
                    day_label="Tue 15th",
                    calendar_date="2026-12-15",
                    vehicle="VAN-6",
                    shift="Morning",
                    driver="Fixture Driver 06",
                ),
                # D07: future (2026-12-16 > as_of_date) -> SUPPRESSED
                AssignmentRecordORM(
                    day_idx=9,
                    week_num=2,
                    day_label="Wed 16th",
                    calendar_date="2026-12-16",
                    vehicle="VAN-7",
                    shift="Morning",
                    driver="Fixture Driver 07",
                ),
                # Inactive Roster Driver: past (2026-12-10) -> SUPPRESSED
                AssignmentRecordORM(
                    day_idx=3,
                    week_num=1,
                    day_label="Thu 10th",
                    calendar_date="2026-12-10",
                    vehicle="VAN-8",
                    shift="Morning",
                    driver="Inactive Roster Driver",
                ),
                # D08: past (2026-12-10), has ONLY Pending PTO -> FLAGGED
                AssignmentRecordORM(
                    day_idx=3,
                    week_num=1,
                    day_label="Thu 10th",
                    calendar_date="2026-12-10",
                    vehicle="VAN-9",
                    shift="Afternoon",
                    driver="Fixture Driver 08",
                ),
            ]
        )
        # D02 Call-Out
        session.add(
            CallOutRecordORM(
                week_of="2026-12-07",
                day_idx=3,
                day_label="Thu 10th",
                calendar_date="2026-12-10",
                vehicle="VAN-2",
                shift="Morning",
                driver="Fixture Driver 02",
                vacated_to_open=False,
                is_excused=False,
                incident_category="unexcused_callout",
            )
        )
        # D03 Approved PTO, D08 Pending PTO
        session.add_all(
            [
                SwapRequest(
                    id="cc2-d03-approved",
                    submittedAt="2026-12-01",
                    weekOf="2026-12-07",
                    driver1="Fixture Driver 03",
                    driver2="TIME OFF",
                    request_kind="time_off",
                    pto_day_indices=[3],  # 2026-12-10
                    status="Approved",
                ),
                SwapRequest(
                    id="cc2-d08-pending",
                    submittedAt="2026-12-01",
                    weekOf="2026-12-07",
                    driver1="Fixture Driver 08",
                    driver2="TIME OFF",
                    request_kind="time_off",
                    pto_day_indices=[3],  # 2026-12-10
                    status="Pending",
                ),
            ]
        )
        # D04 committed DB shift on 2026-12-10
        batch = SamsaraImportBatchORM(
            window_start_date=date(2026, 12, 8),
            window_end_date=date(2026, 12, 16),
            status="committed",
            source_basenames_json=["d04.csv"],
            file_sha256_hashes_json={"d04.csv": "c" * 64},
            content_set_digest="c" * 64,
            preview_digest="c" * 64,
            actor="fleet.manager@example.com",
            committed_at=datetime(2026, 12, 11, 20, 0, tzinfo=UTC),
            version=1,
        )
        session.add(batch)
        await session.flush()
        d04_ident = CanonicalDriverIdentity.for_scheduler("Fixture Driver 04")
        session.add(
            SamsaraShiftRecordORM(
                canonical_driver_key=d04_ident.canonical_key,
                shift_date=date(2026, 12, 10),
                natural_shift_key="nat-d04-2026-12-10",
                samsara_shift_id="SH-DB-D04",
                on_duty_start_at=datetime(2026, 12, 10, 14, 0, tzinfo=UTC),
                first_drive_departure_at=datetime(2026, 12, 10, 14, 10, tzinfo=UTC),
                last_drive_return_at=datetime(2026, 12, 10, 20, 40, tzinfo=UTC),
                off_duty_at=datetime(2026, 12, 10, 21, 34, tzinfo=UTC),
                driving_seconds=23400,
                on_duty_seconds=27240,
                break_seconds=3840,
                speeding_seconds=60,
                speed_tracked_seconds=23400,
                duty_record_incomplete=False,
                quality_codes_json=[],
                source_import_batch_id=batch.id,
                last_updated_batch_id=batch.id,
                version=1,
            )
        )
        await session.commit()

    csv2_bytes = _make_csv_bytes(
        _CSV2_HEADERS,
        [
            _d015_shift_row(
                driver_name="Fixture Driver 05",
                shift_date="2026-12-10",
                driver_id="D05",
                shift_id="SH-UP-D05",
            )
        ],
    )
    window = DateWindow(start_date=date(2026, 12, 8), end_date=date(2026, 12, 16))
    statements, listener = _attach_sql_recorder(db_engine)
    try:
        bundle = await build_samsara_import_preview(
            [RawCsvUpload("cc2.csv", csv2_bytes)],
            auth_context=_MGR,
            selected_window=window,
            as_of_date=date(2026, 12, 15),
            session_factory=session_factory,
        )
        _assert_no_write_sql(statements)
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", listener)

    cc2_issues = [
        i for i in bundle.preview.issues if i.code == "SCHEDULED_SHIFT_MISSING_SAMSARA"
    ]
    assert len(cc2_issues) == 2
    assert all(i.severity is PreviewSeverity.YELLOW for i in cc2_issues)
    flagged_drivers = {i.driver_or_shift_alias for i in cc2_issues}
    assert flagged_drivers == {"Fixture Driver 01", "Fixture Driver 08"}
    for issue in cc2_issues:
        assert "2026-12-10" in issue.reason


@pytest.mark.asyncio
async def test_crosscheck2_includes_skipped_row_and_unresolved_mapping_hints(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Check 2 notes skipped CSV rows or unresolved mapping candidates matching the driver."""
    async with session_factory() as session:
        await _seed_fixture_roster(session)
        session.add_all(
            [
                VehicleSpecORM(
                    vehicle_id="VAN-1",
                    status="Active",
                    shifts_per_day=2,
                    display_order=1,
                ),
                VehicleSpecORM(
                    vehicle_id="VAN-2",
                    status="Active",
                    shifts_per_day=2,
                    display_order=2,
                ),
            ]
        )
        await session.flush()
        session.add_all(
            [
                AssignmentRecordORM(
                    day_idx=3,
                    week_num=1,
                    day_label="Thu 10th",
                    calendar_date="2026-12-10",
                    vehicle="VAN-1",
                    shift="Morning",
                    driver="Fixture Driver 01",
                ),
                AssignmentRecordORM(
                    day_idx=3,
                    week_num=1,
                    day_label="Thu 10th",
                    calendar_date="2026-12-10",
                    vehicle="VAN-2",
                    shift="Afternoon",
                    driver="Fixture Driver 02",
                ),
            ]
        )
        await session.commit()

    csv2_bytes = _make_csv_bytes(
        _CSV2_HEADERS,
        [
            # D01 explicitly skipped via identity_decisions
            _d015_shift_row(
                driver_name="Fixture Driver 01",
                shift_date="2026-12-10",
                driver_id="D01",
                shift_id="SH-SKIP-D01",
            ),
            # Unresolved variant matching D02
            _d015_shift_row(
                driver_name="Fixture Driver 02 (Samsara)",
                shift_date="2026-12-10",
                driver_id="D02-ALT",
                shift_id="SH-UNRES-D02",
            ),
        ],
    )
    window = DateWindow(start_date=date(2026, 12, 10), end_date=date(2026, 12, 10))
    bundle = await build_samsara_import_preview(
        [RawCsvUpload("hints.csv", csv2_bytes)],
        auth_context=_MGR,
        selected_window=window,
        identity_decisions=(
            IdentityDecision(
                source_identity_key="id:D01",
                action=IdentityResolutionAction.SKIP,
                external_samsara_id="D01",
            ),
        ),
        as_of_date=date(2026, 12, 15),
        session_factory=session_factory,
    )
    cc2_by_driver = {
        i.driver_or_shift_alias: i
        for i in bundle.preview.issues
        if i.code == "SCHEDULED_SHIFT_MISSING_SAMSARA"
    }
    assert set(cc2_by_driver.keys()) == {"Fixture Driver 01", "Fixture Driver 02"}
    assert "skipped" in cc2_by_driver["Fixture Driver 01"].reason.lower()
    assert "unresolved" in cc2_by_driver["Fixture Driver 02"].reason.lower()


@pytest.mark.asyncio
async def test_crosscheck_binds_ledger_state_into_fingerprint_and_ignores_private_notes(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Covered-window schedule, call-out, and Approved PTO mutations invalidate `preview_fingerprint`, while private note edits do not."""
    async with session_factory() as session:
        await _seed_fixture_roster(session)
        await session.commit()

    csv2_bytes = _make_csv_bytes(
        _CSV2_HEADERS,
        [
            _d015_shift_row(
                driver_name="Fixture Driver 01",
                shift_date="2026-12-10",
                driver_id="D01",
                shift_id="SH-FP-D01",
            )
        ],
    )
    uploads = [RawCsvUpload("fp.csv", csv2_bytes)]
    window = DateWindow(start_date=date(2026, 12, 10), end_date=date(2026, 12, 11))

    async def _preview_fp() -> str:
        res = await build_samsara_import_preview(
            uploads,
            auth_context=_MGR,
            selected_window=window,
            as_of_date=date(2026, 12, 15),
            session_factory=session_factory,
        )
        return res.preview.preview_fingerprint

    fp_base = await _preview_fp()

    # 1. Add a Call-Out in covered window -> fingerprint changes
    async with session_factory() as session:
        co = CallOutRecordORM(
            week_of="2026-12-07",
            day_idx=3,
            day_label="Thu 10th",
            calendar_date="2026-12-10",
            vehicle="VAN-1",
            shift="Morning",
            driver="Fixture Driver 01",
            vacated_to_open=False,
            is_excused=False,
            incident_category="unexcused_callout",
            notes="INITIAL_PRIVATE_NOTE",
        )
        session.add(co)
        await session.commit()
        co_id = int(co.id)
    fp_after_co = await _preview_fp()
    assert fp_after_co != fp_base

    # 2. Mutate ONLY private call-out notes -> fingerprint stays unchanged (notes excluded)
    async with session_factory() as session:
        co_row = await session.get(CallOutRecordORM, co_id)
        assert co_row is not None
        co_row.notes = "UPDATED_PRIVATE_NOTE_CANARY"
        await session.commit()
    fp_after_note_only = await _preview_fp()
    assert fp_after_note_only == fp_after_co

    # 3. Toggle Call-Out excused state -> fingerprint changes
    async with session_factory() as session:
        co_row = await session.get(CallOutRecordORM, co_id)
        assert co_row is not None
        co_row.is_excused = True
        co_row.incident_category = "excused_sick"
        await session.commit()
    fp_after_excused = await _preview_fp()
    assert fp_after_excused != fp_after_co

    # 4. Add Approved PTO in covered window -> fingerprint changes
    async with session_factory() as session:
        session.add(
            SwapRequest(
                id="fp-approved-pto",
                submittedAt="2026-12-01",
                weekOf="2026-12-07",
                driver1="Fixture Driver 02",
                driver2="TIME OFF",
                request_kind="time_off",
                pto_day_indices=[4],  # 2026-12-11
                status="Approved",
            )
        )
        await session.commit()
    fp_after_pto = await _preview_fp()
    assert fp_after_pto != fp_after_excused

    # 5. Add a scheduled AssignmentRecordORM in covered window -> fingerprint changes
    async with session_factory() as session:
        session.add(
            VehicleSpecORM(
                vehicle_id="VAN-3",
                status="Active",
                shifts_per_day=2,
                display_order=3,
            )
        )
        await session.flush()
        session.add(
            AssignmentRecordORM(
                day_idx=4,
                week_num=1,
                day_label="Fri 11th",
                calendar_date="2026-12-11",
                vehicle="VAN-3",
                shift="Morning",
                driver="Fixture Driver 03",
            )
        )
        await session.commit()
    fp_after_sched = await _preview_fp()
    assert fp_after_sched != fp_after_pto
