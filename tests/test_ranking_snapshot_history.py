"""Async SQLite integration, atomicity, RBAC, and privacy tests for immutable ranking snapshots (Row 24a)."""

from __future__ import annotations

import ast
import json
import os
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import streamlit as st
from sqlalchemy import event, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from src.auth import (
    SESSION_MANAGER_EMAIL_KEY,
    AuthContext,
    AuthorizationError,
    format_manager_actor,
)
from src.database import (
    Base,
    CallOutRecordORM,
    DriverCoachingRecordORM,
    DriverProfileORM,
    DriverRankingValueORM,
    DriverRankOverrideORM,
    PerformanceExceptionORM,
    RankingMetricDefinitionORM,
    RankingPolicyConfigORM,
    RankingSnapshotORM,
    SamsaraImportBatchORM,
    SamsaraShiftRecordORM,
    SystemConstraintParamsORM,
)
from src.models import DriverProfile, SystemConstraintParams
from src.performance_models import (
    DateWindow,
    RankingDriverSnapshotEntryDTO,
    RankingSnapshotDTO,
)
from src.ranking_engine import (
    BUILTIN_METRIC_ON_TIME,
    DIRECTION_HIGHER_IS_BETTER,
    DIRECTION_LOWER_IS_BETTER,
    NORM_MODE_FLEET_MINMAX,
    NORM_MODE_PERCENT_0_100,
    RankingMetricSpec,
    RankingPolicyConfig,
    evaluate_driver_rankings,
    get_default_ranking_metrics,
)
from src.ranking_history_store import (
    CAUSE_LEGACY_REVIEW_ACK,
    CAUSE_METRIC_CHANGE,
    CAUSE_MODE_ACTIVATION,
    CAUSE_MODE_DEACTIVATION,
    CAUSE_OVERRIDE_CHANGE,
    CAUSE_POLICY_UPDATE,
    CAUSE_SAMSARA_IMPORT,
    CAUSE_SAMSARA_REVERSAL,
    CAUSE_VALUE_CHANGE,
    VALID_SNAPSHOT_CAUSES,
    RankingSnapshotConflictError,
    append_ranking_snapshot_in_session,
    get_ranking_snapshot,
    get_ranking_snapshot_in_session,
    list_ranking_snapshots,
    list_ranking_snapshots_in_session,
)
from src.ranking_store import (
    acknowledge_legacy_review,
    apply_driver_ranking_value_changes,
    bulk_upsert_driver_ranking_values,
    bulk_upsert_ranking_metrics,
    delete_driver_rank_override,
    delete_driver_ranking_value,
    delete_ranking_metric,
    get_ranking_policy,
    list_driver_rank_overrides,
    list_driver_ranking_values,
    list_ranking_metrics,
    load_ranking_inputs_in_session,
    seed_default_ranking_metrics,
    update_ranking_policy,
    upsert_driver_rank_override,
    upsert_driver_ranking_value,
    upsert_ranking_metric,
)
from tests.conftest import AttrDict

REPO_ROOT = Path(__file__).resolve().parent.parent

_MGR_CTX = AuthContext.manager("fleet.manager@example.com")
_MGR_TWO_CTX = AuthContext.manager("dispatch.lead@example.com")
_UNAUTH_CTX = AuthContext.unauthenticated()
_DRV_NO_PIN_CTX = AuthContext.driver(passcode_version=1)
_DRV_PIN_CTX = AuthContext.driver(
    passcode_version=1,
    driver_name="Alex",
    driver_pin_verified=True,
    driver_pin_version=1,
)

_AS_OF = date(2026, 12, 20)


def _make_driver(
    name: str,
    *,
    shift_type: str = "Morning",
    status: str = "Active",
    avail_days: int = 5,
    min_wkly: int = 3,
    max_wkly: int = 5,
    hard_min_wkly: int = 2,
    custom_notes: str = "",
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
        hard_min_wkly=hard_min_wkly,
        custom_notes=custom_notes,
    )


async def _seed_fleet_fixture(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    with_canaries: bool = False,
) -> list[DriverProfile]:
    """Seeds real drivers, D-008 system row, metrics, values, and optional privacy canaries."""
    drivers = [
        _make_driver(
            "Alex",
            shift_type="Morning",
            custom_notes="CANARY_DRIVER_CUSTOM_NOTE_664" if with_canaries else "",
        ),
        _make_driver("Blair", shift_type="Morning"),
        _make_driver("Casey", shift_type="Afternoon"),
        _make_driver("Dormant", shift_type="Morning", status="Inactive"),
    ]
    async with session_factory() as db:
        db.add(
            SystemConstraintParamsORM.from_domain(SystemConstraintParams(), row_id=1)
        )
        for idx, drv in enumerate(drivers):
            db.add(DriverProfileORM.from_domain(drv, roster_order=idx))
        db.add(
            RankingMetricDefinitionORM(
                metric_key="shifts_finished_early",
                display_name="Shifts Finished Early %",
                is_builtin=False,
                is_active=True,
                weight=60.0,
                direction=DIRECTION_LOWER_IS_BETTER,
                normalization_mode=NORM_MODE_PERCENT_0_100,
                display_order=1,
            )
        )
        db.add(
            RankingMetricDefinitionORM(
                metric_key=BUILTIN_METRIC_ON_TIME,
                display_name="On-Time Arrival %",
                is_builtin=True,
                is_active=True,
                weight=40.0,
                direction=DIRECTION_HIGHER_IS_BETTER,
                normalization_mode=NORM_MODE_PERCENT_0_100,
                display_order=2,
            )
        )
        await db.flush()
        db.add(
            DriverRankingValueORM(
                driver_name="Alex",
                metric_key="shifts_finished_early",
                numeric_value=10.0,
                updated_by="fleet.manager@example.com",
            )
        )
        db.add(
            DriverRankingValueORM(
                driver_name="Blair",
                metric_key="shifts_finished_early",
                numeric_value=35.0,
                updated_by="fleet.manager@example.com",
            )
        )
        db.add(
            DriverRankingValueORM(
                driver_name="Casey",
                metric_key="shifts_finished_early",
                numeric_value=5.0,
                updated_by="fleet.manager@example.com",
            )
        )
        if with_canaries:
            db.add(
                DriverRankOverrideORM(
                    driver_name="Blair",
                    manual_rank=1,
                    override_reason="CANARY_OVERRIDE_REASON_773",
                    updated_by="fleet.manager@example.com",
                )
            )
            db.add(
                DriverCoachingRecordORM(
                    canonical_driver_key="scheduler:alex",
                    coaching_date=date(2026, 12, 15),
                    manager_notes="CANARY_MGR_NOTE_SECRET_991",
                    agreed_objectives="Maintain steady dispatch timing",
                    completion_status="Open",
                    created_by="fleet.manager@example.com",
                    updated_by="fleet.manager@example.com",
                )
            )
            db.add(
                PerformanceExceptionORM(
                    canonical_driver_key="scheduler:alex",
                    shift_date=date(2026, 12, 16),
                    logical_shift_key="scheduler:alex|2026-12-16|0",
                    category="vehicle_failure",
                    is_excused=True,
                    custom_reason="CANARY_EXC_CUSTOM_REASON_881",
                    notes="CANARY_EXC_REASON_PRIVATE_882",
                    exclude_from_drive_time=True,
                    created_by="fleet.manager@example.com",
                    updated_by="fleet.manager@example.com",
                )
            )
            db.add(
                CallOutRecordORM(
                    week_of="2026-12-14",
                    day_idx=0,
                    day_label="Mon 12/14",
                    calendar_date="2026-12-14",
                    vehicle="V1",
                    shift="Morning",
                    driver="Alex",
                    vacated_to_open=False,
                    is_excused=False,
                    incident_category="unexcused_callout",
                    notes="CANARY_CALLOUT_REASON_446",
                )
            )
            batch = SamsaraImportBatchORM(
                status="committed",
                window_start_date=date(2026, 12, 1),
                window_end_date=date(2026, 12, 20),
                content_set_digest="a" * 64,
                preview_digest="c" * 64,
                inserted_shift_count=6,
                actor="fleet.manager@example.com",
            )
            db.add(batch)
            await db.flush()
            for day_offset in range(6):
                shift_dt = date(2026, 12, 10 + day_offset)
                db.add(
                    SamsaraShiftRecordORM(
                        canonical_driver_key="scheduler:alex",
                        shift_date=shift_dt,
                        natural_shift_key=f"scheduler:alex|{shift_dt.isoformat()}|0",
                        driving_seconds=23400,
                        break_seconds=1800,
                        speeding_seconds=120,
                        on_duty_seconds=27000,
                        speed_tracked_seconds=23400,
                        duty_record_incomplete=False,
                        data_notes_sanitized="1234 Elm St Example City WA CANARY_ADDR_555",
                        source_import_batch_id=batch.id,
                        last_updated_batch_id=batch.id,
                    )
                )
        await db.commit()
    return drivers


