"""Async Manager-only persistence and `_bg_loop`-safe live evaluation for Driver Rankings.

Zero `streamlit` imports and zero `run_async()` calls — safe to execute directly inside
background event loops, headless solvers, and SQLAlchemy 2.0 async transactions (`D-003`,
`D-008`, `D-013`). Every read and write enforces fail-closed Dispatch Manager authorization
via an explicit `auth_context` parameter.
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from datetime import UTC, date, datetime, timedelta
from typing import Any, TypeVar

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth import AuthContext, AuthorizationError, require_manager
from src.database import (
    ARCHIVE_SNAPSHOTS_META_ID,
    PAYLOAD_JSON_KEY,
    PRIMARY_ACTIVE_META_ID,
    STACKED_BLOCKS_META_ID,
    ActiveScheduleMetadataORM,
    AssignmentRecordORM,
    CallOutRecordORM,
    CycleDateConfigORM,
    DriverRankingValueORM,
    DriverRankOverrideORM,
    HistoricalCycleRecordORM,
    RankingMetricDefinitionORM,
    RankingPolicyConfigORM,
    TardinessRecordORM,
    get_db_session,
    init_db,
)
from src.models import (
    DriverProfile,
    _extract_called_out_driver,
    _is_called_out_cell,
    get_hub_today,
    is_synthetic_slot_status,
    normalize_driver_name,
    normalize_raw_shift,
)
from src.ranking_engine import (
    BUILTIN_METRIC_ATTENDANCE_RELIABILITY,
    BUILTIN_METRIC_AVAIL_DAYS,
    BUILTIN_METRIC_KEYS,
    BUILTIN_METRIC_ON_TIME,
    DIRECTION_HIGHER_IS_BETTER,
    NORM_MODE_FLEET_MINMAX,
    NORM_MODE_PERCENT_0_100,
    DriverAttendanceSummary,
    DriverRankingSnapshot,
    DriverRankOverride,
    RankingMetricSpec,
    RankingPolicyConfig,
    evaluate_driver_rankings,
    get_default_builtin_metrics,
    get_default_ranking_metrics,
)
from src.serialization import _parse_start_date_from_cycle_label

logger = logging.getLogger(__name__)

_T = TypeVar("_T")
SessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]

MAX_DRIVER_NAME_LEN: int = 64
MAX_METRIC_KEY_LEN: int = 64
MAX_METRIC_DISPLAY_NAME_LEN: int = 128

__all__ = [
    "SessionFactory",
    "_execute_bulk_upsert_driver_ranking_values",
    "_execute_delete_driver_rank_override",
    "_execute_delete_driver_ranking_value",
    "_execute_delete_ranking_metric",
    "_execute_get_ranking_policy",
    "_execute_list_driver_rank_overrides",
    "_execute_list_driver_ranking_values",
    "_execute_list_ranking_metrics",
    "_execute_seed_default_ranking_metrics",
    "_execute_update_ranking_policy",
    "_execute_upsert_driver_rank_override",
    "_execute_upsert_driver_ranking_value",
    "_execute_upsert_ranking_metric",
    "apply_driver_ranking_value_changes",
    "bulk_upsert_driver_ranking_values",
    "bulk_upsert_ranking_metrics",
    "compute_live_ranking_snapshots_db",
    "delete_driver_rank_override",
    "delete_driver_ranking_value",
    "delete_ranking_metric",
    "get_ranking_policy",
    "list_driver_rank_overrides",
    "list_driver_ranking_values",
    "list_ranking_metrics",
    "load_db_attendance_summaries",
    "load_rankings_bundle_db",
    "seed_default_ranking_metrics",
    "update_ranking_policy",
    "upsert_driver_rank_override",
    "upsert_driver_ranking_value",
    "upsert_ranking_metric",
]


# ==============================================================================
# 1. FAIL-CLOSED RBAC, VALIDATION & SESSION EXECUTION HELPERS
# ==============================================================================


def _require_explicit_manager(auth_context: AuthContext | None) -> AuthContext:
    """Enforces Dispatch Manager RBAC, failing closed when `auth_context is None`."""
    if auth_context is None:
        raise AuthorizationError(
            "Explicit Dispatch Manager auth_context is required for ranking operations."
        )
    return require_manager(auth_context)


def _actor_from_ctx(ctx: AuthContext) -> str:
    actor = (ctx.manager_email or "manager").strip()
    return actor[:128] if actor else "manager"


def _validate_driver_name(driver_name: str) -> str:
    cleaned = normalize_driver_name(str(driver_name or "")).strip()
    if not cleaned:
        raise ValueError("driver_name must be non-empty.")
    if len(cleaned) > MAX_DRIVER_NAME_LEN:
        raise ValueError(
            f"driver_name must be at most {MAX_DRIVER_NAME_LEN} characters."
        )
    return cleaned


def _validate_metric_key(metric_key: str) -> str:
    cleaned = str(metric_key or "").strip()
    if not cleaned:
        raise ValueError("metric_key must be non-empty.")
    if len(cleaned) > MAX_METRIC_KEY_LEN:
        raise ValueError(f"metric_key must be at most {MAX_METRIC_KEY_LEN} characters.")
    return cleaned


def _validate_finite_numeric(value: object, field_name: str) -> float:
    if isinstance(value, bool):
        raise TypeError(f"{field_name} must be a finite number, got bool {value!r}")
    if not isinstance(value, (int, float, str)):
        raise TypeError(f"{field_name} must be a finite number, got {value!r}")
    try:
        coerced = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"{field_name} must be a finite number, got {value!r}"
        ) from exc
    if not math.isfinite(coerced):
        raise ValueError(f"{field_name} must be finite, got {value!r}")
    return coerced


async def _run_read(
    fn: Callable[[AsyncSession], Awaitable[_T]],
    *,
    session: AsyncSession | None = None,
    session_factory: SessionFactory | None = None,
) -> _T:
    if session is not None:
        return await fn(session)
    if session_factory is not None:
        async with session_factory() as db:
            return await fn(db)
    await init_db()
    async with get_db_session() as db:
        return await fn(db)


async def _run_write(
    fn: Callable[[AsyncSession], Awaitable[_T]],
    *,
    session: AsyncSession | None = None,
    session_factory: SessionFactory | None = None,
) -> _T:
    if session is not None:
        result = await fn(session)
        await session.flush()
        return result
    if session_factory is not None:
        async with session_factory() as db:
            result = await fn(db)
            await db.commit()
            return result
    await init_db()
    async with get_db_session() as db:
        result = await fn(db)
        await db.commit()
        return result


# ==============================================================================
# 2. ORM <-> DOMAIN CONVERTERS
# ==============================================================================


def _policy_from_orm(row: RankingPolicyConfigORM) -> RankingPolicyConfig:
    return RankingPolicyConfig(
        enabled=bool(row.enabled),
        tier1_reliability_threshold=float(row.tier1_reliability_threshold),
        tier2_floor_reliability_pct=float(row.tier2_floor_reliability_pct),
        tardy_weight=float(row.tardy_weight),
        lookback_days=int(row.lookback_days),
        min_scheduled_shifts_for_tier2=int(row.min_scheduled_shifts_for_tier2),
        legacy_review_acknowledged=bool(row.legacy_review_acknowledged),
    )


def _metric_from_orm(row: RankingMetricDefinitionORM) -> RankingMetricSpec:
    return RankingMetricSpec(
        metric_key=row.metric_key,
        display_name=row.display_name,
        weight=float(row.weight),
        direction=row.direction,
        normalization_mode=row.normalization_mode,
        is_builtin=bool(row.is_builtin),
        is_active=bool(row.is_active),
        display_order=int(row.display_order),
    )


def _override_from_orm(row: DriverRankOverrideORM) -> DriverRankOverride:
    return DriverRankOverride(
        driver_name=row.driver_name,
        manual_rank=int(row.manual_rank),
        override_reason=row.override_reason,
        updated_by=row.updated_by,
    )


# ==============================================================================
# 3. RANKING POLICY CONFIG CRUD (`ranking_policy_configs`, singleton `id=1`)
# ==============================================================================


async def _execute_get_ranking_policy(
    session: AsyncSession,
    *,
    auth_context: AuthContext | None = None,
    seed_if_missing: bool = True,
) -> RankingPolicyConfig:
    """Reads singleton `ranking_policy_configs(id=1)`, seeding default (`enabled=True`) if absent."""
    ctx = _require_explicit_manager(auth_context)
    row = await session.get(RankingPolicyConfigORM, 1)
    if row is not None:
        return _policy_from_orm(row)
    if not seed_if_missing:
        return RankingPolicyConfig()

    default_policy = RankingPolicyConfig()
    now_utc = datetime.now(UTC)
    new_row = RankingPolicyConfigORM(
        id=1,
        enabled=default_policy.enabled,
        tier1_reliability_threshold=default_policy.tier1_reliability_threshold,
        tier2_floor_reliability_pct=default_policy.tier2_floor_reliability_pct,
        tardy_weight=default_policy.tardy_weight,
        lookback_days=default_policy.lookback_days,
        min_scheduled_shifts_for_tier2=default_policy.min_scheduled_shifts_for_tier2,
        legacy_review_acknowledged=default_policy.legacy_review_acknowledged,
        updated_by=_actor_from_ctx(ctx),
        updated_at=now_utc,
    )
    try:
        async with session.begin_nested():
            session.add(new_row)
            await session.flush()
    except IntegrityError:
        raced = await session.get(RankingPolicyConfigORM, 1)
        if raced is None:
            raise
        return _policy_from_orm(raced)
    return _policy_from_orm(new_row)


async def get_ranking_policy(
    *,
    auth_context: AuthContext | None = None,
    seed_if_missing: bool = True,
    session: AsyncSession | None = None,
    session_factory: SessionFactory | None = None,
) -> RankingPolicyConfig:
    """Returns the Manager-only ranking policy config (auto-seeding `id=1` by default)."""
    ctx = _require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> RankingPolicyConfig:
        return await _execute_get_ranking_policy(
            db, auth_context=ctx, seed_if_missing=seed_if_missing
        )

    if seed_if_missing:
        return await _run_write(_op, session=session, session_factory=session_factory)
    return await _run_read(_op, session=session, session_factory=session_factory)


async def _execute_update_ranking_policy(
    session: AsyncSession,
    policy: RankingPolicyConfig,
    *,
    auth_context: AuthContext | None = None,
) -> RankingPolicyConfig:
    """Row-locks and upserts singleton `ranking_policy_configs(id=1)`."""
    ctx = _require_explicit_manager(auth_context)
    validated = RankingPolicyConfig(
        enabled=policy.enabled,
        tier1_reliability_threshold=policy.tier1_reliability_threshold,
        tier2_floor_reliability_pct=policy.tier2_floor_reliability_pct,
        tardy_weight=policy.tardy_weight,
        lookback_days=policy.lookback_days,
        min_scheduled_shifts_for_tier2=policy.min_scheduled_shifts_for_tier2,
        legacy_review_acknowledged=policy.legacy_review_acknowledged,
    )
    actor = _actor_from_ctx(ctx)
    now_utc = datetime.now(UTC)

    stmt = (
        select(RankingPolicyConfigORM)
        .where(RankingPolicyConfigORM.id == 1)
        .with_for_update()
    )
    existing = (await session.execute(stmt)).scalars().first()
    if existing is not None:
        existing.enabled = validated.enabled
        existing.tier1_reliability_threshold = validated.tier1_reliability_threshold
        existing.tier2_floor_reliability_pct = validated.tier2_floor_reliability_pct
        existing.tardy_weight = validated.tardy_weight
        existing.lookback_days = validated.lookback_days
        existing.min_scheduled_shifts_for_tier2 = (
            validated.min_scheduled_shifts_for_tier2
        )
        existing.legacy_review_acknowledged = validated.legacy_review_acknowledged
        existing.updated_by = actor
        existing.updated_at = now_utc
        row = existing
    else:
        row = RankingPolicyConfigORM(
            id=1,
            enabled=validated.enabled,
            tier1_reliability_threshold=validated.tier1_reliability_threshold,
            tier2_floor_reliability_pct=validated.tier2_floor_reliability_pct,
            tardy_weight=validated.tardy_weight,
            lookback_days=validated.lookback_days,
            min_scheduled_shifts_for_tier2=validated.min_scheduled_shifts_for_tier2,
            legacy_review_acknowledged=validated.legacy_review_acknowledged,
            updated_by=actor,
            updated_at=now_utc,
        )
        try:
            async with session.begin_nested():
                session.add(row)
                await session.flush()
        except IntegrityError:
            raced = (await session.execute(stmt)).scalars().first()
            if raced is None:
                raise
            raced.enabled = validated.enabled
            raced.tier1_reliability_threshold = validated.tier1_reliability_threshold
            raced.tier2_floor_reliability_pct = validated.tier2_floor_reliability_pct
            raced.tardy_weight = validated.tardy_weight
            raced.lookback_days = validated.lookback_days
            raced.min_scheduled_shifts_for_tier2 = (
                validated.min_scheduled_shifts_for_tier2
            )
            raced.legacy_review_acknowledged = validated.legacy_review_acknowledged
            raced.updated_by = actor
            raced.updated_at = now_utc
            row = raced

    await session.flush()
    return _policy_from_orm(row)


async def update_ranking_policy(
    policy: RankingPolicyConfig,
    *,
    auth_context: AuthContext | None = None,
    session: AsyncSession | None = None,
    session_factory: SessionFactory | None = None,
) -> RankingPolicyConfig:
    """Persists an updated Manager-only ranking policy configuration."""
    ctx = _require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> RankingPolicyConfig:
        return await _execute_update_ranking_policy(db, policy, auth_context=ctx)

    return await _run_write(_op, session=session, session_factory=session_factory)


# ==============================================================================
# 4. METRIC DEFINITIONS CRUD (`ranking_metric_definitions`)
# ==============================================================================


def _is_untouched_legacy_default_metrics(
    existing_by_key: Mapping[str, RankingMetricDefinitionORM | RankingMetricSpec],
) -> bool:
    """Returns True iff `ranking_metric_definitions` holds only the untouched pre-hierarchical 50/25/25 defaults."""
    if set(existing_by_key.keys()) != BUILTIN_METRIC_KEYS:
        return False
    att = existing_by_key[BUILTIN_METRIC_ATTENDANCE_RELIABILITY]
    ot = existing_by_key[BUILTIN_METRIC_ON_TIME]
    avail = existing_by_key[BUILTIN_METRIC_AVAIL_DAYS]
    return (
        bool(att.is_active)
        and math.isclose(float(att.weight), 50.0, abs_tol=1e-9)
        and att.direction == DIRECTION_HIGHER_IS_BETTER
        and att.normalization_mode == NORM_MODE_PERCENT_0_100
        and bool(ot.is_active)
        and math.isclose(float(ot.weight), 25.0, abs_tol=1e-9)
        and ot.direction == DIRECTION_HIGHER_IS_BETTER
        and ot.normalization_mode == NORM_MODE_PERCENT_0_100
        and bool(avail.is_active)
        and math.isclose(float(avail.weight), 25.0, abs_tol=1e-9)
        and avail.direction == DIRECTION_HIGHER_IS_BETTER
        and avail.normalization_mode == NORM_MODE_FLEET_MINMAX
    )


def _resolve_read_only_metrics(
    metrics: list[RankingMetricSpec],
) -> list[RankingMetricSpec]:
    """Substitutes default 50/30/20 metrics in memory for unseeded or untouched legacy 50/25/25 DBs."""
    if not metrics or _is_untouched_legacy_default_metrics(
        {m.metric_key: m for m in metrics}
    ):
        return get_default_ranking_metrics()
    return metrics


async def _execute_seed_default_ranking_metrics(
    session: AsyncSession,
    *,
    auth_context: AuthContext | None = None,
) -> list[RankingMetricSpec]:
    """Idempotently seeds default 50/30/20 ranking metrics while preserving manager customizations.

    - Fresh/empty table: seeds the default 50/30/20 hierarchical configuration (3 built-ins
      plus editable defaults `shifts_finished_early` and `speed_percentage`).
    - Untouched legacy 50/25/25 defaults: upgrades those 3 rows in-place and adds the 2 default
      performance metrics so existing deployments transition cleanly to 50/30/20.
    - Customized table: ensures only missing protected built-in keys exist, never overwriting
      manager-edited weights or resurrecting deleted custom metrics.
    """
    _require_explicit_manager(auth_context)
    existing_rows = (
        (
            await session.execute(
                select(RankingMetricDefinitionORM)
                .order_by(RankingMetricDefinitionORM.metric_key)
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    existing_by_key = {r.metric_key: r for r in existing_rows}
    now_utc = datetime.now(UTC)

    if _is_untouched_legacy_default_metrics(existing_by_key):
        for spec in get_default_ranking_metrics():
            existing_row = existing_by_key.get(spec.metric_key)
            if existing_row is not None:
                existing_row.display_name = spec.display_name
                existing_row.is_builtin = bool(spec.is_builtin)
                existing_row.is_active = spec.is_active
                existing_row.weight = spec.weight
                existing_row.direction = spec.direction
                existing_row.normalization_mode = spec.normalization_mode
                existing_row.display_order = spec.display_order
                existing_row.updated_at = now_utc
            else:
                new_row = RankingMetricDefinitionORM(
                    metric_key=spec.metric_key,
                    display_name=spec.display_name,
                    is_builtin=bool(spec.is_builtin),
                    is_active=spec.is_active,
                    weight=spec.weight,
                    direction=spec.direction,
                    normalization_mode=spec.normalization_mode,
                    display_order=spec.display_order,
                    created_at=now_utc,
                    updated_at=now_utc,
                )
                try:
                    async with session.begin_nested():
                        session.add(new_row)
                        await session.flush()
                except IntegrityError:
                    continue
        await session.flush()
    else:
        seed_specs = (
            get_default_ranking_metrics()
            if not existing_by_key
            else get_default_builtin_metrics()
        )
        for spec in seed_specs:
            if spec.metric_key in existing_by_key:
                continue
            row = RankingMetricDefinitionORM(
                metric_key=spec.metric_key,
                display_name=spec.display_name,
                is_builtin=bool(spec.is_builtin),
                is_active=spec.is_active,
                weight=spec.weight,
                direction=spec.direction,
                normalization_mode=spec.normalization_mode,
                display_order=spec.display_order,
                created_at=now_utc,
                updated_at=now_utc,
            )
            try:
                async with session.begin_nested():
                    session.add(row)
                    await session.flush()
            except IntegrityError:
                # Another concurrent caller inserted the same key first
                continue

    stmt = select(RankingMetricDefinitionORM).order_by(
        RankingMetricDefinitionORM.display_order,
        RankingMetricDefinitionORM.metric_key,
    )
    rows = (await session.execute(stmt)).scalars().all()
    return [_metric_from_orm(r) for r in rows]


async def seed_default_ranking_metrics(
    *,
    auth_context: AuthContext | None = None,
    session: AsyncSession | None = None,
    session_factory: SessionFactory | None = None,
) -> list[RankingMetricSpec]:
    """Idempotently seeds built-in ranking metrics and returns all definitions ordered."""
    ctx = _require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> list[RankingMetricSpec]:
        return await _execute_seed_default_ranking_metrics(db, auth_context=ctx)

    return await _run_write(_op, session=session, session_factory=session_factory)


async def _execute_list_ranking_metrics(
    session: AsyncSession,
    *,
    auth_context: AuthContext | None = None,
    seed_defaults: bool = True,
    active_only: bool = False,
) -> list[RankingMetricSpec]:
    """Lists ranking metric definitions ordered by `(display_order, metric_key)`."""
    ctx = _require_explicit_manager(auth_context)
    if seed_defaults:
        await _execute_seed_default_ranking_metrics(session, auth_context=ctx)

    stmt = select(RankingMetricDefinitionORM)
    if active_only:
        stmt = stmt.where(RankingMetricDefinitionORM.is_active.is_(True))
    stmt = stmt.order_by(
        RankingMetricDefinitionORM.display_order,
        RankingMetricDefinitionORM.metric_key,
    )
    rows = (await session.execute(stmt)).scalars().all()
    return [_metric_from_orm(r) for r in rows]


async def list_ranking_metrics(
    *,
    auth_context: AuthContext | None = None,
    seed_defaults: bool = True,
    active_only: bool = False,
    session: AsyncSession | None = None,
    session_factory: SessionFactory | None = None,
) -> list[RankingMetricSpec]:
    """Lists all (or active-only) ranking metric definitions, seeding built-ins by default."""
    ctx = _require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> list[RankingMetricSpec]:
        return await _execute_list_ranking_metrics(
            db,
            auth_context=ctx,
            seed_defaults=seed_defaults,
            active_only=active_only,
        )

    if seed_defaults:
        return await _run_write(_op, session=session, session_factory=session_factory)
    return await _run_read(_op, session=session, session_factory=session_factory)


async def _execute_upsert_ranking_metric(
    session: AsyncSession,
    spec: RankingMetricSpec,
    *,
    auth_context: AuthContext | None = None,
) -> RankingMetricSpec:
    """Creates or updates a ranking metric definition, protecting `is_builtin` integrity."""
    _require_explicit_manager(auth_context)
    validated = RankingMetricSpec(
        metric_key=_validate_metric_key(spec.metric_key),
        display_name=spec.display_name,
        weight=spec.weight,
        direction=spec.direction,
        normalization_mode=spec.normalization_mode,
        is_builtin=spec.is_builtin,
        is_active=spec.is_active,
        display_order=spec.display_order,
    )
    if len(validated.display_name) > MAX_METRIC_DISPLAY_NAME_LEN:
        raise ValueError(
            f"display_name must be at most {MAX_METRIC_DISPLAY_NAME_LEN} characters."
        )

    stmt = (
        select(RankingMetricDefinitionORM)
        .where(RankingMetricDefinitionORM.metric_key == validated.metric_key)
        .with_for_update()
    )
    existing = (await session.execute(stmt)).scalars().first()
    now_utc = datetime.now(UTC)

    effective_is_builtin = (
        True
        if validated.metric_key in BUILTIN_METRIC_KEYS
        else (bool(existing.is_builtin) if existing is not None else False)
    )

    if existing is not None:
        existing.display_name = validated.display_name
        existing.is_builtin = effective_is_builtin
        existing.is_active = validated.is_active
        existing.weight = validated.weight
        existing.direction = validated.direction
        existing.normalization_mode = validated.normalization_mode
        existing.display_order = validated.display_order
        existing.updated_at = now_utc
        row = existing
    else:
        row = RankingMetricDefinitionORM(
            metric_key=validated.metric_key,
            display_name=validated.display_name,
            is_builtin=effective_is_builtin,
            is_active=validated.is_active,
            weight=validated.weight,
            direction=validated.direction,
            normalization_mode=validated.normalization_mode,
            display_order=validated.display_order,
            created_at=now_utc,
            updated_at=now_utc,
        )
        session.add(row)

    await session.flush()
    return _metric_from_orm(row)


async def upsert_ranking_metric(
    spec: RankingMetricSpec,
    *,
    auth_context: AuthContext | None = None,
    session: AsyncSession | None = None,
    session_factory: SessionFactory | None = None,
) -> RankingMetricSpec:
    """Creates or updates a built-in or custom ranking metric definition."""
    ctx = _require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> RankingMetricSpec:
        return await _execute_upsert_ranking_metric(db, spec, auth_context=ctx)

    return await _run_write(_op, session=session, session_factory=session_factory)


async def bulk_upsert_ranking_metrics(
    specs: Sequence[RankingMetricSpec],
    *,
    auth_context: AuthContext | None = None,
    session: AsyncSession | None = None,
    session_factory: SessionFactory | None = None,
) -> list[RankingMetricSpec]:
    """Atomically upserts multiple ranking metric definitions inside one transaction."""
    ctx = _require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> list[RankingMetricSpec]:
        saved: list[RankingMetricSpec] = []
        for spec in specs:
            saved.append(
                await _execute_upsert_ranking_metric(db, spec, auth_context=ctx)
            )
        return saved

    return await _run_write(_op, session=session, session_factory=session_factory)


async def _execute_delete_ranking_metric(
    session: AsyncSession,
    metric_key: str,
    *,
    auth_context: AuthContext | None = None,
) -> bool:
    """Deletes a custom metric definition (cascading `driver_ranking_values`); rejects built-ins."""
    _require_explicit_manager(auth_context)
    clean_key = _validate_metric_key(metric_key)
    if clean_key in BUILTIN_METRIC_KEYS:
        raise ValueError(f"Built-in ranking metric {clean_key!r} cannot be deleted.")

    stmt = (
        select(RankingMetricDefinitionORM)
        .where(RankingMetricDefinitionORM.metric_key == clean_key)
        .with_for_update()
    )
    existing = (await session.execute(stmt)).scalars().first()
    if existing is None:
        return False
    if existing.is_builtin:
        raise ValueError(f"Built-in ranking metric {clean_key!r} cannot be deleted.")

    await session.execute(
        delete(RankingMetricDefinitionORM).where(
            RankingMetricDefinitionORM.metric_key == clean_key
        )
    )
    await session.flush()
    return True


async def delete_ranking_metric(
    metric_key: str,
    *,
    auth_context: AuthContext | None = None,
    session: AsyncSession | None = None,
    session_factory: SessionFactory | None = None,
) -> bool:
    """Deletes a custom ranking metric (cascading its stored driver values); rejects built-ins."""
    ctx = _require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> bool:
        return await _execute_delete_ranking_metric(db, metric_key, auth_context=ctx)

    return await _run_write(_op, session=session, session_factory=session_factory)


# ==============================================================================
# 5. DRIVER RANKING VALUES CRUD (`driver_ranking_values`)
# ==============================================================================


async def _execute_list_driver_ranking_values(
    session: AsyncSession,
    *,
    auth_context: AuthContext | None = None,
    driver_name: str | None = None,
    metric_key: str | None = None,
) -> dict[tuple[str, str], float]:
    """Lists custom driver ranking values keyed by `(driver_name, metric_key)`."""
    _require_explicit_manager(auth_context)
    stmt = select(DriverRankingValueORM)
    if driver_name is not None:
        clean_drv = _validate_driver_name(driver_name)
        stmt = stmt.where(
            func.lower(DriverRankingValueORM.driver_name) == clean_drv.lower()
        )
    if metric_key is not None:
        clean_key = _validate_metric_key(metric_key)
        stmt = stmt.where(DriverRankingValueORM.metric_key == clean_key)
    stmt = stmt.order_by(
        DriverRankingValueORM.driver_name,
        DriverRankingValueORM.metric_key,
    )
    rows = (await session.execute(stmt)).scalars().all()
    return {(r.driver_name, r.metric_key): float(r.numeric_value) for r in rows}


async def list_driver_ranking_values(
    *,
    auth_context: AuthContext | None = None,
    driver_name: str | None = None,
    metric_key: str | None = None,
    session: AsyncSession | None = None,
    session_factory: SessionFactory | None = None,
) -> dict[tuple[str, str], float]:
    """Lists persisted driver ranking values, optionally filtered by driver and/or metric."""
    ctx = _require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> dict[tuple[str, str], float]:
        return await _execute_list_driver_ranking_values(
            db,
            auth_context=ctx,
            driver_name=driver_name,
            metric_key=metric_key,
        )

    return await _run_read(_op, session=session, session_factory=session_factory)


async def _execute_upsert_driver_ranking_value(
    session: AsyncSession,
    driver_name: str,
    metric_key: str,
    numeric_value: float,
    *,
    auth_context: AuthContext | None = None,
) -> float:
    """Upserts one custom driver metric value, rejecting NaN/Inf and unknown metric keys."""
    ctx = _require_explicit_manager(auth_context)
    clean_drv = _validate_driver_name(driver_name)
    clean_key = _validate_metric_key(metric_key)
    clean_val = _validate_finite_numeric(numeric_value, f"{clean_key}[{clean_drv}]")

    metric_row = await session.get(RankingMetricDefinitionORM, clean_key)
    if metric_row is None:
        raise ValueError(f"Unknown ranking metric_key: {clean_key!r}")

    actor = _actor_from_ctx(ctx)
    now_utc = datetime.now(UTC)

    stmt = (
        select(DriverRankingValueORM)
        .where(
            func.lower(DriverRankingValueORM.driver_name) == clean_drv.lower(),
            DriverRankingValueORM.metric_key == clean_key,
        )
        .with_for_update()
    )
    existing = (await session.execute(stmt)).scalars().first()
    if existing is not None:
        existing.numeric_value = clean_val
        existing.updated_by = actor
        existing.updated_at = now_utc
    else:
        session.add(
            DriverRankingValueORM(
                driver_name=clean_drv,
                metric_key=clean_key,
                numeric_value=clean_val,
                updated_by=actor,
                updated_at=now_utc,
            )
        )

    await session.flush()
    return clean_val


async def upsert_driver_ranking_value(
    driver_name: str,
    metric_key: str,
    numeric_value: float,
    *,
    auth_context: AuthContext | None = None,
    session: AsyncSession | None = None,
    session_factory: SessionFactory | None = None,
) -> float:
    """Upserts a single driver's numeric value for a defined ranking metric."""
    ctx = _require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> float:
        return await _execute_upsert_driver_ranking_value(
            db,
            driver_name,
            metric_key,
            numeric_value,
            auth_context=ctx,
        )

    return await _run_write(_op, session=session, session_factory=session_factory)


