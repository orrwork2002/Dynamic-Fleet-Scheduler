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

from src.auth import SESSION_MANAGER_EMAIL_KEY, AuthContext, AuthorizationError
from src.database import (
    Base,
    DriverProfileORM,
    PerformanceArchivedDriverORM,
    RankingMetricDefinitionORM,
    RankingPolicyConfigORM,
    RankingSnapshotORM,
    SamsaraDriverMappingORM,
    SamsaraImportBatchORM,
    SamsaraShiftRecordORM,
)
from src.performance_models import (
    CanonicalDriverIdentity,
    CsvFileKind,
    DateWindow,
    DriverIdentityKind,
    IdentityDecision,
    IdentityResolutionAction,
    ShiftDiffOperation,
    SummaryValidationResult,
)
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
    ImportProposal,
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