def test_ranking_history_store_boundary_and_append_only_surface() -> None:
    """Enforces zero `streamlit`/`run_async` coupling and strictly append-only API surface."""
    for rel_path in ("src/ranking_history_store.py", "src/ranking_store.py"):
        source = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported_roots: set[str] = set()
        attr_names: set[str] = set()
        ident_names: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported_roots.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_roots.add(node.module.split(".")[0])
                for alias in node.names:
                    ident_names.add(alias.name)
            elif isinstance(node, ast.Attribute):
                attr_names.add(node.attr)
            elif isinstance(node, ast.Name):
                ident_names.add(node.id)
        assert "streamlit" not in imported_roots, rel_path
        assert "session_state" not in attr_names, rel_path
        assert "run_async" not in ident_names, rel_path
        assert "run_async" not in attr_names, rel_path

    # Strictly append-only: no update/delete/upsert/overwrite callables exposed
    import src.ranking_history_store as history_mod

    callable_names = {
        n
        for n in set(getattr(history_mod, "__all__", [])) | set(dir(history_mod))
        if not n.startswith("_") and callable(getattr(history_mod, n, None))
    }
    for name in callable_names:
        lower = name.lower()
        for forbidden in (
            "update",
            "delete",
            "remove",
            "overwrite",
            "upsert",
            "purge",
            "clear",
        ):
            assert forbidden not in lower, f"Non-append-only callable exposed: {name}"

    expected_causes = {
        CAUSE_POLICY_UPDATE,
        CAUSE_LEGACY_REVIEW_ACK,
        CAUSE_METRIC_CHANGE,
        CAUSE_VALUE_CHANGE,
        CAUSE_OVERRIDE_CHANGE,
        CAUSE_MODE_ACTIVATION,
        CAUSE_MODE_DEACTIVATION,
        CAUSE_SAMSARA_IMPORT,
        CAUSE_SAMSARA_REVERSAL,
    }
    assert expected_causes.issubset(VALID_SNAPSHOT_CAUSES)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("role_label", "ctx"),
    [
        ("none_fails_closed", None),
        ("unauthenticated", _UNAUTH_CTX),
        ("driver_without_pin", _DRV_NO_PIN_CTX),
        ("driver_with_pin", _DRV_PIN_CTX),
    ],
)
async def test_ranking_history_store_denies_non_managers_before_any_sql(
    role_label: str,
    ctx: AuthContext | None,
    async_db_engine: AsyncEngine,
    fake_session_state: AttrDict,
) -> None:
    """Every snapshot read & write fails closed BEFORE executing ANY SQL, even with ambient manager state."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    await _seed_fleet_fixture(session_factory)
    await update_ranking_policy(
        RankingPolicyConfig(lookback_days=45),
        auth_context=_MGR_CTX,
        as_of_date=_AS_OF,
        event_id="evt-rbac-seed",
        session_factory=session_factory,
    )

    executed_sql: list[str] = []

    @event.listens_for(async_db_engine.sync_engine, "before_cursor_execute")
    def _record_sql(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _params: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        executed_sql.append(statement)

    fake_session_state[SESSION_MANAGER_EMAIL_KEY] = "fleet.manager@example.com"
    try:
        with (
            patch.object(st, "session_state", fake_session_state),
            patch.dict(
                os.environ,
                {
                    "DESIGNATED_MANAGER_EMAILS": "fleet.manager@example.com",
                    "MANAGER_PIN": "909090",
                },
                clear=False,
            ),
        ):
            with pytest.raises(AuthorizationError):
                await list_ranking_snapshots(
                    auth_context=ctx, session_factory=session_factory
                )
            with pytest.raises(AuthorizationError):
                await get_ranking_snapshot(
                    auth_context=ctx,
                    event_id="evt-rbac-seed",
                    session_factory=session_factory,
                )
            async with session_factory() as db:
                with pytest.raises(AuthorizationError):
                    await append_ranking_snapshot_in_session(
                        db,
                        cause=CAUSE_POLICY_UPDATE,
                        auth_context=ctx,
                        as_of_date=_AS_OF,
                    )
                with pytest.raises(AuthorizationError):
                    await list_ranking_snapshots_in_session(db, auth_context=ctx)
                with pytest.raises(AuthorizationError):
                    await get_ranking_snapshot_in_session(
                        db, auth_context=ctx, event_id="evt-rbac-seed"
                    )
    finally:
        event.remove(async_db_engine.sync_engine, "before_cursor_execute", _record_sql)

    assert executed_sql == [], (
        f"RBAC denial ({role_label}) executed unexpected SQL: {executed_sql}"
    )


@pytest.mark.asyncio
async def test_policy_update_and_legacy_ack_persist_immutable_history_and_replay(
    async_db_engine: AsyncEngine,
) -> None:
    """Effective policy update & ack each append 1 immutable snapshot; point-in-time replay stays intact."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    drivers = await _seed_fleet_fixture(session_factory)

    # 1. Effective policy update #1 (changes lookback & threshold)
    policy_v1 = RankingPolicyConfig(
        tier1_reliability_threshold=92.0,
        tier2_floor_reliability_pct=68.0,
        lookback_days=45,
        driving_target_minutes=400,
    )
    saved_v1 = await update_ranking_policy(
        policy_v1,
        auth_context=_MGR_CTX,
        as_of_date=_AS_OF,
        event_id="evt-policy-v1",
        session_factory=session_factory,
    )
    assert saved_v1 == policy_v1

    # Verify exact live evaluation parity in fresh session
    async with session_factory() as check_db:
        inputs_v1 = await load_ranking_inputs_in_session(
            check_db, drivers, auth_context=_MGR_CTX, as_of_date=_AS_OF
        )
        expected_live_v1 = evaluate_driver_rankings(
            drivers,
            policy=inputs_v1.policy,
            metrics=inputs_v1.metrics,
            attendance_by_driver=inputs_v1.attendance_by_driver,
            custom_values=inputs_v1.custom_values,
            overrides=inputs_v1.overrides,
            scorecard_inputs=inputs_v1.scorecard_inputs,
        )

    snap_v1 = await get_ranking_snapshot(
        auth_context=_MGR_CTX,
        event_id="evt-policy-v1",
        session_factory=session_factory,
    )
    assert isinstance(snap_v1, RankingSnapshotDTO)
    assert snap_v1.snapshot_id is not None
    assert snap_v1.event_id == "evt-policy-v1"
    assert snap_v1.cause == CAUSE_POLICY_UPDATE
    assert snap_v1.actor == format_manager_actor(_MGR_CTX)
    assert snap_v1.mode == "legacy"
    assert snap_v1.window == DateWindow(date(2026, 11, 6), _AS_OF)
    assert snap_v1.created_at_utc.tzinfo is not None
    assert snap_v1.policy_payload["lookback_days"] == 45
    assert snap_v1.policy_payload["driving_target_minutes"] == 400
    assert snap_v1.policy_payload["legacy_review_acknowledged"] is False
    assert snap_v1.weights_payload["mode"] == "legacy"
    assert snap_v1.input_summary_payload["active_driver_count"] == 3
    assert {e.driver_name for e in snap_v1.driver_entries} == {
        "Alex",
        "Blair",
        "Casey",
    }
    assert "Dormant" not in {e.driver_name for e in snap_v1.driver_entries}
    for entry in snap_v1.driver_entries:
        assert isinstance(entry, RankingDriverSnapshotEntryDTO)
        live = expected_live_v1[entry.driver_name]
        assert entry.shift_type == live.shift_type
        assert entry.tier == live.tier
        assert entry.computed_shift_rank == live.computed_shift_rank
        assert entry.final_shift_rank == live.final_shift_rank
        assert entry.performance_score == pytest.approx(live.performance_score)
        assert entry.eff_min_wkly == live.eff_min_wkly
        assert entry.eff_max_wkly == live.eff_max_wkly
        assert entry.hard_min_wkly == live.hard_min_wkly

    # Also lookup by snapshot_id
    by_id = await get_ranking_snapshot(
        auth_context=_MGR_CTX,
        snapshot_id=snap_v1.snapshot_id,
        session_factory=session_factory,
    )
    assert by_id == snap_v1

    # 2. Effective legacy review acknowledgement
    acked = await acknowledge_legacy_review(
        auth_context=_MGR_TWO_CTX,
        as_of_date=_AS_OF,
        event_id="evt-ack-v1",
        session_factory=session_factory,
    )
    assert acked.legacy_review_acknowledged is True
    assert acked.lookback_days == 45

    # 3. Effective policy update #2 (changes lookback & scorecard weights)
    policy_v2 = replace(
        acked,
        lookback_days=30,
        tier1_reliability_threshold=90.0,
        scorecard_drive_weight=Decimal("45.0000"),
    )
    saved_v2 = await update_ranking_policy(
        policy_v2,
        auth_context=_MGR_CTX,
        as_of_date=_AS_OF,
        event_id="evt-policy-v2",
        session_factory=session_factory,
    )
    assert saved_v2 == policy_v2

    # Point-in-time replay: snapshot #1 is 100% unchanged after #2 and #3
    replayed_v1 = await get_ranking_snapshot(
        auth_context=_MGR_CTX,
        event_id="evt-policy-v1",
        session_factory=session_factory,
    )
    assert replayed_v1 == snap_v1

    all_snaps = await list_ranking_snapshots(
        auth_context=_MGR_CTX, session_factory=session_factory
    )
    assert [s.event_id for s in all_snaps] == [
        "evt-policy-v2",
        "evt-ack-v1",
        "evt-policy-v1",
    ]
    assert all_snaps[1].cause == CAUSE_LEGACY_REVIEW_ACK
    assert all_snaps[1].actor == format_manager_actor(_MGR_TWO_CTX)
    assert all_snaps[1].policy_payload["legacy_review_acknowledged"] is True
    assert all_snaps[0].window == DateWindow(date(2026, 11, 21), _AS_OF)

    # Filtering by cause & pagination
    ack_only = await list_ranking_snapshots(
        auth_context=_MGR_CTX,
        cause=CAUSE_LEGACY_REVIEW_ACK,
        session_factory=session_factory,
    )
    assert [s.event_id for s in ack_only] == ["evt-ack-v1"]

    paged = await list_ranking_snapshots(
        auth_context=_MGR_CTX,
        limit=1,
        offset=1,
        session_factory=session_factory,
    )
    assert [s.event_id for s in paged] == ["evt-ack-v1"]

    # Missing lookups return None; invalid lookup arguments raise ValueError
    assert (
        await get_ranking_snapshot(
            auth_context=_MGR_CTX,
            event_id="does-not-exist",
            session_factory=session_factory,
        )
        is None
    )
    with pytest.raises(ValueError):
        await get_ranking_snapshot(
            auth_context=_MGR_CTX, session_factory=session_factory
        )
    with pytest.raises(ValueError):
        await get_ranking_snapshot(
            auth_context=_MGR_CTX,
            snapshot_id=1,
            event_id="evt-policy-v1",
            session_factory=session_factory,
        )


