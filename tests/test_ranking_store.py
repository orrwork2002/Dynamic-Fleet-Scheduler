"""Async SQLite integration & RBAC tests for `src/ranking_store.py` (A1, A3, A9, D-003, D-013)."""

from __future__ import annotations

import ast
import asyncio
import json
import os
from dataclasses import replace
from datetime import date, time, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest
import streamlit as st
from sqlalchemy import delete, select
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
    ARCHIVE_SNAPSHOTS_META_ID,
    PAYLOAD_JSON_KEY,
    PRIMARY_ACTIVE_META_ID,
    STACKED_BLOCKS_META_ID,
    ActiveScheduleMetadataORM,
    AssignmentRecordORM,
    Base,
    CallOutRecordORM,
    CycleDateConfigORM,
    DriverProfileORM,
    DriverRankingValueORM,
    DriverRankOverrideORM,
    RankingMetricDefinitionORM,
    RankingPolicyConfigORM,
    TardinessRecordORM,
    VehicleSpecORM,
)
from src.history_store import save_persistent_app_state
from src.models import (
    CycleDateConfig,
    DriverProfile,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
    _format_called_out_cell,
)
from src.ranking_engine import (
    BUILTIN_METRIC_ATTENDANCE_RELIABILITY,
    BUILTIN_METRIC_AVAIL_DAYS,
    BUILTIN_METRIC_ON_TIME,
    DIRECTION_HIGHER_IS_BETTER,
    DIRECTION_LOWER_IS_BETTER,
    NORM_MODE_FLEET_MINMAX,
    NORM_MODE_PERCENT_0_100,
    DriverAttendanceSummary,
    RankingMetricSpec,
    RankingPolicyConfig,
)
from src.ranking_store import (
    _execute_acknowledge_legacy_review,
    _execute_bulk_upsert_driver_ranking_values,
    _execute_delete_driver_rank_override,
    _execute_delete_driver_ranking_value,
    _execute_delete_ranking_metric,
    _execute_get_ranking_policy,
    _execute_list_driver_rank_overrides,
    _execute_list_driver_ranking_values,
    _execute_list_ranking_metrics,
    _execute_seed_default_ranking_metrics,
    _execute_update_ranking_policy,
    _execute_upsert_driver_rank_override,
    _execute_upsert_driver_ranking_value,
    _execute_upsert_ranking_metric,
    _load_db_attendance_summaries,
    acknowledge_legacy_review,
    bulk_upsert_driver_ranking_values,
    compute_live_ranking_snapshots_db,
    delete_driver_rank_override,
    delete_driver_ranking_value,
    delete_ranking_metric,
    get_ranking_policy,
    list_driver_rank_overrides,
    list_driver_ranking_values,
    list_ranking_metrics,
    load_db_attendance_summaries,
    load_rankings_bundle_db,
    seed_default_ranking_metrics,
    update_ranking_policy,
    upsert_driver_rank_override,
    upsert_driver_ranking_value,
    upsert_ranking_metric,
)
from tests.conftest import AttrDict, install_thread_isolated_session_state

REPO_ROOT = Path(__file__).resolve().parent.parent

_MGR_CTX = AuthContext.manager("fleet.manager@example.com")
_UNAUTH_CTX = AuthContext.unauthenticated()
_DRV_CTX = AuthContext.driver(
    passcode_version=1,
    driver_name="Alex",
    driver_pin_verified=True,
    driver_pin_version=1,
)


def _make_driver(
    name: str,
    *,
    shift_type: str = "Morning",
    min_wkly: int = 3,
    max_wkly: int = 5,
    hard_min_wkly: int = 2,
    avail_days: int = 5,
    is_fill_in: bool = False,
) -> DriverProfile:
    return DriverProfile(
        name=name,
        shift_type=shift_type,
        status="Active",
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


def test_ranking_store_has_zero_streamlit_imports_or_run_async_calls() -> None:
    """Enforces pure async layer boundary: zero `streamlit` imports, zero `session_state` access, and zero `run_async` calls."""
    source = (REPO_ROOT / "src" / "ranking_store.py").read_text(encoding="utf-8")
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
    assert "streamlit" not in imported_roots
    assert "session_state" not in attr_names
    assert "run_async" not in ident_names
    assert "run_async" not in attr_names


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("role_label", "ctx"),
    [
        ("none_fails_closed", None),
        ("unauthenticated", _UNAUTH_CTX),
        ("driver", _DRV_CTX),
    ],
)
async def test_ranking_store_denies_non_managers_and_none_context_across_all_apis(
    role_label: str,
    ctx: AuthContext | None,
    async_db_engine: AsyncEngine,
    fake_session_state: AttrDict,
) -> None:
    """Every public and `_execute_*` read/write denies `None`, Unauthenticated, and Driver — even when `st.session_state` holds a Manager session."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    drivers = [_make_driver("Alex")]
    custom_spec = RankingMetricSpec(
        metric_key="safety_score",
        display_name="Safety Score",
        weight=20.0,
        direction=DIRECTION_HIGHER_IS_BETTER,
        normalization_mode=NORM_MODE_PERCENT_0_100,
    )
    policy = RankingPolicyConfig(tier1_reliability_threshold=90.0)

    # Seed valid baseline as Manager so denied calls exercise real persisted rows too
    await get_ranking_policy(auth_context=_MGR_CTX, session_factory=session_factory)
    await upsert_ranking_metric(
        custom_spec, auth_context=_MGR_CTX, session_factory=session_factory
    )
    await upsert_driver_ranking_value(
        "Alex",
        "safety_score",
        92.5,
        auth_context=_MGR_CTX,
        session_factory=session_factory,
    )
    await upsert_driver_rank_override(
        "Alex",
        1,
        "Lead trainer",
        auth_context=_MGR_CTX,
        session_factory=session_factory,
    )

    # Even if st.session_state has a valid Manager session, auth_context=None MUST fail closed
    fake_session_state[SESSION_MANAGER_EMAIL_KEY] = "fleet.manager@example.com"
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
        # Public entrypoints
        with pytest.raises(AuthorizationError):
            await get_ranking_policy(auth_context=ctx, session_factory=session_factory)
        with pytest.raises(AuthorizationError):
            await update_ranking_policy(
                policy, auth_context=ctx, session_factory=session_factory
            )
        with pytest.raises(AuthorizationError):
            await seed_default_ranking_metrics(
                auth_context=ctx, session_factory=session_factory
            )
        with pytest.raises(AuthorizationError):
            await list_ranking_metrics(
                auth_context=ctx, session_factory=session_factory
            )
        with pytest.raises(AuthorizationError):
            await upsert_ranking_metric(
                custom_spec, auth_context=ctx, session_factory=session_factory
            )
        with pytest.raises(AuthorizationError):
            await delete_ranking_metric(
                "safety_score", auth_context=ctx, session_factory=session_factory
            )
        with pytest.raises(AuthorizationError):
            await list_driver_ranking_values(
                auth_context=ctx, session_factory=session_factory
            )
        with pytest.raises(AuthorizationError):
            await upsert_driver_ranking_value(
                "Alex",
                "safety_score",
                50.0,
                auth_context=ctx,
                session_factory=session_factory,
            )
        with pytest.raises(AuthorizationError):
            await bulk_upsert_driver_ranking_values(
                {("Alex", "safety_score"): 50.0},
                auth_context=ctx,
                session_factory=session_factory,
            )
        with pytest.raises(AuthorizationError):
            await delete_driver_ranking_value(
                "Alex",
                "safety_score",
                auth_context=ctx,
                session_factory=session_factory,
            )
        with pytest.raises(AuthorizationError):
            await list_driver_rank_overrides(
                auth_context=ctx, session_factory=session_factory
            )
        with pytest.raises(AuthorizationError):
            await upsert_driver_rank_override(
                "Alex",
                2,
                "Unauthorized pin",
                auth_context=ctx,
                session_factory=session_factory,
            )
        with pytest.raises(AuthorizationError):
            await delete_driver_rank_override(
                "Alex", auth_context=ctx, session_factory=session_factory
            )
        with pytest.raises(AuthorizationError):
            await load_db_attendance_summaries(
                auth_context=ctx, session_factory=session_factory
            )
        with pytest.raises(AuthorizationError):
            await compute_live_ranking_snapshots_db(
                None,
                drivers,
                auth_context=ctx,
                session_factory=session_factory,
            )

        # Low-level `_execute_*` helpers also fail closed
        async with session_factory() as session:
            with pytest.raises(AuthorizationError):
                await _execute_get_ranking_policy(session, auth_context=ctx)
            with pytest.raises(AuthorizationError):
                await _execute_update_ranking_policy(session, policy, auth_context=ctx)
            with pytest.raises(AuthorizationError):
                await _execute_seed_default_ranking_metrics(session, auth_context=ctx)
            with pytest.raises(AuthorizationError):
                await _execute_list_ranking_metrics(session, auth_context=ctx)
            with pytest.raises(AuthorizationError):
                await _execute_upsert_ranking_metric(
                    session, custom_spec, auth_context=ctx
                )
            with pytest.raises(AuthorizationError):
                await _execute_delete_ranking_metric(
                    session, "safety_score", auth_context=ctx
                )
            with pytest.raises(AuthorizationError):
                await _execute_list_driver_ranking_values(session, auth_context=ctx)
            with pytest.raises(AuthorizationError):
                await _execute_upsert_driver_ranking_value(
                    session, "Alex", "safety_score", 10.0, auth_context=ctx
                )
            with pytest.raises(AuthorizationError):
                await _execute_bulk_upsert_driver_ranking_values(
                    session, {("Alex", "safety_score"): 10.0}, auth_context=ctx
                )
            with pytest.raises(AuthorizationError):
                await _execute_delete_driver_ranking_value(
                    session, "Alex", "safety_score", auth_context=ctx
                )
            with pytest.raises(AuthorizationError):
                await _execute_list_driver_rank_overrides(session, auth_context=ctx)
            with pytest.raises(AuthorizationError):
                await _execute_upsert_driver_rank_override(
                    session, "Alex", 2, "Unauthorized", auth_context=ctx
                )
            with pytest.raises(AuthorizationError):
                await _execute_delete_driver_rank_override(
                    session, "Alex", auth_context=ctx
                )
            with pytest.raises(AuthorizationError):
                await _load_db_attendance_summaries(session, auth_context=ctx)


@pytest.mark.asyncio
async def test_policy_seed_default_and_update_crud(
    async_db_engine: AsyncEngine,
) -> None:
    """Verifies singleton `ranking_policy_configs(id=1)` default seeding (`enabled=True`) and update."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    # Read without seeding leaves table empty while returning default config
    unseeded = await get_ranking_policy(
        auth_context=_MGR_CTX, seed_if_missing=False, session_factory=session_factory
    )
    assert unseeded.enabled is True
    assert unseeded.tier1_reliability_threshold == 95.0
    async with session_factory() as check_session:
        assert await check_session.get(RankingPolicyConfigORM, 1) is None

    # Default read seeds singleton row id=1
    seeded = await get_ranking_policy(
        auth_context=_MGR_CTX, session_factory=session_factory
    )
    assert seeded.enabled is True
    assert seeded.lookback_days == 60
    assert seeded.min_scheduled_shifts_for_tier2 == 5
    assert seeded.legacy_review_acknowledged is False

    # Update persists all fields and records manager email as updated_by
    updated_policy = RankingPolicyConfig(
        enabled=False,
        tier1_reliability_threshold=90.0,
        tier2_floor_reliability_pct=65.0,
        tardy_weight=0.25,
        lookback_days=45,
        min_scheduled_shifts_for_tier2=4,
        legacy_review_acknowledged=True,
    )
    saved = await update_ranking_policy(
        updated_policy, auth_context=_MGR_CTX, session_factory=session_factory
    )
    assert saved == updated_policy

    reloaded = await get_ranking_policy(
        auth_context=_MGR_CTX, session_factory=session_factory
    )
    assert reloaded == updated_policy

    async with session_factory() as verify_session:
        row = await verify_session.get(RankingPolicyConfigORM, 1)
        assert row is not None
        assert row.updated_by == "fleet.manager@example.com"


