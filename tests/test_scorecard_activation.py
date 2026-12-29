"""Async SQLite integration & unit tests for scorecard mode shadow comparison (Row 23a)."""

from __future__ import annotations

import ast
from collections.abc import AsyncGenerator
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
import streamlit as st
from sqlalchemy import event, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

import src.ranking_store as ranking_store_mod
import src.scorecard_comparison as comparison_mod
from src.auth import (
    SESSION_MANAGER_EMAIL_KEY,
    AuthContext,
    AuthorizationError,
    format_manager_actor,
)
from src.database import (
    PRIMARY_ACTIVE_META_ID,
    ActiveScheduleMetadataORM,
    AssignmentRecordORM,
    Base,
    CallOutRecordORM,
    CycleDateConfigORM,
    DriverProfileORM,
    DriverRankingValueORM,
    DriverRankOverrideORM,
    PerformanceArchivedDriverORM,
    PerformanceExceptionORM,
    RankingMetricDefinitionORM,
    RankingPolicyConfigORM,
    SamsaraDriverSummaryORM,
    SamsaraImportBatchORM,
    SamsaraShiftRecordORM,
    SystemConstraintParamsORM,
    TardinessRecordORM,
)
from src.models import DriverProfile, SystemConstraintParams
from src.performance_models import (
    DateWindow,
    MetricSkipReason,
    RankingImpactEntry,
    SpeedingProvenance,
)
from src.ranking_engine import (
    BUILTIN_METRIC_ON_TIME,
    DIRECTION_HIGHER_IS_BETTER,
    NEUTRAL_NORMALIZED_SCORE,
    NORM_MODE_PERCENT_0_100,
    SCORECARD_METRIC_CREDITED_DRIVE,
    SCORECARD_METRIC_ON_TIME,
    SCORECARD_METRIC_POOLED_SPEEDING,
    SCORECARD_METRIC_SHORT_SHIFT_RATE,
    SCORECARD_METRIC_TARGET_ATTAINMENT,
    RankingPolicyConfig,
)
from src.ranking_history_store import (
    CAUSE_MODE_ACTIVATION,
    CAUSE_MODE_DEACTIVATION,
    list_ranking_snapshots,
)
from src.ranking_store import (
    ScorecardModeSwitchResult,
    activate_scorecard_ranking_inputs,
    compute_live_ranking_snapshots_db,
    deactivate_scorecard_ranking_inputs,
    get_ranking_policy,
    load_rankings_bundle_db,
    update_ranking_policy,
)
from src.scorecard_comparison import (
    SCORECARD_COMPARISON_RULE_VERSION,
    ScorecardModeComparisonResult,
    StaleActivationComparisonError,
    build_ranking_impact_entries,
    build_scorecard_mode_comparison,
    compute_scorecard_mode_comparison,
    compute_scorecard_mode_comparison_in_session,
    verify_activation_comparison,
    verify_activation_comparison_in_session,
)
from tests.conftest import AttrDict

REPO_ROOT = Path(__file__).resolve().parent.parent
_MGR = AuthContext.manager("fleet.manager@example.com")
_AS_OF = date(2026, 12, 22)
_WINDOW_START = date(2026, 12, 9)
_LOOKBACK_DAYS = 14

_WRITE_SQL_PREFIXES: tuple[str, ...] = (
    "INSERT",
    "UPDATE",
    "DELETE",
    "REPLACE",
    "CREATE",
    "DROP",
    "ALTER",
)


def _make_driver(
    name: str,
    *,
    shift_type: str = "Morning",
    status: str = "Active",
    min_wkly: int = 3,
    max_wkly: int = 5,
    hard_min_wkly: int = 2,
    avail_days: int = 5,
    is_fill_in: bool = False,
) -> DriverProfile:
    return DriverProfile(
        name=name,
        shift_type=shift_type,
        status=status,
        avail_days_per_wk=avail_days,
        min_wkly=min_wkly,
        max_wkly=max_wkly,
        target_2wk=min_wkly + max_wkly,
        target_w1=min_wkly,
        target_w2=max_wkly,
        available_weekdays=list(range(avail_days)),
        is_fill_in=is_fill_in,
        hard_min_wkly=hard_min_wkly,
    )