@pytest.mark.asyncio
async def test_scorecard_mode_snapshot_and_deactivation_cause(
    async_db_engine: AsyncEngine,
) -> None:
    """Scorecard-mode policy edit records mode='scorecard'; True->False records CAUSE_MODE_DEACTIVATION."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    await _seed_fleet_fixture(session_factory, with_canaries=True)

    # Seed pre-activated scorecard mode directly in DB (activation workflow is Row 24c)
    async with session_factory() as db:
        db.add(
            RankingPolicyConfigORM(
                id=1,
                use_scorecard_ranking_inputs=True,
                lookback_days=30,
                driving_target_minutes=390,
                min_performance_shifts=5,
                updated_by="fleet.manager@example.com",
            )
        )
        await db.commit()

    current = await get_ranking_policy(
        auth_context=_MGR_CTX, seed_if_missing=False, session_factory=session_factory
    )
    updated_sc = replace(current, driving_target_minutes=395)
    await update_ranking_policy(
        updated_sc,
        auth_context=_MGR_CTX,
        as_of_date=_AS_OF,
        event_id="evt-sc-edit",
        session_factory=session_factory,
    )

    snap_sc = await get_ranking_snapshot(
        auth_context=_MGR_CTX,
        event_id="evt-sc-edit",
        session_factory=session_factory,
    )
    assert snap_sc is not None
    assert snap_sc.mode == "scorecard"
    assert snap_sc.cause == CAUSE_POLICY_UPDATE
    alex_entry = next(e for e in snap_sc.driver_entries if e.driver_name == "Alex")
    blair_entry = next(e for e in snap_sc.driver_entries if e.driver_name == "Blair")
    assert alex_entry.is_insufficient_data is False
    assert blair_entry.is_insufficient_data is True
    assert len(blair_entry.skipped_metrics) > 0
    assert all(isinstance(s, str) for s in blair_entry.skipped_metrics)

    # Deactivate scorecard mode via update_ranking_policy (True -> False)
    deactivated = replace(updated_sc, use_scorecard_ranking_inputs=False)
    await update_ranking_policy(
        deactivated,
        auth_context=_MGR_CTX,
        as_of_date=_AS_OF,
        event_id="evt-sc-deactivate",
        session_factory=session_factory,
    )
    snap_off = await get_ranking_snapshot(
        auth_context=_MGR_CTX,
        event_id="evt-sc-deactivate",
        session_factory=session_factory,
    )
    assert snap_off is not None
    assert snap_off.mode == "legacy"
    assert snap_off.cause == CAUSE_MODE_DEACTIVATION

    # Verify ranking_mode filter separates scorecard vs legacy snapshots cleanly
    scorecard_only = await list_ranking_snapshots(
        auth_context=_MGR_CTX,
        ranking_mode="scorecard",
        session_factory=session_factory,
    )
    assert [s.event_id for s in scorecard_only] == ["evt-sc-edit"]
    legacy_only = await list_ranking_snapshots(
        auth_context=_MGR_CTX,
        ranking_mode="legacy",
        session_factory=session_factory,
    )
    assert [s.event_id for s in legacy_only] == ["evt-sc-deactivate"]


@pytest.mark.asyncio
async def test_noop_policy_update_and_already_acked_legacy_review_create_zero_snapshots(
    async_db_engine: AsyncEngine,
) -> None:
    """No-op policy saves, default-equivalent saves, blocked activations, and repeat acks create 0 snapshots."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    await _seed_fleet_fixture(session_factory)

    # 1. Saving exact defaults on an empty policy table is a no-op -> 0 snapshots
    await update_ranking_policy(
        RankingPolicyConfig(),
        auth_context=_MGR_CTX,
        as_of_date=_AS_OF,
        session_factory=session_factory,
    )
    assert (
        await list_ranking_snapshots(
            auth_context=_MGR_CTX, session_factory=session_factory
        )
        == []
    )

    # 2. Effective update creates 1 snapshot
    custom_policy = RankingPolicyConfig(lookback_days=45, tardy_weight=0.25)
    await update_ranking_policy(
        custom_policy,
        auth_context=_MGR_CTX,
        as_of_date=_AS_OF,
        event_id="evt-effective-1",
        session_factory=session_factory,
    )
    snaps_after_1 = await list_ranking_snapshots(
        auth_context=_MGR_CTX, session_factory=session_factory
    )
    assert len(snaps_after_1) == 1

    # 3. Repeating identical policy save creates 0 new snapshots
    await update_ranking_policy(
        replace(custom_policy),
        auth_context=_MGR_CTX,
        as_of_date=_AS_OF,
        event_id="evt-noop-ignored",
        session_factory=session_factory,
    )
    snaps_after_noop = await list_ranking_snapshots(
        auth_context=_MGR_CTX, session_factory=session_factory
    )
    assert len(snaps_after_noop) == 1
    assert snaps_after_noop[0].event_id == "evt-effective-1"

    # 4. Blocked False -> True activation creates 0 new snapshots
    with pytest.raises(ValueError, match="use_scorecard_ranking_inputs"):
        await update_ranking_policy(
            replace(custom_policy, use_scorecard_ranking_inputs=True),
            auth_context=_MGR_CTX,
            as_of_date=_AS_OF,
            session_factory=session_factory,
        )
    assert (
        len(
            await list_ranking_snapshots(
                auth_context=_MGR_CTX, session_factory=session_factory
            )
        )
        == 1
    )

    # 5. First acknowledge_legacy_review creates 1 snapshot; repeat call creates 0
    await acknowledge_legacy_review(
        auth_context=_MGR_CTX,
        as_of_date=_AS_OF,
        event_id="evt-ack-once",
        session_factory=session_factory,
    )
    assert (
        len(
            await list_ranking_snapshots(
                auth_context=_MGR_CTX, session_factory=session_factory
            )
        )
        == 2
    )

    await acknowledge_legacy_review(
        auth_context=_MGR_CTX,
        as_of_date=_AS_OF,
        event_id="evt-ack-repeat-ignored",
        session_factory=session_factory,
    )
    snaps_final = await list_ranking_snapshots(
        auth_context=_MGR_CTX, session_factory=session_factory
    )
    assert [s.event_id for s in snaps_final] == ["evt-ack-once", "evt-effective-1"]