@pytest.mark.asyncio
async def test_metric_definitions_seed_undeletable_builtins_and_custom_cascade_delete(
    async_db_engine: AsyncEngine,
) -> None:
    """Verifies built-in seeding preserves custom weights, rejects deleting built-ins, and cascades custom metric deletes."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    seeded = await list_ranking_metrics(
        auth_context=_MGR_CTX, session_factory=session_factory
    )
    assert [m.metric_key for m in seeded] == [
        "shifts_finished_early",
        BUILTIN_METRIC_ON_TIME,
        "speed_percentage",
        BUILTIN_METRIC_AVAIL_DAYS,
        BUILTIN_METRIC_ATTENDANCE_RELIABILITY,
    ]
    seeded_by_key = {m.metric_key: m for m in seeded}
    assert seeded_by_key["shifts_finished_early"].is_builtin is False
    assert seeded_by_key["shifts_finished_early"].weight == 50.0
    assert seeded_by_key[BUILTIN_METRIC_ON_TIME].is_builtin is True
    assert seeded_by_key[BUILTIN_METRIC_ON_TIME].weight == 30.0
    assert seeded_by_key["speed_percentage"].is_builtin is False
    assert seeded_by_key["speed_percentage"].weight == 20.0
    assert seeded_by_key[BUILTIN_METRIC_AVAIL_DAYS].is_builtin is True
    assert seeded_by_key[BUILTIN_METRIC_AVAIL_DAYS].is_active is False
    assert seeded_by_key[BUILTIN_METRIC_ATTENDANCE_RELIABILITY].is_builtin is True
    assert seeded_by_key[BUILTIN_METRIC_ATTENDANCE_RELIABILITY].is_active is False

    # Customize a built-in metric's weight and attempt to flip is_builtin=False -> is_builtin stays True
    reweighted = await upsert_ranking_metric(
        RankingMetricSpec(
            metric_key=BUILTIN_METRIC_ON_TIME,
            display_name="Punctuality %",
            weight=35.0,
            direction=DIRECTION_HIGHER_IS_BETTER,
            normalization_mode=NORM_MODE_PERCENT_0_100,
            is_builtin=False,
            is_active=True,
            display_order=2,
        ),
        auth_context=_MGR_CTX,
        session_factory=session_factory,
    )
    assert reweighted.is_builtin is True
    assert reweighted.weight == 35.0
    assert reweighted.display_name == "Punctuality %"

    # Re-seeding is idempotent and preserves Manager weight customizations
    reseeded = await seed_default_ranking_metrics(
        auth_context=_MGR_CTX, session_factory=session_factory
    )
    on_time_after = next(m for m in reseeded if m.metric_key == BUILTIN_METRIC_ON_TIME)
    assert on_time_after.weight == 35.0

    # All 3 built-in metrics refuse deletion with ValueError
    for builtin_key in (
        BUILTIN_METRIC_ATTENDANCE_RELIABILITY,
        BUILTIN_METRIC_ON_TIME,
        BUILTIN_METRIC_AVAIL_DAYS,
    ):
        with pytest.raises(ValueError, match="Built-in ranking metric"):
            await delete_ranking_metric(
                builtin_key, auth_context=_MGR_CTX, session_factory=session_factory
            )

    # Create a custom metric, attach driver values, then delete -> cascades driver_ranking_values
    custom = await upsert_ranking_metric(
        RankingMetricSpec(
            metric_key="complaints_count",
            display_name="Complaints (Lower Better)",
            weight=15.0,
            direction=DIRECTION_LOWER_IS_BETTER,
            normalization_mode=NORM_MODE_FLEET_MINMAX,
            is_builtin=True,  # Store forces False for non-built-in keys
            is_active=True,
            display_order=10,
        ),
        auth_context=_MGR_CTX,
        session_factory=session_factory,
    )
    assert custom.is_builtin is False

    await bulk_upsert_driver_ranking_values(
        {
            ("Alex", "complaints_count"): 1.0,
            ("Taylor", "complaints_count"): 0.0,
        },
        auth_context=_MGR_CTX,
        session_factory=session_factory,
    )
    vals_before = await list_driver_ranking_values(
        auth_context=_MGR_CTX,
        metric_key="complaints_count",
        session_factory=session_factory,
    )
    assert len(vals_before) == 2

    deleted = await delete_ranking_metric(
        "complaints_count", auth_context=_MGR_CTX, session_factory=session_factory
    )
    assert deleted is True
    # Deleting non-existent custom metric returns False cleanly
    assert (
        await delete_ranking_metric(
            "complaints_count", auth_context=_MGR_CTX, session_factory=session_factory
        )
        is False
    )

    vals_after = await list_driver_ranking_values(
        auth_context=_MGR_CTX,
        metric_key="complaints_count",
        session_factory=session_factory,
    )
    assert vals_after == {}
    async with session_factory() as verify_session:
        remaining = (
            (await verify_session.execute(select(DriverRankingValueORM)))
            .scalars()
            .all()
        )
        assert remaining == []


@pytest.mark.asyncio
async def test_driver_ranking_values_validation_atomic_bulk_and_case_insensitive_upsert(
    async_db_engine: AsyncEngine,
) -> None:
    """Verifies single/bulk upsert, case-insensitive deduplication, deletion, and NaN/Inf/unknown-metric rejection."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    await upsert_ranking_metric(
        RankingMetricSpec(
            metric_key="customer_rating",
            display_name="Customer Rating",
            weight=20.0,
            direction=DIRECTION_HIGHER_IS_BETTER,
            normalization_mode=NORM_MODE_FLEET_MINMAX,
            display_order=5,
        ),
        auth_context=_MGR_CTX,
        session_factory=session_factory,
    )

    # Single upsert + case-insensitive update avoids duplicate rows
    assert (
        await upsert_driver_ranking_value(
            "Alex",
            "customer_rating",
            4.6,
            auth_context=_MGR_CTX,
            session_factory=session_factory,
        )
        == 4.6
    )
    assert (
        await upsert_driver_ranking_value(
            "alex",
            "customer_rating",
            4.9,
            auth_context=_MGR_CTX,
            session_factory=session_factory,
        )
        == 4.9
    )
    alex_vals = await list_driver_ranking_values(
        auth_context=_MGR_CTX, driver_name="ALEX", session_factory=session_factory
    )
    assert alex_vals == {("Alex", "customer_rating"): 4.9}

    # Reject NaN, +Inf, -Inf, bool, and unknown metric keys
    for bad_val in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError, match="finite"):
            await upsert_driver_ranking_value(
                "Alex",
                "customer_rating",
                bad_val,
                auth_context=_MGR_CTX,
                session_factory=session_factory,
            )
    with pytest.raises(TypeError, match="bool"):
        await upsert_driver_ranking_value(
            "Alex",
            "customer_rating",
            True,  # type: ignore[arg-type]
            auth_context=_MGR_CTX,
            session_factory=session_factory,
        )
    with pytest.raises(ValueError, match="Unknown ranking metric_key"):
        await upsert_driver_ranking_value(
            "Alex",
            "nonexistent_metric",
            5.0,
            auth_context=_MGR_CTX,
            session_factory=session_factory,
        )

    # Invalid bulk batch fails atomically (Taylor's valid entry is NOT persisted)
    with pytest.raises(ValueError, match="Unknown ranking metric_key"):
        await bulk_upsert_driver_ranking_values(
            {
                ("Taylor", "customer_rating"): 4.8,
                ("Jordan", "ghost_metric"): 1.0,
            },
            auth_context=_MGR_CTX,
            session_factory=session_factory,
        )
    assert (
        await list_driver_ranking_values(
            auth_context=_MGR_CTX, driver_name="Taylor", session_factory=session_factory
        )
        == {}
    )

    with pytest.raises(ValueError, match="finite"):
        await bulk_upsert_driver_ranking_values(
            {
                ("Taylor", "customer_rating"): 4.8,
                ("Jordan", "customer_rating"): float("nan"),
            },
            auth_context=_MGR_CTX,
            session_factory=session_factory,
        )
    assert (
        await list_driver_ranking_values(
            auth_context=_MGR_CTX, driver_name="Taylor", session_factory=session_factory
        )
        == {}
    )

    # Valid bulk upsert updates existing case-insensitively and inserts new drivers
    persisted = await bulk_upsert_driver_ranking_values(
        {
            ("ALEX", "customer_rating"): 5.0,
            ("Taylor", "customer_rating"): 4.7,
        },
        auth_context=_MGR_CTX,
        session_factory=session_factory,
    )
    assert persisted == {
        ("Alex", "customer_rating"): 5.0,
        ("Taylor", "customer_rating"): 4.7,
    }

    # Delete a single driver's custom value case-insensitively
    assert (
        await delete_driver_ranking_value(
            "taylor",
            "customer_rating",
            auth_context=_MGR_CTX,
            session_factory=session_factory,
        )
        is True
    )
    assert (
        await delete_driver_ranking_value(
            "taylor",
            "customer_rating",
            auth_context=_MGR_CTX,
            session_factory=session_factory,
        )
        is False
    )
    assert await list_driver_ranking_values(
        auth_context=_MGR_CTX, session_factory=session_factory
    ) == {("Alex", "customer_rating"): 5.0}