def _capture_sql(engine: AsyncEngine) -> tuple[list[str], Any]:
    statements: list[str] = []

    def _listener(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _params: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", _listener)
    return statements, _listener


def _assert_no_write_sql(statements: list[str]) -> None:
    writes = [
        stmt
        for stmt in statements
        if stmt.lstrip().upper().startswith(_WRITE_SQL_PREFIXES)
    ]
    assert writes == [], f"Unexpected write SQL during read-only comparison: {writes}"


@pytest_asyncio.fixture
async def sqlite_env(
    tmp_path: Path,
) -> AsyncGenerator[tuple[AsyncEngine, async_sessionmaker[AsyncSession]], None]:
    db_file = tmp_path / "scorecard_comparison.sqlite"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        yield engine, factory
    finally:
        await engine.dispose()


async def _seed_comparison_db(
    factory: async_sessionmaker[AsyncSession],
    *,
    use_scorecard_ranking_inputs: bool = False,
    min_performance_shifts: int = 3,
    driving_target_minutes: int = 390,
    include_override_for: str | None = None,
    override_rank: int = 1,
) -> list[DriverProfile]:
    """Seeds realistic multi-driver DB with exact independent math for legacy vs scorecard.

    Active Morning drivers:
    - Alex: Tier 1 (6 scheduled, 0 absences, 0 tardies -> 100% rel, 100% on-time)
      - Legacy: legacy_quality=20 (wt 70), on_time=100 (wt 30) -> 0.7*20 + 0.3*100 = 44.0
      - Scorecard: 3 shifts @ 390m drive (100% credited), 6/6 on-time (100%),
        3 shifts speeding 60s / 18000s tracked = 0.3333% (lowest of eligible peers -> 100.0)
        => 0.5*100 + 0.3*100 + 0.2*100 = 100.0 (Moves UP from #2 to #1!)
    - Blair: Tier 1 (6 scheduled, 0 absences, 1 unexcused tardy -> 91.67%? Wait: use
      10 scheduled, 0 absences, 1 unexcused tardy with tardy_weight=0.5 -> 95.0% rel,
      90.0% on-time -> STILL Tier 1!)
      - Legacy: legacy_quality=95 (wt 70), on_time=90 (wt 30) -> 0.7*95 + 0.3*90 = 93.5
      - Scorecard: 3 shifts @ 260m drive (66.6667% credited), 9/10 on-time (90.0%),
        3 shifts speeding 360s / 18000s tracked = 2.0% (highest of 2 peers -> 0.0)
        => 0.5*66.6667 + 0.3*90.0 + 0.2*0.0 = 60.3333 (Moves DOWN from #1 to #2!)
    - Cara: Tier 2 (6 scheduled, 1 unexcused absence -> 83.33% rel, 5/5 on-time 100.0%)
      - Legacy: legacy_quality=100 (wt 70), on_time=100 (wt 30) -> 100.0, STILL Tier 2 (#3)!
      - Scorecard: 2 shifts @ 390m drive (n=2 < min=3 -> insufficient_sample!),
        speed_tracked=None (unavailable!), 5/5 on-time (100.0%, n=5 >= 3 -> eligible!)
        => renormalized solely on on_time_pct: 100.0, STILL Tier 2 (#3)!
    - Drew: Tier 1 Grace (2 scheduled, 0 absences, 0 tardies -> 100% rel, grace)
      - Legacy: legacy_quality=60 (wt 70), on_time=100 (wt 30) -> 0.7*60 + 0.3*100 = 72.0
      - Scorecard: 0 shifts (drive unavailable, speed unavailable), 2 worked (< min=3 ->
        on_time insufficient_sample!) -> ALL active metrics skipped -> neutral 50.0,
        is_insufficient_data=True!
    Active Afternoon driver:
    - Erin: Tier 1 (6 scheduled, 0 absences, 0 tardies -> 100% rel, 100% on-time)
      - Legacy: legacy_quality=50, on_time=100 -> 65.0 (#1 Afternoon)
      - Scorecard: 3 shifts @ 390m drive (100%), 6/6 on-time (100%),
        missing speed_tracked_seconds (speed unavailable) -> (50*100 + 30*100)/80 = 100.0
    Inactive & Archived drivers (must be excluded from both modes):
    - Devon: status="Inactive" (Morning) with extreme speeding outlier 50%
    - Archived Driver #1 ("Old Pete") with extreme speeding outlier 80%
    """
    drivers = [
        _make_driver("Alex", shift_type="Morning", status="Active"),
        _make_driver("Blair", shift_type="Morning", status="Active"),
        _make_driver("Cara", shift_type="Morning", status="Active"),
        _make_driver("Drew", shift_type="Morning", status="Active"),
        _make_driver("Erin", shift_type="Afternoon", status="Active"),
        _make_driver("Devon", shift_type="Morning", status="Inactive"),
    ]
    now_utc = datetime(2026, 12, 22, 18, 0, tzinfo=UTC)

    async with factory() as db:
        db.add(
            RankingPolicyConfigORM(
                id=1,
                enabled=True,
                tier1_reliability_threshold=95.0,
                tier2_floor_reliability_pct=70.0,
                tardy_weight=0.5,
                lookback_days=_LOOKBACK_DAYS,
                min_scheduled_shifts_for_tier2=5,
                legacy_review_acknowledged=True,
                use_scorecard_ranking_inputs=use_scorecard_ranking_inputs,
                driving_target_minutes=driving_target_minutes,
                min_performance_shifts=min_performance_shifts,
                morning_shift_start_time=time(6, 0),
                afternoon_shift_start_time=time(14, 30),
                shift_midpoint_cutoff_time=time(12, 0),
                short_shift_display_minutes=360,
                scorecard_drive_weight=Decimal("50.0000"),
                scorecard_on_time_weight=Decimal("30.0000"),
                scorecard_speed_weight=Decimal("20.0000"),
                scorecard_target_weight=Decimal("0.0000"),
                scorecard_incomplete_weight=Decimal("0.0000"),
                updated_by="fleet.manager@example.com",
                updated_at=now_utc,
            )
        )

        db.add_all(
            [
                RankingMetricDefinitionORM(
                    metric_key="legacy_quality",
                    display_name="Legacy Quality",
                    is_builtin=False,
                    is_active=True,
                    weight=70.0,
                    direction=DIRECTION_HIGHER_IS_BETTER,
                    normalization_mode=NORM_MODE_PERCENT_0_100,
                    display_order=1,
                ),
                RankingMetricDefinitionORM(
                    metric_key=BUILTIN_METRIC_ON_TIME,
                    display_name="On-Time Arrival %",
                    is_builtin=True,
                    is_active=True,
                    weight=30.0,
                    direction=DIRECTION_HIGHER_IS_BETTER,
                    normalization_mode=NORM_MODE_PERCENT_0_100,
                    display_order=2,
                ),
            ]
        )
        await db.flush()

        for drv_name, val in [
            ("Alex", 20.0),
            ("Blair", 95.0),
            ("Cara", 100.0),
            ("Drew", 60.0),
            ("Erin", 50.0),
            ("Devon", 99.0),
        ]:
            db.add(
                DriverRankingValueORM(
                    driver_name=drv_name,
                    metric_key="legacy_quality",
                    numeric_value=val,
                    updated_by="fleet.manager@example.com",
                    updated_at=now_utc,
                )
            )

        if include_override_for is not None:
            db.add(
                DriverRankOverrideORM(
                    driver_name=include_override_for,
                    manual_rank=override_rank,
                    override_reason="Manager training pin",
                    updated_by="fleet.manager@example.com",
                    updated_at=now_utc,
                )
            )

        # Roster rows for scheduler_display_names
        for drv in drivers:
            db.add(DriverProfileORM(name=drv.name, shift_type=drv.shift_type))

        # Cycle & active assignments inside [2026-12-09, 2026-12-22]
        db.add(
            CycleDateConfigORM(
                id=1,
                week1_start=_WINDOW_START,
                cycle_length_days=_LOOKBACK_DAYS,
            )
        )
        db.add(
            ActiveScheduleMetadataORM(
                id=PRIMARY_ACTIVE_META_ID,
                status="OPTIMAL",
                grid_lookup_serialized={},
                driver_lookup_serialized={},
            )
        )

        def _add_assignments(
            drv_name: str, vehicle: str, shift: str, count: int
        ) -> None:
            for day_idx in range(count):
                cal_iso = (_WINDOW_START + timedelta(days=day_idx)).isoformat()
                db.add(
                    AssignmentRecordORM(
                        day_idx=day_idx,
                        week_num=1 if day_idx < 7 else 2,
                        day_label=f"Day {day_idx + 1}",
                        calendar_date=cal_iso,
                        vehicle=vehicle,
                        shift=shift,
                        driver=drv_name,
                    )
                )

        _add_assignments("Alex", "V1", "Morning", 6)
        _add_assignments("Blair", "V2", "Morning", 10)
        _add_assignments("Cara", "V3", "Morning", 6)
        _add_assignments("Drew", "V4", "Morning", 2)
        _add_assignments("Erin", "V5", "Afternoon", 6)
        _add_assignments("Devon", "V6", "Morning", 6)

        # Attendance ledgers:
        # Blair: 1 unexcused tardy on 2026-12-10
        db.add(
            TardinessRecordORM(
                week_of=_WINDOW_START.isoformat(),
                day_idx=1,
                day_label="Day 2",
                calendar_date="2026-12-10",
                driver="Blair",
                vehicle="V2",
                shift="Morning",
                is_excused=False,
                incident_category="unexcused_tardy",
                minutes_late=15,
                notes="Late arrival",
                created_at=now_utc,
            )
        )
        # Cara: 1 unexcused call-out on 2026-12-11
        db.add(
            CallOutRecordORM(
                week_of=_WINDOW_START.isoformat(),
                day_idx=2,
                day_label="Day 3",
                calendar_date="2026-12-11",
                driver="Cara",
                vehicle="V3",
                shift="Morning",
                is_excused=False,
                incident_category="unexcused_callout",
                notes="No-show",
                created_at=now_utc,
            )
        )

        # Archived performance-only driver
        archived = PerformanceArchivedDriverORM(
            display_label="Old Pete",
            normalized_label="old pete",
            samsara_driver_id="EXT-PETE",
            created_by="fleet.manager@example.com",
            created_at=now_utc,
        )
        db.add(archived)
        await db.flush()

        # Committed Samsara batch
        batch = SamsaraImportBatchORM(
            status="committed",
            window_start_date=_WINDOW_START,
            window_end_date=_AS_OF,
            source_basenames_json=["shifts.csv"],
            file_sha256_hashes_json={"shifts.csv": "a" * 64},
            content_set_digest="b" * 64,
            preview_digest="c" * 64,
            inserted_shift_count=17,
            updated_shift_count=0,
            unchanged_shift_count=0,
            skipped_shift_count=0,
            actor="fleet.manager@example.com",
            created_at=now_utc,
            committed_at=now_utc,
            version=1,
        )
        db.add(batch)
        await db.flush()

        def _shift_row(
            *,
            canon_key: str,
            s_date: date,
            drive_s: int,
            speed_s: int,
            tracked_s: int | None,
            tag: str,
        ) -> SamsaraShiftRecordORM:
            return SamsaraShiftRecordORM(
                canonical_driver_key=canon_key,
                shift_date=s_date,
                driving_seconds=drive_s,
                break_seconds=1800,
                speeding_seconds=speed_s,
                on_duty_seconds=drive_s + 3600,
                speed_tracked_seconds=tracked_s,
                duty_record_incomplete=False,
                quality_codes_json=[],
                samsara_shift_id=f"SHF-{tag}",
                natural_shift_key=f"{canon_key}|{s_date.isoformat()}|{tag}",
                source_import_batch_id=batch.id,
                last_updated_batch_id=batch.id,
                version=1,
            )

        # Alex: 3 shifts @ 390m (23,400s), 60s speeding / 18,000s tracked (0.3333%)
        for i in range(3):
            db.add(
                _shift_row(
                    canon_key="scheduler:alex",
                    s_date=_WINDOW_START + timedelta(days=i),
                    drive_s=23400,
                    speed_s=60,
                    tracked_s=18000,
                    tag=f"alex-{i}",
                )
            )
        # Blair: 3 shifts @ 260m (15,600s), 360s speeding / 18,000s tracked (2.0%)
        for i in range(3):
            db.add(
                _shift_row(
                    canon_key="scheduler:blair",
                    s_date=_WINDOW_START + timedelta(days=i),
                    drive_s=15600,
                    speed_s=360,
                    tracked_s=18000,
                    tag=f"blair-{i}",
                )
            )
        # Cara: 2 shifts @ 390m (23,400s), speed_tracked=None (unavailable; drive n=2 < min=3)
        for i in range(2):
            db.add(
                _shift_row(
                    canon_key="scheduler:cara",
                    s_date=_WINDOW_START + timedelta(days=i),
                    drive_s=23400,
                    speed_s=120,
                    tracked_s=None,
                    tag=f"cara-{i}",
                )
            )
        # Erin: 3 shifts @ 390m (23,400s), speed_tracked=None (speed unavailable)
        for i in range(3):
            db.add(
                _shift_row(
                    canon_key="scheduler:erin",
                    s_date=_WINDOW_START + timedelta(days=i),
                    drive_s=23400,
                    speed_s=30,
                    tracked_s=None,
                    tag=f"erin-{i}",
                )
            )
        # Devon (Inactive) & Old Pete (Archived) extreme outliers (must NEVER skew fleet_minmax!)
        for i in range(3):
            db.add(
                _shift_row(
                    canon_key="scheduler:devon",
                    s_date=_WINDOW_START + timedelta(days=i),
                    drive_s=23400,
                    speed_s=9000,
                    tracked_s=18000,
                    tag=f"devon-{i}",
                )
            )
            db.add(
                _shift_row(
                    canon_key=f"archived:{archived.id}",
                    s_date=_WINDOW_START + timedelta(days=i),
                    drive_s=23400,
                    speed_s=14400,
                    tracked_s=18000,
                    tag=f"pete-{i}",
                )
            )

        await db.commit()
    return drivers


# ==============================================================================
# 1. MODULE BOUNDARY & ACTIVATION INACCESSIBILITY CHECKS
# ==============================================================================


def test_zero_streamlit_imports_in_comparison_and_ranking_store() -> None:
    """Zero `streamlit` imports in `src/scorecard_comparison.py` and `src/ranking_store.py`."""
    for rel_path in ("src/scorecard_comparison.py", "src/ranking_store.py"):
        source = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
        tree = ast.parse(source, filename=rel_path)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("streamlit"), (
                        f"Forbidden streamlit import in {rel_path}: {alias.name}"
                    )
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert not mod.startswith("streamlit"), (
                    f"Forbidden streamlit import in {rel_path}: from {mod}"
                )


def test_reviewed_mode_switching_entrypoints_and_shared_helpers_in_row_24c() -> None:
    """Row 24c exposes only reviewed switch entrypoints, keeps default off, and deduplicates helpers."""
    expected = {
        "activate_scorecard_ranking_inputs",
        "deactivate_scorecard_ranking_inputs",
    }
    for mod in (comparison_mod, ranking_store_mod):
        exported = [name for name in dir(mod) if not name.startswith("_")]
        activation_names = {
            name
            for name in exported
            if "activate" in name.lower() or "switch_mode" in name.lower()
        }
        assert activation_names == expected, (
            f"Unexpected activation surface in {mod.__name__}: {sorted(activation_names)}"
        )

    assert RankingPolicyConfig().use_scorecard_ranking_inputs is False
    # Verify src/scorecard_comparison.py reuses canonical helpers from src/ranking_store.py
    comp_source = (REPO_ROOT / "src" / "scorecard_comparison.py").read_text(
        encoding="utf-8"
    )
    comp_tree = ast.parse(comp_source)
    defined_funcs = {
        node.name
        for node in ast.walk(comp_tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    assert "_serialize_policy" not in defined_funcs
    assert "_shift_sort_key" not in defined_funcs


@pytest.mark.asyncio
async def test_direct_activation_via_update_ranking_policy_remains_blocked(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """Direct off->on activation via `update_ranking_policy` raises ValueError with zero persistence."""
    _, factory = sqlite_env
    await _seed_comparison_db(factory, use_scorecard_ranking_inputs=False)

    with pytest.raises(ValueError, match="use_scorecard_ranking_inputs"):
        await update_ranking_policy(
            RankingPolicyConfig(use_scorecard_ranking_inputs=True),
            auth_context=_MGR,
            session_factory=factory,
        )

    async with factory() as db:
        row = await db.get(RankingPolicyConfigORM, 1)
        assert row is not None
        assert row.use_scorecard_ranking_inputs is False


# ==============================================================================
# 2. FAIL-CLOSED RBAC BEFORE ANY SQL
# ==============================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_ctx",
    [
        None,
        AuthContext.unauthenticated(),
        AuthContext.driver(passcode_version=1),
        AuthContext.driver(
            passcode_version=1,
            driver_name="Alex",
            driver_pin_verified=True,
            driver_pin_version=1,
        ),
    ],
    ids=["none_with_ambient_manager", "unauthenticated", "driver_no_pin", "driver_pin"],
)
async def test_comparison_denies_unauthorized_callers_before_any_sql(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    monkeypatch: pytest.MonkeyPatch,
    bad_ctx: AuthContext | None,
) -> None:
    """Both session-bound and standalone comparison entrypoints fail closed BEFORE ANY SQL."""
    engine, factory = sqlite_env
    drivers = await _seed_comparison_db(factory)

    # Plant an ambient manager session in st.session_state to prove None NEVER falls back.
    fake_state = AttrDict(
        {
            "auth_role": "manager",
            "manager_mode": True,
            SESSION_MANAGER_EMAIL_KEY: "ambient.manager@example.com",
        }
    )
    monkeypatch.setattr(st, "session_state", fake_state, raising=False)

    stmts, listener = _capture_sql(engine)
    try:
        with pytest.raises(AuthorizationError):
            await compute_scorecard_mode_comparison(
                drivers,
                auth_context=bad_ctx,
                as_of_date=_AS_OF,
                session_factory=factory,
            )

        async with factory() as db:
            with pytest.raises(AuthorizationError):
                await compute_scorecard_mode_comparison_in_session(
                    db,
                    drivers,
                    auth_context=bad_ctx,
                    as_of_date=_AS_OF,
                )
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", listener)

    assert stmts == [], f"Unauthorized comparison executed SQL: {stmts}"


# ==============================================================================
# 3. SINGLE READ-ONLY DATA CUT & EMPTY UNSEEDED DB ZERO-WRITES
# ==============================================================================


@pytest.mark.asyncio
async def test_comparison_empty_unseeded_db_performs_zero_writes(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """Comparing on a completely empty unseeded DB executes 0 write SQL and leaves DB unseeded."""
    engine, factory = sqlite_env
    drivers = [
        _make_driver("Alex", shift_type="Morning"),
        _make_driver("Blair", shift_type="Morning"),
    ]

    stmts, listener = _capture_sql(engine)
    try:
        result = await compute_scorecard_mode_comparison(
            drivers,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            session_factory=factory,
        )
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", listener)

    _assert_no_write_sql(stmts)
    assert result.as_of_date == _AS_OF
    assert result.window == DateWindow(
        start_date=_AS_OF - timedelta(days=59), end_date=_AS_OF
    )
    assert result.current_policy.use_scorecard_ranking_inputs is False
    assert result.proposed_policy.use_scorecard_ranking_inputs is True
    assert result.insufficient_data_driver_count == 2
    for row in result.driver_rows:
        assert row.is_insufficient_data is True
        assert row.scorecard_performance_score == pytest.approx(
            NEUTRAL_NORMALIZED_SCORE
        )

    async with factory() as db:
        assert await db.get(RankingPolicyConfigORM, 1) is None
        metric_rows = (
            (await db.execute(select(RankingMetricDefinitionORM))).scalars().all()
        )
        assert metric_rows == []


@pytest.mark.asyncio
async def test_comparison_exact_attribution_deltas_skipped_reasons_and_zero_writes(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """Proves exact legacy vs scorecard ranks, scores, identical tiers, skipped reasons, and 0 writes."""
    engine, factory = sqlite_env
    drivers = await _seed_comparison_db(factory, use_scorecard_ranking_inputs=False)

    stmts, listener = _capture_sql(engine)
    try:
        result = await compute_scorecard_mode_comparison(
            drivers,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            session_factory=factory,
        )
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", listener)

    _assert_no_write_sql(stmts)

    assert isinstance(result, ScorecardModeComparisonResult)
    assert result.as_of_date == _AS_OF
    assert result.window == DateWindow(start_date=_WINDOW_START, end_date=_AS_OF)
    assert result.current_policy.use_scorecard_ranking_inputs is False
    assert result.proposed_policy.use_scorecard_ranking_inputs is True

    # Inactive (Devon) and Archived (Old Pete) MUST be excluded from both modes.
    expected_active = {"Alex", "Blair", "Cara", "Drew", "Erin"}
    assert set(result.legacy_snapshots.keys()) == expected_active
    assert set(result.scorecard_snapshots.keys()) == expected_active
    assert {r.driver_name for r in result.driver_rows} == expected_active
    assert {e.driver_name for e in result.impact_entries} == expected_active

    # DB policy MUST remain False (shadow comparison never activates or persists).
    async with factory() as db:
        pol_row = await db.get(RankingPolicyConfigORM, 1)
        assert pol_row is not None
        assert pol_row.use_scorecard_ranking_inputs is False

    # Legacy snapshots match live read-only loader bit-for-bit.
    live_legacy = await compute_live_ranking_snapshots_db(
        None,
        drivers,
        auth_context=_MGR,
        as_of_date=_AS_OF,
        session_factory=factory,
    )
    assert result.legacy_snapshots == live_legacy

    # Scorecard snapshots match live read-only loader under shadow policy_override bit-for-bit.
    live_shadow_sc = await compute_live_ranking_snapshots_db(
        None,
        drivers,
        auth_context=_MGR,
        as_of_date=_AS_OF,
        policy_override=result.proposed_policy,
        session_factory=factory,
    )
    assert result.scorecard_snapshots == live_shadow_sc

    rows_by_name = {row.driver_name: row for row in result.driver_rows}
    impacts_by_name = {entry.driver_name: entry for entry in result.impact_entries}

    # --- Alex: Legacy #3 (44.0) -> Scorecard #1 (100.0), Tier 1 unchanged ---
    # Morning Tier 1 order in legacy: Blair (93.5, #1), Drew (72.0, #2), Alex (44.0, #3), Cara Tier 2 (#4)
    # Morning Tier 1 order in scorecard: Alex (100.0, #1), Blair (60.3333, #2), Drew (50.0, #3), Cara Tier 2 (#4)
    alex = rows_by_name["Alex"]
    assert alex.tier == 1
    assert alex.attendance_reliability_pct == pytest.approx(100.0)
    assert alex.legacy_final_shift_rank == 3
    assert alex.scorecard_final_shift_rank == 1
    assert alex.rank_delta == 2  # moved up 2 spots (#3 -> #1)
    assert alex.legacy_performance_score == pytest.approx(44.0)
    assert alex.scorecard_performance_score == pytest.approx(100.0)
    assert alex.score_delta == pytest.approx(56.0)
    assert alex.is_insufficient_data is False
    assert (SCORECARD_METRIC_TARGET_ATTAINMENT, MetricSkipReason.ZERO_WEIGHT.value) in (
        alex.scorecard_skipped_metrics
    )
    assert (SCORECARD_METRIC_SHORT_SHIFT_RATE, MetricSkipReason.ZERO_WEIGHT.value) in (
        alex.scorecard_skipped_metrics
    )
    alex_sc_keys = {c.metric_key: c for c in alex.scorecard_contributions}
    assert alex_sc_keys[SCORECARD_METRIC_CREDITED_DRIVE].status == "scored"
    assert alex_sc_keys[
        SCORECARD_METRIC_CREDITED_DRIVE
    ].weighted_points == pytest.approx(50.0)
    assert alex_sc_keys[SCORECARD_METRIC_ON_TIME].status == "scored"
    assert alex_sc_keys[SCORECARD_METRIC_ON_TIME].weighted_points == pytest.approx(30.0)
    assert alex_sc_keys[SCORECARD_METRIC_POOLED_SPEEDING].status == "scored"
    assert alex_sc_keys[
        SCORECARD_METRIC_POOLED_SPEEDING
    ].weighted_points == pytest.approx(20.0)
    assert alex_sc_keys[SCORECARD_METRIC_POOLED_SPEEDING].provenance == (
        SpeedingProvenance.EXACT_SHIFT.value
    )
    assert "Moved up 2" in alex.attribution_summary
    assert "Credited Drive Score %" in alex.attribution_summary

    # --- Blair: Legacy #1 (93.5) -> Scorecard #2 (60.3333), Tier 1 unchanged ---
    blair = rows_by_name["Blair"]
    assert blair.tier == 1
    assert blair.attendance_reliability_pct == pytest.approx(95.0)
    assert blair.legacy_final_shift_rank == 1
    assert blair.scorecard_final_shift_rank == 2
    assert blair.rank_delta == -1  # moved down 1 spot (#1 -> #2)
    assert blair.legacy_performance_score == pytest.approx(93.5)
    expected_blair_sc = round(
        (50.0 * (260.0 / 390.0 * 100.0) + 30.0 * 90.0 + 20.0 * 0.0) / 100.0, 4
    )
    assert blair.scorecard_performance_score == pytest.approx(
        expected_blair_sc, abs=1e-4
    )
    assert blair.score_delta == pytest.approx(
        round(expected_blair_sc - 93.5, 4), abs=1e-4
    )
    assert "Moved down 1" in blair.attribution_summary

    # --- Cara: Tier 2 in BOTH modes (#4 -> #4); drive insufficient_sample, speed unavailable ---
    cara = rows_by_name["Cara"]
    assert cara.tier == 2
    assert result.legacy_snapshots["Cara"].tier == 2
    assert result.scorecard_snapshots["Cara"].tier == 2
    assert cara.legacy_final_shift_rank == 4
    assert cara.scorecard_final_shift_rank == 4
    assert cara.rank_delta == 0
    assert cara.legacy_performance_score == pytest.approx(100.0)
    assert cara.scorecard_performance_score == pytest.approx(100.0)
    assert cara.score_delta == pytest.approx(0.0)
    assert cara.is_insufficient_data is False
    cara_skipped = dict(cara.scorecard_skipped_metrics)
    assert (
        cara_skipped[SCORECARD_METRIC_CREDITED_DRIVE]
        == MetricSkipReason.INSUFFICIENT_SAMPLE.value
    )
    assert (
        cara_skipped[SCORECARD_METRIC_POOLED_SPEEDING]
        == MetricSkipReason.UNAVAILABLE.value
    )
    assert "Unchanged at #4" in cara.attribution_summary
    assert "insufficient sample" in cara.attribution_summary

    # --- Drew: Tier 1 Grace; ALL scorecard metrics skipped -> Neutral 50.0 & is_insufficient_data ---
    drew = rows_by_name["Drew"]
    assert drew.tier == 1
    assert drew.in_grace_period is True
    assert drew.legacy_final_shift_rank == 2
    assert drew.scorecard_final_shift_rank == 3
    assert drew.rank_delta == -1
    assert drew.legacy_performance_score == pytest.approx(72.0)
    assert drew.scorecard_performance_score == pytest.approx(NEUTRAL_NORMALIZED_SCORE)
    assert drew.is_insufficient_data is True
    drew_skipped = dict(drew.scorecard_skipped_metrics)
    assert (
        drew_skipped[SCORECARD_METRIC_CREDITED_DRIVE]
        == MetricSkipReason.UNAVAILABLE.value
    )
    assert (
        drew_skipped[SCORECARD_METRIC_ON_TIME]
        == MetricSkipReason.INSUFFICIENT_SAMPLE.value
    )
    assert (
        drew_skipped[SCORECARD_METRIC_POOLED_SPEEDING]
        == MetricSkipReason.UNAVAILABLE.value
    )
    assert "Insufficient Performance Data" in drew.attribution_summary

    # --- Erin: Afternoon #1 -> #1; speed unavailable -> renormalized (50*100 + 30*100)/80 = 100.0 ---
    erin = rows_by_name["Erin"]
    assert erin.shift_type == "Afternoon"
    assert erin.tier == 1
    assert erin.legacy_final_shift_rank == 1
    assert erin.scorecard_final_shift_rank == 1
    assert erin.rank_delta == 0
    assert erin.legacy_performance_score == pytest.approx(65.0)
    assert erin.scorecard_performance_score == pytest.approx(100.0)
    assert erin.score_delta == pytest.approx(35.0)
    assert dict(erin.scorecard_skipped_metrics)[SCORECARD_METRIC_POOLED_SPEEDING] == (
        MetricSkipReason.UNAVAILABLE.value
    )

    assert (
        result.moved_driver_count == 3
    )  # Alex, Blair, Drew moved; Cara & Erin unchanged
    assert result.insufficient_data_driver_count == 1  # Drew

    # Verify RankingImpactEntry fields match independent expectations & DriverModeComparisonRow
    for drv_name, row in rows_by_name.items():
        entry = impacts_by_name[drv_name]
        assert entry == RankingImpactEntry(
            driver_name=row.driver_name,
            shift_type=row.shift_type,
            mode="scorecard",
            before_rank=row.legacy_final_shift_rank,
            after_rank=row.scorecard_final_shift_rank,
            before_score=row.legacy_performance_score,
            after_score=row.scorecard_performance_score,
            before_tier=row.tier,
            after_tier=row.tier,
        )


@pytest.mark.asyncio
async def test_comparison_insufficient_comparative_peers_and_manual_pin_attribution(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """Proves `insufficient_comparative_peers` when only 1 active driver has verified speed, plus manual pin attribution."""
    engine, factory = sqlite_env
    # Pin Alex to #1 so final rank stays #1 while computed rank moves #2 -> #1.
    full_drivers = await _seed_comparison_db(
        factory,
        use_scorecard_ranking_inputs=False,
        include_override_for="Alex",
        override_rank=1,
    )
    # Roster with ONLY Alex (verified speed), Cara (missing speed), Erin (missing speed), Devon (Inactive)
    # -> Only 1 active driver has verified speed => `insufficient_comparative_peers` for Alex!
    subset_roster = [
        d for d in full_drivers if d.name in {"Alex", "Cara", "Erin", "Devon"}
    ]

    stmts, listener = _capture_sql(engine)
    try:
        result = await compute_scorecard_mode_comparison(
            subset_roster,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            session_factory=factory,
        )
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", listener)

    _assert_no_write_sql(stmts)

    rows_by_name = {r.driver_name: r for r in result.driver_rows}
    assert set(rows_by_name.keys()) == {"Alex", "Cara", "Erin"}

    alex = rows_by_name["Alex"]
    assert alex.is_manually_overridden is True
    assert alex.manual_rank == 1
    assert alex.legacy_final_shift_rank == 1
    assert alex.scorecard_final_shift_rank == 1
    assert alex.rank_delta == 0
    assert dict(alex.scorecard_skipped_metrics)[SCORECARD_METRIC_POOLED_SPEEDING] == (
        MetricSkipReason.INSUFFICIENT_COMPARATIVE_PEERS.value
    )
    assert "manual pin #1" in alex.attribution_summary
    assert "<2 eligible drivers" in alex.attribution_summary


# ==============================================================================
# 4. REPEAT COMPARISON WITH DIFFERENT ROSTER (ZERO STALE CACHE, ZERO WRITES)
# ==============================================================================


@pytest.mark.asyncio
async def test_repeat_comparison_with_different_roster_reflects_immediately_zero_writes(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """Repeating comparison with added, removed, and deactivated drivers updates both modes immediately with 0 writes."""
    engine, factory = sqlite_env
    roster_v1 = await _seed_comparison_db(factory, use_scorecard_ranking_inputs=False)

    stmts, listener = _capture_sql(engine)
    try:
        comp_v1 = await compute_scorecard_mode_comparison(
            roster_v1,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            session_factory=factory,
        )

        # Roster v2: deactivate Blair, remove Drew, add brand-new active driver "Fiona" (Morning)
        roster_v2 = [
            replace(d, status="Inactive") if d.name == "Blair" else d
            for d in roster_v1
            if d.name != "Drew"
        ] + [_make_driver("Fiona", shift_type="Morning", status="Active")]

        comp_v2 = await compute_scorecard_mode_comparison(
            roster_v2,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            session_factory=factory,
        )

        # Roster v3: empty / all-inactive roster
        roster_v3 = [replace(d, status="Inactive") for d in roster_v1]
        comp_v3 = await compute_scorecard_mode_comparison(
            roster_v3,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            session_factory=factory,
        )
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", listener)

    _assert_no_write_sql(stmts)

    # v1 had Blair active -> Alex had 2 comparative speed peers (Alex + Blair)
    v1_rows = {r.driver_name: r for r in comp_v1.driver_rows}
    assert "Blair" in v1_rows
    assert "Drew" in v1_rows
    assert "Fiona" not in v1_rows
    assert SCORECARD_METRIC_POOLED_SPEEDING not in dict(
        v1_rows["Alex"].scorecard_skipped_metrics
    )

    # v2 deactivated Blair, removed Drew, added Fiona -> Blair & Drew & Devon excluded,
    # Fiona included with neutral 50.0 / is_insufficient_data=True,
    # and Alex now loses comparative speed peer -> insufficient_comparative_peers!
    v2_rows = {r.driver_name: r for r in comp_v2.driver_rows}
    assert set(v2_rows.keys()) == {"Alex", "Cara", "Erin", "Fiona"}
    assert "Blair" not in comp_v2.legacy_snapshots
    assert "Blair" not in comp_v2.scorecard_snapshots
    assert "Devon" not in comp_v2.scorecard_snapshots
    assert v2_rows["Fiona"].is_insufficient_data is True
    assert v2_rows["Fiona"].scorecard_performance_score == pytest.approx(
        NEUTRAL_NORMALIZED_SCORE
    )
    assert (
        dict(v2_rows["Alex"].scorecard_skipped_metrics)[
            SCORECARD_METRIC_POOLED_SPEEDING
        ]
        == MetricSkipReason.INSUFFICIENT_COMPARATIVE_PEERS.value
    )

    # v3 has zero active drivers
    assert comp_v3.legacy_snapshots == {}
    assert comp_v3.scorecard_snapshots == {}
    assert comp_v3.driver_rows == ()
    assert comp_v3.impact_entries == ()
    assert comp_v3.moved_driver_count == 0
    assert comp_v3.insufficient_data_driver_count == 0


# ==============================================================================
# 5. REUSABLE `build_ranking_impact_entries` CONTRACT (SHARED WITH WAVE 6A 25c)
# ==============================================================================


@pytest.mark.asyncio
async def test_build_ranking_impact_entries_pure_contract_for_both_modes(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """`build_ranking_impact_entries` handles added/removed/changed drivers and rejects bad modes."""
    _, factory = sqlite_env
    drivers = await _seed_comparison_db(factory, use_scorecard_ranking_inputs=False)
    comp = await compute_scorecard_mode_comparison(
        drivers,
        auth_context=_MGR,
        as_of_date=_AS_OF,
        session_factory=factory,
    )

    # Simulate before/after where one driver is added and one is removed.
    before_subset = {k: v for k, v in comp.legacy_snapshots.items() if k != "Erin"}
    after_subset = {k: v for k, v in comp.scorecard_snapshots.items() if k != "Drew"}

    entries = build_ranking_impact_entries(before_subset, after_subset, mode="legacy")
    by_name = {e.driver_name: e for e in entries}

    assert by_name["Erin"].before_rank is None
    assert by_name["Erin"].before_score is None
    assert by_name["Erin"].before_tier is None
    assert (
        by_name["Erin"].after_rank == comp.scorecard_snapshots["Erin"].final_shift_rank
    )
    assert by_name["Erin"].mode == "legacy"

    assert by_name["Drew"].after_rank is None
    assert by_name["Drew"].after_score is None
    assert by_name["Drew"].after_tier is None
    assert by_name["Drew"].before_rank == comp.legacy_snapshots["Drew"].final_shift_rank

    with pytest.raises(ValueError, match="mode"):
        build_ranking_impact_entries({}, {}, mode="invalid_mode")


@pytest.mark.asyncio
async def test_comparison_in_session_matches_standalone_and_policy_override(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """Session-bound and standalone entrypoints return identical results and honor `policy_override`."""
    engine, factory = sqlite_env
    drivers = await _seed_comparison_db(factory, use_scorecard_ranking_inputs=False)

    custom_override = RankingPolicyConfig(
        lookback_days=_LOOKBACK_DAYS,
        driving_target_minutes=390,
        min_performance_shifts=2,  # Now Cara's 2 shifts become eligible for credited_drive_score!
        scorecard_drive_weight=Decimal(50),
        scorecard_on_time_weight=Decimal(30),
        scorecard_speed_weight=Decimal(20),
    )

    stmts, listener = _capture_sql(engine)
    try:
        async with factory() as db:
            in_sess = await compute_scorecard_mode_comparison_in_session(
                db,
                drivers,
                auth_context=_MGR,
                as_of_date=_AS_OF,
                policy_override=custom_override,
            )
        standalone = await compute_scorecard_mode_comparison(
            drivers,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            policy_override=custom_override,
            session_factory=factory,
        )
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", listener)

    _assert_no_write_sql(stmts)
    assert in_sess == standalone
    assert in_sess.current_policy == custom_override
    assert in_sess.proposed_policy == replace(
        custom_override, use_scorecard_ranking_inputs=True
    )

    # With min_performance_shifts=2, Cara's 2 shifts @ 390m are now eligible!
    cara_row = next(r for r in in_sess.driver_rows if r.driver_name == "Cara")
    assert SCORECARD_METRIC_CREDITED_DRIVE not in dict(
        cara_row.scorecard_skipped_metrics
    )


@pytest.mark.asyncio
async def test_comparison_when_scorecard_already_enabled_still_compares_both_modes(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """When DB policy already has scorecard mode ON, legacy_snapshots still computes legacy mode."""
    engine, factory = sqlite_env
    drivers = await _seed_comparison_db(factory, use_scorecard_ranking_inputs=True)

    stmts, listener = _capture_sql(engine)
    try:
        result = await compute_scorecard_mode_comparison(
            drivers,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            session_factory=factory,
        )
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", listener)

    _assert_no_write_sql(stmts)
    assert result.current_policy.use_scorecard_ranking_inputs is True
    assert result.proposed_policy.use_scorecard_ranking_inputs is True
    rows_by_name = {r.driver_name: r for r in result.driver_rows}
    # Legacy score for Alex is still 44.0 while scorecard score is 100.0
    assert rows_by_name["Alex"].legacy_performance_score == pytest.approx(44.0)
    assert rows_by_name["Alex"].scorecard_performance_score == pytest.approx(100.0)
    assert rows_by_name["Alex"].rank_delta == 2


@pytest.mark.asyncio
async def test_comparison_reflects_performance_exception_in_scorecard_mode_only(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """An operational drive-time exception affects scorecard attribution without changing legacy."""
    engine, factory = sqlite_env
    drivers = await _seed_comparison_db(
        factory,
        use_scorecard_ranking_inputs=False,
        min_performance_shifts=2,
    )
    now_utc = datetime(2026, 12, 22, 18, 0, tzinfo=UTC)

    # Add a 4th shift for Blair (60 min) excused via vehicle_failure (exclude_from_drive_time=True).
    # Without exception, Blair's 4 shifts would average (3*260 + 60)/4 = 210m (53.8462%).
    # With exception, eligible_n=3 @ 260m (66.6667%) — legacy score remains 93.5!
    async with factory() as db:
        batch_id = (
            await db.execute(select(SamsaraImportBatchORM.id).limit(1))
        ).scalar_one()
        short_shift = SamsaraShiftRecordORM(
            canonical_driver_key="scheduler:blair",
            shift_date=_WINDOW_START + timedelta(days=4),
            driving_seconds=3600,
            break_seconds=600,
            speeding_seconds=0,
            on_duty_seconds=7200,
            speed_tracked_seconds=3600,
            duty_record_incomplete=False,
            quality_codes_json=[],
            samsara_shift_id="SHF-blair-short",
            natural_shift_key="scheduler:blair|2026-12-13|blair-short",
            source_import_batch_id=batch_id,
            last_updated_batch_id=batch_id,
            version=1,
        )
        db.add(short_shift)
        await db.flush()
        db.add(
            PerformanceExceptionORM(
                canonical_driver_key="scheduler:blair",
                shift_date=_WINDOW_START + timedelta(days=4),
                samsara_shift_record_id=short_shift.id,
                logical_shift_key=short_shift.natural_shift_key,
                category="vehicle_failure",
                notes="Flat tire mid-route",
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
                created_at=now_utc,
                updated_at=now_utc,
            )
        )
        await db.commit()

    stmts, listener = _capture_sql(engine)
    try:
        result = await compute_scorecard_mode_comparison(
            drivers,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            session_factory=factory,
        )
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", listener)

    _assert_no_write_sql(stmts)
    blair = next(r for r in result.driver_rows if r.driver_name == "Blair")
    assert blair.legacy_performance_score == pytest.approx(93.5)
    sc_by_key = {c.metric_key: c for c in blair.scorecard_contributions}
    assert sc_by_key[SCORECARD_METRIC_CREDITED_DRIVE].eligible_n == 3
    assert sc_by_key[SCORECARD_METRIC_CREDITED_DRIVE].raw_value == pytest.approx(
        260.0 / 390.0 * 100.0, abs=1e-4
    )


@pytest.mark.asyncio
async def test_build_scorecard_mode_comparison_rejects_invalid_invariants(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """`build_scorecard_mode_comparison` fails closed on mismatched keys, tier drift, or non-scorecard proposed_policy."""
    _, factory = sqlite_env
    drivers = await _seed_comparison_db(factory, use_scorecard_ranking_inputs=False)
    comp = await compute_scorecard_mode_comparison(
        drivers,
        auth_context=_MGR,
        as_of_date=_AS_OF,
        session_factory=factory,
    )

    with pytest.raises(ValueError, match="use_scorecard_ranking_inputs=True"):
        build_scorecard_mode_comparison(
            as_of_date=comp.as_of_date,
            window=comp.window,
            current_policy=comp.current_policy,
            proposed_policy=replace(
                comp.proposed_policy, use_scorecard_ranking_inputs=False
            ),
            legacy_snapshots=comp.legacy_snapshots,
            scorecard_snapshots=comp.scorecard_snapshots,
        )

    mismatched_tier_sc = dict(comp.scorecard_snapshots)
    mismatched_tier_sc["Alex"] = replace(comp.scorecard_snapshots["Alex"], tier=2)
    with pytest.raises(ValueError, match="Stage 1 tier mismatch"):
        build_scorecard_mode_comparison(
            as_of_date=comp.as_of_date,
            window=comp.window,
            current_policy=comp.current_policy,
            proposed_policy=comp.proposed_policy,
            legacy_snapshots=comp.legacy_snapshots,
            scorecard_snapshots=mismatched_tier_sc,
        )

    dropped_key_sc = {k: v for k, v in comp.scorecard_snapshots.items() if k != "Erin"}
    with pytest.raises(ValueError, match="identical driver keys"):
        build_scorecard_mode_comparison(
            as_of_date=comp.as_of_date,
            window=comp.window,
            current_policy=comp.current_policy,
            proposed_policy=comp.proposed_policy,
            legacy_snapshots=comp.legacy_snapshots,
            scorecard_snapshots=dropped_key_sc,
        )


# ==============================================================================
# 6. ROW 23b — ACTOR-BOUND CONSENT FINGERPRINT & STALE INVALIDATION
# ==============================================================================

_MGR_B = AuthContext.manager("second.manager@example.com")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_ctx",
    [
        None,
        AuthContext.unauthenticated(),
        AuthContext.driver(passcode_version=1),
        AuthContext.driver(
            passcode_version=1,
            driver_name="Alex",
            driver_pin_verified=True,
            driver_pin_version=1,
        ),
    ],
    ids=[
        "none_with_ambient_manager",
        "unauthenticated",
        "driver_no_pin",
        "driver_pin",
    ],
)
async def test_verify_activation_comparison_denies_unauthorized_before_any_sql(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    monkeypatch: pytest.MonkeyPatch,
    bad_ctx: AuthContext | None,
) -> None:
    """Consent verification fails closed with AuthorizationError BEFORE ANY SQL."""
    engine, factory = sqlite_env
    drivers = await _seed_comparison_db(factory)

    fake_state = AttrDict(
        {
            "auth_role": "manager",
            "manager_mode": True,
            SESSION_MANAGER_EMAIL_KEY: "ambient.manager@example.com",
        }
    )
    monkeypatch.setattr(st, "session_state", fake_state, raising=False)

    stmts, listener = _capture_sql(engine)
    try:
        with pytest.raises(AuthorizationError):
            await verify_activation_comparison(
                drivers,
                reviewed_fingerprint="a" * 64,
                auth_context=bad_ctx,
                as_of_date=_AS_OF,
                session_factory=factory,
            )
        async with factory() as db:
            with pytest.raises(AuthorizationError):
                await verify_activation_comparison_in_session(
                    db,
                    drivers,
                    reviewed_fingerprint="a" * 64,
                    auth_context=bad_ctx,
                    as_of_date=_AS_OF,
                )
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", listener)

    assert stmts == [], f"Unauthorized consent verification executed SQL: {stmts}"


@pytest.mark.asyncio
async def test_consent_verification_succeeds_same_manager_unchanged_db_zero_writes(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """Same manager with unchanged DB passes verification with 0 write SQL and stable fingerprint."""
    engine, factory = sqlite_env
    drivers = await _seed_comparison_db(factory, use_scorecard_ranking_inputs=False)

    stmts, listener = _capture_sql(engine)
    try:
        reviewed = await compute_scorecard_mode_comparison(
            drivers,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            session_factory=factory,
        )
        assert reviewed.reviewer_actor == format_manager_actor(_MGR)
        assert reviewed.rule_version == SCORECARD_COMPARISON_RULE_VERSION
        assert len(reviewed.comparison_fingerprint) == 64
        assert all(c in "0123456789abcdef" for c in reviewed.comparison_fingerprint)

        verified = await verify_activation_comparison(
            drivers,
            reviewed_fingerprint=reviewed.comparison_fingerprint,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            session_factory=factory,
        )
        async with factory() as db:
            verified_in_sess = await verify_activation_comparison_in_session(
                db,
                drivers,
                reviewed_fingerprint=reviewed.comparison_fingerprint,
                auth_context=_MGR,
                as_of_date=_AS_OF,
            )
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", listener)

    _assert_no_write_sql(stmts)
    assert verified == reviewed
    assert verified_in_sess == reviewed

    # DB policy MUST remain False (verification never activates).
    async with factory() as db:
        row = await db.get(RankingPolicyConfigORM, 1)
        assert row is not None
        assert row.use_scorecard_ranking_inputs is False


@pytest.mark.asyncio
async def test_consent_rejects_cross_manager_confirmation_with_fresh_diff(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """Manager B submitting Manager A's valid fingerprint raises StaleActivationComparisonError."""
    engine, factory = sqlite_env
    drivers = await _seed_comparison_db(factory, use_scorecard_ranking_inputs=False)

    mgr_a_comp = await compute_scorecard_mode_comparison(
        drivers,
        auth_context=_MGR,
        as_of_date=_AS_OF,
        session_factory=factory,
    )

    stmts, listener = _capture_sql(engine)
    try:
        with pytest.raises(StaleActivationComparisonError) as exc_info:
            await verify_activation_comparison(
                drivers,
                reviewed_fingerprint=mgr_a_comp.comparison_fingerprint,
                auth_context=_MGR_B,
                as_of_date=_AS_OF,
                session_factory=factory,
            )
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", listener)

    _assert_no_write_sql(stmts)
    fresh = exc_info.value.fresh_comparison
    assert fresh.reviewer_actor == format_manager_actor(_MGR_B)
    assert fresh.comparison_fingerprint != mgr_a_comp.comparison_fingerprint
    assert exc_info.value.reason


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_token",
    [True, False, None, 12345, "", "   ", "not-hex", "a" * 63, "A" * 64, "g" * 64],
    ids=[
        "bool_true",
        "bool_false",
        "none",
        "int",
        "empty",
        "whitespace",
        "short_text",
        "too_short_hex",
        "uppercase_hex",
        "non_hex_64",
    ],
)
async def test_consent_rejects_non_string_blank_and_malformed_fingerprints_before_sql(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    bad_token: Any,
) -> None:
    """Bare booleans, None, blanks, and malformed digests are rejected before executing SQL."""
    engine, factory = sqlite_env
    drivers = await _seed_comparison_db(factory)

    stmts, listener = _capture_sql(engine)
    try:
        with pytest.raises((TypeError, ValueError)):
            await verify_activation_comparison(
                drivers,
                reviewed_fingerprint=bad_token,
                auth_context=_MGR,
                as_of_date=_AS_OF,
                session_factory=factory,
            )
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", listener)

    assert stmts == [], f"Malformed fingerprint executed SQL: {stmts}"


@pytest.mark.asyncio
async def test_consent_rejects_tampered_64_hex_fingerprint_with_fresh_comparison(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """A syntactically valid but tampered 64-hex digest raises StaleActivationComparisonError."""
    engine, factory = sqlite_env
    drivers = await _seed_comparison_db(factory)

    stmts, listener = _capture_sql(engine)
    try:
        with pytest.raises(StaleActivationComparisonError) as exc_info:
            await verify_activation_comparison(
                drivers,
                reviewed_fingerprint="0" * 64,
                auth_context=_MGR,
                as_of_date=_AS_OF,
                session_factory=factory,
            )
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", listener)

    _assert_no_write_sql(stmts)
    assert len(exc_info.value.fresh_comparison.comparison_fingerprint) == 64
    assert exc_info.value.fresh_comparison.comparison_fingerprint != "0" * 64


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "policy_mutation",
    [
        {"driving_target_minutes": 360},
        {"scorecard_drive_weight": Decimal("45.0000")},
        {"lookback_days": 30},
    ],
    ids=["driving_target", "drive_weight", "lookback_days"],
)
async def test_consent_invalidated_by_policy_edit(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    policy_mutation: dict[str, Any],
) -> None:
    """Editing policy fields invalidates an earlier reviewed comparison fingerprint."""
    engine, factory = sqlite_env
    drivers = await _seed_comparison_db(factory, use_scorecard_ranking_inputs=False)
    reviewed = await compute_scorecard_mode_comparison(
        drivers,
        auth_context=_MGR,
        as_of_date=_AS_OF,
        session_factory=factory,
    )

    updated_policy = replace(reviewed.current_policy, **policy_mutation)
    await update_ranking_policy(
        updated_policy, auth_context=_MGR, session_factory=factory
    )

    stmts, listener = _capture_sql(engine)
    try:
        with pytest.raises(StaleActivationComparisonError) as exc_info:
            await verify_activation_comparison(
                drivers,
                reviewed_fingerprint=reviewed.comparison_fingerprint,
                auth_context=_MGR,
                as_of_date=_AS_OF,
                session_factory=factory,
            )
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", listener)

    _assert_no_write_sql(stmts)
    assert exc_info.value.fresh_comparison.current_policy == updated_policy
    assert (
        exc_info.value.fresh_comparison.comparison_fingerprint
        != reviewed.comparison_fingerprint
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "roster_mutation",
    ["add_driver", "remove_driver", "deactivate_driver", "change_shift_type"],
)
async def test_consent_invalidated_by_roster_edit(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    roster_mutation: str,
) -> None:
    """Adding, removing, deactivating, or changing shift_type on active roster invalidates consent."""
    engine, factory = sqlite_env
    drivers = await _seed_comparison_db(factory, use_scorecard_ranking_inputs=False)
    reviewed = await compute_scorecard_mode_comparison(
        drivers,
        auth_context=_MGR,
        as_of_date=_AS_OF,
        session_factory=factory,
    )

    if roster_mutation == "add_driver":
        mutated_roster = [*drivers, _make_driver("Fiona", shift_type="Morning")]
    elif roster_mutation == "remove_driver":
        mutated_roster = [d for d in drivers if d.name != "Drew"]
    elif roster_mutation == "deactivate_driver":
        mutated_roster = [
            replace(d, status="Inactive") if d.name == "Blair" else d for d in drivers
        ]
    else:
        mutated_roster = [
            replace(d, shift_type="Afternoon") if d.name == "Alex" else d
            for d in drivers
        ]

    stmts, listener = _capture_sql(engine)
    try:
        with pytest.raises(StaleActivationComparisonError) as exc_info:
            await verify_activation_comparison(
                mutated_roster,
                reviewed_fingerprint=reviewed.comparison_fingerprint,
                auth_context=_MGR,
                as_of_date=_AS_OF,
                session_factory=factory,
            )
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", listener)

    _assert_no_write_sql(stmts)
    assert (
        exc_info.value.fresh_comparison.comparison_fingerprint
        != reviewed.comparison_fingerprint
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "shift_mutation",
    ["version_bump_only", "edit_duration", "insert_shift"],
)
async def test_consent_invalidated_by_samsara_shift_change(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    shift_mutation: str,
) -> None:
    """Shift version bump (even with identical scores), duration edit, or insert invalidates consent."""
    engine, factory = sqlite_env
    drivers = await _seed_comparison_db(factory, use_scorecard_ranking_inputs=False)
    reviewed = await compute_scorecard_mode_comparison(
        drivers,
        auth_context=_MGR,
        as_of_date=_AS_OF,
        session_factory=factory,
    )

    async with factory() as db:
        if shift_mutation == "version_bump_only":
            shift = (
                await db.execute(
                    select(SamsaraShiftRecordORM)
                    .where(
                        SamsaraShiftRecordORM.canonical_driver_key == "scheduler:alex"
                    )
                    .limit(1)
                )
            ).scalar_one()
            shift.version = int(shift.version) + 1
        elif shift_mutation == "edit_duration":
            shift = (
                await db.execute(
                    select(SamsaraShiftRecordORM)
                    .where(
                        SamsaraShiftRecordORM.canonical_driver_key == "scheduler:blair"
                    )
                    .limit(1)
                )
            ).scalar_one()
            shift.driving_seconds = 23400
            shift.version = int(shift.version) + 1
        else:
            batch_id = (
                await db.execute(select(SamsaraImportBatchORM.id).limit(1))
            ).scalar_one()
            db.add(
                SamsaraShiftRecordORM(
                    canonical_driver_key="scheduler:cara",
                    shift_date=_WINDOW_START + timedelta(days=5),
                    driving_seconds=23400,
                    break_seconds=1800,
                    speeding_seconds=0,
                    on_duty_seconds=27000,
                    speed_tracked_seconds=18000,
                    duty_record_incomplete=False,
                    quality_codes_json=[],
                    samsara_shift_id="SHF-cara-new",
                    natural_shift_key="scheduler:cara|2026-12-14|cara-new",
                    source_import_batch_id=batch_id,
                    last_updated_batch_id=batch_id,
                    version=1,
                )
            )
        await db.commit()

    stmts, listener = _capture_sql(engine)
    try:
        with pytest.raises(StaleActivationComparisonError) as exc_info:
            await verify_activation_comparison(
                drivers,
                reviewed_fingerprint=reviewed.comparison_fingerprint,
                auth_context=_MGR,
                as_of_date=_AS_OF,
                session_factory=factory,
            )
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", listener)

    _assert_no_write_sql(stmts)
    assert (
        exc_info.value.fresh_comparison.comparison_fingerprint
        != reviewed.comparison_fingerprint
    )


@pytest.mark.asyncio
async def test_consent_invalidated_by_exception_add_edit_and_deactivation(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """Adding, editing/bumping version, or soft-deleting a performance exception invalidates consent."""
    engine, factory = sqlite_env
    drivers = await _seed_comparison_db(factory, use_scorecard_ranking_inputs=False)
    now_utc = datetime(2026, 12, 22, 18, 0, tzinfo=UTC)

    comp_0 = await compute_scorecard_mode_comparison(
        drivers, auth_context=_MGR, as_of_date=_AS_OF, session_factory=factory
    )

    # 1. Add a performance exception -> invalidates comp_0
    async with factory() as db:
        exc = PerformanceExceptionORM(
            canonical_driver_key="scheduler:blair",
            shift_date=_WINDOW_START,
            category="vehicle_failure",
            notes="Mechanical delay",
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
            created_at=now_utc,
            updated_at=now_utc,
        )
        db.add(exc)
        await db.commit()
        exc_id = exc.id

    with pytest.raises(StaleActivationComparisonError) as exc_1:
        await verify_activation_comparison(
            drivers,
            reviewed_fingerprint=comp_0.comparison_fingerprint,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            session_factory=factory,
        )
    comp_1 = exc_1.value.fresh_comparison

    # 2. Bump exception version / toggle flag -> invalidates comp_1
    async with factory() as db:
        row = await db.get(PerformanceExceptionORM, exc_id)
        assert row is not None
        row.exclude_from_punctuality = True
        row.version = 2
        await db.commit()

    with pytest.raises(StaleActivationComparisonError) as exc_2:
        await verify_activation_comparison(
            drivers,
            reviewed_fingerprint=comp_1.comparison_fingerprint,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            session_factory=factory,
        )
    comp_2 = exc_2.value.fresh_comparison
    # Enabling exclude_from_punctuality alongside exclude_from_attendance must never lower Blair's score
    blair_snap_1 = comp_1.scorecard_snapshots["Blair"]
    blair_snap_2 = comp_2.scorecard_snapshots["Blair"]
    assert blair_snap_2.performance_score >= blair_snap_1.performance_score

    # 3. Soft-delete exception (`is_active=False`) -> invalidates comp_2 AND differs from comp_0
    async with factory() as db:
        row = await db.get(PerformanceExceptionORM, exc_id)
        assert row is not None
        row.is_active = False
        row.version = 3
        await db.commit()

    stmts, listener = _capture_sql(engine)
    try:
        with pytest.raises(StaleActivationComparisonError) as exc_3:
            await verify_activation_comparison(
                drivers,
                reviewed_fingerprint=comp_2.comparison_fingerprint,
                auth_context=_MGR,
                as_of_date=_AS_OF,
                session_factory=factory,
            )
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", listener)

    _assert_no_write_sql(stmts)
    comp_3 = exc_3.value.fresh_comparison
    assert (
        len(
            {
                comp_0.comparison_fingerprint,
                comp_1.comparison_fingerprint,
                comp_2.comparison_fingerprint,
                comp_3.comparison_fingerprint,
            }
        )
        == 4
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ledger_mutation",
    [
        "tardiness",
        "callout_excused",
        "manual_override",
        "legacy_custom_value",
        "csv1_driver_summary",
    ],
)
async def test_consent_invalidated_by_attendance_override_legacy_and_summary_edits(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    ledger_mutation: str,
) -> None:
    """Changes to attendance ledgers, overrides, legacy values, or CSV 1 summaries invalidate consent."""
    engine, factory = sqlite_env
    drivers = await _seed_comparison_db(factory, use_scorecard_ranking_inputs=False)
    now_utc = datetime(2026, 12, 22, 18, 0, tzinfo=UTC)

    reviewed = await compute_scorecard_mode_comparison(
        drivers,
        auth_context=_MGR,
        as_of_date=_AS_OF,
        session_factory=factory,
    )

    async with factory() as db:
        if ledger_mutation == "tardiness":
            db.add(
                TardinessRecordORM(
                    week_of=_WINDOW_START.isoformat(),
                    day_idx=3,
                    day_label="Day 4",
                    calendar_date="2026-12-12",
                    driver="Alex",
                    vehicle="V1",
                    shift="Morning",
                    is_excused=False,
                    incident_category="unexcused_tardy",
                    minutes_late=10,
                    notes="Late",
                    created_at=now_utc,
                )
            )
        elif ledger_mutation == "callout_excused":
            co = (await db.execute(select(CallOutRecordORM).limit(1))).scalar_one()
            co.is_excused = True
            co.incident_category = "excused_sick"
        elif ledger_mutation == "manual_override":
            db.add(
                DriverRankOverrideORM(
                    driver_name="Blair",
                    manual_rank=1,
                    override_reason="Lead pin",
                    updated_by="fleet.manager@example.com",
                    updated_at=now_utc,
                )
            )
        elif ledger_mutation == "legacy_custom_value":
            val = (
                await db.execute(
                    select(DriverRankingValueORM)
                    .where(DriverRankingValueORM.driver_name == "Alex")
                    .limit(1)
                )
            ).scalar_one()
            val.numeric_value = 85.0
        else:
            batch_id = (
                await db.execute(select(SamsaraImportBatchORM.id).limit(1))
            ).scalar_one()
            db.add(
                SamsaraDriverSummaryORM(
                    batch_id=batch_id,
                    source_identity_key="name:erin",
                    source_driver_name="Erin",
                    resolved_driver_key="scheduler:erin",
                    driver_status="Active",
                    window_start_date=_WINDOW_START,
                    window_end_date=_AS_OF,
                    total_shifts_worked=3,
                    total_drive_seconds=70200,
                    pooled_speeding_pct=Decimal("0.5000"),
                    speeding_pct_precision=2,
                    validation_result="validated",
                    covered_row_fingerprint="fp-erin-csv1",
                    created_at=now_utc,
                )
            )
        await db.commit()

    stmts, listener = _capture_sql(engine)
    try:
        with pytest.raises(StaleActivationComparisonError) as exc_info:
            await verify_activation_comparison(
                drivers,
                reviewed_fingerprint=reviewed.comparison_fingerprint,
                auth_context=_MGR,
                as_of_date=_AS_OF,
                session_factory=factory,
            )
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", listener)

    _assert_no_write_sql(stmts)
    assert (
        exc_info.value.fresh_comparison.comparison_fingerprint
        != reviewed.comparison_fingerprint
    )


# ==============================================================================
# 7. ROW 24c — REVIEWED MODE ACTIVATION, RETURN TO LEGACY & ATOMIC SNAPSHOTS
# ==============================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("role_label", "denied_ctx"),
    [
        ("none_with_ambient_mgr", None),
        ("unauthenticated", AuthContext.unauthenticated()),
        ("driver_no_pin", AuthContext.driver(passcode_version=1)),
        (
            "driver_with_pin",
            AuthContext.driver(
                passcode_version=1,
                driver_name="Alex",
                driver_pin_verified=True,
                driver_pin_version=1,
            ),
        ),
    ],
)
async def test_mode_switching_denies_non_managers_before_any_sql(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    fake_session_state: AttrDict,
    monkeypatch: pytest.MonkeyPatch,
    role_label: str,
    denied_ctx: AuthContext | None,
) -> None:
    """Both activate and deactivate reject non-managers & None BEFORE executing any SQL."""
    engine, factory = sqlite_env
    drivers = await _seed_comparison_db(factory, use_scorecard_ranking_inputs=False)
    reviewed = await compute_scorecard_mode_comparison(
        drivers,
        auth_context=_MGR,
        as_of_date=_AS_OF,
        session_factory=factory,
    )

    fake_session_state[SESSION_MANAGER_EMAIL_KEY] = "fleet.manager@example.com"
    monkeypatch.setattr(st, "session_state", fake_session_state)
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "fleet.manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "909090")

    stmts, listener = _capture_sql(engine)
    try:
        with pytest.raises(AuthorizationError):
            await activate_scorecard_ranking_inputs(
                drivers,
                reviewed_fingerprint=reviewed.comparison_fingerprint,
                auth_context=denied_ctx,
                as_of_date=_AS_OF,
                session_factory=factory,
            )
        with pytest.raises(AuthorizationError):
            await deactivate_scorecard_ranking_inputs(
                auth_context=denied_ctx,
                drivers=drivers,
                as_of_date=_AS_OF,
                session_factory=factory,
            )
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", listener)

    assert stmts == [], f"Denied role ({role_label}) executed SQL: {stmts}"
    assert (
        await list_ranking_snapshots(auth_context=_MGR, session_factory=factory) == []
    )


@pytest.mark.asyncio
async def test_reviewed_activation_shadow_parity_and_return_to_legacy(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """Shadow preview matches isolated post-activation live rankings & snapshot; return to legacy restores exact legacy parity."""
    engine, factory = sqlite_env
    drivers = await _seed_comparison_db(
        factory,
        use_scorecard_ranking_inputs=False,
        min_performance_shifts=3,
        driving_target_minutes=390,
    )
    async with factory() as db:
        db.add(
            SystemConstraintParamsORM.from_domain(SystemConstraintParams(), row_id=1)
        )
        await db.commit()

    # 1. Read-only shadow comparison
    shadow = await compute_scorecard_mode_comparison(
        drivers,
        auth_context=_MGR,
        as_of_date=_AS_OF,
        session_factory=factory,
    )
    assert shadow.current_policy.use_scorecard_ranking_inputs is False
    assert shadow.moved_driver_count >= 2

    # 2. Reviewed activation with exact reviewed fingerprint
    act_res = await activate_scorecard_ranking_inputs(
        drivers,
        reviewed_fingerprint=shadow.comparison_fingerprint,
        auth_context=_MGR,
        as_of_date=_AS_OF,
        event_id="evt-24c-activate-1",
        session_factory=factory,
    )
    assert isinstance(act_res, ScorecardModeSwitchResult)
    assert act_res.changed is True
    assert act_res.policy.use_scorecard_ranking_inputs is True
    assert act_res.comparison == shadow
    assert act_res.snapshot is not None
    assert act_res.snapshot.event_id == "evt-24c-activate-1"
    assert act_res.snapshot.cause == CAUSE_MODE_ACTIVATION
    assert act_res.snapshot.mode == "scorecard"
    assert (
        act_res.snapshot.input_summary_payload["comparison_fingerprint"]
        == shadow.comparison_fingerprint
    )

    # 3. Verify exact parity on a brand-new isolated engine/connection
    isolated_engine = create_async_engine(str(engine.url), future=True)
    isolated_factory = async_sessionmaker(
        isolated_engine, class_=AsyncSession, expire_on_commit=False
    )
    try:
        live_after_act = await compute_live_ranking_snapshots_db(
            None,
            drivers,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            session_factory=isolated_factory,
        )
        bundle_policy, _, _, _, _, bundle_after_act = await load_rankings_bundle_db(
            drivers,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            seed_defaults=False,
            session_factory=isolated_factory,
        )
        assert bundle_policy.use_scorecard_ranking_inputs is True
        assert live_after_act == shadow.scorecard_snapshots
        assert bundle_after_act == shadow.scorecard_snapshots

        persisted_snaps = await list_ranking_snapshots(
            auth_context=_MGR, session_factory=isolated_factory
        )
        assert len(persisted_snaps) == 1
        snap_entries = {e.driver_name: e for e in persisted_snaps[0].driver_entries}
        assert set(snap_entries.keys()) == set(shadow.scorecard_snapshots.keys())
        for drv_name, expected_snap in shadow.scorecard_snapshots.items():
            entry = snap_entries[drv_name]
            assert entry.tier == expected_snap.tier
            assert entry.computed_shift_rank == expected_snap.computed_shift_rank
            assert entry.final_shift_rank == expected_snap.final_shift_rank
            assert entry.performance_score == pytest.approx(
                expected_snap.performance_score
            )
            assert entry.eff_min_wkly == expected_snap.eff_min_wkly
            assert entry.eff_max_wkly == expected_snap.eff_max_wkly
            assert entry.hard_min_wkly == expected_snap.hard_min_wkly
            assert entry.is_insufficient_data == expected_snap.is_insufficient_data

        # 4. Already-active idempotent activation with fresh comparison -> changed=False, 0 new snapshots
        fresh_while_active = await compute_scorecard_mode_comparison(
            drivers,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            session_factory=isolated_factory,
        )
        noop_act = await activate_scorecard_ranking_inputs(
            drivers,
            reviewed_fingerprint=fresh_while_active.comparison_fingerprint,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            session_factory=factory,
        )
        assert isinstance(noop_act, ScorecardModeSwitchResult)
        assert noop_act.changed is False
        assert noop_act.snapshot is None
        assert noop_act.policy.use_scorecard_ranking_inputs is True
        assert (
            len(
                await list_ranking_snapshots(
                    auth_context=_MGR, session_factory=isolated_factory
                )
            )
            == 1
        )

        # 5. Explicit return to legacy (`deactivate_scorecard_ranking_inputs`)
        deact_res = await deactivate_scorecard_ranking_inputs(
            auth_context=_MGR,
            drivers=drivers,
            as_of_date=_AS_OF,
            event_id="evt-24c-deactivate-1",
            session_factory=factory,
        )
        assert isinstance(deact_res, ScorecardModeSwitchResult)
        assert deact_res.changed is True
        assert deact_res.policy.use_scorecard_ranking_inputs is False
        assert deact_res.policy.driving_target_minutes == 390
        assert deact_res.policy.min_performance_shifts == 3
        assert deact_res.policy.lookback_days == _LOOKBACK_DAYS
        assert deact_res.snapshot is not None
        assert deact_res.snapshot.event_id == "evt-24c-deactivate-1"
        assert deact_res.snapshot.cause == CAUSE_MODE_DEACTIVATION
        assert deact_res.snapshot.mode == "legacy"

        # Verify exact legacy parity & untouched Samsara shifts/exceptions/history on isolated connection
        live_after_deact = await compute_live_ranking_snapshots_db(
            None,
            drivers,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            session_factory=isolated_factory,
        )
        (
            bundle_off_policy,
            _,
            _,
            _,
            _,
            bundle_after_deact,
        ) = await load_rankings_bundle_db(
            drivers,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            seed_defaults=False,
            session_factory=isolated_factory,
        )
        assert bundle_off_policy.use_scorecard_ranking_inputs is False
        assert live_after_deact == shadow.legacy_snapshots
        assert bundle_after_deact == shadow.legacy_snapshots

        async with isolated_factory() as check_db:
            shift_count = len(
                (await check_db.execute(select(SamsaraShiftRecordORM))).scalars().all()
            )
            assert shift_count > 0

        # 6. Repeated deactivate is an idempotent 0-snapshot no-op
        noop_deact = await deactivate_scorecard_ranking_inputs(
            auth_context=_MGR,
            drivers=drivers,
            as_of_date=_AS_OF,
            session_factory=factory,
        )
        assert noop_deact.changed is False
        assert noop_deact.snapshot is None
        snaps_final = await list_ranking_snapshots(
            auth_context=_MGR, session_factory=isolated_factory
        )
        assert [s.event_id for s in snaps_final] == [
            "evt-24c-deactivate-1",
            "evt-24c-activate-1",
        ]
    finally:
        await isolated_engine.dispose()


@pytest.mark.asyncio
async def test_reviewed_activation_rejects_stale_cross_manager_malformed_and_direct_writes(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """Cross-manager, stale (policy/roster/shift/exception), malformed, and direct writes all fail with 0 activation."""
    engine, factory = sqlite_env
    drivers = await _seed_comparison_db(factory, use_scorecard_ranking_inputs=False)

    reviewed = await compute_scorecard_mode_comparison(
        drivers,
        auth_context=_MGR,
        as_of_date=_AS_OF,
        session_factory=factory,
    )

    # 1. Malformed / blank / boolean tokens fail BEFORE any SQL
    stmts, listener = _capture_sql(engine)
    try:
        for bad in (True, False, None, "", "   ", "bad-hex", "0" * 63):
            bad_token: Any = bad
            with pytest.raises((TypeError, ValueError)):
                await activate_scorecard_ranking_inputs(
                    drivers,
                    reviewed_fingerprint=bad_token,
                    auth_context=_MGR,
                    as_of_date=_AS_OF,
                    session_factory=factory,
                )
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", listener)
    assert stmts == []

    # 2. Tampered 64-hex & cross-manager confirmation fail with StaleActivationComparisonError, 0 snapshots
    with pytest.raises(StaleActivationComparisonError):
        await activate_scorecard_ranking_inputs(
            drivers,
            reviewed_fingerprint="0" * 64,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            session_factory=factory,
        )
    with pytest.raises(StaleActivationComparisonError) as cross_exc:
        await activate_scorecard_ranking_inputs(
            drivers,
            reviewed_fingerprint=reviewed.comparison_fingerprint,
            auth_context=_MGR_B,
            as_of_date=_AS_OF,
            session_factory=factory,
        )
    assert cross_exc.value.fresh_comparison.reviewer_actor == format_manager_actor(
        _MGR_B
    )
    assert (
        await list_ranking_snapshots(auth_context=_MGR, session_factory=factory) == []
    )

    # 3. Roster mutation invalidates earlier consent
    mutated_roster = [*drivers, _make_driver("Fiona", shift_type="Morning")]
    with pytest.raises(StaleActivationComparisonError):
        await activate_scorecard_ranking_inputs(
            mutated_roster,
            reviewed_fingerprint=reviewed.comparison_fingerprint,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            session_factory=factory,
        )
    assert (
        await list_ranking_snapshots(auth_context=_MGR, session_factory=factory) == []
    )

    # 4. Shift mutation invalidates earlier consent
    async with factory() as db:
        shift = (await db.execute(select(SamsaraShiftRecordORM).limit(1))).scalar_one()
        shift.driving_seconds += 600
        shift.version += 1
        await db.commit()
    with pytest.raises(StaleActivationComparisonError):
        await activate_scorecard_ranking_inputs(
            drivers,
            reviewed_fingerprint=reviewed.comparison_fingerprint,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            session_factory=factory,
        )
    assert (
        await list_ranking_snapshots(auth_context=_MGR, session_factory=factory) == []
    )

    # 5. Re-review then add an exception -> invalidates consent
    reviewed_2 = await compute_scorecard_mode_comparison(
        drivers,
        auth_context=_MGR,
        as_of_date=_AS_OF,
        session_factory=factory,
    )
    async with factory() as db:
        db.add(
            PerformanceExceptionORM(
                canonical_driver_key="scheduler:alex",
                shift_date=date(2026, 12, 15),
                logical_shift_key="scheduler:alex|2026-12-15|0",
                category="vehicle_failure",
                is_excused=True,
                exclude_from_drive_time=True,
                created_by="fleet.manager@example.com",
                updated_by="fleet.manager@example.com",
            )
        )
        await db.commit()
    with pytest.raises(StaleActivationComparisonError):
        await activate_scorecard_ranking_inputs(
            drivers,
            reviewed_fingerprint=reviewed_2.comparison_fingerprint,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            session_factory=factory,
        )
    assert (
        await list_ranking_snapshots(auth_context=_MGR, session_factory=factory) == []
    )

    # 6. Policy edit invalidates earlier consent; generic update_ranking_policy still blocks False->True
    reviewed_3 = await compute_scorecard_mode_comparison(
        drivers,
        auth_context=_MGR,
        as_of_date=_AS_OF,
        session_factory=factory,
    )
    await update_ranking_policy(
        replace(reviewed_3.current_policy, driving_target_minutes=405),
        auth_context=_MGR,
        as_of_date=_AS_OF,
        session_factory=factory,
    )
    with pytest.raises(StaleActivationComparisonError):
        await activate_scorecard_ranking_inputs(
            drivers,
            reviewed_fingerprint=reviewed_3.comparison_fingerprint,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            session_factory=factory,
        )
    with pytest.raises(ValueError, match="use_scorecard_ranking_inputs"):
        await update_ranking_policy(
            replace(reviewed_3.current_policy, use_scorecard_ranking_inputs=True),
            auth_context=_MGR,
            as_of_date=_AS_OF,
            session_factory=factory,
        )
    final_policy = await get_ranking_policy(
        auth_context=_MGR, seed_if_missing=False, session_factory=factory
    )
    assert final_policy.use_scorecard_ranking_inputs is False
    snaps = await list_ranking_snapshots(auth_context=_MGR, session_factory=factory)
    assert all(s.cause != CAUSE_MODE_ACTIVATION for s in snaps)


@pytest.mark.asyncio
async def test_mode_switching_atomic_rollback_on_snapshot_failure_verified_on_independent_connection(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """Real SQLite BEFORE INSERT trigger abort rolls back BOTH activate and deactivate on an independent connection."""
    engine, factory = sqlite_env
    drivers = await _seed_comparison_db(factory, use_scorecard_ranking_inputs=False)

    reader_engine = create_async_engine(str(engine.url), future=True)
    reader_factory = async_sessionmaker(
        reader_engine, class_=AsyncSession, expire_on_commit=False
    )
    try:
        reviewed = await compute_scorecard_mode_comparison(
            drivers,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            session_factory=factory,
        )

        # Install real trigger aborting ranking_snapshots inserts
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    """
                    CREATE TRIGGER trg_fail_mode_switch_snapshot
                    BEFORE INSERT ON ranking_snapshots
                    BEGIN
                        SELECT RAISE(ABORT, 'simulated 24c snapshot failure');
                    END;
                    """
                )
            )

        # 1. Activate MUST roll back policy flag when snapshot write fails
        with pytest.raises(IntegrityError, match="simulated 24c snapshot failure"):
            await activate_scorecard_ranking_inputs(
                drivers,
                reviewed_fingerprint=reviewed.comparison_fingerprint,
                auth_context=_MGR,
                as_of_date=_AS_OF,
                session_factory=factory,
            )
        pol_after_act_fail = await get_ranking_policy(
            auth_context=_MGR, seed_if_missing=False, session_factory=reader_factory
        )
        assert pol_after_act_fail.use_scorecard_ranking_inputs is False
        assert (
            await list_ranking_snapshots(
                auth_context=_MGR, session_factory=reader_factory
            )
            == []
        )

        # 2. Drop trigger -> retry activate succeeds cleanly
        async with engine.begin() as conn:
            await conn.execute(text("DROP TRIGGER trg_fail_mode_switch_snapshot"))

        act_ok = await activate_scorecard_ranking_inputs(
            drivers,
            reviewed_fingerprint=reviewed.comparison_fingerprint,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            event_id="evt-24c-retry-act",
            session_factory=factory,
        )
        assert act_ok.changed is True
        assert (
            await get_ranking_policy(
                auth_context=_MGR, seed_if_missing=False, session_factory=reader_factory
            )
        ).use_scorecard_ranking_inputs is True

        # 3. Re-install trigger -> deactivate MUST roll back policy flag
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    """
                    CREATE TRIGGER trg_fail_mode_switch_snapshot
                    BEFORE INSERT ON ranking_snapshots
                    BEGIN
                        SELECT RAISE(ABORT, 'simulated 24c snapshot failure');
                    END;
                    """
                )
            )

        with pytest.raises(IntegrityError, match="simulated 24c snapshot failure"):
            await deactivate_scorecard_ranking_inputs(
                auth_context=_MGR,
                drivers=drivers,
                as_of_date=_AS_OF,
                session_factory=factory,
            )
        pol_after_deact_fail = await get_ranking_policy(
            auth_context=_MGR, seed_if_missing=False, session_factory=reader_factory
        )
        assert pol_after_deact_fail.use_scorecard_ranking_inputs is True
        snaps_after_deact_fail = await list_ranking_snapshots(
            auth_context=_MGR, session_factory=reader_factory
        )
        assert [s.event_id for s in snaps_after_deact_fail] == ["evt-24c-retry-act"]

        # 4. Drop trigger -> retry deactivate succeeds cleanly
        async with engine.begin() as conn:
            await conn.execute(text("DROP TRIGGER trg_fail_mode_switch_snapshot"))

        deact_ok = await deactivate_scorecard_ranking_inputs(
            auth_context=_MGR,
            drivers=drivers,
            as_of_date=_AS_OF,
            event_id="evt-24c-retry-deact",
            session_factory=factory,
        )
        assert deact_ok.changed is True
        assert (
            await get_ranking_policy(
                auth_context=_MGR, seed_if_missing=False, session_factory=reader_factory
            )
        ).use_scorecard_ranking_inputs is False
        snaps_final = await list_ranking_snapshots(
            auth_context=_MGR, session_factory=reader_factory
        )
        assert [s.event_id for s in snaps_final] == [
            "evt-24c-retry-deact",
            "evt-24c-retry-act",
        ]
    finally:
        await reader_engine.dispose()


@pytest.mark.asyncio
async def test_mode_switching_acquires_d008_system_lock_before_policy_row(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """Verifies D-008 lock order (`system_constraint_params` before `ranking_policy_configs`) on both switches."""
    engine, factory = sqlite_env
    drivers = await _seed_comparison_db(factory, use_scorecard_ranking_inputs=False)
    async with factory() as db:
        db.add(
            SystemConstraintParamsORM.from_domain(SystemConstraintParams(), row_id=1)
        )
        await db.commit()

    reviewed = await compute_scorecard_mode_comparison(
        drivers,
        auth_context=_MGR,
        as_of_date=_AS_OF,
        session_factory=factory,
    )

    stmts, listener = _capture_sql(engine)
    try:
        stmts.clear()
        await activate_scorecard_ranking_inputs(
            drivers,
            reviewed_fingerprint=reviewed.comparison_fingerprint,
            auth_context=_MGR,
            as_of_date=_AS_OF,
            session_factory=factory,
        )
        lower_act = [s.lower() for s in stmts]
        assert next(
            i for i, s in enumerate(lower_act) if "system_constraint_params" in s
        ) < next(i for i, s in enumerate(lower_act) if "ranking_policy_configs" in s)

        stmts.clear()
        await deactivate_scorecard_ranking_inputs(
            auth_context=_MGR,
            drivers=drivers,
            as_of_date=_AS_OF,
            session_factory=factory,
        )
        lower_deact = [s.lower() for s in stmts]
        assert next(
            i for i, s in enumerate(lower_deact) if "system_constraint_params" in s
        ) < next(i for i, s in enumerate(lower_deact) if "ranking_policy_configs" in s)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", listener)


@pytest.mark.asyncio
async def test_mode_switching_handles_unseeded_policy_table_cleanly(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """Deactivating on an empty policy table is a zero-write no-op; activating on an empty table creates row id=1 + 1 snapshot."""
    engine, factory = sqlite_env
    drivers = [_make_driver("Alex", shift_type="Morning")]
    # Seed D-008 lock anchor only; leave `ranking_policy_configs` completely empty.
    async with factory() as db:
        db.add(SystemConstraintParamsORM(id=1))
        await db.commit()

    # 1. Deactivate on completely empty policy table -> zero writes, zero snapshots
    stmts, listener = _capture_sql(engine)
    try:
        deact_empty = await deactivate_scorecard_ranking_inputs(
            auth_context=_MGR,
            drivers=drivers,
            as_of_date=_AS_OF,
            session_factory=factory,
        )
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", listener)
    _assert_no_write_sql(stmts)
    assert deact_empty.changed is False
    assert deact_empty.snapshot is None
    assert deact_empty.policy == RankingPolicyConfig()

    # 2. Reviewed activate on empty policy table creates row id=1 with flag=True + 1 snapshot
    shadow_empty = await compute_scorecard_mode_comparison(
        drivers,
        auth_context=_MGR,
        as_of_date=_AS_OF,
        session_factory=factory,
    )
    act_empty = await activate_scorecard_ranking_inputs(
        drivers,
        reviewed_fingerprint=shadow_empty.comparison_fingerprint,
        auth_context=_MGR,
        as_of_date=_AS_OF,
        event_id="evt-24c-empty-activate",
        session_factory=factory,
    )
    assert act_empty.changed is True
    assert act_empty.policy.use_scorecard_ranking_inputs is True
    assert act_empty.snapshot is not None
    assert act_empty.snapshot.cause == CAUSE_MODE_ACTIVATION
    assert act_empty.snapshot.mode == "scorecard"