@pytest.mark.asyncio
async def test_duplicate_event_id_rejected_without_overwrite_and_rolls_back_policy(
    async_db_engine: AsyncEngine,
) -> None:
    """Duplicate event_id raises RankingSnapshotConflictError (ValueError) without overwriting or mutating policy."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    await _seed_fleet_fixture(session_factory)

    initial_policy = RankingPolicyConfig(lookback_days=45, driving_target_minutes=400)
    await update_ranking_policy(
        initial_policy,
        auth_context=_MGR_CTX,
        as_of_date=_AS_OF,
        event_id="evt-immutable-1",
        session_factory=session_factory,
    )
    original_snap = await get_ranking_snapshot(
        auth_context=_MGR_CTX,
        event_id="evt-immutable-1",
        session_factory=session_factory,
    )
    assert original_snap is not None

    # 1. Direct writer rejects duplicate event_id
    async with session_factory() as db:
        with pytest.raises(RankingSnapshotConflictError):
            await append_ranking_snapshot_in_session(
                db,
                cause=CAUSE_POLICY_UPDATE,
                auth_context=_MGR_CTX,
                as_of_date=_AS_OF,
                event_id="evt-immutable-1",
            )
        await db.rollback()

    # 2. Policy update reusing an existing event_id fails AND rolls back policy change
    attempted_policy = replace(
        initial_policy, lookback_days=90, driving_target_minutes=420
    )
    with pytest.raises(RankingSnapshotConflictError) as exc_info:
        await update_ranking_policy(
            attempted_policy,
            auth_context=_MGR_CTX,
            as_of_date=_AS_OF,
            event_id="evt-immutable-1",
            session_factory=session_factory,
        )
    assert isinstance(exc_info.value, ValueError)

    # Fresh session confirms policy was rolled back and original snapshot untouched
    reloaded_policy = await get_ranking_policy(
        auth_context=_MGR_CTX, seed_if_missing=False, session_factory=session_factory
    )
    assert reloaded_policy == initial_policy

    reloaded_snap = await get_ranking_snapshot(
        auth_context=_MGR_CTX,
        event_id="evt-immutable-1",
        session_factory=session_factory,
    )
    assert reloaded_snap == original_snap
    assert (
        len(
            await list_ranking_snapshots(
                auth_context=_MGR_CTX, session_factory=session_factory
            )
        )
        == 1
    )


def _enable_sqlite_fks(engine: AsyncEngine) -> None:
    @event.listens_for(engine.sync_engine, "connect")
    def _on_connect(dbapi_connection: Any, _connection_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


@pytest.mark.asyncio
async def test_append_ranking_snapshot_in_session_never_commits_on_its_own(
    tmp_path: Path,
) -> None:
    """`append_ranking_snapshot_in_session` flushes inside the caller's tx and never commits independently."""
    db_file = tmp_path / "no_self_commit.db"
    engine_writer = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    engine_reader = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    _enable_sqlite_fks(engine_writer)
    _enable_sqlite_fks(engine_reader)
    try:
        async with engine_writer.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        writer_factory = async_sessionmaker(
            bind=engine_writer, class_=AsyncSession, expire_on_commit=False
        )
        reader_factory = async_sessionmaker(
            bind=engine_reader, class_=AsyncSession, expire_on_commit=False
        )
        await _seed_fleet_fixture(writer_factory)

        async with writer_factory() as db:
            batch = SamsaraImportBatchORM(
                status="committed",
                window_start_date=date(2026, 12, 1),
                window_end_date=date(2026, 12, 20),
                content_set_digest="b" * 64,
                preview_digest="d" * 64,
                actor="fleet.manager@example.com",
            )
            db.add(batch)
            await db.flush()

            dto = await append_ranking_snapshot_in_session(
                db,
                cause=CAUSE_SAMSARA_IMPORT,
                auth_context=_MGR_CTX,
                as_of_date=_AS_OF,
                event_id="evt-uncommitted-1",
                import_batch_id=batch.id,
                input_summary_extra={"batch_file_count": 1},
            )
            assert dto.snapshot_id is not None
            assert dto.source_import_batch_id == batch.id
            assert dto.input_summary_payload["batch_file_count"] == 1
            # Caller explicitly rolls back instead of committing
            await db.rollback()

        # Brand-new independent connection MUST see 0 snapshots
        assert (
            await list_ranking_snapshots(
                auth_context=_MGR_CTX, session_factory=reader_factory
            )
            == []
        )
    finally:
        await engine_writer.dispose()
        await engine_reader.dispose()


@pytest.mark.asyncio
async def test_failing_last_write_rolls_back_policy_and_ack_verified_on_fresh_connection(
    tmp_path: Path,
) -> None:
    """Real SQLite BEFORE INSERT trigger failure on ranking_snapshots rolls back policy & ack atomically."""
    db_file = tmp_path / "snapshot_atomicity.db"
    engine_a = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    engine_b = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    _enable_sqlite_fks(engine_a)
    _enable_sqlite_fks(engine_b)
    try:
        async with engine_a.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        factory_a = async_sessionmaker(
            bind=engine_a, class_=AsyncSession, expire_on_commit=False
        )
        factory_b = async_sessionmaker(
            bind=engine_b, class_=AsyncSession, expire_on_commit=False
        )
        await _seed_fleet_fixture(factory_a)

        baseline_policy = RankingPolicyConfig(
            tier1_reliability_threshold=95.0,
            tier2_floor_reliability_pct=70.0,
            lookback_days=60,
            driving_target_minutes=390,
            legacy_review_acknowledged=False,
        )
        await update_ranking_policy(
            replace(baseline_policy, lookback_days=50),
            auth_context=_MGR_CTX,
            as_of_date=_AS_OF,
            event_id="evt-baseline",
            session_factory=factory_a,
        )
        committed_baseline = await get_ranking_policy(
            auth_context=_MGR_CTX, seed_if_missing=False, session_factory=factory_b
        )
        assert committed_baseline.lookback_days == 50
        assert committed_baseline.legacy_review_acknowledged is False

        # Install real DB trigger causing final INSERT INTO ranking_snapshots to abort
        async with engine_a.begin() as conn:
            await conn.execute(
                text(
                    """
                    CREATE TRIGGER trg_fail_ranking_snapshot_insert
                    BEFORE INSERT ON ranking_snapshots
                    BEGIN
                        SELECT RAISE(ABORT, 'simulated snapshot write failure');
                    END;
                    """
                )
            )

        # 1. Failing last write during update_ranking_policy MUST roll back policy update
        with pytest.raises(IntegrityError, match="simulated snapshot write failure"):
            await update_ranking_policy(
                replace(
                    committed_baseline, lookback_days=21, driving_target_minutes=410
                ),
                auth_context=_MGR_CTX,
                as_of_date=_AS_OF,
                event_id="evt-should-rollback-policy",
                session_factory=factory_a,
            )

        # Verify on brand-new independent engine/connection
        fresh_policy_after_update_fail = await get_ranking_policy(
            auth_context=_MGR_CTX, seed_if_missing=False, session_factory=factory_b
        )
        assert fresh_policy_after_update_fail == committed_baseline
        fresh_snaps_after_update_fail = await list_ranking_snapshots(
            auth_context=_MGR_CTX, session_factory=factory_b
        )
        assert [s.event_id for s in fresh_snaps_after_update_fail] == ["evt-baseline"]

        # 2. Failing last write during acknowledge_legacy_review MUST roll back ack flag
        with pytest.raises(IntegrityError, match="simulated snapshot write failure"):
            await acknowledge_legacy_review(
                auth_context=_MGR_CTX,
                as_of_date=_AS_OF,
                event_id="evt-should-rollback-ack",
                session_factory=factory_a,
            )

        fresh_policy_after_ack_fail = await get_ranking_policy(
            auth_context=_MGR_CTX, seed_if_missing=False, session_factory=factory_b
        )
        assert fresh_policy_after_ack_fail == committed_baseline
        assert fresh_policy_after_ack_fail.legacy_review_acknowledged is False
        fresh_snaps_after_ack_fail = await list_ranking_snapshots(
            auth_context=_MGR_CTX, session_factory=factory_b
        )
        assert [s.event_id for s in fresh_snaps_after_ack_fail] == ["evt-baseline"]

        # 3. Drop trigger and verify retry succeeds cleanly and persists across connections
        async with engine_a.begin() as conn:
            await conn.execute(text("DROP TRIGGER trg_fail_ranking_snapshot_insert"))

        await update_ranking_policy(
            replace(committed_baseline, lookback_days=21, driving_target_minutes=410),
            auth_context=_MGR_CTX,
            as_of_date=_AS_OF,
            event_id="evt-retry-policy-ok",
            session_factory=factory_a,
        )
        await acknowledge_legacy_review(
            auth_context=_MGR_CTX,
            as_of_date=_AS_OF,
            event_id="evt-retry-ack-ok",
            session_factory=factory_a,
        )

        fresh_policy_final = await get_ranking_policy(
            auth_context=_MGR_CTX, seed_if_missing=False, session_factory=factory_b
        )
        assert fresh_policy_final.lookback_days == 21
        assert fresh_policy_final.driving_target_minutes == 410
        assert fresh_policy_final.legacy_review_acknowledged is True
        fresh_snaps_final = await list_ranking_snapshots(
            auth_context=_MGR_CTX, session_factory=factory_b
        )
        assert [s.event_id for s in fresh_snaps_final] == [
            "evt-retry-ack-ok",
            "evt-retry-policy-ok",
            "evt-baseline",
        ]
    finally:
        await engine_a.dispose()
        await engine_b.dispose()