@pytest.mark.asyncio
async def test_manual_rank_overrides_case_insensitive_upsert_delete_and_validation(
    async_db_engine: AsyncEngine,
) -> None:
    """Verifies case-insensitive override upsert/delete without collisions and enforces rank>=1 + non-empty reason."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    with pytest.raises(ValueError, match="manual_rank"):
        await upsert_driver_rank_override(
            "Alex",
            0,
            "Invalid zero rank",
            auth_context=_MGR_CTX,
            session_factory=session_factory,
        )
    with pytest.raises(ValueError, match="override_reason"):
        await upsert_driver_rank_override(
            "Alex",
            1,
            "   ",
            auth_context=_MGR_CTX,
            session_factory=session_factory,
        )

    created = await upsert_driver_rank_override(
        "Alex",
        2,
        "Training new hire on morning route",
        auth_context=_MGR_CTX,
        session_factory=session_factory,
    )
    assert created.driver_name == "Alex"
    assert created.manual_rank == 2
    assert created.updated_by == "fleet.manager@example.com"

    # Case-variant upsert updates the exact same row without colliding on uq_driver_rank_overrides_lower_name
    updated = await upsert_driver_rank_override(
        "alex",
        1,
        "Lead senior driver coverage",
        auth_context=_MGR_CTX,
        session_factory=session_factory,
    )
    assert updated.driver_name == "Alex"
    assert updated.manual_rank == 1
    assert updated.override_reason == "Lead senior driver coverage"

    await upsert_driver_rank_override(
        "Taylor",
        3,
        "Medical return accommodation",
        auth_context=_MGR_CTX,
        session_factory=session_factory,
    )

    overrides = await list_driver_rank_overrides(
        auth_context=_MGR_CTX, session_factory=session_factory
    )
    assert [(o.driver_name, o.manual_rank) for o in overrides] == [
        ("Alex", 1),
        ("Taylor", 3),
    ]

    # Case-insensitive delete removes Alex's row cleanly
    assert (
        await delete_driver_rank_override(
            "ALEX", auth_context=_MGR_CTX, session_factory=session_factory
        )
        is True
    )
    assert (
        await delete_driver_rank_override(
            "alex", auth_context=_MGR_CTX, session_factory=session_factory
        )
        is False
    )
    remaining = await list_driver_rank_overrides(
        auth_context=_MGR_CTX, session_factory=session_factory
    )
    assert [o.driver_name for o in remaining] == ["Taylor"]


@pytest.mark.asyncio
async def test_ranking_tables_survive_driver_profile_delete_and_save_persistent_app_state(
    async_db_engine: AsyncEngine,
) -> None:
    """A1 / D-005 durability: `delete(DriverProfileORM)` and `save_persistent_app_state()` never wipe ranking data."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    fleet = [VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2)]
    drivers = [
        _make_driver("Alex", shift_type="Morning", hard_min_wkly=2),
        _make_driver("Taylor", shift_type="Morning", hard_min_wkly=1),
    ]
    sys_params = SystemConstraintParams()
    cycle_dates = CycleDateConfig(week1_start=date(2026, 10, 25))
    solver_cfg = SolverConfig()

    # 1. Seed initial roster and ranking tables
    async with session_factory() as session:
        await save_persistent_app_state(
            fleet=fleet,
            drivers=drivers,
            system_params=sys_params,
            cycle_dates=cycle_dates,
            config=solver_cfg,
            session=session,
            auth_context=_MGR_CTX,
        )
        await _execute_update_ranking_policy(
            session,
            RankingPolicyConfig(tier1_reliability_threshold=90.0),
            auth_context=_MGR_CTX,
        )
        await _execute_seed_default_ranking_metrics(session, auth_context=_MGR_CTX)
        await _execute_upsert_ranking_metric(
            session,
            RankingMetricSpec(
                metric_key="safety_score",
                display_name="Safety Score",
                weight=30.0,
                normalization_mode=NORM_MODE_PERCENT_0_100,
                display_order=10,
            ),
            auth_context=_MGR_CTX,
        )
        await _execute_bulk_upsert_driver_ranking_values(
            session,
            {
                ("Alex", "safety_score"): 97.5,
                ("Taylor", "safety_score"): 88.0,
            },
            auth_context=_MGR_CTX,
        )
        await _execute_upsert_driver_rank_override(
            session,
            "Alex",
            1,
            "Senior trainer pin",
            auth_context=_MGR_CTX,
        )
        await session.commit()

    # 2. Execute direct `delete(DriverProfileORM)` (mirroring history_store.py:189)
    async with session_factory() as wipe_session:
        await wipe_session.execute(delete(DriverProfileORM))
        await wipe_session.commit()

    # 3. Reload roster via full `save_persistent_app_state()` with modified roster
    reloaded_drivers = [
        _make_driver("Alex", shift_type="Morning", hard_min_wkly=2),
        _make_driver("Jordan", shift_type="Morning", hard_min_wkly=2),
    ]
    async with session_factory() as reload_session:
        await save_persistent_app_state(
            fleet=fleet,
            drivers=reloaded_drivers,
            system_params=sys_params,
            cycle_dates=cycle_dates,
            config=solver_cfg,
            session=reload_session,
            auth_context=_MGR_CTX,
        )
        await reload_session.commit()

    # 4. Assert ALL 4 ranking tables survived intact (even for temporarily removed Taylor!)
    policy = await get_ranking_policy(
        auth_context=_MGR_CTX, seed_if_missing=False, session_factory=session_factory
    )
    assert policy.tier1_reliability_threshold == 90.0

    metrics = await list_ranking_metrics(
        auth_context=_MGR_CTX, seed_defaults=False, session_factory=session_factory
    )
    assert "safety_score" in {m.metric_key for m in metrics}

    values = await list_driver_ranking_values(
        auth_context=_MGR_CTX, session_factory=session_factory
    )
    assert values == {
        ("Alex", "safety_score"): 97.5,
        ("Taylor", "safety_score"): 88.0,
    }

    overrides = await list_driver_rank_overrides(
        auth_context=_MGR_CTX, session_factory=session_factory
    )
    assert len(overrides) == 1
    assert overrides[0].driver_name == "Alex"
    assert overrides[0].manual_rank == 1

    async with session_factory() as check_session:
        assert (
            len(
                (await check_session.execute(select(DriverRankOverrideORM)))
                .scalars()
                .all()
            )
            == 1
        )
        assert (
            len(
                (await check_session.execute(select(RankingMetricDefinitionORM)))
                .scalars()
                .all()
            )
            == 6
        )