async def _execute_bulk_upsert_driver_ranking_values(
    session: AsyncSession,
    values: Mapping[tuple[str, str], float],
    *,
    auth_context: AuthContext | None = None,
) -> dict[tuple[str, str], float]:
    """Atomically validates and bulk-upserts `(driver_name, metric_key) -> float` values."""
    ctx = _require_explicit_manager(auth_context)
    if not values:
        return {}

    # Validate every entry BEFORE writing any row so invalid batches fail atomically
    deduped: dict[tuple[str, str], tuple[str, str, float]] = {}
    referenced_keys: set[str] = set()
    for (raw_drv, raw_metric), raw_val in values.items():
        clean_drv = _validate_driver_name(raw_drv)
        clean_key = _validate_metric_key(raw_metric)
        clean_val = _validate_finite_numeric(raw_val, f"{clean_key}[{clean_drv}]")
        deduped[(clean_drv.lower(), clean_key)] = (clean_drv, clean_key, clean_val)
        referenced_keys.add(clean_key)

    known_keys = set(
        (
            await session.execute(
                select(RankingMetricDefinitionORM.metric_key).where(
                    RankingMetricDefinitionORM.metric_key.in_(referenced_keys)
                )
            )
        )
        .scalars()
        .all()
    )
    unknown_keys = sorted(referenced_keys - known_keys)
    if unknown_keys:
        raise ValueError(f"Unknown ranking metric_key(s): {', '.join(unknown_keys)}")

    actor = _actor_from_ctx(ctx)
    now_utc = datetime.now(UTC)

    existing_rows = (
        (
            await session.execute(
                select(DriverRankingValueORM)
                .where(DriverRankingValueORM.metric_key.in_(referenced_keys))
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    existing_by_lower: dict[tuple[str, str], DriverRankingValueORM] = {
        (r.driver_name.lower(), r.metric_key): r for r in existing_rows
    }

    persisted: dict[tuple[str, str], float] = {}
    for (drv_lower, clean_key), (clean_drv, _, clean_val) in deduped.items():
        existing = existing_by_lower.get((drv_lower, clean_key))
        if existing is not None:
            existing.numeric_value = clean_val
            existing.updated_by = actor
            existing.updated_at = now_utc
            persisted[(existing.driver_name, clean_key)] = clean_val
        else:
            new_row = DriverRankingValueORM(
                driver_name=clean_drv,
                metric_key=clean_key,
                numeric_value=clean_val,
                updated_by=actor,
                updated_at=now_utc,
            )
            session.add(new_row)
            existing_by_lower[(drv_lower, clean_key)] = new_row
            persisted[(clean_drv, clean_key)] = clean_val

    await session.flush()
    return persisted


async def bulk_upsert_driver_ranking_values(
    values: Mapping[tuple[str, str], float],
    *,
    auth_context: AuthContext | None = None,
    session: AsyncSession | None = None,
    session_factory: SessionFactory | None = None,
) -> dict[tuple[str, str], float]:
    """Bulk-upserts validated driver custom ranking values in a single atomic transaction."""
    ctx = _require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> dict[tuple[str, str], float]:
        return await _execute_bulk_upsert_driver_ranking_values(
            db, values, auth_context=ctx
        )

    return await _run_write(_op, session=session, session_factory=session_factory)


async def _execute_delete_driver_ranking_value(
    session: AsyncSession,
    driver_name: str,
    metric_key: str,
    *,
    auth_context: AuthContext | None = None,
) -> bool:
    """Deletes a single driver's custom metric value (reverting that driver to median imputation)."""
    _require_explicit_manager(auth_context)
    clean_drv = _validate_driver_name(driver_name)
    clean_key = _validate_metric_key(metric_key)

    stmt = (
        select(DriverRankingValueORM)
        .where(
            func.lower(DriverRankingValueORM.driver_name) == clean_drv.lower(),
            DriverRankingValueORM.metric_key == clean_key,
        )
        .with_for_update()
    )
    existing = (await session.execute(stmt)).scalars().first()
    if existing is None:
        return False
    await session.delete(existing)
    await session.flush()
    return True


async def delete_driver_ranking_value(
    driver_name: str,
    metric_key: str,
    *,
    auth_context: AuthContext | None = None,
    session: AsyncSession | None = None,
    session_factory: SessionFactory | None = None,
) -> bool:
    """Deletes a single driver's stored custom metric value if present."""
    ctx = _require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> bool:
        return await _execute_delete_driver_ranking_value(
            db, driver_name, metric_key, auth_context=ctx
        )

    return await _run_write(_op, session=session, session_factory=session_factory)


# ==============================================================================
# 6. MANUAL RANK OVERRIDES CRUD (`driver_rank_overrides`)
# ==============================================================================


async def _execute_list_driver_rank_overrides(
    session: AsyncSession,
    *,
    auth_context: AuthContext | None = None,
) -> list[DriverRankOverride]:
    """Lists all Manager manual shift-rank overrides ordered by `(manual_rank, driver_name)`."""
    _require_explicit_manager(auth_context)
    stmt = select(DriverRankOverrideORM).order_by(
        DriverRankOverrideORM.manual_rank,
        DriverRankOverrideORM.driver_name,
    )
    rows = (await session.execute(stmt)).scalars().all()
    return [_override_from_orm(r) for r in rows]


async def list_driver_rank_overrides(
    *,
    auth_context: AuthContext | None = None,
    session: AsyncSession | None = None,
    session_factory: SessionFactory | None = None,
) -> list[DriverRankOverride]:
    """Lists all persisted Manager manual rank overrides."""
    ctx = _require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> list[DriverRankOverride]:
        return await _execute_list_driver_rank_overrides(db, auth_context=ctx)

    return await _run_read(_op, session=session, session_factory=session_factory)


async def _execute_upsert_driver_rank_override(
    session: AsyncSession,
    driver_name: str,
    manual_rank: int,
    override_reason: str,
    *,
    auth_context: AuthContext | None = None,
) -> DriverRankOverride:
    """Case-insensitively upserts a manual rank pin (`manual_rank >= 1`, non-empty reason)."""
    ctx = _require_explicit_manager(auth_context)
    if isinstance(manual_rank, bool):
        raise TypeError(f"manual_rank must be an integer >= 1, got {manual_rank!r}")
    clean_drv = _validate_driver_name(driver_name)
    actor = _actor_from_ctx(ctx)
    validated = DriverRankOverride(
        driver_name=clean_drv,
        manual_rank=manual_rank,
        override_reason=override_reason,
        updated_by=actor,
    )
    now_utc = datetime.now(UTC)

    stmt = (
        select(DriverRankOverrideORM)
        .where(
            func.lower(DriverRankOverrideORM.driver_name)
            == validated.driver_name.lower()
        )
        .with_for_update()
    )
    existing = (await session.execute(stmt)).scalars().first()
    if existing is not None:
        existing.manual_rank = validated.manual_rank
        existing.override_reason = validated.override_reason
        existing.updated_by = actor
        existing.updated_at = now_utc
        row = existing
    else:
        row = DriverRankOverrideORM(
            driver_name=validated.driver_name,
            manual_rank=validated.manual_rank,
            override_reason=validated.override_reason,
            updated_by=actor,
            updated_at=now_utc,
        )
        try:
            async with session.begin_nested():
                session.add(row)
                await session.flush()
        except IntegrityError:
            # Concurrent case-variant insert hit uq_driver_rank_overrides_lower_name
            raced = (await session.execute(stmt)).scalars().first()
            if raced is None:
                raise
            raced.manual_rank = validated.manual_rank
            raced.override_reason = validated.override_reason
            raced.updated_by = actor
            raced.updated_at = now_utc
            row = raced

    await session.flush()
    return _override_from_orm(row)


async def upsert_driver_rank_override(
    driver_name: str,
    manual_rank: int,
    override_reason: str,
    *,
    auth_context: AuthContext | None = None,
    session: AsyncSession | None = None,
    session_factory: SessionFactory | None = None,
) -> DriverRankOverride:
    """Creates or updates a Manager manual rank override case-insensitively."""
    ctx = _require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> DriverRankOverride:
        return await _execute_upsert_driver_rank_override(
            db,
            driver_name,
            manual_rank,
            override_reason,
            auth_context=ctx,
        )

    return await _run_write(_op, session=session, session_factory=session_factory)


async def _execute_delete_driver_rank_override(
    session: AsyncSession,
    driver_name: str,
    *,
    auth_context: AuthContext | None = None,
) -> bool:
    """Case-insensitively deletes a driver's manual rank override if present."""
    _require_explicit_manager(auth_context)
    clean_drv = _validate_driver_name(driver_name)

    stmt = (
        select(DriverRankOverrideORM)
        .where(func.lower(DriverRankOverrideORM.driver_name) == clean_drv.lower())
        .with_for_update()
    )
    existing = (await session.execute(stmt)).scalars().first()
    if existing is None:
        return False
    await session.delete(existing)
    await session.flush()
    return True


async def delete_driver_rank_override(
    driver_name: str,
    *,
    auth_context: AuthContext | None = None,
    session: AsyncSession | None = None,
    session_factory: SessionFactory | None = None,
) -> bool:
    """Deletes a driver's manual rank override case-insensitively."""
    ctx = _require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> bool:
        return await _execute_delete_driver_rank_override(
            db, driver_name, auth_context=ctx
        )

    return await _run_write(_op, session=session, session_factory=session_factory)


# ==============================================================================
# 7. `_bg_loop`-SAFE LIVE DB ATTENDANCE AGGREGATION & SNAPSHOT EVALUATION
# ==============================================================================


def _decode_meta_json_payload(
    meta_row: ActiveScheduleMetadataORM | None,
) -> dict[str, Any] | None:
    if meta_row is None or not meta_row.grid_lookup_serialized:
        return None
    raw_dict = dict(meta_row.grid_lookup_serialized)
    if PAYLOAD_JSON_KEY in raw_dict:
        try:
            decoded = json.loads(raw_dict[PAYLOAD_JSON_KEY])
            return decoded if isinstance(decoded, dict) else None
        except (TypeError, ValueError) as exc:
            logger.warning(
                "Skipping corrupt JSON payload in active_schedule_metadata id=%s: %s",
                meta_row.id,
                exc,
            )
            return None
    return raw_dict


def _ingest_serialized_grid_slots(
    grid_serialized: Mapping[str, Any],
    week1_start: date,
    *,
    start_dt: date,
    end_dt: date,
    scheduled_slots: dict[tuple[str, str, str], str],
    callout_slots: dict[tuple[str, str, str], bool],
) -> None:
    """Collects scheduled and grid-only called-out shift slots within `[start_dt, end_dt]`."""
    for raw_key, raw_occ in grid_serialized.items():
        parts = str(raw_key).split("|")
        if len(parts) != 3 or not parts[0].strip().lstrip("-").isdigit():
            continue
        day_idx = int(parts[0].strip())
        if day_idx < 0:
            continue
        cal_dt = week1_start + timedelta(days=day_idx)
        if not (start_dt <= cal_dt <= end_dt):
            continue

        occ_str = str(raw_occ or "").strip()
        if not occ_str or (
            is_synthetic_slot_status(occ_str) and not _is_called_out_cell(occ_str)
        ):
            continue

        cal_iso = cal_dt.isoformat()
        base_shift = normalize_raw_shift(parts[2])
        if _is_called_out_cell(occ_str):
            co_drv = normalize_driver_name(_extract_called_out_driver(occ_str)).strip()
            if not co_drv:
                continue
            slot_key = (cal_iso, co_drv.lower(), base_shift)
            scheduled_slots.setdefault(slot_key, co_drv)
            callout_slots.setdefault(slot_key, False)
        else:
            norm_drv = normalize_driver_name(occ_str).strip()
            if not norm_drv:
                continue
            slot_key = (cal_iso, norm_drv.lower(), base_shift)
            scheduled_slots.setdefault(slot_key, norm_drv)


def _ingest_serialized_block_dict(
    block: Mapping[str, Any],
    *,
    start_dt: date,
    end_dt: date,
    scheduled_slots: dict[tuple[str, str, str], str],
    callout_slots: dict[tuple[str, str, str], bool],
) -> None:
    cycle_raw = block.get("cycle_dates")
    if not isinstance(cycle_raw, Mapping):
        return
    wk_start_raw = cycle_raw.get("week1_start")
    if not isinstance(wk_start_raw, str) or len(wk_start_raw.strip()) < 10:
        return
    try:
        wk_start = date.fromisoformat(wk_start_raw.strip()[:10])
    except ValueError:
        return

    grid_raw = block.get("grid_lookup_serialized")
    if isinstance(grid_raw, Mapping):
        _ingest_serialized_grid_slots(
            grid_raw,
            wk_start,
            start_dt=start_dt,
            end_dt=end_dt,
            scheduled_slots=scheduled_slots,
            callout_slots=callout_slots,
        )


async def _load_db_attendance_summaries(
    session: AsyncSession,
    *,
    lookback_days: int = 60,
    as_of_date: date | None = None,
) -> dict[str, DriverAttendanceSummary]:
    """
    Aggregates per-driver attendance counts directly from DB tables (`D-013d`).

    Evaluates completed/current shifts strictly within `[end_dt - (lookback_days - 1), end_dt]`
    where `end_dt = as_of_date or get_hub_today()` (`include_future_cycle_days=False`).
    Zero `st.session_state` access and zero nested `run_async()` calls.
    """
    end_dt = as_of_date if as_of_date is not None else get_hub_today()
    start_dt = end_dt - timedelta(days=max(1, int(lookback_days)) - 1)
    start_iso = start_dt.isoformat()
    end_iso = end_dt.isoformat()

    # Keyed by (calendar_date_iso, driver_lower, base_shift) so same-day double shifts
    # never clobber each other and vacated call-outs remain attributed to the original driver.
    scheduled_slots: dict[tuple[str, str, str], str] = {}
    callout_slots: dict[tuple[str, str, str], bool] = {}
    tardy_slots: dict[tuple[str, str, str], bool] = {}

    # 1. Primary active schedule assignments
    assign_rows = (
        (
            await session.execute(
                select(AssignmentRecordORM).where(
                    AssignmentRecordORM.calendar_date >= start_iso,
                    AssignmentRecordORM.calendar_date <= end_iso,
                )
            )
        )
        .scalars()
        .all()
    )
    for rec in assign_rows:
        cal_iso = str(rec.calendar_date or "")[:10]
        try:
            cal_dt = date.fromisoformat(cal_iso)
        except ValueError:
            continue
        if not (start_dt <= cal_dt <= end_dt):
            continue
        raw_drv = str(rec.driver or "").strip()
        if not raw_drv or is_synthetic_slot_status(raw_drv):
            continue
        norm_drv = normalize_driver_name(raw_drv).strip()
        if not norm_drv:
            continue
        slot_key = (cal_iso, norm_drv.lower(), normalize_raw_shift(rec.shift))
        scheduled_slots.setdefault(slot_key, norm_drv)

    # 2. Primary grid metadata (captures grid-only Called Out cells & non-table grid entries),
    #    stacked published blocks, and archived cycle snapshots
    cycle_cfg = await session.get(CycleDateConfigORM, 1)
    meta_rows = (
        (
            await session.execute(
                select(ActiveScheduleMetadataORM).where(
                    ActiveScheduleMetadataORM.id.in_(
                        (
                            PRIMARY_ACTIVE_META_ID,
                            STACKED_BLOCKS_META_ID,
                            ARCHIVE_SNAPSHOTS_META_ID,
                        )
                    )
                )
            )
        )
        .scalars()
        .all()
    )
    meta_by_id = {int(r.id): r for r in meta_rows}

    primary_meta = meta_by_id.get(PRIMARY_ACTIVE_META_ID)
    if (
        primary_meta is not None
        and cycle_cfg is not None
        and isinstance(primary_meta.grid_lookup_serialized, Mapping)
    ):
        _ingest_serialized_grid_slots(
            primary_meta.grid_lookup_serialized,
            cycle_cfg.week1_start,
            start_dt=start_dt,
            end_dt=end_dt,
            scheduled_slots=scheduled_slots,
            callout_slots=callout_slots,
        )

    stacked_wrapper = _decode_meta_json_payload(meta_by_id.get(STACKED_BLOCKS_META_ID))
    if isinstance(stacked_wrapper, Mapping) and isinstance(
        stacked_wrapper.get("blocks"), list
    ):
        for blk in stacked_wrapper["blocks"]:
            if isinstance(blk, Mapping):
                _ingest_serialized_block_dict(
                    blk,
                    start_dt=start_dt,
                    end_dt=end_dt,
                    scheduled_slots=scheduled_slots,
                    callout_slots=callout_slots,
                )

    ingested_archive_record_ids: set[str] = set()
    archive_map = _decode_meta_json_payload(meta_by_id.get(ARCHIVE_SNAPSHOTS_META_ID))
    if isinstance(archive_map, Mapping):
        nested_snapshots = archive_map.get("snapshots")
        snapshot_entries: Mapping[str, Any] = (
            nested_snapshots if isinstance(nested_snapshots, Mapping) else archive_map
        )
        for rec_id, snap in snapshot_entries.items():
            if isinstance(snap, Mapping):
                ingested_archive_record_ids.add(str(rec_id))
                _ingest_serialized_block_dict(
                    snap,
                    start_dt=start_dt,
                    end_dt=end_dt,
                    scheduled_slots=scheduled_slots,
                    callout_slots=callout_slots,
                )

    # 2b. HistoricalCycleRecordORM fallback for archived cycles without an `id=4` snapshot
    hist_rows = (
        (await session.execute(select(HistoricalCycleRecordORM))).scalars().all()
    )
    for hist in hist_rows:
        if hist.record_id in ingested_archive_record_ids:
            continue
        hist_grid: dict[str, str] = (
            {
                f"{c.day_idx}|{c.vehicle_id}|{c.shift}": c.assigned_value
                for c in hist.grid_cell_rows
            }
            if hist.grid_cell_rows
            else dict(hist.grid_lookup_serialized or {})
        )
        if not hist_grid:
            continue
        hist_start = _parse_start_date_from_cycle_label(hist.cycle_label, hist.saved_at)
        _ingest_serialized_grid_slots(
            hist_grid,
            hist_start,
            start_dt=start_dt,
            end_dt=end_dt,
            scheduled_slots=scheduled_slots,
            callout_slots=callout_slots,
        )

    # 3. Authoritative DB call-out ledger (oldest -> newest so latest decision wins deterministically)
    co_rows = (
        (
            await session.execute(
                select(CallOutRecordORM)
                .where(
                    CallOutRecordORM.calendar_date >= start_iso,
                    CallOutRecordORM.calendar_date <= end_iso,
                )
                .order_by(
                    CallOutRecordORM.created_at.asc(),
                    CallOutRecordORM.id.asc(),
                )
            )
        )
        .scalars()
        .all()
    )
    for co in co_rows:
        cal_iso = str(co.calendar_date or "")[:10]
        try:
            cal_dt = date.fromisoformat(cal_iso)
        except ValueError:
            continue
        if not (start_dt <= cal_dt <= end_dt):
            continue
        norm_drv = normalize_driver_name(co.driver).strip()
        if not norm_drv:
            continue
        slot_key = (cal_iso, norm_drv.lower(), normalize_raw_shift(co.shift))
        scheduled_slots[slot_key] = norm_drv
        callout_slots[slot_key] = bool(co.is_excused)

    # 4. Authoritative DB tardiness ledger (oldest -> newest so latest decision wins deterministically)
    td_rows = (
        (
            await session.execute(
                select(TardinessRecordORM)
                .where(
                    TardinessRecordORM.calendar_date >= start_iso,
                    TardinessRecordORM.calendar_date <= end_iso,
                )
                .order_by(
                    TardinessRecordORM.created_at.asc(),
                    TardinessRecordORM.id.asc(),
                )
            )
        )
        .scalars()
        .all()
    )
    for td in td_rows:
        cal_iso = str(td.calendar_date or "")[:10]
        try:
            cal_dt = date.fromisoformat(cal_iso)
        except ValueError:
            continue
        if not (start_dt <= cal_dt <= end_dt):
            continue
        norm_drv = normalize_driver_name(td.driver).strip()
        if not norm_drv:
            continue
        slot_key = (cal_iso, norm_drv.lower(), normalize_raw_shift(td.shift))
        scheduled_slots.setdefault(slot_key, norm_drv)
        tardy_slots[slot_key] = bool(td.is_excused)

    # 5. Aggregate per driver
    display_by_lower: dict[str, str] = {}
    sched_counts: dict[str, int] = {}
    unexcused_co_counts: dict[str, int] = {}
    excused_co_counts: dict[str, int] = {}
    unexcused_td_counts: dict[str, int] = {}
    excused_td_counts: dict[str, int] = {}

    for (_cal_iso, drv_lower, _shf), drv_display in scheduled_slots.items():
        display_by_lower.setdefault(drv_lower, drv_display)
        sched_counts[drv_lower] = sched_counts.get(drv_lower, 0) + 1

    for (_cal_iso, drv_lower, _shf), is_excused in callout_slots.items():
        if is_excused:
            excused_co_counts[drv_lower] = excused_co_counts.get(drv_lower, 0) + 1
        else:
            unexcused_co_counts[drv_lower] = unexcused_co_counts.get(drv_lower, 0) + 1

    for (_cal_iso, drv_lower, _shf), is_excused in tardy_slots.items():
        if is_excused:
            excused_td_counts[drv_lower] = excused_td_counts.get(drv_lower, 0) + 1
        else:
            unexcused_td_counts[drv_lower] = unexcused_td_counts.get(drv_lower, 0) + 1

    summaries: dict[str, DriverAttendanceSummary] = {}
    for drv_lower, drv_display in display_by_lower.items():
        summaries[drv_display] = DriverAttendanceSummary(
            driver_name=drv_display,
            total_scheduled_shifts=sched_counts.get(drv_lower, 0),
            unexcused_callouts=unexcused_co_counts.get(drv_lower, 0),
            excused_callouts=excused_co_counts.get(drv_lower, 0),
            unexcused_tardies=unexcused_td_counts.get(drv_lower, 0),
            excused_tardies=excused_td_counts.get(drv_lower, 0),
        )
    return summaries


async def load_db_attendance_summaries(
    session: AsyncSession | None = None,
    *,
    lookback_days: int = 60,
    as_of_date: date | None = None,
    auth_context: AuthContext | None = None,
    session_factory: SessionFactory | None = None,
) -> dict[str, DriverAttendanceSummary]:
    """Manager-only `_bg_loop`-safe loader for lookback DB attendance summaries (`D-013d`)."""
    _require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> dict[str, DriverAttendanceSummary]:
        return await _load_db_attendance_summaries(
            db, lookback_days=lookback_days, as_of_date=as_of_date
        )

    return await _run_read(_op, session=session, session_factory=session_factory)


async def compute_live_ranking_snapshots_db(
    session: AsyncSession | None,
    drivers: Sequence[DriverProfile],
    *,
    auth_context: AuthContext | None = None,
    as_of_date: date | None = None,
    attendance_by_driver: Mapping[str, DriverAttendanceSummary] | None = None,
    policy_override: RankingPolicyConfig | None = None,
    session_factory: SessionFactory | None = None,
) -> dict[str, DriverRankingSnapshot]:
    """
    `_bg_loop`-safe live ranking snapshot evaluator reading PostgreSQL directly.

    - Enforces fail-closed Dispatch Manager RBAC via explicit `auth_context`.
    - Performs read-only DB queries (no uncommitted seed writes, zero `st.session_state`,
      zero nested `run_async()`), falling back to in-memory default policy/built-in metrics
      if ranking tables have not been seeded yet.
    - Accepts an optional `attendance_by_driver` hook so callers or Wave 3 Track A Task 6
      can supply pre-aggregated attendance summaries without altering the store contract.
    """
    ctx = _require_explicit_manager(auth_context)
    driver_list = list(drivers)
    if not driver_list:
        return {}

    async def _op(db: AsyncSession) -> dict[str, DriverRankingSnapshot]:
        policy = (
            policy_override
            if policy_override is not None
            else await _execute_get_ranking_policy(
                db, auth_context=ctx, seed_if_missing=False
            )
        )
        metrics = _resolve_read_only_metrics(
            await _execute_list_ranking_metrics(
                db, auth_context=ctx, seed_defaults=False
            )
        )
        custom_values = await _execute_list_driver_ranking_values(db, auth_context=ctx)
        overrides = await _execute_list_driver_rank_overrides(db, auth_context=ctx)
        attendance = (
            attendance_by_driver
            if attendance_by_driver is not None
            else await _load_db_attendance_summaries(
                db,
                lookback_days=policy.lookback_days,
                as_of_date=as_of_date,
            )
        )
        return evaluate_driver_rankings(
            driver_list,
            policy=policy,
            metrics=metrics,
            attendance_by_driver=attendance,
            custom_values=custom_values,
            overrides=overrides,
        )

    return await _run_read(_op, session=session, session_factory=session_factory)


async def apply_driver_ranking_value_changes(
    upserts: Mapping[tuple[str, str], float],
    deletes: Sequence[tuple[str, str]],
    *,
    auth_context: AuthContext | None = None,
    session: AsyncSession | None = None,
    session_factory: SessionFactory | None = None,
) -> dict[tuple[str, str], float]:
    """Atomically applies custom ranking value upserts and deletes in one transaction."""
    ctx = _require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> dict[tuple[str, str], float]:
        persisted = (
            await _execute_bulk_upsert_driver_ranking_values(
                db, upserts, auth_context=ctx
            )
            if upserts
            else {}
        )
        for drv_name, metric_key in deletes:
            await _execute_delete_driver_ranking_value(
                db, drv_name, metric_key, auth_context=ctx
            )
        return persisted

    return await _run_write(_op, session=session, session_factory=session_factory)


async def load_rankings_bundle_db(
    drivers: Sequence[DriverProfile],
    *,
    auth_context: AuthContext | None = None,
    as_of_date: date | None = None,
    seed_defaults: bool = True,
    session: AsyncSession | None = None,
    session_factory: SessionFactory | None = None,
) -> tuple[
    RankingPolicyConfig,
    list[RankingMetricSpec],
    dict[tuple[str, str], float],
    list[DriverRankOverride],
    dict[str, DriverAttendanceSummary],
    dict[str, DriverRankingSnapshot],
]:
    """Loads all persisted ranking inputs and computes snapshots in a single DB session."""
    ctx = _require_explicit_manager(auth_context)
    driver_list = list(drivers)

    async def _op(
        db: AsyncSession,
    ) -> tuple[
        RankingPolicyConfig,
        list[RankingMetricSpec],
        dict[tuple[str, str], float],
        list[DriverRankOverride],
        dict[str, DriverAttendanceSummary],
        dict[str, DriverRankingSnapshot],
    ]:
        policy = await _execute_get_ranking_policy(
            db, auth_context=ctx, seed_if_missing=seed_defaults
        )
        metrics = _resolve_read_only_metrics(
            await _execute_list_ranking_metrics(
                db, auth_context=ctx, seed_defaults=seed_defaults
            )
        )
        custom_values = await _execute_list_driver_ranking_values(db, auth_context=ctx)
        overrides = await _execute_list_driver_rank_overrides(db, auth_context=ctx)
        attendance = await _load_db_attendance_summaries(
            db, lookback_days=policy.lookback_days, as_of_date=as_of_date
        )
        snapshots = evaluate_driver_rankings(
            driver_list,
            policy=policy,
            metrics=metrics,
            attendance_by_driver=attendance,
            custom_values=custom_values,
            overrides=overrides,
        )
        return policy, metrics, custom_values, overrides, attendance, snapshots

    if seed_defaults:
        return await _run_write(_op, session=session, session_factory=session_factory)
    return await _run_read(_op, session=session, session_factory=session_factory)