@pytest.mark.asyncio
async def test_policy_and_ack_acquire_d008_system_lock_before_policy_row(
    async_db_engine: AsyncEngine,
) -> None:
    """Verifies D-008 canonical lock ordering: SystemConstraintParamsORM(1) before RankingPolicyConfigORM(1)."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    await _seed_fleet_fixture(session_factory)

    statements: list[str] = []

    @event.listens_for(async_db_engine.sync_engine, "before_cursor_execute")
    def _trace(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _params: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        statements.append(statement.lower())

    try:
        statements.clear()
        await update_ranking_policy(
            RankingPolicyConfig(lookback_days=35),
            auth_context=_MGR_CTX,
            as_of_date=_AS_OF,
            session_factory=session_factory,
        )
        sys_idx = next(
            i for i, s in enumerate(statements) if "system_constraint_params" in s
        )
        pol_idx = next(
            i for i, s in enumerate(statements) if "ranking_policy_configs" in s
        )
        assert sys_idx < pol_idx

        statements.clear()
        await acknowledge_legacy_review(
            auth_context=_MGR_CTX,
            as_of_date=_AS_OF,
            session_factory=session_factory,
        )
        sys_idx_ack = next(
            i for i, s in enumerate(statements) if "system_constraint_params" in s
        )
        pol_idx_ack = next(
            i for i, s in enumerate(statements) if "ranking_policy_configs" in s
        )
        assert sys_idx_ack < pol_idx_ack
    finally:
        event.remove(async_db_engine.sync_engine, "before_cursor_execute", _trace)


@pytest.mark.asyncio
async def test_snapshot_json_never_embeds_manager_notes_exception_reasons_or_addresses(
    async_db_engine: AsyncEngine,
) -> None:
    """Seeded private notes, exception reasons, override reasons, and addresses never appear in stored snapshots."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    await _seed_fleet_fixture(session_factory, with_canaries=True)

    # Emit legacy-mode snapshot
    await update_ranking_policy(
        RankingPolicyConfig(lookback_days=30),
        auth_context=_MGR_CTX,
        as_of_date=_AS_OF,
        event_id="evt-privacy-legacy",
        session_factory=session_factory,
    )

    # Flip to scorecard mode in DB and emit scorecard-mode snapshot too
    async with session_factory() as db:
        row = await db.get(RankingPolicyConfigORM, 1)
        assert row is not None
        row.use_scorecard_ranking_inputs = True
        await db.commit()

    await update_ranking_policy(
        RankingPolicyConfig(
            lookback_days=30,
            use_scorecard_ranking_inputs=True,
            driving_target_minutes=395,
        ),
        auth_context=_MGR_CTX,
        as_of_date=_AS_OF,
        event_id="evt-privacy-scorecard",
        session_factory=session_factory,
    )

    canaries = (
        "CANARY_MGR_NOTE_SECRET_991",
        "CANARY_EXC_CUSTOM_REASON_881",
        "CANARY_EXC_REASON_PRIVATE_882",
        "CANARY_OVERRIDE_REASON_773",
        "CANARY_DRIVER_CUSTOM_NOTE_664",
        "CANARY_ADDR_555",
        "1234 Elm St",
        "CANARY_CALLOUT_REASON_446",
    )

    async with session_factory() as db:
        rows = (await db.execute(select(RankingSnapshotORM))).scalars().all()
        assert len(rows) == 2
        for snap_row in rows:
            serialized = json.dumps(
                {
                    "event_id": snap_row.event_id,
                    "cause": snap_row.cause,
                    "actor": snap_row.actor,
                    "ranking_mode": snap_row.ranking_mode,
                    "policy_json": snap_row.policy_json,
                    "weights_json": snap_row.weights_json,
                    "input_summary_json": snap_row.input_summary_json,
                    "driver_entries_json": snap_row.driver_entries_json,
                },
                sort_keys=True,
            )
            for canary in canaries:
                assert canary not in serialized, (
                    f"Privacy canary {canary!r} leaked into snapshot {snap_row.event_id}"
                )

    # Also verify private keys in input_summary_extra are rejected
    async with session_factory() as db:
        for bad_extra in (
            {"manager_notes": "CANARY_MGR_NOTE"},
            {"street_address": "123 Main St"},
            {"override_reason": "private"},
            {"nested": {"exception_reason": "private"}},
        ):
            with pytest.raises(ValueError):
                await append_ranking_snapshot_in_session(
                    db,
                    cause=CAUSE_POLICY_UPDATE,
                    auth_context=_MGR_CTX,
                    as_of_date=_AS_OF,
                    input_summary_extra=bad_extra,
                )
        await db.rollback()


@pytest.mark.asyncio
async def test_snapshot_loads_mixed_case_whitespace_active_driver_when_drivers_omitted(
    async_db_engine: AsyncEngine,
) -> None:
    """When `drivers=None`, `_load_active_drivers_in_session` captures trimmed case-insensitive `' active '` rows."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    await _seed_fleet_fixture(session_factory)

    # Seed legacy mixed-case/whitespace status rows directly in real SQLite
    async with async_db_engine.begin() as conn:
        await conn.execute(text("PRAGMA ignore_check_constraints = ON"))
        try:
            await conn.execute(
                text(
                    """
                    INSERT INTO driver_profiles (
                        name, shift_type, status, avail_days_per_wk, min_wkly, max_wkly,
                        target_2wk, target_w1, target_w2, require_consecutive_days,
                        min_weekend_days_off, max_consecutive_days, priority_boost,
                        previous_cycle_shifts, last_30_days_shifts, custom_notes,
                        roster_order, hard_min_wkly
                    ) VALUES
                        ('Devon', 'Afternoon', ' active ', 5, 3, 5, 8, 4, 4, 0, 0, 5, 0, 8, 16, '', 10, 2),
                        ('Retired', 'Morning', ' inactive ', 5, 3, 5, 8, 4, 4, 0, 0, 5, 0, 8, 16, '', 11, 2)
                    """
                )
            )
        finally:
            await conn.execute(text("PRAGMA ignore_check_constraints = OFF"))

    await update_ranking_policy(
        RankingPolicyConfig(lookback_days=40),
        auth_context=_MGR_CTX,
        as_of_date=_AS_OF,
        event_id="evt-mixed-case-active",
        session_factory=session_factory,
    )

    snap = await get_ranking_snapshot(
        auth_context=_MGR_CTX,
        event_id="evt-mixed-case-active",
        session_factory=session_factory,
    )
    assert snap is not None
    captured_names = {entry.driver_name for entry in snap.driver_entries}
    assert captured_names == {"Alex", "Blair", "Casey", "Devon"}
    assert "Retired" not in captured_names
    assert "Dormant" not in captured_names


# ==============================================================================
# ROW 24b — METRIC CRUD, VALUE EDITS, BULK OPS & OVERRIDE SNAPSHOT HISTORY
# ==============================================================================


@pytest.mark.asyncio
async def test_metric_crud_paths_append_single_snapshot_and_suppress_noops(
    async_db_engine: AsyncEngine,
) -> None:
    """Metric upsert, bulk upsert (incl. seed_defaults_if_needed), and delete each append 1 snapshot on change and 0 on no-op."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    await _seed_fleet_fixture(session_factory)

    # 1. Single upsert (insert new custom metric) -> 1 snapshot
    safety_v1 = RankingMetricSpec(
        metric_key="safety_index",
        display_name="Safety Index",
        weight=25.0,
        direction=DIRECTION_HIGHER_IS_BETTER,
        normalization_mode=NORM_MODE_PERCENT_0_100,
        display_order=3,
    )
    await upsert_ranking_metric(
        safety_v1,
        auth_context=_MGR_CTX,
        session_factory=session_factory,
    )
    snaps = await list_ranking_snapshots(
        auth_context=_MGR_CTX, session_factory=session_factory
    )
    assert len(snaps) == 1
    assert snaps[0].cause == CAUSE_METRIC_CHANGE
    keys_after_insert = {
        m["metric_key"] for m in snaps[0].weights_payload["legacy_metrics"]
    }
    assert "safety_index" in keys_after_insert

    # Repeat identical single upsert -> 0 new snapshots
    await upsert_ranking_metric(
        safety_v1,
        auth_context=_MGR_CTX,
        session_factory=session_factory,
    )
    assert (
        len(
            await list_ranking_snapshots(
                auth_context=_MGR_CTX, session_factory=session_factory
            )
        )
        == 1
    )

    # 2. Single upsert (edit existing custom metric weight) -> 1 new snapshot (total 2)
    safety_v2 = replace(safety_v1, weight=30.0)
    await upsert_ranking_metric(
        safety_v2,
        auth_context=_MGR_CTX,
        session_factory=session_factory,
    )
    snaps = await list_ranking_snapshots(
        auth_context=_MGR_CTX, session_factory=session_factory
    )
    assert len(snaps) == 2
    assert snaps[0].cause == CAUSE_METRIC_CHANGE
    weights_by_key = {
        m["metric_key"]: m["weight"] for m in snaps[0].weights_payload["legacy_metrics"]
    }
    assert weights_by_key["safety_index"] == 30.0

    # 3. Multi-row bulk_upsert_ranking_metrics -> EXACTLY ONE snapshot for whole batch (total 3)
    csat_spec = RankingMetricSpec(
        metric_key="customer_csat",
        display_name="Customer CSAT",
        weight=15.0,
        direction=DIRECTION_HIGHER_IS_BETTER,
        normalization_mode=NORM_MODE_FLEET_MINMAX,
        display_order=4,
    )
    safety_v3 = replace(safety_v2, weight=20.0)
    await bulk_upsert_ranking_metrics(
        [safety_v3, csat_spec],
        auth_context=_MGR_CTX,
        session_factory=session_factory,
    )
    snaps = await list_ranking_snapshots(
        auth_context=_MGR_CTX, session_factory=session_factory
    )
    assert len(snaps) == 3
    assert snaps[0].cause == CAUSE_METRIC_CHANGE
    weights_by_key = {
        m["metric_key"]: m["weight"] for m in snaps[0].weights_payload["legacy_metrics"]
    }
    assert weights_by_key["safety_index"] == 20.0
    assert weights_by_key["customer_csat"] == 15.0

    # No-op bulk calls (empty list & identical specs) -> 0 new snapshots
    await bulk_upsert_ranking_metrics(
        [], auth_context=_MGR_CTX, session_factory=session_factory
    )
    await bulk_upsert_ranking_metrics(
        [safety_v3, csat_spec],
        auth_context=_MGR_CTX,
        session_factory=session_factory,
    )
    assert (
        len(
            await list_ranking_snapshots(
                auth_context=_MGR_CTX, session_factory=session_factory
            )
        )
        == 3
    )

    # 4. Delete existing custom metric -> 1 new snapshot (total 4)
    deleted = await delete_ranking_metric(
        "customer_csat",
        auth_context=_MGR_CTX,
        session_factory=session_factory,
    )
    assert deleted is True
    snaps = await list_ranking_snapshots(
        auth_context=_MGR_CTX, session_factory=session_factory
    )
    assert len(snaps) == 4
    assert snaps[0].cause == CAUSE_METRIC_CHANGE
    keys_after_delete = {
        m["metric_key"] for m in snaps[0].weights_payload["legacy_metrics"]
    }
    assert "customer_csat" not in keys_after_delete

    # Delete nonexistent metric -> False & 0 new snapshots; built-in reject -> ValueError & 0
    assert (
        await delete_ranking_metric(
            "nonexistent_metric",
            auth_context=_MGR_CTX,
            session_factory=session_factory,
        )
        is False
    )
    with pytest.raises(ValueError, match="Built-in ranking metric"):
        await delete_ranking_metric(
            BUILTIN_METRIC_ON_TIME,
            auth_context=_MGR_CTX,
            session_factory=session_factory,
        )
    assert (
        len(
            await list_ranking_snapshots(
                auth_context=_MGR_CTX, session_factory=session_factory
            )
        )
        == 4
    )