@pytest.mark.asyncio
async def test_compute_live_ranking_snapshots_db_excused_cutoff_and_thread_isolation(
    async_db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verifies `_bg_loop`-safe DB snapshot computation: D-013d cutoff, excused exclusions, overrides, custom metrics, hook, and zero `st.session_state` access."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    as_of = date(2026, 11, 10)
    week1_start = date(2026, 11, 1)  # Days 0..9 <= as_of; Days 10..13 are FUTURE

    drivers = [
        _make_driver(
            "Alex", shift_type="Morning", min_wkly=4, max_wkly=5, hard_min_wkly=2
        ),
        _make_driver(
            "Taylor", shift_type="Morning", min_wkly=4, max_wkly=5, hard_min_wkly=2
        ),
        _make_driver(
            "Jordan", shift_type="Morning", min_wkly=4, max_wkly=5, hard_min_wkly=2
        ),
        _make_driver(
            "Casey", shift_type="Afternoon", min_wkly=3, max_wkly=5, hard_min_wkly=1
        ),
    ]

    # Seed DB with assignments across past/today + future days, stacked block, archived block,
    # excused vs unexcused call-outs/tardies, custom metric, and manual override.
    async with session_factory() as seed:
        seed.add(VehicleSpecORM(vehicle_id="101", status="Active", shifts_per_day=2))
        seed.add(VehicleSpecORM(vehicle_id="102", status="Active", shifts_per_day=2))
        seed.add(
            CycleDateConfigORM(id=1, week1_start=week1_start, cycle_length_days=14)
        )
        await seed.flush()

        # Alex: 6 completed shifts (days 0..5), 1 EXCUSED call-out (day 1), 1 EXCUSED tardy (day 2)
        # -> effective_scheduled = 5, 0 unexcused penalties -> 100% reliability (Tier 1)
        for d_idx in range(6):
            cal = (week1_start + timedelta(days=d_idx)).isoformat()
            seed.add(
                AssignmentRecordORM(
                    day_idx=d_idx,
                    week_num=1 if d_idx < 7 else 2,
                    day_label=f"Day {d_idx}",
                    calendar_date=cal,
                    vehicle="101",
                    shift="Morning",
                    driver="Alex",
                )
            )
        seed.add(
            CallOutRecordORM(
                week_of=week1_start.isoformat(),
                day_idx=1,
                day_label="Mon 2nd",
                calendar_date=(week1_start + timedelta(days=1)).isoformat(),
                vehicle="101",
                shift="Morning",
                driver="Alex",
                vacated_to_open=True,
                is_excused=True,
                incident_category="excused_pto",
                notes="Approved PTO",
            )
        )
        seed.add(
            TardinessRecordORM(
                week_of=week1_start.isoformat(),
                day_idx=2,
                day_label="Tue 3rd",
                calendar_date=(week1_start + timedelta(days=2)).isoformat(),
                vehicle="101",
                shift="Morning",
                driver="Alex",
                is_excused=True,
                incident_category="excused_tardy",
                notes="Traffic accident",
            )
        )

        # Taylor: 6 completed shifts (days 0..5), 1 UNEXCUSED call-out (day 2), 1 UNEXCUSED tardy (day 3)
        # -> weighted penalties = 1.5 / 6 = 75% reliability (<95% threshold, outside grace) -> Tier 2!
        for d_idx in range(6):
            cal = (week1_start + timedelta(days=d_idx)).isoformat()
            seed.add(
                AssignmentRecordORM(
                    day_idx=d_idx,
                    week_num=1 if d_idx < 7 else 2,
                    day_label=f"Day {d_idx}",
                    calendar_date=cal,
                    vehicle="102",
                    shift="Morning",
                    driver="Taylor",
                )
            )
        seed.add(
            CallOutRecordORM(
                week_of=week1_start.isoformat(),
                day_idx=2,
                day_label="Tue 3rd",
                calendar_date=(week1_start + timedelta(days=2)).isoformat(),
                vehicle="102",
                shift="Morning",
                driver="Taylor",
                vacated_to_open=False,
                is_excused=False,
                incident_category="unexcused_callout",
                notes="No-show",
            )
        )
        seed.add(
            TardinessRecordORM(
                week_of=week1_start.isoformat(),
                day_idx=3,
                day_label="Wed 4th",
                calendar_date=(week1_start + timedelta(days=3)).isoformat(),
                vehicle="102",
                shift="Morning",
                driver="Taylor",
                is_excused=False,
                incident_category="unexcused_tardy",
                notes="20 min late",
            )
        )

        # Jordan (new hire): 2 completed shifts (days 8, 9) + 4 FUTURE shifts (days 10..13) + 1 unexcused call-out on day 8
        # Under D-013d (as_of=Nov 10), future days 10..13 MUST be excluded so effective_scheduled == 2 (< 5 grace) -> Tier 1!
        for d_idx in (8, 9, 10, 11, 12, 13):
            cal = (week1_start + timedelta(days=d_idx)).isoformat()
            seed.add(
                AssignmentRecordORM(
                    day_idx=d_idx,
                    week_num=2,
                    day_label=f"Day {d_idx}",
                    calendar_date=cal,
                    vehicle="101",
                    shift="Morning (Seat 2)",
                    driver="Jordan",
                )
            )
        seed.add(
            CallOutRecordORM(
                week_of=week1_start.isoformat(),
                day_idx=8,
                day_label="Mon 9th",
                calendar_date=(week1_start + timedelta(days=8)).isoformat(),
                vehicle="101",
                shift="Morning (Seat 2)",
                driver="Jordan",
                vacated_to_open=False,
                is_excused=False,
                incident_category="unexcused_callout",
                notes="Missed shift",
            )
        )

        # Primary grid metadata with a grid-only call-out for Casey on day 4 (not in CallOutRecordORM)
        # + archive snapshot with 5 completed shifts for Casey (Oct 18..22) -> total 6 scheduled, 1 grid-only call-out
        seed.add(
            ActiveScheduleMetadataORM(
                id=PRIMARY_ACTIVE_META_ID,
                status="OPTIMAL",
                grid_lookup_serialized={
                    "4|101|Afternoon": _format_called_out_cell("Casey"),
                },
                driver_lookup_serialized={},
            )
        )
        archive_payload = {
            "cycle-oct-18": {
                "cycle_dates": {"week1_start": "2026-10-18", "cycle_length_days": 14},
                "grid_lookup_serialized": {
                    f"{idx}|101|Afternoon": "Casey" for idx in range(5)
                },
            }
        }
        seed.add(
            ActiveScheduleMetadataORM(
                id=ARCHIVE_SNAPSHOTS_META_ID,
                status="ARCHIVED",
                grid_lookup_serialized={PAYLOAD_JSON_KEY: json.dumps(archive_payload)},
                driver_lookup_serialized={},
            )
        )
        # Stacked future block (Nov 15..28) MUST be ignored by D-013d cutoff
        stacked_payload = {
            "blocks": [
                {
                    "cycle_dates": {
                        "week1_start": "2026-11-15",
                        "cycle_length_days": 14,
                    },
                    "grid_lookup_serialized": {
                        f"{idx}|101|Morning": "Jordan" for idx in range(5)
                    },
                }
            ]
        }
        seed.add(
            ActiveScheduleMetadataORM(
                id=STACKED_BLOCKS_META_ID,
                status="STACKED",
                grid_lookup_serialized={PAYLOAD_JSON_KEY: json.dumps(stacked_payload)},
                driver_lookup_serialized={},
            )
        )

        # Seed custom metric and manual override pinning Taylor to Morning #1 (rank only, NOT Tier!)
        await _execute_seed_default_ranking_metrics(seed, auth_context=_MGR_CTX)
        await _execute_upsert_ranking_metric(
            seed,
            RankingMetricSpec(
                metric_key="safety_score",
                display_name="Safety Score",
                weight=25.0,
                normalization_mode=NORM_MODE_PERCENT_0_100,
                display_order=10,
            ),
            auth_context=_MGR_CTX,
        )
        await _execute_bulk_upsert_driver_ranking_values(
            seed,
            {
                ("Alex", "safety_score"): 98.0,
                ("Taylor", "safety_score"): 70.0,
            },
            auth_context=_MGR_CTX,
        )
        await _execute_upsert_driver_rank_override(
            seed,
            "Taylor",
            1,
            "Temporary route lead pin",
            auth_context=_MGR_CTX,
        )
        await seed.commit()

    # Install thread-isolated st.session_state and run compute_live_ranking_snapshots_db
    # from a worker thread to prove zero st.session_state coupling on `_bg_loop`
    thread_state = install_thread_isolated_session_state(
        monkeypatch,
        {"sentinel": "must-never-be-touched"},
        fail_on_foreign_write=True,
    )

    async with session_factory() as read_session:
        snapshots = await compute_live_ranking_snapshots_db(
            read_session,
            drivers,
            auth_context=_MGR_CTX,
            as_of_date=as_of,
        )

    assert thread_state.foreign_reads == []
    assert thread_state.foreign_writes == []

    # Alex: excused call-out excluded from denominator (6 - 1 = 5), excused tardy = 0 penalty -> 100% Tier 1
    alex = snapshots["Alex"]
    assert alex.tier == 1
    assert alex.in_grace_period is False
    assert alex.effective_scheduled_shifts == 5
    assert alex.excused_callouts == 1
    assert alex.excused_tardies == 1
    assert alex.unexcused_callouts == 0
    assert alex.unexcused_tardies == 0
    assert alex.attendance_reliability_pct == 100.0
    assert alex.eff_min_wkly == 4 and alex.eff_max_wkly == 5

    # Taylor: 1 unexcused call-out + 1 unexcused tardy (weight 0.5) / 6 = 75.0% -> Tier 2 scaled bounds
    # Manual override pins Taylor's final_shift_rank == 1 WITHOUT altering Tier 2 bounds (D-013c)
    taylor = snapshots["Taylor"]
    assert taylor.tier == 2
    assert taylor.effective_scheduled_shifts == 6
    assert taylor.attendance_reliability_pct == 75.0
    assert taylor.is_manually_overridden is True
    assert taylor.final_shift_rank == 1
    assert taylor.computed_shift_rank > 1
    assert taylor.hard_min_wkly <= taylor.eff_min_wkly <= taylor.eff_max_wkly < 5

    # Jordan: future days 10..13 and future stacked block excluded -> effective_scheduled == 2 < 5 -> grace Tier 1!
    jordan = snapshots["Jordan"]
    assert jordan.effective_scheduled_shifts == 2
    assert jordan.in_grace_period is True
    assert jordan.tier == 1
    assert jordan.eff_min_wkly == 4 and jordan.eff_max_wkly == 5

    # Casey: 5 archived shifts + 1 primary grid-only call-out = 6 scheduled, 1 unexcused call-out -> 83.33% Tier 2
    casey = snapshots["Casey"]
    assert casey.effective_scheduled_shifts == 6
    assert casey.unexcused_callouts == 1
    assert casey.tier == 2
    assert casey.final_shift_rank == 1  # Only Afternoon driver

    # Optional `attendance_by_driver` override hook bypasses DB attendance aggregation cleanly
    override_summaries = {
        "Taylor": DriverAttendanceSummary(
            driver_name="Taylor",
            total_scheduled_shifts=10,
            unexcused_callouts=0,
        )
    }
    async with session_factory() as hook_session:
        hooked = await compute_live_ranking_snapshots_db(
            hook_session,
            drivers,
            auth_context=_MGR_CTX,
            attendance_by_driver=override_summaries,
        )
    assert hooked["Taylor"].tier == 1
    assert hooked["Taylor"].attendance_reliability_pct == 100.0
    assert hooked["Taylor"].eff_min_wkly == 4 and hooked["Taylor"].eff_max_wkly == 5


@pytest.mark.asyncio
async def test_compute_live_ranking_snapshots_db_read_only_and_foreign_thread_safe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Proves `compute_live_ranking_snapshots_db` is strictly read-only on unseeded DBs and touches zero `st.session_state` on a foreign OS thread (`_bg_loop` parity)."""
    db_file = tmp_path / "bg_ranking.db"
    url = f"sqlite+aiosqlite:///{db_file.as_posix()}"

    setup_engine = create_async_engine(url)
    try:
        async with setup_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    finally:
        await setup_engine.dispose()

    drivers = [
        _make_driver("Alex", shift_type="Morning", avail_days=6),
        _make_driver("Taylor", shift_type="Morning", avail_days=4),
    ]
    thread_state = install_thread_isolated_session_state(
        monkeypatch,
        {"sentinel": "main-thread-only"},
        fail_on_foreign_write=True,
    )

    def _run_on_worker_thread() -> dict[str, int]:
        async def _inner() -> dict[str, int]:
            worker_engine = create_async_engine(url)
            try:
                worker_sf = async_sessionmaker(
                    bind=worker_engine, class_=AsyncSession, expire_on_commit=False
                )
                snaps = await compute_live_ranking_snapshots_db(
                    None,
                    drivers,
                    auth_context=_MGR_CTX,
                    as_of_date=date(2026, 11, 10),
                    session_factory=worker_sf,
                )
                # Confirm unseeded tables remain untouched (strictly read-only)
                async with worker_sf() as verify_db:
                    assert await verify_db.get(RankingPolicyConfigORM, 1) is None
                    assert (
                        await verify_db.execute(select(RankingMetricDefinitionORM))
                    ).scalars().all() == []
                return {name: snap.final_shift_rank for name, snap in snaps.items()}
            finally:
                await worker_engine.dispose()

        return asyncio.run(_inner())

    ranks = await asyncio.to_thread(_run_on_worker_thread)
    assert ranks == {"Alex": 1, "Taylor": 2}
    assert thread_state.foreign_reads == []
    assert thread_state.foreign_writes == []


@pytest.mark.asyncio
async def test_compute_live_ranking_snapshots_db_unwraps_real_archive_snapshots_and_history_records(
    async_db_engine: AsyncEngine,
) -> None:
    """
    Verifies Wave 2 follow-up seam (#20 / `docs/HANDOFF.md`):
    - `_save_archive_snapshot_to_db` stores `ARCHIVE_SNAPSHOTS_META_ID` wrapped under
      `{"snapshots": {record_id: serialized_res}}` (`src/state_persistence.py:1017`).
    - Archived cycles stored only in `HistoricalCycleRecordORM` (without an `id=4` snapshot)
      are also ingested into `compute_live_ranking_snapshots_db`.
    """
    from src.default_data import (
        build_control_panel_baseline_result,
        get_default_fleet,
    )
    from src.history_store import archive_current_schedule
    from src.models import CycleDateConfig, SolverConfig, SystemConstraintParams
    from src.state_persistence import _save_archive_snapshot_to_db

    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    as_of = date(2026, 11, 10)
    fleet = get_default_fleet()[:2]
    drivers = [
        _make_driver("Alex", shift_type="Morning"),
        _make_driver("Taylor", shift_type="Morning"),
    ]
    sys_params = SystemConstraintParams()
    cfg = SolverConfig()

    # Cycle 1 (Oct 11..24): saved via REAL archive_current_schedule + _save_archive_snapshot_to_db
    # (wrapped under {"snapshots": {record_id: ...}} in ARCHIVE_SNAPSHOTS_META_ID)
    cd1 = CycleDateConfig(week1_start=date(2026, 10, 11), cycle_length_days=14)
    res1 = build_control_panel_baseline_result(fleet, drivers, sys_params, cd1, cfg)
    res1.grid_lookup = {
        (idx, fleet[0].vehicle_id, "Morning"): "Alex" for idx in range(5)
    }

    # Cycle 2 (Oct 25..Nov 7): saved ONLY in HistoricalCycleRecordORM (no id=4 snapshot!)
    cd2 = CycleDateConfig(week1_start=date(2026, 10, 25), cycle_length_days=14)
    res2 = build_control_panel_baseline_result(fleet, drivers, sys_params, cd2, cfg)
    res2.grid_lookup = {
        (idx, fleet[1].vehicle_id, "Morning"): "Taylor" for idx in range(6)
    }

    async with session_factory() as seed_sess:
        rec1 = await archive_current_schedule(
            res1,
            cycle_label="Cycle: Oct 11, 2026 – Oct 24, 2026",
            notes="Wrapped snapshot archive",
            session=seed_sess,
            auth_context=_MGR_CTX,
        )
        await _save_archive_snapshot_to_db(
            rec1.record_id,
            res1,
            label=rec1.cycle_label,
            notes=rec1.notes,
            session=seed_sess,
            auth_context=_MGR_CTX,
        )
        # Archive Cycle 2 into HistoricalCycleRecordORM ONLY (deliberately no id=4 snapshot)
        await archive_current_schedule(
            res2,
            cycle_label="Cycle: Oct 25, 2026 – Nov 07, 2026",
            notes="History table only",
            session=seed_sess,
            auth_context=_MGR_CTX,
        )
        # Seed 1 unexcused call-out for Taylor on Oct 26 so Taylor drops to Tier 2 (5/6 = 83.33%)
        seed_sess.add(
            CallOutRecordORM(
                week_of="2026-10-25",
                day_idx=1,
                day_label="Mon 26th",
                calendar_date="2026-10-26",
                vehicle=fleet[1].vehicle_id,
                shift="Morning",
                driver="Taylor",
                vacated_to_open=False,
                is_excused=False,
                incident_category="unexcused_callout",
                notes="Missed archived shift",
            )
        )
        await seed_sess.commit()

    async with session_factory() as read_sess:
        snaps = await compute_live_ranking_snapshots_db(
            read_sess,
            drivers,
            auth_context=_MGR_CTX,
            as_of_date=as_of,
        )

    # Alex's 5 shifts came exclusively from wrapped {"snapshots": {...}} in ARCHIVE_SNAPSHOTS_META_ID
    assert snaps["Alex"].effective_scheduled_shifts == 5
    assert snaps["Alex"].in_grace_period is False
    assert snaps["Alex"].tier == 1
    assert snaps["Alex"].attendance_reliability_pct == 100.0

    # Taylor's 6 shifts came exclusively from HistoricalCycleRecordORM (no id=4 snapshot)
    assert snaps["Taylor"].effective_scheduled_shifts == 6
    assert snaps["Taylor"].unexcused_callouts == 1
    assert snaps["Taylor"].in_grace_period is False
    assert snaps["Taylor"].tier == 2


@pytest.mark.asyncio
async def test_rankings_bundle_single_session_and_atomic_bulk_writes_with_rbac(
    async_db_engine: AsyncEngine,
) -> None:
    """Verifies single-session `load_rankings_bundle_db`, atomic `bulk_upsert_ranking_metrics` & `apply_driver_ranking_value_changes`, and fail-closed RBAC."""
    from contextlib import asynccontextmanager

    from src.ranking_store import (
        apply_driver_ranking_value_changes,
        bulk_upsert_ranking_metrics,
        load_rankings_bundle_db,
    )

    base_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    sessions_opened = 0

    @asynccontextmanager
    async def _counting_sf():
        nonlocal sessions_opened
        sessions_opened += 1
        async with base_factory() as s:
            yield s

    drivers = [_make_driver("Alex"), _make_driver("Taylor")]

    # Fail-closed RBAC for None, Unauthenticated, and Driver across all 3 helpers
    for denied_ctx in (None, _UNAUTH_CTX, AuthContext.driver(passcode_version=1)):
        with pytest.raises(AuthorizationError):
            await load_rankings_bundle_db(
                drivers, auth_context=denied_ctx, session_factory=_counting_sf
            )
        with pytest.raises(AuthorizationError):
            await bulk_upsert_ranking_metrics(
                [RankingMetricSpec("safety", "Safety", weight=10.0)],
                auth_context=denied_ctx,
                session_factory=_counting_sf,
            )
        with pytest.raises(AuthorizationError):
            await apply_driver_ranking_value_changes(
                {("Alex", "safety"): 90.0},
                [],
                auth_context=denied_ctx,
                session_factory=_counting_sf,
            )

    # 1. Single-session bundle read (1 session instead of 5)
    sessions_opened = 0
    (
        policy,
        metrics,
        custom_vals,
        overrides,
        attendance,
        snaps,
    ) = await load_rankings_bundle_db(
        drivers, auth_context=_MGR_CTX, session_factory=_counting_sf
    )
    assert sessions_opened == 1
    assert policy.enabled is True
    assert len(metrics) == 5
    assert custom_vals == {}
    assert overrides == []
    assert isinstance(attendance, dict)
    assert set(snaps.keys()) == {"Alex", "Taylor"}

    # 2. Atomic bulk_upsert_ranking_metrics: invalid 2nd metric rolls back 1st metric!
    sessions_opened = 0
    with pytest.raises(ValueError, match="display_name|metric_key"):
        await bulk_upsert_ranking_metrics(
            [
                RankingMetricSpec("good_metric", "Good Metric", weight=10.0),
                RankingMetricSpec("bad_metric", "x" * 200, weight=5.0),
            ],
            auth_context=_MGR_CTX,
            session_factory=_counting_sf,
        )
    assert sessions_opened == 1
    listed_after_fail = await list_ranking_metrics(
        auth_context=_MGR_CTX, seed_defaults=False, session_factory=base_factory
    )
    assert all(m.metric_key != "good_metric" for m in listed_after_fail)

    # Valid bulk metric upsert succeeds in 1 session
    sessions_opened = 0
    saved_metrics = await bulk_upsert_ranking_metrics(
        [
            RankingMetricSpec("safety_score", "Safety", weight=20.0),
            RankingMetricSpec("quality_score", "Quality", weight=10.0),
        ],
        auth_context=_MGR_CTX,
        session_factory=_counting_sf,
    )
    assert sessions_opened == 1
    assert [m.metric_key for m in saved_metrics] == ["safety_score", "quality_score"]

    # 3. Atomic apply_driver_ranking_value_changes: upserts + deletes in 1 session, rolls back on error
    await apply_driver_ranking_value_changes(
        {("Alex", "safety_score"): 95.0, ("Taylor", "safety_score"): 80.0},
        [],
        auth_context=_MGR_CTX,
        session_factory=_counting_sf,
    )
    sessions_opened = 0
    with pytest.raises(ValueError, match="Unknown ranking metric_key"):
        await apply_driver_ranking_value_changes(
            {("Alex", "nonexistent_key"): 50.0},
            [("Taylor", "safety_score")],
            auth_context=_MGR_CTX,
            session_factory=_counting_sf,
        )
    assert sessions_opened == 1
    vals_after_rollback = await list_driver_ranking_values(
        auth_context=_MGR_CTX, session_factory=base_factory
    )
    assert vals_after_rollback[("Taylor", "safety_score")] == 80.0

    # Valid combined upsert + delete commits in 1 session
    sessions_opened = 0
    persisted = await apply_driver_ranking_value_changes(
        {("Alex", "quality_score"): 88.0},
        [("Taylor", "safety_score")],
        auth_context=_MGR_CTX,
        session_factory=_counting_sf,
    )
    assert sessions_opened == 1
    assert persisted == {("Alex", "quality_score"): 88.0}
    final_vals = await list_driver_ranking_values(
        auth_context=_MGR_CTX, session_factory=base_factory
    )
    assert final_vals == {
        ("Alex", "safety_score"): 95.0,
        ("Alex", "quality_score"): 88.0,
    }


@pytest.mark.asyncio
async def test_seeding_upgrades_untouched_legacy_defaults_and_preserves_custom_weights(
    async_db_engine: AsyncEngine,
) -> None:
    """Untouched legacy 50/25/25 defaults auto-upgrade to 50/30/20, while customized weights are never overwritten and deleted custom metrics stay deleted."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    # 1. Untouched pre-upgrade DB with legacy 50/25/25 built-in weights -> auto-upgrades to 50/30/20
    legacy_default_specs = [
        RankingMetricSpec(
            metric_key=BUILTIN_METRIC_ATTENDANCE_RELIABILITY,
            display_name="Attendance Reliability %",
            weight=50.0,
            direction=DIRECTION_HIGHER_IS_BETTER,
            normalization_mode=NORM_MODE_PERCENT_0_100,
            is_builtin=True,
            is_active=True,
            display_order=1,
        ),
        RankingMetricSpec(
            metric_key=BUILTIN_METRIC_ON_TIME,
            display_name="On-Time Arrival %",
            weight=25.0,
            direction=DIRECTION_HIGHER_IS_BETTER,
            normalization_mode=NORM_MODE_PERCENT_0_100,
            is_builtin=True,
            is_active=True,
            display_order=2,
        ),
        RankingMetricSpec(
            metric_key=BUILTIN_METRIC_AVAIL_DAYS,
            display_name="Available Days / Wk",
            weight=25.0,
            direction=DIRECTION_HIGHER_IS_BETTER,
            normalization_mode=NORM_MODE_FLEET_MINMAX,
            is_builtin=True,
            is_active=True,
            display_order=3,
        ),
    ]
    for spec in legacy_default_specs:
        await upsert_ranking_metric(
            spec, auth_context=_MGR_CTX, session_factory=session_factory
        )

    upgraded = await seed_default_ranking_metrics(
        auth_context=_MGR_CTX, session_factory=session_factory
    )
    up_by_key = {m.metric_key: m for m in upgraded}
    assert set(up_by_key.keys()) == {
        "shifts_finished_early",
        BUILTIN_METRIC_ON_TIME,
        "speed_percentage",
        BUILTIN_METRIC_AVAIL_DAYS,
        BUILTIN_METRIC_ATTENDANCE_RELIABILITY,
    }
    assert up_by_key["shifts_finished_early"].weight == 50.0
    assert up_by_key["shifts_finished_early"].is_active is True
    assert up_by_key[BUILTIN_METRIC_ON_TIME].weight == 30.0
    assert up_by_key[BUILTIN_METRIC_ON_TIME].is_active is True
    assert up_by_key["speed_percentage"].weight == 20.0
    assert up_by_key["speed_percentage"].is_active is True
    assert up_by_key[BUILTIN_METRIC_AVAIL_DAYS].is_active is False
    assert up_by_key[BUILTIN_METRIC_AVAIL_DAYS].weight == 0.0
    assert up_by_key[BUILTIN_METRIC_ATTENDANCE_RELIABILITY].is_active is False
    assert up_by_key[BUILTIN_METRIC_ATTENDANCE_RELIABILITY].weight == 0.0

    # 2. Customized existing DB (manager altered weights) MUST NOT be overwritten, and legacy attendance weight is still excluded at evaluation time
    custom_engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with custom_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        custom_sf = async_sessionmaker(
            bind=custom_engine, class_=AsyncSession, expire_on_commit=False
        )
        custom_specs = [
            RankingMetricSpec(
                metric_key=BUILTIN_METRIC_ATTENDANCE_RELIABILITY,
                display_name="Attendance Reliability %",
                weight=50.0,
                is_builtin=True,
                is_active=True,
                display_order=1,
            ),
            RankingMetricSpec(
                metric_key=BUILTIN_METRIC_ON_TIME,
                display_name="On-Time Arrival %",
                weight=40.0,
                is_builtin=True,
                is_active=True,
                display_order=2,
            ),
            RankingMetricSpec(
                metric_key=BUILTIN_METRIC_AVAIL_DAYS,
                display_name="Available Days / Wk",
                weight=10.0,
                is_builtin=True,
                is_active=True,
                display_order=3,
            ),
        ]
        for spec in custom_specs:
            await upsert_ranking_metric(
                spec, auth_context=_MGR_CTX, session_factory=custom_sf
            )

        after_seed = await seed_default_ranking_metrics(
            auth_context=_MGR_CTX, session_factory=custom_sf
        )
        by_key = {m.metric_key: m for m in after_seed}
        assert set(by_key.keys()) == {
            BUILTIN_METRIC_ATTENDANCE_RELIABILITY,
            BUILTIN_METRIC_ON_TIME,
            BUILTIN_METRIC_AVAIL_DAYS,
        }
        assert by_key[BUILTIN_METRIC_ON_TIME].weight == 40.0
        assert by_key[BUILTIN_METRIC_AVAIL_DAYS].weight == 10.0

        drivers = [
            _make_driver("Alex", shift_type="Morning", avail_days=5),
            _make_driver("Taylor", shift_type="Morning", avail_days=5),
        ]
        snaps = await compute_live_ranking_snapshots_db(
            None,
            drivers,
            auth_context=_MGR_CTX,
            attendance_by_driver={
                "Alex": DriverAttendanceSummary("Alex", total_scheduled_shifts=20),
                "Taylor": DriverAttendanceSummary(
                    "Taylor", total_scheduled_shifts=20, unexcused_callouts=1
                ),  # 95% Tier 1
            },
            session_factory=custom_sf,
        )
        assert snaps["Alex"].performance_score == snaps["Taylor"].performance_score
    finally:
        await custom_engine.dispose()

    # 3. Deleting a seeded default custom metric on a fresh DB is never resurrected
    fresh_engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with fresh_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        fresh_sf = async_sessionmaker(
            bind=fresh_engine, class_=AsyncSession, expire_on_commit=False
        )
        initial = await seed_default_ranking_metrics(
            auth_context=_MGR_CTX, session_factory=fresh_sf
        )
        assert any(m.metric_key == "speed_percentage" for m in initial)
        assert (
            await delete_ranking_metric(
                "speed_percentage", auth_context=_MGR_CTX, session_factory=fresh_sf
            )
            is True
        )
        reseeded = await seed_default_ranking_metrics(
            auth_context=_MGR_CTX, session_factory=fresh_sf
        )
        assert all(m.metric_key != "speed_percentage" for m in reseeded)
    finally:
        await fresh_engine.dispose()


@pytest.mark.asyncio
async def test_read_only_paths_match_post_upgrade_scores_on_untouched_legacy_db_and_respect_custom_direction_or_norm(
    async_db_engine: AsyncEngine,
) -> None:
    """Read-only solves/previews on untouched legacy 50/25/25 DBs match post-upgrade 50/30/20 scores, while customized direction/normalization is preserved."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    legacy_default_specs = [
        RankingMetricSpec(
            metric_key=BUILTIN_METRIC_ATTENDANCE_RELIABILITY,
            display_name="Attendance Reliability %",
            weight=50.0,
            direction=DIRECTION_HIGHER_IS_BETTER,
            normalization_mode=NORM_MODE_PERCENT_0_100,
            is_builtin=True,
            is_active=True,
            display_order=1,
        ),
        RankingMetricSpec(
            metric_key=BUILTIN_METRIC_ON_TIME,
            display_name="On-Time Arrival %",
            weight=25.0,
            direction=DIRECTION_HIGHER_IS_BETTER,
            normalization_mode=NORM_MODE_PERCENT_0_100,
            is_builtin=True,
            is_active=True,
            display_order=2,
        ),
        RankingMetricSpec(
            metric_key=BUILTIN_METRIC_AVAIL_DAYS,
            display_name="Available Days / Wk",
            weight=25.0,
            direction=DIRECTION_HIGHER_IS_BETTER,
            normalization_mode=NORM_MODE_FLEET_MINMAX,
            is_builtin=True,
            is_active=True,
            display_order=3,
        ),
    ]
    for spec in legacy_default_specs:
        await upsert_ranking_metric(
            spec, auth_context=_MGR_CTX, session_factory=session_factory
        )

    drivers = [
        _make_driver("Alice", shift_type="Morning", avail_days=3),
        _make_driver("Bob", shift_type="Morning", avail_days=5),
    ]
    attendance = {
        "Alice": DriverAttendanceSummary("Alice", total_scheduled_shifts=20),
        "Bob": DriverAttendanceSummary(
            "Bob", total_scheduled_shifts=20, unexcused_tardies=2
        ),  # 90% on-time, 95% reliability -> Tier 1
    }

    # 1. Read-only compute_live_ranking_snapshots_db BEFORE opening Rankings tab
    snaps_before_open = await compute_live_ranking_snapshots_db(
        None,
        drivers,
        auth_context=_MGR_CTX,
        attendance_by_driver=attendance,
        session_factory=session_factory,
    )
    assert snaps_before_open["Alice"].final_shift_rank == 1
    assert snaps_before_open["Alice"].performance_score == pytest.approx(100.0)
    assert snaps_before_open["Bob"].final_shift_rank == 2
    assert snaps_before_open["Bob"].performance_score == pytest.approx(90.0)

    # Read-only load_rankings_bundle_db(seed_defaults=False) also uses 50/30/20 in memory without mutating DB
    (
        _pol_ro,
        metrics_ro,
        _vals_ro,
        _ovs_ro,
        _att_ro,
        snaps_ro,
    ) = await load_rankings_bundle_db(
        drivers,
        auth_context=_MGR_CTX,
        seed_defaults=False,
        session_factory=session_factory,
    )
    assert len(metrics_ro) == 5
    metrics_ro_by_key = {m.metric_key: m for m in metrics_ro}
    assert metrics_ro_by_key[BUILTIN_METRIC_AVAIL_DAYS].is_active is False
    assert metrics_ro_by_key[BUILTIN_METRIC_AVAIL_DAYS].weight == 0.0

    # Confirm neither read-only call mutated persisted DB rows
    raw_before = await list_ranking_metrics(
        auth_context=_MGR_CTX, seed_defaults=False, session_factory=session_factory
    )
    assert len(raw_before) == 3

    # 2. Opening Rankings tab (seed_defaults=True) upgrades DB and yields identical snapshots
    _, _, _, _, _, snaps_bundle_after = await load_rankings_bundle_db(
        drivers,
        auth_context=_MGR_CTX,
        seed_defaults=True,
        session_factory=session_factory,
    )
    assert snaps_ro == snaps_bundle_after
    snaps_after_open = await compute_live_ranking_snapshots_db(
        None,
        drivers,
        auth_context=_MGR_CTX,
        attendance_by_driver=attendance,
        session_factory=session_factory,
    )
    assert snaps_before_open == snaps_after_open

    # 3. Legacy 50/25/25 weights with customized direction or normalization_mode MUST NOT be treated as untouched
    for label, avail_dir, avail_norm in (
        ("custom_direction", DIRECTION_LOWER_IS_BETTER, NORM_MODE_FLEET_MINMAX),
        ("custom_norm_mode", DIRECTION_HIGHER_IS_BETTER, NORM_MODE_PERCENT_0_100),
    ):
        custom_engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        try:
            async with custom_engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            custom_sf = async_sessionmaker(
                bind=custom_engine, class_=AsyncSession, expire_on_commit=False
            )
            customized_legacy = [
                legacy_default_specs[0],
                legacy_default_specs[1],
                RankingMetricSpec(
                    metric_key=BUILTIN_METRIC_AVAIL_DAYS,
                    display_name="Available Days / Wk",
                    weight=25.0,
                    direction=avail_dir,
                    normalization_mode=avail_norm,
                    is_builtin=True,
                    is_active=True,
                    display_order=3,
                ),
            ]
            for spec in customized_legacy:
                await upsert_ranking_metric(
                    spec, auth_context=_MGR_CTX, session_factory=custom_sf
                )

            # Read-only path keeps the customized metric instead of substituting 50/30/20
            _, ro_metrics, _, _, _, _ = await load_rankings_bundle_db(
                drivers,
                auth_context=_MGR_CTX,
                seed_defaults=False,
                session_factory=custom_sf,
            )
            assert len(ro_metrics) == 3, label
            ro_avail = next(
                m for m in ro_metrics if m.metric_key == BUILTIN_METRIC_AVAIL_DAYS
            )
            assert ro_avail.direction == avail_dir
            assert ro_avail.normalization_mode == avail_norm
            assert ro_avail.is_active is True
            assert ro_avail.weight == 25.0

            # Seed path also preserves customized direction/normalization_mode
            seeded_custom = await seed_default_ranking_metrics(
                auth_context=_MGR_CTX, session_factory=custom_sf
            )
            assert len(seeded_custom) == 3, label
            seeded_avail = next(
                m for m in seeded_custom if m.metric_key == BUILTIN_METRIC_AVAIL_DAYS
            )
            assert seeded_avail.direction == avail_dir
            assert seeded_avail.normalization_mode == avail_norm
            assert seeded_avail.is_active is True
            assert seeded_avail.weight == 25.0
        finally:
            await custom_engine.dispose()


@pytest.mark.asyncio
async def test_legacy_9f24a9c_loaders_seeds_and_active_roster_golden() -> None:
    """Task 1 golden characterization freezing both DB loaders across unseeded, untouched legacy, and customized DBs."""
    drivers = [
        _make_driver("Alice", shift_type="Morning", avail_days=5),
        _make_driver("Bob", shift_type="Morning", avail_days=4),
        DriverProfile(
            name="InactiveOutlier",
            shift_type="Morning",
            status="Inactive",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            available_weekdays=[0, 1, 2, 3, 4, 5, 6],
            hard_min_wkly=2,
        ),
    ]
    as_of = date(2026, 11, 7)

    # Case A: Fresh unseeded DB — read-only bundle and live loader match identically without mutating DB
    fresh_engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with fresh_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        fresh_sf = async_sessionmaker(
            bind=fresh_engine, class_=AsyncSession, expire_on_commit=False
        )
        (
            pol_ro,
            metrics_ro,
            vals_ro,
            ovs_ro,
            att_ro,
            snaps_bundle_ro,
        ) = await load_rankings_bundle_db(
            drivers,
            auth_context=_MGR_CTX,
            as_of_date=as_of,
            seed_defaults=False,
            session_factory=fresh_sf,
        )
        snaps_live_ro = await compute_live_ranking_snapshots_db(
            None,
            drivers,
            auth_context=_MGR_CTX,
            as_of_date=as_of,
            session_factory=fresh_sf,
        )
        assert pol_ro == RankingPolicyConfig()
        assert [m.metric_key for m in metrics_ro] == [
            "shifts_finished_early",
            BUILTIN_METRIC_ON_TIME,
            "speed_percentage",
            BUILTIN_METRIC_AVAIL_DAYS,
            BUILTIN_METRIC_ATTENDANCE_RELIABILITY,
        ]
        assert vals_ro == {}
        assert ovs_ro == []
        assert att_ro == {}
        assert snaps_bundle_ro == snaps_live_ro
        assert set(snaps_bundle_ro.keys()) == {"Alice", "Bob"}
        assert "InactiveOutlier" not in snaps_bundle_ro
        assert snaps_bundle_ro["Alice"].final_shift_rank == 1
        assert snaps_bundle_ro["Bob"].final_shift_rank == 2
        # Confirm unseeded read-only did not insert policy or metric rows
        async with fresh_sf() as check_db:
            assert await check_db.get(RankingPolicyConfigORM, 1) is None
            assert (
                await check_db.execute(select(RankingMetricDefinitionORM))
            ).scalars().all() == []

        # Case B: Seeded + customized metric values + manual override — both loaders stay identical
        await seed_default_ranking_metrics(
            auth_context=_MGR_CTX, session_factory=fresh_sf
        )
        await bulk_upsert_driver_ranking_values(
            {
                ("Alice", "shifts_finished_early"): 30.0,
                ("Bob", "shifts_finished_early"): 5.0,
                ("Alice", "speed_percentage"): 4.0,
                ("Bob", "speed_percentage"): 1.0,
                ("InactiveOutlier", "speed_percentage"): 50.0,
            },
            auth_context=_MGR_CTX,
            session_factory=fresh_sf,
        )
        await upsert_driver_rank_override(
            "Alice",
            1,
            "Legacy pin parity check",
            auth_context=_MGR_CTX,
            session_factory=fresh_sf,
        )

        _, _, _, _, _, snaps_bundle_seeded = await load_rankings_bundle_db(
            drivers,
            auth_context=_MGR_CTX,
            as_of_date=as_of,
            seed_defaults=True,
            session_factory=fresh_sf,
        )
        snaps_live_seeded = await compute_live_ranking_snapshots_db(
            None,
            drivers,
            auth_context=_MGR_CTX,
            as_of_date=as_of,
            session_factory=fresh_sf,
        )
        assert snaps_bundle_seeded == snaps_live_seeded
        assert {
            k: (s.composite_score, s.computed_shift_rank, s.final_shift_rank)
            for k, s in snaps_live_seeded.items()
        } == {
            "Bob": (97.5, 1, 2),
            "Alice": (65.0, 2, 1),
        }
    finally:
        await fresh_engine.dispose()


@pytest.mark.asyncio
async def test_ranking_store_uses_canonical_format_manager_actor_without_local_copy(
    async_db_engine: AsyncEngine,
) -> None:
    """R04: `ranking_store` imports `src.auth.format_manager_actor` directly and preserves trimming, fallback, and 128-char cap."""
    source = (REPO_ROOT / "src" / "ranking_store.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    defined_funcs = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    auth_imports = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "src.auth"
        for alias in node.names
    }
    assert "_actor_from_ctx" not in defined_funcs
    assert "format_manager_actor" in auth_imports

    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    padded_ctx = AuthContext(role="manager", manager_email="  Ops.Lead@Example.com  ")
    blank_ctx = AuthContext(role="manager", manager_email="   \t  ")
    overlong_email = f"{'r' * 140}@example.com"
    long_ctx = AuthContext.manager(overlong_email)

    # 1. Policy seed records trimmed actor
    await get_ranking_policy(auth_context=padded_ctx, session_factory=session_factory)
    async with session_factory() as db:
        policy_row = await db.get(RankingPolicyConfigORM, 1)
        assert policy_row is not None
        assert policy_row.updated_by == "Ops.Lead@Example.com"

    # 2. Policy update with whitespace-only email falls back to "manager"
    await update_ranking_policy(
        RankingPolicyConfig(lookback_days=45),
        auth_context=blank_ctx,
        session_factory=session_factory,
    )
    async with session_factory() as db:
        policy_row = await db.get(RankingPolicyConfigORM, 1)
        assert policy_row is not None
        assert policy_row.updated_by == "manager"

    # 3. Metric values & overrides cap overlong manager email at 128 chars identically
    await upsert_ranking_metric(
        RankingMetricSpec(
            metric_key="safety_r04",
            display_name="Safety R04",
            weight=20.0,
            direction=DIRECTION_HIGHER_IS_BETTER,
            normalization_mode=NORM_MODE_PERCENT_0_100,
        ),
        auth_context=padded_ctx,
        session_factory=session_factory,
    )
    await upsert_driver_ranking_value(
        "Alex",
        "safety_r04",
        91.0,
        auth_context=long_ctx,
        session_factory=session_factory,
    )
    await bulk_upsert_driver_ranking_values(
        {("Taylor", "safety_r04"): 88.0},
        auth_context=blank_ctx,
        session_factory=session_factory,
    )
    override = await upsert_driver_rank_override(
        "Alex",
        1,
        "Canonical actor test",
        auth_context=long_ctx,
        session_factory=session_factory,
    )

    expected_long = format_manager_actor(long_ctx)
    assert len(expected_long) == 128
    assert override.updated_by == expected_long

    async with session_factory() as db:
        val_rows = (await db.execute(select(DriverRankingValueORM))).scalars().all()
        by_driver = {row.driver_name: row.updated_by for row in val_rows}
        assert by_driver == {
            "Alex": expected_long,
            "Taylor": "manager",
        }
        ov_row = (await db.execute(select(DriverRankOverrideORM))).scalars().first()
        assert ov_row is not None
        assert ov_row.updated_by == expected_long


@pytest.mark.asyncio
async def test_policy_d014_round_trip_all_12_fields_and_preserve_custom_legacy_weights(
    async_db_engine: AsyncEngine,
) -> None:
    """Verifies all 12 D-014 policy fields round-trip cleanly without altering custom legacy metric weights."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    # Seed custom legacy metric weights
    await upsert_ranking_metric(
        RankingMetricSpec(
            metric_key="shifts_finished_early",
            display_name="Shifts Finished Early %",
            weight=60.0,
            direction=DIRECTION_LOWER_IS_BETTER,
            normalization_mode=NORM_MODE_PERCENT_0_100,
        ),
        auth_context=_MGR_CTX,
        session_factory=session_factory,
    )
    await upsert_ranking_metric(
        RankingMetricSpec(
            metric_key=BUILTIN_METRIC_ON_TIME,
            display_name="On-Time Arrival %",
            weight=25.0,
            direction=DIRECTION_HIGHER_IS_BETTER,
            normalization_mode=NORM_MODE_PERCENT_0_100,
            is_builtin=True,
        ),
        auth_context=_MGR_CTX,
        session_factory=session_factory,
    )
    await upsert_ranking_metric(
        RankingMetricSpec(
            metric_key="custom_safety",
            display_name="Custom Safety",
            weight=15.0,
            direction=DIRECTION_HIGHER_IS_BETTER,
            normalization_mode=NORM_MODE_FLEET_MINMAX,
        ),
        auth_context=_MGR_CTX,
        session_factory=session_factory,
    )

    custom_policy = RankingPolicyConfig(
        enabled=True,
        tier1_reliability_threshold=92.5,
        tier2_floor_reliability_pct=68.0,
        tardy_weight=0.75,
        lookback_days=45,
        min_scheduled_shifts_for_tier2=4,
        legacy_review_acknowledged=False,
        use_scorecard_ranking_inputs=False,
        driving_target_minutes=405,
        min_performance_shifts=7,
        morning_shift_start_time=time(5, 30),
        afternoon_shift_start_time=time(15, 0),
        shift_midpoint_cutoff_time=time(11, 45),
        short_shift_display_minutes=345,
        scorecard_drive_weight=Decimal("42.5000"),
        scorecard_on_time_weight=Decimal("27.2500"),
        scorecard_speed_weight=Decimal("18.7500"),
        scorecard_target_weight=Decimal("6.5000"),
        scorecard_incomplete_weight=Decimal("5.0000"),
    )

    saved = await update_ranking_policy(
        custom_policy, auth_context=_MGR_CTX, session_factory=session_factory
    )
    assert saved == custom_policy

    # Reload via fresh session (read-only policy loader + bundle loader)
    reloaded = await get_ranking_policy(
        auth_context=_MGR_CTX,
        seed_if_missing=False,
        session_factory=session_factory,
    )
    assert reloaded == custom_policy

    bundle_policy, bundle_metrics, _, _, _, _ = await load_rankings_bundle_db(
        [_make_driver("Alex")],
        auth_context=_MGR_CTX,
        seed_defaults=False,
        session_factory=session_factory,
    )
    assert bundle_policy == custom_policy
    weights_by_key = {m.metric_key: m.weight for m in bundle_metrics}
    assert weights_by_key == {
        "shifts_finished_early": 60.0,
        BUILTIN_METRIC_ON_TIME: 25.0,
        "custom_safety": 15.0,
    }


@pytest.mark.asyncio
async def test_policy_update_blocks_direct_scorecard_activation_and_preserves_existing(
    async_db_engine: AsyncEngine,
) -> None:
    """Verifies generic `update_ranking_policy` fences `False -> True` activation with zero DB mutation."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    # 1. Empty DB: attempting direct activation fails and leaves table empty
    with pytest.raises(ValueError, match="use_scorecard_ranking_inputs"):
        await update_ranking_policy(
            RankingPolicyConfig(use_scorecard_ranking_inputs=True),
            auth_context=_MGR_CTX,
            session_factory=session_factory,
        )
    async with session_factory() as check_db:
        assert await check_db.get(RankingPolicyConfigORM, 1) is None

    # 2. Existing row with False: attempting False -> True fails and mutates nothing
    base_custom = RankingPolicyConfig(
        lookback_days=30,
        driving_target_minutes=410,
        scorecard_drive_weight=Decimal("44.0000"),
        use_scorecard_ranking_inputs=False,
    )
    await update_ranking_policy(
        base_custom, auth_context=_MGR_CTX, session_factory=session_factory
    )

    with pytest.raises(ValueError, match="use_scorecard_ranking_inputs"):
        await update_ranking_policy(
            replace(
                base_custom,
                use_scorecard_ranking_inputs=True,
                lookback_days=90,
            ),
            auth_context=_MGR_CTX,
            session_factory=session_factory,
        )

    reloaded_after_reject = await get_ranking_policy(
        auth_context=_MGR_CTX, seed_if_missing=False, session_factory=session_factory
    )
    assert reloaded_after_reject == base_custom

    # 3. Pre-activated row (True in DB): unrelated update preserving True succeeds, and True -> False deactivation succeeds
    async with session_factory() as seed_db:
        row = await seed_db.get(RankingPolicyConfigORM, 1)
        assert row is not None
        row.use_scorecard_ranking_inputs = True
        await seed_db.commit()

    active_updated = replace(
        base_custom,
        use_scorecard_ranking_inputs=True,
        lookback_days=45,
        short_shift_display_minutes=330,
    )
    saved_active = await update_ranking_policy(
        active_updated, auth_context=_MGR_CTX, session_factory=session_factory
    )
    assert saved_active == active_updated
    assert (
        await get_ranking_policy(
            auth_context=_MGR_CTX,
            seed_if_missing=False,
            session_factory=session_factory,
        )
        == active_updated
    )

    deactivated = replace(active_updated, use_scorecard_ranking_inputs=False)
    saved_off = await update_ranking_policy(
        deactivated, auth_context=_MGR_CTX, session_factory=session_factory
    )
    assert saved_off == deactivated
    assert (
        await get_ranking_policy(
            auth_context=_MGR_CTX,
            seed_if_missing=False,
            session_factory=session_factory,
        )
        == deactivated
    )


@pytest.mark.asyncio
async def test_acknowledge_legacy_review_preserves_all_d014_fields_and_legacy_weights(
    async_db_engine: AsyncEngine,
) -> None:
    """Verifies `acknowledge_legacy_review` sets only `legacy_review_acknowledged=True`, preserving all D-014 fields & RBAC."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    # Fail-closed RBAC before any SQL/write
    for denied_ctx in (None, _UNAUTH_CTX, _DRV_CTX):
        with pytest.raises(AuthorizationError):
            await acknowledge_legacy_review(
                auth_context=denied_ctx, session_factory=session_factory
            )
        async with session_factory() as db:
            with pytest.raises(AuthorizationError):
                await _execute_acknowledge_legacy_review(db, auth_context=denied_ctx)

    async with session_factory() as check_db:
        assert await check_db.get(RankingPolicyConfigORM, 1) is None

    # Seed customized row (including use_scorecard_ranking_inputs=True) and custom legacy metric
    async with session_factory() as seed_db:
        seed_db.add(
            RankingPolicyConfigORM(
                id=1,
                enabled=True,
                tier1_reliability_threshold=91.0,
                tier2_floor_reliability_pct=66.0,
                tardy_weight=0.4,
                lookback_days=75,
                min_scheduled_shifts_for_tier2=6,
                legacy_review_acknowledged=False,
                use_scorecard_ranking_inputs=True,
                driving_target_minutes=415,
                min_performance_shifts=8,
                morning_shift_start_time=time(5, 45),
                afternoon_shift_start_time=time(15, 15),
                shift_midpoint_cutoff_time=time(12, 15),
                short_shift_display_minutes=350,
                scorecard_drive_weight=Decimal("41.2500"),
                scorecard_on_time_weight=Decimal("28.7500"),
                scorecard_speed_weight=Decimal("15.0000"),
                scorecard_target_weight=Decimal("10.0000"),
                scorecard_incomplete_weight=Decimal("5.0000"),
                updated_by="seed.manager@example.com",
            )
        )
        seed_db.add(
            RankingMetricDefinitionORM(
                metric_key="legacy_custom_metric",
                display_name="Legacy Custom",
                is_builtin=False,
                is_active=True,
                weight=77.5,
                direction=DIRECTION_HIGHER_IS_BETTER,
                normalization_mode=NORM_MODE_PERCENT_0_100,
                display_order=1,
            )
        )
        await seed_db.commit()

    acked = await acknowledge_legacy_review(
        auth_context=_MGR_CTX, session_factory=session_factory
    )
    assert acked.legacy_review_acknowledged is True
    assert acked.use_scorecard_ranking_inputs is True
    assert acked.driving_target_minutes == 415
    assert acked.min_performance_shifts == 8
    assert acked.morning_shift_start_time == time(5, 45)
    assert acked.afternoon_shift_start_time == time(15, 15)
    assert acked.shift_midpoint_cutoff_time == time(12, 15)
    assert acked.short_shift_display_minutes == 350
    assert acked.scorecard_drive_weight == Decimal("41.2500")
    assert acked.scorecard_on_time_weight == Decimal("28.7500")
    assert acked.scorecard_speed_weight == Decimal("15.0000")
    assert acked.scorecard_target_weight == Decimal("10.0000")
    assert acked.scorecard_incomplete_weight == Decimal("5.0000")

    # Fresh session reload confirms durability and untouched legacy metrics
    reloaded = await get_ranking_policy(
        auth_context=_MGR_CTX, seed_if_missing=False, session_factory=session_factory
    )
    assert reloaded == acked
    metrics = await list_ranking_metrics(
        auth_context=_MGR_CTX, seed_defaults=False, session_factory=session_factory
    )
    assert [(m.metric_key, m.weight) for m in metrics] == [
        ("legacy_custom_metric", 77.5)
    ]


@pytest.mark.asyncio
async def test_empty_and_historical_legacy_db_readonly_loads_return_d014_defaults_without_writes(
    async_db_engine: AsyncEngine,
) -> None:
    """Verifies empty and legacy DB read-only loads return D-014 defaults with zero writes and retain legacy weights."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    # 1. Empty DB: read-only loads return full D-014 defaults with zero DB writes
    empty_policy = await get_ranking_policy(
        auth_context=_MGR_CTX, seed_if_missing=False, session_factory=session_factory
    )
    assert empty_policy == RankingPolicyConfig()
    assert empty_policy.use_scorecard_ranking_inputs is False
    assert empty_policy.driving_target_minutes == 390
    assert empty_policy.scorecard_drive_weight == Decimal(50)

    bundle_policy, _, _, _, _, _ = await load_rankings_bundle_db(
        [_make_driver("Alex")],
        auth_context=_MGR_CTX,
        seed_defaults=False,
        session_factory=session_factory,
    )
    assert bundle_policy == RankingPolicyConfig()
    async with session_factory() as check_db:
        assert await check_db.get(RankingPolicyConfigORM, 1) is None

    # 2. Historical DB with custom legacy weights and default D-014 policy row
    async with session_factory() as seed_db:
        seed_db.add(
            RankingPolicyConfigORM(
                id=1,
                lookback_days=90,
                updated_by="legacy.mgr@example.com",
            )
        )
        seed_db.add(
            RankingMetricDefinitionORM(
                metric_key="legacy_hist_metric",
                display_name="Legacy Historical",
                is_builtin=False,
                is_active=True,
                weight=82.0,
                direction=DIRECTION_HIGHER_IS_BETTER,
                normalization_mode=NORM_MODE_PERCENT_0_100,
                display_order=1,
            )
        )
        await seed_db.commit()

    hist_policy, hist_metrics, _, _, _, _ = await load_rankings_bundle_db(
        [_make_driver("Alex")],
        auth_context=_MGR_CTX,
        seed_defaults=False,
        session_factory=session_factory,
    )
    assert hist_policy == RankingPolicyConfig(lookback_days=90)
    assert hist_policy.use_scorecard_ranking_inputs is False
    assert [(m.metric_key, m.weight) for m in hist_metrics] == [
        ("legacy_hist_metric", 82.0)
    ]