@pytest.mark.asyncio
async def test_bulk_upsert_ranking_metrics_with_seed_defaults_emits_single_snapshot(
    tmp_path: Path,
) -> None:
    """Seeding defaults + upserting metrics in `bulk_upsert_ranking_metrics` emits 1 snapshot (and 0 for seed-only / no-op)."""
    db_file = tmp_path / "seed_and_bulk.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    _enable_sqlite_fks(engine)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        sf = async_sessionmaker(
            bind=engine, class_=AsyncSession, expire_on_commit=False
        )

        async with sf() as db:
            db.add(
                SystemConstraintParamsORM.from_domain(
                    SystemConstraintParams(), row_id=1
                )
            )
            db.add(DriverProfileORM.from_domain(_make_driver("Alex"), roster_order=0))
            await db.commit()

        # 1. `seed_default_ranking_metrics` alone emits 0 snapshots
        await seed_default_ranking_metrics(auth_context=_MGR_CTX, session_factory=sf)
        assert (
            await list_ranking_snapshots(auth_context=_MGR_CTX, session_factory=sf)
            == []
        )

        # 2. Saving untouched default specs with `seed_defaults_if_needed=True` is a no-op -> 0 snapshots
        await bulk_upsert_ranking_metrics(
            get_default_ranking_metrics(),
            auth_context=_MGR_CTX,
            seed_defaults_if_needed=True,
            session_factory=sf,
        )
        assert (
            await list_ranking_snapshots(auth_context=_MGR_CTX, session_factory=sf)
            == []
        )

        # 3. Clear metrics table to simulate unseeded DB; verify trigger failure rolls back BOTH seeding AND custom upsert!
        async with sf() as db:
            await db.execute(text("DELETE FROM ranking_metric_definitions"))
            await db.commit()

        custom_extra = RankingMetricSpec(
            metric_key="eco_score",
            display_name="Eco Driving",
            weight=10.0,
            direction=DIRECTION_HIGHER_IS_BETTER,
            normalization_mode=NORM_MODE_PERCENT_0_100,
            display_order=6,
        )
        engine_check = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
        _enable_sqlite_fks(engine_check)
        try:
            sf_check = async_sessionmaker(
                bind=engine_check, class_=AsyncSession, expire_on_commit=False
            )
            async with engine.begin() as conn:
                await conn.execute(
                    text(
                        """
                        CREATE TRIGGER trg_fail_seed_bulk_snap
                        BEFORE INSERT ON ranking_snapshots
                        BEGIN
                            SELECT RAISE(ABORT, 'simulated seed-bulk snapshot failure');
                        END;
                        """
                    )
                )
            with pytest.raises(
                IntegrityError, match="simulated seed-bulk snapshot failure"
            ):
                await bulk_upsert_ranking_metrics(
                    [custom_extra],
                    auth_context=_MGR_CTX,
                    seed_defaults_if_needed=True,
                    session_factory=sf,
                )
            assert (
                await list_ranking_metrics(
                    auth_context=_MGR_CTX,
                    seed_defaults=False,
                    session_factory=sf_check,
                )
                == []
            )
            assert (
                await list_ranking_snapshots(
                    auth_context=_MGR_CTX, session_factory=sf_check
                )
                == []
            )
            async with engine.begin() as conn:
                await conn.execute(text("DROP TRIGGER trg_fail_seed_bulk_snap"))
        finally:
            await engine_check.dispose()

        # 4. Retry seed + add custom metric in ONE call -> EXACTLY 1 snapshot
        await bulk_upsert_ranking_metrics(
            [custom_extra],
            auth_context=_MGR_CTX,
            seed_defaults_if_needed=True,
            session_factory=sf,
        )
        snaps = await list_ranking_snapshots(auth_context=_MGR_CTX, session_factory=sf)
        assert len(snaps) == 1
        assert snaps[0].cause == CAUSE_METRIC_CHANGE
        keys = {m["metric_key"] for m in snaps[0].weights_payload["legacy_metrics"]}
        assert {"shifts_finished_early", "on_time_pct", "eco_score"}.issubset(keys)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_driver_value_mutation_paths_append_single_snapshot_and_suppress_noops(
    async_db_engine: AsyncEngine,
) -> None:
    """Single upsert, bulk upsert, delete, and combined apply_driver_ranking_value_changes emit 1 snapshot per effective op."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    await _seed_fleet_fixture(session_factory)

    # 1. Single upsert (update existing value for Alex: 10.0 -> 2.0) -> 1 snapshot
    await upsert_driver_ranking_value(
        "Alex",
        "shifts_finished_early",
        2.0,
        auth_context=_MGR_CTX,
        session_factory=session_factory,
    )
    snaps = await list_ranking_snapshots(
        auth_context=_MGR_CTX, session_factory=session_factory
    )
    assert len(snaps) == 1
    assert snaps[0].cause == CAUSE_VALUE_CHANGE

    # Repeat identical single upsert -> 0 new snapshots
    await upsert_driver_ranking_value(
        "Alex",
        "shifts_finished_early",
        2.0,
        auth_context=_MGR_CTX,
        session_factory=session_factory,
    )
    assert (
        len(
            await list_ranking_snapshots(
                auth_context=_MGR_CTX, session_factory=session_factory
            )
        )
        == 1
    )

    # 2. Multi-row bulk_upsert_driver_ranking_values -> EXACTLY ONE snapshot (total 2)
    await bulk_upsert_driver_ranking_values(
        {
            ("Alex", "shifts_finished_early"): 40.0,
            ("Blair", "shifts_finished_early"): 5.0,
            ("Casey", "shifts_finished_early"): 12.0,
        },
        auth_context=_MGR_CTX,
        session_factory=session_factory,
    )
    snaps = await list_ranking_snapshots(
        auth_context=_MGR_CTX, session_factory=session_factory
    )
    assert len(snaps) == 2
    assert snaps[0].cause == CAUSE_VALUE_CHANGE
    # Blair (5.0 early) now beats Alex (40.0 early) on Morning shift
    morning_ranks = {
        e.driver_name: e.final_shift_rank
        for e in snaps[0].driver_entries
        if e.shift_type == "Morning"
    }
    assert morning_ranks["Blair"] < morning_ranks["Alex"]

    # No-op bulk upsert (empty dict & identical values) -> 0 new snapshots
    await bulk_upsert_driver_ranking_values(
        {}, auth_context=_MGR_CTX, session_factory=session_factory
    )
    await bulk_upsert_driver_ranking_values(
        {
            ("Alex", "shifts_finished_early"): 40.0,
            ("Blair", "shifts_finished_early"): 5.0,
        },
        auth_context=_MGR_CTX,
        session_factory=session_factory,
    )
    assert (
        len(
            await list_ranking_snapshots(
                auth_context=_MGR_CTX, session_factory=session_factory
            )
        )
        == 2
    )

    # 3. Single delete (existing) -> 1 new snapshot (total 3); nonexistent -> False & 0
    assert (
        await delete_driver_ranking_value(
            "Casey",
            "shifts_finished_early",
            auth_context=_MGR_CTX,
            session_factory=session_factory,
        )
        is True
    )
    assert (
        len(
            await list_ranking_snapshots(
                auth_context=_MGR_CTX, session_factory=session_factory
            )
        )
        == 3
    )
    assert (
        await delete_driver_ranking_value(
            "Casey",
            "shifts_finished_early",
            auth_context=_MGR_CTX,
            session_factory=session_factory,
        )
        is False
    )
    assert (
        len(
            await list_ranking_snapshots(
                auth_context=_MGR_CTX, session_factory=session_factory
            )
        )
        == 3
    )

    # 4. Combined apply_driver_ranking_value_changes (2 upserts + 1 delete) -> EXACTLY ONE snapshot (total 4)
    await apply_driver_ranking_value_changes(
        {
            ("Alex", "shifts_finished_early"): 8.0,
            ("Casey", "shifts_finished_early"): 15.0,
        },
        [("Blair", "shifts_finished_early")],
        auth_context=_MGR_CTX,
        session_factory=session_factory,
    )
    snaps = await list_ranking_snapshots(
        auth_context=_MGR_CTX, session_factory=session_factory
    )
    assert len(snaps) == 4
    assert snaps[0].cause == CAUSE_VALUE_CHANGE
    assert snaps[0].input_summary_payload["custom_value_count"] == 2

    # No-op combined apply (empty & identical upserts + nonexistent delete) -> 0 new snapshots
    await apply_driver_ranking_value_changes(
        {}, [], auth_context=_MGR_CTX, session_factory=session_factory
    )
    await apply_driver_ranking_value_changes(
        {("Alex", "shifts_finished_early"): 8.0},
        [("Blair", "shifts_finished_early")],
        auth_context=_MGR_CTX,
        session_factory=session_factory,
    )
    assert (
        len(
            await list_ranking_snapshots(
                auth_context=_MGR_CTX, session_factory=session_factory
            )
        )
        == 4
    )


@pytest.mark.asyncio
async def test_manual_rank_override_paths_append_single_snapshot_and_suppress_noops(
    async_db_engine: AsyncEngine,
) -> None:
    """Manual rank override upsert & delete each emit 1 snapshot on change, 0 on no-op, and never leak override_reason."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    await _seed_fleet_fixture(session_factory)

    # 1. Insert manual override pinning Blair -> #1
    await upsert_driver_rank_override(
        "Blair",
        1,
        "CANARY_PIN_REASON_24B",
        auth_context=_MGR_CTX,
        session_factory=session_factory,
    )
    snaps = await list_ranking_snapshots(
        auth_context=_MGR_CTX, session_factory=session_factory
    )
    assert len(snaps) == 1
    assert snaps[0].cause == CAUSE_OVERRIDE_CHANGE
    assert snaps[0].input_summary_payload["manual_override_count"] == 1
    blair_entry = next(e for e in snaps[0].driver_entries if e.driver_name == "Blair")
    assert blair_entry.final_shift_rank == 1
    assert "CANARY_PIN_REASON_24B" not in json.dumps(
        {
            "policy": dict(snaps[0].policy_payload),
            "weights": dict(snaps[0].weights_payload),
            "summary": dict(snaps[0].input_summary_payload),
            "entries": [e.driver_name for e in snaps[0].driver_entries],
        }
    )

    # Repeat identical override (including case variant) -> 0 new snapshots
    await upsert_driver_rank_override(
        "blair",
        1,
        "CANARY_PIN_REASON_24B",
        auth_context=_MGR_CTX,
        session_factory=session_factory,
    )
    assert (
        len(
            await list_ranking_snapshots(
                auth_context=_MGR_CTX, session_factory=session_factory
            )
        )
        == 1
    )

    # Update override rank -> 1 new snapshot (total 2)
    await upsert_driver_rank_override(
        "Blair",
        2,
        "Adjusted pin rank",
        auth_context=_MGR_CTX,
        session_factory=session_factory,
    )
    snaps = await list_ranking_snapshots(
        auth_context=_MGR_CTX, session_factory=session_factory
    )
    assert len(snaps) == 2
    assert snaps[0].cause == CAUSE_OVERRIDE_CHANGE

    # Delete existing override -> 1 new snapshot (total 3)
    assert (
        await delete_driver_rank_override(
            "blair", auth_context=_MGR_CTX, session_factory=session_factory
        )
        is True
    )
    snaps = await list_ranking_snapshots(
        auth_context=_MGR_CTX, session_factory=session_factory
    )
    assert len(snaps) == 3
    assert snaps[0].cause == CAUSE_OVERRIDE_CHANGE
    assert snaps[0].input_summary_payload["manual_override_count"] == 0

    # Delete nonexistent override -> False & 0 new snapshots
    assert (
        await delete_driver_rank_override(
            "Blair", auth_context=_MGR_CTX, session_factory=session_factory
        )
        is False
    )
    assert (
        len(
            await list_ranking_snapshots(
                auth_context=_MGR_CTX, session_factory=session_factory
            )
        )
        == 3
    )


@pytest.mark.asyncio
async def test_remaining_mutation_paths_acquire_d008_system_lock_first(
    async_db_engine: AsyncEngine,
) -> None:
    """Every 24b mutation path locks SystemConstraintParamsORM(1) before its target ranking table."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    await _seed_fleet_fixture(session_factory)

    statements: list[str] = []

    @event.listens_for(async_db_engine.sync_engine, "before_cursor_execute")
    def _trace(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _params: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        statements.append(statement.lower())

    def _assert_sys_before(target_table: str) -> None:
        sys_idx = next(
            i for i, s in enumerate(statements) if "system_constraint_params" in s
        )
        tgt_idx = next(i for i, s in enumerate(statements) if target_table in s)
        assert sys_idx < tgt_idx, (
            f"Expected system_constraint_params before {target_table}, got: {statements}"
        )

    try:
        spec_a = RankingMetricSpec(
            metric_key="lock_metric_a", display_name="Lock A", weight=10.0
        )
        spec_b = RankingMetricSpec(
            metric_key="lock_metric_b", display_name="Lock B", weight=12.0
        )

        statements.clear()
        await upsert_ranking_metric(
            spec_a, auth_context=_MGR_CTX, session_factory=session_factory
        )
        _assert_sys_before("ranking_metric_definitions")

        statements.clear()
        await bulk_upsert_ranking_metrics(
            [spec_b], auth_context=_MGR_CTX, session_factory=session_factory
        )
        _assert_sys_before("ranking_metric_definitions")

        statements.clear()
        await upsert_driver_ranking_value(
            "Alex",
            "lock_metric_a",
            85.0,
            auth_context=_MGR_CTX,
            session_factory=session_factory,
        )
        _assert_sys_before("driver_ranking_values")

        statements.clear()
        await bulk_upsert_driver_ranking_values(
            {("Blair", "lock_metric_a"): 90.0},
            auth_context=_MGR_CTX,
            session_factory=session_factory,
        )
        _assert_sys_before("driver_ranking_values")

        statements.clear()
        await apply_driver_ranking_value_changes(
            {("Casey", "lock_metric_a"): 80.0},
            [("Blair", "lock_metric_a")],
            auth_context=_MGR_CTX,
            session_factory=session_factory,
        )
        _assert_sys_before("driver_ranking_values")

        statements.clear()
        await delete_driver_ranking_value(
            "Casey",
            "lock_metric_a",
            auth_context=_MGR_CTX,
            session_factory=session_factory,
        )
        _assert_sys_before("driver_ranking_values")

        statements.clear()
        await delete_ranking_metric(
            "lock_metric_b", auth_context=_MGR_CTX, session_factory=session_factory
        )
        _assert_sys_before("ranking_metric_definitions")

        statements.clear()
        await upsert_driver_rank_override(
            "Alex",
            1,
            "Lock test",
            auth_context=_MGR_CTX,
            session_factory=session_factory,
        )
        _assert_sys_before("driver_rank_overrides")

        statements.clear()
        await delete_driver_rank_override(
            "Alex", auth_context=_MGR_CTX, session_factory=session_factory
        )
        _assert_sys_before("driver_rank_overrides")
    finally:
        event.remove(async_db_engine.sync_engine, "before_cursor_execute", _trace)


@pytest.mark.asyncio
async def test_failing_last_write_rolls_back_all_24b_mutation_categories_verified_on_fresh_connection(
    tmp_path: Path,
) -> None:
    """Real SQLite BEFORE INSERT trigger abort rolls back metric CRUD, value edits, and overrides on an independent connection."""
    db_file = tmp_path / "atomicity_24b.db"
    engine_a = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    engine_b = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    _enable_sqlite_fks(engine_a)
    _enable_sqlite_fks(engine_b)
    try:
        async with engine_a.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        factory_a = async_sessionmaker(
            bind=engine_a, class_=AsyncSession, expire_on_commit=False
        )
        factory_b = async_sessionmaker(
            bind=engine_b, class_=AsyncSession, expire_on_commit=False
        )
        await _seed_fleet_fixture(factory_a)

        # Seed one baseline override before installing trigger
        await upsert_driver_rank_override(
            "Alex",
            1,
            "Baseline pin",
            auth_context=_MGR_CTX,
            session_factory=factory_a,
        )

        baseline_metrics = await list_ranking_metrics(
            auth_context=_MGR_CTX, seed_defaults=False, session_factory=factory_b
        )
        baseline_values = await list_driver_ranking_values(
            auth_context=_MGR_CTX, session_factory=factory_b
        )
        baseline_overrides = await list_driver_rank_overrides(
            auth_context=_MGR_CTX, session_factory=factory_b
        )
        baseline_snaps = await list_ranking_snapshots(
            auth_context=_MGR_CTX, session_factory=factory_b
        )
        assert len(baseline_snaps) == 1

        # Install real trigger aborting every ranking_snapshots insert
        async with engine_a.begin() as conn:
            await conn.execute(
                text(
                    """
                    CREATE TRIGGER trg_fail_ranking_snapshot_insert_24b
                    BEFORE INSERT ON ranking_snapshots
                    BEGIN
                        SELECT RAISE(ABORT, 'simulated 24b snapshot write failure');
                    END;
                    """
                )
            )

        async def _assert_baseline_intact_on_fresh_connection() -> None:
            assert (
                await list_ranking_metrics(
                    auth_context=_MGR_CTX,
                    seed_defaults=False,
                    session_factory=factory_b,
                )
                == baseline_metrics
            )
            assert (
                await list_driver_ranking_values(
                    auth_context=_MGR_CTX, session_factory=factory_b
                )
                == baseline_values
            )
            assert (
                await list_driver_rank_overrides(
                    auth_context=_MGR_CTX, session_factory=factory_b
                )
                == baseline_overrides
            )
            assert (
                len(
                    await list_ranking_snapshots(
                        auth_context=_MGR_CTX, session_factory=factory_b
                    )
                )
                == 1
            )

        # 1. Metric CRUD rollbacks (upsert, bulk_upsert, bulk_upsert w/ seed_defaults_if_needed, delete w/ cascaded values)
        with pytest.raises(
            IntegrityError, match="simulated 24b snapshot write failure"
        ):
            await upsert_ranking_metric(
                RankingMetricSpec(
                    metric_key="rb_metric", display_name="RB Metric", weight=10.0
                ),
                auth_context=_MGR_CTX,
                session_factory=factory_a,
            )
        await _assert_baseline_intact_on_fresh_connection()

        with pytest.raises(
            IntegrityError, match="simulated 24b snapshot write failure"
        ):
            await bulk_upsert_ranking_metrics(
                [
                    RankingMetricSpec(
                        metric_key="rb_bulk_1", display_name="RB Bulk 1", weight=10.0
                    ),
                    RankingMetricSpec(
                        metric_key="shifts_finished_early",
                        display_name="Shifts Finished Early %",
                        weight=99.0,
                        direction=DIRECTION_LOWER_IS_BETTER,
                        normalization_mode=NORM_MODE_PERCENT_0_100,
                        display_order=1,
                    ),
                ],
                auth_context=_MGR_CTX,
                seed_defaults_if_needed=True,
                session_factory=factory_a,
            )
        await _assert_baseline_intact_on_fresh_connection()

        with pytest.raises(
            IntegrityError, match="simulated 24b snapshot write failure"
        ):
            await delete_ranking_metric(
                "shifts_finished_early",
                auth_context=_MGR_CTX,
                session_factory=factory_a,
            )
        await _assert_baseline_intact_on_fresh_connection()

        # 2. Value edit rollbacks (single upsert, bulk upsert, single delete, combined apply)
        with pytest.raises(
            IntegrityError, match="simulated 24b snapshot write failure"
        ):
            await upsert_driver_ranking_value(
                "Alex",
                "shifts_finished_early",
                99.0,
                auth_context=_MGR_CTX,
                session_factory=factory_a,
            )
        await _assert_baseline_intact_on_fresh_connection()

        with pytest.raises(
            IntegrityError, match="simulated 24b snapshot write failure"
        ):
            await bulk_upsert_driver_ranking_values(
                {
                    ("Alex", "shifts_finished_early"): 77.0,
                    ("Blair", "shifts_finished_early"): 66.0,
                },
                auth_context=_MGR_CTX,
                session_factory=factory_a,
            )
        await _assert_baseline_intact_on_fresh_connection()

        with pytest.raises(
            IntegrityError, match="simulated 24b snapshot write failure"
        ):
            await delete_driver_ranking_value(
                "Alex",
                "shifts_finished_early",
                auth_context=_MGR_CTX,
                session_factory=factory_a,
            )
        await _assert_baseline_intact_on_fresh_connection()

        with pytest.raises(
            IntegrityError, match="simulated 24b snapshot write failure"
        ):
            await apply_driver_ranking_value_changes(
                {("Alex", "shifts_finished_early"): 55.0},
                [("Blair", "shifts_finished_early")],
                auth_context=_MGR_CTX,
                session_factory=factory_a,
            )
        await _assert_baseline_intact_on_fresh_connection()

        # 3. Override rollbacks (upsert & delete)
        with pytest.raises(
            IntegrityError, match="simulated 24b snapshot write failure"
        ):
            await upsert_driver_rank_override(
                "Blair",
                1,
                "Should rollback",
                auth_context=_MGR_CTX,
                session_factory=factory_a,
            )
        await _assert_baseline_intact_on_fresh_connection()

        with pytest.raises(
            IntegrityError, match="simulated 24b snapshot write failure"
        ):
            await delete_driver_rank_override(
                "Alex",
                auth_context=_MGR_CTX,
                session_factory=factory_a,
            )
        await _assert_baseline_intact_on_fresh_connection()

        # 4. Drop trigger and confirm retries succeed cleanly across connections
        async with engine_a.begin() as conn:
            await conn.execute(
                text("DROP TRIGGER trg_fail_ranking_snapshot_insert_24b")
            )

        await upsert_ranking_metric(
            RankingMetricSpec(
                metric_key="rb_metric", display_name="RB Metric", weight=10.0
            ),
            auth_context=_MGR_CTX,
            session_factory=factory_a,
        )
        await apply_driver_ranking_value_changes(
            {("Alex", "rb_metric"): 88.0},
            [("Blair", "shifts_finished_early")],
            auth_context=_MGR_CTX,
            session_factory=factory_a,
        )
        await delete_driver_rank_override(
            "Alex", auth_context=_MGR_CTX, session_factory=factory_a
        )

        final_snaps = await list_ranking_snapshots(
            auth_context=_MGR_CTX, session_factory=factory_b
        )
        assert [s.cause for s in final_snaps] == [
            CAUSE_OVERRIDE_CHANGE,
            CAUSE_VALUE_CHANGE,
            CAUSE_METRIC_CHANGE,
            CAUSE_OVERRIDE_CHANGE,
        ]
        final_vals = await list_driver_ranking_values(
            auth_context=_MGR_CTX, session_factory=factory_b
        )
        assert final_vals[("Alex", "rb_metric")] == 88.0
        assert ("Blair", "shifts_finished_early") not in final_vals
        assert (
            await list_driver_rank_overrides(
                auth_context=_MGR_CTX, session_factory=factory_b
            )
            == []
        )
    finally:
        await engine_a.dispose()
        await engine_b.dispose()
